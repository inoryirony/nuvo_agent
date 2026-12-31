from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from adapters import _two_phase as tp
from adapters.erp import (
    _erp_cli as erp_cli,
    erp_mrp_compile,
    erp_plan_draft,
    erp_po_confirm,
    erp_service,
    erp_stock_draft,
)


def _caller(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "principal": "dws:10001",
        "contact_id": "10001",
        "chat_type": "direct",
        "synthetic": False,
        "run_id": "run-turn-1",
        "account": {"newnuvo": "yaohu", "hangka": "yaohu"},
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# adapters/_two_phase.py
# ---------------------------------------------------------------------------


def test_atomic_write_and_load_json_dict(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "state.json"
    assert tp.load_json_dict(target) == {}

    tp.atomic_write_json(target, {"b": 2, "a": "中文"})
    assert tp.load_json_dict(target) == {"a": "中文", "b": 2}

    # Corrupt JSON or non-dict JSON returns empty dict safely
    target.write_text("{not valid json", encoding="utf-8")
    assert tp.load_json_dict(target) == {}
    target.write_text("[1, 2, 3]", encoding="utf-8")
    assert tp.load_json_dict(target) == {}


def test_two_phase_guard_happy_path_same_turn_replay_mismatch_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-two-phase-secret-12345")
    used_path = tmp_path / ".used-po.json"
    guard = tp.TwoPhaseGuard(
        prefix="ppo",
        used_store_path=used_path,
        ttl_sec=300,
        retention_sec=3600,
        known_prefixes=("ppo", "pplan", "pstock"),
    )
    payload = {"doc_no": "PO20260001", "status": "新单", "operator": "yaohu"}

    # Mint in turn 1
    token = guard.mint(payload, _caller(run_id="run-1"), now_ts=1_700_000_000)
    assert token.startswith("ppo.")
    assert guard.minted_store_path.is_file()
    minted = tp.load_json_dict(guard.minted_store_path)
    fp = guard.token_fingerprint(token)
    assert minted[fp]["run_id"] == "run-1"
    assert minted[fp]["ts"] == 1_700_000_000

    # Same-turn commit rejected in preflight_commit_guard (BEFORE ERP login)
    with pytest.raises(tp.AdapterError) as exc_same_pre:
        guard.preflight_commit_guard(token, _caller(run_id="run-1"), now_ts=1_700_000_010)
    assert exc_same_pre.value.code == "SAME_TURN_COMMIT_FORBIDDEN"

    # Same-turn commit also rejected in consume
    with pytest.raises(tp.AdapterError) as exc_same_con:
        guard.consume(token, payload, _caller(run_id="run-1"), now_ts=1_700_000_010)
    assert exc_same_con.value.code == "SAME_TURN_COMMIT_FORBIDDEN"

    # Omitted or empty run_id on commit cannot bypass same-turn guard when token was minted with run_id
    for missing_run_caller in (_caller(run_id=""), _caller(run_id="   "), _caller(run_id=None)):
        with pytest.raises(tp.AdapterError) as exc_empty_pre:
            guard.preflight_commit_guard(token, missing_run_caller, now_ts=1_700_000_010)
        assert exc_empty_pre.value.code == "SAME_TURN_COMMIT_FORBIDDEN"
        with pytest.raises(tp.AdapterError) as exc_empty_con:
            guard.consume(token, payload, missing_run_caller, now_ts=1_700_000_010)
        assert exc_empty_con.value.code == "SAME_TURN_COMMIT_FORBIDDEN"

    # Cross-prefix token fails with PREVIEW_MISMATCH
    other_guard = tp.TwoPhaseGuard(prefix="pplan", used_store_path=tmp_path / ".used-plan.json")
    other_token = other_guard.mint(payload, _caller(run_id="run-1"), now_ts=1_700_000_000)
    with pytest.raises(tp.AdapterError) as exc_cross:
        guard.preflight_commit_guard(other_token, _caller(run_id="run-2"), now_ts=1_700_000_010)
    assert exc_cross.value.code == "PREVIEW_MISMATCH"

    # Expired token fails in preflight_commit_guard
    with pytest.raises(tp.AdapterError) as exc_exp:
        guard.preflight_commit_guard(token, _caller(run_id="run-2"), now_ts=1_700_000_301)
    assert exc_exp.value.code == "PREVIEW_EXPIRED"

    # Payload / state drift fails digest match in consume (and does NOT mark token used)
    drifted_payload = {**payload, "status": "采购员确认"}
    with pytest.raises(tp.AdapterError) as exc_drift:
        guard.consume(token, drifted_payload, _caller(run_id="run-2"), now_ts=1_700_000_050)
    assert exc_drift.value.code == "PREVIEW_MISMATCH"

    # Valid new-turn preflight + consume succeeds
    raw_tok, exp_ts, digest, sig = guard.preflight_commit_guard(
        token, _caller(run_id="run-2"), now_ts=1_700_000_060
    )
    assert raw_tok == token
    assert exp_ts == 1_700_000_300
    assert len(digest) == 24 and len(sig) == 24
    guard.consume(token, payload, _caller(run_id="run-2"), now_ts=1_700_000_060)

    # Replay rejected immediately in preflight_commit_guard AND consume
    with pytest.raises(tp.AdapterError) as exc_rep_pre:
        guard.preflight_commit_guard(token, _caller(run_id="run-3"), now_ts=1_700_000_070)
    assert exc_rep_pre.value.code == "PREVIEW_ALREADY_USED"

    with pytest.raises(tp.AdapterError) as exc_rep_con:
        guard.consume(token, payload, _caller(run_id="run-3"), now_ts=1_700_000_070)
    assert exc_rep_con.value.code == "PREVIEW_ALREADY_USED"


def test_two_phase_guard_prunes_stale_minted_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-two-phase-secret-12345")
    guard = tp.TwoPhaseGuard(
        prefix="ppo",
        used_store_path=tmp_path / ".used.json",
        ttl_sec=60,
        retention_sec=120,
    )
    t1 = guard.mint({"k": 1}, _caller(run_id="r1"), now_ts=1_000)
    fp1 = guard.token_fingerprint(t1)
    assert fp1 in tp.load_json_dict(guard.minted_store_path)

    # Much later mint prunes stale entry t1
    t2 = guard.mint({"k": 2}, _caller(run_id="r2"), now_ts=5_000)
    minted = tp.load_json_dict(guard.minted_store_path)
    assert fp1 not in minted
    assert guard.token_fingerprint(t2) in minted


def test_two_phase_guard_corrupt_stores_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-two-phase-secret-12345")
    used_path = tmp_path / ".used-po.json"
    guard = tp.TwoPhaseGuard(prefix="ppo", used_store_path=used_path)
    payload = {"doc_no": "PO20260001"}
    token = guard.mint(payload, _caller(run_id="turn-1"), now_ts=1_700_000_000)

    # Corrupt .minted.json fails closed across mint, preflight, and consume (and does not overwrite store)
    for corrupt_content in ("{not valid json", "[1, 2, 3]"):
        guard.minted_store_path.write_text(corrupt_content, encoding="utf-8")
        with pytest.raises(tp.AdapterError) as exc_m:
            guard.mint({"doc_no": "PO20260002"}, _caller(run_id="turn-2"), now_ts=1_700_000_010)
        assert exc_m.value.code == "PREVIEW_STORE_ERROR"
        assert guard.minted_store_path.read_text(encoding="utf-8") == corrupt_content

        with pytest.raises(tp.AdapterError) as exc_p:
            guard.preflight_commit_guard(token, _caller(run_id="turn-2"), now_ts=1_700_000_010)
        assert exc_p.value.code == "PREVIEW_STORE_ERROR"

        with pytest.raises(tp.AdapterError) as exc_c:
            guard.consume(token, payload, _caller(run_id="turn-2"), now_ts=1_700_000_010)
        assert exc_c.value.code == "PREVIEW_STORE_ERROR"

    # Restore valid minted store, then corrupt .used.json -> preflight fails closed
    guard.minted_store_path.unlink()
    token2 = guard.mint(payload, _caller(run_id="turn-1"), now_ts=1_700_000_000)
    used_path.write_text("{broken-used-store", encoding="utf-8")
    with pytest.raises(tp.AdapterError) as exc_u:
        guard.preflight_commit_guard(token2, _caller(run_id="turn-2"), now_ts=1_700_000_010)
    assert exc_u.value.code == "PREVIEW_STORE_ERROR"


def test_require_dm_only() -> None:
    for ok_type in ("dm", "direct", "private", "p2p", "single", "console", "cli", "DIRECT"):
        tp.require_dm_only({"chat_type": ok_type, "synthetic": False}, message="dm only")
        tp.require_dm_only({"chat_type": ok_type, "synthetic": None}, message="dm only")
        tp.require_dm_only({"chat_type": ok_type}, message="dm only")

    for bad_type in ("", "   ", None, "group", "room", "channel", 123):
        with pytest.raises(tp.AdapterError) as exc:
            tp.require_dm_only({"chat_type": bad_type, "synthetic": False}, message="dm only")
        assert exc.value.code == "DM_ONLY"

    with pytest.raises(tp.AdapterError) as exc_missing:
        tp.require_dm_only({"synthetic": False}, message="dm only")
    assert exc_missing.value.code == "DM_ONLY"

    for bad_syn in (True, "true", "false", 1, 0):
        with pytest.raises(tp.AdapterError) as exc_syn:
            tp.require_dm_only({"chat_type": "direct", "synthetic": bad_syn}, message="no synthetic")
        assert exc_syn.value.code == "DM_ONLY"


def test_append_audit_jsonl_normal_and_oserror_nonfatal(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "audit.jsonl"
    rec = {"action": "po_confirm", "doc_no": "PO001"}
    warn = tp.append_audit_jsonl(log_file, rec)
    assert warn is None
    assert "ts" not in rec  # caller dict not mutated
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["doc_no"] == "PO001"
    assert parsed["ts"].endswith("Z")

    # Pointing at an existing directory triggers OSError -> returns warning string, never raises
    dir_path = tmp_path / "is_a_dir"
    dir_path.mkdir()
    warn2 = tp.append_audit_jsonl(dir_path, {"doc_no": "PO002"})
    assert isinstance(warn2, str) and "Audit log append failed" in warn2


def test_run_exec_cli_modes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def _desc() -> dict[str, Any]:
        return {"tools": [{"name": "demo_tool"}]}

    def _handle(req: dict[str, Any]) -> dict[str, Any]:
        mode = req.get("mode")
        if mode == "adapter_err":
            raise tp.AdapterError("BAD_INPUT", "bad input", details={"field": "x"})
        if mode == "boom":
            raise RuntimeError("unexpected boom")
        return {"ok": True, "echo": req.get("arguments")}

    # --describe
    assert tp.run_exec_cli(_desc, _handle, argv=["--describe"]) == 0
    assert json.loads(capsys.readouterr().out) == {"tools": [{"name": "demo_tool"}]}

    # Happy stdin JSON
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"arguments": {"a": 1}})))
    assert tp.run_exec_cli(_desc, _handle, argv=[]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "echo": {"a": 1}}

    # AdapterError
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"mode": "adapter_err"})))
    assert tp.run_exec_cli(_desc, _handle, argv=[]) == 1
    out_err = json.loads(capsys.readouterr().out)
    assert out_err == {
        "ok": False,
        "error_code": "BAD_INPUT",
        "error": "bad input",
        "details": {"field": "x"},
    }

    # Malformed JSON -> INVALID_REQUEST
    monkeypatch.setattr("sys.stdin", io.StringIO("{broken"))
    assert tp.run_exec_cli(_desc, _handle, argv=[]) == 1
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["ok"] is False and out_bad["error_code"] == "INVALID_REQUEST"

    # Unexpected error -> INTERNAL_ERROR
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"mode": "boom"})))
    assert tp.run_exec_cli(_desc, _handle, argv=[]) == 1
    out_int = json.loads(capsys.readouterr().out)
    assert out_int["ok"] is False and out_int["error_code"] == "INTERNAL_ERROR"


