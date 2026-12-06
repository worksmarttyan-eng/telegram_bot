$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$pythonCandidates = @(
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
    "C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe"
)
$python = $pythonCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $python) {
    throw "Python 3.13 не найден. Проверенные пути: $($pythonCandidates -join ', ')"
}

$logPath = Join-Path $PSScriptRoot "bot_scheduled.log"
& $python (Join-Path $PSScriptRoot "bot.py") 1>> $logPath 2>&1
$exitCode = $LASTEXITCODE
exit $exitCode
