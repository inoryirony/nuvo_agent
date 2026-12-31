"""Unit and security-boundary tests for adapters/erp/erp_mrp_compile.py (ERP 010604)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import pytest

from adapters._two_phase import AdapterError
from adapters.erp import erp_mrp_compile as mod, erp_service


def _caller(
    *,
    principal: str = "dws:076151555432272433",
    chat_type: str = "dm",
    synthetic: bool = False,
    run_id: str = "run-1",
    erp_accounts: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "principal": principal,
        "contact_id": principal,
        "chat_type": chat_type,
        "synthetic": synthetic,
        "run_id": run_id,
        "accounts": {
            "erp": erp_accounts
            if erp_accounts is not None
            else {"newnuvo": "wxj", "hangka": "wxj"},
        },
    }


@dataclass
class _FakeItem:
    item_no: str
    item_name: str
    item_spec: str
    item_source: str  # M / W / X
    produce_shop: str = "010501"
    warehouse: str = "01"
    supply_no: str = ""
    custom2: str = ""


@dataclass
class _FakePlan:
    order_no: str
    item_no: str
    scsl: Decimal
    jhrq: str = "2027-01-20"
    client_no: str = "C001"
    client_name: str = "测试客户"
    status: str = "已审核"
    input_man: str = "蔡丽娟"
    input_date: str = "2026-12-21"
    remark: str = "备注测试"


@dataclass
class _FakeBomEdge:
    f_item_no: str
    item_no: str
    amount: Decimal
    fpl: Decimal = Decimal("0")


@dataclass
class _FakeDb:
    perms: dict[str, set[str]] = field(default_factory=dict)
    items: dict[str, _FakeItem] = field(default_factory=dict)
    plans: list[_FakePlan] = field(default_factory=list)
    bom: list[_FakeBomEdge] = field(default_factory=list)
    mrp_rows: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)


class _FakeErpBackend:
    """In-memory SKSoft ERP 010604 backend supporting multi-level BOM queries & mrp-compile."""

    def __init__(self, *, corrupt_verify_count: bool = False) -> None:
        self.corrupt_verify_count = corrupt_verify_count
        self.query_sessions: list[Path | None] = []
        self.exec_calls: list[tuple[str, list[str], dict[str, Any]]] = []
        self.dbs: dict[str, _FakeDb] = {
            "newnuvo": self._build_newnuvo(),
            "hangka": self._build_hangka(),
            "nuvo": _FakeDb(perms={"wxj": {"010604"}}),
            "maixu": _FakeDb(perms={"wxj": {"010604"}}),
        }

    def _build_newnuvo(self) -> _FakeDb:
        db = _FakeDb(perms={"wxj": {"010604"}, "clj": set(), "mll": {"010604"}})
        db.items = {
            "02CSD12U22AQ": _FakeItem("02CSD12U22AQ", "整机A", "SPEC-A", "M", "010501", "01"),
            "01CSD12LB1BQ": _FakeItem("01CSD12LB1BQ", "半成品B", "SPEC-B", "M", "010502", "02", custom2="n"),
            "N0SCSD2LB1AQ": _FakeItem("N0SCSD2LB1AQ", "外协板", "SPEC-X", "X", "", "03", supply_no="20093"),
            "N790CSD1X211Q": _FakeItem("N790CSD1X211Q", "外购料", "SPEC-W", "W", "", "04"),
            "NO_BOM_ITEM": _FakeItem("NO_BOM_ITEM", "缺BOM产品", "SPEC-0", "M"),
            "X_ROOT_ITEM": _FakeItem("X_ROOT_ITEM", "外协成品", "SPEC-XR", "X", "", "03", supply_no="20100"),
        }
        db.bom = [
            _FakeBomEdge("02CSD12U22AQ", "01CSD12LB1BQ", Decimal("1"), Decimal("0")),
            _FakeBomEdge("01CSD12LB1BQ", "N0SCSD2LB1AQ", Decimal("2"), Decimal("0")),
            _FakeBomEdge("01CSD12LB1BQ", "N790CSD1X211Q", Decimal("2.3"), Decimal("0.01")),
            _FakeBomEdge("X_ROOT_ITEM", "N0SCSD2LB1AQ", Decimal("1"), Decimal("0")),
        ]
        db.plans = [
            _FakePlan("PO.211479-泰", "02CSD12U22AQ", Decimal("100")),
            _FakePlan("PO.211480-无BOM", "NO_BOM_ITEM", Decimal("50")),
            _FakePlan("PO.211481-新单", "02CSD12U22AQ", Decimal("20"), status="新单"),
            _FakePlan("PO.211482-已编", "02CSD12U22AQ", Decimal("30"), status="已编制"),
            _FakePlan("PO.211483-外协", "X_ROOT_ITEM", Decimal("10")),
        ]
        return db

    def _build_hangka(self) -> _FakeDb:
        db = _FakeDb(perms={"wxj": {"010604"}})
        db.items = {
            "02H7011W91AQ": _FakeItem("02H7011W91AQ", "航卡成品", "HK-1", "M"),
            "01H7011SUB": _FakeItem("01H7011SUB", "航卡子件", "HK-S", "W"),
        }
        db.bom = [_FakeBomEdge("02H7011W91AQ", "01H7011SUB", Decimal("2"), Decimal("0"))]
        db.plans = [_FakePlan("20261221-测试", "02H7011W91AQ", Decimal("20"))]
        return db

    def ensure_session(self, bh: str, database: str) -> Path:
        return Path(f"/tmp/fake-session/erp-{bh}-{database}.json")

    def query(self, session_file: Path | None, database: str, sql: str) -> str:
        self.query_sessions.append(session_file)
        assert ".item_spec" not in sql, "jc_itemdata spec column is xhgg, never item_spec"
        db = self.dbs[database]

        if "NUVO_MRP_PERM~" in sql:
            for bh, perms in db.perms.items():
                if mod.sql_ascii_expr(bh) in sql and "010604" in perms:
                    return "NUVO_MRP_PERM~010604~END\nNUVO_MRP_PERM_DONE\n"
            return "NUVO_MRP_PERM_DONE\n"

        if "NUVO_MRP_PLAN~" in sql:
            where_part = sql.rsplit(" WHERE ", 1)[1] if " WHERE " in sql else ""
            lines: list[str] = []
            for p in db.plans:
                if "IN (" in where_part and mod.sql_ascii_expr(p.status) not in where_part:
                    continue
                if "d.order_no=" in where_part and mod.sql_ascii_expr(p.order_no) not in where_part:
                    continue
                if "d.item_no=" in where_part and mod.sql_ascii_expr(p.item_no) not in where_part:
                    continue
                it = db.items.get(p.item_no)
                bom_cnt = sum(1 for e in db.bom if e.f_item_no.upper() == p.item_no.upper())
                mrp_cnt = len(db.mrp_rows.get((p.order_no.upper(), p.item_no.upper()), []))
                fields = [
                    p.order_no,
                    p.item_no,
                    it.item_name if it else "",
                    it.item_spec if it else "",
                    it.item_source if it else "",
                    str(p.scsl),
                    p.jhrq,
                    p.client_no,
                    p.client_name,
                    p.status,
                    p.input_man,
                    p.input_date,
                    it.produce_shop if it else "",
                    it.warehouse if it else "",
                    p.remark,
                    "1" if it else "0",
                    str(bom_cnt),
                    str(mrp_cnt),
                    it.custom2 if it else "",
                    it.supply_no if it else "",
                ]
                # Simulate Show-Result tab-separated 3-column output (c1\tc2\tc3)
                c1 = "NUVO_MRP_PLAN~" + "~".join(fields[:5]) + "~"
                c2 = "~".join(fields[5:14]) + "~"
                c3 = "~".join(fields[14:]) + "~END"
                lines.append(f"{c1}\t{c2}\t{c3}")
            lines.append("NUVO_MRP_PLAN_DONE\t\t")
            return "\n".join(lines) + "\n"

        if "NUVO_MRP_BOM~" in sql:
            lines = []
            for edge in db.bom:
                if mod.sql_ascii_expr(edge.f_item_no) not in sql:
                    continue
                child = db.items.get(edge.item_no)
                fields = [
                    edge.f_item_no,
                    edge.item_no,
                    str(edge.amount),
                    str(edge.fpl),
                    child.item_source if child else "",
                    child.produce_shop if child else "",
                    child.warehouse if child else "",
                    child.supply_no if child else "",
                    child.custom2 if child else "",
                    child.item_name if child else "",
                    child.item_spec if child else "",
                    "1" if child else "0",
                ]
                # Simulate Show-Result tab-separated 2-column output (c1\tc2)
                c1 = "NUVO_MRP_BOM~" + "~".join(fields[:9]) + "~"
                c2 = "~".join(fields[9:]) + "~END"
                lines.append(f"{c1}\t{c2}")
            lines.append("NUVO_MRP_BOM_DONE\t")
            return "\n".join(lines) + "\n"

        raise AssertionError(f"Unexpected SQL: {sql}")

    def exec(self, subcmd: str, cli_args: list[str]) -> str:
        assert subcmd == "tx-plan"
        assert "-Note" not in cli_args, "note must travel inside PlanFile JSON, never as raw CLI -Note"
        plan_path = Path(cli_args[cli_args.index("-PlanFile") + 1])
        plan_doc = json.loads(plan_path.read_text(encoding="utf-8"))
        assert plan_doc["op"] == "mrp-compile"
        assert plan_doc["menu_cdbhs"] == ["010604"]
        self.exec_calls.append((subcmd, list(cli_args), plan_doc))
        database = cli_args[cli_args.index("-Database") + 1]
        is_commit = "-Commit" in cli_args
        stmts_joined = "\n".join(plan_doc["stmts"])
        pairs = list(
            dict.fromkeys(
                re.findall(
                    r"WHERE order_no='((?:''|[^'])+)' AND item_no='((?:''|[^'])+)' AND LTRIM\(RTRIM\(ISNULL\(status,''\)\)\)='已审核'",
                    stmts_joined,
                )
            )
        )
        entries = [
            {"order_no": o.replace("''", "'"), "item_no": i.replace("''", "'")}
            for o, i in pairs
        ]
        # Verify each item includes expected_* HAVING clause in SQL
        has_toctou = "TOCTOU baseline mismatch before commit" in stmts_joined
        db = self.dbs[database]

        out_lines: list[str] = []
        for entry in entries:
            ord_no = entry["order_no"]
            ino = entry["item_no"]
            plan = next(p for p in db.plans if p.order_no == ord_no and p.item_no == ino)
            assert plan.status == "已审核"
            it = db.items[ino]
            m_src = it.item_source.upper()

            rows: list[dict[str, Any]] = [
                {
                    "level": 1,
                    "item_no": ino,
                    "source": m_src,
                    "rkbj": "n" if it.custom2.lower() == "n" else "y",
                    "client_no": it.supply_no if m_src == "X" else "",
                    "custom2": "是" if m_src == "X" else "",
                    "r_amount": plan.scsl.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
                    "xqsl": plan.scsl.quantize(Decimal("1"), rounding=ROUND_CEILING),
                }
            ]
            lvl = 1
            frontier = [(ino, rows[0]["r_amount"])]
            while frontier and lvl <= 20:
                nxt: list[tuple[str, Decimal]] = []
                for p_ino, p_amt in frontier:
                    for e in db.bom:
                        if e.f_item_no.upper() == p_ino.upper() and e.item_no in db.items:
                            ch = db.items[e.item_no]
                            c_src = ch.item_source.upper()
                            c_amt = (p_amt * e.amount * (Decimal("1") + e.fpl)).quantize(
                                Decimal("0.0001"), rounding=ROUND_HALF_UP
                            )
                            rows.append(
                                {
                                    "level": lvl + 1,
                                    "item_no": ch.item_no,
                                    "source": c_src,
                                    "rkbj": "n" if ch.custom2.lower() == "n" else "y",
                                    "client_no": ch.supply_no if c_src == "X" else "",
                                    "custom2": (
                                        "是"
                                        if (c_src == "X" and m_src == "X" and ch.item_no.upper() == ino.upper())
                                        else ("否" if c_src == "X" else "")
                                    ),
                                    "r_amount": c_amt,
                                    "xqsl": c_amt.quantize(Decimal("1"), rounding=ROUND_CEILING),
                                }
                            )
                            if c_src != "X":
                                nxt.append((ch.item_no, c_amt))
                if not nxt:
                    break
                lvl += 1
                frontier = nxt

            if is_commit:
                assert has_toctou
                plan.status = "已编制"
                db.mrp_rows[(ord_no.upper(), ino.upper())] = rows

            mrp_cnt = len(rows) + (1 if self.corrupt_verify_count else 0)
            max_lvl = max(r["level"] for r in rows)
            m_cnt = sum(1 for r in rows if r["source"] == "M")
            w_cnt = sum(1 for r in rows if r["source"] == "W")
            x_cnt = sum(1 for r in rows if r["source"] == "X")
            sum_xqsl = sum((r["xqsl"] for r in rows), Decimal("0"))
            rkbj_n_cnt = sum(1 for r in rows if r["rkbj"] == "n")
            client_no_cnt = sum(1 for r in rows if bool(r["client_no"]))
            custom2_yes_cnt = sum(1 for r in rows if r["custom2"] == "是")
            out_lines.append(
                f"NUVO_MRP_COMPILE_ROW~{ord_no}~{ino}~已编制~{mrp_cnt}~{max_lvl}~{m_cnt}~{w_cnt}~{x_cnt}~{sum_xqsl}~{rkbj_n_cnt}~{client_no_cnt}~{custom2_yes_cnt}~END"
            )
        return "\n".join(out_lines) + "\n"


@pytest.fixture
def env_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "unit-test-secret-mrp-compile-999999")
    monkeypatch.setenv("NUVO_ERP_MRP_COMPILE_USED_STORE", str(tmp_path / "mrp-used.json"))
    monkeypatch.setenv("NUVO_ERP_MRP_COMPILE_MINTED_STORE", str(tmp_path / "mrp-minted.json"))
    monkeypatch.setenv("NUVO_ERP_MRP_COMPILE_AUDIT_LOG", str(tmp_path / "mrp-audit.jsonl"))
    return tmp_path


def test_list_multi_db_and_read_only_omits_session(env_setup: Path) -> None:
    backend = _FakeErpBackend()
    res = mod.handle_request(
        {"action": "erp_mrp_compile_list", "arguments": {}, "caller": _caller()},
        query_fn=backend.query,
    )
    assert res["ok"] is True
    assert res["caller_permissions"] == {
        "newnuvo": {"mrp_compile": True},
        "hangka": {"mrp_compile": True},
    }
    assert res["summary"]["total_plan_count"] == 4  # 3 pending in newnuvo + 1 pending in hangka
    assert res["summary"]["ready_count"] == 3
    assert res["summary"]["blocked_no_bom_count"] == 1
    assert "nuvo" in res["db_errors"]
    assert all(sf is None for sf in backend.query_sessions)


def test_list_compiled_and_chinese_order_filter(env_setup: Path) -> None:
    backend = _FakeErpBackend()
    res = mod.handle_request(
        {
            "action": "erp_mrp_compile_list",
            "arguments": {"db": "hangka", "order_no": "20261221-测试"},
            "caller": _caller(),
        },
        query_fn=backend.query,
    )
    assert res["ok"] is True
    assert len(res["plans"]) == 1
    assert res["plans"][0]["order_no"] == "20261221-测试"
    assert res["plans"][0]["eligible"] is True


def test_compile_full_two_phase_lifecycle_and_native_parity(env_setup: Path) -> None:
    backend = _FakeErpBackend()
    items = [
        {"order_no": "PO.211479-泰", "item_no": "02CSD12U22AQ"},
        {"order_no": "PO.211483-外协", "item_no": "X_ROOT_ITEM"},
    ]

    # Phase 1: dry-run
    dry = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {"db": "newnuvo", "items": items, "commit": False},
            "caller": _caller(run_id="turn-1"),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_000,
    )
    assert dry["ok"] is True
    assert dry["mode"] == "dry_run"
    assert dry["preview_token"].startswith("pmrp.")
    # Backend must NOT be mutated by dry-run
    assert backend.dbs["newnuvo"].plans[0].status == "已审核"

    # Verify native BOM explosion parity for PO.211479-泰:
    # lvl1: 02CSD12U22AQ (M, scsl=100, xqsl=100, rkbj='y')
    # lvl2: 01CSD12LB1BQ (M, one_sl=1, xqsl=100, rkbj='n')
    # lvl3: N0SCSD2LB1AQ (X, one_sl=2, xqsl=200, client_no='20093', custom2='否')
    # lvl3: N790CSD1X211Q (W, amount=2.3 -> one_sl=2, fpl=0.01 -> 100*2.3*1.01=232.3 -> xqsl=233 CEILING)
    p0 = dry["plans"][0]
    assert p0["mrp_row_count"] == 4
    assert p0["max_level"] == 3
    assert p0["source_counts"] == {"M": 2, "W": 1, "X": 1}
    assert p0["total_xqsl"] == "633"
    lines_by_item = {ln["item_no"]: ln for ln in p0["bom_lines"]}
    assert lines_by_item["01CSD12LB1BQ"]["rkbj"] == "n"
    assert lines_by_item["N0SCSD2LB1AQ"]["client_no"] == "20093"
    assert lines_by_item["N0SCSD2LB1AQ"]["custom2"] == "否"
    assert lines_by_item["N790CSD1X211Q"]["one_sl"] == "2"
    assert lines_by_item["N790CSD1X211Q"]["xqsl"] == "233"

    # Verify root-X custom2 parity for PO.211483-外协:
    p1 = dry["plans"][1]
    p1_lines = {ln["item_no"]: ln for ln in p1["bom_lines"]}
    assert p1_lines["X_ROOT_ITEM"]["custom2"] == "是"
    assert p1_lines["X_ROOT_ITEM"]["client_no"] == "20100"
    assert p1_lines["N0SCSD2LB1AQ"]["custom2"] == "否"

    # Same-turn commit MUST be blocked
    with pytest.raises(AdapterError) as exc_same:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": items,
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "翁杏娟确认编制该批计划",
                },
                "caller": _caller(run_id="turn-1"),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
            now_ts=1_700_000_010,
        )
    assert exc_same.value.code == "SAME_TURN_COMMIT_FORBIDDEN"

    # Phase 2: next-turn DM commit succeeds
    committed = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {
                "db": "newnuvo",
                "items": items,
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "翁杏娟确认编制该批计划",
            },
            "caller": _caller(run_id="turn-2"),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_020,
    )
    assert committed["ok"] is True
    assert committed["mode"] == "commit"
    assert committed["summary"]["total_mrp_rows"] == 6
    assert backend.dbs["newnuvo"].plans[0].status == "已编制"
    assert len(backend.dbs["newnuvo"].mrp_rows[("PO.211479-泰", "02CSD12U22AQ")]) == 4

    audit_lines = (env_setup / "mrp-audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(audit_lines) == 1
    audit = json.loads(audit_lines[0])
    assert audit["menu_cdbh"] == "010604"
    assert audit["total_mrp_rows"] == 6

    # Token replay MUST be rejected
    with pytest.raises(AdapterError) as exc_replay:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": items,
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "翁杏娟确认编制该批计划",
                },
                "caller": _caller(run_id="turn-3"),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
            now_ts=1_700_000_030,
        )
    assert exc_replay.value.code == "PREVIEW_ALREADY_USED"


def test_toctou_bom_change_invalidates_preview_token(env_setup: Path) -> None:
    backend = _FakeErpBackend()
    items = [{"order_no": "PO.211479-泰", "item_no": "02CSD12U22AQ"}]
    dry = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {"db": "newnuvo", "items": items, "commit": False},
            "caller": _caller(run_id="t1"),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_000,
    )
    # Mutate BOM quantity between dry-run and commit
    backend.dbs["newnuvo"].bom[1] = _FakeBomEdge("01CSD12LB1BQ", "N0SCSD2LB1AQ", Decimal("3"), Decimal("0"))

    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": items,
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "翁杏娟确认编制",
                },
                "caller": _caller(run_id="t2"),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
            now_ts=1_700_000_030,
        )
    assert exc.value.code == "PREVIEW_MISMATCH"


def test_group_and_synthetic_commit_blocked(env_setup: Path) -> None:
    backend = _FakeErpBackend()
    items = [{"order_no": "PO.211479-泰", "item_no": "02CSD12U22AQ"}]
    dry = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {"db": "newnuvo", "items": items, "commit": False},
            "caller": _caller(run_id="t1"),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_000,
    )
    for bad_caller in (
        _caller(chat_type="group", run_id="t2"),
        _caller(synthetic=True, run_id="t2"),
    ):
        with pytest.raises(AdapterError) as exc:
            mod.handle_request(
                {
                    "action": "erp_mrp_compile",
                    "arguments": {
                        "db": "newnuvo",
                        "items": items,
                        "commit": True,
                        "preview_token": dry["preview_token"],
                        "note": "群聊尝试提交",
                    },
                    "caller": bad_caller,
                },
                ensure_session_fn=backend.ensure_session,
                query_fn=backend.query,
                exec_fn=backend.exec,
                now_ts=1_700_000_020,
            )
        assert exc.value.code == "DM_ONLY"


def test_permission_denied_for_clj_without_010604(env_setup: Path) -> None:
    backend = _FakeErpBackend()
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": [{"order_no": "PO.211479-泰", "item_no": "02CSD12U22AQ"}],
                    "commit": False,
                },
                "caller": _caller(erp_accounts={"newnuvo": "clj"}),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
        )
    assert exc.value.code == "ERP_PERMISSION_DENIED"


def test_ineligible_plans_and_cycle_and_verify_mismatch_rejected(env_setup: Path) -> None:
    backend = _FakeErpBackend()
    # Missing BOM & non-已审核 status rejected
    for pair in (
        {"order_no": "PO.211480-无BOM", "item_no": "NO_BOM_ITEM"},
        {"order_no": "PO.211481-新单", "item_no": "02CSD12U22AQ"},
        {"order_no": "PO.211482-已编", "item_no": "02CSD12U22AQ"},
        {"order_no": "NO_SUCH_ORDER", "item_no": "02CSD12U22AQ"},
    ):
        with pytest.raises(AdapterError) as exc:
            mod.handle_request(
                {
                    "action": "erp_mrp_compile",
                    "arguments": {"db": "newnuvo", "items": [pair], "commit": False},
                    "caller": _caller(),
                },
                ensure_session_fn=backend.ensure_session,
                query_fn=backend.query,
                exec_fn=backend.exec,
            )
        assert exc.value.code == "PLAN_NOT_ELIGIBLE"

    # BOM cycle detection (> 20 levels)
    backend.dbs["newnuvo"].items["CYC_A"] = _FakeItem("CYC_A", "环A", "", "M")
    backend.dbs["newnuvo"].items["CYC_B"] = _FakeItem("CYC_B", "环B", "", "M")
    backend.dbs["newnuvo"].bom.extend(
        [
            _FakeBomEdge("CYC_A", "CYC_B", Decimal("1")),
            _FakeBomEdge("CYC_B", "CYC_A", Decimal("1")),
        ]
    )
    backend.dbs["newnuvo"].plans.append(_FakePlan("PO.CYC", "CYC_A", Decimal("5")))
    with pytest.raises(AdapterError) as exc_cyc:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": [{"order_no": "PO.CYC", "item_no": "CYC_A"}],
                    "commit": False,
                },
                "caller": _caller(),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
        )
    assert exc_cyc.value.code == "BOM_CYCLE_DETECTED"

    # SQL verify count mismatch fails closed
    bad_backend = _FakeErpBackend(corrupt_verify_count=True)
    with pytest.raises(AdapterError) as exc_mis:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": [{"order_no": "PO.211479-泰", "item_no": "02CSD12U22AQ"}],
                    "commit": False,
                },
                "caller": _caller(),
            },
            ensure_session_fn=bad_backend.ensure_session,
            query_fn=bad_backend.query,
            exec_fn=bad_backend.exec,
        )
    assert exc_mis.value.code == "ERP_VERIFY_MISMATCH"


def test_validation_and_error_sanitization(env_setup: Path) -> None:
    backend = _FakeErpBackend()
    for bad_args in (
        {"db": "newnuvo", "items": [], "commit": False},
        {"db": "newnuvo", "items": [{"order_no": "A;DROP", "item_no": "B"}], "commit": False},
        {"db": "newnuvo", "items": [{"order_no": "超长订单号超过二十个字节长度限制", "item_no": "B"}], "commit": False},
        {
            "db": "newnuvo",
            "items": [
                {"order_no": "O1", "item_no": "I1"},
                {"order_no": "O1", "item_no": "i1"},
            ],
            "commit": False,
        },
        {"db": "newnuvo", "items": [{"order_no": "O1", "item_no": "I1"}], "commit": False, "extra": 1},
    ):
        with pytest.raises(AdapterError):
            mod.handle_request(
                {"action": "erp_mrp_compile", "arguments": bad_args, "caller": _caller()},
                ensure_session_fn=backend.ensure_session,
                query_fn=backend.query,
                exec_fn=backend.exec,
            )

    def _leaky_query(*_a: Any, **_kw: Any) -> str:
        raise AdapterError("ERP_QUERY_ERROR", r"D:\work\sksoft-erp\erp.ps1 failed on SELECT * FROM kc_mrp")

    with pytest.raises(AdapterError) as exc_leak:
        mod.handle_request(
            {"action": "erp_mrp_compile_list", "arguments": {"db": "newnuvo"}, "caller": _caller()},
            query_fn=_leaky_query,
        )
    assert "erp.ps1" not in exc_leak.value.message
    assert "kc_mrp" not in exc_leak.value.message


def test_permissions_example_and_erp_service_discovery() -> None:
    repo = Path(__file__).resolve().parents[1]
    raw_perms = json.loads((repo / "config" / "permissions.example.json").read_text(encoding="utf-8"))
    lock = raw_perms["locks"]["erp_mrp_compile"]
    assert lock["tools"] == ["mcp__erp__erp_mrp_compile"]
    assert lock["allow_groups"] == []
    assert lock["allow_synthetic"] is False
    assert "role:erp_mrp_compile" in lock["allow"]
    assert "mcp__erp__erp_mrp_compile_list" in raw_perms["locks"]["erp_read"]["tools"]

    desc = erp_service.describe_tools()
    by_name = {t["name"]: t for t in desc["tools"]}
    assert by_name["erp_mrp_compile_list"]["lock"] == "erp_read"
    assert by_name["erp_mrp_compile"]["lock"] == "erp_mrp_compile"
    assert by_name["erp_mrp_compile"]["dry_run_when"] == {"commit": False}


def test_p0_cross_caller_preview_token_rejected(env_setup: Path) -> None:
    """P0-1: Two DingTalk principals mapped to the same ERP bh cannot replay each other's token."""
    backend = _FakeErpBackend()
    items = [{"order_no": "PO.211479-泰", "item_no": "02CSD12U22AQ"}]
    dry = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {"db": "newnuvo", "items": items, "commit": False},
            "caller": _caller(principal="dws:user-A", run_id="t1"),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_000,
    )
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": items,
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "其他账号尝试复用令牌",
                },
                "caller": _caller(principal="dws:user-B", run_id="t2"),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
            now_ts=1_700_000_020,
        )
    assert exc.value.code == "PREVIEW_MISMATCH"


