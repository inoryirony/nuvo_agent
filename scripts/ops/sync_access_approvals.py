#!/usr/bin/env python3
"""Stateless sync job for yellow-tier self-service OA access requests.

Intended to run periodically (e.g. every 5 minutes via Windows Task Scheduler
`NuVo-Access-Sync`). Loads default `pilot-env.json` keys on Windows when not
already set in `os.environ`, and exits 0 with zero external calls when there
are no `pending_approval`, unnotified terminal, or pending `wiki_sync` requests.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import AdapterError  # noqa: E402
from adapters.docs import access_self_service as svc  # noqa: E402

_DEFAULT_ENV_FILE = Path(r"D:\work\erp-pilot\pilot-env.json")
_PILOT_ENV_KEYS = (
    "DWS_CLIENT_ID",
    "DWS_CLIENT_SECRET",
    "DWS_PROFILE",
    "DWS_CONFIG_DIR",
    "DWS_CONFIG_PATH",
    "DWS_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "NUVO_DWS_BIN",
    "NUVO_OA_APPROVAL_PROCESS_CODE",
    "NUVO_OA_APPROVAL_ADMIN_UIDS",
    "NUVO_ACCESS_STATE_DIR",
    "NUVO_PERMISSIONS_FILE",
    "NUVO_ERP_WECOM_MAP",
    "NUVO_QMS_WECOM_MAP",
    "DWS_ERP_WECOM_MAP",
    "DWS_QMS_WECOM_MAP",
    "NUVO_PRINTER_ROUTING_CONFIG",
    "NUVO_ICKEY_WECOM_MAP",
    "NUVO_CHAT_GROUPS_CONFIG",
    "NUVO_LAN_SHARES_CONFIG",
    "NUVO_WORKSPACES_CONFIG",
    "NUVO_QMS_IQC_PILOT_FILE",
)


def load_env_file(env_file: Path, *, explicit: bool = False) -> None:
    if not env_file.is_file():
        if explicit:
            raise FileNotFoundError(f"env file not found: {env_file}")
        return
    raw = json.loads(env_file.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        if explicit:
            raise ValueError(f"env file root must be a JSON object: {env_file}")
        return
    for key in _PILOT_ENV_KEYS:
        val = raw.get(key)
        if isinstance(val, str) and val.strip() and not os.environ.get(key):
            os.environ[key] = os.path.expandvars(val.strip())


def run_sync(
    state_dir: Path | None = None,
    *,
    dry_run: bool = False,
    notify: bool = True,
    allow_missing: bool = False,
    deps: svc.AccessDeps | None = None,
) -> dict[str, Any]:
    paths = svc.resolve_paths(deps)
    eff_state_dir = state_dir if state_dir is not None else paths.state_dir
    if not eff_state_dir.is_dir():
        msg = f"state_dir does not exist: {eff_state_dir}"
        if allow_missing:
            return {
                "ok": True,
                "state_dir": str(eff_state_dir),
                "checked": 0,
                "applied": [],
                "rejected": [],
                "canceled": [],
                "notified": [],
                "errors": [],
                "warning": msg,
            }
        return {
            "ok": False,
            "state_dir": str(eff_state_dir),
            "checked": 0,
            "applied": [],
            "rejected": [],
            "canceled": [],
            "notified": [],
            "errors": [{"request_id": "", "error": f"STATE_DIR_MISSING: {msg}"}],
        }

    eff_deps = deps
    if state_dir is not None:
        eff_paths = svc.AccessConfigPaths(
            state_dir=eff_state_dir,
            permissions_file=paths.permissions_file,
            printer_routing_file=paths.printer_routing_file,
            ickey_map_file=paths.ickey_map_file,
            chat_groups_file=paths.chat_groups_file,
            lan_shares_file=paths.lan_shares_file,
            workspaces_file=paths.workspaces_file,
            qms_iqc_pilot_file=paths.qms_iqc_pilot_file,
            erp_map_file=paths.erp_map_file,
            qms_map_file=paths.qms_map_file,
        )
        eff_deps = svc.AccessDeps(
            paths=eff_paths,
            dws_runner=deps.dws_runner if deps else None,
            get_access_token=deps.get_access_token if deps else None,
            create_oa_instance=deps.create_oa_instance if deps else None,
            get_oa_instance_detail=deps.get_oa_instance_detail if deps else None,
            lookup_user_dept_id=deps.lookup_user_dept_id if deps else None,
            send_dm_notification=deps.send_dm_notification if deps else None,
            now_utc=deps.now_utc if deps else None,
        )

    records = svc._iter_requests(eff_state_dir)
    actionable = [
        rec
        for rec in records
        if str(rec.get("status") or "").strip() == "pending_approval"
        or (
            str(rec.get("status") or "").strip() == "applied"
            and (rec.get("spec") or {}).get("kind") == "workspace"
            and rec.get("wiki_synced") is False
        )
        or (
            notify
            and str(rec.get("status") or "").strip() in ("applied", "rejected", "canceled")
            and not rec.get("notified")
            and rec.get("wiki_synced") is not False
        )
    ]
    if not actionable:
        return {
            "ok": True,
            "state_dir": str(eff_state_dir),
            "checked": 0,
            "applied": [],
            "rejected": [],
            "canceled": [],
            "notified": [],
            "errors": [],
        }

    applied: list[str] = []
    rejected: list[str] = []
    canceled: list[str] = []
    notified: list[str] = []
    errors: list[dict[str, str]] = []

    for rec in actionable:
        req_id = str(rec.get("request_id") or "")
        try:
            res = svc.sync_request(req_id, deps=eff_deps, notify=notify, dry_run=dry_run)
        except AdapterError as exc:
            errors.append({"request_id": req_id, "error": str(exc)})
            continue
        except Exception as exc:  # pragma: no cover
            errors.append({"request_id": req_id, "error": f"{type(exc).__name__}: {exc}"})
            continue

        action = str(res.get("action") or "")
        if action == "error":
            errors.append({"request_id": req_id, "error": str(res.get("error") or "unknown error")})
        elif action in ("applied", "wiki_synced"):
            applied.append(req_id)
        elif action == "rejected":
            rejected.append(req_id)
        elif action == "canceled":
            canceled.append(req_id)
        if res.get("notified") is True:
            notified.append(req_id)
        elif res.get("notify_error"):
            errors.append({"request_id": req_id, "error": f"NOTIFY_FAILED: {res['notify_error']}"})

    return {
        "ok": not errors,
        "state_dir": str(eff_state_dir),
        "checked": len(actionable),
        "applied": applied,
        "rejected": rejected,
        "canceled": canceled,
        "notified": notified,
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Sync pending yellow-tier self-service OA access requests.")
    p.add_argument("--state-dir", help="Override NUVO_ACCESS_STATE_DIR.")
    p.add_argument(
        "--env-file",
        help="Optional JSON env file (defaults to D:\\work\\erp-pilot\\pilot-env.json on Windows if present).",
    )
    p.add_argument("--allow-missing", action="store_true", help="Exit 0 if state dir is missing.")
    p.add_argument("--dry-run", action="store_true", help="Inspect without applying or notifying.")
    p.add_argument("--no-notify", action="store_true", help="Do not send DingTalk DM notifications.")
    p.add_argument("--json", action="store_true", help="Print JSON summary (default output format).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.env_file:
        load_env_file(Path(args.env_file), explicit=True)
    elif sys.platform == "win32" and _DEFAULT_ENV_FILE.is_file():
        load_env_file(_DEFAULT_ENV_FILE)
    state_dir = Path(args.state_dir) if args.state_dir else None
    report = run_sync(
        state_dir,
        dry_run=bool(args.dry_run),
        notify=not bool(args.no_notify),
        allow_missing=bool(args.allow_missing),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
