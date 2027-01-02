"""Tests for 1-second read-only schema contract probe & zero-fake-branch SQLite mirror."""

from __future__ import annotations

import builtins
import io
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from adapters.erp import _erp_pipe
from adapters.qms._qms_sql import (
    QmsDbConfig,
    connect_qms_sql,
    cursor_columns,
    row_to_dict,
    validate_readonly_sql,
)
from scripts.ops.schema_contract_probe import (
    DEFAULT_CONTRACT_PATH,
    PROBE_MAX_ROWS,
    build_probe_sql,
    fetch_erp_columns,
    fetch_qms_columns,
    load_schema_contract,
    run_probe,
    types_compatible,
)
from services.sksoft_erp.erp_sql import build_po_confirm_plan, build_stock_new_plan
from tests.helpers.schema_mirror import (
    add_mirror_column,
    alter_mirror_column_type,
    build_mirror_db,
    drop_mirror_column,
    drop_mirror_table,
    execute_tx_plan_on_sqlite,
    make_erp_mirror_query_fn,
    make_qms_mirror_connector,
    rename_mirror_column,
    translate_tsql_to_sqlite,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ERP_EXEC_PS1 = REPO_ROOT / "services" / "sksoft_erp" / "erpquery" / "erp_exec.ps1"


def _dummy_qms_cfg() -> QmsDbConfig:
    return QmsDbConfig(
        server="127.0.0.1",
        port=1433,
        database="NUVOSQL",
        user="readonly_probe",
        password="",
        source="mirror-test",
    )


def _strip_sql_strings_and_comments(sql: str) -> str:
    """Mirror `erp_exec.ps1` `Get-SqlSafeText` stripping of strings/comments/brackets."""
    out = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    out = re.sub(r"--[^\r\n]*", " ", out)
    out = re.sub(r"'(?:''|[^'])*'", "''", out)
    out = re.sub(r"\[[^\]]*\]", " ", out)
    return out


def _check_erp_exec_ps1_readonly_rules(sql: str) -> str:
    """Extract live regex rules from `erp_exec.ps1` and verify `sql` is accepted."""
    ps1_text = ERP_EXEC_PS1.read_text(encoding="utf-8-sig")
    bl_match = re.search(r"\$script:SqlBlacklist\s*=\s*'([^']+)'", ps1_text)
    sec_match = re.search(r"\$script:SqlSecretPattern\s*=\s*'([^']+)'", ps1_text)
    assert bl_match is not None, "SqlBlacklist missing from erp_exec.ps1"
    assert sec_match is not None, "SqlSecretPattern missing from erp_exec.ps1"

    safe = _strip_sql_strings_and_comments(sql)
    compact = re.sub(r"\s+", " ", safe).strip()
    if not compact:
        return "empty sql"
    if ";" in compact:
        return "batch separator ; not allowed"
    if not re.match(r"^(?:SELECT|WITH)\b", compact, re.IGNORECASE):
        return "only SELECT is allowed"
    upper = compact.upper()
    if re.search(bl_match.group(1), upper):
        return "write/ddl/admin keyword not allowed"
    if re.search(sec_match.group(1), upper):
        return "password column/table not readable"
    if re.search(r"\bXT_YH\b", upper) and "*" in re.sub(r"COUNT\s*\(\s*\*\s*\)", "", upper):
        return "wildcard select on xt_yh not allowed"
    if len(re.findall(r"\bSELECT\b", upper)) != 1:
        return "hidden second statement rejected"
    return ""


def test_schema_contract_contains_all_required_tables_and_calibrated_types() -> None:
    contract = load_schema_contract(DEFAULT_CONTRACT_PATH)
    assert contract["version"] == 1
    erp_tables = contract["targets"]["erp"]["tables"]
    qms_tables = contract["targets"]["qms"]["tables"]

    assert set(erp_tables.keys()) == {
        "cg_stock_master",
        "cg_stock_detail",
        "kc_account_master",
        "kc_account_detail",
        "cg_accept_account",
        "kc_mrp",
        "kc_ddjh",
        "cg_plan_account",
        "xt_yhqx",
        "xt_rz",
    }
    assert set(qms_tables.keys()) == {
        "检验单",
        "综合评定记录",
        "QA检验单",
        "过程失效",
        "质量巡检记录",
        "质量巡检清单",
        "试用跟踪记录",
    }

    # F-04 calibrated types & ERP doc-number lower-bound max_len from real production source
    assert erp_tables["cg_stock_master"]["required_columns"]["stock_no"]["max_len"] == 10
    assert erp_tables["cg_stock_detail"]["required_columns"]["stock_no"]["max_len"] == 10
    assert erp_tables["cg_accept_account"]["required_columns"]["accept_no"]["max_len"] == 10
    assert erp_tables["kc_ddjh"]["required_columns"]["order_no"]["max_len"] == 20
    assert erp_tables["kc_account_master"]["required_columns"]["id"]["type"] == "varchar"
    assert erp_tables["kc_account_detail"]["required_columns"]["id"]["type"] == "varchar"
    assert erp_tables["kc_account_detail"]["required_columns"]["plan_xh"]["type"] == "int"
    assert erp_tables["cg_accept_account"]["required_columns"]["stock_xh"]["type"] == "numeric"
    assert erp_tables["kc_mrp"]["required_columns"]["id"]["type"] == "numeric"
    assert erp_tables["kc_mrp"]["required_columns"]["id"]["identity"] is True
    assert erp_tables["kc_mrp"]["required_columns"]["custom4"]["type"] == "decimal"
    assert erp_tables["kc_mrp"]["required_columns"]["custom5"]["type"] == "decimal"
    assert erp_tables["cg_plan_account"]["required_columns"]["id"]["type"] == "numeric"
    assert erp_tables["cg_plan_account"]["required_columns"]["id"]["identity"] is True
    assert erp_tables["xt_rz"]["required_columns"]["xh"]["type"] == "numeric"
    assert erp_tables["xt_yhqx"]["required_columns"]["qx"]["type"] == "int"
    assert qms_tables["检验单"]["required_columns"]["送货序号"]["type"] == "nvarchar"
    assert qms_tables["检验单"]["required_columns"]["送货单号"]["type"] == "int"
    assert qms_tables["检验单"]["required_columns"]["月份"]["type"] == "nvarchar"
    assert qms_tables["检验单"]["required_columns"]["厂家批次"]["type"] == "int"
    assert qms_tables["检验单"]["required_columns"]["物料名称"]["type"] == "int"
    assert qms_tables["检验单"]["required_columns"]["检验"]["type"] == "nvarchar"
    assert qms_tables["检验单"]["required_columns"]["抽检数"]["type"] == "decimal"
    assert qms_tables["检验单"]["required_columns"]["缺陷数"]["type"] == "decimal"
    for live_bit_col in ("ROHS保证书", "供应商属性", "停用", "厂家属性"):
        bit_spec = qms_tables["检验单"]["required_columns"][live_bit_col]
        assert bit_spec["type"] == "bit"
        assert bit_spec["nullable"] is False
        assert not bit_spec.get("identity")
        assert bit_spec.get("notes")
    assert qms_tables["综合评定记录"]["required_columns"]["数量"]["type"] == "int"
    assert qms_tables["综合评定记录"]["required_columns"]["合格数"]["type"] == "int"
    assert qms_tables["综合评定记录"]["required_columns"]["不合格数"]["type"] == "int"
    assert qms_tables["QA检验单"]["required_columns"]["抽样数轻"]["type"] == "nvarchar"
    assert qms_tables["QA检验单"]["required_columns"]["致命缺陷"]["type"] == "nvarchar"
    assert qms_tables["QA检验单"]["required_columns"]["车间意见"]["type"] == "nvarchar"
    assert qms_tables["QA检验单"]["required_columns"]["车间签字"]["type"] == "nvarchar"
    assert qms_tables["QA检验单"]["required_columns"]["入库签单"]["type"] == "nvarchar"
    assert qms_tables["QA检验单"]["required_columns"]["签单日期"]["type"] == "datetime"
    assert "过程ID" in qms_tables["过程失效"]["required_columns"]
    assert "id" not in qms_tables["过程失效"]["required_columns"]
    assert "ID" in qms_tables["试用跟踪记录"]["required_columns"]
    assert "跟踪单号" in qms_tables["试用跟踪记录"]["required_columns"]
    assert qms_tables["试用跟踪记录"]["required_columns"]["计划用料"]["type"] == "nvarchar"
    assert qms_tables["试用跟踪记录"]["required_columns"]["到货数量"]["type"] == "nvarchar"
    assert qms_tables["试用跟踪记录"]["required_columns"]["检验日期"]["type"] == "datetime"
    assert qms_tables["试用跟踪记录"]["required_columns"]["不良数"]["type"] == "smallint"

    # Every column in calibrated schema_contract.json must declare a concrete live SQL type
    for target_name in ("erp", "qms"):
        for tbl_name, tbl_spec in contract["targets"][target_name]["tables"].items():
            for col_name, col_spec in tbl_spec["required_columns"].items():
                assert str(col_spec.get("type") or "").strip(), (
                    f"{target_name}.{tbl_name}.{col_name} must declare a non-empty SQL type"
                )


def test_probe_sql_passes_both_qms_and_erp_readonly_validators() -> None:
    contract = load_schema_contract(DEFAULT_CONTRACT_PATH)
    for target_name in ("erp", "qms"):
        tspec = contract["targets"][target_name]
        sql = build_probe_sql(list(tspec["tables"].keys()), schema=tspec.get("schema", "dbo"))
        validate_readonly_sql(sql)
        assert _check_erp_exec_ps1_readonly_rules(sql) == ""
        assert ";" not in sql
        assert "INFORMATION_SCHEMA.COLUMNS" in sql
        assert "'IsIdentity'" in sql
        assert "'IsComputed'" in sql


def test_fetch_qms_columns_fails_closed_without_ro_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-02: setting only write credentials (NUVO_QMS_DB_CONFIG / NUVO_QMS_SQL_*) must fail-loud."""
    rw_cfg = tmp_path / "qms-db.json"
    rw_cfg.write_text('{"server":"127.0.0.1","user":"rw_writer"}', encoding="utf-8")

    monkeypatch.delenv("NUVO_QMS_RO_DB_CONFIG", raising=False)
    monkeypatch.setenv("NUVO_QMS_DB_CONFIG", str(rw_cfg))
    monkeypatch.setenv("NUVO_QMS_ROOT", str(tmp_path))
    monkeypatch.setenv("NUVO_QMS_SQL_SERVER", "127.0.0.1")
    monkeypatch.setenv("NUVO_QMS_SQL_USER", "rw_writer")
    monkeypatch.setenv("NUVO_QMS_SQL_PASSWORD", "never-use-in-probe")

    with pytest.raises(RuntimeError, match="RO_DB_CONFIG_MISSING"):
        fetch_qms_columns("NUVOSQL", ["检验单"])

    # Explicitly passing a qms-db.json path (even via --qms-config or NUVO_QMS_RO_DB_CONFIG) must be rejected
    with pytest.raises(RuntimeError, match="RO_DB_CONFIG_MISSING"):
        fetch_qms_columns("NUVOSQL", ["检验单"], config_path=str(rw_cfg))

    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(rw_cfg))
    with pytest.raises(RuntimeError, match="RO_DB_CONFIG_MISSING"):
        fetch_qms_columns("NUVOSQL", ["检验单"])

    # Windows-style path ending in qms-db.json must also be rejected on POSIX
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", r"D:\work\kustom-qms\qms-db.json")
    with pytest.raises(RuntimeError, match="RO_DB_CONFIG_MISSING"):
        fetch_qms_columns("NUVOSQL", ["检验单"])


def test_probe_excludes_identity_computed_and_timestamp_from_unexpected_notnull(tmp_path: Path) -> None:
    """F-03: unlisted NOT NULL IDENTITY / COMPUTED / timestamp / rowversion columns must not fail check."""
    db_path = tmp_path / "identity_mirror.sqlite"
    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="both")

    # Add unlisted NOT NULL columns with no default that SQL Server auto-populates
    add_mirror_column(
        db_path,
        "综合评定记录",
        "auto_identity_pk",
        "int",
        nullable=False,
        default=None,
        is_identity=True,
    )
    add_mirror_column(
        db_path,
        "cg_stock_detail",
        "computed_net_amount",
        "decimal",
        nullable=False,
        default=None,
        is_computed=True,
    )
    add_mirror_column(
        db_path,
        "cg_stock_master",
        "row_ts",
        "timestamp",
        nullable=False,
        default=None,
    )
    add_mirror_column(
        db_path,
        "cg_stock_master",
        "row_rv",
        "rowversion",
        nullable=False,
        default=None,
    )

    report = run_probe(
        mode="check",
        target="both",
        contract_path=DEFAULT_CONTRACT_PATH,
        erp_query_fn=make_erp_mirror_query_fn(db_path),
        qms_connector=make_qms_mirror_connector(db_path),
        qms_cfg=_dummy_qms_cfg(),
    )
    assert report["ok"] is True
    assert report["targets"]["erp"]["unexpected_required_columns"] == {}
    assert report["targets"]["qms"]["unexpected_required_columns"] == {}


def test_probe_check_and_snapshot_pass_against_clean_mirror(tmp_path: Path) -> None:
    db_path = tmp_path / "mirror.sqlite"
    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="both")

    report = run_probe(
        mode="check",
        target="both",
        contract_path=DEFAULT_CONTRACT_PATH,
        erp_query_fn=make_erp_mirror_query_fn(db_path),
        qms_connector=make_qms_mirror_connector(db_path),
        qms_cfg=_dummy_qms_cfg(),
    )
    assert report["ok"] is True
    assert report["targets"]["erp"]["ok"] is True
    assert report["targets"]["erp"]["checked_tables"] == 10
    assert report["targets"]["erp"]["missing_tables"] == []
    assert report["targets"]["erp"]["missing_columns"] == {}
    assert report["targets"]["erp"]["unexpected_required_columns"] == {}
    assert report["targets"]["erp"]["type_mismatches"] == {}
    assert report["targets"]["qms"]["ok"] is True
    assert report["targets"]["qms"]["checked_tables"] == 7

    snap = run_probe(
        mode="snapshot",
        target="both",
        contract_path=DEFAULT_CONTRACT_PATH,
        erp_query_fn=make_erp_mirror_query_fn(db_path),
        qms_connector=make_qms_mirror_connector(db_path),
        qms_cfg=_dummy_qms_cfg(),
    )
    assert snap["ok"] is True
    assert snap["metadata_only"] is True
    assert snap["targets"]["erp"]["table_count"] == 10
    assert snap["targets"]["qms"]["table_count"] == 7
    for tname in ("erp", "qms"):
        for tbl_meta in snap["targets"][tname]["tables"].values():
            assert set(tbl_meta.keys()) == {"columns"}
            assert "rows" not in tbl_meta


def test_probe_fails_loud_on_dropped_renamed_unexpected_notnull_and_type_drift(tmp_path: Path) -> None:
    db_path = tmp_path / "drift.sqlite"
    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="both")

    drop_mirror_column(db_path, "cg_stock_master", "ok_man")
    rename_mirror_column(db_path, "QA检验单", "检验编号", "检验编号_v2")
    add_mirror_column(
        db_path,
        "cg_accept_account",
        "mandatory_new_flag",
        "varchar",
        nullable=False,
        default=None,
    )
    add_mirror_column(
        db_path,
        "cg_accept_account",
        "optional_extra_note",
        "varchar",
        nullable=True,
        default=None,
    )
    alter_mirror_column_type(db_path, "kc_mrp", "xqsl", "varchar")
    alter_mirror_column_type(db_path, "kc_ddjh", "order_no", "varchar", max_len=10)
    drop_mirror_table(db_path, "综合评定记录")

    report = run_probe(
        mode="check",
        target="both",
        contract_path=DEFAULT_CONTRACT_PATH,
        erp_query_fn=make_erp_mirror_query_fn(db_path),
        qms_connector=make_qms_mirror_connector(db_path),
        qms_cfg=_dummy_qms_cfg(),
    )
    assert report["ok"] is False

    erp = report["targets"]["erp"]
    assert erp["ok"] is False
    assert erp["missing_columns"] == {"cg_stock_master": ["ok_man"]}
    assert "cg_accept_account" in erp["unexpected_required_columns"]
    unexp_cols = [c["column"] for c in erp["unexpected_required_columns"]["cg_accept_account"]]
    assert unexp_cols == ["mandatory_new_flag"]
    assert "kc_mrp" in erp["type_mismatches"]
    assert erp["type_mismatches"]["kc_mrp"][0]["column"] == "xqsl"
    assert erp["type_mismatches"]["kc_mrp"][0]["reason"] == "type_incompatible"
    assert "kc_ddjh" in erp["type_mismatches"]
    assert erp["type_mismatches"]["kc_ddjh"][0]["column"] == "order_no"
    assert erp["type_mismatches"]["kc_ddjh"][0]["reason"] == "max_len_too_small"

    qms = report["targets"]["qms"]
    assert qms["ok"] is False
    assert qms["missing_tables"] == ["综合评定记录"]
    assert qms["missing_columns"] == {"QA检验单": ["检验编号"]}


def test_qms_read_your_own_writes_via_connect_qms_sql_mirror(tmp_path: Path) -> None:
    """Real write + commit + separate read-only readback via connect_qms_sql with zero test branches."""
    db_path = tmp_path / "qms_ryow.sqlite"
    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="qms")
    mirror_connector = make_qms_mirror_connector(db_path)
    cfg = _dummy_qms_cfg()

    wconn = connect_qms_sql(cfg, readonly=False, as_dict=True, connector=mirror_connector)
    try:
        wcur = wconn.cursor()
        wcur.execute(
            """
            INSERT INTO dbo.[质量巡检记录] (
                [ID], [巡检单号], [单号名], [受检部门], [巡检员], [月份],
                [巡检项目], [机型1], [异常描述及处理意见], [记录名称], [链接名], [巡检批]
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                1001,
                260401,
                "XJ260401",
                "总装车间",
                "测试员A",
                2604,
                "首件与巡检项目",
                "MODEL-X1",
                "无异常",
                "XJ260401-总装车间",
                "XJ260401.xls",
                1,
            ),
        )
        wcur.execute(
            """
            INSERT INTO dbo.[质量巡检清单] (
                [序号], [记录编号], [记录名称], [管理部门], [保存期限], [备注], [记录], [链接名]
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (501, "XJ260401", "总装车间", "质量部", "三年", "/", "XJ260401-总装车间", "XJ260401.xls"),
        )
        wconn.commit()
    finally:
        wconn.close()

    read_sql = (
        "SELECT [ID], [单号名], [受检部门], [巡检员], [机型1], [巡检批] "
        "FROM dbo.[质量巡检记录] WHERE [单号名] = %s"
    )
    validate_readonly_sql(read_sql)
    rconn = connect_qms_sql(cfg, readonly=True, as_dict=True, connector=mirror_connector)
    try:
        rcur = rconn.cursor()
        rcur.execute(read_sql, ("XJ260401",))
        cols = cursor_columns(rcur)
        row = row_to_dict(rcur.fetchone(), cols)
        assert row == {
            "ID": 1001,
            "单号名": "XJ260401",
            "受检部门": "总装车间",
            "巡检员": "测试员A",
            "机型1": "MODEL-X1",
            "巡检批": 1,
        }

        rcur.execute(
            "SELECT [序号], [记录编号], [管理部门], [链接名] FROM dbo.[质量巡检清单] WHERE [记录编号] = %s",
            ("XJ260401",),
        )
        list_row = rcur.fetchone()
        assert list_row == {
            "序号": 501,
            "记录编号": "XJ260401",
            "管理部门": "质量部",
            "链接名": "XJ260401.xls",
        }
    finally:
        rconn.close()


def test_qms_process_write_real_adapter_ryow_on_sqlite_mirror(tmp_path: Path) -> None:
    """F-06: Real production `adapters.qms.qms_process_write` SQL create + lookup on SQLite mirror."""
    pytest.importorskip("workflows.aide.helpers.preview_token")
    from adapters.qms import qms_process_write as qpw, qms_tracking_write as qtw

    # Verify schema_contract.json covers 100% of production SQL adapter allowlists
    contract = load_schema_contract(DEFAULT_CONTRACT_PATH)
    proc_cols = set(contract["targets"]["qms"]["tables"]["过程失效"]["required_columns"].keys())
    assert set(qpw._SQL_ALLOWED_SELECT_COLUMNS).issubset(proc_cols)
    track_cols = set(contract["targets"]["qms"]["tables"]["试用跟踪记录"]["required_columns"].keys())
    assert set(qtw._SQL_HEADER_COLUMNS).issubset(track_cols)
    assert set(qtw._SQL_ALLOWED_WRITE_COLUMNS.keys()).issubset(track_cols)

    db_path = tmp_path / "qms_proc_real.sqlite"
    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="qms")
    mirror_connector = make_qms_mirror_connector(db_path)
    cfg = _dummy_qms_cfg()
    audit_path = str(tmp_path / "qms_process_audit.jsonl")

    base_row = {
        "生产日期": "2026-04-01",
        "年度": 2026,
        "月份": 4,
        "班组": "总装一班",
        "生产工段": "总装",
        "失效类别": "外观",
        "产品型号": "MODEL-REAL-01",
        "订单号": "ORD-20260401",
        "订单数": 100,
        "生产数": 50,
        "交检缺陷数": 2,
        "合格数": 48,
        "不合格数": 2,
        "总合格数": 48,
        "合格率": 0.96,
        "总合格率": 0.96,
        "失效率": 0.04,
        "故障现象": "外壳划伤",
        "检验员": "测试员甲",
        "录入人": "测试员甲",
        "外观": 1,
        "修理记录": 0,
    }

    # 1) Dry-run (commit=False): executes INSERT + post-insert readback, then rolls back
    dry = qpw._invoke_sql_create_process(
        cfg,
        {"commit": False, "operator": "测试员甲", "note": "mirror-dry", "rows": [base_row]},
        audit_path,
        connector=mirror_connector,
    )
    assert dry["ok"] is True
    assert dry["committed"] is False
    assert dry["process_ids"] == [1]

    after_dry = qpw._invoke_sql_lookup_process(
        cfg,
        {"process_id": 1},
        connector=mirror_connector,
    )
    assert after_dry["ok"] is True
    assert after_dry["count"] == 0

    # 2) Real commit: persists row in SQLite mirror and reads back via separate lookup connection
    committed = qpw._invoke_sql_create_process(
        cfg,
        {"commit": True, "operator": "测试员甲", "note": "mirror-commit", "rows": [base_row]},
        audit_path,
        connector=mirror_connector,
    )
    assert committed["ok"] is True
    assert committed["committed"] is True
    assert committed["process_ids"] == [1]
    assert committed["audit_log_written"] is True
    assert committed["rows"][0]["过程ID"] == 1
    assert committed["rows"][0]["产品型号"] == "MODEL-REAL-01"

    looked_up = qpw._invoke_sql_lookup_process(
        cfg,
        {"model": "REAL-01", "unrepaired_only": True},
        connector=mirror_connector,
    )
    assert looked_up["ok"] is True
    assert looked_up["count"] == 1
    assert looked_up["rows"][0]["过程ID"] == 1
    assert looked_up["rows"][0]["班组"] == "总装一班"
    assert looked_up["rows"][0]["交检缺陷数"] == 2


def test_erp_tx_plan_read_your_own_writes_and_xt_rz_audit(tmp_path: Path) -> None:
    """Real erp_sql.build_po_confirm_plan TxPlan executed on SQLite mirror + readback + xt_rz audit."""
    db_path = tmp_path / "erp_ryow.sqlite"
    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="erp")

    seed_conn = sqlite3.connect(str(db_path))
    try:
        seed_conn.execute(
            """
            INSERT INTO cg_stock_master (stock_no, client_no, make_man, status, sum_money)
            VALUES ('PO20260401', 'SUP-TEST-01', 'buyer01', '新单', 150.50)
            """
        )
        seed_conn.executemany(
            """
            INSERT INTO cg_stock_detail (stock_no, record, item_no, amount, price, money, sum_money, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("PO20260401", 1, "ITEM-001", 10.0, 10.0, 100.0, 100.0, "新单"),
                ("PO20260401", 2, "ITEM-002", 5.0, 10.1, 50.5, 50.5, "新单"),
            ],
        )
        seed_conn.commit()
    finally:
        seed_conn.close()

    plan_buyer = build_po_confirm_plan(
        {
            "stage": "buyer_confirm",
            "po_nos": ["PO20260401"],
            "expected_line_count": 2,
            "expected_total_amount": "150.50",
            "expected_total_qty": "15.0000",
        },
        commit=True,
    )
    dry_res = execute_tx_plan_on_sqlite(
        db_path,
        plan_buyer,
        session_yhmc="采购员甲",
        session_bh="buyer01",
        commit=False,
    )
    assert dry_res["ok"] is True
    assert dry_res["committed"] is False
    assert dry_res["audit_xh"] is None
    assert dry_res["verify_rows"] == [("NUVO_PO_CONFIRM_ROW~PO20260401~采购员确认~~2~2~END",)]

    qfn = make_erp_mirror_query_fn(db_path)
    check_after_dry = qfn("newnuvo", "SELECT status FROM cg_stock_master WHERE stock_no = 'PO20260401'")
    assert check_after_dry["ok"] is True
    assert check_after_dry["rows"] == [["新单"]]
    assert qfn("newnuvo", "SELECT COUNT(*) AS cnt FROM xt_rz")["rows"] == [[0]]

    res_buyer = execute_tx_plan_on_sqlite(
        db_path,
        plan_buyer,
        session_yhmc="采购员甲",
        session_bh="buyer01",
        commit=True,
    )
    assert res_buyer["ok"] is True
    assert res_buyer["committed"] is True
    assert res_buyer["audit_xh"] == 1

    plan_audit = build_po_confirm_plan(
        {
            "stage": "audit_confirm",
            "po_nos": ["PO20260401"],
            "expected_line_count": 2,
            "expected_total_amount": "150.50",
            "expected_total_qty": "15.0000",
        },
        commit=True,
    )
    res_audit = execute_tx_plan_on_sqlite(
        db_path,
        plan_audit,
        session_yhmc="审核员乙",
        session_bh="auditor01",
        commit=True,
    )
    assert res_audit["ok"] is True
    assert res_audit["audit_xh"] == 2
    assert res_audit["verify_rows"] == [("NUVO_PO_CONFIRM_ROW~PO20260401~已确认~审核员乙~2~2~END",)]

    master_q = qfn(
        "newnuvo",
        "SELECT stock_no, status, ok_man, ok_date FROM cg_stock_master WHERE stock_no = 'PO20260401'",
    )
    assert master_q["rows"][0][:3] == ["PO20260401", "已确认", "审核员乙"]
    assert master_q["rows"][0][3] is not None

    detail_q = qfn(
        "newnuvo",
        "SELECT record, status FROM cg_stock_detail WHERE stock_no = 'PO20260401' ORDER BY record",
    )
    assert detail_q["rows"] == [[1, "已确认"], [2, "已确认"]]

    audit_q = qfn("newnuvo", "SELECT xh, yhbh, dlzmk, dlmk FROM xt_rz ORDER BY xh")
    assert audit_q["rows"] == [
        [1, "buyer01", "agent-write:po-confirm", "PO20260401"],
        [2, "auditor01", "agent-write:po-confirm", "PO20260401"],
    ]

    with pytest.raises(RuntimeError, match="RAISERROR: po-confirm precheck failed"):
        execute_tx_plan_on_sqlite(
            db_path,
            plan_audit,
            session_yhmc="审核员乙",
            session_bh="auditor01",
            commit=True,
        )
    assert qfn("newnuvo", "SELECT COUNT(*) FROM xt_rz")["rows"] == [[2]]


