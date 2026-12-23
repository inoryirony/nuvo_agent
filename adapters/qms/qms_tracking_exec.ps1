<#
.SYNOPSIS
  Safe, parameterized SQL Server executor for NUVOSQL.dbo.试用跟踪记录 bottom-half lookup and writeback.

.DESCRIPTION
  Security invariants:
    1. Strict bottom-half column allowlist enforced directly in PowerShell (never trusts raw column names).
    2. All SQL values are bound strictly via System.Data.SqlClient.SqlParameter with explicit SqlDbType.
    3. Every write runs inside a Serializable transaction, locks the exact row via
       `WHERE ID = @id AND 跟踪单号 = @trackingNo`, verifies @@ROWCOUNT == 1, and rolls back on any mismatch.
    4. Default mode is DRY-RUN: executes the UPDATE, reads before/after snapshots, and ALWAYS executes ROLLBACK.
    5. Only `-Commit` commits the transaction and appends a structured JSONL audit record to tracking-write-audit.jsonl.
    6. Output is framed with `NUVO_QMS_JSON~...~END` in UTF-8 so callers fail loud on encoding/truncation.
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("lookup", "write")]
    [string]$Action,

    [string]$TrackingNo = "",

    [int]$RecordId = 0,

    [string]$PayloadFile = "",

    [switch]$Commit,

    [string]$ConnectionString = "",

    [string]$Config = "",

    [string]$AuditLogPath = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

. (Join-Path $PSScriptRoot "_qms_exec_common.ps1")

try {
    [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {
    # Ignore console encoding error in non-interactive hosts
}

$SentinelPrefix = "NUVO_QMS_JSON~"
$SentinelSuffix = "~END"

# Strict allowlist of bottom-half columns and their SQL Server parameter types.
# Header columns (ID, 跟踪单号, 物料编码, 型号规格, etc.) are intentionally excluded from write allowlist.
$AllowedWriteColumns = [ordered]@{
    "料单流水号"   = "nvarchar"
    "实发数"       = "nvarchar"
    "发料员"       = "nvarchar"
    "仓库"         = "nvarchar"
    "仓库日期"     = "nvarchar"
    "跟踪日期"     = "datetime"
    "跟踪数量"     = "nvarchar"
    "不良数"       = "smallint"
    "产品序号"     = "nvarchar"
    "车间负责人"   = "nvarchar"
    "制造部"       = "nvarchar"
    "制造日期"     = "nvarchar"
    "外包跟踪数量" = "nvarchar"
    "外包不良数"   = "smallint"
    "外包流水号"   = "nvarchar"
    "外包跟踪结果" = "nvarchar"
    "外包单位"     = "nvarchar"
    "外包日期"     = "nvarchar"
    "质管部意见"   = "nvarchar"
    "使用订单号"   = "nvarchar"
    "整机型号"     = "nvarchar"
    "试用结果"     = "nvarchar"
    "质管部"       = "nvarchar"
    "质管日期"     = "nvarchar"
    "部品审核"     = "nvarchar"
    "部品部"       = "nvarchar"
    "部品日期"     = "nvarchar"
    "下批试用性质" = "nvarchar"
    "技术部意见"   = "nvarchar"
    "技术部"       = "nvarchar"
    "技术日期"     = "nvarchar"
    "副总审批"     = "nvarchar"
    "申请部门意见" = "nvarchar"
}

$HeaderColumns = @(
    "ID", "跟踪单号", "供应商名称", "物料编码", "物料名称", "型号规格", "分类",
    "计划用料", "计划员", "到货数量", "检验日期", "检验结果", "RoHS结论",
    "上线意见", "部品意见", "跟踪要求", "部品经理", "检验员", "开单部门", "开单人",
    "跟踪属性", "安全件确认", "备注"
)

function Write-FramedJson {
    param([Parameter(Mandatory = $true)][hashtable]$Payload)
    $json = $Payload | ConvertTo-Json -Depth 12 -Compress
    Write-QmsUtf8Stdout -Text "$SentinelPrefix$json$SentinelSuffix"
}

function Fail-Json {
    param(
        [Parameter(Mandatory = $true)][string]$Code,
        [Parameter(Mandatory = $true)][string]$Message,
        [hashtable]$Details = @{}
    )
    Write-FramedJson @{
        ok         = $false
        error_code = $Code
        error      = $Message
        details    = $Details
    }
    exit 1
}

function Resolve-ConnectionString {
    param(
        [string]$Explicit,
        [string]$ConfigPath
    )
    if (-not [string]::IsNullOrWhiteSpace($Explicit)) {
        return $Explicit
    }
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_CONN_STR)) {
        return $env:NUVO_QMS_CONN_STR
    }
    if (-not [string]::IsNullOrWhiteSpace($ConfigPath) -or -not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_DB_CONFIG) -or -not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_ROOT)) {
        $cfgCandidate = Resolve-QmsDbConfigPath -ExplicitPath $ConfigPath
        if (-not [string]::IsNullOrWhiteSpace($ConfigPath) -or -not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_DB_CONFIG) -or (Test-Path -LiteralPath $cfgCandidate)) {
            return (Resolve-QmsConnectionString -ConfigPath $cfgCandidate -AppName "nuvo-qms-tracking")
        }
    }
    $server = $env:NUVO_QMS_SQL_SERVER
    $db = if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_SQL_DB)) { $env:NUVO_QMS_SQL_DB } else { "NUVOSQL" }
    if ([string]::IsNullOrWhiteSpace($server)) {
        Fail-Json -Code "QMS_DB_UNCONFIGURED" -Message "Neither -ConnectionString, -Config/qms-db.json, NUVO_QMS_CONN_STR, nor NUVO_QMS_SQL_SERVER is configured."
    }
    $builder = New-Object System.Data.SqlClient.SqlConnectionStringBuilder
    $builder["Data Source"] = $server
    $builder["Initial Catalog"] = $db
    $builder["Connect Timeout"] = 15
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_SQL_USER)) {
        $builder["User ID"] = $env:NUVO_QMS_SQL_USER
        $builder["Password"] = [string]$env:NUVO_QMS_SQL_PASSWORD
        $builder["Integrated Security"] = $false
    } else {
        $builder["Integrated Security"] = $true
    }
    return $builder.ConnectionString
}

