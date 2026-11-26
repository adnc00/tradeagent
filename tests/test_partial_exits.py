"""Staged take-profit on the venues: ccxt legs, the break-even move, paper parity, results and texts."""

from datetime import UTC, datetime, timedelta

import ccxt
import pytest

from tradeagent import actions, cli, explain
from tradeagent.brokers.base import BrokerError
from tradeagent.brokers.ccxt_broker import CcxtBroker, client_order_ids
from tradeagent.brokers.paper import PaperBroker
from tradeagent.config import ExecutionConfig, load_config
from tradeagent.exits import PartialPlan, partial_plan
from tradeagent.journal import Journal
from tradeagent.models import Candle, OrderTicket, Side
from tests.test_ccxt_broker import SYMBOL, FakeExchange, env_for, make_ticket
from tests.test_cli import StubMarketData, scanned_ticket_id, write_config
from tests.test_live_controls import holding
from tests.test_results import SENT, trade, with_trades
from tests.test_watch import Inbox

IDS = client_order_ids("t-ccxt01")


def staged(fake: FakeExchange, **settings) -> CcxtBroker:
    broker = CcxtBroker(
        "binanceusdm", testnet=True, allowlist=(SYMBOL,), env=env_for("binanceusdm"),
        partial_exit=ExecutionConfig(**settings),
    )
    broker._exchange = fake
    return broker


def fail_tp1(fake: FakeExchange, effect=None) -> None:
    original = fake.create_order

    def create(symbol, type, side, amount, price=None, params=None):
        if str((params or {}).get("clientOrderId") or "").endswith("-t1"):
            fake.calls.append(("create_order", "tp1", symbol, type, side, amount, price, dict(params or {})))
            if effect == "interrupt":
                raise KeyboardInterrupt
            raise ccxt.InvalidOrder("tp1 refused")
        return original(symbol, type, side, amount, price, params)

    fake.create_order = create


# --- ccxt: placing the legs -----------------------------------------------------------------------------------


def test_staged_bracket_places_stop_tp1_target_then_entry():
    fake = FakeExchange()
    results = staged(fake).place_bracket(make_ticket())
    calls = fake.created()
    assert [c[7]["clientOrderId"] for c in calls] == [IDS["stop"], IDS["tp1"], IDS["take_profit"], IDS["entry"]]
    assert [c[5] for c in calls] == [1.234, 0.617, 0.617, 1.234]
    assert calls[1][3:5] == ("market", "sell")
    assert calls[1][7] == {"takeProfitPrice": 102.0, "reduceOnly": True, "clientOrderId": IDS["tp1"]}
    assert calls[2][7]["takeProfitPrice"] == 106.0
    assert [(r.role, r.qty, r.price) for r in results] == [
        ("entry", 1.234, 100.0), ("stop", 1.234, 98.0), ("tp1", 0.617, 102.0), ("take_profit", 0.617, 106.0)
    ]
    assert IDS["tp1"] == "t-ccxt01-t1"
    assert all(len(v) <= 36 for v in client_order_ids("t-" + "f" * 30).values())


def test_short_tp1_sits_below_the_entry():
    fake = FakeExchange()
    staged(fake).place_bracket(make_ticket(side=Side.SHORT, stop=102.0, targets=[94.0]))
    tp1 = fake.created()[1]
    assert tp1[4] == "buy" and tp1[7]["takeProfitPrice"] == 98.0


def test_too_small_to_split_means_a_single_take_profit():
    fake = FakeExchange()
    results = staged(fake).place_bracket(make_ticket(qty=0.001, targets=[106.0]))
    assert [r.role for r in results] == ["entry", "stop", "take_profit"]
    assert len(fake.created()) == 3


def test_switched_off_means_the_old_bracket():
    fake = FakeExchange()
    results = staged(fake, partial_exit_pct=0.0).place_bracket(make_ticket())
    assert [r.role for r in results] == ["entry", "stop", "take_profit"]
    assert fake.created()[1][5] == 1.234


