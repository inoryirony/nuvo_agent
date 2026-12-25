from __future__ import annotations

import io
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from adapters.erp import erp_plan_draft as mod


def _caller(
    *,
    principal: str = "dws:130626685533395811",
    contact_id: str = "130626685533395811",
    account: Any = None,
    run_id: str = "run-turn-1",
    chat_type: str = "dm",
    synthetic: bool = False,
) -> dict[str, Any]:
    return {
        "principal": principal,
        "contact_id": contact_id,
        "account": {"newnuvo": "clj", "hangka": "clj"} if account is None else account,
        "run_id": run_id,
        "chat_type": chat_type,
        "synthetic": synthetic,
    }


def _fake_preflight(
    existing: list[mod.ExistingOrderLine] | None = None,
    item_status: str = "在生产",
    item_source: str = "M",
):
    def _fn(session_file: Path, database: str, order_no: str, item_nos: list[str]):
        items = {
            code: mod.ItemMasterInfo(
                item_no=code,
                item_name=f"测试产品-{code}",
                xhgg="12V 200W",
                item_source=item_source,
                unit="台",
                item_status=item_status,
            )
            for code in item_nos
        }
        return items, list(existing or [])

    return _fn


def _fake_write(
    *,
    input_man: str = "蔡丽娟",
    status: str = "新单",
    calls: list[dict[str, Any]] | None = None,
):
    def _fn(session_file: Path, database: str, payload: dict[str, Any], *, commit: bool, note: str = ""):
        if calls is not None:
            calls.append({"database": database, "payload": payload, "commit": commit, "note": note})
        return [
            mod.VerifiedInsertedRow(
                order_no=payload["order_no"],
                item_no=it["item_no"],
                item_source="M",
                scsl=str(it["scsl"]),
                jhrq=payload["jhrq"],
                status=status,
                input_man=input_man,
            )
            for it in payload["items"]
        ]

    return _fn


def _base_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "database": "newnuvo",
        "order_no": "PO.P026A09009",
        "jhrq": "2027-01-11",
        "xsgj": "英国",
        "items": [
            {"item_no": "02WB12V161AQ", "scsl": 200, "remark": "彩盒包装"},
            {"item_no": "02WB1A12V1AQ", "scsl": 400},
        ],
        "commit": False,
    }
    args.update(overrides)
    return args


def test_describe_tools_contract() -> None:
    desc = mod.describe_tools()
    tools = desc["tools"]
    assert len(tools) == 1
    tool = tools[0]
    assert tool["name"] == "erp_plan_draft"
    assert tool["action"] == "erp_plan_draft"
    assert tool["lock"] == "erp_plan_draft"
    assert tool["dry_run_when"] == {"commit": False}
    assert tool["inputSchema"]["additionalProperties"] is False


def test_example_configs_align_with_adapter() -> None:
    repo = Path(__file__).resolve().parents[1]
    gw = json.loads((repo / "config" / "tool-gateway.example.json").read_text(encoding="utf-8"))
    perms = json.loads((repo / "config" / "permissions.example.json").read_text(encoding="utf-8"))
    assert "erp_plan" not in gw["services"]
    svc = gw["services"]["erp"]
    assert svc["command"][0] == "python"
    assert svc["command"][-1].endswith("adapters/erp/erp_service.py")
    assert svc["lock"] == "erp_read"
    assert svc["timeout_sec"] >= 120.0
    lock = perms["locks"]["erp_plan_draft"]
    assert lock["allow_groups"] == []
    assert lock["allow_synthetic"] is False
    assert "mcp__erp__erp_plan_draft" in lock["tools"]


