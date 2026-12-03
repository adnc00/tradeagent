"""Telegram approvals: the "✅ Onayla / ✖ Reddet" buttons under a ticket alert, from the phone.

A daemon thread long-polls the Bot API (``getUpdates``). Safety rules:

* Only updates from the configured private chat (``TELEGRAM_CHAT_ID``, a positive id: the
  user's own Telegram account) are acted on: ``from.id`` and the chat's id must both be it
  (a private chat's id is the user's id). A button press from anyone or anywhere else gets
  "Yetkisiz"; a message is dropped without a reply (nothing leaks into a group, and a
  spammed chat cannot queue replies in front of a real press).
* "Onayla" runs exactly the panel's single-click approval (``actions.execute``: the
  same broker selection, hard rules, stale checks, atomic claim and re-check). It
  holds ``cli.SEND_LOCK`` (shared with the watch cycle) and re-checks right before
  sending that the ticket still waits (status ``new`` and not expired), so one
  ticket is never sent twice. "Reddet" is the panel's dismiss.
* Text commands: ``/durum`` and ``/godkapat``. There is deliberately no remote
  command that switches god mode on.
* The update offset is stored in ``data_dir`` before an update is handled, so a
  restart never replays an old press. The thread never crashes the process: it
  logs, backs off (up to a minute) and keeps polling. The bot token never
  appears in a log line.
* One poller per bot: a lock file in ``data_dir`` refuses a second poller on the same
  folder, and when Telegram reports another poller elsewhere (HTTP 409) the user is told
  in the chat, naming this host. ``/durum`` and ``/godkapat`` replies name the host too.
"""

import json
import socket
import threading
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tradeagent import actions, cli, filelock, god, notify, panel
from tradeagent.journal import Journal
from tradeagent.risk import ticket_metrics

OFFSET_FILE = "telegram_offset.json"
BUTTONS_FILE = "telegram_buttons.json"
POLLER_LOCK_FILE = "telegram_poller.lock"
POLL_TIMEOUT = 25
ALLOWED_UPDATES = ["callback_query", "message"]
MAX_BACKOFF = 60.0
APPROVE, REJECT = "ok", "no"
UNAUTHORIZED = "Yetkisiz"
NOT_WAITING = "Bu bilet artık beklemiyor"
UNCERTAIN = "DURUM BELİRSİZ - borsayı kontrol edin"
ALREADY_POLLING = (
    "Telegram onay botu: bu klasörü (data_dir) başka bir süreç zaten dinliyor (watch ya da telegram-bot); "
    "ikinci dinleyici başlatılmadı."
)
CONFLICT_ALERT_EVERY = 3600.0  # seconds between two "the bot is polled twice" messages
CONFLICT = (
    "Telegram onay botu: Bu bot başka bir bilgisayarda/sunucuda da çalışıyor; yalnızca bir yerde çalıştırın "
    "(aynı bot iki yerde dinlenirse Telegram ikisini de reddeder)."
)
HELP = (
    "Komutlar:\n"
    "/durum - hesap, hedef, açık pozisyonlar, god mode, onay bekleyen biletler\n"
    "/godkapat - god mode'u kapatır; ajan yeniden her işlem için onay bekler\n\n"
    "Bilet onayı: bildirimin altındaki ✅ Onayla / ✖ Reddet düğmeleri.\n"
    "God mode yalnızca bilgisayardaki panelden açılır; Telegram'dan açılamaz."
)
_STATUS_TR = {
    "submitting": "gönderiliyor",
    "submitted": "emir gönderildi",
    "open": "pozisyon açık",
    "unknown": "gönderildi, durumu belirsiz",
    "closed": "işlem kapandı",
    "canceled": "iptal edildi / reddedildi",
}
_FILE_LOCK = threading.Lock()  # the watch thread records buttons while the poller removes them


class PollerBusy(Exception):
    """Another poller already listens for this ``data_dir``."""


def host_name() -> str:
    return socket.gethostname() or "bilinmeyen makine"


def _now() -> datetime:
    return datetime.now(UTC)


def private_user_id(chat_id: str) -> int | None:
    """The user's own account id from ``TELEGRAM_CHAT_ID``; ``None`` for a group/channel or junk."""
    text = (chat_id or "").strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


