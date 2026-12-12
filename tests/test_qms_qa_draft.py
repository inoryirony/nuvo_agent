from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters.qms import qms_qa_draft as mod  # noqa: E402


def _make_standard_template_lines(*, audited: bool = False) -> list[str]:
    header = [
        "QA26110010",  # [0]
        "B100C (0FG)",  # [1]
        "120V",  # [2]
        "美国",  # [3]
        "P00950001-MFI",  # [4]
        "50",  # [5]
        "∕",  # [6]
        "2026-11-20",  # [7]
        "50",  # [8]
        "8",  # [9]
        "0",  # [10]
        "1.0",  # [11]
        "2.5",  # [12]
        "02KB100C01AQ",  # [13]
        "■抽检  □全检",  # [14]
        "■电性能■包装■附件",  # [15]
        "0",  # [16]
        "0",  # [17]
        "0",  # [18]
        "合格",  # [19]
    ]
    # 137 middle lines ([20..156] inclusive = 35 inspection items)
    middle = [f"ITEM_LINE_{i:03d}_检查项内容" for i in range(20, 157)]
    footer = [
        "0",  # [157] CR
        "0",  # [158] Maj
        "0",  # [159] Min
        "∕",  # [160] 备注
        "王建",  # [161] 检验员
    ]
    lines = header + middle + footer
    assert len(lines) == 162
    if audited:
        lines.extend(["同意入库", "车间主管A", "品管审核B"])
        assert len(lines) == 165
    return lines


def _write_template(tmp_path: Path, name: str, lines: list[str]) -> Path:
    path = tmp_path / f"{name}.txt"
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode("gb18030"))
    return path


def _base_draft_args(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "order_no": "P00956838-MFI",
        "product_name": "咖啡机",
        "model_spec": "B100C (0FG)",
        "item_no": "02KB100C01AQ",
        "voltage": "120V",
        "dest_country": "美国",
        "inspect_date": "2026-12-11",
        "order_qty": 22,
        "inspected_qty": 22,
        "sample_qty": 5,
        "template_record": "QA26110010-B100C (0FG)",
    }
    base.update(overrides)
    return base


def test_describe_protocol_matches_pulsar_exec_contract() -> None:
    proc = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve()), "--describe"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    data = json.loads(proc.stdout)
    names = {t["name"]: t for t in data["tools"]}
    assert set(names.keys()) == {"qms_qa_lookup", "qms_qa_draft", "qms_qa_import_template"}
    assert names["qms_qa_import_template"]["lock"] == "qms_qa_write"
    assert names["qms_qa_import_template"]["dry_run_when"] == {"commit": False}
    assert names["qms_qa_lookup"]["action"] == "lookup"
    assert names["qms_qa_lookup"]["lock"] == "qms_read"
    assert names["qms_qa_draft"]["action"] == "draft"
    assert names["qms_qa_draft"]["lock"] == "qms_qa_write"
    assert names["qms_qa_draft"]["dry_run_when"] == {"commit": False}


def test_caller_identity_resolution_allowlist_and_anti_spoof(monkeypatch: pytest.MonkeyPatch) -> None:
    assert mod.resolve_qms_inspector({"account": {"nuvo": "wj", "name": "王建"}}) == "王建"
    assert mod.resolve_qms_inspector({"account": {"nuvo": "zhy"}}) == "庄海燕"
    assert mod.resolve_qms_inspector({"accounts": {"qms": "cwm"}}) == "蔡谓明"
    assert mod.resolve_qms_inspector({"accounts": {"qms": "maxu"}}) == "马凌良"
    assert mod.resolve_qms_inspector({"accounts": {"qms": "王建"}}) == "王建"

    # Custom inspector map env override
    monkeypatch.setenv("NUVO_QMS_INSPECTOR_MAP", json.dumps({"zl": "张林"}))
    assert mod.resolve_qms_inspector({"account": "zl"}) == "张林"

    # Unbound caller MUST fail
    with pytest.raises(mod.AdapterError) as exc_unb:
        mod.resolve_qms_inspector({"principal": "someone"})
    assert exc_unb.value.code == "UNBOUND_QMS_ACCOUNT"

    # Pilot allowlist blocks non-pilot inspector on draft
    with pytest.raises(mod.AdapterError) as exc_deny:
        mod.enforce_pilot_inspector("张林")
    assert exc_deny.value.code == "INSPECTOR_NOT_ALLOWED"

    monkeypatch.setenv("NUVO_QMS_QA_INSPECTORS", "王建, 张林")
    mod.enforce_pilot_inspector("张林")
    with pytest.raises(mod.AdapterError) as exc_deny2:
        mod.enforce_pilot_inspector("庄海燕")
    assert exc_deny2.value.code == "INSPECTOR_NOT_ALLOWED"

    # Arguments MUST NOT override caller-derived inspector
    with pytest.raises(mod.AdapterError) as exc_spoof:
        mod.parse_draft_spec(_base_draft_args(inspector="庄海燕"), "王建")
    assert exc_spoof.value.code == "INSPECTOR_OVERRIDE_FORBIDDEN"

    # Echoing caller's own inspector name is allowed and remains bound to caller
    spec = mod.parse_draft_spec(_base_draft_args(inspector="王建"), "王建")
    assert spec.inspector == "王建"


def test_aql_ac_lookup_and_overrides() -> None:
    # AQL 0 -> always 0
    for n in mod.AQL_SAMPLE_SIZES:
        assert mod.lookup_aql_ac(n, "0") == "0"
    # Representative GB/T 2828.1 Table 2-A values
    assert mod.lookup_aql_ac(5, "1.0") == "0"
    assert mod.lookup_aql_ac(13, "1.0") == "0"
    assert mod.lookup_aql_ac(50, "1.0") == "1"
    assert mod.lookup_aql_ac(80, "1.0") == "2"
    assert mod.lookup_aql_ac(125, "1.0") == "3"
    assert mod.lookup_aql_ac(200, "1.0") == "5"

    assert mod.lookup_aql_ac(5, "2.5") == "0"
    assert mod.lookup_aql_ac(13, "2.5") == "1"
    assert mod.lookup_aql_ac(20, "2.5") == "1"
    assert mod.lookup_aql_ac(32, "2.5") == "2"
    assert mod.lookup_aql_ac(50, "2.5") == "3"
    assert mod.lookup_aql_ac(200, "2.5") == "10"

    assert mod.lookup_aql_ac(3, "4.0") == "0"
    assert mod.lookup_aql_ac(8, "4.0") == "1"
    assert mod.lookup_aql_ac(20, "4.0") == "2"
    assert mod.lookup_aql_ac(200, "4.0") == "14"

    # Defaults + sample_qty_minor + explicit override
    spec_default = mod.parse_draft_spec(_base_draft_args(sample_qty=5), "王建")
    assert (spec_default.aql_cr, spec_default.aql_maj, spec_default.aql_min) == ("0", "1.0", "2.5")
    assert (spec_default.ac_cr, spec_default.ac_maj, spec_default.ac_min) == ("0", "0", "0")
    assert spec_default.sample_qty_minor == "5"

    spec_minor = mod.parse_draft_spec(_base_draft_args(sample_qty=13, sample_qty_minor=32), "王建")
    assert spec_minor.sample_qty_minor == "32"
    assert spec_minor.ac_maj == "0"
    assert spec_minor.ac_min == "2"

    spec_override = mod.parse_draft_spec(
        _base_draft_args(sample_qty=5, aql_maj="0.65", ac_maj=1, ac_min=3),
        "王建",
    )
    assert spec_override.ac_maj == "1"
    assert spec_override.ac_min == "3"

    # Unsupported AQL without explicit override MUST fail loud (0.4 is outside AQL_AC_TABLE)
    with pytest.raises(mod.AdapterError) as exc_bad_aql:
        mod.parse_draft_spec(_base_draft_args(aql_maj="0.4"), "王建")
    assert exc_bad_aql.value.code == "INVALID_ARG"

    # extract_template_aql preserves out-of-table AQL (never silently loosens to default 1.0)
    tpl_strict = _make_standard_template_lines(audited=False)
    tpl_strict[11] = "0.4"
    assert mod.extract_template_aql(tpl_strict)[1] == "0.4"
    with pytest.raises(mod.AdapterError) as exc_strict_inherit:
        mod.parse_draft_spec(
            _base_draft_args(),
            "王建",
            template_aql=mod.extract_template_aql(tpl_strict),
        )
    assert exc_strict_inherit.value.code == "INVALID_ARG"