def test_dry_run_then_commit_new_turn_and_replay_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-secret-plan-draft-123456")
    monkeypatch.setenv("NUVO_PLAN_TOKEN_STORE", str(tmp_path / "used.json"))
    calls: list[dict[str, Any]] = []

    res1 = mod.handle_request(
        {"action": "draft", "arguments": _base_args(), "caller": _caller(run_id="run-turn-1")},
        ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
        query_preflight_fn=_fake_preflight(),
        run_plan_new_fn=_fake_write(calls=calls),
        today_fn=lambda: date(2026, 12, 16),
        now_ts=1_700_000_000,
    )
    assert res1["ok"] is True
    assert res1["mode"] == "dry_run"
    assert res1["status"] == "新单"
    assert res1["input_man"] == "蔡丽娟"
    assert res1["total_lines"] == 2
    assert res1["total_qty"] == "600"
    assert res1["preview_token"].startswith("pplan.")
    assert calls[-1]["commit"] is False

    # P0-1: Same turn (same run_id) commit MUST be hard-rejected
    with pytest.raises(mod.AdapterError) as exc_same_turn:
        mod.handle_request(
            {
                "action": "draft",
                "arguments": _base_args(
                    commit=True,
                    preview_token=res1["preview_token"],
                    note="蔡丽娟同轮试图绕过确认",
                ),
                "caller": _caller(run_id="run-turn-1"),
            },
            ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
            query_preflight_fn=_fake_preflight(),
            run_plan_new_fn=_fake_write(calls=calls),
            today_fn=lambda: date(2026, 12, 16),
            now_ts=1_700_000_010,
        )
    assert exc_same_turn.value.code == "SAME_TURN_COMMIT_FORBIDDEN"

    # Tampered argument in new turn must fail digest check
    with pytest.raises(mod.AdapterError) as exc_tamper:
        mod.handle_request(
            {
                "action": "draft",
                "arguments": _base_args(
                    commit=True,
                    xsgj="美国",
                    preview_token=res1["preview_token"],
                    note="蔡丽娟私聊确认录入 PO.P026A09009",
                ),
                "caller": _caller(run_id="run-turn-2"),
            },
            ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
            query_preflight_fn=_fake_preflight(),
            run_plan_new_fn=_fake_write(calls=calls),
            today_fn=lambda: date(2026, 12, 16),
            now_ts=1_700_000_060,
        )
    assert exc_tamper.value.code == "PREVIEW_MISMATCH"

    # P2-2: Pre-flight state drift (e.g. item_status changed to 停用 between dry-run & commit) must invalidate token
    with pytest.raises(mod.AdapterError) as exc_drift:
        mod.handle_request(
            {
                "action": "draft",
                "arguments": _base_args(
                    commit=True,
                    preview_token=res1["preview_token"],
                    note="蔡丽娟私聊确认录入 PO.P026A09009",
                ),
                "caller": _caller(run_id="run-turn-2"),
            },
            ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
            query_preflight_fn=_fake_preflight(item_status="停用"),
            run_plan_new_fn=_fake_write(calls=calls),
            today_fn=lambda: date(2026, 12, 16),
            now_ts=1_700_000_060,
        )
    assert exc_drift.value.code == "PREVIEW_MISMATCH"

    # Valid commit in new turn succeeds
    res2 = mod.handle_request(
        {
            "action": "draft",
            "arguments": _base_args(
                commit=True,
                preview_token=res1["preview_token"],
                note="蔡丽娟私聊确认录入 PO.P026A09009",
            ),
            "caller": _caller(run_id="run-turn-2"),
        },
        ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
        query_preflight_fn=_fake_preflight(),
        run_plan_new_fn=_fake_write(calls=calls),
        today_fn=lambda: date(2026, 12, 16),
        now_ts=1_700_000_060,
    )
    assert res2["ok"] is True
    assert res2["mode"] == "committed"
    assert res2["inserted_count"] == 2
    assert calls[-1]["commit"] is True

    # P2-2: Replaying consumed token fails immediately BEFORE even touching preflight (even if ERP now has rows)
    def _boom_preflight(*a: Any, **kw: Any):
        raise AssertionError("preflight should not be invoked for already-used token")

    with pytest.raises(mod.AdapterError) as exc_replay:
        mod.handle_request(
            {
                "action": "draft",
                "arguments": _base_args(
                    commit=True,
                    preview_token=res1["preview_token"],
                    note="重复提交测试",
                ),
                "caller": _caller(run_id="run-turn-3"),
            },
            ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
            query_preflight_fn=_boom_preflight,
            run_plan_new_fn=_fake_write(calls=calls),
            today_fn=lambda: date(2026, 12, 16),
            now_ts=1_700_000_080,
        )
    assert exc_replay.value.code == "PREVIEW_ALREADY_USED"


