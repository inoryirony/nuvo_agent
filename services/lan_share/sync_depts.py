#!/usr/bin/env python3
r"""
Sync dept_users in D:\work\lan-share\lan-shares.json from each share's
allow_depts (DingTalk department IDs) + extra_users + global admins.

Never overwrites manual per-user allow_users granted via lan_share.py grant.
Zero runtime DingTalk dependency for lan_share.py / lan_share_tool.ts:
run this script whenever department rules or HR rosters change.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

try:
    from services.lan_share.lan_share import (
        _ConfigFileLock,
        _normalize_allow_users,
        save_config_atomic,
    )
except ImportError:  # Direct script execution: `python services/lan_share/sync_depts.py`
    from lan_share import (  # type: ignore[import-not-found,no-redef]
        _ConfigFileLock,
        _normalize_allow_users,
        save_config_atomic,
    )

DEFAULT_SHARES = Path(r"D:\work\lan-share\lan-shares.json")
DEFAULT_ENV = Path(r"D:\work\erp-pilot\pilot-env.json")

_CLIENT_ID_KEYS = (
    "DINGTALK_OFFICE_CLIENT_ID",
    "DINGTALK_BOT_CLIENT_ID",
    "DINGTALK_APP_KEY",
    "DINGTALK_CLIENT_ID",
    "DWS_CLIENT_ID",
)
_CLIENT_SECRET_KEYS = (
    "DINGTALK_OFFICE_CLIENT_SECRET",
    "DINGTALK_BOT_CLIENT_SECRET",
    "DINGTALK_APP_SECRET",
    "DINGTALK_CLIENT_SECRET",
    "DWS_CLIENT_SECRET",
)


def _find_pulsar_dir() -> Path | None:
    env_root = os.environ.get("PULSAR_ROOT", "").strip()
    candidates: list[Path] = []
    if env_root:
        candidates.append(Path(env_root))
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidates.append(parent / "pulsar")
    for cand in candidates:
        if (cand / "workflows" / "aide" / "channels" / "dws" / "office_client.py").is_file():
            return cand
    return None


def _load_office_client_types() -> tuple[type[Any], type[Any]]:
    try:
        from workflows.aide.channels.dws.office_client import (
            DingTalkOfficeClient,
            DingTalkOfficeConfig,
        )
    except ImportError as exc:
        pulsar_dir = _find_pulsar_dir()
        if pulsar_dir is not None and str(pulsar_dir) not in sys.path:
            sys.path.insert(0, str(pulsar_dir))
            try:
                from workflows.aide.channels.dws.office_client import (
                    DingTalkOfficeClient,
                    DingTalkOfficeConfig,
                )
            except ImportError as exc2:
                raise RuntimeError(
                    "Unable to import workflows.aide.channels.dws.office_client; "
                    f"set PYTHONPATH to include pulsar ({pulsar_dir})."
                ) from exc2
        else:
            raise RuntimeError(
                "Unable to import workflows.aide.channels.dws.office_client; "
                "set PYTHONPATH or PULSAR_ROOT to include the pulsar repository."
            ) from exc
    return DingTalkOfficeClient, DingTalkOfficeConfig


def _pick_env_key(env: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = str(env.get(key) or "").strip()
        if val:
            return val
    return ""


def _build_office_client(env_path: Path) -> Any:
    env = json.loads(env_path.read_text(encoding="utf-8-sig"))
    app_key = _pick_env_key(env, _CLIENT_ID_KEYS)
    app_sec = _pick_env_key(env, _CLIENT_SECRET_KEYS)
    if not app_key or not app_sec:
        raise RuntimeError("Missing DingTalk appKey/appSecret in pilot-env.json")
    client_cls, config_cls = _load_office_client_types()
    return client_cls(config_cls(client_id=app_key, client_secret=app_sec))


def fetch_dept_users(client: Any, dept_ids: set[int]) -> dict[int, dict[str, str]]:
    out: dict[int, dict[str, str]] = {}
    for did in sorted(dept_ids):
        users: dict[str, str] = {}
        cursor = 0
        while True:
            resp = client.request_oapi(
                "POST",
                "/topapi/user/listsimple",
                payload={"dept_id": did, "cursor": cursor, "size": 100},
            )
            if not resp.ok:
                detail = resp.error or resp.error_code or "unknown error"
                raise RuntimeError(f"topapi/user/listsimple failed for dept {did}: {detail}")
            res = resp.data.get("result") or {}
            for u in res.get("list") or []:
                uid = str(u.get("userid") or "").strip()
                name = str(u.get("name") or "").strip()
                if uid:
                    users[uid] = name or uid
            if not res.get("has_more"):
                break
            cursor = int(res.get("next_cursor") or 0)
        out[did] = users
    return out


def _apply_dept_sync(cfg: dict, dept_map: dict[int, dict[str, str]]) -> dict:
    """Update ONLY each share's ``dept_users`` field; never touch manual ``allow_users``."""
    shares = cfg.get("shares") or {}
    summary = {}
    for sid, sh in shares.items():
        if not isinstance(sh, dict):
            continue
        depts = sh.get("allow_depts") or []
        if not depts:
            continue
        merged: dict[str, str] = {}
        for d in depts:
            did = int(d["id"] if isinstance(d, dict) else d)
            for uid, uname in dept_map.get(did, {}).items():
                merged[uid] = uname
        extra = sh.get("extra_users") or {}
        if isinstance(extra, dict):
            for uid, uname in extra.items():
                uid_s = str(uid).strip()
                if uid_s:
                    merged[uid_s] = str(uname).strip() or uid_s
        old_dept = _normalize_allow_users(sh.get("dept_users"))
        old_manual = _normalize_allow_users(sh.get("allow_users"))
        for adm in cfg.get("admins") or []:
            adm_s = str(adm).strip()
            if adm_s and adm_s not in merged:
                merged[adm_s] = old_dept.get(adm_s) or old_manual.get(adm_s) or "管理员"

        added = sorted(set(merged) - set(old_dept))
        removed = sorted(set(old_dept) - set(merged))
        sh["dept_users"] = merged
        summary[sid] = {
            "total": len(merged),
            "added": [f"{merged[u]}({u})" for u in added],
            "removed": [f"{old_dept[u]}({u})" for u in removed],
        }
    return summary


