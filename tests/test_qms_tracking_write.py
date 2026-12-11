from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters.qms import qms_tracking_write as mod  # noqa: E402


def _make_row(rec_id: int, tracking_no: str, material: str, spec: str, **bottom_fields: Any) -> dict[str, Any]:
    bottom = {col: None for col in mod.ALL_BOTTOM_HALF_COLUMNS}
    bottom.update(bottom_fields)
    filled = [k for k, v in bottom.items() if v is not None and str(v).strip() != ""]
    return {
        "ID": rec_id,
        "跟踪单号": tracking_no,
        "物料编码": material,
        "型号规格": spec,
        "bottom_half": bottom,
        "filled_columns": filled,
    }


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
    assert tools["qms_tracking_parse_oa"]["action"] == "parse_oa"
    assert tools["qms_tracking_parse_oa"]["lock"] == "qms_read"
    assert tools["qms_tracking_write"]["action"] == "write"
    assert tools["qms_tracking_write"]["lock"] == "qms_tracking_write"
    assert tools["qms_tracking_write"]["dry_run_when"] == {"commit": False}


def test_caller_identity_resolution_and_signer_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    assert mod.resolve_qms_account({"principal": "qa1", "account": "庄海燕"}) == "庄海燕"
    assert mod.resolve_qms_account({"principal": "qa2", "accounts": {"qms": "王建"}}) == "王建"
    assert mod.resolve_qms_account({"principal": "qa3", "account": {"qms": "蔡谓明"}}) == "蔡谓明"

    with pytest.raises(mod.AdapterError) as exc_unb:
        mod.resolve_qms_account({"principal": "anon", "accounts": {"erp": {"newnuvo": "zly"}}})
    assert exc_unb.value.code == "UNBOUND_QMS_ACCOUNT"

    with pytest.raises(mod.AdapterError) as exc_bad:
        mod.resolve_qms_account({"principal": "qa1", "account": "-Commit"})
    assert exc_bad.value.code == "INVALID_QMS_ACCOUNT"

    # Default signers & JSON env override
    defaults = mod.get_section_signers()
    assert defaults["warehouse_issue"] == ("何建军", "赵利燕", "吴丽英")
    assert defaults["workshop_track"] == ("韩建波", "蒋宇安", "洪辉")
    assert defaults["outsource_track"] == ()
    assert defaults["qa_verify"] == ("庄海燕", "王建")
    assert defaults["quality_dept_opinion"] == ("蔡谓明",)
    assert defaults["track_result_review"] == ("沈曙光",)
    assert defaults["vp_approval"] == ("杨洪", "马凌良")

    monkeypatch.setenv("NUVO_QMS_TRACKING_SIGNERS", json.dumps({"qa_verify": ["庄海燕", "王建", "新QA"]}, ensure_ascii=False))
    overridden = mod.get_section_signers()
    assert overridden["qa_verify"] == ("庄海燕", "王建", "新QA")
    assert overridden["vp_approval"] == ("杨洪", "马凌良")

    monkeypatch.setenv("NUVO_QMS_TRACKING_SIGNERS", "{invalid json")
    with pytest.raises(mod.AdapterError) as exc_cfg:
        mod.get_section_signers()
    assert exc_cfg.value.code == "INVALID_SIGNER_CONFIG"


