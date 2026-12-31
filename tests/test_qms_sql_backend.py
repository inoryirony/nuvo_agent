"""Offline unit tests for adapters/qms/_qms_sql.py and the Python pytds backends.

Runs on macOS/Linux/Windows without network access, live SQL Server, or `python-tds`
installed, using fake DB-API connections and fake Windows DPAPI `ctypes` DLLs.
"""

from __future__ import annotations

import base64
import ctypes
import importlib.util
import json
import sys
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
QMSQUERY_DIR = REPO_ROOT / "services" / "kustom_qms" / "qmsquery"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from adapters.qms import (  # noqa: E402
    _qms_sql,
    qms_process_write as qpw,
    qms_tracking_write as qtw,
)


def _load_qms_query_module():
    if str(QMSQUERY_DIR) not in sys.path:
        sys.path.insert(0, str(QMSQUERY_DIR))
    spec = importlib.util.spec_from_file_location("qms_query_pytds_test", QMSQUERY_DIR / "qms_query.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["qms_query_pytds_test"] = mod
    spec.loader.exec_module(mod)
    return mod


QMOD = _load_qms_query_module()


class _FakeDeadlockError(Exception):
    def __init__(self, message: str = "Transaction was deadlocked on lock resources", msg_no: int = 1205) -> None:
        super().__init__(message)
        self.msg_no = msg_no


class _FakeCursor:
    def __init__(
        self,
        handler: Callable[[str, tuple[Any, ...] | None, _FakeCursor], list[Any] | None],
    ) -> None:
        self._handler = handler
        self.description: list[tuple[str]] | None = None
        self.rowcount: int = -1
        self._rows: list[Any] = []
        self._idx: int = 0
        self.closed: bool = False
        self.cancelled: bool = False
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        self.executed.append((sql, params))
        self.description = None
        self.rowcount = -1
        self._idx = 0
        res = self._handler(sql, params, self)
        self._rows = list(res) if res is not None else []

    def fetchone(self) -> Any:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self) -> list[Any]:
        rows = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rows

    def cancel(self) -> None:
        self.cancelled = True

    def close(self) -> None:
        self.closed = True


class _FakeConnection:
    def __init__(
        self,
        handler: Callable[[str, tuple[Any, ...] | None, _FakeCursor], list[Any] | None],
    ) -> None:
        self._handler = handler
        self.cursors: list[_FakeCursor] = []
        self.committed: int = 0
        self.rolled_back: int = 0
        self.closed: bool = False
        self.connect_kwargs: dict[str, Any] = {}

    def cursor(self) -> _FakeCursor:
        cur = _FakeCursor(self._handler)
        self.cursors.append(cur)
        return cur

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        self.closed = True

    @property
    def executed(self) -> list[tuple[str, tuple[Any, ...] | None]]:
        return [item for c in self.cursors for item in c.executed]


def _make_fake_dpapi(plaintext: str, *, ok: bool = True, empty_out: bool = False):
    raw_out = plaintext.encode("utf-16-le")
    out_buf = ctypes.create_string_buffer(raw_out, len(raw_out)) if raw_out else ctypes.create_string_buffer(1)
    state: dict[str, Any] = {"seen_in": b"", "flags": None, "freed": [], "out_buf": out_buf, "out_len": len(raw_out)}

    class _FakeCrypt32:
        def CryptUnprotectData(
            self,
            p_data_in: Any,
            ppsz_desc: Any,
            p_entropy: Any,
            pv_reserved: Any,
            p_prompt: Any,
            dw_flags: int,
            p_data_out: Any,
        ) -> int:
            blob_in = p_data_in._obj
            state["seen_in"] = ctypes.string_at(blob_in.pbData, int(blob_in.cbData))
            state["flags"] = dw_flags
            if not ok:
                return 0
            blob_out = p_data_out._obj
            if empty_out:
                blob_out.cbData = 0
                blob_out.pbData = None
                return 1
            blob_out.cbData = len(raw_out)
            blob_out.pbData = ctypes.cast(out_buf, ctypes.POINTER(ctypes.c_char))
            return 1

    class _FakeKernel32:
        def LocalFree(self, hmem: Any) -> int:
            state["freed"].append(hmem.value if hasattr(hmem, "value") else hmem)
            return 0

    return _FakeCrypt32(), _FakeKernel32(), state


def _sample_cfg(db: str = "NUVOSQL") -> _qms_sql.QmsDbConfig:
    return _qms_sql.QmsDbConfig(
        server="10.0.0.10",
        database=db,
        user="qms_user",
        password="super-secret-password",
        port=1433,
        source="test",
    )


def _sample_process_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {col: None for col in qpw._SQL_ALLOWED_SELECT_COLUMNS}
    row.update(
        {
            "过程ID": 1001,
            "生产日期": datetime(2026, 12, 10, 0, 0, 0),
            "年度": 2026,
            "月份": 12,
            "班组": "二工段装配一",
            "生产工段": "半成品",
            "失效类别": "电性能检验",
            "产品型号": "KD-900",
            "段落": "A段",
            "生产数": 100,
            "交检缺陷数": 5,
            "合格数": 95,
            "不合格数": 5,
            "总合格数": 95,
            "合格率": Decimal("95.00"),
            "总合格率": Decimal("95.00"),
            "失效率": Decimal("5.00"),
            "故障现象": "无输出",
            "检验员": "王芳",
            "清坏机": "非清坏机",
            "备注": "初始  ",
            "录入日期": datetime(2026, 12, 10, 9, 30, 45),
            "录入人": "张伟",
            "电性能": True,
            "修理记录": False,
            "贴片厂": 0,
            "原材料": 0,
            "基板人为": 0,
            "装配人为": 0,
            "其它原因": 0,
            "误判": 0,
            "电性能失效": 5,
            "电性能不良率": Decimal("5.00"),
            "电性能合格率": Decimal("95.00"),
        }
    )
    row.update(overrides)
    return row


def _sample_tracking_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {col: None for col in qtw._SQL_ALL_SELECT_COLUMNS}
    row.update(
        {
            "ID": 1315,
            "跟踪单号": "NG20260904",
            "供应商名称": "深圳博信源",
            "物料编码": "30101001",
            "物料名称": "三极管",
            "型号规格": "S8050",
            "开单部门": "采购部",
            "开单人": "叶贵桃",
            "跟踪日期": datetime(2026, 9, 4, 8, 15, 0),
            "备注": "原始备注  ",
        }
    )
    row.update(overrides)
    return row


# ------------------------------------------------------------------ DPAPI tests
def test_dpapi_unprotect_hex_roundtrip_and_localfree() -> None:
    fake_c32, fake_k32, state = _make_fake_dpapi("P@ssw0rd!中文")
    blob_hex = " 0100 ABcd \n ef01\t2345 "
    plain = _qms_sql.unprotect_dpapi_secure_string(blob_hex, crypt32=fake_c32, kernel32=fake_k32)
    assert plain == "P@ssw0rd!中文"
    assert state["seen_in"] == bytes.fromhex("0100abcdef012345")
    assert state["flags"] == 0x01
    assert len(state["freed"]) == 1 and state["freed"][0]
    assert bytes(state["out_buf"])[: state["out_len"]] == b"\x00" * state["out_len"]


