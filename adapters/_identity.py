#!/usr/bin/env python3
"""Shared identity & operator resolution SSOT (`caller` -> `permissions.json` -> legacy map).

Pure stdlib module aligning with `services/sksoft_erp/erpquery/erp_query.py` and
`services/kustom_qms/qmsquery/qms_query.py`.

Env vars:
- `NUVO_PERMISSIONS_FILE` (primary repo SSOT env var; empty string disables SSOT)
- `DWS_PERMISSIONS_FILE` (alias checked only when `NUVO_PERMISSIONS_FILE` is absent)
- `NUVO_ERP_WECOM_MAP` / `DWS_ERP_WECOM_MAP` (legacy ERP map fallback)
- `DWS_QMS_WECOM_MAP` / `QMS_WECOM_MAP` (legacy QMS map fallback)
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters._export_deliver import is_bare_id_allowed_for_channel, parse_caller_identity
from adapters._two_phase import AdapterError

SAFE_ERP_BH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,29}$")


def permissions_file_path(
    explicit_path: str | Path | None = None,
    *,
    default_candidates: tuple[Path, ...] = (),
) -> Path | None:
    """Resolve `permissions.json` path.

    Explicitly setting `NUVO_PERMISSIONS_FILE=""` (or `DWS_PERMISSIONS_FILE=""` when
    `NUVO_PERMISSIONS_FILE` is unset) disables SSOT lookup and returns `None`.
    """
    if explicit_path is not None:
        raw = str(explicit_path).strip()
        return Path(raw) if raw else None
    for key in ("NUVO_PERMISSIONS_FILE", "DWS_PERMISSIONS_FILE"):
        if key in os.environ:
            raw = (os.environ.get(key) or "").strip()
            return Path(raw) if raw else None
    for cand in default_candidates:
        if cand.is_file():
            return cand
    return None


def perm_id_candidates(raw_id: str) -> set[str]:
    """Match `_perm_id_candidates` in `erp_query.py` and `qms_query.py`."""
    s = str(raw_id or "").strip()
    if not s:
        return set()
    low = s.lower()
    prefix = ""
    if low.startswith("dws:"):
        bare = s[4:].strip()
        prefix = "dws"
    elif low.startswith("wecom:"):
        bare = s[6:].strip()
        prefix = "wecom"
    elif low.startswith("dingtalk:"):
        bare = s[9:].strip()
        prefix = "dws"
    else:
        bare = s
    if not bare:
        return set()
    if bare.startswith("wob_"):
        return {bare, f"wecom:{bare}", f"dws:{bare}"}
    if prefix == "wecom":
        return {bare, f"wecom:{bare}"}
    return {bare, f"dws:{bare}"}


def caller_identity(caller: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return `(channel, raw_contact_id, bare_contact_id)` strictly from gateway `caller`."""
    raw = str(caller.get("contact_id") or "").strip()
    if not raw:
        raw = str(caller.get("principal") or "").strip()
    if not raw:
        ch = str(caller.get("channel") or "dws").strip().lower() or "dws"
        return ("dws" if ch == "dingtalk" else ch), "", ""
    try:
        channel, bare = parse_caller_identity({**caller, "contact_id": raw})
    except ValueError as exc:
        raise AdapterError("CHANNEL_MISMATCH", str(exc)) from exc
    return channel, raw, bare


def map_candidates(channel: str, raw_cid: str, bare_cid: str) -> list[str]:
    """Return ordered channel-qualified (and channel-safe bare) legacy map lookup keys."""
    candidates: list[str] = []
    if bare_cid:
        candidates.append(f"{channel}:{bare_cid}")
    if raw_cid and raw_cid != bare_cid and ":" in raw_cid:
        pref = raw_cid.split(":", 1)[0].strip().lower()
        norm_pref = "dws" if pref == "dingtalk" else pref
        if norm_pref == channel:
            candidates.append(raw_cid)
    if is_bare_id_allowed_for_channel(channel, bare_cid):
        candidates.append(bare_cid)
    return list(dict.fromkeys(c for c in candidates if c))


