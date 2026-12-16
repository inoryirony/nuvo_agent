#!/usr/bin/env python3
"""Shared internal helpers for NuVo Tool Gateway exec adapters.

Centralizes:
- PowerShell stdout/stderr decoding (BOM-safe UTF-8 with GB18030 fallback)
- Two-phase HMAC preview token mint/verify/consume delegated to Pulsar's
  `workflows.aide.helpers.preview_token` helper
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    _preview_token = importlib.import_module("workflows.aide.helpers.preview_token")
except ImportError as exc:  # pragma: no cover - environment misconfiguration
    raise ImportError(
        "Pulsar helper 'workflows.aide.helpers.preview_token' is not importable. "
        "Install pulsar in editable mode (`uv pip install -e ../pulsar`) or set "
        "`PYTHONPATH=/path/to/pulsar` before running NuVo adapters or tests."
    ) from exc

PreviewTokenError: Any = _preview_token.PreviewTokenError
consume_token_once = _preview_token.consume_token_once
mint_token = _preview_token.mint_token
payload_digest = _preview_token.payload_digest
verify_and_consume_token = _preview_token.verify_and_consume_token
verify_token = _preview_token.verify_token

# Map Pulsar's canonical PreviewTokenError codes to NuVo's historical AdapterError codes.
PREVIEW_ERROR_CODE_MAP: dict[str, str] = {
    "PREVIEW_SECRET_UNCONFIGURED": "PREVIEW_SECRET_UNCONFIGURED",
    "PREVIEW_TOKEN_REQUIRED": "PREVIEW_REQUIRED",
    "PREVIEW_TOKEN_INVALID": "PREVIEW_INVALID",
    "PREVIEW_TOKEN_EXPIRED": "PREVIEW_EXPIRED",
    "PREVIEW_TOKEN_MISMATCH": "PREVIEW_MISMATCH",
    "PREVIEW_TOKEN_REPLAYED": "PREVIEW_ALREADY_USED",
    "PREVIEW_STORE_ERROR": "PREVIEW_STORE_ERROR",
}


def decode_ps_bytes(raw: bytes | str | None) -> str:
    """Decode PowerShell subprocess output safely, stripping any UTF-8 BOM.

    Windows PowerShell emits OEM CP936/GB18030 unless UTF-8 is explicitly forced,
    and legacy SQL Server 2000 varchar columns can contain a truncated GBK lead byte.
    When both strict UTF-8 and strict GB18030 fail, choose whichever lossy decode
    produces fewer U+FFFD replacement characters instead of blindly decoding GBK
    as UTF-8 (which turns every Chinese character in the stream into mojibake).
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.lstrip("\ufeff")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gb18030")
    except UnicodeDecodeError:
        pass
    gb = raw.decode("gb18030", errors="replace").lstrip("\ufeff")
    u8 = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    return gb if gb.count("\ufffd") <= u8.count("\ufffd") else u8


def get_preview_secret(error_cls: Callable[[str, str], Exception]) -> str:
    """Read `NUVO_PREVIEW_SECRET` or raise `PREVIEW_SECRET_UNCONFIGURED`."""
    secret = str(os.environ.get("NUVO_PREVIEW_SECRET") or "").strip()
    if not secret:
        raise error_cls(
            "PREVIEW_SECRET_UNCONFIGURED",
            "NUVO_PREVIEW_SECRET env var must be configured in tool-gateway.json for two-phase confirmation.",
        )
    return secret


def _raise_mapped_preview_error(
    exc: PreviewTokenError,
    error_cls: Callable[[str, str], Exception],
) -> None:
    mapped_code = PREVIEW_ERROR_CODE_MAP.get(exc.code, exc.code)
    raise error_cls(mapped_code, exc.message) from exc


def mint_adapter_preview_token(
    *,
    prefix: str,
    digest: str,
    ttl_sec: int = 300,
    now_ts: int | None = None,
    error_cls: Callable[[str, str], Exception],
) -> tuple[str, int]:
    """Mint an HMAC-signed preview token using `NUVO_PREVIEW_SECRET`."""
    secret = get_preview_secret(error_cls)
    try:
        return mint_token(
            secret=secret,
            prefix=prefix,
            digest=digest,
            ttl_sec=ttl_sec,
            now_ts=now_ts,
        )
    except PreviewTokenError as exc:
        _raise_mapped_preview_error(exc, error_cls)
        raise  # unreachable


def verify_adapter_preview_header(
    token: str,
    *,
    expected_prefix: str,
    now_ts: int | None = None,
    error_cls: Callable[[str, str], Exception],
) -> tuple[str, int, str, str]:
    """Fast-fail validate token format, prefix, expiry, and HMAC signature before DB access.

    Full payload digest matching and single-use consumption are performed afterward by
    `verify_and_consume_adapter_token`.
    """
    raw = str(token or "").strip()
    parts = raw.split(".")
    if len(parts) != 4 or parts[0] != expected_prefix:
        raise error_cls(
            "PREVIEW_REQUIRED",
            f"Formal commit requires a valid preview_token ({expected_prefix}.*) obtained from a dry-run (commit=false) of the exact same write.",
        )
    secret = get_preview_secret(error_cls)
    try:
        _prefix, exp = verify_token(
            raw,
            secret=secret,
            expected_prefix=expected_prefix,
            expected_digest=parts[2],
            now_ts=now_ts,
        )
    except PreviewTokenError as exc:
        _raise_mapped_preview_error(exc, error_cls)
        raise  # unreachable
    return raw, exp, parts[2], parts[3]


def verify_and_consume_adapter_token(
    token: str,
    *,
    expected_prefix: str,
    known_prefixes: tuple[str, ...] | frozenset[str] | set[str] | None = None,
    expected_digest: str,
    store_path: Path,
    now_ts: int | None = None,
    retention_sec: int = 3600,
    error_cls: Callable[[str, str], Exception],
) -> tuple[str, int]:
    """Verify HMAC preview token (prefix, expiry, digest, signature) and consume it atomically."""
    raw = str(token or "").strip()
    parts = raw.split(".")
    valid_prefixes = set(known_prefixes) if known_prefixes is not None else {expected_prefix}
    if len(parts) != 4 or parts[0] not in valid_prefixes:
        raise error_cls(
            "PREVIEW_REQUIRED",
            "Formal commit requires a valid preview_token obtained from a dry-run (commit=false) of the exact same request.",
        )
    if parts[0] != expected_prefix:
        raise error_cls(
            "PREVIEW_MISMATCH",
            "preview_token was minted for a different tool/flow; run a fresh dry-run preview before committing.",
        )
    secret = get_preview_secret(error_cls)
    try:
        return verify_and_consume_token(
            raw,
            secret=secret,
            expected_prefix=expected_prefix,
            expected_digest=expected_digest,
            store_path=store_path,
            now_ts=now_ts,
            retention_sec=retention_sec,
        )
    except PreviewTokenError as exc:
        _raise_mapped_preview_error(exc, error_cls)
        raise  # unreachable
    except (OSError, ValueError) as exc:
        raise error_cls("PREVIEW_STORE_ERROR", f"Cannot persist single-use token guard: {exc}") from exc


__all__ = [
    "PREVIEW_ERROR_CODE_MAP",
    "PreviewTokenError",
    "consume_token_once",
    "decode_ps_bytes",
    "get_preview_secret",
    "mint_adapter_preview_token",
    "mint_token",
    "payload_digest",
    "verify_adapter_preview_header",
    "verify_and_consume_adapter_token",
    "verify_and_consume_token",
    "verify_token",
]
