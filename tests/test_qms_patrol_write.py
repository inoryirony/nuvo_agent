"""Unit tests for QMS 生产现场巡检记录 adapter (`adapters/qms/qms_patrol_write.py`)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import pytest

from adapters.qms import qms_patrol_write as mod


@pytest.fixture(autouse=True)
def _test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-patrol-secret-key-2026")
    monkeypatch.setenv("NUVO_QMS_PATROL_REPLAY_DB", str(tmp_path / "patrol_replay.sqlite3"))
    monkeypatch.setenv("NUVO_QMS_ALLOWED_PATROL_DIRS", str(tmp_path))
    monkeypatch.setenv("NUVO_QMS_PATROL_DIR", str(tmp_path / "share"))


def _zhy_caller(chat_type: str = "direct") -> dict[str, Any]:
    return {
        "principal": "ZHY",
        "contact_id": "dws:076151525524150210",
        "account": "ZHY",
        "accounts": {"qms": "ZHY"},
        "display_name": "庄海燕",
        "chat_type": chat_type,
    }


def test_describe_tools_contract_with_locks_and_dry_run_when() -> None:
    desc = mod.describe_tools()
    tools = {t["name"]: t for t in desc["tools"]}
    assert set(tools.keys()) == {"qms_patrol_lookup", "qms_patrol_create", "qms_patrol_update_models"}
    assert tools["qms_patrol_lookup"]["lock"] == "qms_read"
    assert tools["qms_patrol_create"]["lock"] == "qms_patrol_write"
    assert tools["qms_patrol_create"]["dry_run_when"] == {"commit": False}
    assert tools["qms_patrol_update_models"]["lock"] == "qms_patrol_write"
    assert tools["qms_patrol_update_models"]["dry_run_when"] == {"commit": False}
    for name in tools:
        assert not name.startswith("mcp__")


def test_ps1_static_invariants() -> None:
    ps_path = Path(mod.__file__).resolve().with_name("qms_patrol_exec.ps1")
    raw = ps_path.read_bytes()
    # 1. Exact single UTF-8 BOM for PowerShell 5.1 Chinese literals
    assert raw.startswith(b"\xef\xbb\xbf")
    assert not raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    # 2. Raw UTF-8 streams + shared _qms_exec_common.ps1
    assert "OpenStandardInput()" in text
    assert "_qms_exec_common.ps1" in text
    assert "Write-QmsUtf8Stdout" in text
    assert "[Console]::InputEncoding" not in text
    common_text = (ps_path.parent / "_qms_exec_common.ps1").read_text(encoding="utf-8-sig")
    assert "OpenStandardOutput()" in common_text
    assert "GetTempPath" not in common_text
    # 3. SQL Server 2005+ compatibility: no inline DECLARE @x type = ...
    assert not re.search(r"DECLARE\s+@\w+\s+\w+\s*=", text, re.IGNORECASE)
    # 4. Post-commit guard: $committed = $true prevents deleting committed .xls
    assert "$committed = $true" in text
    assert "if (-not $committed)" in text
    # 5. Half-open date range on duplicate check
    assert "[巡检日期] >= @patrolDate AND [巡检日期] < @patrolDateNext" in text
    # 6. Excel COM hardening + legacy-safe cell-by-cell write + hardened update_models
    assert "AutomationSecurity = 3" in text
    assert '$cellDate.NumberFormat = "@"' in text
    assert 'ToString("yy/MM/dd", [System.Globalization.CultureInfo]::InvariantCulture)' in text
    assert "$ws.Cells.Item(7 + $i, 4 + $s).Value2" in text
    assert 'if ($action -eq "update_models")' in text
    assert "UNSAFE_LINK_NAME" in text
    assert "Assert-QmsPathContained" in text
    assert "Restore-PatrolXlsBytes" in text
    assert "Test-QmsSqlDeadlock" in text


def test_default_department_templates() -> None:
    assert len(mod.PATROL_ITEMS) == 20

    items_b2 = mod.build_default_items("二工段装配二")
    na_b2 = {it["index"] for it in items_b2 if it["results"] == ["○", "○", "○", "○"]}
    assert na_b2 == {4, 5, 10}

    items_s3 = mod.build_default_items("三工段")
    ok_s3 = {it["index"] for it in items_s3 if it["results"] == ["√", "√", "√", "√"]}
    assert ok_s3 == {1, 3, 4, 5, 6, 11, 12, 13}

    items_b1 = mod.build_default_items("二工段装配一")
    na_b1 = {it["index"] for it in items_b1 if it["results"] == ["○", "○", "○", "○"]}
    assert na_b1 == {7, 9, 10, 16, 17, 18, 19, 20}


def test_build_patrol_plan_structured_overrides_and_guards() -> None:
    plan, warnings = mod.build_patrol_plan(
        {
            "department": "三工段",
            "patrol_date": "26/12/16",
            "models": "R10221012-10-001",
            "item_overrides": [
                {"item_index": 6, "status": "×", "slots": [2], "note": "C12方向反，已现场返工"},
            ],
        },
        inspector="庄海燕",
    )
    assert warnings == []
    assert plan["patrol_date"] == "2026-12-16"
    assert plan["models"] == ["R10221012-10-001"] * 4
    assert plan["items"][5]["results"] == ["√", "×", "√", "√"]
    assert plan["anomaly_text"] == "C12方向反，已现场返工"

    # Reject 2-element models array to avoid silent slot skew
    with pytest.raises(mod.AdapterError) as ei:
        mod.build_patrol_plan({"department": "三工段", "patrol_date": "2026-12-16", "models": ["M1", "M2"]}, "庄海燕")
    assert ei.value.code == "INVALID_ARG"

    # Reject empty slots array (must not silently overwrite all 4 slots)
    with pytest.raises(mod.AdapterError) as ei:
        mod.build_patrol_plan(
            {
                "department": "三工段",
                "patrol_date": "2026-12-16",
                "item_overrides": [{"item_index": 6, "status": "×", "slots": []}],
            },
            "庄海燕",
        )
    assert ei.value.code == "INVALID_ARG"

    # Reject mismatched explicit inspector
    with pytest.raises(mod.AdapterError) as ei:
        mod.build_patrol_plan({"department": "三工段", "patrol_date": "2026-12-16", "inspector": "王建"}, "庄海燕")
    assert ei.value.code == "INSPECTOR_MISMATCH"


def test_strict_boolean_and_date_validation() -> None:
    with pytest.raises(mod.AdapterError) as ei:
        mod.handle_request({
            "tool": "qms_patrol_create",
            "arguments": {"department": "二工段装配二", "patrol_date": "2026-12-16", "commit": "false"},
            "caller": _zhy_caller("direct"),
        })
    assert ei.value.code == "INVALID_ARG"

    with pytest.raises(mod.AdapterError) as ei:
        mod.handle_request({
            "tool": "qms_patrol_create",
            "arguments": {"department": "二工段装配二", "patrol_date": "2026-12-16", "allow_duplicate": "false"},
            "caller": _zhy_caller("direct"),
        })
    assert ei.value.code == "INVALID_ARG"

    # _parse_excel_date_cell handles diverse formats and rejects huge serials / bogus strings
    assert mod._parse_excel_date_cell("2026-12-16 00:00:00") == "2026-12-16"
    assert mod._parse_excel_date_cell("2026.12.16") == "2026-12-16"
    assert mod._parse_excel_date_cell("2026年12月16日") == "2026-12-16"
    assert mod._parse_excel_date_cell("/") == ""
    with pytest.raises(mod.AdapterError) as ei:
        mod._parse_excel_date_cell(999999999.0)
    assert ei.value.code == "INVALID_EXCEL_DATE"
    with pytest.raises(mod.AdapterError) as ei:
        mod._parse_excel_date_cell("not-a-date")
    assert ei.value.code == "INVALID_ARG"
    with pytest.raises(mod.AdapterError) as ei:
        mod._validate_ymd("patrol_date", "1600-01-01", required=True)
    assert ei.value.code == "INVALID_ARG"


def test_source_file_security_symlink_extended_prefix_and_traversal(tmp_path: Path) -> None:
    allowed = tmp_path / "inbox"
    outside = tmp_path / "secret"
    allowed.mkdir()
    outside.mkdir()
    secret_file = outside / "leak.xls"
    secret_file.write_bytes(b"fake")

    symlink_file = allowed / "evil_link.xls"
    os.symlink(secret_file, symlink_file)

    # Point allowed dirs ONLY to `allowed`
    os.environ["NUVO_QMS_ALLOWED_PATROL_DIRS"] = str(allowed)

    # 1. Symlink escaping allowed dir must be blocked
    with pytest.raises(mod.AdapterError) as ei:
        mod.resolve_allowed_source_file(str(symlink_file))
    assert ei.value.code == "SOURCE_FILE_NOT_ALLOWED"

    # 2. Extended Windows prefix \\?\ blocked
    with pytest.raises(mod.AdapterError) as ei:
        mod.resolve_allowed_source_file(r"\\?\D:\work\erp-pilot\robot-inbox\a.xls")
    assert ei.value.code == "SOURCE_FILE_NOT_ALLOWED"

    # 3. Lexical traversal blocked
    with pytest.raises(mod.AdapterError) as ei:
        mod.resolve_allowed_source_file(str(allowed) + "/../secret/leak.xls")
    assert ei.value.code == "SOURCE_FILE_NOT_ALLOWED"

    # 4. lookup(include_xls) rejects malicious DB 链接名
    with pytest.raises(mod.AdapterError) as ei:
        mod.resolve_patrol_share_xls(r"\\evil\share\pwn.xls")
    assert ei.value.code == "UNSAFE_LINK_NAME"
    with pytest.raises(mod.AdapterError) as ei:
        mod.resolve_patrol_share_xls("../outside.xls")
    assert ei.value.code == "UNSAFE_LINK_NAME"


def test_parse_xlsx_source_file_with_date_override_and_warnings(tmp_path: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "二工段装配二"
    ws["B2"] = "XJ26120023"
    ws["F2"] = "王建"
    ws["I2"] = "2026-12-14"
    ws["D6"] = "M-100"
    ws["E6"] = "M-100"
    ws["F6"] = "M-200"
    ws["G6"] = "M-200"
    for idx in range(20):
        r = 7 + idx
        ws.cell(r, 1, mod.PATROL_ITEMS[idx])
        mark = "○" if (idx + 1) in {4, 5, 10} else "√"
        for c in range(4, 8):
            ws.cell(r, c, mark)
        ws.cell(r, 8, "/")
    ws["A28"] = "已整改"
    ws["B32"] = "张三"
    ws["D32"] = "2026-12-14"
    ws["F28"] = "/"
    ws["G32"] = " / "
    ws["I32"] = "/"
    src = tmp_path / "XJ26120023-二工段装配二.xlsx"
    wb.save(src)

    plan, warnings = mod.build_patrol_plan(
        {"source_file": str(src), "patrol_date": "2026-12-16"},
        inspector="庄海燕",
    )
    assert plan["department"] == "二工段装配二"
    assert plan["patrol_date"] == "2026-12-16"
    assert plan["inspector"] == "庄海燕"
    assert plan["source_inspector"] == "王建"
    assert plan["dept_signer"] == "张三"
    assert len(warnings) == 2


def test_unauthorized_inspector_rejected() -> None:
    caller = {
        "principal": "ZCF",
        "contact_id": "dws:0761515255000001",
        "account": "ZCF",
        "accounts": {"qms": "ZCF"},
        "display_name": "张春凤",
        "chat_type": "direct",
    }
    with pytest.raises(mod.AdapterError) as ei:
        mod.handle_request({
            "tool": "qms_patrol_create",
            "arguments": {
                "department": "二工段装配二",
                "patrol_date": "2026-12-16",
                "models": "R10221012-10-001",
                "commit": False,
            },
            "caller": caller,
        })
    assert ei.value.code == "INSPECTOR_NOT_ALLOWED"


def test_two_phase_preview_commit_tamper_group_and_replay_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def fake_invoke_ps(payload: dict[str, Any], *, timeout_sec: float = 90.0) -> dict[str, Any]:
        calls.append(payload)
        if not payload.get("commit"):
            return {
                "ok": True,
                "action": "create",
                "mode": "dry_run",
                "preview_id": 5817,
                "preview_list_seq": 4005,
                "preview_patrol_no": "XJ26120028",
                "record_name": "XJ26120028-二工段装配二",
                "link_name": "XJ26120028-二工段装配二.xls",
                "xls_target_path": r"\\ZLGL\N-质量管理\巡检记录\XJ26120028-二工段装配二.xls",
                "existing_same_day": [],
            }
        return {
            "ok": True,
            "action": "create",
            "mode": "commit",
            "id": 5817,
            "list_seq": 4005,
            "patrol_no": "XJ26120028",
            "record_name": "XJ26120028-二工段装配二",
            "link_name": "XJ26120028-二工段装配二.xls",
            "xls_path": r"\\ZLGL\N-质量管理\巡检记录\XJ26120028-二工段装配二.xls",
            "xls_bytes": 25600,
            "audit_log": r"D:\work\kustom-qms\qmsquery\_logs\patrol-write-audit.jsonl",
        }

    monkeypatch.setattr(mod, "_invoke_ps", fake_invoke_ps)

    base_args = {
        "department": "二工段装配二",
        "patrol_date": "2026-12-16",
        "models": "R10221012-10-001",
    }

    dry = mod.handle_request({
        "tool": "qms_patrol_create",
        "arguments": {**base_args, "commit": False},
        "caller": _zhy_caller("direct"),
    })
    assert dry["ok"] is True
    assert dry["mode"] == "dry_run"
    assert dry["preview_patrol_no"] == "XJ26120028"
    assert dry["dept_opinion"] == "/"
    assert dry["dept_signer"] == "/"
    assert dry["verify_result"] == "/"
    assert dry["verify_signer"] == " / "
    token = dry["preview_token"]
    assert token.startswith("ppat.")

    with pytest.raises(mod.AdapterError) as ei:
        mod.handle_request({
            "tool": "qms_patrol_create",
            "arguments": {**base_args, "commit": True, "preview_token": token, "note": "群聊尝试提交"},
            "caller": _zhy_caller("group"),
        })
    assert ei.value.code == "DM_ONLY"

    with pytest.raises(mod.AdapterError) as ei:
        mod.handle_request({
            "tool": "qms_patrol_create",
            "arguments": {**base_args, "patrol_date": "2026-12-17", "commit": True, "preview_token": token, "note": "私聊确认提交"},
            "caller": _zhy_caller("direct"),
        })
    assert ei.value.code == "PREVIEW_MISMATCH"

    committed = mod.handle_request({
        "tool": "qms_patrol_create",
        "arguments": {**base_args, "commit": True, "preview_token": token, "note": "庄海燕私聊确认录入当日巡检表"},
        "caller": _zhy_caller("direct"),
    })
    assert committed["ok"] is True
    assert committed["mode"] == "commit"
    assert committed["patrol_no"] == "XJ26120028"
    assert committed["xls_bytes"] == 25600

    with pytest.raises(mod.AdapterError) as ei:
        mod.handle_request({
            "tool": "qms_patrol_create",
            "arguments": {**base_args, "commit": True, "preview_token": token, "note": "重复提交测试"},
            "caller": _zhy_caller("direct"),
        })
    assert ei.value.code == "PREVIEW_ALREADY_USED"


def test_lookup_wraps_rows_and_blocks_unsafe_link_name(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_invoke_ps(payload: dict[str, Any], *, timeout_sec: float = 90.0) -> dict[str, Any]:
        assert payload["action"] == "lookup"
        assert payload["current_yymm"] == 2612
        return {
            "ok": True,
            "action": "lookup",
            "count": 1,
            "next_patrol_no": "XJ26120028",
            "rows": [
                {
                    "id": 5816,
                    "patrol_no": "XJ26120027",
                    "department": "三工段",
                    "inspector": "庄海燕",
                    "patrol_date": "2026-12-16",
                    "link_name": r"..\secret.xls",
                }
            ],
        }

    monkeypatch.setattr(mod, "_invoke_ps", fake_invoke_ps)
    res = mod.handle_request({
        "tool": "qms_patrol_lookup",
        "arguments": {"department": "三工段", "yymm": "2612", "include_xls": True, "limit": 5},
        "caller": _zhy_caller("direct"),
    })
    assert res["ok"] is True
    assert res["count"] == 1
    assert res["next_patrol_no"] == "XJ26120028"
    assert "UNSAFE_LINK_NAME" in res["first_row_xls_warning"]


def test_update_models_two_phase_preview_commit_and_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def fake_invoke_ps(payload: dict[str, Any], *, timeout_sec: float = 90.0) -> dict[str, Any]:
        calls.append(payload)
        assert payload["action"] == "update_models"
        assert payload["patrol_no"] == "XJ26120028"
        if not payload["commit"]:
            return {
                "ok": True,
                "action": "update_models",
                "mode": "dry_run",
                "id": 5817,
                "patrol_no": "XJ26120028",
                "old_models": ["", "", "", ""],
                "new_models": payload["models"],
                "link_name": "XJ26120028-二工段装配二.xls",
                "xls_exists": True,
            }
        return {
            "ok": True,
            "action": "update_models",
            "mode": "commit",
            "id": 5817,
            "patrol_no": "XJ26120028",
            "old_models": ["", "", "", ""],
            "new_models": payload["models"],
            "link_name": "XJ26120028-二工段装配二.xls",
            "xls_updated": True,
        }

    monkeypatch.setattr(mod, "_invoke_ps", fake_invoke_ps)

    # Hidden magic-string update routing on qms_patrol_create MUST be rejected
    for bad_args in (
        {"source_file": "update:XJ26120028", "models": "PA50", "commit": False},
        {"update_patrol_no": "XJ26120028", "models": "PA50", "commit": False},
    ):
        with pytest.raises(mod.AdapterError) as ei_magic:
            mod.handle_request({
                "tool": "qms_patrol_create",
                "arguments": bad_args,
                "caller": _zhy_caller("dm"),
            })
        assert ei_magic.value.code == "INVALID_ARG"

    # Explicit qms_patrol_update_models tool handles two-phase update
    dry = mod.handle_request({
        "tool": "qms_patrol_update_models",
        "arguments": {"patrol_no": "XJ26120028", "models": "PA50", "commit": False},
        "caller": _zhy_caller("dm"),
    })
    assert dry["ok"] is True
    assert dry["mode"] == "dry_run"
    assert dry["inspector"] == "庄海燕"
    token = dry["preview_token"]
    assert token.startswith("ppat.")

    # Missing preview token blocked
    with pytest.raises(mod.AdapterError) as ei:
        mod.handle_request({
            "tool": "qms_patrol_update_models",
            "arguments": {"patrol_no": "XJ26120028", "models": "PA50", "commit": True, "note": "修正机型"},
            "caller": _zhy_caller("dm"),
        })
    assert ei.value.code == "PREVIEW_REQUIRED"

    # Group chat and empty chat_type both blocked (fail-closed DM_ONLY)
    for bad_chat in ("group", ""):
        with pytest.raises(mod.AdapterError) as ei:
            mod.handle_request({
                "tool": "qms_patrol_update_models",
                "arguments": {
                    "patrol_no": "XJ26120028",
                    "models": "PA50",
                    "commit": True,
                    "preview_token": token,
                    "note": "群聊或空chat_type修正尝试",
                },
                "caller": _zhy_caller(bad_chat),
            })
        assert ei.value.code == "DM_ONLY"

    # Tampered models rejected
    with pytest.raises(mod.AdapterError) as ei:
        mod.handle_request({
            "tool": "qms_patrol_update_models",
            "arguments": {
                "patrol_no": "XJ26120028",
                "models": "PA99",
                "commit": True,
                "preview_token": token,
                "note": "篡改机型测试",
            },
            "caller": _zhy_caller("dm"),
        })
    assert ei.value.code == "PREVIEW_MISMATCH"

    # Valid DM commit succeeds
    committed = mod.handle_request({
        "tool": "qms_patrol_update_models",
        "arguments": {
            "patrol_no": "XJ26120028",
            "models": "PA50",
            "commit": True,
            "preview_token": token,
            "note": "庄海燕私聊确认补填机型PA50",
        },
        "caller": _zhy_caller("dm"),
    })
    assert committed["ok"] is True
    assert committed["mode"] == "commit"
    assert committed["xls_updated"] is True
    assert len(calls) == 2

    # Replay rejected
    with pytest.raises(mod.AdapterError) as ei:
        mod.handle_request({
            "tool": "qms_patrol_update_models",
            "arguments": {
                "patrol_no": "XJ26120028",
                "models": "PA50",
                "commit": True,
                "preview_token": token,
                "note": "重复修正测试",
            },
            "caller": _zhy_caller("dm"),
        })
    assert ei.value.code == "PREVIEW_ALREADY_USED"


def test_blank_mark_and_controlled_replay_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import tempfile

    assert mod._normalize_mark("", allow_blank=True) == ""
    with pytest.raises(mod.AdapterError):
        mod._normalize_mark("")
    monkeypatch.delenv("NUVO_QMS_PATROL_REPLAY_DB", raising=False)
    monkeypatch.delenv("NUVO_QMS_ROOT", raising=False)
    monkeypatch.setenv("NUVO_STATE_DIR", str(tmp_path / "state"))
    replay_path = mod._replay_store_path()
    assert str(replay_path).startswith(str(tmp_path / "state"))
    assert str(replay_path) != str(Path(tempfile.gettempdir()) / replay_path.name)


def test_caller_lane_inbox_source_file_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "configured_allowed"
    allowed.mkdir()
    lane_dir = tmp_path / "lanes" / "dm" / "user_a"
    lane_inbox_msg = lane_dir / "inbox" / "msg1"
    lane_sessions = lane_dir / "sessions"
    other_inbox = tmp_path / "lanes" / "dm" / "user_b" / "inbox" / "msg1"
    outside = tmp_path / "outside"
    for d in (lane_inbox_msg, lane_sessions, other_inbox, outside):
        d.mkdir(parents=True)

    monkeypatch.setenv("NUVO_QMS_ALLOWED_PATROL_DIRS", str(allowed))
    caller = {**_zhy_caller("dm"), "lane_dir": str(lane_dir)}

    cfg_file = allowed / "cfg.xls"
    cfg_file.write_bytes(b"fake")
    staged_file = lane_inbox_msg / "patrol.xlsx"
    staged_file.write_bytes(b"fake")
    sibling_file = other_inbox / "other.xlsx"
    sibling_file.write_bytes(b"fake")
    session_file = lane_sessions / "sess.xls"
    session_file.write_bytes(b"secret")
    outside_file = outside / "secret.xlsx"
    outside_file.write_bytes(b"secret")

    # Positive: configured dir and caller's own <lane_dir>/inbox/msg1/... both allowed
    assert mod.resolve_allowed_source_file(str(cfg_file), caller=caller) == cfg_file.resolve()
    assert mod.resolve_allowed_source_file(str(staged_file), caller=caller) == staged_file.resolve()
    # Backward compat: omitting caller keeps existing allowlist behavior
    assert mod.resolve_allowed_source_file(str(cfg_file)) == cfg_file.resolve()
    with pytest.raises(mod.AdapterError) as exc_nocaller:
        mod.resolve_allowed_source_file(str(staged_file))
    assert exc_nocaller.value.code == "SOURCE_FILE_NOT_ALLOWED"

    # Negative: sibling lane, sessions, traversal, escaping symlink, internal symlink
    escape_link = lane_inbox_msg / "escape.xlsx"
    escape_link.symlink_to(outside_file)
    internal_link = lane_inbox_msg / "alias.xlsx"
    internal_link.symlink_to(staged_file)
    for bad in (
        str(sibling_file),
        str(session_file),
        str(outside_file),
        f"{lane_inbox_msg}/../../sessions/sess.xls",
        f"{lane_inbox_msg}/../../../user_b/inbox/msg1/other.xlsx",
        f"{lane_inbox_msg}/../msg1/patrol.xlsx",
        str(escape_link),
        str(internal_link),
    ):
        with pytest.raises(mod.AdapterError) as exc:
            mod.resolve_allowed_source_file(bad, caller=caller)
        assert exc.value.code == "SOURCE_FILE_NOT_ALLOWED", f"Expected block for {bad!r}"

    # Symlinked <lane_dir>/inbox MUST be blocked
    sym_lane = tmp_path / "lanes" / "dm" / "user_sym"
    sym_lane.mkdir(parents=True)
    (sym_lane / "inbox").symlink_to(outside)
    with pytest.raises(mod.AdapterError) as exc_sym_inbox:
        mod.resolve_allowed_source_file(str(sym_lane / "inbox" / "secret.xlsx"), caller={"lane_dir": str(sym_lane)})
    assert exc_sym_inbox.value.code == "SOURCE_FILE_NOT_ALLOWED"

    # Invalid lane_dir values (relative, root, '..', extended prefix, UNC) are ignored
    for bad_lane in ("relative/lane", "/", r"C:\\", r"D:/a/../b", r"\\?\D:\lane", r"\\server\share\lane"):
        assert mod._caller_lane_inbox_dir({"lane_dir": bad_lane}) is None
    assert mod._caller_lane_inbox_dir({"lane_dir": r"D:\state\lanes\dm\user_a"}) is not None


def test_update_models_extended_fields_token_binding_and_ps1_format(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("NUVO_QMS_PATROL_REPLAY_DB", str(tmp_path / "replay.sqlite3"))
    monkeypatch.setenv("NUVO_QMS_PATROL_SECRET", "unit-test-secret-key")
    monkeypatch.setenv("NUVO_QMS_PATROL_INSPECTORS", "庄海燕")

    # Empty update must fail closed
    with pytest.raises(mod.AdapterError) as ei_empty:
        mod.handle_request({
            "tool": "qms_patrol_update_models",
            "arguments": {"patrol_no": "XJ26120052", "commit": False},
            "caller": _zhy_caller("dm"),
        })
    assert ei_empty.value.code == "INVALID_ARG"

    # Schema allows partial field edits with only patrol_no required
    upd_schema = next(t for t in mod.describe_tools()["tools"] if t["name"] == "qms_patrol_update_models")["inputSchema"]
    assert upd_schema["required"] == ["patrol_no"]
    for key in ("anomaly_text", "dept_opinion", "dept_signer", "dept_sign_date", "verify_result", "verify_signer", "verify_date", "item_overrides"):
        assert key in upd_schema["properties"]

    calls: list[dict[str, Any]] = []

    def fake_invoke_ps(payload: dict[str, Any], *, timeout_sec: float = 90.0) -> dict[str, Any]:
        calls.append(payload)
        return {
            "ok": True,
            "action": "update_models",
            "mode": "commit" if payload["commit"] else "dry_run",
            "id": 5841,
            "patrol_no": payload["patrol_no"],
            "old_models": ["B52C主板"] * 4,
            "new_models": payload.get("models", ["B52C主板"] * 4),
            "changes": {"dept_opinion": {"old": "/", "new": payload.get("dept_opinion")}},
            "updated_fields": ["dept_opinion"],
            "link_name": "XJ26120052-三工段.xls",
            "xls_exists": True,
            "xls_updated": bool(payload["commit"]),
        }

    monkeypatch.setattr(mod, "_invoke_ps", fake_invoke_ps)

    # 1) Single-field dept_opinion dry-run + tamper rejection + commit
    dry = mod.handle_request({
        "tool": "qms_patrol_update_models",
        "arguments": {
            "patrol_no": "XJ26120052",
            "dept_opinion": "整板需特别注意插座偏位",
            "commit": False,
        },
        "caller": _zhy_caller("dm"),
    })
    assert dry["ok"] is True
    assert calls[-1]["has_models"] is False
    assert calls[-1]["has_dept_opinion"] is True
    assert calls[-1]["dept_opinion"] == "整板需特别注意插座偏位"
    tok = dry["preview_token"]

    with pytest.raises(mod.AdapterError) as ei_tamper:
        mod.handle_request({
            "tool": "qms_patrol_update_models",
            "arguments": {
                "patrol_no": "XJ26120052",
                "dept_opinion": "被篡改意见",
                "commit": True,
                "preview_token": tok,
                "note": "篡改意见测试",
            },
            "caller": _zhy_caller("dm"),
        })
    assert ei_tamper.value.code == "PREVIEW_MISMATCH"

    committed = mod.handle_request({
        "tool": "qms_patrol_update_models",
        "arguments": {
            "patrol_no": "XJ26120052",
            "dept_opinion": "整板需特别注意插座偏位",
            "commit": True,
            "preview_token": tok,
            "note": "庄海燕确认补写部门意见",
        },
        "caller": _zhy_caller("dm"),
    })
    assert committed["ok"] is True
    assert committed["mode"] == "commit"

    # 2) Full-field + partial slot item_overrides + date clearing with ""
    dry_full = mod.handle_request({
        "tool": "qms_patrol_update_models",
        "arguments": {
            "patrol_no": "XJ26120052",
            "anomaly_text": "插座偏位",
            "dept_opinion": "返工纠偏",
            "dept_signer": "王文金",
            "dept_sign_date": "",
            "verify_result": "已安排重新目测，元器件的安装高度",
            "verify_signer": "/",
            "verify_date": "",
            "item_overrides": [{"item_index": 6, "status": "×", "slots": [2, 4], "note": "插座偏位"}],
            "commit": False,
        },
        "caller": _zhy_caller("dm"),
    })
    assert dry_full["ok"] is True
    assert dry_full.get("warnings") is None  # anomaly_text explicitly supplied
    p = calls[-1]
    assert p["has_models"] is False
    assert p["has_dept_sign_date"] is True and p["dept_sign_date"] == ""
    assert p["has_verify_date"] is True and p["verify_date"] == ""
    assert p["verify_signer"] == " / "
    assert p["item_overrides"] == [
        {"item_index": 6, "slot_updates": {"2": "×", "4": "×"}, "has_note": True, "note": "插座偏位"}
    ]

    # Updating NG mark / note without anomaly_text emits explicit warning
    dry_warn = mod.handle_request({
        "tool": "qms_patrol_update_models",
        "arguments": {
            "patrol_no": "XJ26120052",
            "item_overrides": [{"item_index": 6, "status": "×", "slots": [2], "note": "插座偏位"}],
            "commit": False,
        },
        "caller": _zhy_caller("dm"),
    })
    assert dry_warn.get("warnings")
    assert "anomaly_text" in dry_warn["warnings"][0]

    # Duplicate item_index, conflicting results+status, and misused slots rejected
    for bad_ov in (
        [{"item_index": 6, "status": "×"}, {"item_index": 6, "note": "dup"}],
        [{"item_index": 6, "status": "×", "results": ["√", "√", "√", "√"]}],
        [{"item_index": 6, "slots": [2], "note": "missing status"}],
        [{"item_index": 6, "results": ["√", "×", "√", "√"], "slots": [2]}],
        [{"item_index": 6}],
    ):
        with pytest.raises(mod.AdapterError) as ei_ov:
            mod.handle_request({
                "tool": "qms_patrol_update_models",
                "arguments": {"patrol_no": "XJ26120052", "item_overrides": bad_ov, "commit": False},
                "caller": _zhy_caller("dm"),
            })
        assert ei_ov.value.code == "INVALID_ARG"

    # 3) Static PS1 check: UTF-8 BOM, pure CRLF, D32/I32 else branches, restore warning & old snapshot
    ps1_bytes = (Path(__file__).resolve().parent.parent / "adapters" / "qms" / "qms_patrol_exec.ps1").read_bytes()
    assert ps1_bytes.startswith(b"\xef\xbb\xbf")
    ps1_text = ps1_bytes[3:].decode("utf-8")
    assert "\n" not in ps1_text.replace("\r\n", "")
    assert '$cellDate = $ws.Range("D32")\r\n            $cellDate.NumberFormat = "@"\r\n            $cellDate.Value2 = "/"' in ps1_text
    assert '$cellDate = $ws.Range("I32")\r\n            $cellDate.NumberFormat = "@"\r\n            $cellDate.Value2 = "/"' in ps1_text
    assert "slot_updates" in ps1_text
    assert "has_dept_opinion" in ps1_text
    assert "has_verify_result" in ps1_text
    assert "xls_restore_failed" in ps1_text
    assert "old_results" in ps1_text
    assert "$sp.Name -notmatch '^[1-4]$'" in ps1_text
    # Guard against PowerShell 5.1 `= if (...) { @() }` unwrapping empty/1-elem arrays to $null/scalar
    assert not [ln for ln in ps1_text.splitlines() if "= if (" in ln and "{ @() }" in ln]


def test_patrol_exec_ps1_uses_chinese_ymd_date_format() -> None:
    ps1_path = Path(__file__).resolve().parents[1] / "adapters" / "qms" / "qms_patrol_exec.ps1"
    raw = ps1_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "qms_patrol_exec.ps1 must keep UTF-8 BOM"
    assert b"\n" not in raw.replace(b"\r\n", b""), "qms_patrol_exec.ps1 must keep pure CRLF"
    text = raw.decode("utf-8-sig")
    assert '"m/d/yy"' not in text
    assert 'ToString("M/d/yyyy")' not in text
    assert "ToOADate()" not in text
    assert text.count('$cellDate.NumberFormat = "@"') == 7
    assert text.count('ToString("yy/MM/dd", [System.Globalization.CultureInfo]::InvariantCulture)') == 5
