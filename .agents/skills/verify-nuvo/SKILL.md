---
name: verify-nuvo
description: "Drive and verify nuvo_agent's CLI gates, offline contracts, isolated MCP tool-gateway sandbox, preflight read-only smoke checks, and watched-tasks dry-run inspector with persistent proof artifacts. Use before releasing nuvo_agent changes, after updating adapters/prompts/ops scripts, or when proving end-to-end gateway isolation and contract regressions."
---

# Verify `nuvo_agent`

`nuvo_agent` is a factory configuration and stateless MCP `exec` adapter repository that runs alongside the `pulsar` kernel (`../pulsar`). Its user-facing verification surfaces are:

1. **Unified CLI gates** (`scripts/ops/verify.py`, `scripts/ops/check_repo_contracts.py`, `scripts/ops/check_prod_drift.py`).
2. **Isolated MCP HTTP `tool-gateway` sandbox** (`scripts/ops/sandbox_acceptance.py --mode sandbox`), which spawns a real `workflows.aide.tool_gateway` process on a free localhost port and exercises `tools/list`, `load_tool_group`, and `tool_invoke` over HTTP JSON-RPC.
3. **Pre-release read-only preflight gate** (`scripts/ops/sandbox_acceptance.py --mode preflight`), which validates dual-repo cleanliness, production drift allowlist, QMS Python `pytds` direct read-only SQL (red-alerting on `.ps1` fallback), ERP `newnuvo` read-only pipe smoke, isolated sandbox 4/4, watched-tasks `--dry-run`, and zero mutation of the production pilot directory.
4. **Watched Windows Scheduled Tasks CLI** (`scripts/ops/check_watched_tasks.py --dry-run`).

Read [`features/README.md`](./features/README.md) first to see the full feature map before driving a journey.

## Launch

`nuvo_agent` has no permanently running dev server to start by hand: short-lived CLI checks run directly via `.venv/bin/python`, and the isolated MCP gateway is launched per run inside a disposable sandbox directory on an ephemeral localhost port (`127.0.0.1:0`).

1. Ensure the local virtual environment has all dev and Pulsar-compat packages installed (run once per checkout or after `uv.lock` updates):
   ```bash
   uv sync --frozen --inexact --extra dev --extra pulsar-compat
   ```
2. Export isolated scratch and persistent evidence directories **outside** the git repository so concurrent runs never collide and cleanup never deletes proof artifacts:
   ```bash
   export RUN_ID="verify-nuvo-$(date +%Y%m%dT%H%M%S)-$$"
   export SCRATCH_DIR="/tmp/${RUN_ID}-scratch"
   export EVIDENCE_DIR="/tmp/${RUN_ID}-evidence"
   mkdir -p "$SCRATCH_DIR" "$EVIDENCE_DIR"
   ```
3. **Readiness contract (sandbox gateway):** when `scripts/ops/sandbox_acceptance.py --mode sandbox` starts `workflows.aide.tool_gateway`, readiness requires HTTP `200` on `GET http://127.0.0.1:<free_port>/health` AND `tools/list` returning both `load_tool_group` and `tool_invoke` over `POST /mcp` with a freshly minted HMAC capability token.
4. **Isolation boundary:** never target live production port `8891` or `D:\work\erp-pilot` for mutating or sandbox runs. Always use ephemeral ports and `$SCRATCH_DIR` for sandbox/state files.

## Doctor

Run this single read-only check before driving any feature to confirm the checkout, virtual environment, Ruff ratchet, `.ps1` encoding, repository contracts, and offline eval bench are healthy:

```bash
PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/verify.py --mode fast --json \
  > "$EVIDENCE_DIR/doctor-verify-fast.json"
```

Confirm:
- Exit code is `0`.
- JSON `ok` is `true`, `steps` reports `ruff_ratchet` (`status == "pass"`, violations `<=` baseline), `ps1_encoding` (`pass`), `repo_contracts` (`pass`), and `eval_bench` (`pass` when `../pulsar` is present, or explicitly `skipped` in standalone mode).
- Check repo cleanliness awareness: `git status --short` (note any pre-existing external dirty files such as `pyproject.toml` or `services/srm/` and never touch them).

If `Doctor` fails, stop and fix the underlying contract/lint/env failure before driving mapped features.

## Drive

Drive mapped journeys using the exact recipes in [`features/`](./features/README.md):

- **Offline contracts & matrix** ([`features/offline-contracts.md`](./features/offline-contracts.md)):
  ```bash
  PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/verify.py --mode full --json \
    > "$EVIDENCE_DIR/offline-verify-full.json"
  .venv/bin/python scripts/ops/verify.py --mode full --no-pulsar --json \
    > "$EVIDENCE_DIR/offline-verify-standalone.json"
  PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/sandbox_acceptance.py --mode offline --json \
    > "$EVIDENCE_DIR/offline-s01-s14.json"
  ```
