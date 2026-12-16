$ErrorActionPreference = "Stop"

$python = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    throw "프로젝트 가상환경을 찾을 수 없습니다. 먼저 .venv를 만드세요."
}

$hostAddress = if ($env:FLIP5_API_HOST) { $env:FLIP5_API_HOST } else { "127.0.0.1" }
$port = if ($env:FLIP5_API_PORT) { $env:FLIP5_API_PORT } else { "8787" }

& $python -m uvicorn app.main:app --app-dir $PSScriptRoot --host $hostAddress --port $port
