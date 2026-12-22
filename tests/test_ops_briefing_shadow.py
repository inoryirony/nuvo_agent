from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import ops_briefing_shadow as mod  # noqa: E402

FIXTURE_PATH = REPO_ROOT / "evals" / "fixtures" / "ops_briefing_sample.json"


FORBIDDEN_BOSS_TERMS: tuple[str, ...] = (
    "Shadow",
    "SHADOW",
    "shadow",
    "shadow-history",
    "ops-briefing.json",
    "SEND_DAILY_REPORT",
    "Pulsar",
    "Console",
    "ToolGateway",
    "黑板",
    "护栏",
    "沙箱",
    "业务锁",
    "waiting_hitl",
    "010707",
    "010708",
    "erp_po",
    "qms_process",
    "qms_patrol",
    "qms_qa",
    "aide_board",
    "po_overdue_days",
    "board_stale_hours",
    "stock_date",
    "RED",
    "YELLOW",
    "GREEN",
    "NUVOSQL",
    "SMB",
    "防自审链",
    "QA 草稿",
)


def _assert_no_boss_jargon(text: str) -> None:
    leaked = [term for term in FORBIDDEN_BOSS_TERMS if term in text]
    assert not leaked, f"boss-facing output leaked backend terms: {leaked}"


def test_fixture_shadow_run_detects_red_and_yellow(tmp_path: Path) -> None:
    out_root = tmp_path / "briefing"
    now = datetime(2026, 12, 20, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    res = mod.run_shadow_briefing(
        output_root=out_root,
        report_date="20261219",
        report_variant="ops-briefing-shadow",
        fixture_json=FIXTURE_PATH,
        now_dt=now,
    )
    assert res["shadow_only"] is True
    assert res["overall_status"] == "red"
    assert res["red_count"] == 2  # overdue POs + QA rejected lot
    assert res["yellow_count"] >= 4  # large recent PO + unrepaired process + missing patrol dept + patrol NG + unaudited QA
    assert res["erp_po_pending"] == 3
    assert res["erp_po_overdue"] == 2
    assert res["details"]["erp_po"]["metrics"]["excluded_legacy_count"] == 1
    assert res["details"]["erp_po"]["metrics"]["large_recent_count"] == 1
    assert res["qms_process_unrepaired"] == 4
    assert res["qms_qa_unaudited"] == 2
    assert res["qms_qa_rejected"] == 1
    assert res["qms_patrol_missing_depts"] == 1
    assert "board_operator_pending" not in res
    assert "guard_denied_24h" not in res

    report_dir = out_root / "20261219-ops-briefing-shadow"
    assert (report_dir / "summary.json").is_file()
    assert (report_dir / "summary.txt").is_file()
    assert (report_dir / "briefing.html").is_file()
    txt = (report_dir / "summary.txt").read_text(encoding="utf-8")
    html_text = (report_dir / "briefing.html").read_text(encoding="utf-8")
    assert "罗孚每日经营与质量简报" in txt
    assert "需重点关注" in html_text
    assert "重点待确认采购明细" in html_text
    assert "新罗孚" in html_text
    assert "杭咖" in html_text
    assert "PO20150001" not in html_text
    assert "PO26120088" in html_text
    _assert_no_boss_jargon(txt)
    _assert_no_boss_jargon(html_text)

    hist_lines = (out_root / "shadow-history.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(hist_lines) == 1
    hist = json.loads(hist_lines[0])
    assert hist["report_date"] == "20261219"
    assert hist["overall_status"] == "red"
    assert "board_operator_pending" not in hist
    assert "guard_denied_24h" not in hist
    assert hist["erp_po_pending_amount"] == pytest.approx(230800.5)


def test_all_green_silent_first_summary(tmp_path: Path) -> None:
    fixture = tmp_path / "green.json"
    fixture.write_text(
        json.dumps(
            {
                "erp_po": {"ok": True, "orders": []},
                "qms_process": {"ok": True, "rows": []},
                "qms_patrol": {
                    "ok": True,
                    "rows": [
                        {"受检部门": "二工段装配一", "不合格项数": 0, "备注": ""},
                        {"受检部门": "二工段装配二", "不合格项数": 0, "备注": ""},
                        {"受检部门": "三工段", "不合格项数": 0, "备注": ""},
                    ],
                },
                "qms_qa": {
                    "ok": True,
                    "rows": [
                        {"检验编号": "QA26120099", "型号规格": "DEMO", "检验结果": "合格", "审核": 1}
                    ],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out_root = tmp_path / "green-out"
    res = mod.run_shadow_briefing(
        output_root=out_root,
        report_date="20261219",
        report_variant="ops-briefing-shadow",
        fixture_json=fixture,
    )
    assert res["overall_status"] == "green"
    assert res["red_count"] == 0
    assert res["yellow_count"] == 0
    report_dir = out_root / "20261219-ops-briefing-shadow"
    txt = (report_dir / "summary.txt").read_text(encoding="utf-8")
    html_text = (report_dir / "briefing.html").read_text(encoding="utf-8")
    assert "暂无需要关注的异常" in txt
    assert "今日正常" in html_text
    _assert_no_boss_jargon(txt)
    _assert_no_boss_jargon(html_text)


def test_partial_source_failure_degrades_gracefully(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEND_DAILY_REPORT", "1")
    fixture = tmp_path / "partial.json"
    fixture.write_text(
        json.dumps(
            {
                "erp_po": {"ok": True, "orders": []},
                "qms_process": {"ok": False, "error": "NUVOSQL timeout"},
                "qms_patrol": {"ok": False, "error": "SMB offline"},
                "qms_qa": {"ok": True, "rows": []},
            }
        ),
        encoding="utf-8",
    )
    out_root = tmp_path / "partial-out"
    res = mod.run_shadow_briefing(
        output_root=out_root,
        report_date="20261219",
        report_variant="ops-briefing-shadow",
        fixture_json=fixture,
    )
    assert res["shadow_ignored_send"] is True
    assert res["sources"]["erp_po"]["ok"] is True
    assert res["sources"]["qms_process"]["ok"] is False
    assert res["sources"]["qms_patrol"]["ok"] is False
    report_dir = out_root / "20261219-ops-briefing-shadow"
    txt = (report_dir / "summary.txt").read_text(encoding="utf-8")
    html_text = (report_dir / "briefing.html").read_text(encoding="utf-8")
    assert "产线质量系统" in txt
    assert "现场巡检记录" in txt
    assert "暂时未能连通" in html_text
    _assert_no_boss_jargon(txt)
    _assert_no_boss_jargon(html_text)


def test_mint_readonly_cap_token_excludes_write_locks_and_verifies_with_pulsar() -> None:
    policy = pytest.importorskip("workflows.aide.policy")
    perms_path = REPO_ROOT / "config" / "permissions.example.json"
    token = mod.mint_readonly_cap_token(
        perms_path,
        "test-signing-key-readonly",
        principal="admin_primary",
        ttl_sec=120,
        now_sec=1_800_000_000,
    )
    claims = policy.verify_cap_token(token, "test-signing-key-readonly", now_sec=1_800_000_010)
    assert claims is not None
    assert claims["principal"] == "admin_primary"
    assert claims["synthetic"] is True
    assert set(claims["locks"]) == {"erp_read", "qms_read"}
    assert "erp_stock_draft" not in claims["locks"]
    assert "qms_qa_write" not in claims["locks"]
    assert "erp_po_confirm" not in claims["locks"]


def test_runs_through_pulsar_daily_report_wrapper_dry_run(tmp_path: Path) -> None:
    daily_report = pytest.importorskip("workflows.aide.ops.daily_report")
    out_root = tmp_path / "dr-out"
    res_path = tmp_path / "run.report.json"
    rc = daily_report.run_daily_report(
        script=REPO_ROOT / "scripts" / "ops_briefing_shadow.py",
        output_root=out_root,
        report_date="20261219",
        report_variant="ops-briefing-shadow",
        dry_run=True,
        extra_env={"OUTPUT_ROOT": str(out_root)},
        result_path=res_path,
    )
    assert rc == 0
    env = json.loads(res_path.read_text(encoding="utf-8"))
    assert env["schema_version"] == 1
    assert env["outcome"] == "final"
    assert "（未外发）" in env["headline"]
    assert any(b.get("kind") == "kv" and b.get("title") == "关键指标" for b in env["blocks"])
    assert any(b.get("kind") == "link" and "briefing.html" in b.get("label", "") for b in env["blocks"])


def test_real_rover_field_shapes_legacy_nuvo_exclusion_and_backfill(tmp_path: Path) -> None:
    fixture = tmp_path / "rover_fields.json"
    fixture.write_text(
        json.dumps(
            {
                "erp_po": {
                    "ok": True,
                    "orders": [
                        {
                            "db": "newnuvo",
                            "po_no": "2026003407",
                            "stock_date": "2026-12-10",
                            "stock_man": "张工",
                            "supplier_name": "示例超期供应商",
                            "status": "新单",
                            "total_amount": "1175.00",
                        },
                        {
                            "db": "hangka",
                            "po_no": "2026003499",
                            "stock_date": "2026-12-17",
                            "stock_man": "李工",
                            "supplier_name": "示例大额供应商",
                            "status": "采购员确认",
                            "total_amount": "150000.00",
                        },
                        {
                            "db": "nuvo",
                            "po_no": "2018000012",
                            "stock_date": "2018-04-02",
                            "stock_man": "历史员",
                            "supplier_name": "已停用账套供应商",
                            "status": "新单",
                            "total_amount": "88000.00",
                        },
                    ],
                },
                "qms_process": {
                    "ok": True,
                    "rows": [
                        {
                            "班组": "二工段装配二",
                            "失效类别": "电性能检验",
                            "产品型号": "DEMO-X1",
                            "交检缺陷数": 2,
                        }
                    ],
                },
                "qms_patrol": {
                    "ok": True,
                    "supported_departments": ["二工段装配一", "二工段装配二", "三工段"],
                    "rows": [
                        {
                            "patrol_no": "XJ26120055",
                            "patrol_date": "2026-12-18",
                            "department": "二工段装配一",
                            "anomaly": "测试异常项",
                        },
                        {
                            "patrol_no": "XJ26120056",
                            "patrol_date": "2026-12-18",
                            "department": "二工段装配二",
                            "anomaly": "无",
                        },
                    ],
                },
                "qms_qa": {
                    "ok": True,
                    "rows": [
                        {"检验编号": "QA26120090", "型号规格": "DEMO-X1", "检验员": "王工", "检验日期": "2026-12-18", "检验结果": "合格", "审核": False},
                        {"检验编号": "QA26120099", "型号规格": "DEMO-X2", "检验员": "赵工", "检验日期": "2026-12-20", "检验结果": "批退", "审核": False},
                    ],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    tz = ZoneInfo("Asia/Shanghai")
    out_root = tmp_path / "bf-out"
    res18 = mod.run_shadow_briefing(
        output_root=out_root,
        report_date="20261218",
        fixture_json=fixture,
        now_dt=datetime(2026, 12, 20, 8, 0, tzinfo=tz),
    )
    assert res18["qms_qa_rejected"] == 0
    assert res18["qms_qa_unaudited"] == 1
    assert res18["erp_po_pending"] == 2
    assert res18["erp_po_overdue"] == 1  # 2026-12-10 is 8 days old (>=5); 2026-12-17 is 1 day old
    assert res18["details"]["erp_po"]["metrics"]["excluded_legacy_count"] == 1
    assert res18["details"]["erp_po"]["metrics"]["large_recent_count"] == 1
    assert res18["details"]["qms_process"]["metrics"]["by_model"] == {"DEMO-X1": 1}
    assert res18["details"]["qms_patrol"]["metrics"]["ng_record_count"] == 1

    report_dir = out_root / "20261218-ops-briefing-shadow"
    txt = (report_dir / "summary.txt").read_text(encoding="utf-8")
    html_text = (report_dir / "briefing.html").read_text(encoding="utf-8")
    assert "2018000012" not in txt
    assert "2018000012" not in html_text
    assert "待主管审核" in txt
    assert "DEMO-X1" in txt
    _assert_no_boss_jargon(txt)
    _assert_no_boss_jargon(html_text)

    env_file = tmp_path / "pilot-env.json"
    env_file.write_text(json.dumps({"PULSAR_GATEWAY_SIGNING_KEY": "envfile-secret"}), encoding="utf-8")
    assert mod._read_signing_key("PULSAR_GATEWAY_SIGNING_KEY", env_file) == "envfile-secret"

    rc = mod.main(
        [
            "--fixture-json",
            str(fixture),
            "--output-root",
            str(tmp_path / "cli-bf"),
            "--report-date",
            "20261219",
            "--backfill-days",
            "2",
        ]
    )
    assert rc == 0
    assert (tmp_path / "cli-bf" / "20261218-ops-briefing-shadow" / "summary.json").is_file()
    assert (tmp_path / "cli-bf" / "20261219-ops-briefing-shadow" / "summary.json").is_file()