def test_parse_oa_maps_sections_formats_signoffs_and_flags_issues(monkeypatch: pytest.MonkeyPatch) -> None:
    # Ensure pure parser never touches PowerShell
    def _no_ps(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("qms_tracking_parse_oa must never execute PowerShell or DB calls")

    monkeypatch.setattr(mod, "run_powershell", _no_ps)

    res = mod.handle_request(
        {
            "action": "parse_oa",
            "caller": {"principal": "qa_lead", "account": "庄海燕"},
            "arguments": {
                "oa_instance_id": "PROC-20261211-001",
                "form_values": {
                    "跟踪单号": "NG20260904",
                    "料单流水号": "LL20261101",
                    "实发数": "500",
                    "仓库": "原材料仓",
                    "跟踪日期": "2026.11.05",
                    "跟踪数量": "500",
                    "不良数": 2,
                    "产品序号": "SN-001~500",
                    "使用订单号": "SO20261188",
                    "整机型号": "NV-9000",
                    "试用结果": "合格",
                    "下批试用性质": "扩大批量试用",
                    "外包单位": "华兴贴片厂",
                    "外包不良数": 0,
                },
                "operation_records": [
                    {
                        "user_name": "何建军",
                        "user_id": "u_hjj",
                        "operation_type": "EXECUTE_TASK_NORMAL",
                        "remark": "已发料",
                        "date": "2026-11-02",
                    },
                    {
                        "user_name": "韩建波",
                        "user_id": "u_hjb",
                        "operation_type": "EXECUTE_TASK_NORMAL",
                        "remark": "车间贴片正常",
                        "date": "2026-11-05",
                    },
                    {
                        "user_name": "王建",
                        "user_id": "u_wj",
                        "operation_type": "AGREE",
                        "remark": "无异常",
                        "date": "12.11",
                    },
                    {
                        "user_name": "蔡谓明",
                        "user_id": "u_cwm",
                        "operation_type": "AGREE",
                        "remark": "建议扩大批量试用",
                        "date": "2026-11-13",
                    },
                    {
                        "user_name": "杨洪",
                        "user_id": "u_yh",
                        "operation_type": "AGREE",
                        "remark": "同意扩大批量",
                        "date": "2026-12-11",
                    },
                    {
                        "user_name": "路人甲",
                        "user_id": "u_unknown",
                        "operation_type": "AGREE",
                        "remark": "路过同意",
                        "date": "2026-12-11",
                    },
                ],
            },
        }
    )

    assert res["ok"] is True
    assert res["tracking_no"] == "NG20260904"
    assert res["has_rejection"] is False
    assert res["ready_for_write"] is True

    matched = res["matched_sections"]
    assert matched["warehouse_issue"]["fields"]["发料员"] == "何建军"
    assert matched["warehouse_issue"]["fields"]["料单流水号"] == "LL20261101"
    assert matched["workshop_track"]["fields"]["不良数"] == 2
    assert matched["workshop_track"]["fields"]["跟踪日期"] == "2026-11-05"
    assert matched["outsource_track"]["fields"]["外包单位"] == "华兴贴片厂"
    assert matched["outsource_track"]["fields"]["外包不良数"] == 0
    assert matched["qa_verify"]["fields"]["质管部意见"] == "无异常 王建 12.11"
    assert matched["quality_dept_opinion"]["fields"]["部品审核"] == "建议扩大批量试用 蔡谓明 2026.11.13"
    assert matched["quality_dept_opinion"]["fields"]["下批试用性质"] == "扩大批量试用"
    assert matched["vp_approval"]["fields"]["副总审批"] == "同意扩大批量 杨洪 2026.12.11"

    # 沈曙光 (track_result_review) was not in records -> flagged missing
    assert res["missing_required_sections"] == ["track_result_review"]
    # 路人甲 flagged as unrecognized
    assert len(res["unrecognized_signers"]) == 1
    assert res["unrecognized_signers"][0]["user_name"] == "路人甲"


def test_parse_oa_blocks_ready_for_write_on_rejection() -> None:
    res = mod.parse_oa_records(
        oa_instance_id="PROC-20261211-REJ",
        tracking_no="NG20260904",
        operation_records=[
            {
                "user_name": "王建",
                "user_id": "u_wj",
                "operation_type": "AGREE",
                "remark": "无异常",
                "date": "2026-12-10",
            },
            {
                "user_name": "杨洪",
                "user_id": "u_yh",
                "operation_type": "REFUSE",
                "remark": "数据不全，退回补充",
                "date": "2026-12-11",
            },
        ],
    )
    assert res["has_rejection"] is True
    assert res["ready_for_write"] is False
    assert res["suggested_updates"] == []
    assert len(res["rejected_records"]) == 1
    assert res["rejected_records"][0]["user_name"] == "杨洪"


def test_lookup_and_multi_row_record_id_enforcement(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-qms-secret-999")
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(tmp_path / "used.json"))

    three_rows = [
        _make_row(1315, "NG20260904", "01MAT001", "CAP-10uF"),
        _make_row(1316, "NG20260904", "01MAT002", "RES-10K"),
        _make_row(1317, "NG20260904", "01MAT003", "IC-MCU32"),
    ]
    monkeypatch.setattr(mod, "lookup_tracking_rows", lambda tracking_no, record_id=None: three_rows)

    caller = {"principal": "qa_lead", "contact_id": "dws:uid_zhy", "account": "庄海燕"}

    # Lookup returns all 3 rows and flags requires_record_id=True
    lk = mod.handle_request({"action": "lookup", "caller": caller, "arguments": {"tracking_no": "NG20260904"}})
    assert lk["ok"] is True
    assert lk["row_count"] == 3
    assert lk["requires_record_id"] is True
    assert [r["ID"] for r in lk["rows"]] == [1315, 1316, 1317]

    # Write without record_id MUST fail with RECORD_ID_REQUIRED
    with pytest.raises(mod.AdapterError) as exc_req:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20260904",
                    "mode": "self_sign",
                    "sections": [{"section": "qa_verify", "fields": {"质管部意见": "无异常 庄海燕 2026.12.11"}}],
                    "commit": False,
                },
            }
        )
    assert exc_req.value.code == "RECORD_ID_REQUIRED"
    assert len(exc_req.value.details["matching_rows"]) == 3

    # Non-existent record_id under this tracking_no MUST fail with TRACKING_RECORD_NOT_FOUND
    with pytest.raises(mod.AdapterError) as exc_miss:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20260904",
                    "record_id": 9999,
                    "mode": "self_sign",
                    "sections": [{"section": "qa_verify", "fields": {"质管部意见": "无异常 庄海燕 2026.12.11"}}],
                    "commit": False,
                },
            }
        )
    assert exc_miss.value.code == "TRACKING_RECORD_NOT_FOUND"


