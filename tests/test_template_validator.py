"""Unit & integration tests for deterministic QMS template and inspection validators."""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import pytest

from adapters.qms import qms_patrol_write, qms_qa_draft
from adapters.qms._template_validator import (
    OLE2_MAGIC,
    OLE2_MIN_BYTES,
    TemplateValidationError,
    validate_inspection_invariants,
    validate_positional_text_roundtrip,
    validate_qms_attachment_file,
)
from adapters.qms.qms_qa_draft import AdapterError


def _write_valid_ooxml_zip(path: Path, *, include_content_types: bool = True) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if include_content_types:
            zf.writestr(
                "[Content_Types].xml",
                '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
            )
        zf.writestr("xl/workbook.xml", "<workbook/>")


def _make_qa_162_lines() -> list[str]:
    header = [
        "QA26120058",
        "PA50(0N7)",
        "230V",
        "德国",
        "P00956838",
        "100",
        "2612",
        "2026-12-12",
        "100",
        "13",
        "0",
        "1.0",
        "2.5",
        "02KPA50001",
        "■抽检  □全检",
        "■电性能■包装■附件",
        "0",
        "0",
        "1",
        "合格",
    ]
    middle: list[str] = []
    for slot_idx in range(35):
        stride = 3 if slot_idx in (7, 21, 34) else 4
        if slot_idx == 0:
            middle.extend(["1、外观检查", "0", "0", ""] if stride == 4 else ["1、外观检查", "0", ""])
        else:
            middle.extend([""] * stride)
    footer = ["0", "0", "0", "∕", "王建"]
    out = header + middle + footer
    assert len(out) == 162
    return out


# ── 1. Inspection invariants ────────────────────────────────────────────────


def test_inspection_invariants_reject_contradictory_fail_with_zero_defects() -> None:
    """Blocks the 12-15 IQC bug: result='不合格' with pass=126 / fail=0."""
    with pytest.raises(TemplateValidationError) as exc_info:
        validate_inspection_invariants(
            result="不合格",
            sample_qty=126,
            pass_qty=126,
            fail_qty=0,
            disposition="退货",
            require_disposition_on_fail=True,
            explicit_disposition=True,
        )
    assert exc_info.value.code == "CONTRADICTORY_INSPECTION_RESULT"


def test_inspection_invariants_reject_fail_with_none_fail_qty_and_zero_extra_defects() -> None:
    """Blocks fail_qty=None + extra_defect_counts=(0, 0, 0) contradiction on reject."""
    with pytest.raises(TemplateValidationError) as exc_info:
        validate_inspection_invariants(
            result="不合格",
            fail_qty=None,
            extra_defect_counts=(0, 0, 0),
        )
    assert exc_info.value.code == "CONTRADICTORY_INSPECTION_RESULT"


def test_inspection_invariants_reject_silent_disposition_default() -> None:
    """Blocks silently defaulting disposition (e.g. '回用') when result is fail."""
    with pytest.raises(TemplateValidationError) as exc_info:
        validate_inspection_invariants(
            result="不合格",
            sample_qty=126,
            pass_qty=106,
            fail_qty=20,
            disposition="回用",
            require_disposition_on_fail=True,
            explicit_disposition=False,
        )
    assert exc_info.value.code == "SILENT_DISPOSITION_DEFAULT"

    with pytest.raises(TemplateValidationError) as exc_missing:
        validate_inspection_invariants(
            result="不合格",
            sample_qty=126,
            pass_qty=106,
            fail_qty=20,
            disposition="",
            require_disposition_on_fail=True,
            explicit_disposition=True,
        )
    assert exc_missing.value.code == "MISSING_DISPOSITION"