def test_erp_stock_new_plan_real_ryow_with_varchar_id_on_sqlite_mirror(tmp_path: Path) -> None:
    """F-06: Real `erp_sql.build_stock_new_plan` writing varchar `id` into `kc_account_master`/`detail`."""
    db_path = tmp_path / "erp_stock_new.sqlite"
    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="erp")

    # Seed lookup reference tables required by build_stock_new_plan FK guards
    seed_conn = sqlite3.connect(str(db_path))
    try:
        seed_conn.execute("CREATE TABLE kc_event_type (event_no TEXT NOT NULL)")
        seed_conn.execute("INSERT INTO kc_event_type (event_no) VALUES ('1001')")
        seed_conn.execute("CREATE TABLE jc_itemdata (item_no TEXT NOT NULL)")
        seed_conn.execute("INSERT INTO jc_itemdata (item_no) VALUES ('ITEM-KC-01')")
        seed_conn.execute("CREATE TABLE kc_warehouse (warehouse TEXT NOT NULL)")
        seed_conn.execute("INSERT INTO kc_warehouse (warehouse) VALUES ('WH01')")
        seed_conn.execute("CREATE TABLE cg_supply_info (client_no TEXT NOT NULL)")
        seed_conn.execute("INSERT INTO cg_supply_info (client_no) VALUES ('SUP-KC-01')")
        seed_conn.commit()
    finally:
        seed_conn.close()

    plan = build_stock_new_plan(
        event_no="1001",
        warehouse="WH01",
        client_no="SUP-KC-01",
        items=[{"item_no": "ITEM-KC-01", "qty": "12", "price": "3.5", "location": "A01"}],
    )

    # Dry-run must roll back cleanly
    dry = execute_tx_plan_on_sqlite(db_path, plan, session_yhmc="仓管员甲", session_bh="wh01", commit=False)
    assert dry["ok"] is True
    assert dry["committed"] is False
    qfn = make_erp_mirror_query_fn(db_path)
    assert qfn("newnuvo", "SELECT COUNT(*) FROM kc_account_master")["rows"] == [[0]]

    # Commit allocates varchar id `s<YYYY>00001` and writes master + detail + xt_rz
    res = execute_tx_plan_on_sqlite(db_path, plan, session_yhmc="仓管员甲", session_bh="wh01", commit=True)
    assert res["ok"] is True
    assert res["committed"] is True
    assert res["audit_xh"] == 1
    expected_prefix = f"s{datetime.now().year}00001"
    assert res["verify_rows"] == [(f"{expected_prefix}~1001~s~新单~1~SUP-KC-01~0~0~0~12.0",)]

    m_rows = qfn(
        "newnuvo",
        "SELECT id, event_no, sf_flag, warehouse, client_no, kd_man, status FROM kc_account_master",
    )["rows"]
    assert m_rows == [[expected_prefix, "1001", "s", "WH01", "SUP-KC-01", "仓管员甲", "新单"]]

    d_rows = qfn(
        "newnuvo",
        "SELECT id, xh, item_no, location, amount, price, money FROM kc_account_detail",
    )["rows"]
    assert d_rows == [[expected_prefix, 1, "ITEM-KC-01", "A01", 12.0, 3.5, 42.0]]


