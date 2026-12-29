$ErrorActionPreference = 'Stop'
$taskNames = @('ClipForge-API', 'ClipForge-Stream', 'ClipForge-Analysis', 'ClipForge-Render', 'ClipForge-Publish', 'ClipForge-Packaging')
foreach ($taskName in $taskNames) {
  if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "Removed $taskName"
  }
}
