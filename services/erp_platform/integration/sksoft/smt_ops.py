#!/usr/bin/env python
r"""SMT barcode & receiving/IQC/putaway/picking adapter for SKSoft ERP (newnuvo).

Design principles:
- Zero external runtime dependencies (Python 3.12 stdlib only).
- All reads & permission checks go through resident read-only pipe `\\.\pipe\erp-exec` (~30ms).
- All writes default to DRY-RUN (`commit=False`): pre-validate every business & DB invariant
  against live read-only ERP, generate exact SQL Server 2000 transactional SQL with `xt_rz`
  audit logging, and only commit when `commit=True` with explicit `note` + `session_file`.
- Enforces the two critical production invariants discovered in PBD decompile & 2026-11-26 audit:
  1) `1001` inbound detail MUST carry `plan_no=accept_no, plan_xh=record, order_no=stock_no`
     so desktop `011006` audit closes POs & links Finance AP (`010901`).
  2) Single-location guard on `kc_kczz(warehouse='01', item_no)` prevents PB `w_rkd_sh`
     from mutating duplicate bin rows.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import select
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from typing import Any

_log = logging.getLogger(__name__)


def _default_state_dir() -> str:
    env = os.environ.get("ERP_STATE_DIR", "").strip()
    if env:
        return env
    if sys.platform == "win32":
        return r"D:\work\erp-state"
    return os.path.join(os.path.expanduser("~"), ".nuvo-erp-state")


PIPE_PATH = os.environ.get("ERP_EXEC_PIPE", r"\\.\pipe\erp-exec")
ERP_PS1_PATH = os.environ.get("ERP_PS1_PATH", r"D:\work\sksoft-erp\erp.ps1")
DEFAULT_DB = os.environ.get("SMT_ERP_DB", "newnuvo")
DEFAULT_WAREHOUSE = os.environ.get("SMT_WAREHOUSE", "01")
STATE_DIR = _default_state_dir()
WRITE_LOG_PATH = os.path.join(STATE_DIR, "smt-write-log.jsonl")

# SMT item filter used across all queries (verified against live newnuvo jc_itemdata)
SMT_ITEM_FILTER = "(i.item_no LIKE 'N1S%' OR i.item_no LIKE '1S%' OR i.item_no LIKE 'N11C%' OR i.item_no LIKE '11C%' OR i.item_name LIKE '%贴片%' OR i.item_name LIKE '%集成电路%')"
STD_LOC_RE = re.compile(r"^[0-9A-Za-z]+-[0-9A-Za-z-]+$")


class SmtOpsError(RuntimeError):
    """Structured business or validation error with machine-readable code."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "error": self.message, "detail": self.detail}


def sql_lit(value: Any, max_gbk_bytes: int | None = None) -> str:
    """Safely format a Python string into a SQL Server 2000 single-quoted literal."""
    if value is None:
        return "NULL"
    # Replace ASCII ';' with full-width '；' so naive ';' splitters (e.g. erp.ps1 exec) never bisect literals.
    s = str(value).replace("\x00", "").replace("\r", " ").replace("\n", " ").replace(";", "；").strip()
    if max_gbk_bytes is not None:
        # Truncate cleanly on character boundaries so GBK column width is never exceeded
        encoded = s.encode("gbk", errors="replace")
        if len(encoded) > max_gbk_bytes:
            buf = []
            used = 0
            for ch in s:
                ch_b = ch.encode("gbk", errors="replace")
                if used + len(ch_b) > max_gbk_bytes:
                    break
                buf.append(ch)
                used += len(ch_b)
            s = "".join(buf)
    return "'" + s.replace("'", "''") + "'"


def sql_num(value: Any, scale: int = 4) -> str:
    """Strictly validate and format numeric literals for SQL."""
    try:
        v = float(value)
    except (TypeError, ValueError) as exc:
        raise SmtOpsError("invalid_number", f"非法数值: {value!r}") from exc
    if v != v or v in (float("inf"), float("-inf")):
        raise SmtOpsError("invalid_number", f"数值不可为 NaN/Inf: {value!r}")
    return f"{round(v, scale):.{scale}f}".rstrip("0").rstrip(".") or "0"


def _to_float(v: Any, default: float = 0.0) -> float:
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _to_int(v: Any, default: int = 0) -> int:
    if v is None or v == "":
        return default
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _clean(v: Any) -> str:
    return "" if v is None else str(v).strip()


def is_standard_location(loc: str) -> bool:
    s = _clean(loc)
    return bool(s and STD_LOC_RE.match(s))


def natural_loc_key(loc: str) -> tuple[int, list[tuple[int, Any]]]:
    """Sort standard shelf codes in physical aisle/rack/level/bin order; dirty/empty last."""
    s = _clean(loc)
    if not s:
        return (2, [])
    rank = 0 if is_standard_location(s) else 1
    parts: list[tuple[int, Any]] = []
    for tok in re.split(r"(\d+)", s.upper()):
        if not tok:
            continue
        if tok.isdigit():
            parts.append((0, int(tok)))
        else:
            parts.append((1, tok))
    return (rank, parts)


def _extract_created_id(stdout: str, label: str, pattern: str, sentinel_prefix: str = "") -> str:
    """Strictly extract an ERP-generated document number from erp.ps1 stdout.

    Prefers exact `SENTINEL~<id>~END` lines emitted by `erp.ps1 smt-*` commands;
    otherwise requires an exact `label` header line followed by a matching data line.
    Never falls back to scanning arbitrary stdout text (prevents matching PO/timestamp noise).
    """
    text = str(stdout or "")
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines()]
    if sentinel_prefix:
        s_re = re.compile(rf"^{re.escape(sentinel_prefix)}~({pattern})~END$")
        for ln in lines:
            m = s_re.fullmatch(ln)
            if m:
                return m.group(1)
    id_re = re.compile(rf"^(?:{pattern})$")
    for idx, ln in enumerate(lines):
        if ln == label:
            for nxt in lines[idx + 1 :]:
                if not nxt or set(nxt) <= {"-", "="}:
                    continue
                m = id_re.fullmatch(nxt)
                return m.group(1) if (m and m.lastindex) else (m.group(0) if m else "")
            return ""
    return ""


def _truncate_gbk(value: Any, max_gbk_bytes: int) -> str:
    s = str(value or "").replace("\x00", "").replace("\r", " ").replace("\n", " ").replace(";", "；").strip()
    if len(s.encode("gbk", errors="replace")) <= max_gbk_bytes:
        return s
    buf: list[str] = []
    used = 0
    for ch in s:
        ch_b = ch.encode("gbk", errors="replace")
        if used + len(ch_b) > max_gbk_bytes:
            break
        buf.append(ch)
        used += len(ch_b)
    return "".join(buf)


