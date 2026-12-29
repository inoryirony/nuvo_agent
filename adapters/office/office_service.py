#!/usr/bin/env python3
"""Unified Pulsar `kind: exec` gateway service for NuVo office adapters.

Aggregates `doc_translate` (3 tools, lock: `doc_translate`) and `image_ops` (4 tools,
lock: `image_ops`) while preserving every tool's exact `lock` and schema.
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
from adapters.office import doc_translate, image_ops  # noqa: E402

SERVICE_NAME = "office"
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__office__", "mcp__doc_translate__", "mcp__image_ops__")


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _wrap_doc_translate(req: dict[str, Any]) -> dict[str, Any]:
    args = req.get("arguments")
    caller = req.get("caller")
    return doc_translate.invoke_action(
        action=str(req.get("action") or ""),
        arguments=args if isinstance(args, dict) else {},
        caller=caller if isinstance(caller, dict) else {},
    )


def _wrap_image_ops(req: dict[str, Any]) -> dict[str, Any]:
    args = req.get("arguments")
    caller = req.get("caller")
    return image_ops.invoke_action(
        action=str(req.get("action") or ""),
        arguments=args if isinstance(args, dict) else {},
        caller=caller if isinstance(caller, dict) else {},
    )


def _with_default_lock(spec: dict[str, Any], default_lock: str) -> dict[str, Any]:
    out = dict(spec)
    if not str(out.get("lock") or "").strip():
        out["lock"] = default_lock
    return out


_CHILDREN: tuple[tuple[Any, str, Callable[[dict[str, Any]], dict[str, Any]]], ...] = (
    (doc_translate, "doc_translate", _wrap_doc_translate),
    (image_ops, "image_ops", _wrap_image_ops),
)


def _build_router() -> dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    router: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {}
    for mod, _default_lock, handler in _CHILDREN:
        for spec in mod.describe_tools().get("tools", []):
            name = str(spec.get("name") or "").strip()
            action = str(spec.get("action") or name).strip()
            if not name:
                raise ValueError(f"Office tool spec in {mod.__name__} missing 'name'.")
            if name in router:
                raise ValueError(f"Duplicate office tool name: {name!r}")
            router[name] = (action, handler)
            if action and action != name:
                if action in router:
                    raise ValueError(f"Duplicate office action name: {action!r}")
                router[action] = (action, handler)
    return router


TOOL_ROUTER: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = _build_router()


def describe_tools() -> dict[str, Any]:
    """Concatenate office tool specs with explicit per-tool locks."""
    tools: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for mod, default_lock, _handler in _CHILDREN:
        for spec in mod.describe_tools().get("tools", []):
            name = str(spec.get("name") or "").strip()
            if not name:
                raise ValueError(f"Office tool spec in {mod.__name__} missing 'name'.")
            if name in seen_names:
                raise ValueError(f"Duplicate office tool name in office_service: {name!r}")
            seen_names.add(name)
            tools.append(_with_default_lock(spec, default_lock))
    return {"tools": tools}


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Normalize tool/action name and dispatch to the owning office adapter."""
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
    raise AdapterError("UNKNOWN_ACTION", f"Unsupported office tool/action {raw_label!r}")


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=(AdapterError,))


if __name__ == "__main__":
    raise SystemExit(main())
