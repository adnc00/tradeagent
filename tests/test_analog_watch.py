"""Analog search in the CLI: history command, ICT confirmation/filter, the analog strategy in watch, backtest."""

import json

import pandas as pd
import pytest

from tradeagent import analog, cli, universe
from tradeagent.brokers.paper import PaperBroker
from tradeagent.config import load_config
from tradeagent.history import HistoryStore
from tradeagent.journal import Journal
from tests.test_analog import random_ohlc, trending_pattern_df
from tests.test_cli import StubMarketData, write_config
from tests.test_history import FakeClient
from tests.test_watch import Inbox

def analog_yaml(**overrides) -> str:
    settings = dict(strategy="true", timeframes="[1h]", ks="[3]", top_n=60, horizon_bars=12, max_distance=0,
                    min_matches=30)
    settings.update(overrides)
    return "analog:\n" + "".join(f"  {key}: {value}\n" for key, value in settings.items())


ANALOG = analog_yaml()


class HistoryMarketData(StubMarketData):
    """The ICT stub plus a ccxt-like client for history downloads (no network)."""

    client: FakeClient | None = None

    def ccxt_client(self):
        return HistoryMarketData.client


@pytest.fixture
def inbox(monkeypatch):
    box = Inbox()
    monkeypatch.setattr(cli.notify, "notifiers_from_env", lambda *a, **k: [box])
    return box


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(StubMarketData, "price", None)
    monkeypatch.setattr(HistoryMarketData, "client", None)
    monkeypatch.setattr(cli, "MarketData", HistoryMarketData)
    for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCEUSDM_API_KEY", "BINANCEUSDM_API_SECRET"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def last_closed_hour() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").floor("1h") - pd.Timedelta(hours=1)


def planted_history(end: pd.Timestamp | None = None) -> pd.DataFrame:
    """Hourly candles that end on a planted pattern (three falls, always followed by a rise before)."""
    df = trending_pattern_df()
    q = 200 + 60 * 80 + 2
    frame = df.iloc[: q + 1].copy()
    frame.index = pd.date_range(end=end if end is not None else last_closed_hour(), periods=len(frame), freq="1h",
                                tz="UTC")
    return frame


def store_frame(cfg, symbol: str, timeframe: str, frame: pd.DataFrame) -> None:
    store = HistoryStore(cfg.history_path)
    try:
        rows = [[int(ts.timestamp() * 1000), r.open, r.high, r.low, r.close, r.volume] for ts, r in frame.iterrows()]
        store.insert(cfg.crypto.exchange, symbol, timeframe, rows)
    finally:
        store.close()


def tickets(cfg) -> list[dict]:
    journal = Journal(cfg.journal_path)
    try:
        return journal.latest_tickets(100)
    finally:
        journal.close()


def run(config_path, *args: str) -> int:
    return cli.main(["--config", str(config_path), *args])


# --- history command -------------------------------------------------------------------------------------------


def test_history_command_downloads_closed_candles_with_progress(env, capsys):
    config_path = write_config(env)
    HistoryMarketData.client = FakeClient(5000)
    assert run(config_path, "history", "--symbols", "BTC/USDT", "--tf", "1h,4h", "--bars", "1200") == 0
    cfg = load_config(config_path)
    store = HistoryStore(cfg.history_path)
    try:
        assert store.count("binance", "BTC/USDT", "1h") == 1200
        assert store.count("binance", "BTC/USDT", "4h") == 1200
    finally:
        store.close()
    out = capsys.readouterr().out
    assert "BTC/USDT 1h" in out and "1200 mum" in out


def test_history_command_accepts_the_universe(env, monkeypatch, capsys):
    config_path = write_config(env)
    HistoryMarketData.client = FakeClient(500)
    monkeypatch.setattr(universe, "top_symbols", lambda *a, **k: ["BTC/USDT"])
    assert run(config_path, "history", "--universe", "--tf", "1h", "--bars", "100") == 0
    assert "BTC/USDT 1h" in capsys.readouterr().out


