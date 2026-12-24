param(
    [Parameter(Mandatory=$true)][string]$Binaries,
    [Parameter(Mandatory=$true)][string]$Registry,
    [Parameter(Mandatory=$true)][string]$Desk,
    [switch]$Overlay,
    [switch]$EnforceCapacity,
    [switch]$Register,
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$exe = Join-Path $Binaries 'crew-dashboard.exe'
$taskName = 'PocketCrew-Supervision'
$marker = 'PocketCrew managed per-user headless connection owner'
if ($Register -or $Remove) {
    $existing = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue
    if ($existing -and ($existing.Description -ne $marker -or $existing.Actions.Arguments -notlike "*$PSCommandPath*")) {
        throw 'Existing task is unmanaged'
    }
    if ($Remove) {
        if ($existing) {Unregister-ScheduledTask -TaskName $taskName -Confirm:$false}
        return
    }
    foreach ($path in @($Binaries,$Registry,$Desk,$PSCommandPath)) {
        if (![IO.Path]::IsPathRooted($path) -or $path -match '["\r\n]') {throw 'Use absolute paths'}
    }
    if (!(Test-Path -LiteralPath $exe -PathType Leaf) -or !(Test-Path -LiteralPath $Registry -PathType Leaf)) {throw 'Missing installation'}
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $params = '-NoProfile -NonInteractive -WindowStyle Hidden -File "{0}" -Binaries "{1}" -Registry "{2}" -Desk "{3}"' -f $PSCommandPath,$Binaries,$Registry,$Desk
    if ($Overlay) {$params += ' -Overlay'}
    if ($EnforceCapacity) {$params += ' -EnforceCapacity'}
    $shell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if (!(Test-Path -LiteralPath $shell -PathType Leaf)) {throw 'Windows PowerShell unavailable'}
    $action = New-ScheduledTaskAction -Execute $shell -Argument $params
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $taskName -Description $marker -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
    return
}
$env:CREW_ALLOW_OVERLAY = [int]$Overlay.IsPresent
$env:CREW_CAPACITY_ENFORCE = [int]$EnforceCapacity.IsPresent
& $exe --headless --db $Desk --slots $Registry
exit $LASTEXITCODE
