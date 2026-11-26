<#
.SYNOPSIS
    Bu bilgisayardaki 7/24 izleme görevini (tradeagent-watch) durdurur ve kapatır.

.DESCRIPTION
    Ajan sunucuda çalışmaya başlamadan önce çalıştırın: bilgisayar ve sunucu aynı anda işlem açmamalı.
    Ayrıca bir Telegram botunu aynı anda yalnızca tek bir makine dinleyebilir (onay butonları); ikisi
    birden çalışırsa mesajlar karışır. Görev silinmez, yalnızca kapatılır: -Enable ile geri açılır.

.EXAMPLE
    .\scripts\Disable-LocalWatch.ps1

.EXAMPLE
    # Bilgisayara geri dönmek (önce sunucuda: systemctl disable --now tradeagent-watch)
    .\scripts\Disable-LocalWatch.ps1 -Enable
#>
param(
    [string]$TaskName = "tradeagent-watch",
    [switch]$Enable
)

$ErrorActionPreference = "Stop"
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue

if ($Enable) {
    if (-not $task) { throw "Görev yok: $TaskName. Kurmak için: .\scripts\install-watch-task.ps1" }
    Enable-ScheduledTask -TaskName $TaskName | Out-Null
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "Yerel izleme yeniden açıldı ve başlatıldı: $TaskName"
    Write-Host "Sunucudaki izlemeyi kapattığınızdan emin olun: ssh root@SUNUCU systemctl disable --now tradeagent-watch"
    return
}

if ($task) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Disable-ScheduledTask -TaskName $TaskName | Out-Null
    Write-Host "Yerel görev durduruldu ve kapatıldı: $TaskName (oturum açılınca artık başlamaz)"
} else {
    Write-Host "Yerel görev zaten yok: $TaskName"
}

# Ending the task stops its cmd.exe; a python child (or a watch started by hand) may still be running.
$watchers = Get-CimInstance Win32_Process |
    Where-Object { $_.Name -match '^(python|pythonw|tradeagent)(\d|\.)*\.exe$' -and $_.CommandLine -match 'tradeagent' -and $_.CommandLine -match '\swatch(\s|$)' }
foreach ($process in $watchers) {
    Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host "Durduruldu: yerel izleme süreci (PID $($process.ProcessId))"
}

Write-Host "Bu bilgisayar artık işlem açmıyor. Paneli sunucudan açın: .\scripts\Open-ServerPanel.ps1 -Server SUNUCU_IP"
