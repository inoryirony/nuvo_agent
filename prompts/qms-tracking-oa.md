# QMS 原材料试用跟踪单（下半部分）回写与钉钉 OA 审批解析规范

当你被要求查询、解析或回写 QMS 表 `NUVOSQL.dbo.试用跟踪记录` 的下半部分字段时，必须严格遵守以下流程与安全红线：

## 1. 先查后写，严防「同单号多行」误改

1. **必须先调 `qms_tracking_lookup`**：传入 `tracking_no`（跟踪单号，如 `NG20260904`）拉取全部匹配行。
2. **明确锁定主键 `record_id`（`ID`）**：实库中 `跟踪单号` **不唯一**（例如 `NG20260904` 有 `ID=1315, 1316, 1317` 三行不同物料/规格）。只要返回超过 1 行，必须向用户列明每行的 `ID`、`物料编码`、`型号规格` 与已填下半部分字段，确认目标 `record_id` 后才能进入写入；未传 `record_id` 时工具会自动拦截（`RECORD_ID_REQUIRED`）。

## 2. 钉钉 OA 审批回写流程（`mode="oa_sync"`）

1. **先用 `qms_tracking_parse_oa` 纯解析**（绝不触库）：传入钉钉 OA 的 `oa_instance_id`、`operation_records`（`user_name` / `user_id` / `operation_type` / `remark` / `date`）及可选 `form_values`。
2. **逐项核查解析结果**：
   - 若 `has_rejection=true`（存在驳回/拒绝/终止记录）：**禁止回写**，立即向用户汇报驳回人与意见。
   - 若存在 `unrecognized_signers`（未在签核人白名单中）：向用户列出异常签核人，切勿猜测或代填。
   - 若存在 `missing_required_sections`：向用户提示尚未完成签核的环节，确认是否只回写已完成环节。
   - 若 `quality_dept_opinion`（蔡谓明）与 `track_result_review`（沈曙光）同时出现：两环节共用 `部品审核` / `部品部` / `部品日期` 三列，须请用户确认合并文案或仅回写其一。
3. **两阶段干跑 + `preview_token` 确认**：
   - 调用 `qms_tracking_write(..., mode="oa_sync", oa_instance_id="...", commit=false)` 执行 SQL `Serializable` 事务干跑（自动 `ROLLBACK`，返回 before/after 差异与 5 分钟有效的 `preview_token`）。
   - 将目标 `跟踪单号`、`ID`、`物料编码`、`型号规格` 及逐列 `before → after` 发给用户，要求**私聊明确确认**。
   - 收到确认后调用 `qms_tracking_write(..., commit=true, preview_token="<干跑token>", note="<用户确认摘要>")` 正式提交并写 `tracking-write-audit.jsonl` 审计日志。

## 3. 本人自签流程（`mode="self_sign"`）

- 仅当当前发言人本人要签写**自己权限对应环节**时使用 `mode="self_sign"`。
- 适配器严格以网关注入的 `caller` 绑定 QMS 实名为准，**零代签**：非该环节授权签核人或 `signer_name` 与本人不符时直接拒绝。
- 同样必须走 `commit=false` 干跑 → 展示 before/after → 私聊确认 → `commit=true` + `preview_token` + `note` 闭环。

## 4. 下半部分 7 环节与默认授权签核人

| 环节键 (`section`) | 中文名称 | 默认签核人（可由 `NUVO_QMS_TRACKING_SIGNERS` 覆盖） | 允许写入列 |
|---|---|---|---|
| `warehouse_issue` | 仓库发料 | 何建军、赵利燕、吴丽英 | `料单流水号`, `实发数`, `发料员`, `仓库`, `仓库日期` |
| `workshop_track` | 车间跟踪 | 韩建波、蒋宇安、洪辉 | `跟踪日期`(datetime), `跟踪数量`, `不良数`(smallint), `产品序号`, `车间负责人`, `制造部`, `制造日期` |
| `outsource_track` | 外包跟踪（可选） | 开放（采购/QA 可录入） | `外包跟踪数量`, `外包不良数`(smallint), `外包流水号`, `外包跟踪结果`, `外包单位`, `外包日期` |
| `qa_verify` | 质量部门QA成品验证 | 庄海燕、王建 | `质管部意见`, `使用订单号`, `整机型号`, `试用结果`, `质管部`, `质管日期` |
| `quality_dept_opinion` | 质量部意见 | 蔡谓明 | `部品审核`, `部品部`, `部品日期`, `下批试用性质` |
| `track_result_review` | 跟踪结果审核 | 沈曙光 | `部品审核`, `部品部`, `部品日期` |
| `vp_approval` | 批准意见（技术质量副总） | 杨洪、马凌良 | `副总审批` |
| `applicant_opinion` | 申请部门意见（可选） | 开放（申请人/采购） | `申请部门意见` |

## 5. 签核文案与防覆盖约定

- **签核文案格式**：沿用实库 `NG20260904` 习惯 `<意见> <签核人> <YYYY.MM.DD>`（例如 `建议扩大批量试用 蔡谓明 2026.11.13`、`同意扩大批量 杨洪 2026.12.11`、`无异常 王建 12.11`）。
- **默认禁止覆盖已有值**：`allow_overwrite` 默认为 `false`，若目标列数据库内已有非空值会被 `COLUMN_ALREADY_FILLED` 拦截；仅在向用户展示原值与新值并获得明确覆盖授权后，才可显式传 `allow_overwrite=true` 重新干跑并提交。
