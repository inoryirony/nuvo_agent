"""Comprehensive tests for Option C two-stage ERP PO batch confirm (TC-01 .. TC-14)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("workflows.aide.helpers.preview_token")

from adapters._two_phase import AdapterError
from adapters.erp import erp_po_confirm as mod, erp_service

_policy_mod = pytest.importorskip("workflows.aide.policy")
PolicyEngine = _policy_mod.PolicyEngine

REPO_ROOT = Path(__file__).resolve().parents[1]


def _caller(
    *,
    principal: str = "yaohu",
    contact_id: str = "dws:yaohu-uid",
    chat_type: str = "dm",
    run_id: str = "run-turn-1",
    accounts: dict[str, Any] | None = None,
    synthetic: bool = False,
) -> dict[str, Any]:
    erp_map = (
        {"newnuvo": "yh", "nuvo": "yh", "maixu": "yh", "hangka": "yh"}
        if accounts is None
        else accounts
    )
    caller: dict[str, Any] = {
        "principal": principal,
        "contact_id": contact_id,
        "chat_type": chat_type,
        "run_id": run_id,
        "accounts": {"erp": erp_map} if erp_map is not None else {},
    }
    if synthetic:
        caller["synthetic"] = True
    return caller


def _hdr_row(
    po_no: str,
    *,
    client_no: str = "C001",
    supplier_name: str = "苏州示例电子有限公司",
    stock_date: str = "2026-12-15",
    delivery_date: str = "2027-02-01",
    stock_man: str = "姚虎",
    make_man: str = "姚虎",
    make_date: str = "2026-12-15 09:00:00",
    ok_man: str = "",
    ok_date: str = "",
    status: str = "新单",
    remark: str = "",
    line_count: int = 1,
    total_amount: str = "40680.00",
    total_qty: str = "5000",
) -> str:
    return (
        f"NUVO_PO_HDR~{po_no}~{client_no}~{supplier_name}~{stock_date}~{delivery_date}"
        f"~{stock_man}~{make_man}~{make_date}~{ok_man}~{ok_date}~{status}~{remark}"
        f"~{line_count}~{total_amount}~{total_qty}~END"
    )


def _line_row(
    po_no: str,
    *,
    record: int = 1,
    item_no: str = "10203040",
    item_name: str = "精密连接器",
    xhgg: str = "NV-5000",
    unit: str = "PCS",
    amount: str = "5000",
    price: str = "7.20",
    price_tax: str = "8.136",
    sum_money: str = "40680.00",
    delivery_date: str = "2027-02-01",
    status: str = "新单",
) -> str:
    return (
        f"NUVO_PO_LINE~{po_no}~{record}~{item_no}~{item_name}~{xhgg}~{unit}"
        f"~{amount}~{price}~{price_tax}~{sum_money}~{delivery_date}~{status}~END"
    )


class _FakeErpBackend:
    """In-memory fake ERP query + po-confirm backend modeling 4 company DBs."""

    def __init__(self) -> None:
        self.perms: dict[str, set[str]] = {
            "newnuvo": {"010707", "010708"},
            "nuvo": {"010707", "010708"},
            "maixu": {"010707", "010708"},
            "hangka": {"010707", "010708"},
        }
        self.headers: dict[str, list[dict[str, Any]]] = {
            "newnuvo": [
                {
                    "po_no": "2026003341",
                    "supplier_name": "苏州华星电子",
                    "delivery_date": "2027-02-01",
                    "status": "新单",
                    "line_count": 1,
                    "total_amount": "40680.00",
                    "total_qty": "5000",
                },
                {
                    "po_no": "2026003342",
                    "supplier_name": "宁波精密五金",
                    "status": "新单",
                    "line_count": 2,
                    "total_amount": "30123.60",
                    "total_qty": "1200",
                },
                {
                    "po_no": "2026003343",
                    "status": "新单",
                    "line_count": 1,
                    "total_amount": "20000.00",
                    "total_qty": "400",
                },
                {
                    "po_no": "2026003344",
                    "status": "新单",
                    "line_count": 3,
                    "total_amount": "30000.00",
                    "total_qty": "600",
                },
                {
                    "po_no": "2026003345",
                    "status": "新单",
                    "line_count": 1,
                    "total_amount": "25000.00",
                    "total_qty": "500",
                },
                {
                    "po_no": "2026003346",
                    "status": "新单",
                    "line_count": 2,
                    "total_amount": "35000.00",
                    "total_qty": "700",
                },
                {
                    "po_no": "2026003347",
                    "status": "新单",
                    "line_count": 1,
                    "total_amount": "30000.00",
                    "total_qty": "300",
                },
                # 0-line orphan shells (2023)
                {"po_no": "2023000001", "status": "新单", "line_count": 0, "total_amount": "0.00", "total_qty": "0"},
                {"po_no": "2023000002", "status": "新单", "line_count": 0, "total_amount": "0.00", "total_qty": "0"},
                {"po_no": "2023000003", "status": "新单", "line_count": 0, "total_amount": "0.00", "total_qty": "0"},
                # Stage 2 PO (采购员确认)
                {
                    "po_no": "2026002901",
                    "supplier_name": "无锡微电子",
                    "status": "采购员确认",
                    "ok_man": "",
                    "line_count": 2,
                    "total_amount": "15200.00",
                    "total_qty": "200",
                },
            ],
            "nuvo": [],
            "maixu": [],
            "hangka": [
                {
                    "po_no": "2026000129",
                    "supplier_name": "杭州航卡供应链",
                    "status": "新单",
                    "line_count": 1,
                    "total_amount": "2431.25",
                    "total_qty": "250",
                },
                {"po_no": "2023000099", "status": "新单", "line_count": 0, "total_amount": "0.00", "total_qty": "0"},
            ],
        }
        self.lines: dict[tuple[str, str], list[dict[str, Any]]] = {
            ("newnuvo", "2026003341"): [
                {
                    "record": 1,
                    "item_no": "10203040",
                    "item_name": "精密连接器",
                    "xhgg": "NV-5000",
                    "unit": "PCS",
                    "amount": "5000",
                    "price": "7.20",
                    "price_tax": "8.136",
                    "sum_money": "40680.00",
                    "delivery_date": "2027-02-01",
                    "status": "新单",
                }
            ],
            ("newnuvo", "2026002901"): [
                {"record": 1, "item_no": "20010001", "amount": "100", "price_tax": "76.00", "sum_money": "7600.00"},
                {"record": 2, "item_no": "20010002", "amount": "100", "price_tax": "76.00", "sum_money": "7600.00"},
            ],
        }
        self.session_calls: list[tuple[str, str]] = []
        self.query_session_files: list[Path | None] = []
        self.query_sqls: list[tuple[str, str]] = []
        self.exec_calls: list[dict[str, Any]] = []
        self.exec_override: Any = None

    def ensure_session(self, tmp_path: Path):
        def _fn(bh: str, db: str) -> Path:
            self.session_calls.append((bh, db))
            return tmp_path / f"erp-{bh}-{db}.json"

        return _fn

    def query(self, sf: Path | None, db: str, sql: str) -> str:
        self.query_session_files.append(sf)
        self.query_sqls.append((db, sql))
        if "NUVO_PO_PERM~" in sql:
            perm_lines = [f"NUVO_PO_PERM~{c}~END" for c in sorted(self.perms.get(db, set()))]
            perm_lines.append("NUVO_PO_PERM_DONE~END")
            return "\n".join(perm_lines)
        if "NUVO_PO_HDR~" in sql:
            rows = self.headers.get(db, [])
            out: list[str] = []
            want_new = mod.sql_ascii_expr("新单") in sql
            want_buyer = mod.sql_ascii_expr("采购员确认") in sql
            exclude_empty = "ISNULL(da.line_count, 0) > 0" in sql
            for h in rows:
                if exclude_empty and h["line_count"] <= 0:
                    continue
                if "LTRIM(RTRIM(m.stock_no)) IN (" in sql and f"'{h['po_no']}'" not in sql:
                    continue
                if "LTRIM(RTRIM(ISNULL(m.status,''))) IN (" in sql:
                    allowed: set[str] = set()
                    if want_new:
                        allowed.add("新单")
                    if want_buyer:
                        allowed.add("采购员确认")
                    if h["status"] not in allowed:
                        continue
                out.append(_hdr_row(**h))
            out.append("NUVO_PO_HDR_DONE~END")
            return "\n".join(out)
        if "NUVO_PO_LINE~" in sql:
            out_lines: list[str] = []
            for (l_db, po_no), lns in self.lines.items():
                if l_db != db:
                    continue
                if f"'{po_no}'" in sql:
                    for ln in lns:
                        out_lines.append(_line_row(po_no, **ln))
            out_lines.append("NUVO_PO_LINE_DONE~END")
            return "\n".join(out_lines)
        return ""

    def exec(self, subcmd: str, args: list[str]) -> str:
        assert subcmd == "tx-plan"
        plan_path = Path(args[args.index("-PlanFile") + 1])
        db = args[args.index("-Database") + 1]
        commit = "-Commit" in args
        plan_doc = json.loads(plan_path.read_text(encoding="utf-8"))
        assert plan_doc["op"] == "po-confirm"
        menu = plan_doc["menu_cdbhs"]
        assert len(menu) == 1 and menu[0] in ("010707", "010708")
        stage = "buyer_confirm" if menu[0] == "010707" else "audit_confirm"
        stmts_joined = "\n".join(plan_doc["stmts"])
        m_in = re.search(r"WHERE stock_no IN \(([^)]+)\)", stmts_joined)
        assert m_in is not None
        po_nos = re.findall(r"'([^']+)'", m_in.group(1))
        m_exp = re.search(
            r"HAVING COUNT\(\*\)=(\d+)\s+AND CAST\(ISNULL\(SUM\(COALESCE\(sum_money, money, 0\)\), 0\) AS decimal\(18,2\)\)=CAST\(([0-9.]+) AS decimal\(18,2\)\)\s+AND CAST\(ISNULL\(SUM\(ISNULL\(amount, 0\)\), 0\) AS decimal\(18,4\)\)=CAST\(([0-9.]+) AS decimal\(18,4\)\)",
            stmts_joined,
        )
        payload: dict[str, Any] = {
            "stage": stage,
            "po_nos": po_nos,
            "note": plan_doc.get("note", ""),
        }
        if m_exp:
            payload["expected_line_count"] = int(m_exp.group(1))
            payload["expected_total_amount"] = m_exp.group(2)
            payload["expected_total_qty"] = m_exp.group(3)
        self.exec_calls.append({"subcmd": subcmd, "args": list(args), "db": db, "commit": commit, "payload": payload, "plan": plan_doc})
        if self.exec_override is not None:
            return self.exec_override(db=db, commit=commit, payload=payload)

        spec = mod.STAGE_SPECS[stage]
        by_no = {h["po_no"]: h for h in self.headers.get(db, [])}
        marker = "[committed]" if commit else "[dry-run]"
        lines = [marker]
        for po_no in payload["po_nos"]:
            hdr = by_no[po_no]
            ok_man = "姚虎" if spec.updates_ok_man else hdr.get("ok_man", "")
            d_total = hdr["line_count"]
            if commit:
                hdr["status"] = spec.to_status
                if spec.updates_ok_man:
                    hdr["ok_man"] = ok_man
            lines.append(f"NUVO_PO_CONFIRM_ROW~{po_no}~{spec.to_status}~{ok_man}~{d_total}~{d_total}~END")
        return "\n".join(lines)


@pytest.fixture()
def env_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-secret-po-confirm-123456")
    monkeypatch.setenv("NUVO_ERP_PO_CONFIRM_USED_STORE", str(tmp_path / "used.json"))
    monkeypatch.setenv("NUVO_ERP_PO_CONFIRM_MINTED_STORE", str(tmp_path / "minted.json"))
    monkeypatch.setenv("NUVO_ERP_PO_CONFIRM_AUDIT_LOG", str(tmp_path / "po-confirm-audit.jsonl"))
    return tmp_path


# ---------------------------------------------------------------------------
# TC-01: Read-only multi-DB list & filters
# ---------------------------------------------------------------------------


def test_tc01_list_all_dbs_excludes_empty_by_default_and_reports_permissions(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    res = mod.handle_request(
        {"action": "erp_po_confirm_list", "arguments": {}, "caller": _caller()},
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
    )
    assert res["ok"] is True
    assert res["stage"] == "buyer_confirm"
    assert res["databases_queried"] == ["newnuvo", "nuvo", "maixu", "hangka"]
    assert res["summary"]["by_db"]["newnuvo"]["po_count"] == 7
    assert res["summary"]["by_db"]["newnuvo"]["total_amount"] == "210803.60"
    assert res["summary"]["by_db"]["hangka"]["po_count"] == 1
    assert res["summary"]["by_db"]["hangka"]["total_amount"] == "2431.25"
    assert res["summary"]["by_db"]["nuvo"]["po_count"] == 0
    assert res["summary"]["by_db"]["maixu"]["po_count"] == 0
    assert res["summary"]["total_po_count"] == 8
    assert res["summary"]["total_amount"] == "213234.85"
    assert res["caller_permissions"]["newnuvo"] == {"buyer_confirm": True, "audit_confirm": True}

    # include_empty=True surfaces the 0-line orphan shells
    res_all = mod.handle_request(
        {"action": "erp_po_confirm_list", "arguments": {"db": "newnuvo", "include_empty": True}, "caller": _caller()},
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
    )
    assert res_all["summary"]["total_po_count"] == 10

    # stage="audit_confirm" + include_lines=True
    res_s2 = mod.handle_request(
        {
            "action": "erp_po_confirm_list",
            "arguments": {"db": "newnuvo", "stage": "audit_confirm", "include_lines": True},
            "caller": _caller(),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
    )
    assert res_s2["summary"]["total_po_count"] == 1
    assert res_s2["orders"][0]["po_no"] == "2026002901"
    assert len(res_s2["orders"][0]["lines"]) == 2


# ---------------------------------------------------------------------------
# TC-02: Gateway PolicyEngine whitelist + unbound caller + live xt_yhqx denial
# ---------------------------------------------------------------------------


def test_tc02_permissions_gateway_unbound_and_live_xt_yhqx(env_setup: Path) -> None:
    raw_perms = json.loads((REPO_ROOT / "config" / "permissions.example.json").read_text(encoding="utf-8"))
    engine = PolicyEngine.from_dict(raw_perms)
    lock = raw_perms["locks"]["erp_po_confirm"]
    assert lock["tools"] == ["mcp__erp__erp_po_confirm"]
    assert lock["allow_groups"] == []
    assert lock["allow_synthetic"] is False
    assert "role:erp_po_confirm" in lock["allow"]
    assert "mcp__erp__erp_po_confirm_list" in raw_perms["locks"]["erp_read"]["tools"]

    # Non-whitelist user (op_reader_example) can list (erp_read) but cannot confirm (erp_po_confirm)
    reader_uid = raw_perms["identities"]["op_reader_example"]["ids"][0].split(":", 1)[1]
    reader_dm = engine.evaluate(channel="dws", conversation_id="dm-r", chat_type="dm", speaker_id=reader_uid)
    assert "erp_read" in reader_dm.unlocked_locks
    assert "erp_po_confirm" in reader_dm.locked_locks

    # Whitelisted admin_primary can confirm in DM, denied in group/synthetic
    admin_uid = raw_perms["identities"]["admin_primary"]["ids"][0].split(":", 1)[1]
    admin_dm = engine.evaluate(channel="dws", conversation_id="dm-a", chat_type="dm", speaker_id=admin_uid)
    assert "erp_po_confirm" in admin_dm.unlocked_locks
    admin_grp = engine.evaluate(channel="dws", conversation_id="grp-1", chat_type="group", speaker_id=admin_uid)
    assert "erp_po_confirm" in admin_grp.locked_locks
    admin_syn = engine.evaluate(
        channel="dws", conversation_id="dm-a", chat_type="dm", speaker_id=admin_uid, synthetic=True
    )
    assert "erp_po_confirm" in admin_syn.locked_locks

    # Unbound caller rejected before ERP session
    erp = _FakeErpBackend()
    with pytest.raises(AdapterError) as exc_unbound:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
                "caller": _caller(accounts={}),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
        )
    assert exc_unbound.value.code == "UNBOUND_ERP_ACCOUNT"
    assert erp.exec_calls == []

    # Live xt_yhqx missing 010707 / 010708 -> NO_PERMISSION
    erp.perms["newnuvo"] = {"010707"}  # has Stage 1 only, lacks Stage 2 (010708)
    with pytest.raises(AdapterError) as exc_noperm:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026002901"],
                    "stage": "audit_confirm",
                    "commit": False,
                },
                "caller": _caller(),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
        )
    assert exc_noperm.value.code == "NO_PERMISSION"
    assert erp.exec_calls == []


# ---------------------------------------------------------------------------
# TC-03 & TC-04 & Option C Stage 2: Dry-run + Single commit (both stages)
# ---------------------------------------------------------------------------


def test_tc03_tc04_single_po_dry_run_and_stage1_commit(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
            "caller": _caller(run_id="turn-1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700000000,
    )
    assert dry["ok"] is True
    assert dry["mode"] == "dry_run"
    assert dry["stage"] == "buyer_confirm"
    assert dry["menu_cdbh"] == "010707"
    assert dry["from_status"] == "新单"
    assert dry["to_status"] == "采购员确认"
    assert dry["preview_token"].startswith("ppoc.")
    assert dry["summary"] == {"po_count": 1, "line_count": 1, "total_amount": "40680.00"}
    assert len(dry["orders"][0]["lines"]) == 1
    ln = dry["orders"][0]["lines"][0]
    assert (ln["amount"], ln["price_tax"], ln["sum_money"], ln["delivery_date"]) == (
        "5000",
        "8.136",
        "40680.00",
        "2027-02-01",
    )
    assert erp.exec_calls[0]["commit"] is False
    assert "-Commit" not in erp.exec_calls[0]["args"]
    assert erp.exec_calls[0]["payload"] == {
        "stage": "buyer_confirm",
        "po_nos": ["2026003341"],
        "expected_line_count": 1,
        "expected_total_amount": "40680.00",
        "expected_total_qty": "5000.0000",
        "note": "",
    }

    # Second turn commit
    committed = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {
                "db": "newnuvo",
                "po_nos": ["2026003341"],
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "姚虎确认提交一阶段复核",
            },
            "caller": _caller(run_id="turn-2"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700000030,
    )
    assert committed["ok"] is True
    assert committed["mode"] == "committed"
    assert committed["orders"][0]["to_status"] == "采购员确认"
    assert committed["orders"][0]["verified_ok_man"] == ""
    assert erp.exec_calls[1]["commit"] is True
    assert "-Commit" in erp.exec_calls[1]["args"]
    assert erp.exec_calls[1]["payload"]["note"] == "姚虎确认提交一阶段复核"
    # Verify note is NEVER passed as a raw CLI flag
    assert "-Note" not in erp.exec_calls[1]["args"]


def test_option_c_stage2_audit_confirm_end_to_end(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    # Stage 2 rejects 新单 with STATUS_MISMATCH (distinct from Stage 1's STATUS_NOT_NEW)
    with pytest.raises(AdapterError) as exc_s2_new:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "stage": "audit_confirm",
                    "commit": False,
                },
                "caller": _caller(run_id="turn-s2-bad"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
        )
    assert exc_s2_new.value.code == "STATUS_MISMATCH"

    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {
                "db": "newnuvo",
                "po_nos": ["2026002901"],
                "stage": "audit_confirm",
                "commit": False,
            },
            "caller": _caller(run_id="turn-s2-1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700000100,
    )
    assert dry["menu_cdbh"] == "010708"
    assert dry["from_status"] == "采购员确认"
    assert dry["to_status"] == "已确认"

    res = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {
                "db": "newnuvo",
                "po_nos": ["2026002901"],
                "stage": "audit_confirm",
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "姚虎二阶段终审确认生效",
            },
            "caller": _caller(run_id="turn-s2-2"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700000120,
    )
    assert res["mode"] == "committed"
    assert res["orders"][0]["to_status"] == "已确认"
    assert res["orders"][0]["verified_ok_man"] == "姚虎"
    assert res["orders"][0]["detail_matched"] == 2


# ---------------------------------------------------------------------------
# TC-05, TC-06, TC-07, TC-08, TC-09, TC-10
# ---------------------------------------------------------------------------


def test_tc05_tampered_po_nos_and_invalid_note_rejected(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
            "caller": _caller(run_id="t1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700000000,
    )
    # Missing/short note -> NOTE_REQUIRED
    for bad_note in (None, "", "ok", "同意"):
        with pytest.raises(AdapterError) as exc_note:
            mod.handle_request(
                {
                    "action": "erp_po_confirm",
                    "arguments": {
                        "db": "newnuvo",
                        "po_nos": ["2026003341"],
                        "commit": True,
                        "preview_token": dry["preview_token"],
                        "note": bad_note,
                    },
                    "caller": _caller(run_id="t2"),
                },
                ensure_session_fn=erp.ensure_session(env_setup),
                query_fn=erp.query,
                exec_fn=erp.exec,
                now_ts=1700000020,
            )
        assert exc_note.value.code == "NOTE_REQUIRED"

    # Tampered po_nos -> PREVIEW_MISMATCH
    with pytest.raises(AdapterError) as exc_tamper:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341", "2026003342"],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "姚虎确认通过",
                },
                "caller": _caller(run_id="t2"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700000020,
        )
    assert exc_tamper.value.code == "PREVIEW_MISMATCH"
    assert len(erp.exec_calls) == 1  # only the dry-run


def test_tc06_token_reuse_and_expiry_fast_fail_before_erp_login(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
            "caller": _caller(run_id="t1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700000000,
    )
    # Expired (>300s) fast-fails BEFORE ensure_session
    sessions_before = len(erp.session_calls)
    with pytest.raises(AdapterError) as exc_exp:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "超时确认测试",
                },
                "caller": _caller(run_id="t2"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700000305,
        )
    assert exc_exp.value.code == "PREVIEW_EXPIRED"
    assert len(erp.session_calls) == sessions_before

    # Consume once cleanly, then replay -> PREVIEW_REUSED before ensure_session
    mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {
                "db": "newnuvo",
                "po_nos": ["2026003341"],
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "姚虎首次正式确认",
            },
            "caller": _caller(run_id="t2"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700000020,
    )
    sessions_after = len(erp.session_calls)
    with pytest.raises(AdapterError) as exc_reuse:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "姚虎重复提交测试",
                },
                "caller": _caller(run_id="t3"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700000040,
        )
    assert exc_reuse.value.code == "PREVIEW_ALREADY_USED"
    assert len(erp.session_calls) == sessions_after


def test_tc07_concurrent_manual_modification_triggers_preview_mismatch(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
            "caller": _caller(run_id="t1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700000000,
    )
    # Concurrent manual audit in desktop ERP
    erp.headers["newnuvo"][0]["status"] = "已确认"
    erp.headers["newnuvo"][0]["ok_man"] = "马凌良"
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "姚虎确认通过",
                },
                "caller": _caller(run_id="t2"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700000025,
        )
    assert exc.value.code == "PREVIEW_MISMATCH"
    assert len(erp.exec_calls) == 1  # commit never executed


def test_tc08_mixed_batch_with_already_confirmed_po_rejected(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {"db": "newnuvo", "po_nos": ["2026003341", "2026002901"], "commit": False},
                "caller": _caller(run_id="t1"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
        )
    assert exc.value.code == "STATUS_NOT_NEW"
    assert exc.value.details is not None
    assert exc.value.details["mismatched"] == [{"po_no": "2026002901", "status": "采购员确认", "ok_man": ""}]
    assert erp.exec_calls == []


def test_tc09_nonexistent_po_and_empty_po_rejected_atomically(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    with pytest.raises(AdapterError) as exc_missing:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {"db": "newnuvo", "po_nos": ["2026003341", "9999999999"], "commit": False},
                "caller": _caller(run_id="t1"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
        )
    assert exc_missing.value.code == "PO_NOT_FOUND"
    assert exc_missing.value.details is not None
    assert exc_missing.value.details["missing_po_nos"] == ["9999999999"]
    assert erp.exec_calls == []

    # 0-line orphan shell rejected
    with pytest.raises(AdapterError) as exc_empty:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {"db": "newnuvo", "po_nos": ["2023000001"], "commit": False},
                "caller": _caller(run_id="t1"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
        )
    assert exc_empty.value.code == "EMPTY_PO_LINES"
    assert erp.exec_calls == []


def test_tc10_same_turn_commit_and_group_chat_commit_blocked_before_login(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
            "caller": _caller(run_id="same-run-id"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700000000,
    )
    sessions_before = len(erp.session_calls)
    with pytest.raises(AdapterError) as exc_same:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "同轮提交应拦截",
                },
                "caller": _caller(run_id="same-run-id"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700000005,
        )
    assert exc_same.value.code == "SAME_TURN_COMMIT_FORBIDDEN"
    assert len(erp.session_calls) == sessions_before

    # Group chat commit blocked before login
    with pytest.raises(AdapterError) as exc_grp:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "群聊提交应拦截",
                },
                "caller": _caller(chat_type="group", run_id="other-run"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700000010,
        )
    assert exc_grp.value.code == "DM_ONLY"
    assert len(erp.session_calls) == sessions_before


# ---------------------------------------------------------------------------
# TC-11 & TC-12: Batch commit 8 POs (newnuvo 7 + hangka 1) + Audit JSONL
# ---------------------------------------------------------------------------


def test_tc11_tc12_batch_commit_8_pos_across_2_dbs_and_audit_jsonl(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    newnuvo_pos = [f"202600334{i}" for i in range(1, 8)]

    dry_nn = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": newnuvo_pos, "commit": False},
            "caller": _caller(run_id="b-1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700001000,
    )
    assert dry_nn["summary"] == {"po_count": 7, "line_count": 11, "total_amount": "210803.60"}

    res_nn = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {
                "db": "newnuvo",
                "po_nos": newnuvo_pos,
                "commit": True,
                "preview_token": dry_nn["preview_token"],
                "note": "姚虎批量确认 newnuvo 7张新单",
            },
            "caller": _caller(run_id="b-2"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700001030,
    )
    assert res_nn["mode"] == "committed"
    assert res_nn["summary"]["total_amount"] == "210803.60"

    dry_hk = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "hangka", "po_nos": ["2026000129"], "commit": False},
            "caller": _caller(run_id="b-3"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700001040,
    )
    res_hk = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {
                "db": "hangka",
                "po_nos": ["2026000129"],
                "commit": True,
                "preview_token": dry_hk["preview_token"],
                "note": "姚虎确认 hangka 采购单 2026000129",
            },
            "caller": _caller(run_id="b-4"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700001060,
    )
    assert res_hk["mode"] == "committed"
    assert res_hk["summary"] == {"po_count": 1, "line_count": 1, "total_amount": "2431.25"}

    # Verify TC-12 audit JSONL completeness
    audit_path = env_setup / "po-confirm-audit.jsonl"
    lines = [json.loads(ln) for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    rec1, rec2 = lines
    assert rec1["database"] == "newnuvo"
    assert rec1["stage"] == "buyer_confirm"
    assert rec1["menu_cdbh"] == "010707"
    assert rec1["operator_bh"] == "yh"
    assert rec1["principal"] == "yaohu"
    assert rec1["po_count"] == 7
    assert rec1["total_amount"] == "210803.60"
    assert len(rec1["preview_token_fp"]) == 32
    assert rec1["note"] == "姚虎批量确认 newnuvo 7张新单"
    assert rec2["database"] == "hangka"
    assert rec2["po_nos"] == ["2026000129"]
    assert rec2["total_amount"] == "2431.25"


# ---------------------------------------------------------------------------
# TC-13: Strict output reconciliation & internal-detail sanitization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_stdout",
    [
        # Missing [committed] marker
        "NUVO_PO_CONFIRM_ROW~2026003341~采购员确认~~1~1~END",
        # Both [committed] and [dry-run]
        "[committed]\n[dry-run]\nNUVO_PO_CONFIRM_ROW~2026003341~采购员确认~~1~1~END",
        # Wrong status
        "[committed]\nNUVO_PO_CONFIRM_ROW~2026003341~已确认~~1~1~END",
        # Stage 1 unexpectedly mutated ok_man
        "[committed]\nNUVO_PO_CONFIRM_ROW~2026003341~采购员确认~姚虎~1~1~END",
        # Detail mismatch
        "[committed]\nNUVO_PO_CONFIRM_ROW~2026003341~采购员确认~~1~0~END",
        # Missing row (partial rollback)
        "[committed]\n",
        # SQL error embedded
        "[committed]\nMsg 50000, Level 16, State 1\nNUVO_PO_CONFIRM_ROW~2026003341~采购员确认~~1~1~END",
    ],
)
def test_tc13_reconciliation_rejects_unconfirmed_outputs(env_setup: Path, bad_stdout: str) -> None:
    erp = _FakeErpBackend()
    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
            "caller": _caller(run_id="r-1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700002000,
    )
    erp.exec_override = lambda **_kw: bad_stdout
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "姚虎确认回执核对",
                },
                "caller": _caller(run_id="r-2"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700002010,
        )
    assert exc.value.code == "ERP_WRITE_UNCONFIRMED"
    # Never leak internal paths, SQL, or DB table names
    for forbidden in ("erp.ps1", "cg_stock_master", "cg_stock_detail", "xt_yhqx", "SELECT "):
        assert forbidden not in exc.value.message


def test_tc13_sanitizes_internal_error_messages(env_setup: Path) -> None:
    erp = _FakeErpBackend()

    def _leaky_query(_sf: Path, _db: str, _sql: str) -> str:
        raise AdapterError("ERP_QUERY_ERROR", "D:\\work\\sksoft-erp\\erp.ps1 failed on SELECT * FROM cg_stock_master")

    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {"action": "erp_po_confirm_list", "arguments": {"db": "newnuvo"}, "caller": _caller()},
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=_leaky_query,
        )
    assert exc.value.code == "ERP_QUERY_ERROR"
    assert "erp.ps1" not in exc.value.message
    assert "cg_stock_master" not in exc.value.message
    assert "SELECT" not in exc.value.message


# ---------------------------------------------------------------------------
# Strict input validation (UNKNOWN_ARG, DB_REQUIRED, DB_NOT_ALLOWED, etc.)
# ---------------------------------------------------------------------------


def test_strict_argument_validation(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    cases = [
        ({"db": "newnuvo", "po_nos": ["2026003341"], "commit": False, "bogus": 1}, "UNKNOWN_ARG"),
        ({"po_nos": ["2026003341"], "commit": False}, "DB_REQUIRED"),
        ({"db": "skdz", "po_nos": ["2026003341"], "commit": False}, "DB_NOT_ALLOWED"),
        ({"db": "newnuvo", "po_nos": ["2026003341"]}, "INVALID_ARG"),
        ({"db": "newnuvo", "po_nos": ["2026003341"], "commit": "false"}, "INVALID_ARG"),
        ({"db": "newnuvo", "po_nos": [], "commit": False}, "INVALID_ARG"),
        ({"db": "newnuvo", "po_nos": ["2026003341", "2026003341"], "commit": False}, "INVALID_ARG"),
        ({"db": "newnuvo", "po_nos": [f"202600{i:04d}" for i in range(51)], "commit": False}, "INVALID_ARG"),
        ({"db": "newnuvo", "po_nos": ["BAD;SQL"], "commit": False}, "INVALID_ARG"),
        ({"db": "newnuvo", "po_nos": ["12345678901"], "commit": False}, "INVALID_ARG"),
        ({"db": "newnuvo", "po_nos": ["2026003341"], "stage": "skip_all", "commit": False}, "INVALID_ARG"),
    ]
    for bad_args, expected_code in cases:
        with pytest.raises(AdapterError) as exc:
            mod.handle_request(
                {"action": "erp_po_confirm", "arguments": bad_args, "caller": _caller()},
                ensure_session_fn=erp.ensure_session(env_setup),
                query_fn=erp.query,
                exec_fn=erp.exec,
            )
        assert exc.value.code == expected_code, f"args={bad_args} got {exc.value.code}"


# ---------------------------------------------------------------------------
# TC-14: erp_service 6-tool describe, routing, and config alignment
# ---------------------------------------------------------------------------


def test_tc14_erp_service_describe_routing_and_cli() -> None:
    desc = erp_service.describe_tools()
    tools = desc["tools"]
    names = [t["name"] for t in tools]
    assert names == [
        "check_stock",
        "stock_out_2001",
        "stock_draft",
        "erp_plan_draft",
        "erp_po_confirm_list",
        "erp_po_confirm",
        "erp_mrp_compile_list",
        "erp_mrp_compile",
        "erp_cg_plan_draft",
        "erp_query",
        "erp_kit_check",
        "erp_perm",
        "erp_po",
        "erp_stock_pick",
        "erp_purchase_inbound",
    ]
    by_name = {t["name"]: t for t in tools}
    assert by_name["erp_po_confirm_list"]["lock"] == "erp_read"
    assert by_name["erp_po_confirm"]["lock"] == "erp_po_confirm"
    assert by_name["erp_po_confirm"]["dry_run_when"] == {"commit": False}
    assert by_name["erp_query"]["lock"] == "erp"
    assert by_name["erp_perm"]["lock"] == "erp"
    assert by_name["erp_po"]["lock"] == "erp_write"
    assert by_name["erp_stock_pick"]["lock"] == "erp_write"
    assert by_name["erp_purchase_inbound"]["lock"] == "erp_write"

    # Subprocess --describe verification
    env = dict(os.environ)
    pulsar_path = str(REPO_ROOT.parent / "pulsar")
    env["PYTHONPATH"] = f"{pulsar_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pulsar_path
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "adapters" / "erp" / "erp_service.py"), "--describe"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    cli_names = [t["name"] for t in json.loads(proc.stdout)["tools"]]
    assert cli_names == names


# ---------------------------------------------------------------------------
# Review hardening tests (P0-1, P1-6, P1-7, P2-8, P2-9, P2-10)
# ---------------------------------------------------------------------------


def test_p0_cross_caller_preview_token_rejected(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    caller_a = _caller(principal="yaohu", contact_id="dws:yaohu-uid", run_id="turn-a1", accounts={"newnuvo": "yh"})
    caller_b = _caller(principal="wxj", contact_id="dws:wxj-uid", run_id="turn-b2", accounts={"newnuvo": "wxj"})

    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
            "caller": caller_a,
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700003000,
    )
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "其他操作员尝试复用令牌",
                },
                "caller": caller_b,
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700003010,
        )
    assert exc.value.code == "PREVIEW_MISMATCH"


@pytest.mark.parametrize(
    ("field", "mutated_value"),
    [
        ("delivery_date", "2027-06-01"),
        ("client_no", "C999"),
        ("total_qty", "9999"),
    ],
)
def test_p0_zero_amount_po_snapshot_drift_rejected(
    env_setup: Path, field: str, mutated_value: str
) -> None:
    erp = _FakeErpBackend()
    zero_po: dict[str, Any] = {
        "po_no": "2026003999",
        "client_no": "C001",
        "supplier_name": "零金额样品供应商",
        "delivery_date": "2027-02-01",
        "status": "新单",
        "line_count": 1,
        "total_amount": "0.00",
        "total_qty": "100",
    }
    erp.headers["newnuvo"].append(zero_po)
    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003999"], "commit": False},
            "caller": _caller(run_id="z-1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700003100,
    )
    # External ERP edit changes delivery_date / client_no / total_qty while total_amount stays 0.00
    zero_po[field] = mutated_value
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003999"],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "确认零金额采购单",
                },
                "caller": _caller(run_id="z-2"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700003110,
        )
    assert exc.value.code == "PREVIEW_MISMATCH"


def test_p1_list_filters_sql_safety_and_chunked_lines(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    # Add 30 POs to nuvo to verify 25-PO chunking on include_lines=True
    erp.headers["nuvo"] = [
        {
            "po_no": f"202601{i:04d}",
            "status": "新单",
            "line_count": 1,
            "total_amount": "100.00",
            "total_qty": "10",
        }
        for i in range(30)
    ]
    for i in range(30):
        erp.lines[("nuvo", f"202601{i:04d}")] = [
            {"record": 1, "item_no": f"ITEM{i:04d}", "amount": "10", "sum_money": "100.00"}
        ]

    # Whitespace-only po_no treated as None + all filters emit SQL Server 2000 safe SQL
    res = mod.handle_request(
        {
            "action": "erp_po_confirm_list",
            "arguments": {
                "db": "newnuvo",
                "po_no": "   ",
                "since": "2026-12-01",
                "until": "2026-12-31",
                "by_man": "姚虎",
                "supplier": "华星",
            },
            "caller": _caller(),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
    )
    assert res["ok"] is True
    hdr_sql = [sql for _db, sql in erp.query_sqls if "NUVO_PO_HDR~" in sql][-1]
    assert "COALESCE(d.sum_money, d.money, 0)" in hdr_sql
    assert "CONVERT(datetime, '2026-12-01', 120)" in hdr_sql
    assert "DATEADD(day, 1, CONVERT(datetime, '2026-12-31', 120))" in hdr_sql
    assert "UNION ALL SELECT 'NUVO_PO_HDR_DONE~END'" in hdr_sql
    assert "ORDER BY" not in hdr_sql
    assert "m.stock_man" in hdr_sql and "m.make_man" in hdr_sql
    assert "s.client_name" in hdr_sql

    # Chunked _query_po_lines for 30 POs -> 2 line queries (25 + 5)
    erp.query_sqls.clear()
    res_chunk = mod.handle_request(
        {
            "action": "erp_po_confirm_list",
            "arguments": {"db": "nuvo", "include_lines": True},
            "caller": _caller(),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
    )
    assert res_chunk["summary"]["total_po_count"] == 30
    line_sqls = [sql for _db, sql in erp.query_sqls if "NUVO_PO_LINE~" in sql]
    assert len(line_sqls) == 2
    assert all("UNION ALL SELECT 'NUVO_PO_LINE_DONE~END'" in s for s in line_sqls)
    assert all(len(o["lines"]) == 1 for o in res_chunk["orders"])


def test_p1_list_all_db_query_failure_fails_closed(env_setup: Path) -> None:
    def _always_fail(_sf: Path | None, db: str, _sql: str) -> str:
        raise AdapterError("ERP_QUERY_ERROR", f"D:\\work\\sksoft-erp\\erp.ps1 failed for {db} session.json")

    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {"action": "erp_po_confirm_list", "arguments": {}, "caller": _caller()},
            query_fn=_always_fail,
        )
    assert exc.value.code == "ERP_QUERY_ERROR"
    for forbidden in ("erp.ps1", "session.json", "D:\\"):
        assert forbidden not in exc.value.message


def test_p1_list_skips_ensure_session_for_protected_operator_while_confirm_keeps_guardrail(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    erp = _FakeErpBackend()
    mll_caller = _caller(
        principal="MALL",
        accounts={"newnuvo": "mll", "nuvo": "mll", "maixu": "mll", "hangka": "mll"},
    )

    def _reject_mll(bh: str, db: str) -> Path:
        raise AdapterError(
            "ERP_SESSION_ERROR",
            f"Failed to ensure ERP session for {bh}@{db}: [reject] refusing to log in as protected operator {bh}",
        )

    res = mod.handle_request(
        {"action": "erp_po_confirm_list", "arguments": {}, "caller": mll_caller},
        ensure_session_fn=_reject_mll,
        query_fn=erp.query,
    )
    assert res["ok"] is True
    assert res["summary"]["total_po_count"] == 8
    assert erp.query_session_files and all(sf is None for sf in erp.query_session_files)

    # Verify handle_request("erp_po_confirm_list") through default erp_query omits -SessionFile
    from adapters.erp import _erp_cli

    erp_ps1 = env_setup / "erp.ps1"
    erp_ps1.write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("NUVO_ERP_ROOT", str(env_setup))
    captured_args: list[list[str]] = []

    def _fake_ps(_script: Path, args: list[str], **_kwargs) -> tuple[int, str, str]:
        captured_args.append(list(args))
        sql_arg = args[args.index("-Sql") + 1]
        if "NUVO_PO_PERM~" in sql_arg:
            return 0, "NUVO_PO_PERM~010707~END\nNUVO_PO_PERM_DONE~END\n", ""
        return 0, "NUVO_PO_HDR_DONE~END\n", ""

    monkeypatch.setattr(_erp_cli, "run_powershell", _fake_ps)
    monkeypatch.setattr(mod, "ensure_session", _reject_mll)
    res_real_q = mod.handle_request(
        {"action": "erp_po_confirm_list", "arguments": {"db": "newnuvo"}, "caller": mll_caller},
    )
    assert res_real_q["ok"] is True
    assert len(captured_args) == 2
    assert all(a[:1] == ["query"] and "-SessionFile" not in a for a in captured_args)

    # Structural truncation error on one DB in multi-DB mode must still fail loud
    def _truncated_hangka(sf: Path | None, db: str, sql: str) -> str:
        if db == "hangka" and "NUVO_PO_HDR~" in sql:
            return "NUVO_PO_HDR~2026000001~C001~S~2026-12-15~2027-01-01~m~m~2026-12-15~~~新单~~1~10.00~1~END\n"
        return erp.query(sf, db, sql)

    with pytest.raises(AdapterError) as exc_trunc:
        mod.handle_request(
            {"action": "erp_po_confirm_list", "arguments": {}, "caller": mll_caller},
            query_fn=_truncated_hangka,
        )
    assert exc_trunc.value.code == "ERP_QUERY_INCOMPLETE"

    # Write/confirm path MUST still call ensure_session and fail closed for protected operator mll
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
                "caller": mll_caller,
            },
            ensure_session_fn=_reject_mll,
            query_fn=erp.query,
            exec_fn=erp.exec,
        )
    assert exc.value.code == "ERP_SESSION_ERROR"


def test_p1_missing_preview_secret_sanitized(env_setup: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    erp = _FakeErpBackend()
    monkeypatch.delenv("NUVO_PREVIEW_SECRET", raising=False)
    for commit_args in (
        {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
        {
            "db": "newnuvo",
            "po_nos": ["2026003341"],
            "commit": True,
            "preview_token": "ppoc.dummy.token",
            "note": "姚虎确认测试密钥缺失",
        },
    ):
        with pytest.raises(AdapterError) as exc:
            mod.handle_request(
                {"action": "erp_po_confirm", "arguments": commit_args, "caller": _caller(run_id="no-sec")},
                ensure_session_fn=erp.ensure_session(env_setup),
                query_fn=erp.query,
                exec_fn=erp.exec,
                now_ts=1700003200,
            )
        assert "NUVO_PREVIEW_SECRET" not in exc.value.message
        assert "tool-gateway.json" not in exc.value.message


def test_p2_stage2_empty_ok_man_and_cross_stage_token_rejected(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    # 1. Stage 2 empty ok_man rejected
    dry_s2 = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026002901"], "stage": "audit_confirm", "commit": False},
            "caller": _caller(run_id="s2-om-1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700003300,
    )
    erp.exec_override = lambda **_kw: "[committed]\nNUVO_PO_CONFIRM_ROW~2026002901~已确认~~2~2~END"
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026002901"],
                    "stage": "audit_confirm",
                    "commit": True,
                    "preview_token": dry_s2["preview_token"],
                    "note": "二阶段审核缺少审核人",
                },
                "caller": _caller(run_id="s2-om-2"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700003310,
        )
    assert exc.value.code == "ERP_WRITE_UNCONFIRMED"

    # 2. Cross-stage token reuse (Stage 1 token used for Stage 2)
    erp.exec_override = None
    dry_s1 = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "stage": "buyer_confirm", "commit": False},
            "caller": _caller(run_id="cs-1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700003320,
    )
    with pytest.raises(AdapterError) as exc_cs:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "stage": "audit_confirm",
                    "commit": True,
                    "preview_token": dry_s1["preview_token"],
                    "note": "跨阶段复用令牌测试",
                },
                "caller": _caller(run_id="cs-2"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700003330,
        )
    assert exc_cs.value.code == "PREVIEW_MISMATCH"


def test_p2_cross_tool_prefix_and_non_string_preview_token(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    # Cross-tool NuVo prefix (pplan.*) -> PREVIEW_MISMATCH (not PREVIEW_REQUIRED)
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "commit": True,
                    "preview_token": "pplan.1700003400.aabbccdd11223344.deadbeef00112233",
                    "note": "跨工具令牌前缀测试",
                },
                "caller": _caller(run_id="ct-1"),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700003410,
        )
    assert exc.value.code == "PREVIEW_MISMATCH"

    # Non-string preview_token rejected with INVALID_ARG
    for bad_token in (123, True, ["ppoc.1.2"]):
        with pytest.raises(AdapterError) as exc_bad:
            mod.handle_request(
                {
                    "action": "erp_po_confirm",
                    "arguments": {
                        "db": "newnuvo",
                        "po_nos": ["2026003341"],
                        "commit": True,
                        "preview_token": bad_token,
                        "note": "非字符串令牌测试",
                    },
                    "caller": _caller(run_id="ct-2"),
                },
                ensure_session_fn=erp.ensure_session(env_setup),
                query_fn=erp.query,
                exec_fn=erp.exec,
                now_ts=1700003410,
            )
        assert exc_bad.value.code == "INVALID_ARG"


def test_p2_synthetic_commit_rejected_before_erp_login(env_setup: Path) -> None:
    erp = _FakeErpBackend()
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_po_confirm",
                "arguments": {
                    "db": "newnuvo",
                    "po_nos": ["2026003341"],
                    "commit": True,
                    "preview_token": "ppoc.1700003500.abcd",
                    "note": "合成会话禁止提交",
                },
                "caller": _caller(run_id="syn-1", synthetic=True),
            },
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=erp.query,
            exec_fn=erp.exec,
            now_ts=1700003510,
        )
    assert exc.value.code == "DM_ONLY"
    assert erp.session_calls == []


def test_p2_audit_warning_sanitized(env_setup: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    erp = _FakeErpBackend()
    # Point audit log to a directory so append fails deterministically
    bad_audit_dir = env_setup / "unwritable_audit_dir"
    bad_audit_dir.mkdir()
    monkeypatch.setenv("NUVO_ERP_PO_CONFIRM_AUDIT_LOG", str(bad_audit_dir))

    dry = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {"db": "newnuvo", "po_nos": ["2026003341"], "commit": False},
            "caller": _caller(run_id="aw-1"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700003600,
    )
    committed = mod.handle_request(
        {
            "action": "erp_po_confirm",
            "arguments": {
                "db": "newnuvo",
                "po_nos": ["2026003341"],
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "审计失败降级测试",
            },
            "caller": _caller(run_id="aw-2"),
        },
        ensure_session_fn=erp.ensure_session(env_setup),
        query_fn=erp.query,
        exec_fn=erp.exec,
        now_ts=1700003610,
    )
    assert committed["ok"] is True
    assert "audit_warning" in committed
    assert "unwritable_audit_dir" not in committed["audit_warning"]
    assert str(env_setup) not in committed["audit_warning"]


def test_p2_missing_done_sentinel_raises_incomplete_without_leak(env_setup: Path) -> None:
    erp = _FakeErpBackend()

    def _truncated_query(_sf: Path, _db: str, sql: str) -> str:
        if "NUVO_PO_PERM~" in sql:
            return "NUVO_PO_PERM~010707~END\nNUVO_PO_PERM_DONE~END"
        # Truncated header output — missing NUVO_PO_HDR_DONE~END
        return _hdr_row(po_no="2026003341")

    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {"action": "erp_po_confirm_list", "arguments": {"db": "newnuvo"}, "caller": _caller()},
            ensure_session_fn=erp.ensure_session(env_setup),
            query_fn=_truncated_query,
        )
    assert exc.value.code == "ERP_QUERY_INCOMPLETE"
    assert "NUVO_PO_HDR_DONE" not in exc.value.message


def test_tds42_multicolumn_split_under_255_gbk_bytes_and_tab_joined_parse(env_setup: Path) -> None:
    """Every projected varchar column in _query_po_headers/_query_po_lines stays strictly < 255 CP936 bytes."""
    import re

    captured_sqls: list[str] = []

    def _capture_query(_sf: Path | None, _db: str, sql: str) -> str:
        captured_sqls.append(sql)
        if "NUVO_PO_HDR~" in sql:
            return (
                "NUVO_PO_HDR~2026003341~C001~\t苏州示例电子有限公司~\t"
                "2026-12-15~2027-02-01~姚虎~姚虎~2026-12-15 09:00:00~~~新单~\t"
                "超长备注测试~\t1~40680.00~5000~END\n"
                "NUVO_PO_HDR_DONE~END\t\t\t\t"
            )
        return (
            "NUVO_PO_LINE~2026003341~1~10203040~\t精密连接器~\tNV-5000~\t"
            "PCS~5000~7.20~8.136~40680.00~2027-02-01~新单~END\n"
            "NUVO_PO_LINE_DONE~END\t\t\t"
        )

    hdrs = mod._query_po_headers(None, "newnuvo", po_nos=("2026003341",), query_fn=_capture_query)
    assert len(hdrs) == 1
    assert hdrs[0].supplier_name == "苏州示例电子有限公司"
    assert hdrs[0].remark == "超长备注测试"
    assert hdrs[0].total_amount_str == "40680.00"

    lines = mod._query_po_lines(None, "newnuvo", ("2026003341",), query_fn=_capture_query)
    assert len(lines["2026003341"]) == 1
    assert lines["2026003341"][0].item_name == "精密连接器"
    assert lines["2026003341"][0].xhgg == "NV-5000"

    hdr_sql, line_sql = captured_sqls
    assert "AS c1," in hdr_sql and "AS c5 " in hdr_sql
    assert "AS c1," in line_sql and "AS c4 " in line_sql

    def _max_col_gbk_bytes(expr: str) -> int:
        total = 0
        for m in re.finditer(r"NUVO_PO_[A-Z_]+~|~END|~", expr):
            total += len(m.group(0).encode("gbk"))
        for m in re.finditer(r"LEFT\(", expr):
            # Find matching closing paren for LEFT(..., N)
            depth = 0
            pos = m.end() - 1
            while pos < len(expr):
                if expr[pos] == "(":
                    depth += 1
                elif expr[pos] == ")":
                    depth -= 1
                    if depth == 0:
                        inner = expr[m.end() : pos]
                        num_m = re.search(r",\s*(\d+)\s*$", inner)
                        assert num_m is not None
                        total += int(num_m.group(1)) * 2
                        break
                pos += 1
        for m in re.finditer(r"varchar\((\d+)\)", expr):
            total += int(m.group(1))
        return total

    hdr_select = hdr_sql.split(" FROM cg_stock_master ", 1)[0].removeprefix("SELECT ")
    hdr_cols = [c for c in re.split(r" AS c\d+(?:,\s*|\s*$)", hdr_select) if c.strip()]
    assert len(hdr_cols) == 5
    for idx, col in enumerate(hdr_cols, 1):
        bound = _max_col_gbk_bytes(col)
        assert bound < 255, f"hdr c{idx} worst-case CP936 bytes {bound} >= 255: {col}"

    line_select = line_sql.split(" FROM cg_stock_detail ", 1)[0].removeprefix("SELECT ")
    line_cols = [c for c in re.split(r" AS c\d+(?:,\s*|\s*$)", line_select) if c.strip()]
    assert len(line_cols) == 4
    for idx, col in enumerate(line_cols, 1):
        bound = _max_col_gbk_bytes(col)
        assert bound < 255, f"line c{idx} worst-case CP936 bytes {bound} >= 255: {col}"
