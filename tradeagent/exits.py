"""Staged take-profit ("kademeli kâr alma").

Part of the position is closed early at ``tp1`` (``partial_exit_r`` times the
stop distance), the rest keeps the ticket's own target. Once ``tp1`` has filled
the stop is moved to the entry plus the round-trip fees, so what is left can
no longer lose money. ``partial_plan`` is pure: the brokers and the CLI call it
with the venue's rounding and minimum.

Tickets with a trailing stop (``trail_pct``, the analog strategy) never get a staged
take-profit: their profit is protected by the trailing leg instead, which keeps the
legs simple (stop + target + trailing stop, each for the whole quantity).
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from tradeagent.models import OrderTicket

# Trailing stop callback limits in percent (Binance USDⓈ-M TRAILING_STOP_MARKET callbackRate).
TRAIL_PCT_RANGE = (0.1, 10.0)


class PartialSettings(Protocol):
    """The ``execution`` settings the planner reads (``config.ExecutionConfig``)."""

    partial_exit_pct: float
    partial_exit_r: float
    breakeven_after_partial: bool


@dataclass(frozen=True, slots=True)
class PartialPlan:
    """Close ``qty1`` at ``tp1_price``, ``qty2`` at the ticket's target; afterwards the stop goes to
    ``breakeven_price`` when ``move_stop``. ``pct`` and ``r`` are the settings the plan was made with."""

    tp1_price: float
    qty1: float
    qty2: float
    breakeven_price: float
    pct: float = 0.0
    r: float = 0.0
    move_stop: bool = True


def trail_problem(ticket: OrderTicket) -> str | None:
    """Why the ticket's trailing stop cannot be placed (Turkish), ``None`` when it is fine or absent."""
    if ticket.trail_pct is None:
        return None
    low, high = TRAIL_PCT_RANGE
    if not low <= float(ticket.trail_pct) <= high:
        return f"İz süren stop oranı %{low:g} ile %{high:g} arasında olmalı (bilet %{ticket.trail_pct:g})."
    activation = ticket.trail_activation
    if activation is None or not activation > 0 or (activation - ticket.entry) * ticket.side.sign <= 0:
        return "İz süren stopun başlama fiyatı girişin kâr tarafında olmalı."
    return None


def breakeven_price(ticket: OrderTicket, fee_rate: float) -> float:
    """The entry moved by the round-trip fees in the profit direction."""
    return ticket.entry * (1.0 + ticket.side.sign * 2.0 * fee_rate)


def partial_plan(
    ticket: OrderTicket,
    settings: PartialSettings,
    normalize_qty: Callable[[float], float],
    min_qty: float,
    fee_rate: float,
) -> PartialPlan | None:
    """The staged exit for ``ticket``, or ``None`` when a single take-profit is used.

    ``None`` when the feature is off, the ticket has a trailing stop, no stop or no target, ``tp1``
    would not lie strictly between the entry and the target, or either part is below the venue minimum.
    """
    if ticket.trail_pct is not None:
        return None
    pct = float(settings.partial_exit_pct)
    target, stop = ticket.take_profit, ticket.stop
    if pct <= 0 or stop is None or target is None or ticket.qty <= 0:
        return None
    sign = ticket.side.sign
    tp1 = ticket.entry + sign * float(settings.partial_exit_r) * abs(ticket.entry - stop)
    if not ((tp1 - ticket.entry) * sign > 0 and (target - tp1) * sign > 0):
        return None
    qty1 = normalize_qty(ticket.qty * pct / 100.0)
    # round() drops float noise (1.235 - 0.617 = 0.6179999...) before the venue truncates the rest.
    qty2 = normalize_qty(round(ticket.qty - qty1, 12))
    floor = max(float(min_qty), 0.0)
    if qty1 <= 0 or qty2 <= 0 or qty1 < floor or qty2 < floor:
        return None
    return PartialPlan(
        tp1_price=tp1, qty1=qty1, qty2=qty2, breakeven_price=breakeven_price(ticket, fee_rate),
        pct=pct, r=float(settings.partial_exit_r), move_stop=bool(settings.breakeven_after_partial),
    )


def plan_for_ticket(ticket: OrderTicket, cfg: Any, broker: Any | None) -> PartialPlan | None:
    """The plan a broker built from ``cfg`` would use for ``ticket`` (for charts, previews and alerts).

    A broker that plans its own legs (``partial_plan(ticket)``, the live crypto broker: tp1 rounded
    to the tick) is asked directly. Without a broker the quantities are not rounded. Never raises:
    a venue problem means no plan.
    """
    try:
        if broker is None:
            return partial_plan(ticket, cfg.execution, lambda qty: qty, 0.0, ticket.fee_rate)
        own = getattr(broker, "partial_plan", None)
        if own is not None:
            return own(ticket)
        minimum = getattr(broker, "min_qty", None)
        return partial_plan(
            ticket,
            cfg.execution,
            lambda qty: broker.normalize_qty(ticket.symbol, qty),
            minimum(ticket.symbol) if minimum is not None else 0.0,
            ticket.fee_rate,
        )
    except Exception:  # display helper: a venue outage must not break a preview or an alert
        return None
