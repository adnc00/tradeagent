"""The ``analog`` config section, the new ticket fields and their journal columns."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tradeagent.analog import AnalogConfig
from tradeagent.config import Config, ConfigError, config_keys, load_config
from tradeagent.journal import Journal
from tradeagent.models import OrderTicket

REPO = Path(__file__).resolve().parent.parent


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_code_defaults_keep_the_strategy_off():
    cfg = Config()
    assert cfg.analog.enabled is True and cfg.analog.strategy is False and cfg.analog.filter_ict is True
    assert cfg.analog.timeframes == ("5m", "15m", "30m", "1h", "4h") and cfg.analog.ks == (2, 3, 4, 5)
    assert cfg.analog.history_bars == 30000 and cfg.analog.top_n == 100 and cfg.analog.horizon_bars == 24
    assert cfg.analog.min_matches == 30 and cfg.analog.stop_percentile == 90 and cfg.analog.trail is True
    assert cfg.analog.max_symbols == 40
    assert cfg.history_path == cfg.data_dir / "history.sqlite"


def test_example_config_turns_the_strategy_on_and_documents_every_key():
    cfg = load_config(REPO / "config.example.yaml")
    assert cfg.analog.strategy is True
    text = (REPO / "config.example.yaml").read_text(encoding="utf-8")
    for key in [k.split(".", 1)[1] for k in config_keys() if k.startswith("analog.")]:
        assert f"  {key}:" in text, key


def test_values_are_read_including_integer_lists(tmp_path):
    cfg = load_config(write(tmp_path, """
analog:
  strategy: true
  filter_ict: false
  timeframes: [15m, 1h]
  ks: [3, 4]
  history_bars: 20000
  max_distance: 0.4
  stop_buffer_atr: 0.2
"""))
    assert cfg.analog.strategy and not cfg.analog.filter_ict
    assert cfg.analog.timeframes == ("15m", "1h") and cfg.analog.ks == (3, 4)
    params = cfg.analog.params()
    assert params.max_distance == 0.4 and params.stop_buffer_atr == 0.2 and params.horizon == 24


@pytest.mark.parametrize("text", [
    "analog:\n  ks: [1, 2]\n",
    "analog:\n  ks: ['3']\n",
    "analog:\n  ks: [true]\n",
    "analog:\n  timeframes: [7m]\n",
    "analog:\n  timeframes: []\n",
    "analog:\n  min_matches: 200\n",
    "analog:\n  stop_percentile: 20\n",
    "analog:\n  history_bars: 10\n",
    "analog:\n  bogus: 1\n",
    "analog:\n  strategy: yes please\n",
])
def test_invalid_analog_settings_are_rejected(tmp_path, text):
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, text))


def test_analog_config_validates_directly():
    with pytest.raises(ValueError):
        AnalogConfig(top_n=5)


def make_ticket(**overrides) -> OrderTicket:
    fields = dict(id="t-a1", setup_id="analog:1h:k3:abc", symbol="BTC/USDT:USDT", side="long", entry=100.0, stop=98.0,
                  targets=[103.0], qty=1.0, leverage=2.0, risk_pct=0.5, fee_rate=0.0005, market="futures",
                  timeframe="1h", reason="benzer mum", created_at=datetime.now(UTC))
    fields.update(overrides)
    return OrderTicket(**fields)


def test_ticket_trailing_fields_and_analog_summary_survive_the_journal(tmp_path):
    journal = Journal(tmp_path / "j.sqlite")
    try:
        summary = {"kind": "strategy", "count": 84, "hit_rate": 0.45, "matches": [1, 2, 3]}
        journal.save_ticket(make_ticket(trail_pct=0.8, trail_activation=101.5, analog=summary))
        stored = journal.get_ticket("t-a1")
        assert stored.trail_pct == 0.8 and stored.trail_activation == 101.5
        assert stored.analog == summary
        plain = make_ticket(id="t-plain")
        journal.save_ticket(plain)
        again = journal.get_ticket("t-plain")
        assert again.trail_pct is None and again.trail_activation is None and again.analog is None
    finally:
        journal.close()


def test_save_ticket_never_overwrites_an_existing_one(tmp_path):
    journal = Journal(tmp_path / "j.sqlite")
    try:
        journal.save_ticket(make_ticket())
        journal.set_ticket_status("t-a1", "submitted")
        journal.save_ticket(make_ticket(entry=50.0))
        assert journal.get_ticket("t-a1").entry == 100.0
    finally:
        journal.close()


def test_an_old_journal_gets_the_new_columns(tmp_path):
    path = tmp_path / "old.sqlite"
    Journal(path).close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE tickets DROP COLUMN trail_pct")
    conn.execute("ALTER TABLE tickets DROP COLUMN trail_activation")
    conn.execute("ALTER TABLE tickets DROP COLUMN analog")
    conn.commit()
    conn.close()
    journal = Journal(path)
    try:
        journal.save_ticket(make_ticket(trail_pct=1.0, trail_activation=102.0))
        assert journal.get_ticket("t-a1").trail_pct == 1.0
    finally:
        journal.close()
