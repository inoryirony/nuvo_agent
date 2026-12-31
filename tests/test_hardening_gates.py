"""Empirical hardening gate tests for NuVo G1.5 structural invariants.

Every anti-duplication rule in `scripts/ops/check_repo_contracts.py` and the
monotonic Ruff ratchet in `scripts/ops/verify.py` is proven against real
historical bad-code samples inside isolated `tmp_path` trees.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tomllib
from pathlib import Path

from scripts.ops import check_repo_contracts as contracts, verify

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_primitive_gate_blocks_raw_erp_pipe_in_python_and_ps1_and_allows_docstrings(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "adapters/erp/rogue_pipe.py",
        'def read_erp() -> bytes:\n'
        '    with open(r"\\\\.\\pipe\\erp-exec", "r+b", buffering=0) as fh:\n'
        '        return fh.read(64)\n',
    )
    _write(
        tmp_path,
        "scripts/ops/rogue_probe.ps1",
        "$c = New-Object System.IO.Pipes.NamedPipeClientStream('.', 'erp-exec', 'InOut')\n",
    )
    _write(
        tmp_path,
        "adapters/erp/rogue_slash_pipe.py",
        'PIPE = "//./pipe/erp-exec"\n',
    )
    _write(
        tmp_path,
        "scripts/ops/rogue_multiline_pipe.ps1",
        "$c = New-Object System.IO.Pipes.NamedPipeClientStream(\n"
        "    '.',\n"
        "    'erp-exec',\n"
        "    'InOut'\n"
        ")\n",
    )
    # Docstring-only mention must NOT trigger false positives.
    _write(
        tmp_path,
        "adapters/erp/doc_only.py",
        'r"""Uses the ERP pipe (\\\\.\\pipe\\erp-exec) indirectly via _erp_pipe."""\n'
        'def ok() -> str:\n'
        '    r"""Talks to \\\\.\\pipe\\erp-exec through shared helper."""\n'
        '    return "ok"\n',
    )
    # Canonical primitive itself must pass.
    _write(
        tmp_path,
        "adapters/erp/_erp_pipe.py",
        'DEFAULT_ERP_PIPE_PATH = r"\\\\.\\pipe\\erp-exec"\n',
    )

    errors = contracts.check_no_duplicate_primitives(tmp_path)
    assert len(errors) == 4, errors
    for offending in (
        "adapters/erp/rogue_pipe.py",
        "adapters/erp/rogue_slash_pipe.py",
        "scripts/ops/rogue_probe.ps1",
        "scripts/ops/rogue_multiline_pipe.ps1",
    ):
        matched = [e for e in errors if offending in e]
        assert len(matched) == 1, errors
        assert "adapters/erp/_erp_pipe.py" in matched[0]
    assert all("doc_only.py" not in e for e in errors)
    assert all("_erp_pipe.py:" not in e for e in errors)


def test_primitive_gate_blocks_raw_dingtalk_http_calls(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "adapters/rogue_dt.py",
        'import urllib.request\n'
        'def fetch_tok() -> None:\n'
        '    urllib.request.urlopen("https://api.dingtalk.com/v1.0/oauth2/accessToken")\n',
    )
    _write(
        tmp_path,
        "scripts/ops/rogue_oapi.py",
        'URL = "https://oapi.dingtalk.com/topapi/v2/user/get"\n',
    )
    _write(
        tmp_path,
        "extensions/rogue_dt.ts",
        'export async function send() {\n'
        '  return fetch("https://api.dingtalk.com/v1.0/robot/groupMessages/send");\n'
        '}\n',
    )
    # Canonical helper and docstring-only mention must pass.
    _write(
        tmp_path,
        "adapters/_dingtalk.py",
        'DINGTALK_API_BASE = "https://api.dingtalk.com"\n'
        'DINGTALK_OAPI_BASE = "https://oapi.dingtalk.com"\n',
    )
    _write(
        tmp_path,
        "adapters/doc_only_dt.py",
        '"""Wraps https://api.dingtalk.com calls via adapters/_dingtalk.py."""\n',
    )

    errors = contracts.check_no_duplicate_primitives(tmp_path)
    assert len(errors) == 3, errors
    for offending in (
        "adapters/rogue_dt.py",
        "scripts/ops/rogue_oapi.py",
        "extensions/rogue_dt.ts",
    ):
        matched = [e for e in errors if offending in e]
        assert len(matched) == 1, errors
        assert "adapters/_dingtalk.py" in matched[0]


