"""Telegram poller safety: one poller per bot (loud when there are two), only the user's private chat,
and an approval of unknown outcome never reads as "not sent". No network: the Bot API is a fake opener."""

import socket
import sqlite3

import pytest

from tradeagent import actions, cli, god, notify, telegram_bot
from tradeagent.brokers.base import OrderStateUnknown
from tradeagent.brokers.paper import PaperBroker
from tradeagent.config import load_config
from tradeagent.journal import Journal
from tests.test_cli import scanned_ticket_id, ticket_status
from tests.test_telegram_bot import (  # noqa: F401  (fixtures)
    STRANGER,
    TOKEN,
    USER,
    FakeTelegram,
    api,
    brackets,
    config_path,
    conflict,
    logs,
    make_bot,
    poll,
    press,
    text,
)

HOST = socket.gethostname()


# --- two pollers ---------------------------------------------------------------------------------------------


def test_poller_switch_reads_the_environment():
    assert notify.telegram_poller_enabled({}) is True
    assert notify.telegram_poller_enabled({"TELEGRAM_POLLER": "true"}) is True
    for off in ("false", "0", "hayır", "kapalı", "off"):
        assert notify.telegram_poller_enabled({"TELEGRAM_POLLER": off}) is False


def test_a_second_poller_on_the_same_data_dir_is_refused(config_path, api, logs):
    first = make_bot(config_path, api, logs)
    first.claim()
    try:
        with pytest.raises(telegram_bot.PollerBusy):
            make_bot(config_path, api, logs).start()
        second = make_bot(config_path, api, logs)
        second.run()  # refuses at once instead of polling
        assert api.of("getUpdates") == []
        assert any("zaten" in line for line in logs)
    finally:
        first.release()
    third = make_bot(config_path, api, logs)
    third.claim()
    third.release()


def test_watch_does_not_start_a_second_poller(config_path, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(USER))
    cfg = load_config(config_path)
    holder = telegram_bot.TelegramApprovals(cfg, False, TOKEN, USER, opener=FakeTelegram())
    holder.claim()
    try:
        assert cli.start_telegram_approvals(cfg, False) is None
    finally:
        holder.release()
    assert "zaten" in capsys.readouterr().out


def test_telegram_bot_command_refuses_when_a_poller_already_runs(config_path, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(USER))
    holder = telegram_bot.TelegramApprovals(load_config(config_path), False, TOKEN, USER, opener=FakeTelegram())
    holder.claim()
    try:
        assert cli.main(["--config", str(config_path), "telegram-bot"]) == cli.EXIT_ABORTED
    finally:
        holder.release()
    out = capsys.readouterr().out
    assert "zaten" in out and TOKEN not in out


def test_poller_switch_off_keeps_watch_from_polling(config_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(USER))
    monkeypatch.setenv("TELEGRAM_POLLER", "false")
    started, sent = [], []
    monkeypatch.setattr(telegram_bot.TelegramApprovals, "start", lambda self: started.append(self))
    monkeypatch.setattr(cli, "watch_cycle", lambda *a, **k: 0)
    monkeypatch.setattr(cli, "_send", lambda channels, alert: sent.append(alert))

    def stop(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_sleep", stop)
    assert cli.main(["--config", str(config_path), "watch", "--symbols", "BTC/USDT"]) == cli.EXIT_OK
    assert started == []
    assert "TELEGRAM_POLLER" in sent[0].body


def test_telegram_bot_command_honours_the_poller_switch(config_path, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(USER))
    monkeypatch.setenv("TELEGRAM_POLLER", "false")
    ran = []
    monkeypatch.setattr(telegram_bot.TelegramApprovals, "run", lambda self: ran.append(self))
    assert cli.main(["--config", str(config_path), "telegram-bot"]) == cli.EXIT_ABORTED
    assert ran == [] and "TELEGRAM_POLLER" in capsys.readouterr().out


def test_a_conflict_is_told_to_the_user_once_with_the_host(config_path, api, logs):
    delays = []
    bot = make_bot(config_path, api, logs)
    api.errors["getUpdates"] = [conflict()]
    rounds = []

    def record(seconds):
        delays.append(seconds)

    original = bot.poll_once

    def counted(journal):
        rounds.append(1)
        if len(rounds) == 4:
            bot.stop()
        if len(rounds) == 3:
            api.errors["getUpdates"] = [conflict()]  # the other poller is still there after a success
        return original(journal)

    bot._sleep = record
    bot.poll_once = counted
    bot.run()
    warnings = [t for t in api.texts() if "iki yerde" in t]
    assert len(warnings) == 1
    assert HOST in warnings[0]
    assert api.of("sendMessage")[0]["chat_id"] == USER


def test_durum_and_godkapat_name_the_answering_host(config_path, api, logs):
    cfg = load_config(config_path)
    actions.god_mode(cfg, False, {"on": True, "accept": True})
    api.batches.append([text(1, "/durum"), text(2, "/godkapat")])
    poll(make_bot(config_path, api, logs), config_path)
    status, off = api.texts()
    assert f"Yanıtlayan: {HOST}" in status and f"Yanıtlayan: {HOST}" in off
    assert god.load(cfg).on is False


def test_install_task_stops_a_leftover_watch():
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] / "scripts" / "install-watch-task.ps1").read_text(encoding="utf-8-sig")
    assert "Stop-Process" in script and "Win32_Process" in script


