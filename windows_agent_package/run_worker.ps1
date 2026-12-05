$ErrorActionPreference = "Stop"
$worker = Join-Path $PSScriptRoot "automation_worker.py"
Set-Location $PSScriptRoot

if (-not (Test-Path -LiteralPath $worker -PathType Leaf)) {
    throw "automation_worker.py was not found: $worker"
}

$required = @("SUPABASE_URL")
foreach ($name in $required) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name))) {
        throw "Required environment variable is missing: $name"
    }
}
if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable("SUPABASE_WORKER_KEY")) -and
    [string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable("SUPABASE_SERVICE_KEY"))) {
    throw "Required environment variable is missing: SUPABASE_WORKER_KEY or SUPABASE_SERVICE_KEY"
}

Write-Host "Automatic order worker is running. Keep this window open." -ForegroundColor Cyan
Write-Host "Orders are checked every 30 seconds during the configured Kyiv schedule." -ForegroundColor DarkCyan

& py -3.13 $worker --poll-seconds 30

if ($LASTEXITCODE -ne 0) {
    throw "Worker exited with code $LASTEXITCODE"
}
