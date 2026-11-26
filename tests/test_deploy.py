"""The 24/7 server kit (deploy/, scripts/*.ps1, docs/SUNUCU.md): units match the CLI, scripts are safe.

No network and no root: shell scripts are syntax-checked with ``bash -n`` (and shellcheck when it is
installed); ``deploy/backup.sh`` is run for real against a temporary SQLite journal.
"""

import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from tradeagent import cli, panel

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
UNITS = DEPLOY / "systemd"
SCRIPTS = ROOT / "scripts"
SHELL_SCRIPTS = [DEPLOY / "install.sh", DEPLOY / "update.sh", DEPLOY / "backup.sh"]
SERVICES = ["tradeagent-watch.service", "tradeagent-panel.service"]
WINDOWS_HELPERS = ["Open-ServerPanel.ps1", "Send-ToServer.ps1", "Disable-LocalWatch.ps1"]

APP = "/opt/tradeagent/app"
VENV_TRADEAGENT = "/opt/tradeagent/venv/bin/tradeagent"


def read_unit(name: str) -> dict[str, list[str]]:
    """``key -> [values]`` of a systemd unit (keys may repeat; sections are not kept apart)."""
    values: dict[str, list[str]] = {}
    for raw in (UNITS / name).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        key, _, value = line.partition("=")
        values.setdefault(key.strip(), []).append(value.strip())
    return values


def exec_args(name: str) -> list[str]:
    (exec_start,) = read_unit(name)["ExecStart"]
    argv = shlex.split(exec_start)
    assert argv[0] == VENV_TRADEAGENT, "the venv's console script, not python -m (cwd would shadow the package)"
    return argv[1:]


def find_bash() -> str | None:
    """Git Bash on Windows (never WSL's System32 bash), plain bash elsewhere."""
    if sys.platform == "win32":
        for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
            if Path(candidate).is_file():
                return candidate
        found = shutil.which("bash")
        if found and "system32" not in found.lower() and "windowsapps" not in found.lower():
            return found
        return None
    return shutil.which("bash")


BASH = find_bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="bash yok")


# --- systemd units follow the real CLI ----------------------------------------------------------------------


@pytest.mark.parametrize("name", SERVICES)
def test_every_exec_start_parses_with_the_real_cli(name):
    args = cli.build_parser().parse_args(exec_args(name))
    assert args.config == Path(f"{APP}/config.yaml")


def test_watch_unit_runs_the_same_watch_as_the_windows_task():
    # docs/DEMO-HESAP.md: install-watch-task.ps1 -Universe -Live -DemoAuto -Tf "5m,15m"
    args = cli.build_parser().parse_args(exec_args("tradeagent-watch.service"))
    assert args.command == "watch"
    assert args.universe and args.symbols is None
    assert args.tf == "5m,15m" and args.htf == "1d"
    assert args.live and args.demo_auto
    assert args.no_desktop, "a server has no Windows desktop"
    assert not args.once, "systemd keeps the loop running; --once would exit and restart every 15 s"


def test_panel_unit_serves_the_live_panel_on_the_default_port_without_a_browser():
    args = cli.build_parser().parse_args(exec_args("tradeagent-panel.service"))
    assert args.command == "panel"
    assert args.live and args.no_browser
    assert args.port == panel.DEFAULT_PORT == 8765


@pytest.mark.parametrize("name", SERVICES)
def test_units_restart_forever_as_the_tradeagent_user(name):
    unit = read_unit(name)
    assert unit["Restart"] == ["always"]
    assert unit["RestartSec"] == ["15"]
    assert unit["StartLimitIntervalSec"] == ["0"], "never give up restarting"
    assert unit["User"] == ["tradeagent"] and unit["Group"] == ["tradeagent"]
    assert unit["WorkingDirectory"] == [APP]
    assert "PYTHONUNBUFFERED=1" in unit["Environment"]
    assert unit["WantedBy"] == ["multi-user.target"], "starts at boot"
    assert "network-online.target" in unit["After"][0] and "network-online.target" in unit["Wants"][0]


