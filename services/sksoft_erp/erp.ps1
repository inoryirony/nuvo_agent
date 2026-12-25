<#
.SYNOPSIS
  SKSoft ERP CLI v5.1 - agent-facing command router (SQL Server 2000 @ \\192.168.1.3 named pipe)
.DESCRIPTION
  Transport: named pipe + TDS4.2; auth: replayed sa LOGINREC + Windows SSPI (NTLM).
  Application login: xt_yh credential check -> session json (operator identity).
  Write layer: permit checked LIVE against xt_yhqx on every write command (session
  cache is display-only), XACT_ABORT transactions with in-transaction state guards
  (@@ROWCOUNT checks, no silent 0-row updates), stock ledger posted the way the PB
  client does it - ONE statement keyed on (item_no, warehouse), line amount, ledger
  row created when missing, multi-row items refused; audit limited to events whose
  native audit is a pure ledger posting (reference-free docs only); failed writes
  leave a FAILED xt_rz audit row, DRY-RUN default, -Commit applies and needs -Note
  (approval trail in write-log.jsonl), exec locked to interactive maintenance.
  v5 (2026-11-26) = native parity: conventions verified against kcgl_w.pbd audit
  windows + 2026 native documents (see ERP-CLI.md "native parity").
  v5.1 (2026-11-26, 3rd adversarial audit) = one SQL statement per guard fragment
  (a statement NOT followed by ; or a newline is rejected, so no second statement
  can hide behind a first SELECT); xt_yh / yhmm (plaintext operator passwords)
  unreadable by query/table/exec; passwords never on a command line (ERP_PASS or
  -FromStore) and never echoed; login refuses the protected operator (mll); the
  session file name must match the logged-in operator; UPDATE/DELETE need WHERE;
  xt_rz is never written by commands; transport-level keyword check on every batch.
  v4 hardening (2nd adversarial audit): -Database whitelist; SQL statements split
  on ; AND newlines after comment stripping (read + write guards share the
  tokenizer); SELECT INTO / SHUTDOWN / KILL / DBCC ... blacklisted everywhere;
  issue-audit stock decrement is an atomic conditional UPDATE (TOCTOU-proof);
  writes bound to the session db; success/failure decided by the server error
  token, never by printed text; session/identity/login-blob files ACL-restricted
  to this user; protected-operator list covers passwd/del/grant/revoke.
.EXAMPLE
  .\erp.ps1 login -User ckzw -FromStore -Database newnuvo -SessionFile sessions/erp-ckzw-newnuvo.json
  .\erp.ps1 whoami
  .\erp.ps1 query -Sql "SELECT COUNT(*) FROM xt_rz"
  .\erp.ps1 stock-new -Event 1001 -Warehouse 01 -PoNo 2026003048 -Items "ITEM:100:1.05:3-B01" -Commit -Note "approved by ckzw: PO receipt"
  .\erp.ps1 stock-audit s202605370 -Commit -Note "approved by zhaoly: shop return posted"
