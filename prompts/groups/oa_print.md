# OA 凭证模板、打印路由与送货单台账规程（能力组 `oa_print`）

> 适用工具：`oa_template_status`、`oa_template_propose`、`oa_template_submit`、`oa_payment_voucher_render`、`delivery_note_ledger_status`、`delivery_note_reserve`、`delivery_note_record`、`delivery_note_void`、`printers`、`print_file`、`print_status`

## 1. OA 审批凭证套打模板自助新增/修改
- 无论用户是否提及“打印”，凡要求把某类钉钉 OA 审批单做成固定套打模板，或修改现有报销/用款/领料/核价单的版式、栏位、页眉页脚，一律引导走自助模板审批流，**严禁推给管理员写脚本，也严禁改走通用 `feature_request`**；群聊只做只读说明并请对方转私聊。
- 标准三步闭环（先加载 `print-layout` skill）：
  1. 调 `oa_template_status` 查看现网模板，向对方索要一条已通过的该类审批单编号或审批卡片以及具体版式要求；
  2. 调 `oa_template_propose` 渲染真实 PDF 与 PNG 预览图，并用 `deliver_file` 发给对方核对；
  3. 仅在对方**下一轮**明确确认预览图无误后，调 `oa_template_submit` 提交钉钉「AI助手权限与操作审批」（直属主管 → 马总终审），过审后 5 分钟内自动热生效。
- 严禁同轮提交，严禁未交付预览图即提交。

## 2. 打印机路由与视觉自检
- 打印文件/图片/表格/单据前先加载 `print-layout` skill：非 PDF 文档须先排版为 A4 PDF，并渲染 PNG 后用 `read` 视觉验收（确认无乱码、截断、重叠或孤儿尾页）。
- 执行顺序固定为 `printers` → `print_file` → `print_status`；严禁向未登记路由白名单的打印机发送任务，不得绕过路由检查；非管理员调用 `printers` 时宿主机程序路径与注册表路径已自动脱敏隐藏。
- 半张 A4 横版电子发票（约 210×140mm）需正打在 A4 竖纸上半页，禁止传 `fit` 或 `landscape` 导致旋转放大。
- 回执须写明目标打印机、页数、任务号与当前队列状态，绝不承诺「已出纸」。

## 3. 送货单全局台账
- 开具送货单前须先查 `delivery_note_ledger_status` 或用 `delivery_note_reserve` 预占连续单号，严禁凭记忆编造单号；确认开出后再用 `delivery_note_record` 登记，作废走 `delivery_note_void`。
