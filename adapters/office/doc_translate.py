"""Generic Pulsar ToolGatewayServer exec service for layout-preserving document
normalization and translation (`adapters.office.doc_translate`).

Pure Python stdlib (Python 3.11+): no required third-party dependencies.

Exposes three ToolGatewayServer exec tools via `--describe` / `--invoke` (or default
stdin JSON invocation matching `ToolGatewayServer._invoke_exec_tool`):
1. `doc_normalize`: Headless LibreOffice (`soffice`) conversion of legacy/office files
   into canonical modern formats (`docx`, `xlsx`, `pptx`, `pdf`) using an isolated
   per-invocation `-env:UserInstallation=...` profile directory.
2. `doc_translate_ooxml`: Layout-preserving OOXML XML-node extraction and in-place
   replacement for `.docx`, `.xlsx`, and `.pptx` (`extract`, `apply`, `translate`),
   preserving tables, merged cells, images, borders, styles, and Excel formulas,
   with optional `font_scale` and LibreOffice PDF `verify_layout` page-overflow check.
3. `doc_translate_pdf`: Layout-preserving PDF translation wrapper around `babeldoc` /
   `pdf2zh` CLI with graceful `DEPENDENCY_MISSING` / `CONFIG_MISSING` errors and
   page-count parity checks.

CLI usage:
    python -m adapters.office.doc_translate --describe
    python -m adapters.office.doc_translate --invoke < request.json
    python -m adapters.office.doc_translate < request.json
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import math
import ntpath
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._tool_compat import (  # noqa: E402
    NoRedirectHandler,
    is_reparse_or_symlink as _shared_is_reparse_or_symlink,
    reconfigure_utf8_stdio,
    replace_file_atomic,
)

# OOXML standard namespaces
XML_NS = "http://www.w3.org/XML/1998/namespace"
XML_SPACE = f"{{{XML_NS}}}space"

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"

_W_P = f"{{{W_NS}}}p"
_W_T = f"{{{W_NS}}}t"
_W_SZ = f"{{{W_NS}}}sz"
_W_SZCS = f"{{{W_NS}}}szCs"
_W_TXBX_CONTENT = f"{{{W_NS}}}txbxContent"
_W_DRAWING = f"{{{W_NS}}}drawing"
_W_PICT = f"{{{W_NS}}}pict"
_W_DEL = f"{{{W_NS}}}del"

_S_SI = f"{{{S_NS}}}si"
_S_T = f"{{{S_NS}}}t"
_S_R = f"{{{S_NS}}}r"
_S_RPH = f"{{{S_NS}}}rPh"
_S_C = f"{{{S_NS}}}c"
_S_F = f"{{{S_NS}}}f"
_S_V = f"{{{S_NS}}}v"
_S_IS = f"{{{S_NS}}}is"
_S_SZ = f"{{{S_NS}}}sz"
_S_FONT = f"{{{S_NS}}}font"

_A_P = f"{{{A_NS}}}p"
_A_R = f"{{{A_NS}}}r"
_A_T = f"{{{A_NS}}}t"
_A_RPR = f"{{{A_NS}}}rPr"
_A_DEFRPR = f"{{{A_NS}}}defRPr"
_A_ENDPARARPR = f"{{{A_NS}}}endParaRPr"

# Hard resource caps (zip-bomb / memory exhaustion defenses)
MAX_ZIP_ENTRIES = 2000
MAX_XML_PART_BYTES = 20 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_PDF_SCAN_BYTES = 50 * 1024 * 1024
MAX_OBJSTM_DECOMPRESSED_BYTES = 20 * 1024 * 1024
MAX_API_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_ERROR_BODY_READ_BYTES = 8192
_ZIP_COPY_CHUNK_BYTES = 64 * 1024

_LEGACY_TO_MODERN: dict[str, str] = {
    ".doc": "docx",
    ".rtf": "docx",
    ".odt": "docx",
    ".xls": "xlsx",
    ".ods": "xlsx",
    ".csv": "xlsx",
    ".ppt": "pptx",
    ".odp": "pptx",
}

_ALLOWED_NORMALIZE_INPUT_EXTS = frozenset(
    {
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".rtf",
        ".odt",
        ".ods",
        ".odp",
        ".csv",
    }
)
_ALLOWED_NORMALIZE_TARGETS = frozenset({"docx", "xlsx", "pptx", "pdf"})
_OOXML_EXTS = frozenset({".docx", ".xlsx", ".pptx"})
_LEGACY_OFFICE_EXTS = frozenset({".doc", ".xls", ".ppt"})

_COMMON_SOFFICE_PATHS: tuple[str, ...] = (
    "C:/Program Files/LibreOffice/program/soffice.exe",
    "C:/Program Files (x86)/LibreOffice/program/soffice.exe",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    "/usr/bin/soffice",
    "/usr/local/bin/soffice",
)

_NATURAL_NUM_RE = re.compile(r"(\d+)")
_WIN_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_PDF_TYPE_PAGES_RE = re.compile(rb"/Type\s*/Pages\b")
_PDF_TYPE_OBJSTM_RE = re.compile(rb"/Type\s*/ObjStm\b")
_PDF_COUNT_RE = re.compile(rb"/Count\s+(\d+)")
_PDF_SINGLE_PAGE_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z0-9_])")
_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\n?endstream", re.DOTALL)
_ROOT_OPEN_TAG_RE = re.compile(rb"^(<\?xml[^?]*\?>\s*)?(<[^\s/>]+)((?:\s+[^>]*?)?)(/?>)", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_PDF_LANG_RE = re.compile(r"^(?:[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})?|auto)$", re.IGNORECASE)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_ET_NS_LOCK = threading.Lock()
_logger = logging.getLogger(__name__)
_UNSAFE_XML_DECL_RE = re.compile(r"<!\s*(?:doctype|entity)\b", re.IGNORECASE)
_UNSAFE_XML_DECL_BYTES_RE = re.compile(rb"<!\s*(?:doctype|entity)\b", re.IGNORECASE)

DEFAULT_NORMALIZE_TIMEOUT_SEC = 120
DEFAULT_PDF_TRANSLATE_TIMEOUT_SEC = 300
DEFAULT_HTTP_TIMEOUT_SEC = 90
DEFAULT_BATCH_SIZE = 40
DEFAULT_BATCH_MAX_CHARS = 6000


class _ArchiveLimitError(ValueError):
    """Raised when an OOXML zip exceeds hard entry/size decompression caps."""


@dataclass(frozen=True)
class _Segment:
    seg_id: str
    location: str
    text: str


# ---------------------------------------------------------------------------
# Security & filesystem helpers
# ---------------------------------------------------------------------------


def _collect_env_secrets(*extra: str) -> list[str]:
    vals: list[str] = []
    for raw in (
        *extra,
        os.environ.get("PULSAR_TRANSLATE_API_KEY", ""),
        os.environ.get("OPENAI_API_KEY", ""),
    ):
        s = str(raw or "").strip()
        if s and s not in vals:
            vals.append(s)
    return vals


def _redact_secrets(text: str, secrets_to_hide: list[str]) -> str:
    out = str(text or "")
    for secret in secrets_to_hide:
        s = str(secret or "").strip()
        if s and len(s) >= 4:
            out = out.replace(s, "[REDACTED]")
    return out


def _split_allowed_dirs_env(raw: str) -> list[str]:
    """Parse PULSAR_DOC_ALLOWED_DIRS (semicolon or os.pathsep separated)."""
    text = str(raw or "").strip()
    if not text:
        return []
    parts: list[str] = []
    for raw_chunk in text.split(";"):
        chunk = raw_chunk.strip()
        if not chunk:
            continue
        if os.name != "nt" and os.pathsep == ":" and ":" in chunk:
            for raw_sub in chunk.split(":"):
                sub = raw_sub.strip()
                if sub:
                    parts.append(sub)
        else:
            parts.append(chunk)
    return parts


def _caller_lane_roots(caller: dict[str, Any] | None, *, for_write: bool = False) -> list[Path]:
    """Return validated resolved `<lane_dir>/inbox` (read-only) and `<lane_dir>/artifacts` roots."""
    if not isinstance(caller, dict):
        return []
    raw_lane = caller.get("lane_dir")
    if not isinstance(raw_lane, str):
        return []
    lane_s = raw_lane.strip()
    if not lane_s:
        return []
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in {"\r", "\n"} for ch in lane_s):
        return []
    slash_norm = lane_s.replace("/", "\\")
    if slash_norm.startswith(("\\\\?\\", "\\\\.\\")) or lane_s.startswith(("\\\\", "//")):
        return []
    if ".." in [p for p in re.split(r"[\\/]+", lane_s) if p]:
        return []
    if os.name == "nt" and re.match(r"^[A-Za-z]:[\\/]", lane_s):
        norm = ntpath.normpath(slash_norm)
        _, tail = ntpath.splitdrive(norm)
        if not tail.strip("\\"):
            return []
        lane_path = Path(norm)
    elif lane_s.startswith("/"):
        if os.name == "nt":
            return []
        norm = os.path.normpath(lane_s)
        if norm == "/":
            return []
        lane_path = Path(norm)
    else:
        return []
    if not lane_path.is_absolute() or lane_path.parent == lane_path:
        return []
    if _shared_is_reparse_or_symlink(lane_path, lstat_fn=os.lstat):
        return []
    sub_names = ("artifacts", "exports", "tmp") if for_write else ("inbox", "artifacts", "exports", "tmp")
    roots: list[Path] = []
    for sub_name in sub_names:
        sub = lane_path / sub_name
        if _shared_is_reparse_or_symlink(sub, lstat_fn=os.lstat):
            continue
        try:
            resolved = Path(os.path.realpath(str(sub)))
        except OSError:
            continue
        if not any(_same_path(resolved, existing) for existing in roots):
            roots.append(resolved)
    return roots


def _get_allowed_roots(
    caller: dict[str, Any] | None = None,
    *,
    for_write: bool = False,
) -> tuple[bool, list[Path], str, str]:
    """Return ``(enforced, resolved_roots, err_code, err_msg)`` for PULSAR_DOC_ALLOWED_DIRS / caller lane roots.

    Fail-closed policy (aligned with ``image_ops.py`` / ``eda_audit.py``):
      - When PULSAR_DOC_ALLOWED_DIRS is present in ``os.environ`` but empty/whitespace,
        fails closed with ``CONFIG_ERROR`` even if ``caller.lane_dir`` is provided.
      - When ``caller.lane_dir`` is non-empty (isolated non-owner DM/group lane),
        ONLY validated ``<caller.lane_dir>/inbox`` (read-only) and ``<caller.lane_dir>/artifacts``
        (read-write) are allowed; static ``PULSAR_DOC_ALLOWED_DIRS`` entries (such as
        ``robot-inbox`` or parent ``lanes``) are strictly ignored for non-owner isolation.
      - Only when ``caller.lane_dir`` is empty (Owner / local CLI) does
        ``PULSAR_DOC_ALLOWED_DIRS`` (or ``PULSAR_DOC_ALLOW_UNRESTRICTED=1``) apply.
    """
    env_present = "PULSAR_DOC_ALLOWED_DIRS" in os.environ
    raw = os.environ.get("PULSAR_DOC_ALLOWED_DIRS", "")
    entries: list[str] = []
    if env_present:
        if not raw.strip():
            return (
                True,
                [],
                "CONFIG_ERROR",
                "PULSAR_DOC_ALLOWED_DIRS is set but empty; refusing to disable path allowlist",
            )
        entries = _split_allowed_dirs_env(raw)
        if not entries:
            return (
                True,
                [],
                "CONFIG_ERROR",
                "PULSAR_DOC_ALLOWED_DIRS is set but contains no valid directories",
            )
    has_caller_lane = (
        isinstance(caller, dict)
        and isinstance(caller.get("lane_dir"), str)
        and bool(caller["lane_dir"].strip())
    )
    if has_caller_lane:
        lane_roots = _caller_lane_roots(caller, for_write=for_write)
        if not lane_roots:
            return (
                True,
                [],
                "PATH_NOT_ALLOWED",
                "invalid or unsafe caller lane_dir",
            )
        return True, lane_roots, "", ""
    if isinstance(caller, dict) and bool(caller):
        from adapters._tool_compat import is_owner_caller as _is_owner

        if not _is_owner(caller):
            return (
                True,
                [],
                "MISSING_LANE_DIR",
                "非 owner 调用缺少合法 lane_dir，拒绝回退至 PULSAR_DOC_ALLOWED_DIRS。",
            )
    if not env_present:
        if str(os.environ.get("PULSAR_DOC_ALLOW_UNRESTRICTED") or "").strip() == "1":
            return False, [], "", ""
        return (
            True,
            [],
            "CONFIG_ERROR",
            "no allowed directories configured (fail-closed): set PULSAR_DOC_ALLOWED_DIRS "
            "or PULSAR_DOC_ALLOW_UNRESTRICTED=1 for local CLI use",
        )
    roots: list[Path] = []
    for entry in entries:
        p = Path(entry).expanduser()
        try:
            resolved = Path(os.path.realpath(str(p)))
        except OSError as exc:
            return True, [], "CONFIG_ERROR", f"invalid allowed directory {entry!r}: {exc}"
        if not any(_same_path(resolved, existing) for existing in roots):
            roots.append(resolved)
    return True, roots, "", ""


def _is_within_root(candidate: Path, root: Path) -> bool:
    c_norm = Path(os.path.normcase(os.path.normpath(str(candidate))))
    r_norm = Path(os.path.normcase(os.path.normpath(str(root))))
    try:
        c_norm.relative_to(r_norm)
        return True
    except ValueError:
        return False


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(
        os.path.normpath(str(b))
    )


def _validate_path(
    raw_path: Any,
    *,
    role: str,
    must_exist: bool = False,
    caller: dict[str, Any] | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Validate and resolve *raw_path* enforcing PULSAR_DOC_ALLOWED_DIRS / caller lane roots fail-closed."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, {"ok": False, "code": "INVALID_ARG", "error": f"{role} must be a non-empty string"}
    if "\x00" in raw_path:
        return None, {"ok": False, "code": "INVALID_ARG", "error": f"{role} contains invalid NUL byte"}

    raw_s = raw_path.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in {"\r", "\n"} for ch in raw_s):
        return None, {"ok": False, "code": "INVALID_ARG", "error": f"{role} contains control characters"}
    slash_raw = raw_s.replace("/", "\\")
    if slash_raw.startswith(("\\\\?\\", "\\\\.\\")) or raw_s.startswith(("\\\\", "//")):
        return None, {"ok": False, "code": "PATH_NOT_ALLOWED", "error": f"{role} extended/UNC path is not allowed"}
    if ".." in [p for p in re.split(r"[\\/]+", raw_s) if p]:
        return None, {"ok": False, "code": "PATH_NOT_ALLOWED", "error": f"{role} must not contain '..'"}

    expanded = Path(raw_s).expanduser()
    abs_path = Path(os.path.abspath(str(expanded)))
    try:
        real_path = Path(os.path.realpath(str(abs_path)))
    except OSError as exc:
        return None, {"ok": False, "code": "INVALID_PATH", "error": f"cannot resolve {role}: {exc}"}

    enforced, roots, root_code, root_err = _get_allowed_roots(
        caller=caller, for_write=(role == "output_path")
    )
    if enforced:
        if root_err or not roots:
            return None, {
                "ok": False,
                "code": root_code or "PATH_NOT_ALLOWED",
                "error": root_err or "no allowed directories configured",
            }
        matched_root: Path | None = None
        for root in roots:
            if _is_within_root(real_path, root):
                matched_root = root
                break
        if matched_root is None:
            return None, {
                "ok": False,
                "code": "PATH_NOT_ALLOWED",
                "error": f"{role} resolves outside PULSAR_DOC_ALLOWED_DIRS: {raw_path}",
            }

        # Walk from abs_path up to its anchor; reject any symlink/junction inside an allowed root
        # (ancestors above the root, e.g. macOS /tmp -> /private/tmp, are ignored).
        cur = abs_path
        while True:
            cur_real = Path(os.path.realpath(str(cur)))
            if not _is_within_root(cur_real, matched_root) or _same_path(cur_real, matched_root):
                if _shared_is_reparse_or_symlink(cur, lstat_fn=os.lstat) and not _same_path(
                    cur_real, matched_root
                ):
                    return None, {
                        "ok": False,
                        "code": "PATH_NOT_ALLOWED",
                        "error": f"{role} traverses symlink/reparse point escaping allowed root: {cur}",
                    }
                break
            if _shared_is_reparse_or_symlink(cur, lstat_fn=os.lstat):
                return None, {
                    "ok": False,
                    "code": "PATH_NOT_ALLOWED",
                    "error": f"{role} contains symlink/reparse point inside allowed root: {cur}",
                }
            if cur.parent == cur:
                break
            cur = cur.parent

    if must_exist:
        if not real_path.exists():
            return None, {
                "ok": False,
                "code": "FILE_NOT_FOUND",
                "error": f"{role} does not exist: {raw_path}",
            }
        if not real_path.is_file():
            return None, {
                "ok": False,
                "code": "INVALID_ARG",
                "error": f"{role} is not a regular file: {raw_path}",
            }
    else:
        if _shared_is_reparse_or_symlink(abs_path, lstat_fn=os.lstat):
            return None, {
                "ok": False,
                "code": "UNSAFE_PATH",
                "error": f"{role} cannot target a symlink or reparse point: {raw_path}",
            }
        if real_path.exists() and real_path.is_dir():
            return None, {
                "ok": False,
                "code": "INVALID_ARG",
                "error": f"{role} points to an existing directory: {raw_path}",
            }

    return real_path, None


def _check_overwrite(
    input_path: Path,
    output_path: Path,
    *,
    overwrite: bool,
) -> dict[str, Any] | None:
    if _same_path(input_path, output_path) and not overwrite:
        return {
            "ok": False,
            "code": "OVERWRITE_DENIED",
            "error": (
                f"output_path matches input_path ({output_path}); "
                "pass overwrite=true explicitly to overwrite the source document"
            ),
        }
    if output_path.exists() and not overwrite:
        return {
            "ok": False,
            "code": "OVERWRITE_DENIED",
            "error": (
                f"output_path already exists ({output_path}); "
                "pass overwrite=true explicitly to overwrite it"
            ),
        }
    return None


def _atomic_install_file(src_path: Path, output_path: Path) -> None:
    """Copy *src_path* to a temp file beside *output_path* and atomically replace."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.parent / f".doc_tr_tmp_{os.getpid()}_{secrets.token_hex(6)}{output_path.suffix}"
    try:
        shutil.copyfile(src_path, tmp_path)
        replace_file_atomic(tmp_path, output_path)
    finally:
        try:
            if tmp_path.exists() or tmp_path.is_symlink():
                tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _natural_sort_key(text: str) -> list[Any]:
    return [int(part) if part.isdigit() else part.lower() for part in _NATURAL_NUM_RE.split(text)]