def test_server_unit_keeps_its_poller_whatever_the_copied_env_says():
    from tests.test_deploy import read_unit

    assert "TELEGRAM_POLLER=true" in read_unit("tradeagent-watch.service")["Environment"]


# --- only the user's private chat -------------------------------------------------------------------------------


def group_text(update_id: int, body: str, *, sender: int = USER) -> dict:
    return {
        "update_id": update_id,
        "message": {"message_id": 70 + update_id, "from": {"id": sender},
                    "chat": {"id": -100555, "type": "supergroup"}, "text": body},
    }


def test_durum_in_a_group_reveals_nothing(config_path, api, logs):
    api.batches.append([group_text(1, "/durum"), group_text(2, "merhaba")])
    poll(make_bot(config_path, api, logs), config_path)
    assert api.of("sendMessage") == []
    assert any("yok sayıldı" in line for line in logs)


def test_godkapat_in_a_group_does_nothing(config_path, api, logs):
    cfg = load_config(config_path)
    actions.god_mode(cfg, False, {"on": True, "accept": True})
    api.batches.append([group_text(1, "/godkapat")])
    poll(make_bot(config_path, api, logs), config_path)
    assert god.load(cfg).on is True
    assert api.of("sendMessage") == []


def test_strangers_get_no_reply_at_all(config_path, api, logs):
    api.batches.append([text(i, "/durum", sender=STRANGER) for i in range(1, 6)])
    poll(make_bot(config_path, api, logs), config_path)
    assert api.of("sendMessage") == []


def test_a_press_on_a_message_outside_the_private_chat_is_refused(config_path, api, logs):
    ticket_id = scanned_ticket_id(config_path)
    update = press(1, f"ok:{ticket_id}")
    update["callback_query"]["message"]["chat"] = {"id": -100555, "type": "supergroup"}
    api.batches.append([update])
    poll(make_bot(config_path, api, logs), config_path)
    (answer,) = api.of("answerCallbackQuery")
    assert answer["text"] == "Yetkisiz"
    assert ticket_status(config_path, ticket_id) == "new"
    assert brackets(config_path) == 0


# --- an approval of unknown outcome ------------------------------------------------------------------------------


def test_unknown_outcome_is_not_reported_as_not_sent(config_path, api, logs, monkeypatch):
    ticket_id = scanned_ticket_id(config_path)

    def lost(self, ticket):
        raise OrderStateUnknown("bağlantı koptu")

    monkeypatch.setattr(PaperBroker, "place_bracket", lost)
    api.batches.append([press(1, f"ok:{ticket_id}")])
    poll(make_bot(config_path, api, logs), config_path)
    (answer,) = api.of("answerCallbackQuery")
    assert "BELİRSİZ" in answer["text"]
    (reply,) = api.texts()
    assert "DURUM BELİRSİZ" in reply and "borsayı kontrol edin" in reply
    assert "Gönderilemedi" not in reply
    assert ticket_status(config_path, ticket_id) == "unknown"


def test_unknown_outcome_lists_the_orders_that_went_out(config_path, api, logs, monkeypatch):
    ticket_id = scanned_ticket_id(config_path)

    def broken(self, *args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Journal, "mark_submitted", broken)
    api.batches.append([press(1, f"ok:{ticket_id}")])
    poll(make_bot(config_path, api, logs), config_path)
    (reply,) = api.texts()
    assert "DURUM BELİRSİZ" in reply and "Gönderilemedi" not in reply
    assert "stop" in reply and "entry" in reply
    assert brackets(config_path) == 1
