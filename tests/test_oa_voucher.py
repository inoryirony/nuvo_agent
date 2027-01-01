"""Unit tests for adapters.docs.oa_voucher."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import AdapterError  # noqa: E402
from adapters.docs import oa_voucher  # noqa: E402

PROC_CODE = "PROC-BDCED8E0-28F9-4B75-9AFA-82B6D7C4B59E"

NAMES = {
    "123545315221803044": "叶贵桃",
    "014816034226327945": "柯尚水",
    "0451084512747444": "钱主管",
    "1635134918788739": "徐皓",
    "021928301638672783": "马凌良",
    "176625000629264569": "王月叶",
    "998877665544332211": "林人事",
}


@pytest.fixture(autouse=True)
def _isolate_user_name_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_USER_CACHE_FILE", str(tmp_path / "oa-user-name-cache.json"))


def _fake_runner_for(detail: dict) -> oa_voucher.DwsRunner:
    def _run(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        if cmd[1:4] == ["oa", "approval", "detail"]:
            return 0, json.dumps({"errcode": 0, "result": detail}, ensure_ascii=False), ""
        if cmd[1:4] == ["contact", "user", "get"]:
            uid = cmd[cmd.index("--user-id") + 1]
            return (
                0,
                json.dumps(
                    {"success": True, "result": [{"orgEmployeeModel": {"orgUserName": NAMES.get(uid, uid)}}]},
                    ensure_ascii=False,
                ),
                "",
            )
        return 1, "", f"unexpected cmd: {cmd}"

    return _run


def _ye_detail() -> dict:
    return {
        "processCode": PROC_CODE,
        "businessId": "202612211302000152306",
        "processInstanceId": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335",
        "originatorUserid": "123545315221803044",
        "originatorDeptName": "生产副总-采购部",
        "status": "COMPLETED",
        "processInstanceResult": "agree",
        "formValueVOS": [
            {"name": "申请日期", "value": "2026-12-21", "extValue": None},
            {"name": "收款单位", "value": "深圳市集电通实业有限公司", "extValue": None},
            {"name": "付款金额（元）", "value": "1990", "extValue": '{"upper":"壹仟玖佰玖拾元整"}'},
            {"name": "用款用途", "value": "货款（款到发货-双峰保险丝）", "extValue": None},
        ],
        "operationRecords": [
            {"type": "START_PROCESS_INSTANCE", "result": "NONE", "userId": "123545315221803044", "showName": "提交申请", "date": 1797829335881, "remark": None},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "014816034226327945", "showName": "部门主管", "date": 1797833729958, "remark": ""},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "1635134918788739", "showName": "财务主管", "date": 1797833832150, "remark": "确认"},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "021928301638672783", "showName": "总经理", "date": 1797834054523, "remark": ""},
        ],
        "tasks": [],
    }


def _wang_detail() -> dict:
    return {
        "processCode": PROC_CODE,
        "businessId": "202612140957000069558",
        "processInstanceId": "3KFlA6yxRjusKD5yabOdBA07561797213426",
        "originatorUserid": "176625000629264569",
        "originatorDeptName": "财务部",
        "status": "COMPLETED",
        "processInstanceResult": "agree",
        "formValueVOS": [
            {"name": "申请日期", "value": "2026-12-14", "extValue": None},
            {"name": "收款单位", "value": "杭州迈旭电器<script>alert(1)</script>", "extValue": None},
            {"name": "账号", "value": "3301041060009558440", "extValue": None},
            {"name": "开户银行", "value": "杭州银行杭州紫金港小微综合支行", "extValue": None},
            {"name": "本次付款金额（元）", "value": "220000", "extValue": None},
            {"name": "用款用途", "value": "往来款", "extValue": None},
        ],
        "operationRecords": [
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "1635134918788739", "showName": "审批人", "date": 1797213648100, "remark": "同意"},
            {"type": "EXECUTE_TASK_AUTO", "result": "AGREE", "userId": "1635134918788739", "showName": "审批人", "date": 1797213648151, "remark": None},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "021928301638672783", "showName": "审批人", "date": 1797213915883, "remark": ""},
        ],
        "tasks": [],
    }


def test_dm_only_blocks_group_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    with pytest.raises(AdapterError) as exc:
        oa_voucher.handle_render(
            {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
            {"chat_type": "group", "contact_id": "dws:1635134918788739"},
            dws_runner=_fake_runner_for(_ye_detail()),
        )
    assert exc.value.code == "DM_ONLY"


def test_process_code_allowlist_blocks_other_templates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    bad = _ye_detail()
    bad["processCode"] = "PROC-SALARY-SECRET"
    with pytest.raises(AdapterError) as exc:
        oa_voucher.handle_render(
            {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
            {"chat_type": "single", "contact_id": "dws:1635134918788739", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(bad),
        )
    assert exc.value.code == "PROCESS_CODE_NOT_ALLOWED"


def test_non_participant_access_denied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    with pytest.raises(AdapterError) as exc:
        oa_voucher.handle_render(
            {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
            {"chat_type": "single", "contact_id": "dws:999999999999", "principal": "OTHER", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(_ye_detail()),
        )
    assert exc.value.code == "ACCESS_DENIED"


def test_cc_recipient_in_operation_records_and_lowercase_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    detail = _ye_detail()
    detail.pop("ccUserIds", None)
    detail["ccUserids"] = [None, "111222333444"]
    ops = list(detail.get("operationRecords") or [])
    ops.append(
        {
            "type": "EXECUTE_TASK_NORMAL",
            "userId": "014816034226327945",
            "ccUserIds": [None],
        }
    )
    ops.append(
        {
            "type": "PROCESS_CC",
            "showName": "抄送人",
            "result": "NONE",
            "userId": "123545315221803044",
            "ccUserIds": ["176625000629264569"],
        }
    )
    detail["operationRecords"] = ops

    participants = oa_voucher._collect_participants(detail)
    assert "176625000629264569" in participants
    assert "111222333444" in participants
    assert "None" not in participants

    res = oa_voucher.handle_render(
        {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
        {"chat_type": "single", "contact_id": "dws:176625000629264569", "principal": "CC_ONLY", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(detail),
        pdf_renderer=lambda html_doc, pdf_path, png_path: 1,
    )
    assert res["ok"] is True

    with pytest.raises(AdapterError) as exc:
        oa_voucher.handle_render(
            {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
            {"chat_type": "single", "contact_id": "dws:999999999999", "principal": "OTHER", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(detail),
            pdf_renderer=lambda html_doc, pdf_path, png_path: 1,
        )
    assert exc.value.code == "ACCESS_DENIED"


def test_scoped_read_grant_allows_only_configured_voucher_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    monkeypatch.setenv("NUVO_OA_VOUCHER_READ_GRANTS", "WYY:payment,reimbursement; malformed ; ")

    # Non-participant WYY can print payment voucher
    detail = _ye_detail()
    detail.pop("ccUserIds", None)
    detail["operationRecords"] = [
        {"type": "EXECUTE_TASK_NORMAL", "userId": "014816034226327945", "ccUserIds": [None]}
    ]
    res = oa_voucher.handle_render(
        {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
        {"chat_type": "single", "contact_id": "dws:176625000629264569", "principal": "WYY", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(detail),
        pdf_renderer=lambda html_doc, pdf_path, png_path: 1,
    )
    assert res["ok"] is True

    # Non-participant OTHER is still denied
    with pytest.raises(AdapterError) as exc:
        oa_voucher.handle_render(
            {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
            {"chat_type": "single", "contact_id": "dws:999999999999", "principal": "OTHER", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(detail),
            pdf_renderer=lambda html_doc, pdf_path, png_path: 1,
        )
    assert exc.value.code == "ACCESS_DENIED"

    # WYY is NOT granted material_issue (scoped only to payment,reimbursement)
    mat_detail = dict(detail)
    mat_detail["processCode"] = oa_voucher.MATERIAL_ISSUE_PROCESS_CODE
    with pytest.raises(AdapterError) as exc2:
        oa_voucher.handle_render(
            {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
            {"chat_type": "single", "contact_id": "dws:176625000629264569", "principal": "WYY", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(mat_detail),
            pdf_renderer=lambda html_doc, pdf_path, png_path: 1,
        )
    assert exc2.value.code == "ACCESS_DENIED"

    # WYY is NOT promoted to template admin
    assert "WYY" not in oa_voucher._admin_principals()

    # Duplicate entries merge cleanly
    monkeypatch.setenv("NUVO_OA_VOUCHER_READ_GRANTS", "WYY:payment; WYY:reimbursement")
    assert oa_voucher._voucher_read_grants() == {"WYY": frozenset({"payment", "reimbursement"})}


def test_ye_guitao_blank_bank_fields_and_named_roles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    captured: dict[str, str] = {}

    def _fake_pdf(html_doc: str, pdf_path: Path, png_path: Path) -> int:
        captured["html"] = html_doc
        return 1

    res = oa_voucher.handle_render(
        {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
        {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(_ye_detail()),
        pdf_renderer=_fake_pdf,
    )
    assert res["ok"] is True
    assert res["pages"] == 1
    assert res["warnings"] == []
    assert res["summary"]["account"] == ""
    assert res["summary"]["bank"] == ""
    assert res["summary"]["amount_num"] == "1,990.00"
    assert res["summary"]["amount_upper"] == "壹仟玖佰玖拾元整"
    assert [s["name"] for s in res["summary"]["approvals"]] == ["柯尚水", "徐皓", "马凌良"]
    assert res["summary"]["extra_approvals"] == []
    assert "其他审批" not in captured["html"]
    assert "免责" not in captured["html"]
    assert "本单由罗孚" not in captured["html"]
    assert "确认" in captured["html"]


def test_wang_yueye_generic_approver_dedup_fallback_upper_and_html_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    captured: dict[str, str] = {}

    def _fake_pdf(html_doc: str, pdf_path: Path, png_path: Path) -> int:
        captured["html"] = html_doc
        return 1

    res = oa_voucher.handle_render(
        {"proc_inst_id": "3KFlA6yxRjusKD5yabOdBA07561797213426"},
        {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(_wang_detail()),
        pdf_renderer=_fake_pdf,
    )
    assert res["ok"] is True
    assert res["warnings"] == []
    assert res["summary"]["account"] == "3301041060009558440"
    assert res["summary"]["amount_num"] == "220,000.00"
    assert res["summary"]["amount_upper"] == "贰拾贰万元整"
    assert [s["name"] for s in res["summary"]["approvals"]] == ["", "", ""]
    assert [s["name"] for s in res["summary"]["extra_approvals"]] == ["徐皓", "马凌良"]
    assert "其他审批" in captured["html"]
    assert "<script>" not in captured["html"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in captured["html"]


def test_invalid_proc_inst_id_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    with pytest.raises(AdapterError) as exc:
        oa_voucher.handle_render(
            {"proc_inst_id": "../../etc/passwd"},
            {"chat_type": "single", "contact_id": "dws:1635134918788739", "lane_dir": str(tmp_path / "lane")},
        )
    assert exc.value.code == "INVALID_PROC_INST_ID"


def _reimbursement_detail() -> dict:
    return {
        "processCode": oa_voucher.REIMBURSEMENT_PROCESS_CODE,
        "businessId": "202612211628000436058",
        "processInstanceId": "_bswpSEXRiq0PW2h2DsMYw07561797841723",
        "originatorUserid": "014816034226327945",
        "createTime": 1797841723000,
        "status": "COMPLETED",
        "processInstanceResult": "agree",
        "formValueVOS": [
            {
                "componentType": "TableField",
                "id": "TableField-MINGXI",
                "name": "报销明细",
                "value": json.dumps(
                    [
                        {
                            "rowValue": [
                                {"label": "报销内容", "value": "京东会员年费<script>x</script>", "key": "报销类别"},
                                {"label": "金额（元）", "value": "299.0", "key": "MoneyField_NHDKFHV624G0"},
                            ]
                        }
                    ],
                    ensure_ascii=False,
                ),
                "extValue": json.dumps(
                    {"statValue": [{"id": "MoneyField_NHDKFHV624G0", "label": "总金额（元）", "upper": "贰佰玖拾玖元整", "num": "299"}]},
                    ensure_ascii=False,
                ),
            },
            {
                "componentType": "DDPhotoField",
                "id": "图片",
                "name": "图片",
                "value": '["https://static.dingtalk.com/media/sample.jpg"]',
            },
        ],
        "operationRecords": [
            {"type": "START_PROCESS_INSTANCE", "result": "NONE", "userId": "014816034226327945", "showName": "提交申请", "date": 1797841723338},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "0451084512747444", "showName": "直接主管", "date": 1797841908352, "remark": ""},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "1635134918788739", "showName": "财务主管", "date": 1797842068049, "remark": "确认"},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "021928301638672783", "showName": "总经理", "date": 1797843217508, "remark": ""},
        ],
        "tasks": [],
    }


def test_reimbursement_voucher_render_and_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    captured: dict[str, str] = {}

    def _fake_pdf(html_doc: str, pdf_path: Path, png_path: Path) -> int:
        captured["html"] = html_doc
        return 1

    res = oa_voucher.handle_render(
        {"proc_inst_id": "_bswpSEXRiq0PW2h2DsMYw07561797841723"},
        {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(_reimbursement_detail()),
        pdf_renderer=_fake_pdf,
    )
    assert res["ok"] is True
    assert res["warnings"] == []
    assert res["summary"]["voucher_type"] == "reimbursement"
    assert res["summary"]["title"] == "费用报销单"
    assert res["pdf_path"].endswith("费用报销单_202612211628000436058.pdf")
    assert res["summary"]["amount_num"] == "299.00"
    assert res["summary"]["amount_upper"] == "贰佰玖拾玖元整"
    assert res["summary"]["photo_count"] == 1
    assert [s["name"] for s in res["summary"]["approvals"]] == ["钱主管", "徐皓", "马凌良"]
    assert res["summary"]["extra_approvals"] == []
    assert "其他审批" not in captured["html"]
    assert "<h1>费用报销单</h1>" in captured["html"]
    assert "审批编号" not in captured["html"]
    assert "原始凭证" not in captured["html"]
    assert "汇总（大写）" in captured["html"]
    assert "¥ " not in captured["html"]
    assert (
        captured["html"].index("主管签字")
        < captured["html"].index("总经理签字")
        < captured["html"].index("财务签字")
    )
    assert "<script>" not in captured["html"]
    assert "&lt;script&gt;x&lt;/script&gt;" in captured["html"]
    assert "<img " not in captured["html"]


def test_two_step_named_and_unmapped_approval_no_misplacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    detail = _ye_detail()
    detail["operationRecords"] = [
        {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "014816034226327945", "showName": "部门主管", "date": 1797833729958, "remark": ""},
        {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "998877665544332211", "showName": "人事", "date": 1797833900000, "remark": "已核"},
    ]
    captured: dict[str, str] = {}

    def _fake_pdf(html_doc: str, pdf_path: Path, png_path: Path) -> int:
        captured["html"] = html_doc
        return 1

    res = oa_voucher.handle_render(
        {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
        {"chat_type": "single", "contact_id": "dws:014816034226327945", "principal": "KS", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(detail),
        pdf_renderer=_fake_pdf,
    )
    assert [s["name"] for s in res["summary"]["approvals"]] == ["柯尚水", "", ""]
    assert res["summary"]["extra_approvals"] == [
        {
            "role": "人事",
            "status": "已同意",
            "name": "林人事",
            "meta": res["summary"]["extra_approvals"][0]["meta"],
        }
    ]
    assert "其他审批" in captured["html"]
    assert "人事：" in captured["html"]
    assert "林人事" in captured["html"]


def test_four_step_approval_puts_extra_in_other_row_not_finance_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    detail = _reimbursement_detail()
    detail["operationRecords"].append(
        {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "998877665544332211", "showName": "人事复核", "date": 1797844000000, "remark": ""},
    )
    detail["operationRecords"].append(
        {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "176625000629264569", "showName": "副总经理", "date": 1797844100000, "remark": ""},
    )
    captured: dict[str, str] = {}

    def _fake_pdf(html_doc: str, pdf_path: Path, png_path: Path) -> int:
        captured["html"] = html_doc
        return 1

    res = oa_voucher.handle_render(
        {"proc_inst_id": "_bswpSEXRiq0PW2h2DsMYw07561797841723"},
        {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(detail),
        pdf_renderer=_fake_pdf,
    )
    assert [s["name"] for s in res["summary"]["approvals"]] == ["钱主管", "徐皓", "马凌良"]
    assert [(x["role"], x["name"]) for x in res["summary"]["extra_approvals"]] == [
        ("人事复核", "林人事"),
        ("副总经理", "王月叶"),
    ]
    assert "其他审批" in captured["html"]
    assert "人事复核：林人事（已同意）" in captured["html"]
    assert "副总经理：王月叶（已同意）" in captured["html"]


def test_missing_critical_fields_fail_closed_for_both_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))

    def _fake_pdf(html_doc: str, pdf_path: Path, png_path: Path) -> int:
        return 1

    pay_missing = _ye_detail()
    pay_missing["originatorUserid"] = ""
    pay_missing["formValueVOS"] = [
        {"name": "申请日期", "value": "2026-12-21"},
        {"name": "付款金额（元）", "value": "not-a-number"},
    ]
    with pytest.raises(AdapterError) as exc_pay:
        oa_voucher.handle_render(
            {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
            {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(pay_missing),
            pdf_renderer=_fake_pdf,
        )
    assert exc_pay.value.code == "REQUIRED_FIELDS_MISSING"
    assert "申请人" in exc_pay.value.message
    assert "收款单位" in exc_pay.value.message
    assert "付款金额" in exc_pay.value.message
    assert "用款用途" in exc_pay.value.message

    reimb_missing = _reimbursement_detail()
    reimb_missing["originatorUserid"] = ""
    reimb_missing["formValueVOS"] = [
        {"name": "报销明细", "id": "TableField-MINGXI", "value": "[broken-json", "extValue": "{}"},
    ]
    with pytest.raises(AdapterError) as exc_reimb:
        oa_voucher.handle_render(
            {"proc_inst_id": "_bswpSEXRiq0PW2h2DsMYw07561797841723"},
            {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(reimb_missing),
            pdf_renderer=_fake_pdf,
        )
    assert exc_reimb.value.code == "REQUIRED_FIELDS_MISSING"
    assert "报销人" in exc_reimb.value.message
    assert "报销明细" in exc_reimb.value.message
    assert "报销总金额" in exc_reimb.value.message


def test_print_pagination_css_and_thead_present(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    pages_html: dict[str, str] = {}

    for key, detail, pid in (
        ("payment", _ye_detail(), "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"),
        ("reimbursement", _reimbursement_detail(), "_bswpSEXRiq0PW2h2DsMYw07561797841723"),
    ):
        def _cap(html_doc: str, pdf_path: Path, png_path: Path, k: str = key) -> int:
            pages_html[k] = html_doc
            return 1

        oa_voucher.handle_render(
            {"proc_inst_id": pid},
            {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(detail),
            pdf_renderer=_cap,
        )

    for html_doc in pages_html.values():
        assert "@media print" in html_doc
        assert "thead { display: table-header-group; }" in html_doc
        assert "break-inside: avoid;" in html_doc
        assert "page-break-inside: avoid;" in html_doc
    assert "<thead>" in pages_html["reimbursement"]
    assert "<tbody>" in pages_html["reimbursement"]


def test_user_name_cache_ttl_hit_stale_and_corrupt(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache" / "oa-user-name-cache.json"
    calls: list[str] = []
    now = [1_800_000_000.0]

    def _runner(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        uid = cmd[cmd.index("--user-id") + 1]
        calls.append(uid)
        return (
            0,
            json.dumps(
                {"success": True, "result": [{"orgEmployeeModel": {"orgUserName": NAMES.get(uid, uid)}}]},
                ensure_ascii=False,
            ),
            "",
        )

    # 1. Cold miss writes cache file atomically
    r1 = oa_voucher._make_name_resolver(_runner, cache_path=cache_path, now_fn=lambda: now[0])
    assert r1("1635134918788739") == "徐皓"
    assert calls == ["1635134918788739"]
    assert cache_path.exists()

    # 2. Warm hit within 24h avoids subprocess call
    now[0] += 3600.0
    r2 = oa_voucher._make_name_resolver(_runner, cache_path=cache_path, now_fn=lambda: now[0])
    assert r2("1635134918788739") == "徐皓"
    assert calls == ["1635134918788739"]

    # 3. Expired entry (>24h) refreshes from dws
    now[0] += 86400.0
    r3 = oa_voucher._make_name_resolver(_runner, cache_path=cache_path, now_fn=lambda: now[0])
    assert r3("1635134918788739") == "徐皓"
    assert calls == ["1635134918788739", "1635134918788739"]

    # 4. Corrupt cache falls back safely and heals on next lookup
    cache_path.write_text("{not valid json", encoding="utf-8")
    r4 = oa_voucher._make_name_resolver(_runner, cache_path=cache_path, now_fn=lambda: now[0])
    assert r4("021928301638672783") == "马凌良"
    assert calls[-1] == "021928301638672783"
    saved = json.loads(cache_path.read_text(encoding="utf-8"))
    assert saved["021928301638672783"]["name"] == "马凌良"

    # 5. Failed dws lookup fails closed with USER_NAME_UNRESOLVED and does not poison disk cache
    def _failing_runner(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        return 1, "", "boom"

    r5 = oa_voucher._make_name_resolver(_failing_runner, cache_path=cache_path, now_fn=lambda: now[0])
    with pytest.raises(AdapterError) as exc_unres:
        r5("555555")
    assert exc_unres.value.code == "USER_NAME_UNRESOLVED"
    saved_after_fail = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "555555" not in saved_after_fail

    # 5b. Echoed raw numeric UID is rejected and NOT cached
    def _echo_uid_runner(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        uid = cmd[cmd.index("--user-id") + 1]
        return 0, json.dumps({"success": True, "result": [{"orgEmployeeModel": {"orgUserName": uid}}]}), ""

    r5b = oa_voucher._make_name_resolver(_echo_uid_runner, cache_path=cache_path, now_fn=lambda: now[0])
    with pytest.raises(AdapterError) as exc_echo:
        r5b("666666")
    assert exc_echo.value.code == "USER_NAME_UNRESOLVED"
    assert "666666" not in json.loads(cache_path.read_text(encoding="utf-8"))

    # 6. Non-dict JSON root and unreadable cache path safely fall back
    cache_path.write_text('["not", "a", "dict"]', encoding="utf-8")
    r6 = oa_voucher._make_name_resolver(_runner, cache_path=cache_path, now_fn=lambda: now[0])
    assert r6("123545315221803044") == "叶贵桃"
    dir_as_file = tmp_path / "dir_cache"
    dir_as_file.mkdir()
    r7 = oa_voucher._make_name_resolver(_runner, cache_path=dir_as_file, now_fn=lambda: now[0])
    assert r7("123545315221803044") == "叶贵桃"


def _material_issue_detail() -> dict:
    return {
        "processCode": oa_voucher.MATERIAL_ISSUE_PROCESS_CODE,
        "businessId": "202612211628000409448",
        "processInstanceId": "2Om85gFTTcisulBbe9qmaw07561797841720",
        "createTime": 1797841720000,
        "originatorUserid": "130626685533395811",
        "originatorDeptName": "业务副总-国贸部",
        "status": "COMPLETED",
        "processInstanceResult": "agree",
        "formValueVOS": [
            {
                "id": "TableField-MINGXI",
                "name": "物品明细",
                "componentType": "TableField",
                "value": json.dumps(
                    [
                        {
                            "rowValue": [
                                {"label": "物料编码", "value": "02FR120001AQ", "key": "物品名称"},
                                {"label": "物料名称", "value": "FR 12", "key": "TextField_SO5A3J5WGOG0"},
                                {"label": "数量", "value": "1", "key": "数量"},
                                {"label": "物料用途", "value": "测试", "key": "物品用途"},
                            ]
                        }
                    ],
                    ensure_ascii=False,
                ),
            }
        ],
        "operationRecords": [
            {"type": "START_PROCESS_INSTANCE", "result": "NONE", "userId": "130626685533395811", "showName": "提交申请", "date": 1797841720111},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "183464445124457146", "showName": "部门主管", "date": 1797841793135},
            {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "015362621635481857", "showName": "仓管员", "date": 1797841837623},
            {"type": "EXECUTE_TASK_AUTO", "result": "AGREE", "userId": "015362621635481857", "showName": "仓管员", "date": 1797841837900},
            {"type": "PROCESS_CC", "result": "NONE", "userId": "130626685533395811", "showName": "抄送人", "date": 1797841837727},
        ],
        "tasks": [],
    }


def test_material_issue_voucher_render_slots_and_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    NAMES["130626685533395811"] = "蔡丽娟"
    NAMES["183464445124457146"] = "周主管"
    NAMES["015362621635481857"] = "周仓管"
    captured: dict[str, str] = {}

    def _cap(html_doc: str, pdf_path: Path, png_path: Path) -> int:
        captured["html"] = html_doc
        return 1

    res = oa_voucher.handle_render(
        {"proc_inst_id": "2Om85gFTTcisulBbe9qmaw07561797841720"},
        {"chat_type": "single", "contact_id": "dws:130626685533395811", "principal": "CLJ", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(_material_issue_detail()),
        pdf_renderer=_cap,
    )
    assert res["ok"] is True
    assert res["warnings"] == []
    assert res["pdf_path"].endswith("领料单_202612211628000409448.pdf")
    s = res["summary"]
    assert s["voucher_type"] == "material_issue"
    assert s["title"] == "领料单"
    assert s["applicant"] == "蔡丽娟"
    assert s["dept"] == "业务副总-国贸部"
    assert s["items"] == [{"code": "02FR120001AQ", "name": "FR 12", "qty": "1", "purpose": "测试"}]
    assert [x["name"] for x in s["approvals"]] == ["周主管", "周仓管"]
    assert s["extra_approvals"] == []

    h = captured["html"]
    assert "<h1>领料单</h1>" in h
    assert "杭州罗孚音响有限公司" in h
    assert "02FR120001AQ" in h
    assert "部门主管" in h and "周主管（已同意）" in h
    assert "仓管员" in h and "周仓管（已同意）" in h
    assert h.index("审批编号") < h.index("申请人") < h.index("物料编码")
    assert 'class="grid meta-grid"' in h and 'class="grid item-grid"' in h
    assert "@media print" in h
    assert "thead { display: table-header-group; }" in h
    assert "break-inside: avoid;" in h
    assert "page-break-inside: avoid;" in h

    # Missing fields fail closed on handle_render while extractor still reports exact warnings
    broken = _material_issue_detail()
    broken["originatorUserid"] = ""
    broken["formValueVOS"] = [{"id": "TableField-MINGXI", "name": "物品明细", "value": "[bad-json"}]
    broken["operationRecords"].append(
        {"type": "EXECUTE_TASK_NORMAL", "result": "AGREE", "userId": "998877665544332211", "showName": "物控复核", "date": 1797841899000}
    )
    with pytest.raises(AdapterError) as exc_mat:
        oa_voucher.handle_render(
            {"proc_inst_id": "2Om85gFTTcisulBbe9qmaw07561797841720"},
            {"chat_type": "single", "contact_id": "dws:130626685533395811", "principal": "CLJ", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(broken),
            pdf_renderer=_cap,
        )
    assert exc_mat.value.code == "REQUIRED_FIELDS_MISSING"
    assert "申请人" in exc_mat.value.message
    assert "物品明细" in exc_mat.value.message
    extracted_broken = oa_voucher.extract_material_issue_data(broken, lambda uid: NAMES.get(uid, uid))
    assert any("申请人" in w for w in extracted_broken["warnings"])
    assert any("物品明细" in w for w in extracted_broken["warnings"])
    html_broken = oa_voucher.render_material_issue_html(extracted_broken)
    assert "物控复核：林人事（已同意）" in html_broken


def test_voucher_registry_status_gate_edge_profile_and_no_pc_hardcode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))

    # 1. Registry contains all 3 vouchers and unknown processCode fails closed (even if allowlisted by env)
    assert set(oa_voucher.VOUCHER_REGISTRY.keys()) == {
        oa_voucher.PAYMENT_PROCESS_CODE,
        oa_voucher.REIMBURSEMENT_PROCESS_CODE,
        oa_voucher.MATERIAL_ISSUE_PROCESS_CODE,
    }
    monkeypatch.setenv("NUVO_OA_VOUCHER_ALLOWED_PROCESS_CODES", "PROC-UNKNOWN-999")
    unk = _ye_detail()
    unk["processCode"] = "PROC-UNKNOWN-999"
    with pytest.raises(AdapterError) as exc_unk:
        oa_voucher.handle_render(
            {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
            {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
            dws_runner=_fake_runner_for(unk),
            pdf_renderer=lambda h, p, g: 1,
        )
    assert exc_unk.value.code == "PROCESS_CODE_NOT_ALLOWED"
    monkeypatch.delenv("NUVO_OA_VOUCHER_ALLOWED_PROCESS_CODES", raising=False)

    # 2. Non-COMPLETED or refused OA instance is rejected
    for bad_status, bad_res in (("RUNNING", ""), ("COMPLETED", "refuse"), ("TERMINATED", "agree")):
        bad = _ye_detail()
        bad["status"] = bad_status
        bad["processInstanceResult"] = bad_res
        with pytest.raises(AdapterError) as exc_st:
            oa_voucher.handle_render(
                {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
                {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
                dws_runner=_fake_runner_for(bad),
                pdf_renderer=lambda h, p, g: 1,
            )
        assert exc_st.value.code == "OA_INSTANCE_NOT_APPROVED"

    # 3. No hardcoded C:\Users\pc\ path in _dws_bin
    monkeypatch.delenv("NUVO_DWS_BIN", raising=False)
    assert "Users\\pc" not in oa_voucher._dws_bin()

    # 4. _default_render_pdf_and_png passes isolated --user-data-dir and validates PDF text/business_id
    fake_edge = tmp_path / "msedge"
    fake_edge.write_text("", encoding="utf-8")
    monkeypatch.setenv("NUVO_EDGE_BIN", str(fake_edge))
    seen_cmd: list[str] = []

    def _fake_run(cmd: list[str], **kwargs) -> object:
        seen_cmd[:] = cmd
        pdf_arg = [c for c in cmd if c.startswith("--print-to-pdf=")][0]
        Path(pdf_arg.split("=", 1)[1]).write_bytes(b"%PDF-1.4")
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(oa_voucher.subprocess, "run", _fake_run)
    monkeypatch.setattr(
        oa_voucher,
        "_validate_rendered_pdf",
        lambda p, g, expected_business_id="", expected_pages=1: 1,
    )
    assert oa_voucher._default_render_pdf_and_png(
        "<html><body>202612210001</body></html>",
        tmp_path / "out.pdf",
        tmp_path / "out.png",
        expected_business_id="202612210001",
    ) == 1
    assert "--disable-extensions" in seen_cmd
    user_data_args = [c for c in seen_cmd if c.startswith("--user-data-dir=")]
    assert len(user_data_args) == 1
    assert not Path(user_data_args[0].split("=", 1)[1]).exists()


def _strip_html_tags(html_doc: str) -> str:
    import re

    return re.sub(r"<[^>]+>", " ", html_doc)


def test_validate_rendered_pdf_payment_and_reimbursement_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1 regression: verify _validate_rendered_pdf with tag-stripped real rendered HTML."""
    import importlib

    pdf_path = tmp_path / "voucher.pdf"
    png_path = tmp_path / "voucher.png"
    pdf_path.write_bytes(b"%PDF-1.4")

    pay_detail = _ye_detail()
    pay_data = oa_voucher.extract_voucher_data(pay_detail, lambda uid: NAMES.get(uid, uid))
    pay_html = oa_voucher.render_voucher_html(pay_data)
    pay_text = _strip_html_tags(pay_html)

    reimb_detail = _reimbursement_detail()
    reimb_data = oa_voucher.extract_reimbursement_data(reimb_detail, lambda uid: NAMES.get(uid, uid))
    reimb_html = oa_voucher.render_reimbursement_html(reimb_data)
    reimb_text = _strip_html_tags(reimb_html)
    assert reimb_data["business_id"] not in reimb_text

    def _make_fake_pymupdf(page_texts: list[str]) -> object:
        class _Pix:
            def save(self, _p: str) -> None:
                png_path.write_bytes(b"\x89PNG")

        class _Page:
            def __init__(self, text: str) -> None:
                self._text = text

            def get_text(self, _mode: str) -> str:
                return self._text

            def get_pixmap(self, dpi: int = 150) -> _Pix:
                return _Pix()

        class _Doc:
            def __init__(self) -> None:
                self._pages = [_Page(t) for t in page_texts]

            def __enter__(self) -> _Doc:
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

            def __len__(self) -> int:
                return len(self._pages)

            def __iter__(self):
                return iter(self._pages)

            def __getitem__(self, idx: int) -> _Page:
                return self._pages[idx]

        return type("FakePyMuPDF", (), {"open": staticmethod(lambda _p: _Doc())})

    orig_import = importlib.import_module
    state = {"texts": [pay_text]}

    def _fake_import(name: str):
        if name == "pymupdf":
            return _make_fake_pymupdf(state["texts"])
        return orig_import(name)

    monkeypatch.setattr(importlib, "import_module", _fake_import)

    # 1. Payment with business_id passes; missing business_id fails closed
    assert oa_voucher._validate_rendered_pdf(
        pdf_path, png_path, expected_business_id=pay_data["business_id"], expected_pages=1
    ) == 1
    state["texts"] = [pay_text.replace(pay_data["business_id"], "REDACTED")]
    with pytest.raises(AdapterError) as exc_pay_missing:
        oa_voucher._validate_rendered_pdf(
            pdf_path, png_path, expected_business_id=pay_data["business_id"], expected_pages=1
        )
    assert exc_pay_missing.value.code == "PDF_RENDER_FAILED"

    # 2. Reimbursement with require_business_id_in_pdf=False passes without business_id
    state["texts"] = [reimb_text]
    assert oa_voucher._validate_rendered_pdf(
        pdf_path, png_path, expected_business_id=None, expected_pages=1
    ) == 1

    # 3. Reimbursement with empty text fails closed
    state["texts"] = ["   \n\t  "]
    with pytest.raises(AdapterError) as exc_empty:
        oa_voucher._validate_rendered_pdf(
            pdf_path, png_path, expected_business_id=None, expected_pages=1
        )
    assert exc_empty.value.code == "PDF_RENDER_FAILED"

    # 4. Reimbursement with page count != 1 fails closed (0 pages and 2 pages)
    for bad_pages in ([], [reimb_text, "overflow page"]):
        state["texts"] = bad_pages
        with pytest.raises(AdapterError) as exc_pg:
            oa_voucher._validate_rendered_pdf(
                pdf_path, png_path, expected_business_id=None, expected_pages=1
            )
        assert exc_pg.value.code == "PDF_RENDER_FAILED"

    # 5. pypdf fallback enforces the same rules
    def _fake_import_pypdf(name: str):
        if name == "pymupdf":
            raise ImportError("no pymupdf")
        if name == "pypdf":
            class _FakePage:
                def __init__(self, text: str) -> None:
                    self._text = text

                def extract_text(self) -> str:
                    return self._text

            class _FakeReader:
                def __init__(self, _p: str) -> None:
                    self.pages = [_FakePage(t) for t in state["texts"]]

            return type("FakePyPDF", (), {"PdfReader": _FakeReader})
        return orig_import(name)

    monkeypatch.setattr(importlib, "import_module", _fake_import_pypdf)
    state["texts"] = [reimb_text]
    assert oa_voucher._validate_rendered_pdf(
        pdf_path, png_path, expected_business_id=None, expected_pages=1
    ) == 1
    state["texts"] = [reimb_text, "page 2"]
    with pytest.raises(AdapterError) as exc_pypdf_pg:
        oa_voucher._validate_rendered_pdf(
            pdf_path, png_path, expected_business_id=None, expected_pages=1
        )
    assert exc_pypdf_pg.value.code == "PDF_RENDER_FAILED"

    # 6. handle_render passes expected_business_id=None for reimbursement and business_id for payment
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path / "exp"))
    seen_expected: list[tuple[str | None, int | None]] = []

    def _cap_default_render(
        _html: str,
        _pdf: Path,
        _png: Path,
        *,
        expected_business_id: str | None = "",
        expected_pages: int | None = 1,
    ) -> int:
        seen_expected.append((expected_business_id, expected_pages))
        return 1

    monkeypatch.setattr(oa_voucher, "_default_render_pdf_and_png", _cap_default_render)
    oa_voucher.handle_render(
        {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
        {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(_ye_detail()),
    )
    oa_voucher.handle_render(
        {"proc_inst_id": "_bswpSEXRiq0PW2h2DsMYw07561797841723"},
        {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_fake_runner_for(_reimbursement_detail()),
    )
    assert seen_expected == [("202612211302000152306", 1), (None, 1)]


def test_load_active_templates_strict_validation_and_stderr_warnings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tpl_dir = tmp_path / "tpls"
    tpl_dir.mkdir()
    base = {
        "template_id": "demo",
        "version": "1.0.0",
        "status": "active",
        "process_code": "PROC-DEMO-001",
        "voucher_type": "demo",
        "title": "演示单",
        "org_name": "杭州罗孚音响有限公司",
        "page_orientation": "portrait",
        "expected_pages": 1,
        "layout_kind": "generic_kv_table",
        "fields": [{"key": "business_id", "label": "编号", "kind": "business_id", "required": True, "span": 1}],
        "detail_table": {
            "form_names": ["明细"],
            "min_rows": 1,
            "columns": [{"key": "col", "label": "列", "width_pct": 50.0}],
        },
        "approval_slots": [],
        "confirmed_by": "徐皓",
        "approved_by_msg_id": "msg_1",
    }
    (tpl_dir / "01_corrupt.json").write_text("{bad json", encoding="utf-8")
    bad_variants = [
        ("02_no_confirmer.json", {**base, "template_id": "t2", "process_code": "PROC-2", "confirmed_by": ""}),
        ("03_no_msg.json", {**base, "template_id": "t3", "process_code": "PROC-3", "approved_by_msg_id": "  "}),
        ("04_no_org.json", {**base, "template_id": "t4", "process_code": "PROC-4", "org_name": ""}),
        (
            "05_bad_width.json",
            {
                **base,
                "template_id": "t5",
                "process_code": "PROC-5",
                "detail_table": {"form_names": ["明细"], "columns": [{"key": "c", "label": "列", "width_pct": -5}]},
            },
        ),
        (
            "06_nan_width.json",
            {
                **base,
                "template_id": "t6",
                "process_code": "PROC-6",
                "detail_table": {"form_names": ["明细"], "columns": [{"key": "c", "label": "列", "width_pct": "bad"}]},
            },
        ),
        (
            "07_bad_span.json",
            {
                **base,
                "template_id": "t7",
                "process_code": "PROC-7",
                "fields": [{"key": "a", "label": "A", "kind": "text", "required": False, "span": True}],
            },
        ),
        (
            "08_bad_min_rows.json",
            {
                **base,
                "template_id": "t8",
                "process_code": "PROC-8",
                "detail_table": {"form_names": ["明细"], "min_rows": -1, "columns": [{"key": "c", "label": "列"}]},
            },
        ),
        (
            "09_bad_req_biz.json",
            {**base, "template_id": "t9", "process_code": "PROC-9", "require_business_id_in_pdf": "false"},
        ),
    ]
    for fname, obj in bad_variants:
        (tpl_dir / fname).write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    loaded = oa_voucher._load_active_templates(tpl_dir)
    assert loaded == {}
    stderr_out = capsys.readouterr().err
    for fname in ("01_corrupt.json", *(f for f, _ in bad_variants)):
        assert fname in stderr_out


def test_default_dws_runner_uses_safe_subprocess_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNRELATED_SECRET_TOKEN", "should-not-leak")
    monkeypatch.setenv("DWS_PROFILE", "corp")
    captured_env: dict[str, str] = {}

    def _fake_run(cmd: list[str], **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return type("P", (), {"returncode": 0, "stdout": "{}", "stderr": ""})()

    monkeypatch.setattr(oa_voucher.subprocess, "run", _fake_run)
    rc, out, _ = oa_voucher._default_dws_runner(["dws", "oa", "approval", "detail"], 5.0)
    assert rc == 0 and out == "{}"
    assert "UNRELATED_SECRET_TOKEN" not in captured_env
    assert captured_env.get("DWS_PROFILE") == "corp"


def _detail_with_attachments() -> dict:
    d = _ye_detail()
    d["formValueVOS"] = [
        *d["formValueVOS"],
        {
            "name": "附件",
            "componentType": "DDAttachment",
            "value": json.dumps(
                [
                    {
                        "spaceId": "30122444787",
                        "fileName": "dzfp_26312000008311107481.pdf",
                        "fileSize": 1024,
                        "fileType": "pdf",
                        "fileId": "248085541260",
                    },
                    {
                        "spaceId": "30122444787",
                        "fileName": "苏州谷景.xlsx",
                        "fileSize": 26295,
                        "fileType": "xlsx",
                        "fileId": "248023426464",
                    },
                    {
                        "spaceId": "30122444787",
                        "fileName": "archive.zip",
                        "fileSize": 4096,
                        "fileType": "zip",
                        "fileId": "248023426465",
                    },
                    {
                        "spaceId": "30122444787",
                        "fileName": "bad_host.pdf",
                        "fileSize": 512,
                        "fileType": "pdf",
                        "fileId": "999000111222",
                    },
                    {
                        "spaceId": "30122444787",
                        "fileName": "paper_receipt.jpg",
                        "fileSize": 2048,
                        "fileType": "jpg",
                        "fileId": "248085541261",
                    },
                ],
                ensure_ascii=False,
            ),
        },
        {
            "name": "图片",
            "componentType": "DDPhotoField",
            "value": json.dumps(
                [
                    "https://static.dingtalk.com/media/sample_invoice.jpg",
                    "https://evil.example.com/ssrf.jpg",
                ],
                ensure_ascii=False,
            ),
        },
    ]
    return d


def _noop_pdf_renderer(_html: str, pdf_path: Path, png_path: Path) -> int:
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4\n%main\n")
    png_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    return 1


def test_render_lists_attachments_without_downloading_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    called_cmds: list[list[str]] = []

    def _runner(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        called_cmds.append(cmd)
        return _fake_runner_for(_detail_with_attachments())(cmd, timeout_s)

    def _fail_fetch(_url: str, _max_bytes: int) -> bytes:
        raise AssertionError("url_fetcher must not be called when include_attachments=False")

    res = oa_voucher.handle_render(
        {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
        {"chat_type": "single", "contact_id": "dws:123545315221803044", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_runner,
        pdf_renderer=_noop_pdf_renderer,
        url_fetcher=_fail_fetch,
    )
    assert res["ok"] is True
    assert res["attachments_truncated"] is False
    assert res["attachment_counts"] == {
        "total": 7,
        "downloaded": 0,
        "printable": 6,
        "skipped": 0,
        "failed": 0,
    }
    assert res["printable_files"] == [res["pdf_path"]]
    assert res["total_printable_pages"] == 1
    assert res["printable_items"] == [
        {
            "path": res["pdf_path"],
            "file_name": Path(res["pdf_path"]).name,
            "print_settings_hint": "portrait,noscale",
            "pages": 1,
            "layout": "a4_portrait",
        }
    ]
    assert all(cmd[1:5] != ["oa", "approval", "attachment", "download-url"] for cmd in called_cmds)
    assert all(a["status"] == "not_downloaded" for a in res["attachments"])
    assert all("url" not in a for a in res["attachments"])


def test_render_include_attachments_downloads_skips_and_isolates_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    base_runner = _fake_runner_for(_detail_with_attachments())

    def _runner(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        if cmd[1:5] == ["oa", "approval", "attachment", "download-url"]:
            fid = cmd[cmd.index("--file-id") + 1]
            if fid == "248085541260":
                return (
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "data": {"downloadUri": "http://lippi-space-zjk.oss-cn-zhangjiakou.aliyuncs.com/inv.pdf"},
                        }
                    ),
                    "",
                )
            if fid == "248023426464":
                return (
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "data": {"downloadUri": "https://lippi-space-zjk.oss-cn-zhangjiakou.aliyuncs.com/po.xlsx"},
                        }
                    ),
                    "",
                )
            if fid == "999000111222":
                return 0, json.dumps({"ok": True, "data": {"downloadUri": "http://169.254.169.254/latest"}}), ""
            if fid == "248085541261":
                return (
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "data": {"downloadUri": "https://lippi-space-zjk.oss-cn-zhangjiakou.aliyuncs.com/paper.jpg"},
                        }
                    ),
                    "",
                )
        return base_runner(cmd, timeout_s)

    def _fetcher(url: str, _max_bytes: int) -> bytes:
        if url.endswith("inv.pdf"):
            return b"%PDF-1.7\nfake-invoice-pdf\n"
        if url.endswith(".xlsx"):
            return b"PK\x03\x04fake-xlsx"
        if url.endswith(".jpg"):
            return b"\xff\xd8\xff\xe0fake-jpeg"
        raise AssertionError(f"unexpected URL fetched: {url}")

    def _fake_img_to_pdf(_img: Path, out_pdf: Path) -> str:
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(b"%PDF-1.4\nimg-a4\n")
        return "half_a4_top_of_a4_portrait"

    def _fake_office_to_pdf(_src: Path, out_pdf: Path, *, ext: str) -> None:
        assert ext == "xlsx"
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(b"%PDF-1.4\noffice-a4-landscape\n")

    monkeypatch.setattr(oa_voucher, "_render_image_to_a4_pdf", _fake_img_to_pdf)
    monkeypatch.setattr(oa_voucher, "_render_office_to_a4_landscape_pdf", _fake_office_to_pdf)
    monkeypatch.setattr(oa_voucher, "_count_pdf_pages", lambda p: 2 if p.name.endswith("_A4横向.pdf") else 1)

    res = oa_voucher.handle_render(
        {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335", "include_attachments": True},
        {"chat_type": "single", "contact_id": "dws:123545315221803044", "lane_dir": str(tmp_path / "lane")},
        dws_runner=_runner,
        pdf_renderer=_noop_pdf_renderer,
        url_fetcher=_fetcher,
    )
    assert res["ok"] is True
    by_name = {a["file_name"]: a for a in res["attachments"]}
    assert by_name["dzfp_26312000008311107481.pdf"]["status"] == "downloaded"
    assert by_name["dzfp_26312000008311107481.pdf"]["print_settings_hint"] == "portrait,noscale"
    assert by_name["dzfp_26312000008311107481.pdf"]["pages"] == 1
    assert by_name["苏州谷景.xlsx"]["status"] == "downloaded"
    assert by_name["苏州谷景.xlsx"]["printable"] is True
    assert by_name["苏州谷景.xlsx"]["layout"] == "a4_landscape"
    assert by_name["苏州谷景.xlsx"]["print_settings_hint"] == "landscape,fit"
    assert by_name["苏州谷景.xlsx"]["pages"] == 2
    assert by_name["苏州谷景.xlsx"]["print_path"].endswith("_A4横向.pdf")
    assert by_name["archive.zip"]["status"] == "skipped_unsupported"
    assert by_name["archive.zip"]["printable"] is False
    assert by_name["bad_host.pdf"]["status"] == "download_failed"
    assert "白名单" in by_name["bad_host.pdf"]["error"]
    assert by_name["paper_receipt.jpg"]["status"] == "downloaded"
    assert by_name["paper_receipt.jpg"]["layout"] == "half_a4_top_of_a4_portrait"
    assert by_name["paper_receipt.jpg"]["pages"] == 1
    assert by_name["图片_01.jpg"]["status"] == "downloaded"
    assert by_name["图片_02.jpg"]["status"] == "download_failed"
    assert res["attachment_counts"] == {
        "total": 7,
        "downloaded": 4,
        "printable": 4,
        "skipped": 1,
        "failed": 2,
    }
    assert res["printable_files"] == [
        res["pdf_path"],
        by_name["dzfp_26312000008311107481.pdf"]["print_path"],
        by_name["苏州谷景.xlsx"]["print_path"],
        by_name["paper_receipt.jpg"]["print_path"],
        by_name["图片_01.jpg"]["print_path"],
    ]
    assert res["total_printable_pages"] == 1 + 1 + 2 + 1 + 1
    hints_by_path = {i["path"]: i["print_settings_hint"] for i in res["printable_items"]}
    assert hints_by_path[res["pdf_path"]] == "portrait,noscale"
    assert hints_by_path[by_name["苏州谷景.xlsx"]["print_path"]] == "landscape,fit"
    assert Path(by_name["dzfp_26312000008311107481.pdf"]["print_path"]).read_bytes().startswith(b"%PDF-1.7")


def test_validate_attachment_download_url_blocks_ssrf() -> None:
    assert oa_voucher._validate_attachment_download_url(
        "https://static.dingtalk.com/media/a.jpg", require_https=True
    )
    assert oa_voucher._validate_attachment_download_url(
        "http://lippi-space-zjk.oss-cn-zhangjiakou.aliyuncs.com/a.file", require_https=False
    )
    for bad in (
        "http://static.dingtalk.com/media/a.jpg",  # require_https=True
        "https://user:pass@static.dingtalk.com/media/a.jpg",
        "https://static.dingtalk.com.evil.com/a.jpg",
        "https://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
    ):
        with pytest.raises(AdapterError):
            oa_voucher._validate_attachment_download_url(bad, require_https=True)


def test_render_image_to_a4_pdf_real_pymupdf(tmp_path: Path) -> None:
    pymupdf = pytest.importorskip("pymupdf")

    land_png = tmp_path / "land.png"
    with pymupdf.open() as d:
        p = d.new_page(width=400, height=200)
        p.draw_rect(pymupdf.Rect(10, 10, 390, 190), fill=(0.1, 0.1, 0.1))
        p.get_pixmap(dpi=72).save(str(land_png))
    land_pdf = tmp_path / "land_A4.pdf"
    assert oa_voucher._render_image_to_a4_pdf(land_png, land_pdf) == "half_a4_top_of_a4_portrait"
    with pymupdf.open(str(land_pdf)) as out:
        assert len(out) == 1
        assert abs(out[0].rect.width - 595.28) < 1.0
        assert abs(out[0].rect.height - 841.89) < 1.0
        pix = out[0].get_pixmap(dpi=72)
        half = pix.height // 2
        top_dark = sum(
            1
            for y in range(half)
            for x in range(0, pix.width, 4)
            if pix.pixel(x, y)[0] < 128
        )
        bot_dark = sum(
            1
            for y in range(half + 20, pix.height)
            for x in range(0, pix.width, 4)
            if pix.pixel(x, y)[0] < 128
        )
        assert top_dark > 500
        assert bot_dark == 0

    port_png = tmp_path / "port.png"
    with pymupdf.open() as d:
        p = d.new_page(width=200, height=350)
        p.draw_rect(pymupdf.Rect(10, 10, 190, 340), fill=(0.1, 0.1, 0.1))
        p.get_pixmap(dpi=72).save(str(port_png))
    port_pdf = tmp_path / "port_A4.pdf"
    assert oa_voucher._render_image_to_a4_pdf(port_png, port_pdf) == "a4_portrait"
    with pymupdf.open(str(port_pdf)) as out:
        assert len(out) == 1
        assert abs(out[0].rect.width - 595.28) < 1.0
        assert abs(out[0].rect.height - 841.89) < 1.0


def test_describe_tools_exposes_include_attachments() -> None:
    tools = {t["name"]: t for t in oa_voucher.describe_tools()["tools"]}
    props = tools[oa_voucher.TOOL_NAME]["inputSchema"]["properties"]
    assert props["include_attachments"]["type"] == "boolean"
    assert props["include_attachments"]["default"] is False
    assert "print_settings_hint" in tools[oa_voucher.TOOL_NAME]["description"]


def test_prepare_docx_a4_landscape_rewrites_and_inserts_pgsz(tmp_path: Path) -> None:
    import zipfile

    src = tmp_path / "src.docx"
    dst = tmp_path / "dst.docx"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        '<w:p><w:r><w:t>sec1</w:t></w:r><w:pPr><w:sectPr>'
        '<w:pgSz w:w="11906" w:h="16838" w:orient="portrait"/>'
        '<w:pgMar w:top="1440"/>'
        "</w:sectPr></w:pPr></w:p>"
        '<w:sectPr w:rsidR="001">'
        '<w:pgMar w:top="1440"/>'
        "</w:sectPr>"
        "</w:body></w:document>"
    )
    with zipfile.ZipFile(src, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr("word/media/image1.png", b"\x89PNGKEEP")

    out = oa_voucher._prepare_docx_a4_landscape(src, dst)
    assert out == dst
    with zipfile.ZipFile(dst, "r") as zf:
        assert zf.read("word/media/image1.png") == b"\x89PNGKEEP"
        assert zf.read("[Content_Types].xml") == b"<Types/>"
        updated_xml = zf.read("word/document.xml").decode("utf-8")
        assert 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"' in updated_xml
        assert updated_xml.count('<w:pgSz w:w="16838" w:h="11906" w:orient="landscape"/>') == 2
        assert 'w:orient="portrait"' not in updated_xml
        assert updated_xml.find('<w:pgSz w:w="16838" w:h="11906" w:orient="landscape"/>') < updated_xml.find(
            '<w:pgMar w:top="1440"/>'
        )


def test_prepare_xlsx_a4_landscape_sets_page_setup(tmp_path: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")

    src = tmp_path / "src.xlsx"
    dst = tmp_path / "dst.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "采购订单"
    ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
    ws.page_setup.fitToWidth = 0
    ws2 = wb.create_sheet("Sheet2")
    ws2["A1"] = "明细"
    wb.save(str(src))
    wb.close()

    out = oa_voucher._prepare_xlsx_a4_landscape(src, dst)
    assert out == dst
    wb2 = openpyxl.load_workbook(str(dst))
    try:
        for s in wb2.worksheets:
            assert s.page_setup.orientation == s.ORIENTATION_LANDSCAPE
            assert int(s.page_setup.paperSize) == int(s.PAPERSIZE_A4)
            assert int(s.page_setup.fitToWidth) == 1
            assert int(s.page_setup.fitToHeight) == 0
            assert bool(s.sheet_properties.pageSetUpPr.fitToPage) is True
    finally:
        wb2.close()