def _require_bool_arg(args: dict[str, Any], key: str, default: bool = False) -> tuple[bool, dict[str, Any] | None]:
    if key not in args or args[key] is None:
        return default, None
    val = args[key]
    if not isinstance(val, bool):
        return default, {"ok": False, "code": "INVALID_ARG", "error": f"{key} must be a boolean"}
    return val, None


def _require_timeout_arg(
    args: dict[str, Any],
    *,
    default: int,
    min_val: int = 10,
    max_val: int = 1800,
) -> tuple[int, dict[str, Any] | None]:
    if "timeout_sec" not in args or args["timeout_sec"] is None:
        return default, None
    raw = args["timeout_sec"]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return default, {"ok": False, "code": "INVALID_ARG", "error": "timeout_sec must be a number"}
    fval = float(raw)
    if not math.isfinite(fval):
        return default, {"ok": False, "code": "INVALID_ARG", "error": "timeout_sec must be a finite number"}
    val = int(fval)
    if val < min_val or val > max_val:
        return default, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": f"timeout_sec must be between {min_val} and {max_val}",
        }
    return val, None


def _parse_font_scale(args: dict[str, Any]) -> tuple[float | None, dict[str, Any] | None]:
    if "font_scale" not in args or args["font_scale"] is None:
        return None, None
    raw = args["font_scale"]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, {"ok": False, "code": "INVALID_ARG", "error": "font_scale must be a number"}
    val = float(raw)
    if not math.isfinite(val):
        return None, {"ok": False, "code": "INVALID_ARG", "error": "font_scale must be a finite number"}
    if val < 0.3 or val > 2.0:
        return None, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": "font_scale must be between 0.3 and 2.0",
        }
    return val, None


def _validate_ooxml_lang(raw: Any, *, field: str, required: bool, default: str = "") -> tuple[str, dict[str, Any] | None]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if required:
            return "", {"ok": False, "code": "INVALID_ARG", "error": f"{field} is required"}
        return default, None
    if not isinstance(raw, str):
        return "", {"ok": False, "code": "INVALID_ARG", "error": f"{field} must be a string"}
    val = raw.strip()
    if len(val) > 64 or val.startswith("-") or _CTRL_CHARS_RE.search(val):
        return "", {
            "ok": False,
            "code": "INVALID_ARG",
            "error": f"{field} must be <= 64 chars without leading '-' or control characters",
        }
    return val, None


def _validate_pdf_lang(raw: Any, *, field: str, allow_auto: bool) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(raw, str) or not raw.strip():
        return "", {"ok": False, "code": "INVALID_ARG", "error": f"{field} must be a valid language code"}
    val = raw.strip()
    if not _PDF_LANG_RE.match(val):
        return "", {
            "ok": False,
            "code": "INVALID_ARG",
            "error": (
                f"{field} ({val!r}) must match BCP-47 language code format "
                "(e.g. 'en', 'zh', 'zh-CN', 'th') or 'auto'"
            ),
        }
    if not allow_auto and val.lower() == "auto":
        return "", {"ok": False, "code": "INVALID_ARG", "error": f"{field} cannot be 'auto'"}
    return val, None


def _validate_base_url(base_url: str) -> str:
    """Validate translation API base URL; returns empty string if valid, else error message."""
    try:
        parsed = urllib.parse.urlparse(base_url)
    except ValueError as exc:
        return f"invalid PULSAR_TRANSLATE_BASE_URL: {exc}"
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return (
            "PULSAR_TRANSLATE_BASE_URL must use http:// or https:// with a valid hostname"
        )
    return ""


# ---------------------------------------------------------------------------
# HTTP helper with redirect blocking and bounded response reads
# ---------------------------------------------------------------------------


class _NoRedirectHandler(NoRedirectHandler):
    """Block 30x redirects so Authorization: Bearer tokens are never forwarded off-origin."""

    def __init__(self) -> None:
        super().__init__(
            error_factory=lambda req, fp, code, _msg, headers, _newurl: urllib.error.HTTPError(
                req.full_url,
                code,
                f"HTTP redirect ({code}) blocked for translation API request",
                headers,
                fp,
            )
        )


def _http_open(req: urllib.request.Request, *, timeout: int) -> Any:
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(req, timeout=timeout)


# ---------------------------------------------------------------------------
# External binary resolution & PDF page counting
# ---------------------------------------------------------------------------