def test_monthly_stats_flags_and_pass_qty_clamping() -> None:
    # 1. Standard sampling pass (partial checks: pkg=False)
    st_pass = mod.compute_stats_flags(
        is_full_inspect=False,
        result="合格",
        check_elec=True,
        check_acc=True,
        check_pkg=False,
        reject_categories=(),
        cr_defects=0,
        maj_defects=0,
        min_defects=1,
        is_recheck=False,
    )
    assert st_pass["抽检"] == 1
    assert st_pass["全检"] == 0
    assert st_pass["总检验批"] == 1
    assert st_pass["总抽检批"] == 1
    assert st_pass["整机抽检批"] == 1
    assert st_pass["附件抽检批"] == 1
    assert st_pass["包装抽检批"] == 0
    assert st_pass["总合格批"] == 1
    assert st_pass["总批退批"] == 0
    assert st_pass["整机合格批"] == 1
    assert st_pass["附件合格批"] == 1
    assert st_pass["包装合格批"] == 0
    assert st_pass["Min不合格"] == 1
    assert st_pass["总全检批"] == 0
    assert st_pass["批退复检"] == 0
    assert st_pass["复检批"] == 0

    # 2. Sampling reject with default reject_categories -> elec
    spec_rej_default = mod.parse_draft_spec(_base_draft_args(result="批退", defect_qty=2), "王建")
    assert spec_rej_default.reject_categories == ("elec",)
    st_rej = mod.compute_stats_flags(
        is_full_inspect=False,
        result="批退",
        check_elec=True,
        check_acc=True,
        check_pkg=True,
        reject_categories=spec_rej_default.reject_categories,
        cr_defects=0,
        maj_defects=2,
        min_defects=0,
        is_recheck=True,
    )
    assert st_rej["总合格批"] == 0
    assert st_rej["总批退批"] == 1
    assert st_rej["整机合格批"] == 0
    assert st_rej["整机批退批"] == 1
    assert st_rej["附件合格批"] == 1
    assert st_rej["附件批退批"] == 0
    assert st_rej["包装合格批"] == 1
    assert st_rej["包装批退批"] == 0
    assert st_rej["Maj不合格"] == 2
    assert st_rej["批退复检"] == 1
    assert st_rej["复检批"] == 1

    # 3. Full inspection pass & fail
    st_full_ok = mod.compute_stats_flags(
        is_full_inspect=True,
        result="合格",
        check_elec=True,
        check_acc=True,
        check_pkg=True,
        reject_categories=(),
        cr_defects=0,
        maj_defects=0,
        min_defects=0,
        is_recheck=False,
    )
    assert st_full_ok["抽检"] == 0
    assert st_full_ok["全检"] == 1
    assert st_full_ok["总抽检批"] == 0
    assert st_full_ok["整机抽检批"] == 0
    assert st_full_ok["总全检批"] == 1
    assert st_full_ok["全检合格批"] == 1
    assert st_full_ok["全检不合格批"] == 0
    assert st_full_ok["总合格批"] == 1
    assert st_full_ok["总批退批"] == 0

    st_full_fail = mod.compute_stats_flags(
        is_full_inspect=True,
        result="不合格",
        check_elec=True,
        check_acc=False,
        check_pkg=False,
        reject_categories=(),
        cr_defects=1,
        maj_defects=0,
        min_defects=0,
        is_recheck=False,
    )
    assert st_full_fail["全检合格批"] == 0
    assert st_full_fail["全检不合格批"] == 1
    assert st_full_fail["总合格批"] == 0
    assert st_full_fail["总批退批"] == 1

    # 4. pass_qty clamped >= 0 for sampling and full inspect
    spec_clamp = mod.parse_draft_spec(_base_draft_args(sample_qty=5, defect_qty=9), "王建")
    assert spec_clamp.pass_qty == 0
    spec_full_qty = mod.parse_draft_spec(
        _base_draft_args(inspected_qty=30, sample_qty=5, defect_qty=3, is_full_inspect=True),
        "王建",
    )
    assert spec_full_qty.pass_qty == 27

    # 5. reject_categories pointing to a disabled category MUST fail
    with pytest.raises(mod.AdapterError) as exc_bad_rej:
        mod.parse_draft_spec(
            _base_draft_args(result="批退", check_elec=False, check_acc=True, reject_categories=["elec"]),
            "王建",
        )
    assert exc_bad_rej.value.code == "INVALID_ARG"


def test_auto_template_discovery_via_lookup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_template(tmp_path, "QA26110099-B100C (0FG)", _make_standard_template_lines(audited=False))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-qms-preview-secret-xyz")
    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(tmp_path))

    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        if action == "lookup":
            return {
                "ok": True,
                "action": "lookup",
                "yymm": "2612",
                "next_seq": 26120042,
                "next_qa_no": "QA26120042",
                "rows": [
                    {"检验记录": "QA26110088-MISSING"},
                    {"检验记录": "QA26110099-B100C (0FG)"},
                ],
            }
        return {
            "ok": True,
            "mode": "dry_run",
            "inserted_id": 9002,
            "seq_no": 26120042,
            "qa_no": "QA26120042",
            "record_name": "QA26120042-B100C (0FG)",
            "txt_path": str(tmp_path / "QA26120042-B100C (0FG).txt"),
            "txt_bytes": 4100,
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)
    args = _base_draft_args()
    args.pop("template_record")
    res = mod.handle_request(
        {
            "action": "draft",
            "caller": {"principal": "qa_wj", "contact_id": "dws:uid_wj", "account": {"nuvo": "wj"}},
            "arguments": {**args, "commit": False},
        }
    )
    assert res["ok"] is True
    assert res["template_record"] == "QA26110099-B100C (0FG)"
    assert res["qa_no"] == "QA26120042"
    assert res["preview_token"].startswith("pqa.")