#>
param(
  [Parameter(Position=0)][string]$Command = 'help',
  [Parameter(Position=1)][string]$Target = '',
  [string]$User, [string]$Pass, [string]$Database,
  [string]$Sql, [string]$Where, [int]$Top = 20, [string]$Like,
  [string]$Name, [string]$Item, [string]$Module, [int]$Days = 0,
  [switch]$Json, [switch]$Leaf, [switch]$All, [switch]$NoHeader, [switch]$AllowNegative,
  [string]$Server = '192.168.1.3',
  [string]$SessionFile = '', [string]$LoginBlob = '',
  # write-layer params
  [string]$Cdbh, [string]$Items, [string]$ItemsFile = '', [string]$Client, [string]$Event, [string]$Warehouse,
  [double]$Amount = 0, [double]$Price = 0, [string]$Spec, [string]$Unit,
  [string]$Sub, [string]$NewPass, [string]$Status, [switch]$Commit,
  [string]$PoNo, [string]$DjNo, [string]$DeptNo, [string]$ByMan, [string]$Location,
  [string]$MoneyCode, [double]$TaxRate = -1, [string]$StockMan,
  [string]$DeliveryDate, [string]$Type, [string]$Area,
  [switch]$SaveIdentity,
  # v5.1: login -User <bh> -FromStore  reads the operator password inside erp.ps1 (never on a command line)
  [switch]$FromStore,
  # v5: who approved a real write and why - mandatory with -Commit, kept in write-log.jsonl
  [string]$Note = '',
  [string]$Remark = '',
  [switch]$AllowOver,
  [switch]$AllowLocMismatch,
  [string]$PlanJsonB64 = '',
  [string]$PlanFile = '',
  [string]$PoJsonB64 = '',
  [string]$SmtJsonB64 = '',
  [string]$MrpJsonB64 = '',
  [string]$CgPlanJsonB64 = ''
)
$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
# v5: was the session named by the caller? the host default session (identity auto-login = mll)
# is query-only for write commands - see Invoke-ErpWrite
$script:SessionExplicit = [bool]$SessionFile
$script:TxPlanOp = ''
$script:TxPlanPermFlowGrantAllowed = $false
if(-not $SessionFile){ $SessionFile = Join-Path $scriptDir '.erp-session.json' }
if(-not $LoginBlob){ $LoginBlob = Join-Path $scriptDir 'mitm2_c2s.bin' }
# operators that user-passwd / user-del / grant / revoke refuse to touch
# (set ERP_UNPROTECT=1 to override; extend via env ERP_PROTECTED=a;b;c)
$script:ProtectedOps = @('mll')
# v5.2: session files of these operators cannot be used by name (-SessionFile) unless the
# caller is the desktop ERP operator (ERP_DESKTOP=1) - the bot paths never set that variable.
# v5.3: one more trusted caller - the permission approval flow (erpquery/perm_flow.py) names the
# approver's session for its erp.ps1 grant calls and sets ERP_PERM_FLOW=1 on that child process
# only. The guard denies setting it (hard_limits.deny_env), and it lifts nothing but 'grant'.
$script:NoNameSessionOps = @('mll','agent001')
# v4: -Database / USE target whitelist (audit P0-1: the db name used to be pasted
# raw into 'USE [..]' - a ']' closed the bracket and any SQL followed)
$script:AllowedDbs = @('newnuvo','nuvo','maixu','hangka','skdz','nuvo190927','iqc','iqc-1','master','tempdb','model','msdb','pubs','Northwind')
function Test-DbName([string]$name){
  if($name -and $script:AllowedDbs -notcontains $name){ throw ('unknown database: ' + $name + ' (allowed: ' + ($script:AllowedDbs -join ' ') + ')') }
}
# v4: restrict session / identity / login-blob files to this user + SYSTEM +
# Administrators (audit P1-7: other local users could rewrite session bh -> impersonation)
function Protect-File([string]$path){
  if(Test-Path $path){
    $sid = $null
    try { $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value } catch { }
    $me = if($sid){ '*' + $sid + ':F' } else { $env:USERDOMAIN + '\' + $env:USERNAME + ':F' }
    try { icacls $path /inheritance:r /grant:r $me /grant:r '*S-1-5-18:F' /grant:r '*S-1-5-32-544:F' 2>$null | Out-Null } catch { }
  }
}
function Write-TextAtomic([string]$path, [string]$content, [switch]$Protect){
  $dir = Split-Path -Parent $path
  if($dir -and -not (Test-Path -LiteralPath $dir)){ [void][System.IO.Directory]::CreateDirectory($dir) }
  $tmp = $path + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
  try {
    [System.IO.File]::WriteAllText($tmp, $content, (New-Object System.Text.UTF8Encoding $false))
    if($Protect){ Protect-File $tmp }
    if(Test-Path -LiteralPath $path){
      [System.IO.File]::Replace($tmp, $path, [NullString]::Value)
    } else {
      [System.IO.File]::Move($tmp, $path)
    }
    if($Protect){ Protect-File $path }
  } catch {
    if(Test-Path -LiteralPath $tmp){ Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
    throw
  }
}
function Test-Cp936Field([string]$name, [string]$val, [int]$maxBytes){
  if(-not $val){ return }
  $gbk = [System.Text.Encoding]::GetEncoding(936)
  $bytes = $gbk.GetBytes($val)
  if($gbk.GetString($bytes) -ne $val){
    Write-Host ('[reject] ' + $name + ' contains characters not representable in CP936/GBK')
    exit 1
  }
  if($maxBytes -gt 0 -and $bytes.Length -gt $maxBytes){
    Write-Host ('[reject] ' + $name + ' exceeds ' + $maxBytes + ' GBK bytes (got ' + $bytes.Length + ')')
    exit 1
  }
}
function Truncate-Cp936([string]$val, [int]$maxBytes){
  if(-not $val -or $maxBytes -le 0){ return '' }
  $gbk = [System.Text.Encoding]::GetEncoding(936)
  if($gbk.GetByteCount($val) -le $maxBytes){ return $val }
  $sb = New-Object System.Text.StringBuilder
  $used = 0
  foreach($ch in $val.ToCharArray()){
    $cb = $gbk.GetByteCount([string]$ch)
    if($used + $cb -gt $maxBytes){ break }
    [void]$sb.Append($ch)
    $used += $cb
  }
  return $sb.ToString()
}
function Test-ProtectedTarget([string]$bh){
  $list = @($script:ProtectedOps)
  if($env:ERP_PROTECTED){ $list += @(($env:ERP_PROTECTED -split '[;,]') | ForEach-Object { $_.Trim() }) }
  if(($list -contains $bh) -and -not $env:ERP_UNPROTECT){ Write-Host ('[reject] refusing protected operator ' + $bh); exit 1 }
}

# ============ session ============
function Get-Session([switch]$Silent){
  if(Test-Path $SessionFile){
    try{
      $s = Get-Content $SessionFile -Raw -Encoding UTF8 | ConvertFrom-Json
      # v5.2: a protected operator's session file handed out by name is the admin identity -
      # only the desktop ERP operator may do that; bot shells cannot set ERP_DESKTOP.
      # v5.3: ...or the approval flow (perm_flow.py -> ERP_PERM_FLOW=1), for the grant verb only
      $byPermFlow = ($env:ERP_PERM_FLOW -eq '1' -and ($Command -eq 'grant' -or ($Command -eq 'tx-plan' -and $script:TxPlanPermFlowGrantAllowed)))
      if($script:SessionExplicit -and $s.bh -and ($script:NoNameSessionOps -contains $s.bh) -and $env:ERP_DESKTOP -ne '1' -and -not $byPermFlow){ if(-not $Silent){ Write-Host ('[reject] session file of protected operator ' + $s.bh + ' cannot be used by name outside the desktop ERP') }; return $null }
      if((Get-Date) -gt [DateTime]$s.expires){ if(-not $Silent){ Write-Host '[session expired - login again]' }; return $null }
      return $s
    } catch { return $null }
  }
  return $null
}
function Require-Session {
  $s = Get-Session -Silent
  if(-not $s){ Write-Host '[no session - run: .\erp.ps1 login -User <bh> -FromStore -Database newnuvo -SessionFile sessions/erp-<bh>-newnuvo.json]'; exit 1 }
  return $s
}
# Permit check queries xt_yhqx LIVE (a revoked operator is denied immediately even
# with a still-valid session file - session perms cache is display-only).
function Test-Permit([string]$cdbh){
  $s = Require-Session
  # v4: permit is checked in the SESSION db (audit P1-5: it used to follow
  # -Database, so an operator admin on another company db could pass checks here)
  $rows = Invoke-ErpQuery ('SELECT CAST(COUNT(*) AS varchar) FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $s.bh) + ' AND cdbh=' + (SqlLit $cdbh) + ' AND qx=1 AND ks=1') $s.db 3
  $ok = @($rows | Where-Object { $_ -match '^\d+$' })
  if($ok.Count -gt 0 -and [int]$ok[0] -ge 1){ return }
  Write-Host ('[denied] operator ' + $s.bh + ' lacks menu ' + $cdbh + ' (live check)'); exit 3
}

# ============ read-only guard (v4) + v5.1 literal-aware SQL safety checks ============
# Every batch is viewed through Get-SqlSafeText first: string literals become '?'
# and comments vanish, so nothing inside quotes can look like a keyword and no
# comment trick can hide one. Statements are split on ';' AND newlines (audit
# P0-3: a backtick-n smuggled a second statement past the ';' split).
# v5.1: T-SQL needs NO separator between statements ("SELECT 1 UPDATE t SET x=1"
# is two statements) - a first-word-per-fragment check alone was bypassable, so
# Find-DepthZeroKeyword looks for a statement keyword glued behind the first one.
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
      $cDepth = 1; $i += 2
      while($i -lt $n -and $cDepth -gt 0){
        if($s[$i] -eq '/' -and $i + 1 -lt $n -and $s[$i + 1] -eq '*'){ $cDepth++; $i += 2; continue }
        if($s[$i] -eq '*' -and $i + 1 -lt $n -and $s[$i + 1] -eq '/'){ $cDepth--; $i += 2; continue }
        $i++
      }
      [void]$sb.Append(' '); continue
    }
    [void]$sb.Append($c); $i++
  }
  return $sb.ToString()
}
function Get-SqlStatements([string]$sql){
  $clean = Get-SqlSafeText $sql
  return @($clean -split '[;\r\n]+' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
}
function Split-SqlStatementsRaw([string]$sql){
  $stmts = New-Object System.Collections.Generic.List[string]
  $cur = New-Object System.Text.StringBuilder
  $i = 0; $n = $sql.Length
  while($i -lt $n){
    $c = $sql[$i]
    if($c -eq "'"){
      [void]$cur.Append($c); $i++
      while($i -lt $n){
        $ch = $sql[$i]; [void]$cur.Append($ch); $i++
        if($ch -eq "'"){
          if($i -lt $n -and $sql[$i] -eq "'"){ [void]$cur.Append($sql[$i]); $i++; continue }
          break
        }
      }
      continue
    }
    if($c -eq '-' -and $i + 1 -lt $n -and $sql[$i + 1] -eq '-'){
      while($i -lt $n -and $sql[$i] -ne "`n"){ [void]$cur.Append($sql[$i]); $i++ }
      continue
    }
    if($c -eq '/' -and $i + 1 -lt $n -and $s[$i + 1] -eq '*'){
      $startIdx = $i; $cDepth = 1; $i += 2
      while($i -lt $n -and $cDepth -gt 0){
        if($sql[$i] -eq '/' -and $i + 1 -lt $n -and $sql[$i + 1] -eq '*'){ $cDepth++; $i += 2; continue }
        if($sql[$i] -eq '*' -and $i + 1 -lt $n -and $sql[$i + 1] -eq '/'){ $cDepth--; $i += 2; continue }
        $i++
      }
      [void]$cur.Append($sql.Substring($startIdx, $i - $startIdx))
      continue
    }
    if($c -eq ';'){
      $part = $cur.ToString().Trim()
      if($part){ $stmts.Add($part) }
      $cur.Length = 0; $i++; continue
    }
    [void]$cur.Append($c); $i++
  }
  $tail = $cur.ToString().Trim()
  if($tail){ $stmts.Add($tail) }
  return ,$stmts.ToArray()
}
# Returns the first keyword from $keywords that sits at paren depth 0 (outside every
# subquery / expression bracket) but is NOT the first token of its statement and does
# not directly follow one of $allowedAfter (e.g. SELECT after UNION).
function Find-DepthZeroKeyword([string]$safe, [string[]]$keywords, [string[]]$allowedAfter){
  $depth = 0; $first = $true; $prev = ''
  foreach($m in [regex]::Matches($safe, "[A-Za-z_@][A-Za-z0-9_@]*|\?|\(|\)|;")){
    $t = $m.Value
    if($t -eq '('){ $depth++; continue }
    if($t -eq ')'){ $depth--; $prev = ')'; continue }   # INSERT t(cols) SELECT ... is one statement
    if($t -eq ';'){ $first = $true; $prev = ''; continue }
    if($t -eq '?'){ $first = $false; $prev = '?'; continue }
    $u = $t.ToUpper()
    if($depth -eq 0 -and ($keywords -contains $u) -and -not ($first -or ($u -eq 'SELECT' -and ($allowedAfter -contains $prev)))){ return $u }
    $first = $false; $prev = $u
  }
  return ''
}
$script:SqlBlacklist = '\b(INTO|INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|EXEC|EXECUTE|TRUNCATE|GRANT|REVOKE|DENY|BACKUP|RESTORE|LOAD|BULK|SHUTDOWN|KILL|DBCC|WAITFOR|RECONFIGURE|CHECKPOINT|WRITETEXT|READTEXT|UPDATETEXT|OPENROWSET|OPENQUERY|OPENDATASOURCE)\b|\b(XP_|SP_)'
# write-side blacklist: INSERT/UPDATE/DELETE are legitimate here (they are whitelist
# first-words; permissions go through grant/revoke = xt_yhqx rows, never GRANT/REVOKE
# statements); what must never appear is dynamic SQL (EXEC escapes every static
# check), DDL, statement-level permission changes, and system surface.
$script:WriteBlacklist = '\b(EXEC|EXECUTE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|DENY|BACKUP|RESTORE|LOAD|BULK|SHUTDOWN|KILL|DBCC|WAITFOR|RECONFIGURE|CHECKPOINT|WRITETEXT|READTEXT|UPDATETEXT|OPENROWSET|OPENQUERY|OPENDATASOURCE|SYSXLOGINS|SYSLOGINS)\b|\b(XP_|SP_)'
# v5.1: keywords that start a statement which may never appear behind the first one
$script:SecondStmtKeywords = @('SELECT','INSERT','UPDATE','DELETE','MERGE','TRUNCATE','EXEC','EXECUTE','DROP','ALTER','CREATE','GRANT','REVOKE','DENY','BACKUP','RESTORE','LOAD','BULK','SHUTDOWN','KILL','DBCC','USE','SET','DECLARE','RAISERROR','PRINT','RETURN','IF','WHILE','BEGIN','ROLLBACK','COMMIT','WAITFOR','RECONFIGURE','CHECKPOINT','GO','INTO')
# write side: control flow (IF/BEGIN/RAISERROR/ROLLBACK/RETURN, DECLARE/SET) is one
# transaction script by design; a second data statement is the thing to stop
$script:DmlKeywords = @('SELECT','INSERT','UPDATE','DELETE','MERGE','TRUNCATE','EXEC','EXECUTE','DROP','ALTER','CREATE','GRANT','REVOKE','DENY','BACKUP','RESTORE','LOAD','BULK','SHUTDOWN','KILL','DBCC','USE','WAITFOR')
# v5.1: operator table / password column - xt_yh stores every operator password in
# plaintext and the generic query path is open to all WeCom users; the bridge and
# login read it inside erp.ps1 only
$script:SqlSecretPattern = '\b(XT_YH|YHMM|SYSXLOGINS|SYSLOGINS)\b'
function Assert-ReadOnly([string]$sql){
  $stmts = @(Get-SqlStatements $sql)   # @(): single-statement return unwraps to String, and [0] on a String is a Char
  if($stmts.Count -ne 1){ throw 'read-only CLI: multi-statement (or hidden statement) rejected' }
  $u = $stmts[0].ToUpper()
  if($u -notmatch '^(SELECT|WITH)\b'){ throw 'read-only CLI: single SELECT only (db switch goes via -Database, not USE)' }
  if($u -match $script:SqlBlacklist){ throw 'read-only CLI: write/ddl/exec keyword rejected' }
  if($u -match $script:SqlSecretPattern){ throw 'read-only CLI: operator/login table or password column is not readable here (use: erp.ps1 users | whois -User <bh> | perms -User <bh>)' }
  $allowedAfter = if($u -match '^WITH\b'){ @('UNION','ALL',')') } else { @('UNION','ALL') }
  $kw = Find-DepthZeroKeyword $stmts[0] $script:SecondStmtKeywords $allowedAfter
  if($kw){ throw ('read-only CLI: hidden statement rejected (keyword ' + $kw + ' inside the SELECT - statements need their own line)') }
}

# ============ TDS engine (unchanged from v2) ============
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public class ERPc {
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
  public static extern IntPtr CreateFile(string name, uint access, uint share, IntPtr sec, uint disp, uint flags, IntPtr tmpl);
  [DllImport("kernel32.dll", SetLastError=true)] public static extern bool ReadFile(IntPtr h, byte[] buf, uint toRead, out uint read, IntPtr ov);
  [DllImport("kernel32.dll", SetLastError=true)] public static extern bool WriteFile(IntPtr h, byte[] buf, uint toWrite, out uint written, IntPtr ov);
  [DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
  [DllImport("kernel32.dll", SetLastError=true)] public static extern bool PeekNamedPipe(IntPtr h, byte[] buf, uint toRead, out uint read, out uint avail, out uint left);
  [StructLayout(LayoutKind.Sequential)] public struct SecHandle { public IntPtr dwLower; public IntPtr dwUpper; }
  [StructLayout(LayoutKind.Sequential)] public struct SecBuffer { public int cbBuffer; public int BufferType; public IntPtr pvBuffer; }
  [StructLayout(LayoutKind.Sequential)] public struct SecBufferDesc { public int ulVersion; public int cBuffers; public IntPtr pBuffers; }
  [StructLayout(LayoutKind.Sequential)] public struct TimeStamp { public long t; }
  [DllImport("secur32.dll", CharSet=CharSet.Unicode)]
  public static extern int AcquireCredentialsHandleW(string p, string pkg, int use, IntPtr lid, IntPtr ad, IntPtr gk, IntPtr gka, ref SecHandle cred, ref TimeStamp ts);
  [DllImport("secur32.dll", CharSet=CharSet.Unicode)]
  public static extern int InitializeSecurityContextW(ref SecHandle cred, IntPtr ctx, string target, int req, int r1, int rep, IntPtr inp, int r2, ref SecHandle newCtx, ref SecBufferDesc out_, out int attr, ref TimeStamp ts);
  [DllImport("secur32.dll", CharSet=CharSet.Unicode, EntryPoint="InitializeSecurityContextW")]
  public static extern int InitializeSecurityContextW2(ref SecHandle cred, ref SecHandle ctx, string target, int req, int r1, int rep, ref SecBufferDesc inp, int r2, ref SecHandle newCtx, ref SecBufferDesc out_, out int attr, ref TimeStamp ts);
  [DllImport("kernel32.dll")] public static extern IntPtr LocalAlloc(uint f, UIntPtr cb);
  [DllImport("kernel32.dll")] public static extern IntPtr LocalFree(IntPtr h);
  public static byte[] MakeToken(ref SecHandle cred, ref SecHandle ctx, byte[] input, string target){
    SecBuffer ob = new SecBuffer(); ob.cbBuffer = 12288; ob.BufferType = 2; ob.pvBuffer = LocalAlloc(0, (UIntPtr)12288);
    SecBufferDesc od = new SecBufferDesc(); od.ulVersion = 0; od.cBuffers = 1;
    IntPtr op = LocalAlloc(0, (UIntPtr)Marshal.SizeOf(ob));
    Marshal.StructureToPtr(ob, op, false); od.pBuffers = op;
    int attr = 0; TimeStamp ts = new TimeStamp(); int status;
    if(input == null){
      status = InitializeSecurityContextW(ref cred, IntPtr.Zero, target, 0x1000081C, 0, 0, IntPtr.Zero, 0, ref ctx, ref od, out attr, ref ts);
    } else {
      SecBuffer ib = new SecBuffer(); ib.cbBuffer = input.Length; ib.BufferType = 2;
      ib.pvBuffer = LocalAlloc(0, (UIntPtr)(uint)input.Length);
      Marshal.Copy(input, 0, ib.pvBuffer, input.Length);
      SecBufferDesc id = new SecBufferDesc(); id.ulVersion = 0; id.cBuffers = 1;
      IntPtr ip = LocalAlloc(0, (UIntPtr)Marshal.SizeOf(ib));
      Marshal.StructureToPtr(ib, ip, false); id.pBuffers = ip;
      status = InitializeSecurityContextW2(ref cred, ref ctx, target, 0x1000081C, 0, 0, ref id, 0, ref ctx, ref od, out attr, ref ts);
      LocalFree(ip); LocalFree(ib.pvBuffer);
    }
    SecBuffer rb = (SecBuffer)Marshal.PtrToStructure(op, typeof(SecBuffer));
    byte[] tok = new byte[rb.cbBuffer];
    if(rb.cbBuffer > 0){ Marshal.Copy(rb.pvBuffer, tok, 0, rb.cbBuffer); }
    LocalFree(op); LocalFree(rb.pvBuffer);
    if(status < 0){ throw new Exception("SSPI 0x" + status.ToString("X")); }
    return tok;
  }
}
'@ -ErrorAction SilentlyContinue

function Read-Once($h, [int]$timeoutMs){
  $buf = New-Object byte[] 65536
  $ms = New-Object System.IO.MemoryStream
  $sw = [Diagnostics.Stopwatch]::StartNew()
  while($sw.ElapsedMilliseconds -lt $timeoutMs){
    $r = [uint32]0
    if([ERPc]::ReadFile($h, $buf, 65536, [ref]$r, [IntPtr]::Zero) -and $r -gt 0){
      $ms.Write($buf, 0, $r)
      if($ms.Length -ge 8){
        $arr = $ms.ToArray()
        $need = ([int]$arr[2]*256) + [int]$arr[3]
        if($ms.Length -ge $need){ break }
      }
    } else { break }
  }
  return $ms.ToArray()
}
function Read-TillQuiet($h, [int]$quietMs, [int]$capMs){
  $script:SawEom = $false
  $buf = New-Object byte[] 65536
  $raw = New-Object System.IO.MemoryStream
  $ms = New-Object System.IO.MemoryStream
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $eom = $false
  $scanPos = 0
  while($sw.ElapsedMilliseconds -lt $capMs -and -not $eom){
    $avail = [uint32]0
    $okPeek = [ERPc]::PeekNamedPipe($h, $null, 0, [ref]([uint32]0), [ref]$avail, [ref]([uint32]0))
    if(-not $okPeek){ break }
    if($avail -gt 0){
      $r = [uint32]0
      if([ERPc]::ReadFile($h, $buf, [uint32][Math]::Min($avail, 65536), [ref]$r, [IntPtr]::Zero) -and $r -gt 0){
        $raw.Write($buf, 0, $r)
        $b = $raw.GetBuffer()
        $total = [int]$raw.Length
        while($scanPos + 8 -le $total){
          $len = ([int]$b[$scanPos+2] * 256) + [int]$b[$scanPos+3]
          if($len -lt 8){ throw ('invalid TDS packet length: ' + $len) }
          if($scanPos + $len -gt $total){ break }
          $status = [int]$b[$scanPos+1]
          $ms.Write($b, $scanPos + 8, $len - 8)
          $scanPos += $len
          if($status -band 0x01){ $eom = $true; break }
        }
      } else { break }
    } else {
      Start-Sleep -Milliseconds 10
    }
  }
  $script:SawEom = $eom
  return $ms.ToArray()
}
function Send-Packet($h, [byte]$type, [byte[]]$payload, [byte]$pktId){
  # 2026-11-28: a TDS packet carries at most the negotiated packet size (4096 here), so a SQL
  # batch longer than ~4KB must be split into several packets (status 0, last one EOM=1) -
  # otherwise the server drops the connection ("pipe write failed err=233").
  $max = 4088; $off = 0; $id = [int]$pktId
  do {
    $take = [Math]::Min($max, $payload.Length - $off)
    $len = 8 + $take
    $p = New-Object byte[] $len
    $p[0] = $type; $p[1] = [byte]0
    $p[2] = [byte][int](($len -band 0xFF00)/256); $p[3] = [byte]($len -band 0xFF)
    $p[7] = [byte]$id
    [Array]::Copy($payload, $off, $p, 8, $take)
    $off += $take
    if($off -ge $payload.Length){ $p[1] = 1 }
    $w = [uint32]0
    $ok = [ERPc]::WriteFile($h, $p, [uint32]$len, [ref]$w, [IntPtr]::Zero)
    if(-not $ok -or $w -ne $len){ throw ('pipe write failed err=' + [Runtime.InteropServices.Marshal]::GetLastWin32Error()) }
    $id = ($id + 1) -band 0xFF
  } while($off -lt $payload.Length)
}

function Fmt-Dt8([byte[]]$b, [int]$i){
  $days = [BitConverter]::ToInt32($b, $i)
  $t = [BitConverter]::ToUInt32($b, $i+4)
  $secs = [double]$t / 300.0
  try { return (Get-Date '1900-01-01').AddDays($days).AddSeconds($secs).ToString('yyyy-MM-dd HH:mm') } catch { return '?' }
}
function Fmt-Dt4([byte[]]$b, [int]$i){
  $days = [int][BitConverter]::ToUInt16($b, $i)
  $mins = [BitConverter]::ToUInt16($b, $i+2)
  try { return (Get-Date '1900-01-01').AddDays($days).AddMinutes($mins).ToString('yyyy-MM-dd HH:mm') } catch { return '?' }
}
function Fmt-Money8([byte[]]$b, [int]$i){
  # TDS MONEY: high int32 first, then low uint32 (verified against CAST(123456789.1234 AS money))
  $hi = [long][BitConverter]::ToInt32($b, $i)
  $lo = [long][BitConverter]::ToUInt32($b, $i+4)
  $v = ($hi * 4294967296.0 + $lo) / 10000.0
  return $v.ToString('0.####')
}
function Fmt-Dec([byte[]]$b, [int]$i, [int]$l, [int]$scale){
  $neg = ([int]$b[$i] -eq 0)
  $nb = $l - 1
  [decimal]$mv = 0
  for($k = $nb - 1; $k -ge 0; $k--){ $mv = $mv * 256 + [decimal]$b[$i + 1 + $k] }
  $s = $mv.ToString()
  if($scale -gt 0){
    if($s.Length -le $scale){ $s = $s.PadLeft($scale + 1, '0') }
    $s = $s.Insert($s.Length - $scale, '.').TrimEnd('0').TrimEnd('.')
  }
  if($neg -and $mv -ne 0){ $s = '-' + $s }
  return $s
}
function Show-Result([byte[]]$resp, [int]$maxRows = 100000){
  # v5: COLINFO(0xA1) walked with type-specific metadata length (DECIMAL/NUMERIC carry len+prec+scale = 8 bytes,
  # not 6) and every type decoded per the wire format observed from SQL Server 2000 (TDS 4.2-style tokens).
  $enc = [System.Text.Encoding]::GetEncoding(936)
  $out = New-Object System.Collections.Generic.List[string]
  $i = 0
  if($resp.Length -ge 8 -and $resp[0] -eq 0x04 -and $resp[1] -eq 0x01){ $i = 8 }
  $colCount = 0
  $colTypes = New-Object System.Collections.Generic.List[int]
  $colLens  = New-Object System.Collections.Generic.List[int]
  $colScale = New-Object System.Collections.Generic.List[int]
  $trunc = $false
  while($i -lt $resp.Length){
    $tok = $resp[$i]
    if($tok -eq 0xA0){
      $i++
      $len2 = [int]$resp[$i] + ([int]$resp[$i+1] * 256); $i += 2
      $endA = $i + $len2
      $names = @()
      while($i -lt $endA -and $i -lt $resp.Length){
        $l = [int]$resp[$i]; $i++
        if($l -eq 0xFF){ $l = ([int]$resp[$i]*256)+[int]$resp[$i+1]; $i += 2 }
        if($l -gt 0 -and $i + $l -le $resp.Length){ $names += $enc.GetString($resp, $i, $l); $i += $l } else { $names += ('c' + $names.Count) }
      }
      if($out.Count -gt 0){ $out.Add('') }   # separate result sets
      $out.Add(($names -join "`t"))
    }
    elseif($tok -eq 0xA1){
      $i++
      $len2 = [int]$resp[$i] + ([int]$resp[$i+1] * 256); $i += 2
      $colTypes = New-Object System.Collections.Generic.List[int]
      $colLens  = New-Object System.Collections.Generic.List[int]
      $colScale = New-Object System.Collections.Generic.List[int]
      $p = $i; $end = $i + $len2
      while($p -lt $end){
        $p += 4                                   # usertype(2) + flags(2)
        $t = [int]$resp[$p]; $p++
        $l = 0; $sc = 0
        if($t -eq 0x26 -or $t -eq 0x68 -or $t -eq 0x6D -or $t -eq 0x6E -or $t -eq 0x6F){ $l = [int]$resp[$p]; $p++ }
        elseif($t -eq 0x6A -or $t -eq 0x6C){ $l = [int]$resp[$p]; $sc = [int]$resp[$p+2]; $p += 3 }
        elseif($t -eq 0x27 -or $t -eq 0x2F -or $t -eq 0x25 -or $t -eq 0x2D){ $l = [int]$resp[$p]; $p++ }
        elseif($t -eq 0x23 -or $t -eq 0x63){                     # TEXT/NTEXT: 00 + int32 + uint16 name length + table name
          $p++; $p += 4
          $nl = [int]$resp[$p] + ([int]$resp[$p+1] * 256); $p += 2 + $nl
        }
        $colTypes.Add($t); $colLens.Add($l); $colScale.Add($sc)
      }
      $colCount = $colTypes.Count
      $i += $len2
    }
    elseif($tok -eq 0xD1){
      if($colCount -eq 0){ $i++; continue }
      $i++
      $cells = New-Object System.Collections.Generic.List[string]
      for($c=0; $c -lt $colCount -and $i -lt $resp.Length; $c++){
        $ct = $colTypes[$c]
        if($ct -eq 0x38){ $cells.Add([BitConverter]::ToInt32($resp, $i).ToString()); $i += 4 }
        elseif($ct -eq 0x34){ $cells.Add([BitConverter]::ToInt16($resp, $i).ToString()); $i += 2 }
        elseif($ct -eq 0x30 -or $ct -eq 0x32){ $cells.Add([int]$resp[$i].ToString()); $i++ }
        elseif($ct -eq 0x3D){ $cells.Add((Fmt-Dt8 $resp $i)); $i += 8 }
        elseif($ct -eq 0x3A){ $cells.Add((Fmt-Dt4 $resp $i)); $i += 4 }
        elseif($ct -eq 0x3E){ $cells.Add([BitConverter]::ToDouble($resp, $i).ToString()); $i += 8 }
        elseif($ct -eq 0x3B){ $cells.Add([BitConverter]::ToSingle($resp, $i).ToString()); $i += 4 }
        elseif($ct -eq 0x3C){ $cells.Add(([BitConverter]::ToInt32($resp, $i) / 10000.0).ToString('0.####')); $i += 4 }
        elseif($ct -eq 0x3F){ $cells.Add((Fmt-Money8 $resp $i)); $i += 8 }
        else {
          $l = [int]$resp[$i]; $i++
          if($l -eq 0){ $cells.Add(''); continue }
          if($ct -eq 0x26){
            if($l -eq 1){ $cells.Add([int]$resp[$i].ToString()) } elseif($l -eq 2){ $cells.Add([BitConverter]::ToInt16($resp, $i).ToString()) } else { $cells.Add([BitConverter]::ToInt32($resp, $i).ToString()) }
            $i += $l
          }
          elseif($ct -eq 0x68){ $cells.Add([int]$resp[$i].ToString()); $i += $l }
          elseif($ct -eq 0x6D){
            if($l -eq 4){ $cells.Add([BitConverter]::ToSingle($resp, $i).ToString()) } else { $cells.Add([BitConverter]::ToDouble($resp, $i).ToString()) }
            $i += $l
          }
          elseif($ct -eq 0x6E){
            if($l -eq 4){ $cells.Add(([BitConverter]::ToInt32($resp, $i) / 10000.0).ToString('0.####')) } else { $cells.Add((Fmt-Money8 $resp $i)) }
            $i += $l
          }
          elseif($ct -eq 0x6F){
            if($l -eq 4){ $cells.Add((Fmt-Dt4 $resp $i)) } else { $cells.Add((Fmt-Dt8 $resp $i)) }
            $i += $l
          }
          elseif($ct -eq 0x6A -or $ct -eq 0x6C){ $cells.Add((Fmt-Dec $resp $i $l $colScale[$c])); $i += $l }
          elseif($ct -eq 0x23 -or $ct -eq 0x63){ $cells.Add('[text]'); $i += $l }
          elseif($ct -eq 0x25 -or $ct -eq 0x2D){
            $hx = ''; for($k=0; $k -lt $l; $k++){ $hx += $resp[$i+$k].ToString('X2') }
            $cells.Add($hx); $i += $l
          }
          else { if($i + $l -le $resp.Length){ $cells.Add($enc.GetString($resp, $i, $l)) } else { $cells.Add('?') }; $i += $l }
        }
      }
      if($out.Count -le $maxRows){ $out.Add(($cells -join "`t")) } else { $trunc = $true }
    }
    elseif($tok -eq 0x81 -or $tok -eq 0xAC){          # RETURNVALUE (TDS4.2 0x81 / TDS7 0xAC): length-prefixed
      if($i + 3 -gt $resp.Length){ break }
      $i++
      $len2 = [int]$resp[$i] + ([int]$resp[$i+1] * 256)
      $i += 2 + $len2
    }
    elseif($tok -eq 0xFD -or $tok -eq 0xFE -or $tok -eq 0xFF){   # DONE / DONEPROC / DONEINPROC: token(1)+status(2)+curcmd(2)+rowcount(4) = 9 bytes
      $i += 9
    }
    elseif($tok -eq 0x79){ $i += 5 }                             # RETURNSTATUS: status int32
    elseif($tok -eq 0xAA -or $tok -eq 0xAB){
      if($i + 3 -gt $resp.Length){ break }
      $i++
      $tokLen = [int]$resp[$i] + ([int]$resp[$i+1] * 256); $i += 2
      $tokEnd = [Math]::Min($resp.Length, $i + $tokLen)
      if($i + 8 -gt $tokEnd){ $i = $tokEnd; continue }
      $i += 4                                                    # error number (int32)
      $i += 1                                                    # state (uint8)
      $sev = [int]$resp[$i]; $i += 1                             # severity (uint8)
      $msgLen = [int]$resp[$i] + ([int]$resp[$i+1] * 256); $i += 2
      $readLen = [Math]::Min($msgLen, $tokEnd - $i)
      $msgText = if($readLen -gt 0){ $enc.GetString($resp, $i, $readLen) } else { 'sev' + $sev }
      if($tok -eq 0xAA -and $sev -gt 10){
        $script:SawSqlError = $true
        if(-not $script:LastSqlError){ $script:LastSqlError = $msgText }
        $out.Add(('[err sev' + $sev + '] ' + $msgText))
      }
      $i = $tokEnd
    }
    elseif($tok -eq 0xA9 -or $tok -eq 0xA2 -or $tok -eq 0xE3){   # ORDER / ALTMETADATA / ENVCHANGE: 2-byte length
      if($i + 3 -gt $resp.Length){ break }
      $i++
      $len2 = [int]$resp[$i] + ([int]$resp[$i+1] * 256)
      $i += 2 + $len2
    }
    else { $i++ }
  }
  if($trunc){ $out.Add('...[truncated]') }
  return ,$out
}

function Invoke-ErpQuery([string]$SqlText, [string]$QueryDb, [int]$MaxRows = 100000){
  Test-DbName $QueryDb
  Assert-TransportSafe $SqlText
  $script:SawSqlError = $false; $script:LastSqlError = ''
  if(-not (Test-Path $LoginBlob)){ throw ('login blob missing: ' + $LoginBlob) }
  $raw = [System.IO.File]::ReadAllBytes($LoginBlob)
  $login = New-Object byte[] 588
  [Array]::Copy($raw, 0, $login, 0, 588)
  $pipeName = '\' + '\' + $Server + '\pipe\sql\query'
  $h = [ERPc]::CreateFile($pipeName, [uint32]3221225472, 0, [IntPtr]::Zero, 3, 0, [IntPtr]::Zero)
  if($h -eq [IntPtr]::Zero -or $h -eq [IntPtr](-1)){ throw ('pipe open failed: ' + [Runtime.InteropServices.Marshal]::GetLastWin32Error()) }
  try {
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
    if($QueryDb){
      $u = [System.Text.Encoding]::GetEncoding(936).GetBytes('USE [' + $QueryDb + ']' + [char]0)
      Send-Packet $h 0x01 $u 1
      $ru = Read-TillQuiet $h 300 3000
      if(-not $script:SawEom){ throw ('response not complete (USE ' + $QueryDb + ' missing TDS EOM) - connection reset') }
      $script:SawSqlError = $false; $script:LastSqlError = ''
      if($ru.Length -gt 0){ $null = Show-Result $ru 10 }
      if($script:SawSqlError){
        if(-not $script:LastSqlError){ $script:LastSqlError = 'USE ' + $QueryDb + ' failed' }
        return ,[string]('[err] USE ' + $QueryDb + ' failed: ' + $script:LastSqlError)
      }
    }
    $script:SawSqlError = $false; $script:LastSqlError = ''
    $q = [System.Text.Encoding]::GetEncoding(936).GetBytes($SqlText + [char]0)
    Send-Packet $h 0x01 $q 2
    $r4 = Read-TillQuiet $h 1500 30000
    if(-not $script:SawEom){ throw 'response not complete (timeout without TDS EOM) - connection reset' }
    if($r4.Length -eq 0){
      $script:SawSqlError = $true; $script:LastSqlError = 'empty response'
      return ,[string]('[err] empty response - retry')
    }
    if($env:ERP_DEBUG){ $hx = ($r4[0..([Math]::Min(95, $r4.Length-1))] | ForEach-Object { $_.ToString('X2') }) -join ' '; Write-Host ('hex96: ' + $hx) }
    return ,(Show-Result $r4 $MaxRows)
  } finally {
    [ERPc]::CloseHandle($h) | Out-Null
  }
}

function SqlLit([string]$v){ return ("'" + ($v -replace "'", "''") + "'") }
function NumLit([double]$v){ return $v.ToString('0.######',[Globalization.CultureInfo]::InvariantCulture) }

# ============ write layer (v3) ============
# - XACT_ABORT ON + in-transaction guards: every UPDATE checked with @@ROWCOUNT,
#   defensive RAISERROR always followed by ROLLBACK TRAN + RETURN (sev16 alone
#   does NOT abort the batch on SQL Server 2000 - hard-won lesson).
# - DRY-RUN default (ROLLBACK + preview), -Commit applies.
# - xt_rz audit row on success; FAILED row (separate connection) on error.
function Assert-WriteStmts([string[]]$stmts){
  foreach($s in $stmts){
    foreach($frag in (Get-SqlStatements $s)){
      $u = $frag.ToUpper()
      if($u -notmatch '^(INSERT|UPDATE|DELETE|DECLARE|SELECT|SET|IF|BEGIN|END|RAISERROR|ROLLBACK|COMMIT|WHILE|PRINT|RETURN)\b'){ throw ('write guard: statement type not allowed: ' + $frag.Substring(0, [Math]::Min(50, $frag.Length))) }
      if($u -match '^SELECT\b' -and $u -match '\bINTO\b'){ throw ('write guard: SELECT ... INTO rejected (DDL): ' + $frag.Substring(0, [Math]::Min(50, $frag.Length))) }
      if($u -match $script:WriteBlacklist){ throw ('write guard: forbidden keyword in: ' + $frag.Substring(0, [Math]::Min(50, $frag.Length))) }
      if($u -match '\bxt_rz\b'){ throw ('write guard: the audit trail xt_rz is never written by commands: ' + $frag.Substring(0, [Math]::Min(50, $frag.Length))) }
      # v5.1: exactly one data statement per fragment, and UPDATE/DELETE always carry a WHERE
      $kw = Find-DepthZeroKeyword $frag $script:DmlKeywords @(')')
      if($kw){ throw ('write guard: second statement (keyword ' + $kw + ') inside one statement - one statement per line, ended by ;') }
      if($u -match '^(UPDATE|DELETE)\b' -and $frag -notmatch '\bWHERE\b'){ throw ('write guard: UPDATE/DELETE without WHERE rejected (one statement per line): ' + $frag.Substring(0, [Math]::Min(50, $frag.Length))) }
    }
  }
}
function Assert-TransportSafe([string]$sql){
  # v5.1: last line of defence - whatever a caller assembled, nothing on the write
  # blacklist may reach the wire (checked on the literal/comment-stripped batch)
  $safe = Get-SqlSafeText $sql
  if($safe -match $script:WriteBlacklist){ throw ('transport guard: forbidden keyword in batch: ' + $Matches[0]) }
}
function Invoke-ErpWrite([string[]]$Stmts, [string]$VerifySql, [string]$RzCdbh, [string]$WriteDb){
  $sess = Require-Session
  # v5: a real write must say who approved it and why (the 2026-11-26 incident was a
  # -Commit with no trace of who agreed); the note is kept in write-log.jsonl
  if($Commit -and $Note.Trim().Length -lt 4){ Write-Host '[reject] -Commit needs -Note "<approved by whom: what>" (kept in write-log.jsonl)'; exit 1 }
  # v5: a write must run under the session of the operator who asked for it; the host default
  # session is the admin (mll) and is query-only
  if(-not $script:SessionExplicit){ Write-Host '[reject] write commands need an explicit -SessionFile (the requesting operator session) - the host default session is query-only'; exit 1 }
  # v5: on 2026-11-26 10:56 the agent ran exec under the admin session to patch its own document
  # header; maintenance SQL must come from a dedicated maintenance operator (e.g. agent001)
  if($Command -eq 'exec' -and $script:ProtectedOps -contains $sess.bh){ Write-Host ('[reject] exec refuses the protected operator session ' + $sess.bh + ' - use a maintenance operator (e.g. agent001)'); exit 1 }
  Assert-WriteStmts $Stmts
  if(-not $WriteDb){ $WriteDb = $Database }
  # v4: writes are bound to the session database (audit P1-5: permit checks used to
  # follow -Database, so an operator admin on another company db could cross-write)
  if($WriteDb -ne $sess.db){ Write-Host ('[reject] write commands are bound to the session database (' + $sess.db + ') - run login -Database ' + $WriteDb + ' to write there'); exit 3 }
  # audit row: agent-identifiable (dlzmk marks the channel; dlmk = live menu name from xt_xtcd)
  $rz = 'INSERT xt_rz(xh, yhbh, dlzmk, dlmk, dlsj, tcsj) SELECT (SELECT ISNULL(MAX(xh),0)+1 FROM xt_rz), ' + (SqlLit $sess.bh) + ', ' + (SqlLit 'ERP-CLI agent session') + ', cdmc, GETDATE(), GETDATE() FROM xt_xtcd WHERE cdbh=' + (SqlLit $RzCdbh)
  Assert-WriteStmts @($VerifySql)   # v5.1: the verify SELECT passes the same statement checks (the audit row above is erp.ps1's own, never caller-supplied)
  $final = 'ROLLBACK'
  if($Commit){ $final = 'COMMIT' }
  $batch = "SET XACT_ABORT ON`nBEGIN TRAN`n" + (($Stmts + $rz) -join "`n") + "`n" + $VerifySql + "`n" + $final
  $rows = Invoke-ErpQuery $batch $WriteDb
  foreach($r in $rows){ Write-Host $r }
  if($script:SawSqlError){
    # failure audit trail (own connection - the failed batch's tran is gone)
    try {
      $note = 'FAILED-' + $RzCdbh
      if($script:LastSqlError){
        $note += ' ' + (($script:LastSqlError -replace '[\x00-\x1f]', ' ').Trim())
        if($note.Length -gt 100){ $note = $note.Substring(0,100) }
      }
      Invoke-ErpQuery ('INSERT xt_rz(xh, yhbh, dlzmk, dlmk, dlsj, tcsj) SELECT (SELECT ISNULL(MAX(xh),0)+1 FROM xt_rz), ' + (SqlLit $sess.bh) + ', ' + (SqlLit 'ERP-CLI agent session') + ', ' + (SqlLit $note) + ', GETDATE(), GETDATE()') $WriteDb 3 | Out-Null
    } catch { Write-Host '[warn] FAILED audit row could not be written' }
    Write-Host '[failed] transaction rolled back (errors above)'
    if($script:LastSqlError -match '(PRIMARY KEY|UNIQUE)'){ Write-Host '[hint] key collision - concurrent doc numbering; just retry the command' }
    exit 2
  }
  if($Commit){
    Write-Host '[committed]'
    try {
      $logCmd = $(if($script:TxPlanOp){ 'tx-plan:' + $script:TxPlanOp } else { $Command })
      $entry = [ordered]@{ ts = (Get-Date).ToString('s'); bh = $sess.bh; db = $WriteDb; cmd = $logCmd; target = $Target; menu = $RzCdbh; note = $Note.Trim() } | ConvertTo-Json -Compress
      Add-Content -Path (Join-Path $scriptDir 'write-log.jsonl') -Value $entry -Encoding UTF8
    } catch { Write-Host '[warn] write-log.jsonl could not be appended' }
  } else { Write-Host '[dry-run] rolled back - looks good? re-run with -Commit -Note "<approved by whom: what>" to apply' }
}
# event_no -> menu cdbh. 1008/2008 (transfer) and 1009 (bin move) have special
# two-sided ledger semantics and are NOT supported via this CLI - use desktop ERP.
function Get-EventCdbh([string]$ev){
  switch($ev){
    '1001' { return '011001' }   # PO receipt (writes back cg_stock_detail)
    '1002' { return '011002' }   # workshop production in
    '1003' { return '011002' }
    '1004' { return '011003' }   # outside processing in
    '1013' { return '011004' }   # outside processing return
    '1005' { return '011005' }   # misc in
    '1006' { return '011005' }   # repair in -> misc-in menu
    '1007' { return '011005' }   # stocktake gain -> misc-in menu
    '1010' { return '011001' }   # sales return in -> receipt menu
    '1011' { return '011002' }   # workshop return -> production-in menu
    '1012' { return '011005' }   # gift in -> misc-in
    '1014' { return '011005' }   # tool return -> misc-in
    '2002' { return '011008' }   # production material out
    '2003' { return '011009' }   # production supplementary out
    '2009' { return '011010' }   # PO return out
    '2013' { return '011011' }   # outside processing out
    '2001' { return '011012' }   # sales/finished goods out
    '2005' { return '011013' }   # misc out
    '2004' { return '011013' }   # rework out -> misc-out
    '2006' { return '011013' }   # stocktake loss -> misc-out
    '2007' { return '011013' }   # scrap -> misc-out
    '2010' { return '011013' }   # gift out -> misc-out
    '2014' { return '011011' }   # outside supplementary -> outside-out
    '2015' { return '011013' }   # tool issue -> misc-out
    '2016' { return '011013' }   # tool loss -> misc-out
    '1008' { throw 'event 1008 (transfer-in) is a two-sided operation - create it in the desktop ERP' }
    '2008' { throw 'event 2008 (transfer-out) is a two-sided operation - create it in the desktop ERP' }
    '1009' { throw 'event 1009 (bin move) is a two-sided operation - create it in the desktop ERP' }
    '2011' { throw 'event 2011/2012 (branch office shipment) unsupported - use desktop ERP' }
    '2012' { throw 'event 2011/2012 (branch office shipment) unsupported - use desktop ERP' }
    default { throw ('unknown event_no ' + $ev + ' - see kc_event_type (1001-1014 in, 2001-2016 out)') }
  }
}
# parse "item:qty[:price[:location[:order_no]]]" (semicolon/comma separated).
# qty must be a plain positive decimal (no exponents, no negatives - a negative
# receipt would silently bypass the overdraw check); price >= 0 when given.
function ConvertFrom-Items([string]$itemsText){
  $rows = New-Object 'System.Collections.Generic.List[hashtable]'
  foreach($p in ($itemsText -split '[;,]')){
    if(-not $p.Trim()){ continue }
    $f = $p -split ':'
    if($f.Count -lt 2){ throw ('bad -Items spec (want item:qty[:price[:location[:order_no[:plan_xh]]]]): ' + $p) }
    $it = $f[0].Trim()
    $qs = $f[1].Trim()
    if($qs -notmatch '^\d{1,9}(\.\d{1,4})?$' -or [double]$qs -le 0){ throw ('bad qty (want plain positive decimal like 100 or 1.5): ' + $p) }
    $pr = 0.0; $ps = ''; $hasPrice = $false
    if($f.Count -ge 3 -and $f[2].Trim()){ $ps = $f[2].Trim(); if($ps -notmatch '^\d{1,9}(\.\d{1,4})?$'){ throw ('bad price (want plain decimal): ' + $p) }; $pr = [double]$ps; $hasPrice = $true }
    $loc = $(if($f.Count -ge 4){ $f[3].Trim() } else { '' })
    $ord = $(if($f.Count -ge 5){ $f[4].Trim() } else { '' })
    # 6th field = plan line reference (kc_mrp.id); the write fills order_no / custom2 (order product)
    # / custom4 (component) from that plan line, the way the desktop "组件需求清单" screen does
    $pln = $(if($f.Count -ge 6){ $f[5].Trim() } else { '' })
    if($pln -and $pln -notmatch '^\d{1,12}$'){ throw ('bad plan reference (want kc_mrp.id digits): ' + $p) }
    $rows.Add(@{ item = $it; qty = [double]$qs; price = $pr; has_price = $hasPrice; location = $loc; order_no = $ord; plan = $pln })
  }
  if($rows.Count -eq 0){ throw 'empty -Items' }
  return ,$rows.ToArray()
}

# ============ resolve default db from session (after functions defined) ============
if(-not $Database){ $s0 = Get-Session -Silent; if($s0){ $Database = $s0.db } else { $Database = 'nuvo' } }

# ============ commands ============
switch($Command.ToLower()){

  'login' {
    $idFile = Join-Path $scriptDir 'erp-identity.json'
    # v4: harden the identity file whenever we touch it (auto-login reads but
    # never rewrites it, so the ACL from a pre-v4 creation would linger)
    if(Test-Path $idFile){ Protect-File $idFile }
    if(-not $User -and (Test-Path $idFile)){
      # host-identity mode: this machine's owner, credentials auto-resolved from xt_yh (plaintext store)
      $id = Get-Content $idFile -Raw -Encoding UTF8 | ConvertFrom-Json
      $User = $id.user
      if(-not $PSBoundParameters.ContainsKey('Database') -or -not $Database){ $Database = $id.database }
      $auto = $true
    }
    # v5.1: a typed password on the command line lands in the PowerShell event log
    # (400/600) - prefer $env:ERP_PASS, or -FromStore (xt_yh plaintext, read here, never printed)
    if(-not $Pass -and $env:ERP_PASS){ $Pass = $env:ERP_PASS }
    if($Pass -and -not $env:ERP_PASS){ Write-Host '[warn] -Pass on the command line is recorded in the PowerShell event log - prefer $env:ERP_PASS or -FromStore' }
    # v5.1: the protected operator (mll) is reachable only through the host identity
    # auto-login - no command may hand out an admin session file
    if(-not $auto -and $User -and ($script:ProtectedOps -contains $User.Trim()) -and -not $env:ERP_UNPROTECT){ Write-Host ('[reject] refusing to log in as protected operator ' + $User + ' (the admin session is the host identity auto-login)'); exit 1 }
    if(-not $User -or (-not $Pass -and -not $auto -and -not $FromStore)){
      Write-Host 'usage: erp.ps1 login -User <bh> -FromStore -Database newnuvo [-SessionFile sessions/erp-<bh>-<db>.json]'; Write-Host '       erp.ps1 login            (host-identity auto login via erp-identity.json)'; Write-Host '       (-Pass <pw> works but is logged by PowerShell - prefer $env:ERP_PASS)'; exit 1
    }
    if($User -and -not $Pass){
      $prows = Invoke-ErpQuery ("SELECT yhbh + CHAR(124) + yhmm FROM xt_yh WHERE LTRIM(RTRIM(yhbh))=" + (SqlLit $User)) $Database 5
      $Pass = @($prows | Where-Object { $_ -match '^[^|]+\|' -and $_ -notmatch '^\[err' } | Select-Object -First 1)
      if($Pass){ $Pass = ($Pass -split '\|')[1] }
      if(-not $Pass){ Write-Host ('[login failed] identity user ' + $User + ' not found in xt_yh on ' + $Database); exit 1 }
    }
    if($User -notmatch '^[A-Za-z0-9_.-]{1,30}$'){ Write-Host '[reject] bad username chars'; exit 1 }
    $u = $User; $p = ($Pass -replace "'", "''")
    $rows = Invoke-ErpQuery ("SELECT yhbh + '|' + ISNULL(RTRIM(yhmc), '') + '|' + CAST(COUNT(x.cdbh) AS varchar) FROM xt_yh y LEFT JOIN xt_yhqx x ON LTRIM(RTRIM(x.bh))=LTRIM(RTRIM(y.yhbh)) AND x.qx=1 WHERE LTRIM(RTRIM(y.yhbh))=" + (SqlLit $u) + " AND LTRIM(RTRIM(y.yhmm))='" + $p + "' GROUP BY yhbh, yhmc") $Database 5
    $line = $rows | Where-Object { $_ -match '^[^|]+\|' -and $_ -notmatch '^\[err' } | Select-Object -First 1
    if(-not $line){ Write-Host ('[login failed] no such operator/password on db ' + $Database); exit 1 }
    $f = $line -split '\|'
    $bhLogin = $f[0].Trim()
    # v5.1: a session file named erp-<bh>-<db>.json must hold exactly that operator -
    # otherwise a login could quietly replace a user's session with another identity
    if($SessionFile -match 'erp-([A-Za-z0-9_.-]+)-([A-Za-z0-9_.]+)\.json$' -and $matches[1] -ne $bhLogin){ Write-Host ('[reject] session file name says operator ' + $matches[1] + ' but this login is ' + $bhLogin); exit 1 }
    $permRows = Invoke-ErpQuery ("SELECT cdbh FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=" + (SqlLit $u) + " AND qx=1") $Database 5000
    $perms = @($permRows | Where-Object { $_ -match '^[0-9]{2,7}$' })
    $sess = [PSCustomObject]@{ bh=$bhLogin; yhmc=$f[1]; db=$Database; login=(Get-Date).ToString('s'); expires=(Get-Date).AddHours(12).ToString('s'); perms=$perms }
    Write-TextAtomic $SessionFile ($sess | ConvertTo-Json) -Protect
    Protect-File $LoginBlob
    if($SaveIdentity){
      Write-TextAtomic $idFile ([PSCustomObject]@{ user=$f[0].Trim(); database=$Database; saved=(Get-Date).ToString('s') } | ConvertTo-Json) -Protect
      Write-Host ('[ok] host identity saved: ' + $f[0].Trim() + ' @ ' + $Database + ' -> erp.ps1 login now auto-uses it')
    }
    Write-Host ('[ok] ' + $f[0].Trim() + ' ' + $f[1] + ' @ ' + $Database + ' perms=' + $perms.Count + ' (valid 12h; write permits re-checked live per command)' + $(if($auto){ ' [auto: host identity]' } else { '' }))
  }

  'logout' { if(Test-Path $SessionFile){ Remove-Item $SessionFile -Force; Write-Host '[ok] session cleared' } else { Write-Host '[ok] no session' } }

  'whoami' {
    $s = Require-Session
    Write-Host ('operator: ' + $s.bh + ' (' + $s.yhmc + ')')
    Write-Host ('db: ' + $s.db + '  login: ' + $s.login + '  expires: ' + $s.expires)
    Write-Host ('authorized menus (login snapshot): ' + @($s.perms).Count + ' (writes check live)')
  }

  'menu' {
    $sess = Get-Session -Silent
    $permUser = $(if($User){ $User } elseif($sess){ $sess.bh } else { $null })
    if($All -or -not $permUser){
      $rows = Invoke-ErpQuery 'SELECT a.cdbh + CHAR(126) + a.cdmc + CHAR(126) + ISNULL(a.lmc, CHAR(45)) FROM xt_xtcd a ORDER BY a.cdbh' $Database 2000
    } else {
      $rows = Invoke-ErpQuery ('SELECT a.cdbh + CHAR(126) + a.cdmc + CHAR(126) + ISNULL(a.lmc, CHAR(45)) FROM xt_xtcd a WHERE EXISTS (SELECT 1 FROM xt_yhqx x WHERE x.cdbh=a.cdbh AND x.qx=1 AND LTRIM(RTRIM(x.bh))=' + (SqlLit $permUser) + ') ORDER BY a.cdbh') $Database 2000
    }
    foreach($r in $rows){
      if($r -match '^\[err'){ Write-Host $r; continue }
      $f = $r -split '~'
      if($f.Count -lt 2){ continue }
      if($Leaf -and $f[0].Length -lt 6){ continue }
      $tag = ''
      if($permUser -and -not $All -and $sess){ $tag = ' *' }
      Write-Host ($f[0] + '  ' + $f[1] + $(if($f[2] -and $f[2] -ne '-'){ '  [' + $f[2] + ']' }) + $tag)
    }
    if($permUser -and -not $All){ Write-Host ('--- authorized only for ' + $permUser + ' (use -All for full catalog)') }
  }

  'query' {
    if(-not $Sql){ Write-Host 'usage: erp.ps1 query -Sql "SELECT ..." [-Database nuvo]'; exit 1 }
    Assert-ReadOnly $Sql
    $rows = Invoke-ErpQuery $Sql $Database
    foreach($row in $rows){ Write-Host $row }
  }

  'tables' {
    $w = $(if($Like){ " WHERE o.name LIKE '" + ($Like -replace "'", "''") + "'" } else { '' })
    $rows = Invoke-ErpQuery ('SELECT o.name + CHAR(126) + CAST(CAST(i.rows AS int) AS varchar) FROM sysobjects o JOIN sysindexes i ON i.id=o.id AND i.indid IN (1,0) WHERE o.xtype=CHAR(85)' + ($w -replace 'WHERE o.name', 'AND o.name')) $Database 400
    foreach($r in $rows){ if($r -match '^\[err'){ Write-Host $r } elseif($r -match '~'){ $f=$r -split '~'; Write-Host ($f[0].PadRight(34) + $f[1]) } }
  }

  'schema' {
      if(-not $Target){ Write-Host 'usage: erp.ps1 schema <table> [-Database nuvo]'; exit 1 }
      $t = ($Target -replace "'", '')
      $rows = Invoke-ErpQuery ('SELECT c.name + CHAR(126) + CAST(c.length AS varchar) + CHAR(126) + CAST(c.xtype AS varchar) + CHAR(126) + ISNULL(p.pbc_hdr, CHAR(45)) FROM syscolumns c LEFT JOIN pbcatcol p ON p.pbc_tnam=' + (SqlLit $t) + ' AND p.pbc_cnam=c.name WHERE c.id=OBJECT_ID(' + (SqlLit $t) + ') ORDER BY c.colorder') $Database 400
    if($rows | Where-Object { $_ -match '^\[err' }){ $rows | ForEach-Object { Write-Host $_ }; exit 1 }
    if(@($rows).Count -le 1){ Write-Host ('[err] table not found: ' + $t); exit 1 }
    foreach($r in $rows){
      $f = $r -split '~'
      if($f.Count -ge 4){ Write-Host ($f[0].PadRight(22) + ($f[1] + '/' + $f[2]).PadRight(10) + $f[3]) }
    }
  }

  'table' {
    if(-not $Target){ Write-Host 'usage: erp.ps1 table <table> [-Top 20] [-Where "col LIKE ..."] [-Database nuvo]'; exit 1 }
    $t = ($Target -replace '[^A-Za-z0-9_]', '')
    if($t -notmatch '^[a-z]{2,4}_'){ Write-Host '[reject] table name must match prefix pattern (safety)'; exit 1 }
    $colRows = Invoke-ErpQuery ('SELECT c.name FROM syscolumns c WHERE c.id=OBJECT_ID(' + (SqlLit $t) + ') ORDER BY c.colorder') $Database 400
    if(@($colRows).Count -le 1 -or ($colRows | Where-Object { $_ -match '^\[err]' })){ Write-Host ('[err] table not found: ' + $t); exit 1 }
    $collist = ($colRows | Select-Object -Skip 1 | Where-Object { $_ -match '^[A-Za-z_][A-Za-z0-9_]*$' } | ForEach-Object { 'CAST(' + $_ + ' AS varchar(200)) AS ' + $_ }) -join ', '
    $w = $(if($Where){ ' WHERE ' + $Where } else { '' })
    $sql = 'SELECT TOP ' + [Math]::Min([Math]::Max($Top,1),5000) + ' ' + $collist + ' FROM ' + $t + $w
    Assert-ReadOnly $sql
    $rows2 = Invoke-ErpQuery $sql $Database
    foreach($row in $rows2){ Write-Host $row }
  }

  'log' {
    $sess = Require-Session
    $w = @()
    if($User){ $w += 'LTRIM(RTRIM(a.yhbh))=' + (SqlLit $User) }
    if($Module){ $w += 'a.dlmk LIKE ' + (SqlLit ('%' + $Module + '%')) }
    if($Days -gt 0){ $w += 'a.dlsj >= DATEADD(day, ' + [int]$Days + '*-1, GETDATE())' }
    $ws = $(if($w){ ' WHERE ' + ($w -join ' AND ') } else { '' })
    $sql = 'SELECT TOP ' + [Math]::Min([Math]::Max($Top,1),500) + ' CONVERT(varchar(19), a.dlsj, 120) + CHAR(126) + a.yhbh + CHAR(126) + a.dlmk + CHAR(126) + ISNULL(a.dlzmk, CHAR(45)) FROM xt_rz a' + $ws + ' ORDER BY a.dlsj DESC'
    $first = $true
    foreach($line in (Invoke-ErpQuery $sql $Database)){
      if($line -match '^\[err'){ Write-Host $line }
      elseif($first){ $first = $false }
      else { $f=$line -split '~'; Write-Host ($f[0].PadRight(20) + $f[1].PadRight(8) + $f[2]) }
    }
  }

  'users' {
    $rows = Invoke-ErpQuery 'SELECT LTRIM(RTRIM(yhbh)) + CHAR(126) + yhmc + CHAR(126) + CAST(CAST(dlrq AS varchar(20)) AS varchar) + CHAR(126) + CAST((SELECT COUNT(*) FROM xt_yhqx x WHERE LTRIM(RTRIM(x.bh))=LTRIM(RTRIM(y.yhbh)) AND x.qx=1) AS varchar) FROM xt_yh y ORDER BY yhbh' $Database 100
    foreach($r in $rows){ if($r -match '^\[err'){ Write-Host $r } elseif($r -match '~'){ $f=$r -split '~'; Write-Host ($f[0].PadRight(10) + $f[1].PadRight(14) + ('perms=' + $f[3]).PadRight(12) + $f[2]) } }
  }

  'whois' {   # v5.1: code-controlled operator lookup (no password column) for erp-bridge.ps1 resolve/bind
    if($Name){
      $cond = 'LTRIM(RTRIM(yhmc))=' + (SqlLit $Name)
      if($Name -match '^[A-Za-z0-9_.-]{1,30}$'){ $cond += ' OR LTRIM(RTRIM(yhbh))=' + (SqlLit $Name) }
      $where = '(' + $cond + ')'
    } elseif($User -and $User -match '^[A-Za-z0-9_.-]{1,30}$'){
      $where = 'LTRIM(RTRIM(yhbh))=' + (SqlLit $User)
    } else { Write-Host 'usage: erp.ps1 whois -User <operator-bh> | -Name <display name> [-Database db]   (prints bh~name~perms~note)'; exit 1 }
    $rows = Invoke-ErpQuery ('SELECT LTRIM(RTRIM(yhbh)) + CHAR(126) + yhmc + CHAR(126) + CAST((SELECT COUNT(*) FROM xt_yhqx x WHERE LTRIM(RTRIM(x.bh))=LTRIM(RTRIM(y.yhbh)) AND x.qx=1) AS varchar) + CHAR(126) + ISNULL(bz, '''') FROM xt_yh y WHERE ' + $where) $Database 50
    foreach($r in $rows){ Write-Host $r }
  }

  'perms' {
    if(-not $User){ Write-Host 'usage: erp.ps1 perms -User <operator-bh> [-Database db]'; exit 1 }
    $rows = Invoke-ErpQuery ('SELECT a.cdbh + CHAR(126) + a.cdmc FROM xt_xtcd a WHERE EXISTS (SELECT 1 FROM xt_yhqx x WHERE x.cdbh=a.cdbh AND x.qx=1 AND LTRIM(RTRIM(x.bh))=' + (SqlLit $User) + ') ORDER BY a.cdbh') $Database 1000
    foreach($r in $rows){ if($r -match '^\[err'){ Write-Host $r } elseif($r -match '~'){ $f=$r -split '~'; Write-Host ($f[0] + '  ' + $f[1]) } }
    Write-Host ('--- ' + $User + ' @ ' + $Database)
  }

  'version' {
    $rows3 = Invoke-ErpQuery 'SELECT @@version' 'master'
    foreach($row in $rows3){ Write-Host $row }
  }

  'dbs' {
    $rows = Invoke-ErpQuery 'SELECT name + CHAR(126) + CAST(dbid AS varchar) FROM master..sysdatabases ORDER BY dbid' 'master' 30
    foreach($r in $rows){ if($r -match '~'){ $f=$r -split '~'; Write-Host ($f[1].PadRight(4) + $f[0]) } }
  }

  # ================= write commands (v3) =================
  # permit LIVE-checked per command; XACT_ABORT txn with in-txn guards; xt_rz audit
  # (success + FAILED rows); DRY-RUN default; -Commit applies.

  'user-add' {   # 010116
    Test-Permit '010116'
    if(-not $Pass -and $env:ERP_PASS){ $Pass = $env:ERP_PASS }   # v5.1: passwords off the command line
    if(-not $Target -or -not $Name -or -not $Pass){ Write-Host 'usage: erp.ps1 user-add <bh> -Name <name> (-Pass <pw> | $env:ERP_PASS) [-Commit]'; exit 1 }
    if($Pass -and -not $env:ERP_PASS){ Write-Host '[warn] -Pass on the command line is recorded in the PowerShell event log - prefer $env:ERP_PASS' }
    if($Target -ne $Target.Trim()){ Write-Host '[reject] operator id has leading/trailing spaces (shadow-account guard)'; exit 1 }
    if($script:ProtectedOps -contains $Target){ Write-Host ('[reject] protected operator ' + $Target); exit 1 }
    $stmts = @(
      ('INSERT xt_yh(yhbh, yhmc, yhmm, cjrq) VALUES(' + (SqlLit $Target) + ', ' + (SqlLit $Name) + ', ' + (SqlLit $Pass) + ', GETDATE())')
      # every native operator carries an xt_yhgx row in group 'user' (38/38) + a dept group
      ('INSERT xt_yhgx(yhbh, zbh) VALUES(' + (SqlLit $Target) + ', ''user'')')
      ('IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''operator already exists'', 16, 1); ROLLBACK TRAN; RETURN END')
    )
    # v5.1: the verify line never echoes the password
    $verify = 'SELECT yhbh + CHAR(126) + yhmc + CHAR(126) + ''pw-set'' + CHAR(126) + CONVERT(varchar(10), cjrq, 120) FROM xt_yh WHERE LTRIM(RTRIM(yhbh))=' + (SqlLit $Target)
    Invoke-ErpWrite $stmts $verify '010116' $Database
  }

  'user-passwd' {   # 010116
    Test-Permit '010116'
    if(-not $NewPass -and $env:ERP_PASS){ $NewPass = $env:ERP_PASS }   # v5.1: passwords off the command line
    if(-not $Target -or -not $NewPass){ Write-Host 'usage: erp.ps1 user-passwd <bh> (-NewPass <pw> | $env:ERP_PASS) [-Commit]'; exit 1 }
    if($NewPass -and -not $env:ERP_PASS){ Write-Host '[warn] -NewPass on the command line is recorded in the PowerShell event log - prefer $env:ERP_PASS' }
    Test-ProtectedTarget $Target
    $stmts = @(
      ('UPDATE xt_yh SET yhmm=' + (SqlLit $NewPass) + ', xgrq=GETDATE() WHERE LTRIM(RTRIM(yhbh))=' + (SqlLit $Target))
      ('IF @@ROWCOUNT = 0 BEGIN RAISERROR(''no such operator'', 16, 1); ROLLBACK TRAN; RETURN END')
    )
    $verify = 'SELECT yhbh + CHAR(126) + ''pw-set'' + CHAR(126) + CONVERT(varchar(10), xgrq, 120) FROM xt_yh WHERE LTRIM(RTRIM(yhbh))=' + (SqlLit $Target)
    Invoke-ErpWrite $stmts $verify '010116' $Database
  }

  'user-del' {   # 010116
    Test-Permit '010116'
    if(-not $Target){ Write-Host 'usage: erp.ps1 user-del <bh> [-Commit]'; exit 1 }
    Test-ProtectedTarget $Target
    $stmts = @(
      ('DELETE FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $Target))
      ('DELETE FROM xt_yhgx WHERE LTRIM(RTRIM(yhbh))=' + (SqlLit $Target))
      ('DELETE FROM xt_yh WHERE LTRIM(RTRIM(yhbh))=' + (SqlLit $Target))
      ('IF @@ROWCOUNT = 0 BEGIN RAISERROR(''no such operator'', 16, 1); ROLLBACK TRAN; RETURN END')
    )
    $verify = 'SELECT CAST(COUNT(*) AS varchar) + CHAR(126) + ' + (SqlLit $Target) + ' FROM xt_yh WHERE LTRIM(RTRIM(yhbh))=' + (SqlLit $Target)
    Invoke-ErpWrite $stmts $verify '010116' $Database
  }

  'grant' {   # 010117  (-Cdbh 'ALL' | '0107*' | '010707')
    Test-Permit '010117'
    if(-not $Target -or -not $Cdbh){ Write-Host 'usage: erp.ps1 grant <bh> -Cdbh <cdbh|prefix*|ALL> [-Commit]'; exit 1 }
    Test-ProtectedTarget $Target
    $cond = '1=1'
    if($Cdbh -ne 'ALL'){
      if($Cdbh -match '^[0-9]{2,6}[\*%]$'){ $cond = 'cdbh LIKE ' + (SqlLit (($Cdbh -replace '[\*%]$','') + '%')) }
      elseif($Cdbh -match '^[0-9]{2,6}$'){ $cond = 'cdbh=' + (SqlLit $Cdbh) }
      else { Write-Host '[reject] bad -Cdbh (want 010707 / 0107* / ALL)'; exit 1 }
    }
    $stmts = @(
      ('DELETE FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $Target) + ' AND cdbh IN (SELECT cdbh FROM xt_xtcd WHERE ' + $cond + ')')
      ('INSERT xt_yhqx(bh, cdbh, lmc, qx, ks) SELECT ' + (SqlLit $Target) + ', cdbh, lmc, 1, 1 FROM xt_xtcd WHERE ' + $cond)
    )
    $verify = 'SELECT CAST(COUNT(*) AS varchar) FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $Target) + ' AND qx=1'
    Invoke-ErpWrite $stmts $verify '010117' $Database
  }

  'revoke' {   # 010117
    Test-Permit '010117'
    if(-not $Target -or -not $Cdbh){ Write-Host 'usage: erp.ps1 revoke <bh> -Cdbh <cdbh|prefix*|ALL> [-Commit]'; exit 1 }
    Test-ProtectedTarget $Target
    $cond = '1=1'
    if($Cdbh -ne 'ALL'){
      if($Cdbh -match '^[0-9]{2,6}[\*%]$'){ $cond = 'cdbh LIKE ' + (SqlLit (($Cdbh -replace '[\*%]$','') + '%')) }
      elseif($Cdbh -match '^[0-9]{2,6}$'){ $cond = 'cdbh=' + (SqlLit $Cdbh) }
      else { Write-Host '[reject] bad -Cdbh'; exit 1 }
    }
    $stmts = @(
      ('DELETE FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $Target) + ' AND cdbh IN (SELECT cdbh FROM xt_xtcd WHERE ' + $cond + ')')
      ('INSERT xt_yhqx(bh, cdbh, lmc, qx, ks) SELECT ' + (SqlLit $Target) + ', cdbh, lmc, 0, 1 FROM xt_xtcd WHERE ' + $cond)
    )
    $verify = 'SELECT CAST(COUNT(*) AS varchar) + CHAR(126) + CAST(SUM(qx) AS varchar) FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $Target)
    Invoke-ErpWrite $stmts $verify '010117' $Database
  }

  'po-new' {   # 010707  -Client <client_no> -Items "item:qty[:price];..."
    Test-Permit '010707'
    if(-not $Client -or -not $Items){ Write-Host 'usage: erp.ps1 po-new -Client <client_no> -Items "item:qty:price;item:qty:price" [-MoneyCode RMB] [-TaxRate 13] [-DeptNo d] [-StockMan name] [-Commit]'; exit 1 }
    $Client = $Client.Trim()
    $rows = ConvertFrom-Items $Items
    # native PB client fills stock_man on 100% of POs and uses NAMES (yhmc), not operator ids
    $sess1 = Require-Session
    if(-not $StockMan){ $StockMan = $sess1.yhmc }
    if($DeliveryDate){
      try { $null = [DateTime]::ParseExact($DeliveryDate, 'yyyy-MM-dd', $null) } catch { Write-Host '[reject] -DeliveryDate must be yyyy-MM-dd'; exit 1 }
      $ddLit = (SqlLit $DeliveryDate)
    } else {
      Write-Host '[warn] native POs fill per-line delivery_date 100% - supply -DeliveryDate yyyy-MM-dd or the PO will be invisible to delivery-date reports'
      $ddLit = 'NULL'
    }
    $hdrCols = 'stock_no, client_no, stock_date, make_man, make_date, status, money_code'
    $hdrVals = '@no, ' + (SqlLit $Client) + ', GETDATE(), ' + (SqlLit $sess1.yhmc) + ', GETDATE(), ''新单'', ' + (SqlLit $(if($MoneyCode){ $MoneyCode } else { 'RMB' }))
    if($DeptNo){ $hdrCols += ', dept_no'; $hdrVals += ', ' + (SqlLit $DeptNo) }
    $hdrCols += ', stock_man'; $hdrVals += ', ' + (SqlLit $StockMan)
    # 2026-12-02 operator rule: 单价 must be the 现行价 (tax-inclusive), 价税金额 and the order total
    # must always be written. VAT in force is 13% (2026-12-02 柯尚水 corrected the earlier 17%).
    $tr = $(if($TaxRate -ge 0){ $TaxRate } else { 13 })
    $hdrCols += ', tax_rate'; $hdrVals += ', ' + (NumLit $tr)
    # 现行价 = jc_itemdata.price_plan (the price the desktop price picker offers; tax-inclusive).
    # -Items may omit the price (:qty only) -> 现行价 is used. When it is 0/blank the line keeps
    # 单价/金额/价税金额 empty instead of inventing a number, and a warning names the lines.
    $inList = (($rows | ForEach-Object { SqlLit $_.item }) -join ',')
    $planPrice = @{}
    $pOut = Invoke-ErpQuery ('SELECT item_no + CHAR(126) + CAST(ISNULL(price_plan,0) AS varchar(30)) FROM jc_itemdata WHERE item_no IN (' + $inList + ')') $Database 500
    foreach($ln in $pOut){
      $tf = $ln -split '~'
      if($tf.Count -ge 2){
        $v = 0.0
        if([double]::TryParse($tf[1].Trim(), [ref]$v)){ $planPrice[$tf[0].Trim()] = $v }
      }
    }
    $stmts = @()
    $stmts += 'DECLARE @no varchar(10)'
    $stmts += 'SELECT @no = CAST(YEAR(GETDATE()) AS varchar) + RIGHT(''000000'' + CAST(ISNULL(MAX(CAST(RIGHT(RTRIM(stock_no), 6) AS int)), 0) + 1 AS varchar), 6) FROM cg_stock_master WITH (UPDLOCK, HOLDLOCK) WHERE stock_no LIKE CAST(YEAR(GETDATE()) AS varchar) + ''%'' AND LEN(RTRIM(stock_no)) = 10 AND RIGHT(RTRIM(stock_no), 6) NOT LIKE ''%[^0-9]%'' COLLATE Chinese_PRC_BIN'
    $stmts += 'INSERT cg_stock_master(' + $hdrCols + ') VALUES(' + $hdrVals + ')'
    $stmts += 'IF EXISTS (SELECT 1 FROM cg_stock_detail d WHERE d.stock_no=@no) BEGIN RAISERROR(''doc numbering collision - retry'', 16, 1); ROLLBACK TRAN; RETURN END'
    $n = 0
    $noPrice = @()
    foreach($r in $rows){
      $n++
      $quoted = $r.price
      if($quoted -le 0 -and $planPrice.ContainsKey($r.item)){ $quoted = $planPrice[$r.item] }
      if($quoted -gt 0){
        # native convention (2026003240-3244): price_tax = quoted tax-inclusive 现行价,
        # price = 现行价 / (1+tax_rate/100) (13% -> /1.13), money = qty*price, sum_money = qty*price_tax
        $pt    = [Math]::Round($quoted, 4)
        $pex   = $(if($tr -gt 0){ [Math]::Round($quoted / (1.0 + $tr / 100.0), 4) } else { $pt })
        $money = [Math]::Round($r.qty * $pex, 2)
        $sum   = [Math]::Round($r.qty * $pt, 2)
        $tax   = [Math]::Round($sum - $money, 2)
        $stmts += 'INSERT cg_stock_detail(stock_no, record, item_no, amount, delivery_amount, price, price_tax, money, tax_money, sum_money, stock_type, delivery_date, status) VALUES(@no, ' + $n + ', ' + (SqlLit $r.item) + ', ' + (NumLit $r.qty) + ', 0, ' + (NumLit $pex) + ', ' + (NumLit $pt) + ', ' + (NumLit $money) + ', ' + (NumLit $tax) + ', ' + (NumLit $sum) + ', ''生产采购'', ' + $ddLit + ', ''新单'')'
      } else {
        $noPrice += $r.item
        $stmts += 'INSERT cg_stock_detail(stock_no, record, item_no, amount, delivery_amount, stock_type, delivery_date, status) VALUES(@no, ' + $n + ', ' + (SqlLit $r.item) + ', ' + (NumLit $r.qty) + ', 0, ''生产采购'', ' + $ddLit + ', ''新单'')'
      }
    }
    if($noPrice.Count -gt 0){ Write-Host ('[warn] 无现行价 (price_plan=0) - 单价/金额/价税金额 留空，需在桌面补: ' + ($noPrice -join ', ')) }
    # ghost-item guard: every line must reference an existing jc_itemdata row
    $stmts += 'IF EXISTS (SELECT 1 FROM cg_stock_detail d WHERE d.stock_no=@no AND NOT EXISTS (SELECT 1 FROM jc_itemdata i WHERE i.item_no=d.item_no)) BEGIN RAISERROR(''unknown item_no in -Items (check jc_itemdata)'', 16, 1); ROLLBACK TRAN; RETURN END'
    # v4: ghost-supplier guard (audit P2: -Client was never checked against cg_supply_info)
    $stmts += 'IF NOT EXISTS (SELECT 1 FROM cg_supply_info WHERE client_no=' + (SqlLit $Client) + ') BEGIN RAISERROR(''unknown -Client supplier (check cg_supply_info)'', 16, 1); ROLLBACK TRAN; RETURN END'
    # 总价 = 价税合计 (sum of detail 价税金额), falling back to 金额 for lines without a price
    $stmts += 'UPDATE cg_stock_master SET sum_money = (SELECT ISNULL(SUM(ISNULL(sum_money, money)), 0) FROM cg_stock_detail WHERE stock_no = @no) WHERE stock_no = @no'
    $verify = 'SELECT @no + CHAR(126) + RTRIM(status) + CHAR(126) + CAST(sum_money AS varchar) FROM cg_stock_master WHERE stock_no=@no'
    Invoke-ErpWrite $stmts $verify '010707' $Database
  }

  'po-status' {   # 010708 confirm / 010711 cancel - only 新单 docs, exactly once
    if(-not $Target){ Write-Host 'usage: erp.ps1 po-status <stock_no> -Status <confirmed|cancelled> [-Commit]'; exit 1 }
    $st = $Status; if(-not $st){ $st = 'confirmed' }
    $map = @{ confirmed = @('010708', '已确认', 'ok_man', 'ok_date'); cancelled = @('010711', '已取消', 'over_man', 'over_date') }
    if(-not $map.ContainsKey($st)){ Write-Host '[reject] -Status must be confirmed|cancelled'; exit 1 }
    $m = $map[$st]
    Test-Permit $m[0]
    $stmts = @(
      ('UPDATE cg_stock_master SET status=' + (SqlLit $m[1]) + ', ' + $m[2] + '=' + (SqlLit (Require-Session).yhmc) + ', ' + $m[3] + '=GETDATE() WHERE stock_no=' + (SqlLit $Target) + ' AND status=''新单''')
      ('IF @@ROWCOUNT = 0 BEGIN RAISERROR(''doc is not 新单 (or not found) - cannot change status'', 16, 1); ROLLBACK TRAN; RETURN END')
    )
    $verify = 'SELECT stock_no + CHAR(126) + RTRIM(status) + CHAR(126) + RTRIM(ISNULL(ok_man, ''-'')) + CHAR(126) + RTRIM(ISNULL(over_man, ''-'')) FROM cg_stock_master WHERE stock_no=' + (SqlLit $Target)
    Invoke-ErpWrite $stmts $verify $m[0] $Database
  }

  'stock-new' {   # warehouse doc; doc-number pool: s* for receipts (1xxx), f* for issues (2xxx) - matches PB history
    if($Items -and $ItemsFile){ Write-Host '[reject] specify either -Items or -ItemsFile, not both'; exit 1 }
    if(-not $Event -or (-not $Items -and -not $ItemsFile) -or -not $Warehouse){ Write-Host 'usage: erp.ps1 stock-new -Event <event_no> -Warehouse <wh> (-Items "item:qty[:price[:location[:order_no[:plan_xh]]]];..." | -ItemsFile <utf8-path>) [-PoNo po] [-DjNo ext] [-DeptNo d] [-ByMan name] [-Location default-bin] [-Commit]'; exit 1 }
    $cdbh = Get-EventCdbh $Event
    Test-Permit $cdbh
    $Warehouse = $Warehouse.Trim()
    if($Location){ $Location = $Location.Trim() }
    if($PoNo){ $PoNo = $PoNo.Trim() }
    $itemsSource = $Items
    if($ItemsFile){
      if(-not (Test-Path -LiteralPath $ItemsFile -PathType Leaf)){ Write-Host ('[reject] -ItemsFile not found: ' + $ItemsFile); exit 1 }
      $fi = Get-Item -LiteralPath $ItemsFile
      if($fi.Length -gt 2097152){ Write-Host ('[reject] -ItemsFile exceeds 2MB limit: ' + $fi.Length); exit 1 }
      $itemsSource = [System.IO.File]::ReadAllText($fi.FullName, [System.Text.Encoding]::UTF8)
    }
    $rows = ConvertFrom-Items $itemsSource
    $pfx = $(if([int]$Event -lt 2000){ 's' } else { 'f' })
    # v5 native conventions (kcgl_w.pbd + 2026 native docs): kd_man holds NAMES (yhmc);
    # h_date is date-only and i_date = entry time; is_tzd='n' on every stock doc
    $hdrCols = 'id, event_no, sf_flag, is_tzd, warehouse, kd_man, h_date, i_date, status'
    $hdrVals = '@id, e.event_no, ''' + $pfx + ''', ''n'', ' + (SqlLit $Warehouse) + ', ' + (SqlLit (Require-Session).yhmc) + ', CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120)), GETDATE(), ''新单'''
    if($DjNo){ Test-Cp936Field 'DjNo' $DjNo 20; $hdrCols += ', dj_no'; $hdrVals += ', ' + (SqlLit $DjNo) }
    if($DeptNo){ Test-Cp936Field 'DeptNo' $DeptNo 16; $hdrCols += ', dept_no'; $hdrVals += ', ' + (SqlLit $DeptNo) }
    if($ByMan){ Test-Cp936Field 'ByMan' $ByMan 20; $hdrCols += ', by_man'; $hdrVals += ', ' + (SqlLit $ByMan) }
    # h_amount (planned qty) is only set on PO/plan-driven events; 1011/2003/2005/2007/2015 lines are NULL natively
    $hasH = @('1001', '1002', '1004', '2009', '2013', '2001', '2002') -contains $Event.Trim()
    $stmts = New-Object 'System.Collections.Generic.List[string]'
    $stmts.Add('DECLARE @id varchar(10)')
    $stmts.Add('SELECT @id = ''' + $pfx + ''' + CAST(YEAR(GETDATE()) AS varchar) + RIGHT(''00000'' + CAST(ISNULL(MAX(CAST(SUBSTRING(id, 6, 5) AS int)), 0) + 1 AS varchar), 5) FROM kc_account_master WITH (UPDLOCK, HOLDLOCK) WHERE id LIKE ''' + $pfx + ''' + CAST(YEAR(GETDATE()) AS varchar) + ''%'' AND LEN(RTRIM(id)) = 10 AND SUBSTRING(id, 6, 5) NOT LIKE ''%[^0-9]%'' COLLATE Chinese_PRC_BIN')
    $stmts.Add('INSERT kc_account_master(' + $hdrCols + ') SELECT @id, ' + (($hdrVals -split ', ', 2)[1]) + ' FROM kc_event_type e WHERE e.event_no=' + (SqlLit $Event))
    $stmts.Add('IF @@ROWCOUNT = 0 BEGIN RAISERROR(''unknown event_no ' + $Event + ''', 16, 1); ROLLBACK TRAN; RETURN END')
    $stmts.Add('IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=@id) BEGIN RAISERROR(''doc numbering collision - retry'', 16, 1); ROLLBACK TRAN; RETURN END')
    $n = 0
    foreach($r in $rows){
      $n++
      # native lines never leave location NULL - most events store the item_no itself as the bin
      $loc = $(if($r.location){ $r.location } elseif($Location){ $Location } else { $r.item })
      $ord = $(if($r.order_no){ $r.order_no } elseif($PoNo){ $PoNo } else { '' })
      $hv = $(if($hasH){ NumLit $r.qty } else { 'NULL' })
      Test-Cp936Field 'item_no' $r.item 40
      Test-Cp936Field 'location' $loc 40
      if($ord){ Test-Cp936Field 'order_no' $ord 20 }
      $line = 'INSERT kc_account_detail(id, xh, item_no, location, h_amount, amount'
      $lvals = '@id, ' + $n + ', ' + (SqlLit $r.item) + ', ' + (SqlLit $loc) + ', ' + $hv + ', ' + (NumLit $r.qty)
      if($r.has_price){
        $line += ', price, money'
        $lvals += ', ' + (NumLit $r.price) + ', ' + (NumLit ([Math]::Round($r.qty * $r.price, 4)))
      }
      if($ord){ $line += ', order_no'; $lvals += ', ' + (SqlLit $ord) }
      if($r.plan){ $line += ', plan_xh'; $lvals += ', ' + (SqlLit $r.plan) }
      $stmts.Add($line + ') VALUES(' + $lvals + ')')
    }
    # 2026-11-28: plan-line references (6th -Items field). Fills the three columns the desktop
    # "组件需求清单" screen derives from kc_mrp: order_no (order), custom2 (order product m_item_no),
    # custom4 (component f_item_no); plan_no stays empty as on native docs.
    if($rows | Where-Object { $_.plan }){
      $stmts.Add('UPDATE d SET d.order_no = m.order_no, d.custom2 = m.m_item_no, d.custom4 = m.f_item_no FROM kc_account_detail d JOIN kc_mrp m ON RTRIM(CAST(m.id AS varchar(20))) = RTRIM(CAST(d.plan_xh AS varchar(20))) WHERE d.id=@id AND ISNULL(RTRIM(CAST(d.plan_xh AS varchar(20))), '''') <> ''''')
      $stmts.Add('IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=@id AND ISNULL(RTRIM(CAST(d.plan_xh AS varchar(20))), '''') <> '''' AND NOT EXISTS (SELECT 1 FROM kc_mrp m WHERE RTRIM(CAST(m.id AS varchar(20))) = RTRIM(CAST(d.plan_xh AS varchar(20))) AND RTRIM(m.item_no) = RTRIM(d.item_no))) BEGIN RAISERROR(''plan reference (kc_mrp.id) not found, or its item_no differs from the line - check the 6th -Items field'', 16, 1); ROLLBACK TRAN; RETURN END')
    }
    # ghost-item guard
    $stmts.Add('IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=@id AND NOT EXISTS (SELECT 1 FROM jc_itemdata i WHERE i.item_no=d.item_no)) BEGIN RAISERROR(''unknown item_no in -Items (check jc_itemdata)'', 16, 1); ROLLBACK TRAN; RETURN END')
    # v5 reference guards: the warehouse must exist and -DeptNo must be a real rs_dept code (7 chars, e.g. 010501)
    $stmts.Add('IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse=' + (SqlLit $Warehouse) + ') BEGIN RAISERROR(''unknown -Warehouse (check kc_warehouse)'', 16, 1); ROLLBACK TRAN; RETURN END')
    if($DeptNo){ $stmts.Add('IF NOT EXISTS (SELECT 1 FROM rs_dept WHERE dept_no=' + (SqlLit $DeptNo) + ') BEGIN RAISERROR(''unknown -DeptNo (check rs_dept, e.g. 010501)'', 16, 1); ROLLBACK TRAN; RETURN END') }
    # 1001 receipt against a PO: inherit supplier + order refs from the PO header
    if($PoNo -and $Event -eq '1001'){
      # v4: ghost-PO guard (audit P2: -PoNo was never checked against cg_stock_master)
      $stmts.Add('IF NOT EXISTS (SELECT 1 FROM cg_stock_master WHERE stock_no=' + (SqlLit $PoNo) + ') BEGIN RAISERROR(''unknown -PoNo purchase order (check cg_stock_master)'', 16, 1); ROLLBACK TRAN; RETURN END')
      $stmts.Add('UPDATE m SET m.client_no = p.client_no FROM kc_account_master m JOIN cg_stock_master p ON p.stock_no=' + (SqlLit $PoNo) + ' WHERE m.id=@id')
    }
    $verify = 'SELECT @id + CHAR(126) + RTRIM(m.event_no) + CHAR(126) + CAST(m.sf_flag AS varchar) + CHAR(126) + RTRIM(m.status) + CHAR(126) + CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@id) AS varchar) + CHAR(126) + RTRIM(ISNULL(m.client_no, ''-'')) + CHAR(126) + CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@id AND ISNULL(RTRIM(CAST(plan_xh AS varchar(20))), '''') <> '''') AS varchar) + CHAR(126) + CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@id AND ISNULL(RTRIM(order_no), '''') <> '''') AS varchar) + CHAR(126) + CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@id AND ISNULL(RTRIM(custom2), '''') <> '''') AS varchar) + CHAR(126) + CAST(ISNULL((SELECT SUM(amount) FROM kc_account_detail WHERE id=@id), 0) AS varchar) FROM kc_account_master m WHERE m.id=@id'
    Invoke-ErpWrite ($stmts.ToArray()) $verify $cdbh $Database
  }

  'po-inbound-new' {   # atomic PO receive (cg_accept_account) + 1001 inbound draft (kc_account_master/detail with plan_no/plan_xh), status='新单' (audit on desktop ERP 011006)
    if(-not $PoNo -or -not $Items -or -not $Warehouse -or -not $DjNo){ Write-Host 'usage: erp.ps1 po-inbound-new -PoNo <po> -Warehouse <wh> -DjNo <delivery_no> -Items "po_xh:qty[:location];..." [-DeptNo 0111] [-Remark "..."] [-AllowOver] [-AllowLocMismatch] [-Commit -Note "..."]'; exit 1 }
    Test-Permit '010718'
    Test-Permit '011001'
    $PoNo = $PoNo.Trim()
    $Warehouse = $Warehouse.Trim()
    $DjNo = $DjNo.Trim()
    Test-Cp936Field 'DjNo' $DjNo 30
    if($Remark -and $Remark.Trim()){ Test-Cp936Field 'Remark' $Remark.Trim() 0 }
    $djShort = Truncate-Cp936 $DjNo 10
    $deptUse = $(if($DeptNo -and $DeptNo.Trim()){ $DeptNo.Trim() } else { '0111' })
    $remarkUse = Truncate-Cp936 $(if($Remark -and $Remark.Trim()){ $Remark.Trim() } else { '采购单号:' + $PoNo }) 100
    $accRemark = Truncate-Cp936 $(if($Remark -and $Remark.Trim()){ $Remark.Trim() } else { 'AI采购收货:' + (Require-Session).bh }) 60
    $opName = (Require-Session).yhmc
    $parsedLines = @()
    $seenXh = @{}
    foreach($part in ($Items -split ';')){
      $t = $part.Trim()
      if(-not $t){ continue }
      $f = $t -split ':'
      if($f.Count -lt 2 -or $f.Count -gt 3){ Write-Host ('[err] invalid -Items segment (expected po_xh:qty[:location]): ' + $t); exit 1 }
      $xhInt = 0
      if(-not [int]::TryParse($f[0].Trim(), [ref]$xhInt) -or $xhInt -le 0){ Write-Host ('[err] invalid po_xh: ' + $f[0]); exit 1 }
      if($seenXh.ContainsKey($xhInt)){ Write-Host ('[err] duplicate po_xh in -Items: ' + $xhInt); exit 1 }
      $seenXh[$xhInt] = $true
      $qtyVal = 0.0
      if(-not [double]::TryParse($f[1].Trim(), [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$qtyVal) -or $qtyVal -le 0){ Write-Host ('[err] invalid qty: ' + $f[1]); exit 1 }
      $locVal = $(if($f.Count -ge 3){ $f[2].Trim() } else { '' })
      $parsedLines += [pscustomobject]@{ xh = $xhInt; qty = [Math]::Round($qtyVal, 4); loc = $locVal }
    }
    if($parsedLines.Count -eq 0){ Write-Host '[err] -Items cannot be empty'; exit 1 }
    $stmts = @()
    $stmts += 'DECLARE @accept_no varchar(10)'
    $stmts += 'DECLARE @rkd_id varchar(10)'
    $stmts += 'DECLARE @yr varchar(4)'
    $stmts += 'SET @yr = CAST(YEAR(GETDATE()) AS varchar(4))'
    $stmts += 'IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse=' + (SqlLit $Warehouse) + ') BEGIN RAISERROR(''unknown -Warehouse (check kc_warehouse)'', 16, 1); ROLLBACK TRAN; RETURN END'
    $stmts += 'IF NOT EXISTS (SELECT 1 FROM rs_dept WHERE dept_no=' + (SqlLit $deptUse) + ') BEGIN RAISERROR(''unknown -DeptNo (check rs_dept)'', 16, 1); ROLLBACK TRAN; RETURN END'
    $stmts += 'IF NOT EXISTS (SELECT 1 FROM cg_stock_master WITH (UPDLOCK, HOLDLOCK) WHERE stock_no=' + (SqlLit $PoNo) + ' AND RTRIM(ISNULL(status,''''))=''已确认'') BEGIN RAISERROR(''PO not found or status is not 已确认'', 16, 1); ROLLBACK TRAN; RETURN END'
    $stmts += 'IF EXISTS (SELECT 1 FROM kc_account_master m WITH (UPDLOCK, HOLDLOCK) JOIN cg_stock_master p WITH (UPDLOCK, HOLDLOCK) ON p.stock_no=' + (SqlLit $PoNo) + ' WHERE m.event_no=''1001'' AND m.dj_no=' + (SqlLit $djShort) + ' AND m.client_no=p.client_no AND RTRIM(ISNULL(m.status,'''')) IN (''新单'',''审核'') AND m.i_date >= DATEADD(day, -30, GETDATE())) BEGIN RAISERROR(''duplicate 1001 dj_no already exists for this supplier within 30 days'', 16, 1); ROLLBACK TRAN; RETURN END'
    $stmts += 'SELECT @accept_no = @yr + RIGHT(''000000'' + CAST(ISNULL(MAX(CAST(SUBSTRING(accept_no, 5, 6) AS int)), 0) + 1 AS varchar(6)), 6) FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE SUBSTRING(accept_no, 1, 4) = @yr AND LEN(RTRIM(accept_no)) = 10 AND SUBSTRING(accept_no, 5, 6) NOT LIKE ''%[^0-9]%'' COLLATE Chinese_PRC_BIN'
    $stmts += 'SELECT @rkd_id = ''s'' + @yr + RIGHT(''00000'' + CAST(ISNULL(MAX(CAST(SUBSTRING(id, 6, 5) AS int)), 0) + 1 AS varchar(5)), 5) FROM kc_account_master WITH (UPDLOCK, HOLDLOCK) WHERE SUBSTRING(id, 1, 5) = ''s'' + @yr AND LEN(RTRIM(id)) = 10 AND SUBSTRING(id, 6, 5) NOT LIKE ''%[^0-9]%'' COLLATE Chinese_PRC_BIN'
    $stmts += 'IF EXISTS (SELECT 1 FROM kc_account_detail WHERE id=@rkd_id) BEGIN RAISERROR(''1001 doc numbering collision - retry'', 16, 1); ROLLBACK TRAN; RETURN END'
    $stmts += 'INSERT kc_account_master(id, dj_no, event_no, sf_flag, is_tzd, warehouse, client_no, dept_no, kd_man, h_date, i_date, by_man, status, remark) SELECT @rkd_id, ' + (SqlLit $djShort) + ', ''1001'', ''s'', ''n'', ' + (SqlLit $Warehouse) + ', p.client_no, ' + (SqlLit $deptUse) + ', ' + (SqlLit $opName) + ', CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120)), GETDATE(), '''', ''新单'', ' + (SqlLit $remarkUse) + ' FROM cg_stock_master p WHERE RTRIM(p.stock_no)=' + (SqlLit $PoNo)
    $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''failed to insert kc_account_master'', 16, 1); ROLLBACK TRAN; RETURN END'
    $n = 0
    foreach($ln in $parsedLines){
      $n++
      $xh = $ln.xh
      $qv = NumLit $ln.qty
      if($ln.loc){ Test-Cp936Field 'location' $ln.loc 40 }
      $stmts += 'IF NOT EXISTS (SELECT 1 FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) WHERE stock_no=' + (SqlLit $PoNo) + ' AND record=' + $xh + ' AND RTRIM(ISNULL(status,'''')) NOT IN (''已完成'',''已取消'',''中止'',''关闭'')) BEGIN RAISERROR(''PO line ' + $xh + ' not found or already closed'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'IF EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE stock_no=' + (SqlLit $PoNo) + ' AND stock_xh=' + $xh + ' AND RTRIM(ISNULL(custom2,''''))=' + (SqlLit $DjNo) + ') BEGIN RAISERROR(''duplicate delivery note already received for PO line ' + $xh + ''', 16, 1); ROLLBACK TRAN; RETURN END'
      if(-not $AllowOver){
        $stmts += 'IF EXISTS (SELECT 1 FROM cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) WHERE d.stock_no=' + (SqlLit $PoNo) + ' AND d.record=' + $xh + ' AND ' + $qv + ' > (ISNULL(d.amount,0) - ISNULL(d.delivery_amount,0) - ISNULL((SELECT SUM(ISNULL(a.should_amount,0)) FROM cg_accept_account a WITH (UPDLOCK, HOLDLOCK) WHERE a.stock_no=d.stock_no AND a.stock_xh=d.record AND RTRIM(ISNULL(a.status,'''')) IN (''新单'',''可入库'',''检验'') AND ISNULL(a.should_amount,0) > 0), 0) + 0.0001)) BEGIN RAISERROR(''over-delivery blocked on PO line ' + $xh + ' (pass -AllowOver to override)'', 16, 1); ROLLBACK TRAN; RETURN END'
      }
      $stmts += 'IF (SELECT COUNT(*) FROM kc_kczz k JOIN cg_stock_detail d ON k.item_no=d.item_no WHERE d.stock_no=' + (SqlLit $PoNo) + ' AND d.record=' + $xh + ' AND k.warehouse=' + (SqlLit $Warehouse) + ') > 1 BEGIN RAISERROR(''multi-location kc_kczz redline blocked on PO line ' + $xh + ''', 16, 1); ROLLBACK TRAN; RETURN END'
      if($ln.loc -and (-not $AllowLocMismatch)){
        $stmts += 'IF EXISTS (SELECT 1 FROM kc_kczz k JOIN cg_stock_detail d ON k.item_no=d.item_no WHERE d.stock_no=' + (SqlLit $PoNo) + ' AND d.record=' + $xh + ' AND k.warehouse=' + (SqlLit $Warehouse) + ' AND RTRIM(ISNULL(k.location,'''')) <> '''' AND UPPER(RTRIM(k.location)) <> UPPER(' + (SqlLit $ln.loc) + ')) BEGIN RAISERROR(''location mismatch with existing kc_kczz.location on PO line ' + $xh + ''', 16, 1); ROLLBACK TRAN; RETURN END'
      }
      $stmts += 'INSERT cg_accept_account(accept_no, record, client_no, stock_no, stock_xh, accept_date, item_no, unit, price, money_code, should_amount, fact_amount, refuse_amount, amount, money, check_info, check_man, check_date, check_result, store_no, store_man, stock_man, invoice_bz, status, remark, custom2) SELECT @accept_no, ' + $n + ', m.client_no, m.stock_no, d.record, CONVERT(varchar(10), GETDATE(), 120), d.item_no, COALESCE(NULLIF(RTRIM(ISNULL(d.unit,'''')), ''''), RTRIM(ISNULL(i.unit,'''')), ''''), COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0), ISNULL(m.money_code,''''), ' + $qv + ', ' + $qv + ', 0, ' + $qv + ', ROUND(COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0) * ' + $qv + ', 2), '''', '''', NULL, ''y'', ' + (SqlLit $Warehouse) + ', ' + (SqlLit $opName) + ', ISNULL(m.stock_man,''''), ''n'', ''可入库'', ' + (SqlLit $accRemark) + ', ' + (SqlLit $DjNo) + ' FROM cg_stock_master m JOIN cg_stock_detail d ON m.stock_no=d.stock_no JOIN jc_itemdata i ON d.item_no=i.item_no WHERE m.stock_no=' + (SqlLit $PoNo) + ' AND d.record=' + $xh
      $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''failed to insert cg_accept_account line ' + $xh + ''', 16, 1); ROLLBACK TRAN; RETURN END'
      $locExpr = $(if($ln.loc){ SqlLit $ln.loc } else { 'COALESCE(NULLIF(RTRIM(ISNULL(k.location,'''')), ''''), NULLIF(RTRIM(ISNULL(i.whlocation,'''')), ''''), '''')' })
      $stmts += 'INSERT kc_account_detail(id, xh, item_no, location, order_no, h_amount, amount, price, money, plan_no, plan_xh, status) SELECT @rkd_id, ' + $n + ', d.item_no, ' + $locExpr + ', ' + (SqlLit $PoNo) + ', ' + $qv + ', ' + $qv + ', COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0), ROUND(COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0) * ' + $qv + ', 2), @accept_no, ' + $n + ', '''' FROM cg_stock_detail d JOIN jc_itemdata i ON d.item_no=i.item_no LEFT JOIN kc_kczz k ON k.warehouse=' + (SqlLit $Warehouse) + ' AND k.item_no=d.item_no WHERE d.stock_no=' + (SqlLit $PoNo) + ' AND d.record=' + $xh
      $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''failed to insert kc_account_detail line ' + $xh + ''', 16, 1); ROLLBACK TRAN; RETURN END'
    }
    $verify = 'SELECT RTRIM(@accept_no) + CHAR(126) + RTRIM(@rkd_id) + CHAR(126) + RTRIM(m.status) + CHAR(126) + CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@rkd_id) AS varchar) + CHAR(126) + RTRIM(ISNULL(m.client_no, ''-'')) + CHAR(126) + CAST(ISNULL((SELECT SUM(amount) FROM kc_account_detail WHERE id=@rkd_id), 0) AS varchar) + CHAR(126) + CAST(ISNULL((SELECT SUM(money) FROM kc_account_detail WHERE id=@rkd_id), 0) AS varchar) FROM kc_account_master m WHERE m.id=@rkd_id'
    Invoke-ErpWrite $stmts $verify '011001' $Database
  }

  'stock-audit' {   # audit doc + post to kc_kczz the way the PB client does (v5 native parity, 2026-11-26)
    # Native audit windows (kcgl_w.pbd w_rkd_sh / w_ckd_sh) post EVERY stock document with ONE
    # ledger statement keyed on (item_no, warehouse) - location is not part of the ledger key -
    # using the line's actual qty (amount); most events additionally write back PO / sales /
    # MRP / outside-processing tables or auto-create mirror docs (2003 -> 补领料自动入库).
    # The CLI therefore audits only reference-free docs of pure-ledger events and refuses the
    # rest with a reason: such docs are ordinary 新单 docs in the desktop ERP.
    if(-not $Target){ Write-Host 'usage: erp.ps1 stock-audit <doc-id> [-AllowNegative] [-Commit -Note "..."]'; exit 1 }
    $info = Invoke-ErpQuery ('SELECT RTRIM(ISNULL(m.event_no, '''')) + CHAR(126) + CAST(m.sf_flag AS varchar) + CHAR(126) + RTRIM(ISNULL(m.warehouse, '''')) + CHAR(126) + RTRIM(ISNULL(m.status, '''')) + CHAR(126) + ISNULL(RTRIM(m.is_tzd), '''') + CHAR(126) + ISNULL(RTRIM(m.is_movewh), '''') FROM kc_account_master m WHERE m.id=' + (SqlLit $Target)) $Database 3
    $line = @($info | Where-Object { $_ -match '~' } | Select-Object -First 1)
    if($line.Count -eq 0){ Write-Host ('[err] doc not found: ' + $Target); exit 1 }
    $f = $line[0] -split '~'
    $ev = $f[0].Trim(); $sf = $f[1].Trim(); $wh = $f[2].Trim(); $st = $f[3].Trim(); $tzd = $f[4].Trim(); $mvwh = $f[5].Trim()
    if($st -ne '新单'){ Write-Host ('[info] doc ' + $Target + ' status=' + $st + ' - only 新单 docs can be audited'); exit 0 }
    if($Warehouse -and $Warehouse -ne $wh){ Write-Host ('[reject] -Warehouse ' + $Warehouse + ' does not match doc warehouse ' + $wh + ' (doc value is always used)'); exit 1 }
    Get-EventCdbh $ev | Out-Null   # rejects transfer/bin-move events
    if($tzd -eq 'y' -or $mvwh -eq 'y'){ Write-Host '[reject] adjustment (is_tzd) / transfer (is_movewh) docs use location-keyed or two-sided posting - audit via desktop ERP'; exit 1 }
    $isIn = ($sf -eq '1' -or $sf -eq 's')
    # events whose native audit is a pure ledger posting (checked against the PB audit windows)
    $pure = @('1005', '1006', '1007', '1011', '1012', '1014', '2004', '2005', '2006', '2007', '2010', '2015', '2016')
    if($pure -notcontains $ev){
      $why = 'event is not on the CLI audit whitelist'
      if($ev -eq '2003'){ $why = 'native audit also auto-creates the 补领料自动入库 mirror (1011 -> 退料库) depending on item data' }
      elseif($ev -eq '1002' -or $ev -eq '2002'){ $why = 'native audit updates MRP / kc_ddjh and auto-creates over-/under-issue docs' }
      elseif(@('1001', '2009', '1013', '1004', '2013', '2014') -contains $ev){ $why = 'native audit writes back PO / outside-processing tables' }
      elseif($ev -eq '2001' -or $ev -eq '1010'){ $why = 'native audit writes sales order / send-account tables' }
      Write-Host ('[reject] event ' + $ev + ' is not audited via the CLI: ' + $why + ' - audit it in the desktop ERP'); exit 1
    }
    if($isIn){ Test-Permit '011006' } else { Test-Permit '011014' }
    $id = (SqlLit $Target); $whl = (SqlLit $wh); $op = (SqlLit (Require-Session).yhmc)
    # preview: every line with its current ledger rows / on-hand qty
    $prev = Invoke-ErpQuery ('SELECT RTRIM(d.item_no) + '' | qty '' + CAST(d.amount AS varchar) + '' | ledger rows '' + CAST((SELECT COUNT(*) FROM kc_kczz k WHERE k.item_no = d.item_no AND k.warehouse = ' + $whl + ') AS varchar) + '' | on hand '' + ISNULL((SELECT CAST(SUM(k.amount_now) AS varchar) FROM kc_kczz k WHERE k.item_no = d.item_no AND k.warehouse = ' + $whl + '), ''-'') FROM kc_account_detail d WHERE d.id=' + $id + ' ORDER BY d.xh') $Database 200
    Write-Host ('[preview] ' + $ev + ' ' + $(if($isIn){ 'receipt (+)' } else { 'issue (-)' }) + ' in warehouse ' + $wh + ':')
    foreach($p in $prev){ if($p -match ' \| '){ Write-Host ('  ' + $p.Trim()) } }
    $stmts = @()
    # claim the doc inside the transaction (TOCTOU guard: 0 rows = someone else audited it first)
    $stmts += 'UPDATE kc_account_master SET status=''审核'', auditing_man=' + $op + ', a_date=GETDATE() WHERE id=' + $id + ' AND status=''新单'''
    $stmts += 'IF @@ROWCOUNT = 0 BEGIN RAISERROR(''doc is not 新单 anymore (audited concurrently?) - nothing changed'', 16, 1); ROLLBACK TRAN; RETURN END'
    # reference guard: native audit has extra side effects per reference (PO, plan, lot, customer, ext. doc no.)
    $stmts += 'IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=' + $id + ' AND (ISNULL(RTRIM(d.order_no), '''') <> '''' OR ISNULL(RTRIM(d.plan_no), '''') <> '''' OR ISNULL(RTRIM(d.group_no), '''') <> '''')) OR EXISTS (SELECT 1 FROM kc_account_master m WHERE m.id=' + $id + ' AND (ISNULL(RTRIM(m.client_no), '''') <> '''' OR ISNULL(RTRIM(m.dj_no), '''') <> '''')) BEGIN RAISERROR(''doc carries order/plan/lot/customer/external-no references - native audit has extra side effects for them, audit via desktop ERP'', 16, 1); ROLLBACK TRAN; RETURN END'
    $stmts += 'IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=' + $id + ' AND NOT EXISTS (SELECT 1 FROM jc_itemdata i WHERE i.item_no=d.item_no)) BEGIN RAISERROR(''unknown item_no on doc (check jc_itemdata)'', 16, 1); ROLLBACK TRAN; RETURN END'
    # ledger multiplicity guard: natively there is ONE row per (item, warehouse) (only the tool
    # warehouse 20 keeps per-dept rows); a split item would be posted to ALL of its rows
    $stmts += 'IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=' + $id + ' AND (SELECT COUNT(*) FROM kc_kczz k WHERE k.item_no = d.item_no AND k.warehouse=' + $whl + ') > 1) BEGIN RAISERROR(''item has several kc_kczz rows in this warehouse (native audit would post to ALL of them) - merge them in the desktop bin-maintenance screen first'', 16, 1); ROLLBACK TRAN; RETURN END'
    $stmts += 'IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=' + $id + ' AND (d.amount IS NULL OR d.amount <= 0)) BEGIN RAISERROR(''doc line has NULL or non-positive amount - audit refused'', 16, 1); ROLLBACK TRAN; RETURN END'
    if($isIn){
      # RECEIPT: one statement keyed (item_no, warehouse) on d.amount (native never touches h_amount);
      # a missing ledger row is created like the native INSERT (bin = line location, which the CLI
      # defaults to the item_no; amount_allot/amount_in stay 0)
      $stmts += 'UPDATE k SET k.amount_now = ISNULL(k.amount_now, 0) + ISNULL(d.amount, 0), k.amount_ava = ISNULL(k.amount_ava, 0) + ISNULL(d.amount, 0), k.update_date = GETDATE(), k.last_in = GETDATE() FROM kc_kczz k JOIN kc_account_detail d ON d.item_no = k.item_no WHERE d.id=' + $id + ' AND k.warehouse=' + $whl
      $stmts += 'DECLARE @rc1 int; SET @rc1 = @@ROWCOUNT'
      $stmts += 'INSERT kc_kczz(item_no, warehouse, location, amount_now, amount_allot, amount_in, amount_ava, update_date, last_in, last_out) SELECT d.item_no, ' + $whl + ', ISNULL(NULLIF(RTRIM(d.location), ''''), d.item_no), SUM(ISNULL(d.amount, 0)), 0, 0, SUM(ISNULL(d.amount, 0)), GETDATE(), GETDATE(), GETDATE() FROM kc_account_detail d WHERE d.id=' + $id + ' AND NOT EXISTS (SELECT 1 FROM kc_kczz k WHERE k.item_no = d.item_no AND k.warehouse=' + $whl + ') GROUP BY d.item_no, d.location'
      $stmts += 'DECLARE @rc2 int; SET @rc2 = @@ROWCOUNT'
      $stmts += 'IF @rc1 + @rc2 <> (SELECT COUNT(*) FROM kc_account_detail WHERE id=' + $id + ') BEGIN RAISERROR(''stock ledger rows mismatch - aborted before any damage'', 16, 1); ROLLBACK TRAN; RETURN END'
    } else {
      # ISSUE: atomic conditional decrement keyed (item_no, warehouse) on d.amount - the guard IS the
      # update; a missing ledger row is refused (native would insert a negative row - that is a
      # data problem to fix with a receipt first, never by over-issuing)
      $negGuard = $(if($AllowNegative){ '' } else { ' AND ISNULL(k.amount_now, 0) >= ISNULL(d.amount, 0)' })
      if($AllowNegative){ Write-Host '[warn] -AllowNegative: over-issue allowed, ledger may go negative' }
      $stmts += 'UPDATE k SET k.amount_now = ISNULL(k.amount_now, 0) - ISNULL(d.amount, 0), k.amount_ava = ISNULL(k.amount_ava, 0) - ISNULL(d.amount, 0), k.update_date = GETDATE(), k.last_out = GETDATE() FROM kc_kczz k JOIN kc_account_detail d ON d.item_no = k.item_no WHERE d.id=' + $id + ' AND k.warehouse=' + $whl + $negGuard
      $stmts += 'DECLARE @rc3 int; SET @rc3 = @@ROWCOUNT'
      $stmts += 'IF @rc3 <> (SELECT COUNT(*) FROM kc_account_detail WHERE id=' + $id + ') BEGIN RAISERROR(''insufficient stock (or missing ledger row) for some line - audit refused'', 16, 1); ROLLBACK TRAN; RETURN END'
    }
    $verify = 'SELECT RTRIM(m.status) + CHAR(126) + RTRIM(ISNULL(m.auditing_man, ''-'')) + CHAR(126) + RTRIM(d.item_no) + CHAR(126) + CAST(d.amount AS varchar) + CHAR(126) + ISNULL((SELECT CAST(SUM(k.amount_now) AS varchar) FROM kc_kczz k WHERE k.item_no = d.item_no AND k.warehouse = m.warehouse), ''-'') + CHAR(126) + CAST((SELECT COUNT(*) FROM kc_kczz k WHERE k.item_no = d.item_no AND k.warehouse = m.warehouse) AS varchar) FROM kc_account_master m JOIN kc_account_detail d ON d.id = m.id WHERE m.id=' + $id + ' ORDER BY d.xh'
    Invoke-ErpWrite $stmts $verify $(if($isIn){ '011006' } else { '011014' }) $Database
  }

  'stock-check' {   # v5 read-only: ledger vs detail ledger with the ERP's own rule (proc_kczz_mxz_check)
    # qty_zz  = SUM(kc_kczz.amount_now) per (item, warehouse); warehouses 20/99 excluded like the proc
    # qty_mxz = opening kc_sfcyb 201303 + audited receipts - audited issues since 2013-04-01
    # usage: stock-check -Item <item_no> [-Warehouse wh]   |   stock-check [-Days 3]   (ledger changed recently)
    $days = $(if($Days){ [int]$Days } else { 3 })
    $since = (Get-Date).AddDays(-$days).ToString('yyyy-MM-dd')
    $where = $(if($Item){ 'k.item_no = ' + (SqlLit $Item.Trim()) } else { 'k.update_date >= ' + (SqlLit $since) })
    if($Warehouse){ $where += ' AND RTRIM(k.warehouse) = ' + (SqlLit $Warehouse.Trim()) }
    $aud = 'm.status = NCHAR(23457) + NCHAR(26680)'
    $side = 'SELECT d.item_no, m.warehouse, SUM(d.amount) AS qty FROM kc_account_detail d JOIN kc_account_master m ON m.id = d.id WHERE m.sf_flag = ''{0}'' AND ' + $aud + ' AND m.h_date >= ''2013-04-01'' GROUP BY d.item_no, m.warehouse'
    $sql = 'SELECT RTRIM(k.item_no) + '' | '' + RTRIM(k.warehouse) + '' | rows='' + CAST(COUNT(*) AS varchar) + '' | zz='' + CAST(SUM(ISNULL(k.amount_now, 0)) AS varchar) + '' | mxz='' + CAST(ISNULL(MAX(o.qty), 0) + ISNULL(MAX(s.qty), 0) - ISNULL(MAX(f.qty), 0) AS varchar) + '' | locs='' + MIN(RTRIM(k.location)) + CASE WHEN COUNT(*) > 1 THEN ''..'' + MAX(RTRIM(k.location)) ELSE '''' END FROM kc_kczz k LEFT JOIN (SELECT item_no, warehouse, SUM(qm_amount) AS qty FROM kc_sfcyb WHERE month_no = ''201303'' GROUP BY item_no, warehouse) o ON o.item_no = k.item_no AND o.warehouse = k.warehouse LEFT JOIN (' + ($side -f 's') + ') s ON s.item_no = k.item_no AND s.warehouse = k.warehouse LEFT JOIN (' + ($side -f 'f') + ') f ON f.item_no = k.item_no AND f.warehouse = k.warehouse WHERE ' + $where + ' AND RTRIM(k.warehouse) NOT IN (''20'', ''99'') GROUP BY k.item_no, k.warehouse ORDER BY k.item_no, k.warehouse'
    $rows = Invoke-ErpQuery $sql $Database 20000
    $n = 0; $bad = 0
    foreach($r in $rows){
      if($r -match '^\[(err|denied)'){ Write-Host $r; continue }
      if($r -notmatch ' \| rows='){ continue }
      $n++
      $f = $r.Trim() -split ' \| '
      $nr = [int](($f[2] -split '=')[1]); $zz = [double](($f[3] -split '=')[1]); $mx = [double](($f[4] -split '=')[1])
      $flag = 'ok'
      if([Math]::Abs($zz - $mx) -gt 0.0001){ $flag = 'MISMATCH'; $bad++ }
      if($nr -gt 1){ $flag += ' MULTI-ROW'; $bad++ }
      Write-Host ($r.Trim() + '  => ' + $flag)
    }
    Write-Host ('[stock-check] ' + $n + ' item/warehouse rows checked, ' + $bad + ' problem(s)')
  }

  'item-new' {   # 010403
    Test-Permit '010403'
    if(-not $Item -or -not $Name){ Write-Host 'usage: erp.ps1 item-new -Item <item_no> -Name <name> [-Type 1] [-Spec xhgg] [-Unit u] [-Warehouse 01] [-Commit]'; exit 1 }
    if($Item -ne $Item.Trim()){ Write-Host '[reject] item_no has leading/trailing spaces'; exit 1 }
    # native rows: item_type + is_check 100% filled, item_status='在生产' 99%, default warehouse 97% ('01')
    if(-not $Type){ Write-Host '[warn] native items fill item_type 100% (class codes 0-9/11/G/A) - supply -Type or item queries will miss it' }
    $cols = @('item_no', 'item_name'); $vals = @( (SqlLit $Item), (SqlLit $Name) )
    if($Type){ $cols += 'item_type'; $vals += (SqlLit $Type) }
    if($Spec){ $cols += 'xhgg'; $vals += (SqlLit $Spec) }
    if($Unit){ $cols += 'unit'; $vals += (SqlLit $Unit) }
    $cols += 'is_check'; $vals += (SqlLit 'n')   # IQC flag: 'n' on ~90% of native rows
    $cols += 'item_status'; $vals += (SqlLit '在生产')
    $cols += 'warehouse'; $vals += (SqlLit $(if($Warehouse){ $Warehouse } else { '01' }))
    $stmts = @( 'INSERT jc_itemdata(' + ($cols -join ', ') + ') VALUES(' + ($vals -join ', ') + ')' )
    $verify = 'SELECT item_no + CHAR(126) + RTRIM(item_name) + CHAR(126) + RTRIM(ISNULL(xhgg, ''-'')) + CHAR(126) + RTRIM(ISNULL(item_type, ''-'')) + CHAR(126) + RTRIM(ISNULL(warehouse, ''-'')) FROM jc_itemdata WHERE item_no=' + (SqlLit $Item)
    Invoke-ErpWrite $stmts $verify '010403' $Database
  }

  'bom-add' {   # 010408  -Item <parent> -Sub <child> -Amount n
    Test-Permit '010408'
    if(-not $Item -or -not $Sub -or $Amount -le 0){ Write-Host 'usage: erp.ps1 bom-add -Item <parent> -Sub <child> -Amount <qty-per-unit> [-Commit]'; exit 1 }
    $stmts = @(
      ('IF NOT EXISTS (SELECT 1 FROM jc_itemdata WHERE item_no=' + (SqlLit $Item) + ') OR NOT EXISTS (SELECT 1 FROM jc_itemdata WHERE item_no=' + (SqlLit $Sub) + ') BEGIN RAISERROR(''parent or child item_no not in jc_itemdata'', 16, 1); ROLLBACK TRAN; RETURN END')
      ('DELETE FROM jc_bom WHERE f_item_no=' + (SqlLit $Item) + ' AND item_no=' + (SqlLit $Sub))
      # tag_cost stays NULL - all 47,691 native rows are NULL, never 'N'
      ('INSERT jc_bom(f_item_no, item_no, amount) VALUES(' + (SqlLit $Item) + ', ' + (SqlLit $Sub) + ', ' + (NumLit $Amount) + ')')
    )
    $verify = 'SELECT f_item_no + CHAR(126) + item_no + CHAR(126) + CAST(amount AS varchar) FROM jc_bom WHERE f_item_no=' + (SqlLit $Item) + ' AND item_no=' + (SqlLit $Sub)
    Invoke-ErpWrite $stmts $verify '010408' $Database
  }

  'bom-del' {   # 010408
    Test-Permit '010408'
    if(-not $Item){ Write-Host 'usage: erp.ps1 bom-del -Item <parent> [-Sub <child>] [-Commit]'; exit 1 }
    $w = 'f_item_no=' + (SqlLit $Item); if($Sub){ $w += ' AND item_no=' + (SqlLit $Sub) }
    $stmts = @(
      ('DELETE FROM jc_bom WHERE ' + $w)
      ('IF @@ROWCOUNT = 0 BEGIN RAISERROR(''no such BOM line'', 16, 1); ROLLBACK TRAN; RETURN END')
    )
    $verify = 'SELECT CAST(COUNT(*) AS varchar) + CHAR(126) + ' + (SqlLit $Item) + ' FROM jc_bom WHERE f_item_no=' + (SqlLit $Item)
    Invoke-ErpWrite $stmts $verify '010408' $Database
  }

  'supplier-new' {   # 010415
    Test-Permit '010415'
    if(-not $Client -or -not $Name){ Write-Host 'usage: erp.ps1 supplier-new -Client <client_no> -Name <name> [-Type 001] [-Area 002] [-Commit]'; exit 1 }
    if($Client -ne $Client.Trim()){ Write-Host '[reject] client_no has leading/trailing spaces'; exit 1 }
    # native rows fill client_type + stock_area 100% (dict codes like 001/002, region names like 杭州)
    if(-not $Type -or -not $Area){ Write-Host '[warn] native suppliers fill client_type & stock_area 100% - supply -Type <code> -Area <code|region>' }
    $cols = @('client_no', 'client_name'); $vals = @( (SqlLit $Client), (SqlLit $Name) )
    if($Type){ $cols += 'client_type'; $vals += (SqlLit $Type) }
    if($Area){ $cols += 'stock_area'; $vals += (SqlLit $Area) }
    $stmts = @( 'INSERT cg_supply_info(' + ($cols -join ', ') + ') VALUES(' + ($vals -join ', ') + ')' )
    $verify = 'SELECT client_no + CHAR(126) + RTRIM(client_name) + CHAR(126) + RTRIM(ISNULL(client_type,''-'')) + CHAR(126) + RTRIM(ISNULL(stock_area,''-'')) FROM cg_supply_info WHERE client_no=' + (SqlLit $Client)
    Invoke-ErpWrite $stmts $verify '010415' $Database
  }

  'exec' {   # raw transactional SQL, admin only (010116), dry-run by default.
    # v5 interlock: on 2026-11-26 the agent used exec under the admin session to patch its own
    # document header. exec is interactive maintenance only - it refuses unless the caller's
    # shell opts in explicitly (ERP_CLI_EXEC=1) and never under the protected operator (mll);
    # the WeCom bot must never set that.
    if($env:ERP_CLI_EXEC -ne '1'){ Write-Host '[reject] exec is locked: interactive maintenance only (never from the WeCom bot)'; exit 1 }
    # -Sql is split on ';' and EVERY statement passes the whitelist (a smuggled
    # second statement used to bypass it); SELECT...INTO is rejected outright.
    Test-Permit '010116'
    if(-not $Sql){ Write-Host 'usage: erp.ps1 exec -Sql "INSERT/UPDATE/DELETE ..." [-Commit]  (runs inside XACT_ABORT transaction)'; exit 1 }
    $parts = @(Split-SqlStatementsRaw $Sql)
    if($parts.Count -eq 0){ Write-Host '[reject] empty -Sql'; exit 1 }
    # v5.1: identity / permission / audit tables have dedicated guarded commands
    # (user-*, grant, revoke, stock-check reads the ledger) - raw SQL never touches them
    foreach($p in $parts){ if((Get-SqlSafeText $p) -match '\bxt_(yh|yhqx|rz)\b'){ Write-Host '[reject] exec refuses identity/permission/audit tables (xt_yh, xt_yhqx, xt_rz) - use user-add/user-passwd/grant/revoke'; exit 1 } }
    Invoke-ErpWrite $parts ('SELECT CAST(@@ROWCOUNT AS varchar) + CHAR(126) + ''rows''') '010116' $Database
  }

  'tx-plan' {   # thin SQL transaction transport; SQL & validation live in erp_sql.py
    $txRaw = ''
    if($PlanFile){
      if(-not (Test-Path -LiteralPath $PlanFile -PathType Leaf)){ Write-Host '[reject] -PlanFile not found or not a file'; exit 1 }
      $txItem = Get-Item -LiteralPath $PlanFile
      if($txItem.Length -le 0 -or $txItem.Length -gt 524288){ Write-Host '[reject] -PlanFile must be 1..524288 bytes'; exit 1 }
      $txRaw = [System.IO.File]::ReadAllText($txItem.FullName, [System.Text.Encoding]::UTF8)
    } else {
      Write-Host 'usage: erp.ps1 tx-plan -PlanFile <path> [-Database <db>] -SessionFile <sf> [-Commit -Note "..."]'; exit 1
    }
    try { $txReq = $txRaw | ConvertFrom-Json }
    catch { Write-Host ('[reject] invalid tx-plan JSON: ' + $_.Exception.Message); exit 1 }

    $txOp = $(if($null -ne $txReq.PSObject.Properties['op'] -and $null -ne $txReq.op){ ([string]$txReq.op).Trim().ToLower() } else { '' })
    if(-not $txOp -or $txOp -notmatch '^[a-z0-9][a-z0-9_-]{0,39}$'){ Write-Host '[reject] invalid tx-plan op'; exit 1 }
    $script:TxPlanOp = $txOp

    $txMenus = @()
    if($null -ne $txReq.PSObject.Properties['menu_cdbhs'] -and $null -ne $txReq.menu_cdbhs){
      foreach($mc in @($txReq.menu_cdbhs)){ $txMenus += ([string]$mc).Trim() }
    } elseif($null -ne $txReq.PSObject.Properties['menu_cdbh'] -and $null -ne $txReq.menu_cdbh){
      $txMenus += ([string]$txReq.menu_cdbh).Trim()
    }
    if($txMenus.Count -lt 1 -or $txMenus.Count -gt 10){ Write-Host '[reject] tx-plan menu_cdbhs must have 1..10 items'; exit 1 }
    foreach($mc in $txMenus){
      if($mc -notmatch '^\d{6}$'){ Write-Host ('[reject] invalid menu_cdbh: ' + $mc); exit 1 }
    }

    if($null -eq $txReq.PSObject.Properties['stmts'] -or $null -eq $txReq.stmts){ Write-Host '[reject] tx-plan stmts is required'; exit 1 }
    $txStmts = @()
    foreach($st in @($txReq.stmts)){
      $sStr = $(if($null -ne $st){ [string]$st } else { '' })
      if(-not $sStr.Trim()){ Write-Host '[reject] tx-plan stmts contains empty statement'; exit 1 }
      $txStmts += $sStr
    }
    if($txStmts.Count -lt 1 -or $txStmts.Count -gt 1000){ Write-Host '[reject] tx-plan stmts must have 1..1000 items'; exit 1 }

    $txVerify = $(if($null -ne $txReq.PSObject.Properties['verify_sql'] -and $null -ne $txReq.verify_sql){ ([string]$txReq.verify_sql).Trim() } else { '' })
    if(-not $txVerify){ Write-Host '[reject] tx-plan verify_sql is required'; exit 1 }

    $txTarget = $(if($null -ne $txReq.PSObject.Properties['target'] -and $null -ne $txReq.target){ ([string]$txReq.target).Trim() } else { '' })
    if($txTarget.Length -gt 120){ $txTarget = $txTarget.Substring(0, 120) }
    $Target = $txTarget
    if(-not $Note -and $null -ne $txReq.PSObject.Properties['note'] -and $null -ne $txReq.note){
      $Note = ([string]$txReq.note).Trim()
    }

    # --- Pre-session transport-level guardrails (cannot be bypassed by Python caller) ---
    $hasCommentOutsideLit = {
      param([string]$sqlText)
      $i = 0; $n = $sqlText.Length
      while($i -lt $n){
        $c = $sqlText[$i]
        if($c -eq "'"){
          $i++
          while($i -lt $n){
            if($sqlText[$i] -eq "'"){
              if($i + 1 -lt $n -and $sqlText[$i + 1] -eq "'"){ $i += 2; continue }
              $i++; break
            }
            $i++
          }
          continue
        }
        if($c -eq '-' -and $i + 1 -lt $n -and $sqlText[$i + 1] -eq '-'){ return $true }
        if($c -eq '/' -and $i + 1 -lt $n -and $sqlText[$i + 1] -eq '*'){ return $true }
        if($c -eq '*' -and $i + 1 -lt $n -and $sqlText[$i + 1] -eq '/'){ return $true }
        $i++
      }
      return $false
    }

    foreach($st in $txStmts){
      if(& $hasCommentOutsideLit $st){ Write-Host '[reject] tx-plan forbids SQL comments outside literals'; exit 1 }
    }
    if(& $hasCommentOutsideLit $txVerify){ Write-Host '[reject] tx-plan verify_sql forbids SQL comments outside literals'; exit 1 }

    $touchesYhqx = $false
    $touchesRestricted = $false
    foreach($st in $txStmts){
      $sf = Get-SqlSafeText $st
      if($sf -match '(?i)\bxt_yhqx\b'){ $touchesYhqx = $true }
      if($sf -match '(?i)\b(xt_yh|xt_yhgx|yhmm|sysxlogins|syslogins)\b'){ $touchesRestricted = $true }
    }
    $verifySafe = Get-SqlSafeText $txVerify
    if($verifySafe -match '(?i)\bxt_yhqx\b'){ $touchesYhqx = $true }
    if($verifySafe -match '(?i)\b(xt_yh|xt_yhgx|yhmm|sysxlogins|syslogins)\b'){ $touchesRestricted = $true }
    if($touchesRestricted){
      Write-Host '[reject] tx-plan forbids referencing xt_yh/xt_yhgx/yhmm/sysxlogins/syslogins'; exit 1
    }

    $script:TxPlanPermFlowGrantAllowed = $false
    if($touchesYhqx){
      if($txOp -ne 'grant' -and $txOp -ne 'revoke'){ Write-Host '[reject] tx-plan touching xt_yhqx only allows op=grant/revoke'; exit 1 }
      if($txMenus.Count -ne 1 -or $txMenus[0] -ne '010117'){ Write-Host '[reject] tx-plan touching xt_yhqx requires menu_cdbhs=["010117"] only'; exit 1 }
      if(-not $txTarget -or $txTarget -notmatch '^[A-Za-z0-9._-]{1,20}$'){ Write-Host '[reject] tx-plan touching xt_yhqx requires valid target operator'; exit 1 }
      Test-ProtectedTarget $txTarget
      if($txStmts.Count -ne 2){ Write-Host '[reject] tx-plan grant/revoke requires exact 2-statement whitelist shape'; exit 1 }
      if($txStmts[0].Contains('{{') -or $txStmts[0].Contains('}}') -or $txStmts[1].Contains('{{') -or $txStmts[1].Contains('}}') -or $txVerify.Contains('{{') -or $txVerify.Contains('}}')){
        Write-Host '[reject] tx-plan grant/revoke forbids placeholders'; exit 1
      }
      $bhRe = [regex]::Escape((SqlLit $txTarget))
      $condRe = '(1=1|cdbh=''[0-9]{2,6}''|cdbh LIKE ''[0-9]{2,6}%'')'
      $qxWant = $(if($txOp -eq 'grant'){ '1' } else { '0' })
      $m0 = [regex]::Match($txStmts[0].Trim(), '^DELETE FROM xt_yhqx WHERE LTRIM\(RTRIM\(bh\)\)=' + $bhRe + ' AND cdbh IN \(SELECT cdbh FROM xt_xtcd WHERE (?<cond>' + $condRe + ')\)$')
      $m1 = [regex]::Match($txStmts[1].Trim(), '^INSERT xt_yhqx\(bh, cdbh, lmc, qx, ks\) SELECT ' + $bhRe + ', cdbh, lmc, ' + $qxWant + ', 1 FROM xt_xtcd WHERE (?<cond>' + $condRe + ')$')
      if(-not ($m0.Success -and $m1.Success -and ($m0.Groups['cond'].Value -ceq $m1.Groups['cond'].Value))){
        Write-Host '[reject] tx-plan grant/revoke statement shape rejected by whitelist'; exit 1
      }
      $vRe = $(if($txOp -eq 'grant'){
        '^SELECT CAST\(COUNT\(\*\) AS varchar\) FROM xt_yhqx WHERE LTRIM\(RTRIM\(bh\)\)=' + $bhRe + ' AND qx=1$'
      } else {
        '^SELECT CAST\(COUNT\(\*\) AS varchar\) \+ CHAR\(126\) \+ CAST\(ISNULL\(SUM\(qx\), 0\) AS varchar\) FROM xt_yhqx WHERE LTRIM\(RTRIM\(bh\)\)=' + $bhRe + '$'
      })
      if(-not [regex]::IsMatch($txVerify.Trim(), $vRe)){
        Write-Host '[reject] tx-plan grant/revoke verify_sql rejected by whitelist'; exit 1
      }
      if($txOp -eq 'grant'){
        $script:TxPlanPermFlowGrantAllowed = $true
      }
    }

    # --- Live session & menu permit check ---
    $sess1 = Require-Session
    if(-not $PSBoundParameters.ContainsKey('Database') -or -not $Database){ $Database = $sess1.db }
    if($Database.Trim().ToLower() -ne $sess1.db.Trim().ToLower()){
      Write-Host ('[reject] write commands are bound to the session database (' + $sess1.db + ') - run login -Database ' + $Database + ' to write there'); exit 3
    }
    $menuInList = (($txMenus | ForEach-Object { SqlLit $_ }) -join ',')
    $permRows = Invoke-ErpQuery ('SELECT cdbh FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $sess1.bh) + ' AND cdbh IN (' + $menuInList + ') AND qx=1 AND ks=1 ORDER BY cdbh') $sess1.db 20
    $hitSet = @{}
    foreach($ln in $permRows){
      $t = ([string]$ln).Trim()
      if($t -match '^\d{6}$'){ $hitSet[$t] = $true }
    }
    $rzCdbh = ''
    foreach($mc in $txMenus){
      if($hitSet.ContainsKey($mc)){ $rzCdbh = $mc; break }
    }
    if(-not $rzCdbh){
      Write-Host ('[denied] operator ' + $sess1.bh + ' lacks visible permit (qx=1, ks=1) for menu ' + ($txMenus -join '/') + ' (live check)'); exit 3
    }

    # --- Session placeholder substitution outside SQL literals (prevents operator spoofing & quote injection) ---
    $script:TxTmpYhmcLit = ''
    $script:TxTmpBhLit = ''
    $resolvePlaceholders = {
      param([string]$sqlText)
      $sb = New-Object System.Text.StringBuilder
      $i = 0; $n = $sqlText.Length
      while($i -lt $n){
        if($sqlText[$i] -eq "'"){
          [void]$sb.Append("'"); $i++
          while($i -lt $n){
            $ch = $sqlText[$i]; [void]$sb.Append($ch); $i++
            if($ch -eq "'"){
              if($i -lt $n -and $sqlText[$i] -eq "'"){ [void]$sb.Append("'"); $i++; continue }
              break
            }
          }
          continue
        }
        if($i + 20 -le $n -and $sqlText.Substring($i, 20) -ceq '{{SESSION_YHMC_LIT}}'){
          if(-not $script:TxTmpYhmcLit){
            $yhmcVal = $(if($null -ne $sess1.PSObject.Properties['yhmc'] -and $null -ne $sess1.yhmc){ ([string]$sess1.yhmc).Trim() } else { '' })
            if(-not $yhmcVal){ Write-Host ('[reject] session yhmc is empty for operator ' + $sess1.bh); exit 1 }
            $script:TxTmpYhmcLit = SqlLit $yhmcVal
          }
          [void]$sb.Append($script:TxTmpYhmcLit); $i += 20; continue
        }
        if($i + 18 -le $n -and $sqlText.Substring($i, 18) -ceq '{{SESSION_BH_LIT}}'){
          if(-not $script:TxTmpBhLit){
            $bhVal = $(if($null -ne $sess1.PSObject.Properties['bh'] -and $null -ne $sess1.bh){ ([string]$sess1.bh).Trim() } else { '' })
            if(-not $bhVal){ Write-Host '[reject] session bh is empty'; exit 1 }
            $script:TxTmpBhLit = SqlLit $bhVal
          }
          [void]$sb.Append($script:TxTmpBhLit); $i += 18; continue
        }
        [void]$sb.Append($sqlText[$i]); $i++
      }
      $resolved = $sb.ToString()
      if((Get-SqlSafeText $resolved) -match '\{\{[A-Z0-9_]+\}\}'){
        Write-Host ('[reject] unresolved placeholder in tx-plan: ' + $Matches[0]); exit 1
      }
      return $resolved
    }
    $finalStmts = @()
    foreach($st in $txStmts){ $finalStmts += (& $resolvePlaceholders $st) }
    $finalVerify = (& $resolvePlaceholders $txVerify)

    Invoke-ErpWrite $finalStmts $finalVerify $rzCdbh $Database
  }

  'plan-new' {   # 010601 计划录入 (kc_ddjh) Draft-Only batch insert
    Test-Permit '010601'
    $sess1 = Require-Session
    if($Database -and $Database -ne $sess1.db){ Write-Host ('[reject] write commands are bound to the session database (' + $sess1.db + ')'); exit 3 }
    $ksRows = Invoke-ErpQuery ('SELECT CAST(COUNT(*) AS varchar) FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $sess1.bh) + ' AND cdbh=''010601'' AND qx=1 AND ks=1') $sess1.db 3
    $ksOk = @($ksRows | Where-Object { $_ -match '^\d+$' })
    if(-not ($ksOk.Count -gt 0 -and [int]$ksOk[0] -ge 1)){ Write-Host ('[denied] operator ' + $sess1.bh + ' menu 010601 is hidden/disabled (ks<>1)'); exit 3 }
    if(-not $PlanJsonB64){ Write-Host 'usage: erp.ps1 plan-new -PlanJsonB64 <base64-utf8-json> [-Commit -Note "..."]'; exit 1 }
    try {
      $rawJson = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($PlanJsonB64))
      $plan = $rawJson | ConvertFrom-Json
    } catch {
      Write-Host ('[reject] invalid -PlanJsonB64: ' + $_.Exception.Message); exit 1
    }
    $orderNo = $(if($null -ne $plan.order_no){ ([string]$plan.order_no).Trim() } else { '' })
    $jhrqStr = $(if($null -ne $plan.jhrq){ ([string]$plan.jhrq).Trim() } else { '' })
    $xsgj    = $(if($null -ne $plan.xsgj){ ([string]$plan.xsgj).Trim() } else { '' })
    $cNo     = $(if($null -ne $plan.client_no){ ([string]$plan.client_no).Trim() } else { '' })
    $cName   = $(if($null -ne $plan.client_name){ ([string]$plan.client_name).Trim() } else { '' })
    $scdw    = $(if($null -ne $plan.scdw){ ([string]$plan.scdw).Trim() } else { '' })
    $planItems = @($plan.items)
    if(-not $orderNo -or -not $jhrqStr -or $planItems.Count -eq 0){ Write-Host '[reject] order_no, jhrq and non-empty items are required'; exit 1 }
    if($planItems.Count -gt 50){ Write-Host '[reject] too many items (max 50)'; exit 1 }
    try { $null = [DateTime]::ParseExact($jhrqStr, 'yyyy-MM-dd', $null) } catch { Write-Host '[reject] jhrq must be yyyy-MM-dd'; exit 1 }
    Test-Cp936Field 'order_no' $orderNo 20
    Test-Cp936Field 'xsgj' $xsgj 40
    Test-Cp936Field 'client_no' $cNo 10
    Test-Cp936Field 'client_name' $cName 80
    Test-Cp936Field 'scdw' $scdw 20
    $Target = $orderNo
    if(-not $Note -and $null -ne $plan.note){ $Note = ([string]$plan.note).Trim() }
    if($Note){ Test-Cp936Field 'note' $Note 200 }
    $seenItems = @{}
    $cleanItems = @()
    foreach($it in $planItems){
      $ino = $(if($null -ne $it.item_no){ ([string]$it.item_no).Trim().ToUpper() } else { '' })
      if(-not $ino -or $ino -notmatch '^[A-Za-z0-9][A-Za-z0-9_./-]{0,39}$'){ Write-Host ('[reject] invalid item_no: ' + $ino); exit 1 }
      if($seenItems.ContainsKey($ino)){ Write-Host ('[reject] duplicate item_no in batch: ' + $ino); exit 1 }
      $seenItems[$ino] = $true
      $qty = 0.0
      if(-not [double]::TryParse([string]$it.scsl, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$qty) -or $qty -le 0){
        Write-Host ('[reject] invalid scsl for ' + $ino); exit 1
      }
      $prc = 0.0
      if($null -ne $it.price -and ([string]$it.price).Trim() -ne ''){
        if(-not [double]::TryParse([string]$it.price, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$prc) -or $prc -lt 0){
          Write-Host ('[reject] invalid price for ' + $ino); exit 1
        }
      }
      $amt = [Math]::Round($qty * $prc, 2)
      $rmk = $(if($null -ne $it.remark){ ([string]$it.remark).Trim() } else { '' })
      $omt = $(if($null -ne $it.order_mt){ ([string]$it.order_mt).Trim() } else { '' })
      Test-Cp936Field 'item_no' $ino 40
      Test-Cp936Field 'remark' $rmk 200
      Test-Cp936Field 'order_mt' $omt 100
      $cleanItems += [pscustomobject]@{ item_no = $ino; scsl = [Math]::Round($qty, 2); price = [Math]::Round($prc, 4); xs_money = $amt; remark = $rmk; order_mt = $omt }
    }
    $inList = (($cleanItems | ForEach-Object { SqlLit $_.item_no }) -join ',')
    $srcMap = @{}
    $sOut = Invoke-ErpQuery ('SELECT UPPER(RTRIM(item_no)) + CHAR(126) + RTRIM(ISNULL(item_source,'''')) FROM jc_itemdata WHERE item_no IN (' + $inList + ')') $sess1.db 200
    foreach($ln in $sOut){
      $tf = $ln -split '~'
      if($tf.Count -ge 2){ $srcMap[$tf[0].Trim().ToUpper()] = $tf[1].Trim() }
    }
    foreach($ci in $cleanItems){
      if(-not $srcMap.ContainsKey($ci.item_no)){ Write-Host ('[reject] unknown item_no in jc_itemdata: ' + $ci.item_no); exit 1 }
    }
    $ordLit   = SqlLit $orderNo
    $jhrqLit  = SqlLit $jhrqStr
    $xsgjLit  = $(if($xsgj){ SqlLit $xsgj } else { 'NULL' })
    $cNoLit   = $(if($cNo){ SqlLit $cNo } else { 'NULL' })
    $cNameLit = $(if($cName){ SqlLit $cName } else { 'NULL' })
    $scdwLit  = $(if($scdw){ SqlLit $scdw } else { 'NULL' })
    $manLit   = SqlLit $sess1.yhmc
    $stmts = @()
    $stmts += 'IF EXISTS (SELECT 1 FROM kc_ddjh WITH (UPDLOCK, HOLDLOCK) WHERE order_no=' + $ordLit + ' AND item_no IN (' + $inList + ')) BEGIN RAISERROR(''duplicate (order_no, item_no) already exists in kc_ddjh'', 16, 1); ROLLBACK TRAN; RETURN END'
    foreach($ci in $cleanItems){
      $srcLit = $(if($srcMap[$ci.item_no]){ SqlLit $srcMap[$ci.item_no] } else { 'NULL' })
      $rmkLit = $(if($ci.remark){ SqlLit $ci.remark } else { 'NULL' })
      $omtLit = $(if($ci.order_mt){ SqlLit $ci.order_mt } else { 'NULL' })
      $stmts += 'INSERT kc_ddjh(order_no, item_no, item_source, client_no, client_name, xsgj, scsl, price, xs_money, jhrq, wcsl, status, scdw, input_date, input_man, remark, order_mt, is_sfybj) VALUES(' + $ordLit + ', ' + (SqlLit $ci.item_no) + ', ' + $srcLit + ', ' + $cNoLit + ', ' + $cNameLit + ', ' + $xsgjLit + ', ' + (NumLit $ci.scsl) + ', ' + (NumLit $ci.price) + ', ' + (NumLit $ci.xs_money) + ', ' + $jhrqLit + ', 0, ''新单'', ' + $scdwLit + ', GETDATE(), ' + $manLit + ', ' + $rmkLit + ', ' + $omtLit + ', ''n'')'
    }
    $stmts += 'IF EXISTS (SELECT 1 FROM kc_ddjh d WHERE d.order_no=' + $ordLit + ' AND d.item_no IN (' + $inList + ') AND NOT EXISTS (SELECT 1 FROM jc_itemdata i WHERE i.item_no=d.item_no)) BEGIN RAISERROR(''unknown item_no in kc_ddjh insert'', 16, 1); ROLLBACK TRAN; RETURN END'
    $verifySql = 'SELECT ''NUVO_PLAN_ROW~'' + REPLACE(REPLACE(REPLACE(RTRIM(order_no),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + UPPER(RTRIM(item_no)) + ''~'' + REPLACE(REPLACE(REPLACE(RTRIM(ISNULL(item_source,'''')),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + CAST(ISNULL(scsl,0) AS varchar(30)) + ''~'' + ISNULL(CONVERT(varchar(10), jhrq, 120), '''') + ''~'' + REPLACE(REPLACE(REPLACE(RTRIM(ISNULL(status,'''')),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + REPLACE(REPLACE(REPLACE(RTRIM(ISNULL(input_man,'''')),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~END'' FROM kc_ddjh WHERE order_no=' + $ordLit + ' AND item_no IN (' + $inList + ') ORDER BY item_no'
    Invoke-ErpWrite $stmts $verifySql '010601' $Database
  }

  'po-confirm' {
    if(-not $PoJsonB64){ Write-Host 'usage: erp.ps1 po-confirm -PoJsonB64 <base64-utf8-json> [-Database newnuvo] -SessionFile <sf> [-Commit]'; exit 1 }
    if($PoJsonB64.Length -gt 24000){ Write-Host '[reject] PoJsonB64 exceeds max size (24000 chars)'; exit 1 }
    try {
      $jsonBytes = [System.Convert]::FromBase64String($PoJsonB64)
      $jsonText = [System.Text.Encoding]::UTF8.GetString($jsonBytes)
      $poReq = $jsonText | ConvertFrom-Json
    } catch {
      Write-Host ('[reject] invalid PoJsonB64: ' + $_.Exception.Message); exit 1
    }
    $stage = [string]$poReq.stage
    if($stage){ $stage = $stage.Trim().ToLower() }
    if($stage -eq 'buyer_confirm'){
      $cdbh = '010707'
      $fromStatus = '新单'
      $toStatus = '采购员确认'
      $isAudit = $false
    } elseif($stage -eq 'audit_confirm'){
      $cdbh = '010708'
      $fromStatus = '采购员确认'
      $toStatus = '已确认'
      $isAudit = $true
    } else {
      Write-Host ('[reject] invalid stage: ' + $stage + ' (allowed: buyer_confirm, audit_confirm)'); exit 1
    }
    $rawNos = @($poReq.po_nos)
    if($rawNos.Count -lt 1 -or $rawNos.Count -gt 50){ Write-Host '[reject] po_nos must have 1..50 items'; exit 1 }
    $cleanNos = @()
    $seenNos = @{}
    foreach($pn in $rawNos){
      $pStr = [string]$pn
      if($pStr){ $pStr = $pStr.Trim() }
      if(-not $pStr -or $pStr -notmatch '^[A-Za-z0-9._-]{1,10}$'){
        Write-Host ('[reject] bad po_no: ' + $pStr); exit 1
      }
      if($seenNos.ContainsKey($pStr)){
        Write-Host ('[reject] duplicate po_no: ' + $pStr); exit 1
      }
      $seenNos[$pStr] = $true
      $cleanNos += $pStr
    }
    $poNote = [string]$poReq.note
    if($poNote -and $poNote.Trim().Length -gt 0){ $Note = $poNote.Trim() }
    $sess1 = Require-Session
    if(-not $PSBoundParameters.ContainsKey('Database') -or -not $Database){ $Database = $sess1.db }
    if($Database.Trim().ToLower() -ne $sess1.db.Trim().ToLower()){
      Write-Host ('[reject] database mismatch: requested ' + $Database + ' vs session ' + $sess1.db); exit 1
    }
    Test-Permit $cdbh
    $ksRows = Invoke-ErpQuery ('SELECT CAST(COUNT(*) AS varchar) FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $sess1.bh) + ' AND cdbh=' + (SqlLit $cdbh) + ' AND qx=1 AND ks=1') $sess1.db 3
    $ksOk = @($ksRows | Where-Object { $_ -match '^\d+$' })
    if(-not ($ksOk.Count -gt 0 -and [int]$ksOk[0] -ge 1)){
      Write-Host ('[denied] operator ' + $sess1.bh + ' lacks visible permit (ks=1) for menu ' + $cdbh + ' (live check)'); exit 3
    }
    $invCult = [Globalization.CultureInfo]::InvariantCulture
    $decStyles = [Globalization.NumberStyles]::AllowLeadingSign -bor [Globalization.NumberStyles]::AllowDecimalPoint
    $hasExpCnt = ($null -ne $poReq.PSObject.Properties['expected_line_count'] -and $null -ne $poReq.expected_line_count)
    $hasExpAmt = ($null -ne $poReq.PSObject.Properties['expected_total_amount'] -and $null -ne $poReq.expected_total_amount -and ([string]$poReq.expected_total_amount).Trim() -ne '')
    $hasExpQty = ($null -ne $poReq.PSObject.Properties['expected_total_qty'] -and $null -ne $poReq.expected_total_qty -and ([string]$poReq.expected_total_qty).Trim() -ne '')
    if($Commit -and (-not $hasExpCnt -or -not $hasExpAmt -or -not $hasExpQty)){
      Write-Host '[reject] -Commit requires expected_line_count, expected_total_amount, and expected_total_qty'; exit 1
    }
    $expLineCnt = 0; $expTotAmt = [decimal]0; $expTotQty = [decimal]0
    if($hasExpCnt){
      if(-not [int]::TryParse([string]$poReq.expected_line_count, [ref]$expLineCnt) -or $expLineCnt -lt 1){
        Write-Host '[reject] invalid expected_line_count'; exit 1
      }
    }
    if($hasExpAmt){
      if(-not [decimal]::TryParse(([string]$poReq.expected_total_amount).Trim(), $decStyles, $invCult, [ref]$expTotAmt) -or $expTotAmt -lt 0){
        Write-Host '[reject] invalid expected_total_amount'; exit 1
      }
    }
    if($hasExpQty){
      if(-not [decimal]::TryParse(([string]$poReq.expected_total_qty).Trim(), $decStyles, $invCult, [ref]$expTotQty) -or $expTotQty -lt 0){
        Write-Host '[reject] invalid expected_total_qty'; exit 1
      }
    }
    $inList = ($cleanNos | ForEach-Object { SqlLit $_ }) -join ','
    $expectedCnt = $cleanNos.Count
    $fromLit = SqlLit $fromStatus
    $toLit = SqlLit $toStatus
    $manLit = SqlLit $sess1.yhmc
    $stmts = @()
    $stmts += 'IF (SELECT COUNT(*) FROM cg_stock_master WITH (UPDLOCK, HOLDLOCK) WHERE stock_no IN (' + $inList + ') AND LTRIM(RTRIM(ISNULL(status,'''')))=' + $fromLit + ') <> ' + $expectedCnt + ' BEGIN RAISERROR(''po-confirm precheck failed: missing or status changed'', 16, 1); ROLLBACK TRAN; RETURN END'
    $stmts += 'IF (SELECT COUNT(DISTINCT stock_no) FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) WHERE stock_no IN (' + $inList + ')) <> ' + $expectedCnt + ' BEGIN RAISERROR(''po-confirm precheck failed: empty detail lines'', 16, 1); ROLLBACK TRAN; RETURN END'
    if(-not $isAudit){
      $stmts += 'IF EXISTS (SELECT 1 FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) WHERE stock_no IN (' + $inList + ') AND LTRIM(RTRIM(ISNULL(status,''''))) IN (''已确认'',''已完成'',''已取消'')) BEGIN RAISERROR(''po-confirm precheck failed: detail status already confirmed or closed'', 16, 1); ROLLBACK TRAN; RETURN END'
    }
    if($hasExpCnt -and $hasExpAmt -and $hasExpQty){
      $amtLit = $expTotAmt.ToString('0.00', $invCult)
      $qtyLit = $expTotQty.ToString('0.####', $invCult)
      $stmts += 'IF NOT EXISTS (SELECT 1 FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) WHERE stock_no IN (' + $inList + ') HAVING COUNT(*)=' + $expLineCnt + ' AND CAST(ISNULL(SUM(COALESCE(sum_money, money, 0)), 0) AS decimal(18,2))=CAST(' + $amtLit + ' AS decimal(18,2)) AND CAST(ISNULL(SUM(ISNULL(amount, 0)), 0) AS decimal(18,4))=CAST(' + $qtyLit + ' AS decimal(18,4))) BEGIN RAISERROR(''po-confirm precheck failed: line_count/amount/qty changed before commit'', 16, 1); ROLLBACK TRAN; RETURN END'
    }
    if($isAudit){
      $stmts += 'UPDATE cg_stock_master SET status=' + $toLit + ', ok_man=' + $manLit + ', ok_date=GETDATE() WHERE stock_no IN (' + $inList + ') AND LTRIM(RTRIM(ISNULL(status,'''')))=' + $fromLit
      $stmts += 'IF @@ROWCOUNT <> ' + $expectedCnt + ' BEGIN RAISERROR(''po-confirm master rowcount mismatch'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'UPDATE cg_stock_detail SET status=' + $toLit + ' WHERE stock_no IN (' + $inList + ')'
      $stmts += 'IF @@ROWCOUNT < ' + $expectedCnt + ' BEGIN RAISERROR(''po-confirm detail rowcount mismatch'', 16, 1); ROLLBACK TRAN; RETURN END'
      $detMatchExpr = 'SUM(CASE WHEN LTRIM(RTRIM(ISNULL(d.status,'''')))=' + $toLit + ' THEN 1 ELSE 0 END)'
    } else {
      $stmts += 'UPDATE cg_stock_master SET status=' + $toLit + ' WHERE stock_no IN (' + $inList + ') AND LTRIM(RTRIM(ISNULL(status,'''')))=' + $fromLit
      $stmts += 'IF @@ROWCOUNT <> ' + $expectedCnt + ' BEGIN RAISERROR(''po-confirm master rowcount mismatch'', 16, 1); ROLLBACK TRAN; RETURN END'
      $detMatchExpr = 'SUM(CASE WHEN LTRIM(RTRIM(ISNULL(d.status,''''))) NOT IN (''已确认'',''已完成'',''已取消'') THEN 1 ELSE 0 END)'
    }
    if($hasExpCnt -and $hasExpAmt -and $hasExpQty){
      $amtLit = $expTotAmt.ToString('0.00', $invCult)
      $qtyLit = $expTotQty.ToString('0.####', $invCult)
      $stmts += 'IF NOT EXISTS (SELECT 1 FROM cg_stock_detail WHERE stock_no IN (' + $inList + ') HAVING COUNT(*)=' + $expLineCnt + ' AND CAST(ISNULL(SUM(COALESCE(sum_money, money, 0)), 0) AS decimal(18,2))=CAST(' + $amtLit + ' AS decimal(18,2)) AND CAST(ISNULL(SUM(ISNULL(amount, 0)), 0) AS decimal(18,4))=CAST(' + $qtyLit + ' AS decimal(18,4))) BEGIN RAISERROR(''po-confirm verify failed: line_count/amount/qty changed before commit'', 16, 1); ROLLBACK TRAN; RETURN END'
    }
    $verifySql = 'SELECT ''NUVO_PO_CONFIRM_ROW~'' + LTRIM(RTRIM(m.stock_no)) + ''~'' + REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(m.status,''''))),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(m.ok_man,''''))),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + CAST(ISNULL(da.d_total,0) AS varchar(16)) + ''~'' + CAST(ISNULL(da.d_matched,0) AS varchar(16)) + ''~END'' FROM cg_stock_master m LEFT JOIN (SELECT d.stock_no, COUNT(*) AS d_total, ' + $detMatchExpr + ' AS d_matched FROM cg_stock_detail d WHERE d.stock_no IN (' + $inList + ') GROUP BY d.stock_no) da ON da.stock_no = m.stock_no WHERE m.stock_no IN (' + $inList + ') ORDER BY m.stock_no'
    Invoke-ErpWrite $stmts $verifySql $cdbh $Database
  }

  'mrp-compile' {   # 010604 物料需求计划编制 (kc_ddjh 已审核 -> BOM展开写入 kc_mrp + kc_ddjh.status='已编制')
    if(-not $MrpJsonB64){ Write-Host 'usage: erp.ps1 mrp-compile -MrpJsonB64 <base64-utf8-json> [-Database newnuvo] -SessionFile <sf> [-Commit -Note "..."]'; exit 1 }
    if($MrpJsonB64.Length -gt 24000){ Write-Host '[reject] MrpJsonB64 exceeds max size (24000 chars)'; exit 1 }
    try {
      $jsonBytes = [System.Convert]::FromBase64String($MrpJsonB64)
      $jsonText = [System.Text.Encoding]::UTF8.GetString($jsonBytes)
      $mrpReq = $jsonText | ConvertFrom-Json
    } catch {
      Write-Host ('[reject] invalid MrpJsonB64: ' + $_.Exception.Message); exit 1
    }
    $rawItems = @($mrpReq.items)
    if($rawItems.Count -lt 1 -or $rawItems.Count -gt 20){ Write-Host '[reject] items must have 1..20 entries'; exit 1 }
    $gbk = [System.Text.Encoding]::GetEncoding(936)
    $cleanPairs = @()
    $seenPairs = @{}
    $invCult = [Globalization.CultureInfo]::InvariantCulture
    $decStyles = [Globalization.NumberStyles]::AllowLeadingSign -bor [Globalization.NumberStyles]::AllowDecimalPoint
    foreach($it in $rawItems){
      $ord = $(if($null -ne $it.order_no){ ([string]$it.order_no).Trim() } else { '' })
      $ino = $(if($null -ne $it.item_no){ ([string]$it.item_no).Trim() } else { '' })
      if(-not $ord -or -not $ino){ Write-Host '[reject] each item requires non-empty order_no and item_no'; exit 1 }
      if($ord -match '[\x00-\x1f\x7f''"`$\\;~]' -or $ord -match '(--|/\*|\*/)'){ Write-Host ('[reject] forbidden character in order_no: ' + $ord); exit 1 }
      if($ino -match '[\x00-\x1f\x7f''"`$\\;~]' -or $ino -match '(--|/\*|\*/)'){ Write-Host ('[reject] forbidden character in item_no: ' + $ino); exit 1 }
      $ordBytes = $gbk.GetBytes($ord)
      $inoBytes = $gbk.GetBytes($ino)
      if($ordBytes.Length -gt 20 -or $gbk.GetString($ordBytes) -ne $ord){ Write-Host ('[reject] order_no exceeds 20 GBK bytes or is not CP936-representable: ' + $ord); exit 1 }
      if($inoBytes.Length -gt 40 -or $gbk.GetString($inoBytes) -ne $ino){ Write-Host ('[reject] item_no exceeds 40 GBK bytes or is not CP936-representable: ' + $ino); exit 1 }
      $pairKey = ($ord.ToUpper() + "`0" + $ino.ToUpper())
      if($seenPairs.ContainsKey($pairKey)){ Write-Host ('[reject] duplicate (order_no, item_no) in batch: ' + $ord + ' / ' + $ino); exit 1 }
      $seenPairs[$pairKey] = $true
      $hasExp = ($null -ne $it.PSObject.Properties['expected_mrp_cnt'])
      if($Commit -and -not $hasExp){ Write-Host ('[reject] -Commit requires expected_* baseline fields for item: ' + $ord + ' / ' + $ino); exit 1 }
      $expObj = $null
      if($hasExp){
        $expScsl = [decimal]0
        $expSum  = [decimal]0
        $expCnt  = 0; $expLvl = 0; $expM = 0; $expW = 0; $expX = 0; $expRkbjN = 0; $expCli = 0; $expC2Yes = 0
        if(-not [decimal]::TryParse(([string]$it.expected_scsl).Trim(), $decStyles, $invCult, [ref]$expScsl) -or $expScsl -le 0){ Write-Host '[reject] invalid expected_scsl'; exit 1 }
        if(-not [decimal]::TryParse(([string]$it.expected_sum_xqsl).Trim(), $decStyles, $invCult, [ref]$expSum) -or $expSum -lt 0){ Write-Host '[reject] invalid expected_sum_xqsl'; exit 1 }
        if(-not [int]::TryParse([string]$it.expected_mrp_cnt, [ref]$expCnt) -or $expCnt -lt 2 -or $expCnt -gt 5000){ Write-Host '[reject] invalid expected_mrp_cnt'; exit 1 }
        if(-not [int]::TryParse([string]$it.expected_max_lvl, [ref]$expLvl) -or $expLvl -lt 2 -or $expLvl -gt 20){ Write-Host '[reject] invalid expected_max_lvl'; exit 1 }
        if(-not [int]::TryParse([string]$it.expected_m_cnt, [ref]$expM) -or $expM -lt 0){ Write-Host '[reject] invalid expected_m_cnt'; exit 1 }
        if(-not [int]::TryParse([string]$it.expected_w_cnt, [ref]$expW) -or $expW -lt 0){ Write-Host '[reject] invalid expected_w_cnt'; exit 1 }
        if(-not [int]::TryParse([string]$it.expected_x_cnt, [ref]$expX) -or $expX -lt 0){ Write-Host '[reject] invalid expected_x_cnt'; exit 1 }
        if(-not [int]::TryParse([string]$it.expected_rkbj_n_cnt, [ref]$expRkbjN) -or $expRkbjN -lt 0){ Write-Host '[reject] invalid expected_rkbj_n_cnt'; exit 1 }
        if(-not [int]::TryParse([string]$it.expected_client_no_cnt, [ref]$expCli) -or $expCli -lt 0){ Write-Host '[reject] invalid expected_client_no_cnt'; exit 1 }
        if(-not [int]::TryParse([string]$it.expected_custom2_yes_cnt, [ref]$expC2Yes) -or $expC2Yes -lt 0){ Write-Host '[reject] invalid expected_custom2_yes_cnt'; exit 1 }
        $expObj = [pscustomobject]@{
          scsl = $expScsl.ToString('0.######', $invCult)
          sum_xqsl = $expSum.ToString('0.######', $invCult)
          mrp_cnt = $expCnt; max_lvl = $expLvl
          m_cnt = $expM; w_cnt = $expW; x_cnt = $expX
          rkbj_n_cnt = $expRkbjN; client_no_cnt = $expCli; custom2_yes_cnt = $expC2Yes
        }
      }
      $cleanPairs += [pscustomobject]@{ order_no = $ord; item_no = $ino; expected = $expObj }
    }
    $cleanPairs = @($cleanPairs | Sort-Object order_no, item_no)
    $mrpNote = $(if($null -ne $mrpReq.note){ ([string]$mrpReq.note).Trim() } else { '' })
    if($mrpNote){ $Note = $mrpNote }
    $sess1 = Require-Session
    if(-not $PSBoundParameters.ContainsKey('Database') -or -not $Database){ $Database = $sess1.db }
    if($Database.Trim().ToLower() -ne $sess1.db.Trim().ToLower()){
      Write-Host ('[reject] database mismatch: requested ' + $Database + ' vs session ' + $sess1.db); exit 1
    }
    if([string]::IsNullOrWhiteSpace([string]$sess1.yhmc)){
      Write-Host ('[reject] session yhmc is empty for operator ' + $sess1.bh); exit 1
    }
    Test-Permit '010604'
    $ksRows = Invoke-ErpQuery ('SELECT CAST(COUNT(*) AS varchar) FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $sess1.bh) + ' AND cdbh=''010604'' AND qx=1 AND ks=1') $sess1.db 3
    $ksOk = @($ksRows | Where-Object { $_ -match '^\d+$' })
    if(-not ($ksOk.Count -gt 0 -and [int]$ksOk[0] -ge 1)){
      Write-Host ('[denied] operator ' + $sess1.bh + ' lacks visible permit (ks=1) for menu 010604 (live check)'); exit 3
    }
    $Target = ($cleanPairs | ForEach-Object { $_.order_no + ':' + $_.item_no }) -join ','
    if($Target.Length -gt 120){ $Target = $Target.Substring(0, 120) }
    $manLit = SqlLit ([string]$sess1.yhmc).Trim()
    $stmts = @()
    $stmts += 'SET NOCOUNT ON'
    $stmts += 'DECLARE @mrp_tmp TABLE (order_no varchar(20), m_item_no varchar(40), f_item_no varchar(40), item_no varchar(40), r_amount_theory decimal(18,4), r_amount decimal(18,4), r_date datetime, item_source varchar(1), dept_no varchar(20), warehouse varchar(20), remark varchar(200), supply_no varchar(20), item_custom2 varchar(30), split_level int)'
    $stmts += 'DECLARE @lvl int'
    $stmts += 'DECLARE @rc int'
    $stmts += 'DECLARE @tot int'
    $stmts += 'DECLARE @m_src varchar(1)'
    $ddjhPreds = @()
    $mrpPreds  = @()
    foreach($cp in $cleanPairs){
      $ordLit = SqlLit $cp.order_no
      $inoLit = SqlLit $cp.item_no
      $ddjhPreds += '(d.order_no=' + $ordLit + ' AND d.item_no=' + $inoLit + ')'
      $mrpPreds  += '(m.order_no=' + $ordLit + ' AND m.m_item_no=' + $inoLit + ')'
      $stmts += 'IF (SELECT COUNT(*) FROM kc_ddjh WITH (UPDLOCK, HOLDLOCK) WHERE order_no=' + $ordLit + ' AND item_no=' + $inoLit + ') <> 1 BEGIN RAISERROR(''mrp-compile precheck failed: kc_ddjh missing or duplicated'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'IF (SELECT COUNT(*) FROM kc_ddjh WHERE order_no=' + $ordLit + ' AND item_no=' + $inoLit + ' AND LTRIM(RTRIM(ISNULL(status,'''')))=''已审核'') <> 1 BEGIN RAISERROR(''mrp-compile precheck failed: kc_ddjh not 已审核'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'IF EXISTS (SELECT 1 FROM kc_ddjh WHERE order_no=' + $ordLit + ' AND item_no=' + $inoLit + ' AND LTRIM(RTRIM(ISNULL(status,'''')))=''已审核'' AND ISNULL(scsl,0) <= 0) BEGIN RAISERROR(''mrp-compile precheck failed: scsl must be > 0'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'IF EXISTS (SELECT 1 FROM kc_mrp WITH (UPDLOCK, HOLDLOCK) WHERE order_no=' + $ordLit + ' AND m_item_no=' + $inoLit + ') BEGIN RAISERROR(''mrp-compile precheck failed: kc_mrp rows already exist'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'IF NOT EXISTS (SELECT 1 FROM jc_itemdata WHERE item_no=' + $inoLit + ') BEGIN RAISERROR(''mrp-compile precheck failed: item_no missing in jc_itemdata'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'IF NOT EXISTS (SELECT 1 FROM jc_bom WHERE f_item_no=' + $inoLit + ') BEGIN RAISERROR(''mrp-compile precheck failed: product has no BOM in jc_bom'', 16, 1); ROLLBACK TRAN; RETURN END'
      if($null -ne $cp.expected){
        $stmts += 'IF NOT EXISTS (SELECT 1 FROM kc_ddjh WHERE order_no=' + $ordLit + ' AND item_no=' + $inoLit + ' AND CAST(ISNULL(scsl,0) AS decimal(18,4)) = CAST(' + $cp.expected.scsl + ' AS decimal(18,4))) BEGIN RAISERROR(''mrp-compile failed: TOCTOU scsl changed before commit'', 16, 1); ROLLBACK TRAN; RETURN END'
      }
      $stmts += 'DELETE FROM @mrp_tmp WHERE 1=1'
      $stmts += 'INSERT INTO @mrp_tmp (order_no, m_item_no, f_item_no, item_no, r_amount_theory, r_amount, r_date, item_source, dept_no, warehouse, remark, supply_no, item_custom2, split_level) SELECT LTRIM(RTRIM(d.order_no)), LTRIM(RTRIM(d.item_no)), LTRIM(RTRIM(d.item_no)), LTRIM(RTRIM(d.item_no)), CAST(d.scsl AS decimal(18,4)), CAST(d.scsl AS decimal(18,4)), d.jhrq, LEFT(LTRIM(RTRIM(ISNULL(i.item_source,''''))),1), LTRIM(RTRIM(ISNULL(i.produce_shop,''''))), LTRIM(RTRIM(ISNULL(i.warehouse,''''))), ISNULL(d.remark,''''), LTRIM(RTRIM(ISNULL(i.supply_no,''''))), LTRIM(RTRIM(ISNULL(i.custom2,''''))), 1 FROM kc_ddjh d INNER JOIN jc_itemdata i ON d.item_no=i.item_no WHERE d.order_no=' + $ordLit + ' AND d.item_no=' + $inoLit + ' AND LTRIM(RTRIM(ISNULL(d.status,'''')))=''已审核'''
      $stmts += 'SET @rc = @@ROWCOUNT'
      $stmts += 'SET @tot = @rc'
      $stmts += 'SET @lvl = 1'
      $stmts += 'WHILE @rc > 0 AND @lvl <= 20'
      $stmts += 'BEGIN'
      $stmts += 'IF EXISTS (SELECT 1 FROM @mrp_tmp t INNER JOIN jc_bom b ON b.f_item_no=t.item_no LEFT JOIN jc_itemdata a ON a.item_no=b.item_no WHERE t.split_level=@lvl AND (t.split_level = 1 OR UPPER(LTRIM(RTRIM(ISNULL(t.item_source,'''')))) <> ''X'') AND a.item_no IS NULL) BEGIN RAISERROR(''mrp-compile failed: BOM child missing in jc_itemdata'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'IF EXISTS (SELECT 1 FROM @mrp_tmp t INNER JOIN jc_bom b ON b.f_item_no=t.item_no WHERE t.split_level=@lvl AND (t.split_level = 1 OR UPPER(LTRIM(RTRIM(ISNULL(t.item_source,'''')))) <> ''X'') AND (ISNULL(b.amount,0) < 0 OR ISNULL(b.fpl,0) < 0)) BEGIN RAISERROR(''mrp-compile failed: negative BOM amount or scrap rate'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'INSERT INTO @mrp_tmp (order_no, m_item_no, f_item_no, item_no, r_amount_theory, r_amount, r_date, item_source, dept_no, warehouse, remark, supply_no, item_custom2, split_level) SELECT t.order_no, t.m_item_no, LTRIM(RTRIM(b.f_item_no)), LTRIM(RTRIM(b.item_no)), ROUND(CAST(ISNULL(b.amount,0) AS decimal(18,4)), 0), CAST(t.r_amount * CAST(ISNULL(b.amount,0) AS decimal(18,6)) * (CAST(1 AS decimal(18,6)) + CAST(ISNULL(b.fpl,0) AS decimal(18,6))) AS decimal(18,4)), t.r_date, LEFT(LTRIM(RTRIM(ISNULL(a.item_source,''''))),1), LTRIM(RTRIM(ISNULL(a.produce_shop,''''))), LTRIM(RTRIM(ISNULL(a.warehouse,''''))), t.remark, LTRIM(RTRIM(ISNULL(a.supply_no,''''))), LTRIM(RTRIM(ISNULL(a.custom2,''''))), @lvl + 1 FROM @mrp_tmp t INNER JOIN jc_bom b ON b.f_item_no=t.item_no INNER JOIN jc_itemdata a ON a.item_no=b.item_no WHERE t.split_level = @lvl AND (t.split_level = 1 OR UPPER(LTRIM(RTRIM(ISNULL(t.item_source,'''')))) <> ''X'')'
      $stmts += 'SET @rc = @@ROWCOUNT'
      $stmts += 'SET @tot = @tot + @rc'
      $stmts += 'IF @tot > 5000 BEGIN RAISERROR(''mrp-compile failed: BOM explosion exceeded 5000 rows'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'SET @lvl = @lvl + 1'
      $stmts += 'END'
      $stmts += 'IF @lvl > 20 AND @rc > 0 BEGIN RAISERROR(''mrp-compile failed: BOM depth exceeded 20 levels'', 16, 1); ROLLBACK TRAN; RETURN END'
      $stmts += 'SET @m_src = '''''
      $stmts += 'SELECT @m_src = LEFT(UPPER(LTRIM(RTRIM(ISNULL(item_source,'''')))),1) FROM jc_itemdata WHERE item_no=' + $inoLit
      $stmts += 'INSERT INTO kc_mrp (order_no, m_item_no, f_item_no, scsl, item_no, item_source, rkbj, dept_no, warehouse, one_sl, xqsl, xqrq, bzrq, bz_man, ok_man, ok_date, sfsl, flrq, update_man, remark, custom4, custom5, client_no, custom2, status) SELECT order_no, m_item_no, f_item_no, 0, item_no, item_source, CASE WHEN LOWER(item_custom2)=''n'' THEN ''n'' ELSE ''y'' END, dept_no, warehouse, r_amount_theory, CEILING(r_amount), r_date, CAST(CONVERT(varchar(10), GETDATE(), 120) AS datetime), ' + $manLit + ', '''', NULL, 0, NULL, '''', remark, CEILING(r_amount), split_level, CASE WHEN UPPER(item_source)=''X'' THEN NULLIF(supply_no,'''') ELSE NULL END, CASE WHEN UPPER(item_source)=''X'' AND @m_src=''X'' AND item_no=m_item_no THEN ''是'' WHEN UPPER(item_source)=''X'' THEN ''否'' ELSE NULL END, ''新计划'' FROM @mrp_tmp'
      $stmts += 'IF @@ROWCOUNT < 2 BEGIN RAISERROR(''mrp-compile failed: fewer than 2 kc_mrp rows inserted'', 16, 1); ROLLBACK TRAN; RETURN END'
      if($null -ne $cp.expected){
        $e = $cp.expected
        $stmts += 'IF NOT EXISTS (SELECT 1 FROM kc_mrp WHERE order_no=' + $ordLit + ' AND m_item_no=' + $inoLit + ' HAVING COUNT(*)=' + $e.mrp_cnt + ' AND MAX(CAST(ISNULL(custom5,0) AS int))=' + $e.max_lvl + ' AND SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(item_source,''''))))=''M'' THEN 1 ELSE 0 END)=' + $e.m_cnt + ' AND SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(item_source,''''))))=''W'' THEN 1 ELSE 0 END)=' + $e.w_cnt + ' AND SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(item_source,''''))))=''X'' THEN 1 ELSE 0 END)=' + $e.x_cnt + ' AND CAST(ISNULL(SUM(ISNULL(xqsl,0)),0) AS decimal(38,4))=CAST(' + $e.sum_xqsl + ' AS decimal(38,4)) AND SUM(CASE WHEN LOWER(LTRIM(RTRIM(ISNULL(rkbj,''''))))=''n'' THEN 1 ELSE 0 END)=' + $e.rkbj_n_cnt + ' AND SUM(CASE WHEN LTRIM(RTRIM(ISNULL(client_no,'''')))<>'''' THEN 1 ELSE 0 END)=' + $e.client_no_cnt + ' AND SUM(CASE WHEN LTRIM(RTRIM(ISNULL(custom2,'''')))=''是'' THEN 1 ELSE 0 END)=' + $e.custom2_yes_cnt + ') BEGIN RAISERROR(''mrp-compile failed: TOCTOU baseline mismatch before commit'', 16, 1); ROLLBACK TRAN; RETURN END'
      }
      $stmts += 'UPDATE kc_ddjh SET status = ''已编制'' WHERE order_no=' + $ordLit + ' AND item_no=' + $inoLit + ' AND LTRIM(RTRIM(ISNULL(status,'''')))=''已审核'''
      $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''mrp-compile failed: kc_ddjh status update rowcount mismatch'', 16, 1); ROLLBACK TRAN; RETURN END'
    }
    $ddjhWhere = ($ddjhPreds -join ' OR ')
    $mrpWhere  = ($mrpPreds -join ' OR ')
    $verifySql = 'SELECT ''NUVO_MRP_COMPILE_ROW~'' + REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(d.order_no)),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(d.item_no)),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(d.status,''''))),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + CAST(ISNULL(ma.mrp_cnt,0) AS varchar(16)) + ''~'' + CAST(ISNULL(ma.max_lvl,0) AS varchar(16)) + ''~'' + CAST(ISNULL(ma.m_cnt,0) AS varchar(16)) + ''~'' + CAST(ISNULL(ma.w_cnt,0) AS varchar(16)) + ''~'' + CAST(ISNULL(ma.x_cnt,0) AS varchar(16)) + ''~'' + CAST(CAST(ISNULL(ma.sum_xqsl,0) AS decimal(38,4)) AS varchar(40)) + ''~'' + CAST(ISNULL(ma.rkbj_n_cnt,0) AS varchar(16)) + ''~'' + CAST(ISNULL(ma.client_no_cnt,0) AS varchar(16)) + ''~'' + CAST(ISNULL(ma.custom2_yes_cnt,0) AS varchar(16)) + ''~END'' FROM kc_ddjh d LEFT JOIN (SELECT LTRIM(RTRIM(m.order_no)) AS order_no, LTRIM(RTRIM(m.m_item_no)) AS m_item_no, COUNT(*) AS mrp_cnt, MAX(CAST(ISNULL(m.custom5,0) AS int)) AS max_lvl, SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(m.item_source,''''))))=''M'' THEN 1 ELSE 0 END) AS m_cnt, SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(m.item_source,''''))))=''W'' THEN 1 ELSE 0 END) AS w_cnt, SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(m.item_source,''''))))=''X'' THEN 1 ELSE 0 END) AS x_cnt, SUM(ISNULL(m.xqsl,0)) AS sum_xqsl, SUM(CASE WHEN LOWER(LTRIM(RTRIM(ISNULL(m.rkbj,''''))))=''n'' THEN 1 ELSE 0 END) AS rkbj_n_cnt, SUM(CASE WHEN LTRIM(RTRIM(ISNULL(m.client_no,'''')))<>'''' THEN 1 ELSE 0 END) AS client_no_cnt, SUM(CASE WHEN LTRIM(RTRIM(ISNULL(m.custom2,'''')))=''是'' THEN 1 ELSE 0 END) AS custom2_yes_cnt FROM kc_mrp m WHERE ' + $mrpWhere + ' GROUP BY LTRIM(RTRIM(m.order_no)), LTRIM(RTRIM(m.m_item_no))) ma ON ma.order_no = LTRIM(RTRIM(d.order_no)) AND ma.m_item_no = LTRIM(RTRIM(d.item_no)) WHERE ' + $ddjhWhere + ' ORDER BY LTRIM(RTRIM(d.order_no)), LTRIM(RTRIM(d.item_no))'
    Invoke-ErpWrite $stmts $verifySql '010604' $Database
  }

  'cg-plan-new' {   # 010611/010701 采购计划录入 (cg_plan_account) Draft-Only batch insert
    $sess1 = Require-Session
    if($Database -and $Database.Trim().ToLower() -ne $sess1.db.Trim().ToLower()){ Write-Host ('[reject] write commands are bound to the session database (' + $sess1.db + ')'); exit 3 }
    if(-not $Database){ $Database = $sess1.db }
    if([string]::IsNullOrWhiteSpace([string]$sess1.yhmc)){ Write-Host ('[reject] session yhmc is empty for operator ' + $sess1.bh); exit 1 }
    $permRows = Invoke-ErpQuery ('SELECT cdbh FROM xt_yhqx WHERE LTRIM(RTRIM(bh))=' + (SqlLit $sess1.bh) + ' AND cdbh IN (''010701'',''010611'') AND qx=1 AND ks=1 ORDER BY cdbh') $sess1.db 10
    $hitMenus = @($permRows | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ -eq '010701' -or $_ -eq '010611' })
    if($hitMenus.Count -eq 0){ Write-Host ('[denied] operator ' + $sess1.bh + ' lacks visible permit (qx=1, ks=1) for menu 010701/010611 (live check)'); exit 3 }
    $rzCdbh = $(if($hitMenus -contains '010701'){ '010701' } else { '010611' })
    if(-not $CgPlanJsonB64){ Write-Host 'usage: erp.ps1 cg-plan-new -CgPlanJsonB64 <base64-utf8-json> [-Database hangka] -SessionFile <sf> [-Commit -Note "..."]'; exit 1 }
    if($CgPlanJsonB64.Length -gt 48000){ Write-Host '[reject] CgPlanJsonB64 exceeds max size (48000 chars)'; exit 1 }
    try {
      $cgJsonText = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($CgPlanJsonB64))
      $cgReq = $cgJsonText | ConvertFrom-Json
    } catch {
      Write-Host ('[reject] invalid -CgPlanJsonB64: ' + $_.Exception.Message); exit 1
    }
    $rawItems = @($cgReq.items)
    if($rawItems.Count -lt 1 -or $rawItems.Count -gt 50){ Write-Host '[reject] items must have 1..50 entries'; exit 1 }
    $groupByBuyer = $true
    if($null -ne $cgReq.PSObject.Properties['group_by_buyer'] -and $null -ne $cgReq.group_by_buyer){ $groupByBuyer = [bool]$cgReq.group_by_buyer }
    $xqStart = $(if($null -ne $cgReq.xqstardate){ ([string]$cgReq.xqstardate).Trim() } else { '' })
    $xqEnd   = $(if($null -ne $cgReq.xqenddate){ ([string]$cgReq.xqenddate).Trim() } else { '' })
    if($xqStart){ try { $null = [DateTime]::ParseExact($xqStart, 'yyyy-MM-dd', $null) } catch { Write-Host '[reject] xqstardate must be yyyy-MM-dd'; exit 1 } }
    if($xqEnd){ try { $null = [DateTime]::ParseExact($xqEnd, 'yyyy-MM-dd', $null) } catch { Write-Host '[reject] xqenddate must be yyyy-MM-dd'; exit 1 } }
    if(-not $Note -and $null -ne $cgReq.note){ $Note = ([string]$cgReq.note).Trim() }
    if($Note){ Test-Cp936Field 'note' $Note 200 }
    $invCult = [Globalization.CultureInfo]::InvariantCulture
    $decStyles = [Globalization.NumberStyles]::AllowLeadingSign -bor [Globalization.NumberStyles]::AllowDecimalPoint
    $seenItems = @{}
    $cleanItems = @()
    $supSet = @{}
    $rowIdx = 0
    foreach($it in $rawItems){
      $rowIdx++
      $ino = $(if($null -ne $it.item_no){ ([string]$it.item_no).Trim().ToUpper() } else { '' })
      if(-not $ino -or $ino -notmatch '^[A-Za-z0-9][A-Za-z0-9_./-]{0,39}$'){ Write-Host ('[reject] invalid item_no: ' + $ino); exit 1 }
      if($seenItems.ContainsKey($ino)){ Write-Host ('[reject] duplicate item_no in batch: ' + $ino); exit 1 }
      $seenItems[$ino] = $true
      Test-Cp936Field 'item_no' $ino 40
      $cNo = $(if($null -ne $it.client_no){ ([string]$it.client_no).Trim() } else { '' })
      if($cNo -and ($cNo -match '[\x00-\x1f\x7f''"`$\\;~]' -or $cNo -match '(--|/\*|\*/)')){ Write-Host ('[reject] forbidden character in client_no: ' + $cNo); exit 1 }
      Test-Cp936Field 'client_no' $cNo 20
      if($cNo){ $supSet[$cNo] = $true }
      $cgy = $(if($null -ne $it.cgy){ ([string]$it.cgy).Trim() } else { '' })
      if($cgy -and ($cgy -match '[\x00-\x1f\x7f''"`$\\;~]' -or $cgy -match '(--|/\*|\*/)')){ Write-Host ('[reject] forbidden character in cgy: ' + $cgy); exit 1 }
      Test-Cp936Field 'cgy' $cgy 10
      $yqStr = $(if($null -ne $it.yqdhrq){ ([string]$it.yqdhrq).Trim() } else { '' })
      if(-not $yqStr){ Write-Host ('[reject] yqdhrq is required for ' + $ino); exit 1 }
      try { $null = [DateTime]::ParseExact($yqStr, 'yyyy-MM-dd', $null) } catch { Write-Host ('[reject] yqdhrq must be yyyy-MM-dd for ' + $ino); exit 1 }
      $jhsl = [decimal]0
      if(-not [decimal]::TryParse(([string]$it.jhsl).Trim(), $decStyles, $invCult, [ref]$jhsl) -or $jhsl -le 0){ Write-Host ('[reject] invalid jhsl for ' + $ino); exit 1 }
      $ptax = [decimal]0
      if($null -ne $it.price_tax -and ([string]$it.price_tax).Trim() -ne ''){
        if(-not [decimal]::TryParse(([string]$it.price_tax).Trim(), $decStyles, $invCult, [ref]$ptax) -or $ptax -lt 0){ Write-Host ('[reject] invalid price_tax for ' + $ino); exit 1 }
      }
      $xqsl = [decimal]0; $jhrkc = [decimal]0; $ztsl = [decimal]0; $qlsl = [decimal]0
      if($null -ne $it.xqsl -and ([string]$it.xqsl).Trim() -ne ''){ if(-not [decimal]::TryParse(([string]$it.xqsl).Trim(), $decStyles, $invCult, [ref]$xqsl) -or $xqsl -lt 0){ Write-Host ('[reject] invalid xqsl for ' + $ino); exit 1 } }
      if($null -ne $it.jhrkcsl -and ([string]$it.jhrkcsl).Trim() -ne ''){ if(-not [decimal]::TryParse(([string]$it.jhrkcsl).Trim(), $decStyles, $invCult, [ref]$jhrkc) -or $jhrkc -lt 0){ Write-Host ('[reject] invalid jhrkcsl for ' + $ino); exit 1 } }
      if($null -ne $it.ztsl -and ([string]$it.ztsl).Trim() -ne ''){ if(-not [decimal]::TryParse(([string]$it.ztsl).Trim(), $decStyles, $invCult, [ref]$ztsl) -or $ztsl -lt 0){ Write-Host ('[reject] invalid ztsl for ' + $ino); exit 1 } }
      if($null -ne $it.qlsl -and ([string]$it.qlsl).Trim() -ne ''){ if(-not [decimal]::TryParse(([string]$it.qlsl).Trim(), $decStyles, $invCult, [ref]$qlsl)){ Write-Host ('[reject] invalid qlsl for ' + $ino); exit 1 } }
      $rmk = $(if($null -ne $it.remark){ ([string]$it.remark).Trim() } else { '' })
      if($rmk -and ($rmk -match '[\x00-\x1f\x7f''"`$\\;~]' -or $rmk -match '(--|/\*|\*/)')){ Write-Host ('[reject] forbidden character in remark for ' + $ino); exit 1 }
      Test-Cp936Field 'remark' $rmk 100
      $gkey = $(if($groupByBuyer){ $cgy } else { '__ALL__' })
      $cleanItems += [pscustomobject]@{
        idx = $rowIdx; item_no = $ino; client_no = $cNo; cgy = $cgy; yqdhrq = $yqStr
        jhsl = [Math]::Round($jhsl, 2); price_tax = [Math]::Round($ptax, 4)
        xqsl = [Math]::Round($xqsl, 2); jhrkcsl = [Math]::Round($jhrkc, 2)
        ztsl = [Math]::Round($ztsl, 2); qlsl = [Math]::Round($qlsl, 2)
        remark = $rmk; group_key = $gkey
      }
    }
    $itemInList = (($cleanItems | ForEach-Object { SqlLit $_.item_no }) -join ',')
    $foundItems = @{}
    $iOut = Invoke-ErpQuery ('SELECT UPPER(RTRIM(item_no)) FROM jc_itemdata WHERE item_no IN (' + $itemInList + ')') $sess1.db 200
    foreach($ln in $iOut){ $t = ([string]$ln).Trim().ToUpper(); if($t -and $t -notmatch '^\['){ $foundItems[$t] = $true } }
    foreach($ci in $cleanItems){
      if(-not $foundItems.ContainsKey($ci.item_no)){ Write-Host ('[reject] unknown item_no in jc_itemdata: ' + $ci.item_no); exit 1 }
    }
    if($supSet.Count -gt 0){
      $supInList = (($supSet.Keys | Sort-Object | ForEach-Object { SqlLit $_ }) -join ',')
      $foundSups = @{}
      $sOut = Invoke-ErpQuery ('SELECT RTRIM(client_no) FROM cg_supply_info WHERE client_no IN (' + $supInList + ')') $sess1.db 200
      foreach($ln in $sOut){ $t = ([string]$ln).Trim(); if($t -and $t -notmatch '^\['){ $foundSups[$t] = $true } }
      foreach($sc in $supSet.Keys){
        if(-not $foundSups.ContainsKey($sc)){ Write-Host ('[reject] unknown client_no in cg_supply_info: ' + $sc); exit 1 }
      }
    }
    $groupOrder = @()
    $groupIdxMap = @{}
    foreach($ci in ($cleanItems | Sort-Object @{Expression={$_.group_key}}, @{Expression={$_.idx}})){
      if(-not $groupIdxMap.ContainsKey($ci.group_key)){
        $groupIdxMap[$ci.group_key] = $groupOrder.Count
        $groupOrder += $ci.group_key
      }
    }
    $groupCount = $groupOrder.Count
    if($groupCount -gt 50){ Write-Host '[reject] too many buyer groups (max 50)'; exit 1 }
    $Target = ($cleanItems.Count.ToString() + ' items/' + $groupCount.ToString() + ' plan(s)')
    $manLit = SqlLit ([string]$sess1.yhmc).Trim()
    $xqStartLit = $(if($xqStart){ SqlLit $xqStart } else { 'NULL' })
    $xqEndLit   = $(if($xqEnd){ SqlLit $xqEnd } else { 'NULL' })
    $stmts = @()
    $stmts += 'SET NOCOUNT ON'
    $stmts += 'DECLARE @today8 char(8)'
    $stmts += 'SET @today8 = CONVERT(char(8), GETDATE(), 112)'
    $stmts += 'DECLARE @bzrq datetime'
    $stmts += 'SET @bzrq = CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120))'
    $stmts += 'DECLARE @max_no varchar(20)'
    $stmts += 'DECLARE @seq int'
    $stmts += 'SELECT @max_no = MAX(RTRIM(plan_no)) FROM cg_plan_account WITH (UPDLOCK, HOLDLOCK) WHERE LEFT(plan_no, 8) = @today8 AND LEN(RTRIM(plan_no)) = 10 AND SUBSTRING(plan_no, 9, 2) NOT LIKE ''%[^0-9]%'' COLLATE Chinese_PRC_BIN'
    $stmts += 'IF @max_no IS NULL OR LEN(@max_no) < 10 SET @seq = 1 ELSE SET @seq = CAST(SUBSTRING(@max_no, 9, 2) AS int) + 1'
    $stmts += ('IF (@seq + ' + ($groupCount - 1) + ') > 99 BEGIN RAISERROR(''cg-plan-new failed: daily plan_no sequence exhausted (>99)'', 16, 1); ROLLBACK TRAN; RETURN END')
    $pnoVars = @()
    for($g = 0; $g -lt $groupCount; $g++){
      $pv = '@pno_' + $g
      $pnoVars += $pv
      $stmts += ('DECLARE ' + $pv + ' char(10)')
      $stmts += ('SET ' + $pv + ' = @today8 + RIGHT(''00'' + CAST(@seq + ' + $g + ' AS varchar(4)), 2)')
      $stmts += ('IF EXISTS (SELECT 1 FROM cg_plan_account WITH (UPDLOCK, HOLDLOCK) WHERE plan_no = ' + $pv + ') BEGIN RAISERROR(''cg-plan-new failed: plan_no collision'', 16, 1); ROLLBACK TRAN; RETURN END')
    }
    foreach($ci in $cleanItems){
      $g = [int]$groupIdxMap[$ci.group_key]
      $pv = '@pno_' + $g
      $cNoLit = $(if($ci.client_no){ SqlLit $ci.client_no } else { 'NULL' })
      $cgyLit = $(if($ci.cgy){ SqlLit $ci.cgy } else { 'NULL' })
      $rmkLit = $(if($ci.remark){ SqlLit $ci.remark } else { 'NULL' })
      $jhslLit = $ci.jhsl.ToString('0.00', $invCult)
      $ptaxLit = $ci.price_tax.ToString('0.0000', $invCult)
      $xqslLit = $ci.xqsl.ToString('0.00', $invCult)
      $jhrkLit = $ci.jhrkcsl.ToString('0.00', $invCult)
      $ztslLit = $ci.ztsl.ToString('0.00', $invCult)
      $qlslLit = $ci.qlsl.ToString('0.00', $invCult)
      $stmts += ('INSERT cg_plan_account(plan_no, item_no, client_no, price_tax, jhsl, ylsl, cgbmsl, xqsl, jhrkcsl, ztsl, qlsl, xzqyjxqsl, cgy, yqdhrq, jhy, bzrq, xqstardate, xqenddate, state, shr, shrq, jsr, jsrq, remark, stock_no, record) VALUES(' + $pv + ', ' + (SqlLit $ci.item_no) + ', ' + $cNoLit + ', ' + $ptaxLit + ', ' + $jhslLit + ', 0, ' + $jhslLit + ', ' + $xqslLit + ', ' + $jhrkLit + ', ' + $ztslLit + ', ' + $qlslLit + ', 0, ' + $cgyLit + ', ' + (SqlLit $ci.yqdhrq) + ', ' + $manLit + ', @bzrq, ' + $xqStartLit + ', ' + $xqEndLit + ', ''新计划'', NULL, NULL, NULL, NULL, ' + $rmkLit + ', NULL, NULL)')
      $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''cg-plan-new failed: insert rowcount mismatch'', 16, 1); ROLLBACK TRAN; RETURN END'
    }
    $pnoInList = ($pnoVars -join ', ')
    $verifySql = 'SELECT ''NUVO_CGPLAN_ROW~'' + CAST(id AS varchar(30)) + ''~'' + RTRIM(ISNULL(plan_no,'''')) + ''~'' + UPPER(RTRIM(ISNULL(item_no,''''))) + ''~'' + REPLACE(REPLACE(REPLACE(RTRIM(ISNULL(client_no,'''')),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + REPLACE(REPLACE(REPLACE(RTRIM(ISNULL(cgy,'''')),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + CAST(ISNULL(jhsl,0) AS varchar(30)) + ''~'' + CAST(ISNULL(price_tax,0) AS varchar(30)) + ''~'' + ISNULL(CONVERT(varchar(10), yqdhrq, 120), '''') + ''~'' + REPLACE(REPLACE(REPLACE(RTRIM(ISNULL(state,'''')),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~'' + REPLACE(REPLACE(REPLACE(RTRIM(ISNULL(jhy,'''')),''~'','' ''),CHAR(13),'' ''),CHAR(10),'' '') + ''~END'' FROM cg_plan_account WHERE plan_no IN (' + $pnoInList + ') AND RTRIM(ISNULL(jhy,'''')) = ' + $manLit + ' ORDER BY plan_no, item_no'
    Invoke-ErpWrite $stmts $verifySql $rzCdbh $Database
  }

  'smt-accept-new' {   # 010718 SMT PDA receiving -> cg_accept_account (status='新单')
    Test-Permit '010718'
    $sess1 = Require-Session
    if($Database -and $Database -ne $sess1.db){ Write-Host ('[reject] write commands are bound to the session database (' + $sess1.db + ')'); exit 3 }
    if(-not $SmtJsonB64){ Write-Host 'usage: erp.ps1 smt-accept-new -SmtJsonB64 <base64-utf8-json> -SessionFile <sf> [-Commit -Note "..."]'; exit 1 }
    if($SmtJsonB64.Length -gt 24000){ Write-Host '[reject] SmtJsonB64 exceeds max size (24000 chars)'; exit 1 }
    try {
      $req = ([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($SmtJsonB64))) | ConvertFrom-Json
    } catch {
      Write-Host ('[reject] invalid SmtJsonB64: ' + $_.Exception.Message); exit 1
    }
    $poNo    = $(if($null -ne $req.po_no){ ([string]$req.po_no).Trim() } else { '' })
    $poXh    = 0
    if(-not [int]::TryParse([string]$req.po_xh, [ref]$poXh) -or $poXh -le 0){ Write-Host '[reject] invalid po_xh'; exit 1 }
    $qty     = 0.0
    if(-not [double]::TryParse([string]$req.qty, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$qty) -or [double]::IsNaN($qty) -or [double]::IsInfinity($qty) -or $qty -le 0){ Write-Host '[reject] invalid qty'; exit 1 }
    $price   = 0.0
    if($null -ne $req.price -and ([string]$req.price).Trim() -ne ''){
      if(-not [double]::TryParse([string]$req.price, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$price) -or [double]::IsNaN($price) -or [double]::IsInfinity($price) -or $price -lt 0){ Write-Host '[reject] invalid price'; exit 1 }
    }
    $money   = [Math]::Round($price * $qty, 2)
    $delivNo = $(if($null -ne $req.delivery_no){ ([string]$req.delivery_no -replace '[\x00\r\n]', ' ').Trim() } else { '' })
    $dtStr   = $(if($null -ne $req.accept_date){ ([string]$req.accept_date).Trim() } else { (Get-Date).ToString('yyyy-MM-dd') })
    try { $null = [DateTime]::ParseExact($dtStr, 'yyyy-MM-dd', $null) } catch { Write-Host '[reject] accept_date must be yyyy-MM-dd'; exit 1 }
    $yr      = $dtStr.Substring(0, 4)
    $wh      = $(if($null -ne $req.warehouse -and ([string]$req.warehouse).Trim()){ ([string]$req.warehouse).Trim() } else { '01' })
    $client  = $(if($null -ne $req.client_no){ ([string]$req.client_no).Trim() } else { '' })
    $itemNo  = $(if($null -ne $req.item_no){ ([string]$req.item_no).Trim() } else { '' })
    $unit    = $(if($null -ne $req.unit){ ([string]$req.unit).Trim() } else { '' })
    $mCode   = $(if($null -ne $req.money_code){ ([string]$req.money_code).Trim() } else { 'RMB' })
    $sMan    = $(if($null -ne $req.stock_man){ ([string]$req.stock_man).Trim() } else { '' })
    $rmk     = $(if($null -ne $req.remark){ ([string]$req.remark -replace '[\x00\r\n]', ' ').Trim() } else { 'PDA扫码收货:' + $sess1.bh })
    if(-not $poNo -or -not $delivNo -or -not $client -or -not $itemNo){ Write-Host '[reject] po_no, delivery_no, client_no, item_no are required'; exit 1 }
    Test-Cp936Field 'delivery_no' $delivNo 30
    Test-Cp936Field 'remark' $rmk 60
    Test-Cp936Field 'unit' $unit 20
    Test-Cp936Field 'money_code' $mCode 10
    Test-Cp936Field 'stock_man' $sMan 20
    $allowOver = [bool]$req.allow_over
    $Target = $poNo + '#' + $poXh
    $stmts = @(
      ('IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse=' + (SqlLit $wh) + ') BEGIN RAISERROR(''unknown_warehouse'', 16, 1); ROLLBACK TRAN; RETURN END'),
      ('IF NOT EXISTS (SELECT 1 FROM cg_stock_master m WITH (UPDLOCK, HOLDLOCK) JOIN cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) ON m.stock_no = d.stock_no WHERE m.stock_no=' + (SqlLit $poNo) + ' AND d.record=' + $poXh + ' AND m.client_no=' + (SqlLit $client) + ' AND d.item_no=' + (SqlLit $itemNo) + ' AND RTRIM(ISNULL(m.status,''''))=''已确认'' AND RTRIM(ISNULL(d.status,'''')) NOT IN (''已完成'',''已取消'',''中止'',''关闭'')) BEGIN RAISERROR(''po_not_confirmed_or_closed'', 16, 1); ROLLBACK TRAN; RETURN END'),
      ('IF EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE stock_no=' + (SqlLit $poNo) + ' AND stock_xh=' + $poXh + ' AND RTRIM(ISNULL(custom2,''''))=' + (SqlLit $delivNo) + ') BEGIN RAISERROR(''duplicate_delivery_scan'', 16, 1); ROLLBACK TRAN; RETURN END')
    )
    if(-not $allowOver){
      $stmts += ('IF EXISTS (SELECT 1 FROM cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) WHERE d.stock_no=' + (SqlLit $poNo) + ' AND d.record=' + $poXh + ' AND ' + (NumLit $qty) + ' > (ISNULL(d.amount,0) - ISNULL(d.delivery_amount,0) - ISNULL((SELECT SUM(ISNULL(a.should_amount,0)) FROM cg_accept_account a WITH (UPDLOCK, HOLDLOCK) WHERE a.stock_no=d.stock_no AND a.stock_xh=d.record AND RTRIM(ISNULL(a.status,'''')) IN (''新单'',''可入库'',''检验'') AND ISNULL(a.should_amount,0) > 0), 0) + 0.0001)) BEGIN RAISERROR(''over_delivery_blocked'', 16, 1); ROLLBACK TRAN; RETURN END')
    }
    $stmts += 'DECLARE @accept_no CHAR(10)'
    $stmts += ('SELECT @accept_no = ' + (SqlLit $yr) + ' + RIGHT(''000000'' + CAST(ISNULL(MAX(CAST(SUBSTRING(accept_no,5,6) AS INT)),0) + 1 AS VARCHAR(6)), 6) FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE SUBSTRING(accept_no,1,4) = ' + (SqlLit $yr) + ' AND LEN(RTRIM(accept_no)) = 10 AND SUBSTRING(accept_no,5,6) NOT LIKE ''%[^0-9]%'' COLLATE Chinese_PRC_BIN')
    $stmts += ('INSERT INTO cg_accept_account (accept_no, record, client_no, stock_no, stock_xh, accept_date, item_no, unit, price, money_code, should_amount, fact_amount, refuse_amount, amount, money, check_info, check_man, check_date, check_result, store_no, store_man, stock_man, invoice_bz, status, remark, custom2) SELECT @accept_no, 1, m.client_no, m.stock_no, d.record, ' + (SqlLit $dtStr) + ', d.item_no, COALESCE(NULLIF(RTRIM(ISNULL(d.unit,'''')),''''), RTRIM(ISNULL(i.unit,'''')), ' + (SqlLit $unit) + '), COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0), COALESCE(NULLIF(RTRIM(ISNULL(m.money_code,'''')),''''), ' + (SqlLit $mCode) + '), ' + (NumLit $qty) + ', ' + (NumLit $qty) + ', 0, ' + (NumLit $qty) + ', ROUND(COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0) * ' + (NumLit $qty) + ', 2), '''', '''', NULL, ''n'', ' + (SqlLit $wh) + ', '''', COALESCE(NULLIF(RTRIM(ISNULL(m.stock_man,'''')),''''), ' + (SqlLit $sMan) + '), ''n'', ''新单'', ' + (SqlLit $rmk) + ', ' + (SqlLit $delivNo) + ' FROM cg_stock_master m WITH (UPDLOCK, HOLDLOCK) JOIN cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) ON m.stock_no = d.stock_no JOIN jc_itemdata i ON d.item_no = i.item_no WHERE m.stock_no=' + (SqlLit $poNo) + ' AND d.record=' + $poXh + ' AND m.client_no=' + (SqlLit $client) + ' AND d.item_no=' + (SqlLit $itemNo) + ' AND RTRIM(ISNULL(m.status,''''))=''已确认'' AND RTRIM(ISNULL(d.status,'''')) NOT IN (''已完成'',''已取消'',''中止'',''关闭'')')
    $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''po_insert_mismatch'', 16, 1); ROLLBACK TRAN; RETURN END'
    $verifySql = 'SELECT ''NUVO_SMT_ACCEPT~'' + RTRIM(@accept_no) + ''~END'''
    Invoke-ErpWrite $stmts $verifySql '010718' $Database
  }

  'smt-accept-batch' {   # 010718 SMT PDA multi-line batch receiving under ONE accept_no (record=1..N)
    Test-Permit '010718'
    $sess1 = Require-Session
    if($Database -and $Database -ne $sess1.db){ Write-Host ('[reject] write commands are bound to the session database (' + $sess1.db + ')'); exit 3 }
    if(-not $SmtJsonB64){ Write-Host 'usage: erp.ps1 smt-accept-batch -SmtJsonB64 <base64-utf8-json> -SessionFile <sf> [-Commit -Note "..."]'; exit 1 }
    if($SmtJsonB64.Length -gt 65536){ Write-Host '[reject] SmtJsonB64 exceeds max size (65536 chars)'; exit 1 }
    try {
      $req = ([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($SmtJsonB64))) | ConvertFrom-Json
    } catch {
      Write-Host ('[reject] invalid SmtJsonB64: ' + $_.Exception.Message); exit 1
    }
    $delivNo = $(if($null -ne $req.delivery_no){ ([string]$req.delivery_no -replace '[\x00\r\n]', ' ').Trim() } else { '' })
    $dtStr   = $(if($null -ne $req.accept_date){ ([string]$req.accept_date).Trim() } else { (Get-Date).ToString('yyyy-MM-dd') })
    try { $null = [DateTime]::ParseExact($dtStr, 'yyyy-MM-dd', $null) } catch { Write-Host '[reject] accept_date must be yyyy-MM-dd'; exit 1 }
    $yr      = $dtStr.Substring(0, 4)
    $wh      = $(if($null -ne $req.warehouse -and ([string]$req.warehouse).Trim()){ ([string]$req.warehouse).Trim() } else { '01' })
    $client  = $(if($null -ne $req.client_no){ ([string]$req.client_no).Trim() } else { '' })
    $rmk     = $(if($null -ne $req.remark){ ([string]$req.remark -replace '[\x00\r\n]', ' ').Trim() } else { 'PDA批量收货:' + $sess1.bh })
    $allowOver = [bool]$req.allow_over
    $lines   = @($req.lines)
    if(-not $delivNo -or -not $client -or $lines.Count -lt 1 -or $lines.Count -gt 50){ Write-Host '[reject] delivery_no, client_no, and 1..50 lines are required'; exit 1 }
    Test-Cp936Field 'delivery_no' $delivNo 30
    Test-Cp936Field 'remark' $rmk 60
    $seenKeys = @{}
    $stmts = @(
      ('IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse=' + (SqlLit $wh) + ') BEGIN RAISERROR(''unknown_warehouse'', 16, 1); ROLLBACK TRAN; RETURN END')
    )
    $insertStmts = @()
    $recIdx = 0
    foreach($ln in $lines){
      $recIdx++
      $poNo = $(if($null -ne $ln.po_no){ ([string]$ln.po_no).Trim() } else { '' })
      $poXh = 0
      if(-not [int]::TryParse([string]$ln.po_xh, [ref]$poXh) -or $poXh -le 0){ Write-Host ('[reject] invalid po_xh at line ' + $recIdx); exit 1 }
      $lnClient = $(if($null -ne $ln.client_no){ ([string]$ln.client_no).Trim() } else { $client })
      if($lnClient -ne $client){ Write-Host ('[reject] mixed_suppliers_blocked at line ' + $recIdx); exit 1 }
      $key = $poNo + '#' + $poXh
      if(-not $poNo -or $seenKeys.ContainsKey($key)){ Write-Host ('[reject] invalid or duplicate po line: ' + $key); exit 1 }
      $seenKeys[$key] = $true
      $itemNo = $(if($null -ne $ln.item_no){ ([string]$ln.item_no).Trim() } else { '' })
      if(-not $itemNo){ Write-Host ('[reject] missing item_no at line ' + $recIdx); exit 1 }
      $qty = 0.0
      if(-not [double]::TryParse([string]$ln.qty, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$qty) -or [double]::IsNaN($qty) -or [double]::IsInfinity($qty) -or $qty -le 0){ Write-Host ('[reject] invalid qty at line ' + $recIdx); exit 1 }
      $price = 0.0
      if($null -ne $ln.price -and ([string]$ln.price).Trim() -ne ''){
        if(-not [double]::TryParse([string]$ln.price, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$price) -or [double]::IsNaN($price) -or [double]::IsInfinity($price) -or $price -lt 0){ Write-Host ('[reject] invalid price at line ' + $recIdx); exit 1 }
      }
      $money = [Math]::Round($price * $qty, 2)
      $unit  = $(if($null -ne $ln.unit){ ([string]$ln.unit).Trim() } else { '' })
      $mCode = $(if($null -ne $ln.money_code){ ([string]$ln.money_code).Trim() } else { 'RMB' })
      $sMan  = $(if($null -ne $ln.stock_man){ ([string]$ln.stock_man).Trim() } else { '' })
      $lnRmk = $(if($null -ne $ln.remark -and ([string]$ln.remark).Trim()){ ([string]$ln.remark -replace '[\x00\r\n]', ' ').Trim() } else { $rmk })
      Test-Cp936Field 'unit' $unit 20
      Test-Cp936Field 'money_code' $mCode 10
      Test-Cp936Field 'stock_man' $sMan 20
      Test-Cp936Field 'remark' $lnRmk 60
      $stmts += ('IF NOT EXISTS (SELECT 1 FROM cg_stock_master m WITH (UPDLOCK, HOLDLOCK) JOIN cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) ON m.stock_no = d.stock_no WHERE m.stock_no=' + (SqlLit $poNo) + ' AND d.record=' + $poXh + ' AND m.client_no=' + (SqlLit $client) + ' AND d.item_no=' + (SqlLit $itemNo) + ' AND RTRIM(ISNULL(m.status,''''))=''已确认'' AND RTRIM(ISNULL(d.status,'''')) NOT IN (''已完成'',''已取消'',''中止'',''关闭'')) BEGIN RAISERROR(''po_not_confirmed_or_closed'', 16, 1); ROLLBACK TRAN; RETURN END')
      $stmts += ('IF EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE stock_no=' + (SqlLit $poNo) + ' AND stock_xh=' + $poXh + ' AND RTRIM(ISNULL(custom2,''''))=' + (SqlLit $delivNo) + ') BEGIN RAISERROR(''duplicate_delivery_scan'', 16, 1); ROLLBACK TRAN; RETURN END')
      if(-not $allowOver){
        $stmts += ('IF EXISTS (SELECT 1 FROM cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) WHERE d.stock_no=' + (SqlLit $poNo) + ' AND d.record=' + $poXh + ' AND ' + (NumLit $qty) + ' > (ISNULL(d.amount,0) - ISNULL(d.delivery_amount,0) - ISNULL((SELECT SUM(ISNULL(a.should_amount,0)) FROM cg_accept_account a WITH (UPDLOCK, HOLDLOCK) WHERE a.stock_no=d.stock_no AND a.stock_xh=d.record AND RTRIM(ISNULL(a.status,'''')) IN (''新单'',''可入库'',''检验'') AND ISNULL(a.should_amount,0) > 0), 0) + 0.0001)) BEGIN RAISERROR(''over_delivery_blocked'', 16, 1); ROLLBACK TRAN; RETURN END')
      }
      $insertStmts += ('INSERT INTO cg_accept_account (accept_no, record, client_no, stock_no, stock_xh, accept_date, item_no, unit, price, money_code, should_amount, fact_amount, refuse_amount, amount, money, check_info, check_man, check_date, check_result, store_no, store_man, stock_man, invoice_bz, status, remark, custom2) SELECT @accept_no, ' + $recIdx + ', m.client_no, m.stock_no, d.record, ' + (SqlLit $dtStr) + ', d.item_no, COALESCE(NULLIF(RTRIM(ISNULL(d.unit,'''')),''''), RTRIM(ISNULL(i.unit,'''')), ' + (SqlLit $unit) + '), COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0), COALESCE(NULLIF(RTRIM(ISNULL(m.money_code,'''')),''''), ' + (SqlLit $mCode) + '), ' + (NumLit $qty) + ', ' + (NumLit $qty) + ', 0, ' + (NumLit $qty) + ', ROUND(COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0) * ' + (NumLit $qty) + ', 2), '''', '''', NULL, ''n'', ' + (SqlLit $wh) + ', '''', COALESCE(NULLIF(RTRIM(ISNULL(m.stock_man,'''')),''''), ' + (SqlLit $sMan) + '), ''n'', ''新单'', ' + (SqlLit $lnRmk) + ', ' + (SqlLit $delivNo) + ' FROM cg_stock_master m WITH (UPDLOCK, HOLDLOCK) JOIN cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) ON m.stock_no = d.stock_no JOIN jc_itemdata i ON d.item_no = i.item_no WHERE m.stock_no=' + (SqlLit $poNo) + ' AND d.record=' + $poXh + ' AND m.client_no=' + (SqlLit $client) + ' AND d.item_no=' + (SqlLit $itemNo) + ' AND RTRIM(ISNULL(m.status,''''))=''已确认'' AND RTRIM(ISNULL(d.status,'''')) NOT IN (''已完成'',''已取消'',''中止'',''关闭'')')
      $insertStmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''po_insert_mismatch'', 16, 1); ROLLBACK TRAN; RETURN END'
    }
    $Target = $delivNo + '(' + $lines.Count + '行)'
    $stmts += 'DECLARE @accept_no CHAR(10)'
    $stmts += ('SELECT @accept_no = ' + (SqlLit $yr) + ' + RIGHT(''000000'' + CAST(ISNULL(MAX(CAST(SUBSTRING(accept_no,5,6) AS INT)),0) + 1 AS VARCHAR(6)), 6) FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE SUBSTRING(accept_no,1,4) = ' + (SqlLit $yr) + ' AND LEN(RTRIM(accept_no)) = 10 AND SUBSTRING(accept_no,5,6) NOT LIKE ''%[^0-9]%'' COLLATE Chinese_PRC_BIN')
    $stmts += $insertStmts
    $verifySql = 'SELECT ''NUVO_SMT_ACCEPT~'' + RTRIM(@accept_no) + ''~END'''
    Invoke-ErpWrite $stmts $verifySql '010718' $Database
  }

  'smt-accept-to-1001' {   # 011001 SMT PDA putaway -> optional atomic cg_accept_account promotion + 1001 draft
    Test-Permit '011001'
    $sess1 = Require-Session
    if($Database -and $Database -ne $sess1.db){ Write-Host ('[reject] write commands are bound to the session database (' + $sess1.db + ')'); exit 3 }
    if(-not $SmtJsonB64){ Write-Host 'usage: erp.ps1 smt-accept-to-1001 -SmtJsonB64 <base64-utf8-json> -SessionFile <sf> [-Commit -Note "..."]'; exit 1 }
    if($SmtJsonB64.Length -gt 24000){ Write-Host '[reject] SmtJsonB64 exceeds max size (24000 chars)'; exit 1 }
    try {
      $req = ([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($SmtJsonB64))) | ConvertFrom-Json
    } catch {
      Write-Host ('[reject] invalid SmtJsonB64: ' + $_.Exception.Message); exit 1
    }
    $accNo   = $(if($null -ne $req.accept_no){ ([string]$req.accept_no).Trim() } else { '' })
    $wh      = $(if($null -ne $req.warehouse -and ([string]$req.warehouse).Trim()){ ([string]$req.warehouse).Trim() } else { '01' })
    $client  = $(if($null -ne $req.client_no){ ([string]$req.client_no).Trim() } else { '' })
    $deptNo  = $(if($null -ne $req.dept_no -and ([string]$req.dept_no).Trim()){ ([string]$req.dept_no).Trim() } else { '0111' })
    $djVal   = $(if($null -ne $req.dj_no){ ([string]$req.dj_no -replace '[\x00\r\n]', ' ').Trim() } else { '' })
    $rmk     = $(if($null -ne $req.remark){ ([string]$req.remark -replace '[\x00\r\n]', ' ').Trim() } else { '' })
    $today   = $(if($null -ne $req.bill_date -and ([string]$req.bill_date).Trim()){ ([string]$req.bill_date).Trim() } else { (Get-Date).ToString('yyyy-MM-dd') })
    try { $null = [DateTime]::ParseExact($today, 'yyyy-MM-dd', $null) } catch { Write-Host '[reject] bill_date must be yyyy-MM-dd'; exit 1 }
    $yr      = $today.Substring(0, 4)
    $chkMan  = $(if($null -ne $req.iqc_inspector -and ([string]$req.iqc_inspector).Trim()){ ([string]$req.iqc_inspector -replace '[\x00\r\n]', ' ').Trim() } else { '' })
    $chkInfo = $(if($null -ne $req.iqc_note -and ([string]$req.iqc_note).Trim()){ ([string]$req.iqc_note -replace '[\x00\r\n]', ' ').Trim() } else { 'PDA-IQC合格放行' })
    $reqLines = @($req.lines)
    if(-not $accNo -or -not $client -or $reqLines.Count -eq 0 -or $reqLines.Count -gt 50){ Write-Host '[reject] accept_no, client_no and 1..50 lines are required'; exit 1 }
    Test-Cp936Field 'dj_no' $djVal 10
    Test-Cp936Field 'remark' $rmk 100
    Test-Cp936Field 'iqc_note' $chkInfo 60
    if($chkMan){ Test-Cp936Field 'iqc_inspector' $chkMan 10 }
    $hasPromote = [bool]($reqLines | Where-Object { [bool]$_.promote })
    if($hasPromote -and -not $chkMan){ Write-Host '[reject] promote=true requires non-empty iqc_inspector'; exit 1 }
    $Target = $accNo
    $opName = $(if($sess1.yhmc){ [string]$sess1.yhmc } else { [string]$sess1.bh })
    $stmts = @(
      ('IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse=' + (SqlLit $wh) + ') BEGIN RAISERROR(''unknown_warehouse'', 16, 1); ROLLBACK TRAN; RETURN END'),
      ('IF NOT EXISTS (SELECT 1 FROM rs_dept WHERE dept_no=' + (SqlLit $deptNo) + ') BEGIN RAISERROR(''unknown_dept'', 16, 1); ROLLBACK TRAN; RETURN END')
    )
    $detailStmts = @()
    $seenXh = @{}
    $seenPlanXh = @{}
    $hasSplit = $false
    $splitCount = 0
    foreach($ln in $reqLines){
      $xh = 0; $planXh = 0; $amt = 0.0; $prc = 0.0; $origAmt = 0.0; $splitRem = 0.0; $stockXh = 0
      if(-not [int]::TryParse([string]$ln.xh, [ref]$xh) -or $xh -le 0){ Write-Host '[reject] invalid line xh'; exit 1 }
      if(-not [int]::TryParse([string]$ln.plan_xh, [ref]$planXh) -or $planXh -le 0){ Write-Host '[reject] invalid plan_xh'; exit 1 }
      if($seenXh.ContainsKey($xh) -or $seenPlanXh.ContainsKey($planXh)){ Write-Host '[reject] duplicate xh or plan_xh in lines'; exit 1 }
      $seenXh[$xh] = $true; $seenPlanXh[$planXh] = $true
      if(-not [double]::TryParse([string]$ln.amount, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$amt) -or [double]::IsNaN($amt) -or [double]::IsInfinity($amt) -or $amt -le 0){ Write-Host '[reject] invalid line amount'; exit 1 }
      if(-not [double]::TryParse([string]$ln.price, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$prc) -or [double]::IsNaN($prc) -or [double]::IsInfinity($prc) -or $prc -lt 0){ Write-Host '[reject] invalid line price'; exit 1 }
      $qMode = $(if($null -ne $ln.qty_mode -and ([string]$ln.qty_mode).Trim()){ ([string]$ln.qty_mode).Trim().ToLower() } else { 'exact' })
      if($qMode -notin @('exact','split','adjust')){ Write-Host '[reject] invalid qty_mode'; exit 1 }
      if($null -ne $ln.orig_amount -and [string]$ln.orig_amount -ne ''){ if(-not [double]::TryParse([string]$ln.orig_amount, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$origAmt) -or $origAmt -lt 0){ Write-Host '[reject] invalid orig_amount'; exit 1 } } else { $origAmt = $amt }
      if($null -ne $ln.split_remainder -and [string]$ln.split_remainder -ne ''){ if(-not [double]::TryParse([string]$ln.split_remainder, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$splitRem) -or $splitRem -lt 0){ Write-Host '[reject] invalid split_remainder'; exit 1 } }
      if($null -ne $ln.stock_xh -and [string]$ln.stock_xh -ne ''){
        if(-not [int]::TryParse([string]$ln.stock_xh, [ref]$stockXh) -or $stockXh -lt 0){ Write-Host '[reject] invalid stock_xh'; exit 1 }
      }
      $qReason = $(if($null -ne $ln.qty_reason){ ([string]$ln.qty_reason -replace '[\x00\r\n;]', ' ').Trim() } else { '' })
      if($qMode -eq 'split' -and ($splitRem -le 0 -or $reqLines.Count -ne 1)){ Write-Host '[reject] split requires single line and positive split_remainder'; exit 1 }
      $mny = [Math]::Round($prc * $amt, 2)
      $ino = $(if($null -ne $ln.item_no){ ([string]$ln.item_no).Trim() } else { '' })
      $loc = $(if($null -ne $ln.location){ ([string]$ln.location -replace '[\x00\r\n]', ' ').Trim() } else { '' })
      $ord = $(if($null -ne $ln.order_no){ ([string]$ln.order_no).Trim() } else { '' })
      if(-not $ino -or -not $loc){ Write-Host '[reject] line item_no and location are required'; exit 1 }
      Test-Cp936Field 'item_no' $ino 40
      Test-Cp936Field 'location' $loc 40
      Test-Cp936Field 'qty_reason' $qReason 40
      $stmts += ('IF (SELECT COUNT(*) FROM kc_kczz WHERE item_no=' + (SqlLit $ino) + ' AND warehouse=' + (SqlLit $wh) + ') > 1 BEGIN RAISERROR(''multi_location_redline'', 16, 1); ROLLBACK TRAN; RETURN END')
      $stmts += ('IF EXISTS (SELECT 1 FROM kc_account_detail d WITH (UPDLOCK, HOLDLOCK) JOIN kc_account_master m ON d.id = m.id WHERE d.plan_no=' + (SqlLit $accNo) + ' AND d.plan_xh=' + $planXh + ' AND m.event_no=''1001'') BEGIN RAISERROR(''duplicate_1001_blocked'', 16, 1); ROLLBACK TRAN; RETURN END')
      if($ord -and $stockXh -gt 0){
        $totNeed = $(if($qMode -eq 'split'){ $amt + $splitRem } else { $amt })
        $stmts += ('DECLARE @po_qty_' + $xh + ' DECIMAL(18,4), @po_deliv_' + $xh + ' DECIMAL(18,4), @other_open_' + $xh + ' DECIMAL(18,4)')
        $stmts += ('SELECT @po_qty_' + $xh + ' = ISNULL(amount,0), @po_deliv_' + $xh + ' = ISNULL(delivery_amount,0) FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) WHERE stock_no=' + (SqlLit $ord) + ' AND record=' + $stockXh)
        $stmts += ('SELECT @other_open_' + $xh + ' = ISNULL(SUM(CASE WHEN ISNULL(amount,0) > 0 THEN ISNULL(amount,0) ELSE ISNULL(should_amount,0) END), 0) FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE stock_no=' + (SqlLit $ord) + ' AND stock_xh=' + $stockXh + ' AND RTRIM(ISNULL(status,'''')) IN (''新单'',''可入库'',''检验'') AND NOT (accept_no=' + (SqlLit $accNo) + ' AND record=' + $planXh + ')')
        $stmts += ('IF ISNULL(@po_qty_' + $xh + ', 0) > 0 AND (@po_deliv_' + $xh + ' + ISNULL(@other_open_' + $xh + ', 0) + ' + (NumLit $totNeed) + ') > (@po_qty_' + $xh + ' + 0.0001) BEGIN RAISERROR(''over_po_qty_blocked'', 16, 1); ROLLBACK TRAN; RETURN END')
      }
      if($qMode -eq 'split' -and $splitRem -gt 0){
        $splitCount++
        if($splitCount -gt 1){ Write-Host '[reject] at most one split line is allowed per smt-accept-to-1001 call'; exit 1 }
        $hasSplit = $true
        $remMny = [Math]::Round($prc * $splitRem, 2)
        $splitInfo = ('分批拆自#' + $planXh)
        $splitChkExpr = $(if($chkMan){ 'CASE WHEN RTRIM(ISNULL(check_man,''''))='''' THEN ' + (SqlLit $chkMan) + ' ELSE check_man END' } else { 'check_man' })
        $stmts += 'DECLARE @split_rec INT'
        $stmts += ('SELECT @split_rec = ISNULL(MAX(record), 0) + 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE accept_no=' + (SqlLit $accNo))
        $stmts += ('INSERT INTO cg_accept_account (accept_no, record, client_no, stock_no, stock_xh, accept_date, item_no, unit, price, money_code, should_amount, fact_amount, refuse_amount, amount, money, check_info, check_man, check_date, check_result, store_no, store_man, stock_man, invoice_bz, invoice_no, status, remark, custom2, color) SELECT accept_no, @split_rec, client_no, stock_no, stock_xh, accept_date, item_no, unit, price, money_code, ' + (NumLit $splitRem) + ', ' + (NumLit $splitRem) + ', 0, ' + (NumLit $splitRem) + ', ' + (NumLit $remMny) + ', ' + (SqlLit $splitInfo) + ', ' + $splitChkExpr + ', ISNULL(check_date, GETDATE()), ''y'', store_no, store_man, stock_man, invoice_bz, invoice_no, ''可入库'', remark, custom2, color FROM cg_accept_account WHERE accept_no=' + (SqlLit $accNo) + ' AND record=' + $planXh + ' AND item_no=' + (SqlLit $ino) + ' AND client_no=' + (SqlLit $client) + ' AND RTRIM(ISNULL(status,'''')) IN (''新单'',''可入库'')')
        $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''cg_accept_split_failed'', 16, 1); ROLLBACK TRAN; RETURN END'
      }
      if([bool]$ln.promote){
        $shouldPart = $(if($qMode -eq 'split'){ 'should_amount=' + (NumLit $amt) + ', ' } else { '' })
        $stmts += ('UPDATE cg_accept_account SET status=''可入库'', check_result=''y'', ' + $shouldPart + 'fact_amount=' + (NumLit $amt) + ', refuse_amount=0, amount=' + (NumLit $amt) + ', money=' + (NumLit $mny) + ', check_man=' + (SqlLit $chkMan) + ', check_date=GETDATE(), check_info=' + (SqlLit $chkInfo) + ' WHERE accept_no=' + (SqlLit $accNo) + ' AND record=' + $planXh + ' AND item_no=' + (SqlLit $ino) + ' AND client_no=' + (SqlLit $client) + ' AND RTRIM(ISNULL(status,''''))=''新单''')
        $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''cg_accept_account_state_changed'', 16, 1); ROLLBACK TRAN; RETURN END'
      } elseif($qMode -eq 'split'){
        $stmts += ('UPDATE cg_accept_account SET should_amount=' + (NumLit $amt) + ', fact_amount=' + (NumLit $amt) + ', amount=' + (NumLit $amt) + ', money=' + (NumLit $mny) + ' WHERE accept_no=' + (SqlLit $accNo) + ' AND record=' + $planXh + ' AND item_no=' + (SqlLit $ino) + ' AND client_no=' + (SqlLit $client) + ' AND RTRIM(ISNULL(status,''''))=''可入库'' AND LOWER(RTRIM(ISNULL(check_result,'''')))=''y''')
        $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''cg_accept_account_not_ready'', 16, 1); ROLLBACK TRAN; RETURN END'
      } elseif($qMode -eq 'adjust' -and [Math]::Abs($amt - $origAmt) -gt 0.0001){
        $adjNote = Truncate-Cp936 ('少入:' + $qReason) 30
        $stmts += ('IF NOT EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE accept_no=' + (SqlLit $accNo) + ' AND record=' + $planXh + ' AND item_no=' + (SqlLit $ino) + ' AND client_no=' + (SqlLit $client) + ' AND RTRIM(ISNULL(status,''''))=''可入库'' AND LOWER(RTRIM(ISNULL(check_result,'''')))=''y'' AND ISNULL(amount,0) + 0.0001 >= ' + (NumLit $amt) + ') BEGIN RAISERROR(''exceeds_iqc_pass_qty'', 16, 1); ROLLBACK TRAN; RETURN END')
        $stmts += ('UPDATE cg_accept_account SET fact_amount=' + (NumLit $amt) + ', refuse_amount=ISNULL(refuse_amount,0)+(ISNULL(amount,0)-' + (NumLit $amt) + '), amount=' + (NumLit $amt) + ', money=' + (NumLit $mny) + ', remark=CASE WHEN DATALENGTH(RTRIM(ISNULL(remark,''''))) <= 25 THEN RTRIM(ISNULL(remark,'''')) + '' '' + ' + (SqlLit $adjNote) + ' ELSE RTRIM(ISNULL(remark,'''')) END WHERE accept_no=' + (SqlLit $accNo) + ' AND record=' + $planXh + ' AND item_no=' + (SqlLit $ino) + ' AND client_no=' + (SqlLit $client) + ' AND RTRIM(ISNULL(status,''''))=''可入库'' AND LOWER(RTRIM(ISNULL(check_result,'''')))=''y''')
        $stmts += 'IF @@ROWCOUNT <> 1 BEGIN RAISERROR(''cg_accept_account_not_ready'', 16, 1); ROLLBACK TRAN; RETURN END'
      } else {
        $stmts += ('IF NOT EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE accept_no=' + (SqlLit $accNo) + ' AND record=' + $planXh + ' AND item_no=' + (SqlLit $ino) + ' AND client_no=' + (SqlLit $client) + ' AND RTRIM(ISNULL(status,''''))=''可入库'' AND LOWER(RTRIM(ISNULL(check_result,'''')))=''y'') BEGIN RAISERROR(''cg_accept_account_not_ready'', 16, 1); ROLLBACK TRAN; RETURN END')
      }
      $detailStmts += ('INSERT INTO kc_account_detail (id, xh, item_no, location, order_no, h_amount, amount, price, money, plan_no, plan_xh, status) VALUES (@rkd_id, ' + $xh + ', ' + (SqlLit $ino) + ', ' + (SqlLit $loc) + ', ' + (SqlLit $ord) + ', ' + (NumLit $amt) + ', ' + (NumLit $amt) + ', ' + (NumLit $prc) + ', ' + (NumLit $mny) + ', ' + (SqlLit $accNo) + ', ' + $planXh + ', '''')')
    }
    $stmts += 'DECLARE @rkd_id CHAR(10)'
    $stmts += ('SELECT @rkd_id = ''s'' + ' + (SqlLit $yr) + ' + RIGHT(''00000'' + CAST(ISNULL(MAX(CAST(SUBSTRING(id,6,5) AS INT)),0) + 1 AS VARCHAR(5)), 5) FROM kc_account_master WITH (UPDLOCK, HOLDLOCK) WHERE id LIKE ' + (SqlLit ('s' + $yr + '%')) + ' AND LEN(RTRIM(id)) = 10 AND SUBSTRING(id,6,5) NOT LIKE ''%[^0-9]%'' COLLATE Chinese_PRC_BIN')
    $stmts += 'IF EXISTS (SELECT 1 FROM kc_account_detail WHERE id = @rkd_id) BEGIN RAISERROR(''rkd_id_collision'', 16, 1); ROLLBACK TRAN; RETURN END'
    $stmts += ('INSERT INTO kc_account_master (id, dj_no, event_no, sf_flag, is_tzd, warehouse, client_no, dept_no, kd_man, h_date, i_date, by_man, status, remark) VALUES (@rkd_id, ' + (SqlLit $djVal) + ', ''1001'', ''s'', ''n'', ' + (SqlLit $wh) + ', ' + (SqlLit $client) + ', ' + (SqlLit $deptNo) + ', ' + (SqlLit $opName) + ', ' + (SqlLit $today) + ', GETDATE(), '''', ''新单'', ' + (SqlLit $rmk) + ')')
    $stmts += $detailStmts
    $verifySql = $(if($hasSplit){ 'SELECT ''NUVO_SMT_1001~'' + RTRIM(@rkd_id) + ''~END'' + CHAR(10) + ''NUVO_SMT_SPLIT~'' + CAST(@split_rec AS VARCHAR(10)) + ''~END''' } else { 'SELECT ''NUVO_SMT_1001~'' + RTRIM(@rkd_id) + ''~END''' })
    Invoke-ErpWrite $stmts $verifySql '011001' $Database
  }

  default {
    Write-Host @'
SKSoft ERP CLI v5.1 (read + write; live permits; guarded transactions; native-parity writes)
  --- identity ---
  login -User <bh> -FromStore -Database newnuvo -SessionFile sessions/erp-<bh>-<db>.json
                                               app login (password read from xt_yh inside
                                               the script; never on the command line)
  login                                          host-identity auto login (erp-identity.json)
  whoami / logout
  --- read ---
  menu [-All] [-Leaf] [-User bh]          function catalog (xt_xtcd)
  query -Sql "SELECT ..." [-Database db]  ONE read-only SELECT (xt_yh/yhmm refused; no
                                         second statement, no exec/ddl; db from whitelist)
  tables [-Like cg_%] / schema <table> / table <table> [-Where "..."]
  log [-User bh] [-Module kw] [-Days 7]   audit trail (xt_rz)
  users / whois -User <bh> / perms -User <bh> / version / dbs
  --- write (LIVE permit check, XACT_ABORT txn with in-txn guards, xt_rz audit
              incl. FAILED rows, DRY-RUN default, -Commit applies, bound to
              the SESSION database - cross-db writes rejected; need an explicit
              -SessionFile of the requesting operator - the host default
              session (admin) is query-only) ---
  user-add <bh> -Name <n> [-Pass <pw>] / user-passwd <bh> [-NewPass <pw>] / user-del <bh>
      password from $env:ERP_PASS (or -Pass, which lands in the event log); never echoed;
      protected ops (mll) rejected
  grant <bh> -Cdbh <010707|0107*|ALL> / revoke <bh> -Cdbh <...>          (010116/010117)
  po-new -Client <no> -Items "item:qty:price;..." [-MoneyCode RMB] [-TaxRate 13]
         [-DeptNo d] [-StockMan name] [-DeliveryDate yyyy-MM-dd]          (010707)
      per-line delivery_date + price_tax filled natively; stock_man defaults to you
  po-status <stock_no> -Status <confirmed|cancelled>   (新单 only, once)   (010708/010711)
  stock-new -Event <1001|1005|2002|...> -Warehouse <wh>
            -Items "item:qty[:price[:location[:order_no[:plan_xh]]]];..."
            [-PoNo po] [-DjNo ext-no] [-DeptNo d] [-ByMan name] [-Location bin]
      plan_xh = kc_mrp.id of the plan line: fills order_no + custom2(订单产品) + custom4(组件)
      doc numbers: s-pool for receipts (1001-1014), f-pool for issues (2001-2016)
      native conventions: h_date date-only, is_tzd='n', line location defaults to the
      item_no, h_amount only on 1001/1002/1004/2009/2013/2001/2002; warehouse must
      exist, -DeptNo must be a real rs_dept code (010501 ...)
      1001 + -PoNo: detail.order_no set, supplier inherited from PO
  stock-audit <doc-id> [-AllowNegative]   audit + ONE ledger statement keyed
      (item_no, warehouse) on the line amount, like the PB audit windows; only
      reference-free docs of pure-ledger events (1005-7,1011,1012,1014,2004-7,2010,
      2015,2016); 2003/2002/1002/1001/2009/1013/1004/2013/2014/2001/1010 and any
      doc with order/plan/lot/customer/external-no refs -> refuse, audit in desktop
      ERP (their native audit has side effects the CLI must not approximate)
  stock-check [-Item <item_no> [-Warehouse wh]] | [-Days n]   read-only: ledger vs
      detail ledger with the ERP's own rule (proc_kczz_mxz_check); run after writes
  item-new -Item <no> -Name <n> [-Type 1] [-Spec s] [-Unit u] [-Warehouse 01]  (010403)
      fills is_check='n', item_status='在生产', warehouse='01' like native rows
  bom-add -Item <parent> -Sub <child> -Amount <n> / bom-del -Item <p> [-Sub c]  (010408)
  supplier-new -Client <no> -Name <n> [-Type 001] [-Area 002]             (010415)
  exec -Sql "INSERT/UPDATE/DELETE ..."  raw txn SQL (admin 010116; split on ; AND
      newlines, every statement whitelisted; SELECT INTO / xt_yh / xt_yhqx / xt_rz
      refused) - LOCKED: interactive maintenance only by a maintenance operator,
      refused under the protected operator (never from the bot)
  every -Commit needs -Note "<approved by whom: what>" (write-log.jsonl)
  events: in 1001 PO / 1002-3 production / 1004 outside / 1013 outside-return /
          1005 misc (+1006 repair,1007 gain,1010 sales-ret,1011 shop-ret,1012 gift,1014 tool-ret)
          out 2002 production / 2003 supp / 2009 PO-return / 2013 outside /
          2001 sales / 2005 misc (+2004,2006,2007 scrap,2010,2014,2015 tool,2016)
          NOT via CLI (two-sided): 1008/2008 transfer, 1009 bin move, 2011/2012 branch
dbs: nuvo newnuvo maixu hangka skdz iqc
'@
  }
}

