<#
.SYNOPSIS
  Stores third-party API keys in AWS SSM Parameter Store as SecureString.
  Values are typed hidden, sent via a temporary JSON file (deleted immediately), never written to the repo.
.EXAMPLE
  .\infra\powershell\Set-GrowthSecrets.ps1               # prompts for each key; Enter skips
  .\infra\powershell\Set-GrowthSecrets.ps1 -Only SMTP_PASSWORD
#>
param(
    [string]$Region = 'ap-south-1',
    [string]$Project = 'vyomquant-growth',
    [string[]]$Only
)
$ErrorActionPreference = 'Stop'
$keys = @(
    @{ Name = 'XAI_API_KEY'; Secret = $true; Hint = 'console.x.ai -> API Keys' },
    @{ Name = 'SMTP_HOST'; Secret = $false; Hint = 'e.g. smtp.zoho.in' },
    @{ Name = 'SMTP_PORT'; Secret = $false; Hint = '587' },
    @{ Name = 'SMTP_USER'; Secret = $false; Hint = 'outreach mailbox login' },
    @{ Name = 'SMTP_PASSWORD'; Secret = $true; Hint = 'app password' },
    @{ Name = 'SMTP_FROM'; Secret = $false; Hint = 'e.g. narendra@yourdomain' },
    @{ Name = 'YOUTUBE_API_KEY'; Secret = $true; Hint = 'Google Cloud -> YouTube Data API v3' },
    @{ Name = 'TELEGRAM_BOT_TOKEN'; Secret = $true; Hint = '@BotFather' },
    @{ Name = 'TELEGRAM_CHANNEL_ID'; Secret = $false; Hint = 'e.g. @vyomquant (n8n path only)' },
    # Not a secret, but the deployed .env is seeded from .env.example where this is false, so
    # SSM is the only place that can switch the in-app Telegram connector on for a deployment.
    @{ Name = 'TELEGRAM_PUBLISH_ENABLED'; Secret = $false; Hint = 'true to enable in-app Telegram publishing' },
    @{ Name = 'TELEGRAM_FOUNDER_CHAT_ID'; Secret = $false; Hint = 'your numeric chat id' },
    @{ Name = 'FB_PAGE_ID'; Secret = $false; Hint = 'optional' },
    @{ Name = 'FB_PAGE_TOKEN'; Secret = $true; Hint = 'optional' },
    @{ Name = 'DISCORD_WEBHOOK_URL'; Secret = $true; Hint = 'optional' },
    @{ Name = 'DEVTO_API_KEY'; Secret = $true; Hint = 'optional' }
)
if ($Only) { $keys = $keys | Where-Object { $Only -contains $_.Name } }
$utf8 = New-Object System.Text.UTF8Encoding($false)
foreach ($k in $keys) {
    $prompt = "$($k.Name) ($($k.Hint); Enter to skip)"
    if ($k.Secret) {
        $sec = Read-Host -Prompt $prompt -AsSecureString
        $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
        try { $value = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
    } else {
        $value = Read-Host -Prompt $prompt
    }
    if ([string]::IsNullOrWhiteSpace($value)) { continue }
    $tmp = Join-Path ([IO.Path]::GetTempPath()) ("p-" + [Guid]::NewGuid().ToString('N') + '.json')
    try {
        $json = ConvertTo-Json -InputObject @{ Name = "/$Project/$($k.Name)"; Type = 'SecureString'; Value = $value.Trim(); Overwrite = $true }
        [IO.File]::WriteAllText($tmp, $json, $utf8)
        $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
        try { $out = & aws ssm put-parameter --region $Region --no-cli-pager --cli-input-json ('file://' + ($tmp -replace '\\', '/')) 2>&1; $code = $LASTEXITCODE }
        finally { $ErrorActionPreference = $prev }
        if ($code -ne 0) { Write-Host "  failed: $($k.Name): $out" -ForegroundColor Red } else { Write-Host "  saved $($k.Name)" -ForegroundColor Green }
    } finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
        $value = $null
    }
}
Write-Host "`nDone. Apply with: .\infra\powershell\Deploy-GrowthOS.ps1"
