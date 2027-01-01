# SRM 协同核心包（`services/srm`）

独立、纯 Python 3.11+ 标准库、零三方运行时依赖、零宿主耦合的协同单据核心引擎。

## 边界设计

- **严格 4 张 SQLite WAL 表**：`partners`、`collab_docs`、`collab_doc_lines`、`collab_events`（引擎级 `CHECK` + 不可变触发器）。
- **外部系统通过 `Protocol` 注入**：`ErpBridge`、`QmsBridge`、`Notifier`、`Clock`；绝不导入 `adapters.*`、`workflows.*`、`pulsar.*` 或其他 `services.*`。
- **可独立打包**：把 `services/srm/` 整个目录复制到任意空目录，仅凭 Python 3.11+ 即可直接导入运行。

## 独立门禁命令

```sh
uv run ruff check --config services/srm/ruff.toml services/srm
uv run ty check services/srm
uv run pytest -v services/srm/tests
```

## 7 大不变量证明级测试

| 文件 | 证明目标 |
|---|---|
| `tests/test_isolation_proof.py` | AST 证明零外部依赖 + 复制到独立临时目录子进程可运行 |
| `tests/test_arithmetic_proof.py` | 精确 `Decimal` 定点算术、非法数值硬拒、拆分多行聚合防绕过 |
| `tests/test_fsm_exhaustive.py` | `7×7` 全状态转移穷举、可达/终止/墓碑图论证明、SQLite 原生约束与只增不删触发器 |
| `tests/test_model_checking.py` | 内存数学规格预言机 `SpecOracle` × 1,000+ 步随机操作等价性与守恒律检验 |
| `tests/test_concurrency_proof.py` | 16 线程真实磁盘 WAL 并发超送、并发重扫、并发发号唯一无间隙 |
| `tests/test_atomicity_and_idempotency.py` | 幂等性、同键异参冲突、ERP 写失败全回滚、通知失败不回滚收货 |
| `tests/test_security_proof.py` | `3×7` 三权分立 RBAC 穷举、跨供应商隔离、提示词注入不可穿透 |