def test_inspection_invariants_pass_fail_sum_and_pass_with_defects_guard() -> None:
    # pass + fail != sample rejected
    with pytest.raises(TemplateValidationError) as exc_sum:
        validate_inspection_invariants(
            result="不合格",
            sample_qty=146,
            pass_qty=126,
            fail_qty=146,  # real dbo.综合评定记录 bug: 126 + 146 = 272 != 146
            disposition="退货",
            require_disposition_on_fail=True,
            explicit_disposition=True,
        )
    assert exc_sum.value.code == "INSPECTION_QTY_INVARIANT"

    # pass with fail_qty > 0 without override note rejected
    with pytest.raises(TemplateValidationError) as exc_pass_ng:
        validate_inspection_invariants(
            result="合格",
            sample_qty=50,
            pass_qty=49,
            fail_qty=1,
        )
    assert exc_pass_ng.value.code == "CONTRADICTORY_INSPECTION_RESULT"

    # P0-1: pass with fail_qty=0 but extra_defect_counts=(5, 3, 2) rejected!
    with pytest.raises(TemplateValidationError) as exc_pass_extra:
        validate_inspection_invariants(
            result="合格",
            sample_qty=50,
            pass_qty=50,
            fail_qty=0,
            extra_defect_counts=(5, 3, 2),
        )
    assert exc_pass_extra.value.code == "CONTRADICTORY_INSPECTION_RESULT"

    # pass with fail_qty > 0 WITH explicit AQL Ac>=1 override note allowed
    validate_inspection_invariants(
        result="合格",
        sample_qty=50,
        pass_qty=49,
        fail_qty=1,
        extra_defect_counts=(0, 0, 1),
        allow_fail_on_pass_note="AQL 2.5 Ac=1 允收",
    )

    # valid reject with explicit disposition allowed
    validate_inspection_invariants(
        result="不合格",
        sample_qty=126,
        pass_qty=106,
        fail_qty=20,
        disposition="退货",
        require_disposition_on_fail=True,
        explicit_disposition=True,
    )

    # negative or bool quantities rejected
    for bad in (-1, True, 1.5):
        with pytest.raises(TemplateValidationError) as exc_qty:
            validate_inspection_invariants(result="合格", sample_qty=bad)  # type: ignore[arg-type]
        assert exc_qty.value.code == "INVALID_INSPECTION_QTY"


# ── 2. Positional text round-trip ───────────────────────────────────────────


def test_positional_roundtrip_exact_155_iqc_layout_and_drift_detection() -> None:
    """Mirrors the 12-11 IQC 155-line template vs 147-line corruption incident."""
    lines = [""] * 155
    lines[0] = "261215011.2"
    lines[1] = "测试供应商"
    lines[2] = "01020304"
    lines[4] = "126"
    lines[152] = "     合格   √不合格"
    lines[153] = "沈曙光"
    lines[154] = "测试不良说明"

    rendered = ("\r\n".join(lines) + "\r\n").encode("gbk")
    parsed = validate_positional_text_roundtrip(
        rendered,
        expected_lines=155,
        expected_fields={
            1: "261215011.2",
            3: "01020304",
            5: "126",
            153: "     合格   √不合格",
            154: "沈曙光",
            155: "测试不良说明",
        },
        line_ending="\r\n",
        encoding="gbk",
        source_lines=lines,
    )
    assert len(parsed) == 155
    assert parsed[152] == "     合格   √不合格"

    # 147-line truncation must fail closed
    truncated = ("\r\n".join(lines[:147]) + "\r\n").encode("gbk")
    with pytest.raises(TemplateValidationError) as exc_len:
        validate_positional_text_roundtrip(
            truncated,
            expected_lines=155,
            expected_fields={1: "261215011.2"},
            encoding="gbk",
        )
    assert exc_len.value.code == "POSITIONAL_LINE_COUNT_MISMATCH"

    # Stray blank line shifting line 153 -> 154 must fail closed
    shifted_lines = [""] + lines[:-1]
    shifted = ("\r\n".join(shifted_lines) + "\r\n").encode("gbk")
    with pytest.raises(TemplateValidationError) as exc_shift:
        validate_positional_text_roundtrip(
            shifted,
            expected_lines=155,
            expected_fields={1: "261215011.2", 153: "     合格   √不合格"},
            encoding="gbk",
        )
    assert exc_shift.value.code == "POSITIONAL_FIELD_MISMATCH"
    assert exc_shift.value.details["line"] == 1


