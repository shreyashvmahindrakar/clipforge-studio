$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
$env:PYTHONPATH = (Join-Path (Get-Location) 'backend')
& '.venv\Scripts\python.exe' -m app.workers.render_worker
