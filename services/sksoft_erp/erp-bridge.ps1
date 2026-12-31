# erp-bridge.ps1 — 企微身份 ↔ ERP 账号 桥接层
# 用途: 发消息/代办 ERP 操作前 ①核对对方身份 ②按身份登录对应 ERP ③加载其权限
# 依赖: erp.ps1 (v5.1) + 宿主会话(.erp-session.json); 操作员查询走 erp.ps1 whois (编号~姓名~权限数~备注, 不读口令)
# 输出: JSON (resolve) / 文本 (login/perms/sessfile)
# 注意: 本文件必须保持 UTF-8 带 BOM (PS 5.1)
param(
  [Parameter(Position=0)][string]$Action = 'help',
  [Parameter(Position=1)][string]$Value = '',
  [string]$WecomName, [string]$WecomId,
  [string]$Bh, [string]$Database,
  [string[]]$Dbs = @('newnuvo','nuvo','maixu','hangka'),   # 罗孚系业务库
  [string]$MapFile = '',
  [int]$CacheTtlMinutes = 1440,  # resolve 结果缓存 TTL(分钟), 0=关闭
  [switch]$AllowNameMatch,       # 管理员显式开启姓名匹配(仅注册核实流程用); 默认禁止 — 防聊天自述姓名冒充
  [int]$HighPermThreshold = 100, # 高危阈值: max perms ≥ 此值的绑定必须 -AdminApproved 批准, resolve 未批不放行
  [string]$ApprovedBy,           # bind -AdminApproved 时必填: 批准人 bh (须等于配置 admin.bh)
  [string]$ApprovalMsgId,        # bind -AdminApproved 时必填: 管理员在聊天里回复"同意"那条消息的 msgid; bridge 到 inbox 核对
  [string]$Note,                 # bind 时附加备注
  [string]$ConfigFile = '',      # 机器人热配置 (管理员账号/审批关键词/inbox 路径); 默认 prompt\erp-agent-config.json
  [switch]$AdminApproved, [switch]$Force
)
$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$stateDir = if($env:NUVO_ERP_ROOT -and $env:NUVO_ERP_ROOT.Trim()){ $env:NUVO_ERP_ROOT.Trim() } else { $scriptDir }
$psBin = if($env:NUVO_POWERSHELL_BIN){ $env:NUVO_POWERSHELL_BIN } else { 'powershell' }
$erp = Join-Path $scriptDir 'erp.ps1'
$sessDir = Join-Path $stateDir 'sessions'
if(-not $MapFile){ $MapFile = Join-Path $stateDir 'erp-wecom-map.json' }
if(-not $ConfigFile){ $ConfigFile = Join-Path $stateDir 'prompt\erp-agent-config.json' }
if(-not (Test-Path $sessDir)){ New-Item -ItemType Directory -Path $sessDir | Out-Null }

function SqlLit([string]$v){ return ("'" + ($v -replace "'", "''") + "'") }

function Read-AgentConfig {
  if(-not (Test-Path $ConfigFile)){ return $null }
  try { return (Get-Content -Raw -Encoding UTF8 $ConfigFile | ConvertFrom-Json) } catch { return $null }
}

