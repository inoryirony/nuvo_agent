from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.sksoft_erp import erp_sql  # noqa: E402


def _strip_sql_literals(sql: str) -> str:
    return re.sub(r"'(?:''|[^'])*'", "''", sql)


def _assert_balanced_parens(sql: str) -> None:
    stripped = _strip_sql_literals(sql)
    depth = 0
    for ch in stripped:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            assert depth >= 0, f"Unbalanced ')' in SQL: {sql[:200]}"
    assert depth == 0, f"Unbalanced '(' (depth={depth}) in SQL: {sql[:200]}"


def _assert_plan_invariants(plan: erp_sql.TxPlan) -> None:
    data = plan.to_dict()
    assert re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", data["op"])
    assert 1 <= len(data["menu_cdbhs"]) <= 10
    assert all(re.fullmatch(r"\d{6}", m) for m in data["menu_cdbhs"])
    assert 1 <= len(data["stmts"]) <= 2500
    assert data["verify_sql"].strip()
    for stmt in data["stmts"]:
        assert stmt.strip()
        _assert_balanced_parens(stmt)
        # Allow `;` only in the canonical RAISERROR ...; ROLLBACK TRAN; RETURN END block
        stripped = _strip_sql_literals(stmt)
        stripped_no_abort = re.sub(
            r"RAISERROR\([^)]*\);\s*ROLLBACK TRAN;\s*RETURN\s+END",
            "ABORT_GUARD",
            stripped,
        )
        assert ";" not in stripped_no_abort, f"Unexpected ';' in stmt: {stmt[:200]}"
    _assert_balanced_parens(data["verify_sql"])


def test_primitives_and_tx_plan_file_cleanup() -> None:
    assert erp_sql.sql_lit("a'b") == "'a''b'"
    assert erp_sql.num_lit("12.345", 2) == "12.35"
    assert erp_sql.num_lit(10) == "10"
    erp_sql.validate_date_ymd("jhrq", "2027-01-11")
    with pytest.raises(ValueError, match="not a valid calendar date"):
        erp_sql.validate_date_ymd("jhrq", "2026-02-30")
    with pytest.raises(ValueError, match="forbidden character"):
        erp_sql.validate_no_forbidden_chars("remark", "ok; DROP TABLE x")
    with pytest.raises(ValueError, match="forbidden"):
        erp_sql.validate_no_forbidden_chars("remark", "ok--comment")
    with pytest.raises(ValueError, match="forbidden"):
        erp_sql.validate_no_forbidden_chars("remark", "prefix {{SESSION_YHMC_LIT}}")
    with pytest.raises(ValueError, match="forbidden"):
        erp_sql.validate_no_forbidden_chars("remark", "tag }}")
    with pytest.raises(ValueError, match="GBK bytes"):
        erp_sql.validate_cp936_field("remark", "中" * 6, 10)
    with pytest.raises(ValueError, match="GBK|CP936"):
        erp_sql.validate_cp936_field("remark", "emoji 😀", 40)

    plan = erp_sql.build_grant_plan("jya", "010705", note="测试备注")
    with erp_sql.write_tx_plan_file(plan) as p:
        assert p.exists()
        raw = p.read_text(encoding="utf-8")
        assert '"op": "grant"' in raw
        assert "测试备注" in raw
        parent = p.parent
    assert not p.exists()
    assert not parent.exists()


