$task = Get-ScheduledTask -TaskName 'PSM_Daily_Reporting_Automation'
Write-Host "=== PRINCIPAL ==="
$task.Principal | Format-List *
Write-Host "=== SETTINGS ==="
$task.Settings | Format-List *
Write-Host "=== TRIGGERS ==="
$task.Triggers | Format-List *
Write-Host "=== ACTIONS ==="
$task.Actions | Format-List *

