#!/usr/bin/env python3
"""Deterministic SSOT reconciler: permissions.json <-> erp/qms-wecom-map.json.

Modes:
  --check              Read-only drift check across all non-wob_* entries (exit 1 on drift).
  --import-from-maps   One-time additive/upgrade import from legacy maps into permissions.json
                       (refuses conflicting non-superset overrides).
  --sync               One-way sync from permissions.json to erp-wecom-map.json &
                       qms-wecom-map.json (preserves wob_* entries, _doc, by_wecom_name,
                       and metadata on retained entries; removes stale non-wob_* entries).

Pure stdlib. Never prints secrets or modifies files in --check / --dry-run mode.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_PERMISSIONS_FILE = r"D:\work\erp-pilot\permissions.json"
DEFAULT_ERP_MAP_FILE = r"D:\work\sksoft-erp\erp-wecom-map.json"
DEFAULT_QMS_MAP_FILE = r"D:\work\kustom-qms\qms-wecom-map.json"
BACKUP_TAG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
VALID_QMS_DBS = frozenset({"nuvo", "kustom"})


@contextlib.contextmanager
def file_lock(path: Path):
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            if os.fstat(fh.fileno()).st_size == 0:
                fh.write(" ")
                fh.flush()
            deadline = time.monotonic() + 15.0
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"lock timeout: {lock_path}") from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def read_json_with_format(path: Path) -> tuple[dict[str, Any], bool, bool]:
    raw = path.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    use_crlf = b"\r\n" in raw
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} root must be a JSON object")
    return data, has_bom, use_crlf


def atomic_write_json(path: Path, data: dict[str, Any], *, has_bom: bool = False, use_crlf: bool = False) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if use_crlf:
        text = text.replace("\n", "\r\n")
    encoding = "utf-8-sig" if has_bom else "utf-8"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def maybe_backup(path: Path, backup_tag: str | None) -> str:
    if not backup_tag or not path.is_file():
        return ""
    if not BACKUP_TAG_RE.fullmatch(backup_tag):
        raise ValueError(f"invalid backup tag: {backup_tag!r}")
    bak = path.with_name(f"{path.name}.bak-{backup_tag}")
    if not bak.exists():
        shutil.copy2(path, bak)
    return str(bak)


def extract_channel_uids(ids: Any) -> list[str]:
    """Extract non-WeCom bare user IDs (e.g. 'dws:123' -> '123')."""
    if not isinstance(ids, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in ids:
        if not isinstance(raw, str):
            continue
        s = raw.strip()
        if not s or s.startswith(("wecom:", "wob_")):
            continue
        uid = s[4:].strip() if s.startswith("dws:") else s
        if uid and not uid.startswith("wob_") and uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def parse_erp_strict(raw: Any, *, require_dict: bool = False) -> tuple[tuple[str, dict[str, str]] | None, str]:
    """Strictly normalize ERP binding to `(default_bh, overrides_by_db)` with error string."""
    if raw is None:
        return None, ""
    if isinstance(raw, str):
        bh = raw.strip()
        if not bh:
            return (None, "empty_erp_account") if require_dict else (None, "")
        if bh.lower() == "ask":
            return (None, "pending_ask_erp_account") if require_dict else (None, "")
        if require_dict:
            return None, "bare_string_erp_account"
        return (bh, {}), ""
    if isinstance(raw, dict):
        # Supports both permissions.json dict {"newnuvo": "zly", "hangka": "CKZW"}
        # and erp-wecom-map.json entry {"bh": "zly", "bh_by_db": {"hangka": "CKZW"}}.
        if "bh" in raw or "bh_by_db" in raw:
            if raw.get("pending") or raw.get("disabled"):
                return None, ""
            if raw.get("dbs") is not None:
                return None, "legacy_dbs_field_unsupported"
            raw_bh = raw.get("bh")
            if raw_bh is not None and not isinstance(raw_bh, str):
                return None, "invalid_bh_type"
            bh = raw_bh.strip() if isinstance(raw_bh, str) else ""
            raw_by_db = raw.get("bh_by_db")
            by_db: dict[str, str] = {}
            if raw_by_db is not None:
                if not isinstance(raw_by_db, dict):
                    return None, "invalid_bh_by_db_type"
                for k, v in raw_by_db.items():
                    if not isinstance(k, str) or not isinstance(v, str):
                        return None, "non_string_bh_by_db_entry"
                    dk, dv = k.strip().lower(), v.strip()
                    if not dk or not dv:
                        return None, "empty_bh_by_db_entry"
                    if dv.lower() == "ask":
                        return None, f"partial_ask:{dk}"
                    by_db[dk] = dv
            if not bh or bh.lower() == "ask":
                if by_db:
                    return None, "missing_default_bh_with_bh_by_db"
                return None, ""
            overrides = {k: v for k, v in sorted(by_db.items()) if k != "newnuvo" and v.lower() != bh.lower()}
            if "newnuvo" in by_db and by_db["newnuvo"].lower() != bh.lower():
                return None, "bh_newnuvo_mismatch"
            return (bh, overrides), ""

        if not raw:
            return None, ""
        by_db = {}
        for k, v in raw.items():
            if not isinstance(k, str) or not isinstance(v, str):
                return None, "non_string_erp_entry"
            dk, dv = k.strip().lower(), v.strip()
            if not dk or not dv:
                return None, "empty_erp_entry"
            if dv.lower() == "ask":
                return None, f"partial_ask:{dk}"
            by_db[dk] = dv
        if "newnuvo" not in by_db:
            return None, "missing_newnuvo"
        default_bh = by_db["newnuvo"]
        overrides = {k: v for k, v in sorted(by_db.items()) if k != "newnuvo" and v.lower() != default_bh.lower()}
        return (default_bh, overrides), ""
    return None, "invalid_erp_type"


def canonical_erp(raw: Any) -> tuple[str, dict[str, str]] | None:
    """Normalize ERP binding to `(default_bh, overrides_by_db)`; returns None if unset/pending/invalid."""
    val, err = parse_erp_strict(raw)
    return None if err else val


def erp_key(val: tuple[str, dict[str, str]]) -> tuple[str, tuple[tuple[str, str], ...]]:
    bh, overrides = val
    return bh.lower(), tuple((k.lower(), v.lower()) for k, v in sorted(overrides.items()))


def canonical_erp_for_perm(val: tuple[str, dict[str, str]]) -> dict[str, str]:
    bh, overrides = val
    out = {"newnuvo": bh}
    for k, v in overrides.items():
        if k.strip().lower() != "newnuvo":
            out[k] = v
    return dict(sorted(out.items()))


def parse_qms_strict(raw: Any) -> tuple[dict[str, str] | None, str]:
    """Strictly normalize QMS binding to `{db: account}` (string maps to `{'nuvo': s}`)."""
    if raw is None:
        return None, ""
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s.lower() == "ask":
            return None, ""
        return {"nuvo": s}, ""
    if isinstance(raw, dict):
        if raw.get("pending") or raw.get("disabled") or raw.get("yxq") == "ask":
            return None, ""
        if "accounts" in raw:
            return parse_qms_strict(raw.get("accounts"))
        # Legacy qms-wecom-map entry without accounts key
        if "name" in raw and ("yxq" in raw or "yhxm" in raw or "ksmc" in raw):
            nm = raw.get("name")
            if isinstance(nm, str) and nm.strip():
                if nm.strip().lower() == "ask":
                    return None, ""
                return {"kustom": nm.strip()}, ""
            return None, ""
        if not raw:
            return None, ""
        out: dict[str, str] = {}
        for k, v in sorted(raw.items()):
            if not isinstance(k, str) or not isinstance(v, str):
                return None, "non_string_qms_entry"
            dk, dv = k.strip().lower(), v.strip()
            if not dk or not dv:
                return None, "empty_qms_entry"
            if dk not in VALID_QMS_DBS:
                return None, f"unknown_qms_db:{dk}"
            if dv.lower() == "ask":
                continue
            out[dk] = dv
        return (out or None), ""
    return None, "invalid_qms_type"


def canonical_qms(raw: Any) -> dict[str, str] | None:
    """Normalize QMS binding to `{db: account}` (string maps to `{'nuvo': s}`)."""
    val, err = parse_qms_strict(raw)
    return None if err else val


def qms_key(val: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple((k.lower(), v.lower()) for k, v in sorted(val.items()))


def _index_perm_uids(identities: dict[str, Any]) -> tuple[dict[str, tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
    uid_to_ident: dict[str, tuple[str, dict[str, Any]]] = {}
    duplicates: list[dict[str, Any]] = []
    seen_all: dict[str, list[str]] = {}
    for pname, pval in sorted(identities.items()):
        if isinstance(pval, list):
            for uid in extract_channel_uids(pval):
                seen_all.setdefault(uid, []).append(str(pname))
            continue
        if not isinstance(pval, dict):
            continue
        for uid in extract_channel_uids(pval.get("ids")):
            seen_all.setdefault(uid, []).append(str(pname))
            if uid not in uid_to_ident:
                uid_to_ident[uid] = (str(pname), pval)
    for uid, owners in sorted(seen_all.items()):
        if len(owners) > 1:
            duplicates.append({"uid": uid, "identities": owners})
    return uid_to_ident, duplicates


def _collect_non_wob_map_keys(by_id: dict[str, Any]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Map normalized bare UID -> original key, reporting bare + 'dws:' collisions."""
    norm_to_keys: dict[str, list[str]] = {}
    for k in by_id:
        if not isinstance(k, str) or k.startswith("wob_"):
            continue
        norm = k[4:].strip() if k.startswith("dws:") else k.strip()
        if not norm:
            continue
        norm_to_keys.setdefault(norm, []).append(k)
    chosen: dict[str, str] = {}
    dups: list[dict[str, Any]] = []
    for norm, keys in sorted(norm_to_keys.items()):
        if len(keys) > 1:
            dups.append({"uid": norm, "keys": sorted(keys)})
        else:
            chosen[norm] = keys[0]
    return chosen, dups


