"""Live crypto broker: Binance USDⓈ-M futures via ccxt (``binanceusdm`` only).

Why only binanceusdm: a spot stop-sell needs the coins already, so no spot
venue reachable through ccxt's unified API can protect an unfilled limit
entry with an exchange-side stop. Every other exchange id is refused here,
explicitly, not through ccxt ``has`` flags.

API keys come only from ``BINANCEUSDM_API_KEY`` / ``BINANCEUSDM_API_SECRET``.
They are handed to ccxt and never stored on this object, logged or printed.

Bracket order of operations (verified against the installed ccxt 4.5.93):

1. Refuse hedge (dual-side) mode and any existing position or order on the
   symbol (one ticket per symbol).
2. Isolated margin and the ticket's leverage.
3. Protective stop: STOP_MARKET, ``reduceOnly`` with the ticket's quantity, then
   the take-profit the same way. With a staged take-profit (``partial_exit``,
   see ``tradeagent.exits``) a reduce-only ``tp1`` leg for part of the quantity
   comes first and the final take-profit covers the rest. All exist BEFORE the
   entry, so a filled entry is never unprotected; reduce-only means they can only
   shrink the position, never open or flip one. (``closePosition`` legs are
   refused by Binance while no position exists, error -4509; reduce-only legs
   are accepted, verified on Demo Trading on 2026-11-25.)
   A ticket with a trailing stop (``trail_pct``, the analog strategy) gets no ``tp1``;
   instead a reduce-only ``TRAILING_STOP_MARKET`` leg for the whole quantity comes after
   the take-profit (ccxt 4.5.93: ``create_order(..., 'market', ..., params={'trailingPercent':
   callback %, 'trailingTriggerPrice': activation, 'reduceOnly': True})`` becomes Binance's
   algo order with ``callbackRate`` and ``activatePrice``). The fixed stop stays in place.
4. The limit entry.

Every leg carries a deterministic client order id (``<ticket>-s/-t1/-t/-tr/-e``). A
network error or timeout is resolved by looking the order up by that id;
a state that still cannot be verified raises ``OrderStateUnknown`` and the
protective legs are left in place. A definitive rejection cancels the legs
already placed (conditional legs through the algo endpoint) and the error
says exactly what could and could not be cancelled.
"""

import os
import time
from dataclasses import replace
from datetime import UTC, datetime
from collections.abc import Callable, Iterable, Mapping
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any

import ccxt
import pandas as pd

from tradeagent.brokers.base import (
    Balance,
    Broker,
    BrokerError,
    IncomeEvent,
    OrderResult,
    OrderStateUnknown,
    Position,
    TicketResult,
)
from tradeagent.brokers.data import fetch_ccxt
from tradeagent.exits import PartialPlan, PartialSettings, breakeven_price, partial_plan, trail_problem
from tradeagent.models import OrderTicket, Side
from tradeagent.risk import is_positive

LIVE_CRYPTO_EXCHANGE = "binanceusdm"
_LEG_SUFFIX = {"stop": "s", "take_profit": "t", "tp1": "t1", "trail": "tr", "entry": "e"}
_CONDITIONAL_ROLES = ("stop", "take_profit", "tp1", "trail")
_OPEN_STATUSES = ("open", "new", "partially_filled")
# Binance income types that are P&L; transfers, deposits and bonuses are not.
_INCOME_KINDS = {"REALIZED_PNL": "realized", "COMMISSION": "fee", "FUNDING_FEE": "funding"}
_SETTLE_ASSET = "USDT"


def _income_key(raw: dict[str, Any]) -> tuple:
    """Identity of one income row: the venue's line id, or its content when the id is missing."""
    if raw.get("tranId") not in (None, ""):
        return ("tran", str(raw["tranId"]), raw.get("incomeType"), raw.get("symbol"))
    return ("row", raw.get("time"), raw.get("symbol"), raw.get("incomeType"), raw.get("income"), raw.get("tradeId"))

_GONE_STATUSES = ("canceled", "cancelled", "expired", "rejected")


def api_key_names(exchange_id: str) -> tuple[str, str]:
    """Environment variable names that hold the key pair for ``exchange_id``."""
    prefix = exchange_id.upper()
    return f"{prefix}_API_KEY", f"{prefix}_API_SECRET"


def client_order_ids(ticket_id: str) -> dict[str, str]:
    """Deterministic client order id per bracket leg (Binance allows [A-Za-z0-9._:/-], <= 36 chars)."""
    return {role: f"{ticket_id}-{suffix}" for role, suffix in _LEG_SUFFIX.items()}


def _leg_ids(ticket: OrderTicket) -> dict[str, str]:
    """The legs a ticket can have on the venue: the trailing leg only on tickets with a trailing stop."""
    ids = client_order_ids(ticket.id)
    if ticket.trail_pct is None:
        del ids["trail"]
    return ids


def _position_leverage(raw: dict[str, Any]) -> float | None:
    """Binance's position endpoint may omit leverage; notional / initial margin gives it."""
    if raw.get("leverage") is not None:
        return float(raw["leverage"])
    notional, margin = raw.get("notional"), raw.get("initialMargin")
    if notional and margin and float(margin) > 0:
        return round(abs(float(notional)) / float(margin), 1)
    return None