def test_record_name_sanitization_and_truncation() -> None:
    name = mod.build_record_name("QA26120041", 'B100*2/A:B?C"D<E>F|G')
    assert name == "QA26120041-B100×2_A_B_C_D_E_F_G"
    long_name = mod.build_record_name("QA26120041", "X" * 80)
    assert len(long_name) <= 50
    assert long_name.startswith("QA26120041-")


def test_txt_cloning_162_165_nonstandard_and_gb18030_crlf(tmp_path: Path) -> None:
    spec = mod.parse_draft_spec(
        _base_draft_args(
            qa_no="QA26120041",
            is_full_inspect=False,
            check_elec=True,
            check_pkg=False,
            check_acc=True,
            cr_defects=0,
            maj_defects=1,
            min_defects=2,
        ),
        "庄海燕",
    )

    # 1. 162-line unaudited template
    tpl162 = _make_standard_template_lines(audited=False)
    out162 = mod.render_qa_txt_lines(spec, tpl162)
    assert len(out162) == 162
    assert out162[0] == "QA26120041"
    assert out162[1] == "B100C (0FG)"
    assert out162[2] == "120V"
    assert out162[3] == "美国"
    assert out162[4] == "P00956838-MFI"
    assert out162[5] == "22"
    assert out162[6] == "∕"
    assert out162[7] == "2026-12-11"
    assert out162[8] == "22"
    assert out162[9] == "5"
    assert out162[10:13] == ["0", "1.0", "2.5"]
    assert out162[13] == "02KB100C01AQ"
    assert out162[14] == "■抽检  □全检"
    assert out162[15] == "■电性能□包装■附件"
    assert out162[16:19] == ["0", "0", "0"]
    assert out162[19] == "合格"
    # Historical defect counts and notes in 35-slot middle MUST be reset to '0'/'' while keeping item texts & '—'
    for _, start_idx, stride in mod.QA_TXT_SLOTS:
        assert out162[start_idx] == tpl162[start_idx]
        assert out162[start_idx + 1] == "0"
        if stride == 4:
            assert out162[start_idx + 2] == "0"
            assert out162[start_idx + 3] == ""
        else:
            assert out162[start_idx + 2] == ""
    assert out162[157:162] == ["0", "1", "2", "∕", "庄海燕"]

    # GB18030 + CRLF roundtrip
    raw = mod.encode_qa_txt_bytes(out162)
    assert b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert raw.decode("gb18030").splitlines() == out162

    # 2. 165-line audited template trims trailing 3 audit lines -> 162 lines
    tpl165 = _make_standard_template_lines(audited=True)
    out_from_165 = mod.render_qa_txt_lines(spec, tpl165)
    assert len(out_from_165) == 162
    assert out_from_165 == out162

    # 3. Non-standard valid template (unaudited 40 lines & audited 43 lines)
    ns_middle = [f"NS_ITEM_{i}" for i in range(15)]
    ns_unaudited = tpl162[:20] + ns_middle + ["0", "0", "0", "∕", "王建"]
    assert len(ns_unaudited) == 40
    out_ns_u = mod.render_qa_txt_lines(spec, ns_unaudited)
    assert len(out_ns_u) == 40
    assert out_ns_u[20:-5] == ns_middle

    ns_audited = ns_unaudited + ["同意", "车间甲", "审核乙"]
    assert len(ns_audited) == 43
    out_ns_a = mod.render_qa_txt_lines(spec, ns_audited)
    assert len(out_ns_a) == 40
    assert out_ns_a[20:-5] == ns_middle

    # 4. Too-short template fails loud
    with pytest.raises(mod.AdapterError) as exc_short:
        mod.render_qa_txt_lines(spec, ["x"] * 24)
    assert exc_short.value.code == "INVALID_TEMPLATE"

    # 5. Path traversal blocked
    with pytest.raises(mod.AdapterError) as exc_trav:
        mod.load_template_lines(tmp_path, "../secret")
    assert exc_trav.value.code == "INVALID_ARG"


def test_two_phase_preview_token_tamper_expiry_and_replay_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_template(tmp_path, "QA26110010-B100C (0FG)", _make_standard_template_lines(audited=True))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-qms-preview-secret-xyz")
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used_qa.json"))
    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(tmp_path))

    captured: list[dict[str, Any]] = []

    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        captured.append({"action": action, "payload": payload, "commit": commit, "note": note})
        assert action == "write"
        return {
            "ok": True,
            "mode": "commit" if commit else "dry_run",
            "inserted_id": 9001,
            "seq_no": 26120041,
            "qa_no": "QA26120041",
            "record_name": "QA26120041-B100C (0FG)",
            "txt_path": str(tmp_path / "QA26120041-B100C (0FG).txt"),
            "txt_bytes": 4200,
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)

    caller = {"principal": "qa_wj", "contact_id": "dws:uid_wj", "account": {"nuvo": "wj", "name": "王建"}}
    base_args = _base_draft_args()

    # 1. Direct commit without preview_token fails
    with pytest.raises(mod.AdapterError) as exc_no_tok:
        mod.handle_request(
            {"action": "draft", "caller": caller, "arguments": {**base_args, "commit": True, "note": "王建私聊确认录入QA草稿"}}
        )
    assert exc_no_tok.value.code == "PREVIEW_REQUIRED"

    # 2. Dry-run succeeds and mints pqa.* preview_token
    dry_res = mod.handle_request({"action": "draft", "caller": caller, "arguments": {**base_args, "commit": False}})
    assert dry_res["ok"] is True
    assert dry_res["mode"] == "dry_run"
    assert dry_res["inspector"] == "王建"
    assert dry_res["audited"] is False
    assert dry_res["txt_line_count"] == 162
    token = dry_res["preview_token"]
    assert token.startswith("pqa.")
    assert captured[-1]["commit"] is False
    assert len(captured[-1]["payload"]["txt_lines"]) == 162

    # 3. Tampering a field invalidates token
    with pytest.raises(mod.AdapterError) as exc_tamper:
        mod.handle_request(
            {
                "action": "draft",
                "caller": caller,
                "arguments": {
                    **base_args,
                    "inspected_qty": 25,
                    "commit": True,
                    "preview_token": token,
                    "note": "王建私聊确认录入QA草稿",
                },
            }
        )
    assert exc_tamper.value.code == "PREVIEW_MISMATCH"

    # 4. Expired token fails
    spec_obj = mod.parse_draft_spec(base_args, "王建")
    old_tok, _ = mod.mint_preview_token(caller=caller, spec=spec_obj, now_ts=int(time.time()) - 400)
    with pytest.raises(mod.AdapterError) as exc_exp:
        mod.handle_request(
            {
                "action": "draft",
                "caller": caller,
                "arguments": {**base_args, "commit": True, "preview_token": old_tok, "note": "王建私聊确认录入QA草稿"},
            }
        )
    assert exc_exp.value.code == "PREVIEW_EXPIRED"

    # 5. Missing/bad note fails before commit
    with pytest.raises(mod.AdapterError) as exc_note:
        mod.handle_request(
            {
                "action": "draft",
                "caller": caller,
                "arguments": {**base_args, "commit": True, "preview_token": token, "note": "ok"},
            }
        )
    assert exc_note.value.code == "CONFIRM_NOTE_REQUIRED"

    # 6. Exact match commit succeeds
    ok_res = mod.handle_request(
        {
            "action": "draft",
            "caller": caller,
            "arguments": {**base_args, "commit": True, "preview_token": token, "note": "王建私聊确认录入QA草稿"},
        }
    )
    assert ok_res["ok"] is True
    assert ok_res["mode"] == "commit"
    assert ok_res["qa_no"] == "QA26120041"
    assert ok_res["inserted_id"] == 9001
    assert captured[-1]["commit"] is True
    assert captured[-1]["note"] == "王建私聊确认录入QA草稿"

    # 7. Replaying exact same token fails
    with pytest.raises(mod.AdapterError) as exc_replay:
        mod.handle_request(
            {
                "action": "draft",
                "caller": caller,
                "arguments": {**base_args, "commit": True, "preview_token": token, "note": "王建私聊确认录入QA草稿"},
            }
        )
    assert exc_replay.value.code == "PREVIEW_ALREADY_USED"


