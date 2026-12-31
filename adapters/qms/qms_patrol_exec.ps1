<#
.SYNOPSIS
    Strict parameterized SQL Server + Excel COM executor for QMS 生产现场巡检记录.

.DESCRIPTION
    Reads a single UTF-8 JSON request from stdin (via raw OpenStandardInput stream so
    headless ToolGatewayServer processes on CP936 Windows never garble Chinese text),
    performs either `lookup` or `create` (dry-run rollback or atomic commit + BIFF8 .xls),
    and prints one framed UTF-8 JSON line:
        NUVO_PATROL_JSON_START{...}NUVO_PATROL_JSON_END

    Compatible with SQL Server 2005+ (no inline DECLARE @x = ... syntax) and PowerShell 5.1.
    MUST be stored as UTF-8 WITH BOM because PowerShell 5.1 parses Chinese literals as ANSI without BOM.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

. (Join-Path $PSScriptRoot "_qms_exec_common.ps1")

$SENTINEL_START = "NUVO_PATROL_JSON_START"
$SENTINEL_END = "NUVO_PATROL_JSON_END"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-FramedJson {
    param([Parameter(Mandatory = $true)]$Object)
    $json = $Object | ConvertTo-Json -Depth 12 -Compress
    Write-QmsUtf8Stdout -Text "$SENTINEL_START$json$SENTINEL_END"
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

function Get-PropValue {
    param($Obj, [string]$Name, $Default = $null)
    if ($null -eq $Obj) { return $Default }
    $prop = $Obj.PSObject.Properties[$Name]
    if ($null -eq $prop -or $null -eq $prop.Value) { return $Default }
    return $prop.Value
}

function Assert-SafeFilenamePart {
    param([string]$Value, [string]$Label)
    if ([string]::IsNullOrWhiteSpace($Value)) {
        throw "EMPTY_FILENAME_PART:$Label cannot be empty"
    }
    if ($Value -match '[\\/:*?"<>|]' -or $Value.Contains("..")) {
        throw "UNSAFE_FILENAME_PART:$Label contains illegal Windows filename characters"
    }
}

function Resolve-DbConfigPath {
    param([string]$ExplicitPath)
    return (Resolve-QmsDbConfigPath -ExplicitPath $ExplicitPath)
}

function Get-DbConnectionString {
    param([string]$ConfigPath, [string]$Database)
    $dbOverride = if ($Database) { $Database } else { "" }
    return (Resolve-QmsConnectionString -ConfigPath $ConfigPath -DatabaseOverride $dbOverride -AppName "nuvo-qms-patrol" -ConnectTimeout 15 -AllowedDatabases @("NUVOSQL"))
}

function Add-SqlParam {
    param(
        [Parameter(Mandatory = $true)][System.Data.SqlClient.SqlCommand]$Cmd,
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][System.Data.SqlDbType]$Type,
        [AllowNull()]$Value,
        [int]$Size = 0
    )
    if ($Size -gt 0) {
        $p = $Cmd.Parameters.Add($Name, $Type, $Size)
    } else {
        $p = $Cmd.Parameters.Add($Name, $Type)
    }
    if ($null -eq $Value) {
        $p.Value = [DBNull]::Value
    } else {
        $p.Value = $Value
    }
    return $p
}

function Parse-YmdDateOrNull {
    param([AllowNull()][string]$Ymd)
    if ([string]::IsNullOrWhiteSpace($Ymd)) { return $null }
    return [datetime]::ParseExact(
        $Ymd.Trim(),
        "yyyy-MM-dd",
        [System.Globalization.CultureInfo]::InvariantCulture
    )
}

function Format-SqlDateOrEmpty {
    param($Val)
    if ($null -eq $Val -or $Val -is [DBNull]) { return "" }
    if ($Val -is [datetime]) { return $Val.ToString("yyyy-MM-dd") }
    return [string]$Val
}

function Format-SqlStr {
    param($Val)
    if ($null -eq $Val -or $Val -is [DBNull]) { return "" }
    return [string]$Val
}

function Format-SqlIntOrZero {
    param($Val)
    if ($null -eq $Val -or $Val -is [DBNull]) { return 0 }
    return [Convert]::ToInt32($Val)
}

function Format-ExcelText {
    param([AllowNull()][string]$Value)
    if ($null -eq $Value) { return "" }
    if ($Value.Length -gt 0) {
        $c0 = $Value[0]
        if ($c0 -eq '=' -or $c0 -eq '+' -or $c0 -eq '-' -or $c0 -eq '@' -or $c0 -eq "`t" -or $c0 -eq "`r") {
            return "'" + $Value
        }
    }
    return $Value
}

