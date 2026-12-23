# scripts/run_fill.ps1 — 仓库内的无人值守跑批入口（2026-12-16）
#
# 为什么在仓库里：官方规则要求流水线完全自动化，且除「你 GitHub 仓库里开发的 agent」之外，
# 任何人或外部 agent 不得逐条干预。根目录那份 run_fill.ps1 不在 git 里，code audit 看不到；
# 跑批也一直由外部 agent 手动触发。本脚本 + scripts/register_task.ps1 把调度收进仓库。
#
# 每次被计划任务唤醒时做的事（最多 MaxRounds 轮）：
#   1. live 预检（preflight_dec12.py --phase live）任何 FAIL → 写告警并退出，不跑批；
#   2. 读滚动窗口与官方 AoE 周进度（src/ops/slot_status.py --json，只读）；
#      当天停机 / 有运行锁 / 窗口已满 → 退出（窗口满时不拉 feed，不花 X API 额度）；
#   3. 本轮最多提交 = 窗口剩余名额（MAX_NOTES_PER_RUN）；候选深度按剩余名额自适应；
#   4. 跑 main.py（墙钟看门狗：超过 RUN_BUDGET_MINUTES+15 分钟强杀并清理自己的锁）；
#   5. 本轮无进展 / 服务端限额 / 非零退出 → 停；
#   6. 结束时只读拉一次逐条台账（outcome_ledger poll）。
#
# 纪律（写死）：不改 .env、不改 state.json、不删任何 note、不传 --resume-after-halt、
# 不对单条帖/单条 note 做任何选择。遇到 403/429/HALT 只停，不重试、不绕过。
#
# 用法：
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_fill.ps1            # 真实提交
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_fill.ps1 -DryRun    # 只起草不提交
# 退出码：0 正常（含窗口已满/无进展）；2 TEST_MODE 不是 false；3 预检失败；1 未捕获错误。
param(
    [switch]$DryRun,
    [int]$MaxRounds = 4,
    [int]$Concurrency = 3,
    # 与根目录旧脚本相同的两项覆盖（保持 12-16 之前的实际运行口径不变）
    # 2026-12-20：2 -> 1。req>=2 的单条 CRH 先验 9.66-10.55%、req 0/1 只有 6.55%，
    # 但薄供给下 req>=2 又把候选砍到 0：同一份 400 帖快照、1M 曝光 + 24h 龄，
    # req>=1 有 13 条候选，req>=2 更少（见 data/ops/_design/supply_matrix_out.txt）。
    # 用户 12-20 拍板：先保量拿 CRH 总数，req>=1 起步，池子不够时主流程仍会自动放宽到 0。
    [string]$MinNoteRequests = '1',
    [string]$ExpectedPostHitRate = '0.16',
    # 仅供离线测试注入（tests/test_run_fill_script_1216.py）；日常运行不要传。
    [string]$RepoRoot = '',
    [string]$PythonExe = ''
)

$ErrorActionPreference = 'Stop'
$Repo = if ($RepoRoot) { $RepoRoot } else { Split-Path -Parent $PSScriptRoot }
$Py = if ($PythonExe) { $PythonExe } else { Join-Path $Repo '.venv\Scripts\python.exe' }
$Ops = Join-Path $Repo 'data\ops'
$LogDir = Join-Path $Ops 'fill_logs'
$AlertDir = Join-Path $Ops 'alerts'
New-Item -ItemType Directory -Force -Path $LogDir, $AlertDir | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$runLog = Join-Path $LogDir ("fill_{0}.txt" -f $stamp)

function Say([string]$msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format s), $msg
    Write-Host $line
    Add-Content -LiteralPath $runLog -Value $line -Encoding UTF8
}

function Alert([string]$msg) {
    Say "ALERT $msg"
    Add-Content -LiteralPath (Join-Path $AlertDir ("fill_{0}.txt" -f $stamp)) -Value ("[{0}] {1}" -f (Get-Date -Format s), $msg) -Encoding UTF8
}

trap {
    Alert ("UNCAUGHT ERROR: {0} (line {1})" -f $_.Exception.Message, $_.InvocationInfo.ScriptLineNumber)
    exit 1
}

if (-not (Test-Path -LiteralPath $Py)) { Alert "venv python not found: $Py"; exit 3 }
Set-Location -LiteralPath $Repo
$env:PYTHONPATH = 'src'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
$env:PYTHONUNBUFFERED = '1'
$env:MIN_NOTE_REQUESTS = $MinNoteRequests
$env:EXPECTED_POST_HIT_RATE = $ExpectedPostHitRate

