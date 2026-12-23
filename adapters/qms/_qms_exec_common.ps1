<#
.SYNOPSIS
  Shared PowerShell 5.1 helper library for NuVo QMS executors.

.DESCRIPTION
  Must remain UTF-8 WITH BOM for Windows PowerShell 5.1 parsing.
  Provides:
  - Controlled config/DB resolution (NUVO_QMS_ROOT / NUVO_QMS_DB_CONFIG / NUVO_QMS_RO_DB_CONFIG / NUVO_QMS_SQL_DB)
  - DPAPI SecureString decryption (zero plaintext fallback)
  - Raw UTF-8 stdout framing writer (immune to CP936 console errors)
  - SQL Server 1205 deadlock detection & backoff
  - Strict Path.GetFullPath containment validation
  - Fail-visible JSONL audit log writer (no empty catch {}, no silent %TEMP% fallback)
#>

Set-StrictMode -Version Latest

$script:QmsUtf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Unprotect-QmsSecureString {
    param([Parameter(Mandatory = $true)][string]$Encrypted)
    $sec = ConvertTo-SecureString -String $Encrypted
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try {
        return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

function Resolve-QmsDbConfigPath {
    param(
        [string]$ExplicitPath = "",
        [switch]$PreferReadOnly
    )
    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        return $ExplicitPath.Trim()
    }
    if ($PreferReadOnly -and -not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_RO_DB_CONFIG)) {
        return $env:NUVO_QMS_RO_DB_CONFIG.Trim()
    }
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_DB_CONFIG)) {
        return $env:NUVO_QMS_DB_CONFIG.Trim()
    }
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_ROOT)) {
        return (Join-Path $env:NUVO_QMS_ROOT.Trim() "qms-db.json")
    }
    return "D:\work\kustom-qms\qms-db.json"
}

function Resolve-QmsAuditLogPath {
    param(
        [string]$ExplicitPath = "",
        [Parameter(Mandatory = $true)][string]$FileName
    )
    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        return $ExplicitPath.Trim()
    }
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_ROOT)) {
        return (Join-Path (Join-Path $env:NUVO_QMS_ROOT.Trim() "qmsquery\_logs") $FileName)
    }
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_STATE_DIR)) {
        return (Join-Path (Join-Path $env:NUVO_STATE_DIR.Trim() "qms\_logs") $FileName)
    }
    return (Join-Path "D:\work\kustom-qms\qmsquery\_logs" $FileName)
}

function Resolve-QmsConnectionString {
    param(
        [string]$ConfigPath = "",
        [string]$DatabaseOverride = "",
        [string]$DefaultDatabase = "NUVOSQL",
        [switch]$UseConfigDatabase,
        [string]$AppName = "nuvo-qms-exec",
        [int]$ConnectTimeout = 10,
        [switch]$PreferReadOnly,
        [string[]]$AllowedDatabases = @("NUVOSQL")
    )
    $resolvedCfg = Resolve-QmsDbConfigPath -ExplicitPath $ConfigPath -PreferReadOnly:$PreferReadOnly
    if (-not (Test-Path -LiteralPath $resolvedCfg)) {
        throw "QMS DB config not found: $resolvedCfg (set NUVO_QMS_DB_CONFIG or NUVO_QMS_ROOT)"
    }
    $raw = [System.IO.File]::ReadAllText($resolvedCfg, [System.Text.Encoding]::UTF8)
    $cfg = $raw | ConvertFrom-Json

    $server = ""
    foreach ($k in @("server", "host", "data_source")) {
        if ($cfg.PSObject.Properties.Name -contains $k -and $cfg.$k) {
            $server = ([string]$cfg.$k).Trim()
            break
        }
    }
    $user = ""
    foreach ($k in @("user", "uid", "username")) {
        if ($cfg.PSObject.Properties.Name -contains $k -and $cfg.$k) {
            $user = ([string]$cfg.$k).Trim()
            break
        }
    }
    $database = ""
    if (-not [string]::IsNullOrWhiteSpace($DatabaseOverride)) {
        $database = $DatabaseOverride.Trim()
    } elseif (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_SQL_DB)) {
        $database = $env:NUVO_QMS_SQL_DB.Trim()
    } elseif ($UseConfigDatabase -and $cfg.PSObject.Properties.Name -contains "database" -and $cfg.database) {
        $database = ([string]$cfg.database).Trim()
    } elseif (-not [string]::IsNullOrWhiteSpace($DefaultDatabase)) {
        $database = $DefaultDatabase.Trim()
    } else {
        $database = "NUVOSQL"
    }

    if ($AllowedDatabases -and $AllowedDatabases.Count -gt 0) {
        $dbAllowed = $false
        foreach ($adb in $AllowedDatabases) {
            if ($database.Equals($adb, [System.StringComparison]::OrdinalIgnoreCase)) {
                $dbAllowed = $true
                break
            }
        }
        if (-not $dbAllowed) {
            throw "Refusing to connect to disallowed database '$database' (allowed: $($AllowedDatabases -join ', '))"
        }
    }

    if ([string]::IsNullOrWhiteSpace($server) -or [string]::IsNullOrWhiteSpace($user)) {
        throw "QMS DB config missing required 'server' or 'user': $resolvedCfg"
    }

    if (-not ($cfg.PSObject.Properties.Name -contains "pwd_secure") -or [string]::IsNullOrWhiteSpace([string]$cfg.pwd_secure)) {
        throw "QMS DB config missing DPAPI 'pwd_secure' field: $resolvedCfg (plaintext passwords are not allowed)"
    }
    $plainPwd = Unprotect-QmsSecureString -Encrypted ([string]$cfg.pwd_secure)

    $builder = New-Object System.Data.SqlClient.SqlConnectionStringBuilder
    $builder["Data Source"] = $server
    $builder["Initial Catalog"] = $database
    $builder["User ID"] = $user
    $builder["Password"] = $plainPwd
    $builder["Connect Timeout"] = $ConnectTimeout
    $builder["Encrypt"] = $false
    $builder["TrustServerCertificate"] = $true
    $builder["Application Name"] = $AppName
    return $builder.ConnectionString
}

