"""Unit and security-boundary tests for adapters/erp/erp_cg_plan_draft.py."""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from adapters._two_phase import AdapterError, TwoPhaseGuard
from adapters.erp import erp_cg_plan_draft as mod, erp_service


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
        "accounts": {"erp": erp_accounts if erp_accounts is not None else {"hangka": "wxj", "newnuvo": "wxj"}},
    }


class _FakeBackend:
    def __init__(self, *, perms: set[str] | None = None) -> None:
        self.perms = perms if perms is not None else {"010701", "010611"}
        self.ensure_calls: list[tuple[str, str]] = []
        self.query_dbs: list[str] = []
        self.query_sqls: list[str] = []
        self.exec_calls: list[tuple[str, list[str]]] = []
        self.items = {
            "H32083050011Q": ("5寸脚轮", "带刹", "只", "W", "22688", "柯尚水", "30"),
            "H3215H701111Q": ("门密封条框", "HPC7011W", "件", "W", "22704", "杨建芳", "0"),
            "H_NO_DEFAULTS": ("无默认值料", "S1", "只", "W", "", "", "0"),
            "H_MIX_CASE": ("大小写测试料", "M1", "只", "W", "s22691", "柯尚水", "9999999"),
        }
        self.suppliers = {"22688": "脚轮厂", "22704": "密封条厂", "S22691": "门板厂"}
        self.prices = {
            ("H32083050011Q", "22688"): ("20.42", "2026-12-17 00:00:00"),
            ("H3215H701111Q", "22704"): ("26", "2026-12-16 00:00:00"),
            ("H_MIX_CASE", "S22691"): ("12.5", "2026-12-18 00:00:00"),
        }
        self.existing: list[tuple[str, str, str, str, str, str]] = [
            ("2026122001", "H32083050011Q", "5", "2026-12-20", "新计划", "柯尚水"),
        ]

    def ensure_session(self, bh: str, db: str) -> Path:
        self.ensure_calls.append((bh, db))
        return Path(f"/tmp/fake-erp-{bh}-{db}.json")

    def query(self, _sf: Path | None, db: str, sql: str) -> str:
        self.query_dbs.append(db)
        self.query_sqls.append(sql)
        if "NUVO_CGPLAN_PERM~" in sql:
            lines = [f"NUVO_CGPLAN_PERM~{c}~END" for c in sorted(self.perms)]
            lines.append("NUVO_CGPLAN_PERM_DONE")
            return "\n".join(lines) + "\n"
        if "NUVO_CGPLAN_ITEM~" in sql:
            lines = []
            for code, meta in self.items.items():
                if mod.sql_ascii_expr(code) in sql:
                    lines.append(f"NUVO_CGPLAN_ITEM~{code}~{'~'.join(meta)}~END")
            lines.append("NUVO_CGPLAN_ITEM_DONE")
            return "\n".join(lines) + "\n"
        if "NUVO_CGPLAN_SUP~" in sql:
            lines = []
            for cno, cname in self.suppliers.items():
                if mod.sql_ascii_expr(cno) in sql or mod.sql_ascii_expr(cno.lower()) in sql:
                    lines.append(f"NUVO_CGPLAN_SUP~{cno}~{cname}~END")
            lines.append("NUVO_CGPLAN_SUP_DONE")
            return "\n".join(lines) + "\n"
        if "NUVO_CGPLAN_PRICE~" in sql:
            lines = []
            for (ino, cno), (prc, upd) in self.prices.items():
                if mod.sql_ascii_expr(ino) in sql and (
                    mod.sql_ascii_expr(cno) in sql or mod.sql_ascii_expr(cno.lower()) in sql
                ):
                    lines.append(f"NUVO_CGPLAN_PRICE~{ino}~{cno}~{prc}~{upd}~END")
            lines.append("NUVO_CGPLAN_PRICE_DONE")
            return "\n".join(lines) + "\n"
        if "NUVO_CGPLAN_EXIST~" in sql:
            lines = [
                f"NUVO_CGPLAN_EXIST~{'~'.join(r)}~END"
                for r in self.existing
                if mod.sql_ascii_expr(r[1]) in sql
            ]
            lines.append("NUVO_CGPLAN_EXIST_DONE")
            return "\n".join(lines) + "\n"
        raise AssertionError(f"Unexpected SQL: {sql}")

    def exec(self, subcmd: str, args: list[str]) -> str:
        assert subcmd == "tx-plan"
        assert "-Note" not in args
        plan_path = Path(args[args.index("-PlanFile") + 1])
        plan_doc = json.loads(plan_path.read_text(encoding="utf-8"))
        assert plan_doc["op"] == "cg-plan-new"
        assert plan_doc["menu_cdbhs"] == ["010701", "010611"]
        self.exec_calls.append((subcmd, list(args)))
        commit = "-Commit" in args
        pno_map: dict[str, str] = {}
        seq = 1
        rows = []
        idx = 0
        for stmt in plan_doc["stmts"]:
            m = re.search(
                r"VALUES\((@pno_\d+), '([^']*)', (?:'([^']*)'|NULL), ([0-9.]+), ([0-9.]+), 0, [0-9.]+, [0-9.]+, [0-9.]+, [0-9.]+, [0-9.]+, 0, (?:'([^']*)'|NULL), '([^']*)'",
                stmt,
            )
            if not m:
                continue
            idx += 1
            pvar, item_no, client_no, price_tax, jhsl, cgy, yqdhrq = m.groups()
            if pvar not in pno_map:
                pno_map[pvar] = f"20261223{seq:02d}"
                seq += 1
            rows.append(
                f"NUVO_CGPLAN_ROW~{idx}~{pno_map[pvar]}~{item_no}~{client_no or ''}"
                f"~{cgy or ''}~{jhsl}~{price_tax}~{yqdhrq}~新计划~翁杏娟~END"
            )
        assert rows, "No INSERT cg_plan_account statements found in tx-plan"
        marker = "[committed]" if commit else "[dry-run] rolled back"
        return "\n".join(rows + [marker]) + "\n"


