"""Command line interface. User-facing text is Turkish.

Safety rules enforced here:

* A live broker is constructed only when the config says ``mode: live`` AND
  the command line has ``--live``. In every other case the local PaperBroker
  is used, even if API keys exist.
* A live confirmation is only read from an interactive terminal (TTY); piped
  or scripted input cannot approve a live order or a live kill.
* ``execute`` rounds prices and quantity exactly as the venue will receive
  them, re-sizes for the executing account, runs the risk engine and the
  stale-ticket guard (current price vs. stop and entry, ticket age), prints
  the full ticket and sends it only if the user types exactly ``ONAY``. It
  then claims the ticket atomically ('submitting') and runs the risk engine
  and the stale-ticket guard again on exactly what will be sent.
* ``kill`` (also ``ONAY``) closes positions first, verifies they are flat and
  only then cancels the remaining orders; protective orders of a position
  that could not be closed are kept.
* No flag, environment variable or config option can answer the
  confirmation on the user's behalf.
"""

import argparse
import hashlib
import json
import math
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd

from tradeagent import analog, exits, god, notify, panel, universe
from tradeagent.explain import explain
from tradeagent.income import account_realized
from tradeagent.brokers.base import Broker, BrokerError, OrderResult, OrderStateUnknown
from tradeagent.brokers.data import DERIVATIVE_EXCHANGES, MarketData, asset_class, market_type
from tradeagent.brokers.paper import PaperBroker
from tradeagent.config import DEFAULT_ENV_PATH, Config, ConfigError, env_is_set, load_config, load_dotenv
from tradeagent.history import TIMEFRAME_MS, HistoryStore, fetch_history
from tradeagent.journal import Journal, JournalError
from tradeagent.models import AccountState, OpenRisk, OrderTicket, Setup
from tradeagent.notify import DISCLAIMER, ISTANBUL, money, num, quote_currency
from tradeagent.risk import (
    check_ticket,
    floor_to_step,
    liquidation_price,
    lot_step,
    auto_leverage,
    position_size,
    symbol_allowed,
    ticket_metrics,
    ticket_risk_amount,
)
from tradeagent.scanner import scan_symbol

CONFIRM_WORD = "ONAY"
EXECUTE_PROMPT = f"Göndermek için tam olarak {CONFIRM_WORD} yazın (başka her şey iptal eder): "
KILL_PROMPT = f"Hepsini kapatıp iptal etmek için tam olarak {CONFIRM_WORD} yazın (başka her şey iptal eder): "
TTY_REFUSAL = (
    "CANLI onay yalnızca etkileşimli bir terminalde (TTY) verilebilir; girdi bir dosyadan, borudan ya da "
    "başka bir programdan geliyor. Hiçbir emir GÖNDERİLMEDİ."
)
EXIT_OK, EXIT_ABORTED, EXIT_REJECTED, EXIT_UNKNOWN = 0, 1, 2, 3
MAX_CANDLES = 1000
KILL_VERIFY_ATTEMPTS = 3
_TIMEFRAMES = {
    "1m": timedelta(minutes=1),
    "2m": timedelta(minutes=2),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "4h": timedelta(hours=4),
    "1d": timedelta(days=1),
    "1wk": timedelta(weeks=1),
}


# --- formatting -------------------------------------------------------------------------------------


def confirm(prompt: str, *, live: bool) -> bool:
    """True only when the user types exactly the confirmation word.

    EOF counts as no. A live confirmation is refused unless stdin is an
    interactive terminal.
    """
    if live and not sys.stdin.isatty():
        print(TTY_REFUSAL)
        return False
    try:
        reply = input(prompt)
    except EOFError:
        reply = ""
    if not sys.stdin.isatty():
        print()  # piped answers are not echoed; keep the transcript readable
    return reply == CONFIRM_WORD


# --- broker selection (live gate) ---------------------------------------------------------------------


def live_enabled(cfg: Config, live_flag: bool) -> bool:
    return cfg.mode == "live" and live_flag


def gate_notice(cfg: Config, live_flag: bool) -> str | None:
    if live_flag and cfg.mode != "live":
        return "Uyarı: --live verildi ama ayarlarda mode: paper; paper kullanılıyor."
    if cfg.mode == "live" and not live_flag:
        return "Bilgi: ayarlarda mode: live ama --live verilmedi; paper kullanılıyor."
    return None


def _env_path(cfg: Config) -> Path:
    return cfg.source.parent / ".env" if cfg.source is not None else DEFAULT_ENV_PATH


def paper_broker(cfg: Config) -> PaperBroker:
    data = MarketData(cfg.crypto.exchange) if cfg.paper.sync else None
    return PaperBroker(
        cfg.paper_state_path,
        initial_equity=cfg.paper.equity,
        market_data=data,
        sync_timeframe=cfg.paper.sync_timeframe,
        partial_exit=cfg.execution,
    )


def make_broker(cfg: Config, symbol: str, live_flag: bool) -> Broker:
    """The broker that would trade ``symbol``; live only with ``mode: live`` AND ``--live``."""
    if not live_enabled(cfg, live_flag):
        return paper_broker(cfg)
    kind = asset_class(symbol)
    if kind == "bist":
        raise BrokerError(
            "BIST için canlı emir desteklenmiyor: aracı kurumların herkese açık bir emir API'si yok. "
            "BIST yalnızca yfinance verisi + paper ile kullanılır."
        )
    load_dotenv(_env_path(cfg))
    if kind == "crypto":
        from tradeagent.brokers import ccxt_broker

        return ccxt_broker.CcxtBroker(
            cfg.crypto.exchange, testnet=cfg.crypto.testnet, allowlist=cfg.risk.allowlist, partial_exit=cfg.execution
        )
    from tradeagent.brokers import alpaca_broker

    return alpaca_broker.AlpacaBroker(paper=cfg.alpaca.paper)


def account_brokers(cfg: Config, live_flag: bool) -> list[Broker]:
    """Brokers whose account a command (positions/kill) works on."""
    if not live_enabled(cfg, live_flag):
        return [paper_broker(cfg)]
    load_dotenv(_env_path(cfg))
    from tradeagent.brokers import alpaca_broker, ccxt_broker

    brokers: list[Broker] = []
    for label, build in (
        (
            "kripto",
            lambda: ccxt_broker.CcxtBroker(
                cfg.crypto.exchange, testnet=cfg.crypto.testnet, allowlist=cfg.risk.allowlist, partial_exit=cfg.execution
            ),
        ),
        ("Alpaca", lambda: alpaca_broker.AlpacaBroker(paper=cfg.alpaca.paper)),
    ):
        try:
            brokers.append(build())
        except BrokerError as exc:
            print(f"{label} hesabı atlandı: {exc}")
    return brokers


# --- journal synchronisation / account state ------------------------------------------------------------


_PAPER_CANCEL_TR = {
    "tp1_first": "fiyat girişe gelmeden ilk kâr hedefine (tp1) ulaştı; emir iptal edildi",
    "target_first": "fiyat girişe gelmeden hedef 1'e ulaştı; emir iptal edildi",
}


def journal_paper_state(broker: PaperBroker, journal: Journal) -> None:
    """Copy paper fills into the journal and mirror bracket status onto tickets."""
    for fill in broker.fills:
        journal.record_fill(fill)
    for bracket in broker.brackets:
        row = journal.ticket_row(bracket.ticket_id)
        if row is None or row["status"] == "closed":
            continue
        target = {"pending": "submitted", "open": "open", "closed": "closed", "canceled": "canceled"}[bracket.status]
        if target == row["status"]:
            continue
        if target == "closed":
            journal.set_ticket_status(
                bracket.ticket_id,
                "closed",
                result_r=bracket.r,
                pnl=bracket.pnl,
                closed_at=bracket.closed_at,
                note=f"kapandı ({bracket.exit_reason}) {num(bracket.exit_price)}, R {num(bracket.r)}",
            )
        else:
            note = _PAPER_CANCEL_TR.get(bracket.exit_reason or "") if target == "canceled" else None
            journal.set_ticket_status(bracket.ticket_id, target, note=note or f"paper durumu: {bracket.status}")


def reconcile_live_tickets(broker: Broker, journal: Journal) -> None:
    """Close tickets the venue no longer holds; mark unverifiable ones 'unknown'.

    A 'submitting' ticket belongs to the process that is sending it right now: its legs
    may be half placed, so it is never reconciled (or its stop cancelled) from here.
    """
    for ticket in journal.open_tickets(broker.name):
        if ticket.status == "submitting":
            continue
        try:
            outcome = broker.reconcile_ticket(ticket)
        except OrderStateUnknown as exc:
            journal.set_ticket_status(ticket.id, "unknown", note=str(exc))
            print(f"DİKKAT: {exc}")
            continue
        if outcome == "closed":
            apply_result(journal, ticket, venue_result(broker, journal, ticket))


_EXIT_TR = {
    "stop": "stop", "take_profit": "take-profit", "close": "piyasa/elle kapanış",
    "partial": "kademeli kâr: bir kısmı erken kârla, kalanı girişteki stopla",
    "trail": "iz süren stop: kârın bir kısmı korunarak kapandı",
}


def venue_result(broker: Broker, journal: Journal, ticket: OrderTicket):
    """The venue's outcome of a finished ticket; ``None`` when unavailable (never raises)."""
    finder = getattr(broker, "ticket_result", None)
    row = journal.ticket_row(ticket.id) or {}
    if finder is None or not row.get("submitted_at"):
        return None
    try:
        return finder(ticket, datetime.fromisoformat(row["submitted_at"]))
    except Exception as exc:  # the result is bookkeeping; never block reconciliation
        print(f"Uyarı: {ticket.id} sonucu borsadan okunamadı ({exc}).")
        return None


def apply_result(journal: Journal, ticket: OrderTicket, result) -> None:
    if result is None:
        journal.set_ticket_status(
            ticket.id, "closed",
            note="borsada pozisyon ya da korumalı çalışan giriş yok; kalan emirler temizlendi (sonuç R bilinmiyor)",
        )
        return
    if result.status == "unfilled":
        journal.set_ticket_status(ticket.id, "canceled", note="giriş hiç dolmadı; kalan emirler temizlendi")
        return
    row = journal.ticket_row(ticket.id) or {}
    risk = row.get("risk_amount") or (ticket_risk_amount(ticket) if ticket.stop is not None else None)
    r = result.pnl / risk if risk else None
    journal.set_ticket_status(
        ticket.id, "closed", result_r=r, pnl=result.pnl, closed_at=result.closed_at,
        note=(
            f"kapandı ({_EXIT_TR.get(result.exit_reason, result.exit_reason)}) {num(result.exit_price)}, "
            f"net K/Z {result.pnl:+.4f}" + (f", R {r:+.2f}" if r is not None else "") + " (borsa işlemlerinden)"
        ),
    )


def record_equity(broker: Broker, journal: Journal, goal=None) -> None:
    """Snapshot the account's equity (the daily/weekly loss limits start from the first one of a period)."""
    try:
        real = broker.get_balance().equity
        journal.equity_baselines(broker.name, real)
        equity, key = sizing_equity(broker, journal, goal, real)
        if key != broker.name:
            journal.equity_baselines(key, equity)
    except Exception as exc:  # bookkeeping only
        print(f"Uyarı: {broker.name} bakiyesi okunamadı ({exc}).")


def goal_exhausted_alert(cfg: Config, broker: Broker, journal: Journal, channels: list) -> None:
    """When the goal's allocated capital is used up (start capital + the account's net realized P&L since
    the start is zero or less), every new trade is refused. Say so plainly, once per goal start."""
    goal = cfg.goal
    if goal is None or not goal.enabled or isinstance(broker, PaperBroker):
        return
    try:
        summary = account_realized(broker, journal, goal.since_moment())
    except Exception:  # bookkeeping only: the risk engine still refuses the trades
        return
    left = goal.start_capital + summary.net
    if left > 0:
        return
    print(f"Hedef sermayesi tükendi ({money(left)} USDT): ajan bu hesapta yeni işlem açmıyor.")
    if not journal.claim_notification(f"goal:{broker.name}:{goal.since or '-'}", "exhausted"):
        return
    since = goal.since or "başlangıç"
    _send(channels, notify.Alert(
        "Hedef sermayesi tükendi - yeni işlem açılmıyor",
        f"Hesap: {broker.name} ({broker.environment})\n"
        f"Başlangıç {money(goal.start_capital)} USDT + {since} tarihinden beri borsada gerçekleşen net kâr/zarar "
        f"{money(summary.net)} USDT = {money(left)} USDT.\n"
        "Bu tutar hesaptaki bütün kapanışları sayar: Binance'ta elle açıp kapattığınız işlemler de dahil.\n"
        "Ayrılan sermaye bittiği için risk motoru her yeni bileti reddediyor; açık pozisyonlar ve stopları yerinde.\n"
        "Yeni bir dönem başlatmak isterseniz config.yaml → goal.since tarihini bugüne alın ve izlemeyi yeniden "
        "başlatın (o tarihten önceki kapanışlar sayılmaz).",
    ))


def backfill_results(broker: Broker, journal: Journal) -> list[str]:
    """Record R and P&L for closed tickets whose result was not known when they closed."""
    filled: list[str] = []
    for ticket in journal.tickets_without_result(broker.name):
        result = venue_result(broker, journal, ticket)
        if result is not None and result.status == "closed":
            apply_result(journal, ticket, result)
            filled.append(ticket.id)
    return filled


def refresh(broker: Broker, journal: Journal) -> None:
    if isinstance(broker, PaperBroker):
        try:
            broker.sync()
        except BrokerError:
            raise
        except Exception as exc:  # paper only: a data outage must not block the simulator
            print(f"Uyarı: paper fiyat senkronizasyonu yapılamadı ({exc}); son bilinen durum kullanılıyor.")
        for warning in broker.sync_warnings:
            print(f"Uyarı: {warning}")
        journal_paper_state(broker, journal)
    else:
        reconcile_live_tickets(broker, journal)


def sizing_equity(broker: Broker, journal: Journal, goal, real_equity: float) -> tuple[float, str]:
    """(equity used for sizing and limits, snapshot key). A goal turns a remote account into a
    virtual one: start capital plus the account's net realized P&L since its start, capped by
    the real balance."""
    if goal is None or not goal.enabled or isinstance(broker, PaperBroker):
        return real_equity, broker.name
    virtual = goal.start_capital + account_realized(broker, journal, goal.since_moment()).net
    return min(real_equity, virtual), f"{broker.name}#sanal"


def account_state(
    broker: Broker, journal: Journal, exclude: str | None = None, goal=None, *, quick: bool = False
) -> AccountState:
    """Equity, loss baselines and open risk. ``quick`` skips the per-ticket venue reconciliation
    (open risk can then only be over-counted, never under-counted)."""
    if not (quick and not isinstance(broker, PaperBroker)):
        refresh(broker, journal)
    equity, key = sizing_equity(broker, journal, goal, broker.get_balance().equity)
    day_start, week_start = journal.equity_baselines(key, equity)
    open_risks = tuple(
        OpenRisk(t.symbol, t.side, ticket_risk_amount(t))
        for t in journal.open_tickets(broker.name)
        if t.stop is not None and t.id != exclude
    )
    return AccountState(equity=equity, day_start_equity=day_start, week_start_equity=week_start, open_risks=open_risks)


