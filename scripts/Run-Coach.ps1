param(
    [ValidateSet('poll', 'doctor', 'plan', 'approve-plan', 'publish', 'status', 'test-notification')]
    [string]$Command = 'poll',
    [string]$PlanHash = ''
)
$ErrorActionPreference = 'Stop'
if ($Command -eq 'poll') {
    $pacificNow = [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId(
        [DateTimeOffset]::UtcNow, 'Pacific Standard Time'
    )
    if ($pacificNow.Hour -lt 6 -or $pacificNow.Hour -gt 20) {
        Write-Host 'Polling skipped outside the 6 AM through 8 PM Pacific window. No APIs or AI were called.'
        exit 0
    }
}
$root = Split-Path -Parent $PSScriptRoot
$secretsPath = Join-Path $env:LOCALAPPDATA 'EnduranceAgent\secrets.xml'
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Run uv sync --locked first.' }
try {
    if (Test-Path -LiteralPath $secretsPath) {
        $secrets = Import-Clixml -LiteralPath $secretsPath
        foreach ($name in @('INTERVALS_ATHLETE_ID', 'INTERVALS_API_KEY', 'DISCORD_WEBHOOK_URL')) {
            $credential = New-Object System.Management.Automation.PSCredential('unused', $secrets[$name])
            [Environment]::SetEnvironmentVariable($name, $credential.GetNetworkCredential().Password, 'Process')
        }
    }
    $arguments = @('-m', 'endurance_agent.app', '--root', $root, $Command)
    if ($Command -eq 'approve-plan') {
        if (-not $PlanHash) { throw 'Provide -PlanHash with the reviewed plan SHA256.' }
        $arguments += @('--sha256', $PlanHash)
    }
    & $python @arguments
    $result = $LASTEXITCODE
}
finally {
    foreach ($name in @('INTERVALS_ATHLETE_ID', 'INTERVALS_API_KEY', 'DISCORD_WEBHOOK_URL')) {
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
}
exit $result
