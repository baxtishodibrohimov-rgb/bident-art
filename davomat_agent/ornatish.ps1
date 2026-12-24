# Bident davomat agentini C:\BidentDavomat ga o'rnatadi va Windows bilan avtomatik ishga tushadigan qiladi.
$ErrorActionPreference = "Stop"
$src = Split-Path -Parent $MyInvocation.MyCommand.Path
$dst = "C:\BidentDavomat"
$task = "Bident davomat"

if (-not (Test-Path "$src\config.ini")) { Write-Host "config.ini topilmadi. Saytdan to'liq zipni yuklab oling."; exit 1 }
New-Item -ItemType Directory -Force -Path $dst | Out-Null
if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
    Get-Process BidentDavomat -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep -Seconds 2
}
if ($src -ne $dst) {
    foreach ($f in "BidentDavomat.exe", "config.ini", "sinov.bat", "ochirish.bat", "QOLLANMA.txt") {
        if (Test-Path "$src\$f") { Copy-Item "$src\$f" "$dst\$f" -Force }
    }
}

$action = New-ScheduledTaskAction -Execute "$dst\BidentDavomat.exe" -WorkingDirectory $dst
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $task

Write-Host ""
Write-Host "O'rnatildi: $dst"
Write-Host "Agent hozir ishga tushdi va har safar kompyuter yonganda o'zi ishlaydi (oynasiz)."
Write-Host "Tekshirish: $dst\sinov.bat ni ikki marta bosing. Jurnal: $dst\agent.log"
