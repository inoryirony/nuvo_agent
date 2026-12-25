# erp_exec.ps1 — resident read-only SQL executor for erp_query (JSON lines over a named pipe).
# Start:  powershell -NoProfile -ExecutionPolicy Bypass -File erp_exec.ps1 [-PipeName erp-exec] [-LogFile _logs/erp_exec.log]
# Client: open \\.\pipe\erp-exec, write one JSON line, read one JSON line back.
#   request : {"id":"r1","jobs":[{"id":"a","db":"newnuvo","sql":"SELECT ...","max_rows":200}, ...]}   ({"ping":1} -> pong)
#   response: {"id":"r1","results":[{"id":"a","db":"newnuvo","ms":35,"ok":true,"n":12,"cols":[..],"rows":[[..]],"error":""}]}
# One SQL Server login per db is kept for the life of the process (re-opened once on a broken pipe).
param(
  [string]$PipeName = 'erp-exec',
  [string]$LogFile = '',
  [string]$TdsScript = '',
  [string]$LoginBlob = '',
  [string]$Server = ''
)
$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding $false
if($LogFile){
  try {
    $logDir = [System.IO.Path]::GetDirectoryName($LogFile)
    if($logDir -and -not (Test-Path -LiteralPath $logDir)){ [void][System.IO.Directory]::CreateDirectory($logDir) }
  } catch {}
}
function Log([string]$m){
  if($LogFile){
    try { [void][System.IO.File]::AppendAllText($LogFile, ("{0} {1}`n" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m), $utf8) } catch {}
  }
}

if(-not $TdsScript){ $TdsScript = if($env:NUVO_ERP_TDS_SCRIPT){ $env:NUVO_ERP_TDS_SCRIPT } else { "$PSScriptRoot\_extract\erp-tds.ps1" } }
if(-not (Test-Path -LiteralPath $TdsScript)){
  $msg = 'missing TDS helper script: ' + $TdsScript
  Log ('startup error: ' + $msg)
  throw $msg
}
. $TdsScript
if(-not $Server){ $Server = '192.168.1.3' }
if(-not $LoginBlob){ $LoginBlob = if($env:NUVO_ERP_LOGIN_BLOB){ $env:NUVO_ERP_LOGIN_BLOB } else { 'D:\work\sksoft-erp\mitm2_c2s.bin' } }
if(-not (Test-Path -LiteralPath $LoginBlob)){
  $msg = 'missing login blob: ' + $LoginBlob
  Log ('startup error: ' + $msg)
  throw $msg
}

# P0-1: database whitelist matching erp.ps1 (prevents USE [$db] SQL injection on sa channel)
$script:AllowedDbs = @('newnuvo','nuvo','maixu','hangka','skdz','nuvo190927','iqc','iqc-1','master','tempdb','model','msdb','pubs','Northwind')
function Test-DbName([string]$name){
  if(-not $name -or $script:AllowedDbs -notcontains $name){
    throw ('unknown database: ' + $name)
  }
}

function Open-Erp([string]$db){
  Test-DbName $db
  $raw = [System.IO.File]::ReadAllBytes($LoginBlob)
  $login = New-Object byte[] 588
  [Array]::Copy($raw, 0, $login, 0, 588)
  $pipePath = '\' + '\' + $Server + '\pipe\sql\query'
  $h = [ERPc]::CreateFile($pipePath, [uint32]3221225472, 0, [IntPtr]::Zero, 3, 0, [IntPtr]::Zero)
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
  $cred = New-Object ERPc+SecHandle; $ctx = New-Object ERPc+SecHandle; $ts = New-Object ERPc+TimeStamp
  $rc = [ERPc]::AcquireCredentialsHandleW($null, 'NTLM', 2, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [IntPtr]::Zero, [ref]$cred, [ref]$ts)
  if($rc -lt 0){ throw 'AcquireCredentials failed' }
  $t1 = [ERPc]::MakeToken([ref]$cred, [ref]$ctx, $null, 'SQLServer'); Send-Packet $h 0x11 $t1 4
  $r2 = Read-Once $h 2500
  if($r2.Length -gt 11 -and $r2[8] -eq 0xED){
    $tl = [int]$r2[9] + ([int]$r2[10] * 256)
    $ntlm2 = New-Object byte[] $tl
    [Array]::Copy($r2, 11, $ntlm2, 0, $tl)
    $t3 = [ERPc]::MakeToken([ref]$cred, [ref]$ctx, $ntlm2, 'SQLServer'); Send-Packet $h 0x11 $t3 5
  }
  $r3 = Read-Once $h 3000
  $ack = [System.Text.Encoding]::GetEncoding(936).GetString($r3)
  if($ack -notmatch 'Microsoft SQL Server'){ throw 'login not acknowledged' }
  if($db){
    $u = [System.Text.Encoding]::GetEncoding(936).GetBytes('USE [' + $db + ']' + [char]0)
    Send-Packet $h 0x01 $u 1
    $ru = Read-TillQuiet $h 300 3000
    if($ru.Length -gt 0 -and ($ru[0] -eq 0xAA -or $ru[0] -eq 0xAB)){ throw ('USE ' + $db + ' failed') }
  }
  return $h
}

