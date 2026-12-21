# QMS-CLI — KUSTOM 质量管理系统（N质量管理）只读接入手册（给 agent 用）

> 对应 ERP 那套的 `D:\work\sksoft-erp\ERP-CLI.md`。企微身份门控流程见 `D:\work\kustom-qms\qms-wecom-gate-prompt.md`。
> 本目录所有组件**只读**：执行器只放行单条 SELECT，没有任何写入/代办能力。
> 2026-11-26 第二版：纠正了第一版"只有一个库、来料检验是历史档案"的错误结论。

## 1. 系统是什么

| 项 | 值 |
|---|---|
| 客户端 | VB6，带源码在 `D:\N-质量管理B版\`（`MDIF1.frm` 菜单树、`Module1.bas` 连接串、`ClsQx.cls` 权限类、`IQCllxg.frm` 来料检验录入/检验单读写）。实际在用的是服务器共享 `\\ZLGL\N-质量管理\opgl*.exe`（2018-11 ~ 2020-03）、`QA检验.exe`（2023-07）；桌面快捷方式 `N-质量管理` → `N-质量管理.exe` 启动器。**opgl.exe 正在运行时不要动它**（`HOTKEY.bas` 里有 `taskkill /im opgl.exe`） |
| 数据库 | SQL Server 2005（9.00.1399）@ `192.168.1.153`，主机名 `ZLGL`，**两个库，都在用**：`NUVOSQL`（质量系统：来料检验、QA、过程失效、巡检、例行试验、供应商、物料、文件、仪器……每天在写；源码里的 `cn` / `CNN`）和 `KUSTOMSQL`（车间检验：插件过程检验、排产看板、质量目标，另有客检/不符合项/月度质量报告；源码里的 `CNNN`）。同名表在两个库里**内容不同**（检验单：N 235,524 条到今天 / K 35,683 条止于 2017-08；操作员编号 YXQ 同一个人两边不同） |
| 账号 / 权限 | 两个库各有 `system`（YXQ 编号、NAME 登录账号、yhxm 姓名、ksmc 部门、QX：-1 = 管理员、lastlogintime）、`sys001`（菜单字典：BH 三位码、MC 名称）、`sys002`（userid = YXQ 文本、qxh = 'R_码'、qx '1'/'0'）。客户端规则（`Module1.bas CheckQx`）：只把该用户 sys002 里 qx = 1 的菜单置为可用，**没有"先全部禁用"这一步 → 没有 sys002 行的账号 = 菜单全开**（例：NUVOSQL 的 wyl 汪艳玲）。两库菜单字典不同：N.sys001 208 个；K 多 R_63/64/74/75/76/315/316/317/318/811/812/822/913/914，且同码不同名（N 的 R_913 = "K-入库查询"）→ 机器人各项的菜单码按库各定一套（`qms_queries.MENU_NAMES`），**绝不能把 K 的码拿到 N 里查**。**绑定按登录账号名（NAME）逐库绑，绝不跨库用 YXQ** |
| 凭据 | `D:\work\kustom-qms\qms-db.json`：server/database/user + `pwd_secure`（DPAPI，仅 Windows 用户 pc 可解）。解不开时回退解析 `Module1.bas` 的 `OpenCNNN` 连接串。**不要打印口令，永不 SELECT `system.PWD`**。`SYSTEM.ini`/`Server.ini` 里的 192.168.1.79 已失效 |
| 在用 / 停止 | 在用（最新日期）：检验单、数据汇总、综合评定记录、IQC记录一览表、QA检验单、过程失效、质量巡检记录、回用记录（2026-11-26）；例行试验（2026-10）；ROHS录入（2026-01）；IQC月份表 = 趋势图数据（2026-04）；月度统计/年度统计 = 供应商评价（2025-12）；供应商表、商品表、文件表、仪器表（台账）；K：QC工序表、三工段插件、目标完成统计（2026-10）、目标分解。**已停止**：返修记录 2017-03、报废表 2020-03、信息表（质量反馈）2022-08、试用跟踪记录 2014-01、综合指标完成 2017-12；图表旧表 检验汇总 2018-05、QC统计 2019-05、PPM*/过程失效月统计/过程失效率/QC月份表 2013–2019 |
| 记录文件 | 服务器共享 `\\ZLGL\N-质量管理\`（本机不用映射盘就能读）：`数据保存\` 来料检验单 TXT 106,462 份（文件名 `<yyMMdd><3位序号>.<类别>-<物料编码>.txt`，2017-09 至今、每天在写；`检验单.检验记录` = 文件名去掉 .txt）；`QA检验记录\` QA 检验单 TXT 10,096 份（`<检验编号>-<型号>.txt` = `QA检验单.检验记录`）；`巡检记录\` 巡检单 XLS 3,227 份（`质量巡检记录.链接名`）；`例行试验\` 试验报告 Word 99 份（前缀 = `例行试验.编号`，早年只有日期序号）；`数据列表\` 来料检验模板 TXT 119 个（文件名 = 物料类别 = `商品表.分类` / `分类表.分类`）。本地 `D:\N-质量管理B版\DataBack` 是 2022 年前的旧副本，别用；源码里的首选模板路径 `\\Zlgl\技术资料\检验模板\` 已不存在 |

## 2. 目录里的文件

| 文件 | 作用 |
|---|---|
| `qmsquery\qms_exec.ps1` | 只读执行器：`-Job job.json -Out out.json [-MaxRows 20000] [-Timeout 120]`；job = `[{"id","sql"},…]`，单条 SELECT/WITH，禁 `;`、OPENROWSET/OPENQUERY/xp_/sp_；输出 UTF-8 JSON `[{id, ok, ms, cols, rows, n, truncated} \| {id, ok:false, error}]`；每个 job 的 DataReader 在 finally 里关（修之前一个 job 报错会拖垮同批后面的 job） |
| `qmsquery\qms_queries.py` | 查询目录 47 项（§4），只拼 SQL：`q(key, name, menu, desc, params, build, db="nuvo"\|"kustom", live, stopped, table, date_col, note)`；`MENU_NAMES` 按库的菜单码→名称；`GROUPS` 分组 |
| `qmsquery\qms_sheets.py` | 读服务器上的 TXT：`parse_iqc`（检验单）、`parse_qa`、`parse_template`（检验模板）、`markdown`、`write_xlsx`、`list_templates`；`SHARE_ROOT` = env `QMS_SHARE_ROOT` 或 `\\ZLGL\N-质量管理` |
| `qmsquery\qms_query.py` | 查询 CLI（§3）：身份、权限、截断/空结果提示、检验单原文、模板、导出、日志 |
| `qms-bridge.ps1` | 身份桥：`resolve / users / bind / unbind / perms / list`（用法见门控文档；`-Database nuvo\|kustom\|both`，参数不能叫 `-Db`——和 Debug 别名冲突） |
| `qms-wecom-map.json` | 绑定表（只由 bridge 写）：`by_wecom_id[wob_id] = { name, yhxm, ksmc, accounts: "账号" \| {nuvo:"账号", kustom:"账号"}, note, approved_by? \| pending:true }`；第一版的 `{yxq, name}` 仍能解析（按 name 落到 KUSTOMSQL） |
| `skills\qms-query\SKILL.md` | 机器人 skill（怎么选查询、怎么说人话） |
| `qms-wecom-gate-prompt.md` | 企微身份门控流程 |

## 3. 查询 CLI

```
python D:\work\kustom-qms\qmsquery\qms_query.py list
python D:\work\kustom-qms\qmsquery\qms_query.py <key> [--kw --since --until --days --month --year --line --dept --supplier --model --item --type --status --limit --detail --json --out <文件>] (--wecom-id <wob_…> | --account <登录账号>)
```

- 身份：服务里用 `--wecom-id`（查绑定表，按这项查询所在的库取对应账号）；本地调试用 `--account <NAME>`（权限照样实时校验；`cwm` 在两个库里都是管理员）。
- 权限（逐库，照客户端）：`QX = -1` 全通；该账号在 sys002 有行 → 需要 `qxh = <菜单码> AND qx = '1'`；没有行 → 通。无权限 → 退出码 2，正文是给对方看的中文（"你的质量系统账号王建（质管部）里没有开通「仪器查询」…"）。
- 输出：Markdown 表。首行 `<名称>（条件）　共 N 条` 或 `符合条件的超过 N 条，这里列出最新的 N 条（要看全部请让我导出 Excel）`（多取 1 行判断截断）；0 行 → "没有查到…记录" + 该表最新一条的日期（`table`/`date_col`）或"历史数据，止于 X"；`--out` → `已导出 <文件名>：…，共 N 行、M 列[；符合条件的不止这些]。\n文件：<绝对路径>`。
- 检验单原文 / 模板：`iqc_sheet --kw 261126001.3`（或 `--kw 木箱 --since …` 取最新一张）、`qa_sheet --kw QA26110076` 或 `--model Camber25`、`iqc_template --kw 电容` 或 `--item N612K66DTA11Q`（按物料的类别）、`iqc_templates [--type 结构件类]`。
- 退出码：0 正常 / 2 未开通·无权限·参数不对·未知 key（正文可直接发给对方） / 3 出错。
- 日志 `qmsquery\_logs\query-log.jsonl`：ts, via, wecom, db, key, params, account, ok, rows, ms, out, error。
- 日期参数：`--since/--until YYYY-MM-DD`（until 含当天；只给到年月 = 整月）、`--month yyyy-MM`、`--year`、`--days`。月份列有三种类型（文本 'yyyy-MM' / int yyyyMM / int yyMM），目录里按表处理了；手写 SQL 时别拿 '2024-01-01' 去比 int 月份列。
- 导出：`.xlsx`（openpyxl：表头加粗、冻结、筛选）/ `.csv`（utf-8-sig）/ `.json`，最多 5 万行；相对文件名 → `D:\work\kustom-qms\exports\<使用人姓名>\`。

## 4. 可查项（47 项；`python qms_query.py list` 带说明和参数）

- 车间插件检验（在用，KUSTOMSQL）：qc_daily 过程检验明细 · qc_month 月度汇总 · qc_defect 工序不良明细 · qc_schedule 三工段插件排产看板 · qc_inspectors 检验员名录
- 质量目标（在用，KUSTOMSQL）：goal_progress 完成情况 · goal_annual 年度目标
- 来料检验（在用，NUVOSQL）：iqc_records 记录 · iqc_reject 不合格记录 · iqc_sheet 检验单原文 · iqc_templates 模板类别清单 · iqc_template 检验模板 · iqc_supplier 供应商到货质量汇总 · iqc_buyer 采购员统计 · iqc_month 月度汇总 · iqc_rohs ROHS 检验记录 · iqc_list IQC 记录清单 · item_iqc 物料来料检验历史 · item_track 物料批次跟踪（数据汇总）· reuse_records 不合格品回用记录
- QA 最终检验（在用）：qa_records 记录 · qa_month 月度汇总 · qa_sheet 检验单原文（按机型 = 该机型的检验要求）
- 过程失效 / 修理：pf_records 记录 · pf_month 月度汇总 · pf_cause 原因统计 · repair_records 返修记录（历史）
- 生产现场巡检（在用）：patrol_records 记录 · patrol_summary 月度汇总
- 质量趋势 / 例行试验：quality_trend 月度趋势（IQC/QA 合格率）· routine_tests 例行试验（高温、低温、振动、跌落 + Word 报告文件名）
- 供应商 / 物料：supplier 资料 · item 物料清单 · supplier_eval 月度评价 · supplier_eval_annual 年度评价 · supplier_rating 综合评定表（历史）
- 体系文件 / 仪器：doc_list 文件发放记录 · instrument 仪器台账
- 历史档案（已停止登记）：scrap_records / scrap_supplier / scrap_month 物料报废 · feedback_records / feedback_stats 质量反馈 · kpi 月度质量指标 · customer_inspection 客检验货 · nc_records 不符合项 · monthly_report 月度质量报告目录

## 5. 目录没覆盖时手写只读 SQL

- 先查列名：`SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH FROM NUVOSQL.INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = N'检验单' ORDER BY ORDINAL_POSITION`；行数：`SELECT t.name, SUM(p.row_count) AS n FROM NUVOSQL.sys.tables t JOIN NUVOSQL.sys.dm_db_partition_stats p ON p.object_id = t.object_id AND p.index_id IN (0,1) GROUP BY t.name`；最新日期：`SELECT CONVERT(varchar(10), MAX(送货日期), 120) FROM NUVOSQL.dbo.检验单 WITH (NOLOCK)`。
- SQL 2005 的坑：`sys.databases` 列叫 `compatibility_level`；`sys.dm_db_partition_stats` 的行数列叫 `row_count`；`dm_os_sys_info` 没有 `sqlserver_start_time`；`LEN()` 不收 ntext（"参数数据类型 ntext 对于 len 函数的参数 1 无效"）→ `LEN(CAST(x AS nvarchar(max)))`；中文表名用三段名 `NUVOSQL.dbo.[检验单] WITH (NOLOCK)`；段落/供应商编号/销往国有尾随空格。
- 不碰：`system.PWD`；HR/工资/生日类表（K员工表、各部门名册、质量部工资表、病事假）不进目录。
- 目录外的查询没有自动权限校验——先确认对方在客户端里有对应菜单（`qms-bridge.ps1 perms -Account <账号>`）。

## 6. 记录文件格式（维护 `qms_sheets.py` 时看）

- **来料检验单 TXT**（数据保存，GBK 或 UTF-8 都试，CRLF，147 或 155 行）：第 0 行抽样方案级别，1 送货单号，2 订单号，3 记录编号，4 物料名，5 型号规格，6 供应商名，7 检验标准，8 来料数，9 见抽样方案，10 物料编码，11 量具；正文从第 12 行起，每个类别 = [抽样方案等级, 抽样数, AQL] 三行 + 检验项（每项 3 行：要求、重缺陷、轻缺陷，检验员填 ok 或留空），中间夹 `Ac:n` / `Re:n` 标记行（位置固定：18/25/35/45/…）；类别头的行号 12 外观、29 尺寸、46 电性能、63 抗电强度、76 材质、87 可焊性、98 表面镀层、109 环保特性、119/131 备用（后面的类别会因项目数不同偏移几行，按"最近的类别头"归类别）；尾部 = 不合格内容、检验员、送货日期、检验结果（'     √合格   不合格'，√ 在哪边就是哪个），可有确认人 + 日期。解析靠标记行和尾部日期定位，**不要靠固定行号**（第一版按固定 18 行一块切，30/400 张切错）。
- **QA 检验单 TXT**（QA检验记录）：0 检验编号，1 型号，2 工作电压，3 销往国，4 订单号，5 订单数，7 检验日期，8 送检数，9 抽样数，10 不合格数，11 maj，12 min，13 物料编码，14 检验方式，15 检验内容，19 检验结果；第 20 行起每条检验项 = 一行文字 + 2–3 行值（'' / '0' / '—'）；最后一个 '∕' 之后是检验员、审核人。
- **检验模板 TXT**（数据列表）：类别名行 + 1–3 行抽样方案（等级 / AQL / 抽n件）+ 每条要求一行、后面跟 ok 或空行，没有 Ac/Re；尾部 `标准：` `W18` `设备：` `量具` `完`。物料 → 模板：`商品表.分类` 就是模板名（`▲` 前缀是关键件标记，'电阻' 与 '▲电阻' 是两个类别）；`商品表.类别名称` 是大类（元器件类 / 结构件类 / 外协件类 / 紧固件类 / 包装类 / 印刷类 / 箱体类 / 辅料类 / 产品类 / 关键材料 …）；不少物料 `分类` 是空的。`分类表.TEXT` 全空，模板只存在于文件里。
- 巡检单 XLS 是旧二进制格式，本机没装 xlrd → 只给文件路径。源码里检验单 TXT→XLS 的转换在 `IQCllxg.frm 模板3/模板4`（按行号塞单元格）。

## 7. 机器人侧挂载

- `D:\work\dws-chat-agent\config.json`：`agents.pi-worker.options.extensions` 加 `…\runners\qms_query_tool.ts`；environment `DWS_QMS_QUERY_SCRIPT` / `DWS_QMS_WECOM_MAP` / `DWS_QMS_EXPORT_DIR` / `DWS_EXPORT_DELIVER_SCRIPT`（默认 ERP 的 `D:/work/sksoft-erp/erpquery/export_deliver.mjs`）；skills 池 `"qms-query": "D:/work/kustom-qms/skills/qms-query"`。
- 工具文件 `D:\work\dws-chat-agent\src\dws_dm_agent\runners\qms_query_tool.ts`：`QUERY_KEYS` 常量必须和目录一致（2026-11-26：47 个全部一致）；仓库没有构建步骤，pi 用 jiti 运行时加载 → **改了工具文件要重启服务才生效**；CLI 每次调用都是新进程，不用重启。
- 导出推送：`export_deliver.mjs`（ERP/QMS 共用）。wecom-cli 只读得到"它自己启动时所在目录 + 账户 Temp 文件夹"里的文件（源码 `C:\Users\pc\AppData\Local\Temp\wecom-cli-src\wecom-cli-main\crates\wecom-cli\src\main.rs:40-61`，roots = [cwd, pinned Temp]，没有环境变量可放宽），机器人服务的工作目录是 `D:\work\dws-chat-agent`，所以第一版所有导出都推送失败、落到共享目录 `\\DESKTOP-QM7LRNB\erp-exports\<姓名>\`。2026-11-26 起上传那一步在文件所在目录启动（备份 `export_deliver.mjs.bak-20261126-cwd`），脚本每次导出都新起进程，不用重启就生效；真实推送只能在服务里验证（ZCode 会话里 wecom-cli 一律 "需要授权"）。
- 重启服务：`powershell -NoProfile -ExecutionPolicy Bypass -File D:\work\dws-chat-agent\scripts\restart_agent.ps1 [-DryRun]`（自提权，本机不弹 UAC；先等 `state\runtime.json` 的 active 为空再停服务，空了再等约 20 秒收尾；`taskkill /T` 停整棵进程树；按命令行清掉残留的上次重启 powershell；用 Start-Process 起 `scripts\start-bot.ps1`；日志 `state\restart_agent_<时间>.log` 是 UTF-16，用 `iconv -f UTF-16LE -t UTF-8` 看，末尾出现 `--- done` 才算完；`-DryRun` 只等空闲 + 清理 + 核对，不停服务）。计划任务 `dws-chat-agent-autostart` 10 分钟内也会拉起。**先问用户再重启**。
  - 坑①：不能在 `*>` 重定向的包装脚本里用 `&` 调 start-bot.ps1 —— 孙进程继承日志管道的写端，脚本永远等不到 EOF（2026-11-26 16:48、23:36 两次各挂住一个提权 powershell 7 小时 / 20 分钟）。
  - 坑②：函数 `return @($j.active)` 会被输出流展开（1 个元素 → 没有 `.Count` 的单个对象，0 个 → `$null`），2026-11-26 23:36 因此把"还有 1 个对话在处理"判成空闲，打断了马凌良正在回答的问题（重启后服务自动重跑补答上了）。现在返回哈希表并对 0/1/N 三种情况测过。
- ZCode 会话里 qms_query 工具不挂载，直接用 CLI。

## 8. 这次的教训（以后别再犯）

1. **先盘点再下结论**：第一版只接了客户端配置里写的 KUSTOMSQL，就告诉用户"来料检验 2017 年 8 月后没记录"。实际主库是 NUVOSQL（源码里两个连接，登录日志也对得上）。接任何老系统：列出服务器上所有库 → 每张表的行数和最新日期 → 看客户端源码/运行日志确认哪个库在写。
2. **"查不到"≠"没有"**：工具返回 0 行先怀疑自己的时间窗口（旧目录默认最近 365 天）、默认 limit、权限过滤，再看数据本身。
3. **权限模型要照客户端代码来，不要想当然**：客户端没有"默认禁用"，没有权限行的账号全开；菜单字典两库不同；绑定要按账号名逐库。
4. **用户的业务描述是最重要的线索**（"检验记录是 TXT，17 年后改 TXT 保存""每天在记录"）——找不到数据时顺着用户说的文件格式去服务器共享上找，别只盯着数据库。
5. **配置文件里的地址可能是旧的**（`Server.ini` 的 192.168.1.79），以源码连接串 + 实际连通性为准。
6. **发文件失败要查到根因**（wecom-cli 的目录限制），不要满足于"共享目录兜底"。
7. **"空闲"判断本身要拿 0/1/N 三种数据验证**再拿去停生产服务：PowerShell 函数返回数组会被展开（见 §7 坑②），一次误判就打断了用户正在进行的对话。
8. **包装进程挂住要查到根因**（子进程继承日志管道写端，见 §7 坑①），不要靠写死 PID 去杀残留。