def test_build_grant_and_revoke_plans() -> None:
    gp = erp_sql.build_grant_plan("jya", "010705", note="开通采购计划查询")
    _assert_plan_invariants(gp)
    assert gp.op == "grant"
    assert gp.menu_cdbhs == ("010117",)
    assert gp.target == "jya"
    assert len(gp.stmts) == 2
    assert gp.stmts[0].startswith("DELETE FROM xt_yhqx ")
    assert gp.stmts[1].startswith("INSERT xt_yhqx(")
    assert "cdbh='010705'" in gp.stmts[0]
    assert gp.verify_sql.startswith("SELECT ")
    assert re.search(r"\bxt_yh\b", _strip_sql_literals(gp.verify_sql).lower()) is None

    gp_all = erp_sql.build_grant_plan("jya", "ALL")
    _assert_plan_invariants(gp_all)
    assert "1=1" in gp_all.stmts[0]

    gp_wild = erp_sql.build_grant_plan("jya", "0107*")
    _assert_plan_invariants(gp_wild)
    assert "LIKE '0107%'" in gp_wild.stmts[0]

    rp = erp_sql.build_revoke_plan("jya", "010705")
    _assert_plan_invariants(rp)
    assert rp.op == "revoke"
    assert rp.menu_cdbhs == ("010117",)
    assert rp.stmts[0].startswith("DELETE FROM xt_yhqx ")
    assert rp.stmts[1].startswith("INSERT xt_yhqx(")
    assert "0, 1" in rp.stmts[1]

    with pytest.raises(ValueError, match="target"):
        erp_sql.build_grant_plan("bad'user", "010705")
    with pytest.raises(ValueError, match="cdbh"):
        erp_sql.build_grant_plan("jya", "1")
    with pytest.raises(ValueError, match="cdbh"):
        erp_sql.build_grant_plan("jya", "bad'cdbh")


def test_build_plan_new_plan_atomic_item_source_and_guards() -> None:
    plan = erp_sql.build_plan_new_plan(
        {
            "order_no": "PO.P026A09009",
            "jhrq": "2027-01-11",
            "items": [
                {"item_no": "02WB12V161AQ", "scsl": "10", "price": "5.5", "xs_money": "55", "remark": "测试单", "order_mt": "标准"},
            ],
        },
        note="蔡丽娟确认提交",
    )
    _assert_plan_invariants(plan)
    assert plan.op == "plan-new"
    assert plan.menu_cdbhs == ("010601",)
    assert plan.note == "蔡丽娟确认提交"
    joined = "\n".join(plan.stmts)
    assert "FROM jc_itemdata i WHERE i.item_no='02WB12V161AQ'" in joined
    assert "NULLIF(RTRIM(ISNULL(i.item_source,'')), '')" in joined
    assert "@@ROWCOUNT <> 1" in joined
    assert erp_sql.SESSION_YHMC_LIT in joined
    assert "NUVO_PLAN_ROW~" in plan.verify_sql

    with pytest.raises(ValueError, match="duplicate item_no"):
        erp_sql.build_plan_new_plan(
            {
                "order_no": "PO.1",
                "jhrq": "2027-01-11",
                "items": [{"item_no": "ABC", "scsl": "1"}, {"item_no": "abc", "scsl": "2"}],
            }
        )
    with pytest.raises(ValueError, match="scsl"):
        erp_sql.build_plan_new_plan({"order_no": "PO.1", "jhrq": "2027-01-11", "items": [{"item_no": "ABC", "scsl": "0"}]})
    with pytest.raises(ValueError, match="forbidden"):
        erp_sql.build_plan_new_plan(
            {"order_no": "PO.1", "jhrq": "2027-01-11", "items": [{"item_no": "ABC", "scsl": "1", "remark": "x~y"}]}
        )


def test_build_po_confirm_plan_stages_and_commit_baselines() -> None:
    dry = erp_sql.build_po_confirm_plan(
        {"stage": "buyer_confirm", "po_nos": ["2026003341", "2026003342"]},
        commit=False,
    )
    _assert_plan_invariants(dry)
    assert dry.op == "po-confirm"
    assert dry.menu_cdbhs == ("010707",)
    joined_dry = "\n".join(dry.stmts)
    assert "UPDLOCK, HOLDLOCK" in joined_dry
    assert "status='采购员确认'" in joined_dry
    assert "NUVO_PO_CONFIRM_ROW~" in dry.verify_sql
    assert erp_sql.SESSION_YHMC_LIT not in joined_dry

    with pytest.raises(ValueError, match="expected_line_count"):
        erp_sql.build_po_confirm_plan({"stage": "buyer_confirm", "po_nos": ["2026003341"]}, commit=True)

    c_audit = erp_sql.build_po_confirm_plan(
        {
            "stage": "audit_confirm",
            "po_nos": ["2026003341"],
            "expected_line_count": 2,
            "expected_total_amount": "123.45",
            "expected_total_qty": "10.0000",
        },
        commit=True,
        note="姚虎确认审核",
    )
    _assert_plan_invariants(c_audit)
    assert c_audit.menu_cdbhs == ("010708",)
    joined_audit = "\n".join(c_audit.stmts)
    assert "ok_man=" + erp_sql.SESSION_YHMC_LIT in joined_audit
    assert "CAST(123.45 AS decimal(18,2))" in joined_audit
    assert "CAST(10.0000 AS decimal(18,4))" in joined_audit
    assert "HAVING COUNT(*)=2" in joined_audit
    assert c_audit.note == "姚虎确认审核"

    with pytest.raises(ValueError, match="duplicate"):
        erp_sql.build_po_confirm_plan({"stage": "buyer_confirm", "po_nos": ["2026003341", "2026003341"]})


