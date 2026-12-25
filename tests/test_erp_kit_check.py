"""Unit and contract tests for deterministic `erp_kit_check` adapter."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from adapters._two_phase import AdapterError
from adapters.erp import erp_kit_check, erp_service


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    wecom_map: dict[str, Any] | None = None,
    admin_ids: list[str] | None = None,
) -> dict[str, Path]:
    root = tmp_path / "sksoft-erp"
    (root / "prompt").mkdir(parents=True, exist_ok=True)
    cfg_path = root / "prompt" / "erp-agent-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "admin": {"dingtalk_ids": admin_ids or [], "wecom_ids": []},
                "paths": {"root": str(root)},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    map_path = root / "erp-wecom-map.json"
    map_path.write_text(
        json.dumps(
            wecom_map or {"by_wecom_id": {"dws:yh": {"bh": "yaohu"}, "dws:zly": {"bh": "zly", "bh_by_db": {"hangka": "CKZW"}}}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DWS_AGENT_CONFIG", str(cfg_path))
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(map_path))
    return {"root": root, "cfg": cfg_path, "map": map_path}


def _make_pipe(
    *,
    perms: list[str] | None = None,
    mrp_rows: list[list[Any]] | None = None,
    ddjh_finished: list[list[Any]] | None = None,
    inbound_finished: list[list[Any]] | None = None,
    stock_rows: list[list[Any]] | None = None,
    erp_1001_rows: list[list[Any]] | None = None,
    erp_other_posted_rows: list[list[Any]] | None = None,
    ddjh_supply_rows: list[list[Any]] | None = None,
    po_rows: list[list[Any]] | None = None,
    seen_sqls: list[str] | None = None,
) -> Any:
    granted = perms if perms is not None else ["010610", "011030"]

    def _pipe(_db: str, sql: str, _max_rows: int) -> dict[str, Any]:
        if seen_sqls is not None:
            seen_sqls.append(sql)
        if "FROM xt_yhqx" in sql:
            return {"ok": True, "cols": ["cdbh"], "rows": [[c] for c in granted]}
        if "FROM kc_mrp m" in sql:
            return {"ok": True, "cols": [], "rows": mrp_rows or []}
        if "FROM kc_ddjh" in sql and "AS prod" in sql:
            return {"ok": True, "cols": [], "rows": ddjh_finished or []}
        if "m.event_no IN ('1002', '1005')" in sql:
            return {"ok": True, "cols": [], "rows": inbound_finished or []}
        if "FROM kc_kczz" in sql:
            return {"ok": True, "cols": [], "rows": stock_rows or []}
        if "m.event_no = '1001'" in sql:
            return {"ok": True, "cols": [], "rows": erp_1001_rows or []}
        if "m.event_no IN ('1004', '1005', '1006', '1012')" in sql:
            return {"ok": True, "cols": [], "rows": erp_other_posted_rows or []}
        if "FROM kc_ddjh" in sql and "AS open_qty" in sql:
            return {"ok": True, "cols": [], "rows": ddjh_supply_rows or []}
        if "FROM cg_stock_master m" in sql:
            return {"ok": True, "cols": [], "rows": po_rows or []}
        raise AssertionError(f"Unexpected SQL: {sql}")

    return _pipe


def test_erp_service_registers_kit_check_read_lock() -> None:
    tools = {t["name"]: t for t in erp_service.describe_tools()["tools"]}
    assert "erp_kit_check" in tools
    assert tools["erp_kit_check"]["lock"] == "erp"
    assert "erp_kit_check" in erp_service.TOOL_ROUTER


def test_kit_check_full_deterministic_arithmetic_and_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    seen_sqls: list[str] = []
    mrp_rows = [
        # Top-level finished product row -> excluded automatically
        ["PO.211490", "02X6000001AQ", "02X6000001AQ", "02X6000001AQ", "X600", 100, 0, "发料"],
        # 01* self-made semi-finished -> excluded by default prefix ["01"]
        ["PO.211490", "02X6000001AQ", "02X6000001AQ", "01X600DYB0AQ", "电源板组件", 100, 0, "发料"],
        # Covered by outsourcing item_source='X' (non-workshop remark)
        ["PO.211490", "02X6000001AQ", "01X600DYB0AQ", "N0SX300DYB0AQ", "贴片板电源", 100, 0, "发料"],
        # Short because item_source='X' with '车间贴' remark must NOT deduct, only workshop_wip_ref
        ["PO.211490", "02X6000001AQ", "01X300HMB0AQ", "N0SX300HMB0AQ", "贴片板后面板", 100, 0, "发料"],
        # Covered by QMS unposted (DJ-UNPOSTED) while DJ-POSTED is deduped against audited 1001
        ["PO.211490", "02X6000001AQ", "01X600ZB00AQ", "N1CD00D0336AQ", "电解电容", 200, 0, "发料"],
        # Already fully issued (xqsl == sfsl) -> pending 0
        ["PO.211490", "02X6000001AQ", "01X600DYZJAQ", "N0SX300DYZJAQ", "贴片转接板", 100, 100, "新计划"],
        # Real shortage with PO open reference (NOT deducted!) and buyer lookup
        ["PO.211490", "02X6000001AQ", "01X6000001BQ", "N7241839381AQ", "电源变压器", 100, 0, "发料"],
        # Finished-goods inbound completed order -> excluded completely
        ["PO.211490", "02V2500001AQ", "02V2500001AQ", "N999FINISHED", "已完成料", 50, 0, "发料"],
        # Item with negative available stock clamped to 0 + ERP un-audited 1001 draft
        ["PO.211488-4", "02M3000001AQ", "01M3000001BQ", "N3216BAL2S11Q", "BAL2S套管", 50, 0, "发料"],
    ]
    pipe = _make_pipe(
        mrp_rows=mrp_rows,
        ddjh_finished=[
            ["PO.211490", "02X6000001AQ", 100, 0, "发料"],
            ["PO.211490", "02V2500001AQ", 100, 100, "已完成"],
            ["PO.211488-4", "02M3000001AQ", 50, 0, "发料"],
        ],
        inbound_finished=[
            ["PO.211490", "02V2500001AQ", 100],
        ],
        stock_rows=[
            ["N0SX300DYB0AQ", 3, 3, 0, "2026-11-14 14:28:00"],
            ["N0SX300HMB0AQ", 51, 51, 0, "2026-12-11 15:57:00"],
            ["N1CD00D0336AQ", 6, 6, 0, "2026-12-11 15:57:00"],
            ["N7241839381AQ", 0, 0, 0, "2025-08-28 10:01:00"],
            ["N3216BAL2S11Q", 0, 0, -5, "2026-11-14 14:26:00"],
        ],
        erp_1001_rows=[
            ["N1CD00D0336AQ", "审核", "DJ-POSTED", 500, "2026-12-20", "s202606001", ""],
            # Truncated dj_no in kc_account_master, full delivery note in cg_accept_account.custom2
            ["N1CD00D0336AQ", "审核", "LONG-DELIV", 300, "2026-12-21", "s202606002", "LONG-DELIVERY-20261221"],
            # Cancelled 1001 must NOT count as unposted_iqc or suppress QMS
            ["N1CD00D0336AQ", "已取消", "DJ-CANCELLED", 999, "2026-12-22", "s202606003", ""],
            ["N3216BAL2S11Q", "新单", "DJ-DRAFT-1", 60, "2026-12-23", "s202606200", ""],
        ],
        ddjh_supply_rows=[
            ["211490", "N0SX300DYB0AQ", "X", 200, "发料", ""],
            ["211490", "N0SX300HMB0AQ", "X", 100, "发料", "车间贴 提前"],
            ["211490", "N0SX300HMB0AQ", "M", 50, "发料", ""],
        ],
        po_rows=[
            ["N7241839381AQ", "PO26120001", "柯尚水", "已确认", 300, "2026-12-20", "2026-12-30", "已确认"],
            ["N7241839381AQ", "PO26120002", "李四", "已取消", 999, "2026-12-22", "2026-12-31", "已取消"],
            ["N7241839381AQ", "PO26120003", "王五", "已确认", 555, "2026-12-21", "2026-12-31", "已完成"],
            ["N7241839381AQ", "PO26100001", "叶贵桃", "已完", 0, "2026-10-01", "2026-10-15", "已完成"],
        ],
        seen_sqls=seen_sqls,
    )

    def fake_qms(_items: list[str]) -> dict[str, Any]:
        return {
            "ok": True,
            "rows": [
                # Deduped against ERP audited 1001 (DJ-POSTED)
                ["N1CD00D0336AQ", "DJ-POSTED", "2026-12-19", 500, 500, "合格", ""],
                # Deduped against cg_accept_account.custom2 full delivery note!
                ["N1CD00D0336AQ", "LONG-DELIVERY-20261221", "2026-12-21", 300, 300, "合格", ""],
                # Deduped against ERP un-audited 1001 draft (DJ-DRAFT-1)
                ["N3216BAL2S11Q", "DJ-DRAFT-1", "2026-12-23", 60, 60, "合格", ""],
                # Non-qualified disposition with qty_ok=0 must NOT auto-deduct total batch!
                ["N7241839381AQ", "DJ-SORT-01", "2026-12-23", 80, 0, "不合格", "挑选回用"],
                # Real unposted qualified arrival
                ["N1CD00D0336AQ", "DJ-UNPOSTED", "2026-12-23", 200, 200, "合格", ""],
                # Empty dj_no older than stock update_date -> ignored
                ["N7241839381AQ", "", "2025-01-01", 100, 100, "合格", ""],
            ],
        }

    res = erp_kit_check.handle_request(
        {
            "arguments": {
                "db": "newnuvo",
                "orders": ["PO.211490", "PO.211488-4"],
                "products": ["02X6000001AQ", "02V2500001AQ", "02M3000001AQ"],
            },
            "caller": {"contact_id": "dws:yh", "chat_type": "group"},
        },
        pipe_query=pipe,
        qms_query=fake_qms,
    )
    assert res["ok"] is True
    assert res["truncated"] is False
    assert res["applied_rules"]["unposted_iqc_qms_checked"] is True
    assert res["applied_rules"]["unposted_iqc_posted_event_nos"] == ["1001", "1004", "1005", "1006", "1012"]
    assert res["applied_rules"]["po_open_deducted"] is False
    assert res["applied_rules"]["exclude_top_level_product"] is True
    assert "TOP 2001 " in next(s for s in seen_sqls if "FROM kc_mrp m" in s)
    assert "TOP (" not in next(s for s in seen_sqls if "FROM kc_mrp m" in s)
    other_sql = next(s for s in seen_sqls if "m.event_no IN ('1004', '1005', '1006', '1012')" in s)
    assert "SELECT DISTINCT TOP 5001 " in other_sql
    assert "RTRIM(ISNULL(m.dj_no,'')) <> ''" in other_sql

    # Check exact shortages: N7241839381AQ (100 - 0 = 100, po_open_ref=300 NOT deducted) and N0SX300HMB0AQ (100 - 51 = 49, workshop WIP NOT deducted)
    short_by_no = {it["item_no"]: it for it in res["shortage_items"]}
    assert set(short_by_no.keys()) == {"N7241839381AQ", "N0SX300HMB0AQ"}
    assert short_by_no["N7241839381AQ"]["net_shortage"] == 100
    assert short_by_no["N7241839381AQ"]["po_open_ref"] == 300
    assert short_by_no["N7241839381AQ"]["buyer"] == "柯尚水"
    assert "PO.211490/02X6000001AQ→01X6000001BQ" in short_by_no["N7241839381AQ"]["parent_usage"]
    assert short_by_no["N0SX300HMB0AQ"]["net_shortage"] == 49
    assert short_by_no["N0SX300HMB0AQ"]["outsourcing_in_transit"] == 0
    assert short_by_no["N0SX300HMB0AQ"]["workshop_wip_ref"] == 150
    assert short_by_no["N0SX300HMB0AQ"]["buyer"] == "无采购记录"
    assert res["summary"]["shortage_total_qty"] == 149

    # Check covered items: finished order N999FINISHED excluded; N1CD00D0336AQ got 200 (not 700!); N3216BAL2S11Q got 60 (not 120!, neg stock clamped to 0)
    cov_by_no = {it["item_no"]: it for it in res["covered_items"]}
    assert set(cov_by_no.keys()) == {"N0SX300DYB0AQ", "N1CD00D0336AQ", "N3216BAL2S11Q"}
    assert cov_by_no["N0SX300DYB0AQ"]["outsourcing_in_transit"] == 200
    assert cov_by_no["N1CD00D0336AQ"]["unposted_iqc"] == 200
    assert cov_by_no["N3216BAL2S11Q"]["available_stock"] == 0
    assert cov_by_no["N3216BAL2S11Q"]["unposted_iqc"] == 60
    assert "applied_rules" in res["text"]
    assert any("DJ-SORT-01" in w and "合格数为 0" in w for w in res["warnings"])


def test_kit_check_review_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # P1-6: bare admin ID must not bypass channel isolation for wecom caller without prefix
    _setup_env(tmp_path, monkeypatch, wecom_map={"by_wecom_id": {"dws:yh": {"bh": "yaohu"}}}, admin_ids=["bare_alice"])
    pipe_noperm = _make_pipe(perms=[])
    with pytest.raises(AdapterError) as exc_ch:
        erp_kit_check.handle_request(
            {"arguments": {"orders": ["PO.1"]}, "caller": {"channel": "wecom", "contact_id": "bare_alice", "accounts": {"erp": {"newnuvo": "op1"}}}},
            pipe_query=pipe_noperm,
            qms_query=lambda _i: {"ok": True, "rows": []},
        )
    assert exc_ch.value.code == "ERP_PERM_DENIED"

    # P1-1: auxiliary query truncation fails closed; missing kc_ddjh does not falsely exclude order
    _setup_env(tmp_path, monkeypatch)
    pipe_aux_trunc = _make_pipe(
        mrp_rows=[["PO.1", "02P1", "01C1", "N1", "料", 10, 0, "发料"]],
        erp_1001_rows=[["N1", "审核", f"DJ-{i}", 1, "2026-12-20", f"s{i}", ""] for i in range(erp_kit_check.AUX_CAP_1001 + 1)],
    )
    with pytest.raises(AdapterError) as exc_aux:
        erp_kit_check.handle_request(
            {"arguments": {"orders": ["PO.1"]}, "caller": {"contact_id": "dws:yh"}},
            pipe_query=pipe_aux_trunc,
            qms_query=lambda _i: {"ok": True, "rows": []},
        )
    assert exc_aux.value.code == "RESULT_TRUNCATED"

    pipe_no_ddjh = _make_pipe(
        mrp_rows=[["PO.1", "02P1", "01C1", "N1", "料", 10, 0, "发料"]],
        ddjh_finished=[],
        inbound_finished=[["PO.1", "02P1", 1]],
    )
    res_keep = erp_kit_check.handle_request(
        {"arguments": {"orders": ["PO.1"]}, "caller": {"contact_id": "dws:yh"}},
        pipe_query=pipe_no_ddjh,
        qms_query=lambda _i: {"ok": True, "rows": []},
    )
    assert res_keep["orders_summary"][0]["excluded_as_finished"] is False
    assert any("缺失计划量" in w for w in res_keep["warnings"])

    # P2-1: empty active_items keeps checked flags False
    res_empty = erp_kit_check.handle_request(
        {"arguments": {"orders": ["PO.NONE"]}, "caller": {"contact_id": "dws:yh"}},
        pipe_query=_make_pipe(mrp_rows=[]),
        qms_query=lambda _i: {"ok": True, "rows": []},
    )
    assert res_empty["applied_rules"]["unposted_iqc_erp_checked"] is False
    assert res_empty["applied_rules"]["unposted_iqc_qms_checked"] is False

    # P2-2 & P2-6: LIKE wildcard escaped; float max_plan_rows rejected
    seen_like: list[str] = []
    erp_kit_check.handle_request(
        {"arguments": {"orders": ["PO_%[1]"], "exact_order": False}, "caller": {"contact_id": "dws:yh"}},
        pipe_query=_make_pipe(mrp_rows=[], seen_sqls=seen_like),
        qms_query=lambda _i: {"ok": True, "rows": []},
    )
    assert "LIKE '%PO[_][%][[]1]%'" in next(s for s in seen_like if "FROM kc_mrp m" in s)
    with pytest.raises(AdapterError) as exc_flt:
        erp_kit_check.handle_request(
            {"arguments": {"orders": ["PO.1"], "max_plan_rows": 10.5}, "caller": {"contact_id": "dws:yh"}}
        )
    assert exc_flt.value.code == "INVALID_ARG"

    # P1-1: QMS truncated flag returns ok=False
    qms_root = tmp_path / "kustom-qms-tr"
    (qms_root / "qmsquery").mkdir(parents=True)
    (qms_root / "qmsquery" / "qms_exec.ps1").write_text("# stub\n", encoding="utf-8")
    cfg = qms_root / "qms-db-ro.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("NUVO_QMS_ROOT", str(qms_root))
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(cfg))

    def fake_qms_tr(cmd: list[str], **_kwargs: Any) -> Any:
        Path(cmd[cmd.index("-Out") + 1]).write_text(json.dumps([{"id": "q0", "ok": True, "truncated": True, "rows": []}]), encoding="utf-8")
        return type("P", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

    monkeypatch.setattr(subprocess, "run", fake_qms_tr)
    assert erp_kit_check._default_qms_query(["N1"])["ok"] is False


def test_kit_check_qms_failure_honest_warning_and_hangka_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    pipe = _make_pipe(
        mrp_rows=[["PO.1", "02P1", "01C1", "N100", "电容", 10, 0, "发料"]],
        stock_rows=[["N100", 2, 2, 0, "2026-12-01 00:00:00"]],
    )
    # QMS error on newnuvo must NOT pretend QMS was checked
    res_fail = erp_kit_check.handle_request(
        {"arguments": {"db": "newnuvo", "orders": ["PO.1"]}, "caller": {"contact_id": "dws:yh"}},
        pipe_query=pipe,
        qms_query=lambda _items: {"ok": False, "rows": [], "error": "连接超时"},
    )
    assert res_fail["ok"] is True
    assert res_fail["applied_rules"]["unposted_iqc_erp_checked"] is True
    assert res_fail["applied_rules"]["unposted_iqc_qms_checked"] is False
    assert any("QMS 未过账合格到料未核查成功" in w for w in res_fail["warnings"])

    # hangka must NEVER call QMS or query non-1001 audited dedup events
    qms_called = False
    hk_sqls: list[str] = []

    def boom_qms(_items: list[str]) -> dict[str, Any]:
        nonlocal qms_called
        qms_called = True
        return {"ok": True, "rows": []}

    pipe_hk = _make_pipe(
        mrp_rows=[["PO.1", "02P1", "01C1", "N100", "电容", 10, 0, "发料"]],
        stock_rows=[["N100", 2, 2, 0, "2026-12-01 00:00:00"]],
        seen_sqls=hk_sqls,
    )
    res_hk = erp_kit_check.handle_request(
        {"arguments": {"db": "hangka", "orders": ["PO.1"]}, "caller": {"contact_id": "dws:zly"}},
        pipe_query=pipe_hk,
        qms_query=boom_qms,
    )
    assert qms_called is False
    assert res_hk["operator"] == "CKZW"
    assert res_hk["applied_rules"]["unposted_iqc_qms_checked"] is False
    assert res_hk["applied_rules"]["unposted_iqc_posted_event_nos"] == []
    assert not any("1004" in s for s in hk_sqls)
    assert any("未跨库查询 QMS" in w for w in res_hk["warnings"])
    assert "未执行 QMS 去重" in res_hk["text"]


def test_kit_check_fail_closed_truncation_perm_denied_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    rows_6 = [["PO.1", "02P1", "01C1", f"N{i}", "料", 10, 0, "发料"] for i in range(6)]
    pipe = _make_pipe(mrp_rows=rows_6)

    with pytest.raises(AdapterError) as exc_trunc:
        erp_kit_check.handle_request(
            {"arguments": {"orders": ["PO.1"], "max_plan_rows": 5}, "caller": {"contact_id": "dws:yh"}},
            pipe_query=pipe,
            qms_query=lambda _i: {"ok": True, "rows": []},
        )
    assert exc_trunc.value.code == "RESULT_TRUNCATED"

    # Explicit fail_on_truncate=false returns warning and truncated=True
    res_soft = erp_kit_check.handle_request(
        {"arguments": {"orders": ["PO.1"], "max_plan_rows": 5, "fail_on_truncate": False}, "caller": {"contact_id": "dws:yh"}},
        pipe_query=pipe,
        qms_query=lambda _i: {"ok": True, "rows": []},
    )
    assert res_soft["truncated"] is True
    assert any("fail_on_truncate=false" in w for w in res_soft["warnings"])

    # Missing menu permission 010610 -> ERP_PERM_DENIED
    pipe_noperm = _make_pipe(perms=["011030"])
    with pytest.raises(AdapterError) as exc_perm:
        erp_kit_check.handle_request(
            {"arguments": {"orders": ["PO.1"]}, "caller": {"contact_id": "dws:yh"}},
            pipe_query=pipe_noperm,
            qms_query=lambda _i: {"ok": True, "rows": []},
        )
    assert exc_perm.value.code == "ERP_PERM_DENIED"

    # Invalid args / unknown arg / unbound caller
    for bad_args in (
        {},
        {"orders": []},
        {"orders": ["PO.1';DROP TABLE x"]},
        {"orders": ["-bad"]},
        {"orders": ["PO.1"], "max_plan_rows": 0},
        {"orders": ["PO.1"], "max_plan_rows": 5001},
        {"orders": ["PO.1"], "exact_order": "true"},
        {"orders": ["PO.1"], "outsourcing_vendors": ["纳睿"]},
    ):
        with pytest.raises(AdapterError) as exc_bad:
            erp_kit_check.handle_request({"arguments": bad_args, "caller": {"contact_id": "dws:yh"}})
        assert exc_bad.value.code in ("INVALID_ARG", "UNKNOWN_ARG")

    with pytest.raises(AdapterError) as exc_unb:
        erp_kit_check.handle_request({"arguments": {"orders": ["PO.1"]}, "caller": {"contact_id": "dws:stranger"}})
    assert exc_unb.value.code == "UNBOUND_ERP_ACCOUNT"


def test_default_qms_query_pins_ps51_module_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    qms_root = tmp_path / "kustom-qms"
    (qms_root / "qmsquery").mkdir(parents=True)
    (qms_root / "qmsquery" / "qms_exec.ps1").write_text("# stub\n", encoding="utf-8")
    cfg = qms_root / "qms-db-ro.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("NUVO_QMS_ROOT", str(qms_root))
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(cfg))
    monkeypatch.setenv("PSModulePath", r"C:\Program Files\PowerShell\7\Modules")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "must-strip")

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        job_path = Path(cmd[cmd.index("-Job") + 1])
        captured["jobs"] = json.loads(job_path.read_text(encoding="utf-8"))
        out_path = Path(cmd[cmd.index("-Out") + 1])
        out_path.write_text(json.dumps({"id": "q0", "ok": True, "rows": [["N1", "DJ1", "2026-12-23", 10, 10, "合格", ""]]}), encoding="utf-8")
        return type("P", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = erp_kit_check._default_qms_query(["N1"])
    assert res["ok"] is True
    assert res["db"] == "NUVOSQL"
    assert len(res["rows"]) == 1
    assert "FROM [NUVOSQL].dbo.检验单" in captured["jobs"][0]["sql"]
    assert "CAST(ISNULL(送货单号,'') AS varchar(64))" in captured["jobs"][0]["sql"]
    assert captured["env"]["PSModulePath"] == erp_kit_check.WIN_PS51_MODULE_PATH
    assert "DEEPSEEK_API_KEY" not in captured["env"]

    monkeypatch.setenv("NUVO_QMS_SQL_DB", "NUVOSQL];DROP TABLE x--")
    bad_res = erp_kit_check._default_qms_query(["N1"])
    assert bad_res["ok"] is False
    assert "非法字符" in bad_res["error"]


def test_kit_check_dedups_qms_against_outsourcing_and_other_inbounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression for BUG-20261225-101406-1be3: 1004/1005/1006/1012 audited inbounds must dedup QMS batches."""
    _setup_env(tmp_path, monkeypatch)
    seen_sqls: list[str] = []
    pipe = _make_pipe(
        mrp_rows=[
            ["PO.211490", "02X6000001AQ", "01X300ZB00AQ", "N0SX300ZB00AQ", "贴片板 X300主板组件", 100, 0, "新计划"],
        ],
        ddjh_finished=[["PO.211490", "02X6000001AQ", 100, 0, "发料"]],
        stock_rows=[["N0SX300ZB00AQ", 54, 54, 0, "2026-10-22 11:18:40"]],
        erp_other_posted_rows=[
            ["N0SX300ZB00AQ", "2101435"],
            ["N0SX300ZB00AQ", "2101451"],
            ["N0SX300ZB00AQ", "2101383"],
            ["N0SX300ZB00AQ", "FIX-001"],
            ["N0SX300ZB00AQ", "GIFT-01"],
        ],
        seen_sqls=seen_sqls,
    )

    def fake_qms(_items: list[str]) -> dict[str, Any]:
        return {
            "ok": True,
            "rows": [
                ["N0SX300ZB00AQ", "2101435", "2026-10-20", 2, 2, "合格", ""],
                ["N0SX300ZB00AQ", "2101451", "2026-10-20", 98, 98, "合格", ""],
                ["N0SX300ZB00AQ", "2101383", "2026-12-01", 10, 10, "合格", ""],
                ["N0SX300ZB00AQ", "FIX-001", "2026-12-05", 5, 5, "合格", ""],
                ["N0SX300ZB00AQ", "GIFT-01", "2026-12-10", 3, 3, "合格", ""],
                ["N0SX300ZB00AQ", "REAL-UNPOSTED", "2026-12-22", 12, 12, "合格", ""],
            ],
        }

    res = erp_kit_check.handle_request(
        {
            "arguments": {
                "db": "newnuvo",
                "orders": ["PO.211490"],
                "products": ["02X6000001AQ"],
                "include_outsourcing": False,
            },
            "caller": {"contact_id": "dws:yh"},
        },
        pipe_query=pipe,
        qms_query=fake_qms,
    )
    assert res["ok"] is True
    assert res["applied_rules"]["unposted_iqc_posted_event_nos"] == ["1001", "1004", "1005", "1006", "1012"]
    row = res["shortage_items"][0]
    assert row["item_no"] == "N0SX300ZB00AQ"
    assert row["unposted_iqc"] == 12
    assert row["net_shortage"] == 34  # 100 - 54 - 12
    assert "1001/1004/1005/1006/1012" in res["text"]
    inb_1001 = next(s for s in seen_sqls if "m.event_no = '1001'" in s)
    assert "cg_accept_account" in inb_1001
    other_sql = next(s for s in seen_sqls if "m.event_no IN ('1004', '1005', '1006', '1012')" in s)
    assert "cg_accept_account" not in other_sql
    assert "SELECT DISTINCT TOP 5001 " in other_sql
    assert "新单" not in other_sql

    res_no_iqc = erp_kit_check.handle_request(
        {
            "arguments": {
                "db": "newnuvo",
                "orders": ["PO.211490"],
                "products": ["02X6000001AQ"],
                "include_unposted_iqc": False,
                "include_outsourcing": False,
            },
            "caller": {"contact_id": "dws:yh"},
        },
        pipe_query=pipe,
        qms_query=fake_qms,
    )
    assert res_no_iqc["applied_rules"]["unposted_iqc_posted_event_nos"] == []
    assert res_no_iqc["applied_rules"]["qms_iqc_lookback_days"] is None
    assert res_no_iqc["applied_rules"]["dj_no_canonical_dedup"] is False
    assert res_no_iqc["shortage_items"][0]["net_shortage"] == 46


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0001758", ("0001758", "1758")),
        ("0001773-1", ("0001773", "0001773-1", "1773")),
        ("2100418*", ("2100418", "2100418*")),
        ("0001761*-1", ("0001761", "0001761*-1", "1761")),
        ("0001761-1*", ("0001761", "0001761-1", "0001761-1*", "1761")),
        ("f202603913", ("F202603913",)),
        ("0", ()),
        ("0000", ()),
        ("0000*", ()),
        ("", ()),
        ("12-1", ("12-1",)),
        ("001-1", ("001-1",)),
        ("0012-1", ("0012-1",)),
        ("0000-1", ("0000-1",)),
        ("FIX-001", ("FIX-001",)),
        ("GIFT-01", ("GIFT-01",)),
        ("2026-001", ("2026-001",)),
        ("2026-12-01", ("2026-12-01",)),
        ("A-12-3", ("A-12-3",)),
        ("0001761--1", ("0001761--1",)),
    ],
)
def test_dj_dedup_keys_variants(raw: str, expected: tuple[str, ...]) -> None:
    assert erp_kit_check._dj_dedup_keys(raw) == expected


