from __future__ import annotations

import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters.erp import erp_stock_out_2001 as mod  # noqa: E402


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
    assert set(names.keys()) == {"check_stock", "stock_out_2001"}
    assert names["check_stock"]["lock"] == "erp_read"
    assert names["stock_out_2001"]["lock"] == "erp_stock_out"
    assert names["stock_out_2001"]["dry_run_when"] == {"commit": False}


def test_account_binding_enforces_explicit_per_db_map() -> None:
    assert mod.resolve_erp_bh({"principal": "op_a", "account": {"newnuvo": "wly"}}, "newnuvo") == "wly"
    assert mod.resolve_erp_bh({"principal": "admin", "account": {"*": "mll"}}, "hangka") == "mll"
    with pytest.raises(mod.AdapterError) as exc_unb:
        mod.resolve_erp_bh({"principal": "op_a", "account": {"newnuvo": "wly"}}, "hangka")
    assert exc_unb.value.code == "UNBOUND_ERP_ACCOUNT"

    # P2-2: bare string binding MUST be rejected to prevent accidental cross-DB access
    with pytest.raises(mod.AdapterError) as exc_str:
        mod.resolve_erp_bh({"principal": "op_a", "account": "wly"}, "newnuvo")
    assert exc_str.value.code == "AMBIGUOUS_ACCOUNT_BINDING"


def test_input_validation_blocks_injection_and_decimal_edge_cases() -> None:
    # P0-5: leading '-' parameter injection and quote characters MUST be rejected
    for bad in ("-Commit", "-Note", "PO'123", 'PO"123', "PO`1", "PO$1", "PO\\1"):
        with pytest.raises(mod.AdapterError):
            mod._validate_optional_text("dj_no", bad)
    with pytest.raises(mod.AdapterError):
        mod._validate_short_code("warehouse", "-10", "10")
    with pytest.raises(mod.AdapterError):
        mod._validate_note("-Commit override")
    with pytest.raises(mod.AdapterError):
        mod._validate_note("确认'单据")
    # Whitespace-only optional text normalizes cleanly to ""
    assert mod._validate_optional_text("dj_no", "   ") == ""

    # P1-5: Decimal precision, min unit, upper bound, and empty price preservation
    with pytest.raises(mod.AdapterError):
        mod.parse_stock_lines([{"item_no": "ITEM01", "qty": 1e-7}])
    with pytest.raises(mod.AdapterError):
        mod.parse_stock_lines([{"item_no": "ITEM01", "qty": 1e30}])
    lines = mod.parse_stock_lines(
        [
            {"item_no": "item01", "qty": 4, "order_no": "PO-998"},
            {"item_no": "ITEM02", "qty": "2.5000", "price": 0, "order_no": "PO-999"},
        ]
    )
    # None price MUST stay empty (`::`) rather than writing `:0:` which could zero out default ERP price
    assert mod.format_items_arg(lines) == "ITEM01:4:::PO-998;ITEM02:2.5:0::PO-999"


def test_sql_builder_and_sentinel_parser_fail_loud() -> None:
    # P0-4: SQL uses pure ASCII NCHAR for '新单'
    sql = mod._build_stock_query_sql("10", ["02ACM5PR01AQ"])
    assert "NCHAR(26032)+NCHAR(21333)" in sql
    assert sql.isascii()

    # Valid output parses cleanly with case normalization
    snaps = mod.parse_stock_query_output(
        "NUVO_STK~02acm5pr01aq~6.0000~1.0000~END\n",
        ["02ACM5PR01AQ"],
    )
    assert snaps["02ACM5PR01AQ"].available == Decimal("5.0000")

    # Truncated row (missing END sentinel) MUST fail loud, never fall back to 0
    with pytest.raises(mod.AdapterError) as exc_trunc:
        mod.parse_stock_query_output("NUVO_STK~02ACM5PR01AQ~6~1\n", ["02ACM5PR01AQ"])
    assert exc_trunc.value.code == "ERP_STOCK_PARSE_ERROR"

    # Non-numeric value MUST fail loud
    with pytest.raises(mod.AdapterError) as exc_num:
        mod.parse_stock_query_output("NUVO_STK~02ACM5PR01AQ~6~...~END\n", ["02ACM5PR01AQ"])
    assert exc_num.value.code == "ERP_STOCK_PARSE_ERROR"

    # Missing item MUST raise ITEM_NOT_FOUND, never fabricate stock=0
    with pytest.raises(mod.AdapterError) as exc_miss:
        mod.parse_stock_query_output("NUVO_STK~02ACM5PR01AQ~6~0~END\n", ["02ACM5PR01AQ", "UNKNOWN99"])
    assert exc_miss.value.code == "ITEM_NOT_FOUND"


