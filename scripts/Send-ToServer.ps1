<#
.SYNOPSIS
    config.yaml, .env ve data\ klasöründeki journal'ı sunucuya yükler (scp), izinleri düzeltir, servisleri başlatır.

.DESCRIPTION
    Bu dosyalar API anahtarlarınızı ve işlem geçmişinizi içerir; GitHub'a hiç gitmez, yalnızca şifreli SSH
    bağlantısıyla doğrudan sunucuya kopyalanır. Sunucuda sahibi "tradeagent" kullanıcısı olur, izinleri 600
    (yalnızca o okuyabilir). Önce sunucuda install.sh çalışmış olmalı (docs/SUNUCU.md).

    Yüklemeden önce sunucudaki servisler durdurulur (journal çalışırken üzerine yazılmasın) ve bilgisayardaki
    izleme görevinin kapalı olduğu kontrol edilir: iki makine aynı anda işlem açmamalı.

    Sunucuda zaten bir journal varsa (ajan sunucuda çalışmaya başlamışsa) üzerine yazılmaz: ayar
    değiştirdiyseniz -NoData kullanın. Sunucunun işlem geçmişini bilerek bilgisayardakiyle değiştirmek
    için -ReplaceData.

.EXAMPLE
    # İlk taşıma: ayarlar + journal
    .\scripts\Send-ToServer.ps1 -Server 203.0.113.10

.EXAMPLE
    # Sonradan yalnızca config.yaml/.env değişikliği (sunucunun journal'ı korunur)
    .\scripts\Send-ToServer.ps1 -Server 203.0.113.10 -NoData
#>
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$User = "root",
    [string]$KeyPath = "",
    [int]$SshPort = 22,
    [switch]$NoData,
    [switch]$ReplaceData,
    [switch]$NoStart,
    [switch]$Force,
    [string]$TaskName = "tradeagent-watch"
)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
$stage = "/root/tradeagent-upload"
# Every state file the agent keeps in data\: journal, paper account, god mode, panel alerts and the Telegram
# poller (last confirmed update and the buttons it may still remove). They travel together, never one by one.
$stateFiles = @("journal.sqlite", "journal.sqlite-wal", "paper_state.json", "god_mode.json", "alerts.jsonl", "telegram_offset.json", "telegram_buttons.json")

# The server keeps state in /opt/tradeagent/app/data (the only writable folder of the service). Without the
# line the agent falls back to ~/trading-agent/data, which the service cannot write: it would never start.
function Get-DataDirProblem([string]$ConfigPath) {
    $line = Select-String -Path $ConfigPath -Pattern '^data_dir:\s*(\S+)' | Select-Object -First 1
    if (-not $line) {
        return "config.yaml içinde 'data_dir: data' satırı yok (config.example.yaml'daki gibi ekleyin). Sunucu yalnızca bu klasöre yazabilir; satır olmadan ajan sunucuda başlayamaz."
    }
    if ($line.Matches[0].Groups[1].Value.Trim("'", '"') -ne "data") {
        return "config.yaml içinde 'data_dir: data' olmalı (sunucu yalnızca bu klasöre yazabilir)."
    }
    return $null
}

if ($Server -notmatch '^[A-Za-z0-9.-]+$') { throw "Geçersiz sunucu adresi: $Server (ör. 203.0.113.10)" }
if ($User -notmatch '^[a-z_][a-z0-9_-]*$') { throw "Geçersiz kullanıcı adı: $User" }
$ssh = Get-Command ssh.exe -ErrorAction SilentlyContinue
$scp = Get-Command scp.exe -ErrorAction SilentlyContinue
if (-not $ssh -or -not $scp) { throw "ssh/scp bulunamadı. Ayarlar > Sistem > İsteğe bağlı özellikler > 'OpenSSH İstemcisi'ni ekleyin." }

$config = Join-Path $project "config.yaml"
$envFile = Join-Path $project ".env"
foreach ($required in @($config, $envFile)) {
    if (-not (Test-Path $required)) { throw "Dosya bulunamadı: $required" }
}
$dataDirProblem = Get-DataDirProblem $config
if ($dataDirProblem) { throw $dataDirProblem }

# Two machines must never trade the same account at once.
if (-not $Force) {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task -and $task.State -ne "Disabled") {
        throw "Bilgisayardaki izleme görevi hâlâ açık ($TaskName). Önce: .\scripts\Disable-LocalWatch.ps1"
    }
    $watchers = Get-CimInstance Win32_Process |
        Where-Object { $_.Name -match '^(python|pythonw|tradeagent)(\d|\.)*\.exe$' -and $_.CommandLine -match 'tradeagent' -and $_.CommandLine -match '\swatch(\s|$)' }
    if ($watchers) { throw "Bu bilgisayarda tradeagent watch çalışıyor. Önce: .\scripts\Disable-LocalWatch.ps1" }
}

$files = @($config, $envFile)
$dataFiles = @()
if (-not $NoData) {
    foreach ($name in $stateFiles) {
        $path = Join-Path (Join-Path $project "data") $name
        if (Test-Path $path) { $dataFiles += $path }
    }
    if (-not ($dataFiles | Where-Object { $_ -like "*journal.sqlite" })) {
        Write-Host "Not: data\journal.sqlite yok; sunucu boş bir journal ile başlayacak."
    }
}

$common = @()
if ($KeyPath) {
    if (-not (Test-Path $KeyPath)) { throw "Anahtar dosyası bulunamadı: $KeyPath" }
    $common += @("-i", $KeyPath)
}
$target = "$User@$Server"

