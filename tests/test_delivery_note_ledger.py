"""Tests for shared cross-session atomic delivery-note NO ledger."""

from __future__ import annotations

import concurrent.futures
from pathlib import Path

import pytest

from adapters._two_phase import AdapterError
from adapters.docs import delivery_note_ledger as mod


def _db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "delivery-note-ledger.sqlite3"
    monkeypatch.setenv(mod.ENV_DB_PATH, str(db_path))
    return db_path


def test_missing_env_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(mod.ENV_DB_PATH, raising=False)
    with pytest.raises(AdapterError) as exc:
        mod.handle_status({}, {})
    assert exc.value.code == "CONFIG_ERROR"


def test_series_isolation_and_multi_count_reserve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(tmp_path, monkeypatch)
    r_n = mod.handle_reserve({"company": "罗孚", "count": 2, "year": "2026", "supplier": "甲"}, {"name": "柯尚水"})
    assert r_n["numbers"] == ["NO:N2600001", "NO:N2600002"]
    assert r_n["next_no_preview"] == "NO:N2600003"

    r_h = mod.handle_reserve({"company": "杭咖", "year": "2026", "supplier": "乙"}, {"name": "叶贵桃"})
    assert r_h["numbers"] == ["NO:H2600001"]
    assert r_h["next_no_preview"] == "NO:H2600002"

    r_m = mod.handle_reserve({"company": "M", "year": "2026"}, {"chat_type": "group", "name": "群助手"})
    assert r_m["numbers"] == ["NO:M2600001"]

    st = mod.handle_status({"year": "2026"}, {})
    assert st["series"]["N"]["next_no"] == "NO:N2600003"
    assert st["series"]["H"]["next_no"] == "NO:H2600002"
    assert st["series"]["M"]["next_no"] == "NO:M2600002"


def test_concurrent_reserves_never_collide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(tmp_path, monkeypatch)

    def _alloc(idx: int) -> str:
        res = mod.handle_reserve(
            {"company": "N", "year": "2026", "supplier": f"供应商-{idx}"},
            {"user_id": f"u{idx}", "name": f"人{idx}", "chat_type": "group" if idx % 2 else "dm"},
        )
        return res["numbers"][0]

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_alloc, range(24)))

    assert len(results) == 24
    assert len(set(results)) == 24
    assert min(results) == "NO:N2600001"
    assert max(results) == "NO:N2600024"


def test_idempotency_key_reuses_same_numbers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(tmp_path, monkeypatch)
    first = mod.handle_reserve({"year": "2026", "idempotency_key": "req-abc"}, {})
    second = mod.handle_reserve({"year": "2026", "idempotency_key": "req-abc"}, {})
    assert first["reused"] is False
    assert second["reused"] is True
    assert first["numbers"] == second["numbers"] == ["NO:N2600001"]

    third = mod.handle_reserve({"year": "2026"}, {})
    assert third["numbers"] == ["NO:N2600002"]


def test_external_record_advances_counter_and_void_never_reuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db(tmp_path, monkeypatch)
    # Purchasing manually used legacy NO2600014
    rec = mod.handle_record(
        {"no": "NO2600014", "supplier": "外部供应商", "printed_by": "叶贵桃"},
        {},
    )
    assert rec["recorded"][0]["no"] == "NO:N2600014"
    assert rec["recorded"][0]["record_action"] == "registered_external"
    assert rec["series"]["2026"]["N"]["next_no"] == "NO:N2600015"

    # Void future/skipped number 15
    vd = mod.handle_void({"no": "NO:N2600015", "reason": "跳号占位"}, {"name": "柯尚水"})
    assert vd["voided"]["status"] == "voided"
    assert vd["next_no_preview"] == "NO:N2600016"

    # Voided number cannot be recorded as printed
    with pytest.raises(AdapterError) as exc:
        mod.handle_record({"no": "NO:N2600015"}, {})
    assert exc.value.code == "NUMBER_VOIDED"

    # Next reserve skips 15 permanently
    nxt = mod.handle_reserve({"year": "2026"}, {})
    assert nxt["numbers"] == ["NO:N2600016"]

    # Record updates reserved number to printed
    upd = mod.handle_record({"no": "NO:N2600016", "printer": r"\\YJF\HP LaserJet Professional P1108"}, {})
    assert upd["recorded"][0]["status"] == "printed"
    assert upd["recorded"][0]["record_action"] == "updated"
    assert upd["recorded"][0]["printer"] == r"\\YJF\HP LaserJet Professional P1108"


def test_describe_and_dispatch_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(tmp_path, monkeypatch)
    desc = mod.describe_tools()
    names = [t["name"] for t in desc["tools"]]
    assert names == [
        "delivery_note_reserve",
        "delivery_note_record",
        "delivery_note_void",
        "delivery_note_ledger_status",
    ]
    res = mod.handle_request(
        {
            "tool": "mcp__delivery_ledger__delivery_note_reserve",
            "arguments": {"company": "罗孚", "year": "2026"},
            "caller": {"name": "叶贵桃", "chat_type": "dm"},
        }
    )
    assert res["numbers"] == ["NO:N2600001"]
    with pytest.raises(AdapterError) as exc:
        mod.handle_request({"tool": "unknown_tool", "arguments": {}})
    assert exc.value.code == "UNKNOWN_TOOL"