function Read-TillEom($h, [int]$capMs){
  $script:SawEom = $false
  # exits as soon as a packet with the EOM status bit (0x01) arrives; Read-TillQuiet would wait 1500ms of silence.
  $buf = New-Object byte[] 65536
  $raw = New-Object System.IO.MemoryStream
  $ms = New-Object System.IO.MemoryStream
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $eom = $false
  while($sw.ElapsedMilliseconds -lt $capMs -and -not $eom){
    $avail = [uint32]0
    if([ERPc]::PeekNamedPipe($h, $null, 0, [ref]([uint32]0), [ref]$avail, [ref]([uint32]0)) -and $avail -gt 0){
      $r = [uint32]0
      if([ERPc]::ReadFile($h, $buf, [uint32][Math]::Min($avail, 65536), [ref]$r, [IntPtr]::Zero) -and $r -gt 0){ $raw.Write($buf, 0, $r) } else { break }
      $b = $raw.ToArray(); $pos = 0
      $ms.SetLength(0)
      while($pos + 8 -le $b.Length){
        $len = ([int]$b[$pos+2]*256) + [int]$b[$pos+3]
        if($len -lt 8 -or $pos + $len -gt $b.Length){ break }
        $ms.Write($b, $pos+8, $len-8)
        if($b[$pos+1] -band 0x01){ $eom = $true }
        $pos += $len
      }
    } else { Start-Sleep -Milliseconds 5 }
  }
  $script:SawEom = $eom
  return $ms.ToArray()
}

function Q($h, [string]$sql, [int]$maxRows){
  $script:SawSqlError = $false; $script:LastSqlError = ''
  $q = [System.Text.Encoding]::GetEncoding(936).GetBytes($sql + [char]0)
  Send-Packet $h 0x01 $q 2
  $r4 = Read-TillEom $h 30000
  if(-not $script:SawEom){ throw 'response not complete (timeout) - connection reset' }   # 未收到 EOM 就超时：连接已错位，交由上层关闭重连，绝不把上一句的结果当成本句返回
  if($r4.Length -eq 0){ $script:SawSqlError = $true; $script:LastSqlError = 'empty response'; return }
  $res = Show-Result $r4 $maxRows
  return ,[string[]]($res.ToArray())
}

# P0-2: literal- & comment-aware read-only SQL guard (aligned with erp.ps1 v5.1, allows multiline SELECT/WITH and non-password xt_yh lookups)
function Get-SqlSafeText([string]$s){
  $sb = New-Object System.Text.StringBuilder
  $i = 0; $n = $s.Length
  while($i -lt $n){
    $c = $s[$i]
    if($c -eq "'"){
      $q = $c; $i++
      while($i -lt $n){
        if($s[$i] -eq $q){ if($i + 1 -lt $n -and $s[$i + 1] -eq $q){ $i += 2; continue }; $i++; break }
        $i++
      }
      [void]$sb.Append('?'); continue
    }
    if($c -eq '-' -and $i + 1 -lt $n -and $s[$i + 1] -eq '-'){ while($i -lt $n -and $s[$i] -ne "`n"){ $i++ }; continue }
    if($c -eq '/' -and $i + 1 -lt $n -and $s[$i + 1] -eq '*'){
      $j = $s.IndexOf('*/', $i + 2); if($j -lt 0){ $i = $n } else { $i = $j + 2 }
      [void]$sb.Append(' '); continue
    }
    [void]$sb.Append($c); $i++
  }
  return $sb.ToString()
}

