$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
& '.venv\Scripts\python.exe' -m app.workers.publish_worker
if ($LASTEXITCODE -ne 0) { throw 'Publish worker stopped with an error' }