def compute_map_drift(
    perm_data: dict[str, Any],
    erp_map_data: dict[str, Any],
    qms_map_data: dict[str, Any],
) -> dict[str, Any]:
    """Read-only diff between permissions.json SSOT and non-wob_* entries of both legacy maps."""
    identities = perm_data.get("identities")
    if not isinstance(identities, dict):
        raise ValueError("permissions.json missing dict 'identities'")
    uid_to_ident, duplicate_ids = _index_perm_uids(identities)

    erp_by_id = erp_map_data.get("by_wecom_id") if isinstance(erp_map_data.get("by_wecom_id"), dict) else {}
    qms_by_id = qms_map_data.get("by_wecom_id") if isinstance(qms_map_data.get("by_wecom_id"), dict) else {}

    schema_errors: list[dict[str, Any]] = []
    perm_erp: dict[str, tuple[str, dict[str, str]]] = {}
    perm_qms: dict[str, dict[str, str]] = {}
    perm_erp_schema_err_uids: set[str] = set()
    seen_idents: set[str] = set()
    for uid, (pname, pval) in uid_to_ident.items():
        seen_idents.add(pname)
        raw_accts = pval.get("accounts")
        if raw_accts is not None and not isinstance(raw_accts, dict):
            schema_errors.append({"source": "permissions", "identity": pname, "uid": uid, "error": "invalid_accounts"})
            continue
        accts = raw_accts if isinstance(raw_accts, dict) else {}
        ep, ep_err = parse_erp_strict(accts.get("erp"), require_dict=True)
        if ep_err:
            schema_errors.append({"source": "permissions", "system": "erp", "identity": pname, "uid": uid, "error": ep_err})
            perm_erp_schema_err_uids.add(uid)
        elif ep is not None:
            perm_erp[uid] = ep
        qp, qp_err = parse_qms_strict(accts.get("qms"))
        if qp_err:
            schema_errors.append({"source": "permissions", "system": "qms", "identity": pname, "uid": uid, "error": qp_err})
        elif qp is not None:
            perm_qms[uid] = qp
    # Also validate dict identities without non-wecom UIDs (e.g. ids: [] or wecom:wob_*).
    for pname, pval in sorted(identities.items()):
        if pname in seen_idents or not isinstance(pval, dict):
            continue
        raw_accts = pval.get("accounts")
        if raw_accts is not None and not isinstance(raw_accts, dict):
            schema_errors.append({"source": "permissions", "identity": str(pname), "uid": "", "error": "invalid_accounts"})
            continue
        accts = raw_accts if isinstance(raw_accts, dict) else {}
        _, ep_err = parse_erp_strict(accts.get("erp"), require_dict=True)
        if ep_err:
            schema_errors.append({"source": "permissions", "system": "erp", "identity": str(pname), "uid": "", "error": ep_err})
        _, qp_err = parse_qms_strict(accts.get("qms"))
        if qp_err:
            schema_errors.append({"source": "permissions", "system": "qms", "identity": str(pname), "uid": "", "error": qp_err})

    erp_keys, erp_dup_keys = _collect_non_wob_map_keys(erp_by_id)
    for d in erp_dup_keys:
        schema_errors.append({"source": "erp_map", "error": "duplicate_map_keys", **d})
    map_erp: dict[str, tuple[str, dict[str, str]]] = {}
    for norm_k, orig_k in erp_keys.items():
        em, em_err = parse_erp_strict(erp_by_id.get(orig_k))
        if em_err:
            schema_errors.append({"source": "erp_map", "uid": norm_k, "key": orig_k, "error": em_err})
        elif em is not None:
            map_erp[norm_k] = em

    qms_keys, qms_dup_keys = _collect_non_wob_map_keys(qms_by_id)
    for d in qms_dup_keys:
        schema_errors.append({"source": "qms_map", "error": "duplicate_map_keys", **d})
    map_qms: dict[str, dict[str, str]] = {}
    for norm_k, orig_k in qms_keys.items():
        qm, qm_err = parse_qms_strict(qms_by_id.get(orig_k))
        if qm_err:
            schema_errors.append({"source": "qms_map", "uid": norm_k, "key": orig_k, "error": qm_err})
        elif qm is not None:
            map_qms[norm_k] = qm

    erp_drifts: list[dict[str, Any]] = []
    for uid in sorted(set(perm_erp) | set(map_erp)):
        p_val = perm_erp.get(uid)
        m_val = map_erp.get(uid)
        if p_val is not None and m_val is None:
            erp_drifts.append({"kind": "in_perm_only", "uid": uid, "perm": canonical_erp_for_perm(p_val), "map": None})
        elif p_val is None and m_val is not None:
            if uid not in perm_erp_schema_err_uids:
                erp_drifts.append({"kind": "in_map_only", "uid": uid, "perm": None, "map": canonical_erp_for_perm(m_val)})
        elif p_val is not None and m_val is not None and erp_key(p_val) != erp_key(m_val):
            erp_drifts.append(
                {
                    "kind": "value_mismatch",
                    "uid": uid,
                    "perm": canonical_erp_for_perm(p_val),
                    "map": canonical_erp_for_perm(m_val),
                }
            )

    qms_drifts: list[dict[str, Any]] = []
    for uid in sorted(set(perm_qms) | set(map_qms)):
        p_val = perm_qms.get(uid)
        m_val = map_qms.get(uid)
        if p_val is not None and m_val is None:
            qms_drifts.append({"kind": "in_perm_only", "uid": uid, "perm": p_val, "map": None})
        elif p_val is None and m_val is not None:
            qms_drifts.append({"kind": "in_map_only", "uid": uid, "perm": None, "map": m_val})
        elif p_val is not None and m_val is not None and qms_key(p_val) != qms_key(m_val):
            qms_drifts.append({"kind": "value_mismatch", "uid": uid, "perm": p_val, "map": m_val})

    ok = not duplicate_ids and not schema_errors and not erp_drifts and not qms_drifts
    return {
        "ok": ok,
        "duplicate_ids": duplicate_ids,
        "schema_errors": schema_errors,
        "erp_drifts": erp_drifts,
        "qms_drifts": qms_drifts,
        "counts": {
            "perm_erp": len(perm_erp),
            "map_erp": len(map_erp),
            "perm_qms": len(perm_qms),
            "map_qms": len(map_qms),
            "erp_drifts": len(erp_drifts),
            "qms_drifts": len(qms_drifts),
            "duplicate_ids": len(duplicate_ids),
            "schema_errors": len(schema_errors),
        },
    }


