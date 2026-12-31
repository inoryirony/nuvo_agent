# QMS 质量写入、录单与检验规程（能力组 `qms_write`）

> 适用工具：`qms_iqc_create`、`qms_qa_lookup`、`qms_qa_draft`、`qms_qa_update_draft`、`qms_qa_audit`、`qms_qa_import_template`、`qms_process_lookup`、`qms_process_create`、`qms_process_repair`、`qms_patrol_lookup`、`qms_patrol_create`、`qms_patrol_update_models`、`qms_tracking_lookup`、`qms_tracking_parse_oa`、`qms_tracking_write`

## 1. 来料检验单草稿录入（`qms_iqc_create`）
- 仅对已开通试点的检验员在私聊会话挂载，遵循「先检后录、审核=0」原则。
- 录入前必须先调 `lookup` 核对真实检验模板，并由检验员明确给出合格/不合格结论，严禁代填合格、严禁代审、严禁跳过供应商或主数据校验。
- 判定不合格或存在偏差时，须对照 `lookup` 返回的子项格 key，通过 `item_notes` 同步改写对应子项结果（不能只在底部填不合格说明而保留正文子项为 `ok`）。
- 必须先传 `commit=false` 预演并完整列出子项结果，待检验员在下一轮明确确认后再落库。

## 2. QA 检验 / 过程维修 / 现场巡检 / 质量跟踪单写入边界
- 统一遵循「先 lookup 核对 → 干跑预演 → 下一轮明确确认后再写入」流程；IQC/QA 录单写草稿，签审、跟踪单、过程维修与巡检按各自专项规程实名落库。
- 严禁自审（录单人不得审核本人单据）、严禁覆盖已落库历史单据、严禁擅自修改检验模板代码或默认规则。

## 3. 缺少对应写入子工具时的照片降级
- 即使已展开 `qms_write`，若当前用户对具体子流程（如未进 IQC 试点）仍无写入权限而发来单据照片，按基础质量规程降级为识别字段表并查历史与免检对照输出，绝不尝试代录或越权调用。
