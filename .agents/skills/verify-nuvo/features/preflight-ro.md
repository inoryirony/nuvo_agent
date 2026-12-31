# Preflight read-only acceptance

Preflight read-only acceptance (`--mode preflight`) runs 6 non-intrusive pre-release hard gates (`PF01`–`PF06`) before deploying to the Windows production host, ensuring dual-repo cleanliness, allowed-only drift, QMS pure-Python `pytds` execution (blocking `.ps1` fallback with a red alert), ERP `newnuvo` read-only pipe responsiveness, isolated 4/4 sandbox security, watched-tasks dry-run health, and zero mutation of production `pilot_dir` files.

## Sub-features

- `pf01-repos-and-drift` asserts `nuvo_agent` and `pulsar` both have clean `git status --porcelain` and `check_prod_drift.py --check --json` has 0 disallowed non-`ok` files (allowing only `--allow-drift-rel`, defaulting to `skills/project-follow-up/SKILL.md`).
- `pf02-qms-pytds-redline` asserts `resolve_sql_backend(prefer_readonly=True) == "python"` and `qms_query.run_sql` returns `ok=True`, `backend=="python"`, and latency `<= --qms-max-ms`, immediately failing with `[ALERT:QMS_PS1_FALLBACK]` (and `[FAIL][RED-ALERT]` in text mode) on any `.ps1` fallback.
- `pf03-erp-ro-smoke` calls `adapters.erp._erp_pipe.default_pipe_query("newnuvo", "SELECT TOP 1 1 AS ok", 1, req_id_prefix="pf", timeout_s=10.0)` and asserts `ok=True`, value `1`, and latency `<= --erp-max-ms`.
- `pf04-isolated-sandbox` runs `_run_sandbox_suite` inside a temporary subdirectory of `--sandbox-dir` (cleaned in `finally`) and asserts 4/4 pass.
- `pf05-watched-tasks-dry-run` invokes `check_watched_tasks.py --dry-run --json` with a disposable state file under `--sandbox-dir`, falling back to `config/watched-tasks.example.json` if `<pilot-dir>/watched-tasks.json` is absent, and fails on exit code `1` (faulty tasks) or `2` (config/query error).
- `pf06-pilot-zero-pollution` compares pre-run and post-run `(exists, size, mtime_ns, sha256)` snapshots of 7 critical files in `pilot_dir` and fails on any change.

## How to get to it (user POV)

- Run on Windows PowerShell (`qm7lrnb-ts`) before releasing (JSON output):
  ```powershell
  $env:PYTHONPATH = "D:\work\pulsar;."
  .venv\Scripts\python.exe scripts\ops\sandbox_acceptance.py --mode preflight --json
  ```
- Run human-readable output on Windows PowerShell (surfaces `[FAIL][RED-ALERT]` on QMS `.ps1` fallback):
  ```powershell
  $env:PYTHONPATH = "D:\work\pulsar;."
  .venv\Scripts\python.exe scripts\ops\sandbox_acceptance.py --mode preflight
  ```
- Run offline unit-test verification on macOS/Linux bash:
  ```bash
  PYTHONPATH=../pulsar:. .venv/bin/python -m pytest -q tests/test_sandbox_acceptance.py
  ```

## Driving it with sandbox-acceptance

Preconditions:

- For live preflight: running on Windows host (`qm7lrnb-ts`) with `D:\work\nuvo_agent`, `D:\work\pulsar`, `D:\work\erp-pilot`, `D:\work\kustom-qms\qms-db-ro.json`, and ERP named pipe service active.
- For offline contract proof on macOS/Linux: `.venv` synced and `../pulsar` available.
- `$EVIDENCE_DIR` exists outside the repository.

- **Run offline preflight gate unit suite (macOS/Linux/Windows).** Execute `PYTHONPATH=../pulsar:. .venv/bin/python -m pytest -q tests/test_sandbox_acceptance.py > "$EVIDENCE_DIR/preflight-unit.txt"`. Exit code is `0`; covers all `PF01`–`PF06` pass and failure paths including `[ALERT:QMS_PS1_FALLBACK]`, dirty repos, disallowed drift, watched-tasks rc `0/1/2`, and `permissions.json` mutation detection.
- **Run live preflight on Windows host (PowerShell).** Execute:
  ```powershell
  $env:PYTHONPATH = "D:\work\pulsar;."
  .venv\Scripts\python.exe scripts\ops\sandbox_acceptance.py `
    --mode preflight `
    --pulsar-repo D:\work\pulsar `
    --pilot-dir D:\work\erp-pilot `
    --sandbox-dir D:\work\erp-pilot-sandbox `
    --json > "$env:EVIDENCE_DIR\preflight-live.json"
  ```
  Exit code is `0`; JSON reports `"ok": true`, `"passed": 6`, `"total": 6`, `PF02` detail contains `backend=python`, and `PF06` detail contains `unchanged=7/7`.
- **Inspect fallback and redline fields.** Confirm `PF02` never contains `[ALERT:QMS_PS1_FALLBACK]` and `PF05` notes `config_fallback=config/watched-tasks.example.json` if `D:\work\erp-pilot\watched-tasks.json` has not been deployed yet.

## Gotchas

- `PF02`, `PF03`, and live Windows Task Scheduler inside `PF05` require the real Windows host (DPAPI decryption of `qms-db-ro.json`, live `\\.\pipe\erp-exec`, and `Get-ScheduledTaskInfo`). Running `--mode preflight` directly on macOS will intentionally fail `PF02` with `[ALERT:QMS_PS1_FALLBACK]` because `resolve_sql_backend()` returns `"ps1"` on non-Windows without an injected connector.
- `--allow-drift-rel` defaults to `skills/project-follow-up/SKILL.md`. Passing `--allow-drift-rel <path>` overrides the default allowlist, so repeat the flag if you want to allow multiple specific paths.
- `PF05` fails (does not silently pass) when `check_watched_tasks.py --dry-run` returns exit code `1` (any non-optional scheduled task missing, disabled, stale, or failed); fix or deploy the task before releasing.
