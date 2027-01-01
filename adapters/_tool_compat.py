"""Standalone stdlib compatibility helpers vendored from Pulsar shared modules.

Allows every standalone tool under ``adapters/hardware/`` and ``adapters/office/``
to run both as ``python -m adapters.<domain>.<name>`` and directly as
``python -X utf8 <nuvo_root>/adapters/<domain>/<name>.py`` with zero dependency
on ``pulsar`` being installed or present on ``PYTHONPATH``.
"""

from __future__ import annotations

import ntpath
import os
import re
import stat
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Stdio encoding (from packages.common.text_io)
# ---------------------------------------------------------------------------


def reconfigure_utf8_stdio(*, include_stdin: bool = False) -> None:
    """Best-effort reconfigure standard streams to UTF-8 (with replacement on bad bytes)."""
    streams = (sys.stdin, sys.stdout, sys.stderr) if include_stdin else (sys.stdout, sys.stderr)
    for stream in streams:
        try:
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf):
                reconf(encoding="utf-8", errors="replace")
        except (OSError, ValueError, AttributeError):
            continue


# ---------------------------------------------------------------------------
# Atomic replace & strict boolean parsing (from packages.common.json_io)
# ---------------------------------------------------------------------------


def replace_file_atomic(
    src: Path | str,
    dst: Path | str,
    *,
    attempts: int = 8,
    base_delay_sec: float = 0.02,
) -> Path:
    """Replace ``dst`` with ``src`` atomically, retrying transient Windows ``PermissionError``."""
    src_path = Path(src)
    target = Path(dst)
    if os.name != "nt":
        os.replace(src_path, target)
        return target
    last_err: PermissionError | None = None
    max_attempts = max(1, attempts)
    for attempt in range(max_attempts):
        try:
            os.replace(src_path, target)
            return target
        except PermissionError as exc:
            last_err = exc
            if attempt + 1 < max_attempts:
                time.sleep(base_delay_sec * (attempt + 1))
    if last_err is not None:
        raise last_err
    raise RuntimeError("replace_file_atomic exhausted attempts without capturing an error")


def parse_bool(
    value: Any,
    *,
    default: bool = False,
    strict: bool = False,
    field_name: str = "",
) -> bool:
    """Strictly parse a boolean value without failing open on arbitrary strings.

    When ``strict=True``, unrecognized inputs raise ``ValueError`` (``None`` still
    returns ``default``).
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("1", "true", "yes", "on"):
            return True
        if norm in ("0", "false", "no", "off"):
            return False
    if strict:
        label = f" for {field_name}" if field_name else ""
        raise ValueError(f"invalid boolean value{label}: {value!r}")
    return default


# ---------------------------------------------------------------------------
# Redirect blocking (from workflows._shared.http_client)
# ---------------------------------------------------------------------------

RedirectErrorFactory = Callable[
    [urllib.request.Request, Any, int, str, Any, str],
    Exception,
]


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP 3xx redirects so credentials and requests never leave the target origin.

    When ``error_factory`` is omitted, ``redirect_request()`` returns ``None`` (causing urllib to
    raise ``HTTPError`` for 3xx responses without following them). When supplied, the returned
    exception is raised directly so callers preserve their domain-specific error types.
    """

    def __init__(self, *, error_factory: RedirectErrorFactory | None = None) -> None:
        self._error_factory = error_factory

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if self._error_factory is not None:
            raise self._error_factory(req, fp, code, msg, headers, newurl)
        return None


# ---------------------------------------------------------------------------
# Symlink / junction / reparse-point safety (from workflows._shared.path_safety)
# ---------------------------------------------------------------------------

_WIN_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
# Windows Cloud Files / OneDrive placeholders: IO_REPARSE_TAG_CLOUD (0x9000001A) .. CLOUD_F (0x9000F01A)
_WIN_CLOUD_TAG_MASK = 0xFFFF0FFF
_WIN_CLOUD_TAG_VALUE = 0x9000001A


def is_cloud_placeholder_reparse_tag(tag: int) -> bool:
    """Return True only for Windows OneDrive / Cloud Files placeholder reparse tags."""
    return tag != 0 and (tag & _WIN_CLOUD_TAG_MASK) == _WIN_CLOUD_TAG_VALUE


