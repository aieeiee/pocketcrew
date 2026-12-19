param(
    [switch]$Register,
    [switch]$Remove,
    [switch]$Overlay,
    [switch]$EnforceCapacity
)
$ErrorActionPreference = 'Stop'
if ($Register -and $Remove) { throw 'Choose Register or Remove.' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'PocketCrew-Node-' + $identity.User.Value
$marker = 'PocketCrew per-user node ' + $identity.User.Value
$prior = Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue
if ($prior -and $prior.Description -ne $marker) { throw 'Existing task is unmanaged.' }
if ($Remove) {
    if ($prior) { Unregister-ScheduledTask -TaskPath '\' -TaskName $name -Confirm:$false }
    return
}
$base = Join-Path $HOME '.pocketcrew'
foreach ($relative in @('.', 'data', 'bin', 'data\slots.db', 'data\slots.peers.sqlite', 'bin\crew-dashboard.exe')) {
    $item = Get-Item -LiteralPath (Join-Path $base $relative) -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Unexpected linked path.' }
    if (!$item.PSIsContainer -and !$item.Length) { throw 'Missing installation or pairing data.' }
}
if (!$Register) {
    [pscustomobject]@{ Name = $name; Registered = [bool]$prior }
    return
}
$launch = '$env:CREW_ALLOW_OVERLAY=' + [int]$Overlay.IsPresent + ';$env:CREW_CAPACITY_ENFORCE=' + [int]$EnforceCapacity.IsPresent
$launch += ';$p=Join-Path $HOME ''.pocketcrew'';& (Join-Path $p ''bin\crew-dashboard.exe'') --headless --db (Join-Path $p ''data\desk.db'') --slots (Join-Path $p ''data\slots.db'');exit $LASTEXITCODE'
$shell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$action = New-ScheduledTaskAction -Execute $shell -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -Command "' + $launch + '"')
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
$principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$registration = @{
    TaskName = $name
    TaskPath = '\'
    Description = $marker
    Action = $action
    Trigger = $trigger
    Principal = $principal
    Settings = $settings
}
if ($prior) { $registration.Force = $true }
Register-ScheduledTask @registration