def test_p0_commit_verify_mismatch_warns_may_be_committed_and_baseline_sent(env_setup: Path) -> None:
    """P0-2: Expected baseline fields are passed in MrpJsonB64 and commit verify mismatch never lies '已中止'."""
    backend = _FakeErpBackend()
    items = [{"order_no": "PO.211479-泰", "item_no": "02CSD12U22AQ"}]
    dry = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {"db": "newnuvo", "items": items, "commit": False},
            "caller": _caller(run_id="t1"),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_000,
    )
    _, _, dry_plan = backend.exec_calls[-1]
    dry_sql = "\n".join(dry_plan["stmts"])
    assert "HAVING COUNT(*)=4 " in dry_sql
    assert "SUM(CASE WHEN LOWER(LTRIM(RTRIM(ISNULL(rkbj,''))))='n' THEN 1 ELSE 0 END)=1 " in dry_sql
    assert "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(client_no,'')))<>'' THEN 1 ELSE 0 END)=1 " in dry_sql
    assert "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(custom2,'')))='是' THEN 1 ELSE 0 END)=0)" in dry_sql

    backend.corrupt_verify_count = True
    with pytest.raises(AdapterError) as exc:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": items,
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "确认提交测试回执不一致提示",
                },
                "caller": _caller(run_id="t2"),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
            now_ts=1_700_000_020,
        )
    assert exc.value.code == "ERP_VERIFY_MISMATCH"
    assert "可能已提交" in exc.value.message
    assert "已中止" not in exc.value.message


