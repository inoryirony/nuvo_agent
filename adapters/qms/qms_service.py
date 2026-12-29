#!/usr/bin/env python3
"""Unified Pulsar `kind: exec` gateway service for NuVo QMS adapters.

Aggregates all 6 QMS child adapters under one `qms` service matching `erp_service.py`,
while preserving every tool's exact `lock` (`qms`, `qms_write`, `qms_read`,
`qms_process_read`, `qms_process_write`, `qms_qa_write`, `qms_patrol_write`,
`qms_tracking_write`) and `dry_run_when`.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402
from adapters.qms import (  # noqa: E402
    qms_iqc_adapter,
    qms_patrol_write,
    qms_process_write,
    qms_qa_draft,
    qms_query_adapter,
    qms_tracking_write,
)

SERVICE_NAME = "qms"
_STRIP_PREFIXES: tuple[str, ...] = (
    "mcp__qms__",
    "mcp__qms_query__",
    "mcp__qms_iqc__",
    "mcp__qms_process__",
    "mcp__qms_qa__",
    "mcp__qms_patrol__",
    "mcp__qms_tracking__",
)

CHILD_MODULES: tuple[Any, ...] = (
    qms_query_adapter,
    qms_iqc_adapter,
    qms_process_write,
    qms_qa_draft,
    qms_patrol_write,
    qms_tracking_write,
)


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _build_router() -> dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    router: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {}
    action_counts: dict[str, int] = {}
    specs_by_mod: list[tuple[Callable[[dict[str, Any]], dict[str, Any]], list[dict[str, Any]]]] = []
    for mod in CHILD_MODULES:
        handler = mod.handle_request
        specs = list(mod.describe_tools().get("tools", []))
        specs_by_mod.append((handler, specs))
        for spec in specs:
            action = str(spec.get("action") or spec.get("name") or "").strip()
            if action:
                action_counts[action] = action_counts.get(action, 0) + 1
    for handler, specs in specs_by_mod:
        for spec in specs:
            name = str(spec.get("name") or "").strip()
            action = str(spec.get("action") or name).strip()
            if not name:
                raise ValueError("QMS tool spec is missing a non-empty 'name'.")
            if name in router:
                raise ValueError(f"Duplicate QMS tool name registered in qms_service: {name!r}")
            router[name] = (action, handler)
    # Only expose short action aliases when globally unique across all 6 QMS modules
    # (e.g. `lookup` and `create` collide across modules, so callers must use unique tool names).
    for handler, specs in specs_by_mod:
        for spec in specs:
            name = str(spec.get("name") or "").strip()
            action = str(spec.get("action") or name).strip()
            if action and action != name and action_counts.get(action) == 1 and action not in router:
                router[action] = (action, handler)
    return router


TOOL_ROUTER: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = _build_router()


def describe_tools() -> dict[str, Any]:
    """Concatenate child QMS adapter tool specs and assert globally unique tool names."""
    tools: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for mod in CHILD_MODULES:
        for spec in mod.describe_tools().get("tools", []):
            name = str(spec.get("name") or "").strip()
            if not name:
                raise ValueError(f"QMS tool spec in {mod.__name__} is missing a non-empty 'name'.")
            if name in seen_names:
                raise ValueError(f"Duplicate QMS tool name in qms_service.describe_tools: {name!r}")
            seen_names.add(name)
            tools.append(spec)
    return {"tools": tools}


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Normalize tool/action name and dispatch to the owning child QMS adapter."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")

    candidates = (
        _strip_service_prefix(req.get("tool")),
        _strip_service_prefix(req.get("action")),
    )
    for key in candidates:
        if key and key in TOOL_ROUTER:
            canonical_action, handler = TOOL_ROUTER[key]
            child_req = dict(req)
            child_req["action"] = canonical_action
            return handler(child_req)

    raw_label = candidates[0] or candidates[1]
    raise AdapterError("UNKNOWN_ACTION", f"Unsupported QMS tool/action {raw_label!r}")


def _child_error_classes() -> tuple[type[Exception], ...]:
    classes: list[type[Exception]] = [AdapterError]
    for mod in CHILD_MODULES:
        err_cls = getattr(mod, "AdapterError", None)
        if isinstance(err_cls, type) and issubclass(err_cls, Exception) and err_cls not in classes:
            classes.append(err_cls)
    return tuple(classes)


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=_child_error_classes())


if __name__ == "__main__":
    raise SystemExit(main())