def test_p0_2_decimal_validation_no_silent_rounding_or_zero() -> None:
    for bad_qty in (0, -5, 0.004, 0.001, 10.126, True, "NaN", "Inf", "1000001"):
        with pytest.raises(mod.AdapterError) as exc:
            mod._parse_decimal("scsl", bad_qty, allow_zero=False, max_val=mod.MAX_QTY, scale="0.01")
        assert exc.value.code == "INVALID_ARG", f"expected INVALID_ARG for {bad_qty!r}"

    for bad_price in (-0.01, 0.00004, True, "NaN"):
        with pytest.raises(mod.AdapterError) as exc:
            mod._parse_decimal("price", bad_price, allow_zero=True, max_val=mod.MAX_PRICE, scale="0.0001")
        assert exc.value.code == "INVALID_ARG"

    assert mod._parse_decimal("scsl", "12.50", allow_zero=False, max_val=mod.MAX_QTY, scale="0.01") == Decimal("12.50")
    assert mod._parse_decimal("price", 0, allow_zero=True, max_val=mod.MAX_PRICE, scale="0.0001") == Decimal("0.0000")

    # xs_money upper bound
    with pytest.raises(mod.AdapterError) as exc_money:
        mod._parse_items([{"item_no": "02WB12V161AQ", "scsl": 1000000, "price": 10000000}])
    assert exc_money.value.code == "INVALID_ARG"


def test_p0_3_and_p1_2_note_and_text_sanitization() -> None:
    # Leading dash (PS argument injection), control chars, semicolon, SQL comments, tilde
    for bad_note in ("-Database", "-Confirm ok", "abc", "ok;drop", "ok--comment", "ok/*x*/", "ok\x07bell", "ok~1234"):
        with pytest.raises(mod.AdapterError) as exc:
            mod._validate_note(bad_note)
        assert exc.value.code == "INVALID_ARG", f"note {bad_note!r} should fail"

    # Non-CP936 emoji
    with pytest.raises(mod.AdapterError) as exc_emoji:
        mod._validate_note("蔡丽娟确认录入 ✅")
    assert exc_emoji.value.code == "INVALID_ENCODING"

    # > 200 GBK bytes (101 Chinese chars = 202 bytes)
    with pytest.raises(mod.AdapterError) as exc_len:
        mod._validate_note("测" * 101)
    assert exc_len.value.code == "FIELD_TOO_LONG"

    # order_no forbidding ~, ;, --, control chars, >20 GBK bytes
    for bad_ord in ("PO~001", "PO;001", "PO--01", "PO/*1*/", "-PO1", "PO\x01A", "PO..1"):
        with pytest.raises(mod.AdapterError) as exc_ord:
            mod._validate_order_no(bad_ord)
        assert exc_ord.value.code == "INVALID_ARG"

    with pytest.raises(mod.AdapterError) as exc_ord_len:
        mod._validate_order_no("订单" * 6)  # 24 GBK bytes
    assert exc_ord_len.value.code == "FIELD_TOO_LONG"