# ---------------------------------------------------------------------------
# adapters/erp/_erp_cli.py
# ---------------------------------------------------------------------------


def test_erp_cli_resolve_database() -> None:
    assert erp_cli.resolve_database(None) == "newnuvo"
    assert erp_cli.resolve_database("") == "newnuvo"
    assert erp_cli.resolve_database("  HangKa ") == "hangka"

    for bad in (0, False, ["newnuvo"], "unknown_db"):
        with pytest.raises(tp.AdapterError) as exc:
            erp_cli.resolve_database(bad)
        assert exc.value.code == "INVALID_DATABASE"


def test_erp_cli_resolve_erp_bh_strict_and_wecom_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # From caller["account"]
    assert erp_cli.resolve_erp_bh({"principal": "dws:1", "account": {"newnuvo": "yaohu"}}, "newnuvo") == "yaohu"
    assert erp_cli.resolve_erp_bh({"principal": "dws:1", "account": {"*": "mll"}}, "hangka") == "mll"

    # From caller["accounts"]["erp"]
    assert (
        erp_cli.resolve_erp_bh({"principal": "dws:1", "accounts": {"erp": {"newnuvo": "clj"}}}, "newnuvo")
        == "clj"
    )

    # Zero None -> "None" bugs
    with pytest.raises(tp.AdapterError) as exc_none:
        erp_cli.resolve_erp_bh({"principal": "dws:1", "account": {"newnuvo": None}}, "newnuvo")
    assert exc_none.value.code == "UNBOUND_ERP_ACCOUNT"

    # Non-string values rejected
    for bad_val in (True, 123, ["yaohu"]):
        with pytest.raises(tp.AdapterError) as exc_type:
            erp_cli.resolve_erp_bh({"principal": "dws:1", "account": {"newnuvo": bad_val}}, "newnuvo")
        assert exc_type.value.code == "INVALID_ERP_ACCOUNT"

    # Bare string account rejected as ambiguous
    with pytest.raises(tp.AdapterError) as exc_str:
        erp_cli.resolve_erp_bh({"principal": "dws:1", "account": "yaohu"}, "newnuvo")
    assert exc_str.value.code == "AMBIGUOUS_ACCOUNT_BINDING"

    # Standalone CLI fallback to erp-wecom-map.json (only when caller has NO gateway account/accounts claims)
    map_file = tmp_path / "erp-wecom-map.json"
    map_file.write_text(
        json.dumps(
            {
                "dws:200": {"newnuvo": "ygt", "hangka": None},
                "dws:250": {"newnuvo": "ygt", "hangka": "hk_op"},
                "300": "zly",
                "dws:400": None,
                "dws:500": {"newnuvo": 999},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NUVO_ERP_WECOM_MAP", str(map_file))

    assert erp_cli.resolve_erp_bh({"principal": "dws:200"}, "newnuvo") == "ygt"
    with pytest.raises(tp.AdapterError) as exc_hk:
        erp_cli.resolve_erp_bh({"principal": "dws:200"}, "hangka")
    assert exc_hk.value.code == "UNBOUND_ERP_ACCOUNT"

    # Gateway callers with "account" or "accounts" NEVER fall back to erp-wecom-map.json
    with pytest.raises(tp.AdapterError) as exc_no_fb_db:
        erp_cli.resolve_erp_bh(
            {"principal": "dws:250", "account": {"newnuvo": "ygt"}},
            "hangka",
        )
    assert exc_no_fb_db.value.code == "UNBOUND_ERP_ACCOUNT"

    with pytest.raises(tp.AdapterError) as exc_no_fb_empty:
        erp_cli.resolve_erp_bh(
            {"principal": "dws:250", "account": None, "accounts": {}},
            "newnuvo",
        )
    assert exc_no_fb_empty.value.code == "UNBOUND_ERP_ACCOUNT"

    # Bare string entry in erp-wecom-map.json rejected as AMBIGUOUS_ACCOUNT_BINDING
    with pytest.raises(tp.AdapterError) as exc_bare_map:
        erp_cli.resolve_erp_bh({"principal": "dws:300", "contact_id": "300"}, "newnuvo")
    assert exc_bare_map.value.code == "AMBIGUOUS_ACCOUNT_BINDING"

    with pytest.raises(tp.AdapterError) as exc_null_map:
        erp_cli.resolve_erp_bh({"principal": "dws:400"}, "newnuvo")
    assert exc_null_map.value.code == "UNBOUND_ERP_ACCOUNT"

    with pytest.raises(tp.AdapterError) as exc_bad_map:
        erp_cli.resolve_erp_bh({"principal": "dws:500"}, "newnuvo")
    assert exc_bad_map.value.code == "INVALID_ERP_ACCOUNT"


def test_erp_cli_validators_and_encoding() -> None:
    assert erp_cli.validate_bool("commit", None, default=False) is False
    assert erp_cli.validate_bool("commit", True) is True
    for bad_bool in ("true", 1, 0, []):
        with pytest.raises(tp.AdapterError) as exc:
            erp_cli.validate_bool("commit", bad_bool)
        assert exc.value.code == "INVALID_ARG"

    assert erp_cli.validate_note("姚虎私聊确认采购订单") == "姚虎私聊确认采购订单"
    for bad_note in (
        None,
        123,
        "",
        "abc",
        "-Database",
        "ok..path",
        "ok\x00null",
        "ok;drop",
        "ok~sep",
        "ok--sql",
        "ok/*sql*/",
    ):
        with pytest.raises(tp.AdapterError) as exc_n:
            erp_cli.validate_note(bad_note)
        assert exc_n.value.code == "INVALID_ARG", f"expected INVALID_ARG for {bad_note!r}"

    with pytest.raises(tp.AdapterError) as exc_enc:
        erp_cli.validate_note("姚虎确认 ✅")
    assert exc_enc.value.code == "INVALID_ENCODING"

    with pytest.raises(tp.AdapterError) as exc_len:
        erp_cli.validate_note("测" * 101)
    assert exc_len.value.code == "FIELD_TOO_LONG"

    assert erp_cli.sql_ascii_expr("") == "''"
    assert erp_cli.sql_ascii_expr("A'B新") == "'A''B'+NCHAR(26032)"

    b64 = erp_cli.encode_json_b64({"k": "v"})
    assert json.loads(base64.b64decode(b64).decode("utf-8")) == {"k": "v"}

    with pytest.raises(tp.AdapterError) as exc_big:
        erp_cli.encode_json_b64({"blob": "x" * erp_cli.MAX_B64_CHARS})
    assert exc_big.value.code == "PAYLOAD_TOO_LARGE"


def test_erp_cli_parse_sentinel_rows_and_subprocess_wrappers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = (
        "row_text\n"
        "NUVO_PO~CG26001~供应商A~新单~END\n"
        "NUVO_PO~CG26002~供应商B~新单~END\n"
        "NUVO_PO_DONE~END\n"
    )
    rows = erp_cli.parse_sentinel_rows(
        stdout,
        row_prefix="NUVO_PO~",
        row_suffix="~END",
        done_marker="NUVO_PO_DONE~END",
        expected_cols=3,
    )
    assert rows == [["CG26001", "供应商A", "新单"], ["CG26002", "供应商B", "新单"]]

    # Also works when row_prefix omits trailing '~'
    rows2 = erp_cli.parse_sentinel_rows(stdout, row_prefix="NUVO_PO", expected_cols=3)
    assert rows2 == rows

    # Missing DONE marker fails closed
    with pytest.raises(tp.AdapterError) as exc_done:
        erp_cli.parse_sentinel_rows(
            "NUVO_PO~CG26001~供应商A~新单~END\n",
            row_prefix="NUVO_PO~",
            done_marker="NUVO_PO_DONE~END",
        )
    assert exc_done.value.code == "ERP_QUERY_INCOMPLETE"

    # Wrong column count fails closed
    with pytest.raises(tp.AdapterError) as exc_cols:
        erp_cli.parse_sentinel_rows(stdout, row_prefix="NUVO_PO~", expected_cols=4)
    assert exc_cols.value.code == "ERP_PARSE_ERROR"

    # Missing suffix fails closed
    with pytest.raises(tp.AdapterError) as exc_suf:
        erp_cli.parse_sentinel_rows("NUVO_PO~CG26001~BAD\n", row_prefix="NUVO_PO~")
    assert exc_suf.value.code == "ERP_PARSE_ERROR"

    # Permission denied in stdout fails with ERP_PERMISSION_DENIED
    with pytest.raises(tp.AdapterError) as exc_perm:
        erp_cli.parse_sentinel_rows("[denied] no menu 010708", row_prefix="NUVO_PO~")
    assert exc_perm.value.code == "ERP_PERMISSION_DENIED"

    # erp_query & erp_exec wrap run_powershell cleanly
    (tmp_path / "erp.ps1").write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("NUVO_ERP_ROOT", str(tmp_path))
    captured: list[list[str]] = []

    def _fake_ps(script: Path, args: list[str], *, timeout_sec: float = 30.0) -> tuple[int, str, str]:
        captured.append(args)
        return 0, "NUVO_PO~CG26001~OK~END\n", ""

    monkeypatch.setattr(erp_cli, "run_powershell", _fake_ps)
    q_out = erp_cli.erp_query(tmp_path / "sess.json", "newnuvo", "SELECT 1")
    assert "CG26001" in q_out
    assert captured[0][0] == "query"

    e_out = erp_cli.erp_exec("po-status", ["-StockNo", "CG26001"])
    assert "CG26001" in e_out
    assert captured[1] == ["po-status", "-StockNo", "CG26001"]


def test_run_powershell_timeout_and_oserror_sanitized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_sql = "SELECT secret_col FROM dbo.secret_table WHERE pw='TOP_SECRET_SQL'"
    script = tmp_path / "erp.ps1"

    def _raise_timeout(cmd: list[str], **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=12.5)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    with pytest.raises(tp.AdapterError) as exc_to:
        erp_cli.run_powershell(script, ["query", "-Sql", secret_sql], timeout_sec=12.5)
    assert exc_to.value.code == "EXEC_TIMEOUT"
    assert secret_sql not in exc_to.value.message
    assert str(script) not in exc_to.value.message

    def _raise_oserror(cmd: list[str], **_kwargs: Any) -> Any:
        raise FileNotFoundError(2, "No such file or directory", cmd[0])

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    with pytest.raises(tp.AdapterError) as exc_os:
        erp_cli.run_powershell(script, ["query", "-Sql", secret_sql], timeout_sec=12.5)
    assert exc_os.value.code == "ERP_EXEC_ERROR"
    assert secret_sql not in exc_os.value.message
    assert str(script) not in exc_os.value.message


def test_run_two_phase_transition_lifecycle_and_fast_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-transition-secret-999")
    audit_log = tmp_path / "po-audit.jsonl"
    guard = tp.TwoPhaseGuard(prefix="ppo", used_store_path=tmp_path / ".used-po.json")
    spec = erp_cli.TransitionSpec(
        prefix="ppo",
        menu_cdbh="010708",
        guard=guard,
        audit_log_path=audit_log,
        dm_only_commit=True,
    )

    state_holder = {"status": "新单"}
    session_calls = 0

    def _ensure(bh: str, db: str) -> Path:
        nonlocal session_calls
        session_calls += 1
        return tmp_path / f"erp-{bh}-{db}.json"

    def _validate(args: dict[str, Any], database: str, bh: str) -> dict[str, Any]:
        return {"stock_no": str(args["stock_no"])}

    def _fetch_state(sess: Path, database: str, bh: str, validated: dict[str, Any]) -> dict[str, Any]:
        return {"stock_no": validated["stock_no"], "status": state_holder["status"]}

    def _digest_payload(
        caller: dict[str, Any],
        database: str,
        bh: str,
        validated: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "principal": caller.get("principal"),
            "database": database,
            "bh": bh,
            "stock_no": validated["stock_no"],
            "pre_status": state["status"],
        }

    def _exec(
        sess: Path,
        database: str,
        bh: str,
        validated: dict[str, Any],
        state: dict[str, Any],
        *,
        commit: bool,
        note: str,
    ) -> dict[str, Any]:
        return {"committed": commit, "note": note}

    def _format(**kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "mode": "committed" if kw["commit"] else "dry_run",
            "preview_token": kw["preview_token"],
            "audit_warning": kw["audit_warning"],
            "exec": kw["exec_result"],
        }

    # 1. Dry-run mints token
    r1 = erp_cli.run_two_phase_transition(
        spec,
        args={"stock_no": "CG26001", "commit": False},
        caller=_caller(run_id="turn-1"),
        validate_fn=_validate,
        fetch_state_fn=_fetch_state,
        build_digest_payload_fn=_digest_payload,
        exec_fn=_exec,
        format_result_fn=_format,
        ensure_session_fn=_ensure,
        now_ts=1_700_000_000,
    )
    assert r1["ok"] is True and r1["mode"] == "dry_run"
    tok = r1["preview_token"]
    assert tok.startswith("ppo.")
    assert session_calls == 1

    # 1b. Non-string preview_token rejected cleanly as INVALID_ARG before session/guard
    for bad_token in (123, True, ["ppo.abc"]):
        with pytest.raises(tp.AdapterError) as exc_tok_type:
            erp_cli.run_two_phase_transition(
                spec,
                args={"stock_no": "CG26001", "commit": True, "preview_token": bad_token, "note": "姚虎确认提交"},
                caller=_caller(run_id="turn-2"),
                validate_fn=_validate,
                fetch_state_fn=_fetch_state,
                build_digest_payload_fn=_digest_payload,
                exec_fn=_exec,
                format_result_fn=_format,
                ensure_session_fn=_ensure,
                now_ts=1_700_000_005,
            )
        assert exc_tok_type.value.code == "INVALID_ARG"
    assert session_calls == 1

    # 2. Same-turn commit fails BEFORE ensure_session is invoked
    with pytest.raises(tp.AdapterError) as exc_same:
        erp_cli.run_two_phase_transition(
            spec,
            args={"stock_no": "CG26001", "commit": True, "preview_token": tok, "note": "姚虎确认提交"},
            caller=_caller(run_id="turn-1"),
            validate_fn=_validate,
            fetch_state_fn=_fetch_state,
            build_digest_payload_fn=_digest_payload,
            exec_fn=_exec,
            format_result_fn=_format,
            ensure_session_fn=_ensure,
            now_ts=1_700_000_010,
        )
    assert exc_same.value.code == "SAME_TURN_COMMIT_FORBIDDEN"
    assert session_calls == 1

    # 3. Group chat commit fails with DM_ONLY BEFORE ensure_session
    with pytest.raises(tp.AdapterError) as exc_grp:
        erp_cli.run_two_phase_transition(
            spec,
            args={"stock_no": "CG26001", "commit": True, "preview_token": tok, "note": "姚虎确认提交"},
            caller=_caller(run_id="turn-2", chat_type="group"),
            validate_fn=_validate,
            fetch_state_fn=_fetch_state,
            build_digest_payload_fn=_digest_payload,
            exec_fn=_exec,
            format_result_fn=_format,
            ensure_session_fn=_ensure,
            now_ts=1_700_000_020,
        )
    assert exc_grp.value.code == "DM_ONLY"
    assert session_calls == 1

    # 4. Live state drift fails with PREVIEW_MISMATCH
    state_holder["status"] = "已审核"
    with pytest.raises(tp.AdapterError) as exc_drift:
        erp_cli.run_two_phase_transition(
            spec,
            args={"stock_no": "CG26001", "commit": True, "preview_token": tok, "note": "姚虎确认提交"},
            caller=_caller(run_id="turn-2"),
            validate_fn=_validate,
            fetch_state_fn=_fetch_state,
            build_digest_payload_fn=_digest_payload,
            exec_fn=_exec,
            format_result_fn=_format,
            ensure_session_fn=_ensure,
            now_ts=1_700_000_025,
        )
    assert exc_drift.value.code == "PREVIEW_MISMATCH"
    state_holder["status"] = "新单"

    # 5. Valid new-turn commit succeeds and appends audit JSONL
    r2 = erp_cli.run_two_phase_transition(
        spec,
        args={"stock_no": "CG26001", "commit": True, "preview_token": tok, "note": "姚虎确认提交"},
        caller=_caller(run_id="turn-2"),
        validate_fn=_validate,
        fetch_state_fn=_fetch_state,
        build_digest_payload_fn=_digest_payload,
        exec_fn=_exec,
        format_result_fn=_format,
        ensure_session_fn=_ensure,
        now_ts=1_700_000_030,
    )
    assert r2["ok"] is True and r2["mode"] == "committed" and r2["audit_warning"] is None
    audit_lines = [json.loads(line) for line in audit_log.read_text(encoding="utf-8").splitlines()]
    assert len(audit_lines) == 1
    assert audit_lines[0]["menu_cdbh"] == "010708"
    assert audit_lines[0]["operator_bh"] == "yaohu"

    # 6. Replay fails in preflight BEFORE ensure_session
    calls_before = session_calls
    with pytest.raises(tp.AdapterError) as exc_rep:
        erp_cli.run_two_phase_transition(
            spec,
            args={"stock_no": "CG26001", "commit": True, "preview_token": tok, "note": "姚虎重复提交"},
            caller=_caller(run_id="turn-3"),
            validate_fn=_validate,
            fetch_state_fn=_fetch_state,
            build_digest_payload_fn=_digest_payload,
            exec_fn=_exec,
            format_result_fn=_format,
            ensure_session_fn=_ensure,
            now_ts=1_700_000_040,
        )
    assert exc_rep.value.code == "PREVIEW_ALREADY_USED"
    assert session_calls == calls_before


# ---------------------------------------------------------------------------
# adapters/erp/erp_service.py
# ---------------------------------------------------------------------------


def test_erp_service_describe_tools_uniqueness_and_count() -> None:
    desc = erp_service.describe_tools()
    tools = desc["tools"]
    names = [t["name"] for t in tools]
    actions = [t["action"] for t in tools]
    assert names == [
        "check_stock",
        "stock_out_2001",
        "stock_draft",
        "erp_plan_draft",
        "erp_po_confirm_list",
        "erp_po_confirm",
        "erp_mrp_compile_list",
        "erp_mrp_compile",
        "erp_cg_plan_draft",
        "erp_query",
        "erp_kit_check",
        "erp_perm",
        "erp_po",
        "erp_stock_pick",
        "erp_purchase_inbound",
    ]
    assert len(names) == len(set(names)) == 15
    assert len(actions) == len(set(actions)) == 15


def test_erp_service_routing_for_all_tools_and_prefixes(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def _fake_stock(req: dict[str, Any]) -> dict[str, Any]:
        seen.append(("stock", req))
        return {"ok": True, "owner": "stock", "action": req.get("action")}

    def _fake_plan(req: dict[str, Any]) -> dict[str, Any]:
        seen.append(("plan", req))
        return {"ok": True, "owner": "plan", "action": req.get("action")}

    def _fake_po(req: dict[str, Any]) -> dict[str, Any]:
        seen.append(("po", req))
        return {"ok": True, "owner": "po", "action": req.get("action")}

    def _fake_mrp(req: dict[str, Any]) -> dict[str, Any]:
        seen.append(("mrp", req))
        return {"ok": True, "owner": "mrp", "action": req.get("action")}

    monkeypatch.setattr(erp_stock_draft, "handle_request", _fake_stock)
    monkeypatch.setattr(erp_plan_draft, "handle_request", _fake_plan)
    monkeypatch.setattr(erp_po_confirm, "handle_request", _fake_po)
    monkeypatch.setattr(erp_mrp_compile, "handle_request", _fake_mrp)
    monkeypatch.setattr(erp_service, "TOOL_ROUTER", erp_service._build_router())

    cases = [
        ({"tool": "mcp__erp__check_stock", "arguments": {}, "caller": {}}, "stock", "check_stock"),
        ({"action": "check_stock", "arguments": {}, "caller": {}}, "stock", "check_stock"),
        ({"tool": "mcp__erp__stock_out_2001", "arguments": {}, "caller": {}}, "stock", "stock_out_2001"),
        ({"tool": "mcp__erp__stock_draft", "action": "mcp__erp__stock_draft", "arguments": {}, "caller": {}}, "stock", "stock_draft"),
        ({"tool": "mcp__erp__erp_plan_draft", "arguments": {}, "caller": {}}, "plan", "erp_plan_draft"),
        ({"tool": "mcp__erp_plan__erp_plan_draft", "arguments": {}, "caller": {}}, "plan", "erp_plan_draft"),
        ({"action": "erp_plan_draft", "arguments": {}, "caller": {}}, "plan", "erp_plan_draft"),
        ({"action": "draft", "arguments": {}, "caller": {}}, "plan", "erp_plan_draft"),
        ({"tool": "mcp__erp__erp_po_confirm_list", "arguments": {}, "caller": {}}, "po", "erp_po_confirm_list"),
        ({"action": "erp_po_confirm_list", "arguments": {}, "caller": {}}, "po", "erp_po_confirm_list"),
        ({"tool": "mcp__erp__erp_po_confirm", "arguments": {}, "caller": {}}, "po", "erp_po_confirm"),
        ({"action": "erp_po_confirm", "arguments": {}, "caller": {}}, "po", "erp_po_confirm"),
        ({"tool": "mcp__erp__erp_mrp_compile_list", "arguments": {}, "caller": {}}, "mrp", "erp_mrp_compile_list"),
        ({"action": "erp_mrp_compile_list", "arguments": {}, "caller": {}}, "mrp", "erp_mrp_compile_list"),
        ({"tool": "mcp__erp__erp_mrp_compile", "arguments": {}, "caller": {}}, "mrp", "erp_mrp_compile"),
        ({"action": "erp_mrp_compile", "arguments": {}, "caller": {}}, "mrp", "erp_mrp_compile"),
    ]
    for req, expected_owner, expected_action in cases:
        res = erp_service.handle_request(req)
        assert res == {"ok": True, "owner": expected_owner, "action": expected_action}

    with pytest.raises(tp.AdapterError) as exc:
        erp_service.handle_request({"tool": "mcp__erp__nonexistent", "arguments": {}, "caller": {}})
    assert exc.value.code == "UNKNOWN_ACTION"


def test_erp_service_cli_subprocess_describe_and_child_error() -> None:
    repo = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    pulsar_path = str(repo.parent / "pulsar")
    env["PYTHONPATH"] = (
        f"{pulsar_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pulsar_path
    )
    proc = subprocess.run(
        [sys.executable, str(repo / "adapters" / "erp" / "erp_service.py"), "--describe"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert [t["name"] for t in parsed["tools"]] == [
        "check_stock",
        "stock_out_2001",
        "stock_draft",
        "erp_plan_draft",
        "erp_po_confirm_list",
        "erp_po_confirm",
        "erp_mrp_compile_list",
        "erp_mrp_compile",
        "erp_cg_plan_draft",
        "erp_query",
        "erp_kit_check",
        "erp_perm",
        "erp_po",
        "erp_stock_pick",
        "erp_purchase_inbound",
    ]

    # Child AdapterError (e.g. UNBOUND_ERP_ACCOUNT from erp_stock_draft) serializes cleanly
    proc_err = subprocess.run(
        [sys.executable, str(repo / "adapters" / "erp" / "erp_service.py")],
        input=json.dumps({"tool": "mcp__erp__check_stock", "arguments": {}, "caller": {}}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=15,
    )
    assert proc_err.returncode == 1
    err_json = json.loads(proc_err.stdout)
    assert err_json["ok"] is False
    assert err_json["error_code"] == "UNBOUND_ERP_ACCOUNT"


def test_decode_ps_bytes_preserves_gbk_with_truncated_sql2000_byte():
    """Live SQL Server 2000 varchar rows can contain an orphan GBK lead byte; must not corrupt all other rows."""
    from adapters._common import decode_ps_bytes

    # Valid GBK rows + an orphan 0x81 byte before newline (invalid in both UTF-8 and GB18030)
    raw_gbk = "艾睿（中国）电子贸易有限公司|叶贵桃|新单|".encode("gb18030") + b"\x81\n" + "|采购员确认".encode("gb18030")
    decoded = decode_ps_bytes(raw_gbk)
    assert "艾睿（中国）电子贸易有限公司" in decoded
    assert "叶贵桃" in decoded
    assert "新单" in decoded
    assert "采购员确认" in decoded
    assert decoded.count("\ufffd") == 1

    # Valid UTF-8 with one invalid byte still prefers UTF-8
    raw_u8 = "艾睿（中国）电子贸易有限公司|叶贵桃|新单|".encode() + b"\xff" + "|采购员确认".encode()
    decoded_u8 = decode_ps_bytes(raw_u8)
    assert "艾睿（中国）电子贸易有限公司" in decoded_u8
    assert "采购员确认" in decoded_u8
    assert decoded_u8.count("\ufffd") == 1


def test_two_phase_guard_missing_run_id_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-two-phase-secret-12345")
    guard = tp.TwoPhaseGuard(prefix="ppo", used_store_path=tmp_path / ".used.json")
    payload = {"doc_no": "PO20260099"}

    token = guard.mint(payload, {"principal": "dws:1"}, now_ts=1_700_000_000)
    fp = guard.token_fingerprint(token)
    minted = tp.load_json_dict(guard.minted_store_path)
    assert minted[fp]["missing_run_id"] is True
    assert minted[fp]["run_id"] == ""

    with pytest.raises(tp.AdapterError) as exc_pre:
        guard.preflight_commit_guard(token, _caller(run_id="turn-2"), now_ts=1_700_000_010)
    assert exc_pre.value.code == "SAME_TURN_COMMIT_FORBIDDEN"

    with pytest.raises(tp.AdapterError) as exc_con:
        guard.consume(token, payload, _caller(run_id="turn-2"), now_ts=1_700_000_010)
    assert exc_con.value.code == "SAME_TURN_COMMIT_FORBIDDEN"

    # Missing commit run_id fails closed even when token fingerprint is absent from minted store
    tok_clean = guard.mint(payload, _caller(run_id="turn-1"), now_ts=1_700_000_000)
    guard.minted_store_path.unlink()
    with pytest.raises(tp.AdapterError) as exc_no_commit_run:
        guard.preflight_commit_guard(tok_clean, {"principal": "dws:1"}, now_ts=1_700_000_010)
    assert exc_no_commit_run.value.code == "SAME_TURN_COMMIT_FORBIDDEN"


def test_replace_with_retry_and_wecom_map_bridge_schema_no_prefix_strip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src.tmp"
    dst = tmp_path / "dst.json"
    src.write_text('{"ok": true}\n', encoding="utf-8")
    attempts = 0
    real_replace = tp.os.replace

    def _flaky_replace(s: Any, d: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("simulated Windows sharing violation")
        real_replace(s, d)

    monkeypatch.setattr(tp.os, "replace", _flaky_replace)
    monkeypatch.setattr(tp.time, "sleep", lambda _secs: None)
    tp._replace_with_retry(src, dst)
    assert attempts == 3
    assert dst.read_text(encoding="utf-8") == '{"ok": true}\n'

    # Bridge schema + no cross-channel prefix stripping
    map_file = tmp_path / "erp-wecom-map.json"
    map_file.write_text(
        json.dumps(
            {
                "_doc": "erp-wecom-map",
                "by_wecom_id": {
                    "wob_abc12345": {"bh": "clj", "dbs": ["newnuvo"]},
                    "wob_pending1": {"bh": "ask"},
                },
                "dws:exact1": {"newnuvo": "ygt"},
                "bare1": {"newnuvo": "zly"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NUVO_ERP_WECOM_MAP", str(map_file))

    assert erp_cli.resolve_erp_bh({"wecom_id": "wob_abc12345"}, "newnuvo") == "clj"
    assert erp_cli.resolve_erp_bh({"principal": "wecom:wob_abc12345"}, "newnuvo") == "clj"
    with pytest.raises(tp.AdapterError) as exc_db:
        erp_cli.resolve_erp_bh({"wecom_id": "wob_abc12345"}, "hangka")
    assert exc_db.value.code == "UNBOUND_ERP_ACCOUNT"
    with pytest.raises(tp.AdapterError) as exc_ask:
        erp_cli.resolve_erp_bh({"wecom_id": "wob_pending1"}, "newnuvo")
    assert exc_ask.value.code == "UNBOUND_ERP_ACCOUNT"
    # Cross-channel dws: caller MUST NOT strip prefix to hit by_wecom_id or bare legacy keys
    for cross in (
        {"principal": "dws:wob_abc12345"},
        {"principal": "dws:bare1"},
        {"principal": "wecom:exact1"},
    ):
        with pytest.raises(tp.AdapterError) as exc_cross:
            erp_cli.resolve_erp_bh(cross, "newnuvo")
        assert exc_cross.value.code == "UNBOUND_ERP_ACCOUNT"
    assert erp_cli.resolve_erp_bh({"principal": "dws:exact1"}, "newnuvo") == "ygt"


def test_ps1_hardening_invariants_and_encodings() -> None:
    repo = Path(__file__).resolve().parents[1]
    erp_raw = (repo / "services" / "sksoft_erp" / "erp.ps1").read_bytes()
    assert erp_raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in erp_raw
    erp_src = erp_raw[3:].decode("utf-8")

    # Retired legacy direct write verbs must be gone; SMT/stock logic lives in erp_sql.py + tx-plan policy
    erp_sql_src = (repo / "services" / "sksoft_erp" / "erp_sql.py").read_text(encoding="utf-8")
    for retired in (
        "'po-new' {",
        "'po-status' {",
        "'stock-new' {",
        "'po-inbound-new' {",
        "'smt-accept-new' {",
        "'smt-accept-batch' {",
        "'smt-accept-to-1001' {",
    ):
        assert retired not in erp_src
    for policy_op in ("'smt-accept-new'", "'smt-accept-batch'", "'smt-accept-to-1001'"):
        assert policy_op in erp_src
    assert "NUVO_SMT_SPLIT~" in erp_sql_src
    # TDS EOM fail-closed + Show-Result 0xAA/0xAB + DONE=9
    assert "$script:SawEom = $eom" in erp_src
    assert "missing TDS EOM" in erp_src
    assert "if($tok -eq 0xAA -and $sev -gt 10)" in erp_src
    assert "$i += 9" in erp_src
    # SQL guard hardened
    assert "if($c -eq \"'\")" in erp_src
    assert "if($c -eq \"'\" -or $c -eq '\"')" not in erp_src
    assert "SYSXLOGINS|SYSLOGINS" in erp_src
    assert "($u -eq 'SELECT' -and ($allowedAfter -contains $prev))" in erp_src
    assert "Split-SqlStatementsRaw $Sql" in erp_src
    # Test-Permit unified & atomic session write
    assert "AND qx=1 AND ks=1" in erp_src
    assert "Write-TextAtomic $SessionFile" in erp_src
    # Locking & authoritative PO join & po-confirm verification & promote guard (now in erp_sql.py)
    assert "expected_line_count" in erp_sql_src
    assert "expected_total_amount" in erp_sql_src
    assert "expected_total_qty" in erp_sql_src
    assert "detail status already confirmed or closed" in erp_sql_src
    assert "promote=true requires non-empty iqc_inspector" in erp_sql_src
    assert "at most one split line is allowed" in erp_sql_src
    assert 'truncate_cp936(f"少入:{q_reason}", 30)' in erp_sql_src
    assert "if has_price or" in erp_sql_src
    assert "NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN" in erp_sql_src
    assert "WHERE RTRIM(m.stock_no)=" not in erp_src
    assert "WHERE RTRIM(d.plan_no)=" not in erp_src
    assert "WHERE RTRIM(order_no)=" not in erp_src

    bridge_raw = (repo / "services" / "sksoft_erp" / "erp-bridge.ps1").read_bytes()
    assert bridge_raw.startswith(b"\xef\xbb\xbf") and not bridge_raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf")
    assert b"\r\n" in bridge_raw
    assert b"\n" not in bridge_raw.replace(b"\r\n", b"")
    bridge_src = bridge_raw[3:].decode("utf-8")
    assert "$env:NUVO_POWERSHELL_BIN" in bridge_src
    assert "if($cand -and \"$($cand.msgid)\" -eq $MsgId)" in bridge_src
    resolve_block = bridge_src[bridge_src.index("'resolve' {") : bridge_src.index("'bind' {")]
    assert resolve_block.count("Ensure-Host") == 1
    assert resolve_block.index("Get-CachedResolve") < resolve_block.index("Ensure-Host")
    assert "ConvertTo-Json -Depth 5 -Compress" in bridge_src
    assert "ConvertTo-Json -Compress" in bridge_src


def test_sqlite_shared_store_cross_adapter_no_plaintext_and_same_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-sqlite-secret-12345")
    db_path = tmp_path / "preview_tokens.sqlite3"
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(db_path))

    g_plan = tp.TwoPhaseGuard(
        prefix="pplan",
        used_store_path=tp.default_preview_store_path(),
        ttl_sec=300,
        known_prefixes=("pplan", "ppoc", "pqa"),
    )
    g_po = tp.TwoPhaseGuard(
        prefix="ppoc",
        used_store_path=tp.default_preview_store_path(),
        ttl_sec=300,
        known_prefixes=("pplan", "ppoc", "pqa"),
    )
    g_qa = tp.TwoPhaseGuard(
        prefix="pqa",
        used_store_path=tp.default_preview_store_path(),
        ttl_sec=300,
        known_prefixes=("pplan", "ppoc", "pqa"),
        require_run_id=False,
    )
    assert g_plan.minted_store_path == db_path
    assert g_po.used_store_path == db_path

    p1 = {"order": "A"}
    p2 = {"order": "B"}
    p3 = {"qa": "C"}
    t1 = g_plan.mint(p1, _caller(run_id="r1"), now_ts=1_700_000_000)
    t2 = g_po.mint(p2, _caller(run_id="r1"), now_ts=1_700_000_000)
    t3 = g_qa.mint(p3, _caller(run_id="r10"), now_ts=1_700_000_000)
    t3_legacy = g_qa.mint({"qa": "legacy"}, _caller(run_id=None), now_ts=1_700_000_000)

    # Same-turn blocked for strict ERP and for QMS when run_id is present
    with pytest.raises(tp.AdapterError) as exc_s1:
        g_plan.preflight_commit_guard(t1, _caller(run_id="r1"), now_ts=1_700_000_005)
    assert exc_s1.value.code == "SAME_TURN_COMMIT_FORBIDDEN"
    with pytest.raises(tp.AdapterError) as exc_s2:
        g_qa.consume(t3, p3, _caller(run_id="r10"), now_ts=1_700_000_005)
    assert exc_s2.value.code == "SAME_TURN_COMMIT_FORBIDDEN"
    # Dropping run_id on commit cannot bypass a run_id recorded at mint time
    with pytest.raises(tp.AdapterError) as exc_s3:
        g_qa.consume(t3, p3, _caller(run_id=""), now_ts=1_700_000_005)
    assert exc_s3.value.code == "SAME_TURN_COMMIT_FORBIDDEN"

    # Cross-prefix token rejected
    with pytest.raises(tp.AdapterError) as exc_x:
        g_plan.consume(t2, p2, _caller(run_id="r2"), now_ts=1_700_000_005)
    assert exc_x.value.code == "PREVIEW_MISMATCH"

    # Consume all three in new turns (plus legacy QMS without run_id)
    g_plan.consume(t1, p1, _caller(run_id="r2"), now_ts=1_700_000_010)
    g_po.consume(t2, p2, _caller(run_id="r2"), now_ts=1_700_000_010)
    g_qa.consume(t3, p3, _caller(run_id="r11"), now_ts=1_700_000_010)
    g_qa.consume(t3_legacy, {"qa": "legacy"}, _caller(run_id=None), now_ts=1_700_000_010)

    # Verify WAL + schema + SHA-256 hashes only (no plaintext token anywhere in DB)
    conn = sqlite3.connect(str(db_path))
    try:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal).lower() == "wal"
        minted_rows = conn.execute("SELECT token_hash, scope, run_id, expires_at FROM minted_tokens").fetchall()
        used_rows = conn.execute("SELECT token_hash, scope, expires_at FROM used_tokens").fetchall()
    finally:
        conn.close()

    assert {r[1] for r in minted_rows} == {"pplan", "ppoc", "pqa"}
    assert {r[1] for r in used_rows} == {"pplan", "ppoc", "pqa"}
    assert len(used_rows) == 4
    raw_bytes = db_path.read_bytes()
    for tok in (t1, t2, t3, t3_legacy):
        assert tok.encode("utf-8") not in raw_bytes
        expected_hash = tp.hash_preview_token(tok)
        assert len(expected_hash) == 64
        assert any(r[0] == expected_hash for r in used_rows)

    # Replay rejected
    with pytest.raises(tp.AdapterError) as exc_rep:
        g_po.consume(t2, p2, _caller(run_id="r3"), now_ts=1_700_000_020)
    assert exc_rep.value.code == "PREVIEW_ALREADY_USED"


def test_sqlite_atomic_concurrent_single_consume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-sqlite-race-secret-999")
    db_path = tmp_path / "race.sqlite3"
    guard = tp.TwoPhaseGuard(prefix="pplan", used_store_path=db_path, ttl_sec=300)
    payload = {"doc": "RACE-001"}
    token = guard.mint(payload, _caller(run_id="mint-turn"), now_ts=1_700_000_000)

    n_threads = 12
    barrier = threading.Barrier(n_threads)
    results: list[str] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        local_guard = tp.TwoPhaseGuard(prefix="pplan", used_store_path=db_path, ttl_sec=300)
        barrier.wait()
        try:
            local_guard.consume(token, payload, _caller(run_id=f"commit-{idx}"), now_ts=1_700_000_010)
            outcome = "OK"
        except tp.AdapterError as exc:
            outcome = exc.code
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count("OK") == 1
    assert results.count("PREVIEW_ALREADY_USED") == n_threads - 1


def test_sqlite_ttl_cleanup_and_corrupt_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-sqlite-ttl-secret-123")
    db_path = tmp_path / "ttl.sqlite3"
    guard = tp.TwoPhaseGuard(prefix="pplan", used_store_path=db_path, ttl_sec=60)
    t_old = guard.mint({"k": 1}, _caller(run_id="r1"), now_ts=1_000)
    guard.consume(t_old, {"k": 1}, _caller(run_id="r2"), now_ts=1_010)

    # Trigger TTL cleanup on a later check/mint
    t_new = guard.mint({"k": 2}, _caller(run_id="r3"), now_ts=1_200)
    conn = sqlite3.connect(str(db_path))
    try:
        minted_hashes = {r[0] for r in conn.execute("SELECT token_hash FROM minted_tokens").fetchall()}
        used_hashes = {r[0] for r in conn.execute("SELECT token_hash FROM used_tokens").fetchall()}
    finally:
        conn.close()
    assert tp.hash_preview_token(t_old) not in minted_hashes
    assert tp.hash_preview_token(t_old) not in used_hashes
    assert tp.hash_preview_token(t_new) in minted_hashes

    # Corrupt SQLite file fails closed
    bad_db = tmp_path / "corrupt.sqlite3"
    bad_db.write_bytes(b"this is definitely not a sqlite database")
    bad_guard = tp.TwoPhaseGuard(prefix="pplan", used_store_path=bad_db, ttl_sec=60)
    with pytest.raises(tp.AdapterError) as exc_bad:
        bad_guard.mint({"k": 3}, _caller(run_id="r4"), now_ts=1_200)
    assert exc_bad.value.code == "PREVIEW_STORE_ERROR"


def test_default_preview_store_and_legacy_json_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-compat-secret-456")
    monkeypatch.delenv("NUVO_PREVIEW_STORE", raising=False)
    monkeypatch.delenv("NUVO_STATE_DIR", raising=False)

    monkeypatch.setattr(sys, "platform", "win32")
    assert str(tp.default_preview_store_path()) == r"D:\work\erp-state\preview_tokens.sqlite3"

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("NUVO_STATE_DIR", str(tmp_path / "st"))
    assert tp.default_preview_store_path() == tmp_path / "st" / "preview_tokens.sqlite3"

    unified = tmp_path / "custom.sqlite3"
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(unified))
    assert tp.resolve_preview_store_path("NUVO_PLAN_TOKEN_STORE") == unified

    legacy_json = tmp_path / "legacy.json"
    monkeypatch.setenv("NUVO_PLAN_TOKEN_STORE", str(legacy_json))
    assert tp.resolve_preview_store_path("NUVO_PLAN_TOKEN_STORE") == legacy_json
    assert tp.is_sqlite_store_path(legacy_json) is False
    assert tp.is_sqlite_store_path(unified) is True
    assert tp.is_sqlite_store_path(tmp_path / "tokens") is True

    # Legacy JSON env override still uses JSON files end-to-end
    json_guard = tp.TwoPhaseGuard(prefix="pplan", used_store_path=legacy_json)
    tok = json_guard.mint({"legacy": 1}, _caller(run_id="r1"), now_ts=1_700_000_000)
    assert json_guard.minted_store_path == tmp_path / "legacy.minted.json"
    assert json_guard.minted_store_path.is_file()
    json_guard.consume(tok, {"legacy": 1}, _caller(run_id="r2"), now_ts=1_700_000_005)
    assert legacy_json.is_file()


def test_all_12_adapters_default_to_unified_preview_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    unified = tmp_path / "unified.sqlite3"
    legacy_envs = (
        "NUVO_PLAN_TOKEN_STORE",
        "NUVO_ERP_PO_CONFIRM_USED_STORE",
        "NUVO_ERP_PO_CONFIRM_MINTED_STORE",
        "NUVO_ERP_CG_PLAN_USED_STORE",
        "NUVO_ERP_CG_PLAN_MINTED_STORE",
        "NUVO_ERP_MRP_COMPILE_USED_STORE",
        "NUVO_ERP_MRP_COMPILE_MINTED_STORE",
        "NUVO_ERP_STOCK_DRAFT_PREVIEW_STORE",
        "NUVO_ERP_STOCK_PICK_PREVIEW_STORE",
        "NUVO_ERP_PO_PREVIEW_STORE",
        "NUVO_ERP_PURCHASE_INBOUND_PREVIEW_STORE",
        "NUVO_QMS_QA_PREVIEW_STORE",
        "NUVO_QMS_PROCESS_PREVIEW_STORE",
        "NUVO_QMS_TRACKING_PREVIEW_STORE",
        "NUVO_QMS_PATROL_REPLAY_DB",
    )
    for k in legacy_envs:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(unified))

    erp_plan = importlib.import_module("adapters.erp.erp_plan_draft")
    erp_poc = importlib.import_module("adapters.erp.erp_po_confirm")
    erp_cg = importlib.import_module("adapters.erp.erp_cg_plan_draft")
    erp_mrp = importlib.import_module("adapters.erp.erp_mrp_compile")
    erp_stk = importlib.import_module("adapters.erp.erp_stock_draft")
    erp_pick = importlib.import_module("adapters.erp.erp_stock_pick")
    erp_po = importlib.import_module("adapters.erp.erp_po")
    erp_pi = importlib.import_module("adapters.erp.erp_purchase_inbound")
    qms_qa = importlib.import_module("adapters.qms.qms_qa_draft")
    qms_proc = importlib.import_module("adapters.qms.qms_process_write")
    qms_trk = importlib.import_module("adapters.qms.qms_tracking_write")
    qms_pat = importlib.import_module("adapters.qms.qms_patrol_write")

    from types import SimpleNamespace

    dummy_cfg = SimpleNamespace(root_dir=tmp_path)
    guards = [
        erp_plan._make_guard(),
        erp_poc._make_guard(),
        erp_cg._build_guard(),
        erp_mrp._build_guard(),
        erp_stk._make_guard("pstock"),
        erp_pick._make_guard(dummy_cfg),  # type: ignore[arg-type]
        erp_po._make_guard(dummy_cfg),  # type: ignore[arg-type]
        erp_pi._make_guard(dummy_cfg),  # type: ignore[arg-type]
        qms_qa._make_guard("pqa"),
        qms_proc._make_guard(),
        qms_trk._make_guard(),
        qms_pat._make_guard(),
    ]
    assert len(guards) == 12
    for g in guards:
        assert g.used_store_path == unified
        assert g.minted_store_path == unified
        assert g._use_sqlite is True
