# `nuvo_agent` verification map

This directory is the maintained source for verifying the user-facing and operator-facing behavior of `nuvo_agent`. Read this index before driving the repo, then follow the matching feature file as the exact recipe.

## Baseline preconditions

- Run from the `nuvo_agent` repository root with `.venv/bin/python` synced via `uv sync --frozen --inexact --extra dev --extra pulsar-compat`.
- Export separate `$SCRATCH_DIR` and `$EVIDENCE_DIR` under `/tmp/` (outside the repository) so concurrent runs never share state and cleanup never deletes proof artifacts.
- Set `PYTHONPATH=../pulsar:.` when `../pulsar` is present on disk; pass `--no-pulsar` explicitly when testing standalone CI behavior.
- Run `Doctor` (`.venv/bin/python scripts/ops/verify.py --mode fast --json`) before driving features and require exit code `0`.
- Never drive live production port `8891` or mutate `D:\work\erp-pilot` during sandbox or offline verification runs.

## Driving conventions

- Start every recipe from the baseline state unless its preconditions specify additional fixtures in `$SCRATCH_DIR`.
- Treat every CLI command and flag as literal; prefer structured `--json` outputs and exit codes over scraping human prose.
- Capture both the command exit code and the JSON stdout into `$EVIDENCE_DIR` for every step.
- Verify side effects directly on disk (for example, confirming `$SCRATCH_DIR/wt-state.json` was not created on `--dry-run`, or confirming `PF06` reports `unchanged=7/7`).
- Remove `$SCRATCH_DIR` during cleanup and confirm `$EVIDENCE_DIR` files remain present and non-empty.

## Proof and skip reporting

- Capture the executed command, exit code, structured JSON result, and observed side effects (or verified absence of side effects).
- Record the feature ID and sub-feature IDs exercised alongside each saved artifact.
- When a Windows-only dependency (`pytds` + DPAPI `qms-db-ro.json`, `\\.\pipe\erp-exec`, or live Windows Task Scheduler) is unavailable on macOS/Linux, report that live path as unverified rather than claiming a macOS mock proved the Windows host.
- Do not report a skipped entry point as verified through a different path.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing the user-visible behavior. It then uses exactly four H2 sections in this order:

1. `Sub-features` lists short IDs with one line for each behavior.
2. `How to get to it (user POV)` lists every operator/user entry point.
3. `Driving it with <harness>` starts with `Preconditions:` and uses labeled bullets that pair each action with an exact command and observable result.
4. `Gotchas` lists traps that can waste or invalidate a verification run.

## Features

- [Offline contracts & hardening gates](./offline-contracts.md) covers `verify.py` (`fast`, `full`, standalone `--no-pulsar`), `S01`–`S14` offline acceptance, and the 54-entry bug regression matrix gate.
- [Isolated gateway sandbox](./gateway-sandbox.md) covers spinning up a disposable `tool-gateway` on a free port and verifying `tools/list` deferral, `load_tool_group`, strict RO denial, and zero sentinel secret leakage (`SB01`–`SB04`).
- [Preflight read-only acceptance](./preflight-ro.md) covers the 6-gate pre-release check (`PF01`–`PF06`), including the QMS `pytds` anti-`.ps1`-fallback red alert and `pilot_dir` zero-pollution snapshot.
- [Watched scheduled tasks inspector](./watched-tasks.md) covers `check_watched_tasks.py --dry-run` across healthy (`0`), anomaly (`1`), and config/snapshot error (`2`) exit codes with zero state mutation.