function Resolve-AuditLogPath {
    param([string]$Explicit)
    if (-not [string]::IsNullOrWhiteSpace($Explicit)) {
        return $Explicit
    }
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_TRACKING_AUDIT_LOG)) {
        return $env:NUVO_QMS_TRACKING_AUDIT_LOG
    }
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_AUDIT_LOG)) {
        return $env:NUVO_QMS_AUDIT_LOG
    }
    return (Resolve-QmsAuditLogPath -FileName "tracking-write-audit.jsonl")
}

function Build-SelectColumnList {
    $cols = New-Object System.Collections.Generic.List[string]
    foreach ($h in $HeaderColumns) {
        $cols.Add("[$h]")
    }
    foreach ($k in $AllowedWriteColumns.Keys) {
        $cols.Add("[$k]")
    }
    return ($cols -join ", ")
}

function Convert-ReaderRow {
    param([System.Data.SqlClient.SqlDataReader]$Reader)
    $row = [ordered]@{}
    $bottom = [ordered]@{}
    $filled = New-Object System.Collections.Generic.List[string]

    for ($i = 0; $i -lt $Reader.FieldCount; $i++) {
        $name = $Reader.GetName($i)
        if ($Reader.IsDBNull($i)) {
            $val = $null
        } else {
            $raw = $Reader.GetValue($i)
            if ($raw -is [datetime]) {
                $val = $raw.ToString("yyyy-MM-dd HH:mm:ss")
            } elseif ($raw -is [string]) {
                $val = $raw.Trim()
            } else {
                $val = $raw
            }
        }

        if ($AllowedWriteColumns.Contains($name)) {
            $bottom[$name] = $val
            if ($null -ne $val -and -not [string]::IsNullOrWhiteSpace([string]$val)) {
                $filled.Add($name)
            }
        } else {
            $row[$name] = $val
        }
    }

    $row["bottom_half"] = $bottom
    $row["filled_columns"] = $filled
    return $row
}

