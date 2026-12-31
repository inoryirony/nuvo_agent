# nuvo_agent 工作区指南

本仓是工厂业务配置与无状态 `exec` 适配器仓库，配合共享内核 `pulsar` 运行。

## 核心铁律

1. **绝不往本仓塞 `pulsar` 内核代码**：通用网关、鉴权、通道、Harness 或通用 `preview_token` 辅助库一律沉淀到 `pulsar` `main`；本仓只放工厂配置、业务提示词和无状态适配器。
2. **身份与权限分离**：
   - `config/permissions.json`（由 `permissions.example.json` 实例化）维护单一身份源：`ids` + `accounts`（显式按账套映射）+ `roles` + `locks`；可选填写 `note`（一句话岗位/职责），Pulsar 内核会自动将其作为非敏感「联系人档案」注入对话顶部，帮助模型直接理解提问员工角色。
   - 适配器永远只信任 Pulsar 网关通过 stdin 注入的 `caller`（来自验签 `PULSAR_CAP_TOKEN`），绝不信任模型参数中的身份字段。
   - 业务级权限（如 ERP `xt_yhqx` 菜单 `011012`、QMS `QX`、钉钉部门知识库成员权限）必须由适配器用调用者本人的操作员会话实时交由原系统校验。
3. **两阶段写入闭环**：高风险写入（ERP 出入库草稿、QMS QA/过程检验/跟踪单写库）通过 `adapters/_common.py` 复用 Pulsar 的 `workflows.aide.helpers.preview_token`，内建「干跑签发 `preview_token` → 用户私聊确认 → 凭单次有效 `preview_token` + `note` 正式落库」闭环，确保跨 Harness（Pi / Claude Code）均可跑通且防重放/防重单。本地开发与测试需通过 `uv pip install -e ../pulsar` 或 `PYTHONPATH=../pulsar` 使 `workflows.aide.helpers.preview_token` 可导入。
4. **Windows Interactive Session 1 铁律**：所有访问内网 SMB 共享、ERP 本地管道或 WPS COM 的 `exec` 适配器必须由跑在 **Session 1** 的 `ToolGatewayServer` 拉起，禁止放进 Session 0 服务。
5. **零密钥入仓**：真实密钥、账号密码、签名密钥、真实钉钉 UID 列表与会话文件一律通过 `.gitignore` 隔离，仅保存在主机本地。

## 模块路由

| 需求 / 业务 | 对应文件 |
|---|---|
| 身份绑定 / 多账套 / 角色锁配置 | `config/permissions.example.json` |
| 网关 `exec` 服务注册 | `config/tool-gateway.example.json` |
| 钉钉部门知识库配置与 NuVo 叠加规范 | `config/workspaces.example.json` / `prompts/host/dws/08-nuvo-dws-workspace.md` |
| 内网共享盘备份配置 | `config/drive-backup.example.json` |
| 共享层（解码、两阶段防重放、导出交付、工具公共库） | `adapters/_common.py` / `adapters/_two_phase.py` / `adapters/_export_deliver.py` / `adapters/_tool_compat.py` |
| **ERP 域（`adapters/erp/`）** | `erp_service.py` 聚合 14 工具：`erp_query`, `erp_perm`, `erp_po`, `erp_stock_pick`, `erp_purchase_inbound`, `check_stock`, `stock_out_2001`, `stock_draft`, `erp_plan_draft`, `erp_po_confirm_list`, `erp_po_confirm`, `erp_mrp_compile_list`, `erp_mrp_compile`, `erp_cg_plan_draft` |
| **QMS 域（`adapters/qms/`）** | `qms_query_adapter.py`（RO 库）, `qms_iqc_adapter.py`, `qms_qa_draft.py`, `qms_process_write.py`, `qms_patrol_write.py`, `qms_tracking_write.py` + 共享 `_qms_common.py` / `_qms_exec_common.ps1` |
| **单据/打印/台账/知识库域（`adapters/docs/`）** | `oa_voucher.py`, `delivery_note_ledger.py`, `printer_route.py`, `printer_service.py`, `lan_share_adapter.py`, `policy_query_adapter.py` |
| **硬件行业域（`adapters/hardware/`）** | `part_search.py`, `ickey_adapter.py`, `eda_audit.py` |
| **跨企业通用办公域（`adapters/office/`）** | `doc_translate.py`, `image_ops.py` |
| **声明式模板与 4 关自动审核（L1）** | `templates/schema/oa_voucher.schema.json` / `templates/oa/*.json` / `scripts/ops/verify_template.py` |
| **保留的 Pi 运行时扩展（非业务 MCP）** | `extensions/*.ts`（9 个文件，含 `lan_share_guard.ts` 反绕过守卫，纳入 `check_prod_drift.py`） |
| 通用只读问数纪律与现场口语词汇表 | `prompts/erp-query-discipline.md` |
| 4 级定死回归门禁 | `scripts/ops/check_repo_contracts.py` / `scripts/ops/check_ps1_ast.py` / `scripts/ops/verify_template.py` / `scripts/eval_bench.py` / `scripts/ops/check_prod_drift.py` |
| 适配器离线单测 | `tests/test_*.py` |

## 风险分级（L0 / L1 / L2）

- **L0 只读/纯计算**：鉴权 + 脱敏即可上线。
- **L1 声明式模板/打印排版（`templates/oa/*.json`）**：走 `verify_template.py` 4 关自动审核 + 业务确认启用（`--promote`），免改代码、免重启 `8891`；`draft`/`verified`/`deprecated` 在生产严格不可见。
- **L2 业务写库 / 状态流转**：必须两阶段（干跑 `preview_token` → 下一轮私聊确认落库），严禁进入自动审核。（注：自老 `.ts` 平滑迁入的 3 个历史写工具 `erp_po` / `erp_stock_pick` / `erp_purchase_inbound` 暂保留原 `note` 确认与 `commit=false` 预演契约以保障零感知切流，后续单独排期接入 `TwoPhaseGuard`。）

## 开发工具链与提交前门禁

本仓保持零三方运行时依赖（`pyproject.toml` 中 `dependencies = []`），使用 `uv` 管理开发依赖（`pytest`、`ruff`、`ty`）。改动提交前需全部通过：

```bash
uv sync --extra dev
uv run ruff check
uv run ty check
PYTHONPATH=../pulsar:. uv run pytest -q
PYTHONPATH=../pulsar:. uv run python scripts/eval_bench.py --tier all-offline
PYTHONPATH=../pulsar:. uv run python scripts/ops/check_repo_contracts.py
PYTHONPATH=../pulsar:. uv run python scripts/ops/verify_template.py --all-active
uv run python scripts/ops/check_ps1_ast.py --ssh-host qm7lrnb-ts
```

6. **模板修改与注册表铁律**：修改既有打印/文档模板必须先在沙箱出图与原件并排核对、经当事人确认后再切生产，仅改用户点名的局部区块；新增第 4 张以上 OA 单据需抽离声明式注册表。
