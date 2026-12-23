#!/usr/bin/env python3
"""Stateless sync job for self-service OA voucher template approvals.

Intended to run periodically (e.g. every 5 minutes via Windows Task Scheduler
`NuVo-OA-Template-Sync`). Loads default `pilot-env.json` keys on Windows when
not already set in `os.environ`, fails loudly if `NUVO_OA_STATE_TEMPLATES_DIR`
is missing (unless `--allow-missing`), and exits 0 with zero external calls
when there are no `pending_approval` or unnotified terminal submissions.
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
from adapters.docs import oa_template_workflow as wf  # noqa: E402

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
    "NUVO_EDGE_BIN",
    "NUVO_OA_TEMPLATES_DIR",
    "NUVO_OA_STATE_TEMPLATES_DIR",
    "NUVO_OA_APPROVAL_PROCESS_CODE",
    "NUVO_OA_APPROVAL_ADMIN_UIDS",
    "NUVO_OA_VOUCHER_EXPORT_DIR",
    "NUVO_OA_USER_CACHE_FILE",
)


def load_env_file(env_file: Path, *, explicit: bool = False) -> None:
    """Populate unset environment variables from a JSON env file (best-effort keys)."""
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
    deps: wf.WorkflowDeps | None = None,
) -> dict[str, Any]:
    root = state_dir if state_dir is not None else wf.state_templates_root()
    if root is None or not root.is_dir():
        msg = (
            "NUVO_OA_STATE_TEMPLATES_DIR is not configured"
            if root is None
            else f"state_dir does not exist: {root}"
        )
        if allow_missing:
            return {
                "ok": True,
                "state_dir": str(root) if root is not None else "",
                "checked": 0,
                "promoted": [],
                "rejected": [],
                "canceled": [],
                "notified": [],
                "errors": [],
                "warning": msg,
            }
        return {
            "ok": False,
            "state_dir": str(root) if root is not None else "",
            "checked": 0,
            "promoted": [],
            "rejected": [],
            "canceled": [],
            "notified": [],
            "errors": [{"template_id": "", "error": f"STATE_DIR_MISSING: {msg}"}],
        }

    try:
        submissions = wf._iter_submissions(root)
    except AdapterError as exc:
        return {
            "ok": False,
            "state_dir": str(root),
            "checked": 0,
            "promoted": [],
            "rejected": [],
            "canceled": [],
            "notified": [],
            "errors": [{"template_id": "", "error": str(exc)}],
        }

    actionable = [
        sub
        for sub in submissions
        if str(sub.get("status") or "").strip() == "pending_approval"
        or (
            notify
            and str(sub.get("status") or "").strip() in ("approved", "rejected", "canceled")
            and not sub.get("notified")
        )
    ]
    if not actionable:
        return {
            "ok": True,
            "state_dir": str(root),
            "checked": 0,
            "promoted": [],
            "rejected": [],
            "canceled": [],
            "notified": [],
            "errors": [],
        }

    promoted: list[str] = []
    rejected: list[str] = []
    canceled: list[str] = []
    notified: list[str] = []
    errors: list[dict[str, str]] = []

    for sub in actionable:
        tid = str(sub.get("template_id") or "")
        try:
            res = wf.sync_submission(root, tid, deps=deps, notify=notify, dry_run=dry_run)
        except AdapterError as exc:
            errors.append({"template_id": tid, "error": str(exc)})
            continue
        except Exception as exc:  # pragma: no cover - defensive boundary for scheduled task
            errors.append({"template_id": tid, "error": f"{type(exc).__name__}: {exc}"})
            continue

        action = str(res.get("action") or "")
        if action == "error":
            errors.append({"template_id": tid, "error": str(res.get("error") or "unknown error")})
        elif action == "promoted":
            promoted.append(tid)
        elif action == "rejected":
            rejected.append(tid)
        elif action == "canceled":
            canceled.append(tid)
        if res.get("notified") is True:
            notified.append(tid)
        elif res.get("notify_error"):
            errors.append({"template_id": tid, "error": f"NOTIFY_FAILED: {res['notify_error']}"})

    return {
        "ok": not errors,
        "state_dir": str(root),
        "checked": len(actionable),
        "promoted": promoted,
        "rejected": rejected,
        "canceled": canceled,
        "notified": notified,
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Sync pending self-service OA voucher template approvals.")
    p.add_argument("--state-dir", help="Override NUVO_OA_STATE_TEMPLATES_DIR.")
    p.add_argument("--env-file", help="Optional JSON env file (defaults to D:\\work\\erp-pilot\\pilot-env.json on Windows if present).")
    p.add_argument("--allow-missing", action="store_true", help="Exit 0 if state dir is unconfigured/missing.")
    p.add_argument("--dry-run", action="store_true", help="Inspect without promoting or notifying.")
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
