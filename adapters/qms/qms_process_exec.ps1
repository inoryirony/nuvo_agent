<#
.SYNOPSIS
  Safe, parameterized SQL Server executor for NUVOSQL.dbo.[过程失效] lookup, create, and repair.

.DESCRIPTION
  Security & compatibility invariants:
    1. Connects strictly to Database=NUVOSQL (overrideable via NUVO_QMS_SQL_DB, NEVER default DB from qms-db.json).
    2. SQL Server 2000/2005 compatible: uses SqlDbType::DateTime (never Date or CONVERT(date, ...)).
    3. Strict column allowlists enforced directly in PowerShell ($AllowedSelectColumns,
       $AllowedInsertColumns, $AllowedRepairColumns). Never interpolates untrusted column names.
    4. All SQL values are bound via System.Data.SqlClient.SqlParameter with explicit SqlDbType.
    5. Reads UTF-8 JSON request from stdin; emits UTF-8 (no BOM) JSON wrapped in
       NUVO_PROC_JSON_START ... NUVO_PROC_JSON_END sentinels.
    6. INSERT allocates 过程ID inside a Serializable transaction using:
       SELECT ISNULL(MAX([过程ID]), 0) + 1 FROM dbo.[过程失效] WITH (TABLOCKX, HOLDLOCK)
    7. UPDATE locks the row with UPDLOCK, HOLDLOCK inside a Serializable transaction and verifies
       @@ROWCOUNT == 1. Default mode is dry-run (ROLLBACK) unless payload.commit == true.
#>

[CmdletBinding()]
param(
    [string]$ConnectionString = "",
    [string]$Config = "",
    [string]$AuditLogPath = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

. (Join-Path $PSScriptRoot "_qms_exec_common.ps1")

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = $Utf8NoBom

$SentinelStart = "NUVO_PROC_JSON_START"
$SentinelEnd   = "NUVO_PROC_JSON_END"

# Strict allowlist of readable columns from dbo.[过程失效]
$AllowedSelectColumns = @(
    "过程ID", "生产日期", "年度", "月份", "班组", "生产工段", "失效类别", "产品型号",
    "订单号", "订单数", "段落", "序列号", "生产数", "交检缺陷数", "合格数", "不合格数",
    "总合格数", "合格率", "总合格率", "失效率", "故障现象", "检验员", "清坏机", "备注",
    "客户名", "录入日期", "录入人",
    "电性能", "外观", "耐压测试", "软件升级", "工艺检查", "产品老化", "更新软件", "修理记录",
    "贴片厂", "基板人为", "装配人为", "原材料", "其它原因", "误判",
    "测耐压", "外观检验", "烧程序", "老化", "查工艺", "电性能失效", "内贸返修", "基板返修", "软件", "机插检验",
    "电性能不良率", "外观不良率", "耐压不良率", "升级程序不良率", "烧程序不良率", "软件失效率",
    "贴片失效率", "基板人为失效率", "装配人为失效率", "原材料失效率", "原因不明率",
    "电性能合格率", "外观合格率", "耐压测试合格率", "老化合格率", "工艺检查合格率", "基板返修合格率", "内贸返修合格率",
    "机插检验合格率",
    "修理结果", "修理员", "物料型号", "复检日期", "复检结果", "复检检验员"
)

# Strict allowlist of INSERT columns (过程ID and 录入日期 are allocated/bound explicitly)
$AllowedInsertColumns = [ordered]@{
    "生产日期"       = "datetime"
    "年度"           = "int"
    "月份"           = "int"
    "班组"           = "nvarchar"
    "生产工段"       = "nvarchar"
    "失效类别"       = "nvarchar"
    "产品型号"       = "nvarchar"
    "订单号"         = "nvarchar"
    "订单数"         = "int"
    "段落"           = "nvarchar"
    "序列号"         = "nvarchar"
    "生产数"         = "int"
    "交检缺陷数"     = "int"
    "合格数"         = "int"
    "不合格数"       = "int"
    "总合格数"       = "int"
    "合格率"         = "decimal"
    "总合格率"       = "decimal"
    "失效率"         = "decimal"
    "故障现象"       = "nvarchar"
    "检验员"         = "nvarchar"
    "清坏机"         = "nvarchar"
    "备注"           = "nvarchar"
    "客户名"         = "nvarchar"
    "录入人"         = "nvarchar"
    "电性能"         = "bit"
    "外观"           = "bit"
    "耐压测试"       = "bit"
    "软件升级"       = "bit"
    "工艺检查"       = "bit"
    "产品老化"       = "bit"
    "更新软件"       = "bit"
    "修理记录"       = "bit"
    "贴片厂"         = "int"
    "基板人为"       = "int"
    "装配人为"       = "int"
    "原材料"         = "int"
    "其它原因"       = "int"
    "误判"           = "int"
    "测耐压"         = "int"
    "外观检验"       = "int"
    "烧程序"         = "int"
    "老化"           = "int"
    "查工艺"         = "int"
    "电性能失效"     = "int"
    "内贸返修"       = "int"
    "基板返修"       = "int"
    "软件"           = "int"
    "机插检验"       = "int"
    "电性能不良率"   = "decimal"
    "外观不良率"     = "decimal"
    "耐压不良率"     = "decimal"
    "升级程序不良率" = "decimal"
    "烧程序不良率"   = "decimal"
    "软件失效率"     = "decimal"
    "贴片失效率"     = "decimal"
    "基板人为失效率" = "decimal"
    "装配人为失效率" = "decimal"
    "原材料失效率"   = "decimal"
    "原因不明率"     = "decimal"
    "电性能合格率"   = "decimal"
    "外观合格率"     = "decimal"
    "耐压测试合格率" = "decimal"
    "老化合格率"     = "decimal"
    "工艺检查合格率" = "decimal"
    "基板返修合格率" = "decimal"
    "内贸返修合格率" = "decimal"
    "机插检验合格率" = "int"
}

# Strict allowlist of REPAIR UPDATE columns (header/identity columns strictly excluded)
$AllowedRepairColumns = [ordered]@{
    "段落"           = "nvarchar"
    "修理记录"       = "bit"
    "修理结果"       = "nvarchar"
    "修理员"         = "nvarchar"
    "物料型号"       = "nvarchar"
    "复检日期"       = "datetime"
    "复检结果"       = "nvarchar"
    "复检检验员"     = "nvarchar"
    "备注"           = "nvarchar"
    "贴片厂"         = "int"
    "原材料"         = "int"
    "基板人为"       = "int"
    "装配人为"       = "int"
    "其它原因"       = "int"
    "误判"           = "int"
    "外观检验"       = "int"
    "测耐压"         = "int"
    "老化"           = "int"
    "烧程序"         = "int"
    "查工艺"         = "int"
    "软件"           = "int"
    "基板返修"       = "int"
    "电性能失效"     = "int"
    "内贸返修"       = "int"
    "总合格数"       = "int"
    "总合格率"       = "decimal"
    "贴片失效率"     = "decimal"
    "基板人为失效率" = "decimal"
    "装配人为失效率" = "decimal"
    "原材料失效率"   = "decimal"
    "原因不明率"     = "decimal"
    "电性能不良率"   = "decimal"
    "电性能合格率"   = "decimal"
    "外观不良率"     = "decimal"
    "外观合格率"     = "decimal"
    "耐压不良率"     = "decimal"
    "耐压测试合格率" = "decimal"
    "老化合格率"     = "decimal"
    "烧程序不良率"   = "decimal"
    "升级程序不良率" = "decimal"
    "工艺检查合格率" = "decimal"
    "软件失效率"     = "decimal"
    "基板返修合格率" = "decimal"
    "内贸返修合格率" = "decimal"
}

function Write-FramedJson {
    param([Parameter(Mandatory = $true)][hashtable]$Payload)
    $json = $Payload | ConvertTo-Json -Depth 12 -Compress
    Write-QmsUtf8Stdout -Text "${SentinelStart}${json}${SentinelEnd}"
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

function Get-ObjProp {
    param(
        [AllowNull()][object]$Obj,
        [Parameter(Mandatory = $true)][string]$Name,
        [AllowNull()][object]$Default = $null
    )
    if ($null -eq $Obj) {
        return $Default
    }
    if ($Obj -is [System.Collections.IDictionary]) {
        if ($Obj.Contains($Name)) {
            return $Obj[$Name]
        }
        return $Default
    }
    $prop = $Obj.PSObject.Properties[$Name]
    if ($null -ne $prop) {
        return $prop.Value
    }
    return $Default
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
            return (Resolve-QmsConnectionString -ConfigPath $cfgCandidate -AppName "nuvo-qms-process")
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
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_PROCESS_AUDIT_LOG)) {
        return $env:NUVO_QMS_PROCESS_AUDIT_LOG
    }
    if (-not [string]::IsNullOrWhiteSpace($env:NUVO_QMS_AUDIT_LOG)) {
        return $env:NUVO_QMS_AUDIT_LOG
    }
    return (Resolve-QmsAuditLogPath -FileName "process-write-audit.jsonl")
}