def _resolve_soffice_bin() -> tuple[str | None, str]:
    """Resolve LibreOffice `soffice` executable path."""
    env_bin = os.environ.get("PULSAR_SOFFICE_BIN", "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file():
            return str(p), ""
        found = shutil.which(env_bin)
        if found:
            return found, ""
        return None, f"PULSAR_SOFFICE_BIN points to missing executable: {env_bin}"

    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found, ""

    for cand in _COMMON_SOFFICE_PATHS:
        if Path(cand).is_file():
            return cand, ""

    return (
        None,
        "LibreOffice (soffice) was not found. Install LibreOffice or set PULSAR_SOFFICE_BIN "
        "to the soffice executable path in your service environment.",
    )


def _resolve_pdf_translator_bin() -> tuple[str | None, str, str]:
    """Return ``(binary_path, backend_name, error_message)`` for babeldoc/pdf2zh."""
    env_bin = os.environ.get("PULSAR_BABELDOC_BIN", "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        resolved = str(p) if p.is_file() else shutil.which(env_bin)
        if not resolved:
            return None, "", f"PULSAR_BABELDOC_BIN points to missing executable: {env_bin}"
        stem = Path(resolved).stem.lower()
        backend = "pdf2zh" if "pdf2zh" in stem else "babeldoc"
        return resolved, backend, ""

    for name in ("babeldoc", "pdf2zh"):
        found = shutil.which(name)
        if found:
            return found, name, ""

    return (
        None,
        "",
        "Neither 'babeldoc' nor 'pdf2zh' CLI was found on PATH. "
        "Install with `uv tool install babeldoc` (or `pip install babeldoc` / `pip install pdf2zh`), "
        "or set PULSAR_BABELDOC_BIN to the executable path.",
    )


def _resolve_translate_api_config() -> tuple[str, str, str]:
    api_key = (
        os.environ.get("PULSAR_TRANSLATE_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
    )
    base_url = (
        os.environ.get("PULSAR_TRANSLATE_BASE_URL", "").strip()
        or os.environ.get("OPENAI_BASE_URL", "").strip()
        or "https://api.openai.com/v1"
    )
    model = os.environ.get("PULSAR_TRANSLATE_MODEL", "").strip() or "gpt-4o-mini"
    return api_key, base_url, model


def _iter_balanced_pdf_dicts(buf: bytes) -> list[tuple[bytes, bytes]]:
    """Return ``(full_dict_bytes, top_level_only_bytes)`` for every balanced `<< ... >>` dict.

    Handles nested dictionaries (e.g. `/Resources << ... >>` inside `/Type /Pages << ... >>`)
    and strips nested sub-dict interiors in `top_level_only_bytes` so `/Count` is attributed
    accurately to its owning dictionary.
    """
    results: list[tuple[bytes, bytes]] = []
    # Stack entries: (start_index, list_of_top_level_byte_slices)
    stack: list[tuple[int, list[bytes], int]] = []
    i = 0
    n = len(buf)
    while i < n - 1:
        two = buf[i : i + 2]
        if two == b"<<":
            if stack:
                # Flush parent's slice up to nested `<<`
                p_start, p_slices, p_cursor = stack[-1]
                p_slices.append(buf[p_cursor:i])
                stack[-1] = (p_start, p_slices, i)
            stack.append((i, [], i + 2))
            i += 2
            continue
        if two == b">>":
            if stack:
                d_start, d_slices, d_cursor = stack.pop()
                d_slices.append(buf[d_cursor:i])
                full_dict = buf[d_start : i + 2]
                top_only = b" ".join(d_slices)
                results.append((full_dict, top_only))
                if stack:
                    # Resume parent cursor after this closed nested dict
                    p_start, p_slices, _ = stack[-1]
                    stack[-1] = (p_start, p_slices, i + 2)
            i += 2
            continue
        i += 1
    return results


def _decompress_pdf_objstms(raw: bytes) -> list[bytes]:
    """Bounded zlib decompression of PDF 1.5+ `/ObjStm` streams."""
    out: list[bytes] = []
    remaining = MAX_OBJSTM_DECOMPRESSED_BYTES
    for m in _PDF_STREAM_RE.finditer(raw):
        if remaining <= 0:
            break
        # Inspect preceding ~512 bytes for `/Type /ObjStm`
        header_window = raw[max(0, m.start() - 512) : m.start()]
        if not _PDF_TYPE_OBJSTM_RE.search(header_window):
            continue
        compressed = m.group(1)
        if not compressed:
            continue
        try:
            dobj = zlib.decompressobj()
            decompressed = dobj.decompress(compressed, max_length=remaining + 1)
            if len(decompressed) > remaining:
                # Hit cap — stop scanning ObjStm safely
                out.append(decompressed[:remaining])
                remaining = 0
                break
            remaining -= len(decompressed)
            out.append(decompressed)
        except zlib.error:
            continue
    return out


def _count_pdf_pages(pdf_path: Path) -> int | None:
    """Count pages in a PDF using pypdf/fitz if available, else bounded pure-Python parser."""
    try:
        with contextlib.redirect_stdout(sys.stderr):
            import pypdf  # type: ignore[import-not-found]  # ty: ignore[import-not-found]

            reader = pypdf.PdfReader(str(pdf_path))
            if len(reader.pages) > 0:
                return len(reader.pages)
    except Exception as exc:
        _logger.debug("pypdf page count unavailable for %s: %s", pdf_path, exc)

    try:
        with contextlib.redirect_stdout(sys.stderr):
            import pymupdf  # type: ignore[import-not-found]  # ty: ignore[import-not-found]

            with pymupdf.open(str(pdf_path)) as doc:
                if len(doc) > 0:
                    return len(doc)
    except Exception as exc:
        _logger.debug("pymupdf page count unavailable for %s: %s", pdf_path, exc)

    try:
        with pdf_path.open("rb") as fh:
            raw = fh.read(MAX_PDF_SCAN_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_PDF_SCAN_BYTES:
        return None
    if b"%PDF-" not in raw[:1024]:
        return None

    corpora: list[bytes] = [raw]
    corpora.extend(_decompress_pdf_objstms(raw))

    counts: list[int] = []
    for buf in corpora:
        for _full, top_only in _iter_balanced_pdf_dicts(buf):
            if not _PDF_TYPE_PAGES_RE.search(top_only):
                continue
            cm = _PDF_COUNT_RE.search(top_only)
            if cm:
                try:
                    cnt = int(cm.group(1))
                    if cnt > 0:
                        counts.append(cnt)
                except ValueError:
                    pass
    if counts:
        return max(counts)

    single_pages = sum(len(_PDF_SINGLE_PAGE_RE.findall(buf)) for buf in corpora)
    return single_pages if single_pages > 0 else None


def _kill_process_tree(pid: int) -> None:
    """Terminate *pid* and its entire descendant process tree."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _run_soffice_convert(
    soffice_bin: str,
    input_path: Path,
    target_format: str,
    staging_dir: Path,
    *,
    timeout_sec: int,
) -> tuple[Path | None, str]:
    """Run headless LibreOffice with an isolated per-invocation UserInstallation profile."""
    with tempfile.TemporaryDirectory(prefix="pulsar_lo_profile_") as profile_dir:
        profile_uri = Path(profile_dir).resolve().as_uri()
        cmd = [
            soffice_bin,
            "--headless",
            "--nologo",
            "--nodefault",
            "--nofirststartwizard",
            f"-env:UserInstallation={profile_uri}",
            "--convert-to",
            target_format,
            "--outdir",
            str(staging_dir),
            str(input_path),
        ]
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            return None, f"failed to execute LibreOffice ({soffice_bin}): {exc}"
        try:
            stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc.pid)
            try:
                proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            return None, f"LibreOffice conversion timed out after {timeout_sec}s"

        stderr_txt = (
            stderr_bytes.decode("utf-8", errors="replace")
            if isinstance(stderr_bytes, (bytes, bytearray))
            else str(stderr_bytes or "")
        ).strip()
        stdout_txt = (
            stdout_bytes.decode("utf-8", errors="replace")
            if isinstance(stdout_bytes, (bytes, bytearray))
            else str(stdout_bytes or "")
        ).strip()
        if proc.returncode != 0:
            err_detail = stderr_txt or stdout_txt or f"exit code {proc.returncode}"
            return None, f"LibreOffice conversion failed (rc={proc.returncode}): {err_detail[:400]}"

    expected = staging_dir / f"{input_path.stem}.{target_format}"
    if expected.is_file() and expected.stat().st_size > 0:
        return expected, ""

    candidates = [
        p
        for p in sorted(staging_dir.iterdir())
        if p.is_file() and p.suffix.lower() == f".{target_format}" and p.stat().st_size > 0
    ]
    if candidates:
        return candidates[0], ""
    diag = (stderr_txt or stdout_txt)[:300]
    suffix = f" ({diag})" if diag else ""
    return None, f"LibreOffice exited 0 but produced no non-empty .{target_format} file{suffix}"


# ---------------------------------------------------------------------------
# Tool 1: doc_normalize
# ---------------------------------------------------------------------------


def doc_normalize(
    arguments: dict[str, Any],
    caller: dict[str, Any] | None = None,
) -> dict[str, Any]:
    input_real, err = _validate_path(
        arguments.get("input_path"), role="input_path", must_exist=True, caller=caller
    )
    if err or input_real is None:
        return err or {"ok": False, "code": "INVALID_ARG", "error": "invalid input_path"}

    source_ext = input_real.suffix.lower()
    if source_ext not in _ALLOWED_NORMALIZE_INPUT_EXTS:
        return {
            "ok": False,
            "code": "UNSUPPORTED_FORMAT",
            "error": (
                f"unsupported input extension {source_ext!r}; doc_normalize only accepts "
                f"Office/document formats: {', '.join(sorted(_ALLOWED_NORMALIZE_INPUT_EXTS))}"
            ),
        }

    raw_target = str(arguments.get("target_format") or "").strip().lower().lstrip(".")
    if not raw_target:
        raw_target = _LEGACY_TO_MODERN.get(source_ext, "")
        if not raw_target:
            return {
                "ok": False,
                "code": "INVALID_ARG",
                "error": (
                    f"cannot infer target_format from extension {source_ext!r}; "
                    "specify target_format (docx, xlsx, pptx, or pdf)"
                ),
            }
    if raw_target not in _ALLOWED_NORMALIZE_TARGETS:
        return {
            "ok": False,
            "code": "INVALID_ARG",
            "error": f"unsupported target_format {raw_target!r}; expected one of: docx, xlsx, pptx, pdf",
        }

    overwrite, err_ow = _require_bool_arg(arguments, "overwrite", default=False)
    if err_ow:
        return err_ow
    timeout_sec, err_to = _require_timeout_arg(
        arguments, default=DEFAULT_NORMALIZE_TIMEOUT_SEC, min_val=10, max_val=600
    )
    if err_to:
        return err_to

    has_output_path = "output_path" in arguments and arguments["output_path"] is not None
    has_output_dir = "output_dir" in arguments and arguments["output_dir"] is not None

    if has_output_path:
        output_real, err_out = _validate_path(
            arguments["output_path"], role="output_path", must_exist=False, caller=caller
        )
        if err_out or output_real is None:
            return err_out or {"ok": False, "code": "INVALID_ARG", "error": "invalid output_path"}
    elif has_output_dir:
        raw_dir = arguments["output_dir"]
        if not isinstance(raw_dir, str) or not raw_dir.strip() or "\x00" in raw_dir:
            return {"ok": False, "code": "INVALID_ARG", "error": "output_dir must be a non-empty string"}
        derived = str(Path(raw_dir.strip()) / f"{input_real.stem}.{raw_target}")
        output_real, err_out = _validate_path(
            derived, role="output_path", must_exist=False, caller=caller
        )
        if err_out or output_real is None:
            return err_out or {"ok": False, "code": "INVALID_ARG", "error": "invalid output_dir"}
    else:
        lane_write_roots = _caller_lane_roots(caller, for_write=True)
        lane_read_roots = _caller_lane_roots(caller, for_write=False)
        in_lane_inbox = any(
            lr.name.lower() == "inbox" and _is_within_root(input_real, lr) for lr in lane_read_roots
        )
        out_dir = lane_write_roots[0] if (in_lane_inbox and lane_write_roots) else input_real.parent
        derived = str(out_dir / f"{input_real.stem}.{raw_target}")
        output_real, err_out = _validate_path(
            derived, role="output_path", must_exist=False, caller=caller
        )
        if err_out or output_real is None:
            return err_out or {"ok": False, "code": "INVALID_ARG", "error": "invalid derived output_path"}

    err_ov = _check_overwrite(input_real, output_real, overwrite=overwrite)
    if err_ov:
        return err_ov

    soffice_bin, bin_err = _resolve_soffice_bin()
    if not soffice_bin:
        return {"ok": False, "code": "DEPENDENCY_MISSING", "error": bin_err}

    with tempfile.TemporaryDirectory(prefix="pulsar_lo_stage_") as stage_str:
        stage_dir = Path(stage_str)
        converted_path, conv_err = _run_soffice_convert(
            soffice_bin,
            input_real,
            raw_target,
            stage_dir,
            timeout_sec=timeout_sec,
        )
        if conv_err or converted_path is None:
            return {"ok": False, "code": "CONVERSION_FAILED", "error": conv_err}
        _atomic_install_file(converted_path, output_real)

    size_bytes = output_real.stat().st_size
    if size_bytes <= 0:
        return {
            "ok": False,
            "code": "CONVERSION_FAILED",
            "error": f"converted file is empty: {output_real}",
        }

    result: dict[str, Any] = {
        "ok": True,
        "output_path": str(output_real),
        "size_bytes": size_bytes,
        "source_ext": source_ext,
        "target_format": raw_target,
    }
    if raw_target == "pdf":
        page_count = _count_pdf_pages(output_real)
        if page_count is not None:
            result["page_count"] = page_count
    return result


# ---------------------------------------------------------------------------
# Bounded OOXML Zip Validation & Streaming Helpers
# ---------------------------------------------------------------------------


def _validate_zip_member_name(name: str) -> str:
    if not name or "\x00" in name:
        return f"invalid zip member name: {name!r}"
    if name.startswith(("/", "\\")) or _WIN_DRIVE_PREFIX_RE.match(name):
        return f"unsafe absolute/drive zip member path: {name!r}"
    norm = name.replace("\\", "/")
    parts = norm.split("/")
    if any(p == ".." for p in parts):
        return f"zip member path traversal rejected: {name!r}"
    return ""


def _validate_zip_archive(
    zf: zipfile.ZipFile,
) -> tuple[dict[str, zipfile.ZipInfo] | None, dict[str, Any] | None]:
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        return None, {
            "ok": False,
            "code": "ARCHIVE_TOO_LARGE",
            "error": f"OOXML archive contains {len(infos)} entries (max {MAX_ZIP_ENTRIES})",
        }
    info_map: dict[str, zipfile.ZipInfo] = {}
    total_declared = 0
    for info in infos:
        name = info.filename
        bad_err = _validate_zip_member_name(name)
        if bad_err:
            return None, {"ok": False, "code": "INVALID_ARCHIVE", "error": bad_err}
        if name in info_map:
            return None, {
                "ok": False,
                "code": "INVALID_ARCHIVE",
                "error": f"duplicate zip member entry rejected: {name!r}",
            }
        info_map[name] = info
        total_declared += max(0, info.file_size)
        if total_declared > MAX_TOTAL_UNCOMPRESSED_BYTES:
            return None, {
                "ok": False,
                "code": "ARCHIVE_TOO_LARGE",
                "error": (
                    f"OOXML archive uncompressed size exceeds limit "
                    f"({MAX_TOTAL_UNCOMPRESSED_BYTES} bytes)"
                ),
            }
    return info_map, None


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_bytes: int,
    total_budget: list[int],
) -> bytes:
    """Stream-read a ZipInfo member enforcing actual decompressed byte caps."""
    chunks: list[bytes] = []
    member_bytes = 0
    with zf.open(info, "r") as fh:
        while True:
            chunk = fh.read(_ZIP_COPY_CHUNK_BYTES)
            if not chunk:
                break
            member_bytes += len(chunk)
            if member_bytes > max_bytes:
                raise _ArchiveLimitError(
                    f"zip member {info.filename!r} exceeds maximum allowed size ({max_bytes} bytes)"
                )
            total_budget[0] -= len(chunk)
            if total_budget[0] < 0:
                raise _ArchiveLimitError(
                    f"total uncompressed archive bytes exceed limit ({MAX_TOTAL_UNCOMPRESSED_BYTES} bytes)"
                )
            chunks.append(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# OOXML XML serialization with full namespace preservation (thread-safe)
# ---------------------------------------------------------------------------


def _detect_xml_encoding(xml_bytes: bytes) -> str:
    if xml_bytes.startswith(b"\xff\xfe\x00\x00"):
        return "utf-32-le"
    if xml_bytes.startswith(b"\x00\x00\xfe\xff"):
        return "utf-32-be"
    if xml_bytes.startswith(b"\xff\xfe"):
        return "utf-16-le"
    if xml_bytes.startswith(b"\xfe\xff"):
        return "utf-16-be"
    if xml_bytes.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if xml_bytes.startswith(b"\x00\x00\x00<"):
        return "utf-32-be"
    if xml_bytes.startswith(b"<\x00\x00\x00"):
        return "utf-32-le"
    if xml_bytes.startswith(b"\x00<"):
        return "utf-16-be"
    if xml_bytes.startswith(b"<\x00"):
        return "utf-16-le"
    return "utf-8"


def _reject_unsafe_xml_declarations(xml_bytes: bytes) -> None:
    """Reject XML DOCTYPE/ENTITY declarations across UTF-8/16/32 and BOM variants."""
    encoding = _detect_xml_encoding(xml_bytes)
    text = xml_bytes.decode(encoding, errors="ignore")
    if _UNSAFE_XML_DECL_RE.search(text) or _UNSAFE_XML_DECL_BYTES_RE.search(
        xml_bytes.replace(b"\x00", b"")
    ):
        raise ET.ParseError("XML DOCTYPE/ENTITY declarations are forbidden")


def _parse_xml_with_ns(
    xml_bytes: bytes,
) -> tuple[ET.Element, list[tuple[str, str]], list[tuple[str, str]]]:
    """Parse XML bytes and capture root vs nested namespace prefix declarations."""
    _reject_unsafe_xml_declarations(xml_bytes)
    root_ns_pairs: list[tuple[str, str]] = []
    nested_ns_pairs: list[tuple[str, str]] = []
    seen_root: set[tuple[str, str]] = set()
    seen_nested: set[tuple[str, str]] = set()
    root: ET.Element | None = None

    for event, elem in ET.iterparse(  # Guarded by _reject_unsafe_xml_declarations() above
        io.BytesIO(xml_bytes), events=("start", "start-ns")
    ):
        if event == "start-ns":
            prefix, uri = elem
            pair = (str(prefix or ""), str(uri or ""))
            if root is None:
                if pair not in seen_root:
                    seen_root.add(pair)
                    root_ns_pairs.append(pair)
            else:
                if pair not in seen_nested:
                    seen_nested.add(pair)
                    nested_ns_pairs.append(pair)
        elif event == "start" and root is None:
            root = elem

    if root is None:
        root = ET.fromstring(xml_bytes)  # Guarded by _reject_unsafe_xml_declarations() above
    return root, root_ns_pairs, nested_ns_pairs


def _serialize_xml_with_ns(
    root: ET.Element,
    root_ns_pairs: list[tuple[str, str]],
    nested_ns_pairs: list[tuple[str, str]] | None = None,
) -> bytes:
    """Serialize *root* preserving root-level OOXML namespace prefixes without nested eviction."""
    ns_map: dict[str, str] = ET._namespace_map  # ty: ignore[missing-attribute]
    with _ET_NS_LOCK:
        saved_map = dict(ns_map)
        try:
            # First bind root-level declarations (first-seen wins for prefix & uri).
            bound_prefixes: set[str] = set()
            bound_uris: set[str] = set()
            for prefix, uri in root_ns_pairs:
                if not uri or uri == XML_NS or uri in bound_uris or prefix in bound_prefixes:
                    continue
                try:
                    ET.register_namespace(prefix, uri)
                    bound_prefixes.add(prefix)
                    bound_uris.add(uri)
                except ValueError:
                    pass
            # Bind non-default nested prefixes only if neither prefix nor uri conflicts with root.
            for prefix, uri in (nested_ns_pairs or ()):
                if not prefix or not uri or uri == XML_NS or uri in bound_uris or prefix in bound_prefixes:
                    continue
                try:
                    ET.register_namespace(prefix, uri)
                    bound_prefixes.add(prefix)
                    bound_uris.add(uri)
                except ValueError:
                    pass
            out_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        finally:
            ns_map.clear()
            ns_map.update(saved_map)

    # Re-inject unused root-level prefixed xmlns declarations (e.g. mc:Ignorable="w14 w15")
    # deduplicated per prefix.
    m = _ROOT_OPEN_TAG_RE.match(out_bytes)
    if m:
        decl, tag_open, attrs_bytes, tag_close = m.groups()
        decl = decl or b""
        extra_attrs: list[bytes] = []
        injected_prefixes: set[str] = set()
        for prefix, uri in root_ns_pairs:
            if not prefix or not uri or uri == XML_NS or prefix in injected_prefixes:
                continue
            pattern = rb"\sxmlns:" + re.escape(prefix.encode("utf-8")) + rb"\s*="
            if re.search(pattern, attrs_bytes):
                injected_prefixes.add(prefix)
                continue
            escaped_uri = _xml_escape(uri, {'"': "&quot;"})
            extra_attrs.append(f' xmlns:{prefix}="{escaped_uri}"'.encode())
            injected_prefixes.add(prefix)
        if extra_attrs:
            out_bytes = decl + tag_open + attrs_bytes + b"".join(extra_attrs) + tag_close + out_bytes[m.end() :]
    return out_bytes


# ---------------------------------------------------------------------------
# OOXML format handlers: DOCX, XLSX, PPTX
# ---------------------------------------------------------------------------


def _docx_target_parts(names: list[str]) -> list[str]:
    parts: list[str] = []
    if "word/document.xml" in names:
        parts.append("word/document.xml")
    headers = sorted(
        (n for n in names if re.fullmatch(r"word/header\d*\.xml", n)),
        key=_natural_sort_key,
    )
    footers = sorted(
        (n for n in names if re.fullmatch(r"word/footer\d*\.xml", n)),
        key=_natural_sort_key,
    )
    parts.extend(headers)
    parts.extend(footers)
    for extra in ("word/footnotes.xml", "word/endnotes.xml"):
        if extra in names:
            parts.append(extra)
    return parts


def _docx_direct_t_elements(p_elem: ET.Element) -> list[ET.Element]:
    """Iteratively return `<w:t>` elements belonging directly to *p_elem*.

    Stops at nested `<w:p>`, `<w:txbxContent>`, `<w:drawing>`, `<w:pict>`, `<w:del>`.
    Uses an explicit stack so deeply nested XML never hits RecursionError.
    """
    out: list[ET.Element] = []
    stack: list[ET.Element] = list(reversed(list(p_elem)))
    while stack:
        node = stack.pop()
        tag = node.tag
        if tag == _W_T:
            out.append(node)
        elif tag in (_W_P, _W_TXBX_CONTENT, _W_DRAWING, _W_PICT, _W_DEL):
            continue
        else:
            children = list(node)
            if children:
                stack.extend(reversed(children))
    return out


def _docx_scale_fonts(root: ET.Element, font_scale: float) -> int:
    changed = 0
    val_attr = f"{{{W_NS}}}val"
    for tag in (_W_SZ, _W_SZCS):
        for elem in root.iter(tag):
            raw_val = elem.get(val_attr)
            if raw_val is None:
                continue
            try:
                old_hp = int(raw_val)
            except ValueError:
                continue
            new_hp = max(2, round(old_hp * font_scale))
            elem.set(val_attr, str(new_hp))
            changed += 1
    return changed


def _process_docx(
    zf: zipfile.ZipFile,
    info_map: dict[str, zipfile.ZipInfo],
    *,
    total_budget: list[int],
    translations: dict[str, str] | None = None,
    font_scale: float | None = None,
) -> tuple[list[_Segment], dict[str, bytes], int, int]:
    """Extract segments from .docx, and optionally return modified XML part bytes."""
    names = list(info_map.keys())
    parts = _docx_target_parts(names)
    segments: list[_Segment] = []
    modified_parts: dict[str, bytes] = {}
    seg_counter = 0
    applied_count = 0
    font_updates = 0

    for part in parts:
        raw_bytes = _read_zip_member_bounded(
            zf, info_map[part], max_bytes=MAX_XML_PART_BYTES, total_budget=total_budget
        )
        root, root_ns, nested_ns = _parse_xml_with_ns(raw_bytes)
        part_dirty = False
        p_idx = 0
        for p_elem in root.iter(_W_P):
            t_elems = _docx_direct_t_elements(p_elem)
            if not t_elems:
                p_idx += 1
                continue
            full_text = "".join(t.text or "" for t in t_elems)
            if not full_text.strip():
                p_idx += 1
                continue
            seg_counter += 1
            seg_id = f"seg_{seg_counter:04d}"
            loc = f"{part}#p{p_idx}"
            segments.append(_Segment(seg_id=seg_id, location=loc, text=full_text))
            if translations is not None and seg_id in translations:
                new_text = translations[seg_id]
                t_elems[0].text = new_text
                t_elems[0].set(XML_SPACE, "preserve")
                for extra_t in t_elems[1:]:
                    extra_t.text = ""
                applied_count += 1
                part_dirty = True
            p_idx += 1

        if font_scale is not None:
            scaled = _docx_scale_fonts(root, font_scale)
            if scaled > 0:
                font_updates += scaled
                part_dirty = True

        if part_dirty:
            modified_parts[part] = _serialize_xml_with_ns(root, root_ns, nested_ns)

    if font_scale is not None and "word/styles.xml" in info_map:
        styles_bytes = _read_zip_member_bounded(
            zf, info_map["word/styles.xml"], max_bytes=MAX_XML_PART_BYTES, total_budget=total_budget
        )
        styles_root, styles_root_ns, styles_nested_ns = _parse_xml_with_ns(styles_bytes)
        scaled_styles = _docx_scale_fonts(styles_root, font_scale)
        if scaled_styles > 0:
            font_updates += scaled_styles
            modified_parts["word/styles.xml"] = _serialize_xml_with_ns(
                styles_root, styles_root_ns, styles_nested_ns
            )

    return segments, modified_parts, applied_count, font_updates


def _xlsx_collect_text_nodes(container: ET.Element) -> list[ET.Element]:
    """Collect `<t>` elements under `<si>` or `<is>`, ignoring `<rPh>` phonetic runs."""
    out: list[ET.Element] = []
    for child in container:
        if child.tag == _S_T:
            out.append(child)
        elif child.tag == _S_R:
            for sub in child:
                if sub.tag == _S_T:
                    out.append(sub)
        elif child.tag == _S_RPH:
            continue
    return out


def _xlsx_sheet_parts(names: list[str]) -> list[str]:
    return sorted(
        (n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
        key=_natural_sort_key,
    )


def _xlsx_scale_fonts(root: ET.Element, font_scale: float) -> int:
    changed = 0
    for font_el in root.iter(_S_FONT):
        sz_el = font_el.find(_S_SZ)
        if sz_el is None:
            continue
        raw_val = sz_el.get("val")
        if raw_val is None:
            continue
        try:
            old_pt = float(raw_val)
        except ValueError:
            continue
        if not math.isfinite(old_pt):
            continue
        new_pt = max(4.0, round(old_pt * font_scale, 1))
        sz_el.set("val", f"{new_pt:g}")
        changed += 1
    return changed


def _xlsx_rewrite_text_nodes(
    container: ET.Element, t_elems: list[ET.Element], new_text: str
) -> None:
    t_elems[0].text = new_text
    t_elems[0].set(XML_SPACE, "preserve")
    for extra_t in t_elems[1:]:
        extra_t.text = ""
    for rph in list(container.findall(_S_RPH)):
        container.remove(rph)


def _xlsx_collect_sheet_refs(
    zf: zipfile.ZipFile,
    info_map: dict[str, zipfile.ZipInfo],
    sheet_parts: list[str],
    total_budget: list[int],
) -> tuple[
    list[tuple[str, str, ET.Element, list[tuple[str, str]], list[tuple[str, str]]]],
    dict[int, list[str]],
    set[int],
]:
    parsed_sheets: list[
        tuple[str, str, ET.Element, list[tuple[str, str]], list[tuple[str, str]]]
    ] = []
    sst_non_formula_refs: dict[int, list[str]] = {}
    sst_formula_refs: set[int] = set()

    for sheet_part in sheet_parts:
        sheet_label = Path(sheet_part).stem
        raw_sheet = _read_zip_member_bounded(
            zf, info_map[sheet_part], max_bytes=MAX_XML_PART_BYTES, total_budget=total_budget
        )
        s_root, s_root_ns, s_nested_ns = _parse_xml_with_ns(raw_sheet)
        parsed_sheets.append((sheet_part, sheet_label, s_root, s_root_ns, s_nested_ns))
        for cell in s_root.iter(_S_C):
            if cell.get("t", "") != "s":
                continue
            v_el = cell.find(_S_V)
            raw_idx = (v_el.text or "").strip() if v_el is not None else ""
            if not raw_idx.isdigit():
                continue
            idx = int(raw_idx)
            if cell.find(_S_F) is not None:
                sst_formula_refs.add(idx)
            else:
                cell_ref = cell.get("r", "")
                ref_str = f"{sheet_label}!{cell_ref}" if cell_ref else sheet_label
                sst_non_formula_refs.setdefault(idx, []).append(ref_str)

    return parsed_sheets, sst_non_formula_refs, sst_formula_refs


def _xlsx_process_shared_strings(
    ss_raw: bytes,
    sst_non_formula_refs: dict[int, list[str]],
    sst_formula_refs: set[int],
    *,
    translations: dict[str, str] | None,
    seg_counter: int,
) -> tuple[list[_Segment], bytes | None, int, int]:
    ss_root, ss_root_ns, ss_nested_ns = _parse_xml_with_ns(ss_raw)
    segments: list[_Segment] = []
    applied_count = 0
    ss_dirty = False
    for si_idx, si_el in enumerate(ss_root.findall(_S_SI)):
        if si_idx in sst_formula_refs and si_idx not in sst_non_formula_refs:
            continue
        t_elems = _xlsx_collect_text_nodes(si_el)
        if not t_elems:
            continue
        full_text = "".join(t.text or "" for t in t_elems)
        if not full_text.strip():
            continue
        seg_counter += 1
        seg_id = f"seg_{seg_counter:04d}"
        refs = sst_non_formula_refs.get(si_idx)
        loc = refs[0] if refs else f"xl/sharedStrings.xml#si{si_idx}"
        segments.append(_Segment(seg_id=seg_id, location=loc, text=full_text))
        if translations is not None and seg_id in translations:
            _xlsx_rewrite_text_nodes(si_el, t_elems, translations[seg_id])
            applied_count += 1
            ss_dirty = True
    mod_bytes = _serialize_xml_with_ns(ss_root, ss_root_ns, ss_nested_ns) if ss_dirty else None
    return segments, mod_bytes, seg_counter, applied_count


def _xlsx_process_inline_strings(
    parsed_sheets: list[tuple[str, str, ET.Element, list[tuple[str, str]], list[tuple[str, str]]]],
    *,
    translations: dict[str, str] | None,
    seg_counter: int,
) -> tuple[list[_Segment], dict[str, bytes], int, int]:
    segments: list[_Segment] = []
    modified_parts: dict[str, bytes] = {}
    applied_count = 0
    for sheet_part, sheet_label, s_root, s_root_ns, s_nested_ns in parsed_sheets:
        sheet_dirty = False
        for cell in s_root.iter(_S_C):
            if cell.find(_S_F) is not None or cell.get("t") != "inlineStr":
                continue
            is_el = cell.find(_S_IS)
            if is_el is None:
                continue
            t_elems = _xlsx_collect_text_nodes(is_el)
            if not t_elems:
                continue
            full_text = "".join(t.text or "" for t in t_elems)
            if not full_text.strip():
                continue
            seg_counter += 1
            seg_id = f"seg_{seg_counter:04d}"
            cell_ref = cell.get("r", "")
            loc = f"{sheet_label}!{cell_ref}" if cell_ref else f"{sheet_part}#inline{seg_counter}"
            segments.append(_Segment(seg_id=seg_id, location=loc, text=full_text))
            if translations is not None and seg_id in translations:
                _xlsx_rewrite_text_nodes(is_el, t_elems, translations[seg_id])
                applied_count += 1
                sheet_dirty = True
        if sheet_dirty:
            modified_parts[sheet_part] = _serialize_xml_with_ns(s_root, s_root_ns, s_nested_ns)
    return segments, modified_parts, seg_counter, applied_count


def _process_xlsx(
    zf: zipfile.ZipFile,
    info_map: dict[str, zipfile.ZipInfo],
    *,
    total_budget: list[int],
    translations: dict[str, str] | None = None,
    font_scale: float | None = None,
) -> tuple[list[_Segment], dict[str, bytes], int, int]:
    """Extract segments from .xlsx (sharedStrings + inlineStr, skipping formula/numeric cells)."""
    sheet_parts = _xlsx_sheet_parts(list(info_map.keys()))
    parsed_sheets, sst_non_formula_refs, sst_formula_refs = _xlsx_collect_sheet_refs(
        zf, info_map, sheet_parts, total_budget
    )
    segments: list[_Segment] = []
    modified_parts: dict[str, bytes] = {}
    seg_counter = 0
    applied_count = 0
    font_updates = 0

    if "xl/sharedStrings.xml" in info_map:
        ss_raw = _read_zip_member_bounded(
            zf,
            info_map["xl/sharedStrings.xml"],
            max_bytes=MAX_XML_PART_BYTES,
            total_budget=total_budget,
        )
        ss_segs, ss_mod, seg_counter, ss_applied = _xlsx_process_shared_strings(
            ss_raw,
            sst_non_formula_refs,
            sst_formula_refs,
            translations=translations,
            seg_counter=seg_counter,
        )
        segments.extend(ss_segs)
        applied_count += ss_applied
        if ss_mod is not None:
            modified_parts["xl/sharedStrings.xml"] = ss_mod

    inl_segs, inl_mods, seg_counter, inl_applied = _xlsx_process_inline_strings(
        parsed_sheets, translations=translations, seg_counter=seg_counter
    )
    segments.extend(inl_segs)
    modified_parts.update(inl_mods)
    applied_count += inl_applied

    if font_scale is not None and "xl/styles.xml" in info_map:
        st_raw = _read_zip_member_bounded(
            zf, info_map["xl/styles.xml"], max_bytes=MAX_XML_PART_BYTES, total_budget=total_budget
        )
        st_root, st_root_ns, st_nested_ns = _parse_xml_with_ns(st_raw)
        scaled = _xlsx_scale_fonts(st_root, font_scale)
        if scaled > 0:
            font_updates += scaled
            modified_parts["xl/styles.xml"] = _serialize_xml_with_ns(
                st_root, st_root_ns, st_nested_ns
            )

    return segments, modified_parts, applied_count, font_updates


def _pptx_slide_parts(names: list[str]) -> list[str]:
    return sorted(
        (n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
        key=_natural_sort_key,
    )


def _pptx_scale_fonts(root: ET.Element, font_scale: float) -> int:
    changed = 0
    for tag in (_A_RPR, _A_DEFRPR, _A_ENDPARARPR):
        for elem in root.iter(tag):
            raw_sz = elem.get("sz")
            if raw_sz is None:
                continue
            try:
                old_sz = int(raw_sz)
            except ValueError:
                continue
            new_sz = max(400, round(old_sz * font_scale))
            elem.set("sz", str(new_sz))
            changed += 1
    return changed


def _process_pptx(
    zf: zipfile.ZipFile,
    info_map: dict[str, zipfile.ZipInfo],
    *,
    total_budget: list[int],
    translations: dict[str, str] | None = None,
    font_scale: float | None = None,
) -> tuple[list[_Segment], dict[str, bytes], int, int]:
    """Extract `<a:p>` text across `ppt/slides/slide*.xml` preserving `<a:rPr>` formatting."""
    names = list(info_map.keys())
    slide_parts = _pptx_slide_parts(names)
    segments: list[_Segment] = []
    modified_parts: dict[str, bytes] = {}
    seg_counter = 0
    applied_count = 0
    font_updates = 0

    for slide_part in slide_parts:
        slide_label = Path(slide_part).stem
        raw_bytes = _read_zip_member_bounded(
            zf, info_map[slide_part], max_bytes=MAX_XML_PART_BYTES, total_budget=total_budget
        )
        root, root_ns, nested_ns = _parse_xml_with_ns(raw_bytes)
        part_dirty = False
        p_idx = 0

        for p_elem in root.iter(_A_P):
            t_elems: list[ET.Element] = []
            for child in p_elem:
                if child.tag == _A_R:
                    t_el = child.find(_A_T)
                    if t_el is not None:
                        t_elems.append(t_el)
            if not t_elems:
                p_idx += 1
                continue
            full_text = "".join(t.text or "" for t in t_elems)
            if not full_text.strip():
                p_idx += 1
                continue
            seg_counter += 1
            seg_id = f"seg_{seg_counter:04d}"
            loc = f"{slide_label}#p{p_idx}"
            segments.append(_Segment(seg_id=seg_id, location=loc, text=full_text))
            if translations is not None and seg_id in translations:
                # DrawingML `<a:t>` does not allow `xml:space` attribute in OOXML schema.
                t_elems[0].text = translations[seg_id]
                for extra_t in t_elems[1:]:
                    extra_t.text = ""
                applied_count += 1
                part_dirty = True
            p_idx += 1

        if font_scale is not None:
            scaled = _pptx_scale_fonts(root, font_scale)
            if scaled > 0:
                font_updates += scaled
                part_dirty = True

        if part_dirty:
            modified_parts[slide_part] = _serialize_xml_with_ns(root, root_ns, nested_ns)

    return segments, modified_parts, applied_count, font_updates


def _write_modified_ooxml_zip_staged(
    src_zip: zipfile.ZipFile,
    modified_parts: dict[str, bytes],
    tmp_path: Path,
    *,
    total_budget: list[int],
) -> None:
    """Write a new OOXML zip to *tmp_path* streaming untouched members via ZipInfo chunks."""
    with zipfile.ZipFile(tmp_path, "w") as dst_zip:
        for info in src_zip.infolist():
            new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
            new_info.compress_type = info.compress_type
            new_info.external_attr = info.external_attr
            new_info.comment = info.comment
            new_info.create_system = info.create_system
            if info.filename in modified_parts:
                dst_zip.writestr(new_info, modified_parts[info.filename])
            else:
                with src_zip.open(info, "r") as src_fh, dst_zip.open(new_info, "w") as dst_fh:
                    while True:
                        chunk = src_fh.read(_ZIP_COPY_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_budget[0] -= len(chunk)
                        if total_budget[0] < 0:
                            raise _ArchiveLimitError(
                                f"total uncompressed archive bytes exceed limit "
                                f"({MAX_TOTAL_UNCOMPRESSED_BYTES} bytes)"
                            )
                        dst_fh.write(chunk)


def _parse_translations_arg(raw: Any) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    if isinstance(raw, dict):
        out: dict[str, str] = {}
        for k, v in raw.items():
            sid = str(k or "").strip()
            if not sid:
                continue
            if not isinstance(v, str):
                return None, {
                    "ok": False,
                    "code": "INVALID_ARG",
                    "error": f"translation value for {sid!r} must be a string",
                }
            out[sid] = v
        return out, None
    if isinstance(raw, list):
        out = {}
        for idx, item in enumerate(raw):
            if not isinstance(item, dict):
                return None, {
                    "ok": False,
                    "code": "INVALID_ARG",
                    "error": f"translations[{idx}] must be an object with 'id' and 'text'",
                }
            sid = str(item.get("id") or "").strip()
            text = item.get("text") if "text" in item else item.get("translated")
            if not sid or not isinstance(text, str):
                return None, {
                    "ok": False,
                    "code": "INVALID_ARG",
                    "error": f"translations[{idx}] must contain string 'id' and string 'text'",
                }
            out[sid] = text
        return out, None
    return None, {
        "ok": False,
        "code": "INVALID_ARG",
        "error": "translations must be a dict ({id: text}) or list ([{id, text}])",
    }


def _verify_ooxml_layout(
    source_path: Path,
    output_path: Path,
    *,
    timeout_sec: int,
) -> dict[str, Any]:
    soffice_bin, _ = _resolve_soffice_bin()
    if not soffice_bin:
        return {
            "layout_verified": False,
            "source_pages": None,
            "output_pages": None,
            "page_overflow": False,
            "warnings": ["LibreOffice (soffice) not found; skipped PDF layout verification."],
        }

    warnings: list[str] = []
    with tempfile.TemporaryDirectory(prefix="pulsar_layout_chk_") as tmp_str:
        tmp_dir = Path(tmp_str)
        src_stage = tmp_dir / "src"
        out_stage = tmp_dir / "out"
        src_stage.mkdir()
        out_stage.mkdir()

        src_pdf, src_err = _run_soffice_convert(
            soffice_bin, source_path, "pdf", src_stage, timeout_sec=timeout_sec
        )
        out_pdf, out_err = _run_soffice_convert(
            soffice_bin, output_path, "pdf", out_stage, timeout_sec=timeout_sec
        )
        if src_err or src_pdf is None:
            warnings.append(f"source PDF conversion failed: {src_err}")
        if out_err or out_pdf is None:
            warnings.append(f"output PDF conversion failed: {out_err}")

        src_pages = _count_pdf_pages(src_pdf) if src_pdf is not None else None
        out_pages = _count_pdf_pages(out_pdf) if out_pdf is not None else None

    if src_pages is None or out_pages is None:
        if not warnings:
            warnings.append("could not inspect PDF page count for layout verification")
        return {
            "layout_verified": False,
            "source_pages": src_pages,
            "output_pages": out_pages,
            "page_overflow": False,
            "warnings": warnings,
        }

    overflow = out_pages > src_pages
    if overflow:
        delta = out_pages - src_pages
        warnings.append(
            f"Page overflow detected: source has {src_pages} page(s), output has {out_pages} page(s) "
            f"(+{delta}). Consider re-applying with font_scale (e.g. 0.85)."
        )
    return {
        "layout_verified": True,
        "source_pages": src_pages,
        "output_pages": out_pages,
        "page_overflow": overflow,
        "warnings": warnings,
    }


def _call_openai_translate_batch(
    batch: list[_Segment],
    *,
    api_key: str,
    base_url: str,
    model: str,
    target_lang: str,
    source_lang: str,
    glossary: dict[str, str] | None,
    allow_partial: bool,
    timeout_sec: int,
) -> tuple[dict[str, str] | None, str, str]:
    """Return ``(translations_map, err_code, err_msg)``."""
    secrets_list = _collect_env_secrets(api_key)
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    sys_lines = [
        f"You are a professional document translator. Translate every value in the input JSON object into {target_lang}.",
        "Rules:",
        "1. Return ONLY a valid JSON object with the exact same keys (seg_XXXX).",
        "2. Preserve numbers, units, SKUs, dates, URLs, emails, and formatting tokens accurately.",
        "3. Do not add commentary or extra keys.",
    ]
    if source_lang and source_lang.lower() != "auto":
        sys_lines.append(f"Source language: {source_lang}.")
    if glossary:
        gloss_json = json.dumps(glossary, ensure_ascii=False)
        sys_lines.append(f"Use this terminology glossary strictly when applicable: {gloss_json}")

    payload_map = {seg.seg_id: seg.text for seg in batch}
    req_body = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": "\n".join(sys_lines)},
            {"role": "user", "content": json.dumps(payload_map, ensure_ascii=False)},
        ],
    }
    data_bytes = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data_bytes,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with _http_open(req, timeout=timeout_sec) as resp:
            raw_bytes = resp.read(MAX_API_RESPONSE_BYTES + 1)
        if len(raw_bytes) > MAX_API_RESPONSE_BYTES:
            return (
                None,
                "TRANSLATION_API_ERROR",
                f"translation API response exceeded maximum size ({MAX_API_RESPONSE_BYTES} bytes)",
            )
        raw_resp = raw_bytes.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raw_body = ""
        try:
            if exc.fp is not None:
                raw_body = exc.fp.read(MAX_ERROR_BODY_READ_BYTES).decode("utf-8", errors="replace")
        except Exception as read_exc:
            _logger.debug(
                "failed reading translation API error body: %s",
                _redact_secrets(str(read_exc), secrets_list),
            )
        # Redact BEFORE slicing/truncating so a secret straddling the slice boundary never leaks.
        safe_detail = _redact_secrets(raw_body or str(exc.reason), secrets_list)[:300]
        return None, "TRANSLATION_API_ERROR", f"translation API HTTP {exc.code}: {safe_detail}"
    except Exception as exc:
        safe_err = _redact_secrets(str(exc), secrets_list)[:400]
        return None, "TRANSLATION_API_ERROR", f"translation API request failed: {safe_err}"

    try:
        parsed_resp = json.loads(raw_resp)
        choices = parsed_resp.get("choices") or []
        content = str((choices[0].get("message") or {}).get("content") or "").strip()
    except Exception as exc:
        safe_err = _redact_secrets(str(exc), secrets_list)[:300]
        return None, "TRANSLATION_API_ERROR", f"invalid translation API response structure: {safe_err}"

    fence_m = _CODE_FENCE_RE.match(content)
    if fence_m:
        content = fence_m.group(1).strip()

    try:
        translated = json.loads(content)
    except json.JSONDecodeError as exc:
        return None, "TRANSLATION_API_ERROR", f"translation API returned non-JSON content: {exc}"

    if not isinstance(translated, dict):
        return (
            None,
            "TRANSLATION_API_ERROR",
            "translation API response must be a JSON object mapping segment IDs to strings",
        )

    out: dict[str, str] = {}
    missing: list[str] = []
    for seg in batch:
        val = translated.get(seg.seg_id)
        if isinstance(val, str):
            out[seg.seg_id] = val
        else:
            missing.append(seg.seg_id)

    if missing and not allow_partial:
        return (
            None,
            "INCOMPLETE_TRANSLATION",
            (
                f"translation API dropped {len(missing)}/{len(batch)} segment(s) in batch "
                f"(first missing: {missing[:10]}); retry or pass allow_partial=true to accept partial results"
            ),
        )
    return out, "", ""


def _batch_segments(segments: list[_Segment], *, batch_size: int, max_chars: int) -> list[list[_Segment]]:
    batches: list[list[_Segment]] = []
    cur: list[_Segment] = []
    cur_chars = 0
    for seg in segments:
        seg_len = len(seg.text)
        if cur and (len(cur) >= batch_size or cur_chars + seg_len > max_chars):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(seg)
        cur_chars += seg_len
    if cur:
        batches.append(cur)
    return batches


def _dispatch_ooxml_processor(
    ext: str,
    zf: zipfile.ZipFile,
    info_map: dict[str, zipfile.ZipInfo],
    *,
    total_budget: list[int],
    translations: dict[str, str] | None = None,
    font_scale: float | None = None,
) -> tuple[list[_Segment], dict[str, bytes], int, int]:
    if ext == ".docx":
        return _process_docx(
            zf, info_map, total_budget=total_budget, translations=translations, font_scale=font_scale
        )
    if ext == ".xlsx":
        return _process_xlsx(
            zf, info_map, total_budget=total_budget, translations=translations, font_scale=font_scale
        )
    if ext == ".pptx":
        return _process_pptx(
            zf, info_map, total_budget=total_budget, translations=translations, font_scale=font_scale
        )
    raise ValueError(f"unsupported OOXML extension: {ext}")


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Tool 2: doc_translate_ooxml
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _OoxmlWriteOpts:
    output_real: Path
    overwrite: bool
    verify_layout: bool
    font_scale: float | None
    timeout_sec: int


@dataclass(frozen=True)
class _OoxmlTranslateOpts:
    target_lang: str
    source_lang: str
    allow_partial: bool
    glossary: tuple[tuple[str, str], ...] | None
    batch_size: int
    api_key: str
    base_url: str
    model: str


def _extract_ooxml_segments(
    input_real: Path, ext: str
) -> tuple[list[_Segment] | None, dict[str, Any] | None]:
    try:
        with zipfile.ZipFile(input_real, "r") as zf:
            info_map, zip_err = _validate_zip_archive(zf)
            if zip_err or info_map is None:
                return None, zip_err or {"ok": False, "code": "INVALID_ARCHIVE", "error": "invalid zip"}
            budget = [MAX_TOTAL_UNCOMPRESSED_BYTES]
            segments, _, _, _ = _dispatch_ooxml_processor(ext, zf, info_map, total_budget=budget)
            return segments, None
    except _ArchiveLimitError as exc:
        return None, {"ok": False, "code": "ARCHIVE_TOO_LARGE", "error": str(exc)}
    except zipfile.BadZipFile as exc:
        return None, {"ok": False, "code": "INVALID_ARCHIVE", "error": f"invalid OOXML zip file: {exc}"}
    except ET.ParseError as exc:
        return None, {"ok": False, "code": "INVALID_XML", "error": f"malformed XML inside OOXML: {exc}"}


def _handle_ooxml_extract(input_real: Path, ext: str, fmt: str) -> dict[str, Any]:
    segments, err = _extract_ooxml_segments(input_real, ext)
    if err or segments is None:
        return err or {"ok": False, "code": "INVALID_ARCHIVE", "error": "invalid zip"}
    return {
        "ok": True,
        "action": "extract",
        "input_path": str(input_real),
        "format": fmt,
        "segment_count": len(segments),
        "total_chars": sum(len(s.text) for s in segments),
        "segments": [
            {"id": s.seg_id, "location": s.location, "text": s.text} for s in segments
        ],
    }


def _parse_ooxml_write_opts(
    arguments: dict[str, Any],
    input_real: Path,
    caller: dict[str, Any] | None = None,
) -> tuple[_OoxmlWriteOpts | None, dict[str, Any] | None]:
    output_real, err_out = _validate_path(
        arguments.get("output_path"), role="output_path", must_exist=False, caller=caller
    )
    if err_out or output_real is None:
        return None, err_out or {"ok": False, "code": "INVALID_ARG", "error": "invalid output_path"}
    overwrite, err_ow = _require_bool_arg(arguments, "overwrite", default=False)
    if err_ow:
        return None, err_ow
    verify_layout, err_vl = _require_bool_arg(arguments, "verify_layout", default=False)
    if err_vl:
        return None, err_vl
    font_scale, err_fs = _parse_font_scale(arguments)
    if err_fs:
        return None, err_fs
    timeout_sec, err_to = _require_timeout_arg(
        arguments, default=DEFAULT_NORMALIZE_TIMEOUT_SEC, min_val=10, max_val=600
    )
    if err_to:
        return None, err_to
    err_ov = _check_overwrite(input_real, output_real, overwrite=overwrite)
    if err_ov:
        return None, err_ov
    return _OoxmlWriteOpts(
        output_real=output_real,
        overwrite=overwrite,
        verify_layout=verify_layout,
        font_scale=font_scale,
        timeout_sec=timeout_sec,
    ), None


def _parse_ooxml_translate_opts(
    arguments: dict[str, Any],
) -> tuple[_OoxmlTranslateOpts | None, dict[str, Any] | None]:
    target_lang, err_tl = _validate_ooxml_lang(
        arguments.get("target_lang"), field="target_lang", required=True
    )
    if err_tl:
        return None, err_tl
    source_lang, err_sl = _validate_ooxml_lang(
        arguments.get("source_lang"), field="source_lang", required=False, default="auto"
    )
    if err_sl:
        return None, err_sl
    allow_partial, err_ap = _require_bool_arg(arguments, "allow_partial", default=False)
    if err_ap:
        return None, err_ap

    raw_glossary = arguments.get("glossary")
    glossary: tuple[tuple[str, str], ...] | None = None
    if raw_glossary is not None:
        if not isinstance(raw_glossary, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_glossary.items()
        ):
            return None, {
                "ok": False,
                "code": "INVALID_ARG",
                "error": "glossary must be a JSON object mapping source strings to target strings",
            }
        glossary = tuple(raw_glossary.items())

    raw_bs = arguments.get("batch_size", DEFAULT_BATCH_SIZE)
    if isinstance(raw_bs, bool) or not isinstance(raw_bs, int) or raw_bs < 1 or raw_bs > 200:
        return None, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": "batch_size must be an integer between 1 and 200",
        }

    api_key, base_url, model = _resolve_translate_api_config()
    if not api_key:
        return None, {
            "ok": False,
            "code": "CONFIG_MISSING",
            "error": (
                "Translation API key is not configured. Set PULSAR_TRANSLATE_API_KEY "
                "(or OPENAI_API_KEY), plus optional PULSAR_TRANSLATE_BASE_URL and "
                "PULSAR_TRANSLATE_MODEL. "
                "You can also translate immediately with zero API keys using the 2-step flow: "
                "1) call doc_translate_ooxml(action='extract'), "
                "2) translate the extracted segments in-session, "
                "3) call doc_translate_ooxml(action='apply')."
            ),
        }

    url_err = _validate_base_url(base_url)
    if url_err:
        return None, {"ok": False, "code": "INVALID_CONFIG", "error": url_err}
    return _OoxmlTranslateOpts(
        target_lang=target_lang,
        source_lang=source_lang,
        allow_partial=allow_partial,
        glossary=glossary,
        batch_size=raw_bs,
        api_key=api_key,
        base_url=base_url,
        model=model,
    ), None


def _handle_ooxml_translate(
    input_real: Path,
    ext: str,
    fmt: str,
    arguments: dict[str, Any],
    wopts: _OoxmlWriteOpts,
) -> dict[str, Any]:
    topts, err = _parse_ooxml_translate_opts(arguments)
    if err or topts is None:
        return err or {"ok": False, "code": "INVALID_ARG", "error": "invalid translate options"}

    # Snapshot file metadata so we detect concurrent modification between extract and apply.
    sig_before = _stat_sig(input_real)
    segments, extract_err = _extract_ooxml_segments(input_real, ext)
    if extract_err or segments is None:
        return extract_err or {"ok": False, "code": "INVALID_ARCHIVE", "error": "invalid zip"}

    translations_map: dict[str, str] = {}
    batches = _batch_segments(
        segments, batch_size=topts.batch_size, max_chars=DEFAULT_BATCH_MAX_CHARS
    )
    for batch in batches:
        batch_out, api_code, api_err = _call_openai_translate_batch(
            batch,
            api_key=topts.api_key,
            base_url=topts.base_url,
            model=topts.model,
            target_lang=topts.target_lang,
            source_lang=topts.source_lang,
            glossary=dict(topts.glossary) if topts.glossary is not None else None,
            allow_partial=topts.allow_partial,
            timeout_sec=min(wopts.timeout_sec, DEFAULT_HTTP_TIMEOUT_SEC),
        )
        if api_err or batch_out is None:
            return {"ok": False, "code": api_code or "TRANSLATION_API_ERROR", "error": api_err}
        translations_map.update(batch_out)

    sig_after = _stat_sig(input_real)
    if sig_before is None or sig_after != sig_before:
        return {
            "ok": False,
            "code": "INPUT_CHANGED",
            "error": "input_path changed on disk during translation; aborting to preserve consistency",
        }

    res = _apply_ooxml_translations(
        input_real=input_real,
        output_real=wopts.output_real,
        ext=ext,
        fmt=fmt,
        action="translate",
        translations=translations_map,
        font_scale=wopts.font_scale,
        verify_layout=wopts.verify_layout,
        timeout_sec=wopts.timeout_sec,
        expected_segment_ids=[s.seg_id for s in segments],
    )
    if res.get("ok"):
        res["model"] = topts.model
        res["target_lang"] = topts.target_lang
        res["batches"] = len(batches)
    return res


def doc_translate_ooxml(
    arguments: dict[str, Any],
    caller: dict[str, Any] | None = None,
) -> dict[str, Any]:
    action = str(arguments.get("action") or "").strip().lower()
    if action not in ("extract", "apply", "translate"):
        return {
            "ok": False,
            "code": "INVALID_ARG",
            "error": "action must be one of: extract, apply, translate",
        }

    input_real, err = _validate_path(
        arguments.get("input_path"), role="input_path", must_exist=True, caller=caller
    )
    if err or input_real is None:
        return err or {"ok": False, "code": "INVALID_ARG", "error": "invalid input_path"}

    ext = input_real.suffix.lower()
    if ext in _LEGACY_OFFICE_EXTS:
        modern = _LEGACY_TO_MODERN[ext]
        return {
            "ok": False,
            "code": "LEGACY_FORMAT",
            "error": (
                f"{ext} is a legacy binary Office format; normalize it first with "
                f"doc_normalize(target_format='{modern}') before calling doc_translate_ooxml"
            ),
        }
    if ext not in _OOXML_EXTS:
        return {
            "ok": False,
            "code": "UNSUPPORTED_FORMAT",
            "error": f"unsupported file extension {ext!r}; doc_translate_ooxml supports .docx, .xlsx, .pptx",
        }

    fmt = ext.lstrip(".")
    if action == "extract":
        return _handle_ooxml_extract(input_real, ext, fmt)

    wopts, err_w = _parse_ooxml_write_opts(arguments, input_real, caller=caller)
    if err_w or wopts is None:
        return err_w or {"ok": False, "code": "INVALID_ARG", "error": "invalid output options"}

    if action == "apply":
        translations, err_tr = _parse_translations_arg(arguments.get("translations"))
        if err_tr or translations is None:
            return err_tr or {"ok": False, "code": "INVALID_ARG", "error": "invalid translations"}
        return _apply_ooxml_translations(
            input_real=input_real,
            output_real=wopts.output_real,
            ext=ext,
            fmt=fmt,
            action="apply",
            translations=translations,
            font_scale=wopts.font_scale,
            verify_layout=wopts.verify_layout,
            timeout_sec=wopts.timeout_sec,
        )

    return _handle_ooxml_translate(input_real, ext, fmt, arguments, wopts)


def _apply_ooxml_translations(
    *,
    input_real: Path,
    output_real: Path,
    ext: str,
    fmt: str,
    action: str,
    translations: dict[str, str],
    font_scale: float | None,
    verify_layout: bool,
    timeout_sec: int,
    expected_segment_ids: list[str] | None = None,
) -> dict[str, Any]:
    output_real.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_real.parent / f".doc_tr_tmp_{os.getpid()}_{secrets.token_hex(6)}{output_real.suffix}"
    try:
        with zipfile.ZipFile(input_real, "r") as zf:
            info_map, zip_err = _validate_zip_archive(zf)
            if zip_err or info_map is None:
                return zip_err or {"ok": False, "code": "INVALID_ARCHIVE", "error": "invalid zip"}
            parse_budget = [MAX_TOTAL_UNCOMPRESSED_BYTES]
            segments, modified_parts, applied_count, font_updates = _dispatch_ooxml_processor(
                ext,
                zf,
                info_map,
                total_budget=parse_budget,
                translations=translations,
                font_scale=font_scale,
            )
            if expected_segment_ids is not None and [s.seg_id for s in segments] != expected_segment_ids:
                return {
                    "ok": False,
                    "code": "INPUT_CHANGED",
                    "error": "input_path segments changed during translation; aborting",
                }
            copy_budget = [MAX_TOTAL_UNCOMPRESSED_BYTES]
            _write_modified_ooxml_zip_staged(zf, modified_parts, tmp_path, total_budget=copy_budget)
        # Close src_zip BEFORE replace so Windows overwrite=True onto input_path succeeds.
        replace_file_atomic(tmp_path, output_real)
    except _ArchiveLimitError as exc:
        return {"ok": False, "code": "ARCHIVE_TOO_LARGE", "error": str(exc)}
    except zipfile.BadZipFile as exc:
        return {"ok": False, "code": "INVALID_ARCHIVE", "error": f"invalid OOXML zip file: {exc}"}
    except ET.ParseError as exc:
        return {"ok": False, "code": "INVALID_XML", "error": f"malformed XML inside OOXML: {exc}"}
    finally:
        try:
            if tmp_path.exists() or tmp_path.is_symlink():
                tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

    known_ids = {s.seg_id for s in segments}
    missing_ids = [s.seg_id for s in segments if s.seg_id not in translations]
    unknown_ids = sorted(sid for sid in translations if sid not in known_ids)

    result: dict[str, Any] = {
        "ok": True,
        "action": action,
        "format": fmt,
        "input_path": str(input_real),
        "output_path": str(output_real),
        "size_bytes": output_real.stat().st_size,
        "total_segments": len(segments),
        "applied_count": applied_count,
        "missing_count": len(missing_ids),
        "unknown_ids": unknown_ids[:50],
        "modified_parts": sorted(modified_parts.keys()),
    }
    if font_scale is not None:
        result["font_scale"] = font_scale
        result["font_updates"] = font_updates
    if verify_layout:
        layout_info = _verify_ooxml_layout(input_real, output_real, timeout_sec=timeout_sec)
        result.update(layout_info)
    return result


# ---------------------------------------------------------------------------
# Tool 3: doc_translate_pdf
# ---------------------------------------------------------------------------


def _stem_matches_mode(stem_low: str, *, mode_tok: str, input_stem_low: str) -> bool:
    """Match mode token only at a suffix/delimited segment after stripping input_stem."""
    remainder = stem_low
    if input_stem_low and remainder.startswith(input_stem_low):
        after = remainder[len(input_stem_low) :]
        if not after or after[0] in ("-", "_", "."):
            remainder = after
    if re.search(rf"(?:^|[._\-]){re.escape(mode_tok)}$", remainder):
        return True
    return bool(re.search(rf"(?:^|[._\-]){re.escape(mode_tok)}(?:$|[._\-])", remainder))


def _select_pdf_output(staging_dir: Path, *, mode: str, input_stem: str) -> Path | None:
    pdfs = sorted(
        (p for p in staging_dir.rglob("*.pdf") if p.is_file() and p.stat().st_size > 0),
        key=lambda p: (len(p.parts), p.name.lower()),
    )
    if not pdfs:
        return None
    mode_tok = mode.lower()
    other_tok = "dual" if mode_tok == "mono" else "mono"
    in_low = input_stem.lower()

    # 1. Exact mode suffix match (e.g. monolith-mono.pdf, manual.en.mono.pdf)
    for p in pdfs:
        if _stem_matches_mode(p.stem.lower(), mode_tok=mode_tok, input_stem_low=in_low):
            return p

    # 2. Fallback: prefer non-opposite-mode PDFs with a distinct filename
    non_opposite = [
        p
        for p in pdfs
        if not _stem_matches_mode(p.stem.lower(), mode_tok=other_tok, input_stem_low=in_low)
    ]
    for p in non_opposite:
        if p.stem.lower() != in_low:
            return p
    if non_opposite:
        return non_opposite[0]
    return None


@dataclass(frozen=True)
class _PdfTranslateReq:
    input_real: Path
    output_real: Path
    target_lang: str
    source_lang: str
    mode: str
    timeout_sec: int


def _parse_pdf_translate_req(
    arguments: dict[str, Any],
    caller: dict[str, Any] | None = None,
) -> tuple[_PdfTranslateReq | None, dict[str, Any] | None]:
    input_real, err = _validate_path(
        arguments.get("input_path"), role="input_path", must_exist=True, caller=caller
    )
    if err or input_real is None:
        return None, err or {"ok": False, "code": "INVALID_ARG", "error": "invalid input_path"}
    if input_real.suffix.lower() != ".pdf":
        return None, {
            "ok": False,
            "code": "UNSUPPORTED_FORMAT",
            "error": f"doc_translate_pdf requires a .pdf input file, got {input_real.suffix!r}",
        }
    output_real, err_out = _validate_path(
        arguments.get("output_path"), role="output_path", must_exist=False, caller=caller
    )
    if err_out or output_real is None:
        return None, err_out or {"ok": False, "code": "INVALID_ARG", "error": "invalid output_path"}
    target_lang, err_tl = _validate_pdf_lang(
        arguments.get("target_lang"), field="target_lang", allow_auto=False
    )
    if err_tl:
        return None, err_tl
    raw_src_lang = arguments.get("source_lang")
    if raw_src_lang is None or (isinstance(raw_src_lang, str) and not raw_src_lang.strip()):
        source_lang = "auto"
    else:
        source_lang, err_sl = _validate_pdf_lang(
            raw_src_lang, field="source_lang", allow_auto=True
        )
        if err_sl:
            return None, err_sl
    mode = str(arguments.get("mode") or "mono").strip().lower()
    if mode not in ("mono", "dual"):
        return None, {"ok": False, "code": "INVALID_ARG", "error": "mode must be 'mono' or 'dual'"}
    overwrite, err_ow = _require_bool_arg(arguments, "overwrite", default=False)
    if err_ow:
        return None, err_ow
    timeout_sec, err_to = _require_timeout_arg(
        arguments, default=DEFAULT_PDF_TRANSLATE_TIMEOUT_SEC, min_val=30, max_val=1800
    )
    if err_to:
        return None, err_to
    err_ov = _check_overwrite(input_real, output_real, overwrite=overwrite)
    if err_ov:
        return None, err_ov
    return _PdfTranslateReq(
        input_real=input_real,
        output_real=output_real,
        target_lang=target_lang,
        source_lang=source_lang,
        mode=mode,
        timeout_sec=timeout_sec,
    ), None


def _build_pdf_translate_cmd(
    req: _PdfTranslateReq,
    *,
    bin_path: str,
    backend: str,
    stage_dir: Path,
    api_cfg: tuple[str, str, str],
) -> list[str]:
    api_key, base_url, model = api_cfg
    if backend == "pdf2zh":
        cmd = [
            bin_path,
            str(req.input_real),
            "-lo",
            req.target_lang,
            "-o",
            str(stage_dir),
            "-s",
            "openai",
        ]
        if req.source_lang.lower() != "auto":
            cmd.extend(["-li", req.source_lang])
        return cmd

    # babeldoc 0.8+ uses configargparse (TomlConfigParser(["babeldoc"]))
    # without env_var fallback on --openai-api-key, so pass the key via
    # an ephemeral 0600 TOML config file inside stage_dir (never on argv).
    babeldoc_cfg = stage_dir / "babeldoc.toml"
    cfg_content = f"[babeldoc]\nopenai-api-key = {json.dumps(api_key)}\n"
    if os.name == "posix":
        cfg_fd = os.open(
            str(babeldoc_cfg), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
        )
        with os.fdopen(cfg_fd, "w", encoding="utf-8") as cfg_fh:
            cfg_fh.write(cfg_content)
    else:
        babeldoc_cfg.write_text(cfg_content, encoding="utf-8")
    cmd = [
        bin_path,
        "-c",
        str(babeldoc_cfg),
        "--files",
        str(req.input_real),
        "--output",
        str(stage_dir),
        "--lang-out",
        req.target_lang,
        "--openai",
        "--openai-model",
        model,
        "--openai-base-url",
        base_url,
    ]
    if req.source_lang.lower() != "auto":
        cmd.extend(["--lang-in", req.source_lang])
    if req.mode == "mono":
        cmd.append("--no-dual")
    elif req.mode == "dual":
        cmd.append("--no-mono")
    return cmd


def _evaluate_pdf_page_parity(
    source_pages: int | None, output_pages: int | None, mode: str
) -> tuple[bool | None, bool, list[str]]:
    if source_pages is None or output_pages is None:
        return None, False, []
    expected_pages = source_pages * 2 if mode == "dual" else source_pages
    page_parity = output_pages == expected_pages
    page_overflow = output_pages > expected_pages
    warnings: list[str] = []
    if not page_parity:
        warnings.append(
            f"PDF page count mismatch: source={source_pages}, expected={expected_pages} "
            f"(mode={mode}), output={output_pages}."
        )
    return page_parity, page_overflow, warnings


def doc_translate_pdf(
    arguments: dict[str, Any],
    caller: dict[str, Any] | None = None,
) -> dict[str, Any]:
    req, req_err = _parse_pdf_translate_req(arguments, caller=caller)
    if req_err or req is None:
        return req_err or {"ok": False, "code": "INVALID_ARG", "error": "invalid arguments"}

    bin_path, backend, bin_err = _resolve_pdf_translator_bin()
    if not bin_path:
        return {"ok": False, "code": "DEPENDENCY_MISSING", "error": bin_err}

    api_key, base_url, model = _resolve_translate_api_config()
    if not api_key:
        return {
            "ok": False,
            "code": "CONFIG_MISSING",
            "error": (
                "Translation API key is not configured for PDF translation. "
                "Set PULSAR_TRANSLATE_API_KEY (or OPENAI_API_KEY), plus optional "
                "PULSAR_TRANSLATE_BASE_URL and PULSAR_TRANSLATE_MODEL."
            ),
        }

    url_err = _validate_base_url(base_url)
    if url_err:
        return {"ok": False, "code": "INVALID_CONFIG", "error": url_err}

    secrets_list = _collect_env_secrets(api_key)
    source_pages = _count_pdf_pages(req.input_real)

    # Pass API key via subprocess environment ONLY (never on command-line argv).
    sub_env = dict(os.environ)
    sub_env.pop("PULSAR_TRANSLATE_API_KEY", None)
    sub_env["OPENAI_API_KEY"] = api_key
    sub_env["OPENAI_BASE_URL"] = base_url
    sub_env["OPENAI_MODEL"] = model

    with tempfile.TemporaryDirectory(prefix="pulsar_pdf_tr_") as stage_str:
        stage_dir = Path(stage_str)
        cmd = _build_pdf_translate_cmd(
            req,
            bin_path=bin_path,
            backend=backend,
            stage_dir=stage_dir,
            api_cfg=(api_key, base_url, model),
        )
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=sub_env,
                timeout=req.timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "code": "TRANSLATION_TIMEOUT",
                "error": f"{backend} timed out after {req.timeout_sec}s",
            }
        except OSError as exc:
            return {
                "ok": False,
                "code": "TRANSLATION_FAILED",
                "error": _redact_secrets(f"failed to execute {backend}: {exc}", secrets_list)[:400],
            }

        if proc.returncode != 0:
            raw_detail = (
                proc.stderr.decode("utf-8", errors="replace").strip()
                or proc.stdout.decode("utf-8", errors="replace").strip()
                or f"exit code {proc.returncode}"
            )
            # Redact BEFORE slicing so secrets straddling the truncation boundary never leak.
            safe_detail = _redact_secrets(raw_detail, secrets_list)[:400]
            return {
                "ok": False,
                "code": "TRANSLATION_FAILED",
                "error": f"{backend} failed (rc={proc.returncode}): {safe_detail}",
            }

        produced = _select_pdf_output(stage_dir, mode=req.mode, input_stem=req.input_real.stem)
        if produced is None:
            return {
                "ok": False,
                "code": "TRANSLATION_FAILED",
                "error": f"{backend} succeeded but produced no non-empty {req.mode} PDF in staging directory",
            }
        _atomic_install_file(produced, req.output_real)

    output_pages = _count_pdf_pages(req.output_real)
    page_parity, page_overflow, warnings = _evaluate_pdf_page_parity(
        source_pages, output_pages, req.mode
    )
    return {
        "ok": True,
        "output_path": str(req.output_real),
        "size_bytes": req.output_real.stat().st_size,
        "backend": backend,
        "mode": req.mode,
        "target_lang": req.target_lang,
        "source_pages": source_pages,
        "output_pages": output_pages,
        "page_parity": page_parity,
        "page_overflow": page_overflow,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# ToolGatewayServer exec manifest & dispatcher
# ---------------------------------------------------------------------------


def describe_tools() -> dict[str, Any]:
    """ToolGatewayServer `--describe` manifest for document normalization & translation."""
    return {
        "tools": [
            {
                "name": "doc_normalize",
                "action": "doc_normalize",
                "lock": "doc_translate",
                "description": (
                    "Convert legacy Office documents (.doc, .xls, .ppt, .rtf, .odt, .ods, .odp, .csv) "
                    "or modern Office documents into canonical formats (docx, xlsx, pptx, pdf) "
                    "using headless LibreOffice with an isolated per-invocation profile."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "input_path": {
                            "type": "string",
                            "description": "Path to the source Office document.",
                        },
                        "target_format": {
                            "type": "string",
                            "enum": ["docx", "xlsx", "pptx", "pdf"],
                            "description": (
                                "Target format. Optional for legacy Office inputs "
                                "(.doc->docx, .xls->xlsx, .ppt->pptx)."
                            ),
                        },
                        "output_path": {
                            "type": "string",
                            "description": "Optional explicit output file path.",
                        },
                        "output_dir": {
                            "type": "string",
                            "description": "Optional output directory (used when output_path is omitted).",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "description": "Allow overwriting an existing output file (default false).",
                        },
                        "timeout_sec": {
                            "type": "integer",
                            "minimum": 10,
                            "maximum": 600,
                            "description": "Subprocess timeout in seconds (default 120).",
                        },
                    },
                    "required": ["input_path"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "doc_translate_ooxml",
                "action": "doc_translate_ooxml",
                "lock": "doc_translate",
                "description": (
                    "Layout-preserving XML-node extraction and in-place translation for .docx, .xlsx, "
                    "and .pptx documents. Preserves tables, merged cells, borders, images, headers/footers, "
                    "styles, and Excel formulas. Use action='extract' + in-session translation + "
                    "action='apply' for zero-API-key workflows, or action='translate' for 1-shot API translation."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["extract", "apply", "translate"],
                            "description": "Operation mode: extract segments, apply translations, or 1-shot translate.",
                        },
                        "input_path": {
                            "type": "string",
                            "description": "Path to the source .docx, .xlsx, or .pptx file.",
                        },
                        "output_path": {
                            "type": "string",
                            "description": "Destination file path (required for apply and translate).",
                        },
                        "translations": {
                            "oneOf": [
                                {"type": "object", "additionalProperties": {"type": "string"}},
                                {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "text": {"type": "string"},
                                        },
                                        "required": ["id", "text"],
                                    },
                                },
                            ],
                            "description": "Segment translations for action='apply': {seg_id: text} or [{id, text}].",
                        },
                        "target_lang": {
                            "type": "string",
                            "description": "Target language (required for action='translate', e.g. 'English', 'Thai').",
                        },
                        "source_lang": {
                            "type": "string",
                            "description": "Optional source language for action='translate' (default 'auto').",
                        },
                        "glossary": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                            "description": "Optional terminology glossary {source_term: target_term} for action='translate'.",
                        },
                        "allow_partial": {
                            "type": "boolean",
                            "description": "For action='translate', allow writing output if API omits segments (default false).",
                        },
                        "font_scale": {
                            "type": "number",
                            "minimum": 0.3,
                            "maximum": 2.0,
                            "description": "Optional font scale factor (e.g. 0.85) to prevent overflow in verbose target languages.",
                        },
                        "verify_layout": {
                            "type": "boolean",
                            "description": "If true and LibreOffice is installed, compare source vs output PDF page counts.",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "description": "Allow overwriting an existing output file or input_path (default false).",
                        },
                        "batch_size": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 200,
                            "description": "Max segments per API request for action='translate' (default 40).",
                        },
                        "timeout_sec": {
                            "type": "integer",
                            "minimum": 10,
                            "maximum": 600,
                            "description": "Timeout in seconds for API or layout verification (default 120).",
                        },
                    },
                    "required": ["action", "input_path"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "doc_translate_pdf",
                "action": "doc_translate_pdf",
                "lock": "doc_translate",
                "description": (
                    "Layout-preserving PDF translation via babeldoc or pdf2zh CLI. "
                    "Produces a monolingual ('mono') or bilingual ('dual') PDF and checks page-count parity."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "input_path": {
                            "type": "string",
                            "description": "Path to the source .pdf file.",
                        },
                        "output_path": {
                            "type": "string",
                            "description": "Destination .pdf file path.",
                        },
                        "target_lang": {
                            "type": "string",
                            "description": "Target BCP-47 language code (e.g. 'en', 'zh', 'th', 'ja').",
                        },
                        "source_lang": {
                            "type": "string",
                            "description": "Optional source BCP-47 language code or 'auto' (default 'auto').",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["mono", "dual"],
                            "description": "Output mode: 'mono' (monolingual, default) or 'dual' (bilingual).",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "description": "Allow overwriting an existing output file (default false).",
                        },
                        "timeout_sec": {
                            "type": "integer",
                            "minimum": 30,
                            "maximum": 1800,
                            "description": "Subprocess timeout in seconds (default 300).",
                        },
                    },
                    "required": ["input_path", "output_path", "target_lang"],
                    "additionalProperties": False,
                },
            },
        ]
    }


def invoke_action(
    *,
    action: str,
    arguments: dict[str, Any] | None = None,
    caller: dict[str, Any] | None = None,
) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    act = str(action or "").strip()
    if act.startswith("mcp__"):
        act = act.rsplit("__", 1)[-1].strip()

    if act == "doc_normalize":
        return doc_normalize(args, caller=caller)
    if act == "doc_translate_ooxml":
        return doc_translate_ooxml(args, caller=caller)
    if act == "doc_translate_pdf":
        return doc_translate_pdf(args, caller=caller)
    return {"ok": False, "code": "UNKNOWN_ACTION", "error": f"unknown action: {act}"}


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    reconfigure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    if "--describe" in raw_argv:
        _emit(describe_tools())
        return 0

    if "-h" in raw_argv or "--help" in raw_argv:
        parser = argparse.ArgumentParser(
            prog="pulsar-doc-translate",
            description="Generic Pulsar ToolGatewayServer exec service for layout-preserving document normalization & translation",
        )
        parser.add_argument("--describe", action="store_true", help="Print ToolGatewayServer tool manifest JSON")
        parser.add_argument("--invoke", action="store_true", help="Read JSON invocation payload from stdin and emit JSON result")
        parser.parse_args(raw_argv)
        return 0

    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin or "{}")
        if not isinstance(payload, dict):
            _emit({"ok": False, "code": "INVALID_REQUEST", "error": "stdin payload must be a JSON object"})
            return 0
        action = str(payload.get("action") or payload.get("tool") or "").strip()
        arguments = payload.get("arguments")
        if arguments is None:
            arguments = {}
        elif not isinstance(arguments, dict):
            _emit({"ok": False, "code": "INVALID_REQUEST", "error": "arguments must be a JSON object"})
            return 0
        caller = payload.get("caller") if isinstance(payload.get("caller"), dict) else {}
        result = invoke_action(action=action, arguments=arguments, caller=caller)
    except json.JSONDecodeError as exc:
        _emit({"ok": False, "code": "INVALID_JSON", "error": f"invalid stdin JSON: {exc}"})
        return 0
    except Exception as exc:
        _emit(
            {
                "ok": False,
                "code": "INTERNAL_ERROR",
                "error": _redact_secrets(str(exc), _collect_env_secrets()),
            }
        )
        return 1

    _emit(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
