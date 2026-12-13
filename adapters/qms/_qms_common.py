#!/usr/bin/env python3
"""NuVo QMS-specific operator identity mapping shared across QMS exec adapters."""

from __future__ import annotations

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
