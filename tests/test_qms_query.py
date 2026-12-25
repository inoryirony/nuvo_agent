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


def test_resolve_qms_root_and_paths_precedence(tmp_path):
    assert M.resolve_qms_root({}) == M.DEFAULT_QMS_ROOT
    assert M.resolve_qms_root({"NUVO_QMS_ROOT": str(tmp_path)}) == str(tmp_path)

    # Export dir: DWS_QMS_EXPORT_DIR > NUVO_QMS_ROOT/exports > DEFAULT_QMS_ROOT/exports
    assert M.resolve_qms_path("exports", ("DWS_QMS_EXPORT_DIR",), env={"DWS_QMS_EXPORT_DIR": "/explicit", "NUVO_QMS_ROOT": str(tmp_path)}) == "/explicit"
    assert Path(M.resolve_qms_path("exports", ("DWS_QMS_EXPORT_DIR",), env={"NUVO_QMS_ROOT": str(tmp_path)})) == tmp_path / "exports"
    assert M.resolve_qms_path("exports", ("DWS_QMS_EXPORT_DIR",), env={}).endswith("exports")

    # Map file: DWS_QMS_WECOM_MAP > QMS_WECOM_MAP > NUVO_QMS_ROOT > existing parent dir > DEFAULT_QMS_ROOT
    parent_map = tmp_path / "qms-wecom-map.json"
    parent_map.write_text("{}", encoding="utf-8")
    assert (
        M.resolve_qms_path("qms-wecom-map.json", ("DWS_QMS_WECOM_MAP", "QMS_WECOM_MAP"), prefer_parent_if_exists=True, parent_dir=str(tmp_path), env={})
        == str(parent_map)
    )
    assert (
        Path(
            M.resolve_qms_path(
                "qms-wecom-map.json",
                ("DWS_QMS_WECOM_MAP", "QMS_WECOM_MAP"),
                prefer_parent_if_exists=True,
                parent_dir=str(tmp_path),
                env={"NUVO_QMS_ROOT": "/custom-root"},
            )
        )
        == Path("/custom-root") / "qms-wecom-map.json"
    )
    assert (
        M.resolve_qms_path(
            "qms-wecom-map.json",
            ("DWS_QMS_WECOM_MAP", "QMS_WECOM_MAP"),
            prefer_parent_if_exists=True,
            parent_dir=str(tmp_path),
            env={"QMS_WECOM_MAP": "/legacy-map.json", "NUVO_QMS_ROOT": "/custom-root"},
        )
        == "/legacy-map.json"
    )


def test_winps_env_and_run_sql_exec_script(monkeypatch, tmp_path):
    import os
    import types

    sys_mod = r"C:\Windows\System32\WindowsPowerShell\v1.0\Modules"
    with monkeypatch.context() as mp:
        mp.setattr(os, "name", "nt")
        mp.delenv("PSModulePath", raising=False)
        mp.setenv("PSMODULEPATH", r"D:\custom\mods")
        repaired_env = M.winps_env()
        assert "PSModulePath" not in repaired_env
        repaired = repaired_env["PSMODULEPATH"]
        assert repaired == f"{sys_mod};" + r"D:\custom\mods"

        mp.setenv("PSMODULEPATH", repaired)
        assert M.winps_env()["PSMODULEPATH"] == repaired

    seen_cmd = []
    seen_env = {}

    def fake_run(cmd, **kwargs):
        seen_cmd[:] = cmd
        seen_env.clear()
        seen_env.update(kwargs.get("env") or {})
        out_path = cmd[cmd.index("-Out") + 1]
        # Simulate PowerShell 5.1 returning a single JSON object instead of a 1-element list
        Path(out_path).write_text(json.dumps({"id": "q1", "ok": True, "cols": ["a"], "rows": [[1]]}), encoding="utf-8")
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    # NUVO_QMS_ROOT containing qms-db.json wires NUVO_QMS_DB_CONFIG into child env
    db_cfg = tmp_path / "qms-db.json"
    db_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.delenv("NUVO_QMS_DB_CONFIG", raising=False)
    monkeypatch.setenv("NUVO_QMS_ROOT", str(tmp_path))
    monkeypatch.setattr(M.subprocess, "run", fake_run)
    res = M.run_sql([("q1", "SELECT 1")], max_rows=10, timeout=15, exec_script="/custom/qms_exec.ps1")
    assert seen_cmd[seen_cmd.index("-File") + 1] == "/custom/qms_exec.ps1"
    assert seen_env.get("NUVO_QMS_DB_CONFIG") == str(db_cfg)
    assert res == [{"id": "q1", "ok": True, "cols": ["a"], "rows": [[1]]}]

    # Whitespace stderr falls back to UTF-8 stdout error without mojibake
    monkeypatch.setattr(
        M.subprocess,
        "run",
        lambda cmd, **kw: types.SimpleNamespace(returncode=1, stdout="数据库连接失败".encode(), stderr=b"  \r\n "),
    )
    with pytest.raises(RuntimeError, match="数据库连接失败"):
        M.run_sql([("q1", "SELECT 1")])

    # Non-UTF8 GBK error still decodes cleanly via fallback
    monkeypatch.setattr(
        M.subprocess,
        "run",
        lambda cmd, **kw: types.SimpleNamespace(returncode=1, stdout=b"", stderr="权限不足".encode("gbk")),
    )
    with pytest.raises(RuntimeError, match="权限不足"):
        M.run_sql([("q1", "SELECT 1")])

    # Non-list out.json raises RuntimeError instead of returning bad type
    def fake_bad_json(cmd, **kw):
        Path(cmd[cmd.index("-Out") + 1]).write_text("123", encoding="utf-8")
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(M.subprocess, "run", fake_bad_json)
    with pytest.raises(RuntimeError, match="无效 JSON 类型"):
        M.run_sql([("q1", "SELECT 1")])

    # Both PS1 scripts preserve UTF-8 BOM and check $env:NUVO_QMS_ROOT for qms-db.json
    for ps1 in (QMSQUERY_DIR / "qms_exec.ps1", QMSQUERY_DIR.parent / "qms_iqc_write_exec.ps1"):
        raw = ps1.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf"), f"Missing UTF-8 BOM: {ps1}"
        assert "$env:NUVO_QMS_ROOT" in raw[3:].decode("utf-8")


