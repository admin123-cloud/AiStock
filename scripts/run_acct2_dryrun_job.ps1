param(
    [Parameter(Mandatory=$true)]
    [ValidateSet("premarket", "intraday", "eod")]
    [string]$Mode
)

$ErrorActionPreference = "Stop"

# 周末静默跳过（节假日即使触发，行情接口返回昨收且非交易时段由策略层保护）
$dow = (Get-Date).DayOfWeek
if ($dow -eq [System.DayOfWeek]::Saturday -or $dow -eq [System.DayOfWeek]::Sunday) {
    exit 0
}

$logDir = "F:\Aistock\runtime\acct2_managed\logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$dateTag = Get-Date -Format "yyyyMMdd"
$logFile = Join-Path $logDir "$dateTag.log"
$ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

$pythonExe = "F:\python3.10\python.exe"
if (-not (Test-Path $pythonExe)) {
    $pythonExe = "python"
}
$runner = "F:\Aistock\code\scripts\acct2_dryrun_runner.py"

Add-Content -Path $logFile -Encoding UTF8 -Value "[$ts] === START mode=$Mode ==="
try {
    $output = & $pythonExe $runner $Mode 2>&1
    $rc = $LASTEXITCODE
    if ($output) {
        $output | Out-String | Add-Content -Path $logFile -Encoding UTF8
    }
    $tsEnd = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $logFile -Encoding UTF8 -Value "[$tsEnd] === END mode=$Mode rc=$rc ==="
    exit $rc
} catch {
    $tsErr = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $logFile -Encoding UTF8 -Value "[$tsErr] === ERROR mode=$Mode : $_ ==="
    exit 1
}
