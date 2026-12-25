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
    assert 1 <= len(data["stmts"]) <= 1000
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
    end = ps1.index("'plan-new' {", start)
    block = ps1[start:end]
    assert "-PathType Leaf" in block
    assert "$txItem.FullName" in block
    assert "PlanJsonB64" not in block
    assert "$txAllSafe" not in block
    assert "$txStmts.Count -gt 1000" in block
    assert "xt_yh|xt_yhgx|yhmm|sysxlogins|syslogins" in block
    assert "forbids SQL comments outside literals" in block
    assert "grant/revoke statement shape rejected by whitelist" in block
    assert "grant/revoke verify_sql rejected by whitelist" in block
    assert "$m0.Groups['cond'].Value -ceq $m1.Groups['cond'].Value" in block