# 高危批准的证据必须在 inbox 里: msgid 那行是管理员账号发的、含同意关键词、含目标 bh 或 wecom_id、未超时。
# 任何一环不符即拒绝 (fail closed) — 命令行上的 -ApprovedBy 本身不是证据。
function Test-ApprovalEvidence([string]$TargetId, [string]$TargetBh, [string]$MsgId){
  $cfg = Read-AgentConfig
  if(-not $cfg){ return @{ ok = $false; why = 'agent config missing or unreadable: ' + $ConfigFile } }
  $adminIds = @($cfg.admin.wecom_ids); $adminBh = "$($cfg.admin.bh)"
  if($adminIds.Count -eq 0){ return @{ ok = $false; why = 'config admin.wecom_ids is empty' } }
  if($ApprovedBy -and $ApprovedBy -ne $adminBh){ return @{ ok = $false; why = ('-ApprovedBy must be the configured admin bh (' + $adminBh + ')') } }
  if(-not $MsgId){ return @{ ok = $false; why = '-AdminApproved requires -ApprovalMsgId <msgid>: the admin approval message in inbox' } }
  $inbox = "$($cfg.paths.inbox)"; if(-not $inbox){ $inbox = Join-Path $stateDir 'msgs-inbox.jsonl' }
  if(-not (Test-Path $inbox)){ return @{ ok = $false; why = 'inbox not found: ' + $inbox } }
  $m = $null
  foreach($l in [IO.File]::ReadLines($inbox)){
    if(-not $l -or -not $l.Trim()){ continue }
    try { $cand = $l | ConvertFrom-Json } catch { continue }
    if($cand -and "$($cand.msgid)" -eq $MsgId){ $m = $cand; break }
  }
  if($null -eq $m){ return @{ ok = $false; why = ('approval message ' + $MsgId + ' not found in inbox') } }
  if($adminIds -notcontains "$($m.from_userid)"){ return @{ ok = $false; why = ('message ' + $MsgId + ' was not sent by the admin; approval rejected') } }
  $text = "$($m.text)"; if(-not $text -or $text -eq 'null'){ return @{ ok = $false; why = 'approval message has no text' } }
  $maxAge = 72; if($cfg.approval.max_age_hours){ $maxAge = [int]$cfg.approval.max_age_hours }
  $when = [DateTime]::MinValue
  try { $when = [DateTime]::Parse("$($m.received_at)").ToUniversalTime() } catch {}
  if(($([DateTime]::UtcNow) - $when).TotalHours -gt $maxAge){ return @{ ok = $false; why = ('approval message is older than ' + $maxAge + 'h') } }
  $kw = @($cfg.approval.keywords); $rk = @($cfg.approval.reject_keywords)
  $hasYes = $false; foreach($k in $kw){ if($k -and $text.Contains("$k")){ $hasYes = $true } }
  $hasNo = $false; foreach($k in $rk){ if($k -and $text.Contains("$k")){ $hasNo = $true } }
  if(-not $hasYes){ return @{ ok = $false; why = 'approval message does not contain an approval keyword' } }
  if($hasNo){ return @{ ok = $false; why = 'approval message also contains a reject keyword' } }
  $low = $text.ToLower(); if(-not ($low.Contains($TargetBh.ToLower()) -or $low.Contains($TargetId.ToLower()))){ return @{ ok = $false; why = ('approval message does not mention target ' + $TargetBh + ' or ' + $TargetId) } }
  return @{ ok = $true; why = ('approved by admin message ' + $MsgId) }
}

# v5.1: operator lookup goes through erp.ps1 whois (code-controlled, never touches the password
# column) - xt_yh is no longer readable through the generic query path; rows are 'bh~name~perms~note'
function Erp-Whois([string]$By, [string]$ByName, [string]$QueryDb){
  $cla = @('-NoProfile','-ExecutionPolicy','Bypass','-File',$erp,'whois','-Database',$QueryDb)
  if($ByName){ $cla += @('-Name',$ByName) } else { $cla += @('-User',$By) }
  $out = & $psBin @cla 2>&1
  $rows = @()
  foreach($l in $out){ $s = "$l"; if($s -and $s -match '~' -and $s -notmatch '^\[err' -and $s -notmatch '^usage'){ $rows += $s } }
  return $rows
}

# 确保宿主会话有效 (读 xt_yh 用)
function Ensure-Host(){
  $w = & $psBin -NoProfile -ExecutionPolicy Bypass -File $erp whoami 2>&1
  if("$w" -match 'no session - run'){ & $psBin -NoProfile -ExecutionPolicy Bypass -File $erp login | Out-Null }
}

# 会话文件路径 (per 用户 per 库, 不碰宿主会话)
function Sess-Path([string]$bh, [string]$db){
  $safe = ($bh -replace '[^A-Za-z0-9_.-]', '_')
  return (Join-Path $sessDir ('erp-' + $safe + '-' + $db + '.json'))
}

