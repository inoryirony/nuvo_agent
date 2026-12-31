"""Offline unit tests for adapters/qms/qms_process_write.py and qms_process_exec.ps1 invariants."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ADAPTER_DIR = REPO_ROOT / "adapters" / "qms"
SCRIPT_PATH = ADAPTER_DIR / "qms_process_write.py"
PS1_PATH = ADAPTER_DIR / "qms_process_exec.ps1"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from adapters.qms import qms_process_write as qpw  # noqa: E402

CALLER_ZW: dict[str, Any] = {
    "principal": "u:zhangwei",
    "contact_id": "wxid_zhangwei",
    "chat_type": "dm",
    "account": "zw",
    "accounts": {"qms": "张伟"},
}

CALLER_OTHER: dict[str, Any] = {
    "principal": "u:lisi",
    "contact_id": "wxid_lisi",
    "chat_type": "dm",
    "account": "李四",
    "accounts": {"qms": "李四"},
}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-process-secret-xyz")
    monkeypatch.setenv("NUVO_QMS_PROCESS_PREVIEW_STORE", str(tmp_path / "used-process-tokens.json"))
    monkeypatch.delenv("NUVO_QMS_PROCESS_LINES", raising=False)


def _sample_db_row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "过程ID": 1001,
        "生产日期": "2026-12-10",
        "年度": 2026,
        "月份": 12,
        "班组": "二工段装配一",
        "生产工段": "半成品",
        "失效类别": "电性能检验",
        "产品型号": "KD-900",
        "订单号": "SO-2026-01",
        "订单数": 200,
        "段落": "A段",
        "序列号": "SN001",
        "生产数": 100,
        "交检缺陷数": 5,
        "合格数": 95,
        "不合格数": 5,
        "总合格数": 95,
        "合格率": 95.0,
        "总合格率": 95.0,
        "失效率": 5.0,
        "故障现象": "无输出电压",
        "检验员": "王芳",
        "清坏机": "非清坏机",
        "备注": "",
        "客户名": "测试客户",
        "录入日期": "2026-12-10 09:00:00",
        "录入人": "张伟",
        "电性能": 1,
        "外观": 0,
        "耐压测试": 0,
        "软件升级": 0,
        "工艺检查": 0,
        "产品老化": 0,
        "更新软件": 0,
        "修理记录": 0,
        "贴片厂": 0,
        "基板人为": 0,
        "装配人为": 0,
        "原材料": 0,
        "其它原因": 0,
        "误判": 0,
        "测耐压": 0,
        "外观检验": 0,
        "烧程序": 0,
        "老化": 0,
        "查工艺": 0,
        "电性能失效": 5,
        "内贸返修": 0,
        "基板返修": 0,
        "软件": 0,
        "机插检验": 0,
        "电性能不良率": 5.0,
        "外观不良率": 0.0,
        "耐压不良率": 0.0,
        "升级程序不良率": 0.0,
        "烧程序不良率": 0.0,
        "软件失效率": 0.0,
        "贴片失效率": 0.0,
        "基板人为失效率": 0.0,
        "装配人为失效率": 0.0,
        "原材料失效率": 0.0,
        "原因不明率": 0.0,
        "电性能合格率": 95.0,
        "外观合格率": 100.0,
        "耐压测试合格率": 100.0,
        "老化合格率": 100.0,
        "工艺检查合格率": 100.0,
        "基板返修合格率": 100.0,
        "内贸返修合格率": 100.0,
        "机插检验合格率": 0,
        "修理结果": None,
        "修理员": None,
        "物料型号": None,
        "复检日期": None,
        "复检结果": None,
        "复检检验员": None,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. --describe & CLI protocol
# ---------------------------------------------------------------------------


def test_describe_exposes_three_tools_and_service_name() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--describe"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["service"] == "qms_process"
    tools = {t["name"]: t for t in data["tools"]}
    assert set(tools.keys()) == {"qms_process_lookup", "qms_process_create", "qms_process_repair"}
    assert tools["qms_process_lookup"]["lock"] == "qms_read"
    assert tools["qms_process_create"]["lock"] == "qms_process_write"
    assert tools["qms_process_create"]["dry_run_when"] == {"commit": False}
    assert tools["qms_process_repair"]["lock"] == "qms_process_write"
    assert tools["qms_process_repair"]["dry_run_when"] == {"commit": False}


def test_cli_stdin_dry_run_and_error_exit_code() -> None:
    req = {
        "tool": "qms_process_create",
        "caller": CALLER_ZW,
        "arguments": {
            "production_date": "2026-12-12",
            "line": "二工段装配一",
            "category": "电性能",
            "model": "KD-100",
            "produced_qty": 50,
            "defect_qty": 0,
            "inspector": "李明",
        },
    }
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        input=json.dumps(req, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["ok"] is True
    assert out["mode"] == "dry_run"
    assert out["preview_token"].startswith("pproc.")
    assert out["operator"] == "张伟"

    # Unbound caller exits non-zero with structured JSON
    bad_req = dict(req, caller={"principal": "u:nobody"})
    proc_bad = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        input=json.dumps(bad_req, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc_bad.returncode == 1
    out_bad = json.loads(proc_bad.stdout)
    assert out_bad["ok"] is False
    assert out_bad["error_code"] == "UNBOUND_QMS_ACCOUNT"


# ---------------------------------------------------------------------------
# 2. Identity & Scope Guards
# ---------------------------------------------------------------------------


def test_operator_identity_derived_strictly_from_caller() -> None:
    assert qpw.resolve_qms_operator_name({"account": "wj"}) == "王建"
    assert qpw.resolve_qms_operator_name({"accounts": {"qms": "王丽"}}) == "王丽"
    with pytest.raises(qpw.AdapterError) as exc:
        qpw.resolve_qms_operator_name({"principal": "u:x"})
    assert exc.value.code == "UNBOUND_QMS_ACCOUNT"

    with pytest.raises(qpw.AdapterError) as exc_bad:
        qpw.resolve_qms_operator_name({"account": "bad;drop"})
    assert exc_bad.value.code == "INVALID_QMS_ACCOUNT"

    # Spoofed operator/录入人 in arguments is ignored; 录入人 always comes from verified caller
    dry = qpw.handle_request(
        {
            "action": "create",
            "caller": {"principal": "u:wj", "account": "wj"},
            "arguments": {
                "production_date": "2026-12-12",
                "line": "二工段装配一",
                "category": "外观",
                "model": "M-1",
                "produced_qty": 10,
                "inspector": "王芳",
                "operator": "假冒人员",
                "录入人": "假冒人员",
            },
        }
    )
    assert dry["operator"] == "王建"
    assert dry["rows_preview"][0]["录入人"] == "王建"


def test_line_scope_guard_and_default_stage_derivation(monkeypatch: pytest.MonkeyPatch) -> None:
    expected_stages = {
        "二工段装配一": "半成品",
        "二工段装配二": "成品",
        "三工段": "基板",
    }
    for line, expected_stage in expected_stages.items():
        row = qpw.normalize_create_row(
            {
                "production_date": "2026-12-12",
                "line": line,
                "category": "外观",
                "model": "M-1",
                "produced_qty": 10,
                "inspector": "检验A",
            },
            operator="张伟",
        )
        assert row["班组"] == line
        assert row["生产工段"] == expected_stage
        assert row["录入人"] == "张伟"

    # Out-of-scope line rejected
    with pytest.raises(qpw.AdapterError) as exc:
        qpw.normalize_create_row(
            {
                "production_date": "2026-12-12",
                "line": "一工段",
                "category": "外观",
                "model": "M-1",
                "produced_qty": 10,
                "inspector": "检验A",
            },
            operator="张伟",
        )
    assert exc.value.code == "LINE_NOT_ALLOWED"

    # Override via NUVO_QMS_PROCESS_LINES works (custom line requires explicit stage)
    monkeypatch.setenv("NUVO_QMS_PROCESS_LINES", "一工段, 二工段装配一")
    with pytest.raises(qpw.AdapterError) as exc_stage:
        qpw.normalize_create_row(
            {
                "production_date": "2026-12-12",
                "line": "一工段",
                "category": "外观",
                "model": "M-1",
                "produced_qty": 10,
                "inspector": "检验A",
            },
            operator="张伟",
        )
    assert exc_stage.value.code == "INVALID_ARG"

    row_custom = qpw.normalize_create_row(
        {
            "production_date": "2026-12-12",
            "line": "一工段",
            "stage": "半成品",
            "category": "外观",
            "model": "M-1",
            "produced_qty": 10,
            "inspector": "检验A",
        },
        operator="张伟",
    )
    assert row_custom["班组"] == "一工段"
    assert row_custom["生产工段"] == "半成品"


# ---------------------------------------------------------------------------
# 3. All 8 Categories, Aliases, Bits, Defect Counts, Rates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("input_cat", "canonical", "expected_bit", "defect_col", "fail_rate_cols", "pass_rate_col", "is_mi"),
    [
        ("电性能检验", "电性能检验", "电性能", "电性能失效", ("电性能不良率",), "电性能合格率", False),
        ("电性能", "电性能检验", "电性能", "电性能失效", ("电性能不良率",), "电性能合格率", False),
        ("外观检验", "外观检验", "外观", "外观检验", ("外观不良率",), "外观合格率", False),
        ("外观", "外观检验", "外观", "外观检验", ("外观不良率",), "外观合格率", False),
        ("安全测试", "安全测试", "耐压测试", "测耐压", ("耐压不良率",), "耐压测试合格率", False),
        ("耐压测试", "安全测试", "耐压测试", "测耐压", ("耐压不良率",), "耐压测试合格率", False),
        ("测耐压", "安全测试", "耐压测试", "测耐压", ("耐压不良率",), "耐压测试合格率", False),
        ("老化试验", "老化试验", "产品老化", "老化", (), "老化合格率", False),
        ("常温老化", "老化试验", "产品老化", "老化", (), "老化合格率", False),
        ("产品老化", "老化试验", "产品老化", "老化", (), "老化合格率", False),
        ("老化", "老化试验", "产品老化", "老化", (), "老化合格率", False),
        ("烧程序", "烧程序", "软件升级", "烧程序", ("烧程序不良率", "升级程序不良率"), "", False),
        ("烧(升)程序", "烧程序", "软件升级", "烧程序", ("烧程序不良率", "升级程序不良率"), "", False),
        ("烧（升）程序", "烧程序", "软件升级", "烧程序", ("烧程序不良率", "升级程序不良率"), "", False),
        ("软件升级", "烧程序", "软件升级", "烧程序", ("烧程序不良率", "升级程序不良率"), "", False),
        ("软件", "软件", "更新软件", "软件", ("软件失效率",), "", False),
        ("更新软件", "软件", "更新软件", "软件", ("软件失效率",), "", False),
        ("工艺检查", "工艺检查", "工艺检查", "查工艺", (), "工艺检查合格率", False),
        ("查工艺", "工艺检查", "工艺检查", "查工艺", (), "工艺检查合格率", False),
        ("机插检验", "机插检验", "", "机插检验", (), "", True),
        ("机插", "机插检验", "", "机插检验", (), "", True),
    ],
)
def test_all_eight_categories_and_aliases(
    input_cat: str,
    canonical: str,
    expected_bit: str,
    defect_col: str,
    fail_rate_cols: tuple[str, ...],
    pass_rate_col: str,
    is_mi: bool,
) -> None:
    row = qpw.normalize_create_row(
        {
            "production_date": "2026-11-05",
            "line": "三工段",
            "category": input_cat,
            "model": "PCB-88",
            "produced_qty": 80,
            "defect_qty": 3,
            "inspector": "赵敏",
            "fault_phenomenon": "虚焊/不良",
            "clean_bad_unit": "清坏机",
            "order_no": "ORD-1",
            "order_qty": 100,
            "customer": "客户甲",
        },
        operator="张伟",
    )
    assert row["年度"] == 2026
    assert row["月份"] == 11
    assert row["生产工段"] == "基板"
    assert row["失效类别"] == canonical
    assert row["清坏机"] == "清坏机"
    assert row["修理记录"] == 0
    assert row["合格数"] == 77
    assert row["不合格数"] == 3
    assert row["总合格数"] == 77
    assert row["合格率"] == 96.25
    assert row["总合格率"] == 96.25
    assert row["失效率"] == 3.75

    # Check all 7 bit flags
    for b in qpw.ALL_CATEGORY_BITS:
        assert row[b] == (1 if b == expected_bit else 0)

    # Check all 16 count columns
    for c in qpw.ALL_COUNT_COLUMNS:
        assert row[c] == (3 if c == defect_col else 0)

    # Check fail rates
    for fr in qpw.ALL_FAIL_RATE_COLUMNS:
        assert row[fr] == (3.75 if fr in fail_rate_cols else 0.0)

    # Check pass rates
    for pr in qpw.ALL_PASS_RATE_COLUMNS:
        assert row[pr] == (96.25 if pr == pass_rate_col else 100.0)

    # Check 机插检验合格率 (int!)
    if is_mi:
        assert isinstance(row["机插检验合格率"], int)
        assert row["机插检验合格率"] == 96
    else:
        assert row["机插检验合格率"] == 0


def test_machine_insert_zero_defects_sets_pass_rate_100() -> None:
    row = qpw.normalize_create_row(
        {
            "production_date": "2026-12-12",
            "line": "三工段",
            "category": "机插",
            "model": "PCB-10",
            "produced_qty": 200,
            "defect_qty": 0,
            "inspector": "王二",
        },
        operator="张伟",
    )
    assert row["机插检验"] == 0
    assert row["机插检验合格率"] == 100
    assert all(row[b] == 0 for b in qpw.ALL_CATEGORY_BITS)


def test_create_validation_errors() -> None:
    # defect_qty > 0 requires fault_phenomenon
    with pytest.raises(qpw.AdapterError) as exc1:
        qpw.normalize_create_row(
            {
                "production_date": "2026-12-12",
                "line": "二工段装配一",
                "category": "电性能检验",
                "model": "M-1",
                "produced_qty": 10,
                "defect_qty": 1,
                "inspector": "A",
            },
            operator="张伟",
        )
    assert exc1.value.code == "FAULT_PHENOMENON_REQUIRED"

    # defect_qty > produced_qty
    with pytest.raises(qpw.AdapterError) as exc2:
        qpw.normalize_create_row(
            {
                "production_date": "2026-12-12",
                "line": "二工段装配一",
                "category": "电性能检验",
                "model": "M-1",
                "produced_qty": 10,
                "defect_qty": 11,
                "inspector": "A",
                "fault_phenomenon": "超标",
            },
            operator="张伟",
        )
    assert exc2.value.code == "INVALID_ARG"

    # Invalid clean_bad_unit
    with pytest.raises(qpw.AdapterError) as exc3:
        qpw.normalize_create_row(
            {
                "production_date": "2026-12-12",
                "line": "二工段装配一",
                "category": "电性能检验",
                "model": "M-1",
                "produced_qty": 10,
                "inspector": "A",
                "clean_bad_unit": "其他",
            },
            operator="张伟",
        )
    assert exc3.value.code == "INVALID_ARG"

    # Invalid category
    with pytest.raises(qpw.AdapterError) as exc4:
        qpw.normalize_category("不存在类别")
    assert exc4.value.code == "INVALID_CATEGORY"

    # Batch > 20 rows rejected
    one_row = {
        "production_date": "2026-12-12",
        "line": "二工段装配一",
        "category": "外观",
        "model": "M-1",
        "produced_qty": 10,
        "inspector": "A",
    }
    with pytest.raises(qpw.AdapterError) as exc5:
        qpw.extract_create_rows({"rows": [dict(one_row) for _ in range(21)]}, operator="张伟")
    assert exc5.value.code == "BATCH_LIMIT_EXCEEDED"

    # Both rows and top-level fields rejected
    with pytest.raises(qpw.AdapterError) as exc6:
        qpw.extract_create_rows({"rows": [one_row], "model": "M-2"}, operator="张伟")
    assert exc6.value.code == "INVALID_ARG"


# ---------------------------------------------------------------------------
# 4. Lookup
# ---------------------------------------------------------------------------


def test_lookup_passes_date_to_next_and_normalizes_category(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    def fake_invoke_ps(payload: dict[str, Any]) -> dict[str, Any]:
        captured.append(payload)
        return {"ok": True, "action": "lookup", "count": 1, "rows": [_sample_db_row()]}

    monkeypatch.setattr(qpw, "_invoke_ps", fake_invoke_ps)

    res = qpw.handle_request(
        {
            "action": "lookup",
            "caller": CALLER_ZW,
            "arguments": {
                "date_from": "2026-12-01",
                "date_to": "2026-12-10",
                "line": "二工段装配一",
                "model": "KD-",
                "category": "常温老化",
                "unrepaired_only": True,
                "limit": 30,
            },
        }
    )
    assert res["ok"] is True
    assert res["count"] == 1
    assert res["operator"] == "张伟"
    assert len(captured) == 1
    assert captured[0]["date_from"] == "2026-12-01"
    assert captured[0]["date_to_next"] == "2026-12-11"
    assert captured[0]["category"] == "老化试验"
    assert captured[0]["unrepaired_only"] is True
    assert captured[0]["limit"] == 30

    with pytest.raises(qpw.AdapterError) as exc:
        qpw.handle_request(
            {
                "action": "lookup",
                "caller": CALLER_ZW,
                "arguments": {"date_from": "2026-12-15", "date_to": "2026-12-10"},
            }
        )
    assert exc.value.code == "INVALID_ARG"


# ---------------------------------------------------------------------------
# 5. Two-phase Create (Batch + Replay / Tamper / Expiry / Cross-caller)
# ---------------------------------------------------------------------------


def test_create_batch_two_phase_and_replay_protection(monkeypatch: pytest.MonkeyPatch) -> None:
    ps_calls: list[dict[str, Any]] = []

    def fake_exec_create(**kwargs: Any) -> dict[str, Any]:
        ps_calls.append(kwargs)
        rows = kwargs["rows"]
        return {
            "ok": True,
            "action": "create",
            "mode": "commit",
            "committed": True,
            "process_ids": [2001, 2002],
            "row_count": len(rows),
            "rows": [dict(r, 过程ID=2001 + i) for i, r in enumerate(rows)],
            "audit_log": "D:/work/kustom-qms/qmsquery/_logs/process-write-audit.jsonl",
        }

    monkeypatch.setattr(qpw, "execute_process_create", fake_exec_create)

    batch_args = {
        "rows": [
            {
                "production_date": "2026-12-12",
                "line": "二工段装配一",
                "category": "电性能",
                "model": "KD-100",
                "produced_qty": 100,
                "defect_qty": 2,
                "inspector": "王芳",
                "fault_phenomenon": "指示灯不亮",
            },
            {
                "production_date": "2026-12-12",
                "line": "二工段装配二",
                "category": "烧(升)程序",
                "model": "KD-200",
                "produced_qty": 50,
                "defect_qty": 1,
                "inspector": "刘强",
                "fault_phenomenon": "校验失败",
            },
        ]
    }

    # Phase 1: dry-run (does NOT call PS1)
    dry = qpw.handle_request({"action": "create", "caller": CALLER_ZW, "arguments": batch_args})
    assert dry["ok"] is True
    assert dry["mode"] == "dry_run"
    assert dry["row_count"] == 2
    assert len(dry["rows_preview"]) == 2
    assert dry["preview_token"].startswith("pproc.")
    assert len(ps_calls) == 0

    token = dry["preview_token"]

    # Tampered payload rejected
    tampered_args = {
        "rows": [dict(batch_args["rows"][0], produced_qty=101), batch_args["rows"][1]],
        "commit": True,
        "preview_token": token,
        "note": "张伟私聊确认批量入库",
    }
    with pytest.raises(qpw.AdapterError) as exc_mismatch:
        qpw.handle_request({"action": "create", "caller": CALLER_ZW, "arguments": tampered_args})
    assert exc_mismatch.value.code == "PREVIEW_MISMATCH"

    # Cross-caller rejected
    with pytest.raises(qpw.AdapterError) as exc_caller:
        qpw.handle_request(
            {
                "action": "create",
                "caller": CALLER_OTHER,
                "arguments": dict(batch_args, commit=True, preview_token=token, note="李四尝试复用token"),
            }
        )
    assert exc_caller.value.code == "PREVIEW_MISMATCH"

    # Missing/short note rejected
    with pytest.raises(qpw.AdapterError) as exc_note:
        qpw.handle_request(
            {
                "action": "create",
                "caller": CALLER_ZW,
                "arguments": dict(batch_args, commit=True, preview_token=token, note="ok"),
            }
        )
    assert exc_note.value.code == "CONFIRM_NOTE_REQUIRED"

    # Phase 2: valid commit succeeds once
    commit_res = qpw.handle_request(
        {
            "action": "create",
            "caller": CALLER_ZW,
            "arguments": dict(batch_args, commit=True, preview_token=token, note="张伟私聊确认批量录入2条"),
        }
    )
    assert commit_res["ok"] is True
    assert commit_res["mode"] == "commit"
    assert commit_res["process_ids"] == [2001, 2002]
    assert len(ps_calls) == 1

    # Replay with same token rejected
    with pytest.raises(qpw.AdapterError) as exc_replay:
        qpw.handle_request(
            {
                "action": "create",
                "caller": CALLER_ZW,
                "arguments": dict(batch_args, commit=True, preview_token=token, note="重复提交测试"),
            }
        )
    assert exc_replay.value.code == "PREVIEW_ALREADY_USED"
    assert len(ps_calls) == 1


def test_preview_token_expiry_and_tampered_signature() -> None:
    tok, _ = qpw.mint_preview_token(
        action="create",
        caller=CALLER_ZW,
        operator="张伟",
        payload={"rows": []},
        now_ts=1_000_000,
    )
    with pytest.raises(qpw.AdapterError) as exc_exp:
        qpw.verify_and_consume_preview_token(
            tok,
            action="create",
            caller=CALLER_ZW,
            operator="张伟",
            payload={"rows": []},
            now_ts=1_000_000 + qpw.PREVIEW_TTL_SEC + 1,
        )
    assert exc_exp.value.code == "PREVIEW_EXPIRED"

    parts = tok.split(".")
    bad_sig = ".".join([parts[0], parts[1], parts[2], "0" * 24])
    with pytest.raises(qpw.AdapterError) as exc_sig:
        qpw.verify_and_consume_preview_token(
            bad_sig,
            action="create",
            caller=CALLER_ZW,
            operator="张伟",
            payload={"rows": []},
            now_ts=1_000_010,
        )
    assert exc_sig.value.code == "PREVIEW_INVALID"


# ---------------------------------------------------------------------------
# 6. Window 2 Repair: Attribution, 误判 Pass-Rate Restoration, Anti-TOCTOU
# ---------------------------------------------------------------------------


def test_repair_attribution_misjudge_and_concurrency_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    db_state = {"row": _sample_db_row(过程ID=1001, 生产数=100, 交检缺陷数=5, 不合格数=5, 合格数=95, 总合格数=95, 总合格率=95.0)}
    exec_calls: list[dict[str, Any]] = []

    def fake_lookup(**kwargs: Any) -> list[dict[str, Any]]:
        if kwargs.get("process_id") == 1001:
            return [dict(db_state["row"])]
        return []

    def fake_exec_repair(**kwargs: Any) -> dict[str, Any]:
        exec_calls.append(kwargs)
        updates = kwargs["updates"]
        before = {k: db_state["row"].get(k) for k in updates}
        db_state["row"].update(updates)
        after = {k: db_state["row"].get(k) for k in updates}
        return {
            "ok": True,
            "action": "repair",
            "mode": "commit",
            "committed": True,
            "process_id": kwargs["process_id"],
            "before": before,
            "after": after,
            "diff": [{"column": k, "before": before[k], "after": after[k]} for k in updates],
            "audit_log": "audit.jsonl",
        }

    monkeypatch.setattr(qpw, "lookup_process_rows", fake_lookup)
    monkeypatch.setattr(qpw, "execute_process_repair", fake_exec_repair)

    # Not found fails loud
    with pytest.raises(qpw.AdapterError) as exc_nf:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {"process_id": 9999, "repair_result": "更换电阻"},
            }
        )
    assert exc_nf.value.code == "PROCESS_RECORD_NOT_FOUND"

    # Primary cause sum > 交检缺陷数 fails loud
    with pytest.raises(qpw.AdapterError) as exc_sum:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {
                    "process_id": 1001,
                    "repair_result": "更换芯片",
                    "causes": {"贴片厂": 3, "原材料": 2, "误判": 1},
                },
            }
        )
    assert exc_sum.value.code == "CAUSE_SUM_EXCEEDS_DEFECTS"

    # Unknown cause column rejected
    with pytest.raises(qpw.AdapterError) as exc_col:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {
                    "process_id": 1001,
                    "repair_result": "更换芯片",
                    "causes": {"非法列": 1},
                },
            }
        )
    assert exc_col.value.code == "CAUSE_COLUMN_NOT_ALLOWED"

    # Valid dry-run with 误判=2, 贴片厂=1, 原材料=1 -> primary_sum=4, unallocated=1
    # 误判=2 restores 总合格数 = min(100, 100 - max(0, 5 - 2)) = 97, 总合格率 = 97.0
    repair_args = {
        "process_id": 1001,
        "repair_result": "更换U3电容，2台复测为误判",
        "repairer": "陈工",
        "material_model": "C-10uF",
        "recheck_date": "2026-12-11",
        "recheck_result": "合格",
        "recheck_inspector": "王芳",
        "causes": {"贴片厂": 1, "原材料": 1, "误判": 2, "基板返修": 1},
        "remark": "已闭环",
    }
    dry = qpw.handle_request({"action": "repair", "caller": CALLER_ZW, "arguments": repair_args})
    assert dry["ok"] is True
    assert dry["mode"] == "dry_run"
    assert dry["primary_cause_sum"] == 4
    assert dry["unallocated_defects"] == 1
    assert dry["updates"]["修理记录"] == 1
    assert dry["updates"]["总合格数"] == 97
    assert dry["updates"]["总合格率"] == 97.0
    assert dry["updates"]["贴片失效率"] == 1.0
    assert dry["updates"]["原材料失效率"] == 1.0
    assert dry["updates"]["基板人为失效率"] == 0.0
    assert dry["updates"]["装配人为失效率"] == 0.0
    assert dry["updates"]["原因不明率"] == 0.0
    assert dry["updates"]["基板返修"] == 1
    token = dry["preview_token"]

    # Simulate concurrent modification in DB between dry-run and commit -> PREVIEW_MISMATCH!
    db_state["row"]["备注"] = "他人并发修改"
    with pytest.raises(qpw.AdapterError) as exc_concurrent:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": dict(repair_args, commit=True, preview_token=token, note="张伟私聊确认维修回写"),
            }
        )
    assert exc_concurrent.value.code == "PREVIEW_MISMATCH"
    assert len(exec_calls) == 0

    # Restore DB state and commit cleanly
    db_state["row"]["备注"] = ""
    commit_res = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": dict(repair_args, commit=True, preview_token=token, note="张伟私聊确认维修回写"),
        }
    )
    assert commit_res["ok"] is True
    assert commit_res["mode"] == "commit"
    assert commit_res["after"]["修理记录"] == 1
    assert commit_res["after"]["总合格数"] == 97
    assert len(exec_calls) == 1


def test_repair_blocks_out_of_scope_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        qpw,
        "lookup_process_rows",
        lambda **kwargs: [_sample_db_row(过程ID=1002, 班组="未授权车间")],
    )
    with pytest.raises(qpw.AdapterError) as exc:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {"process_id": 1002, "repair_result": "更换电阻"},
            }
        )
    assert exc.value.code == "LINE_NOT_ALLOWED"


# ---------------------------------------------------------------------------
# 7. Framed PowerShell JSON Parsing
# ---------------------------------------------------------------------------


def test_parse_framed_ps_json_handles_noise_errors_and_truncation() -> None:
    good = 'warning line\nNUVO_PROC_JSON_START{"ok":true,"rows":[{"过程ID":1}]}NUVO_PROC_JSON_END\ntrailing'
    parsed = qpw.parse_framed_ps_json(good, "", 0)
    assert parsed["ok"] is True
    assert parsed["rows"][0]["过程ID"] == 1

    err_frame = 'NUVO_PROC_JSON_START{"ok":false,"error_code":"QMS_SQL_ERROR","error":"timeout"}NUVO_PROC_JSON_END'
    with pytest.raises(qpw.AdapterError) as exc_err:
        qpw.parse_framed_ps_json(err_frame, "", 1)
    assert exc_err.value.code == "QMS_SQL_ERROR"

    trunc = 'NUVO_PROC_JSON_START{"ok":true'
    with pytest.raises(qpw.AdapterError) as exc_trunc:
        qpw.parse_framed_ps_json(trunc, "", 0)
    assert exc_trunc.value.code == "QMS_PS_PARSE_ERROR"


# ---------------------------------------------------------------------------
# 8. PowerShell 5.1 File & SQL Security Invariants
# ---------------------------------------------------------------------------


def test_ps1_file_invariants() -> None:
    raw_bytes = PS1_PATH.read_bytes()
    # Exact single UTF-8 BOM
    assert raw_bytes.startswith(b"\xef\xbb\xbf<#"), "qms_process_exec.ps1 must start with exactly one UTF-8 BOM"

    text = raw_bytes.decode("utf-8-sig")

    # Stdin JSON via StreamReader + raw UTF-8 Stream output via shared _qms_exec_common.ps1
    assert "OpenStandardInput()" in text
    assert "_qms_exec_common.ps1" in text
    assert "Write-QmsUtf8Stdout" in text
    assert "[Console]::InputEncoding" not in text
    assert "NUVO_PROC_JSON_START" in text
    assert "NUVO_PROC_JSON_END" in text

    # Shared Append-QmsAuditLog must accept [System.Collections.IDictionary] (OrderedDictionary compatible!)
    common_text = (PS1_PATH.parent / "_qms_exec_common.ps1").read_text(encoding="utf-8-sig")
    assert "OpenStandardOutput()" in common_text
    assert "[System.Collections.IDictionary]" in common_text or "[object]$Entry" in common_text
    assert "GetTempPath" not in common_text

    # In-transaction TOCTOU check on expected_before
    assert "Normalize-SnapshotVal" in text
    assert "expected_before" in text
    assert 'Fail-Json -Code "PREVIEW_MISMATCH"' in text

    # Target NUVOSQL explicitly (never inherit default DB from qms-db.json)
    assert '"NUVOSQL"' in text
    assert 'Initial Catalog' in text

    # SQL Server 2000/2005 compatibility: no SqlDbType::Date (only DateTime), no CONVERT(date, ...)
    assert re.search(r"SqlDbType\]::Date\b", text) is None
    assert "CONVERT(date" not in text.lower()
    assert "[System.Data.SqlDbType]::DateTime" in text

    # Serializable transaction + non-IDENTITY PK allocation with TABLOCKX, HOLDLOCK
    assert "IsolationLevel]::Serializable" in text
    assert "SELECT ISNULL(MAX([过程ID]), 0) + 1 FROM dbo.[过程失效] WITH (TABLOCKX, HOLDLOCK)" in text
    assert "WITH (UPDLOCK, HOLDLOCK)" in text

    # Strict allowlists enforced in PS1; repair allowlist excludes header columns
    assert "$AllowedSelectColumns" in text
    assert "$AllowedInsertColumns" in text
    assert "$AllowedRepairColumns" in text
    repair_block_match = re.search(r"\$AllowedRepairColumns\s*=\s*\[ordered\]@\{(?P<body>.*?)\}", text, re.S)
    assert repair_block_match is not None
    repair_body = repair_block_match.group("body")
    for forbidden_header in ("过程ID", "生产日期", "班组", "生产工段", "失效类别", "产品型号", "录入人", "生产数"):
        assert f'"{forbidden_header}"' not in repair_body

    # PowerShell 5.1 trap: no unbraced `$var:` inside double-quoted strings (excluding scoped vars like $env:, $script:)
    unbraced = re.findall(r'"[^"\n]*\$(?!(?:env|script|global|local|private|using):)[A-Za-z_][A-Za-z0-9_]*:[^"\n]*"', text)
    assert unbraced == [], f"Found unbraced $var: inside double quotes: {unbraced}"


def test_repair_secondary_cause_bounds_and_rates_and_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _sample_db_row(
        过程ID=1010, 生产数=100, 交检缺陷数=4, 不合格数=4, 合格数=96, 总合格数=96, 总合格率=96.0, 修理记录=1, 贴片厂=1
    )
    monkeypatch.setattr(qpw, "lookup_process_rows", lambda **kw: [dict(row)])

    # Secondary cause > defect_qty blocked
    with pytest.raises(qpw.AdapterError) as exc_over:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {"process_id": 1010, "repair_result": "返修", "causes": {"电性能失效": 99}},
            }
        )
    assert exc_over.value.code == "CAUSE_SUM_EXCEEDS_DEFECTS"

    # Valid secondary cause recalculates corresponding rates and surfaces already_repaired warning + effective_primary
    dry = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {"process_id": 1010, "repair_result": "二次返修", "causes": {"基板返修": 2, "原材料": 1}},
        }
    )
    assert dry["ok"] is True
    assert dry["already_repaired"] is True
    assert dry["effective_primary"]["贴片厂"] == 1
    assert dry["effective_primary"]["原材料"] == 1
    assert dry["updates"]["基板返修合格率"] == 98.0
    assert any("已有修理记录" in w for w in dry["warnings"])
    assert dry["before_snapshot"]["班组"] == "二工段装配一"

    # Zero produced_qty fails loud when causes passed
    zero_row = _sample_db_row(过程ID=1011, 生产数=0, 交检缺陷数=2, 不合格数=2)
    monkeypatch.setattr(qpw, "lookup_process_rows", lambda **kw: [dict(zero_row)])
    with pytest.raises(qpw.AdapterError) as exc_zero:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {"process_id": 1011, "repair_result": "测试", "causes": {"原材料": 1}},
            }
        )
    assert exc_zero.value.code == "INVALID_ROW_STATE"


def test_strict_type_validation_and_duplicate_warnings_and_action_prefix() -> None:
    # Non-string note/date rejected
    with pytest.raises(qpw.AdapterError) as exc_note:
        qpw._validate_note(True)
    assert exc_note.value.code == "CONFIRM_NOTE_REQUIRED"

    with pytest.raises(qpw.AdapterError) as exc_yr:
        qpw._validate_date_ymd("production_date", "0026-12-12")
    assert exc_yr.value.code == "INVALID_ARG"

    # Machine insert 199/200 caps integer pass rate at 99 (not 100)
    rec = qpw.normalize_create_row(
        {
            "production_date": "2026-12-12",
            "line": "三工段",
            "category": "机插检验",
            "model": "M1",
            "produced_qty": 200,
            "defect_qty": 1,
            "inspector": "张春梅",
            "fault_phenomenon": "漏插",
        },
        operator="张伟",
    )
    assert rec["机插检验合格率"] == 99

    # Prefix stripped in _resolve_action
    assert qpw._resolve_action({"tool": "mcp__qms_process__qms_process_lookup"}) == "lookup"

    # Duplicate batch rows produce warning in dry-run
    row_arg = {
        "production_date": "2026-12-12",
        "line": "三工段",
        "category": "电性能检验",
        "model": "TPU250",
        "produced_qty": 10,
        "defect_qty": 0,
        "inspector": "张春梅",
    }
    dry_dup = qpw.handle_request({"action": "create", "caller": CALLER_ZW, "arguments": {"rows": [row_arg, dict(row_arg)]}})
    assert dry_dup["ok"] is True
    assert len(dry_dup["duplicate_warnings"]) == 1


def test_qms_executors_deadlock_retry_invariants() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    common_raw = (repo_root / "adapters/qms/_qms_exec_common.ps1").read_bytes()
    assert common_raw.startswith(b"\xef\xbb\xbf")
    common_txt = common_raw.decode("utf-8-sig")
    assert "function Test-QmsSqlDeadlock" in common_txt
    assert "$ex.Number -eq 1205" in common_txt
    assert r"\b1205\b" not in common_txt
    assert "150, 350, 750" in common_txt

    expected_calls = {
        "adapters/qms/qms_process_exec.ps1": 2,   # create, repair
        "adapters/qms/qms_qa_exec.ps1": 3,        # write, audit, update_draft
        "adapters/qms/qms_tracking_exec.ps1": 1,  # write
        "adapters/qms/qms_patrol_exec.ps1": 2,    # update_models, create
    }
    unbraced_colon_var = re.compile(r'"[^"\n]*\$[A-Za-z_][A-Za-z0-9_]*:[^"\n]*"')
    for rel, expected_count in expected_calls.items():
        raw = (repo_root / rel).read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf<#"), f"{rel} must have single UTF-8 BOM before <#"
        txt = raw.decode("utf-8-sig")
        assert "_qms_exec_common.ps1" in txt, f"{rel} must dot-source _qms_exec_common.ps1"
        assert txt.count("Test-QmsSqlDeadlock ") >= expected_count, rel
        assert "-not $committed -and $null -ne $tx -and $null -ne $tx.Connection" in txt, rel
        assert not unbraced_colon_var.search(txt), f"{rel} contains unbraced $var: inside double quotes"


def test_process_commit_requires_dm_only() -> None:
    sample_row = {
        "production_date": "2026-12-10",
        "line": "二工段装配一",
        "category": "电性能",
        "model": "M1",
        "produced_qty": 10,
        "defect_qty": 0,
        "inspector": "张春梅",
    }
    for bad_caller in (
        {"principal": "u:zhangwei", "contact_id": "wxid_zw", "accounts": {"qms": "张伟"}},
        {"principal": "u:zhangwei", "contact_id": "wxid_zw", "chat_type": "group", "accounts": {"qms": "张伟"}},
    ):
        with pytest.raises(qpw.AdapterError) as exc_create:
            qpw.handle_request({"action": "create", "caller": bad_caller, "arguments": {"rows": [sample_row], "commit": True}})
        assert exc_create.value.code == "DM_ONLY"
        with pytest.raises(qpw.AdapterError) as exc_repair:
            qpw.handle_request(
                {
                    "action": "repair",
                    "caller": bad_caller,
                    "arguments": {
                        "process_id": 1001,
                        "repaired_qty": 1,
                        "fault_type": "贴片失效",
                        "reason": "焊接不良",
                        "commit": True,
                    },
                }
            )
        assert exc_repair.value.code == "DM_ONLY"


def test_repair_clear_material_model_with_empty_string(monkeypatch: pytest.MonkeyPatch) -> None:
    existing_row = _sample_db_row(过程ID=1001, 班组="二工段装配一", 物料型号="V100")
    monkeypatch.setattr(qpw, "lookup_process_rows", lambda **kwargs: [dict(existing_row)])
    exec_calls: list[dict] = []

    def fake_exec(**kwargs: object) -> dict:
        exec_calls.append(dict(kwargs))
        updates = kwargs["updates"]
        assert isinstance(updates, dict)
        return {
            "ok": True,
            "before": {"物料型号": "V100"},
            "after": {"物料型号": updates.get("物料型号")},
            "diff": [{"column": "物料型号", "before": "V100", "after": updates.get("物料型号")}],
            "audit_log": "audit.jsonl",
        }

    monkeypatch.setattr(qpw, "execute_process_repair", fake_exec)

    # 1) Omitting material_model or passing None preserves existing value
    dry_omit = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {"process_id": 1001, "repair_result": "调整"},
        }
    )
    assert "物料型号" not in dry_omit["updates"]

    dry_none = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {"process_id": 1001, "repair_result": "调整", "material_model": None},
        }
    )
    assert "物料型号" not in dry_none["updates"]

    # 2) Explicit "" and whitespace-only strings clear 物料型号 to SQL NULL
    dry_ws = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {"process_id": 1001, "repair_result": "调整", "material_model": "   "},
        }
    )
    assert "物料型号" in dry_ws["updates"]
    assert dry_ws["updates"]["物料型号"] is None

    dry_empty = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {"process_id": 1001, "repair_result": "调整", "material_model": ""},
        }
    )
    assert "物料型号" in dry_empty["updates"]
    assert dry_empty["updates"]["物料型号"] is None
    assert {"column": "物料型号", "before": "V100", "after": None} in dry_empty["diff"]

    # 3) Commit consumes preview_token and passes {"物料型号": None} to executor
    commit_res = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {
                "process_id": 1001,
                "repair_result": "调整",
                "material_model": "",
                "commit": True,
                "preview_token": dry_empty["preview_token"],
                "note": "王晓连确认清空物料型号",
            },
        }
    )
    assert commit_res["ok"] is True
    assert len(exec_calls) == 1
    assert "物料型号" in exec_calls[0]["updates"]
    assert exec_calls[0]["updates"]["物料型号"] is None
    assert commit_res["after"]["物料型号"] is None


def test_repair_single_segment_only_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    existing_row = _sample_db_row(过程ID=1001, 班组="二工段装配一", 段落="", 修理记录=0, 交检缺陷数=0)
    monkeypatch.setattr(qpw, "lookup_process_rows", lambda **kwargs: [dict(existing_row)])
    exec_calls: list[dict] = []

    def fake_exec(**kwargs: object) -> dict:
        exec_calls.append(dict(kwargs))
        return {
            "ok": True,
            "before": {"段落": ""},
            "after": {"段落": kwargs["updates"]["段落"]},
            "diff": [{"column": "段落", "before": "", "after": kwargs["updates"]["段落"]}],
            "audit_log": "audit.jsonl",
        }

    monkeypatch.setattr(qpw, "execute_process_repair", fake_exec)

    # 1) Segment-only update does NOT mark 修理记录=1 and omits irrelevant repair warnings
    dry = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {"process_id": 1001, "segment": "12.2"},
        }
    )
    assert dry["ok"] is True
    assert dry["updates"] == {"段落": "12.2"}
    assert "修理记录" not in dry["updates"]
    assert "warnings" not in dry
    assert dry["before_snapshot"]["段落"] is None
    assert "未改动 修理记录" in dry["status_hint"]

    commit_res = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {
                "process_id": 1001,
                "segment": "12.2",
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "王晓连确认补填段落12.2",
            },
        }
    )
    assert commit_res["ok"] is True
    assert len(exec_calls) == 1
    assert exec_calls[0]["updates"] == {"段落": "12.2"}
    assert "修理记录" not in exec_calls[0]["updates"]
    assert "未改动 修理记录" in commit_res["status_hint"]

    # 2) Passing repair-only fields without repair_result -> INVALID_ARG
    for bad_args in (
        {"process_id": 1001, "repairer": "张三"},
        {"process_id": 1001, "causes": {"原材料": 1}},
        {"process_id": 1001, "segment": "12.2", "repairer": "张三"},
        {"process_id": 1001, "segment": "12.2", "material_model": ""},
    ):
        with pytest.raises(qpw.AdapterError) as exc_info:
            qpw.handle_request({"action": "repair", "caller": CALLER_ZW, "arguments": bad_args})
        assert exc_info.value.code == "INVALID_ARG"

    # 3) Missing both repair_result and segment -> INVALID_ARG
    with pytest.raises(qpw.AdapterError) as exc_info:
        qpw.handle_request({"action": "repair", "caller": CALLER_ZW, "arguments": {"process_id": 1001}})
    assert exc_info.value.code == "INVALID_ARG"

    # 4) Missing both process_id and process_ids -> INVALID_ARG
    with pytest.raises(qpw.AdapterError) as exc_info:
        qpw.handle_request({"action": "repair", "caller": CALLER_ZW, "arguments": {"segment": "12.2"}})
    assert exc_info.value.code == "INVALID_ARG"

    # 5) PS1 repair allowlist contains 段落
    ps_src = (Path(qpw.__file__).resolve().parent / "qms_process_exec.ps1").read_text(encoding="utf-8")
    assert '"段落"' in ps_src.split("$AllowedRepairColumns", 1)[1].split("}", 1)[0]


def test_repair_batch_segment_backfill_and_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    rows_by_id = {
        116086: _sample_db_row(过程ID=116086, 班组="二工段装配一", 段落="", 修理记录=0),
        116087: _sample_db_row(过程ID=116087, 班组="二工段装配二", 段落="", 修理记录=0),
    }

    lookup_calls: list[list[int]] = []

    def fake_lookup_batch(process_ids: list[int]) -> list[dict]:
        lookup_calls.append(list(process_ids))
        return [dict(rows_by_id[pid]) for pid in process_ids if pid in rows_by_id]

    monkeypatch.setattr(qpw, "lookup_process_rows_batch", fake_lookup_batch)
    batch_calls: list[dict] = []

    def fake_batch_exec(**kwargs: object) -> dict:
        batch_calls.append(dict(kwargs))
        return {
            "ok": True,
            "process_ids": kwargs["process_ids"],
            "row_count": len(kwargs["process_ids"]),
            "rows": [
                {"process_id": pid, "before": {"段落": ""}, "after": {"段落": "12.2"}}
                for pid in kwargs["process_ids"]
            ],
            "audit_log": "audit.jsonl",
        }

    monkeypatch.setattr(qpw, "execute_process_repair_batch", fake_batch_exec)

    # Dry-run batch (dedup preserves order, single batched lookup call)
    dry = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {"process_ids": [116086, 116087, 116086], "segment": "12.2"},
        }
    )
    assert dry["ok"] is True
    assert dry["mode"] == "dry_run"
    assert dry["process_ids"] == [116086, 116087]
    assert dry["row_count"] == 2
    assert len(lookup_calls) == 1
    assert lookup_calls[0] == [116086, 116087]
    assert dry["updates"] == {"段落": "12.2"}
    assert "修理记录" not in dry["updates"]
    assert dry["rows_preview"][0]["before_segment"] == ""
    assert dry["rows_preview"][0]["after_segment"] == "12.2"
    assert dry["preview_token"].startswith("pproc.")

    # Tampered before_snapshot must fail closed with PREVIEW_MISMATCH
    rows_by_id[116087]["段落"] = "11.9"
    with pytest.raises(qpw.AdapterError) as exc_mismatch:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {
                    "process_ids": [116086, 116087],
                    "segment": "12.2",
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "王晓连确认批量补填段落12.2",
                },
            }
        )
    assert exc_mismatch.value.code == "PREVIEW_MISMATCH"
    assert batch_calls == []

    # Restore and re-run dry-run + commit
    rows_by_id[116087]["段落"] = ""
    dry2 = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {"process_ids": [116086, 116087], "segment": "12.2"},
        }
    )
    commit_res = qpw.handle_request(
        {
            "action": "repair",
            "caller": CALLER_ZW,
            "arguments": {
                "process_ids": [116086, 116087],
                "segment": "12.2",
                "commit": True,
                "preview_token": dry2["preview_token"],
                "note": "王晓连确认批量补填段落12.2",
            },
        }
    )
    assert commit_res["ok"] is True
    assert commit_res["mode"] == "commit"
    assert commit_res["row_count"] == 2
    assert len(batch_calls) == 1
    assert batch_calls[0]["updates"] == {"段落": "12.2"}
    assert set(batch_calls[0]["expected_before_by_id"].keys()) == {"116086", "116087"}

    # Missing record fails closed
    with pytest.raises(qpw.AdapterError) as exc_missing:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {"process_ids": [116086, 999999], "segment": "12.2"},
            }
        )
    assert exc_missing.value.code == "PROCESS_RECORD_NOT_FOUND"

    # Disallowed line fails closed
    rows_by_id[116087]["班组"] = "一工段"
    with pytest.raises(qpw.AdapterError) as exc_line:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {"process_ids": [116086, 116087], "segment": "12.2"},
            }
        )
    assert exc_line.value.code == "LINE_NOT_ALLOWED"
    rows_by_id[116087]["班组"] = "二工段装配二"

    # Mixing process_ids with repair_result or process_id fails closed
    with pytest.raises(qpw.AdapterError) as exc_mix1:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {"process_ids": [116086], "segment": "12.2", "repair_result": "ok"},
            }
        )
    assert exc_mix1.value.code == "INVALID_ARG"

    with pytest.raises(qpw.AdapterError) as exc_mix2:
        qpw.handle_request(
            {
                "action": "repair",
                "caller": CALLER_ZW,
                "arguments": {"process_id": 116086, "process_ids": [116086], "segment": "12.2"},
            }
        )
    assert exc_mix2.value.code == "INVALID_ARG"
