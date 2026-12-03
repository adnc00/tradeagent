#!/usr/bin/env bash
# tradeagent sunucu kurulumu (Ubuntu 24.04 / 22.04, root olarak). Tekrar tekrar çalıştırmak güvenlidir.
#
#   bash install.sh
#
# Yaptıkları: saat dilimi ve saat eşitleme (Binance saati kayık istekleri reddeder), Python 3.14 + git,
# "tradeagent" sistem kullanıcısı (/opt/tradeagent), depoyu indirme/güncelleme (özel depo: salt okunur
# GitHub deploy key), sanal ortam ve paket, data/ ve dosya izinleri, systemd servisleri, güvenlik duvarı
# (yalnızca SSH), otomatik güvenlik güncellemeleri. config.yaml ve .env yüklenmeden servisleri başlatmaz.
#
# İsteğe bağlı ortam değişkenleri:
#   REPO_URL     depo adresi (varsayılan: git@github.com:adnc00/tradeagent.git, deploy key ile)
#   REPO_BRANCH  dal (varsayılan: main)
#   TIMEZONE     saat dilimi (varsayılan: Europe/Istanbul)
# Rehber: docs/SUNUCU.md
set -euo pipefail

APP_USER="tradeagent"
BASE_DIR="/opt/tradeagent"
APP_DIR="$BASE_DIR/app"
VENV_DIR="$BASE_DIR/venv"
BACKUP_DIR="$BASE_DIR/backups"
SSH_DIR="$BASE_DIR/.ssh"
DEPLOY_KEY="/opt/tradeagent/.ssh/id_ed25519"
DEFAULT_REPO_URL="git@github.com:adnc00/tradeagent.git"
REPO_BRANCH="${REPO_BRANCH:-main}"
TIMEZONE="${TIMEZONE:-Europe/Istanbul}"
MIN_PYTHON="3.14"
UNITS=(tradeagent-watch.service tradeagent-panel.service tradeagent-backup.service tradeagent-backup.timer)
SCRIPT_PATH="$(readlink -f "$0")"
# GitHub's published SSH host key (docs.github.com, "GitHub's SSH key fingerprints"): no trust-on-first-use.
GITHUB_HOST_KEY="github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
GIT_SSH_COMMAND="ssh -i $DEPLOY_KEY -o IdentitiesOnly=yes -o UserKnownHostsFile=$SSH_DIR/known_hosts -o StrictHostKeyChecking=accept-new"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nHATA: %s\n' "$*" >&2; exit 1; }

# Run as the service user with its own HOME and working directory (root's ~/.gitconfig, pip cache and
# unreadable /root stay out of it).
as_app() { (cd "$BASE_DIR" && runuser -u "$APP_USER" -- env HOME="$BASE_DIR" GIT_SSH_COMMAND="$GIT_SSH_COMMAND" "$@"); }

# Never print credentials that may be embedded in an https URL.
shown_url() { sed -E 's#(https?://)[^/@]*@#\1#' <<<"$1"; }

python_ok() { "$1" -c "import sys; sys.exit(0 if sys.version_info >= (${MIN_PYTHON/./, }) else 1)" 2>/dev/null; }

find_python() {
    local candidate
    for candidate in "python$MIN_PYTHON" python3; do
        if command -v "$candidate" >/dev/null 2>&1 && python_ok "$candidate"; then
            command -v "$candidate"
            return 0
        fi
    done
    return 1
}

check_system() {
    [[ $EUID -eq 0 ]] || die "root olarak çalıştırın: sudo bash install.sh"
    command -v apt-get >/dev/null 2>&1 || die "Bu betik Ubuntu (apt) içindir. Hostinger'da işletim sistemi olarak Ubuntu 24.04 seçin."
    local os_id os_version
    os_id="$(. /etc/os-release && echo "${ID:-}")"
    os_version="$(. /etc/os-release && echo "${VERSION_ID:-}")"
    if [[ "$os_id" != "ubuntu" || ( "$os_version" != "24.04" && "$os_version" != "22.04" ) ]]; then
        echo "Uyarı: denenen sistemler Ubuntu 24.04 ve 22.04; bu sunucu: ${os_id:-?} ${os_version:-?}. Devam ediliyor."
    fi
}

