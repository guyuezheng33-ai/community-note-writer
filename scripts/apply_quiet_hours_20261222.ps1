$ErrorActionPreference = 'Stop'
$name = 'NoteRefiner-Fill'

# 只在 17:09-00:09 与 00:09-08:39 两段内每 30 分钟触发；09:00-17:00 不跑
$repA = (New-ScheduledTaskTrigger -Once -At '17:09' `
    -RepetitionInterval (New-TimeSpan -Minutes 30) `
    -RepetitionDuration (New-TimeSpan -Hours 7)).Repetition
$repB = (New-ScheduledTaskTrigger -Once -At '00:09' `
    -RepetitionInterval (New-TimeSpan -Minutes 30) `
    -RepetitionDuration (New-TimeSpan -Hours 8 -Minutes 51)).Repetition

$tA = New-ScheduledTaskTrigger -Daily -At '17:09'
$tA.Repetition = $repA
$tB = New-ScheduledTaskTrigger -Daily -At '00:09'
$tB.Repetition = $repB

Set-ScheduledTask -TaskName $name -Trigger @($tA, $tB) | Out-Null

$task = Get-ScheduledTask -TaskName $name
Write-Output "triggers=$($task.Triggers.Count)"
foreach ($tr in $task.Triggers) {
    Write-Output ("  start={0} interval={1} duration={2} enabled={3}" -f `
        $tr.StartBoundary, $tr.Repetition.Interval, $tr.Repetition.Duration, $tr.Enabled)
}
$info = Get-ScheduledTaskInfo -TaskName $name
Write-Output ("state={0} next={1} last={2} rc={3} missed={4}" -f `
    $task.State, $info.NextRunTime, $info.LastRunTime, $info.LastTaskResult, $info.NumberOfMissedRuns)
