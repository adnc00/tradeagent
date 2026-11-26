"""Account-level realized P&L from the venue's income history, and the panel's step-by-step goal view."""

from datetime import UTC, datetime, timedelta

import ccxt
import pytest

from tradeagent import cli, panel
from tradeagent.brokers import ccxt_broker
from tradeagent.brokers.base import Balance, Broker, BrokerError, IncomeEvent, Position
from tradeagent.config import load_config
from tradeagent.journal import Journal
from tradeagent.models import Side
from tests.test_ccxt_broker import FakeExchange, broker_with
from tests.test_cli import write_config

LIVE = "crypto:\n  exchange: binanceusdm\n  testnet: true\n"
GOAL = "goal:\n  start_capital: 100\n  target: 1000\n  since: '2026-11-26'\n"
START = datetime(2026, 11, 26, tzinfo=UTC)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


def ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def row(kind, amount, moment, symbol="BTCUSDT", trade="", asset="USDT"):
    return {"symbol": symbol, "incomeType": kind, "income": str(amount), "asset": asset, "info": "",
            "time": ms(moment), "tranId": 1, "tradeId": trade}


class IncomeExchange(FakeExchange):
    """FakeExchange with Binance's raw income endpoint and id -> unified symbol mapping."""

    def __init__(self, rows=(), *, page=1000, error=None):
        super().__init__()
        self.rows = list(rows)
        self.page = page
        self.error = error
        self.income_calls: list[dict] = []
        self.markets[ETH] = {"symbol": ETH, "contract": True, "linear": True, "precision": {}, "limits": {}}

    def safe_symbol(self, market_id, market=None, delimiter=None, market_type=None):
        return {"BTCUSDT": BTC, "ETHUSDT": ETH}.get(market_id, market_id)

    def fapiPrivateGetIncome(self, params):  # noqa: N802 - ccxt's raw endpoint name
        self.income_calls.append(dict(params))
        if self.error is not None:
            raise self.error
        rows = sorted((r for r in self.rows if r["time"] >= params["startTime"]), key=lambda r: r["time"])
        return rows[: min(params["limit"], self.page)]


# --- the venue's income history ------------------------------------------------------------------------------


def test_income_rows_are_mapped_to_events():
    fake = IncomeExchange([
        row("REALIZED_PNL", 60.12, START + timedelta(hours=1), trade="7"),
        row("COMMISSION", -0.84, START + timedelta(hours=1), trade="7"),
        row("FUNDING_FEE", -0.05, START + timedelta(hours=2), symbol="ETHUSDT"),
    ])
    events = broker_with(fake).realized_income(START)
    assert events == [
        IncomeEvent(START + timedelta(hours=1), BTC, "realized", 60.12, "7", "USDT"),
        IncomeEvent(START + timedelta(hours=1), BTC, "fee", -0.84, "7", "USDT"),
        IncomeEvent(START + timedelta(hours=2), ETH, "funding", -0.05, None, "USDT"),
    ]
    assert events[0].time.tzinfo is not None
    assert fake.income_calls[0] == {"startTime": ms(START), "limit": 1000}


def test_transfers_deposits_and_other_assets_are_not_pnl():
    fake = IncomeExchange([
        row("TRANSFER", 5000, START + timedelta(minutes=1), symbol=""),
        row("WELCOME_BONUS", 10, START + timedelta(minutes=2), symbol=""),
        row("COMMISSION", -0.01, START + timedelta(minutes=3), asset="BNB"),
        row("REALIZED_PNL", -3.5, START + timedelta(minutes=4), trade="9"),
    ])
    events = broker_with(fake).realized_income(START)
    assert [(e.kind, e.amount) for e in events] == [("realized", -3.5)]


def test_income_history_is_paged():
    rows = [row("COMMISSION", -0.01, START + timedelta(seconds=i), trade=str(i)) for i in range(5)]
    fake = IncomeExchange(rows, page=2)
    broker = broker_with(fake)
    broker._INCOME_PAGE = 2
    events = broker.realized_income(START)
    assert [e.trade_id for e in events] == ["0", "1", "2", "3", "4"]
    starts = [c["startTime"] for c in fake.income_calls]
    assert starts == [ms(START), ms(START + timedelta(seconds=1)) + 1, ms(START + timedelta(seconds=3)) + 1]


