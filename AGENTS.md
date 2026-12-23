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
| 钉钉部门知识库配置与 NuVo 叠加规范 | `config/workspaces.example.json` / `prompts/dws-workspace.md` |
| 内网共享盘备份配置 | `config/drive-backup.example.json` |
| 适配器公共层（解码 + Pulsar `preview_token` 委托） | `adapters/_common.py` |
| QMS 人员短码映射与操作员解析 | `adapters/qms/_qms_common.py` |
| ERP 通用单边出入库草稿（11 种单据 + `stock_out_2001` 兼容动作） | `adapters/erp/erp_stock_draft.py` / `prompts/erp-stock-draft.md` |
| QMS QA 成品最终检验单草稿（SQL + GB18030 `.txt`） | `adapters/qms/qms_qa_draft.py` / `adapters/qms/qms_qa_exec.ps1` / `prompts/qms-qa-draft.md` |
| QMS 过程检验录入与维修归因回写（`dbo.[过程失效]`） | `adapters/qms/qms_process_write.py` / `adapters/qms/qms_process_exec.ps1` / `prompts/qms-process-write.md` |
| QMS 原材料质量跟踪单下半段回写与 OA 审批映射 | `adapters/qms/qms_tracking_write.py` / `adapters/qms/qms_tracking_exec.ps1` / `prompts/qms-tracking-oa.md` |
| 云打印按部门/人员自动路由与明确回执 | `adapters/printer/printer_route.py` / `config/printer-routing.example.json` |
| 通用只读问数纪律与现场口语词汇表 | `prompts/erp-query-discipline.md` |
| 适配器离线单测 | `tests/test_*.py` |

## 开发工具链与提交前门禁

本仓保持零三方运行时依赖（`pyproject.toml` 中 `dependencies = []`），使用 `uv` 管理开发依赖（`pytest`、`ruff`、`ty`）。改动提交前需全部通过：

```bash
uv sync --extra dev
uv run ruff check
uv run ty check
PYTHONPATH=../pulsar uv run pytest -q
```

6. **模板修改与注册表铁律**：修改既有打印/文档模板必须先在沙箱出图与原件并排核对、经当事人确认后再切生产，仅改用户点名的局部区块；新增第 4 张以上 OA 单据需抽离声明式注册表。