def resize_for_account(ticket: OrderTicket, equity: float, broker: Broker, limits=None) -> OrderTicket:
    """Re-size to the executing account's equity at the ticket's intended risk %.

    With ``limits.margin_per_trade_pct`` a futures ticket's leverage is raised (up to
    ``max_leverage``) so its margin stays within that share of equity.
    """
    if ticket.stop is None:
        return ticket
    try:
        qty = position_size(equity, ticket.risk_pct, ticket.entry, ticket.stop, ticket.fee_rate)
    except ValueError:
        return ticket
    sized = replace(ticket, qty=broker.normalize_qty(ticket.symbol, floor_to_step(qty, lot_step(ticket.symbol))))
    if limits is not None and sized.market == "futures":
        sized = replace(sized, leverage=auto_leverage(sized.qty, sized.entry, equity, sized.leverage, limits))
    if is_analog(sized):
        capped = fit_margin(sized.qty, sized.entry, sized.leverage, equity, sized.symbol)
        if capped != sized.qty:
            sized = replace(sized, qty=broker.normalize_qty(sized.symbol, capped))
    return sized


def is_analog(ticket: OrderTicket) -> bool:
    return ticket.setup_id.startswith("analog:")


def fit_margin(qty: float, entry: float, leverage: float, equity: float, symbol: str) -> float:
    """Analog stops are tight by design: when the full-risk size needs more margin than the account has,
    the largest size the margin carries (the risk then stays below ``risk_pct``, never above it)."""
    if qty <= 0 or entry <= 0 or leverage <= 0 or qty * entry / leverage <= equity:
        return qty
    return floor_to_step(equity * leverage / entry, lot_step(symbol))


def current_price(broker: Broker, cfg: Config, symbol: str) -> float | None:
    """Latest price from the broker (paper falls back to market data); ``None`` if unavailable."""
    try:
        return float(broker.get_price(symbol))
    except Exception:  # any data failure means the guard cannot pass
        if not isinstance(broker, PaperBroker):
            return None
    try:
        return float(MarketData(cfg.crypto.exchange).get_price(symbol))
    except Exception:
        return None


def stale_split(
    ticket: OrderTicket, price: float | None, cfg: Config, now: datetime, *, tp1: float | None = None
) -> tuple[list[str], list[str]]:
    """(hard, soft): hard = the order itself would be broken (price already through the stop, or past
    ``tp1``, the staged take-profit's first exit the broker would place); soft = the ticket may be
    stale (target reached, moved past entry, old, price unknown)."""
    hard: list[str] = []
    reasons: list[str] = []
    limits = cfg.execution
    if price is None:
        reasons.append("Güncel fiyat alınamadı; bayat bilet kontrolü yapılamadığından emir gönderilmez.")
    else:
        sign = ticket.side.sign
        target = ticket.take_profit
        if ticket.stop is not None and (price - ticket.stop) * sign <= 0:
            hard.append(f"Fiyat ({num(price)}) stop seviyesini ({num(ticket.stop)}) zaten geçmiş; kurulum bozuldu.")
        elif target is not None and (price - target) * sign >= 0:
            reasons.append(f"Fiyat ({num(price)}) hedef 1'e ({num(target)}) zaten ulaşmış; fırsat kaçtı.")
        elif tp1 is not None and (price - tp1) * sign >= 0:
            # The reduce-only tp1 leg would trigger at once (Binance -2021), and an entry whose tp1 is reached
            # before it fills is cancelled anyway: the trade cannot be sent as planned.
            hard.append(
                f"Fiyat ({num(price)}) ilk kâr hedefini (tp1 {num(tp1)}) zaten geçmiş; kademeli kâr emri hemen "
                "tetiklenir, bilet gönderilmez. Fiyat geri gelirse yeniden tarayın."
            )
        else:
            # A limit entry may rest while price is on the target side (waiting for the pullback).
            # Only a move through the entry towards the stop makes the ticket stale.
            adverse = (ticket.entry - price) * sign / ticket.entry * 100.0
            if adverse > limits.ticket_max_deviation_pct:
                reasons.append(
                    f"Fiyat ({num(price)}) girişi stop yönünde %{adverse:.2f} geçmiş "
                    f"(sapma sınırı %{limits.ticket_max_deviation_pct:.2f}); bilet bayat, yeniden tarayın."
                )
    created = ticket.created_at
    max_age = timedelta(minutes=limits.ticket_max_age_minutes)
    if created is None or now - created > max_age:
        age = "bilinmiyor" if created is None else f"{(now - created).total_seconds() / 60:.0f} dk"
        reasons.append(
            f"Bilet çok eski (yaş {age}, sınır {limits.ticket_max_age_minutes} dk); yeniden tarayın."
        )
    return hard, reasons


def stale_reasons(
    ticket: OrderTicket, price: float | None, cfg: Config, now: datetime, *, tp1: float | None = None
) -> list[str]:
    """Why a ticket is too old or the market has moved away from it (hard and soft together)."""
    hard, soft = stale_split(ticket, price, cfg, now, tp1=tp1)
    return hard + soft


def placed_tp1(broker: Broker, ticket: OrderTicket) -> float | None:
    """The ``tp1`` price ``broker`` would place for ``ticket``; ``None`` for a single take-profit, a
    broker without staged exits, or when the venue cannot be asked."""
    planner = getattr(broker, "partial_plan", None)
    if planner is None:
        return None
    try:
        plan = planner(ticket)
    except Exception:  # no plan known: the venue checks the legs itself
        return None
    return plan.tp1_price if plan is not None else None


# Rules that make an order impossible or nonsensical: they block even the user's own trade.
# Every other risk rule is the user's to weigh; on a user-approved trade it is shown as a warning.
HARD_RULES = frozenset({
    "invalid_price", "missing_stop", "stop_wrong_side", "missing_target", "invalid_qty", "invalid_fee",
    "invalid_leverage", "leverage_not_supported", "short_not_supported", "no_equity",
})


def prepare_ticket(
    ticket: OrderTicket, broker: Broker, journal: Journal, cfg: Config, *, quick: bool = False
) -> tuple[OrderTicket, AccountState, list[str]]:
    """Venue-rounded, re-sized ticket plus every reason it must not be sent."""
    state = account_state(broker, journal, goal=cfg.goal, quick=quick)
    try:
        prepared = replace(ticket, market=broker.market_type(ticket.symbol, ticket.market))
        if prepared.stop is not None and prepared.targets:
            entry, stop, targets = broker.normalize_prices(
                prepared.symbol, prepared.side, prepared.entry, prepared.stop, prepared.targets
            )
            prepared = replace(prepared, entry=entry, stop=stop, targets=targets)
    except BrokerError as exc:  # e.g. the pair is not listed on this (demo) account: a reason, not a crash
        return ticket, state, [str(exc)]
    prepared = resize_for_account(prepared, state.equity, broker, cfg.risk)
    reasons = [v.message for v in check_ticket(prepared, state, cfg.risk)]
    if not reasons:
        reasons.extend(broker.venue_problems(prepared))
    reasons.extend(stale_reasons(
        prepared, current_price(broker, cfg, prepared.symbol), cfg, datetime.now(UTC), tp1=placed_tp1(broker, prepared)
    ))
    return prepared, state, reasons


def prepare_user_ticket(
    ticket: OrderTicket, broker: Broker, journal: Journal, cfg: Config, *, quick: bool = True
) -> tuple[OrderTicket, AccountState, list[str], list[str]]:
    """Like ``prepare_ticket`` for a trade the user approves: (prepared, state, blocking, warnings).
    Only the hard rules and the venue's own requirements block; every other risk rule is a warning."""
    state = account_state(broker, journal, goal=cfg.goal, quick=quick)
    try:
        prepared = replace(ticket, market=broker.market_type(ticket.symbol, ticket.market))
        if prepared.stop is not None and prepared.targets:
            entry, stop, targets = broker.normalize_prices(
                prepared.symbol, prepared.side, prepared.entry, prepared.stop, prepared.targets
            )
            prepared = replace(prepared, entry=entry, stop=stop, targets=targets)
    except BrokerError as exc:
        return ticket, state, [str(exc)], []
    prepared = resize_for_account(prepared, state.equity, broker, cfg.risk)
    violations = check_ticket(prepared, state, cfg.risk)
    blocking = [v.message for v in violations if v.code in HARD_RULES]
    warnings = [v.message for v in violations if v.code not in HARD_RULES]
    if not blocking:
        blocking.extend(broker.venue_problems(prepared))
    hard, soft = stale_split(
        prepared, current_price(broker, cfg, prepared.symbol), cfg, datetime.now(UTC), tp1=placed_tp1(broker, prepared)
    )
    return prepared, state, blocking + hard, warnings + soft


def recheck_after_confirmation(
    ticket: OrderTicket, broker: Broker, journal: Journal, cfg: Config, *, quick: bool = False, user: bool = False
) -> list[str]:
    """Risk engine and stale-ticket guard on exactly the confirmed ticket, with fresh account state.
    For a ``user`` trade only the hard rules and a price already through the stop (or past tp1) block."""
    state = account_state(broker, journal, exclude=ticket.id, goal=cfg.goal, quick=quick)
    violations = check_ticket(ticket, state, cfg.risk)
    hard, soft = stale_split(
        ticket, current_price(broker, cfg, ticket.symbol), cfg, datetime.now(UTC), tp1=placed_tp1(broker, ticket)
    )
    if user:
        return [v.message for v in violations if v.code in HARD_RULES] + hard
    return [v.message for v in violations] + hard + soft


# --- rendering -----------------------------------------------------------------------------------------------


def render_ticket(ticket: OrderTicket, state: AccountState, cfg: Config, broker: Broker, live: bool) -> str:
    metrics = ticket_metrics(ticket, state.equity, cfg.risk.mmr)
    currency = quote_currency(ticket.symbol)
    targets = "  ".join(
        f"{i}) {num(t)}{'  <- take-profit emri' if i == 1 else ' (bilgi)'}" for i, t in enumerate(ticket.targets, 1)
    )
    if metrics.liquidation is None:
        liquidation = "yok (spot/hisse, kaldıraçsız)"
    else:
        liquidation = f"{num(metrics.liquidation)} (izole, mmr %{cfg.risk.mmr * 100:.2f} ile tahmini)"
    side_text = "LONG (alış)" if ticket.side.value == "long" else "SHORT (açığa satış)"
    mode_text = "CANLI - emir broker hesabına gider" if live else "PAPER (simülasyon, gerçek emir yok)"
    rows = [
        ("Bilet", f"{ticket.id}  (kurulum {ticket.setup_id})"),
        ("Sembol", f"{ticket.symbol}  [{ticket.market}]"),
        ("Yön", side_text),
        ("Miktar", num(ticket.qty)),
        ("Pozisyon değeri", f"{money(metrics.notional)} {currency}"),
        ("Giriş (limit)", num(ticket.entry)),
        ("Stop", num(ticket.stop)),
        ("Hedefler", targets),
        (
            "Risk",
            f"{money(metrics.risk_amount)} {currency} = %{metrics.risk_pct or 0:.2f} "
            f"(özsermaye {money(state.equity)}, komisyon dahil)",
        ),
        ("R:R (hedef 1)", f"{metrics.rr:.2f} (komisyon dahil)" if metrics.rr is not None else "-"),
        ("Kaldıraç", f"{num(ticket.leverage)}x  (marjin {money(metrics.margin)} {currency})"),
        ("Likidasyon", liquidation),
        ("Broker", f"{broker.name} ({broker.environment})"),
        ("Mod", mode_text),
    ]
    line = "=" * 72
    body = "\n".join(f" {label:<16}: {value}" for label, value in rows)
    return f"{line}\n EMİR ONAYI\n{line}\n{body}\n{'-' * 72}\n {DISCLAIMER}\n{line}"


def print_orders(orders: list[OrderResult]) -> None:
    for order in orders:
        note = f"  ({order.note})" if order.note else ""
        print(
            f"  {order.role:<12} {order.side:<5} {num(order.qty):>14} @ {num(order.price):<12} "
            f"{order.status:<9} id {order.id}{note}"
        )


def print_setup(setup: Setup) -> None:
    targets = " / ".join(num(t) for t in setup.targets) or "-"
    print(
        f"  [{setup.id}] {setup.side.value.upper():<5} giriş {num(setup.entry)}  stop {num(setup.stop)}  "
        f"hedef {targets}  killzone {setup.killzone or '-'}"
    )
    if setup.ticket is not None:
        print(
            f"      -> BİLET {setup.ticket.id}  miktar {num(setup.ticket.qty)}  risk %{setup.ticket.risk_pct:.2f}  "
            f"(onaya sunmak için: execute {setup.ticket.id})"
        )
    else:
        print("      -> REDDEDİLDİ (bilet yok):")
        for reason in setup.reasons:
            print(f"         - {reason}")


def closed_candles(df: pd.DataFrame, timeframe: str, now: datetime) -> pd.DataFrame:
    """Drop the newest candle only while it is still forming (unknown timeframe: drop it)."""
    if df.empty:
        return df
    duration = _TIMEFRAMES.get(timeframe)
    if duration is None or df.index[-1].to_pydatetime() + duration > now:
        return df.iloc[:-1]
    return df


# --- analog search: confirmation of ICT tickets and the analog strategy ------------------------------------------


def open_history(cfg: Config) -> HistoryStore | None:
    """The local history file, or ``None`` when the analog search is off or nothing was downloaded yet."""
    if not cfg.analog.enabled or not cfg.history_path.exists():
        return None
    try:
        return HistoryStore(cfg.history_path)
    except Exception as exc:  # the analog search is optional; scanning goes on without it
        print(f"Uyarı: geçmiş veri dosyası açılamadı ({exc}); benzer mum taraması atlandı.")
        return None


def history_frame(
    store: HistoryStore, cfg: Config, symbol: str, timeframe: str, recent: pd.DataFrame | None = None
) -> pd.DataFrame:
    """Stored closed candles plus the newer closed candles of ``recent`` (e.g. the ones just scanned)."""
    frame = store.load(cfg.crypto.exchange, symbol, timeframe, cfg.analog.history_bars)
    if recent is not None and not recent.empty and not frame.empty:
        newer = recent.loc[recent.index > frame.index[-1], list(frame.columns)]
        if not newer.empty:
            frame = pd.concat([frame, newer.astype(float)])
    return frame