@pytest.mark.parametrize("name", SERVICES)
def test_units_are_hardened_and_write_only_to_data(name):
    unit = read_unit(name)
    assert unit["NoNewPrivileges"] == ["yes"]
    assert unit["ProtectSystem"] == ["strict"]
    assert unit["PrivateTmp"] == ["yes"]
    assert unit["ReadWritePaths"] == [f"{APP}/data"]
    assert unit["UMask"] == ["0077"]


@pytest.mark.parametrize("name", SERVICES)
def test_units_do_not_start_without_config_and_env(name):
    unit = read_unit(name)
    assert sorted(unit["ConditionPathExists"]) == sorted([f"{APP}/config.yaml", f"{APP}/.env"])


def test_backup_timer_runs_the_backup_daily():
    timer = read_unit("tradeagent-backup.timer")
    assert timer["OnCalendar"] == ["daily"] and timer["Persistent"] == ["true"]
    assert timer["WantedBy"] == ["timers.target"]
    service = read_unit("tradeagent-backup.service")
    assert service["Type"] == ["oneshot"] and service["User"] == ["tradeagent"]
    assert service["ExecStart"] == [f"/bin/bash {APP}/deploy/backup.sh"], "works even without the executable bit"


def test_install_copies_every_unit_file():
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    units = sorted(path.name for path in UNITS.iterdir())
    assert units == sorted([*SERVICES, "tradeagent-backup.service", "tradeagent-backup.timer"])
    for unit in units:
        assert unit in install


# --- shell scripts ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("script", SHELL_SCRIPTS, ids=lambda path: path.name)
def test_shell_scripts_are_strict_and_lf_only(script):
    raw = script.read_bytes()
    assert b"\r" not in raw, "CRLF breaks bash on the server (.gitattributes keeps *.sh LF)"
    lines = [line for line in raw.decode("utf-8").splitlines() if line.strip() and not line.startswith("#")]
    assert raw.startswith(b"#!/usr/bin/env bash\n")
    assert lines[0] == "set -euo pipefail"


@pytest.mark.parametrize("name", sorted(path.name for path in UNITS.glob("*")))
def test_unit_files_are_lf_only(name):
    assert b"\r" not in (UNITS / name).read_bytes()


def test_gitattributes_keep_server_files_lf():
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert re.search(r"^\*\.sh\s+text\s+eol=lf$", attributes, re.M)
    assert re.search(r"^deploy/systemd/\*\s+text\s+eol=lf$", attributes, re.M)


@pytest.mark.parametrize("script", SHELL_SCRIPTS, ids=lambda path: path.name)
def test_shell_scripts_never_print_secrets(script):
    text = script.read_text(encoding="utf-8")
    for pattern in (
        r"\bcat\b[^\n|;]*\.env\b",
        r"\b(head|tail|less|more|grep|awk|sed)\b[^\n|;]*\.env\b",
        r"\$\(<[^)]*\.env",
        r"^\s*(source|\.)\s+[^\n]*\.env\b",
        r"\bset\s+-x\b",
        r"\benv\s*$",
        r"\bprintenv\b",
    ):
        assert not re.search(pattern, text, re.M), pattern


def test_install_requires_the_python_version_of_pyproject():
    requires = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["requires-python"]
    major, minor = re.fullmatch(r">=(\d+)\.(\d+)", requires).groups()
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    assert f'MIN_PYTHON="{major}.{minor}"' in install


def test_install_firewall_allows_only_ssh():
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    allows = re.findall(r"^\s*ufw\s+allow\s+(.+)$", install, re.M)
    assert allows and all("8765" not in rule for rule in allows)
    assert all("ssh" in rule.lower() or "$port/tcp" in rule for rule in allows), allows
    assert "ufw default deny incoming" in install
    assert "ufw --force enable" in install


