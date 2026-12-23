# erp-backup.ps1 - daily local backup of ERP databases (SQL Server 2000 @ 192.168.1.3)
# Strategy: BACKUP DATABASE over named-pipe TDS -> UNC staging share -> robocopy local
#           -> zip via tar.exe -> delete ONLY this run's remote .bak -> atomic stage promote
#           -> keep N valid dated generations.
# Reuses erp.ps1 TDS plumbing via dot-source (-Command help is side-effect free).
# ASCII-only source on purpose (no BOM dependency).
param(
  [string[]]$Dbs = @('newnuvo','nuvo','maixu','hangka'),
  [string]$LocalRoot = 'D:\erp-backup',
  [string]$StagingRoot = '\\192.168.1.3\Users\Public\erpbak',
  [int]$KeepGenerations = 3,
  [int]$PollSeconds = 15,
  [int]$TimeoutMinutes = 90,
  [string]$ErpCli = '',
  [string]$EngramBackupScript = '',
  [switch]$NoZip,
  [switch]$KeepRawRemote
)
$ErrorActionPreference = 'Stop'
if(-not $ErpCli){
  $ErpCli = if($env:NUVO_ERP_CLI){ $env:NUVO_ERP_CLI } else { Join-Path $PSScriptRoot 'erp.ps1' }
}
if(-not $EngramBackupScript){
  $EngramBackupScript = if($env:NUVO_ENGRAM_BACKUP_SCRIPT){ $env:NUVO_ENGRAM_BACKUP_SCRIPT } else { Join-Path $PSScriptRoot 'engram-backup.ps1' }
}
$LogFile = Join-Path $LocalRoot 'backup.log'

