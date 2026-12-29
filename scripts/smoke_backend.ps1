$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
$python = Join-Path (Get-Location) '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { throw 'Run scripts/setup_windows.ps1 first' }
$env:PYTHONPATH = (Join-Path (Get-Location) 'backend')
$server = Start-Process -FilePath $python -ArgumentList @('-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8765') -PassThru -WindowStyle Hidden
try {
  $health = $null
  for ($attempt = 0; $attempt -lt 20; $attempt++) {
    try {
      $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8765/api/health' -TimeoutSec 2
      break
    } catch { Start-Sleep -Milliseconds 500 }
  }
  if ($null -eq $health -or $health.status -ne 'ok') { throw 'Backend health check did not succeed' }
  Write-Host ("API healthy: " + ($health | ConvertTo-Json -Compress))
} finally {
  Stop-Process -Id $server.Id -Force -ErrorAction SilentlyContinue
}