def test_p1_1_parse_plan_new_output_strict_reconciliation() -> None:
    good = (
        "c0\n"
        "NUVO_PLAN_ROW~PO.P026A09009~02WB12V161AQ~M~200.00~2027-01-11~新单~蔡丽娟~END\n"
        "[committed]\n"
    )
    rows = mod.parse_plan_new_output(
        good,
        expected_order_no="PO.P026A09009",
        expected_jhrq="2027-01-11",
        expected_scsl_by_item={"02WB12V161AQ": Decimal("200")},
        committed=True,
    )
    assert len(rows) == 1 and rows[0].input_man == "蔡丽娟"

    # Non-新单 rejected
    with pytest.raises(mod.AdapterError) as exc_st:
        mod.parse_plan_new_output(
            good.replace("新单", "已审核"),
            expected_order_no="PO.P026A09009",
            expected_jhrq="2027-01-11",
            expected_scsl_by_item={"02WB12V161AQ": Decimal("200")},
            committed=True,
        )
    assert exc_st.value.code == "ERP_UNEXPECTED_STATUS"

    # Quantity mismatch rejected
    with pytest.raises(mod.AdapterError) as exc_qty:
        mod.parse_plan_new_output(
            good.replace("200.00", "250.00"),
            expected_order_no="PO.P026A09009",
            expected_jhrq="2027-01-11",
            expected_scsl_by_item={"02WB12V161AQ": Decimal("200")},
            committed=True,
        )
    assert exc_qty.value.code == "ERP_VERIFY_MISMATCH"

    # Error in stderr caught even when stdout looks ok
    with pytest.raises(mod.AdapterError) as exc_err:
        mod.parse_plan_new_output(
            good,
            expected_order_no="PO.P026A09009",
            expected_jhrq="2027-01-11",
            expected_scsl_by_item={"02WB12V161AQ": Decimal("200")},
            committed=True,
            stderr="[error] something failed",
        )
    assert exc_err.value.code == "ERP_WRITE_FAILED"

    # Missing [committed] or mixed with [dry-run] rejected
    with pytest.raises(mod.AdapterError) as exc_unconf:
        mod.parse_plan_new_output(
            good.replace("[committed]", "[dry-run] rolled back"),
            expected_order_no="PO.P026A09009",
            expected_jhrq="2027-01-11",
            expected_scsl_by_item={"02WB12V161AQ": Decimal("200")},
            committed=True,
        )
    assert exc_unconf.value.code == "ERP_WRITE_UNCONFIRMED"


def test_p1_3_parse_preflight_requires_done_sentinel_and_catches_errors() -> None:
    good = (
        "row_text\n"
        "NUVO_PLAN_ITEM~02WB12V161AQ~功放板~12V~M~块~在生产~END\n"
        "NUVO_PLAN_EXIST~PO.P026A09009~OTHER001~50.00~2027-01-11~新单~END\n"
        "NUVO_PLAN_PREFLIGHT_DONE~END\n"
    )
    items, existing = mod.parse_preflight_output(good, ["02WB12V161AQ"])
    assert items["02WB12V161AQ"].item_source == "M"
    assert len(existing) == 1 and existing[0].item_no == "OTHER001"

    # Missing DONE sentinel must NOT silently return empty existing list
    with pytest.raises(mod.AdapterError) as exc_done:
        mod.parse_preflight_output(
            "NUVO_PLAN_ITEM~02WB12V161AQ~功放板~12V~M~块~在生产~END\n",
            ["02WB12V161AQ"],
        )
    assert exc_done.value.code == "ERP_QUERY_INCOMPLETE"

    # SQL Msg error in stdout/stderr rejected
    with pytest.raises(mod.AdapterError) as exc_msg:
        mod.parse_preflight_output("Msg 208, Level 16, State 1", ["02WB12V161AQ"])
    assert exc_msg.value.code == "ERP_QUERY_ERROR"


