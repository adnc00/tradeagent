"""Panel actions: approve, edit, open, cancel, close, protect and kill through the local panel.

The user decides (2026-11-26): a click on the panel's button is the approval, on demo
and on real money; every risk rule is shown, and only rules that make an order
impossible or nonsensical block (``cli.HARD_RULES``, a price already through the
stop, the venue's own minimums). The ticket is still venue-rounded, re-sized,
claimed atomically and re-checked right before it is sent. Nothing here runs
without a request from the panel page (token + Origin + JSON, see ``panel``).
"""

import math
import re
import secrets
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from tradeagent import cli
from tradeagent.brokers.data import market_type
from tradeagent.exits import plan_for_ticket
from tradeagent.explain import explain, tr
from tradeagent.journal import USER_PREFIX, Journal
from tradeagent.models import OrderTicket
from tradeagent.risk import ticket_metrics


@dataclass
class ActionError(Exception):
    code: int
    message: str
    extra: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        return {"error": self.message, **self.extra}


def _ticket_dict(ticket: OrderTicket) -> dict[str, Any]:
    return {
        "id": ticket.id,
        "symbol": ticket.symbol,
        "side": ticket.side.value,
        "market": ticket.market,
        "timeframe": ticket.timeframe,
        "entry": ticket.entry,
        "stop": ticket.stop,
        "targets": list(ticket.targets),
        "qty": ticket.qty,
        "leverage": ticket.leverage,
        "status": ticket.status,
    }


def _orders(orders) -> list[dict[str, Any]]:
    return [
        {"role": o.role, "side": o.side, "qty": o.qty, "price": o.price, "status": o.status, "id": o.id, "note": o.note}
        for o in orders
    ]



def _load(journal: Journal, ticket_id: object, *, status: str) -> OrderTicket:
    ticket = journal.get_ticket(str(ticket_id or "").strip().lower())
    if ticket is None:
        raise ActionError(404, f"Bilet bulunamadı: {ticket_id}")
    if ticket.status != status:
        raise ActionError(409, f"Bilet {ticket.id} durumu '{ticket.status}'; bu işlem yalnızca '{status}' biletlerde yapılır.")
    return ticket


# One connection per account for the panel's lifetime: rebuilding a ccxt client reloads ~1000
# markets and made every preview take ~15 s. Paper brokers are rebuilt (their state is a file).
_BROKERS: dict[tuple, Any] = {}


def _broker(cfg, symbol: str, live: bool):
    from tradeagent.brokers.data import asset_class
    from tradeagent.brokers.paper import PaperBroker

    key = (str(cfg.source), cli.live_enabled(cfg, live), asset_class(symbol) if cli.live_enabled(cfg, live) else "paper")
    cached = _BROKERS.get(key)
    if cached is not None:
        return cached
    broker = cli.make_broker(cfg, symbol, live)
    if not isinstance(broker, PaperBroker):
        _BROKERS[key] = broker
    return broker


def _account_brokers(cfg, live: bool) -> list:
    key = (str(cfg.source), cli.live_enabled(cfg, live), "account")
    if key not in _BROKERS:
        _BROKERS[key] = cli.account_brokers(cfg, live)
    return _BROKERS[key]


def _prepared(cfg, live: bool, journal: Journal, ticket: OrderTicket):
    broker = _broker(cfg, ticket.symbol, live)
    prepared, state, reasons, warnings = cli.prepare_user_ticket(ticket, broker, journal, cfg, quick=True)
    return broker, prepared, state, reasons, warnings


def _setup_of(journal: Journal, ticket: OrderTicket):
    if not ticket.setup_id or ticket.setup_id == "manual":
        return None
    return journal.get_setup(ticket.setup_id)


