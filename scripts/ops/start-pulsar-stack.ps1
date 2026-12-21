# Idempotent cutover stack starter: DingTalk robot Stream receiver -> Pulsar serve.
# Run at logon and every 5 minutes by the Pulsar-Cutover-Stack scheduled task.
# WeCom (aibot-recv.mjs + wecom_pulsar_bridge.py) was retired on 2026-12-05; any leftover
# WeCom processes are stopped so they cannot keep consuming the old channel.
$ErrorActionPreference = 'Continue'
$root = 'D:\work\erp-pilot'
$log = Join-Path $root 'stack-autostart.log'
$py = 'D:\work\pulsar\.venv\Scripts\python.exe'
$robotLauncher = Join-Path $root 'scripts\start_dws_robot_receiver.py'
$pilot = Join-Path $root 'start-pilot.ps1'

function Write-Log([string]$message) {
    $line = '[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message
    try { Add-Content -LiteralPath $log -Value $line -Encoding UTF8 } catch { }
}

function Get-RobotReceiver {
    @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -like 'python*' -and $_.CommandLine -like '*robot_receiver*'
    })
}

function Stop-LegacyWeCom {
    $legacy = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        ($_.Name -eq 'node.exe' -and $_.CommandLine -like '*aibot-recv.mjs*') -or
        ($_.Name -like 'python*' -and $_.CommandLine -like '*wecom_pulsar_bridge.py*')
    })
    foreach ($p in $legacy) {
        try {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
            Write-Log "stopped legacy WeCom process pid=$($p.ProcessId) ($($p.Name))"
        } catch {
            Write-Log "WARN could not stop legacy WeCom process pid=$($p.ProcessId): $($_.Exception.Message)"
        }
    }
}

function Start-RobotReceiver {
    if ((Test-Path -LiteralPath $py) -and (Test-Path -LiteralPath $robotLauncher)) {
        Start-Process -FilePath $py `
            -ArgumentList @($robotLauncher) `
            -WorkingDirectory 'D:\work\pulsar' `
            -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $root 'dws-robot-recv.out.log') `
            -RedirectStandardError (Join-Path $root 'dws-robot-recv.err.log')
        Write-Log 'robot receiver started'
    } else {
        Write-Log "ERROR robot receiver launcher missing: $py / $robotLauncher"
    }
}

