"""Local OHLCV history for the analog search: one SQLite file (``history.sqlite`` in ``data_dir``).

Rows are keyed by (exchange, symbol, timeframe, open time in ms) and only closed
candles are stored, so a row never changes once written. ``fetch_history`` first
brings the stored series up to the last closed candle (only the missing tail),
then, while fewer than ``bars`` candles are stored, pages further back in time.
Every page is committed on its own: an interrupted fill keeps what it got and
the next run continues from there without duplicates. The file uses SQLite's
write-ahead log, so the watch can read while a ``history`` command writes.
"""

import sqlite3
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import pandas as pd

TIMEFRAME_MS = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
}
# Candles per request: Binance futures serve 1500, most other venues (and Binance spot) 1000.
_PAGE = {"binanceusdm": 1500, "binancecoinm": 1500}
_DEFAULT_PAGE = 1000
COLUMNS = ["open", "high", "low", "close", "volume"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    exchange TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    ts INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL,
    PRIMARY KEY (exchange, symbol, timeframe, ts)
) WITHOUT ROWID;
"""


class HistoryStore:
    """Thin repository over the history file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._conn:
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def journal_mode(self) -> str:
        return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    def insert(self, exchange: str, symbol: str, timeframe: str, rows: Iterable[list[Any]]) -> int:
        """Store ``[ts, open, high, low, close, volume]`` rows; returns how many were new."""
        values = [
            (exchange, symbol, timeframe, int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
             float(r[5] or 0.0))
            for r in rows
        ]
        with self._conn:
            before = self._conn.total_changes
            self._conn.executemany("INSERT OR IGNORE INTO candles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", values)
            return self._conn.total_changes - before

    def bounds(self, exchange: str, symbol: str, timeframe: str) -> tuple[int, int] | None:
        """(oldest, newest) stored open time in ms; ``None`` when nothing is stored."""
        row = self._conn.execute(
            "SELECT MIN(ts), MAX(ts) FROM candles WHERE exchange = ? AND symbol = ? AND timeframe = ?",
            (exchange, symbol, timeframe),
        ).fetchone()
        return None if row[0] is None else (int(row[0]), int(row[1]))

    def count(self, exchange: str, symbol: str, timeframe: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM candles WHERE exchange = ? AND symbol = ? AND timeframe = ?",
            (exchange, symbol, timeframe),
        ).fetchone()
        return int(row[0])

    def has_any(self, exchange: str, symbol: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM candles WHERE exchange = ? AND symbol = ? LIMIT 1", (exchange, symbol)
        ).fetchone()
        return row is not None

    def series(self, exchange: str) -> list[tuple[str, str, int]]:
        rows = self._conn.execute(
            "SELECT symbol, timeframe, COUNT(*) FROM candles WHERE exchange = ? GROUP BY symbol, timeframe "
            "ORDER BY symbol, timeframe",
            (exchange,),
        )
        return [(str(s), str(t), int(c)) for s, t, c in rows]

    def load(self, exchange: str, symbol: str, timeframe: str, bars: int | None = None) -> pd.DataFrame:
        """The newest ``bars`` candles (all without ``bars``), oldest first, indexed by UTC open time."""
        query = "SELECT ts, open, high, low, close, volume FROM candles WHERE exchange = ? AND symbol = ? AND timeframe = ?"
        args: tuple[Any, ...] = (exchange, symbol, timeframe)
        if bars is not None:
            query += " ORDER BY ts DESC LIMIT ?"
            args += (int(bars),)
        rows = self._conn.execute(query, args).fetchall()
        rows.sort(key=lambda r: r[0])
        frame = pd.DataFrame(rows, columns=["ts", *COLUMNS])
        frame.index = pd.to_datetime(frame["ts"].astype("int64"), unit="ms", utc=True)
        frame.index.name = None
        return frame.drop(columns=["ts"]).astype(float)


def page_size(exchange_id: str) -> int:
    return _PAGE.get(exchange_id, _DEFAULT_PAGE)


def _now_ms(client: Any) -> int:
    clock = getattr(client, "milliseconds", None)
    return int(clock()) if callable(clock) else int(time.time() * 1000)


def fetch_history(
    client: Any,
    store: HistoryStore,
    symbol: str,
    timeframe: str,
    bars: int,
    *,
    exchange: str | None = None,
    backfill: bool = True,
    progress: Callable[[int], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Bring ``symbol``/``timeframe`` up to the last closed candle and, with ``backfill``, back to ``bars``
    candles. Returns how many candles were added. ``progress`` gets the stored count after each page.

    Requests go oldest first with ccxt's ``fetch_ohlcv(since, limit)``; a page that brings nothing new
    ends the range (the venue has nothing older, or nothing newer yet). A client without ccxt's own
    rate limiting is paced by its ``rateLimit`` (ms) between requests.
    """
    step = TIMEFRAME_MS.get(timeframe)
    if step is None:
        raise ValueError(f"geçersiz zaman dilimi: {timeframe} (geçerli: {', '.join(TIMEFRAME_MS)})")
    venue = exchange or str(getattr(client, "id", "ccxt"))
    page = page_size(venue)
    last_closed = (_now_ms(client) // step) * step - step  # open time of the newest closed candle
    pace = 0.0 if getattr(client, "enableRateLimit", False) else float(getattr(client, "rateLimit", 0) or 0) / 1000.0
    added = 0

    def fill(low: int, high: int) -> None:
        nonlocal added
        cursor = low
        while cursor <= high:
            limit = min(page, (high - cursor) // step + 1)
            rows = client.fetch_ohlcv(symbol, timeframe, since=cursor, limit=limit)
            fresh = [r for r in rows or [] if cursor <= int(r[0]) <= high]
            if not fresh:
                break
            added += store.insert(venue, symbol, timeframe, fresh)
            cursor = max(int(r[0]) for r in fresh) + step
            if progress is not None:
                progress(store.count(venue, symbol, timeframe))
            if pace > 0:
                sleep(pace)

    stored = store.bounds(venue, symbol, timeframe)
    if stored is None:
        fill(last_closed - (bars - 1) * step, last_closed)
        return added
    if stored[1] < last_closed:
        fill(stored[1] + step, last_closed)
    missing = bars - store.count(venue, symbol, timeframe)
    if backfill and missing > 0:
        first = stored[0]
        fill(first - missing * step, first - step)
    return added
