#!/usr/bin/env python3
"""Shared internal helpers for Nuvo Tool Gateway exec adapters.

Centralizes:
- Cross-platform atomic one-shot preview token consumption with file locking
- PowerShell stdout/stderr decoding (BOM-safe UTF-8 with GB18030 fallback)
- Unified QMS caller operator resolution across qms_qa and qms_tracking
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

# Canonical short-code -> QMS Chinese operator name mapping shared by all QMS adapters.
DEFAULT_QMS_SHORT_NAME_MAP: dict[str, str] = {
    "wj": "王建",
    "zhy": "庄海燕",
    "cwm": "蔡谓明",
    "ssg": "沈曙光",
    "wyl": "汪艳玲",
    "hjb": "韩建波",
    "jya": "蒋宇安",
    "hh": "洪辉",
    "hjj": "何建军",
    "zly": "赵利燕",
    "wly": "吴丽英",
    "kss": "柯尚水",
    "ygt": "叶贵桃",
    "yjf": "杨建芳",
    "yh": "杨洪",
    "wxl": "王晓连",
    "yaohu": "姚虎",
    "zcf": "张春凤",
    "mll": "马凌良",
    "maxu": "马凌良",
    "mall": "马凌良",
}


def decode_ps_bytes(raw: bytes | str | None) -> str:
    """Decode PowerShell subprocess output safely, stripping any UTF-8 BOM."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.lstrip("\ufeff")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw.decode("gb18030")
        except UnicodeDecodeError:
            return raw.decode("utf-8", errors="replace").lstrip("\ufeff")


def resolve_qms_operator(
    caller: dict[str, Any],
    *,
    short_name_map: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Extract (raw_account, canonical_chinese_name) from Tool Gateway caller context.

    Supports:
    - caller["accounts"]["qms"] as str ("wj" or "王建")
    - caller["accounts"]["qms"] as dict ({"name": "王建", "nuvo": "wj"} / {"qms": ...} / {"nuvosql": ...} / {"*": ...})
    - legacy caller["account"] fallback
    Returns ("", "") when no QMS account is bound.
    """
    mapping = DEFAULT_QMS_SHORT_NAME_MAP if short_name_map is None else short_name_map
    accounts = caller.get("accounts")
    raw_qms: Any = None
    if isinstance(accounts, dict):
        raw_qms = accounts.get("qms")
    if raw_qms is None:
        raw_qms = caller.get("account")

    raw_str = ""
    if isinstance(raw_qms, str):
        raw_str = raw_qms.strip()
    elif isinstance(raw_qms, dict):
        for key in ("name", "qms", "nuvosql", "nuvo", "*"):
            val = raw_qms.get(key)
            if isinstance(val, str) and val.strip():
                raw_str = val.strip()
                break

    if not raw_str:
        return "", ""
    canonical = mapping.get(raw_str.lower(), raw_str)
    return raw_str, canonical


def _acquire_file_lock(lock_fp: Any) -> None:
    if os.name == "nt":
        import msvcrt

        # Windows msvcrt.locking locks byte ranges; ensure at least 1 byte exists.
        lock_fp.seek(0, os.SEEK_END)
        if lock_fp.tell() == 0:
            lock_fp.write(b"0")
            lock_fp.flush()
        lock_fp.seek(0)
        msvcrt.locking(lock_fp.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)


def _release_file_lock(lock_fp: Any) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            lock_fp.seek(0)
            msvcrt.locking(lock_fp.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def consume_token_once(
    store_path: Path,
    token_id: str,
    now: int,
    *,
    retention_sec: int = 3600,
) -> bool:
    """Atomically record a one-shot preview token under an exclusive file lock.

    Returns True if the token was unused and is now marked consumed, False if replayed.
    """
    store_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = store_path.with_suffix(store_path.suffix + ".lock")
    with lock_path.open("a+b") as lock_fp:
        _acquire_file_lock(lock_fp)
        try:
            used: dict[str, int] = {}
            if store_path.exists():
                try:
                    raw = json.loads(store_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        used = {
                            str(k): int(v)
                            for k, v in raw.items()
                            if isinstance(v, (int, float))
                        }
                except (OSError, ValueError, TypeError):
                    used = {}

            cutoff = now - retention_sec
            used = {k: v for k, v in used.items() if v >= cutoff}
            if token_id in used:
                return False

            used[token_id] = now
            payload = json.dumps(used, ensure_ascii=False, sort_keys=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{store_path.name}.",
                suffix=".tmp",
                dir=str(store_path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tmp_fp:
                    tmp_fp.write(payload)
                    tmp_fp.flush()
                    os.fsync(tmp_fp.fileno())
                os.replace(tmp_name, store_path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return True
        finally:
            _release_file_lock(lock_fp)