def test_stock_out_blocks_shortage_before_erp_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_session = tmp_path / "erp-zly-newnuvo.json"
    fake_session.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-preview-secret-123")
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(tmp_path / "used.json"))
    monkeypatch.setattr(mod, "ensure_session", lambda bh, db: fake_session)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "02ACM5PR01AQ": mod.StockSnapshot("02ACM5PR01AQ", Decimal("6"), Decimal("0")),
            "02M31BT001AQ": mod.StockSnapshot("02M31BT001AQ", Decimal("7"), Decimal("0")),
        },
    )
    called_write = False

    def _boom(**_kwargs: Any) -> dict[str, Any]:
        nonlocal called_write
        called_write = True
        return {}

    monkeypatch.setattr(mod, "run_stock_new_2001", _boom)

    req = {
        "action": "stock_out_2001",
        "caller": {"principal": "export_op", "contact_id": "dws:uid_export", "account": {"newnuvo": "zly"}},
        "arguments": {
            "database": "newnuvo",
            "warehouse": "10",
            "dept_no": "0113",
            "dj_no": "EX20261204",
            "items": [
                {"item_no": "02ACM5PR01AQ", "qty": 4},
                {"item_no": "02M31BT001AQ", "qty": 8},
            ],
            "commit": False,
        },
    }
    with pytest.raises(mod.AdapterError) as exc:
        mod.handle_request(req)
    assert exc.value.code == "INSUFFICIENT_STOCK"
    assert called_write is False
    assert exc.value.details["shortages"][0]["item_no"] == "02M31BT001AQ"
    assert exc.value.details["shortages"][0]["shortage"] == "1"


def test_two_phase_preview_token_closure_tamper_and_replay_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_session = tmp_path / "erp-zly-newnuvo.json"
    fake_session.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-preview-secret-123")
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(tmp_path / "used.json"))
    monkeypatch.setattr(mod, "ensure_session", lambda bh, db: fake_session)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "02ACM5PR01AQ": mod.StockSnapshot("02ACM5PR01AQ", Decimal("6"), Decimal("0")),
        },
    )
    captured: list[dict[str, Any]] = []

    def _fake_write(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {"account_no": "f2026999001" if kwargs["commit"] else "", "raw_output": "OK"}

    monkeypatch.setattr(mod, "run_stock_new_2001", _fake_write)

    caller = {"principal": "export_op", "contact_id": "dws:uid_export", "account": {"newnuvo": "zly"}}
    base_args = {
        "database": "newnuvo",
        "warehouse": "10",
        "dept_no": "0113",
        "dj_no": "EX20261211",
        "by_man": "OpA",
        "items": [{"item_no": "02ACM5PR01AQ", "qty": 4, "order_no": "PO-998"}],
    }

    # 1. Direct commit without preview_token MUST fail
    with pytest.raises(mod.AdapterError) as exc_no_tok:
        mod.handle_request({"action": "stock_out_2001", "caller": caller, "arguments": {**base_args, "commit": True, "note": "用户私聊确认建单"}})
    assert exc_no_tok.value.code == "PREVIEW_REQUIRED"

    # 2. Dry-run mints preview_token
    dry_res = mod.handle_request({"action": "stock_out_2001", "caller": caller, "arguments": {**base_args, "commit": False}})
    assert dry_res["ok"] is True
    assert dry_res["mode"] == "dry_run"
    preview_token = dry_res["preview_token"]
    assert preview_token.startswith("p2001.")

    # 3. Tampering qty invalidates preview_token
    tampered_args = {
        **base_args,
        "items": [{"item_no": "02ACM5PR01AQ", "qty": 5, "order_no": "PO-998"}],
        "commit": True,
        "preview_token": preview_token,
        "note": "用户私聊确认建单",
    }
    with pytest.raises(mod.AdapterError) as exc_tamper:
        mod.handle_request({"action": "stock_out_2001", "caller": caller, "arguments": tampered_args})
    assert exc_tamper.value.code == "PREVIEW_MISMATCH"

    # 4. Exact match commit succeeds
    ok_res = mod.handle_request(
        {
            "action": "stock_out_2001",
            "caller": caller,
            "arguments": {**base_args, "commit": True, "preview_token": preview_token, "note": "用户私聊确认建单"},
        }
    )
    assert ok_res["ok"] is True
    assert ok_res["mode"] == "commit"
    assert ok_res["account_no"] == "f2026999001"
    assert captured[-1]["commit"] is True
    assert captured[-1]["items_arg"] == "02ACM5PR01AQ:4:::PO-998"

    # 5. Replaying same preview_token MUST fail (prevents duplicate stock-out draft)
    with pytest.raises(mod.AdapterError) as exc_replay:
        mod.handle_request(
            {
                "action": "stock_out_2001",
                "caller": caller,
                "arguments": {**base_args, "commit": True, "preview_token": preview_token, "note": "用户私聊确认建单"},
            }
        )
    assert exc_replay.value.code == "PREVIEW_ALREADY_USED"
