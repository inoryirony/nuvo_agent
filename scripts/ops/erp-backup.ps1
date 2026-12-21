# erp-backup.ps1 - daily local backup of ERP databases (SQL Server 2000 @ 192.168.1.3)
# Strategy: BACKUP DATABASE over named-pipe TDS -> UNC staging share -> robocopy local
#           -> zip via tar.exe -> delete remote staging -> keep N dated generations.
# Reuses erp.ps1 TDS plumbing via dot-source (-Command help is side-effect free).
# ASCII-only source on purpose (no BOM dependency).
param(
  [string[]]$Dbs = @('newnuvo','nuvo','maixu','hangka'),
  [string]$LocalRoot = 'D:\erp-backup',
  [string]$StagingRoot = '\\192.168.1.3\Users\Public\erpbak',
  [int]$KeepGenerations = 3,
  [int]$PollSeconds = 15,
  [int]$TimeoutMinutes = 90,
  [switch]$NoZip,
  [switch]$KeepRawRemote
)
$ErrorActionPreference = 'Stop'
$erpCli = Join-Path $PSScriptRoot 'erp.ps1'
$LogFile = Join-Path $LocalRoot 'backup.log'

# single-instance guard: another run in flight -> exit (schtasks vs manual overlap)
$mutex = New-Object System.Threading.Mutex($false, 'Global\sksoft-erp-backup')
if(-not $mutex.WaitOne(0)){ Write-Host 'another erp-backup instance is running, exiting'; exit 0 }

