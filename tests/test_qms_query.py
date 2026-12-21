from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import pytest

QMSQUERY_DIR = Path(__file__).resolve().parents[1] / "services" / "kustom_qms" / "qmsquery"


def _load_qmsquery():
    if str(QMSQUERY_DIR) not in sys.path:
        sys.path.insert(0, str(QMSQUERY_DIR))
    mods = {}
    for name in ("qms_queries", "qms_sheets", "qms_query"):
        spec = importlib.util.spec_from_file_location(name, QMSQUERY_DIR / f"{name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        mods[name] = mod
    return mods["qms_queries"], mods["qms_sheets"], mods["qms_query"]


Q, S, M = _load_qmsquery()


def test_export_path_rejects_traversal_and_absolute(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "EXPORT_DIR", str(tmp_path))
    who = {"account": "tester", "label": "tester"}
    ok_path = Path(M.export_path("report", who))
    assert ok_path.name == "report.xlsx"
    assert ok_path.resolve().is_relative_to(tmp_path.resolve())

    for bad in ("/etc/passwd", r"C:\Windows\evil.json", r"C:evil.json", "../escape.xlsx", "sub/a.xlsx", "..", "."):
        with pytest.raises(M.Usage):
            M.export_path(bad, who)

    dot_who = {"account": "..", "label": ".."}
    safe = Path(M.export_path("out.csv", dot_who))
    assert safe.resolve().is_relative_to(tmp_path.resolve())


def test_session_contact_fail_closed_and_wecom_impersonation_blocked(tmp_path, monkeypatch):
    bad_ctx = tmp_path / "ctx.json"
    bad_ctx.write_text("{broken json", encoding="utf-8")
    monkeypatch.setenv("DWS_TASK_CONTEXT_FILE", str(bad_ctx))
    monkeypatch.delenv("DWS_TASK_CONTEXT", raising=False)
    with pytest.raises(M.Deny):
        M.session_contact()

    good_ctx = tmp_path / "good.json"
    good_ctx.write_text(json.dumps({"contact_id": "u_self"}), encoding="utf-8")
    monkeypatch.setenv("DWS_TASK_CONTEXT_FILE", str(good_ctx))
    assert M.session_contact() == "u_self"

    # Attempting to impersonate another user via --wecom-id must be denied
    args = argparse.Namespace(account=None, wecom_id="u_admin")
    with pytest.raises(M.Deny):
        M.resolve_identity(args, "nuvo")


def test_check_perm_fails_closed_when_count_job_errors(monkeypatch):
    monkeypatch.setattr(M, "fetch", lambda sql, n, rec=None: (["YXQ", "NAME", "yhxm", "ksmc", "QX"], [[7, "alice", "Alice", "QC", 0]]))
    monkeypatch.setattr(
        M,
        "run_sql",
        lambda jobs, max_rows=201, timeout=90: [
            {"id": "g", "ok": True, "rows": [[0]]},
            {"id": "n", "ok": False, "error": "timeout"},
        ],
    )
    with pytest.raises(RuntimeError, match="timeout"):
        M.check_perm("nuvo", "alice", {"menu": "101", "menu_name": "来料检验", "name": "来料检验"})


def test_qms_sheets_path_traversal_blocked():
    assert S.iqc_path("261200001.1").endswith("261200001.1.txt")
    for bad in ("../secret", r"..\..\boot", r"\\evil\share\x", "C:foo", "a/b", "", " "):
        with pytest.raises(ValueError):
            S.iqc_path(bad)
        with pytest.raises(ValueError):
            S.qa_path(bad)
        with pytest.raises(ValueError):
            S.tpl_path(bad)


def test_qc_schedule_uses_outer_alias_and_date_compact_formats():
    args = argparse.Namespace(
        line="L1",
        model="C35",
        kw="BOGEN",
        limit=10,
        since="20261126",
        until="202611",
        month="202611",
        year=None,
        days=None,
    )
    sql = Q._qc_schedule(args)
    assert "计划生产1 LIKE" not in sql
    assert "计划生产 LIKE" in sql
    assert Q._ym("202611") == (2026, 11)
    assert Q._ym("11")[1] == 11
    assert Q._ym("11")[0] >= 2026
    assert Q._d("20261126") == "20261126"
    assert Q._d("202611") == "20261101"


def test_tpl_show_propagates_sql_error(monkeypatch):
    monkeypatch.setattr(
        M,
        "run_sql",
        lambda jobs, max_rows=500, timeout=60: [
            {"id": "dic", "ok": True, "rows": []},
            {"id": "cnt", "ok": True, "rows": []},
            {"id": "mat", "ok": False, "error": "read-only guard"},
        ],
    )
    args = argparse.Namespace(kw=None, item="SP_100", out=None)
    with pytest.raises(RuntimeError, match="read-only guard"):
        M.tpl_show(args, {"account": "alice"}, {})


def test_json_mode_clamps_limit_runs_post_and_logs_ok(monkeypatch, capsys):
    seen_limits: list[int] = []
    post_called = []
    logged: list[dict] = []

    monkeypatch.setattr(M, "resolve_identity", lambda a, db: ("alice", "account", "alice"))
    monkeypatch.setattr(M, "check_perm", lambda db, acc, d: {"account": acc, "yhxm": "Alice", "ksmc": "QC", "admin": True})

    def fake_fetch(sql, n, rec=None):
        seen_limits.append(n)
        return ["id"], [[1]]

    monkeypatch.setattr(M, "fetch", fake_fetch)
    monkeypatch.setitem(M.POST, "routine_tests", lambda cols, rows: post_called.append((cols, rows)))
    monkeypatch.setattr(M, "_log", lambda rec: logged.append(dict(rec)))

    rc = M.main(["routine_tests", "--account", "alice", "--limit", "999999", "--json"])
    assert rc == 0
    assert seen_limits == [M.MAX_LIMIT]
    assert len(post_called) == 1
    assert logged and logged[0].get("ok") is True
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows"] == [[1]]