function Read-Map(){
  if(Test-Path $MapFile){
    try { return (Get-Content $MapFile -Raw -Encoding UTF8 | ConvertFrom-Json) } catch { return $null }
  }
  return $null
}

# --- resolve 结果 TTL 缓存 (命中直接回放, 免 Ensure-Host + 四库扫描) ---
# 防陈旧绑定: 缓存记录写入时的 map 文件时间戳, map 一变(新增/改绑定)全部失效 — 防 userid 回收再分配/绑定撤销后缓存仍放行
$cacheFile = Join-Path $stateDir 'erp-wecom-resolve-cache.json'
function Map-Stamp(){
  if(Test-Path $MapFile){ return (Get-Item $MapFile).LastWriteTime.ToString('s') }
  return 'none'
}
function Get-CachedResolve([string]$Key){
  if($CacheTtlMinutes -le 0 -or -not (Test-Path $cacheFile)){ return $null }
  try {
    $c = Get-Content $cacheFile -Raw -Encoding UTF8 | ConvertFrom-Json
    if($c -and $c.PSObject.Properties[$Key]){
      $e = $c.$Key
      if(((Get-Date) - [DateTime]$e.cached_at).TotalMinutes -lt $CacheTtlMinutes -and "$($e.map_stamp)" -eq (Map-Stamp)){ return $e.result }
    }
  } catch { }
  return $null
}
function Save-Cache([string]$Key, $Obj){
  if($CacheTtlMinutes -le 0){ return }
  $c = $null
  if(Test-Path $cacheFile){ try { $c = Get-Content $cacheFile -Raw -Encoding UTF8 | ConvertFrom-Json } catch { $c = $null } }
  if(-not $c){ $c = [pscustomobject]@{} }
  $stamp = (Get-Date).ToString('s'); $mstamp = Map-Stamp
  if($c.PSObject.Properties[$Key]){
    $c.$Key.cached_at = $stamp; $c.$Key.result = $Obj
    if($c.$Key.PSObject.Properties['map_stamp']){ $c.$Key.map_stamp = $mstamp } else { $c.$Key | Add-Member -MemberType NoteProperty -Name map_stamp -Value $mstamp }
  } else {
    $c | Add-Member -MemberType NoteProperty -Name $Key -Value ([pscustomobject]@{ cached_at = $stamp; map_stamp = $mstamp; result = $Obj })
  }
  $c | ConvertTo-Json -Depth 8 | Set-Content -Path $cacheFile -Encoding UTF8
}