def test_p1_4_payload_size_guard_and_b64_note_wire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    big_items = [
        {"item_no": f"ITEM{i:04d}", "scsl": "10", "price": "0", "xs_money": "0", "remark": "测" * 95, "order_mt": "标" * 45}
        for i in range(50)
    ]
    with pytest.raises(mod.AdapterError) as exc_big:
        mod.encode_plan_payload_b64({"order_no": "PO.BIG", "jhrq": "2027-01-11", "items": big_items})
    assert exc_big.value.code == "PAYLOAD_TOO_LARGE"

    # Verify run_plan_new passes note inside UTF-8 -PlanFile JSON and NOT via raw -Note CLI flag
    from adapters.erp import _erp_cli as erp_cli_mod

    captured: list[list[str]] = []
    captured_plans: list[dict[str, object]] = []
    captured_paths: list[Path] = []
    (tmp_path / "erp.ps1").write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("NUVO_ERP_ROOT", str(tmp_path))

    def _fake_ps(script: Path, args: list[str], *, timeout_sec: float = 30.0):
        captured.append(args)
        pf = Path(args[args.index("-PlanFile") + 1])
        captured_paths.append(pf)
        captured_plans.append(json.loads(pf.read_text(encoding="utf-8")))
        return (
            0,
            "NUVO_PLAN_ROW~PO.P026A09009~02WB12V161AQ~M~10.00~2027-01-11~新单~蔡丽娟~END\n[committed]\n",
            "",
        )

    monkeypatch.setattr(erp_cli_mod, "run_powershell", _fake_ps)
    mod.run_plan_new(
        tmp_path / "erp-clj-newnuvo.json",
        "newnuvo",
        {"order_no": "PO.P026A09009", "jhrq": "2027-01-11", "items": [{"item_no": "02WB12V161AQ", "scsl": "10"}]},
        commit=True,
        note="蔡丽娟确认提交测试",
    )
    assert captured[0][0] == "tx-plan"
    assert "-Note" not in captured[0]
    assert captured_plans[0]["op"] == "plan-new"
    assert captured_plans[0]["menu_cdbhs"] == ["010601"]
    assert captured_plans[0]["note"] == "蔡丽娟确认提交测试"
    assert not captured_paths[0].exists()

    # Verify errors leaking tx-plan / -PlanFile / temp paths are sanitized
    def _fail_ps(script: Path, args: list[str], *, timeout_sec: float = 30.0):
        return (1, "", r"[reject] -PlanFile not found: C:\Users\pc\AppData\Local\Temp\nuvo_txplan_abc\tx-plan.json")

    monkeypatch.setattr(erp_cli_mod, "run_powershell", _fail_ps)
    with pytest.raises(mod.AdapterError) as exc_leak:
        mod.run_plan_new(
            tmp_path / "erp-clj-newnuvo.json",
            "newnuvo",
            {"order_no": "PO.P026A09009", "jhrq": "2027-01-11", "items": [{"item_no": "02WB12V161AQ", "scsl": "10"}]},
            commit=False,
        )
    assert "tx-plan" not in exc_leak.value.message
    assert "-PlanFile" not in exc_leak.value.message
    assert "Temp" not in exc_leak.value.message


def test_p2_1_account_database_and_unknown_top_level_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-secret-plan-draft-123456")

    # null in account dict must NOT become "None"
    with pytest.raises(mod.AdapterError) as exc_null:
        mod.resolve_erp_bh({"principal": "dws:1", "account": {"newnuvo": None}}, "newnuvo")
    assert exc_null.value.code == "UNBOUND_ERP_ACCOUNT"

    # bool in account dict rejected
    with pytest.raises(mod.AdapterError) as exc_bool:
        mod.resolve_erp_bh({"principal": "dws:1", "account": {"newnuvo": True}}, "newnuvo")
    assert exc_bool.value.code == "INVALID_ERP_ACCOUNT"

    # database=0 rejected instead of falling back to newnuvo
    with pytest.raises(mod.AdapterError) as exc_db:
        mod.resolve_database(0)
    assert exc_db.value.code == "INVALID_DATABASE"

    # Unknown top-level argument rejected
    with pytest.raises(mod.AdapterError) as exc_top:
        mod.handle_request(
            {"action": "draft", "arguments": _base_args(status="已审核"), "caller": _caller()},
            ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
            query_preflight_fn=_fake_preflight(),
            run_plan_new_fn=_fake_write(),
        )
    assert exc_top.value.code == "INVALID_ARG"