def inspect_reparse_or_symlink(
    path: Path | str,
    *,
    lstat_fn: Callable[[Path], Any] | None = None,
    is_windows: bool | None = None,
) -> tuple[bool, Any | None, str]:
    """Return ``(blocked, stat_result, reason)`` checking POSIX symlinks, junctions, and reparse tags.

    Fail-closed contract:
      - ``FileNotFoundError`` returns ``(False, None, "")``.
      - Any other ``OSError`` returns ``(True, None, reason)``.
      - ``stat.S_ISLNK(st.st_mode)`` returns ``(True, st, reason)``.
      - Any non-zero ``st_reparse_tag`` or ``FILE_ATTRIBUTE_REPARSE_POINT`` returns ``(True, st, reason)``,
        exempting ONLY OneDrive/Cloud Files placeholder tags ``(tag & 0xFFFF0FFF) == 0x9000001A``.
        WSL LX symlinks, mount points, AppExecLink, WCI_LINK, and unreadable/zero tags fail closed.
      - ``os.path.isjunction(path)`` (when available) returns ``(True, st, reason)`` and fails closed on ``OSError``.
    """
    p = Path(path)
    stat_call = os.lstat if lstat_fn is None else lstat_fn
    win = (os.name == "nt") if is_windows is None else is_windows
    try:
        st = stat_call(p)
    except FileNotFoundError:
        return False, None, ""
    except OSError as exc:
        return True, None, f"cannot lstat path component {p}: {exc}"

    mode = getattr(st, "st_mode", 0)
    if stat.S_ISLNK(mode):
        return True, st, f"symlink not allowed: {p}"

    reparse_tag = int(getattr(st, "st_reparse_tag", 0) or 0)
    file_attrs = int(getattr(st, "st_file_attributes", 0) or 0)
    if reparse_tag != 0 or (file_attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
        if is_cloud_placeholder_reparse_tag(reparse_tag):
            return False, st, ""
        return (
            True,
            st,
            f"blocked Windows reparse point (tag=0x{reparse_tag:08X}, attrs=0x{file_attrs:08X}): {p}",
        )

    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction) and (win or is_windows is None):
        try:
            if is_junction(p):
                return True, st, f"directory junction not allowed: {p}"
        except OSError as exc:
            return True, st, f"cannot check junction status for {p}: {exc}"

    return False, st, ""


def is_reparse_or_symlink(
    path: Path | str,
    *,
    lstat_fn: Callable[[Path], Any] | None = None,
    is_windows: bool | None = None,
) -> bool:
    """Return True if ``path`` is a symlink, junction, non-cloud reparse point, or unreadable."""
    blocked, _, _ = inspect_reparse_or_symlink(path, lstat_fn=lstat_fn, is_windows=is_windows)
    return blocked


def is_owner_caller(caller: Mapping[str, Any] | None) -> bool:
    """Return True when trusted gateway caller represents the host owner."""
    if not isinstance(caller, Mapping):
        return False
    principal = str(caller.get("principal") or "").strip().lower()
    role = str(caller.get("speaker_role") or "").strip().lower()
    return principal == "owner" or role == "owner" or caller.get("is_owner") is True


def validate_lane_dir(raw_lane: Any) -> tuple[Path | None, str]:
    """Validate and resolve a caller ``lane_dir`` without allowing traversal or symlinks.

    Returns ``(resolved_path, "")`` on success, ``(None, "")`` when absent/blank,
    or ``(None, reason)`` when a non-empty value is unsafe or malformed.
    """
    if raw_lane is None:
        return None, ""
    if not isinstance(raw_lane, str):
        return None, "lane_dir must be a string"
    lane_s = raw_lane.strip()
    if not lane_s:
        return None, ""
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in {"\r", "\n"} for ch in lane_s):
        return None, "lane_dir contains control characters"
    slash_norm = lane_s.replace("/", "\\")
    if slash_norm.startswith(("\\\\?\\", "\\\\.\\")) or lane_s.startswith(("\\\\", "//")):
        return None, "lane_dir extended/UNC path is not allowed"
    if ".." in [p for p in re.split(r"[\\/]+", lane_s) if p]:
        return None, "lane_dir must not contain '..'"
    if os.name == "nt" and re.match(r"^[A-Za-z]:[\\/]", lane_s):
        norm = ntpath.normpath(slash_norm)
        _, tail = ntpath.splitdrive(norm)
        if not tail.strip("\\"):
            return None, "lane_dir cannot be a drive root"
        lane_path = Path(norm)
    elif lane_s.startswith("/"):
        if os.name == "nt":
            return None, "POSIX lane_dir is not valid on Windows"
        norm = os.path.normpath(lane_s)
        if norm == "/":
            return None, "lane_dir cannot be filesystem root"
        lane_path = Path(norm)
    else:
        return None, "lane_dir must be an absolute path"
    if not lane_path.is_absolute() or lane_path.parent == lane_path:
        return None, "lane_dir must be an absolute non-root path"
    if is_reparse_or_symlink(lane_path, lstat_fn=os.lstat):
        return None, "lane_dir must not be a symlink or reparse point"
    try:
        resolved = Path(os.path.realpath(str(lane_path)))
    except OSError as exc:
        return None, f"cannot resolve lane_dir: {exc}"
    return resolved, ""


__all__ = [
    "NoRedirectHandler",
    "RedirectErrorFactory",
    "inspect_reparse_or_symlink",
    "is_cloud_placeholder_reparse_tag",
    "is_owner_caller",
    "is_reparse_or_symlink",
    "parse_bool",
    "reconfigure_utf8_stdio",
    "replace_file_atomic",
    "validate_lane_dir",
]
