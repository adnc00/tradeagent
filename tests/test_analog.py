"""Historical analog search ("benzer mum taraması"): shape vectors, search, outcomes, stats, signals, backtest."""

import time

import numpy as np
import pandas as pd
import pytest

from tradeagent import analog
from tradeagent.models import Side


def random_ohlc(n: int, *, seed: int = 1, start: float = 100.0, vol: float = 0.01, freq: str = "1h") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = start * np.exp(np.cumsum(rng.normal(0.0, vol, n)))
    open_ = np.concatenate(([start], close[:-1]))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, vol / 2, n)))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, vol / 2, n)))
    index = pd.date_range("2024-01-01", periods=n, freq=freq, tz="UTC")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": 1.0}, index=index)


PARAMS = analog.AnalogParams(top_n=50, horizon=12, max_distance=0.0, min_matches=10, min_edge=0.0)


# --- shape vectors -------------------------------------------------------------------------------------------


def test_shape_is_the_same_at_any_price_level():
    df = random_ohlc(300)
    scaled = df.copy()
    scaled[["open", "high", "low", "close"]] *= 37.5
    a = analog.prepare(df).vectors(3)
    b = analog.prepare(scaled).vectors(3)
    assert np.allclose(a[20:], b[20:])


def test_shape_is_the_same_at_any_volatility():
    df = random_ohlc(300)
    level = 90.0
    wild = df.copy()
    wild[["open", "high", "low", "close"]] = level + 3.0 * (df[["open", "high", "low", "close"]] - level)
    a = analog.prepare(df).vectors(4)
    b = analog.prepare(wild).vectors(4)
    assert np.allclose(a[20:], b[20:])


def test_shape_vector_has_four_numbers_per_candle_and_is_relative_to_the_first_open():
    df = random_ohlc(100)
    prepared = analog.prepare(df)
    vectors = prepared.vectors(2)
    assert vectors.shape == (100, 8)
    assert np.isnan(vectors[0]).all()  # no full window before the second candle
    end = 50
    assert vectors[end][0] == pytest.approx(0.0)  # the first open is the origin
    expected_close = (df["close"].iloc[end] - df["open"].iloc[end - 1]) / prepared.atr[end]
    assert vectors[end][7] == pytest.approx(expected_close)


def test_atr_is_causal():
    df = random_ohlc(200)
    full = analog.prepare(df).atr
    cut = analog.prepare(df.iloc[:120]).atr
    assert np.allclose(full[:120], cut, equal_nan=True)


# --- search ----------------------------------------------------------------------------------------------------


def test_search_finds_a_planted_copy_of_the_query():
    df = random_ohlc(2000, seed=3)
    k, length = 3, 30
    planted = df.iloc[400:400 + length].to_numpy()
    values = df.to_numpy().copy()
    values[-length:] = planted  # the last 30 candles repeat candles 400..429 exactly
    df = pd.DataFrame(values, index=df.index, columns=df.columns)
    result = analog.search(df, k, len(df) - 1, PARAMS)
    assert result.ends[0] == 400 + length - 1
    assert result.distances[0] == pytest.approx(0.0, abs=1e-9)


def test_search_never_uses_windows_that_overlap_or_whose_outcome_reaches_the_query():
    df = random_ohlc(1500, seed=4)
    for k in (2, 5):
        q = 900
        result = analog.search(df, k, q, PARAMS)
        assert result.count > 0
        # the match window [e-k+1, e] and its outcome (e, e+H] end before the query window [q-k+1, q] starts
        assert (result.ends + PARAMS.horizon <= q - k).all()


def test_search_result_does_not_depend_on_later_candles():
    df = random_ohlc(1500, seed=5)
    q = 1000
    full = analog.search(df, 3, q, PARAMS)
    cut = analog.search(df.iloc[: q + 1], 3, q, PARAMS)
    assert np.array_equal(full.ends, cut.ends)
    assert np.allclose(full.fwd, cut.fwd)


def test_overlapping_matches_are_deduplicated():
    df = random_ohlc(3000, seed=6)
    k = 4
    result = analog.search(df, k, len(df) - 1, analog.AnalogParams(top_n=200, horizon=10, max_distance=0.0))
    ends = np.sort(result.ends)
    assert result.count == 200
    assert (np.diff(ends) >= k).all()
    # the best match of each cluster is kept: the list is ordered best first
    assert (np.diff(result.distances) >= 0).all()


