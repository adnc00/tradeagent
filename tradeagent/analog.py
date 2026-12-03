"""Historical analog search ("benzer mum taraması"): what did price do after candles shaped like these?

Idea (from a trader who called it "the Google of charts"): take the last ``k`` closed
candles (k = 2..5), look up the most similar ``k``-candle windows in the same
symbol's own history (tens of thousands of candles) and measure what price did
over the next ``horizon`` candles. The majority direction is the signal; the
stop comes from the look-alikes themselves.

Shape vector (``PreparedHistory.vectors``): for the window ending at candle ``e``
each candle's open, high, low and close minus the window's first open, divided
by the ATR at ``e`` (simple mean of the true range over ``atr_period`` candles up
to and including ``e``; causal). The same shape at another price level or with
another volatility therefore gives the same vector. Body and wick proportions
are already contained in the four numbers per candle, so nothing else is added.
Similarity is the root-mean-square difference of two vectors (in ATR units, so
``max_distance`` means the same for every ``k``).

No look-ahead: a past window ending at ``e`` is a candidate only when its whole
outcome is known before the query window starts (``e + horizon <= q - k``);
overlapping matches (ends closer than ``k`` candles) are de-duplicated by keeping
the closest one.

Outcomes are measured in the match's own ATR from its last close: the return at
the horizon, the maximum favourable / adverse excursion (MFE / MAE) for a long and
for a short, and whether a target was touched before a stop (first touch on candle
highs and lows; both in the same candle counts as a loss, the order inside a
candle is unknown). The data-driven stop is a high percentile of the adverse
excursion of the look-alikes that ended in profit, plus a small buffer: deep
enough that the usual "dip first, then go" wick of the winners does not stop the
trade out.

Similar windows in one series are not independent observations, and a pattern
that worked in the past may not work in the future; the guards (``min_matches``,
``min_edge``, positive expectancy) only reduce the noise. ``backtest`` replays
the rule walk-forward on stored history before any money is at stake.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

from tradeagent.exits import TRAIL_PCT_RANGE
from tradeagent.history import TIMEFRAME_MS
from tradeagent.models import Side

KS = (2, 3, 4, 5)
TIMEFRAMES = ("5m", "15m", "30m", "1h", "4h")
MIN_STOP_ATR = 0.25  # a stop closer than a quarter ATR is noise, whatever the look-alikes say
MIN_TRAIL_ATR = 0.3
SHOWN_MATCHES = 5
MAX_HOLD_HORIZONS = 10  # backtest: a trade still open after 10 horizons is closed at the close


@dataclass(frozen=True, slots=True)
class AnalogParams:
    """Search and statistics settings (see the module docstring)."""

    top_n: int = 100
    horizon: int = 24
    max_distance: float = 0.6  # RMS distance in ATR units; 0 = no limit
    min_matches: int = 30
    min_edge: float = 0.05  # share of the look-alikes in the signal's direction minus 0.5
    stop_percentile: float = 90.0
    stop_buffer_atr: float = 0.1
    atr_period: int = 14
    target_cap_atr: float = 4.0


@dataclass(frozen=True, slots=True)
class AnalogConfig:
    """The ``analog`` section of the config file.

    ``strategy`` turns the look-alike signals into tickets of their own; ``filter_ict``
    rejects an ICT ticket whose look-alikes reached its target before its stop less
    often than its R:R needs. ``max_symbols`` caps the symbols the strategy evaluates
    each cycle (in the order the watch resolved them: volume ranking for ``--universe``)
    and ``max_open_positions`` the open tickets (any strategy) above which it opens none.
    """

    enabled: bool = True
    strategy: bool = False
    filter_ict: bool = True
    timeframes: tuple[str, ...] = TIMEFRAMES
    ks: tuple[int, ...] = KS
    history_bars: int = 30_000
    top_n: int = 100
    horizon_bars: int = 24
    min_matches: int = 30
    max_distance: float = 0.6
    min_edge: float = 0.05
    stop_percentile: float = 90.0
    stop_buffer_atr: float = 0.1
    trail: bool = True
    max_symbols: int = 40
    max_open_positions: int = 3

    def __post_init__(self) -> None:
        object.__setattr__(self, "timeframes", tuple(self.timeframes))
        object.__setattr__(self, "ks", tuple(self.ks))
        unknown = [t for t in self.timeframes if t not in TIMEFRAME_MS]
        if not self.timeframes or unknown:
            raise ValueError(f"timeframes geçersiz: {unknown or 'boş'} (geçerli: {', '.join(TIMEFRAME_MS)})")
        if not self.ks or any(isinstance(k, bool) or not isinstance(k, int) or not 2 <= k <= 10 for k in self.ks):
            raise ValueError(f"ks 2 ile 10 arasında tam sayılar olmalı (verilen {list(self.ks)!r})")
        ranges = (
            ("history_bars", 500, 200_000), ("top_n", 10, 1000), ("horizon_bars", 2, 500),
            ("min_matches", 5, 1000), ("max_symbols", 1, 500), ("max_open_positions", 1, 100),
        )
        for name, low, high in ranges:
            value = getattr(self, name)
            if not low <= value <= high:
                raise ValueError(f"{name} {low} ile {high} arasında olmalı (verilen {value!r})")
        floats = (
            ("max_distance", 0.0, 10.0), ("min_edge", 0.0, 0.5), ("stop_percentile", 50.0, 100.0),
            ("stop_buffer_atr", 0.0, 5.0),
        )
        for name, low, high in floats:
            value = getattr(self, name)
            if not (math.isfinite(value) and low <= value <= high):
                raise ValueError(f"{name} {low:g} ile {high:g} arasında olmalı (verilen {value!r})")
        if self.min_matches > self.top_n:
            raise ValueError("min_matches, top_n değerini aşamaz")

    def params(self) -> AnalogParams:
        return AnalogParams(
            top_n=self.top_n, horizon=self.horizon_bars, max_distance=self.max_distance,
            min_matches=self.min_matches, min_edge=self.min_edge, stop_percentile=self.stop_percentile,
            stop_buffer_atr=self.stop_buffer_atr,
        )


# --- prepared history and shape vectors --------------------------------------------------------------------------


def causal_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int) -> np.ndarray:
    """Simple mean of the true range over ``period`` candles ending at each candle (NaN before)."""
    n = len(close)
    out = np.full(n, np.nan)
    if n < period or period < 1:
        return out
    previous = np.concatenate(([np.nan], close[:-1]))
    true_range = np.fmax(high - low, np.fmax(np.abs(high - previous), np.abs(low - previous)))
    sums = np.cumsum(np.concatenate(([0.0], true_range)))
    out[period - 1 :] = (sums[period:] - sums[:-period]) / period
    return out


@dataclass(frozen=True, slots=True)
class PreparedHistory:
    """One symbol and timeframe as arrays, with the causal ATR and cached shape vectors per ``k``."""

    times: np.ndarray  # open time, ms since the epoch (UTC)
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    atr: np.ndarray
    _vectors: dict[int, np.ndarray] = field(default_factory=dict, repr=False, compare=False)

    def __len__(self) -> int:
        return len(self.close)

    def vectors(self, k: int) -> np.ndarray:
        """Row ``e`` is the shape vector of the window ending at candle ``e`` (NaN when undefined)."""
        cached = self._vectors.get(k)
        if cached is None:
            cached = _shape_vectors(self, k)
            self._vectors[k] = cached
        return cached


def _times_ms(index: pd.Index) -> np.ndarray:
    if not isinstance(index, pd.DatetimeIndex):
        raise ValueError("geçmiş verinin zaman damgası indeksi yok")
    moments = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
    return np.asarray(moments.as_unit("ms").asi8, dtype=np.int64)


def prepare(df: pd.DataFrame, atr_period: int = 14) -> PreparedHistory:
    """Arrays of an OHLC frame (oldest first) plus its causal ATR."""
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    close = df["close"].to_numpy(dtype=float)
    return PreparedHistory(
        times=_times_ms(df.index), open=df["open"].to_numpy(dtype=float), high=high, low=low, close=close,
        atr=causal_atr(high, low, close, atr_period),
    )


def _shape_vectors(history: PreparedHistory, k: int) -> np.ndarray:
    n = len(history)
    out = np.full((n, 4 * k), np.nan)
    if n < k:
        return out
    base = history.open[: n - k + 1, None]
    scale = history.atr[k - 1 :, None]
    with np.errstate(invalid="ignore", divide="ignore"):
        parts = [(sliding_window_view(values, k) - base) / scale for values in
                 (history.open, history.high, history.low, history.close)]
    rows = np.concatenate(parts, axis=1)
    rows[~(scale[:, 0] > 0)] = np.nan
    out[k - 1 :] = rows
    return out


# --- search ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AnalogResult:
    """The look-alikes of the window ending at ``query_end``, best first.

    ``fwd`` is the return at the horizon, ``up`` / ``down`` the largest move above / below
    the match's last close during the horizon (>= 0), ``rel_high`` / ``rel_low`` the path
    (candle highs / lows minus that close); all in the match's own ATR.
    """

    k: int
    query_end: int
    close: float
    atr: float
    bars: int
    horizon: int
    ends: np.ndarray
    times: np.ndarray
    distances: np.ndarray
    fwd: np.ndarray
    up: np.ndarray
    down: np.ndarray
    rel_high: np.ndarray
    rel_low: np.ndarray

    @property
    def count(self) -> int:
        return len(self.ends)

    @property
    def mean_distance(self) -> float:
        return float(self.distances.mean()) if self.count else math.inf


def _empty(history: PreparedHistory, k: int, q: int, horizon: int) -> AnalogResult:
    nothing = np.zeros(0)
    return AnalogResult(
        k=k, query_end=q, close=float(history.close[q]) if len(history) else math.nan,
        atr=float(history.atr[q]) if len(history) else math.nan, bars=len(history), horizon=horizon,
        ends=np.zeros(0, dtype=np.int64), times=np.zeros(0, dtype=np.int64), distances=nothing, fwd=nothing,
        up=nothing, down=nothing, rel_high=np.zeros((0, horizon)), rel_low=np.zeros((0, horizon)),
    )


def search(history: PreparedHistory | pd.DataFrame, k: int, query_end: int, params: AnalogParams) -> AnalogResult:
    """The ``params.top_n`` past windows most similar to the ``k`` candles ending at ``query_end``."""
    prepared = history if isinstance(history, PreparedHistory) else prepare(history, params.atr_period)
    n, horizon = len(prepared), params.horizon
    q = query_end + n if query_end < 0 else query_end
    if not 0 <= q < n:
        raise IndexError(f"query_end {query_end} geçmişin dışında ({n} mum)")
    vectors = prepared.vectors(k)
    query = vectors[q]
    last_end = q - k - horizon  # the whole outcome must be known before the query window starts
    if np.isnan(query).any() or last_end < k - 1:
        return _empty(prepared, k, q, horizon)
    candidates = vectors[: last_end + 1]
    with np.errstate(invalid="ignore"):
        distance = np.sqrt(np.mean((candidates - query) ** 2, axis=1))
    distance[np.isnan(distance)] = np.inf
    if params.max_distance > 0:
        distance[distance > params.max_distance] = np.inf
    blocked = np.zeros(len(distance), dtype=bool)
    chosen: list[int] = []
    for end in np.argsort(distance, kind="stable"):
        if not np.isfinite(distance[end]) or len(chosen) >= params.top_n:
            break
        if blocked[end]:
            continue
        chosen.append(int(end))
        blocked[max(0, end - k + 1) : end + k] = True
    if not chosen:
        return _empty(prepared, k, q, horizon)
    ends = np.asarray(chosen, dtype=np.int64)
    path = ends[:, None] + np.arange(1, horizon + 1)
    entry = prepared.close[ends][:, None]
    scale = prepared.atr[ends][:, None]
    rel_high = (prepared.high[path] - entry) / scale
    rel_low = (prepared.low[path] - entry) / scale
    return AnalogResult(
        k=k, query_end=q, close=float(prepared.close[q]), atr=float(prepared.atr[q]), bars=n, horizon=horizon,
        ends=ends, times=prepared.times[ends], distances=distance[ends],
        fwd=(prepared.close[ends + horizon] - entry[:, 0]) / scale[:, 0],
        up=np.maximum(rel_high.max(axis=1), 0.0), down=np.maximum(-rel_low.min(axis=1), 0.0),
        rel_high=rel_high, rel_low=rel_low,
    )


def first_touch(
    rel_high: np.ndarray, rel_low: np.ndarray, fwd: np.ndarray, side: Side, *, stop_atr: float, target_atr: float
) -> np.ndarray:
    """R of each path for a trade from the path's start with a stop and a target (ATR units).

    Target first: ``target / stop``; stop first or both in the same candle: -1; neither within the
    horizon: the return at the horizon in R, clipped to [-1, target / stop].
    """
    sign = Side(side).sign
    if sign > 0:
        hit_target, hit_stop = rel_high >= target_atr, rel_low <= -stop_atr
    else:
        hit_target, hit_stop = rel_low <= -target_atr, rel_high >= stop_atr
    horizon = rel_high.shape[1]
    target_at = np.where(hit_target.any(axis=1), hit_target.argmax(axis=1), horizon)
    stop_at = np.where(hit_stop.any(axis=1), hit_stop.argmax(axis=1), horizon)
    reward = target_atr / stop_atr
    timeout = np.clip(sign * np.asarray(fwd, dtype=float) / stop_atr, -1.0, reward)
    return np.where(target_at < stop_at, reward, np.where(stop_at < horizon, -1.0, timeout))


# --- statistics -------------------------------------------------------------------------------------------------


def _percentiles(values: np.ndarray) -> tuple[float, float, float]:
    if not len(values):
        return (math.nan, math.nan, math.nan)
    p50, p75, p90 = np.percentile(values, (50, 75, 90))
    return float(p50), float(p75), float(p90)


@dataclass(frozen=True, slots=True)
class AnalogStats:
    """What the look-alikes did, in the direction ``side`` (ATR units unless stated).

    ``edge`` = share that ended in ``side``'s favour minus 0.5. ``stop_atr`` is the
    data-driven stop (or the given one), ``target_atr`` the target (or the given one);
    ``hit_rate`` = share that reached the target before the stop; ``expectancy_r`` = mean R.
    ``signal`` is False with a Turkish ``reason`` when a guard fails.
    """

    count: int
    up_share: float
    down_share: float
    median_return: float
    mean_return: float
    side: Side
    edge: float
    mfe: tuple[float, float, float]
    mae: tuple[float, float, float]
    winner_mfe: tuple[float, float, float]
    winner_mae: tuple[float, float, float]
    stop_atr: float
    target_atr: float
    hit_rate: float
    expectancy_r: float
    mean_distance: float
    signal: bool
    reason: str

    @property
    def break_even(self) -> float:
        """Hit rate at which the trade breaks even: stop / (stop + target), fees left out."""
        total = self.stop_atr + self.target_atr
        return self.stop_atr / total if total > 0 and math.isfinite(total) else math.nan

    @property
    def share(self) -> float:
        return self.up_share if self.side is Side.LONG else self.down_share


def analog_stats(
    result: AnalogResult,
    params: AnalogParams,
    *,
    side: Side | None = None,
    stop_atr: float | None = None,
    target_atr: float | None = None,
) -> AnalogStats:
    """Statistics of ``result``. Without ``side`` the majority direction is used; without levels the
    data-driven stop and the default target (median MFE of the winners, capped) are used."""
    count = result.count
    fwd = result.fwd
    up_share = float((fwd > 0).mean()) if count else 0.0
    down_share = float((fwd < 0).mean()) if count else 0.0
    chosen = Side(side) if side is not None else (Side.LONG if up_share >= down_share else Side.SHORT)
    sign = chosen.sign
    favourable, adverse = (result.up, result.down) if sign > 0 else (result.down, result.up)
    winners = sign * fwd > 0
    share = up_share if sign > 0 else down_share
    edge = share - 0.5
    if stop_atr is None:
        stop_atr = math.nan
        if winners.any():
            percentile = float(np.percentile(adverse[winners], params.stop_percentile))
            stop_atr = max(percentile + params.stop_buffer_atr, MIN_STOP_ATR)
    if target_atr is None:
        target_atr = min(float(np.median(favourable[winners])), params.target_cap_atr) if winners.any() else math.nan
    levels_ok = count > 0 and math.isfinite(stop_atr) and math.isfinite(target_atr) and stop_atr > 0 and target_atr > 0
    if levels_ok:
        outcomes = first_touch(result.rel_high, result.rel_low, fwd, chosen, stop_atr=stop_atr, target_atr=target_atr)
        hit_rate = float(np.isclose(outcomes, target_atr / stop_atr).mean())
        expectancy = float(outcomes.mean())
    else:
        hit_rate = expectancy = math.nan
    if count < params.min_matches:
        reason = f"az benzer: {count} (en az {params.min_matches} gerekir)"
    elif edge < params.min_edge:
        reason = f"yön belirsiz: %{up_share * 100:.0f} yukarı, %{down_share * 100:.0f} aşağı"
    elif not levels_ok:
        reason = "kârla biten benzer yok; stop ve hedef hesaplanamadı"
    elif expectancy <= 0:
        reason = f"beklenti negatif ({expectancy:+.2f}R)"
    else:
        reason = ""
    return AnalogStats(
        count=count, up_share=up_share, down_share=down_share,
        median_return=float(np.median(fwd)) if count else math.nan, mean_return=float(fwd.mean()) if count else math.nan,
        side=chosen, edge=edge, mfe=_percentiles(favourable), mae=_percentiles(adverse),
        winner_mfe=_percentiles(favourable[winners]), winner_mae=_percentiles(adverse[winners]),
        stop_atr=float(stop_atr), target_atr=float(target_atr), hit_rate=hit_rate, expectancy_r=expectancy,
        mean_distance=result.mean_distance, signal=not reason, reason=reason,
    )


# --- signals ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AnalogSignal:
    """A look-alike trade: enter at the last close, stop and target from the look-alikes, optional trailing stop.

    ``trail_pct`` is the trailing stop's callback (percent of price, 0.1-10) and ``trail_activation``
    the price from which it follows; both ``None`` without a trailing stop.
    """

    symbol: str
    timeframe: str
    k: int
    side: Side
    stats: AnalogStats
    entry: float
    stop: float
    target: float
    atr: float
    trail_pct: float | None
    trail_activation: float | None
    bars: int
    close_time: int  # open time (ms) of the last closed candle the signal was computed on
    match_times: tuple[int, ...]
    horizon: int
    mean_distance: float
    stop_percentile: float
    stop_buffer_atr: float

    @property
    def expectancy(self) -> float:
        return self.stats.expectancy_r

    def summary(self) -> dict[str, Any]:
        """Compact, JSON-ready record stored with the ticket (journal) and shown to the user."""
        return {
            **_summary_core(self.stats, self.timeframe, self.k, self.bars, self.horizon),
            "kind": "strategy", "verdict": "signal", "reason": "",
            "stop_percentile": self.stop_percentile, "stop_buffer_atr": self.stop_buffer_atr,
            "trail_pct": self.trail_pct, "trail_activation": self.trail_activation,
            "matches": [int(t) for t in self.match_times],
        }


def _round(value: float, digits: int = 4) -> float | None:
    return round(float(value), digits) if math.isfinite(value) else None


def _summary_core(stats: AnalogStats, timeframe: str, k: int, bars: int, horizon: int) -> dict[str, Any]:
    return {
        "status": "ok", "timeframe": timeframe, "k": int(k), "bars": int(bars), "horizon": int(horizon),
        "count": int(stats.count), "side": stats.side.value, "share": _round(stats.share),
        "up_share": _round(stats.up_share), "down_share": _round(stats.down_share),
        "hit_rate": _round(stats.hit_rate), "break_even": _round(stats.break_even),
        "expectancy_r": _round(stats.expectancy_r), "stop_atr": _round(stats.stop_atr),
        "target_atr": _round(stats.target_atr), "mae_p90": _round(stats.winner_mae[2]),
        "mean_distance": _round(stats.mean_distance),
    }


def _trailing(stats: AnalogStats, entry: float, atr: float) -> tuple[float | None, float | None]:
    """Callback (percent) and activation price: the trail follows at the 75th percentile of the winners'
    adverse excursion and starts once price has gone that far, or half the target, in the trade's favour."""
    trail_atr = max(stats.winner_mae[1], MIN_TRAIL_ATR) if math.isfinite(stats.winner_mae[1]) else MIN_TRAIL_ATR
    activation_atr = max(trail_atr, 0.5 * stats.target_atr)
    if activation_atr >= stats.target_atr:
        return None, None
    low, high = TRAIL_PCT_RANGE
    pct = round(min(max(trail_atr * atr / entry * 100.0, low), high), 1)
    return pct, entry + stats.side.sign * activation_atr * atr