def test_positional_roundtrip_forbids_embedded_newlines_controls_missing_crlf_and_bad_types() -> None:
    # Embedded LF inside source_lines
    bad_lines = ["QA26120061", "PA50\nINJECTED", "合格"]
    with pytest.raises(TemplateValidationError) as exc_nl:
        validate_positional_text_roundtrip(
            "\r\n".join(bad_lines) + "\r\n",
            expected_lines=3,
            expected_fields={1: "QA26120061"},
            source_lines=bad_lines,
        )
    assert exc_nl.value.code == "EMBEDDED_NEWLINE_FORBIDDEN"

    # P1-1: control line separators (\x0b, \x0c, \x1c, \x1d, \x1e) split by splitlines() must be blocked
    for ctl in ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e"):
        with pytest.raises(TemplateValidationError) as exc_ctl:
            validate_positional_text_roundtrip(
                f"QA26120061\r\nPA50{ctl}X\r\n合格\r\n",
                expected_lines=3,
                expected_fields={1: "QA26120061"},
            )
        assert exc_ctl.value.code == "EMBEDDED_NEWLINE_FORBIDDEN"

    # P1-1: missing trailing CRLF must fail closed by default
    with pytest.raises(TemplateValidationError) as exc_eof:
        validate_positional_text_roundtrip(
            "a\r\nb",
            expected_lines=2,
            expected_fields={1: "a", 2: "b"},
            line_ending="\r\n",
        )
    assert exc_eof.value.code == "MISSING_TRAILING_NEWLINE"

    # P1-1: bare LF inside CRLF buffer
    with pytest.raises(TemplateValidationError) as exc_bare:
        validate_positional_text_roundtrip(
            "a\nb\r\n",
            expected_lines=2,
            expected_fields={1: "a"},
            line_ending="\r\n",
        )
    assert exc_bare.value.code == "EMBEDDED_NEWLINE_FORBIDDEN"

    # P1-1: bool/float expected_lines and bad rendered_text type
    for bad_expected in (True, 2.5, 0, -1):
        with pytest.raises(TemplateValidationError) as exc_exp:
            validate_positional_text_roundtrip(
                "a\r\n",
                expected_lines=bad_expected,  # type: ignore[arg-type]
                expected_fields={},
            )
        assert exc_exp.value.code == "INVALID_EXPECTED_LINES"

    with pytest.raises(TemplateValidationError) as exc_type:
        validate_positional_text_roundtrip(
            12345,  # type: ignore[arg-type]
            expected_lines=1,
            expected_fields={},
        )
    assert exc_type.value.code == "INVALID_RENDERED_TEXT_TYPE"

    # P1-1: invalid encoding raises TemplateValidationError (not raw LookupError)
    with pytest.raises(TemplateValidationError) as exc_codec:
        validate_positional_text_roundtrip(
            "a\r\n",
            expected_lines=1,
            expected_fields={},
            encoding="nonexistent-codec-xyz",
        )
    assert exc_codec.value.code == "INVALID_ENCODING"

    # P1-1: source_lines length or content mismatch
    with pytest.raises(TemplateValidationError) as exc_src_len:
        validate_positional_text_roundtrip(
            "a\r\nb\r\n",
            expected_lines=2,
            expected_fields={},
            source_lines=["a"],
        )
    assert exc_src_len.value.code == "POSITIONAL_LINE_COUNT_MISMATCH"

    with pytest.raises(TemplateValidationError) as exc_src_diff:
        validate_positional_text_roundtrip(
            "a\r\nb\r\n",
            expected_lines=2,
            expected_fields={},
            source_lines=["a", "c"],
        )
    assert exc_src_diff.value.code == "POSITIONAL_ROUNDTRIP_MISMATCH"

    # Non-GBK character (emoji) must fail strict GBK round-trip
    with pytest.raises(TemplateValidationError) as exc_enc:
        validate_positional_text_roundtrip(
            "OK\r\n😀\r\n",
            expected_lines=2,
            expected_fields={1: "OK"},
            encoding="gbk",
        )
    assert exc_enc.value.code == "POSITIONAL_ENCODING_ERROR"