def test_lookup_handler_and_cli_error_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        assert action == "lookup"
        assert commit is False
        return {
            "ok": True,
            "action": "lookup",
            "yymm": payload["yymm"],
            "next_seq": 26120042,
            "next_qa_no": "QA26120042",
            "rows": [{"检验编号": "QA26120041", "检验记录": "QA26120041-B100C (0FG)", "txt_exists": True}],
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)
    res = mod.handle_request(
        {
            "action": "lookup",
            "caller": {"principal": "reader1", "accounts": {"qms": "非试点查询员"}},
            "arguments": {"model_spec": "B100C", "yymm": "2612", "limit": 3},
        }
    )
    assert res["ok"] is True
    assert res["inspector"] == "非试点查询员"
    assert res["next_qa_no"] == "QA26120042"
    assert len(res["rows"]) == 1

    # Subprocess stdin/stdout error contract check
    proc = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve())],
        input=json.dumps({"action": "lookup", "caller": {}, "arguments": {}}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 1
    err_data = json.loads(proc.stdout)
    assert err_data["ok"] is False
    assert err_data["error_code"] == "UNBOUND_QMS_ACCOUNT"


def test_powershell_exec_script_security_invariants() -> None:
    ps1_path = Path(mod.__file__).resolve().with_name("qms_qa_exec.ps1")
    assert ps1_path.is_file()
    raw = ps1_path.read_bytes()
    # Windows PowerShell 5.1 requires UTF-8 BOM to avoid CP936 mojibake on Chinese SQL column names
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")

    # 1. Uses ConvertTo-SecureString and Database=NUVOSQL
    assert "ConvertTo-SecureString" in text
    assert 'Initial Catalog"] = "NUVOSQL"' in text

    # 2. Uses Serializable tx, UPDLOCK/HOLDLOCK, SCOPE_IDENTITY, atomic Move, GB18030
    assert "IsolationLevel]::Serializable" in text
    assert "UPDLOCK, HOLDLOCK" in text
    assert "SCOPE_IDENTITY()" in text
    assert "[System.IO.File]::Move(" in text
    assert "54936" in text

    # 3. Every SQL block is in a single-quoted here-string (@' ... '@) with ZERO $variable interpolation
    sql_blocks = re.findall(r"@'\r?\n(.*?)\r?\n'@", text, flags=re.DOTALL)
    assert len(sql_blocks) >= 5
    for block in sql_blocks:
        assert "$" not in block, f"SQL interpolation found in SQL block: {block[:120]}"

    # 4. INSERT never includes IDENTITY column 序号 and hardcodes unaudited columns
    insert_blocks = [b for b in sql_blocks if "INSERT INTO dbo.QA检验单" in b]
    assert len(insert_blocks) == 1
    ins_sql = insert_blocks[0]
    col_section = ins_sql.split("VALUES")[0]
    assert "序号" not in col_section
    assert "0, NULL, NULL, NULL, @aql_cr, @aql_maj, @aql_min," in ins_sql
    assert "0, NULL, NULL," in ins_sql


def test_template_aql_inheritance_and_explicit_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tpl_lines = _make_standard_template_lines()
    tpl_lines[10] = "0"
    tpl_lines[11] = "1.0"
    tpl_lines[12] = "4.0"
    tpl_file = tmp_path / "QA26120040-B100C (0FG).txt"
    tpl_file.write_bytes(mod.encode_qa_txt_bytes(tpl_lines))

    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(tmp_path))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(tmp_path / "templates"))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-aql-inherit-secret")
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used.json"))

    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        return {
            "ok": True,
            "action": "write",
            "mode": "dry_run",
            "qa_no": "QA26120042",
            "seq_no": 26120042,
            "record_name": "QA26120042-B100C (0FG)",
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)
    caller = {"principal": "WJ", "contact_id": "dws:1126305105941263", "accounts": {"qms": "wj"}}
    base_args = {
        "order_no": "12",
        "product_name": "定阻功放",
        "model_spec": "B100C (0FG)",
        "item_no": "02KB100C01AQ",
        "order_qty": 22,
        "inspected_qty": 22,
        "sample_qty": 8,
        "template_record": "QA26120040-B100C (0FG)",
        "commit": False,
    }

    # 1. When aql_* omitted, inherits 0 / 1.0 / 4.0 from template .txt (for n=8, AQL 4.0 -> Ac=1)
    inherited = mod.handle_request({"action": "draft", "caller": caller, "arguments": base_args})
    assert inherited["summary"]["aql"] == {"cr": "0", "maj": "1.0", "min": "4.0"}
    assert inherited["summary"]["aql_source"] == {"cr": "template", "maj": "template", "min": "template"}
    assert inherited["summary"]["ac"] == {"cr": "0", "maj": "0", "min": "1"}

    # 2. Explicit override takes precedence over template AQL (for n=8, AQL 2.5 -> Ac=0)
    overridden = mod.handle_request(
        {"action": "draft", "caller": caller, "arguments": {**base_args, "aql_min": "2.5"}}
    )
    assert overridden["summary"]["aql"] == {"cr": "0", "maj": "1.0", "min": "2.5"}
    assert overridden["summary"]["aql_source"] == {"cr": "template", "maj": "template", "min": "explicit"}
    assert overridden["summary"]["ac"] == {"cr": "0", "maj": "0", "min": "0"}


