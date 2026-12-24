#!/usr/bin/env python3
"""Unified Pulsar `kind: exec` gateway service for NuVo SKSoft ERP adapters.

Aggregates ERP child adapters under one `erp` service so `tool-gateway.json` exposes all
ERP tools through a single command while preserving per-tool `lock` and `dry_run_when`.
New ERP adapter modules (e.g. `erp_po_confirm`) register by appending to `CHILD_MODULES`.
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
from adapters.erp import (  # noqa: E402
    erp_cg_plan_draft,
    erp_kit_check,
    erp_mrp_compile,
    erp_perm,
    erp_plan_draft,
    erp_po,
    erp_po_confirm,
    erp_purchase_inbound,
    erp_query,
    erp_stock_draft,
    erp_stock_pick,
)

SERVICE_NAME = "erp"
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__erp__", "mcp__erp_plan__")

# Plug in new ERP adapters by importing and adding here.
CHILD_MODULES: tuple[Any, ...] = (
    erp_stock_draft,
    erp_plan_draft,
    erp_po_confirm,
    erp_mrp_compile,
    erp_cg_plan_draft,
    erp_query,
    erp_kit_check,
    erp_perm,
    erp_po,
    erp_stock_pick,
    erp_purchase_inbound,
)

# Legacy action aliases kept for backward compatibility during erp_plan -> erp migration.
_LEGACY_ALIASES: dict[str, tuple[str, Any]] = {
    "draft": ("erp_plan_draft", erp_plan_draft),
}


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _build_router() -> dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    router: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {}
    for mod in CHILD_MODULES:
        handler = mod.handle_request
        for spec in mod.describe_tools().get("tools", []):
            name = str(spec.get("name") or "").strip()
            action = str(spec.get("action") or name).strip()
            if not name:
                raise ValueError(f"ERP tool spec in {mod.__name__} is missing a non-empty 'name'.")
            if name in router:
                raise ValueError(f"Duplicate ERP tool name registered in erp_service: {name!r}")
            router[name] = (action, handler)
            if action and action != name:
                if action in router:
                    raise ValueError(f"Duplicate ERP action name registered in erp_service: {action!r}")
                router[action] = (action, handler)
    for alias, (canonical_action, mod) in _LEGACY_ALIASES.items():
        if alias not in router:
            router[alias] = (canonical_action, mod.handle_request)
    return router


TOOL_ROUTER: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = _build_router()


def describe_tools() -> dict[str, Any]:
    """Concatenate child adapter tool specs and assert globally unique tool names."""
    tools: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for mod in CHILD_MODULES:
        for spec in mod.describe_tools().get("tools", []):
            name = str(spec.get("name") or "").strip()
            if not name:
                raise ValueError(f"ERP tool spec in {mod.__name__} is missing 'name'.")
            if name in seen_names:
                raise ValueError(f"Duplicate ERP tool name in erp_service.describe_tools: {name!r}")
            seen_names.add(name)
            tools.append(spec)
    return {"tools": tools}


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Normalize tool/action name and dispatch to the owning child ERP adapter."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")

    candidates = (
        _strip_service_prefix(req.get("action")),
        _strip_service_prefix(req.get("tool")),
    )
    for key in candidates:
        if key and key in TOOL_ROUTER:
            canonical_action, handler = TOOL_ROUTER[key]
            child_req = dict(req)
            child_req["action"] = canonical_action
            return handler(child_req)

    raw_label = candidates[0] or candidates[1]
    raise AdapterError("UNKNOWN_ACTION", f"Unsupported ERP tool/action {raw_label!r}")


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
