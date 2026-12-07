$task = Get-ScheduledTask -TaskName 'PSM_Daily_Reporting_Automation'
$action = $task.Actions
Write-Host "Current Action: $($action.Execute) $($action.Arguments)"

$newAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File ""c:\Users\spart\OneDrive\Documents\psm-reports-automation-main\scripts\run_scheduled_daily.ps1""" -WorkingDirectory "c:\Users\spart\OneDrive\Documents\psm-reports-automation-main"

Set-ScheduledTask -TaskName 'PSM_Daily_Reporting_Automation' -Action $newAction | Out-Null

$updated = Get-ScheduledTask -TaskName 'PSM_Daily_Reporting_Automation'
Write-Host "Updated Action: $($updated.Actions.Execute) $($updated.Actions.Arguments)"

