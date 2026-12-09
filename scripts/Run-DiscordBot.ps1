param([switch]$Check)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$directory = Join-Path $env:LOCALAPPDATA 'EnduranceAgent'
$names = @(
    'INTERVALS_ATHLETE_ID', 'INTERVALS_API_KEY', 'DISCORD_WEBHOOK_URL',
    'DISCORD_BOT_TOKEN', 'DISCORD_GUILD_ID', 'DISCORD_CHANNEL_ID', 'DISCORD_USER_ID'
)
if (-not (Test-Path -LiteralPath $python)) { throw 'Run uv sync --locked first.' }
try {
    foreach ($file in @('secrets.xml', 'bot-secrets.xml')) {
        $path = Join-Path $directory $file
        if (-not (Test-Path -LiteralPath $path)) { throw "Missing $file. Run the corresponding secrets setup script locally." }
        $secrets = Import-Clixml -LiteralPath $path
        foreach ($name in $names) {
            if ($secrets.ContainsKey($name)) {
                $credential = [System.Management.Automation.PSCredential]::new('unused', $secrets[$name])
                [Environment]::SetEnvironmentVariable($name, $credential.GetNetworkCredential().Password, 'Process')
            }
        }
    }
    $arguments = @('-m', 'endurance_agent.discord_bot', '--root', $root)
    if ($Check) {
        & $python @arguments --check
        $result = $LASTEXITCODE
    }
    else {
        $state = Join-Path $root 'state'
        New-Item -ItemType Directory -Force -Path $state | Out-Null
        $log = Join-Path $state 'discord-bot.log'
        $errorLog = Join-Path $state 'discord-bot-errors.log'
        foreach ($file in @($log, $errorLog)) {
            if (Test-Path -LiteralPath $file) {
                Move-Item -LiteralPath $file -Destination ($file + '.previous') -Force
            }
        }
        # Windows PowerShell can terminate a native stderr pipeline under Stop.
        $launcherPid = $PID
        $parentId = (Get-CimInstance Win32_Process -Filter "ProcessId=$PID").ParentProcessId
        $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$parentId"
        if ($parent -and $parent.Name -eq 'wscript.exe') {
            $launcherPid = $parentId
        }
        $process = Start-Process -FilePath $python -ArgumentList @(
            '-u', '-m', 'endurance_agent.discord_bot', '--root', ('"{0}"' -f $root),
            '--parent-pid', $launcherPid
        ) -RedirectStandardOutput $log -RedirectStandardError $errorLog -NoNewWindow -Wait -PassThru
        $result = $process.ExitCode
    }
}
finally {
    foreach ($name in $names) { [Environment]::SetEnvironmentVariable($name, $null, 'Process') }
}
exit $result
