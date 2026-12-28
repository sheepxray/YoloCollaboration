$ErrorActionPreference = 'Stop'
$base = 'C:\ProgramData\YoloCollaboration\aliyun-tunnel'
$taskName = 'YoloAliyunTunnel'

$required = @('id_ed25519', 'known_hosts', 'run-tunnel.ps1')
foreach ($name in $required) {
    $path = Join-Path $base $name
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing $path" }
}

# Only SYSTEM and the local Administrators group may read the tunnel key.
# SIDs make the ACL independent of the display language of Windows.
$icacls = Join-Path $env:WINDIR 'System32\icacls.exe'
# Do not combine /T with /inheritance:r on this directory: on the tested
# Windows host that left the child files with empty DACLs, so even SYSTEM
# received access denied. Restrict the directory first, then reset each
# child to inherit only its two protected ACEs.
& $icacls $base /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Unable to restrict $base, icacls=$LASTEXITCODE" }
foreach ($file in Get-ChildItem -LiteralPath $base -File -Force) {
    & $icacls $file.FullName /reset | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Unable to reset inherited ACL on $($file.FullName), icacls=$LASTEXITCODE" }
}

$powershell = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
$arguments = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + (Join-Path $base 'run-tunnel.ps1') + '"'
$action = New-ScheduledTaskAction -Execute $powershell -Argument $arguments -WorkingDirectory $base
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Description 'Persistent outbound reverse SSH tunnel to Aliyun for the YOLO collaboration LAN service.' -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State
Get-ScheduledTaskInfo -TaskName $taskName | Select-Object LastRunTime, LastTaskResult, NextRunTime