function Get-TrackingColumnSchema {
    param(
        [Parameter(Mandatory = $true)][System.Data.SqlClient.SqlConnection]$Conn,
        [Parameter(Mandatory = $true)][System.Data.SqlClient.SqlTransaction]$Tx
    )
    $schema = @{}
    $cmd = $Conn.CreateCommand()
    $cmd.Transaction = $Tx
    $cmd.CommandText = "SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = N'dbo' AND TABLE_NAME = N'试用跟踪记录'"
    try {
        $rdr = $cmd.ExecuteReader()
        try {
            while ($rdr.Read()) {
                $col = ([string]$rdr["COLUMN_NAME"]).Trim()
                $dtype = ([string]$rdr["DATA_TYPE"]).Trim().ToLowerInvariant()
                $maxLen = 0
                if (-not $rdr.IsDBNull(2)) {
                    $maxLen = [int]$rdr.GetValue(2)
                }
                $schema[$col] = @{
                    data_type  = $dtype
                    max_length = $maxLen
                }
            }
        } finally {
            $rdr.Close()
        }
    } finally {
        $cmd.Dispose()
    }
    return $schema
}

function Normalize-CompareValue {
    param([AllowNull()][object]$Val)
    if ($null -eq $Val) { return "" }
    return ([string]$Val).Trim()
}

function Add-TypedSqlParameter {
    param(
        [Parameter(Mandatory = $true)][System.Data.SqlClient.SqlCommand]$Command,
        [Parameter(Mandatory = $true)][string]$ParamName,
        [Parameter(Mandatory = $true)][string]$ColumnType,
        [AllowNull()][object]$Value,
        [int]$MaxLength = 0
    )
    $dtype = $ColumnType.Trim().ToLowerInvariant()
    $sqlType = switch ($dtype) {
        "smallint"      { [System.Data.SqlDbType]::SmallInt }
        "int"           { [System.Data.SqlDbType]::Int }
        "bigint"        { [System.Data.SqlDbType]::BigInt }
        "tinyint"       { [System.Data.SqlDbType]::TinyInt }
        "datetime"      { [System.Data.SqlDbType]::DateTime }
        "smalldatetime" { [System.Data.SqlDbType]::SmallDateTime }
        "varchar"       { [System.Data.SqlDbType]::VarChar }
        "char"          { [System.Data.SqlDbType]::Char }
        "nchar"         { [System.Data.SqlDbType]::NChar }
        "ntext"         { [System.Data.SqlDbType]::NText }
        "text"          { [System.Data.SqlDbType]::Text }
        default         { [System.Data.SqlDbType]::NVarChar }
    }
    $isStringType = $dtype -in @("nvarchar", "varchar", "nchar", "char", "ntext", "text")
    if ($null -eq $Value) {
        if ($isStringType -and $MaxLength -gt 0 -and $dtype -notin @("ntext", "text")) {
            $p = $Command.Parameters.Add($ParamName, $sqlType, $MaxLength)
        } else {
            $p = $Command.Parameters.Add($ParamName, $sqlType)
        }
        $p.Value = [DBNull]::Value
        return
    }

    switch ($dtype) {
        "smallint" {
            $parsed = [int16]0
            if (-not [int16]::TryParse([string]$Value, [ref]$parsed) -or $parsed -lt 0) {
                throw "Invalid smallint value '$Value' for parameter $ParamName"
            }
            $p = $Command.Parameters.Add($ParamName, [System.Data.SqlDbType]::SmallInt)
            $p.Value = $parsed
        }
        "int" {
            $parsed = [int]0
            if (-not [int]::TryParse([string]$Value, [ref]$parsed)) {
                throw "Invalid int value '$Value' for parameter $ParamName"
            }
            $p = $Command.Parameters.Add($ParamName, [System.Data.SqlDbType]::Int)
            $p.Value = $parsed
        }
        "tinyint" {
            $parsed = [byte]0
            if (-not [byte]::TryParse([string]$Value, [ref]$parsed)) {
                throw "Invalid tinyint value '$Value' for parameter $ParamName"
            }
            $p = $Command.Parameters.Add($ParamName, [System.Data.SqlDbType]::TinyInt)
            $p.Value = $parsed
        }
        { $_ -in @("datetime", "smalldatetime") } {
            $strVal = ([string]$Value).Trim().Replace(".", "-")
            $dt = [datetime]::MinValue
            if (-not [datetime]::TryParse($strVal, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::None, [ref]$dt)) {
                throw "Invalid datetime value '$Value' for parameter $ParamName"
            }
            $p = $Command.Parameters.Add($ParamName, $sqlType)
            $p.Value = $dt
        }
        default {
            $strVal = [string]$Value
            if ($MaxLength -gt 0 -and $strVal.Length -gt $MaxLength) {
                throw "VALUE_TOO_LONG:Parameter $ParamName exceeds column max length ($($strVal.Length) > $MaxLength)"
            }
            if ($dtype -in @("ntext", "text")) {
                $p = $Command.Parameters.Add($ParamName, $sqlType)
            } elseif ($MaxLength -eq -1) {
                $p = $Command.Parameters.Add($ParamName, $sqlType, -1)
            } elseif ($MaxLength -gt 0) {
                $p = $Command.Parameters.Add($ParamName, $sqlType, $MaxLength)
            } else {
                $p = $Command.Parameters.Add($ParamName, $sqlType, [Math]::Max(1, $strVal.Length))
            }
            $p.Value = $strVal
        }
    }
}