def _preview_body(
    cfg, live: bool, broker, prepared: OrderTicket, state, reasons: list[str], warnings: list[str] | None = None,
    setup=None,
) -> dict[str, Any]:
    metrics = ticket_metrics(prepared, state.equity, cfg.risk.mmr)
    gain = metrics.rr * metrics.risk_amount if metrics.rr is not None else None
    partial = plan_for_ticket(prepared, cfg, broker)
    return {
        "facts": [["Kademeli kâr", _staged_fact(prepared, partial)], ["Geçmiş benzerler", _analog_fact(prepared)]],
        "tp1_price": partial.tp1_price if partial is not None else None,
        "ticket": _ticket_dict(prepared),
        "metrics": {
            "notional": metrics.notional,
            "margin": metrics.margin,
            "risk_amount": metrics.risk_amount,
            "risk_pct": metrics.risk_pct,
            "rr": metrics.rr,
            "gain": gain,
            "gain_pct": gain / state.equity * 100.0 if gain is not None and state.equity else None,
            "liquidation": metrics.liquidation,
            "equity": state.equity,
            "currency": cli.quote_currency(prepared.symbol),
        },
        "account": {"broker": broker.name, "environment": broker.environment, "real_money": not getattr(broker, "is_demo", False)},
        "reasons": reasons,
        "warnings": warnings or [],
        "explanation": explain(prepared, setup, partial=partial),
    }


def _staged_fact(ticket: OrderTicket, partial) -> str:
    """One line for the preview: how the target is reached step by step (or that it is one step)."""
    if partial is None and ticket.trail_pct is not None and ticket.trail_activation is not None:
        return (f"yok: kâr iz süren stop ile korunur (%{tr(ticket.trail_pct)} geri dönüşte kapanır, "
                f"{tr(ticket.trail_activation)} seviyesinden sonra devrede) · hedef @ {tr(ticket.take_profit)}")
    if partial is None:
        return "yok: pozisyon hedefte tek seferde kapanır"
    text = f"%{tr(partial.pct)} @ {tr(partial.tp1_price)} ({tr(partial.r)}R) · kalan @ {tr(ticket.take_profit)}"
    return text + (" · sonra stop girişe" if partial.move_stop else "")


def _analog_fact(ticket: OrderTicket) -> str:
    """One line for the preview: what the look-alikes in the stored history did (or why there are none)."""
    summary = ticket.analog
    if not summary:
        return "-"
    if summary.get("status") != "ok":
        return str(summary.get("reason") or summary.get("status") or "-")
    text = f"{summary.get('count', 0)} benzer (son {summary.get('k')} mum, {summary.get('timeframe')})"
    hit = summary.get("hit_rate")
    if hit is not None:
        text += f" · %{tr(round(float(hit) * 100))}'i stoptan önce hedefe"
    expectancy = summary.get("expectancy_r")
    if expectancy is not None:
        text += f" · beklenti {'+' if float(expectancy) >= 0 else ''}{tr(round(float(expectancy), 2))}R"
    return text


