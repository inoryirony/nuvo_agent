# Idempotent cutover stack starter: DingTalk robot Stream receiver -> Pulsar serve -> erp-exec -> Engram -> Tool Gateway -> Meeting Assistant -> Track A Browser -> SMT-PDA.
# Run at logon and every 5 minutes by the Pulsar-Cutover-Stack scheduled task.
# Pass -CheckTasksOnly to run only watched scheduled-task inspection & DingTalk alerting without touching services.
# WeCom (aibot-recv.mjs + wecom_pulsar_bridge.py) was retired on 2026-12-05; any leftover
# WeCom processes are stopped so they cannot keep consuming the old channel.
param(
    [switch]$CheckTasksOnly
)
$ErrorActionPreference = 'Stop'
$root = if ($env:NUVO_ERP_PILOT_ROOT) { $env:NUVO_ERP_PILOT_ROOT } else { 'D:\work\erp-pilot' }
$pulsarRoot = if ($env:PULSAR_ROOT) { $env:PULSAR_ROOT } else { 'D:\work\pulsar' }
$engramDir = if ($env:NUVO_ENGRAM_DIR) { $env:NUVO_ENGRAM_DIR } else { 'D:\work\engram' }
$log = Join-Path $root 'stack-autostart.log'
$py = Join-Path $pulsarRoot '.venv\Scripts\python.exe'
$robotLauncher = Join-Path $root 'scripts\start_dws_robot_receiver.py'
$pilot = Join-Path $root 'start-pilot.ps1'
$robotMaxAgeSec = 1800
if ($env:NUVO_ROBOT_HEARTBEAT_MAX_AGE_SEC) {
    $parsedAge = 0
    if ([int]::TryParse($env:NUVO_ROBOT_HEARTBEAT_MAX_AGE_SEC, [ref]$parsedAge) -and $parsedAge -gt 0) {
        $robotMaxAgeSec = $parsedAge
    }
}
$robotFailOnStale = ($env:NUVO_ROBOT_FAIL_ON_STALE -eq '1')
$failures = New-Object System.Collections.Generic.List[string]

function Write-Log([string]$message) {
    $line = '[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message
    try {
        if (-not (Test-Path -LiteralPath $root)) {
            New-Item -ItemType Directory -Path $root -Force | Out-Null
        }
        Add-Content -LiteralPath $log -Value $line -Encoding UTF8
    } catch { }
}

function Write-Alert([string]$component, [string]$level, [string]$detail) {
    $evt = [ordered]@{
        ts = (Get-Date).ToString('o')
        level = $level
        component = $component
        detail = $detail
    }
    $json = ConvertTo-Json -InputObject $evt -Compress
    Write-Log ("ALERT " + $json)
    if ($level -eq 'error') {
        [Console]::Error.WriteLine($json)
    } else {
        Write-Host $json
    }
}

function Add-Failure([string]$component, [string]$detail) {
    $failures.Add($component + ': ' + $detail)
    Write-Alert -component $component -level 'error' -detail $detail
}

function Get-RobotReceiver {
    @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -like 'python*' -and $_.CommandLine -like '*robot_receiver*'
    })
}

function Get-RobotHeartbeat([string]$stateRoot) {
    $candidates = @(
        (Join-Path $stateRoot 'logs\dws-robot-raw.jsonl'),
        (Join-Path $stateRoot 'dws-robot-recv.err.log'),
        (Join-Path $stateRoot 'dws-robot-recv.out.log')
    )
    $newest = $null
    foreach ($p in $candidates) {
        if (Test-Path -LiteralPath $p) {
            try {
                $item = Get-Item -LiteralPath $p -ErrorAction Stop
                if ($null -eq $newest -or $item.LastWriteTimeUtc -gt $newest.LastWriteTimeUtc) {
                    $newest = $item
                }
            } catch { }
        }
    }
    if ($null -eq $newest) { return $null }
    $ageSec = [int][Math]::Max(0, ([DateTime]::UtcNow - $newest.LastWriteTimeUtc).TotalSeconds)
    return @{ File = $newest.FullName; AgeSec = $ageSec; UpdatedUtc = $newest.LastWriteTimeUtc.ToString('o') }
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
            Write-Alert -component 'legacy-wecom' -level 'warn' -detail ("could not stop pid=$($p.ProcessId): " + $_.Exception.Message)
        }
    }
}

function Start-RobotReceiver {
    if ((Test-Path -LiteralPath $py) -and (Test-Path -LiteralPath $robotLauncher)) {
        Start-Process -FilePath $py `
            -ArgumentList @($robotLauncher) `
            -WorkingDirectory $pulsarRoot `
            -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $root 'dws-robot-recv.out.log') `
            -RedirectStandardError (Join-Path $root 'dws-robot-recv.err.log') | Out-Null
        Write-Log 'robot receiver started'
    } else {
        Add-Failure 'robot-receiver' "launcher missing: $py / $robotLauncher"
    }
}

function Test-HttpHealth([string[]]$Urls, [int]$TimeoutMs = 4000, [switch]$RequireJsonOk) {
    $lastErr = 'no urls supplied'
    foreach ($url in $Urls) {
        $resp = $null
        $sr = $null
        try {
            $req = [System.Net.HttpWebRequest]::Create($url)
            $req.Method = 'GET'
            $req.Timeout = $TimeoutMs
            $req.ReadWriteTimeout = $TimeoutMs
            $req.AllowAutoRedirect = $false
            $resp = [System.Net.HttpWebResponse]$req.GetResponse()
            $code = [int]$resp.StatusCode
            $body = ''
            if ($RequireJsonOk) {
                $sr = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
                $body = $sr.ReadToEnd()
                $parsed = $body | ConvertFrom-Json
                if ($parsed.ok -ne $true) {
                    $lastErr = "$url returned ok!=true ($body)"
                    continue
                }
            }
            if ($code -ge 200 -and $code -lt 300) {
                return @{ Ok = $true; Url = $url; StatusCode = $code; Error = ''; Body = $body }
            }
            $lastErr = "$url returned HTTP $code"
        } catch [System.Net.WebException] {
            if ($_.Exception.Response) {
                $errResp = [System.Net.HttpWebResponse]$_.Exception.Response
                $code = [int]$errResp.StatusCode
                $errResp.Close()
                $lastErr = "$url returned HTTP $code"
            } else {
                $parts = @("status=$($_.Exception.Status)", $_.Exception.Message)
                if ($_.Exception.InnerException) {
                    $inner = $_.Exception.InnerException
                    if ($inner -is [System.Net.Sockets.SocketException]) {
                        $parts += "sock=$($inner.SocketErrorCode)"
                    }
                    $parts += $inner.Message
                }
                $lastErr = "$url error: " + ($parts -join ' | ')
            }
        } catch {
            $lastErr = "$url error: " + $_.Exception.Message
        } finally {
            if ($sr) { try { $sr.Dispose() } catch { } }
            if ($resp) { try { $resp.Close() } catch { } }
        }
    }
    return @{ Ok = $false; Url = ($Urls -join ','); StatusCode = 0; Error = $lastErr }
}

