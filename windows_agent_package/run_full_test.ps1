param(
    [Parameter(Mandatory = $true)]
    [string]$OrderId,

    [Parameter(Mandatory = $true)]
    [string]$FilePath
)

$ErrorActionPreference = "Stop"
$worker = Join-Path $PSScriptRoot "automation_worker.py"

if (-not (Test-Path -LiteralPath $worker -PathType Leaf)) {
    throw "automation_worker.py was not found: $worker"
}
if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
    throw "Source file was not found: $FilePath"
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

Write-Host "Starting full test for order $OrderId" -ForegroundColor Cyan
Write-Host "Source file: $FilePath" -ForegroundColor DarkCyan

& py -3.13 $worker `
    --force-order $OrderId `
    --file $FilePath

if ($LASTEXITCODE -ne 0) {
    throw "Worker exited with code $LASTEXITCODE"
}

Write-Host "Full test finished without a startup error." -ForegroundColor Green