function Write-QmsUtf8Stdout {
    param([Parameter(Mandatory = $true)][string]$Text)
    $bytes = $script:QmsUtf8NoBom.GetBytes($Text + "`n")
    $outStream = [Console]::OpenStandardOutput()
    $outStream.Write($bytes, 0, $bytes.Length)
    $outStream.Flush()
}

function Test-QmsSqlDeadlock {
    param([object]$ErrorRecordOrException)
    $ex = $ErrorRecordOrException
    if ($null -ne $ex -and $ex -is [System.Management.Automation.ErrorRecord]) {
        $ex = $ex.Exception
    }
    $depth = 0
    while ($null -ne $ex -and $depth -lt 10) {
        if ($ex -is [System.Data.SqlClient.SqlException]) {
            if ($ex.Number -eq 1205) { return $true }
            foreach ($sqlErr in $ex.Errors) {
                if ($sqlErr.Number -eq 1205) { return $true }
            }
            return $false
        }
        $ex = $ex.InnerException
        $depth++
    }
    return $false
}

function Wait-QmsDeadlockBackoff {
    param(
        [Parameter(Mandatory = $true)][int]$Attempt,
        [int[]]$DelaysMs = @(150, 350, 750)
    )
    $idx = [Math]::Max(0, [Math]::Min($Attempt - 1, $DelaysMs.Count - 1))
    $jitter = Get-Random -Minimum 0 -Maximum 151
    Start-Sleep -Milliseconds ($DelaysMs[$idx] + $jitter)
}

function Assert-QmsPathContained {
    param(
        [Parameter(Mandatory = $true)][string]$BaseDir,
        [Parameter(Mandatory = $true)][string]$CandidatePath,
        [string]$Label = "path"
    )
    if ([string]::IsNullOrWhiteSpace($BaseDir)) {
        throw "BaseDir is empty when validating $Label"
    }
    if ([string]::IsNullOrWhiteSpace($CandidatePath)) {
        throw "$Label is empty"
    }
    if ($CandidatePath.IndexOf([char]0) -ge 0) {
        throw "$Label contains NUL character"
    }
    $fullBase = [System.IO.Path]::GetFullPath($BaseDir)
    $sep = [System.IO.Path]::DirectorySeparatorChar
    $basePrefix = $fullBase.TrimEnd($sep, [System.IO.Path]::AltDirectorySeparatorChar) + $sep
    $fullCandidate = [System.IO.Path]::GetFullPath($CandidatePath)
    if (-not $fullCandidate.StartsWith($basePrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Path containment violation for ${Label}: '$fullCandidate' is outside '$fullBase'"
    }
    return $fullCandidate
}

function Append-QmsAuditLog {
    param(
        [Parameter(Mandatory = $true)][string]$AuditPath,
        [Parameter(Mandatory = $true)][object]$Entry,
        [int]$Depth = 10
    )
    if ([string]::IsNullOrWhiteSpace($AuditPath)) {
        $msg = "Audit log path is empty; entry was not persisted."
        [Console]::Error.WriteLine("[WARN] $msg")
        return @{ written = $false; warning = $msg }
    }
    try {
        $auditDir = Split-Path -Parent $AuditPath
        if ($auditDir -and -not (Test-Path -LiteralPath $auditDir)) {
            New-Item -ItemType Directory -Path $auditDir -Force | Out-Null
        }
        $line = ($Entry | ConvertTo-Json -Depth $Depth -Compress) + "`n"
        [System.IO.File]::AppendAllText($AuditPath, $line, $script:QmsUtf8NoBom)
        return @{ written = $true; warning = "" }
    } catch {
        $msg = "Failed to append audit log ($AuditPath): $($_.Exception.Message)"
        [Console]::Error.WriteLine("[WARN] $msg")
        return @{ written = $false; warning = $msg }
    }
}