# ── 3. Attachment file magic-bytes & structural integrity validation ────────


def test_attachment_validator_ole2_ooxml_zip_and_text(tmp_path: Path) -> None:
    # Missing file
    with pytest.raises(TemplateValidationError) as exc_missing:
        validate_qms_attachment_file(tmp_path / "nope.xls", allowed_exts=(".xls",))
    assert exc_missing.value.code == "ATTACHMENT_NOT_FOUND"

    # Bool / float min_bytes rejected
    for bad_min in (True, 1.5, 0):
        with pytest.raises(TemplateValidationError) as exc_min:
            validate_qms_attachment_file(tmp_path / "a.txt", allowed_exts=(".txt",), min_bytes=bad_min)  # type: ignore[arg-type]
        assert exc_min.value.code == "INVALID_MIN_BYTES"

    # 0-byte empty file
    empty_xls = tmp_path / "empty.xls"
    empty_xls.write_bytes(b"")
    with pytest.raises(TemplateValidationError) as exc_empty:
        validate_qms_attachment_file(empty_xls, allowed_exts=(".xls",))
    assert exc_empty.value.code == "ATTACHMENT_EMPTY_OR_TRUNCATED"

    # P0-3: 8-byte truncated OLE2 rejected (< 512 bytes)
    short_xls = tmp_path / "short.xls"
    short_xls.write_bytes(OLE2_MAGIC)
    with pytest.raises(TemplateValidationError) as exc_short_ole:
        validate_qms_attachment_file(short_xls, allowed_exts=(".xls",))
    assert exc_short_ole.value.code == "ATTACHMENT_EMPTY_OR_TRUNCATED"

    # Valid >=512-byte OLE2 .xls passes
    good_xls = tmp_path / "good.xls"
    good_xls.write_bytes(OLE2_MAGIC + b"\x00" * (OLE2_MIN_BYTES - len(OLE2_MAGIC)))
    meta_xls = validate_qms_attachment_file(good_xls, allowed_exts=(".xls", ".xlsx"))
    assert meta_xls["format"] == "ole2"

    # Fake .xls (HTML/plain text renamed to .xls) rejected
    fake_xls = tmp_path / "fake.xls"
    fake_xls.write_bytes(b"<html>not an ole2 workbook</html>" + b" " * 512)
    with pytest.raises(TemplateValidationError) as exc_fake_xls:
        validate_qms_attachment_file(fake_xls, allowed_exts=(".xls",))
    assert exc_fake_xls.value.code == "ATTACHMENT_CORRUPT_MAGIC"

    # Valid OOXML .xlsx passes
    good_xlsx = tmp_path / "good.xlsx"
    _write_valid_ooxml_zip(good_xlsx, include_content_types=True)
    meta_xlsx = validate_qms_attachment_file(good_xlsx, allowed_exts=(".xlsx",))
    assert meta_xlsx["format"] == "zip"

    # P0-3: Plain ZIP without [Content_Types].xml renamed to .xlsx rejected
    plain_zip_xlsx = tmp_path / "plain.xlsx"
    _write_valid_ooxml_zip(plain_zip_xlsx, include_content_types=False)
    with pytest.raises(TemplateValidationError) as exc_no_ct:
        validate_qms_attachment_file(plain_zip_xlsx, allowed_exts=(".xlsx",))
    assert exc_no_ct.value.code == "ATTACHMENT_CORRUPT_MAGIC"

    # P0-3: Truncated ZIP with PK\x03\x04 prefix but corrupt central directory rejected
    corrupt_cd = tmp_path / "corrupt_cd.xlsx"
    corrupt_cd.write_bytes(b"PK\x03\x04" + b"\x00" * 64)
    with pytest.raises(TemplateValidationError) as exc_cd:
        validate_qms_attachment_file(corrupt_cd, allowed_exts=(".xlsx",))
    assert exc_cd.value.code == "ATTACHMENT_CORRUPT_MAGIC"

    # P0-3: ZIP with valid central directory but corrupted payload/CRC rejected by testzip()
    corrupt_crc = tmp_path / "corrupt_crc.xlsx"
    with zipfile.ZipFile(corrupt_crc, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        zf.writestr("xl/workbook.xml", "<workbook>VALID_PAYLOAD</workbook>")
    raw_zip = bytearray(corrupt_crc.read_bytes())
    payload_pos = raw_zip.index(b"VALID_PAYLOAD")
    raw_zip[payload_pos] ^= 0xFF
    corrupt_crc.write_bytes(bytes(raw_zip))
    with pytest.raises(TemplateValidationError) as exc_crc:
        validate_qms_attachment_file(corrupt_crc, allowed_exts=(".xlsx",))
    assert exc_crc.value.code == "ATTACHMENT_CORRUPT_MAGIC"

    # Valid GB18030 .txt passes
    gb_txt = tmp_path / "qa.txt"
    gb_txt.write_bytes("QA26120061\r\n合格\r\n".encode("gb18030"))
    meta_txt = validate_qms_attachment_file(gb_txt, allowed_exts=(".txt",))
    assert meta_txt["format"] == "text:gb18030"

    # P2: Broken UTF-8 BOM .txt fails strictly with ATTACHMENT_ENCODING_ERROR (no silent GB18030 fallback)
    bad_bom = tmp_path / "bad_bom.txt"
    bad_bom.write_bytes(b"\xef\xbb\xbf\xff\xfe")
    with pytest.raises(TemplateValidationError) as exc_bom:
        validate_qms_attachment_file(bad_bom, allowed_exts=(".txt",))
    assert exc_bom.value.code == "ATTACHMENT_ENCODING_ERROR"

    # P0-3: Oversized text file rejected before reading into memory
    big_txt = tmp_path / "big.txt"
    big_txt.write_bytes(b"a" * 2048)
    with pytest.raises(TemplateValidationError) as exc_big:
        validate_qms_attachment_file(big_txt, allowed_exts=(".txt",), max_text_bytes=1024)
    assert exc_big.value.code == "ATTACHMENT_TOO_LARGE"

    # Binary NUL bytes in .txt rejected
    nul_txt = tmp_path / "nul.txt"
    nul_txt.write_bytes(b"QA2612\x00corrupt")
    with pytest.raises(TemplateValidationError) as exc_nul:
        validate_qms_attachment_file(nul_txt, allowed_exts=(".txt",))
    assert exc_nul.value.code == "ATTACHMENT_CORRUPT_TEXT"


# ── 4. Integration with qms_qa_draft.py ─────────────────────────────────────


def _qa_base_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "order_no": "P00956838-MFI",
        "product_name": "咖啡机",
        "model_spec": "B100C (0FG)",
        "item_no": "02KB100C01AQ",
        "voltage": "120V",
        "dest_country": "美国",
        "inspect_date": "2026-12-12",
        "order_qty": 22,
        "inspected_qty": 22,
        "sample_qty": 5,
        "template_record": "QA26110010-B100C (0FG)",
    }
    args.update(overrides)
    return args


