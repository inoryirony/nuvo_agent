# Isolated gateway sandbox

Isolated gateway sandbox launches a real `workflows.aide.tool_gateway` HTTP server on an ephemeral localhost port with a minimal environment allowlist and empty temp directories overriding all production paths, proving end-to-end MCP tool deferral, group loading, strict read-only isolation, and zero secret leakage.

## Sub-features

- `sb01-tools-list-deferral` verifies `POST /mcp` `tools/list` exposes `load_tool_group` and `tool_invoke` under a compact deferred payload.
- `sb02-load-tool-group` verifies an authorized token can load the deferred `hardware` tool group and discover `part_provider_status`.
- `sb03-ro-isolation` verifies a read-only token (`unlocked_locks=["erp_read"]`) attempting to load `hardware` receives HTTP 200 JSON-RPC `isError: true` with `error == "GROUP_NOT_FOUND_OR_LOCKED"`.
- `sb04-zero-secret-leak` verifies invoking `mcp__hardware__part_provider_status` succeeds and never echoes the injected `SENTINEL_SECRET_*` environment secret in the response body.

## How to get to it (user POV)

- Run `PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/sandbox_acceptance.py --mode sandbox --pulsar-repo ../pulsar --json`.
- Also executed automatically as gate `PF04` inside `scripts/ops/sandbox_acceptance.py --mode preflight`.

## Driving it with sandbox-acceptance

Preconditions:

- Sibling `../pulsar` checkout exists with `workflows/aide/tool_gateway.py` and a usable Python interpreter (`../pulsar/.venv/bin/python` or current `.venv/bin/python`).
- `$EVIDENCE_DIR` exists outside the repository.
- No production `pilot-env.json` or live credentials are required or read.

- **Launch and drive SB01–SB04.** Run `PYTHONPATH=../pulsar:. .venv/bin/python scripts/ops/sandbox_acceptance.py --mode sandbox --pulsar-repo ../pulsar --json > "$EVIDENCE_DIR/gateway-sandbox.json"`. Exit code is `0`.
- **Inspect structured proof.** Run `.venv/bin/python -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["ok"] and d["passed"]==4 and d["total"]==4; print([(c["case_id"], c["ok"], c["detail"]) for c in d["cases"]])' "$EVIDENCE_DIR/gateway-sandbox.json"`. Output lists `SB01`, `SB02`, `SB03`, and `SB04` all `True`, with `SB03` showing `error=GROUP_NOT_FOUND_OR_LOCKED unavailable=hardware` and `SB04` showing `ok=True sentinel_absent=True`.
- **Verify teardown left no stray sandbox gateway.** Confirm the spawned `workflows.aide.tool_gateway` child exited cleanly (its `finally` block terminates and waits on the child process, and its `TemporaryDirectory(prefix="nuvo-sandbox-")` is removed).

## Gotchas

- If `../pulsar` is not located at `../pulsar` and `PULSAR_REPO` is unset, `--mode sandbox` fails immediately with `SB00: PULSAR_REPO not found`. Pass `--pulsar-repo <path>` explicitly when using a non-standard checkout layout.
- The sandbox gateway prefers `../pulsar/.venv/bin/python` (or `.venv/Scripts/python.exe` on Windows). If `../pulsar/.venv` is broken or missing dependencies, gateway startup fails at `SB01` with stderr from the child process.
- Because the sandbox uses `_SANDBOX_ENV_ALLOWLIST` and points all `NUVO_*` / `DWS_*` config env vars at empty temp paths, `SB04` must report `configured_providers` without inheriting real host secrets—if a real secret ever appeared in `SB04`, treat it as an isolation leak.
