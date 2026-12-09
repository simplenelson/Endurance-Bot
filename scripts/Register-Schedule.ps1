param(
    [string]$TaskName = 'EnduranceAgent-Hourly',
    [switch]$LoggedInOnly
)
$ErrorActionPreference = 'Stop'
$runner = Join-Path $PSScriptRoot 'Run-Coach.ps1'
$root = Split-Path -Parent $PSScriptRoot
$state = Join-Path $root 'state'
New-Item -ItemType Directory -Force -Path $state | Out-Null
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -WorkingDirectory $root -Argument (
    '-NoProfile -NonInteractive -File "{0}" -Command poll' -f $runner
)
if ((Get-TimeZone).Id -ne 'Pacific Standard Time') {
    throw 'This schedule requires the Windows timezone to be Pacific Time (US & Canada).'
}
$triggers = @(6..20 | ForEach-Object {
    New-ScheduledTaskTrigger -Daily -At ((Get-Date).Date.AddHours($_))
})
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 50) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    throw 'Task already exists. Review it in Task Scheduler instead of silently replacing it.'
}
$description = 'Hourly 6 AM through 8 PM Pacific; final run includes the daily summary. No overnight catch-up runs.'
if ($LoggedInOnly) {
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $settings `
        -Principal $principal -Description $description | Out-Null
    Write-Host "Registered $TaskName for signed-in operation, including a locked screen. It will not run after sign-out."
    return
}
Write-Host 'Use the SAME Windows account that authenticated Garmin/Copilot and stored secrets.'
Write-Host 'A Windows account password (not Windows Hello PIN) is required to run while logged out.'
$credential = Get-Credential -UserName $user -Message 'Scheduled task account'
if ($null -eq $credential -or $credential.UserName -ne $user) {
    throw 'The scheduled task must use the current Windows account.'
}
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $settings `
    -User $user -Password $credential.GetNetworkCredential().Password -Description $description | Out-Null
Write-Host "Registered $TaskName. Verify its first LastTaskResult and iPhone Discord notifications."
