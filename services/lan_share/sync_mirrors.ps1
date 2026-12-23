# One-way read-only file mirror sync for NuVo LAN shares (anti-divergence)
# Source (e.g. \\SYQ\...) -> Local read-only mirror (D:\work\file-mirror\<share_id>)
# Safety invariants:
#   1. NEVER reverse-sync; source is the single writable truth.
#   2. Probe TCP 445 (1.5s) first; if offline, SKIP immediately without touching local mirror.
#   3. Refuse to mirror if source is empty (0 files) or file count drops >50% vs last sync (circuit breaker).
#   4. Use robocopy /MIR /XJ (skip junctions/symlinks) and write atomic mirror-status.json.

param(
    [string]$ConfigPath = 'D:\work\lan-share\lan-shares.json',
    [string]$StatusPath = 'D:\work\file-mirror\mirror-status.json',
    [string]$ShareId = '',
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Test-SmbPort([string]$HostName, [int]$TimeoutMs = 1500) {
    $client = $null
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect($HostName, 445, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)) {
            return $false
        }
        $client.EndConnect($iar)
        return $true
    } catch {
        return $false
    } finally {
        if ($null -ne $client) {
            try { $client.Close() } catch {}
        }
    }
}

function Parse-UncHost([string]$PathStr) {
    if ($PathStr -match '^\\\\([^\\]+)\\([^\\]+)') {
        return $Matches[1]
    }
    return ''
}

function Count-RegularFiles([string]$DirPath) {
    $n = 0
    try {
        foreach ($f in [System.IO.Directory]::EnumerateFiles($DirPath, '*', [System.IO.SearchOption]::AllDirectories)) {
            $n++
        }
    } catch {
        # Fallback if a nested folder has access restrictions
        try {
            $n = @(Get-ChildItem -LiteralPath $DirPath -File -Recurse -ErrorAction SilentlyContinue).Count
        } catch {
            $n = 0
        }
    }
    return $n
}

$mutexName = 'Global\NuVoLanShareMirrorSync'
$mutex = New-Object System.Threading.Mutex($false, $mutexName)
$hasMutex = $false
$exitCode = 0