def test_dpapi_unprotect_errors_and_no_secret_leak() -> None:
    fake_c32_ok, fake_k32_ok, _ = _make_fake_dpapi("secret")
    for bad in ("", "   ", "abc", "zz11"):
        with pytest.raises(ValueError):
            _qms_sql.unprotect_dpapi_secure_string(bad, crypt32=fake_c32_ok, kernel32=fake_k32_ok)

    fake_c32_fail, fake_k32_fail, state_fail = _make_fake_dpapi("do-not-leak-me", ok=False)
    with pytest.raises(RuntimeError, match="CryptUnprotectData failed") as exc_info:
        _qms_sql.unprotect_dpapi_secure_string("01020304", crypt32=fake_c32_fail, kernel32=fake_k32_fail)
    assert "do-not-leak-me" not in str(exc_info.value)
    assert state_fail["freed"] == []

    fake_c32_empty, fake_k32_empty, _ = _make_fake_dpapi("x", empty_out=True)
    with pytest.raises(RuntimeError, match="empty buffer"):
        _qms_sql.unprotect_dpapi_secure_string("0102", crypt32=fake_c32_empty, kernel32=fake_k32_empty)

    if _qms_sql.os.name != "nt":
        with pytest.raises(RuntimeError, match="requires Windows"):
            _qms_sql.unprotect_dpapi_secure_string("0102")


# ------------------------------------------------------------------ backend / config / tx
def test_resolve_sql_backend_modes_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_qms_sql, "is_pytds_available", lambda: False)
    assert _qms_sql.resolve_sql_backend(env={}, platform_name="nt") == "ps1"
    assert _qms_sql.resolve_sql_backend(env={"NUVO_QMS_SQL_BACKEND": "auto"}, platform_name="posix") == "ps1"
    assert _qms_sql.resolve_sql_backend(env={"NUVO_QMS_SQL_BACKEND": "ps1"}, platform_name="nt") == "ps1"
    with pytest.raises(RuntimeError, match="requires python-tds"):
        _qms_sql.resolve_sql_backend(env={"NUVO_QMS_SQL_BACKEND": "python"}, platform_name="nt")
    # Explicit connector allows python backend in offline unit tests
    assert (
        _qms_sql.resolve_sql_backend(
            env={"NUVO_QMS_SQL_BACKEND": "auto"},
            connector=lambda **_: None,
            platform_name="posix",
        )
        == "python"
    )
    assert (
        _qms_sql.resolve_sql_backend(
            env={"NUVO_QMS_SQL_BACKEND": "python"},
            connector=lambda **_: None,
            platform_name="posix",
        )
        == "python"
    )

    monkeypatch.setattr(_qms_sql, "is_pytds_available", lambda: True)
    assert _qms_sql.resolve_sql_backend(env={"NUVO_QMS_SQL_BACKEND": "auto"}, platform_name="nt") == "python"
    assert _qms_sql.resolve_sql_backend(env={"NUVO_QMS_SQL_BACKEND": "auto"}, platform_name="posix") == "ps1"
    assert _qms_sql.resolve_sql_backend(env={"NUVO_QMS_SQL_BACKEND": "python"}, platform_name="posix") == "python"
    assert _qms_sql.resolve_sql_backend(env={"NUVO_QMS_SQL_BACKEND": "ps1"}, platform_name="nt") == "ps1"

    with pytest.raises(ValueError, match="Invalid NUVO_QMS_SQL_BACKEND"):
        _qms_sql.resolve_sql_backend(env={"NUVO_QMS_SQL_BACKEND": "odbc"})


def test_resolve_sql_backend_auto_conn_str_and_integrated_auth(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_qms_sql, "is_pytds_available", lambda: True)
    missing_cfg = str(tmp_path / "missing-qms-db.json")
    # auto falls back to ps1 when no qms-db.json and NUVO_QMS_CONN_STR is set
    assert (
        _qms_sql.resolve_sql_backend(
            env={"NUVO_QMS_SQL_BACKEND": "auto", "NUVO_QMS_DB_CONFIG": missing_cfg, "NUVO_QMS_CONN_STR": "Server=x;"},
            platform_name="nt",
        )
        == "ps1"
    )
    # auto falls back to ps1 when no qms-db.json and SQL server has no user (integrated auth)
    assert (
        _qms_sql.resolve_sql_backend(
            env={"NUVO_QMS_SQL_BACKEND": "auto", "NUVO_QMS_DB_CONFIG": missing_cfg, "NUVO_QMS_SQL_SERVER": "10.0.0.8"},
            platform_name="nt",
        )
        == "ps1"
    )
    # auto stays on python when SQL user IS provided
    assert (
        _qms_sql.resolve_sql_backend(
            env={
                "NUVO_QMS_SQL_BACKEND": "auto",
                "NUVO_QMS_DB_CONFIG": missing_cfg,
                "NUVO_QMS_SQL_SERVER": "10.0.0.8",
                "NUVO_QMS_SQL_USER": "sa_writer",
            },
            platform_name="nt",
        )
        == "python"
    )
    # auto stays on python when qms-db.json exists even if NUVO_QMS_CONN_STR is set
    real_cfg = tmp_path / "qms-db.json"
    real_cfg.write_text("{}", encoding="utf-8")
    assert (
        _qms_sql.resolve_sql_backend(
            env={"NUVO_QMS_SQL_BACKEND": "auto", "NUVO_QMS_DB_CONFIG": str(real_cfg), "NUVO_QMS_CONN_STR": "Server=x;"},
            platform_name="nt",
        )
        == "python"
    )
    assert (
        _qms_sql.resolve_sql_backend(
            env={
                "NUVO_QMS_SQL_BACKEND": "auto",
                "NUVO_QMS_RO_DB_CONFIG": str(real_cfg),
                "NUVO_QMS_CONN_STR": "Server=x;",
            },
            platform_name="nt",
            prefer_readonly=True,
        )
        == "python"
    )
    # Forced python mode still chooses python and fails loudly in load_qms_db_config
    assert (
        _qms_sql.resolve_sql_backend(
            env={"NUVO_QMS_SQL_BACKEND": "python", "NUVO_QMS_DB_CONFIG": missing_cfg, "NUVO_QMS_SQL_SERVER": "10.0.0.8"},
            platform_name="nt",
        )
        == "python"
    )
    with pytest.raises(ValueError, match="NUVO_QMS_SQL_USER"):
        _qms_sql.load_qms_db_config(
            allow_env_fallback=True,
            env={"NUVO_QMS_SQL_SERVER": "10.0.0.8"},
        )
    with pytest.raises(ValueError, match="Neither qms-db.json"):
        _qms_sql.load_qms_db_config(
            allow_env_fallback=True,
            env={"NUVO_QMS_CONN_STR": "Server=x;"},
        )