def test_utf8_stdio_reconfigure_outputs_chinese_json_on_cp1252_stream() -> None:
    """F-05: `_configure_utf8_stdio` prevents UnicodeEncodeError on Windows cp1252 consoles."""
    import scripts.eval_bench as eval_bench_mod
    import scripts.ops.check_repo_contracts as contracts_mod
    import scripts.ops.schema_contract_probe as probe_mod
    import scripts.ops.verify as verify_mod

    payload = json.dumps(
        {"ok": False, "missing_tables": ["综合评定记录"], "missing_columns": {"检验单": ["送货序号"]}},
        ensure_ascii=False,
    )

    for mod in (probe_mod, verify_mod, contracts_mod, eval_bench_mod):
        raw_buf = io.BytesIO()
        stream = io.TextIOWrapper(raw_buf, encoding="cp1252", errors="strict")
        with pytest.raises(UnicodeEncodeError):
            stream.write(payload)
            stream.flush()

        # Re-open a fresh cp1252 wrapper and verify _configure_utf8_stdio fixes it
        raw_buf2 = io.BytesIO()
        stream2 = io.TextIOWrapper(raw_buf2, encoding="cp1252", errors="strict")
        mod._configure_utf8_stdio(stdout=stream2, stderr=stream2)
        stream2.write(payload)
        stream2.flush()
        decoded = raw_buf2.getvalue().decode("utf-8")
        assert json.loads(decoded)["missing_tables"] == ["综合评定记录"]