def test_primitive_gate_blocks_manual_pilot_env_reading(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "scripts/ops/rogue_env.py",
        'import json\n'
        'from pathlib import Path\n'
        'def load() -> dict:\n'
        '    return json.loads(Path(r"D:\\work\\erp-pilot\\pilot-env.json").read_text())\n',
    )
    # Decoy call `print("adapters._pilot_env")` must NOT bypass the import requirement!
    _write(
        tmp_path,
        "scripts/ops/rogue_fake_import.py",
        'import json\n'
        'from pathlib import Path\n'
        'def load() -> dict:\n'
        '    print("adapters._pilot_env")\n'
        '    return json.loads(Path("pilot-env.json").read_text())\n',
    )
    # File importing adapters._pilot_env (absolute, relative inside adapters/, or importlib.import_module) is allowed.
    _write(
        tmp_path,
        "scripts/ops/good_env.py",
        'from adapters._pilot_env import load_pilot_env\n'
        'def load() -> dict:\n'
        '    return load_pilot_env(r"D:\\work\\erp-pilot\\pilot-env.json")\n',
    )
    _write(
        tmp_path,
        "adapters/good_rel_env.py",
        'from ._pilot_env import load_pilot_env\n'
        'def load() -> dict:\n'
        '    return load_pilot_env("pilot-env.json")\n',
    )
    _write(
        tmp_path,
        "scripts/ops/good_importlib_env.py",
        'import importlib\n'
        'def load() -> dict:\n'
        '    mod = importlib.import_module("adapters._pilot_env")\n'
        '    return mod.load_pilot_env("pilot-env.json")\n',
    )
    # Docstring-only mention without code reference must pass.
    _write(
        tmp_path,
        "scripts/ops/doc_only_env.py",
        '"""Reads pilot-env.json indirectly through _oa_sync_common."""\n',
    )

    errors = contracts.check_no_duplicate_primitives(tmp_path)
    assert len(errors) == 2, errors
    for offending in (
        "scripts/ops/rogue_env.py",
        "scripts/ops/rogue_fake_import.py",
    ):
        matched = [e for e in errors if offending in e]
        assert len(matched) == 1, errors
        assert "adapters/_pilot_env.py" in matched[0]


def test_primitive_gate_blocks_raw_ts_task_context_env_zero_allowlist(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "extensions/rogue_dot.ts",
        'export function readCtx() {\n'
        '  return process.env.DWS_TASK_CONTEXT_FILE || "";\n'
        '}\n',
    )
    _write(
        tmp_path,
        "extensions/rogue_bracket.ts",
        'export function readCtx() {\n'
        '  return process.env["DWS_TASK_CONTEXT_FILE"] || "";\n'
        '}\n',
    )
    _write(
        tmp_path,
        "extensions/rogue_destruct.ts",
        'export function readCtx() {\n'
        '  const { DWS_TASK_CONTEXT_FILE } = process.env;\n'
        '  return DWS_TASK_CONTEXT_FILE;\n'
        '}\n',
    )
    _write(
        tmp_path,
        "extensions/rogue_multiline_destruct.ts",
        'export function readCtx() {\n'
        '  const {\n'
        '    DWS_TASK_CONTEXT_FILE,\n'
        '  } = process.env;\n'
        '  return DWS_TASK_CONTEXT_FILE;\n'
        '}\n',
    )
    _write(
        tmp_path,
        "extensions/rogue_alias.ts",
        'export function readCtx() {\n'
        '  const env = process.env;\n'
        '  return env["DWS_TASK_CONTEXT_FILE"];\n'
        '}\n',
    )
    _write(
        tmp_path,
        "extensions/rogue_mjs.mjs",
        'export const ctxPath = process.env.DWS_TASK_CONTEXT_FILE;\n',
    )
    # Comments mentioning DWS_TASK_CONTEXT_FILE and the canonical file itself must pass.
    _write(
        tmp_path,
        "extensions/comment_only.ts",
        '/* Reads process.env.DWS_TASK_CONTEXT_FILE via _task_context.ts */\n'
        '// Also never call process.env["DWS_TASK_CONTEXT_FILE"] directly\n'
        'export const ok = true;\n',
    )
    _write(
        tmp_path,
        "extensions/_task_context.ts",
        'export const f = process.env.DWS_TASK_CONTEXT_FILE || "";\n',
    )

    errors = contracts.check_no_duplicate_primitives(tmp_path)
    assert len(errors) == 6, errors
    for offending in (
        "extensions/rogue_dot.ts",
        "extensions/rogue_bracket.ts",
        "extensions/rogue_destruct.ts",
        "extensions/rogue_multiline_destruct.ts",
        "extensions/rogue_alias.ts",
        "extensions/rogue_mjs.mjs",
    ):
        matched = [e for e in errors if offending in e]
        assert len(matched) == 1, errors
        assert "extensions/_task_context.ts" in matched[0]


