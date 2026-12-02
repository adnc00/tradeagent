"""The dialog chart draws the setup's reasoning: /api/candles returns the levels of a ticket."""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tradeagent import actions, cli, exits
from tradeagent.config import load_config
from tradeagent.journal import Journal
from tradeagent.models import OrderTicket
from tradeagent.risk import liquidation_price
from tests.test_cli import StubMarketData, scanned_ticket_id, write_config

PANEL = Path(actions.__file__).with_name("panel.html")


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    monkeypatch.setattr(StubMarketData, "price", None)
    monkeypatch.setattr(cli, "MarketData", StubMarketData)
    actions._BROKERS.clear()
    return write_config(tmp_path)


def save_manual(config_path, **overrides) -> OrderTicket:
    fields = dict(id="t-mchart01", setup_id="manual", symbol="BTC/USDT", side="long", entry=100.0, stop=95.0,
                  targets=[110.0], qty=0.0, leverage=1.0, market="spot", timeframe="elle",
                  reason="[kullanıcı] test", created_at=datetime.now(UTC))
    fields.update(overrides)
    ticket = OrderTicket(**fields)
    journal = Journal(load_config(config_path).journal_path)
    try:
        journal.save_user_ticket(ticket)
    finally:
        journal.close()
    return ticket


def test_candles_without_a_ticket_have_no_levels(config_path):
    body = actions.candles(load_config(config_path), False, {"symbol": "BTC/USDT", "timeframe": "15m"})
    assert body["candles"] and "levels" not in body


def test_candles_of_a_scanned_ticket_carry_the_setup_reasoning(config_path):
    ticket_id = scanned_ticket_id(config_path)
    cfg = load_config(config_path)
    journal = Journal(cfg.journal_path)
    try:
        ticket = journal.get_ticket(ticket_id)
        setup = journal.get_setup(ticket.setup_id)
    finally:
        journal.close()
    body = actions.candles(cfg, False, {"symbol": "BTC/USDT", "timeframe": "15m", "ticket_id": ticket_id})
    levels = body["levels"]
    assert levels["entry"] == ticket.entry and levels["stop"] == ticket.stop and levels["target"] == ticket.targets[0]
    assert levels["side"] == "long"
    assert levels["sweep_level"] == setup.sweep_level and levels["sweep_extreme"] == setup.sweep_extreme
    assert levels["sweep_kind"] == setup.sweep_kind and levels["sweep_name"]
    assert levels["mss_level"] == setup.mss_level
    assert levels["mss_at"] == int(setup.mss_at.timestamp() * 1000)
    assert (levels["fvg_top"], levels["fvg_bottom"]) == (setup.fvg_top, setup.fvg_bottom)
    assert "liquidation" not in levels  # spot ticket: no liquidation
    plan = exits.plan_for_ticket(ticket, cfg, None)
    assert plan is not None and levels["tp1"] == plan.tp1_price  # staged take-profit: the first partial exit
    first, last = body["candles"][0][0], body["candles"][-1][0]
    assert first <= levels["mss_at"] <= last  # the synthetic MSS sits inside the 120-candle window


def test_a_manual_ticket_gets_its_orders_and_the_price_only_partial_plan(config_path):
    save_manual(config_path)
    body = actions.candles(load_config(config_path), False, {"symbol": "BTC/USDT", "ticket_id": "T-MCHART01"})
    # qty 0 until the preview sizes it: tp1 is planned on price alone (1R from the entry)
    assert body["levels"] == {"entry": 100.0, "stop": 95.0, "target": 110.0, "side": "long", "tp1": 105.0}


def test_a_futures_ticket_includes_its_liquidation_price(config_path):
    save_manual(config_path, id="t-mchart02", symbol="BTC/USDT:USDT", market="futures", leverage=10.0, side="short",
                entry=100.0, stop=104.0, targets=[90.0])
    cfg = load_config(config_path)
    body = actions.candles(cfg, False, {"symbol": "BTC/USDT:USDT", "ticket_id": "t-mchart02"})
    assert body["levels"]["liquidation"] == pytest.approx(liquidation_price(100.0, 10.0, "short", cfg.risk.mmr))
    assert body["levels"]["side"] == "short"


def test_an_unknown_ticket_still_returns_the_candles(config_path):
    body = actions.candles(load_config(config_path), False, {"symbol": "BTC/USDT", "ticket_id": "t-nope"})
    assert body["candles"] and "levels" not in body


# --- panel page: god mode icon switch and chart drawings ---------------------------------------------------


def test_god_switch_is_a_glass_box_with_a_human_and_a_devil_icon():
    html = PANEL.read_text(encoding="utf-8")
    button = re.search(r'<button[^>]*id="god-switch".*?</button>', html, re.S).group(0)
    assert 'role="switch"' in button and 'aria-checked="false"' in button and "aria-label=" in button and "title=" in button
    assert button.count("<svg") == 2
    assert 'class="god-icon human"' in button and 'class="god-icon devil"' in button
    assert 'class="god-thumb"' in button and 'id="god-label"' in button


def test_ticket_chart_requests_its_levels_and_can_hide_the_drawings():
    html = PANEL.read_text(encoding="utf-8")
    assert re.search(r'act\("/api/candles",\s*\{[^}]*ticket_id', html)
    assert 'id="dlg-draw"' in html and "Çizimleri göster" in html
    assert 'id="dlg-legend"' in html
    for label in ("Yön değişimi (MSS)", "FVG (fiyat boşluğu)", "Kısmi kâr", "Likidasyon", "Likidite: süpürülen"):
        assert label in html