def test_build_mrp_compile_plan_sql2000_and_toctou() -> None:
    plan = erp_sql.build_mrp_compile_plan(
        {
            "items": [
                {
                    "order_no": "PO.211479-泰",
                    "item_no": "02CSD12U22AQ",
                    "expected_scsl": "100",
                    "expected_sum_xqsl": "633",
                    "expected_mrp_cnt": 4,
                    "expected_max_lvl": 3,
                    "expected_m_cnt": 2,
                    "expected_w_cnt": 1,
                    "expected_x_cnt": 1,
                    "expected_rkbj_n_cnt": 1,
                    "expected_client_no_cnt": 1,
                    "expected_custom2_yes_cnt": 0,
                }
            ]
        },
        commit=True,
        note="确认编制",
    )
    _assert_plan_invariants(plan)
    assert plan.op == "mrp-compile"
    assert plan.menu_cdbhs == ("010604",)
    joined = "\n".join(plan.stmts)
    assert "DECLARE @mrp_tmp TABLE" in joined
    assert "UPDLOCK, HOLDLOCK" in joined
    assert "COLLATE Chinese_PRC_CI_AS" not in joined  # uses DB default; no SQL 2005+ syntax
    assert "HAVING COUNT(*)=4 " in joined
    assert "SUM(CASE WHEN LOWER(LTRIM(RTRIM(ISNULL(rkbj,''))))='n' THEN 1 ELSE 0 END)=1 " in joined
    assert "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(client_no,'')))<>'' THEN 1 ELSE 0 END)=1 " in joined
    assert "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(custom2,'')))='是' THEN 1 ELSE 0 END)=0)" in joined
    assert erp_sql.SESSION_YHMC_LIT in joined
    assert "NUVO_MRP_COMPILE_ROW~" in plan.verify_sql

    with pytest.raises(ValueError, match=r"expected_\* baseline"):
        erp_sql.build_mrp_compile_plan(
            {"items": [{"order_no": "PO.1", "item_no": "A"}]},
            commit=True,
        )


