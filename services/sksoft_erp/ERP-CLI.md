# SKSoft ERP CLI (erp.ps1 v5.1) — agent 操作手册

对四套 SKSoft PowerBuilder ERP（nuvo / newnuvo / maixu / hangka 库，SQL Server 2000 @ \\192.168.1.3 命名管道）的命令行控制层。
v3 = 一轮对抗审计（P0×5/P1×5/P2×9）全量修复；v4 = 二轮审计（P0×4/P1×3/P2×4）全量修复；**v5 = 2026-11-26 事故后按原生 SQL 重写写入层；v5.1 = 三轮对抗审计（SQL 守卫、口令、登录）全量修复。**

## 快速开始

```bash
# 首次（绑定本机身份，一次即可；仅交互终端；口令由 erp.ps1 从 xt_yh 读取，绝不出现在命令行）:
ERP_UNPROTECT=1 powershell ... erp.ps1 login -User <本机主人bh> -FromStore -Database <db> -SaveIdentity
# 之后（自动以宿主身份登录，免参数免密码）:
powershell ... erp.ps1 login
powershell ... erp.ps1 whoami
powershell ... erp.ps1 menu -Leaf
```

- **宿主身份模式（默认）**：`login` 不带参数 → 读 `erp-identity.json`（本机身份文件）→ 密码自动从 xt_yh 明文库解析 → 以本机主人的真实账号建立会话。权限、审计、保护规则全部按该真实用户执行。部署到其他电脑时在那台机器跑一次 `-SaveIdentity` 绑定该机主人（如杭咖机器绑 hangka 库账号）。
- 其他操作员：`login -User X -FromStore -Database Z -SessionFile sessions/erp-X-Z.json`（erp-bridge.ps1 login 即此路径）。**v5.1**：`-Pass` 会进 PowerShell 事件日志（400/600），改用 `$env:ERP_PASS`；**受保护操作员 mll 不能用 `-User` 登录**（管理员会话只来自宿主自动登录）；会话文件名 `erp-<bh>-<db>.json` 必须与登录者一致；agent001（newnuvo 全权）仅留给交互维护（exec 清理）。
- 安全语义（如实）：底层是 sa 通道（持有 mitm2_c2s.bin 即 SQL 全权），应用层身份决定**模拟谁**（权限边界+审计归属），不是安全隔离。
- session 文件 `.erp-session.json`（12h，脚本同目录）；**写权限每条命令实时查 xt_yhqx**，revoke 立即生效（session 里的 perms 仅展示用）。
- **v5.1 安全模型（三轮对抗审计）**：
  - **一个片段一条语句**：注释剥离、字符串字面量打码后，按 `;` **和换行**拆分；再用括号深度扫描，任何不在句首、也不在 `UNION` 后（读）/ `)` 后（写，即 `INSERT … SELECT`）的语句关键字一律拒绝——`SELECT 1 SELECT 2`、`SELECT 1 UPDATE …` 这类**只用空格拼接的第二语句**已被堵死。
  - **口令不可读**：`query` / `table` / `exec` 一律拒绝 `xt_yh` / `yhmm`（含 `[xt_yh]`、子查询）；库内没有任何视图/存储过程引用 xt_yh（已核）。口令只在 erp.ps1 内部 login 时读取。
  - **口令不上命令行**：`login -FromStore` / `$env:ERP_PASS`；user-add / user-passwd 的校验行只打印 `pw-set`。
  - **写守卫**：UPDATE/DELETE 必须 WHERE；`xt_rz` 审计表永不可被命令写入；exec 拒绝身份/权限/审计表（xt_yh、xt_yhqx、xt_rz）；每个发往服务器的批处理都过一次传输层黑名单（EXEC/DDL/GRANT/REVOKE/SHUTDOWN/DBCC/XP_…）。