def test_history_command_skips_stocks_and_refuses_unknown_timeframes(env, capsys):
    config_path = write_config(env)
    HistoryMarketData.client = FakeClient(500)
    assert run(config_path, "history", "--symbols", "AAPL", "--tf", "1h", "--bars", "100") == 0
    assert "AAPL" in capsys.readouterr().out
    assert run(config_path, "history", "--symbols", "BTC/USDT", "--tf", "7m") != 0


# --- ICT confirmation ----------------------------------------------------------------------------------------------


def test_without_history_an_ict_ticket_passes_with_a_note(env, inbox):
    config_path = write_config(env)
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    (row,) = tickets(load_config(config_path))
    summary = json.loads(row["analog"])
    assert summary["status"] == "no_data" and summary["verdict"] != "reject"
    assert "geçmiş veri yok" in inbox.text().lower()


def test_history_against_the_ticket_rejects_it_with_a_turkish_reason(env, monkeypatch, capsys):
    config_path = write_config(env)
    cfg = load_config(config_path)
    store_frame(cfg, "BTC/USDT", "15m", random_ohlc(3000, freq="15min"))
    summary = {"status": "ok", "kind": "ict", "timeframe": "15m", "k": 3, "count": 84, "hit_rate": 0.38,
               "break_even": 0.45, "verdict": "reject"}
    summary["reason"] = analog.reject_reason(summary)
    seen = {}

    def fake_summary(frame, side, entry, stop, target, **kwargs):
        seen["bars"] = len(frame)
        return dict(summary)

    monkeypatch.setattr(analog, "ict_summary", fake_summary)
    assert run(config_path, "scan", "--symbols", "BTC/USDT") == 0
    assert tickets(cfg) == []
    out = capsys.readouterr().out
    assert "Geçmiş benzerleri zayıf: 84 benzerin %38'i stoptan önce hedefe gitti" in out
    assert seen["bars"] >= 3000  # the stored history plus the freshly scanned candles


def test_filter_off_only_informs(env, monkeypatch):
    config_path = write_config(env, extra="analog:\n  filter_ict: false\n")
    cfg = load_config(config_path)
    store_frame(cfg, "BTC/USDT", "15m", random_ohlc(3000, freq="15min"))
    monkeypatch.setattr(analog, "ict_summary", lambda *a, **k: {"status": "ok", "kind": "ict", "count": 84,
                                                                  "verdict": "reject", "reason": "zayıf"})
    assert run(config_path, "scan", "--symbols", "BTC/USDT") == 0
    (row,) = tickets(cfg)
    assert json.loads(row["analog"])["verdict"] == "reject"


def test_real_history_is_summarised_on_the_ticket(env):
    config_path = write_config(env, extra="analog:\n  filter_ict: false\n  min_matches: 10\n  top_n: 40\n")
    cfg = load_config(config_path)
    store_frame(cfg, "BTC/USDT", "15m", random_ohlc(4000, freq="15min", start=101.0, vol=0.003))
    assert run(config_path, "scan", "--symbols", "BTC/USDT") == 0
    (row,) = tickets(cfg)
    summary = json.loads(row["analog"])
    assert summary["status"] == "ok" and summary["kind"] == "ict" and summary["timeframe"] == "15m"
    assert summary["count"] > 0 and summary["side"] == "long" and 0 <= summary["hit_rate"] <= 1


def test_an_analog_failure_never_breaks_the_scan(env, monkeypatch, capsys):
    config_path = write_config(env)
    cfg = load_config(config_path)
    store_frame(cfg, "BTC/USDT", "15m", random_ohlc(3000, freq="15min"))

    def broken(*a, **k):
        raise RuntimeError("bozuk")

    monkeypatch.setattr(analog, "ict_summary", broken)
    assert run(config_path, "scan", "--symbols", "BTC/USDT") == 0
    assert len(tickets(cfg)) == 1
    assert "bozuk" in capsys.readouterr().out


# --- analog strategy in watch -----------------------------------------------------------------------------------------


