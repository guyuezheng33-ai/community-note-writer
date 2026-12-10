# Pre-flight self-check for NoteRefiner (Windows PowerShell 5.1+).
# Run from the note-writer directory:  powershell -File scripts\selfcheck.ps1
# Exit 0 = all four checks passed. Exit 1 = at least one failed; reason appended
# to data\ops\alerts\YYYYMMDD.txt (append-only, never overwrites).
#
# Checks:
#   1. XURL_BIN from .env exists as a file
#   2. `xurl auth status` reports oauth1 configured
#   3. no stale running lock (data\ops\state.json.lock older than 6h is stale -> fail)
#   4. today's UTC quota remaining >= 1 (uses ops.quota, no writes)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:PYTHONPATH = 'src'
$env:PYTHONIOENCODING = 'utf-8'

$failures = @()
$lines = @()

function Add-Fail([string]$msg) {
    $script:failures += $msg
    $script:lines += "FAIL $msg"
}
function Add-Pass([string]$msg) {
    $script:lines += "PASS $msg"
}

# --- load .env (KEY=VALUE, ignore comments; never print secret values) ---
$envMap = @{}
$envFile = Join-Path $root '.env'
if (-not (Test-Path $envFile)) {
    Add-Fail '.env missing'
} else {
    foreach ($raw in Get-Content $envFile) {
        $line = $raw.Trim()
        if (-not $line -or $line.StartsWith('#')) { continue }
        $idx = $line.IndexOf('=')
        if ($idx -le 0) { continue }
        $k = $line.Substring(0, $idx).Trim()
        $v = $line.Substring($idx + 1).Trim().Trim('"')
        $envMap[$k] = $v
    }
}

# --- 1. XURL_BIN exists ---
$xurlBin = $envMap['XURL_BIN']
if (-not $xurlBin) {
    Add-Fail 'XURL_BIN not set in .env'
} elseif (-not (Test-Path -LiteralPath $xurlBin -PathType Leaf)) {
    Add-Fail "XURL_BIN missing on disk: $xurlBin (reinstall: npm install -g @xdevplatform/xurl)"
} else {
    Add-Pass "XURL_BIN exists ($xurlBin)"
}

# --- 2. xurl auth status has oauth1 configured ---
if ($xurlBin -and (Test-Path -LiteralPath $xurlBin -PathType Leaf)) {
    try {
        $auth = & $xurlBin auth status 2>&1 | Out-String
        if ($auth -match 'oauth1:\s*[^\(\s]') {
            Add-Pass 'xurl auth status: oauth1 configured'
        } else {
            Add-Fail "xurl auth status: oauth1 NOT configured (run xurl auth oauth1 ...)"
        }
    } catch {
        Add-Fail "xurl auth status crashed: $($_.Exception.Message)"
    }
}

# --- 3. no stale running lock ---
$lock = Join-Path $root 'data\ops\state.json.lock'
if (Test-Path -LiteralPath $lock) {
    $age = (Get-Date) - (Get-Item -LiteralPath $lock).LastWriteTime
    if ($age.TotalHours -ge 6) {
        Add-Fail "stale lock age=$([math]::Round($age.TotalHours,1))h (do NOT delete blindly; check processes first)"
    } else {
        Add-Fail "lock held by a running process age=$([math]::Round($age.TotalHours,2))h (wait, do not start a second run)"
    }
} else {
    Add-Pass 'no state.json.lock'
}

# --- 4. today's remaining quota >= 1 (read-only; uses ops.quota) ---
try {
    $quotaJson = & .venv\Scripts\python.exe scripts\quota_probe.py
    $q = $quotaJson | ConvertFrom-Json
    if ([int]$q.remaining -ge 1) {
        Add-Pass "today quota remaining=$($q.remaining) (UTC $($q.day): used $($q.used)/$($q.cap))"
    } else {
        Add-Fail "today quota exhausted (UTC $($q.day): used $($q.used)/$($q.cap))"
    }
} catch {
    Add-Fail "quota check crashed: $($_.Exception.Message)"
}

# --- output + alert file ---
$stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMdd')
$alertDir = Join-Path $root 'data\ops\alerts'
if (-not (Test-Path $alertDir)) { New-Item -ItemType Directory -Force $alertDir | Out-Null }
$alertFile = Join-Path $alertDir "$stamp.txt"
$header = "selfcheck $(Get-Date -Format o) failures=$($failures.Count)"
Add-Content -LiteralPath $alertFile -Value $header -Encoding utf8
foreach ($l in $lines) { Add-Content -LiteralPath $alertFile -Value $l -Encoding utf8 }

foreach ($l in $lines) { Write-Output $l }
Write-Output "ALERT_FILE=$alertFile"

if ($failures.Count -gt 0) { exit 1 }
exit 0