def test_install_sets_up_the_required_pieces():
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    for needle in (
        "timedatectl set-timezone",
        "chrony",
        "python3",
        "useradd",
        "/opt/tradeagent/.ssh/id_ed25519",
        "Deploy keys",
        "REPO_URL",
        "unattended-upgrades",
        "chmod 600",
        "systemctl enable",
        "journalctl -u tradeagent-watch -f",
        "Send-ToServer.ps1",
    ):
        assert needle in install, needle


def test_install_refuses_to_start_without_config_and_env():
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    guard = install.index("missing_secrets")
    start = install.index("systemctl restart tradeagent-watch")
    assert guard < start


def test_update_pulls_installs_and_restarts():
    update = (DEPLOY / "update.sh").read_text(encoding="utf-8")
    for needle in ("pull --ff-only", "pip install", "systemctl restart tradeagent-watch tradeagent-panel", "systemctl status"):
        assert needle in update, needle


@needs_bash
@pytest.mark.parametrize("script", SHELL_SCRIPTS, ids=lambda path: path.name)
def test_shell_scripts_parse(script):
    result = subprocess.run([BASH, "-n", script.as_posix()], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert result.returncode == 0, result.stderr


@needs_bash
def test_install_helpers_hide_url_credentials_and_check_the_python_version(tmp_path):
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    helpers = "\n".join(re.findall(r"^(?:shown_url|python_ok)\(\) .*$", install, re.M))
    python = Path(sys.executable).as_posix()
    probe = tmp_path / "probe.sh"
    probe.write_bytes(
        (
            f"{helpers}\n"
            'shown_url "https://user:secret-token@example.com/owner/repo"\n'
            'shown_url "git@example.com:owner/repo"\n'
            f'MIN_PYTHON="{sys.version_info.major}.{sys.version_info.minor}"\n'
            f'python_ok "{python}" && echo current-ok\n'
            'MIN_PYTHON="3.99"\n'
            f'python_ok "{python}" || echo newer-required\n'
        ).encode("utf-8")
    )
    result = subprocess.run([BASH, probe.as_posix()], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert result.stdout.splitlines() == [
        "https://example.com/owner/repo",
        "git@example.com:owner/repo",
        "current-ok",
        "newer-required",
    ], result.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck yok")
@pytest.mark.parametrize("script", SHELL_SCRIPTS, ids=lambda path: path.name)
def test_shellcheck_is_clean(script):
    result = subprocess.run(["shellcheck", "-S", "warning", str(script)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert result.returncode == 0, result.stdout


def make_journal(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, r REAL)")
        db.executemany("INSERT INTO trades (r) VALUES (?)", [(1.5,), (-1.0,)])
    db.close()


def run_backup(app: Path, backups: Path) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "APP_DIR": app.as_posix(),
        "BACKUP_DIR": backups.as_posix(),
        "PYTHON": Path(sys.executable).as_posix(),
    }
    return subprocess.run([BASH, (DEPLOY / "backup.sh").as_posix()], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


@needs_bash
def test_backup_copies_the_journal_and_keeps_14_days(tmp_path):
    app, backups = tmp_path / "app", tmp_path / "backups"
    make_journal(app / "data" / "journal.sqlite")
    backups.mkdir()
    old = backups / "journal-2026-01-01_000000.sqlite"
    recent = backups / "journal-2026-11-20_000000.sqlite"
    unrelated = backups / "notes.txt"
    for path in (old, recent, unrelated):
        path.write_text("x", encoding="utf-8")
    month_ago = time.time() - 30 * 86400
    os.utime(old, (month_ago, month_ago))
    os.utime(unrelated, (month_ago, month_ago))

    result = run_backup(app, backups)

    assert result.returncode == 0, result.stdout + result.stderr
    fresh = [path for path in backups.glob("journal-*.sqlite") if path not in (old, recent)]
    assert len(fresh) == 1
    with sqlite3.connect(fresh[0]) as db:
        assert db.execute("SELECT count(*) FROM trades").fetchone() == (2,)
    db.close()
    assert not old.exists(), "older than 14 days"
    assert recent.exists() and unrelated.exists()


@needs_bash
def test_backup_without_a_journal_says_so_and_succeeds(tmp_path):
    result = run_backup(tmp_path / "app", tmp_path / "backups")
    assert result.returncode == 0, result.stderr
    assert "journal" in result.stdout.lower()
    assert not list((tmp_path / "backups").glob("journal-*"))


# --- Windows helpers ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", WINDOWS_HELPERS)
def test_windows_helpers_have_a_bom_for_windows_powershell(name):
    raw = (SCRIPTS / name).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "PowerShell 5.1 reads BOM-less UTF-8 as ANSI and garbles Turkish text"


POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell yok")
@pytest.mark.parametrize("name", WINDOWS_HELPERS)
def test_windows_helpers_parse(name):
    path = str(SCRIPTS / name).replace("'", "''")
    command = (
        "$errors = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{path}', [ref]$null, [ref]$errors) | Out-Null; "
        "if ($errors.Count) { $errors | ForEach-Object { $_.ToString() }; exit 1 }"
    )
    result = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert result.returncode == 0, result.stdout + result.stderr


def test_panel_tunnel_keeps_the_port_the_panel_checks_in_the_host_header():
    text = (SCRIPTS / "Open-ServerPanel.ps1").read_text(encoding="utf-8-sig")
    assert '"${Port}:127.0.0.1:${Port}"' in text
    assert "[int]$Port = 8765" in text
    assert "http://127.0.0.1:$Port" in text
    assert '"-N"' in text


def test_send_to_server_uploads_secrets_and_journal_and_fixes_ownership():
    text = (SCRIPTS / "Send-ToServer.ps1").read_text(encoding="utf-8-sig")
    for needle in ("config.yaml", ".env", "journal.sqlite", "scp", "chown", "tradeagent:tradeagent", "600", "systemctl stop"):
        assert needle in text, needle
    assert "Get-Content" not in text and "Write-Host $env" not in text, "never prints secrets"


def test_disable_local_watch_targets_the_installed_task():
    text = (SCRIPTS / "Disable-LocalWatch.ps1").read_text(encoding="utf-8-sig")
    installer = (SCRIPTS / "install-watch-task.ps1").read_text(encoding="utf-8-sig")
    assert '[string]$TaskName = "tradeagent-watch"' in text and '[string]$TaskName = "tradeagent-watch"' in installer
    assert "Disable-ScheduledTask" in text and "Stop-ScheduledTask" in text


# --- documentation ------------------------------------------------------------------------------------------


def test_server_guide_covers_the_beginner_path():
    guide = (ROOT / "docs" / "SUNUCU.md").read_text(encoding="utf-8")
    for needle in (
        "VPS",
        "KVM",
        "paylaşımlı",
        "Ubuntu 24.04",
        "ssh-keygen",
        "hPanel",
        "install.sh",
        "Deploy keys",
        "Send-ToServer.ps1",
        "Disable-LocalWatch.ps1",
        "Open-ServerPanel.ps1",
        "journalctl -u tradeagent-watch -f",
        "update.sh",
        "backup",
        "IP",
        "Telegram",
    ):
        assert needle in guide, needle


def test_readme_links_the_server_guide():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "7/24 sunucuda çalıştırma" in readme
    assert "docs/SUNUCU.md" in readme


def test_every_kit_file_named_in_the_guide_exists():
    guide = (ROOT / "docs" / "SUNUCU.md").read_text(encoding="utf-8")
    for name in re.findall(r"(?:deploy|scripts)/[\w./-]+\.(?:sh|ps1|service|timer)", guide):
        assert (ROOT / name).is_file(), name
