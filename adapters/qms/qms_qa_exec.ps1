<#
.SYNOPSIS
  Parameterized SQL Server + atomic GB18030 .txt executor for QMS QA Final Inspection Draft (#7).

.DESCRIPTION
  Connects to SQL Server Database=NUVOSQL using encrypted credentials from qms-db.json
  (`pwd_secure` decrypted via ConvertTo-SecureString).
  - Action `lookup`: parameterized query of recent `dbo.QA检验单` records and next YYMM sequence.
  - Action `write`: Serializable transaction with duplicate guard, UPDLOCK/HOLDLOCK sequence
    allocation, hardcoded unaudited draft columns (`审核=0`, `已入库=0`, NULL audit/warehouse fields),
    DRY-RUN default (INSERT + SCOPE_IDENTITY verify + ROLLBACK, no .txt written), and `-Commit`
    mode (atomic GB18030 CRLF .txt write + SQL COMMIT + JSONL audit log, full rollback on failure).
  - Action `audit`: Serializable transaction with UPDLOCK/HOLDLOCK verifying `审核=0` and
    non-self-audit (`检验员 != 审核人`), parameterized UPDATE of ONLY `审核=1, 审核人=@auditor`,
    DRY-RUN rollback default, and `-Commit` mode (atomic .txt 162->165 replace with rollback
    restore + SQL COMMIT + JSONL audit log).
  - Action `update_draft`: Serializable transaction with UPDLOCK/HOLDLOCK verifying `审核=0` and
    `已入库=0`, 100% SqlParameter UPDATE of whitelisted draft fields + KPI stats (never touching
    identity/audit/warehouse/filename columns), DRY-RUN rollback default, and `-Commit` mode
    (atomic .txt replace preserving filename with rollback restore + SQL COMMIT + JSONL audit log).

  Zero string interpolation is used in any SQL statement: 100% SqlParameter.
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("lookup", "write", "audit", "update_draft")]
    [string]$Action,

    [string]$Config = "D:\work\kustom-qms\qms-db.json",
    [string]$TxtDir = "\\ZLGL\N-质量管理\QA检验记录",
    [string]$AuditLog = "D:\work\kustom-qms\qmsquery\_logs\qa-write-audit.jsonl",
    [string]$PayloadFile = "",

    [switch]$Commit,
    [string]$Note = "",

    # Optional direct CLI lookup overrides (when PayloadFile is not supplied)
    [string]$ModelSpec = "",
    [string]$ItemNo = "",
    [string]$QaNo = "",
    [string]$Yymm = "",
    [int]$Limit = 5
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
try {
    [Console]::OutputEncoding = $Utf8NoBom
    $OutputEncoding = $Utf8NoBom
} catch {}

function Emit-JsonResult {
    param([hashtable]$Obj)
    $json = $Obj | ConvertTo-Json -Depth 8 -Compress
    [Console]::Out.WriteLine($json)
}

function Fail-Json {
    param(
        [string]$Code,
        [string]$Message,
        [hashtable]$Details = @{}
    )
    Emit-JsonResult @{
        ok         = $false
        error_code = $Code
        error      = $Message
        details    = $Details
    }
    exit 1
}

