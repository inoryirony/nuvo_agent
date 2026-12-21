# 罗孚 SMT 贴片库极简扫码套件（3 件套）

严格遵循 `erp-platform` 分层与 Pulsar 微内核边界，不改 SKSoft ERP 窗口、不改表结构、不自建第二套调度器。

## 目录结构

1. **件 1 — ERP 读写适配层**：`D:\work\erp-platform\integration\sksoft\smt_ops.py`
   - 读接口：`list_open_smt_pos` / `list_smt_queue` / `list_smt_pick_slips` / `get_pick_slip_by_location` / `list_unaudited_1001_smt` / `list_smt_operators`
   - 写接口（**默认 `dry_run`**）：`accept_new` / `accept_qc_pass` / `accept_to_1001`（强制写 `plan_no`/`plan_xh` + `kc_kczz` 单库位硬拦截 + `xt_yhqx` 个人权限门禁）
2. **件 2 — Pulsar 异步工作流**：`D:\work\erp-platform\workflows\smt\`
   - `probe_smt_iqc.py` + `endpoint-smt_iqc_sync.json`：60s 轮询 QMS `NUVOSQL`，以 ERP `cg_accept_account` 为幂等真源
   - `worker_smt_iqc.py` + `workflow-smt-iqc-sync.json`：确定性 Python Worker（零 LLM 成本）回写 IQC 结果；先检后扫自动进预检缓存；多单歧义拒绝猜测并转异常
   - `worker_smt_digest.py` + `workflow-smt-daily-digest.json`：每日 17:30 日清汇总（未审 1001 + 待检/待上架 + 4 类异常）
3. **件 3 — 极薄 H5 扫码壳**：`D:\work\erp-platform\tools\smt-pda\`
   - `server.py` + `index.html`：纯标准库、零 CDN、零后台线程；支持激光枪/手机扫码、陌生条码「边扫边学」、离线 500 条缓存防重、4 类异常登记与 CSV 导出
   - 唯一本地状态：`D:\work\erp-state\smt.sqlite3`（仅存 ERP 缺失的 `barcode_map`、`smt_exceptions`、`qms_precheck_cache`、`scan_audit_log`）

## 启动与验收命令

```powershell
# 1. 运行全部 3 套件单元测试
python D:\work\erp-platform\integration\sksoft\test_smt_ops.py
python D:\work\erp-platform\workflows\smt\test_smt_workflows.py
python D:\work\erp-platform\tools\smt-pda\test_smt_pda.py

# 2. 启动演练版 H5 扫码壳（默认 DRY-RUN，不写生产库）
python D:\work\erp-platform\tools\smt-pda\server.py --host 0.0.0.0 --port 8860
# 局域网手机/PDA 访问：http://192.168.1.80:8860

# 3. 正式切换生产写入（须先为 wly/yxm 在 ERP 开通 010718/010719/011001 权限）
python D:\work\erp-platform\tools\smt-pda\server.py --host 0.0.0.0 --port 8860 --commit --session-file <erp_session.json>

# 4. 挂入现网 Pulsar（验收通过后复制到 D:\work\erp-pilot\custom-workflows\）
copy D:\work\erp-platform\workflows\smt\endpoint-smt_iqc_sync.json D:\work\erp-pilot\custom-workflows\
copy D:\work\erp-platform\workflows\smt\workflow-smt-iqc-sync.json D:\work\erp-pilot\custom-workflows\
copy D:\work\erp-platform\workflows\smt\workflow-smt-daily-digest.json D:\work\erp-pilot\custom-workflows\
```