def test_rejected_tp1_rolls_back_the_stop():
    fake = FakeExchange()
    fail_tp1(fake)
    with pytest.raises(BrokerError, match="iptal edildi") as info:
        staged(fake).place_bracket(make_ticket())
    assert "tp1" in str(info.value)
    assert fake._open(SYMBOL, True) == [] and [c[1] for c in fake.created()] == ["stop", "tp1"]


def test_rejected_entry_cancels_tp1_too():
    fake = FakeExchange(fail={"entry": ccxt.InsufficientFunds("margin")})
    with pytest.raises(BrokerError, match="iptal edildi"):
        staged(fake).place_bracket(make_ticket())
    assert [c[2] for c in fake.cancels()] == [{"trigger": True}] * 3
    assert fake._open(SYMBOL, True) == []


def test_ctrl_c_at_tp1_removes_the_stop():
    fake = FakeExchange()
    fail_tp1(fake, "interrupt")
    with pytest.raises(KeyboardInterrupt):
        staged(fake).place_bracket(make_ticket())
    assert fake._open(SYMBOL, True) == []


def test_tp1_is_listed_with_its_role():
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    assert sorted(o.role for o in broker.get_open_orders()) == ["entry", "stop", "take_profit", "tp1"]


# --- ccxt: moving protection, cleaning up -------------------------------------------------------------------------


def test_moving_the_target_keeps_tp1_and_covers_only_the_rest():
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    holding(fake)
    legs = broker.set_protection(SYMBOL, stop=99.0, take_profit=110.0)
    assert [(leg.role, leg.qty) for leg in legs] == [("stop", 1.234), ("take_profit", 0.617)]
    assert [c[5] for c in fake.created()[-2:]] == [1.234, 0.617]
    assert fake.orders[IDS["tp1"]]["status"] == "open"
    assert fake.orders[IDS["stop"]]["status"] == "canceled" and fake.orders[IDS["take_profit"]]["status"] == "canceled"


def test_after_tp1_filled_the_new_target_covers_the_whole_rest():
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    fake.orders[IDS["tp1"]]["status"] = "closed"
    holding(fake, contracts=0.617)
    legs = broker.set_protection(SYMBOL, stop=None, take_profit=110.0)
    assert [(leg.role, leg.qty) for leg in legs] == [("take_profit", 0.617)]


def test_reconcile_cleans_up_tp1_with_the_other_legs():
    fake = FakeExchange()
    broker = staged(fake)
    ticket = make_ticket()
    broker.place_bracket(ticket)
    fake.orders[IDS["entry"]]["status"] = "closed"
    fake.orders[IDS["stop"]]["status"] = "closed"
    assert broker.reconcile_ticket(ticket) == "closed"
    assert fake.orders[IDS["tp1"]]["status"] == "canceled"
    assert fake.orders[IDS["take_profit"]]["status"] == "canceled"


def test_cancel_entry_takes_tp1_away():
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    assert broker.cancel_entry(make_ticket()) == "canceled"
    assert fake._open(SYMBOL, True) == [] and fake._open(SYMBOL, False) == []


def test_orphan_tp1_is_cleaned_up_and_a_full_close_cancels_it():
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    fake.orders[IDS["entry"]]["status"] = "canceled"
    assert broker.cancel_orphans() == [SYMBOL]
    assert fake.orders[IDS["tp1"]]["status"] == "canceled"


def test_a_full_close_cancels_tp1_and_a_half_close_keeps_it():
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    holding(fake)
    broker.close_position(SYMBOL, 0.5)
    assert fake.orders[IDS["tp1"]]["status"] == "open"  # reduce-only: it can only shrink what is left
    original = fake.create_order

    def create(symbol, type, side, amount, price=None, params=None):
        order = original(symbol, type, side, amount, price, params)
        if (params or {}).get("reduceOnly") and not {"stopLossPrice", "takeProfitPrice"} & set(params or {}):
            fake.positions = []
        return order

    fake.create_order = create
    broker.close_position(SYMBOL, 1.0)
    assert fake.orders[IDS["tp1"]]["status"] == "canceled"