def signal_at(
    history: PreparedHistory,
    k: int,
    q: int,
    params: AnalogParams,
    *,
    symbol: str = "",
    timeframe: str = "",
    trail: bool = True,
) -> AnalogSignal | None:
    """The look-alike trade at candle ``q`` (using candles up to ``q`` only), or ``None`` (no signal)."""
    result = search(history, k, q, params)
    stats = analog_stats(result, params)
    if not stats.signal:
        return None
    entry, atr, sign = result.close, result.atr, stats.side.sign
    trail_pct, activation = _trailing(stats, entry, atr) if trail else (None, None)
    return AnalogSignal(
        symbol=symbol, timeframe=timeframe, k=k, side=stats.side, stats=stats, entry=entry,
        stop=entry - sign * stats.stop_atr * atr, target=entry + sign * stats.target_atr * atr, atr=atr,
        trail_pct=trail_pct, trail_activation=activation, bars=len(history), close_time=int(history.times[q]),
        match_times=tuple(int(t) for t in result.times[:SHOWN_MATCHES]), horizon=params.horizon,
        mean_distance=result.mean_distance, stop_percentile=params.stop_percentile,
        stop_buffer_atr=params.stop_buffer_atr,
    )


def multi_scan(
    history: Mapping[str, Mapping[str, pd.DataFrame]],
    *,
    ks: Sequence[int] = KS,
    timeframes: Sequence[str] = TIMEFRAMES,
    params: AnalogParams = AnalogParams(),
    trail: bool = True,
) -> list[AnalogSignal]:
    """Signals for ``{symbol: {timeframe: candles}}`` at each frame's last candle: at most one per
    symbol (the highest expectancy over its timeframes and ``ks``), best first."""
    best: dict[str, AnalogSignal] = {}
    for symbol, frames in history.items():
        for timeframe in timeframes:
            frame = frames.get(timeframe)
            if frame is None or len(frame) <= max(ks) + params.horizon + params.atr_period:
                continue
            prepared = prepare(frame, params.atr_period)
            for k in ks:
                signal = signal_at(prepared, k, len(prepared) - 1, params, symbol=symbol, timeframe=timeframe, trail=trail)
                if signal is not None and (symbol not in best or signal.expectancy > best[symbol].expectancy):
                    best[symbol] = signal
    return sorted(best.values(), key=lambda s: s.expectancy, reverse=True)


