# qms-bridge.ps1 — 企微身份 ↔ 质量系统登录账号 桥接层（两个库：NUVOSQL 质量系统 / KUSTOMSQL 车间检验）
# 用途: 给企微里的人查质量系统之前 ①核对对方身份 ②把企微 id 绑到其质量系统登录账号（按账号名，两个库各绑各的）
# 依赖: qmsquery\qms_exec.ps1 (只读执行器; 凭据 qms-db.json DPAPI)
# 输出: JSON (resolve/bind/unbind/users/list) / 文本 (perms)
# 注意: 本文件必须保持 UTF-8 带 BOM (PS 5.1)。绑定表只由本脚本 bind/unbind 写入, 不要手改。
# 质量系统没有按用户登录的数据库会话 (客户端用 sa 连接、权限在应用层按 system.QX / sys002 判断),
# 所以这里没有 login —— 查询权限由 qms_query.py 每次实时查库校验。
param(
  [Parameter(Position=0)][string]$Action = 'help',
  [Parameter(Position=1)][string]$Value = '',
  [string]$WecomName, [string]$WecomId,
  [string]$Account,                        # bind/perms: 质量系统登录账号 (system.NAME)
  [string]$AccountNuvo, [string]$AccountKustom,   # bind: 两个库里账号名不同时分别给
  [ValidateSet('both','nuvo','kustom')][string]$Database = 'both',
  [string]$MapFile = '',
  [int]$HighPermThreshold = 100,    # 高危阈值: 启用菜单数 ≥ 此值或 QX=-1(管理员) 的绑定必须 -AdminApproved 批准
  [string]$ApprovedBy,              # bind -AdminApproved 时必填: 批准人 (姓名或账号)
  [string]$Note,                    # bind 时附加备注
  [switch]$AdminApproved, [switch]$Force,
  [switch]$AllowNameMatch           # 管理员显式开启姓名匹配(仅注册核实流程用); 默认禁止 — 防聊天自述姓名冒充
)
$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$exec = Join-Path $scriptDir 'qmsquery\qms_exec.ps1'
if(-not $MapFile){ $MapFile = Join-Path $scriptDir 'qms-wecom-map.json' }
if(-not (Test-Path $exec)){ Write-Host (@{ error = "executor not found: $exec" } | ConvertTo-Json -Compress); exit 1 }

$DbName  = @{ nuvo = 'NUVOSQL'; kustom = 'KUSTOMSQL' }
$DbLabel = @{ nuvo = '质量系统'; kustom = '车间检验' }
# 机器人用到、且管理员在客户端【权限】里能勾的菜单 → 勾上后能查什么
$MenuUse = @{
  'R_312' = '来料检验记录、来料检验单原文、来料月度汇总、IQC 记录清单、回用记录'
  'R_313' = '供应商到货质量汇总'
  'R_314' = 'ROHS 检验'
  'R_33'  = 'QA 最终检验记录、QA 检验单原文、QA 月度汇总'
  'R_422' = '过程失效/修理记录及统计'
  'R_322' = '车间插件过程检验明细/月度汇总/工序不良、QC 检验员名录'
  'R_412' = '物料报废记录（历史）'
  'R_4'   = '生产现场巡检记录及汇总'
  'R_52'  = '质量反馈记录及统计（历史）'
  'R_23'  = '物料清单'
  'R_24'  = '物料来料检验历史'
  'R_432' = '物料批次跟踪'
  'R_622' = '供应商资料'
  'R_623' = '供应商月度/年度评价'
  'R_615' = '体系文件发放记录'
  'R_733' = '仪器台账'
  'R_722' = '例行试验记录'
  'R_55'  = '质量月度趋势、月度质量指标（历史）'
  'R_914' = '质量目标完成情况'
  'R_913' = '年度质量目标'
  'R_811' = '客户验货记录（历史）'
  'R_812' = '不符合项记录（历史）'
  'R_58'  = '月度质量报告目录（历史）'
}
# 各项查询在哪个库里挂哪些菜单 (与 qms_queries.py 一致): 列“还没勾的菜单”时只列这个库里用得上的
$Anchors = @{
  nuvo   = @('R_312','R_313','R_314','R_33','R_422','R_322','R_412','R_4','R_52','R_23','R_24','R_432','R_622','R_623','R_615','R_733','R_722','R_55')
  kustom = @('R_322','R_914','R_913','R_811','R_812','R_58')
}