function Release-ComObj {
    param($Obj)
    if ($null -ne $Obj) {
        try { [void][System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($Obj) } catch {}
    }
}

function Write-PatrolXlsViaCom {
    param(
        [Parameter(Mandatory = $true)]$ExcelApp,
        [Parameter(Mandatory = $true)][string]$TemplatePath,
        [Parameter(Mandatory = $true)][string]$OutputLocalPath,
        [Parameter(Mandatory = $true)][string]$Department,
        [Parameter(Mandatory = $true)][string]$PatrolNo,
        [Parameter(Mandatory = $true)][string]$Inspector,
        [Parameter(Mandatory = $true)][datetime]$PatrolDate,
        [Parameter(Mandatory = $true)][string[]]$Models,
        [Parameter(Mandatory = $true)][object[]]$Items,
        [Parameter(Mandatory = $true)][string]$DeptOpinion,
        [Parameter(Mandatory = $true)][string]$DeptSigner,
        [AllowNull()][Nullable[datetime]]$DeptSignDate,
        [Parameter(Mandatory = $true)][string]$VerifyResult,
        [Parameter(Mandatory = $true)][string]$VerifySigner,
        [AllowNull()][Nullable[datetime]]$VerifyDate
    )
    if (-not (Test-Path -LiteralPath $TemplatePath)) {
        throw "TEMPLATE_NOT_FOUND:Official patrol template not found at $TemplatePath"
    }
    $localTpl = Join-Path ([System.IO.Path]::GetTempPath()) ("nuvo_patrol_tpl_" + [guid]::NewGuid().ToString("N") + ".xls")
    Copy-Item -LiteralPath $TemplatePath -Destination $localTpl -Force

    $workbooks = $null
    $wb = $null
    $worksheets = $null
    $ws = $null
    $rangeModels = $null
    $rangeGrid = $null
    $cellDate = $null
    try {
        if (Test-Path -LiteralPath $OutputLocalPath) {
            Remove-Item -LiteralPath $OutputLocalPath -Force
        }
        $workbooks = $ExcelApp.Workbooks
        $wb = $workbooks.Open($localTpl, 0, $true)
        $worksheets = $wb.Worksheets
        $ws = $worksheets.Item(1)

        # Header cells (exact top-left of merged ranges in official template)
        $ws.Range("A1").Value2 = (Format-ExcelText $Department)
        $ws.Range("B2").Value2 = (Format-ExcelText $PatrolNo)
        $ws.Range("F2").Value2 = (Format-ExcelText $Inspector)
        $cellDate = $ws.Range("I2")
        # Write as plain text so mobile DingTalk / WPS / Excel / LibreOffice all display yy/MM/dd (never 46387.0)
        $cellDate.NumberFormat = "@"
        $cellDate.Value2 = $PatrolDate.ToString("yy/MM/dd", [System.Globalization.CultureInfo]::InvariantCulture)
        Release-ComObj $cellDate; $cellDate = $null

        # Row 6 (D6:G6): 4 time-slot models (cell-by-cell; legacy .xls template rejects 2D array Value2)
        for ($s = 0; $s -lt 4; $s++) {
            $mval = if ($s -lt $Models.Count) { [string]$Models[$s] } else { "" }
            $ws.Cells.Item(6, 4 + $s).Value2 = (Format-ExcelText $mval)
        }

        # Rows 7..26 (D7:H26): 20 items x (4 slots + note in col H)
        for ($i = 0; $i -lt 20; $i++) {
            $it = $Items[$i]
            $results = @($it.results)
            for ($s = 0; $s -lt 4; $s++) {
                $v = if ($s -lt $results.Count) { [string]$results[$s] } else { "" }
                $ws.Cells.Item(7 + $i, 4 + $s).Value2 = $v
            }
            $noteVal = [string]$it.note
            if ([string]::IsNullOrWhiteSpace($noteVal)) { $noteVal = "/" }
            $ws.Cells.Item(7 + $i, 8).Value2 = (Format-ExcelText $noteVal)
        }

        # Footer block (row 28 opinions, row 32 signatures & dates)
        $ws.Range("A28").Value2 = (Format-ExcelText $DeptOpinion)
        $ws.Range("F28").Value2 = (Format-ExcelText $VerifyResult)
        $ws.Range("B32").Value2 = (Format-ExcelText $DeptSigner)
        if ($null -ne $DeptSignDate) {
            $cellDate = $ws.Range("D32")
            $cellDate.NumberFormat = "@"
            $cellDate.Value2 = $DeptSignDate.Value.ToString("yy/MM/dd", [System.Globalization.CultureInfo]::InvariantCulture)
            Release-ComObj $cellDate; $cellDate = $null
        } else {
            $cellDate = $ws.Range("D32")
            $cellDate.NumberFormat = "@"
            $cellDate.Value2 = "/"
            Release-ComObj $cellDate; $cellDate = $null
        }
        $ws.Range("G32").Value2 = (Format-ExcelText $VerifySigner)
        if ($null -ne $VerifyDate) {
            $cellDate = $ws.Range("I32")
            $cellDate.NumberFormat = "@"
            $cellDate.Value2 = $VerifyDate.Value.ToString("yy/MM/dd", [System.Globalization.CultureInfo]::InvariantCulture)
            Release-ComObj $cellDate; $cellDate = $null
        } else {
            $cellDate = $ws.Range("I32")
            $cellDate.NumberFormat = "@"
            $cellDate.Value2 = "/"
            Release-ComObj $cellDate; $cellDate = $null
        }

        # 56 = xlExcel8 (BIFF8 .xls), 100% compatible with legacy VB6 QMS viewer
        $wb.SaveAs($OutputLocalPath, 56)
        $wb.Close($false)
    } finally {
        Release-ComObj $cellDate
        Release-ComObj $rangeModels
        Release-ComObj $rangeGrid
        Release-ComObj $ws
        Release-ComObj $worksheets
        if ($null -ne $wb) {
            try { $wb.Close($false) } catch {}
            Release-ComObj $wb
        }
        Release-ComObj $workbooks
        if (Test-Path -LiteralPath $localTpl) {
            Remove-Item -LiteralPath $localTpl -Force -ErrorAction SilentlyContinue
        }
    }
}

function Append-AuditLog {
    param([string]$AuditPath, [hashtable]$Record)
    $resolved = Resolve-QmsAuditLogPath -ExplicitPath $AuditPath -FileName "patrol-write-audit.jsonl"
    $res = Append-QmsAuditLog -AuditPath $resolved -Entry $Record -Depth 10
    return [string]$res.warning
}

function Restore-PatrolXlsBytes {
    param(
        [Parameter(Mandatory = $true)][string]$TargetPath,
        [Parameter(Mandatory = $true)][byte[]]$OriginalBytes
    )
    $restoreTmp = $TargetPath + ".restore." + [guid]::NewGuid().ToString("N")
    try {
        [System.IO.File]::WriteAllBytes($restoreTmp, $OriginalBytes)
        if (Test-Path -LiteralPath $TargetPath) {
            try {
                [System.IO.File]::Replace($restoreTmp, $TargetPath, [NullString]::Value, $true)
            } catch {
                Move-Item -LiteralPath $restoreTmp -Destination $TargetPath -Force
            }
        } else {
            Move-Item -LiteralPath $restoreTmp -Destination $TargetPath -Force
        }
    } finally {
        if (Test-Path -LiteralPath $restoreTmp) {
            Remove-Item -LiteralPath $restoreTmp -Force -ErrorAction SilentlyContinue
        }
    }
}

# Read stdin via raw UTF-8 stream (immune to CP936 console encoding errors in headless ToolGatewayServer)
$rawInput = ""
try {
    $inStream = [Console]::OpenStandardInput()
    $reader = New-Object System.IO.StreamReader($inStream, $Utf8NoBom)
    try {
        $rawInput = $reader.ReadToEnd()
    } finally {
        $reader.Dispose()
    }
    if ($null -ne $rawInput) {
        $rawInput = $rawInput.TrimStart([char]0xFEFF)
    }
} catch {
    Fail-Json -Code "STDIN_READ_ERROR" -Message "Failed to read stdin: $($_.Exception.Message)"
}

if ([string]::IsNullOrWhiteSpace($rawInput)) {
    Fail-Json -Code "INVALID_REQUEST" -Message "Empty stdin JSON payload."
}

try {
    $req = $rawInput | ConvertFrom-Json
} catch {
    Fail-Json -Code "INVALID_JSON" -Message "Invalid stdin JSON: $($_.Exception.Message)"
}

$action = [string](Get-PropValue $req "action" "")
$configPath = [string](Get-PropValue $req "config" "")
$database = [string](Get-PropValue $req "database" "NUVOSQL")
if ([string]::IsNullOrWhiteSpace($database)) { $database = "NUVOSQL" }

try {
    $connStr = Get-DbConnectionString -ConfigPath $configPath -Database $database
} catch {
    Fail-Json -Code "DB_CONFIG_ERROR" -Message $_.Exception.Message
}

# ---------------------------------------------------------------------------
# ACTION: lookup
# ---------------------------------------------------------------------------
if ($action -eq "lookup") {
    $patrolNo = [string](Get-PropValue $req "patrol_no" "")
    $dateFrom = [string](Get-PropValue $req "date_from" "")
    $dateToNext = [string](Get-PropValue $req "date_to_next" "")
    $department = [string](Get-PropValue $req "department" "")
    $inspector = [string](Get-PropValue $req "inspector" "")
    $model = [string](Get-PropValue $req "model" "")
    $limit = [int](Get-PropValue $req "limit" 20)
    if ($limit -lt 1) { $limit = 1 }
    if ($limit -gt 100) { $limit = 100 }
    $currentYm = [int](Get-PropValue $req "current_yymm" ([int](Get-Date).ToString("yyMM")))

    $conn = New-Object System.Data.SqlClient.SqlConnection($connStr)
    try {
        $conn.Open()
        $where = New-Object System.Collections.Generic.List[string]
        $cmd = $conn.CreateCommand()
        $cmd.CommandTimeout = 30

        if ($patrolNo) {
            $where.Add("[单号名] = @patrolNo")
            [void](Add-SqlParam $cmd "@patrolNo" ([System.Data.SqlDbType]::NVarChar) $patrolNo 50)
        }
        if ($dateFrom) {
            $where.Add("[巡检日期] >= @dateFrom")
            [void](Add-SqlParam $cmd "@dateFrom" ([System.Data.SqlDbType]::DateTime) (Parse-YmdDateOrNull $dateFrom))
        }
        if ($dateToNext) {
            $where.Add("[巡检日期] < @dateToNext")
            [void](Add-SqlParam $cmd "@dateToNext" ([System.Data.SqlDbType]::DateTime) (Parse-YmdDateOrNull $dateToNext))
        }
        if ($department) {
            $where.Add("[受检部门] = @department")
            [void](Add-SqlParam $cmd "@department" ([System.Data.SqlDbType]::NVarChar) $department 50)
        }
        if ($inspector) {
            $where.Add("[巡检员] = @inspector")
            [void](Add-SqlParam $cmd "@inspector" ([System.Data.SqlDbType]::NVarChar) $inspector 50)
        }
        if ($model) {
            $where.Add("([机型1] LIKE @modelLike OR [机型2] LIKE @modelLike OR [机型3] LIKE @modelLike OR [机型4] LIKE @modelLike)")
            [void](Add-SqlParam $cmd "@modelLike" ([System.Data.SqlDbType]::NVarChar) ("%" + $model + "%") 120)
        }

        $whereClause = if ($where.Count -gt 0) { "WHERE " + ($where -join " AND ") } else { "" }
        $cmd.CommandText = @"
SELECT TOP ($limit)
    [ID], [巡检单号], [单号名], [受检部门], [巡检员], [巡检日期], [月份],
    [巡检项目], [机型1], [机型2], [机型3], [机型4],
    [异常描述及处理意见], [部门处理意见], [责任部门签名], [签名日期],
    [验证结果], [验证签名], [验证日期], [记录名称], [链接名], [巡检批]
FROM dbo.[质量巡检记录]
$whereClause
ORDER BY [ID] DESC
"@
        $rows = New-Object System.Collections.Generic.List[object]
        $rdr = $cmd.ExecuteReader()
        try {
            while ($rdr.Read()) {
                $rows.Add([ordered]@{
                    id            = (Format-SqlIntOrZero $rdr["ID"])
                    patrol_int    = (Format-SqlIntOrZero $rdr["巡检单号"])
                    patrol_no     = (Format-SqlStr $rdr["单号名"])
                    department    = (Format-SqlStr $rdr["受检部门"])
                    inspector     = (Format-SqlStr $rdr["巡检员"])
                    patrol_date   = (Format-SqlDateOrEmpty $rdr["巡检日期"])
                    month_yymm    = (Format-SqlIntOrZero $rdr["月份"])
                    item_summary  = (Format-SqlStr $rdr["巡检项目"])
                    models        = @(
                        (Format-SqlStr $rdr["机型1"]),
                        (Format-SqlStr $rdr["机型2"]),
                        (Format-SqlStr $rdr["机型3"]),
                        (Format-SqlStr $rdr["机型4"])
                    )
                    anomaly       = (Format-SqlStr $rdr["异常描述及处理意见"])
                    dept_opinion  = (Format-SqlStr $rdr["部门处理意见"])
                    dept_signer   = (Format-SqlStr $rdr["责任部门签名"])
                    dept_sign_date = (Format-SqlDateOrEmpty $rdr["签名日期"])
                    verify_result = (Format-SqlStr $rdr["验证结果"])
                    verify_signer = (Format-SqlStr $rdr["验证签名"])
                    verify_date   = (Format-SqlDateOrEmpty $rdr["验证日期"])
                    record_name   = (Format-SqlStr $rdr["记录名称"])
                    link_name     = (Format-SqlStr $rdr["链接名"])
                    batch_no      = (Format-SqlIntOrZero $rdr["巡检批"])
                })
            }
        } finally {
            $rdr.Close()
        }

        $yymmMin = $currentYm * 10000
        $yymmMax = ($currentYm + 1) * 10000
        $cmdNext = $conn.CreateCommand()
        $cmdNext.CommandText = "SELECT ISNULL(MAX([巡检单号]), @yymmMin) FROM dbo.[质量巡检记录] WHERE [巡检单号] >= @yymmMin AND [巡检单号] < @yymmMax"
        [void](Add-SqlParam $cmdNext "@yymmMin" ([System.Data.SqlDbType]::Int) $yymmMin)
        [void](Add-SqlParam $cmdNext "@yymmMax" ([System.Data.SqlDbType]::Int) $yymmMax)
        $maxInt = [int]$cmdNext.ExecuteScalar()
        $nextInt = $maxInt + 1
        if ($nextInt -ge $yymmMax) {
            Fail-Json -Code "PATROL_SEQ_OVERFLOW" -Message "Monthly patrol sequence exhausted for $currentYm (>= 9999)."
        }
        $nextPatrolNo = "XJ" + $nextInt.ToString("00000000")

        Write-FramedJson ([ordered]@{
            ok             = $true
            action         = "lookup"
            count          = $rows.Count
            next_patrol_no = $nextPatrolNo
            rows           = @($rows.ToArray())
        })
        exit 0
    } catch {
        Fail-Json -Code "QMS_LOOKUP_FAILED" -Message $_.Exception.Message
    } finally {
        if ($null -ne $conn) {
            try { $conn.Close() } catch {}
            try { $conn.Dispose() } catch {}
        }
    }
}

# ---------------------------------------------------------------------------
# ACTION: update_models (correct models/opinions/signatures/verify/items on an existing patrol record + shared .xls)
# ---------------------------------------------------------------------------
if ($action -eq "update_models") {
    $patrolNo = ([string](Get-PropValue $req "patrol_no" "")).Trim().ToUpperInvariant()
    if ($patrolNo -notmatch '^XJ\d{8}$') {
        Fail-Json -Code "INVALID_ARG" -Message "Valid patrol_no (XJYYYYMMDD-style 8 digits) is required."
    }

    $rawNewModels = Get-PropValue $req "models" $null
    $newModel = [string](Get-PropValue $req "model" "")
    $hasModelsProp = $null -ne $req.PSObject.Properties["has_models"]
    $hasModels = if ($hasModelsProp) {
        [bool](Get-PropValue $req "has_models" $false)
    } else {
        ($null -ne $rawNewModels) -or (-not [string]::IsNullOrWhiteSpace($newModel))
    }
    $newModels = @()
    if ($hasModels) {
        if ($null -ne $rawNewModels) {
            $newModels = @($rawNewModels | ForEach-Object { [string]$_ })
        }
        if (@($newModels).Count -eq 0 -and -not [string]::IsNullOrWhiteSpace($newModel)) {
            $newModels = @($newModel, $newModel, $newModel, $newModel)
        }
        if (@($newModels).Count -eq 1) { $newModels = @($newModels[0], $newModels[0], $newModels[0], $newModels[0]) }
        while (@($newModels).Count -lt 4) { $newModels += "" }
        if (@($newModels).Count -ne 4) {
            Fail-Json -Code "INVALID_ARG" -Message "models must resolve to exactly 4 slots."
        }
    }

    $hasAnomaly = [bool](Get-PropValue $req "has_anomaly" $false)
    $anomalyText = [string](Get-PropValue $req "anomaly_text" "")
    $hasDeptOpinion = [bool](Get-PropValue $req "has_dept_opinion" $false)
    $deptOpinion = [string](Get-PropValue $req "dept_opinion" "/")
    $hasDeptSigner = [bool](Get-PropValue $req "has_dept_signer" $false)
    $deptSigner = [string](Get-PropValue $req "dept_signer" "/")
    $hasDeptSignDate = [bool](Get-PropValue $req "has_dept_sign_date" $false)
    $deptSignDateStr = [string](Get-PropValue $req "dept_sign_date" "")
    $hasVerifyResult = [bool](Get-PropValue $req "has_verify_result" $false)
    $verifyResult = [string](Get-PropValue $req "verify_result" "/")
    $hasVerifySigner = [bool](Get-PropValue $req "has_verify_signer" $false)
    $verifySigner = [string](Get-PropValue $req "verify_signer" " / ")
    $hasVerifyDate = [bool](Get-PropValue $req "has_verify_date" $false)
    $verifyDateStr = [string](Get-PropValue $req "verify_date" "")

    $rawItemOverrides = Get-PropValue $req "item_overrides" $null
    $itemOverrides = @()
    if ($null -ne $rawItemOverrides) { $itemOverrides = @($rawItemOverrides) }

    $hasAnyUpdate = $hasModels -or $hasAnomaly -or $hasDeptOpinion -or $hasDeptSigner -or $hasDeptSignDate -or $hasVerifyResult -or $hasVerifySigner -or $hasVerifyDate -or (@($itemOverrides).Count -gt 0)
    if (-not $hasAnyUpdate) {
        Fail-Json -Code "INVALID_ARG" -Message "At least one field to update is required."
    }

    $allowedMarks = @("√", "×", "○")
    foreach ($ov in $itemOverrides) {
        $idx = [int](Get-PropValue $ov "item_index" 0)
        if ($idx -lt 1 -or $idx -gt 20) {
            Fail-Json -Code "INVALID_ARG" -Message "item_index out of range (1..20): $idx"
        }
        $ovResults = Get-PropValue $ov "results" $null
        $slotUpdates = Get-PropValue $ov "slot_updates" $null
        if ($null -ne $ovResults) {
            $resArr = @($ovResults | ForEach-Object { [string]$_ })
            if ($resArr.Count -ne 4) {
                Fail-Json -Code "INVALID_ARG" -Message "item_overrides results must have 4 elements for item $idx"
            }
            foreach ($mk in $resArr) {
                if ($allowedMarks -notcontains $mk) {
                    Fail-Json -Code "INVALID_ARG" -Message "Invalid patrol mark '$mk' for item $idx"
                }
            }
        } elseif ($null -ne $slotUpdates) {
            foreach ($sp in $slotUpdates.PSObject.Properties) {
                if ($sp.Name -notmatch '^[1-4]$') {
                    Fail-Json -Code "INVALID_ARG" -Message "Invalid slot key '$($sp.Name)' for item $idx (expected 1..4)"
                }
                $mk = [string]$sp.Value
                if ($allowedMarks -notcontains $mk) {
                    Fail-Json -Code "INVALID_ARG" -Message "Invalid patrol mark '$mk' for item $idx slot $($sp.Name)"
                }
            }
        }
    }

    $deptSignDt = $null
    $verifyDt = $null
    try {
        if ($hasDeptSignDate -and -not [string]::IsNullOrWhiteSpace($deptSignDateStr)) {
            $deptSignDt = Parse-YmdDateOrNull $deptSignDateStr
        }
        if ($hasVerifyDate -and -not [string]::IsNullOrWhiteSpace($verifyDateStr)) {
            $verifyDt = Parse-YmdDateOrNull $verifyDateStr
        }
    } catch {
        Fail-Json -Code "INVALID_ARG" -Message $_.Exception.Message
    }

    $patrolDir = [string](Get-PropValue $req "patrol_dir" "\\ZLGL\N-质量管理\巡检记录")
    $auditLogPath = Resolve-QmsAuditLogPath -ExplicitPath ([string](Get-PropValue $req "audit_log_path" "")) -FileName "patrol-write-audit.jsonl"
    $inspector = [string](Get-PropValue $req "inspector" "")
    $note = [string](Get-PropValue $req "note" "")
    $commit = [bool](Get-PropValue $req "commit" $false)
    $maxDeadlockAttempts = 4
    $retryDelaysMs = @(200, 500, 1100)
    for ($attempt = 1; $attempt -le $maxDeadlockAttempts; $attempt++) {
        $conn = New-Object System.Data.SqlClient.SqlConnection($connStr)
        $tx = $null
        $committed = $false
        $xlsReplaced = $false
        $origBytes = $null
        $xlsPath = ""
        $localWorkXls = ""
        $uncTmp = ""
        $shouldRetry = $false
        try {
            $conn.Open()
            $tx = $conn.BeginTransaction([System.Data.IsolationLevel]::Serializable)
            $cmdQ = $conn.CreateCommand()
            $cmdQ.Transaction = $tx
            $cmdQ.CommandText = "SELECT [ID],[单号名],[受检部门],[链接名],[机型1],[机型2],[机型3],[机型4],[异常描述及处理意见],[部门处理意见],[责任部门签名],[签名日期],[验证结果],[验证签名],[验证日期] FROM dbo.[质量巡检记录] WITH (UPDLOCK, HOLDLOCK) WHERE [单号名]=@no"
            [void](Add-SqlParam $cmdQ "@no" ([System.Data.SqlDbType]::NVarChar) $patrolNo 50)
            $rdr = $cmdQ.ExecuteReader()
            try {
                if (-not $rdr.Read()) { try { $tx.Rollback() } catch {}; Fail-Json -Code "PATROL_NOT_FOUND" -Message "巡检记录不存在: $patrolNo" }
                $recId = [int]$rdr["ID"]
                $linkName = ([string]$rdr["链接名"]).Trim()
                $oldModels = @((Format-SqlStr $rdr["机型1"]), (Format-SqlStr $rdr["机型2"]), (Format-SqlStr $rdr["机型3"]), (Format-SqlStr $rdr["机型4"]))
                $oldAnomaly = Format-SqlStr $rdr["异常描述及处理意见"]
                $oldDeptOpinion = Format-SqlStr $rdr["部门处理意见"]
                $oldDeptSigner = Format-SqlStr $rdr["责任部门签名"]
                $oldDeptSignDate = Format-SqlDateOrEmpty $rdr["签名日期"]
                $oldVerifyResult = Format-SqlStr $rdr["验证结果"]
                $oldVerifySigner = Format-SqlStr $rdr["验证签名"]
                $oldVerifyDate = Format-SqlDateOrEmpty $rdr["验证日期"]
            } finally {
                $rdr.Close()
                $cmdQ.Dispose()
            }
            if ([string]::IsNullOrWhiteSpace($linkName) -or $linkName -ne [System.IO.Path]::GetFileName($linkName) -or $linkName.Contains("..")) {
                Fail-Json -Code "UNSAFE_LINK_NAME" -Message "Unsafe link_name in DB: $linkName"
            }
            $xlsPath = Assert-QmsPathContained -BaseDir $patrolDir -CandidatePath (Join-Path $patrolDir $linkName) -Label "link_name"

            $changes = [ordered]@{}
            $updatedFields = New-Object System.Collections.Generic.List[string]
            if ($hasModels) {
                $changes["models"] = [ordered]@{ old = $oldModels; new = $newModels }
                $updatedFields.Add("models")
            }
            if ($hasAnomaly) {
                $changes["anomaly_text"] = [ordered]@{ old = $oldAnomaly; new = $anomalyText }
                $updatedFields.Add("anomaly_text")
            }
            if ($hasDeptOpinion) {
                $changes["dept_opinion"] = [ordered]@{ old = $oldDeptOpinion; new = $deptOpinion }
                $updatedFields.Add("dept_opinion")
            }
            if ($hasDeptSigner) {
                $changes["dept_signer"] = [ordered]@{ old = $oldDeptSigner; new = $deptSigner }
                $updatedFields.Add("dept_signer")
            }
            if ($hasDeptSignDate) {
                $newDsdStr = if ($null -ne $deptSignDt) { $deptSignDt.ToString("yyyy-MM-dd") } else { "" }
                $changes["dept_sign_date"] = [ordered]@{ old = $oldDeptSignDate; new = $newDsdStr }
                $updatedFields.Add("dept_sign_date")
            }
            if ($hasVerifyResult) {
                $changes["verify_result"] = [ordered]@{ old = $oldVerifyResult; new = $verifyResult }
                $updatedFields.Add("verify_result")
            }
            if ($hasVerifySigner) {
                $changes["verify_signer"] = [ordered]@{ old = $oldVerifySigner; new = $verifySigner }
                $updatedFields.Add("verify_signer")
            }
            if ($hasVerifyDate) {
                $newVdStr = if ($null -ne $verifyDt) { $verifyDt.ToString("yyyy-MM-dd") } else { "" }
                $changes["verify_date"] = [ordered]@{ old = $oldVerifyDate; new = $newVdStr }
                $updatedFields.Add("verify_date")
            }
            if (@($itemOverrides).Count -gt 0) {
                $changes["item_overrides"] = [ordered]@{ count = @($itemOverrides).Count; items = @($itemOverrides) }
                $updatedFields.Add("item_overrides")
            }
            $effectiveNewModels = if ($hasModels) { $newModels } else { $oldModels }

            if (-not $commit) {
                try { $tx.Rollback() } catch {}
                Write-FramedJson ([ordered]@{
                    ok             = $true
                    action         = "update_models"
                    mode           = "dry_run"
                    id             = $recId
                    patrol_no      = $patrolNo
                    old_models     = $oldModels
                    new_models     = $effectiveNewModels
                    updated_fields = @($updatedFields.ToArray())
                    changes        = $changes
                    link_name      = $linkName
                    xls_exists     = (Test-Path -LiteralPath $xlsPath)
                })
                exit 0
            }
            if (-not (Test-Path -LiteralPath $xlsPath)) {
                Fail-Json -Code "XLS_NOT_FOUND" -Message "共享盘巡检文件不存在: $xlsPath"
            }

            $origBytes = [System.IO.File]::ReadAllBytes($xlsPath)
            $localWorkXls = Join-Path ([System.IO.Path]::GetTempPath()) ("nuvo_patrol_upd_" + [guid]::NewGuid().ToString("N") + ".xls")
            [System.IO.File]::WriteAllBytes($localWorkXls, $origBytes)

            $setClauses = New-Object System.Collections.Generic.List[string]
            $cmdU = $conn.CreateCommand()
            $cmdU.Transaction = $tx
            if ($hasModels) {
                $setClauses.Add("[机型1]=@m1, [机型2]=@m2, [机型3]=@m3, [机型4]=@m4")
                [void](Add-SqlParam $cmdU "@m1" ([System.Data.SqlDbType]::NVarChar) $newModels[0] 50)
                [void](Add-SqlParam $cmdU "@m2" ([System.Data.SqlDbType]::NVarChar) $newModels[1] 50)
                [void](Add-SqlParam $cmdU "@m3" ([System.Data.SqlDbType]::NVarChar) $newModels[2] 50)
                [void](Add-SqlParam $cmdU "@m4" ([System.Data.SqlDbType]::NVarChar) $newModels[3] 50)
            }
            if ($hasAnomaly) {
                $setClauses.Add("[异常描述及处理意见]=@anom")
                [void](Add-SqlParam $cmdU "@anom" ([System.Data.SqlDbType]::NVarChar) $anomalyText 2000)
            }
            if ($hasDeptOpinion) {
                $setClauses.Add("[部门处理意见]=@deptOp")
                [void](Add-SqlParam $cmdU "@deptOp" ([System.Data.SqlDbType]::NVarChar) $deptOpinion 500)
            }
            if ($hasDeptSigner) {
                $setClauses.Add("[责任部门签名]=@deptSig")
                [void](Add-SqlParam $cmdU "@deptSig" ([System.Data.SqlDbType]::NVarChar) $deptSigner 50)
            }
            if ($hasDeptSignDate) {
                $setClauses.Add("[签名日期]=@deptSigDt")
                [void](Add-SqlParam $cmdU "@deptSigDt" ([System.Data.SqlDbType]::DateTime) $deptSignDt)
            }
            if ($hasVerifyResult) {
                $setClauses.Add("[验证结果]=@verRes")
                [void](Add-SqlParam $cmdU "@verRes" ([System.Data.SqlDbType]::NVarChar) $verifyResult 500)
            }
            if ($hasVerifySigner) {
                $setClauses.Add("[验证签名]=@verSig")
                [void](Add-SqlParam $cmdU "@verSig" ([System.Data.SqlDbType]::NVarChar) $verifySigner 50)
            }
            if ($hasVerifyDate) {
                $setClauses.Add("[验证日期]=@verDt")
                [void](Add-SqlParam $cmdU "@verDt" ([System.Data.SqlDbType]::DateTime) $verifyDt)
            }
            $dbUpdated = $false
            try {
                if ($setClauses.Count -gt 0) {
                    $cmdU.CommandText = "UPDATE dbo.[质量巡检记录] SET " + ($setClauses -join ", ") + " WHERE [ID]=@id"
                    [void](Add-SqlParam $cmdU "@id" ([System.Data.SqlDbType]::Int) $recId)
                    $rc = $cmdU.ExecuteNonQuery()
                    if ($rc -ne 1) { throw "ROWCOUNT_MISMATCH:UPDATE affected $rc rows" }
                    $dbUpdated = $true
                }
            } finally {
                $cmdU.Dispose()
            }

            $needsXlsUpdate = $hasModels -or $hasDeptOpinion -or $hasDeptSigner -or $hasDeptSignDate -or $hasVerifyResult -or $hasVerifySigner -or $hasVerifyDate -or (@($itemOverrides).Count -gt 0)
            $xlsUpdated = $false
            if ($needsXlsUpdate) {
                $excel = $null
                $workbooks = $null
                $wb = $null
                $worksheets = $null
                $ws = $null
                $cellDate = $null
                try {
                    $excel = New-Object -ComObject Excel.Application
                    $excel.Visible = $false
                    $excel.DisplayAlerts = $false
                    $excel.AskToUpdateLinks = $false
                    $excel.EnableEvents = $false
                    try { $excel.Interactive = $false } catch {}
                    try { $excel.AutomationSecurity = 3 } catch {}
                    $workbooks = $excel.Workbooks
                    $wb = $workbooks.Open($localWorkXls)
                    $worksheets = $wb.Worksheets
                    $ws = $worksheets.Item(1)
                    if ($hasModels) {
                        for ($s = 0; $s -lt 4; $s++) {
                            $ws.Cells.Item(6, 4 + $s).Value2 = (Format-ExcelText $newModels[$s])
                        }
                    }
                    if (@($itemOverrides).Count -gt 0) {
                        $ovAudit = New-Object System.Collections.Generic.List[object]
                        foreach ($ov in $itemOverrides) {
                            $idx = [int](Get-PropValue $ov "item_index" 0)
                            $rowNum = 6 + $idx
                            $oldMarks = @()
                            for ($s = 0; $s -lt 4; $s++) {
                                $oldMarks += [string]$ws.Cells.Item($rowNum, 4 + $s).Value2
                            }
                            $oldNoteVal = [string]$ws.Cells.Item($rowNum, 8).Value2
                            $ovEntry = [ordered]@{
                                item_index  = $idx
                                old_results = $oldMarks
                                old_note    = $oldNoteVal
                            }
                            $ovResults = Get-PropValue $ov "results" $null
                            if ($null -ne $ovResults) {
                                $resArr = @($ovResults | ForEach-Object { [string]$_ })
                                for ($s = 0; $s -lt 4; $s++) {
                                    $ws.Cells.Item($rowNum, 4 + $s).Value2 = $resArr[$s]
                                }
                                $ovEntry["new_results"] = $resArr
                            } else {
                                $slotUpdates = Get-PropValue $ov "slot_updates" $null
                                if ($null -ne $slotUpdates) {
                                    $suMap = [ordered]@{}
                                    foreach ($sp in $slotUpdates.PSObject.Properties) {
                                        $si = [int]$sp.Name
                                        $mk = [string]$sp.Value
                                        $ws.Cells.Item($rowNum, 3 + $si).Value2 = $mk
                                        $suMap[$sp.Name] = $mk
                                    }
                                    $ovEntry["slot_updates"] = $suMap
                                }
                            }
                            $hasOvNote = [bool](Get-PropValue $ov "has_note" $false)
                            if ($hasOvNote) {
                                $ovNote = [string](Get-PropValue $ov "note" "/")
                                if ([string]::IsNullOrWhiteSpace($ovNote)) { $ovNote = "/" }
                                $ws.Cells.Item($rowNum, 8).Value2 = (Format-ExcelText $ovNote)
                                $ovEntry["new_note"] = $ovNote
                            }
                            $ovAudit.Add($ovEntry)
                        }
                        $changes["item_overrides"] = [ordered]@{ count = $ovAudit.Count; items = @($ovAudit.ToArray()) }
                    }
                    if ($hasDeptOpinion) {
                        $ws.Range("A28").Value2 = (Format-ExcelText $deptOpinion)
                    }
                    if ($hasVerifyResult) {
                        $ws.Range("F28").Value2 = (Format-ExcelText $verifyResult)
                    }
                    if ($hasDeptSigner) {
                        $ws.Range("B32").Value2 = (Format-ExcelText $deptSigner)
                    }
                    if ($hasDeptSignDate) {
                        $cellDate = $ws.Range("D32")
                        $cellDate.NumberFormat = "@"
                        if ($null -ne $deptSignDt) {
                            $cellDate.Value2 = $deptSignDt.ToString("yy/MM/dd", [System.Globalization.CultureInfo]::InvariantCulture)
                        } else {
                            $cellDate.Value2 = "/"
                        }
                        Release-ComObj $cellDate; $cellDate = $null
                    }
                    if ($hasVerifySigner) {
                        $ws.Range("G32").Value2 = (Format-ExcelText $verifySigner)
                    }
                    if ($hasVerifyDate) {
                        $cellDate = $ws.Range("I32")
                        $cellDate.NumberFormat = "@"
                        if ($null -ne $verifyDt) {
                            $cellDate.Value2 = $verifyDt.ToString("yy/MM/dd", [System.Globalization.CultureInfo]::InvariantCulture)
                        } else {
                            $cellDate.Value2 = "/"
                        }
                        Release-ComObj $cellDate; $cellDate = $null
                    }
                    $wb.Save()
                    $wb.Close($false)
                    $wb = $null
                } finally {
                    Release-ComObj $cellDate
                    Release-ComObj $ws
                    Release-ComObj $worksheets
                    if ($null -ne $wb) { try { $wb.Close($false) } catch {} }
                    Release-ComObj $wb
                    Release-ComObj $workbooks
                    if ($null -ne $excel) { try { $excel.Quit() } catch {} }
                    Release-ComObj $excel
                    [GC]::Collect()
                    [GC]::WaitForPendingFinalizers()
                }

                $newBytes = [System.IO.File]::ReadAllBytes($localWorkXls)
                if ($newBytes.Length -lt 4096) {
                    throw "XLS_CORRUPT:Updated .xls file is unexpectedly small ($($newBytes.Length) bytes)"
                }
                $uncTmp = Assert-QmsPathContained -BaseDir $patrolDir -CandidatePath (Join-Path $patrolDir ($linkName + ".tmp." + [guid]::NewGuid().ToString("N"))) -Label "link_tmp"
                [System.IO.File]::WriteAllBytes($uncTmp, $newBytes)
                try {
                    [System.IO.File]::Replace($uncTmp, $xlsPath, [NullString]::Value, $true)
                } catch {
                    Move-Item -LiteralPath $uncTmp -Destination $xlsPath -Force -ErrorAction Stop
                }
                $uncTmp = ""
                $xlsReplaced = $true
                $xlsUpdated = $true
            }

            $tx.Commit()
            $committed = $true
            $xlsReplaced = $false

            $auditWarn = Append-AuditLog -AuditPath $auditLogPath -Record ([ordered]@{
                ts             = (Get-Date).ToString("o")
                action         = "update_models"
                id             = $recId
                patrol_no      = $patrolNo
                inspector      = $inspector
                old_models     = $oldModels
                new_models     = $effectiveNewModels
                updated_fields = @($updatedFields.ToArray())
                changes        = $changes
                link_name      = $linkName
                note           = $note
            })
            $outObj = [ordered]@{
                ok                = $true
                action            = "update_models"
                mode              = "commit"
                id                = $recId
                patrol_no         = $patrolNo
                old_models        = $oldModels
                new_models        = $effectiveNewModels
                updated_fields    = @($updatedFields.ToArray())
                changes           = $changes
                link_name         = $linkName
                db_updated        = $dbUpdated
                xls_updated       = $xlsUpdated
                audit_log         = $auditLogPath
                audit_log_written = [string]::IsNullOrWhiteSpace($auditWarn)
            }
            if ($attempt -gt 1) { $outObj["deadlock_retries"] = ($attempt - 1) }
            if ($auditWarn) { $outObj["audit_warning"] = $auditWarn }
            Write-FramedJson $outObj
            exit 0
        } catch {
            $caughtErr = $_
            if (-not $committed -and $null -ne $tx -and $null -ne $tx.Connection) {
                try { $tx.Rollback() } catch {}
            }
            $restoreFailed = $false
            $restoreErrMsg = ""
            if (-not $committed -and $xlsReplaced -and $null -ne $origBytes -and $xlsPath) {
                try {
                    Restore-PatrolXlsBytes -TargetPath $xlsPath -OriginalBytes $origBytes
                } catch {
                    $restoreFailed = $true
                    $restoreErrMsg = $_.Exception.Message
                }
            }
            if ($uncTmp -and (Test-Path -LiteralPath $uncTmp)) {
                Remove-Item -LiteralPath $uncTmp -Force -ErrorAction SilentlyContinue
            }
            if (-not $committed -and -not $restoreFailed -and $attempt -lt $maxDeadlockAttempts -and (Test-QmsSqlDeadlock $caughtErr)) {
                $shouldRetry = $true
            } else {
                $errMsg = $caughtErr.Exception.Message
                $errDetails = @{ attempts = $attempt }
                if ($restoreFailed) {
                    $errMsg = "$errMsg | CRITICAL: XLS rollback failed ($restoreErrMsg); please verify $xlsPath manually."
                    $errDetails["xls_restore_failed"] = $true
                    $errDetails["xls_restore_error"] = $restoreErrMsg
                }
                Fail-Json -Code "QMS_PATROL_UPDATE_FAILED" -Message $errMsg -Details $errDetails
            }
        } finally {
            if ($localWorkXls -and (Test-Path -LiteralPath $localWorkXls)) {
                Remove-Item -LiteralPath $localWorkXls -Force -ErrorAction SilentlyContinue
            }
            if ($null -ne $tx) { try { $tx.Dispose() } catch {} }
            if ($null -ne $conn) {
                try { $conn.Close() } catch {}
                try { $conn.Dispose() } catch {}
            }
        }
        if ($shouldRetry) {
            Wait-QmsDeadlockBackoff -Attempt $attempt -DelaysMs $retryDelaysMs
        }
    }
}

# ---------------------------------------------------------------------------
# ACTION: create (dry_run rollback OR atomic commit + BIFF8 .xls)
# ---------------------------------------------------------------------------
if ($action -eq "create") {
    $commit = [bool](Get-PropValue $req "commit" $false)
    $allowDuplicate = [bool](Get-PropValue $req "allow_duplicate" $false)
    $department = [string](Get-PropValue $req "department" "")
    $inspector = [string](Get-PropValue $req "inspector" "")
    $patrolDateStr = [string](Get-PropValue $req "patrol_date" "")
    $itemSummary = [string](Get-PropValue $req "item_summary" "生产线有首件确认记录")
    $anomalyText = [string](Get-PropValue $req "anomaly_text" "")
    $deptOpinion = [string](Get-PropValue $req "dept_opinion" "/")
    $deptSigner = [string](Get-PropValue $req "dept_signer" "/")
    $deptSignDateStr = [string](Get-PropValue $req "dept_sign_date" "")
    $verifyResult = [string](Get-PropValue $req "verify_result" "/")
    $verifySigner = [string](Get-PropValue $req "verify_signer" " / ")
    $verifyDateStr = [string](Get-PropValue $req "verify_date" "")
    $note = [string](Get-PropValue $req "note" "")
    $templatePath = [string](Get-PropValue $req "template_path" "\\ZLGL\N-质量管理\system\data\巡检记录.xls")
    $patrolDir = [string](Get-PropValue $req "patrol_dir" "\\ZLGL\N-质量管理\巡检记录")
    $auditLogPath = Resolve-QmsAuditLogPath -ExplicitPath ([string](Get-PropValue $req "audit_log_path" "")) -FileName "patrol-write-audit.jsonl"

    $rawModels = Get-PropValue $req "models" $null
    $models = @()
    if ($null -ne $rawModels) { $models = @($rawModels | ForEach-Object { [string]$_ }) }
    while ($models.Count -lt 4) { $models += "" }

    $rawItems = Get-PropValue $req "items" $null
    $items = @()
    if ($null -ne $rawItems) { $items = @($rawItems) }
    if ($items.Count -ne 20) {
        Fail-Json -Code "INVALID_ARG" -Message "Expected exactly 20 patrol items, got $($items.Count)."
    }

    try {
        Assert-SafeFilenamePart -Value $department -Label "department"
        $patrolDt = Parse-YmdDateOrNull $patrolDateStr
        if ($null -eq $patrolDt) {
            Fail-Json -Code "INVALID_ARG" -Message "patrol_date is required (yyyy-MM-dd)."
        }
        $patrolDtNext = $patrolDt.AddDays(1)
        $deptSignDt = Parse-YmdDateOrNull $deptSignDateStr
        $verifyDt = Parse-YmdDateOrNull $verifyDateStr
    } catch {
        Fail-Json -Code "INVALID_ARG" -Message $_.Exception.Message
    }

    $yymmInt = [int]$patrolDt.ToString("yyMM")
    $yymmMin = $yymmInt * 10000
    $yymmMax = ($yymmInt + 1) * 10000

    # Keep Excel COM generation and SMB temp upload OUTSIDE TABLOCKX/HOLDLOCK transactions.
    $excelApp = $null
    $localOutXls = ""
    $uncTmp = ""
    $uncFinal = ""
    $finalPlaced = $false
    $committed = $false
    $maxCreateAttempts = 4
    $retryDelaysMs = @(200, 500, 1100)

    try {
        if ($commit) {
            if (-not (Test-Path -LiteralPath $templatePath)) {
                Fail-Json -Code "TEMPLATE_NOT_FOUND" -Message "Official patrol template unreachable at $templatePath"
            }
            if (-not (Test-Path -LiteralPath $patrolDir)) {
                Fail-Json -Code "PATROL_DIR_UNREACHABLE" -Message "Target patrol share directory unreachable at $patrolDir"
            }
            $excelApp = New-Object -ComObject Excel.Application
            $excelApp.Visible = $false
            $excelApp.DisplayAlerts = $false
            $excelApp.ScreenUpdating = $false
            $excelApp.EnableEvents = $false
            $excelApp.AskToUpdateLinks = $false
            $excelApp.AutomationSecurity = 3  # msoAutomationSecurityForceDisable
            try { $excelApp.Interactive = $false } catch {}
        }

        for ($attempt = 1; $attempt -le $maxCreateAttempts; $attempt++) {
            $conn = $null
            $tx = $null
            $shouldRetry = $false
            $finalPlaced = $false
            $localOutXls = ""
            $uncTmp = ""
            try {
                $candPatrolInt = 0
                $xlsSize = 0
                $patrolNo = ""
                $recordName = ""
                $linkName = ""
                $uncFinal = ""
                if ($commit) {
                    $connPeek = New-Object System.Data.SqlClient.SqlConnection($connStr)
                    try {
                        $connPeek.Open()
                        $cmdPeek = $connPeek.CreateCommand()
                        $cmdPeek.CommandTimeout = 30
                        $cmdPeek.CommandText = "SELECT ISNULL(MAX([巡检单号]), @yymmMin) FROM dbo.[质量巡检记录] WHERE [巡检单号] >= @yymmMin AND [巡检单号] < @yymmMax"
                        [void](Add-SqlParam $cmdPeek "@yymmMin" ([System.Data.SqlDbType]::Int) $yymmMin)
                        [void](Add-SqlParam $cmdPeek "@yymmMax" ([System.Data.SqlDbType]::Int) $yymmMax)
                        $candPatrolInt = [int]$cmdPeek.ExecuteScalar() + 1
                        $cmdPeek.Dispose()
                    } finally {
                        $connPeek.Close()
                        $connPeek.Dispose()
                    }
                    if ($candPatrolInt -ge $yymmMax) {
                        throw "PATROL_SEQ_OVERFLOW:Monthly patrol sequence exhausted for $yymmInt (>= 9999)"
                    }
                    $patrolNo = "XJ" + $candPatrolInt.ToString("00000000")
                    $recordName = "$patrolNo-$department"
                    $linkName = "$recordName.xls"
                    $uncFinal = Assert-QmsPathContained -BaseDir $patrolDir -CandidatePath (Join-Path $patrolDir $linkName) -Label "link_name"
                    if (Test-Path -LiteralPath $uncFinal) {
                        throw "XLS_ALREADY_EXISTS:Target patrol .xls already exists at $uncFinal"
                    }

                    $localOutXls = Join-Path ([System.IO.Path]::GetTempPath()) ("nuvo_patrol_out_" + [guid]::NewGuid().ToString("N") + ".xls")
                    Write-PatrolXlsViaCom `
                        -ExcelApp $excelApp `
                        -TemplatePath $templatePath `
                        -OutputLocalPath $localOutXls `
                        -Department $department `
                        -PatrolNo $patrolNo `
                        -Inspector $inspector `
                        -PatrolDate $patrolDt `
                        -Models $models `
                        -Items $items `
                        -DeptOpinion $deptOpinion `
                        -DeptSigner $deptSigner `
                        -DeptSignDate $deptSignDt `
                        -VerifyResult $verifyResult `
                        -VerifySigner $verifySigner `
                        -VerifyDate $verifyDt

                    $xlsSize = (Get-Item -LiteralPath $localOutXls).Length
                    if ($xlsSize -lt 4096) {
                        throw "XLS_CORRUPT:Generated .xls file is unexpectedly small ($xlsSize bytes)"
                    }
                    $uncTmp = Assert-QmsPathContained -BaseDir $patrolDir -CandidatePath (Join-Path $patrolDir ($linkName + ".tmp." + [guid]::NewGuid().ToString("N"))) -Label "link_tmp"
                    Copy-Item -LiteralPath $localOutXls -Destination $uncTmp -Force
                }

                $conn = New-Object System.Data.SqlClient.SqlConnection($connStr)
                $conn.Open()
                $tx = $conn.BeginTransaction([System.Data.IsolationLevel]::Serializable)

                $cmdAlloc = $conn.CreateCommand()
                $cmdAlloc.Transaction = $tx
                $cmdAlloc.CommandTimeout = 30
                $cmdAlloc.CommandText = @"
DECLARE @nextId int;
DECLARE @maxPatrolInt int;
DECLARE @nextPatrolInt int;
DECLARE @nextListSeq int;

SELECT @nextId = ISNULL(MAX([ID]), 0) + 1
FROM dbo.[质量巡检记录] WITH (TABLOCKX, HOLDLOCK);

SELECT @maxPatrolInt = ISNULL(MAX([巡检单号]), @yymmMin)
FROM dbo.[质量巡检记录] WITH (TABLOCKX, HOLDLOCK)
WHERE [巡检单号] >= @yymmMin AND [巡检单号] < @yymmMax;

SET @nextPatrolInt = @maxPatrolInt + 1;

SELECT @nextListSeq = ISNULL(MAX([序号]), 0) + 1
FROM dbo.[质量巡检清单] WITH (TABLOCKX, HOLDLOCK);

SELECT @nextId AS next_id, @nextPatrolInt AS next_patrol_int, @nextListSeq AS next_list_seq;
"@
                [void](Add-SqlParam $cmdAlloc "@yymmMin" ([System.Data.SqlDbType]::Int) $yymmMin)
                [void](Add-SqlParam $cmdAlloc "@yymmMax" ([System.Data.SqlDbType]::Int) $yymmMax)

                $nextId = 0
                $nextPatrolInt = 0
                $nextListSeq = 0
                $rdrAlloc = $cmdAlloc.ExecuteReader()
                try {
                    if ($rdrAlloc.Read()) {
                        $nextId = [int]$rdrAlloc["next_id"]
                        $nextPatrolInt = [int]$rdrAlloc["next_patrol_int"]
                        $nextListSeq = [int]$rdrAlloc["next_list_seq"]
                    }
                } finally {
                    $rdrAlloc.Close()
                }

                if ($nextPatrolInt -ge $yymmMax) {
                    throw "PATROL_SEQ_OVERFLOW:Monthly patrol sequence exhausted for $yymmInt (>= 9999)"
                }

                if ($commit -and $nextPatrolInt -ne $candPatrolInt) {
                    $tx.Rollback()
                    $tx = $null
                    if ($uncTmp -and (Test-Path -LiteralPath $uncTmp)) {
                        Remove-Item -LiteralPath $uncTmp -Force -ErrorAction SilentlyContinue
                        $uncTmp = ""
                    }
                    if ($attempt -lt $maxCreateAttempts) {
                        $shouldRetry = $true
                        continue
                    }
                    throw "PATROL_SEQ_CONTENTION:Concurrent writers repeatedly changed patrol_no during COM render."
                }

                $cmdDup = $conn.CreateCommand()
                $cmdDup.Transaction = $tx
                $cmdDup.CommandText = @"
SELECT [ID], [单号名], [巡检员], [机型1], [异常描述及处理意见]
FROM dbo.[质量巡检记录]
WHERE [巡检日期] >= @patrolDate AND [巡检日期] < @patrolDateNext AND LTRIM(RTRIM(REPLACE(REPLACE(ISNULL([受检部门],N''),CHAR(13),N''),CHAR(10),N''))) = @department
ORDER BY [ID] DESC
"@
                [void](Add-SqlParam $cmdDup "@patrolDate" ([System.Data.SqlDbType]::DateTime) $patrolDt)
                [void](Add-SqlParam $cmdDup "@patrolDateNext" ([System.Data.SqlDbType]::DateTime) $patrolDtNext)
                [void](Add-SqlParam $cmdDup "@department" ([System.Data.SqlDbType]::NVarChar) $department 50)
                $existingSameDay = New-Object System.Collections.Generic.List[object]
                $rdrDup = $cmdDup.ExecuteReader()
                try {
                    while ($rdrDup.Read()) {
                        $existingSameDay.Add([ordered]@{
                            id        = [int]$rdrDup["ID"]
                            patrol_no = (Format-SqlStr $rdrDup["单号名"])
                            inspector = (Format-SqlStr $rdrDup["巡检员"])
                            model1    = (Format-SqlStr $rdrDup["机型1"])
                        })
                    }
                } finally {
                    $rdrDup.Close()
                }

                if ($existingSameDay.Count -gt 0 -and -not $allowDuplicate) {
                    $tx.Rollback()
                    $tx = $null
                    if ($uncTmp -and (Test-Path -LiteralPath $uncTmp)) {
                        Remove-Item -LiteralPath $uncTmp -Force -ErrorAction SilentlyContinue
                        $uncTmp = ""
                    }
                    Fail-Json -Code "DUPLICATE_PATROL_SAME_DAY" `
                        -Message "已有同日同部门巡检记录 ($($existingSameDay[0].patrol_no), 巡检员 $($existingSameDay[0].inspector))。如确需同日补录第二份，请显式传 allow_duplicate=true。" `
                        -Details @{ existing = @($existingSameDay.ToArray()) }
                }

                $patrolNo = "XJ" + $nextPatrolInt.ToString("00000000")
                $recordName = "$patrolNo-$department"
                $linkName = "$recordName.xls"
                $uncFinal = Assert-QmsPathContained -BaseDir $patrolDir -CandidatePath (Join-Path $patrolDir $linkName) -Label "link_name"

                if ($commit -and (Test-Path -LiteralPath $uncFinal)) {
                    throw "XLS_ALREADY_EXISTS:Target patrol .xls already exists at $uncFinal"
                }

                $cmdInsMain = $conn.CreateCommand()
                $cmdInsMain.Transaction = $tx
                $cmdInsMain.CommandText = @"
INSERT INTO dbo.[质量巡检记录] (
    [ID], [巡检单号], [单号名], [受检部门], [巡检员], [巡检日期], [月份],
    [巡检项目], [机型1], [机型2], [机型3], [机型4],
    [异常描述及处理意见], [部门处理意见], [责任部门签名], [签名日期],
    [验证结果], [验证签名], [验证日期], [记录名称], [链接名], [巡检批]
) VALUES (
    @id, @patrolInt, @patrolNo, @department, @inspector, @patrolDate, @monthYymm,
    @itemSummary, @model1, @model2, @model3, @model4,
    @anomalyText, @deptOpinion, @deptSigner, @deptSignDate,
    @verifyResult, @verifySigner, @verifyDate, @recordName, @linkName, 1
)
"@
                [void](Add-SqlParam $cmdInsMain "@id" ([System.Data.SqlDbType]::Int) $nextId)
                [void](Add-SqlParam $cmdInsMain "@patrolInt" ([System.Data.SqlDbType]::Int) $nextPatrolInt)
                [void](Add-SqlParam $cmdInsMain "@patrolNo" ([System.Data.SqlDbType]::NVarChar) $patrolNo 50)
                [void](Add-SqlParam $cmdInsMain "@department" ([System.Data.SqlDbType]::NVarChar) $department 50)
                [void](Add-SqlParam $cmdInsMain "@inspector" ([System.Data.SqlDbType]::NVarChar) $inspector 50)
                [void](Add-SqlParam $cmdInsMain "@patrolDate" ([System.Data.SqlDbType]::DateTime) $patrolDt)
                [void](Add-SqlParam $cmdInsMain "@monthYymm" ([System.Data.SqlDbType]::Int) $yymmInt)
                [void](Add-SqlParam $cmdInsMain "@itemSummary" ([System.Data.SqlDbType]::NVarChar) $itemSummary)
                [void](Add-SqlParam $cmdInsMain "@model1" ([System.Data.SqlDbType]::NVarChar) $models[0] 50)
                [void](Add-SqlParam $cmdInsMain "@model2" ([System.Data.SqlDbType]::NVarChar) $models[1] 50)
                [void](Add-SqlParam $cmdInsMain "@model3" ([System.Data.SqlDbType]::NVarChar) $models[2] 50)
                [void](Add-SqlParam $cmdInsMain "@model4" ([System.Data.SqlDbType]::NVarChar) $models[3] 50)
                [void](Add-SqlParam $cmdInsMain "@anomalyText" ([System.Data.SqlDbType]::NVarChar) $anomalyText)
                [void](Add-SqlParam $cmdInsMain "@deptOpinion" ([System.Data.SqlDbType]::NVarChar) $deptOpinion)
                [void](Add-SqlParam $cmdInsMain "@deptSigner" ([System.Data.SqlDbType]::NVarChar) $deptSigner 50)
                [void](Add-SqlParam $cmdInsMain "@deptSignDate" ([System.Data.SqlDbType]::DateTime) $deptSignDt)
                [void](Add-SqlParam $cmdInsMain "@verifyResult" ([System.Data.SqlDbType]::NVarChar) $verifyResult)
                [void](Add-SqlParam $cmdInsMain "@verifySigner" ([System.Data.SqlDbType]::NVarChar) $verifySigner 50)
                [void](Add-SqlParam $cmdInsMain "@verifyDate" ([System.Data.SqlDbType]::DateTime) $verifyDt)
                [void](Add-SqlParam $cmdInsMain "@recordName" ([System.Data.SqlDbType]::NVarChar) $recordName)
                [void](Add-SqlParam $cmdInsMain "@linkName" ([System.Data.SqlDbType]::NVarChar) $linkName)

                $rcMain = $cmdInsMain.ExecuteNonQuery()
                if ($rcMain -ne 1) {
                    throw "ROWCOUNT_MISMATCH:INSERT dbo.[质量巡检记录] affected $rcMain rows (expected 1)"
                }

                $cmdInsList = $conn.CreateCommand()
                $cmdInsList.Transaction = $tx
                $cmdInsList.CommandText = @"
INSERT INTO dbo.[质量巡检清单] (
    [序号], [记录编号], [记录名称], [管理部门], [保存期限], [备注], [日期], [记录], [链接名]
) VALUES (
    @listSeq, @patrolNo, @department, N'质量部', N'三年', N'/', @patrolDate, @recordName, @linkName
)
"@
                [void](Add-SqlParam $cmdInsList "@listSeq" ([System.Data.SqlDbType]::Int) $nextListSeq)
                [void](Add-SqlParam $cmdInsList "@patrolNo" ([System.Data.SqlDbType]::NVarChar) $patrolNo 50)
                [void](Add-SqlParam $cmdInsList "@department" ([System.Data.SqlDbType]::NVarChar) $department 50)
                [void](Add-SqlParam $cmdInsList "@patrolDate" ([System.Data.SqlDbType]::DateTime) $patrolDt)
                [void](Add-SqlParam $cmdInsList "@recordName" ([System.Data.SqlDbType]::NVarChar) $recordName)
                [void](Add-SqlParam $cmdInsList "@linkName" ([System.Data.SqlDbType]::NVarChar) $linkName)

                $rcList = $cmdInsList.ExecuteNonQuery()
                if ($rcList -ne 1) {
                    throw "ROWCOUNT_MISMATCH:INSERT dbo.[质量巡检清单] affected $rcList rows (expected 1)"
                }

                if (-not $commit) {
                    $tx.Rollback()
                    $tx = $null
                    Write-FramedJson ([ordered]@{
                        ok                = $true
                        action            = "create"
                        mode              = "dry_run"
                        preview_id        = $nextId
                        preview_list_seq  = $nextListSeq
                        preview_patrol_no = $patrolNo
                        record_name       = $recordName
                        link_name         = $linkName
                        xls_target_path   = $uncFinal
                        existing_same_day = @($existingSameDay.ToArray())
                    })
                    exit 0
                }

                Move-Item -LiteralPath $uncTmp -Destination $uncFinal -ErrorAction Stop
                $uncTmp = ""
                $finalPlaced = $true

                $tx.Commit()
                $committed = $true
                $finalPlaced = $false
                $tx = $null

                $callerObj = Get-PropValue $req "caller" $null
                $auditWarn = Append-AuditLog -AuditPath $auditLogPath -Record ([ordered]@{
                    ts          = (Get-Date).ToString("o")
                    action      = "create"
                    id          = $nextId
                    list_seq    = $nextListSeq
                    patrol_no   = $patrolNo
                    department  = $department
                    inspector   = $inspector
                    patrol_date = $patrolDateStr
                    models      = $models
                    anomaly     = $anomalyText
                    link_name   = $linkName
                    xls_bytes   = $xlsSize
                    note        = $note
                    caller      = $callerObj
                })

                $resp = [ordered]@{
                    ok                = $true
                    action            = "create"
                    mode              = "commit"
                    id                = $nextId
                    list_seq          = $nextListSeq
                    patrol_no         = $patrolNo
                    record_name       = $recordName
                    link_name         = $linkName
                    xls_path          = $uncFinal
                    xls_bytes         = $xlsSize
                    audit_log         = $auditLogPath
                    audit_log_written = [string]::IsNullOrWhiteSpace($auditWarn)
                }
                if ($attempt -gt 1) { $resp["deadlock_retries"] = ($attempt - 1) }
                if ($auditWarn) { $resp["audit_warning"] = $auditWarn }
                Write-FramedJson $resp
                exit 0
            } catch {
                $caughtErr = $_
                $errMsg = $caughtErr.Exception.Message
                if (-not $committed -and $null -ne $tx -and $null -ne $tx.Connection) {
                    try { $tx.Rollback() } catch {}
                }
                if (-not $committed) {
                    if ($uncTmp -and (Test-Path -LiteralPath $uncTmp)) {
                        Remove-Item -LiteralPath $uncTmp -Force -ErrorAction SilentlyContinue
                        $uncTmp = ""
                    }
                    if ($finalPlaced -and $uncFinal -and (Test-Path -LiteralPath $uncFinal)) {
                        Remove-Item -LiteralPath $uncFinal -Force -ErrorAction SilentlyContinue
                        $finalPlaced = $false
                    }
                    if ($attempt -lt $maxCreateAttempts -and (Test-QmsSqlDeadlock $caughtErr)) {
                        $shouldRetry = $true
                    } else {
                        Fail-Json -Code "QMS_PATROL_EXEC_FAILED" -Message $errMsg -Details @{ attempts = $attempt }
                    }
                } else {
                    Fail-Json -Code "QMS_PATROL_POST_COMMIT_WARNING" -Message "SQL & .xls committed ($patrolNo), post-commit step failed: $errMsg"
                }
            } finally {
                if ($localOutXls -and (Test-Path -LiteralPath $localOutXls)) {
                    Remove-Item -LiteralPath $localOutXls -Force -ErrorAction SilentlyContinue
                }
                if ($uncTmp -and (Test-Path -LiteralPath $uncTmp)) {
                    Remove-Item -LiteralPath $uncTmp -Force -ErrorAction SilentlyContinue
                }
                if ($null -ne $tx) {
                    try { $tx.Dispose() } catch {}
                }
                if ($null -ne $conn) {
                    try { $conn.Close() } catch {}
                    try { $conn.Dispose() } catch {}
                }
            }
            if ($shouldRetry) {
                Wait-QmsDeadlockBackoff -Attempt $attempt -DelaysMs $retryDelaysMs
            }
        }
    } finally {
        if ($null -ne $excelApp) {
            try { $excelApp.Quit() } catch {}
            Release-ComObj $excelApp
            $excelApp = $null
            [GC]::Collect()
            [GC]::WaitForPendingFinalizers()
            [GC]::Collect()
        }
    }
}

Fail-Json -Code "UNKNOWN_ACTION" -Message "Unsupported action '$action'."