function Find-DepthZeroKeyword([string]$safe, [string[]]$keywords, [string[]]$allowedAfter){
  $depth = 0; $first = $true; $prev = ''
  foreach($m in [regex]::Matches($safe, "[A-Za-z_@][A-Za-z0-9_@]*|\?|\(|\)|;")){
    $t = $m.Value
    if($t -eq '('){ $depth++; continue }
    if($t -eq ')'){ $depth--; $prev = ')'; continue }
    if($t -eq ';'){ $first = $true; $prev = ''; continue }
    if($t -eq '?'){ $first = $false; $prev = '?'; continue }
    $u = $t.ToUpper()
    if($depth -eq 0 -and ($keywords -contains $u) -and -not ($first -or ($u -eq 'SELECT' -and ($allowedAfter -contains $prev)))){ return $u }
    $first = $false; $prev = $u
  }
  return ''
}

$script:SqlBlacklist = '\b(INTO|INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|TRUNCATE|EXEC|EXECUTE|GRANT|REVOKE|DENY|BACKUP|RESTORE|LOAD|BULK|SHUTDOWN|KILL|DBCC|WAITFOR|RECONFIGURE|CHECKPOINT|WRITETEXT|READTEXT|UPDATETEXT|OPENROWSET|OPENQUERY|OPENDATASOURCE)\b|\b(XP_|SP_)'
$script:SqlSecretPattern = '\b(YHMM|SYSXLOGINS|SYSLOGINS)\b'
$script:SecondStmtKeywords = @('SELECT','INSERT','UPDATE','DELETE','MERGE','TRUNCATE','EXEC','EXECUTE','DROP','ALTER','CREATE','GRANT','REVOKE','DENY','BACKUP','RESTORE','LOAD','BULK','SHUTDOWN','KILL','DBCC','USE','SET','DECLARE','RAISERROR','PRINT','RETURN','IF','WHILE','BEGIN','ROLLBACK','COMMIT','WAITFOR','RECONFIGURE','CHECKPOINT','GO','INTO')

function Test-ReadOnlySql([string]$sql){
  if(-not $sql){ return 'empty sql' }
  $safe = Get-SqlSafeText $sql
  $s = ($safe -replace '\s+', ' ').Trim()
  if(-not $s){ return 'empty sql' }
  if($s -match ';'){ return 'batch separator ; not allowed' }
  if($s -notmatch '(?i)^(SELECT|WITH)\b'){ return 'only SELECT is allowed' }
  $u = $s.ToUpper()
  if($u -match $script:SqlBlacklist){ return 'write/ddl/admin keyword not allowed' }
  if($u -match $script:SqlSecretPattern){ return 'password column/table not readable' }
  # Allow explicit non-password xt_yh columns (e.g. yhbh/yhmc used by smt_ops & perm_flow), block wildcard SELECT * on xt_yh.
  if($u -match '\bXT_YH\b' -and (($u -replace 'COUNT\s*\(\s*\*\s*\)', '') -match '\*')){
    return 'wildcard select on xt_yh not allowed'
  }
  $allowedAfter = if($u -match '^WITH\b'){ @('UNION','ALL',')') } else { @('UNION','ALL') }
  $kw = Find-DepthZeroKeyword $safe $script:SecondStmtKeywords $allowedAfter
  if($kw){ return ('hidden second statement rejected: ' + $kw) }
  return ''
}

$handles = @{}

# ---- permissions: one load per (db, user) kept for 10 minutes; a query is granted if any of its menu codes is allowed ----
$permCache = @{}
function Q-Retry($db, [string]$sql, [int]$maxRows){
  # 连接错位/超时时 Q 会抛异常：关掉重建再跑一次，权限判断不会因为半截响应变成「没账号」
  foreach($attempt in 1..2){
    try {
      if(-not $handles.ContainsKey($db)){ $handles[$db] = Open-Erp $db }
      return ,[string[]](Q $handles[$db] $sql $maxRows)
    } catch {
      if($handles.ContainsKey($db)){ try { [ERPc]::CloseHandle($handles[$db]) | Out-Null } catch {}; $handles.Remove($db) }
      Log ("perm-read retry " + $db + ": " + $_.Exception.Message)
      if($attempt -ge 2){ throw }
    }
  }
}
function Get-PermSet([string]$db, [string]$bh){
  Test-DbName $db
  $key = $db + '|' + $bh
  $e = $permCache[$key]
  if($e -and ((Get-Date) - $e.loaded).TotalSeconds -lt 600){ return $e }
  $bhe = $bh.Replace("'", "''")
  $set = New-Object 'System.Collections.Generic.HashSet[string]'
  $noacct = $false
  $lines = Q-Retry $db ("SELECT cdbh FROM xt_yhqx WHERE bh = '" + $bhe + "' AND qx = 1 AND ks = 1 AND LEN(cdbh) = 6") 5000
  $errs = @($lines | Where-Object { $_ -like '[[]err*' })
  if($errs.Count -gt 0){
    # Never cache transient SQL errors as noacct=true for 10 minutes.
    throw ('perm query error: ' + ($errs -join ' '))
  }
  $rows = @($lines | Where-Object { $_ -ne '' } | Select-Object -Skip 1)
  if($rows.Count -eq 0){
    $l2Lines = Q-Retry $db ("SELECT COUNT(*) AS n FROM xt_yhqx WHERE bh = '" + $bhe + "'") 1
    $l2Errs = @($l2Lines | Where-Object { $_ -like '[[]err*' })
    if($l2Errs.Count -gt 0){ throw ('perm count error: ' + ($l2Errs -join ' ')) }
    $l2 = @($l2Lines | Where-Object { $_ -ne '' -and $_ -notlike '[[]err*' })
    $noacct = ($l2.Count -lt 2) -or ([int]($l2[1].Split("`t")[0]) -eq 0)
  }
  foreach($r in $rows){ [void]$set.Add($r.Trim()) }
  $e = @{ set = $set; noacct = $noacct; loaded = (Get-Date) }
  $permCache[$key] = $e
  return $e
}