# --- confirmation of an ICT ticket --------------------------------------------------------------------------------


def no_data_summary(timeframe: str) -> dict[str, Any]:
    return {"status": "no_data", "kind": "ict", "timeframe": timeframe, "verdict": "info",
            "reason": "geçmiş veri yok"}


def ict_summary(
    df: pd.DataFrame,
    side: Side | str,
    entry: float,
    stop: float,
    target: float,
    *,
    ks: Sequence[int] = KS,
    params: AnalogParams = AnalogParams(),
    timeframe: str = "",
) -> dict[str, Any]:
    """How the look-alikes of the last candles treated a ticket's own stop and target (in ATR terms).

    The ``k`` with at least ``min_matches`` look-alikes and the smallest mean distance is used (else
    the one with the most). ``verdict`` is ``reject`` only with enough look-alikes whose target-before-
    stop rate is below the ticket's break-even rate stop / (stop + target); otherwise ``pass``.
    The look-alike paths start at the last close while the ticket waits at its limit entry: the stop
    and target distances are taken from the ticket's entry, an approximation.
    """
    if len(df) <= min(ks) + params.horizon + params.atr_period:
        return no_data_summary(timeframe)
    prepared = prepare(df, params.atr_period)
    atr = float(prepared.atr[-1])
    if not (math.isfinite(atr) and atr > 0):
        return no_data_summary(timeframe)
    results = [search(prepared, k, len(prepared) - 1, params) for k in ks]
    enough = [r for r in results if r.count >= params.min_matches]
    result = min(enough, key=lambda r: r.mean_distance) if enough else max(results, key=lambda r: r.count)
    chosen = Side(side)
    stats = analog_stats(result, params, side=chosen, stop_atr=abs(entry - stop) / atr,
                         target_atr=abs(target - entry) / atr)
    summary = {
        **_summary_core(stats, timeframe, result.k, len(prepared), params.horizon),
        "kind": "ict", "matches": [int(t) for t in result.times[:SHOWN_MATCHES]],
    }
    reject = stats.count >= params.min_matches and math.isfinite(stats.hit_rate) and stats.hit_rate < stats.break_even
    summary["verdict"] = "reject" if reject else "pass"
    summary["reason"] = reject_reason(summary) if reject else ""
    return summary


