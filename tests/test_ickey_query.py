"""Security and regression unit tests for services.ickey.ickey_query."""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest

from services.ickey import ickey_query


def _make_args(**overrides: Any) -> types.SimpleNamespace:
    base = {
        "wecom_id": "",
        "operator": "",
        "out": "",
        "item": [],
        "raw": False,
        "limit": 5,
    }
    base.update(overrides)
    return types.SimpleNamespace(**base)


def _write_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    map_file = tmp_path / "map.json"
    map_file.write_text(
        json.dumps(
            {
                "by_wecom_id": {
                    "alice": {"name": "Alice"},
                    "bob": {"name": "Bob"},
                    "off": {"name": "DisabledUser", "disabled": True},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ickey_query, "MAP_FILE", str(map_file))


def test_resolve_identity_session_locks_wecom_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_map(tmp_path, monkeypatch)
    monkeypatch.delenv("DWS_TASK_CONTEXT_FILE", raising=False)
    monkeypatch.setenv("DWS_TASK_CONTEXT", json.dumps({"contact_id": "alice"}))

    # Attempting to override session identity with another --wecom-id must fail closed
    with pytest.raises(ickey_query.Deny):
        ickey_query.resolve_identity(_make_args(wecom_id="bob"))

    # Matching --wecom-id or omitted --wecom-id resolves to session contact
    assert ickey_query.resolve_identity(_make_args(wecom_id="alice")) == {
        "via": "wecom",
        "wecom": "alice",
        "name": "Alice",
    }
    assert ickey_query.resolve_identity(_make_args()) == {
        "via": "wecom",
        "wecom": "alice",
        "name": "Alice",
    }


def test_resolve_identity_missing_session_rejects_bare_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_map(tmp_path, monkeypatch)
    monkeypatch.delenv("PULSAR_SESSION_CONTACT", raising=False)
    monkeypatch.delenv("ICKEY_ALLOW_CLI_OPERATOR", raising=False)
    monkeypatch.setattr(ickey_query, "session_contact", lambda: None)

    with pytest.raises(ickey_query.Deny):
        ickey_query.resolve_identity(_make_args(operator="Alice"))

    # Explicit opt-in flag permits controlled local CLI operator execution
    monkeypatch.setenv("ICKEY_ALLOW_CLI_OPERATOR", "1")
    assert ickey_query.resolve_identity(_make_args(operator="Alice")) == {
        "via": "cli",
        "wecom": "",
        "name": "Alice",
    }
    with pytest.raises(ickey_query.Usage):
        ickey_query.resolve_identity(_make_args(operator="   "))

    # Whitelisted --wecom-id still works when session contact is absent
    assert ickey_query.resolve_identity(_make_args(wecom_id="bob")) == {
        "via": "wecom",
        "wecom": "bob",
        "name": "Bob",
    }


def test_export_path_and_write_export_security_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export_root = tmp_path / "exports"
    export_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(ickey_query, "EXPORT_DIR", str(export_root))

    # Reject . and .. directory names
    for bad_who in (".", "..", "..."):
        with pytest.raises(ickey_query.Usage):
            ickey_query.export_path("report.xlsx", bad_who)

    # Reject non-.xlsx fake suffixes
    for bad_out in ("report.csv", "report.json", "report.txt", "report.xlsm"):
        with pytest.raises(ickey_query.Usage):
            ickey_query.export_path(bad_out, "Alice")

    # Direct write_export validation blocks outside root, .., and .csv/.json
    with pytest.raises(ickey_query.Usage):
        ickey_query.write_export(str(outside / "escape.xlsx"), "t", ["c"], [], "")
    with pytest.raises(ickey_query.Usage):
        ickey_query.write_export(str(export_root / ".." / "escape.xlsx"), "t", ["c"], [], "")
    with pytest.raises(ickey_query.Usage):
        ickey_query.write_export(str(export_root / "Alice" / "fake.csv"), "t", ["c"], [], "")

    valid_path = Path(ickey_query.export_path("quote", "Alice")).resolve()
    assert valid_path.suffix == ".xlsx"
    assert valid_path.is_relative_to(export_root.resolve())
    assert valid_path.parent == (export_root / "Alice").resolve()

    # Run real workbook write when openpyxl is installed
    pytest.importorskip("openpyxl")
    ickey_query.write_export(str(valid_path), "报价", ["型号"], [["LM358"]], "")
    assert valid_path.is_file()


def test_cmd_quote_handles_non_dict_data_without_attribute_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeClient:
        def call(self, method: str, path: str, params: dict[str, Any]) -> Any:
            if path == "/search-v1/products/offer":
                return [
                    {"row_code": "r1", "original_keyword": "A", "original_pro_num": 10},
                    {"row_code": "r2", "original_keyword": "B", "original_pro_num": 20},
                    {"row_code": "r3", "original_keyword": "C", "original_pro_num": 30},
                    {"row_code": "r4", "original_keyword": "LM358", "original_pro_num": 5},
                ]
            return [
                {"row_code": "r1", "done": True, "data": ["malformed-list"], "message": "upstream list"},
                {"row_code": "r2", "done": True, "data": "unexpected-string"},
                {"row_code": "r3", "done": True, "data": []},
                {
                    "row_code": "r4",
                    "done": True,
                    "data": {
                        "pro_sno": "LM358",
                        "pro_maf": "TI",
                        "supplier": "原厂",
                        "pro_num": 5,
                        "currency": "人民币",
                        "unit_price": "1.25",
                        "subtotal": "6.25",
                        "leadtime": "3天",
                        "risk_msg": "正常",
                    },
                },
            ]

    monkeypatch.setattr(ickey_query.time, "sleep", lambda _s: None)
    args = _make_args(
        bom="A||10;B||20;C||30;LM358||5",
        bom_file="",
        bom_json="",
        instead=False,
        replace_maf=False,
        hk=False,
        supplier="",
    )
    cols, rows, head, _note, _err, _extra = ickey_query.cmd_quote(_FakeClient(), args)
    assert len(cols) == 12
    assert len(rows) == 4
    assert rows[0][-1] == "upstream list"
    assert rows[1][-1] == "接口返回的报价数据格式异常"
    assert rows[2][-1] == "没有找到货源"
    assert rows[3][4] == "LM358"
    assert "1 行有货" in head


def test_admin_contact_uses_env_var_and_no_hardcoded_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_map = tmp_path / "missing_map.json"
    monkeypatch.setattr(ickey_query, "MAP_FILE", str(missing_map))
    monkeypatch.delenv("NUVO_ADMIN_CONTACT", raising=False)

    with pytest.raises(ickey_query.Deny) as exc_default:
        ickey_query.load_map()
    assert "系统管理员" in str(exc_default.value)
    assert "马凌良" not in str(exc_default.value)

    monkeypatch.setenv("NUVO_ADMIN_CONTACT", "运维值班")
    with pytest.raises(ickey_query.Deny) as exc_custom:
        ickey_query.load_map()
    assert "运维值班" in str(exc_custom.value)

    # Confirm source contains no hardcoded personal contact name
    src_text = Path(ickey_query.__file__).read_text(encoding="utf-8")
    assert "马凌良" not in src_text