def test_primitive_gate_freezes_qms_ps1_executors(tmp_path: Path) -> None:
    # All 8 frozen legacy files are allowed.
    for rel in sorted(contracts.FROZEN_QMS_PS1_FILES):
        _write(tmp_path, rel, "# legacy frozen executor\n")
    # Any newly added QMS .ps1 (including uppercase .PS1) under adapters/qms or services/kustom_qms must fail.
    _write(tmp_path, "adapters/qms/qms_new_write_exec.ps1", "# rogue ps1\n")
    _write(tmp_path, "adapters/qms/ROGUE_UPPER.PS1", "# rogue uppercase ps1\n")
    _write(tmp_path, "services/kustom_qms/rogue_sql.ps1", "# rogue ps1\n")

    errors = contracts.check_no_duplicate_primitives(tmp_path)
    assert len(errors) == 3, errors
    for offending in (
        "adapters/qms/qms_new_write_exec.ps1",
        "adapters/qms/ROGUE_UPPER.PS1",
        "services/kustom_qms/rogue_sql.ps1",
    ):
        matched = [e for e in errors if offending in e]
        assert len(matched) == 1, errors
        assert "adapters/qms/_qms_sql.py" in matched[0]


def test_primitive_gate_skips_tests_and_srm_and_passes_real_repo(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "tests/test_dummy.py",
        'URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"\n'
        'PIPE = r"\\\\.\\pipe\\erp-exec"\n'
        'ENV = "pilot-env.json"\n',
    )
    _write(
        tmp_path,
        "services/srm/rogue.py",
        'URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"\n',
    )
    assert contracts.check_no_duplicate_primitives(tmp_path) == []
    assert contracts.check_no_duplicate_primitives(REPO_ROOT) == []


def test_verify_ruff_ratchet_blocks_new_high_risk_violations(tmp_path: Path) -> None:
    shutil.copy2(REPO_ROOT / "ruff.toml", tmp_path / "ruff.toml")
    baseline_path = _write(
        tmp_path,
        "scripts/ops/ruff_baseline.json",
        json.dumps({"version": 1, "entries": {}}),
    )
    # Historical bad-code sample hitting BLE001, S110, PGH004, TID251, TRY002, PLC0208.
    _write(
        tmp_path,
        "adapters/bad_sample.py",
        "import os\n"
        "\n"
        "def bad() -> None:\n"
        "    os.system('echo oops')\n"
        "    for item in {'a', 'b'}:\n"
        "        print(item)  # noqa\n"
        "    try:\n"
        "        raise Exception('too broad')\n"
        "    except Exception:\n"
        "        pass\n",
    )

    res = verify.run_ruff_ratchet(
        tmp_path,
        baseline_path=baseline_path,
        targets=("adapters",),
    )
    assert not res["ok"], res
    reg_codes = {r["code"] for r in res["regressions"]}
    for expected_code in ("BLE001", "S110", "PGH004", "TID251", "TRY002", "PLC0208"):
        assert expected_code in reg_codes, f"Expected {expected_code} in {reg_codes}"


