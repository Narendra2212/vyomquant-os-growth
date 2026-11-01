[CmdletBinding()]
param(
  [string]$RepoRoot = (Get-Location).Path
)
$ErrorActionPreference = 'Stop'
$target = Join-Path $RepoRoot '.env.example'
$addition = Join-Path $PSScriptRoot '..\.env.integration.example'
if (-not (Test-Path $target)) { throw "Not found: $target. Run from repository root or pass -RepoRoot." }
if (-not (Test-Path $addition)) { throw "Not found: $addition" }
$current = [IO.File]::ReadAllText($target)
$extra = [IO.File]::ReadAllText($addition)
$keys = @(
 'POSTMILL_BASE_URL','POSTMILL_API_KEY','TWENTY_BASE_URL','TWENTY_API_KEY',
 'CHATWOOT_BASE_URL','CHATWOOT_API_TOKEN','CHATWOOT_ACCOUNT_ID',
 'POSTHOG_BASE_URL','POSTHOG_PROJECT_TOKEN','LISTMONK_BASE_URL',
 'LISTMONK_USERNAME','LISTMONK_TOKEN','MAUTIC_BASE_URL','MAUTIC_AUTH_MODE',
 'MAUTIC_USERNAME','MAUTIC_PASSWORD','MAUTIC_CLIENT_ID','MAUTIC_CLIENT_SECRET',
 'MAUTIC_ACCESS_TOKEN','N8N_BASE_URL','N8N_API_KEY'
)
$missing = @()
foreach ($key in $keys) {
  if ($current -notmatch "(?m)^\s*$([regex]::Escape($key))=") { $missing += $key }
}
if ($missing.Count -eq 0) {
  Write-Host 'All connector placeholders already exist in .env.example; no changes made.'
  exit 0
}
$lines = $extra -split "`r?`n"
$filtered = $lines | Where-Object {
  $line = $_
  if ($line -match '^\s*([A-Z0-9_]+)=') { $missing -contains $Matches[1] } else { $true }
}
$backup = "$target.pre_unified_connectors_$(Get-Date -Format yyyyMMdd_HHmmss).bak"
Copy-Item $target $backup
[IO.File]::AppendAllText($target, "`r`n`r`n" + ($filtered -join "`r`n") + "`r`n", [Text.UTF8Encoding]::new($false))
Write-Host "Backup: $backup"
Write-Host "Added connector placeholders: $($missing -join ', ')"
Write-Host 'No secrets were generated or written.'