def _role_of(order: dict[str, Any]) -> str:
    client_id = str(order.get("clientOrderId") or "")
    for role, suffix in _LEG_SUFFIX.items():
        if client_id.endswith(f"-{suffix}"):
            return role
    kind = str(order.get("type") or "").lower()
    if "trailing" in kind:
        return "trail"
    if order.get("stopLossPrice") is not None or "stop" in kind:
        return "stop"
    if order.get("takeProfitPrice") is not None or "take_profit" in kind:
        return "take_profit"
    return "entry"


def _order_price(order: dict[str, Any]) -> float | None:
    for key in ("price", "stopLossPrice", "takeProfitPrice", "triggerPrice", "stopPrice"):
        value = order.get(key)
        if value is not None:
            return float(value)
    return None


def _to_tick(value: float, tick: float, rounding: str) -> float:
    step = Decimal(repr(tick))
    return float((Decimal(repr(value)) / step).to_integral_value(rounding=rounding) * step)


class _LegRejected(Exception):
    """A leg was definitively not placed (the venue rejected it or it is verifiably absent)."""


class CcxtBroker(Broker):
    _INCOME_PAGE = 1000  # Binance's maximum rows per income request
    _INCOME_MAX_PAGES = 50

    def __init__(
        self,
        exchange_id: str,
        *,
        testnet: bool,
        allowlist: Iterable[str] = (),
        env: Mapping[str, str] | None = None,
        partial_exit: PartialSettings | None = None,
    ) -> None:
        if exchange_id != LIVE_CRYPTO_EXCHANGE:
            raise BrokerError(
                f"Canlı kripto emri yalnızca {LIVE_CRYPTO_EXCHANGE} (Binance USDⓈ-M futures) ile destekleniyor; "
                f"'{exchange_id}' için canlı emir yok. Spot piyasada dolmamış bir girişi borsa tarafında stop ile "
                "korumak mümkün değil. Spot sembolleri paper ile kullanın."
            )
        source = os.environ if env is None else env
        key_var, secret_var = api_key_names(exchange_id)
        if not source.get(key_var) or not source.get(secret_var):
            raise BrokerError(
                f"API anahtarı bulunamadı: {key_var} ve {secret_var} ortam değişkenlerini (veya .env) tanımlayın."
            )
        self._exchange = ccxt.binanceusdm(
            {
                "apiKey": source[key_var],
                "secret": source[secret_var],
                "enableRateLimit": True,
                # Signed requests carry a timestamp; compensate for a drifting PC clock (Binance error -1021).
                "options": {
                    "warnOnFetchOpenOrdersWithoutSymbol": False,
                    "adjustForTimeDifference": True,
                    "recvWindow": 10_000,
                },
            }
        )
        self.name = f"ccxt:{exchange_id}"
        self.is_demo = bool(testnet)
        if testnet:
            # ccxt 4.5.x rejects private calls on the deprecated futures testnet; demo trading replaces it.
            self._exchange.enable_demo_trading(True)
            self.environment = "demo trading (Binance futures test ortamı)"
        else:
            self.environment = "CANLI (gerçek para)"
        self._allowlist = tuple(s for s in allowlist if "/" in s)
        self._markets_loaded = False

        self._partial_exit = partial_exit

    def __repr__(self) -> str:
        return f"CcxtBroker(name={self.name!r}, environment={self.environment!r})"

    # --- markets ---------------------------------------------------------------------------------

    def _market(self, symbol: str) -> dict[str, Any]:
        if not self._markets_loaded:
            self._exchange.load_markets()
            self._markets_loaded = True
        try:
            market = self._exchange.market(symbol)
        except ccxt.BadSymbol as exc:
            raise BrokerError(f"{self._exchange.id} borsasında {symbol} piyasası yok (ör. BTC/USDT:USDT).") from exc
        if not (market.get("contract") and market.get("linear")):
            raise BrokerError(f"{symbol} lineer USDⓈ-M futures piyasası değil; BTC/USDT:USDT biçimini kullanın.")
        return market

    def has_market(self, symbol: str) -> bool:
        """Whether this account can trade ``symbol`` (the demo venue lists fewer pairs than the live one)."""
        try:
            self._market(symbol)
        except BrokerError:
            return False
        return True

    def market_type(self, symbol: str, configured: str) -> str:
        self._market(symbol)
        return "futures"

    def normalize_qty(self, symbol: str, qty: float) -> float:
        self._market(symbol)
        try:
            return float(self._exchange.amount_to_precision(symbol, qty))
        except ccxt.InvalidOrder:
            return 0.0

    def normalize_prices(
        self, symbol: str, side: Side, entry: float, stop: float, targets: list[float]
    ) -> tuple[float, float, list[float]]:
        precision = self._market(symbol).get("precision", {}).get("price")
        if precision is None:
            return entry, stop, list(targets)
        tick = precision if self._exchange.precisionMode == ccxt.TICK_SIZE else 10.0 ** -precision
        if not tick > 0:  # some listings state a tick of 0 (Binance demo: ELSA); nothing to round to
            return entry, stop, list(targets)
        toward_entry_from_below = ROUND_CEILING  # long stop / short target
        toward_entry_from_above = ROUND_FLOOR  # long target / short stop
        long = side is Side.LONG
        return (
            _to_tick(entry, tick, ROUND_HALF_UP),
            _to_tick(stop, tick, toward_entry_from_below if long else toward_entry_from_above),
            [_to_tick(t, tick, toward_entry_from_above if long else toward_entry_from_below) for t in targets],
        )

    def min_qty(self, symbol: str) -> float:
        """The venue's smallest order quantity for ``symbol`` (0 when it states none)."""
        minimum = ((self._market(symbol).get("limits") or {}).get("amount") or {}).get("min")
        return float(minimum) if minimum is not None else 0.0

    def partial_plan(self, ticket: OrderTicket) -> PartialPlan | None:
        """The staged take-profit this broker places for ``ticket`` (``None``: a single take-profit).

        ``tp1`` is rounded to the tick toward the entry, like every target.
        """
        if self._partial_exit is None:
            return None
        symbol = ticket.symbol
        plan = partial_plan(
            ticket, self._partial_exit, lambda qty: self.normalize_qty(symbol, qty), self.min_qty(symbol),
            ticket.fee_rate,
        )
        if plan is None:
            return None
        _, _, (tp1,) = self.normalize_prices(symbol, ticket.side, ticket.entry, ticket.stop or 0.0, [plan.tp1_price])
        sign, target = ticket.side.sign, ticket.take_profit or 0.0
        if not ((tp1 - ticket.entry) * sign > 0 and (target - tp1) * sign > 0):
            return None
        return replace(plan, tp1_price=tp1)

    def venue_problems(self, ticket: OrderTicket) -> list[str]:
        limits = self._market(ticket.symbol).get("limits", {})
        problems = []
        min_amount = (limits.get("amount") or {}).get("min")
        min_cost = (limits.get("cost") or {}).get("min")
        if min_amount is not None and ticket.qty < float(min_amount):
            problems.append(f"Miktar {ticket.qty} borsanın en düşük miktarının ({min_amount}) altında.")
        if min_cost is not None and ticket.qty * ticket.entry < float(min_cost):
            problems.append(f"Pozisyon değeri borsanın en düşük emir tutarının ({min_cost}) altında.")
        if self._has_exposure(ticket.symbol):
            problems.append(
                f"{ticket.symbol} için zaten açık pozisyon veya emir var; aynı sembolde aynı anda tek bilet çalışır."
            )
        return problems

    def _is_hedge_mode(self, symbol: str | None = None) -> bool:
        mode = self._exchange.fetch_position_mode(symbol)
        return bool(mode.get("hedged"))

    # --- reads -----------------------------------------------------------------------------------

    def get_price(self, symbol: str) -> float:
        last = self._exchange.fetch_ticker(symbol).get("last")
        if last is None:
            raise BrokerError(f"{symbol} için son fiyat alınamadı.")
        return float(last)

    def get_ohlcv(self, symbol: str, timeframe: str, limit: int = 500) -> pd.DataFrame:
        return fetch_ccxt(self._exchange, symbol, timeframe, limit)

    def get_balance(self) -> Balance:
        balance = self._exchange.fetch_balance()
        total, free = balance.get("total") or {}, balance.get("free") or {}
        return Balance(equity=float(total.get("USDT") or 0.0), free=float(free.get("USDT") or 0.0), currency="USDT")

    def get_positions(self) -> list[Position]:
        positions = []
        for raw in self._exchange.fetch_positions():
            contracts = float(raw.get("contracts") or 0.0)
            if contracts == 0:
                continue
            positions.append(
                Position(
                    symbol=raw["symbol"],
                    side=Side.LONG if raw.get("side") == "long" else Side.SHORT,
                    qty=contracts * float(raw.get("contractSize") or 1.0),
                    entry_price=float(raw["entryPrice"]) if raw.get("entryPrice") is not None else None,
                    unrealized_pnl=float(raw["unrealizedPnl"]) if raw.get("unrealizedPnl") is not None else None,
                    leverage=_position_leverage(raw),
                    liquidation=float(raw["liquidationPrice"]) if raw.get("liquidationPrice") else None,
                    mark_price=float(raw["markPrice"]) if raw.get("markPrice") is not None else None,
                )
            )
        return positions

    def _position(self, symbol: str) -> Position:
        for position in self.get_positions():
            if position.symbol == symbol:
                return position
        raise BrokerError(f"{symbol} için açık pozisyon yok.")

    def close_position(self, symbol: str, fraction: float) -> OrderResult:
        """Reduce-only market close of ``fraction`` (0-1] of the position; a full close also
        cancels the symbol's leftover orders once the position is flat."""
        if not 0 < fraction <= 1:
            raise BrokerError("Kapatılacak oran 0 ile 1 arasında olmalı.")
        position = self._position(symbol)
        qty = position.qty if fraction >= 1 else self.normalize_qty(symbol, position.qty * fraction)
        if qty <= 0:
            raise BrokerError("Kapatılacak miktar borsanın en küçük miktarının altında.")
        side = position.side.exit_action
        params = {"positionSide": position.side.value.upper()} if self._is_hedge_mode(symbol) else {"reduceOnly": True}
        try:
            raw = self._exchange.create_order(symbol, "market", side, qty, None, params)
        except ccxt.BaseError as exc:
            raise BrokerError(f"{symbol} kapatılamadı: {exc}") from exc
        if fraction >= 1 and not any(p.symbol == symbol for p in self.get_positions()):
            self.cancel_orders(symbol)
        return OrderResult(
            id=str(raw.get("id")), symbol=symbol, side=side, role="close", type="market", qty=qty, price=None,
            status=str(raw.get("status") or "open"),
        )

    def set_protection(self, symbol: str, *, stop: float | None, take_profit: float | None) -> list[OrderResult]:
        """Put a reduce-only stop and/or take-profit on an open position. The new legs are placed
        before the old ones of the same role are cancelled, so the position is never unprotected.

        The stop covers the whole position. A still-open ``tp1`` leg of a staged take-profit is
        kept, and the new take-profit covers only what ``tp1`` will not close."""
        position = self._position(symbol)
        if stop is None and take_profit is None:
            raise BrokerError("Stop ya da hedeften en az biri gerekli.")
        reference = position.mark_price or self.get_price(symbol)
        sign = position.side.sign
        if stop is not None and (reference - stop) * sign <= 0:
            raise BrokerError(f"Stop ({stop}) güncel fiyatın ({reference}) {'altında' if sign > 0 else 'üstünde'} olmalı.")
        if take_profit is not None and (take_profit - reference) * sign <= 0:
            raise BrokerError(f"Hedef ({take_profit}) güncel fiyatın ({reference}) {'üstünde' if sign > 0 else 'altında'} olmalı.")
        exit_side = position.side.exit_action
        stamp = f"p{int(time.time() * 1000) % 10**12}"
        open_orders = self._raw_open_orders(symbol)
        target_qty = position.qty
        if take_profit is not None:
            tp1_qty = sum(float(raw.get("amount") or 0.0) for raw, _ in open_orders if _role_of(raw) == "tp1")
            rest = self.normalize_qty(symbol, round(position.qty - tp1_qty, 12)) if tp1_qty else 0.0
            if 0 < rest < position.qty:
                target_qty = rest
        placed: list[tuple[str, dict[str, Any], float]] = []
        for role, level, key, qty in (
            ("stop", stop, "stopLossPrice", position.qty),
            ("take_profit", take_profit, "takeProfitPrice", target_qty),
        ):
            if level is None:
                continue
            params = {key: level, "reduceOnly": True, "clientOrderId": f"{stamp}-{_LEG_SUFFIX[role]}"}
            try:
                raw = self._exchange.create_order(symbol, "market", exit_side, qty, None, params)
            except ccxt.BaseError as exc:
                raise BrokerError(f"{role} konamadı ({exc}); eski koruma yerinde bırakıldı.") from exc
            placed.append((role, raw, qty))
        new_ids = {str(raw.get("id")) for _, raw, _ in placed}
        roles = {role for role, _, _ in placed}
        for raw, conditional in open_orders:
            if not conditional or str(raw.get("id")) in new_ids:
                continue
            if _role_of(raw) in roles:
                self._cancel_leg(symbol, _role_of(raw), raw)
        return [
            OrderResult(id=str(raw.get("clientOrderId") or raw.get("id")), symbol=symbol, side=exit_side, role=role,
                        type="market", qty=qty, price=raw.get("stopPrice") or raw.get("triggerPrice"),
                        status=str(raw.get("status") or "open"), note="reduce-only")
            for role, raw, qty in placed
        ]

    def cancel_orphans(self, busy: Callable[[], Iterable[str]] = tuple) -> list[str]:
        """Cancel reduce-only orders left on symbols that hold no position and no pending entry.

        ``busy`` names symbols whose ticket is being sent (its protective legs go out before the entry).
        It is asked after the orders are listed, and positions are read after that too: a leg seen here
        was placed after its ticket's claim, and an entry that fills meanwhile shows up as a position."""
        by_symbol: dict[str, list[dict[str, Any]]] = {}
        for raw, _ in self._raw_open_orders(None):
            if raw.get("symbol"):
                by_symbol.setdefault(str(raw["symbol"]), []).append(raw)
        if not by_symbol:
            return []
        skip = set(busy()) | {p.symbol for p in self.get_positions()}
        cleaned = []
        for symbol, orders in sorted(by_symbol.items()):
            if symbol in skip:
                continue
            if all(raw.get("reduceOnly") or raw.get("closePosition") for raw in orders):
                self.cancel_orders(symbol)
                cleaned.append(symbol)
        return cleaned

    def _raw_open_orders(self, symbol: str | None) -> list[tuple[dict[str, Any], bool]]:
        """(order, is_conditional) for regular and conditional (algo) orders."""
        orders = []
        for conditional in (False, True):
            params = {"trigger": True} if conditional else {}
            orders.extend((raw, conditional) for raw in self._exchange.fetch_open_orders(symbol, None, None, params))
        return orders

    def get_open_orders(self, symbol: str | None = None) -> list[OrderResult]:
        return [
            OrderResult(
                id=str(raw.get("clientOrderId") or raw["id"]),
                symbol=raw.get("symbol") or symbol or "",
                side=raw.get("side") or "",
                role=_role_of(raw),
                type=raw.get("type") or "",
                qty=float(raw.get("amount") or 0.0),
                price=_order_price(raw),
                status=raw.get("status") or "open",
            )
            for raw, _ in self._raw_open_orders(symbol)
        ]

    # --- order helpers ---------------------------------------------------------------------------

    def _lookup(self, symbol: str, client_id: str, conditional: bool) -> dict[str, Any] | None:
        """The order with ``client_id``, ``None`` if the venue says it does not exist.

        Raises ``OrderStateUnknown`` when the lookup itself fails.
        """
        params: dict[str, Any] = {"clientOrderId": client_id}
        if conditional:
            params["trigger"] = True
        try:
            return self._exchange.fetch_order(None, symbol, params)
        except ccxt.OrderNotFound:
            return None
        except ccxt.BaseError as exc:
            raise OrderStateUnknown(
                f"{client_id} kimlikli emrin durumu doğrulanamadı ({exc}). Borsada elle kontrol edin; "
                "bilet açık risk olarak sayılmaya devam ediyor."
            ) from exc

    def _submit(self, symbol: str, role: str, client_id: str, send: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        conditional = role in _CONDITIONAL_ROLES
        try:
            return send()
        except ccxt.NetworkError as exc:  # timeouts included: the order may or may not exist
            found = self._lookup(symbol, client_id, conditional)
            if found is None:
                raise _LegRejected(f"{role} gönderilemedi (ağ hatası, borsada kaydı yok: {exc})") from exc
            return found
        except ccxt.BaseError as exc:
            raise _LegRejected(f"{role} reddedildi: {exc}") from exc

    def _cancel_leg(self, symbol: str, role: str, raw: dict[str, Any]) -> bool:
        params: dict[str, Any] = {"trigger": True} if role in _CONDITIONAL_ROLES else {}
        try:
            self._exchange.cancel_order(raw.get("id"), symbol, params)
            return True
        except ccxt.OrderNotFound:
            return True  # already gone
        except ccxt.BaseError:
            return False

    def _rollback(self, symbol: str, placed: list[tuple[str, dict[str, Any]]], reason: str) -> None:
        failed = [role for role, raw in placed if not self._cancel_leg(symbol, role, raw)]
        if failed:
            raise OrderStateUnknown(
                f"{reason}. Önceden gönderilen {', '.join(failed)} emri iptal EDİLEMEDİ; borsada elle iptal edin."
            )
        if placed:
            raise BrokerError(
                f"{reason}. Önceden gönderilen {', '.join(r for r, _ in placed)} emri borsa tarafından iptal edildi."
            )
        raise BrokerError(f"{reason}. Hiçbir emir gönderilmedi.")

    def _has_exposure(self, symbol: str) -> bool:
        return any(p.symbol == symbol for p in self.get_positions()) or bool(self._raw_open_orders(symbol))

    # --- orders ------------------------------------------------------------------------------------

    def place_bracket(self, ticket: OrderTicket) -> list[OrderResult]:
        exchange, symbol = self._exchange, ticket.symbol
        stop, take_profit = ticket.stop, ticket.take_profit
        if stop is None or not is_positive(stop) or take_profit is None or not is_positive(take_profit):
            raise BrokerError("Stop ve hedef (take-profit) olmadan emir gönderilmez.")
        sign = ticket.side.sign
        if (ticket.entry - stop) * sign <= 0 or (take_profit - ticket.entry) * sign <= 0:
            raise BrokerError("Stop veya hedef yanlış tarafta; emir gönderilmedi.")
        problem = trail_problem(ticket)
        if problem is not None:
            raise BrokerError(f"{problem} Emir gönderilmedi.")
        if not float(ticket.leverage).is_integer():
            raise BrokerError(f"Kaldıraç tam sayı olmalı (bilet {ticket.leverage}x); emir gönderilmedi.")
        self._market(symbol)
        qty = self.normalize_qty(symbol, ticket.qty)
        if qty <= 0 or qty != ticket.qty:
            raise BrokerError(f"Miktar borsa hassasiyetiyle uyuşmuyor ({ticket.qty} -> {qty}); emir gönderilmedi.")
        if self._is_hedge_mode(symbol):
            raise BrokerError("Hesap hedge (çift yönlü) modunda; yalnızca tek yönlü (one-way) mod desteklenir.")
        if self._has_exposure(symbol):
            raise BrokerError(
                f"{symbol} için zaten açık pozisyon veya emir var. Koruyucu emirler tüm pozisyonu kapattığından "
                "aynı sembolde aynı anda tek bilet çalışır; emir gönderilmedi."
            )
        try:
            exchange.set_margin_mode("isolated", symbol)
        except ccxt.MarginModeAlreadySet:
            pass
        except ccxt.BaseError as exc:
            raise BrokerError(f"İzole marjin ayarlanamadı ({exc}); emir gönderilmedi.") from exc
        try:
            exchange.set_leverage(int(ticket.leverage), symbol)
        except ccxt.BaseError as exc:
            # -4028: above this symbol's maximum. A lower leverage keeps the same risk (size is set by the
            # stop) and only moves the liquidation further away, so retry once at the symbol's maximum.
            if "-4028" not in str(exc):
                raise BrokerError(f"Kaldıraç ayarlanamadı ({exc}); emir gönderilmedi.") from exc
            try:
                tiers = exchange.fetch_market_leverage_tiers(symbol)
                maximum = int(max(float(t.get("maxLeverage") or 0) for t in tiers))
                if not 1 <= maximum < int(ticket.leverage):
                    raise BrokerError(f"Kaldıraç ayarlanamadı ({exc}); emir gönderilmedi.") from exc
                exchange.set_leverage(maximum, symbol)
            except ccxt.BaseError as retry_exc:
                raise BrokerError(f"Kaldıraç ayarlanamadı ({retry_exc}); emir gönderilmedi.") from retry_exc

        ids = client_order_ids(ticket.id)
        entry_side, exit_side = ticket.side.entry_action, ticket.side.exit_action
        plan = self.partial_plan(ticket)
        quantities = {"stop": qty, "entry": qty, "take_profit": plan.qty2 if plan else qty}
        prices = {"stop": stop, "take_profit": take_profit, "entry": ticket.entry}
        if plan is not None:
            quantities["tp1"], prices["tp1"] = plan.qty1, plan.tp1_price
        trailing = ticket.trail_pct is not None
        callback = 0.0
        if trailing:
            # rounded to the tick toward the entry, like a target; the callback to Binance's 0.1 % step
            _, _, (activation,) = self.normalize_prices(
                symbol, ticket.side, ticket.entry, stop, [float(ticket.trail_activation or 0.0)]
            )
            quantities["trail"], prices["trail"] = qty, activation
            callback = round(float(ticket.trail_pct), 1)

        def exit_leg(role: str, key: str) -> tuple[str, Callable[[], dict[str, Any]]]:
            return role, lambda: exchange.create_order(
                symbol, "market", exit_side, quantities[role], None,
                {key: prices[role], "reduceOnly": True, "clientOrderId": ids[role]},
            )

        sends: list[tuple[str, Callable[[], dict[str, Any]]]] = [
            exit_leg("stop", "stopLossPrice"),
            *([exit_leg("tp1", "takeProfitPrice")] if plan is not None else []),
            exit_leg("take_profit", "takeProfitPrice"),
            *([(
                "trail",
                lambda: exchange.create_order(
                    symbol, "market", exit_side, quantities["trail"], None,
                    {"trailingPercent": callback, "trailingTriggerPrice": prices["trail"], "reduceOnly": True,
                     "clientOrderId": ids["trail"]},
                ),
            )] if trailing else []),
            (
                "entry",
                lambda: exchange.create_order(
                    symbol, "limit", entry_side, qty, ticket.entry, {"clientOrderId": ids["entry"]}
                ),
            ),
        ]
        placed: list[tuple[str, dict[str, Any]]] = []
        attempted: list[str] = []
        try:
            for role, send in sends:
                attempted.append(role)
                placed.append((role, self._submit(symbol, role, ids[role], send)))
        except _LegRejected as exc:
            self._rollback(symbol, placed, str(exc))
        except OrderStateUnknown:
            raise  # protective legs already placed stay in place
        except BaseException:
            # Ctrl+C or an unexpected error: without an entry the protective legs are removed;
            # once the entry request went out the entry may exist, so the legs stay.
            if "entry" not in attempted:
                for role, raw in placed:
                    self._cancel_leg(symbol, role, raw)
            raise
        types = {
            "stop": "stop_market", "tp1": "take_profit_market", "take_profit": "take_profit_market",
            "trail": "trailing_stop_market", "entry": "limit",
        }
        by_role = dict(placed)
        return [
            OrderResult(
                id=ids[role],
                symbol=symbol,
                side=entry_side if role == "entry" else exit_side,
                role=role,
                type=types[role],
                qty=quantities[role],
                price=prices[role],
                status=str(by_role[role].get("status") or "open"),
                note="reduce-only" if role != "entry" else "",
            )
            for role in ("entry", "stop", "tp1", "take_profit", "trail")
            if role in by_role
        ]

    def reconcile_ticket(self, ticket: OrderTicket) -> str:
        """``open`` while the ticket has a position or a protected working entry; otherwise its
        leftover legs are cancelled and ``closed`` is returned."""
        if any(p.symbol == ticket.symbol for p in self.get_positions()):
            return "open"
        ids = _leg_ids(ticket)
        legs = {role: self._lookup(ticket.symbol, cid, role in _CONDITIONAL_ROLES) for role, cid in ids.items()}

        def working(role: str) -> bool:
            raw = legs[role]
            return raw is not None and str(raw.get("status")) in _OPEN_STATUSES

        if working("entry") and working("stop"):
            return "open"
        leftovers = [(role, raw) for role, raw in legs.items() if raw is not None and working(role)]
        failed = [role for role, raw in leftovers if not self._cancel_leg(ticket.symbol, role, raw)]
        if failed:
            raise OrderStateUnknown(f"{ticket.id}: artık emirler ({', '.join(failed)}) iptal edilemedi; borsada kontrol edin.")
        return "closed"

    def ticket_result(self, ticket: OrderTicket, since: datetime) -> TicketResult | None:
        """Net result from the account's own fills on the symbol after ``since``.

        One ticket runs per symbol at a time, so the fills from the first entry fill
        until the position is flat again belong to this ticket. Realized P&L is the
        venue's own figure; fees in the settlement currency are subtracted.
        """
        since_ms = int(since.timestamp() * 1000) - 60_000
        trades = self._exchange.fetch_my_trades(ticket.symbol, since_ms, 500)
        trades = sorted((t for t in trades if (t.get("timestamp") or 0) >= since_ms), key=lambda t: t["timestamp"])
        settle = ticket.symbol.split(":", 1)[1] if ":" in ticket.symbol else ticket.symbol.split("/", 1)[1]
        entry_side, exit_side = ticket.side.entry_action, ticket.side.exit_action
        entered = exited = pnl = fees = exit_value = 0.0
        last_exit = None
        for trade in trades:
            qty = float(trade.get("amount") or 0.0)
            if trade.get("side") == entry_side and exited == 0.0:
                entered += qty
            elif trade.get("side") == exit_side and entered > 0.0:
                exited += qty
                exit_value += qty * float(trade.get("price") or 0.0)
                pnl += float((trade.get("info") or {}).get("realizedPnl") or 0.0)
                last_exit = trade
            else:
                continue
            fee = trade.get("fee") or {}
            if str(fee.get("currency") or "").upper() == settle.upper() and fee.get("cost"):
                fees += float(fee["cost"])
            if entered > 0.0 and exited >= entered - 1e-9 * entered:
                break
        if entered == 0.0:
            return TicketResult("unfilled")
        if last_exit is None or exited < entered - 1e-9 * entered:
            return None  # still (partly) open
        exit_price = exit_value / exited
        reason = "close"
        stop, target = ticket.stop, ticket.take_profit
        levels = [(stop, "stop"), (target, "take_profit")]
        judged = exit_price
        if self._tp1_filled(ticket):
            # Staged exit: the last fill tells how the rest ended (target, break-even stop or old stop).
            levels.append((breakeven_price(ticket, ticket.fee_rate), "partial"))
            judged = float(last_exit.get("price") or exit_price)
        candidates = [(abs(judged - level), name) for level, name in levels if level]
        if candidates:
            distance, name = min(candidates)
            if distance <= judged * 0.01:
                reason = name
        if ticket.trail_pct is not None and self._leg_filled(ticket, "trail"):
            reason = "trail"
        closed_at = datetime.fromtimestamp(last_exit["timestamp"] / 1000.0, UTC)
        return TicketResult("closed", pnl=pnl - fees, exit_price=exit_price, exit_reason=reason, closed_at=closed_at)

    def realized_income(self, since: datetime) -> list[IncomeEvent]:
        """Realized P&L, commissions and funding of the whole account (``/fapi/v1/income``).

        Transfers, bonuses and every other income type are not P&L and are left out,
        as are P&L and funding lines in another asset than the settlement currency.
        Commissions paid in another asset (BNB) are converted at its current USDT price
        (approximate) or, without a price, kept in that asset. Pages restart at the last
        row's millisecond, so rows sharing it are never skipped (duplicates are dropped);
        running out of pages raises instead of returning a partial history.
        """
        start = int(since.timestamp() * 1000)
        try:
            if not self._markets_loaded:
                self._exchange.load_markets()
                self._markets_loaded = True
            rows: list[dict[str, Any]] = []
            seen: set[tuple] = set()
            cursor = start
            for _ in range(self._INCOME_MAX_PAGES):
                page = self._exchange.fapiPrivateGetIncome({"startTime": cursor, "limit": self._INCOME_PAGE})
                for raw in page:
                    key = _income_key(raw)
                    if key not in seen:
                        seen.add(key)
                        rows.append(raw)
                if len(page) < self._INCOME_PAGE:
                    break
                last = max(int(r["time"]) for r in page)
                # A full page that ends where it began: the rest of that millisecond is out of reach (more
                # than a page of rows in one ms), so move on rather than ask for the same page forever.
                cursor = last if last > cursor else cursor + 1
            else:
                raise BrokerError(
                    f"Borsanın kâr/zarar geçmişi {self._INCOME_MAX_PAGES * self._INCOME_PAGE} satırı aşıyor; "
                    "eksik toplam kullanılmadı."
                )
            prices: dict[str, float | None] = {}
            events = []
            for raw in rows:
                kind = _INCOME_KINDS.get(str(raw.get("incomeType")))
                asset = str(raw.get("asset"))
                if kind is None or (asset != _SETTLE_ASSET and kind != "fee"):
                    continue
                amount, approx = float(raw["income"]), False
                if asset != _SETTLE_ASSET:
                    if asset not in prices:
                        prices[asset] = self._settle_price(asset)
                    if prices[asset] is not None:
                        amount, approx = amount * prices[asset], True
                market_id = str(raw.get("symbol") or "")
                events.append(
                    IncomeEvent(
                        time=datetime.fromtimestamp(int(raw["time"]) / 1000.0, UTC),
                        symbol=self._exchange.safe_symbol(market_id, None, None, "swap") if market_id else None,
                        kind=kind,
                        amount=amount,
                        trade_id=str(raw["tradeId"]) if raw.get("tradeId") not in (None, "") else None,
                        asset=asset,
                        tran_id=str(raw["tranId"]) if raw.get("tranId") not in (None, "") else None,
                        approx=approx,
                    )
                )
        except ccxt.BaseError as exc:
            raise BrokerError(f"Borsanın kâr/zarar geçmişi okunamadı: {exc}") from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise BrokerError(f"Borsanın kâr/zarar geçmişi anlaşılamadı: {exc}") from exc
        events.sort(key=lambda e: e.time)
        return events

    def _settle_price(self, asset: str) -> float | None:
        """Current price of ``asset`` in the settlement currency, or ``None`` when the venue has none."""
        try:
            last = (self._exchange.fetch_ticker(f"{asset}/{_SETTLE_ASSET}:{_SETTLE_ASSET}") or {}).get("last")
            return float(last) if last else None
        except (ccxt.BaseError, TypeError, ValueError):
            return None

    def _tp1_filled(self, ticket: OrderTicket) -> bool:
        return self._leg_filled(ticket, "tp1")

    def _leg_filled(self, ticket: OrderTicket, role: str) -> bool:
        try:
            return self._filled(ticket, role) is not None
        except BrokerError:  # bookkeeping only: without the leg the plain reason is used
            return False

    def partial_fill(self, ticket: OrderTicket) -> tuple[float, float] | None:
        """(quantity, average price) of the ticket's ``tp1`` leg once it has triggered and filled;
        ``None`` while it is working, was cancelled or never existed. Raises ``OrderStateUnknown``
        when the venue cannot be asked."""
        return self._filled(ticket, "tp1")

    def _filled(self, ticket: OrderTicket, role: str) -> tuple[float, float] | None:
        """(quantity, average price) of a triggered reduce-only leg (``tp1`` or ``trail``).

        A triggered leg can execute nothing (no position yet, already reduced, a reduce-only
        reject): only the executed quantity counts. When the venue states none, the leg counts
        only if the position has shrunk by its amount."""
        raw = self._lookup(ticket.symbol, client_order_ids(ticket.id)[role], True)
        if raw is None:
            return None
        status = str(raw.get("status") or "").lower()
        if status in _OPEN_STATUSES or status in _GONE_STATUSES:
            return None
        if raw.get("filled") is not None:
            qty = float(raw["filled"])
        else:
            qty = float(raw.get("amount") or 0.0)
            held = [p.qty for p in self.get_positions() if p.symbol == ticket.symbol]
            if not held or ticket.qty - held[0] < qty - 1e-9 * ticket.qty:
                return None
        if qty <= 0:
            return None
        keys = ("average", "price", "takeProfitPrice", "triggerPrice", "stopPrice")
        price = next((raw[key] for key in keys if raw.get(key)), None)
        return qty, float(price) if price is not None else float(ticket.entry)

    def cancel_entry(self, ticket: OrderTicket) -> str | None:
        """Cancel an unfilled entry; then drop its legs, unless a position exists (it filled meanwhile)."""
        ids = client_order_ids(ticket.id)
        entry = self._lookup(ticket.symbol, ids["entry"], False)
        if entry is not None:
            status = str(entry.get("status"))
            if status == "closed":
                return "filled"
            if status in _OPEN_STATUSES and not self._cancel_leg(ticket.symbol, "entry", entry):
                raise OrderStateUnknown(f"{ticket.id}: giriş emri iptal edilemedi; borsada kontrol edin.")
        return "filled" if self.reconcile_ticket(ticket) == "open" else "canceled"

    def cancel_orders(self, symbol: str) -> int:
        exchange = self._exchange
        cancelled = 0
        for conditional in (False, True):
            params = {"trigger": True} if conditional else {}
            open_orders = exchange.fetch_open_orders(symbol, None, None, params)
            if open_orders:
                exchange.cancel_all_orders(symbol, params)
                cancelled += len(open_orders)
        return cancelled

    def cancel_all(self) -> int:
        symbols = sorted({str(raw.get("symbol")) for raw, _ in self._raw_open_orders(None) if raw.get("symbol")})
        return sum(self.cancel_orders(symbol) for symbol in symbols)

    def close_all(self) -> list[OrderResult]:
        hedged = self._is_hedge_mode()
        results: list[OrderResult] = []
        for position in self.get_positions():
            side = position.side.exit_action
            params = {"positionSide": position.side.value.upper()} if hedged else {"reduceOnly": True}
            try:
                raw = self._exchange.create_order(position.symbol, "market", side, position.qty, None, params)
                results.append(
                    OrderResult(
                        id=str(raw.get("id")), symbol=position.symbol, side=side, role="close", type="market",
                        qty=position.qty, price=None, status=str(raw.get("status") or "open"),
                    )
                )
            except ccxt.BaseError as exc:
                results.append(
                    OrderResult(
                        id=f"failed:{position.symbol}:{position.side.value}", symbol=position.symbol, side=side,
                        role="close", type="market", qty=position.qty, price=None, status="failed",
                        note=f"kapatılamadı: {exc}",
                    )
                )
        return results
