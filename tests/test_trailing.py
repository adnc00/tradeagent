"""Trailing stop leg of analog tickets: Binance TRAILING_STOP_MARKET via ccxt, and paper parity."""

from datetime import UTC, datetime, timedelta

import ccxt
import pytest

from tradeagent import cli
from tradeagent.brokers.base import BrokerError
from tradeagent.brokers.ccxt_broker import CcxtBroker, _role_of, client_order_ids
from tradeagent.brokers.paper import PaperBroker
from tradeagent.config import ExecutionConfig
from tradeagent.journal import Journal
from tradeagent.models import Candle, OrderTicket, Side
from tests.test_ccxt_broker import SYMBOL, FakeExchange, env_for, make_ticket
from tests.test_live_controls import holding
from tests.test_results import SENT, trade

IDS = client_order_ids("t-ccxt01")


class TrailingExchange(FakeExchange):
    """The fake venue, also knowing that a trailing-percent order is a conditional (algo) order."""

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        params = dict(params or {})
        if "trailingPercent" not in params:
            return super().create_order(symbol, type, side, amount, price, params)
        self.calls.append(("create_order", "trail", symbol, type, side, amount, price, params))
        effect = self.fail.get("trail")
        if isinstance(effect, Exception):
            raise effect
        order = {
            "id": f"x{len(self.calls)}", "clientOrderId": params["clientOrderId"], "symbol": symbol, "status": "open",
            "type": "trailing_stop_market", "side": side, "amount": amount, "price": None, "trigger": True,
            "reduceOnly": True,
        }
        self.orders[order["clientOrderId"]] = order
        return order


def trailing_ticket(**overrides) -> OrderTicket:
    return make_ticket(trail_pct=0.8, trail_activation=103.04, **overrides)


def broker_for(fake: FakeExchange, **settings) -> CcxtBroker:
    broker = CcxtBroker(
        "binanceusdm", testnet=True, allowlist=(SYMBOL,), env=env_for("binanceusdm"),
        partial_exit=ExecutionConfig(**settings),
    )
    broker._exchange = fake
    return broker


# --- ccxt: placing the trailing leg ---------------------------------------------------------------------------------


def test_trailing_leg_is_placed_reduce_only_before_the_entry_and_replaces_tp1():
    fake = TrailingExchange()
    results = broker_for(fake).place_bracket(trailing_ticket())
    roles = [c[1] for c in fake.created()]
    assert roles == ["stop", "take_profit", "trail", "entry"]  # no tp1 on a trailing ticket
    trail = fake.created()[2]
    assert trail[3:6] == ("market", "sell", 1.234)  # the whole quantity, closing side
    assert trail[7] == {
        "trailingPercent": 0.8, "trailingTriggerPrice": 103.0, "reduceOnly": True, "clientOrderId": IDS["trail"],
    }
    stop = fake.created()[0]
    assert stop[5] == 1.234 and stop[7]["stopLossPrice"] == 98.0  # the fixed stop always stays
    leg = next(r for r in results if r.role == "trail")
    assert (leg.id, leg.qty, leg.price, leg.type) == (IDS["trail"], 1.234, 103.0, "trailing_stop_market")


def test_short_trailing_leg_buys_and_activates_below_the_entry():
    fake = TrailingExchange()
    broker_for(fake).place_bracket(make_ticket(side=Side.SHORT, stop=102.0, targets=[94.0], trail_pct=1.2,
                                               trail_activation=97.05))
    trail = next(c for c in fake.created() if c[1] == "trail")
    assert trail[4] == "buy" and trail[7]["trailingTriggerPrice"] == 97.1 and trail[7]["trailingPercent"] == 1.2


@pytest.mark.parametrize("overrides", [
    dict(trail_pct=0.05, trail_activation=103.0),
    dict(trail_pct=12.0, trail_activation=103.0),
    dict(trail_pct=1.0, trail_activation=99.0),   # activation on the losing side
    dict(trail_pct=1.0, trail_activation=None),
])
def test_invalid_trailing_settings_send_nothing(overrides):
    fake = TrailingExchange()
    with pytest.raises(BrokerError):
        broker_for(fake).place_bracket(make_ticket(**overrides))
    assert fake.created() == []


def test_a_rejected_trailing_leg_rolls_back_the_stop_and_the_target():
    fake = TrailingExchange(fail={"trail": ccxt.InvalidOrder("callbackRate invalid")})
    with pytest.raises(BrokerError, match="trail"):
        broker_for(fake).place_bracket(trailing_ticket())
    assert fake.orders[IDS["stop"]]["status"] == "canceled"
    assert fake.orders[IDS["take_profit"]]["status"] == "canceled"
    assert all(c[1] != "entry" for c in fake.created())


