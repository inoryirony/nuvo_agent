"""End-to-end tests for declarative OA voucher template engine & 4-gate verifier."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from adapters._two_phase import AdapterError  # noqa: E402
from adapters.docs import oa_voucher  # noqa: E402
from scripts.ops import verify_template  # noqa: E402

NEW_PROC_CODE = "PROC-TEST-PURCHASE-REQ-0004"


def _make_fourth_template(*, status: str = "draft", **overrides: Any) -> dict[str, Any]:
    tpl: dict[str, Any] = {
        "template_id": "purchase_request",
        "version": "1.0.0",
        "status": status,
        "process_code": NEW_PROC_CODE,
        "voucher_type": "purchase_request",
        "title": "采购申请单",
        "org_name": "杭州罗孚音响有限公司",
        "page_orientation": "portrait",
        "expected_pages": 1,
        "layout_kind": "generic_kv_table",
        "fields": [
            {"key": "business_id", "label": "审批编号", "kind": "business_id", "required": True, "span": 1},
            {"key": "apply_date", "label": "申请日期", "kind": "date", "required": False, "form_names": ["申请日期"], "span": 1},
            {"key": "dept", "label": "申请部门", "kind": "dept", "required": False, "span": 1},
            {"key": "applicant", "label": "申请人", "kind": "user", "required": True, "span": 1},
            {"key": "reason", "label": "申购事由", "kind": "multiline", "required": True, "form_names": ["申购事由"], "span": 2},
        ],
        "detail_table": {
            "title": "申购明细",
            "form_names": ["申购明细"],
            "required": True,
            "min_rows": 2,
            "show_total": True,
            "total_label": "预估合计",
            "total_column_key": "amount",
            "columns": [
                {"key": "item_name", "label": "物品名称", "match_labels": ["物品名称"], "kind": "text", "align": "left", "width_pct": 40},
                {"key": "qty", "label": "数量", "match_labels": ["数量"], "kind": "text", "align": "center", "width_pct": 18},
                {"key": "amount", "label": "预估金额（元）", "match_labels": ["金额"], "kind": "money", "align": "right", "width_pct": 34},
            ],
        },
        "approval_slots": [
            {"label": "部门主管", "match_keywords": ["部门主管"], "exclude_keywords": []},
            {"label": "总经理", "match_keywords": ["总经理"], "exclude_keywords": ["副总经理"]},
        ],
        "confirmed_by": "徐皓" if status == "active" else "",
        "approved_by_msg_id": "msg_seed_001" if status == "active" else "",
    }
    tpl.update(overrides)
    return tpl


def _make_fourth_detail(*, include_xss: bool = False) -> dict[str, Any]:
    reason = "产线测试工装升级<script>alert(1)</script>" if include_xss else "产线测试工装升级"
    return {
        "processCode": NEW_PROC_CODE,
        "businessId": "202612230001000999",
        "processInstanceId": "InstPurchaseReq00004Test",
        "createTime": 1797990000000,
        "originatorUserid": "123456789012",
        "originatorDeptName": "工程部",
        "status": "COMPLETED",
        "processInstanceResult": "agree",
        "formValueVOS": [
            {"name": "申请日期", "value": "2026-12-23"},
            {"name": "申购事由", "value": reason},
            {
                "name": "申购明细",
                "value": json.dumps(
                    [
                        {
                            "rowValue": [
                                {"label": "物品名称", "value": "示波器探头"},
                                {"label": "数量", "value": "2"},
                                {"label": "预估金额（元）", "value": "1200.50"},
                            ]
                        },
                        {
                            "rowValue": [
                                {"label": "物品名称", "value": "屏蔽线缆"},
                                {"label": "数量", "value": "5"},
                                {"label": "预估金额（元）", "value": "299.50"},
                            ]
                        },
                    ],
                    ensure_ascii=False,
                ),
            },
        ],
        "operationRecords": [
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "223344556677", "showName": "部门主管", "date": 1797991000000, "remark": "同意"},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "334455667788", "showName": "总经理", "date": 1797992000000, "remark": ""},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "445566778899", "showName": "采购复核", "date": 1797993000000, "remark": "已比价"},
        ],
        "tasks": [],
    }


def _names_map() -> dict[str, str]:
    return {
        "123456789012": "张工",
        "223344556677": "李主管",
        "334455667788": "马凌良",
        "445566778899": "叶贵桃",
    }


def _fake_dws_runner(detail: dict[str, Any], names: dict[str, str]) -> oa_voucher.DwsRunner:
    def _run(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        if cmd[1:4] == ["oa", "approval", "detail"]:
            return 0, json.dumps({"errcode": 0, "result": detail}, ensure_ascii=False), ""
        if cmd[1:4] == ["contact", "user", "get"]:
            uid = cmd[cmd.index("--user-id") + 1]
            return (
                0,
                json.dumps(
                    {"success": True, "result": [{"orgEmployeeModel": {"orgUserName": names.get(uid, uid)}}]},
                    ensure_ascii=False,
                ),
                "",
            )
        return 1, "", f"unexpected cmd: {cmd}"

    return _run


def _copy_seed_templates(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("payment.json", "reimbursement.json", "material_issue.json"):
        shutil.copy2(_REPO_ROOT / "templates" / "oa" / name, dest / name)


def test_repo_active_templates_pass_all_active_gate() -> None:
    rc = verify_template.main(["--all-active"])
    assert rc == 0


def test_gate1_blocks_script_disclaimer_traversal_and_bad_org() -> None:
    bad_cases = [
        _make_fourth_template(title="采购<script>alert(1)</script>"),
        _make_fourth_template(title="采购<img src=x onerror=alert(1)>"),
        _make_fourth_template(title="采购<iframe src=x></iframe>"),
        _make_fourth_template(title="采购onerror=alert(1)"),
        _make_fourth_template(title="data:text/html,<p>x</p>"),
        _make_fourth_template(title="javascript:alert(1)"),
        _make_fourth_template(title="../escape"),
        _make_fourth_template(title="采购单（按钉钉审批要素生成）"),
        _make_fourth_template(title="采购单（以原件手填为准）"),
        _make_fourth_template(org_name="未知皮包公司"),
        _make_fourth_template(status="active", confirmed_by="", approved_by_msg_id=""),
        _make_fourth_template(fields=[]),
        _make_fourth_template(require_business_id_in_pdf="false"),
        _make_fourth_template(
            fields=[
                {"key": "a", "label": "A", "kind": "text", "required": False, "span": 1.0},
            ]
        ),
        _make_fourth_template(
            fields=[
                {"key": "u", "label": "大写", "kind": "amount_upper", "required": False, "ext_upper_from": "missing"},
            ]
        ),
        _make_fourth_template(
            fields=[
                {"key": "note", "label": "说明", "kind": "text", "required": False},
                {"key": "u", "label": "大写", "kind": "amount_upper", "required": False, "ext_upper_from": "note"},
            ]
        ),
        _make_fourth_template(
            detail_table={
                "form_names": ["明细"],
                "min_rows": -1,
                "columns": [{"key": "a", "label": "列", "width_pct": 50}],
            }
        ),
        _make_fourth_template(
            detail_table={
                "form_names": ["明细"],
                "show_total": "yes",
                "columns": [{"key": "a", "label": "列", "width_pct": 50}],
            }
        ),
        _make_fourth_template(
            detail_table={
                "form_names": ["明细"],
                "total_column_key": "nope",
                "columns": [{"key": "a", "label": "列", "width_pct": 50}],
            }
        ),
        _make_fourth_template(
            detail_table={
                "form_names": ["明细"],
                "columns": [{"key": "a", "label": "列", "width_pct": float("nan")}],
            }
        ),
        _make_fourth_template(
            detail_table={
                "form_names": ["明细"],
                "columns": [{"key": "a", "label": "列", "width_pct": 0}],
            }
        ),
        _make_fourth_template(
            detail_table={
                "form_names": ["明细"],
                "columns": [{"key": "a", "label": "列", "match_labels": [""]}],
            }
        ),
        _make_fourth_template(
            detail_table={
                "form_names": ["明细"],
                "columns": [{"key": "a", "label": "列", "match_keys": [123]}],
            }
        ),
    ]
    for tpl in bad_cases:
        res = verify_template.gate1_static_check(tpl)
        assert res["ok"] is False, f"Expected Gate 1 failure for {tpl!r}"


def test_gate2_blocks_bare_uid_and_reports_skipped_pdf_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tpl = _make_fourth_template(status="draft")
    detail = _make_fourth_detail(include_xss=True)

    # 1. Missing Chinese name -> rejected (USER_NAME_UNRESOLVED)
    bad_fixture = tmp_path / "bad_fixture.json"
    bad_fixture.write_text(
        json.dumps({"detail": detail, "user_names": {"123456789012": "123456789012"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    res_bad = verify_template.gate2_golden_replay(tpl, fixture_path=bad_fixture, skip_pdf=True)
    assert res_bad["ok"] is False
    assert any("USER_NAME_UNRESOLVED" in e for e in res_bad["errors"])

    # 2. Valid fixture with XSS payload is safely escaped; no PDF renderer reported honestly
    monkeypatch.setattr(verify_template, "_has_pdf_renderer", lambda: False)
    good_fixture = tmp_path / "good_fixture.json"
    good_fixture.write_text(
        json.dumps({"detail": detail, "user_names": _names_map()}, ensure_ascii=False),
        encoding="utf-8",
    )
    out_dir = tmp_path / "preview"
    res_ok = verify_template.gate2_golden_replay(tpl, fixture_path=good_fixture, out_dir=out_dir)
    assert res_ok["ok"] is True
    assert res_ok["pdf_check"] == "skipped_no_renderer"
    html_text = Path(res_ok["html_path"]).read_text(encoding="utf-8")
    assert "<script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "1,500.00" in html_text
    assert "壹仟伍佰元整" in html_text
    assert "其他审批" in html_text
    assert "叶贵桃" in html_text
    assert "123456789012" not in html_text
    assert "@media print" in html_text
    assert "<thead>" in html_text

    # 3. --require-pdf fails closed when renderer unavailable
    res_req_pdf = verify_template.gate2_golden_replay(
        tpl, fixture_path=good_fixture, require_pdf=True
    )
    assert res_req_pdf["ok"] is False


def test_fourth_template_draft_verify_promote_hot_reload_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tpl_dir = tmp_path / "oa"
    _copy_seed_templates(tpl_dir)
    export_dir = tmp_path / "exports"
    cache_file = tmp_path / "oa-user-name-cache.json"

    monkeypatch.setenv("NUVO_OA_TEMPLATES_DIR", str(tpl_dir))
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(export_dir))
    monkeypatch.setenv("NUVO_OA_USER_CACHE_FILE", str(cache_file))
    monkeypatch.delenv("NUVO_OA_VOUCHER_PROCESS_CODES", raising=False)

    tpl_path = tpl_dir / "purchase_request.json"
    tpl_path.write_text(json.dumps(_make_fourth_template(status="draft"), ensure_ascii=False, indent=2), encoding="utf-8")
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(
        json.dumps({"detail": _make_fourth_detail(), "user_names": _names_map()}, ensure_ascii=False),
        encoding="utf-8",
    )

    caller = {"chat_type": "dm", "contact_id": "dws:123456789012", "principal": "ZG", "lane_dir": str(tmp_path / "lane")}
    runner = _fake_dws_runner(_make_fourth_detail(), _names_map())

    # 1. draft / verified / deprecated are strictly invisible in production handle_render
    for hidden_status in ("draft", "verified", "deprecated"):
        tpl_path.write_text(
            json.dumps(_make_fourth_template(status=hidden_status), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        with pytest.raises(AdapterError) as exc:
            oa_voucher.handle_render(
                {"proc_inst_id": "InstPurchaseReq00004Test"},
                caller,
                dws_runner=runner,
                pdf_renderer=lambda h, p, g: 1,
            )
        assert exc.value.code == "PROCESS_CODE_NOT_ALLOWED"

    # Reset back to draft before promote
    tpl_path.write_text(json.dumps(_make_fourth_template(status="draft"), ensure_ascii=False, indent=2), encoding="utf-8")

    # 2. Duplicate active process_code caught by Gate 3
    dup_tpl = _make_fourth_template(
        status="active",
        template_id="dup_pay",
        process_code=oa_voucher.PAYMENT_PROCESS_CODE,
    )
    g3_dup = verify_template.gate3_regression_check(tpl_dir, candidate_template=dup_tpl)
    assert g3_dup["ok"] is False
    assert any("duplicate active process_code" in e for e in g3_dup["errors"])

    # 3. Promote passes Gate 1/2/3, backs up original draft to .history/, and flips active
    monkeypatch.setattr(verify_template, "_has_pdf_renderer", lambda: False)
    promoted = verify_template.promote_template(
        tpl_path,
        confirm_msg_id="msg_confirm_999",
        confirmed_by="徐皓",
        fixture_path=fixture_path,
    )
    assert promoted["ok"] is True
    assert promoted["status"] == "active"
    assert Path(promoted["backup_path"]).is_file()
    assert ".history" in promoted["backup_path"]

    # 4. Hot-reloads IMMEDIATELY without restarting or clearing cache manually
    captured: dict[str, str] = {}

    def _cap_pdf(html_doc: str, pdf_path: Path, png_path: Path) -> int:
        captured["html"] = html_doc
        return 1

    rendered = oa_voucher.handle_render(
        {"proc_inst_id": "InstPurchaseReq00004Test"},
        caller,
        dws_runner=runner,
        pdf_renderer=_cap_pdf,
    )
    assert rendered["ok"] is True
    assert rendered["pdf_path"].endswith("采购申请单_202612230001000999.pdf")
    assert rendered["summary"]["voucher_type"] == "purchase_request"
    assert rendered["summary"]["applicant"] == "张工"
    assert rendered["summary"]["amount_num"] == "1,500.00"
    assert "<h1>采购申请单</h1>" in captured["html"]

    # 5. Explicit NUVO_OA_VOUCHER_PROCESS_CODES intersects fail-closed
    monkeypatch.setenv("NUVO_OA_VOUCHER_PROCESS_CODES", oa_voucher.PAYMENT_PROCESS_CODE)
    with pytest.raises(AdapterError) as exc_env:
        oa_voucher.handle_render(
            {"proc_inst_id": "InstPurchaseReq00004Test"},
            caller,
            dws_runner=runner,
            pdf_renderer=_cap_pdf,
        )
    assert exc_env.value.code == "PROCESS_CODE_NOT_ALLOWED"
    monkeypatch.delenv("NUVO_OA_VOUCHER_PROCESS_CODES", raising=False)

    # 6. Rollback restores previous draft JSON and immediately hides template again
    rolled = verify_template.rollback_template("purchase_request", tpl_dir=tpl_dir)
    assert rolled["ok"] is True
    assert rolled["restored_status"] == "draft"
    assert rolled["archived_backup"].endswith(".rolledback")
    assert Path(rolled["archived_backup"]).is_file()
    assert (tpl_dir / ".history" / ".template-ops.lock").exists()
    with pytest.raises(AdapterError) as exc_after_rb:
        oa_voucher.handle_render(
            {"proc_inst_id": "InstPurchaseReq00004Test"},
            caller,
            dws_runner=runner,
            pdf_renderer=_cap_pdf,
        )
    assert exc_after_rb.value.code == "PROCESS_CODE_NOT_ALLOWED"


def test_promote_requires_fixture_unless_allow_unverified_and_double_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tpl_dir = tmp_path / "oa"
    _copy_seed_templates(tpl_dir)
    tpl_path = tpl_dir / "purchase_request.json"
    v1 = _make_fourth_template(status="draft", version="1.0.0")
    v2 = _make_fourth_template(status="draft", version="1.1.0")
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(
        json.dumps({"detail": _make_fourth_detail(), "user_names": _names_map()}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(verify_template, "_has_pdf_renderer", lambda: False)

    # 1. Promote without fixture or instance_id fails closed by default
    tpl_path.write_text(json.dumps(v1, ensure_ascii=False, indent=2), encoding="utf-8")
    denied = verify_template.promote_template(
        tpl_path, confirm_msg_id="msg_1", confirmed_by="徐皓"
    )
    assert denied["ok"] is False

    # 2. Explicit --allow-unverified succeeds via CLI
    rc_allow = verify_template.main(
        [
            "--promote",
            "--allow-unverified",
            "--template",
            str(tpl_path),
            "--confirm-msg-id",
            "msg_allow",
            "--confirmed-by",
            "徐皓",
        ]
    )
    assert rc_allow == 0
    assert json.loads(tpl_path.read_text(encoding="utf-8"))["status"] == "active"

    # 3. Second promote creates a second backup; double rollback steps v1.1.0 -> v1.0.0
    tpl_path.write_text(json.dumps(v2, ensure_ascii=False, indent=2), encoding="utf-8")
    promoted_v2 = verify_template.promote_template(
        tpl_path,
        confirm_msg_id="msg_2",
        confirmed_by="徐皓",
        fixture_path=fixture_path,
    )
    assert promoted_v2["ok"] is True

    rb1 = verify_template.rollback_template("purchase_request", tpl_dir=tpl_dir)
    assert rb1["ok"] is True
    assert rb1["restored_version"] == "1.1.0"
    assert Path(rb1["archived_backup"]).name.endswith(".rolledback")

    rb2 = verify_template.rollback_template("purchase_request", tpl_dir=tpl_dir)
    assert rb2["ok"] is True
    assert rb2["restored_version"] == "1.0.0"

    # 4. Corrupt/invalid newer backup is rejected without overwriting target
    bad_backup = tpl_dir / ".history" / "purchase_request-v9.9.9-20990101T000000000000Z.json"
    bad_backup.write_text(
        json.dumps(_make_fourth_template(status="active", confirmed_by="", approved_by_msg_id=""), ensure_ascii=False),
        encoding="utf-8",
    )
    rb_bad = verify_template.rollback_template("purchase_request", tpl_dir=tpl_dir)
    assert rb_bad["ok"] is False
    assert json.loads(tpl_path.read_text(encoding="utf-8"))["version"] == "1.0.0"
    assert bad_backup.is_file()


def test_reimbursement_template_flag_and_gate2_without_business_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tpl = json.loads((_REPO_ROOT / "templates" / "oa" / "reimbursement.json").read_text(encoding="utf-8"))
    assert tpl["require_business_id_in_pdf"] is False
    detail = {
        "processCode": oa_voucher.REIMBURSEMENT_PROCESS_CODE,
        "businessId": "202612211628000436058",
        "processInstanceId": "_bswpSEXRiq0PW2h2DsMYw07561797841723",
        "originatorUserid": "014816034226327945",
        "createTime": 1797841723000,
        "status": "COMPLETED",
        "processInstanceResult": "agree",
        "formValueVOS": [
            {
                "id": "TableField-MINGXI",
                "name": "报销明细",
                "value": json.dumps(
                    [
                        {
                            "rowValue": [
                                {"label": "报销内容", "value": "办公用品", "key": "报销类别"},
                                {"label": "金额（元）", "value": "120.0", "key": "MoneyField_1"},
                            ]
                        }
                    ],
                    ensure_ascii=False,
                ),
            }
        ],
        "operationRecords": [],
        "tasks": [],
    }
    fixture = tmp_path / "reimb_fixture.json"
    fixture.write_text(
        json.dumps({"detail": detail, "user_names": {"014816034226327945": "柯尚水"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(verify_template, "_has_pdf_renderer", lambda: True)
    seen_expected: list[str | None] = []

    def _fake_render(_html, _pdf, _png, *, expected_business_id=None, expected_pages=None):
        seen_expected.append(expected_business_id)
        return 1

    monkeypatch.setattr(oa_voucher, "_default_render_pdf_and_png", _fake_render)
    res = verify_template.gate2_golden_replay(tpl, fixture_path=fixture)
    assert res["ok"] is True
    assert res["pdf_check"] == "passed"
    assert seen_expected == [None]
