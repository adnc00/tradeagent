"""Staged take-profit: the pure planner and its settings."""

import pytest

from tradeagent.config import ConfigError, ExecutionConfig, load_config
from tradeagent.exits import PartialPlan, partial_plan, plan_for_ticket
from tradeagent.models import OrderTicket, Side


def ticket(**overrides) -> OrderTicket:
    base = dict(
        id="t-x1", setup_id="s-x1", symbol="BTC/USDT:USDT", side=Side.LONG, entry=100.0, stop=98.0,
        targets=[106.0], qty=1.0, fee_rate=0.0005, market="futures",
    )
    base.update(overrides)
    return OrderTicket(**base)


def thousandths(qty: float) -> float:
    return int(qty * 1000 + 1e-9) / 1000


SETTINGS = ExecutionConfig()


def test_defaults_take_half_at_one_r_and_move_the_stop():
    assert (SETTINGS.partial_exit_pct, SETTINGS.partial_exit_r, SETTINGS.breakeven_after_partial) == (50.0, 1.0, True)


def test_long_plan_takes_half_at_one_r():
    plan = partial_plan(ticket(), SETTINGS, thousandths, 0.001, 0.0005)
    assert isinstance(plan, PartialPlan)
    assert plan.tp1_price == pytest.approx(102.0)
    assert (plan.qty1, plan.qty2) == (0.5, 0.5)
    assert plan.breakeven_price == pytest.approx(100.0 * (1 + 2 * 0.0005))
    assert (plan.pct, plan.r) == (50.0, 1.0)


def test_short_plan_is_the_mirror():
    plan = partial_plan(ticket(side=Side.SHORT, stop=102.0, targets=[94.0]), SETTINGS, thousandths, 0.001, 0.0005)
    assert plan is not None
    assert plan.tp1_price == pytest.approx(98.0)
    assert plan.breakeven_price == pytest.approx(100.0 * (1 - 2 * 0.0005))


def test_odd_quantities_are_split_on_the_venue_step():
    plan = partial_plan(ticket(qty=1.235), ExecutionConfig(partial_exit_pct=30.0, partial_exit_r=1.5), thousandths, 0.001, 0.0)
    assert plan is not None
    assert (plan.qty1, plan.qty2) == (0.37, 0.865)
    assert plan.tp1_price == pytest.approx(103.0)
    assert plan.breakeven_price == pytest.approx(100.0)


@pytest.mark.parametrize("target", [102.0, 101.0])
def test_tp1_at_or_beyond_the_target_means_a_single_take_profit(target):
    assert partial_plan(ticket(targets=[target]), SETTINGS, thousandths, 0.001, 0.0005) is None


def test_tiny_quantities_cannot_be_split():
    assert partial_plan(ticket(qty=0.001), SETTINGS, thousandths, 0.001, 0.0005) is None
    assert partial_plan(ticket(qty=0.003), SETTINGS, thousandths, 0.002, 0.0005) is None  # 0.001 + 0.002 < min


def test_zero_percent_switches_it_off_and_a_missing_stop_has_no_plan():
    assert partial_plan(ticket(), ExecutionConfig(partial_exit_pct=0.0), thousandths, 0.001, 0.0005) is None
    assert partial_plan(ticket(stop=None), SETTINGS, thousandths, 0.001, 0.0005) is None
    assert partial_plan(ticket(targets=[]), SETTINGS, thousandths, 0.001, 0.0005) is None


@pytest.mark.parametrize(
    "values", [{"partial_exit_pct": 5.0}, {"partial_exit_pct": 95.0}, {"partial_exit_r": 0.2}, {"partial_exit_r": 6.0}]
)
def test_out_of_range_settings_are_refused(values):
    with pytest.raises(ValueError):
        ExecutionConfig(**values)


def test_settings_load_from_yaml(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "execution:\n  partial_exit_pct: 40\n  partial_exit_r: 1.5\n  breakeven_after_partial: false\n", encoding="utf-8"
    )
    cfg = load_config(path)
    assert (cfg.execution.partial_exit_pct, cfg.execution.partial_exit_r) == (40.0, 1.5)
    assert cfg.execution.breakeven_after_partial is False
    path.write_text("execution:\n  partial_exit_pct: 120\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_example_config_documents_the_keys():
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / "config.example.yaml").read_text(encoding="utf-8")
    for key in ("partial_exit_pct", "partial_exit_r", "breakeven_after_partial"):
        assert key in text


class Venue:
    def normalize_qty(self, symbol, qty):
        return thousandths(qty)

    def min_qty(self, symbol):
        return 0.001


def test_plan_for_ticket_uses_the_config_and_the_venue(tmp_path):
    cfg = load_config(_config(tmp_path))
    plan = plan_for_ticket(ticket(qty=1.235), cfg, Venue())
    assert plan is not None and (plan.qty1, plan.qty2) == (0.617, 0.618)
    unrounded = plan_for_ticket(ticket(qty=1.235), cfg, None)
    assert unrounded is not None and unrounded.qty1 == pytest.approx(0.6175)


def test_plan_for_ticket_never_raises(tmp_path):
    class Broken(Venue):
        def normalize_qty(self, symbol, qty):
            raise RuntimeError("venue down")

    assert plan_for_ticket(ticket(), load_config(_config(tmp_path)), Broken()) is None


def _config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("mode: paper\n", encoding="utf-8")
    return path