def test_the_trailing_order_is_recognised_by_id_and_by_type():
    assert _role_of({"clientOrderId": IDS["trail"], "type": "trailing_stop_market"}) == "trail"
    assert _role_of({"clientOrderId": None, "type": "TRAILING_STOP_MARKET"}) == "trail"
    assert _role_of({"clientOrderId": IDS["stop"], "type": "stop_market"}) == "stop"


def test_open_orders_list_the_trailing_leg():
    fake = TrailingExchange()
    broker = broker_for(fake)
    broker.place_bracket(trailing_ticket())
    assert sorted(o.role for o in broker.get_open_orders(SYMBOL)) == ["entry", "stop", "take_profit", "trail"]


def test_reconcile_cancels_a_leftover_trailing_leg():
    fake = TrailingExchange()
    broker = broker_for(fake)
    ticket = trailing_ticket()
    broker.place_bracket(ticket)
    fake.orders[IDS["entry"]]["status"] = "closed"
    fake.orders[IDS["stop"]]["status"] = "closed"
    assert broker.reconcile_ticket(ticket) == "closed"
    assert fake.orders[IDS["trail"]]["status"] == "canceled"


def test_tickets_without_trailing_never_look_the_leg_up():
    fake = TrailingExchange()
    broker = broker_for(fake)
    ticket = make_ticket()
    broker.place_bracket(ticket)
    fake.orders[IDS["entry"]]["status"] = "canceled"
    broker.reconcile_ticket(ticket)
    assert not [c for c in fake.calls if c[0] == "fetch_order" and c[1] == IDS["trail"]]


def test_cancel_entry_takes_the_trailing_leg_away():
    fake = TrailingExchange()
    broker = broker_for(fake)
    broker.place_bracket(trailing_ticket())
    assert broker.cancel_entry(trailing_ticket()) == "canceled"
    assert fake._open(SYMBOL, True) == [] and fake._open(SYMBOL, False) == []


def test_orphan_trailing_leg_is_cleaned_up():
    fake = TrailingExchange()
    broker = broker_for(fake)
    broker.place_bracket(trailing_ticket())
    fake.orders[IDS["entry"]]["status"] = "canceled"
    assert broker.cancel_orphans() == [SYMBOL]
    assert fake.orders[IDS["trail"]]["status"] == "canceled"


def test_moving_the_stop_keeps_the_trailing_leg():
    fake = TrailingExchange()
    broker = broker_for(fake)
    broker.place_bracket(trailing_ticket())
    holding(fake)
    broker.set_protection(SYMBOL, stop=99.0, take_profit=None)
    assert fake.orders[IDS["trail"]]["status"] == "open"
    assert fake.orders[IDS["stop"]]["status"] == "canceled"


def test_a_full_close_and_the_kill_switch_cancel_the_trailing_leg():
    fake = TrailingExchange()
    broker = broker_for(fake)
    broker.place_bracket(trailing_ticket())
    fake.orders[IDS["entry"]]["status"] = "closed"
    assert broker.cancel_all() >= 1
    assert fake.orders[IDS["trail"]]["status"] == "canceled"


def test_result_of_a_trailing_exit_says_so():
    fake = TrailingExchange()
    fake.fetch_my_trades = lambda symbol=None, since=None, limit=None, params=None: [
        trade(1, "buy", 1.234, 100.0, fee=0.06), trade(40, "sell", 1.234, 103.9, pnl="4.81", fee=0.06),
    ]
    fake.orders[IDS["trail"]] = {
        "id": "x-tr", "clientOrderId": IDS["trail"], "symbol": SYMBOL, "status": "closed", "type": "trailing_stop_market",
        "side": "sell", "amount": 1.234, "filled": 1.234, "average": 103.9, "trigger": True, "reduceOnly": True,
    }
    result = broker_for(fake).ticket_result(trailing_ticket(), SENT)
    assert result.status == "closed" and result.exit_reason == "trail"
    assert result.pnl == pytest.approx(4.81 - 0.12)


# --- paper: the same trailing exit, simulated ---------------------------------------------------------------------------


T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def bar(minutes: int, o: float, h: float, low: float, c: float) -> Candle:
    return Candle(ts=T0 + timedelta(minutes=minutes), open=o, high=h, low=low, close=c)