function Build-SelectColumnList {
    $cols = New-Object System.Collections.Generic.List[string]
    foreach ($c in $AllowedSelectColumns) {
        $cols.Add("[$c]")
    }
    return ($cols -join ", ")
}

function Convert-ReaderRow {
    param([System.Data.SqlClient.SqlDataReader]$Reader)
    $row = [ordered]@{}
    for ($i = 0; $i -lt $Reader.FieldCount; $i++) {
        $name = $Reader.GetName($i)
        if ($Reader.IsDBNull($i)) {
            $val = $null
        } else {
            $raw = $Reader.GetValue($i)
            if ($raw -is [datetime]) {
                if ($name -eq "录入日期") {
                    $val = $raw.ToString("yyyy-MM-dd HH:mm:ss")
                } else {
                    $val = $raw.ToString("yyyy-MM-dd")
                }
            } elseif ($raw -is [bool]) {
                $val = if ($raw) { 1 } else { 0 }
            } elseif ($raw -is [string]) {
                $val = $raw.Trim()
            } else {
                $val = $raw
            }
        }
        $row[$name] = $val
    }
    return $row
}

function Add-TypedSqlParameter {
    param(
        [Parameter(Mandatory = $true)][System.Data.SqlClient.SqlCommand]$Command,
        [Parameter(Mandatory = $true)][string]$ParamName,
        [Parameter(Mandatory = $true)][string]$ColumnType,
        [AllowNull()][object]$Value
    )
    if ($null -eq $Value) {
        $sqlType = switch ($ColumnType) {
            "int"      { [System.Data.SqlDbType]::Int }
            "bit"      { [System.Data.SqlDbType]::Bit }
            "decimal"  { [System.Data.SqlDbType]::Decimal }
            "datetime" { [System.Data.SqlDbType]::DateTime }
            default    { [System.Data.SqlDbType]::NVarChar }
        }
        $p = $Command.Parameters.Add($ParamName, $sqlType)
        if ($ColumnType -eq "decimal") {
            $p.Precision = 10
            $p.Scale = 2
        }
        $p.Value = [DBNull]::Value
        return
    }

    switch ($ColumnType) {
        "int" {
            if ($Value -is [bool]) {
                throw "Invalid int value '${Value}' for parameter ${ParamName}"
            }
            $parsed = [int]0
            if (-not [int]::TryParse([string]$Value, [System.Globalization.NumberStyles]::Integer, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$parsed)) {
                throw "Invalid int value '${Value}' for parameter ${ParamName}"
            }
            $p = $Command.Parameters.Add($ParamName, [System.Data.SqlDbType]::Int)
            $p.Value = $parsed
        }
        "bit" {
            $bitVal = $false
            if ($Value -is [bool]) {
                $bitVal = $Value
            } else {
                $intBit = [int]0
                if ([int]::TryParse([string]$Value, [ref]$intBit) -and ($intBit -eq 0 -or $intBit -eq 1)) {
                    $bitVal = ($intBit -eq 1)
                } else {
                    throw "Invalid bit value '${Value}' for parameter ${ParamName}"
                }
            }
            $p = $Command.Parameters.Add($ParamName, [System.Data.SqlDbType]::Bit)
            $p.Value = $bitVal
        }
        "decimal" {
            if ($Value -is [bool]) {
                throw "Invalid decimal value '${Value}' for parameter ${ParamName}"
            }
            $decVal = [decimal]0
            if (-not [decimal]::TryParse([string]$Value, [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$decVal)) {
                throw "Invalid decimal value '${Value}' for parameter ${ParamName}"
            }
            $p = $Command.Parameters.Add($ParamName, [System.Data.SqlDbType]::Decimal)
            $p.Precision = 10
            $p.Scale = 2
            $p.Value = [decimal]::Round($decVal, 2)
        }
        "datetime" {
            $strVal = ([string]$Value).Trim().Replace(".", "-").Replace("/", "-")
            $dt = [datetime]::MinValue
            if (-not [datetime]::TryParse($strVal, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::None, [ref]$dt)) {
                throw "Invalid datetime value '${Value}' for parameter ${ParamName}"
            }
            $p = $Command.Parameters.Add($ParamName, [System.Data.SqlDbType]::DateTime)
            $p.Value = $dt
        }
        default {
            $strVal = [string]$Value
            $p = $Command.Parameters.Add($ParamName, [System.Data.SqlDbType]::NVarChar, 4000)
            $p.Value = $strVal
        }
    }
}

function Read-ProcessRow {
    param(
        [Parameter(Mandatory = $true)][System.Data.SqlClient.SqlConnection]$Conn,
        [AllowNull()][System.Data.SqlClient.SqlTransaction]$Tx,
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [switch]$WithLock
    )
    $selectCols = Build-SelectColumnList
    $lockHint = if ($WithLock) { " WITH (UPDLOCK, HOLDLOCK)" } else { "" }
    $sql = "SELECT ${selectCols} FROM dbo.[过程失效]${lockHint} WHERE [过程ID] = @processId"
    $cmd = $Conn.CreateCommand()
    if ($null -ne $Tx) {
        $cmd.Transaction = $Tx
    }
    $cmd.CommandText = $sql
    [void]$cmd.Parameters.Add("@processId", [System.Data.SqlDbType]::Int)
    $cmd.Parameters["@processId"].Value = $ProcessId

    $reader = $cmd.ExecuteReader()
    try {
        if (-not $reader.Read()) {
            return $null
        }
        $row = Convert-ReaderRow -Reader $reader
        if ($reader.Read()) {
            throw "Unexpected duplicate rows returned for 过程ID=${ProcessId}"
        }
        return $row
    } finally {
        $reader.Close()
    }
}

function Invoke-Lookup {
    param(
        [Parameter(Mandatory = $true)][string]$ConnStr,
        [Parameter(Mandatory = $true)][object]$Payload
    )
    $processIdVal = Get-ObjProp -Obj $Payload -Name "process_id"
    $processIdsVal = Get-ObjProp -Obj $Payload -Name "process_ids"
    $dateFrom = [string](Get-ObjProp -Obj $Payload -Name "date_from" -Default "")
    $dateToNext = [string](Get-ObjProp -Obj $Payload -Name "date_to_next" -Default "")
    $line = [string](Get-ObjProp -Obj $Payload -Name "line" -Default "")
    $model = [string](Get-ObjProp -Obj $Payload -Name "model" -Default "")
    $category = [string](Get-ObjProp -Obj $Payload -Name "category" -Default "")
    $unrepairedOnly = [bool](Get-ObjProp -Obj $Payload -Name "unrepaired_only" -Default $false)
    $limitRaw = Get-ObjProp -Obj $Payload -Name "limit" -Default 20
    $limit = [int]$limitRaw
    if ($limit -lt 1) { $limit = 1 }
    if ($limit -gt 50) { $limit = 50 }

    $selectCols = Build-SelectColumnList
    $whereClauses = New-Object System.Collections.Generic.List[string]
    $whereClauses.Add("1 = 1")

    $conn = New-Object System.Data.SqlClient.SqlConnection($ConnStr)
    try {
        $conn.Open()
        $cmd = $conn.CreateCommand()

        if ($null -ne $processIdVal -and [int]$processIdVal -gt 0) {
            $whereClauses.Add("[过程ID] = @processId")
            Add-TypedSqlParameter -Command $cmd -ParamName "@processId" -ColumnType "int" -Value ([int]$processIdVal)
        }
        if ($null -ne $processIdsVal) {
            $lookupIds = New-Object System.Collections.Generic.List[int]
            $seenLookupIds = New-Object System.Collections.Generic.HashSet[int]
            foreach ($rawLid in @($processIdsVal)) {
                if ($null -eq $rawLid -or $rawLid -is [bool] -or $rawLid -is [double] -or $rawLid -is [float] -or $rawLid -is [decimal]) {
                    Fail-Json -Code "INVALID_ARG" -Message "lookup process_ids must contain positive integers."
                }
                if ($rawLid -is [string] -and $rawLid -notmatch '^\d+$') {
                    Fail-Json -Code "INVALID_ARG" -Message "lookup process_ids must contain positive integers."
                }
                $parsedLid = 0
                try { $parsedLid = [int]$rawLid } catch { Fail-Json -Code "INVALID_ARG" -Message "lookup process_ids must contain positive integers." }
                if ($parsedLid -le 0) {
                    Fail-Json -Code "INVALID_ARG" -Message "lookup process_ids must contain positive integers."
                }
                if ($seenLookupIds.Add($parsedLid)) {
                    $lookupIds.Add($parsedLid)
                }
            }
            if ($lookupIds.Count -eq 0 -or $lookupIds.Count -gt 20) {
                Fail-Json -Code "INVALID_ARG" -Message "lookup process_ids must contain 1 to 20 positive integers."
            }
            $idParams = New-Object System.Collections.Generic.List[string]
            for ($li = 0; $li -lt $lookupIds.Count; $li++) {
                $pName = "@lid${li}"
                $idParams.Add($pName)
                Add-TypedSqlParameter -Command $cmd -ParamName $pName -ColumnType "int" -Value $lookupIds[$li]
            }
            $whereClauses.Add("[过程ID] IN (" + ($idParams -join ", ") + ")")
        }
        if (-not [string]::IsNullOrWhiteSpace($dateFrom)) {
            $whereClauses.Add("[生产日期] >= @dateFrom")
            Add-TypedSqlParameter -Command $cmd -ParamName "@dateFrom" -ColumnType "datetime" -Value $dateFrom
        }
        if (-not [string]::IsNullOrWhiteSpace($dateToNext)) {
            $whereClauses.Add("[生产日期] < @dateToNext")
            Add-TypedSqlParameter -Command $cmd -ParamName "@dateToNext" -ColumnType "datetime" -Value $dateToNext
        }
        if (-not [string]::IsNullOrWhiteSpace($line)) {
            $whereClauses.Add("[班组] = @line")
            Add-TypedSqlParameter -Command $cmd -ParamName "@line" -ColumnType "nvarchar" -Value $line.Trim()
        }
        if (-not [string]::IsNullOrWhiteSpace($model)) {
            $whereClauses.Add("CHARINDEX(@model, [产品型号]) > 0")
            Add-TypedSqlParameter -Command $cmd -ParamName "@model" -ColumnType "nvarchar" -Value $model.Trim()
        }
        if (-not [string]::IsNullOrWhiteSpace($category)) {
            $whereClauses.Add("[失效类别] = @category")
            Add-TypedSqlParameter -Command $cmd -ParamName "@category" -ColumnType "nvarchar" -Value $category.Trim()
        }
        if ($unrepairedOnly) {
            $whereClauses.Add("ISNULL([修理记录], 0) = 0 AND ISNULL([交检缺陷数], 0) > 0")
        }

        $whereSql = $whereClauses -join " AND "
        $cmd.CommandText = "SELECT TOP ${limit} ${selectCols} FROM dbo.[过程失效] WHERE ${whereSql} ORDER BY [过程ID] DESC"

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
            ok     = $true
            action = "lookup"
            count  = $rows.Count
            rows   = @($rows.ToArray())
        }
    } finally {
        $conn.Close()
        $conn.Dispose()
    }
}

