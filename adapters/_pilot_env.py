"""Shared pure-stdlib loader for ``pilot-env.json`` configuration files."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, MutableMapping
from pathlib import Path
from typing import Any

DEFAULT_PILOT_ENV_PATH = Path(r"D:\work\erp-pilot\pilot-env.json")


def _fallback_value(default: Any) -> Any:
    if default is None:
        return {}
    if isinstance(default, dict):
        return dict(default)
    return default


def load_pilot_env(
    path: str | Path | None,
    *,
    default: Any = None,
    missing_ok: bool = True,
    strict_root: bool = False,
    ignore_errors: bool = False,
    expand_env: bool = False,
) -> dict[str, Any]:
    """Load a JSON object from ``pilot-env.json`` using ``utf-8-sig``.

    - Missing/blank ``path`` returns ``default`` (or ``{}``) when ``missing_ok=True``,
      otherwise raises ``FileNotFoundError``.
    - Invalid JSON raises ``json.JSONDecodeError`` unless ``ignore_errors=True``.
    - Non-object JSON roots raise ``ValueError`` when ``strict_root=True`` (unless
      ``ignore_errors=True``); otherwise return ``default`` (or ``{}``).
    - When ``expand_env=True``, expands ``$VAR`` / ``${VAR}`` / ``%VAR%`` via
      ``os.path.expandvars`` on string values.
    """
    if path is None or (isinstance(path, str) and not path.strip()):
        if not missing_ok:
            raise FileNotFoundError(f"env file not found: {path}")
        return _fallback_value(default)
    env_path = Path(path.strip() if isinstance(path, str) else path)
    if not env_path.is_file():
        if not missing_ok:
            raise FileNotFoundError(f"env file not found: {env_path}")
        return _fallback_value(default)
    try:
        raw = json.loads(env_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        if ignore_errors:
            return _fallback_value(default)
        raise
    if not isinstance(raw, dict):
        if strict_root and not ignore_errors:
            raise ValueError(f"env file root must be a JSON object: {env_path}")
        return _fallback_value(default)
    if not expand_env:
        return raw
    return {
        k: os.path.expandvars(v) if isinstance(v, str) else v
        for k, v in raw.items()
    }


def apply_pilot_env(
    env_file: str | Path,
    keys: Iterable[str],
    *,
    explicit: bool = False,
    expand_env: bool = True,
    environ: MutableMapping[str, str] | None = None,
) -> dict[str, Any]:
    """Populate unset environment variables listed in ``keys`` from ``env_file``."""
    target: MutableMapping[str, str] = os.environ if environ is None else environ
    raw = load_pilot_env(
        env_file,
        default={},
        missing_ok=not explicit,
        strict_root=explicit,
        expand_env=False,
    )
    if not raw:
        return raw
    for key in keys:
        val = raw.get(key)
        if isinstance(val, str) and val.strip() and not target.get(key):
            cleaned = val.strip()
            target[key] = os.path.expandvars(cleaned) if expand_env else cleaned
    return raw


__all__ = [
    "DEFAULT_PILOT_ENV_PATH",
    "apply_pilot_env",
    "load_pilot_env",
]