- **v4 安全模型**：
  - `-Database` 走白名单（14 库），括号逃逸注入拒；写命令**绑定会话库**（权限检查也锚定会话库——跨库越权路径全断，要写别库先 `login -Database`）。
  - SQL 防线归一：注释剥离（`/*..*/`、`--`）→ 按 `;` **和换行**双拆 → 逐句首词白名单 + 关键字黑名单。读路径仅单句 SELECT；exec 每句独立过检（分号/反引号换行走私已堵死）。
  - 出库扣减=**原子条件 UPDATE**（`SET amount_now=amount_now-h_amount WHERE amount_now>=h_amount`+行数守卫）——并发双审不可能超发（TOCTOU 已实证：库存40+两张30领料单，二审拒且账面无损）。
  - 判成败只看**服务器 0xAA 错误 token**（结构化），输出文本不影响判定；错误消息净化后写入 FAILED 审计行。
  - `.erp-session.json`/`erp-identity.json`/`mitm2_c2s.bin` ACL 收紧为本用户+SYSTEM+Administrators（其他本机用户不可改——防 session 篡改冒充）。
  - 保护清单（mll，`ERP_PROTECTED` 环境变量可扩展）：user-passwd/user-del/**grant/revoke** 四命令统一拒绝（ERP_UNPROTECT=1 豁免）。
  - 入参 trim：Warehouse/Location/PoNo/Client 前后空格剥掉（防 ` 01`/`01 ` 幻影库位分裂）；幽灵供应商/幽灵 PoNo 守卫。

## 读命令

| 命令 | 说明 |
|---|---|
| `menu [-All] [-Leaf] [-User bh]` | 功能目录（xt_xtcd，792 项，cdbh~名称~PB窗口类） |
| `query -Sql "SELECT ..." [-Database X]` | 只读 SQL：**单句 SELECT**（分号/换行/空格拼接的第二语句、EXEC/DDL/XP_ 均拒）；`xt_yh` / `yhmm` 不可读（操作员与权限用 `users` / `whois` / `perms`） |
| `tables [-Like cg_%]` / `schema <表>` / `table <表> [-Top N] [-Where "..."]` | 结构/数据浏览（schema 联 pbcatcol 显示中文列头）；`table` 同受只读守卫（xt_yh 拒） |
| `log [-User bh] [-Module 关键词] [-Days N]` | 操作审计（xt_rz；含 CLI 的 FAILED- 行） |
| `users` / `whois -User <bh>` 或 `whois -Name <显示名>` / `perms -User <bh>` / `version` / `dbs` | 操作员清单 / 单个操作员（编号~姓名~权限数~部门备注，erp-bridge resolve/bind 的取数路径）/ 权限 / 服务器版本 / 库列表 |

## 写命令（统一语义）

**每条写命令**：① 实时权限检查 → ② DRY-RUN 默认（事务内执行后 ROLLBACK+预览），`-Commit` 才落库 → ③ XACT_ABORT 事务 + 事务内状态守卫（UPDATE 后必查 @@ROWCOUNT=0 → RAISERROR+ROLLBACK+RETURN，防 TOCTOU/静默 0 行）→ ④ xt_rz 审计行（成功=真实菜单名；失败=独立连接写 `FAILED-<cdbh> <错误>`）→ ⑤ **v5**：`-Commit` 必带 `-Note "<谁同意：做了什么>"`（落 `write-log.jsonl`）；写命令必须**显式** `-SessionFile`（宿主默认会话=管理员 mll，只读）。

| 命令（权限 cdbh） | 语义 |
|---|---|
| `user-add <bh> -Name <n> [-Pass]` (010116) | 建操作员（拒前后空格——防影子账号；已存在拒绝；口令来自 `$env:ERP_PASS`，校验行只显示 `pw-set`） |
| `user-passwd <bh> [-NewPass]` (010116) | 改密；口令来自 `$env:ERP_PASS`；**保护清单 mll 拒绝**（ERP_UNPROTECT=1 豁免）；不再回显口令 |
| `user-del <bh>` (010116) | 删号（级联 xt_yhqx）；mll 同上保护；@@ROWCOUNT 守卫 |
| `grant/revoke <bh> -Cdbh <010707\|0107*\|ALL>` (010117) | 授权/收权（revoke=插入 qx=0 行覆盖）；目标在保护清单内拒绝 |
| `po-new -Client <no> -Items "料:量:价;..." [-MoneyCode RMB] [-TaxRate 13] [-DeptNo] [-StockMan]` (010707) | 采购订单（年+6位流水自动接续；幽灵物料守卫；sum_money 自动汇总） |
| `po-status <no> -Status <confirmed\|cancelled>` (010708/010711) | 仅『新单』可改、仅一次（重复确认拒绝） |
| `stock-new -Event <事件> -Warehouse <wh> -Items "料:量[:价[:库位[:PO号]]];..." [-PoNo] [-DjNo] [-DeptNo] [-ByMan] [-Location]` | 出入库单（新单）。**单号分池：1xxx→s池 / 2xxx→f池**（复刻 PB）。**v5 原生约定**（按 PB 开单窗口核对）：h_date 仅日期、i_date 当前时间、is_tzd='n'、明细库位缺省=物料编号（从不为 NULL）、h_amount 仅 1001/1002/1004/2009/2013/2001/2002 填、money=round(量×价,4)；守卫：仓库须在 kc_warehouse、`-DeptNo` 须是 rs_dept 真实编码（如 010501，'10501' 被拒）、幽灵物料拒。1001+-PoNo：明细带 PO 号+表头继承供应商 |
| `stock-audit <单号> [-AllowNegative]` (011006 入/011014 出) | 审核+记账（**v5 按 PB 审核窗口 w_ckd_sh / w_rkd_sh 复刻**）。库存键=**(item_no, warehouse)**，按明细 amount 增减 amount_now/amount_ava（原生不看库位）；入库缺账本行→按原生 INSERT（库位=明细库位，缺省=物料编号）；出库缺行/不足量拒绝（`-AllowNegative` 仅放宽足量检查并告警）；同物料同仓多行→拒绝；is_tzd/is_movewh 单据拒绝。**只审无引用的纯库存事件**（1005-1007、1011、1012、1014、2004-2007、2010、2015、2016）；2003/2002/1002/1001/2009/1013/1004/2013/2014/2001/1010 及带订单/计划/批次/客户/外部单号的单据一律拒绝 → 桌面 ERP 审核（原生审核有自动镜像单、MRP/PO/外协回写等副作用，CLI 不得近似）。写前打印每行 `物料 \| 数量 \| 账本行数 \| 现存量` |
| `stock-check [-Item 物料 [-Warehouse 仓]] \| [-Days n]` | 只读。按 ERP 自带 `proc_kczz_mxz_check` 的口径核对 总账（kc_kczz.amount_now 之和）vs 明细账（201303 期初 + 已审核 s − 已审核 f），标 `MISMATCH` / `MULTI-ROW`。**每次库存写入后必跑并汇报** |
| `item-new -Item -Name [-Spec] [-Unit]` (010403) | 物料主文件 |
| `bom-add -Item <父> -Sub <子> -Amount <单耗>` / `bom-del -Item <父> [-Sub]` (010408) | BOM 行（父子存在校验；add 同对替换） |
| `supplier-new -Client -Name` (010415) | 供应商 |
| `exec -Sql "INSERT/UPDATE/DELETE ..."` (010116) | 原始事务 SQL。**v5 双联锁**：shell 须 `ERP_CLI_EXEC=1`，且拒绝受保护操作员 mll 的会话（维护用专用操作员，如 agent001）；**v5.1**：每句一行（多行语句会被拆开而拒绝）、UPDATE/DELETE 必须 WHERE、第二语句（空格拼接）拒、SELECT INTO 拒、**xt_yh / xt_yhqx / xt_rz 拒**（走 user-* / grant / revoke）；DRY-RUN 默认 |

### 事件表（kc_event_type 全 30 个）
- 入库：1001 采购 / 1002-1003 生产 / 1004 外协 / 1013 外协退料 / 1005 其他（1006 修复、1007 盘盈、1010 销售退、1011 车间退、1012 赠送、1014 工具退）
- 出库：2001 销售 / 2002 生产领料 / 2003 补领 / 2009 采购退货 / 2013 外协领料 / 2005 其他（2004 返修、2006 盘亏、2007 报废、2010、2014 外协补料、2015 工具领用、2016 工具遗失）
- **开单（stock-new）任何事件都可；审核（stock-audit）只走纯库存事件白名单（见上表），其余事件开了单也到桌面 ERP 审核**
- **CLI 拒绝（双边业务，走桌面 ERP）**：1008/2008 调拨、1009 库位变更、2011/2012 办事处发货；「取消/收回已审核单据」= 桌面 ERP「库存单据回收处理」，CLI 不做反向冲回

## 常用查询配方（真实表结构）

```sql
-- 实时库存（中文品名）
SELECT k.item_no, i.item_name, k.warehouse, k.location, k.amount_now
FROM kc_kczz k JOIN jc_itemdata i ON i.item_no=k.item_no WHERE k.amount_now > 0
-- 采购在途/交期（交期在明细行上）
SELECT d.stock_no, d.item_no, i.item_name, d.amount, d.delivery_amount,
       CONVERT(varchar(10), d.delivery_date, 120) AS 交期, d.status
FROM cg_stock_detail d JOIN jc_itemdata i ON i.item_no=d.item_no
WHERE d.delivery_date >= '2027-01-01'
-- BOM 展开
SELECT b.item_no, i.item_name, b.amount FROM jc_bom b JOIN jc_itemdata i ON i.item_no=b.item_no
WHERE b.f_item_no='父物料号'   -- 注意物料号常以 0 开头，是字符串
```

## Agent 陷阱（bash/PowerShell/TDS）

1. **bash 里的引号会被吃**：SQL 值用 `CHAR()` 拼接（`CHAR(65)+CHAR(66)`='AB'），或整条命令用 `powershell -Command '单引号'` 包裹。
2. **PowerShell 5.1 无 BOM UTF-8 = 乱码**：erp.ps1 必须保持 UTF-8 **带 BOM**（改文件后如乱码，重写 BOM）。
3. **PS 陷阱**：`byte -shl 8` 溢出（用 `*256`）；范围切片要 `[byte[]]` 显式转；`Write-Host` 不进管道。
4. **SQL Server 2000**：GROUP BY 聚合要派生表包装；`CAST(COUNT(*))` 必须带 `AS varchar`；RAISERROR sev16 **不中断批处理**（必须 ROLLBACK+RETURN——CLI 已内置，写自己的 exec 时注意）。
5. **DB-Lib ERROR/EINFO 的 msgLen 是小端**（与 TDS 包头大端相反）。
6. **服务器握手超时 ~200ms**：读包按包头长度精确读即返回（引擎已内置）。
7. **数值/日期列**（2026-11-24 起已修）：decimal/numeric 按 scale、money、datetime/smalldatetime 均正确解码（尾零去掉，日期 `yyyy-MM-dd HH:mm`），可直接 SELECT，不再需要 `CAST`；旧版会输出乱码或崩 "GetString Index and count"（备份 `erp.ps1.bak-20261124-eom-only`，回归脚本 `erpquery/_extract/validate_erp_decoder.py`）。同日 `Read-TillQuiet` 改为收到 EOM 包即返回，单条 query ≈2.4 s → 0.6 s（备份 `erp.ps1.bak-20261124-eom`）。
8. **清理/删除必须精确单号列表**——LIKE 前缀会扫到真实业务单据（FK 曾救一命）。

## v5.1 验证记录（2026-11-26，三轮对抗审计：SQL 守卫 / 口令 / 登录）

- 发现（v5.0 正式库只读探针）：① T-SQL 不需要分号——`SELECT 'first' AS a SELECT 'second' AS b` 返回两个结果集，首词白名单可被绕过；② `query`/`table` 可读 xt_yh 明文口令（32 个操作员）；③ `login -Pass` 与 erp-bridge 的登录把口令放在命令行（进 PowerShell 事件日志），bridge `login -Bh mll` 可直接拿到管理员会话；ERP-CLI.md/erp.ps1 注释里还写着管理员口令明文（已清除）。
- 修复：`Get-SqlSafeText`（字面量打码、注释剥离）+ `Find-DepthZeroKeyword`（括号深度扫描第二语句）；`$SqlSecretPattern`（xt_yh/yhmm）读路径拒绝；`-FromStore` / `ERP_PASS`；login 拒 mll、会话文件名校验；`Assert-WriteStmts` 加第二语句/WHERE/xt_rz；exec 拒身份/权限/审计表；`Assert-TransportSafe` 作为 `Invoke-ErpQuery` 的传输层最后一道（每个批处理）。erp-bridge.ps1 login 改为 `erp.ps1 login -User <bh> -FromStore`（不再读 xt_yh、不再传口令）。
- 自测：守卫函数单元测试 62 例全过（`v51_guard_tests.ps1`：空格拼接、`;`、换行、注释藏句、`[xt_yh]`、子查询、UNION/CASE/子查询放行、INSERT…SELECT 放行、无 WHERE 拒、xt_rz 拒、GRANT/SHUTDOWN/EXEC 传输拒）。正式库回归 `v51_live_test.sh`：只读守卫、登录守卫（mll 拒、文件名不符拒、exec 默认会话拒）、临时菜单 grant→写路径 dry-run→revoke（97→101→97）、agent001 `-FromStore` 登录 + exec 守卫（无 WHERE/第二语句/xt_yh/GRANT 全拒）+ 测试单据清理 + logout 删除会话；`stock-check -Days 3` 59 行 0 问题。测试单 s202605712 / f202605538 已删除，kc_kczz 未变（N3140SFSL071Q 14）。
- 残余风险：底层仍是 sa 通道；同一 Windows 账号可改脚本/设环境变量绕过代码级联锁——边界仍是服务端 xt_yhqx + gate 规则 + xt_rz/write-log 事后审计；旧探针脚本 probe_dbs.ps1 / tmp-iqc-emp.ps1 读 xt_yh，现会被拒（属预期）。
- 补充（17:45，回归修复）：④ v5.1 的 xt_yh 读拒绝把 erp-bridge.ps1 也打断了——`resolve`（绑定命中后取姓名/权限数）和 `bind`、`-AllowNameMatch` 都走 `erp.ps1 query … FROM xt_yh`，被拒后子进程 stderr 在 `$ErrorActionPreference='Stop'` 下直接终止，机器人对缓存失效的已绑定用户会认不出身份。修复：新增只读 `whois`（代码固定列：编号~姓名~权限数~备注，不含口令；`-User <bh>` 或 `-Name <显示名>`），bridge 的 `Erp-Query` 全部换成 `Erp-Whois`。验证：resolve 蔡丽娟 id → clj/41 权限（四库）、赵利燕 id → ckzw/93、未绑定 id → not-found exit 2、`-AllowNameMatch 蔡丽娟` → exact clj、`whois -Name 仓库账务` → ckzw。教训：改 erp.ps1 的读守卫后必须回归 bridge 的 resolve/bind。

## v5 验证记录（2026-11-26，事故后按原生 SQL 重写写入层）

- 事故：机器人用 SQL 直接开 2500413（2003 补领料；-DeptNo 10501 不是真实部门、h_date 带时分秒、明细库位空）→ 以 mll 会话 `exec` 改自己单据的 sf_flag → `-AllowNegative` 超发审核 → 「退料冲回」反向 1011 单两行无库位 → kc_kczz 出现 '' 孤儿行 → 使用者手工改库位又撞主键、产生负数行。总账已按原生结构修复（116/14/92），明细账/核对表快照一致。
- 逆向依据：PB 客户端 `E:\新N ERP\nuvo\kcgl_w.pbd`（w_ckd_sh / w_ckd_sh_auto / w_rkd_sh / w_tzd_sh / w_kcdj_hs_cl / w_kcdb_kd / w_kwbg_kd 内嵌 SQL）+ 库内 `proc_kczz_mxz_check`（导出脚本 pbd_entries.py，dump 在 workspace pbd_dump_*）。原生审核 = 每行一条 `update kc_kczz … where warehouse=… and item_no=…`（不看库位、不查足量），副作用按事件/引用各不相同。
- 正式库受控自测（测试单 -ByMan V5-TEST 共 6 张，已全部删除；kc_kczz update_date 未变）：坏部门/坏仓库拒；`-Commit` 无 `-Note` 拒；写命令无 `-SessionFile` 拒；`exec` 无 ERP_CLI_EXEC 拒、mll 会话拒；入库 dry-run 走到缺账本行的 INSERT 路径（回滚）；出库 999 拒（exit 2）、`-AllowNegative` 放行到 -985（仅 dry-run）；2003 拒；带 order_no 单拒；`-Warehouse` 不符拒；单号不存在拒；`stock-check` 全 ok；order_no 回归（REF1 已写入）。mll 为测试临时开通的库存菜单已回收（97→101→97，六菜单 qx=0，仅 lmc 标签由过期的外协名改为库存名）。
- 边界：机器人与本机用户同一 Windows 账号，代码级联锁可被改文件/设环境变量绕过——真正的边界是服务端 xt_yhqx 权限 + gate 规则 + xt_rz/write-log 事后审计；建议定期 `stock-check -Days 3`。

## v4 验证记录（2026-11-16）

- 负例全拒：`-Database 'newnuvo] USE [nuvo] --'` 括号注入 / SELECT INTO / 换行走私第二句（`table -Where "1=1\`nSELECT yhmm..."`）/ exec 走私 `SELECT 1; EXEC xp_cmdshell` 与 `SELECT 1; SHUTDOWN` / 写命令带 `-Database nuvo`（会话库绑定拒）/ revoke mll（保护清单）/ 幽灵供应商 / 幽灵 PoNo。
- TOCTOU 实证：入库40 → 领料30审核（40→10）→ 第二张30审核**拒**（insufficient stock，库存保持10不落负）。
- 误判负例：`item-new -Name '[err fake failure] probe' -Commit` → `[committed]`（判败不看输出文本）。
- trim 实证：`-Warehouse ' 01 '` 入库审核后 kc_kczz **单行合并**（10+5=15），无幻影库位。
- ACL 实证：session/identity/login-blob 三文件均仅本用户+SYSTEM+Administrators。
- 修复中顺带发现的两个自伤 bug（已修）：单语句返回解包致 `$stmts[0]` 变 Char（`@()` 包裹）；写守卫误用读黑名单把自家 UPDATE 全拦（写黑名单分家，只拦 EXEC/DDL/系统面）。
- 测试残留已清零（s202605495/496、f202605342/343、kc_kczz、jc_itemdata AUDIT4ERR）；xt_rz 审计行按惯例保留。

## v3 验证记录（2026-11-12）

- 负例全拒：exec 分号走私 DROP / SELECT INTO / 负数量 / 1e3 / 重复确认 / 双审核(TOCTOU) / 超发9999 / 缺库存行 / 幽灵物料 / 影子账号" mll" / user-passwd mll / revoke 后同 session 立即拒。
- 正例全通：PO 2026003049(税13)→s202605409 收货(库位Z2,继承供应商)→审核(库存60+PO回写已完成)→f202605304 领料20→审核(60→40)；三库位行独立（''=8/Z1=11/Z2=60）；s/f 池接续正确；审计行真实菜单名+FAILED 行落档。
- 测试数据已全部清理（PO/单据/物料/账号/库存残留=0）；xt_rz 的测试审计行有意保留（审计日志不可篡改）。
- 已知边界：login 快照 perms 显示可能少于实际（多包静默截断）——仅显示用，写权限实时查，无影响。