def test_mode_authorization_self_sign_zero_impersonation_and_column_validation() -> None:
    signers = mod.get_section_signers()

    # self_sign: 王建 can sign qa_verify
    secs, updates = mod.parse_and_authorize_sections(
        [{"section": "qa_verify", "fields": {"质管部意见": "无异常 王建 12.11", "试用结果": "合格"}}],
        mode="self_sign",
        operator="王建",
        signers_map=signers,
    )
    assert secs[0]["signer_name"] == "王建"
    assert updates["试用结果"] == "合格"

    # self_sign: impersonating 杨洪 MUST be blocked
    with pytest.raises(mod.AdapterError) as exc_imp:
        mod.parse_and_authorize_sections(
            [{"section": "vp_approval", "signer_name": "杨洪", "fields": {"副总审批": "同意 杨洪 2026.12.11"}}],
            mode="self_sign",
            operator="王建",
            signers_map=signers,
        )
    assert exc_imp.value.code == "SELF_SIGN_IMPERSONATION_BLOCKED"

    # self_sign: signing unauthorized section without signer_name MUST be blocked
    with pytest.raises(mod.AdapterError) as exc_unauth:
        mod.parse_and_authorize_sections(
            [{"section": "vp_approval", "fields": {"副总审批": "同意 王建 2026.12.11"}}],
            mode="self_sign",
            operator="王建",
            signers_map=signers,
        )
    assert exc_unauth.value.code == "SELF_SIGN_UNAUTHORIZED_SECTION"

    # oa_sync: unauthorized signer for vp_approval rejected
    with pytest.raises(mod.AdapterError) as exc_oa_bad:
        mod.parse_and_authorize_sections(
            [{"section": "vp_approval", "signer_name": "王建", "fields": {"副总审批": "同意"}}],
            mode="oa_sync",
            operator="庄海燕",
            signers_map=signers,
        )
    assert exc_oa_bad.value.code == "UNAUTHORIZED_SIGNER"

    # oa_sync: outsource_track is open (empty signers)
    secs_out, upd_out = mod.parse_and_authorize_sections(
        [{"section": "outsource_track", "fields": {"外包单位": "外协厂A", "外包不良数": 3}}],
        mode="oa_sync",
        operator="庄海燕",
        signers_map=signers,
    )
    assert secs_out[0]["section"] == "outsource_track"
    assert upd_out["外包不良数"] == 3

    # Column outside section allowlist or header column rejected
    for bad_col in ("副总审批", "ID", "跟踪单号", "物料编码"):
        with pytest.raises(mod.AdapterError) as exc_col:
            mod.parse_and_authorize_sections(
                [{"section": "qa_verify", "signer_name": "王建", "fields": {bad_col: "x"}}],
                mode="oa_sync",
                operator="庄海燕",
                signers_map=signers,
            )
        assert exc_col.value.code == "COLUMN_NOT_ALLOWED_FOR_SECTION"

    # Conflicting column between quality_dept_opinion and track_result_review in one write
    with pytest.raises(mod.AdapterError) as exc_conf:
        mod.parse_and_authorize_sections(
            [
                {"section": "quality_dept_opinion", "signer_name": "蔡谓明", "fields": {"部品审核": "A"}},
                {"section": "track_result_review", "signer_name": "沈曙光", "fields": {"部品审核": "B"}},
            ],
            mode="oa_sync",
            operator="庄海燕",
            signers_map=signers,
        )
    assert exc_conf.value.code == "CONFLICTING_COLUMN_UPDATE"

    # Type validation: smallint and datetime bounds
    with pytest.raises(mod.AdapterError):
        mod.validate_column_value("不良数", -1)
    with pytest.raises(mod.AdapterError):
        mod.validate_column_value("不良数", 40000)
    with pytest.raises(mod.AdapterError):
        mod.validate_column_value("外包不良数", True)
    with pytest.raises(mod.AdapterError):
        mod.validate_column_value("跟踪日期", "not-a-date")
    assert mod.validate_column_value("跟踪日期", "2026.12.11") == "2026-12-11"
    assert mod.validate_column_value("不良数", "12") == 12