def test_plan_for_ticket_asks_the_live_broker_for_its_rounded_plan(tmp_path):
    from tradeagent.exits import plan_for_ticket

    cfg = load_config(write_config(tmp_path))
    plan = plan_for_ticket(make_ticket(stop=98.03), cfg, staged(FakeExchange()))
    assert plan is not None and plan.tp1_price == 101.9  # 101.97 rounded toward the entry on a 0.1 tick


def test_partial_fill_reports_the_filled_tp1():
    fake = FakeExchange()
    broker = staged(fake)
    ticket = make_ticket()
    broker.place_bracket(ticket)
    assert broker.partial_fill(ticket) is None
    fake.orders[IDS["tp1"]].update(status="closed", filled=0.617, average=102.05)
    assert broker.partial_fill(ticket) == (0.617, 102.05)
    assert broker.partial_fill(make_ticket(id="t-other")) is None


# --- ccxt: the result ----------------------------------------------------------------------------------------------


def _tp1_filled(fake: FakeExchange) -> None:
    fake.orders[IDS["tp1"]] = {
        "id": "x-tp1", "clientOrderId": IDS["tp1"], "symbol": SYMBOL, "status": "closed", "type": "market",
        "side": "sell", "amount": 0.617, "filled": 0.617, "price": None, "takeProfitPrice": 102.0,
        "trigger": True, "reduceOnly": True,
    }


def test_tp1_then_break_even_is_a_partial_result():
    fake = with_trades([
        trade(1, "buy", 1.234, 100.0, fee=0.06),
        trade(5, "sell", 0.617, 102.0, pnl="1.234", fee=0.03),
        trade(9, "sell", 0.617, 100.1, pnl="0.0617", fee=0.03),
    ])
    _tp1_filled(fake)
    result = staged(fake).ticket_result(make_ticket(), SENT)
    assert result.status == "closed" and result.exit_reason == "partial"
    assert result.pnl == pytest.approx(1.234 + 0.0617 - 0.12)
    assert result.closed_at == SENT + timedelta(minutes=9)


def test_tp1_then_target_is_a_take_profit():
    fake = with_trades([
        trade(1, "buy", 1.234, 100.0, fee=0.06),
        trade(5, "sell", 0.617, 102.0, pnl="1.234", fee=0.03),
        trade(30, "sell", 0.617, 106.0, pnl="3.702", fee=0.03),
    ])
    _tp1_filled(fake)
    assert staged(fake).ticket_result(make_ticket(), SENT).exit_reason == "take_profit"


def test_tp1_then_the_original_stop_is_a_stop():
    fake = with_trades([
        trade(1, "buy", 1.234, 100.0),
        trade(5, "sell", 0.617, 102.0, pnl="1.234"),
        trade(9, "sell", 0.617, 98.0, pnl="-1.234"),
    ])
    _tp1_filled(fake)
    assert staged(fake).ticket_result(make_ticket(), SENT).exit_reason == "stop"


def test_result_lookup_failure_falls_back_to_the_plain_reason():
    fake = with_trades([trade(1, "buy", 1.234, 100.0), trade(5, "sell", 1.234, 106.0, pnl="7.404")])
    fake.lookup_fails = True
    assert staged(fake).ticket_result(make_ticket(), SENT).exit_reason == "take_profit"


# --- the break-even move in the watch cycle -----------------------------------------------------------------------------


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(StubMarketData, "price", None)
    monkeypatch.setattr(cli, "MarketData", StubMarketData)
    actions._BROKERS.clear()
    return load_config(write_config(tmp_path))