def _build_sample_xlsx(path: Path) -> Path:
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.cell(row=1, column=1, value="杭州罗孚·柯斯顿音响有限公司 NK-QR-16-14")
    ws.cell(row=3, column=1, value="型号")
    ws.cell(row=3, column=3, value="NQ-A2060-G2")
    ws.cell(row=3, column=4, value="电压")
    ws.cell(row=3, column=5, value="100-240V")
    ws.cell(row=3, column=6, value="销往国")
    ws.cell(row=3, column=7, value="美国")
    ws.cell(row=5, column=8, value="0")
    ws.cell(row=5, column=9, value="1.0")
    ws.cell(row=5, column=10, value="2.5")
    ws.cell(row=6, column=3, value="■抽检  □全检")
    ws.cell(row=6, column=5, value="■电性能■包装■附件")
    ws.cell(row=7, column=1, value="检验项目")
    ws.cell(row=8, column=2, value="外观：无破损划伤、无明显色差")
    ws.cell(row=8, column=9, value="0")
    ws.cell(row=8, column=10, value="0")
    ws.cell(row=14, column=2, value="后盖板：丝印清晰无划伤")  # slot 7 (3-line slot)
    ws.cell(row=14, column=9, value="0")
    ws.cell(row=22, column=2, value="▲抗电强度：1500VAc/5mA/4秒")
    ws.cell(row=22, column=9, value="0")
    ws.cell(row=22, column=10, value="—")
    ws.cell(row=31, column=2, value="软件版本号：模块830-0008-00 REV E(B2.0.5)")
    ws.cell(row=31, column=9, value="0")
    ws.cell(row=31, column=10, value="0")
    ws.cell(row=43, column=2, value="包装：外箱版本号000，配件齐全")
    ws.cell(row=43, column=9, value="0")
    ws.cell(row=43, column=10, value="0")
    wb.save(path)
    return path


def test_import_template_from_xlsx_and_auto_match_in_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = tmp_path / "robot-inbox"
    inbox.mkdir()
    tpl_dir = tmp_path / "qa-templates"
    txt_dir = tmp_path / "qa-records"
    txt_dir.mkdir()
    xlsx = _build_sample_xlsx(inbox / "QA26120041-NQ-A2060-G2.xlsx")

    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(txt_dir))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(tpl_dir))
    monkeypatch.setenv("NUVO_QMS_ALLOWED_IMPORT_DIRS", str(inbox))
    monkeypatch.setenv("NUVO_QMS_QA_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-tpl-import-secret")
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used.json"))

    caller = {"principal": "ZHY", "contact_id": "dws:076151525524150210", "accounts": {"qms": "zhy"}}

    # 1. Dry-run import from user-sent .xlsx
    dry = mod.handle_request(
        {
            "action": "import_template",
            "caller": caller,
            "arguments": {
                "template_name": "NQ-A2060-G2-标准",
                "source_file": str(xlsx),
                "item_no": "02NQA2060G2",
                "commit": False,
            },
        }
    )
    assert dry["ok"] is True
    assert dry["mode"] == "dry_run"
    assert dry["txt_line_count"] == 162
    assert dry["preview_token"].startswith("pqt.")
    assert dry["summary"]["model_spec"] == "NQ-A2060-G2"
    assert dry["summary"]["aql"] == {"cr": "0", "maj": "1.0", "min": "2.5"}
    assert dry["summary"]["item_count"] == 5
    # Verify "—" preserved on slot 15 (Excel row 22)
    slot15 = [it for it in dry["summary"]["items"] if it["slot"] == 15][0]
    assert slot15["min"] == "—"
    assert not (tpl_dir / "NQ-A2060-G2-标准.txt").exists()

    # 2. Formal commit saves .txt + .meta.json and rejects replay
    committed = mod.handle_request(
        {
            "action": "import_template",
            "caller": caller,
            "arguments": {
                "template_name": "NQ-A2060-G2-标准",
                "source_file": str(xlsx),
                "item_no": "02NQA2060G2",
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "庄海燕确认导入 NQ-A2060-G2 模板",
            },
        }
    )
    assert committed["ok"] is True
    assert committed["mode"] == "commit"
    assert (tpl_dir / "NQ-A2060-G2-标准.txt").is_file()
    assert (tpl_dir / "NQ-A2060-G2-标准.meta.json").is_file()

    with pytest.raises(mod.AdapterError) as exc_exists:
        mod.handle_request(
            {
                "action": "import_template",
                "caller": caller,
                "arguments": {
                    "template_name": "NQ-A2060-G2-标准",
                    "source_file": str(xlsx),
                    "commit": False,
                },
            }
        )
    assert exc_exists.value.code == "TEMPLATE_ALREADY_EXISTS"

    # 3. Lookup sees saved_templates, and draft auto-matches without template_record + applies item_overrides
    captured_payload: dict[str, Any] = {}

    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        if action == "lookup":
            return {"ok": True, "yymm": "2612", "next_seq": 26120042, "next_qa_no": "QA26120042", "rows": []}
        captured_payload.clear()
        captured_payload.update(payload)
        return {
            "ok": True,
            "action": "write",
            "mode": "commit" if commit else "dry_run",
            "qa_no": "QA26120042",
            "seq_no": 26120042,
            "record_name": "QA26120042-NQ-A2060-G2",
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)

    lk = mod.handle_request({"action": "lookup", "caller": caller, "arguments": {"model_spec": "NQ-A2060-G2"}})
    assert len(lk["saved_templates"]) == 1
    assert lk["saved_templates"][0]["template_name"] == "NQ-A2060-G2-标准"

    draft_res = mod.handle_request(
        {
            "action": "draft",
            "caller": caller,
            "arguments": {
                "order_no": "PO-999",
                "product_name": "网放",
                "model_spec": "NQ-A2060-G2",
                "item_no": "02NQA2060G2",
                "order_qty": 10,
                "inspected_qty": 10,
                "sample_qty": 3,
                "item_overrides": [
                    {"match": "B2.0.5", "text": "软件版本号：模块830-0008-00 REV F(B2.0.6)"},
                ],
                "commit": False,
            },
        }
    )
    assert draft_res["template_origin"] == "saved_template"
    assert draft_res["template_record"] == "tpl:NQ-A2060-G2-标准"
    assert draft_res["txt_line_count"] == 162
    assert len(draft_res["summary"]["override_changes"]) == 1
    assert "B2.0.6" in "\n".join(captured_payload["txt_lines"])
    assert "B2.0.5" not in "\n".join(captured_payload["txt_lines"])


def test_source_file_outside_allowed_dirs_is_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "inbox"
    allowed.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")

    monkeypatch.setenv("NUVO_QMS_ALLOWED_IMPORT_DIRS", str(allowed))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(tmp_path / "tpl"))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-block-secret")
    caller = {"principal": "ZHY", "contact_id": "dws:076151525524150210", "accounts": {"qms": "zhy"}}

    with pytest.raises(mod.AdapterError) as exc:
        mod.handle_request(
            {
                "action": "import_template",
                "caller": caller,
                "arguments": {
                    "template_name": "evil",
                    "source_file": str(outside),
                    "commit": False,
                },
            }
        )
    assert exc.value.code == "SOURCE_FILE_FORBIDDEN"

    # UNC attacker path MUST fail lexically BEFORE any disk/SMB probe
    with pytest.raises(mod.AdapterError) as exc_unc:
        mod._resolve_allowed_import_path(r"\\attacker-smb.invalid\share\evil.xls")
    assert exc_unc.value.code == "SOURCE_FILE_FORBIDDEN"

    # Windows reserved device names and '*' forbidden in template_name
    for bad_name in ("CON", "NUL", "COM1", "bad*name", "trailing."):
        with pytest.raises(mod.AdapterError):
            mod._validate_template_name(bad_name)


