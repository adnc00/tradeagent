"""Local OHLCV history store: back-fill with pagination, incremental updates, closed candles only."""

import pandas as pd
import pytest

from tradeagent import history

HOUR = 3_600_000
NOW = 1_800_000_000_000 + 25 * 60_000  # 25 minutes into an hour


class FakeClient:
    """ccxt-like client with ``total`` hourly candles ending with the still-open one; no network."""

    def __init__(self, total: int, *, now: int = NOW, exchange_id: str = "binanceusdm", fail_after: int | None = None,
                 rate_limited: bool = True):
        self.id = exchange_id
        self.rateLimit = 120
        self.enableRateLimit = rate_limited
        self.now = now
        self.total = total
        self.fail_after = fail_after
        self.calls: list[tuple[int, int]] = []

    def milliseconds(self) -> int:
        return self.now

    def rows(self, timeframe: str = "1h") -> list[list[float]]:
        step = history.TIMEFRAME_MS[timeframe]
        current = (self.now // step) * step  # the still-open candle
        first = current - (self.total - 1) * step
        return [[t, 100.0, 101.0, 99.0, 100.5, 10.0] for t in range(first, current + 1, step)]

    def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None, params=None):
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise ConnectionError("network down")
        self.calls.append((since, limit))
        return [r for r in self.rows(timeframe) if r[0] >= since][:limit]


@pytest.fixture
def store(tmp_path):
    s = history.HistoryStore(tmp_path / "history.sqlite")
    yield s
    s.close()


def test_backfill_pages_oldest_first_and_keeps_only_closed_candles(store):
    client = FakeClient(5000)
    added = history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 3500)
    assert added == 3500
    assert len(client.calls) == 3  # 1500 + 1500 + 500
    sinces = [since for since, _ in client.calls]
    assert sinces == sorted(sinces)
    assert all(limit <= 1500 for _, limit in client.calls)
    first, last = store.bounds("binanceusdm", "BTC/USDT:USDT", "1h")
    open_candle = (NOW // HOUR) * HOUR
    assert last == open_candle - HOUR  # the still-forming candle is never stored
    assert first == last - 3499 * HOUR


def test_other_exchanges_page_by_1000(store):
    client = FakeClient(5000, exchange_id="binance")
    history.fetch_history(client, store, "BTC/USDT", "1h", 2500)
    assert [limit for _, limit in client.calls] == [1000, 1000, 500]


def test_incremental_update_fetches_only_the_missing_tail(store):
    client = FakeClient(5000)
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 2000)
    client.now += 3 * HOUR
    client.calls.clear()
    added = history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 2000)
    assert added == 3
    assert len(client.calls) == 1 and client.calls[0][1] == 3
    assert store.count("binanceusdm", "BTC/USDT:USDT", "1h") == 2003


def test_nothing_new_means_no_request(store):
    client = FakeClient(5000)
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 1000)
    client.calls.clear()
    assert history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 1000) == 0
    assert client.calls == []


def test_an_interrupted_backfill_resumes_without_duplicates(store):
    client = FakeClient(5000, fail_after=1)
    with pytest.raises(ConnectionError):
        history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 3500)
    assert store.count("binanceusdm", "BTC/USDT:USDT", "1h") == 1500  # the first page was kept
    client.fail_after = None
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 3500)
    assert store.count("binanceusdm", "BTC/USDT:USDT", "1h") == 3500


def test_a_young_market_stops_when_there_is_nothing_older(store):
    client = FakeClient(300)  # listed 300 hours ago
    added = history.fetch_history(client, store, "NEW/USDT:USDT", "1h", 30_000)
    assert added == 299
    client.calls.clear()
    assert history.fetch_history(client, store, "NEW/USDT:USDT", "1h", 30_000) == 0
    assert len(client.calls) <= 1  # one look for older candles, then it stops


def test_raising_the_depth_backfills_older_candles(store):
    client = FakeClient(5000)
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 1000)
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 2000)
    assert store.count("binanceusdm", "BTC/USDT:USDT", "1h") == 2000


def test_without_backfill_only_newer_candles_are_fetched(store):
    client = FakeClient(5000)
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 1000)
    client.calls.clear()
    assert history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 2000, backfill=False) == 0
    assert client.calls == []


def test_a_client_without_rate_limiting_is_paced(store):
    client = FakeClient(5000, rate_limited=False)
    pauses: list[float] = []
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 3000, sleep=pauses.append)
    assert pauses == [0.12, 0.12]


def test_progress_is_reported_per_page(store):
    client = FakeClient(5000)
    seen: list[int] = []
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 3000, progress=seen.append)
    assert seen == [1500, 3000]


def test_load_returns_the_newest_candles_oldest_first(store):
    client = FakeClient(5000)
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 2000)
    frame = store.load("binanceusdm", "BTC/USDT:USDT", "1h", bars=100)
    assert len(frame) == 100
    assert list(frame.columns) == ["open", "high", "low", "close", "volume"]
    assert frame.index.is_monotonic_increasing and str(frame.index.tz) == "UTC"
    assert frame.index[-1] == pd.Timestamp((NOW // HOUR) * HOUR - HOUR, unit="ms", tz="UTC")
    assert store.load("binanceusdm", "ETH/USDT:USDT", "1h").empty


def test_series_lists_what_is_stored(store):
    client = FakeClient(5000)
    history.fetch_history(client, store, "BTC/USDT:USDT", "1h", 500)
    assert store.series("binanceusdm") == [("BTC/USDT:USDT", "1h", 500)]
    assert store.has_any("binanceusdm", "BTC/USDT:USDT")
    assert not store.has_any("binanceusdm", "ETH/USDT:USDT")


def test_unknown_timeframe_is_refused(store):
    with pytest.raises(ValueError):
        history.fetch_history(FakeClient(10), store, "BTC/USDT:USDT", "7m", 100)


def test_the_store_uses_write_ahead_logging(tmp_path):
    s = history.HistoryStore(tmp_path / "h.sqlite")
    try:
        assert s.journal_mode() == "wal"
    finally:
        s.close()