def _open_ticket(cfg) -> Journal:
    journal = Journal(cfg.journal_path)
    ticket = make_ticket()
    journal._write_ticket(ticket, only_if_new=True)
    with journal._conn:
        journal._conn.execute(
            "UPDATE tickets SET status='open', broker='ccxt:binanceusdm', mode='live', submitted_at=? WHERE id=?",
            (SENT.isoformat(), ticket.id),
        )
    return journal


def _after_tp1(mark: float = 102.8):
    fake = FakeExchange()
    broker = staged(fake)
    broker.place_bracket(make_ticket())
    fake.orders[IDS["entry"]]["status"] = "closed"
    fake.orders[IDS["tp1"]].update(status="closed", filled=0.617, average=102.0)
    holding(fake, contracts=0.617, markPrice=mark)
    return fake, broker


def test_manage_partials_moves_the_stop_to_break_even_once(cfg):
    fake, broker = _after_tp1()
    journal = _open_ticket(cfg)
    box = Inbox()
    try:
        cli.manage_partials(broker, journal, cfg, [box])
        new_stops = [c for c in fake.created() if c[1] == "stop" and c[7]["clientOrderId"] != IDS["stop"]]
        (stop,) = new_stops
        assert stop[7]["stopLossPrice"] == pytest.approx(100.1) and stop[5] == 0.617 and stop[7]["reduceOnly"]
        assert fake.orders[IDS["stop"]]["status"] == "canceled"
        assert fake.orders[IDS["take_profit"]]["status"] == "open"
        (alert,) = box.alerts
        assert alert.title == f"Kısmi kâr alındı: {SYMBOL}"
        assert "Stop girişe çekildi; kalan pozisyon artık zarar etmez (komisyon dahil)." in alert.body
        assert "0,617" in alert.body or "0.617" in alert.body
        assert journal.partial_done("t-ccxt01")
        assert "stop girişe çekildi" in journal.get_ticket_notes("t-ccxt01")
        created = len(fake.created())
        cli.manage_partials(broker, journal, cfg, [box])
        assert len(fake.created()) == created and len(box.alerts) == 1
    finally:
        journal.close()


def test_manage_partials_keeps_the_old_stop_when_price_is_already_past_break_even(cfg):
    fake, broker = _after_tp1(mark=100.05)
    journal = _open_ticket(cfg)
    box = Inbox()
    try:
        cli.manage_partials(broker, journal, cfg, [box])
        assert [c for c in fake.created() if c[7].get("clientOrderId", "").startswith("p")] == []
        assert fake.orders[IDS["stop"]]["status"] == "open"
        assert not journal.partial_done("t-ccxt01")
        assert "eski stop yerinde" in journal.get_ticket_notes("t-ccxt01")
        assert len(box.alerts) == 1 and "eski stop yerinde" in box.alerts[0].body
        cli.manage_partials(broker, journal, cfg, [box])
        assert len(box.alerts) == 1 and journal.get_ticket_notes("t-ccxt01").count("eski stop yerinde") == 1
        fake.positions[0]["markPrice"] = 103.0  # price back above break-even: the move is retried
        cli.manage_partials(broker, journal, cfg, [box])
        assert journal.partial_done("t-ccxt01") and fake.orders[IDS["stop"]]["status"] == "canceled"
    finally:
        journal.close()


def test_manage_partials_venue_refusal_keeps_the_old_stop(cfg):
    fake, broker = _after_tp1()
    original = fake.create_order

    def create(symbol, type, side, amount, price=None, params=None):
        if (params or {}).get("stopLossPrice"):
            raise ccxt.OrderImmediatelyFillable('binanceusdm {"code":-2021,"msg":"Order would immediately trigger."}')
        return original(symbol, type, side, amount, price, params)

    fake.create_order = create
    journal = _open_ticket(cfg)
    try:
        cli.manage_partials(broker, journal, cfg, [Inbox()])
        assert fake.orders[IDS["stop"]]["status"] == "open" and not journal.partial_done("t-ccxt01")
    finally:
        journal.close()