def test_max_distance_drops_poor_matches():
    df = random_ohlc(2000, seed=7)
    loose = analog.search(df, 3, len(df) - 1, analog.AnalogParams(top_n=100, horizon=10, max_distance=0.0))
    tight = analog.search(df, 3, len(df) - 1, analog.AnalogParams(top_n=100, horizon=10, max_distance=0.2))
    assert tight.count < loose.count
    assert (tight.distances <= 0.2).all()


def test_forward_path_is_measured_in_atr_of_the_match():
    df = random_ohlc(1500, seed=8)
    prepared = analog.prepare(df)
    result = analog.search(prepared, 3, 1200, PARAMS)
    e = int(result.ends[0])
    h = PARAMS.horizon
    entry, atr = df["close"].iloc[e], prepared.atr[e]
    after = df.iloc[e + 1 : e + h + 1]
    assert result.fwd[0] == pytest.approx((df["close"].iloc[e + h] - entry) / atr)
    assert result.up[0] == pytest.approx(max(0.0, (after["high"].max() - entry) / atr))
    assert result.down[0] == pytest.approx(max(0.0, (entry - after["low"].min()) / atr))


# --- first touch -----------------------------------------------------------------------------------------------


def test_first_touch_target_before_stop_wins():
    rel_high = np.array([[0.5, 2.1, 0.0]])
    rel_low = np.array([[-0.2, -0.3, -1.5]])
    r = analog.first_touch(rel_high, rel_low, np.array([0.0]), Side.LONG, stop_atr=1.0, target_atr=2.0)
    assert r.tolist() == [2.0]


def test_first_touch_same_candle_counts_as_a_loss():
    rel_high = np.array([[0.5, 2.5, 3.0]])
    rel_low = np.array([[-0.2, -1.2, 0.0]])
    r = analog.first_touch(rel_high, rel_low, np.array([1.0]), Side.LONG, stop_atr=1.0, target_atr=2.0)
    assert r.tolist() == [-1.0]


def test_first_touch_for_a_short_is_the_mirror():
    rel_high = np.array([[0.2, 0.4], [1.1, 0.0]])
    rel_low = np.array([[-1.6, -2.0], [0.0, -3.0]])
    r = analog.first_touch(rel_high, rel_low, np.array([-2.0, -3.0]), Side.SHORT, stop_atr=1.0, target_atr=1.5)
    assert r.tolist() == [1.5, -1.0]


def test_first_touch_without_a_hit_uses_the_return_at_the_horizon():
    rel_high = np.array([[0.5, 0.6]])
    rel_low = np.array([[-0.5, -0.6]])
    r = analog.first_touch(rel_high, rel_low, np.array([0.4]), Side.LONG, stop_atr=2.0, target_atr=3.0)
    assert r.tolist() == [pytest.approx(0.2)]


# --- statistics ------------------------------------------------------------------------------------------------


def make_result(fwd, up, down, rel_high=None, rel_low=None) -> analog.AnalogResult:
    fwd, up, down = (np.asarray(v, dtype=float) for v in (fwd, up, down))
    n = len(fwd)
    if rel_high is None:
        rel_high = np.repeat(up[:, None], 4, axis=1)
    if rel_low is None:
        rel_low = np.repeat(-down[:, None], 4, axis=1)
    return analog.AnalogResult(
        k=3, query_end=999, close=100.0, atr=2.0, bars=1000, horizon=4,
        ends=np.arange(n) * 10, times=np.arange(n) * 3_600_000, distances=np.linspace(0.0, 0.5, n),
        fwd=fwd, up=up, down=down, rel_high=np.asarray(rel_high, float), rel_low=np.asarray(rel_low, float),
    )


def test_stats_count_shares_and_the_edge_direction():
    fwd = [1.0] * 28 + [-1.0] * 12
    result = make_result(fwd, up=[2.0] * 40, down=[0.5] * 40)
    stats = analog.analog_stats(result, analog.AnalogParams(min_matches=30, min_edge=0.05))
    assert stats.count == 40
    assert stats.up_share == pytest.approx(0.7) and stats.down_share == pytest.approx(0.3)
    assert stats.side is Side.LONG
    assert stats.edge == pytest.approx(0.2)
    assert stats.median_return == pytest.approx(1.0)


