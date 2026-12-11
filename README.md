# nuvo_agent

工厂专属的业务扩展与配置仓库，搭配只读共享内核 [`pulsar`](https://github.com/inoryirony/pulsar) 使用。

## 架构边界

- **共享内核（`pulsar` `main`）**：通道收发、Harness 调度（Pi / Claude Code / Codex）、统一权限网关 `PolicyEngine` + `ToolGatewayServer`（支持 `kind: "exec"` 无状态适配器与配置热重载）。
- **本仓库（`nuvo_agent`）**：仅维护工厂自身的**非敏感**配置模板、业务提示词与轻量无状态 `exec` 适配器。
- **原系统权威权限**：`permissions.json` 只管「钉钉账号 → 各系统操作员绑定」与「AI 能力准入锁」；具体 ERP 菜单权限（`xt_yhqx`）、QMS 权限（`QX`）等**永远由适配器以当前调用者本人账号实时交由原系统核验**。

## 目录结构

```text
nuvo_agent/
├── AGENTS.md                         # 本仓路由表与运行时铁律
├── config/
│   ├── permissions.example.json      # 统一身份 / 多账套账号 / 角色锁模板
│   └── tool-gateway.example.json     # ToolGatewayServer exec 适配器模板
├── prompts/
│   └── stock-out-2001.md             # ERP 2001 成品出库 SOP 提示词
├── adapters/
│   └── erp/
│       └── erp_stock_out_2001.py     # 无状态 exec 适配器（支持 --describe）
└── tests/
    └── test_erp_stock_out_2001.py    # 适配器离线单测
```

## 快速验证

```bash
# 1. 运行离线单元测试
pytest -q tests/

# 2. 查看适配器自动暴露的工具 Schema
python3 adapters/erp/erp_stock_out_2001.py --describe
```

## 生产部署要点（Windows 主机）

1. **Session 1 铁律**：`ToolGatewayServer` 必须随交互式计划任务运行在 **Interactive Session 1**（不可作为 Windows Service 跑在 Session 0，否则无法访问内网 SMB 共享、ERP 管道与本地 WPS COM）。
2. **机密隔离**：`PULSAR_GATEWAY_SIGNING_KEY`、`NUVO_PREVIEW_SECRET` 与真实钉钉 UID 仅存于主机本地环境文件与实例化后的 `config/permissions.json` / `config/tool-gateway.json`（均已被 `.gitignore` 忽略），绝不提交到 Git。
3. **热重载边界**：修改 `permissions.json` 会在每次新对话请求自动生效；修改 `tool-gateway.json` 中的服务与工具定义会由网关按文件变更自动热重载（修改监听端口或更新适配器 `.py` 源码仍需重启网关进程）。
