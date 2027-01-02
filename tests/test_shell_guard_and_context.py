"""Real Node runtime tests for guard-command.mjs, engram-erp-lib.mjs, shell_guard.ts fail-closed, and _task_context.ts."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPT = REPO_ROOT / "services" / "sksoft_erp" / "prompt" / "guard-command.mjs"
ENGRAM_LIB = REPO_ROOT / "services" / "sksoft_erp" / "engram-erp-lib.mjs"
ENGRAM_MCP = REPO_ROOT / "services" / "sksoft_erp" / "engram-erp-mcp.mjs"
TASK_CONTEXT_TS = REPO_ROOT / "extensions" / "_task_context.ts"
SHELL_GUARD_TS = REPO_ROOT / "extensions" / "shell_guard.ts"
AGENT_FEATURES_TS = REPO_ROOT / "extensions" / "agent_features.ts"


def _require_node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.fail("node executable is required to test .mjs/.ts extensions")
    return node


def _run_node(
    args: list[str],
    *,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    node = _require_node()
    full_env = os.environ.copy()
    if env is not None:
        full_env.update(env)
    return subprocess.run(
        [node, *args],
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=full_env,
        timeout=15,
        check=False,
    )


def _run_guard_cli(payload: dict[str, object], *, config_path: Path) -> dict[str, object]:
    proc = _run_node(
        [str(GUARD_SCRIPT)],
        input_text=json.dumps(payload),
        env={"ERP_AGENT_CONFIG": str(config_path)},
    )
    assert proc.returncode == 0, f"guard-command failed: {proc.stderr or proc.stdout}"
    return json.loads(proc.stdout)


def test_guard_command_cli_allows_and_blocks(tmp_path: Path) -> None:
    cfg = tmp_path / "erp-agent-config.json"
    cfg.write_text(
        json.dumps(
            {
                "admin": {"wecom_ids": ["wob_admin_001"], "dingtalk_ids": ["999000111"], "bh": "adm"},
                "protected_ops": ["secop"],
                "hard_limits": {
                    "deny_verbs": ["exec", "login"],
                    "deny_switches": ["-force"],
                    "deny_env": ["ERP_DEBUG_BYPASS"],
                    "deny_scripts": ["raw_sql.py"],
                },
            }
        ),
        encoding="utf-8",
    )

    ident = {"wecom_id": "wob_user_0001", "bh": "usr1"}
    # Harmless command passes.
    res_ok = _run_guard_cli({"command": "echo hello", "identity": ident}, config_path=cfg)
    assert res_ok["ok"] is True

    # Denied env var assignment blocked.
    res_env = _run_guard_cli({"command": "ERP_DEBUG_BYPASS=1 python app.py", "identity": ident}, config_path=cfg)
    assert res_env["ok"] is False
    assert "ERP_DEBUG_BYPASS" in str(res_env["reason"])

    # Direct erp.ps1 blocked for non-admin, allowed for admin (unless hitting deny_verbs).
    res_erp = _run_guard_cli({"command": "erp.ps1 list", "identity": ident}, config_path=cfg)
    assert res_erp["ok"] is False
    res_admin_verb = _run_guard_cli(
        {"command": "erp.ps1 exec -sql 'select 1'", "identity": {"wecom_id": "wob_admin_001", "bh": "adm"}},
        config_path=cfg,
    )
    assert res_admin_verb["ok"] is False

    # Cross-user --wecom-id blocked.
    res_cross = _run_guard_cli(
        {"command": "python erp_query.py --wecom-id wob_other_9999 stock", "identity": ident},
        config_path=cfg,
    )
    assert res_cross["ok"] is False

    # Non-admin PowerShell -EncodedCommand blocked.
    res_enc = _run_guard_cli({"command": "powershell -EncodedCommand AAA=", "identity": ident}, config_path=cfg)
    assert res_enc["ok"] is False


def test_guard_command_fallback_has_no_hardcoded_protected_ops(tmp_path: Path) -> None:
    missing_cfg = tmp_path / "does-not-exist.json"
    script = (
        f"import {{ loadConfig }} from {json.dumps(GUARD_SCRIPT.as_uri())};"
        f"const c = loadConfig({json.dumps(str(missing_cfg))});"
        "console.log(JSON.stringify(c));"
    )
    proc = _run_node(["--input-type=module", "-e", script])
    assert proc.returncode == 0, proc.stderr
    cfg = json.loads(proc.stdout)
    assert cfg["protected_ops"] == []


def test_guard_command_fail_closed_and_cache_key(tmp_path: Path) -> None:
    good_cfg = tmp_path / "good.json"
    good_cfg.write_text(json.dumps({"protected_ops": ["secop"], "hard_limits": {}}), encoding="utf-8")
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text("{corrupt-json", encoding="utf-8")

    # 1. Corrupted stdin JSON -> ok: false, reason mentions 守卫输入格式异常
    proc_bad_stdin = _run_node(
        [str(GUARD_SCRIPT)],
        input_text="{not-json",
        env={"ERP_AGENT_CONFIG": str(good_cfg)},
    )
    assert proc_bad_stdin.returncode == 0, proc_bad_stdin.stderr
    out_bad_stdin = json.loads(proc_bad_stdin.stdout)
    assert out_bad_stdin["ok"] is False
    assert "守卫输入格式异常" in str(out_bad_stdin["reason"])

    # Non-object stdin JSON -> ok: false
    proc_arr_stdin = _run_node(
        [str(GUARD_SCRIPT)],
        input_text="[]",
        env={"ERP_AGENT_CONFIG": str(good_cfg)},
    )
    assert proc_arr_stdin.returncode == 0, proc_arr_stdin.stderr
    assert json.loads(proc_arr_stdin.stdout)["ok"] is False

    # 2. Existing but corrupted config JSON -> fail-closed (ok: false) + stderr warning
    proc_bad_cfg = _run_node(
        [str(GUARD_SCRIPT)],
        input_text=json.dumps({"command": "echo hi", "identity": {"wecom_id": "wob_user_0001"}}),
        env={"ERP_AGENT_CONFIG": str(bad_cfg)},
    )
    assert proc_bad_cfg.returncode == 0, proc_bad_cfg.stderr
    out_bad_cfg = json.loads(proc_bad_cfg.stdout)
    assert out_bad_cfg["ok"] is False
    assert "守卫配置损坏" in str(out_bad_cfg["reason"])
    assert "load config failed" in proc_bad_cfg.stderr

    # 3. dws api --data invalid JSON (and @file bypass) -> fail-closed
    for bad_data_arg in ("'{bad-json'", "@payload.json"):
        res_bad_dws = _run_guard_cli(
            {
                "command": f"dws api POST /v1.0/robot/oToMessages/batchSend --data {bad_data_arg}",
                "identity": {"wecom_id": "wob_user_0001"},
            },
            config_path=good_cfg,
        )
        assert res_bad_dws["ok"] is False, bad_data_arg
        assert "非合法 JSON" in str(res_bad_dws["reason"])

    # 4. cfgCache key includes file path + mtimeMs (same mtime, different file path)
    cfg_a = tmp_path / "cfg-a.json"
    cfg_b = tmp_path / "cfg-b.json"
    cfg_a.write_text(json.dumps({"protected_ops": ["alpha"], "hard_limits": {}}), encoding="utf-8")
    cfg_b.write_text(json.dumps({"protected_ops": ["beta"], "hard_limits": {}}), encoding="utf-8")
    os.utime(cfg_a, (1700000000, 1700000000))
    os.utime(cfg_b, (1700000000, 1700000000))
    cache_script = (
        f"import {{ loadConfig }} from {json.dumps(GUARD_SCRIPT.as_uri())};"
        f"const a = loadConfig({json.dumps(str(cfg_a))});"
        f"const b = loadConfig({json.dumps(str(cfg_b))});"
        "console.log(JSON.stringify({ a: a.protected_ops, b: b.protected_ops }));"
    )
    proc_cache = _run_node(["--input-type=module", "-e", cache_script])
    assert proc_cache.returncode == 0, proc_cache.stderr
    cache_out = json.loads(proc_cache.stdout)
    assert cache_out == {"a": ["alpha"], "b": ["beta"]}


def test_engram_lib_home_override_and_neutral_follow_hint(tmp_path: Path) -> None:
    fake_home = tmp_path / "engram-home"
    script = (
        f"import {{ HERE, MAP_FILE, DEPTS_FILE, FOLLOW_HINT }} from {json.dumps(ENGRAM_LIB.as_uri())};"
        "console.log(JSON.stringify({ HERE, MAP_FILE, DEPTS_FILE, FOLLOW_HINT }));"
    )
    proc = _run_node(
        ["--input-type=module", "-e", script],
        env={"ENGRAM_ERP_HOME": str(fake_home)},
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["HERE"] == str(fake_home)
    assert data["MAP_FILE"].startswith(str(fake_home))
    assert data["DEPTS_FILE"].startswith(str(fake_home))
    assert "D:\\work\\sksoft-erp" not in data["FOLLOW_HINT"]
    assert "follow <slug>" in data["FOLLOW_HINT"]


def test_shell_guard_fail_closed_and_runtime(tmp_path: Path) -> None:
    src = SHELL_GUARD_TS.read_text(encoding="utf-8")
    assert not re.search(r"if\s*\(\s*!existsSync\s*\(\s*GUARD_SCRIPT\s*\)\s*\)\s*return\s*[\"'][\"']", src)

    # Stub @earendil-works/pi-coding-agent and map ./_task_context -> extensions/_task_context.ts via ESM loader.
    task_ctx_url = TASK_CONTEXT_TS.as_uri()
    loader_src = (
        "export async function resolve(specifier, context, nextResolve) {"
        "  if (specifier === '@earendil-works/pi-coding-agent') {"
        "    return { url: 'data:text/javascript,' + encodeURIComponent("
        "      'export function isToolCallEventType(name, ev) { return ev?.toolName === name; }'"
        "    ), shortCircuit: true };"
        "  }"
        "  if (specifier === './_task_context') {"
        f"    return {{ url: {json.dumps(task_ctx_url)}, shortCircuit: true }};"
        "  }"
        "  return nextResolve(specifier, context);"
        "}"
    )
    loader_file = tmp_path / "loader.mjs"
    loader_file.write_text(loader_src, encoding="utf-8")

    missing_guard = tmp_path / "missing-guard.mjs"
    driver = (
        "import { register } from 'node:module';"
        f"register({json.dumps(loader_file.as_uri())});"
        f"const mod = await import({json.dumps(SHELL_GUARD_TS.as_uri())});"
        "const handlers = {};"
        "mod.default({ on(ev, fn) { handlers[ev] = fn; } });"
        "const input = { command: 'echo hi' };"
        "const res = await handlers.tool_call({ toolName: 'bash', input });"
        "console.log(JSON.stringify({ res, timeout: input.timeout }));"
    )

    # 1. Missing guard script -> fail-closed (blocked with non-empty reason).
    proc_missing = _run_node(
        ["--experimental-strip-types", "--input-type=module", "-e", driver],
        env={"DWS_AGENT_GUARD": str(missing_guard)},
    )
    assert proc_missing.returncode == 0, proc_missing.stderr
    out_missing = json.loads(proc_missing.stdout)
    assert out_missing["res"]["block"] is True
    assert out_missing["res"]["reason"]

    # 2. Valid guard script -> harmless command allowed with default timeout set.
    proc_ok = _run_node(
        ["--experimental-strip-types", "--input-type=module", "-e", driver],
        env={"DWS_AGENT_GUARD": str(GUARD_SCRIPT), "ERP_AGENT_CONFIG": str(tmp_path / "no-cfg.json")},
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    out_ok = json.loads(proc_ok.stdout)
    assert out_ok.get("res") is None
    assert out_ok["timeout"] == 180

    # 3. Valid guard script -> forbidden command blocked for non-admin context.
    ctx_file = tmp_path / "ctx.json"
    ctx_file.write_text("\ufeff" + json.dumps({"contact_id": "wob_user_0001"}), encoding="utf-8")
    driver_block = driver.replace("command: 'echo hi'", "command: 'erp.ps1 list'")
    proc_blk = _run_node(
        ["--experimental-strip-types", "--input-type=module", "-e", driver_block],
        env={
            "DWS_AGENT_GUARD": str(GUARD_SCRIPT),
            "DWS_TASK_CONTEXT_FILE": str(ctx_file),
            "ERP_AGENT_CONFIG": str(tmp_path / "no-cfg.json"),
        },
    )
    assert proc_blk.returncode == 0, proc_blk.stderr
    out_blk = json.loads(proc_blk.stdout)
    assert out_blk["res"]["block"] is True
    assert "erp.ps1" in out_blk["res"]["reason"]


def test_task_context_bom_missing_and_prefixes(tmp_path: Path) -> None:
    ctx_prefixed = tmp_path / "prefixed.json"
    ctx_prefixed.write_text(
        "\ufeff"
        + json.dumps(
            {
                "contact_id": "wecom:wob_12345678",
                "conversation_id": "cid_abc",
                "chat_type": "GROUP",
            }
        ),
        encoding="utf-8",
    )
    ctx_bare = tmp_path / "bare.json"
    ctx_bare.write_text(
        json.dumps({"contact_id": "123456789", "channel": "DWS", "chat_type": "dm"}),
        encoding="utf-8",
    )
    missing_file = tmp_path / "nope.json"

    script = (
        f"import {{ parseTaskContext, readTaskContext }} from {json.dumps(TASK_CONTEXT_TS.as_uri())};"
        "const cases = {};"
        "cases.bomInvalid = parseTaskContext('\\uFEFF{bad');\n"
        "cases.array = parseTaskContext('[1,2]');\n"
        "cases.prefixedRaw = parseTaskContext('\\uFEFF' + JSON.stringify({ contact_id: 'dws:112233', conversation_id: 'c1', chat_type: 'Single' }));\n"
        f"process.env.DWS_TASK_CONTEXT_FILE = {json.dumps(str(ctx_prefixed))};\n"
        "delete process.env.DWS_TASK_CONTEXT;\n"
        "cases.filePrefixed = readTaskContext();\n"
        f"process.env.DWS_TASK_CONTEXT_FILE = {json.dumps(str(ctx_bare))};\n"
        "cases.fileBare = readTaskContext();\n"
        f"process.env.DWS_TASK_CONTEXT_FILE = {json.dumps(str(missing_file))};\n"
        "process.env.DWS_TASK_CONTEXT = '\\uFEFF' + JSON.stringify({ contact_id: 'wob_env_only' });\n"
        "cases.fallbackEnv = readTaskContext();\n"
        "delete process.env.DWS_TASK_CONTEXT;\n"
        "cases.missingAll = readTaskContext();\n"
        "console.log(JSON.stringify(cases));"
    )
    proc = _run_node(["--experimental-strip-types", "--input-type=module", "-e", script])
    assert proc.returncode == 0, proc.stderr
    cases = json.loads(proc.stdout)

    assert cases["bomInvalid"]["raw"] is None
    assert cases["bomInvalid"]["rawContactId"] == ""
    assert cases["array"]["raw"] is None

    assert cases["prefixedRaw"]["rawContactId"] == "dws:112233"
    assert cases["prefixedRaw"]["bareContactId"] == "112233"
    assert cases["prefixedRaw"]["channel"] == "dws"
    assert cases["prefixedRaw"]["conversationId"] == "c1"
    assert cases["prefixedRaw"]["chatType"] == "single"

    assert cases["filePrefixed"]["rawContactId"] == "wecom:wob_12345678"
    assert cases["filePrefixed"]["bareContactId"] == "wob_12345678"
    assert cases["filePrefixed"]["channel"] == "wecom"
    assert cases["filePrefixed"]["conversationId"] == "cid_abc"
    assert cases["filePrefixed"]["chatType"] == "group"

    assert cases["fileBare"]["rawContactId"] == "123456789"
    assert cases["fileBare"]["bareContactId"] == "123456789"
    assert cases["fileBare"]["channel"] == "dws"
    assert cases["fileBare"]["chatType"] == "dm"

    assert cases["fallbackEnv"]["rawContactId"] == "wob_env_only"
    assert cases["fallbackEnv"]["bareContactId"] == "wob_env_only"

    assert cases["missingAll"]["raw"] is None
    assert cases["missingAll"]["rawContactId"] == ""


def test_agent_features_removed_dead_query_erp_pipe() -> None:
    src = AGENT_FEATURES_TS.read_text(encoding="utf-8")
    assert "queryErpPipe" not in src


def test_shell_guard_and_deliver_file_permissions_ssot_and_fallback(tmp_path: Path) -> None:
    perm_file = tmp_path / "permissions.json"
    map_file = tmp_path / "erp-wecom-map.json"
    perm_file.write_text(
        json.dumps(
            {
                "identities": {
                    "ALICE": {"ids": ["dws:100001", "wecom:wob_alice"], "name": "AliceName", "accounts": {"erp": {"newnuvo": "perm_bh"}}},
                    "NAMED_ONLY": {"ids": ["dws:100002"], "name": "OnlyName", "accounts": {}},
                    "REVOKED": {"ids": ["dws:100003"], "accounts": {"erp": None}},
                    "ASK": {"ids": ["dws:100004"], "accounts": {"erp": "ask"}},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    map_file.write_text(
        json.dumps(
            {
                "by_wecom_id": {
                    "dws:100001": {"bh": "stale_map_bh"},
                    "dws:100003": {"bh": "revoked_map_bh"},
                    "dws:200001": {"bh": "map_fallback_bh"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 1) shell_guard.ts sessionIdentity() via echo guard script
    echo_guard = tmp_path / "echo-guard.mjs"
    echo_guard.write_text(
        "import { readFileSync } from 'node:fs';\n"
        "const payload = JSON.parse(readFileSync(0, 'utf8'));\n"
        "console.log(JSON.stringify({ ok: false, reason: JSON.stringify(payload.identity) }));\n",
        encoding="utf-8",
    )
    task_ctx_url = TASK_CONTEXT_TS.as_uri()
    sg_loader = tmp_path / "sg-loader.mjs"
    sg_loader.write_text(
        "export async function resolve(specifier, context, nextResolve) {"
        "  if (specifier === '@earendil-works/pi-coding-agent') {"
        "    return { url: 'data:text/javascript,' + encodeURIComponent("
        "      'export function isToolCallEventType(name, ev) { return ev?.toolName === name; }'"
        "    ), shortCircuit: true };"
        "  }"
        "  if (specifier === './_task_context') {"
        f"    return {{ url: {json.dumps(task_ctx_url)}, shortCircuit: true }};"
        "  }"
        "  return nextResolve(specifier, context);"
        "}",
        encoding="utf-8",
    )
    sg_driver = (
        "import { register } from 'node:module';"
        f"register({json.dumps(sg_loader.as_uri())});"
        f"const mod = await import({json.dumps(SHELL_GUARD_TS.as_uri())});"
        "const handlers = {};"
        "mod.default({ on(ev, fn) { handlers[ev] = fn; } });"
        "const res = await handlers.tool_call({ toolName: 'bash', input: { command: 'echo ok' } });"
        "console.log(JSON.stringify(res));"
    )

    def _run_sg(cid: str, extra_env: dict[str, str] | None = None) -> dict[str, object]:
        env = {
            "DWS_AGENT_GUARD": str(echo_guard),
            "DWS_ERP_WECOM_MAP": str(map_file),
            "DWS_TASK_CONTEXT": json.dumps({"contact_id": cid}),
            "DWS_PERMISSIONS_FILE": str(perm_file),
        }
        if extra_env:
            env.update(extra_env)
        proc = _run_node(["--experimental-strip-types", "--input-type=module", "-e", sg_driver], env=env)
        assert proc.returncode == 0, proc.stderr
        reason = json.loads(proc.stdout)["reason"].removeprefix("已拦下，没有执行：")
        return json.loads(reason)

    assert _run_sg("dws:100001")["bh"] == "perm_bh"
    assert _run_sg("wecom:100001")["bh"] == ""
    assert _run_sg("dws:100003")["bh"] == ""
    assert _run_sg("dws:100004")["bh"] == ""
    assert _run_sg("dws:200001")["bh"] == "map_fallback_bh"
    assert _run_sg("dws:100001", {"NUVO_PERMISSIONS_FILE": ""})["bh"] == "stale_map_bh"

    # P1-4: Corrupt / invalid-schema / empty permissions.json MUST fail closed (never resurrect legacy map)
    bad_json = tmp_path / "corrupt-permissions.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    bad_schema = tmp_path / "bad-schema-permissions.json"
    bad_schema.write_text(json.dumps({"identities": []}), encoding="utf-8")
    empty_perm = tmp_path / "empty-permissions.json"
    empty_perm.write_text("", encoding="utf-8")
    for bad_perm in (bad_json, bad_schema, empty_perm):
        assert _run_sg("dws:200001", {"DWS_PERMISSIONS_FILE": str(bad_perm)})["bh"] == ""
        assert _run_sg("dws:100001", {"DWS_PERMISSIONS_FILE": str(bad_perm)})["bh"] == ""

    # 2) deliver_file_tool.ts operatorLabel() via echo deliver script
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    sample_file = export_dir / "demo.txt"
    sample_file.write_text("ok", encoding="utf-8")
    echo_deliver = tmp_path / "echo-deliver.mjs"
    echo_deliver.write_text(
        "const args = process.argv.slice(2);\n"
        "const idx = args.indexOf('--label');\n"
        "console.log(JSON.stringify({ mode: 'pushed', message: idx >= 0 ? args[idx + 1] : '' }));\n",
        encoding="utf-8",
    )
    deliver_ts = REPO_ROOT / "extensions" / "deliver_file_tool.ts"
    dl_loader = tmp_path / "dl-loader.mjs"
    dl_loader.write_text(
        "export async function resolve(specifier, context, nextResolve) {"
        "  if (specifier === '@earendil-works/pi-ai') {"
        "    return { url: 'data:text/javascript,' + encodeURIComponent("
        "      'export const Type = { Object: () => ({}), String: () => ({}), Optional: (x) => x, Union: () => ({}), Literal: () => ({}) };'"
        "    ), shortCircuit: true };"
        "  }"
        "  if (specifier === '@earendil-works/pi-coding-agent') {"
        "    return { url: 'data:text/javascript,' + encodeURIComponent("
        "      'export function defineTool(t) { return t; }'"
        "    ), shortCircuit: true };"
        "  }"
        "  if (specifier === './_task_context') {"
        f"    return {{ url: {json.dumps(task_ctx_url)}, shortCircuit: true }};"
        "  }"
        "  return nextResolve(specifier, context);"
        "}",
        encoding="utf-8",
    )
    dl_driver = (
        "import { register } from 'node:module';"
        f"register({json.dumps(dl_loader.as_uri())});"
        f"const mod = await import({json.dumps(deliver_ts.as_uri())});"
        "let tool = null;"
        "mod.default({ registerTool(t) { tool = t; } });"
        f"const res = await tool.execute('tc1', {{ path: {json.dumps(str(sample_file))} }});"
        "console.log(JSON.stringify(res));"
    )

    def _run_dl(cid: str, extra_env: dict[str, str] | None = None) -> str:
        env = {
            "DWS_EXPORT_DELIVER_SCRIPT": str(echo_deliver),
            "DWS_ERP_EXPORT_DIR": str(export_dir),
            "DWS_ERP_WECOM_MAP": str(map_file),
            "DWS_PERMISSIONS_FILE": str(perm_file),
            "DWS_TASK_CONTEXT": json.dumps({"contact_id": cid}),
        }
        if extra_env:
            env.update(extra_env)
        proc = _run_node(
            ["--experimental-strip-types", "--input-type=module", "-e", dl_driver],
            env=env,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)["content"][0]["text"]

    assert _run_dl("dws:100001") == "[pushed] perm_bh"
    assert _run_dl("wecom:100001") == "[pushed] wecom:100001"
    assert _run_dl("dws:100002") == "[pushed] OnlyName"
    assert _run_dl("dws:200001") == "[pushed] map_fallback_bh"
    assert _run_dl("dws:999999") == "[pushed] dws:999999"
    for bad_perm in (bad_json, bad_schema, empty_perm):
        assert _run_dl("dws:200001", {"DWS_PERMISSIONS_FILE": str(bad_perm)}) == "[pushed] dws:200001"


def test_engram_erp_lib_attaches_x_admin_token_on_admin_paths(tmp_path: Path) -> None:
    lib_mjs = REPO_ROOT / "services" / "sksoft_erp" / "engram-erp-lib.mjs"
    home_dir = tmp_path / "engram_home"
    home_dir.mkdir()
    (home_dir / "engram.toml").write_text('[perm]\nadmin_token = "base_tok"\n', encoding="utf-8")
    (home_dir / "engram.local.toml").write_text('[perm]\nadmin_token = "local_tok"\n', encoding="utf-8")

    driver = (
        f"const mod = await import({json.dumps(lib_mjs.as_uri())});"
        "const calls = [];"
        "globalThis.fetch = async (url, opts) => {"
        "  calls.push({ url, headers: opts?.headers || {} });"
        "  return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) };"
        "};"
        "await mod.api('POST', '/admin/principals', { id: 'u:test' });"
        "await mod.api('POST', '/admin/lifecycle', { action: 'retire' });"
        "await mod.api('GET', '/search?q=bom');"
        "console.log(JSON.stringify(calls));"
    )

    # 1. local.toml overrides engram.toml when env var is unset
    proc_local = _run_node(["--input-type=module", "-e", driver], env={"ENGRAM_ERP_HOME": str(home_dir)})
    assert proc_local.returncode == 0, proc_local.stderr
    calls_local = json.loads(proc_local.stdout)
    assert calls_local[0]["headers"].get("X-Admin-Token") == "local_tok"
    assert calls_local[1]["headers"].get("X-Admin-Token") == "local_tok"
    assert "X-Admin-Token" not in calls_local[2]["headers"]

    # 2. ENG_PERM_ADMIN_TOKEN takes top priority
    proc_env = _run_node(
        ["--input-type=module", "-e", driver],
        env={"ENGRAM_ERP_HOME": str(home_dir), "ENG_PERM_ADMIN_TOKEN": "env_tok"},
    )
    assert proc_env.returncode == 0, proc_env.stderr
    calls_env = json.loads(proc_env.stdout)
    assert calls_env[0]["headers"].get("X-Admin-Token") == "env_tok"
    assert "X-Admin-Token" not in calls_env[2]["headers"]

    # 3. Falls back to engram.toml when engram.local.toml is absent
    (home_dir / "engram.local.toml").unlink()
    proc_base = _run_node(["--input-type=module", "-e", driver], env={"ENGRAM_ERP_HOME": str(home_dir)})
    assert proc_base.returncode == 0, proc_base.stderr
    calls_base = json.loads(proc_base.stdout)
    assert calls_base[0]["headers"].get("X-Admin-Token") == "base_tok"