def test_data_driven_stop_is_the_percentile_of_the_winners_adverse_excursion_plus_a_buffer():
    winners_mae = np.linspace(0.1, 1.0, 30)
    fwd = [1.0] * 30 + [-1.0] * 10
    down = list(winners_mae) + [3.0] * 10  # losers' adverse moves do not count
    result = make_result(fwd, up=[2.0] * 40, down=down)
    params = analog.AnalogParams(min_matches=30, min_edge=0.05, stop_percentile=90, stop_buffer_atr=0.1)
    stats = analog.analog_stats(result, params)
    assert stats.stop_atr == pytest.approx(np.percentile(winners_mae, 90) + 0.1)
    assert stats.winner_mae[2] == pytest.approx(np.percentile(winners_mae, 90))
    assert stats.mae[2] == pytest.approx(np.percentile(down, 90))  # all matches, for the record


def test_target_is_the_median_favourable_excursion_of_the_winners_and_capped():
    fwd = [1.0] * 30 + [-1.0] * 10
    result = make_result(fwd, up=[1.5] * 30 + [0.2] * 10, down=[0.3] * 40)
    stats = analog.analog_stats(result, analog.AnalogParams(min_matches=30, min_edge=0.05))
    assert stats.target_atr == pytest.approx(1.5)
    capped = analog.analog_stats(result, analog.AnalogParams(min_matches=30, min_edge=0.05, target_cap_atr=1.0))
    assert capped.target_atr == pytest.approx(1.0)


def test_too_few_matches_is_no_signal():
    result = make_result([1.0] * 20, up=[2.0] * 20, down=[0.2] * 20)
    stats = analog.analog_stats(result, analog.AnalogParams(min_matches=30))
    assert not stats.signal
    assert "20" in stats.reason and "30" in stats.reason


def test_no_clear_direction_is_no_signal():
    result = make_result([1.0] * 20 + [-1.0] * 20, up=[1.0] * 40, down=[1.0] * 40)
    stats = analog.analog_stats(result, analog.AnalogParams(min_matches=30, min_edge=0.05))
    assert not stats.signal
    assert "yön" in stats.reason.lower()


def test_negative_expectancy_is_no_signal():
    # most end higher, but on the way they all first dip far below: the stop is hit before the target
    n = 40
    rel_high = np.tile([0.1, 0.1, 0.1, 3.0], (n, 1))
    rel_low = np.tile([-5.0, -5.0, -5.0, 0.0], (n, 1))
    fwd = [0.5] * 30 + [-0.5] * 10
    result = make_result(fwd, up=[3.0] * n, down=[0.3] * 30 + [5.0] * 10, rel_high=rel_high, rel_low=rel_low)
    stats = analog.analog_stats(result, analog.AnalogParams(min_matches=30, min_edge=0.05))
    assert stats.expectancy_r < 0
    assert not stats.signal


def test_hit_rate_and_expectancy_for_given_levels():
    n = 40
    rel_high = np.tile([0.5, 2.5, 0.0, 0.0], (n, 1))
    rel_low = np.tile([-0.2, -0.2, -0.2, -0.2], (n, 1))
    rel_low[30:] = [-1.5, 0.0, 0.0, 0.0]  # 10 hit the stop first
    result = make_result([1.0] * n, up=[2.5] * n, down=[0.2] * 30 + [1.5] * 10, rel_high=rel_high, rel_low=rel_low)
    stats = analog.analog_stats(result, analog.AnalogParams(min_matches=30), side=Side.LONG, stop_atr=1.0, target_atr=2.0)
    assert stats.hit_rate == pytest.approx(0.75)
    assert stats.expectancy_r == pytest.approx(0.75 * 2.0 - 0.25)
    assert stats.break_even == pytest.approx(1.0 / 3.0)


# --- signals and multi-timeframe scan --------------------------------------------------------------------------


