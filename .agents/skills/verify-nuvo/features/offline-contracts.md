# Offline contracts & hardening gates

Offline contracts verify that `nuvo_agent` adapters, prompts, PowerShell scripts, Ruff ratchet baseline, static architecture contracts (including Rule 10 no-duplicate-primitives), offline eval bench, `S01`–`S14` acceptance checks, and the 54-entry production bug regression matrix all pass locally without touching production services.

## Sub-features

- `verify-fast` enforces the pre-push gate: Ruff monotonic ratchet (`<=` baseline), `.ps1` BOM/CRLF encoding, 10 repository contracts, and `eval_bench --tier all-offline`.
- `verify-full` runs `verify-fast` plus the complete `tests/` pytest suite with sibling `../pulsar`.
- `verify-standalone` runs `verify.py --mode full --no-pulsar` and explicitly reports Pulsar-dependent skips while passing all standalone tests (including `test_bug_regression_matrix.py`).
- `offline-s01-s14` runs `sandbox_acceptance.py --mode offline` to verify 14 cross-repo security and adapter regressions in temp directories.
- `bug-matrix-gate` validates `tests/bug_regression_matrix.json` schema, zero PII, and AST existence of every claimed `covered_by` test function.

## How to get to it (user POV)

- Run `.venv/bin/python scripts/ops/verify.py --mode fast` (automatically invoked by `.githooks/pre-push`).
- Run `PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/verify.py --mode full` before merging or deploying.
- Run `.venv/bin/python scripts/ops/verify.py --mode full --no-pulsar` to reproduce standalone GitHub Actions CI.
- Run `PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/sandbox_acceptance.py --mode offline --json`.
- Run `.venv/bin/python -m pytest -q tests/test_bug_regression_matrix.py`.

## Driving it with verify-cli

Preconditions:

- `nuvo_agent/.venv` is synced with `uv sync --frozen --inexact --extra dev --extra pulsar-compat`.
- `$EVIDENCE_DIR` exists outside the repository.
- Sibling `../pulsar` exists on disk for full-mode runs.

- **Run fast pre-push gate.** Execute `PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/verify.py --mode fast --json > "$EVIDENCE_DIR/verify-fast.json"`. Exit code is `0`; JSON has `"ok": true`, `ruff_ratchet.total_current <= ruff_ratchet.total_baseline`, `repo_contracts.ok == true`, and `eval_bench.ok == true`.
- **Run full gate with Pulsar.** Execute `PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/verify.py --mode full --json > "$EVIDENCE_DIR/verify-full.json"`. Exit code is `0`; JSON has `"ok": true`, `"pulsar_available": true`, and `"partial": false`.
- **Run standalone CI mode.** Execute `.venv/bin/python scripts/ops/verify.py --mode full --no-pulsar --json > "$EVIDENCE_DIR/verify-standalone.json"`. Exit code is `0`; JSON has `"ok": true`, `"partial": true`, and explicitly lists skipped Pulsar-only checks/tests without failing standalone tests.
- **Run offline S01–S14 acceptance.** Execute `PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/sandbox_acceptance.py --mode offline --json > "$EVIDENCE_DIR/offline-s01-s14.json"`. Exit code is `0`; JSON has `"ok": true`, `"passed": 14`, `"total": 14`.
- **Run bug regression matrix verification.** Execute `.venv/bin/python -m pytest -q tests/test_bug_regression_matrix.py > "$EVIDENCE_DIR/bug-matrix-pytest.txt"`. Exit code is `0`; all schema, zero-PII, and real-AST-reference assertions pass.

## Gotchas

- `scripts/ops/ruff_baseline.json` is strictly monotonic (shrink-only): adding even one new Ruff violation in a touched file fails `verify.py`. Run `.venv/bin/ruff check <touched-files>` before `verify.py`.
- `check_repo_contracts.py` Rule 10 scans `.py`/`.ps1`/`.ts` outside `tests/` for raw `\\.\pipe\erp-exec`, raw DingTalk hosts, raw `pilot-env.json` reads without importing `adapters._pilot_env`, raw `DWS_TASK_CONTEXT_FILE`, and any new QMS `.ps1` file.
- `services/srm/` is excluded from `verify.py` and pytest (`--ignore=services/srm`); do not touch external dirty files (`pyproject.toml`, `services/srm/`).
- If `../pulsar` is missing, `verify-fast` and `verify-full` silently degrade to partial mode unless you check `"partial": false` in the JSON output.
