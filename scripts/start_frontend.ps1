$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..\frontend')
if (-not (Test-Path 'node_modules')) { throw 'Run scripts/setup_windows.ps1 first' }
npm run dev

