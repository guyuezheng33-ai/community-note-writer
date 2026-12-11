# NoteRefiner daily scored run - Windows scheduled task, six daily windows: 08:05 / 11:05 / 14:05 / 17:05 / 20:05 / 23:05 local.
# 目标：UTC 日界（新加坡 08:00）之后尽快跑完当天配额；失败要留痕，不静默。
$ErrorActionPreference = 'Stop'
$repo = 'D:\桌面\Writing Agents for Community Notes\note-writer'
Set-Location -LiteralPath $repo
$env:PYTHONPATH = 'src'
$env:PYTHONIOENCODING = 'utf-8'

$alertDir = Join-Path $repo 'data\ops\alerts'
$dailyDir = Join-Path $repo 'data\ops\daily'
New-Item -ItemType Directory -Force -Path $alertDir, $dailyDir | Out-Null
$stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMdd_HHmm')

function Write-Alert([string]$msg) {
    $p = Join-Path $alertDir "alert_$stamp.txt"
    "[$(Get-Date -Format s)] $msg" | Tee-Object -FilePath $p -Append
}

# 1) 必须是 live 模式；否则不跑，避免把当天额度浪费在 test-mode
$envText = Get-Content (Join-Path $repo '.env') -Raw
$testMode = [regex]::Match($envText, '(?m)^TEST_MODE\s*=\s*(\S+)').Groups[1].Value
if ($testMode -ne 'false') {
    Write-Alert "SKIP: TEST_MODE=$testMode. Flip .env (TEST_MODE=false), then rerun manually."
    exit 2
}

$py = Join-Path $repo '.venv\Scripts\python.exe'

# 2.0) 清理僵尸运行锁（2026-12-12）：上一轮若被强杀/断电，会留下 state.json.lock，
#      preflight 会判 FAIL，当天后面每个窗口都被跳过，等于整天停摆。
#      这里只在「没有 main.py 进程在跑」时才删，不会打断真实运行。
$lock = Join-Path $repo 'data\ops\state.json.lock'
if (Test-Path -LiteralPath $lock) {
    $alive = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
               Where-Object { $_.CommandLine -like '*main.py*' })
    if ($alive.Count -eq 0) {
        Remove-Item -LiteralPath $lock -Force
        Write-Alert "STALE LOCK removed (no main.py process was running)."
    }
}

# 2) live 前置检查：任何 FAIL 都停手（12-10 出现过 xurl 被外部清空）
$pre = & $py 'src\offline\preflight_dec12.py' --phase live --route A 2>&1
$preText = $pre -join "`n"
if ($preText -match 'FAIL=[1-9]') {
    Write-Alert "PREFLIGHT FAILED:`n$preText"
    exit 3
}

# 3) 主程序（2026-12-12 起 3 并发：单帖 6-8 分钟，串行跑不满窗口）
$log = Join-Path $dailyDir "run_$stamp.txt"
& $py 'src\main.py' --report --concurrency 3 2>&1 | Tee-Object -FilePath $log
$code = $LASTEXITCODE
"exit=$code" | Out-File -Append -Encoding utf8 $log
if ($code -ne 0) { Write-Alert "RUN EXIT=$code. See $log" }
exit $code