def test_build_cg_plan_new_plan_grouping_and_sql2000_guards() -> None:
    plan = erp_sql.build_cg_plan_new_plan(
        {
            "group_by_buyer": True,
            "items": [
                {"item_no": "ITEM-1", "client_no": "S01", "cgy": "翁杏娟", "jhsl": "10", "price_tax": "1.25", "yqdhrq": "2027-01-15"},
                {"item_no": "ITEM-2", "client_no": "S02", "cgy": "叶贵桃", "jhsl": "20", "price_tax": "2.5", "yqdhrq": "2027-01-16"},
            ],
        },
        note="采购计划测试",
    )
    _assert_plan_invariants(plan)
    assert plan.op == "cg-plan-new"
    assert plan.menu_cdbhs == ("010701", "010611")
    joined = "\n".join(plan.stmts)
    assert "COLLATE Chinese_PRC_BIN" in joined
    assert "COUNT(DISTINCT UPPER(RTRIM(item_no)))" in joined
    assert "COUNT(DISTINCT UPPER(RTRIM(client_no)))" in joined
    assert "UPDLOCK, HOLDLOCK" in joined
    assert "@pno_0" in joined and "@pno_1" in joined
    assert erp_sql.SESSION_YHMC_LIT in joined
    assert "NUVO_CGPLAN_ROW~" in plan.verify_sql

    merged = erp_sql.build_cg_plan_new_plan(
        {
            "group_by_buyer": False,
            "items": [
                {"item_no": "ITEM-1", "client_no": "S01", "cgy": "翁杏娟", "jhsl": "10", "price_tax": "1.25", "yqdhrq": "2027-01-15"},
                {"item_no": "ITEM-2", "client_no": "S02", "cgy": "叶贵桃", "jhsl": "20", "price_tax": "2.5", "yqdhrq": "2027-01-16"},
            ],
        }
    )
    _assert_plan_invariants(merged)
    merged_joined = "\n".join(merged.stmts)
    assert "@pno_0" in merged_joined and "@pno_1" not in merged_joined

    # Mixed-case supplier codes deduplicate case-insensitively (SQL Server CI collation)
    mixed_sup = erp_sql.build_cg_plan_new_plan(
        {
            "group_by_buyer": True,
            "items": [
                {"item_no": "ITEM-1", "client_no": "s01", "cgy": "翁杏娟", "jhsl": "10", "price_tax": "1.25", "yqdhrq": "2027-01-15"},
                {"item_no": "ITEM-2", "client_no": "S01", "cgy": "翁杏娟", "jhsl": "20", "price_tax": "2.5", "yqdhrq": "2027-01-16"},
            ],
        }
    )
    _assert_plan_invariants(mixed_sup)
    mixed_joined = "\n".join(mixed_sup.stmts)
    assert "COUNT(DISTINCT UPPER(RTRIM(client_no))) FROM cg_supply_info WHERE client_no IN ('s01')) <> 1" in mixed_joined


def test_build_mrp_compile_plan_20_rows_commit_within_limit() -> None:
    items = [
        {
            "order_no": f"PO.{i:04d}",
            "item_no": f"ITEM{i:04d}",
            "expected_scsl": "100",
            "expected_sum_xqsl": "200",
            "expected_mrp_cnt": 2,
            "expected_max_lvl": 2,
            "expected_m_cnt": 1,
            "expected_w_cnt": 1,
            "expected_x_cnt": 0,
            "expected_rkbj_n_cnt": 0,
            "expected_client_no_cnt": 0,
            "expected_custom2_yes_cnt": 0,
        }
        for i in range(20)
    ]
    plan = erp_sql.build_mrp_compile_plan({"items": items}, commit=True, note="20行批量编制")
    _assert_plan_invariants(plan)
    assert len(plan.stmts) == 606
    assert len(plan.stmts) <= erp_sql.MAX_TX_PLAN_STMTS


def test_erp_ps1_tx_plan_static_hardening_invariants() -> None:
    ps1 = (REPO_ROOT / "services" / "sksoft_erp" / "erp.ps1").read_text(encoding="utf-8")
    assert "$cDepth = 1" in ps1
    start = ps1.index("'tx-plan' {")
    end = ps1.index("'smt-accept-new' {", start)
    block = ps1[start:end]
    assert "-PathType Leaf" in block
    assert "$txItem.FullName" in block
    assert "PlanJsonB64" not in block
    assert "MrpJsonB64" not in block
    assert "PoJsonB64" not in block
    assert "CgPlanJsonB64" not in block
    assert "$txAllSafe" not in block
    assert "$txStmts.Count -gt 2500" in block
    assert "2097152" in block
    assert "xt_yh|xt_yhgx|yhmm|sysxlogins|syslogins" in block
    assert "forbids SQL comments outside literals" in block
    assert "grant/revoke statement shape rejected by whitelist" in block
    assert "grant/revoke verify_sql rejected by whitelist" in block
    assert "$m0.Groups['cond'].Value -ceq $m1.Groups['cond'].Value" in block
    # Wave 2: dead Wave 1 PS branches deleted & server-side $txOpPolicy enforced
    for dead_cmd in ("'plan-new' {", "'po-confirm' {", "'mrp-compile' {", "'cg-plan-new' {"):
        assert dead_cmd not in ps1
    assert "$txOpPolicy = @{" in block
    for op in (
        "'grant'",
        "'revoke'",
        "'plan-new'",
        "'po-confirm'",
        "'mrp-compile'",
        "'cg-plan-new'",
        "'po-new'",
        "'po-status-confirm'",
        "'po-status-cancel'",
        "'stock-new'",
        "'po-inbound-new'",
    ):
        assert op in block
    assert "forbids hidden DML inside compound statement" in block
    assert "Get-EventCdbh $evNum" in block
    assert "verify_sql must be a pure SELECT without INTO/DML/DDL" in block


