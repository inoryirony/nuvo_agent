"""Unit tests for adapters.dws.oa_voucher."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import AdapterError
from adapters.dws import oa_voucher

PROC_CODE = "PROC-BDCED8E0-28F9-4B75-9AFA-82B6D7C4B59E"

NAMES = {
    "123545315221803044": "叶贵桃",
    "014816034226327945": "柯尚水",
    "1635134918788739": "徐皓",
    "021928301638672783": "马凌良",
    "176625000629264569": "王月叶",
}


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
            {"chat_type": "single", "contact_id": "dws:1635134918788739"},
            dws_runner=_fake_runner_for(bad),
        )
    assert exc.value.code == "PROCESS_CODE_NOT_ALLOWED"


def test_non_participant_access_denied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    with pytest.raises(AdapterError) as exc:
        oa_voucher.handle_render(
            {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
            {"chat_type": "single", "contact_id": "dws:999999999999", "principal": "OTHER"},
            dws_runner=_fake_runner_for(_ye_detail()),
        )
    assert exc.value.code == "ACCESS_DENIED"


def test_ye_guitao_blank_bank_fields_and_named_roles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    captured: dict[str, str] = {}

    def _fake_pdf(html_doc: str, pdf_path: Path, png_path: Path) -> int:
        captured["html"] = html_doc
        return 1

    res = oa_voucher.handle_render(
        {"proc_inst_id": "d7zZ89ZXQJ2J9Hd4TL8IYw07561797829335"},
        {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH"},
        dws_runner=_fake_runner_for(_ye_detail()),
        pdf_renderer=_fake_pdf,
    )
    assert res["ok"] is True
    assert res["pages"] == 1
    assert res["summary"]["account"] == ""
    assert res["summary"]["bank"] == ""
    assert res["summary"]["amount_num"] == "1,990.00"
    assert res["summary"]["amount_upper"] == "壹仟玖佰玖拾元整"
    assert [s["name"] for s in res["summary"]["approvals"]] == ["柯尚水", "徐皓", "马凌良"]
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
        {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH"},
        dws_runner=_fake_runner_for(_wang_detail()),
        pdf_renderer=_fake_pdf,
    )
    assert res["ok"] is True
    assert res["summary"]["account"] == "3301041060009558440"
    assert res["summary"]["amount_num"] == "220,000.00"
    assert res["summary"]["amount_upper"] == "贰拾贰万元整"
    assert [s["name"] for s in res["summary"]["approvals"]] == ["徐皓", "马凌良", ""]
    assert "<script>" not in captured["html"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in captured["html"]


def test_invalid_proc_inst_id_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path))
    with pytest.raises(AdapterError) as exc:
        oa_voucher.handle_render(
            {"proc_inst_id": "../../etc/passwd"},
            {"chat_type": "single", "contact_id": "dws:1635134918788739"},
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
        {"chat_type": "single", "contact_id": "dws:1635134918788739", "principal": "XH"},
        dws_runner=_fake_runner_for(_reimbursement_detail()),
        pdf_renderer=_fake_pdf,
    )
    assert res["ok"] is True
    assert res["summary"]["voucher_type"] == "reimbursement"
    assert res["summary"]["title"] == "费用报销单"
    assert res["pdf_path"].endswith("费用报销单_202612211628000436058.pdf")
    assert res["summary"]["amount_num"] == "299.00"
    assert res["summary"]["amount_upper"] == "贰佰玖拾玖元整"
    assert res["summary"]["photo_count"] == 1
    assert [s["name"] for s in res["summary"]["approvals"]] == ["0451084512747444", "徐皓", "马凌良"]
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
