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
│   ├── erp-stock-draft.md                 # ERP 通用单边出入库草稿 SOP 提示词
│   ├── qms-qa-draft.md                    # QMS QA 成品最终检验单 SOP 提示词
│   ├── qms-process-write.md               # QMS 过程检验录入与维修归因 SOP 提示词
│   ├── qms-tracking-oa.md                 # QMS 原材料跟踪单 OA 同步与自签 SOP 提示词
│   └── dws-workspace.md                   # 钉钉部门知识库 NuVo 叠加规范
├── adapters/
│   ├── _common.py                         # 共享解码 + 委托 Pulsar preview_token 辅助层
│   ├── erp/
│   │   └── erp_stock_draft.py             # ERP 11 种单边出入库草稿（含 2001 兼容）
│   ├── qms/
│   │   ├── _qms_common.py                 # NuVo QMS 人员短码映射与操作员解析
│   │   ├── qms_qa_draft.py                # QMS QA 检验单草稿 / 模板导入 / 实名审核
│   │   ├── qms_qa_exec.ps1                # QMS QA SQL + GB18030 .txt 原子落盘脚本
│   │   ├── qms_process_write.py           # QMS 过程检验录入与维修归因回写
│   │   ├── qms_process_exec.ps1           # QMS 过程检验 SERIALIZABLE SQL 脚本
│   │   ├── qms_tracking_write.py          # QMS 原材料跟踪单下半段回写与 OA 解析
│   │   └── qms_tracking_exec.ps1          # QMS 原材料跟踪单 SQL + 归档脚本
│   └── printer/
│       └── printer_route.py               # 云打印多级路由与中文回执格式化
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