def test_overwrite_protection_and_two_phase_preview_token_closure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-qms-secret-123")
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(tmp_path / "used.json"))

    row_filled = _make_row(1316, "NG20260904", "01MAT002", "RES-10K", 副总审批="旧意见 杨洪 2026.11.01")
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
                        {"section": "vp_approval", "signer_name": "杨洪", "fields": {"副总审批": "同意扩大批量 杨洪 2026.12.11"}}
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
                    {"section": "vp_approval", "signer_name": "杨洪", "fields": {"副总审批": "同意扩大批量 杨洪 2026.12.11"}}
                ],
                "allow_overwrite": True,
                "commit": False,
            },
        }
    )
    assert ov_dry["ok"] is True
    assert ov_dry["preview_token"].startswith("ptrk.")

    # 3. Full two-phase closure on empty row ID=1315
    base_args = {
        "tracking_no": "NG20260904",
        "record_id": 1315,
        "mode": "oa_sync",
        "oa_instance_id": "PROC-20261211-888",
        "sections": [
            {
                "section": "quality_dept_opinion",
                "signer_name": "蔡谓明",
                "fields": {
                    "部品审核": "建议扩大批量试用 蔡谓明 2026.11.13",
                    "部品部": "蔡谓明",
                    "部品日期": "2026.11.13",
                },
            },
            {
                "section": "vp_approval",
                "signer_name": "杨洪",
                "fields": {"副总审批": "同意扩大批量 杨洪 2026.12.11"},
            },
        ],
    }

    # Direct commit without token fails
    with pytest.raises(mod.AdapterError) as exc_no_tok:
        mod.handle_request(
            {"action": "write", "caller": caller, "arguments": {**base_args, "commit": True, "note": "私聊确认回写"}}
        )
    assert exc_no_tok.value.code == "PREVIEW_REQUIRED"

    # Missing note fails
    dry_res = mod.handle_request({"action": "write", "caller": caller, "arguments": {**base_args, "commit": False}})
    token = dry_res["preview_token"]
    assert dry_res["mode"] == "dry_run"
    assert token.startswith("ptrk.")
    assert captured[-1]["commit"] is False

    with pytest.raises(mod.AdapterError) as exc_note:
        mod.handle_request(
            {"action": "write", "caller": caller, "arguments": {**base_args, "commit": True, "preview_token": token, "note": "ok"}}
        )
    assert exc_note.value.code == "CONFIRM_NOTE_REQUIRED"

    # Tampered record_id fails with PREVIEW_MISMATCH
    with pytest.raises(mod.AdapterError) as exc_tamper:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    **base_args,
                    "record_id": 1316,
                    "allow_overwrite": True,
                    "commit": True,
                    "preview_token": token,
                    "note": "私聊确认回写",
                },
            }
        )
    assert exc_tamper.value.code == "PREVIEW_MISMATCH"

    # Exact match commit succeeds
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
    assert captured[-1]["commit"] is True
    assert captured[-1]["oa_instance_id"] == "PROC-20261211-888"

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


