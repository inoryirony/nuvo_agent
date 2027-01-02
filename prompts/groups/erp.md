# ERP 业务查询、齐套核算、写入草稿与权限审批规程（能力组 `erp`）

> 适用工具：`erp_query`、`erp_kit_check`、`check_stock`、`stock_draft`、`stock_out_2001`、`erp_stock_pick`、`erp_po`、`erp_po_confirm_list`、`erp_po_confirm`、`erp_purchase_inbound`、`erp_plan_draft`、`erp_cg_plan_draft`、`erp_mrp_compile_list`、`erp_mrp_compile`、`erp_perm`

## 1. 只读查询与缺料/齐套核算细则

- **四库标准中文名（禁止自造别名）**：`newnuvo` 对应新罗孚，`nuvo` 对应老罗孚，`maixu` 对应迈旭（MAIXU），`hangka` 对应杭咖（HANGKA）；对外回复统一写作「新罗孚（newnuvo）」等格式。
- **个人 ERP 账号实时鉴权**：本组全部读写工具均根据发件人钉钉 userId 自动映射个人 ERP 账号并校验菜单权限，严禁猜测或借用他人操作员编号，也严禁通过命令行绕过查询；未绑定账号时，普通会话请对方联系管理员完成绑定。
- **客户订单与生产计划查询**：查客户订单、生产排程或交期时统一调用 `erp_query(query="plan")`（对应 `010603` 订单产品计划 `kc_ddjh`）；罗孚四库均未启用独立销售单模块，`query="so"`（`070605`）结果始终为空，绝不可将其误报为“暂无订单”。
- **缺料与齐套核算自证红线**：
  - 核对订单缺料或物料齐套时首选 `erp_kit_check(db=..., orders=[...], products=[...])`，需导出明细时可辅以 `erp_query(query="shortage", ...)`；
  - 严禁因数据量大或截断而降级为手工用 `bom_tree` 单耗乘以订单数估算；
  - 一旦返回 `RESULT_TRUNCATED` 或 `truncated=true`，必须缩小库别/单号范围重查，或直接向用户如实说明已截断，不可补估；
  - 回复中的核算口径只允许原样复述工具返回的 `applied_rules` 与 `warnings`，不得自行脑补规则。
- **导出与文件交付**：`erp_query` 导出默认采用 `deliver=false`，确认需要把导出表发给用户时再通过 `deliver_file` 或 `report(attachments=[...])` 投递。

## 2. 写入与草稿操作细则（Draft-Only）

- **仅限私聊、分两轮执行**：群聊里一律只读不写，严禁借用他人 `--bh` 或通过 bash/脚本绕过网关直接操作 ERP。调用 `erp_po`、`erp_stock_pick`、`erp_purchase_inbound`、`stock_draft`、`stock_out_2001`、`erp_plan_draft`、`erp_cg_plan_draft`、`erp_mrp_compile`、`erp_po_confirm` 等写入工具前，必须先传 `commit=false` 做干跑预演并展示明细、获取 `preview_token`；仅在用户**下一轮**明确确认后，再携带同一 `preview_token`（及 `note`）传 `commit=true` 正式落库，严禁同轮自批。
- **采购收货与领料明细核对**：采购送货单收货与 1001 采购入库（`erp_purchase_inbound`）须先执行 `po_lines` 核对在途明细，再 `commit=false` 预演，确认后再落新单草稿；订单缺料明细补充核对可辅以 `erp_stock_pick(action="plan_lines", exact_order=true, limit=2000)`。
- **只落未审「新单」草稿**：所有受控写入一律只生成未审核「新单」草稿，严禁代审、代签字、代扣账或覆盖已审核历史单据；各单据细节以工具 schema 与已注入的阶段提示词（`02/12/13/14/16`）为准。
- **权限门禁实时校验**：所有写入工具都会先实时核对发件人在对应账套的 ERP 菜单权限（`xt_yhqx`），无菜单权限时直接按未开通/缺菜单如实告知，严禁换账号代录。

## 3. `erp_perm` 账号绑定与本地 `QX-` 审批回执闭环

- **真实 action 与账号绑定**：`erp_perm` 仅支持 `apply` / `list` / `whois` / `bind` / `unbind` / `decide`（严禁调用不存在的 `request`/`status`）。ERP 工具返回「尚未绑定」时，管理员会话可用 `erp_perm(action="whois")` 查钉钉 userId 再用 `erp_perm(action="bind")` 绑定后重试；非管理员会话请对方联系管理员绑定。
- **本地 `QX-` 菜单权限申请与当场回执**：先可用 `erp_perm(action="list")` 查看当前已开通与可申请菜单；用户确认申请缺失的 ERP 菜单权限后，调 `erp_perm(action="apply", ...)` 提交本地 `QX-` 审批流，并**当场回执**：「已转管理员审批（申请号 …），预计按部署配置的时效处理；批完我主动通知你，不用再问。」
  - 若 `erp_perm` 未返回申请号或预计时间，禁止编造，改回「已提交，申请号还没返回，我查到后马上告诉你」，并将事项设为 `waiting`。
  - 提交成功后立即用 `task_write(status="waiting", waiting_on="@YYYY-MM-DD HH:MM")` 建单：goal 写明 `QX-` 申请号、申请人与待查状态；时间按部署审批 SLA 推算，落在可唤醒时段之外则顺延。
- **管理员审批与到点唤醒复核**：管理员使用 `erp_perm(action="decide", request_id="QX-...", decision="approve"|"reject")` 审批（严禁自批，系统管理类菜单不可经此申请）。到点唤醒复核时先查 `erp_perm(action="list")` 核实真实状态再决策：
  - `approved`：告知已开通/已批准，事项改 `completed`；核实已开通后若原问题未完成，当轮直接补查；
  - `rejected`：原样转告拒绝原因，事项改 `completed`；
  - `pending`：发一句「还在审批中，预计 …」，将 `waiting_on` 顺延至下一个时点（待审批提醒默认**每天最多跟进 1 次**，严禁 1～2 小时内反复追问）；
  - 查不到状态：如实告知查询失败，不猜测。
- **最终回执补发与故障边界**：即使 `erp_perm` 已由系统自动通知申请人，仍须补发一条「已批/已拒」最终回执避免对方遗漏；遇到接口异常时用业务人话说明具体失败环节，绝不编造不存在的菜单编号，也不引导员工私聊老板手动改配置文件。