def test_validate_readonly_sql_single_pass_lexer() -> None:
    # Bypass samples that break naive regex stripping
    bypass_samples = [
        "SELECT 1 -- '\n; DROP TABLE dbo.T -- '",
        "SELECT 1 /* ' */; DROP TABLE dbo.T -- '",
        "SELECT 1 /* outer /* inner */ still */ ; DROP TABLE dbo.T",
        "SELECT 1 /* outer /* inner */",
        "SELECT 1 /* unclosed comment",
        "SELECT 'unclosed string",
        "SELECT [unclosed ident",
        'SELECT "unclosed ident',
        "SELECT [a'b]; DROP TABLE dbo.T -- ']",
        'SELECT "a\'b"; DROP TABLE dbo.T -- "',
        "SELECT [a]]b]; DROP TABLE dbo.T",
        'SELECT "a""b"; DROP TABLE dbo.T',
        "SELECT 1; COMMIT",
        "SELECT 1; ROLLBACK",
        "SELECT 1 FROM OPENROWSET('SQLNCLI', 'x', 'SELECT 1')",
        "SELECT 1 FROM OPENDATASOURCE('SQLNCLI', 'x').db.dbo.T",
        "EXEC sp_executesql N'SELECT 1'",
        "EXECUTE dbo.xp_cmdshell 'whoami'",
        "SELECT 1 INTO #tmp FROM dbo.T",
        "SELECT 1 -- /*\n; DELETE FROM dbo.T /* */",
    ]
    for sql in bypass_samples:
        with pytest.raises(ValueError, match="read-only guard"):
            _qms_sql.validate_readonly_sql(sql)

    # Legitimate read-only queries must pass
    valid_samples = [
        "SELECT * FROM dbo.T WHERE model LIKE '%KD%'",
        "SELECT 1 -- it's a valid comment\nFROM dbo.T",
        "SELECT N'it''s;DROP' AS label FROM dbo.T",
        "SELECT [my]]col], \"my\"\"col\" FROM dbo.[过程失效]",
        "SELECT /* outer /* inner */ comment */ 1 AS v",
        "WITH cte AS (SELECT 1 AS a) SELECT a FROM cte;",
    ]
    for sql in valid_samples:
        _qms_sql.validate_readonly_sql(sql)


def test_parse_endpoint_and_load_qms_db_config(tmp_path: Path) -> None:
    assert _qms_sql.parse_sql_server_endpoint("10.0.0.5,14330") == ("10.0.0.5", 14330)
    assert _qms_sql.parse_sql_server_endpoint("tcp:sqlhost:1433") == ("sqlhost", 1433)
    assert _qms_sql.parse_sql_server_endpoint(r"ZLGL\SQLEXPRESS") == (r"ZLGL\SQLEXPRESS", None)
    with pytest.raises(ValueError):
        _qms_sql.parse_sql_server_endpoint("sqlhost,99999")

    fake_c32, fake_k32, _ = _make_fake_dpapi("dpapi-secret")
    ro_cfg = tmp_path / "qms-db-ro.json"
    ro_cfg.write_text(
        json.dumps(
            {
                "host": "zlgl.local,1434",
                "database": "KUSTOMSQL",
                "username": "ro_reader",
                "pwd_secure": "aabbccdd",
            }
        ),
        encoding="utf-8",
    )
    loaded_ro = _qms_sql.load_qms_db_config(
        prefer_readonly=True,
        use_config_database=True,
        allowed_databases=None,
        allow_env_fallback=False,
        env={"NUVO_QMS_RO_DB_CONFIG": str(ro_cfg)},
        crypt32=fake_c32,
        kernel32=fake_k32,
    )
    assert loaded_ro.server == "zlgl.local"
    assert loaded_ro.port == 1434
    assert loaded_ro.database == "KUSTOMSQL"
    assert loaded_ro.user == "ro_reader"
    assert loaded_ro.password == "dpapi-secret"
    assert "dpapi-secret" not in repr(loaded_ro)

    # Plaintext password without pwd_secure must be rejected
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text(json.dumps({"server": "s", "user": "u", "password": "plain"}), encoding="utf-8")
    with pytest.raises(ValueError, match="pwd_secure"):
        _qms_sql.load_qms_db_config(config_path=str(bad_cfg), crypt32=fake_c32, kernel32=fake_k32)

    # Disallowed DB refused by write config loader
    with pytest.raises(ValueError, match="disallowed database"):
        _qms_sql.load_qms_db_config(
            config_path=str(ro_cfg),
            use_config_database=True,
            allowed_databases=("NUVOSQL",),
            crypt32=fake_c32,
            kernel32=fake_k32,
        )

    # P1-1: allow_env_db_override=False keeps qms-db-ro.json database even when NUVO_QMS_SQL_DB is set
    ro_no_override = _qms_sql.load_qms_db_config(
        prefer_readonly=True,
        use_config_database=True,
        allowed_databases=None,
        allow_env_fallback=False,
        allow_env_db_override=False,
        env={"NUVO_QMS_RO_DB_CONFIG": str(ro_cfg), "NUVO_QMS_SQL_DB": "NUVOSQL"},
        crypt32=fake_c32,
        kernel32=fake_k32,
    )
    assert ro_no_override.database == "KUSTOMSQL"

    # Default allow_env_db_override=True preserves env override for write loaders
    ro_with_override = _qms_sql.load_qms_db_config(
        prefer_readonly=True,
        use_config_database=True,
        allowed_databases=None,
        allow_env_fallback=False,
        env={"NUVO_QMS_RO_DB_CONFIG": str(ro_cfg), "NUVO_QMS_SQL_DB": "NUVOSQL"},
        crypt32=fake_c32,
        kernel32=fake_k32,
    )
    assert ro_with_override.database == "NUVOSQL"

    # Env fallback for write adapters
    env_cfg = _qms_sql.load_qms_db_config(
        allow_env_fallback=True,
        env={
            "NUVO_QMS_SQL_SERVER": "10.0.0.8,1433",
            "NUVO_QMS_SQL_USER": "sa_writer",
            "NUVO_QMS_SQL_PASSWORD": "pw",
        },
    )
    assert env_cfg.database == "NUVOSQL"
    assert env_cfg.port == 1433


