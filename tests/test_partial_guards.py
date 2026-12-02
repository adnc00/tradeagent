"""Staged take-profit guards: tp1 before the entry, a tp1 that executed nothing, a price already past
tp1, never loosening a better stop, and the chart's tp1 line."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from tradeagent import actions, cli, exits
from tradeagent.config import load_config
from tradeagent.journal import Journal
from tradeagent.models import OrderTicket
from tests.test_ccxt_broker import SYMBOL, FakeExchange, make_ticket
from tests.test_cli import StubMarketData, scanned_ticket_id, write_config
from tests.test_live_controls import holding
from tests.test_partial_exits import IDS, _after_tp1, _open_ticket, bar, paper, paper_ticket, staged
from tests.test_watch import Inbox

PANEL = Path(actions.__file__).with_name("panel.html")


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(StubMarketData, "price", None)
    monkeypatch.setattr(cli, "MarketData", StubMarketData)
    actions._BROKERS.clear()
    return load_config(write_config(tmp_path))


class Minutes:
    """1m candles that opened after ``start``; the entry (100) is never touched."""

    def __init__(self, start: datetime, highs: list[float]):
        index = pd.date_range(start, periods=len(highs), freq="1min")
        self.frame = pd.DataFrame(
            {"open": 101.0, "high": highs, "low": 100.8, "close": 101.0, "volume": 1.0}, index=index
        )

    def get_ohlcv(self, symbol, timeframe, limit=500):
        return self.frame


def _sent(cfg, broker, ticket: OrderTicket, minutes_ago: float = 10.0) -> Journal:
    journal = Journal(cfg.journal_path)
    orders = broker.place_bracket(ticket)
    journal._write_ticket(ticket, only_if_new=True)
    journal.mark_submitted(ticket, broker=broker.name, mode="live", orders=orders)
    moment = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    with journal._conn:
        journal._conn.execute("UPDATE tickets SET submitted_at = ? WHERE id = ?", (moment, ticket.id))
    return journal


# --- #16: a tp1 touch before the entry fills cancels the entry -------------------------------------------------


def test_target_touched_uses_the_nearer_tp1():
    since = datetime.now(UTC) - timedelta(minutes=10)
    data = Minutes(since + timedelta(minutes=1), [101.0, 102.5, 101.0])
    assert cli._target_touched(make_ticket(), since, data) is False  # target 106 not reached
    assert cli._target_touched(make_ticket(), since, data, tp1=102.0) is True
    assert cli._target_touched(make_ticket(), since, data, tp1=103.0) is False


def test_live_entry_is_cancelled_when_tp1_is_touched_first(cfg):
    fake = FakeExchange()
    broker = staged(fake)
    journal = _sent(cfg, broker, make_ticket())
    now = datetime.now(UTC)
    try:
        data = Minutes(now - timedelta(minutes=5), [101.0, 102.5, 101.0])
        ((ticket_id, reason),) = cli.expire_entries(broker, journal, cfg, data, now)
        assert ticket_id == "t-ccxt01" and "tp1" in reason
        assert journal.get_ticket("t-ccxt01").status == "canceled"
        for role in ("entry", "stop", "tp1", "take_profit"):
            assert fake.orders[IDS[role]]["status"] == "canceled", role
    finally:
        journal.close()


def test_without_a_tp1_leg_only_the_target_cancels(cfg):
    fake = FakeExchange()
    broker = staged(fake, partial_exit_pct=0.0)
    journal = _sent(cfg, broker, make_ticket())
    now = datetime.now(UTC)
    try:
        data = Minutes(now - timedelta(minutes=5), [101.0, 102.5, 101.0])
        assert cli.expire_entries(broker, journal, cfg, data, now) == []
        assert journal.get_ticket("t-ccxt01").status == "submitted"
    finally:
        journal.close()


def test_paper_cancels_a_pending_entry_when_tp1_is_touched_first(tmp_path):
    broker = paper(tmp_path)
    broker.place_bracket(paper_ticket())
    assert broker.feed_candle("BTC/USDT", bar(0, 101.0, 102.5, 100.9, 102.2)) == []
    assert broker.feed_candle("BTC/USDT", bar(5, 100.5, 100.6, 99.9, 100.2)) == []  # the pullback no longer fills
    (bracket,) = broker.brackets
    assert bracket.status == "canceled" and bracket.exit_reason == "tp1_first"
    journal = Journal(tmp_path / "j.sqlite")
    try:
        journal._write_ticket(paper_ticket(), only_if_new=True)
        cli.journal_paper_state(broker, journal)
        assert journal.get_ticket("t-paper01").status == "canceled"
        assert "tp1" in journal.get_ticket_notes("t-paper01")
    finally:
        journal.close()


def test_paper_cancels_a_pending_entry_when_the_target_is_touched_first(tmp_path):
    broker = paper(tmp_path)
    broker.place_bracket(paper_ticket(targets=[101.5]))  # too close for a tp1: a single take-profit
    broker.feed_candle("BTC/USDT", bar(0, 101.0, 101.6, 100.9, 101.2))
    (bracket,) = broker.brackets
    assert bracket.status == "canceled" and bracket.exit_reason == "target_first"


def test_paper_entry_and_tp1_in_one_candle_still_fills(tmp_path):
    broker = paper(tmp_path)
    broker.place_bracket(paper_ticket())
    fills = broker.feed_candle("BTC/USDT", bar(0, 100.5, 102.5, 99.9, 102.2))
    assert [f.kind for f in fills] == ["entry"] and broker.brackets[0].status == "open"


# --- #17: a triggered tp1 that executed nothing is not a fill --------------------------------------------------


def test_triggered_tp1_with_zero_filled_is_not_a_fill():
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    fake.orders[IDS["tp1"]].update(status="closed", filled=0.0, takeProfitPrice=102.0)
    holding(fake, contracts=1.234)
    assert broker.partial_fill(make_ticket()) is None


def test_without_a_filled_field_the_position_must_have_shrunk():
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    fake.orders[IDS["tp1"]].update(status="closed", takeProfitPrice=102.0)
    assert "filled" not in fake.orders[IDS["tp1"]]
    holding(fake, contracts=1.234)
    assert broker.partial_fill(make_ticket()) is None
    holding(fake, contracts=0.617)
    assert broker.partial_fill(make_ticket()) == (0.617, 102.0)
    fake.positions = []
    assert broker.partial_fill(make_ticket()) is None  # nothing to compare with: not counted


def test_manage_partials_ignores_a_tp1_that_executed_nothing(cfg):
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    fake.orders[IDS["entry"]]["status"] = "closed"
    fake.orders[IDS["tp1"]].update(status="closed", filled=0.0, takeProfitPrice=102.0)
    holding(fake, contracts=1.234)
    journal = _open_ticket(cfg)
    box = Inbox()
    try:
        cli.manage_partials(broker, journal, cfg, [box])
        assert box.alerts == [] and not journal.partial_done("t-ccxt01")
        assert fake.orders[IDS["stop"]]["status"] == "open"
    finally:
        journal.close()


# --- #18: a ticket whose price is already past tp1 is not sent ---------------------------------------------------

NOW = datetime(2026, 11, 25, 15, 0, tzinfo=UTC)


def guard_ticket(side: str = "long") -> OrderTicket:
    long = side == "long"
    return OrderTicket(
        id="t-g1", setup_id="s-g1", symbol="BTC/USDT", side=side, entry=100.0, stop=98.0 if long else 102.0,
        targets=[106.0] if long else [94.0], qty=1.0, fee_rate=0.001, created_at=NOW,
    )


@pytest.mark.parametrize("side,price,tp1", [("long", 103.0, 102.0), ("long", 102.0, 102.0), ("short", 97.0, 98.0)])
def test_price_past_tp1_is_a_hard_reason(cfg, side, price, tp1):
    hard, _ = cli.stale_split(guard_ticket(side), price, cfg, NOW, tp1=tp1)
    assert any("tp1" in reason for reason in hard)


@pytest.mark.parametrize("side,price,tp1", [("long", 101.5, 102.0), ("short", 98.5, 98.0), ("long", 103.0, None)])
def test_price_before_tp1_or_no_tp1_passes(cfg, side, price, tp1):
    assert cli.stale_split(guard_ticket(side), price, cfg, NOW, tp1=tp1) == ([], [])


def test_preparing_a_ticket_past_tp1_blocks_it(cfg, monkeypatch):
    ticket_id = scanned_ticket_id(cfg.source)
    journal = Journal(cfg.journal_path)
    try:
        ticket = journal.get_ticket(ticket_id)
        plan = exits.plan_for_ticket(ticket, cfg, None)
        assert plan is not None and plan.tp1_price < ticket.take_profit
        monkeypatch.setattr(StubMarketData, "price", (plan.tp1_price + ticket.take_profit) / 2)
        broker = cli.paper_broker(cfg)
        _, _, reasons = cli.prepare_ticket(ticket, broker, journal, cfg)
        assert any("tp1" in r for r in reasons)
        _, _, blocking, _ = cli.prepare_user_ticket(ticket, broker, journal, cfg)
        assert any("tp1" in r for r in blocking)
        assert any("tp1" in r for r in cli.recheck_after_confirmation(ticket, broker, journal, cfg, user=True))
    finally:
        journal.close()


# --- #20: the break-even move never cancels a better stop ----------------------------------------------------------


def test_break_even_keeps_a_better_user_stop_next_to_an_old_one(cfg):
    fake, broker = _after_tp1()
    fake.orders[IDS["stop"]]["stopLossPrice"] = 98.0
    fake.orders["p1-s"] = {
        "id": "xu", "clientOrderId": "p1-s", "symbol": SYMBOL, "status": "open", "type": "market", "side": "sell",
        "amount": 1.234, "price": None, "stopLossPrice": 101.5, "trigger": True, "reduceOnly": True,
    }
    journal = _open_ticket(cfg)
    box = Inbox()
    try:
        created = len(fake.created())
        cli.manage_partials(broker, journal, cfg, [box])
        assert len(fake.created()) == created
        assert fake.orders["p1-s"]["status"] == "open"
        assert journal.partial_done("t-ccxt01")
        assert "daha iyi" in box.alerts[0].body
    finally:
        journal.close()


# --- #15: the chart's tp1 line ----------------------------------------------------------------------------------------


def _manual(cfg, **overrides) -> OrderTicket:
    fields = dict(id="t-mtp1", setup_id="manual", symbol="BTC/USDT", side="long", entry=100.0, stop=95.0,
                  targets=[110.0], qty=0.0, leverage=1.0, market="spot", timeframe="elle",
                  reason="[kullanıcı] test", created_at=datetime.now(UTC))
    fields.update(overrides)
    ticket = OrderTicket(**fields)
    journal = Journal(cfg.journal_path)
    try:
        journal.save_user_ticket(ticket)
    finally:
        journal.close()
    return ticket


def _levels(cfg, ticket_id: str) -> dict:
    return actions.candles(cfg, False, {"symbol": "BTC/USDT", "ticket_id": ticket_id})["levels"]


def test_an_unsent_manual_ticket_draws_tp1_without_a_quantity(cfg):
    _manual(cfg)
    assert _levels(cfg, "t-mtp1")["tp1"] == pytest.approx(105.0)


def test_a_sent_ticket_draws_the_tp1_that_was_placed_until_it_filled(cfg):
    ticket = _manual(cfg, qty=1.0, stop=98.03, targets=[106.0])
    journal = Journal(cfg.journal_path)
    try:
        orders = staged(FakeExchange()).place_bracket(make_ticket(id="t-mtp1", symbol=SYMBOL, stop=98.03))
        assert [o.price for o in orders if o.role == "tp1"] == [101.9]  # tick-rounded on the venue
        journal.mark_submitted(ticket, broker="ccxt:binanceusdm", mode="live", orders=orders)
    finally:
        journal.close()
    assert _levels(cfg, "t-mtp1")["tp1"] == 101.9
    journal = Journal(cfg.journal_path)
    try:
        journal.mark_partial("t-mtp1", "kısmi kâr alındı")
    finally:
        journal.close()
    assert "tp1" not in _levels(cfg, "t-mtp1")


def test_a_ticket_sent_with_a_single_take_profit_draws_no_tp1(cfg):
    ticket = _manual(cfg, qty=1.234, stop=98.0, targets=[106.0])
    journal = Journal(cfg.journal_path)
    try:
        orders = staged(FakeExchange(), partial_exit_pct=0.0).place_bracket(make_ticket(id="t-mtp1"))
        journal.mark_submitted(ticket, broker="ccxt:binanceusdm", mode="live", orders=orders)
    finally:
        journal.close()
    assert "tp1" not in _levels(cfg, "t-mtp1")


def test_preview_hands_its_tp1_to_the_chart(cfg):
    ticket_id = scanned_ticket_id(cfg.source)
    body = actions.preview(cfg, False, {"ticket_id": ticket_id})
    journal = Journal(cfg.journal_path)
    try:
        plan = exits.plan_for_ticket(journal.get_ticket(ticket_id), cfg, None)
    finally:
        journal.close()
    assert plan is not None and body["tp1_price"] == pytest.approx(plan.tp1_price, rel=1e-3)
    html = PANEL.read_text(encoding="utf-8")
    assert re.search(r"showChart\(t\.symbol, \{[^}]*tp1: data\.tp1_price", html)
    assert re.search(r'"tp1" in known', html)  # the preview's own answer wins, also when it has no tp1