def test_ps51_bom_decode_and_historical_defect_reset_and_txt_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Windows PowerShell 5.1 UTF-8 BOM on stdout MUST parse cleanly
    bom_bytes = b'\xef\xbb\xbf{"ok": true, "yymm": "2612", "next_qa_no": "QA26120042"}'
    decoded = mod._decode_ps_bytes(bom_bytes)
    parsed = mod._parse_ps_json_output(0, decoded, "")
    assert parsed["next_qa_no"] == "QA26120042"

    # 2. Historical .txt with old defects (maj=2, note='外观划伤') MUST be zeroed on clone/import while keeping '—'
    lines, _ = mod.build_template_lines_from_items(
        [
            {"slot": 1, "text": "1.外观检查", "maj_na": False, "min_na": False},
            {"slot": 15, "text": "15.▲抗电强度", "maj_na": False, "min_na": True},
        ],
        inspector="王建",
    )
    # Inject historical defects into slot 1
    lines[21] = "2"
    lines[22] = "3"
    lines[23] = "上次外观划伤批退"
    # Save as UTF-8 BOM .txt (modern Windows Notepad) to verify UTF-8 decoding too
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    utf8_txt = inbox / "old_rejected.txt"
    utf8_txt.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8-sig"))
    imported = mod.parse_qa_source_file(utf8_txt)
    assert imported["lines"][21] == "0"
    assert imported["lines"][22] == "0"
    assert imported["lines"][23] == ""
    slot15_idx = [s[1] for s in mod.QA_TXT_SLOTS if s[0] == 15][0]
    assert imported["lines"][slot15_idx + 1] == "0"
    assert imported["lines"][slot15_idx + 2] == "—"

    # 3. Dry-run txt_exists_conflict MUST fail loud before minting preview_token
    txt_dir = tmp_path / "qa-records"
    txt_dir.mkdir()
    (txt_dir / "QA26120040-B100C (0FG).txt").write_bytes(mod.encode_qa_txt_bytes(lines))
    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(txt_dir))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(tmp_path / "tpl"))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-conflict-secret")
    monkeypatch.setattr(
        mod,
        "invoke_qms_exec",
        lambda action, payload, commit=False, note="": {
            "ok": True,
            "mode": "dry_run",
            "qa_no": "QA26120041",
            "record_name": "QA26120041-B100C (0FG)",
            "txt_path": str(txt_dir / "QA26120041-B100C (0FG).txt"),
            "txt_exists_conflict": True,
        },
    )
    with pytest.raises(mod.AdapterError) as exc_conf:
        mod.handle_request(
            {
                "action": "draft",
                "caller": {"principal": "WJ", "contact_id": "dws:1", "accounts": {"qms": "wj"}},
                "arguments": _base_draft_args(
                    template_record="QA26120040-B100C (0FG)",
                    model_spec='12"B100C (0FG)',  # Also verify inch quote allowed
                    commit=False,
                ),
            }
        )
    assert exc_conf.value.code == "TXT_ALREADY_EXISTS"


def test_import_template_from_structured_items_and_direct_source_file_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    tpl_dir = tmp_path / "qa-templates"
    xlsx = _build_sample_xlsx(inbox / "direct.xlsx")

    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(tpl_dir))
    monkeypatch.setenv("NUVO_QMS_ALLOWED_IMPORT_DIRS", str(inbox))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-items-secret")
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used.json"))

    caller = {"principal": "WJ", "contact_id": "dws:1126305105941263", "accounts": {"qms": "wj"}}

    # 1. Import purely from structured JSON items (AI extracted from text/image)
    dry_items = mod.handle_request(
        {
            "action": "import_template",
            "caller": caller,
            "arguments": {
                "template_name": "NEW-MODEL-X1",
                "model_spec": "X1-PRO",
                "voltage": "230V",
                "dest_country": "德国",
                "aql_cr": "0",
                "aql_maj": "1.0",
                "aql_min": "4.0",
                "items": [
                    "外观：表面喷涂均匀无划伤",
                    {"text": "▲抗电强度：1500VAc/5mA/4秒", "min_na": True},
                    "包装：德文说明书与电源线齐全",
                ],
                "commit": False,
            },
        }
    )
    assert dry_items["ok"] is True
    assert dry_items["txt_line_count"] == 162
    assert dry_items["summary"]["item_count"] == 3
    assert dry_items["summary"]["aql"] == {"cr": "0", "maj": "1.0", "min": "4.0"}

    # 2. Direct one-step draft using user-sent .xlsx as source_file without pre-importing
    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        return {
            "ok": True,
            "action": "write",
            "mode": "dry_run",
            "qa_no": "QA26120043",
            "seq_no": 26120043,
            "record_name": "QA26120043-NQ-A2060-G2",
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)
    direct = mod.handle_request(
        {
            "action": "draft",
            "caller": caller,
            "arguments": {
                "order_no": "PO-1000",
                "product_name": "网放",
                "model_spec": "NQ-A2060-G2",
                "item_no": "02NQA2060G2",
                "order_qty": 5,
                "inspected_qty": 5,
                "sample_qty": 2,
                "source_file": str(xlsx),
                "commit": False,
            },
        }
    )
    assert direct["ok"] is True
    assert direct["template_origin"] == "source_file"
    assert direct["txt_line_count"] == 162
    assert direct["summary"]["aql"] == {"cr": "0", "maj": "1.0", "min": "2.5"}


def _make_official_42_line_template(
    *,
    voltage: str = "120V",
    aql_maj: str = "1.0",
    aql_min: str = "4.0",
    slot15_flags: tuple[str, str] = ("0", "—"),
    slot16_flags: tuple[str, str] = ("0", "—"),
) -> list[str]:
    slots = [""] * 35
    slots[0] = "1、外观：按《电子产品通用外观检验标准》检验"
    slots[6] = "7、铭牌及丝印：清晰无误"  # slot 7 (3-line slot)
    slots[14] = "▲抗电强度：1500VAc/5mA/4秒无爬电报警击穿"  # slot 15
    slots[15] = "▲接地电阻：25A/5秒测试小于0.1Ω"  # slot 16
    slots[34] = "35、包装：附件及外箱标签完整"
    return [voltage, aql_maj, aql_min, *slots, slot15_flags[0], slot15_flags[1], slot16_flags[0], slot16_flags[1], "", ""]


