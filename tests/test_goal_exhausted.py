"""A goal whose allocated capital is used up says so plainly (once), instead of a cryptic "invalid equity"."""

from tradeagent import cli
from tradeagent.brokers.paper import PaperBroker
from tradeagent.config import load_config
from tradeagent.income import RealizedSummary
from tradeagent.journal import Journal
from tests.test_cli import write_config
from tests.test_god import GOAL, LIVE, Box, RealMoneyBroker


def summary(net: float) -> RealizedSummary:
    return RealizedSummary(net=net, realized=net, fees=0.0, funding=0.0, source="borsa")


def check(tmp_path, monkeypatch, net: float, *, broker=None, extra=GOAL + LIVE):
    cfg = load_config(write_config(tmp_path, mode="live", extra=extra))
    monkeypatch.setattr(cli, "account_realized", lambda *a, **k: summary(net))
    box = Box()
    journal = Journal(cfg.journal_path)
    try:
        for _ in range(2):  # every wake-up checks; the alert goes out once
            cli.goal_exhausted_alert(cfg, broker or RealMoneyBroker(), journal, [box])
    finally:
        journal.close()
    return box


def test_used_up_goal_capital_is_announced_once_with_the_numbers_and_the_way_out(tmp_path, monkeypatch, capsys):
    box = check(tmp_path, monkeypatch, -366.98)
    assert len(box.alerts) == 1
    alert = box.alerts[0]
    assert "hedef sermayesi" in alert.title.lower()
    assert "100.00" in alert.body and "-366.98" in alert.body and "-266.98" in alert.body  # money(), like other alerts
    assert "goal.since" in alert.body and "elle" in alert.body
    assert "yeni işlem açmıyor" in capsys.readouterr().out


def test_capital_left_means_no_alert(tmp_path, monkeypatch):
    assert check(tmp_path, monkeypatch, -40.0).alerts == []


def test_paper_accounts_and_disabled_goals_are_left_alone(tmp_path, monkeypatch):
    paper = PaperBroker(tmp_path / "paper.json", initial_equity=1000.0)
    assert check(tmp_path, monkeypatch, -500.0, broker=paper).alerts == []
    other = tmp_path / "x"
    other.mkdir()
    assert check(other, monkeypatch, -500.0, extra=LIVE).alerts == []
