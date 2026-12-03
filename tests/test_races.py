"""Races between the watch thread, the Telegram thread and the panel: god mode switched off while the
watch is busy, and the orphan cleanup running while an approval is being sent. No network: fakes only."""

import threading
import time

import pytest

from tradeagent import actions, cli, god
from tradeagent.brokers.paper import PaperBroker
from tradeagent.config import load_config
from tradeagent.journal import Journal
from tests.test_ccxt_broker import SYMBOL, FakeExchange, broker_with, make_ticket
from tests.test_cli import StubMarketData, scanned_ticket_id, ticket_status, write_config
from tests.test_god import GOAL, LIVE, RealMoneyBroker

# --- god mode: no lost update ------------------------------------------------------------------------------


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    monkeypatch.setattr(StubMarketData, "price", None)
    monkeypatch.setattr(cli, "MarketData", StubMarketData)
    return write_config(tmp_path, extra=GOAL)


def test_god_check_never_switches_god_mode_back_on(tmp_path, monkeypatch):
    cfg = load_config(write_config(tmp_path, mode="live", extra=GOAL + LIVE))
    actions.god_mode(cfg, True, {"on": True, "accept": True})

    def slow_equity(*args):  # /godkapat arrives while the watch reads the account
        actions.god_mode(cfg, True, {"on": False})
        return 130.0, "günlük"

    monkeypatch.setattr(cli, "_god_reading", slow_equity)
    journal = Journal(cfg.journal_path)
    try:
        assert cli.god_check(cfg, RealMoneyBroker(), journal, []) is None
    finally:
        journal.close()
    state = god.load(cfg)
    assert state.on is False and state.stopped_reason == "kullanıcı kapattı"


def test_god_check_keeps_a_session_started_meanwhile(tmp_path, monkeypatch):
    cfg = load_config(write_config(tmp_path, mode="live", extra=GOAL + LIVE))
    actions.god_mode(cfg, True, {"on": True, "accept": True})
    restarted = {}

    def slow_equity(*args):  # switched off and on again in the panel during the fetch
        actions.god_mode(cfg, True, {"on": False})
        time.sleep(0.01)
        restarted.update(actions.god_mode(cfg, True, {"on": True, "accept": True})["god"])
        return 5000.0, "günlük"

    monkeypatch.setattr(cli, "_god_reading", slow_equity)
    journal = Journal(cfg.journal_path)
    try:
        assert cli.god_check(cfg, RealMoneyBroker(), journal, []) is None
    finally:
        journal.close()
    state = god.load(cfg)
    assert state.on is True and state.since == restarted["since"]
    assert state.peak == pytest.approx(100.0), "the old session's equity must not land on the new one"


def test_a_brake_seen_after_the_user_switched_off_closes_nothing(tmp_path, monkeypatch):
    cfg = load_config(write_config(tmp_path, mode="live", extra=GOAL + LIVE))
    actions.god_mode(cfg, True, {"on": True, "accept": True})

    def slow_equity(*args):
        actions.god_mode(cfg, True, {"on": False})
        return 10.0, "günlük"  # under the brake

    monkeypatch.setattr(cli, "_god_reading", slow_equity)
    broker = RealMoneyBroker()
    journal = Journal(cfg.journal_path)
    try:
        assert cli.god_check(cfg, broker, journal, []) is None
    finally:
        journal.close()
    assert broker.closed is False
    assert god.load(cfg).stopped_reason == "kullanıcı kapattı"


def test_god_state_changes_wait_for_the_cross_process_lock(tmp_path):
    cfg = load_config(write_config(tmp_path, extra=GOAL))
    actions.god_mode(cfg, False, {"on": True, "accept": True})
    worker = threading.Thread(target=actions.god_mode, args=(cfg, False, {"on": False}))
    with god.locked(cfg):  # another process is in the middle of a read-modify-write
        worker.start()
        time.sleep(0.3)
        assert worker.is_alive()
        assert god.load(cfg).on is True
    worker.join(10)
    assert not worker.is_alive()
    assert god.load(cfg).on is False


def test_unattended_god_send_rechecks_the_switch_right_before_sending(config_path, monkeypatch):
    cfg = load_config(config_path)
    ticket_id = scanned_ticket_id(config_path)
    actions.god_mode(cfg, False, {"on": True, "accept": True})
    original = cli.prepare_user_ticket

    def prepare_then_switch_off(*args, **kwargs):  # /godkapat lands while the ticket is being prepared
        result = original(*args, **kwargs)
        actions.god_mode(cfg, False, {"on": False})
        return result

    monkeypatch.setattr(cli, "prepare_user_ticket", prepare_then_switch_off)
    journal = Journal(cfg.journal_path)
    try:
        outcome = cli.submit_unattended(ticket_id, cli.paper_broker(cfg), journal, cfg, god_mode=True)
    finally:
        journal.close()
    assert outcome.status == "god-off" and not outcome.orders
    assert ticket_status(config_path, ticket_id) == "new"
    assert len(PaperBroker(cfg.paper_state_path).brackets) == 0


