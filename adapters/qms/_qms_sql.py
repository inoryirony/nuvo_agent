#!/usr/bin/env python3
"""Shared Python TDS (`python-tds` / `pytds`) SQL Server helper for NuVo QMS adapters.

Mirrors the security, config-resolution, DPAPI decryption, deadlock-retry,
read-only guard, and audit-logging semantics of:
  - adapters/qms/_qms_exec_common.ps1
  - services/kustom_qms/qmsquery/qms_exec.ps1
  - adapters/qms/qms_process_exec.ps1
  - adapters/qms/qms_tracking_exec.ps1

Backend switch:
  `NUVO_QMS_SQL_BACKEND`:
    - "auto" (default): use Python `pytds` when importable AND (running on Windows
      OR an explicit test `connector` is supplied); otherwise transparently fall
      back to the legacy `.ps1` executor.
    - "python": require Python `pytds` (fail loudly if missing; never fall back).
    - "ps1": always use the legacy `.ps1` executor.

Security invariants:
  - Zero plaintext password fallback in JSON DB configs (`pwd_secure` DPAPI blob required).
  - Pure-stdlib `ctypes` DPAPI decryption (`crypt32.dll!CryptUnprotectData` + `LocalFree`).
  - Redacted `__repr__` on `QmsDbConfig` so credentials never leak into logs/errors.
  - Read-only SQL guard strips string literals and comments before checking statements.
"""

from __future__ import annotations

import base64
import ctypes
import importlib
import json
import os
import re
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

DEFAULT_QMS_ROOT = r"D:\work\kustom-qms"
DEFAULT_QMS_DB_CONFIG = r"D:\work\kustom-qms\qms-db.json"
DEFAULT_AUDIT_ROOT = r"D:\work\kustom-qms\qmsquery\_logs"
VALID_BACKENDS: frozenset[str] = frozenset({"auto", "python", "ps1"})

_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_HEX_WS_RE = re.compile(r"\s+")
_RO_START_RE = re.compile(r"^\s*(?:SELECT|WITH)\b", re.IGNORECASE)
_RO_MULTI_STMT_RE = re.compile(r";\s*\S")
_RO_FORBIDDEN_KW_RE = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|MERGE|CREATE|GRANT|REVOKE|DENY|"
    r"EXEC|EXECUTE|INTO|OPENROWSET|OPENQUERY|OPENDATASOURCE|SHUTDOWN|BACKUP|RESTORE|"
    r"DBCC|KILL|WRITETEXT|UPDATETEXT|BULK|RECONFIGURE|WAITFOR|DISABLE|ENABLE|"
    r"SETUSER|REVERT|CHECKPOINT|COMMIT|ROLLBACK|PWD|xp_\w+|sp_\w+)\b",
    re.IGNORECASE,
)


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


@dataclass(frozen=True)
class QmsDbConfig:
    server: str
    database: str
    user: str
    password: str = field(repr=False)
    port: int | None = None
    source: str = ""

    def __repr__(self) -> str:
        return (
            f"QmsDbConfig(server={self.server!r}, port={self.port!r}, "
            f"database={self.database!r}, user={self.user!r}, password='***', "
            f"source={self.source!r})"
        )


def is_pytds_available() -> bool:
    """Return True if `pytds` (python-tds) can be imported in this environment."""
    try:
        mod = importlib.import_module("pytds")
    except ImportError:
        return False
    return mod is not None


def _has_qms_db_json(
    env: Mapping[str, str],
    *,
    prefer_readonly: bool = False,
    default_path: str = DEFAULT_QMS_DB_CONFIG,
) -> bool:
    if prefer_readonly:
        ro = (env.get("NUVO_QMS_RO_DB_CONFIG") or "").strip()
        if ro:
            return os.path.isfile(ro)
    rw = (env.get("NUVO_QMS_DB_CONFIG") or "").strip()
    if rw:
        return os.path.isfile(rw)
    root = (env.get("NUVO_QMS_ROOT") or "").strip()
    if root:
        return os.path.isfile(os.path.join(root, "qms-db.json"))
    return os.path.isfile(default_path)