def test_duplicate_collision_and_append_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-secret-plan-draft-123456")
    monkeypatch.setenv("NUVO_PLAN_TOKEN_STORE", str(tmp_path / "used.json"))

    # Existing same (order_no, item_no) fails closed
    existing_same = [
        mod.ExistingOrderLine("PO.P026A09009", "02WB12V161AQ", "200.00", "2027-01-11", "新单"),
    ]
    with pytest.raises(mod.AdapterError) as exc_dup:
        mod.handle_request(
            {"action": "draft", "arguments": _base_args(), "caller": _caller()},
            ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
            query_preflight_fn=_fake_preflight(existing=existing_same),
            run_plan_new_fn=_fake_write(),
            today_fn=lambda: date(2026, 12, 16),
        )
    assert exc_dup.value.code == "DUPLICATE_PLAN_LINE"

    # Existing DIFFERENT item_no under same order_no succeeds with warning & existing_order_lines
    existing_other = [
        mod.ExistingOrderLine("PO.P026A09009", "02WBOTHER001", "50.00", "2027-01-11", "已审核"),
    ]
    res = mod.handle_request(
        {"action": "draft", "arguments": _base_args(), "caller": _caller()},
        ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
        query_preflight_fn=_fake_preflight(existing=existing_other),
        run_plan_new_fn=_fake_write(),
        today_fn=lambda: date(2026, 12, 16),
    )
    assert res["ok"] is True
    assert len(res["existing_order_lines"]) == 1
    assert any("追加新行" in w for w in res.get("warnings", []))


def test_main_cli_describe_and_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("sys.argv", ["erp_plan_draft.py", "--describe"])
    assert mod.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["tools"][0]["name"] == "erp_plan_draft"

    monkeypatch.setattr("sys.argv", ["erp_plan_draft.py"])
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"action": "unknown", "arguments": {}, "caller": {}})))
    assert mod.main() == 1
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["ok"] is False and err_out["error_code"] == "UNKNOWN_ACTION"