def preview(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    journal = Journal(cfg.journal_path)
    try:
        ticket = _load(journal, body.get("ticket_id"), status="new")
        broker, prepared, state, reasons, warnings = _prepared(cfg, live, journal, ticket)
        return _preview_body(cfg, live, broker, prepared, state, reasons, warnings, _setup_of(journal, ticket))
    finally:
        journal.close()


def execute(cfg, live: bool, body: dict[str, Any], *, source: str = "panel") -> dict[str, Any]:
    """The single-click approval. ``source`` names where the click came from in the journal notes
    (the panel, or the Telegram button, which uses exactly this path)."""
    journal = Journal(cfg.journal_path)
    try:
        ticket = _load(journal, body.get("ticket_id"), status="new")
        broker, prepared, state, reasons, warnings = _prepared(cfg, live, journal, ticket)
        if reasons:
            journal.add_ticket_note(ticket.id, f"{source} onayı reddedildi: " + " | ".join(reasons))
            raise ActionError(409, "Bu emir gönderilemez; hiçbir emir gönderilmedi.", {"reasons": reasons})
        note = "panelden onaylandı (tıklama)" if source == "panel" else f"{source} üzerinden onaylandı (düğme)"
        if warnings:
            note += "; kullanıcı uyarıları gördü: " + " | ".join(warnings)
        journal.add_ticket_note(ticket.id, note)
        mode = "live" if cli.live_enabled(cfg, live) else "paper"
        outcome = cli.send_confirmed(prepared, broker, journal, cfg, mode, quick=True, user=True)
        result = {"status": outcome.status, "lines": outcome.lines, "orders": _orders(outcome.orders)}
        if outcome.status == "sent":
            return result
        codes = {"busy": 409, "rejected": 409, "failed": 502, "unknown": 500}
        raise ActionError(codes.get(outcome.status, 500), " ".join(outcome.lines), result)
    finally:
        journal.close()


def dismiss(cfg, live: bool, body: dict[str, Any], *, source: str = "panel") -> dict[str, Any]:
    journal = Journal(cfg.journal_path)
    try:
        ticket = _load(journal, body.get("ticket_id"), status="new")
        where = "panelden" if source == "panel" else f"{source} üzerinden"
        journal.set_ticket_status(ticket.id, "canceled", note=f"{where} reddedildi; gönderilmedi")
        return {"status": "canceled"}
    finally:
        journal.close()


def cancel(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    journal = Journal(cfg.journal_path)
    try:
        ticket = _load(journal, body.get("ticket_id"), status="submitted")
        broker = _broker(cfg, ticket.symbol, live)
        outcome = broker.cancel_entry(ticket)
        if outcome is None:
            raise ActionError(501, f"{broker.name} için girişi tek başına iptal etme desteklenmiyor; borsadan iptal edin.")
        if outcome == "filled":
            journal.set_ticket_status(ticket.id, "open", note="iptal istendi ama giriş dolmuştu; koruyucu emirler yerinde")
            return {"status": "filled", "message": "Giriş zaten dolmuş; pozisyon açık, stop ve hedef yerinde."}
        journal.set_ticket_status(ticket.id, "canceled", note="panelden iptal edildi (giriş dolmamıştı)")
        return {"status": "canceled"}
    finally:
        journal.close()


def kill(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    enabled = cli.live_enabled(cfg, live)
    brokers = _account_brokers(cfg, live)
    if not brokers:
        raise ActionError(503, "Kullanılabilir hesap yok (API anahtarlarını .env'de tanımlayın).")
    journal = Journal(cfg.journal_path)
    problems: list[str] = []
    try:
        for broker in brokers:
            try:
                cli.refresh(broker, journal)
                problems.extend(cli._kill_broker(broker, journal, enabled))
            except Exception as exc:  # report and continue with the next account
                problems.append(f"{broker.name}: {exc}")
    finally:
        journal.close()
    return {"problems": problems}


# --- edit a ticket / open one by hand -----------------------------------------------------------------


def _number(body: dict[str, Any], key: str, label: str) -> float:
    value = body.get(key)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ActionError(400, f"{label} geçerli bir sayı olmalı.") from None
    if not math.isfinite(number) or number <= 0:
        raise ActionError(400, f"{label} pozitif bir sayı olmalı.")
    return number


def _levels(side: str, body: dict[str, Any]) -> tuple[float, float, float]:
    entry = _number(body, "entry", "Giriş")
    stop = _number(body, "stop", "Stop")
    target = _number(body, "target", "Hedef")
    if side == "long" and not stop < entry < target:
        raise ActionError(400, "Long için stop < giriş < hedef olmalı.")
    if side == "short" and not target < entry < stop:
        raise ActionError(400, "Short için hedef < giriş < stop olmalı.")
    return entry, stop, target


def _risk_pct(cfg, body: dict[str, Any]) -> float:
    if body.get("risk_pct") in (None, ""):
        return cfg.risk.risk_pct
    value = _number(body, "risk_pct", "Risk yüzdesi")
    if value > 100:
        raise ActionError(400, "Risk yüzdesi bakiyenin %100'ünü aşamaz.")
    return value  # above risk.max_risk_pct it is a warning in the preview, not a block


def _leverage(cfg, body: dict[str, Any], default: float) -> float:
    if body.get("leverage") in (None, "", "auto"):
        return default
    value = _number(body, "leverage", "Kaldıraç")
    if not value.is_integer() or not 1 <= value <= 125:
        raise ActionError(400, "Kaldıraç 1 ile 125 arasında tam sayı olmalı.")
    return value


def modify(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    journal = Journal(cfg.journal_path)
    try:
        ticket = _load(journal, body.get("ticket_id"), status="new")
        entry, stop, target = _levels(ticket.side.value, body)
        sign = ticket.side.sign
        targets = [target] + [t for t in ticket.targets[1:] if (t - target) * sign > 0]
        edited = replace(
            ticket, entry=entry, stop=stop, targets=targets, risk_pct=_risk_pct(cfg, body),
            leverage=_leverage(cfg, body, ticket.leverage), reason=f"{USER_PREFIX} panelden düzenlendi",
        )
        journal.save_user_ticket(edited)
        journal.add_ticket_note(
            ticket.id, f"panelden düzenlendi: giriş {entry:g}, stop {stop:g}, hedef {target:g}, "
            f"risk %{edited.risk_pct:g}, kaldıraç {edited.leverage:g}x"
        )
        stored = journal.get_ticket(ticket.id)
        broker, prepared, state, reasons, warnings = _prepared(cfg, live, journal, stored)
        return _preview_body(cfg, live, broker, prepared, state, reasons, warnings, _setup_of(journal, stored))
    finally:
        journal.close()


_SYMBOL = re.compile(r"^[A-Z0-9]{1,20}(/[A-Z0-9]{1,10}(:[A-Z0-9]{1,10})?|\.IS)?$")


def _symbol(body: dict[str, Any]) -> str:
    symbol = str(body.get("symbol") or "").strip().upper()
    if not _SYMBOL.match(symbol):
        raise ActionError(400, "Sembol biçimi: BTC/USDT:USDT (vadeli), BTC/USDT (spot), AAPL veya THYAO.IS.")
    return symbol


def manual(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(body)
    side = str(body.get("side") or "").lower()
    if side not in ("long", "short"):
        raise ActionError(400, "Yön long ya da short olmalı.")
    entry, stop, target = _levels(side, body)
    ticket = OrderTicket(
        id="t-m" + secrets.token_hex(4), setup_id="manual", symbol=symbol, side=side, entry=entry, stop=stop,
        targets=[target], qty=0.0, leverage=_leverage(cfg, body, cfg.scanner.leverage), risk_pct=_risk_pct(cfg, body),
        fee_rate=cfg.fee_rate, market=market_type(symbol, cfg.crypto.exchange), timeframe="elle",
        reason=f"{USER_PREFIX} panelden elle açıldı", created_at=datetime.now(UTC),
    )
    journal = Journal(cfg.journal_path)
    try:
        journal.save_user_ticket(ticket)
        journal.add_ticket_note(ticket.id, "panelden elle oluşturuldu")
        broker, prepared, state, reasons, warnings = _prepared(cfg, live, journal, ticket)
        return _preview_body(cfg, live, broker, prepared, state, reasons, warnings, None)
    finally:
        journal.close()


def price(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(body)
    broker = _broker(cfg, symbol, live)
    value = cli.current_price(broker, cfg, symbol)
    if value is None:
        raise ActionError(502, f"{symbol} için fiyat alınamadı.")
    return {"symbol": symbol, "price": value, "market": market_type(symbol, cfg.crypto.exchange),
            "risk_pct": cfg.risk.risk_pct, "max_risk_pct": cfg.risk.max_risk_pct, "max_leverage": cfg.risk.max_leverage}


# --- positions on the venue ---------------------------------------------------------------------------------


def positions(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    """Every open position of the panel's account(s), with its protective orders and its ticket."""
    journal = Journal(cfg.journal_path)
    out = []
    try:
        for broker in _account_brokers(cfg, live):
            tickets = {t.symbol: t.id for t in journal.open_tickets(broker.name)}
            for p in broker.get_positions():
                stop, take_profit = p.stop, p.take_profit
                if stop is None or take_profit is None:
                    for order in broker.get_open_orders(p.symbol):
                        if order.role == "stop" and stop is None:
                            stop = order.price
                        elif order.role == "take_profit" and take_profit is None:
                            take_profit = order.price
                out.append({
                    "broker": broker.name, "environment": broker.environment,
                    "real_money": not getattr(broker, "is_demo", False),
                    "symbol": p.symbol, "side": p.side.value, "qty": p.qty, "entry": p.entry_price,
                    "mark": p.mark_price, "unrealized_pnl": p.unrealized_pnl, "leverage": p.leverage,
                    "liquidation": p.liquidation, "stop": stop, "take_profit": take_profit,
                    "ticket": tickets.get(p.symbol), "currency": cli.quote_currency(p.symbol),
                })
    finally:
        journal.close()
    return {"positions": out}


def _holder(cfg, live: bool, symbol: str):
    for broker in _account_brokers(cfg, live):
        if any(p.symbol == symbol for p in broker.get_positions()):
            return broker
    raise ActionError(404, f"{symbol} için açık pozisyon yok.")



def close(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(body)
    try:
        fraction = float(body.get("fraction", 1.0))
    except (TypeError, ValueError):
        raise ActionError(400, "Kapatılacak oran bir sayı olmalı (ör. 0.5 = yarısı).") from None
    if not (math.isfinite(fraction) and 0 < fraction <= 1):
        raise ActionError(400, "Kapatılacak oran 0'dan büyük ve en fazla 1 olmalı.")
    broker = _holder(cfg, live, symbol)
    closer = getattr(broker, "close_position", None)
    if closer is None:
        raise ActionError(501, f"{broker.name} için tek pozisyon kapatma desteklenmiyor; Acil durdur'u kullanın.")
    try:
        result = closer(symbol, fraction)
    except cli.BrokerError as exc:
        raise ActionError(409, str(exc)) from None
    return {"status": result.status, "qty": result.qty, "symbol": symbol, "fraction": fraction}


def protect(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(body)
    levels = {}
    for key, label in (("stop", "Stop"), ("take_profit", "Hedef")):
        levels[key] = None if body.get(key) in (None, "") else _number(body, key, label)
    broker = _holder(cfg, live, symbol)
    setter = getattr(broker, "set_protection", None)
    if setter is None:
        raise ActionError(501, f"{broker.name} için stop/hedef değiştirme desteklenmiyor.")
    try:
        legs = setter(symbol, stop=levels["stop"], take_profit=levels["take_profit"])
    except cli.BrokerError as exc:
        raise ActionError(409, str(exc)) from None
    return {"orders": _orders(legs)}


def _chart_levels(cfg, ticket_id: object) -> dict[str, Any] | None:
    """The price levels the dialog chart draws for a ticket: its orders and, for a scanned ticket, the
    setup's reasoning (swept liquidity, market structure shift, fair value gap). ``None`` when the
    journal has no such ticket. ``tp1`` is the staged take-profit's first partial exit, when it has one:
    for a sent ticket the leg that was placed, until it filled."""
    from tradeagent.explain import _LEVEL_TR
    from tradeagent.risk import liquidation_price

    journal = Journal(cfg.journal_path)
    try:
        ticket = journal.get_ticket(str(ticket_id or "").strip().lower())
        if ticket is None:
            return None
        setup = _setup_of(journal, ticket)
        orders = journal.orders_for(ticket.id)
        tp1_taken = journal.partial_done(ticket.id) or any(f["kind"] == "tp1" for f in journal.fills_for(ticket.id))
    finally:
        journal.close()
    levels: dict[str, Any] = {
        "entry": ticket.entry, "stop": ticket.stop, "target": ticket.take_profit, "side": ticket.side.value,
    }
    if ticket.market == "futures" and ticket.leverage >= 1:
        levels["liquidation"] = liquidation_price(ticket.entry, ticket.leverage, ticket.side, cfg.risk.mmr)
    if setup is not None:
        levels.update({
            "sweep_level": setup.sweep_level, "sweep_extreme": setup.sweep_extreme, "sweep_kind": setup.sweep_kind,
            "sweep_name": _LEVEL_TR.get(setup.sweep_kind, setup.sweep_kind),
            "mss_level": setup.mss_level, "mss_at": int(setup.mss_at.timestamp() * 1000),
            "fvg_top": setup.fvg_top, "fvg_bottom": setup.fvg_bottom,
        })
    placed = [o["price"] for o in orders if o["role"] == "tp1" and o["price"] is not None]
    if orders:  # sent: only a placed leg that has not filled yet
        tp1 = placed[0] if placed and not tp1_taken else None
    else:  # not sent yet (a manual ticket has no quantity before the preview): the price-only plan
        plan = plan_for_ticket(ticket if ticket.qty > 0 else replace(ticket, qty=1.0), cfg, None)
        tp1 = plan.tp1_price if plan is not None else None
    if tp1 is not None:
        levels["tp1"] = tp1
    if ticket.trail_activation is not None:
        levels["trail_activation"] = ticket.trail_activation
    return levels


def _analog_matches(cfg, ticket_id: object) -> dict[str, Any] | None:
    """The stored candles around each look-alike of an analog-searched ticket, for small charts under the
    main one: the ``k`` pattern candles and the ``horizon`` candles after them. ``good``: price then moved
    the ticket's way. ``None`` without matches or without the history file."""
    journal = Journal(cfg.journal_path)
    try:
        ticket = journal.get_ticket(str(ticket_id or "").strip().lower())
    finally:
        journal.close()
    summary = ticket.analog if ticket is not None else None
    if not summary or not summary.get("matches") or not summary.get("timeframe"):
        return None
    store = cli.open_history(cfg)
    if store is None:
        return None
    try:
        frame = store.load(cfg.crypto.exchange, ticket.symbol, str(summary["timeframe"]))
    finally:
        store.close()
    k, horizon = int(summary.get("k") or 3), int(summary.get("horizon") or 24)
    side = str(summary.get("side") or ticket.side.value)
    stamps = [int(ts.timestamp() * 1000) for ts in frame.index]
    where = {ts: i for i, ts in enumerate(stamps)}
    shown = []
    for end in summary["matches"]:
        i = where.get(int(end))
        if i is None or i - k + 1 < 0 or i + horizon >= len(frame):
            continue
        part = frame.iloc[i - k + 1: i + horizon + 1]
        rows = [[stamps[i - k + 1 + j], float(r.open), float(r.high), float(r.low), float(r.close)]
                for j, r in enumerate(part.itertuples())]
        moved_up = float(frame["close"].iloc[i + horizon]) > float(frame["close"].iloc[i])
        shown.append({"end": int(end), "candles": rows, "good": moved_up if side == "long" else not moved_up})
    if not shown:
        return None
    return {"k": k, "horizon": horizon, "side": side, "timeframe": summary["timeframe"], "matches": shown}


def candles(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(body)
    timeframe = str(body.get("timeframe") or "15m")
    if timeframe not in cli._TIMEFRAMES:
        raise ActionError(400, "Zaman dilimi geçersiz.")
    try:
        frame = cli.MarketData(cfg.crypto.exchange).get_ohlcv(symbol, timeframe, 120)
    except Exception as exc:
        raise ActionError(502, f"{symbol} mum verisi alınamadı ({exc}).") from None
    rows = [
        [int(ts.timestamp() * 1000), float(r.open), float(r.high), float(r.low), float(r.close)]
        for ts, r in frame.tail(120).iterrows()
    ]
    out: dict[str, Any] = {"symbol": symbol, "timeframe": timeframe, "candles": rows}
    if body.get("ticket_id"):
        levels = _chart_levels(cfg, body.get("ticket_id"))
        if levels is not None:
            out["levels"] = levels
        try:
            matches = _analog_matches(cfg, body.get("ticket_id"))
        except Exception:  # the look-alike charts are an extra: the main chart is shown without them
            matches = None
        if matches is not None:
            out["analog_matches"] = matches
    return out


# --- god mode ------------------------------------------------------------------------------------------------


GOD_BUSY = "God mode durumu şu an başka bir işlem tarafından güncelleniyor; birkaç saniye sonra tekrar deneyin."


def god_mode(cfg, live: bool, body: dict[str, Any]) -> dict[str, Any]:
    from tradeagent import filelock, god

    if not body.get("on"):
        try:
            state, _ = god.switch_off(cfg, "kullanıcı kapattı")
        except filelock.LockBusy:
            raise ActionError(409, GOD_BUSY) from None
        return {"god": {**state.as_dict()}}
    goal = cfg.goal
    if not goal.enabled:
        raise ActionError(400, "God mode için ayrılmış sermaye gerekli: config.yaml → goal.start_capital (ör. 100).")
    enabled = cli.live_enabled(cfg, live)
    account = f"ccxt:{cfg.crypto.exchange}" if enabled else "paper"
    real_money = enabled and not cfg.crypto.testnet
    if not body.get("accept"):
        raise ActionError(400, "God mode kurallarını okuyup onaylayın (stop zorunlu, ayrılan sermaye, iflas freni, kâr kilidi).")
    state = god.GodState(on=True, account=account, real_money=real_money, start_capital=goal.start_capital,
                         target=goal.target, peak=goal.start_capital, since=datetime.now(UTC).isoformat())
    state = god.update(state, goal.start_capital, cfg.god)
    try:
        with god.locked(cfg):
            god.save(cfg, state)
    except filelock.LockBusy:
        raise ActionError(409, GOD_BUSY) from None
    return {"god": state.as_dict()}


ACTIONS = {
    "/api/preview": preview,
    "/api/execute": execute,
    "/api/dismiss": dismiss,
    "/api/cancel": cancel,
    "/api/kill": kill,
    "/api/modify": modify,
    "/api/manual": manual,
    "/api/price": price,
    "/api/positions": positions,
    "/api/close": close,
    "/api/protect": protect,
    "/api/candles": candles,
    "/api/god": god_mode,
}