# 2026-12-21 根因：计划任务里的 python 没有 HTTPS_PROXY（用户级注册表里只有 NO_PROXY，
# 两个代理变量是空的），于是 DDG/Bing News 检索全部失败，整轮 14 条候选 13 条报
# NOT ENOUGH EVIDENCE（events 里 28 次 llm 调用、source_authority 全 0）。xurl 走的是
# 系统代理设置所以 feed 照常拉得到，很容易误判成"模型太保守"。这里显式给子进程注入
# 代理，不再依赖注册表或登录会话继承的环境变量；aliyun 域必须留在 NO_PROXY 里，
# 否则百炼（路线 A 的模型）会被强行走代理并报 SSLEOFError。
$env:HTTPS_PROXY = 'http://127.0.0.1:7897'
$env:HTTP_PROXY = 'http://127.0.0.1:7897'
$env:ALL_PROXY = ''
$env:NO_PROXY = 'localhost,127.0.0.1,.aliyuncs.com,.aliyun.com,.taobao.com,.alicdn.com'

# 只读 .env 里与调度有关的两个值（不修改 .env）
$envText = Get-Content -LiteralPath (Join-Path $Repo '.env') -Raw -Encoding UTF8
$testMode = [regex]::Match($envText, '(?m)^\s*TEST_MODE\s*=\s*(\S+)').Groups[1].Value
$budgetMin = 100
$bm = [regex]::Match($envText, '(?m)^\s*RUN_BUDGET_MINUTES\s*=\s*(\d+)')
if ($bm.Success) { $budgetMin = [int]$bm.Groups[1].Value }
$hardCapMin = [Math]::Max(10, $budgetMin + 15)

if (-not $DryRun -and $testMode -ne 'false') {
    Alert "TEST_MODE=$testMode in .env; live runner refuses to submit test-mode notes during the scoring period."
    exit 2
}

function Invoke-Py([string[]]$PyArgs) {
    # Windows PowerShell 5.1：原生命令写 stderr 在 EAP=Stop 下会被当成终止错误，这里局部放宽。
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & $Py @PyArgs 2>&1 | ForEach-Object { "$_" }
        return [pscustomobject]@{ Code = $LASTEXITCODE; Text = ($out -join "`n") }
    } finally {
        $ErrorActionPreference = $old
    }
}

function Get-Status {
    $r = Invoke-Py @('src\ops\slot_status.py', '--json')
    $jsonLine = ($r.Text -split "`n" | Where-Object { $_.Trim().StartsWith('{') } | Select-Object -Last 1)
    if (-not $jsonLine) { throw "slot_status produced no JSON: $($r.Text)" }
    $s = $jsonLine | ConvertFrom-Json
    $s | Add-Member -NotePropertyName exit_code -NotePropertyValue $r.Code -Force
    return $s
}

Say ("start dryrun={0} max_rounds={1} concurrency={2} budget={3}m" -f $DryRun, $MaxRounds, $Concurrency, $budgetMin)

# 0) 死锁自愈（2026-12-18 事故）：上一轮被强杀（关机/重启/看门狗）会留下
#    data\ops\state.json.lock，之后每个整点的预检都会 FAIL「另一个 main.py 持有锁」
#    并永久空转，只能人工删。这里在预检之前做一次只读判断：
#      - 锁里 pid 已不存在          → 删锁
#      - 锁里 pid 存在但不是 python  → PID 复用，删锁
#      - 锁里 pid 存在且是 python    → 真的在跑，保留（交给下面的 lock_present 判据）
#    只删这一个锁文件，不碰 state.json，不碰任何 note。
$lockPath = Join-Path $Ops 'state.json.lock'
if (Test-Path -LiteralPath $lockPath) {
    $lockText = Get-Content -LiteralPath $lockPath -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    if ($lockText -and $lockText -match 'pid=(\d+)') {
        $lockPid = [int]$matches[1]
        $lockProc = Get-Process -Id $lockPid -ErrorAction SilentlyContinue
        if (-not $lockProc) {
            Remove-Item -LiteralPath $lockPath -Force
            Say ("REAP: stale lock removed (pid={0} not running)" -f $lockPid)
        } elseif ($lockProc.ProcessName -notlike 'python*') {
            Remove-Item -LiteralPath $lockPath -Force
            Say ("REAP: stale lock removed (pid={0} reused by {1})" -f $lockPid, $lockProc.ProcessName)
        }
    } else {
        Say "REAP: lock has no pid (left as-is, needs manual review)"
    }
}