function Run-Jobs($jobs){
  $out = New-Object System.Collections.ArrayList
  foreach($j in $jobs){
    $id = [string]$j.id; $db = [string]$j.db; $sql = [string]$j.sql
    if($j.PSObject.Properties['perm']){
      $sw0 = [Diagnostics.Stopwatch]::StartNew()
      $allowed = $false; $noacct = $false; $permOk = $true; $permErr = ''
      try {
        $e = Get-PermSet $db ([string]$j.perm.bh)
        $noacct = $e.noacct
        foreach($c in @($j.perm.cdbh)){ if($e.set.Contains(([string]$c).Trim())){ $allowed = $true } }
      } catch {
        $permOk = $false; $allowed = $false; $noacct = $false
        $permErr = ($_.Exception.Message -replace "[\r\n\t]", ' ')
        Log ("perm check failed: " + $permErr)
      }
      [void]$out.Add([ordered]@{ id = $id; db = $db; ms = [int]$sw0.ElapsedMilliseconds; ok = $permOk; allowed = $allowed; noacct = $noacct; n = 0; cols = @(); rows = @(); error = $permErr })
      continue
    }
    $mr = if($j.max_rows){ [int]$j.max_rows } else { 200 }
    $ms = 0; $ok = $false; $err = ''; $n = 0; $cols = @(); $rows = New-Object System.Collections.ArrayList
    $bad = ''
    try { Test-DbName $db } catch { $bad = $_.Exception.Message }
    if(-not $bad){ $bad = Test-ReadOnlySql $sql }
    if($bad){ $err = 'rejected: ' + $bad }
    else {
      foreach($attempt in 1..2){
        try {
          if(-not $handles.ContainsKey($db)){ $handles[$db] = Open-Erp $db }
          $h = $handles[$db]
          $sw = [Diagnostics.Stopwatch]::StartNew()
          $lines = [string[]](Q $h $sql $mr)
          $ms = [int]$sw.ElapsedMilliseconds
          $errs = @($lines | Where-Object { $_ -like '[[]err*' })
          if($errs.Count -gt 0){ $err = ($errs -join ' ') } elseif($script:SawSqlError){ $err = $script:LastSqlError }
          $body = @($lines | Where-Object { $_ -ne '' -and $_ -notlike '[[]err*' })
          $hasTrunc = $false
          if($err -eq ''){
            if($body.Count -gt 0){
              $cols = [string[]]($body[0].Split("`t"))
              $rawData = @($body | Select-Object -Skip 1)
              $hasTrunc = (@($rawData | Where-Object { $_ -eq '...[truncated]' })).Count -gt 0
              $data = @($rawData | Where-Object { $_ -ne '...[truncated]' })
              $n = $data.Count
              foreach($r in ($data | Select-Object -First $mr)){ [void]$rows.Add([string[]]($r.Split("`t"))) }
            }
            $ok = $true
          }
          break
        } catch {
          $err = $_.Exception.Message
          if($handles.ContainsKey($db)){ try { [ERPc]::CloseHandle($handles[$db]) | Out-Null } catch {}; $handles.Remove($db) }
          Log ("reopen " + $db + ": " + $err)
        }
      }
    }
    $err = ($err -replace "[\r\n\t]", ' ')
    [void]$out.Add([ordered]@{ id = $id; db = $db; ms = $ms; ok = $ok; n = $n; truncated = $hasTrunc; cols = $cols; rows = @($rows.ToArray()); error = $err })
  }
  return ,$out
}