function Test-ErpExecPipe([int]$TimeoutMs = 3000) {
    if (-not (Test-Path '\\.\pipe\erp-exec')) {
        return @{ Ok = $false; Detail = 'pipe \\.\pipe\erp-exec missing' }
    }
    $client = $null
    try {
        $client = New-Object System.IO.Pipes.NamedPipeClientStream('.', 'erp-exec', [System.IO.Pipes.PipeDirection]::InOut, [System.IO.Pipes.PipeOptions]::Asynchronous)
        $client.Connect($TimeoutMs)
        $utf8 = New-Object System.Text.UTF8Encoding($false)
        $payload = $utf8.GetBytes(('{"ping":1}' + "`n"))
        $wTask = $client.WriteAsync($payload, 0, $payload.Length)
        if (-not $wTask.Wait($TimeoutMs)) {
            return @{ Ok = $false; Detail = 'erp-exec ping write timeout' }
        }
        $buf = New-Object byte[] 1024
        $rTask = $client.ReadAsync($buf, 0, $buf.Length)
        if (-not $rTask.Wait($TimeoutMs)) {
            return @{ Ok = $false; Detail = 'erp-exec ping read timeout' }
        }
        $n = [int]$rTask.Result
        if ($n -le 0) {
            return @{ Ok = $false; Detail = 'erp-exec ping returned empty response' }
        }
        $resp = $utf8.GetString($buf, 0, $n).Trim()
        if ($resp -match '"id"\s*:\s*"pong"') {
            return @{ Ok = $true; Detail = $resp }
        }
        return @{ Ok = $false; Detail = ('unexpected ping reply: ' + $resp) }
    } catch {
        return @{ Ok = $false; Detail = ('erp-exec ping error: ' + $_.Exception.Message) }
    } finally {
        if ($client) { try { $client.Dispose() } catch { } }
    }
}

function Test-MeetingFunnel {
    try {
        $out = (& tailscale funnel status 2>&1 | Out-String)
        return ($out -match 'Funnel on' -and $out -match '127\.0\.0\.1:8826')
    } catch {
        return $false
    }
}

