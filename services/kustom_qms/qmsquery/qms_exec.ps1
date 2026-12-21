#requires -Version 5.1
<#
  qms_exec.ps1 - read-only SQL executor for the KUSTOM QMS (kustomsql @ ZLGL).
  Input : -Job  job.json   = [ { "id": "name", "sql": "SELECT ..." }, ... ]
  Output: -Out  out.json   = [ { "id","ok","ms","cols":[..],"rows":[[..],..],"n","truncated" } | { "id","ok":false,"ms","error" } ]
  Only single SELECT / WITH statements run; anything else is refused by the guard below.
  Credentials: qms-db.json next to the parent folder (DPAPI-encrypted pwd, current Windows user).
  Fallback when the config is missing: parse Module1.bas of the installed QMS client (never prints the password).
#>
param(
  [string]$Job,
  [string]$Out,
  [int]$MaxRows = 20000,
  [int]$Timeout = 120,
  [string]$Config,
  [switch]$WriteConfig,
  [string]$Source = 'D:\N-质量管理B版\Module1.bas'
)

$ErrorActionPreference = 'Stop'
if (-not $Config) {
  if ($env:NUVO_QMS_DB_CONFIG) { $Config = $env:NUVO_QMS_DB_CONFIG }
  elseif ($env:NUVO_QMS_ROOT) { $Config = Join-Path $env:NUVO_QMS_ROOT 'qms-db.json' }
  else { $Config = Join-Path (Split-Path $PSScriptRoot -Parent) 'qms-db.json' }
}

function Get-ConnPartsFromSource {
  param([string]$Path)
  $lines = [IO.File]::ReadAllLines($Path, [Text.Encoding]::GetEncoding(936))
  foreach ($l in $lines) {
    if ($l -match '^CNNN\.Open "Driver=\{SQL Server\};Server=([^;]+);User ID=([^;]+);Database=([^;]+);Password=([^;"]+)"') {
      return @{ server = $Matches[1]; user = $Matches[2]; database = $Matches[3]; pwd = $Matches[4] }
    }
  }
  throw "connection string not found in $Path"
}

function Get-ConnString {
  if (Test-Path $Config) {
    $c = [IO.File]::ReadAllText($Config, [Text.Encoding]::UTF8) | ConvertFrom-Json
    $sec = ConvertTo-SecureString $c.pwd_secure
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try { $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    $srv = $c.server; $db = $c.database; $uid = $c.user
  } else {
    $p = Get-ConnPartsFromSource $Source
    $srv = $p.server; $db = $p.database; $uid = $p.user; $plain = $p.pwd
  }
  return "Server=$srv;Database=$db;User ID=$uid;Password=$plain;Connect Timeout=8;Encrypt=False;TrustServerCertificate=True;Application Name=qms-query"
}

if ($WriteConfig) {
  $p = Get-ConnPartsFromSource $Source
  $sec = ConvertTo-SecureString $p.pwd -AsPlainText -Force
  $obj = [ordered]@{
    _doc     = 'KUSTOM QMS (N质量管理系统) database login; pwd_secure is DPAPI-encrypted for the Windows user that ran -WriteConfig'
    server   = $p.server
    database = $p.database
    user     = $p.user
    pwd_secure = ConvertFrom-SecureString $sec
  }
  [IO.File]::WriteAllText($Config, ($obj | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding $true))
  Write-Output "config written: $Config (server=$($p.server) db=$($p.database) user=$($p.user))"
  exit 0
}

if (-not $Job -or -not $Out) { Write-Error 'usage: qms_exec.ps1 -Job job.json -Out out.json'; exit 1 }

$conn = New-Object System.Data.SqlClient.SqlConnection (Get-ConnString)
$conn.Open()
$results = New-Object System.Collections.ArrayList
try {
  $jobs = [IO.File]::ReadAllText($Job, [Text.Encoding]::UTF8) | ConvertFrom-Json
  foreach ($j in @($jobs)) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $res = [ordered]@{ id = [string]$j.id; ok = $false }
    try {
      $sql = [string]$j.sql
      # Strip string literals and comments before applying read-only SQL guards so legitimate values
      # (e.g. SKU 'SP_100' or keyword '10uF;50V' / 'DROP') are never false-positived.
      $sqlCheck = [regex]::Replace($sql, "N?'(?:''|[^'])*'", "''")
      $sqlCheck = [regex]::Replace($sqlCheck, "(?s)/\*.*?\*/", " ")
      $sqlCheck = [regex]::Replace($sqlCheck, "--[^\r\n]*", " ")
      if (
        $sqlCheck -notmatch '^\s*(SELECT|WITH)\b' -or
        $sqlCheck -match ';\s*\S' -or
        $sqlCheck -match '(?i)\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|MERGE|CREATE|GRANT|REVOKE|DENY|EXEC|EXECUTE|INTO|OPENROWSET|OPENQUERY|OPENDATASOURCE|SHUTDOWN|BACKUP|RESTORE|DBCC|KILL|WRITETEXT|UPDATETEXT|BULK|RECONFIGURE|WAITFOR|DISABLE|ENABLE|SETUSER|REVERT|CHECKPOINT|PWD|xp_\w+|sp_\w+)\b'
      ) {
        throw 'read-only guard: only a single SELECT statement is allowed'
      }
      $cmd = $conn.CreateCommand()
      $cmd.CommandText = $sql
      $cmd.CommandTimeout = $Timeout
      $r = $cmd.ExecuteReader()
      $cols = @()
      # (reader is closed in the finally below; an error mid-read must not block the next job)
      for ($i = 0; $i -lt $r.FieldCount; $i++) { $cols += $r.GetName($i) }
      $rows = New-Object System.Collections.ArrayList
      $trunc = $false
      while ($r.Read()) {
        if ($rows.Count -ge $MaxRows) {
          $trunc = $true
          try { $cmd.Cancel() } catch {}
          break
        }
        $vals = New-Object object[] $r.FieldCount
        for ($i = 0; $i -lt $r.FieldCount; $i++) {
          $v = $r.GetValue($i)
          if ($v -is [DBNull]) { $vals[$i] = $null }
          elseif ($v -is [DateTime]) { $vals[$i] = $v.ToString('yyyy-MM-dd HH:mm:ss') }
          elseif ($v -is [byte[]]) { $vals[$i] = [Convert]::ToBase64String($v) }
          else { $vals[$i] = $v }
        }
        [void]$rows.Add($vals)
      }
      $res.cols = $cols
      $res.rows = $rows
      $res.n = $rows.Count
      $res.truncated = $trunc
      $res.ok = $true
    } catch {
      $res.error = ("$($_.Exception.Message)" -replace '[\r\n\t]+', ' ')
    } finally {
      # one failed statement must not leave a reader open (that would fail every later job with "已有打开的 DataReader")
      if ($r) { try { $r.Close() } catch {} }
      if ($cmd) { $cmd.Dispose() }
    }
    $sw.Stop()
    $res.ms = [int]$sw.ElapsedMilliseconds
    [void]$results.Add($res)
  }
} finally {
  $conn.Close()
}
$json = ConvertTo-Json -InputObject $results -Depth 8 -Compress
[IO.File]::WriteAllText($Out, $json, (New-Object Text.UTF8Encoding $false))
