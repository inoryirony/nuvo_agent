# Watched scheduled tasks inspector

Watched scheduled tasks inspector (`scripts/ops/check_watched_tasks.py`) evaluates scheduled task snapshots against staleness and exit-code policies and builds cooldown-guarded DingTalk alerts, supporting `--dry-run` with `--input-json` so operators and CI can prove healthy (`0`), faulty (`1`), and misconfigured (`2`) paths with zero network sends and zero state-file mutations.

## Sub-features

- `wt-dry-run-healthy` evaluates a healthy snapshot JSON and exits `0` with `ok: true`, `dry_run: true`, `sent: false`, and `state_saved: false`.
- `wt-dry-run-anomaly` detects a failed, disabled, missing, or stale non-optional task, builds the DingTalk `sampleMarkdown` payload, and exits `1` without sending or writing state.
- `wt-dry-run-config-error` refuses to silently skip a missing or malformed config/snapshot and exits `2` with `status: "config_missing" | "config_invalid" | "snapshot_error"`.
- `wt-zero-state-mutation` guarantees `--dry-run` never creates or modifies `--state-file`.

## How to get to it (user POV)

- Run `.venv/bin/python scripts/ops/check_watched_tasks.py --dry-run --json --config <cfg> --input-json <snapshot> --state-file <tmp-state>`.
- On Windows hosts, omit `--input-json` to query live Windows Task Scheduler (`Get-ScheduledTask` / `Get-ScheduledTaskInfo`) in `--dry-run` mode.
- Also invoked automatically as gate `PF05` inside `scripts/ops/sandbox_acceptance.py --mode preflight`.

## Driving it with watched-tasks-cli

Preconditions:

- `$SCRATCH_DIR` and `$EVIDENCE_DIR` exist outside the repository.
- `config/watched-tasks.example.json` is present in `nuvo_agent`.

- **Seed healthy and faulty fixtures in scratch.** Write two snapshot JSON files (`$SCRATCH_DIR/wt-healthy.json` with current CST timestamp and `last_task_result: 0` for the 3 required tasks `NuVo-Arrival-Diff-Daily`, `NuVo-Access-Sync`, `NuVo-OA-Template-Sync`; and `$SCRATCH_DIR/wt-faulty.json` with `last_task_result: 1` for `NuVo-Arrival-Diff-Daily`).
- **Drive healthy dry-run (rc=0).** Run `.venv/bin/python scripts/ops/check_watched_tasks.py --dry-run --json --config config/watched-tasks.example.json --input-json "$SCRATCH_DIR/wt-healthy.json" --state-file "$SCRATCH_DIR/wt-state.json" > "$EVIDENCE_DIR/wt-healthy-out.json"`. Exit code is `0`; JSON reports `"ok": true`, `"status": "ok"`, `"dry_run": true`, `"sent": false`, `"state_saved": false`; `$SCRATCH_DIR/wt-state.json` does not exist.
- **Drive faulty dry-run (rc=1).** Run `.venv/bin/python scripts/ops/check_watched_tasks.py --dry-run --json --config config/watched-tasks.example.json --input-json "$SCRATCH_DIR/wt-faulty.json" --state-file "$SCRATCH_DIR/wt-state.json" > "$EVIDENCE_DIR/wt-faulty-out.json"` (expect exit code `1`). JSON reports `"status": "alert"`, `anomalies` includes `NuVo-Arrival-Diff-Daily`, `"dry_run": true`, `"sent": false`, `"state_saved": false`; `$SCRATCH_DIR/wt-state.json` still does not exist.
- **Drive missing-config dry-run (rc=2).** Run `.venv/bin/python scripts/ops/check_watched_tasks.py --dry-run --json --config "$SCRATCH_DIR/missing.json" --input-json "$SCRATCH_DIR/wt-healthy.json" --state-file "$SCRATCH_DIR/wt-state.json" > "$EVIDENCE_DIR/wt-missing-out.json"` (expect exit code `2`). JSON reports `"ok": false` and `"status": "config_missing"`.

## Gotchas

- Omitting `--input-json` on macOS/Linux intentionally exits `2` (`snapshot_error`) because live `Get-ScheduledTaskInfo` queries are Windows-only; always pass `--input-json` on non-Windows hosts.
- Always pass an explicit `--state-file` inside `$SCRATCH_DIR` so a forgotten `--dry-run` flag can never touch `D:\work\erp-state\watched-tasks-alert-state.json`.
- `config/watched-tasks.example.json` uses `<ADMIN_DINGTALK_UID>` as a placeholder target (ignored by `_PLACEHOLDER_RE`). In `--dry-run` mode no DingTalk API call is made; live non-dry-run alerts require real targets via `watched-tasks.json` or `NUVO_WATCHED_TASKS_ALERT_TARGETS`.