def test_manage_partials_without_break_even_only_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "MarketData", StubMarketData)
    cfg = load_config(write_config(tmp_path, extra="execution:\n  breakeven_after_partial: false\n"))
    fake, broker = _after_tp1()
    journal = _open_ticket(cfg)
    box = Inbox()
    try:
        cli.manage_partials(broker, journal, cfg, [box])
        assert fake.orders[IDS["stop"]]["status"] == "open" and journal.partial_done("t-ccxt01")
        assert len(box.alerts) == 1 and "Stop yerinde" in box.alerts[0].body
    finally:
        journal.close()


def test_manage_partials_never_raises(cfg, capsys):
    class Broken:
        name = "ccxt:binanceusdm"

        def partial_fill(self, ticket):
            raise RuntimeError("venue down")

        def get_positions(self):
            from tradeagent.brokers.base import Position
            return [Position(symbol=SYMBOL, side=Side.LONG, qty=0.617, entry_price=100.0)]

    journal = _open_ticket(cfg)
    try:
        cli.manage_partials(Broken(), journal, cfg, [Inbox()])
    finally:
        journal.close()
    assert "venue down" in capsys.readouterr().out


def test_manage_partials_ignores_brokers_without_staged_exits(cfg):
    journal = _open_ticket(cfg)
    try:
        cli.manage_partials(object(), journal, cfg, [])
    finally:
        journal.close()


def test_watch_cycle_runs_manage_partials_after_mark_filled(cfg, monkeypatch):
    order: list[str] = []
    monkeypatch.setattr(cli, "mark_filled", lambda broker, journal: order.append("mark_filled"))
    monkeypatch.setattr(cli, "manage_partials", lambda broker, journal, cfg, channels: order.append("manage_partials"))
    monkeypatch.setattr(cli, "refresh", lambda broker, journal: None)
    monkeypatch.setattr(cli, "record_equity", lambda *a, **k: None)
    monkeypatch.setattr(cli, "god_check", lambda *a, **k: None)
    monkeypatch.setattr(cli, "backfill_results", lambda *a, **k: [])
    monkeypatch.setattr(cli, "run_scan", lambda *a, **k: [])
    monkeypatch.setattr(cli, "expire_entries", lambda *a, **k: [])
    monkeypatch.setattr(cli, "make_broker", lambda cfg, symbol, live: staged(FakeExchange()))
    monkeypatch.setattr(cli, "resolve_symbols", lambda args, cfg: [SYMBOL])
    live_cfg = load_config(write_config(cfg.data_dir.parent, mode="live", extra="crypto:\n  exchange: binanceusdm\n"))
    args = cli.build_parser().parse_args(["watch", "--symbols", SYMBOL, "--once", "--live"])
    journal = Journal(live_cfg.journal_path)
    try:
        cli.watch_cycle(args, live_cfg, journal, [])
    finally:
        journal.close()
    assert order == ["mark_filled", "manage_partials"]


# --- paper parity ------------------------------------------------------------------------------------------------------

T0 = datetime(2026, 11, 18, 15, 0, tzinfo=UTC)


def paper_ticket(**overrides) -> OrderTicket:
    base = dict(id="t-paper01", setup_id="s-paper01", symbol="BTC/USDT", side=Side.LONG, entry=100.0, stop=98.0,
                targets=[106.0], qty=10.0, fee_rate=0.001, market="spot")
    base.update(overrides)
    return OrderTicket(**base)


def bar(minutes: int, o: float, h: float, low: float, c: float) -> Candle:
    return Candle(ts=T0 + timedelta(minutes=minutes), open=o, high=h, low=low, close=c)


def paper(tmp_path, **settings) -> PaperBroker:
    return PaperBroker(tmp_path / "paper.json", initial_equity=10_000.0, partial_exit=ExecutionConfig(**settings))