def test_official_sku_template_parse_lookup_and_auto_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    official_root = tmp_path / "official-qa-tpl"
    sku_active = official_root / "02KB100C01AQ"
    sku_active.mkdir(parents=True)
    (sku_active / "02KB100C01AQ.txt").write_bytes(
        ("\r\n".join(_make_official_42_line_template(voltage="120V", aql_maj="1.0", aql_min="4.0")) + "\r\n").encode(
            "gb18030"
        )
    )
    sku_passive = official_root / "01KQM650G1BQ"
    sku_passive.mkdir(parents=True)
    (sku_passive / "01KQM650G1BQ.txt").write_bytes(
        (
            "\r\n".join(
                _make_official_42_line_template(
                    voltage="/",
                    aql_maj="1.0",
                    aql_min="4.0",
                    slot15_flags=("—", "—"),
                    slot16_flags=("—", "—"),
                )
            )
            + "\r\n"
        ).encode("gb18030")
    )

    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(tmp_path / "saved-templates"))
    monkeypatch.setenv("NUVO_QMS_OFFICIAL_TEMPLATE_DIR", str(official_root))
    monkeypatch.setenv("NUVO_QMS_ALLOWED_IMPORT_DIRS", str(official_root))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-official-tpl-secret")
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used.json"))

    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        if action == "lookup":
            return {"ok": True, "yymm": "2612", "next_seq": 26120050, "next_qa_no": "QA26120050", "rows": []}
        return {
            "ok": True,
            "action": "write",
            "mode": "dry_run",
            "qa_no": "QA26120050",
            "seq_no": 26120050,
            "record_name": "QA26120050-B100C (0FG)",
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)
    caller = {"principal": "WJ", "contact_id": "dws:1126305105941263", "accounts": {"qms": "wj"}}

    # 1. Lookup surfaces official_template metadata including AQL 0/1.0/4.0 and voltage
    lu = mod.handle_request({"action": "lookup", "caller": caller, "arguments": {"item_no": "02KB100C01AQ"}})
    assert lu["ok"] is True
    assert lu["official_template"]["template_ref"] == "official:02KB100C01AQ"
    assert lu["official_template"]["voltage"] == "120V"
    assert lu["official_template"]["aql"] == {"cr": "0", "maj": "1.0", "min": "4.0"}
    assert lu["official_template"]["item_count"] == 5

    # 2. Draft auto-matches official SKU template when no saved template exists & inherits AQL 1.0/4.0
    draft = mod.handle_request(
        {
            "action": "draft",
            "caller": caller,
            "arguments": {
                "order_no": "12",
                "product_name": "定阻功放",
                "model_spec": "B100C (0FG)",
                "item_no": "02KB100C01AQ",
                "order_qty": 22,
                "inspected_qty": 22,
                "sample_qty": 8,
                "commit": False,
            },
        }
    )
    assert draft["ok"] is True
    assert draft["template_origin"] == "official_sku_template"
    assert draft["template_record"] == "official:02KB100C01AQ"
    assert draft["txt_line_count"] == 162
    assert draft["summary"]["aql"] == {"cr": "0", "maj": "1.0", "min": "4.0"}
    assert draft["summary"]["ac"] == {"cr": "0", "maj": "0", "min": "1"}

    # 3. Direct parse_qa_source_file on passive speaker official .txt preserves '—'/'—' flags on slots 15 & 16
    parsed_passive = mod.parse_qa_source_file(sku_passive / "01KQM650G1BQ.txt")
    assert parsed_passive["source_format"] == "official_sku_txt"
    assert parsed_passive["voltage"] == ""
    assert parsed_passive["item_no"] == "01KQM650G1BQ"
    by_slot = {it["slot"]: it for it in parsed_passive["items"]}
    assert by_slot[15]["maj"] == "—" and by_slot[15]["min"] == "—"
    assert by_slot[16]["maj"] == "—" and by_slot[16]["min"] == "—"

    # 4. Explicit template_record="official:<SKU>" works too
    draft_explicit = mod.handle_request(
        {
            "action": "draft",
            "caller": caller,
            "arguments": {
                "order_no": "13",
                "product_name": "无源音箱",
                "model_spec": "QM650G1",
                "item_no": "01KQM650G1BQ",
                "order_qty": 10,
                "inspected_qty": 10,
                "sample_qty": 3,
                "template_record": "official:01KQM650G1BQ",
                "commit": False,
            },
        }
    )
    assert draft_explicit["ok"] is True
    assert draft_explicit["template_origin"] == "official_sku_template"
    assert draft_explicit["summary"]["aql"] == {"cr": "0", "maj": "1.0", "min": "4.0"}


