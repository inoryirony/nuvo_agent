"""Unit tests for `adapters._pilot_env`, `scripts.ops._oa_sync_common`, and refactored callers."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from adapters import _pilot_env as pilot_env
from adapters._two_phase import AdapterError
from scripts import ops_briefing_shadow
from scripts.ops import (
    _oa_sync_common as sync_common,
    push_arrival_diff_daily,
    sync_access_approvals,
    sync_oa_template_approvals,
)


def test_load_pilot_env_missing_bom_bad_json_and_expand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = tmp_path / "missing.json"
    assert pilot_env.load_pilot_env(None) == {}
    assert pilot_env.load_pilot_env("") == {}
    assert pilot_env.load_pilot_env(missing, default={"k": "v"}) == {"k": "v"}
    with pytest.raises(FileNotFoundError):
        pilot_env.load_pilot_env(missing, missing_ok=False)
    with pytest.raises(FileNotFoundError):
        pilot_env.load_pilot_env("   ", missing_ok=False)

    # Caller default dict is not aliased/mutated
    fallback = {"a": 1}
    loaded_fb = pilot_env.load_pilot_env(missing, default=fallback)
    loaded_fb["a"] = 2
    assert fallback["a"] == 1

    # UTF-8 BOM + ${VAR} expansion
    monkeypatch.setenv("TEST_PILOT_SECRET", "s3cr3t-val")
    bom_file = tmp_path / "pilot-env.json"
    bom_file.write_bytes(
        json.dumps(
            {
                "DWS_CLIENT_ID": "cid-bom",
                "DWS_CLIENT_SECRET": "${TEST_PILOT_SECRET}",
                "NESTED_PREFIX": "pre-${TEST_PILOT_SECRET}-post",
                "COUNT": 3,
            }
        ).encode("utf-8-sig")
    )
    raw = pilot_env.load_pilot_env(bom_file)
    assert raw["DWS_CLIENT_ID"] == "cid-bom"
    assert raw["DWS_CLIENT_SECRET"] == "${TEST_PILOT_SECRET}"
    assert raw["COUNT"] == 3

    expanded = pilot_env.load_pilot_env(bom_file, expand_env=True)
    assert expanded["DWS_CLIENT_SECRET"] == "s3cr3t-val"
    assert expanded["NESTED_PREFIX"] == "pre-s3cr3t-val-post"
    assert expanded["COUNT"] == 3

    # Bad JSON
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not-json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        pilot_env.load_pilot_env(bad_file)
    assert pilot_env.load_pilot_env(bad_file, default={"fb": True}, ignore_errors=True) == {"fb": True}

    # Invalid UTF-8 bytes
    bad_utf8 = tmp_path / "bad-utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\x80")
    with pytest.raises(UnicodeDecodeError):
        pilot_env.load_pilot_env(bad_utf8)
    assert pilot_env.load_pilot_env(bad_utf8, default={"fb": "utf8"}, ignore_errors=True) == {"fb": "utf8"}

    # Non-dict root
    list_file = tmp_path / "list.json"
    list_file.write_text("[1, 2, 3]", encoding="utf-8")
    assert pilot_env.load_pilot_env(list_file) == {}
    with pytest.raises(ValueError, match="JSON object"):
        pilot_env.load_pilot_env(list_file, strict_root=True)
    assert pilot_env.load_pilot_env(list_file, strict_root=True, ignore_errors=True) == {}


def test_apply_pilot_env_respects_existing_and_explicit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PILOT_BASE_DIR", "/opt/nuvo")
    env_file = tmp_path / "pilot-env.json"
    env_file.write_bytes(
        json.dumps(
            {
                "KEEP_EXISTING": "from-file",
                "FILL_ME": "  ${PILOT_BASE_DIR}/bin  ",
                "BLANK_VAL": "   ",
                "UNLISTED_KEY": "should-ignore",
            }
        ).encode("utf-8-sig")
    )
    target: dict[str, str] = {"KEEP_EXISTING": "from-env"}
    pilot_env.apply_pilot_env(env_file, ("KEEP_EXISTING", "FILL_ME", "BLANK_VAL"), environ=target)
    assert target == {
        "KEEP_EXISTING": "from-env",
        "FILL_ME": "/opt/nuvo/bin",
    }

    with pytest.raises(FileNotFoundError):
        pilot_env.apply_pilot_env(tmp_path / "nope.json", ("FILL_ME",), explicit=True, environ={})

    list_file = tmp_path / "list.json"
    list_file.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        pilot_env.apply_pilot_env(list_file, ("FILL_ME",), explicit=True, environ={})


def test_oa_sync_common_runner_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing"
    rep_err = sync_common.run_oa_sync(
        missing,
        id_key="item_id",
        applied_key="done",
        applied_actions=("applied", "wiki_synced"),
        missing_msg="missing dir",
        iter_records=lambda _d: [],
        is_actionable=lambda _r, _n: True,
        sync_one=lambda _d, _i, _n, _dr: {},
    )
    assert rep_err["ok"] is False
    assert rep_err["done"] == []
    assert rep_err["errors"] == [{"item_id": "", "error": "STATE_DIR_MISSING: missing dir"}]

    rep_warn = sync_common.run_oa_sync(
        missing,
        id_key="item_id",
        applied_key="done",
        applied_actions=("applied",),
        missing_msg="missing dir",
        iter_records=lambda _d: [],
        is_actionable=lambda _r, _n: True,
        sync_one=lambda _d, _i, _n, _dr: {},
        allow_missing=True,
    )
    assert rep_warn["ok"] is True and rep_warn["warning"] == "missing dir"

    state_dir = tmp_path / "state"
    state_dir.mkdir()

    def _raise_iter(_d: Path) -> list[dict[str, Any]]:
        raise AdapterError("STATE_CORRUPT", "broken file")

    rep_iter_err = sync_common.run_oa_sync(
        state_dir,
        id_key="item_id",
        applied_key="done",
        applied_actions=("applied",),
        missing_msg="missing",
        iter_records=_raise_iter,
        is_actionable=lambda _r, _n: True,
        sync_one=lambda _d, _i, _n, _dr: {},
        catch_iter_adapter_error=True,
    )
    assert rep_iter_err["ok"] is False
    assert "STATE_CORRUPT" in rep_iter_err["errors"][0]["error"]

    records = [
        {"item_id": "ok-1", "active": True},
        {"item_id": "rej-1", "active": True},
        {"item_id": "can-1", "active": True},
        {"item_id": "err-1", "active": True},
        {"item_id": "exc-1", "active": True},
        {"item_id": "skip-1", "active": False},
    ]
    outcomes: dict[str, dict[str, Any]] = {
        "ok-1": {"action": "wiki_synced", "notified": True},
        "rej-1": {"action": "rejected", "notify_error": "dm failed"},
        "can-1": {"action": "canceled"},
        "err-1": {"action": "error", "error": "boom"},
    }

    def _sync_one(_d: Path, item_id: str, _notify: bool, _dry: bool) -> dict[str, Any]:
        if item_id == "exc-1":
            raise AdapterError("SYNC_FAIL", "adapter broke")
        return outcomes[item_id]

    rep = sync_common.run_oa_sync(
        state_dir,
        id_key="item_id",
        applied_key="done",
        applied_actions=("applied", "wiki_synced"),
        missing_msg="missing",
        iter_records=lambda _d: records,
        is_actionable=lambda r, _n: bool(r.get("active")),
        sync_one=_sync_one,
    )
    assert rep["ok"] is False
    assert rep["checked"] == 5
    assert rep["done"] == ["ok-1"]
    assert rep["rejected"] == ["rej-1"]
    assert rep["canceled"] == ["can-1"]
    assert rep["notified"] == ["ok-1"]
    assert len(rep["errors"]) == 3

    loaded_envs: list[tuple[Path, bool]] = []
    parser = sync_common.build_sync_parser(
        description="demo",
        state_dir_help="sd",
        allow_missing_help="am",
        dry_run_help="dr",
    )
    rc = sync_common.run_sync_cli(
        ["--state-dir", str(state_dir), "--env-file", str(tmp_path / "e.json"), "--dry-run", "--no-notify", "--json"],
        parser=parser,
        load_env=lambda p, explicit=False: loaded_envs.append((p, explicit)),
        run_fn=lambda sd, dry_run, notify, allow_missing: {
            "ok": True,
            "state_dir": str(sd),
            "dry_run": dry_run,
            "notify": notify,
            "allow_missing": allow_missing,
        },
        default_env_file=tmp_path / "nonexistent-default.json",
    )
    assert rc == 0
    assert loaded_envs == [(tmp_path / "e.json", True)]
    parsed = json.loads(capsys.readouterr().out)
    assert parsed == {
        "ok": True,
        "state_dir": str(state_dir),
        "dry_run": True,
        "notify": False,
        "allow_missing": False,
    }


def test_twin_oa_sync_exports_and_cli_compat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    expected_flags = {"--state-dir", "--env-file", "--allow-missing", "--dry-run", "--no-notify", "--json"}
    for mod in (sync_access_approvals, sync_oa_template_approvals):
        assert isinstance(mod._DEFAULT_ENV_FILE, Path)
        assert isinstance(mod._PILOT_ENV_KEYS, tuple) and mod._PILOT_ENV_KEYS
        assert callable(mod.load_env_file)
        assert callable(mod.run_sync)
        assert callable(mod.build_parser)
        assert callable(mod.main)
        parser = mod.build_parser()
        opt_strings = {opt for action in parser._actions for opt in action.option_strings}
        assert expected_flags.issubset(opt_strings)

    env_file = tmp_path / "pilot-env.json"
    monkeypatch.setenv("OA_SYNC_HOST", "https://example.invalid")
    monkeypatch.delenv("DWS_PROFILE", raising=False)
    monkeypatch.delenv("NUVO_OA_APPROVAL_PROCESS_CODE", raising=False)
    env_file.write_bytes(
        json.dumps(
            {
                "DWS_PROFILE": "prof-${OA_SYNC_HOST}",
                "NUVO_OA_APPROVAL_PROCESS_CODE": "PROC-123",
            }
        ).encode("utf-8-sig")
    )

    rc_acc = sync_access_approvals.main(
        ["--state-dir", str(tmp_path / "no-acc"), "--env-file", str(env_file), "--allow-missing", "--json"]
    )
    assert rc_acc == 0
    out_acc = json.loads(capsys.readouterr().out)
    assert out_acc["ok"] is True and "applied" in out_acc
    assert sys.modules[sync_access_approvals.__name__]._DEFAULT_ENV_FILE == pilot_env.DEFAULT_PILOT_ENV_PATH

    rc_tpl = sync_oa_template_approvals.main(
        ["--state-dir", str(tmp_path / "no-tpl"), "--env-file", str(env_file), "--allow-missing", "--json"]
    )
    assert rc_tpl == 0
    out_tpl = json.loads(capsys.readouterr().out)
    assert out_tpl["ok"] is True and "promoted" in out_tpl


def test_refactored_pilot_env_callers_bom_and_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bom_env = tmp_path / "pilot-env.json"
    bom_env.write_bytes(
        json.dumps(
            {
                "DWS_CLIENT_ID": "file-cid",
                "DWS_CLIENT_SECRET": "file-sec",
                "PULSAR_GATEWAY_SIGNING_KEY": "file-key",
            }
        ).encode("utf-8-sig")
    )

    monkeypatch.delenv("DWS_CLIENT_ID", raising=False)
    monkeypatch.delenv("DWS_CLIENT_SECRET", raising=False)
    assert push_arrival_diff_daily._load_robot_creds(str(bom_env)) == ("file-cid", "file-sec")

    monkeypatch.setenv("DWS_CLIENT_ID", "env-cid")
    assert push_arrival_diff_daily._load_robot_creds(str(bom_env)) == ("env-cid", "file-sec")

    monkeypatch.setenv("DWS_CLIENT_SECRET", "env-sec")
    assert push_arrival_diff_daily._load_robot_creds(str(tmp_path / "bad-not-read.json")) == ("env-cid", "env-sec")

    monkeypatch.delenv("PULSAR_GATEWAY_SIGNING_KEY", raising=False)
    assert ops_briefing_shadow._read_signing_key("PULSAR_GATEWAY_SIGNING_KEY", bom_env) == "file-key"
    monkeypatch.setenv("PULSAR_GATEWAY_SIGNING_KEY", "env-key")
    assert ops_briefing_shadow._read_signing_key("PULSAR_GATEWAY_SIGNING_KEY", bom_env) == "env-key"