def test_fetch_erp_columns_fails_loud_on_truncated_result() -> None:
    """F-07: truncated INFORMATION_SCHEMA result must fail-loud rather than silently pass."""

    def _truncated_query(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {
            "ok": True,
            "cols": ["TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE", "IS_NULLABLE"],
            "rows": [["dbo", "xt_rz", "xh", "int", "NO"]],
            "truncated": True,
            "error": None,
        }

    with pytest.raises(RuntimeError, match="truncated"):
        fetch_erp_columns("newnuvo", ["xt_rz"], query_fn=_truncated_query)

    # Reaching PROBE_MAX_ROWS without explicit truncated flag must also fail-loud
    def _max_rows_query(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {
            "ok": True,
            "cols": ["TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE", "IS_NULLABLE"],
            "rows": [["dbo", "xt_rz", f"c{i}", "int", "YES"] for i in range(PROBE_MAX_ROWS)],
            "truncated": False,
            "error": None,
        }

    with pytest.raises(RuntimeError, match="truncated"):
        fetch_erp_columns("newnuvo", ["xt_rz"], query_fn=_max_rows_query)


def test_fetch_erp_columns_truncation_e2e_through_pipe_exchange_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end test through real `_erp_pipe.pipe_exchange_loop` proving `truncated` is preserved and fails loud."""

    class _FakePipeHandle:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)

        def __enter__(self) -> _FakePipeHandle:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def write(self, data: bytes) -> int:
            return len(data)

        def flush(self) -> None:
            return None

        def read(self, _size: int = 65536) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

    payload = (
        json.dumps(
            {
                "results": [
                    {
                        "ok": True,
                        "truncated": True,
                        "cols": [
                            "TABLE_SCHEMA",
                            "TABLE_NAME",
                            "COLUMN_NAME",
                            "DATA_TYPE",
                            "CHARACTER_MAXIMUM_LENGTH",
                            "IS_NULLABLE",
                            "COLUMN_DEFAULT",
                            "IS_IDENTITY",
                            "IS_COMPUTED",
                        ],
                        "rows": [["dbo", "xt_rz", "xh", "int", None, "NO", None, 0, 0]],
                        "error": None,
                    }
                ]
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")

    monkeypatch.setattr(builtins, "open", lambda *_a, **_kw: _FakePipeHandle([payload]))

    # 1) Direct pipe_exchange_loop must preserve truncated=True
    box: dict[str, Any] = {}
    _erp_pipe.pipe_exchange_loop("fake-pipe", b"{}\n", box)
    assert box["result"]["ok"] is True
    assert box["result"]["truncated"] is True

    # 2) fetch_erp_columns using real default_pipe_query -> pipe_exchange_loop must fail-loud
    with pytest.raises(RuntimeError, match="truncated"):
        fetch_erp_columns("newnuvo", ["xt_rz"])


def _extract_ps1_insert_specs(ps1_path: Path) -> dict[str, tuple[list[tuple[str, str]], dict[str, str]]]:
    """Parse real INSERT INTO (cols) VALUES (vals) and its immediate Add-(Sql)Param bindings from a QMS PS1 file."""
    text = ps1_path.read_text(encoding="utf-8-sig")
    insert_re = re.compile(
        r"INSERT\s+INTO\s+(?:[A-Za-z0-9_]+\.)?(?:dbo\.)?\[?([^\s(\]]+)\]?\s*"
        r"\(([^)]+)\)\s*VALUES\s*\(([^;]+?)\)\s*(?:;|\r?\n\s*['\"]@)",
        re.IGNORECASE | re.DOTALL,
    )
    exec_re = re.compile(r"\.Execute(?:NonQuery|Scalar)\s*\(", re.IGNORECASE)
    param_re = re.compile(
        r"Add-(?:Sql)?Param\s+\$\w+\s+['\"](@\w+)['\"]\s+\(\[System\.Data\.SqlDbType\]::(\w+)\)",
        re.IGNORECASE,
    )
    out: dict[str, tuple[list[tuple[str, str]], dict[str, str]]] = {}
    for match in insert_re.finditer(text):
        table = match.group(1).strip()
        cols = [c.strip().strip("[]") for c in match.group(2).split(",") if c.strip()]
        # Split VALUES while respecting nested parentheses like CAST(@shipDate AS datetime) or GETDATE()
        vals: list[str] = []
        buf: list[str] = []
        depth = 0
        for ch in match.group(3):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                vals.append("".join(buf).strip())
                buf.clear()
                continue
            buf.append(ch)
        if buf:
            vals.append("".join(buf).strip())
        assert len(cols) == len(vals), f"INSERT col/val mismatch for {table} in {ps1_path.name}"

        # Scope Add-(Sql)Param bindings strictly to the window between this INSERT and its Execute call
        exec_match = exec_re.search(text, match.end())
        assert exec_match is not None, f"missing ExecuteNonQuery/ExecuteScalar after INSERT {table}"
        window = text[match.end() : exec_match.start()]
        param_types = {m.group(1).lower(): m.group(2).lower() for m in param_re.finditer(window)}
        out[table] = (list(zip(cols, vals, strict=True)), param_types)
    return out


def test_schema_contract_matches_ps1_insert_columns_and_types() -> None:
    """Static cross-check: schema_contract.json must 100% cover real PS1 INSERT columns & SqlDbTypes.

    Live NOT NULL table columns verified from INFORMATION_SCHEMA (e.g. identity PKs like
    `序号`/`id` and `检验单`'s 4 live NOT NULL `bit` columns) are permitted in the contract
    even when not present in the PS1 INSERT column list, while phantom columns remain forbidden.
    """
    contract = load_schema_contract(DEFAULT_CONTRACT_PATH)
    qms_tables = contract["targets"]["qms"]["tables"]

    sources = [
        (REPO_ROOT / "adapters" / "qms" / "qms_qa_exec.ps1", {"QA检验单": {"序号"}}),
        (
            REPO_ROOT / "services" / "kustom_qms" / "qms_iqc_write_exec.ps1",
            {
                "检验单": {"id", "ROHS保证书", "供应商属性", "停用", "厂家属性"},
                "综合评定记录": set(),
            },
        ),
        (
            REPO_ROOT / "adapters" / "qms" / "qms_patrol_exec.ps1",
            {"质量巡检记录": set(), "质量巡检清单": set()},
        ),
    ]

    for ps1_path, expected_tables in sources:
        parsed = _extract_ps1_insert_specs(ps1_path)
        assert set(parsed.keys()) == set(expected_tables.keys()), (
            f"unexpected INSERT tables parsed from {ps1_path.name}: {set(parsed.keys())}"
        )
        for table_name, allowed_live_not_null in expected_tables.items():
            col_val_pairs, param_types = parsed[table_name]
            insert_cols = {col for col, _val in col_val_pairs}
            assert insert_cols, f"no INSERT columns parsed for {table_name}"
            contract_spec = qms_tables[table_name]["required_columns"]
            contract_cols = set(contract_spec.keys())

            missing = insert_cols - contract_cols
            assert not missing, f"{table_name} missing INSERT columns in schema_contract.json: {sorted(missing)}"

            extra_cols = contract_cols - insert_cols
            # Extra non-INSERT columns must be both live-verified and explicitly nullable=False
            phantom = extra_cols - allowed_live_not_null
            assert not phantom, f"{table_name} has non-INSERT phantom columns in schema_contract.json: {sorted(phantom)}"
            for col in sorted(extra_cols):
                assert contract_spec[col].get("nullable") is False, (
                    f"{table_name}.{col} is not in PS1 INSERT and must be a live nullable=False column"
                )

            # Cross-check SqlDbType compatibility for every directly bound @param in INSERT VALUES
            for col, val_expr in col_val_pairs:
                contract_type = str(contract_spec[col].get("type") or "").strip().lower()
                if re.fullmatch(r"@\w+", val_expr):
                    sql_db_type = param_types.get(val_expr.lower())
                    assert sql_db_type is not None, f"unbound param {val_expr} for {table_name}.{col}"
                    assert contract_type, f"empty type in contract for bound param {table_name}.{col} ({sql_db_type})"
                    assert types_compatible(contract_type, sql_db_type), (
                        f"type mismatch for {table_name}.{col}: contract={contract_type}, ps1={sql_db_type}"
                    )
                elif re.fullmatch(r"GETDATE\(\)", val_expr, flags=re.IGNORECASE):
                    assert types_compatible(contract_type, "datetime"), (
                        f"GETDATE() column {table_name}.{col} should be datetime, got {contract_type}"
                    )


def test_identifier_validation_and_mirror_idempotency_and_arithmetic_plus(tmp_path: Path) -> None:
    """F-08: identifier bounds/charset, build_mirror_db idempotency, and safe concat_plus_to_pipes."""
    # Identifier length & charset
    assert "N'QA检验单'" in build_probe_sql(["QA检验单", "cg_stock_master"])
    with pytest.raises(ValueError, match="unsafe table_name"):
        build_probe_sql(["a" * 129])
    with pytest.raises(ValueError, match="unsafe table_name"):
        build_probe_sql(["bad name"])
    with pytest.raises(ValueError, match="unsafe table_name"):
        build_probe_sql(["bad-name"])
    with pytest.raises(ValueError, match="unsafe schema"):
        build_probe_sql(["xt_rz"], schema="dbo;DROP")

    # build_mirror_db idempotency on repeated invocation
    db_path = tmp_path / "idempotent.sqlite"
    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="both")
    conn = sqlite3.connect(str(db_path))
    try:
        count_first = conn.execute("SELECT COUNT(*) FROM INFORMATION_SCHEMA_COLUMNS").fetchone()[0]
    finally:
        conn.close()

    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="both")
    conn = sqlite3.connect(str(db_path))
    try:
        count_second = conn.execute("SELECT COUNT(*) FROM INFORMATION_SCHEMA_COLUMNS").fetchone()[0]
    finally:
        conn.close()
    assert count_first > 0
    assert count_second == count_first

    # concat_plus_to_pipes preserves arithmetic `+` while converting string concatenation
    translated = translate_tsql_to_sqlite(
        "SELECT 1 + 2, ISNULL(MAX(id), 0) + 1, 'prefix-' + RTRIM(name) + CHAR(126) + CAST(qty AS varchar(10))",
        concat_plus_to_pipes=True,
    )
    assert "1 + 2" in translated
    assert "IFNULL(MAX(id), 0) + 1" in translated
    assert "'prefix-' || RTRIM(name) || CHAR(126) || CAST(qty AS TEXT)" in translated


def test_schema_contract_json_is_valid_utf8_and_zero_secrets() -> None:
    raw = DEFAULT_CONTRACT_PATH.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    assert parsed["version"] == 1
    assert "password" not in raw.lower()
    assert "secret" not in raw.lower()


def test_probe_cli_exit_codes_and_utf8_stdio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import scripts.ops.schema_contract_probe as probe_mod

    db_path = tmp_path / "cli_mirror.sqlite"
    build_mirror_db(db_path, DEFAULT_CONTRACT_PATH, target="both")
    ro_cfg_file = tmp_path / "qms-db-ro.json"
    ro_cfg_file.write_text('{"server":"127.0.0.1","user":"ro_probe"}', encoding="utf-8")

    monkeypatch.setattr(probe_mod, "default_pipe_query", make_erp_mirror_query_fn(db_path))
    monkeypatch.setattr(probe_mod, "load_qms_db_config", lambda **_kw: _dummy_qms_cfg())
    orig_connect = probe_mod.connect_qms_sql
    mirror_conn = make_qms_mirror_connector(db_path)
    monkeypatch.setattr(
        probe_mod,
        "connect_qms_sql",
        lambda cfg, **kw: orig_connect(cfg, **{**kw, "connector": mirror_conn}),
    )

    rc_ok = probe_mod.main(
        ["--mode", "check", "--target", "both", "--qms-config", str(ro_cfg_file), "--json"]
    )
    assert rc_ok == 0
    raw_ok = capsys.readouterr().out
    assert raw_ok.isascii(), "--json output must default to ASCII-safe JSON for Win11 GBK subprocess callers"
    payload_ok = json.loads(raw_ok)
    assert payload_ok["ok"] is True

    # Verify QMS Chinese table/column names remain ASCII-safe in --json failure reports
    drop_mirror_column(db_path, "检验单", "送货序号")
    rc_qms_fail = probe_mod.main(
        ["--mode", "check", "--target", "qms", "--qms-config", str(ro_cfg_file), "--json"]
    )
    assert rc_qms_fail == 1
    raw_qms_fail = capsys.readouterr().out
    assert raw_qms_fail.isascii()
    payload_qms_fail = json.loads(raw_qms_fail)
    assert payload_qms_fail["ok"] is False
    assert payload_qms_fail["targets"]["qms"]["missing_columns"] == {"检验单": ["送货序号"]}

    drop_mirror_column(db_path, "xt_rz", "dlzmk")
    rc_fail = probe_mod.main(["--mode", "check", "--target", "erp", "--json"])
    assert rc_fail == 1
    raw_fail = capsys.readouterr().out
    assert raw_fail.isascii()
    payload_fail = json.loads(raw_fail)
    assert payload_fail["ok"] is False
    assert payload_fail["targets"]["erp"]["missing_columns"] == {"xt_rz": ["dlzmk"]}