def test_ps_framed_json_parser_and_ps1_safety_invariants() -> None:
    good = mod.parse_framed_ps_json('NUVO_QMS_JSON~{"ok":true,"rows":[]}~END\n', "", 0)
    assert good == {"ok": True, "rows": []}

    with pytest.raises(mod.AdapterError) as exc_trunc:
        mod.parse_framed_ps_json('NUVO_QMS_JSON~{"ok":true', "", 0)
    assert exc_trunc.value.code == "QMS_PS_PARSE_ERROR"

    with pytest.raises(mod.AdapterError) as exc_err:
        mod.parse_framed_ps_json('NUVO_QMS_JSON~{"ok":false,"error_code":"ROWCOUNT_MISMATCH","error":"bad"}~END\n', "", 1)
    assert exc_err.value.code == "ROWCOUNT_MISMATCH"

    # Verify qms_tracking_exec.ps1 contains every required SQL safety guard
    ps1_path = Path(mod.__file__).resolve().parent / "qms_tracking_exec.ps1"
    ps1_text = ps1_path.read_text(encoding="utf-8")
    assert "$AllowedWriteColumns" in ps1_text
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
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(tmp_path / "used.json"))

    caller = {"principal": "qa2", "contact_id": "dws:uid_wj", "account": "王建"}
    row = _make_row(2001, "NG20261211", "01MAT999", "SPEC-X")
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

    # oa_sync without oa_instance_id MUST fail
    with pytest.raises(mod.AdapterError) as exc_oa:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20261211",
                    "mode": "oa_sync",
                    "sections": [{"section": "qa_verify", "signer_name": "王建", "fields": {"试用结果": "合格"}}],
                    "commit": False,
                },
            }
        )
    assert exc_oa.value.code == "OA_INSTANCE_ID_REQUIRED"

    # Expired preview_token rejected
    expired_tok, _ = mod.mint_preview_token(
        caller=caller,
        operator="王建",
        tracking_no="NG20261211",
        record_id=2001,
        mode="self_sign",
        oa_instance_id="",
        allow_overwrite=False,
        sections=[{"section": "qa_verify", "signer_name": "王建", "fields": {"试用结果": "合格"}}],
        updates={"试用结果": "合格"},
        now_ts=1000,
    )
    with pytest.raises(mod.AdapterError) as exc_exp:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20261211",
                    "mode": "self_sign",
                    "sections": [{"section": "qa_verify", "fields": {"试用结果": "合格"}}],
                    "commit": True,
                    "preview_token": expired_tok,
                    "note": "王建自签确认",
                },
            }
        )
    assert exc_exp.value.code == "PREVIEW_EXPIRED"

    # Bad signature rejected
    bad_sig_tok = f"ptrk.9999999999.{'a' * 24}.{'b' * 24}"
    with pytest.raises(mod.AdapterError) as exc_sig:
        mod.handle_request(
            {
                "action": "write",
                "caller": caller,
                "arguments": {
                    "tracking_no": "NG20261211",
                    "mode": "self_sign",
                    "sections": [{"section": "qa_verify", "fields": {"试用结果": "合格"}}],
                    "commit": True,
                    "preview_token": bad_sig_tok,
                    "note": "王建自签确认",
                },
            }
        )
    assert exc_sig.value.code == "PREVIEW_INVALID"

    # CLI stdin -> stdout parse_oa roundtrip
    proc = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve())],
        input=json.dumps(
            {
                "action": "parse_oa",
                "caller": caller,
                "arguments": {
                    "oa_instance_id": "PROC-CLI-1",
                    "operation_records": [
                        {"user_name": "沈曙光", "operation_type": "AGREE", "remark": "审核通过", "date": "2026-12-11"}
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
    assert cli_out["matched_sections"]["track_result_review"]["fields"]["部品审核"] == "审核通过 沈曙光 2026.12.11"


def test_oa_sync_operator_isolation_signer_col_mismatch_and_short_qms_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-sec-p0-3")
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(tmp_path / "used.json"))
    row = _make_row(2001, "NG20261211", "01MAT999", "SPEC-X")
    monkeypatch.setattr(mod, "lookup_tracking_rows", lambda tracking_no, record_id=None: [row])

    # 1. Unified short QMS account code ('wj' / {'nuvo':'wj','name':'王建'}) works identically to qms_qa
    assert mod.resolve_qms_account({"principal": "WJ", "accounts": {"qms": "wj"}}) == "王建"
    assert mod.resolve_qms_account({"principal": "ZHY", "accounts": {"qms": {"nuvo": "zhy", "name": "庄海燕"}}}) == "庄海燕"

    # 2. Warehouse clerk (何建军) CANNOT invoke mode="oa_sync" to forge VP approval
    wh_caller = {"principal": "HJJ", "contact_id": "dws:hjj", "accounts": {"qms": "hjj"}}
    with pytest.raises(mod.AdapterError) as exc_op:
        mod.handle_request(
            {
                "action": "write",
                "caller": wh_caller,
                "arguments": {
                    "tracking_no": "NG20261211",
                    "mode": "oa_sync",
                    "oa_instance_id": "OA-FAKE-001",
                    "sections": [
                        {"section": "vp_approval", "signer_name": "杨洪", "fields": {"副总审批": "同意 杨洪 2026.12.11"}}
                    ],
                    "commit": False,
                },
            }
        )
    assert exc_op.value.code == "OA_SYNC_OPERATOR_FORBIDDEN"

    # 3. Even authorized self_sign caller CANNOT write someone else's name into signer_col
    wj_caller = {"principal": "WJ", "contact_id": "dws:wj", "accounts": {"qms": "wj"}}
    with pytest.raises(mod.AdapterError) as exc_col:
        mod.handle_request(
            {
                "action": "write",
                "caller": wj_caller,
                "arguments": {
                    "tracking_no": "NG20261211",
                    "mode": "self_sign",
                    "sections": [
                        {
                            "section": "qa_verify",
                            "fields": {"试用结果": "合格", "质管部": "庄海燕"},
                        }
                    ],
                    "commit": False,
                },
            }
        )
    assert exc_col.value.code == "SIGNER_COLUMN_MISMATCH"

    # 4. Follow-up ADD_REMARK comment must not overwrite formal approval in parse_oa_records
    parsed_oa = mod.parse_oa_records(
        oa_instance_id="OA-TEST-002",
        operation_records=[
            {
                "userName": "杨洪",
                "operationType": "EXECUTE_TASK_NORMAL",
                "operationResult": "AGREE",
                "remark": "同意放行",
                "date": "2026-12-11T10:00:00+08:00",
            },
            {
                "userName": "杨洪",
                "operationType": "ADD_REMARK",
                "remark": "顺便抄送一下",
                "date": "2026-12-11T10:05:00+08:00",
            },
        ]
    )
    vp = parsed_oa["matched_sections"]["vp_approval"]
    assert vp["operation_kind"] == "approved"
    assert "同意放行" in vp["fields"]["副总审批"]