switch($Action.ToLower()){

  'help' {
    Write-Host 'erp-bridge.ps1 — 企微身份↔ERP 桥接'
    Write-Host '  resolve -WecomId <wob_...>                        核对身份: 仅认 map.by_wecom_id (服务器归因 userid, 防冒充)'
    Write-Host '         [-WecomName <名> -AllowNameMatch]          姓名匹配仅限注册核实流程, 默认禁止'
    Write-Host '  bind    -WecomId <wob_...> -Bh <bh> [-Note]      绑定唯一写入路径: 高危(≥100权限)未批自动落 ask, 拒绝直绑'
    Write-Host '         高危批准: bind ... -AdminApproved -ApprovedBy <admin bh> -ApprovalMsgId <admin approval msgid> -Force  (bridge 核对 inbox 中管理员的同意消息)'
    Write-Host '  unbind  -WecomId <wob_...>                       解除绑定'
    Write-Host '  login   -Bh <编号> -Database <库>                  以该操作员身份登录 (口令由 erp.ps1 login -FromStore 在内部读取, 会话落 sessions/)'
    Write-Host '  ensure  -Bh <编号> -Database <库>                  会话无效时才登录 (幂等)'
    Write-Host '  perms   -Bh <编号> -Database <库>                  该操作员权限清单 (xt_yhqx 实时)'
    Write-Host '  sessfile -Bh <编号> -Database <库>                 打印会话文件路径 (erp.ps1 传 -SessionFile 用)'
  }

  'sessfile' {
    if(-not $Bh -or -not $Database){ Write-Host '[usage] sessfile -Bh <bh> -Database <db>'; exit 1 }
    Write-Host (Sess-Path $Bh $Database)
  }

  'resolve' {
    $name = $(if($WecomName){ $WecomName } else { $Value })
    if(-not $name -and -not $WecomId){ Write-Host '{"error":"usage: resolve -WecomName <name> [-WecomId <id>]"}'; exit 1 }
    $result = [ordered]@{ input_name = $name; input_id = $WecomId; source = ''; confidence = ''; matches = @() }

    # 0) TTL 缓存命中直接回放 (只缓存 exact / not-found 稳定结论)
    $cKey = ('id:' + $WecomId + '|name:' + $name)
    $cached = Get-CachedResolve $cKey
    if($cached){
      $cached | Add-Member -MemberType NoteProperty -Name cached -Value $true -ErrorAction SilentlyContinue
      $cached | ConvertTo-Json -Depth 5 -Compress | Write-Host
      exit $(if($cached.confidence -eq 'exact'){ 0 } else { 2 })
    }
    Ensure-Host

    # 1) 映射表优先
    $map = Read-Map
    if($map){
      $hit = $null
      if($WecomId -and $map.by_wecom_id -and $map.by_wecom_id.PSObject.Properties[$WecomId]){ $hit = $map.by_wecom_id.$WecomId }
      if(-not $hit -and $AllowNameMatch -and $name -and $map.by_wecom_name -and $map.by_wecom_name.PSObject.Properties[$name]){ $hit = $map.by_wecom_name.$name }   # 姓名键已弃用, 仅 -AllowNameMatch 下兼容
      if($hit){
        $result.source = 'map'
        if("$hit" -eq 'ask' -or $hit.bh -eq 'ask'){
          $result.confidence = 'manual-confirm-required'
        } else {
          $dbList = @(if($hit.dbs){ $hit.dbs } else { $Dbs })
          foreach($db in $dbList){
            $rows = Erp-Whois -By $hit.bh -QueryDb $db
            foreach($r in $rows){ $f = $r -split '~'; $result.matches += [ordered]@{ db=$db; bh=$f[0]; yhmc=$f[1]; perms=[int]$f[2]; from='map' } }
          }
          # 代码硬卡: 高危账号(≥HighPermThreshold)未经管理员批准(approved_by) → 不放行
          $maxPerm = 0
          foreach($m in $result.matches){ if([int]$m.perms -gt $maxPerm){ $maxPerm = [int]$m.perms } }
          if($maxPerm -ge $HighPermThreshold -and -not $hit.approved_by){
            $result.confidence = 'manual-confirm-required'
            $result | Add-Member -MemberType NoteProperty -Name reason -Value ('high-perm(' + $maxPerm + ')-unapproved: 需管理员在聊天里同意后 bind -AdminApproved -ApprovedBy <admin> -ApprovalMsgId <同意消息msgid> -Force 批准后放行') -ErrorAction SilentlyContinue
          } else {
            $result.confidence = 'exact'
            Save-Cache $cKey $result
          }
        }
        $result | ConvertTo-Json -Depth 5 -Compress | Write-Host
        exit 0
      }
    }

    # 2) 四库 xt_yh 姓名精确匹配 (名或编号) — 默认禁止: 聊天自述姓名可伪造, 不能当身份凭证
    #    仅管理员显式 -AllowNameMatch (注册核实流程: 以通讯录/会话显示名为输入, 非用户自述)
    if(-not $AllowNameMatch -or -not $name){
      $result.source = $(if($name){ 'blocked-name-match' } else { 'no-binding' })
      $result.confidence = 'not-found'
      $result | ConvertTo-Json -Depth 5 -Compress | Write-Host
      exit 2
    }
    $result.source = 'auto-name'
    foreach($db in $Dbs){
      foreach($r in (Erp-Whois -ByName $name -QueryDb $db)){
        $f = $r -split '~'
        if($f.Count -ge 3){ $result.matches += [ordered]@{ db=$db; bh=$f[0]; yhmc=$f[1]; perms=[int]$f[2]; from='auto' } }
      }
    }
    $distinctBh = @($result.matches | ForEach-Object { $_.bh } | Select-Object -Unique)
    $result.confidence = $(if($distinctBh.Count -eq 1){ 'exact' } elseif($result.matches.Count -eq 0){ 'not-found' } else { 'ambiguous' })
    if($result.confidence -ne 'ambiguous'){ Save-Cache $cKey $result }
    $result | ConvertTo-Json -Depth 5 -Compress | Write-Host
    exit $(if($result.confidence -eq 'exact'){ 0 } else { 2 })
  }

  'bind' {
    # 绑定唯一写入路径 (代码强制): 高危(≥HighPermThreshold)未批自动落 ask 并拒绝放行; 防绕过手改/自述直绑
    if(-not $WecomId -or -not $Bh){ Write-Host '{"error":"usage: bind -WecomId <wob_...> -Bh <bh> [-Note x] [-Force] | 高危批准: bind ... -AdminApproved -ApprovedBy <admin bh> -ApprovalMsgId <admin approval msgid> -Force"}'; exit 1 }
    if($WecomId -notmatch '^wob_[A-Za-z0-9_-]{8,64}$'){ Write-Host '{"error":"bad wecom id"}'; exit 1 }
    if($Bh -notmatch '^[A-Za-z0-9_.-]{1,30}$'){ Write-Host '{"error":"bad bh chars"}'; exit 1 }
    Ensure-Host
    $maxPerm = 0; $found = 0
    foreach($db in $Dbs){
      $rows = Erp-Whois -By $Bh -QueryDb $db
      foreach($r in $rows){ $f = $r -split '~'; if($f.Count -ge 3){ $found++; if([int]$f[2] -gt $maxPerm){ $maxPerm = [int]$f[2] } } }
    }
    if($found -eq 0){ Write-Host (([ordered]@{ error = ('no such operator ' + $Bh + ' in xt_yh') }) | ConvertTo-Json -Compress); exit 1 }
    $map = Read-Map
    if(-not $map){ $map = [pscustomobject]@{ _doc = 'erp-wecom-map (auto-created by bind)'; by_wecom_id = [pscustomobject]@{}; by_wecom_name = [pscustomobject]@{} } }
    foreach($seg in 'by_wecom_id','by_wecom_name'){ if(-not $map.PSObject.Properties[$seg]){ $map | Add-Member -MemberType NoteProperty -Name $seg -Value ([pscustomobject]@{}) } }
    if($map.by_wecom_id.PSObject.Properties[$WecomId] -and -not $Force){ Write-Host '{"error":"already bound, use -Force to overwrite"}'; exit 1 }
    $stamp = Get-Date -Format 'yyyy-MM-dd'
    $bound = $true; $why = ''
    $cfg = Read-AgentConfig
    $adminIds = @(); if($cfg){ $adminIds = @($cfg.admin.wecom_ids) }
    if($AdminApproved){
      $ev = Test-ApprovalEvidence -TargetId $WecomId -TargetBh $Bh -MsgId $ApprovalMsgId
      if(-not $ev.ok){ Write-Host (([ordered]@{ bound = $false; error = ('approval rejected: ' + $ev.why); requires = '把批准命令发给管理员, 等管理员在聊天里回复同意后, 用那条回复的 msgid 重试' }) | ConvertTo-Json -Compress); exit 1 }
      $by = $ApprovedBy; if(-not $by -and $cfg){ $by = "$($cfg.admin.bh)" }
      $val = [pscustomobject]@{ bh = $Bh; approved_by = $by; note = (($Note, ('[高危已批 by ' + $by + ' ' + $stamp + ', perms=' + $maxPerm + ', msg=' + $ApprovalMsgId + ']')) -ne '' -join ' ') }
    } elseif($maxPerm -ge $HighPermThreshold){
      $bound = $false
      $why = 'high-perm(' + $maxPerm + '): 已落 ask 待批。把下面这句发给管理员(会话 id: ' + ($adminIds -join ' / ') + '), 管理员回复同意后, 取那条回复的 msgid 执行: bind -WecomId ' + $WecomId + ' -Bh ' + $Bh + ' -AdminApproved -ApprovedBy ' + $(if($cfg){"$($cfg.admin.bh)"}else{'<admin bh>'}) + ' -ApprovalMsgId <管理员同意消息的msgid> -Force'
      $val = [pscustomobject]@{ bh = 'ask'; note = (($Note, ('[高危 perms=' + $maxPerm + ' 待批 ' + $stamp + ']')) -ne '' -join ' ') }
    } else {
      $val = [pscustomobject]@{ bh = $Bh; note = (($Note, ('[bind ' + $stamp + ', perms=' + $maxPerm + ']')) -ne '' -join ' ') }
    }
    if($map.by_wecom_id.PSObject.Properties[$WecomId]){ $map.by_wecom_id.$WecomId = $val } else { $map.by_wecom_id | Add-Member -MemberType NoteProperty -Name $WecomId -Value $val }
    [IO.File]::WriteAllText($MapFile, ($map | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($true))
    Write-Host (([ordered]@{ bound = [bool]$bound; wecom_id = $WecomId; bh = $Bh; max_perm = [int]$maxPerm; requires = $why }) | ConvertTo-Json -Compress)
    exit 0
  }

  'unbind' {
    if(-not $WecomId){ Write-Host '{"error":"usage: unbind -WecomId <wob_...>"}'; exit 1 }
    $map = Read-Map
    if($map -and $map.by_wecom_id -and $map.by_wecom_id.PSObject.Properties[$WecomId]){
      $map.by_wecom_id.PSObject.Properties.Remove($WecomId)
      [IO.File]::WriteAllText($MapFile, ($map | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($true))
      Write-Host '{"unbound":true}'; exit 0
    }
    Write-Host '{"unbound":false,"error":"no such binding"}'; exit 1
  }

  'login' {
    if(-not $Bh -or -not $Database){ Write-Host '[usage] login -Bh <bh> -Database <db>'; exit 1 }
    Ensure-Host
    if($Bh -notmatch '^[A-Za-z0-9_.-]{1,30}$'){ Write-Host '[reject] bad bh chars'; exit 1 }
    if($Bh -eq 'agent001'){ Write-Host '[reject] agent001 is the interactive maintenance operator only - not available through the WeCom bridge'; exit 1 }
    # v5.1: erp.ps1 reads the operator password itself (-FromStore) - the bridge never
    # holds it and nothing secret travels on a command line (PowerShell logs those in
    # the event log); erp.ps1 also refuses the protected operator (mll) here
    $sf = Sess-Path $Bh $Database
    & $psBin -NoProfile -ExecutionPolicy Bypass -File $erp login -User $Bh -FromStore -Database $Database -SessionFile $sf
    exit $LASTEXITCODE
  }

  'ensure' {
    if(-not $Bh -or -not $Database){ Write-Host '[usage] ensure -Bh <bh> -Database <db>'; exit 1 }
    $sf = Sess-Path $Bh $Database
    $need = $true
    if(Test-Path $sf){
      try {
        $s = Get-Content $sf -Raw -Encoding UTF8 | ConvertFrom-Json
        if((Get-Date) -lt [DateTime]$s.expires -and $s.bh -eq $Bh -and $s.db -eq $Database){ $need = $false; Write-Host ('[ok] session valid: ' + $Bh + ' @ ' + $Database + ' expires ' + $s.expires) }
      } catch { }
    }
    if($need){ & $psBin -NoProfile -ExecutionPolicy Bypass -File $PSCommandPath login -Bh $Bh -Database $Database }
    exit $LASTEXITCODE
  }

  'perms' {
    if(-not $Bh -or -not $Database){ Write-Host '[usage] perms -Bh <bh> -Database <db>'; exit 1 }
    & $psBin -NoProfile -ExecutionPolicy Bypass -File $erp perms -User $Bh -Database $Database
    exit $LASTEXITCODE
  }

  default { Write-Host ('[unknown action] ' + $Action + ' (help/login/ensure/perms/resolve/sessfile)'); exit 1 }
}