try {
    try {
        $hasMutex = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $hasMutex = $true
    }
    if (-not $hasMutex) {
        [Console]::Error.WriteLine("Another sync_mirrors.ps1 instance holds mutex $mutexName; aborting.")
        $exitCode = 1
    } else {
        $cfgRaw = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8
        $cfg = $cfgRaw | ConvertFrom-Json

        $statusDir = Split-Path -Parent $StatusPath
        if ($statusDir -and -not (Test-Path -LiteralPath $statusDir)) {
            New-Item -ItemType Directory -Path $statusDir -Force | Out-Null
        }

        $prevStatus = @{}
        if (Test-Path -LiteralPath $StatusPath) {
            try {
                $rawPrev = Get-Content -LiteralPath $StatusPath -Raw -Encoding UTF8
                $parsedPrev = $rawPrev | ConvertFrom-Json
                if ($null -eq $parsedPrev -or $null -eq $parsedPrev.shares) {
                    throw "mirror-status.json missing 'shares' object"
                }
                foreach ($prop in $parsedPrev.shares.PSObject.Properties) {
                    $prevStatus[$prop.Name] = $prop.Value
                }
            } catch {
                [Console]::Error.WriteLine("FATAL: Failed to read/parse $StatusPath (fail-closed to protect circuit breaker): $($_.Exception.Message)")
                $exitCode = 1
            }
        }

        if ($exitCode -eq 0) {
            $nowIso = (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK')
            $results = @{}
            $hasFailure = $false

            foreach ($prop in $cfg.shares.PSObject.Properties) {
                $sid = $prop.Name
                if ($ShareId -and ($sid -ne $ShareId)) { continue }
                $sc = $prop.Value
                $mirrorPath = ''
                if ($null -ne $sc.PSObject.Properties['mirror_path']) {
                    $mirrorPath = [string]$sc.mirror_path
                }
                if (-not $mirrorPath.Trim()) { continue }

                $srcPath = [string]$sc.path
                $prev = $prevStatus[$sid]
                $prevSyncAt = if ($null -ne $prev -and $prev.last_sync_at) { [string]$prev.last_sync_at } else { '' }
                $prevCount = if ($null -ne $prev -and $null -ne $prev.last_file_count) { [int]$prev.last_file_count } else { 0 }

                $entry = [ordered]@{
                    share_id = $sid
                    source_path = $srcPath
                    mirror_path = $mirrorPath
                    source_online = $false
                    last_probe_at = $nowIso
                    last_sync_at = $prevSyncAt
                    last_file_count = $prevCount
                    mirror_file_count = if (Test-Path -LiteralPath $mirrorPath) { Count-RegularFiles $mirrorPath } else { 0 }
                    circuit_breaker_tripped = $false
                    last_robocopy_rc = $null
                    status = 'skipped'
                    error = ''
                }

                $hostName = Parse-UncHost $srcPath
                if ($hostName) {
                    $online = Test-SmbPort $hostName 1500
                    if (-not $online) {
                        $entry.status = 'source_offline'
                        $entry.error = "SMB 445 unreachable on $hostName"
                        $results[$sid] = $entry
                        continue
                    }
                }
                $entry.source_online = $true

                if (-not (Test-Path -LiteralPath $srcPath)) {
                    $entry.status = 'source_unreadable'
                    $entry.error = "Source path not readable: $srcPath"
                    $results[$sid] = $entry
                    continue
                }

                $srcCount = Count-RegularFiles $srcPath
                if ($srcCount -le 0) {
                    $entry.status = 'aborted_empty_source'
                    $entry.circuit_breaker_tripped = $true
                    $entry.error = 'Source returned 0 files; refusing to purge mirror'
                    $hasFailure = $true
                    $results[$sid] = $entry
                    continue
                }
                if ($prevCount -ge 10 -and ($srcCount -lt [int]([Math]::Floor($prevCount * 0.5)))) {
                    $entry.status = 'circuit_breaker_drop'
                    $entry.circuit_breaker_tripped = $true
                    $entry.error = "Source file count dropped from $prevCount to $srcCount (>50% drop); refusing /MIR"
                    $hasFailure = $true
                    $results[$sid] = $entry
                    continue
                }

                if (-not (Test-Path -LiteralPath $mirrorPath)) {
                    New-Item -ItemType Directory -Path $mirrorPath -Force | Out-Null
                }

                $rcArgs = @(
                    $srcPath, $mirrorPath,
                    '/MIR', '/R:1', '/W:1', '/MT:4',
                    '/NP', '/NDL', '/NFL', '/NJH', '/NJS', '/XJ',
                    '/XD', '$RECYCLE.BIN', 'System Volume Information',
                    '/XF', '~$*', '*.tmp'
                )
                if ($DryRun) { $rcArgs += '/L' }

                & robocopy @rcArgs | Out-Null
                $rc = $LASTEXITCODE
                $entry.last_robocopy_rc = $rc
                if ($rc -lt 8) {
                    $entry.status = if ($DryRun) { 'dry_run_ok' } else { 'synced' }
                    if (-not $DryRun) {
                        $entry.last_sync_at = $nowIso
                        $entry.last_file_count = $srcCount
                        $entry.mirror_file_count = Count-RegularFiles $mirrorPath
                    }
                } else {
                    $entry.status = 'robocopy_error'
                    $entry.error = "robocopy exited with code $rc"
                    $hasFailure = $true
                }
                $results[$sid] = $entry
            }

            # Merge with untouched shares from previous status when -ShareId filtered
            foreach ($k in $prevStatus.Keys) {
                if (-not $results.ContainsKey($k)) {
                    $results[$k] = $prevStatus[$k]
                }
            }

            $doc = [ordered]@{
                updated_at = $nowIso
                shares = $results
            }
            $jsonOut = $doc | ConvertTo-Json -Depth 6
            $tmpName = ".mirror-status-$PID-$([guid]::NewGuid().ToString('N')).tmp"
            $tmpFile = if ($statusDir) { Join-Path $statusDir $tmpName } else { $tmpName }
            try {
                [System.IO.File]::WriteAllText($tmpFile, $jsonOut, [System.Text.UTF8Encoding]::new($false))
                if (Test-Path -LiteralPath $StatusPath) {
                    [System.IO.File]::Replace($tmpFile, $StatusPath, [NullString]::Value)
                } else {
                    [System.IO.File]::Move($tmpFile, $StatusPath)
                }
            } catch {
                if (Test-Path -LiteralPath $tmpFile) {
                    Remove-Item -LiteralPath $tmpFile -Force -ErrorAction SilentlyContinue
                }
                throw
            }
            Write-Output $jsonOut
            if ($hasFailure) {
                $exitCode = 1
            }
        }
    }
} finally {
    if ($hasMutex) {
        try { $mutex.ReleaseMutex() } catch {}
    }
    $mutex.Dispose()
}

exit $exitCode
