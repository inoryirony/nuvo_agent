"""Unit & adversarial regression tests for self-service OA voucher template approval workflow."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from adapters._two_phase import AdapterError  # noqa: E402
from adapters.docs import oa_template_workflow as wf, oa_voucher  # noqa: E402
from scripts.ops import sync_oa_template_approvals, verify_template  # noqa: E402

SAMPLE_PCODE = "PROC-TEST-SELFSERVICE-0001"
APPROVAL_PCODE = "PROC-D18FF26E-DF47-4116-B652-7CBABB747227"
USER_UID = "123456789012"
OTHER_UID = "987654321098"
BOSS_UID = "021928301638672783"

USER_NAMES = {
    USER_UID: "叶贵桃",
    OTHER_UID: "徐皓",
    BOSS_UID: "马凌良",
}


def _make_template(
    *,
    template_id: str = "sample_notice",
    process_code: str = SAMPLE_PCODE,
    title: str = "测试通知单",
    version: str = "1.0.0",
    status: str = "draft",
    confirmed_by: str = "",
    approved_by_msg_id: str = "",
) -> dict[str, Any]:
    return {
        "template_id": template_id,
        "version": version,
        "status": status,
        "process_code": process_code,
        "voucher_type": template_id,
        "title": title,
        "org_name": "杭州罗孚音响有限公司",
        "page_orientation": "portrait",
        "expected_pages": 1,
        "layout_kind": "generic_kv_table",
        "fields": [
            {"key": "business_id", "label": "审批编号", "kind": "business_id", "required": True, "span": 1},
            {"key": "applicant", "label": "申请人", "kind": "user", "required": True, "span": 1},
            {"key": "reason", "label": "申请事由", "kind": "multiline", "required": True, "form_names": ["申请事由"], "span": 2},
        ],
        "detail_table": None,
        "approval_slots": [
            {"label": "总经理", "match_keywords": ["总经理"], "exclude_keywords": []},
        ],
        "confirmed_by": confirmed_by,
        "approved_by_msg_id": approved_by_msg_id,
    }


def _make_sample_detail(
    *,
    process_code: str = SAMPLE_PCODE,
    originator: str = USER_UID,
    status: str = "COMPLETED",
    result: str = "agree",
    reason: str = "车间工装夹具采购申请",
) -> dict[str, Any]:
    return {
        "processCode": process_code,
        "businessId": "202612240001000888",
        "processInstanceId": "InstSampleProc00001",
        "createTime": 1798070000000,
        "originatorUserid": originator,
        "originatorDeptName": "工程部",
        "status": status,
        "processInstanceResult": result,
        "formValueVOS": [{"name": "申请事由", "value": reason}],
        "operationRecords": [
            {"type": "START_PROCESS_INSTANCE", "result": "NONE", "userId": originator, "showName": "提交申请"},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": BOSS_UID, "showName": "总经理", "date": "2026-12-24T01:30Z"},
        ],
        "tasks": [],
        "ccUserIds": [],
    }


def _make_dws_runner(
    sample_detail: dict[str, Any] | None = None,
    *,
    approval_process_code: str = APPROVAL_PCODE,
):
    detail = sample_detail or _make_sample_detail()

    def _runner(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        if "approval" in cmd and "detail" in cmd:
            iid = cmd[cmd.index("--instance-id") + 1]
            if iid.startswith("OA_"):
                return 0, json.dumps({"result": {"processCode": approval_process_code}}, ensure_ascii=False), ""
            return 0, json.dumps({"result": detail}, ensure_ascii=False), ""
        if "contact" in cmd and "user" in cmd and "get" in cmd:
            uid = cmd[cmd.index("--user-id") + 1]
            name = USER_NAMES.get(uid, "")
            if not name:
                return 0, json.dumps({"result": []}), ""
            return (
                0,
                json.dumps({"result": [{"orgEmployeeModel": {"orgUserName": name, "depts": [{"deptId": 269922536}]}}]}, ensure_ascii=False),
                "",
            )
        return 1, "", f"unexpected cmd: {cmd}"

    return _runner


def _fake_pdf_renderer(html_doc: str, pdf_path: Path, png_path: Path) -> int:
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4\n%fake\n")
    png_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    return 1


def _configure_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path, Path]:
    base_dir = tmp_path / "base_templates"
    state_dir = tmp_path / "state_templates"
    export_dir = tmp_path / "exports"
    base_dir.mkdir()
    (state_dir / "drafts").mkdir(parents=True)
    (state_dir / "active").mkdir(parents=True)
    monkeypatch.setenv("NUVO_OA_TEMPLATES_DIR", str(base_dir))
    monkeypatch.setenv("NUVO_OA_STATE_TEMPLATES_DIR", str(state_dir))
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(export_dir))
    monkeypatch.setenv("NUVO_OA_USER_CACHE_FILE", str(tmp_path / "user-cache.json"))
    monkeypatch.setenv("NUVO_OA_APPROVAL_PROCESS_CODE", APPROVAL_PCODE)
    oa_voucher._TEMPLATE_CACHE.clear()
    return base_dir, state_dir, export_dir


def test_dual_dir_loading_override_and_conflict(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base_dir, state_dir, _ = _configure_env(monkeypatch, tmp_path)
    base_tpl = _make_template(status="active", confirmed_by="马凌良", approved_by_msg_id="msg_base", version="1.0.0")
    (base_dir / "sample_notice.json").write_text(json.dumps(base_tpl, ensure_ascii=False), encoding="utf-8")

    specs1 = oa_voucher._load_active_templates()
    assert SAMPLE_PCODE in specs1
    assert specs1[SAMPLE_PCODE].title == "测试通知单"

    upgraded = _make_template(
        status="active",
        confirmed_by="马凌良",
        approved_by_msg_id="oa:INST12345678",
        title="测试通知单V2",
        version="2.0.0",
    )
    (state_dir / "active" / "sample_notice.json").write_text(json.dumps(upgraded, ensure_ascii=False), encoding="utf-8")
    specs2 = oa_voucher._load_active_templates()
    assert specs2[SAMPLE_PCODE].title == "测试通知单V2"

    hijack = _make_template(template_id="hijack_notice", status="active", confirmed_by="马凌良", approved_by_msg_id="oa:INSTHIJACK99")
    (state_dir / "active" / "hijack_notice.json").write_text(json.dumps(hijack, ensure_ascii=False), encoding="utf-8")
    assert SAMPLE_PCODE not in oa_voucher._load_active_templates()

    (state_dir / "active" / "hijack_notice.json").unlink()
    switched = _make_template(
        template_id="sample_notice",
        process_code="PROC-TEST-SWITCH-9999",
        status="active",
        confirmed_by="马凌良",
        approved_by_msg_id="oa:INSTSWITCH99",
    )
    (state_dir / "active" / "sample_notice.json").write_text(json.dumps(switched, ensure_ascii=False), encoding="utf-8")
    specs4 = oa_voucher._load_active_templates()
    assert SAMPLE_PCODE not in specs4
    assert "PROC-TEST-SWITCH-9999" not in specs4


def test_propose_guards_and_ownership(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base_dir, state_dir, _ = _configure_env(monkeypatch, tmp_path)
    deps = wf.WorkflowDeps(dws_runner=_make_dws_runner(), pdf_renderer=_fake_pdf_renderer)
    caller = {"principal": "staff1", "contact_id": f"dws:{USER_UID}", "chat_type": "dm", "run_id": "run-1"}

    # Group, traversal, reserved Windows name, bad title path chars, XSS, non-participant
    for bad_tid in ("../evil", "con", "nul"):
        with pytest.raises(AdapterError) as exc:
            wf.handle_propose({"template": _make_template(template_id=bad_tid), "sample_proc_inst_id": "InstSampleProc00001"}, caller, deps=deps)
        assert exc.value.code == "INVALID_TEMPLATE_ID"

    with pytest.raises(AdapterError) as exc:
        wf.handle_propose({"template": _make_template(), "sample_proc_inst_id": "InstSampleProc00001"}, {**caller, "chat_type": "group"}, deps=deps)
    assert exc.value.code == "DM_ONLY"

    for bad_title in ("/tmp/pwn", "C:/evil", "<script>alert(1)</script>"):
        with pytest.raises(AdapterError) as exc:
            wf.handle_propose({"template": _make_template(title=bad_title), "sample_proc_inst_id": "InstSampleProc00001"}, caller, deps=deps)
        assert exc.value.code == "GATE1_FAILED"

    other_caller = {"principal": "staff2", "contact_id": f"dws:{OTHER_UID}", "chat_type": "dm", "run_id": "run-x"}
    with pytest.raises(AdapterError) as exc:
        wf.handle_propose({"template": _make_template(), "sample_proc_inst_id": "InstSampleProc00001"}, other_caller, deps=deps)
    assert exc.value.code == "ACCESS_DENIED"

    # Non-admin cannot override repo baseline template
    base_tpl = _make_template(template_id="base_tpl", process_code="PROC-BASE-0001", status="active", confirmed_by="马凌良", approved_by_msg_id="msg_1")
    (base_dir / "base_tpl.json").write_text(json.dumps(base_tpl, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(AdapterError) as exc:
        wf.handle_propose({"template": _make_template(template_id="base_tpl", process_code="PROC-BASE-0001"), "sample_proc_inst_id": "InstSampleProc00001"}, caller, deps=deps)
    assert exc.value.code == "ADMIN_REQUIRED_TO_OVERRIDE_ACTIVE"

    # Self-sign stripped to draft
    self_signed = _make_template(status="active", confirmed_by="冒充管理员", approved_by_msg_id="fake")
    res = wf.handle_propose({"template": self_signed, "sample_proc_inst_id": "InstSampleProc00001"}, caller, deps=deps)
    assert res["ok"] is True and res["status"] == "draft"
    saved = json.loads((state_dir / "drafts" / "sample_notice.json").read_text(encoding="utf-8"))
    assert saved["status"] == "draft" and saved["confirmed_by"] == "" and saved["approved_by_msg_id"] == ""

    # Another non-admin cannot overwrite draft owned by USER_UID
    deps_other = wf.WorkflowDeps(dws_runner=_make_dws_runner(_make_sample_detail(originator=OTHER_UID)), pdf_renderer=_fake_pdf_renderer)
    with pytest.raises(AdapterError) as exc:
        wf.handle_propose({"template": _make_template(), "sample_proc_inst_id": "InstSampleProc00001"}, other_caller, deps=deps_other)
    assert exc.value.code == "DRAFT_OWNED_BY_OTHER"


def test_submit_and_full_approval_auto_promote_plus_edge_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, state_dir, _ = _configure_env(monkeypatch, tmp_path)
    sent_dms: list[tuple[str, str]] = []
    created_forms: list[tuple[str, int, str, list[dict[str, str]]]] = []
    oa_state: dict[str, Any] = {
        "originatorUserId": USER_UID,
        "status": "RUNNING",
        "result": "",
        "formComponentValues": [],
        "operationRecords": [],
    }

    def _create_oa(uid: str, dept_id: int, pcode: str, fv: list[dict[str, str]]) -> str:
        created_forms.append((uid, dept_id, pcode, fv))
        oa_state["formComponentValues"] = fv
        return "OA_TPL_APPROVAL_0001"

    deps = wf.WorkflowDeps(
        dws_runner=_make_dws_runner(),
        pdf_renderer=_fake_pdf_renderer,
        upload_approval_image=lambda _p: "$media_v2_test_001",
        lookup_user_dept_id=lambda _u: 269922536,
        create_oa_instance=_create_oa,
        get_oa_instance_detail=lambda _i: oa_state,
        send_dm_notification=lambda u, t: (sent_dms.append((u, t)) or True),
        now_iso=lambda: "2026-12-24T02:00:00Z",
    )

    # P0-3: Empty run_id on propose+submit must fail closed
    empty_run_caller = {"principal": "staff1", "contact_id": f"dws:{USER_UID}", "chat_type": "dm"}
    prop0 = wf.handle_propose({"template": _make_template(), "sample_proc_inst_id": "InstSampleProc00001"}, empty_run_caller, deps=deps)
    with pytest.raises(AdapterError) as exc:
        wf.handle_submit({"template_id": "sample_notice", "draft_sha256": prop0["draft_sha256"], "note": "确认提交模板审批"}, empty_run_caller, deps=deps)
    assert exc.value.code == "SAME_TURN_SUBMIT_BLOCKED"

    # Re-propose with valid run_id
    propose_caller = {**empty_run_caller, "run_id": "run-1"}
    prop = wf.handle_propose({"template": _make_template(), "sample_proc_inst_id": "InstSampleProc00001"}, propose_caller, deps=deps)
    sha = prop["draft_sha256"]
    submit_caller = {**propose_caller, "run_id": "run-2"}

    # Bad SHA format, same-turn, draft tamper, preview PNG tamper & symlink
    with pytest.raises(AdapterError) as exc:
        wf.handle_submit({"template_id": "sample_notice", "draft_sha256": "not-a-sha", "note": "确认提交模板审批"}, submit_caller, deps=deps)
    assert exc.value.code == "INVALID_DRAFT_SHA256"

    with pytest.raises(AdapterError) as exc:
        wf.handle_submit({"template_id": "sample_notice", "draft_sha256": sha, "note": "确认提交模板审批"}, propose_caller, deps=deps)
    assert exc.value.code == "SAME_TURN_SUBMIT_BLOCKED"

    with pytest.raises(AdapterError) as exc:
        wf.handle_submit({"template_id": "sample_notice", "draft_sha256": "0" * 64, "note": "确认提交模板审批"}, submit_caller, deps=deps)
    assert exc.value.code == "DRAFT_TAMPERED"

    state_png = state_dir / "previews" / "sample_notice.png"
    orig_png = state_png.read_bytes()
    state_png.write_bytes(b"\x89PNG\r\n\x1a\nswapped")
    with pytest.raises(AdapterError) as exc:
        wf.handle_submit({"template_id": "sample_notice", "draft_sha256": sha, "note": "确认提交模板审批"}, submit_caller, deps=deps)
    assert exc.value.code == "PREVIEW_IMAGE_TAMPERED"

    real_other = tmp_path / "outside.png"
    real_other.write_bytes(orig_png)
    state_png.unlink()
    try:
        state_png.symlink_to(real_other)
    except OSError:
        state_png.write_bytes(orig_png)
    else:
        with pytest.raises(AdapterError) as exc:
            wf.handle_submit({"template_id": "sample_notice", "draft_sha256": sha, "note": "确认提交模板审批"}, submit_caller, deps=deps)
        assert exc.value.code == "SYMLINK_NOT_ALLOWED"
        state_png.unlink()
        state_png.write_bytes(orig_png)

    # Real submit succeeds and blocks overwriting pending_approval
    sub_res = wf.handle_submit({"template_id": "sample_notice", "draft_sha256": sha, "note": "叶贵桃确认预览无误"}, submit_caller, deps=deps)
    assert sub_res["ok"] is True and sub_res["status"] == "pending_approval"
    assert json.loads({x["name"]: x["value"] for x in created_forms[0][3]}["预览图"]) == ["$media_v2_test_001"]

    with pytest.raises(AdapterError) as exc:
        wf.handle_propose({"template": _make_template(), "sample_proc_inst_id": "InstSampleProc00001"}, submit_caller, deps=deps)
    assert exc.value.code == "TEMPLATE_PENDING_APPROVAL"

    # Idempotent replay
    assert wf.handle_submit({"template_id": "sample_notice", "draft_sha256": sha, "note": "叶贵桃确认预览无误"}, submit_caller, deps=deps)["idempotent"] is True
    assert len(created_forms) == 1

    # Sync while RUNNING keeps pending
    assert sync_oa_template_approvals.run_sync(state_dir, deps=deps)["promoted"] == []

    # Out-of-order operationRecords (boss appears FIRST in list, coworker appears SECOND) -> still picks boss chronologically!
    oa_state["status"] = "COMPLETED"
    oa_state["result"] = "agree"
    oa_state["operationRecords"] = [
        {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": BOSS_UID, "activityId": "approver_gm_2", "showName": "马总终审", "date": "2026-12-24T02:10Z"},
        {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": OTHER_UID, "activityId": "approver_mgr_1", "showName": "直属主管审批", "date": "2026-12-24T02:02Z"},
    ]
    r_ok = sync_oa_template_approvals.run_sync(state_dir, deps=deps)
    assert r_ok["ok"] is True
    assert r_ok["promoted"] == ["sample_notice"]
    assert r_ok["notified"] == ["sample_notice"]
    assert len(sent_dms) == 1
    active_obj = json.loads((state_dir / "active" / "sample_notice.json").read_text(encoding="utf-8"))
    assert active_obj["confirmed_by"] == "马凌良"
    assert active_obj["approved_by_msg_id"] == "oa:OA_TPL_APPROVAL_0001"
    assert SAMPLE_PCODE in oa_voucher._load_active_templates()
    assert sync_oa_template_approvals.run_sync(state_dir, deps=deps)["checked"] == 0


def test_p0_1_coworker_approval_wrong_pcode_corrupt_state_and_canceled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, state_dir, _ = _configure_env(monkeypatch, tmp_path)
    oa_state: dict[str, Any] = {
        "originatorUserId": USER_UID,
        "status": "COMPLETED",
        "result": "agree",
        "formComponentValues": [],
        "operationRecords": [],
    }
    deps = wf.WorkflowDeps(
        dws_runner=_make_dws_runner(),
        pdf_renderer=_fake_pdf_renderer,
        upload_approval_image=lambda _p: "$media_v2_002",
        lookup_user_dept_id=lambda _u: 100,
        create_oa_instance=lambda _u, _d, _p, fv: (oa_state.__setitem__("formComponentValues", fv) or "OA_TPL_GUARD_0002"),
        get_oa_instance_detail=lambda _i: oa_state,
    )
    c1 = {"principal": "staff1", "contact_id": f"dws:{USER_UID}", "chat_type": "dm", "run_id": "r1"}
    prop = wf.handle_propose({"template": _make_template(), "sample_proc_inst_id": "InstSampleProc00001"}, c1, deps=deps)
    wf.handle_submit({"template_id": "sample_notice", "draft_sha256": prop["draft_sha256"], "note": "确认提交模板审批"}, {**c1, "run_id": "r2"}, deps=deps)

    # 1. Missing processCode in v1.0 response + dws returning wrong processCode -> blocked!
    bad_pcode_deps = wf.WorkflowDeps(**{**deps.__dict__, "dws_runner": _make_dws_runner(approval_process_code="PROC-FORGED-OTHER")})
    oa_state["operationRecords"] = [{"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": BOSS_UID, "showName": "马总终审", "date": "2026-12-24T02:10Z"}]
    r1 = wf.sync_submission(state_dir, "sample_notice", deps=bad_pcode_deps)
    assert r1["action"] == "error" and "PROCESS_CODE_MISMATCH" in r1["error"]

    # 2. Coworker (non-admin) approval -> blocked!
    oa_state["operationRecords"] = [{"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": OTHER_UID, "showName": "直属主管审批", "date": "2026-12-24T02:10Z"}]
    r2 = wf.sync_submission(state_dir, "sample_notice", deps=deps)
    assert r2["action"] == "error" and "FINAL_APPROVER_MISSING" in r2["error"]

    # 3. Missing 详细说明 field in approval form -> blocked!
    orig_fv = oa_state["formComponentValues"]
    oa_state["operationRecords"] = [{"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": BOSS_UID, "showName": "马总终审", "date": "2026-12-24T02:10Z"}]
    oa_state["formComponentValues"] = [{"name": "申请类型", "value": "AI打印模板上线"}]
    r3 = wf.sync_submission(state_dir, "sample_notice", deps=deps)
    assert r3["action"] == "error" and "OA_FORM_DETAIL_MISSING" in r3["error"]
    oa_state["formComponentValues"] = orig_fv

    # 4. CANCELED transitions cleanly
    oa_state["status"] = "CANCELED"
    r4 = wf.sync_submission(state_dir, "sample_notice", deps=deps)
    assert r4["action"] == "canceled"

    # 5. Corrupt submission.json fails closed
    (state_dir / "drafts" / "broken.submission.json").write_text("{bad json", encoding="utf-8")
    with pytest.raises(AdapterError) as exc:
        wf._iter_submissions(state_dir)
    assert exc.value.code == "STATE_CORRUPT"
    res_sync = sync_oa_template_approvals.run_sync(state_dir, deps=deps)
    assert res_sync["ok"] is False


def test_sync_missing_env_fails_loud_and_edge_env_stripped_and_date_ms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Missing NUVO_OA_STATE_TEMPLATES_DIR fails loud
    monkeypatch.delenv("NUVO_OA_STATE_TEMPLATES_DIR", raising=False)
    rep = sync_oa_template_approvals.run_sync(None)
    assert rep["ok"] is False and "STATE_DIR_MISSING" in rep["errors"][0]["error"]

    # 2. msedge subprocess strips DWS_CLIENT_SECRET
    captured_env: dict[str, str] = {}
    monkeypatch.setenv("DWS_CLIENT_SECRET", "super-secret-value")
    fake_edge = tmp_path / "msedge.exe"
    fake_edge.write_bytes(b"")
    monkeypatch.setenv("NUVO_EDGE_BIN", str(fake_edge))

    def _fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        pdf = tmp_path / "out.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")
        class _P:
            returncode = 0
            stdout = ""
            stderr = ""
        return _P()

    monkeypatch.setattr(oa_voucher.subprocess, "run", _fake_run)
    monkeypatch.setattr(oa_voucher, "_validate_rendered_pdf", lambda *a, **k: 1)
    oa_voucher._default_render_pdf_and_png("<html>ok</html>", tmp_path / "out.pdf", tmp_path / "out.png")
    assert "DWS_CLIENT_SECRET" not in captured_env

    # 3. _op_date_ms rejects bool/nan/inf and does not spuriously dedup unparseable dates
    assert oa_voucher._op_date_ms(True) is None
    assert oa_voucher._op_date_ms(float("nan")) is None
    assert oa_voucher._op_date_ms(float("inf")) is None
    assert oa_voucher._format_ts("2026-12-24T01:30Z") == "2026-12-24 09:30"
    deduped = oa_voucher._dedup_execute_ops(
        {
            "operationRecords": [
                {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "111", "date": "bad1"},
                {"type": "EXECUTE_TASK_AUTO", "result": "AGREE", "userId": "111", "date": "bad2"},
            ]
        }
    )
    assert len(deduped) == 2

    # 4. Title with slash rejected by Gate 1
    g1 = verify_template.gate1_static_check(_make_template(title="采购/报销单"))
    assert g1["ok"] is False
    # 5. handle_render surfaces pending/error status cleanly
    base_dir, state_dir, _ = _configure_env(monkeypatch, tmp_path)
    assert base_dir.is_dir()
    sub = {
        "template_id": "sample_notice",
        "process_code": SAMPLE_PCODE,
        "status": "pending_approval",
        "oa_proc_inst_id": "OA_PENDING_0001",
    }
    (state_dir / "drafts" / "sample_notice.submission.json").write_text(json.dumps(sub), encoding="utf-8")
    monkeypatch.setattr(
        wf,
        "try_sync_pending_for_process_code",
        lambda _pc: {"template_id": "sample_notice", "action": "still_pending", "oa_proc_inst_id": "OA_PENDING_0001", "oa_status": "RUNNING"},
    )
    with pytest.raises(AdapterError) as exc:
        oa_voucher.handle_render(
            {"proc_inst_id": "InstSampleProc00001"},
            {"principal": "staff1", "contact_id": f"dws:{USER_UID}", "chat_type": "dm"},
            dws_runner=_make_dws_runner(),
        )
    assert exc.value.code == "TEMPLATE_PENDING_APPROVAL"


def test_status_returns_active_template_only_when_filtered(tmp_path, monkeypatch):
    base_dir, state_dir, _ = _configure_env(monkeypatch, tmp_path)
    base_tpl = _make_template(
        template_id="payment",
        status="active",
        title="用款申请单",
        confirmed_by="admin",
        approved_by_msg_id="msg_1",
    )
    (base_dir / "payment.json").write_text(json.dumps(base_tpl, ensure_ascii=False), encoding="utf-8")
    override_tpl = _make_template(
        template_id="payment",
        status="active",
        version="1.0.1",
        title="杭州罗孚用款审批单",
        confirmed_by="boss",
        approved_by_msg_id="msg_2",
    )
    (state_dir / "active" / "payment.json").write_text(json.dumps(override_tpl, ensure_ascii=False), encoding="utf-8")
    caller = {"principal": "staff1", "contact_id": f"dws:{USER_UID}", "chat_type": "dm"}

    res_all = wf.handle_status({"sync": False}, caller)
    assert res_all["ok"] is True
    assert "active_template" not in res_all
    assert any(t["template_id"] == "payment" for t in res_all["active_templates"])

    res_one = wf.handle_status({"template_id": "payment", "sync": False}, caller)
    assert res_one["ok"] is True
    tpl = res_one["active_template"]
    assert isinstance(tpl, dict)
    assert tpl["template_id"] == "payment"
    assert tpl["version"] == "1.0.1"
    assert tpl["title"] == "杭州罗孚用款审批单"
    assert "layout_kind" in tpl
    assert isinstance(tpl["fields"], list) and tpl["fields"]
    assert isinstance(tpl["approval_slots"], list)


def test_propose_schema_and_gate1_list_allowed_enums():
    specs = {s["name"]: s for s in wf.workflow_tool_specs("oa_voucher")}
    tpl_props = specs["oa_template_propose"]["inputSchema"]["properties"]["template"]["properties"]
    assert "generic_kv_table" in tpl_props["layout_kind"]["enum"]
    assert "portrait" in tpl_props["page_orientation"]["enum"]
    assert "text" in tpl_props["fields"]["items"]["properties"]["kind"]["enum"]

    bad_tpl = _make_template()
    bad_tpl["layout_kind"] = "a4_half"
    g1 = verify_template.gate1_static_check(bad_tpl)
    assert g1["ok"] is False
    assert any("generic_kv_table" in err for err in g1["errors"])