def test_paper_takes_half_at_tp1_then_exits_the_rest_at_break_even(tmp_path):
    broker = paper(tmp_path)
    orders = broker.place_bracket(paper_ticket())
    assert [(o.role, o.qty, o.price) for o in orders] == [
        ("entry", 10.0, 100.0), ("stop", 10.0, 98.0), ("tp1", 5.0, 102.0), ("take_profit", 5.0, 106.0)
    ]
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    (tp1,) = broker.feed_candle("BTC/USDT", bar(5, 101.0, 102.5, 100.9, 102.2))
    first = 5 * 2.0 - 5 * 102.0 * 0.001 - 0.5  # half of the 1.0 entry fee
    assert (tp1.kind, tp1.qty, tp1.price) == ("tp1", 5.0, 102.0) and tp1.pnl == pytest.approx(first)
    (position,) = broker.get_positions()
    assert position.qty == 5.0 and position.stop == pytest.approx(100.2)
    assert sorted((o.role, o.qty) for o in broker.get_open_orders()) == [("stop", 5.0), ("take_profit", 5.0)]
    (rest,) = broker.feed_candle("BTC/USDT", bar(10, 100.9, 101.0, 100.0, 100.1))
    second = 5 * 0.2 - 5 * 100.2 * 0.001 - 0.5
    assert (rest.kind, rest.qty, rest.price) == ("stop", 5.0, pytest.approx(100.2)) and rest.pnl == pytest.approx(second)
    (bracket,) = broker.brackets
    assert bracket.status == "closed" and bracket.exit_reason == "partial"
    assert bracket.pnl == pytest.approx(first + second) and bracket.pnl > 0
    assert broker.get_balance().equity == pytest.approx(10_000.0 + first + second)


def test_paper_candle_through_tp1_and_target_fills_both(tmp_path):
    broker = paper(tmp_path)
    broker.place_bracket(paper_ticket())
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    fills = broker.feed_candle("BTC/USDT", bar(5, 101.0, 106.5, 100.9, 106.2))
    assert [(f.kind, f.qty, f.price) for f in fills] == [("tp1", 5.0, 102.0), ("take_profit", 5.0, 106.0)]
    assert broker.brackets[0].exit_reason == "take_profit"


def test_paper_stop_before_tp1_closes_everything(tmp_path):
    broker = paper(tmp_path)
    broker.place_bracket(paper_ticket())
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    (fill,) = broker.feed_candle("BTC/USDT", bar(5, 99.0, 99.5, 97.5, 97.8))
    assert (fill.kind, fill.qty) == ("stop", 10.0) and broker.brackets[0].pnl < 0


def test_paper_without_break_even_keeps_the_stop(tmp_path):
    broker = paper(tmp_path, breakeven_after_partial=False)
    broker.place_bracket(paper_ticket())
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    broker.feed_candle("BTC/USDT", bar(5, 101.0, 102.5, 100.9, 102.2))
    assert broker.get_positions()[0].stop == 98.0


def test_paper_without_a_plan_behaves_as_before(tmp_path):
    broker = paper(tmp_path)
    orders = broker.place_bracket(paper_ticket(targets=[101.5]))
    assert [o.role for o in orders] == ["entry", "stop", "take_profit"]
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    (fill,) = broker.feed_candle("BTC/USDT", bar(5, 101.0, 101.6, 100.9, 101.5))
    assert (fill.kind, fill.qty) == ("take_profit", 10.0)


def test_paper_close_after_tp1_closes_the_rest_and_state_survives_reload(tmp_path):
    broker = paper(tmp_path)
    broker.place_bracket(paper_ticket())
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    broker.feed_candle("BTC/USDT", bar(5, 101.0, 102.5, 100.9, 103.0))
    reloaded = paper(tmp_path)
    assert reloaded.get_positions()[0].qty == 5.0
    result = reloaded.close_position("BTC/USDT", 1.0)
    assert result.qty == 5.0 and reloaded.brackets[0].status == "closed"