@pytest.fixture(autouse=True)
def _set_preview_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-preview-secret-cg-plan-32bytes")


def _guard(tmp_path: Path) -> TwoPhaseGuard:
    return TwoPhaseGuard(
        prefix="pcgp",
        used_store_path=tmp_path / "used.json",
        minted_store_path=tmp_path / "minted.json",
        known_prefixes=("pcgp", "pplan", "pmrp"),
    )


def test_registered_in_erp_service() -> None:
    tools = {t["name"]: t for t in erp_service.describe_tools()["tools"]}
    assert "erp_cg_plan_draft" in tools
    assert tools["erp_cg_plan_draft"]["lock"] == "erp_cg_plan_draft"
    assert tools["erp_cg_plan_draft"]["dry_run_when"] == {"commit": False}


def test_hangka_only_blocks_newnuvo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NUVO_ERP_CG_PLAN_ALLOWED_DBS", raising=False)
    fb = _FakeBackend()
    with pytest.raises(AdapterError) as exc_info:
        mod.execute_cg_plan_draft(
            {"database": "newnuvo", "items": [{"item_no": "H32083050011Q", "jhsl": 10}]},
            _caller(),
            ensure_session_fn=fb.ensure_session,
            query_fn=fb.query,
            exec_fn=fb.exec,
            guard=_guard(tmp_path),
            audit_log_path=tmp_path / "audit.jsonl",
        )
    assert exc_info.value.code == "DATABASE_NOT_ALLOWED"