def test_qa_draft_rejects_contradictory_fail_and_pass_exceeding_aql() -> None:
    # 1. result='批退' or '不合格' with zero defects fails closed + preserves validation_code
    with pytest.raises(AdapterError) as exc_fail:
        qms_qa_draft.parse_draft_spec(_qa_base_args(result="批退", defect_qty=0), "王建")
    assert exc_fail.value.code == "INVALID_ARG"
    assert exc_fail.value.details.get("validation_code") == "CONTRADICTORY_INSPECTION_RESULT"

    # 2. P0-1: cr_defects=5 with explicit result='合格' fails closed!
    with pytest.raises(AdapterError) as exc_cr:
        qms_qa_draft.parse_draft_spec(_qa_base_args(result="合格", cr_defects=5), "王建")
    assert exc_cr.value.code == "INVALID_ARG"
    assert exc_cr.value.details.get("validation_code") == "CONTRADICTORY_INSPECTION_RESULT"

    # 3. P0-1: cr_defects=5 even with omitted result fails closed!
    with pytest.raises(AdapterError) as exc_cr_default:
        qms_qa_draft.parse_draft_spec(_qa_base_args(cr_defects=5), "王建")
    assert exc_cr_default.value.code == "INVALID_ARG"
    assert exc_cr_default.value.details.get("validation_code") == "CONTRADICTORY_INSPECTION_RESULT"

    # 4. P0-1: maj_defects exceeding AQL Ac=0 with explicit result='合格' fails closed!
    with pytest.raises(AdapterError) as exc_maj:
        qms_qa_draft.parse_draft_spec(_qa_base_args(result="合格", maj_defects=1), "王建")
    assert exc_maj.value.code == "INVALID_ARG"
    assert exc_maj.value.details.get("validation_code") == "CONTRADICTORY_INSPECTION_RESULT"

    # 5. P0-1: Legitimate AQL pass-with-minor-defects (sample=13, aql_min=4.0 -> Ac=1) PASSES!
    spec_ok = qms_qa_draft.parse_draft_spec(
        _qa_base_args(sample_qty=13, aql_min="4.0", min_defects=1, defect_qty=1, result="合格"),
        "王建",
        strict_aql=True,
    )
    assert spec_ok.ac_min == "1"
    assert spec_ok.result == "合格"
    assert spec_ok.min_defects == 1

    # 6. Valid reject with cr_defects=1 (even if defect_qty=0) passes
    spec_rej = qms_qa_draft.parse_draft_spec(_qa_base_args(result="不合格", cr_defects=1), "王建", strict_aql=True)
    assert spec_rej.result == "不合格"
    assert spec_rej.cr_defects == 1