def resolve_sql_backend(
    *,
    env: Mapping[str, str] | None = None,
    connector: Callable[..., Any] | None = None,
    platform_name: str | None = None,
    prefer_readonly: bool = False,
) -> str:
    """Resolve effective QMS SQL backend ('python' or 'ps1') from NUVO_QMS_SQL_BACKEND."""
    e = os.environ if env is None else env
    raw = str(e.get("NUVO_QMS_SQL_BACKEND") or "auto").strip().lower()
    if not raw:
        raw = "auto"
    if raw not in VALID_BACKENDS:
        raise ValueError(
            f"Invalid NUVO_QMS_SQL_BACKEND={raw!r}; expected one of 'auto', 'python', 'ps1'."
        )
    if raw == "ps1":
        return "ps1"
    if raw == "python":
        if connector is None and not is_pytds_available():
            raise RuntimeError(
                "NUVO_QMS_SQL_BACKEND=python requires python-tds (pytds) to be installed "
                "(run: uv sync --extra qms)."
            )
        return "python"
    # raw == "auto"
    if connector is not None:
        return "python"
    os_name = os.name if platform_name is None else platform_name
    if os_name == "nt" and is_pytds_available():
        if not _has_qms_db_json(e, prefer_readonly=prefer_readonly):
            conn_str = (e.get("NUVO_QMS_CONN_STR") or "").strip()
            sql_server = (e.get("NUVO_QMS_SQL_SERVER") or "").strip()
            sql_user = (e.get("NUVO_QMS_SQL_USER") or "").strip()
            if conn_str or (sql_server and not sql_user):
                return "ps1"
        return "python"
    return "ps1"


def _load_win32_dpapi_dlls() -> tuple[Any, Any]:
    if os.name != "nt":
        raise RuntimeError(
            "Windows DPAPI decryption requires Windows (crypt32.dll / kernel32.dll)."
        )
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        raise RuntimeError("ctypes.WinDLL is unavailable in this Python runtime.")
    crypt32 = win_dll("crypt32", use_last_error=True)
    kernel32 = win_dll("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def unprotect_dpapi_secure_string(
    encrypted_hex: str,
    *,
    crypt32: Any = None,
    kernel32: Any = None,
) -> str:
    """Decrypt a PowerShell `ConvertFrom-SecureString` DPAPI hex blob to plaintext.

    Accepts case-insensitive hex with optional whitespace. Releases output memory
    via `kernel32.LocalFree` in a `finally` block. Zero plaintext is included in
    any exception message.
    """
    if not isinstance(encrypted_hex, str):
        raise ValueError("DPAPI pwd_secure must be a hex string.")
    cleaned = _HEX_WS_RE.sub("", encrypted_hex)
    if not cleaned:
        raise ValueError("DPAPI pwd_secure is empty.")
    if len(cleaned) % 2 != 0:
        raise ValueError("DPAPI pwd_secure hex length must be even.")
    try:
        raw_in = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError("DPAPI pwd_secure is not valid hexadecimal data.") from exc

    if crypt32 is None or kernel32 is None:
        real_c32, real_k32 = _load_win32_dpapi_dlls()
        crypt32 = real_c32 if crypt32 is None else crypt32
        kernel32 = real_k32 if kernel32 is None else kernel32

    in_buf = ctypes.create_string_buffer(raw_in, len(raw_in))
    blob_in = _DATA_BLOB(len(raw_in), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        err_code = ctypes.get_last_error() if os.name == "nt" else 0
        raise RuntimeError(f"DPAPI CryptUnprotectData failed (Windows error {err_code}).")

    try:
        if not blob_out.pbData or blob_out.cbData == 0:
            raise RuntimeError("DPAPI CryptUnprotectData returned an empty buffer.")
        raw_out = ctypes.string_at(blob_out.pbData, int(blob_out.cbData))
    finally:
        if blob_out.pbData:
            if int(blob_out.cbData) > 0:
                ctypes.memset(blob_out.pbData, 0, int(blob_out.cbData))
            kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))

    try:
        return raw_out.decode("utf-16-le")
    except UnicodeDecodeError as exc:
        raise ValueError("DPAPI decrypted bytes are not valid UTF-16LE text.") from exc


