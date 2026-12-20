$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
if (-not (Test-Path ".venv\Scripts\python.exe")) {
  py -3 -m venv .venv
}
. .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt > $null
python -m pytest -q