def sync_shares(
    shares_path: Path,
    env_path: Path,
    dry_run: bool = False,
    *,
    client: Any | None = None,
) -> dict:
    cfg_snap = json.loads(shares_path.read_text(encoding="utf-8-sig"))
    shares_snap = cfg_snap.get("shares") or {}
    all_dept_ids: set[int] = set()
    for sh in shares_snap.values():
        if not isinstance(sh, dict):
            continue
        for d in sh.get("allow_depts") or []:
            did = d["id"] if isinstance(d, dict) else int(d)
            all_dept_ids.add(int(did))
    if not all_dept_ids:
        return {"ok": True, "updated": 0, "note": "no allow_depts configured"}

    office_client = client if client is not None else _build_office_client(env_path)
    dept_map = fetch_dept_users(office_client, all_dept_ids)

    if dry_run:
        summary = _apply_dept_sync(cfg_snap, dept_map)
        return {"ok": True, "dry_run": True, "shares": summary}

    # Acquire shared config lock and reload before mutating so concurrent grant/revoke are preserved.
    with _ConfigFileLock(str(shares_path)):
        cfg = json.loads(shares_path.read_text(encoding="utf-8-sig"))
        summary = _apply_dept_sync(cfg, dept_map)
        save_config_atomic(str(shares_path), cfg)

    return {"ok": True, "dry_run": False, "shares": summary}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("--shares", default=str(DEFAULT_SHARES))
    p.add_argument("--env", default=str(DEFAULT_ENV))
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    res = sync_shares(Path(args.shares), Path(args.env), dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
