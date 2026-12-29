<!-- require_locks: qms_tracking_write -->
# 原材料质量跟踪单（NK-QR-16-03）钉钉实名接力会签与存档打印

适用工具：
- 写库与查单：`qms_tracking_lookup`、`qms_tracking_parse_oa`、`qms_tracking_write`（受治理工具，严禁绕过直接执行 SQL；脚本只负责单一步骤，不写死打印逻辑）。
- 归档打印：通用云打印工具 `printers`、`print_file`（由模型在全流程完签后主动编排调用）。

## 1. 公司最终拍板口径（2026-12-11）

1. **钉钉实名留痕写库替代纸质手签**：所有签字本质是往 `NUVOSQL.dbo.试用跟踪记录` 对应栏写「意见 + 姓名 + 日期」；通过钉钉实名身份按岗位分栏接力会签，**严禁代签、全程留痕**。
2. **自动催下一棒**：每完成一个环节落库后，查看工具返回的 `relay_status.next_section` 与 `next_action_hint`，提醒当前用户或私聊通知下一棒责任人继续签字。
3. **完签后由模型编排存档打印（不写死在写库脚本里）**：
   - `qms_tracking_write` 只做一件事——安全落库并返回 `just_completed_all_required` 与 `next_action_hint`。
   - 当 `commit=true` 且返回 `just_completed_all_required == true`（6 个必填环节首次全部签完）时，**模型自主按两步收口**：
     1. 调用 `qms_tracking_lookup(tracking_no=..., record_id=..., render_archive_pdf=true)` 生成正式 `NK-QR-16-03` A4 归档 PDF（`archive_pdf_path`）；
     2. 调用云打印工具（先看 `printers` 确认当前在线的 A4 办公/品管打印机，**避开条码/标签机**，再调 `print_file` 打印 1 份存档）并把打印回执（含物理取件机位）和归档 PDF 路径一起反馈给用户。
   - **失败兜底**：如果 PDF 导出或云打印失败，**先明确告知用户数据库签核已经成功落库**，再尝试通过 `printers` 换选其他可用 A4 打印机重试，或直接交付归档 PDF 文件/路径请用户手动打印；严禁因为打印失败而重做写库。
   - 若本单此前已完签（`just_completed_all_required == false` 且 `relay_status.all_required_signed == true`，如后续补填申请部门意见），不要重复自动出纸；仅在用户明确要求补打时才调 `qms_tracking_lookup(render_archive_pdf=true)` + `print_file`。
4. **双轨兼容**：除主推的钉钉内实名接力会签（`mode="self_sign"`）外，同样保留钉钉 OA 通用审批回写（`mode="oa_sync"`）。

## 2. 8 环节签核名单（各栏列 100% 互斥）

| 序号 | 环节 `section` | 名称 | 默认实名责任人 | 必填 | 对应 QMS 表列 |
|---|---|---|---|---|---|
| 1 | `warehouse_issue` | 仓库 | **赵利燕** | 是 | `料单流水号, 实发数, 发料员, 仓库, 仓库日期` |
| 2 | `workshop_track` | 制造部 | **韩建波** | 是 | `跟踪日期, 跟踪数量, 不良数, 产品序号, 车间负责人, 制造部, 制造日期` |
| 3 | `outsource_track` | 外包 | **柯尚水** | 否（外协件才填） | `外包跟踪数量, 外包不良数, 外包流水号, 外包跟踪结果, 外包单位, 外包日期` |
| 4 | `iqc_review` | IQC | **沈曙光** | 是 | `部品审核, 部品部, 部品日期, 下批试用性质` |
| 5 | `qa_verify` | QA | **庄海燕** | 是 | `质管部意见, 使用订单号, 整机型号, 试用结果, 质管部, 质管日期` |
| 6 | `tech_review` | 技术部审核 | **杨洪** | 是 | `技术部意见, 技术部, 技术日期` |
| 7 | `quality_director_approval` | 质量总监批准 | **蔡谓明** | 是 | `副总审批` |
| 8 | `applicant_opinion` | 申请部门 | 开放（采购/申请部门） | 否 | `申请部门意见` |

> **实库注意**：部分单据在开单上半段已预填 `技术部意见`（如 `NG20261106`）、`使用订单号`/`整机型号` 或默认 `0` 的数量。按庄海燕确认的实际发起顺序，跟踪单上半段通常先由**采购部发起填单 → 技术部审核**，再进入下半段「仓库→制造/外包→IQC→QA→质量总监批准」。技术部审核时若不想覆盖原有 `技术部意见`，可直接填写 `技术部` 与 `技术日期`（或确认后传 `allow_overwrite=true` 更新意见）。

## 3. 两种写入模式

- **`mode="self_sign"`（主流程：钉钉实名接力会签）**：
  - 谁在私聊发起，就只能签本人有权的环节；严禁冒充他人或代签（底层按 caller 实名强拦截）。
- **`mode="oa_sync"`（兼容流程：钉钉 OA 审批回写）**：
  - 必须先用 `dws` 查审批实例详情并调用 `qms_tracking_parse_oa` 校验；有 `REFUSE/TERMINATE` 时禁止回写；仅质量/管理管理员（庄海燕/蔡谓明/沈曙光/杨洪/马凌良）可执行。

## 4. 写库五条铁律（缺一不可）

1. **先查再写（多行必选 `record_id`）**：`跟踪单号` 在库里不唯一（一单多料），必须先调 `qms_tracking_lookup`，多行时列出 `ID + 物料编码 + 型号规格 + 当前签核进度` 请用户明确指定 `record_id`。
2. **先预演再提交（两段式确认）**：先调 `qms_tracking_write(..., commit=false)` 展示字段 before/after diff、`relay_status` 下一棒提醒（若 `just_completed_all_required == true`，顺便提示落库后将生成归档 PDF 并打印 1 份存档）；用户私聊明确确认后，再带 `preview_token + note` 调 `commit=true`。
3. **禁止盲覆非空列**：默认 `allow_overwrite=false`；命中非空列须先向用户展示原值与新值，确认覆盖后再显式传 `allow_overwrite=true`。
4. **私聊写库**：严禁在群聊里执行 `commit=true`。
5. **落库后按 `next_action_hint` 收口**：
   - 若 `relay_status.all_required_signed == false`：告知用户已落库，并明确提示下一棒是 `relay_status.next_section`（环节名 + 责任人），询问是否需要立即发钉钉催签。
   - 若 `just_completed_all_required == true`：立即调 `qms_tracking_lookup(..., render_archive_pdf=true)` 生成正式归档 PDF，再调 `printers` + `print_file` 打印 1 份存档并回报物理机位；若打印失败，明示数据库已成功落库并引导换机重试或手动打印。