$mutex = New-Object System.Threading.Mutex($false, 'Local\PulsarCutoverStack')
if (-not $mutex.WaitOne(0)) {
    Write-Log 'another starter is running; skip'
    exit 0
}
try {
    # 0) retire the WeCom pipeline (no-op once the cutover is complete)
    Stop-LegacyWeCom

    # 1) DingTalk robot Stream receiver -> events.jsonl
    $receiver = Get-RobotReceiver
    if ($receiver.Count -eq 0) {
        Start-RobotReceiver
        Start-Sleep -Seconds 2
        $receiver = Get-RobotReceiver
    }
    if ($receiver.Count -gt 0) {
        Write-Log "robot receiver running pid=$($receiver[0].ProcessId)"
    } else {
        Write-Log 'ERROR robot receiver did not start'
    }

    # 2) Pulsar serve / console
    $listener = Get-NetTCPConnection -State Listen -LocalPort 8824 -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $listener) {
        if (Test-Path -LiteralPath $pilot) {
            Start-Process -FilePath 'pwsh.exe' `
                -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $pilot, '-ConsolePort', '8824') `
                -WorkingDirectory $root -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $root 'pilot.out.log') `
                -RedirectStandardError (Join-Path $root 'pilot.err.log')
            Write-Log 'pulsar serve started'
            Start-Sleep -Seconds 5
            $listener = Get-NetTCPConnection -State Listen -LocalPort 8824 -ErrorAction SilentlyContinue | Select-Object -First 1
        } else {
            Write-Log "ERROR pilot launcher missing: $pilot"
        }
    }
    if ($listener) {
        Write-Log "pulsar listening pid=$($listener.OwningProcess)"
    } else {
        Write-Log 'ERROR pulsar port 8824 not listening'
    }


    # Keep erp-exec named pipe alive so erp_query avoids cold-start batch fallback
    if (-not (Test-Path '\\.\pipe\erp-exec')) {
        try {
            $erpTask = Get-ScheduledTask -TaskName 'erp-exec' -ErrorAction SilentlyContinue
            if ($erpTask) {
                Write-Log 'erp-exec pipe missing -> Start-ScheduledTask erp-exec'
                Start-ScheduledTask -TaskName 'erp-exec'
                for ($i = 0; $i -lt 16; $i++) {
                    Start-Sleep -Milliseconds 500
                    if (Test-Path '\\.\pipe\erp-exec') { Write-Log 'erp-exec pipe ready'; break }
                }
            }
        } catch {
            Write-Log "WARNING: erp-exec check failed: $($_.Exception.Message)"
        }
    }

    # 3) Engram shared memory core (127.0.0.1:8700)
    $engramExe = 'D:\work\engram\.venv\Scripts\engram-core.exe'
    $engramDir = 'D:\work\engram'
    $engramListener = Get-NetTCPConnection -State Listen -LocalPort 8700 -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $engramListener) {
        if (Test-Path -LiteralPath $engramExe) {
            Start-Process -FilePath $engramExe `
                -ArgumentList @('serve') `
                -WorkingDirectory $engramDir -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $root 'logs\engram.out.log') `
                -RedirectStandardError (Join-Path $root 'logs\engram.err.log')
            Write-Log 'engram-core serve started'
            Start-Sleep -Seconds 2
            $engramListener = Get-NetTCPConnection -State Listen -LocalPort 8700 -ErrorAction SilentlyContinue | Select-Object -First 1
        } else {
            Write-Log "ERROR engram-core missing: $engramExe"
        }
    }
    if ($engramListener) {
        Write-Log "engram listening pid=$($engramListener.OwningProcess)"
    } else {
        Write-Log 'ERROR engram port 8700 not listening'
    }

    # 4) Nuvo Tool Gateway (127.0.0.1:8891, Interactive Session 1 for ERP pipes / SMB / COM)
    $gwLauncher = Join-Path $root 'scripts\start_tool_gateway.py'
    $gwListener = Get-NetTCPConnection -State Listen -LocalPort 8891 -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $gwListener) {
        if ((Test-Path -LiteralPath $py) -and (Test-Path -LiteralPath $gwLauncher)) {
            Start-Process -FilePath $py `
                -ArgumentList @('-X', 'utf8', $gwLauncher) `
                -WorkingDirectory 'D:\work\pulsar' `
                -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $root 'tool-gateway.out.log') `
                -RedirectStandardError (Join-Path $root 'tool-gateway.err.log')
            Write-Log 'tool-gateway started'
            Start-Sleep -Seconds 3
            $gwListener = Get-NetTCPConnection -State Listen -LocalPort 8891 -ErrorAction SilentlyContinue | Select-Object -First 1
        } else {
            Write-Log "ERROR tool-gateway launcher missing: $py / $gwLauncher"
        }
    }
    if ($gwListener) {
        Write-Log "tool-gateway listening pid=$($gwListener.OwningProcess)"
    } else {
        Write-Log 'ERROR tool-gateway port 8891 not listening'
    }

    function Test-MeetingFunnel {
        try {
            $out = (& tailscale funnel status 2>&1 | Out-String)
            return ($out -match 'Funnel on' -and $out -match '127\.0\.0\.1:8826')
        } catch {
            return $false
        }
    }

    # 5) Meeting Assistant web_ingest (127.0.0.1:8826) + Tailscale Funnel
    $meetingLauncher = Join-Path $root 'scripts\start-meeting-tunnel.ps1'
    $meetingListener = Get-NetTCPConnection -State Listen -LocalPort 8826 -ErrorAction SilentlyContinue | Select-Object -First 1
    $meetingFunnelOk = Test-MeetingFunnel
    if ((-not $meetingListener) -or (-not $meetingFunnelOk)) {
        if (Test-Path -LiteralPath $meetingLauncher) {
            try {
                $mtOut = Join-Path $root 'logs\meeting-launcher.out.log'
                $mtErr = Join-Path $root 'logs\meeting-launcher.err.log'
                $mtProc = Start-Process -FilePath 'powershell.exe' `
                    -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $meetingLauncher) `
                    -WindowStyle Hidden -PassThru `
                    -RedirectStandardOutput $mtOut -RedirectStandardError $mtErr
                if (-not $mtProc.WaitForExit(90000)) {
                    Write-Log 'WARN meeting-tunnel launcher timed out after 90s'
                    try { $mtProc.Kill() } catch {}
                }
                Write-Log 'meeting-tunnel launcher invoked'
            } catch {
                Write-Log "WARN meeting-tunnel launcher failed: $($_.Exception.Message)"
            }
            $meetingListener = Get-NetTCPConnection -State Listen -LocalPort 8826 -ErrorAction SilentlyContinue | Select-Object -First 1
            $meetingFunnelOk = Test-MeetingFunnel
        } else {
            Write-Log "ERROR meeting launcher missing: $meetingLauncher"
        }
    }
    if ($meetingListener -and $meetingFunnelOk) {
        Write-Log "meeting-assistant listening pid=$($meetingListener.OwningProcess) tunnel=tailscale-funnel"
    } else {
        Write-Log ("WARN meeting-assistant incomplete: web8826={0} tunnel={1}" -f [bool]$meetingListener, $meetingFunnelOk)
    }

    $receiver = Get-RobotReceiver
    $listener = Get-NetTCPConnection -State Listen -LocalPort 8824 -ErrorAction SilentlyContinue | Select-Object -First 1
    $engramListener = Get-NetTCPConnection -State Listen -LocalPort 8700 -ErrorAction SilentlyContinue | Select-Object -First 1
    $gwListener = Get-NetTCPConnection -State Listen -LocalPort 8891 -ErrorAction SilentlyContinue | Select-Object -First 1
    $meetingListener = Get-NetTCPConnection -State Listen -LocalPort 8826 -ErrorAction SilentlyContinue | Select-Object -First 1
    $meetingFunnelOk = Test-MeetingFunnel
    Write-Log ("status robot-receiver={0} pulsar={1} engram={2} tool-gateway={3} meeting-web={4} meeting-tunnel={5}" -f ($receiver.Count -gt 0), [bool]$listener, [bool]$engramListener, [bool]$gwListener, [bool]$meetingListener, $meetingFunnelOk)
} finally {
    try { $mutex.ReleaseMutex() } catch { }
    $mutex.Dispose()
}