def test_qa_update_draft_preserves_legacy_empty_result_and_blocks_contradiction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """P0-2 regression: updating qty on a legacy row with empty 检验结果 must not crash, while contradictory updates fail closed."""
    txt_dir = tmp_path / "qa_txt"
    txt_dir.mkdir()
    lines = _make_qa_162_lines()
    lines[19] = ""  # legacy empty 检验结果
    rec_name = "QA26120058-PA50(0N7)"
    (txt_dir / f"{rec_name}.txt").write_bytes(("\r\n".join(lines) + "\r\n").encode("gb18030"))
    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(txt_dir))
    monkeypatch.setenv("NUVO_QMS_QA_PILOT_INSPECTORS", "王建")
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-secret-for-unit-tests")

    fake_row: dict[str, Any] = {
        "序号": 20137,
        "检验编号": "QA26120058",
        "订单号": "P00956838",
        "品名": "功放",
        "型号规格": "PA50(0N7)",
        "物料编码": "02KPA50001",
        "周期码": "2612",
        "销往国": "德国",
        "工作电压": "230V",
        "检验日期": "2026-12-12",
        "订单数": 100,
        "送检数": 100,
        "抽样数": 13,
        "抽样数轻": "13",
        "合格数": 13,
        "不良数": 0,
        "检验结果": "",  # legacy empty result in DB!
        "不良原因": "",
        "备注": "",
        "检验员": "王建",
        "审核": 0,
        "审核人": "",
        "检验记录": rec_name,
        "AQL_CR": "0",
        "AQL_MAJ": "1.0",
        "AQL_MIN": "2.5",
        "CR_AC": "0",
        "MAJ_AC": "0",
        "MIN_AC": "1",
        "致命缺陷": 0,
        "重缺陷": 0,
        "轻缺陷": 0,
        "检验方式": 0,
        "电性能": 1,
        "附件": 1,
        "包装": 1,
        "重检": 0,
    }

    def _fake_exec(action: str, payload: dict[str, Any], *, commit: bool = False, note: str = "") -> dict[str, Any]:
        if action == "lookup":
            return {"rows": [fake_row]}
        return {"ok": True, "txt_path": str(txt_dir / f"{rec_name}.txt")}

    monkeypatch.setattr(qms_qa_draft, "invoke_qms_exec", _fake_exec)

    # Updating sample_qty while leaving legacy empty 检验结果 untouched MUST SUCCEED
    res = qms_qa_draft.handle_request(
        {
            "action": "update_draft",
            "caller": {"account": {"nuvo": "wj", "name": "王建"}},
            "arguments": {"qa_no": "QA26120058", "updates": {"sample_qty": 20}, "commit": False},
        }
    )
    assert res["ok"] is True
    assert res["after_fields"]["sample_qty"] == 20
    assert res["after_fields"]["result"] == ""

    # Updating result='合格' with cr_defects=5 MUST FAIL CLOSED
    with pytest.raises(AdapterError) as exc_bad:
        qms_qa_draft.handle_request(
            {
                "action": "update_draft",
                "caller": {"account": {"nuvo": "wj", "name": "王建"}},
                "arguments": {"qa_no": "QA26120058", "updates": {"result": "合格", "cr_defects": 5}, "commit": False},
            }
        )
    assert exc_bad.value.code == "INVALID_ARG"
    assert exc_bad.value.details.get("validation_code") == "CONTRADICTORY_INSPECTION_RESULT"


