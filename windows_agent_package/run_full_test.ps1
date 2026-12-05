param(
    [Parameter(Mandatory = $true)]
    [string]$OrderId,

    [Parameter(Mandatory = $true)]
    [string]$FilePath
)

$ErrorActionPreference = "Stop"
$worker = Join-Path $PSScriptRoot "automation_worker.py"

if (-not (Test-Path -LiteralPath $worker -PathType Leaf)) {
    throw "Не найден automation_worker.py: $worker"
}
if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
    throw "Не найден исходный файл: $FilePath"
}

$required = @("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "TELEGRAM_BOT_TOKEN")
foreach ($name in $required) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name))) {
        throw "Не задана переменная окружения $name"
    }
}

Write-Host "Запускаю полный тест заказа $OrderId" -ForegroundColor Cyan
Write-Host "Файл: $FilePath" -ForegroundColor DarkCyan

& py -3.13 $worker `
    --force-order $OrderId `
    --file $FilePath `
    --run-task

if ($LASTEXITCODE -ne 0) {
    throw "Автоматизатор завершился с кодом $LASTEXITCODE"
}

Write-Host "Полный тест завершён без ошибки запуска." -ForegroundColor Green
