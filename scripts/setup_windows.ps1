$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
if (-not (Test-Path '.venv')) { py -3 -m venv .venv }
& '.venv\Scripts\python.exe' -m pip install -e '.[dev,media,analysis,face,mcp,publish,youtube]'
if ($LASTEXITCODE -ne 0) { throw 'Python dependency install failed' }
New-Item -ItemType Directory -Force storage | Out-Null
& '.venv\Scripts\python.exe' -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw 'Database migration failed' }
Push-Location frontend
try {
  npm ci
  if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency install failed' }
} finally { Pop-Location }
Write-Host 'Setup complete. Run scripts/download_models.ps1 once, then start the backend, stream, analysis, render, publish workers, and frontend in separate terminals.'

