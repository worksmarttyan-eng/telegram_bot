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
$stdoutPath = Join-Path $PSScriptRoot "bot_scheduled_stdout.log"
$botPath = Join-Path $PSScriptRoot "bot.py"

$process = Start-Process `
    -FilePath $python `
    -ArgumentList @("`"$botPath`"") `
    -WorkingDirectory $PSScriptRoot `
    -RedirectStandardOutput $stdoutPath `
    -RedirectStandardError $logPath `
    -PassThru

$process.WaitForExit()
exit $process.ExitCode