function New-PipeSecurity {
  $sec = New-Object System.IO.Pipes.PipeSecurity
  $rights = [System.IO.Pipes.PipeAccessRights]::FullControl
  $allow = [System.Security.AccessControl.AccessControlType]::Allow
  try {
    $curSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    if($curSid){ $sec.AddAccessRule((New-Object System.IO.Pipes.PipeAccessRule($curSid, $rights, $allow))) }
  } catch {}
  $sec.AddAccessRule((New-Object System.IO.Pipes.PipeAccessRule((New-Object System.Security.Principal.SecurityIdentifier('S-1-5-18')), $rights, $allow)))
  $sec.AddAccessRule((New-Object System.IO.Pipes.PipeAccessRule((New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-544')), $rights, $allow)))
  return $sec
}

Log ("erp_exec start pipe=" + $PipeName + " server=" + $Server)
Write-Host ("erp-exec listening on \\.\pipe\" + $PipeName)
# The next pipe instance is already listening while the current request is served, so a client never races us.
$script:PipeSec = New-PipeSecurity
function New-Instance {
  return (New-Object System.IO.Pipes.NamedPipeServerStream(
    $PipeName,
    [System.IO.Pipes.PipeDirection]::InOut,
    4,
    [System.IO.Pipes.PipeTransmissionMode]::Byte,
    [System.IO.Pipes.PipeOptions]::Asynchronous,
    4096,
    4096,
    $script:PipeSec
  ))
}
function Start-NextPipe {
  $p = New-Instance
  try {
    $a = $p.BeginWaitForConnection($null, $null)
    return @{ pipe = $p; async = $a }
  } catch {
    try { $p.Dispose() } catch {}
    throw
  }
}
try {
  $pending = Start-NextPipe
} catch {
  Log ("pipe startup error: " + $_.Exception.Message)
  throw
}
while($true){
  $pipe = $null; $reader = $null; $writer = $null
  try {
    $pipe = $pending.pipe
    $async = $pending.async
    # Disarm $pending before EndWaitForConnection so any pipe error never re-waits on a disposed instance.
    $pending = $null
    $pipe.EndWaitForConnection($async)
    # Pre-arm the next listener best-effort: if instances are momentarily saturated, still serve this connected client
    # and rearm in finally once $pipe is disposed.
    try {
      $pending = Start-NextPipe
    } catch {
      Log ("pipe pre-arm error: " + $_.Exception.Message)
    }
    $reader = New-Object System.IO.StreamReader($pipe, $utf8, $false, 1024, $true)
    $writer = New-Object System.IO.StreamWriter($pipe, $utf8, 1024, $true); $writer.AutoFlush = $true
    $line = $reader.ReadLine()
    if(-not $line){ continue }
    try {
      $req = $line | ConvertFrom-Json
      if($req.PSObject.Properties['ping'] -and $req.ping){ $writer.WriteLine('{"id":"pong","results":[]}'); continue }
      if($req.PSObject.Properties['flush'] -and $req.flush){ $permCache.Clear(); $writer.WriteLine('{"id":"flush","results":[]}'); continue }   # 权限变更后清缓存
      $res = Run-Jobs @($req.jobs)
      $resp = [ordered]@{ id = [string]$req.id; results = $res }
      $writer.WriteLine((ConvertTo-Json -InputObject $resp -Depth 8 -Compress))
      Log ("req " + $req.id + " jobs=" + @($req.jobs).Count + " " + (($res | ForEach-Object { $_.id + ':' + $_.ms + 'ms' + $(if($_.ok){''}else{'!'}) }) -join ' '))
    } catch {
      try { $writer.WriteLine((ConvertTo-Json -InputObject ([ordered]@{ id = 'error'; results = @(); error = ($_.Exception.Message -replace "[\r\n\t]", ' ') }) -Compress)) } catch {}
    }
  } catch {
    Log ("pipe error: " + $_.Exception.Message)
    Start-Sleep -Milliseconds 200
  } finally {
    if($writer){ try { $writer.Dispose() } catch {} }
    if($reader){ try { $reader.Dispose() } catch {} }
    if($pipe){ try { $pipe.Dispose() } catch {} }
    while($null -eq $pending){
      try {
        $pending = Start-NextPipe
      } catch {
        Log ("pipe rearm error: " + $_.Exception.Message)
        Start-Sleep -Milliseconds 500
      }
    }
  }
}
