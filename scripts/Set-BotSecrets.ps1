$ErrorActionPreference = 'Stop'
$directory = Join-Path $env:LOCALAPPDATA 'EnduranceAgent'
New-Item -ItemType Directory -Force -Path $directory | Out-Null
$path = Join-Path $directory 'bot-secrets.xml'
$secrets = if (Test-Path -LiteralPath $path) { Import-Clixml -LiteralPath $path } else { @{} }
$replace = if ($secrets.ContainsKey('DISCORD_BOT_TOKEN')) {
    Read-Host 'Replace saved bot token? [y/N]'
} else { 'y' }
$token = $null
if ($replace -in @('y', 'Y', 'yes', 'YES')) {
    $method = Read-Host 'Copy the bot TOKEN from Discord Developer Portal, then press Enter to read the clipboard (M for hidden manual entry)'
    if ($method -in @('m', 'M')) {
        $secureToken = Read-Host 'Bot token' -AsSecureString
        $credential = [System.Management.Automation.PSCredential]::new('unused', $secureToken)
        $token = $credential.GetNetworkCredential().Password.Trim()
    }
    elseif ([string]::IsNullOrWhiteSpace($method)) {
        $token = ([string](Get-Clipboard -Raw)).Trim()
    }
    else { throw 'Choose Enter for clipboard or M for manual entry. Nothing was saved.' }
    if ([string]::IsNullOrWhiteSpace($token) -or $token.Length -lt 30 -or $token -match '\s|://') {
        throw 'Expected a bot token, not a webhook URL or invite link. Nothing was saved.'
    }
    $secrets['DISCORD_BOT_TOKEN'] = ConvertTo-SecureString $token -AsPlainText -Force
}
Write-Host 'Enable Discord User Settings -> Advanced -> Developer Mode to copy IDs.'
foreach ($name in @('DISCORD_GUILD_ID', 'DISCORD_CHANNEL_ID', 'DISCORD_USER_ID')) {
    if ($secrets.ContainsKey($name)) {
        $replace = Read-Host "Replace saved $name? [y/N]"
        if ($replace -notin @('y', 'Y', 'yes', 'YES')) { continue }
    }
    $value = (Read-Host "$name (server, private channel, or YOUR user ID)").Trim()
    if ($value -notmatch '^[1-9]\d{14,21}$') {
        throw "Invalid $name. Use Copy ID, not a name or invite URL. Nothing was saved."
    }
    $secrets[$name] = ConvertTo-SecureString $value -AsPlainText -Force
}
$secrets | Export-Clixml -LiteralPath $path
if ($token -and ([string](Get-Clipboard -Raw)).Trim() -ceq $token) { Set-Clipboard -Value '' }
$token = $null
$credential = $null
Write-Host 'Bot token and allowlist saved with Windows DPAPI. Existing webhook/Intervals credentials were not changed.'
