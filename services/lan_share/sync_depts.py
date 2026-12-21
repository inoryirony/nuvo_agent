#!/usr/bin/env python3
r"""
Sync allow_users in D:\work\lan-share\lan-shares.json from each share's
allow_depts (DingTalk department IDs) + extra_users + global admins.

Zero runtime DingTalk dependency for lan_share.py / lan_share_tool.ts:
run this script whenever department rules or HR rosters change.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

DEFAULT_SHARES = Path(r"D:\work\lan-share\lan-shares.json")
DEFAULT_ENV = Path(r"D:\work\erp-pilot\pilot-env.json")


def _get_oapi_token(env_path: Path) -> str:
    env = json.loads(env_path.read_text(encoding="utf-8-sig"))
    app_key = env.get("DINGTALK_APP_KEY") or env.get("DINGTALK_CLIENT_ID") or env.get("DWS_CLIENT_ID")
    app_sec = env.get("DINGTALK_APP_SECRET") or env.get("DINGTALK_CLIENT_SECRET") or env.get("DWS_CLIENT_SECRET")
    if not app_key or not app_sec:
        raise RuntimeError("Missing DingTalk appKey/appSecret in pilot-env.json")
    url = f"https://oapi.dingtalk.com/gettoken?appkey={app_key}&appsecret={app_sec}"
    resp = json.loads(urllib.request.urlopen(url, timeout=15).read())
    if resp.get("errcode") != 0:
        raise RuntimeError(f"gettoken failed: {resp}")
    return resp["access_token"]


def _post_oapi(token: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(
        f"https://oapi.dingtalk.com/{path}?access_token={token}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    resp = json.loads(urllib.request.urlopen(req, timeout=15).read())
    if resp.get("errcode") != 0:
        raise RuntimeError(f"{path} failed: {resp}")
    return resp


def fetch_dept_users(token: str, dept_ids: set[int]) -> dict[int, dict[str, str]]:
    out: dict[int, dict[str, str]] = {}
    for did in sorted(dept_ids):
        users: dict[str, str] = {}
        cursor = 0
        while True:
            r = _post_oapi(token, "topapi/user/listsimple", {"dept_id": did, "cursor": cursor, "size": 100})
            res = r.get("result") or {}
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


def sync_shares(shares_path: Path, env_path: Path, dry_run: bool = False) -> dict:
    cfg = json.loads(shares_path.read_text(encoding="utf-8-sig"))
    shares = cfg.get("shares") or {}
    all_dept_ids: set[int] = set()
    for sh in shares.values():
        for d in sh.get("allow_depts") or []:
            did = d["id"] if isinstance(d, dict) else int(d)
            all_dept_ids.add(int(did))
    if not all_dept_ids:
        return {"ok": True, "updated": 0, "note": "no allow_depts configured"}

    token = _get_oapi_token(env_path)
    dept_map = fetch_dept_users(token, all_dept_ids)

    summary = {}
    for sid, sh in shares.items():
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
        # Ensure global admins are also present with names if known
        old_users = sh.get("allow_users") if isinstance(sh.get("allow_users"), dict) else {}
        for adm in cfg.get("admins") or []:
            adm_s = str(adm).strip()
            if adm_s and adm_s not in merged:
                merged[adm_s] = old_users.get(adm_s, "管理员")

        added = sorted(set(merged) - set(old_users))
        removed = sorted(set(old_users) - set(merged))
        sh["allow_users"] = merged
        summary[sid] = {
            "total": len(merged),
            "added": [f"{merged[u]}({u})" for u in added],
            "removed": [f"{old_users[u]}({u})" for u in removed],
        }

    if not dry_run:
        tmp = shares_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(shares_path)

    return {"ok": True, "dry_run": dry_run, "shares": summary}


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
