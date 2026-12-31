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
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters.docs import oa_template_workflow as wf  # noqa: E402
from scripts.ops import _oa_sync_common as common  # noqa: E402

_DEFAULT_ENV_FILE = common.DEFAULT_ENV_FILE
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
    common.load_env_file(env_file, _PILOT_ENV_KEYS, explicit=explicit)


def _is_actionable(sub: dict[str, Any], notify: bool) -> bool:
    status = str(sub.get("status") or "").strip()
    return status == "pending_approval" or (
        notify and status in ("approved", "rejected", "canceled") and not sub.get("notified")
    )


def run_sync(
    state_dir: Path | None = None,
    *,
    dry_run: bool = False,
    notify: bool = True,
    allow_missing: bool = False,
    deps: wf.WorkflowDeps | None = None,
) -> dict[str, Any]:
    root = state_dir if state_dir is not None else wf.state_templates_root()
    missing_msg = (
        "NUVO_OA_STATE_TEMPLATES_DIR is not configured"
        if root is None
        else f"state_dir does not exist: {root}"
    )
    return common.run_oa_sync(
        root,
        id_key="template_id",
        applied_key="promoted",
        applied_actions=("promoted",),
        missing_msg=missing_msg,
        iter_records=wf._iter_submissions,
        is_actionable=_is_actionable,
        sync_one=lambda r, tid, do_notify, is_dry: wf.sync_submission(
            r, tid, deps=deps, notify=do_notify, dry_run=is_dry
        ),
        dry_run=dry_run,
        notify=notify,
        allow_missing=allow_missing,
        catch_iter_adapter_error=True,
    )


def build_parser() -> argparse.ArgumentParser:
    return common.build_sync_parser(
        description="Sync pending self-service OA voucher template approvals.",
        state_dir_help="Override NUVO_OA_STATE_TEMPLATES_DIR.",
        allow_missing_help="Exit 0 if state dir is unconfigured/missing.",
        dry_run_help="Inspect without promoting or notifying.",
    )


def main(argv: list[str] | None = None) -> int:
    return common.run_sync_cli(
        argv,
        parser=build_parser(),
        load_env=load_env_file,
        run_fn=run_sync,
        default_env_file=_DEFAULT_ENV_FILE,
    )


if __name__ == "__main__":
    raise SystemExit(main())
