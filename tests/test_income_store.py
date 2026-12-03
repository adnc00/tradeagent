"""The account's realized P&L kept durably in the journal: delta syncs, retention, one source per account,
BNB fees, god mode on a source switch, and the panel/Telegram reading the same store. No network."""

from datetime import UTC, datetime, timedelta

import ccxt
import pytest

from tradeagent import cli, god, income, panel, telegram_bot
from tradeagent.brokers.base import BrokerError, IncomeEvent
from tradeagent.journal import Journal
from tests.test_realized import (
    BTC, ETH, MANUAL_HALF_CLOSE, START, IncomeExchange, VenueBroker, ev, live_cfg, row, ticket,
)
from tests.test_ccxt_broker import broker_with

NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)


class Clock:
    def __init__(self, monkeypatch, moment=NOW):
        self.moment = moment
        monkeypatch.setattr(income, "_now", lambda: self.moment)

    def advance(self, **kwargs):
        self.moment += timedelta(**kwargs)


class RetainingVenue(VenueBroker):
    """A venue that, like Binance, only answers with the events it still keeps."""

    def __init__(self, events, **kwargs):
        super().__init__(list(events), **kwargs)
        self.closed = 0

    def realized_income(self, since):
        self.since.append(since)
        if self.error is not None:
            raise self.error
        return [e for e in self.events if e.time >= since]

    def close_all(self):
        self.closed += 1
        return []


@pytest.fixture
def journal(tmp_path):
    j = Journal(tmp_path / "j.sqlite")
    yield j
    j.close()


# --- the store ----------------------------------------------------------------------------------------------------


def test_first_sync_backfills_three_months_then_reads_only_the_delta(monkeypatch, journal):
    clock = Clock(monkeypatch)
    venue = RetainingVenue(MANUAL_HALF_CLOSE)
    first = cli.account_realized(venue, journal, START)
    assert venue.since == [NOW - income.RETENTION]
    clock.advance(seconds=30)
    cli.account_realized(venue, journal, START)
    assert len(venue.since) == 1  # at most one venue call a minute
    clock.advance(seconds=31)
    second = cli.account_realized(venue, journal, START)
    assert venue.since[1] == NOW - income.OVERLAP  # the last sync, minus an overlap
    assert first.net == pytest.approx(58.48) and second.net == pytest.approx(58.48)  # overlap rows not counted twice


def test_income_older_than_the_venue_keeps_is_not_lost(monkeypatch, journal):
    clock = Clock(monkeypatch)
    old = [ev(0, "realized", 400.0, trade="1", tran=11)]
    venue = RetainingVenue(old)
    assert cli.account_realized(venue, journal, START).net == pytest.approx(400.0)
    venue.events = []  # Binance dropped the rows after three months
    clock.advance(days=1)
    summary = cli.account_realized(venue, journal, START)
    assert summary.source == "borsa" and summary.net == pytest.approx(400.0)


def test_a_failed_sync_keeps_the_store_as_the_source(monkeypatch, tmp_path, journal):
    clock = Clock(monkeypatch)
    ticket(journal, "t-1", closed=START + timedelta(hours=1), pnl=-80.0, r=-1.0)
    venue = RetainingVenue(MANUAL_HALF_CLOSE)
    cli.account_realized(venue, journal, START)
    venue.error = BrokerError("borsa yanıt vermedi")
    clock.advance(minutes=5)
    summary = cli.account_realized(venue, journal, START)
    assert summary.source == "borsa" and summary.net == pytest.approx(58.48)
    assert "okunamadı" in summary.notice
    clock.advance(minutes=5)
    venue.error = None
    assert cli.account_realized(venue, journal, START).notice is None


def test_never_synced_uses_the_journal(monkeypatch, journal):
    Clock(monkeypatch)
    ticket(journal, "t-1", closed=START + timedelta(hours=1), pnl=-0.4, r=-0.8)
    summary = cli.account_realized(RetainingVenue([], error=BrokerError("borsa yanıt vermedi")), journal, START)
    assert summary.source == "günlük" and summary.net == pytest.approx(-0.4)


def test_a_goal_older_than_the_store_uses_the_journal_and_says_so(monkeypatch, journal):
    Clock(monkeypatch)
    ticket(journal, "t-1", closed=START + timedelta(hours=1), pnl=7.0, r=1.0)
    old_since = NOW - timedelta(days=200)
    summary = cli.account_realized(RetainingVenue(MANUAL_HALF_CLOSE), journal, old_since)
    assert summary.source == "günlük" and summary.net == pytest.approx(7.0)
    assert "3 ay" in summary.notice