# Runs on the server as root after the upload (ASCII only, LF line endings).
$apply = @'
set -euo pipefail
up=/root/tradeagent-upload
app=/opt/tradeagent/app
install -d -m 700 -o tradeagent -g tradeagent "$app/data"
install -m 600 -o tradeagent -g tradeagent "$up/config.yaml" "$app/config.yaml"
install -m 600 -o tradeagent -g tradeagent "$up/.env" "$app/.env"
if [ "${2:-}" = "data" ]; then
    # The uploaded data replaces the server's state as a whole: no older god mode, Telegram offset or
    # write-ahead log may survive next to the new journal.
    for name in __STATE_FILES__ journal.sqlite-shm; do
        rm -f "$app/data/$name"
    done
fi
for file in "$up"/data/*; do
    [ -e "$file" ] || continue
    install -m 600 -o tradeagent -g tradeagent "$file" "$app/data/"
done
chown -R tradeagent:tradeagent "$app/data"
chmod 600 "$app/config.yaml" "$app/.env"
rm -rf "$up"
echo "Dosyalar yerlestirildi (sahibi tradeagent, izin 600)."
# Both services must still be running a few seconds after a restart; otherwise show why (last log lines).
services_ok() {
    local unit state ok=0
    for unit in tradeagent-watch tradeagent-panel; do
        state="$(systemctl is-active "$unit" || true)"
        if [ "$state" = "active" ]; then
            echo "$unit: calisiyor"
        else
            ok=1
            echo "UYARI: $unit calismiyor (durum: ${state:-bilinmiyor}). Son kayitlar:"
            journalctl -u "$unit" -n 30 --no-pager || true
        fi
    done
    return "$ok"
}
if [ "${1:-}" = "start" ]; then
    systemctl restart tradeagent-watch tradeagent-panel
    sleep 10
    systemctl status --no-pager --lines=5 tradeagent-watch tradeagent-panel || true
    if ! services_ok; then
        exit 5
    fi
fi
exit 0
'@
$apply = $apply.Replace("__STATE_FILES__", ($stateFiles -join " "))
$applyFile = Join-Path ([IO.Path]::GetTempPath()) "tradeagent-apply.sh"
[IO.File]::WriteAllText($applyFile, ($apply -replace "`r", ""), (New-Object System.Text.UTF8Encoding $false))

try {
    Write-Host "1/3 Sunucu hazırlanıyor (servisler durduruluyor) ..."
    # Exit 4: the server already keeps its own (newer) journal; never overwrite it by accident.
    $guard = if ($dataFiles -and -not $ReplaceData) { "if [ -f /opt/tradeagent/app/data/journal.sqlite ]; then exit 4; fi; " } else { "" }
    $prepare = "id -u tradeagent >/dev/null 2>&1 && test -d /opt/tradeagent/app/.git || exit 3; " + $guard +
        "systemctl stop tradeagent-watch tradeagent-panel 2>/dev/null || true; " +
        "rm -rf $stage && install -d -m 700 $stage/data"
    & $ssh.Source -p $SshPort @common $target $prepare
    if ($LASTEXITCODE -eq 3) { throw "Sunucuda kurulum yok. Önce sunucuda install.sh'ı çalıştırın (docs/SUNUCU.md)." }
    if ($LASTEXITCODE -eq 4) {
        throw "Sunucuda zaten bir journal var (sunucudaki işlem geçmişi; hiçbir şey değiştirilmedi). Yalnızca ayarlar için -NoData ekleyin; bilgisayardaki journal'ı bilerek yüklemek için -ReplaceData."
    }
    if ($LASTEXITCODE -ne 0) { throw "Sunucuya bağlanılamadı (ssh çıkış kodu $LASTEXITCODE)." }

    Write-Host "2/3 Dosyalar yükleniyor: config.yaml, .env$(if ($dataFiles) { ', ' + (($dataFiles | ForEach-Object { 'data\' + (Split-Path $_ -Leaf) }) -join ', ') }) ..."
    & $scp.Source -q -P $SshPort @common @files $applyFile "${target}:$stage/"
    if ($LASTEXITCODE -ne 0) { throw "Yükleme başarısız (scp çıkış kodu $LASTEXITCODE). Servisler durdu; komutu tekrar çalıştırın." }
    if ($dataFiles) {
        & $scp.Source -q -P $SshPort @common @dataFiles "${target}:$stage/data/"
        if ($LASTEXITCODE -ne 0) { throw "Journal yüklenemedi (scp çıkış kodu $LASTEXITCODE). Servisler durdu; komutu tekrar çalıştırın." }
    }

    Write-Host "3/3 Sahiplik ve izinler düzeltiliyor$(if (-not $NoStart) { ', servisler başlatılıyor' }) ..."
    $mode = if ($NoStart) { "nostart" } else { "start" }
    & $ssh.Source -p $SshPort @common $target "bash $stage/tradeagent-apply.sh $mode $(if ($dataFiles) { "data" } else { "nodata" })"
    if ($LASTEXITCODE -eq 5) {
        throw "Dosyalar yüklendi ama servis çalışmıyor; nedeni yukarıdaki son kayıtlarda (docs/SUNUCU.md, 18. adım). Düzeltip -NoData ile yeniden yükleyin."
    }
    if ($LASTEXITCODE -ne 0) { throw "Sunucuda dosyalar yerleştirilemedi (çıkış kodu $LASTEXITCODE)." }
} finally {
    Remove-Item -LiteralPath $applyFile -Force -ErrorAction SilentlyContinue
}

Write-Host ""
Write-Host "Tamam. Kayıtları izlemek için: ssh $target journalctl -u tradeagent-watch -f"
Write-Host "Paneli açmak için:          .\scripts\Open-ServerPanel.ps1 -Server $Server"
if ($NoStart) { Write-Host "Servisler başlatılmadı (-NoStart). Başlatmak: ssh $target systemctl start tradeagent-watch tradeagent-panel" }