def parse_sql_server_endpoint(
    raw_server: str,
    *,
    default_port: int | None = None,
) -> tuple[str, int | None]:
    """Parse SQL Server `host`, `host,port`, `host:port`, `tcp:host,port`, or `host\\instance`."""
    text = str(raw_server or "").strip()
    if text.lower().startswith("tcp:"):
        text = text[4:].strip()
    if not text:
        raise ValueError("QMS DB server/host cannot be empty.")

    host = text
    port = default_port
    if "," in text:
        host_part, port_part = text.rsplit(",", 1)
        host = host_part.strip()
        if port_part.strip():
            try:
                port = int(port_part.strip())
            except ValueError as exc:
                raise ValueError(f"Invalid SQL Server port in server spec: {raw_server!r}") from exc
    elif text.count(":") == 1 and not text.startswith("["):
        host_part, port_part = text.split(":", 1)
        if port_part.strip().isdigit():
            host = host_part.strip()
            port = int(port_part.strip())
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if not host:
        raise ValueError(f"Invalid SQL Server host in server spec: {raw_server!r}")
    if port is not None and (port < 1 or port > 65535):
        raise ValueError(f"SQL Server port out of range (1..65535): {port}")
    return host, port


def resolve_qms_db_config_path(
    *,
    explicit_path: str = "",
    prefer_readonly: bool = False,
    default_path: str = DEFAULT_QMS_DB_CONFIG,
    env: Mapping[str, str] | None = None,
) -> str:
    """Match `_qms_exec_common.ps1` / `qms_exec.ps1` DB config path resolution."""
    e = os.environ if env is None else env
    if explicit_path and explicit_path.strip():
        return explicit_path.strip()
    if prefer_readonly:
        ro = (e.get("NUVO_QMS_RO_DB_CONFIG") or "").strip()
        if ro:
            return ro
    rw = (e.get("NUVO_QMS_DB_CONFIG") or "").strip()
    if rw:
        return rw
    root = (e.get("NUVO_QMS_ROOT") or "").strip()
    if root:
        return os.path.join(root, "qms-db.json")
    return default_path


