#!/usr/bin/env python3
"""NuVo QMS-specific operator identity mapping shared across QMS exec adapters."""

from __future__ import annotations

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


def require_dm_only(
    caller: dict[str, Any],
    *,
    error_cls: type[Exception],
    message: str = "Commit operations must be performed in a direct message (DM).",
) -> None:
    """Fail-closed DM check: empty/missing or non-DM chat_type is rejected."""
    chat_type = str(caller.get("chat_type") or "").strip().lower()
    if chat_type not in ("direct", "dm", "single", "private"):
        raise error_cls("DM_ONLY", message)


def resolve_qms_state_path(
    filename: str,
    *,
    env_override: str = "",
    subdir: str = "sessions",
) -> Path:
    """Resolve a controlled state path under NUVO_QMS_ROOT / NUVO_STATE_DIR (never %TEMP%)."""
    import os

    if env_override:
        custom = str(os.environ.get(env_override) or "").strip()
        if custom:
            return Path(custom)
    for root_env in ("NUVO_QMS_ROOT", "NUVO_STATE_DIR"):
        root = str(os.environ.get(root_env) or "").strip()
        if root:
            base = Path(root)
            return (base / subdir / filename) if subdir else (base / filename)
    fallback_base = Path(__file__).resolve().parents[2] / "state"
    return (fallback_base / subdir / filename) if subdir else (fallback_base / filename)