def test_unattended_god_send_still_works_while_god_mode_is_on(config_path):
    cfg = load_config(config_path)
    ticket_id = scanned_ticket_id(config_path)
    actions.god_mode(cfg, False, {"on": True, "accept": True})
    journal = Journal(cfg.journal_path)
    try:
        outcome = cli.submit_unattended(ticket_id, cli.paper_broker(cfg), journal, cfg, god_mode=True)
    finally:
        journal.close()
    assert outcome.status == "sent"


class Inbox:
    name = "test"

    def __init__(self):
        self.alerts = []

    def send(self, alert):
        self.alerts.append(alert)


class GodkapatWinsTheLock:
    """``SEND_LOCK`` as the watch sees it when /godkapat got the lock first."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()

    def __enter__(self):
        actions.god_mode(self.cfg, False, {"on": False})
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


def test_watch_does_not_auto_send_after_godkapat_won_the_lock(config_path, monkeypatch):
    cfg = load_config(config_path)
    actions.god_mode(cfg, False, {"on": True, "accept": True})
    box = Inbox()
    monkeypatch.setattr(cli.notify, "notifiers_from_env", lambda *a, **k: [box])
    monkeypatch.setattr(cli, "SEND_LOCK", GodkapatWinsTheLock(cfg))
    assert cli.main(["--config", str(config_path), "watch", "--symbols", "BTC/USDT", "--once"]) == 0
    assert len(PaperBroker(cfg.paper_state_path).brackets) == 0
    (alert,) = [a for a in box.alerts if "BTC/USDT" in a.title]
    assert "otomatik" not in alert.title.lower()  # the normal approval alert instead
    assert "Onaylamak için" in alert.body


# --- orphan cleanup vs. an approval being sent -------------------------------------------------------------


class RacingExchange(FakeExchange):
    """While the cleanup lists the open orders, another thread claims a ticket and places its protective
    legs (the entry is not on the venue yet)."""

    def __init__(self, on_list):
        super().__init__()
        self.on_list = on_list

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        if self.on_list is not None:
            hook, self.on_list = self.on_list, None
            hook()
        return super().fetch_open_orders(symbol, since, limit, params)


def test_cleanup_never_cancels_the_legs_of_a_ticket_being_sent(tmp_path):
    cfg = load_config(write_config(tmp_path))
    journal = Journal(cfg.journal_path)
    ticket = make_ticket()
    journal.save_user_ticket(ticket)

    def approval_in_flight():
        assert journal.claim_for_submission(ticket.id, broker="ccxt:binanceusdm", mode="live")
        for role, price, key in (("stop", 98.0, "stopLossPrice"), ("take_profit", 106.0, "takeProfitPrice")):
            fake.create_order(SYMBOL, "market", "sell", 1.234, None,
                              {key: price, "reduceOnly": True, "clientOrderId": f"{ticket.id}-{role}"})

    fake = RacingExchange(approval_in_flight)
    broker = broker_with(fake)
    try:
        assert broker.cancel_orphans(busy=journal.symbols_in_flight) == []
    finally:
        journal.close()
    assert all(o["status"] == "open" for o in fake.orders.values())


def test_cleanup_still_removes_real_orphans(tmp_path):
    cfg = load_config(write_config(tmp_path))
    journal = Journal(cfg.journal_path)
    fake = FakeExchange()
    fake.create_order(SYMBOL, "market", "sell", 1.0, None, {"stopLossPrice": 98.0, "reduceOnly": True, "clientOrderId": "old-stop"})
    try:
        assert broker_with(fake).cancel_orphans(busy=journal.symbols_in_flight) == [SYMBOL]
    finally:
        journal.close()
    assert all(o["status"] == "canceled" for o in fake.orders.values())


@pytest.mark.parametrize("status", ["submitting", "submitted", "unknown"])
def test_symbols_in_flight_are_the_tickets_being_or_just_sent(tmp_path, status):
    journal = Journal(load_config(write_config(tmp_path)).journal_path)
    try:
        journal.save_user_ticket(make_ticket())
        assert journal.symbols_in_flight() == set()
        journal.set_ticket_status("t-ccxt01", status)
        assert journal.symbols_in_flight() == {SYMBOL}
        journal.set_ticket_status("t-ccxt01", "closed")
        assert journal.symbols_in_flight() == set()
    finally:
        journal.close()


def test_watch_cleans_orphans_under_the_send_lock_with_the_journal(tmp_path):
    seen = []

    class Broker:
        def cancel_orphans(self, *, busy):
            seen.append((cli.SEND_LOCK.locked(), busy()))
            return []

    cfg = load_config(write_config(tmp_path))
    journal = Journal(cfg.journal_path)
    try:
        journal.save_user_ticket(make_ticket())
        journal.set_ticket_status("t-ccxt01", "submitting")
        cli.clean_orphans(Broker(), journal)
    finally:
        journal.close()
    assert seen == [(True, {SYMBOL})]