def test_p0_depth_20_passes_depth_21_and_branching_cycle_fail_diamond_dag_passes(env_setup: Path) -> None:
    """P0-4: Exactly 20 levels passes; 21 levels fails; branching cycle fails immediately; diamond DAG passes."""
    backend = _FakeErpBackend()
    db = backend.dbs["newnuvo"]

    # Diamond DAG: D_ROOT -> D_L1A, D_L1B -> shared D_LEAF (NOT a cycle)
    for code in ("D_ROOT", "D_L1A", "D_L1B", "D_LEAF"):
        db.items[code] = _FakeItem(code, code, "", "M" if code != "D_LEAF" else "W")
    db.bom.extend(
        [
            _FakeBomEdge("D_ROOT", "D_L1A", Decimal("1")),
            _FakeBomEdge("D_ROOT", "D_L1B", Decimal("2")),
            _FakeBomEdge("D_L1A", "D_LEAF", Decimal("3")),
            _FakeBomEdge("D_L1B", "D_LEAF", Decimal("4")),
        ]
    )
    db.plans.append(_FakePlan("PO.DIAMOND", "D_ROOT", Decimal("10")))
    res_d = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {"db": "newnuvo", "items": [{"order_no": "PO.DIAMOND", "item_no": "D_ROOT"}], "commit": False},
            "caller": _caller(),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
    )
    assert res_d["plans"][0]["mrp_row_count"] == 5

    # Exact 20-level chain passes
    for lvl in range(1, 21):
        code = f"CH20_{lvl:02d}"
        db.items[code] = _FakeItem(code, code, "", "M" if lvl < 20 else "W")
        if lvl > 1:
            db.bom.append(_FakeBomEdge(f"CH20_{lvl - 1:02d}", code, Decimal("1")))
    db.plans.append(_FakePlan("PO.CH20", "CH20_01", Decimal("5")))
    res_20 = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {"db": "newnuvo", "items": [{"order_no": "PO.CH20", "item_no": "CH20_01"}], "commit": False},
            "caller": _caller(),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
    )
    assert res_20["plans"][0]["max_level"] == 20
    assert res_20["plans"][0]["mrp_row_count"] == 20

    # Adding level 21 fails closed
    db.items["CH20_21"] = _FakeItem("CH20_21", "CH20_21", "", "W")
    db.bom.append(_FakeBomEdge("CH20_20", "CH20_21", Decimal("1")))
    with pytest.raises(AdapterError) as exc_21:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {"db": "newnuvo", "items": [{"order_no": "PO.CH20", "item_no": "CH20_01"}], "commit": False},
                "caller": _caller(),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
        )
    assert exc_21.value.code == "BOM_CYCLE_DETECTED"

    # Branching cycle A->B, A->C, B->A, C->A fails immediately on ancestor check (no exponential blowup)
    for code in ("BC_A", "BC_B", "BC_C"):
        db.items[code] = _FakeItem(code, code, "", "M")
    db.bom.extend(
        [
            _FakeBomEdge("BC_A", "BC_B", Decimal("1")),
            _FakeBomEdge("BC_A", "BC_C", Decimal("1")),
            _FakeBomEdge("BC_B", "BC_A", Decimal("1")),
            _FakeBomEdge("BC_C", "BC_A", Decimal("1")),
        ]
    )
    db.plans.append(_FakePlan("PO.BCYC", "BC_A", Decimal("5")))
    with pytest.raises(AdapterError) as exc_bc:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {"db": "newnuvo", "items": [{"order_no": "PO.BCYC", "item_no": "BC_A"}], "commit": False},
                "caller": _caller(),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
        )
    assert exc_bc.value.code == "BOM_CYCLE_DETECTED"