class ButtonStore:
    """ticket id -> (chat id, message id) of the alert that carries its buttons (``data_dir`` json)."""

    def __init__(self, data_dir: str | Path) -> None:
        self._path = Path(data_dir) / BUTTONS_FILE

    def items(self) -> dict[str, tuple[int | str, int]]:
        with _FILE_LOCK:
            data = _read_json(self._path)
        out: dict[str, tuple[int | str, int]] = {}
        for ticket_id, value in data.items():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[1], int):
                out[ticket_id] = (value[0], value[1])
        return out

    def remember(self, alert: notify.Alert, chat_id: str, message_id: int) -> None:
        """``TelegramNotifier`` hook: store the message of every ticket named by the alert's buttons."""
        chat: int | str = int(chat_id) if str(chat_id).lstrip("-").isdigit() else str(chat_id)
        tickets = {data.partition(":")[2] for row in alert.buttons for _, data in row if ":" in data}
        with _FILE_LOCK:
            data = _read_json(self._path)
            for ticket_id in tickets:
                data[ticket_id] = [chat, message_id]
            _write_json(self._path, data)

    def forget(self, ticket_id: str) -> None:
        with _FILE_LOCK:
            data = _read_json(self._path)
            if data.pop(ticket_id, None) is not None:
                _write_json(self._path, data)


