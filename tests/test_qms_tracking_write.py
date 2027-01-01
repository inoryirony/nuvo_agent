from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters.qms import qms_tracking_write as mod


def _make_row(
    rec_id: int,
    tracking_no: str,
    material: str,
    spec: str,
    header_extra: dict[str, Any] | None = None,
    **bottom_fields: Any,
) -> dict[str, Any]:
    bottom = {col: None for col in mod.ALL_BOTTOM_HALF_COLUMNS}
    bottom.update(bottom_fields)
    filled = [k for k, v in bottom.items() if v is not None and str(v).strip() != ""]
    row: dict[str, Any] = {
        "ID": rec_id,
        "跟踪单号": tracking_no,
        "物料编码": material,
        "型号规格": spec,
        "供应商名称": "深圳博信源",
        "物料名称": "三极管",
        "开单部门": "采购部",
        "开单人": "叶贵桃",
        "bottom_half": bottom,
        "filled_columns": filled,
    }
    if header_extra:
        row.update(header_extra)
    return row


def test_describe_protocol_matches_pulsar_exec_contract() -> None:
    proc = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve()), "--describe"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    data = json.loads(proc.stdout)
    tools = {t["name"]: t for t in data["tools"]}
    assert set(tools.keys()) == {
        "qms_tracking_lookup",
        "qms_tracking_parse_oa",
        "qms_tracking_write",
    }
    assert tools["qms_tracking_lookup"]["action"] == "lookup"
    assert tools["qms_tracking_lookup"]["lock"] == "qms_read"
    assert "render_archive_pdf" in tools["qms_tracking_lookup"]["inputSchema"]["properties"]
    assert tools["qms_tracking_parse_oa"]["action"] == "parse_oa"
    assert tools["qms_tracking_parse_oa"]["lock"] == "qms_read"
    assert tools["qms_tracking_write"]["action"] == "write"
    assert tools["qms_tracking_write"]["lock"] == "qms_tracking_write"
    assert tools["qms_tracking_write"]["dry_run_when"] == {"commit": False}
    assert "auto_print" not in tools["qms_tracking_write"]["inputSchema"]["properties"]
    assert "archive_printer" not in tools["qms_tracking_write"]["inputSchema"]["properties"]
    sec_enum = tools["qms_tracking_write"]["inputSchema"]["properties"]["sections"]["items"]["properties"]["section"]["enum"]
    assert sec_enum == [
        "warehouse_issue",
        "workshop_track",
        "outsource_track",
        "iqc_review",
        "qa_verify",
        "tech_review",
        "quality_director_approval",
        "applicant_opinion",
    ]


def test_caller_identity_resolution_and_mark_8_section_signers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert mod.resolve_qms_account({"principal": "qa1", "account": "庄海燕"}) == "庄海燕"
    assert mod.resolve_qms_account({"principal": "qa2", "accounts": {"qms": "kss"}}) == "柯尚水"
    assert mod.resolve_qms_account({"principal": "wh1", "accounts": {"qms": "zly"}}) == "赵利燕"
    assert mod.resolve_qms_account({"principal": "dir1", "account": {"qms": "cwm"}}) == "蔡谓明"

    with pytest.raises(mod.AdapterError) as exc_unb:
        mod.resolve_qms_account({"principal": "anon", "accounts": {"erp": {"newnuvo": "zly"}}})
    assert exc_unb.value.code == "UNBOUND_QMS_ACCOUNT"

    with pytest.raises(mod.AdapterError) as exc_bad:
        mod.resolve_qms_account({"principal": "qa1", "account": "-Commit"})
    assert exc_bad.value.code == "INVALID_QMS_ACCOUNT"

    # Mark's finalized 8-section roster (all 8 sections have 100% disjoint columns)
    defaults = mod.get_section_signers()
    assert defaults["warehouse_issue"] == ("赵利燕",)
    assert defaults["workshop_track"] == ("韩建波",)
    assert defaults["outsource_track"] == ("柯尚水",)
    assert defaults["iqc_review"] == ("沈曙光",)
    assert defaults["qa_verify"] == ("庄海燕",)
    assert defaults["tech_review"] == ("杨洪",)
    assert defaults["quality_director_approval"] == ("蔡谓明",)
    assert defaults["applicant_opinion"] == ()

    # Verify all 8 sections own disjoint column sets
    seen_cols: dict[str, str] = {}
    for sec_key, spec in mod.SECTION_SPECS.items():
        for col in spec.columns:
            assert col not in seen_cols, f"Column {col} duplicated across {seen_cols[col]} and {sec_key}"
            seen_cols[col] = sec_key

    monkeypatch.setenv("NUVO_QMS_TRACKING_SIGNERS", json.dumps({"qa_verify": ["庄海燕", "王建"]}, ensure_ascii=False))
    overridden = mod.get_section_signers()
    assert overridden["qa_verify"] == ("庄海燕", "王建")
    assert overridden["quality_director_approval"] == ("蔡谓明",)

    monkeypatch.setenv("NUVO_QMS_TRACKING_SIGNERS", "{invalid json")
    with pytest.raises(mod.AdapterError) as exc_cfg:
        mod.get_section_signers()
    assert exc_cfg.value.code == "INVALID_SIGNER_CONFIG"


