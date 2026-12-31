#!/usr/bin/env python3
"""Shared two-phase preview/commit safety primitives for NuVo exec adapters.

Centralizes:
- Structured `AdapterError`
- Cross-platform file locking (Win32 `LockFileEx` on Windows / `fcntl.flock` on POSIX)
  and atomic JSON persistence (`mkstemp` + `fsync` + retry `os.replace`)
- `TwoPhaseGuard` (delegating HMAC crypto to `adapters._common` -> Pulsar `preview_token`,
  adding a unified stdlib SQLite backend with WAL + `BEGIN IMMEDIATE` atomic single-use
  consumption, SHA-256 token hashing, TTL auto-pruning, and same-turn `run_id` guarding,
  plus legacy `.json` store backward compatibility)
- `require_dm_only` (DM-only + non-synthetic guard)
- Best-effort `append_audit_jsonl` (never masks an already-committed write)
- Standard Pulsar `kind: "exec"` gateway CLI harness (`configure_utf8_stdio`, `run_exec_cli`)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters._common import (
    mint_adapter_preview_token,
    payload_digest,
    verify_adapter_preview_header,
    verify_and_consume_adapter_token,
)

DM_CHAT_TYPES = frozenset({"dm", "direct", "private", "p2p", "single", "console", "cli"})
_SQLITE_SUFFIXES = frozenset({".sqlite3", ".sqlite", ".db"})
_DEFAULT_WIN_PREVIEW_STORE = Path(r"D:\work\erp-state\preview_tokens.sqlite3")
_SQLITE_BUSY_TIMEOUT_MS = 15000
_SQLITE_INIT_SQL = (
    "CREATE TABLE IF NOT EXISTS minted_tokens ("
    "token_hash TEXT PRIMARY KEY, "
    "scope TEXT NOT NULL DEFAULT '', "
    "run_id TEXT NOT NULL, "
    "expires_at REAL NOT NULL"
    ")",
    "CREATE TABLE IF NOT EXISTS used_tokens ("
    "token_hash TEXT PRIMARY KEY, "
    "scope TEXT NOT NULL DEFAULT '', "
    "expires_at REAL NOT NULL"
    ")",
)


def is_sqlite_store_path(path: Path | str) -> bool:
    """Return True when `path` should use the unified SQLite token backend."""
    suffix = Path(path).suffix.lower()
    if suffix == ".json":
        return False
    return suffix in _SQLITE_SUFFIXES or suffix == ""


def default_preview_store_path() -> Path:
    """Return the unified SQLite preview token store path."""
    explicit = os.environ.get("NUVO_PREVIEW_STORE", "").strip()
    if explicit:
        return Path(explicit)
    if sys.platform == "win32":
        return _DEFAULT_WIN_PREVIEW_STORE
    state_dir = os.environ.get("NUVO_STATE_DIR", "").strip()
    if state_dir:
        return Path(state_dir) / "preview_tokens.sqlite3"
    return Path.home() / ".nuvo" / "preview_tokens.sqlite3"


def resolve_preview_store_path(*legacy_env_keys: str) -> Path:
    """Resolve a preview token store path with legacy per-adapter env override support."""
    for env_key in legacy_env_keys:
        raw = os.environ.get(env_key, "").strip()
        if raw:
            return Path(raw)
    return default_preview_store_path()


def hash_preview_token(token: str) -> str:
    """Return the full SHA-256 hex digest of a preview token (never persists plaintext)."""
    return hashlib.sha256(str(token or "").strip().encode("utf-8")).hexdigest()


class AdapterError(Exception):
    """Structured error raised by NuVo exec adapters."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = str(code)
        self.message = str(message)
        self.details = details
        super().__init__(f"{self.code}: {self.message}")

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def _build_error(
    error_cls: Callable[..., Exception],
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> Exception:
    if details is not None:
        try:
            return error_cls(code, message, details)
        except TypeError:
            pass
    return error_cls(code, message)


def _win_lock_apis() -> tuple[Any, type[Any]]:
    import ctypes
    from ctypes import wintypes

    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        raise RuntimeError("ctypes.WinDLL is unavailable on this platform")
    k32 = win_dll("kernel32", use_last_error=True)

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    k32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.LockFileEx.restype = wintypes.BOOL
    k32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.UnlockFileEx.restype = wintypes.BOOL
    return k32, _Overlapped


def _replace_with_retry(src: str | Path, dst: Path) -> None:
    """Replace `dst` with `src`, retrying transient Windows `PermissionError`."""
    for attempt in range(1, 9):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= 8:
                raise
            time.sleep(0.02 * attempt)


@contextmanager
def file_lock(lock_path: Path) -> Generator[None, None, None]:
    """Acquire an exclusive cross-platform advisory lock (Win32 LockFileEx / POSIX flock)."""
    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    win_api: Any = None
    win_handle: Any = None
    win_ov: Any = None
    try:
        if sys.platform == "win32":
            import ctypes
            import msvcrt

            win_api, overlapped_cls = _win_lock_apis()
            win_handle = msvcrt.get_osfhandle(fd)
            win_ov = overlapped_cls()
            if not win_api.LockFileEx(win_handle, 0x2, 0, 1, 0, ctypes.byref(win_ov)):
                get_last_error = getattr(ctypes, "get_last_error", None)
                win_error = getattr(ctypes, "WinError", None)
                err_code = int(get_last_error()) if callable(get_last_error) else 0
                if callable(win_error):
                    raise win_error(err_code)
                raise OSError(err_code, "LockFileEx failed")
            acquired = True
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            acquired = True
        yield
    finally:
        if acquired:
            try:
                if sys.platform == "win32" and win_api is not None and win_handle is not None and win_ov is not None:
                    import ctypes

                    win_api.UnlockFileEx(win_handle, 0, 1, 0, ctypes.byref(win_ov))
                elif sys.platform != "win32":
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def load_json_dict(path: Path) -> dict[str, Any]:
    """Read a JSON object from `path`, returning `{}` if missing, empty, or invalid."""
    target = Path(path)
    if not target.is_file():
        return {}
    try:
        raw = target.read_text(encoding="utf-8")
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_store_strict(
    path: Path,
    *,
    error_cls: Callable[..., Exception] = AdapterError,
) -> dict[str, Any]:
    """Fail-closed JSON object loader for security stores (returns `{}` only when missing or blank)."""
    target = Path(path)
    if not target.exists():
        return {}
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise _build_error(
            error_cls,
            "PREVIEW_STORE_ERROR",
            f"Cannot read preview token store: {exc}",
        ) from exc
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise _build_error(
            error_cls,
            "PREVIEW_STORE_ERROR",
            f"Preview token store is corrupt JSON: {exc}",
        ) from exc
    if not isinstance(data, dict):
        raise _build_error(
            error_cls,
            "PREVIEW_STORE_ERROR",
            "Preview token store must be a JSON object.",
        )
    return data


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write `data` as UTF-8 JSON to `path` via `mkstemp` + `fsync` + `os.replace`."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload_bytes = (json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "wb") as tmp_fp:
            tmp_fp.write(payload_bytes)
            tmp_fp.flush()
            os.fsync(tmp_fp.fileno())
        _replace_with_retry(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _sqlite_connect(
    path: Path,
    *,
    error_cls: Callable[..., Exception] = AdapterError,
) -> sqlite3.Connection:
    target = Path(path)
    last_exc: Exception | None = None
    for attempt in range(1, 9):
        conn: sqlite3.Connection | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(target),
                timeout=_SQLITE_BUSY_TIMEOUT_MS / 1000.0,
                isolation_level=None,
            )
            conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA journal_mode=WAL")
            for stmt in _SQLITE_INIT_SQL:
                conn.execute(stmt)
            return conn
        except sqlite3.OperationalError as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt < 8:
                last_exc = exc
                time.sleep(0.02 * attempt)
                continue
            raise _build_error(
                error_cls,
                "PREVIEW_STORE_ERROR",
                f"Preview token SQLite store error: {exc}",
            ) from exc
        except (sqlite3.Error, OSError) as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            raise _build_error(
                error_cls,
                "PREVIEW_STORE_ERROR",
                f"Preview token SQLite store error: {exc}",
            ) from exc
    raise _build_error(
        error_cls,
        "PREVIEW_STORE_ERROR",
        f"Preview token SQLite store error: {last_exc}",
    )


def _sqlite_prune_expired(conn: sqlite3.Connection, now: float) -> None:
    conn.execute("DELETE FROM minted_tokens WHERE expires_at <= ?", (now,))
    conn.execute("DELETE FROM used_tokens WHERE expires_at <= ?", (now,))


def _check_same_turn(
    *,
    commit_run_id: str,
    mint_run_id: str | None,
    mint_missing_flag: bool = False,
    require_run_id: bool = True,
    error_cls: Callable[..., Exception] = AdapterError,
) -> None:
    if require_run_id:
        if not commit_run_id:
            raise _build_error(
                error_cls,
                "SAME_TURN_COMMIT_FORBIDDEN",
                "Formal commit requires a non-empty caller run_id to verify it runs in a new turn after dry-run.",
                details={"run_id": None},
            )
        if mint_run_id is not None:
            missing_mint_run = mint_missing_flag or not mint_run_id
            if missing_mint_run or commit_run_id == mint_run_id:
                raise _build_error(
                    error_cls,
                    "SAME_TURN_COMMIT_FORBIDDEN",
                    "Dry-run preview (commit=false) and formal commit (commit=true) cannot run in the same turn; "
                    "show the preview to the user and wait for explicit confirmation in a new turn.",
                    details={"run_id": commit_run_id, "mint_run_id_missing": missing_mint_run},
                )
        return
    if mint_run_id and (not commit_run_id or commit_run_id == mint_run_id):
        raise _build_error(
            error_cls,
            "SAME_TURN_COMMIT_FORBIDDEN",
            "Dry-run preview (commit=false) and formal commit (commit=true) cannot run in the same turn; "
            "show the preview to the user and wait for explicit confirmation in a new turn.",
            details={"run_id": commit_run_id or None, "mint_run_id_missing": False},
        )


class TwoPhaseGuard:
    """Reusable two-phase HMAC preview token + same-turn + replay guard."""

    def __init__(
        self,
        *,
        prefix: str,
        used_store_path: Path,
        minted_store_path: Path | None = None,
        ttl_sec: int = 300,
        retention_sec: int = 3600,
        known_prefixes: tuple[str, ...] | None = None,
        require_run_id: bool = True,
        scope: str | None = None,
        error_cls: Callable[..., Exception] = AdapterError,
    ) -> None:
        self.prefix = prefix
        self.scope = str(prefix if scope is None else scope)
        self.used_store_path = Path(used_store_path)
        self._use_sqlite = is_sqlite_store_path(self.used_store_path)
        if minted_store_path is not None:
            self.minted_store_path = Path(minted_store_path)
        elif self._use_sqlite:
            self.minted_store_path = self.used_store_path
        else:
            self.minted_store_path = self.used_store_path.with_name(f"{self.used_store_path.stem}.minted.json")
        self.ttl_sec = int(ttl_sec)
        self.retention_sec = int(retention_sec)
        self.known_prefixes = known_prefixes
        self.require_run_id = bool(require_run_id)
        self.error_cls = error_cls

    @staticmethod
    def token_fingerprint(token: str) -> str:
        """Return a deterministic 32-hex-char SHA-256 fingerprint of a preview token."""
        return hashlib.sha256(str(token or "").strip().encode("utf-8")).hexdigest()[:32]

    def _check_cross_prefix(self, token: str) -> str:
        raw_tok = str(token or "").strip()
        parts = raw_tok.split(".")
        if (
            self.known_prefixes is not None
            and len(parts) == 4
            and parts[0] in self.known_prefixes
            and parts[0] != self.prefix
        ):
            raise _build_error(
                self.error_cls,
                "PREVIEW_MISMATCH",
                "preview_token was minted for a different tool/flow; run a fresh dry-run preview before committing.",
            )
        return raw_tok

    def _assert_not_same_turn(self, token: str, caller: dict[str, Any], *, now_ts: int | None = None) -> None:
        commit_run_id = str(caller.get("run_id") or "").strip()
        if self._use_sqlite:
            tok_hash = hash_preview_token(token)
            now = float(time.time() if now_ts is None else now_ts)
            conn = _sqlite_connect(self.minted_store_path, error_cls=self.error_cls)
            try:
                conn.execute("BEGIN IMMEDIATE")
                _sqlite_prune_expired(conn, now)
                row = conn.execute(
                    "SELECT run_id FROM minted_tokens WHERE token_hash = ?",
                    (tok_hash,),
                ).fetchone()
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise _build_error(
                    self.error_cls,
                    "PREVIEW_STORE_ERROR",
                    f"Preview token SQLite store error: {exc}",
                ) from exc
            finally:
                conn.close()
            _check_same_turn(
                commit_run_id=commit_run_id,
                mint_run_id=(str(row[0] or "").strip() if row is not None else None),
                require_run_id=self.require_run_id,
                error_cls=self.error_cls,
            )
            return

        lock_path = self.minted_store_path.with_name(f"{self.minted_store_path.name}.lock")
        try:
            with file_lock(lock_path):
                existing = _load_store_strict(self.minted_store_path, error_cls=self.error_cls)
        except OSError as exc:
            raise _build_error(
                self.error_cls,
                "PREVIEW_STORE_ERROR",
                f"Cannot lock minted preview token store: {exc}",
            ) from exc
        rec = existing.get(self.token_fingerprint(token))
        if isinstance(rec, dict):
            mint_run_id: str | None = str(rec.get("run_id") or "").strip()
            mint_missing_flag = rec.get("missing_run_id") is True
        else:
            mint_run_id = None
            mint_missing_flag = False
        _check_same_turn(
            commit_run_id=commit_run_id,
            mint_run_id=mint_run_id,
            mint_missing_flag=mint_missing_flag,
            require_run_id=self.require_run_id,
            error_cls=self.error_cls,
        )

    def _check_not_already_used(self, token: str, *, now_ts: int | None = None) -> None:
        raw = str(token or "").strip()
        if self._use_sqlite:
            tok_hash = hash_preview_token(raw)
            now = float(time.time() if now_ts is None else now_ts)
            conn = _sqlite_connect(self.used_store_path, error_cls=self.error_cls)
            try:
                conn.execute("BEGIN IMMEDIATE")
                _sqlite_prune_expired(conn, now)
                row = conn.execute(
                    "SELECT 1 FROM used_tokens WHERE token_hash = ?",
                    (tok_hash,),
                ).fetchone()
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise _build_error(
                    self.error_cls,
                    "PREVIEW_STORE_ERROR",
                    f"Preview token SQLite store error: {exc}",
                ) from exc
            finally:
                conn.close()
            if row is not None:
                raise _build_error(
                    self.error_cls,
                    "PREVIEW_ALREADY_USED",
                    "preview_token has already been consumed; run a fresh dry-run (commit=false) before committing again.",
                )
            return

        lock_path = self.used_store_path.with_name(f"{self.used_store_path.name}.lock")
        try:
            with file_lock(lock_path):
                data = _load_store_strict(self.used_store_path, error_cls=self.error_cls)
        except OSError as exc:
            raise _build_error(
                self.error_cls,
                "PREVIEW_STORE_ERROR",
                f"Cannot lock preview token replay store: {exc}",
            ) from exc
        used_map = data.get("used") if isinstance(data.get("used"), dict) else data
        if not isinstance(used_map, dict):
            return
        if raw in used_map or self.token_fingerprint(raw) in used_map:
            raise _build_error(
                self.error_cls,
                "PREVIEW_ALREADY_USED",
                "preview_token has already been consumed; run a fresh dry-run (commit=false) before committing again.",
            )

    def preflight_commit_guard(
        self,
        token: str,
        caller: dict[str, Any],
        *,
        now_ts: int | None = None,
    ) -> tuple[str, int, str, str]:
        """Fast-fail commit guard BEFORE ERP login/SQL: header HMAC, same-turn, and replay checks."""
        raw_tok = self._check_cross_prefix(token)
        raw, exp, digest, sig = verify_adapter_preview_header(
            raw_tok,
            expected_prefix=self.prefix,
            now_ts=now_ts,
            error_cls=self.error_cls,
        )
        if self._use_sqlite and self.minted_store_path == self.used_store_path:
            commit_run_id = str(caller.get("run_id") or "").strip()
            tok_hash = hash_preview_token(raw)
            now = float(time.time() if now_ts is None else now_ts)
            conn = _sqlite_connect(self.used_store_path, error_cls=self.error_cls)
            try:
                conn.execute("BEGIN IMMEDIATE")
                _sqlite_prune_expired(conn, now)
                mint_row = conn.execute(
                    "SELECT run_id FROM minted_tokens WHERE token_hash = ?",
                    (tok_hash,),
                ).fetchone()
                used_row = conn.execute(
                    "SELECT 1 FROM used_tokens WHERE token_hash = ?",
                    (tok_hash,),
                ).fetchone()
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise _build_error(
                    self.error_cls,
                    "PREVIEW_STORE_ERROR",
                    f"Preview token SQLite store error: {exc}",
                ) from exc
            finally:
                conn.close()
            _check_same_turn(
                commit_run_id=commit_run_id,
                mint_run_id=(str(mint_row[0] or "").strip() if mint_row is not None else None),
                require_run_id=self.require_run_id,
                error_cls=self.error_cls,
            )
            if used_row is not None:
                raise _build_error(
                    self.error_cls,
                    "PREVIEW_ALREADY_USED",
                    "preview_token has already been consumed; run a fresh dry-run (commit=false) before committing again.",
                )
            return raw, exp, digest, sig

        self._assert_not_same_turn(raw, caller, now_ts=now_ts)
        self._check_not_already_used(raw, now_ts=now_ts)
        return raw, exp, digest, sig

    def mint_digest(
        self,
        digest: str,
        caller: dict[str, Any],
        *,
        now_ts: int | None = None,
    ) -> tuple[str, int]:
        """Mint an HMAC preview token for a precomputed digest and persist `run_id` metadata."""
        token, exp_ts = mint_adapter_preview_token(
            prefix=self.prefix,
            digest=digest,
            ttl_sec=self.ttl_sec,
            now_ts=now_ts,
            error_cls=self.error_cls,
        )
        run_id = str(caller.get("run_id") or "").strip()
        now = int(time.time()) if now_ts is None else int(now_ts)
        if self._use_sqlite:
            tok_hash = hash_preview_token(token)
            conn = _sqlite_connect(self.minted_store_path, error_cls=self.error_cls)
            try:
                conn.execute("BEGIN IMMEDIATE")
                _sqlite_prune_expired(conn, float(now))
                conn.execute(
                    "INSERT OR REPLACE INTO minted_tokens (token_hash, scope, run_id, expires_at) "
                    "VALUES (?, ?, ?, ?)",
                    (tok_hash, self.scope, run_id, float(exp_ts)),
                )
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise _build_error(
                    self.error_cls,
                    "PREVIEW_STORE_ERROR",
                    f"Preview token SQLite store error: {exc}",
                ) from exc
            finally:
                conn.close()
            return token, int(exp_ts)

        cutoff = now - max(self.retention_sec, self.ttl_sec)
        lock_path = self.minted_store_path.with_name(f"{self.minted_store_path.name}.lock")
        try:
            with file_lock(lock_path):
                existing = _load_store_strict(self.minted_store_path, error_cls=self.error_cls)
                cleaned: dict[str, Any] = {}
                for k, v in existing.items():
                    if not isinstance(k, str) or not isinstance(v, dict):
                        continue
                    ts_val = v.get("ts")
                    exp_val = v.get("exp")
                    keep_by_ts = (
                        isinstance(ts_val, (int, float))
                        and not isinstance(ts_val, bool)
                        and int(ts_val) >= cutoff
                    )
                    keep_by_exp = (
                        isinstance(exp_val, (int, float))
                        and not isinstance(exp_val, bool)
                        and int(exp_val) + self.retention_sec >= now
                    )
                    if keep_by_ts or keep_by_exp:
                        cleaned[k] = v
                entry: dict[str, Any] = {
                    "run_id": run_id,
                    "ts": now,
                    "exp": int(exp_ts),
                }
                if not run_id:
                    # Explicitly mark missing run_id so strict commit fails closed.
                    entry["missing_run_id"] = True
                cleaned[self.token_fingerprint(token)] = entry
                atomic_write_json(self.minted_store_path, cleaned)
        except OSError as exc:
            raise _build_error(
                self.error_cls,
                "PREVIEW_STORE_ERROR",
                f"Cannot persist minted preview token metadata: {exc}",
            ) from exc
        return token, int(exp_ts)

    def mint(
        self,
        payload: dict[str, Any],
        caller: dict[str, Any],
        *,
        now_ts: int | None = None,
    ) -> str:
        """Mint an HMAC preview token bound to `payload` and record `run_id` for same-turn guarding."""
        token, _exp_ts = self.mint_digest(payload_digest(payload), caller, now_ts=now_ts)
        return token

    def consume_digest(
        self,
        token: str,
        expected_digest: str,
        caller: dict[str, Any],
        *,
        now_ts: int | None = None,
    ) -> None:
        """Re-verify same-turn guard, match `expected_digest`, and consume token atomically."""
        if self._use_sqlite:
            raw_tok = self._check_cross_prefix(token)
            raw, exp_ts, tok_digest, _sig = verify_adapter_preview_header(
                raw_tok,
                expected_prefix=self.prefix,
                now_ts=now_ts,
                error_cls=self.error_cls,
            )
            if not hmac.compare_digest(tok_digest, str(expected_digest)):
                raise _build_error(
                    self.error_cls,
                    "PREVIEW_MISMATCH",
                    "preview_token does not match the current request payload.",
                )
            commit_run_id = str(caller.get("run_id") or "").strip()
            tok_hash = hash_preview_token(raw)
            now = float(time.time() if now_ts is None else now_ts)
            if self.minted_store_path != self.used_store_path:
                self._assert_not_same_turn(raw, caller, now_ts=now_ts)
            conn = _sqlite_connect(self.used_store_path, error_cls=self.error_cls)
            try:
                conn.execute("BEGIN IMMEDIATE")
                _sqlite_prune_expired(conn, now)
                if self.minted_store_path == self.used_store_path:
                    mint_row = conn.execute(
                        "SELECT run_id FROM minted_tokens WHERE token_hash = ?",
                        (tok_hash,),
                    ).fetchone()
                    _check_same_turn(
                        commit_run_id=commit_run_id,
                        mint_run_id=(str(mint_row[0] or "").strip() if mint_row is not None else None),
                        require_run_id=self.require_run_id,
                        error_cls=self.error_cls,
                    )
                conn.execute(
                    "INSERT INTO used_tokens (token_hash, scope, expires_at) VALUES (?, ?, ?)",
                    (tok_hash, self.scope, float(exp_ts)),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise _build_error(
                    self.error_cls,
                    "PREVIEW_ALREADY_USED",
                    "preview_token has already been consumed; run a fresh dry-run (commit=false) before committing again.",
                ) from exc
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise _build_error(
                    self.error_cls,
                    "PREVIEW_STORE_ERROR",
                    f"Preview token SQLite store error: {exc}",
                ) from exc
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
            return

        self._assert_not_same_turn(token, caller, now_ts=now_ts)
        verify_and_consume_adapter_token(
            token,
            expected_prefix=self.prefix,
            known_prefixes=self.known_prefixes,
            expected_digest=expected_digest,
            store_path=self.used_store_path,
            now_ts=now_ts,
            retention_sec=self.retention_sec,
            error_cls=self.error_cls,
        )

    def consume(
        self,
        token: str,
        payload: dict[str, Any],
        caller: dict[str, Any],
        *,
        now_ts: int | None = None,
    ) -> None:
        """Re-verify same-turn guard, match canonical payload digest, and consume token atomically."""
        self.consume_digest(token, payload_digest(payload), caller, now_ts=now_ts)


def verify_and_consume_preview_token(
    token: str,
    *,
    expected_prefix: str,
    expected_digest: str,
    store_path: Path,
    known_prefixes: tuple[str, ...] | None = None,
    caller: dict[str, Any] | None = None,
    require_run_id: bool = False,
    now_ts: int | None = None,
    retention_sec: int = 3600,
    error_cls: Callable[..., Exception] = AdapterError,
) -> None:
    """Verify and atomically consume a preview token against either SQLite or legacy JSON store."""
    if is_sqlite_store_path(store_path):
        guard = TwoPhaseGuard(
            prefix=expected_prefix,
            used_store_path=Path(store_path),
            known_prefixes=known_prefixes,
            require_run_id=require_run_id,
            retention_sec=retention_sec,
            error_cls=error_cls,
        )
        guard.consume_digest(token, expected_digest, caller or {}, now_ts=now_ts)
        return
    verify_and_consume_adapter_token(
        token,
        expected_prefix=expected_prefix,
        known_prefixes=known_prefixes,
        expected_digest=expected_digest,
        store_path=Path(store_path),
        now_ts=now_ts,
        retention_sec=retention_sec,
        error_cls=error_cls,
    )


def require_dm_only(
    caller: dict[str, Any],
    *,
    message: str,
    error_cls: Callable[..., Exception] = AdapterError,
) -> None:
    """Enforce that the caller is in a non-synthetic direct/DM chat."""
    synthetic = caller.get("synthetic")
    if synthetic is not None and synthetic is not False:
        raise _build_error(error_cls, "DM_ONLY", message)
    raw_chat_type = caller.get("chat_type")
    if not isinstance(raw_chat_type, str):
        raise _build_error(error_cls, "DM_ONLY", message)
    chat_type = raw_chat_type.strip().lower()
    if chat_type not in DM_CHAT_TYPES:
        raise _build_error(error_cls, "DM_ONLY", message)


def append_audit_jsonl(path: Path, record: dict[str, Any]) -> str | None:
    """Best-effort append a JSONL audit record with UTC `ts`.

    Returns `None` on success or a human-readable warning string on `OSError`,
    so an audit log failure never masks an already-committed upstream write.
    """
    target = Path(path)
    entry = dict(record)
    entry.setdefault("ts", datetime.now(UTC).isoformat().replace("+00:00", "Z"))
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return None
    except OSError as exc:
        return f"Audit log append failed ({target}): {exc}"


def configure_utf8_stdio() -> None:
    """Best-effort reconfigure stdin/stdout/stderr to UTF-8 on Windows/POSIX."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8")
            except Exception:
                pass


def run_exec_cli(
    describe_fn: Callable[[], dict[str, Any]],
    handle_fn: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    error_cls: type[Exception] | tuple[type[Exception], ...] = AdapterError,
    argv: Sequence[str] | None = None,
) -> int:
    """Standard Pulsar `kind: "exec"` gateway entrypoint (`--describe` + stdin/stdout JSON)."""
    configure_utf8_stdio()
    cli_args = list(sys.argv[1:] if argv is None else argv)
    if "--describe" in cli_args:
        print(json.dumps(describe_fn(), ensure_ascii=False))
        return 0
    raw = sys.stdin.read()
    caught: tuple[type[Exception], ...] = (
        error_cls if isinstance(error_cls, tuple) else (error_cls,)
    )
    if AdapterError not in caught:
        caught = (*caught, AdapterError)
    try:
        try:
            req = json.loads(raw or "{}")
        except json.JSONDecodeError as exc:
            raise AdapterError("INVALID_REQUEST", f"Invalid JSON request payload: {exc}") from exc
        if not isinstance(req, dict):
            raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object")
        res = handle_fn(req)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    except caught as exc:
        code = str(getattr(exc, "code", "ADAPTER_ERROR"))
        message = str(getattr(exc, "message", str(exc)))
        details = getattr(exc, "details", None)
        print(
            json.dumps(
                {"ok": False, "error_code": code, "error": message, "details": details},
                ensure_ascii=False,
            )
        )
        return 1
    except Exception as exc:
        print(
            json.dumps(
                {"ok": False, "error_code": "INTERNAL_ERROR", "error": str(exc)},
                ensure_ascii=False,
            )
        )
        return 1


__all__ = [
    "DM_CHAT_TYPES",
    "AdapterError",
    "TwoPhaseGuard",
    "append_audit_jsonl",
    "atomic_write_json",
    "configure_utf8_stdio",
    "default_preview_store_path",
    "file_lock",
    "hash_preview_token",
    "is_sqlite_store_path",
    "load_json_dict",
    "require_dm_only",
    "resolve_preview_store_path",
    "run_exec_cli",
    "verify_and_consume_preview_token",
]