def test_newnuvo_allowlist_and_schema_enum_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = mod.describe_tools()["tools"][0]
    db_schema = tool["inputSchema"]["properties"]["database"]
    assert db_schema["enum"] == ["hangka", "newnuvo"]
    assert "default" not in db_schema
    assert tool["inputSchema"]["required"] == ["database", "items"]

    monkeypatch.setenv("NUVO_ERP_CG_PLAN_ALLOWED_DBS", " hangka , newnuvo ")
    fb = _FakeBackend()
    guard = _guard(tmp_path)
    audit = tmp_path / "audit-nn.jsonl"
    fixed_today = date(2026, 12, 31)

    # Omitting or passing empty database MUST fail instead of silently defaulting to hangka.
    for bad_args in (
        {"items": [{"item_no": "H32083050011Q", "jhsl": 1}]},
        {"database": "", "items": [{"item_no": "H32083050011Q", "jhsl": 1}]},
        {"database": "   ", "items": [{"item_no": "H32083050011Q", "jhsl": 1}]},
    ):
        with pytest.raises(AdapterError) as exc_miss:
            mod.execute_cg_plan_draft(
                bad_args,
                _caller(run_id="miss-db"),
                ensure_session_fn=fb.ensure_session,
                query_fn=fb.query,
                exec_fn=fb.exec,
                guard=guard,
            )
        assert exc_miss.value.code == "INVALID_DATABASE"

    dry = mod.execute_cg_plan_draft(
        {"database": "newnuvo", "items": [{"item_no": "H32083050011Q", "jhsl": 6}]},
        _caller(run_id="nn-1"),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=guard,
        audit_log_path=audit,
        today=fixed_today,
        now_ts=2000,
    )
    assert dry["mode"] == "dry_run"
    assert dry["database"] == "newnuvo"
    assert dry["state"] == "新计划"

    done = mod.execute_cg_plan_draft(
        {
            "database": "newnuvo",
            "items": [{"item_no": "H32083050011Q", "jhsl": 6}],
            "commit": True,
            "preview_token": dry["preview_token"],
            "note": "翁杏娟确认，录入新罗孚采购计划草稿",
        },
        _caller(run_id="nn-2"),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=guard,
        audit_log_path=audit,
        today=fixed_today,
        now_ts=2020,
    )
    assert done["mode"] == "committed"
    assert done["database"] == "newnuvo"
    assert fb.ensure_calls == [("wxj", "newnuvo"), ("wxj", "newnuvo")]
    assert set(fb.query_dbs) == {"newnuvo"}
    assert len(fb.exec_calls) == 2
    for _sub, argv in fb.exec_calls:
        assert argv[argv.index("-Database") + 1] == "newnuvo"
        assert argv[argv.index("-SessionFile") + 1].endswith("fake-erp-wxj-newnuvo.json")
    rec = json.loads(audit.read_text(encoding="utf-8").strip())
    assert rec["database"] == "newnuvo" and rec["operator_bh"] == "wxj"

    # Mixed-case client_no matches supplier & price without silent default_zero, and insane pur_lead won't overflow.
    mix = mod.execute_cg_plan_draft(
        {"database": "newnuvo", "items": [{"item_no": "H_MIX_CASE", "jhsl": 2}]},
        _caller(run_id="nn-mix"),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=guard,
        today=fixed_today,
        now_ts=2030,
    )
    assert mix["items"][0]["client_name"] == "门板厂"
    assert mix["items"][0]["price_tax"] == "12.5000"
    assert mix["items"][0]["price_source"] == "supplier_price"
    assert mix["items"][0]["yqdhrq"] == "2027-01-07"

    # hangka still works while both are enabled.
    hk = mod.execute_cg_plan_draft(
        {"database": "hangka", "items": [{"item_no": "H32083050011Q", "jhsl": 1}]},
        _caller(run_id="hk-both"),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=guard,
        today=fixed_today,
        now_ts=2040,
    )
    assert hk["database"] == "hangka" and hk["mode"] == "dry_run"

    for blocked_db in ("nuvo", "maixu"):
        with pytest.raises(AdapterError) as exc_blk:
            mod.execute_cg_plan_draft(
                {"database": blocked_db, "items": [{"item_no": "H32083050011Q", "jhsl": 1}]},
                _caller(),
                ensure_session_fn=fb.ensure_session,
                query_fn=fb.query,
                exec_fn=fb.exec,
                guard=guard,
            )
        assert exc_blk.value.code == "DATABASE_NOT_ALLOWED"

    for empty_val in (" , ", "", "   "):
        monkeypatch.setenv("NUVO_ERP_CG_PLAN_ALLOWED_DBS", empty_val)
        for closed_db in ("hangka", "newnuvo"):
            with pytest.raises(AdapterError) as exc_closed:
                mod.execute_cg_plan_draft(
                    {"database": closed_db, "items": [{"item_no": "H32083050011Q", "jhsl": 1}]},
                    _caller(),
                    ensure_session_fn=fb.ensure_session,
                    query_fn=fb.query,
                    exec_fn=fb.exec,
                    guard=guard,
                )
            assert exc_closed.value.code == "DATABASE_NOT_ALLOWED"