function Invoke-Create {
    param(
        [Parameter(Mandatory = $true)][string]$ConnStr,
        [Parameter(Mandatory = $true)][object]$Payload,
        [Parameter(Mandatory = $true)][string]$AuditPath
    )
    $doCommit = [bool](Get-ObjProp -Obj $Payload -Name "commit" -Default $false)
    $operator = [string](Get-ObjProp -Obj $Payload -Name "operator" -Default "")
    $note = [string](Get-ObjProp -Obj $Payload -Name "note" -Default "")
    $callerObj = Get-ObjProp -Obj $Payload -Name "caller" -Default @{}
    $rawRows = Get-ObjProp -Obj $Payload -Name "rows"

    if ($null -eq $rawRows) {
        Fail-Json -Code "INVALID_ARG" -Message "Payload rows is required for create."
    }
    $rowList = @($rawRows)
    if ($rowList.Count -lt 1 -or $rowList.Count -gt 20) {
        Fail-Json -Code "INVALID_ARG" -Message "Batch size must be between 1 and 20 rows, got $($rowList.Count)."
    }

    # Validate every column in every row against $AllowedInsertColumns before opening transaction
    $validatedRows = New-Object System.Collections.Generic.List[object]
    foreach ($r in $rowList) {
        $colMap = [ordered]@{}
        foreach ($prop in $r.PSObject.Properties) {
            $colName = [string]$prop.Name
            if (-not $AllowedInsertColumns.Contains($colName)) {
                Fail-Json -Code "COLUMN_NOT_ALLOWED" -Message "Column '${colName}' is not in the PowerShell INSERT allowlist." -Details @{ column = $colName }
            }
            $colMap[$colName] = $prop.Value
        }
        if ($colMap.Count -eq 0) {
            Fail-Json -Code "INVALID_ARG" -Message "Each row in create payload must contain at least one allowed column."
        }
        $validatedRows.Add($colMap)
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

            # Allocate non-IDENTITY primary key under exclusive table lock
            $idCmd = $conn.CreateCommand()
            $idCmd.Transaction = $tx
            $idCmd.CommandText = "SELECT ISNULL(MAX([过程ID]), 0) + 1 FROM dbo.[过程失效] WITH (TABLOCKX, HOLDLOCK)"
            $nextId = [int]$idCmd.ExecuteScalar()

            $nowDt = [datetime]::Now
            $nowDt = New-Object System.DateTime($nowDt.Year, $nowDt.Month, $nowDt.Day, $nowDt.Hour, $nowDt.Minute, $nowDt.Second)

            $insertedIds = New-Object System.Collections.Generic.List[int]
            $insertedRows = New-Object System.Collections.Generic.List[object]

            foreach ($colMap in $validatedRows) {
                $procId = $nextId
                $nextId++

                $colNamesSql = New-Object System.Collections.Generic.List[string]
                $paramNamesSql = New-Object System.Collections.Generic.List[string]
                $cmd = $conn.CreateCommand()
                $cmd.Transaction = $tx

                $colNamesSql.Add("[过程ID]")
                $paramNamesSql.Add("@p_id")
                Add-TypedSqlParameter -Command $cmd -ParamName "@p_id" -ColumnType "int" -Value $procId

                $colNamesSql.Add("[录入日期]")
                $paramNamesSql.Add("@p_entry_dt")
                Add-TypedSqlParameter -Command $cmd -ParamName "@p_entry_dt" -ColumnType "datetime" -Value $nowDt.ToString("yyyy-MM-dd HH:mm:ss")

                $idx = 0
                foreach ($colName in $colMap.Keys) {
                    $canonicalCol = $null
                    foreach ($k in $AllowedInsertColumns.Keys) {
                        if ($k -eq $colName) {
                            $canonicalCol = $k
                            break
                        }
                    }
                    if ($null -eq $canonicalCol) {
                        $tx.Rollback()
                        Fail-Json -Code "COLUMN_NOT_ALLOWED" -Message "Column '${colName}' failed INSERT allowlist verification."
                    }
                    $paramName = "@p${idx}"
                    $colNamesSql.Add("[${canonicalCol}]")
                    $paramNamesSql.Add($paramName)
                    Add-TypedSqlParameter -Command $cmd -ParamName $paramName -ColumnType $AllowedInsertColumns[$canonicalCol] -Value $colMap[$colName]
                    $idx++
                }

                $cmd.CommandText = "INSERT INTO dbo.[过程失效] (" + ($colNamesSql -join ", ") + ") VALUES (" + ($paramNamesSql -join ", ") + ")"
                $affected = $cmd.ExecuteNonQuery()
                if ($affected -ne 1) {
                    $tx.Rollback()
                    Fail-Json -Code "ROWCOUNT_MISMATCH" -Message "Expected INSERT @@ROWCOUNT = 1 for 过程ID=${procId}, got ${affected}."
                }

                $readBack = Read-ProcessRow -Conn $conn -Tx $tx -ProcessId $procId
                if ($null -eq $readBack) {
                    $tx.Rollback()
                    Fail-Json -Code "POST_INSERT_READ_FAILED" -Message "Inserted row 过程ID=${procId} could not be read back."
                }
                $insertedIds.Add($procId)
                $insertedRows.Add($readBack)
            }

            $auditWarning = ""
            $auditWritten = $false
            if ($doCommit) {
                $tx.Commit()
                $committed = $true
                $auditRes = Append-QmsAuditLog -AuditPath $AuditPath -Entry ([ordered]@{
                    timestamp    = [DateTimeOffset]::UtcNow.ToString("o")
                    action       = "qms_process_create"
                    operator     = $operator
                    caller       = $callerObj
                    note         = $note
                    process_ids  = @($insertedIds.ToArray())
                    row_count    = $insertedIds.Count
                    rows         = @($insertedRows.ToArray())
                }) -Depth 12
                $auditWritten = [bool]$auditRes.written
                if (-not $auditWritten) {
                    $auditWarning = "Committed to NUVOSQL successfully, but failed to append audit log: $($auditRes.warning)"
                }
            } else {
                $tx.Rollback()
            }

            $outPayload = @{
                ok                = $true
                action            = "create"
                mode              = if ($doCommit) { "commit" } else { "dry_run" }
                committed         = $doCommit
                audit_log_written = $auditWritten
                process_ids       = @($insertedIds.ToArray())
                row_count   = $insertedIds.Count
                rows        = @($insertedRows.ToArray())
                audit_log   = if ($doCommit) { $AuditPath } else { "" }
            }
            if ($attempt -gt 1) {
                $outPayload["deadlock_retries"] = ($attempt - 1)
            }
            if (-not [string]::IsNullOrWhiteSpace($auditWarning)) {
                $outPayload["audit_warning"] = $auditWarning
            }
            Write-FramedJson $outPayload
            break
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
            Start-Sleep -Milliseconds ($retryDelaysMs[$attempt - 1] + (Get-Random -Minimum 0 -Maximum 151))
        }
    }
}