def test_income_is_cached_for_a_short_while(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ccxt_broker.time, "monotonic", lambda: clock[0])
    fake = IncomeExchange([row("REALIZED_PNL", 1.0, START + timedelta(minutes=1), trade="1")])
    broker = broker_with(fake)
    broker.realized_income(START)
    broker.realized_income(START)
    assert len(fake.income_calls) == 1
    broker.realized_income(START + timedelta(hours=1))  # another start: its own query
    assert len(fake.income_calls) == 2
    clock[0] += 31.0
    broker.realized_income(START)
    assert len(fake.income_calls) == 3


def test_income_errors_become_broker_errors():
    broker = broker_with(IncomeExchange(error=ccxt.NetworkError("down")))
    with pytest.raises(BrokerError):
        broker.realized_income(START)


def test_other_brokers_do_not_support_income(tmp_path):
    assert cli.paper_broker(load_config(write_config(tmp_path))).realized_income(START) is None


# --- account-level realized P&L for sizing and god mode -----------------------------------------------------


class VenueBroker(Broker):
    """A remote account whose income history the test controls."""

    name, environment, is_demo = "ccxt:binanceusdm", "demo trading", True

    def __init__(self, events=None, *, error=None, equity=5000.0, positions=()):
        self.events = events
        self.error = error
        self.equity = equity
        self.positions = list(positions)
        self.since: list[datetime] = []

    def realized_income(self, since):
        self.since.append(since)
        if self.error is not None:
            raise self.error
        return self.events

    def get_price(self, symbol):
        raise NotImplementedError

    def get_ohlcv(self, symbol, timeframe, limit=500):
        raise NotImplementedError

    def get_balance(self):
        return Balance(equity=self.equity, free=self.equity, currency="USDT")

    def get_positions(self):
        return self.positions

    def get_open_orders(self, symbol=None):
        return []

    def place_bracket(self, ticket):
        raise NotImplementedError

    def cancel_all(self):
        return 0

    def cancel_orders(self, symbol):
        return 0

    def close_all(self):
        return []

    def reconcile_ticket(self, ticket):
        return "open"


def ev(minutes, kind, amount, symbol=BTC, trade=None):
    return IncomeEvent(START + timedelta(minutes=minutes), symbol, kind, amount, trade, "USDT")


# A manual half close on Binance (+60.12, fee -0.84), an opening fee and a funding payment.
MANUAL_HALF_CLOSE = [
    ev(10, "fee", -0.5, trade="1"),
    ev(60, "realized", 60.12, trade="2"),
    ev(60, "fee", -0.84, trade="2"),
    ev(90, "funding", -0.3),
]


def ticket(journal, ticket_id, *, symbol=BTC, status="closed", submitted=None, closed=None, pnl=None, r=None,
           reason="", broker="ccxt:binanceusdm"):
    submitted = submitted or START
    with journal._conn:
        journal._conn.execute(
            "INSERT INTO tickets (id, setup_id, created_at, symbol, side, market, entry, stop, targets, qty, leverage, "
            "risk_pct, fee_rate, status, broker, mode, submitted_at, closed_at, result_r, pnl, reason) VALUES "
            "(?, ?, ?, ?, 'long', 'futures', 100, 98, '[106]', 1, 1, 0.5, 0.0005, ?, ?, 'live', ?, ?, ?, ?, ?)",
            (ticket_id, "s" + ticket_id, submitted.isoformat(), symbol, status, broker, submitted.isoformat(),
             closed.isoformat() if closed else None, r, pnl, reason),
        )


def test_account_realized_uses_the_venue_income(tmp_path):
    journal = Journal(tmp_path / "j.sqlite")
    try:
        summary = cli.account_realized(VenueBroker(MANUAL_HALF_CLOSE), journal, START)
    finally:
        journal.close()
    assert summary.source == "borsa"
    assert (summary.realized, summary.fees, summary.funding) == pytest.approx((60.12, -1.34, -0.3))
    assert summary.net == pytest.approx(58.48)


