$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
& '.venv\Scripts\python.exe' -m mcp_server.server
if ($LASTEXITCODE -ne 0) { throw 'ClipForge MCP server stopped with an error' }