function Log([string]$m){
  $line = ('{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m)
  Write-Host $line
  if(-not (Test-Path $LocalRoot)){ New-Item -ItemType Directory -Path $LocalRoot -Force | Out-Null }
  Add-Content -Path $LogFile -Value $line -Encoding ASCII
}

# --- load plumbing (defines [ERPc], Send-Packet, Read-Once, Invoke-ErpQuery, ...) ---
. $erpCli -Command help *> $null

# fire a SQL batch and KEEP the connection open (closing mid-BACKUP cancels it server-side).
# returns the pipe handle; caller MUST close it via [ERPc]::CloseHandle after completion.
function Invoke-BackupAsync([string]$SqlText){
  if(-not (Test-Path $LoginBlob)){ throw ('login blob missing: ' + $LoginBlob) }
  $raw = [System.IO.File]::ReadAllBytes($LoginBlob)
  $login = New-Object byte[] 588
  [Array]::Copy($raw, 0, $login, 0, 588)
  $pipeName = '\' + '\' + $Server + '\pipe\sql\query'
  $h = [ERPc]::CreateFile($pipeName, [uint32]3221225472, 0, [IntPtr]::Zero, 3, 0, [IntPtr]::Zero)
  if($h -eq [IntPtr]::Zero -or $h -eq [IntPtr](-1)){ throw ('pipe open failed: ' + [Runtime.InteropServices.Marshal]::GetLastWin32Error()) }
  $off = 0
  while($off -lt $login.Length){
    $pktLen = ([int]$login[$off+2]*256) + [int]$login[$off+3]
    $chunk = New-Object byte[] $pktLen
    [Array]::Copy($login, $off, $chunk, 0, $pktLen)
    $w = [uint32]0
    [ERPc]::WriteFile($h, $chunk, [uint32]$pktLen, [ref]$w, [IntPtr]::Zero) | Out-Null
    $off += $pktLen
  }
  $rd1 = Read-Once $h 2500
  $cred = New-Object ERPc+SecHandle
  $ctx = New-Object ERPc+SecHandle
  $ts = New-Object ERPc+TimeStamp
  $rc = [ERPc]::AcquireCredentialsHandleW($null, 'NTLM', 2, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [ref]$cred, [ref]$ts)
  if($rc -lt 0){ [ERPc]::CloseHandle($h) | Out-Null; throw 'AcquireCredentials failed' }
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
  if($ack -notmatch 'Microsoft SQL Server'){ [ERPc]::CloseHandle($h) | Out-Null; throw 'login not acknowledged' }
  $q = [System.Text.Encoding]::GetEncoding(936).GetBytes($SqlText + [char]0)
  Send-Packet $h 0x01 $q 2
  return $h
}

function Wait-BackupDone([string]$Db, [string]$Ts, [string]$Handle){
  $like = "'%" + $Ts + ".bak%'"
  $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
  while((Get-Date) -lt $deadline){
    Start-Sleep -Seconds $PollSeconds
    $rows = Invoke-ErpQuery -SqlText ("SELECT CONVERT(varchar(30), backup_size) AS sz, CONVERT(varchar(30), backup_finish_date, 120) AS fin FROM msdb.dbo.backupset s JOIN msdb.dbo.backupmediafamily f ON s.media_set_id = f.media_set_id WHERE f.physical_device_name LIKE " + $like) -QueryDb 'master' -MaxRows 5
    $hit = @($rows | Where-Object { $_ -match '^\d' }) | Select-Object -First 1
    if($hit){ return $hit }
  }
  return $null
}

# --- main ---
$stamp = Get-Date
$dayDir = Join-Path $LocalRoot $stamp.ToString('yyyy-MM-dd')
$inDir  = Join-Path $LocalRoot 'incoming'
foreach($d in @($dayDir,$inDir)){ New-Item -ItemType Directory -Path $d -Force | Out-Null }
Log ("START dbs=" + ($Dbs -join ',') + " day=" + $stamp.ToString('yyyy-MM-dd'))

$ok = @(); $fail = @()

# engram agent-memory DB first: small and local, so it is stored even if the SQL phase hangs later.
# the rotation below prunes the dated dirs, so it keeps the same N generations as the ERP zips.
try {
  $engramOut = & (Join-Path $PSScriptRoot 'engram-backup.ps1') -LocalRoot $LocalRoot -Stamp $stamp
  foreach($line in @($engramOut)){ Log ('engram: ' + $line) }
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
    if(-not (Test-Path $remoteDir)){ New-Item -ItemType Directory -Path $remoteDir -Force | Out-Null }
    Log ("backup start db=" + $db + " -> " + $remoteBak)
    $h = Invoke-BackupAsync ("BACKUP DATABASE [" + $db + "] TO DISK = N'" + $remoteBak + "' WITH INIT, STATS = 25")
    try {
      $done = Wait-BackupDone -Db $db -Ts $ts -Handle $h
    } finally {
      [ERPc]::CloseHandle($h) | Out-Null
    }
    if(-not $done){ throw ('timeout after ' + $TimeoutMinutes + 'min (no msdb row)') }
    Log ("backup done db=" + $db + " msdb=" + ($done -join ' | '))
    if(-not (Test-Path $remoteBak)){ throw 'remote .bak not visible after backup' }
    $sizeMB = [Math]::Round((Get-Item $remoteBak).Length / 1MB)
    Log ("remote size db=" + $db + " " + $sizeMB + "MB")
    $localBak = Join-Path $inDir ($db + '_' + $ts + '.bak')
    robocopy (Split-Path $remoteBak -Parent) $inDir ($ts + '.bak') /NP /NFL /NDL /NJH /NJS /NC /NS /MOVE | Out-Null
    if($LASTEXITCODE -ge 8){ throw ('robocopy failed rc=' + $LASTEXITCODE) }
    Rename-Item (Join-Path $inDir ($ts + '.bak')) ($db + '_' + $ts + '.bak') -ErrorAction SilentlyContinue
    if(-not (Test-Path $localBak)){ $localBak = Join-Path $inDir ($db + '_' + $ts + '.bak'); if(-not (Test-Path $localBak)){ throw 'local .bak missing after robocopy' } }
    if($NoZip){
      Move-Item $localBak (Join-Path $dayDir ($db + '_' + $ts + '.bak')) -Force
      Log ("stored raw db=" + $db)
    } else {
      $zip = Join-Path $dayDir ($db + '_db_' + $ts + '.zip')
      Push-Location $inDir
      try { & "$env:WINDIR\System32\tar.exe" -a -c -f $zip (Split-Path $localBak -Leaf) }
      finally { Pop-Location }
      if($LASTEXITCODE -ne 0){ throw ('tar zip failed rc=' + $LASTEXITCODE) }
      Remove-Item $localBak -Force
      $zipMB = [Math]::Round((Get-Item $zip).Length / 1MB)
      Log ("zip ok db=" + $db + " " + $zipMB + "MB (from " + $sizeMB + "MB)")
    }
    if(-not $KeepRawRemote){ Remove-Item (Join-Path $remoteDir '*') -Force -ErrorAction SilentlyContinue }
    $ok += $db
  } catch {
    Log ("FAIL db=" + $db + " err=" + $_.Exception.Message)
    $fail += $db
  }
}

# rotation: keep N newest dated dirs
$gens = Get-ChildItem $LocalRoot -Directory | Where-Object { $_.Name -match '^\d{4}-\d{2}-\d{2}$' } | Sort-Object Name -Descending
foreach($g in @($gens | Select-Object -Skip $KeepGenerations)){
  Log ("rotate out " + $g.Name)
  Remove-Item $g.FullName -Recurse -Force
}
Log ("END ok=" + ($ok -join ',') + " fail=" + ($fail -join ','))
if($fail.Count -gt 0){ exit 1 } else { exit 0 }