def test_dryrun_autofill_group_by_buyer_and_two_phase_commit(tmp_path: Path) -> None:
    fb = _FakeBackend()
    guard = _guard(tmp_path)
    audit = tmp_path / "audit.jsonl"
    fixed_today = date(2026, 12, 23)

    dry = mod.execute_cg_plan_draft(
        {
            "database": "hangka",
            "items": [
                {"item_no": "H32083050011Q", "jhsl": 20},
                {"item_no": "H3215H701111Q", "jhsl": 8},
            ],
        },
        _caller(run_id="turn-1"),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=guard,
        audit_log_path=audit,
        today=fixed_today,
        now_ts=1000,
    )
    assert dry["mode"] == "dry_run"
    assert dry["state"] == "新计划"
    assert dry["plan_count"] == 2
    assert dry["row_count"] == 2
    assert dry["total_jhsl"] == "28"
    assert dry["total_amount_est"] == "616.40"
    assert dry["preview_token"].startswith("pcgp.")
    assert len(dry["existing_open_plans"]) == 1
    assert dry["items"][0]["client_no"] == "22688"
    assert dry["items"][0]["cgy"] == "柯尚水"
    assert dry["items"][0]["price_tax"] == "20.4200"
    assert dry["items"][0]["yqdhrq"] == "2027-01-22"  # +30d pur_lead
    assert dry["items"][1]["cgy"] == "杨建芳"
    assert dry["items"][1]["yqdhrq"] == "2026-12-30"  # default +7d

    # Same-turn commit MUST be rejected
    with pytest.raises(AdapterError) as exc_same:
        mod.execute_cg_plan_draft(
            {
                "database": "hangka",
                "items": [
                    {"item_no": "H32083050011Q", "jhsl": 20},
                    {"item_no": "H3215H701111Q", "jhsl": 8},
                ],
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "翁杏娟确认，录入采购计划草稿",
            },
            _caller(run_id="turn-1"),
            ensure_session_fn=fb.ensure_session,
            query_fn=fb.query,
            exec_fn=fb.exec,
            guard=guard,
            audit_log_path=audit,
            today=fixed_today,
            now_ts=1010,
        )
    assert "TURN" in exc_same.value.code or "SAME" in exc_same.value.code

    # Next-turn commit succeeds and writes audit log
    done = mod.execute_cg_plan_draft(
        {
            "database": "hangka",
            "items": [
                {"item_no": "H32083050011Q", "jhsl": 20},
                {"item_no": "H3215H701111Q", "jhsl": 8},
            ],
            "commit": True,
            "preview_token": dry["preview_token"],
            "note": "翁杏娟确认，录入杭咖采购计划草稿",
        },
        _caller(run_id="turn-2"),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=guard,
        audit_log_path=audit,
        today=fixed_today,
        now_ts=1020,
    )
    assert done["mode"] == "committed"
    assert done["plan_count"] == 2
    assert done["state"] == "新计划"
    assert audit.is_file()
    rec = json.loads(audit.read_text(encoding="utf-8").strip())
    assert rec["row_count"] == 2 and rec["operator_bh"] == "wxj"


def test_group_by_buyer_false_merges_single_plan_no(tmp_path: Path) -> None:
    fb = _FakeBackend()
    res = mod.execute_cg_plan_draft(
        {
            "database": "hangka",
            "group_by_buyer": False,
            "items": [
                {"item_no": "H32083050011Q", "jhsl": 5},
                {"item_no": "H3215H701111Q", "jhsl": 3},
            ],
        },
        _caller(),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=_guard(tmp_path),
        today=date(2026, 12, 23),
        now_ts=1000,
    )
    assert res["plan_count"] == 1