def test_connect_qms_sql_and_transaction_commit_rollback() -> None:
    captured: dict[str, Any] = {}
    conn_holder: list[_FakeConnection] = []

    def _connector(**kwargs: Any) -> _FakeConnection:
        captured.update(kwargs)
        conn = _FakeConnection(lambda sql, params, cur: [])
        conn_holder.append(conn)
        return conn

    conn = _qms_sql.connect_qms_sql(_sample_cfg(), readonly=True, timeout=45, login_timeout=8, app_name="test-app", connector=_connector)
    assert captured["server"] == "10.0.0.10"
    assert captured["port"] == 1433
    assert captured["autocommit"] is False
    assert captured["as_dict"] is True
    assert captured["timeout"] == 45
    assert captured["login_timeout"] == 8
    assert captured["use_mars"] is False
    assert captured["appname"] == "test-app"
    assert captured["readonly"] is True
    with _qms_sql.qms_transaction(conn):
        pass
    assert conn.committed == 1 and conn.rolled_back == 0 and conn.closed is True

    conn2 = _FakeConnection(lambda sql, params, cur: [])
    with pytest.raises(RuntimeError, match="boom"):
        with _qms_sql.qms_transaction(conn2):
            raise RuntimeError("boom")
    assert conn2.committed == 0 and conn2.rolled_back == 1 and conn2.closed is True


# ------------------------------------------------------------------ qms_query.py python backend
def test_qms_query_python_backend_readonly_guard_types_and_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUVO_QMS_SQL_BACKEND", "python")
    blob = b"\x01\x02\x03"
    conn_box: list[_FakeConnection] = []

    def _handler(sql: str, params: tuple[Any, ...] | None, cur: _FakeCursor) -> list[dict[str, Any]]:
        cur.description = [("id",), ("amt",), ("dt",), ("raw",), ("tag",)]
        return [
            {"id": 1, "amt": Decimal("12.50"), "dt": datetime(2026, 12, 1, 9, 5, 0), "raw": blob, "tag": "  ok  "},
            {"id": 2, "amt": Decimal("3.00"), "dt": None, "raw": None, "tag": "DROP TABLE"},
            {"id": 3, "amt": Decimal("1.00"), "dt": None, "raw": None, "tag": "extra"},
        ]

    def _connector(**kwargs: Any) -> _FakeConnection:
        conn = _FakeConnection(_handler)
        conn.connect_kwargs = kwargs
        conn_box.append(conn)
        return conn

    res = QMOD.run_sql(
        [
            ("ok_literal", "SELECT id, amt, dt, raw, tag FROM dbo.T -- comment\nWHERE code = 'SP_100;DROP'"),
            ("bad_multi", "SELECT 1; DELETE FROM dbo.T"),
            ("bad_exec", "EXEC xp_cmdshell 'whoami'"),
        ],
        max_rows=2,
        timeout=30,
        connector=_connector,
        db_config=_sample_cfg(),
    )
    assert len(res) == 3
    r0 = res[0]
    assert r0["ok"] is True
    assert r0["cols"] == ["id", "amt", "dt", "raw", "tag"]
    assert r0["n"] == 2
    assert r0["truncated"] is True
    assert r0["rows"][0] == [1, 12.5, "2026-12-01 09:05:00", base64.b64encode(blob).decode("ascii"), "  ok  "]
    assert r0["rows"][1][4] == "DROP TABLE"
    assert res[1]["ok"] is False and "read-only guard" in res[1]["error"]
    assert res[2]["ok"] is False and "read-only guard" in res[2]["error"]
    assert conn_box[0].connect_kwargs["as_dict"] is False
    assert conn_box[0].closed is True
    assert conn_box[0].cursors[0].cancelled is True

    # Missing pytds in "python" mode fails loudly without falling back to ps1
    monkeypatch.setattr(_qms_sql, "is_pytds_available", lambda: False)
    with pytest.raises(RuntimeError, match="requires python-tds"):
        QMOD.run_sql([("q", "SELECT 1")])