class TelegramApiError(Exception):
    """A Bot API call failed. ``status`` is the HTTP/API error code (``None`` for network errors).
    The message never contains the token."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class BotApi:
    """Minimal Bot API client over urllib (like ``notify.TelegramNotifier``)."""

    def __init__(self, token: str, *, opener: Callable[..., object] = urllib.request.urlopen) -> None:
        self._token = token
        self._opener = opener

    def redact(self, text: str) -> str:
        return text.replace(self._token, "<gizli>") if self._token else text

    def call(self, method: str, payload: dict[str, Any], *, timeout: float = notify.TELEGRAM_TIMEOUT) -> Any:
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/{method}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener(request, timeout=timeout) as response:
                body = json.loads(response.read() or b"{}")
        except Exception as exc:  # network, HTTP and JSON errors alike
            code = getattr(exc, "code", None)
            detail = notify._api_description(exc)
            message = f"{method} başarısız ({type(exc).__name__}: {exc})" + (f" - {detail}" if detail else "")
            raise TelegramApiError(self.redact(message), status=code if isinstance(code, int) else None) from None
        if not body.get("ok"):
            code = body.get("error_code")
            raise TelegramApiError(
                self.redact(f"{method}: API reddetti: {body.get('description', 'bilinmeyen hata')}"),
                status=code if isinstance(code, int) else 0,
            )
        return body.get("result")


class TelegramApprovals:
    """The long-polling approval thread (``start``) or a foreground loop (``run``)."""

    def __init__(
        self,
        cfg,
        live: bool,
        token: str,
        user_id: int,
        *,
        opener: Callable[..., object] = urllib.request.urlopen,
        log: Callable[[str], None] = print,
        sleep: Callable[[float], object] | None = None,
        lock: Any = None,
    ) -> None:
        if not isinstance(user_id, int) or user_id <= 0:
            raise ValueError("Telegram onayı yalnızca kişisel sohbetten (pozitif chat id) verilebilir.")
        self.cfg = cfg
        self.live = live
        self.user_id = user_id
        self.api = BotApi(token, opener=opener)
        self.buttons = ButtonStore(cfg.data_dir)
        self._log = log
        self._stop = threading.Event()
        self._sleep = sleep if sleep is not None else self._stop.wait
        self._lock = lock if lock is not None else cli.SEND_LOCK
        self._offset_path = Path(cfg.data_dir) / OFFSET_FILE
        stored = _read_json(self._offset_path).get("offset")
        self._offset: int | None = stored if isinstance(stored, int) else None
        self._conflict_reported = False
        self._conflict_alerted_at: float | None = None
        self._poller_lock = None

    # --- the loop -------------------------------------------------------------------------------------------

    def claim(self) -> None:
        """Take this ``data_dir``'s poller lock (held until ``release``); ``PollerBusy`` if another has it."""
        if self._poller_lock is not None:
            return
        try:
            self._poller_lock = filelock.acquire(Path(self.cfg.data_dir) / POLLER_LOCK_FILE, 0)
        except filelock.LockBusy:
            raise PollerBusy(ALREADY_POLLING) from None

    def release(self) -> None:
        handle, self._poller_lock = self._poller_lock, None
        if handle is not None:
            filelock.release(handle)

    def start(self) -> threading.Thread:
        self.claim()
        thread = threading.Thread(target=self.run, name="telegram-onay", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        """Poll until ``stop``; every error is logged and backed off, never raised."""
        try:
            self.claim()
        except PollerBusy as exc:
            self._log(str(exc))
            return
        journal: Journal | None = None
        delay = 0.0
        try:
            while not self._stop.is_set():
                try:
                    if journal is None:
                        journal = Journal(self.cfg.journal_path)  # sqlite connections belong to one thread
                    self.poll_once(journal)
                    delay = 0.0
                    self._conflict_reported = False
                except Exception as exc:
                    delay = min(MAX_BACKOFF, delay * 2 if delay else 1.0)
                    self._report(exc, delay)
                    self._sleep(delay)
        finally:
            if journal is not None:
                journal.close()
            self.release()

    def _report(self, exc: Exception, delay: float) -> None:
        if isinstance(exc, TelegramApiError) and exc.status == 409:
            if not self._conflict_reported:
                self._log(CONFLICT)
                self._conflict_reported = True
            self._alert_conflict()
            return
        text = self.api.redact(f"{type(exc).__name__}: {exc}")
        self._log(f"Telegram onay botu hatası ({text}); {delay:.0f} sn sonra yeniden denenecek.")

    def _alert_conflict(self) -> None:
        """Tell the user in the chat (at most hourly): with two pollers, presses and /godkapat reach either."""
        now = time.monotonic()
        if self._conflict_alerted_at is not None and now - self._conflict_alerted_at < CONFLICT_ALERT_EVERY:
            return
        self._conflict_alerted_at = now
        self._reply(self.user_id, (
            "⚠ DİKKAT: bu bot iki yerde dinleniyor (ör. bilgisayar ve sunucu). Onayla/Reddet düğmeleri ve "
            "/godkapat ikisinden birine gider; diğerindeki biletler ve god mode bundan etkilenmeyebilir.\n"
            f"Bu mesajı gönderen: {host_name()}.\n"
            "Yalnızca birini çalıştırın: bilgisayarda Disable-LocalWatch.ps1 ya da .env'de TELEGRAM_POLLER=false "
            "(docs/TELEGRAM.md)."
        ))

    def poll_once(self, journal: Journal) -> int:
        """Remove buttons of tickets that stopped waiting, then handle one batch of updates."""
        self.sweep(journal)
        payload: dict[str, Any] = {"timeout": POLL_TIMEOUT, "allowed_updates": ALLOWED_UPDATES}
        if self._offset is not None:
            payload["offset"] = self._offset
        updates = self.api.call("getUpdates", payload, timeout=POLL_TIMEOUT + 10) or []
        for update in updates:
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                self._save_offset(update_id + 1)  # before handling: a restart never replays a press
            try:
                self.handle(update, journal)
            except Exception as exc:  # one bad update never stops the others
                self._log(self.api.redact(f"Telegram güncellemesi işlenemedi ({type(exc).__name__}: {exc})."))
        return len(updates)

    def _save_offset(self, offset: int) -> None:
        self._offset = offset
        _write_json(self._offset_path, {"offset": offset, "saved_at": _now().isoformat()})

    def sweep(self, journal: Journal) -> None:
        for ticket_id, (chat_id, message_id) in self.buttons.items().items():
            if self._waiting(journal, ticket_id)[0]:
                continue
            try:
                self._clear_buttons(chat_id, message_id)
            except TelegramApiError as exc:
                if exc.status is None:
                    raise  # network: retried on the next round
                self._log(f"Telegram düğmeleri kaldırılamadı ({exc}).")
            self.buttons.forget(ticket_id)

    # --- updates --------------------------------------------------------------------------------------------

    def handle(self, update: dict[str, Any], journal: Journal) -> None:
        if isinstance(update.get("callback_query"), dict):
            self._on_press(update["callback_query"], journal)
        elif isinstance(update.get("message"), dict):
            self._on_message(update["message"], journal)

    def _on_press(self, query: dict[str, Any], journal: Journal) -> None:
        sender = (query.get("from") or {}).get("id")
        chat = (query.get("message") or {}).get("chat") or {}
        if sender != self.user_id or chat.get("id", self.user_id) != self.user_id:
            self._log(f"Telegram: yetkisiz düğme basımı yok sayıldı (kullanıcı {sender}, sohbet {chat.get('id')}).")
            self._answer(query, UNAUTHORIZED)
            return
        action, _, ticket_id = str(query.get("data") or "").partition(":")
        ticket_id = ticket_id.strip().lower()
        if action not in (APPROVE, REJECT) or not ticket_id:
            self._answer(query, "Bilinmeyen düğme")
            return
        with self._lock:  # shared with the watch cycle: one sender at a time in this process
            waiting, why = self._waiting(journal, ticket_id)
            if not waiting:
                short, reply = NOT_WAITING, f"{NOT_WAITING} ({ticket_id}: {why})."
            elif action == APPROVE:
                short, reply = self._approve(journal, ticket_id)
            else:
                short, reply = self._reject(ticket_id)
        self._answer(query, short)
        message = query.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id", self.user_id)
        message_id = message.get("message_id")
        if isinstance(message_id, int):
            try:
                self._clear_buttons(chat_id, message_id)
            except TelegramApiError as exc:
                self._log(f"Telegram düğmeleri kaldırılamadı ({exc}).")
        self.buttons.forget(ticket_id)
        self._reply(chat_id, reply, message_id)

    def _waiting(self, journal: Journal, ticket_id: str) -> tuple[bool, str]:
        """Whether the ticket still awaits approval, as the panel's queue shows it (new and fresh)."""
        ticket = journal.get_ticket(ticket_id)
        if ticket is None:
            return False, "bilet bulunamadı"
        if ticket.status != "new":
            return False, _STATUS_TR.get(ticket.status, ticket.status)
        limit = timedelta(minutes=self.cfg.execution.ticket_max_age_minutes)
        if ticket.created_at is None or _now() - ticket.created_at > limit:
            return False, f"süresi doldu ({self.cfg.execution.ticket_max_age_minutes} dk)"
        return True, ""

    def _approve(self, journal: Journal, ticket_id: str) -> tuple[str, str]:
        try:
            result = actions.execute(self.cfg, self.live, {"ticket_id": ticket_id}, source="Telegram")
        except actions.ActionError as exc:
            if exc.extra.get("status") == "unknown":
                return UNCERTAIN, self._uncertain_text(ticket_id, exc.extra)
            details = exc.extra.get("reasons") or [line for line in exc.extra.get("lines", []) if line.strip()]
            return "Gönderilemedi", "❌ Gönderilemedi:\n" + "\n".join(_bullet(d) for d in (details or [exc.message]))
        except Exception as exc:  # a broker or data failure: report it, never crash the thread
            return "Gönderilemedi", self.api.redact(f"❌ Gönderilemedi:\n- {type(exc).__name__}: {exc}")
        return "Emir gönderildi", self._sent_text(journal, ticket_id, result)

    def _uncertain_text(self, ticket_id: str, result: dict[str, Any]) -> str:
        """Some or all orders may be live: never "not sent", or the user may place the trade by hand twice."""
        lines = [f"⚠ {UNCERTAIN}", *(_bullet(line) for line in result.get("lines", []) if line.strip())]
        lines += [f"  {o['role']} {o['side']} {notify.num(o['qty'])} @ {notify.num(o['price'])} [{o['status']}]"
                  for o in result.get("orders") or []]
        lines.append("Emirlerin bir kısmı ya da hepsi borsada olabilir. Elle yeniden işlem AÇMAYIN; önce borsadaki "
                     "açık emirlere ve pozisyonlara bakın (panel: Pozisyonlar).")
        lines.append(f"Bilet: {ticket_id}")
        return "\n".join(lines)

    def _sent_text(self, journal: Journal, ticket_id: str, result: dict[str, Any]) -> str:
        head = (result.get("lines") or ["Emir gönderildi"])[0].rstrip(":")
        lines = [f"✅ {head}"]
        ticket = journal.get_ticket(ticket_id)
        if ticket is not None:
            currency = notify.quote_currency(ticket.symbol)
            risk = ticket_metrics(ticket, None, self.cfg.risk.mmr).risk_amount
            side = "LONG" if ticket.side.value == "long" else "SHORT"
            lines += [
                f"{side} {ticket.symbol}",
                f"Giriş (limit): {notify.num(ticket.entry)} | Stop: {notify.num(ticket.stop)} | "
                f"Hedef: {notify.num(ticket.take_profit)}",
                f"Miktar: {notify.num(ticket.qty)} | Kaldıraç: {notify.num(ticket.leverage)}x",
                f"Risk (stop olursa): {notify.money(risk)} {currency}",
            ]
        orders = result.get("orders") or []
        if orders:
            lines.append("Gönderilen emirler:")
            lines += [f"  {o['role']} {o['side']} {notify.num(o['qty'])} @ {notify.num(o['price'])} [{o['status']}]"
                      for o in orders]
        lines.append(f"Giriş {self.cfg.execution.entry_expiry_minutes} dk içinde dolmazsa ya da fiyat önce hedefe "
                     "giderse emir iptal edilir.")
        lines.append(f"Bilet: {ticket_id}")
        return "\n".join(lines)

    def _reject(self, ticket_id: str) -> tuple[str, str]:
        try:
            actions.dismiss(self.cfg, self.live, {"ticket_id": ticket_id}, source="Telegram")
        except actions.ActionError as exc:
            return "Reddedilemedi", f"❌ Reddedilemedi: {exc.message}"
        return "Reddedildi", f"✖ Reddedildi: bilet {ticket_id} kapatıldı; hiçbir emir gönderilmedi."

    def _on_message(self, message: dict[str, Any], journal: Journal) -> None:
        sender = (message.get("from") or {}).get("id")
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if not (sender == self.user_id and chat_id == self.user_id and chat.get("type") == "private"):
            # No reply: nothing about the account goes to a group, and strangers cannot queue replies.
            self._log(f"Telegram: yetkisiz mesaj yok sayıldı (kullanıcı {sender}, sohbet {chat_id}).")
            return
        words = str(message.get("text") or "").strip().split()
        command = words[0].split("@", 1)[0].lstrip("/").lower() if words else ""
        if command == "durum":
            reply = self.status_text()
        elif command == "godkapat":
            with self._lock:
                reply = self._god_off()
        else:
            reply = HELP
        self._reply(chat_id, reply)

    def status_text(self) -> str:
        state = panel.build_state(self.cfg, live=self.live, venue=lambda: panel._venue_broker(self.cfg, self.live))
        moment = _now().astimezone(notify.ISTANBUL)
        equity = state["risk"]["equity"]
        lines = [
            f"Durum ({moment:%d.%m %H:%M}, Türkiye saati)",
            f"Hesap: {state['account']['label']}",
            f"Özsermaye: {notify.money(equity) if equity is not None else 'henüz kayıt yok'}",
        ]
        goal = state["goal"]
        if goal.get("enabled"):
            lines.append(
                f"Hedef sermayesi (sanal): {notify.money(goal['equity'])} / hedef {notify.money(goal['target'])} "
                f"(ilerleme %{goal['progress_pct']:.0f})"
            )
        open_tickets = state["open_tickets"]
        positions = sum(1 for t in open_tickets if t["status"] == "open")
        lines.append(f"Açık pozisyon: {positions} (dolmayı bekleyen giriş: {len(open_tickets) - positions})")
        lines.append(f"God mode: {'AÇIK (ajan onaysız işlem açıyor)' if state['god'].get('on') else 'kapalı'}")
        awaiting = state["awaiting"]
        lines.append(f"Onay bekleyen bilet: {len(awaiting)}")
        lines += [f"  {t['side'].upper()} {t['symbol']} ({t['id']})" for t in awaiting[:5]]
        watch = state["watch"]
        lines.append("İzleme: " + ("çalışıyor" if watch.get("alive") else "durmuş görünüyor"))
        lines.append(f"Yanıtlayan: {host_name()}")
        return "\n".join(lines)

    def _god_off(self) -> str:
        where = f"\nYanıtlayan: {host_name()} ({panel.account_info(self.cfg, self.live)['label']})"
        try:
            _, was_on = god.switch_off(self.cfg, "kullanıcı kapattı")
        except filelock.LockBusy:
            return "God mode kapatılamadı: durum şu an başka bir işlemce güncelleniyor; /godkapat'ı yeniden gönderin." + where
        if not was_on:
            return "God mode zaten kapalı; ajan her işlem için onay bekliyor." + where
        return ("God mode kapatıldı. Ajan artık her işlem için onay bekleyecek. Açık pozisyonlar ve stopları "
                "yerinde kaldı. Yeniden açmak yalnızca bilgisayardaki panelden yapılır." + where)

    # --- Bot API calls ----------------------------------------------------------------------------------------

    def _answer(self, query: dict[str, Any], text: str) -> None:
        try:
            self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": text[:200]})
        except TelegramApiError as exc:
            self._log(f"Telegram düğme cevabı gönderilemedi ({exc}).")

    def _clear_buttons(self, chat_id: int | str, message_id: int) -> None:
        self.api.call("editMessageReplyMarkup",
                      {"chat_id": chat_id, "message_id": message_id, "reply_markup": notify.inline_keyboard(())})

    def _reply(self, chat_id: int | str, text: str, reply_to: int | None = None) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text[:notify.TELEGRAM_LIMIT],
                                   "disable_web_page_preview": True}
        if reply_to is not None:
            payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        try:
            self.api.call("sendMessage", payload)
        except TelegramApiError as exc:
            self._log(f"Telegram cevabı gönderilemedi ({exc}).")


def _bullet(text: str) -> str:
    stripped = text.strip()
    return stripped if stripped.startswith("-") else f"- {stripped}"