function Test-WatchedScheduledTasks {
    $cfgPath = if (-not [string]::IsNullOrWhiteSpace($env:NUVO_WATCHED_TASKS_FILE)) {
        $env:NUVO_WATCHED_TASKS_FILE.Trim()
    } else {
        Join-Path $root 'watched-tasks.json'
    }
    if (-not (Test-Path -LiteralPath $cfgPath -PathType Leaf)) {
        Write-Alert -component 'watched-tasks' -level 'warn' -detail ("config_missing: {0} (not silently skipped; copy config/watched-tasks.example.json or set NUVO_WATCHED_TASKS_FILE)" -f $cfgPath)
        Write-Log ("watched-tasks status=config_missing file={0}" -f $cfgPath)
        return 'config_missing'
    }
    $cfg = $null
    try {
        $raw = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 -ErrorAction Stop
        $cfg = $raw | ConvertFrom-Json -ErrorAction Stop
    } catch {
        Write-Alert -component 'watched-tasks' -level 'warn' -detail ("failed to parse ${cfgPath}: " + $_.Exception.Message)
        return 'warn'
    }
    if ($null -eq $cfg -or $null -eq $cfg.tasks) {
        Write-Alert -component 'watched-tasks' -level 'warn' -detail "invalid schema in ${cfgPath}: missing tasks array"
        return 'warn'
    }
    $warnCount = 0
    $checkedCount = 0
    $snapshots = New-Object System.Collections.Generic.List[object]
    foreach ($t in @($cfg.tasks)) {
        $taskName = if ($null -ne $t.name) { ([string]$t.name).Trim() } else { '' }
        if ([string]::IsNullOrWhiteSpace($taskName)) {
            $warnCount++
            Write-Alert -component 'watched-tasks' -level 'warn' -detail "watched task entry in $cfgPath missing name"
            continue
        }
        $checkedCount++
        $isOptional = [bool]$t.optional
        $maxStaleHours = 0.0
        $rawMaxHours = if ($null -ne $t.max_age_hours) { $t.max_age_hours } else { $t.max_stale_hours }
        if ($null -ne $rawMaxHours) {
            $parsedHours = 0.0
            if ([double]::TryParse([string]$rawMaxHours, [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$parsedHours) -and $parsedHours -gt 0) {
                $maxStaleHours = $parsedHours
            }
        }
        $allowedResults = @(0, 267009)
        if ($null -ne $t.allowed_results -and @($t.allowed_results).Count -gt 0) {
            $parsedAllowed = New-Object System.Collections.Generic.List[int64]
            foreach ($rc in @($t.allowed_results)) {
                $parsedRc = [int64]0
                if ([int64]::TryParse([string]$rc, [ref]$parsedRc)) {
                    $parsedAllowed.Add($parsedRc)
                }
            }
            if ($parsedAllowed.Count -gt 0) {
                $allowedResults = $parsedAllowed.ToArray()
            }
        }
        $snap = [ordered]@{
            name = $taskName
            exists = $false
            enabled = $null
            state = $null
            last_task_result = $null
            last_run_time = $null
            next_run_time = $null
            query_error = $null
        }
        $taskObj = $null
        $info = $null
        try {
            $taskObj = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Select-Object -First 1
            $info = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction SilentlyContinue | Select-Object -First 1
        } catch {
            $snap.query_error = $_.Exception.Message
            $snapshots.Add($snap)
            $warnCount++
            Write-Alert -component 'watched-tasks' -level 'warn' -detail ("task=$taskName query error: " + $_.Exception.Message)
            continue
        }
        if ($null -eq $taskObj -and $null -eq $info) {
            $snapshots.Add($snap)
            if (-not $isOptional) {
                $warnCount++
                Write-Alert -component 'watched-tasks' -level 'warn' -detail "task=$taskName not found"
            }
            continue
        }
        $snap.exists = $true
        if ($null -ne $taskObj) {
            $snap.state = [string]$taskObj.State
            if ($null -ne $taskObj.Settings -and $null -ne $taskObj.Settings.Enabled) {
                $snap.enabled = [bool]$taskObj.Settings.Enabled
            } else {
                $snap.enabled = ([string]$taskObj.State -ne 'Disabled')
            }
            if (($snap.enabled -eq $false) -or ($snap.state -eq 'Disabled')) {
                $warnCount++
                Write-Alert -component 'watched-tasks' -level 'warn' -detail ("task={0} disabled state={1}" -f $taskName, $snap.state)
            }
        }
        if ($null -ne $info) {
            $lastResult = [int64]$info.LastTaskResult
            $snap.last_task_result = $lastResult
            if ($null -ne $info.LastRunTime -and $info.LastRunTime -ne [DateTime]::MinValue -and $info.LastRunTime.Year -ge 2000) {
                $snap.last_run_time = $info.LastRunTime.ToString('o')
            }
            if ($null -ne $info.NextRunTime -and $info.NextRunTime -ne [DateTime]::MinValue -and $info.NextRunTime.Year -ge 2000) {
                $snap.next_run_time = $info.NextRunTime.ToString('o')
            }
            if ($maxStaleHours -gt 0) {
                if ($null -eq $snap.last_run_time) {
                    $warnCount++
                    Write-Alert -component 'watched-tasks' -level 'warn' -detail "task=$taskName has never run (max_stale_hours=$maxStaleHours)"
                } else {
                    $ageHours = [Math]::Max(0.0, ([DateTime]::Now - $info.LastRunTime).TotalHours)
                    if ($ageHours -gt $maxStaleHours) {
                        $warnCount++
                        Write-Alert -component 'watched-tasks' -level 'warn' -detail ("task={0} stale age_hours={1:N1} max_stale_hours={2} last_run={3}" -f $taskName, $ageHours, $maxStaleHours, $info.LastRunTime.ToString('o'))
                    }
                }
            }
            if ($allowedResults -notcontains $lastResult) {
                $warnCount++
                Write-Alert -component 'watched-tasks' -level 'warn' -detail ("task={0} unexpected LastTaskResult={1} allowed={2}" -f $taskName, $lastResult, ($allowedResults -join ','))
            }
        }
        $snapshots.Add($snap)
    }

    $alertStatePath = if (-not [string]::IsNullOrWhiteSpace($env:NUVO_WATCHED_TASKS_STATE_FILE)) {
        $env:NUVO_WATCHED_TASKS_STATE_FILE.Trim()
    } elseif ($null -ne $cfg.state_path -and -not [string]::IsNullOrWhiteSpace([string]$cfg.state_path)) {
        ([string]$cfg.state_path).Trim()
    } else {
        'D:\work\erp-state\watched-tasks-alert-state.json'
    }
    $hasActiveAlerts = $false
    if (($warnCount -eq 0) -and (-not $CheckTasksOnly) -and (Test-Path -LiteralPath $alertStatePath -PathType Leaf)) {
        try {
            $stateRaw = Get-Content -LiteralPath $alertStatePath -Raw -Encoding UTF8 -ErrorAction Stop
            $stateObj = $stateRaw | ConvertFrom-Json -ErrorAction Stop
            if ($null -ne $stateObj -and $null -ne $stateObj.active_alerts) {
                if (@($stateObj.active_alerts.PSObject.Properties).Count -gt 0) {
                    $hasActiveAlerts = $true
                }
            }
        } catch {
            # Unreadable/corrupt state file: let check_watched_tasks.py inspect and report state_warning.
            $hasActiveAlerts = $true
        }
    }
    $shouldInvokeAlerter = ($warnCount -gt 0) -or $CheckTasksOnly -or $hasActiveAlerts
    if ($shouldInvokeAlerter) {
        $checkerCandidates = @()
        if (-not [string]::IsNullOrWhiteSpace($env:NUVO_WATCHED_TASKS_CHECKER)) {
            $checkerCandidates += $env:NUVO_WATCHED_TASKS_CHECKER.Trim()
        }
        if ($PSScriptRoot) {
            $checkerCandidates += (Join-Path $PSScriptRoot 'check_watched_tasks.py')
        }
        $nuvoRootCand = if (-not [string]::IsNullOrWhiteSpace($env:NUVO_AGENT_ROOT)) { $env:NUVO_AGENT_ROOT.Trim() } else { 'D:\work\nuvo_agent' }
        $checkerCandidates += (Join-Path $nuvoRootCand 'scripts\ops\check_watched_tasks.py')
        $checkerScript = $null
        foreach ($cand in $checkerCandidates) {
            if ($cand -and (Test-Path -LiteralPath $cand -PathType Leaf)) {
                $checkerScript = $cand
                break
            }
        }
        $alertPyCandidates = @()
        if (-not [string]::IsNullOrWhiteSpace($env:NUVO_WATCHED_TASKS_PYTHON)) {
            $alertPyCandidates += $env:NUVO_WATCHED_TASKS_PYTHON.Trim()
        }
        $alertPyCandidates += @(
            $py,
            (Join-Path $nuvoRootCand '.venv\Scripts\python.exe'),
            'C:\Users\pc\AppData\Local\Programs\Python\Python312\python.exe'
        )
        $alertPy = $null
        foreach ($pc in $alertPyCandidates) {
            if ($pc -and (Test-Path -LiteralPath $pc -PathType Leaf)) {
                $alertPy = $pc
                break
            }
        }
        if (-not $alertPy) {
            $pyCmd = Get-Command 'python.exe' -ErrorAction SilentlyContinue
            if ($pyCmd) { $alertPy = $pyCmd.Source }
        }
        if (-not $checkerScript -or -not $alertPy) {
            Write-Alert -component 'watched-tasks' -level 'warn' -detail ("dingtalk alerter unavailable: py={0} script={1}" -f ([string]$alertPy), ([string]$checkerScript))
        } else {
            $snapTmp = Join-Path ([System.IO.Path]::GetTempPath()) ("nuvo-watched-tasks-{0}.json" -f ([Guid]::NewGuid().ToString('N')))
            $errTmp = Join-Path ([System.IO.Path]::GetTempPath()) ("nuvo-watched-tasks-{0}.err" -f ([Guid]::NewGuid().ToString('N')))
            $pilotEnvPath = Join-Path $root 'pilot-env.json'
            $prevEap = $ErrorActionPreference
            $prevOutEnc = $null
            $encChanged = $false
            try {
                $snapPayload = [ordered]@{ tasks = @($snapshots) } | ConvertTo-Json -Compress -Depth 5
                $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
                [System.IO.File]::WriteAllText($snapTmp, $snapPayload, $utf8NoBom)
                try {
                    $prevOutEnc = [Console]::OutputEncoding
                    [Console]::OutputEncoding = $utf8NoBom
                    $encChanged = $true
                } catch { }
                $ErrorActionPreference = 'Continue'
                $pyOut = & $alertPy -X utf8 $checkerScript --config $cfgPath --input-json $snapTmp --state-file $alertStatePath --pilot-env $pilotEnvPath --json 2>$errTmp | ForEach-Object { "$_" }
                $pyRc = $LASTEXITCODE
                $ErrorActionPreference = $prevEap
                $pyErrText = ''
                if (Test-Path -LiteralPath $errTmp -PathType Leaf) {
                    try {
                        $rawErr = Get-Content -LiteralPath $errTmp -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
                        if ($null -ne $rawErr) { $pyErrText = ([string]$rawErr).Trim() }
                    } catch { }
                }
                $pyText = (@($pyOut) -join "`n").Trim()
                if ($pyText) {
                    try {
                        $pyJson = $pyText | ConvertFrom-Json -ErrorAction Stop
                        if ($pyJson.send_error) {
                            Write-Alert -component 'watched-tasks' -level 'warn' -detail ("dingtalk alert send_error: " + [string]$pyJson.send_error)
                        } else {
                            Write-Log ("watched-tasks alerter rc={0} status={1} sent={2} alerts={3} suppressed={4} recoveries={5}" -f $pyRc, $pyJson.status, $pyJson.sent, @($pyJson.alerts_to_send).Count, @($pyJson.suppressed).Count, @($pyJson.recoveries).Count)
                        }
                    } catch {
                        $errSuffix = if ($pyErrText) { ' stderr=' + $pyErrText.Substring(0, [Math]::Min(160, $pyErrText.Length)) } else { '' }
                        Write-Alert -component 'watched-tasks' -level 'warn' -detail ("dingtalk alerter rc={0} unparseable output: {1}{2}" -f $pyRc, $pyText.Substring(0, [Math]::Min(240, $pyText.Length)), $errSuffix)
                    }
                } elseif ($pyRc -ne 0) {
                    $errDetail = if ($pyErrText) { $pyErrText.Substring(0, [Math]::Min(240, $pyErrText.Length)) } else { 'empty output' }
                    Write-Alert -component 'watched-tasks' -level 'warn' -detail ("dingtalk alerter returned rc={0}: {1}" -f $pyRc, $errDetail)
                }
            } catch {
                Write-Alert -component 'watched-tasks' -level 'warn' -detail ("dingtalk alerter failed: " + $_.Exception.Message)
            } finally {
                if ($encChanged -and $null -ne $prevOutEnc) {
                    try { [Console]::OutputEncoding = $prevOutEnc } catch { }
                }
                $ErrorActionPreference = $prevEap
                if (Test-Path -LiteralPath $snapTmp -PathType Leaf) {
                    Remove-Item -LiteralPath $snapTmp -Force -ErrorAction SilentlyContinue
                }
                if (Test-Path -LiteralPath $errTmp -PathType Leaf) {
                    Remove-Item -LiteralPath $errTmp -Force -ErrorAction SilentlyContinue
                }
            }
        }
    }

    Write-Log ("watched-tasks checked={0} warns={1} file={2}" -f $checkedCount, $warnCount, $cfgPath)
    if ($warnCount -gt 0) { return 'warn' }
    return 'ok'
}

if ($CheckTasksOnly) {
    $wtStatus = Test-WatchedScheduledTasks
    Write-Log ("watched-tasks-only status={0}" -f $wtStatus)
    if ($wtStatus -eq 'ok') { exit 0 }
    exit 1
}

$mutex = New-Object System.Threading.Mutex($false, 'Global\PulsarCutoverStack')
$mutexAcquired = $false
try {
    try {
        $mutexAcquired = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $mutexAcquired = $true
        Write-Alert -component 'stack-mutex' -level 'warn' -detail 'acquired abandoned Global\PulsarCutoverStack mutex'
    }
    if (-not $mutexAcquired) {
        Write-Log 'another starter is running; skip'
        exit 0
    }

    # 0) retire the WeCom pipeline (no-op once the cutover is complete)
    Stop-LegacyWeCom

    # 1) DingTalk robot Stream receiver -> events.jsonl
    $receiver = Get-RobotReceiver
    if ($receiver.Count -eq 0) {
        Start-RobotReceiver
        Start-Sleep -Seconds 2
        $receiver = Get-RobotReceiver
    }
    $robotOk = $false
    if ($receiver.Count -gt 0) {
        $hb = Get-RobotHeartbeat -stateRoot $root
        if ($null -eq $hb) {
            Write-Alert -component 'robot-receiver' -level 'warn' -detail ("pid=$($receiver[0].ProcessId) running but no heartbeat/log files found")
            $robotOk = (-not $robotFailOnStale)
        } elseif ($hb.AgeSec -gt $robotMaxAgeSec) {
            Write-Alert -component 'robot-receiver' -level 'warn' -detail ("pid=$($receiver[0].ProcessId) heartbeat stale age_sec=$($hb.AgeSec) max_age_sec=$robotMaxAgeSec file=$($hb.File)")
            $robotOk = (-not $robotFailOnStale)
        } else {
            Write-Log "robot receiver running pid=$($receiver[0].ProcessId) hb_age_sec=$($hb.AgeSec) file=$($hb.File)"
            $robotOk = $true
        }
        if (-not $robotOk) {
            Add-Failure 'robot-receiver' "heartbeat stale age_sec=$($hb.AgeSec)"
        }
    } else {
        Add-Failure 'robot-receiver' 'process not running after start attempt'
    }

    # 2) Pulsar serve / console (127.0.0.1:8824; /health may return 404, fallback to /)
    $listener = Get-NetTCPConnection -State Listen -LocalPort 8824 -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $listener) {
        if (Test-Path -LiteralPath $pilot) {
            Start-Process -FilePath 'pwsh.exe' `
                -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $pilot, '-ConsolePort', '8824') `
                -WorkingDirectory $root -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $root 'pilot.out.log') `
                -RedirectStandardError (Join-Path $root 'pilot.err.log') | Out-Null
            Write-Log 'pulsar serve started'
            Start-Sleep -Seconds 5
            $listener = Get-NetTCPConnection -State Listen -LocalPort 8824 -ErrorAction SilentlyContinue | Select-Object -First 1
        } else {
            Add-Failure 'pulsar-8824' "pilot launcher missing: $pilot"
        }
    }
    $pulsarHealth = @{ Ok = $false; Error = 'port 8824 not listening' }
    if ($listener) {
        $pulsarHealth = Test-HttpHealth -Urls @('http://127.0.0.1:8824/health', 'http://127.0.0.1:8824/') -TimeoutMs 4000
    }
    if ($pulsarHealth.Ok) {
        Write-Log "pulsar healthy pid=$($listener.OwningProcess) url=$($pulsarHealth.Url) status=$($pulsarHealth.StatusCode)"
    } else {
        Add-Failure 'pulsar-8824' $pulsarHealth.Error
    }

    # 3) erp-exec named pipe alive + lightweight JSON ping
    $erpPipe = Test-ErpExecPipe -TimeoutMs 3000
    if (-not $erpPipe.Ok) {
        try {
            $erpTask = Get-ScheduledTask -TaskName 'erp-exec' -ErrorAction SilentlyContinue
            if ($erpTask) {
                Write-Log ('erp-exec unhealthy (' + $erpPipe.Detail + ') -> Start-ScheduledTask erp-exec')
                Start-ScheduledTask -TaskName 'erp-exec'
                for ($i = 0; $i -lt 16; $i++) {
                    Start-Sleep -Milliseconds 500
                    if (Test-Path '\\.\pipe\erp-exec') {
                        $erpPipe = Test-ErpExecPipe -TimeoutMs 3000
                        if ($erpPipe.Ok) { break }
                    }
                }
            } else {
                Write-Alert -component 'erp-exec' -level 'warn' -detail 'scheduled task erp-exec not found'
            }
        } catch {
            $erpPipe = @{ Ok = $false; Detail = ('erp-exec restart failed: ' + $_.Exception.Message) }
        }
    }
    if ($erpPipe.Ok) {
        Write-Log 'erp-exec pipe ping ok'
    } else {
        Add-Failure 'erp-exec' $erpPipe.Detail
    }

    # 4) Engram shared memory core (127.0.0.1:8700)
    $engramExe = Join-Path $engramDir '.venv\Scripts\engram-core.exe'
    $engramListener = Get-NetTCPConnection -State Listen -LocalPort 8700 -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $engramListener) {
        if (Test-Path -LiteralPath $engramExe) {
            Start-Process -FilePath $engramExe `
                -ArgumentList @('serve') `
                -WorkingDirectory $engramDir -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $root 'logs\engram.out.log') `
                -RedirectStandardError (Join-Path $root 'logs\engram.err.log') | Out-Null
            Write-Log 'engram-core serve started'
            Start-Sleep -Seconds 2
            $engramListener = Get-NetTCPConnection -State Listen -LocalPort 8700 -ErrorAction SilentlyContinue | Select-Object -First 1
        } else {
            Add-Failure 'engram-8700' "engram-core missing: $engramExe"
        }
    }
    $engramHealth = @{ Ok = $false; Error = 'port 8700 not listening' }
    if ($engramListener) {
        $engramHealth = Test-HttpHealth -Urls @('http://127.0.0.1:8700/health') -TimeoutMs 4000 -RequireJsonOk
    }
    if ($engramHealth.Ok) {
        Write-Log "engram healthy pid=$($engramListener.OwningProcess) status=$($engramHealth.StatusCode)"
    } else {
        Add-Failure 'engram-8700' $engramHealth.Error
    }

    # 5) Nuvo Tool Gateway (127.0.0.1:8891, Interactive Session 1 for ERP pipes / SMB / COM)
    $gwLauncher = Join-Path $root 'scripts\start_tool_gateway.py'
    $gwListener = Get-NetTCPConnection -State Listen -LocalPort 8891 -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $gwListener) {
        if ((Test-Path -LiteralPath $py) -and (Test-Path -LiteralPath $gwLauncher)) {
            Start-Process -FilePath $py `
                -ArgumentList @('-X', 'utf8', $gwLauncher) `
                -WorkingDirectory $pulsarRoot `
                -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $root 'tool-gateway.out.log') `
                -RedirectStandardError (Join-Path $root 'tool-gateway.err.log') | Out-Null
            Write-Log 'tool-gateway started'
            for ($i = 0; $i -lt 15; $i++) {
                Start-Sleep -Seconds 1
                $gwListener = Get-NetTCPConnection -State Listen -LocalPort 8891 -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($gwListener) { break }
            }
        } else {
            Add-Failure 'tool-gateway-8891' "launcher missing: $py / $gwLauncher"
        }
    }
    $gwHealth = @{ Ok = $false; Error = 'port 8891 not listening' }
    if ($gwListener) {
        $gwHealth = Test-HttpHealth -Urls @('http://127.0.0.1:8891/health') -TimeoutMs 4000 -RequireJsonOk
    }
    if ($gwHealth.Ok) {
        Write-Log "tool-gateway healthy pid=$($gwListener.OwningProcess) status=$($gwHealth.StatusCode)"
    } else {
        Add-Failure 'tool-gateway-8891' $gwHealth.Error
    }

    # 6) Meeting Assistant web_ingest (127.0.0.1:8826) + Tailscale Funnel
    $meetingLauncher = Join-Path $root 'scripts\start-meeting-tunnel.ps1'
    $meetingListener = Get-NetTCPConnection -State Listen -LocalPort 8826 -ErrorAction SilentlyContinue | Select-Object -First 1
    $meetingFunnelOk = Test-MeetingFunnel
    $meetingHealth = @{ Ok = $false; Error = 'port 8826 not listening' }
    if ($meetingListener) {
        $meetingHealth = Test-HttpHealth -Urls @('http://127.0.0.1:8826/') -TimeoutMs 4000
    }
    if ((-not $meetingHealth.Ok) -or (-not $meetingFunnelOk)) {
        if (Test-Path -LiteralPath $meetingLauncher) {
            try {
                $mtOut = Join-Path $root 'logs\meeting-launcher.out.log'
                $mtErr = Join-Path $root 'logs\meeting-launcher.err.log'
                $mtProc = Start-Process -FilePath 'powershell.exe' `
                    -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $meetingLauncher) `
                    -WindowStyle Hidden -PassThru `
                    -RedirectStandardOutput $mtOut -RedirectStandardError $mtErr
                if (-not $mtProc.WaitForExit(90000)) {
                    Write-Alert -component 'meeting-assistant-8826' -level 'warn' -detail 'meeting-tunnel launcher timed out after 90s'
                    try { $mtProc.Kill() } catch { }
                } elseif ($mtProc.ExitCode -ne 0) {
                    Write-Alert -component 'meeting-assistant-8826' -level 'warn' -detail "meeting-tunnel launcher exited with code $($mtProc.ExitCode)"
                } else {
                    Write-Log 'meeting-tunnel launcher completed ok'
                }
            } catch {
                Write-Alert -component 'meeting-assistant-8826' -level 'warn' -detail ('meeting-tunnel launcher failed: ' + $_.Exception.Message)
            }
            $meetingListener = Get-NetTCPConnection -State Listen -LocalPort 8826 -ErrorAction SilentlyContinue | Select-Object -First 1
            $meetingHealth = if ($meetingListener) { Test-HttpHealth -Urls @('http://127.0.0.1:8826/') -TimeoutMs 4000 } else { @{ Ok = $false; Error = 'port 8826 not listening after launch' } }
            $meetingFunnelOk = Test-MeetingFunnel
        } else {
            Add-Failure 'meeting-assistant-8826' "meeting launcher missing: $meetingLauncher"
        }
    }
    if ($meetingHealth.Ok -and $meetingFunnelOk) {
        Write-Log "meeting-assistant healthy pid=$($meetingListener.OwningProcess) status=$($meetingHealth.StatusCode) tunnel=tailscale-funnel"
    } else {
        $mDetail = "web8826=$($meetingHealth.Ok) ($($meetingHealth.Error)) tunnel=$meetingFunnelOk"
        Add-Failure 'meeting-assistant-8826' $mDetail
    }

    # 7) Track A persistent browser daemon (127.0.0.1:18924, Interactive Session 1 outside worker Job Objects)
    $browserDir = Join-Path $root 'browser'
    $browserPy = Join-Path $browserDir '.venv\Scripts\python.exe'
    $browserDaemon = Join-Path $browserDir 'track_a_daemon.py'
    $browserProfilesDir = Join-Path $browserDir 'profiles'
    $browserOutLog = Join-Path $browserDir 'track_a_daemon.out.log'
    $browserErrLog = Join-Path $browserDir 'track_a_daemon.err.log'
    $browserUnhealthyFile = Join-Path $browserDir 'track-a-unhealthy.json'
    $browserStatus = 'skipped'
    function Clear-OrphanTrackABrowsers {
        param([string]$ProfilesPrefix)
        if ([string]::IsNullOrWhiteSpace($ProfilesPrefix)) { return }
        $normPrefix = $ProfilesPrefix.TrimEnd('\')
        $allProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Select-Object ProcessId, ParentProcessId, Name, CommandLine
        if (-not $allProcs) { return }
        $liveDaemons = @{}
        foreach ($pr in $allProcs) {
            if (([string]$pr.Name -like 'python*') -and ([string]$pr.CommandLine -like '*track_a_daemon.py*')) {
                $liveDaemons[[int]$pr.ProcessId] = $true
            }
        }
        if ($liveDaemons.Count -gt 0) { return }
        $orphans = $allProcs | Where-Object { ([string]$_.Name -match '^(msedge|chrome|chromium)\.exe$') -and ([string]$_.CommandLine -like ('*' + $normPrefix + '*')) }
        foreach ($op in $orphans) {
            Stop-Process -Id ([int]$op.ProcessId) -Force -ErrorAction SilentlyContinue
            Write-Log "track-a-browser cleaned orphan browser pid=$($op.ProcessId) name=$($op.Name)"
        }
    }
    function Read-TrackAUnhealthyState {
        param([string]$StatePath)
        if (-not (Test-Path -LiteralPath $StatePath -PathType Leaf)) { return $null }
        try {
            $raw = Get-Content -LiteralPath $StatePath -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
            if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
            return ($raw | ConvertFrom-Json)
        } catch { return $null }
    }
    function Write-TrackAUnhealthyState {
        param([string]$StatePath, [int]$TargetPid, [int]$Count, [string]$ErrText)
        try {
            $obj = [ordered]@{ pid = $TargetPid; count = [Math]::Max(0, $Count); ts = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); last_error = $ErrText }
            Set-Content -LiteralPath $StatePath -Value ($obj | ConvertTo-Json -Compress) -Encoding UTF8 -NoNewline
        } catch { }
    }
    function Start-TrackABrowser {
        param([string]$PyExe, [string]$DaemonPath, [string]$WorkDir, [string]$SecretsPath, [string]$OutLog, [string]$ErrLog)
        $errItem = Get-Item -LiteralPath $ErrLog -ErrorAction SilentlyContinue
        if ($errItem -and (-not $errItem.PSIsContainer) -and ($errItem.Length -gt 0)) {
            try {
                Move-Item -LiteralPath $ErrLog -Destination ($ErrLog + '.prev') -Force -ErrorAction Stop
            } catch {
                Write-Log ('track-a-browser warn rotate err log failed: ' + $_.Exception.Message)
            }
        }
        $prevBrowserDir = $env:NUVO_BROWSER_DIR
        $prevSecretsDir = $env:NUVO_SECRETS_DIR
        $prevPyUtf8 = $env:PYTHONUTF8
        try {
            $env:NUVO_BROWSER_DIR = $WorkDir
            $env:NUVO_SECRETS_DIR = $SecretsPath
            $env:PYTHONUTF8 = '1'
            $daemonArg = if ($DaemonPath -match '\s') { '"{0}"' -f $DaemonPath } else { $DaemonPath }
            $proc = Start-Process -FilePath $PyExe `
                -ArgumentList @('-u', '-X', 'utf8', $daemonArg) `
                -WorkingDirectory $WorkDir `
                -WindowStyle Hidden -PassThru `
                -RedirectStandardOutput $OutLog `
                -RedirectStandardError $ErrLog
            Write-Log "track-a-browser started pid=$($proc.Id)"
            for ($i = 0; $i -lt 10; $i++) {
                Start-Sleep -Seconds 1
                $l = Get-NetTCPConnection -State Listen -LocalPort 18924 -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($l) { return $l }
                if ($proc.HasExited) {
                    Write-Log "track-a-browser exited early pid=$($proc.Id) code=$($proc.ExitCode)"
                    return $null
                }
            }
            return $null
        } finally {
            $env:NUVO_BROWSER_DIR = $prevBrowserDir
            $env:NUVO_SECRETS_DIR = $prevSecretsDir
            $env:PYTHONUTF8 = $prevPyUtf8
        }
    }
    function Stop-TrackABrowserTree {
        param([int]$OwnerPid)
        $allProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Select-Object ProcessId, ParentProcessId, Name, CreationDate, CommandLine
        if (-not $allProcs) { return $false }
        $byPid = @{}
        foreach ($p in $allProcs) { $byPid[[int]$p.ProcessId] = $p }
        $owner = $byPid[$OwnerPid]
        if (-not $owner -or ([string]$owner.Name -notlike 'python*') -or ([string]$owner.CommandLine -notlike '*track_a_daemon.py*')) {
            Write-Log "track-a-browser refuse kill unexpected owner pid=$OwnerPid"
            return $false
        }
        $seedPid = $OwnerPid
        $parentProc = $byPid[[int]$owner.ParentProcessId]
        if ($parentProc -and ([string]$parentProc.Name -like 'python*') -and ([string]$parentProc.CommandLine -like '*track_a_daemon.py*') -and ($parentProc.CreationDate -le $owner.CreationDate)) {
            $seedPid = [int]$parentProc.ProcessId
        }
        $toKill = New-Object System.Collections.Generic.List[int]
        $queue = New-Object System.Collections.Generic.Queue[int]
        $queue.Enqueue($seedPid)
        $seen = @{}
        while ($queue.Count -gt 0) {
            $cur = $queue.Dequeue()
            if ($seen.ContainsKey($cur)) { continue }
            $seen[$cur] = $true
            $curProc = $byPid[$cur]
            $toKill.Add($cur)
            foreach ($ch in ($allProcs | Where-Object { [int]$_.ParentProcessId -eq $cur })) {
                $cpid = [int]$ch.ProcessId
                if ($seen.ContainsKey($cpid)) { continue }
                if ($curProc -and $ch.CreationDate -and $curProc.CreationDate -and ($ch.CreationDate -lt $curProc.CreationDate)) { continue }
                $queue.Enqueue($cpid)
            }
        }
        for ($i = $toKill.Count - 1; $i -ge 0; $i--) {
            Stop-Process -Id $toKill[$i] -Force -ErrorAction SilentlyContinue
        }
        for ($w = 0; $w -lt 6; $w++) {
            Start-Sleep -Milliseconds 500
            $still = Get-NetTCPConnection -State Listen -LocalPort 18924 -ErrorAction SilentlyContinue | Select-Object -First 1
            if (-not $still) { break }
        }
        Write-Log "track-a-browser killed hung tree seed=$seedPid count=$($toKill.Count)"
        return $true
    }
    if ((Test-Path -LiteralPath $browserPy) -and (Test-Path -LiteralPath $browserDaemon)) {
        $browserListener = Get-NetTCPConnection -State Listen -LocalPort 18924 -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $browserListener) {
            try {
                Clear-OrphanTrackABrowsers -ProfilesPrefix $browserProfilesDir
                $browserListener = Start-TrackABrowser -PyExe $browserPy -DaemonPath $browserDaemon -WorkDir $browserDir -SecretsPath (Join-Path $root 'secrets') -OutLog $browserOutLog -ErrLog $browserErrLog
                if ($browserListener) {
                    Write-TrackAUnhealthyState -StatePath $browserUnhealthyFile -TargetPid ([int]$browserListener.OwningProcess) -Count 0 -ErrText ''
                }
            } catch {
                Add-Failure 'track-a-browser-18924' ('start failed: ' + $_.Exception.Message)
            }
        }
        $browserHealth = @{ Ok = $false; Error = 'port 18924 not listening' }
        if ($browserListener) {
            $browserHealth = Test-HttpHealth -Urls @('http://127.0.0.1:18924/health') -TimeoutMs 6000 -RequireJsonOk
        }
        if ($browserHealth.Ok) {
            Remove-Item -LiteralPath $browserUnhealthyFile -Force -ErrorAction SilentlyContinue
            $browserStatus = 'True'
            Write-Log "track-a-browser healthy pid=$($browserListener.OwningProcess) status=$($browserHealth.StatusCode)"
        } elseif ($browserListener) {
            $curPid = [int]$browserListener.OwningProcess
            $nowUnix = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
            $prevState = Read-TrackAUnhealthyState -StatePath $browserUnhealthyFile
            $unhealthyCount = 0
            if ($prevState -and ([int]$prevState.pid -eq $curPid)) {
                $ageSec = $nowUnix - [long]$prevState.ts
                if ($ageSec -ge 10 -and $ageSec -le 900) {
                    $unhealthyCount = [Math]::Max(0, [int]$prevState.count)
                } elseif ($ageSec -lt 10) {
                    # Back-to-back manual run: don't double-count the same busy request
                    $unhealthyCount = [Math]::Max(0, [int]$prevState.count) - 1
                }
            }
            $unhealthyCount = [Math]::Max(1, $unhealthyCount + 1)
            $errText = [string]$browserHealth.Error
            Write-TrackAUnhealthyState -StatePath $browserUnhealthyFile -TargetPid $curPid -Count $unhealthyCount -ErrText $errText
            $isRefused = ($errText -match '积极拒绝|refused|reset|actively refused|10061|10054|forcibly closed|强迫关闭|ConnectFailure|ConnectionClosed|ReceiveFailure')
            if ($isRefused -or $unhealthyCount -ge 2) {
                Write-Log "track-a-browser self-heal triggered pid=$curPid count=$unhealthyCount refused=$isRefused detail=$errText"
                try {
                    $killed = Stop-TrackABrowserTree -OwnerPid $curPid
                    if ($killed) {
                        $browserListener = Start-TrackABrowser -PyExe $browserPy -DaemonPath $browserDaemon -WorkDir $browserDir -SecretsPath (Join-Path $root 'secrets') -OutLog $browserOutLog -ErrLog $browserErrLog
                        if ($browserListener) {
                            Write-TrackAUnhealthyState -StatePath $browserUnhealthyFile -TargetPid ([int]$browserListener.OwningProcess) -Count 0 -ErrText ''
                            $browserHealth = Test-HttpHealth -Urls @('http://127.0.0.1:18924/health') -TimeoutMs 6000 -RequireJsonOk
                        }
                    } else {
                        # Listener may have been replaced by watchdog during probe; re-check before reporting failure
                        $browserListener = Get-NetTCPConnection -State Listen -LocalPort 18924 -ErrorAction SilentlyContinue | Select-Object -First 1
                        if ($browserListener) {
                            $browserHealth = Test-HttpHealth -Urls @('http://127.0.0.1:18924/health') -TimeoutMs 6000 -RequireJsonOk
                        }
                    }
                } catch {
                    $browserHealth = @{ Ok = $false; Error = ('self-heal failed: ' + $_.Exception.Message) }
                }
                if ($browserHealth.Ok) {
                    Remove-Item -LiteralPath $browserUnhealthyFile -Force -ErrorAction SilentlyContinue
                    $browserStatus = 'True'
                    Write-Log "track-a-browser self-heal recovered pid=$($browserListener.OwningProcess) status=$($browserHealth.StatusCode)"
                } else {
                    $errTail = ''
                    if (Test-Path -LiteralPath $browserErrLog -PathType Leaf) {
                        try { $errTail = ' errTail=' + ((Get-Content -LiteralPath $browserErrLog -Tail 5 -Encoding UTF8 -ErrorAction SilentlyContinue) -join ' | ') } catch { }
                    }
                    $browserStatus = 'False'
                    Add-Failure 'track-a-browser-18924' ($browserHealth.Error + $errTail)
                }
            } elseif ($errText -match 'timed out|timeout|超时') {
                # Single transient timeout: single-threaded Playwright daemon may be busy on a long /open or SMS wait
                $browserStatus = 'Busy'
                Write-Log "track-a-browser busy pid=$curPid count=$unhealthyCount detail=$errText"
            } else {
                # First non-refused non-timeout error (e.g. HTTP 500): alert now; self-heal on next consecutive failure
                $errTail = ''
                if (Test-Path -LiteralPath $browserErrLog -PathType Leaf) {
                    try { $errTail = ' errTail=' + ((Get-Content -LiteralPath $browserErrLog -Tail 5 -Encoding UTF8 -ErrorAction SilentlyContinue) -join ' | ') } catch { }
                }
                $browserStatus = 'False'
                Add-Failure 'track-a-browser-18924' ($browserHealth.Error + $errTail)
            }
        } else {
            $errTail = ''
            if (Test-Path -LiteralPath $browserErrLog -PathType Leaf) {
                try { $errTail = ' errTail=' + ((Get-Content -LiteralPath $browserErrLog -Tail 5 -Encoding UTF8 -ErrorAction SilentlyContinue) -join ' | ') } catch { }
            }
            $browserStatus = 'False'
            Add-Failure 'track-a-browser-18924' ($browserHealth.Error + $errTail)
        }
    } else {
        Write-Log "track-a-browser skipped (missing $browserPy or $browserDaemon)"
    }

    # 8) SMT-PDA HTTP server (0.0.0.0:8860, Interactive Session 1 for ERP pipe & QMS SMB shares)
    $smtPy = if (-not [string]::IsNullOrWhiteSpace($env:NUVO_SMT_PDA_PYTHON)) { $env:NUVO_SMT_PDA_PYTHON.Trim() } else { 'C:\Users\pc\AppData\Local\Programs\Python\Python312\python.exe' }
    $smtSrvRaw = if (-not [string]::IsNullOrWhiteSpace($env:NUVO_SMT_PDA_SERVER)) { $env:NUVO_SMT_PDA_SERVER.Trim() } else { 'D:\work\nuvo_agent\services\erp_platform\tools\smt-pda\server.py' }
    $smtSessRaw = if (-not [string]::IsNullOrWhiteSpace($env:NUVO_SMT_PDA_SESSION_FILE)) { $env:NUVO_SMT_PDA_SESSION_FILE.Trim() } else { 'D:\work\sksoft-erp\sessions\erp-wly-newnuvo.json' }
    $smtStateDirOverride = (-not [string]::IsNullOrWhiteSpace($env:NUVO_ERP_STATE_DIR))
    $smtStateDirRaw = if ($smtStateDirOverride) { $env:NUVO_ERP_STATE_DIR.Trim() } else { 'D:\work\erp-state' }
    $smtSrv = [System.IO.Path]::GetFullPath($smtSrvRaw)
    $smtSess = [System.IO.Path]::GetFullPath($smtSessRaw)
    $smtStateDir = [System.IO.Path]::GetFullPath($smtStateDirRaw)
    $smtOutLog = Join-Path $smtStateDir 'smt-pda.out.log'
    $smtErrLog = Join-Path $smtStateDir 'smt-pda.err.log'
    $smtStatus = 'skipped'
    if (Test-Path -LiteralPath $smtSrv -PathType Leaf) {
        $smtListeners = @(Get-NetTCPConnection -State Listen -LocalPort 8860 -ErrorAction SilentlyContinue)
        $smtListener = $smtListeners | Select-Object -First 1
        $smtDepError = $null
        if (-not $smtListener) {
            if (-not (Test-Path -LiteralPath $smtPy -PathType Leaf)) {
                $smtDepError = "python missing: $smtPy"
            } elseif (-not (Test-Path -LiteralPath $smtSess -PathType Leaf)) {
                $smtDepError = "session file missing: $smtSess"
            } else {
                $prevSmtPyUtf8 = $env:PYTHONUTF8
                $prevSmtPyEnc = $env:PYTHONIOENCODING
                $prevSmtStateDir = $env:ERP_STATE_DIR
                $prevSmtStateDb = $env:SMT_STATE_DB
                try {
                    if (-not (Test-Path -LiteralPath $smtStateDir)) {
                        New-Item -ItemType Directory -Path $smtStateDir -Force | Out-Null
                    }
                    # Preserve last stderr crash trace before Start-Process truncates redirected log; rotate oversized stdout.
                    if (Test-Path -LiteralPath $smtErrLog -PathType Leaf) {
                        $errItem = Get-Item -LiteralPath $smtErrLog -ErrorAction SilentlyContinue
                        if ($errItem -and $errItem.Length -gt 0) {
                            try {
                                Move-Item -LiteralPath $smtErrLog -Destination ($smtErrLog + '.prev') -Force -ErrorAction Stop
                            } catch {
                                Write-Alert -component 'smt-pda-8860' -level 'warn' -detail ('could not rotate smt-pda.err.log: ' + $_.Exception.Message)
                            }
                        }
                    }
                    if (Test-Path -LiteralPath $smtOutLog -PathType Leaf) {
                        $outItem = Get-Item -LiteralPath $smtOutLog -ErrorAction SilentlyContinue
                        if ($outItem -and $outItem.Length -gt 10485760) {
                            try {
                                Move-Item -LiteralPath $smtOutLog -Destination ($smtOutLog + '.prev') -Force -ErrorAction Stop
                            } catch {
                                Write-Alert -component 'smt-pda-8860' -level 'warn' -detail ('could not rotate smt-pda.out.log: ' + $_.Exception.Message)
                            }
                        }
                    }
                    $env:PYTHONUTF8 = '1'
                    $env:PYTHONIOENCODING = 'utf-8'
                    if ($smtStateDirOverride) {
                        $env:ERP_STATE_DIR = $smtStateDir
                        $env:SMT_STATE_DB = Join-Path $smtStateDir 'smt.sqlite3'
                    }
                    $srvArg = if ($smtSrv -match '\s') { '"{0}"' -f $smtSrv } else { $smtSrv }
                    $sessArg = if ($smtSess -match '\s') { '"{0}"' -f $smtSess } else { $smtSess }
                    $smtWorkDir = Split-Path -Path $smtSrv -Parent
                    $smtProc = Start-Process -FilePath $smtPy `
                        -ArgumentList @('-u', '-X', 'utf8', $srvArg, '--host', '0.0.0.0', '--port', '8860', '--commit', '--session-file', $sessArg) `
                        -WorkingDirectory $smtWorkDir `
                        -WindowStyle Hidden -PassThru `
                        -RedirectStandardOutput $smtOutLog `
                        -RedirectStandardError $smtErrLog
                    Write-Log ("smt-pda started pid={0}" -f $smtProc.Id)
                    for ($i = 0; $i -lt 10; $i++) {
                        Start-Sleep -Seconds 1
                        $smtListeners = @(Get-NetTCPConnection -State Listen -LocalPort 8860 -ErrorAction SilentlyContinue)
                        $smtListener = $smtListeners | Select-Object -First 1
                        if ($smtListener -or $smtProc.HasExited) { break }
                    }
                    if ((-not $smtListener) -and $smtProc.HasExited) {
                        Write-Log ("smt-pda exited early exitCode={0}" -f $smtProc.ExitCode)
                    }
                } catch {
                    $smtDepError = 'start failed: ' + $_.Exception.Message
                } finally {
                    $env:PYTHONUTF8 = $prevSmtPyUtf8
                    $env:PYTHONIOENCODING = $prevSmtPyEnc
                    $env:ERP_STATE_DIR = $prevSmtStateDir
                    $env:SMT_STATE_DB = $prevSmtStateDb
                }
            }
        }
        if ($smtDepError) {
            $smtStatus = 'False'
            Add-Failure 'smt-pda-8860' $smtDepError
        } else {
            $smtHealth = @{ Ok = $false; Error = 'port 8860 not listening' }
            $smtOwnerOk = $true
            $smtOwnerErr = ''
            if ($smtListener) {
                $boundAny = @($smtListeners | Where-Object { $_.LocalAddress -in @('0.0.0.0', '::') })
                if ($boundAny.Count -eq 0) {
                    $smtOwnerOk = $false
                    $addrs = ($smtListeners | ForEach-Object { $_.LocalAddress } | Select-Object -Unique) -join ','
                    $smtOwnerErr = "port 8860 bound to non-LAN address ($addrs)"
                } else {
                    $smtListener = $boundAny | Select-Object -First 1
                    $ownerProc = Get-CimInstance Win32_Process -Filter ("ProcessId = {0}" -f $smtListener.OwningProcess) -ErrorAction SilentlyContinue
                    if ($ownerProc -and ($ownerProc.CommandLine -notlike '*smt-pda*server.py*')) {
                        $smtOwnerOk = $false
                        $smtOwnerErr = "port 8860 owned by unexpected pid=$($smtListener.OwningProcess) cmd=$($ownerProc.CommandLine)"
                    }
                }
                if ($smtOwnerOk) {
                    # Timeout 12s covers cold-start serial QMS SMB share probes (2x3s) plus erp-exec ping.
                    $smtHealth = Test-HttpHealth -Urls @('http://127.0.0.1:8860/api/health') -TimeoutMs 12000 -RequireJsonOk
                    if ($smtHealth.Ok) {
                        try {
                            $smtBody = $smtHealth.Body | ConvertFrom-Json
                            if ([string]$smtBody.mode -ne 'commit') {
                                $smtHealth = @{ Ok = $false; Error = ("unexpected mode={0}" -f $smtBody.mode) }
                            } elseif ($smtBody.erp_ping.ok -ne $true) {
                                $smtHealth = @{ Ok = $false; Error = ("erp_ping.ok!=true ({0})" -f (ConvertTo-Json -InputObject $smtBody.erp_ping -Compress)) }
                            } elseif ($smtBody.qms_shares_ok -ne $true) {
                                Write-Alert -component 'smt-pda-8860' -level 'warn' -detail 'qms_shares_ok is false (ERP still healthy)'
                            }
                        } catch {
                            $smtHealth = @{ Ok = $false; Error = ('invalid /api/health json: ' + $_.Exception.Message) }
                        }
                    }
                }
            }
            if ($smtOwnerOk -and $smtHealth.Ok) {
                $smtStatus = 'True'
                Write-Log "smt-pda healthy pid=$($smtListener.OwningProcess) status=$($smtHealth.StatusCode) mode=commit erp_ping=ok"
            } else {
                $smtErrTail = ''
                if (Test-Path -LiteralPath $smtErrLog -PathType Leaf) {
                    try { $smtErrTail = ' errTail=' + ((Get-Content -LiteralPath $smtErrLog -Tail 5 -Encoding UTF8 -ErrorAction SilentlyContinue) -join ' | ') } catch { }
                }
                $smtDetail = if (-not $smtOwnerOk) { $smtOwnerErr } else { $smtHealth.Error }
                $smtStatus = 'False'
                Add-Failure 'smt-pda-8860' ($smtDetail + $smtErrTail)
            }
        }
    } else {
        Write-Alert -component 'smt-pda-8860' -level 'warn' -detail "skipped: missing $smtSrv"
    }

    # 9) External watched scheduled tasks health inspection (warn-only; never affects exit code)
    try {
        $null = Test-WatchedScheduledTasks
    } catch {
        Write-Alert -component 'watched-tasks' -level 'warn' -detail ('unexpected inspection error: ' + $_.Exception.Message)
    }

    Write-Log ("status robot-receiver={0} pulsar={1} erp-exec={2} engram={3} tool-gateway={4} meeting-web={5} meeting-tunnel={6} track-a-browser={7} smt-pda={8} failures={9}" -f $robotOk, $pulsarHealth.Ok, $erpPipe.Ok, $engramHealth.Ok, $gwHealth.Ok, $meetingHealth.Ok, $meetingFunnelOk, $browserStatus, $smtStatus, $failures.Count)
    if ($failures.Count -gt 0) {
        Write-Alert -component 'stack-summary' -level 'error' -detail ($failures -join '; ')
        exit 1
    }
    exit 0
} finally {
    if ($mutexAcquired) {
        try { $mutex.ReleaseMutex() } catch { }
    }
    $mutex.Dispose()
}
