# Registers (or updates) the Windows scheduled task that refreshes the Brazil Economic Monitor.
#
#   powershell -ExecutionPolicy Bypass -File setup_schedule.ps1            install / update (08:30 and 18:30 daily)
#   powershell -ExecutionPolicy Bypass -File setup_schedule.ps1 -RunNow    install and run once immediately
#   powershell -ExecutionPolicy Bypass -File setup_schedule.ps1 -Remove    uninstall
#
# The task runs update_data.py with pythonw (no console window) as the current user, only while
# the user is logged on (no password is stored). Missed runs (PC asleep or off) start as soon as
# the PC is available again. Keep the times in sync with SCHEDULE in update_data.py.
param(
    [switch]$Remove,
    [switch]$RunNow,
    [string[]]$Times = @('08:30', '18:30')
)
$ErrorActionPreference = 'Stop'
$TaskName = 'Brazil Economic Monitor refresh'
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Output "Removed scheduled task '$TaskName'."
    return
}

$py = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $py) { $py = Join-Path (Split-Path (Get-Command python.exe).Source) 'pythonw.exe' }
if (-not (Test-Path $py)) { throw "pythonw.exe not found next to python.exe" }

$script = Join-Path $Dir 'update_data.py'
$action = New-ScheduledTaskAction -Execute $py -Argument ('"' + $script + '"') -WorkingDirectory $Dir
$triggers = foreach ($t in $Times) { New-ScheduledTaskTrigger -Daily -At $t }
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RunOnlyIfNetworkAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $settings -Force `
    -Description "Downloads the Brazil Economic Monitor data, checks it against the original sources and updates Brazil_Economy_Dashboard.html. Log: $Dir\logs\refresh_log.txt" | Out-Null
Write-Output "Scheduled task '$TaskName' registered: daily at $($Times -join ' and ') -> $py `"$script`""

if ($RunNow) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Output "Started one run now; see logs\refresh_log.txt"
}