install_packages() {
    say "Sistem paketleri kuruluyor"
    export DEBIAN_FRONTEND=noninteractive
    # Ubuntu's needrestart would otherwise stop and ask which services to restart.
    export NEEDRESTART_MODE=a
    apt-get update -q
    apt-get install -y -q ca-certificates git openssh-client python3-venv sqlite3 chrony ufw \
        unattended-upgrades software-properties-common
}

setup_time() {
    say "Saat dilimi ($TIMEZONE) ve saat eşitleme"
    timedatectl set-timezone "$TIMEZONE"
    # Binance rejects signed requests whose timestamp is off; chrony keeps the clock within milliseconds.
    if ! systemctl enable --now chrony; then
        echo "Uyarı: chrony başlatılamadı; systemd-timesyncd deneniyor."
        timedatectl set-ntp true || true
    fi
    chronyc -a makestep >/dev/null 2>&1 || true
    echo "Saat: $(date '+%Y-%m-%d %H:%M:%S %Z'), eşitlendi: $(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo bilinmiyor)"
}

setup_python() {
    if PYTHON_BIN="$(find_python)"; then
        echo "Python: $PYTHON_BIN ($("$PYTHON_BIN" --version))"
        return 0
    fi
    say "Python $MIN_PYTHON kuruluyor"
    if ! apt-cache show "python$MIN_PYTHON-venv" >/dev/null 2>&1; then
        # Ubuntu 24.04/22.04 ship an older Python; deadsnakes is the standard Ubuntu PPA for newer ones.
        add-apt-repository -y ppa:deadsnakes/ppa
        apt-get update -q
    fi
    apt-get install -y -q "python$MIN_PYTHON" "python$MIN_PYTHON-venv"
    PYTHON_BIN="$(find_python)" || die "Python $MIN_PYTHON kurulamadı."
    echo "Python: $PYTHON_BIN ($("$PYTHON_BIN" --version))"
}

setup_user() {
    say "Kullanıcı ve klasörler"
    if ! id -u "$APP_USER" >/dev/null 2>&1; then
        useradd --system --user-group --home-dir "$BASE_DIR" --create-home --shell /usr/sbin/nologin "$APP_USER"
    fi
    install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$BASE_DIR"
    install -d -m 700 -o "$APP_USER" -g "$APP_USER" "$SSH_DIR" "$BACKUP_DIR"
}

resolve_repo_url() {
    if [[ -n "${REPO_URL:-}" ]]; then
        return 0
    fi
    if [[ -d "$APP_DIR/.git" ]]; then
        REPO_URL="$(as_app git -C "$APP_DIR" remote get-url origin)"
    else
        REPO_URL="$DEFAULT_REPO_URL"
    fi
}