function Read-TargetRow {
    param(
        [Parameter(Mandatory = $true)][System.Data.SqlClient.SqlConnection]$Conn,
        [Parameter(Mandatory = $true)][System.Data.SqlClient.SqlTransaction]$Tx,
        [Parameter(Mandatory = $true)][int]$Id,
        [Parameter(Mandatory = $true)][string]$TrackNo,
        [switch]$WithLock
    )
    $selectCols = Build-SelectColumnList
    $lockHint = if ($WithLock) { " WITH (UPDLOCK, HOLDLOCK)" } else { "" }
    $sql = "SELECT $selectCols FROM dbo.[试用跟踪记录]$lockHint WHERE [ID] = @id AND [跟踪单号] = @trackingNo"
    $cmd = $Conn.CreateCommand()
    $cmd.Transaction = $Tx
    $cmd.CommandText = $sql
    [void]$cmd.Parameters.Add("@id", [System.Data.SqlDbType]::Int)
    $cmd.Parameters["@id"].Value = $Id
    [void]$cmd.Parameters.Add("@trackingNo", [System.Data.SqlDbType]::NVarChar, 50)
    $cmd.Parameters["@trackingNo"].Value = $TrackNo

    $reader = $cmd.ExecuteReader()
    try {
        if (-not $reader.Read()) {
            return $null
        }
        $row = Convert-ReaderRow -Reader $reader
        if ($reader.Read()) {
            throw "Unexpected duplicate rows returned for ID=$Id and 跟踪单号=$TrackNo"
        }
        return $row
    } finally {
        $reader.Close()
    }
}

function Invoke-Lookup {
    param(
        [string]$ConnStr,
        [string]$TrackNo,
        [int]$RecId
    )
    if ([string]::IsNullOrWhiteSpace($TrackNo)) {
        Fail-Json -Code "INVALID_ARG" -Message "TrackingNo is required for lookup."
    }

    $selectCols = Build-SelectColumnList
    $sql = "SELECT $selectCols FROM dbo.[试用跟踪记录] WHERE [跟踪单号] = @trackingNo"
    if ($RecId -gt 0) {
        $sql += " AND [ID] = @id"
    }
    $sql += " ORDER BY [ID] ASC"

    $conn = New-Object System.Data.SqlClient.SqlConnection($ConnStr)
    try {
        $conn.Open()
        $cmd = $conn.CreateCommand()
        $cmd.CommandText = $sql
        [void]$cmd.Parameters.Add("@trackingNo", [System.Data.SqlDbType]::NVarChar, 50)
        $cmd.Parameters["@trackingNo"].Value = $TrackNo.Trim()
        if ($RecId -gt 0) {
            [void]$cmd.Parameters.Add("@id", [System.Data.SqlDbType]::Int)
            $cmd.Parameters["@id"].Value = $RecId
        }

        $rows = New-Object System.Collections.Generic.List[object]
        $reader = $cmd.ExecuteReader()
        try {
            while ($reader.Read()) {
                $rows.Add((Convert-ReaderRow -Reader $reader))
            }
        } finally {
            $reader.Close()
        }

        Write-FramedJson @{
            ok          = $true
            action      = "lookup"
            tracking_no = $TrackNo.Trim()
            row_count   = $rows.Count
            rows        = $rows
        }
    } finally {
        $conn.Close()
    }
}