@pytest.fixture
def strategy(env, monkeypatch):
    """Config with the strategy on, no ICT setups, planted hourly history and a matching current price."""
    monkeypatch.setattr(cli, "scan_symbol", lambda *a, **k: [])
    config_path = write_config(env, extra=ANALOG)
    cfg = load_config(config_path)
    frame = planted_history()
    store_frame(cfg, "BTC/USDT", "1h", frame)
    monkeypatch.setattr(StubMarketData, "price", float(frame["close"].iloc[-1]))
    return config_path, cfg, frame


def test_watch_turns_an_analog_signal_into_a_ticket_and_alerts_it(strategy, inbox):
    config_path, cfg, frame = strategy
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    (row,) = tickets(cfg)
    assert row["setup_id"].startswith("analog:") and row["status"] == "new" and row["timeframe"] == "1h"
    assert row["side"] == "long" and row["stop"] < row["entry"] < json.loads(row["targets"])[0]
    assert row["entry"] == pytest.approx(frame["close"].iloc[-1])
    assert row["trail_pct"] is not None and row["trail_activation"] > row["entry"]
    assert "benzer" in row["reason"].lower()
    summary = json.loads(row["analog"])
    assert summary["kind"] == "strategy" and summary["count"] >= 30
    (alert,) = [a for a in inbox.alerts if "BTC/USDT" in a.title]
    assert "Geçmişte benzer mumlar" in alert.body and f"tradeagent execute {row['id']}" in alert.body


def test_the_same_close_is_evaluated_only_once(strategy, inbox, monkeypatch):
    config_path, cfg, frame = strategy
    calls = []
    real = analog.multi_scan

    def spy(history, **kwargs):
        calls.append({s: sorted(f) for s, f in history.items()})
        return real(history, **kwargs)

    monkeypatch.setattr(analog, "multi_scan", spy)
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    assert calls == [{"BTC/USDT": ["1h"]}]
    assert len(tickets(cfg)) == 1
    state = json.loads(cfg.analog_state_path.read_text(encoding="utf-8"))
    assert state == {f"binance|BTC/USDT|1h": int(frame.index[-1].timestamp() * 1000)}
    # a new candle closes: evaluated again, but the symbol already has its ticket
    nxt = frame.index[-1] + pd.Timedelta(hours=1)
    extra = pd.DataFrame([frame.iloc[-1].to_dict()], index=[nxt])
    store_frame(cfg, "BTC/USDT", "1h", extra)
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    assert len(calls) == 2
    assert len(tickets(cfg)) == 1


def test_stale_history_is_not_traded(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "scan_symbol", lambda *a, **k: [])
    config_path = write_config(env, extra=ANALOG)
    cfg = load_config(config_path)
    store_frame(cfg, "BTC/USDT", "1h", planted_history(end=last_closed_hour() - pd.Timedelta(hours=6)))
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    assert tickets(cfg) == []
    assert "güncel değil" in capsys.readouterr().out


def test_the_tail_is_updated_from_the_venue_before_evaluating(env, monkeypatch):
    monkeypatch.setattr(cli, "scan_symbol", lambda *a, **k: [])
    config_path = write_config(env, extra=ANALOG)
    cfg = load_config(config_path)
    frame = planted_history(end=last_closed_hour() - pd.Timedelta(hours=2))
    store_frame(cfg, "BTC/USDT", "1h", frame)
    client = FakeClient(10, now=int(pd.Timestamp.now(tz="UTC").timestamp() * 1000))
    HistoryMarketData.client = client
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    assert client.calls and client.calls[0][1] == 2  # only the two missing candles were asked for
    store = HistoryStore(cfg.history_path)
    try:
        assert store.bounds("binance", "BTC/USDT", "1h")[1] == int(last_closed_hour().timestamp() * 1000)
    finally:
        store.close()