# 1) live 预检：xurl / 凭据 / 模型路线 / 域表 / 停机 / 锁，任何 FAIL 都不跑
# 2026-12-20：预检之前先确认本地代理活着。当晚 Clash 内核多次自行退出（只剩
# clash-verge-service），整轮 feed 拉取报 proxyconnect refused，白跑一小时。
# 这里只读端口 + 拉起 GUI 进程，不改任何配置；拉不起来就继续走预检，让预检报 FAIL。
if (-not $DryRun) {
    if (-not (Test-NetConnection -ComputerName 127.0.0.1 -Port 7897 -InformationLevel Quiet -WarningAction SilentlyContinue)) {
        $clash = 'F:\Clash Verge\clash-verge.exe'
        if (Test-Path -LiteralPath $clash) {
            Say 'PROXY: 7897 not listening; starting Clash Verge'
            try { Start-Process -FilePath $clash -WorkingDirectory (Split-Path -Parent $clash) } catch { Say ("PROXY: start failed: {0}" -f $_.Exception.Message) }
            for ($i = 0; $i -lt 12; $i++) {
                if (Test-NetConnection -ComputerName 127.0.0.1 -Port 7897 -InformationLevel Quiet -WarningAction SilentlyContinue) { break }
                Start-Sleep -Seconds 3
            }
            if (Test-NetConnection -ComputerName 127.0.0.1 -Port 7897 -InformationLevel Quiet -WarningAction SilentlyContinue) {
                Say 'PROXY: 7897 back up'
            } else {
                Alert 'PROXY: 7897 still down after 36s; rounds will likely fail on feed fetch'
            }
        } else {
            Say ("PROXY: {0} not found; skipping self-heal" -f $clash)
        }
    }
}

if (-not $DryRun) {
    $pre = Invoke-Py @('src\offline\preflight_dec12.py', '--phase', 'live', '--route', 'A')
    if ($pre.Text -match 'FAIL=[1-9]') {
        Alert ("PREFLIGHT FAILED (route A):`n{0}" -f $pre.Text)
        exit 3
    }
}