function Normalize-SnapshotVal {
    param(
        [Parameter(Mandatory = $true)][string]$ColumnName,
        [AllowNull()][object]$Value
    )
    if ($null -eq $Value) { return $null }
    if ($Value -is [bool]) {
        if ($Value) { return "1" } else { return "0" }
    }
    if ($ColumnName -eq "修理记录") {
        try {
            if ([double]$Value -ne 0) { return "1" } else { return "0" }
        } catch { return "0" }
    }
    $intCols = @(
        "生产数", "交检缺陷数", "不合格数", "总合格数",
        "贴片厂", "原材料", "基板人为", "装配人为", "其它原因", "误判",
        "外观检验", "测耐压", "老化", "烧程序", "查工艺", "软件", "基板返修", "电性能失效", "内贸返修"
    )
    if ($intCols -contains $ColumnName) {
        try { return ([string]([int][Math]::Round([double]$Value))) } catch { return "0" }
    }
    $rateCols = @(
        "总合格率", "贴片失效率", "基板人为失效率", "装配人为失效率", "原材料失效率", "原因不明率",
        "电性能不良率", "电性能合格率", "外观不良率", "外观合格率",
        "耐压不良率", "耐压测试合格率", "老化合格率", "烧程序不良率", "升级程序不良率",
        "工艺检查合格率", "软件失效率", "基板返修合格率", "内贸返修合格率"
    )
    if ($rateCols -contains $ColumnName) {
        try { return ([Math]::Round([double]$Value, 2).ToString("0.00", [System.Globalization.CultureInfo]::InvariantCulture)) } catch { return "0.00" }
    }
    if ($ColumnName -eq "复检日期") {
        $s = ([string]$Value).Trim()
        if ([string]::IsNullOrEmpty($s)) { return $null }
        if ($s -match '^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})') {
            return ("{0:D4}-{1:D2}-{2:D2}" -f [int]$Matches[1], [int]$Matches[2], [int]$Matches[3])
        }
        return $s
    }
    $strVal = ([string]$Value).Trim()
    if ([string]::IsNullOrEmpty($strVal)) { return $null }
    return $strVal
}