function SqlLit([string]$v){ return ("'" + ($v -replace "'", "''") + "'") }
function Get-Dbs([string]$which){ if($which -eq 'both'){ return @('nuvo','kustom') } return @($which) }

# 经只读执行器跑 SQL, 返回结果对象 (cols/rows) ; 执行器故障直接抛
function Qms-Query([string]$SqlText){
  $jf = [IO.Path]::GetTempFileName(); $of = $jf + '.out'
  try {
    [IO.File]::WriteAllText($jf, (ConvertTo-Json -InputObject @(@{ id='q'; sql=$SqlText }) -Compress), (New-Object Text.UTF8Encoding $false))
    $p = Start-Process -FilePath powershell -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File',('"'+$exec+'"'),'-Job',('"'+$jf+'"'),'-Out',('"'+$of+'"'),'-MaxRows','5000') -NoNewWindow -Wait -PassThru -RedirectStandardOutput ($jf + '.stdout') -RedirectStandardError ($jf + '.stderr')
    if(-not (Test-Path $of)){ throw ('executor failed rc=' + $p.ExitCode + ' ' + (Get-Content ($jf + '.stderr') -Raw)) }
    $r = @([IO.File]::ReadAllText($of, [Text.Encoding]::UTF8) | ConvertFrom-Json)[0]
    if(-not $r.ok){ throw ('sql error: ' + $r.error) }
    return $r
  } finally {
    foreach($f in @($jf, $of, ($jf + '.stdout'), ($jf + '.stderr'))){ if($f -and (Test-Path $f)){ Remove-Item $f -Force -ErrorAction SilentlyContinue } }
  }
}

# 账号信息 + 启用菜单数/权限行数 (不含口令)。按账号名 (system.NAME) 在指定的库里找, 同名取最近登录的
function Get-Account([string]$db, [string]$name){
  $D = $DbName[$db]
  $r = Qms-Query ('SELECT YXQ, NAME, yhxm, ksmc, QX, CONVERT(varchar(19), lastlogintime, 120), (SELECT COUNT(*) FROM ' + $D + '.dbo.sys002 x WHERE x.userid = CAST(s.YXQ AS varchar) AND x.qx = ''1''), (SELECT COUNT(*) FROM ' + $D + '.dbo.sys002 x WHERE x.userid = CAST(s.YXQ AS varchar)) FROM ' + $D + '.dbo.system s WITH (NOLOCK) WHERE NAME = ' + (SqlLit $name) + ' ORDER BY lastlogintime DESC')
  if(@($r.rows).Count -eq 0){ return $null }
  $row = $r.rows[0]
  return @{ db=$db; yxq=$row[0]; name=$row[1]; yhxm=$row[2]; ksmc=$row[3]; qx=[int]$row[4]; lastlogin=$row[5]; perms=[int]$row[6]; permrows=[int]$row[7] }
}
function Test-HighPerm($acct){ return ($acct.qx -eq -1 -or $acct.perms -ge $HighPermThreshold -or $acct.permrows -eq 0) }
function HighPerm-Why($acct){
  if($acct.qx -eq -1){ return $acct.db + ':admin(QX=-1)' }
  if($acct.permrows -eq 0){ return $acct.db + ':default-open(0-rows)' }
  return ($acct.db + ':high-perm(' + $acct.perms + ')')
}
function Acct-Json($acct){
  return [ordered]@{ db=$acct.db; db_label=$DbLabel[$acct.db]; yxq=$acct.yxq; account=$acct.name; yhxm=$acct.yhxm; ksmc=$acct.ksmc; qx=$acct.qx; perms=$acct.perms; permrows=$acct.permrows;
                     permset=$(if($acct.qx -eq -1){ 'admin' } elseif($acct.permrows -eq 0){ 'default-open' } else { 'explicit' }); lastlogin=$acct.lastlogin; high=(Test-HighPerm $acct) }
}