def test_qa_draft_blocks_embedded_newline_corrupt_source_and_preserves_encoding_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tpl = _make_qa_162_lines()
    tpl[20] = "1、外观检查\n注入行"
    spec = qms_qa_draft.parse_draft_spec(_qa_base_args(qa_no="QA26120061"), "王建")
    with pytest.raises(AdapterError) as exc_nl:
        qms_qa_draft.render_qa_txt_lines(spec, tpl)
    assert exc_nl.value.code == "INVALID_TEMPLATE"
    assert exc_nl.value.details.get("validation_code") == "EMBEDDED_NEWLINE_FORBIDDEN"

    # Corrupt .xls (fake HTML) caught before xlrd
    fake_xls = tmp_path / "corrupt.xls"
    fake_xls.write_bytes(b"not-ole2" * 100)
    with pytest.raises(AdapterError) as exc_xls:
        qms_qa_draft.parse_qa_source_file(fake_xls)
    assert exc_xls.value.code == "INVALID_TEMPLATE"
    assert exc_xls.value.details.get("validation_code") == "ATTACHMENT_CORRUPT_MAGIC"

    # P0-3: Valid OLE2 header (>=512B) whose xlrd parser crashes -> wrapped as INVALID_TEMPLATE
    class _BoomXlrd:
        @staticmethod
        def open_workbook(_path: str) -> Any:
            raise ValueError("Unsupported format, or corrupt BIFF stream")

    corrupt_biff = tmp_path / "corrupt_biff.xls"
    corrupt_biff.write_bytes(OLE2_MAGIC + b"\xff" * 600)
    monkeypatch.setattr(qms_qa_draft.importlib, "import_module", lambda name: _BoomXlrd if name == "xlrd" else __import__(name))
    with pytest.raises(AdapterError) as exc_biff:
        qms_qa_draft.parse_qa_source_file(corrupt_biff)
    assert exc_biff.value.code == "INVALID_TEMPLATE"
    assert exc_biff.value.details.get("parser") == "xlrd"

    # P2: Broken UTF-8 BOM .txt preserves ENCODING_ERROR contract
    bad_bom = tmp_path / "bad_bom.txt"
    bad_bom.write_bytes(b"\xef\xbb\xbf\xff\xfe")
    with pytest.raises(AdapterError) as exc_bom:
        qms_qa_draft.parse_qa_source_file(bad_bom)
    assert exc_bom.value.code == "ENCODING_ERROR"
    assert exc_bom.value.details.get("validation_code") == "ATTACHMENT_ENCODING_ERROR"


