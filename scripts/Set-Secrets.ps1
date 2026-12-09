$ErrorActionPreference = 'Stop'
$directory = Join-Path $env:LOCALAPPDATA 'EnduranceAgent'
New-Item -ItemType Directory -Force -Path $directory | Out-Null
$path = Join-Path $directory 'secrets.xml'
$secrets = if (Test-Path -LiteralPath $path) { Import-Clixml -LiteralPath $path } else { @{} }
foreach ($name in @('INTERVALS_ATHLETE_ID', 'INTERVALS_API_KEY')) {
    if ($secrets.ContainsKey($name)) {
        $replace = Read-Host "Replace saved $name? [y/N]"
        if ($replace -notin @('y', 'Y', 'yes', 'YES')) { continue }
    }
    $secrets[$name] = Read-Host $name -AsSecureString
}
$method = Read-Host 'Copy the Discord webhook URL in Discord, then press Enter to read the clipboard (or type M for manual entry)'
if ($method -in @('m', 'M')) {
    $secrets['DISCORD_WEBHOOK_URL'] = Read-Host 'Private Discord incoming webhook URL' -AsSecureString
}
elseif ([string]::IsNullOrWhiteSpace($method)) {
    $webhook = (Get-Clipboard -Raw).Trim()
    if ($webhook -notmatch '^https://(?:discord\.com|discordapp\.com)/api/webhooks/\d+/[\w-]+$') {
        throw 'Clipboard does not contain a valid Discord webhook URL. Use Copy Webhook URL in Discord and retry. Existing secrets were not changed.'
    }
    $secrets['DISCORD_WEBHOOK_URL'] = ConvertTo-SecureString $webhook -AsPlainText -Force
}
else {
    throw 'Choose Enter for clipboard or M for manual entry. Existing secrets were not changed.'
}
$secrets | Export-Clixml -LiteralPath $path
if ($webhook -and (Get-Clipboard -Raw).Trim() -ceq $webhook) {
    Set-Clipboard -Value ''
    $webhook = $null
    Write-Host 'Webhook saved without displaying it; clipboard cleared.'
}
Write-Host 'Stored using Windows DPAPI for this Windows user. No credentials were printed.'
