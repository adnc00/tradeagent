#!/usr/bin/env bash
# tradeagent'ı GitHub'daki son sürüme günceller ve servisleri yeniden başlatır (root olarak):
#
#   sudo bash /opt/tradeagent/app/deploy/update.sh
#
# Sistem ayarlarını (Python, güvenlik duvarı, kullanıcı) da yenilemek isterseniz install.sh'ı yeniden çalıştırın.
set -euo pipefail

APP_USER="tradeagent"
BASE_DIR="/opt/tradeagent"
APP_DIR="$BASE_DIR/app"
VENV_DIR="$BASE_DIR/venv"
UNITS=(tradeagent-watch.service tradeagent-panel.service tradeagent-backup.service tradeagent-backup.timer)
GIT_SSH_COMMAND="ssh -i $BASE_DIR/.ssh/id_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=$BASE_DIR/.ssh/known_hosts -o StrictHostKeyChecking=accept-new"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nHATA: %s\n' "$*" >&2; exit 1; }
# Run as the service user with its own HOME and working directory (root's /root is unreadable to it).
as_app() { (cd "$BASE_DIR" && runuser -u "$APP_USER" -- env HOME="$BASE_DIR" GIT_SSH_COMMAND="$GIT_SSH_COMMAND" "$@"); }
# Both services must still be running a few seconds after a restart; otherwise show why (last log lines).
services_ok() {
    local unit state ok=0
    for unit in tradeagent-watch tradeagent-panel; do
        state="$(systemctl is-active "$unit" || true)"
        if [[ "$state" == "active" ]]; then
            echo "$unit: çalışıyor"
        else
            ok=1
            echo "UYARI: $unit çalışmıyor (durum: ${state:-bilinmiyor}). Son kayıtlar:"
            journalctl -u "$unit" -n 30 --no-pager || true
        fi
    done
    return "$ok"
}

main() {
    [[ $EUID -eq 0 ]] || die "root olarak çalıştırın: sudo bash $0"
    [[ -d "$APP_DIR/.git" && -x "$VENV_DIR/bin/python" ]] || die "Önce kurulum: bash install.sh (docs/SUNUCU.md)"

    say "Kod güncelleniyor"
    local before after
    before="$(as_app git -C "$APP_DIR" rev-parse --short HEAD)"
    as_app git -C "$APP_DIR" pull --ff-only --quiet
    after="$(as_app git -C "$APP_DIR" rev-parse --short HEAD)"
    if [[ "$before" == "$after" ]]; then
        echo "Zaten güncel ($after)."
    else
        echo "Güncellendi: $before -> $after"
        as_app git -C "$APP_DIR" log --format='  %h %s' "$before..$after"
    fi

    say "Paket kuruluyor"
    as_app "$VENV_DIR/bin/python" -m pip install --quiet --upgrade "$APP_DIR"
    # Same version number after a pull: force the package itself to be rebuilt from the new code.
    as_app "$VENV_DIR/bin/python" -m pip install --quiet --no-deps --force-reinstall "$APP_DIR"

    say "systemd servisleri"
    local unit
    for unit in "${UNITS[@]}"; do
        install -m 644 "$APP_DIR/deploy/systemd/$unit" "/etc/systemd/system/$unit"
    done
    systemctl daemon-reload

    if [[ ! -f "$APP_DIR/config.yaml" || ! -f "$APP_DIR/.env" ]]; then
        echo "config.yaml veya .env yok: servisler başlatılmadı (scripts\\Send-ToServer.ps1 ile yükleyin)."
        exit 0
    fi
    say "Servisler yeniden başlatılıyor"
    systemctl restart tradeagent-watch tradeagent-panel
    sleep 10
    systemctl status --no-pager --lines=5 tradeagent-watch tradeagent-panel || true
    echo
    if ! services_ok; then
        die "Servis yeniden başlatıldı ama çalışmıyor; nedeni yukarıdaki kayıtlarda (docs/SUNUCU.md, 18. adım)."
    fi
    echo "Kayıtları izlemek için: journalctl -u tradeagent-watch -f"
}

# Everything runs from inside main: the git pull above rewrites this very file while it runs.
main "$@"
exit 0
