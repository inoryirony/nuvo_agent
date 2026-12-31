"""Shared stateless sync runner and CLI scaffold for OA approval sync jobs."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from adapters._pilot_env import DEFAULT_PILOT_ENV_PATH, apply_pilot_env
from adapters._two_phase import AdapterError

DEFAULT_ENV_FILE = DEFAULT_PILOT_ENV_PATH


def load_env_file(
    env_file: Path,
    keys: Iterable[str],
    *,
    explicit: bool = False,
) -> None:
    """Populate unset environment variables from a JSON env file."""
    apply_pilot_env(env_file, keys, explicit=explicit, expand_env=True)


def _empty_report(
    eff_state_dir: Path | None,
    applied_key: str,
    *,
    ok: bool,
    errors: list[dict[str, str]] | None = None,
    warning: str = "",
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "ok": ok,
        "state_dir": str(eff_state_dir) if eff_state_dir is not None else "",
        "checked": 0,
        applied_key: [],
        "rejected": [],
        "canceled": [],
        "notified": [],
        "errors": list(errors or []),
    }
    if warning:
        report["warning"] = warning
    return report


def run_oa_sync(
    eff_state_dir: Path | None,
    *,
    id_key: str,
    applied_key: str,
    applied_actions: tuple[str, ...],
    missing_msg: str,
    iter_records: Callable[[Path], list[dict[str, Any]]],
    is_actionable: Callable[[dict[str, Any], bool], bool],
    sync_one: Callable[[Path, str, bool, bool], dict[str, Any]],
    dry_run: bool = False,
    notify: bool = True,
    allow_missing: bool = False,
    catch_iter_adapter_error: bool = False,
) -> dict[str, Any]:
    """Run one stateless scan-and-sync pass over a directory of OA state records."""
    if eff_state_dir is None or not eff_state_dir.is_dir():
        if allow_missing:
            return _empty_report(eff_state_dir, applied_key, ok=True, warning=missing_msg)
        return _empty_report(
            eff_state_dir,
            applied_key,
            ok=False,
            errors=[{id_key: "", "error": f"STATE_DIR_MISSING: {missing_msg}"}],
        )

    if catch_iter_adapter_error:
        try:
            records = iter_records(eff_state_dir)
        except AdapterError as exc:
            return _empty_report(
                eff_state_dir,
                applied_key,
                ok=False,
                errors=[{id_key: "", "error": str(exc)}],
            )
    else:
        records = iter_records(eff_state_dir)

    actionable = [rec for rec in records if is_actionable(rec, notify)]
    if not actionable:
        return _empty_report(eff_state_dir, applied_key, ok=True)

    applied: list[str] = []
    rejected: list[str] = []
    canceled: list[str] = []
    notified: list[str] = []
    errors: list[dict[str, str]] = []

    for rec in actionable:
        item_id = str(rec.get(id_key) or "")
        try:
            res = sync_one(eff_state_dir, item_id, notify, dry_run)
        except AdapterError as exc:
            errors.append({id_key: item_id, "error": str(exc)})
            continue
        except Exception as exc:  # pragma: no cover - defensive boundary for scheduled task
            errors.append({id_key: item_id, "error": f"{type(exc).__name__}: {exc}"})
            continue

        action = str(res.get("action") or "")
        if action == "error":
            errors.append({id_key: item_id, "error": str(res.get("error") or "unknown error")})
        elif action in applied_actions:
            applied.append(item_id)
        elif action == "rejected":
            rejected.append(item_id)
        elif action == "canceled":
            canceled.append(item_id)
        if res.get("notified") is True:
            notified.append(item_id)
        elif res.get("notify_error"):
            errors.append({id_key: item_id, "error": f"NOTIFY_FAILED: {res['notify_error']}"})

    return {
        "ok": not errors,
        "state_dir": str(eff_state_dir),
        "checked": len(actionable),
        applied_key: applied,
        "rejected": rejected,
        "canceled": canceled,
        "notified": notified,
        "errors": errors,
    }


def build_sync_parser(
    *,
    description: str,
    state_dir_help: str,
    allow_missing_help: str,
    dry_run_help: str,
) -> argparse.ArgumentParser:
    """Build the shared CLI argument parser for stateless OA approval sync jobs."""
    p = argparse.ArgumentParser(description=description)
    p.add_argument("--state-dir", help=state_dir_help)
    p.add_argument(
        "--env-file",
        help="Optional JSON env file (defaults to D:\\work\\erp-pilot\\pilot-env.json on Windows if present).",
    )
    p.add_argument("--allow-missing", action="store_true", help=allow_missing_help)
    p.add_argument("--dry-run", action="store_true", help=dry_run_help)
    p.add_argument("--no-notify", action="store_true", help="Do not send DingTalk DM notifications.")
    p.add_argument("--json", action="store_true", help="Print JSON summary (default output format).")
    return p


def run_sync_cli(
    argv: list[str] | None,
    *,
    parser: argparse.ArgumentParser,
    load_env: Callable[..., None],
    run_fn: Callable[..., dict[str, Any]],
    default_env_file: Path = DEFAULT_ENV_FILE,
) -> int:
    """Parse CLI args, load optional env file, invoke ``run_fn``, and print JSON."""
    args = parser.parse_args(argv)
    if args.env_file:
        load_env(Path(args.env_file), explicit=True)
    elif sys.platform == "win32" and default_env_file.is_file():
        load_env(default_env_file)
    state_dir = Path(args.state_dir) if args.state_dir else None
    report = run_fn(
        state_dir,
        dry_run=bool(args.dry_run),
        notify=not bool(args.no_notify),
        allow_missing=bool(args.allow_missing),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


__all__ = [
    "DEFAULT_ENV_FILE",
    "build_sync_parser",
    "load_env_file",
    "run_oa_sync",
    "run_sync_cli",
]