def test_parse_oa_maps_mark_8_sections_and_flags_issues(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_ps(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("qms_tracking_parse_oa must never execute PowerShell or DB calls")

    monkeypatch.setattr(mod, "run_powershell", _no_ps)

    res = mod.handle_request(
        {
            "action": "parse_oa",
            "caller": {"principal": "qa_lead", "account": "庄海燕"},
            "arguments": {
                "oa_instance_id": "PROC-20261212-001",
                "form_values": {
                    "跟踪单号": "NG20261106",
                    "料单流水号": "LL20261101",
                    "实发数": "193",
                    "仓库": "原材料仓",
                    "跟踪日期": "2026.11.20",
                    "跟踪数量": "193",
                    "不良数": 0,
                    "产品序号": "SN-001~193",
                    "使用订单号": "211488/9",
                    "整机型号": "M300/X450",
                    "试用结果": "合格",
                    "下批试用性质": "扩大批量试用",
                    "外包单位": "华兴贴片厂",
                    "外包不良数": 0,
                },
                "operation_records": [
                    {"user_name": "赵利燕", "operation_type": "EXECUTE_TASK_NORMAL", "remark": "已发料", "date": "2026-11-17"},
                    {"user_name": "韩建波", "operation_type": "EXECUTE_TASK_NORMAL", "remark": "车间贴片正常", "date": "2026-11-20"},
                    {"user_name": "柯尚水", "operation_type": "AGREE", "remark": "外包无异常", "date": "2026-11-21"},
                    {"user_name": "沈曙光", "operation_type": "AGREE", "remark": "IQC复核通过", "date": "2026-11-22"},
                    {"user_name": "庄海燕", "operation_type": "AGREE", "remark": "成品无异常", "date": "2026-11-23"},
                    {"user_name": "杨洪", "operation_type": "AGREE", "remark": "技术复核同意", "date": "2026-11-24"},
                    {"user_name": "路人甲", "operation_type": "AGREE", "remark": "路过同意", "date": "2026-12-11"},
                ],
            },
        }
    )

    assert res["ok"] is True
    assert res["tracking_no"] == "NG20261106"
    assert res["has_rejection"] is False
    assert res["ready_for_write"] is True

    matched = res["matched_sections"]
    assert matched["warehouse_issue"]["fields"]["发料员"] == "赵利燕"
    assert matched["warehouse_issue"]["fields"]["料单流水号"] == "LL20261101"
    assert matched["workshop_track"]["fields"]["不良数"] == 0
    assert matched["workshop_track"]["fields"]["跟踪日期"] == "2026-11-20"
    assert matched["outsource_track"]["fields"]["外包单位"] == "华兴贴片厂"
    assert matched["outsource_track"]["fields"]["外包跟踪结果"] == "外包无异常 柯尚水 2026.11.21"
    assert matched["iqc_review"]["fields"]["部品审核"] == "IQC复核通过 沈曙光 2026.11.22"
    assert matched["iqc_review"]["fields"]["下批试用性质"] == "扩大批量试用"
    assert matched["qa_verify"]["fields"]["质管部意见"] == "成品无异常 庄海燕 2026.11.23"
    assert matched["tech_review"]["fields"]["技术部意见"] == "技术复核同意 杨洪 2026.11.24"
    assert matched["tech_review"]["fields"]["技术部"] == "杨洪"
    assert matched["tech_review"]["fields"]["技术日期"] == "2026.11.24"

    # 蔡谓明 (quality_director_approval) was not in records -> flagged missing
    assert res["missing_required_sections"] == ["quality_director_approval"]
    assert len(res["unrecognized_signers"]) == 1
    assert res["unrecognized_signers"][0]["user_name"] == "路人甲"


def test_parse_oa_blocks_ready_for_write_on_rejection() -> None:
    res = mod.parse_oa_records(
        oa_instance_id="PROC-20261212-REJ",
        tracking_no="NG20261106",
        operation_records=[
            {"user_name": "庄海燕", "operation_type": "AGREE", "remark": "无异常", "date": "2026-12-10"},
            {"user_name": "蔡谓明", "operation_type": "REFUSE", "remark": "数据不全，退回补充", "date": "2026-12-11"},
        ],
    )
    assert res["has_rejection"] is True
    assert res["ready_for_write"] is False
    assert res["suggested_updates"] == []
    assert len(res["rejected_records"]) == 1
    assert res["rejected_records"][0]["user_name"] == "蔡谓明"


def test_relay_status_ignores_vb6_prefilled_defaults_and_tracks_next_signer() -> None:
    # Mimics real live row ID=1314 (NG20261106): pre-filled default zeros + upper-half 技术部意见 + 使用订单号
    row_prefilled = _make_row(
        1314,
        "NG20261106",
        "N1J3NT1P110AQ",
        "on 三极管",
        跟踪日期="2026-11-16 00:00:00",
        跟踪数量="0",
        不良数=0,
        外包跟踪数量="0",
        外包不良数=0,
        使用订单号="211488/9",
        整机型号="M300/X450",
        技术部意见="同意 杨洪11.16",
    )
    st0 = mod.compute_relay_status(row_prefilled)
    assert st0["completed_sections"] == []
    assert st0["all_required_signed"] is False
    assert st0["next_section"] == {"section": "warehouse_issue", "label": "仓库", "signers": ["赵利燕"]}

    # After 仓库 + 制造部 + IQC + QA + 技术部审核 signed, next must be 蔡谓明 (质量总监批准)
    row_five_done = _make_row(
        1314,
        "NG20261106",
        "N1J3NT1P110AQ",
        "on 三极管",
        发料员="赵利燕",
        仓库日期="2026.12.12",
        车间负责人="韩建波",
        制造日期="2026.12.12",
        部品审核="复核通过 沈曙光 2026.12.12",
        部品部="沈曙光",
        质管部意见="成品无异常 庄海燕 2026.12.12",
        质管部="庄海燕",
        技术部="杨洪",
        技术日期="2026.12.12",
    )
    st5 = mod.compute_relay_status(row_five_done)
    assert st5["all_required_signed"] is False
    assert st5["next_section"] == {"section": "quality_director_approval", "label": "质量总监批准", "signers": ["蔡谓明"]}

    # After 蔡谓明 signs 副总审批, all 6 required sections are signed (even if optional 外包/申请部门 empty)
    row_all_done = mod._merge_row_with_updates(row_five_done, {"副总审批": "同意扩大批量 蔡谓明 2026.12.12"})
    st6 = mod.compute_relay_status(row_all_done)
    assert st6["all_required_signed"] is True
    assert st6["next_section"] is None
    assert len(st6["remaining_required_sections"]) == 0


def test_lookup_and_multi_row_record_id_enforcement(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-qms-secret-999")
    monkeypatch.setenv("NUVO_QMS_TRACKING_PREVIEW_STORE", str(tmp_path / "used.json"))

    three_rows = [
        _make_row(1315, "NG20260904", "01MAT001", "CAP-10uF"),
        _make_row(1316, "NG20260904", "01MAT002", "RES-10K"),
        _make_row(1317, "NG20260904", "01MAT003", "IC-MCU32"),
    ]
    monkeypatch.setattr(mod, "lookup_tracking_rows", lambda tracking_no, record_id=None: three_rows)

    caller = {"principal": "qa_lead", "contact_id": "dws:uid_zhy", "account": "庄海燕"}

    lk = mod.handle_request({"action": "lookup", "caller": caller, "arguments": {"tracking_no": "NG20260904"}})
    assert lk["ok"] is True
    assert lk["row_count"] == 3
    assert lk["requires_record_id"] is True
    assert [r["ID"] for r in lk["rows"]] == [1315, 1316, 1317]
    assert lk["rows"][0]["relay_status"]["next_section"]["section"] == "warehouse_issue"

    with pytest.raises(mod.AdapterError) as exc_req:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20260904",
                    "mode": "self_sign",
                    "sections": [{"section": "qa_verify", "fields": {"质管部意见": "无异常 庄海燕 2026.12.12"}}],
                    "commit": False,
                },
            }
        )
    assert exc_req.value.code == "RECORD_ID_REQUIRED"
    assert len(exc_req.value.details["matching_rows"]) == 3

    with pytest.raises(mod.AdapterError) as exc_miss:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20260904",
                    "record_id": 9999,
                    "mode": "self_sign",
                    "sections": [{"section": "qa_verify", "fields": {"质管部意见": "无异常 庄海燕 2026.12.12"}}],
                    "commit": False,
                },
            }
        )
    assert exc_miss.value.code == "TRACKING_RECORD_NOT_FOUND"