def test_p1_orphan_bom_child_and_negative_qty_and_truncation_rejected(env_setup: Path) -> None:
    """P1-1, P1-5, P1-7: Orphan BOM child, negative BOM qty/fpl, and ...[truncated]/missing DONE are rejected."""
    backend = _FakeErpBackend()
    db = backend.dbs["newnuvo"]
    db.items["ORPH_ROOT"] = _FakeItem("ORPH_ROOT", "孤儿父件", "", "M")
    db.bom.append(_FakeBomEdge("ORPH_ROOT", "MISSING_CHILD_XYZ", Decimal("2")))
    db.plans.append(_FakePlan("PO.ORPH", "ORPH_ROOT", Decimal("10")))
    with pytest.raises(AdapterError) as exc_orph:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {"db": "newnuvo", "items": [{"order_no": "PO.ORPH", "item_no": "ORPH_ROOT"}], "commit": False},
                "caller": _caller(),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
        )
    assert exc_orph.value.code == "BOM_CHILD_MISSING_ITEMDATA"

    db.items["NEG_ROOT"] = _FakeItem("NEG_ROOT", "负单耗父件", "", "M")
    db.items["NEG_CH"] = _FakeItem("NEG_CH", "负单耗子件", "", "W")
    db.bom.append(_FakeBomEdge("NEG_ROOT", "NEG_CH", Decimal("-1")))
    db.plans.append(_FakePlan("PO.NEG", "NEG_ROOT", Decimal("10")))
    with pytest.raises(AdapterError) as exc_neg:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {"db": "newnuvo", "items": [{"order_no": "PO.NEG", "item_no": "NEG_ROOT"}], "commit": False},
                "caller": _caller(),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
        )
    assert exc_neg.value.code == "BOM_INVALID_QUANTITY"

    def _truncated_query(_sf: Path | None, _db: str, sql: str) -> str:
        if "NUVO_MRP_PERM~" in sql:
            return "NUVO_MRP_PERM~010604~END\nNUVO_MRP_PERM_DONE\n"
        return "NUVO_MRP_PLAN~a~b\n...[truncated]\n"

    with pytest.raises(AdapterError) as exc_trunc:
        mod.handle_request(
            {"action": "erp_mrp_compile_list", "arguments": {"db": "newnuvo"}, "caller": _caller()},
            query_fn=_truncated_query,
        )
    assert exc_trunc.value.code == "ERP_QUERY_INCOMPLETE"


