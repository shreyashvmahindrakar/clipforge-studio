param([switch]$ReplaceExisting)
$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Run scripts/setup_windows.ps1 before installing autostart tasks.' }
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$userName = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $userName -LogonType Interactive -RunLevel Limited
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userName
$settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
$tasks = @{
  'ClipForge-API' = 'start_backend.ps1'
  'ClipForge-Stream' = 'start_worker.ps1'
  'ClipForge-Analysis' = 'start_analysis.ps1'
  'ClipForge-Render' = 'start_render.ps1'
  'ClipForge-Publish' = 'start_publish.ps1'
  'ClipForge-Packaging' = 'start_packaging.ps1'
}
foreach ($taskName in $tasks.Keys) {
  $existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
  if ($existing -and -not $ReplaceExisting) { throw "Task $taskName already exists. Rerun with -ReplaceExisting to replace it." }
}
foreach ($taskName in $tasks.Keys) {
  $scriptPath = Join-Path $PSScriptRoot $tasks[$taskName]
  $arguments = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $scriptPath
  $action = New-ScheduledTaskAction -Execute $powershell -Argument $arguments -WorkingDirectory $projectRoot
  Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'ClipForge Studio local background process' -Force | Out-Null
  Write-Host "Installed $taskName for $userName"
}
Write-Host 'Tasks will start at your next sign-in. Run scripts/remove_autostart.ps1 to remove them.'
