param(
    [switch]$ForceRestart
)

$ErrorActionPreference = 'Stop'
$root = if ($env:NUVO_ERP_PILOT_ROOT) { $env:NUVO_ERP_PILOT_ROOT } else { 'D:\work\erp-pilot' }
$pulsarRoot = if ($env:PULSAR_ROOT) { $env:PULSAR_ROOT } else { 'D:\work\pulsar' }
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logs | Out-Null

$urlFile = Join-Path $root 'meeting-tunnel-url.txt'
$funnelUrl = ([string]$env:PULSAR_MEETING_FUNNEL_URL).Trim().TrimEnd('/')
$tsDiscoverErr = ''
if ([string]::IsNullOrWhiteSpace($funnelUrl)) {
    try {
        $rawTs = (& tailscale status --json 2>$null) | Out-String
        if (-not [string]::IsNullOrWhiteSpace($rawTs)) {
            $tsInfo = $rawTs | ConvertFrom-Json
            $dnsName = ([string]$tsInfo.Self.DNSName).Trim().TrimEnd('.')
            if ($dnsName) { $funnelUrl = "https://$dnsName" }
        }
    } catch {
        $tsDiscoverErr = $_.Exception.Message
    }
}
if ([string]::IsNullOrWhiteSpace($funnelUrl)) {
    throw "PULSAR_MEETING_FUNNEL_URL not set and tailscale status --json returned no DNSName ($tsDiscoverErr)"
}

function Stop-MeetingWebIngest {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -like 'python*' -and ($_.CommandLine -like '*packages.meeting.web_ingest*' -or $_.CommandLine -like '*workflows.aide.meeting.web_ingest*')
    } | ForEach-Object {
        try { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } catch {}
    }
}

function Stop-LegacyCloudflared {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -like 'cloudflared*' -and $_.CommandLine -like '*127.0.0.1:8826*'
    } | ForEach-Object {
        try { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } catch {}
    }
}

function Test-FunnelActive {
    try {
        $out = (& tailscale funnel status 2>&1 | Out-String)
        return ($out -match 'Funnel on' -and $out -match '127\.0\.0\.1:8826')
    } catch {
        return $false
    }
}

function Write-AtomicUtf8([string]$TargetPath, [string]$Content) {
    $enc = New-Object System.Text.UTF8Encoding($false)
    $tmpPath = ($TargetPath + '.tmp.' + $PID + '.' + [Guid]::NewGuid().ToString('N'))
    try {
        [System.IO.File]::WriteAllText($tmpPath, $Content, $enc)
        if (Test-Path -LiteralPath $TargetPath) {
            [System.IO.File]::Replace($tmpPath, $TargetPath, [NullString]::Value, $true)
        } else {
            [System.IO.File]::Move($tmpPath, $TargetPath)
        }
    } catch {
        if (Test-Path -LiteralPath $tmpPath) {
            try { Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue } catch {}
        }
        throw
    }
}

$mutex = New-Object System.Threading.Mutex($false, 'Global\PulsarMeetingTunnel')
$mutexAcquired = $false
try {
    try {
        $mutexAcquired = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $mutexAcquired = $true
    }
    if (-not $mutexAcquired) {
        Write-Output 'MEETING_TUNNEL_BUSY another start-meeting-tunnel instance is running'
        exit 0
    }

    # Clean up any legacy trycloudflare process if lingering
    Stop-LegacyCloudflared

    # 1. Ensure web_ingest (127.0.0.1:8826) is listening without killing a healthy instance unless -ForceRestart
    $webListener = Get-NetTCPConnection -State Listen -LocalPort 8826 -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($ForceRestart -or (-not $webListener)) {
        Stop-MeetingWebIngest
        Start-Sleep -Milliseconds 500

        $py = Join-Path $pulsarRoot '.venv\Scripts\python.exe'
        $webOut = Join-Path $logs 'meeting-web-ingest.out.log'
        $webErr = Join-Path $logs 'meeting-web-ingest.err.log'
        Start-Process -FilePath $py `
            -ArgumentList @(
                '-X', 'utf8', '-m', 'packages.meeting.web_ingest',
                '--state-dir', $root,
                '--models-dir', (Join-Path $root 'meeting-models'),
                '--host', '127.0.0.1',
                '--port', '8826',
                '--auth-mode', 'token',
                '--token-ttl-hours', '24'
            ) `
            -WorkingDirectory $pulsarRoot `
            -WindowStyle Hidden `
            -RedirectStandardOutput $webOut `
            -RedirectStandardError $webErr

        $ready = $false
        for ($i = 0; $i -lt 30; $i++) {
            $l = Get-NetTCPConnection -State Listen -LocalPort 8826 -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($l) { $ready = $true; break }
            Start-Sleep -Milliseconds 500
        }
        if (-not $ready) {
            Write-Error "web_ingest failed to listen on 127.0.0.1:8826"
            if (Test-Path -LiteralPath $webErr) { Get-Content -LiteralPath $webErr -Tail 30 }
            exit 1
        }
    }

    # 2. Ensure Tailscale Funnel -> http://127.0.0.1:8826 (permanent HTTPS domain)
    if ($ForceRestart -or (-not (Test-FunnelActive))) {
        $funnelOut = (& tailscale funnel --bg 8826 2>&1 | Out-String)
        if (-not (Test-FunnelActive)) {
            Write-Error ("Tailscale Funnel failed to activate for 8826: " + $funnelOut.Trim())
            exit 1
        }
    }

    Write-AtomicUtf8 -TargetPath $urlFile -Content $funnelUrl
    Write-Output ("MEETING_TUNNEL_READY url=" + $funnelUrl + " backend=tailscale-funnel")
} finally {
    if ($mutexAcquired) {
        try { $mutex.ReleaseMutex() } catch {}
    }
    $mutex.Dispose()
}
