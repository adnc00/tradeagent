"""The account's realized P&L, kept in the journal.

The venue (Binance) keeps its income history for about three months only, so each
read is appended to the journal (``income_events``) and later reads fetch just the
delta since the last one. One source per account and goal start:

* ``borsa``: the stored venue history, once it covers the goal start (or, without a
  start, all of it). A failed read leaves the store as of the last good read and
  only adds a notice: the source never flips on a transient error.
* ``günlük``: the agent's closed tickets in the journal, used only when the store
  has never been filled, or when the goal starts before the store's first read and
  is older than what the venue still keeps.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from tradeagent.brokers.base import Broker, IncomeEvent

# Binance answers for "the last three months"; the first read stays just inside that.
RETENTION = timedelta(days=89)
# Each read starts this long before the previous one, so late-booked lines are caught (duplicates are skipped).
OVERLAP = timedelta(minutes=10)
# The venue is asked at most this often per account (the panel refreshes every few seconds).
MIN_INTERVAL = timedelta(seconds=60)


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return f"{moment:%d.%m.%Y %H:%M} UTC"


@dataclass(frozen=True, slots=True)
class RealizedSummary:
    """Net realized result of an account: ``net`` = ``realized`` + ``fees`` + ``funding`` (signed USDT).

    ``source`` is ``borsa`` (the venue's income history: every trade on the
    account, partial and manual closes included) or ``günlük`` (only the
    agent's closed tickets in the journal, fees already in their P&L).
    ``fees_approx`` tells that some fees were paid in BNB and converted at an
    approximate price; ``other_fees`` lists fees that could not be converted
    (asset, amount), which are not in ``net``. ``notice`` explains a stale or
    fallen-back source.
    """

    net: float
    realized: float
    fees: float
    funding: float
    source: str
    notice: str | None = None
    fees_approx: bool = False
    other_fees: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True, slots=True)
class Realized:
    """Income events of the account (``None`` when the journal is the source) and what they cover."""

    events: list[IncomeEvent] | None
    source: str
    since: datetime | None
    notice: str | None


def sync(broker: Broker, journal: Any, now: datetime | None = None) -> None:
    """Append the venue's new income lines to the journal; at most once per ``MIN_INTERVAL``."""
    now = now if now is not None else _now()
    state = journal.income_sync(broker.name)
    attempted = state["attempted_at"]
    if attempted is not None and timedelta(0) <= now - attempted < MIN_INTERVAL:
        return
    oldest = now - RETENTION
    until, covered = state["synced_until"], state["covered_from"]
    if until is None or until - OVERLAP < oldest:
        start = covered = oldest  # first read, or a gap longer than the venue keeps: complete only from here
    else:
        start = until - OVERLAP
    try:
        events = broker.realized_income(start)
    except Exception as exc:  # the store stays as of the last good read
        journal.set_income_sync(broker.name, attempted_at=now, error=str(exc) or type(exc).__name__)
        return
    if events is None:
        return
    journal.store_income(broker.name, events)
    journal.set_income_sync(broker.name, covered_from=covered, synced_until=now, synced_at=now, attempted_at=now,
                            error=None)


def realized(broker: Broker, journal: Any, since: datetime | None, now: datetime | None = None) -> Realized:
    """The account's income events since ``since`` from the store (synced first), or the journal's verdict."""
    if getattr(broker, "realized_income", None) is None:
        return Realized(None, "günlük", since, None)
    sync(broker, journal, now)
    state = journal.income_sync(broker.name)
    covered = state["covered_from"]
    if covered is None:
        notice = None
        if state["error"]:
            notice = (f"Borsanın kâr/zarar geçmişi okunamadı ({state['error']}); "
                      "ajanın günlüğündeki kapanışlar kullanılıyor.")
        return Realized(None, "günlük", since, notice)
    if since is not None and since < covered:
        return Realized(None, "günlük", since, (
            f"Hedefin başlangıcı ({_stamp(since)}) yerel kayıttan ({_stamp(covered)}) eski; Binance yalnız son 3 ayı "
            "verdiği için o dönem eksik kalırdı. Bu yüzden ajanın günlüğündeki kapanışlar kullanılıyor."
        ))
    notice = None
    if state["error"] and state["synced_at"] is not None:
        notice = (f"Borsanın kâr/zarar geçmişi şu an okunamadı ({state['error']}); "
                  f"{_stamp(state['synced_at'])} itibarıyla kayıtlı geçmiş kullanılıyor.")
    events = journal.income_events(broker.name, since)
    shown = since if since is not None else min([covered] + [e.time for e in events[:1]])
    return Realized(events, "borsa", shown, notice)


def summarize(events: list[IncomeEvent]) -> tuple[dict[str, float], bool, dict[str, float]]:
    """(USDT totals by kind, whether some fees are approximate, unconverted fees by asset)."""
    totals = {"realized": 0.0, "fee": 0.0, "funding": 0.0}
    approx, other = False, {}
    for event in events:
        if event.kind not in totals:
            continue
        if event.usdt is None:
            other[event.asset] = other.get(event.asset, 0.0) + event.amount
            continue
        totals[event.kind] += event.amount
        approx = approx or event.approx
    return totals, approx, other


def account_realized(broker: Broker, journal: Any, since: datetime | None, now: datetime | None = None) -> RealizedSummary:
    """The account's realized P&L since ``since`` (see the module docstring for the source)."""
    found = realized(broker, journal, since, now)
    if found.notice:
        print(f"Uyarı: {found.notice}")
    if found.events is None:
        pnl = journal.realized_pnl(broker.name, since)
        return RealizedSummary(net=pnl, realized=pnl, fees=0.0, funding=0.0, source="günlük", notice=found.notice)
    totals, approx, other = summarize(found.events)
    return RealizedSummary(
        net=sum(totals.values()), realized=totals["realized"], fees=totals["fee"], funding=totals["funding"],
        source="borsa", notice=found.notice, fees_approx=approx, other_fees=tuple(sorted(other.items())),
    )