function Invoke-Repair {
    param(
        [Parameter(Mandatory = $true)][string]$ConnStr,
        [Parameter(Mandatory = $true)][object]$Payload,
        [Parameter(Mandatory = $true)][string]$AuditPath
    )
    $doCommit = [bool](Get-ObjProp -Obj $Payload -Name "commit" -Default $false)
    $processIdVal = Get-ObjProp -Obj $Payload -Name "process_id"
    $processIdsVal = Get-ObjProp -Obj $Payload -Name "process_ids"
    $operator = [string](Get-ObjProp -Obj $Payload -Name "operator" -Default "")
    $note = [string](Get-ObjProp -Obj $Payload -Name "note" -Default "")
    $callerObj = Get-ObjProp -Obj $Payload -Name "caller" -Default @{}
    $updatesObj = Get-ObjProp -Obj $Payload -Name "updates"
    $expectedBeforeObj = Get-ObjProp -Obj $Payload -Name "expected_before"
    $expectedBeforeByIdObj = Get-ObjProp -Obj $Payload -Name "expected_before_by_id"

    $isBatch = ($null -ne $processIdsVal)
    if ($isBatch -and $null -ne $processIdVal) {
        Fail-Json -Code "INVALID_ARG" -Message "Payload must specify either process_id or process_ids, not both."
    }

    $updatePairs = [ordered]@{}
    if ($null -ne $updatesObj) {
        foreach ($prop in $updatesObj.PSObject.Properties) {
            $colName = [string]$prop.Name
            if (-not $AllowedRepairColumns.Contains($colName)) {
                Fail-Json -Code "COLUMN_NOT_ALLOWED" -Message "Column '${colName}' is not in the PowerShell repair allowlist." -Details @{ column = $colName }
            }
            $updatePairs[$colName] = $prop.Value
        }
    }
    if ($updatePairs.Count -eq 0) {
        Fail-Json -Code "INVALID_ARG" -Message "Payload updates must contain at least one allowed repair column."
    }

    if ($isBatch) {
        $batchIds = New-Object System.Collections.Generic.List[int]
        $seenIds = New-Object System.Collections.Generic.HashSet[int]
        foreach ($rawPid in @($processIdsVal)) {
            if ($null -eq $rawPid -or $rawPid -is [bool] -or $rawPid -is [double] -or $rawPid -is [float] -or $rawPid -is [decimal]) {
                Fail-Json -Code "INVALID_ARG" -Message "process_ids must contain positive integers."
            }
            if ($rawPid -is [string] -and $rawPid -notmatch '^\d+$') {
                Fail-Json -Code "INVALID_ARG" -Message "process_ids must contain positive integers."
            }
            $parsedPid = 0
            try { $parsedPid = [int]$rawPid } catch { Fail-Json -Code "INVALID_ARG" -Message "process_ids must contain positive integers." }
            if ($parsedPid -le 0) {
                Fail-Json -Code "INVALID_ARG" -Message "process_ids must contain positive integers."
            }
            if (-not $seenIds.Add($parsedPid)) {
                Fail-Json -Code "INVALID_ARG" -Message "Duplicate process_id ${parsedPid} in process_ids."
            }
            $batchIds.Add($parsedPid)
        }
        if ($batchIds.Count -eq 0 -or $batchIds.Count -gt 20) {
            Fail-Json -Code "INVALID_ARG" -Message "process_ids must contain 1 to 20 unique positive integers."
        }
        # Lock rows in deterministic ascending ID order to avoid AB-BA deadlocks across concurrent batches
        $batchIds.Sort()
        if ($doCommit -and $null -eq $expectedBeforeByIdObj) {
            Fail-Json -Code "INVALID_ARG" -Message "Batch commit repair requires expected_before_by_id snapshot map."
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

                $beforeById = [ordered]@{}
                $afterById = [ordered]@{}
                $rowsOut = New-Object System.Collections.Generic.List[object]

                foreach ($pidItem in $batchIds) {
                    $pidStr = [string]$pidItem
                    $beforeRow = Read-ProcessRow -Conn $conn -Tx $tx -ProcessId $pidItem -WithLock
                    if ($null -eq $beforeRow) {
                        $tx.Rollback()
                        Fail-Json -Code "PROCESS_RECORD_NOT_FOUND" -Message "No row found in dbo.[过程失效] for 过程ID=${pidItem}." -Details @{ process_id = $pidItem }
                    }
                    $snapForId = $null
                    if ($null -ne $expectedBeforeByIdObj) {
                        $snapProp = $expectedBeforeByIdObj.PSObject.Properties[$pidStr]
                        if ($null -ne $snapProp) { $snapForId = $snapProp.Value }
                    }
                    if ($doCommit -and $null -eq $snapForId) {
                        $tx.Rollback()
                        Fail-Json -Code "INVALID_ARG" -Message "Missing expected_before_by_id entry for 过程ID=${pidItem}."
                    }
                    if ($null -ne $snapForId) {
                        $snapProps = @($snapForId.PSObject.Properties)
                        if ($snapProps.Count -eq 0) {
                            $tx.Rollback()
                            Fail-Json -Code "INVALID_ARG" -Message "Empty expected_before_by_id snapshot for 过程ID=${pidItem}."
                        }
                        foreach ($prop in $snapProps) {
                            $snapCol = [string]$prop.Name
                            if (-not ($AllowedSelectColumns -contains $snapCol)) {
                                $tx.Rollback()
                                Fail-Json -Code "COLUMN_NOT_ALLOWED" -Message "Snapshot column '${snapCol}' is not in the PowerShell SELECT allowlist."
                            }
                            $actualNorm = Normalize-SnapshotVal -ColumnName $snapCol -Value $beforeRow[$snapCol]
                            $expectedNorm = Normalize-SnapshotVal -ColumnName $snapCol -Value $prop.Value
                            if ($actualNorm -cne $expectedNorm) {
                                $tx.Rollback()
                                Fail-Json -Code "PREVIEW_MISMATCH" -Message "Concurrent modification detected on 过程ID=${pidItem} column '${snapCol}': please re-run dry-run preview before committing." -Details @{
                                    process_id = $pidItem
                                    column     = $snapCol
                                    expected   = $expectedNorm
                                    actual     = $actualNorm
                                }
                            }
                        }
                    }

                    $setClauses = New-Object System.Collections.Generic.List[string]
                    $cmd = $conn.CreateCommand()
                    $cmd.Transaction = $tx
                    $idx = 0
                    foreach ($colName in $updatePairs.Keys) {
                        $canonicalCol = $null
                        foreach ($k in $AllowedRepairColumns.Keys) {
                            if ($k -eq $colName) { $canonicalCol = $k; break }
                        }
                        if ($null -eq $canonicalCol) {
                            $tx.Rollback()
                            Fail-Json -Code "COLUMN_NOT_ALLOWED" -Message "Column '${colName}' failed repair allowlist verification."
                        }
                        $paramName = "@p${idx}"
                        $setClauses.Add("[${canonicalCol}] = ${paramName}")
                        Add-TypedSqlParameter -Command $cmd -ParamName $paramName -ColumnType $AllowedRepairColumns[$canonicalCol] -Value $updatePairs[$colName]
                        $idx++
                    }
                    $cmd.CommandText = "UPDATE dbo.[过程失效] SET " + ($setClauses -join ", ") + " WHERE [过程ID] = @processId"
                    Add-TypedSqlParameter -Command $cmd -ParamName "@processId" -ColumnType "int" -Value $pidItem
                    $affected = $cmd.ExecuteNonQuery()
                    if ($affected -ne 1) {
                        $tx.Rollback()
                        Fail-Json -Code "ROWCOUNT_MISMATCH" -Message "Expected UPDATE @@ROWCOUNT = 1 for 过程ID=${pidItem}, got ${affected}." -Details @{
                            process_id = $pidItem
                            rowcount   = $affected
                        }
                    }

                    $afterRow = Read-ProcessRow -Conn $conn -Tx $tx -ProcessId $pidItem
                    if ($null -eq $afterRow) {
                        $tx.Rollback()
                        Fail-Json -Code "POST_UPDATE_READ_FAILED" -Message "Row 过程ID=${pidItem} disappeared after UPDATE."
                    }

                    $beforeSubset = [ordered]@{}
                    $afterSubset = [ordered]@{}
                    $diffList = New-Object System.Collections.Generic.List[object]
                    foreach ($colName in $updatePairs.Keys) {
                        $bVal = $beforeRow[$colName]
                        $aVal = $afterRow[$colName]
                        $beforeSubset[$colName] = $bVal
                        $afterSubset[$colName] = $aVal
                        $diffList.Add(@{
                            column = $colName
                            before = $bVal
                            after  = $aVal
                        })
                    }
                    $beforeById[$pidStr] = $beforeSubset
                    $afterById[$pidStr] = $afterSubset
                    $rowsOut.Add(@{
                        process_id = $pidItem
                        rowcount   = $affected
                        before     = $beforeSubset
                        after      = $afterSubset
                        diff       = @($diffList.ToArray())
                    })
                }

                $auditWarning = ""
                $auditWritten = $false
                if ($doCommit) {
                    $tx.Commit()
                    $committed = $true
                    $auditRes = Append-QmsAuditLog -AuditPath $AuditPath -Entry ([ordered]@{
                        timestamp       = [DateTimeOffset]::UtcNow.ToString("o")
                        action          = "qms_process_repair_batch"
                        process_ids     = @($batchIds.ToArray())
                        operator        = $operator
                        caller          = $callerObj
                        note            = $note
                        changed_columns = @($updatePairs.Keys)
                        before_by_id    = $beforeById
                        after_by_id     = $afterById
                    }) -Depth 12
                    $auditWritten = [bool]$auditRes.written
                    if (-not $auditWritten) {
                        $auditWarning = "Committed batch to NUVOSQL successfully, but failed to append audit log: $($auditRes.warning)"
                    }
                } else {
                    $tx.Rollback()
                }

                $outPayload = @{
                    ok                = $true
                    action            = "repair"
                    mode              = if ($doCommit) { "commit" } else { "dry_run" }
                    committed         = $doCommit
                    audit_log_written = $auditWritten
                    process_ids       = @($batchIds.ToArray())
                    row_count         = $batchIds.Count
                    rows              = @($rowsOut.ToArray())
                    audit_log         = if ($doCommit) { $AuditPath } else { "" }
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
                Start-Sleep -Milliseconds ($retryDelaysMs[$attempt - 1] + (Get-Random -Minimum 0 -Maximum 151))
            }
        }
        return
    }

    if ($null -eq $processIdVal -or [int]$processIdVal -le 0) {
        Fail-Json -Code "INVALID_ARG" -Message "Payload must specify positive integer process_id."
    }
    $procId = [int]$processIdVal
    if ($doCommit -and $null -eq $expectedBeforeObj) {
        Fail-Json -Code "INVALID_ARG" -Message "Commit repair requires expected_before snapshot for in-transaction TOCTOU verification."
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

            $beforeRow = Read-ProcessRow -Conn $conn -Tx $tx -ProcessId $procId -WithLock
            if ($null -eq $beforeRow) {
                $tx.Rollback()
                Fail-Json -Code "PROCESS_RECORD_NOT_FOUND" -Message "No row found in dbo.[过程失效] for 过程ID=${procId}." -Details @{
                    process_id = $procId
                }
            }

            if ($null -ne $expectedBeforeObj) {
                $singleSnapProps = @($expectedBeforeObj.PSObject.Properties)
                if ($singleSnapProps.Count -eq 0) {
                    $tx.Rollback()
                    Fail-Json -Code "INVALID_ARG" -Message "Empty expected_before snapshot for 过程ID=${procId}."
                }
                foreach ($prop in $singleSnapProps) {
                    $snapCol = [string]$prop.Name
                    if (-not ($AllowedSelectColumns -contains $snapCol)) {
                        $tx.Rollback()
                        Fail-Json -Code "COLUMN_NOT_ALLOWED" -Message "Snapshot column '${snapCol}' is not in the PowerShell SELECT allowlist."
                    }
                    $actualNorm = Normalize-SnapshotVal -ColumnName $snapCol -Value $beforeRow[$snapCol]
                    $expectedNorm = Normalize-SnapshotVal -ColumnName $snapCol -Value $prop.Value
                    if ($actualNorm -cne $expectedNorm) {
                        $tx.Rollback()
                        Fail-Json -Code "PREVIEW_MISMATCH" -Message "Concurrent modification detected on 过程ID=${procId} column '${snapCol}': please re-run dry-run preview before committing." -Details @{
                            process_id = $procId
                            column     = $snapCol
                            expected   = $expectedNorm
                            actual     = $actualNorm
                        }
                    }
                }
            }

            $setClauses = New-Object System.Collections.Generic.List[string]
            $cmd = $conn.CreateCommand()
            $cmd.Transaction = $tx

            $idx = 0
            foreach ($colName in $updatePairs.Keys) {
                $canonicalCol = $null
                foreach ($k in $AllowedRepairColumns.Keys) {
                    if ($k -eq $colName) {
                        $canonicalCol = $k
                        break
                    }
                }
                if ($null -eq $canonicalCol) {
                    $tx.Rollback()
                    Fail-Json -Code "COLUMN_NOT_ALLOWED" -Message "Column '${colName}' failed repair allowlist verification."
                }
                $paramName = "@p${idx}"
                $setClauses.Add("[${canonicalCol}] = ${paramName}")
                Add-TypedSqlParameter -Command $cmd -ParamName $paramName -ColumnType $AllowedRepairColumns[$canonicalCol] -Value $updatePairs[$colName]
                $idx++
            }

            $cmd.CommandText = "UPDATE dbo.[过程失效] SET " + ($setClauses -join ", ") + " WHERE [过程ID] = @processId"
            Add-TypedSqlParameter -Command $cmd -ParamName "@processId" -ColumnType "int" -Value $procId

            $affected = $cmd.ExecuteNonQuery()
            if ($affected -ne 1) {
                $tx.Rollback()
                Fail-Json -Code "ROWCOUNT_MISMATCH" -Message "Expected UPDATE @@ROWCOUNT = 1 for 过程ID=${procId}, got ${affected}." -Details @{
                    process_id = $procId
                    rowcount   = $affected
                }
            }

            $afterRow = Read-ProcessRow -Conn $conn -Tx $tx -ProcessId $procId
            if ($null -eq $afterRow) {
                $tx.Rollback()
                Fail-Json -Code "POST_UPDATE_READ_FAILED" -Message "Row 过程ID=${procId} disappeared after UPDATE."
            }

            $beforeSubset = [ordered]@{}
            $afterSubset = [ordered]@{}
            $diffList = New-Object System.Collections.Generic.List[object]
            foreach ($colName in $updatePairs.Keys) {
                $bVal = $beforeRow[$colName]
                $aVal = $afterRow[$colName]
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
            if ($doCommit) {
                $tx.Commit()
                $committed = $true
                $auditRes = Append-QmsAuditLog -AuditPath $AuditPath -Entry ([ordered]@{
                    timestamp       = [DateTimeOffset]::UtcNow.ToString("o")
                    action          = "qms_process_repair"
                    process_id      = $procId
                    operator        = $operator
                    caller          = $callerObj
                    note            = $note
                    changed_columns = @($updatePairs.Keys)
                    before          = $beforeSubset
                    after           = $afterSubset
                }) -Depth 12
                $auditWritten = [bool]$auditRes.written
                if (-not $auditWritten) {
                    $auditWarning = "Committed to NUVOSQL successfully, but failed to append audit log: $($auditRes.warning)"
                }
            } else {
                $tx.Rollback()
            }

            $outPayload = @{
                ok                = $true
                action            = "repair"
                mode              = if ($doCommit) { "commit" } else { "dry_run" }
                committed         = $doCommit
                audit_log_written = $auditWritten
                process_id        = $procId
                rowcount   = $affected
                before     = $beforeSubset
                after      = $afterSubset
                before_row = $beforeRow
                after_row  = $afterRow
                diff       = @($diffList.ToArray())
                audit_log  = if ($doCommit) { $AuditPath } else { "" }
            }
            if ($attempt -gt 1) {
                $outPayload["deadlock_retries"] = ($attempt - 1)
            }
            if (-not [string]::IsNullOrWhiteSpace($auditWarning)) {
                $outPayload["audit_warning"] = $auditWarning
            }
            Write-FramedJson $outPayload
            break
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
            Start-Sleep -Milliseconds ($retryDelaysMs[$attempt - 1] + (Get-Random -Minimum 0 -Maximum 151))
        }
    }
}