def test_paper_state_from_before_staged_exits_still_loads(tmp_path):
    import json

    PaperBroker(tmp_path / "paper.json").place_bracket(paper_ticket())
    state = json.loads((tmp_path / "paper.json").read_text(encoding="utf-8"))
    for key in ("tp1", "qty1", "breakeven", "closed_qty", "partial_pnl", "partial_at"):
        state["brackets"][0].pop(key, None)
    (tmp_path / "paper.json").write_text(json.dumps(state), encoding="utf-8")
    assert len(paper(tmp_path).brackets) == 1


def test_paper_tp1_fill_lands_in_the_journal(tmp_path):
    broker = paper(tmp_path)
    broker.place_bracket(paper_ticket())
    broker.feed_candle("BTC/USDT", bar(0, 100.5, 100.6, 99.9, 100.2))
    broker.feed_candle("BTC/USDT", bar(5, 101.0, 102.5, 100.9, 102.2))
    broker.feed_candle("BTC/USDT", bar(10, 100.9, 101.0, 100.0, 100.1))
    journal = Journal(tmp_path / "j.sqlite")
    try:
        journal._write_ticket(paper_ticket(), only_if_new=True)
        cli.journal_paper_state(broker, journal)
        assert [f["kind"] for f in journal.fills_for("t-paper01")] == ["entry", "tp1", "stop"]
        row = journal.ticket_row("t-paper01")
        assert row["status"] == "closed" and row["pnl"] > 0 and "partial" in row["notes"]
    finally:
        journal.close()


# --- telling the user ---------------------------------------------------------------------------------------------------


PLAN = PartialPlan(tp1_price=102.0, qty1=0.617, qty2=0.617, breakeven_price=100.1, pct=50.0, r=1.0)


def test_explanation_gets_a_staged_exit_step():
    ticket = make_ticket()
    plain = dict(explain.explain(ticket, None))
    assert "Kademeli kâr alma" not in plain
    staged_text = dict(explain.explain(ticket, None, partial=PLAN))
    step = staged_text["Kademeli kâr alma"]
    for needle in ("102", "%50", "106", "zarar etmez"):
        assert needle in step, needle


def test_preview_shows_the_staged_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(StubMarketData, "price", None)
    monkeypatch.setattr(cli, "MarketData", StubMarketData)
    actions._BROKERS.clear()
    path = write_config(tmp_path)
    ticket_id = scanned_ticket_id(path)
    body = actions.preview(load_config(path), False, {"ticket_id": ticket_id})
    facts = dict(body["facts"])
    assert facts["Kademeli kâr"].startswith("%50 @ ") and "(1R)" in facts["Kademeli kâr"]
    assert "kalan @" in facts["Kademeli kâr"] and "sonra stop girişe" in facts["Kademeli kâr"]
    assert any(title == "Kademeli kâr alma" for title, _ in body["explanation"])


def test_partial_exit_reason_reads_in_turkish(tmp_path):
    from tradeagent.brokers.base import TicketResult

    journal = Journal(tmp_path / "j.sqlite")
    try:
        ticket = make_ticket()
        journal._write_ticket(ticket, only_if_new=True)
        cli.apply_result(journal, ticket, TicketResult("closed", pnl=1.1, exit_price=101.0, exit_reason="partial",
                                                       closed_at=SENT))
        assert "kademeli" in journal.get_ticket_notes(ticket.id)
    finally:
        journal.close()


def test_planner_matches_the_broker_plan():
    plan = partial_plan(make_ticket(), ExecutionConfig(), lambda q: int(q * 1000 + 1e-9) / 1000, 0.001, 0.0005)
    assert plan is not None and (plan.qty1, plan.qty2, plan.tp1_price) == (0.617, 0.617, 102.0)
