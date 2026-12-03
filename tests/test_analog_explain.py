"""Beginner explanations, the panel preview row and the "Benzerler" mini-panel for analog tickets."""

import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from tradeagent import actions, cli, explain
from tradeagent.config import load_config
from tradeagent.journal import Journal
from tradeagent.models import OrderTicket
from tests.test_analog import random_ohlc
from tests.test_analog_watch import store_frame
from tests.test_cli import StubMarketData, write_config
from tests.test_explain import long_setup

PANEL = Path(actions.__file__).with_name("panel.html")

STRATEGY = {
    "status": "ok", "kind": "strategy", "timeframe": "1h", "k": 3, "bars": 30000, "horizon": 24, "count": 84,
    "side": "long", "share": 0.62, "up_share": 0.62, "down_share": 0.36, "hit_rate": 0.45, "break_even": 0.3,
    "expectancy_r": 0.21, "stop_atr": 1.1, "target_atr": 2.4, "mae_p90": 1.0, "mean_distance": 0.12,
    "verdict": "signal", "reason": "", "stop_percentile": 90.0, "stop_buffer_atr": 0.1, "trail_pct": 0.8,
    "trail_activation": 101.5, "matches": [],
}


def analog_ticket(**overrides) -> OrderTicket:
    fields = dict(id="t-a0000001", setup_id="analog:1h:k3:0000001", symbol="ETH/USDT:USDT", side="long", entry=100.0,
                  stop=98.9, targets=[102.4], qty=4.0, risk_pct=0.5, fee_rate=0.0005, market="futures",
                  timeframe="1h", trail_pct=0.8, trail_activation=101.5, analog=dict(STRATEGY),
                  reason="Benzer mum: test", created_at=datetime.now(UTC))
    fields.update(overrides)
    return OrderTicket(**fields)


def text(parts) -> str:
    return "\n".join(f"{title}: {body}" for title, body in parts)


# --- explanation ---------------------------------------------------------------------------------------------


def test_analog_ticket_is_explained_step_by_step_for_a_beginner():
    parts = explain.explain(analog_ticket(), None)
    titles = [title for title, _ in parts]
    assert "Geçmişte benzer mumlar" in titles
    out = text(parts)
    for needle in ("son 3", "1h", "30.000", "84", "%62'si", "yükseldi", "%45'i"):
        assert needle in out, needle
    assert "benzer örneklerin %90'ında fiyat bundan daha fazla ters gitmedi" in out
    assert "'önce düşürüp stop patlatma' iğnelerinde çıkmayalım" in out
    assert "İz süren stop" in titles and "101,5" in out and "%0,8" in out
    assert ("Geçmişte işe yarayan bir yapı gelecekte de işe yarayacak diye bir garanti yok; "
            "benzer örnekler birbirine bağımlı olabilir.") in out
    assert "elle" not in out.lower()


def test_ict_ticket_gets_a_look_alike_step_with_its_hit_rate():
    setup = long_setup()
    summary = dict(STRATEGY, kind="ict", verdict="pass", hit_rate=0.41, break_even=0.31)
    ticket = replace(setup.ticket, analog=summary)
    out = text(explain.explain(ticket, setup))
    assert "Geçmişte benzer mumlar" in out and "%41'i stoptan önce hedefe" in out
    assert "Genel yön" in out  # the ICT steps are still there
    assert "garanti yok" in out


def test_without_history_the_step_says_so_plainly():
    setup = long_setup()
    ticket = replace(setup.ticket, analog={"status": "no_data", "kind": "ict", "timeframe": "15m", "verdict": "info",
                                            "reason": "geçmiş veri yok"})
    out = text(explain.explain(ticket, setup))
    assert "geçmiş veri yok" in out.lower() and "tradeagent history" in out


def test_tickets_without_a_summary_are_explained_as_before():
    setup = long_setup()
    titles = [t for t, _ in explain.explain(setup.ticket, setup)]
    assert "Geçmişte benzer mumlar" not in titles


def test_locative_suffix_follows_the_number():
    assert [explain.percent_in(v) for v in (90, 38, 6, 100, 75)] == ["%90'ında", "%38'inde", "%6'sında", "%100'ünde", "%75'inde"]


