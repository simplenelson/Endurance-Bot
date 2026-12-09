param([string]$TaskName = 'EnduranceAgent-DiscordBot')
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot 'Run-DiscordBot.ps1'
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    throw 'Bot task already exists. Review it in Task Scheduler; no existing task was changed.'
}
& powershell.exe -NoProfile -File $runner -Check
if ($LASTEXITCODE -ne 0) { throw 'Bot configuration check failed; no task registered.' }
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$hiddenRunner = Join-Path $PSScriptRoot 'Run-DiscordBot-Hidden.vbs'
$action = New-ScheduledTaskAction -Execute 'wscript.exe' -WorkingDirectory $root -Argument (
    '//B //NoLogo "{0}"' -f $hiddenRunner
)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description (
        'Private Discord coach: listens while signed in, all hours; no periodic AI calls. Automatic polling is a separate daytime task.'
    ) | Out-Null
$started = Get-Date
Start-ScheduledTask -TaskName $TaskName
$ready = Join-Path $root 'state\discord-bot-ready.txt'
$deadline = $started.AddSeconds(45)
do {
    Start-Sleep -Seconds 2
    $task = Get-ScheduledTask -TaskName $TaskName
    if ((Test-Path -LiteralPath $ready) -and (Get-Item -LiteralPath $ready).LastWriteTime -ge $started) {
        Write-Host "Registered $TaskName and verified Discord connected. Try /status in your configured private channel."
        return
    }
    if ($task.State -ne 'Running') { break }
} while ((Get-Date) -lt $deadline)
throw 'Bot task registered but connection readiness was not confirmed. Inspect state\discord-bot.log and the task LastTaskResult before retrying.'