def extract_db_bh_from_mapping(mapping: Mapping[str, Any], database: str) -> str:
    """Extract ERP operator code from a per-db mapping (`{db: op}` with optional `*` wildcard)."""
    norm_db = database.strip().lower()
    lowered: dict[str, str] = {}
    for k, v in mapping.items():
        if not isinstance(k, str) or not k.strip():
            continue
        if v is None:
            continue
        if not isinstance(v, str):
            raise AdapterError(
                "INVALID_ERP_ACCOUNT",
                f"ERP account mapping for {k!r} must be a string, got {type(v).__name__}.",
            )
        val = v.strip()
        if val:
            lowered[k.strip().lower()] = val
    return lowered.get(norm_db) or lowered.get("*") or ""


def _load_permissions_identities(perm_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(perm_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise AdapterError("CONFIG_UNAVAILABLE", f"permissions.json 不可读：{exc}") from exc
    identities = data.get("identities") if isinstance(data, dict) else None
    if not isinstance(identities, dict):
        raise AdapterError("CONFIG_UNAVAILABLE", "permissions.json 缺少有效的 identities 对象。")
    return identities


def _match_identity_entry(
    raw_id: str,
    *,
    perm_path: Path,
) -> tuple[str, dict[str, Any]] | None:
    """Return `(identity_name, identity_dict)` if enrolled as a dict in `permissions.json`.

    Returns `None` only when not enrolled or when matched entry is a legacy list-only alias
    (allowing transparent fallback to legacy map). Raises `AdapterError` on conflict or bad file.
    """
    cands = perm_id_candidates(raw_id)
    if not cands:
        return None
    identities = _load_permissions_identities(perm_path)
    hits: list[tuple[str, Any]] = []
    for pname, pval in identities.items():
        if isinstance(pval, list):
            ids = pval
        elif isinstance(pval, dict):
            ids = pval.get("ids")
        else:
            continue
        if isinstance(ids, list) and any(isinstance(i, str) and i.strip() in cands for i in ids):
            hits.append((str(pname), pval))
    if not hits:
        return None
    if len(hits) > 1:
        names = ",".join(sorted(name for name, _ in hits))
        raise AdapterError(
            "IDENTITY_CONFLICT",
            f"permissions.json 中 {raw_id} 绑定了多个身份（{names}），拒绝解析以免串号。",
        )
    if not isinstance(hits[0][1], dict):
        return None
    return hits[0][0], hits[0][1]


def lookup_erp_in_permissions(
    raw_id: str,
    database: str | None = None,
    *,
    permissions_path: str | Path | None = None,
    default_candidates: tuple[Path, ...] = (),
) -> tuple[str, dict[str, str], dict[str, Any]] | None:
    """Look up ERP operator binding in `permissions.json` SSOT.

    Returns `(selected_bh, bh_by_db, entry_meta)` when a dict identity matches,
    or `None` when SSOT is disabled/missing, user is unenrolled, or user is a list-only alias.
    Once a dict identity matches, missing/invalid/`ask` bindings fail closed with `AdapterError`.
    """
    perm_path = permissions_file_path(permissions_path, default_candidates=default_candidates)
    if perm_path is None or not perm_path.is_file():
        return None
    matched = _match_identity_entry(raw_id, perm_path=perm_path)
    if matched is None:
        return None
    pname, entry = matched
    accts = entry.get("accounts")
    if accts is None:
        raise AdapterError("UNBOUND_ERP_ACCOUNT", "该用户尚未绑定 ERP 账号（需先经管理员核实绑定）。")
    if not isinstance(accts, dict):
        raise AdapterError("INVALID_ERP_ACCOUNT", f"permissions.json 中 {raw_id} 的 accounts 格式无效。")
    if "erp" not in accts or accts["erp"] is None:
        raise AdapterError("UNBOUND_ERP_ACCOUNT", "该用户尚未绑定 ERP 账号（需先经管理员核实绑定）。")
    raw_erp = accts["erp"]
    target_db = database.strip().lower() if isinstance(database, str) and database.strip() else "newnuvo"

    if isinstance(raw_erp, str):
        bh = raw_erp.strip()
        if not bh:
            raise AdapterError("UNBOUND_ERP_ACCOUNT", "该用户尚未绑定 ERP 账号（需先经管理员核实绑定）。")
        if bh.lower() == "ask":
            raise AdapterError("UNBOUND_ERP_ACCOUNT", "该用户的 ERP 绑定待管理员审批（bh=ask）。")
        if not SAFE_ERP_BH_RE.match(bh) or ".." in bh or bh.startswith("-"):
            raise AdapterError("INVALID_ERP_ACCOUNT", f"绑定的 ERP 操作员编号格式无效：{bh!r}")
        return bh, {}, {"identity": pname, "entry": entry}

    if isinstance(raw_erp, dict):
        if not raw_erp:
            raise AdapterError("UNBOUND_ERP_ACCOUNT", "该用户尚未绑定 ERP 账号（需先经管理员核实绑定）。")
        bh_by_db: dict[str, str] = {}
        for k, v in raw_erp.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise AdapterError(
                    "INVALID_ERP_ACCOUNT",
                    f"permissions.json 中 {raw_id} 的 accounts.erp 含非字符串值。",
                )
            dk, dv = k.strip().lower(), v.strip()
            if not dk or not dv:
                raise AdapterError(
                    "INVALID_ERP_ACCOUNT",
                    f"permissions.json 中 {raw_id} 的 accounts.erp 含空键或空值。",
                )
            if dv.lower() == "ask":
                raise AdapterError(
                    "UNBOUND_ERP_ACCOUNT",
                    f"该用户的 ERP 绑定待管理员审批（{dk}=ask）。",
                )
            bh_by_db[dk] = dv
        if "newnuvo" not in bh_by_db:
            raise AdapterError(
                "UNBOUND_ERP_ACCOUNT",
                "permissions.json 中 accounts.erp 缺少主账套 newnuvo 绑定。",
            )
        selected = bh_by_db.get(target_db) or bh_by_db["newnuvo"]
        if not SAFE_ERP_BH_RE.match(selected) or ".." in selected or selected.startswith("-"):
            raise AdapterError("INVALID_ERP_ACCOUNT", f"绑定的 ERP 操作员编号格式无效：{selected!r}")
        return selected, bh_by_db, {"identity": pname, "entry": entry}

    raise AdapterError("INVALID_ERP_ACCOUNT", f"permissions.json 中 {raw_id} 的 accounts.erp 格式无效。")


def lookup_qms_in_permissions(
    raw_id: str,
    database: str = "nuvo",
    *,
    permissions_path: str | Path | None = None,
    default_candidates: tuple[Path, ...] = (),
) -> tuple[str, str] | None:
    """Look up QMS operator binding in `permissions.json` SSOT.

    Returns `(account_name, folder_label)` when a dict identity matches, or `None` when
    SSOT is disabled/missing, user is unenrolled, or user is a list-only alias.
    String `accounts.qms` maps to `nuvo` only, matching `qms_query.py`.
    """
    perm_path = permissions_file_path(permissions_path, default_candidates=default_candidates)
    if perm_path is None or not perm_path.is_file():
        return None
    matched = _match_identity_entry(raw_id, perm_path=perm_path)
    if matched is None:
        return None
    _, entry = matched
    accts = entry.get("accounts")
    if accts is None:
        raise AdapterError(
            "UNBOUND_QMS_ACCOUNT",
            "你还没有开通质量系统查询。请告诉我你的质量系统登录账号，我核对后给你开通。",
        )
    if not isinstance(accts, dict):
        raise AdapterError("INVALID_QMS_ACCOUNT", f"permissions.json 中 {raw_id} 的 accounts 格式无效。")
    if "qms" not in accts or accts["qms"] is None:
        raise AdapterError(
            "UNBOUND_QMS_ACCOUNT",
            "你还没有开通质量系统查询。请告诉我你的质量系统登录账号，我核对后给你开通。",
        )
    raw_qms = accts["qms"]
    target_db = str(database or "nuvo").strip().lower()
    if isinstance(raw_qms, str):
        name = raw_qms.strip()
        if not name:
            raise AdapterError(
                "UNBOUND_QMS_ACCOUNT",
                "你还没有开通质量系统查询。请告诉我你的质量系统登录账号，我核对后给你开通。",
            )
        if name.lower() == "ask":
            raise AdapterError(
                "UNBOUND_QMS_ACCOUNT",
                "你的质量系统查询已经登记，还在等管理员确认，确认后就能用了。",
            )
        if target_db != "nuvo":
            raise AdapterError("UNBOUND_QMS_ACCOUNT", "你的账号还没有关联到这部分数据，我去请管理员补上。")
        return name, name
    if isinstance(raw_qms, dict):
        if not raw_qms:
            raise AdapterError(
                "UNBOUND_QMS_ACCOUNT",
                "你还没有开通质量系统查询。请告诉我你的质量系统登录账号，我核对后给你开通。",
            )
        norm: dict[str, str] = {}
        for k, v in raw_qms.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise AdapterError(
                    "INVALID_QMS_ACCOUNT",
                    f"permissions.json 中 {raw_id} 的 accounts.qms 含非字符串值。",
                )
            dk, dv = k.strip().lower(), v.strip()
            if not dk or not dv:
                raise AdapterError(
                    "INVALID_QMS_ACCOUNT",
                    f"permissions.json 中 {raw_id} 的 accounts.qms 含空键或空值。",
                )
            norm[dk] = dv
        name = norm.get(target_db)
        if not name:
            raise AdapterError("UNBOUND_QMS_ACCOUNT", "你的账号还没有关联到这部分数据，我去请管理员补上。")
        if name.lower() == "ask":
            raise AdapterError(
                "UNBOUND_QMS_ACCOUNT",
                "你的质量系统查询已经登记，还在等管理员确认，确认后就能用了。",
            )
        folder_label = norm.get("nuvo") or name
        return name, folder_label
    raise AdapterError("INVALID_QMS_ACCOUNT", f"permissions.json 中 {raw_id} 的 accounts.qms 格式无效。")


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _lookup_erp_caller_claim(caller: Mapping[str, Any], database: str) -> tuple[bool, str]:
    has_claims = "account" in caller or "accounts" in caller
    account = caller.get("account")
    if account is None and "accounts" in caller:
        raw_accounts = caller.get("accounts")
        if raw_accounts is not None and not isinstance(raw_accounts, dict):
            raise AdapterError(
                "INVALID_ERP_ACCOUNT",
                f"Caller accounts claim must be an object, got {type(raw_accounts).__name__}.",
            )
        if isinstance(raw_accounts, dict):
            account = raw_accounts.get("erp")
    if isinstance(account, dict):
        return has_claims, extract_db_bh_from_mapping(account, database)
    if isinstance(account, str):
        if account.strip():
            raise AdapterError(
                "AMBIGUOUS_ACCOUNT_BINDING",
                'ERP account binding must be an explicit per-database object (e.g. {"newnuvo": "op"}).',
                details={"database": database, "principal": caller.get("principal")},
            )
        return has_claims, ""
    if account is not None:
        raise AdapterError(
            "INVALID_ERP_ACCOUNT",
            f"ERP account binding must be a database mapping object, got {type(account).__name__}.",
        )
    return has_claims, ""


def _validate_erp_bh(
    bh: str,
    *,
    pattern: re.Pattern[str] = SAFE_ERP_BH_RE,
    message: str | None = None,
) -> str:
    if not pattern.match(bh) or ".." in bh or bh.startswith("-"):
        raise AdapterError("INVALID_ERP_ACCOUNT", message or f"Invalid bound ERP operator code {bh!r}")
    return bh


def extract_wecom_map_entry_bh(
    entry: Any,
    database: str | None,
    caller: Mapping[str, Any] | None = None,
    *,
    key: str = "",
    is_bridge_schema: bool = False,
    allowed_databases: tuple[str, ...] | frozenset[str] | None = None,
    check_dbs: bool = True,
) -> str:
    """Extract ERP operator code from a wecom-map entry (bridge `by_wecom_id` or flat schema).

    Honors `bh_by_db` overrides, rejects pending `ask` bindings, and enforces optional
    `dbs` allowlist restrictions when `database` is specified.
    """
    norm_db = (database or "").strip().lower()
    principal = caller.get("principal") if isinstance(caller, Mapping) else None
    if entry is None:
        return ""
    if isinstance(entry, dict):
        if isinstance(entry.get("erp"), dict):
            return extract_db_bh_from_mapping(entry["erp"], norm_db or "newnuvo")
        if is_bridge_schema:
            if "bh" not in entry and "bh_by_db" not in entry:
                return ""
            bh_val = ""
            raw_by_db = entry.get("bh_by_db")
            if norm_db and isinstance(raw_by_db, dict):
                for k, v in raw_by_db.items():
                    if isinstance(k, str) and k.strip().lower() == norm_db and v is not None:
                        if not isinstance(v, str):
                            raise AdapterError(
                                "INVALID_ERP_ACCOUNT",
                                f"ERP wecom map bh_by_db[{k!r}] for {key!r} must be a string, got {type(v).__name__}.",
                            )
                        bh_val = v.strip()
                        break
            if not bh_val:
                raw_bh = entry.get("bh")
                if raw_bh is None:
                    return ""
                if not isinstance(raw_bh, str):
                    raise AdapterError(
                        "INVALID_ERP_ACCOUNT",
                        f"ERP wecom map bh for {key!r} must be a string, got {type(raw_bh).__name__}.",
                    )
                bh_val = raw_bh.strip()
            if not bh_val or bh_val.lower() == "ask":
                raise AdapterError(
                    "UNBOUND_ERP_ACCOUNT",
                    f"ERP wecom binding for {key!r} requires manual admin approval.",
                    details={"database": norm_db or None, "principal": principal},
                )
            if check_dbs and norm_db:
                raw_dbs = entry.get("dbs")
                if raw_dbs is None:
                    if allowed_databases is not None and norm_db not in allowed_databases:
                        return ""
                else:
                    if not isinstance(raw_dbs, list) or not all(isinstance(d, str) for d in raw_dbs):
                        raise AdapterError(
                            "INVALID_ERP_ACCOUNT",
                            f"ERP wecom map dbs for {key!r} must be a list of strings.",
                        )
                    norm_dbs = {d.strip().lower() for d in raw_dbs if d.strip()}
                    if norm_db not in norm_dbs:
                        raise AdapterError(
                            "UNBOUND_ERP_ACCOUNT",
                            f"当前账号未授权访问账套 {norm_db!r}。",
                            details={"database": norm_db, "principal": principal},
                        )
            return bh_val
        return extract_db_bh_from_mapping(entry, norm_db or "newnuvo")
    if isinstance(entry, str):
        stripped = entry.strip()
        if not stripped:
            return ""
        if is_bridge_schema and stripped.lower() == "ask":
            raise AdapterError(
                "UNBOUND_ERP_ACCOUNT",
                f"ERP wecom binding for {key!r} requires manual admin approval.",
                details={"database": norm_db or None, "principal": principal},
            )
        raise AdapterError(
            "AMBIGUOUS_ACCOUNT_BINDING",
            'ERP wecom map entry must be an explicit per-database object (e.g. {"newnuvo": "op"}).',
            details={"database": norm_db or None, "principal": principal},
        )
    raise AdapterError(
        "INVALID_ERP_ACCOUNT",
        f"ERP wecom map entry for {key!r} must be a database mapping object, got {type(entry).__name__}.",
    )


def _lookup_erp_wecom_map_bridge(
    caller: Mapping[str, Any],
    database: str | None,
    map_path: Path,
    *,
    strict_read: bool = False,
    check_dbs: bool = True,
    allowed_databases: tuple[str, ...] | frozenset[str] | None = None,
    allow_wecom_id_field: bool = False,
) -> tuple[str, str] | None:
    """Look up caller in bridge-schema `by_wecom_id` of `erp-wecom-map.json`."""
    if not map_path.is_file():
        return None
    channel, raw_cid, bare_cid = caller_identity(caller)
    candidates = map_candidates(channel, raw_cid, bare_cid)
    if allow_wecom_id_field:
        raw_wecom = caller.get("wecom_id")
        if isinstance(raw_wecom, str) and raw_wecom.strip():
            candidates = list(dict.fromkeys([*candidates, raw_wecom.strip()]))
    if not candidates:
        return None
    if strict_read:
        try:
            data = json.loads(map_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise AdapterError("CONFIG_UNAVAILABLE", f"绑定表不可读：{exc}") from exc
        mapping = data if isinstance(data, dict) else {}
    else:
        mapping = _load_json_dict(map_path)
    by_wecom = mapping.get("by_wecom_id")
    if not isinstance(by_wecom, dict):
        return None
    for key in candidates:
        if key not in by_wecom:
            continue
        bh = extract_wecom_map_entry_bh(
            by_wecom[key],
            database,
            caller,
            key=key,
            is_bridge_schema=True,
            allowed_databases=allowed_databases,
            check_dbs=check_dbs,
        )
        if not bh:
            raise AdapterError(
                "UNBOUND_ERP_ACCOUNT",
                "该用户的 ERP 绑定待管理员审批或未完成绑定。",
                details={"database": (database or "").strip().lower() or None, "principal": caller.get("principal")},
            )
        return key, bh
    return None


def _lookup_erp_legacy_map(
    caller: Mapping[str, Any],
    database: str,
    map_path: Path,
    *,
    allowed_databases: tuple[str, ...] | frozenset[str] | None = None,
) -> str:
    bridge_hit = _lookup_erp_wecom_map_bridge(
        caller,
        database,
        map_path,
        strict_read=False,
        check_dbs=True,
        allowed_databases=allowed_databases,
        allow_wecom_id_field=True,
    )
    if bridge_hit is not None:
        return bridge_hit[1]

    mapping = _load_json_dict(map_path)
    if not mapping:
        return ""
    norm_db = database.strip().lower()
    meta_keys = {"_doc", "by_wecom_id", "by_wecom_name"}
    for field in ("wecom_id", "principal", "contact_id"):
        raw_val = caller.get(field)
        if not isinstance(raw_val, str) or not raw_val.strip():
            continue
        key = raw_val.strip()
        if key in meta_keys or key not in mapping:
            continue
        bh = extract_wecom_map_entry_bh(
            mapping[key],
            norm_db,
            caller,
            key=key,
            is_bridge_schema=False,
            allowed_databases=allowed_databases,
        )
        if bh:
            return bh
    return ""


def resolve_erp_operator(
    caller: Mapping[str, Any],
    database: str = "newnuvo",
    *,
    permissions_path: str | Path | None = None,
    wecom_map_path: str | Path | None = None,
    default_perm_candidates: tuple[Path, ...] = (),
    allow_map_fallback_with_claims: bool = False,
    allowed_databases: tuple[str, ...] | frozenset[str] | None = None,
    bh_pattern: re.Pattern[str] = SAFE_ERP_BH_RE,
) -> str:
    """Resolve ERP operator code with priority: `caller` -> `permissions.json` -> legacy map.

    When `caller` carries explicit `account`/`accounts` claims and
    `allow_map_fallback_with_claims=False` (default), missing bindings fail closed
    without falling back to files (preventing stale map resurrection in gateway mode).
    """
    norm_db = (database or "newnuvo").strip().lower()
    has_claims, claim_bh = _lookup_erp_caller_claim(caller, norm_db)
    if claim_bh:
        return _validate_erp_bh(claim_bh, pattern=bh_pattern)
    if has_claims and not allow_map_fallback_with_claims:
        raise AdapterError(
            "UNBOUND_ERP_ACCOUNT",
            f"Current user ({caller.get('principal') or 'unknown'}) has no ERP operator bound for database {norm_db!r}.",
            details={"database": norm_db, "principal": caller.get("principal")},
        )

    channel, raw_cid, bare_cid = caller_identity(caller)
    perm_lookup_ids: list[str] = []
    lookup_id = raw_cid or (f"{channel}:{bare_cid}" if bare_cid else "")
    if lookup_id:
        perm_lookup_ids.append(lookup_id)
    raw_wecom = caller.get("wecom_id")
    if isinstance(raw_wecom, str) and raw_wecom.strip():
        wecom_id = raw_wecom.strip()
        if ":" in wecom_id:
            perm_lookup_ids.append(wecom_id)
        else:
            perm_lookup_ids.append(f"wecom:{wecom_id}")
            perm_lookup_ids.append(wecom_id)
    for pid in dict.fromkeys(perm_lookup_ids):
        perm_hit = lookup_erp_in_permissions(
            pid,
            norm_db,
            permissions_path=permissions_path,
            default_candidates=default_perm_candidates,
        )
        if perm_hit is not None:
            return _validate_erp_bh(perm_hit[0], pattern=bh_pattern)

    map_path: Path | None = None
    if wecom_map_path is not None:
        map_path = Path(wecom_map_path)
    else:
        for env_key in ("NUVO_ERP_WECOM_MAP", "DWS_ERP_WECOM_MAP"):
            val = (os.environ.get(env_key) or "").strip()
            if val:
                map_path = Path(val)
                break
    if map_path is not None:
        bh = _lookup_erp_legacy_map(caller, norm_db, map_path, allowed_databases=allowed_databases)
        if bh:
            return _validate_erp_bh(bh, pattern=bh_pattern)

    raise AdapterError(
        "UNBOUND_ERP_ACCOUNT",
        f"Current user ({caller.get('principal') or 'unknown'}) has no ERP operator bound for database {norm_db!r}.",
        details={"database": norm_db, "principal": caller.get("principal")},
    )


def resolve_erp_adapter_binding(
    caller: Mapping[str, Any],
    database: str | None = None,
    *,
    permissions_path: str | Path | None = None,
    wecom_map_path: str | Path | None = None,
    default_perm_candidates: tuple[Path, ...] = (),
    default_map_candidates: tuple[Path, ...] = (),
    map_env_keys: tuple[str, ...] = ("DWS_ERP_WECOM_MAP",),
    bh_pattern: re.Pattern[str] = SAFE_ERP_BH_RE,
    strict_map_read: bool = False,
    allow_caller_claims_fallback: bool = True,
    unbound_message: str | None = None,
    invalid_bh_message: str | None = None,
) -> tuple[str, str]:
    """Resolve `(matched_id_key, operator_bh)` for ERP adapters: `permissions.json` -> `erp-wecom-map.json` -> `caller` claims.

    Returns `(lookup_id, bh)` on `permissions.json` hit, `(matched_map_key, bh)` on `by_wecom_id` hit,
    or `("", bh)` when resolved from gateway `caller.account`/`caller.accounts.erp`.
    """
    channel, raw_cid, bare_cid = caller_identity(caller)
    lookup_id = f"{channel}:{bare_cid}" if bare_cid else raw_cid
    if lookup_id:
        perm_hit = lookup_erp_in_permissions(
            lookup_id,
            database,
            permissions_path=permissions_path,
            default_candidates=default_perm_candidates,
        )
        if perm_hit is not None:
            bh = _validate_erp_bh(perm_hit[0], pattern=bh_pattern, message=invalid_bh_message)
            return lookup_id, bh

    map_path: Path | None = None
    if wecom_map_path is not None:
        map_path = Path(wecom_map_path)
    else:
        for env_key in map_env_keys:
            val = (os.environ.get(env_key) or "").strip()
            if val:
                map_path = Path(val)
                break
        if map_path is None:
            for cand in default_map_candidates:
                if cand.is_file():
                    map_path = cand
                    break
            if map_path is None and default_map_candidates:
                map_path = default_map_candidates[0]

    if map_path is not None:
        bridge_hit = _lookup_erp_wecom_map_bridge(
            caller,
            database,
            map_path,
            strict_read=strict_map_read,
            check_dbs=bool(database),
        )
        if bridge_hit is not None:
            key, bh = bridge_hit
            return key, _validate_erp_bh(bh, pattern=bh_pattern, message=invalid_bh_message)

    if allow_caller_claims_fallback and ("account" in caller or "accounts" in caller):
        norm_db = (database or "newnuvo").strip().lower()
        _, claim_bh = _lookup_erp_caller_claim(caller, norm_db)
        if not claim_bh:
            raise AdapterError(
                "UNBOUND_ERP_ACCOUNT",
                unbound_message
                or f"Current user ({caller.get('principal') or 'unknown'}) has no ERP operator bound for database {norm_db!r}.",
                details={"database": norm_db, "principal": caller.get("principal")},
            )
        return "", _validate_erp_bh(claim_bh, pattern=bh_pattern, message=invalid_bh_message)

    raise AdapterError(
        "UNBOUND_ERP_ACCOUNT",
        unbound_message or "当前账号尚未绑定 ERP 操作员，请先联系管理员完成绑定。",
        details={"contact_id": bare_cid or None},
    )


def resolve_qms_operator(
    caller: Mapping[str, Any],
    database: str = "nuvo",
    *,
    permissions_path: str | Path | None = None,
    wecom_map_path: str | Path | None = None,
    default_perm_candidates: tuple[Path, ...] = (),
) -> tuple[str, str]:
    """Resolve QMS `(account_name, folder_label)`: `caller` -> `permissions.json` -> legacy map."""
    norm_db = (database or "nuvo").strip().lower()
    raw_accounts = caller.get("accounts")
    if isinstance(raw_accounts, dict) and "qms" in raw_accounts:
        raw_qms = raw_accounts["qms"]
        if isinstance(raw_qms, str):
            val = raw_qms.strip()
            if not val or val.lower() == "ask":
                raise AdapterError("UNBOUND_QMS_ACCOUNT", "当前账号尚未完成 QMS 账号绑定。")
            if norm_db != "nuvo":
                raise AdapterError("UNBOUND_QMS_ACCOUNT", "你的账号还没有关联到这部分数据，我去请管理员补上。")
            return val, val
        if isinstance(raw_qms, dict):
            lowered = {
                k.strip().lower(): v.strip()
                for k, v in raw_qms.items()
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
            }
            val = lowered.get(norm_db) or ""
            if not val or val.lower() == "ask":
                raise AdapterError("UNBOUND_QMS_ACCOUNT", "你的账号还没有关联到这部分数据，我去请管理员补上。")
            return val, lowered.get("nuvo") or val
        if raw_qms is None:
            raise AdapterError("UNBOUND_QMS_ACCOUNT", "当前账号尚未绑定 QMS 账号。")
        raise AdapterError("INVALID_QMS_ACCOUNT", "caller.accounts.qms 格式无效。")

    channel, raw_cid, bare_cid = caller_identity(caller)
    lookup_id = raw_cid or (f"{channel}:{bare_cid}" if bare_cid else "")
    if lookup_id:
        perm_hit = lookup_qms_in_permissions(
            lookup_id,
            norm_db,
            permissions_path=permissions_path,
            default_candidates=default_perm_candidates,
        )
        if perm_hit is not None:
            return perm_hit

    map_path: Path | None = None
    if wecom_map_path is not None:
        map_path = Path(wecom_map_path)
    else:
        for env_key in ("DWS_QMS_WECOM_MAP", "QMS_WECOM_MAP"):
            val = (os.environ.get(env_key) or "").strip()
            if val:
                map_path = Path(val)
                break
    if map_path is not None and bare_cid:
        data = _load_json_dict(map_path)
        by_id = data.get("by_wecom_id")
        if isinstance(by_id, dict):
            for key in map_candidates(channel, raw_cid, bare_cid):
                if key not in by_id:
                    continue
                ent = by_id[key]
                if not isinstance(ent, dict):
                    break
                name_val = ""
                if norm_db == "nuvo":
                    raw_n = ent.get("name") or ent.get("yxq")
                    name_val = raw_n.strip() if isinstance(raw_n, str) else ""
                else:
                    raw_n = ent.get(norm_db)
                    name_val = raw_n.strip() if isinstance(raw_n, str) else ""
                if not name_val or name_val.lower() == "ask":
                    raise AdapterError("UNBOUND_QMS_ACCOUNT", "当前账号尚未完成 QMS 账号绑定。")
                label_raw = ent.get("name") or ent.get("yxq") or name_val
                label = label_raw.strip() if isinstance(label_raw, str) and label_raw.strip() else name_val
                return name_val, label

    raise AdapterError("UNBOUND_QMS_ACCOUNT", "当前账号尚未绑定 QMS 账号。")


def resolve_qms_operator_label(
    channel: str,
    bare_uid: str,
    *,
    permissions_path: str | Path | None = None,
    wecom_map_path: str | Path | None = None,
    default_perm_candidates: tuple[Path, ...] = (),
) -> str:
    """Resolve display/folder label for a QMS user (`permissions.json` -> legacy map -> `bare_uid`)."""
    if not bare_uid:
        return bare_uid
    norm_ch = "dws" if str(channel or "").strip().lower() == "dingtalk" else (str(channel or "dws").strip().lower() or "dws")
    perm_path = permissions_file_path(permissions_path, default_candidates=default_perm_candidates)
    if perm_path is not None and perm_path.is_file():
        try:
            matched = _match_identity_entry(f"{norm_ch}:{bare_uid}", perm_path=perm_path)
        except AdapterError:
            matched = None
        if matched is not None:
            pname, entry = matched
            accts = entry.get("accounts")
            if isinstance(accts, dict):
                raw_qms = accts.get("qms")
                if isinstance(raw_qms, str) and raw_qms.strip() and raw_qms.strip().lower() != "ask":
                    return raw_qms.strip()
                if isinstance(raw_qms, dict):
                    nuvo_val = raw_qms.get("nuvo")
                    if isinstance(nuvo_val, str) and nuvo_val.strip() and nuvo_val.strip().lower() != "ask":
                        return nuvo_val.strip()
                    for v in raw_qms.values():
                        if isinstance(v, str) and v.strip() and v.strip().lower() != "ask":
                            return v.strip()
            raw_name = entry.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                return raw_name.strip()
            if pname.strip():
                return pname.strip()

    if wecom_map_path is not None:
        data = _load_json_dict(Path(wecom_map_path))
        by_id = data.get("by_wecom_id")
        if isinstance(by_id, dict):
            prefixed_key = f"{norm_ch}:{bare_uid}"
            ent = by_id.get(prefixed_key)
            if ent is None and prefixed_key not in by_id and is_bare_id_allowed_for_channel(norm_ch, bare_uid):
                ent = by_id.get(bare_uid)
            if isinstance(ent, dict):
                label = ent.get("name") or ent.get("yxq")
                if isinstance(label, str) and label.strip():
                    return label.strip()
    return bare_uid