try {
    $stdinStream = [Console]::OpenStandardInput()
    $stdinReader = New-Object System.IO.StreamReader($stdinStream, $Utf8NoBom)
    $rawStdin = $stdinReader.ReadToEnd()
    if ([string]::IsNullOrWhiteSpace($rawStdin)) {
        Fail-Json -Code "EMPTY_STDIN" -Message "Expected UTF-8 JSON request on stdin."
    }
    $cleanStdin = $rawStdin.TrimStart([char]0xFEFF)
    $payload = $cleanStdin | ConvertFrom-Json

    $action = [string](Get-ObjProp -Obj $payload -Name "action" -Default "")
    $cfgOverride = if (-not [string]::IsNullOrWhiteSpace($Config)) { $Config } else { [string](Get-ObjProp -Obj $payload -Name "config" -Default "") }
    $auditOverride = if (-not [string]::IsNullOrWhiteSpace($AuditLogPath)) { $AuditLogPath } else { [string](Get-ObjProp -Obj $payload -Name "audit_log_path" -Default "") }

    $connStr = Resolve-ConnectionString -Explicit $ConnectionString -ConfigPath $cfgOverride
    $auditPath = Resolve-AuditLogPath -Explicit $auditOverride

    switch ($action) {
        "lookup" { Invoke-Lookup -ConnStr $connStr -Payload $payload }
        "create" { Invoke-Create -ConnStr $connStr -Payload $payload -AuditPath $auditPath }
        "repair" { Invoke-Repair -ConnStr $connStr -Payload $payload -AuditPath $auditPath }
        default  { Fail-Json -Code "UNKNOWN_ACTION" -Message "Unsupported action '${action}'." }
    }
} catch {
    Fail-Json -Code "INTERNAL_PS_ERROR" -Message $_.Exception.Message
}