for ($r = 1; $r -le $MaxRounds; $r++) {
    $st = Get-Status
    foreach ($a in @($st.alerts)) { if ($a) { Alert $a } }
    if ($st.halted_today) { Say "STOP: today has a server-rejection halt (RUNBOOK 4.6)."; break }
    if ($st.lock_present) { Say "STOP: another main.py holds the run lock (RUNBOOK 4.8)."; break }
    if (-not $DryRun -and [int]$st.window_remaining -le 0) {
        Say ("STOP: rolling 24h window full {0}/{1}; next slot {2}. AoE week {3}: {4}/{5}." -f `
            $st.window_used, $st.window_limit, $st.next_slot_utc, $st.aoe_week, $st.week_count, $st.week_target)
        break
    }
    $remaining = [Math]::Max(1, [int]$st.window_remaining)
    # 候选深度：剩余名额少时多一次纠错机会（N=3），多时退回 N=2 保吞吐（沿用 12-16 实测口径）
    if ($remaining -le 3) { $env:N_CANDIDATES = '3' } else { $env:N_CANDIDATES = '2' }
    $env:MAX_NOTES_PER_RUN = [string]$remaining
    $log = Join-Path $LogDir ("fill_{0}_r{1}.log" -f $stamp, $r)
    $errLog = "$log.err.txt"
    $pyArgs = @('src\main.py', '--num-posts', '400', '--concurrency', [string]$Concurrency, '--report')
    if ($DryRun) { $pyArgs += '--dry-run' }
    Say ("round {0}: window {1}/{2}, remaining {3}, AoE week {4} {5}/{6} (pace line {7}) -> {8}" -f `
        $r, $st.window_used, $st.window_limit, $remaining, $st.aoe_week, $st.week_count, $st.week_target, `
        $st.pace_required_now, (Split-Path -Leaf $log))

    $launcher = Join-Path $Repo 'scripts\run_round_detached.py'
    if (Test-Path -LiteralPath $launcher) {
        # 走「无控制台」启动器：外部把本脚本所在控制台拆掉时，本脚本会被带走，
        # 但这一轮 main.py 没有控制台，仍会跑完并提交（2026-12-16 三轮被杀的对策）。
        $la = @($launcher, '--out', $log, '--err', $errLog, '--timeout', [string]($hardCapMin * 60), '--', $Py) + $pyArgs
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try { & $Py @la *> $null } finally { $ErrorActionPreference = $prevEap }
        $exit = [int]$LASTEXITCODE
        $finished = $true
        if ($exit -eq 124) { Alert ("WATCHDOG: round {0} exceeded {1} min, killed by launcher" -f $r, $hardCapMin) }
    } else {
        # 离线测试用的假仓库没有 scripts\ 目录：走原来的同控制台路径。
        $proc = Start-Process -FilePath $Py -ArgumentList $pyArgs -NoNewWindow -PassThru `
            -RedirectStandardOutput $log -RedirectStandardError $errLog
        # 必须先取一次 Handle：否则 WaitForExit(timeout) 之后 ExitCode 恒为空，
        # 「exit -ne 0」永远成立，每次都在第 1 轮后误判失败退出（根目录旧脚本就有这个问题）。
        $null = $proc.Handle
        $finished = $proc.WaitForExit($hardCapMin * 60 * 1000)
        if (-not $finished) {
            Alert ("WATCHDOG: round {0} exceeded {1} min, killing pid {2}" -f $r, $hardCapMin, $proc.Id)
            & taskkill /PID $proc.Id /T /F *> $null
            $null = $proc.WaitForExit(20000)
            $lockPath = Join-Path $Ops 'state.json.lock'
            if (Test-Path -LiteralPath $lockPath) {
                $lockRaw = Get-Content -LiteralPath $lockPath -Raw
                if ($lockRaw -match ('pid=' + $proc.Id + '\b')) { Remove-Item -LiteralPath $lockPath -Force }
            }
        }
        $exit = if ($finished) { $proc.ExitCode } else { 124 }
    }
    $after = Get-Status
    $gained = [int]$after.week_count - [int]$st.week_count
    $tail = ''
    if (Test-Path -LiteralPath $log) { $tail = (Get-Content -LiteralPath $log -Tail 60 -Encoding UTF8) -join "`n" }

    Say ("round {0}: exit={1} +{2} submitted -> AoE week {3}/{4}, window {5}/{6}" -f `
        $r, $exit, $gained, $after.week_count, $after.week_target, $after.window_used, $after.window_limit)
    if ($tail -match 'HALT ') { Alert "server-side HALT reported in round $r; see $log"; break }
    if ($tail -match 'server_cap_reached|daily limit|rolling 24h window is full|rate limit exceeded') {
        Say "STOP: server-side limit hit."
        break
    }
    if ($exit -ne 0) { Alert "main.py exit=$exit in round $r; see $log"; break }
    if ($DryRun) { break }
    if ($gained -le 0) { Say "STOP: no progress this round (refusals/gates/no candidates)."; break }
    if ([int]$after.window_remaining -le 0) { Say "STOP: window now full."; break }
}

$final = Get-Status
Say ("END AoE week {0}: {1}/{2} (pace line {3}, {4}h left) · window {5}/{6} next {7} · weeks met {8}" -f `
    $final.aoe_week, $final.week_count, $final.week_target, $final.pace_required_now, `
    $final.hours_left_in_week, $final.window_used, $final.window_limit, $final.next_slot_utc, $final.weeks_met)
$summary = [ordered]@{ ts = (Get-Date).ToUniversalTime().ToString('s') + 'Z'; dry_run = [bool]$DryRun;
    aoe_week = $final.aoe_week; week_count = $final.week_count; window_used = $final.window_used;
    weeks_met = $final.weeks_met; log = (Split-Path -Leaf $runLog) }
Add-Content -LiteralPath (Join-Path $LogDir 'fill_summary.jsonl') -Value ($summary | ConvertTo-Json -Compress) -Encoding UTF8

# 逐条台账快照（只读 GET + 本地追加）；失败不影响跑批结果
if (-not $DryRun) {
    $led = Invoke-Py @('src\ops\outcome_ledger.py', 'poll')
    Set-Content -LiteralPath (Join-Path $LogDir ("ledger_{0}.txt" -f $stamp)) -Value $led.Text -Encoding UTF8
    Say ("ledger poll exit={0}" -f $led.Code)
}
exit 0