def test_build_po_new_plan_and_po_status_plan() -> None:
    plan = erp_sql.build_po_new_plan(
        client_no="00123",
        items=[
            {"item_no": "712KB3", "qty": "200.5", "price": "1.25"},
            {"item_no": "A002", "qty": "10", "price": None},
        ],
        delivery_date="2026-12-30",
        money_code="usd",
        tax_rate="13",
        dept_no="0107",
        stock_man="柯尚水",
        note="测试采购单",
    )
    _assert_plan_invariants(plan)
    assert plan.op == "po-new"
    assert plan.menu_cdbhs == ("010707",)
    joined = "\n".join(plan.stmts)
    assert "WITH (UPDLOCK, HOLDLOCK)" in joined
    assert "COLLATE Chinese_PRC_BIN" in joined
    assert "VALUES(@no, 1, '712KB3', 200.5, 0, 1.1062, 1.25, 221.79, 28.84, 250.63" in joined
    assert "CAST(ISNULL(i.price_plan,0) AS decimal(18,4)) / 1.13" in joined
    assert "FROM jc_itemdata i WHERE i.item_no='A002'" in joined
    assert "unknown -Client supplier" in joined
    assert "'USD'" in joined and "'0107'" in joined and "'柯尚水'" in joined
    assert "SELECT @no + CHAR(126) + RTRIM(status) + CHAR(126) + CAST(sum_money AS varchar)" in plan.verify_sql

    # Tax rate 0 preserves price_plan without division
    zero_tax = erp_sql.build_po_new_plan(
        client_no="00123",
        items=[{"item_no": "A002", "qty": "2"}],
        tax_rate=0,
    )
    _assert_plan_invariants(zero_tax)
    assert "/ 1." not in "\n".join(zero_tax.stmts)

    with pytest.raises(ValueError, match="calendar date"):
        erp_sql.build_po_new_plan(
            client_no="00123",
            items=[{"item_no": "A002", "qty": "1"}],
            delivery_date="2026-02-30",
        )

    p_ok = erp_sql.build_po_status_plan(stock_no="2026003089", status="confirmed", note="确认")
    _assert_plan_invariants(p_ok)
    assert p_ok.op == "po-status-confirm" and p_ok.menu_cdbhs == ("010708",)
    assert "'已确认'" in p_ok.stmts[0] and "ok_man=" in p_ok.stmts[0]

    p_cancel = erp_sql.build_po_status_plan(stock_no="2026003089", status="cancelled", note="取消")
    _assert_plan_invariants(p_cancel)
    assert p_cancel.op == "po-status-cancel" and p_cancel.menu_cdbhs == ("010711",)
    assert "'已取消'" in p_cancel.stmts[0] and "over_man=" in p_cancel.stmts[0]

    with pytest.raises(ValueError, match="confirmed\\|cancelled"):
        erp_sql.build_po_status_plan(stock_no="2026003089", status="deleted")