def trending_pattern_df(n: int = 6000, *, seed: int = 11, every: int = 60) -> pd.DataFrame:
    """Random candles with a planted pattern: three falling candles, always followed by a steady rise."""
    df = random_ohlc(n, seed=seed, vol=0.004)
    values = df[["open", "high", "low", "close"]].to_numpy().copy()
    for start in range(200, n - 40, every):
        base = values[start - 1, 3]
        for i in range(3):  # three candles down
            o = base * (1 - 0.006 * i)
            c = o * 0.994
            values[start + i] = [o, o * 1.0005, c * 0.9995, c]
        last = values[start + 2, 3]
        for j in range(1, 20):  # then up
            o = last * (1 + 0.003 * (j - 1))
            c = o * 1.003
            values[start + 2 + j] = [o, c * 1.0005, o * 0.9995, c]
        tail = values[start + 21, 3]
        follow = start + 22
        scale = tail / values[follow, 0]
        values[follow:] *= scale  # keep the series continuous after the planted block
    out = df.copy()
    out[["open", "high", "low", "close"]] = values
    return out


def test_signal_on_a_pattern_that_always_rises_is_long_with_a_stop_below_and_a_target_above():
    df = trending_pattern_df()
    start = len(df) - 400  # query on the last planted block's three down candles
    start = 200 + ((start - 200) // 60) * 60
    q = start + 2
    params = analog.AnalogParams(top_n=60, horizon=12, max_distance=0.0, min_matches=30, min_edge=0.05)
    signal = analog.signal_at(analog.prepare(df.iloc[: q + 1]), 3, q, params, symbol="BTC/USDT", timeframe="1h")
    assert signal is not None
    assert signal.side is Side.LONG
    assert signal.stop < signal.entry < signal.target
    assert signal.entry == pytest.approx(df["close"].iloc[q])
    assert signal.stats.expectancy_r > 0


def test_trailing_distance_is_a_percentage_between_0_1_and_10():
    df = trending_pattern_df()
    q = 200 + 60 * 80 + 2
    params = analog.AnalogParams(top_n=60, horizon=12, max_distance=0.0, min_matches=30, min_edge=0.05)
    signal = analog.signal_at(analog.prepare(df.iloc[: q + 1]), 3, q, params, symbol="X/USDT", timeframe="1h")
    assert signal is not None
    if signal.trail_pct is not None:
        assert 0.1 <= signal.trail_pct <= 10
        assert signal.entry < signal.trail_activation < signal.target
    no_trail = analog.signal_at(analog.prepare(df.iloc[: q + 1]), 3, q, params, symbol="X/USDT", timeframe="1h", trail=False)
    assert no_trail.trail_pct is None and no_trail.trail_activation is None


def test_multi_scan_returns_at_most_one_signal_per_symbol_sorted_by_expectancy():
    df = trending_pattern_df()
    q = 200 + 60 * 80 + 2
    frames = {"AAA/USDT": {"1h": df.iloc[: q + 1], "4h": df.iloc[: q + 1]}, "BBB/USDT": {"1h": random_ohlc(3000, seed=2)}}
    params = analog.AnalogParams(top_n=60, horizon=12, max_distance=0.0, min_matches=30, min_edge=0.05)
    signals = analog.multi_scan(frames, ks=(2, 3, 4), timeframes=("1h", "4h"), params=params)
    symbols = [s.symbol for s in signals]
    assert len(symbols) == len(set(symbols))
    assert "AAA/USDT" in symbols
    assert [s.stats.expectancy_r for s in signals] == sorted((s.stats.expectancy_r for s in signals), reverse=True)


def test_search_is_fast_enough_for_30000_candles():
    df = random_ohlc(30_000, seed=9)
    prepared = analog.prepare(df)
    started = time.perf_counter()
    for k in (2, 3, 4, 5):
        analog.search(prepared, k, len(df) - 1, analog.AnalogParams())
    assert (time.perf_counter() - started) / 4 < 1.0


def test_signal_summary_is_plain_json_data():
    df = trending_pattern_df()
    q = 200 + 60 * 80 + 2
    params = analog.AnalogParams(top_n=60, horizon=12, max_distance=0.0, min_matches=30, min_edge=0.05)
    signal = analog.signal_at(analog.prepare(df.iloc[: q + 1]), 3, q, params, symbol="X/USDT", timeframe="1h")
    import json

    summary = json.loads(json.dumps(signal.summary()))
    assert summary["kind"] == "strategy" and summary["k"] == 3 and summary["timeframe"] == "1h"
    assert summary["count"] == signal.stats.count and len(summary["matches"]) == 5
    assert summary["side"] == "long" and summary["stop_percentile"] == 90


# --- ICT confirmation ------------------------------------------------------------------------------------------


def test_ict_summary_rejects_when_history_is_clearly_against_the_ticket():
    df = trending_pattern_df()
    q = 200 + 60 * 80 + 2
    window = df.iloc[: q + 1]
    entry = float(window["close"].iloc[-1])
    atr = analog.prepare(window).atr[-1]
    params = analog.AnalogParams(top_n=60, horizon=12, max_distance=0.0, min_matches=30, min_edge=0.05)
    # a short against a pattern that always rose afterwards
    summary = analog.ict_summary(window, Side.SHORT, entry, entry + atr, entry - 2 * atr, ks=(3,), params=params, timeframe="1h")
    assert summary["status"] == "ok" and summary["count"] >= 30
    assert summary["verdict"] == "reject"
    reason = analog.reject_reason(summary)
    assert reason.startswith("Geçmiş benzerleri zayıf:")
    assert f"{summary['count']} benzerin %" in reason


def test_ict_summary_without_enough_history_never_rejects():
    df = random_ohlc(50)
    entry = float(df["close"].iloc[-1])
    params = analog.AnalogParams(top_n=50, horizon=12, max_distance=0.0, min_matches=30)
    summary = analog.ict_summary(df, Side.LONG, entry, entry * 0.99, entry * 1.02, ks=(2, 3), params=params, timeframe="1h")
    assert summary["count"] < 30
    assert summary["verdict"] != "reject"
    assert analog.no_data_summary("1h")["status"] == "no_data"


def test_turkish_possessive_suffix_for_percentages():
    assert [analog.percent_of(v) for v in (38, 40, 6, 100, 0, 3, 50)] == ["%38'i", "%40'ı", "%6'sı", "%100'ü", "%0'ı", "%3'ü", "%50'si"]


# --- walk-forward backtest -------------------------------------------------------------------------------------


def test_backtest_takes_trades_and_reports_r_statistics():
    df = trending_pattern_df(4000)
    params = analog.AnalogParams(top_n=40, horizon=12, max_distance=0.0, min_matches=20, min_edge=0.05)
    report = analog.backtest(df, 3, params, fee_rate=0.0005, warmup=1500, step=1)
    assert report.count == len(report.trades) > 0
    assert 0.0 <= report.win_rate <= 1.0
    assert report.max_drawdown_r >= 0.0
    for trade in report.trades:
        assert trade.exit_index > trade.index
        assert trade.reason in ("stop", "take_profit", "trail", "timeout")
    # trades never overlap: one position at a time
    for a, b in zip(report.trades, report.trades[1:]):
        assert b.index >= a.exit_index


def test_backtest_never_looks_ahead():
    """Changing the candles after a point must not change any decision taken (and closed) before it."""
    df = trending_pattern_df(4000)
    params = analog.AnalogParams(top_n=40, horizon=12, max_distance=0.0, min_matches=20, min_edge=0.05)
    cut = 3000
    future = df.copy()
    values = future[["open", "high", "low", "close"]].to_numpy(copy=True)
    values[cut:] = values[cut:][::-1] * 1.7  # a completely different future
    future[["open", "high", "low", "close"]] = values
    future["high"] = future[["open", "high", "low", "close"]].max(axis=1)
    future["low"] = future[["open", "high", "low", "close"]].min(axis=1)
    a = analog.backtest(df, 3, params, fee_rate=0.0005, warmup=1500)
    b = analog.backtest(future, 3, params, fee_rate=0.0005, warmup=1500)
    before_a = [t for t in a.trades if t.exit_index < cut]
    before_b = [t for t in b.trades if t.exit_index < cut]
    assert before_a and before_a == before_b


def test_backtest_charges_fees():
    df = trending_pattern_df(4000)
    params = analog.AnalogParams(top_n=40, horizon=12, max_distance=0.0, min_matches=20, min_edge=0.05)
    free = analog.backtest(df, 3, params, fee_rate=0.0, warmup=1500)
    paid = analog.backtest(df, 3, params, fee_rate=0.002, warmup=1500)
    assert paid.total_r < free.total_r
