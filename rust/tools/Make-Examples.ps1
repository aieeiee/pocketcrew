param(
  [Parameter(Mandatory)][ValidatePattern('^[\p{L}\d_-]{1,80}$')][string]$Actor,
  [Parameter(Mandatory)][ValidateSet('lead','worker')][string]$Role,
  [string]$State,
  [string]$Slots = $env:CREW_SLOTS,
  [string]$Repository = $env:CREW_REPO,
  [string]$Base = $env:CREW_BASE
)
$ErrorActionPreference = 'Stop'
if (-not $State) { $State = Join-Path $PSScriptRoot 'data' }
$exe = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'crew-mcp.exe')).Path
if ($State -notmatch '^(?:[a-zA-Z]:[\\/]|\\\\[^\\]+\\[^\\]+)') { throw 'Use an absolute local state path.' }
if ([bool]$Repository -ne [bool]$Base) { throw 'Supply both repository and branch, or neither.' }
$stateDir = New-Item -ItemType Directory -Path $State -Force
$db = Join-Path $stateDir.FullName 'desk.db'
$options = @('--db',$db,'--actor',$Actor,'--role',$Role)
if ($Role -eq 'lead') { $options += '--auto-lead' }
if ($Slots -and $Role -eq 'lead') {
  if ($Slots -notmatch '^(?:[a-zA-Z]:[\\/]|\\\\[^\\]+\\[^\\]+)') { throw 'Use an absolute slots path.' }
  $options += @('--slots',$Slots)
}
$cfg = @{command=$exe;args=$options}
$native = @(
  '[mcp_servers.pocketcrew]'
  ('command = ' + (ConvertTo-Json -InputObject $exe -Compress))
  ('args = ' + (ConvertTo-Json -InputObject $options -Compress))
)
if ($Repository) {
  $cfg.env = @{CREW_REPO=$Repository;CREW_BASE=$Base}
  $native += @(
    '[mcp_servers.pocketcrew.env]'
    ('CREW_REPO = ' + (ConvertTo-Json -InputObject $Repository -Compress))
    ('CREW_BASE = ' + (ConvertTo-Json -InputObject $Base -Compress))
  )
}
$hostJson = @{mcpServers=@{pocketcrew=$cfg}} | ConvertTo-Json -Depth 6
$utf8 = New-Object System.Text.UTF8Encoding($false)
$folder = Join-Path $PSScriptRoot 'examples'
New-Item -ItemType Directory -Path $folder -Force | Out-Null
$stem = Join-Path $folder "$Role-$Actor"
[IO.File]::WriteAllText("$stem.json",$hostJson,$utf8)
[IO.File]::WriteAllText("$stem.toml",($native -join [Environment]::NewLine),$utf8)
Write-Output "MCP configuration examples only: $stem.json and $stem.toml"