def test_build_stock_new_plan_variants_2000_rows_and_guards() -> None:
    parsed = erp_sql.parse_stock_items_arg("IT1:5;IT2:3:1.5:A-01:PO1:123")
    assert len(parsed) == 2 and parsed[1]["plan_xh"] == "123"
    plan = erp_sql.build_stock_new_plan(
        event_no="2002",
        warehouse="01",
        dept_no="010501",
        dj_no="DJ001",
        by_man="张三",
        items=parsed,
    )
    _assert_plan_invariants(plan)
    assert plan.op == "stock-new" and plan.menu_cdbhs == ("011008",)
    joined = "\n".join(plan.stmts)
    assert "FROM kc_event_type e WHERE e.event_no='2002'" in joined
    assert "UPDATE d SET d.order_no = m.order_no" in joined
    assert "plan reference (kc_mrp.id) not found" in joined
    assert "COLLATE Chinese_PRC_BIN" in joined

    # 1001 + po_no inherits supplier client_no
    p_1001 = erp_sql.build_stock_new_plan(
        event_no="1001",
        warehouse="01",
        po_no="2026003089",
        items=[{"item_no": "IT1", "qty": "5"}],
    )
    _assert_plan_invariants(p_1001)
    assert p_1001.menu_cdbhs == ("011001",)
    assert "unknown -PoNo purchase order" in "\n".join(p_1001.stmts)

    # 2000-row stress stays within MAX_TX_PLAN_STMTS (2500)
    big = [{"item_no": f"1J201N{i:04d}AQ", "qty": i + 1, "location": "A-01", "plan_xh": str(900000 + i)} for i in range(2000)]
    p_big = erp_sql.build_stock_new_plan(event_no="2002", warehouse="01", dept_no="010501", items=big)
    _assert_plan_invariants(p_big)
    assert len(p_big.stmts) <= erp_sql.MAX_TX_PLAN_STMTS

    # Two-sided events rejected & CP936 overflow rejected
    for bad_ev in ("1008", "2008", "1009", "2011", "9999"):
        with pytest.raises(ValueError):
            erp_sql.build_stock_new_plan(event_no=bad_ev, warehouse="01", items=[{"item_no": "IT1", "qty": 1}])
    with pytest.raises(ValueError, match="GBK bytes"):
        erp_sql.build_stock_new_plan(event_no="2002", warehouse="01", dj_no="测" * 11, items=[{"item_no": "IT1", "qty": 1}])


def test_build_po_inbound_new_plan_dual_menu_truncation_and_guards() -> None:
    assert erp_sql.truncate_cp936("送货单号ABCDE12345", 10) == "送货单号AB"
    plan = erp_sql.build_po_inbound_new_plan(
        po_no="2026003089",
        warehouse="01",
        delivery_no="送货单号ABCDE12345",
        items=[{"po_xh": 1, "qty": "10", "location": "A1"}, {"po_xh": 2, "qty": "20"}],
        allow_over=False,
        allow_loc_mismatch=False,
    )
    _assert_plan_invariants(plan)
    assert plan.op == "po-inbound-new"
    assert plan.menu_cdbhs == ("010718", "011001")
    joined = "\n".join(plan.stmts)
    assert "'送货单号AB'" in joined
    assert "'AI采购收货:' + " + erp_sql.SESSION_BH_LIT in joined
    assert "over-delivery blocked on PO line 1" in joined
    assert "location mismatch with existing kc_kczz.location on PO line 1" in joined
    assert "multi-location kc_kczz redline blocked on PO line 2" in joined
    assert "COLLATE Chinese_PRC_BIN" in joined

    ov = erp_sql.build_po_inbound_new_plan(
        po_no="2026003089",
        warehouse="01",
        delivery_no="2103238",
        items=[{"po_xh": 1, "qty": "10", "location": "A1"}],
        remark="加急",
        allow_over=True,
        allow_loc_mismatch=True,
    )
    _assert_plan_invariants(ov)
    ov_joined = "\n".join(ov.stmts)
    assert "over-delivery blocked" not in ov_joined
    assert "location mismatch" not in ov_joined
    assert "'加急'" in ov_joined

    with pytest.raises(ValueError, match="duplicate po_xh"):
        erp_sql.build_po_inbound_new_plan(
            po_no="2026003089",
            warehouse="01",
            delivery_no="2103238",
            items=[{"po_xh": 1, "qty": 10}, {"po_xh": 1, "qty": 5}],
        )

    # 276 rows fit MAX_TX_PLAN_STMTS (2500); 277 rejected cleanly
    p_276 = erp_sql.build_po_inbound_new_plan(
        po_no="2026003089",
        warehouse="01",
        delivery_no="2103238",
        items=[{"po_xh": i + 1, "qty": 1, "location": "A1"} for i in range(276)],
    )
    _assert_plan_invariants(p_276)
    with pytest.raises(ValueError, match="1..276"):
        erp_sql.build_po_inbound_new_plan(
            po_no="2026003089",
            warehouse="01",
            delivery_no="2103238",
            items=[{"po_xh": i + 1, "qty": 1, "location": "A1"} for i in range(277)],
        )