def confirm_with_history(setup: Setup, recent: pd.DataFrame, timeframe: str, cfg: Config, store) -> None:
    """Attach the look-alike summary to an ICT setup's ticket; with ``analog.filter_ict`` a ticket whose
    look-alikes are clearly against it is turned into a rejection. No history: never filtered."""
    ticket = setup.ticket
    if ticket is None or not cfg.analog.enabled:
        return
    summary = analog.no_data_summary(timeframe)
    try:
        stored = store is not None and store.count(cfg.crypto.exchange, ticket.symbol, timeframe) > 0
        if stored and ticket.stop is not None and ticket.take_profit is not None:
            summary = analog.ict_summary(
                history_frame(store, cfg, ticket.symbol, timeframe, recent), ticket.side, ticket.entry, ticket.stop,
                ticket.take_profit, ks=cfg.analog.ks, params=cfg.analog.params(), timeframe=timeframe,
            )
    except Exception as exc:  # the confirmation is optional: a failure never blocks the ICT ticket
        print(f"Uyarı: {ticket.symbol} {timeframe} benzer mum taraması yapılamadı ({exc}); bilet filtrelenmedi.")
        summary = {"status": "error", "kind": "ict", "timeframe": timeframe, "verdict": "info",
                   "reason": "benzer mum taraması yapılamadı"}
    ticket.analog = summary
    if cfg.analog.filter_ict and summary.get("verdict") == "reject":
        setup.reasons = [str(summary.get("reason") or analog.reject_reason(summary))]
        setup.ticket = None