def _import_from_maps_in_memory(
    perm_data: dict[str, Any],
    erp_map_data: dict[str, Any],
    qms_map_data: dict[str, Any],
) -> dict[str, Any]:
    identities = perm_data.get("identities")
    if not isinstance(identities, dict):
        raise ValueError("permissions.json missing dict 'identities'")
    uid_to_ident, duplicate_ids = _index_perm_uids(identities)
    conflicts: list[dict[str, Any]] = []
    if duplicate_ids:
        for d in duplicate_ids:
            conflicts.append({"system": "identity", "reason": "duplicate_uid", **d})
        return {"ok": False, "changes": [], "conflicts": conflicts}

    changes: list[dict[str, Any]] = []

    def _ensure_identity(uid: str, default_role: str) -> tuple[str, dict[str, Any]] | None:
        if uid in uid_to_ident:
            return uid_to_ident[uid]
        pkey = f"DWS_{uid}"
        if pkey in identities:
            conflicts.append({"system": "identity", "uid": uid, "reason": f"key_collision:{pkey}"})
            return None
        new_entry: dict[str, Any] = {
            "ids": [f"dws:{uid}"],
            "roles": [default_role],
            "accounts": {},
        }
        identities[pkey] = new_entry
        uid_to_ident[uid] = (pkey, new_entry)
        changes.append({"action": "create_identity", "identity": pkey, "uid": uid, "role": default_role})
        return pkey, new_entry

    erp_by_id = erp_map_data.get("by_wecom_id") if isinstance(erp_map_data.get("by_wecom_id"), dict) else {}
    erp_keys, erp_dup_keys = _collect_non_wob_map_keys(erp_by_id)
    conflicted_identities: set[str] = set()
    for d in erp_dup_keys:
        conflicts.append({"system": "erp", "reason": "duplicate_map_keys", **d})
        dup_uid = d.get("uid")
        if dup_uid in uid_to_ident:
            conflicted_identities.add(uid_to_ident[dup_uid][0])
    for uid, orig_k in sorted(erp_keys.items()):
        v = erp_by_id.get(orig_k)
        em, em_err = parse_erp_strict(v)
        if em_err:
            conflicts.append({"system": "erp", "uid": uid, "key": orig_k, "reason": em_err})
            if uid in uid_to_ident:
                conflicted_identities.add(uid_to_ident[uid][0])
            continue
        if em is None:
            continue
        got = _ensure_identity(uid, "erp_reader")
        if got is None:
            continue
        pname, entry = got
        accts = entry.setdefault("accounts", {})
        if not isinstance(accts, dict):
            conflicts.append({"system": "erp", "uid": uid, "identity": pname, "reason": "invalid_accounts"})
            conflicted_identities.add(pname)
            continue
        raw_cur = accts.get("erp")
        if isinstance(raw_cur, str) and raw_cur.strip().lower() == "ask":
            conflicts.append({"system": "erp", "uid": uid, "identity": pname, "reason": "pending_ask_erp_account", "perm": raw_cur, "map": canonical_erp_for_perm(em)})
            conflicted_identities.add(pname)
            continue
        cur, cur_err = parse_erp_strict(raw_cur)
        if cur_err:
            conflicts.append({"system": "erp", "uid": uid, "identity": pname, "reason": cur_err})
            conflicted_identities.add(pname)
            continue
        if cur is None:
            accts["erp"] = canonical_erp_for_perm(em)
            roles = entry.setdefault("roles", [])
            if isinstance(roles, list) and "erp_reader" not in roles:
                roles.append("erp_reader")
            changes.append({"action": "set_erp", "identity": pname, "uid": uid, "value": accts["erp"]})
        elif erp_key(cur) != erp_key(em):
            conflicted_identities.add(pname)
            conflicts.append(
                {
                    "system": "erp",
                    "uid": uid,
                    "identity": pname,
                    "perm": raw_cur if isinstance(raw_cur, str) else canonical_erp_for_perm(cur),
                    "map": canonical_erp_for_perm(em),
                }
            )

    # Upgrade all remaining valid bare-string accounts.erp entries (incl. ids: [] / wecom:wob_*) to per-db dicts,
    # skipping conflicted identities and never mutating in-memory when conflicts exist.
    ident_to_uid: dict[str, str] = {}
    for u, (pn, _) in sorted(uid_to_ident.items()):
        ident_to_uid.setdefault(pn, u)
    pending_erp_upgrades: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for pname, entry in sorted(identities.items()):
        if pname in conflicted_identities or not isinstance(entry, dict):
            continue
        accts = entry.get("accounts")
        if not isinstance(accts, dict):
            continue
        raw_erp = accts.get("erp")
        if isinstance(raw_erp, str):
            bh = raw_erp.strip()
            if not bh or bh.lower() == "ask":
                continue
            upgraded = canonical_erp_for_perm((bh, {}))
            pending_erp_upgrades.append(
                (
                    accts,
                    {
                        "action": "upgrade_erp_to_dict",
                        "identity": str(pname),
                        "uid": ident_to_uid.get(str(pname), ""),
                        "before": raw_erp,
                        "after": upgraded,
                    },
                )
            )

    qms_by_id = qms_map_data.get("by_wecom_id") if isinstance(qms_map_data.get("by_wecom_id"), dict) else {}
    qms_keys, qms_dup_keys = _collect_non_wob_map_keys(qms_by_id)
    for d in qms_dup_keys:
        conflicts.append({"system": "qms", "reason": "duplicate_map_keys", **d})
    for uid, orig_k in sorted(qms_keys.items()):
        v = qms_by_id.get(orig_k)
        qm, qm_err = parse_qms_strict(v)
        if qm_err:
            conflicts.append({"system": "qms", "uid": uid, "key": orig_k, "reason": qm_err})
            continue
        if qm is None:
            continue
        got = _ensure_identity(uid, "qms_reader")
        if got is None:
            continue
        pname, entry = got
        accts = entry.setdefault("accounts", {})
        if not isinstance(accts, dict):
            conflicts.append({"system": "qms", "uid": uid, "identity": pname, "reason": "invalid_accounts"})
            continue
        raw_cur = accts.get("qms")
        cur, cur_err = parse_qms_strict(raw_cur)
        if cur_err:
            conflicts.append({"system": "qms", "uid": uid, "identity": pname, "reason": cur_err})
            continue
        if cur is None:
            accts["qms"] = dict(qm)
            roles = entry.setdefault("roles", [])
            if isinstance(roles, list) and "qms_reader" not in roles:
                roles.append("qms_reader")
            changes.append({"action": "set_qms", "identity": pname, "uid": uid, "value": accts["qms"]})
        elif qms_key(cur) != qms_key(qm):
            # Safe upgrade only when current is a strict subset of map (e.g. "yaohu" -> {"nuvo":"yaohu","kustom":"yh"}).
            cur_l = {db.lower(): acct.lower() for db, acct in cur.items()}
            map_l = {db.lower(): acct.lower() for db, acct in qm.items()}
            if all(map_l.get(db) == acct for db, acct in cur_l.items()):
                merged = dict(sorted(qm.items()))
                accts["qms"] = merged
                changes.append({"action": "upgrade_qms", "identity": pname, "uid": uid, "before": raw_cur, "after": merged})
            else:
                conflicts.append({"system": "qms", "uid": uid, "identity": pname, "perm": cur, "map": qm})

    if not conflicts:
        for accts, change in pending_erp_upgrades:
            accts["erp"] = change["after"]
            changes.append(change)

    return {"ok": not conflicts, "changes": changes, "conflicts": conflicts}