def test_verify_ruff_ratchet_and_update_baseline_monotonic_shrink_only(tmp_path: Path) -> None:
    shutil.copy2(REPO_ROOT / "ruff.toml", tmp_path / "ruff.toml")
    baseline_path = _write(
        tmp_path,
        "scripts/ops/ruff_baseline.json",
        json.dumps(
            {
                "version": 1,
                "total": 2,
                "entries": {"adapters/sample.py": {"BLE001": 2}},
            }
        ),
    )

    def _make_ble_file(count: int) -> None:
        blocks = [
            f"def f{i}() -> int:\n"
            "    try:\n"
            "        return 1\n"
            "    except Exception:\n"
            "        return 0\n"
            for i in range(count)
        ]
        _write(tmp_path, "adapters/sample.py", "\n\n".join(blocks) + "\n")

    # 1. Exact baseline match (2 == 2) -> PASS.
    _make_ble_file(2)
    res_eq = verify.run_ruff_ratchet(tmp_path, baseline_path=baseline_path, targets=("adapters",))
    assert res_eq["ok"], res_eq
    assert res_eq["regressions"] == []
    assert res_eq["improved"] == []

    # 2. Regression (3 > 2) -> FAIL.
    _make_ble_file(3)
    res_reg = verify.run_ruff_ratchet(tmp_path, baseline_path=baseline_path, targets=("adapters",))
    assert not res_reg["ok"]
    assert res_reg["regressions"] == [
        {
            "file": "adapters/sample.py",
            "code": "BLE001",
            "baseline": 2,
            "current": 3,
            "delta": 1,
        }
    ]

    # 3. --update-baseline MUST REFUSE when regressed and leave baseline untouched!
    before_text = baseline_path.read_text(encoding="utf-8")
    res_refuse = verify.run_ruff_ratchet(
        tmp_path,
        baseline_path=baseline_path,
        targets=("adapters",),
        update_baseline=True,
    )
    assert not res_refuse["ok"]
    assert "shrink-only" in res_refuse["error"].lower()
    assert baseline_path.read_text(encoding="utf-8") == before_text

    # 4. Improvement (1 < 2) -> PASS and report `improved`.
    _make_ble_file(1)
    res_imp = verify.run_ruff_ratchet(tmp_path, baseline_path=baseline_path, targets=("adapters",))
    assert res_imp["ok"], res_imp
    assert res_imp["improved"] == [
        {
            "file": "adapters/sample.py",
            "code": "BLE001",
            "baseline": 2,
            "current": 1,
            "delta": -1,
        }
    ]

    # 5. --update-baseline shrinks baseline monotonically (2 -> 1).
    res_shrink = verify.run_ruff_ratchet(
        tmp_path,
        baseline_path=baseline_path,
        targets=("adapters",),
        update_baseline=True,
    )
    assert res_shrink["ok"], res_shrink
    assert res_shrink["baseline_updated"] is True
    updated = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert updated["total"] == 1
    assert updated["entries"] == {"adapters/sample.py": {"BLE001": 1}}