is_ssh_url() { [[ "$REPO_URL" == git@* || "$REPO_URL" == ssh://* ]]; }

setup_repo_access() {
    is_ssh_url || return 0
    say "GitHub erişimi (salt okunur deploy key)"
    if ! grep -qsF "$GITHUB_HOST_KEY" "$SSH_DIR/known_hosts"; then
        echo "$GITHUB_HOST_KEY" >>"$SSH_DIR/known_hosts"
    fi
    chown "$APP_USER:$APP_USER" "$SSH_DIR/known_hosts"
    chmod 644 "$SSH_DIR/known_hosts"
    if [[ ! -f "$DEPLOY_KEY" ]]; then
        as_app ssh-keygen -q -t ed25519 -N "" -C "tradeagent-deploy@$(hostname)" -f "$DEPLOY_KEY"
    fi
    if as_app git ls-remote --exit-code --heads "$REPO_URL" "$REPO_BRANCH" >/dev/null 2>&1; then
        echo "Depoya erişim: OK ($(shown_url "$REPO_URL"))"
        return 0
    fi
    cat <<EOF

------------------------------------------------------------------------------------------
Depo özel (private): sunucunun onu indirebilmesi için aşağıdaki anahtarı GitHub'a ekleyin.

1. Tarayıcıda açın: GitHub -> depo (tradeagent) -> Settings -> Deploy keys -> Add deploy key
2. Title: hostinger-vps
3. Key kutusuna AŞAĞIDAKİ TEK SATIRI yapıştırın (ssh-ed25519 ile başlar):

$(cat "$DEPLOY_KEY.pub")

4. "Allow write access" kutusunu İŞARETLEMEYİN (sunucu yalnızca okur), Add key deyin.
5. Sonra bu betiği yeniden çalıştırın:  bash $SCRIPT_PATH
------------------------------------------------------------------------------------------
Bu anahtar yalnızca bu depoyu okuyabilir; parola veya API anahtarı değildir.
Depo adresi farklıysa: REPO_URL=git@github.com:KULLANICI/DEPO.git bash $SCRIPT_PATH
EOF
    exit 2
}

fetch_code() {
    say "Kod indiriliyor/güncelleniyor ($(shown_url "$REPO_URL"), dal $REPO_BRANCH)"
    if [[ ! -d "$APP_DIR/.git" ]]; then
        # init + fetch (instead of clone) also works when config.yaml/.env were uploaded before the code.
        install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$APP_DIR"
        as_app git -C "$APP_DIR" init --quiet
        as_app git -C "$APP_DIR" remote add origin "$REPO_URL"
    else
        as_app git -C "$APP_DIR" remote set-url origin "$REPO_URL"
    fi
    as_app git -C "$APP_DIR" fetch --quiet origin "$REPO_BRANCH"
    if as_app git -C "$APP_DIR" rev-parse --verify --quiet HEAD >/dev/null; then
        as_app git -C "$APP_DIR" checkout --quiet "$REPO_BRANCH"
        as_app git -C "$APP_DIR" merge --quiet --ff-only "origin/$REPO_BRANCH"
    else
        as_app git -C "$APP_DIR" checkout --quiet -B "$REPO_BRANCH" "origin/$REPO_BRANCH"
    fi
    echo "Sürüm: $(as_app git -C "$APP_DIR" log -1 --format='%h %s')"
}

setup_venv() {
    say "Sanal ortam ve paket"
    if [[ -x "$VENV_DIR/bin/python" ]] && ! python_ok "$VENV_DIR/bin/python"; then
        rm -rf "$VENV_DIR"
    fi
    if [[ ! -x "$VENV_DIR/bin/python" ]]; then
        install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$VENV_DIR"
        as_app "$PYTHON_BIN" -m venv "$VENV_DIR"
    fi
    as_app "$VENV_DIR/bin/python" -m pip install --quiet --upgrade pip
    as_app "$VENV_DIR/bin/python" -m pip install --quiet --upgrade "$APP_DIR"
    # Same version number after a pull: force the package itself to be rebuilt from the new code.
    as_app "$VENV_DIR/bin/python" -m pip install --quiet --no-deps --force-reinstall "$APP_DIR"
    echo "Kurulu: $(as_app "$VENV_DIR/bin/python" -m pip show tradeagent | sed -n 's/^Version: /tradeagent /p')"
}

setup_permissions() {
    say "data/ ve dosya izinleri"
    install -d -m 700 -o "$APP_USER" -g "$APP_USER" "$APP_DIR/data"
    chown -R "$APP_USER:$APP_USER" "$APP_DIR/data" "$BACKUP_DIR"
    local secret
    for secret in "$APP_DIR/config.yaml" "$APP_DIR/.env"; do
        if [[ -f "$secret" ]]; then
            chown "$APP_USER:$APP_USER" "$secret"
            chmod 600 "$secret"
        fi
    done
}

setup_journald() {
    say "Kayıt (journald) boyut sınırı"
    install -d -m 755 /etc/systemd/journald.conf.d
    printf '[Journal]\nSystemMaxUse=500M\n' >/etc/systemd/journald.conf.d/tradeagent.conf
    systemctl restart systemd-journald
}

install_units() {
    say "systemd servisleri"
    local unit
    for unit in "${UNITS[@]}"; do
        install -m 644 "$APP_DIR/deploy/systemd/$unit" "/etc/systemd/system/$unit"
    done
    systemctl daemon-reload
    # Enabled units start by themselves after every reboot (and only once config.yaml and .env exist).
    systemctl enable tradeagent-watch.service tradeagent-panel.service tradeagent-backup.timer
    systemctl restart tradeagent-backup.timer
}

# Every port SSH may be reached on: sshd's own config, the ssh.socket unit (Ubuntu 24.04 socket activation,
# where a custom port can live outside sshd_config) and the port of this very session, so enabling the
# firewall can never cut the connection that runs this script.
ssh_ports() {
    local out port
    {
        if out="$(sshd -T 2>/dev/null)"; then
            awk '$1 == "port" {print $2}' <<<"$out"
        fi
        if out="$(systemctl show ssh.socket -p Listen --value 2>/dev/null)"; then
            grep -oE '[0-9]+ \(Stream\)' <<<"$out" | awk '{print $1}' || true
        fi
        if [[ -n "${SSH_CONNECTION:-}" ]]; then
            awk '{print $4}' <<<"$SSH_CONNECTION"
        fi
    } | while read -r port; do
        if [[ "$port" =~ ^[0-9]+$ ]]; then echo "$port"; fi
    done | sort -un
}

setup_firewall() {
    say "Güvenlik duvarı: yalnızca SSH (panel internete hiç açılmaz)"
    ufw default deny incoming
    ufw default allow outgoing
    ufw allow OpenSSH
    local port ports
    ports="$(ssh_ports)"
    [[ -n "$ports" ]] || die "SSH portu bulunamadı; bağlantı kopmasın diye güvenlik duvarı açılmadı."
    for port in $ports; do
        ufw allow "$port/tcp" comment ssh
    done
    ufw --force enable
}

setup_auto_updates() {
    say "Otomatik güvenlik güncellemeleri (unattended-upgrades)"
    cat >/etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
    systemctl enable --now unattended-upgrades
}

start_services() {
    local missing_secrets=()
    [[ -f "$APP_DIR/config.yaml" ]] || missing_secrets+=("config.yaml")
    [[ -f "$APP_DIR/.env" ]] || missing_secrets+=(".env")
    if ((${#missing_secrets[@]})); then
        cat <<EOF

------------------------------------------------------------------------------------------
Kurulum tamam, ama servisler BAŞLATILMADI: eksik dosya: ${missing_secrets[*]}
Bu dosyalar API anahtarlarınızı içerir; GitHub'da yoktur, bilgisayarınızdan yüklenir.

Windows'ta, proje klasöründe PowerShell açıp:
  powershell -ExecutionPolicy Bypass -File .\\scripts\\Send-ToServer.ps1 -Server $(hostname -I | awk '{print $1}')

Yükleme bitince servisler kendiliğinden başlar (ya da bu betiği yeniden çalıştırın).
------------------------------------------------------------------------------------------
EOF
        return 0
    fi
    say "Servisler başlatılıyor"
    systemctl restart tradeagent-watch tradeagent-panel
    sleep 5
    systemctl status --no-pager --lines=5 tradeagent-watch tradeagent-panel || true
}

print_summary() {
    cat <<EOF

==========================================================================================
Sunucu IP adresi: $(hostname -I | awk '{print $1}')
  Binance API anahtarınızda IP kısıtlaması açıksa bu adresi beyaz listeye ekleyin.

Kayıtları canlı izlemek:   journalctl -u tradeagent-watch -f      (çıkmak: Ctrl+C)
Panel kayıtları:           journalctl -u tradeagent-panel -f
Durum:                     systemctl status tradeagent-watch tradeagent-panel
Güncelleme:                sudo bash $APP_DIR/deploy/update.sh
Elle yedek:                sudo systemctl start tradeagent-backup   (yedekler: $BACKUP_DIR)
Panel: bilgisayarınızda scripts\\Open-ServerPanel.ps1 (SSH tüneli; port internete açık değil)
==========================================================================================
EOF
}

main() {
    check_system
    install_packages
    setup_time
    setup_python
    setup_user
    resolve_repo_url
    setup_repo_access
    fetch_code
    setup_venv
    setup_permissions
    setup_journald
    install_units
    setup_firewall
    setup_auto_updates
    start_services
    print_summary
}

# Everything runs from inside main: a git pull that rewrites this file mid-run cannot change what bash executes.
main "$@"
exit 0