function Invoke-Write {
    param(
        [string]$ConnStr,
        [string]$PayloadPath,
        [bool]$DoCommit,
        [string]$AuditPath
    )
    if ([string]::IsNullOrWhiteSpace($PayloadPath) -or -not (Test-Path -LiteralPath $PayloadPath)) {
        Fail-Json -Code "PAYLOAD_FILE_MISSING" -Message "PayloadFile is missing or unreadable."
    }

    $rawJson = [System.IO.File]::ReadAllText($PayloadPath, [System.Text.Encoding]::UTF8)
    $payload = $rawJson | ConvertFrom-Json

    $trackNo = [string]$payload.tracking_no
    $recId = [int]$payload.record_id
    $allowOverwrite = [bool]$payload.allow_overwrite
    $mode = [string]$payload.mode
    $oaInstanceId = [string]$payload.oa_instance_id
    $operator = [string]$payload.operator
    $note = [string]$payload.note

    if ([string]::IsNullOrWhiteSpace($trackNo) -or $recId -le 0) {
        Fail-Json -Code "INVALID_ARG" -Message "Payload must specify non-empty tracking_no and positive integer record_id."
    }

    $updatePairs = [ordered]@{}
    if ($null -ne $payload.updates) {
        foreach ($prop in $payload.updates.PSObject.Properties) {
            $colName = [string]$prop.Name
            if (-not $AllowedWriteColumns.Contains($colName)) {
                Fail-Json -Code "COLUMN_NOT_ALLOWED" -Message "Column '$colName' is not in the PowerShell write allowlist." -Details @{ column = $colName }
            }
            $updatePairs[$colName] = $prop.Value
        }
    }
    if ($updatePairs.Count -eq 0) {
        Fail-Json -Code "INVALID_ARG" -Message "Payload updates must contain at least one allowed bottom-half column."
    }

    $maxDeadlockAttempts = 4
    $retryDelaysMs = @(200, 500, 1100)
    for ($attempt = 1; $attempt -le $maxDeadlockAttempts; $attempt++) {
        $conn = New-Object System.Data.SqlClient.SqlConnection($ConnStr)
        $tx = $null
        $committed = $false
        $shouldRetry = $false
        try {
            $conn.Open()
            $tx = $conn.BeginTransaction([System.Data.IsolationLevel]::Serializable)

            $beforeRow = Read-TargetRow -Conn $conn -Tx $tx -Id $recId -TrackNo $trackNo -WithLock
            if ($null -eq $beforeRow) {
                $tx.Rollback()
                Fail-Json -Code "TRACKING_RECORD_NOT_FOUND" -Message "No row found in dbo.试用跟踪记录 for ID=$recId and 跟踪单号=$trackNo." -Details @{
                    record_id   = $recId
                    tracking_no = $trackNo
                }
            }

            # Enforce overwrite protection inside Serializable transaction (with UPDLOCK, HOLDLOCK)
            $overwriteBeforeProp = $payload.PSObject.Properties["overwrite_before"]
            $overwriteBeforeObj = if ($null -ne $overwriteBeforeProp) { $overwriteBeforeProp.Value } else { $null }
            if (-not $allowOverwrite) {
                $conflicts = New-Object System.Collections.Generic.List[object]
                foreach ($colName in $updatePairs.Keys) {
                    $existingVal = $beforeRow["bottom_half"][$colName]
                    if ($null -ne $existingVal -and -not [string]::IsNullOrWhiteSpace([string]$existingVal)) {
                        $conflicts.Add(@{
                            column   = $colName
                            existing = $existingVal
                            proposed = $updatePairs[$colName]
                        })
                    }
                }
                if ($conflicts.Count -gt 0) {
                    $tx.Rollback()
                    Fail-Json -Code "COLUMN_ALREADY_FILLED" -Message "Refusing to overwrite non-empty QMS tracking column(s) without allow_overwrite=true." -Details @{
                        record_id      = $recId
                        tracking_no    = $trackNo
                        filled_columns = $conflicts
                    }
                }
            } else {
                $mismatchList = New-Object System.Collections.Generic.List[object]
                $hasNonEmptyTarget = $false
                foreach ($colName in $updatePairs.Keys) {
                    $actualNorm = Normalize-CompareValue $beforeRow["bottom_half"][$colName]
                    if (-not [string]::IsNullOrEmpty($actualNorm)) {
                        $hasNonEmptyTarget = $true
                    }
                    if ($null -ne $overwriteBeforeObj -and ($overwriteBeforeObj.PSObject.Properties.Name -contains $colName)) {
                        $expectedNorm = Normalize-CompareValue $overwriteBeforeObj.$colName
                        if ($expectedNorm -ne $actualNorm) {
                            $mismatchList.Add(@{
                                column   = $colName
                                expected = $overwriteBeforeObj.$colName
                                actual   = $beforeRow["bottom_half"][$colName]
                            })
                        }
                    } elseif ($hasNonEmptyTarget -and -not [string]::IsNullOrEmpty($actualNorm)) {
                        $mismatchList.Add(@{
                            column   = $colName
                            expected = $null
                            actual   = $beforeRow["bottom_half"][$colName]
                        })
                    }
                }
                if ($mismatchList.Count -gt 0) {
                    $tx.Rollback()
                    Fail-Json -Code "OVERWRITE_CONFLICT" -Message "Concurrent modification or missing overwrite_before snapshot detected under UPDLOCK; re-preview before overwriting." -Details @{
                        record_id   = $recId
                        tracking_no = $trackNo
                        mismatches  = $mismatchList
                    }
                }
            }

            $columnSchema = Get-TrackingColumnSchema -Conn $conn -Tx $tx

            # Build strictly parameterized UPDATE from allowlisted column names only
            $setClauses = New-Object System.Collections.Generic.List[string]
            $cmd = $conn.CreateCommand()
            $cmd.Transaction = $tx

            $idx = 0
            foreach ($colName in $updatePairs.Keys) {
                # Re-resolve canonical column name from allowlist hashtable key
                $canonicalCol = $null
                foreach ($k in $AllowedWriteColumns.Keys) {
                    if ($k -eq $colName) {
                        $canonicalCol = $k
                        break
                    }
                }
                if ($null -eq $canonicalCol) {
                    $tx.Rollback()
                    Fail-Json -Code "COLUMN_NOT_ALLOWED" -Message "Column '$colName' failed allowlist verification."
                }
                $colType = $AllowedWriteColumns[$canonicalCol]
                $colMaxLen = 0
                if ($columnSchema.ContainsKey($canonicalCol)) {
                    $colType = $columnSchema[$canonicalCol]["data_type"]
                    $colMaxLen = [int]$columnSchema[$canonicalCol]["max_length"]
                }
                $paramName = "@p$idx"
                $setClauses.Add("[$canonicalCol] = $paramName")
                Add-TypedSqlParameter -Command $cmd -ParamName $paramName -ColumnType $colType -Value $updatePairs[$colName] -MaxLength $colMaxLen
                $idx++
            }

            $cmd.CommandText = "UPDATE dbo.[试用跟踪记录] SET " + ($setClauses -join ", ") + " WHERE [ID] = @id AND [跟踪单号] = @trackingNo"
            [void]$cmd.Parameters.Add("@id", [System.Data.SqlDbType]::Int)
            $cmd.Parameters["@id"].Value = $recId
            [void]$cmd.Parameters.Add("@trackingNo", [System.Data.SqlDbType]::NVarChar, 50)
            $cmd.Parameters["@trackingNo"].Value = $trackNo

            $affected = $cmd.ExecuteNonQuery()
            if ($affected -ne 1) {
                $tx.Rollback()
                Fail-Json -Code "ROWCOUNT_MISMATCH" -Message "Expected @@ROWCOUNT = 1, got $affected; transaction rolled back." -Details @{
                    record_id   = $recId
                    tracking_no = $trackNo
                    rowcount    = $affected
                }
            }

            $afterRow = Read-TargetRow -Conn $conn -Tx $tx -Id $recId -TrackNo $trackNo
            if ($null -eq $afterRow) {
                $tx.Rollback()
                Fail-Json -Code "POST_UPDATE_READ_FAILED" -Message "Row disappeared after UPDATE; transaction rolled back."
            }

            $beforeSubset = [ordered]@{}
            $afterSubset = [ordered]@{}
            $diffList = New-Object System.Collections.Generic.List[object]
            foreach ($colName in $updatePairs.Keys) {
                $bVal = $beforeRow["bottom_half"][$colName]
                $aVal = $afterRow["bottom_half"][$colName]
                $beforeSubset[$colName] = $bVal
                $afterSubset[$colName] = $aVal
                $diffList.Add(@{
                    column = $colName
                    before = $bVal
                    after  = $aVal
                })
            }

            $auditWarning = ""
            $auditWritten = $false
            if ($DoCommit) {
                $tx.Commit()
                $committed = $true

                $auditEntry = [ordered]@{
                    timestamp       = [DateTimeOffset]::UtcNow.ToString("o")
                    action          = "qms_tracking_write"
                    mode            = $mode
                    oa_instance_id  = $oaInstanceId
                    tracking_no     = $trackNo
                    record_id       = $recId
                    operator        = $operator
                    caller          = $payload.caller
                    note            = $note
                    allow_overwrite = $allowOverwrite
                    sections        = $payload.sections
                    changed_columns = @($updatePairs.Keys)
                    before          = $beforeSubset
                    after           = $afterSubset
                }
                $auditRes = Append-QmsAuditLog -AuditPath $AuditPath -Entry $auditEntry -Depth 12
                $auditWritten = [bool]$auditRes.written
                if (-not $auditWritten) {
                    $auditWarning = "Committed to NUVOSQL successfully, but failed to append audit log: $($auditRes.warning)"
                }
            } else {
                # Default DRY-RUN: always roll back after reading before/after
                $tx.Rollback()
            }

            $outPayload = @{
                ok                = $true
                action            = "write"
                mode              = if ($DoCommit) { "commit" } else { "dry_run" }
                committed         = $DoCommit
                audit_log_written = $auditWritten
                tracking_no       = $trackNo
                record_id   = $recId
                rowcount    = $affected
                before      = $beforeSubset
                after       = $afterSubset
                before_row  = $beforeRow
                after_row   = $afterRow
                diff        = $diffList
                audit_log   = if ($DoCommit) { $AuditPath } else { "" }
            }
            if ($attempt -gt 1) {
                $outPayload["deadlock_retries"] = ($attempt - 1)
            }
            if (-not [string]::IsNullOrWhiteSpace($auditWarning)) {
                $outPayload["audit_warning"] = $auditWarning
            }
            Write-FramedJson $outPayload
            return
        } catch {
            $caughtErr = $_
            $errMsg = $caughtErr.Exception.Message
            if (-not $committed -and $null -ne $tx -and $null -ne $tx.Connection) {
                try { $tx.Rollback() } catch { }
            }
            if (-not $committed -and $attempt -lt $maxDeadlockAttempts -and (Test-QmsSqlDeadlock $caughtErr)) {
                $shouldRetry = $true
            } else {
                Fail-Json -Code "QMS_SQL_ERROR" -Message $errMsg -Details @{ attempts = $attempt; deadlock_retries = ($attempt - 1) }
            }
        } finally {
            if ($null -ne $tx) { try { $tx.Dispose() } catch { } }
            if ($null -ne $conn) { try { $conn.Close(); $conn.Dispose() } catch { } }
        }
        if ($shouldRetry) {
            Wait-QmsDeadlockBackoff -Attempt $attempt -DelaysMs $retryDelaysMs
        }
    }
}

try {
    $connStr = Resolve-ConnectionString -Explicit $ConnectionString -ConfigPath $Config
    if ($Action -eq "lookup") {
        Invoke-Lookup -ConnStr $connStr -TrackNo $TrackingNo -RecId $RecordId
    } elseif ($Action -eq "write") {
        $auditPath = Resolve-AuditLogPath -Explicit $AuditLogPath
        Invoke-Write -ConnStr $connStr -PayloadPath $PayloadFile -DoCommit ([bool]$Commit) -AuditPath $auditPath
    }
} catch {
    Fail-Json -Code "INTERNAL_PS_ERROR" -Message $_.Exception.Message
}