function Test-SqlDeadlockException {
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

function Unprotect-QmsPassword {
    param([string]$Encrypted)
    $sec = ConvertTo-SecureString -String $Encrypted
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try {
        return [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

function Get-DbConnectionString {
    param([string]$ConfigPath)
    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        throw "QMS DB config not found: $ConfigPath"
    }
    $raw = [System.IO.File]::ReadAllText($ConfigPath, [System.Text.Encoding]::UTF8)
    $cfg = $raw | ConvertFrom-Json

    $server = ""
    foreach ($k in @("server", "host", "data_source")) {
        if ($cfg.PSObject.Properties.Name -contains $k -and $cfg.$k) {
            $server = [string]$cfg.$k
            break
        }
    }
    $user = ""
    foreach ($k in @("user", "uid", "username")) {
        if ($cfg.PSObject.Properties.Name -contains $k -and $cfg.$k) {
            $user = [string]$cfg.$k
            break
        }
    }
    if (-not $server -or -not $user) {
        throw "QMS DB config missing server or user."
    }

    $pwd = ""
    if ($cfg.PSObject.Properties.Name -contains "pwd_secure" -and $cfg.pwd_secure) {
        $pwd = Unprotect-QmsPassword -Encrypted ([string]$cfg.pwd_secure)
    } elseif ($cfg.PSObject.Properties.Name -contains "password" -and $cfg.password) {
        $pwd = [string]$cfg.password
    } else {
        throw "QMS DB config missing pwd_secure."
    }

    $csb = New-Object System.Data.SqlClient.SqlConnectionStringBuilder
    $csb["Data Source"] = $server
    $csb["Initial Catalog"] = "NUVOSQL"
    $csb["User ID"] = $user
    $csb["Password"] = $pwd
    $csb["Connect Timeout"] = 15
    return $csb.ConnectionString
}

function Add-SqlParam {
    param(
        [System.Data.SqlClient.SqlCommand]$Cmd,
        [string]$Name,
        [System.Data.SqlDbType]$Type,
        $Value,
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

function Get-Gb18030Encoding {
    try {
        [System.Text.Encoding]::RegisterProvider([System.Text.CodePagesEncodingProvider]::Instance)
    } catch {}
    return [System.Text.Encoding]::GetEncoding(54936)
}

function Get-PropStr {
    param(
        $Obj,
        [string]$Name,
        [string]$Default = ""
    )
    if ($null -eq $Obj) {
        return $Default
    }
    if ($Obj.PSObject.Properties.Name -contains $Name) {
        $v = $Obj.$Name
        if ($null -ne $v) {
            return [string]$v
        }
    }
    return $Default
}

function Get-BytesSha256Hex {
    param([byte[]]$Bytes)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $hashBytes = $sha.ComputeHash($Bytes)
        return ([BitConverter]::ToString($hashBytes)).Replace("-", "").ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
}

function Replace-TxtFileAtomic {
    param(
        [string]$TmpPath,
        [string]$TargetPath,
        [byte[]]$Bytes
    )
    [System.IO.File]::WriteAllBytes($TmpPath, $Bytes)
    $tmpInfo = Get-Item -LiteralPath $TmpPath
    if ($tmpInfo.Length -le 0) {
        throw "Written .tmp file is empty: $TmpPath"
    }
    try {
        [System.IO.File]::Replace($TmpPath, $TargetPath, $null)
    } catch {
        Move-Item -LiteralPath $TmpPath -Destination $TargetPath -Force
    }
}

function Restore-TxtFileBytes {
    param(
        [string]$TargetPath,
        [byte[]]$OrigBytes
    )
    if ($null -eq $OrigBytes -or -not $TargetPath) {
        return @{ ok = $true; error = "" }
    }
    $restoreTmp = ""
    try {
        $dir = Split-Path -Parent $TargetPath
        $leaf = Split-Path -Leaf $TargetPath
        $restoreTmp = Join-Path $dir ($leaf + "." + [Guid]::NewGuid().ToString("N").Substring(0, 8) + ".restore.tmp")
        [System.IO.File]::WriteAllBytes($restoreTmp, $OrigBytes)
        try {
            [System.IO.File]::Replace($restoreTmp, $TargetPath, $null)
        } catch {
            Move-Item -LiteralPath $restoreTmp -Destination $TargetPath -Force
        }
        return @{ ok = $true; error = "" }
    } catch {
        $firstErr = $_.Exception.Message
        try {
            [System.IO.File]::WriteAllBytes($TargetPath, $OrigBytes)
            return @{ ok = $true; error = "" }
        } catch {
            return @{ ok = $false; error = "$firstErr; fallback WriteAllBytes failed: $($_.Exception.Message)" }
        }
    } finally {
        if ($restoreTmp -and (Test-Path -LiteralPath $restoreTmp)) {
            try { Remove-Item -LiteralPath $restoreTmp -Force -ErrorAction SilentlyContinue } catch {}
        }
    }
}

function Build-RecordName {
    param(
        [string]$QaNumber,
        [string]$SafeSpec
    )
    $combined = "$QaNumber-$SafeSpec"
    if ($combined.Length -gt 50) {
        $combined = $combined.Substring(0, 50)
    }
    return $combined.TrimEnd(" ", ".")
}

function Get-NextSeqBounds {
    param([string]$YymmStr)
    if ($YymmStr -notmatch '^\d{4}$') {
        throw "Invalid YYMM: $YymmStr"
    }
    $ym = [int]$YymmStr
    $mm = $ym % 100
    if ($mm -lt 1 -or $mm -gt 12) {
        throw "Invalid month in YYMM: $YymmStr"
    }
    $baseSeq = $ym * 10000
    return @{
        yymm    = $ym
        baseSeq = $baseSeq
        minSeq  = $baseSeq + 1
        maxSeq  = $baseSeq + 9999
    }
}

$payload = $null
if ($PayloadFile) {
    if (-not (Test-Path -LiteralPath $PayloadFile)) {
        Fail-Json -Code "PAYLOAD_MISSING" -Message "Payload file not found: $PayloadFile"
    }
    $payloadText = [System.IO.File]::ReadAllText($PayloadFile, [System.Text.Encoding]::UTF8)
    $payload = $payloadText | ConvertFrom-Json
}

$conn = $null
try {
    $connStr = Get-DbConnectionString -ConfigPath $Config
    $conn = New-Object System.Data.SqlClient.SqlConnection($connStr)
    $conn.Open()

    if ($Action -eq "lookup") {
        $pModelSpec = if ($payload -and $payload.PSObject.Properties.Name -contains "model_spec") { [string]$payload.model_spec } else { $ModelSpec }
        $pItemNo    = if ($payload -and $payload.PSObject.Properties.Name -contains "item_no")    { [string]$payload.item_no }    else { $ItemNo }
        $pQaNo      = if ($payload -and $payload.PSObject.Properties.Name -contains "qa_no")      { [string]$payload.qa_no }      else { $QaNo }
        $pYymm      = if ($payload -and $payload.PSObject.Properties.Name -contains "yymm")       { [string]$payload.yymm }       else { $Yymm }
        $pLimit     = if ($payload -and $payload.PSObject.Properties.Name -contains "limit")      { [int]$payload.limit }         else { $Limit }

        if (-not $pYymm) { $pYymm = (Get-Date).ToString("yyMM") }
        if ($pLimit -lt 1) { $pLimit = 5 }
        if ($pLimit -gt 20) { $pLimit = 20 }

        $bounds = Get-NextSeqBounds -YymmStr $pYymm

        $sqlLookup = @'
SELECT TOP (@limit)
    序号, 编号, 检验编号, 订单号, 整机名称, 型号规格, 物料编码, 周期码,
    销往国, 工作电压, CONVERT(varchar(10), 检验日期, 23) AS 检验日期,
    订单数, 送检数, 抽样数, 抽样数轻, 合格数, 不合格数, 检验结果, 不合格原因,
    检验员, 检验记录, 月份, 备注, 致命缺陷, 重缺陷, 轻缺陷,
    cr, maj, min, 审核, 审核人, 已入库,
    抽检, 全检, 电性能, 附件, 包装,
    整机批退批, 附件批退批, 包装批退批,
    CR不合格, Maj不合格, Min不合格, 批退复检
FROM dbo.QA检验单
WHERE (@qa_no = N'' OR 检验编号 = @qa_no)
  AND (@item_no = N'' OR 物料编码 = @item_no)
  AND (@model_spec = N'' OR CHARINDEX(@model_spec, 型号规格) > 0)
ORDER BY 序号 DESC
'@
        $cmd = $conn.CreateCommand()
        $cmd.CommandText = $sqlLookup
        Add-SqlParam $cmd "@limit" ([System.Data.SqlDbType]::Int) $pLimit | Out-Null
        Add-SqlParam $cmd "@qa_no" ([System.Data.SqlDbType]::NVarChar) $pQaNo 32 | Out-Null
        Add-SqlParam $cmd "@item_no" ([System.Data.SqlDbType]::NVarChar) $pItemNo 64 | Out-Null
        Add-SqlParam $cmd "@model_spec" ([System.Data.SqlDbType]::NVarChar) $pModelSpec 120 | Out-Null

        $rows = @()
        $reader = $cmd.ExecuteReader()
        try {
            while ($reader.Read()) {
                $row = [ordered]@{}
                for ($i = 0; $i -lt $reader.FieldCount; $i++) {
                    $col = $reader.GetName($i)
                    $val = $reader.GetValue($i)
                    if ($val -is [DBNull]) {
                        $row[$col] = $null
                    } else {
                        $row[$col] = $val
                    }
                }
                $recName = [string]$row["检验记录"]
                $txtExists = $false
                if ($recName -and $TxtDir) {
                    try {
                        $recFile = if ($recName.EndsWith(".txt", [System.StringComparison]::OrdinalIgnoreCase)) { $recName } else { $recName + ".txt" }
                        $candidate = Join-Path $TxtDir $recFile
                        $txtExists = Test-Path -LiteralPath $candidate
                    } catch {
                        $txtExists = $false
                    }
                }
                $row["txt_exists"] = $txtExists
                $rows += $row
            }
        } finally {
            $reader.Close()
        }

        $sqlNextSeq = @'
SELECT ISNULL(MAX(编号), @base_seq)
FROM dbo.QA检验单
WHERE 编号 >= @min_seq AND 编号 <= @max_seq
'@
        $cmdSeq = $conn.CreateCommand()
        $cmdSeq.CommandText = $sqlNextSeq
        Add-SqlParam $cmdSeq "@base_seq" ([System.Data.SqlDbType]::Int) $bounds.baseSeq | Out-Null
        Add-SqlParam $cmdSeq "@min_seq" ([System.Data.SqlDbType]::Int) $bounds.minSeq | Out-Null
        Add-SqlParam $cmdSeq "@max_seq" ([System.Data.SqlDbType]::Int) $bounds.maxSeq | Out-Null
        $maxExisting = [int]$cmdSeq.ExecuteScalar()
        $nextSeq = $maxExisting + 1
        if ($nextSeq -gt $bounds.maxSeq) {
            Fail-Json -Code "SEQ_OVERFLOW" -Message "QA sequence overflow for YYMM=$pYymm"
        }
        $nextQaNo = "QA" + $nextSeq.ToString("D8")

        Emit-JsonResult @{
            ok         = $true
            action     = "lookup"
            yymm       = $pYymm
            next_seq   = $nextSeq
            next_qa_no = $nextQaNo
            rows       = $rows
        }
        exit 0
    }

    if ($Action -eq "write") {
        if ($null -eq $payload) {
            Fail-Json -Code "PAYLOAD_REQUIRED" -Message "Action 'write' requires -PayloadFile."
        }
        if ($Commit -and ($null -eq $Note -or $Note.Trim().Length -lt 4)) {
            Fail-Json -Code "CONFIRM_NOTE_REQUIRED" -Message "-Commit requires a non-empty -Note (at least 4 chars)."
        }

        if ($null -ne $conn) {
            try { $conn.Close(); $conn.Dispose() } catch {}
            $conn = $null
        }
        $maxDeadlockAttempts = 4
        $retryDelaysMs = @(200, 500, 1100)
        for ($attempt = 1; $attempt -le $maxDeadlockAttempts; $attempt++) {
            $conn = New-Object System.Data.SqlClient.SqlConnection($connStr)
            $tx = $null
            $committed = $false
            $tmpPath = ""
            $targetTxtPath = ""
            $movedToTarget = $false
            $shouldRetry = $false

            try {
                $conn.Open()
                $tx = $conn.BeginTransaction([System.Data.IsolationLevel]::Serializable)
            $allowDup = [bool]$payload.allow_dup
            $orderNo = [string]$payload.order_no
            $modelSpecVal = [string]$payload.model_spec
            $inspectedQty = [int]$payload.inspected_qty
            $inspectDate = [DateTime]::ParseExact([string]$payload.inspect_date, "yyyy-MM-dd", [System.Globalization.CultureInfo]::InvariantCulture)

            # 1. Duplicate guard under Serializable lock
            if (-not $allowDup) {
                $sqlDup = @'
SELECT TOP 1 序号, 检验编号, 检验员
FROM dbo.QA检验单 WITH (UPDLOCK, HOLDLOCK)
WHERE 订单号 = @order_no
  AND 型号规格 = @model_spec
  AND 送检数 = @inspected_qty
  AND 检验日期 >= @inspect_date_start
  AND 检验日期 < @inspect_date_end
'@
                $cmdDup = $conn.CreateCommand()
                $cmdDup.Transaction = $tx
                $cmdDup.CommandText = $sqlDup
                Add-SqlParam $cmdDup "@order_no" ([System.Data.SqlDbType]::NVarChar) $orderNo 64 | Out-Null
                Add-SqlParam $cmdDup "@model_spec" ([System.Data.SqlDbType]::NVarChar) $modelSpecVal 100 | Out-Null
                Add-SqlParam $cmdDup "@inspected_qty" ([System.Data.SqlDbType]::Int) $inspectedQty | Out-Null
                Add-SqlParam $cmdDup "@inspect_date_start" ([System.Data.SqlDbType]::DateTime) $inspectDate.Date | Out-Null
                Add-SqlParam $cmdDup "@inspect_date_end" ([System.Data.SqlDbType]::DateTime) $inspectDate.Date.AddDays(1) | Out-Null

                $dupReader = $cmdDup.ExecuteReader()
                $dupFound = $null
                try {
                    if ($dupReader.Read()) {
                        $dupFound = @{
                            seq_id    = $dupReader.GetValue(0)
                            qa_no     = [string]$dupReader.GetValue(1)
                            inspector = [string]$dupReader.GetValue(2)
                        }
                    }
                } finally {
                    $dupReader.Close()
                }
                if ($null -ne $dupFound) {
                    $tx.Rollback()
                    Fail-Json -Code "DUPLICATE_QA_RECORD" -Message "Duplicate QA record already exists for same 订单号 + 型号规格 + 送检数 + 检验日期 (set allow_dup=true to override)." -Details $dupFound
                }
            }

            # 2. Sequence allocation under UPDLOCK, HOLDLOCK
            $reqQaNo = ([string]$payload.qa_no).Trim().ToUpperInvariant()
            $seqNo = 0
            $qaNoFinal = ""
            $monthInt = 0

            if ($reqQaNo) {
                if ($reqQaNo -notmatch '^QA\d{8}$') {
                    $tx.Rollback()
                    Fail-Json -Code "INVALID_QA_NO" -Message ('qa_no must match ^QA\d{8}$: ' + $reqQaNo)
                }
                $seqNo = [int]$reqQaNo.Substring(2)
                $monthInt = [int]$reqQaNo.Substring(2, 4)
                $qaNoFinal = $reqQaNo

                $sqlCheckQa = @'
SELECT COUNT(1)
FROM dbo.QA检验单 WITH (UPDLOCK, HOLDLOCK)
WHERE 编号 = @seq_no OR 检验编号 = @qa_no
'@
                $cmdCheck = $conn.CreateCommand()
                $cmdCheck.Transaction = $tx
                $cmdCheck.CommandText = $sqlCheckQa
                Add-SqlParam $cmdCheck "@seq_no" ([System.Data.SqlDbType]::Int) $seqNo | Out-Null
                Add-SqlParam $cmdCheck "@qa_no" ([System.Data.SqlDbType]::NVarChar) $qaNoFinal 32 | Out-Null
                $existsCount = [int]$cmdCheck.ExecuteScalar()
                if ($existsCount -gt 0) {
                    $tx.Rollback()
                    Fail-Json -Code "QA_NO_EXISTS" -Message "Requested QA number already exists: $qaNoFinal"
                }
            } else {
                $yymmStr = $inspectDate.ToString("yyMM")
                $bounds = Get-NextSeqBounds -YymmStr $yymmStr
                $sqlAlloc = @'
SELECT ISNULL(MAX(编号), @base_seq)
FROM dbo.QA检验单 WITH (UPDLOCK, HOLDLOCK)
WHERE 编号 >= @min_seq AND 编号 <= @max_seq
'@
                $cmdAlloc = $conn.CreateCommand()
                $cmdAlloc.Transaction = $tx
                $cmdAlloc.CommandText = $sqlAlloc
                Add-SqlParam $cmdAlloc "@base_seq" ([System.Data.SqlDbType]::Int) $bounds.baseSeq | Out-Null
                Add-SqlParam $cmdAlloc "@min_seq" ([System.Data.SqlDbType]::Int) $bounds.minSeq | Out-Null
                Add-SqlParam $cmdAlloc "@max_seq" ([System.Data.SqlDbType]::Int) $bounds.maxSeq | Out-Null
                $maxSeq = [int]$cmdAlloc.ExecuteScalar()
                $seqNo = $maxSeq + 1
                if ($seqNo -gt $bounds.maxSeq) {
                    $tx.Rollback()
                    Fail-Json -Code "SEQ_OVERFLOW" -Message "QA sequence overflow for YYMM=$yymmStr"
                }
                $monthInt = $bounds.yymm
                $qaNoFinal = "QA" + $seqNo.ToString("D8")
            }

            $safeSpec = [string]$payload.safe_spec
            $recordName = Build-RecordName -QaNumber $qaNoFinal -SafeSpec $safeSpec
            $targetTxtPath = Join-Path $TxtDir ($recordName + ".txt")

            # 3. Parameterized INSERT (NEVER includes IDENTITY column 序号; hardcodes unaudited columns)
            $sqlInsert = @'
INSERT INTO dbo.QA检验单 (
    编号, 检验编号, 订单号, 整机名称, 型号规格, 物料编码, 周期码, 销往国, 工作电压,
    检验日期, 订单数, 送检数, 抽样数, 抽样数轻, 合格数, 不合格数, 检验结果, 不合格原因,
    检验员, 录入日期, 检验记录, 月份, 备注, 致命缺陷, 重缺陷, 轻缺陷,
    审核, 审核人, 车间意见, 车间签字, cr, maj, min,
    已入库, 入库签单, 签单日期,
    抽检, 全检, 电性能, 附件, 包装,
    总检验批, 总抽检批, 整机抽检批, 附件抽检批, 包装抽检批,
    总合格批, 总批退批, 整机合格批, 整机批退批, 附件合格批, 附件批退批, 包装合格批, 包装批退批,
    总全检批, 全检合格批, 全检不合格批,
    CR不合格, Maj不合格, Min不合格, 批退复检, 复检批
) VALUES (
    @seq_no, @qa_no, @order_no, @product_name, @model_spec, @item_no, @cycle_code, @dest_country, @voltage,
    @inspect_date, @order_qty, @inspected_qty, @sample_qty, @sample_qty_minor, @pass_qty, @defect_qty, @result, @defect_reason,
    @inspector, GETDATE(), @record_name, @month_int, @remark, @ac_cr, @ac_maj, @ac_min,
    0, NULL, NULL, NULL, @aql_cr, @aql_maj, @aql_min,
    0, NULL, NULL,
    @f_choujian, @f_quanjian, @f_dian, @f_fujian, @f_baozhuang,
    @f_total_lot, @f_sample_lot, @f_elec_sample, @f_acc_sample, @f_pkg_sample,
    @f_pass_lot, @f_rej_lot, @f_elec_pass, @f_elec_rej, @f_acc_pass, @f_acc_rej, @f_pkg_pass, @f_pkg_rej,
    @f_full_lot, @f_full_pass, @f_full_fail,
    @f_cr_fail, @f_maj_fail, @f_min_fail, @f_recheck_flag, @f_recheck_lot
);
SELECT CAST(SCOPE_IDENTITY() AS BIGINT);
'@
            $st = $payload.stats
            $cmdIns = $conn.CreateCommand()
            $cmdIns.Transaction = $tx
            $cmdIns.CommandText = $sqlInsert

            Add-SqlParam $cmdIns "@seq_no" ([System.Data.SqlDbType]::Int) $seqNo | Out-Null
            Add-SqlParam $cmdIns "@qa_no" ([System.Data.SqlDbType]::NVarChar) $qaNoFinal 32 | Out-Null
            Add-SqlParam $cmdIns "@order_no" ([System.Data.SqlDbType]::NVarChar) $orderNo 64 | Out-Null
            Add-SqlParam $cmdIns "@product_name" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.product_name) 100 | Out-Null
            Add-SqlParam $cmdIns "@model_spec" ([System.Data.SqlDbType]::NVarChar) $modelSpecVal 100 | Out-Null
            Add-SqlParam $cmdIns "@item_no" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.item_no) 64 | Out-Null
            Add-SqlParam $cmdIns "@cycle_code" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.cycle_code) 40 | Out-Null
            Add-SqlParam $cmdIns "@dest_country" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.dest_country) 60 | Out-Null
            Add-SqlParam $cmdIns "@voltage" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.voltage) 40 | Out-Null
            Add-SqlParam $cmdIns "@inspect_date" ([System.Data.SqlDbType]::DateTime) $inspectDate | Out-Null
            Add-SqlParam $cmdIns "@order_qty" ([System.Data.SqlDbType]::Int) ([int]$payload.order_qty) | Out-Null
            Add-SqlParam $cmdIns "@inspected_qty" ([System.Data.SqlDbType]::Int) $inspectedQty | Out-Null
            Add-SqlParam $cmdIns "@sample_qty" ([System.Data.SqlDbType]::Int) ([int]$payload.sample_qty) | Out-Null
            Add-SqlParam $cmdIns "@sample_qty_minor" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.sample_qty_minor) 20 | Out-Null
            Add-SqlParam $cmdIns "@pass_qty" ([System.Data.SqlDbType]::Int) ([int]$payload.pass_qty) | Out-Null
            Add-SqlParam $cmdIns "@defect_qty" ([System.Data.SqlDbType]::Int) ([int]$payload.defect_qty) | Out-Null
            Add-SqlParam $cmdIns "@result" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.result) 20 | Out-Null
            Add-SqlParam $cmdIns "@defect_reason" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.defect_reason) 200 | Out-Null
            Add-SqlParam $cmdIns "@inspector" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.inspector) 32 | Out-Null
            Add-SqlParam $cmdIns "@record_name" ([System.Data.SqlDbType]::NVarChar) $recordName 60 | Out-Null
            Add-SqlParam $cmdIns "@month_int" ([System.Data.SqlDbType]::Int) $monthInt | Out-Null
            Add-SqlParam $cmdIns "@remark" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.remark) 200 | Out-Null
            Add-SqlParam $cmdIns "@ac_cr" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.ac_cr) 20 | Out-Null
            Add-SqlParam $cmdIns "@ac_maj" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.ac_maj) 20 | Out-Null
            Add-SqlParam $cmdIns "@ac_min" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.ac_min) 20 | Out-Null
            Add-SqlParam $cmdIns "@aql_cr" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.aql_cr) 20 | Out-Null
            Add-SqlParam $cmdIns "@aql_maj" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.aql_maj) 20 | Out-Null
            Add-SqlParam $cmdIns "@aql_min" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.aql_min) 20 | Out-Null

            Add-SqlParam $cmdIns "@f_choujian" ([System.Data.SqlDbType]::Int) ([int]$st.'抽检') | Out-Null
            Add-SqlParam $cmdIns "@f_quanjian" ([System.Data.SqlDbType]::Int) ([int]$st.'全检') | Out-Null
            Add-SqlParam $cmdIns "@f_dian" ([System.Data.SqlDbType]::Int) ([int]$st.'电性能') | Out-Null
            Add-SqlParam $cmdIns "@f_fujian" ([System.Data.SqlDbType]::Int) ([int]$st.'附件') | Out-Null
            Add-SqlParam $cmdIns "@f_baozhuang" ([System.Data.SqlDbType]::Int) ([int]$st.'包装') | Out-Null
            Add-SqlParam $cmdIns "@f_total_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总检验批') | Out-Null
            Add-SqlParam $cmdIns "@f_sample_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总抽检批') | Out-Null
            Add-SqlParam $cmdIns "@f_elec_sample" ([System.Data.SqlDbType]::Int) ([int]$st.'整机抽检批') | Out-Null
            Add-SqlParam $cmdIns "@f_acc_sample" ([System.Data.SqlDbType]::Int) ([int]$st.'附件抽检批') | Out-Null
            Add-SqlParam $cmdIns "@f_pkg_sample" ([System.Data.SqlDbType]::Int) ([int]$st.'包装抽检批') | Out-Null
            Add-SqlParam $cmdIns "@f_pass_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总合格批') | Out-Null
            Add-SqlParam $cmdIns "@f_rej_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总批退批') | Out-Null
            Add-SqlParam $cmdIns "@f_elec_pass" ([System.Data.SqlDbType]::Int) ([int]$st.'整机合格批') | Out-Null
            Add-SqlParam $cmdIns "@f_elec_rej" ([System.Data.SqlDbType]::Int) ([int]$st.'整机批退批') | Out-Null
            Add-SqlParam $cmdIns "@f_acc_pass" ([System.Data.SqlDbType]::Int) ([int]$st.'附件合格批') | Out-Null
            Add-SqlParam $cmdIns "@f_acc_rej" ([System.Data.SqlDbType]::Int) ([int]$st.'附件批退批') | Out-Null
            Add-SqlParam $cmdIns "@f_pkg_pass" ([System.Data.SqlDbType]::Int) ([int]$st.'包装合格批') | Out-Null
            Add-SqlParam $cmdIns "@f_pkg_rej" ([System.Data.SqlDbType]::Int) ([int]$st.'包装批退批') | Out-Null
            Add-SqlParam $cmdIns "@f_full_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总全检批') | Out-Null
            Add-SqlParam $cmdIns "@f_full_pass" ([System.Data.SqlDbType]::Int) ([int]$st.'全检合格批') | Out-Null
            Add-SqlParam $cmdIns "@f_full_fail" ([System.Data.SqlDbType]::Int) ([int]$st.'全检不合格批') | Out-Null
            Add-SqlParam $cmdIns "@f_cr_fail" ([System.Data.SqlDbType]::Int) ([int]$st.'CR不合格') | Out-Null
            Add-SqlParam $cmdIns "@f_maj_fail" ([System.Data.SqlDbType]::Int) ([int]$st.'Maj不合格') | Out-Null
            Add-SqlParam $cmdIns "@f_min_fail" ([System.Data.SqlDbType]::Int) ([int]$st.'Min不合格') | Out-Null
            Add-SqlParam $cmdIns "@f_recheck_flag" ([System.Data.SqlDbType]::Int) ([int]$st.'批退复检') | Out-Null
            Add-SqlParam $cmdIns "@f_recheck_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'复检批') | Out-Null

            $insertedId = [int64]$cmdIns.ExecuteScalar()
            if ($insertedId -le 0) {
                throw "INSERT succeeded without returning valid SCOPE_IDENTITY()."
            }

            # Verify inserted row inside transaction
            $sqlVerify = @'
