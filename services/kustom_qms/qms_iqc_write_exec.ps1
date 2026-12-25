#requires -Version 5.1
<#
  qms_iqc_write_exec.ps1 - Parameterized, audited IQC draft writer for NUVOSQL (审核=0).
  Strictly separated from read-only qms_exec.ps1.
  - Default mode: DRY-RUN (BEGIN TRAN -> compute seq/batch -> INSERT -> echo -> ROLLBACK, no TXT written).
  - Commit mode (-Commit): requires -Note; inside BEGIN TRAN computes seq/batch, writes TXT atomically to
    \\ZLGL\N-质量管理\数据保存\<检验记录>.txt (or -TxtDir override for unit tests), verifies exists & non-empty,
    then commits SQL transaction and appends audit log.
  - Never sets 审核=1; never executes arbitrary SQL; all values bound via SqlParameter.
#>
param(
  [Parameter(Mandatory = $true)][string]$InputJson,
  [Parameter(Mandatory = $true)][string]$OutJson,
  [switch]$Commit,
  [string]$Note = '',
  [string]$TxtDir = '\\ZLGL\N-质量管理\数据保存',
  [string]$Config
)

$ErrorActionPreference = 'Stop'
if (-not $Config) {
  if ($env:NUVO_QMS_DB_CONFIG) { $Config = $env:NUVO_QMS_DB_CONFIG }
  elseif ($env:NUVO_QMS_ROOT) { $Config = Join-Path $env:NUVO_QMS_ROOT 'qms-db.json' }
  else { $Config = Join-Path $PSScriptRoot 'qms-db.json' }
}
$AuditLog = Join-Path $PSScriptRoot 'qmsquery\_logs\write-audit.jsonl'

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