def _sync_maps_in_memory(
    perm_data: dict[str, Any],
    erp_map_data: dict[str, Any],
    qms_map_data: dict[str, Any],
) -> dict[str, Any]:
    identities = perm_data.get("identities")
    if not isinstance(identities, dict):
        raise ValueError("permissions.json missing dict 'identities'")
    uid_to_ident, duplicate_ids = _index_perm_uids(identities)
    if duplicate_ids:
        return {"ok": False, "error": "duplicate_ids", "duplicate_ids": duplicate_ids}

    erp_by_id = erp_map_data.setdefault("by_wecom_id", {})
    qms_by_id = qms_map_data.setdefault("by_wecom_id", {})
    if not isinstance(erp_by_id, dict) or not isinstance(qms_by_id, dict):
        raise ValueError("legacy map missing dict 'by_wecom_id'")

    existing_erp_keys, erp_dup_keys = _collect_non_wob_map_keys(erp_by_id)
    existing_qms_keys, qms_dup_keys = _collect_non_wob_map_keys(qms_by_id)
    if erp_dup_keys or qms_dup_keys:
        return {
            "ok": False,
            "error": "duplicate_map_keys",
            "erp_duplicate_keys": erp_dup_keys,
            "qms_duplicate_keys": qms_dup_keys,
        }

    schema_errors: list[dict[str, Any]] = []
    desired_erp: dict[str, tuple[str, dict[str, str]]] = {}
    desired_qms: dict[str, dict[str, str]] = {}
    seen_idents: set[str] = set()
    for uid, (pname, pval) in sorted(uid_to_ident.items()):
        seen_idents.add(pname)
        raw_accts = pval.get("accounts")
        if raw_accts is not None and not isinstance(raw_accts, dict):
            schema_errors.append({"source": "permissions", "identity": pname, "uid": uid, "error": "invalid_accounts"})
            continue
        accts = raw_accts if isinstance(raw_accts, dict) else {}
        ep, ep_err = parse_erp_strict(accts.get("erp"), require_dict=True)
        if ep_err:
            schema_errors.append({"source": "permissions", "system": "erp", "identity": pname, "uid": uid, "error": ep_err})
        elif ep is not None:
            desired_erp[uid] = ep
        qp, qp_err = parse_qms_strict(accts.get("qms"))
        if qp_err:
            schema_errors.append({"source": "permissions", "system": "qms", "identity": pname, "uid": uid, "error": qp_err})
        elif qp is not None:
            desired_qms[uid] = qp
    for pname, pval in sorted(identities.items()):
        if pname in seen_idents or not isinstance(pval, dict):
            continue
        raw_accts = pval.get("accounts")
        if raw_accts is not None and not isinstance(raw_accts, dict):
            schema_errors.append({"source": "permissions", "identity": str(pname), "uid": "", "error": "invalid_accounts"})
            continue
        accts = raw_accts if isinstance(raw_accts, dict) else {}
        _, ep_err = parse_erp_strict(accts.get("erp"), require_dict=True)
        if ep_err:
            schema_errors.append({"source": "permissions", "system": "erp", "identity": str(pname), "uid": "", "error": ep_err})
        _, qp_err = parse_qms_strict(accts.get("qms"))
        if qp_err:
            schema_errors.append({"source": "permissions", "system": "qms", "identity": str(pname), "uid": "", "error": qp_err})
    if schema_errors:
        return {"ok": False, "error": "schema_errors", "schema_errors": schema_errors}

    new_erp_by_id: dict[str, Any] = {k: v for k, v in erp_by_id.items() if isinstance(k, str) and k.startswith("wob_")}
    new_qms_by_id: dict[str, Any] = {k: v for k, v in qms_by_id.items() if isinstance(k, str) and k.startswith("wob_")}

    erp_changes: list[dict[str, Any]] = []
    qms_changes: list[dict[str, Any]] = []
    erp_removed: list[str] = [k for norm, k in sorted(existing_erp_keys.items()) if norm not in desired_erp]
    qms_removed: list[str] = [k for norm, k in sorted(existing_qms_keys.items()) if norm not in desired_qms]

    for uid, ep in sorted(desired_erp.items()):
        old_key = existing_erp_keys.get(uid)
        old_entry = erp_by_id.get(old_key) if old_key is not None else None
        bh, overrides = ep
        if isinstance(old_entry, dict):
            updated = dict(old_entry)
            updated.pop("pending", None)
            updated.pop("disabled", None)
            updated.pop("dbs", None)
            updated["bh"] = bh
            if overrides:
                updated["bh_by_db"] = dict(sorted(overrides.items()))
            else:
                updated.pop("bh_by_db", None)
        else:
            updated = {"bh": bh, "note": "[synced from permissions.json]"}
            if overrides:
                updated["bh_by_db"] = dict(sorted(overrides.items()))
        if old_key != uid or old_entry != updated:
            erp_changes.append({"uid": uid, "action": "update" if old_entry is not None else "add", "value": updated})
        new_erp_by_id[uid] = updated

    for uid, qp in sorted(desired_qms.items()):
        old_key = existing_qms_keys.get(uid)
        old_entry = qms_by_id.get(old_key) if old_key is not None else None
        sorted_qp = dict(sorted(qp.items()))
        default_name = sorted_qp.get("nuvo") or next(iter(sorted_qp.values()))
        if isinstance(old_entry, dict):
            updated = dict(old_entry)
            updated.pop("pending", None)
            updated.pop("disabled", None)
            if updated.get("yxq") == "ask":
                updated.pop("yxq", None)
            updated["accounts"] = sorted_qp
            if not isinstance(updated.get("name"), str) or not updated["name"].strip():
                updated["name"] = default_name
        else:
            updated = {"name": default_name, "accounts": sorted_qp, "note": "[synced from permissions.json]"}
        if old_key != uid or old_entry != updated:
            qms_changes.append({"uid": uid, "action": "update" if old_entry is not None else "add", "value": updated})
        new_qms_by_id[uid] = updated

    erp_map_data["by_wecom_id"] = new_erp_by_id
    qms_map_data["by_wecom_id"] = new_qms_by_id
    return {
        "ok": True,
        "erp_changes": erp_changes,
        "erp_removed": erp_removed,
        "qms_changes": qms_changes,
        "qms_removed": qms_removed,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Reconcile permissions.json SSOT with legacy erp/qms wecom maps.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Read-only drift check.")
    mode.add_argument("--import-from-maps", action="store_true", help="Import missing/superset entries into permissions.json.")
    mode.add_argument("--sync", action="store_true", help="One-way sync permissions.json -> erp/qms maps.")
    p.add_argument("--permissions", default=DEFAULT_PERMISSIONS_FILE)
    p.add_argument("--erp-map", default=DEFAULT_ERP_MAP_FILE)
    p.add_argument("--qms-map", default=DEFAULT_QMS_MAP_FILE)
    p.add_argument("--dry-run", action="store_true", help="Preview writes without modifying files.")
    p.add_argument("--backup-tag", help="Create <file>.bak-<TAG> before writing.")
    p.add_argument("--json", action="store_true", help="Output JSON report (default).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    perm_path = Path(args.permissions)
    erp_path = Path(args.erp_map)
    qms_path = Path(args.qms_map)

    if args.check:
        perm_data, _, _ = read_json_with_format(perm_path)
        erp_data, _, _ = read_json_with_format(erp_path)
        qms_data, _, _ = read_json_with_format(qms_path)
        report = compute_map_drift(perm_data, erp_data, qms_data)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    if args.import_from_maps:
        with file_lock(perm_path):
            perm_data, perm_bom, perm_crlf = read_json_with_format(perm_path)
            erp_data, _, _ = read_json_with_format(erp_path)
            qms_data, _, _ = read_json_with_format(qms_path)
            report = _import_from_maps_in_memory(perm_data, erp_data, qms_data)
            report["dry_run"] = bool(args.dry_run)
            if report["ok"] and report["changes"] and not args.dry_run:
                report["backup"] = maybe_backup(perm_path, args.backup_tag)
                atomic_write_json(perm_path, perm_data, has_bom=perm_bom, use_crlf=perm_crlf)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    with contextlib.ExitStack() as stack:
        stack.enter_context(file_lock(perm_path))
        stack.enter_context(file_lock(erp_path))
        stack.enter_context(file_lock(qms_path))
        perm_data, _, _ = read_json_with_format(perm_path)
        erp_data, erp_bom, erp_crlf = read_json_with_format(erp_path)
        qms_data, qms_bom, qms_crlf = read_json_with_format(qms_path)
        report = _sync_maps_in_memory(perm_data, erp_data, qms_data)
        report["dry_run"] = bool(args.dry_run)
        if report["ok"] and not args.dry_run:
            if report["erp_changes"] or report["erp_removed"]:
                report["erp_backup"] = maybe_backup(erp_path, args.backup_tag)
                atomic_write_json(erp_path, erp_data, has_bom=erp_bom, use_crlf=erp_crlf)
            if report["qms_changes"] or report["qms_removed"]:
                report["qms_backup"] = maybe_backup(qms_path, args.backup_tag)
                atomic_write_json(qms_path, qms_data, has_bom=qms_bom, use_crlf=qms_crlf)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