function Read-Map(){
  if(Test-Path $MapFile){
    try { return (Get-Content $MapFile -Raw -Encoding UTF8 | ConvertFrom-Json) } catch { return $null }
  }
  return $null
}
function Write-Map($map){
  [IO.File]::WriteAllText($MapFile, ($map | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($true))
}
function Out-Json($obj){ $obj | ConvertTo-Json -Depth 6 -Compress | Write-Host }
function Usage-Bind(){ Write-Host (@{ error = 'usage: bind -WecomId <wob_...> -Account <登录账号> [-Database both|nuvo|kustom] [-Note x] [-Force] | 两边账号名不同: -AccountNuvo <a> -AccountKustom <b> | 高危批准: ... -AdminApproved -ApprovedBy <批准人> -Force' } | ConvertTo-Json -Compress) }

switch($Action.ToLower()){

  'help' {
    Write-Host 'qms-bridge.ps1 — 企微身份↔质量系统登录账号 桥接 (NUVOSQL 质量系统 / KUSTOMSQL 车间检验)'
    Write-Host '  resolve -WecomId <wob_...>                        核对身份: 仅认 map.by_wecom_id (服务器归因 userid, 防冒充); 返回两个库里绑定的账号与实时菜单数'
    Write-Host '         [-WecomName <名> -AllowNameMatch]          姓名匹配仅限注册核实流程, 默认禁止 (system.yhxm/NAME 精确)'
    Write-Host '  users   [-Value <关键词>] [-Database both|nuvo|kustom]  账号列表 (库/编号/账号/姓名/部门/QX/启用菜单数/最后登录; 不含口令)'
    Write-Host '  bind    -WecomId <wob_...> -Account <登录账号>    绑定唯一写入路径: 按账号名绑, 两个库里同名就两边一起绑; 高危(管理员或启用菜单≥阈值)未批自动落 pending, 拒绝直绑'
    Write-Host '         两边账号名不同: -AccountNuvo <a> -AccountKustom <b>；高危批准: bind ... -AdminApproved -ApprovedBy <批准人> -Force'
    Write-Host '  unbind  -WecomId <wob_...>                       解除绑定'
    Write-Host '  perms   -Account <登录账号> [-Database ...]            该账号启用的菜单清单 (实时) 及勾上后机器人能查什么'
    Write-Host '  list                                                 已绑定列表'
  }

  'users' {
    $rows = @()
    foreach($db in (Get-Dbs $Database)){
      $D = $DbName[$db]
      $w = ''
      if($Value){ $w = ' WHERE yhxm LIKE ' + (SqlLit ('%' + $Value + '%')) + ' OR NAME LIKE ' + (SqlLit ('%' + $Value + '%')) + ' OR CAST(YXQ AS varchar) = ' + (SqlLit $Value) }
      $r = Qms-Query ('SELECT YXQ, NAME, yhxm, ksmc, QX, CONVERT(varchar(10), lastlogintime, 120), (SELECT COUNT(*) FROM ' + $D + '.dbo.sys002 x WHERE x.userid = CAST(s.YXQ AS varchar) AND x.qx = ''1''), (SELECT COUNT(*) FROM ' + $D + '.dbo.sys002 x WHERE x.userid = CAST(s.YXQ AS varchar)) FROM ' + $D + '.dbo.system s' + $w + ' ORDER BY lastlogintime DESC')
      foreach($row in $r.rows){
        $high = ([int]$row[4] -eq -1 -or [int]$row[6] -ge $HighPermThreshold -or [int]$row[7] -eq 0)
        $rows += [ordered]@{ db=$db; db_label=$DbLabel[$db]; yxq=$row[0]; name=$row[1]; yhxm=$row[2]; ksmc=$row[3]; qx=[int]$row[4]; lastlogin=$row[5]; perms=[int]$row[6]; permrows=[int]$row[7]; high=$high }
      }
    }
    Out-Json ([ordered]@{ count=$rows.Count; users=$rows })
  }

  'resolve' {
    $name = $(if($WecomName){ $WecomName } else { $Value })
    if(-not $name -and -not $WecomId){ Write-Host (@{ error = 'usage: resolve -WecomId <wob_...> [-WecomName <name> -AllowNameMatch]' } | ConvertTo-Json -Compress); exit 1 }
    $result = [ordered]@{ input_name = $name; input_id = $WecomId; source = ''; confidence = ''; accounts = @() }

    # 1) 映射表优先 (唯一可信来源)
    $map = Read-Map
    if($map -and $WecomId -and $map.by_wecom_id -and $map.by_wecom_id.PSObject.Properties[$WecomId]){
      $hit = $map.by_wecom_id.$WecomId
      $result.source = 'map'
      $result['name'] = $hit.name
      if($hit.pending -or "$($hit.yxq)" -eq 'ask'){
        $result.confidence = 'manual-confirm-required'
        $result['reason'] = 'binding pending admin approval'
      } else {
        # 新格式 accounts = { nuvo, kustom } 或字符串; 旧格式只有 yxq (KUSTOMSQL 的编号) + name
        $targets = @{}
        if($hit.PSObject.Properties['accounts'] -and $hit.accounts){
          $acc = $hit.accounts
          if($acc -is [string]){ $targets['nuvo'] = $acc; $targets['kustom'] = $acc }
          else { foreach($p in $acc.PSObject.Properties){ $targets[$p.Name] = [string]$p.Value } }
        } elseif($hit.name){
          $targets['kustom'] = [string]$hit.name
          $result['legacy'] = $true
        }
        $any = $false; $unapproved = @()
        foreach($db in @('nuvo','kustom')){
          if(-not $targets[$db]){ continue }
          $acct = Get-Account $db $targets[$db]
          if(-not $acct){ $result.accounts += [ordered]@{ db=$db; db_label=$DbLabel[$db]; account=$targets[$db]; found=$false }; continue }
          $any = $true
          if((Test-HighPerm $acct) -and -not $hit.approved_by){ $unapproved += (HighPerm-Why $acct) }
          $result.accounts += (Acct-Json $acct)
        }
        if(-not $any){ $result.confidence = 'not-found'; $result['reason'] = 'bound account no longer exists in system' }
        elseif($unapproved.Count -gt 0){
          # 代码硬卡: 高危账号(管理员 / ≥HighPermThreshold 菜单)未经管理员批准 → 不放行
          $result.confidence = 'manual-confirm-required'
          $result['reason'] = (($unapproved -join '; ') + '-unapproved: 需 bind -AdminApproved -ApprovedBy <admin> 批准后放行')
        } else { $result.confidence = 'exact' }
      }
      Out-Json $result
      exit $(if($result.confidence -eq 'exact'){ 0 } else { 2 })
    }

    # 2) 姓名/账号精确匹配 system.yhxm / NAME — 默认禁止: 聊天自述姓名可伪造, 不能当身份凭证
    if(-not $AllowNameMatch -or -not $name){
      $result.source = $(if($name){ 'blocked-name-match' } else { 'no-binding' })
      $result.confidence = 'not-found'
      Out-Json $result
      exit 2
    }
    $result.source = 'auto-name'
    foreach($db in (Get-Dbs $Database)){
      $D = $DbName[$db]
      $r = Qms-Query ('SELECT YXQ, NAME, yhxm, ksmc, QX, CONVERT(varchar(10), lastlogintime, 120), (SELECT COUNT(*) FROM ' + $D + '.dbo.sys002 x WHERE x.userid = CAST(s.YXQ AS varchar) AND x.qx = ''1''), (SELECT COUNT(*) FROM ' + $D + '.dbo.sys002 x WHERE x.userid = CAST(s.YXQ AS varchar)) FROM ' + $D + '.dbo.system s WITH (NOLOCK) WHERE yhxm = ' + (SqlLit $name) + ' OR NAME = ' + (SqlLit $name))
      foreach($row in $r.rows){
        $result.accounts += [ordered]@{ db=$db; db_label=$DbLabel[$db]; yxq=$row[0]; account=$row[1]; yhxm=$row[2]; ksmc=$row[3]; qx=[int]$row[4]; lastlogin=$row[5]; perms=[int]$row[6]; permrows=[int]$row[7]; high=([int]$row[4] -eq -1 -or [int]$row[6] -ge $HighPermThreshold -or [int]$row[7] -eq 0); from='auto' }
      }
    }
    $result.confidence = $(if($result.accounts.Count -eq 1){ 'exact' } elseif($result.accounts.Count -eq 0){ 'not-found' } else { 'ambiguous' })
    Out-Json $result
    exit $(if($result.confidence -eq 'exact'){ 0 } else { 2 })
  }

  'bind' {
    # 绑定唯一写入路径 (代码强制): 高危未批自动落 pending 并拒绝放行; 防绕过手改/自述直绑
    if(-not $WecomId){ Usage-Bind; exit 1 }
    if($WecomId -notmatch '^wob_[A-Za-z0-9_-]{8,64}$'){ Write-Host (@{ error = 'bad wecom id' } | ConvertTo-Json -Compress); exit 1 }
    $targets = @{}
    if($AccountNuvo){ $targets['nuvo'] = $AccountNuvo }
    if($AccountKustom){ $targets['kustom'] = $AccountKustom }
    if($Account){ foreach($db in (Get-Dbs $Database)){ if(-not $targets[$db]){ $targets[$db] = $Account } } }
    if(-not $targets['nuvo'] -and -not $targets['kustom']){ Usage-Bind; exit 1 }
    $accts = @(); $missing = @()
    foreach($db in @('nuvo','kustom')){
      if(-not $targets[$db]){ continue }
      $a = Get-Account $db $targets[$db]
      if($a){ $accts += $a } else { $missing += ($DbLabel[$db] + ' ' + $targets[$db]) }
    }
    if($missing.Count -gt 0){ Write-Host (@{ error = ('质量系统里没有这些登录账号: ' + ($missing -join ', ')) } | ConvertTo-Json -Compress); exit 1 }
    $map = Read-Map
    if(-not $map){ $map = [pscustomobject]@{ _doc = 'qms-wecom-map: 企微 userid → 质量系统登录账号 (system.NAME, 按库). 只由 qms-bridge.ps1 bind/unbind 写入. by_wecom_id[wob_id] = { name, yhxm, ksmc, accounts: { nuvo?, kustom? }, note, approved_by? | pending }'; by_wecom_id = [pscustomobject]@{} } }
    if(-not $map.PSObject.Properties['by_wecom_id']){ $map | Add-Member -MemberType NoteProperty -Name by_wecom_id -Value ([pscustomobject]@{}) }
    if($map.by_wecom_id.PSObject.Properties[$WecomId] -and -not $Force){ Write-Host (@{ error = 'already bound, use -Force to overwrite' } | ConvertTo-Json -Compress); exit 1 }
    $stamp = Get-Date -Format 'yyyy-MM-dd'
    $primary = $accts[0]
    $accObj = [ordered]@{}
    foreach($a in $accts){ $accObj[$a.db] = $a.name }
    $high = @($accts | Where-Object { Test-HighPerm $_ })
    $bound = $true; $why = ''
    if($AdminApproved){
      if(-not $ApprovedBy){ Write-Host (@{ error = '-AdminApproved requires -ApprovedBy <批准人>' } | ConvertTo-Json -Compress); exit 1 }
      $hwhy = (@($high | ForEach-Object { HighPerm-Why $_ }) -join '; ')
      $val = [pscustomobject]@{ name = $primary.name; yhxm = $primary.yhxm; ksmc = $primary.ksmc; accounts = [pscustomobject]$accObj; approved_by = $ApprovedBy; note = ((@($Note, ('[高危已批 by ' + $ApprovedBy + ' ' + $stamp + ', ' + $hwhy + ']')) -ne '') -join ' ') }
    } elseif($high.Count -gt 0){
      $bound = $false
      $why = ((@($high | ForEach-Object { HighPerm-Why $_ }) -join '; ') + ': 已登记待批, 批准命令: bind -WecomId ' + $WecomId + ' ' + (@($accts | ForEach-Object { '-Account' + $(if($_.db -eq 'nuvo'){'Nuvo'}else{'Kustom'}) + ' ' + $_.name }) -join ' ') + ' -AdminApproved -ApprovedBy <批准人> -Force')
      $val = [pscustomobject]@{ pending = $true; name = $primary.name; yhxm = $primary.yhxm; ksmc = $primary.ksmc; accounts = [pscustomobject]$accObj; note = ((@($Note, ('[高危待批 ' + $stamp + ']')) -ne '') -join ' ') }
    } else {
      $val = [pscustomobject]@{ name = $primary.name; yhxm = $primary.yhxm; ksmc = $primary.ksmc; accounts = [pscustomobject]$accObj; note = ((@($Note, ('[bind ' + $stamp + ', ' + (@($accts | ForEach-Object { $_.db + ' perms=' + $_.perms }) -join ', ') + ']')) -ne '') -join ' ') }
    }
    if($map.by_wecom_id.PSObject.Properties[$WecomId]){ $map.by_wecom_id.$WecomId = $val } else { $map.by_wecom_id | Add-Member -MemberType NoteProperty -Name $WecomId -Value $val }
    Write-Map $map
    $acctOut = @($accts | ForEach-Object { [ordered]@{ db=$_.db; account=$_.name; yhxm=$_.yhxm; ksmc=$_.ksmc; qx=$_.qx; perms=$_.perms; permrows=$_.permrows } })
    Write-Host (([ordered]@{ bound = $bound; wecom_id = $WecomId; name = $primary.yhxm; accounts = $acctOut; requires = $why }) | ConvertTo-Json -Depth 6 -Compress)
    exit 0
  }

  'unbind' {
    if(-not $WecomId){ Write-Host (@{ error = 'usage: unbind -WecomId <wob_...>' } | ConvertTo-Json -Compress); exit 1 }
    $map = Read-Map
    if($map -and $map.by_wecom_id -and $map.by_wecom_id.PSObject.Properties[$WecomId]){
      $map.by_wecom_id.PSObject.Properties.Remove($WecomId)
      Write-Map $map
      Write-Host (@{ unbound = $true } | ConvertTo-Json -Compress); exit 0
    }
    Write-Host (@{ unbound = $false; error = 'no such binding' } | ConvertTo-Json -Compress); exit 1
  }

  'list' {
    $map = Read-Map
    $rows = @()
    if($map -and $map.by_wecom_id){ foreach($p in $map.by_wecom_id.PSObject.Properties){
      $acc = ''
      if($p.Value.PSObject.Properties['accounts'] -and $p.Value.accounts){ if($p.Value.accounts -is [string]){ $acc = 'nuvo+kustom:' + $p.Value.accounts } else { $acc = (@($p.Value.accounts.PSObject.Properties | ForEach-Object { $_.Name + ':' + $_.Value }) -join ', ') } }
      $rows += [ordered]@{ wecom_id=$p.Name; name=$p.Value.name; yhxm=$p.Value.yhxm; ksmc=$p.Value.ksmc; accounts=$acc; legacy_yxq=$p.Value.yxq; pending=$p.Value.pending; approved_by=$p.Value.approved_by; note=$p.Value.note }
    } }
    Out-Json ([ordered]@{ count=$rows.Count; bindings=$rows })
  }

  'perms' {
    if(-not $Account){ Write-Host '[usage] perms -Account <登录账号> [-Database both|nuvo|kustom]'; exit 1 }
    foreach($db in (Get-Dbs $Database)){
      $D = $DbName[$db]
      $acct = Get-Account $db $Account
      if(-not $acct){ Write-Host ('[' + $DbLabel[$db] + '] 没有找到登录账号 ' + $Account); continue }
      if($acct.qx -eq -1){
        $r = Qms-Query ('SELECT COUNT(*) FROM ' + $D + '.dbo.sys001')
        Write-Host ('[' + $DbLabel[$db] + '] 管理员 ' + $acct.name + ' (' + $acct.yhxm + ' ' + $acct.ksmc + ') — 全部 ' + @($r.rows)[0][0] + ' 个菜单可用, 机器人各项都能查')
        continue
      }
      if($acct.permrows -eq 0){
        Write-Host ('[' + $DbLabel[$db] + '] ' + $acct.name + ' (' + $acct.yhxm + ' ' + $acct.ksmc + ') 从没设置过权限（sys002 0 条记录）— 已视为高危需管理员审批，且查询端默认 fail-closed 拒绝，请在客户端明确配置权限')
        continue
      }
      $r = Qms-Query ('SELECT s.qxh, ISNULL(m.MC, '''') FROM ' + $D + '.dbo.sys002 s LEFT JOIN ' + $D + '.dbo.sys001 m ON m.BH = SUBSTRING(s.qxh, 3, 3) WHERE s.userid = ' + (SqlLit "$($acct.yxq)") + ' AND s.qx = ''1'' ORDER BY s.qxh')
      $on = @($r.rows | ForEach-Object { "$($_[0])" })
      Write-Host ('[' + $DbLabel[$db] + '] ' + $acct.name + ' (' + $acct.yhxm + ' ' + $acct.ksmc + ') 已勾 ' + $on.Count + ' 个菜单 (实时)')
      foreach($row in $r.rows){
        $code = "$($row[0])"
        $use = ''; if($Anchors[$db] -contains $code){ $use = '  → 可查: ' + $MenuUse[$code] }
        Write-Host ('  ' + $code + "`t" + $row[1] + $use)
      }
      $off = @($Anchors[$db] | Where-Object { $on -notcontains $_ } | Sort-Object)
      if($off.Count -gt 0){
        $r2 = Qms-Query ('SELECT BH, MC FROM ' + $D + '.dbo.sys001')
        $names = @{}; foreach($row in $r2.rows){ $names["$($row[0])"] = "$($row[1])" }
        Write-Host '  机器人会用到、但这个账号还没勾的菜单 (要让能查就在客户端【权限】里勾上):'
        foreach($code in $off){ $b = $code.Substring(2); $mc = $names[$b]; if($mc){ Write-Host ('  ' + $code + "`t" + $mc + '  → 可查: ' + $MenuUse[$code]) } }
      }
    }
    exit 0
  }

  default { Write-Host ('[unknown action] ' + $Action + ' (help/resolve/bind/unbind/list/users/perms)'); exit 1 }
}
