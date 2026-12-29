$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
if (-not (Test-Path '.venv\Scripts\python.exe')) { throw 'Run scripts/setup_windows.ps1 first' }
$env:PYTHONPATH = (Join-Path (Get-Location) 'backend')
& '.venv\Scripts\python.exe' -m app.analysis.download_models
if ($LASTEXITCODE -ne 0) { throw 'Model download failed' }