def paper_trailing(tmp_path, **overrides) -> tuple[PaperBroker, OrderTicket]:
    fields = dict(id="t-pt1", setup_id="analog:1h:k3:x", symbol="BTC/USDT", side="long", entry=100.0, stop=98.0,
                  targets=[106.0], qty=10.0, risk_pct=1.0, fee_rate=0.001, market="spot", trail_pct=1.0,
                  trail_activation=102.0)
    fields.update(overrides)
    broker = PaperBroker(tmp_path / "paper.json", initial_equity=10_000.0, partial_exit=ExecutionConfig(),
                         clock=lambda: T0 - timedelta(minutes=1))
    return broker, OrderTicket(**fields)


def test_paper_trailing_ticket_has_no_tp1_and_lists_the_trailing_leg(tmp_path):
    broker, ticket = paper_trailing(tmp_path)
    orders = broker.place_bracket(ticket)
    assert [o.role for o in orders] == ["entry", "stop", "take_profit", "trail"]
    trail = orders[-1]
    assert (trail.qty, trail.price) == (10.0, 102.0)


def test_paper_trailing_stop_follows_the_peak_and_locks_in_profit(tmp_path):
    broker, ticket = paper_trailing(tmp_path)
    broker.place_bracket(ticket)
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))   # entry fills at 100
    assert broker.feed_candle("BTC/USDT", bar(5, 100.2, 102.5, 100.1, 102.3)) == []  # activates, peak 102.5
    assert broker.feed_candle("BTC/USDT", bar(10, 102.3, 104.0, 102.2, 103.8)) == []  # peak 104 (level 101.475 not hit)
    (fill,) = broker.feed_candle("BTC/USDT", bar(15, 103.5, 103.6, 102.5, 102.7))  # trail level 104 * 0.99 = 102.96
    assert fill.kind == "trail" and fill.price == pytest.approx(102.96)
    (bracket,) = broker.brackets
    assert bracket.status == "closed" and bracket.exit_reason == "trail" and bracket.pnl > 0


def test_paper_trailing_never_triggers_before_activation(tmp_path):
    broker, ticket = paper_trailing(tmp_path)
    broker.place_bracket(ticket)
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    assert broker.feed_candle("BTC/USDT", bar(5, 100.2, 101.9, 99.0, 99.5)) == []  # below activation: only the stop counts
    (fill,) = broker.feed_candle("BTC/USDT", bar(10, 99.5, 99.6, 97.5, 97.8))
    assert fill.kind == "stop"


def test_paper_trailing_short_is_the_mirror_and_gaps_fill_at_the_open(tmp_path):
    broker, ticket = paper_trailing(tmp_path, side="short", stop=102.0, targets=[94.0], trail_activation=98.0,
                                    market="futures", leverage=2.0)
    broker.place_bracket(ticket)
    broker.feed_candle("BTC/USDT", bar(0, 99.5, 100.1, 99.4, 99.8))    # entry fills at 100
    broker.feed_candle("BTC/USDT", bar(5, 99.8, 99.9, 97.0, 97.2))     # activates, trough 97
    (fill,) = broker.feed_candle("BTC/USDT", bar(10, 98.5, 98.9, 98.2, 98.6))  # level 97.97; gapped above: the open
    assert fill.kind == "trail" and fill.price == pytest.approx(98.5)


def test_paper_target_still_wins_when_reached_first(tmp_path):
    broker, ticket = paper_trailing(tmp_path)
    broker.place_bracket(ticket)
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    (fill,) = broker.feed_candle("BTC/USDT", bar(5, 100.2, 106.5, 100.1, 106.2))
    assert fill.kind == "take_profit"


def test_paper_trailing_state_survives_a_reload_and_reaches_the_journal(tmp_path):
    broker, ticket = paper_trailing(tmp_path)
    broker.place_bracket(ticket)
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    broker.feed_candle("BTC/USDT", bar(5, 100.2, 103.0, 100.1, 102.8))
    again = PaperBroker(tmp_path / "paper.json", initial_equity=10_000.0)
    assert again.brackets[0].trail_peak == 103.0
    again.feed_candle("BTC/USDT", bar(10, 102.8, 102.9, 101.0, 101.2))
    journal = Journal(tmp_path / "j.sqlite")
    try:
        journal.save_ticket(ticket)
        journal.set_ticket_status(ticket.id, "submitted")
        cli.journal_paper_state(again, journal)
        row = journal.ticket_row(ticket.id)
        assert row["status"] == "closed" and "trail" in row["notes"]
        assert any(f["kind"] == "trail" and f["reason"] == "iz süren stop" for f in journal.fills_for(ticket.id))
    finally:
        journal.close()
