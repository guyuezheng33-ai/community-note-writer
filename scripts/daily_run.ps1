# NoteRefiner daily scored run - ONE block per day, three rounds inside it.
#
# 2026-12-12 晚改：原来是 08:05/11:05/14:05/17:05/20:05/23:05 六个分散窗口，机器必须
# 全天在线。改成每天一个连续时间块（默认 10:00 起，3 轮、轮间 30 分钟），电脑只要在
# 这段时间醒着就行，跑完即可关机/休眠。
#
# 退出码：0 正常结束（含配额用完）、1 未捕获错误、2 TEST_MODE 非 false、3 前置检查失败。
param(
    [int]$Rounds = 3,
    [int]$GapMinutes = 30
)

$ErrorActionPreference = 'Stop'
$repo = 'D:\桌面\Writing Agents for Community Notes\note-writer'
Set-Location -LiteralPath $repo
$env:PYTHONPATH = 'src'
$env:PYTHONIOENCODING = 'utf-8'

$alertDir = Join-Path $repo 'data\ops\alerts'
$dailyDir = Join-Path $repo 'data\ops\daily'
New-Item -ItemType Directory -Force -Path $alertDir, $dailyDir | Out-Null
$stamp = (Get-Date).ToString('yyyyMMdd_HHmm')

function Write-Alert([string]$msg) {
    $p = Join-Path $alertDir "alert_$stamp.txt"
    "[$(Get-Date -Format s)] $msg" | Tee-Object -FilePath $p -Append
}

# 任何未捕获的终止性错误都要留痕并给出可读退出码，不能像 12-12 08:05 那样
# 只留下 LastTaskResult=1 和一条空日志。
trap {
    Write-Alert "UNCAUGHT ERROR: $($_.Exception.Message) (at $($_.InvocationInfo.ScriptLineNumber))"
    exit 1
}

# 1) 必须是 live 模式；否则不跑，避免把当天额度浪费在 test-mode
$envText = Get-Content (Join-Path $repo '.env') -Raw
$testMode = [regex]::Match($envText, '(?m)^TEST_MODE\s*=\s*(\S+)').Groups[1].Value
if ($testMode -ne 'false') {
    Write-Alert "SKIP: TEST_MODE=$testMode. Flip .env (TEST_MODE=false), then rerun manually."
    exit 2
}

$py = Join-Path $repo '.venv\Scripts\python.exe'

# 2) 清理僵尸运行锁：上一轮若被强杀/断电会留下 state.json.lock，preflight 判 FAIL，
#    整天停摆。只在「没有 main.py 进程在跑」时才删，不会打断真实运行。
#    -ErrorAction SilentlyContinue 不能省：没有 python.exe 时 CIM 查询会报
#    "No matching objects"，配合 $ErrorActionPreference=Stop 会直接打断脚本
#    （12-12 08:05 首跑就是这样 exit 1 的）。
$lock = Join-Path $repo 'data\ops\state.json.lock'
if (Test-Path -LiteralPath $lock) {
    $alive = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
               Where-Object { $_.CommandLine -like '*main.py*' })
    if ($alive.Count -eq 0) {
        Remove-Item -LiteralPath $lock -Force
        Write-Alert "STALE LOCK removed (no main.py process was running)."
    }
}

# 3) live 前置检查：任何 FAIL 都停手（12-10 出现过 xurl 被外部清空）
$pre = & $py 'src\offline\preflight_dec12.py' --phase live --route A 2>&1
$preText = $pre -join "`n"
if ($preText -match 'FAIL=[1-9]') {
    Write-Alert "PREFLIGHT FAILED:`n$preText"
    exit 3
}

# 4) 块内多轮：每轮 2 条（MAX_NOTES_PER_RUN），跑完等一会儿再跑，让 feed 出现新帖。
#    停止条件全部从 RUN SUMMARY 文本读，不猜：配额用完、无帖可写、显式停机。
$blockLog = Join-Path $dailyDir "block_$stamp.txt"
"=== BLOCK START $(Get-Date -Format s) · rounds=$Rounds gap=${GapMinutes}m ===" |
    Out-File -Encoding utf8 $blockLog

$lastCode = 0
for ($i = 1; $i -le $Rounds; $i++) {
    $roundLog = Join-Path $dailyDir ("block_{0}_r{1}.txt" -f $stamp, $i)
    "--- round $i/$Rounds $(Get-Date -Format s) ---" | Tee-Object -FilePath $blockLog -Append
    $out = & $py 'src\main.py' --report --concurrency 3 2>&1
    $lastCode = $LASTEXITCODE
    $text = $out -join "`n"
    $out | Out-File -Encoding utf8 $roundLog
    "exit=$lastCode" | Out-File -Append -Encoding utf8 $roundLog
    $text | Tee-Object -FilePath $blockLog -Append | Out-Null

    if ($lastCode -ne 0) {
        Write-Alert "ROUND $i EXIT=$lastCode. See $roundLog"
        break
    }
    if ($text -match 'Daily quota exhausted' -or $text -match 'No posts left after') {
        "STOP: nothing left to do this block." | Tee-Object -FilePath $blockLog -Append
        break
    }
    $m = [regex]::Match($text, 'Daily quota used: (\d+)/(\d+)')
    if ($m.Success -and [int]$m.Groups[1].Value -ge [int]$m.Groups[2].Value) {
        "STOP: daily quota used up ($($m.Groups[1].Value)/$($m.Groups[2].Value))." |
            Tee-Object -FilePath $blockLog -Append
        break
    }
    if ($i -lt $Rounds) { Start-Sleep -Seconds ($GapMinutes * 60) }
}

"=== BLOCK END $(Get-Date -Format s) ===" | Tee-Object -FilePath $blockLog -Append
exit $lastCode