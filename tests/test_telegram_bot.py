"""Telegram "Onayla / Reddet" buttons: alerts carry them, the poller acts on them. No network: the
Bot API is a fake opener."""

import json
import threading
import time
import urllib.error
from datetime import UTC, datetime, timedelta

import pytest

from tradeagent import actions, cli, god, notify, telegram_bot
from tradeagent.brokers.paper import PaperBroker
from tradeagent.config import load_config
from tradeagent.journal import Journal
from tests.test_cli import StubMarketData, scanned_ticket_id, ticket_status, write_config

TOKEN = "123456:SECRET-TOKEN-VALUE"
USER = 4242
STRANGER = 777
GOAL = "goal:\n  start_capital: 100\n  target: 1000\n  since: '2026-11-26'\n"


class FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeTelegram:
    """The Bot API as an opener: records every call; getUpdates serves queued batches."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.batches: list[list[dict]] = []
        self.errors: dict[str, list[Exception]] = {}
        self.polled = threading.Event()
        self._next_id = 500

    def __call__(self, request, timeout):
        assert request.full_url.startswith(f"https://api.telegram.org/bot{TOKEN}/")
        method = request.full_url.rsplit("/", 1)[1]
        payload = json.loads(request.data or b"{}")
        self.calls.append((method, payload))
        queued = self.errors.get(method)
        if queued:
            raise queued.pop(0)
        if method == "getUpdates":
            self.polled.set()
            result = self.batches.pop(0) if self.batches else []
        elif method == "sendMessage":
            self._next_id += 1
            result = {"message_id": self._next_id, "chat": {"id": payload.get("chat_id")}}
        else:
            result = True
        return FakeResponse({"ok": True, "result": result})

    def of(self, method: str) -> list[dict]:
        return [payload for name, payload in self.calls if name == method]

    def texts(self) -> list[str]:
        return [p["text"] for p in self.of("sendMessage")]


def press(update_id: int, data: str, *, sender: int = USER, message_id: int = 10) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": {"id": sender, "is_bot": False, "first_name": "Ada"},
            "message": {"message_id": message_id, "chat": {"id": USER, "type": "private"}},
            "data": data,
        },
    }


def text(update_id: int, body: str, *, sender: int = USER) -> dict:
    return {
        "update_id": update_id,
        "message": {"message_id": 50 + update_id, "from": {"id": sender}, "chat": {"id": sender, "type": "private"},
                    "text": body},
    }


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    monkeypatch.setattr(StubMarketData, "price", None)
    monkeypatch.setattr(cli, "MarketData", StubMarketData)
    for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCEUSDM_API_KEY", "BINANCEUSDM_API_SECRET",
                 "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_APPROVALS"):
        monkeypatch.delenv(name, raising=False)
    return write_config(tmp_path, extra=GOAL)


@pytest.fixture
def api():
    return FakeTelegram()


@pytest.fixture
def logs():
    return []


def make_bot(config_path, api, logs, **kwargs):
    return telegram_bot.TelegramApprovals(load_config(config_path), False, TOKEN, USER, opener=api, log=logs.append,
                                          **kwargs)


def poll(bot, config_path) -> int:
    journal = Journal(load_config(config_path).journal_path)
    try:
        return bot.poll_once(journal)
    finally:
        journal.close()


def brackets(config_path) -> int:
    return len(PaperBroker(load_config(config_path).paper_state_path).brackets)


# --- the alert carries the buttons --------------------------------------------------------------------------


def test_ticket_buttons_are_approve_and_reject_with_short_callback_data():
    (row,) = notify.ticket_buttons("t-abc123")
    assert row == (("✅ Onayla", "ok:t-abc123"), ("✖ Reddet", "no:t-abc123"))


def test_callback_data_over_64_bytes_is_refused():
    with pytest.raises(ValueError):
        notify.Alert("a", "b", buttons=((("x", "ok:" + "x" * 70),),))


def test_telegram_sends_buttons_as_an_inline_keyboard_and_reports_the_message_id():
    api = FakeTelegram()
    seen = []
    notifier = notify.TelegramNotifier(TOKEN, str(USER), opener=api, on_sent=lambda *a: seen.append(a))
    alert = notify.Alert("Başlık", "Gövde", buttons=notify.ticket_buttons("t-1"))
    notifier.send(alert)
    (payload,) = api.of("sendMessage")
    assert payload["reply_markup"] == {"inline_keyboard": [[
        {"text": "✅ Onayla", "callback_data": "ok:t-1"}, {"text": "✖ Reddet", "callback_data": "no:t-1"}]]}
    assert notifier.last_message_id == 501
    assert seen == [(alert, str(USER), 501)]


def test_alert_without_buttons_has_no_reply_markup():
    api = FakeTelegram()
    notify.TelegramNotifier(TOKEN, str(USER), opener=api).send(notify.Alert("a", "b"))
    (payload,) = api.of("sendMessage")
    assert "reply_markup" not in payload


def test_other_channels_ignore_buttons(tmp_path, capsys):
    alert = notify.Alert("Başlık", "Gövde", buttons=notify.ticket_buttons("t-1"))
    notify.ConsoleNotifier().send(alert)
    notify.FileNotifier(tmp_path / "alerts.jsonl").send(alert)
    assert "Gövde" in capsys.readouterr().out


def test_approvals_switch_reads_the_environment():
    assert notify.telegram_approvals_enabled({}) is True
    assert notify.telegram_approvals_enabled({"TELEGRAM_APPROVALS": "true"}) is True
    for off in ("false", "0", "hayır", "kapalı", "off"):
        assert notify.telegram_approvals_enabled({"TELEGRAM_APPROVALS": off}) is False


def test_only_a_private_chat_id_can_approve():
    assert telegram_bot.private_user_id("4242") == 4242
    assert telegram_bot.private_user_id("-100123") is None  # a group
    assert telegram_bot.private_user_id("abc") is None


class Inbox:
    name = "test"

    def __init__(self):
        self.alerts: list[notify.Alert] = []

    def send(self, alert):
        self.alerts.append(alert)


@pytest.fixture
def inbox(monkeypatch):
    box = Inbox()
    monkeypatch.setattr(cli.notify, "notifiers_from_env", lambda *a, **k: [box])
    return box


def trade_alerts(box: Inbox) -> list[notify.Alert]:
    return [a for a in box.alerts if "BTC/USDT" in a.title]


def watch_once(config_path, *extra: str) -> int:
    return cli.main(["--config", str(config_path), "watch", "--symbols", "BTC/USDT", "--once", *extra])


def test_awaiting_alert_has_buttons_when_telegram_approvals_are_configured(config_path, inbox, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(USER))
    assert watch_once(config_path) == 0
    (alert,) = trade_alerts(inbox)
    ticket_id = alert.buttons[0][0][1].split(":", 1)[1]
    assert alert.buttons == notify.ticket_buttons(ticket_id)
    assert "Onayla" in alert.body
    assert ticket_status(config_path, ticket_id) == "new"


def test_awaiting_alert_has_no_buttons_without_telegram(config_path, inbox):
    assert watch_once(config_path) == 0
    (alert,) = trade_alerts(inbox)
    assert alert.buttons == ()


def test_awaiting_alert_has_no_buttons_when_approvals_are_switched_off(config_path, inbox, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(USER))
    monkeypatch.setenv("TELEGRAM_APPROVALS", "false")
    assert watch_once(config_path) == 0
    (alert,) = trade_alerts(inbox)
    assert alert.buttons == ()


def test_auto_sent_alert_has_no_buttons(config_path, inbox, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(USER))
    assert watch_once(config_path, "--demo-auto") == 0
    (alert,) = trade_alerts(inbox)
    assert "otomatik" in alert.title.lower()
    assert alert.buttons == ()


def test_real_money_alert_says_so():
    class RealMoney:
        is_demo = False

    assert "GERÇEK PARA" in cli.approval_headline(RealMoney(), live=True)
    assert "GERÇEK PARA" not in cli.approval_headline(PaperBroker.__new__(PaperBroker), live=False)


def test_watch_starts_the_poller_only_when_configured(config_path, monkeypatch):
    started = []
    monkeypatch.setattr(telegram_bot.TelegramApprovals, "start", lambda self: started.append(self))
    cfg = load_config(config_path)
    assert cli.start_telegram_approvals(cfg, False) is None
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(USER))
    bot = cli.start_telegram_approvals(cfg, False)
    assert started == [bot] and bot.user_id == USER
    monkeypatch.setenv("TELEGRAM_APPROVALS", "0")
    assert cli.start_telegram_approvals(cfg, False) is None
    assert len(started) == 1


def test_watch_remembers_which_message_carries_the_buttons(config_path):
    cfg = load_config(config_path)
    api = FakeTelegram()
    store = telegram_bot.ButtonStore(cfg.data_dir)
    notifier = notify.TelegramNotifier(TOKEN, str(USER), opener=api, on_sent=store.remember)
    notifier.send(notify.Alert("a", "b", buttons=notify.ticket_buttons("t-77")))
    notifier.send(notify.Alert("no buttons", "b"))
    assert telegram_bot.ButtonStore(cfg.data_dir).items() == {"t-77": (USER, 501)}


# --- who may press ---------------------------------------------------------------------------------------------


def test_a_stranger_cannot_approve(config_path, api, logs):
    ticket_id = scanned_ticket_id(config_path)
    api.batches.append([press(1, f"ok:{ticket_id}", sender=STRANGER)])
    poll(make_bot(config_path, api, logs), config_path)
    (answer,) = api.of("answerCallbackQuery")
    assert answer["text"] == "Yetkisiz"
    assert ticket_status(config_path, ticket_id) == "new"
    assert brackets(config_path) == 0
    assert api.of("editMessageReplyMarkup") == []


def test_a_stranger_message_is_dropped_without_a_reply(config_path, api, logs):
    api.batches.append([text(1, "/godkapat", sender=STRANGER)])
    cfg = load_config(config_path)
    god.save(cfg, god.GodState(on=True, start_capital=100.0, target=1000.0))
    poll(make_bot(config_path, api, logs), config_path)
    assert api.of("sendMessage") == []
    assert any("yetkisiz mesaj" in line for line in logs)
    assert god.load(cfg).on is True


# --- approve ---------------------------------------------------------------------------------------------------


def test_approve_sends_through_the_panel_path(config_path, api, logs):
    ticket_id = scanned_ticket_id(config_path)
    api.batches.append([press(1, f"ok:{ticket_id}")])
    poll(make_bot(config_path, api, logs), config_path)
    assert ticket_status(config_path, ticket_id) == "submitted"
    assert brackets(config_path) == 1
    (answer,) = api.of("answerCallbackQuery")
    assert answer["callback_query_id"] == "cb1"
    (edit,) = api.of("editMessageReplyMarkup")
    assert edit["message_id"] == 10 and edit["reply_markup"] == {"inline_keyboard": []}
    (reply,) = api.texts()
    assert reply.startswith("✅ Emir gönderildi")
    assert "Stop" in reply and "Risk" in reply
    journal = Journal(load_config(config_path).journal_path)
    try:
        assert "Telegram" in journal.get_ticket_notes(ticket_id)
    finally:
        journal.close()


def test_pressing_twice_sends_once(config_path, api, logs):
    ticket_id = scanned_ticket_id(config_path)
    api.batches.append([press(1, f"ok:{ticket_id}"), press(2, f"ok:{ticket_id}")])
    poll(make_bot(config_path, api, logs), config_path)
    assert brackets(config_path) == 1
    first, second = api.texts()
    assert first.startswith("✅") and "artık beklemiyor" in second


def test_approve_waits_for_the_watch_and_never_sends_twice(config_path, api, logs):
    ticket_id = scanned_ticket_id(config_path)
    api.batches.append([press(1, f"ok:{ticket_id}")])
    bot = make_bot(config_path, api, logs)
    with cli.SEND_LOCK:  # the watch cycle is sending
        worker = threading.Thread(target=poll, args=(bot, config_path))
        worker.start()
        assert api.polled.wait(5)
        time.sleep(0.3)
        assert worker.is_alive() and api.of("answerCallbackQuery") == []
        actions.execute(load_config(config_path), False, {"ticket_id": ticket_id})  # the watch's send
    worker.join(10)
    assert not worker.is_alive()
    assert brackets(config_path) == 1
    (reply,) = api.texts()
    assert "artık beklemiyor" in reply


def test_hard_rule_failure_is_reported_and_nothing_is_sent(config_path, api, logs, monkeypatch):
    ticket_id = scanned_ticket_id(config_path)
    monkeypatch.setattr(StubMarketData, "price", 99.0)  # through the stop
    api.batches.append([press(1, f"ok:{ticket_id}")])
    poll(make_bot(config_path, api, logs), config_path)
    (reply,) = api.texts()
    assert reply.startswith("❌ Gönderilemedi:") and "stop" in reply
    assert ticket_status(config_path, ticket_id) == "new"
    assert brackets(config_path) == 0


def test_a_ticket_that_stopped_waiting_is_not_sent(config_path, api, logs):
    ticket_id = scanned_ticket_id(config_path)
    actions.dismiss(load_config(config_path), False, {"ticket_id": ticket_id})
    api.batches.append([press(1, f"ok:{ticket_id}")])
    poll(make_bot(config_path, api, logs), config_path)
    (reply,) = api.texts()
    assert "Bu bilet artık beklemiyor" in reply
    assert ticket_status(config_path, ticket_id) == "canceled"
    assert brackets(config_path) == 0
    assert len(api.of("editMessageReplyMarkup")) == 1


def test_an_expired_ticket_is_not_sent(config_path, api, logs, monkeypatch):
    ticket_id = scanned_ticket_id(config_path)
    later = datetime.now(UTC) + timedelta(hours=3)
    monkeypatch.setattr(telegram_bot, "_now", lambda: later)
    api.batches.append([press(1, f"ok:{ticket_id}")])
    poll(make_bot(config_path, api, logs), config_path)
    assert "artık beklemiyor" in api.texts()[0]
    assert brackets(config_path) == 0


# --- reject ----------------------------------------------------------------------------------------------------


def test_reject_dismisses_like_the_panel(config_path, api, logs):
    ticket_id = scanned_ticket_id(config_path)
    api.batches.append([press(1, f"no:{ticket_id}")])
    poll(make_bot(config_path, api, logs), config_path)
    assert ticket_status(config_path, ticket_id) == "canceled"
    assert brackets(config_path) == 0
    (reply,) = api.texts()
    assert "reddedildi" in reply.lower()
    assert len(api.of("editMessageReplyMarkup")) == 1


# --- buttons of tickets that stopped waiting elsewhere ------------------------------------------------------------


def test_buttons_disappear_when_the_ticket_is_handled_elsewhere(config_path, api, logs):
    ticket_id = scanned_ticket_id(config_path)
    cfg = load_config(config_path)
    store = telegram_bot.ButtonStore(cfg.data_dir)
    store.remember(notify.Alert("a", "b", buttons=notify.ticket_buttons(ticket_id)), str(USER), 33)
    bot = make_bot(config_path, api, logs)
    poll(bot, config_path)
    assert api.of("editMessageReplyMarkup") == []  # still waiting: buttons stay
    actions.execute(cfg, False, {"ticket_id": ticket_id})  # approved in the panel
    poll(bot, config_path)
    (edit,) = api.of("editMessageReplyMarkup")
    assert edit == {"chat_id": USER, "message_id": 33, "reply_markup": {"inline_keyboard": []}}
    assert store.items() == {}


# --- offset, errors, conflicts -----------------------------------------------------------------------------------


def test_offset_is_persisted_so_a_restart_does_not_replay_presses(config_path, api, logs):
    api.batches.append([text(10, "/yardim"), text(11, "/yardim")])
    poll(make_bot(config_path, api, logs), config_path)
    assert api.of("getUpdates")[0].get("offset") in (None, 0)
    fresh = FakeTelegram()
    poll(make_bot(config_path, fresh, logs), config_path)
    (request,) = fresh.of("getUpdates")
    assert request["offset"] == 12
    assert request["timeout"] == 25
    assert request["allowed_updates"] == ["callback_query", "message"]
    saved = json.loads((load_config(config_path).data_dir / telegram_bot.OFFSET_FILE).read_text(encoding="utf-8"))
    assert saved["offset"] == 12


def conflict() -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        f"https://api.telegram.org/bot{TOKEN}/getUpdates", 409, "Conflict", {}, None
    )


def test_conflict_with_another_poller_is_logged_once_and_backed_off(config_path, api, logs):
    delays = []
    bot = make_bot(config_path, api, logs, sleep=delays.append)
    api.errors["getUpdates"] = [conflict(), conflict(), conflict()]

    def stop_after_three(seconds):
        delays.append(seconds)
        if len(delays) == 3:
            bot.stop()

    bot._sleep = stop_after_three
    bot.run()
    assert delays == [1.0, 2.0, 4.0]
    conflicts = [line for line in logs if "yalnızca bir yerde çalıştırın" in line]
    assert len(conflicts) == 1
    assert "başka bir bilgisayarda/sunucuda" in conflicts[0]


def test_errors_back_off_up_to_a_minute_and_never_reveal_the_token(config_path, api, logs):
    delays = []
    bot = make_bot(config_path, api, logs)
    api.errors["getUpdates"] = [OSError(f"connection reset for https://api.telegram.org/bot{TOKEN}/getUpdates")
                                for _ in range(9)]

    def record(seconds):
        delays.append(seconds)
        if len(delays) == 9:
            bot.stop()

    bot._sleep = record
    bot.run()
    assert delays == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]
    assert logs and all(TOKEN not in line and "SECRET" not in line for line in logs)


def test_a_bad_update_does_not_stop_the_others(config_path, api, logs):
    ticket_id = scanned_ticket_id(config_path)
    api.batches.append([{"update_id": 1, "callback_query": {"id": "x", "from": {"id": USER}, "data": None}},
                        press(2, f"no:{ticket_id}")])
    poll(make_bot(config_path, api, logs), config_path)
    assert ticket_status(config_path, ticket_id) == "canceled"


def test_the_thread_is_a_daemon_with_its_own_journal(config_path, api, logs):
    bot = make_bot(config_path, api, logs, sleep=lambda s: None)
    api.batches.append([text(1, "/durum")])
    seen = threading.Event()
    original = bot.poll_once

    def once(journal):
        result = original(journal)
        seen.set()
        bot.stop()
        return result

    bot.poll_once = once
    thread = bot.start()
    assert thread.daemon
    assert seen.wait(10)
    thread.join(10)
    assert "Özsermaye" in api.texts()[0]


# --- text commands ------------------------------------------------------------------------------------------------


def test_durum_reports_equity_goal_positions_god_and_waiting(config_path, api, logs):
    scanned_ticket_id(config_path)
    api.batches.append([text(1, "/durum")])
    poll(make_bot(config_path, api, logs), config_path)
    (reply,) = api.texts()
    assert "Özsermaye" in reply
    assert "Hedef sermayesi" in reply and "1,000.00" in reply
    assert "Açık pozisyon" in reply
    assert "God mode: kapalı" in reply
    assert "Onay bekleyen bilet: 1" in reply


def test_godkapat_switches_god_mode_off(config_path, api, logs):
    cfg = load_config(config_path)
    actions.god_mode(cfg, False, {"on": True, "accept": True})
    api.batches.append([text(1, "/godkapat")])
    poll(make_bot(config_path, api, logs), config_path)
    assert god.load(cfg).on is False
    assert "kapatıldı" in api.texts()[0]


def test_there_is_no_remote_command_to_switch_god_mode_on(config_path, api, logs):
    cfg = load_config(config_path)
    api.batches.append([text(1, "/godac"), text(2, "/godmode on"), text(3, "/godaç")])
    poll(make_bot(config_path, api, logs), config_path)
    assert god.load(cfg).on is False
    assert all("/durum" in reply for reply in api.texts())


# --- standalone command -------------------------------------------------------------------------------------------


def test_telegram_bot_command_needs_the_settings(config_path, capsys):
    assert cli.main(["--config", str(config_path), "telegram-bot"]) == cli.EXIT_ABORTED
    assert "TELEGRAM_BOT_TOKEN" in capsys.readouterr().out


def test_telegram_bot_command_refuses_a_group_chat(config_path, capsys, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100200300")
    assert cli.main(["--config", str(config_path), "telegram-bot"]) == cli.EXIT_REJECTED
    out = capsys.readouterr().out
    assert "özel sohbet" in out and TOKEN not in out


def test_telegram_bot_command_runs_the_poller_in_the_foreground(config_path, capsys, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(USER))
    ran = []
    monkeypatch.setattr(telegram_bot.TelegramApprovals, "run", lambda self: ran.append((self.user_id, self.live)))
    assert cli.main(["--config", str(config_path), "telegram-bot", "--live"]) == cli.EXIT_OK
    assert ran == [(USER, True)]
    assert TOKEN not in capsys.readouterr().out