def test_qms_query_python_as_dict_false_duplicate_cols_and_ro_db_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_c32, fake_k32, _ = _make_fake_dpapi("ro-secret")
    ro_cfg = tmp_path / "qms-db-ro.json"
    ro_cfg.write_text(
        json.dumps({"server": "zlgl.local", "database": "KUSTOMSQL", "user": "ro", "pwd_secure": "aabb"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("NUVO_QMS_SQL_BACKEND", "python")
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(ro_cfg))
    monkeypatch.setenv("NUVO_QMS_SQL_DB", "NUVOSQL")
    orig_load = _qms_sql.load_qms_db_config

    def _patched_load(**kwargs: Any) -> _qms_sql.QmsDbConfig:
        kwargs.setdefault("crypt32", fake_c32)
        kwargs.setdefault("kernel32", fake_k32)
        return orig_load(**kwargs)

    monkeypatch.setattr(_qms_sql, "load_qms_db_config", _patched_load)
    seen_kwargs: list[dict[str, Any]] = []

    def _handler(sql: str, params: tuple[Any, ...] | None, cur: _FakeCursor) -> list[tuple[Any, ...]]:
        cur.description = [("ID",), ("ID",)]
        return [(1, 2)]

    def _connector(**kwargs: Any) -> _FakeConnection:
        seen_kwargs.append(dict(kwargs))
        conn = _FakeConnection(_handler)
        conn.connect_kwargs = kwargs
        return conn

    res = QMOD.run_sql([("dup", "SELECT a.ID, b.ID FROM dbo.A a JOIN dbo.B b ON 1=1")], connector=_connector)
    assert res[0]["ok"] is True
    assert res[0]["rows"] == [[1, 2]]
    assert seen_kwargs[0]["as_dict"] is False
    assert seen_kwargs[0]["database"] == "KUSTOMSQL"


def test_qms_query_python_cancel_failure_closes_conn_before_next_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NUVO_QMS_SQL_BACKEND", "python")
    conns: list[_FakeConnection] = []

    class _CancelFailCursor(_FakeCursor):
        def cancel(self) -> None:
            self.cancelled = True
            raise RuntimeError("cancel boom")

    def _handler(sql: str, params: tuple[Any, ...] | None, cur: _FakeCursor) -> list[tuple[Any, ...]]:
        cur.description = [("v",)]
        return [(1,), (2,)]

    def _connector(**kwargs: Any) -> _FakeConnection:
        conn = _FakeConnection(_handler)
        orig_cursor = conn.cursor

        def _make_cursor() -> _FakeCursor:
            if len(conns) == 1:
                cur = _CancelFailCursor(_handler)
                conn.cursors.append(cur)
                return cur
            return orig_cursor()

        conn.cursor = _make_cursor  # type: ignore[method-assign]
        conns.append(conn)
        return conn

    res = QMOD.run_sql(
        [("j1", "SELECT 1 AS v"), ("j2", "SELECT 2 AS v")],
        max_rows=1,
        connector=_connector,
        db_config=_sample_cfg(),
    )
    assert res[0]["ok"] is True and res[0]["truncated"] is True
    assert res[1]["ok"] is True and res[1]["rows"] == [[1]]
    assert len(conns) == 2
    assert conns[0].closed is True and len(conns[0].cursors) == 1
    assert conns[1].closed is True and len(conns[1].cursors) == 1


def test_invalid_backend_rejected_even_with_custom_ps1_script(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dummy_ps1 = tmp_path / "dummy.ps1"
    dummy_ps1.write_text("", encoding="utf-8")
    monkeypatch.setenv("NUVO_QMS_SQL_BACKEND", "odbc")
    monkeypatch.setenv("NUVO_QMS_PROCESS_EXEC_SCRIPT", str(dummy_ps1))
    monkeypatch.setenv("NUVO_QMS_EXEC_SCRIPT", str(dummy_ps1))

    with pytest.raises(ValueError, match="Invalid NUVO_QMS_SQL_BACKEND"):
        QMOD.run_sql([("q", "SELECT 1")], exec_script=str(dummy_ps1))
    with pytest.raises(ValueError, match="Invalid NUVO_QMS_SQL_BACKEND"):
        qpw.lookup_process_rows(limit=1)
    with pytest.raises(ValueError, match="Invalid NUVO_QMS_SQL_BACKEND"):
        qtw.lookup_tracking_rows("NG20260904")


def test_single_id_parsers_reject_bool_and_non_int_strings() -> None:
    cfg = _sample_cfg()
    for bad in (True, False, "abc", "12.3", "1_2", 1.5):
        bad_val: Any = bad
        with pytest.raises(qpw.AdapterError) as exc_lookup:
            qpw._invoke_sql_lookup_process(cfg, {"process_id": bad_val})
        assert exc_lookup.value.code == "INVALID_ARG"

        with pytest.raises(qpw.AdapterError) as exc_repair:
            qpw._invoke_sql_repair_process(cfg, {"process_id": bad_val, "updates": {"段落": "A"}}, "a.jsonl")
        assert exc_repair.value.code == "INVALID_ARG"

        with pytest.raises(qtw.AdapterError) as exc_trk_lookup:
            qtw._invoke_sql_lookup_tracking(cfg, "NG20260904", record_id=bad_val)
        assert exc_trk_lookup.value.code == "INVALID_ARG"

        with pytest.raises(qtw.AdapterError) as exc_trk_write:
            qtw._invoke_sql_write_tracking(
                cfg,
                {"tracking_no": "NG20260904", "record_id": bad_val, "updates": {"质管部": "庄海燕"}},
                commit=False,
                audit_path="a.jsonl",
            )
        assert exc_trk_write.value.code == "INVALID_ARG"


# ------------------------------------------------------------------ qms_process_write.py python backend
def test_qms_process_python_lookup_create_repair_batch_and_deadlock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    audit_path = tmp_path / "proc-audit.jsonl"
    monkeypatch.setenv("NUVO_QMS_SQL_BACKEND", "python")
    monkeypatch.setenv("NUVO_QMS_PROCESS_AUDIT_LOG", str(audit_path))

    store: dict[int, dict[str, Any]] = {
        1001: _sample_process_row(过程ID=1001, 段落="A段"),
        1002: _sample_process_row(过程ID=1002, 段落="B段"),
    }
    attempts = {"create": 0}
    connections: list[_FakeConnection] = []

    def _handler(sql: str, params: tuple[Any, ...] | None, cur: _FakeCursor) -> list[dict[str, Any]]:
        if sql.startswith("SET TRANSACTION ISOLATION LEVEL"):
            return []
        if "SELECT ISNULL(MAX([过程ID]), 0) + 1" in sql:
            attempts["create"] += 1
            if attempts["create"] == 1:
                raise _FakeDeadlockError()
            return [{"next_id": max(store.keys()) + 1}]
        if sql.startswith("INSERT INTO dbo.[过程失效]"):
            assert params is not None
            cols_part = sql[sql.index("(") + 1 : sql.index(")")]
            cols = [c.strip().strip("[]") for c in cols_part.split(",")]
            new_row: dict[str, Any] = {col: None for col in qpw._SQL_ALLOWED_SELECT_COLUMNS}
            for col, val in zip(cols, params, strict=True):
                new_row[col] = val
            store[int(new_row["过程ID"])] = new_row
            cur.rowcount = 1
            return []
        if sql.startswith("UPDATE dbo.[过程失效] SET "):
            assert params is not None
            set_part = sql[sql.index("SET ") + 4 : sql.index(" WHERE ")]
            cols = [seg.split("=")[0].strip().strip("[]") for seg in set_part.split(",")]
            pid = int(params[-1])
            row = store[pid]
            for col, val in zip(cols, params[:-1], strict=True):
                row[col] = val
            cur.rowcount = 1
            return []
        if "WHERE [过程ID] = %s" in sql:
            assert params is not None
            pid = int(params[0])
            cur.description = [(c,) for c in qpw._SQL_ALLOWED_SELECT_COLUMNS]
            return [dict(store[pid])] if pid in store else []
        if "FROM dbo.[过程失效] WHERE" in sql:
            cur.description = [(c,) for c in qpw._SQL_ALLOWED_SELECT_COLUMNS]
            if "[过程ID] IN (" in sql and params:
                want = {int(x) for x in params}
                return [dict(store[k]) for k in sorted(store.keys(), reverse=True) if k in want]
            return [dict(store[k]) for k in sorted(store.keys(), reverse=True)]
        raise AssertionError(f"Unexpected SQL: {sql}")

    def _connector(**kwargs: Any) -> _FakeConnection:
        snapshot = {k: dict(v) for k, v in store.items()}

        class _TxConn(_FakeConnection):
            def rollback(self) -> None:
                super().rollback()
                store.clear()
                store.update({k: dict(v) for k, v in snapshot.items()})

        conn = _TxConn(_handler)
        conn.connect_kwargs = kwargs
        connections.append(conn)
        return conn

    cfg = _sample_cfg()
    # Lookup & batch lookup
    rows = qpw.lookup_process_rows(
        date_from="2026-12-01",
        date_to="2026-12-31",
        line="二工段装配一",
        model="KD-900",
        unrepaired_only=True,
        limit=10,
        connector=_connector,
        db_config=cfg,
    )
    assert len(rows) == 2
    assert rows[0]["生产日期"] == "2026-12-10"
    assert rows[0]["录入日期"] == "2026-12-10 09:30:45"
    assert rows[0]["电性能"] == 1 and rows[0]["修理记录"] == 0
    assert rows[0]["备注"] == "初始"
    lookup_sql = connections[0].executed[0][0]
    assert "CHARINDEX(%s, [产品型号]) > 0" in lookup_sql

    batch_rows = qpw.lookup_process_rows_batch([1002, 1001], connector=_connector, db_config=cfg)
    assert {r["过程ID"] for r in batch_rows} == {1001, 1002}

    # Create dry-run rolls back and skips audit log
    create_row = qpw.normalize_create_row(
        {
            "production_date": "2026-12-12",
            "line": "二工段装配一",
            "category": "电性能检验",
            "model": "KD-901",
            "produced_qty": 50,
            "defect_qty": 2,
            "inspector": "王芳",
            "fault_phenomenon": "无输出",
        },
        operator="张伟",
    )
    dry_create = qpw.execute_process_create(
        rows=[create_row],
        operator="张伟",
        caller={"principal": "u:zw", "contact_id": "wx_zw"},
        note="预演录入测试",
        commit=False,
        connector=_connector,
        db_config=cfg,
    )
    assert dry_create["ok"] is True
    assert dry_create["mode"] == "dry_run"
    assert dry_create["committed"] is False
    assert dry_create["audit_log_written"] is False
    assert dry_create["audit_log"] == ""
    assert dry_create["process_ids"] == [1003]
    assert connections[-1].rolled_back == 1 and connections[-1].committed == 0
    assert 1003 not in store
    assert not audit_path.exists()

    # Reset deadlock attempt counter so commit exercises deadlock 1205 retry
    attempts["create"] = 0
    # Create commit retries after deadlock 1205 and writes audit log
    res_create = qpw.execute_process_create(
        rows=[create_row],
        operator="张伟",
        caller={"principal": "u:zw", "contact_id": "wx_zw"},
        note="确认录入测试",
        commit=True,
        connector=_connector,
        db_config=cfg,
    )
    assert res_create["ok"] is True
    assert res_create["process_ids"] == [1003]
    assert res_create["deadlock_retries"] == 1
    assert res_create["audit_log_written"] is True
    assert audit_path.is_file()
    audit_lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert audit_lines[-1]["action"] == "qms_process_create"

    # Single repair snapshot mismatch aborts & rolls back
    with pytest.raises(qpw.AdapterError) as exc_mm:
        qpw.execute_process_repair(
            process_id=1001,
            updates={"段落": "C段"},
            expected_before={"段落": "STALE"},
            operator="张伟",
            caller={"principal": "u:zw", "contact_id": "wx_zw"},
            note="确认修改",
            commit=True,
            connector=_connector,
            db_config=cfg,
        )
    assert exc_mm.value.code == "PREVIEW_MISMATCH"
    assert store[1001]["段落"] == "A段"

    # Batch repair locks in ascending ID order and commits
    res_batch = qpw.execute_process_repair_batch(
        process_ids=[1002, 1001],
        updates={"段落": "Z段"},
        expected_before_by_id={"1001": {"段落": "A段"}, "1002": {"段落": "B段"}},
        operator="张伟",
        caller={"principal": "u:zw", "contact_id": "wx_zw"},
        note="批量补填段落",
        commit=True,
        connector=_connector,
        db_config=cfg,
    )
    assert res_batch["ok"] is True
    assert res_batch["process_ids"] == [1001, 1002]
    assert store[1001]["段落"] == "Z段" and store[1002]["段落"] == "Z段"

    # Verify ascending UPDLOCK lock order
    last_conn = connections[-1]
    lock_ids = [int(p[0]) for s, p in last_conn.executed if "UPDLOCK, HOLDLOCK" in s and p]
    assert lock_ids == [1001, 1002]

    # Disallowed column rejected
    with pytest.raises(qpw.AdapterError) as exc_col:
        qpw.execute_process_repair(
            process_id=1001,
            updates={"过程ID": 9999},
            expected_before={"段落": "Z段"},
            operator="张伟",
            caller={"principal": "u:zw", "contact_id": "wx_zw"},
            note="非法列测试",
            commit=True,
            connector=_connector,
            db_config=cfg,
        )
    assert exc_col.value.code == "COLUMN_NOT_ALLOWED"


# ------------------------------------------------------------------ qms_tracking_write.py python backend
def test_qms_tracking_python_lookup_overwrite_guards_schema_and_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    audit_path = tmp_path / "trk-audit.jsonl"
    monkeypatch.setenv("NUVO_QMS_SQL_BACKEND", "python")
    monkeypatch.setenv("NUVO_QMS_TRACKING_AUDIT_LOG", str(audit_path))

    store: dict[int, dict[str, Any]] = {
        1315: _sample_tracking_row(ID=1315, 质管部=""),
        1316: _sample_tracking_row(ID=1316, 质管部="庄海燕"),
    }
    state = {"attempts": 0, "max_len": 20}
    connections: list[_FakeConnection] = []

    def _handler(sql: str, params: tuple[Any, ...] | None, cur: _FakeCursor) -> list[dict[str, Any]]:
        if sql.startswith("SET TRANSACTION ISOLATION LEVEL"):
            return []
        if "FROM INFORMATION_SCHEMA.COLUMNS" in sql:
            return [
                {"COLUMN_NAME": "质管部", "DATA_TYPE": "nvarchar", "CHARACTER_MAXIMUM_LENGTH": state["max_len"]},
                {"COLUMN_NAME": "不良数", "DATA_TYPE": "smallint", "CHARACTER_MAXIMUM_LENGTH": None},
            ]
        if sql.startswith("UPDATE dbo.[试用跟踪记录] SET "):
            state["attempts"] += 1
            if state["attempts"] == 1:
                raise _FakeDeadlockError()
            assert params is not None
            set_part = sql[sql.index("SET ") + 4 : sql.index(" WHERE ")]
            cols = [seg.split("=")[0].strip().strip("[]") for seg in set_part.split(",")]
            rec_id = int(params[-2])
            track_no = str(params[-1])
            row = store[rec_id]
            assert row["跟踪单号"] == track_no
            for col, val in zip(cols, params[:-2], strict=True):
                row[col] = val
            cur.rowcount = 1
            return []
        if "WHERE [ID] = %s AND [跟踪单号] = %s" in sql:
            assert params is not None
            rec_id, track_no = int(params[0]), str(params[1])
            cur.description = [(c,) for c in qtw._SQL_ALL_SELECT_COLUMNS]
            row = store.get(rec_id)
            return [dict(row)] if row and row["跟踪单号"] == track_no else []
        if "WHERE [跟踪单号] = %s" in sql:
            assert params is not None
            track_no = str(params[0])
            cur.description = [(c,) for c in qtw._SQL_ALL_SELECT_COLUMNS]
            rows = [dict(r) for r in store.values() if r["跟踪单号"] == track_no]
            if "AND [ID] = %s" in sql:
                rec_id = int(params[1])
                rows = [r for r in rows if r["ID"] == rec_id]
            return sorted(rows, key=lambda r: int(r["ID"]))
        raise AssertionError(f"Unexpected SQL: {sql}")

    def _connector(**kwargs: Any) -> _FakeConnection:
        snapshot = {k: dict(v) for k, v in store.items()}

        class _TxConn(_FakeConnection):
            def rollback(self) -> None:
                super().rollback()
                store.clear()
                store.update({k: dict(v) for k, v in snapshot.items()})

        conn = _TxConn(_handler)
        conn.connect_kwargs = kwargs
        connections.append(conn)
        return conn

    cfg = _sample_cfg()
    found = qtw.lookup_tracking_rows("NG20260904", connector=_connector, db_config=cfg)
    assert [r["ID"] for r in found] == [1315, 1316]
    assert found[0]["跟踪日期"] == "2026-09-04 08:15:00" if "跟踪日期" in found[0] else found[0]["bottom_half"]["跟踪日期"] == "2026-09-04 08:15:00"
    assert found[0]["备注"] == "原始备注"
    assert "质管部" in found[1]["filled_columns"]

    # Overwrite protection when allow_overwrite=False
    with pytest.raises(qtw.AdapterError) as exc_fill:
        qtw.execute_tracking_write(
            tracking_no="NG20260904",
            record_id=1316,
            mode="self_sign",
            oa_instance_id="",
            operator="庄海燕",
            caller={"principal": "u:zhy", "contact_id": "wx_zhy"},
            note="尝试覆盖测试",
            allow_overwrite=False,
            sections=[{"section": "qa_verify", "fields": {"质管部": "庄海燕"}}],
            updates={"质管部": "王建"},
            commit=False,
            connector=_connector,
            db_config=cfg,
        )
    assert exc_fill.value.code == "COLUMN_ALREADY_FILLED"

    # Overwrite conflict when allow_overwrite=True and snapshot mismatched
    with pytest.raises(qtw.AdapterError) as exc_ov:
        qtw.execute_tracking_write(
            tracking_no="NG20260904",
            record_id=1316,
            mode="self_sign",
            oa_instance_id="",
            operator="庄海燕",
            caller={"principal": "u:zhy", "contact_id": "wx_zhy"},
            note="覆盖快照不一致",
            allow_overwrite=True,
            overwrite_before={"质管部": "旧值不匹配"},
            sections=[{"section": "qa_verify", "fields": {"质管部": "王建"}}],
            updates={"质管部": "王建"},
            commit=True,
            connector=_connector,
            db_config=cfg,
        )
    assert exc_ov.value.code == "OVERWRITE_CONFLICT"

    # Dry-run always rolls back (never commits or writes audit log)
    dry = qtw.execute_tracking_write(
        tracking_no="NG20260904",
        record_id=1315,
        mode="self_sign",
        oa_instance_id="",
        operator="庄海燕",
        caller={"principal": "u:zhy", "contact_id": "wx_zhy"},
        note="预演测试",
        allow_overwrite=False,
        sections=[{"section": "qa_verify", "fields": {"质管部": "庄海燕"}}],
        updates={"质管部": "庄海燕", "不良数": 2},
        commit=False,
        connector=_connector,
        db_config=cfg,
    )
    assert dry["ok"] is True and dry["mode"] == "dry_run" and dry["committed"] is False
    assert dry["deadlock_retries"] == 1
    assert connections[-1].rolled_back == 1 and connections[-1].committed == 0
    assert not audit_path.exists()

    # Commit succeeds & writes audit log
    state["attempts"] = 2  # skip deadlock on commit attempt
    res = qtw.execute_tracking_write(
        tracking_no="NG20260904",
        record_id=1315,
        mode="self_sign",
        oa_instance_id="",
        operator="庄海燕",
        caller={"principal": "u:zhy", "contact_id": "wx_zhy"},
        note="正式落库测试",
        allow_overwrite=False,
        sections=[{"section": "qa_verify", "fields": {"质管部": "庄海燕"}}],
        updates={"质管部": "庄海燕", "不良数": 2},
        commit=True,
        connector=_connector,
        db_config=cfg,
    )
    assert res["ok"] is True and res["committed"] is True and res["audit_log_written"] is True
    assert store[1315]["质管部"] == "庄海燕" and store[1315]["不良数"] == 2
    assert audit_path.is_file()

    # VALUE_TOO_LONG from INFORMATION_SCHEMA.COLUMNS
    state["max_len"] = 2
    with pytest.raises(qtw.AdapterError) as exc_len:
        qtw.execute_tracking_write(
            tracking_no="NG20260904",
            record_id=1315,
            mode="self_sign",
            oa_instance_id="",
            operator="庄海燕",
            caller={"principal": "u:zhy", "contact_id": "wx_zhy"},
            note="超长测试",
            allow_overwrite=True,
            overwrite_before={"质管部": "庄海燕"},
            sections=[{"section": "qa_verify", "fields": {"质管部": "超过两个字"}}],
            updates={"质管部": "超过两个字"},
            commit=False,
            connector=_connector,
            db_config=cfg,
        )
    assert exc_len.value.code == "QMS_SQL_ERROR" and "VALUE_TOO_LONG" in exc_len.value.message

    # Disallowed header column refused
    with pytest.raises(qtw.AdapterError) as exc_hdr:
        qtw.execute_tracking_write(
            tracking_no="NG20260904",
            record_id=1315,
            mode="self_sign",
            oa_instance_id="",
            operator="庄海燕",
            caller={"principal": "u:zhy", "contact_id": "wx_zhy"},
            note="禁止改表头",
            allow_overwrite=False,
            sections=[],
            updates={"物料编码": "HACK"},
            commit=False,
            connector=_connector,
            db_config=cfg,
        )
    assert exc_hdr.value.code == "COLUMN_NOT_ALLOWED"


# ------------------------------------------------------------------ env / winps / backend logging / acceptance regressions
def test_qms_adapters_build_child_env_prepends_repo_root_and_forwards_backend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import os

    from adapters.qms import qms_iqc_adapter, qms_query_adapter

    caller = {"channel": "dws", "chat_type": "dm", "conversation_id": "c1", "contact_id": "u1", "principal": "dws:u1"}
    existing_other = str(tmp_path / "other_pkg")
    existing_extra = str(tmp_path / "extra_pkg")
    repo_root = str(REPO_ROOT)

    # POSIX: repo root prepended, duplicate dropped, existing entries preserved in order
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.delenv("pythonpath", raising=False)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([existing_other, repo_root, existing_extra, existing_other]))
    monkeypatch.setenv("NUVO_QMS_SQL_BACKEND", "python")

    q_env = qms_query_adapter._build_child_env(caller, tmp_path / "exports")
    i_env = qms_iqc_adapter._build_child_env(caller, tmp_path / "pilot.json")
    for env in (q_env, i_env):
        assert env["NUVO_QMS_SQL_BACKEND"] == "python"
        assert env["PYTHONPATH"].split(os.pathsep) == [repo_root, existing_other, existing_extra]
        assert [k for k in env if k.lower() == "pythonpath"] == ["PYTHONPATH"]

    # Windows: case-insensitive dedup against mixed-case repo root and case-variant env key
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("pythonpath", os.pathsep.join([repo_root.upper(), existing_other]))
    q_env_nt = qms_query_adapter._build_child_env(caller, tmp_path / "exports")
    i_env_nt = qms_iqc_adapter._build_child_env(caller, tmp_path / "pilot.json")
    for env in (q_env_nt, i_env_nt):
        assert env["PYTHONPATH"].split(os.pathsep) == [repo_root, existing_other]
        assert [k for k in env if k.lower() == "pythonpath"] == ["PYTHONPATH"]


def test_qms_query_winps_env_pins_ps51_and_clears_case_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    expected = r"C:\Windows\system32\WindowsPowerShell\v1.0\Modules"
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.delenv("PSModulePath", raising=False)
    monkeypatch.setenv("PSMODULEPATH", r"C:\Program Files\PowerShell\7\Modules;C:\custom\mod")
    monkeypatch.setenv("psmodulepath", r"D:\pwsh7\modules")

    env = QMOD.winps_env()
    assert env["PSModulePath"] == expected
    assert [k for k in env if k.lower() == "psmodulepath"] == ["PSModulePath"]
    assert "PowerShell\\7" not in env["PSModulePath"]


def test_qms_query_records_backend_in_results_and_fetch_rec(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import types

    # Python backend result dict (both ok and error) + fetch(rec=...)
    def _handler(sql: str, params: tuple[Any, ...] | None, cur: _FakeCursor) -> list[tuple[Any, ...]]:
        cur.description = [("v",)]
        return [(42,)]

    monkeypatch.setenv("NUVO_QMS_SQL_BACKEND", "python")
    py_results = QMOD.run_sql(
        [("ok", "SELECT 42 AS v"), ("bad", "DELETE FROM dbo.T")],
        connector=lambda **_: _FakeConnection(_handler),
        db_config=_sample_cfg(),
    )
    assert py_results[0]["backend"] == "python" and py_results[0]["ok"] is True
    assert py_results[1]["backend"] == "python" and py_results[1]["ok"] is False

    rec_py: dict[str, Any] = {}
    with monkeypatch.context() as mp:
        mp.setattr(
            QMOD,
            "run_sql",
            lambda jobs, max_rows=201, timeout=90: [{"id": "q", "ok": True, "cols": ["v"], "rows": [[1]], "ms": 7, "backend": "python"}],
        )
        cols, rows = QMOD.fetch("SELECT 1", 10, rec=rec_py)
    assert (cols, rows) == (["v"], [[1]])
    assert rec_py["backend"] == "python"
    assert rec_py["ms"] == 7

    # PS1 backend result dict + fetch(rec=...)
    def _fake_ps_run(cmd: list[str], **kwargs: Any) -> Any:
        out_path = cmd[cmd.index("-Out") + 1]
        Path(out_path).write_text(
            json.dumps({"id": "q1", "ok": True, "cols": ["a"], "rows": [[1]], "ms": 11}),
            encoding="utf-8",
        )
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setenv("NUVO_QMS_SQL_BACKEND", "ps1")
    monkeypatch.setattr(QMOD.subprocess, "run", _fake_ps_run)
    ps_results = QMOD.run_sql([("q1", "SELECT 1")], exec_script=str(tmp_path / "custom.ps1"))
    assert ps_results == [{"id": "q1", "ok": True, "cols": ["a"], "rows": [[1]], "ms": 11, "backend": "ps1"}]

    rec_ps: dict[str, Any] = {}
    QMOD.fetch("SELECT 1", 10, rec=rec_ps)
    assert rec_ps["backend"] == "ps1"
    assert rec_ps["ms"] == 11


def test_qms_query_tpl_show_records_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse

    monkeypatch.setattr(
        QMOD,
        "run_sql",
        lambda jobs, max_rows=500, timeout=60: [
            {"id": "dic", "ok": True, "rows": [["电阻", "电子", "W01"]], "backend": "python"},
            {"id": "cnt", "ok": True, "rows": [["电阻", 10]], "backend": "python"},
        ],
    )
    monkeypatch.setattr(QMOD, "_tpl_index", dict)
    rec: dict[str, Any] = {}
    args = argparse.Namespace(kw="电阻", item=None, out=None)
    who = {"account": "tester"}
    txt = QMOD.tpl_show(args, who, rec)
    assert "电阻" in txt
    assert rec["backend"] == "python"
    assert "电阻" in QMOD.tpl_show(args, who, None)


def test_qms_iqc_write_readonly_sql_defaults_to_none_and_honors_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from services.kustom_qms import qms_iqc_write as qiw

    seen: list[Any] = []

    def _fake_run_sql(jobs: Any, max_rows: int = 50, timeout: int = 20, exec_script: Any = None) -> list[dict[str, Any]]:
        seen.append(exec_script)
        return [{"id": "q1", "ok": True, "cols": ["x"], "rows": [[1]], "backend": "python"}]

    monkeypatch.setattr(qiw._qms_query, "run_sql", _fake_run_sql)
    assert qiw.run_qms_readonly_sql("SELECT 1") == [{"x": 1}]
    assert seen[-1] is None

    custom_ps1 = tmp_path / "custom_qms_exec.ps1"
    monkeypatch.setattr(qiw, "QMS_EXEC_PS1", custom_ps1)
    assert qiw.run_qms_readonly_sql("SELECT 1") == [{"x": 1}]
    assert seen[-1] == custom_ps1


def test_sandbox_acceptance_resolve_pulsar_python(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import os

    from scripts.ops import sandbox_acceptance as sa

    repo = tmp_path / "pulsar"
    repo.mkdir()

    # Fallback when neither venv interpreter exists
    monkeypatch.setattr(os, "name", "posix")
    assert sa._resolve_pulsar_python(repo) == sys.executable
    monkeypatch.setattr(os, "name", "nt")
    assert sa._resolve_pulsar_python(repo) == sys.executable

    posix_py = repo / ".venv" / "bin" / "python"
    posix_py.parent.mkdir(parents=True)
    posix_py.write_text("", encoding="utf-8")
    # Only bin/python exists: nt must NOT pick it and falls back to sys.executable
    monkeypatch.setattr(os, "name", "posix")
    assert sa._resolve_pulsar_python(repo) == str(posix_py)
    monkeypatch.setattr(os, "name", "nt")
    assert sa._resolve_pulsar_python(repo) == sys.executable

    win_py = repo / ".venv" / "Scripts" / "python.exe"
    win_py.parent.mkdir(parents=True)
    win_py.write_text("", encoding="utf-8")

    # Both interpreters present: select strictly by os.name
    monkeypatch.setattr(os, "name", "posix")
    assert sa._resolve_pulsar_python(repo) == str(posix_py)
    monkeypatch.setattr(os, "name", "nt")
    assert sa._resolve_pulsar_python(repo) == str(win_py)

    # Only Scripts/python.exe exists: posix must NOT pick it and falls back to sys.executable
    posix_py.unlink()
    monkeypatch.setattr(os, "name", "posix")
    assert sa._resolve_pulsar_python(repo) == sys.executable
    monkeypatch.setattr(os, "name", "nt")
    assert sa._resolve_pulsar_python(repo) == str(win_py)
