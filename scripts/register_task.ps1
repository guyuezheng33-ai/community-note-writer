# scripts/register_task.ps1 — 注册 Windows 计划任务，让 scripts/run_fill.ps1 每 N 小时自动跑一次。
#
# 这一步会让系统开始自动提交 live note，必须由负责人确认后执行。
#   查看将要注册的内容（不改系统）：  powershell -NoProfile -File scripts\register_task.ps1 -WhatIf
#   注册：                            powershell -NoProfile -File scripts\register_task.ps1
#   删除：                            powershell -NoProfile -File scripts\register_task.ps1 -Unregister
#
# 说明：
#   * 以当前用户「仅在登录时运行」注册（不保存密码）。注销登录后任务不会运行；锁屏可以。
#   * StartWhenAvailable：错过的触发（睡眠/关机）在恢复后补跑一次；WakeToRun 尝试唤醒睡眠。
#   * MultipleInstances=IgnoreNew：上一轮还没跑完时不再起新的一轮（main.py 另有运行锁）。
#   * 重复到官方计分期结束：AoE 2027-02-05 24:00 = UTC 2027-02-06 12:00。
param(
    [int]$EveryHours = 2,
    [string]$TaskName = 'NoteRefiner-Fill',
    [switch]$Unregister,
    [switch]$WhatIf
)
$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$Runner = Join-Path $Repo 'scripts\run_fill.ps1'

if ($Unregister) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Unregistered $TaskName"
    exit 0
}
if (-not (Test-Path -LiteralPath $Runner)) { throw "runner not found: $Runner" }

$endUtc = [datetime]::SpecifyKind([datetime]'2027-02-06T12:00:00', [DateTimeKind]::Utc)
$start = (Get-Date).AddMinutes(2)
$duration = $endUtc.ToLocalTime() - $start
if ($duration.TotalHours -le 0) { throw "scoring period is over; nothing to schedule" }

$argLine = "-NoProfile -ExecutionPolicy Bypass -File `"$Runner`""
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $argLine -WorkingDirectory $Repo
$trigger = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Hours $EveryHours) `
    -RepetitionDuration $duration
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 3) -WakeToRun
$desc = "NoteRefiner live runner (WSDM Cup 2027). Every $EveryHours h until UTC 2027-02-06 12:00. Repo: $Repo"

if ($WhatIf) {
    Write-Host "WhatIf: would register task '$TaskName'"
    Write-Host "  action : powershell.exe $argLine"
    Write-Host "  workdir: $Repo"
    Write-Host ("  trigger: first {0:yyyy-MM-dd HH:mm} local, every {1}h, for {2:N1} days" -f $start, $EveryHours, $duration.TotalDays)
    Write-Host "  settings: StartWhenAvailable, WakeToRun, MultipleInstances=IgnoreNew, ExecutionTimeLimit=3h"
    exit 0
}

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description $desc -Force | Out-Null
$info = Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo
Write-Host ("Registered {0}. Next run: {1}" -f $TaskName, $info.NextRunTime)