_UNITS = {0: "ı", 1: "i", 2: "si", 3: "ü", 4: "ü", 5: "i", 6: "sı", 7: "si", 8: "i", 9: "u"}
_TENS = {1: "u", 2: "si", 3: "u", 4: "ı", 5: "si", 6: "ı", 7: "i", 8: "i", 9: "ı"}


def percent_of(value: float) -> str:
    """``%38'i``: a rounded percentage with its Turkish possessive suffix (%40'ı, %6'sı, %100'ü)."""
    n = int(round(value))
    if n % 100 == 0 and n:
        suffix = "ü"
    elif n % 10:
        suffix = _UNITS[n % 10]
    elif n:
        suffix = _TENS[(n // 10) % 10]
    else:
        suffix = _UNITS[0]
    return f"%{n}'{suffix}"


def reject_reason(summary: Mapping[str, Any]) -> str:
    """The Turkish reason an ICT ticket is rejected by its look-alikes."""
    hit = (summary.get("hit_rate") or 0.0) * 100.0
    need = (summary.get("break_even") or 0.0) * 100.0
    return (
        f"Geçmiş benzerleri zayıf: {summary.get('count')} benzerin {percent_of(hit)} stoptan önce hedefe gitti "
        f"(bu R:R ile başabaş için en az %{need:.0f} gerekir)."
    )


# --- walk-forward backtest -------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BacktestTrade:
    index: int  # candle whose close was the entry
    exit_index: int
    side: Side
    entry: float
    stop: float
    target: float
    exit: float
    reason: str  # stop | take_profit | trail | timeout
    r: float


@dataclass(frozen=True, slots=True)
class BacktestReport:
    trades: list[BacktestTrade]
    evaluated: int

    @property
    def count(self) -> int:
        return len(self.trades)

    @property
    def win_rate(self) -> float:
        return sum(t.r > 0 for t in self.trades) / self.count if self.count else 0.0

    @property
    def avg_r(self) -> float:
        return self.total_r / self.count if self.count else 0.0

    @property
    def total_r(self) -> float:
        return float(sum(t.r for t in self.trades))

    @property
    def max_drawdown_r(self) -> float:
        peak = equity = drawdown = 0.0
        for trade in self.trades:
            equity += trade.r
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
        return drawdown


def _simulate(history: PreparedHistory, signal: AnalogSignal, start: int, max_hold: int) -> tuple[int, float, str]:
    """(exit candle, exit price, reason) of a trade entered at the close of ``start - 1``.

    Per candle, conservatively: the stop first, then the trailing stop (at the level set by the earlier
    candles), then the target; the trailing peak moves with this candle only for the next one.
    """
    long = signal.side is Side.LONG
    peak: float | None = None
    last = min(len(history) - 1, start + max_hold - 1)
    for i in range(start, last + 1):
        o, h, l = history.open[i], history.high[i], history.low[i]
        if (l <= signal.stop) if long else (h >= signal.stop):
            return i, (min(signal.stop, o) if long else max(signal.stop, o)), "stop"
        if peak is not None and signal.trail_pct is not None:
            level = peak * (1 - signal.trail_pct / 100.0) if long else peak * (1 + signal.trail_pct / 100.0)
            if (l <= level) if long else (h >= level):
                return i, (min(level, o) if long else max(level, o)), "trail"
        if (h >= signal.target) if long else (l <= signal.target):
            return i, (max(signal.target, o) if long else min(signal.target, o)), "take_profit"
        if signal.trail_activation is not None:
            if peak is None and ((h >= signal.trail_activation) if long else (l <= signal.trail_activation)):
                peak = h if long else l
            elif peak is not None:
                peak = max(peak, h) if long else min(peak, l)
    return last, float(history.close[last]), "timeout"


def backtest(
    df: pd.DataFrame,
    k: int,
    params: AnalogParams,
    *,
    fee_rate: float,
    warmup: int | None = None,
    step: int = 1,
    trail: bool = True,
) -> BacktestReport:
    """Walk forward over ``df``: at each candle (every ``step``) without an open trade, take the signal the
    strategy would have taken using only the candles up to that one, enter at its close and follow the
    candles until the stop, the trailing stop, the target or ``MAX_HOLD_HORIZONS`` horizons. R is net of
    ``fee_rate`` on both legs, with the risk measured like the risk engine (stop distance plus fees)."""
    prepared = prepare(df, params.atr_period)
    n = len(prepared)
    first = warmup if warmup is not None else max(params.top_n * 10, 1000)
    trades: list[BacktestTrade] = []
    evaluated = 0
    q = max(first, k + params.horizon + params.atr_period)
    while q < n - 1:
        evaluated += 1
        signal = signal_at(prepared, k, q, params, trail=trail)
        if signal is None:
            q += step
            continue
        exit_index, price, reason = _simulate(prepared, signal, q + 1, params.horizon * MAX_HOLD_HORIZONS)
        sign = signal.side.sign
        risk = abs(signal.entry - signal.stop) + 2.0 * fee_rate * signal.entry
        pnl = sign * (price - signal.entry) - fee_rate * (signal.entry + price)
        trades.append(BacktestTrade(
            index=q, exit_index=exit_index, side=signal.side, entry=signal.entry, stop=signal.stop,
            target=signal.target, exit=price, reason=reason, r=pnl / risk,
        ))
        q = exit_index
    return BacktestReport(trades=trades, evaluated=evaluated)