def test_group_chat_commit_blocked(tmp_path: Path) -> None:
    fb = _FakeBackend()
    with pytest.raises(AdapterError) as exc_info:
        mod.execute_cg_plan_draft(
            {
                "database": "hangka",
                "items": [{"item_no": "H32083050011Q", "jhsl": 5}],
                "commit": True,
                "preview_token": "pcgp.fake.token",
                "note": "群聊尝试提交",
            },
            _caller(chat_type="group"),
            ensure_session_fn=fb.ensure_session,
            query_fn=fb.query,
            exec_fn=fb.exec,
            guard=_guard(tmp_path),
        )
    assert exc_info.value.code == "DM_ONLY"


def test_duplicate_item_and_cp936_length_and_price_drift_blocked(tmp_path: Path) -> None:
    fb = _FakeBackend()
    guard = _guard(tmp_path)

    with pytest.raises(AdapterError) as exc_dup:
        mod.execute_cg_plan_draft(
            {
                "database": "hangka",
                "items": [
                    {"item_no": "H32083050011Q", "jhsl": 1},
                    {"item_no": "h32083050011q", "jhsl": 2},
                ]
            },
            _caller(),
            ensure_session_fn=fb.ensure_session,
            query_fn=fb.query,
            exec_fn=fb.exec,
            guard=guard,
        )
    assert exc_dup.value.code == "INVALID_ARG"

    with pytest.raises(AdapterError) as exc_len:
        mod.execute_cg_plan_draft(
            {"database": "hangka", "items": [{"item_no": "H32083050011Q", "jhsl": 1, "remark": "备" * 51}]},
            _caller(),
            ensure_session_fn=fb.ensure_session,
            query_fn=fb.query,
            exec_fn=fb.exec,
            guard=guard,
        )
    assert exc_len.value.code == "FIELD_TOO_LONG"

    dry = mod.execute_cg_plan_draft(
        {"database": "hangka", "items": [{"item_no": "H32083050011Q", "jhsl": 10}]},
        _caller(run_id="r1"),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=guard,
        today=date(2026, 12, 23),
        now_ts=2000,
    )
    # Supplier price changes before commit -> digest mismatch blocks commit!
    fb.prices[("H32083050011Q", "22688")] = ("21.00", "2026-12-23 12:00:00")
    with pytest.raises(AdapterError) as exc_drift:
        mod.execute_cg_plan_draft(
            {
                "database": "hangka",
                "items": [{"item_no": "H32083050011Q", "jhsl": 10}],
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "翁杏娟确认提交",
            },
            _caller(run_id="r2"),
            ensure_session_fn=fb.ensure_session,
            query_fn=fb.query,
            exec_fn=fb.exec,
            guard=guard,
            today=date(2026, 12, 23),
            now_ts=2020,
        )
    assert "MISMATCH" in exc_drift.value.code or "DIGEST" in exc_drift.value.code


def test_missing_buyer_and_zero_price_reported_and_verify_mismatch(tmp_path: Path) -> None:
    fb = _FakeBackend()
    res = mod.execute_cg_plan_draft(
        {"database": "hangka", "items": [{"item_no": "H_NO_DEFAULTS", "jhsl": Decimal("3")}]},
        _caller(),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=_guard(tmp_path),
        today=date(2026, 12, 23),
    )
    assert res["missing_buyer_items"] == ["H_NO_DEFAULTS"]
    assert res["zero_price_items"] == ["H_NO_DEFAULTS"]

    with pytest.raises(AdapterError) as exc_ver:
        mod._parse_verified_rows(
            "NUVO_CGPLAN_ROW~1~2026122301~H32083050011Q~22688~柯尚水~10~20.42~2026-12-30~已审批~翁杏娟~END\n",
            ["H32083050011Q"],
        )
    assert exc_ver.value.code == "ERP_VERIFY_MISMATCH"