def test_wave2_review_regressions_sanitizer_and_policy() -> None:
    # P1 #5: -PlanFile regex must match standalone -PlanFile without matching foo-PlanFile
    from adapters.erp import erp_po, erp_purchase_inbound, erp_stock_pick

    for mod in (erp_po, erp_purchase_inbound, erp_stock_pick):
        out = mod._sanitize_output("usage: erp.ps1 tx-plan -PlanFile <p>")
        assert "-PlanFile" not in out and "tx-plan" not in out and "erp.ps1" not in out
        assert "foo-PlanFile" in mod._sanitize_output("foo-PlanFile")
        assert "[erp-channel]" in mod._sanitize_output("[reject] -PlanFile not found")

    # P0 #4: stock-new header/update canonical regexes match real builder output
    ps1 = (REPO_ROOT / "services" / "sksoft_erp" / "erp.ps1").read_text(encoding="utf-8")
    for needle in (
        "forbids cross-database/3-part identifiers",
        "forbids UPDATE ... FROM",
        "stock-new header INSERT shape rejected by whitelist",
        "stock-new sf_flag mismatch",
        "client_no PO sync only allowed for event 1001",
    ):
        assert needle in ps1

    p1001 = erp_sql.build_stock_new_plan(
        event_no="1001",
        warehouse="01",
        dept_no="010501",
        dj_no="DJ1",
        by_man="张三",
        po_no="2026003089",
        items=[{"item_no": "IT1", "qty": "5", "plan_xh": "123"}],
    )
    hdr = next(s for s in p1001.stmts if s.startswith("INSERT kc_account_master("))
    hdr_re = (
        r"^INSERT kc_account_master\(id, event_no, sf_flag, is_tzd, warehouse, kd_man, h_date, i_date, status"
        r"(?P<c1>, dj_no)?(?P<c2>, dept_no)?(?P<c3>, by_man)?\) SELECT @id, e\.event_no, '(?P<sf>[sf])', 'n', "
        r"'(?:[^']|'')+', \{\{SESSION_YHMC_LIT\}\}, CONVERT\(datetime, CONVERT\(varchar\(10\), GETDATE\(\), 120\), 120\), "
        r"GETDATE\(\), '新单'(?P<opts>(?:, '(?:[^']|'')*')*) FROM kc_event_type e WHERE e\.event_no='(?P<ev>\d{4})'$"
    )
    m_hdr = re.match(hdr_re, hdr)
    assert m_hdr is not None and m_hdr.group("ev") == "1001" and m_hdr.group("sf") == "s"
    upd_mrp = next(s for s in p1001.stmts if s.startswith("UPDATE d SET"))
    upd_po = next(s for s in p1001.stmts if s.startswith("UPDATE m SET"))
    assert re.match(
        r"^UPDATE d SET d\.order_no = m\.order_no, d\.custom2 = m\.m_item_no, d\.custom4 = m\.f_item_no "
        r"FROM kc_account_detail d JOIN kc_mrp m ON RTRIM\(CAST\(m\.id AS varchar\(20\)\)\) = "
        r"RTRIM\(CAST\(d\.plan_xh AS varchar\(20\)\)\) WHERE d\.id=@id AND "
        r"ISNULL\(RTRIM\(CAST\(d\.plan_xh AS varchar\(20\)\)\), ''\) <> ''$",
        upd_mrp,
    )
    assert re.match(
        r"^UPDATE m SET m\.client_no = p\.client_no FROM kc_account_master m "
        r"JOIN cg_stock_master p ON p\.stock_no='(?:[^']|'')+' WHERE m\.id=@id$",
        upd_po,
    )

    # P2 #11: >4 decimal places in tax_rate rejected cleanly
    with pytest.raises(ValueError, match="4 decimal places"):
        erp_sql.build_po_new_plan(
            client_no="00123",
            items=[{"item_no": "A002", "qty": "1"}],
            tax_rate="13.12345",
        )