def test_standalone_script_and_package_import_safety():
    import os
    import subprocess

    from services.kustom_qms.qmsquery import qms_query as pkg_mod

    assert callable(pkg_mod.winps_env)
    assert callable(pkg_mod.run_sql)

    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, str(QMSQUERY_DIR / "qms_query.py"), "list"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=clean_env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert "iqc_records" in proc.stdout


def test_sys002_perm_parity_and_smb_probe(monkeypatch):
    # Legacy desktop QMS convention: 0 rows in sys002 (used by 27/28 NUVOSQL users)
    # stays readable for parity, while explicit rows with granted=0 still deny.
    monkeypatch.setattr(M, "fetch", lambda sql, max_rows=5: (["YXQ", "NAME", "yhxm", "ksmc", "QX"], [[1, "tester", "测试", "品管", 0]]))
    monkeypatch.setattr(M, "run_sql", lambda queries, max_rows=50: [{"ok": True, "rows": [[0]]}, {"ok": True, "rows": [[0]]}])
    who = M.check_perm("nuvo", "tester", {"menu": "R_312", "menu_name": "来料质量查询", "name": "iqc_records"})
    assert who["account"] == "tester"

    monkeypatch.setattr(M, "run_sql", lambda queries, max_rows=50: [{"ok": True, "rows": [[0]]}, {"ok": True, "rows": [[194]]}])
    with pytest.raises(M.Deny, match="没有开通"):
        M.check_perm("kustom", "tester", {"menu": "R_312", "menu_name": "来料质量查询", "name": "iqc_records"})

    # SMB share OSError must be distinguished from missing file
    real_stat = M.os.stat

    def _boom_stat(path, *args, **kwargs):
        if str(path).startswith("/fake/share"):
            raise OSError(53, "Network path was not found")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(M.os, "stat", _boom_stat)
    exists, err = M._probe_share_file("/fake/share/file.txt")
    assert exists is False
    assert err and "Network path" in err

    # Missing file on reachable dir reports (False, None)
    def _dir_ok_file_missing(path, *args, **kwargs):
        if str(path).startswith("/fake/share"):
            if str(path).endswith("file.txt"):
                raise FileNotFoundError(2, "No such file")
            return object()
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(M.os, "stat", _dir_ok_file_missing)
    exists2, err2 = M._probe_share_file("/fake/share/file.txt")
    assert exists2 is False
    assert err2 is None

    # qms_exec.ps1 removes plaintext Module1.bas sa password fallback & honors NUVO_QMS_RO_DB_CONFIG
    exec_ps1 = (QMSQUERY_DIR / "qms_exec.ps1").read_text(encoding="utf-8-sig")
    assert "Module1.bas" not in exec_ps1
    assert "Get-ConnPartsFromSource" not in exec_ps1
    assert "NUVO_QMS_RO_DB_CONFIG" in exec_ps1

    # qms-bridge.ps1 marks permrows -eq 0 as high-perm and uses ConvertTo-Json -Compress
    bridge_ps1 = (QMSQUERY_DIR.parent / "qms-bridge.ps1").read_text(encoding="utf-8-sig")
    assert "permrows -eq 0" in bridge_ps1
    assert "ConvertTo-Json -Compress" in bridge_ps1


def test_supplier_and_item_sql_strip_crlf():
    args = argparse.Namespace(
        kw="测试",
        supplier="立创",
        item="N1SQ",
        type=None,
        model=None,
        status=None,
        limit=20,
    )
    sup_sql = Q._supplier(args)
    item_sql = Q._item(args)
    for sql, col in ((sup_sql, "供应商编号"), (sup_sql, "供应商名称"), (item_sql, "供应商名称")):
        clean_expr = f"LTRIM(RTRIM(REPLACE(REPLACE(ISNULL({col}, N''), CHAR(13), N''), CHAR(10), N'')))"
        assert f"{clean_expr} AS {col}" in sql
        assert f"{clean_expr} LIKE" in sql
    assert "CHAR(13)" in sup_sql.split("ORDER BY", 1)[1]
    assert "CHAR(10)" in sup_sql.split("ORDER BY", 1)[1]


def test_goal_progress_strict_month_and_iqc_month_coalesce():
    g_args = argparse.Namespace(
        dept=None,
        line=None,
        status=None,
        kw=None,
        since=None,
        until=None,
        month=None,
        year=None,
        detail=False,
        limit=20,
    )
    g_sql = Q._goal_progress(g_args)
    assert "COLLATE Latin1_General_BIN LIKE N'[12][0-9][0-9][0-9]-0[1-9]'" in g_sql
    assert "COLLATE Latin1_General_BIN LIKE N'[12][0-9][0-9][0-9]-1[0-2]'" in g_sql
    assert "COLLATE Latin1_General_BIN NOT LIKE N'%[^0-9.-]%'" in g_sql

    m_args = argparse.Namespace(
        since=None, until=None, month=None, year=None, days=None,
        kw=None, supplier=None, model=None, item=None, status=None, type=None, limit=20,
    )
    m_sql = Q._iqc_month(m_args)
    assert "COALESCE(NULLIF(" in m_sql
    assert "送货日期" in m_sql