- **Isolated MCP tool-gateway sandbox** ([`features/gateway-sandbox.md`](./features/gateway-sandbox.md)):
  ```bash
  PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/sandbox_acceptance.py \
    --mode sandbox --pulsar-repo ../pulsar --json \
    > "$EVIDENCE_DIR/gateway-sandbox.json"
  ```
- **Pre-release read-only preflight (`PF01`–`PF06`)** ([`features/preflight-ro.md`](./features/preflight-ro.md)):
  - **Windows PowerShell (`qm7lrnb-ts`, live host):**
    ```powershell
    $env:PYTHONPATH = "D:\work\pulsar;."
    .venv\Scripts\python.exe scripts\ops\sandbox_acceptance.py `
      --mode preflight `
      --pulsar-repo D:\work\pulsar `
      --pilot-dir D:\work\erp-pilot `
      --sandbox-dir D:\work\erp-pilot-sandbox `
      --json > "$env:EVIDENCE_DIR\preflight-ro.json"
    ```
  - **macOS / Linux bash (offline contract proof):**
    ```bash
    PYTHONPATH=../pulsar:. .venv/bin/python -m pytest -q tests/test_sandbox_acceptance.py \
      > "$EVIDENCE_DIR/preflight-unit.txt"
    ```
- **Watched scheduled tasks inspector** ([`features/watched-tasks.md`](./features/watched-tasks.md)):
  ```bash
  .venv/bin/python scripts/ops/check_watched_tasks.py \
    --dry-run --json \
    --config config/watched-tasks.example.json \
    --input-json "$SCRATCH_DIR/wt-snapshot.json" \
    --state-file "$SCRATCH_DIR/wt-state.json" \
    > "$EVIDENCE_DIR/watched-tasks-dry-run.json"
  ```

## Evidence

Store all proof artifacts in `$EVIDENCE_DIR` (outside both the repo and `$SCRATCH_DIR`) so teardown never removes them.

Proof standards:
- **Real user path:** exercise the real CLI entrypoints and live localhost `tool-gateway` HTTP JSON-RPC protocol (`SB01`–`SB04`), not internal private setters.
- **Action + resulting state:** record the exact command, exit code, stdout JSON payload, stderr (if any), and feature ID.
- **Side-effect verification:** do not trust `--dry-run` or `sandbox` by name alone:
  - For `watched-tasks`, assert `$SCRATCH_DIR/wt-state.json` does **not** exist after `--dry-run`, `dry_run` is `true`, `sent` is `false`, and `state_saved` is `false`.
  - For `gateway-sandbox`, assert `SB04` confirms `sentinel_absent=True` and `SB03` returns `error=GROUP_NOT_FOUND_OR_LOCKED`.
  - For `preflight-ro`, assert `PF06` verifies `(exists, size, mtime_ns, sha256)` of all 7 files under `pilot_dir` are unchanged, and `PF02` confirms `backend=python` without `[ALERT:QMS_PS1_FALLBACK]`.
- **Stand-in honesty:** if `preflight-ro` is verified via offline unit tests on macOS instead of live Windows `qm7lrnb-ts`, explicitly report that Windows Task Scheduler, DPAPI `qms-db-ro.json` + `pytds`, and `\\.\pipe\erp-exec` remain unverified until run on the Windows host.

## Cleanup

Clean up only scratch state and any processes explicitly spawned by this verification run. **Never** run `pkill` / `killall` by process name, and **never** delete `$EVIDENCE_DIR`.

```bash
# 1. If a manual background process PID was recorded in $SCRATCH_DIR/pids, terminate only those PIDs:
if [ -f "$SCRATCH_DIR/pids" ]; then
  while read -r pid; do
    [ -n "$pid" ] && kill "$pid" 2>/dev/null || true
  done < "$SCRATCH_DIR/pids"
fi

# 2. Remove disposable scratch files only:
rm -rf "$SCRATCH_DIR"

# 3. Verify evidence survived cleanup and is non-empty:
ls -la "$EVIDENCE_DIR"
find "$EVIDENCE_DIR" -type f -size +0c
```

Also run `git status --short` inside `nuvo_agent` to confirm the verification run left zero untracked artifacts in the repository.

## Helpers

All operational helpers live in `scripts/ops/` and are directly invokable with `.venv/bin/python`:

- `scripts/ops/verify.py`: unified hardening gate (`--mode fast|full`, `--no-pulsar`, `--json`, `--update-baseline`).
- `scripts/ops/sandbox_acceptance.py`: acceptance harness (`--mode offline|sandbox|live-ro|preflight`, `--pulsar-repo`, `--pilot-dir`, `--sandbox-dir`, `--qms-max-ms`, `--erp-max-ms`, `--watched-tasks-config`, `--allow-drift-rel`, `--json`).
- `scripts/ops/check_watched_tasks.py`: scheduled tasks inspector (`--dry-run`, `--json`, `--config`, `--input-json`, `--state-file`).
- `scripts/ops/check_prod_drift.py`: SHA-256 repo-vs-production drift checker (`--check --json`, `--prod-root <dir>`).
- `scripts/ops/check_repo_contracts.py`: 10-point static architecture and no-duplicate-primitives gate (`--allow-standalone`).