def _pick_first_str(mapping: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        val = mapping.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _parse_optional_port(raw_port: Any) -> int | None:
    if raw_port is None or raw_port == "":
        return None
    if isinstance(raw_port, bool):
        raise ValueError("QMS DB config 'port' must be an integer, not bool.")
    try:
        port = int(str(raw_port).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid QMS DB config 'port': {raw_port!r}") from exc
    if port < 1 or port > 65535:
        raise ValueError(f"QMS DB config 'port' out of range (1..65535): {port}")
    return port


def _check_allowed_database(database: str, allowed_databases: Sequence[str] | None) -> None:
    if not allowed_databases:
        return
    if not any(database.lower() == adb.lower() for adb in allowed_databases):
        raise ValueError(
            f"Refusing to connect to disallowed database {database!r} "
            f"(allowed: {', '.join(allowed_databases)})"
        )


def load_qms_db_config(
    *,
    config_path: str = "",
    database_override: str = "",
    default_database: str = "NUVOSQL",
    use_config_database: bool = False,
    prefer_readonly: bool = False,
    allowed_databases: Sequence[str] | None = ("NUVOSQL",),
    allow_env_fallback: bool = True,
    allow_env_db_override: bool = True,
    default_config_path: str = DEFAULT_QMS_DB_CONFIG,
    env: Mapping[str, str] | None = None,
    crypt32: Any = None,
    kernel32: Any = None,
) -> QmsDbConfig:
    """Load QMS SQL Server connection config matching `.ps1` resolution & security rules.

    JSON config files strictly require DPAPI `pwd_secure` (zero plaintext password fallback).
    Write adapters may fall back to `NUVO_QMS_SQL_SERVER` / `NUVO_QMS_SQL_USER` /
    `NUVO_QMS_SQL_PASSWORD` when no JSON config is configured (`allow_env_fallback=True`).
    """
    e = os.environ if env is None else env
    has_explicit_or_env_cfg = bool(
        (config_path or "").strip()
        or (prefer_readonly and (e.get("NUVO_QMS_RO_DB_CONFIG") or "").strip())
        or (e.get("NUVO_QMS_DB_CONFIG") or "").strip()
    )
    resolved_cfg = resolve_qms_db_config_path(
        explicit_path=config_path,
        prefer_readonly=prefer_readonly,
        default_path=default_config_path,
        env=e,
    )
    use_json = has_explicit_or_env_cfg or not allow_env_fallback
    if not use_json and (e.get("NUVO_QMS_ROOT") or "").strip() and os.path.isfile(resolved_cfg):
        use_json = True

    if use_json:
        if not os.path.isfile(resolved_cfg):
            raise FileNotFoundError(
                f"QMS DB config not found: {resolved_cfg} "
                "(set NUVO_QMS_RO_DB_CONFIG, NUVO_QMS_DB_CONFIG, or NUVO_QMS_ROOT; "
                "plaintext fallback disabled)"
            )
        raw_text = Path(resolved_cfg).read_text(encoding="utf-8-sig")
        cfg = json.loads(raw_text)
        if not isinstance(cfg, dict):
            raise ValueError(f"QMS DB config must be a JSON object: {resolved_cfg}")

        raw_server = _pick_first_str(cfg, ("server", "host", "data_source"))
        user = _pick_first_str(cfg, ("user", "uid", "username"))
        if not raw_server or not user:
            raise ValueError(
                f"QMS DB config missing required 'server' or 'user': {resolved_cfg}"
            )
        pwd_secure = str(cfg.get("pwd_secure") or "").strip()
        if not pwd_secure:
            raise ValueError(
                f"QMS DB config missing DPAPI 'pwd_secure' field: {resolved_cfg} "
                "(plaintext passwords are not allowed)"
            )
        explicit_port = _parse_optional_port(cfg.get("port"))
        server, port = parse_sql_server_endpoint(raw_server, default_port=explicit_port)
        env_db = (e.get("NUVO_QMS_SQL_DB") or "").strip() if allow_env_db_override else ""
        cfg_db = str(cfg.get("database") or "").strip()
        database = (
            database_override.strip()
            or env_db
            or (cfg_db if use_config_database and cfg_db else "")
            or default_database.strip()
            or "NUVOSQL"
        )
        _check_allowed_database(database, allowed_databases)
        plain_pwd = unprotect_dpapi_secure_string(
            pwd_secure, crypt32=crypt32, kernel32=kernel32
        )
        return QmsDbConfig(
            server=server,
            database=database,
            user=user,
            password=plain_pwd,
            port=port,
            source=resolved_cfg,
        )

    raw_server = (e.get("NUVO_QMS_SQL_SERVER") or "").strip()
    if not raw_server:
        raise ValueError(
            "Neither qms-db.json (NUVO_QMS_DB_CONFIG / NUVO_QMS_ROOT) nor "
            "NUVO_QMS_SQL_SERVER is configured."
        )
    user = (e.get("NUVO_QMS_SQL_USER") or "").strip()
    if not user:
        raise ValueError(
            "Python pytds backend requires NUVO_QMS_SQL_USER (SQL authentication) "
            "or a DPAPI qms-db.json config; integrated Windows auth is only supported by the .ps1 backend."
        )
    server, port = parse_sql_server_endpoint(raw_server)
    env_db = (e.get("NUVO_QMS_SQL_DB") or "").strip() if allow_env_db_override else ""
    database = database_override.strip() or env_db or default_database.strip() or "NUVOSQL"
    _check_allowed_database(database, allowed_databases)
    return QmsDbConfig(
        server=server,
        database=database,
        user=user,
        password=str(e.get("NUVO_QMS_SQL_PASSWORD") or ""),
        port=port,
        source="env:NUVO_QMS_SQL_SERVER",
    )


def _normalize_connect_cfg(cfg: QmsDbConfig | Mapping[str, Any]) -> QmsDbConfig:
    if isinstance(cfg, QmsDbConfig):
        return cfg
    raw_server = _pick_first_str(cfg, ("server", "host", "data_source"))
    user = _pick_first_str(cfg, ("user", "uid", "username"))
    database = _pick_first_str(cfg, ("database",)) or "NUVOSQL"
    if not raw_server or not user:
        raise ValueError("QMS DB config missing required 'server' or 'user'.")
    explicit_port = _parse_optional_port(cfg.get("port"))
    server, port = parse_sql_server_endpoint(raw_server, default_port=explicit_port)
    pwd = cfg.get("password")
    if pwd is None:
        pwd_sec = str(cfg.get("pwd_secure") or "").strip()
        if not pwd_sec:
            raise ValueError("QMS DB config missing 'password' or DPAPI 'pwd_secure'.")
        pwd = unprotect_dpapi_secure_string(pwd_sec)
    return QmsDbConfig(
        server=server,
        database=database,
        user=user,
        password=str(pwd),
        port=port,
        source=str(cfg.get("source") or "dict"),
    )


def connect_qms_sql(
    cfg: QmsDbConfig | Mapping[str, Any],
    *,
    readonly: bool = False,
    timeout: int = 120,
    login_timeout: int = 10,
    app_name: str = "nuvo-qms-exec",
    as_dict: bool = True,
    connector: Callable[..., Any] | None = None,
) -> Any:
    """Open a DB-API connection via `pytds.connect` (or injected test `connector`)."""
    norm = _normalize_connect_cfg(cfg)
    if connector is None:
        pytds = importlib.import_module("pytds")
        connect_fn = pytds.connect
    else:
        connect_fn = connector

    kwargs: dict[str, Any] = {
        "server": norm.server,
        "database": norm.database,
        "user": norm.user,
        "password": norm.password,
        "autocommit": False,
        "as_dict": bool(as_dict),
        "timeout": int(timeout),
        "login_timeout": int(login_timeout),
        "use_mars": False,
        "appname": app_name,
    }
    if norm.port is not None:
        kwargs["port"] = int(norm.port)
    if readonly:
        kwargs["readonly"] = True
    return connect_fn(**kwargs)


@contextmanager
def qms_transaction(conn: Any) -> Generator[Any, None, None]:
    """Commit on clean exit, rollback on error, always close connection."""
    try:
        yield conn
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


def is_sql_deadlock(exc: BaseException) -> bool:
    """Detect SQL Server error 1205 (deadlock victim) across exception chains."""
    cur: BaseException | None = exc
    seen: set[int] = set()
    depth = 0
    while cur is not None and id(cur) not in seen and depth < 10:
        seen.add(id(cur))
        for attr in ("msg_no", "number"):
            if getattr(cur, attr, None) == 1205:
                return True
        args = getattr(cur, "args", ())
        for arg in args:
            if arg == 1205:
                return True
            if isinstance(arg, str) and "1205" in arg and "deadlock" in arg.lower():
                return True
        nxt = cur.__cause__ or cur.__context__
        cur = nxt
        depth += 1
    return False


def _strip_sql_for_readonly_guard(sql: str) -> str:
    """Single-pass T-SQL lexer stripping comments, strings, and quoted identifiers.

    Fails closed (raises ValueError) on any unclosed block comment (tracking
    T-SQL nesting depth), string literal, bracket identifier, or double-quoted
    identifier.
    """
    n = len(sql)
    out: list[str] = []
    i = 0
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        # Line comment: -- ... until CR/LF (preserve line terminator)
        if ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] not in ("\r", "\n"):
                i += 1
            out.append(" ")
            continue
        # Block comment: /* ... */ with T-SQL nesting depth
        if ch == "/" and nxt == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                c = sql[i]
                c_next = sql[i + 1] if i + 1 < n else ""
                if c == "/" and c_next == "*":
                    depth += 1
                    i += 2
                elif c == "*" and c_next == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth != 0:
                raise ValueError("read-only guard: unclosed block comment")
            out.append(" ")
            continue
        # String literal: N'...' or '...' with '' escape
        if ch == "'" or (
            ch in ("N", "n")
            and nxt == "'"
            and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] in "_$#@"))
        ):
            i += 2 if ch in ("N", "n") else 1
            closed = False
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    i += 1
            if not closed:
                raise ValueError("read-only guard: unclosed string literal")
            out.append("''")
            continue
        # Bracket-quoted identifier: [...] with ]] escape
        if ch == "[":
            i += 1
            closed = False
            while i < n:
                if sql[i] == "]":
                    if i + 1 < n and sql[i + 1] == "]":
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    i += 1
            if not closed:
                raise ValueError("read-only guard: unclosed bracket identifier")
            out.append("[id]")
            continue
        # Double-quoted identifier: "..." with "" escape
        if ch == '"':
            i += 1
            closed = False
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    i += 1
            if not closed:
                raise ValueError("read-only guard: unclosed double-quoted identifier")
            out.append('"id"')
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def validate_readonly_sql(sql: str) -> None:
    """Enforce the single-SELECT/WITH read-only guard using single-pass lexing."""
    sql_check = _strip_sql_for_readonly_guard(str(sql))
    if (
        not _RO_START_RE.search(sql_check)
        or _RO_MULTI_STMT_RE.search(sql_check)
        or _RO_FORBIDDEN_KW_RE.search(sql_check)
    ):
        raise ValueError("read-only guard: only a single SELECT statement is allowed")


