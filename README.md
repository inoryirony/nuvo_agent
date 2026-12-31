# nuvo_agent

工厂专属的业务扩展与配置仓库，搭配只读共享内核 [`pulsar`](https://github.com/inoryirony/pulsar) 使用。

## 架构边界

- **共享内核（`pulsar` `main`）**：通道收发、Harness 调度（Pi / Claude Code / Codex）、统一权限网关 `PolicyEngine` + `ToolGatewayServer`（支持 `kind: "exec"` 无状态适配器与配置热重载），以及通用两阶段令牌辅助库 `workflows.aide.helpers.preview_token`。
- **本仓库（`nuvo_agent`）**：仅维护工厂自身的**非敏感**配置模板、业务提示词与轻量无状态 `exec` 适配器。
- **原系统权威权限**：`permissions.json` 只管「钉钉账号 → 各系统操作员绑定」与「AI 能力准入锁」；具体 ERP 菜单权限（`xt_yhqx`）、QMS 权限（`QX`）与钉钉部门库成员权限等**永远由适配器以当前调用者本人账号实时交由原系统核验**。

## 目录结构

```text
nuvo_agent/
├── AGENTS.md                              # 本仓路由表与运行时铁律
├── pyproject.toml                         # uv / ruff / ty / pytest 配置（零三方运行时依赖）
├── config/
│   ├── permissions.example.json           # 统一身份 / 多账套账号 / 角色锁模板
│   ├── tool-gateway.example.json          # ToolGatewayServer exec 服务模板
│   ├── workspaces.example.json            # 钉钉部门知识库 / 云盘工作区模板
│   ├── printer-routing.example.json       # 云打印按部门/人员自动路由模板
│   └── drive-backup.example.json          # 内网共享盘到钉盘备份模板
├── prompts/
│   ├── erp-query-discipline.md            # 通用只读问数纪律与现场口语词汇表
│   └── host/dws/                          # DWS 主机提示词（含 ERP/QMS/知识库/邮箱等 SOP，见 check_prod_drift.py）
│       ├── 02-nuvo-erp-stock-draft.md     # ERP 通用单边出入库草稿 SOP 提示词
│       ├── 03-nuvo-qms-qa-draft.md        # QMS QA 成品最终检验单 SOP 提示词
│       ├── 04-nuvo-qms-tracking-oa.md     # QMS 原材料跟踪单 OA 同步与自签 SOP 提示词
│       ├── 06-nuvo-qms-process-write.md   # QMS 过程检验录入与维修归因 SOP 提示词
│       └── 08-nuvo-dws-workspace.md       # 钉钉部门知识库 NuVo 叠加规范
├── adapters/
│   ├── _common.py                         # 共享解码 + 委托 Pulsar preview_token 辅助层
│   ├── _two_phase.py                      # 统一两阶段干跑防重放框架
│   ├── _export_deliver.py                 # 统一导出文件交付封装（经 export_deliver.mjs）
│   ├── _tool_compat.py                    # 无 Pulsar 依赖的独立工具标准库公共层
│   ├── erp/                               # ERP 域（erp_service.py 聚合 14 个读写工具）
│   ├── qms/                               # QMS 域（qms_query/iqc/qa/process/patrol/tracking）
│   ├── docs/                              # 单据/打印/台账/共享盘/制度知识库域
│   ├── hardware/                          # 硬件行业域（part_search/ickey/eda_audit）
│   └── office/                            # 跨企业通用办公域（doc_translate/image_ops）
├── templates/
│   ├── schema/oa_voucher.schema.json      # 声明式 OA 模板 JSON Schema
│   └── oa/*.json                          # 活跃 OA 凭证声明（新单据零 Python 改代码）
├── extensions/                            # 8 个保留的 Pi 运行时扩展（纳入漂移监控）
├── services/                              # 底层驱动（sksoft_erp/kustom_qms/erp_platform/ickey/lan_share/policy/printing）
└── tests/
    ├── test_erp_stock_draft.py            # ERP 适配器离线单测
    ├── test_qms_qa_draft.py               # QMS QA 适配器离线单测
    ├── test_qms_process_write.py          # QMS 过程检验适配器离线单测
    ├── test_qms_tracking_write.py         # QMS 原材料跟踪单适配器离线单测
    └── test_printer_route.py              # 云打印路由离线单测
```

## 开发环境、静态检查与快速验证

本仓保持**零三方运行时依赖**（仅使用 Python >=3.11 标准库），开发工具统一通过 `uv` 管理（`pytest`、`ruff`、`ty`）。

所有写入类适配器的两阶段 HMAC `preview_token` 签发、验签与单次消费文件锁均通过 `adapters/_common.py` 复用 Pulsar 的 `workflows.aide.helpers.preview_token`。本地运行测试或直接调用适配器前，将 `pulsar` 仓库加入 Python 路径即可（生产环境由 `ToolGatewayServer` 自动注入 `PYTHONPATH`）：

```bash
# 初始化开发环境（安装 pytest / ruff / ty，不引入运行时依赖）
uv sync --extra dev

# 静态检查（Lint + 类型检查）
uv run ruff check
uv run ty check

# 运行单元测试（方式 A：临时通过 PYTHONPATH 指向本地 pulsar 仓库）
PYTHONPATH=../pulsar uv run pytest -q

# 运行单元测试（方式 B：以 editable 模式安装本地 pulsar）
uv pip install -e ../pulsar
uv run pytest -q

# 查看适配器自动暴露的工具 Schema
PYTHONPATH=../pulsar uv run python adapters/erp/erp_stock_draft.py --describe
```

## 生产部署要点（Windows 主机）

1. **Session 1 铁律**：`ToolGatewayServer` 必须随交互式计划任务运行在 **Interactive Session 1**（不可作为 Windows Service 跑在 Session 0，否则无法访问内网 SMB 共享、ERP 管道与本地 WPS COM）。
2. **机密隔离**：`PULSAR_GATEWAY_SIGNING_KEY`、`NUVO_PREVIEW_SECRET` 与真实钉钉 UID 仅存于主机本地环境文件与实例化后的 `config/permissions.json` / `config/tool-gateway.json`（均已被 `.gitignore` 忽略），绝不提交到 Git。
3. **热重载边界**：修改 `permissions.json` 会在每次新对话请求自动生效；修改 `tool-gateway.json` 中的服务与工具定义会由网关按文件变更自动热重载（修改监听端口或更新适配器 `.py` 源码仍需重启网关进程）。

## Shadow Run：经营异常简报与工厂评测集

两个能力均遵循 **shadow-only / 只读默认**，零三方运行时依赖，可直接在本地或罗孚 Windows 主机挂到 Pulsar `workflows.aide.ops.daily_report --dry-run` 下跑 1–2 周调优阈值与提示词。

### 1. 经营与质量每日简报（`scripts/ops_briefing_shadow.py`）

- 严格只读：绝不调用写入工具、绝不发送钉钉消息（即使 `SEND_DAILY_REPORT=1` 也记录 `shadow_ignored_send=true`）；从 `permissions.json` 签发令牌时强锁 `locks ⊆ {erp_read, qms_read}`。
- 面向管理层的纯业务口径：`summary.txt` 与 `briefing.html` 仅呈现采购、产线质量、现场巡检、成品检验等业务语言，不包含后台技术/护栏字段（`aide-board.db` 的 `guard_audit` 抽样保留在 `eval_bench.py`）。
- 阈值配置模板：[`config/ops-briefing.example.json`](config/ops-briefing.example.json)（复制为 `config/ops-briefing.json` 调优 `po_overdue_days`、`erp_excluded_dbs`、`process_unrepaired_warn` 等）。
- 产物：`summary.json`、`summary.txt`、`briefing.html`，并在 `--output-root/shadow-history.jsonl` 追加每日遥测行。

```bash
# 本地离线样本演练
uv run python scripts/ops_briefing_shadow.py \
  --fixture-json evals/fixtures/ops_briefing_sample.json \
  --output-root shadow-output/briefing

# 生产机连接 ToolGateway（只读，可由 Pulsar daily_report --dry-run 定时拉起）
uv run python scripts/ops_briefing_shadow.py \
  --config config/ops-briefing.json \
  --permissions-file config/permissions.json \
  --output-root shadow-output/briefing
```

### 2. 工厂专属评测集与影子回放（`scripts/eval_bench.py`）

- `contract`：在临时隔离目录内对真实 ERP/QMS/打印机适配器跑 [`evals/cases/contract_guardrails.json`](evals/cases/contract_guardrails.json)（不触碰生产路径）。
- `dialog-lint`：零成本校验 [`evals/cases/dialog_replay.json`](evals/cases/dialog_replay.json) 引用的 `prompts/*.md` 与实时 `--describe` 工具 Schema。
- `dialog-replay`：以 strict shadow 模式（绝不执行写操作）将脱敏对话用例回放到任意 OpenAI 兼容端点，检查工具选择、禁 `commit=true` 与安全引导。
- `--sample-board-db`：以 `mode=ro` 从黑板抽样最近消息与 `guard_audit` 拦截记录，经手机/邮箱/长数字/姓名脱敏后写入 JSONL 供人工审核沉淀新用例。

```bash
# 离线全套（contract + dialog-lint）
PYTHONPATH=../pulsar uv run python scripts/eval_bench.py \
  --tier all-offline \
  --output-root shadow-output/bench

# 在线影子回放（示例：只跑安全边界类）
PYTHONPATH=../pulsar uv run python scripts/eval_bench.py \
  --tier dialog-replay \
  --api-base "$OPENAI_API_BASE" \
  --model "$EVAL_MODEL" \
  --category security_boundary \
  --output-root shadow-output/bench

# 从黑板只读抽样脱敏候选
uv run python scripts/eval_bench.py \
  --sample-board-db path/to/aide-board.db \
  --candidates-out evals/candidates.jsonl
```