def test_permission_denied_when_missing_010701_and_010611(tmp_path: Path) -> None:
    fb = _FakeBackend(perms=set())
    with pytest.raises(AdapterError) as exc_info:
        mod.execute_cg_plan_draft(
            {"database": "hangka", "items": [{"item_no": "H32083050011Q", "jhsl": 1}]},
            _caller(),
            ensure_session_fn=fb.ensure_session,
            query_fn=fb.query,
            exec_fn=fb.exec,
            guard=_guard(tmp_path),
        )
    assert exc_info.value.code == "ERP_PERMISSION_DENIED"


def _has_order_by_with_union(sql: str) -> bool:
    upper = sql.upper()
    return bool(re.search(r"\bUNION\b", upper) and re.search(r"\bORDER\s+BY\b", upper))


def test_sql_server_2000_no_order_by_with_union_and_deterministic_price_tie_break(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_ERP_CG_PLAN_ALLOWED_DBS", "hangka,newnuvo")
    fb = _FakeBackend()
    mod.execute_cg_plan_draft(
        {"database": "newnuvo", "items": [{"item_no": "H32083050011Q", "jhsl": 1}]},
        _caller(),
        ensure_session_fn=fb.ensure_session,
        query_fn=fb.query,
        exec_fn=fb.exec,
        guard=_guard(tmp_path),
        today=date(2026, 12, 31),
    )
    assert fb.query_sqls
    for sql in fb.query_sqls:
        assert not _has_order_by_with_union(sql), f"ORDER BY combined with UNION: {sql}"
    exist_sql = next(s for s in fb.query_sqls if "NUVO_CGPLAN_EXIST~" in s)
    assert exist_sql.startswith("SELECT TOP 500 'NUVO_CGPLAN_EXIST~'")
    assert "UNION ALL SELECT 'NUVO_CGPLAN_EXIST_DONE'" in exist_sql

    # Python-side desc sort and 200-row cap for _fetch_existing_plans
    def _q_many(_sf: Path | None, _db: str, _sql: str) -> str:
        lines = [
            f"NUVO_CGPLAN_EXIST~202612{i:04d}~H1~1~2026-12-{(i % 28) + 1:02d}~新计划~柯~END"
            for i in range(1, 215)
        ]
        lines.append("NUVO_CGPLAN_EXIST_DONE")
        return "\n".join(lines) + "\n"

    got_plans = mod._fetch_existing_plans(Path("/tmp/s"), "newnuvo", ["H1"], _q_many)
    assert len(got_plans) == 200
    assert (got_plans[0]["bzrq"], got_plans[0]["plan_no"]) >= (got_plans[1]["bzrq"], got_plans[1]["plan_no"])
    assert (got_plans[-2]["bzrq"], got_plans[-2]["plan_no"]) >= (got_plans[-1]["bzrq"], got_plans[-1]["plan_no"])

    # Deterministic tie-break on identical last_updatedate regardless of row order
    def _q_asc(_sf: Path | None, _db: str, _sql: str) -> str:
        return (
            "NUVO_CGPLAN_PRICE~H1~S1~12.5000~2026-12-18 00:00:00~END\n"
            "NUVO_CGPLAN_PRICE~H1~S1~11.8000~2026-12-18 00:00:00~END\n"
            "NUVO_CGPLAN_PRICE~H1~S1~9.9000~2026-12-17 00:00:00~END\n"
            "NUVO_CGPLAN_PRICE_DONE\n"
        )

    def _q_desc(_sf: Path | None, _db: str, _sql: str) -> str:
        return (
            "NUVO_CGPLAN_PRICE~H1~S1~11.8000~2026-12-18 00:00:00~END\n"
            "NUVO_CGPLAN_PRICE~H1~S1~12.5000~2026-12-18 00:00:00~END\n"
            "NUVO_CGPLAN_PRICE~H1~S1~9.9000~2026-12-17 00:00:00~END\n"
            "NUVO_CGPLAN_PRICE_DONE\n"
        )

    assert mod._fetch_supplier_prices(Path("/tmp/s"), "newnuvo", [("H1", "S1")], _q_asc) == {
        ("H1", "S1"): Decimal("11.8000")
    }
    assert mod._fetch_supplier_prices(Path("/tmp/s"), "newnuvo", [("H1", "S1")], _q_desc) == {
        ("H1", "S1"): Decimal("11.8000")
    }
