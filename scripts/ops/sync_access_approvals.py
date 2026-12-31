#!/usr/bin/env python3
"""Stateless sync job for yellow-tier self-service OA access requests.

Intended to run periodically (e.g. every 5 minutes via Windows Task Scheduler
`NuVo-Access-Sync`). Loads default `pilot-env.json` keys on Windows when not
already set in `os.environ`, and exits 0 with zero external calls when there
are no `pending_approval`, unnotified terminal, or pending `wiki_sync` requests.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters.docs import access_self_service as svc  # noqa: E402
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
    common.load_env_file(env_file, _PILOT_ENV_KEYS, explicit=explicit)


def _is_actionable(rec: dict[str, Any], notify: bool) -> bool:
    status = str(rec.get("status") or "").strip()
    return (
        status == "pending_approval"
        or (
            status == "applied"
            and (rec.get("spec") or {}).get("kind") == "workspace"
            and rec.get("wiki_synced") is False
        )
        or (
            notify
            and status in ("applied", "rejected", "canceled")
            and not rec.get("notified")
            and rec.get("wiki_synced") is not False
        )
    )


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
    eff_deps = deps
    if state_dir is not None and eff_state_dir.is_dir():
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
    return common.run_oa_sync(
        eff_state_dir,
        id_key="request_id",
        applied_key="applied",
        applied_actions=("applied", "wiki_synced"),
        missing_msg=f"state_dir does not exist: {eff_state_dir}",
        iter_records=svc._iter_requests,
        is_actionable=_is_actionable,
        sync_one=lambda _root, req_id, do_notify, is_dry: svc.sync_request(
            req_id, deps=eff_deps, notify=do_notify, dry_run=is_dry
        ),
        dry_run=dry_run,
        notify=notify,
        allow_missing=allow_missing,
    )


def build_parser() -> argparse.ArgumentParser:
    return common.build_sync_parser(
        description="Sync pending yellow-tier self-service OA access requests.",
        state_dir_help="Override NUVO_ACCESS_STATE_DIR.",
        allow_missing_help="Exit 0 if state dir is missing.",
        dry_run_help="Inspect without applying or notifying.",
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
