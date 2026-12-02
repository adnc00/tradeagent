"""Live panel: a small local web server over the journal, the watch heartbeat and the panel actions.

* Binds to 127.0.0.1 only and refuses requests whose Host header is not this
  server (DNS-rebinding guard).
* GET ``/`` (the page) and GET ``/api/state`` (JSON) only read: the journal is
  opened with SQLite's read-only URI mode for them. The one exception is the live
  account's income history, which ``/api/state`` appends to the journal's income
  tables (at most one venue call a minute, see ``tradeagent.income``).
* Actions (``tradeagent.actions``) are POST-only and need all of: a JSON body,
  an Origin of this server, and the secret token that is embedded in the page
  when it is served (a fresh one per panel process). Another web page can
  therefore neither read the token nor trigger an action. Sending an order
  and the kill also need the typed word ``ONAY``; actions run one at a time.
"""

import hmac
import json
import math
import secrets
import sqlite3
import threading
import webbrowser
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any

from tradeagent import __version__
from tradeagent.config import Config
from tradeagent.ict import NEW_YORK
from tradeagent.journal import OPEN_STATUSES, USER_PREFIX, compute_stats
from tradeagent.risk import rr_after_fees

DEFAULT_PORT = 8765
STATUS_FILE = "watch_status.json"
ALERTS_FILE = "alerts.jsonl"
MAX_ALERTS = 60
MAX_RECENT_TICKETS = 40
MAX_EQUITY_POINTS = 500
MAX_BODY_BYTES = 16_384
MAX_CLOSES = 50
VENUE_SYMBOL = "BTC/USDT:USDT"  # any crypto symbol selects the futures account
# A venue close this soon after a ticket's recorded end still belongs to that ticket.
CLOSE_TOLERANCE = timedelta(seconds=60)
TOKEN_PLACEHOLDER = b"{{PANEL_TOKEN}}"
VERSION_PLACEHOLDER = b"{{PANEL_VERSION}}"
TICKET_COLUMNS = (
    "id, symbol, side, market, timeframe, status, entry, stop, targets, qty, leverage, fee_rate, risk_amount, rr, "
    "broker, mode, created_at, submitted_at, closed_at, result_r, pnl, notes"
)


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_alerts(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    alerts = []
    for line in reversed(lines[-MAX_ALERTS:]):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            alerts.append({"at": row.get("at"), "title": row.get("title", ""), "body": row.get("body", "")})
    return alerts


def _ticket(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    try:
        item["targets"] = json.loads(item.get("targets") or "[]")
    except ValueError:
        item["targets"] = []
    return item


def _god_state(cfg: Config) -> dict[str, Any]:
    from tradeagent import god

    return god.load(cfg).as_dict()


def _goal_state(cfg: Config, path: Path, live: bool, net: float | None = None) -> dict[str, Any]:
    """Goal progress. ``net`` is the account's realized result (see ``_realized_state``); without
    it the journal's closed tickets are summed."""
    goal = cfg.goal
    if not goal.enabled:
        return {"enabled": False}
    since = goal.since_moment()
    pnls: list[float] = []
    rs: list[float] = []
    if path.is_file():
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            scope = "broker != 'paper'" if live else "broker = 'paper'"
            rows = conn.execute(
                f"SELECT closed_at, pnl, result_r FROM tickets WHERE status = 'closed' AND pnl IS NOT NULL AND {scope} "
                "ORDER BY closed_at"
            ).fetchall()
        except sqlite3.DatabaseError:
            rows = []
        finally:
            conn.close()
        for row in rows:
            closed = _parse_time(row["closed_at"])
            if since is None or (closed is not None and closed >= since):
                pnls.append(float(row["pnl"]))
                if row["result_r"] is not None:
                    rs.append(float(row["result_r"]))
    pnl = sum(pnls) if net is None else net
    equity = goal.start_capital + pnl
    expectancy = compute_stats(rs).expectancy if rs else None
    growth = cfg.risk.risk_pct / 100.0 * expectancy if expectancy is not None else None
    if equity >= goal.target:
        needed: int | None = 0
    elif growth is not None and growth > 0 and equity > 0:
        needed = round(math.log(goal.target / equity) / math.log(1.0 + growth))
    else:
        needed = None
    return {
        "enabled": True,
        "start_capital": goal.start_capital,
        "target": goal.target,
        "since": goal.since or None,
        "equity": equity,
        "pnl": pnl,
        "progress_pct": (equity - goal.start_capital) / (goal.target - goal.start_capital) * 100.0,
        "trades": len(pnls),
        "expectancy": expectancy,
        "risk_pct": cfg.risk.risk_pct,
        "trades_needed": needed,
    }


def _account_tickets(path: Path, live: bool, broker: str | None) -> list[dict[str, Any]]:
    """Sent tickets of the panel's account (``broker`` when known), for labelling the venue's closes."""
    if not path.is_file():
        return []
    if broker is not None:
        scope, args = "broker = ?", (broker,)
    else:
        scope, args = ("broker != 'paper'" if live else "broker = 'paper'"), ()
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, symbol, status, submitted_at, closed_at, pnl, reason, notes FROM tickets "
            f"WHERE submitted_at IS NOT NULL AND {scope} ORDER BY submitted_at",
            args,
        ).fetchall()
    except sqlite3.DatabaseError:
        return []
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _note_time(notes: str | None) -> datetime | None:
    """Time stamp of the last journal note ("YYYY-MM-DD HH:MM:SSZ text")."""
    lines = [line for line in (notes or "").splitlines() if line.strip()]
    if not lines:
        return None
    try:
        return datetime.strptime(lines[-1][:20], "%Y-%m-%d %H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _origin(ticket: dict[str, Any] | None) -> str:
    if ticket is None:
        return "borsa"
    return "panel" if (ticket.get("reason") or "").startswith(USER_PREFIX) else "ajan"


def _ticket_at(tickets: list[dict[str, Any]], symbol: str | None, moment: datetime) -> dict[str, Any] | None:
    """The account's ticket that held ``symbol`` at ``moment`` (latest sent first), if any."""
    for ticket in reversed(tickets):
        if ticket["symbol"] != symbol or ticket["status"] in ("new", "canceled"):
            continue
        sent = _parse_time(ticket["submitted_at"])
        if sent is None or moment < sent:
            continue
        if ticket["status"] in OPEN_STATUSES:
            return ticket
        end = _parse_time(ticket["closed_at"]) or _note_time(ticket.get("notes"))
        if end is not None and moment <= end + CLOSE_TOLERANCE:
            return ticket
    return None


def _steps(start: float, target: float | None, closes: list[dict[str, Any]], points: list[dict[str, Any]]) -> dict[str, Any]:
    wins = [c["pnl"] for c in closes if c["pnl"] > 0]
    losses = [c["pnl"] for c in closes if c["pnl"] < 0]
    return {
        "start": start,
        "target": target,
        "points": points,
        "closes": len(closes),
        "wins": len(wins),
        "losses": len(losses),
        "avg_win": sum(wins) / len(wins) if wins else None,
        "avg_loss": sum(losses) / len(losses) if losses else None,  # negative
    }


def _venue_closes(
    events: list, tickets: list[dict[str, Any]], start: float, since: datetime | None
) -> tuple[list, list, dict[str, float]]:
    """Closes (oldest first), the equity path and totals from the venue's income events.

    A close is one fill moment of a symbol (same trade id or same second) that has
    realized P&L; its commission rows belong to it. Commission-only moments are
    entries (opening fills): their fees are added to the symbol's next close, so a
    close's net P&L carries its share of the opening commission.
    """
    events = sorted(events, key=lambda e: e.time)
    groups: list[dict[str, Any]] = []
    by_trade: dict[tuple, dict[str, Any]] = {}
    by_second: dict[tuple, dict[str, Any]] = {}
    totals = {"realized": 0.0, "fee": 0.0, "funding": 0.0}
    for event in events:
        if event.kind not in totals:
            continue
        totals[event.kind] += event.amount
        if event.kind == "funding":
            continue
        trade_key = (event.symbol, event.trade_id) if event.trade_id else None
        second_key = (event.symbol, int(event.time.timestamp()))
        group = (by_trade.get(trade_key) if trade_key else None) or by_second.get(second_key)
        if group is None:
            group = {"time": event.time, "end": event.time, "symbol": event.symbol, "realized": 0.0, "fee": 0.0,
                     "closing": False}
            groups.append(group)
        group["end"] = max(group["end"], event.time)
        group[event.kind] += event.amount
        group["closing"] = group["closing"] or event.kind == "realized"
        if trade_key:
            by_trade[trade_key] = group
        by_second[second_key] = group
    closes, points = [], [{"time": since.isoformat() if since else None, "equity": start}]
    running, cursor = start, 0
    entry_fees: dict[Any, float] = {}
    for index, group in enumerate(groups):
        if not group["closing"]:
            entry_fees[group["symbol"]] = entry_fees.get(group["symbol"], 0.0) + group["fee"]
            continue
        later = next((g for g in groups[index + 1:] if g["symbol"] == group["symbol"]), None)
        ticket = _ticket_at(tickets, group["symbol"], group["time"])
        partial = (later is not None and later["closing"]) or (ticket is not None and ticket["status"] in OPEN_STATUSES)
        pnl = group["realized"] + group["fee"] + entry_fees.pop(group["symbol"], 0.0)
        closes.append({"time": group["time"].isoformat(), "symbol": group["symbol"],
                       "pnl": round(pnl, 8), "origin": _origin(ticket), "partial": partial})
        while cursor < len(events) and events[cursor].time <= group["end"]:
            if events[cursor].kind in totals:
                running += events[cursor].amount
            cursor += 1
        points.append({"time": group["end"].isoformat(), "equity": round(running, 8)})
    net = sum(totals.values())
    if events and abs(start + net - points[-1]["equity"]) > 1e-9:
        points.append({"time": events[-1].time.isoformat(), "equity": round(start + net, 8)})
    return closes, points, {"realized": totals["realized"], "fees": totals["fee"], "funding": totals["funding"]}


def _journal_closes(tickets: list[dict[str, Any]], since: datetime | None, start: float) -> tuple[list, list, dict[str, float]]:
    """Closes and the equity path from the journal's closed tickets (fees already in their P&L)."""
    rows = []
    for ticket in tickets:
        closed = _parse_time(ticket["closed_at"])
        if ticket["status"] != "closed" or ticket["pnl"] is None or closed is None:
            continue
        if since is None or closed >= since:
            rows.append((closed, ticket))
    rows.sort(key=lambda item: item[0])
    closes, points, running = [], [{"time": since.isoformat() if since else None, "equity": start}], start
    for closed, ticket in rows:
        running += float(ticket["pnl"])
        closes.append({"time": closed.isoformat(), "symbol": ticket["symbol"], "pnl": float(ticket["pnl"]),
                       "origin": _origin(ticket), "partial": False})
        points.append({"time": closed.isoformat(), "equity": round(running, 8)})
    realized = sum(c["pnl"] for c in closes)
    return closes, points, {"realized": realized, "fees": 0.0, "funding": 0.0}


def _realized_state(cfg: Config, moment: datetime, remote: bool, venue: Callable[[], Any] | None) -> dict[str, Any]:
    """The account's realized P&L for the goal card and the history page.

    From the account's venue income history kept in the journal (``tradeagent.income``,
    the same source sizing and god mode use) when ``venue`` gives a broker that supports
    it (manual and partial closes included), else from the journal's closed tickets.
    """
    from tradeagent import income
    from tradeagent.journal import Journal

    goal = cfg.goal
    since = goal.since_moment()
    start = goal.start_capital if goal.enabled else 0.0
    found, broker_name, notice = None, None, None
    if remote and venue is not None:
        try:
            broker = venue()
            if broker is not None:
                journal = Journal(cfg.journal_path)
                try:
                    found = income.realized(broker, journal, since, moment)
                finally:
                    journal.close()
                notice = found.notice
                broker_name = broker.name if found.events is not None else None
        except Exception as exc:  # the venue is optional here: show the journal instead
            found, broker_name = None, None
            notice = f"Borsanın kâr/zarar geçmişi okunamadı ({exc}); ajanın günlüğündeki kapanışlar gösteriliyor."
    tickets = _account_tickets(cfg.journal_path, remote, broker_name)
    approx, other = False, {}
    if found is not None and found.events is not None:
        _, approx, other = income.summarize(found.events)
        counted = [e for e in found.events if e.usdt is not None]
        closes, points, totals = _venue_closes(counted, tickets, start, found.since)
        source, shown_since = "borsa", found.since
    else:
        closes, points, totals = _journal_closes(tickets, since, start)
        source, shown_since = "günlük", since
    return {
        "source": source,
        "since": shown_since.isoformat() if shown_since is not None else None,
        "net": totals["realized"] + totals["fees"] + totals["funding"],
        **totals,
        "fees_approx": approx,
        "other_fees": other,
        "closes": list(reversed(closes))[:MAX_CLOSES],
        "steps": _steps(start, goal.target if goal.enabled else None, closes, points),
        "notice": notice,
    }


def _journal_state(path: Path, *, live: bool = False, virtual: bool = False) -> dict[str, Any]:
    empty = {"open_tickets": [], "recent_tickets": [], "new_tickets": [], "closed": [], "equity": []}
    if not path.is_file():
        return empty
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        placeholders = ", ".join("?" * len(OPEN_STATUSES))
        open_rows = conn.execute(
            f"SELECT {TICKET_COLUMNS} FROM tickets WHERE status IN ({placeholders}) ORDER BY submitted_at DESC",
            OPEN_STATUSES,
        ).fetchall()
        recent_rows = conn.execute(
            f"SELECT {TICKET_COLUMNS} FROM tickets ORDER BY created_at DESC LIMIT ?", (MAX_RECENT_TICKETS,)
        ).fetchall()
        new_rows = conn.execute(
            f"SELECT {TICKET_COLUMNS} FROM tickets WHERE status = 'new' ORDER BY created_at DESC LIMIT 50"
        ).fetchall()
        closed_rows = conn.execute(
            "SELECT id, symbol, closed_at, result_r FROM tickets WHERE status = 'closed' AND result_r IS NOT NULL "
            "ORDER BY closed_at, rowid"
        ).fetchall()
        # The equity shown is the account the panel acts on: a remote account when live, the simulator otherwise.
        if live and virtual:
            preferred = "broker LIKE '%#sanal'"
        elif live:
            preferred = "broker != 'paper' AND broker NOT LIKE '%#sanal'"
        else:
            preferred = "broker = 'paper'"
        latest = conn.execute(f"SELECT broker FROM equity_snapshots WHERE {preferred} ORDER BY ts DESC LIMIT 1").fetchone()
        if latest is None:
            latest = conn.execute("SELECT broker FROM equity_snapshots ORDER BY ts DESC LIMIT 1").fetchone()
        equity_rows = []
        if latest is not None:
            equity_rows = conn.execute(
                "SELECT ts, equity FROM (SELECT ts, equity FROM equity_snapshots WHERE broker = ? ORDER BY ts DESC LIMIT ?) "
                "ORDER BY ts",
                (latest["broker"], MAX_EQUITY_POINTS),
            ).fetchall()
    except sqlite3.DatabaseError:
        return empty
    finally:
        conn.close()
    return {
        "open_tickets": [_ticket(r) for r in open_rows],
        "recent_tickets": [_ticket(r) for r in recent_rows],
        "new_tickets": [_ticket(r) for r in new_rows],
        "closed": [dict(r) for r in closed_rows],
        "equity": [{"at": r["ts"], "equity": r["equity"], "broker": latest["broker"]} for r in equity_rows],
    }


def account_info(cfg: Config, live: bool) -> dict[str, Any]:
    """Which account panel actions reach: live/demo only with ``mode: live`` AND ``panel --live``."""
    enabled = cfg.mode == "live" and live
    real_money = enabled and (not cfg.crypto.testnet or not cfg.alpaca.paper)
    if not enabled:
        label = "yerel paper (simülasyon)"
    else:
        crypto = f"{cfg.crypto.exchange} {'demo' if cfg.crypto.testnet else 'GERÇEK PARA'}"
        label = f"{crypto} · Alpaca {'paper' if cfg.alpaca.paper else 'GERÇEK PARA'}"
    return {"live": enabled, "real_money": real_money, "label": label, "actions": True}


def _mark_expiry(ticket: dict[str, Any], cfg: Config, moment: datetime) -> dict[str, Any]:
    created = _parse_time(ticket.get("created_at"))
    limit = timedelta(minutes=cfg.execution.ticket_max_age_minutes)
    ticket["expired"] = ticket.get("status") == "new" and (created is None or moment - created > limit)
    lines = [line for line in (ticket.pop("notes", None) or "").splitlines() if line.strip()]
    last = lines[-1] if lines else ""
    head, sep, rest = last.partition("Z ")
    ticket["why"] = (rest if sep and head[:4].isdigit() else last).removeprefix("otomatik gönderim reddi: ")
    try:
        ticket["rr_net"] = rr_after_fees(ticket["entry"], ticket["stop"], ticket["targets"][0], ticket.get("fee_rate") or 0.0)
    except (TypeError, ValueError, IndexError, KeyError):
        ticket["rr_net"] = None
    ticket["expires_at"] = (created + limit).isoformat() if created is not None else None
    return ticket


def build_state(
    cfg: Config, now: datetime | None = None, *, live: bool = False, venue: Callable[[], Any] | None = None
) -> dict[str, Any]:
    """Everything the page shows, from files on disk; plus the account's income history when
    ``venue`` gives the live broker (the only exchange call, at most once a minute)."""
    moment = now if now is not None else datetime.now(UTC)
    remote = cfg.mode == "live" and live
    try:
        realized = _realized_state(cfg, moment, remote, venue)
    except Exception as exc:  # never break the page over the P&L summary
        realized = {"source": "günlük", "since": None, "net": None, "realized": None, "fees": None, "funding": None,
                    "fees_approx": False, "other_fees": {},
                    "closes": [], "steps": None, "notice": f"Kâr/zarar özeti hesaplanamadı: {exc}"}
    journal = _journal_state(cfg.journal_path, live=remote, virtual=cfg.goal.enabled)
    for key in ("recent_tickets", "new_tickets"):
        journal[key] = [_mark_expiry(t, cfg, moment) for t in journal[key]]
    results = [float(r["result_r"]) for r in journal["closed"]]
    stats = compute_stats(results)
    curve, total = [], 0.0
    for row in journal["closed"]:
        total += float(row["result_r"])
        curve.append({"at": row["closed_at"], "r": round(total, 6), "symbol": row["symbol"]})
    watch = _read_json(cfg.data_dir / STATUS_FILE)
    last = _parse_time(watch.get("last_cycle_at"))
    interval = watch.get("interval_minutes") or 15
    alive = last is not None and moment - last <= timedelta(minutes=2 * float(interval) + 3)
    profit_factor = stats.profit_factor if stats.profit_factor != float("inf") else None
    equity = journal["equity"][-1]["equity"] if journal["equity"] else None
    open_risk = sum(float(t["risk_amount"] or 0.0) for t in journal["open_tickets"])
    day_start = moment.astimezone(NEW_YORK).replace(hour=0, minute=0, second=0, microsecond=0)
    today = [p["equity"] for p in journal["equity"] if (_parse_time(p["at"]) or moment) >= day_start]
    day_loss = max(0.0, (today[0] - equity) / today[0] * 100.0) if today and equity is not None and today[0] > 0 else 0.0
    risk = {
        "equity": equity,
        "open_risk": open_risk,
        "open_risk_pct": open_risk / equity * 100.0 if equity else None,
        "max_open_risk_pct": cfg.risk.max_open_risk_pct,
        "group_cap_pct": cfg.risk.group_cap_pct,
        "day_loss_pct": day_loss,
        "daily_loss_limit_pct": cfg.risk.daily_loss_pct,
    }
    return {
        "version": __version__,
        "generated_at": moment.isoformat(),
        "watch": {**watch, "alive": alive},
        "config": {
            "mode": cfg.mode,
            "exchange": cfg.crypto.exchange,
            "testnet": cfg.crypto.testnet,
            "risk_pct": cfg.risk.risk_pct,
            "daily_loss_pct": cfg.risk.daily_loss_pct,
            "max_open_risk_pct": cfg.risk.max_open_risk_pct,
            "max_leverage": cfg.risk.max_leverage,
            "min_rr": cfg.risk.min_rr,
        },
        "stats": {
            "trades": stats.trades,
            "wins": stats.wins,
            "losses": stats.losses,
            "win_rate": stats.win_rate,
            "expectancy": stats.expectancy,
            "profit_factor": profit_factor,
            "max_drawdown_r": stats.max_drawdown_r,
            "total_r": stats.total_r,
        },
        "risk": risk,
        "goal": _goal_state(cfg, cfg.journal_path, remote, realized["net"]),
        "realized": realized,
        "god": {**_god_state(cfg), "settings": {"brake_pct": cfg.god.brake_pct,
                "tolerance_pct": cfg.god.post_target_tolerance_pct, "trail_pct": cfg.god.trail_pct,
                "stretch_target": cfg.god.stretch_target}},
        "account": account_info(cfg, live),
        "awaiting": [t for t in journal["new_tickets"] if not t["expired"]],
        "open_tickets": journal["open_tickets"],
        "recent_tickets": journal["recent_tickets"],
        "r_curve": curve,
        "equity": journal["equity"],
        "alerts": _read_alerts(cfg.data_dir / ALERTS_FILE),
    }


def _venue_broker(cfg: Config, live: bool) -> Any:
    """The live crypto account (cached with the panel actions' brokers), or ``None`` in paper."""
    from tradeagent import actions, cli

    if not cli.live_enabled(cfg, live):
        return None
    return actions._broker(cfg, VENUE_SYMBOL, live)


def _page() -> bytes:
    return resources.files("tradeagent").joinpath("panel.html").read_bytes()


_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}


class _PanelServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:  # type: ignore[no-untyped-def]
        import sys

        if isinstance(sys.exc_info()[1], ConnectionError):
            return  # the browser closed the connection (tab closed, reload): not an error
        super().handle_error(request, client_address)


def make_server(cfg: Config, port: int = DEFAULT_PORT, *, live: bool = False) -> ThreadingHTTPServer:
    """The panel server on 127.0.0.1 (``port`` 0 picks a free port)."""
    token = secrets.token_urlsafe(32)
    action_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "tradeagent-panel"
        sys_version = ""

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - quiet console
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in _SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, payload: dict[str, Any]) -> None:
            self._send(code, json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def _origins(self) -> set[str]:
            actual = self.server.server_address[1]
            return {f"http://127.0.0.1:{actual}", f"http://localhost:{actual}"}

        def _host_ok(self) -> bool:
            actual = self.server.server_address[1]
            return self.headers.get("Host", "") in {f"127.0.0.1:{actual}", f"localhost:{actual}"}

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            if not self._host_ok():
                self._send(403, b"forbidden", "text/plain; charset=utf-8")
                return
            path = self.path.split("?", 1)[0]
            if path == "/":
                page = _page().replace(TOKEN_PLACEHOLDER, token.encode("ascii"))
                page = page.replace(VERSION_PLACEHOLDER, __version__.encode("ascii"))
                self._send(200, page, "text/html; charset=utf-8")
            elif path == "/api/state":
                self._json(200, build_state(cfg, live=live, venue=lambda: _venue_broker(cfg, live)))
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")

        do_HEAD = do_GET

        def do_POST(self) -> None:  # noqa: N802 - http.server API
            from tradeagent import actions

            path = self.path.split("?", 1)[0]
            if path in ("/", "/api/state"):
                self._send(405, b"read-only", "text/plain; charset=utf-8")
                return
            action = actions.ACTIONS.get(path)
            if action is None:
                self._json(404, {"error": "bilinmeyen işlem"})
                return
            if not self._host_ok() or self.headers.get("Origin", "") not in self._origins():
                self._json(403, {"error": "yalnızca bu bilgisayardaki panel sayfasından"})
                return
            if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
                self._json(415, {"error": "JSON bekleniyor"})
                return
            if not hmac.compare_digest(self.headers.get("X-Panel-Token", ""), token):
                self._json(403, {"error": "panel anahtarı geçersiz; sayfayı yenileyin"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY_BYTES:
                self._json(413, {"error": "istek çok büyük"})
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                self._json(400, {"error": "geçersiz istek"})
                return
            with action_lock:  # one action at a time: no double sends from double clicks
                try:
                    self._json(200, action(cfg, live, body))
                except actions.ActionError as exc:
                    self._json(exc.code, exc.payload())
                except Exception as exc:  # report, never crash the panel
                    self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def _not_allowed(self) -> None:
            self._send(405, b"not allowed", "text/plain; charset=utf-8")

        do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _not_allowed

    return _PanelServer(("127.0.0.1", port), Handler)


def serve(cfg: Config, port: int = DEFAULT_PORT, *, open_browser: bool = True, live: bool = False) -> None:
    httpd = make_server(cfg, port, live=live)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    account = account_info(cfg, live)
    print(f"Panel: {url}  (yalnızca bu bilgisayardan). İşlemler: {account['label']}. Durdurmak için Ctrl+C.")
    if account["real_money"]:
        print("DİKKAT: panelden onaylanan emirler GERÇEK PARA hesabına gider (her emirde ONAY yazmanız gerekir).")
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