def serialize_sql_value(
    value: Any,
    *,
    col_name: str = "",
    date_fmt: str = "%Y-%m-%d %H:%M:%S",
    date_only_fmt: str | None = None,
    datetime_full_cols: frozenset[str] = frozenset(),
    strip_str: bool = False,
    bool_as_int: bool = False,
) -> Any:
    """Convert SQL Server Python DB-API values into JSON shapes matching `.ps1` output."""
    if value is None:
        return None
    if isinstance(value, bool):
        return (1 if value else 0) if bool_as_int else value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        if date_only_fmt and col_name not in datetime_full_cols:
            return value.strftime(date_only_fmt)
        return value.strftime(date_fmt)
    if isinstance(value, date):
        if date_only_fmt and col_name not in datetime_full_cols:
            return value.strftime(date_only_fmt)
        return datetime(value.year, value.month, value.day).strftime(date_fmt)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, str):
        return value.strip() if strip_str else value
    return value


def parse_decimal_param(value: Any, param_name: str = "") -> Decimal | None:
    """Parse and round a decimal parameter to 2 decimal places (SQL decimal(10, 2))."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid decimal value {value!r} for parameter {param_name}")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal value {value!r} for parameter {param_name}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite decimal value {value!r} for parameter {param_name}")
    return dec.quantize(Decimal("0.01"))


def parse_datetime_param(value: Any, param_name: str = "") -> datetime | None:
    """Parse a date/datetime string or object into a naive SQL Server datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = str(value).strip().replace(".", "-").replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"Invalid datetime value {value!r} for parameter {param_name}")