function Get-NuvoConnString {
  if (-not (Test-Path $Config)) { throw "missing config: $Config" }
  $c = [IO.File]::ReadAllText($Config, [Text.Encoding]::UTF8) | ConvertFrom-Json
  $sec = ConvertTo-SecureString $c.pwd_secure
  $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
  try { $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
  return "Server=$($c.server);Database=NUVOSQL;User ID=$($c.user);Password=$plain;Connect Timeout=10;Encrypt=False;TrustServerCertificate=True;Application Name=qms-iqc-write"
}

function Add-Param {
  param($Cmd, [string]$Name, [System.Data.SqlDbType]$Type, $Value, [int]$Size = 0)
  $p = $Cmd.Parameters.Add($Name, $Type)
  if ($Size -gt 0) { $p.Size = $Size }
  if ($null -eq $Value) { $p.Value = [DBNull]::Value } else { $p.Value = $Value }
}

if ($Commit -and [string]::IsNullOrWhiteSpace($Note)) {
  throw 'Commit mode requires non-empty -Note describing inspector confirmation'
}

$req = [IO.File]::ReadAllText($InputJson, [Text.Encoding]::UTF8) | ConvertFrom-Json

# Strict server-side validation
$itemId       = [int]$req.item_id
$deliveryNo   = [int]$req.delivery_no
$shipDateStr  = [string]$req.ship_date
$poNo         = [string]$req.po_no
$qty          = [int]$req.qty
$sampleQty    = [decimal]$req.sample_qty
$defectQty    = [decimal]$req.defect_qty
$result       = [string]$req.result
$rohsResult   = [string]$req.rohs_result
$defectDesc   = [string]$req.defect_desc
$inspector    = [string]$req.inspector
$inspectorNum = [int]$req.inspector_num
$level        = if ([string]::IsNullOrWhiteSpace([string]$req.level)) { '普通' } else { [string]$req.level }
$allowDup     = [bool]$req.allow_dup
$supplierOverride = if ($null -ne $req.supplier_override) { (([string]$req.supplier_override).Replace("`r", '').Replace("`n", '')).Trim() } else { '' }
$allowSupplierOverride = ($req.allow_supplier_override -is [bool]) -and $req.allow_supplier_override
$txtLines     = @($req.txt_lines)

if ($itemId -le 0) { throw 'invalid item_id' }
if ($deliveryNo -le 0) { throw 'invalid delivery_no (must be positive int)' }
if ($shipDateStr -notmatch '^\d{4}-\d{2}-\d{2}$') { throw 'invalid ship_date (expect YYYY-MM-DD)' }
if ($qty -le 0) { throw 'invalid qty (must be > 0)' }
if ($result -notin @('合格', '不合格')) { throw "invalid result: $result (must be 合格 or 不合格)" }
if ($inspectorNum -le 0) { throw "invalid inspector_num: $inspectorNum" }
# Validate inspector against qms-iqc-pilot.json (no hardcoded names/numbers)
$pilotPath = if ($env:NUVO_QMS_IQC_PILOT_FILE) {
  $env:NUVO_QMS_IQC_PILOT_FILE
} elseif ($env:NUVO_QMS_ROOT) {
  Join-Path $env:NUVO_QMS_ROOT 'qms-iqc-pilot.json'
} else {
  Join-Path $PSScriptRoot 'qms-iqc-pilot.json'
}
if (-not (Test-Path -LiteralPath $pilotPath)) {
  throw "pilot inspector config not found: $pilotPath"
}
$pilotCfg = [IO.File]::ReadAllText($pilotPath, [Text.Encoding]::UTF8) | ConvertFrom-Json
if ($null -eq $pilotCfg -or $null -eq $pilotCfg.pilot_inspectors) {
  throw "invalid pilot inspector config (missing pilot_inspectors): $pilotPath"
}
$pilotMatched = $false
foreach ($prop in $pilotCfg.pilot_inspectors.PSObject.Properties) {
  $entry = $prop.Value
  if ($null -eq $entry) { continue }
  $entryName = [string]$entry.qms_name
  $entryNum = 0
  try { $entryNum = [int]$entry.inspector_num } catch { $entryNum = 0 }
  if ($entryName -eq $inspector -and $entryNum -eq $inspectorNum) {
    $pilotMatched = $true
    break
  }
}
if (-not $pilotMatched) {
  throw "inspector ($inspector, #$inspectorNum) not in pilot allowlist ($pilotPath)"
}
if ($result -eq '不合格' -and [string]::IsNullOrWhiteSpace($defectDesc)) { throw '不合格 record requires non-empty defect_desc' }
if ($result -eq '不合格' -and $defectQty -le 0) { throw '不合格 record requires defect_qty > 0' }
if ($result -eq '合格' -and $defectQty -ne 0) { throw '合格 record in pilot requires defect_qty == 0' }
if ($defectQty -lt 0 -or $defectQty -gt $qty) { throw "defect_qty ($defectQty) out of range 0..$qty" }
if ($sampleQty -le 0 -or $sampleQty -gt $qty) { throw "sample_qty ($sampleQty) out of range 1..$qty" }
if ($txtLines.Count -ne 155) { throw "txt_lines must have exactly 155 lines (got $($txtLines.Count))" }
for ($i = 0; $i -lt $txtLines.Count; $i++) {
  $ln = [string]$txtLines[$i]
  if ($ln -match "[\r\n\0]") { throw "txt_lines[$i] contains forbidden CR/LF/NUL character" }
}

$passQty = if ($result -eq '合格') { $qty } else { 0 }
$failQty = if ($result -eq '合格') { 0 } else { $qty }
$zhFailQty = if ($result -eq '合格') { 0 } else { [int]$defectQty }
$zhPassQty = $qty - $zhFailQty
if (($zhPassQty + $zhFailQty) -ne $qty) {
  throw "Invariant violation: zhPassQty($zhPassQty) + zhFailQty($zhFailQty) != qty($qty)"
}

$connStr = Get-NuvoConnString
$maxDeadlockAttempts = 4
$retryDelaysMs = @(200, 500, 1100)
for ($attempt = 1; $attempt -le $maxDeadlockAttempts; $attempt++) {
$conn = New-Object System.Data.SqlClient.SqlConnection $connStr
$tx = $null
$writtenTxtPath = $null
$tmpPath = $null
$committed = $false
$shouldRetry = $false

try {
  $conn.Open()
  $tx = $conn.BeginTransaction([System.Data.IsolationLevel]::Serializable)
  # 1. Verify item exists in 商品表 and is active (停用 = 0)
  $cmdItem = $conn.CreateCommand()
  $cmdItem.Transaction = $tx
  $cmdItem.CommandText = "SELECT TOP 1 供应商ID, ISNULL(物料编码, N'') AS sku, ISNULL(物料名称, N'') AS item_name, ISNULL(型号规格, N'') AS spec, ISNULL(供应商编号, N'') AS supplier_code, ISNULL(供应商名称, N'') AS supplier, ISNULL(简拼, N'') AS jp, ISNULL(分类, N'') AS category, CAST(ISNULL(停用, 0) AS int) AS 停用 FROM NUVOSQL.dbo.商品表 WHERE 供应商ID = @id"
  Add-Param $cmdItem '@id' ([System.Data.SqlDbType]::Int) $itemId
  $rItem = $cmdItem.ExecuteReader()
  if (-not $rItem.Read()) {
    $rItem.Close()
    throw "item_id=$itemId not found in NUVOSQL.dbo.商品表"
  }
  $sku      = ([string]$rItem['sku']).Trim()
  $itemName = ([string]$rItem['item_name']).Trim()
  $spec     = ([string]$rItem['spec']).Trim()
  $supCode  = (([string]$rItem['supplier_code']).Replace("`r", '').Replace("`n", '')).Trim()
  $supplier = (([string]$rItem['supplier']).Replace("`r", '').Replace("`n", '')).Trim()
  $jp       = ([string]$rItem['jp']).Trim().ToLowerInvariant()
  $category = ([string]$rItem['category']).Trim()
  $disabled = ([int]$rItem['停用'] -ne 0)
  $rItem.Close()
  if ($disabled) { throw "item_id=$itemId ($sku) is disabled (停用=1) in 商品表" }
  if ([string]::IsNullOrWhiteSpace($sku)) { throw "item_id=$itemId has empty 物料编码" }
  $origSupplier = $supplier
  $supplierSource = 'item_master'
  if ([string]::IsNullOrWhiteSpace($supplier) -and -not [string]::IsNullOrWhiteSpace($jp)) {
    $cmdJp = $conn.CreateCommand()
    $cmdJp.Transaction = $tx
    $cmdJp.CommandText = "SELECT DISTINCT LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(供应商名称,N''),CHAR(13),N''),CHAR(10),N''))) AS sup_name FROM NUVOSQL.dbo.供应商表 WHERE ISNULL(停用, 0) = 0 AND LOWER(LTRIM(RTRIM(ISNULL(简拼,N'')))) = @jp"
    Add-Param $cmdJp '@jp' ([System.Data.SqlDbType]::NVarChar) $jp 100
    $rJp = $cmdJp.ExecuteReader()
    $jpNames = New-Object System.Collections.Generic.List[string]
    while ($rJp.Read()) {
      $nm = (([string]$rJp['sup_name']).Replace("`r", '').Replace("`n", '')).Trim()
      if (-not [string]::IsNullOrWhiteSpace($nm) -and -not $jpNames.Contains($nm)) {
        [void]$jpNames.Add($nm)
      }
    }
    $rJp.Close()
    if ($jpNames.Count -eq 1) {
      $supplier = $jpNames[0]
      $supplierSource = 'item_jp'
    }
  }
  if ($allowSupplierOverride) {
    if ([string]::IsNullOrWhiteSpace($supplierOverride)) {
      throw "allow_supplier_override requires non-empty supplier_override"
    }
    if ($supplierOverride.Length -gt 50) {
      throw "supplier_override exceeds max length 50"
    }
    $cmdOvCross = $conn.CreateCommand()
    $cmdOvCross.Transaction = $tx
    $cmdOvCross.CommandText = "SELECT DISTINCT LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(供应商名称,N''),CHAR(13),N''),CHAR(10),N''))) AS sup_name, LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(供应商编号,N''),CHAR(13),N''),CHAR(10),N''))) AS sup_code, CAST(ISNULL(停用, 0) AS int) AS disabled FROM NUVOSQL.dbo.供应商表 WHERE LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(供应商名称,N''),CHAR(13),N''),CHAR(10),N''))) = @supOv"
    Add-Param $cmdOvCross '@supOv' ([System.Data.SqlDbType]::NVarChar) $supplierOverride 50
    $rOvCross = $cmdOvCross.ExecuteReader()
    $ovCrossTotal = 0
    $ovCrossNames = New-Object System.Collections.Generic.List[string]
    $ovCrossCodes = New-Object System.Collections.Generic.List[string]
    while ($rOvCross.Read()) {
      $ovCrossTotal++
      if ([int]$rOvCross['disabled'] -ne 0) { continue }
      $nm = (([string]$rOvCross['sup_name']).Replace("`r", '').Replace("`n", '')).Trim()
      if (-not [string]::IsNullOrWhiteSpace($nm) -and -not $ovCrossNames.Contains($nm)) {
        [void]$ovCrossNames.Add($nm)
      }
      $cd = (([string]$rOvCross['sup_code']).Replace("`r", '').Replace("`n", '')).Trim()
      if (-not [string]::IsNullOrWhiteSpace($cd) -and -not $ovCrossCodes.Contains($cd)) {
        [void]$ovCrossCodes.Add($cd)
      }
    }
    $rOvCross.Close()
    if ($ovCrossTotal -eq 0) {
      throw "supplier_override ($supplierOverride) not found in NUVOSQL.dbo.供应商表"
    }
    if ($ovCrossNames.Count -eq 0) {
      throw "supplier_override ($supplierOverride) is disabled in NUVOSQL.dbo.供应商表"
    }
    if ($ovCrossNames.Count -gt 1 -or $ovCrossCodes.Count -gt 1) {
      throw "supplier_override ($supplierOverride) ambiguous in NUVOSQL.dbo.供应商表"
    }
    $supplier = $ovCrossNames[0]
    $supplierSource = 'supplier_override_cross_sku'
    $txtLines[6] = $supplier
  } elseif (-not [string]::IsNullOrWhiteSpace($supplier)) {
    if (-not [string]::IsNullOrWhiteSpace($supplierOverride) -and $supplierOverride -ne $supplier) {
      throw "supplier_override ($supplierOverride) conflicts with 商品表 supplier ($supplier)"
    }
  } elseif (-not [string]::IsNullOrWhiteSpace($supplierOverride)) {
    if ($supplierOverride.Length -gt 200) {
      throw "supplier_override exceeds max length 200"
    }
    $cmdOv = $conn.CreateCommand()
    $cmdOv.Transaction = $tx
    $cmdOv.CommandText = "SELECT DISTINCT LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(供应商名称,N''),CHAR(13),N''),CHAR(10),N''))) AS sup_name, LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(供应商编号,N''),CHAR(13),N''),CHAR(10),N''))) AS sup_code FROM NUVOSQL.dbo.供应商表 WHERE ISNULL(停用, 0) = 0 AND LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(供应商名称,N''),CHAR(13),N''),CHAR(10),N''))) = @supOv"
    Add-Param $cmdOv '@supOv' ([System.Data.SqlDbType]::NVarChar) $supplierOverride 200
    $rOv = $cmdOv.ExecuteReader()
    $ovNames = New-Object System.Collections.Generic.List[string]
    $ovCodes = New-Object System.Collections.Generic.List[string]
    while ($rOv.Read()) {
      $nm = (([string]$rOv['sup_name']).Replace("`r", '').Replace("`n", '')).Trim()
      if (-not [string]::IsNullOrWhiteSpace($nm) -and -not $ovNames.Contains($nm)) {
        [void]$ovNames.Add($nm)
      }
      $cd = (([string]$rOv['sup_code']).Replace("`r", '').Replace("`n", '')).Trim()
      if (-not [string]::IsNullOrWhiteSpace($cd) -and -not $ovCodes.Contains($cd)) {
        [void]$ovCodes.Add($cd)
      }
    }
    $rOv.Close()
    if ($ovNames.Count -eq 0) {
      throw "supplier_override ($supplierOverride) not found in NUVOSQL.dbo.供应商表"
    }
    if ($ovNames.Count -gt 1) {
      throw "supplier_override ($supplierOverride) ambiguous in NUVOSQL.dbo.供应商表"
    }
    if (-not [string]::IsNullOrWhiteSpace($supCode) -and $ovCodes.Count -gt 0 -and -not $ovCodes.Contains($supCode)) {
      throw "supplier_override ($supplierOverride) conflicts with 商品表 供应商编号 ($supCode)"
    }
    $supplier = $ovNames[0]
    $supplierSource = 'supplier_override'
  }
  if ([string]::IsNullOrWhiteSpace($supplier)) {
    throw "item_id=$itemId has empty 供应商名称 and cannot resolve uniquely via 简拼"
  }

  # Truncate nvarchar(50) fields safely to match NUVOSQL.dbo.检验单 schema
  $sku50      = if ($sku.Length -gt 50) { $sku.Substring(0, 50) } else { $sku }
  $itemName50 = if ($itemName.Length -gt 50) { $itemName.Substring(0, 50) } else { $itemName }
  $spec50     = if ($spec.Length -gt 50) { $spec.Substring(0, 50) } else { $spec }
  $supplier50 = if ($supplier.Length -gt 50) { $supplier.Substring(0, 50) } else { $supplier }
  $poNo50     = if ($poNo.Length -gt 50) { $poNo.Substring(0, 50) } else { $poNo }

  # 2. Duplicate guard: same 送货单号 + 物料编码 + 订单号 + 数量 within 7 days
  if (-not $allowDup) {
    $cmdDup = $conn.CreateCommand()
    $cmdDup.Transaction = $tx
    $cmdDup.CommandText = "SELECT TOP 1 id, 检验记录 FROM NUVOSQL.dbo.检验单 WHERE 送货单号 = @dn AND 物料编码 = @sku AND ISNULL(订单号, N'') = @po AND 数量 = @qty AND 送货日期 >= DATEADD(day, -7, CAST(@dt AS datetime))"
    Add-Param $cmdDup '@dn'  ([System.Data.SqlDbType]::Int) $deliveryNo
    Add-Param $cmdDup '@sku' ([System.Data.SqlDbType]::NVarChar) $sku50 50
    Add-Param $cmdDup '@po'  ([System.Data.SqlDbType]::NVarChar) $poNo50 50
    Add-Param $cmdDup '@qty' ([System.Data.SqlDbType]::Decimal) ([decimal]$qty)
    Add-Param $cmdDup '@dt'  ([System.Data.SqlDbType]::NVarChar) $shipDateStr 20
    $rDup = $cmdDup.ExecuteReader()
    if ($rDup.Read()) {
      $dupId = $rDup['id']
      $dupKey = [string]$rDup['检验记录']
      $rDup.Close()
      throw "duplicate inspection blocked: 送货单号=$deliveryNo + 物料编码=$sku50 + 订单号=$poNo50 + 数量=$qty already exists (id=$dupId, 检验记录=$dupKey)"
    }
    $rDup.Close()
  }

  # 3. Compute daily seq 送货序号 (exact match to 木箱.frm Sub JYD: YYMMDD + 3-digit seq + '.' + inspector_num)
  $yymmdd = $shipDateStr.Substring(2, 2) + $shipDateStr.Substring(5, 2) + $shipDateStr.Substring(8, 2)
  $cmdSeq = $conn.CreateCommand()
  $cmdSeq.Transaction = $tx
  $cmdSeq.CommandText = "SELECT 送货序号 FROM NUVOSQL.dbo.检验单 WITH (UPDLOCK, HOLDLOCK) WHERE 检验人员 = @ins AND 送货日期 = CAST(@dt AS datetime)"
  Add-Param $cmdSeq '@ins' ([System.Data.SqlDbType]::NVarChar) $inspector 50
  Add-Param $cmdSeq '@dt'  ([System.Data.SqlDbType]::NVarChar) $shipDateStr 20
  $rSeq = $cmdSeq.ExecuteReader()
  $maxSeqNum = 0
  while ($rSeq.Read()) {
    $s = ([string]$rSeq['送货序号']).Trim()
    if ($s -match "^$([regex]::Escape($yymmdd))(\d{3})\.\d+$") {
      $n = [int]$Matches[1]
      if ($n -gt $maxSeqNum) { $maxSeqNum = $n }
    }
  }
  $rSeq.Close()
  $nextSeq = $maxSeqNum + 1
  if ($nextSeq -gt 999) { throw "daily sequence overflow (>999) for $inspector on $shipDateStr" }
  $seqNo = "{0}{1:D3}.{2}" -f $yymmdd, $nextSeq, $inspectorNum

  # 4. Compute 厂家批次 (exact match to 木箱.frm Sub cjcs: MAX(厂家批次)+1 per 供应商名)
  $cmdBatch = $conn.CreateCommand()
  $cmdBatch.Transaction = $tx
  $cmdBatch.CommandText = "SELECT ISNULL(MAX(厂家批次), 0) FROM NUVOSQL.dbo.检验单 WHERE 供应商名 = @sup"
  Add-Param $cmdBatch '@sup' ([System.Data.SqlDbType]::NVarChar) $supplier50 50
  $batchNo = ([int]$cmdBatch.ExecuteScalar()) + 1

  # 5. Compute Label16 & 检验记录 (exact match to 木箱.frm L5975: Replace('*', '×'))
  $label16 = $sku50.Replace('*', '×').Replace('/', '_').Replace('\', '_').Replace(':', '_')
  $recordKey = "$seqNo-$label16"

  # Inject live computed seqNo into txtLines[3] (Line 4 in 1-based, s(3) = 检验员编号/送货序号)
  $txtLines[3] = $seqNo

  # 6. INSERT INTO NUVOSQL.dbo.检验单 (审核 = 0, 检验 = '0', 版本 = 'B')
  $monthYm = $shipDateStr.Substring(0, 7)
  $cmdIns1 = $conn.CreateCommand()
  $cmdIns1.Transaction = $tx
  $cmdIns1.CommandText = @"
INSERT INTO NUVOSQL.dbo.检验单 (
  送货序号, 送货单号, 送货日期, 月份, 级别, 数量, 物料编码, 型号规格, 供应商名, 订单号, 物料名,
  检验人员, 厂家批次, 物料名称, 合格数, 检验结果, 不合格数, RoHS结论, 不合格内容,
  检验记录, 版本, 审核, 检验, 抽检数, 缺陷数
) VALUES (
  @seqNo, @deliveryNo, CAST(@shipDate AS datetime), @monthYm, @level, @qty, @sku, @spec, @supplier, @poNo, @itemName,
  @inspector, @batchNo, @itemId, @passQty, @result, @failQty, @rohsResult, @defectDesc,
  @recordKey, N'B', 0, N'0', @sampleQty, @defectQty
);
SELECT CAST(SCOPE_IDENTITY() AS int);
"@
  Add-Param $cmdIns1 '@seqNo'      ([System.Data.SqlDbType]::NVarChar) $seqNo 50
  Add-Param $cmdIns1 '@deliveryNo' ([System.Data.SqlDbType]::Int)      $deliveryNo
  Add-Param $cmdIns1 '@shipDate'   ([System.Data.SqlDbType]::NVarChar) $shipDateStr 20
  Add-Param $cmdIns1 '@monthYm'    ([System.Data.SqlDbType]::NVarChar) $monthYm 20
  Add-Param $cmdIns1 '@level'      ([System.Data.SqlDbType]::NVarChar) $level 50
  Add-Param $cmdIns1 '@qty'        ([System.Data.SqlDbType]::Decimal)  ([decimal]$qty)
  Add-Param $cmdIns1 '@sku'        ([System.Data.SqlDbType]::NVarChar) $sku50 50
  Add-Param $cmdIns1 '@spec'       ([System.Data.SqlDbType]::NVarChar) $spec50 50
  Add-Param $cmdIns1 '@supplier'   ([System.Data.SqlDbType]::NVarChar) $supplier50 50
  Add-Param $cmdIns1 '@poNo'       ([System.Data.SqlDbType]::NVarChar) $poNo50 50
  Add-Param $cmdIns1 '@itemName'   ([System.Data.SqlDbType]::NVarChar) $itemName50 50
  Add-Param $cmdIns1 '@inspector'  ([System.Data.SqlDbType]::NVarChar) $inspector 50
  Add-Param $cmdIns1 '@batchNo'    ([System.Data.SqlDbType]::Int)      $batchNo
  Add-Param $cmdIns1 '@itemId'     ([System.Data.SqlDbType]::Int)      $itemId
  Add-Param $cmdIns1 '@passQty'    ([System.Data.SqlDbType]::Decimal)  ([decimal]$passQty)
  Add-Param $cmdIns1 '@result'     ([System.Data.SqlDbType]::NVarChar) $result 50
  Add-Param $cmdIns1 '@failQty'    ([System.Data.SqlDbType]::Decimal)  ([decimal]$failQty)
  Add-Param $cmdIns1 '@rohsResult' ([System.Data.SqlDbType]::NVarChar) $rohsResult 50
  Add-Param $cmdIns1 '@defectDesc' ([System.Data.SqlDbType]::NVarChar) $defectDesc 2000
  Add-Param $cmdIns1 '@recordKey'  ([System.Data.SqlDbType]::NVarChar) $recordKey 255
  Add-Param $cmdIns1 '@sampleQty'  ([System.Data.SqlDbType]::Decimal)  $sampleQty
  Add-Param $cmdIns1 '@defectQty'  ([System.Data.SqlDbType]::Decimal)  $defectQty
  $jydId = [int]$cmdIns1.ExecuteScalar()

  # 7. INSERT INTO NUVOSQL.dbo.综合评定记录
  $cmdIns2 = $conn.CreateCommand()
  $cmdIns2.Transaction = $tx
  $cmdIns2.CommandText = @"
INSERT INTO NUVOSQL.dbo.综合评定记录 (
  单据号, 日期, 数量, 物料编码, 型号规格, 供应商名, 物料名, 合格数, 不合格数, 检验记录
) VALUES (
  @dnStr, CAST(@shipDate AS datetime), @qty, @sku, @spec, @supplier, @itemName, @zhPassQty, @zhFailQty, @recordKey
);
SELECT CAST(SCOPE_IDENTITY() AS int);
"@
  Add-Param $cmdIns2 '@dnStr'     ([System.Data.SqlDbType]::NVarChar) ([string]$deliveryNo) 50
  Add-Param $cmdIns2 '@shipDate'  ([System.Data.SqlDbType]::NVarChar) $shipDateStr 20
  Add-Param $cmdIns2 '@qty'       ([System.Data.SqlDbType]::Int)      $qty
  Add-Param $cmdIns2 '@sku'       ([System.Data.SqlDbType]::NVarChar) $sku50 50
  Add-Param $cmdIns2 '@spec'      ([System.Data.SqlDbType]::NVarChar) $spec 255
  Add-Param $cmdIns2 '@supplier'  ([System.Data.SqlDbType]::NVarChar) $supplier 255
  Add-Param $cmdIns2 '@itemName'  ([System.Data.SqlDbType]::NVarChar) $itemName 255
  Add-Param $cmdIns2 '@zhPassQty' ([System.Data.SqlDbType]::Int)      $zhPassQty
  Add-Param $cmdIns2 '@zhFailQty' ([System.Data.SqlDbType]::Int)      $zhFailQty
  Add-Param $cmdIns2 '@recordKey' ([System.Data.SqlDbType]::NVarChar) $recordKey 255
  $zhId = [int]$cmdIns2.ExecuteScalar()

  $txtPath = Join-Path $TxtDir ($recordKey + '.txt')
  $txtContent = ($txtLines -join "`r`n") + "`r`n"
  $gbk = [Text.Encoding]::GetEncoding(936)
  $txtBytes = $gbk.GetBytes($txtContent)

  if ($Commit) {
    if (-not (Test-Path -LiteralPath $TxtDir)) {
      throw "TXT target directory unreachable: $TxtDir"
    }
    if (Test-Path -LiteralPath $txtPath) {
      throw "refusing to overwrite existing TXT file: $txtPath"
    }
    $tmpPath = "$txtPath.tmp.$([guid]::NewGuid().ToString('N').Substring(0,8))"
    [IO.File]::WriteAllBytes($tmpPath, $txtBytes)
    Move-Item -LiteralPath $tmpPath -Destination $txtPath -Force
    $writtenTxtPath = $txtPath
    if (-not (Test-Path -LiteralPath $txtPath) -or (Get-Item -LiteralPath $txtPath).Length -le 0) {
      throw "TXT file verification failed after write: $txtPath"
    }
    $readBack = [IO.File]::ReadAllBytes($txtPath)
    if ($readBack.Length -ne $txtBytes.Length) {
      throw "TXT byte-length mismatch after write: got $($readBack.Length), expected $($txtBytes.Length)"
    }
    $decodedText = $gbk.GetString($readBack)
    if (-not $decodedText.EndsWith("`r`n")) {
      throw "TXT missing trailing CRLF after write: $txtPath"
    }
    $decodedLines = $decodedText.Substring(0, $decodedText.Length - 2) -split "`r`n", -1, 'SimpleMatch'
    if ($decodedLines.Count -ne 155) {
      throw "TXT post-write line-count mismatch: got $($decodedLines.Count), expected 155"
    }
    $tx.Commit()
    $committed = $true
    # Append JSONL audit record (best-effort after commit)
    try {
      $logDir = Split-Path $AuditLog -Parent
      if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
      $audit = [ordered]@{
        ts = (Get-Date).ToString('o')
        mode = 'commit'
        jyd_id = $jydId
        zh_id = $zhId
        seq_no = $seqNo
        record_key = $recordKey
        batch_no = $batchNo
        delivery_no = $deliveryNo
        po_no = $poNo50
        item_id = $itemId
        sku = $sku50
        qty = $qty
        result = $result
        inspector = $inspector
        txt_path = $txtPath
        supplier = $supplier50
        original_item_supplier = $origSupplier
        supplier_source = $supplierSource
        txt_bytes = $txtBytes.Length
        note = $Note
      }
      [IO.File]::AppendAllText($AuditLog, (($audit | ConvertTo-Json -Compress) + "`n"), [Text.Encoding]::UTF8)
      $auditWritten = $true
    } catch {
      $auditWarning = "Failed to append audit log ($AuditLog): $($_.Exception.Message)"
      [Console]::Error.WriteLine("[WARN] $auditWarning")
    }
  } else {
    $tx.Rollback()
  }

  $outObj = [ordered]@{
    ok = $true
    mode = if ($Commit) { 'commit' } else { 'dry-run' }
    jyd_id = $jydId
    zh_id = $zhId
    seq_no = $seqNo
    record_key = $recordKey
    batch_no = $batchNo
    delivery_no = $deliveryNo
    ship_date = $shipDateStr
    po_no = $poNo50
    item_id = $itemId
    sku = $sku50
    audit_log_written = $auditWritten
    audit_warning = $auditWarning
    item_name = $itemName50
    spec = $spec50
    supplier = $supplier50
    supplier_source = $supplierSource
    category = $category
    qty = $qty
    sample_qty = $sampleQty
    pass_qty = $passQty
    fail_qty = $failQty
    defect_qty = $defectQty
    result = $result
    rohs_result = $rohsResult
    defect_desc = $defectDesc
    inspector = $inspector
    audit_flag = 0
    txt_path = $txtPath
    txt_bytes = $txtBytes.Length
    txt_lines_count = $txtLines.Count
  }
  if ($attempt -gt 1) {
    $outObj['deadlock_retries'] = ($attempt - 1)
  }
  [IO.File]::WriteAllText($OutJson, ($outObj | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding $false))
} catch {
  $caughtErr = $_
  $errMsg = $caughtErr.Exception.Message
  $cleanupFailed = $false
  if (-not $committed) {
    if ($null -ne $tx -and $null -ne $tx.Connection) {
      try { $tx.Rollback() } catch {}
    }
    if ($writtenTxtPath) {
      try {
        if (Test-Path -LiteralPath $writtenTxtPath) {
          Remove-Item -LiteralPath $writtenTxtPath -Force
        }
      } catch {
        $cleanupFailed = $true
      }
    }
    if ($tmpPath) {
      try {
        if (Test-Path -LiteralPath $tmpPath) {
          Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
        }
      } catch {}
    }
  }
  if (-not $committed -and -not $cleanupFailed -and $attempt -lt $maxDeadlockAttempts -and (Test-SqlDeadlockException $caughtErr)) {
    $shouldRetry = $true
  } else {
    $errObj = [ordered]@{
      ok = $false
      mode = if ($Commit) { 'commit' } else { 'dry-run' }
      error = $errMsg
      attempts = $attempt
      deadlock_retries = ($attempt - 1)
    }
    if ($cleanupFailed) {
      $errObj['txt_cleanup_failed'] = $true
      $errObj['orphan_txt_path'] = $writtenTxtPath
    }
    [IO.File]::WriteAllText($OutJson, ($errObj | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding $false))
    exit 1
  }
} finally {
  if ($null -ne $tx) { try { $tx.Dispose() } catch {} }
  if ($null -ne $conn) { try { $conn.Close(); $conn.Dispose() } catch {} }
}
if ($shouldRetry) {
  Start-Sleep -Milliseconds ($retryDelaysMs[$attempt - 1] + (Get-Random -Minimum 0 -Maximum 151))
} else {
  break
}
}
