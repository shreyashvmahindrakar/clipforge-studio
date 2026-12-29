$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
if (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'vision_provider.local.ps1')) {
  . (Join-Path $PSScriptRoot 'vision_provider.local.ps1')
}
$env:PYTHONPATH = (Join-Path (Get-Location) 'backend')
& '.\.venv\Scripts\python.exe' -m app.workers.packaging_worker