SELECT 序号, 编号, 检验编号, 检验记录, 审核, 已入库
FROM dbo.QA检验单
WHERE 序号 = @id
'@
            $cmdVer = $conn.CreateCommand()
            $cmdVer.Transaction = $tx
            $cmdVer.CommandText = $sqlVerify
            Add-SqlParam $cmdVer "@id" ([System.Data.SqlDbType]::BigInt) $insertedId | Out-Null
            $verReader = $cmdVer.ExecuteReader()
            $verified = $false
            try {
                if ($verReader.Read()) {
                    $vAudit = [Convert]::ToInt32($verReader.GetValue(4))
                    $vStocked = [Convert]::ToInt32($verReader.GetValue(5))
                    if ($vAudit -ne 0 -or $vStocked -ne 0) {
                        throw "Unaudited invariant violated: 审核=$vAudit, 已入库=$vStocked"
                    }
                    $verified = $true
                }
            } finally {
                $verReader.Close()
            }
            if (-not $verified) {
                throw "Verification SELECT could not read back inserted row 序号=$insertedId."
            }

            # 4. Dry-run vs Commit
            if (-not $Commit) {
                $tx.Rollback()
                $txtConflict = Test-Path -LiteralPath $targetTxtPath
                Emit-JsonResult @{
                    ok                  = $true
                    mode                = "dry_run"
                    rolled_back         = $true
                    inserted_id         = $insertedId
                    seq_no              = $seqNo
                    qa_no               = $qaNoFinal
                    record_name         = $recordName
                    txt_path            = $targetTxtPath
                    txt_exists_conflict = $txtConflict
                }
                exit 0
            }

            # Commit mode: atomic .txt write first, fail if target exists, then COMMIT SQL
            if (Test-Path -LiteralPath $targetTxtPath) {
                throw "Target QA .txt already exists; refusing to overwrite: $targetTxtPath"
            }
            if (-not (Test-Path -LiteralPath $TxtDir)) {
                throw "Target QA .txt directory is not reachable: $TxtDir"
            }

            $lines = [string[]]@($payload.txt_lines | ForEach-Object { [string]$_ })
            if ($lines.Count -lt 25) {
                throw "Invalid txt_lines count ($($lines.Count) < 25)."
            }
            $lines[0] = $qaNoFinal

            $gb18030 = Get-Gb18030Encoding
            $txtContent = ($lines -join "`r`n") + "`r`n"
            $txtBytes = $gb18030.GetBytes($txtContent)
            if ($txtBytes.Length -le 0) {
                throw "Encoded QA .txt payload is empty."
            }

            $randSuffix = [Guid]::NewGuid().ToString("N").Substring(0, 8)
            $tmpPath = Join-Path $TxtDir ($recordName + "." + $randSuffix + ".tmp")
            [System.IO.File]::WriteAllBytes($tmpPath, $txtBytes)

            $tmpInfo = Get-Item -LiteralPath $tmpPath
            if ($tmpInfo.Length -le 0) {
                throw "Written .tmp file is empty: $tmpPath"
            }

            [System.IO.File]::Move($tmpPath, $targetTxtPath)
            $movedToTarget = $true

            $tx.Commit()
            $committed = $true

            # Append JSONL audit record (best-effort after commit, never fail committed tx)
            try {
                $auditDir = Split-Path -Parent $AuditLog
                if ($auditDir -and -not (Test-Path -LiteralPath $auditDir)) {
                    New-Item -ItemType Directory -Path $auditDir -Force | Out-Null
                }
                $auditEntry = [ordered]@{
                    ts          = (Get-Date).ToString("o")
                    action      = "qms_qa_draft"
                    mode        = "commit"
                    inserted_id = $insertedId
                    seq_no      = $seqNo
                    qa_no       = $qaNoFinal
                    record_name = $recordName
                    order_no    = $orderNo
                    model_spec  = $modelSpecVal
                    item_no     = [string]$payload.item_no
                    inspector   = [string]$payload.inspector
                    principal   = if ($payload.caller) { [string]$payload.caller.principal } else { "" }
                    contact_id  = if ($payload.caller) { [string]$payload.caller.contact_id } else { "" }
                    txt_path    = $targetTxtPath
                    txt_bytes   = $txtBytes.Length
                    txt_lines   = $lines.Count
                    note        = $Note.Trim()
                }
                $auditLine = ($auditEntry | ConvertTo-Json -Depth 4 -Compress) + "`n"
                [System.IO.File]::AppendAllText($AuditLog, $auditLine, $Utf8NoBom)
            } catch {}

            Emit-JsonResult @{
                ok          = $true
                mode        = "commit"
                inserted_id = $insertedId
                seq_no      = $seqNo
                qa_no       = $qaNoFinal
                record_name = $recordName
                txt_path    = $targetTxtPath
                txt_bytes        = $txtBytes.Length
                txt_lines        = $lines.Count
                audit_log        = $AuditLog
                deadlock_retries = ($attempt - 1)
            }
            exit 0
        } catch {
            $caughtErr = $_
            $errMsg = $caughtErr.Exception.Message
            $failDetails = @{
                attempts         = $attempt
                deadlock_retries = ($attempt - 1)
            }
            $cleanupFailed = $false
            if (-not $committed -and $null -ne $tx -and $null -ne $tx.Connection) {
                try { $tx.Rollback() } catch {}
            }
            if ($movedToTarget -and -not $committed -and $targetTxtPath) {
                try {
                    if (Test-Path -LiteralPath $targetTxtPath) {
                        Remove-Item -LiteralPath $targetTxtPath -Force
                    }
                } catch {
                    $cleanupFailed = $true
                    $failDetails["txt_cleanup_failed"] = $true
                    $failDetails["txt_cleanup_error"] = $_.Exception.Message
                    $failDetails["orphan_txt_path"] = $targetTxtPath
                }
            }
            if ($tmpPath) {
                try {
                    if (Test-Path -LiteralPath $tmpPath) {
                        Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
                    }
                } catch {}
            }
            if (-not $committed -and -not $cleanupFailed -and $attempt -lt $maxDeadlockAttempts -and (Test-SqlDeadlockException $caughtErr)) {
                $shouldRetry = $true
            } else {
                Fail-Json -Code "QMS_WRITE_FAILED" -Message $errMsg -Details $failDetails
            }
        } finally {
            if ($null -ne $tx) { try { $tx.Dispose() } catch {} }
            if ($null -ne $conn) { try { $conn.Close(); $conn.Dispose() } catch {} }
            $conn = $null
        }
        if ($shouldRetry) {
            Start-Sleep -Milliseconds ($retryDelaysMs[$attempt - 1] + (Get-Random -Minimum 0 -Maximum 151))
        }
        }
    }

    if ($Action -eq "audit") {
        if ($null -eq $payload) {
            Fail-Json -Code "PAYLOAD_REQUIRED" -Message "Action 'audit' requires -PayloadFile."
        }
        if ($Commit -and ($null -eq $Note -or $Note.Trim().Length -lt 4)) {
            Fail-Json -Code "CONFIRM_NOTE_REQUIRED" -Message "-Commit requires a non-empty -Note (at least 4 chars)."
        }

        if ($null -ne $conn) {
            try { $conn.Close(); $conn.Dispose() } catch {}
            $conn = $null
        }
        $maxDeadlockAttempts = 4
        $retryDelaysMs = @(200, 500, 1100)
        for ($attempt = 1; $attempt -le $maxDeadlockAttempts; $attempt++) {
            $conn = New-Object System.Data.SqlClient.SqlConnection($connStr)
            $tx = $null
            $committed = $false
            $tmpPath = ""
            $targetTxtPath = ""
            $txtTouchAttempted = $false
            $origTxtBytes = $null
            $shouldRetry = $false

            try {
                $conn.Open()
                $tx = $conn.BeginTransaction([System.Data.IsolationLevel]::Serializable)
                $seqId = [int64]$payload.seq_id
                $qaNoVal = (Get-PropStr $payload "qa_no").Trim().ToUpperInvariant()
                $auditorVal = (Get-PropStr $payload "auditor").Trim()
            $expectedInspector = (Get-PropStr $payload "expected_inspector").Trim()
            if (-not $expectedInspector) {
                $expectedInspector = (Get-PropStr $payload "inspector").Trim()
            }
            $expectedRecordName = (Get-PropStr $payload "expected_record_name").Trim()
            if (-not $expectedRecordName) {
                $expectedRecordName = (Get-PropStr $payload "record_name").Trim()
            }
            $expectedTxtSha256 = (Get-PropStr $payload "expected_txt_sha256").Trim().ToLowerInvariant()

            if ($seqId -le 0 -or $qaNoVal -notmatch '^QA\d{8}$' -or -not $auditorVal) {
                $tx.Rollback()
                Fail-Json -Code "INVALID_ARG" -Message "Action 'audit' requires valid seq_id, qa_no, and auditor."
            }

            # 1. Re-check row under UPDLOCK, HOLDLOCK
            $sqlCheckAudit = @'
SELECT 序号, 检验编号, 检验员, 检验记录, 审核, 审核人
FROM dbo.QA检验单 WITH (UPDLOCK, HOLDLOCK)
WHERE 序号 = @seq_id AND 检验编号 = @qa_no
'@
            $cmdChk = $conn.CreateCommand()
            $cmdChk.Transaction = $tx
            $cmdChk.CommandText = $sqlCheckAudit
            Add-SqlParam $cmdChk "@seq_id" ([System.Data.SqlDbType]::BigInt) $seqId | Out-Null
            Add-SqlParam $cmdChk "@qa_no" ([System.Data.SqlDbType]::NVarChar) $qaNoVal 32 | Out-Null

            $dbFound = $false
            $dbInspector = ""
            $dbRecordName = ""
            $dbAudited = 0
            $dbAuditor = ""
            $chkReader = $cmdChk.ExecuteReader()
            try {
                if ($chkReader.Read()) {
                    $dbFound = $true
                    $dbInspector = if ($chkReader.IsDBNull(2)) { "" } else { ([string]$chkReader.GetValue(2)).Trim() }
                    $dbRecordName = if ($chkReader.IsDBNull(3)) { "" } else { ([string]$chkReader.GetValue(3)).Trim() }
                    $dbAudited = if ($chkReader.IsDBNull(4)) { 0 } else { [Convert]::ToInt32($chkReader.GetValue(4)) }
                    $dbAuditor = if ($chkReader.IsDBNull(5)) { "" } else { ([string]$chkReader.GetValue(5)).Trim() }
                }
            } finally {
                $chkReader.Close()
            }

            if (-not $dbFound) {
                $tx.Rollback()
                Fail-Json -Code "QA_NOT_FOUND" -Message "QA record not found: $qaNoVal (seq_id=$seqId)"
            }
            if ($dbAudited -ne 0) {
                $tx.Rollback()
                Fail-Json -Code "ALREADY_AUDITED" -Message "QA record $qaNoVal is already audited." -Details @{ qa_no = $qaNoVal; auditor = $dbAuditor }
            }
            if ([string]::IsNullOrWhiteSpace($dbInspector)) {
                $tx.Rollback()
                Fail-Json -Code "INVALID_RECORD_INSPECTOR" -Message "QA record $qaNoVal has empty inspector; refusing audit." -Details @{ qa_no = $qaNoVal; seq_id = $seqId }
            }
            if ($dbInspector -eq $auditorVal) {
                $tx.Rollback()
                Fail-Json -Code "SELF_AUDIT_FORBIDDEN" -Message "Self-audit is forbidden: auditor matches inspector." -Details @{ qa_no = $qaNoVal; inspector = $dbInspector; auditor = $auditorVal }
            }
            if ($dbInspector -ne $expectedInspector) {
                $tx.Rollback()
                Fail-Json -Code "TOCTOU_CONFLICT" -Message "Inspector changed since dry-run preview." -Details @{ expected = $expectedInspector; actual = $dbInspector }
            }
            if ($dbRecordName -ne $expectedRecordName) {
                $tx.Rollback()
                Fail-Json -Code "TOCTOU_CONFLICT" -Message "Record filename changed since dry-run preview." -Details @{ expected = $expectedRecordName; actual = $dbRecordName }
            }

            # 2. Parameterized UPDATE of ONLY 审核 and 审核人 (NEVER touches 已入库 / 入库签单 / 签单日期)
            $sqlAuditUpd = @'
UPDATE dbo.QA检验单
SET 审核 = 1, 审核人 = @auditor
WHERE 序号 = @seq_id AND 检验编号 = @qa_no AND ISNULL(审核, 0) = 0
'@
            $cmdUpd = $conn.CreateCommand()
            $cmdUpd.Transaction = $tx
            $cmdUpd.CommandText = $sqlAuditUpd
            Add-SqlParam $cmdUpd "@auditor" ([System.Data.SqlDbType]::NVarChar) $auditorVal 50 | Out-Null
            Add-SqlParam $cmdUpd "@seq_id" ([System.Data.SqlDbType]::BigInt) $seqId | Out-Null
            Add-SqlParam $cmdUpd "@qa_no" ([System.Data.SqlDbType]::NVarChar) $qaNoVal 32 | Out-Null

            $rowsAffected = $cmdUpd.ExecuteNonQuery()
            if ($rowsAffected -ne 1) {
                throw "Expected 1 row updated for QA audit ($qaNoVal), got $rowsAffected."
            }

            $recFile = if ($dbRecordName.EndsWith(".txt", [System.StringComparison]::OrdinalIgnoreCase)) { $dbRecordName } else { $dbRecordName + ".txt" }
            $targetTxtPath = if ($dbRecordName) { Join-Path $TxtDir $recFile } else { "" }
            $txtExists = if ($targetTxtPath) { Test-Path -LiteralPath $targetTxtPath } else { $false }

            # 3. Dry-run vs Commit
            if (-not $Commit) {
                $tx.Rollback()
                Emit-JsonResult @{
                    ok            = $true
                    action        = "audit"
                    mode          = "dry_run"
                    rolled_back   = $true
                    seq_id        = $seqId
                    qa_no         = $qaNoVal
                    inspector     = $dbInspector
                    auditor       = $auditorVal
                    record_name   = $dbRecordName
                    txt_path      = $targetTxtPath
                    txt_exists    = $txtExists
                    rows_affected = $rowsAffected
                }
                exit 0
            }

            if (-not $targetTxtPath -or -not $txtExists) {
                throw "Target QA .txt not found for audit: $targetTxtPath"
            }

            $lines = [string[]]@($payload.txt_lines | ForEach-Object { [string]$_ })
            if ($lines.Count -lt 28) {
                throw "Invalid audited txt_lines count ($($lines.Count) < 28)."
            }
            if ($lines[$lines.Count - 1] -ne $auditorVal) {
                throw "Audited .txt trailing auditor line does not match auditor."
            }

            $gb18030 = Get-Gb18030Encoding
            $txtContent = ($lines -join "`r`n") + "`r`n"
            $txtBytes = $gb18030.GetBytes($txtContent)
            if ($txtBytes.Length -le 0) {
                throw "Encoded audited QA .txt payload is empty."
            }

            $origTxtBytes = [System.IO.File]::ReadAllBytes($targetTxtPath)
            $actualTxtSha256 = Get-BytesSha256Hex -Bytes $origTxtBytes
            if ((-not $expectedTxtSha256) -or ($actualTxtSha256 -ne $expectedTxtSha256)) {
                $tx.Rollback()
                Fail-Json -Code "TOCTOU_CONFLICT" -Message "Target QA .txt changed since dry-run preview." -Details @{ expected_sha256 = $expectedTxtSha256; actual_sha256 = $actualTxtSha256 }
            }

            $randSuffix = [Guid]::NewGuid().ToString("N").Substring(0, 8)
            $tmpPath = Join-Path $TxtDir ($dbRecordName + "." + $randSuffix + ".tmp")
            $txtTouchAttempted = $true
            Replace-TxtFileAtomic -TmpPath $tmpPath -TargetPath $targetTxtPath -Bytes $txtBytes

            $tx.Commit()
            $committed = $true

            # Append JSONL audit log (best-effort after commit)
            $auditLogWritten = $false
            try {
                $auditDir = Split-Path -Parent $AuditLog
                if ($auditDir -and -not (Test-Path -LiteralPath $auditDir)) {
                    New-Item -ItemType Directory -Path $auditDir -Force | Out-Null
                }
                $callerObj = if ($payload.PSObject.Properties.Name -contains "caller") { $payload.caller } else { $null }
                $auditEntry = [ordered]@{
                    ts          = (Get-Date).ToString("o")
                    action      = "audit"
                    mode        = "commit"
                    seq_id      = $seqId
                    qa_no       = $qaNoVal
                    record_name = $dbRecordName
                    inspector   = $dbInspector
                    auditor     = $auditorVal
                    principal   = Get-PropStr $callerObj "principal"
                    contact_id  = Get-PropStr $callerObj "contact_id"
                    txt_path    = $targetTxtPath
                    txt_bytes   = $txtBytes.Length
                    txt_lines   = $lines.Count
                    note        = $Note.Trim()
                }
                $auditLine = ($auditEntry | ConvertTo-Json -Depth 4 -Compress) + "`n"
                [System.IO.File]::AppendAllText($AuditLog, $auditLine, $Utf8NoBom)
                $auditLogWritten = $true
            } catch {}

            Emit-JsonResult @{
                ok                = $true
                action            = "audit"
                mode              = "commit"
                seq_id            = $seqId
                qa_no             = $qaNoVal
                inspector         = $dbInspector
                auditor           = $auditorVal
                record_name       = $dbRecordName
                txt_path          = $targetTxtPath
                txt_bytes         = $txtBytes.Length
                txt_lines         = $lines.Count
                rows_affected     = $rowsAffected
                audit_log         = $AuditLog
                audit_log_written = $auditLogWritten
                deadlock_retries  = ($attempt - 1)
            }
            exit 0
        } catch {
            $caughtErr = $_
            $errMsg = $caughtErr.Exception.Message
            $failDetails = @{
                attempts         = $attempt
                deadlock_retries = ($attempt - 1)
            }
            if (-not $committed -and $null -ne $tx -and $null -ne $tx.Connection) {
                try {
                    $tx.Rollback()
                } catch {
                    $failDetails["tx_rollback_failed"] = $true
                    $failDetails["tx_rollback_error"] = $_.Exception.Message
                }
            }
            if ($txtTouchAttempted -and -not $committed -and $null -ne $origTxtBytes) {
                try {
                    $restoreRes = Restore-TxtFileBytes -TargetPath $targetTxtPath -OrigBytes $origTxtBytes
                    if (-not $restoreRes.ok) {
                        $failDetails["txt_restore_failed"] = $true
                        $failDetails["txt_restore_error"] = $restoreRes.error
                    }
                } catch {
                    $failDetails["txt_restore_failed"] = $true
                    $failDetails["txt_restore_error"] = $_.Exception.Message
                }
            }
            if ($tmpPath) {
                try {
                    if (Test-Path -LiteralPath $tmpPath) {
                        Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
                    }
                } catch {}
            }
            if (-not $committed -and -not $failDetails.ContainsKey("txt_restore_failed") -and $attempt -lt $maxDeadlockAttempts -and (Test-SqlDeadlockException $caughtErr)) {
                $shouldRetry = $true
            } else {
                Fail-Json -Code "QMS_AUDIT_FAILED" -Message $errMsg -Details $failDetails
            }
        } finally {
            if ($null -ne $tx) { try { $tx.Dispose() } catch {} }
            if ($null -ne $conn) { try { $conn.Close(); $conn.Dispose() } catch {} }
            $conn = $null
        }
        if ($shouldRetry) {
            Start-Sleep -Milliseconds ($retryDelaysMs[$attempt - 1] + (Get-Random -Minimum 0 -Maximum 151))
        }
        }
    }

    if ($Action -eq "update_draft") {
        if ($null -eq $payload) {
            Fail-Json -Code "PAYLOAD_REQUIRED" -Message "Action 'update_draft' requires -PayloadFile."
        }
        if ($Commit -and ($null -eq $Note -or $Note.Trim().Length -lt 4)) {
            Fail-Json -Code "CONFIRM_NOTE_REQUIRED" -Message "-Commit requires a non-empty -Note (at least 4 chars)."
        }

        if ($null -ne $conn) {
            try { $conn.Close(); $conn.Dispose() } catch {}
            $conn = $null
        }
        $maxDeadlockAttempts = 4
        $retryDelaysMs = @(200, 500, 1100)
        for ($attempt = 1; $attempt -le $maxDeadlockAttempts; $attempt++) {
            $conn = New-Object System.Data.SqlClient.SqlConnection($connStr)
            $tx = $null
            $committed = $false
            $tmpPath = ""
            $targetTxtPath = ""
            $txtTouchAttempted = $false
            $origTxtBytes = $null
            $shouldRetry = $false

            try {
                $conn.Open()
                $tx = $conn.BeginTransaction([System.Data.IsolationLevel]::Serializable)
                $seqId = [int64]$payload.seq_id
                $qaNoVal = (Get-PropStr $payload "qa_no").Trim().ToUpperInvariant()
                $editorVal = (Get-PropStr $payload "editor").Trim()
            $expectedInspector = (Get-PropStr $payload "expected_inspector").Trim()
            if (-not $expectedInspector) {
                $expectedInspector = (Get-PropStr $payload "inspector").Trim()
            }
            $expectedRecordName = (Get-PropStr $payload "expected_record_name").Trim()
            if (-not $expectedRecordName) {
                $expectedRecordName = (Get-PropStr $payload "record_name").Trim()
            }
            $expectedTxtSha256 = (Get-PropStr $payload "expected_txt_sha256").Trim().ToLowerInvariant()
            $inspectDate = [DateTime]::ParseExact([string]$payload.inspect_date, "yyyy-MM-dd", [System.Globalization.CultureInfo]::InvariantCulture)

            if ($seqId -le 0 -or $qaNoVal -notmatch '^QA\d{8}$') {
                $tx.Rollback()
                Fail-Json -Code "INVALID_ARG" -Message "Action 'update_draft' requires valid seq_id and qa_no."
            }

            # 1. Re-check row under UPDLOCK, HOLDLOCK: must be unaudited AND un-warehoused
            $sqlCheckDraft = @'
SELECT 序号, 检验编号, 检验员, 检验记录, 审核, 已入库
FROM dbo.QA检验单 WITH (UPDLOCK, HOLDLOCK)
WHERE 序号 = @seq_id AND 检验编号 = @qa_no
'@
            $cmdChk = $conn.CreateCommand()
            $cmdChk.Transaction = $tx
            $cmdChk.CommandText = $sqlCheckDraft
            Add-SqlParam $cmdChk "@seq_id" ([System.Data.SqlDbType]::BigInt) $seqId | Out-Null
            Add-SqlParam $cmdChk "@qa_no" ([System.Data.SqlDbType]::NVarChar) $qaNoVal 32 | Out-Null

            $dbFound = $false
            $dbInspector = ""
            $dbRecordName = ""
            $dbAudited = 0
            $dbWarehoused = 0
            $chkReader = $cmdChk.ExecuteReader()
            try {
                if ($chkReader.Read()) {
                    $dbFound = $true
                    $dbInspector = if ($chkReader.IsDBNull(2)) { "" } else { ([string]$chkReader.GetValue(2)).Trim() }
                    $dbRecordName = if ($chkReader.IsDBNull(3)) { "" } else { ([string]$chkReader.GetValue(3)).Trim() }
                    $dbAudited = if ($chkReader.IsDBNull(4)) { 0 } else { [Convert]::ToInt32($chkReader.GetValue(4)) }
                    $dbWarehoused = if ($chkReader.IsDBNull(5)) { 0 } else { [Convert]::ToInt32($chkReader.GetValue(5)) }
                }
            } finally {
                $chkReader.Close()
            }

            if (-not $dbFound) {
                $tx.Rollback()
                Fail-Json -Code "QA_NOT_FOUND" -Message "QA record not found: $qaNoVal (seq_id=$seqId)"
            }
            if ($dbAudited -ne 0) {
                $tx.Rollback()
                Fail-Json -Code "ALREADY_AUDITED" -Message "QA record $qaNoVal is already audited and cannot be edited."
            }
            if ($dbWarehoused -ne 0) {
                $tx.Rollback()
                Fail-Json -Code "ALREADY_WAREHOUSED" -Message "QA record $qaNoVal is already warehoused and cannot be edited."
            }
            if ($dbInspector -ne $expectedInspector) {
                $tx.Rollback()
                Fail-Json -Code "TOCTOU_CONFLICT" -Message "Inspector changed since dry-run preview." -Details @{ expected = $expectedInspector; actual = $dbInspector }
            }
            if ($dbRecordName -ne $expectedRecordName) {
                $tx.Rollback()
                Fail-Json -Code "TOCTOU_CONFLICT" -Message "Record filename changed since dry-run preview." -Details @{ expected = $expectedRecordName; actual = $dbRecordName }
            }

            # 2. Parameterized UPDATE of whitelisted editable columns + KPI stats ONLY
            # NEVER touches 序号, 编号, 检验编号, 检验员, 录入日期, 检验记录, 月份, 审核, 审核人, 车间意见, 车间签字, 已入库, 入库签单, 签单日期
            $sqlDraftUpd = @'
UPDATE dbo.QA检验单
SET 订单号 = @order_no,
    整机名称 = @product_name,
    型号规格 = @model_spec,
    物料编码 = @item_no,
    周期码 = @cycle_code,
    销往国 = @dest_country,
    工作电压 = @voltage,
    检验日期 = @inspect_date,
    订单数 = @order_qty,
    送检数 = @inspected_qty,
    抽样数 = @sample_qty,
    抽样数轻 = @sample_qty_minor,
    合格数 = @pass_qty,
    不合格数 = @defect_qty,
    检验结果 = @result,
    不合格原因 = @defect_reason,
    备注 = @remark,
    致命缺陷 = @ac_cr,
    重缺陷 = @ac_maj,
    轻缺陷 = @ac_min,
    cr = @aql_cr,
    maj = @aql_maj,
    min = @aql_min,
    抽检 = @f_choujian,
    全检 = @f_quanjian,
    电性能 = @f_dian,
    附件 = @f_fujian,
    包装 = @f_baozhuang,
    总检验批 = @f_total_lot,
    总抽检批 = @f_sample_lot,
    整机抽检批 = @f_elec_sample,
    附件抽检批 = @f_acc_sample,
    包装抽检批 = @f_pkg_sample,
    总合格批 = @f_pass_lot,
    总批退批 = @f_rej_lot,
    整机合格批 = @f_elec_pass,
    整机批退批 = @f_elec_rej,
    附件合格批 = @f_acc_pass,
    附件批退批 = @f_acc_rej,
    包装合格批 = @f_pkg_pass,
    包装批退批 = @f_pkg_rej,
    总全检批 = @f_full_lot,
    全检合格批 = @f_full_pass,
    全检不合格批 = @f_full_fail,
    CR不合格 = @f_cr_fail,
    Maj不合格 = @f_maj_fail,
    Min不合格 = @f_min_fail,
    批退复检 = @f_recheck_flag,
    复检批 = @f_recheck_lot
WHERE 序号 = @seq_id
  AND 检验编号 = @qa_no
  AND ISNULL(审核, 0) = 0
  AND ISNULL(已入库, 0) = 0
'@
            $st = $payload.stats
            $cmdUpd = $conn.CreateCommand()
            $cmdUpd.Transaction = $tx
            $cmdUpd.CommandText = $sqlDraftUpd

            Add-SqlParam $cmdUpd "@seq_id" ([System.Data.SqlDbType]::BigInt) $seqId | Out-Null
            Add-SqlParam $cmdUpd "@qa_no" ([System.Data.SqlDbType]::NVarChar) $qaNoVal 32 | Out-Null
            Add-SqlParam $cmdUpd "@order_no" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.order_no) 64 | Out-Null
            Add-SqlParam $cmdUpd "@product_name" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.product_name) 100 | Out-Null
            Add-SqlParam $cmdUpd "@model_spec" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.model_spec) 100 | Out-Null
            Add-SqlParam $cmdUpd "@item_no" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.item_no) 64 | Out-Null
            Add-SqlParam $cmdUpd "@cycle_code" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.cycle_code) 40 | Out-Null
            Add-SqlParam $cmdUpd "@dest_country" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.dest_country) 60 | Out-Null
            Add-SqlParam $cmdUpd "@voltage" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.voltage) 40 | Out-Null
            Add-SqlParam $cmdUpd "@inspect_date" ([System.Data.SqlDbType]::DateTime) $inspectDate | Out-Null
            Add-SqlParam $cmdUpd "@order_qty" ([System.Data.SqlDbType]::Int) ([int]$payload.order_qty) | Out-Null
            Add-SqlParam $cmdUpd "@inspected_qty" ([System.Data.SqlDbType]::Int) ([int]$payload.inspected_qty) | Out-Null
            Add-SqlParam $cmdUpd "@sample_qty" ([System.Data.SqlDbType]::Int) ([int]$payload.sample_qty) | Out-Null
            Add-SqlParam $cmdUpd "@sample_qty_minor" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.sample_qty_minor) 20 | Out-Null
            Add-SqlParam $cmdUpd "@pass_qty" ([System.Data.SqlDbType]::Int) ([int]$payload.pass_qty) | Out-Null
            Add-SqlParam $cmdUpd "@defect_qty" ([System.Data.SqlDbType]::Int) ([int]$payload.defect_qty) | Out-Null
            Add-SqlParam $cmdUpd "@result" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.result) 20 | Out-Null
            Add-SqlParam $cmdUpd "@defect_reason" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.defect_reason) 200 | Out-Null
            Add-SqlParam $cmdUpd "@remark" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.remark) 200 | Out-Null
            Add-SqlParam $cmdUpd "@ac_cr" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.ac_cr) 20 | Out-Null
            Add-SqlParam $cmdUpd "@ac_maj" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.ac_maj) 20 | Out-Null
            Add-SqlParam $cmdUpd "@ac_min" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.ac_min) 20 | Out-Null
            Add-SqlParam $cmdUpd "@aql_cr" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.aql_cr) 20 | Out-Null
            Add-SqlParam $cmdUpd "@aql_maj" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.aql_maj) 20 | Out-Null
            Add-SqlParam $cmdUpd "@aql_min" ([System.Data.SqlDbType]::NVarChar) ([string]$payload.aql_min) 20 | Out-Null

            Add-SqlParam $cmdUpd "@f_choujian" ([System.Data.SqlDbType]::Int) ([int]$st.'抽检') | Out-Null
            Add-SqlParam $cmdUpd "@f_quanjian" ([System.Data.SqlDbType]::Int) ([int]$st.'全检') | Out-Null
            Add-SqlParam $cmdUpd "@f_dian" ([System.Data.SqlDbType]::Int) ([int]$st.'电性能') | Out-Null
            Add-SqlParam $cmdUpd "@f_fujian" ([System.Data.SqlDbType]::Int) ([int]$st.'附件') | Out-Null
            Add-SqlParam $cmdUpd "@f_baozhuang" ([System.Data.SqlDbType]::Int) ([int]$st.'包装') | Out-Null
            Add-SqlParam $cmdUpd "@f_total_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总检验批') | Out-Null
            Add-SqlParam $cmdUpd "@f_sample_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总抽检批') | Out-Null
            Add-SqlParam $cmdUpd "@f_elec_sample" ([System.Data.SqlDbType]::Int) ([int]$st.'整机抽检批') | Out-Null
            Add-SqlParam $cmdUpd "@f_acc_sample" ([System.Data.SqlDbType]::Int) ([int]$st.'附件抽检批') | Out-Null
            Add-SqlParam $cmdUpd "@f_pkg_sample" ([System.Data.SqlDbType]::Int) ([int]$st.'包装抽检批') | Out-Null
            Add-SqlParam $cmdUpd "@f_pass_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总合格批') | Out-Null
            Add-SqlParam $cmdUpd "@f_rej_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总批退批') | Out-Null
            Add-SqlParam $cmdUpd "@f_elec_pass" ([System.Data.SqlDbType]::Int) ([int]$st.'整机合格批') | Out-Null
            Add-SqlParam $cmdUpd "@f_elec_rej" ([System.Data.SqlDbType]::Int) ([int]$st.'整机批退批') | Out-Null
            Add-SqlParam $cmdUpd "@f_acc_pass" ([System.Data.SqlDbType]::Int) ([int]$st.'附件合格批') | Out-Null
            Add-SqlParam $cmdUpd "@f_acc_rej" ([System.Data.SqlDbType]::Int) ([int]$st.'附件批退批') | Out-Null
            Add-SqlParam $cmdUpd "@f_pkg_pass" ([System.Data.SqlDbType]::Int) ([int]$st.'包装合格批') | Out-Null
            Add-SqlParam $cmdUpd "@f_pkg_rej" ([System.Data.SqlDbType]::Int) ([int]$st.'包装批退批') | Out-Null
            Add-SqlParam $cmdUpd "@f_full_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'总全检批') | Out-Null
            Add-SqlParam $cmdUpd "@f_full_pass" ([System.Data.SqlDbType]::Int) ([int]$st.'全检合格批') | Out-Null
            Add-SqlParam $cmdUpd "@f_full_fail" ([System.Data.SqlDbType]::Int) ([int]$st.'全检不合格批') | Out-Null
            Add-SqlParam $cmdUpd "@f_cr_fail" ([System.Data.SqlDbType]::Int) ([int]$st.'CR不合格') | Out-Null
            Add-SqlParam $cmdUpd "@f_maj_fail" ([System.Data.SqlDbType]::Int) ([int]$st.'Maj不合格') | Out-Null
            Add-SqlParam $cmdUpd "@f_min_fail" ([System.Data.SqlDbType]::Int) ([int]$st.'Min不合格') | Out-Null
            Add-SqlParam $cmdUpd "@f_recheck_flag" ([System.Data.SqlDbType]::Int) ([int]$st.'批退复检') | Out-Null
            Add-SqlParam $cmdUpd "@f_recheck_lot" ([System.Data.SqlDbType]::Int) ([int]$st.'复检批') | Out-Null

            $rowsAffected = $cmdUpd.ExecuteNonQuery()
            if ($rowsAffected -ne 1) {
                throw "Expected 1 row updated for QA update_draft ($qaNoVal), got $rowsAffected."
            }

            $recFile = if ($dbRecordName.EndsWith(".txt", [System.StringComparison]::OrdinalIgnoreCase)) { $dbRecordName } else { $dbRecordName + ".txt" }
            $targetTxtPath = if ($dbRecordName) { Join-Path $TxtDir $recFile } else { "" }
            $txtExists = if ($targetTxtPath) { Test-Path -LiteralPath $targetTxtPath } else { $false }

            # 3. Dry-run vs Commit
            if (-not $Commit) {
                $tx.Rollback()
                Emit-JsonResult @{
                    ok            = $true
                    action        = "update_draft"
                    mode          = "dry_run"
                    rolled_back   = $true
                    seq_id        = $seqId
                    qa_no         = $qaNoVal
                    inspector     = $dbInspector
                    editor        = $editorVal
                    record_name   = $dbRecordName
                    txt_path      = $targetTxtPath
                    txt_exists    = $txtExists
                    rows_affected = $rowsAffected
                }
                exit 0
            }

            if (-not $targetTxtPath -or -not $txtExists) {
                throw "Target QA .txt not found for update_draft: $targetTxtPath"
            }

            $lines = [string[]]@($payload.txt_lines | ForEach-Object { [string]$_ })
            if ($lines.Count -lt 25) {
                throw "Invalid updated txt_lines count ($($lines.Count) < 25)."
            }
            $lines[0] = $qaNoVal

            $gb18030 = Get-Gb18030Encoding
            $txtContent = ($lines -join "`r`n") + "`r`n"
            $txtBytes = $gb18030.GetBytes($txtContent)
            if ($txtBytes.Length -le 0) {
                throw "Encoded updated QA .txt payload is empty."
            }

            $origTxtBytes = [System.IO.File]::ReadAllBytes($targetTxtPath)
            $actualTxtSha256 = Get-BytesSha256Hex -Bytes $origTxtBytes
            if ((-not $expectedTxtSha256) -or ($actualTxtSha256 -ne $expectedTxtSha256)) {
                $tx.Rollback()
                Fail-Json -Code "TOCTOU_CONFLICT" -Message "Target QA .txt changed since dry-run preview." -Details @{ expected_sha256 = $expectedTxtSha256; actual_sha256 = $actualTxtSha256 }
            }

            $randSuffix = [Guid]::NewGuid().ToString("N").Substring(0, 8)
            $tmpPath = Join-Path $TxtDir ($dbRecordName + "." + $randSuffix + ".tmp")
            $txtTouchAttempted = $true
            Replace-TxtFileAtomic -TmpPath $tmpPath -TargetPath $targetTxtPath -Bytes $txtBytes

            $tx.Commit()
            $committed = $true

            # Append JSONL audit log (best-effort after commit)
            $auditLogWritten = $false
            try {
                $auditDir = Split-Path -Parent $AuditLog
                if ($auditDir -and -not (Test-Path -LiteralPath $auditDir)) {
                    New-Item -ItemType Directory -Path $auditDir -Force | Out-Null
                }
                $callerObj = if ($payload.PSObject.Properties.Name -contains "caller") { $payload.caller } else { $null }
                $changedFieldsVal = if ($payload.PSObject.Properties.Name -contains "changed_fields" -and $null -ne $payload.changed_fields) { @($payload.changed_fields) } else { @() }
                $auditEntry = [ordered]@{
                    ts             = (Get-Date).ToString("o")
                    action         = "update_draft"
                    mode           = "commit"
                    seq_id         = $seqId
                    qa_no          = $qaNoVal
                    record_name    = $dbRecordName
                    inspector      = $dbInspector
                    editor         = $editorVal
                    changed_fields = $changedFieldsVal
                    principal      = Get-PropStr $callerObj "principal"
                    contact_id     = Get-PropStr $callerObj "contact_id"
                    txt_path       = $targetTxtPath
                    txt_bytes      = $txtBytes.Length
                    txt_lines      = $lines.Count
                    note           = $Note.Trim()
                }
                $auditLine = ($auditEntry | ConvertTo-Json -Depth 4 -Compress) + "`n"
                [System.IO.File]::AppendAllText($AuditLog, $auditLine, $Utf8NoBom)
                $auditLogWritten = $true
            } catch {}

            Emit-JsonResult @{
                ok                = $true
                action            = "update_draft"
                mode              = "commit"
                seq_id            = $seqId
                qa_no             = $qaNoVal
                inspector         = $dbInspector
                editor            = $editorVal
                record_name       = $dbRecordName
                txt_path          = $targetTxtPath
                txt_bytes         = $txtBytes.Length
                txt_lines         = $lines.Count
                rows_affected     = $rowsAffected
                audit_log         = $AuditLog
                audit_log_written = $auditLogWritten
                deadlock_retries  = ($attempt - 1)
            }
            exit 0
        } catch {
            $caughtErr = $_
            $errMsg = $caughtErr.Exception.Message
            $failDetails = @{
                attempts         = $attempt
                deadlock_retries = ($attempt - 1)
            }
            if (-not $committed -and $null -ne $tx -and $null -ne $tx.Connection) {
                try {
                    $tx.Rollback()
                } catch {
                    $failDetails["tx_rollback_failed"] = $true
                    $failDetails["tx_rollback_error"] = $_.Exception.Message
                }
            }
            if ($txtTouchAttempted -and -not $committed -and $null -ne $origTxtBytes) {
                try {
                    $restoreRes = Restore-TxtFileBytes -TargetPath $targetTxtPath -OrigBytes $origTxtBytes
                    if (-not $restoreRes.ok) {
                        $failDetails["txt_restore_failed"] = $true
                        $failDetails["txt_restore_error"] = $restoreRes.error
                    }
                } catch {
                    $failDetails["txt_restore_failed"] = $true
                    $failDetails["txt_restore_error"] = $_.Exception.Message
                }
            }
            if ($tmpPath) {
                try {
                    if (Test-Path -LiteralPath $tmpPath) {
                        Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
                    }
                } catch {}
            }
            if (-not $committed -and -not $failDetails.ContainsKey("txt_restore_failed") -and $attempt -lt $maxDeadlockAttempts -and (Test-SqlDeadlockException $caughtErr)) {
                $shouldRetry = $true
            } else {
                Fail-Json -Code "QMS_UPDATE_DRAFT_FAILED" -Message $errMsg -Details $failDetails
            }
        } finally {
            if ($null -ne $tx) { try { $tx.Dispose() } catch {} }
            if ($null -ne $conn) { try { $conn.Close(); $conn.Dispose() } catch {} }
            $conn = $null
        }
        if ($shouldRetry) {
            Start-Sleep -Milliseconds ($retryDelaysMs[$attempt - 1] + (Get-Random -Minimum 0 -Maximum 151))
        }
        }
    }
} catch {
    Fail-Json -Code "QMS_EXEC_ERROR" -Message $_.Exception.Message
} finally {
    if ($null -ne $conn) {
        try { $conn.Close() } catch {}
        try { $conn.Dispose() } catch {}
    }
}