def test_p1_list_summary_buckets_sanitization_and_dept_toctou_and_cross_tool_token(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-6, P1-8, P1-9, P2-1: Accurate compiled buckets, details/audit_warning/D:/ sanitization, dept_no TOCTOU, cross-tool token."""
    backend = _FakeErpBackend()
    res_comp = mod.handle_request(
        {"action": "erp_mrp_compile_list", "arguments": {"db": "newnuvo", "status": "compiled"}, "caller": _caller()},
        query_fn=backend.query,
    )
    assert res_comp["summary"]["compiled_count"] == 1
    assert res_comp["summary"]["blocked_already_mrp_count"] == 0

    items = [{"order_no": "PO.211479-泰", "item_no": "02CSD12U22AQ"}]
    dry = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {"db": "newnuvo", "items": items, "commit": False},
            "caller": _caller(run_id="t1"),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_000,
    )
    backend.dbs["newnuvo"].items["01CSD12LB1BQ"].produce_shop = "NEW_SHOP"
    with pytest.raises(AdapterError) as exc_dept:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": items,
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "车间变更后尝试提交",
                },
                "caller": _caller(run_id="t2"),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
            now_ts=1_700_000_020,
        )
    assert exc_dept.value.code == "PREVIEW_MISMATCH"

    with pytest.raises(AdapterError) as exc_xtool:
        mod.handle_request(
            {
                "action": "erp_mrp_compile",
                "arguments": {
                    "db": "newnuvo",
                    "items": items,
                    "commit": True,
                    "preview_token": "ppoc.1700000000.abcdef1234567890.0123456789abcdef0123456789abcdef",
                    "note": "跨工具令牌测试",
                },
                "caller": _caller(run_id="t3"),
            },
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
            now_ts=1_700_000_020,
        )
    assert exc_xtool.value.code == "PREVIEW_MISMATCH"

    def _slash_leak(*_a: Any, **_kw: Any) -> str:
        raise AdapterError(
            "ERP_QUERY_ERROR",
            "D:/work/sksoft-erp/sessions/erp-wxj-newnuvo.json failed",
            details={"path": "D:/work/sksoft-erp/erp.ps1"},
        )

    with pytest.raises(AdapterError) as exc_slash:
        mod.handle_request(
            {"action": "erp_mrp_compile_list", "arguments": {"db": "newnuvo"}, "caller": _caller()},
            query_fn=_slash_leak,
        )
    assert "D:/" not in exc_slash.value.message
    assert exc_slash.value.details is None

    bad_audit_dir = env_setup / "audit-is-dir"
    bad_audit_dir.mkdir()
    monkeypatch.setenv("NUVO_ERP_MRP_COMPILE_AUDIT_LOG", str(bad_audit_dir))
    dry2 = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {"db": "newnuvo", "items": items, "commit": False},
            "caller": _caller(run_id="t4"),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_000,
    )
    committed2 = mod.handle_request(
        {
            "action": "erp_mrp_compile",
            "arguments": {
                "db": "newnuvo",
                "items": items,
                "commit": True,
                "preview_token": dry2["preview_token"],
                "note": "审计路径失败脱敏测试",
            },
            "caller": _caller(run_id="t5"),
        },
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_020,
    )
    assert "audit_warning" in committed2
    assert str(bad_audit_dir) not in committed2["audit_warning"]
    assert "请联系管理员" in committed2["audit_warning"]


def test_p1_erp_ps1_mrp_compile_static_safety_invariants() -> None:
    """P1-10: Verify erp_sql.py mrp-compile SQL obeys critical SQL 2000 & security invariants."""
    repo = Path(__file__).resolve().parents[1]
    ps1 = (repo / "services" / "sksoft_erp" / "erp.ps1").read_text(encoding="utf-8")
    assert "'mrp-compile' {" not in ps1
    assert "'mrp-compile'" in ps1

    sql_src = (repo / "services" / "sksoft_erp" / "erp_sql.py").read_text(encoding="utf-8")
    start = sql_src.index("def build_mrp_compile_plan(")
    end = sql_src.index("def build_cg_plan_new_plan(", start)
    block = sql_src[start:end]

    assert "SET NOCOUNT ON" in block
    assert "DECLARE @mrp_tmp TABLE" in block
    assert "UPDATE kc_mrp" not in block
    assert "WHILE @rc > 0 AND @lvl <= 20" in block
    assert "IF @lvl > 20 AND @rc > 0" in block
    assert "IF @tot > 5000" in block
    assert "BOM child missing in jc_itemdata" in block
    assert "TOCTOU baseline mismatch before commit" in block
    assert "clean_pairs.sort(" in block
    assert "CREATE TABLE" not in block
    assert "CEILING(r_amount)" in block
    assert "ROUND(r_amount, 0)" not in block
    assert "ROUND(CAST(ISNULL(b.amount,0) AS decimal(18,4)), 0)" in block
    assert "UPPER(LTRIM(RTRIM(ISNULL(t.item_source,'')))) <> 'X'" in block
    assert "CAST(CONVERT(varchar(10), GETDATE(), 120) AS datetime)" in block

    adapter_src = (repo / "adapters" / "erp" / "erp_mrp_compile.py").read_text(encoding="utf-8")
    assert "i.item_spec" not in adapter_src
    assert "a.item_spec" not in adapter_src
    assert "i.xhgg" in adapter_src
    assert "a.xhgg" in adapter_src


def test_desktop_parity_ceiling_one_sl_and_nonroot_x(env_setup: Path) -> None:
    """Regression test: CEILING xqsl, rounded-int one_sl, non-root X stop, root X expand."""
    backend = _FakeErpBackend()
    db = backend.dbs["newnuvo"]
    db.items["FG_PARITY"] = _FakeItem("FG_PARITY", "成品", "SP", "M", "n", "01")
    db.items["PART_CEIL"] = _FakeItem("PART_CEIL", "损耗件", "SP", "W", "", "01")
    db.items["PART_033"] = _FakeItem("PART_033", "0.33件", "SP", "W", "", "01")
    db.items["PART_050"] = _FakeItem("PART_050", "0.5件", "SP", "W", "", "01")
    db.items["PART_150"] = _FakeItem("PART_150", "1.5件", "SP", "W", "", "01")
    db.items["PART_025"] = _FakeItem("PART_025", "0.25件", "SP", "W", "", "01")
    db.items["PART_008"] = _FakeItem("PART_008", "0.083333件", "SP", "W", "", "01")
    db.items["PART_INT"] = _FakeItem("PART_INT", "整数件", "SP", "W", "", "01")
    db.items["SUB_X"] = _FakeItem("SUB_X", "外协子组件", "SP", "X", "", "03", supply_no="22777")
    db.items["SUB_X_KID"] = _FakeItem("SUB_X_KID", "外协下级料", "SP", "W", "", "04")
    db.items["ROOT_X"] = _FakeItem("ROOT_X", "外协根节点", "SP", "X", "", "03", supply_no="22888")
    db.items["ROOT_X_KID"] = _FakeItem("ROOT_X_KID", "根外协下级料", "SP", "W", "", "04")
    db.bom.extend([
        _FakeBomEdge("FG_PARITY", "PART_CEIL", Decimal("1"), Decimal("0.003")),
        _FakeBomEdge("FG_PARITY", "PART_033", Decimal("0.33"), Decimal("0")),
        _FakeBomEdge("FG_PARITY", "PART_050", Decimal("0.5"), Decimal("0")),
        _FakeBomEdge("FG_PARITY", "PART_150", Decimal("1.5"), Decimal("0")),
        _FakeBomEdge("FG_PARITY", "PART_025", Decimal("0.25"), Decimal("0")),
        _FakeBomEdge("FG_PARITY", "PART_008", Decimal("0.083333"), Decimal("0")),
        _FakeBomEdge("FG_PARITY", "PART_INT", Decimal("1"), Decimal("0")),
        _FakeBomEdge("FG_PARITY", "SUB_X", Decimal("1"), Decimal("0")),
        _FakeBomEdge("SUB_X", "SUB_X_KID", Decimal("1"), Decimal("0")),
        _FakeBomEdge("ROOT_X", "ROOT_X_KID", Decimal("2"), Decimal("0")),
    ])
    db.plans.extend([
        _FakePlan("PO.PARITY-5", "FG_PARITY", Decimal("5"), "2027-01-15"),
        _FakePlan("PO.PARITY-10", "FG_PARITY", Decimal("10"), "2027-01-15"),
        _FakePlan("PO.PARITY-200", "FG_PARITY", Decimal("200"), "2027-01-15"),
        _FakePlan("PO.PARITY-1", "FG_PARITY", Decimal("1"), "2027-01-15"),
        _FakePlan("PO.ROOTX-3", "ROOT_X", Decimal("3"), "2027-01-15"),
    ])
    p5 = mod._explode_plan_bom(None, "newnuvo", mod._query_plans(None, "newnuvo", pairs=(mod.TargetPair("PO.PARITY-5", "FG_PARITY"),), query_fn=backend.query)[0], {}, query_fn=backend.query)
    m5 = {ln.item_no: ln for ln in p5.lines}
    assert m5["PART_CEIL"].xqsl == Decimal("6")      # 5 * 1 * 1.003 = 5.015 -> CEILING 6
    assert m5["PART_CEIL"].one_sl == Decimal("1")
    assert m5["PART_050"].one_sl == Decimal("1")     # 0.5 -> ROUND_HALF_UP 1
    assert m5["PART_150"].one_sl == Decimal("2")     # 1.5 -> ROUND_HALF_UP 2
    assert m5["PART_025"].one_sl == Decimal("0")     # 0.25 -> 0
    assert "SUB_X" in m5 and m5["SUB_X"].client_no == "22777" and m5["SUB_X"].custom2 == "否"
    assert "SUB_X_KID" not in m5                    # non-root X must NOT expand
    p10 = mod._explode_plan_bom(None, "newnuvo", mod._query_plans(None, "newnuvo", pairs=(mod.TargetPair("PO.PARITY-10", "FG_PARITY"),), query_fn=backend.query)[0], {}, query_fn=backend.query)
    m10 = {ln.item_no: ln for ln in p10.lines}
    assert m10["PART_033"].xqsl == Decimal("4")      # 10 * 0.33 = 3.3 -> CEILING 4
    assert m10["PART_033"].one_sl == Decimal("0")
    p200 = mod._explode_plan_bom(None, "newnuvo", mod._query_plans(None, "newnuvo", pairs=(mod.TargetPair("PO.PARITY-200", "FG_PARITY"),), query_fn=backend.query)[0], {}, query_fn=backend.query)
    m200 = {ln.item_no: ln for ln in p200.lines}
    assert m200["PART_025"].xqsl == Decimal("50")    # exact amount used for xqsl
    assert m200["PART_INT"].xqsl == Decimal("200")   # exact integer NOT bumped to 201
    p1 = mod._explode_plan_bom(None, "newnuvo", mod._query_plans(None, "newnuvo", pairs=(mod.TargetPair("PO.PARITY-1", "FG_PARITY"),), query_fn=backend.query)[0], {}, query_fn=backend.query)
    m1 = {ln.item_no: ln for ln in p1.lines}
    assert m1["PART_008"].xqsl == Decimal("1")       # 1 * 0.083333 -> CEILING 1
    prx = mod._explode_plan_bom(None, "newnuvo", mod._query_plans(None, "newnuvo", pairs=(mod.TargetPair("PO.ROOTX-3", "ROOT_X"),), query_fn=backend.query)[0], {}, query_fn=backend.query)
    mrx = {ln.item_no: ln for ln in prx.lines}
    assert mrx["ROOT_X"].custom2 == "是"
    assert "ROOT_X_KID" in mrx and mrx["ROOT_X_KID"].xqsl == Decimal("6")


def test_write_db_allowlist_restricts_compile_and_reports_in_list(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _FakeErpBackend()
    caller_dry = _caller(run_id="run-allowlist-1")
    caller_commit = _caller(run_id="run-allowlist-2")

    # Unset env preserves legacy behavior (no write_allowed key, both DBs allowed).
    monkeypatch.delenv("NUVO_ERP_MRP_COMPILE_WRITE_DBS", raising=False)
    listed_open = mod.handle_mrp_compile_list({}, caller_dry, query_fn=backend.query)
    assert listed_open["caller_permissions"] == {
        "newnuvo": {"mrp_compile": True},
        "hangka": {"mrp_compile": True},
    }
    new_plan = backend.dbs["newnuvo"].plans[0]
    new_items = [{"order_no": new_plan.order_no, "item_no": new_plan.item_no}]
    hk_plan = backend.dbs["hangka"].plans[0]
    hk_items = [{"order_no": hk_plan.order_no, "item_no": hk_plan.item_no}]

    pv_new_open = mod.handle_mrp_compile(
        {"db": "newnuvo", "items": new_items, "commit": False},
        caller_dry,
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_000,
    )
    assert pv_new_open["preview_token"].startswith("pmrp.")

    # Restricted env allows hangka dry-run + commit and blocks newnuvo before preview.
    monkeypatch.setenv("NUVO_ERP_MRP_COMPILE_WRITE_DBS", " hangka , ")
    listed_hk = mod.handle_mrp_compile_list({}, caller_dry, query_fn=backend.query)
    assert listed_hk["caller_permissions"] == {
        "newnuvo": {"mrp_compile": True, "write_allowed": False},
        "hangka": {"mrp_compile": True, "write_allowed": True},
    }
    with pytest.raises(AdapterError) as exc_info:
        mod.handle_mrp_compile(
            {"db": "newnuvo", "items": new_items, "commit": False},
            caller_dry,
            ensure_session_fn=backend.ensure_session,
            query_fn=backend.query,
            exec_fn=backend.exec,
            now_ts=1_700_000_010,
        )
    assert exc_info.value.code == "DB_WRITE_RESTRICTED"
    assert "hangka" in exc_info.value.message
    assert "NUVO_" not in exc_info.value.message

    pv_hk = mod.handle_mrp_compile(
        {"db": "hangka", "items": hk_items, "commit": False},
        caller_dry,
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_020,
    )
    done_hk = mod.handle_mrp_compile(
        {
            "db": "hangka",
            "items": hk_items,
            "commit": True,
            "preview_token": pv_hk["preview_token"],
            "note": "翁杏娟确认编制杭咖测试计划",
        },
        caller_commit,
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_030,
    )
    assert done_hk["ok"] is True
    assert done_hk["mode"] == "commit"

    # Whitespace/empty strings and comma-only allowlists all fail closed.
    for empty_val in (",", "", "   "):
        monkeypatch.setenv("NUVO_ERP_MRP_COMPILE_WRITE_DBS", empty_val)
        with pytest.raises(AdapterError) as exc_closed:
            mod.handle_mrp_compile(
                {"db": "hangka", "items": hk_items, "commit": False},
                caller_dry,
                ensure_session_fn=backend.ensure_session,
                query_fn=backend.query,
                exec_fn=backend.exec,
                now_ts=1_700_000_040,
            )
        assert exc_closed.value.code == "DB_WRITE_RESTRICTED"

    # Allowing both hangka and newnuvo permits newnuvo & hangka full two-phase commit while rejecting nuvo/maixu.
    monkeypatch.setenv("NUVO_ERP_MRP_COMPILE_WRITE_DBS", "hangka, newnuvo")
    listed_both = mod.handle_mrp_compile_list({}, caller_dry, query_fn=backend.query)
    assert listed_both["caller_permissions"] == {
        "newnuvo": {"mrp_compile": True, "write_allowed": True},
        "hangka": {"mrp_compile": True, "write_allowed": True},
    }
    pv_new_both = mod.handle_mrp_compile(
        {"db": "newnuvo", "items": new_items, "commit": False},
        caller_dry,
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_050,
    )
    assert pv_new_both["preview_token"].startswith("pmrp.")
    done_new_both = mod.handle_mrp_compile(
        {
            "db": "newnuvo",
            "items": new_items,
            "commit": True,
            "preview_token": pv_new_both["preview_token"],
            "note": "翁杏娟确认编制新罗孚测试计划",
        },
        caller_commit,
        ensure_session_fn=backend.ensure_session,
        query_fn=backend.query,
        exec_fn=backend.exec,
        now_ts=1_700_000_055,
    )
    assert done_new_both["ok"] is True
    assert done_new_both["mode"] == "commit"
    assert done_new_both["database"] == "newnuvo"
    for blocked in ("nuvo", "maixu"):
        with pytest.raises(AdapterError) as exc_blk:
            mod.handle_mrp_compile(
                {"db": blocked, "items": [{"order_no": "O1", "item_no": "I1"}], "commit": False},
                caller_dry,
                ensure_session_fn=backend.ensure_session,
                query_fn=backend.query,
                exec_fn=backend.exec,
                now_ts=1_700_000_060,
            )
        assert exc_blk.value.code == "DB_WRITE_RESTRICTED"


def test_pseudo_order_filter_list_only_and_truncation_flag(env_setup: Path) -> None:
    captured_sqls: list[str] = []
    backend = _FakeErpBackend()

    def spy_query(session_file: Path | None, db: str, sql: str) -> str:
        captured_sqls.append(sql)
        return backend.query(session_file, db, sql)

    res_list = mod.handle_request(
        {"action": "erp_mrp_compile_list", "arguments": {"db": "newnuvo", "limit": 1}, "caller": _caller()},
        query_fn=spy_query,
    )
    list_sql = next(s for s in captured_sqls if "FROM kc_ddjh d" in s and "SELECT TOP" in s)
    assert "NOT LIKE" in list_sql and "SELECT TOP 2" in list_sql
    assert res_list["summary"]["truncated"] is True
    assert res_list["summary"]["by_db"]["newnuvo"]["truncated"] is True

    captured_sqls.clear()
    mod._query_plans(None, "newnuvo", pairs=(mod.TargetPair(order_no="EMC测试板", item_no="02P1"),), query_fn=spy_query)
    pair_sql = captured_sqls[0]
    assert "NOT LIKE" not in pair_sql