def test_without_a_start_the_whole_store_counts(monkeypatch, journal):
    clock = Clock(monkeypatch)
    venue = RetainingVenue(MANUAL_HALF_CLOSE)
    assert cli.account_realized(venue, journal, None).net == pytest.approx(58.48)
    venue.events = []
    clock.advance(days=120)  # no rolling window: nothing ages out
    assert cli.account_realized(venue, journal, None).net == pytest.approx(58.48)


# --- the venue's raw history ----------------------------------------------------------------------------------------


def test_paging_does_not_skip_rows_sharing_the_last_millisecond():
    moment = START + timedelta(minutes=5)
    rows = [row("COMMISSION", -0.01, START + timedelta(seconds=i), trade=str(i), tran=i) for i in range(3)]
    rows += [row("REALIZED_PNL", 100.0, moment, trade="9", tran=100), row("COMMISSION", -50.0, moment, trade="9", tran=101)]
    fake = IncomeExchange(rows, page=4)
    broker = broker_with(fake)
    broker._INCOME_PAGE = 4
    events = broker.realized_income(START)
    assert sum(e.amount for e in events) == pytest.approx(50.0 - 0.03)
    assert len(events) == 5


def test_running_out_of_pages_is_an_error_not_a_partial_sum():
    rows = [row("COMMISSION", -0.01, START + timedelta(seconds=i), trade=str(i), tran=i) for i in range(5)]
    broker = broker_with(IncomeExchange(rows, page=1))
    broker._INCOME_PAGE, broker._INCOME_MAX_PAGES = 1, 2
    with pytest.raises(BrokerError):
        broker.realized_income(START)


class PricedExchange(IncomeExchange):
    def __init__(self, rows, prices):
        super().__init__(rows)
        self.prices = prices

    def fetch_ticker(self, symbol):
        if symbol not in self.prices:
            raise ccxt.BadSymbol(symbol)
        return {"last": self.prices[symbol]}


def test_bnb_commissions_are_converted_to_usdt_approximately():
    rows = [row("REALIZED_PNL", 10.0, START, trade="1", tran=1),
            row("COMMISSION", -0.01, START, trade="1", asset="BNB", tran=2)]
    events = broker_with(PricedExchange(rows, {"BNB/USDT:USDT": 600.0})).realized_income(START)
    fee = events[1]
    assert (fee.kind, fee.asset, fee.approx) == ("fee", "BNB", True)
    assert fee.amount == pytest.approx(-6.0) and fee.usdt == pytest.approx(-6.0)


def test_bnb_commissions_without_a_price_are_kept_apart(monkeypatch, journal):
    Clock(monkeypatch)
    rows = [row("REALIZED_PNL", 10.0, START, trade="1", tran=1),
            row("COMMISSION", -0.01, START, trade="1", asset="BNB", tran=2)]
    events = broker_with(PricedExchange(rows, {})).realized_income(START)
    assert events[1].asset == "BNB" and events[1].usdt is None and events[1].amount == pytest.approx(-0.01)
    summary = cli.account_realized(RetainingVenue(events), journal, START)
    assert summary.net == pytest.approx(10.0)
    assert dict(summary.other_fees) == {"BNB": pytest.approx(-0.01)}


def test_panel_shows_bnb_fees_apart_and_approximate(monkeypatch, tmp_path):
    Clock(monkeypatch)
    cfg = live_cfg(tmp_path)
    events = [ev(10, "realized", 10.0, trade="1", tran=1),
              IncomeEvent(START + timedelta(minutes=10), BTC, "fee", -6.0, "1", "BNB", "2", True),
              IncomeEvent(START + timedelta(minutes=20), BTC, "fee", -0.01, "3", "BNB", "3", False)]
    block = panel.build_state(cfg, NOW, live=True, venue=lambda: RetainingVenue(events))["realized"]
    assert block["fees"] == pytest.approx(-6.0) and block["fees_approx"] is True
    assert block["other_fees"] == {"BNB": pytest.approx(-0.01)}


# --- god mode -------------------------------------------------------------------------------------------------------


def god_on(cfg, source=None):
    god.save(cfg, god.update(god.GodState(on=True, account="ccxt:binanceusdm", start_capital=100.0, target=1000.0,
                                          peak=100.0, source=source), 100.0, cfg.god))