# ── 5. Integration with qms_patrol_write.py ─────────────────────────────────


def test_patrol_blocks_unexplained_ng_not_masked_by_ok_item_note_and_corrupt_xls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # P1-4: A note on a √ item MUST NOT mask an unexplained × item, and error names patrol fields clearly
    with pytest.raises(qms_patrol_write.AdapterError) as exc_ng:
        qms_patrol_write.build_patrol_plan(
            {
                "department": "三工段",
                "patrol_date": "2026-12-16",
                "models": ["PA50"],
                "item_overrides": [
                    {"item_index": 1, "status": "√", "note": "常规点检正常"},
                    {"item_index": 6, "status": "×", "slots": [1]},
                ],
            },
            inspector="王建",
        )
    assert exc_ng.value.code == "INVALID_ARG"
    assert exc_ng.value.details.get("validation_code") == "MISSING_PATROL_ANOMALY_NOTE"
    assert "item_overrides[].note" in exc_ng.value.message
    assert "anomaly_text" in exc_ng.value.message
    assert "disposition" not in exc_ng.value.message.lower()

    # Providing per-item note on the × item passes
    plan_ok, _ = qms_patrol_write.build_patrol_plan(
        {
            "department": "三工段",
            "patrol_date": "2026-12-16",
            "models": ["PA50"],
            "item_overrides": [{"item_index": 6, "status": "×", "slots": [1], "note": "C12反向，已返工"}],
        },
        inspector="王建",
    )
    assert plan_ok["items"][5]["results"][0] == "×"

    # Providing explicit top-level anomaly_text also passes
    plan_top, _ = qms_patrol_write.build_patrol_plan(
        {
            "department": "三工段",
            "patrol_date": "2026-12-16",
            "models": ["PA50"],
            "item_overrides": [{"item_index": 6, "status": "×", "slots": [1]}],
            "anomaly_text": "贴片极性异常已现场隔离返工",
        },
        inspector="王建",
    )
    assert plan_top["anomaly_text"] == "贴片极性异常已现场隔离返工"

    # Corrupt .xls (fake magic) rejected with INVALID_PATROL_TEMPLATE
    fake_patrol = tmp_path / "bad_patrol.xls"
    fake_patrol.write_bytes(b"corrupt" * 100)
    with pytest.raises(qms_patrol_write.AdapterError) as exc_bad:
        qms_patrol_write.parse_patrol_spreadsheet(fake_patrol)
    assert exc_bad.value.code == "INVALID_PATROL_TEMPLATE"
    assert exc_bad.value.details.get("validation_code") == "ATTACHMENT_CORRUPT_MAGIC"

    # P0-3: Valid OLE2 header (>=512B) whose xlrd parser crashes -> wrapped as INVALID_PATROL_TEMPLATE
    class _BoomXlrd:
        @staticmethod
        def open_workbook(_path: str) -> Any:
            raise ValueError("Corrupt BIFF stream")

    corrupt_biff = tmp_path / "bad_biff_patrol.xls"
    corrupt_biff.write_bytes(OLE2_MAGIC + b"\xff" * 600)
    monkeypatch.setattr(qms_patrol_write.importlib, "import_module", lambda name: _BoomXlrd if name == "xlrd" else __import__(name))
    with pytest.raises(qms_patrol_write.AdapterError) as exc_biff:
        qms_patrol_write.parse_patrol_spreadsheet(corrupt_biff)
    assert exc_biff.value.code == "INVALID_PATROL_TEMPLATE"
    assert exc_biff.value.details.get("parser") == "xlrd"