def test_mode_authorization_self_sign_zero_impersonation_and_column_validation() -> None:
    signers = mod.get_section_signers()

    # self_sign: 庄海燕 can sign qa_verify
    secs, updates = mod.parse_and_authorize_sections(
        [{"section": "qa_verify", "fields": {"质管部意见": "无异常 庄海燕 2026.12.12", "试用结果": "合格"}}],
        mode="self_sign",
        operator="庄海燕",
        signers_map=signers,
    )
    assert secs[0]["signer_name"] == "庄海燕"
    assert updates["试用结果"] == "合格"

    # self_sign: 柯尚水 can sign outsource_track
    secs_out, upd_out = mod.parse_and_authorize_sections(
        [{"section": "outsource_track", "fields": {"外包单位": "外协厂A", "外包不良数": 0, "外包跟踪结果": "无异常 柯尚水 2026.12.12"}}],
        mode="self_sign",
        operator="柯尚水",
        signers_map=signers,
    )
    assert secs_out[0]["signer_name"] == "柯尚水"
    assert upd_out["外包不良数"] == 0

    # self_sign: 杨洪 can sign tech_review
    secs_tech, upd_tech = mod.parse_and_authorize_sections(
        [{"section": "tech_review", "fields": {"技术部": "杨洪", "技术日期": "2026.12.12"}}],
        mode="self_sign",
        operator="杨洪",
        signers_map=signers,
    )
    assert secs_tech[0]["signer_name"] == "杨洪"
    assert upd_tech["技术部"] == "杨洪"

    # self_sign: impersonating 蔡谓明 MUST be blocked
    with pytest.raises(mod.AdapterError) as exc_imp:
        mod.parse_and_authorize_sections(
            [{"section": "quality_director_approval", "signer_name": "蔡谓明", "fields": {"副总审批": "同意 蔡谓明 2026.12.12"}}],
            mode="self_sign",
            operator="庄海燕",
            signers_map=signers,
        )
    assert exc_imp.value.code == "SELF_SIGN_IMPERSONATION_BLOCKED"

    # self_sign: signing unauthorized section without signer_name MUST be blocked
    with pytest.raises(mod.AdapterError) as exc_unauth:
        mod.parse_and_authorize_sections(
            [{"section": "quality_director_approval", "fields": {"副总审批": "同意 庄海燕 2026.12.12"}}],
            mode="self_sign",
            operator="庄海燕",
            signers_map=signers,
        )
    assert exc_unauth.value.code == "SELF_SIGN_UNAUTHORIZED_SECTION"

    # oa_sync: unauthorized signer for quality_director_approval rejected
    with pytest.raises(mod.AdapterError) as exc_oa_bad:
        mod.parse_and_authorize_sections(
            [{"section": "quality_director_approval", "signer_name": "杨洪", "fields": {"副总审批": "同意"}}],
            mode="oa_sync",
            operator="庄海燕",
            signers_map=signers,
        )
    assert exc_oa_bad.value.code == "UNAUTHORIZED_SIGNER"

    # applicant_opinion is open (empty signers)
    secs_app, upd_app = mod.parse_and_authorize_sections(
        [{"section": "applicant_opinion", "fields": {"申请部门意见": "同意 杨建芳 2026.12.12"}}],
        mode="self_sign",
        operator="杨建芳",
        signers_map=signers,
    )
    assert secs_app[0]["section"] == "applicant_opinion"
    assert "杨建芳" in upd_app["申请部门意见"]

    # Column outside section allowlist or header column rejected
    for bad_col in ("副总审批", "技术部", "ID", "跟踪单号", "物料编码"):
        with pytest.raises(mod.AdapterError) as exc_col:
            mod.parse_and_authorize_sections(
                [{"section": "qa_verify", "signer_name": "庄海燕", "fields": {bad_col: "x"}}],
                mode="oa_sync",
                operator="庄海燕",
                signers_map=signers,
            )
        assert exc_col.value.code == "COLUMN_NOT_ALLOWED_FOR_SECTION"

    # Type validation: smallint and datetime bounds
    with pytest.raises(mod.AdapterError):
        mod.validate_column_value("不良数", -1)
    with pytest.raises(mod.AdapterError):
        mod.validate_column_value("不良数", 40000)
    with pytest.raises(mod.AdapterError):
        mod.validate_column_value("外包不良数", True)
    with pytest.raises(mod.AdapterError):
        mod.validate_column_value("跟踪日期", "not-a-date")
    assert mod.validate_column_value("跟踪日期", "2026.12.12") == "2026-12-12"
    assert mod.validate_column_value("不良数", "12") == 12


