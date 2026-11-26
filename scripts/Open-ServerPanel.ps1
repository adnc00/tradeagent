<#
.SYNOPSIS
    Sunucudaki paneli bu bilgisayarda açar: şifreli SSH tüneli + tarayıcıda http://127.0.0.1:8765

.DESCRIPTION
    Panel sunucuda yalnızca 127.0.0.1:8765'te dinler ve internete açık değildir. Bu betik Windows'un
    yerleşik OpenSSH istemcisiyle bir tünel açar (ssh -N -L 8765:127.0.0.1:8765 root@SUNUCU); tarayıcıdaki
    http://127.0.0.1:8765 adresi sunucudaki paneli gösterir. Bu pencere açık kaldıkça tünel çalışır.
    Kapatmak için bu pencerede Ctrl+C (sunucudaki ajan çalışmaya devam eder).

.EXAMPLE
    .\scripts\Open-ServerPanel.ps1 -Server 203.0.113.10

.EXAMPLE
    # Farklı bir anahtar dosyası
    .\scripts\Open-ServerPanel.ps1 -Server 203.0.113.10 -KeyPath "$HOME\.ssh\hostinger_ed25519"
#>
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$User = "root",
    [string]$KeyPath = "",
    [int]$Port = 8765,
    [int]$SshPort = 22,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

if ($Server -notmatch '^[A-Za-z0-9.-]+$') { throw "Geçersiz sunucu adresi: $Server (ör. 203.0.113.10)" }
if ($User -notmatch '^[a-z_][a-z0-9_-]*$') { throw "Geçersiz kullanıcı adı: $User" }
$ssh = Get-Command ssh.exe -ErrorAction SilentlyContinue
if (-not $ssh) { throw "ssh bulunamadı. Ayarlar > Sistem > İsteğe bağlı özellikler > 'OpenSSH İstemcisi'ni ekleyin." }

# The panel only answers requests whose Host header is 127.0.0.1:<its own port>, so the local end of the
# tunnel must use the same port number as the server side.
if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
    throw "Bu bilgisayarda $Port portu kullanımda (büyük ihtimalle yerel panel açık). Yerel paneli kapatıp tekrar deneyin."
}

$sshArgs = @("-N", "-L", "${Port}:127.0.0.1:${Port}", "-p", "$SshPort", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30")
if ($KeyPath) {
    if (-not (Test-Path $KeyPath)) { throw "Anahtar dosyası bulunamadı: $KeyPath" }
    $sshArgs += @("-i", $KeyPath)
}
$sshArgs += "$User@$Server"
# Start-Process joins arguments with spaces: quote the ones that contain spaces (e.g. a key path).
$quoted = $sshArgs | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }

Write-Host "Tünel açılıyor: bu bilgisayardaki 127.0.0.1:$Port -> $Server sunucusundaki panel"
Write-Host "(İlk bağlantıda 'Are you sure you want to continue connecting' sorulursa yes yazıp Enter'a basın.)"
$tunnel = Start-Process -FilePath $ssh.Source -ArgumentList $quoted -NoNewWindow -PassThru
try {
    $ready = $false
    for ($i = 0; $i -lt 120 -and -not $tunnel.HasExited; $i++) {
        $client = New-Object System.Net.Sockets.TcpClient
        try {
            $client.Connect("127.0.0.1", $Port)
            $ready = $true
            break
        } catch {
            Start-Sleep -Milliseconds 500
        } finally {
            $client.Dispose()
        }
    }
    if (-not $ready) {
        throw "Tünel açılamadı. Sunucu adresini, SSH anahtarını ve sunucuda panelin çalıştığını kontrol edin: ssh $User@$Server systemctl status tradeagent-panel"
    }
    Write-Host "Panel hazır: http://127.0.0.1:$Port  (kapatmak için bu pencerede Ctrl+C)"
    if (-not $NoBrowser) { Start-Process "http://127.0.0.1:$Port" }
    Wait-Process -Id $tunnel.Id
} finally {
    if (-not $tunnel.HasExited) { Stop-Process -Id $tunnel.Id -Force -ErrorAction SilentlyContinue }
    Write-Host "Tünel kapandı. Sunucudaki ajan çalışmaya devam ediyor."
}