function Log([string]$m){
  $line = ('{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m)
  Write-Host $line
  if(-not (Test-Path -LiteralPath $LocalRoot)){ New-Item -ItemType Directory -Path $LocalRoot -Force | Out-Null }
  Add-Content -LiteralPath $LogFile -Value $line -Encoding ASCII
}

function Close-BackupConn($Conn){
  if($null -eq $Conn){ return }
  if($Conn.Handle -and $Conn.Handle -ne [IntPtr]::Zero -and $Conn.Handle -ne [IntPtr](-1)){
    try { [ERPc]::CloseHandle($Conn.Handle) | Out-Null } catch { }
    $Conn.Handle = [IntPtr]::Zero
  }
  if($Conn.TdsState -and $Conn.TdsState.Payload){
    try { $Conn.TdsState.Payload.Dispose() } catch { }
    $Conn.TdsState.Payload = $null
  }
}

# Read any bytes currently queued on the TDS named pipe without blocking, strip 8-byte
# TDS packet headers into a contiguous token stream, and fail fast on TDS ERROR (0xAA, sev > 10).
function Test-BackupTdsError([hashtable]$Conn){
  $h = $Conn.Handle
  $st = $Conn.TdsState
  $buf = New-Object byte[] 65536
  $rawMs = New-Object System.IO.MemoryStream
  if($st.Raw.Length -gt 0){ $rawMs.Write($st.Raw, 0, $st.Raw.Length) }
  while($true){
    $read0 = [uint32]0; $avail = [uint32]0; $left = [uint32]0
    $okPeek = [ERPc]::PeekNamedPipe($h, $null, 0, [ref]$read0, [ref]$avail, [ref]$left)
    if(-not $okPeek){
      $err = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
      if($err -eq 109){ $st.PipeClosed = $true }
      break
    }
    if($avail -eq 0){ break }
    $toRead = [uint32][Math]::Min([uint64]$avail, [uint64]65536)
    $got = [uint32]0
    if([ERPc]::ReadFile($h, $buf, $toRead, [ref]$got, [IntPtr]::Zero) -and $got -gt 0){
      $rawMs.Write($buf, 0, [int]$got)
    } else {
      break
    }
  }
  $raw = $rawMs.ToArray()
  $rawMs.Dispose()
  $pos = 0
  while(($pos + 8) -le $raw.Length){
    $pktLen = ([int]$raw[$pos + 2] * 256) + [int]$raw[$pos + 3]
    if($pktLen -lt 8){ break }
    if(($pos + $pktLen) -gt $raw.Length){ break }
    if($pktLen -gt 8){
      $st.Payload.Write($raw, $pos + 8, $pktLen - 8)
    }
    $pos += $pktLen
  }
  if($pos -lt $raw.Length){
    $rem = $raw.Length - $pos
    $tail = New-Object byte[] $rem
    [Array]::Copy($raw, $pos, $tail, 0, $rem)
    $st.Raw = $tail
  } else {
    $st.Raw = [byte[]]@()
  }

  $bytes = $st.Payload.ToArray()
  $i = [int]$st.Offset
  $enc = [System.Text.Encoding]::GetEncoding(936)
  while($i -lt $bytes.Length){
    $tok = [int]$bytes[$i]
    if($tok -eq 0xAA -or $tok -eq 0xAB){
      if(($i + 3) -gt $bytes.Length){ break }
      $tokLen = [int]$bytes[$i + 1] + ([int]$bytes[$i + 2] * 256)
      $tokEnd = $i + 3 + $tokLen
      if($tokEnd -gt $bytes.Length){ break }
      $errNum = if($tokLen -ge 4){ [BitConverter]::ToUInt32($bytes, $i + 3) } else { [uint32]0 }
      $sev = if($tokLen -ge 6){ [int]$bytes[$i + 8] } else { 0 }
      $msg = ''
      if($tokLen -ge 8){
        $msgLen = [int]$bytes[$i + 9] + ([int]$bytes[$i + 10] * 256)
        if($msgLen -gt 0 -and ($i + 11 + $msgLen) -le $tokEnd){
          $msg = $enc.GetString($bytes, $i + 11, $msgLen)
        }
      }
      $i = $tokEnd
      if($tok -eq 0xAA -and $sev -gt 10){
        $st.Offset = $i
        throw ('TDS ERROR sev=' + $sev + ' num=' + $errNum + ': ' + $msg)
      }
    }
    elseif($tok -eq 0xFD -or $tok -eq 0xFE -or $tok -eq 0xFF){
      # TDS 4.2 DONE / DONEPROC / DONEINPROC: 1(tok)+2(status)+2(curcmd)+4(rowcount) = 9 bytes
      if(($i + 9) -gt $bytes.Length){ break }
      $i += 9
    }
    elseif($tok -eq 0x79){
      if(($i + 5) -gt $bytes.Length){ break }
      $i += 5
    }
    elseif($tok -eq 0xA0 -or $tok -eq 0xA1 -or $tok -eq 0xA2 -or $tok -eq 0xA9 -or $tok -eq 0x81 -or $tok -eq 0xAC -or $tok -eq 0xE3 -or $tok -eq 0xAD -or $tok -eq 0xED){
      if(($i + 3) -gt $bytes.Length){ break }
      $len2 = [int]$bytes[$i + 1] + ([int]$bytes[$i + 2] * 256)
      if(($i + 3 + $len2) -gt $bytes.Length){ break }
      $i += 3 + $len2
    }
    else {
      $i += 1
    }
  }
  $st.Offset = $i
}

# Fire a SQL batch and KEEP the connection open (closing mid-BACKUP cancels it server-side).
# Returns a connection hashtable @{ Handle; TdsState }; caller MUST pass it to Close-BackupConn.
function Invoke-BackupAsync([string]$SqlText){
  if(-not (Test-Path -LiteralPath $LoginBlob)){ throw ('login blob missing: ' + $LoginBlob) }
  $raw = [System.IO.File]::ReadAllBytes($LoginBlob)
  $login = New-Object byte[] 588
  [Array]::Copy($raw, 0, $login, 0, 588)
  $pipeName = '\' + '\' + $Server + '\pipe\sql\query'
  $h = [ERPc]::CreateFile($pipeName, [uint32]3221225472, 0, [IntPtr]::Zero, 3, 0, [IntPtr]::Zero)
  if($h -eq [IntPtr]::Zero -or $h -eq [IntPtr](-1)){ throw ('pipe open failed: ' + [Runtime.InteropServices.Marshal]::GetLastWin32Error()) }
  $conn = @{
    Handle = $h
    TdsState = @{
      Raw = [byte[]]@()
      Payload = (New-Object System.IO.MemoryStream)
      Offset = 0
      PipeClosed = $false
    }
  }
  try {
    $off = 0
    while($off -lt $login.Length){
      $pktLen = ([int]$login[$off+2]*256) + [int]$login[$off+3]
      $chunk = New-Object byte[] $pktLen
      [Array]::Copy($login, $off, $chunk, 0, $pktLen)
      $w = [uint32]0
      $okW = [ERPc]::WriteFile($h, $chunk, [uint32]$pktLen, [ref]$w, [IntPtr]::Zero)
      if(-not $okW -or $w -ne $pktLen){ throw ('login write failed: ' + [Runtime.InteropServices.Marshal]::GetLastWin32Error()) }
      $off += $pktLen
    }
    $rd1 = Read-Once $h 2500
    $cred = New-Object ERPc+SecHandle
    $ctx = New-Object ERPc+SecHandle
    $ts = New-Object ERPc+TimeStamp
    $rc = [ERPc]::AcquireCredentialsHandleW($null, 'NTLM', 2, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [ref]$cred, [ref]$ts)
    if($rc -lt 0){ throw 'AcquireCredentials failed' }
    $t1 = [ERPc]::MakeToken([ref]$cred, [ref]$ctx, $null, 'SQLServer')
    Send-Packet $h 0x11 $t1 4
    $r2 = Read-Once $h 2500
    if($r2.Length -gt 11 -and $r2[8] -eq 0xED){
      $tl = [int]$r2[9] + ([int]$r2[10] * 256)
      $ntlm2 = New-Object byte[] $tl
      [Array]::Copy($r2, 11, $ntlm2, 0, $tl)
      $t3 = [ERPc]::MakeToken([ref]$cred, [ref]$ctx, $ntlm2, 'SQLServer')
      Send-Packet $h 0x11 $t3 5
    }
    $r3 = Read-Once $h 3000
    $ack = [System.Text.Encoding]::GetEncoding(936).GetString($r3)
    if($ack -notmatch 'Microsoft SQL Server'){ throw 'login not acknowledged' }
    $q = [System.Text.Encoding]::GetEncoding(936).GetBytes($SqlText + [char]0)
    Send-Packet $h 0x01 $q 2
    Start-Sleep -Milliseconds 250
    Test-BackupTdsError $conn
    return $conn
  } catch {
    Close-BackupConn $conn
    throw
  }
}

function Wait-BackupDone([string]$Db, [string]$Ts, [hashtable]$Conn){
  $like = "'%" + $Ts + ".bak%'"
  $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
  $nextMsdbCheck = (Get-Date).AddSeconds($PollSeconds)
  while((Get-Date) -lt $deadline){
    Start-Sleep -Seconds 1
    Test-BackupTdsError $Conn
    if((Get-Date) -ge $nextMsdbCheck){
      $rows = Invoke-ErpQuery -SqlText ("SELECT CONVERT(varchar(30), backup_size) AS sz, CONVERT(varchar(30), backup_finish_date, 120) AS fin FROM msdb.dbo.backupset s JOIN msdb.dbo.backupmediafamily f ON s.media_set_id = f.media_set_id WHERE f.physical_device_name LIKE " + $like) -QueryDb 'master' -MaxRows 5
      $hit = @($rows | Where-Object { $_ -match '^\d' }) | Select-Object -First 1
      if($hit){ return $hit }
      $nextMsdbCheck = (Get-Date).AddSeconds($PollSeconds)
    }
    if($Conn.TdsState.PipeClosed){
      # One final msdb check before declaring failure after pipe close
      $rows = Invoke-ErpQuery -SqlText ("SELECT CONVERT(varchar(30), backup_size) AS sz, CONVERT(varchar(30), backup_finish_date, 120) AS fin FROM msdb.dbo.backupset s JOIN msdb.dbo.backupmediafamily f ON s.media_set_id = f.media_set_id WHERE f.physical_device_name LIKE " + $like) -QueryDb 'master' -MaxRows 5
      $hit = @($rows | Where-Object { $_ -match '^\d' }) | Select-Object -First 1
      if($hit){ return $hit }
      throw 'backup TDS pipe closed before msdb completion row appeared'
    }
  }
  return $null
}

# single-instance guard: another run in flight -> exit (schtasks vs manual overlap)
$mutex = New-Object System.Threading.Mutex($false, 'Global\sksoft-erp-backup')
$mutexAcquired = $false
try {
  try {
    $mutexAcquired = $mutex.WaitOne(0)
  } catch [System.Threading.AbandonedMutexException] {
    $mutexAcquired = $true
  }
  if(-not $mutexAcquired){
    Write-Host 'another erp-backup instance is running, exiting'
    exit 0
  }

  if(-not (Test-Path -LiteralPath $ErpCli)){
    throw ('erp.ps1 not found: ' + $ErpCli + ' (override via -ErpCli or env NUVO_ERP_CLI)')
  }
  # --- load plumbing (defines [ERPc], Send-Packet, Read-Once, Invoke-ErpQuery, ...) ---
  . $ErpCli -Command help *> $null

  # --- main ---
  $stamp = Get-Date
  $dayName = $stamp.ToString('yyyy-MM-dd')
  $dayDir = Join-Path $LocalRoot $dayName
  $stagingDir = Join-Path $LocalRoot ('_staging_' + $stamp.ToString('yyyyMMdd-HHmmss'))
  $inDir = Join-Path $LocalRoot 'incoming'
  foreach($d in @($stagingDir, $inDir)){ New-Item -ItemType Directory -Path $d -Force | Out-Null }
  Log ("START dbs=" + ($Dbs -join ',') + " day=" + $dayName + " staging=" + $stagingDir + " erpCli=" + $ErpCli)

  $ok = @(); $fail = @()
  $expectedArtifacts = New-Object System.Collections.Generic.List[string]

  # engram agent-memory DB first: staged inside $stagingDir so partial runs never overwrite $dayDir.
  try {
    if(-not (Test-Path -LiteralPath $EngramBackupScript)){
      throw ('engram-backup.ps1 not found: ' + $EngramBackupScript + ' (override via -EngramBackupScript or env NUVO_ENGRAM_BACKUP_SCRIPT)')
    }
    $engramStageRoot = Join-Path $stagingDir '_engram_stage'
    $engramOut = & $EngramBackupScript -LocalRoot $engramStageRoot -Stamp $stamp
    foreach($line in @($engramOut)){ Log ('engram: ' + $line) }
    $engramDayStage = Join-Path $engramStageRoot $dayName
    $engramFiles = @(Get-ChildItem -LiteralPath $engramDayStage -File -ErrorAction Stop | Where-Object { $_.Length -gt 0 })
    if($engramFiles.Count -eq 0){ throw 'engram backup produced no non-empty archive' }
    foreach($ef in $engramFiles){
      $dstEf = Join-Path $stagingDir $ef.Name
      Move-Item -LiteralPath $ef.FullName -Destination $dstEf -Force
      $expectedArtifacts.Add($dstEf)
    }
    Remove-Item -LiteralPath $engramStageRoot -Recurse -Force -ErrorAction SilentlyContinue
    $ok += 'engram'
  } catch {
    Log ("FAIL db=engram err=" + $_.Exception.Message)
    $fail += 'engram'
  }

  foreach($db in $Dbs){
    $ts = Get-Date -Format 'yyyyMMddHHmmss'
    $remoteDir = Join-Path $StagingRoot $db
    $remoteBak = Join-Path $remoteDir ($ts + '.bak')
    try {
      if($db -notmatch '^[A-Za-z0-9_-]+$'){ throw ('invalid db name: ' + $db) }
      if(-not (Test-Path -LiteralPath $remoteDir)){ New-Item -ItemType Directory -Path $remoteDir -Force | Out-Null }
      Log ("backup start db=" + $db + " -> " + $remoteBak)
      $conn = Invoke-BackupAsync ("BACKUP DATABASE [" + $db + "] TO DISK = N'" + $remoteBak + "' WITH INIT, STATS = 25")
      try {
        $done = Wait-BackupDone -Db $db -Ts $ts -Conn $conn
      } finally {
        Close-BackupConn $conn
      }
      if(-not $done){ throw ('timeout after ' + $TimeoutMinutes + 'min (no msdb row)') }
      Log ("backup done db=" + $db + " msdb=" + ($done -join ' | '))
      if(-not (Test-Path -LiteralPath $remoteBak)){ throw 'remote .bak not visible after backup' }
      $sizeMB = [Math]::Round((Get-Item -LiteralPath $remoteBak).Length / 1MB)
      Log ("remote size db=" + $db + " " + $sizeMB + "MB")
      $localBak = Join-Path $inDir ($db + '_' + $ts + '.bak')
      $rawLocalBak = Join-Path $inDir ($ts + '.bak')
      if(Test-Path -LiteralPath $rawLocalBak){ Remove-Item -LiteralPath $rawLocalBak -Force }
      if($KeepRawRemote){
        robocopy (Split-Path $remoteBak -Parent) $inDir ($ts + '.bak') /NP /NFL /NDL /NJH /NJS /NC /NS | Out-Null
      } else {
        robocopy (Split-Path $remoteBak -Parent) $inDir ($ts + '.bak') /NP /NFL /NDL /NJH /NJS /NC /NS /MOVE | Out-Null
      }
      if($LASTEXITCODE -ge 8){ throw ('robocopy failed rc=' + $LASTEXITCODE) }
      if(Test-Path -LiteralPath $rawLocalBak){
        Move-Item -LiteralPath $rawLocalBak -Destination $localBak -Force
      }
      if(-not (Test-Path -LiteralPath $localBak) -or (Get-Item -LiteralPath $localBak).Length -le 0){
        throw 'local .bak missing or empty after robocopy'
      }
      if($NoZip){
        $dstRaw = Join-Path $stagingDir ($db + '_' + $ts + '.bak')
        Move-Item -LiteralPath $localBak -Destination $dstRaw -Force
        if(-not (Test-Path -LiteralPath $dstRaw) -or (Get-Item -LiteralPath $dstRaw).Length -le 0){
          throw 'staged raw .bak missing or empty'
        }
        $expectedArtifacts.Add($dstRaw)
        Log ("stored raw db=" + $db)
      } else {
        $zip = Join-Path $stagingDir ($db + '_db_' + $ts + '.zip')
        Push-Location $inDir
        try { & "$env:WINDIR\System32\tar.exe" -a -c -f $zip (Split-Path $localBak -Leaf) }
        finally { Pop-Location }
        if($LASTEXITCODE -ne 0){ throw ('tar zip failed rc=' + $LASTEXITCODE) }
        if(-not (Test-Path -LiteralPath $zip) -or (Get-Item -LiteralPath $zip).Length -le 0){
          throw 'zip archive missing or empty'
        }
        Remove-Item -LiteralPath $localBak -Force
        $zipMB = [Math]::Round((Get-Item -LiteralPath $zip).Length / 1MB)
        $expectedArtifacts.Add($zip)
        Log ("zip ok db=" + $db + " " + $zipMB + "MB (from " + $sizeMB + "MB)")
      }
      if(-not $KeepRawRemote -and (Test-Path -LiteralPath $remoteBak)){
        Remove-Item -LiteralPath $remoteBak -Force -ErrorAction SilentlyContinue
      }
      $ok += $db
    } catch {
      Log ("FAIL db=" + $db + " err=" + $_.Exception.Message)
      $fail += $db
    }
  }

  $promoted = $false
  if($fail.Count -eq 0 -and $expectedArtifacts.Count -gt 0){
    foreach($art in $expectedArtifacts){
      if(-not (Test-Path -LiteralPath $art) -or (Get-Item -LiteralPath $art).Length -le 0){
        $fail += ('verify:' + (Split-Path $art -Leaf))
      }
    }
    if($fail.Count -eq 0){
      $prevDir = $null
      try {
        if(Test-Path -LiteralPath $dayDir){
          $prevDir = Join-Path $LocalRoot ('_prev_' + $dayName + '_' + $stamp.ToString('HHmmss'))
          [System.IO.Directory]::Move($dayDir, $prevDir)
        }
        [System.IO.Directory]::Move($stagingDir, $dayDir)
        $promoted = $true
        Log ("PROMOTED staging -> " + $dayDir + " files=" + $expectedArtifacts.Count)
      } catch {
        if($prevDir -and (Test-Path -LiteralPath $prevDir) -and -not (Test-Path -LiteralPath $dayDir)){
          try { [System.IO.Directory]::Move($prevDir, $dayDir) } catch { }
        }
        Log ("FAIL promote err=" + $_.Exception.Message)
        $fail += 'promote'
      }
      if($promoted -and $prevDir -and (Test-Path -LiteralPath $prevDir)){
        Remove-Item -LiteralPath $prevDir -Recurse -Force -ErrorAction SilentlyContinue
      }
    }
  }

  if($promoted){
    # Rotation runs ONLY after a complete verified generation has been promoted.
    $keepN = [Math]::Max(1, $KeepGenerations)
    $validGens = @(Get-ChildItem -LiteralPath $LocalRoot -Directory |
      Where-Object {
        $_.Name -match '^\d{4}-\d{2}-\d{2}$' -and
        @(Get-ChildItem -LiteralPath $_.FullName -File -ErrorAction SilentlyContinue | Where-Object { $_.Length -gt 0 }).Count -gt 0
      } |
      Sort-Object Name -Descending)
    foreach($g in @($validGens | Select-Object -Skip $keepN)){
      if($g.Name -eq $dayName){ continue }
      Log ("rotate out " + $g.Name)
      Remove-Item -LiteralPath $g.FullName -Recurse -Force
    }
  } else {
    Log ("SKIP promotion and rotation due to failure; staging preserved at " + $stagingDir)
  }

  Log ("END ok=" + ($ok -join ',') + " fail=" + ($fail -join ',') + " promoted=" + $promoted)
  if($fail.Count -gt 0 -or -not $promoted){ exit 1 } else { exit 0 }
} finally {
  if($mutexAcquired){
    try { $mutex.ReleaseMutex() } catch { }
  }
  $mutex.Dispose()
}
