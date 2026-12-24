param(
    [Parameter(Mandatory=$true)][string]$Profiles,
    [Parameter(Mandatory=$true)][string]$Root,
    [Parameter(Mandatory=$true)][string]$Binary
)
$ErrorActionPreference = 'Stop'
foreach ($path in @($Profiles,$Root,$Binary)) {
    if (![IO.Path]::IsPathRooted($path) -or $path -match '["\r\n]' -or !(Test-Path -LiteralPath $path)) {throw 'Expected installed absolute paths'}
}
$Root = (Get-Item -LiteralPath $Root).FullName
$Profiles = (Get-Item -LiteralPath $Profiles).FullName
$Binary = (Get-Item -LiteralPath $Binary).FullName
if (!(Test-Path -LiteralPath $Root -PathType Container) -or (Split-Path $Binary -Leaf) -ne 'crew-project.exe') {throw 'Invalid relay installation'}
$config = Get-Content -LiteralPath $Profiles -Raw -Encoding UTF8 | ConvertFrom-Json
$matched = @($config.roots | Where-Object { [IO.Path]::GetFullPath($_.root) -eq $Root })
if ($matched.Count -ne 1 -or !(Test-Path -LiteralPath $config.registry -PathType Leaf)) {throw 'Expected a registered root and ledger'}
$sha = [Security.Cryptography.SHA256]::Create()
try {
    $bytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Root.ToUpperInvariant()))
    $name = 'PocketCrew-Relay-' + [BitConverter]::ToString($bytes,0,8).Replace('-','')
} finally { $sha.Dispose() }
if (Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue) {throw 'Relay already registered'}
$owner = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $owner -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $Binary -Argument ('"{0}" service relay' -f $Profiles) -WorkingDirectory $Root
$login = New-ScheduledTaskTrigger -AtLogOn -User $owner
$settings = New-ScheduledTaskSettingsSet -Hidden -StartWhenAvailable -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $name -Description 'PocketCrew approved peer worker relay for one registered root' -Action $action -Principal $principal -Settings $settings -Trigger $login