def load_analog_state(cfg: Config) -> dict[str, int]:
    """Last evaluated candle (open time, ms) per ``exchange|symbol|timeframe``."""
    try:
        data = json.loads(cfg.analog_state_path.read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in data.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def save_analog_state(cfg: Config, state: dict[str, int]) -> None:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    temporary = cfg.analog_state_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    temporary.replace(cfg.analog_state_path)


def _history_client(cfg: Config):
    """The public ccxt client for incremental history updates (``None`` when the data source has none)."""
    getter = getattr(MarketData(cfg.crypto.exchange), "ccxt_client", None)
    if getter is None:
        return None
    try:
        return getter()
    except Exception as exc:  # updates are best effort; stored candles are still usable if fresh
        print(f"Uyarı: geçmiş veri istemcisi açılamadı ({exc}).")
        return None


def analog_reason(signal: analog.AnalogSignal) -> str:
    """Plain Turkish one-liner stored as the ticket's reason."""
    stats = signal.stats
    long = signal.side.value == "long"
    return (
        f"Benzer mum: {signal.timeframe} grafikte son {signal.k} mumun şekli geçmişte {stats.count} kez bulundu; "
        f"benzerlerin {analog.percent_of(stats.share * 100)} sonraki {signal.horizon} mumda "
        f"{'yükseldi' if long else 'düştü'}, {analog.percent_of(stats.hit_rate * 100)} stoptan önce hedefe ulaştı "
        f"(beklenti {stats.expectancy_r:+.2f}R). Geçmiş benzerlik bir olasılıktır, garanti değildir."
    )


def _analog_ticket(signal: analog.AnalogSignal, cfg: Config, state: AccountState, now: datetime) -> OrderTicket:
    key = f"{signal.symbol}|{signal.timeframe}|{signal.k}|{signal.side.value}|{signal.close_time}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    market = market_type(signal.symbol, cfg.crypto.exchange)
    try:
        qty = floor_to_step(
            position_size(state.equity, cfg.risk.risk_pct, signal.entry, signal.stop, cfg.fee_rate), lot_step(signal.symbol)
        )
    except ValueError:
        qty = 0.0
    leverage = auto_leverage(qty, signal.entry, state.equity, cfg.scanner.leverage, cfg.risk) if market == "futures" else 1.0
    qty = fit_margin(qty, signal.entry, leverage, state.equity, signal.symbol)
    return OrderTicket(
        id=f"t-a{digest}", setup_id=f"analog:{signal.timeframe}:k{signal.k}:{digest}", symbol=signal.symbol,
        side=signal.side, entry=signal.entry, stop=signal.stop, targets=[signal.target], qty=qty, leverage=leverage,
        risk_pct=cfg.risk.risk_pct, fee_rate=cfg.fee_rate, market=market, timeframe=signal.timeframe,
        reason=analog_reason(signal), created_at=now, trail_pct=signal.trail_pct,
        trail_activation=signal.trail_activation, analog=signal.summary(),
    )


def analog_strategy(symbols: list[str], cfg: Config, journal: Journal, busy: set[str]) -> list[OrderTicket]:
    """One run of the analog strategy: evaluate each (symbol, timeframe) with stored history once per newly
    closed candle and journal a ``new`` ticket for the best signals that pass the risk engine. At most one
    ticket per symbol (``busy`` and the journal's working tickets are skipped) and none while
    ``analog.max_open_positions`` tickets are open."""
    settings = cfg.analog
    store = open_history(cfg)
    if store is None:
        return []
    exchange = cfg.crypto.exchange
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    try:
        candidates = [s for s in symbols if store.has_any(exchange, s)][: settings.max_symbols]
        if not candidates:
            return []
        client = _history_client(cfg)
        seen = load_analog_state(cfg)
        frames: dict[str, dict[str, pd.DataFrame]] = {}
        evaluated: dict[str, int] = {}
        for symbol in candidates:
            for timeframe in settings.timeframes:
                if store.count(exchange, symbol, timeframe) == 0:
                    continue
                if client is not None:
                    try:
                        fetch_history(client, store, symbol, timeframe, settings.history_bars, exchange=exchange,
                                      backfill=False)
                    except Exception as exc:  # stored candles may still be fresh enough
                        print(f"Uyarı: {symbol} {timeframe} geçmişi güncellenemedi ({exc}).")
                frame = store.load(exchange, symbol, timeframe, settings.history_bars)
                step = TIMEFRAME_MS[timeframe]
                last = int(frame.index[-1].timestamp() * 1000)
                if last < (now_ms // step) * step - 2 * step:
                    print(f"  [benzer] {symbol} {timeframe}: geçmiş güncel değil (son mum "
                          f"{frame.index[-1]:%d.%m %H:%M} UTC); değerlendirilmedi.")
                    continue
                key = f"{exchange}|{symbol}|{timeframe}"
                if seen.get(key) == last:
                    continue
                frames.setdefault(symbol, {})[timeframe] = frame
                evaluated[key] = last
        if not frames:
            return []
        signals = analog.multi_scan(
            frames, ks=settings.ks, timeframes=settings.timeframes, params=settings.params(), trail=settings.trail
        )
        seen.update(evaluated)
        save_analog_state(cfg, seen)
    finally:
        store.close()
    if not signals:
        print(f"  [benzer] {len(frames)} sembolde yeni kapanan mum değerlendirildi; sinyal yok.")
        return []
    working = journal.active_tickets(now - timedelta(minutes=cfg.execution.ticket_max_age_minutes))
    taken = set(busy) | {row["symbol"] for row in working}
    open_count = sum(1 for row in working if row["status"] != "new")
    state = account_state(paper_broker(cfg), journal)
    created: list[OrderTicket] = []
    for signal in signals:
        if open_count + len(created) >= settings.max_open_positions:
            print(f"  [benzer] açık bilet sınırı ({settings.max_open_positions}) dolu; yeni benzer bileti yok.")
            break
        if signal.symbol in taken:
            print(f"  [benzer] {signal.symbol}: bu sembolde çalışan bir bilet var; yeni bilet yok.")
            continue
        ticket = _analog_ticket(signal, cfg, state, now)
        violations = check_ticket(ticket, state, cfg.risk)
        if violations:
            print(f"  [benzer] {signal.symbol} {signal.timeframe}: bilet yok - " + " | ".join(v.message for v in violations))
            continue
        journal.save_ticket(ticket)
        print(f"  [benzer] {signal.symbol} {signal.timeframe} {signal.side.value.upper()} -> BİLET {ticket.id} "
              f"(son {signal.k} mum, {signal.stats.count} benzer, beklenti {signal.expectancy:+.2f}R)")
        created.append(ticket)
        taken.add(signal.symbol)
    return created


# --- commands --------------------------------------------------------------------------------------------------


def run_scan(
    symbols: list[str], tf: str, htf: str, limit: int, cfg: Config, journal: Journal, *, quiet: bool = False
) -> list[Setup]:
    """Scan, journal and print every setup; returns the ones evaluated now (not already acted on).

    ``quiet`` hides the per-symbol "no setup" lines (useful when scanning hundreds of pairs).
    """
    frames = parse_timeframes(tf)
    data = MarketData(cfg.crypto.exchange)
    broker = paper_broker(cfg)
    state = account_state(broker, journal)
    evaluated: list[Setup] = []
    store = open_history(cfg)
    try:
        for symbol in symbols:
            try:
                htf_df = data.get_ohlcv(symbol, htf, limit)
            except Exception as exc:  # one symbol's data outage must not stop the scan
                print(f"{symbol}: veri alınamadı ({exc})")
                continue
            for frame in frames:
                try:
                    ltf = data.get_ohlcv(symbol, frame, limit)
                except Exception as exc:
                    print(f"{symbol} {frame}: veri alınamadı ({exc})")
                    continue
                now = datetime.now(UTC)
                closed = closed_candles(ltf, frame, now)
                try:
                    setups = scan_symbol(
                        symbol,
                        closed,
                        htf_df,
                        timeframe=frame,
                        account=state,
                        limits=cfg.risk,
                        params=cfg.scanner,
                        fee_rate=cfg.fee_rate,
                        market=market_type(symbol, cfg.crypto.exchange),
                        now=now,
                    )
                except ValueError as exc:
                    print(f"{symbol} {frame}: veri reddedildi ({exc})")
                    continue
                if not setups:
                    if not quiet:
                        print(f"{symbol} {frame}: kurulum yok.")
                    continue
                print(f"{symbol} {frame}: {len(setups)} kurulum")
                for setup in setups:
                    confirm_with_history(setup, closed, frame, cfg, store)
                    existing = journal.get_ticket("t-" + setup.id.removeprefix("s-"))
                    journal.save_setup(setup)
                    if existing is not None and existing.status != "new":
                        print(f"  [{setup.id}] bilet {existing.id} zaten '{existing.status}' durumunda; yeniden değerlendirilmedi.")
                        continue
                    print_setup(setup)
                    evaluated.append(setup)
    finally:
        if store is not None:
            store.close()
    if quiet:
        print(f"{len(symbols)} sembol tarandı, {len(evaluated)} yeni değerlendirme.")
    return evaluated


def resolve_symbols(args: argparse.Namespace, cfg: Config) -> list[str]:
    """``--symbols`` as given, or the ``--universe`` ranking filtered by the allowlist."""
    if not getattr(args, "universe", False):
        return parse_symbols(args.symbols)
    settings = cfg.universe
    top = args.top if getattr(args, "top", None) is not None else settings.top
    ranked = universe.top_symbols(
        MarketData(cfg.crypto.exchange).ccxt_client(),
        derivatives=cfg.crypto.exchange in DERIVATIVE_EXCHANGES,
        quote=settings.quote,
        top=top,
        min_quote_volume=settings.min_quote_volume,
        exclude=settings.exclude,
        coins_only=settings.coins_only,
    )
    allowed = [s for s in ranked if symbol_allowed(s, cfg.risk.allowlist)]
    print(
        f"Universe ({cfg.crypto.exchange}, {settings.quote}): {len(ranked)} parite, "
        f"izin listesine uyan {len(allowed)} taranacak."
    )
    return allowed


def parse_timeframes(text: str) -> list[str]:
    """``"5m,15m"`` -> ``["5m", "15m"]``; unknown timeframes raise ``ValueError``."""
    frames = [t.strip() for t in str(text).split(",") if t.strip()]
    unknown = [t for t in frames if t not in _TIMEFRAMES]
    if not frames or unknown:
        raise ValueError(f"geçersiz zaman dilimi: {', '.join(unknown) or text!r} (geçerli: {', '.join(_TIMEFRAMES)})")
    return frames


def default_interval(frames: list[str]) -> int:
    """Wake-up interval in minutes: the shortest timeframe."""
    return int(min(_TIMEFRAMES[t] for t in frames).total_seconds() // 60)


def tradable(symbols: list[str], broker) -> list[str]:
    """Symbols the account can trade (brokers without a market list keep them all)."""
    check = getattr(broker, "has_market", None)
    return [s for s in symbols if check is None or check(s)]


def parse_symbols(text: str) -> list[str]:
    return [s.strip() for s in text.split(",") if s.strip()]


def cmd_scan(args: argparse.Namespace, cfg: Config) -> int:
    if not 1 <= args.limit <= MAX_CANDLES:
        print(f"Hata: --limit 1 ile {MAX_CANDLES} arasında olmalı (borsa tek istekte en fazla {MAX_CANDLES} mum verir).")
        return EXIT_REJECTED
    if not cfg.risk.allowlist:
        print("Uyarı: risk.allowlist boş; hiçbir kurulum bilete dönüşmez (config.example.yaml'a bakın).")
    if cfg.mode == "live":
        print("Not: tarama paper hesabına göre boyutlandırır; execute --live miktarı canlı hesaba göre yeniden hesaplar.")
    journal = Journal(cfg.journal_path)
    try:
        run_scan(resolve_symbols(args, cfg), args.tf, args.htf, args.limit, cfg, journal, quiet=args.universe)
        print(DISCLAIMER)
        return EXIT_OK
    finally:
        journal.close()


def cmd_plan(args: argparse.Namespace, cfg: Config) -> int:
    journal = Journal(cfg.journal_path)
    try:
        setup = journal.get_setup(args.setup_id.strip().lower())
        if setup is None:
            print(f"Kurulum bulunamadı: {args.setup_id}")
            return EXIT_ABORTED
        print(f"Kurulum {setup.id}  ({setup.symbol} {setup.timeframe}, {setup.side.value.upper()})")
        print(f"  {setup.narrative}")
        print(f"  Tespit             : {setup.detected_at:%Y-%m-%d %H:%M} UTC")
        print(f"  Süpürülen seviye   : {num(setup.sweep_level)} ({setup.sweep_kind}), uç {num(setup.sweep_extreme)}")
        print(f"  MSS                : {num(setup.mss_level)} kırıldı, {setup.mss_at:%Y-%m-%d %H:%M} UTC")
        print(f"  FVG                : {num(setup.fvg_bottom)} - {num(setup.fvg_top)}")
        print(f"  Dealing range      : {num(setup.range_low)} - {num(setup.range_high)}")
        kinds = ", ".join(f"{num(t)} ({k})" for t, k in zip(setup.targets, setup.target_kinds)) or "-"
        print(f"  Giriş / stop       : {num(setup.entry)} / {num(setup.stop)}")
        print(f"  Hedefler           : {kinds}")
        if setup.ticket is not None:
            ticket = journal.get_ticket(setup.ticket.id) or setup.ticket
            metrics = ticket_metrics(ticket, None, cfg.risk.mmr)
            rr_text = f"{metrics.rr:.2f}" if metrics.rr is not None else "-"
            print(
                f"  Bilet              : {ticket.id} [{ticket.status}] miktar {num(ticket.qty)}, "
                f"risk {money(metrics.risk_amount)} {quote_currency(ticket.symbol)} (hedef %{ticket.risk_pct:.2f}), "
                f"R:R {rr_text} (komisyon dahil)"
            )
        else:
            print("  Bilet              : yok - risk motoru reddetti:")
            for reason in setup.reasons:
                print(f"    - {reason}")
        print(DISCLAIMER)
        return EXIT_OK
    finally:
        journal.close()


@dataclass(slots=True)
class SendOutcome:
    """Result of handing a ticket to a broker. ``lines`` are the user-facing messages."""

    status: str  # sent | busy | rejected | failed | unknown | refused
    exit_code: int
    lines: list[str]
    orders: list[OrderResult] = field(default_factory=list)
    ticket: OrderTicket | None = None
    equity: float | None = None


def send_confirmed(
    prepared: OrderTicket, broker: Broker, journal: Journal, cfg: Config, mode: str, *, quick: bool = False,
    user: bool = False,
) -> SendOutcome:
    """Claim, re-check and send an already approved ticket. Never asks for anything."""
    if not journal.claim_for_submission(prepared.id, broker=broker.name, mode=mode):
        return SendOutcome(
            "busy", EXIT_ABORTED, ["Bilet başka bir işlem tarafından gönderiliyor ya da gönderildi. Emir GÖNDERİLMEDİ."]
        )
    reasons = recheck_after_confirmation(prepared, broker, journal, cfg, quick=quick, user=user)
    if reasons:
        journal.release_claim(prepared.id, "onay sonrası kontrol reddetti: " + " | ".join(reasons))
        return SendOutcome(
            "rejected",
            EXIT_REJECTED,
            ["Onaydan sonra koşullar değişti; emir GÖNDERİLMEDİ:", *(f"  - {r}" for r in reasons)],
            ticket=prepared,
        )
    try:
        orders = broker.place_bracket(prepared)
    except OrderStateUnknown as exc:
        journal.set_ticket_status(prepared.id, "unknown", note=f"durum belirsiz: {exc}")
        return SendOutcome(
            "unknown",
            EXIT_UNKNOWN,
            [
                f"DİKKAT: emir durumu doğrulanamadı: {exc}",
                "Bilet 'unknown' olarak işaretlendi ve açık risk sayılıyor. Broker'da pozisyon ve emirleri kontrol edin.",
            ],
            ticket=prepared,
        )
    except BrokerError as exc:
        journal.release_claim(prepared.id, f"broker reddi: {exc}")
        return SendOutcome("failed", EXIT_ABORTED, [f"Emir gönderilemedi: {exc}"], ticket=prepared)
    except BaseException:
        journal.set_ticket_status(prepared.id, "unknown", note="gönderim yarıda kesildi; durum belirsiz")
        print("DİKKAT: gönderim yarıda kesildi; bilet 'unknown'. Broker'da pozisyon ve emirleri kontrol edin.")
        raise
    try:
        journal.mark_submitted(prepared, broker=broker.name, mode=mode, orders=orders)
    except Exception as exc:  # the orders are live; the ticket must not fall back to 'new'
        return SendOutcome(
            "unknown",
            EXIT_UNKNOWN,
            [
                f"DİKKAT: emirler gönderildi ama journal'a yazılamadı ({exc}).",
                "Bilet 'submitting' durumunda kalıyor ve açık risk sayılıyor. Gönderilen emirler:",
            ],
            orders,
            ticket=prepared,
        )
    return SendOutcome("sent", EXIT_OK, [f"Emir gönderildi ({broker.name}, {broker.environment}):"], orders, ticket=prepared)


def cmd_execute(args: argparse.Namespace, cfg: Config) -> int:
    journal = Journal(cfg.journal_path)
    try:
        ticket = journal.get_ticket(args.ticket_id.strip().lower())
        if ticket is None:
            print(f"Bilet bulunamadı: {args.ticket_id}")
            return EXIT_ABORTED
        if ticket.status != "new":
            print(f"Bilet {ticket.id} durumu '{ticket.status}'; yalnızca 'new' biletler gönderilebilir.")
            return EXIT_ABORTED
        notice = gate_notice(cfg, args.live)
        if notice:
            print(notice)
        live = live_enabled(cfg, args.live)
        if live and not sys.stdin.isatty():
            print(TTY_REFUSAL)
            journal.add_ticket_note(ticket.id, "canlı onay TTY dışından istendi; reddedildi")
            return EXIT_ABORTED
        mode = "live" if live else "paper"
        broker = make_broker(cfg, ticket.symbol, args.live)
        prepared, state, reasons = prepare_ticket(ticket, broker, journal, cfg)
        if reasons:
            print("EMİR ONAYA SUNULMADI:")
            for reason in reasons:
                print(f"  - {reason}")
            journal.add_ticket_note(ticket.id, "execute reddi: " + " | ".join(reasons))
            return EXIT_REJECTED
        print(render_ticket(prepared, state, cfg, broker, live))
        if not confirm(EXECUTE_PROMPT, live=live):
            print("Onaylanmadı. Emir GÖNDERİLMEDİ.")
            journal.add_ticket_note(ticket.id, "kullanıcı onaylamadı; emir gönderilmedi")
            return EXIT_ABORTED
        outcome = send_confirmed(prepared, broker, journal, cfg, mode)
        for line in outcome.lines:
            print(line)
        if outcome.orders:
            print_orders(outcome.orders)
        return outcome.exit_code
    finally:
        journal.close()


def cmd_positions(args: argparse.Namespace, cfg: Config) -> int:
    notice = gate_notice(cfg, args.live)
    if notice:
        print(notice)
    brokers = account_brokers(cfg, args.live)
    if not brokers:
        print("Kullanılabilir canlı hesap yok (API anahtarlarını .env'de tanımlayın).")
        return EXIT_ABORTED
    journal = Journal(cfg.journal_path)
    failed = False
    try:
        for broker in brokers:
            try:
                refresh(broker, journal)
                balance = broker.get_balance()
                print(
                    f"[{broker.name} - {broker.environment}] özsermaye {money(balance.equity)} {balance.currency}, "
                    f"serbest {money(balance.free)}"
                )
                positions = broker.get_positions()
                if not positions:
                    print("  Açık pozisyon yok.")
                for p in positions:
                    print(
                        f"  {p.symbol:<16} {p.side.value.upper():<5} miktar {num(p.qty)}  giriş {num(p.entry_price)}  "
                        f"stop {num(p.stop)}  hedef {num(p.take_profit)}  K/Z {num(p.unrealized_pnl)}"
                    )
                orders = broker.get_open_orders()
                if orders:
                    print("  Açık emirler:")
                    print_orders(orders)
            except Exception as exc:  # report and continue with the next account
                failed = True
                print(f"[{broker.name}] okunamadı: {exc}")
        return EXIT_ABORTED if failed else EXIT_OK
    finally:
        journal.close()


def _kill_broker(broker: Broker, journal: Journal, live: bool) -> list[str]:
    """Close positions, verify flat, then cancel orders of flat symbols. Returns what is still open."""
    problems: list[str] = []
    closed = broker.close_all()
    journal.record_orders(None, broker=broker.name, mode="live" if live else "paper", orders=closed)
    remaining = broker.get_positions()
    attempts = 1 if isinstance(broker, PaperBroker) else KILL_VERIFY_ATTEMPTS
    for _ in range(attempts - 1):
        if not remaining:
            break
        time.sleep(1.0)
        remaining = broker.get_positions()
    still_open = {p.symbol for p in remaining}
    order_symbols = {o.symbol for o in broker.get_open_orders()}
    cancelled = sum(broker.cancel_orders(symbol) for symbol in sorted(order_symbols - still_open))
    if isinstance(broker, PaperBroker):
        journal_paper_state(broker, journal)
    else:
        for ticket in journal.open_tickets(broker.name):
            if ticket.symbol not in still_open:
                journal.set_ticket_status(ticket.id, "closed", note="kill: pozisyon kapandı (doğrulandı), emirler iptal")
    done = [o for o in closed if o.status != "failed"]
    print(f"[{broker.name}] kapatılan pozisyon: {len(done)}, iptal edilen emir: {cancelled}")
    for failed in (o for o in closed if o.status == "failed"):
        print(f"  DİKKAT: {failed.symbol} {failed.note}")
    for position in remaining:
        problems.append(
            f"{broker.name}: {position.symbol} {position.side.value.upper()} miktar {num(position.qty)} hâlâ açık; "
            "bu sembolün koruyucu emirleri iptal edilmedi. Broker'da elle kapatın."
        )
    leftover = [o for o in broker.get_open_orders() if o.symbol not in still_open]
    if leftover:
        problems.append(
            f"{broker.name}: {len(leftover)} emir hâlâ açık görünüyor ({', '.join(sorted({o.symbol for o in leftover}))})."
        )
    return problems


def cmd_kill(args: argparse.Namespace, cfg: Config) -> int:
    notice = gate_notice(cfg, args.live)
    if notice:
        print(notice)
    live = live_enabled(cfg, args.live)
    brokers = account_brokers(cfg, args.live)
    if not brokers:
        print("Kullanılabilir canlı hesap yok (API anahtarlarını .env'de tanımlayın).")
        return EXIT_ABORTED
    journal = Journal(cfg.journal_path)
    try:
        for broker in brokers:
            try:
                refresh(broker, journal)
                positions, orders = broker.get_positions(), broker.get_open_orders()
                print(f"[{broker.name} - {broker.environment}] açık pozisyon: {len(positions)}, açık emir: {len(orders)}")
                for p in positions:
                    print(f"  {p.symbol:<16} {p.side.value.upper():<5} miktar {num(p.qty)}")
            except Exception as exc:  # still offer the kill; the account may be partly reachable
                print(f"[{broker.name}] durum okunamadı: {exc}")
        print("KILL: tüm pozisyonlar piyasa emriyle kapatılacak, kapandığı doğrulanan sembollerin emirleri iptal edilecek.")
        if not confirm(KILL_PROMPT, live=live):
            print("Onaylanmadı. Hiçbir pozisyon kapatılmadı, hiçbir emir iptal edilmedi.")
            return EXIT_ABORTED
        problems: list[str] = []
        for broker in brokers:
            try:
                problems.extend(_kill_broker(broker, journal, live))
            except Exception as exc:  # report and continue with the next account
                problems.append(f"{broker.name}: {exc}")
        if problems:
            print("KILL TAMAMLANAMADI - hâlâ açık olanlar / hatalar:")
            for problem in problems:
                print(f"  - {problem}")
            return EXIT_ABORTED
        print("KILL tamamlandı: pozisyonlar kapalı, emirler iptal edildi.")
        return EXIT_OK
    finally:
        journal.close()


def cmd_stats(args: argparse.Namespace, cfg: Config) -> int:
    journal = Journal(cfg.journal_path)
    try:
        if cfg.paper_state_path.exists():
            journal_paper_state(PaperBroker(cfg.paper_state_path, initial_equity=cfg.paper.equity), journal)
        stats = journal.stats()
        profit_factor = "sonsuz (kayıp yok)" if stats.profit_factor == float("inf") else f"{stats.profit_factor:.2f}"
        rows = [
            ("İşlem sayısı", f"{stats.trades} (kazanç {stats.wins}, kayıp {stats.losses})"),
            ("Kazanma oranı", f"%{stats.win_rate * 100:.1f}"),
            ("Ortalama R", f"{stats.avg_r:.2f}"),
            ("Beklenti (R)", f"{stats.expectancy:.2f}"),
            ("Profit factor", profit_factor),
            ("Maks. drawdown", f"{stats.max_drawdown_r:.2f} R"),
            ("Toplam", f"{stats.total_r:.2f} R"),
        ]
        for label, value in rows:
            print(f"{label:<18}: {value}")
        if stats.trades < 30:
            print("Not: 30'dan az işlem var; bu istatistikler henüz anlamlı değil (30-50+, tercihen 100+ işlem).")
        return EXIT_OK
    finally:
        journal.close()


def cmd_risk_calc(args: argparse.Namespace, cfg: Config) -> int:
    if not math.isfinite(args.leverage) or args.leverage < 1:
        print(f"Hata: kaldıraç geçersiz: {args.leverage!r} (en az 1x olmalı).")
        return EXIT_REJECTED
    implied = "long" if args.stop < args.entry else "short"
    if args.side and args.side != implied:
        print(f"Hata: stop {num(args.stop)} giriş {num(args.entry)} ile '{args.side}' tarafına uymuyor ({implied} olmalı).")
        return EXIT_REJECTED
    try:
        qty = position_size(args.equity, args.risk, args.entry, args.stop, cfg.fee_rate)
        liquidation = liquidation_price(args.entry, args.leverage, implied, cfg.risk.mmr) if args.leverage > 1 else None
    except ValueError as exc:
        print(f"Hata: {exc}")
        return EXIT_REJECTED
    notional = qty * args.entry
    stop_distance = abs(args.entry - args.stop)
    print(f"Yön               : {implied.upper()}")
    print(f"Miktar            : {num(qty)}")
    print(f"Pozisyon değeri   : {money(notional)}")
    print(f"Risk tutarı       : {money(args.equity * args.risk / 100)} (komisyon %{cfg.fee_rate * 100:.3f} x2 dahil)")
    print(f"Stop mesafesi     : {num(stop_distance)} (%{stop_distance / args.entry * 100:.2f})")
    print(f"Gerekli marjin    : {money(notional / args.leverage)} ({num(args.leverage)}x)")
    if liquidation is not None:
        liq_distance = (args.entry - liquidation) * (1 if implied == "long" else -1)
        enough = liq_distance >= cfg.risk.liq_stop_multiple * stop_distance
        verdict = "yeterli" if enough else "ÇOK YAKIN - kaldıracı düşürün"
        print(f"Likidasyon        : {num(liquidation)} (tahmini)  mesafe {num(liq_distance)} -> {verdict}")
    if notional / args.leverage > args.equity:
        print("Uyarı: gereken teminat özsermayeyi aşıyor; risk motoru bu bileti reddeder.")
    if args.risk > cfg.risk.max_risk_pct:
        print(f"Uyarı: risk %{args.risk} ayardaki üst sınırı (%{cfg.risk.max_risk_pct}) aşıyor.")
    if args.leverage > cfg.risk.max_leverage:
        print(f"Uyarı: kaldıraç {num(args.leverage)}x ayardaki üst sınırı ({num(cfg.risk.max_leverage)}x) aşıyor.")
    return EXIT_OK


# --- watch (24/7 scanning, alerts, demo-only automation) -------------------------------------------------

WAKE_DELAY_SECONDS = 20
_sleep = time.sleep
# One sender at a time inside this process: the watch cycle's unattended sends and orphan cleanup, and the
# Telegram approval thread (``telegram_bot``). Across processes the journal's atomic claim does the same job
# (and ``clean_orphans`` skips the symbols the journal shows in flight).
SEND_LOCK = threading.Lock()


def next_wake(now: datetime, interval_minutes: int) -> datetime:
    """The next interval boundary (candle close) plus a short delay for the exchange to publish it."""
    step = interval_minutes * 60
    base = math.floor((now.timestamp() - WAKE_DELAY_SECONDS) / step) * step + step + WAKE_DELAY_SECONDS
    return datetime.fromtimestamp(base, UTC)


def auto_problems(cfg: Config, symbols: list[str], live_flag: bool) -> list[str]:
    """Why ``--demo-auto`` must not run for these symbols: any real-money target is a problem."""
    if not live_enabled(cfg, live_flag):
        return []  # local paper simulation: no money can move
    problems = []
    for symbol in symbols:
        kind = asset_class(symbol)
        if kind == "bist":
            problems.append(f"{symbol}: BIST için demo/canlı emir yolu yok; yalnızca paper (--live olmadan).")
        elif kind == "crypto" and not cfg.crypto.testnet:
            problems.append(f"{symbol}: crypto.testnet: false = GERÇEK PARA hesabı; otomatik mod yalnızca demo hesapta çalışır.")
        elif kind not in ("crypto", "bist") and not cfg.alpaca.paper:
            problems.append(f"{symbol}: alpaca.paper: false = GERÇEK PARA hesabı; otomatik mod yalnızca paper hesapta çalışır.")
    return problems


def god_active(cfg: Config, broker: Broker) -> bool:
    """God mode is on (read from the file now) for this broker's account."""
    state = god.load(cfg)
    return state.on and state.account in (None, broker.name)


def submit_unattended(
    ticket_id: str, broker: Broker, journal: Journal, cfg: Config, mode: str = "paper", *, god_mode: bool = False
) -> SendOutcome:
    """Send a ticket without asking. Without god mode: only on a demo/paper broker, with every risk and
    stale check. In god mode (switched on in the panel): on any account, with the hard rules only.

    In god mode the switch is read again right before sending: switched off meanwhile (``/godkapat``,
    the panel) the outcome is ``god-off``, nothing is sent and the ticket waits for approval."""
    if god_mode:
        ticket = journal.get_ticket(ticket_id)
        if ticket is None or ticket.status != "new":
            return SendOutcome("refused", EXIT_ABORTED, [f"Bilet {ticket_id} gönderilebilir durumda değil."])
        prepared, state, reasons, warnings = prepare_user_ticket(ticket, broker, journal, cfg, quick=True)
        if reasons:
            journal.add_ticket_note(ticket.id, "god mode gönderim reddi: " + " | ".join(reasons))
            return SendOutcome("rejected", EXIT_REJECTED, ["God mode gönderemedi:", *(f"  - {r}" for r in reasons)],
                               ticket=prepared, equity=state.equity)
        if not god_active(cfg, broker):
            return SendOutcome("god-off", EXIT_ABORTED, ["God mode kapatıldı; bilet onaysız GÖNDERİLMEDİ, onay bekleyecek."],
                               ticket=prepared, equity=state.equity)
        journal.add_ticket_note(ticket.id, f"god mode: onaysız gönderim ({broker.name}, {broker.environment})"
                                + (f"; göz ardı edilen uyarılar: {' | '.join(warnings)}" if warnings else ""))
        outcome = send_confirmed(prepared, broker, journal, cfg, mode, quick=True, user=True)
        outcome.equity = state.equity
        return outcome
    if not getattr(broker, "is_demo", False):
        return SendOutcome(
            "refused",
            EXIT_REJECTED,
            [f"Otomatik gönderim yalnızca demo/paper hesapta yapılır; {broker.name} ({broker.environment}) değil. Emir GÖNDERİLMEDİ."],
        )
    ticket = journal.get_ticket(ticket_id)
    if ticket is None or ticket.status != "new":
        return SendOutcome("refused", EXIT_ABORTED, [f"Bilet {ticket_id} gönderilebilir durumda değil."])
    prepared, state, reasons = prepare_ticket(ticket, broker, journal, cfg)
    if reasons:
        journal.add_ticket_note(ticket.id, "otomatik gönderim reddi: " + " | ".join(reasons))
        return SendOutcome(
            "rejected",
            EXIT_REJECTED,
            ["Otomatik gönderilmedi (risk/bayat bilet kontrolü):", *(f"  - {r}" for r in reasons)],
            ticket=prepared,
            equity=state.equity,
        )
    journal.add_ticket_note(ticket.id, f"watch --demo-auto: onaysız gönderim ({broker.name}, {broker.environment})")
    outcome = send_confirmed(prepared, broker, journal, cfg, mode)
    outcome.equity = state.equity
    return outcome


def _order_lines(orders: list[OrderResult]) -> list[str]:
    return [f"  {o.role} {o.side} {num(o.qty)} @ {num(o.price)} [{o.status}]" for o in orders]


def _target_touched(ticket: OrderTicket, since: datetime, data, tp1: float | None = None) -> bool:
    """Whether price reached target 1, or the nearer ``tp1`` of a staged take-profit, after ``since``
    (1m candles that opened after the order was sent, so price action from before the entry existed
    never counts); unknown data counts as no."""
    levels = [level for level in (ticket.take_profit, tp1) if level is not None]
    if not levels:
        return False
    target = min(levels) if ticket.side.value == "long" else max(levels)
    try:
        candles = data.get_ohlcv(ticket.symbol, "1m", 1000)
    except Exception:
        return False
    recent = candles[candles.index >= pd.Timestamp(since)]
    if recent.empty:
        return False
    if ticket.side.value == "long":
        return float(recent["high"].max()) >= target
    return float(recent["low"].min()) <= target


def expire_entries(broker: Broker, journal: Journal, cfg: Config, data, now: datetime) -> list[tuple[str, str]]:
    """Cancel sent-but-unfilled entries that are too old or whose target (or tp1) was reached first."""
    expired: list[tuple[str, str]] = []
    limit = timedelta(minutes=cfg.execution.entry_expiry_minutes)
    for ticket in journal.open_tickets(broker.name):
        if ticket.status != "submitted":
            continue
        row = journal.ticket_row(ticket.id) or {}
        submitted = datetime.fromisoformat(row["submitted_at"]) if row.get("submitted_at") else None
        if submitted is None:
            continue
        # A tp1 leg rests on the venue before the entry: touched first, it triggers with no position and
        # is used up, so the entry would later fill with only part of the quantity under a take-profit.
        tp1 = next((o["price"] for o in journal.orders_for(ticket.id) if o["role"] == "tp1" and o["price"]), None)
        if now - submitted >= limit:
            reason = f"giriş {cfg.execution.entry_expiry_minutes} dk içinde dolmadı; emir iptal edildi"
        elif _target_touched(ticket, submitted, data, tp1):
            level = "hedef 1'e" if tp1 is None else "ilk kâr hedefine (tp1)"  # tp1 always lies before target 1
            reason = f"fiyat girişe gelmeden {level} ulaştı; emir iptal edildi"
        else:
            continue
        outcome = broker.cancel_entry(ticket)
        if outcome == "canceled":
            journal.set_ticket_status(ticket.id, "canceled", note=reason)
            expired.append((ticket.id, reason))
        elif outcome == "filled":
            journal.set_ticket_status(ticket.id, "open", note="giriş dolmuş; koruyucu emirler yerinde")
    return expired


def mark_filled(broker: Broker, journal: Journal) -> None:
    """A sent ticket whose symbol now holds a position has filled: mark it 'open' (announced as a fill)."""
    held = {p.symbol for p in broker.get_positions()}
    for ticket in journal.open_tickets(broker.name):
        if ticket.status == "submitted" and ticket.symbol in held:
            journal.set_ticket_status(ticket.id, "open", note="giriş doldu (borsada pozisyon var)")


_PARTIAL_WAIT = "eski stop yerinde"


def manage_partials(broker: Broker, journal: Journal, cfg: Config, channels: list) -> None:
    """Once a ticket's first take-profit (tp1) has filled: move its stop to break-even (entry plus the
    round-trip fees) for the remaining quantity, once, and tell the user. Never raises."""
    finder = getattr(broker, "partial_fill", None)
    if finder is None:
        return
    try:
        held = {p.symbol: p for p in broker.get_positions()}
        tickets = [t for t in journal.open_tickets(broker.name) if t.status == "open" and t.symbol in held]
    except Exception as exc:  # housekeeping: the next wake-up tries again
        print(f"Uyarı: kademeli kâr kontrolü yapılamadı ({exc}).")
        return
    for ticket in tickets:
        try:
            if journal.partial_done(ticket.id):
                continue
            fill = finder(ticket)
            if fill is not None:
                _handle_partial(broker, journal, cfg, channels, ticket, held[ticket.symbol], fill)
        except Exception as exc:  # one ticket's problem never stops the watch
            print(f"Uyarı: {ticket.id} kademeli kâr adımı yapılamadı ({exc}).")


def _handle_partial(
    broker: Broker, journal: Journal, cfg: Config, channels: list, ticket: OrderTicket, position,
    fill: tuple[float, float],
) -> None:
    qty, price = fill
    sign, symbol = ticket.side.sign, ticket.symbol
    realized = (price - ticket.entry) * qty * sign - qty * (price + ticket.entry) * ticket.fee_rate
    taken = f"{num(qty)} adet {num(price)} fiyatından kapandı, {num(position.qty)} adet açık"
    head = (
        f"Pozisyonun bir kısmı hedefe giderken kârla kapandı: {taken}.\n"
        f"Cebe giren kâr (komisyon sonrası, yaklaşık): {realized:+,.2f} {quote_currency(symbol)}"
    )
    title = f"Kısmi kâr alındı: {symbol}"
    if not cfg.execution.breakeven_after_partial:
        if journal.mark_partial(ticket.id, f"kısmi kâr alındı: {taken}; stop ayar gereği yerinde bırakıldı"):
            _send(channels, notify.Alert(title, f"{head}\nStop yerinde bırakıldı (ayar: breakeven_after_partial: false)."))
        return
    raw_level = exits.breakeven_price(ticket, ticket.fee_rate)
    _, level, _ = broker.normalize_prices(symbol, ticket.side, ticket.entry, raw_level, [])  # rounded toward profit
    stops = [o.price for o in broker.get_open_orders(symbol) if o.role == "stop" and o.price is not None]
    # Never loosen a stop the user already raised: the move cancels every stop, so the best one decides
    # (an old stop whose cancel failed may still sit next to it).
    best = (max(stops) if sign > 0 else min(stops)) if stops else None
    if best is not None and (best - level) * sign >= 0:
        if journal.mark_partial(ticket.id, f"kısmi kâr alındı: {taken}; stop zaten girişte ya da daha iyi"):
            _send(channels, notify.Alert(
                title, f"{head}\nStop zaten girişte ya da daha iyi bir yerde; kalan pozisyon zarar etmez.",
            ))
        return
    reference = position.mark_price or broker.get_price(symbol)
    problem = None
    if (reference - level) * sign <= 0:  # the new stop would trigger at once (Binance -2021)
        problem = f"fiyat ({num(reference)}) giriş seviyesinin ({num(level)}) {'altında' if sign > 0 else 'üstünde'}"
    else:
        try:
            broker.set_protection(symbol, stop=level, take_profit=None)
        except BrokerError as exc:
            problem = f"borsa yeni stopu kabul etmedi ({exc})"
    if problem is None:
        journal.mark_partial(ticket.id, f"kısmi kâr alındı: {taken}; stop girişe çekildi: {num(level)}")
        _send(channels, notify.Alert(
            title,
            f"{head}\nStop girişe çekildi; kalan pozisyon artık zarar etmez (komisyon dahil).\nYeni stop: {num(level)}",
        ))
        return
    if _PARTIAL_WAIT in journal.get_ticket_notes(ticket.id):
        return  # already told; the move is retried every wake-up
    journal.add_ticket_note(ticket.id, f"kısmi kâr alındı: {taken}; stop taşınamadı: {problem}; {_PARTIAL_WAIT}")
    _send(channels, notify.Alert(title, (
        f"{head}\nStop henüz girişe çekilemedi: {problem}. Güvenlik için {_PARTIAL_WAIT}; "
        "fiyat girişin ötesine geçince tekrar denenecek."
    )))


_GOD_STOP_TR = {
    "brake": "iflas freni: ayrılan sermaye tabanın altına düştü",
    "lock": "kâr kilidi: hedeften sonra kâr tabanına geri düşüldü",
    "stretch": "üst hedefe ulaşıldı",
}


def _god_reading(cfg: Config, broker: Broker, journal: Journal) -> tuple[float, str]:
    """(allocated equity, where its realized part comes from: ``borsa`` or ``günlük``)."""
    goal = cfg.goal
    summary = account_realized(broker, journal, goal.since_moment())
    unrealized = sum(float(p.unrealized_pnl or 0.0) for p in broker.get_positions())
    return goal.start_capital + summary.net + unrealized, summary.source


def clean_orphans(broker: Broker, journal: Journal) -> None:
    """Cancel protective orders left on symbols without a position. Under ``SEND_LOCK`` (the Telegram
    approval thread), and never on a symbol whose ticket is being or was just sent: its stop and take-profit
    go out before the entry, so for a moment they look like orphans (the panel sends from another process)."""
    cleaner = getattr(broker, "cancel_orphans", None)
    if cleaner is None:
        return
    try:
        with SEND_LOCK:
            cleaned = cleaner(busy=journal.symbols_in_flight)
    except Exception as exc:  # housekeeping only
        print(f"Uyarı: artık emir temizliği yapılamadı ({exc}).")
        return
    for symbol in cleaned:
        print(f"  {symbol}: pozisyonu kalmayan koruyucu emirler iptal edildi")


def god_equity(cfg: Config, broker: Broker, journal: Journal) -> float:
    """Allocated equity: start capital + the account's net realized P&L since the start + open positions' P&L."""
    return _god_reading(cfg, broker, journal)[0]


def god_check(cfg: Config, broker: Broker, journal: Journal, channels: list) -> str | None:
    """Move the floor; at the floor (or the stretch target) close everything and switch god mode off.

    Peak and floor only compare readings from one P&L source: when the source changes
    (the venue history became readable, or the goal start left its reach) they are
    started afresh from the new reading and nothing is decided on that wake.

    The account is read outside the lock (it takes seconds); the state is then re-read under the lock and
    left alone if the user switched god mode off (or started a new session) meanwhile.
    """
    seen = god.load(cfg)
    if not seen.on or (seen.account and seen.account != broker.name):
        return None
    equity, source = _god_reading(cfg, broker, journal)
    with god.locked(cfg):
        state = god.load(cfg)
        if not state.on or state.since != seen.since:
            return None
        if state.source is not None and state.source != source:
            god.save(cfg, god.rebase(state, equity, cfg.god, source))
            print(f"God mode: kâr/zarar kaynağı değişti ({state.source} → {source}); zirve ve taban yeniden kuruldu.")
            return None
        state = replace(god.update(state, equity, cfg.god), source=source)
        decision = god.verdict(state, equity, cfg.god)
        reason = _GOD_STOP_TR[decision] if decision is not None else None
        god.save(cfg, state if decision is None else replace(state, on=False, stopped_reason=reason))
    if decision is None:
        return None
    problems = _kill_broker(broker, journal, not getattr(broker, "is_demo", False))
    body = (
        f"Neden: {reason}.\nSermaye: {money(equity)} USDT (taban {money(state.floor)}, zirve {money(state.peak)}).\n"
        "Tüm pozisyonlar kapatıldı, emirler iptal edildi; ajan artık onay bekleyecek."
    )
    if problems:
        body += "\nDİKKAT, tamamlanamayanlar: " + " | ".join(problems)
    _send(channels, notify.Alert(f"God mode kapandı - {reason}", body))
    return decision


def _last_note(text: str | None) -> str:
    lines = [line for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    last = lines[-1]
    head, sep, rest = last.partition("Z ")  # journal notes are "YYYY-MM-DD HH:MM:SSZ text"
    return rest if sep and head[:4].isdigit() else last


def announce_updates(journal: Journal, channels: list) -> None:
    """Tell the user when an announced ticket's entry fills or the trade ends."""
    for row in journal.tickets_to_announce("open", ("open",)):
        if not journal.claim_notification(row["id"], "open"):
            continue
        alert = notify.Alert(
            f"{row['side'].upper()} {row['symbol']} - giriş doldu, pozisyon açık",
            f"Giriş: {num(row['entry'])}  stop: {num(row['stop'])}\nBilet: {row['id']}\n"
            "Stop ve take-profit emirleri borsada bekliyor.",
        )
        _send(channels, alert)
    for row in journal.tickets_to_announce("closed", ("closed", "canceled")):
        if not journal.claim_notification(row["id"], "closed"):
            continue
        stats = journal.stats()
        result = f"{row['result_r']:+.2f}R" if row["result_r"] is not None else "R bilinmiyor"
        pnl = f"{row['pnl']:+,.2f} {quote_currency(row['symbol'])}" if row["pnl"] is not None else "bilinmiyor"
        if row["status"] == "canceled":
            alert = notify.Alert(
                f"{row['side'].upper()} {row['symbol']} - giriş iptal edildi",
                f"Neden: {_last_note(row.get('notes')) or 'bilinmiyor'}\nPozisyon açılmadı; risk yok.\nBilet: {row['id']}",
            )
            _send(channels, alert)
            continue
        alert = notify.Alert(
            f"{row['side'].upper()} {row['symbol']} - kapandı ({result})",
            f"Sonuç: {result}\nKâr/zarar: {pnl}\nBilet: {row['id']}\n"
            f"Toplam: {stats.trades} işlem, kazanma %{stats.win_rate * 100:.1f}, beklenti {stats.expectancy:+.2f}R, "
            f"toplam {stats.total_r:+.2f}R",
        )
        _send(channels, alert)


def _send(channels: list, alert: notify.Alert) -> None:
    _, errors = notify.broadcast(channels, alert)
    for error in errors:
        print(f"Uyarı: bildirim gönderilemedi - {error}")


def approval_headline(broker: Broker, *, live: bool) -> str:
    """Title of an alert that waits for approval; a real-money account says so in the title."""
    return "yeni kurulum - GERÇEK PARA" if live and not getattr(broker, "is_demo", False) else "yeni kurulum"


def telegram_approver() -> tuple[str, int] | None:
    """(bot token, user id) when the Telegram buttons are configured and switched on, else ``None``."""
    from tradeagent import telegram_bot

    token, chat_id = notify.telegram_settings()
    if not (token and chat_id) or not notify.telegram_approvals_enabled():
        return None
    user = telegram_bot.private_user_id(chat_id)
    return (token, user) if user is not None else None


def start_telegram_approvals(cfg: Config, live_flag: bool):
    """Start the Telegram approval thread when it is configured; returns it (``None`` otherwise)."""
    from tradeagent import telegram_bot

    approver = telegram_approver()
    if approver is None:
        return None
    bot = telegram_bot.TelegramApprovals(cfg, live_flag, *approver)
    try:
        bot.start()
    except telegram_bot.PollerBusy as exc:
        print(f"Uyarı: {exc}")
        return None
    return bot


def watch_cycle(args: argparse.Namespace, cfg: Config, journal: Journal, channels: list) -> int:
    """One wake-up: scan, report fills/closures, then alert (or demo-auto-send) every new ticket."""
    live = live_enabled(cfg, args.live)
    stamp = datetime.now(UTC).astimezone(ISTANBUL)
    print(f"--- tarama {stamp:%d.%m.%Y %H:%M} (Türkiye saati) ---")
    symbols = resolve_symbols(args, cfg)
    brokers: dict[str, Broker] = {}

    def live_for(symbol: str) -> bool:
        return live and asset_class(symbol) != "bist"  # BIST has no live/demo route: it stays on paper

    def broker_for(symbol: str) -> Broker:
        key = asset_class(symbol) if live_for(symbol) else "paper"
        if key not in brokers:
            brokers[key] = make_broker(cfg, symbol, live_for(symbol))
        return brokers[key]

    # Only pairs this account lists: the demo venue lacks some pairs that the public ranking includes.
    listed = [s for s in symbols if not live_for(s) or tradable([s], broker_for(s))]
    if len(listed) < len(symbols):
        skipped = [s for s in symbols if s not in listed]
        print(f"  Bu hesapta işlem görmeyen {len(skipped)} parite atlandı: {', '.join(skipped[:8])}{' …' if len(skipped) > 8 else ''}")
    symbols = listed
    fresh = run_scan(symbols, args.tf, args.htf, args.limit, cfg, journal, quiet=args.universe)
    for broker in [b for key, b in brokers.items() if key != "paper"]:
        refresh(broker, journal)
        mark_filled(broker, journal)
        manage_partials(broker, journal, cfg, channels)
        record_equity(broker, journal, cfg.goal)
        goal_exhausted_alert(cfg, broker, journal, channels)
        god_check(cfg, broker, journal, channels)
        clean_orphans(broker, journal)
        for ticket_id in backfill_results(broker, journal):
            print(f"  [{ticket_id}] sonuç borsa işlemlerinden kaydedildi")
    brokers.setdefault("paper", paper_broker(cfg))
    if not live:
        god_check(cfg, brokers["paper"], journal, channels)
    market = MarketData(cfg.crypto.exchange)
    now = datetime.now(UTC)
    for broker in brokers.values():
        for ticket_id, reason in expire_entries(broker, journal, cfg, market, now):
            print(f"  [{ticket_id}] {reason}")
    announce_updates(journal, channels)
    analog_tickets: list[OrderTicket] = []
    if cfg.analog.enabled and cfg.analog.strategy:
        try:
            analog_tickets = analog_strategy(symbols, cfg, journal, {s.symbol for s in fresh if s.ticket is not None})
        except Exception as exc:  # the analog strategy is an extra: it never breaks the watch
            print(f"Uyarı: benzer mum stratejisi çalışamadı ({type(exc).__name__}: {exc}); izleme devam ediyor.")
    stats = journal.stats()
    offers: list[tuple[str, Setup | None]] = [(s.ticket.id, s) for s in fresh if s.ticket is not None]
    offers.extend((t.id, None) for t in analog_tickets)
    for ticket_id, setup in offers:
        current = journal.get_ticket(ticket_id)
        if current is None or current.status != "new":
            continue
        broker = broker_for(current.symbol)
        try:  # one ticket's odd venue data must not stop the other offers
            details = dict(
                mmr=cfg.risk.mmr,
                stats=stats,
                narrative=setup.narrative if setup is not None else current.reason,
                explanation=explain(current, setup, partial=exits.plan_for_ticket(current, cfg, broker)),
                killzone=setup.killzone if setup is not None else None,
                valid_minutes=cfg.execution.ticket_max_age_minutes,
            )
            offer_ticket(args, cfg, journal, channels, current, broker, live_for(current.symbol), details)
        except Exception as exc:
            print(f"  [{current.id}] {current.symbol}: bilet işlenemedi ({type(exc).__name__}: {exc}); sonraki taramada yeniden denenecek.")
    return len(symbols)


def offer_ticket(
    args: argparse.Namespace, cfg: Config, journal: Journal, channels: list, current: OrderTicket, broker: Broker,
    live: bool, details: dict,
) -> None:
    """A fresh ``new`` ticket (ICT or analog): send it unattended (demo-auto / god mode) or alert it for approval."""
    god_on, outcome = False, None
    if args.demo_auto or god_active(cfg, broker):
        with SEND_LOCK:
            god_on = god_active(cfg, broker)  # again: /godkapat or the panel may have switched it off meanwhile
            if args.demo_auto or god_on:
                outcome = submit_unattended(current.id, broker, journal, cfg, "live" if live else "paper", god_mode=god_on)
    if outcome is not None and outcome.status != "god-off":  # god-off: the ticket goes to approval below
        if outcome.status == "rejected":
            for line in outcome.lines:
                print(line)
            return  # retried next wake-up while the ticket is still fresh
        for line in outcome.lines:
            print(line)
        if outcome.orders:
            print_orders(outcome.orders)
        # A sent order is always announced, even if an earlier attempt's problem already was.
        if not journal.claim_notification(current.id, "sent" if outcome.status == "sent" else f"auto-{outcome.status}"):
            return
        if outcome.status == "sent" and outcome.ticket is not None:
            alert = notify.ticket_alert(
                outcome.ticket,
                equity=outcome.equity or 0.0,
                headline="god mode: otomatik gönderildi" if god_on else "demo hesapta otomatik gönderildi",
                action="\n".join(
                    [f"Hesap: {broker.name} ({broker.environment})", "Gönderilen emirler:", *_order_lines(outcome.orders),
                     f"Giriş {cfg.execution.entry_expiry_minutes} dk içinde dolmazsa ya da fiyat önce hedefe giderse emir iptal edilir.",
                     "Hepsini kapatmak için: tradeagent kill" + (" --live" if live else "")]
                ),
                **details,
            )
        else:
            alert = notify.Alert(
                f"DİKKAT {current.symbol} - otomatik emir sorunu ({outcome.status})",
                "\n".join([*outcome.lines, *_order_lines(outcome.orders), f"Bilet: {current.id}"]),
            )
        _send(channels, alert)
        return
    if outcome is not None:
        print(f"  [{current.id}] {outcome.lines[0]}")
    prepared, state, reasons = prepare_ticket(current, broker, journal, cfg)
    if reasons:
        print(f"  [{current.id}] şu an onaya uygun değil:")
        for reason in reasons:
            print(f"    - {reason}")
        return
    if not journal.claim_notification(current.id, "new"):
        return
    command = f"tradeagent execute {current.id}" + (" --live" if live else "")
    buttons = notify.ticket_buttons(current.id) if getattr(args, "telegram_buttons", False) else ()
    headline = approval_headline(broker, live=live)
    action = (
        "Onaylamak için bilgisayarınızda şu komutu çalıştırın, ekrandaki son kontrolden sonra ONAY yazın:\n"
        f"  {command}\nOnaylamazsanız hiçbir emir gönderilmez. Gönderilen giriş "
        f"{cfg.execution.entry_expiry_minutes} dk içinde dolmazsa ya da fiyat önce hedefe giderse iptal edilir."
    )
    if buttons:
        action = (
            "Telefondan: aşağıdaki ✅ Onayla düğmesi paneldeki Onayla ile aynı kontrolleri yapıp emri gönderir; "
            "✖ Reddet bileti kapatır.\nYa da bilgisayardan:\n" + action
        )
    if "GERÇEK PARA" in headline:
        action = "DİKKAT: GERÇEK PARA hesabı - onaylanan emir gerçek parayla gönderilir.\n" + action
    alert = notify.ticket_alert(prepared, equity=state.equity, action=action, headline=headline, buttons=buttons,
                                **details)
    _send(channels, alert)


def write_watch_status(cfg: Config, status: dict) -> None:
    """Heartbeat for the panel (atomic replace; a failure here never stops the watch)."""
    try:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        target = cfg.data_dir / panel.STATUS_FILE
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(status, ensure_ascii=False, default=str), encoding="utf-8")
        temporary.replace(target)
    except OSError as exc:
        print(f"Uyarı: durum dosyası yazılamadı ({exc}).")


def cmd_watch(args: argparse.Namespace, cfg: Config) -> int:
    try:
        frames = parse_timeframes(args.tf)
    except ValueError as exc:
        print(f"Hata: {exc}")
        return EXIT_REJECTED
    interval = args.interval if args.interval is not None else default_interval(frames)
    if not 1 <= interval <= 1440:
        print("Hata: --interval 1 ile 1440 dakika arasında olmalı.")
        return EXIT_REJECTED
    if not 1 <= args.limit <= MAX_CANDLES:
        print(f"Hata: --limit 1 ile {MAX_CANDLES} arasında olmalı.")
        return EXIT_REJECTED
    if args.universe:
        # Universe members are only known at scan time; validate the venue kind they belong to.
        symbols = [f"*/{cfg.universe.quote}" + (f":{cfg.universe.quote}" if cfg.crypto.exchange in DERIVATIVE_EXCHANGES else "")]
        label = f"Binance universe ({cfg.crypto.exchange}, {cfg.universe.quote}, ilk {args.top if args.top is not None else cfg.universe.top})"
    else:
        symbols = parse_symbols(args.symbols)
        label = ", ".join(symbols)
    if not symbols:
        print("Hata: en az bir sembol verin (--symbols).")
        return EXIT_REJECTED
    notice = gate_notice(cfg, args.live)
    if notice:
        print(notice)
    live = live_enabled(cfg, args.live)
    if args.demo_auto:
        problems = auto_problems(cfg, symbols, args.live)
        if problems:
            print("OTOMATİK MOD REDDEDİLDİ - yalnızca demo/paper hesaplarda çalışır:")
            for problem in problems:
                print(f"  - {problem}")
            return EXIT_REJECTED
    load_dotenv(_env_path(cfg))  # Telegram credentials (and API keys for --live)
    from tradeagent import telegram_bot

    token, chat_id = notify.telegram_settings()
    approver = telegram_approver()
    if token and chat_id and notify.telegram_approvals_enabled() and approver is None:
        print("Uyarı: Telegram onay düğmeleri kapalı - TELEGRAM_CHAT_ID kendi özel sohbetinizin numarası "
              "(pozitif sayı) olmalı; grup sohbetinden onay verilemez.")
    args.telegram_buttons = approver is not None
    recorder = telegram_bot.ButtonStore(cfg.data_dir).remember if approver is not None else None
    channels = [
        *notify.notifiers_from_env(desktop=not args.no_desktop, on_telegram_sent=recorder),
        notify.FileNotifier(cfg.data_dir / panel.ALERTS_FILE),
    ]
    if args.demo_auto:
        behaviour = "DEMO OTOMATİK: uygun bilet onay beklemeden demo/paper hesaba gönderilir"
    elif approver is not None:
        behaviour = "BİLDİRİM: bilet bildirilir, emir yalnızca sizin onayınızla gider (Telegram Onayla, panel ya da execute + ONAY)"
    else:
        behaviour = "BİLDİRİM: bilet bildirilir, emir yalnızca sizin execute + ONAY onayınızla gider"
    account = ("canlı ayar: " + ("kripto demo" if cfg.crypto.testnet else "kripto GERÇEK PARA")) if live else "yerel paper"
    approvals = None
    if approver is None:
        buttons_line = "kapalı"
    elif args.once or args.no_telegram_bot:
        buttons_line = "açık; düğmeleri ayrı çalışan 'telegram-bot' komutu dinler"
    elif not notify.telegram_poller_enabled():
        buttons_line = "açık; bu bilgisayar dinlemiyor (TELEGRAM_POLLER=false: sunucu ya da başka bir makine dinler)"
    else:
        approvals = start_telegram_approvals(cfg, args.live)
        buttons_line = (f"açık; bu makine dinliyor ({telegram_bot.host_name()})" if approvals is not None
                        else "açık; ama bu klasörü başka bir süreç zaten dinliyor, ikinci dinleyici başlatılmadı")
    _send(
        channels,
        notify.Alert(
            "tradeagent izleme başladı",
            f"Semboller: {label}\nZaman dilimi: {args.tf} (bias {args.htf}), her {interval} dk\n"
            f"Mod: {behaviour}\nHesap: {account}\nKanallar: {', '.join(c.name for c in channels)}\n"
            f"Telegram Onayla/Reddet düğmeleri: {buttons_line}",
        ),
    )
    journal = Journal(cfg.journal_path)
    failing = False
    status = {
        "started_at": datetime.now(UTC).isoformat(),
        "mode": "demo-auto" if args.demo_auto else "bildirim",
        "account": account,
        "targets": label,
        "timeframe": args.tf,
        "interval_minutes": interval,
        "cycles": 0,
        "scanned": None,
        "last_cycle_at": None,
        "next_wake_at": None,
        "last_error": None,
    }
    try:
        while True:
            try:
                status["scanned"] = watch_cycle(args, cfg, journal, channels)
                status["last_error"] = None
                failing = False
            except Exception as exc:  # one bad wake-up must not end a 24/7 watch
                status["last_error"] = f"{type(exc).__name__}: {exc}"
                print(f"Tarama hatası ({type(exc).__name__}): {exc}")
                if not failing:
                    _send(
                        channels,
                        notify.Alert(
                            "tradeagent izleme hatası",
                            f"{type(exc).__name__}: {exc}\nİzleme devam ediyor; bir sonraki taramada yeniden denenecek.",
                        ),
                    )
                failing = True
            now = datetime.now(UTC)
            wake = next_wake(now, interval)
            status.update(cycles=status["cycles"] + 1, last_cycle_at=now.isoformat(), next_wake_at=None if args.once else wake.isoformat())
            write_watch_status(cfg, status)
            if args.once:
                return EXIT_ABORTED if failing else EXIT_OK
            print(f"Sonraki tarama: {wake.astimezone(ISTANBUL):%H:%M:%S} (Türkiye saati). Durdurmak için Ctrl+C.")
            _sleep(max(0.0, (wake - now).total_seconds()))
    except KeyboardInterrupt:
        print("İzleme durduruldu.")
        return EXIT_OK
    finally:
        if approvals is not None:
            approvals.stop()
        journal.close()


CLOCK_TOLERANCE_MS = 1000
CLOCK_FIX = (
    "Windows saatini düzeltin: Ayarlar > Saat ve dil > Tarih ve saat > 'Saati otomatik ayarla' Açık, "
    "saat dilimi '(UTC+03:00) İstanbul', ardından 'Şimdi eşitle'. Ajanın mum, killzone ve bilet zamanları bu saate dayanır."
)


def clock_offset_ms(cfg: Config) -> float:
    """This computer's clock minus the exchange's clock, in milliseconds (public endpoint)."""
    client = MarketData(cfg.crypto.exchange).ccxt_client()
    before = time.time() * 1000.0
    server = float(client.fetch_time())
    after = time.time() * 1000.0
    return (before + after) / 2.0 - server


def describe_offset(offset_ms: float) -> str:
    seconds = round(abs(offset_ms) / 1000.0)
    amount = f"{seconds // 60} dk {seconds % 60} sn" if seconds >= 60 else f"{abs(offset_ms) / 1000.0:.1f} sn"
    return f"{amount} {'geride' if offset_ms < 0 else 'ileride'}"


def cmd_check(args: argparse.Namespace, cfg: Config) -> int:
    """Readiness report. Shows which settings and keys are present, never their values."""
    env_path = _env_path(cfg)
    load_dotenv(env_path)
    from tradeagent.brokers.ccxt_broker import api_key_names

    exchange = cfg.crypto.exchange
    key_var, secret_var = api_key_names(exchange)
    keys_ok = env_is_set(key_var) and env_is_set(secret_var)
    token, chat_id = notify.telegram_settings()
    telegram_ok = bool(token and chat_id)
    bot_id_as_chat = telegram_ok and chat_id == token.split(":", 1)[0]
    live_route = exchange == "binanceusdm"
    account = "demo trading (sanal para)" if cfg.crypto.testnet else "GERÇEK PARA"
    rows = [
        ("Ayar dosyası", str(cfg.source) if cfg.source else "yok (varsayılanlar)"),
        ("Mod", f"{cfg.mode}" + ("  (canlı/demo hesap için komutlara ayrıca --live)" if cfg.mode == "live" else "  (yerel simülasyon)")),
        ("Kripto borsası", f"{exchange}  [{account}]" + ("" if live_route else "  - canlı/demo emir yalnızca binanceusdm ile")),
        ("Veri klasörü", str(cfg.data_dir)),
        ("İzin listesi", ", ".join(cfg.risk.allowlist) or "BOŞ - hiçbir bilet üretilmez"),
        ("Universe", f"{cfg.universe.quote}, ilk {cfg.universe.top or 'tümü'}, en az {money(cfg.universe.min_quote_volume)} 24s hacim"),
        ("Risk", f"işlem başı %{cfg.risk.risk_pct}, günlük kayıp %{cfg.risk.daily_loss_pct}, açık risk %{cfg.risk.max_open_risk_pct}, kaldıraç ≤{num(cfg.risk.max_leverage)}x"),
        (".env", f"{env_path} ({'var' if env_path.is_file() else 'YOK'})"),
        (f"{key_var}/_SECRET", "tanımlı" if keys_ok else "eksik"),
        ("Telegram", ("HATALI - chat id botun kendi kimliği" if bot_id_as_chat else "tanımlı") if telegram_ok else ("token var, chat id eksik" if token else "eksik")),
    ]
    for label, value in rows:
        print(f"{label:<22}: {value}")
    todo = []
    if not cfg.risk.allowlist:
        todo.append("config.yaml -> risk.allowlist doldurun (tüm USDT-M vadeliler için '*/USDT:USDT').")
    if bot_id_as_chat:
        todo.append("TELEGRAM_CHAT_ID botun kendi kimliği (token'ın ':' öncesi); bota mesaj gönderip tradeagent telegram-chatid ile kendi chat id'nizi alın.")
    if not telegram_ok:
        todo.append("Telegram: docs/TELEGRAM.md adımlarını izleyin (tradeagent telegram-chatid yardımcı olur).")
    if cfg.mode == "live" and not keys_ok:
        todo.append(f".env -> {key_var} ve {secret_var} (Binance Demo Trading anahtarları) girin.")
    status = EXIT_OK
    if args.live:
        try:
            offset = clock_offset_ms(cfg)
        except Exception as exc:  # diagnostic only
            print(f"{'Saat':<22}: ölçülemedi ({exc})")
        else:
            if abs(offset) <= CLOCK_TOLERANCE_MS:
                print(f"{'Saat':<22}: Binance ile uyumlu (fark {offset:+.0f} ms)")
            else:
                print(f"{'Saat':<22}: SORUNLU - bilgisayar saati Binance'tan {describe_offset(offset)}")
                todo.append(CLOCK_FIX)
                status = EXIT_ABORTED
        if not live_enabled(cfg, True):
            print(f"{'Hesap bağlantısı':<22}: mode: paper olduğu için canlı/demo hesap denenmedi.")
        else:
            try:
                broker = make_broker(cfg, "BTC/USDT:USDT", True)
                balance = broker.get_balance()
                print(
                    f"{'Hesap bağlantısı':<22}: OK - {broker.name} ({broker.environment}), "
                    f"özsermaye {money(balance.equity)} {balance.currency}"
                )
            except Exception as exc:  # report, never raise: this is a diagnostic
                print(f"{'Hesap bağlantısı':<22}: BAŞARISIZ - {exc}")
                todo.append("Hesap bağlantısı başarısız: anahtarları, demo hesabın One-way modunu ve bilgisayar saatini kontrol edin.")
                status = EXIT_ABORTED
    if todo:
        print("Yapılacaklar:")
        for item in todo:
            print(f"  - {item}")
    else:
        print("Hazır görünüyor. Bildirim denemesi: tradeagent notify-test")
    return status


def cmd_notify_test(args: argparse.Namespace, cfg: Config) -> int:
    load_dotenv(_env_path(cfg))
    channels = notify.notifiers_from_env(desktop=not args.no_desktop)
    sample = OrderTicket(
        id="t-ornek", setup_id="s-ornek", symbol="BTC/USDT:USDT", side="long", entry=100_000.0, stop=99_000.0,
        targets=[103_000.0], qty=0.05, leverage=2.0, risk_pct=0.5, fee_rate=cfg.fee_rate, market="futures",
        timeframe="15m", created_at=datetime.now(UTC),
    )
    stats = notify_empty_stats()
    if cfg.journal_path.exists():
        journal = Journal(cfg.journal_path)
        try:
            stats = journal.stats()
        finally:
            journal.close()
    alert = notify.ticket_alert(
        sample, equity=10_000.0, mmr=cfg.risk.mmr, stats=stats,
        narrative="Örnek bildirim - gerçek bir kurulum DEĞİL.", killzone=None,
        valid_minutes=cfg.execution.ticket_max_age_minutes,
        action="Bu bir TEST mesajıdır; hiçbir emir yok.", headline="TEST bildirimi",
    )
    sent, errors = notify.broadcast(channels, alert)
    print(f"Gönderildi: {', '.join(sent) or '-'}")
    for error in errors:
        print(f"HATA: {error}")
    return EXIT_ABORTED if errors else EXIT_OK


def notify_empty_stats():
    from tradeagent.journal import compute_stats

    return compute_stats([])


def cmd_panel(args: argparse.Namespace, cfg: Config) -> int:
    if not 0 <= args.port <= 65535:
        print("Hata: --port 0 ile 65535 arasında olmalı.")
        return EXIT_REJECTED
    try:
        notice = gate_notice(cfg, args.live)
        if notice:
            print(notice)
        panel.serve(cfg, args.port, open_browser=not args.no_browser, live=args.live)
    except OSError as exc:
        print(f"Panel başlatılamadı ({exc}). Port kullanımda olabilir: --port ile başka bir port deneyin.")
        return EXIT_ABORTED
    except KeyboardInterrupt:
        print("Panel kapatıldı.")
    return EXIT_OK


def cmd_telegram_chatid(args: argparse.Namespace, cfg: Config) -> int:
    load_dotenv(_env_path(cfg))
    token, _ = notify.telegram_settings()
    if not token:
        print(f"TELEGRAM_BOT_TOKEN bulunamadı. Önce {_env_path(cfg)} dosyasına yazın (docs/TELEGRAM.md, adım 2).")
        return EXIT_ABORTED
    try:
        chats = notify.telegram_chats(token)
    except notify.NotifyError as exc:
        print(f"Hata: {exc}")
        return EXIT_ABORTED
    if not chats:
        print("Henüz mesaj yok. Telegram'da botunuza bir mesaj (ör. 'merhaba') gönderip bu komutu tekrar çalıştırın.")
        return EXIT_ABORTED
    print("Bota yazan sohbetler (TELEGRAM_CHAT_ID olarak birini .env'e yazın):")
    for chat_id, label in chats:
        print(f"  {chat_id:<16} {label}")
    return EXIT_OK


def cmd_telegram_bot(args: argparse.Namespace, cfg: Config) -> int:
    """Only the Telegram approval poller, in the foreground (debugging or a separate service)."""
    from tradeagent import telegram_bot

    load_dotenv(_env_path(cfg))
    notice = gate_notice(cfg, args.live)
    if notice:
        print(notice)
    token, chat_id = notify.telegram_settings()
    if not token or not chat_id:
        print(f"TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID gerekli: {_env_path(cfg)} (docs/TELEGRAM.md).")
        return EXIT_ABORTED
    if not notify.telegram_approvals_enabled():
        print("TELEGRAM_APPROVALS kapalı (.env); onay botu çalıştırılmadı.")
        return EXIT_ABORTED
    if not notify.telegram_poller_enabled():
        print("TELEGRAM_POLLER kapalı: bu makine botu dinlemiyor (sunucu dinler); onay botu çalıştırılmadı.")
        return EXIT_ABORTED
    user = telegram_bot.private_user_id(chat_id)
    if user is None:
        print("TELEGRAM_CHAT_ID kendi özel sohbetinizin numarası (pozitif sayı) olmalı; grup sohbetinden onay verilemez.")
        return EXIT_REJECTED
    bot = telegram_bot.TelegramApprovals(cfg, args.live, token, user)
    try:
        bot.claim()
    except telegram_bot.PollerBusy as exc:
        print(exc)
        return EXIT_ABORTED
    print(f"Telegram onay botu çalışıyor ({telegram_bot.host_name()}). İşlemler: {panel.account_info(cfg, args.live)['label']}.")
    print("Bu botu yalnızca bir yerde çalıştırın (watch de dinliyorsa: watch --no-telegram-bot). Durdurmak için Ctrl+C.")
    try:
        bot.run()
    except KeyboardInterrupt:
        print("Telegram onay botu durduruldu.")
    finally:
        bot.release()
    return EXIT_OK


# --- history download and analog backtest ----------------------------------------------------------------------


def _history_timeframes(text: str | None, cfg: Config) -> list[str]:
    frames = [t.strip() for t in str(text).split(",") if t.strip()] if text else list(cfg.analog.timeframes)
    unknown = [t for t in frames if t not in TIMEFRAME_MS]
    if not frames or unknown:
        raise ValueError(f"geçersiz zaman dilimi: {', '.join(unknown) or text!r} (geçerli: {', '.join(TIMEFRAME_MS)})")
    return frames


def cmd_history(args: argparse.Namespace, cfg: Config) -> int:
    """Download closed candles into the local history file (resumable; Ctrl+C keeps what was saved)."""
    try:
        frames = _history_timeframes(args.tf, cfg)
    except ValueError as exc:
        print(f"Hata: {exc}")
        return EXIT_REJECTED
    bars = args.bars if args.bars is not None else cfg.analog.history_bars
    if not 100 <= bars <= 200_000:
        print("Hata: --bars 100 ile 200000 arasında olmalı.")
        return EXIT_REJECTED
    symbols = resolve_symbols(args, cfg)
    client = MarketData(cfg.crypto.exchange).ccxt_client()
    store = HistoryStore(cfg.history_path)
    failed = False
    try:
        print(f"Geçmiş veri: {len(symbols)} sembol x {', '.join(frames)}, her biri {bars} mum -> {cfg.history_path}")
        for symbol in symbols:
            if asset_class(symbol) != "crypto":
                print(f"{symbol}: yalnızca kripto pariteleri indirilebilir (borsa geçmişi); atlandı.")
                continue
            for timeframe in frames:
                label = f"{symbol} {timeframe}"
                try:
                    added = fetch_history(
                        client, store, symbol, timeframe, bars, exchange=cfg.crypto.exchange,
                        progress=lambda count, label=label: print(f"  {label}: {count} mum kayıtlı"),
                    )
                except Exception as exc:  # one pair's outage must not stop the others
                    failed = True
                    print(f"{label}: indirilemedi ({exc}); tekrar çalıştırınca kaldığı yerden devam eder.")
                    continue
                print(f"{label}: +{added} yeni, toplam {store.count(cfg.crypto.exchange, symbol, timeframe)} mum")
    finally:
        store.close()
    print("Tamam. Yarıda kalırsa aynı komutu tekrar çalıştırın; yalnızca eksik mumlar indirilir.")
    return EXIT_ABORTED if failed else EXIT_OK


def cmd_analog_backtest(args: argparse.Namespace, cfg: Config) -> int:
    """Walk-forward test of the analog strategy on the stored history (only past candles at each point)."""
    if args.tf not in TIMEFRAME_MS:
        print(f"Hata: geçersiz zaman dilimi: {args.tf}")
        return EXIT_REJECTED
    if not 2 <= args.k <= 10 or args.step < 1:
        print("Hata: --k 2 ile 10 arasında, --step en az 1 olmalı.")
        return EXIT_REJECTED
    if not cfg.history_path.exists():
        print(f"Geçmiş veri yok. Önce indirin: tradeagent history --symbols {args.symbols} --tf {args.tf}")
        return EXIT_ABORTED
    params = cfg.analog.params()
    store = HistoryStore(cfg.history_path)
    try:
        frames = {s: store.load(cfg.crypto.exchange, s, args.tf, args.bars or cfg.analog.history_bars)
                  for s in parse_symbols(args.symbols)}
    finally:
        store.close()
    warmup = max(params.top_n * 10, 1000)
    status = EXIT_OK
    for symbol, frame in frames.items():
        if len(frame) <= warmup + params.horizon:
            print(f"{symbol} {args.tf}: yetersiz geçmiş ({len(frame)} mum; en az {warmup + params.horizon + 1}). "
                  f"Önce: tradeagent history --symbols {symbol} --tf {args.tf}")
            status = EXIT_ABORTED
            continue
        started = time.monotonic()
        report = analog.backtest(frame, args.k, params, fee_rate=cfg.fee_rate, warmup=warmup, step=args.step,
                                 trail=cfg.analog.trail)
        exits_by_reason = Counter(t.reason for t in report.trades)
        reasons = {"stop": "stop", "take_profit": "hedef", "trail": "iz süren stop", "timeout": "süre doldu"}
        rows = [
            ("Veri", f"{len(frame)} mum ({frame.index[0]:%d.%m.%Y} - {frame.index[-1]:%d.%m.%Y}), "
                     f"ilk {warmup} mum yalnızca geçmiş olarak"),
            ("Değerlendirilen", f"{report.evaluated} nokta (her {args.step} mumda bir, açık işlem yokken)"),
            ("İşlem sayısı", f"{report.count}"),
            ("Kazanma oranı", f"%{report.win_rate * 100:.1f}"),
            ("Ortalama R", f"{report.avg_r:+.3f}"),
            ("Toplam", f"{report.total_r:+.2f} R"),
            ("Maks. drawdown", f"{report.max_drawdown_r:.2f} R"),
            ("Çıkışlar", ", ".join(f"{reasons[k]} {v}" for k, v in exits_by_reason.most_common()) or "-"),
            ("Süre", f"{time.monotonic() - started:.1f} sn"),
        ]
        print(f"Benzer mum geri testi: {symbol} {args.tf}, son {args.k} mum")
        for label, value in rows:
            print(f"  {label:<16}: {value}")
        if report.count < 30:
            print("  Uyarı: 30'dan az işlem var; bu sonuç tesadüf olabilir, karar için yeterli değil.")
    print("Not: her noktada yalnızca o ana kadarki mumlar kullanıldı; komisyon (fee_rate) dahil, kayma (slippage) "
          "dahil değil. Geçmişte işe yarayan bir yapı gelecekte de işe yarayacak diye bir garanti yok.")
    return status


# --- entry point --------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tradeagent",
        description="Onaylı ICT/SMC trade ajanı. Yatırım tavsiyesi değildir; emirler yalnızca ONAY ile gider.",
    )
    parser.add_argument("--config", type=Path, help="ayar dosyası (varsayılan: bulunduğunuz klasördeki config.yaml, yoksa ~/trading-agent/config.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="sembolleri tarayıp kurulum ve bilet üretir")
    scan_targets = scan.add_mutually_exclusive_group(required=True)
    scan_targets.add_argument("--symbols", help="virgülle ayrılmış, ör. BTC/USDT,ETH/USDT,THYAO.IS,AAPL")
    scan_targets.add_argument("--universe", action="store_true", help="Binance'taki tüm pariteler (24s hacme göre; config 'universe' ve risk.allowlist ile süzülür)")
    scan.add_argument("--top", type=int, help="universe: en yüksek hacimli kaç parite (0 = hepsi; varsayılan config)")
    scan.add_argument("--tf", default="15m", help="giriş zaman dilimi (varsayılan 15m)")
    scan.add_argument("--htf", default="1d", help="bias zaman dilimi (varsayılan 1d)")
    scan.add_argument("--limit", type=int, default=300, help=f"indirilecek mum sayısı (1-{MAX_CANDLES}, varsayılan 300)")

    plan = sub.add_parser("plan", help="bir kurulumun planını ve biletini gösterir")
    plan.add_argument("setup_id")

    execute = sub.add_parser("execute", help="bileti risk kontrolü ve ONAY ekranıyla gönderir")
    execute.add_argument("ticket_id")
    execute.add_argument("--live", action="store_true", help="canlı broker (ayrıca config'de mode: live gerekir)")

    positions = sub.add_parser("positions", help="pozisyonları ve açık emirleri gösterir")
    positions.add_argument("--live", action="store_true", help="canlı hesap (ayrıca config'de mode: live gerekir)")

    kill = sub.add_parser("kill", help="pozisyonları kapatıp emirleri iptal eder (ONAY ister)")
    kill.add_argument("--live", action="store_true", help="canlı hesap (ayrıca config'de mode: live gerekir)")

    sub.add_parser("stats", help="journal'dan R bazlı istatistikler")

    check = sub.add_parser("check", help="kurulum kontrolü: ayarlar, anahtarlar (değerleri gösterilmez), Telegram")
    check.add_argument("--live", action="store_true", help="canlı/demo hesaba bağlanıp bakiyeyi okumayı da dene")

    notify_test = sub.add_parser("notify-test", help="tüm bildirim kanallarına örnek bir mesaj gönderir")
    notify_test.add_argument("--no-desktop", action="store_true", help="Windows masaüstü bildirimini kapat")

    sub.add_parser("telegram-chatid", help="botunuza yazan sohbetlerin chat id'lerini listeler")

    telegram_cmd = sub.add_parser("telegram-bot", help="yalnızca Telegram Onayla/Reddet düğmelerini dinler (ayrı servis veya deneme)")
    telegram_cmd.add_argument("--live", action="store_true", help="onaylar config'deki canlı/demo hesaba gitsin (ayrıca mode: live)")

    panel_cmd = sub.add_parser("panel", help="canlı panel: http://127.0.0.1:8765 (izleme, onay, iptal, acil durdurma)")
    panel_cmd.add_argument("--port", type=int, default=panel.DEFAULT_PORT, help=f"port (varsayılan {panel.DEFAULT_PORT})")
    panel_cmd.add_argument("--no-browser", action="store_true", help="tarayıcıyı otomatik açma")
    panel_cmd.add_argument("--live", action="store_true", help="panel işlemleri config'deki canlı/demo hesaba gitsin (ayrıca mode: live)")

    watch = sub.add_parser("watch", help="7/24 izleme: periyodik tarama + bildirim (demo'da isteğe bağlı otomatik)")
    watch_targets = watch.add_mutually_exclusive_group(required=True)
    watch_targets.add_argument("--symbols", help="virgülle ayrılmış, ör. BTC/USDT:USDT,ETH/USDT:USDT")
    watch_targets.add_argument("--universe", action="store_true", help="Binance'taki tüm pariteler (24s hacme göre; config 'universe' ve risk.allowlist ile süzülür)")
    watch.add_argument("--top", type=int, help="universe: en yüksek hacimli kaç parite (0 = hepsi; varsayılan config)")
    watch.add_argument("--tf", default="15m", help="giriş zaman dilimi (varsayılan 15m)")
    watch.add_argument("--htf", default="1d", help="bias zaman dilimi (varsayılan 1d)")
    watch.add_argument("--limit", type=int, default=300, help=f"indirilecek mum sayısı (1-{MAX_CANDLES})")
    watch.add_argument("--interval", type=int, help="tarama aralığı, dakika (varsayılan: --tf süresi)")
    watch.add_argument("--once", action="store_true", help="tek tarama yapıp çık (Görev Zamanlayıcı için)")
    watch.add_argument("--no-desktop", action="store_true", help="Windows masaüstü bildirimini kapat")
    watch.add_argument("--live", action="store_true", help="hesap olarak config'deki canlı/demo broker'ı kullan")
    watch.add_argument(
        "--no-telegram-bot",
        action="store_true",
        help="Telegram Onayla/Reddet düğmelerini bu süreçte dinleme (ayrı bir 'telegram-bot' servisi dinliyorsa)",
    )
    watch.add_argument(
        "--demo-auto",
        action="store_true",
        help="YALNIZCA demo/paper hesapta: uygun bileti onay beklemeden gönderir (gerçek para hesabında reddedilir)",
    )

    history_cmd = sub.add_parser("history", help="benzer mum taraması için geçmiş mumları indirir (kaldığı yerden devam eder)")
    history_targets = history_cmd.add_mutually_exclusive_group(required=True)
    history_targets.add_argument("--symbols", help="virgülle ayrılmış, ör. BTC/USDT:USDT,ETH/USDT:USDT")
    history_targets.add_argument("--universe", action="store_true", help="Binance'taki pariteler (24s hacme göre; config 'universe' ve risk.allowlist ile süzülür)")
    history_cmd.add_argument("--top", type=int, help="universe: en yüksek hacimli kaç parite (0 = hepsi; varsayılan config)")
    history_cmd.add_argument("--tf", help="zaman dilimleri, ör. 5m,15m,30m,1h,4h (varsayılan config analog.timeframes)")
    history_cmd.add_argument("--bars", type=int, help="sembol ve zaman dilimi başına mum sayısı (varsayılan config analog.history_bars)")

    backtest = sub.add_parser("analog-backtest", help="benzer mum stratejisini kayıtlı geçmişte adım adım dener (gerçek para öncesi)")
    backtest.add_argument("--symbols", required=True, help="virgülle ayrılmış, ör. BTC/USDT:USDT")
    backtest.add_argument("--tf", default="1h", help="zaman dilimi (varsayılan 1h)")
    backtest.add_argument("--k", type=int, default=3, help="son kaç mumun şekli (2-5, varsayılan 3)")
    backtest.add_argument("--step", type=int, default=4, help="kaç mumda bir değerlendirilir (varsayılan 4; 1 = her mum, yavaş)")
    backtest.add_argument("--bars", type=int, help="kullanılacak geçmiş mum sayısı (varsayılan config analog.history_bars)")

    risk = sub.add_parser("risk-calc", help="pozisyon büyüklüğü ve likidasyon hesabı")
    risk.add_argument("--equity", type=float, required=True, help="hesap özsermayesi")
    risk.add_argument("--risk", type=float, required=True, help="işlem başına risk, yüzde (ör. 0.5)")
    risk.add_argument("--entry", type=float, required=True, help="giriş fiyatı")
    risk.add_argument("--stop", type=float, required=True, help="stop fiyatı")
    risk.add_argument("--leverage", type=float, default=1.0, help="kaldıraç (varsayılan 1)")
    risk.add_argument("--side", choices=["long", "short"], help="yön (verilmezse stop'a göre bulunur)")
    return parser


COMMANDS = {
    "scan": cmd_scan,
    "plan": cmd_plan,
    "execute": cmd_execute,
    "positions": cmd_positions,
    "kill": cmd_kill,
    "stats": cmd_stats,
    "watch": cmd_watch,
    "check": cmd_check,
    "notify-test": cmd_notify_test,
    "telegram-chatid": cmd_telegram_chatid,
    "telegram-bot": cmd_telegram_bot,
    "panel": cmd_panel,
    "risk-calc": cmd_risk_calc,
    "history": cmd_history,
    "analog-backtest": cmd_analog_backtest,
}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        if stream.isatty():
            reconfigure(errors="replace")
        else:
            # Pipes and mintty/Git Bash expect UTF-8, not the Windows ANSI code page.
            reconfigure(encoding="utf-8", errors="replace", line_buffering=True)  # logs stay current
    args = build_parser().parse_args(argv)
    config_path = args.config
    if config_path is None and (Path.cwd() / "config.yaml").is_file():
        config_path = Path.cwd() / "config.yaml"
    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        print(f"Ayar hatası: {exc}", file=sys.stderr)
        return EXIT_REJECTED
    try:
        return COMMANDS[args.command](args, cfg)
    except KeyboardInterrupt:
        print("İptal edildi (Ctrl+C).", file=sys.stderr)
        return 130
    except (BrokerError, ConfigError, JournalError, ValueError) as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return EXIT_ABORTED
    except Exception as exc:  # last resort: a Turkish message instead of a traceback
        print(f"Beklenmeyen hata ({type(exc).__name__}): {exc}", file=sys.stderr)
        return EXIT_ABORTED


if __name__ == "__main__":
    raise SystemExit(main())