def test_demo_auto_sends_the_analog_ticket_with_its_trailing_stop(strategy, inbox):
    config_path, cfg, frame = strategy
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once", "--demo-auto") == 0
    (row,) = tickets(cfg)
    assert row["status"] == "submitted"
    orders = PaperBroker(cfg.paper_state_path).get_open_orders()
    assert [o.role for o in orders] == ["entry"]
    (bracket,) = PaperBroker(cfg.paper_state_path).brackets
    assert bracket.trail_pct == row["trail_pct"] and bracket.tp1 is None


def test_max_open_positions_and_one_ticket_per_symbol(strategy, inbox):
    config_path, cfg, frame = strategy
    journal = Journal(cfg.journal_path)
    try:
        from tests.test_analog_config import make_ticket

        journal.save_ticket(make_ticket(id="t-busy", symbol="BTC/USDT", setup_id="s-x"))
        journal.set_ticket_status("t-busy", "open")
    finally:
        journal.close()
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    assert [r["id"] for r in tickets(cfg)] == ["t-busy"]  # the symbol already has a working ticket


def test_strategy_respects_the_open_position_cap(env, monkeypatch, inbox):
    monkeypatch.setattr(cli, "scan_symbol", lambda *a, **k: [])
    config_path = write_config(env, extra=analog_yaml(max_open_positions=1))
    cfg = load_config(config_path)
    frame = planted_history()
    store_frame(cfg, "BTC/USDT", "1h", frame)
    monkeypatch.setattr(StubMarketData, "price", float(frame["close"].iloc[-1]))
    journal = Journal(cfg.journal_path)
    try:
        from tests.test_analog_config import make_ticket

        journal.save_ticket(make_ticket(id="t-other", symbol="ETH/USDT", setup_id="s-y"))
        journal.set_ticket_status("t-other", "submitted")
    finally:
        journal.close()
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    assert [r["id"] for r in tickets(cfg)] == ["t-other"]


def test_strategy_off_by_default_in_code(env, monkeypatch):
    monkeypatch.setattr(cli, "scan_symbol", lambda *a, **k: [])
    config_path = write_config(env)
    cfg = load_config(config_path)
    store_frame(cfg, "BTC/USDT", "1h", planted_history())
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    assert tickets(cfg) == []


def test_an_analog_error_never_breaks_the_watch(strategy, monkeypatch, capsys):
    config_path, cfg, frame = strategy

    def broken(*a, **k):
        raise RuntimeError("analog bozuldu")

    monkeypatch.setattr(analog, "multi_scan", broken)
    assert run(config_path, "watch", "--symbols", "BTC/USDT", "--once") == 0
    assert "analog bozuldu" in capsys.readouterr().out


# --- backtest command ----------------------------------------------------------------------------------------------


def test_analog_backtest_prints_the_r_statistics(env, capsys):
    config_path = write_config(env, extra=analog_yaml(min_matches=20, top_n=40))
    cfg = load_config(config_path)
    frame = trending_pattern_df(4000)
    frame.index = pd.date_range(end=last_closed_hour(), periods=len(frame), freq="1h", tz="UTC")
    store_frame(cfg, "BTC/USDT", "1h", frame)
    assert run(config_path, "analog-backtest", "--symbols", "BTC/USDT", "--tf", "1h", "--k", "3") == 0
    out = capsys.readouterr().out
    for label in ("İşlem sayısı", "Kazanma oranı", "Ortalama R", "Maks. drawdown", "komisyon"):
        assert label in out, label


def test_analog_backtest_warns_about_a_small_sample_and_missing_data(env, capsys):
    config_path = write_config(env, extra=ANALOG)
    cfg = load_config(config_path)
    assert run(config_path, "analog-backtest", "--symbols", "BTC/USDT", "--tf", "1h", "--k", "3") != 0
    assert "history" in capsys.readouterr().out
    store_frame(cfg, "BTC/USDT", "1h", random_ohlc(1100))  # ~90 points after the warm-up: a small sample
    assert run(config_path, "analog-backtest", "--symbols", "BTC/USDT", "--tf", "1h", "--k", "3") == 0
    assert "30'dan az" in capsys.readouterr().out