def test_official_sku_template_security_edge_cases_and_toctou(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cover P0/P1/P2 hardening: symlink escape, flag/AQL/tab/41-line edges, TOCTOU, import_template, payload."""
    official_dir = tmp_path / "official"
    tpl_dir = tmp_path / "qa-templates"
    txt_dir = tmp_path / "txt"
    outside_dir = tmp_path / "outside"
    for d in (official_dir, tpl_dir, txt_dir, outside_dir):
        d.mkdir(parents=True)

    monkeypatch.setenv("NUVO_QMS_OFFICIAL_TEMPLATE_DIR", str(official_dir))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(tpl_dir))
    monkeypatch.setenv("NUVO_QMS_TXT_DIR", str(txt_dir))
    monkeypatch.setenv("NUVO_QMS_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-signing-key-official-hardening")
    monkeypatch.setenv("NUVO_QMS_ALLOWED_IMPORT_DIRS", f"{official_dir};{tpl_dir}")

    # 1. Symlink escape in official_dir & saved tpl_dir MUST be rejected (P0-1)
    secret_lines = ["120V", "1.0", "4.0"] + ["1.外观" if i == 0 else "" for i in range(35)] + ["0", "—", "0", "—"]
    outside_file = outside_dir / "EVIL01.txt"
    outside_file.write_bytes(("\r\n".join(secret_lines) + "\r\n").encode("gb18030"))
    evil_dir = official_dir / "EVIL01"
    evil_dir.mkdir()
    (evil_dir / "EVIL01.txt").symlink_to(outside_file)
    assert mod._find_official_sku_template("EVIL01") is None

    (tpl_dir / "EVILTPL.txt").symlink_to(outside_file)
    with pytest.raises(mod.AdapterError) as ei:
        mod.load_template_lines(txt_dir, "tpl:EVILTPL")
    assert ei.value.code == "TEMPLATE_NOT_FOUND"

    # Subpath with '/', '..', reserved name CON, and mixed-slash device prefix MUST be rejected (P0-1 / P1-4)
    sub_dir = official_dir / "SUB"
    sub_dir.mkdir()
    (sub_dir / "SECRET.txt").write_bytes(("\r\n".join(secret_lines) + "\r\n").encode("gb18030"))
    assert mod._find_official_sku_template("SUB/SECRET") is None
    assert mod._find_official_sku_template("CON") is None
    assert mod._find_official_sku_template("02KB100C.") is None
    with pytest.raises(mod.AdapterError) as ei_dev:
        mod._resolve_allowed_import_path(r"\/?\C:\Windows\win.ini")
    assert ei_dev.value.code == "SOURCE_FILE_FORBIDDEN"
    with pytest.raises(mod.AdapterError) as ei_null:
        mod.load_template_lines(txt_dir, "official:02KB100\x00A")
    assert ei_null.value.code == "INVALID_ARG"

    # 2. Flag N/A variants ('——', '∕', '–', '―'), '\t' in item text, '1.00'/'4.00' AQL, 41-line EOF (P0-2/P1-1/P1-2)
    edge_items = [""] * 35
    edge_items[0] = "1.面板\t丝印清晰"
    edge_items[6] = "7.Slot7三行步长测试"
    edge_items[14] = "15.▲抗电强度"
    edge_items[15] = "16.▲接地电阻"
    # 41 lines (line 42 empty with no trailing newline) + '——'/'∕'/'–' N/A flags + '1.00'/'4.00' AQL
    edge_41 = ["120V", "1.00", "4.00", *edge_items, "——", "∕", "–"]
    assert len(edge_41) == 41
    parsed_edge = mod.parse_official_qa_template_lines(edge_41, item_no="EDGE01")
    assert parsed_edge["aql"] == {"cr": "0", "maj": "1.0", "min": "4.0"}
    by_slot = {it["slot"]: it for it in parsed_edge["items"]}
    assert by_slot[1]["text"] == "1.面板 丝印清晰"  # tab normalized
    assert by_slot[7]["text"] == "7.Slot7三行步长测试"
    assert by_slot[15]["maj"] == "—" and by_slot[15]["min"] == "—"
    assert by_slot[16]["maj"] == "—" and by_slot[16]["min"] == "0"

    # Non-standard 45-line file with numeric [1]/[2]="100"/"220" or shifted text in [38..41] MUST be rejected (P1-2)
    bad_aql = ["120V", "100", "220", *edge_items, "0", "0", "0", "0", "", "", ""]
    assert mod._is_official_qa_template_lines(bad_aql) is False
    bad_flag = ["120V", "1.0", "4.0", *edge_items, "功能键位置错", "0", "0", "0"]
    assert mod._is_official_qa_template_lines(bad_flag) is False

    # Broken official file MUST surface valid=False in lookup instead of silent None (P1-1)
    bad_sku_dir = official_dir / "BAD01"
    bad_sku_dir.mkdir()
    (bad_sku_dir / "BAD01.txt").write_bytes(("\r\n".join(bad_flag) + "\r\n").encode("gb18030"))
    inspected_bad = mod._inspect_official_sku_template("BAD01")
    assert inspected_bad is not None and inspected_bad["valid"] is False
    assert "error" in inspected_bad

    # 3. 42-line official template placed inside qa-templates MUST normalize to 162 lines, never truncate (P0-3)
    good_42 = ["120V", "1.0", "4.0", *edge_items, "0", "—", "—", "—"]
    (tpl_dir / "MANUAL42.txt").write_bytes(("\r\n".join(good_42) + "\r\n").encode("gb18030"))
    _, loaded_manual = mod.load_template_lines(txt_dir, "tpl:MANUAL42")
    assert len(loaded_manual) == 162

    # 4. Full 2-phase commit payload verification + TOCTOU PREVIEW_MISMATCH + import_template clone:official:<SKU>
    sku_dir = official_dir / "02KB100C01AQ"
    sku_dir.mkdir()
    sku_file = sku_dir / "02KB100C01AQ.txt"
    sku_file.write_bytes(("\r\n".join(good_42) + "\r\n").encode("gb18030"))

    captured_payloads: list[dict[str, object]] = []

    def _capture_exec(action: str, payload: dict[str, object], *, commit: bool = False, note: str = "") -> dict[str, object]:
        captured_payloads.append({"action": action, "payload": payload, "commit": commit, "note": note})
        if action == "lookup":
            return {"ok": True, "rows": [], "next_qa_no": "QA26120088"}
        return {"ok": True, "qa_no": "QA26120088", "record_name": "QA26120088-B100C (0FG)", "id": 9999}

    monkeypatch.setattr(mod, "invoke_qms_exec", _capture_exec)
    caller = {"principal": "WJ", "contact_id": "dws:1126305105941263", "accounts": {"qms": "wj"}}

    # import_template from official:<SKU> records clone:official:<SKU>
    imp_dry = mod.handle_request(
        {
            "action": "import_template",
            "caller": caller,
            "arguments": {
                "template_name": "B100C-OFG-TEST",
                "base_template": "official:02KB100C01AQ",
                "model_spec": "B100C (0FG)",
                "commit": False,
            },
        }
    )
    assert imp_dry["ok"] is True
    assert imp_dry["source"] == "clone:official:02KB100C01AQ"

    # Draft dry-run -> verify txt_lines in commit payload -> also test TOCTOU if file mutated
    base_draft_args = {
        "order_no": "18",
        "product_name": "定阻功放",
        "model_spec": "B100C (0FG)",
        "item_no": "02KB100C01AQ",
        "order_qty": 22,
        "inspected_qty": 22,
        "sample_qty": 8,
    }
    dry = mod.handle_request({"action": "draft", "caller": caller, "arguments": {**base_draft_args, "commit": False}})
    assert dry["ok"] is True
    token = dry["preview_token"]

    # Commit succeeds and sends exact 162-line txt_lines with slot 7 & slot 15/16 preserved
    comm = mod.handle_request(
        {
            "action": "draft",
            "caller": caller,
            "arguments": {
                **base_draft_args,
                "commit": True,
                "preview_token": token,
                "note": "王建确认落库官方模板QA单",
            },
        }
    )
    assert comm["ok"] is True
    create_calls = [c["payload"] for c in captured_payloads if c["action"] == "write" and c["commit"] is True]
    assert len(create_calls) == 1
    sent_lines = create_calls[0]["txt_lines"]
    assert isinstance(sent_lines, list) and len(sent_lines) == 162
    assert sent_lines[10:13] == ["0", "1.0", "4.0"]
    # Slot 7 starts at index 44 (3-line stride)
    assert sent_lines[44] == "7.Slot7三行步长测试"
    # Slot 15 starts at index 75 (4-line stride: text, '0', '—', '')
    assert sent_lines[75:79] == ["15.▲抗电强度", "0", "—", ""]
    # Slot 16 starts at index 79 (4-line stride: text, '—', '—', '')
    assert sent_lines[79:83] == ["16.▲接地电阻", "—", "—", ""]

    # TOCTOU: mutate official file after dry-run -> commit MUST fail with PREVIEW_MISMATCH
    dry2 = mod.handle_request({"action": "draft", "caller": caller, "arguments": {**base_draft_args, "commit": False}})
    mutated = list(good_42)
    mutated[3] = "1.面板丝印被篡改"
    sku_file.write_bytes(("\r\n".join(mutated) + "\r\n").encode("gb18030"))
    with pytest.raises(mod.AdapterError) as ei_toctou:
        mod.handle_request(
            {
                "action": "draft",
                "caller": caller,
                "arguments": {
                    **base_draft_args,
                    "commit": True,
                    "preview_token": dry2["preview_token"],
                    "note": "王建确认落库官方模板QA单",
                },
            }
        )
    assert ei_toctou.value.code == "PREVIEW_MISMATCH"
