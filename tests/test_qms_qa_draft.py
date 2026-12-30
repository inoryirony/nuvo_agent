from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters.qms import qms_qa_draft as mod


@pytest.fixture(autouse=True)
def _isolate_qms_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Prevent tests from ever falling back to Windows default D:\\work\\kustom-qms on POSIX."""
    qms_root = tmp_path / "kustom-qms"
    monkeypatch.setenv("NUVO_QMS_ROOT", str(qms_root))
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(qms_root / "sessions" / ".qms_qa_draft_used.json"))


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
    assert set(names.keys()) == {
        "qms_qa_lookup",
        "qms_qa_draft",
        "qms_qa_import_template",
        "qms_qa_audit",
        "qms_qa_update_draft",
    }
    assert names["qms_qa_import_template"]["lock"] == "qms_qa_write"
    assert names["qms_qa_import_template"]["dry_run_when"] == {"commit": False}
    assert names["qms_qa_lookup"]["action"] == "lookup"
    assert names["qms_qa_lookup"]["lock"] == "qms_read"
    assert names["qms_qa_draft"]["action"] == "draft"
    assert names["qms_qa_draft"]["lock"] == "qms_qa_write"
    assert names["qms_qa_draft"]["dry_run_when"] == {"commit": False}
    assert names["qms_qa_audit"]["action"] == "audit"
    assert names["qms_qa_audit"]["lock"] == "qms_qa_write"
    assert names["qms_qa_audit"]["dry_run_when"] == {"commit": False}
    assert names["qms_qa_update_draft"]["action"] == "update_draft"
    assert names["qms_qa_update_draft"]["lock"] == "qms_qa_write"
    assert names["qms_qa_update_draft"]["dry_run_when"] == {"commit": False}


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

    # 1. Uses shared _qms_exec_common.ps1 (ConvertTo-SecureString, UTF-8 stdout, no hardcoded D:\work\kustom-qms)
    assert "_qms_exec_common.ps1" in text
    assert "Write-QmsUtf8Stdout" in text
    assert "Assert-QmsPathContained" in text
    assert "D:\\work\\kustom-qms" not in text
    assert "catch {}" not in text.replace("catch {}\n", "catch {}\n") or "Append-QmsAuditLog" in text
    assert "Append-QmsAuditLog" in text
    assert "[月份] = @month_int" in text or "月份 = @month_int" in text
    common_text = ps1_path.with_name("_qms_exec_common.ps1").read_text(encoding="utf-8-sig")
    assert "ConvertTo-SecureString" in common_text or "Unprotect-QmsSecureString" in common_text
    assert 'Initial Catalog"] = $database' in common_text
    assert "NUVOSQL" in text
    assert "OpenStandardOutput()" in common_text

    # 2. Uses Serializable tx, UPDLOCK/HOLDLOCK, SCOPE_IDENTITY, atomic Move/Replace, GB18030, DateTime only
    assert 'ValidateSet("lookup", "write", "audit", "update_draft")' in text
    assert "IsolationLevel]::Serializable" in text
    assert "UPDLOCK, HOLDLOCK" in text
    assert "SCOPE_IDENTITY()" in text
    assert "[System.IO.File]::Move(" in text
    assert "Restore-TxtFileBytes" in text
    assert "SHA256]::Create()" in text
    assert "expected_txt_sha256" in text
    assert "TOCTOU_CONFLICT" in text
    assert "INVALID_RECORD_INSPECTOR" in text
    assert "$txtTouchAttempted = $true" in text
    assert "txt_restore_failed" in text
    assert "tx_rollback_failed" in text
    assert "audit_log_written" in text
    assert "PSObject.Properties.Name -contains" in text
    assert "54936" in text
    assert "[System.Data.SqlDbType]::Date]" not in text
    assert not re.findall(r'"[^"]*\$[A-Za-z_][A-Za-z0-9_]*:[^"]*"', text)

    # 3. Every SQL block is in a single-quoted here-string (@' ... '@) with ZERO $variable interpolation
    sql_blocks = re.findall(r"@'\r?\n(.*?)\r?\n'@", text, flags=re.DOTALL)
    assert len(sql_blocks) >= 10
    for block in sql_blocks:
        assert "$" not in block, f"SQL interpolation found in SQL block: {block[:120]}"

    # 4. lookup returns 审核人 and 已入库
    lookup_blocks = [b for b in sql_blocks if "SELECT TOP (@limit)" in b]
    assert len(lookup_blocks) == 1
    assert "审核人" in lookup_blocks[0]
    assert "已入库" in lookup_blocks[0]

    # 5. INSERT never includes IDENTITY column 序号 and hardcodes unaudited columns
    insert_blocks = [b for b in sql_blocks if "INSERT INTO dbo.QA检验单" in b]
    assert len(insert_blocks) == 1
    ins_sql = insert_blocks[0]
    col_section = ins_sql.split("VALUES")[0]
    assert "序号" not in col_section
    assert "0, NULL, NULL, NULL, @aql_cr, @aql_maj, @aql_min," in ins_sql
    assert "0, NULL, NULL," in ins_sql

    # 6. Audit & update_draft UPDATE blocks enforce strict column boundaries
    update_blocks = [b for b in sql_blocks if "UPDATE dbo.QA检验单" in b]
    assert len(update_blocks) == 2
    audit_upd = [b for b in update_blocks if "审核人 = @auditor" in b]
    assert len(audit_upd) == 1
    assert "审核 = 1, 审核人 = @auditor" in audit_upd[0]
    for forbidden_wh in ("已入库", "入库签单", "签单日期"):
        assert forbidden_wh not in audit_upd[0]

    draft_upd = [b for b in update_blocks if "订单号 = @order_no" in b]
    assert len(draft_upd) == 1
    set_section = draft_upd[0].split("WHERE")[0]
    where_section = draft_upd[0].split("WHERE")[1]
    for immutable_col in (
        "序号",
        "编号",
        "检验编号",
        "检验员",
        "录入日期",
        "检验记录",
        "审核",
        "审核人",
        "车间意见",
        "车间签字",
        "已入库",
        "入库签单",
        "签单日期",
    ):
        assert immutable_col not in set_section, f"Immutable column {immutable_col} in draft UPDATE SET!"
    assert "月份 = @month_int" in set_section
    assert "ISNULL(审核, 0) = 0" in where_section
    assert "ISNULL(已入库, 0) = 0" in where_section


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

    monkeypatch.setenv("NUVO_QMS_ROOT", str(tmp_path / "kustom-qms"))
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used_official.json"))
    monkeypatch.setenv("NUVO_QMS_OFFICIAL_TEMPLATE_DIR", str(official_dir))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(tpl_dir))
    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(txt_dir))
    monkeypatch.setenv("NUVO_QMS_QA_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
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

    captured_payloads: list[dict[str, Any]] = []

    def _capture_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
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


def _make_db_qa_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "序号": 5001,
        "编号": 26120057,
        "检验编号": "QA26120057",
        "订单号": "P00956838-MFI",
        "整机名称": "定阻功放",
        "型号规格": "B100C (0FG)",
        "物料编码": "02KB100C01AQ",
        "周期码": "2649",
        "销往国": "美国",
        "工作电压": "120V",
        "检验日期": "2026-12-11",
        "订单数": 22,
        "送检数": 22,
        "抽样数": 5,
        "抽样数轻": "5",
        "合格数": 5,
        "不合格数": 0,
        "检验结果": "合格",
        "不合格原因": "",
        "检验员": "王建",
        "检验记录": "QA26120057-B100C (0FG)",
        "月份": 2612,
        "备注": "初检正常",
        "致命缺陷": "0",
        "重缺陷": "0",
        "轻缺陷": "0",
        "cr": "0",
        "maj": "1.0",
        "min": "2.5",
        "审核": 0,
        "审核人": None,
        "已入库": 0,
        "抽检": 1,
        "全检": 0,
        "电性能": 1,
        "附件": 1,
        "包装": 1,
        "整机批退批": 0,
        "附件批退批": 0,
        "包装批退批": 0,
        "CR不合格": 0,
        "Maj不合格": 0,
        "Min不合格": 0,
        "批退复检": 0,
        "txt_exists": True,
    }
    row.update(overrides)
    return row


def test_qms_qa_audit_flows_and_security_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    txt_dir = tmp_path / "qa-records"
    txt_dir.mkdir()
    lines_162 = _make_standard_template_lines(audited=False)
    lines_162[0] = "QA26120057"
    lines_162[160] = "初检正常"
    lines_162[161] = "王建"
    txt_file_57 = _write_template(txt_dir, "QA26120057-B100C (0FG)", lines_162)

    lines_zhy = list(lines_162)
    lines_zhy[0] = "QA26120058"
    lines_zhy[161] = "庄海燕"
    _write_template(txt_dir, "QA26120058-B100C (0FG)", lines_zhy)

    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(txt_dir))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-qa-audit-secret")
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used_audit.json"))

    db_rows: dict[str, dict[str, Any]] = {
        "QA26120057": _make_db_qa_row(序号=5001, 检验编号="QA26120057", 检验员="王建", 检验记录="QA26120057-B100C (0FG)"),
        "QA26120058": _make_db_qa_row(
            序号=5002,
            检验编号="QA26120058",
            检验员="庄海燕",
            检验记录="QA26120058-B100C (0FG)",
            已入库=1,  # Legacy unaudited-but-warehoused row MUST still be auditable
        ),
        "QA26120059": _make_db_qa_row(
            序号=5003,
            检验编号="QA26120059",
            检验员="王建",
            检验记录="QA26120057-B100C (0FG)",
            审核=1,
            审核人="庄海燕",
        ),
        "QA26120060": _make_db_qa_row(
            序号=5004,
            检验编号="QA26120060",
            检验员="王建",
            检验记录="QA26120060-MISSING",
        ),
    }
    captured_audit_calls: list[dict[str, Any]] = []

    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        if action == "lookup":
            qa = str(payload.get("qa_no") or "").upper()
            row = db_rows.get(qa)
            return {"ok": True, "action": "lookup", "rows": [dict(row)] if row else []}
        assert action == "audit"
        captured_audit_calls.append({"payload": payload, "commit": commit, "note": note})
        return {
            "ok": True,
            "action": "audit",
            "mode": "commit" if commit else "dry_run",
            "seq_id": payload["seq_id"],
            "qa_no": payload["qa_no"],
            "inspector": payload["inspector"],
            "auditor": payload["auditor"],
            "record_name": payload["record_name"],
            "txt_path": str(txt_dir / f"{payload['record_name']}.txt"),
            "txt_lines": len(payload["txt_lines"]),
            "rows_affected": 1,
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)

    caller_wj = {"principal": "WJ", "contact_id": "dws:wj", "accounts": {"qms": "wj"}}
    caller_zhy = {"principal": "ZHY", "contact_id": "dws:zhy", "accounts": {"qms": "zhy"}}
    caller_cwm = {"principal": "CWM", "contact_id": "dws:cwm", "accounts": {"qms": "cwm"}}

    # 1. Normal 王建 -> 庄海燕 flow (dry-run -> commit -> replay blocked)
    dry1 = mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120057", "commit": False}})
    assert dry1["ok"] is True
    assert dry1["mode"] == "dry_run"
    assert dry1["inspector"] == "王建"
    assert dry1["auditor"] == "庄海燕"
    assert dry1["audited"] is False
    assert dry1["txt_line_count_before"] == 162
    assert dry1["txt_line_count"] == 165
    tok1 = dry1["preview_token"]
    assert tok1.startswith("pqaa.")
    assert captured_audit_calls[-1]["commit"] is False

    comm1 = mod.handle_request(
        {
            "action": "audit",
            "caller": caller_zhy,
            "arguments": {"qa_no": "QA26120057", "commit": True, "preview_token": tok1, "note": "庄海燕复核无误同意审单"},
        }
    )
    assert comm1["ok"] is True
    assert comm1["mode"] == "commit"
    assert comm1["audited"] is True
    assert comm1["auditor"] == "庄海燕"
    sent_lines = captured_audit_calls[-1]["payload"]["txt_lines"]
    assert len(sent_lines) == 165
    assert sent_lines[:162] == lines_162
    assert sent_lines[162] == ""
    assert sent_lines[163] == ""
    assert sent_lines[164] == "庄海燕"
    # Verify GB18030 CRLF roundtrip on audited 165-line file
    raw_165 = mod.encode_qa_txt_bytes(sent_lines)
    assert raw_165.endswith(b"\r\n")
    assert raw_165.decode("gb18030").splitlines() == sent_lines

    # Replay MUST fail
    with pytest.raises(mod.AdapterError) as exc_replay:
        mod.handle_request(
            {
                "action": "audit",
                "caller": caller_zhy,
                "arguments": {"qa_no": "QA26120057", "commit": True, "preview_token": tok1, "note": "庄海燕复核无误同意审单"},
            }
        )
    assert exc_replay.value.code == "PREVIEW_ALREADY_USED"

    # 2. Normal 庄海燕 -> 蔡谓明 flow (even when legacy 已入库=1)
    dry2 = mod.handle_request({"action": "audit", "caller": caller_cwm, "arguments": {"qa_no": "QA26120058", "commit": False}})
    assert dry2["ok"] is True
    assert dry2["inspector"] == "庄海燕"
    assert dry2["auditor"] == "蔡谓明"
    assert dry2["warehoused"] is True
    comm2 = mod.handle_request(
        {
            "action": "audit",
            "caller": caller_cwm,
            "arguments": {
                "qa_no": "QA26120058",
                "commit": True,
                "preview_token": dry2["preview_token"],
                "note": "蔡谓明确认审核通过",
            },
        }
    )
    assert comm2["ok"] is True
    assert captured_audit_calls[-1]["payload"]["txt_lines"][164] == "蔡谓明"

    # 3. Self-audit blocked (庄海燕 auditing 庄海燕's own row -> SELF_AUDIT_FORBIDDEN)
    with pytest.raises(mod.AdapterError) as exc_self:
        mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120058", "commit": False}})
    assert exc_self.value.code == "SELF_AUDIT_FORBIDDEN"

    # 4. Unauthorized caller blocked (王建 not in auditors allowlist -> AUDITOR_NOT_ALLOWED)
    with pytest.raises(mod.AdapterError) as exc_unauth:
        mod.handle_request({"action": "audit", "caller": caller_wj, "arguments": {"qa_no": "QA26120058", "commit": False}})
    assert exc_unauth.value.code == "AUDITOR_NOT_ALLOWED"

    # 5. Passing auditor in arguments MUST be rejected (no proxy signing)
    with pytest.raises(mod.AdapterError) as exc_spoof:
        mod.handle_request(
            {
                "action": "audit",
                "caller": caller_zhy,
                "arguments": {"qa_no": "QA26120057", "auditor": "蔡谓明", "commit": False},
            }
        )
    assert exc_spoof.value.code == "AUDITOR_OVERRIDE_FORBIDDEN"

    # 6. Chain mismatch blocked (extra env auditor not in DEFAULT_QA_AUDITOR_MAP["王建"])
    monkeypatch.setenv("NUVO_QMS_QA_AUDITORS", "庄海燕,蔡谓明,马凌良,外审员A")
    caller_extra = {"principal": "EXT", "contact_id": "dws:ext", "accounts": {"qms": "外审员A"}}
    with pytest.raises(mod.AdapterError) as exc_chain:
        mod.handle_request({"action": "audit", "caller": caller_extra, "arguments": {"qa_no": "QA26120057", "commit": False}})
    assert exc_chain.value.code == "AUDITOR_CHAIN_MISMATCH"
    monkeypatch.delenv("NUVO_QMS_QA_AUDITORS", raising=False)

    # 7. Already audited, missing QA row, missing .txt all blocked
    with pytest.raises(mod.AdapterError) as exc_done:
        mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120059", "commit": False}})
    assert exc_done.value.code == "ALREADY_AUDITED"

    with pytest.raises(mod.AdapterError) as exc_nf:
        mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26129999", "commit": False}})
    assert exc_nf.value.code == "QA_NOT_FOUND"

    with pytest.raises(mod.AdapterError) as exc_txt:
        mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120060", "commit": False}})
    assert exc_txt.value.code == "TXT_MISSING"

    # 8. TOCTOU: DB row snapshot changes between dry-run and commit -> PREVIEW_MISMATCH
    dry_toctou = mod.handle_request(
        {"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120057", "commit": False}}
    )
    db_rows["QA26120057"]["备注"] = "提交前被人悄悄改了备注"
    with pytest.raises(mod.AdapterError) as exc_toctou:
        mod.handle_request(
            {
                "action": "audit",
                "caller": caller_zhy,
                "arguments": {
                    "qa_no": "QA26120057",
                    "commit": True,
                    "preview_token": dry_toctou["preview_token"],
                    "note": "庄海燕复核无误同意审单",
                },
            }
        )
    assert exc_toctou.value.code == "PREVIEW_MISMATCH"

    # 9. render_audited_txt_lines preserves existing workshop lines 162..163 if already present
    existing_with_workshop = list(lines_162) + ["车间同意返工", "车间主任B", ""]
    out_ws = mod.render_audited_txt_lines(existing_with_workshop, "庄海燕")
    assert len(out_ws) == 165
    assert out_ws[162] == "车间同意返工"
    assert out_ws[163] == "车间主任B"
    assert out_ws[164] == "庄海燕"
    assert txt_file_57.is_file()


def test_qms_qa_update_draft_flows_and_security_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    txt_dir = tmp_path / "qa-records"
    txt_dir.mkdir()
    lines_orig = _make_standard_template_lines(audited=False)
    lines_orig[0] = "QA26120057"
    lines_orig[1] = "B100C (0FG)"
    lines_orig[4] = "P00956838-MFI"
    lines_orig[5] = "22"
    lines_orig[6] = "2649"
    lines_orig[7] = "2026-12-11"
    lines_orig[8] = "22"
    lines_orig[9] = "5"
    # Put an item defect count in slot 1 (untouched) and identifiable text in slot 2 (to override)
    lines_orig[20] = "1、外观：按标准检验"
    lines_orig[21] = "1"
    lines_orig[22] = "0"
    lines_orig[23] = "保留历史记录备注"
    lines_orig[24] = "2、软件版本号：B2.0.5"
    lines_orig[160] = "初检正常"
    lines_orig[161] = "王建"
    txt_path = _write_template(txt_dir, "QA26120057-B100C (0FG)", lines_orig)

    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(txt_dir))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-qa-update-secret")
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used_upd.json"))

    db_rows: dict[str, dict[str, Any]] = {
        "QA26120057": _make_db_qa_row(序号=5001, 检验编号="QA26120057", 检验员="王建", 检验记录="QA26120057-B100C (0FG)"),
        "QA26120058": _make_db_qa_row(
            序号=5002,
            检验编号="QA26120058",
            检验员="王建",
            检验记录="QA26120057-B100C (0FG)",
            审核=1,
            审核人="庄海燕",
        ),
        "QA26120059": _make_db_qa_row(
            序号=5003,
            检验编号="QA26120059",
            检验员="王建",
            检验记录="QA26120057-B100C (0FG)",
            审核=0,
            已入库=1,
        ),
    }
    captured_upd_calls: list[dict[str, Any]] = []

    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        if action == "lookup":
            qa = str(payload.get("qa_no") or "").upper()
            row = db_rows.get(qa)
            return {"ok": True, "action": "lookup", "rows": [dict(row)] if row else []}
        assert action == "update_draft"
        captured_upd_calls.append({"payload": payload, "commit": commit, "note": note})
        return {
            "ok": True,
            "action": "update_draft",
            "mode": "commit" if commit else "dry_run",
            "seq_id": payload["seq_id"],
            "qa_no": payload["qa_no"],
            "inspector": payload["inspector"],
            "editor": payload["editor"],
            "record_name": payload["record_name"],
            "txt_path": str(txt_dir / f"{payload['record_name']}.txt"),
            "txt_lines": len(payload["txt_lines"]),
            "rows_affected": 1,
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)

    caller_wj = {"principal": "WJ", "contact_id": "dws:wj", "accounts": {"qms": "wj"}}
    caller_zhy = {"principal": "ZHY", "contact_id": "dws:zhy", "accounts": {"qms": "zhy"}}
    caller_other = {"principal": "ZL", "contact_id": "dws:zl", "accounts": {"qms": "张林"}}

    # 1. Partial update by original inspector (王建) + item_overrides
    upd_args = {
        "qa_no": "QA26120057",
        "updates": {
            "sample_qty": 8,
            "defect_qty": 1,
            "result": "批退",
            "defect_reason": "外观划伤",
            "remark": "已更正抽样数与缺陷数",
            "aql_min": "4.0",
            "maj_defects": 1,
            "reject_categories": ["elec"],
        },
        "item_overrides": [
            {"match": "B2.0.5", "text": "2、软件版本号：B2.0.6"},
        ],
    }
    dry = mod.handle_request({"action": "update_draft", "caller": caller_wj, "arguments": {**upd_args, "commit": False}})
    assert dry["ok"] is True
    assert dry["mode"] == "dry_run"
    assert dry["editor"] == "王建"
    assert dry["inspector"] == "王建"
    assert dry["record_name"] == "QA26120057-B100C (0FG)"
    assert dry["after_fields"]["sample_qty"] == 8
    assert dry["after_fields"]["sample_qty_minor"] == "8"
    assert dry["after_fields"]["pass_qty"] == 7
    assert dry["after_fields"]["defect_qty"] == 1
    assert dry["after_fields"]["ac_min"] == "1"  # n=8, AQL 4.0 -> Ac=1
    assert dry["stats"]["总批退批"] == 1
    assert dry["stats"]["整机批退批"] == 1
    assert dry["stats"]["Maj不合格"] == 1
    assert dry["after_fields"]["order_no"] == "P00956838-MFI"  # untouched field preserved
    tok = dry["preview_token"]
    assert tok.startswith("pqau.")

    # Verify .txt lines preserve untouched slot 1 (including its defect count/note!) and apply slot 2 override
    sent_dry_lines = captured_upd_calls[-1]["payload"]["txt_lines"]
    assert len(sent_dry_lines) == 162
    assert sent_dry_lines[0] == "QA26120057"
    assert sent_dry_lines[9] == "8"
    assert sent_dry_lines[12] == "4.0"
    assert sent_dry_lines[18] == "1"
    assert sent_dry_lines[19] == "批退"
    assert sent_dry_lines[20:24] == ["1、外观：按标准检验", "1", "0", "保留历史记录备注"]
    assert sent_dry_lines[24] == "2、软件版本号：B2.0.6"
    assert sent_dry_lines[158] == "1"
    assert sent_dry_lines[160] == "已更正抽样数与缺陷数"
    assert sent_dry_lines[161] == "王建"

    # Commit succeeds & replay is blocked
    comm = mod.handle_request(
        {
            "action": "update_draft",
            "caller": caller_wj,
            "arguments": {**upd_args, "commit": True, "preview_token": tok, "note": "王建确认修改未审核草稿"},
        }
    )
    assert comm["ok"] is True
    assert comm["mode"] == "commit"
    assert captured_upd_calls[-1]["commit"] is True

    with pytest.raises(mod.AdapterError) as exc_replay:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {**upd_args, "commit": True, "preview_token": tok, "note": "王建确认修改未审核草稿"},
            }
        )
    assert exc_replay.value.code == "PREVIEW_ALREADY_USED"

    # 2. Authorized auditor (庄海燕) editing 王建's draft succeeds and preserves original 检验员="王建"
    dry_aud = mod.handle_request(
        {
            "action": "update_draft",
            "caller": caller_zhy,
            "arguments": {"qa_no": "QA26120057", "updates": {"remark": "审核员协助补齐备注"}, "commit": False},
        }
    )
    assert dry_aud["ok"] is True
    assert dry_aud["editor"] == "庄海燕"
    assert dry_aud["inspector"] == "王建"
    assert captured_upd_calls[-1]["payload"]["txt_lines"][161] == "王建"

    # 3. Non-whitelisted fields strictly rejected
    for forbidden in ("qa_no", "inspector", "审核", "审核人", "已入库", "入库签单", "签单日期", "检验记录", "序号", "编号"):
        with pytest.raises(mod.AdapterError) as exc_forb:
            mod.handle_request(
                {
                    "action": "update_draft",
                    "caller": caller_wj,
                    "arguments": {"qa_no": "QA26120057", "updates": {forbidden: "tamper"}, "commit": False},
                }
            )
        assert exc_forb.value.code == "FORBIDDEN_UPDATE_FIELD"

    # 4. Already audited & already warehoused rejected
    with pytest.raises(mod.AdapterError) as exc_aud:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {"qa_no": "QA26120058", "updates": {"remark": "尝试改已审单"}, "commit": False},
            }
        )
    assert exc_aud.value.code == "ALREADY_AUDITED"

    with pytest.raises(mod.AdapterError) as exc_wh:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {"qa_no": "QA26120059", "updates": {"remark": "尝试改已入库单"}, "commit": False},
            }
        )
    assert exc_wh.value.code == "ALREADY_WAREHOUSED"

    # 5. Unauthorized editor rejected
    with pytest.raises(mod.AdapterError) as exc_editor:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_other,
                "arguments": {"qa_no": "QA26120057", "updates": {"remark": "非本人非审核员"}, "commit": False},
            }
        )
    assert exc_editor.value.code == "DRAFT_EDIT_NOT_ALLOWED"

    # 6. Business validations: pass_qty + defect_qty > sample_qty, empty updates, no-op
    with pytest.raises(mod.AdapterError) as exc_qty:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {"qa_no": "QA26120057", "updates": {"pass_qty": 4, "defect_qty": 2}, "commit": False},
            }
        )
    assert exc_qty.value.code == "INVALID_ARG"

    with pytest.raises(mod.AdapterError) as exc_empty:
        mod.handle_request(
            {"action": "update_draft", "caller": caller_wj, "arguments": {"qa_no": "QA26120057", "updates": {}, "commit": False}}
        )
    assert exc_empty.value.code == "INVALID_ARG"

    with pytest.raises(mod.AdapterError) as exc_noop:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {"qa_no": "QA26120057", "updates": {"remark": "初检正常"}, "commit": False},
            }
        )
    assert exc_noop.value.code == "NO_CHANGES"

    # 7. TOCTOU: DB row OR .txt file mutated between dry-run and commit -> PREVIEW_MISMATCH
    dry_t1 = mod.handle_request(
        {
            "action": "update_draft",
            "caller": caller_wj,
            "arguments": {"qa_no": "QA26120057", "updates": {"remark": "修改备注A"}, "commit": False},
        }
    )
    db_rows["QA26120057"]["订单数"] = 99
    with pytest.raises(mod.AdapterError) as exc_t_db:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {
                    "qa_no": "QA26120057",
                    "updates": {"remark": "修改备注A"},
                    "commit": True,
                    "preview_token": dry_t1["preview_token"],
                    "note": "王建确认修改未审核草稿",
                },
            }
        )
    assert exc_t_db.value.code == "PREVIEW_MISMATCH"

    dry_t2 = mod.handle_request(
        {
            "action": "update_draft",
            "caller": caller_wj,
            "arguments": {"qa_no": "QA26120057", "updates": {"remark": "修改备注B"}, "commit": False},
        }
    )
    mutated_lines = list(lines_orig)
    mutated_lines[20] = "1、外观：被并发篡改"
    txt_path.write_bytes(mod.encode_qa_txt_bytes(mutated_lines))
    with pytest.raises(mod.AdapterError) as exc_t_txt:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {
                    "qa_no": "QA26120057",
                    "updates": {"remark": "修改备注B"},
                    "commit": True,
                    "preview_token": dry_t2["preview_token"],
                    "note": "王建确认修改未审核草稿",
                },
            }
        )
    assert exc_t_txt.value.code == "PREVIEW_MISMATCH"


def test_review_hardening_p0_p1_p2_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    txt_dir = tmp_path / "qa-records"
    txt_dir.mkdir()
    lines_base = _make_standard_template_lines(audited=False)
    lines_base[0] = "QA26120070"
    lines_base[20] = "1、外观：按标准检验"
    lines_base[21] = "1"
    lines_base[22] = "0"
    lines_base[23] = "槽位1原始缺陷备注"
    lines_base[161] = "王建"
    txt_70 = _write_template(txt_dir, "QA26120070-B100C (0FG)", lines_base)

    # 165-line file with workshop comment/signature and empty auditor line
    lines_ws_unaudited = list(lines_base) + ["车间同意返工", "车间主任A", ""]
    lines_ws_unaudited[0] = "QA26120071"
    _write_template(txt_dir, "QA26120071-B100C (0FG)", lines_ws_unaudited)

    # 165-line file already having auditor on line 165
    lines_txt_audited = list(lines_base) + ["", "", "庄海燕"]
    lines_txt_audited[0] = "QA26120072"
    _write_template(txt_dir, "QA26120072-B100C (0FG)", lines_txt_audited)

    # Full-inspect legacy draft with sample_qty=0, empty AQL, legacy order_no chars
    lines_legacy = list(lines_base)
    lines_legacy[0] = "QA26120073"
    lines_legacy[9] = "0"
    _write_template(txt_dir, "QA26120073-LEGACY", lines_legacy)

    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(txt_dir))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-hardening-secret")
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used_hardening.json"))

    db_rows: dict[str, dict[str, Any]] = {
        "QA26120070": _make_db_qa_row(
            序号=6001,
            检验编号="QA26120070",
            检验员="王建",
            检验记录="QA26120070-B100C (0FG)",
            已入库=1,
        ),
        "QA26120071": _make_db_qa_row(
            序号=6002,
            检验编号="QA26120071",
            检验员="王建",
            检验记录="QA26120071-B100C (0FG)",
        ),
        "QA26120072": _make_db_qa_row(
            序号=6003,
            检验编号="QA26120072",
            检验员="王建",
            检验记录="QA26120072-B100C (0FG)",
        ),
        "QA26120073": _make_db_qa_row(
            序号=6004,
            检验编号="QA26120073",
            检验员="王建",
            检验记录="QA26120073-LEGACY",
            订单号="OLD'PO;01",
            全检=1,
            抽检=0,
            抽样数=0,
            抽样数轻="",
            合格数=22,
            不合格数=0,
            cr="",
            maj="",
            min="",
            致命缺陷="",
            重缺陷="",
            轻缺陷="",
        ),
        "QA26120074": _make_db_qa_row(
            序号=6005,
            检验编号="QA26120074",
            检验员="",
            检验记录="QA26120070-B100C (0FG)",
        ),
        "QA26120075": _make_db_qa_row(
            序号=6006,
            检验编号="QA26120075",
            检验员="蔡谓明",
            检验记录="QA26120070-B100C (0FG)",
        ),
        "QA26120076": _make_db_qa_row(
            序号=6007,
            检验编号="QA26120076",
            检验员="马凌良",
            检验记录="QA26120070-B100C (0FG)",
        ),
        "QA26120077": _make_db_qa_row(
            序号=6008,
            检验编号="QA26120077",
            检验员="王建",
            检验记录="QA26120073-LEGACY",
            检验日期="",
        ),
    }

    captured: list[dict[str, Any]] = []

    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        if action == "lookup":
            qa = str(payload.get("qa_no") or "").upper()
            row = db_rows.get(qa)
            return {"ok": True, "action": "lookup", "rows": [dict(row)] if row else []}
        captured.append({"action": action, "payload": payload, "commit": commit, "note": note})
        return {
            "ok": True,
            "action": action,
            "mode": "commit" if commit else "dry_run",
            "seq_id": payload["seq_id"],
            "qa_no": payload["qa_no"],
            "record_name": payload["record_name"],
            "txt_path": str(txt_dir / f"{payload['record_name']}.txt"),
            "txt_lines": len(payload["txt_lines"]),
            "rows_affected": 1,
            "audit_log_written": commit,
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)

    caller_wj = {"principal": "WJ", "contact_id": "dws:wj", "accounts": {"qms": "wj"}}
    caller_zhy = {"principal": "ZHY", "contact_id": "dws:zhy", "accounts": {"qms": "zhy"}}
    caller_cwm = {"principal": "CWM", "contact_id": "dws:cwm", "accounts": {"qms": "cwm"}}
    caller_mll = {"principal": "MLL", "contact_id": "dws:mll", "accounts": {"qms": "Maxu"}}

    # P0-3: empty inspector MUST fail closed with INVALID_RECORD_INSPECTOR
    with pytest.raises(mod.AdapterError) as exc_empty_insp:
        mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120074", "commit": False}})
    assert exc_empty_insp.value.code == "INVALID_RECORD_INSPECTOR"

    # P0-3: full chain prevents 庄海燕 from auditing 蔡谓明 or 马凌良; 蔡谓明 <-> 马凌良 mutual review allowed
    with pytest.raises(mod.AdapterError) as exc_rev_cwm:
        mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120075", "commit": False}})
    assert exc_rev_cwm.value.code == "AUDITOR_CHAIN_MISMATCH"
    with pytest.raises(mod.AdapterError) as exc_rev_mll:
        mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120076", "commit": False}})
    assert exc_rev_mll.value.code == "AUDITOR_CHAIN_MISMATCH"
    ok_mll_cwm = mod.handle_request({"action": "audit", "caller": caller_mll, "arguments": {"qa_no": "QA26120075", "commit": False}})
    assert ok_mll_cwm["ok"] is True and ok_mll_cwm["auditor"] == "马凌良"
    ok_cwm_mll = mod.handle_request({"action": "audit", "caller": caller_cwm, "arguments": {"qa_no": "QA26120076", "commit": False}})
    assert ok_cwm_mll["ok"] is True and ok_cwm_mll["auditor"] == "蔡谓明"

    # P0-3: NUVO_QMS_QA_AUDITOR_MAP env override + invalid JSON fail-closed
    monkeypatch.setenv("NUVO_QMS_QA_AUDITOR_MAP", json.dumps({"蔡谓明": ["庄海燕", "马凌良"]}))
    ok_override = mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120075", "commit": False}})
    assert ok_override["ok"] is True
    monkeypatch.setenv("NUVO_QMS_QA_AUDITOR_MAP", "{not-json")
    with pytest.raises(mod.AdapterError) as exc_bad_cfg:
        mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120075", "commit": False}})
    assert exc_bad_cfg.value.code == "INVALID_CONFIG"
    monkeypatch.delenv("NUVO_QMS_QA_AUDITOR_MAP", raising=False)

    # P0-2 + P2: audit payload carries expected_txt_sha256/expected_record_name/expected_inspector,
    # warehoused=True status_hint warns clearly, and digest binds ALL summary fields & existing_txt_sha256
    dry_aud = mod.handle_request({"action": "audit", "caller": caller_zhy, "arguments": {"qa_no": "QA26120070", "commit": False}})
    assert "该单已入库，本次仅补签审不改入库字段" in dry_aud["status_hint"]
    aud_payload = captured[-1]["payload"]
    expected_sha = hashlib.sha256(txt_70.read_bytes()).hexdigest()
    assert aud_payload["expected_txt_sha256"] == expected_sha
    assert aud_payload["expected_record_name"] == "QA26120070-B100C (0FG)"
    assert aud_payload["expected_inspector"] == "王建"

    # Mutating product_name / order_qty / warehoused between dry-run & commit breaks audit digest
    db_rows["QA26120070"]["整机名称"] = "被篡改品名"
    with pytest.raises(mod.AdapterError) as exc_aud_toctou:
        mod.handle_request(
            {
                "action": "audit",
                "caller": caller_zhy,
                "arguments": {
                    "qa_no": "QA26120070",
                    "commit": True,
                    "preview_token": dry_aud["preview_token"],
                    "note": "庄海燕补签审确认",
                },
            }
        )
    assert exc_aud_toctou.value.code == "PREVIEW_MISMATCH"
    db_rows["QA26120070"]["整机名称"] = "定阻功放"

    # P1-1: render_audited_txt_lines refuses overwriting different auditor on line 165
    with pytest.raises(mod.AdapterError) as exc_txt_aud:
        mod.handle_request({"action": "audit", "caller": caller_cwm, "arguments": {"qa_no": "QA26120072", "commit": False}})
    assert exc_txt_aud.value.code == "TXT_ALREADY_AUDITED"

    # P1-1: render_updated_draft_txt_lines refuses 165-line file with auditor on line 165
    with pytest.raises(mod.AdapterError) as exc_upd_aud:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {"qa_no": "QA26120072", "updates": {"remark": "改备注"}, "commit": False},
            }
        )
    assert exc_upd_aud.value.code == "TXT_ALREADY_AUDITED"

    # P1-1: update_draft preserves workshop lines 162..163 AND preserves slot defect notes on item_overrides
    dry_ws = mod.handle_request(
        {
            "action": "update_draft",
            "caller": caller_wj,
            "arguments": {
                "qa_no": "QA26120071",
                "item_overrides": [{"slot": 1, "text": "1、外观：更新检验描述"}],
                "commit": False,
            },
        }
    )
    assert dry_ws["ok"] is True
    sent_ws_lines = captured[-1]["payload"]["txt_lines"]
    assert len(sent_ws_lines) == 165
    assert sent_ws_lines[20:24] == ["1、外观：更新检验描述", "1", "0", "槽位1原始缺陷备注"]
    assert sent_ws_lines[162:165] == ["车间同意返工", "车间主任A", ""]
    assert captured[-1]["payload"]["expected_txt_sha256"]
    assert captured[-1]["payload"]["expected_record_name"] == "QA26120071-B100C (0FG)"
    assert captured[-1]["payload"]["expected_inspector"] == "王建"

    # P1-1: no-op item_override (old_text == new_text) MUST NOT bypass NO_CHANGES
    with pytest.raises(mod.AdapterError) as exc_noop_ov:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {
                    "qa_no": "QA26120071",
                    "item_overrides": [{"slot": 1, "text": "1、外观：按标准检验"}],
                    "commit": False,
                },
            }
        )
    assert exc_noop_ov.value.code == "NO_CHANGES"

    # P1-2: legacy full-inspect draft with sample_qty=0, empty AQL, legacy text chars can edit remark cleanly
    dry_leg = mod.handle_request(
        {
            "action": "update_draft",
            "caller": caller_wj,
            "arguments": {"qa_no": "QA26120073", "updates": {"remark": "仅改备注不碰老字段"}, "commit": False},
        }
    )
    assert dry_leg["ok"] is True
    assert list(dry_leg["changes"].keys()) == ["remark"]
    assert dry_leg["after_fields"]["sample_qty"] == 0
    assert dry_leg["after_fields"]["sample_qty_minor"] == ""
    assert dry_leg["after_fields"]["aql_cr"] == ""
    assert dry_leg["after_fields"]["aql_maj"] == ""
    assert dry_leg["after_fields"]["aql_min"] == ""
    assert dry_leg["after_fields"]["order_no"] == "OLD'PO;01"

    # P1-2: legacy draft with empty inspect_date MUST fail loud instead of silently writing today
    with pytest.raises(mod.AdapterError) as exc_empty_date:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_wj,
                "arguments": {"qa_no": "QA26120077", "updates": {"remark": "补备注"}, "commit": False},
            }
        )
    assert exc_empty_date.value.code == "INVALID_RECORD_DATA"

    # P1-3: item_overrides rejects non-str match/text and line-break chars (\r/\n/\x85/\u2028/\u2029)
    with pytest.raises(mod.AdapterError) as exc_non_str_text:
        mod._parse_item_overrides([{"slot": 1, "text": 123}])
    assert exc_non_str_text.value.code == "INVALID_ARG"
    with pytest.raises(mod.AdapterError) as exc_non_str_match:
        mod._parse_item_overrides([{"match": 123, "text": "abc"}])
    assert exc_non_str_match.value.code == "INVALID_ARG"
    for bad_nl in ("line1\nline2", "line1\rline2", "line1\x85line2", "line1\u2028line2", "line1\u2029line2"):
        with pytest.raises(mod.AdapterError) as exc_nl:
            mod._sanitize_item_text(bad_nl)
        assert exc_nl.value.code == "INVALID_ARG"

    # P2: update_draft rejects top-level editor/inspector/auditor override args
    for op_key in ("editor", "inspector", "auditor"):
        with pytest.raises(mod.AdapterError) as exc_op:
            mod.handle_request(
                {
                    "action": "update_draft",
                    "caller": caller_wj,
                    "arguments": {"qa_no": "QA26120071", op_key: "庄海燕", "updates": {"remark": "x"}, "commit": False},
                }
            )
        assert exc_op.value.code == "OPERATOR_OVERRIDE_FORBIDDEN"

    # P1-4: example config files include new tools and NUVO_QMS_QA_AUDITORS
    repo_root = Path(mod.__file__).resolve().parents[2]
    perms_cfg = json.loads((repo_root / "config" / "permissions.example.json").read_text(encoding="utf-8"))
    qa_write_tools = perms_cfg["locks"]["qms_qa_write"]["tools"]
    assert "mcp__qms_qa__qms_qa_audit" in qa_write_tools
    assert "mcp__qms_qa__qms_qa_update_draft" in qa_write_tools
    gw_cfg = json.loads((repo_root / "config" / "tool-gateway.example.json").read_text(encoding="utf-8"))
    assert "NUVO_QMS_QA_AUDITORS" in gw_cfg["services"]["qms_qa"]["env"]


def test_qa_draft_aql4_official_priority_month_sync_and_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    # 1. Template resolution priority: exact official SKU > exact saved local > fuzzy fallback
    local_dir = tmp_path / "local"
    off_dir = tmp_path / "official"
    local_dir.mkdir()
    off_dir.mkdir()
    sku = "B100C"
    off_lines = _make_official_42_line_template(aql_maj="1.5", aql_min="4.0")
    local_lines = _make_standard_template_lines()
    fuzzy_lines = _make_standard_template_lines()
    (local_dir / f"{sku}.txt").write_bytes(mod.encode_qa_txt_bytes(local_lines))
    (off_dir / f"{sku}.txt").write_bytes(mod.encode_qa_txt_bytes(off_lines))
    (local_dir / f"{sku} extra.txt").write_bytes(mod.encode_qa_txt_bytes(fuzzy_lines))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(local_dir))
    monkeypatch.setenv("NUVO_QMS_OFFICIAL_TEMPLATE_DIR", str(off_dir))
    spec_for_tpl = mod.parse_draft_spec(
        {
            "order_no": "PO20261201",
            "product_name": "音箱",
            "model_spec": sku,
            "item_no": sku,
            "inspect_date": "2026-12-20",
            "order_qty": 100,
            "inspected_qty": 100,
            "sample_qty": 13,
            "pass_qty": 13,
            "defect_qty": 0,
            "result": "合格",
            "aql_cr": "0",
            "aql_maj": "1.5",
            "aql_min": "4.0",
        },
        "王建",
        strict_aql=True,
        _skip_aql_validation=True,
    )
    _tpl_name, matched_path, _tpl_lines, matched_src = mod._resolve_template_for_spec(spec_for_tpl)
    assert matched_src == "official_sku_template"
    assert matched_path == off_dir / f"{sku}.txt"

    # 2. run_powershell catches TimeoutExpired and raises QMS_EXEC_TIMEOUT
    def _timeout_run(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=1)

    monkeypatch.setattr(mod.subprocess, "run", _timeout_run)
    with pytest.raises(mod.AdapterError) as exc_to:
        mod.run_powershell(tmp_path / "fake.ps1", [], timeout_sec=1)
    assert exc_to.value.code == "QMS_EXEC_TIMEOUT"

    # 3. parse_draft_spec supports _skip_aql_validation first pass, then strict AQL 4.0 validation succeeds
    spec_init = mod.parse_draft_spec(
        {
            "order_no": "PO20261201",
            "product_name": "音箱",
            "model_spec": sku,
            "item_no": "B100C",
            "inspect_date": "2026-12-20",
            "order_qty": 100,
            "inspected_qty": 100,
            "sample_qty": 13,
            "pass_qty": 13,
            "defect_qty": 0,
            "result": "合格",
            "aql_cr": "0",
            "aql_maj": "1.5",
            "aql_min": "4.0",
        },
        "王建",
        strict_aql=True,
        _skip_aql_validation=True,
    )
    assert spec_init.aql_min == "4.0"
    spec_strict = mod.parse_draft_spec(
        {
            "order_no": "PO20261201",
            "product_name": "音箱",
            "model_spec": sku,
            "item_no": "B100C",
            "inspect_date": "2026-12-20",
            "order_qty": 100,
            "inspected_qty": 100,
            "sample_qty": 13,
            "pass_qty": 13,
            "defect_qty": 0,
            "result": "合格",
            "aql_cr": "0",
            "aql_maj": "1.5",
            "aql_min": "4.0",
        },
        "王建",
        template_aql=("0", "1.5", "4.0"),
        strict_aql=True,
    )
    assert spec_strict.aql_min == "4.0"


def test_item_overrides_per_item_defects_and_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """BUG-20261228-133513-a2fe: draft & update_draft write per-item maj/min/note ('缺陷说明')."""
    txt_dir = tmp_path / "qa-records"
    txt_dir.mkdir()
    tpl_dir = tmp_path / "qa-templates"
    tpl_dir.mkdir()
    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(txt_dir))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(tpl_dir))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-defect-override-secret")
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / "used.json"))

    # Standard 35-slot template with slot 2 = 木箱包装, slot 7 = 3-line slot, slot 15 = min N/A, slot 16 = maj+min N/A
    base_lines, _ = mod.build_template_lines_from_items(
        [
            {"slot": 1, "text": "1、外观检查", "maj_na": False, "min_na": False},
            {"slot": 2, "text": "2、木箱包装：检查木箱完整无破损", "maj_na": False, "min_na": False},
            {"slot": 7, "text": "7、铭牌标签", "maj_na": False, "min_na": False},
            {"slot": 15, "text": "15、▲抗电强度", "maj_na": False, "min_na": True},
            {"slot": 16, "text": "16、▲接地电阻", "maj_na": True, "min_na": True},
        ],
        inspector="庄海燕",
    )
    base_lines[1] = "B50C (0FF)"
    base_lines[10:13] = ["0", "1.0", "4.0"]
    tpl_file = tpl_dir / "B50C-test.txt"
    tpl_file.write_bytes(mod.encode_qa_txt_bytes(base_lines))
    (tpl_dir / "B50C-test.meta.json").write_text(
        json.dumps({"template_name": "B50C-test", "model_spec": "B50C (0FF)", "item_no": "02KB50C001AQ"}, ensure_ascii=False),
        encoding="utf-8",
    )

    caller_zhy = {"principal": "ZHY", "contact_id": "dws:076151525524150210", "accounts": {"qms": "zhy"}}
    captured: list[dict[str, Any]] = []

    def _fake_exec(mode: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        captured.append({"mode": mode, "payload": payload, "commit": commit, "note": note})
        if mode == "lookup":
            return {
                "ok": True,
                "rows": [
                    {
                        "序号": 999,
                        "检验编号": "QA26120126",
                        "订单号": "PO002913892-MA",
                        "整机名称": "B50C(120V)",
                        "型号规格": "B50C (0FF)",
                        "物料编码": "02KB50C001AQ",
                        "周期码": "∕",
                        "销往国": "美国",
                        "工作电压": "120V",
                        "检验日期": "2026-12-28",
                        "订单数": 100,
                        "送检数": 20,
                        "抽样数": 13,
                        "抽样数轻": "13",
                        "合格数": 9,
                        "不合格数": 4,
                        "检验结果": "不合格",
                        "不合格原因": "外观不良木箱不良",
                        "备注": "∕",
                        "检验员": "庄海燕",
                        "检验记录": "QA26120126-B50C (0FF)",
                        "月份": 2612,
                        "cr": "0",
                        "maj": "1.0",
                        "min": "4.0",
                        "致命缺陷": "0",
                        "重缺陷": "0",
                        "轻缺陷": "1",
                        "CR不合格": 0,
                        "Maj不合格": 0,
                        "Min不合格": 4,
                        "审核": False,
                        "已入库": False,
                        "抽检": True,
                        "全检": False,
                        "电性能": True,
                        "附件": True,
                        "包装": True,
                        "批退返工": False,
                        "批退复检": False,
                        "整机批退批": 1,
                        "附件批退批": 0,
                        "包装批退批": 0,
                    }
                ],
            }
        return {
            "ok": True,
            "qa_no": payload.get("qa_no") or "QA26120127",
            "seq_no": 127,
            "record_name": payload.get("record_name") or "QA26120127-B50C (0FF)",
            "txt_bytes": 1234,
        }

    monkeypatch.setattr(mod, "invoke_qms_exec", _fake_exec)

    # 1. draft: defect count & note survive _reset_middle_item_results, header match = no warnings
    draft_res = mod.handle_request(
        {
            "action": "draft",
            "caller": caller_zhy,
            "arguments": {
                "order_no": "PO002913892-MA",
                "product_name": "B50C(120V)",
                "model_spec": "B50C (0FF)",
                "item_no": "02KB50C001AQ",
                "inspect_date": "2026-12-28",
                "order_qty": 100,
                "inspected_qty": 20,
                "sample_qty": 13,
                "defect_qty": 4,
                "min_defects": 4,
                "result": "不合格",
                "defect_reason": "外观不良木箱不良",
                "item_overrides": [{"match": "木箱", "min_defects": 4, "note": "木箱不良"}],
                "commit": False,
            },
        }
    )
    assert draft_res["ok"] is True
    assert "warnings" not in draft_res
    slot2_idx = [s[1] for s in mod.QA_TXT_SLOTS if s[0] == 2][0]
    sent_draft_lines = captured[-1]["payload"]["txt_lines"]
    assert sent_draft_lines[slot2_idx : slot2_idx + 4] == [
        "2、木箱包装：检查木箱完整无破损",
        "0",
        "4",
        "木箱不良",
    ]
    assert draft_res["summary"]["override_changes"] == [
        {
            "slot": 2,
            "text": "2、木箱包装：检查木箱完整无破损",
            "min_before": "0",
            "min_after": "4",
            "note_before": "",
            "note_after": "木箱不良",
        }
    ]
    # Tampering min_defects invalidates preview_token
    draft_tok = draft_res["preview_token"]
    with pytest.raises(mod.AdapterError) as exc_tamper:
        mod.handle_request(
            {
                "action": "draft",
                "caller": caller_zhy,
                "arguments": {
                    "order_no": "PO002913892-MA",
                    "product_name": "B50C(120V)",
                    "model_spec": "B50C (0FF)",
                    "item_no": "02KB50C001AQ",
                    "inspect_date": "2026-12-28",
                    "order_qty": 100,
                    "inspected_qty": 20,
                    "sample_qty": 13,
                    "defect_qty": 4,
                    "min_defects": 4,
                    "result": "不合格",
                    "defect_reason": "外观不良木箱不良",
                    "item_overrides": [{"match": "木箱", "min_defects": 3, "note": "木箱不良"}],
                    "commit": True,
                    "preview_token": draft_tok,
                    "note": "确认提交",
                },
            }
        )
    assert exc_tamper.value.code == "PREVIEW_MISMATCH"

    # 2. draft with mismatched slot sum vs header produces non-blocking warnings
    draft_warn = mod.handle_request(
        {
            "action": "draft",
            "caller": caller_zhy,
            "arguments": {
                "order_no": "PO002913892-MA",
                "product_name": "B50C(120V)",
                "model_spec": "B50C (0FF)",
                "item_no": "02KB50C001AQ",
                "inspect_date": "2026-12-28",
                "order_qty": 100,
                "inspected_qty": 20,
                "sample_qty": 13,
                "defect_qty": 4,
                "min_defects": 4,
                "result": "不合格",
                "item_overrides": [{"slot": 2, "min_defects": 2, "note": "木箱破损2个"}],
                "commit": False,
            },
        }
    )
    assert draft_warn["ok"] is True
    assert draft_warn.get("warnings")

    # 3. update_draft: defect-only override keeps text, and repeating same values triggers NO_CHANGES
    rec_lines = list(base_lines)
    rec_lines[0] = "QA26120126"
    rec_lines[157:162] = ["0", "0", "4", "∕", "庄海燕"]
    (txt_dir / "QA26120126-B50C (0FF).txt").write_bytes(mod.encode_qa_txt_bytes(rec_lines))

    upd_dry = mod.handle_request(
        {
            "action": "update_draft",
            "caller": caller_zhy,
            "arguments": {
                "qa_no": "QA26120126",
                "item_overrides": [{"match": "木箱", "min_defects": 4, "note": "木箱不良"}],
                "commit": False,
            },
        }
    )
    assert upd_dry["ok"] is True
    assert upd_dry["changes"] == {}
    assert upd_dry["override_changes"] == [
        {
            "slot": 2,
            "text": "2、木箱包装：检查木箱完整无破损",
            "min_before": "0",
            "min_after": "4",
            "note_before": "",
            "note_after": "木箱不良",
        }
    ]
    assert captured[-1]["payload"]["txt_lines"][slot2_idx : slot2_idx + 4] == [
        "2、木箱包装：检查木箱完整无破损",
        "0",
        "4",
        "木箱不良",
    ]
    # Write updated txt to simulate post-commit state, then repeat same override -> NO_CHANGES
    (txt_dir / "QA26120126-B50C (0FF).txt").write_bytes(
        mod.encode_qa_txt_bytes(captured[-1]["payload"]["txt_lines"])
    )
    with pytest.raises(mod.AdapterError) as exc_nc:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_zhy,
                "arguments": {
                    "qa_no": "QA26120126",
                    "item_overrides": [{"match": "木箱", "min_defects": 4, "note": "木箱不良"}],
                    "commit": False,
                },
            }
        )
    assert exc_nc.value.code == "NO_CHANGES"

    # 4. Negative guards
    # 4a. 3-line slot (#7) rejects min_defects
    with pytest.raises(mod.AdapterError) as exc_3line:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_zhy,
                "arguments": {
                    "qa_no": "QA26120126",
                    "item_overrides": [{"slot": 7, "min_defects": 1}],
                    "commit": False,
                },
            }
        )
    assert exc_3line.value.code == "INVALID_ARG"

    # 4b. N/A ('—') cell rejects defect count > 0, preserves '—' for 0
    with pytest.raises(mod.AdapterError) as exc_na_min:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_zhy,
                "arguments": {
                    "qa_no": "QA26120126",
                    "item_overrides": [{"slot": 15, "min_defects": 1}],
                    "commit": False,
                },
            }
        )
    assert exc_na_min.value.code == "INVALID_ARG"
    with pytest.raises(mod.AdapterError) as exc_na_maj:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_zhy,
                "arguments": {
                    "qa_no": "QA26120126",
                    "item_overrides": [{"slot": 16, "maj_defects": 1}],
                    "commit": False,
                },
            }
        )
    assert exc_na_maj.value.code == "INVALID_ARG"

    # 4c. Empty slot rejects defects/note without text
    with pytest.raises(mod.AdapterError) as exc_empty_slot:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_zhy,
                "arguments": {
                    "qa_no": "QA26120126",
                    "item_overrides": [{"slot": 3, "note": "不应写入空槽位"}],
                    "commit": False,
                },
            }
        )
    assert exc_empty_slot.value.code == "INVALID_ARG"

    # 4d. Clearing slot text with defect counts or note rejected
    with pytest.raises(mod.AdapterError) as exc_clear:
        mod._parse_item_overrides([{"slot": 2, "text": "", "note": "bad"}], allow_defects=True)
    assert exc_clear.value.code == "INVALID_ARG"

    # 4e. Unknown key rejected
    with pytest.raises(mod.AdapterError) as exc_unk:
        mod._parse_item_overrides([{"slot": 2, "foo": 1}], allow_defects=True)
    assert exc_unk.value.code == "INVALID_ARG"

    # 4f. import_template rejects defect fields
    with pytest.raises(mod.AdapterError) as exc_tpl:
        mod._parse_item_overrides([{"slot": 2, "min_defects": 1, "note": "bad"}], allow_defects=False)
    assert exc_tpl.value.code == "INVALID_ARG"

    # 4g. note rejects line breaks and bool ints rejected
    with pytest.raises(mod.AdapterError) as exc_nl:
        mod._parse_item_overrides([{"slot": 2, "note": "line1\nline2"}], allow_defects=True)
    assert exc_nl.value.code == "INVALID_ARG"
    with pytest.raises(mod.AdapterError) as exc_bool:
        mod._parse_item_overrides([{"slot": 2, "min_defects": True}], allow_defects=True)
    assert exc_bool.value.code == "INVALID_ARG"

    # 4h. P1-1: import_template rejects None defect keys; allow_defects=True rejects explicit None
    with pytest.raises(mod.AdapterError) as exc_tpl_null:
        mod._parse_item_overrides([{"slot": 2, "text": "2、外观", "min_defects": None}], allow_defects=False)
    assert exc_tpl_null.value.code == "INVALID_ARG"
    with pytest.raises(mod.AdapterError) as exc_null_maj:
        mod._parse_item_overrides([{"slot": 2, "note": "ok", "maj_defects": None}], allow_defects=True)
    assert exc_null_maj.value.code == "INVALID_ARG"
    with pytest.raises(mod.AdapterError) as exc_null_note:
        mod._parse_item_overrides([{"slot": 2, "min_defects": 1, "note": None}], allow_defects=True)
    assert exc_null_note.value.code == "INVALID_ARG"
    with pytest.raises(mod.AdapterError) as exc_tpl_e2e:
        mod.handle_request(
            {
                "action": "import_template",
                "caller": caller_zhy,
                "arguments": {
                    "template_name": "B50C-bad",
                    "base_template": "B50C-test",
                    "item_overrides": [{"slot": 2, "text": "2、木箱", "min_defects": 1}],
                    "commit": False,
                },
            }
        )
    assert exc_tpl_e2e.value.code == "INVALID_ARG"

    # 4i. P2-3: clearing text with zero/empty defect fields gives clearing error, not empty-slot error
    with pytest.raises(mod.AdapterError) as exc_clear_zero:
        mod._parse_item_overrides([{"slot": 2, "text": "", "maj_defects": 0, "note": ""}], allow_defects=True)
    assert exc_clear_zero.value.code == "INVALID_ARG"
    assert "clearing slot text" in exc_clear_zero.value.message

    # 4j. P2-4: duplicate slot across slot + match rejected
    with pytest.raises(mod.AdapterError) as exc_dup:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_zhy,
                "arguments": {
                    "qa_no": "QA26120126",
                    "item_overrides": [
                        {"slot": 2, "min_defects": 4},
                        {"match": "木箱", "note": "重复命中"},
                    ],
                    "commit": False,
                },
            }
        )
    assert exc_dup.value.code == "INVALID_ARG"
    assert "more than once" in exc_dup.value.message

    # 5. P2-7: N/A cell preserves '—' when passed 0; maj_defects + 3-line slot #7 note + clear non-empty note ""
    slot7_idx = [s[1] for s in mod.QA_TXT_SLOTS if s[0] == 7][0]
    slot8_idx = [s[1] for s in mod.QA_TXT_SLOTS if s[0] == 8][0]
    slot15_idx = [s[1] for s in mod.QA_TXT_SLOTS if s[0] == 15][0]
    slot16_idx = [s[1] for s in mod.QA_TXT_SLOTS if s[0] == 16][0]
    with_note_lines = list(rec_lines)
    with_note_lines[slot2_idx + 3] = "木箱不良"
    na_lines, na_changes = mod.apply_item_overrides(
        with_note_lines,
        mod._parse_item_overrides(
            [
                {"slot": 15, "min_defects": 0},
                {"slot": 16, "maj_defects": 0},
                {"slot": 7, "maj_defects": 2, "note": "铭牌模糊"},
                {"slot": 2, "note": ""},
            ],
            allow_defects=True,
        ),
        preserve_defect_notes=True,
    )
    assert na_lines[slot15_idx + 2] == "—"
    assert na_lines[slot16_idx + 1] == "—"
    assert na_lines[slot7_idx : slot7_idx + 3] == ["7、铭牌标签", "2", "铭牌模糊"]
    assert na_lines[slot8_idx] == rec_lines[slot8_idx]
    assert na_lines[slot2_idx + 3] == ""
    assert any(c.get("slot") == 2 and c.get("note_before") == "木箱不良" and c.get("note_after") == "" for c in na_changes)

    # 6. P1-2: draft note-only override still warns when header min_defects=4 vs slot sum=0
    draft_note_only = mod.handle_request(
        {
            "action": "draft",
            "caller": caller_zhy,
            "arguments": {
                "order_no": "PO002913892-MA",
                "product_name": "B50C(120V)",
                "model_spec": "B50C (0FF)",
                "item_no": "02KB50C001AQ",
                "inspect_date": "2026-12-28",
                "order_qty": 100,
                "inspected_qty": 20,
                "sample_qty": 13,
                "defect_qty": 4,
                "min_defects": 4,
                "result": "不合格",
                "item_overrides": [{"match": "木箱", "note": "木箱不良"}],
                "commit": False,
            },
        }
    )
    assert draft_note_only["ok"] is True
    assert draft_note_only.get("warnings")

    # 7. P1-2 + P2-7: update_draft header change warns, and preview_token tampering rejects commit
    upd_hdr_warn = mod.handle_request(
        {
            "action": "update_draft",
            "caller": caller_zhy,
            "arguments": {
                "qa_no": "QA26120126",
                "updates": {"min_defects": 5},
                "commit": False,
            },
        }
    )
    assert upd_hdr_warn["ok"] is True
    assert upd_hdr_warn.get("warnings")
    with pytest.raises(mod.AdapterError) as exc_upd_tamper:
        mod.handle_request(
            {
                "action": "update_draft",
                "caller": caller_zhy,
                "arguments": {
                    "qa_no": "QA26120126",
                    "updates": {"min_defects": 6},
                    "commit": True,
                    "preview_token": upd_hdr_warn["preview_token"],
                    "note": "确认修改",
                },
            }
        )
    assert exc_upd_tamper.value.code == "PREVIEW_MISMATCH"

    # 8. P2-6 & P2-7: dirty historical template is reset by draft when only text is overridden; non-ASCII digit ignored
    dirty_tpl = list(base_lines)
    dirty_tpl[slot2_idx + 1 : slot2_idx + 4] = ["3", "²", "旧单遗留备注"]
    (tpl_dir / "B50C-test.txt").write_bytes(mod.encode_qa_txt_bytes(dirty_tpl))
    draft_clean = mod.handle_request(
        {
            "action": "draft",
            "caller": caller_zhy,
            "arguments": {
                "order_no": "PO002913892-MA",
                "product_name": "B50C(120V)",
                "model_spec": "B50C (0FF)",
                "item_no": "02KB50C001AQ",
                "inspect_date": "2026-12-28",
                "order_qty": 100,
                "inspected_qty": 20,
                "sample_qty": 13,
                "defect_qty": 0,
                "result": "合格",
                "item_overrides": [{"slot": 2, "text": "2、木箱包装（新版）"}],
                "commit": False,
            },
        }
    )
    assert draft_clean["ok"] is True
    assert captured[-1]["payload"]["txt_lines"][slot2_idx : slot2_idx + 4] == [
        "2、木箱包装（新版）",
        "0",
        "0",
        "",
    ]
    assert mod._slot_defect_mismatch_warnings(dirty_tpl, 0, 0) == [
        "逐项重缺陷合计（3）与表头重缺陷总数（0）不一致，请确认是否漏填或需分批修改。"
    ]


def test_caller_lane_inbox_import_path_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "configured_allowed"
    allowed.mkdir()
    lane_dir = tmp_path / "lanes" / "dm" / "user_a"
    lane_inbox_msg = lane_dir / "inbox" / "msg1"
    lane_sessions = lane_dir / "sessions"
    other_inbox = tmp_path / "lanes" / "dm" / "user_b" / "inbox" / "msg1"
    outside = tmp_path / "outside"
    for d in (lane_inbox_msg, lane_sessions, other_inbox, outside):
        d.mkdir(parents=True)

    monkeypatch.setenv("NUVO_QMS_ALLOWED_IMPORT_DIRS", str(allowed))
    caller = {"principal": "ZHY", "contact_id": "dws:076151525524150210", "accounts": {"qms": "zhy"}, "lane_dir": str(lane_dir)}

    cfg_file = allowed / "cfg.txt"
    cfg_file.write_text("ok", encoding="utf-8")
    staged_file = lane_inbox_msg / "qa.xlsx"
    staged_file.write_bytes(b"fake")
    sibling_file = other_inbox / "other.xlsx"
    sibling_file.write_bytes(b"fake")
    session_file = lane_sessions / "sess.txt"
    session_file.write_text("secret", encoding="utf-8")
    outside_file = outside / "secret.xlsx"
    outside_file.write_bytes(b"secret")

    # Positive: configured dir and caller's own <lane_dir>/inbox/msg1/... both allowed
    assert mod._resolve_allowed_import_path(str(cfg_file), caller=caller) == cfg_file.resolve()
    assert mod._resolve_allowed_import_path(str(staged_file), caller=caller) == staged_file.resolve()
    # Backward compat: omitting caller still rejects lane inbox while keeping configured dir
    assert mod._resolve_allowed_import_path(str(cfg_file)) == cfg_file.resolve()
    with pytest.raises(mod.AdapterError) as exc_nocaller:
        mod._resolve_allowed_import_path(str(staged_file))
    assert exc_nocaller.value.code == "SOURCE_FILE_FORBIDDEN"

    # Negative: sibling lane, sessions, traversal, escaping symlink, internal symlink
    escape_link = lane_inbox_msg / "escape.xlsx"
    escape_link.symlink_to(outside_file)
    internal_link = lane_inbox_msg / "alias.xlsx"
    internal_link.symlink_to(staged_file)
    for bad in (
        str(sibling_file),
        str(session_file),
        str(outside_file),
        f"{lane_inbox_msg}/../../sessions/sess.txt",
        f"{lane_inbox_msg}/../../../user_b/inbox/msg1/other.xlsx",
        f"{lane_inbox_msg}/../msg1/qa.xlsx",
        str(escape_link),
        str(internal_link),
    ):
        with pytest.raises(mod.AdapterError) as exc:
            mod._resolve_allowed_import_path(bad, caller=caller)
        assert exc.value.code == "SOURCE_FILE_FORBIDDEN", f"Expected block for {bad!r}"

    # Symlinked <lane_dir>/inbox MUST be blocked
    sym_lane = tmp_path / "lanes" / "dm" / "user_sym"
    sym_lane.mkdir(parents=True)
    (sym_lane / "inbox").symlink_to(outside)
    with pytest.raises(mod.AdapterError) as exc_sym_inbox:
        mod._resolve_allowed_import_path(str(sym_lane / "inbox" / "secret.xlsx"), caller={"lane_dir": str(sym_lane)})
    assert exc_sym_inbox.value.code == "SOURCE_FILE_FORBIDDEN"

    # Invalid lane_dir values (relative, root, '..', extended prefix) are ignored
    for bad_lane in ("relative/lane", "/", r"C:\\", r"D:/a/../b", r"\\?\D:\lane", r"\\server\share\lane"):
        assert mod._caller_lane_inbox_dir({"lane_dir": bad_lane}) is None
    assert mod._caller_lane_inbox_dir({"lane_dir": r"D:\state\lanes\dm\user_a"}) is not None
