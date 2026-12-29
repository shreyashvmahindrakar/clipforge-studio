$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
if (-not (Test-Path '.venv\Scripts\python.exe')) { throw 'Run scripts/setup_windows.ps1 first' }
& '.venv\Scripts\python.exe' -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw 'Database migration failed' }
$env:PYTHONPATH = (Join-Path (Get-Location) 'backend')
& '.venv\Scripts\python.exe' -m app.workers.stream_worker