def _append_write_log(entry: dict[str, Any]) -> None:
    if os.name != "nt" and re.match(r"^[A-Za-z]:[\\/]", WRITE_LOG_PATH):
        _log.debug("Skipping Windows-style write log path on POSIX: %s", WRITE_LOG_PATH)
        return
    try:
        parent = os.path.dirname(WRITE_LOG_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(WRITE_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        _log.warning("Failed to append write log %s: %s", WRITE_LOG_PATH, exc)


def _wait_pipe_readable(fh: Any, deadline: float, pipe_path: str) -> None:
    """Wait until `fh` has readable bytes or raise SmtOpsError('erp_pipe_timeout') without spawning threads."""
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        kernel32 = ctypes.windll.kernel32
        avail = ctypes.c_ulong(0)
        try:
            handle = msvcrt.get_osfhandle(fh.fileno())
        except (AttributeError, OSError, ValueError):
            return
        while True:
            ok = kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None)
            if not ok or avail.value > 0:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SmtOpsError("erp_pipe_timeout", f"ERP 管道读取超时: {pipe_path}")
            time.sleep(min(0.02, remaining))
    else:
        try:
            fd = fh.fileno()
        except (AttributeError, OSError, ValueError):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SmtOpsError("erp_pipe_timeout", f"ERP 管道读取超时: {pipe_path}")
        try:
            ready, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            return
        if not ready:
            raise SmtOpsError("erp_pipe_timeout", f"ERP 管道读取超时: {pipe_path}")


class ErpPipeClient:
    r"""Fast (~30ms) client for resident read-only `\\.\pipe\erp-exec`."""

    def __init__(
        self,
        pipe_path: str = PIPE_PATH,
        db: str = DEFAULT_DB,
        retries: int = 40,
        timeout_s: float = 15.0,
    ):
        self.pipe_path = pipe_path
        self.db = db
        self.retries = retries
        self.timeout_s = max(0.1, float(timeout_s))

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout_s
        fh = None
        last_err: Exception | None = None
        for _ in range(self.retries):
            try:
                fh = open(self.pipe_path, "r+b")  # noqa: SIM115  # closed explicitly in finally below
                break
            except OSError as exc:
                last_err = exc
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.025)
        if fh is None:
            raise SmtOpsError(
                "erp_pipe_unavailable",
                f"无法连接 ERP 管道 {self.pipe_path}: {last_err}",
            )
        try:
            fh.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            fh.flush()
            chunks: list[bytes] = []
            while True:
                _wait_pipe_readable(fh, deadline, self.pipe_path)
                ch = fh.read(65536)
                if not ch:
                    break
                chunks.append(ch)
                if ch.endswith(b"\n"):
                    break
                if time.monotonic() >= deadline:
                    raise SmtOpsError("erp_pipe_timeout", f"ERP 管道读取超时: {self.pipe_path}")
            raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            if not raw:
                raise SmtOpsError("erp_pipe_empty", "ERP 管道返回空响应")
            return json.loads(raw)
        finally:
            fh.close()

    def ping(self) -> dict[str, Any]:
        t0 = time.time()
        res = self._call({"ping": 1})
        return {"ok": res.get("id") == "pong", "ms": int((time.time() - t0) * 1000)}

    def query_batch(self, jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        req_id = f"smt-{uuid.uuid4().hex[:8]}"
        norm_jobs = []
        for idx, j in enumerate(jobs):
            item = dict(j)
            item.setdefault("id", f"j{idx}")
            item.setdefault("db", self.db)
            norm_jobs.append(item)
        resp = self._call({"id": req_id, "jobs": norm_jobs})
        if resp.get("error"):
            raise SmtOpsError("erp_pipe_error", str(resp["error"]))
        out: dict[str, dict[str, Any]] = {}
        for r in resp.get("results") or []:
            out[r["id"]] = r
        return out

    def query_dicts(self, sql: str, max_rows: int = 200) -> list[dict[str, Any]]:
        res = self.query_batch([{"id": "q", "sql": sql, "max_rows": max_rows}])["q"]
        if not res.get("ok"):
            raise SmtOpsError("erp_sql_error", res.get("error") or "ERP 查询失败", {"sql_preview": sql[:240]})
        cols = res.get("cols") or []
        return [dict(zip(cols, row, strict=False)) for row in (res.get("rows") or [])]

    def check_perm(self, bh: str, cdbh_list: Sequence[str]) -> dict[str, Any]:
        bh_clean = _clean(bh)
        if not bh_clean:
            return {"allowed": False, "noacct": True, "bh": ""}
        res = self.query_batch([
            {"id": "p", "perm": {"bh": bh_clean, "cdbh": list(cdbh_list)}}
        ])["p"]
        return {
            "bh": bh_clean,
            "allowed": bool(res.get("allowed")),
            "noacct": bool(res.get("noacct")),
            "ms": res.get("ms", 0),
        }


def default_erp_ps1_runner(
    sql_batch: str,
    db: str,
    note: str,
    session_file: str,
    ps1_path: str = ERP_PS1_PATH,
) -> dict[str, Any]:
    """Commit SQL via audited `erp.ps1 exec -Commit` inside interactive desktop session."""
    if not session_file:
        raise SmtOpsError(
            "session_file_required",
            "实写提交(-Commit)必须提供有效的个人操作员会话文件 (-SessionFile)，禁止用默认管理员会话写入",
        )
    _ensure_fresh_session(session_file, db=db, ps1_path=ps1_path)
    if not os.path.isfile(session_file):
        raise SmtOpsError(
            "session_file_required",
            "实写提交(-Commit)必须提供有效的个人操作员会话文件 (-SessionFile)，禁止用默认管理员会话写入",
        )
    if len(_clean(note)) < 4:
        raise SmtOpsError("note_required", "实写提交(-Commit)必须提供至少 4 字审批/业务说明 (-Note)")
    cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        ps1_path,
        "exec",
        "-Database",
        db,
        "-SessionFile",
        session_file,
        "-Sql",
        sql_batch,
        "-Commit",
        "-Note",
        note,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        hint = ""
        if "pipe open failed: 5" in stdout or "pipe open failed: 5" in stderr:
            hint = "（检测到非交互会话 SMB/NTLM 隔离错误 5：实写提交须在宿主机交互桌面会话或交互服务中运行）"
        raise SmtOpsError(
            "erp_commit_failed",
            f"erp.ps1 提交失败 (rc={proc.returncode}){hint}: {stdout or stderr}",
            {"returncode": proc.returncode, "stdout": stdout, "stderr": stderr},
        )
    return {"returncode": proc.returncode, "stdout": stdout, "stderr": stderr}


_PROTECTED_SESSION_OPS = {"mll", "agent001"}
_SESSION_NAME_RE = re.compile(r"^erp-([A-Za-z0-9_-]+)-([A-Za-z0-9_-]+)\.json$", re.IGNORECASE)


def _ensure_fresh_session(
    session_file: str,
    db: str,
    ps1_path: str = ERP_PS1_PATH,
    min_remaining_sec: int = 600,
) -> None:
    """Refresh an expired/expiring per-operator ERP session file via `erp.ps1 login -FromStore`."""
    if not session_file:
        return
    bh = ""
    needs_refresh = not os.path.isfile(session_file)
    if not needs_refresh:
        try:
            with open(session_file, encoding="utf-8-sig") as fh:
                data = json.load(fh)
            bh = _clean(data.get("bh"))
            exp_raw = _clean(data.get("expires"))
            sess_db = _clean(data.get("db"))
            if not exp_raw or (sess_db and sess_db.lower() != _clean(db).lower()):
                needs_refresh = True
            else:
                exp_dt = _dt.datetime.fromisoformat(exp_raw)
                if exp_dt.tzinfo is not None:
                    now_dt = _dt.datetime.now(exp_dt.tzinfo)
                else:
                    now_dt = _dt.datetime.now().astimezone().replace(tzinfo=None)
                if (exp_dt - now_dt).total_seconds() < min_remaining_sec:
                    needs_refresh = True
        except (OSError, ValueError, TypeError):
            needs_refresh = True
    if not needs_refresh:
        return
    if not bh:
        m = _SESSION_NAME_RE.match(os.path.basename(session_file))
        if m:
            bh = m.group(1)
    if not bh or bh.lower() in _PROTECTED_SESSION_OPS:
        return
    if not os.path.isfile(ps1_path):
        return
    cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        ps1_path,
        "login",
        "-User",
        bh,
        "-FromStore",
        "-Database",
        db,
        "-SessionFile",
        session_file,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if proc.returncode != 0:
        out = (proc.stdout or proc.stderr or "").strip()
        raise SmtOpsError(
            "session_refresh_failed",
            f"自动刷新操作员 {bh} 的 ERP 会话失败 (rc={proc.returncode}): {out}",
            {"operator_bh": bh, "returncode": proc.returncode, "output": out},
        )


_ERP_SQL_LOCK = threading.Lock()
_ERP_SQL_CACHE: dict[str, Any] = {}


def _load_erp_sql(ps1_path: str = ERP_PS1_PATH) -> Any:
    """Import `services.sksoft_erp.erp_sql` with thread-safe, path-keyed file fallback."""
    try:
        from services.sksoft_erp import erp_sql as mod

        return mod
    except ImportError as exc:
        import importlib.util
        from pathlib import Path

        candidates = [
            Path(ps1_path).resolve().parent / "erp_sql.py",
            Path(__file__).resolve().parents[3] / "sksoft_erp" / "erp_sql.py",
        ]
        for cand in candidates:
            if cand.is_file():
                resolved = str(cand.resolve())
                with _ERP_SQL_LOCK:
                    cached = _ERP_SQL_CACHE.get(resolved)
                    if cached is not None:
                        return cached
                    mod_name = f"_nuvo_erp_sql_{hashlib.sha256(resolved.encode('utf-8')).hexdigest()[:12]}"
                    spec = importlib.util.spec_from_file_location(mod_name, resolved)
                    if spec and spec.loader:
                        mod = importlib.util.module_from_spec(spec)
                        sys.modules[mod_name] = mod
                        try:
                            spec.loader.exec_module(mod)
                        except Exception:
                            sys.modules.pop(mod_name, None)
                            raise
                        _ERP_SQL_CACHE[resolved] = mod
                        return mod
        raise SmtOpsError(
            "erp_sql_missing",
            "未找到 erp_sql.py，无法构建 tx-plan 事务计划",
        ) from exc


def default_erp_smt_runner(
    command: str,
    payload: dict[str, Any],
    db: str,
    note: str,
    session_file: str,
    ps1_path: str = ERP_PS1_PATH,
) -> dict[str, Any]:
    """Commit a guarded SMT write (`smt-accept-*`) via Python `erp_sql.py` + `erp.ps1 tx-plan`."""
    if not session_file:
        raise SmtOpsError(
            "session_file_required",
            "实写提交(-Commit)必须提供有效的个人操作员会话文件 (-SessionFile)，禁止用默认管理员会话写入",
        )
    _ensure_fresh_session(session_file, db=db, ps1_path=ps1_path)
    if not os.path.isfile(session_file):
        raise SmtOpsError(
            "session_file_required",
            "实写提交(-Commit)必须提供有效的个人操作员会话文件 (-SessionFile)，禁止用默认管理员会话写入",
        )
    if len(_clean(note)) < 4:
        raise SmtOpsError("note_required", "实写提交(-Commit)必须提供至少 4 字审批/业务说明 (-Note)")
    erp_sql = _load_erp_sql(ps1_path)
    builders = {
        "smt-accept-new": erp_sql.build_smt_accept_new_plan,
        "smt-accept-batch": erp_sql.build_smt_accept_batch_plan,
        "smt-accept-to-1001": erp_sql.build_smt_accept_to_1001_plan,
    }
    builder = builders.get(command)
    if builder is None:
        raise SmtOpsError("unsupported_erp_command", f"不支持的 SMT 写入命令: {command}")
    try:
        plan = builder(payload, note=note)
        erp_sql.validate_tx_plan_size(plan)
    except ValueError as exc:
        raise SmtOpsError("invalid_smt_payload", f"SMT 事务计划校验失败 ({command}): {exc}") from exc
    with erp_sql.write_tx_plan_file(plan) as plan_file:
        cmd = [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            ps1_path,
            "tx-plan",
            "-PlanFile",
            str(plan_file),
            "-Database",
            db,
            "-SessionFile",
            session_file,
            "-TimeoutSec",
            "35",
            "-Commit",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=55)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        hint = ""
        if "pipe open failed: 5" in stdout or "pipe open failed: 5" in stderr:
            hint = "（检测到非交互会话 SMB/NTLM 隔离错误 5：实写提交须在宿主机交互桌面会话或交互服务中运行）"
        raise SmtOpsError(
            "erp_commit_failed",
            f"erp.ps1 tx-plan ({command}) 提交失败 (rc={proc.returncode}){hint}: {stdout or stderr}",
            {"returncode": proc.returncode, "stdout": stdout, "stderr": stderr, "command": command},
        )
    return {"returncode": proc.returncode, "stdout": stdout, "stderr": stderr, "command": command}


class SmtErpOps:
    """High-level SMT ERP read + atomic dry-run/commit write operations."""

    def __init__(
        self,
        client: ErpPipeClient | None = None,
        commit_runner: Callable[..., dict[str, Any]] | None = None,
        smt_runner: Callable[..., dict[str, Any]] | None = None,
        warehouse: str = DEFAULT_WAREHOUSE,
        db: str = DEFAULT_DB,
    ):
        self.client = client or ErpPipeClient(db=db)
        self._custom_commit_runner = commit_runner
        self.commit_runner = commit_runner or default_erp_ps1_runner
        self.smt_runner = smt_runner or default_erp_smt_runner
        self.warehouse = warehouse
        self.db = db

    # ------------------------------------------------------------------ operators & items
    def ping(self) -> dict[str, Any]:
        return self.client.ping()

    def get_operator(self, bh: str) -> dict[str, Any] | None:
        bh_c = _clean(bh)
        if not bh_c:
            return None
        rows = self.client.query_dicts(
            f"SELECT RTRIM(yhbh) AS yhbh, RTRIM(ISNULL(yhmc,'')) AS yhmc "
            f"FROM xt_yh WHERE RTRIM(yhbh) = {sql_lit(bh_c, 20)}",
            max_rows=5,
        )
        if not rows:
            return None
        perms = self.client.query_batch([
            {"id": "p010718", "perm": {"bh": bh_c, "cdbh": ["010718"]}},
            {"id": "p010719", "perm": {"bh": bh_c, "cdbh": ["010719"]}},
            {"id": "p011001", "perm": {"bh": bh_c, "cdbh": ["011001"]}},
            {"id": "p011006", "perm": {"bh": bh_c, "cdbh": ["011006"]}},
        ])
        return {
            "yhbh": _clean(rows[0]["yhbh"]),
            "yhmc": _clean(rows[0]["yhmc"]),
            "perms": {
                "010718": bool(perms["p010718"].get("allowed")),
                "010719": bool(perms["p010719"].get("allowed")),
                "011001": bool(perms["p011001"].get("allowed")),
                "011006": bool(perms["p011006"].get("allowed")),
            },
        }

    def list_smt_operators(self) -> list[dict[str, Any]]:
        core = "'wly','yxm','zcf','kss','mll','ckzw','n-iqc','agent001'"
        sql = f"""
            SELECT
                RTRIM(u.yhbh) AS yhbh,
                RTRIM(ISNULL(u.yhmc,'')) AS yhmc,
                MAX(CASE WHEN q.cdbh = '010718' AND q.qx = 1 AND q.ks = 1 THEN 1 ELSE 0 END) AS p_010718,
                MAX(CASE WHEN q.cdbh = '010719' AND q.qx = 1 AND q.ks = 1 THEN 1 ELSE 0 END) AS p_010719,
                MAX(CASE WHEN q.cdbh = '011001' AND q.qx = 1 AND q.ks = 1 THEN 1 ELSE 0 END) AS p_011001,
                MAX(CASE WHEN q.cdbh = '011006' AND q.qx = 1 AND q.ks = 1 THEN 1 ELSE 0 END) AS p_011006
            FROM xt_yh u
            LEFT JOIN xt_yhqx q ON RTRIM(u.yhbh) = RTRIM(q.bh)
                AND q.cdbh IN ('010718','010719','011001','011006')
            WHERE LOWER(RTRIM(u.yhbh)) IN ({core})
               OR EXISTS (
                   SELECT 1 FROM xt_yhqx q2
                   WHERE RTRIM(q2.bh) = RTRIM(u.yhbh)
                     AND q2.qx = 1 AND q2.ks = 1
                     AND q2.cdbh IN ('010718','010719','011001','011006')
               )
            GROUP BY RTRIM(u.yhbh), RTRIM(ISNULL(u.yhmc,''))
            ORDER BY 1
        """
        rows = self.client.query_dicts(sql, max_rows=100)
        return [
            {
                "yhbh": _clean(r.get("yhbh")),
                "yhmc": _clean(r.get("yhmc")),
                "perms": {
                    "010718": bool(_to_int(r.get("p_010718"))),
                    "010719": bool(_to_int(r.get("p_010719"))),
                    "011001": bool(_to_int(r.get("p_011001"))),
                    "011006": bool(_to_int(r.get("p_011006"))),
                },
            }
            for r in rows
        ]

    def lookup_item_by_code(self, code: str, *, smt_only: bool = False) -> list[dict[str, Any]]:
        """Lookup item by exact ERP item_no, jc_itemdata.bar_code, or cg_supply_item_info.client_wlbh."""
        c = _clean(code)
        if not c:
            return []
        lit = sql_lit(c, 60)
        scope_cond = f"{SMT_ITEM_FILTER} AND " if smt_only else ""
        sql = f"""
            SELECT TOP 20
                RTRIM(i.item_no) AS item_no,
                RTRIM(ISNULL(i.item_name,'')) AS item_name,
                RTRIM(ISNULL(i.xhgg,'')) AS item_spec,
                RTRIM(ISNULL(i.unit,'')) AS unit,
                RTRIM(ISNULL(i.bar_code,'')) AS bar_code,
                RTRIM(ISNULL(k.location,'')) AS location,
                ISNULL(k.amount_now, 0) AS stock_now,
                CASE
                    WHEN RTRIM(i.item_no) = {lit} THEN 'erp_item_no'
                    WHEN RTRIM(ISNULL(i.bar_code,'')) = {lit} THEN 'erp_bar_code'
                    ELSE 'erp_supplier_part'
                END AS match_source
            FROM jc_itemdata i
            LEFT JOIN kc_kczz k ON i.item_no = k.item_no AND k.warehouse = {sql_lit(self.warehouse, 20)}
            WHERE {scope_cond}(
                  RTRIM(i.item_no) = {lit}
                  OR RTRIM(ISNULL(i.bar_code,'')) = {lit}
                  OR EXISTS (
                      SELECT 1 FROM cg_supply_item_info si
                      WHERE si.item_no = i.item_no AND RTRIM(ISNULL(si.client_wlbh,'')) = {lit}
                  )
              )
        """
        rows = self.client.query_dicts(sql, max_rows=20)
        if not rows and len(c) >= 4:
            like_lit = sql_lit("%" + c + "%", 64)
            sql_fuzzy = f"""
                SELECT TOP 20
                    RTRIM(i.item_no) AS item_no,
                    RTRIM(ISNULL(i.item_name,'')) AS item_name,
                    RTRIM(ISNULL(i.xhgg,'')) AS item_spec,
                    RTRIM(ISNULL(i.unit,'')) AS unit,
                    RTRIM(ISNULL(i.bar_code,'')) AS bar_code,
                    RTRIM(ISNULL(k.location,'')) AS location,
                    ISNULL(k.amount_now, 0) AS stock_now,
                    'erp_spec_fuzzy' AS match_source
                FROM jc_itemdata i
                LEFT JOIN kc_kczz k ON i.item_no = k.item_no AND k.warehouse = {sql_lit(self.warehouse, 20)}
                WHERE {scope_cond}(
                    RTRIM(ISNULL(i.xhgg,'')) LIKE {like_lit}
                    OR RTRIM(i.item_no) LIKE {like_lit}
                    OR RTRIM(ISNULL(i.item_name,'')) LIKE {like_lit}
                )
                ORDER BY CASE WHEN RTRIM(i.item_no) = {lit} THEN 0 WHEN RTRIM(ISNULL(i.xhgg,'')) LIKE {like_lit} THEN 1 ELSE 2 END, i.item_no
            """
            rows = self.client.query_dicts(sql_fuzzy, max_rows=20)
        for r in rows:
            r["stock_now"] = _to_float(r.get("stock_now"))
            r["is_dirty_loc"] = bool(r.get("location")) and not is_standard_location(r["location"])
        return rows

    # ------------------------------------------------------------------ READ 1: Open POs
    def list_open_smt_pos(
        self,
        item_no: str | None = None,
        supplier_kw: str | None = None,
        po_no: str | None = None,
        keyword: str | None = None,
        include_unconfirmed: bool = False,
        days: int = 180,
        limit: int = 150,
        smt_only: bool = False,
    ) -> list[dict[str, Any]]:
        since = (_dt.date.today() - _dt.timedelta(days=max(1, int(days)))).isoformat()
        where = [
            f"m.stock_date >= {sql_lit(since)}",
            "ISNULL(d.amount, 0) > ISNULL(d.delivery_amount, 0)",
            "RTRIM(ISNULL(d.status, '')) NOT IN ('已完成', '已取消', '中止', '关闭')",
        ]
        if smt_only:
            where.append(SMT_ITEM_FILTER)
        if not include_unconfirmed:
            where.append("RTRIM(ISNULL(m.status, '')) = '已确认'")
        else:
            where.append("RTRIM(ISNULL(m.status, '')) NOT IN ('已完成', '已取消')")
        if _clean(item_no):
            where.append(f"RTRIM(d.item_no) LIKE {sql_lit('%' + _clean(item_no) + '%', 42)}")
        if _clean(po_no):
            where.append(f"RTRIM(m.stock_no) = {sql_lit(_clean(po_no), 10)}")
        if _clean(supplier_kw):
            kw = sql_lit("%" + _clean(supplier_kw) + "%", 60)
            where.append(f"(s.client_name LIKE {kw} OR RTRIM(m.client_no) LIKE {kw})")
        if _clean(keyword):
            kw = sql_lit("%" + _clean(keyword) + "%", 60)
            where.append(
                f"(RTRIM(d.item_no) LIKE {kw} OR ISNULL(i.item_name,'') LIKE {kw} "
                f"OR ISNULL(i.xhgg,'') LIKE {kw} OR RTRIM(m.stock_no) LIKE {kw} "
                f"OR ISNULL(s.client_name,'') LIKE {kw})"
            )

        sql = f"""
            SELECT TOP {int(min(max(limit, 1), 500))}
                RTRIM(m.stock_no) AS stock_no,
                d.record AS stock_xh,
                CONVERT(varchar(10), m.stock_date, 120) AS stock_date,
                CONVERT(varchar(10), d.delivery_date, 120) AS delivery_date,
                RTRIM(ISNULL(m.status,'')) AS po_status,
                RTRIM(ISNULL(d.status,'')) AS line_status,
                RTRIM(ISNULL(m.client_no,'')) AS client_no,
                RTRIM(ISNULL(s.client_name,'')) AS supplier_name,
                RTRIM(ISNULL(m.stock_man,'')) AS stock_man,
                RTRIM(ISNULL(m.dept_no,'')) AS dept_no,
                RTRIM(ISNULL(m.money_code,'')) AS money_code,
                RTRIM(d.item_no) AS item_no,
                RTRIM(ISNULL(i.item_name,'')) AS item_name,
                RTRIM(ISNULL(i.xhgg,'')) AS item_spec,
                RTRIM(ISNULL(d.unit, ISNULL(i.unit,''))) AS unit,
                COALESCE(NULLIF(d.price_tax, 0), NULLIF(d.price, 0), 0) AS price,
                ISNULL(d.amount, 0) AS po_qty,
                ISNULL(d.delivery_amount, 0) AS delivered_qty,
                ISNULL((
                    SELECT SUM(ISNULL(a.should_amount, 0))
                    FROM cg_accept_account a
                    WHERE a.stock_no = d.stock_no AND a.stock_xh = d.record
                      AND RTRIM(ISNULL(a.status,'')) IN ('新单', '可入库', '检验')
                      AND ISNULL(a.should_amount, 0) > 0
                ), 0) AS pending_accept_qty,
                RTRIM(ISNULL((
                    SELECT TOP 1 k.location FROM kc_kczz k
                    WHERE k.item_no = d.item_no AND k.warehouse = {sql_lit(self.warehouse, 20)}
                    ORDER BY k.amount_now DESC
                ), '')) AS location,
                ISNULL((
                    SELECT COUNT(*) FROM kc_kczz k
                    WHERE k.item_no = d.item_no AND k.warehouse = {sql_lit(self.warehouse, 20)}
                ), 0) AS loc_count
            FROM cg_stock_master m
            JOIN cg_stock_detail d ON m.stock_no = d.stock_no
            JOIN jc_itemdata i ON d.item_no = i.item_no
            LEFT JOIN cg_supply_info s ON m.client_no = s.client_no
            WHERE {' AND '.join(where)}
            ORDER BY m.stock_date DESC, m.stock_no DESC, d.record ASC
        """
        rows = self.client.query_dicts(sql, max_rows=limit)
        out = []
        for r in rows:
            po_qty = _to_float(r.get("po_qty"))
            deliv = _to_float(r.get("delivered_qty"))
            pend = _to_float(r.get("pending_accept_qty"))
            rem = max(0.0, round(po_qty - deliv - pend, 4))
            loc = _clean(r.get("location"))
            out.append({
                "stock_no": _clean(r.get("stock_no")),
                "stock_xh": _to_int(r.get("stock_xh")),
                "stock_date": _clean(r.get("stock_date")),
                "delivery_date": _clean(r.get("delivery_date")),
                "po_status": _clean(r.get("po_status")),
                "line_status": _clean(r.get("line_status")),
                "client_no": _clean(r.get("client_no")),
                "supplier_name": _clean(r.get("supplier_name")),
                "stock_man": _clean(r.get("stock_man")),
                "dept_no": _clean(r.get("dept_no")),
                "money_code": _clean(r.get("money_code")),
                "item_no": _clean(r.get("item_no")),
                "item_name": _clean(r.get("item_name")),
                "item_spec": _clean(r.get("item_spec")),
                "unit": _clean(r.get("unit")),
                "price": _to_float(r.get("price")),
                "po_qty": po_qty,
                "delivered_qty": deliv,
                "pending_accept_qty": pend,
                "remaining_qty": rem,
                "location": loc,
                "loc_count": _to_int(r.get("loc_count")),
                "is_dirty_loc": bool(loc) and not is_standard_location(loc),
            })
        return out

    # ------------------------------------------------------------------ READ 2: Warehouse Receiving/IQC/Putaway Queue
    def list_smt_queue(
        self,
        status_filter: Sequence[str] | None = None,
        days: int = 30,
        limit: int = 200,
        smt_only: bool = False,
    ) -> list[dict[str, Any]]:
        since = (_dt.date.today() - _dt.timedelta(days=max(1, int(days)))).isoformat()
        where = [
            f"a.accept_date >= {sql_lit(since)}",
            f"(RTRIM(ISNULL(a.store_no,'')) = {sql_lit(self.warehouse, 10)} OR RTRIM(ISNULL(a.store_no,'')) = '')",
            "ISNULL(a.should_amount, 0) > 0",
            "RTRIM(ISNULL(a.stock_no,'')) <> '采购退货'",
        ]
        if smt_only:
            where.append(SMT_ITEM_FILTER)
        if status_filter:
            lits = ",".join(sql_lit(s, 10) for s in status_filter)
            where.append(f"RTRIM(ISNULL(a.status,'')) IN ({lits})")
        sql = f"""
            SELECT TOP {int(min(max(limit, 1), 500))}
                RTRIM(a.accept_no) AS accept_no,
                a.record AS record,
                CONVERT(varchar(10), a.accept_date, 120) AS accept_date,
                RTRIM(ISNULL(a.client_no,'')) AS client_no,
                RTRIM(ISNULL(s.client_name,'')) AS supplier_name,
                RTRIM(ISNULL(a.stock_no,'')) AS stock_no,
                ISNULL(a.stock_xh, 0) AS stock_xh,
                RTRIM(a.item_no) AS item_no,
                RTRIM(ISNULL(i.item_name,'')) AS item_name,
                RTRIM(ISNULL(i.xhgg,'')) AS item_spec,
                RTRIM(ISNULL(a.unit, ISNULL(i.unit,''))) AS unit,
                ISNULL(a.price, 0) AS price,
                ISNULL(a.should_amount, 0) AS should_amount,
                ISNULL(a.fact_amount, 0) AS fact_amount,
                ISNULL(a.refuse_amount, 0) AS refuse_amount,
                ISNULL(a.amount, 0) AS amount,
                ISNULL(a.money, 0) AS money,
                RTRIM(ISNULL(a.status,'')) AS status,
                RTRIM(ISNULL(a.check_result,'')) AS check_result,
                RTRIM(ISNULL(a.check_man,'')) AS check_man,
                CONVERT(varchar(19), a.check_date, 120) AS check_date,
                RTRIM(ISNULL(a.check_info,'')) AS check_info,
                RTRIM(ISNULL(a.custom1,'')) AS rkd_audited_no,
                RTRIM(ISNULL(a.custom2,'')) AS delivery_no,
                RTRIM(ISNULL(a.remark,'')) AS remark,

                RTRIM(ISNULL((
                    SELECT TOP 1 k.location FROM kc_kczz k
                    WHERE k.item_no = a.item_no AND k.warehouse = {sql_lit(self.warehouse, 20)}
                    ORDER BY k.amount_now DESC
                ), '')) AS location,
                ISNULL((
                    SELECT COUNT(*) FROM kc_kczz k
                    WHERE k.item_no = a.item_no AND k.warehouse = {sql_lit(self.warehouse, 20)}
                ), 0) AS loc_count
            FROM cg_accept_account a
            JOIN jc_itemdata i ON a.item_no = i.item_no
            LEFT JOIN cg_supply_info s ON a.client_no = s.client_no
            WHERE {' AND '.join(where)}
            ORDER BY a.accept_date DESC, a.accept_no DESC, a.record ASC
        """
        eff_limit = int(min(max(limit, 1), 500))
        q_batch = self.client.query_batch([
            {"id": "q", "sql": sql, "max_rows": eff_limit},
        ])
        if not q_batch["q"].get("ok"):
            raise SmtOpsError(
                "erp_query_failed",
                str(q_batch["q"].get("error") or q_batch["q"].get("err") or "queue query failed"),
            )
        q_cols = q_batch["q"].get("cols") or []
        rows = [dict(zip(q_cols, r, strict=False)) for r in (q_batch["q"].get("rows") or [])]
        link_map: dict[tuple[str, int], tuple[str, str]] = {}
        accept_nos = sorted({_clean(r.get("accept_no")) for r in rows if _clean(r.get("accept_no"))})
        if accept_nos:
            link_since = (_dt.date.today() - _dt.timedelta(days=max(1, int(days)) + 365)).isoformat()
            for chunk_start in range(0, len(accept_nos), 40):
                chunk = accept_nos[chunk_start : chunk_start + 40]
                in_list = ",".join(sql_lit(a_no, 20) for a_no in chunk)
                link_sql = f"""
                    SELECT
                        RTRIM(d1.plan_no) AS plan_no,
                        ISNULL(d1.plan_xh, 0) AS plan_xh,
                        RTRIM(d1.id) AS linked_1001_id,
                        RTRIM(ISNULL(m1.status,'')) AS linked_1001_status
                    FROM kc_account_master m1
                    JOIN kc_account_detail d1 ON m1.id = d1.id
                    WHERE m1.warehouse = {sql_lit(self.warehouse, 20)}
                      AND m1.event_no = '1001'
                      AND m1.h_date >= {sql_lit(link_since)}
                      AND d1.plan_no IN ({in_list})
                    ORDER BY m1.h_date DESC, m1.id DESC
                """
                l_batch = self.client.query_batch([
                    {"id": "links", "sql": link_sql, "max_rows": 2000},
                ])
                l_res = l_batch["links"]
                if not l_res.get("ok"):
                    raise SmtOpsError(
                        "erp_query_failed",
                        str(l_res.get("error") or l_res.get("err") or "links query failed"),
                    )
                l_rows = l_res.get("rows") or []
                if l_res.get("truncated") or int(l_res.get("n") or 0) > len(l_rows):
                    raise SmtOpsError(
                        "erp_query_truncated",
                        "反查 1001 入库单结果被截断，已中止以防误标待上架状态",
                    )
                l_cols = l_res.get("cols") or []
                for lr in l_rows:
                    ld = dict(zip(l_cols, lr, strict=False))
                    key = (_clean(ld.get("plan_no")), _to_int(ld.get("plan_xh")))
                    if key not in link_map:
                        link_map[key] = (_clean(ld.get("linked_1001_id")), _clean(ld.get("linked_1001_status")))
        out = []
        for r in rows:
            st = _clean(r.get("status"))
            cr = _clean(r.get("check_result")).lower()
            l1001, l1001_st = link_map.get((_clean(r.get("accept_no")), _to_int(r.get("record"))), ("", ""))
            if st in ("已入库", "已审核"):
                stage = "completed"
            elif l1001 and l1001_st == "新单":
                stage = "pending_1001_audit"
            elif st == "新单":
                stage = "pending_iqc"
            elif st == "检验":
                stage = "qc_rejected"
            elif st == "可入库" and cr == "y" and not l1001:
                stage = "ready_putaway"
            else:
                stage = "other"
            loc = _clean(r.get("location"))
            out.append({
                "accept_no": _clean(r.get("accept_no")),
                "record": _to_int(r.get("record")),
                "accept_date": _clean(r.get("accept_date")),
                "client_no": _clean(r.get("client_no")),
                "supplier_name": _clean(r.get("supplier_name")),
                "stock_no": _clean(r.get("stock_no")),
                "stock_xh": _to_int(r.get("stock_xh")),
                "item_no": _clean(r.get("item_no")),
                "item_name": _clean(r.get("item_name")),
                "item_spec": _clean(r.get("item_spec")),
                "unit": _clean(r.get("unit")),
                "price": _to_float(r.get("price")),
                "should_amount": _to_float(r.get("should_amount")),
                "fact_amount": _to_float(r.get("fact_amount")),
                "refuse_amount": _to_float(r.get("refuse_amount")),
                "amount": _to_float(r.get("amount")),
                "money": _to_float(r.get("money")),
                "status": st,
                "check_result": cr,
                "check_man": _clean(r.get("check_man")),
                "check_date": _clean(r.get("check_date")),
                "check_info": _clean(r.get("check_info")),
                "delivery_no": _clean(r.get("delivery_no")),
                "rkd_audited_no": _clean(r.get("rkd_audited_no")),
                "linked_1001_id": l1001,
                "linked_1001_status": l1001_st,
                "location": loc,
                "loc_count": _to_int(r.get("loc_count")),
                "is_dirty_loc": bool(loc) and not is_standard_location(loc),
                "stage": stage,
                "remark": _clean(r.get("remark")),
            })
        return out

    # ------------------------------------------------------------------ READ 3: Pick Slips sorted by location
    def list_smt_pick_slips(
        self,
        status: str | None = "新单",
        days: int = 30,
        limit: int = 50,
        smt_only: bool = False,
    ) -> list[dict[str, Any]]:
        since = (_dt.date.today() - _dt.timedelta(days=max(1, int(days)))).isoformat()
        where = [
            f"m.warehouse = {sql_lit(self.warehouse, 20)}",
            "m.event_no LIKE '2%'",
            f"m.h_date >= {sql_lit(since)}",
        ]
        if smt_only:
            where.append(SMT_ITEM_FILTER)
        if _clean(status):
            where.append(f"RTRIM(ISNULL(m.status,'')) = {sql_lit(_clean(status), 10)}")
        sql = f"""
            SELECT TOP {int(min(max(limit, 1), 200))}
                RTRIM(m.id) AS slip_id,
                RTRIM(m.event_no) AS event_no,
                RTRIM(ISNULL(e.event_name,'')) AS event_name,
                RTRIM(ISNULL(m.status,'')) AS status,
                CONVERT(varchar(10), m.h_date, 120) AS bill_date,
                RTRIM(ISNULL(m.dept_no,'')) AS dept_no,
                RTRIM(ISNULL(m.kd_man,'')) AS maker,
                RTRIM(ISNULL(m.remark,'')) AS remark,
                COUNT(*) AS smt_line_count,
                SUM(ISNULL(d.amount, 0)) AS total_qty
            FROM kc_account_master m
            JOIN kc_account_detail d ON m.id = d.id
            JOIN jc_itemdata i ON d.item_no = i.item_no
            LEFT JOIN kc_event_type e ON m.event_no = e.event_no
            WHERE {' AND '.join(where)}
            GROUP BY m.id, m.event_no, e.event_name, m.status, m.h_date, m.dept_no, m.kd_man, m.remark
            ORDER BY m.h_date DESC, m.id DESC
        """
        rows = self.client.query_dicts(sql, max_rows=limit)
        return [
            {
                "slip_id": _clean(r.get("slip_id")),
                "event_no": _clean(r.get("event_no")),
                "event_name": _clean(r.get("event_name")),
                "status": _clean(r.get("status")),
                "bill_date": _clean(r.get("bill_date")),
                "dept_no": _clean(r.get("dept_no")),
                "maker": _clean(r.get("maker")),
                "remark": _clean(r.get("remark")),
                "smt_line_count": _to_int(r.get("smt_line_count")),
                "total_qty": _to_float(r.get("total_qty")),
            }
            for r in rows
        ]

    def get_pick_slip_by_location(self, slip_id: str) -> dict[str, Any]:
        sid = _clean(slip_id)
        if not sid:
            raise SmtOpsError("invalid_slip_id", "领料单号不能为空")
        jobs = [
            {
                "id": "hdr",
                "max_rows": 5,
                "sql": f"""
                    SELECT RTRIM(m.id) AS slip_id, RTRIM(m.event_no) AS event_no,
                           RTRIM(ISNULL(e.event_name,'')) AS event_name, RTRIM(ISNULL(m.status,'')) AS status,
                           CONVERT(varchar(10), m.h_date, 120) AS bill_date,
                           RTRIM(ISNULL(m.dept_no,'')) AS dept_no, RTRIM(ISNULL(m.kd_man,'')) AS maker,
                           RTRIM(ISNULL(m.remark,'')) AS remark
                    FROM kc_account_master m
                    LEFT JOIN kc_event_type e ON m.event_no = e.event_no
                    WHERE m.id = {sql_lit(sid, 10)}
                """,
            },
            {
                "id": "lines",
                "max_rows": 500,
                "sql": f"""
                    SELECT d.xh, RTRIM(d.item_no) AS item_no,
                           RTRIM(ISNULL(i.item_name,'')) AS item_name,
                           RTRIM(ISNULL(i.xhgg,'')) AS item_spec,
                           RTRIM(ISNULL(i.unit,'')) AS unit,
                           ISNULL(d.h_amount, 0) AS req_qty,
                           ISNULL(d.amount, 0) AS qty,
                           RTRIM(ISNULL(d.location,'')) AS detail_location,
                           RTRIM(ISNULL(d.order_no,'')) AS order_no,
                           RTRIM(ISNULL((
                               SELECT TOP 1 k.location FROM kc_kczz k
                               WHERE k.item_no = d.item_no AND k.warehouse = {sql_lit(self.warehouse, 20)}
                               ORDER BY k.amount_now DESC
                           ), '')) AS stock_location,
                           ISNULL((
                               SELECT SUM(ISNULL(k.amount_now, 0)) FROM kc_kczz k
                               WHERE k.item_no = d.item_no AND k.warehouse = {sql_lit(self.warehouse, 20)}
                           ), 0) AS stock_now
                    FROM kc_account_detail d
                    JOIN jc_itemdata i ON d.item_no = i.item_no
                    WHERE d.id = {sql_lit(sid, 10)}
                    ORDER BY d.xh ASC
                """,
            },
        ]
        res = self.client.query_batch(jobs)
        if not res["hdr"].get("ok") or not res["hdr"].get("rows"):
            raise SmtOpsError("slip_not_found", f"未找到领料/出库单: {sid}")
        if not res["lines"].get("ok"):
            raise SmtOpsError(
                "erp_query_failed",
                str(res["lines"].get("error") or res["lines"].get("err") or "pick slip lines query failed"),
            )
        hdr = dict(zip(res["hdr"]["cols"], res["hdr"]["rows"][0], strict=False))
        lines = []
        for row in res["lines"].get("rows") or []:
            r = dict(zip(res["lines"]["cols"], row, strict=False))
            loc = _clean(r.get("stock_location")) or _clean(r.get("detail_location"))
            qty = _to_float(r.get("qty"))
            stock_now = _to_float(r.get("stock_now"))
            lines.append({
                "xh": _to_int(r.get("xh")),
                "item_no": _clean(r.get("item_no")),
                "item_name": _clean(r.get("item_name")),
                "item_spec": _clean(r.get("item_spec")),
                "unit": _clean(r.get("unit")),
                "req_qty": _to_float(r.get("req_qty")),
                "qty": qty,
                "order_no": _clean(r.get("order_no")),
                "location": loc,
                "is_dirty_loc": bool(loc) and not is_standard_location(loc),
                "stock_now": stock_now,
                "shortage": max(0.0, round(qty - max(0.0, stock_now), 4)),
            })
        # Sort by natural physical shelf path
        lines.sort(key=lambda x: (natural_loc_key(x["location"]), x["item_no"], x["xh"]))
        for seq, item in enumerate(lines, 1):
            item["pick_seq"] = seq
        return {
            "ok": True,
            "header": {k: _clean(v) for k, v in hdr.items()},
            "line_count": len(lines),
            "lines": lines,
        }

    # ------------------------------------------------------------------ READ helper: Unaudited 1001 slips
    def list_unaudited_1001_smt(
        self,
        days: int = 30,
        limit: int = 100,
        smt_only: bool = False,
    ) -> list[dict[str, Any]]:
        since = (_dt.date.today() - _dt.timedelta(days=max(1, int(days)))).isoformat()
        where = [
            f"m.warehouse = {sql_lit(self.warehouse, 20)}",
            "m.event_no = '1001'",
            "RTRIM(ISNULL(m.status,'')) = '新单'",
            f"m.h_date >= {sql_lit(since)}",
        ]
        if smt_only:
            where.append(SMT_ITEM_FILTER)
        sql = f"""
            SELECT TOP {int(min(max(limit, 1), 200))}
                RTRIM(m.id) AS id,
                RTRIM(ISNULL(m.dj_no,'')) AS dj_no,
                CONVERT(varchar(10), m.h_date, 120) AS bill_date,
                RTRIM(ISNULL(m.client_no,'')) AS client_no,
                RTRIM(ISNULL(s.client_name,'')) AS supplier_name,
                RTRIM(ISNULL(m.kd_man,'')) AS maker,
                RTRIM(ISNULL(m.remark,'')) AS remark,
                COUNT(*) AS line_count,
                SUM(ISNULL(d.amount, 0)) AS total_qty
            FROM kc_account_master m
            JOIN kc_account_detail d ON m.id = d.id
            JOIN jc_itemdata i ON d.item_no = i.item_no
            LEFT JOIN cg_supply_info s ON m.client_no = s.client_no
            WHERE {' AND '.join(where)}
            GROUP BY m.id, m.dj_no, m.h_date, m.client_no, s.client_name, m.kd_man, m.remark
            ORDER BY m.h_date DESC, m.id DESC
        """
        rows = self.client.query_dicts(sql, max_rows=limit)
        return [
            {
                "id": _clean(r.get("id")),
                "dj_no": _clean(r.get("dj_no")),
                "bill_date": _clean(r.get("bill_date")),
                "client_no": _clean(r.get("client_no")),
                "supplier_name": _clean(r.get("supplier_name")),
                "maker": _clean(r.get("maker")),
                "remark": _clean(r.get("remark")),
                "line_count": _to_int(r.get("line_count")),
                "total_qty": _to_float(r.get("total_qty")),
            }
            for r in rows
        ]

    def resolve_buyer(
        self,
        stock_no: str = "",
        accept_no: str = "",
        record: int = 1,
        item_no: str = "",
    ) -> str:
        """Read-only lookup of responsible buyer (stock_man) by PO -> receipt -> latest PO for item."""
        po_c = _clean(stock_no)
        acc_c = _clean(accept_no)
        item_c = _clean(item_no)
        rec_i = max(1, _to_int(record, 1))
        jobs: list[dict[str, Any]] = []
        if po_c:
            jobs.append({
                "id": "by_po",
                "max_rows": 1,
                "sql": f"SELECT TOP 1 RTRIM(ISNULL(stock_man,'')) AS stock_man FROM cg_stock_master WHERE RTRIM(stock_no) = {sql_lit(po_c, 10)}",
            })
        if acc_c and not acc_c.upper().startswith("DRILL-"):
            jobs.append({
                "id": "by_acc",
                "max_rows": 1,
                "sql": (
                    "SELECT TOP 1 RTRIM(ISNULL(NULLIF(RTRIM(ISNULL(a.stock_man,'')),''), ISNULL(m.stock_man,''))) AS stock_man "
                    "FROM cg_accept_account a LEFT JOIN cg_stock_master m ON a.stock_no = m.stock_no "
                    f"WHERE RTRIM(a.accept_no) = {sql_lit(acc_c, 10)} AND a.record = {rec_i}"
                ),
            })
        if item_c:
            jobs.append({
                "id": "by_item",
                "max_rows": 1,
                "sql": (
                    "SELECT TOP 1 RTRIM(ISNULL(m.stock_man,'')) AS stock_man "
                    "FROM cg_stock_master m JOIN cg_stock_detail d ON m.stock_no = d.stock_no "
                    f"WHERE RTRIM(d.item_no) = {sql_lit(item_c, 40)} AND RTRIM(ISNULL(m.stock_man,'')) <> '' "
                    "ORDER BY m.stock_date DESC, m.stock_no DESC"
                ),
            })
        if not jobs:
            return ""
        try:
            batch = self.client.query_batch(jobs)
        except Exception as exc:
            _log.warning("resolve_buyer failed (stock_no=%s accept_no=%s item_no=%s): %s", po_c, acc_c, item_c, exc)
            return ""
        for key in ("by_po", "by_acc", "by_item"):
            part = batch.get(key)
            if part and not part.get("ok"):
                _log.warning("resolve_buyer sub-query %s failed: %s", key, part.get("error") or part.get("err"))
                continue
            if part and part.get("ok") and part.get("rows"):
                val = _clean(part["rows"][0][0])
                if val:
                    return val
        return ""

    def resolve_item_type(self, item_no: str) -> str:
        """Resolve jc_itemdata.item_type for an item_no (returns '' on miss/error, logs warning on error)."""
        ino = _clean(item_no)
        if not ino:
            return ""
        try:
            rows = self.client.query_dicts(
                f"SELECT TOP 1 RTRIM(ISNULL(item_type, '')) AS item_type "
                f"FROM jc_itemdata WHERE RTRIM(item_no) = {sql_lit(ino, 40)}",
                max_rows=1,
            )
            if rows and _clean(rows[0].get("item_type")):
                return _clean(rows[0]["item_type"])
        except Exception as exc:
            _log.warning("resolve_item_type failed for %s: %s", ino, exc)
            return ""
        return ""

    # ------------------------------------------------------------------ WRITE 1: accept-new
    def accept_new(
        self,
        po_no: str,
        po_xh: int,
        qty: float,
        delivery_no: str,
        operator_bh: str,
        accept_date: str | None = None,
        remark: str = "",
        allow_over: bool = False,
        commit: bool = False,
        note: str = "",
        session_file: str = "",
    ) -> dict[str, Any]:
        po_c = _clean(po_no)
        xh_i = int(po_xh)
        qty_f = round(float(qty), 4)
        deliv_c = _clean(delivery_no)
        op_c = _clean(operator_bh)
        if not po_c or xh_i <= 0:
            raise SmtOpsError("invalid_po", "采购单号或行号无效")
        if qty_f <= 0:
            raise SmtOpsError("invalid_qty", f"收货数量必须大于 0，当前: {qty_f}")
        if not deliv_c:
            raise SmtOpsError("missing_delivery_no", "供应商送货单号不能为空")
        if not op_c:
            raise SmtOpsError("missing_operator", "个人操作员账号不能为空")

        dt_str = _clean(accept_date) or _dt.date.today().isoformat()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", dt_str):
            raise SmtOpsError("invalid_date", f"日期格式必须为 YYYY-MM-DD: {dt_str}")
        yr = dt_str[:4]

        jobs = [
            {"id": "perm", "perm": {"bh": op_c, "cdbh": ["010718"]}},
            {
                "id": "po",
                "max_rows": 5,
                "sql": f"""
                    SELECT RTRIM(m.stock_no) AS stock_no, d.record AS stock_xh,
                           RTRIM(ISNULL(m.status,'')) AS po_status, RTRIM(ISNULL(d.status,'')) AS line_status,
                           RTRIM(ISNULL(m.client_no,'')) AS client_no, RTRIM(ISNULL(s.client_name,'')) AS supplier_name,
                           RTRIM(ISNULL(m.stock_man,'')) AS stock_man, RTRIM(ISNULL(m.money_code,'')) AS money_code,
                           RTRIM(d.item_no) AS item_no, RTRIM(ISNULL(i.item_name,'')) AS item_name,
                           RTRIM(ISNULL(d.unit, ISNULL(i.unit,''))) AS unit,
                           COALESCE(NULLIF(d.price_tax, 0), NULLIF(d.price, 0), 0) AS price,
                           ISNULL(d.amount, 0) AS po_qty,
                           ISNULL(d.delivery_amount, 0) AS delivered_qty
                    FROM cg_stock_master m
                    JOIN cg_stock_detail d ON m.stock_no = d.stock_no
                    JOIN jc_itemdata i ON d.item_no = i.item_no
                    LEFT JOIN cg_supply_info s ON m.client_no = s.client_no
                    WHERE RTRIM(m.stock_no) = {sql_lit(po_c, 10)} AND d.record = {xh_i}
                """,
            },
            {
                "id": "pend",
                "max_rows": 5,
                "sql": f"""
                    SELECT ISNULL(SUM(ISNULL(should_amount, 0)), 0) AS pend_qty
                    FROM cg_accept_account
                    WHERE RTRIM(stock_no) = {sql_lit(po_c, 10)} AND stock_xh = {xh_i}
                      AND RTRIM(ISNULL(status,'')) IN ('新单', '可入库', '检验')
                      AND ISNULL(should_amount, 0) > 0
                """,
            },
            {
                "id": "dup",
                "max_rows": 5,
                "sql": f"""
                    SELECT TOP 3 RTRIM(accept_no) AS accept_no, record, RTRIM(ISNULL(status,'')) AS status
                    FROM cg_accept_account
                    WHERE RTRIM(stock_no) = {sql_lit(po_c, 10)} AND stock_xh = {xh_i}
                      AND RTRIM(ISNULL(custom2,'')) = {sql_lit(deliv_c, 30)}
                """,
            },
            {
                "id": "seq",
                "max_rows": 5,
                "sql": f"""
                    SELECT ISNULL(MAX(CAST(SUBSTRING(accept_no, 5, 6) AS INT)), 0) + 1 AS next_seq
                    FROM cg_accept_account
                    WHERE SUBSTRING(accept_no, 1, 4) = {sql_lit(yr, 4)}
                      AND LEN(RTRIM(accept_no)) = 10
                      AND SUBSTRING(accept_no, 5, 6) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN
                """,
            },
        ]
        res = self.client.query_batch(jobs)
        if res["perm"].get("noacct") or not res["perm"].get("allowed"):
            raise SmtOpsError(
                "permission_denied",
                f"账号 {op_c} 无 010718(采购收货) 权限",
                {"operator": op_c, "cdbh": "010718"},
            )
        if not res["po"].get("rows"):
            raise SmtOpsError("po_line_not_found", f"未找到采购单行 {po_c}#{xh_i}")
        po = dict(zip(res["po"]["cols"], res["po"]["rows"][0], strict=False))
        if _clean(po["po_status"]) != "已确认":
            raise SmtOpsError(
                "po_not_confirmed",
                f"采购单 {po_c} 当前状态为「{_clean(po['po_status'])}」，须为「已确认」方可收货",
            )
        if _clean(po["line_status"]) in ("已完成", "已取消", "中止", "关闭"):
            raise SmtOpsError("po_line_closed", f"采购单行 {po_c}#{xh_i} 状态为「{_clean(po['line_status'])}」，不可收货")
        if res["dup"].get("rows"):
            dup = dict(zip(res["dup"]["cols"], res["dup"]["rows"][0], strict=False))
            raise SmtOpsError(
                "duplicate_delivery_scan",
                f"送货单 {deliv_c} 对应的 PO {po_c}#{xh_i} 已存在收货记录 {dup['accept_no']}#{dup['record']} ({dup['status']})",
                {"existing": dup},
            )

        po_qty = _to_float(po["po_qty"])
        delivered = _to_float(po["delivered_qty"])
        pend_qty = _to_float(res["pend"]["rows"][0][0]) if res["pend"].get("rows") else 0.0
        remaining = round(po_qty - delivered - pend_qty, 4)
        if qty_f > remaining and not allow_over:
            raise SmtOpsError(
                "over_delivery_blocked",
                f"本次实收 {qty_f} 超过 PO 剩余可收数 {remaining}（订购 {po_qty} / 已入 {delivered} / 在检 {pend_qty}）；请转「超短装异常」或经采购审批",
                {
                    "po_no": po_c,
                    "po_xh": xh_i,
                    "item_no": _clean(po["item_no"]),
                    "item_name": _clean(po.get("item_name")),
                    "supplier_name": _clean(po.get("supplier_name")),
                    "buyer": _clean(po.get("stock_man")),
                    "delivery_no": deliv_c,
                    "po_qty": po_qty,
                    "delivered_qty": delivered,
                    "pending_qty": pend_qty,
                    "remaining_qty": remaining,
                    "max_allowed": max(0.0, remaining),
                    "requested_qty": qty_f,
                    "qty": qty_f,
                },
            )

        next_seq = _to_int(res["seq"]["rows"][0][0], 1) if res["seq"].get("rows") else 1
        preview_accept_no = f"{yr}{next_seq:06d}"
        price = _to_float(po["price"])
        money = round(price * qty_f, 2)
        item_no = _clean(po["item_no"])

        sql_stmts = [
            "DECLARE @accept_no CHAR(10)",
            f"SELECT @accept_no = {sql_lit(yr, 4)} + RIGHT('000000' + CAST(ISNULL(MAX(CAST(SUBSTRING(accept_no,5,6) AS INT)),0) + 1 AS VARCHAR(6)), 6) "
            f"FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
            f"WHERE SUBSTRING(accept_no,1,4) = {sql_lit(yr, 4)} AND LEN(RTRIM(accept_no)) = 10 AND SUBSTRING(accept_no,5,6) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
            (
                "INSERT INTO cg_accept_account ("
                "accept_no, record, client_no, stock_no, stock_xh, accept_date, item_no, unit, price, money_code, "
                "should_amount, fact_amount, refuse_amount, amount, money, "
                "check_info, check_man, check_date, check_result, store_no, store_man, stock_man, invoice_bz, status, remark, custom2"
                ") VALUES ("
                f"@accept_no, 1, {sql_lit(po['client_no'], 20)}, {sql_lit(po_c, 10)}, {xh_i}, {sql_lit(dt_str, 10)}, "
                f"{sql_lit(item_no, 40)}, {sql_lit(po['unit'], 10)}, {sql_num(price, 6)}, {sql_lit(po['money_code'], 10)}, "
                f"{sql_num(qty_f, 4)}, {sql_num(qty_f, 4)}, 0, {sql_num(qty_f, 4)}, {sql_num(money, 2)}, "
                f"'', '', NULL, 'n', {sql_lit(self.warehouse, 10)}, '', {sql_lit(po['stock_man'], 10)}, 'n', '新单', "
                f"{sql_lit(remark or ('PDA扫码收货:' + op_c), 60)}, {sql_lit(deliv_c, 30)}"
                ")"
            ),
            "SELECT RTRIM(@accept_no) AS created_accept_no",
        ]
        sql_batch = "\n".join(sql_stmts)
        smt_payload = {
            "po_no": po_c,
            "po_xh": xh_i,
            "qty": qty_f,
            "delivery_no": _truncate_gbk(deliv_c, 30),
            "accept_date": dt_str,
            "warehouse": self.warehouse,
            "client_no": _clean(po["client_no"]),
            "item_no": item_no,
            "unit": _clean(po["unit"]),
            "price": price,
            "money": money,
            "money_code": _clean(po["money_code"]) or "RMB",
            "stock_man": _clean(po["stock_man"]),
            "remark": _truncate_gbk(remark or ("PDA扫码收货:" + op_c), 60),
            "allow_over": bool(allow_over),
        }
        result: dict[str, Any] = {
            "ok": True,
            "action": "accept_new",
            "mode": "commit" if commit else "dry_run",
            "accept_no": preview_accept_no,
            "preview_accept_no": preview_accept_no,
            "record": 1,
            "po_no": po_c,
            "po_xh": xh_i,
            "stock_no": po_c,
            "stock_xh": xh_i,
            "stock_man": _clean(po["stock_man"]),
            "item_no": item_no,
            "item_name": _clean(po["item_name"]),
            "client_no": _clean(po["client_no"]),
            "supplier_name": _clean(po["supplier_name"]),
            "delivery_no": deliv_c,
            "qty": qty_f,
            "price": price,
            "money": money,
            "remaining_after": round(remaining - qty_f, 4),
            "operator_bh": op_c,
            "sql_preview": sql_batch,
            "smt_command": "smt-accept-new",
            "smt_payload": smt_payload,
        }
        if commit:
            if self._custom_commit_runner is not None:
                exec_res = self._custom_commit_runner(sql_batch, self.db, note, session_file)
            else:
                exec_res = self.smt_runner("smt-accept-new", smt_payload, self.db, note, session_file)
            result["commit_result"] = exec_res
            created_acc = _extract_created_id(
                exec_res.get("stdout", ""),
                "created_accept_no",
                r"20\d{8}",
                sentinel_prefix="NUVO_SMT_ACCEPT",
            )
            if not created_acc:
                raise SmtOpsError(
                    "created_id_parse_failed",
                    "ERP 收货单提交后未能从回显中解析出真实收货单号，为防止单号错绑已中止流程，请核对 ERP 后再操作",
                    {"preview_accept_no": preview_accept_no, "stdout": (exec_res.get("stdout") or "")[:400]},
                )
            result["accept_no"] = created_acc
        _append_write_log({
            "ts": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "action": "accept_new",
            "mode": result["mode"],
            "operator_bh": op_c,
            "po_no": po_c,
            "po_xh": xh_i,
            "item_no": item_no,
            "qty": qty_f,
            "delivery_no": deliv_c,
            "accept_no": result["accept_no"],
            "preview_accept_no": preview_accept_no,
            "note": _clean(note),
        })
        return result

    def resolve_accept_client_no(self, accept_no: str, record: int = 1) -> str:
        """Read-only lookup of cg_accept_account.client_no for legacy flow rows missing client_no."""
        acc_c = _clean(accept_no)
        rec_i = int(record or 1)
        if not acc_c:
            return ""
        try:
            rows = self.client.query_dicts(
                f"SELECT TOP 1 RTRIM(ISNULL(client_no,'')) AS client_no "
                f"FROM cg_accept_account WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {rec_i}",
                max_rows=1,
            )
            return _clean(rows[0].get("client_no")) if rows else ""
        except Exception as exc:
            _log.warning("resolve_accept_client_no failed for %s#%s: %s", acc_c, rec_i, exc)
            return ""

    def accept_batch(
        self,
        items: Sequence[dict[str, Any]],
        delivery_no: str,
        operator_bh: str,
        accept_date: str | None = None,
        remark: str = "",
        allow_over: bool = False,
        commit: bool = False,
        note: str = "",
        session_file: str = "",
    ) -> dict[str, Any]:
        """Receive 1..50 PO lines from the same supplier and delivery note under ONE accept_no."""
        deliv_c = _clean(delivery_no)
        op_c = _clean(operator_bh)
        if not deliv_c:
            raise SmtOpsError("missing_delivery_no", "供应商送货单号不能为空")
        if not op_c:
            raise SmtOpsError("missing_operator", "个人操作员账号不能为空")
        raw_items = list(items or [])
        if not raw_items or len(raw_items) > 200:
            raise SmtOpsError("invalid_batch", f"批量收货扫描盘数须为 1~200 盘，当前: {len(raw_items)}")

        dt_str = _clean(accept_date) or _dt.date.today().isoformat()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", dt_str):
            raise SmtOpsError("invalid_date", f"日期格式必须为 YYYY-MM-DD: {dt_str}")
        yr = dt_str[:4]

        parsed_lines: list[dict[str, Any]] = []
        merged_by_key: dict[tuple[str, int], dict[str, Any]] = {}
        for idx, entry in enumerate(raw_items, 1):
            po_c = _clean(entry.get("stock_no") or entry.get("po_no"))
            xh_i = int(entry.get("stock_xh") or entry.get("po_xh") or 0)
            qty_f = round(float(entry.get("qty") or 0), 4)
            try:
                reel_i = max(1, int(entry.get("reels") or entry.get("reel_count") or 1))
            except (TypeError, ValueError):
                reel_i = 1
            rmk_c = _clean(entry.get("remark") or "")
            if not po_c or xh_i <= 0:
                raise SmtOpsError("invalid_po", f"第 {idx} 行采购单号或行号无效")
            if qty_f <= 0:
                raise SmtOpsError("invalid_qty", f"第 {idx} 行收货数量必须大于 0，当前: {qty_f}")
            key = (po_c, xh_i)
            if key in merged_by_key:
                existing = merged_by_key[key]
                existing["qty"] = round(existing["qty"] + qty_f, 4)
                existing["reel_count"] += reel_i
                if rmk_c and rmk_c not in existing["remarks"]:
                    existing["remarks"].append(rmk_c)
            else:
                ln = {
                    "idx": len(parsed_lines) + 1,
                    "po_no": po_c,
                    "po_xh": xh_i,
                    "qty": qty_f,
                    "reel_count": reel_i,
                    "remarks": [rmk_c] if rmk_c else [],
                }
                merged_by_key[key] = ln
                parsed_lines.append(ln)
        if len(parsed_lines) > 50:
            raise SmtOpsError("invalid_batch", f"批量收货合并后采购单行数须为 1~50 行，当前: {len(parsed_lines)}")
        for ln in parsed_lines:
            ln["remark"] = "；".join(ln["remarks"])
        total_reels = sum(ln["reel_count"] for ln in parsed_lines)

        jobs: list[dict[str, Any]] = [
            {"id": "perm", "perm": {"bh": op_c, "cdbh": ["010718"]}},
            {
                "id": "seq",
                "max_rows": 5,
                "sql": f"""
                    SELECT ISNULL(MAX(CAST(SUBSTRING(accept_no, 5, 6) AS INT)), 0) + 1 AS next_seq
                    FROM cg_accept_account
                    WHERE SUBSTRING(accept_no, 1, 4) = {sql_lit(yr, 4)}
                      AND LEN(RTRIM(accept_no)) = 10
                      AND SUBSTRING(accept_no, 5, 6) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN
                """,
            },
        ]
        for ln in parsed_lines:
            i, po_c, xh_i = ln["idx"], ln["po_no"], ln["po_xh"]
            jobs.append({
                "id": f"po_{i}",
                "max_rows": 2,
                "sql": f"""
                    SELECT RTRIM(m.stock_no) AS stock_no, d.record AS stock_xh,
                           RTRIM(ISNULL(m.status,'')) AS po_status, RTRIM(ISNULL(d.status,'')) AS line_status,
                           RTRIM(ISNULL(m.client_no,'')) AS client_no, RTRIM(ISNULL(s.client_name,'')) AS supplier_name,
                           RTRIM(ISNULL(m.stock_man,'')) AS stock_man, RTRIM(ISNULL(m.money_code,'')) AS money_code,
                           RTRIM(d.item_no) AS item_no, RTRIM(ISNULL(i.item_name,'')) AS item_name,
                           RTRIM(ISNULL(i.xhgg,'')) AS item_spec,
                           RTRIM(ISNULL(d.unit, ISNULL(i.unit,''))) AS unit,
                           COALESCE(NULLIF(d.price_tax, 0), NULLIF(d.price, 0), 0) AS price,
                           ISNULL(d.amount, 0) AS po_qty,
                           ISNULL(d.delivery_amount, 0) AS delivered_qty
                    FROM cg_stock_master m
                    JOIN cg_stock_detail d ON m.stock_no = d.stock_no
                    JOIN jc_itemdata i ON d.item_no = i.item_no
                    LEFT JOIN cg_supply_info s ON m.client_no = s.client_no
                    WHERE RTRIM(m.stock_no) = {sql_lit(po_c, 10)} AND d.record = {xh_i}
                """,
            })
            jobs.append({
                "id": f"pend_{i}",
                "max_rows": 2,
                "sql": f"""
                    SELECT ISNULL(SUM(ISNULL(should_amount, 0)), 0) AS pend_qty
                    FROM cg_accept_account
                    WHERE RTRIM(stock_no) = {sql_lit(po_c, 10)} AND stock_xh = {xh_i}
                      AND RTRIM(ISNULL(status,'')) IN ('新单', '可入库', '检验')
                      AND ISNULL(should_amount, 0) > 0
                """,
            })
            jobs.append({
                "id": f"dup_{i}",
                "max_rows": 3,
                "sql": f"""
                    SELECT TOP 3 RTRIM(accept_no) AS accept_no, record, RTRIM(ISNULL(status,'')) AS status
                    FROM cg_accept_account
                    WHERE RTRIM(stock_no) = {sql_lit(po_c, 10)} AND stock_xh = {xh_i}
                      AND RTRIM(ISNULL(custom2,'')) = {sql_lit(deliv_c, 30)}
                """,
            })

        res = self.client.query_batch(jobs)
        if res["perm"].get("noacct") or not res["perm"].get("allowed"):
            raise SmtOpsError(
                "permission_denied",
                f"账号 {op_c} 无 010718(采购收货) 权限",
                {"operator": op_c, "cdbh": "010718"},
            )

        clients: set[str] = set()
        supplier_name = ""
        records: list[dict[str, Any]] = []
        payload_lines: list[dict[str, Any]] = []
        insert_stmts: list[str] = []
        default_rmk = _truncate_gbk(remark or ("PDA批量收货:" + op_c), 60)

        for ln in parsed_lines:
            i, po_c, xh_i, qty_f = ln["idx"], ln["po_no"], ln["po_xh"], ln["qty"]
            po_job = res[f"po_{i}"]
            if not po_job.get("rows"):
                raise SmtOpsError("po_line_not_found", f"未找到采购单行 {po_c}#{xh_i}")
            po = dict(zip(po_job["cols"], po_job["rows"][0], strict=False))
            if _clean(po["po_status"]) != "已确认":
                raise SmtOpsError(
                    "po_not_confirmed",
                    f"采购单 {po_c} 当前状态为「{_clean(po['po_status'])}」，须为「已确认」方可收货",
                )
            if _clean(po["line_status"]) in ("已完成", "已取消", "中止", "关闭"):
                raise SmtOpsError("po_line_closed", f"采购单行 {po_c}#{xh_i} 状态为「{_clean(po['line_status'])}」，不可收货")
            if res[f"dup_{i}"].get("rows"):
                dup = dict(zip(res[f"dup_{i}"]["cols"], res[f"dup_{i}"]["rows"][0], strict=False))
                raise SmtOpsError(
                    "duplicate_delivery_scan",
                    f"送货单 {deliv_c} 对应的 PO {po_c}#{xh_i} 已存在收货记录 {dup['accept_no']}#{dup['record']} ({dup['status']})",
                    {"existing": dup},
                )
            cno = _clean(po["client_no"])
            clients.add(cno)
            if len(clients) > 1:
                raise SmtOpsError(
                    "mixed_suppliers_blocked",
                    "同一张收货流水单只能合并同一供应商的物料，请拆分为不同送货单分别提交",
                    {"clients": sorted(clients)},
                )
            if not supplier_name:
                supplier_name = _clean(po["supplier_name"])

            po_qty = _to_float(po["po_qty"])
            delivered = _to_float(po["delivered_qty"])
            pend_qty = _to_float(res[f"pend_{i}"]["rows"][0][0]) if res[f"pend_{i}"].get("rows") else 0.0
            remaining = round(po_qty - delivered - pend_qty, 4)
            if qty_f > remaining and not allow_over:
                raise SmtOpsError(
                    "over_delivery_blocked",
                    f"第 {i} 行 {po_c}#{xh_i} 本次实收 {qty_f} 超过 PO 剩余可收数 {remaining}",
                    {
                        "po_no": po_c,
                        "po_xh": xh_i,
                        "item_no": _clean(po["item_no"]),
                        "item_name": _clean(po.get("item_name")),
                        "supplier_name": _clean(po.get("supplier_name")),
                        "buyer": _clean(po.get("stock_man")),
                        "delivery_no": deliv_c,
                        "po_qty": po_qty,
                        "delivered_qty": delivered,
                        "pending_qty": pend_qty,
                        "remaining_qty": remaining,
                        "max_allowed": max(0.0, remaining),
                        "requested_qty": qty_f,
                        "qty": qty_f,
                    },
                )
            price = _to_float(po["price"])
            money = round(price * qty_f, 2)
            item_no = _clean(po["item_no"])
            ln_rmk = _truncate_gbk(ln["remark"] or default_rmk, 60)
            payload_lines.append({
                "record": i,
                "po_no": po_c,
                "po_xh": xh_i,
                "qty": qty_f,
                "client_no": cno,
                "item_no": item_no,
                "unit": _clean(po["unit"]),
                "price": price,
                "money": money,
                "money_code": _clean(po["money_code"]) or "RMB",
                "stock_man": _clean(po["stock_man"]),
                "remark": ln_rmk,
            })
            insert_stmts.append(
                "INSERT INTO cg_accept_account ("
                "accept_no, record, client_no, stock_no, stock_xh, accept_date, item_no, unit, price, money_code, "
                "should_amount, fact_amount, refuse_amount, amount, money, "
                "check_info, check_man, check_date, check_result, store_no, store_man, stock_man, invoice_bz, status, remark, custom2"
                ") VALUES ("
                f"@accept_no, {i}, {sql_lit(cno, 20)}, {sql_lit(po_c, 10)}, {xh_i}, {sql_lit(dt_str, 10)}, "
                f"{sql_lit(item_no, 40)}, {sql_lit(po['unit'], 10)}, {sql_num(price, 6)}, {sql_lit(po['money_code'], 10)}, "
                f"{sql_num(qty_f, 4)}, {sql_num(qty_f, 4)}, 0, {sql_num(qty_f, 4)}, {sql_num(money, 2)}, "
                f"'', '', NULL, 'n', {sql_lit(self.warehouse, 10)}, '', {sql_lit(po['stock_man'], 10)}, 'n', '新单', "
                f"{sql_lit(ln_rmk, 60)}, {sql_lit(deliv_c, 30)}"
                ")"
            )
            records.append({
                "record": i,
                "po_no": po_c,
                "po_xh": xh_i,
                "stock_no": po_c,
                "stock_xh": xh_i,
                "stock_man": _clean(po["stock_man"]),
                "item_no": item_no,
                "item_name": _clean(po["item_name"]),
                "item_spec": _clean(po.get("item_spec") or ""),
                "client_no": cno,
                "supplier_name": _clean(po["supplier_name"]),
                "qty": qty_f,
                "reel_count": ln["reel_count"],
                "price": price,
                "money": money,
                "remaining_after": round(remaining - qty_f, 4),
            })

        client_no = next(iter(clients))
        next_seq = _to_int(res["seq"]["rows"][0][0], 1) if res["seq"].get("rows") else 1
        preview_accept_no = f"{yr}{next_seq:06d}"

        sql_stmts = [
            "DECLARE @accept_no CHAR(10)",
            f"SELECT @accept_no = {sql_lit(yr, 4)} + RIGHT('000000' + CAST(ISNULL(MAX(CAST(SUBSTRING(accept_no,5,6) AS INT)),0) + 1 AS VARCHAR(6)), 6) "
            f"FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
            f"WHERE SUBSTRING(accept_no,1,4) = {sql_lit(yr, 4)} AND LEN(RTRIM(accept_no)) = 10 AND SUBSTRING(accept_no,5,6) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
            *insert_stmts,
            "SELECT RTRIM(@accept_no) AS created_accept_no",
        ]
        sql_batch = "\n".join(sql_stmts)
        smt_payload = {
            "delivery_no": _truncate_gbk(deliv_c, 30),
            "accept_date": dt_str,
            "warehouse": self.warehouse,
            "client_no": client_no,
            "remark": default_rmk,
            "allow_over": bool(allow_over),
            "lines": payload_lines,
        }
        result: dict[str, Any] = {
            "ok": True,
            "action": "accept_batch",
            "mode": "commit" if commit else "dry_run",
            "accept_no": preview_accept_no,
            "preview_accept_no": preview_accept_no,
            "client_no": client_no,
            "supplier_name": supplier_name,
            "delivery_no": deliv_c,
            "line_count": len(records),
            "reel_count": total_reels,
            "input_count": len(raw_items),
            "records": records,
            "operator_bh": op_c,
            "sql_preview": sql_batch,
            "smt_command": "smt-accept-batch",
            "smt_payload": smt_payload,
        }
        if commit:
            if self._custom_commit_runner is not None:
                exec_res = self._custom_commit_runner(sql_batch, self.db, note, session_file)
            else:
                exec_res = self.smt_runner("smt-accept-batch", smt_payload, self.db, note, session_file)
            result["commit_result"] = exec_res
            created_acc = _extract_created_id(
                exec_res.get("stdout", ""),
                "created_accept_no",
                r"20\d{8}",
                sentinel_prefix="NUVO_SMT_ACCEPT",
            )
            if not created_acc:
                raise SmtOpsError(
                    "created_id_parse_failed",
                    "ERP 批量收货提交后未能从回显中解析出真实收货单号，请核对 ERP 后再操作",
                    {"preview_accept_no": preview_accept_no, "stdout": (exec_res.get("stdout") or "")[:400]},
                )
            result["accept_no"] = created_acc
        _append_write_log({
            "ts": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "action": "accept_batch",
            "mode": result["mode"],
            "operator_bh": op_c,
            "delivery_no": deliv_c,
            "client_no": client_no,
            "line_count": len(records),
            "reel_count": total_reels,
            "accept_no": result["accept_no"],
            "preview_accept_no": preview_accept_no,
            "note": _clean(note),
        })
        return result

    def check_accept_line_editable(self, accept_no: str, record: int = 1) -> dict[str, Any]:
        """Read-only check whether an ERP cg_accept_account row can still receive an IQC decision."""
        acc_c = _clean(accept_no)
        rec_i = int(record or 1)
        if not acc_c or rec_i <= 0:
            return {"editable": False, "code": "invalid_accept", "message": "收货单号或行号无效"}
        res = self.client.query_batch([
            {
                "id": "acc",
                "max_rows": 5,
                "sql": (
                    "SELECT RTRIM(accept_no) AS accept_no, record, RTRIM(ISNULL(status,'')) AS status, "
                    "RTRIM(ISNULL(check_result,'')) AS check_result "
                    f"FROM cg_accept_account WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {rec_i}"
                ),
            },
            {
                "id": "dup1001",
                "max_rows": 5,
                "sql": (
                    "SELECT RTRIM(d.id) AS id, RTRIM(m.status) AS status "
                    "FROM kc_account_detail d JOIN kc_account_master m ON d.id = m.id "
                    f"WHERE RTRIM(d.plan_no) = {sql_lit(acc_c, 10)} AND d.plan_xh = {rec_i} AND m.event_no = '1001'"
                ),
            },
        ])
        if not res["acc"].get("ok") or not res["acc"].get("rows"):
            return {"editable": False, "code": "accept_not_found", "message": f"ERP 中未找到收货行 {acc_c}#{rec_i}"}
        acc = dict(zip(res["acc"]["cols"], res["acc"]["rows"][0], strict=False))
        st = _clean(acc.get("status"))
        if st in ("已入库", "已审核"):
            return {"editable": False, "code": "already_finalized", "message": f"ERP 收货行 {acc_c}#{rec_i} 已为 {st}，不可修改 IQC 判定"}
        if st == "检验":
            return {"editable": False, "code": "erp_rejected", "message": f"ERP 收货行 {acc_c}#{rec_i} 已在桌面判为检验不合格"}
        if not res["dup1001"].get("ok"):
            return {"editable": False, "code": "erp_query_failed", "message": "无法校验 ERP 1001 关联状态，请重试"}
        if res["dup1001"].get("rows"):
            l_id = _clean(res["dup1001"]["rows"][0][0])
            return {"editable": False, "code": "already_putaway", "message": f"ERP 收货行 {acc_c}#{rec_i} 已关联入库单 {l_id}，不可修改 IQC 判定"}
        return {"editable": True, "status": st, "check_result": _clean(acc.get("check_result")).lower()}

    # ------------------------------------------------------------------ WRITE 2: accept-qc-pass
    def accept_qc_pass(
        self,
        accept_no: str,
        record: int,
        result: str,
        pass_qty: float,
        reject_qty: float,
        check_man: str,
        check_info: str = "",
        qms_record_no: str = "",
        operator_bh: str = "agent001",
        commit: bool = False,
        note: str = "",
        session_file: str = "",
    ) -> dict[str, Any]:
        acc_c = _clean(accept_no)
        rec_i = int(record)
        res_c = _clean(result).lower()
        pass_f = round(float(pass_qty), 4)
        rej_f = round(float(reject_qty), 4)
        if not acc_c or rec_i <= 0:
            raise SmtOpsError("invalid_accept", "收货单号或行号无效")
        if res_c not in ("pass", "reject"):
            raise SmtOpsError("invalid_qc_result", "检验结果仅支持 pass 或 reject")
        if pass_f < 0 or rej_f < 0 or (pass_f == 0 and rej_f == 0):
            raise SmtOpsError("invalid_qc_qty", f"合格数({pass_f})与拒收数({rej_f})非法")

        jobs = [
            {"id": "perm", "perm": {"bh": _clean(operator_bh), "cdbh": ["010719"]}},
            {
                "id": "acc",
                "max_rows": 5,
                "sql": f"""
                    SELECT RTRIM(accept_no) AS accept_no, record, RTRIM(item_no) AS item_no,
                           ISNULL(price, 0) AS price, ISNULL(should_amount, 0) AS should_amount,
                           RTRIM(ISNULL(status,'')) AS status, RTRIM(ISNULL(check_result,'')) AS check_result,
                           RTRIM(ISNULL(check_info,'')) AS check_info, RTRIM(ISNULL(stock_no,'')) AS stock_no
                    FROM cg_accept_account
                    WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {rec_i}
                """,
            },
        ]
        res = self.client.query_batch(jobs)
        if res["perm"].get("noacct") or not res["perm"].get("allowed"):
            raise SmtOpsError("permission_denied", f"账号 {operator_bh} 无 010719(收货检验) 权限")
        if not res["acc"].get("rows"):
            raise SmtOpsError("accept_not_found", f"未找到收货单行 {acc_c}#{rec_i}")
        acc = dict(zip(res["acc"]["cols"], res["acc"]["rows"][0], strict=False))
        cur_status = _clean(acc["status"])
        cur_cr = _clean(acc["check_result"]).lower()
        cur_info = _clean(acc["check_info"])

        if cur_status in ("已入库", "已审核"):
            return {
                "ok": True,
                "action": "accept_qc_pass",
                "mode": "noop",
                "noop_reason": f"already_finalized:{cur_status}",
                "accept_no": acc_c,
                "record": rec_i,
            }
        # Idempotent guard: already synced with same result & QMS record
        target_status = "可入库" if res_c == "pass" else "检验"
        target_cr = "y" if res_c == "pass" else "n"
        qms_tag = f"QMS:{_clean(qms_record_no)}" if _clean(qms_record_no) else ""
        if cur_status == target_status and cur_cr == target_cr and (not qms_tag or qms_tag in cur_info):
            return {
                "ok": True,
                "action": "accept_qc_pass",
                "mode": "noop",
                "noop_reason": "already_synced",
                "accept_no": acc_c,
                "record": rec_i,
            }

        info_text = " ".join(x for x in [qms_tag, _clean(check_info)] if x) or ("合格放行" if res_c == "pass" else "不合格退货")
        price = _to_float(acc["price"])
        money = round(price * pass_f, 2)
        sql_batch = (
            f"UPDATE cg_accept_account SET "
            f"status = {sql_lit(target_status, 10)}, "
            f"check_result = {sql_lit(target_cr, 10)}, "
            f"fact_amount = {sql_num(pass_f, 4)}, "
            f"refuse_amount = {sql_num(rej_f, 4)}, "
            f"amount = {sql_num(pass_f, 4)}, "
            f"money = {sql_num(money, 2)}, "
            f"check_man = {sql_lit(_clean(check_man) or 'QMS', 10)}, "
            f"check_date = GETDATE(), "
            f"check_info = {sql_lit(info_text, 60)} "
            f"WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {rec_i} "
            f"AND RTRIM(ISNULL(status,'')) NOT IN ('已入库', '已审核')\n"
            f"SELECT RTRIM(accept_no) AS accept_no, record, RTRIM(status) AS status, RTRIM(check_result) AS check_result "
            f"FROM cg_accept_account WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {rec_i}"
        )
        out: dict[str, Any] = {
            "ok": True,
            "action": "accept_qc_pass",
            "mode": "commit" if commit else "dry_run",
            "accept_no": acc_c,
            "record": rec_i,
            "item_no": _clean(acc["item_no"]),
            "target_status": target_status,
            "check_result": target_cr,
            "pass_qty": pass_f,
            "reject_qty": rej_f,
            "check_info": info_text,
            "sql_preview": sql_batch,
        }
        if commit:
            out["commit_result"] = self.commit_runner(sql_batch, self.db, note, session_file)
        _append_write_log({
            "ts": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "action": "accept_qc_pass",
            "mode": out["mode"],
            "operator_bh": _clean(operator_bh),
            "accept_no": acc_c,
            "record": rec_i,
            "result": res_c,
            "pass_qty": pass_f,
            "reject_qty": rej_f,
            "qms_record_no": _clean(qms_record_no),
            "note": _clean(note),
        })
        return out

    # ------------------------------------------------------------------ WRITE 3: accept-to-1001
    def accept_to_1001(
        self,
        accept_no: str,
        records: Sequence[int],
        location_map: dict[int, str],
        operator_bh: str,
        dj_no: str = "",
        remark: str = "",
        allow_loc_mismatch: bool = False,
        allow_local_iqc_pass: bool = False,
        iqc_inspector: str = "",
        iqc_note: str = "",
        qty_map: dict[int, float] | None = None,
        qty_mode: str = "exact",
        qty_reason: str = "",
        commit: bool = False,
        note: str = "",
        session_file: str = "",
    ) -> dict[str, Any]:
        acc_c = _clean(accept_no)
        op_c = _clean(operator_bh)
        rec_list = sorted({int(r) for r in records if int(r) > 0})
        qty_mode_norm = (_clean(qty_mode) or "exact").lower()
        qty_reason_c = _clean(qty_reason)
        if qty_mode_norm not in ("exact", "split", "adjust"):
            raise SmtOpsError("invalid_qty_mode", f"不支持的上架数量模式: {qty_mode}")
        if not acc_c or not rec_list:
            raise SmtOpsError("invalid_args", "收货单号或行号列表不能为空")
        if allow_local_iqc_pass and len(rec_list) != 1:
            raise SmtOpsError("single_record_required", "启用本地 IQC 放行晋升时，仅允许单行上架提交")
        if (qty_map or qty_mode_norm != "exact") and len(rec_list) != 1:
            raise SmtOpsError("single_record_required", "调整数量或分批上架时，仅允许单行提交")
        if not op_c:
            raise SmtOpsError("missing_operator", "个人操作员账号不能为空")

        yr = _dt.date.today().strftime("%Y")
        today_str = _dt.date.today().isoformat()
        rec_csv = ",".join(str(r) for r in rec_list)
        jobs = [
            {"id": "perm", "perm": {"bh": op_c, "cdbh": ["011001"]}},
            {
                "id": "op",
                "max_rows": 5,
                "sql": f"SELECT RTRIM(yhbh) AS yhbh, RTRIM(ISNULL(yhmc,'')) AS yhmc FROM xt_yh WHERE RTRIM(yhbh) = {sql_lit(op_c, 20)}",
            },
            {
                "id": "acc",
                "max_rows": 100,
                "sql": f"""
                    SELECT RTRIM(a.accept_no) AS accept_no, a.record, RTRIM(ISNULL(a.client_no,'')) AS client_no,
                           RTRIM(ISNULL(a.stock_no,'')) AS stock_no, ISNULL(a.stock_xh, 0) AS stock_xh,
                           RTRIM(a.item_no) AS item_no, ISNULL(a.price, 0) AS price,
                           ISNULL(a.should_amount, 0) AS should_amount,
                           ISNULL(a.fact_amount, 0) AS fact_amount,
                           ISNULL(a.refuse_amount, 0) AS refuse_amount,
                           ISNULL(a.amount, 0) AS amount, ISNULL(a.money, 0) AS money,
                           RTRIM(ISNULL(a.status,'')) AS status, RTRIM(ISNULL(a.check_result,'')) AS check_result,
                           RTRIM(ISNULL(a.check_man,'')) AS check_man,
                           CONVERT(varchar(19), a.check_date, 120) AS check_date,
                           RTRIM(ISNULL(a.check_info,'')) AS check_info,
                           RTRIM(ISNULL(a.remark,'')) AS acc_remark,
                           RTRIM(ISNULL(a.custom2,'')) AS delivery_no,
                           RTRIM(ISNULL(s.client_name,'')) AS supplier_name,
                           RTRIM(ISNULL(m.dept_no,'0111')) AS dept_no,
                           RTRIM(ISNULL(m.stock_man,'')) AS stock_man,
                           ISNULL(sd.amount, -1) AS po_qty,
                           ISNULL(sd.delivery_amount, 0) AS po_delivered_qty
                    FROM cg_accept_account a
                    LEFT JOIN cg_stock_master m ON a.stock_no = m.stock_no
                    LEFT JOIN cg_stock_detail sd ON sd.stock_no = a.stock_no AND sd.record = a.stock_xh
                    LEFT JOIN cg_supply_info s ON a.client_no = s.client_no
                    WHERE RTRIM(a.accept_no) = {sql_lit(acc_c, 10)} AND a.record IN ({rec_csv})
                    ORDER BY a.record ASC
                """,
            },
            {
                "id": "dup1001",
                "max_rows": 50,
                "sql": f"""
                    SELECT RTRIM(d.id) AS id, d.plan_xh, RTRIM(m.status) AS status
                    FROM kc_account_detail d JOIN kc_account_master m ON d.id = m.id
                    WHERE RTRIM(d.plan_no) = {sql_lit(acc_c, 10)} AND d.plan_xh IN ({rec_csv}) AND m.event_no = '1001'
                """,
            },
            {
                "id": "seq",
                "max_rows": 5,
                "sql": f"""
                    SELECT ISNULL(MAX(CAST(SUBSTRING(id, 6, 5) AS INT)), 0) + 1 AS next_seq
                    FROM kc_account_master
                    WHERE id LIKE {sql_lit('s' + yr + '%', 10)} AND LEN(RTRIM(id)) = 10 AND SUBSTRING(id, 6, 5) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN
                """,
            },
        ]
        res = self.client.query_batch(jobs)
        if res["perm"].get("noacct") or not res["perm"].get("allowed"):
            raise SmtOpsError("permission_denied", f"账号 {op_c} 无 011001(采购收货入库) 权限")
        if not res["acc"].get("rows"):
            raise SmtOpsError("accept_not_found", f"未找到收货单 {acc_c} 指定行 {rec_list}")

        acc_rows = [dict(zip(res["acc"]["cols"], r, strict=False)) for r in res["acc"]["rows"]]
        if len(acc_rows) != len(rec_list):
            found = {int(r["record"]) for r in acc_rows}
            raise SmtOpsError("accept_lines_missing", f"收货单 {acc_c} 缺少行: {sorted(set(rec_list) - found)}")
        if res["dup1001"].get("rows"):
            dups = [dict(zip(res["dup1001"]["cols"], r, strict=False)) for r in res["dup1001"]["rows"]]
            raise SmtOpsError(
                "duplicate_1001_blocked",
                f"收货单 {acc_c} 已有对应 1001 入库单，禁止重复生成: {dups}",
                {"existing": dups},
            )

        # Validate every line status + single-location guard on kc_kczz
        item_lits = ",".join(sql_lit(_clean(r["item_no"]), 40) for r in acc_rows)
        loc_rows = self.client.query_dicts(
            f"SELECT RTRIM(item_no) AS item_no, RTRIM(ISNULL(location,'')) AS location, ISNULL(amount_now,0) AS amount_now "
            f"FROM kc_kczz WHERE warehouse = {sql_lit(self.warehouse, 20)} AND item_no IN ({item_lits})",
            max_rows=200,
        )
        locs_by_item: dict[str, list[str]] = {}
        for lr in loc_rows:
            locs_by_item.setdefault(_clean(lr["item_no"]), []).append(_clean(lr["location"]))

        warnings: list[str] = []
        clients = set()
        stock_nos = set()
        prepared_lines: list[dict[str, Any]] = []
        promote_recs: list[int] = []
        for idx, row in enumerate(acc_rows, 1):
            rec_i = _to_int(row["record"])
            item_no = _clean(row["item_no"])
            st = _clean(row["status"])
            cr = _clean(row["check_result"]).lower()
            if st in ("已入库", "已审核"):
                raise SmtOpsError(
                    "already_finalized",
                    f"收货行 {acc_c}#{rec_i} ({item_no}) 已为 {st}，不可重复生成 1001 入库单",
                )
            if st == "检验":
                raise SmtOpsError(
                    "iqc_rejected",
                    f"收货行 {acc_c}#{rec_i} ({item_no}) 当前 status=检验(不合格)，禁止上架入库",
                )
            if allow_local_iqc_pass:
                if st == "新单":
                    promote_recs.append(rec_i)
                elif st != "可入库" or cr != "y":
                    raise SmtOpsError(
                        "iqc_not_passed",
                        f"收货行 {acc_c}#{rec_i} ({item_no}) 当前 status={st}, check_result={cr}，状态异常不可上架入库",
                    )
            elif st != "可入库" or cr != "y":
                raise SmtOpsError(
                    "iqc_not_passed",
                    f"收货行 {acc_c}#{rec_i} ({item_no}) 当前 status={st}, check_result={cr}，必须经 IQC 放行(可入库/y)方可上架入库",
                )
            orig_amt = _to_float(row["amount"])
            if orig_amt <= 0 and allow_local_iqc_pass and st == "新单":
                orig_amt = _to_float(row.get("should_amount"))
            if orig_amt <= 0:
                raise SmtOpsError("zero_amount", f"收货行 {acc_c}#{rec_i} 合格数量为 0，不可入库")

            req_qty_raw = None
            if qty_map is not None:
                req_qty_raw = qty_map.get(rec_i)
                if req_qty_raw is None:
                    req_qty_raw = qty_map.get(str(rec_i))  # type: ignore[arg-type]
            if req_qty_raw is not None:
                amt = round(float(req_qty_raw), 4)
            else:
                amt = orig_amt
            if amt <= 0:
                raise SmtOpsError("invalid_qty", f"收货行 {acc_c}#{rec_i} 上架数量必须大于 0，当前: {amt}")

            eff_mode = "exact"
            split_remainder = 0.0
            qty_changed = abs(amt - orig_amt) > 0.0001
            delta_qty = round(amt - orig_amt, 4)
            if qty_changed:
                if delta_qty > 0:
                    if st != "新单":
                        raise SmtOpsError(
                            "exceeds_iqc_pass_qty",
                            f"收货行 {acc_c}#{rec_i} 已由 IQC 审结为「可入库」，合格数 {orig_amt}，上架数量 {amt} 不得超过合格数（请补收货或退回重验）",
                            {"orig_amount": orig_amt, "requested_qty": amt, "status": st},
                        )
                    if qty_mode_norm not in ("adjust", "exact"):
                        raise SmtOpsError("invalid_qty_mode", "数量大于原单时仅支持差异调整（adjust），不可分批拆分")
                    if len(qty_reason_c) < 2:
                        raise SmtOpsError("qty_reason_required", "「新单」直通改大上架数量时，请填写不少于 2 个字的原因说明")
                    eff_mode = "adjust"
                else:
                    if qty_mode_norm == "exact":
                        raise SmtOpsError(
                            "qty_mode_required",
                            f"上架数量 {amt} 小于原数量 {orig_amt}，请选择「分批上架（保留余量）」或「差异少入（不留余量并填原因）」",
                            {"orig_amount": orig_amt, "requested_qty": amt},
                        )
                    eff_mode = qty_mode_norm
                    if eff_mode == "split":
                        split_remainder = round(orig_amt - amt, 4)
                    elif len(qty_reason_c) < 2:
                        raise SmtOpsError("qty_reason_required", "选择「差异少入」时，请填写不少于 2 个字的原因说明")

            po_no_ln = _clean(row["stock_no"])
            po_xh_ln = _to_int(row.get("stock_xh"))
            po_qty_raw = row.get("po_qty")
            po_qty = _to_float(po_qty_raw) if po_qty_raw is not None else -1.0
            po_delivered = _to_float(row.get("po_delivered_qty"))
            other_open_qty = 0.0
            total_line_need = orig_amt if eff_mode == "split" else amt
            if po_no_ln and po_xh_ln > 0 and po_qty > 0:
                open_rows = self.client.query_dicts(
                    "SELECT ISNULL(SUM(CASE WHEN ISNULL(amount,0) > 0 THEN ISNULL(amount,0) ELSE ISNULL(should_amount,0) END), 0) AS other_open "
                    "FROM cg_accept_account "
                    f"WHERE RTRIM(stock_no) = {sql_lit(po_no_ln, 10)} AND stock_xh = {po_xh_ln} "
                    "AND RTRIM(ISNULL(status,'')) IN ('新单', '可入库', '检验') "
                    "AND (ISNULL(amount, 0) > 0 OR ISNULL(should_amount, 0) > 0) "
                    f"AND NOT (RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {rec_i})",
                    max_rows=2,
                )
                other_open_qty = _to_float(open_rows[0].get("other_open")) if open_rows else 0.0
                po_cap = round(po_qty - po_delivered - other_open_qty, 4)
                if total_line_need > po_cap + 0.0001:
                    raise SmtOpsError(
                        "over_po_qty_blocked",
                        f"超出采购订单数量上限！订单 {po_no_ln}#{po_xh_ln} 订购 {po_qty}、已入库 {po_delivered}、其他在途验收 {other_open_qty}，本次最多允许 {max(0.0, po_cap)}（当前 {total_line_need}）",
                        {
                            "po_no": po_no_ln,
                            "po_xh": po_xh_ln,
                            "item_no": item_no,
                            "supplier_name": _clean(row.get("supplier_name")),
                            "buyer": _clean(row.get("stock_man")),
                            "accept_no": acc_c,
                            "delivery_no": _clean(row.get("delivery_no")).rstrip("*"),
                            "po_qty": po_qty,
                            "delivered_qty": po_delivered,
                            "other_open_qty": other_open_qty,
                            "max_allowed": max(0.0, po_cap),
                            "requested_qty": total_line_need,
                        },
                    )
            else:
                po_cap = -1.0

            scanned_loc = _clean(location_map.get(rec_i) or location_map.get(str(rec_i)))
            if not scanned_loc:
                raise SmtOpsError("missing_location", f"收货行 {acc_c}#{rec_i} ({item_no}) 必须扫描或指定目标货位")

            existing_locs = locs_by_item.get(item_no, [])
            # Hard block: multi-location rows in kc_kczz break PB 011006 audit!
            if len(existing_locs) > 1:
                raise SmtOpsError(
                    "multi_location_blocked",
                    f"物料 {item_no} 在仓库 {self.warehouse} 存在 {len(existing_locs)} 条多货位库存记录 {existing_locs}，"
                    f"触发 ERP 011006 单库位安全红线，禁止自动入库，请先合并库位",
                    {"item_no": item_no, "existing_locations": existing_locs},
                )
            if len(existing_locs) == 1 and existing_locs[0] and existing_locs[0].upper() != scanned_loc.upper():
                if not allow_loc_mismatch:
                    raise SmtOpsError(
                        "location_mismatch_blocked",
                        f"物料 {item_no} 实扫货位「{scanned_loc}」与 ERP 现有货位「{existing_locs[0]}」不一致！请放回原货位或先走 1009 库位变更",
                        {"item_no": item_no, "scanned": scanned_loc, "erp_location": existing_locs[0]},
                    )
                warnings.append(f"{item_no}: 覆盖货位 {existing_locs[0]} -> {scanned_loc}（审核 011006 时请核对）")

            clients.add(_clean(row["client_no"]))
            stock_nos.add(po_no_ln)
            price = _to_float(row["price"])
            money = round(price * amt, 2)
            prepared_lines.append({
                "xh": idx,
                "plan_no": acc_c,
                "plan_xh": rec_i,
                "order_no": po_no_ln,
                "stock_xh": po_xh_ln,
                "item_no": item_no,
                "supplier_name": _clean(row.get("supplier_name")),
                "stock_man": _clean(row.get("stock_man")),
                "delivery_no": _clean(row.get("delivery_no")).rstrip("*"),
                "orig_status": st,
                "orig_amount": orig_amt,
                "location": scanned_loc,
                "amount": amt,
                "price": price,
                "money": money,
                "promote": rec_i in promote_recs,
                "qty_mode": eff_mode,
                "qty_changed": qty_changed,
                "split_remainder": split_remainder,
                "qty_reason": qty_reason_c,
                "po_qty": po_qty,
                "po_cap": po_cap,
                "orig_check_man": _clean(row.get("check_man")),
                "orig_check_info": _clean(row.get("check_info")),
                "orig_acc_remark": _clean(row.get("acc_remark")),
            })

        if len(clients) > 1:
            raise SmtOpsError("mixed_suppliers", f"同一张 1001 入库单不可混入多个供应商: {sorted(clients)}")

        op_name = _clean(res["op"]["rows"][0][1]) if res["op"].get("rows") else op_c
        client_no = next(iter(clients))
        dept_no = _clean(acc_rows[0].get("dept_no")) or "0111"
        dj_val = _clean(dj_no) or _clean(acc_rows[0].get("delivery_no")).rstrip("*")
        default_remark = "采购单号:" + ",".join(sorted(x for x in stock_nos if x))
        remark_parts = [_clean(remark) or default_remark]
        for ln in prepared_lines:
            if ln["qty_mode"] == "split":
                remark_parts.append(f"分批上架(原{ln['orig_amount']:g}/本次{ln['amount']:g}/余{ln['split_remainder']:g})")
            elif ln["qty_mode"] == "adjust" and ln["qty_changed"]:
                remark_parts.append(f"上架调数({ln['orig_amount']:g}->{ln['amount']:g}):{ln['qty_reason']}")
        remark_val = " ".join(p for p in remark_parts if p)
        next_seq = _to_int(res["seq"]["rows"][0][0], 1) if res["seq"].get("rows") else 1
        preview_id = f"s{yr}{next_seq:05d}"

        sql_stmts: list[str] = []
        chk_man = _clean(iqc_inspector)
        if promote_recs and not chk_man:
            raise SmtOpsError(
                "missing_iqc_inspector",
                "本地 IQC 合格放行直通上架（promote=true）必须提供真实检验员姓名，禁止写入 'IQC' 占位符",
            )
        chk_info_base = _clean(iqc_note) or "PDA-IQC合格放行"
        first_ln = prepared_lines[0]
        for ln in prepared_lines:
            chk_info = chk_info_base
            if ln["qty_mode"] == "adjust" and ln["qty_changed"]:
                chk_info = _truncate_gbk(f"{chk_info_base};原{ln['orig_amount']:g}->{ln['amount']:g}:{ln['qty_reason']}", 60)
            sql_stmts.append(
                "IF EXISTS (SELECT 1 FROM kc_account_detail d WITH (UPDLOCK, HOLDLOCK) "
                "JOIN kc_account_master m ON d.id = m.id "
                f"WHERE RTRIM(d.plan_no) = {sql_lit(acc_c, 10)} AND d.plan_xh = {ln['plan_xh']} AND m.event_no = '1001') "
                "BEGIN RAISERROR('duplicate_1001_blocked', 16, 1) ROLLBACK TRAN RETURN END"
            )
            if ln["qty_mode"] == "split" and ln["split_remainder"] > 0:
                rem_val = ln["split_remainder"]
                rem_mny = round(ln["price"] * rem_val, 2)
                split_chk_man = chk_man if ln["promote"] else (ln["orig_check_man"] or chk_man)
                split_chk_info = _truncate_gbk(f"分批拆自#{ln['plan_xh']}(原{ln['orig_amount']:g}余{rem_val:g})", 60)
                sql_stmts.append(
                    "DECLARE @split_rec INT\n"
                    f"SELECT @split_rec = ISNULL(MAX(record), 0) + 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)}\n"
                    "INSERT INTO cg_accept_account ("
                    "accept_no, record, client_no, stock_no, stock_xh, accept_date, item_no, unit, price, money_code, "
                    "should_amount, fact_amount, refuse_amount, amount, money, check_info, check_man, check_date, "
                    "check_result, store_no, store_man, stock_man, invoice_bz, invoice_no, status, remark, custom2, color"
                    ") SELECT accept_no, @split_rec, client_no, stock_no, stock_xh, accept_date, item_no, unit, price, money_code, "
                    f"{sql_num(rem_val, 4)}, {sql_num(rem_val, 4)}, 0, {sql_num(rem_val, 4)}, {sql_num(rem_mny, 2)}, "
                    f"{sql_lit(split_chk_info, 60)}, {sql_lit(split_chk_man, 10)}, ISNULL(check_date, GETDATE()), "
                    "'y', store_no, store_man, stock_man, invoice_bz, invoice_no, '可入库', remark, custom2, color "
                    f"FROM cg_accept_account WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {ln['plan_xh']}"
                )
            if ln["promote"]:
                should_set = f"should_amount = {sql_num(ln['amount'], 4)}, " if ln["qty_mode"] == "split" else ""
                sql_stmts.append(
                    "UPDATE cg_accept_account SET "
                    f"status = '可入库', check_result = 'y', {should_set}"
                    f"fact_amount = {sql_num(ln['amount'], 4)}, refuse_amount = 0, "
                    f"amount = {sql_num(ln['amount'], 4)}, money = {sql_num(ln['money'], 2)}, "
                    f"check_man = {sql_lit(chk_man, 10)}, check_date = GETDATE(), "
                    f"check_info = {sql_lit(chk_info, 60)} "
                    f"WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {ln['plan_xh']} "
                    "AND RTRIM(ISNULL(status,'')) = '新单'\n"
                    "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('cg_accept_account_state_changed', 16, 1) ROLLBACK TRAN RETURN END"
                )
            elif ln["qty_mode"] == "split":
                sql_stmts.append(
                    "UPDATE cg_accept_account SET "
                    f"should_amount = {sql_num(ln['amount'], 4)}, fact_amount = {sql_num(ln['amount'], 4)}, "
                    f"amount = {sql_num(ln['amount'], 4)}, money = {sql_num(ln['money'], 2)} "
                    f"WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {ln['plan_xh']} "
                    "AND RTRIM(ISNULL(status,'')) = '可入库' AND LOWER(RTRIM(ISNULL(check_result,''))) = 'y'\n"
                    "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('cg_accept_account_not_ready', 16, 1) ROLLBACK TRAN RETURN END"
                )
            elif ln["qty_mode"] == "adjust" and ln["qty_changed"]:
                adj_rmk = _truncate_gbk(
                    (f"{ln['orig_acc_remark']} " if ln["orig_acc_remark"] else "")
                    + f"上架少入({ln['orig_amount']:g}->{ln['amount']:g}):{ln['qty_reason']}",
                    60,
                )
                diff_abs = round(max(0.0, ln["orig_amount"] - ln["amount"]), 4)
                sql_stmts.append(
                    "UPDATE cg_accept_account SET "
                    f"fact_amount = {sql_num(ln['amount'], 4)}, "
                    f"refuse_amount = ISNULL(refuse_amount, 0) + {sql_num(diff_abs, 4)}, "
                    f"amount = {sql_num(ln['amount'], 4)}, money = {sql_num(ln['money'], 2)}, "
                    f"remark = {sql_lit(adj_rmk, 60)} "
                    f"WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {ln['plan_xh']} "
                    "AND RTRIM(ISNULL(status,'')) = '可入库' AND LOWER(RTRIM(ISNULL(check_result,''))) = 'y'\n"
                    "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('cg_accept_account_not_ready', 16, 1) ROLLBACK TRAN RETURN END"
                )
            else:
                sql_stmts.append(
                    "IF NOT EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
                    f"WHERE RTRIM(accept_no) = {sql_lit(acc_c, 10)} AND record = {ln['plan_xh']} "
                    "AND RTRIM(ISNULL(status,'')) = '可入库' AND LOWER(RTRIM(ISNULL(check_result,''))) = 'y') "
                    "BEGIN RAISERROR('cg_accept_account_not_ready', 16, 1) ROLLBACK TRAN RETURN END"
                )
        sql_stmts.extend([
            "DECLARE @rkd_id CHAR(10)",
            f"SELECT @rkd_id = 's' + {sql_lit(yr, 4)} + RIGHT('00000' + CAST(ISNULL(MAX(CAST(SUBSTRING(id,6,5) AS INT)),0) + 1 AS VARCHAR(5)), 5) "
            f"FROM kc_account_master WITH (UPDLOCK, HOLDLOCK) "
            f"WHERE id LIKE {sql_lit('s' + yr + '%', 10)} AND LEN(RTRIM(id)) = 10 AND SUBSTRING(id,6,5) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
            "IF EXISTS (SELECT 1 FROM kc_account_detail WHERE id = @rkd_id) "
            "BEGIN RAISERROR('rkd_id_collision', 16, 1) ROLLBACK TRAN RETURN END",
            (
                "INSERT INTO kc_account_master ("
                "id, dj_no, event_no, sf_flag, is_tzd, warehouse, client_no, dept_no, kd_man, "
                "h_date, i_date, by_man, status, remark"
                ") VALUES ("
                f"@rkd_id, {sql_lit(dj_val, 10)}, '1001', 's', 'n', {sql_lit(self.warehouse, 20)}, "
                f"{sql_lit(client_no, 20)}, {sql_lit(dept_no, 20)}, {sql_lit(op_name, 20)}, "
                f"{sql_lit(today_str, 10)}, GETDATE(), '', '新单', {sql_lit(remark_val, 100)}"
                ")"
            ),
        ])
        for ln in prepared_lines:
            sql_stmts.append(
                "INSERT INTO kc_account_detail ("
                "id, xh, item_no, location, order_no, h_amount, amount, price, money, plan_no, plan_xh, status"
                ") VALUES ("
                f"@rkd_id, {ln['xh']}, {sql_lit(ln['item_no'], 40)}, {sql_lit(ln['location'], 40)}, "
                f"{sql_lit(ln['order_no'], 20)}, {sql_num(ln['amount'], 4)}, {sql_num(ln['amount'], 4)}, "
                f"{sql_num(ln['price'], 6)}, {sql_num(ln['money'], 2)}, "
                f"{sql_lit(ln['plan_no'], 10)}, {ln['plan_xh']}, ''"
                ")"
            )
        sql_stmts.append("SELECT RTRIM(@rkd_id) AS created_1001_id")
        sql_batch = "\n".join(sql_stmts)

        smt_payload = {
            "accept_no": acc_c,
            "warehouse": self.warehouse,
            "client_no": client_no,
            "dept_no": dept_no,
            "dj_no": _truncate_gbk(dj_val, 10),
            "remark": _truncate_gbk(remark_val, 100),
            "bill_date": today_str,
            "iqc_inspector": _truncate_gbk(chk_man, 10),
            "iqc_note": _truncate_gbk(
                f"{chk_info_base};原{first_ln['orig_amount']:g}->{first_ln['amount']:g}:{first_ln['qty_reason']}"
                if (first_ln["qty_mode"] == "adjust" and first_ln["qty_changed"] and first_ln["promote"])
                else chk_info_base,
                60,
            ),
            "lines": [
                {
                    "xh": ln["xh"],
                    "plan_no": ln["plan_no"],
                    "plan_xh": ln["plan_xh"],
                    "order_no": ln["order_no"],
                    "stock_xh": ln["stock_xh"],
                    "item_no": ln["item_no"],
                    "location": _truncate_gbk(ln["location"], 40),
                    "amount": ln["amount"],
                    "orig_amount": ln["orig_amount"],
                    "price": ln["price"],
                    "money": ln["money"],
                    "promote": ln["promote"],
                    "qty_mode": ln["qty_mode"],
                    "split_remainder": ln["split_remainder"],
                    "qty_reason": _truncate_gbk(ln["qty_reason"], 40),
                }
                for ln in prepared_lines
            ],
        }
        out: dict[str, Any] = {
            "ok": True,
            "action": "accept_to_1001",
            "mode": "commit" if commit else "dry_run",
            "rkd_id": preview_id,
            "preview_1001_id": preview_id,
            "accept_no": acc_c,
            "plan_no": acc_c,
            "plan_xh": first_ln["plan_xh"],
            "item_no": first_ln["item_no"],
            "supplier_name": first_ln["supplier_name"],
            "stock_no": first_ln["order_no"],
            "stock_xh": first_ln["stock_xh"],
            "stock_man": first_ln["stock_man"],
            "client_no": client_no,
            "delivery_no": first_ln["delivery_no"],
            "location": first_ln["location"],
            "qty": first_ln["amount"],
            "orig_amount": first_ln["orig_amount"],
            "orig_status": first_ln["orig_status"],
            "qty_mode": first_ln["qty_mode"],
            "qty_changed": first_ln["qty_changed"],
            "qty_reason": first_ln["qty_reason"],
            "split_remainder": first_ln["split_remainder"],
            "split_record": None,
            "dj_no": _truncate_gbk(dj_val, 10),
            "operator_bh": op_c,
            "operator_name": op_name,
            "lines": prepared_lines,
            "warnings": warnings,
            "next_step": "在 ERP 桌面 011006 审核此单据（自动闭环 cg_accept_account / PO / kc_kczz / 财务应付）",
            "sql_preview": sql_batch,
            "smt_command": "smt-accept-to-1001",
            "smt_payload": smt_payload,
        }
        if commit:
            if self._custom_commit_runner is not None:
                exec_res = self._custom_commit_runner(sql_batch, self.db, note, session_file)
            else:
                exec_res = self.smt_runner("smt-accept-to-1001", smt_payload, self.db, note, session_file)
            out["commit_result"] = exec_res
            created_1001 = _extract_created_id(
                exec_res.get("stdout", ""),
                "created_1001_id",
                r"s20\d{7}",
                sentinel_prefix="NUVO_SMT_1001",
            )
            if not created_1001:
                raise SmtOpsError(
                    "created_id_parse_failed",
                    "ERP 1001 入库单提交后未能从回显中解析出真实入库单号，请核对 ERP 后再操作",
                    {"preview_1001_id": preview_id, "stdout": (exec_res.get("stdout") or "")[:400]},
                )
            out["created_1001_id"] = created_1001
            out["rkd_id"] = created_1001
            if first_ln["qty_mode"] == "split" and first_ln["split_remainder"] > 0:
                split_rec_str = _extract_created_id(
                    exec_res.get("stdout", ""),
                    "split_record",
                    r"\d+",
                    sentinel_prefix="NUVO_SMT_SPLIT",
                )
                if split_rec_str:
                    out["split_record"] = int(split_rec_str)
        _append_write_log({
            "ts": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "action": "accept_to_1001",
            "mode": out["mode"],
            "operator_bh": op_c,
            "accept_no": acc_c,
            "records": rec_list,
            "rkd_id": out["rkd_id"],
            "preview_1001_id": preview_id,
            "qty_mode": first_ln["qty_mode"],
            "orig_amount": first_ln["orig_amount"],
            "qty": first_ln["amount"],
            "split_record": out.get("split_record"),
            "split_remainder": first_ln["split_remainder"],
            "qty_reason": first_ln["qty_reason"],
            "note": _clean(note),
        })
        return out


# ------------------------------------------------------------------ CLI
def _build_cli() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="SKSoft ERP SMT Barcode Adapter CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ping")

    p_op = sub.add_parser("open-pos")
    p_op.add_argument("--item")
    p_op.add_argument("--supplier")
    p_op.add_argument("--po")
    p_op.add_argument("--include-unconfirmed", action="store_true")
    p_op.add_argument("--days", type=int, default=180)
    p_op.add_argument("--limit", type=int, default=50)
    p_op.add_argument("--smt-only", action="store_true")

    p_q = sub.add_parser("queue")
    p_q.add_argument("--status", nargs="*")
    p_q.add_argument("--days", type=int, default=30)
    p_q.add_argument("--limit", type=int, default=100)
    p_q.add_argument("--smt-only", action="store_true")

    p_ps = sub.add_parser("pick-slips")
    p_ps.add_argument("--status", default="新单")
    p_ps.add_argument("--days", type=int, default=30)
    p_ps.add_argument("--smt-only", action="store_true")

    p_pl = sub.add_parser("pick-detail")
    p_pl.add_argument("slip_id")

    p_an = sub.add_parser("accept-new")
    p_an.add_argument("--po", required=True)
    p_an.add_argument("--xh", type=int, required=True)
    p_an.add_argument("--qty", type=float, required=True)
    p_an.add_argument("--delivery-no", required=True)
    p_an.add_argument("--operator", required=True)
    p_an.add_argument("--remark", default="")
    p_an.add_argument("--allow-over", action="store_true")
    p_an.add_argument("--commit", action="store_true")
    p_an.add_argument("--note", default="")
    p_an.add_argument("--session-file", default="")

    p_qc = sub.add_parser("accept-qc-pass")
    p_qc.add_argument("--accept-no", required=True)
    p_qc.add_argument("--record", type=int, required=True)
    p_qc.add_argument("--result", choices=["pass", "reject"], required=True)
    p_qc.add_argument("--pass-qty", type=float, required=True)
    p_qc.add_argument("--reject-qty", type=float, default=0.0)
    p_qc.add_argument("--check-man", required=True)
    p_qc.add_argument("--check-info", default="")
    p_qc.add_argument("--qms-rec", default="")
    p_qc.add_argument("--operator", default="agent001")
    p_qc.add_argument("--commit", action="store_true")
    p_qc.add_argument("--note", default="")
    p_qc.add_argument("--session-file", default="")

    p_1001 = sub.add_parser("accept-to-1001")
    p_1001.add_argument("--accept-no", required=True)
    p_1001.add_argument("--record", type=int, required=True)
    p_1001.add_argument("--location", required=True)
    p_1001.add_argument("--operator", required=True)
    p_1001.add_argument("--dj-no", default="")
    p_1001.add_argument("--allow-loc-mismatch", action="store_true")
    p_1001.add_argument("--commit", action="store_true")
    p_1001.add_argument("--note", default="")
    p_1001.add_argument("--session-file", default="")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = _build_cli().parse_args(argv)
    ops = SmtErpOps()
    try:
        if args.cmd == "ping":
            out = ops.client.ping()
        elif args.cmd == "open-pos":
            out = {
                "ok": True,
                "rows": ops.list_open_smt_pos(
                    item_no=args.item,
                    supplier_kw=args.supplier,
                    po_no=args.po,
                    include_unconfirmed=args.include_unconfirmed,
                    days=args.days,
                    limit=args.limit,
                    smt_only=args.smt_only,
                ),
            }
        elif args.cmd == "queue":
            out = {"ok": True, "rows": ops.list_smt_queue(args.status, args.days, args.limit, smt_only=args.smt_only)}
        elif args.cmd == "pick-slips":
            out = {"ok": True, "rows": ops.list_smt_pick_slips(args.status, args.days, smt_only=args.smt_only)}
        elif args.cmd == "pick-detail":
            out = ops.get_pick_slip_by_location(args.slip_id)
        elif args.cmd == "accept-new":
            out = ops.accept_new(
                args.po, args.xh, args.qty, args.delivery_no, args.operator,
                remark=args.remark, allow_over=args.allow_over, commit=args.commit,
                note=args.note, session_file=args.session_file,
            )
        elif args.cmd == "accept-qc-pass":
            out = ops.accept_qc_pass(
                args.accept_no, args.record, args.result, args.pass_qty, args.reject_qty,
                args.check_man, args.check_info, args.qms_rec, args.operator,
                commit=args.commit, note=args.note, session_file=args.session_file,
            )
        elif args.cmd == "accept-to-1001":
            out = ops.accept_to_1001(
                args.accept_no, [args.record], {args.record: args.location}, args.operator,
                dj_no=args.dj_no, allow_loc_mismatch=args.allow_loc_mismatch,
                commit=args.commit, note=args.note, session_file=args.session_file,
            )
        else:
            out = {"ok": False, "error": "unknown cmd"}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except SmtOpsError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