@pytest.mark.parametrize(
    "action_name",
    [
        "draft",
        "erp_plan_draft",
        "mcp__erp__erp_plan_draft",
        "mcp__erp_plan__erp_plan_draft",
    ],
)
def test_handle_request_accepts_unified_erp_action_aliases(
    action_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-secret-plan-draft-123456")
    monkeypatch.setenv("NUVO_PLAN_TOKEN_STORE", str(tmp_path / "used.json"))

    res = mod.handle_request(
        {"action": action_name, "arguments": _base_args(), "caller": _caller(run_id="run-alias")},
        ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
        query_preflight_fn=_fake_preflight(),
        run_plan_new_fn=_fake_write(),
        today_fn=lambda: date(2026, 12, 16),
        now_ts=1_700_000_000,
    )
    assert res["ok"] is True
    assert res["mode"] == "dry_run"


def test_similar_order_no_triggers_fuzzy_duplicate_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-secret-plan-draft-123456")
    monkeypatch.setenv("NUVO_PLAN_TOKEN_STORE", str(tmp_path / "used.json"))

    sql = mod._build_preflight_sql("PO.P026A09009", ["02WB12V161AQ"])
    assert "REPLACE(REPLACE(REPLACE(UPPER(RTRIM(ISNULL(order_no,''))),'O','0'),'I','1'),'L','1')" in sql
    assert "'P0.P026A09009'" in sql

    similar = [
        mod.ExistingOrderLine(
            order_no="PO.PO26A09009",
            item_no="02WB12V161AQ",
            scsl="200.00",
            jhrq="2026-10-09",
            status="已编制",
        )
    ]
    res = mod.handle_request(
        {"action": "draft", "arguments": _base_args(), "caller": _caller(run_id="run-sim")},
        ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
        query_preflight_fn=_fake_preflight(existing=similar),
        run_plan_new_fn=_fake_write(),
        today_fn=lambda: date(2026, 12, 16),
        now_ts=1_700_000_000,
    )
    assert res["ok"] is True
    assert any("疑似重单告警" in w and "PO.PO26A09009" in w for w in res.get("warnings", []))
    assert len(res["similar_order_lines"]) == 1

    # Round-trip commit on a new turn succeeds with post-commit wording
    commit_args = {**_base_args(), "commit": True, "preview_token": res["preview_token"], "note": "蔡丽娟已核对确认非重单"}
    res2 = mod.handle_request(
        {"action": "draft", "arguments": commit_args, "caller": _caller(run_id="run-sim-2")},
        ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
        query_preflight_fn=_fake_preflight(existing=similar),
        run_plan_new_fn=_fake_write(),
        today_fn=lambda: date(2026, 12, 16),
        now_ts=1_700_000_030,
    )
    assert res2["ok"] is True
    assert res2["mode"] == "committed"
    assert any("疑似重单留痕" in w for w in res2.get("warnings", []))


def test_dm_only_and_preflight_tds42_multicolumn_split(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re

    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-secret-plan-draft-123456")
    monkeypatch.setenv("NUVO_PLAN_TOKEN_STORE", str(tmp_path / "used.json"))

    # Group/synthetic commit rejected before touching ERP
    dry = mod.handle_request(
        {"action": "draft", "arguments": _base_args(), "caller": _caller(run_id="t1")},
        ensure_session_fn=lambda bh, db: tmp_path / f"erp-{bh}-{db}.json",
        query_preflight_fn=_fake_preflight(),
        run_plan_new_fn=_fake_write(),
        today_fn=lambda: date(2026, 12, 16),
        now_ts=1_700_000_000,
    )
    for bad_caller in (
        _caller(run_id="t2", chat_type="group"),
        _caller(run_id="t2", synthetic=True),
    ):
        with pytest.raises(mod.AdapterError) as exc_dm:
            mod.handle_request(
                {
                    "action": "draft",
                    "arguments": {
                        **_base_args(),
                        "commit": True,
                        "preview_token": dry["preview_token"],
                        "note": "群聊或合成尝试提交",
                    },
                    "caller": bad_caller,
                },
                ensure_session_fn=lambda *_a: (_ for _ in ()).throw(AssertionError("must not call ERP")),
                query_preflight_fn=_fake_preflight(),
                run_plan_new_fn=_fake_write(),
                today_fn=lambda: date(2026, 12, 16),
                now_ts=1_700_000_030,
            )
        assert exc_dm.value.code == "DM_ONLY"

    # Pre-flight SQL splits into 3 columns each strictly < 255 worst-case CP936 bytes
    sql = mod._build_preflight_sql("PO.P026A09009", ["02WB12V161AQ"])
    assert "AS c1," in sql and "AS c2," in sql and "AS c3" in sql
    branches = sql.split(" UNION ALL ")
    assert len(branches) == 3
    for br in branches[:2]:
        sel = br.split(" FROM ", 1)[0].removeprefix("SELECT ")
        cols = [c for c in re.split(r" AS c\d+(?:,\s*|\s*$)", sel) if c.strip()]
        assert len(cols) == 3
        for col in cols:
            total = 0
            for m in re.finditer(r"NUVO_PLAN_[A-Z]+~|~END|~", col):
                total += len(m.group(0).encode("gbk"))
            for m in re.finditer(r",\s*(\d+)\)", col):
                if "CONVERT(varchar(" in col[max(0, m.start() - 25) : m.start()]:
                    continue
                total += int(m.group(1)) * 2
            for m in re.finditer(r"varchar\((\d+)\)", col):
                total += int(m.group(1))
            if "UPPER(RTRIM(item_no))" in col:
                total += 80
            assert total < 255, f"preflight col worst-case CP936 bytes {total} >= 255: {col}"

    # Tab-joined 3-column output parses cleanly; truncated output fails closed
    tab_out = (
        "c1\tc2\tc3\n"
        "NUVO_PLAN_ITEM~02WB12V161AQ~功放板~\t12V~M~\t块~在生产~END\n"
        "NUVO_PLAN_EXIST~PO.P026A09009~OTHER001~\t50.00~2027-01-11~\t新单~END\n"
        "NUVO_PLAN_PREFLIGHT_DONE~END\t\t\n"
    )
    items, existing = mod.parse_preflight_output(tab_out, ["02WB12V161AQ"])
    assert items["02WB12V161AQ"].item_name == "功放板"
    assert items["02WB12V161AQ"].item_source == "M"
    assert existing[0].item_no == "OTHER001"
    with pytest.raises(mod.AdapterError) as exc_trunc:
        mod.parse_preflight_output(tab_out + "...[truncated]\n", ["02WB12V161AQ"])
    assert exc_trunc.value.code == "ERP_QUERY_INCOMPLETE"