@pytest.mark.parametrize("broker", [VenueBroker(None), VenueBroker(error=BrokerError("borsa yanıt vermedi"))])
def test_account_realized_falls_back_to_the_journal(tmp_path, broker):
    journal = Journal(tmp_path / "j.sqlite")
    try:
        ticket(journal, "t-1", closed=START + timedelta(hours=1), pnl=-0.4, r=-0.8)
        summary = cli.account_realized(broker, journal, START)
    finally:
        journal.close()
    assert summary.source == "günlük"
    assert summary.net == pytest.approx(-0.4) and summary.realized == pytest.approx(-0.4)
    assert summary.fees == 0.0 and summary.funding == 0.0


def test_account_realized_without_a_start_looks_back_a_limited_time(tmp_path):
    journal = Journal(tmp_path / "j.sqlite")
    broker = VenueBroker([])
    try:
        cli.account_realized(broker, journal, None)
    finally:
        journal.close()
    (since,) = broker.since
    assert timedelta(days=89) < datetime.now(UTC) - since < timedelta(days=91)


def test_sizing_counts_a_manual_partial_close(tmp_path):
    cfg = load_config(write_config(tmp_path, mode="live", extra=LIVE + GOAL))
    journal = Journal(cfg.journal_path)
    try:
        equity, key = cli.sizing_equity(VenueBroker(MANUAL_HALF_CLOSE), journal, cfg.goal, 5000.0)
    finally:
        journal.close()
    assert equity == pytest.approx(158.48) and key == "ccxt:binanceusdm#sanal"


def test_sizing_still_never_exceeds_the_real_balance(tmp_path):
    cfg = load_config(write_config(tmp_path, mode="live", extra=LIVE + GOAL))
    journal = Journal(cfg.journal_path)
    try:
        equity, _ = cli.sizing_equity(VenueBroker(MANUAL_HALF_CLOSE), journal, cfg.goal, 120.0)
    finally:
        journal.close()
    assert equity == 120.0


def test_god_equity_counts_a_manual_partial_close(tmp_path):
    cfg = load_config(write_config(tmp_path, mode="live", extra=LIVE + GOAL))
    journal = Journal(cfg.journal_path)
    position = Position(symbol=BTC, side=Side.LONG, qty=0.5, entry_price=90000.0, unrealized_pnl=12.0)
    try:
        equity = cli.god_equity(cfg, VenueBroker(MANUAL_HALF_CLOSE, positions=[position]), journal)
    finally:
        journal.close()
    assert equity == pytest.approx(100.0 + 58.48 + 12.0)


# --- the panel's realized block ------------------------------------------------------------------------------


def live_cfg(tmp_path, extra=GOAL):
    return load_config(write_config(tmp_path, mode="live", extra=LIVE + extra))


def test_panel_realized_block_labels_origin_and_partial_closes(tmp_path):
    cfg = live_cfg(tmp_path)
    journal = Journal(cfg.journal_path)
    try:
        # The agent's BTC ticket: closed half at +40 (minute 30), the rest at +20 (minute 50).
        ticket(journal, "t-agent", submitted=START + timedelta(minutes=5), closed=START + timedelta(minutes=50),
               pnl=59.0, r=1.5)
        # A hand-made ticket from the panel on ETH, still open after a partial close.
        ticket(journal, "t-hand", symbol=ETH, status="open", submitted=START + timedelta(minutes=100),
               reason="elle: panelden açıldı")
    finally:
        journal.close()
    events = [
        ev(5, "fee", -0.2, trade="1"),
        ev(30, "realized", 40.0, trade="2"), ev(30, "fee", -0.5, trade="2"),
        ev(50, "realized", 20.0, trade="3"), ev(50, "fee", -0.5, trade="3"),
        # by hand on Binance, no ticket: open, then close in one go
        ev(70, "fee", -0.1, trade="4"),
        ev(80, "realized", -10.0, trade="5"), ev(80, "fee", -0.2, trade="5"),
        ev(100, "fee", -0.1, symbol=ETH, trade="6"),
        ev(110, "realized", 5.0, symbol=ETH, trade="7"), ev(110, "fee", -0.1, symbol=ETH, trade="7"),
        ev(120, "funding", -0.4, symbol=ETH),
    ]
    block = panel.build_state(cfg, START + timedelta(hours=3), live=True, venue=lambda: VenueBroker(events))["realized"]
    assert block["source"] == "borsa"
    assert block["net"] == pytest.approx(52.9)
    assert (block["realized"], block["fees"], block["funding"]) == pytest.approx((55.0, -1.7, -0.4))
    closes = block["closes"]
    assert [(c["symbol"], c["origin"], c["partial"]) for c in closes] == [
        (ETH, "panel", True), (BTC, "borsa", False), (BTC, "ajan", False), (BTC, "ajan", True),
    ]
    assert [c["pnl"] for c in closes] == pytest.approx([4.9, -10.2, 19.5, 39.5])
    steps = block["steps"]
    assert (steps["start"], steps["target"]) == (100.0, 1000.0)
    assert (steps["closes"], steps["wins"], steps["losses"]) == (4, 3, 1)
    assert steps["avg_win"] == pytest.approx((39.5 + 19.5 + 4.9) / 3) and steps["avg_loss"] == pytest.approx(-10.2)
    equities = [p["equity"] for p in steps["points"]]
    # start, after each close (all income up to then counted), and the funding after the last close
    assert equities == pytest.approx([100.0, 139.3, 158.8, 148.5, 153.3, 152.9])


