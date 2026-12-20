$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path ".venv\Scripts\python.exe")) {
  throw "Existing .venv not found. Install dependencies separately before offline launch."
}

. .\.venv\Scripts\Activate.ps1

if (-not (Test-Path ".env")) {
  Copy-Item ".env.example" ".env"
  Write-Host "Created .env from .env.example"
}

# Load .env (simple KEY=VALUE)
Get-Content ".env" | ForEach-Object {
  if ($_ -match '^\s*#' -or $_ -match '^\s*$') { return }
  $k,$v = $_ -split '=',2
  if ($k -and $v) { [Environment]::SetEnvironmentVariable($k.Trim(), $v.Trim(), "Process") }
}

$hostAddr = if ($env:NZP_HOST) { $env:NZP_HOST } else { "127.0.0.1" }
$port = if ($env:NZP_PORT) { $env:NZP_PORT } else { "8000" }

if ($hostAddr -notin @("127.0.0.1", "localhost", "::1")) { throw "Non-local host refused." }

Write-Host "Starting NonZeroPath at http://$hostAddr`:$port"
python -m uvicorn app.main:app --host $hostAddr --port $port --no-proxy-headers