def test_verify_ruff_ratchet_fail_closed_on_malformed_output_and_syntax_error(
    tmp_path: Path,
) -> None:
    shutil.copy2(REPO_ROOT / "ruff.toml", tmp_path / "ruff.toml")
    baseline_path = _write(
        tmp_path,
        "scripts/ops/ruff_baseline.json",
        json.dumps({"version": 1, "entries": {}}),
    )
    _write(tmp_path, "adapters/clean.py", "X = 1\n")

    def _make_fake_ruff(name: str, body: str) -> str:
        script = tmp_path / name
        script.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return str(script)

    if os.name != "nt":
        # 1. rc=1 with empty stdout -> MUST FAIL CLOSED.
        fake_rc1_empty = _make_fake_ruff("fake_rc1_empty.py", "import sys; sys.exit(1)")
        res1 = verify.run_ruff_ratchet(
            tmp_path, baseline_path=baseline_path, targets=("adapters",), ruff_bin=fake_rc1_empty
        )
        assert not res1["ok"], res1
        assert "empty stdout" in res1["error"]

        # 2. rc=0 with empty stdout -> MUST FAIL CLOSED.
        fake_rc0_empty = _make_fake_ruff("fake_rc0_empty.py", "import sys; sys.exit(0)")
        res2 = verify.run_ruff_ratchet(
            tmp_path, baseline_path=baseline_path, targets=("adapters",), ruff_bin=fake_rc0_empty
        )
        assert not res2["ok"], res2
        assert "empty stdout" in res2["error"]

        # 3. rc=1 with empty JSON list [] -> MUST FAIL CLOSED.
        fake_rc1_zero = _make_fake_ruff(
            "fake_rc1_zero.py", "import sys; print('[]'); sys.exit(1)"
        )
        res3 = verify.run_ruff_ratchet(
            tmp_path, baseline_path=baseline_path, targets=("adapters",), ruff_bin=fake_rc1_zero
        )
        assert not res3["ok"], res3
        assert "0 JSON diagnostics" in res3["error"]

        # 4. rc=2 (config/runtime error) -> MUST FAIL CLOSED.
        fake_rc2 = _make_fake_ruff(
            "fake_rc2.py", "import sys; sys.stderr.write('bad config\\n'); sys.exit(2)"
        )
        res4 = verify.run_ruff_ratchet(
            tmp_path, baseline_path=baseline_path, targets=("adapters",), ruff_bin=fake_rc2
        )
        assert not res4["ok"], res4
        assert "rc=2" in res4["error"]

        # 5. Invalid JSON -> MUST FAIL CLOSED.
        fake_bad_json = _make_fake_ruff(
            "fake_bad_json.py", "import sys; print('{not-json'); sys.exit(0)"
        )
        res5 = verify.run_ruff_ratchet(
            tmp_path, baseline_path=baseline_path, targets=("adapters",), ruff_bin=fake_bad_json
        )
        assert not res5["ok"], res5

    # 6. Real ruff against a Python syntax error file -> MUST FAIL CLOSED.
    _write(tmp_path, "adapters/broken_syntax.py", "def broken(:\n    pass\n")
    res_syn = verify.run_ruff_ratchet(
        tmp_path, baseline_path=baseline_path, targets=("adapters",)
    )
    assert not res_syn["ok"], res_syn


def test_hardening_artifacts_and_config_sanity() -> None:
    ruff_cfg = tomllib.loads((REPO_ROOT / "ruff.toml").read_text(encoding="utf-8"))
    assert "services/srm" in ruff_cfg["extend-exclude"]
    selected = set(ruff_cfg["lint"]["select"])
    assert len(selected) == 37
    for required in (
        "BLE001",
        "PGH003",
        "PGH004",
        "PT011",
        "PT023",
        "PLC0208",
        "PLC0414",
        "TRY002",
        "TRY004",
        "S110",
        "S112",
        "TID251",
    ):
        assert required in selected

    assert "extensions" in verify.DEFAULT_RUFF_TARGETS
    baseline_doc = json.loads(
        (REPO_ROOT / "scripts" / "ops" / "ruff_baseline.json").read_text(encoding="utf-8")
    )
    assert "extensions" in baseline_doc["targets"]
    assert "extensions/track_a_daemon.py" in baseline_doc["entries"]

    hook = REPO_ROOT / ".githooks" / "pre-push"
    assert hook.is_file()
    hook_text = hook.read_text(encoding="utf-8")
    assert "scripts/ops/verify.py" in hook_text
    assert "--mode fast" in hook_text
    if os.name != "nt":
        assert bool(hook.stat().st_mode & stat.S_IXUSR), ".githooks/pre-push must be executable"

    ci_yml = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_yml.is_file()
    ci_text = ci_yml.read_text(encoding="utf-8")
    assert "contents: read" in ci_text
    assert "working-directory: nuvo_agent" in ci_text
    assert "path: nuvo_agent" in ci_text
    assert "path: pulsar" in ci_text
    assert "uv sync --frozen" in ci_text
    assert "uv run --no-sync python scripts/ops/verify.py --mode fast" in ci_text
    assert "services/srm" in ci_text
