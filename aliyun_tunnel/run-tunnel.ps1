$ErrorActionPreference = 'Continue'
$base = Split-Path -Parent $MyInvocation.MyCommand.Path
$ssh = Join-Path $env:WINDIR 'System32\OpenSSH\ssh.exe'
$key = Join-Path $base 'id_ed25519'
$known = Join-Path $base 'known_hosts'
$log = Join-Path $base 'tunnel.log'
$oldLog = Join-Path $base 'tunnel.old.log'

while ($true) {
    try {
        if ((Test-Path -LiteralPath $log) -and ((Get-Item -LiteralPath $log).Length -gt 5242880)) {
            Move-Item -LiteralPath $log -Destination $oldLog -Force
        }
        $stamp = [DateTimeOffset]::UtcNow.ToString('o')
        Add-Content -LiteralPath $log -Encoding UTF8 -Value "$stamp starting reverse tunnel to Aliyun"
        & $ssh -N -T -i $key -o BatchMode=yes -o IdentitiesOnly=yes `
            -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$known `
            -o GlobalKnownHostsFile=NUL -o UpdateHostKeys=no -o CheckHostIP=no `
            -o ExitOnForwardFailure=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 `
            -o ServerAliveCountMax=3 -o PreferredAuthentications=publickey `
            -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no `
            -R 127.0.0.1:18871:127.0.0.1:7871 `
            -R 127.0.0.1:18872:127.0.0.1:18872 yolo-tunnel@106.14.205.112 2>&1 |
            ForEach-Object { Add-Content -LiteralPath $log -Encoding UTF8 -Value "$stamp $_" }
        $code = $LASTEXITCODE
        $stamp = [DateTimeOffset]::UtcNow.ToString('o')
        Add-Content -LiteralPath $log -Encoding UTF8 -Value "$stamp disconnected rc=$code; retrying"
    } catch {
        $stamp = [DateTimeOffset]::UtcNow.ToString('o')
        Add-Content -LiteralPath $log -Encoding UTF8 -Value "$stamp supervisor error: $($_.Exception.Message)"
    }
    Start-Sleep -Seconds 5
}