def test_overwrite_protection_and_two_phase_preview_token_closure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-qms-secret-123")
    monkeypatch.setenv("NUVO_QMS_TRACKING_PREVIEW_STORE", str(tmp_path / "used.json"))

    row_filled = _make_row(1316, "NG20260904", "01MAT002", "RES-10K", 副总审批="旧意见 蔡谓明 2026.11.01")
    row_empty = _make_row(1315, "NG20260904", "01MAT001", "CAP-10uF")
    monkeypatch.setattr(mod, "lookup_tracking_rows", lambda tracking_no, record_id=None: [row_empty, row_filled])

    captured: list[dict[str, Any]] = []

    def _fake_exec(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {
            "ok": True,
            "mode": "commit" if kwargs["commit"] else "dry_run",
            "before": {k: None for k in kwargs["updates"]},
            "after": dict(kwargs["updates"]),
            "diff": [{"column": k, "before": None, "after": v} for k, v in kwargs["updates"].items()],
            "audit_log": "tracking-write-audit.jsonl" if kwargs["commit"] else "",
        }

    monkeypatch.setattr(mod, "execute_tracking_write", _fake_exec)

    def _fake_oa_fetcher(oa_id: str) -> dict[str, Any]:
        return {
            "status": "COMPLETED",
            "processInstanceResult": "agree",
            "operationRecords": [
                {"userName": "沈曙光", "showName": "部品审核", "operationType": "EXECUTE_TASK_NORMAL", "operationResult": "AGREE"},
                {"userName": "蔡谓明", "showName": "副总审批", "operationType": "EXECUTE_TASK_NORMAL", "operationResult": "AGREE"},
            ],
        }

    monkeypatch.setattr(mod, "fetch_oa_instance", _fake_oa_fetcher)

    caller = {"principal": "qa_lead", "contact_id": "dws:uid_zhy", "account": "庄海燕"}

    # 1. Overwrite protection blocks writing non-empty column when allow_overwrite=False
    with pytest.raises(mod.AdapterError) as exc_ov:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20260904",
                    "record_id": 1316,
                    "mode": "oa_sync",
                    "oa_instance_id": "PROC-001",
                    "sections": [
                        {"section": "quality_director_approval", "signer_name": "蔡谓明", "fields": {"副总审批": "同意扩大批量 蔡谓明 2026.12.12"}}
                    ],
                    "commit": False,
                },
            }
        )
    assert exc_ov.value.code == "COLUMN_ALREADY_FILLED"
    assert exc_ov.value.details["filled_columns"][0]["column"] == "副总审批"

    # 2. allow_overwrite=True passes dry-run
    ov_dry = mod.handle_request(
        {
            "action": "write",
            "caller": caller,
            "arguments": {
                "tracking_no": "NG20260904",
                "record_id": 1316,
                "mode": "oa_sync",
                "oa_instance_id": "PROC-001",
                "sections": [
                    {"section": "quality_director_approval", "signer_name": "蔡谓明", "fields": {"副总审批": "同意扩大批量 蔡谓明 2026.12.12"}}
                ],
                "allow_overwrite": True,
                "commit": False,
            },
        }
    )
    assert ov_dry["ok"] is True
    assert ov_dry["preview_token"].startswith("ptrk.")
    assert captured[-1]["overwrite_before"] == {"副总审批": "旧意见 蔡谓明 2026.11.01"}

    # 3. Full two-phase closure on empty row ID=1315 (IQC + 质量总监批准; not all 6 signed -> no auto print)
    base_args = {
        "tracking_no": "NG20260904",
        "record_id": 1315,
        "mode": "oa_sync",
        "oa_instance_id": "PROC-20261212-888",
        "sections": [
            {
                "section": "iqc_review",
                "signer_name": "沈曙光",
                "fields": {
                    "部品审核": "建议扩大批量试用 沈曙光 2026.12.12",
                    "部品部": "沈曙光",
                    "部品日期": "2026.12.12",
                },
            },
            {
                "section": "quality_director_approval",
                "signer_name": "蔡谓明",
                "fields": {"副总审批": "同意扩大批量 蔡谓明 2026.12.12"},
            },
        ],
    }

    with pytest.raises(mod.AdapterError) as exc_no_tok:
        mod.handle_request(
            {"action": "write", "caller": caller, "arguments": {**base_args, "commit": True, "note": "私聊确认回写"}}
        )
    assert exc_no_tok.value.code == "PREVIEW_REQUIRED"

    dry_res = mod.handle_request({"action": "write", "caller": caller, "arguments": {**base_args, "commit": False}})
    token = dry_res["preview_token"]
    assert dry_res["mode"] == "dry_run"
    assert dry_res["just_completed_all_required"] is False
    assert captured[-1]["commit"] is False

    with pytest.raises(mod.AdapterError) as exc_note:
        mod.handle_request(
            {"action": "write", "caller": caller, "arguments": {**base_args, "commit": True, "preview_token": token, "note": "ok"}}
        )
    assert exc_note.value.code == "CONFIRM_NOTE_REQUIRED"

    # Tampering allow_overwrite invalidates preview_token
    with pytest.raises(mod.AdapterError) as exc_tamper_ov:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {**base_args, "allow_overwrite": True, "commit": True, "preview_token": token, "note": "私聊确认回写"},
            }
        )
    assert exc_tamper_ov.value.code == "PREVIEW_MISMATCH"

    ok_res = mod.handle_request(
        {
            "action": "write",
            "caller": caller,
            "arguments": {**base_args, "commit": True, "preview_token": token, "note": "庄海燕私聊确认OA回写"},
        }
    )
    assert ok_res["ok"] is True
    assert ok_res["mode"] == "commit"
    assert ok_res["record_id"] == 1315
    assert ok_res["just_completed_all_required"] is False
    assert "下一棒待签" in ok_res["next_action_hint"]
    assert "archive_print" not in ok_res

    # Replaying same preview_token fails with PREVIEW_ALREADY_USED
    with pytest.raises(mod.AdapterError) as exc_replay:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {**base_args, "commit": True, "preview_token": token, "note": "庄海燕私聊确认OA回写"},
            }
        )
    assert exc_replay.value.code == "PREVIEW_ALREADY_USED"