# --- panel: preview row, chart levels and the look-alike sparklines ------------------------------------------


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    monkeypatch.setattr(StubMarketData, "price", None)
    monkeypatch.setattr(cli, "MarketData", StubMarketData)
    actions._BROKERS.clear()
    return write_config(tmp_path)


def save(config_path, ticket: OrderTicket) -> None:
    journal = Journal(load_config(config_path).journal_path)
    try:
        journal.save_ticket(ticket)
    finally:
        journal.close()


def test_preview_has_a_look_alike_row_and_the_trailing_stop_instead_of_tp1(config_path, monkeypatch):
    price = 100.2
    monkeypatch.setattr(StubMarketData, "price", price)
    ticket = analog_ticket(symbol="BTC/USDT", market="spot", leverage=1.0)
    save(config_path, ticket)
    body = actions.preview(load_config(config_path), False, {"ticket_id": ticket.id})
    facts = dict(body["facts"])
    assert facts["Geçmiş benzerler"].startswith("84 benzer (son 3 mum, 1h)")
    assert "%45" in facts["Geçmiş benzerler"] and "+0,21R" in facts["Geçmiş benzerler"]
    assert "iz süren stop" in facts["Kademeli kâr"]
    assert any(title == "Geçmişte benzer mumlar" for title, _ in body["explanation"])


def test_preview_row_without_history(config_path):
    from tests.test_cli import scanned_ticket_id

    ticket_id = scanned_ticket_id(config_path)
    body = actions.preview(load_config(config_path), False, {"ticket_id": ticket_id})
    assert dict(body["facts"])["Geçmiş benzerler"] == "geçmiş veri yok"


def test_candles_of_an_analog_ticket_carry_the_best_matches_as_small_charts(config_path):
    cfg = load_config(config_path)
    frame = random_ohlc(600, freq="1h")
    store_frame(cfg, "BTC/USDT", "1h", frame)
    ends = [100, 250, 400]
    summary = dict(STRATEGY, matches=[int(frame.index[e].timestamp() * 1000) for e in ends], k=3, horizon=24)
    ticket = analog_ticket(symbol="BTC/USDT", market="spot", leverage=1.0, analog=summary)
    save(config_path, ticket)
    body = actions.candles(cfg, False, {"symbol": "BTC/USDT", "timeframe": "1h", "ticket_id": ticket.id})
    shown = body["analog_matches"]
    assert shown["k"] == 3 and shown["horizon"] == 24 and shown["side"] == "long"
    assert len(shown["matches"]) == 3
    first = shown["matches"][0]
    assert len(first["candles"]) == 3 + 24
    assert first["candles"][2][0] == summary["matches"][0]  # the pattern ends on the third candle
    assert first["candles"][0][1:] == [pytest.approx(v) for v in frame.iloc[98][["open", "high", "low", "close"]]]
    went_up = frame["close"].iloc[100 + 24] > frame["close"].iloc[100]
    assert first["good"] is bool(went_up)
    assert body["levels"]["trail_activation"] == 101.5


def test_candles_of_other_tickets_have_no_matches(config_path):
    from tests.test_cli import scanned_ticket_id

    ticket_id = scanned_ticket_id(config_path)
    body = actions.candles(load_config(config_path), False, {"symbol": "BTC/USDT", "timeframe": "15m", "ticket_id": ticket_id})
    assert "analog_matches" not in body


def test_analog_matches_without_a_history_file_are_simply_left_out(config_path):
    ticket = analog_ticket(symbol="BTC/USDT", market="spot", leverage=1.0, analog=dict(STRATEGY, matches=[1, 2]))
    save(config_path, ticket)
    body = actions.candles(load_config(config_path), False, {"symbol": "BTC/USDT", "timeframe": "1h", "ticket_id": ticket.id})
    assert "analog_matches" not in body and body["candles"]


def test_panel_draws_the_look_alikes_under_the_chart():
    html = PANEL.read_text(encoding="utf-8")
    assert 'id="dlg-analogs"' in html and "Benzerler" in html
    assert re.search(r"function drawAnalogs\(", html)
    assert "analog_matches" in html
    assert "trail_activation" in html and "İz süren stop" in html