def test_kit_check_dedups_qms_with_canonical_dj_no_and_30d_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for BUG-20261225-124126-838e: canonical dj_no dedup + 30d QMS lookback."""
    _setup_env(tmp_path, monkeypatch)
    seen_sqls: list[str] = []
    pipe = _make_pipe(
        mrp_rows=[
            ["PO.PO26B05005", "02TEST0001AQ", "02TEST0001AQ", "N31112002011Q", "测试铁箱", 1000, 0, "发料"],
        ],
        ddjh_finished=[["PO.PO26B05005", "02TEST0001AQ", 1000, 0, "发料"]],
        stock_rows=[["N31112002011Q", 100, 100, 0, "2026-12-20 10:00:00"]],
        erp_1001_rows=[
            ["N31112002011Q", "审核", "0001758", 300, "2026-10-29", "s1", ""],
            ["N31112002011Q", "审核", "0001773-1", 50, "2026-11-05", "s2", ""],
            ["N31112002011Q", "审核", "2100418*", 80, "2026-11-18", "s3", ""],
            ["N31112002011Q", "审核", "0001761*-1", 40, "2026-11-20", "s4", ""],
            ["N31112002011Q", "新单", "0001917", 200, "2026-12-24", "s5", ""],
        ],
        seen_sqls=seen_sqls,
    )

    def fake_qms(_items: list[str]) -> dict[str, Any]:
        return {
            "ok": True,
            "db": "NUVOSQL",
            "rows": [
                ["N31112002011Q", "1758", "2026-12-10", 300, 300, "合格", "进仓"],
                ["N31112002011Q", "1773", "2026-12-11", 50, 50, "合格", "进仓"],
                ["N31112002011Q", "2100418", "2026-12-12", 80, 80, "合格", "进仓"],
                ["N31112002011Q", "1761", "2026-12-13", 40, 40, "合格", "进仓"],
                ["N31112002011Q", "1917", "2026-12-23", 200, 200, "合格", "进仓"],
                ["N31112002011Q", "2001", "2026-12-24", 120, 120, "合格", "进仓"],
                ["N31112002011Q", "0002001", "2026-12-24", 120, 120, "合格", "进仓"],
                ["N31112002011Q", "0000", "2026-12-19", 99, 99, "合格", "进仓"],
            ],
        }

    res = erp_kit_check.handle_request(
        {
            "arguments": {
                "db": "newnuvo",
                "orders": ["PO.PO26B05005"],
                "include_outsourcing": False,
            },
            "caller": {"contact_id": "dws:yh"},
        },
        pipe_query=pipe,
        qms_query=fake_qms,
    )
    assert res["ok"] is True
    assert res["applied_rules"]["qms_iqc_lookback_days"] == 30
    assert res["applied_rules"]["dj_no_canonical_dedup"] is True
    assert "近 30d" in res["text"]
    assert "归一化单号" in res["text"]
    # 1001 draft (200) + single unposted QMS batch 2001 (120) = 320; 0000 skipped by stock timestamp
    row = res["shortage_items"][0]
    assert row["unposted_iqc"] == 320
    assert row["net_shortage"] == 580  # 1000 - 100 - 320

    # Verify _default_qms_query SQL uses 30-day lookback window
    qms_cfg = tmp_path / "kustom-qms" / "qms-db-ro.json"
    qms_exec = tmp_path / "kustom-qms" / "qmsquery" / "qms_exec.ps1"
    qms_cfg.parent.mkdir(parents=True, exist_ok=True)
    qms_exec.parent.mkdir(parents=True, exist_ok=True)
    qms_cfg.write_text("{}", encoding="utf-8")
    qms_exec.write_text("", encoding="utf-8")
    monkeypatch.setenv("NUVO_QMS_ROOT", str(tmp_path / "kustom-qms"))
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(qms_cfg))
    monkeypatch.setenv("NUVO_QMS_SQL_DB", "NUVOSQL")
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        job_path = Path(cmd[cmd.index("-Job") + 1])
        captured["jobs"] = json.loads(job_path.read_text(encoding="utf-8"))
        out_path = Path(cmd[cmd.index("-Out") + 1])
        out_path.write_text(json.dumps({"id": "q0", "ok": True, "rows": []}), encoding="utf-8")
        return type("P", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

    monkeypatch.setattr(subprocess, "run", fake_run)
    q_res = erp_kit_check._default_qms_query(["N31112002011Q"])
    assert q_res["ok"] is True
    assert "DATEADD(day, -30," in captured["jobs"][0]["sql"]
    assert "DATEADD(day, -90," not in captured["jobs"][0]["sql"]
    assert "CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120), 120)" in captured["jobs"][0]["sql"]
    for sql in [*seen_sqls, captured["jobs"][0]["sql"]]:
        assert sql.count("(") == sql.count(")"), f"Unbalanced parens in SQL: {sql}"

    # Non-QMS DB (hangka) must report QMS lookback/dedup flags as disabled
    res_hk = erp_kit_check.handle_request(
        {
            "arguments": {"db": "hangka", "orders": ["PO.PO26B05005"], "include_outsourcing": False},
            "caller": {"contact_id": "dws:yh"},
        },
        pipe_query=pipe,
        qms_query=fake_qms,
    )
    assert res_hk["applied_rules"]["qms_iqc_lookback_days"] is None
    assert res_hk["applied_rules"]["dj_no_canonical_dedup"] is False


def test_kit_check_warns_negative_stock_and_filters_pseudo_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    seen_sqls: list[str] = []
    pipe = _make_pipe(
        mrp_rows=[["PO.1", "02P1", "01C1", "N-NEG", "电容", 10, 0, "发料"]],
        stock_rows=[["N-NEG", 20, 20, -7, "2026-12-20 10:00:00"]],
        seen_sqls=seen_sqls,
    )
    res = erp_kit_check.handle_request(
        {"arguments": {"orders": ["PO.1"]}, "caller": {"contact_id": "dws:yh"}},
        pipe_query=pipe,
        qms_query=lambda _i: {"ok": True, "rows": []},
    )
    assert res["ok"] is True
    assert any("负库存分仓" in w and "N-NEG(-7)" in w for w in res["warnings"])
    ddjh_sqls = [s for s in seen_sqls if "FROM kc_ddjh" in s and "AS open_qty" in s]
    assert len(ddjh_sqls) == 1
    assert "NOT LIKE '统计用%'" in ddjh_sqls[0]
    assert "<> '安全库存'" in ddjh_sqls[0]
    assert "NOT LIKE '%-测试'" in ddjh_sqls[0]
    assert "NOT LIKE '测试%'" in ddjh_sqls[0]
    assert "NOT LIKE '%测试%'" not in ddjh_sqls[0]