def test_final_signoff_emits_hint_without_printing_and_lookup_renders_formal_pdf(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-arch-secret")
    monkeypatch.setenv("NUVO_QMS_TRACKING_PREVIEW_STORE", str(tmp_path / "used.json"))
    monkeypatch.setenv("NUVO_QMS_TRACKING_ARCHIVE_DIR", str(tmp_path / "archive"))

    # Schema invariant: write tool is single-action DB write (no hard-coded printer params)
    write_schema = next(t for t in mod.describe_tools()["tools"] if t["name"] == "qms_tracking_write")
    assert "auto_print" not in write_schema["inputSchema"]["properties"]
    assert "archive_printer" not in write_schema["inputSchema"]["properties"]

    # Row with first 5 required sections already signed; 蔡谓明 signs final 质量总监批准
    row_pre_final = _make_row(
        1314,
        "NG20261106",
        "N1J3NT1P110AQ",
        "on 三极管 <script>alert(1)</script>",
        发料员="赵利燕",
        仓库日期="2026.12.12",
        车间负责人="韩建波",
        制造日期="2026.12.12",
        部品审核="复核通过 沈曙光 2026.12.12",
        部品部="沈曙光",
        质管部意见="成品无异常 庄海燕 2026.12.12",
        质管部="庄海燕",
        技术部="杨洪",
        技术日期="2026.12.12",
    )
    current_row = row_pre_final
    monkeypatch.setattr(mod, "lookup_tracking_rows", lambda tracking_no, record_id=None: [current_row])

    def _fake_exec(**kwargs: Any) -> dict[str, Any]:
        nonlocal current_row
        merged = mod._merge_row_with_updates(current_row, kwargs["updates"])
        before_snap = current_row
        if kwargs["commit"]:
            current_row = merged
        return {
            "ok": True,
            "mode": "commit" if kwargs["commit"] else "dry_run",
            "before": {k: None for k in kwargs["updates"]},
            "after": dict(kwargs["updates"]),
            "before_row": before_snap,
            "after_row": merged,
            "diff": [{"column": k, "before": None, "after": v} for k, v in kwargs["updates"].items()],
            "audit_log": "tracking-write-audit.jsonl" if kwargs["commit"] else "",
        }

    monkeypatch.setattr(mod, "execute_tracking_write", _fake_exec)

    render_calls: list[dict[str, Any]] = []

    def _fake_render(html_str: str, pdf_path: Path) -> Path:
        render_calls.append({"html": html_str, "pdf_path": pdf_path})
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-1.4 fake archive pdf")
        return pdf_path

    monkeypatch.setattr(mod, "render_html_to_pdf", _fake_render)

    cwm_caller = {
        "principal": "CWM",
        "contact_id": "dws:076151470233889596",
        "accounts": {"qms": "cwm"},
        "lane_dir": str(tmp_path / "lane_cwm"),
    }
    write_args = {
        "tracking_no": "NG20261106",
        "record_id": 1314,
        "mode": "self_sign",
        "sections": [
            {"section": "quality_director_approval", "fields": {"副总审批": "同意扩大批量 蔡谓明 2026.12.12"}}
        ],
    }

    # 1. Dry-run reports just_completed_all_required=True + guidance, NEVER renders or prints
    dry = mod.handle_request({"action": "write", "caller": cwm_caller, "arguments": {**write_args, "commit": False}})
    assert dry["ok"] is True
    assert dry["relay_status"]["all_required_signed"] is True
    assert dry["just_completed_all_required"] is True
    assert "print_file" in dry["next_action_hint"]
    assert render_calls == []

    # 2. Commit ONLY writes DB and emits next_action_hint guiding the model to export PDF + call print_file
    committed = mod.handle_request(
        {
            "action": "write",
            "caller": cwm_caller,
            "arguments": {
                **write_args,
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "蔡谓明私聊确认批准",
            },
        }
    )
    assert committed["ok"] is True
    assert committed["mode"] == "commit"
    assert committed["just_completed_all_required"] is True
    assert "render_archive_pdf=true" in committed["next_action_hint"]
    assert "print_file" in committed["next_action_hint"]
    assert "archive_print" not in committed
    assert render_calls == []

    # 3. Model follows hint and calls lookup(render_archive_pdf=True) to generate formal archival PDF
    lk_formal = mod.handle_request(
        {
            "action": "lookup",
            "caller": cwm_caller,
            "arguments": {"tracking_no": "NG20261106", "record_id": 1314, "render_archive_pdf": True},
        }
    )
    assert lk_formal["ok"] is True
    assert lk_formal["archive_is_draft"] is False
    assert Path(lk_formal["archive_pdf_path"]).exists()
    assert "若为本次完签首次归档或用户明确要求补打" in lk_formal["next_action_hint"]
    assert "print_file" in lk_formal["next_action_hint"]
    assert len(render_calls) == 1
    html_out = render_calls[0]["html"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert "<script>" not in html_out
    assert "NK-QR-16-03" in html_out
    assert "五、质管部（QA）" in html_out
    assert "五、QA（庄海燕）" not in html_out
    assert "整机检验确认：" in html_out
    assert "QA 检验员/日期：" in html_out
    for kept_heading in (
        "一、仓库（赵利燕）",
        "二、制造部（韩建波）",
        "三、外包（柯尚水，可选）",
        "四、IQC（沈曙光）",
        "六、技术部审核（杨洪）",
        "七、质量总监批准（蔡谓明）",
        "八、申请部门（可选）",
    ):
        assert kept_heading in html_out
    assert "替代纸质手签" in html_out
    assert "模式：电子会签存档" in html_out
    assert "（未打印）" not in html_out
    assert "同意扩大批量 蔡谓明 2026.12.12" in html_out


def test_ps_framed_json_parser_and_ps1_safety_invariants() -> None:
    good = mod.parse_framed_ps_json('NUVO_QMS_JSON~{"ok":true,"rows":[]}~END\n', "", 0)
    assert good == {"ok": True, "rows": []}

    with pytest.raises(mod.AdapterError) as exc_trunc:
        mod.parse_framed_ps_json('NUVO_QMS_JSON~{"ok":true', "", 0)
    assert exc_trunc.value.code == "QMS_PS_PARSE_ERROR"

    with pytest.raises(mod.AdapterError) as exc_err:
        mod.parse_framed_ps_json('NUVO_QMS_JSON~{"ok":false,"error_code":"ROWCOUNT_MISMATCH","error":"bad"}~END\n', "", 1)
    assert exc_err.value.code == "ROWCOUNT_MISMATCH"

    ps1_path = Path(mod.__file__).resolve().parent / "qms_tracking_exec.ps1"
    raw_bytes = ps1_path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf"), "qms_tracking_exec.ps1 must keep UTF-8 BOM for PowerShell 5.1"
    ps1_text = raw_bytes.decode("utf-8-sig")
    assert "$AllowedWriteColumns" in ps1_text
    assert '"技术部意见"' in ps1_text
    assert '"技术部"' in ps1_text
    assert '"技术日期"' in ps1_text
    assert "after_row" in ps1_text
    assert "System.Data.SqlClient.SqlParameter" in ps1_text or "Parameters.Add" in ps1_text
    assert "IsolationLevel]::Serializable" in ps1_text
    assert "WHERE [ID] = @id AND [跟踪单号] = @trackingNo" in ps1_text
    assert "$affected -ne 1" in ps1_text
    assert "$tx.Rollback()" in ps1_text
    assert "tracking-write-audit.jsonl" in ps1_text


def test_preview_token_expiry_bad_sig_oa_id_required_and_cli_stdin_protocol(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-qms-secret-123")
    monkeypatch.setenv("NUVO_QMS_TRACKING_PREVIEW_STORE", str(tmp_path / "used.json"))

    caller = {"principal": "qa1", "contact_id": "dws:uid_zhy", "account": "庄海燕"}
    row = _make_row(2001, "NG20261212", "01MAT999", "SPEC-X")
    monkeypatch.setattr(mod, "lookup_tracking_rows", lambda tracking_no, record_id=None: [row])
    monkeypatch.setattr(
        mod,
        "execute_tracking_write",
        lambda **kwargs: {
            "ok": True,
            "mode": "commit" if kwargs["commit"] else "dry_run",
            "before": {k: None for k in kwargs["updates"]},
            "after": dict(kwargs["updates"]),
            "diff": [],
            "audit_log": "",
        },
    )

    with pytest.raises(mod.AdapterError) as exc_oa:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20261212",
                    "mode": "oa_sync",
                    "sections": [{"section": "qa_verify", "signer_name": "庄海燕", "fields": {"试用结果": "合格"}}],
                    "commit": False,
                },
            }
        )
    assert exc_oa.value.code == "OA_INSTANCE_ID_REQUIRED"

    expired_tok, _ = mod.mint_preview_token(
        caller=caller,
        operator="庄海燕",
        tracking_no="NG20261212",
        record_id=2001,
        mode="self_sign",
        oa_instance_id="",
        allow_overwrite=False,
        sections=[{"section": "qa_verify", "signer_name": "庄海燕", "fields": {"试用结果": "合格"}}],
        updates={"试用结果": "合格"},
        now_ts=1000,
    )
    with pytest.raises(mod.AdapterError) as exc_exp:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20261212",
                    "mode": "self_sign",
                    "sections": [{"section": "qa_verify", "fields": {"试用结果": "合格"}}],
                    "commit": True,
                    "preview_token": expired_tok,
                    "note": "庄海燕自签确认",
                },
            }
        )
    assert exc_exp.value.code == "PREVIEW_EXPIRED"

    bad_sig_tok = f"ptrk.9999999999.{'a' * 24}.{'b' * 24}"
    with pytest.raises(mod.AdapterError) as exc_sig:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20261212",
                    "mode": "self_sign",
                    "sections": [{"section": "qa_verify", "fields": {"试用结果": "合格"}}],
                    "commit": True,
                    "preview_token": bad_sig_tok,
                    "note": "庄海燕自签确认",
                },
            }
        )
    assert exc_sig.value.code == "PREVIEW_INVALID"

    proc = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve())],
        input=json.dumps(
            {
                "action": "parse_oa",
                "caller": caller,
                "arguments": {
                    "oa_instance_id": "PROC-CLI-1",
                    "operation_records": [
                        {"user_name": "沈曙光", "operation_type": "AGREE", "remark": "审核通过", "date": "2026-12-12"}
                    ],
                },
            },
            ensure_ascii=False,
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    cli_out = json.loads(proc.stdout)
    assert cli_out["ok"] is True
    assert cli_out["matched_sections"]["iqc_review"]["fields"]["部品审核"] == "审核通过 沈曙光 2026.12.12"


def test_oa_sync_operator_isolation_signer_col_mismatch_and_short_qms_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-sec-p0-3")
    monkeypatch.setenv("NUVO_QMS_TRACKING_PREVIEW_STORE", str(tmp_path / "used.json"))
    row = _make_row(2001, "NG20261212", "01MAT999", "SPEC-X")
    monkeypatch.setattr(mod, "lookup_tracking_rows", lambda tracking_no, record_id=None: [row])

    assert mod.resolve_qms_account({"principal": "KSS", "accounts": {"qms": "kss"}}) == "柯尚水"
    assert mod.resolve_qms_account({"principal": "ZHY", "accounts": {"qms": {"nuvo": "zhy", "name": "庄海燕"}}}) == "庄海燕"

    # Warehouse clerk (赵利燕) CANNOT invoke mode="oa_sync" to forge director approval
    wh_caller = {"principal": "ZLY", "contact_id": "dws:zly", "accounts": {"qms": "zly"}}
    with pytest.raises(mod.AdapterError) as exc_op:
        mod.handle_request(
            {
                "action": "write",
                "caller": wh_caller,
                "arguments": {
                    "tracking_no": "NG20261212",
                    "mode": "oa_sync",
                    "oa_instance_id": "OA-FAKE-001",
                    "sections": [
                        {"section": "quality_director_approval", "signer_name": "蔡谓明", "fields": {"副总审批": "同意 蔡谓明 2026.12.12"}}
                    ],
                    "commit": False,
                },
            }
        )
    assert exc_op.value.code == "OA_SYNC_OPERATOR_FORBIDDEN"

    # Even authorized self_sign caller CANNOT write someone else's name into signer_col
    zhy_caller = {"principal": "ZHY", "contact_id": "dws:zhy", "accounts": {"qms": "zhy"}}
    with pytest.raises(mod.AdapterError) as exc_col:
        mod.handle_request(
            {
                "action": "write",
                "caller": zhy_caller,
                "arguments": {
                    "tracking_no": "NG20261212",
                    "mode": "self_sign",
                    "sections": [
                        {
                            "section": "qa_verify",
                            "fields": {"试用结果": "合格", "质管部": "王建"},
                        }
                    ],
                    "commit": False,
                },
            }
        )
    assert exc_col.value.code == "SIGNER_COLUMN_MISMATCH"

    # Follow-up ADD_REMARK comment must not overwrite formal approval in parse_oa_records
    parsed_oa = mod.parse_oa_records(
        oa_instance_id="OA-TEST-002",
        operation_records=[
            {
                "userName": "蔡谓明",
                "operationType": "EXECUTE_TASK_NORMAL",
                "operationResult": "AGREE",
                "remark": "同意放行",
                "date": "2026-12-12T10:00:00+08:00",
            },
            {
                "userName": "蔡谓明",
                "operationType": "ADD_REMARK",
                "remark": "顺便抄送一下",
                "date": "2026-12-12T10:05:00+08:00",
            },
        ],
    )
    dir_app = parsed_oa["matched_sections"]["quality_director_approval"]
    assert dir_app["operation_kind"] == "approved"
    assert "同意放行" in dir_app["fields"]["副总审批"]


def test_no_duplicate_archive_hint_after_final_signoff_and_toctou_binding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-p0-reprint")
    monkeypatch.setenv("NUVO_QMS_TRACKING_PREVIEW_STORE", str(tmp_path / "used.json"))

    # Row ALREADY has all 6 required sections signed (signer + date)
    row_done = _make_row(
        1314,
        "NG20261106",
        "N1J3NT1P110AQ",
        "on 三极管",
        发料员="赵利燕",
        仓库日期="2026.12.10",
        车间负责人="韩建波",
        制造日期="2026.12.10",
        部品部="沈曙光",
        部品日期="2026.12.11",
        质管部="庄海燕",
        质管日期="2026.12.11",
        技术部="杨洪",
        技术日期="2026.12.11",
        副总审批="同意 蔡谓明 2026.12.12",
    )
    current_rows = [row_done]
    monkeypatch.setattr(mod, "lookup_tracking_rows", lambda tracking_no, record_id=None: current_rows)

    def _fake_exec(**kwargs: Any) -> dict[str, Any]:
        merged = mod._merge_row_with_updates(current_rows[0], kwargs["updates"])
        return {
            "ok": True,
            "mode": "commit" if kwargs["commit"] else "dry_run",
            "before": {k: None for k in kwargs["updates"]},
            "after": dict(kwargs["updates"]),
            "before_row": current_rows[0],
            "after_row": merged,
            "diff": [{"column": k, "before": None, "after": v} for k, v in kwargs["updates"].items()],
            "audit_log": "tracking-write-audit.jsonl" if kwargs["commit"] else "",
            "audit_warning": "disk almost full" if kwargs["commit"] else "",
        }

    monkeypatch.setattr(mod, "execute_tracking_write", _fake_exec)

    # 1. Adding optional applicant_opinion AFTER 6/6 emits just_completed_all_required=False
    yjf = {"principal": "YJF", "contact_id": "dws:032061211026226785", "accounts": {"qms": "yjf"}}
    app_args = {
        "tracking_no": "NG20261106",
        "record_id": 1314,
        "mode": "self_sign",
        "sections": [{"section": "applicant_opinion", "fields": {"申请部门意见": "已归档确认 杨建芳 2026.12.12"}}],
    }
    dry = mod.handle_request({"action": "write", "caller": yjf, "arguments": {**app_args, "commit": False}})
    assert dry["just_completed_all_required"] is False

    committed = mod.handle_request(
        {
            "action": "write",
            "caller": yjf,
            "arguments": {**app_args, "commit": True, "preview_token": dry["preview_token"], "note": "采购部补充意见"},
        }
    )
    assert committed["ok"] is True
    assert committed["just_completed_all_required"] is False
    assert "无需重复自动归档打印" in committed["next_action_hint"]
    assert committed["audit_warning"] == "disk almost full"

    # 2. TOCTOU: dry-run at 4/6 (completes_all_required=False), concurrent signer fills 5/6 -> token MUST fail PREVIEW_MISMATCH
    row_four = _make_row(
        1314,
        "NG20261106",
        "N1J3NT1P110AQ",
        "on 三极管",
        发料员="赵利燕",
        仓库日期="2026.12.10",
        车间负责人="韩建波",
        制造日期="2026.12.10",
        部品部="沈曙光",
        部品日期="2026.12.11",
        质管部="庄海燕",
        质管日期="2026.12.11",
    )
    current_rows[:] = [row_four]
    cwm = {"principal": "CWM", "contact_id": "dws:076151470233889596", "accounts": {"qms": "cwm"}}
    cwm_args = {
        "tracking_no": "NG20261106",
        "record_id": 1314,
        "mode": "self_sign",
        "sections": [{"section": "quality_director_approval", "fields": {"副总审批": "同意 蔡谓明 2026.12.12"}}],
    }
    dry_toctou = mod.handle_request({"action": "write", "caller": cwm, "arguments": {**cwm_args, "commit": False}})
    assert dry_toctou["just_completed_all_required"] is False

    # Concurrent signer 杨洪 finishes 5/6 before CWM commits
    current_rows[:] = [mod._merge_row_with_updates(row_four, {"技术部": "杨洪", "技术日期": "2026.12.12"})]
    with pytest.raises(mod.AdapterError) as exc_toctou:
        mod.handle_request(
            {
                "action": "write",
                "caller": cwm,
                "arguments": {
                    **cwm_args,
                    "commit": True,
                    "preview_token": dry_toctou["preview_token"],
                    "note": "蔡谓明并发确认",
                },
            }
        )
    assert exc_toctou.value.code == "PREVIEW_MISMATCH"


def test_parse_oa_outsource_guard_and_draft_lookup_pdf(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. parse_oa_records does NOT emit unsigned outsource_track when 柯尚水 did not approve
    oa_no_kss = mod.parse_oa_records(
        oa_instance_id="OA-NO-KSS",
        form_values={"跟踪单号": "NG20261106", "外包不良数": 0, "外包单位": "某外协厂"},
        operation_records=[
            {"user_name": "庄海燕", "operation_type": "AGREE", "remark": "无异常", "date": "2026-12-12"},
        ],
    )
    assert "outsource_track" not in oa_no_kss["matched_sections"]
    assert all(item["section"] != "outsource_track" for item in oa_no_kss["suggested_updates"])
    assert any("柯尚水" in w for w in oa_no_kss["warnings"])

    # 2. lookup(render_archive_pdf=True) on incomplete row renders draft banner and warns not formal archive
    incomplete_row = _make_row(1314, "NG20261106", "N1J3NT1P110AQ", "on 三极管", 发料员="赵利燕")
    monkeypatch.setattr(mod, "lookup_tracking_rows", lambda tracking_no, record_id=None: [incomplete_row])
    rendered_htmls: list[str] = []

    def _capture_render(h: str, p: Path) -> Path:
        rendered_htmls.append(h)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"%PDF-1.4 draft")
        return p

    monkeypatch.setattr(mod, "render_html_to_pdf", _capture_render)
    monkeypatch.setenv("NUVO_QMS_TRACKING_ARCHIVE_DIR", str(tmp_path / "draft_out"))
    lk_draft = mod.handle_request(
        {
            "action": "lookup",
            "caller": {"principal": "ZHY", "accounts": {"qms": "zhy"}, "lane_dir": str(tmp_path / "lane_zhy")},
            "arguments": {"tracking_no": "NG20261106", "render_archive_pdf": True},
        }
    )
    assert lk_draft["ok"] is True
    assert lk_draft["archive_is_draft"] is True
    assert "不可作正式 ISO 归档" in lk_draft["next_action_hint"]
    assert Path(lk_draft["archive_pdf_path"]).exists()
    assert "草稿预览 — 会签未完成" in rendered_htmls[0]
    assert "不可用于正式 ISO 归档" in rendered_htmls[0]
    assert "替代纸质手签用于 ISO 质量体系归档" not in rendered_htmls[0]


def test_tracking_hardening_oa_verify_node_route_is_done_timeout_and_ps1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    # 1. Signer alone without date does NOT count as done
    partial = _make_row(1314, "NG20261106", "SKU", "desc", 发料员="赵利燕")
    relay = mod.compute_relay_status(partial)
    assert "warehouse_issue" not in relay["completed_sections"]
    full_wh = _make_row(1314, "NG20261106", "SKU", "desc", 发料员="赵利燕", 仓库日期="2026.12.12")
    assert "warehouse_issue" in mod.compute_relay_status(full_wh)["completed_sections"]

    # 2. parse_oa_records prefers OA node activityId/showName over signer-only guess
    parsed = mod.parse_oa_records(
        oa_instance_id="OA-NODE-1",
        form_values={"跟踪单号": "NG20261106"},
        operation_records=[
            {
                "userName": "未知代签人",
                "showName": "质管部验证",
                "activityId": "qa_verify_node",
                "operationType": "AGREE",
                "remark": "验证合格",
                "date": "2026-12-12T10:00:00+08:00",
            }
        ],
    )
    assert "qa_verify" in parsed["matched_sections"]

    # 3. oa_sync fails closed on unapproved OA instance
    monkeypatch.setattr(
        mod,
        "fetch_oa_instance",
        lambda oa_id: {"status": "RUNNING", "processInstanceResult": "", "operationRecords": []},
    )
    with pytest.raises(mod.AdapterError) as exc_oa:
        mod.verify_oa_sync_instance(
            "OA-FAKE",
            [{"section": "iqc_review", "signer_name": "沈曙光"}],
            signers_map=mod.get_section_signers(),
        )
    assert exc_oa.value.code == "OA_INSTANCE_NOT_APPROVED"

    # 4. run_powershell catches TimeoutExpired
    def _boom_to(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=2)

    monkeypatch.setattr(mod.subprocess, "run", _boom_to)
    with pytest.raises(mod.AdapterError) as exc_to:
        mod.run_powershell(tmp_path / "fake.ps1", [], timeout_sec=2)
    assert exc_to.value.code == "QMS_EXEC_TIMEOUT"

    # 5. qms_tracking_exec.ps1 enforces real SQL column schema and overwrite_before
    ps1_txt = (Path(mod.__file__).resolve().with_name("qms_tracking_exec.ps1")).read_text(encoding="utf-8-sig")
    assert "Get-TrackingColumnSchema" in ps1_txt
    assert "OVERWRITE_CONFLICT" in ps1_txt
    assert "overwrite_before" in ps1_txt
    assert "VALUE_TOO_LONG" in ps1_txt


def test_qms_exec_common_defaults_to_nuvosql_ignoring_config_kustomsql() -> None:
    common_txt = (Path(mod.__file__).resolve().with_name("_qms_exec_common.ps1")).read_text(encoding="utf-8-sig")
    assert '[string]$DefaultDatabase = "NUVOSQL"' in common_txt
    assert "[switch]$UseConfigDatabase" in common_txt
    assert 'elseif ($UseConfigDatabase -and $cfg.PSObject.Properties.Name -contains "database"' in common_txt
    assert "elseif ($cfg.PSObject.Properties.Name -contains \"database\"" not in common_txt