def cursor_columns(cursor: Any) -> list[str]:
    desc = getattr(cursor, "description", None)
    if not desc:
        return []
    return [str(col[0]) for col in desc]


def row_to_dict(row: Any, cols: Sequence[str]) -> dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    return {cols[i]: row[i] for i in range(min(len(cols), len(row)))}


def row_to_list(row: Any, cols: Sequence[str]) -> list[Any]:
    if isinstance(row, dict):
        return [row.get(c) for c in cols]
    return list(row)


def resolve_qms_audit_log_path(
    filename: str,
    *,
    explicit_path: str = "",
    env_keys: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve QMS JSONL audit log path matching `_qms_exec_common.ps1`."""
    e = os.environ if env is None else env
    if explicit_path and explicit_path.strip():
        return explicit_path.strip()
    for key in env_keys:
        val = (e.get(key) or "").strip()
        if val:
            return val
    qms_root = (e.get("NUVO_QMS_ROOT") or "").strip()
    if qms_root:
        return os.path.join(qms_root, "qmsquery", "_logs", filename)
    state_dir = (e.get("NUVO_STATE_DIR") or "").strip()
    if state_dir:
        return os.path.join(state_dir, "qms", "_logs", filename)
    return os.path.join(DEFAULT_AUDIT_ROOT, filename)


def append_qms_audit_log(audit_path: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Fail-visible JSONL audit log appender matching `Append-QmsAuditLog` in `.ps1`."""
    if not audit_path or not audit_path.strip():
        msg = "Audit log path is empty; entry was not persisted."
        print(f"[WARN] {msg}", file=sys.stderr)
        return {"written": False, "warning": msg}
    try:
        parent = os.path.dirname(audit_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
        with open(audit_path, "a", encoding="utf-8") as fh:
            fh.write(line)
        return {"written": True, "warning": ""}
    except OSError as exc:
        msg = f"Failed to append audit log ({audit_path}): {exc}"
        print(f"[WARN] {msg}", file=sys.stderr)
        return {"written": False, "warning": msg}