def test_god_does_not_brake_on_a_failed_income_fetch(monkeypatch, tmp_path):
    clock = Clock(monkeypatch)
    cfg = live_cfg(tmp_path)
    journal = Journal(cfg.journal_path)
    try:
        ticket(journal, "t-1", closed=START + timedelta(hours=1), pnl=-80.0, r=-1.0)  # the journal alone: equity 20
        venue = RetainingVenue([])
        god_on(cfg)
        assert cli.god_check(cfg, venue, journal, []) is None
        venue.error = BrokerError("418 I'm a teapot")
        clock.advance(minutes=15)
        assert cli.god_check(cfg, venue, journal, []) is None
    finally:
        journal.close()
    assert venue.closed == 0 and god.load(cfg).on


def test_god_rebases_instead_of_deciding_when_the_source_changes(monkeypatch, tmp_path):
    clock = Clock(monkeypatch)
    cfg = live_cfg(tmp_path)
    journal = Journal(cfg.journal_path)
    try:
        ticket(journal, "t-1", closed=START + timedelta(hours=1), pnl=950.0, r=2.0)  # journal: target reached
        venue = RetainingVenue([ev(30, "realized", -30.0, trade="5", tran=5)], error=BrokerError("bakımda"))
        god_on(cfg)
        cli.god_check(cfg, venue, journal, [])
        assert god.load(cfg).source == "günlük" and god.load(cfg).target_reached
        venue.error = None
        clock.advance(minutes=15)
        assert cli.god_check(cfg, venue, journal, []) is None
    finally:
        journal.close()
    state = god.load(cfg)
    assert venue.closed == 0 and state.on
    assert state.source == "borsa" and not state.target_reached
    assert state.peak == pytest.approx(70.0) and state.floor == pytest.approx(50.0)


# --- panel and Telegram ---------------------------------------------------------------------------------------------


def test_panel_without_a_start_calls_the_venue_at_most_once_a_minute(tmp_path):
    cfg = live_cfg(tmp_path, extra="")
    venue = RetainingVenue(MANUAL_HALF_CLOSE)
    for seconds in (0, 10, 20, 50):
        block = panel.build_state(cfg, NOW + timedelta(seconds=seconds), live=True, venue=lambda: venue)["realized"]
        assert block["net"] == pytest.approx(58.48)
    assert venue.since == [NOW - income.RETENTION]
    panel.build_state(cfg, NOW + timedelta(seconds=70), live=True, venue=lambda: venue)
    assert venue.since[1] == NOW - income.OVERLAP


def test_a_close_counts_its_opening_commission():
    events = [ev(0, "fee", -0.4, trade="1"), ev(60, "realized", 0.5, trade="2"), ev(60, "fee", -0.4, trade="2")]
    closes, points, _ = panel._venue_closes(events, [], 100.0, START)
    assert [c["pnl"] for c in closes] == pytest.approx([-0.3])
    steps = panel._steps(100.0, None, closes, points)
    assert (steps["wins"], steps["losses"]) == (0, 1)
    assert points[-1]["equity"] == pytest.approx(99.7)


def test_telegram_durum_uses_the_same_source_as_the_panel(monkeypatch, tmp_path):
    Clock(monkeypatch)
    cfg = live_cfg(tmp_path)
    venue = RetainingVenue(MANUAL_HALF_CLOSE)
    monkeypatch.setattr(panel, "_venue_broker", lambda cfg, live: venue if live else None)
    bot = telegram_bot.TelegramApprovals(cfg, True, "1:T", 4242, opener=lambda *a, **k: None, log=lambda m: None)
    assert "158.48" in bot.status_text()


def test_god_mode_texts_say_the_whole_account_counts():
    page = panel._page().decode("utf-8")
    assert "elle açtıklarınız dahil" in page
    assert "hesaptaki bütün pozisyonları kapatır" in page


def test_events_round_trip_through_the_journal(journal):
    events = [ev(1, "realized", 5.0, trade="1", tran=1), IncomeEvent(START, ETH, "fee", -2.0, "2", "BNB", "2", True)]
    assert journal.store_income("ccxt:x", events) == 2
    assert journal.store_income("ccxt:x", events) == 0
    assert journal.income_events("ccxt:x") == [events[1], events[0]]
    assert journal.income_events("ccxt:x", START + timedelta(seconds=30)) == [events[0]]
    assert journal.income_events("other") == []