def test_panel_goal_progress_uses_the_account_realized_pnl(tmp_path):
    cfg = live_cfg(tmp_path)
    goal = panel.build_state(cfg, START + timedelta(hours=3), live=True,
                             venue=lambda: VenueBroker(MANUAL_HALF_CLOSE))["goal"]
    assert goal["equity"] == pytest.approx(158.48)
    assert goal["pnl"] == pytest.approx(58.48)
    assert goal["progress_pct"] == pytest.approx(58.48 / 900 * 100)


@pytest.mark.parametrize("venue,failed", [
    (None, False),
    (lambda: VenueBroker(None), False),
    (lambda: VenueBroker(error=BrokerError("borsa yanıt vermedi")), True),
])
def test_panel_realized_falls_back_to_the_journal(tmp_path, venue, failed):
    cfg = live_cfg(tmp_path)
    journal = Journal(cfg.journal_path)
    try:
        ticket(journal, "t-1", closed=START + timedelta(hours=1), pnl=-0.4, r=-0.8)
        ticket(journal, "t-2", symbol=ETH, closed=START + timedelta(hours=2), pnl=1.6, r=3.2, reason="elle: düzenlendi")
        ticket(journal, "t-old", closed=START - timedelta(days=2), pnl=-50.0, r=-1.0)
    finally:
        journal.close()
    block = panel.build_state(cfg, START + timedelta(hours=3), live=True, venue=venue)["realized"]
    assert block["source"] == "günlük"
    assert block["net"] == pytest.approx(1.2)
    assert [(c["symbol"], c["origin"], c["partial"]) for c in block["closes"]] == [(ETH, "panel", False), (BTC, "ajan", False)]
    assert [p["equity"] for p in block["steps"]["points"]] == pytest.approx([100.0, 99.6, 101.2])
    assert ("okunamadı" in (block["notice"] or "")) is failed


def test_panel_realized_survives_a_crashing_venue(tmp_path):
    def boom():
        raise RuntimeError("bağlantı koptu")

    block = panel.build_state(live_cfg(tmp_path), START, live=True, venue=boom)["realized"]
    assert block["source"] == "günlük" and block["notice"]


def test_the_paper_panel_asks_no_venue(tmp_path):
    cfg = load_config(write_config(tmp_path, extra=GOAL))
    assert panel._venue_broker(cfg, True) is None
    state = panel.build_state(cfg, live=True, venue=lambda: panel._venue_broker(cfg, True))
    assert state["realized"]["source"] == "günlük"


def test_panel_without_goal_still_lists_closes(tmp_path):
    cfg = live_cfg(tmp_path, extra="")
    block = panel.build_state(cfg, START + timedelta(hours=3), live=True,
                              venue=lambda: VenueBroker(MANUAL_HALF_CLOSE))["realized"]
    assert block["steps"]["start"] == 0.0 and block["steps"]["target"] is None
    assert [c["pnl"] for c in block["closes"]] == pytest.approx([59.28])
