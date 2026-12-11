# 原材料质量跟踪单（NK-QR-16-03）钉钉实名接力会签 + 自动存档打印

适用工具：`qms_tracking_lookup`、`qms_tracking_parse_oa`、`qms_tracking_write`（均为受治理工具，严禁绕过直接执行 SQL）。

## 1. 公司最终拍板口径（2026-12-11）

1. **钉钉实名留痕写库替代纸质手签**：所有签字本质是往 `NUVOSQL.dbo.试用跟踪记录` 对应栏写「意见 + 姓名 + 日期」；通过钉钉实名身份按岗位分栏接力会签，**严禁代签、全程留痕**。
2. **自动催下一棒**：每完成一个环节落库后，查看工具返回的 `relay_status.next_section`，主动提醒当前用户或私聊通知下一棒责任人继续签字。
3. **签完自动云打印存档**：当 6 个必填环节从“未完签”首次全部签完（即本次提交使 `relay_status.all_required_signed` 首次变为 `true`）且 `commit=true` 时，工具会自动生成 A4 电子会签存档 PDF（`NK-QR-16-03`）并提交 1 份到云打印机存档（按 QA/办公 A4 路由并回传中文机位回执；后续补签可选栏或修改不会重复自动出纸）。如需补打已签单据，可调用 `qms_tracking_lookup(render_archive_pdf=true)` 生成 PDF 后用 `print_file` 打印。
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

> **实库注意**：部分单据在开单上半段已预填 `技术部意见`（如 `NG20261106`）、`使用订单号`/`整机型号` 或默认 `0` 的数量。技术部审核时若不想覆盖原有 `技术部意见`，可直接填写 `技术部` 与 `技术日期`（或确认后传 `allow_overwrite=true` 更新意见）。

## 3. 两种写入模式

- **`mode="self_sign"`（主流程：钉钉实名接力会签）**：
  - 谁在私聊发起，就只能签本人有权的环节；严禁冒充他人或代签（底层按 caller 实名强拦截）。
- **`mode="oa_sync"`（兼容流程：钉钉 OA 审批回写）**：
  - 必须先用 `dws` 查审批实例详情并调用 `qms_tracking_parse_oa` 校验；有 `REFUSE/TERMINATE` 时禁止回写；仅质量/管理管理员（庄海燕/蔡谓明/沈曙光/杨洪/马凌良）可执行。

## 4. 写库五条铁律（缺一不可）

1. **先查再写（多行必选 `record_id`）**：`跟踪单号` 在库里不唯一（一单多料），必须先调 `qms_tracking_lookup`，多行时列出 `ID + 物料编码 + 型号规格 + 当前签核进度` 请用户明确指定 `record_id`。
2. **先预演再提交（两段式确认）**：先调 `qms_tracking_write(..., commit=false)` 展示字段 before/after diff、`relay_status` 下一棒提醒，以及 `archive_print_plan`（若本步签完将触发自动存档打印，提前告知将出纸的打印机位置）；用户私聊明确确认后，再带 `preview_token + note` 调 `commit=true`。
3. **禁止盲覆非空列**：默认 `allow_overwrite=false`；命中非空列须先向用户展示原值与新值，确认覆盖后再显式传 `allow_overwrite=true`。
4. **私聊写库**：严禁在群聊里执行 `commit=true`。
5. **落库后接力收口**：
   - 若 `relay_status.all_required_signed == false`：告知用户已落库，并明确提示下一棒是 `relay_status.next_section`（环节名 + 责任人），询问是否需要立即发钉钉催签。
   - 若 `relay_status.all_required_signed == true`：告知用户全流程会签已完成，并回传 `archive_pdf_path` 与 `archive_print.human_summary`（明确打印份数与物理取件机位）；若打印失败，明示数据库已成功落库、存档 PDF 已保留并给出补打提示。
