param(
    [Parameter(Mandatory=$true)][string]$Config,
    [Parameter(Mandatory=$true)][string]$Python,
    [ValidateRange(5,15)][int]$Minutes=15
)
$ErrorActionPreference = 'Stop'
$folder = Split-Path -Parent $PSCommandPath
$script = Join-Path $folder 'account_sync.py'
foreach ($path in @($Config,$Python,$script)) {
    if (![IO.Path]::IsPathRooted($path) -or $path -match '["\r\n]' -or !(Test-Path -LiteralPath $path -PathType Leaf)) {throw 'Expected absolute installed files'}
}
$task = 'PocketCrew-AccountSync'
if (Get-ScheduledTask -TaskName $task -TaskPath '\' -ErrorAction SilentlyContinue) {throw 'Account sync already registered'}
$owner = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $owner -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $Python -Argument ('-I -B "{0}" --config "{1}"' -f $script,$Config) -WorkingDirectory $folder
$login = New-ScheduledTaskTrigger -AtLogOn -User $owner
$periodic = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes($Minutes) -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 12) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $task -Description 'PocketCrew read-only CLI observations for the local account ledger' -Action $action -Principal $principal -Settings $settings -Trigger @($login,$periodic)
