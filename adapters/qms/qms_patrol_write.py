#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter for QMS 生产现场巡检记录 lookup & write.

Target tables (both updated 1:1 atomically inside SERIALIZABLE transaction):
  - `NUVOSQL.dbo.[质量巡检记录]` (non-IDENTITY PK `ID`, `巡检单号` int `YYMM*10000+seq`, `单号名` `XJ...`)
  - `NUVOSQL.dbo.[质量巡检清单]` (non-IDENTITY PK `序号`)
Target file share:
  - `\\\\ZLGL\\N-质量管理\\巡检记录\\<单号名>-<受检部门>.xls` (native BIFF8 `.xls` generated via
    Excel COM from official template `\\\\ZLGL\\N-质量管理\\system\\data\\巡检记录.xls`).

Protocol:
  - `--describe`: print JSON `{"tools": [...]}` for ToolGatewayServer auto-discovery (`qms_patrol`).
  - stdin -> stdout: read one JSON request injected by ToolGatewayServer and print one JSON result.
"""

from __future__ import annotations

import importlib
import json
import ntpath
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._common import (  # noqa: E402
    decode_ps_bytes as _shared_decode_ps_bytes,
    mint_adapter_preview_token as _shared_mint_preview_token,
    payload_digest as _shared_payload_digest,
    verify_adapter_preview_header as _shared_verify_preview_header,
    verify_and_consume_adapter_token as _shared_verify_and_consume_token,
)
from adapters._tool_compat import (  # noqa: E402
    is_reparse_or_symlink as _shared_is_reparse_or_symlink,
)
from adapters.qms._qms_common import (  # noqa: E402
    require_dm_only as _shared_require_dm_only,
    resolve_qms_operator as _shared_resolve_qms_operator,
    resolve_qms_state_path as _shared_resolve_qms_state_path,
)
from adapters.qms._template_validator import (  # noqa: E402
    TemplateValidationError,
    validate_inspection_invariants,
    validate_qms_attachment_file,
)

SERVICE_NAME = "qms_patrol"
PREVIEW_TTL_SEC = 300
PREVIEW_PREFIX = "ppat"

_SENTINEL_START = "NUVO_PATROL_JSON_START"
_SENTINEL_END = "NUVO_PATROL_JSON_END"

DEFAULT_DEPARTMENTS: tuple[str, ...] = ("二工段装配一", "二工段装配二", "三工段")
DEFAULT_PATROL_INSPECTORS: tuple[str, ...] = ("庄海燕", "王建", "蔡谓明", "马凌良")
ALLOWED_STATUS_MARKS: frozenset[str] = frozenset({"√", "×", "○"})
DEFAULT_ITEM_SUMMARY = "生产线有首件确认记录"

_FORBIDDEN_TEXT_CHARS = frozenset({"\x00"})
_FORBIDDEN_NOTE_CHARS = frozenset({"'", '"', "`", "$", "\\", "\x00"})
_ILLEGAL_FILENAME_RE = re.compile(r'[\\/:*?"<>|]')
_EXTENDED_WIN_PREFIXES = ("\\\\?\\", "\\\\.\\", "//?/", "//./")

# Exact 20 standard patrol items from official \\ZLGL\N-质量管理\system\data\巡检记录.xls (rows 7..26, index 1..20)
PATROL_ITEMS: tuple[str, ...] = (
    "生产线有首件确认记录",
    "装配工位上，生产线上的作业指导书完整、有效，操作工能正确按作业指导书进行操作。",
    "检验工位上，检测工具、设备齐备，状态良好，检验记录完整。",
    "焊接质量：虚焊、假焊、连焊、漏焊、多锡、少锡、烫伤现象，焊点光滑饱满。",
    "PCB板清洁：无明显助焊剂、松香、锡渣等异物。",
    "主材与电子元器件安装正确，无漏装、错装，线扎整齐。",
    "木箱包皮粘接牢固、平整，无明显褶皱、脱胶、划伤现象。",
    "面框结构装配到位、紧密，接缝平整，丝印清晰、端正、居中。",
    "木箱横档垂直、横档垂直、边角平整，无明显外裂现象",
    "产品老化合格，状态明显。",
    "产品内观（线路板、变压器、喇叭、线束等部件）安装固定牢固、可靠。",
    "不合格品单独放置，有明显标识。",
    "现场测量设备有校准标签，在有效期内，状态良好。",
    "产品外观：无明显磕碰、划伤、污渍等异常，螺钉紧固、到位、不漏打，标签内容正确、张贴规范、端正。",
    "包装材料干净、完整、印刷清晰、无污损，内容与实物相符。",
    "QC/QA标签与铭牌一致、正确，张贴规范，无倒贴、偏贴。",
    "产品包装正确，装箱产品型号与外箱一致，配件、说明书、干燥剂、保修卡等附件无漏放、错放。",
    "纸箱封箱严密、整齐、规范，无歪斜、漏封、起泡现象。",
    "条形码（客户贴纸）无脱胶、翘边、污染、文字模糊或无法扫描。",
    "产品条码及标签符合客户要求，箱麦正确，并按规定张贴到位。",
)

# Verified default inapplicable (○) 1-based item numbers per workshop from live \\ZLGL\N-质量管理\巡检记录 samples
DEFAULT_NA_ITEMS_BY_DEPT: dict[str, frozenset[int]] = {
    "二工段装配二": frozenset({4, 5, 10}),
    "三工段": frozenset({2, 7, 8, 9, 10, 14, 15, 16, 17, 18, 19, 20}),
    "二工段装配一": frozenset({7, 9, 10, 16, 17, 18, 19, 20}),
}


@dataclass
class AdapterError(Exception):
    code: str
    message: str
    details: dict[str, Any] | None = None

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def _powershell_bin() -> str:
    return str(os.environ.get("NUVO_POWERSHELL_BIN") or "powershell.exe").strip() or "powershell.exe"


def _ps_exec_script() -> Path:
    explicit = str(os.environ.get("NUVO_QMS_PATROL_PS_SCRIPT") or "").strip()
    if explicit:
        return Path(explicit)
    return Path(__file__).resolve().with_name("qms_patrol_exec.ps1")


def _qms_root() -> str:
    return str(os.environ.get("NUVO_QMS_ROOT") or r"D:\work\kustom-qms").strip()


def _qms_db_config_path() -> str:
    explicit = str(os.environ.get("NUVO_QMS_DB_CONFIG") or "").strip()
    if explicit:
        return explicit
    return str(Path(_qms_root()) / "qms-db.json")


def _qms_database() -> str:
    db = str(os.environ.get("NUVO_QMS_SQL_DB") or "NUVOSQL").strip() or "NUVOSQL"
    if db.upper() != "NUVOSQL":
        raise AdapterError("DATABASE_NOT_ALLOWED", f"Only NUVOSQL is allowed (got {db!r}).")
    return db


def _qms_audit_log_path() -> str:
    explicit = str(os.environ.get("NUVO_QMS_PATROL_AUDIT_LOG") or "").strip()
    if explicit:
        return explicit
    return str(Path(_qms_root()) / "qmsquery" / "_logs" / "patrol-write-audit.jsonl")


def _patrol_template_path() -> str:
    return str(
        os.environ.get("NUVO_QMS_PATROL_TEMPLATE")
        or r"\\ZLGL\N-质量管理\system\data\巡检记录.xls"
    ).strip()


def _patrol_dir() -> str:
    return str(
        os.environ.get("NUVO_QMS_PATROL_DIR")
        or r"\\ZLGL\N-质量管理\巡检记录"
    ).strip()


def _allowed_departments() -> tuple[str, ...]:
    raw = str(os.environ.get("NUVO_QMS_PATROL_DEPARTMENTS") or "").strip()
    if not raw:
        return DEFAULT_DEPARTMENTS
    parts = [p.strip() for p in re.split(r"[,;，；]", raw) if p.strip()]
    return tuple(parts) if parts else DEFAULT_DEPARTMENTS


def _allowed_inspectors() -> tuple[str, ...]:
    raw = str(os.environ.get("NUVO_QMS_PATROL_INSPECTORS") or "").strip()
    if not raw:
        return DEFAULT_PATROL_INSPECTORS
    parts = [p.strip() for p in re.split(r"[,;，；]", raw) if p.strip()]
    return tuple(parts) if parts else DEFAULT_PATROL_INSPECTORS


def _caller_lane_inbox_dir(caller: dict[str, Any] | None) -> Path | None:
    """Return validated ``<lane_dir>/inbox`` path from ``caller``, or None if absent/unsafe."""
    if not isinstance(caller, dict):
        return None
    raw_lane = caller.get("lane_dir")
    if not isinstance(raw_lane, str):
        return None
    lane_s = raw_lane.strip()
    if not lane_s:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in {"\r", "\n"} for ch in lane_s):
        return None
    slash_norm = lane_s.replace("/", "\\")
    if slash_norm.startswith(("\\\\?\\", "\\\\.\\")):
        return None
    if ".." in [p for p in re.split(r"[\\/]+", lane_s) if p]:
        return None
    if re.match(r"^[A-Za-z]:[\\/]", lane_s):
        norm = ntpath.normpath(slash_norm)
        _, tail = ntpath.splitdrive(norm)
        if not tail.strip("\\"):
            return None
        return Path(ntpath.join(norm, "inbox"))
    if lane_s.startswith("/") and not lane_s.startswith("//"):
        if os.name == "nt":
            return None
        norm = os.path.normpath(lane_s)
        if norm == "/":
            return None
        return Path(norm) / "inbox"
    return None


def _check_no_reparse_within(raw_path: str, base_dir: Path) -> bool:
    """Return True iff lane_dir, inbox root, and every segment down to raw_path are non-symlink/reparse."""
    if _shared_is_reparse_or_symlink(base_dir.parent) or _shared_is_reparse_or_symlink(base_dir):
        return False
    try:
        base_resolved = base_dir.resolve(strict=True)
    except OSError:
        return False
    base_norm = _normalize_lexical_path(str(base_resolved))
    cur = Path(os.path.abspath(raw_path))
    while True:
        if _shared_is_reparse_or_symlink(cur):
            return False
        try:
            cur_resolved = cur.resolve(strict=True)
        except OSError:
            return False
        cur_norm = _normalize_lexical_path(str(cur_resolved))
        if cur_norm == base_norm:
            return True
        if not _is_within_lexical_dir(cur_norm, base_norm):
            return False
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def _allowed_source_dirs(caller: dict[str, Any] | None = None) -> tuple[str, ...]:
    raw = str(os.environ.get("NUVO_QMS_ALLOWED_PATROL_DIRS") or "").strip()
    if raw:
        parts = [p.strip() for p in raw.split(";") if p.strip()]
    else:
        parts = [
            r"D:\work\erp-pilot\robot-inbox",
            r"D:\work\erp-pilot\uploads",
            r"\\ZLGL\N-质量管理\巡检记录",
            r"\\ZLGL\N-质量管理\system\data",
        ]
    lane_inbox = _caller_lane_inbox_dir(caller)
    if lane_inbox is not None:
        parts.append(str(lane_inbox))
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        key = p.lower()
        if key not in seen:
            seen.add(key)
            out.append(p)
    return tuple(out)


def _replay_store_path() -> Path:
    return _shared_resolve_qms_state_path(
        "nuvo_qms_patrol_used_tokens.sqlite3",
        env_override="NUVO_QMS_PATROL_REPLAY_DB",
    )


def resolve_qms_inspector_name(caller: dict[str, Any]) -> str:
    _raw, canonical = _shared_resolve_qms_operator(caller)
    if not canonical:
        raise AdapterError(
            "CALLER_IDENTITY_MISSING",
            "Caller has no bound QMS account (`caller.accounts.qms`); cannot determine patrol inspector.",
        )
    return canonical


def _check_inspector_allowed(inspector: str) -> None:
    allowed = _allowed_inspectors()
    if inspector not in allowed:
        raise AdapterError(
            "INSPECTOR_NOT_ALLOWED",
            f"当前账号 ({inspector}) 不在巡检记录录入授权名单 ({', '.join(allowed)}) 中。",
            details={"inspector": inspector, "allowed": list(allowed)},
        )


def _validate_bool(name: str, val: Any, *, default: bool = False) -> bool:
    if val is None:
        return default
    if not isinstance(val, bool):
        raise AdapterError("INVALID_ARG", f"{name} must be a boolean (true/false), got {type(val).__name__}.")
    return val


def _validate_int(name: str, val: Any, *, min_val: int | None = None, max_val: int | None = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise AdapterError("INVALID_ARG", f"{name} must be an integer.")
    if min_val is not None and val < min_val:
        raise AdapterError("INVALID_ARG", f"{name} must be >= {min_val}.")
    if max_val is not None and val > max_val:
        raise AdapterError("INVALID_ARG", f"{name} must be <= {max_val}.")
    return val


def _validate_ymd(name: str, val: Any, *, required: bool) -> str:
    if val is None or str(val).strip() == "":
        if required:
            raise AdapterError("INVALID_ARG", f"{name} is required (YYYY-MM-DD).")
        return ""
    s = str(val).strip()
    # Accept YY/MM/DD, YYYY/MM/DD, YYYY-MM-DD, YYYY.MM.DD, YYYY年M月D日
    if re.fullmatch(r"\d{2}/\d{1,2}/\d{1,2}", s):
        yy, mm, dd = (int(x) for x in s.split("/"))
        s = f"{2000 + yy:04d}-{mm:02d}-{dd:02d}"
    elif re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", s):
        yyyy, mm, dd = (int(x) for x in s.split("/"))
        s = f"{yyyy:04d}-{mm:02d}-{dd:02d}"
    elif re.fullmatch(r"\d{4}\.\d{1,2}\.\d{1,2}", s):
        yyyy, mm, dd = (int(x) for x in s.split("."))
        s = f"{yyyy:04d}-{mm:02d}-{dd:02d}"
    elif m_cn := re.fullmatch(r"(\d{4})年(\d{1,2})月(\d{1,2})日?", s):
        yyyy, mm, dd = int(m_cn.group(1)), int(m_cn.group(2)), int(m_cn.group(3))
        s = f"{yyyy:04d}-{mm:02d}-{dd:02d}"
    elif m_dt := re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?", s):
        s = m_dt.group(1)
    try:
        dt = datetime.strptime(s, "%Y-%m-%d")
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", f"{name} must be a valid YYYY-MM-DD date, got {val!r}.") from exc
    if not (1753 <= dt.year <= 9999):
        raise AdapterError("INVALID_ARG", f"{name} year must be between 1753 and 9999, got {dt.year}.")
    return dt.strftime("%Y-%m-%d")


def _validate_clean_text(name: str, val: Any, *, required: bool = False, max_len: int = 200, default: str = "") -> str:
    if val is None:
        if required:
            raise AdapterError("INVALID_ARG", f"{name} is required.")
        return default
    s = str(val).strip()
    if not s:
        if required:
            raise AdapterError("INVALID_ARG", f"{name} cannot be empty.")
        return default
    if any(ch in _FORBIDDEN_TEXT_CHARS for ch in s):
        raise AdapterError("INVALID_ARG", f"{name} contains forbidden control characters.")
    if len(s) > max_len:
        raise AdapterError("INVALID_ARG", f"{name} exceeds max length {max_len}.")
    return s


def _validate_department(dept: str) -> str:
    d = _validate_clean_text("department", dept, required=True, max_len=50)
    if _ILLEGAL_FILENAME_RE.search(d) or ".." in d:
        raise AdapterError("INVALID_ARG", f"department contains illegal filename characters: {d!r}")
    allowed = _allowed_departments()
    if d not in allowed:
        raise AdapterError(
            "DEPARTMENT_NOT_ALLOWED",
            f"受检部门 {d!r} 不在允许列表 ({', '.join(allowed)}) 中。",
            details={"department": d, "allowed": list(allowed)},
        )
    return d


def _validate_note(val: Any) -> str:
    s = _validate_clean_text("note", val, required=True, max_len=200)
    if len(s) < 4:
        raise AdapterError("INVALID_ARG", "Formal commit requires a descriptive `note` (>= 4 characters).")
    if any(ch in _FORBIDDEN_NOTE_CHARS for ch in s):
        raise AdapterError("INVALID_ARG", "note contains forbidden characters.")
    return s


def _mint_preview_token(*, caller: dict[str, Any], inspector: str, payload: dict[str, Any]) -> tuple[str, int]:
    canonical = {
        "service": SERVICE_NAME,
        "action": "create",
        "principal": str(caller.get("principal") or ""),
        "contact_id": str(caller.get("contact_id") or ""),
        "inspector": inspector,
        "payload": payload,
    }
    digest = _shared_payload_digest(canonical)
    return _shared_mint_preview_token(
        prefix=PREVIEW_PREFIX,
        digest=digest,
        ttl_sec=PREVIEW_TTL_SEC,
        error_cls=lambda code, msg: AdapterError(code, msg),
    )


def _verify_preview_header(token: str) -> None:
    _shared_verify_preview_header(
        token,
        expected_prefix=PREVIEW_PREFIX,
        error_cls=lambda code, msg: AdapterError(code, msg),
    )


def _verify_and_consume_preview_token(
    token: str,
    *,
    caller: dict[str, Any],
    inspector: str,
    payload: dict[str, Any],
) -> None:
    canonical = {
        "service": SERVICE_NAME,
        "action": "create",
        "principal": str(caller.get("principal") or ""),
        "contact_id": str(caller.get("contact_id") or ""),
        "inspector": inspector,
        "payload": payload,
    }
    digest = _shared_payload_digest(canonical)
    _shared_verify_and_consume_token(
        token,
        expected_prefix=PREVIEW_PREFIX,
        expected_digest=digest,
        store_path=_replay_store_path(),
        error_cls=lambda code, msg: AdapterError(code, msg),
    )


def _is_windows_style_path(p: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", p)) or p.startswith(("\\\\", "//"))


def _normalize_lexical_path(p: str) -> str:
    if _is_windows_style_path(p):
        norm = ntpath.normpath(p.replace("/", "\\"))
        return norm.lower().rstrip("\\")
    return os.path.normpath(p).rstrip("/")


def _is_within_lexical_dir(candidate_norm: str, base_norm: str) -> bool:
    if candidate_norm == base_norm:
        return True
    sep = "\\" if _is_windows_style_path(base_norm) else os.sep
    return candidate_norm.startswith(base_norm + sep)


def _check_path_safety_raw(raw: str, label: str) -> str:
    s = str(raw or "").strip()
    if not s:
        raise AdapterError("INVALID_ARG", f"{label} cannot be empty.")
    if any(ch in s for ch in ("\x00", "\r", "\n")):
        raise AdapterError("INVALID_ARG", f"{label} contains forbidden control characters.")
    if s.replace("/", "\\").startswith(_EXTENDED_WIN_PREFIXES):
        raise AdapterError("SOURCE_FILE_NOT_ALLOWED", f"{label} extended/device path prefix is not allowed.")
    return s


def resolve_allowed_source_file(raw_path: str, caller: dict[str, Any] | None = None) -> Path:
    """Two-stage containment check (lexical pre-check before touching FS, then resolve(strict=True))."""
    s = _check_path_safety_raw(raw_path, "source_file")
    if not s.lower().endswith((".xls", ".xlsx")):
        raise AdapterError("INVALID_ARG", "source_file must be a .xls or .xlsx spreadsheet.")

    static_dirs = _allowed_source_dirs()
    allowed_dirs = _allowed_source_dirs(caller)
    lane_inbox = _caller_lane_inbox_dir(caller)
    cand_lex = _normalize_lexical_path(s)
    matched_static_lex = any(_is_within_lexical_dir(cand_lex, _normalize_lexical_path(base)) for base in static_dirs)
    matched_lane_lex = lane_inbox is not None and _is_within_lexical_dir(cand_lex, _normalize_lexical_path(str(lane_inbox)))
    if not matched_static_lex and not matched_lane_lex:
        raise AdapterError(
            "SOURCE_FILE_NOT_ALLOWED",
            f"source_file {s!r} is outside allowed directories.",
            details={"allowed_dirs": list(allowed_dirs)},
        )

    if not matched_static_lex and lane_inbox is not None:
        if ".." in [p for p in re.split(r"[\\/]+", s) if p] or (
            _shared_is_reparse_or_symlink(lane_inbox.parent) or _shared_is_reparse_or_symlink(lane_inbox)
        ):
            raise AdapterError(
                "SOURCE_FILE_NOT_ALLOWED",
                f"source_file escapes lane inbox via traversal or symlink/reparse point: {s!r}",
                details={"allowed_dirs": list(allowed_dirs)},
            )

    try:
        resolved = Path(s).resolve(strict=True)
    except OSError as exc:
        raise AdapterError("SOURCE_FILE_NOT_FOUND", f"source_file not found or unreadable: {s}") from exc

    if not resolved.is_file():
        raise AdapterError("SOURCE_FILE_NOT_FOUND", f"source_file is not a regular file: {s}")

    resolved_matched = False
    for base in static_dirs:
        try:
            base_resolved = Path(base).resolve(strict=False)
            resolved.relative_to(base_resolved)
            resolved_matched = True
            break
        except ValueError:
            continue
        except OSError:
            continue

    if (
        not resolved_matched
        and lane_inbox is not None
        and ".." not in [p for p in re.split(r"[\\/]+", s) if p]
        and _check_no_reparse_within(s, lane_inbox)
    ):
        try:
            lane_resolved = lane_inbox.resolve(strict=True)
            resolved.relative_to(lane_resolved)
            resolved_matched = True
        except (ValueError, OSError):
            pass

    if not resolved_matched:
        raise AdapterError(
            "SOURCE_FILE_NOT_ALLOWED",
            f"Resolved target of source_file escapes allowed directories (symlink/junction blocked): {s!r}",
            details={"allowed_dirs": list(allowed_dirs)},
        )
    return resolved


def resolve_patrol_share_xls(link_name: str) -> Path:
    """Safely resolve a DB `链接名` strictly as a direct child `.xls`/`.xlsx` under `_patrol_dir()`."""
    name = _check_path_safety_raw(link_name, "link_name")
    if _ILLEGAL_FILENAME_RE.search(name) or ".." in name:
        raise AdapterError("UNSAFE_LINK_NAME", f"Unsafe 链接名 in DB record: {name!r}")
    if not name.lower().endswith((".xls", ".xlsx")):
        raise AdapterError("UNSAFE_LINK_NAME", f"Unsupported file extension in 链接名: {name!r}")
    base = Path(_patrol_dir())
    candidate = base / name
    try:
        resolved = candidate.resolve(strict=True)
        base_resolved = base.resolve(strict=False)
        resolved.relative_to(base_resolved)
    except (OSError, ValueError) as exc:
        raise AdapterError("XLS_NOT_ACCESSIBLE", f"Patrol spreadsheet not accessible under patrol_dir: {name!r}") from exc
    if not resolved.is_file():
        raise AdapterError("XLS_NOT_ACCESSIBLE", f"Patrol spreadsheet is not a file: {name!r}")
    return resolved


def _parse_excel_date_cell(val: Any, datemode: int = 0, *, field_name: str = "date") -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        if not (1753 <= val.year <= 9999):
            raise AdapterError("INVALID_EXCEL_DATE", f"{field_name} year out of range: {val.year}")
        return val.strftime("%Y-%m-%d")
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
        if val > 2958465:
            raise AdapterError("INVALID_EXCEL_DATE", f"{field_name} Excel serial out of range: {val!r}")
        try:
            xlrd: Any = importlib.import_module("xlrd")

            tup = xlrd.xldate_as_tuple(val, datemode)
            return f"{tup[0]:04d}-{tup[1]:02d}-{tup[2]:02d}"
        except Exception:
            base = datetime(1904, 1, 1) if datemode == 1 else datetime(1899, 12, 30)
            dt = base + timedelta(days=int(val))
            return dt.strftime("%Y-%m-%d")
    s = str(val).strip()
    if not s or s == "/":
        return ""
    return _validate_ymd(field_name, s, required=False)


def _normalize_mark(raw: Any, *, allow_blank: bool = False) -> str:
    s = str(raw or "").strip()
    if s == "":
        if allow_blank:
            return ""
        raise AdapterError("INVALID_STATUS_MARK", "Blank inspection mark is not allowed; expected one of √, ×, ○.")
    if s in ALLOWED_STATUS_MARKS:
        return s
    if s in {"✓", "✔", "V", "v", "OK", "ok"}:
        return "√"
    if s in {"X", "x", "✗", "✘", "NG", "ng"}:
        return "×"
    if s in {"/", "-", "O", "o", "0", "N/A", "n/a", "不适用"}:
        return "○"
    raise AdapterError("INVALID_STATUS_MARK", f"Unsupported inspection mark {raw!r}; expected one of √, ×, ○.")


def _validate_patrol_sheet_structure(nrows: int, ncols: int, first_item_label: str) -> None:
    if nrows < 26 or ncols < 8:
        raise AdapterError(
            "INVALID_PATROL_TEMPLATE",
            f"Spreadsheet shape ({nrows}x{ncols}) does not match QMS 生产现场巡检记录 (expected >= 26x8).",
        )
    if "首件" not in first_item_label and "生产线" not in first_item_label:
        raise AdapterError(
            "INVALID_PATROL_TEMPLATE",
            f"Spreadsheet cell A7 ({first_item_label!r}) does not match standard 生产现场巡检记录 item #1.",
        )


def parse_patrol_spreadsheet(path: Path) -> dict[str, Any]:
    """Parse an existing QMS 生产现场巡检记录 `.xls` or `.xlsx` file into normalized fields."""
    try:
        validate_qms_attachment_file(
            path,
            allowed_exts=(".xls", ".xlsx"),
            min_bytes=1,
            check_ole_or_zip=True,
        )
    except TemplateValidationError as exc:
        raise AdapterError(
            "INVALID_PATROL_TEMPLATE",
            exc.message,
            details={**exc.details, "validation_code": exc.code},
        ) from exc
    suffix = path.suffix.lower()
    datemode = 0

    if suffix == ".xls":
        try:
            xlrd_mod: Any = importlib.import_module("xlrd")
        except ImportError as exc:
            raise AdapterError("MISSING_DEPENDENCY", "xlrd is required to parse .xls patrol files.") from exc
        wb = None
        try:
            wb = xlrd_mod.open_workbook(str(path))
            datemode = wb.datemode
            sh = wb.sheet_by_index(0)
            nrows, ncols = sh.nrows, sh.ncols

            def _cell_xls(r: int, c: int) -> Any:
                return sh.cell_value(r, c) if r < nrows and c < ncols else ""

            return _extract_patrol_cells(_cell_xls, nrows, ncols, datemode)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(
                "INVALID_PATROL_TEMPLATE",
                f"Failed to parse .xls patrol file {path.name!r}: {exc}",
                details={"path": str(path), "ext": suffix, "parser": "xlrd"},
            ) from exc
        finally:
            if wb is not None:
                wb.release_resources()

    try:
        openpyxl_mod: Any = importlib.import_module("openpyxl")
    except ImportError as exc:
        raise AdapterError("MISSING_DEPENDENCY", "openpyxl is required to parse .xlsx patrol files.") from exc
    wb_x = None
    try:
        wb_x = openpyxl_mod.load_workbook(str(path), data_only=True, read_only=True)
        ws = wb_x.worksheets[0]
        grid = [list(row) for row in ws.iter_rows(min_row=1, max_row=33, min_col=1, max_col=9, values_only=True)]
        nrows = len(grid)
        ncols = max((len(r) for r in grid), default=0)

        def _cell_xlsx(r: int, c: int) -> Any:
            return grid[r][c] if r < len(grid) and c < len(grid[r]) else ""

        return _extract_patrol_cells(_cell_xlsx, nrows, ncols, datemode)
    except AdapterError:
        raise
    except Exception as exc:
        raise AdapterError(
            "INVALID_PATROL_TEMPLATE",
            f"Failed to parse .xlsx patrol file {path.name!r}: {exc}",
            details={"path": str(path), "ext": suffix, "parser": "openpyxl"},
        ) from exc
    finally:
        if wb_x is not None:
            wb_x.close()


def _extract_patrol_cells(cell_fn: Any, nrows: int, ncols: int, datemode: int) -> dict[str, Any]:
    _validate_patrol_sheet_structure(nrows, ncols, str(cell_fn(6, 0) or "").strip())

    department = _validate_clean_text("source.department", cell_fn(0, 0), required=False, max_len=50)
    patrol_no = _validate_clean_text("source.patrol_no", cell_fn(1, 1), required=False, max_len=50)
    inspector = _validate_clean_text("source.inspector", cell_fn(1, 5), required=False, max_len=50)
    patrol_date = _parse_excel_date_cell(cell_fn(1, 8), datemode, field_name="source.patrol_date")
    models = [
        _validate_clean_text(f"source.models[{i}]", cell_fn(5, 3 + i), required=False, max_len=50)
        for i in range(4)
    ]

    items: list[dict[str, Any]] = []
    for idx in range(20):
        row_idx = 6 + idx
        results = [_normalize_mark(cell_fn(row_idx, 3 + s), allow_blank=True) for s in range(4)]
        note_raw = _validate_clean_text(f"source.items[{idx + 1}].note", cell_fn(row_idx, 7), required=False, max_len=500, default="/")
        items.append({
            "index": idx + 1,
            "name": PATROL_ITEMS[idx],
            "results": results,
            "note": note_raw or "/",
        })

    dept_opinion = _validate_clean_text("source.dept_opinion", cell_fn(27, 0), required=False, max_len=500, default="/")
    verify_result = _validate_clean_text("source.verify_result", cell_fn(27, 5), required=False, max_len=500, default="/")
    dept_signer = _validate_clean_text("source.dept_signer", cell_fn(31, 1), required=False, max_len=50, default="/")
    dept_sign_date = _parse_excel_date_cell(cell_fn(31, 3), datemode, field_name="source.dept_sign_date")
    raw_vs = cell_fn(31, 6)
    verify_signer = (
        " / "
        if raw_vs is None or str(raw_vs).strip() in {"", "/"}
        else _validate_clean_text("source.verify_signer", raw_vs, required=False, max_len=50, default=" / ")
    )
    verify_date = _parse_excel_date_cell(cell_fn(31, 8), datemode, field_name="source.verify_date")

    return {
        "department": department,
        "source_patrol_no": patrol_no,
        "source_inspector": inspector,
        "patrol_date": patrol_date,
        "models": models,
        "items": items,
        "dept_opinion": dept_opinion,
        "dept_signer": dept_signer,
        "dept_sign_date": dept_sign_date,
        "verify_result": verify_result,
        "verify_signer": verify_signer,
        "verify_date": verify_date,
    }


def build_default_items(department: str) -> list[dict[str, Any]]:
    na_set = DEFAULT_NA_ITEMS_BY_DEPT.get(department, frozenset())
    items: list[dict[str, Any]] = []
    for idx, name in enumerate(PATROL_ITEMS, start=1):
        mark = "○" if idx in na_set else "√"
        items.append({
            "index": idx,
            "name": name,
            "results": [mark, mark, mark, mark],
            "note": "/",
        })
    return items


def _normalize_models(raw_models: Any, fallback: list[str] | None = None) -> list[str]:
    if raw_models is None:
        if fallback is not None:
            out = [
                _validate_clean_text(f"models[{i}]", fallback[i] if i < len(fallback) else "", required=False, max_len=50)
                for i in range(4)
            ]
            return out
        return ["", "", "", ""]
    if isinstance(raw_models, str):
        m = _validate_clean_text("models", raw_models, required=False, max_len=50)
        return [m, m, m, m] if m else ["", "", "", ""]
    if isinstance(raw_models, list):
        cleaned = [
            _validate_clean_text(f"models[{i}]", item, required=False, max_len=50)
            for i, item in enumerate(raw_models)
        ]
        if len(cleaned) == 0:
            return ["", "", "", ""]
        if len(cleaned) == 1:
            return [cleaned[0]] * 4
        if len(cleaned) == 4:
            return cleaned
        raise AdapterError(
            "INVALID_ARG",
            f"models list must have 1 item (applied to all 4 time slots) or exactly 4 items for the 4 time slots [8:30-10:00, 10:00-11:30, 13:00-15:00, 15:00-17:00]; got {len(cleaned)}.",
        )
    raise AdapterError("INVALID_ARG", "models must be a string or an array of 1 or 4 strings.")


def _apply_item_overrides(items: list[dict[str, Any]], raw_overrides: Any) -> None:
    if raw_overrides is None:
        return
    if not isinstance(raw_overrides, list):
        raise AdapterError("INVALID_ARG", "item_overrides must be an array of objects.")
    for pos, ov in enumerate(raw_overrides):
        if not isinstance(ov, dict):
            raise AdapterError("INVALID_ARG", f"item_overrides[{pos}] must be an object.")
        idx = _validate_int(f"item_overrides[{pos}].item_index", ov.get("item_index"), min_val=1, max_val=20)
        target = items[idx - 1]

        if "results" in ov and ov["results"] is not None:
            res_list = ov["results"]
            if not isinstance(res_list, list) or len(res_list) != 4:
                raise AdapterError("INVALID_ARG", f"item_overrides[{pos}].results must be a 4-element array.")
            target["results"] = [_normalize_mark(m) for m in res_list]
        elif "status" in ov and ov["status"] is not None:
            mark = _normalize_mark(ov["status"])
            if "slots" in ov and ov["slots"] is not None:
                slots = ov["slots"]
                if not isinstance(slots, list) or len(slots) == 0:
                    raise AdapterError("INVALID_ARG", f"item_overrides[{pos}].slots must be a non-empty array of integers (1..4).")
                new_res = list(target["results"])
                for s in slots:
                    si = _validate_int(f"item_overrides[{pos}].slots", s, min_val=1, max_val=4)
                    new_res[si - 1] = mark
                target["results"] = new_res
            else:
                target["results"] = [mark, mark, mark, mark]

        if "note" in ov and ov["note"] is not None:
            target["note"] = _validate_clean_text(f"item_overrides[{pos}].note", ov["note"], required=False, max_len=500, default="/") or "/"


def _derive_anomaly_summary(items: list[dict[str, Any]], explicit_anomaly: Any) -> str:
    if explicit_anomaly is not None and str(explicit_anomaly).strip() != "":
        return _validate_clean_text("anomaly_text", explicit_anomaly, required=False, max_len=2000, default="")
    parts: list[str] = []
    for it in items:
        n = str(it.get("note") or "").strip()
        if n and n != "/":
            parts.append(n)
    joined = "；".join(parts)
    if len(joined) > 2000:
        raise AdapterError("INVALID_ARG", f"Combined anomaly notes exceed max length 2000 ({len(joined)} chars).")
    return joined


def build_patrol_plan(
    args: dict[str, Any],
    inspector: str,
    caller: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Build normalized patrol payload + operator warnings from either source_file or structured args."""
    warnings: list[str] = []

    if args.get("inspector") is not None and str(args.get("inspector")).strip() != "":
        req_insp = _validate_clean_text("inspector", args.get("inspector"), required=True, max_len=50)
        if req_insp != inspector:
            raise AdapterError(
                "INSPECTOR_MISMATCH",
                f"巡检员不可代签或伪造：当前登录账号为 {inspector}，不能指定为 {req_insp}。",
                details={"caller_inspector": inspector, "requested_inspector": req_insp},
            )

    parsed_src: dict[str, Any] | None = None
    source_file_str = str(args.get("source_file") or "").strip()
    if source_file_str:
        src_path = resolve_allowed_source_file(source_file_str, caller=caller)
        parsed_src = parse_patrol_spreadsheet(src_path)
        src_insp = str(parsed_src.get("source_inspector") or "")
        if src_insp and src_insp != inspector:
            warnings.append(f"源文件原巡检员为 {src_insp}，入库时将统一按当前登录身份登记为 {inspector}。")

    dept_raw = args.get("department")
    if dept_raw is None or str(dept_raw).strip() == "":
        dept_raw = parsed_src["department"] if parsed_src else ""
    department = _validate_department(str(dept_raw))

    date_raw = args.get("patrol_date")
    if date_raw is None or str(date_raw).strip() == "":
        date_raw = parsed_src["patrol_date"] if parsed_src else ""
    patrol_date = _validate_ymd("patrol_date", date_raw, required=True)

    models = _normalize_models(
        args.get("models"),
        fallback=parsed_src["models"] if parsed_src else None,
    )

    reset_items = _validate_bool("reset_items_to_department_default", args.get("reset_items_to_department_default"), default=False)
    if parsed_src and not reset_items:
        items = [
            {
                "index": it["index"],
                "name": it["name"],
                "results": list(it["results"]),
                "note": str(it["note"]),
            }
            for it in parsed_src["items"]
        ]
    else:
        items = build_default_items(department)

    _apply_item_overrides(items, args.get("item_overrides"))
    anomaly_text = _derive_anomaly_summary(items, args.get("anomaly_text"))

    ok_marks = sum(1 for it in items for m in it["results"] if m == "√")
    ng_marks = sum(1 for it in items for m in it["results"] if m == "×")
    patrol_verdict = "不合格" if ng_marks > 0 else "合格"
    try:
        validate_inspection_invariants(
            result=patrol_verdict,
            sample_qty=ok_marks + ng_marks,
            pass_qty=ok_marks,
            fail_qty=ng_marks,
        )
    except TemplateValidationError as exc:
        raise AdapterError(
            "INVALID_ARG",
            exc.message,
            details={**exc.details, "validation_code": exc.code},
        ) from exc

    raw_explicit_anomaly = args.get("anomaly_text")
    if raw_explicit_anomaly is None and parsed_src and not reset_items:
        raw_explicit_anomaly = parsed_src.get("anomaly_text")
    explicit_anomaly_clean = str(raw_explicit_anomaly or "").strip()
    has_explicit_anomaly = explicit_anomaly_clean not in ("", "/", "-")
    unexplained_ng = [
        it for it in items
        if "×" in it["results"] and str(it.get("note") or "").strip() in ("", "/", "-")
    ]
    if unexplained_ng and not has_explicit_anomaly:
        ng_desc = "、".join(f"第{it['index']}项({it['name']})" for it in unexplained_ng)
        raise AdapterError(
            "INVALID_ARG",
            f"巡检项 {ng_desc} 标记了不合格（×），但缺少说明：请为不合格项填写 item_overrides[].note 或提供 anomaly_text。",
            details={
                "validation_code": "MISSING_PATROL_ANOMALY_NOTE",
                "unexplained_ng_items": [it["index"] for it in unexplained_ng],
            },
        )

    dept_opinion = _validate_clean_text(
        "dept_opinion",
        args.get("dept_opinion") if args.get("dept_opinion") is not None else (parsed_src["dept_opinion"] if parsed_src else "/"),
        max_len=500,
        default="/",
    )
    dept_signer = _validate_clean_text(
        "dept_signer",
        args.get("dept_signer") if args.get("dept_signer") is not None else (parsed_src["dept_signer"] if parsed_src else "/"),
        max_len=50,
        default="/",
    )
    dept_sign_date = _validate_ymd(
        "dept_sign_date",
        args.get("dept_sign_date") if args.get("dept_sign_date") is not None else (parsed_src["dept_sign_date"] if parsed_src else ""),
        required=False,
    )
    verify_result = _validate_clean_text(
        "verify_result",
        args.get("verify_result") if args.get("verify_result") is not None else (parsed_src["verify_result"] if parsed_src else "/"),
        max_len=500,
        default="/",
    )
    raw_verify_signer = args.get("verify_signer") if args.get("verify_signer") is not None else (parsed_src["verify_signer"] if parsed_src else " / ")
    if raw_verify_signer is None or str(raw_verify_signer).strip() in {"", "/"}:
        verify_signer = " / "
    else:
        verify_signer = _validate_clean_text("verify_signer", raw_verify_signer, max_len=50, default=" / ")
    verify_date = _validate_ymd(
        "verify_date",
        args.get("verify_date") if args.get("verify_date") is not None else (parsed_src["verify_date"] if parsed_src else ""),
        required=False,
    )

    if parsed_src and any(
        x not in {"", "/", " / "}
        for x in (dept_opinion, dept_signer, dept_sign_date, verify_result, verify_signer, verify_date)
    ):
        warnings.append("已沿用源文件中的责任部门处理意见/签名或验证记录；如为全新巡检请核对或传 \"/\" 清空。")

    plan: dict[str, Any] = {
        "department": department,
        "inspector": inspector,
        "patrol_date": patrol_date,
        "item_summary": DEFAULT_ITEM_SUMMARY,
        "models": models,
        "items": items,
        "anomaly_text": anomaly_text,
        "dept_opinion": dept_opinion,
        "dept_signer": dept_signer,
        "dept_sign_date": dept_sign_date,
        "verify_result": verify_result,
        "verify_signer": verify_signer,
        "verify_date": verify_date,
        "source_file": source_file_str,
        "source_inspector": str(parsed_src.get("source_inspector") or "") if parsed_src else "",
    }
    return plan, warnings


def _summarize_items(items: list[dict[str, Any]]) -> dict[str, Any]:
    ok_items = 0
    na_items = 0
    ng_items: list[dict[str, Any]] = []
    noted_items: list[dict[str, Any]] = []
    for it in items:
        res = it["results"]
        if "×" in res:
            ng_items.append({"index": it["index"], "name": it["name"], "results": res, "note": it["note"]})
        elif all(m == "○" for m in res):
            na_items += 1
        else:
            ok_items += 1
        if it["note"] not in {"", "/"}:
            noted_items.append({"index": it["index"], "name": it["name"], "note": it["note"]})
    return {
        "total_items": len(items),
        "pass_items": ok_items,
        "na_items": na_items,
        "ng_items": ng_items,
        "noted_items": noted_items,
    }


def run_powershell_stdin(script_path: Path, payload: dict[str, Any], *, timeout_sec: float = 90.0) -> tuple[int, str, str]:
    cmd = [
        _powershell_bin(),
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
    ]
    stdin_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout_sec,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdapterError(
            "QMS_EXEC_TIMEOUT",
            f"qms_patrol_exec.ps1 timed out after {timeout_sec:.0f}s.",
            details={"timeout_sec": timeout_sec},
        ) from exc
    return proc.returncode, _shared_decode_ps_bytes(proc.stdout), _shared_decode_ps_bytes(proc.stderr)


def parse_framed_ps_json(stdout: str, stderr: str, rc: int) -> dict[str, Any]:
    for line in stdout.splitlines():
        text = line.strip()
        if _SENTINEL_START not in text:
            continue
        start = text.index(_SENTINEL_START) + len(_SENTINEL_START)
        if not text.endswith(_SENTINEL_END):
            raise AdapterError(
                "QMS_PS_PARSE_ERROR",
                f"Truncated JSON frame from qms_patrol_exec.ps1: {text[:160]!r}",
            )
        json_str = text[start : -len(_SENTINEL_END)]
        try:
            parsed = json.loads(json_str)
        except json.JSONDecodeError as exc:
            raise AdapterError("QMS_PS_PARSE_ERROR", f"Malformed JSON frame: {exc}") from exc
        if not isinstance(parsed, dict):
            raise AdapterError("QMS_PS_PARSE_ERROR", "Expected JSON object from qms_patrol_exec.ps1")
        if parsed.get("ok") is True and rc == 0:
            return parsed
        raise AdapterError(
            str(parsed.get("error_code") or "QMS_EXEC_FAILED"),
            str(parsed.get("error") or f"qms_patrol_exec.ps1 failed (exit code {rc})."),
            details=parsed.get("details") if isinstance(parsed.get("details"), dict) else {},
        )
    combined = "\n".join(x for x in (stdout, stderr) if x).strip()
    raise AdapterError(
        "QMS_EXEC_FAILED",
        combined[:500] or f"qms_patrol_exec.ps1 exited with code {rc} without framed JSON output.",
    )


def _invoke_ps(payload: dict[str, Any], *, timeout_sec: float = 90.0) -> dict[str, Any]:
    script = _ps_exec_script()
    if not script.exists():
        raise AdapterError("QMS_SCRIPT_MISSING", f"qms_patrol_exec.ps1 not found at {script}")
    req = dict(payload)
    req.setdefault("config", _qms_db_config_path())
    req.setdefault("database", _qms_database())
    req.setdefault("audit_log_path", _qms_audit_log_path())
    req.setdefault("template_path", _patrol_template_path())
    req.setdefault("patrol_dir", _patrol_dir())
    rc, out, err = run_powershell_stdin(script, req, timeout_sec=timeout_sec)
    return parse_framed_ps_json(out, err, rc)


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "qms_patrol_lookup",
                "action": "lookup",
                "lock": "qms_read",
                "description": (
                    "只读查询 QMS 生产现场巡检记录（NUVOSQL.dbo.质量巡检记录），"
                    "可按单号名(XJ...)、日期范围、受检部门、巡检员、机型筛选，并返回当月或指定月份下一个可用 XJ 单号。"
                    "可选 include_xls=true 同时解析首条命中记录对应的 \\\\ZLGL\\N-质量管理\\巡检记录\\*.xls 明细。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "patrol_no": {"type": "string", "description": "巡检单号名，如 XJ26120027"},
                        "date_from": {"type": "string", "description": "起始巡检日期 YYYY-MM-DD"},
                        "date_to": {"type": "string", "description": "截止巡检日期 YYYY-MM-DD（含当日）"},
                        "department": {"type": "string", "description": "受检部门，如 二工段装配二 / 三工段 / 二工段装配一"},
                        "inspector": {"type": "string", "description": "巡检员姓名"},
                        "model": {"type": "string", "description": "机型关键字（匹配 机型1..4）"},
                        "yymm": {"type": "string", "description": "可选4位年月(如 2612)，用于计算该月下一个可用 XJ 编号"},
                        "include_xls": {"type": "boolean", "description": "是否解析首条命中记录对应的共享盘 .xls 20 项明细（默认 false）"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "最多返回条数（默认 20）"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "qms_patrol_create",
                "action": "create",
                "lock": "qms_patrol_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "录入 QMS 生产现场巡检记录（同步写入 NUVOSQL.dbo.质量巡检记录 + dbo.质量巡检清单，并在 "
                    "\\\\ZLGL\\N-质量管理\\巡检记录\\ 生成对应 BIFF8 .xls 巡检表）。仅限私聊、两段式提交："
                    "第一步必须 commit=false 预演（返回拟分配 XJ 单号、20 项汇总、签字/验证回显与 preview_token），"
                    "向巡检员确认后再带 preview_token + note 调 commit=true 正式落库。巡检员恒取当前登录人实名。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "source_file": {
                            "type": "string",
                            "description": "可选：已有或用户上传的巡检表 .xls/.xlsx 绝对路径（限 robot-inbox 或 \\\\ZLGL\\N-质量管理\\巡检记录 等白名单目录）。传入后自动解析部门、日期、机型与 20 项巡检矩阵，其他参数可覆盖对应字段。",
                        },
                        "department": {
                            "type": "string",
                            "description": "受检部门：二工段装配一 / 二工段装配二 / 三工段（传入 source_file 时可省略，否则必填）",
                        },
                        "patrol_date": {
                            "type": "string",
                            "description": "巡检日期 YYYY-MM-DD（也兼容 26/12/16；传入 source_file 时可覆盖原表日期）",
                        },
                        "models": {
                            "description": "受检机型：传 1 个字符串（自动填满 4 个时段）或精确 4 元素数组 [8:30-10:00, 10:00-11:30, 13:00-15:00, 15:00-17:00]",
                            "oneOf": [
                                {"type": "string"},
                                {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 4},
                            ],
                        },
                        "item_overrides": {
                            "type": "array",
                            "description": "可选：覆盖 20 项标准巡检项（1..20）的结果或异常说明",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "item_index": {"type": "integer", "minimum": 1, "maximum": 20},
                                    "status": {"type": "string", "enum": ["√", "×", "○"]},
                                    "slots": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 4}, "minItems": 1},
                                    "results": {"type": "array", "items": {"type": "string", "enum": ["√", "×", "○"]}, "minItems": 4, "maxItems": 4},
                                    "note": {"type": "string"},
                                },
                                "required": ["item_index"],
                                "additionalProperties": False,
                            },
                        },
                        "reset_items_to_department_default": {
                            "type": "boolean",
                            "description": "配合 source_file 使用时，若切换了受检部门，设为 true 按目标部门标准模板重置 20 项默认勾选（默认 false）",
                        },
                        "anomaly_text": {"type": "string", "description": "可选：主表 异常描述及处理意见（留空则自动汇总 20 项中非 '/' 的备注）"},
                        "dept_opinion": {"type": "string", "description": "可选：部门处理意见（默认 '/'）"},
                        "dept_signer": {"type": "string", "description": "可选：责任部门签名（默认 '/'）"},
                        "dept_sign_date": {"type": "string", "description": "可选：责任部门签名日期 YYYY-MM-DD（无则留空）"},
                        "verify_result": {"type": "string", "description": "可选：验证结果（默认 '/'）"},
                        "verify_signer": {"type": "string", "description": "可选：验证签名（默认 ' / '）"},
                        "verify_date": {"type": "string", "description": "可选：验证日期 YYYY-MM-DD（无则留空）"},
                        "allow_duplicate": {"type": "boolean", "description": "是否允许同日同部门补录第二份巡检记录（默认 false）"},
                        "commit": {"type": "boolean", "description": "false=干跑预演并回滚（默认）；true=正式写库并生成 .xls"},
                        "preview_token": {"type": "string", "description": "commit=true 必填：干跑预演返回的 ppat.* 一次性令牌"},
                        "note": {"type": "string", "description": "commit=true 必填：审计备注（4~200 字符）"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "qms_patrol_update_models",
                "action": "update_models",
                "lock": "qms_patrol_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "修改已录入的 QMS 生产现场巡检记录（同步更新 NUVOSQL.dbo.质量巡检记录 与共享盘对应 .xls）："
                    "支持按需局部修正 4 时段机型(D6:G6)、异常描述及处理意见、部门处理意见(A28)、责任部门签名(B32)/日期(D32)、"
                    "验证结果(F28)、验证签名(G32)/日期(I32) 及 20 项巡检明细(D7:H26)。至少传一个待修改字段。"
                    "仅限私聊、两段式提交：先 commit=false 预演取 preview_token（返回 DB 字段 changes 对比；item_overrides 会在 commit 写入前记录旧值进审计日志），"
                    "向巡检员确认后再带 preview_token + note 调 commit=true 正式提交。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "patrol_no": {"type": "string", "description": "巡检单号名（如 XJ26120028），必填"},
                        "models": {
                            "description": "可选新机型：传 1 个字符串（填满 4 个时段）或精确 4 元素数组",
                            "oneOf": [
                                {"type": "string"},
                                {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 4},
                            ],
                        },
                        "anomaly_text": {"type": "string", "description": "可选：更新主表 异常描述及处理意见（传 \"\" 清空）"},
                        "dept_opinion": {"type": "string", "description": "可选：更新部门处理意见（同步 .xls A28，传 \"\" 或 \"/\" 清空为 \"/\"）"},
                        "dept_signer": {"type": "string", "description": "可选：更新责任部门签名（同步 .xls B32，传 \"\" 或 \"/\" 清空为 \"/\"）"},
                        "dept_sign_date": {"type": "string", "description": "可选：更新责任部门签名日期 YYYY-MM-DD（同步 .xls D32 纯文本 yy/MM/dd；传 \"\" 清空为 NULL 与 \"/\"）"},
                        "verify_result": {"type": "string", "description": "可选：更新验证结果（同步 .xls F28，传 \"\" 或 \"/\" 清空为 \"/\"）"},
                        "verify_signer": {"type": "string", "description": "可选：更新验证签名（同步 .xls G32，传 \"\" 或 \"/\" 清空为 \" / \"）"},
                        "verify_date": {"type": "string", "description": "可选：更新验证日期 YYYY-MM-DD（同步 .xls I32 纯文本 yy/MM/dd；传 \"\" 清空为 NULL 与 \"/\"）"},
                        "item_overrides": {
                            "type": "array",
                            "description": "可选：局部修改 20 项标准巡检项（1..20）的结果或备注（只改传入的时段/备注，不覆盖未指定字段）",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "item_index": {"type": "integer", "minimum": 1, "maximum": 20},
                                    "status": {"type": "string", "enum": ["√", "×", "○"]},
                                    "slots": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 4}, "minItems": 1},
                                    "results": {"type": "array", "items": {"type": "string", "enum": ["√", "×", "○"]}, "minItems": 4, "maxItems": 4},
                                    "note": {"type": "string"},
                                },
                                "required": ["item_index"],
                                "additionalProperties": False,
                            },
                        },
                        "commit": {"type": "boolean", "description": "false=干跑预演（默认）；true=正式修改"},
                        "preview_token": {"type": "string", "description": "commit=true 必填：干跑预演返回的 ppat.* 一次性令牌"},
                        "note": {"type": "string", "description": "commit=true 必填：审计备注（4~200 字符）"},
                    },
                    "required": ["patrol_no"],
                    "additionalProperties": False,
                },
            },
        ]
    }


def _parse_update_item_overrides(raw_overrides: Any) -> list[dict[str, Any]]:
    """Parse partial item_overrides for update_models without clobbering untouched slots/notes."""
    if raw_overrides is None:
        return []
    if not isinstance(raw_overrides, list):
        raise AdapterError("INVALID_ARG", "item_overrides must be an array of objects.")
    parsed: list[dict[str, Any]] = []
    seen_indices: set[int] = set()
    for pos, ov in enumerate(raw_overrides):
        if not isinstance(ov, dict):
            raise AdapterError("INVALID_ARG", f"item_overrides[{pos}] must be an object.")
        idx = _validate_int(f"item_overrides[{pos}].item_index", ov.get("item_index"), min_val=1, max_val=20)
        if idx in seen_indices:
            raise AdapterError("INVALID_ARG", f"Duplicate item_index {idx} in item_overrides.")
        seen_indices.add(idx)

        has_results = "results" in ov and ov["results"] is not None
        has_status = "status" in ov and ov["status"] is not None
        has_slots = "slots" in ov and ov["slots"] is not None
        if has_results and has_status:
            raise AdapterError("INVALID_ARG", f"item_overrides[{pos}] cannot specify both 'results' and 'status'.")
        if has_slots and (not has_status or has_results):
            raise AdapterError(
                "INVALID_ARG",
                f"item_overrides[{pos}].slots can only be used together with 'status' (not alone or with 'results').",
            )
        has_note = "note" in ov and ov["note"] is not None
        if not has_results and not has_status and not has_note:
            raise AdapterError(
                "INVALID_ARG",
                f"item_overrides[{pos}] must specify at least one of 'results', 'status', or 'note'.",
            )

        entry: dict[str, Any] = {"item_index": idx}
        if has_results:
            res_list = ov["results"]
            if not isinstance(res_list, list) or len(res_list) != 4:
                raise AdapterError("INVALID_ARG", f"item_overrides[{pos}].results must be a 4-element array.")
            entry["results"] = [_normalize_mark(m) for m in res_list]
        elif has_status:
            mark = _normalize_mark(ov["status"])
            if "slots" in ov and ov["slots"] is not None:
                slots = ov["slots"]
                if not isinstance(slots, list) or len(slots) == 0:
                    raise AdapterError("INVALID_ARG", f"item_overrides[{pos}].slots must be a non-empty array of integers (1..4).")
                slot_updates: dict[str, str] = {}
                for s in slots:
                    si = _validate_int(f"item_overrides[{pos}].slots", s, min_val=1, max_val=4)
                    slot_updates[str(si)] = mark
                entry["slot_updates"] = dict(sorted(slot_updates.items()))
            else:
                entry["results"] = [mark, mark, mark, mark]

        if has_note:
            entry["has_note"] = True
            entry["note"] = (
                _validate_clean_text(f"item_overrides[{pos}].note", ov["note"], required=False, max_len=500, default="/")
                or "/"
            )
        parsed.append(entry)
    return parsed


def _resolve_action(req: dict[str, Any]) -> str:
    action = str(req.get("action") or "").strip()
    if action:
        return action
    tool = str(req.get("tool") or "").strip()
    if tool.startswith("mcp__qms_patrol__"):
        tool = tool[len("mcp__qms_patrol__") :]
    return {
        "qms_patrol_lookup": "lookup",
        "qms_patrol_create": "create",
        "qms_patrol_update_models": "update_models",
    }.get(tool, "")


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    action = _resolve_action(req)
    raw_args = req.get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    raw_caller = req.get("caller")
    caller: dict[str, Any] = raw_caller if isinstance(raw_caller, dict) else {}

    if action == "lookup":
        patrol_no = _validate_clean_text("patrol_no", args.get("patrol_no"), max_len=50)
        date_from = _validate_ymd("date_from", args.get("date_from"), required=False)
        date_to = _validate_ymd("date_to", args.get("date_to"), required=False)
        if date_from and date_to and date_from > date_to:
            raise AdapterError("INVALID_ARG", f"date_from ({date_from}) cannot be later than date_to ({date_to}).")
        date_to_next = ""
        if date_to:
            date_to_next = (datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        department = _validate_clean_text("department", args.get("department"), max_len=50)
        inspector = _validate_clean_text("inspector", args.get("inspector"), max_len=50)
        model = _validate_clean_text("model", args.get("model"), max_len=100)
        limit = _validate_int("limit", args.get("limit", 20), min_val=1, max_val=100)
        include_xls = _validate_bool("include_xls", args.get("include_xls"), default=False)

        yymm_raw = args.get("yymm")
        if yymm_raw is not None and str(yymm_raw).strip() != "":
            yymm_s = str(yymm_raw).strip()
            if not re.fullmatch(r"\d{4}", yymm_s) or not (1 <= int(yymm_s[2:]) <= 12):
                raise AdapterError("INVALID_ARG", f"yymm must be a 4-digit YYMM string (e.g. '2612'), got {yymm_raw!r}.")
            current_yymm = int(yymm_s)
        else:
            current_yymm = int(datetime.now(UTC).astimezone().strftime("%y%m"))

        res = _invoke_ps({
            "action": "lookup",
            "patrol_no": patrol_no,
            "date_from": date_from,
            "date_to_next": date_to_next,
            "department": department,
            "inspector": inspector,
            "model": model,
            "limit": limit,
            "current_yymm": current_yymm,
        })
        rows = res.get("rows")
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            rows = []

        out: dict[str, Any] = {
            "ok": True,
            "action": "lookup",
            "count": len(rows),
            "next_patrol_no": res.get("next_patrol_no", ""),
            "supported_departments": list(_allowed_departments()),
            "rows": rows,
        }
        if include_xls and rows:
            link_name = str(rows[0].get("link_name") or "").strip()
            if link_name:
                try:
                    xls_path = resolve_patrol_share_xls(link_name)
                    out["first_row_xls"] = parse_patrol_spreadsheet(xls_path)
                except AdapterError as exc:
                    out["first_row_xls_warning"] = f"无法解析 {link_name}: {exc.code}: {exc.message}"
        return out

    if action == "update_models":
        inspector = resolve_qms_inspector_name(caller)
        _check_inspector_allowed(inspector)

        update_no = _validate_clean_text("patrol_no", args.get("patrol_no") or args.get("update_patrol_no"), max_len=50)
        if not update_no or not re.fullmatch(r"XJ\d{8}", update_no, flags=re.IGNORECASE):
            raise AdapterError("INVALID_ARG", f"Invalid patrol_no {update_no!r}; expected XJ followed by 8 digits.")
        update_no = update_no.upper()

        has_models = "models" in args and args.get("models") is not None
        models: list[str] = []
        if has_models:
            models = _normalize_models(args.get("models"))
            if not models[0]:
                raise AdapterError("INVALID_ARG", "models cannot be empty when provided on qms_patrol_update_models.")

        has_anomaly = "anomaly_text" in args and args.get("anomaly_text") is not None
        anomaly_text = (
            _validate_clean_text("anomaly_text", args.get("anomaly_text"), required=False, max_len=2000, default="")
            if has_anomaly
            else ""
        )

        has_dept_opinion = "dept_opinion" in args and args.get("dept_opinion") is not None
        dept_opinion = (
            _validate_clean_text("dept_opinion", args.get("dept_opinion"), required=False, max_len=500, default="/")
            if has_dept_opinion
            else "/"
        )

        has_dept_signer = "dept_signer" in args and args.get("dept_signer") is not None
        dept_signer = (
            _validate_clean_text("dept_signer", args.get("dept_signer"), required=False, max_len=50, default="/")
            if has_dept_signer
            else "/"
        )

        has_dept_sign_date = "dept_sign_date" in args and args.get("dept_sign_date") is not None
        dept_sign_date = (
            _validate_ymd("dept_sign_date", args.get("dept_sign_date"), required=False)
            if has_dept_sign_date
            else ""
        )

        has_verify_result = "verify_result" in args and args.get("verify_result") is not None
        verify_result = (
            _validate_clean_text("verify_result", args.get("verify_result"), required=False, max_len=500, default="/")
            if has_verify_result
            else "/"
        )

        has_verify_signer = "verify_signer" in args and args.get("verify_signer") is not None
        if has_verify_signer:
            raw_vs = args.get("verify_signer")
            if raw_vs is None or str(raw_vs).strip() in {"", "/"}:
                verify_signer = " / "
            else:
                verify_signer = _validate_clean_text("verify_signer", raw_vs, required=False, max_len=50, default=" / ")
        else:
            verify_signer = " / "

        has_verify_date = "verify_date" in args and args.get("verify_date") is not None
        verify_date = (
            _validate_ymd("verify_date", args.get("verify_date"), required=False)
            if has_verify_date
            else ""
        )

        item_overrides = _parse_update_item_overrides(args.get("item_overrides"))

        if not any((
            has_models,
            has_anomaly,
            has_dept_opinion,
            has_dept_signer,
            has_dept_sign_date,
            has_verify_result,
            has_verify_signer,
            has_verify_date,
            bool(item_overrides),
        )):
            raise AdapterError(
                "INVALID_ARG",
                "qms_patrol_update_models requires at least one field to update "
                "(models, anomaly_text, dept_opinion, dept_signer, dept_sign_date, verify_result, verify_signer, verify_date, or item_overrides).",
            )

        commit = _validate_bool("commit", args.get("commit"), default=False)
        if commit:
            _shared_require_dm_only(
                caller,
                error_cls=AdapterError,
                message="正式修改生产现场巡检记录仅允许在私聊中进行，群聊或缺失会话类型不可提交。",
            )
            note = _validate_note(args.get("note"))
            token = str(args.get("preview_token") or "").strip()
            _verify_preview_header(token)
        else:
            note = _validate_clean_text("note", args.get("note"), max_len=200)
            token = ""

        upd_token_payload: dict[str, Any] = {
            "op": "update_models",
            "patrol_no": update_no,
            "inspector": inspector,
        }
        ps_upd_payload: dict[str, Any] = {
            "action": "update_models",
            "patrol_no": update_no,
            "inspector": inspector,
            "has_models": has_models,
            "commit": commit,
            "note": note,
        }
        if has_models:
            upd_token_payload["models"] = models
            ps_upd_payload["models"] = models
        if has_anomaly:
            upd_token_payload["anomaly_text"] = anomaly_text
            ps_upd_payload["has_anomaly"] = True
            ps_upd_payload["anomaly_text"] = anomaly_text
        if has_dept_opinion:
            upd_token_payload["dept_opinion"] = dept_opinion
            ps_upd_payload["has_dept_opinion"] = True
            ps_upd_payload["dept_opinion"] = dept_opinion
        if has_dept_signer:
            upd_token_payload["dept_signer"] = dept_signer
            ps_upd_payload["has_dept_signer"] = True
            ps_upd_payload["dept_signer"] = dept_signer
        if has_dept_sign_date:
            upd_token_payload["dept_sign_date"] = dept_sign_date
            ps_upd_payload["has_dept_sign_date"] = True
            ps_upd_payload["dept_sign_date"] = dept_sign_date
        if has_verify_result:
            upd_token_payload["verify_result"] = verify_result
            ps_upd_payload["has_verify_result"] = True
            ps_upd_payload["verify_result"] = verify_result
        if has_verify_signer:
            upd_token_payload["verify_signer"] = verify_signer
            ps_upd_payload["has_verify_signer"] = True
            ps_upd_payload["verify_signer"] = verify_signer
        if has_verify_date:
            upd_token_payload["verify_date"] = verify_date
            ps_upd_payload["has_verify_date"] = True
            ps_upd_payload["verify_date"] = verify_date
        if item_overrides:
            upd_token_payload["item_overrides"] = item_overrides
            ps_upd_payload["item_overrides"] = item_overrides

        upd_warnings: list[str] = []
        if item_overrides and not has_anomaly:
            touches_ng_or_note = any(
                bool(ov.get("has_note"))
                or "×" in (ov.get("results") or ())
                or "×" in (ov.get("slot_updates") or {}).values()
                for ov in item_overrides
            )
            if touches_ng_or_note:
                upd_warnings.append(
                    "已修改巡检明细中的不合格标记或备注，但未同步更新主表 anomaly_text（异常描述及处理意见）；如需同步请一并传入 anomaly_text。"
                )

        if not commit:
            dry_res = _invoke_ps(ps_upd_payload, timeout_sec=60.0)
            preview_token, exp_ts = _mint_preview_token(
                caller=caller,
                inspector=inspector,
                payload=upd_token_payload,
            )
            dry_res["inspector"] = inspector
            dry_res["preview_token"] = preview_token
            dry_res["preview_expires_at"] = exp_ts
            if upd_warnings:
                existing_w = dry_res.get("warnings")
                merged_w = list(existing_w) if isinstance(existing_w, list) else []
                dry_res["warnings"] = merged_w + upd_warnings
            return dry_res

        _verify_and_consume_preview_token(
            token,
            caller=caller,
            inspector=inspector,
            payload=upd_token_payload,
        )
        res = _invoke_ps(ps_upd_payload, timeout_sec=120.0)
        res["inspector"] = inspector
        if upd_warnings:
            existing_w = res.get("warnings")
            merged_w = list(existing_w) if isinstance(existing_w, list) else []
            res["warnings"] = merged_w + upd_warnings
        return res

    if action == "create":
        inspector = resolve_qms_inspector_name(caller)
        _check_inspector_allowed(inspector)

        raw_src_hint = str(args.get("source_file") or "").strip()
        if args.get("update_patrol_no") or re.fullmatch(r"update:XJ\d{8}", raw_src_hint, flags=re.IGNORECASE):
            raise AdapterError(
                "INVALID_ARG",
                "Hidden update routing via source_file='update:...' or update_patrol_no is forbidden on qms_patrol_create; use qms_patrol_update_models instead.",
            )

        commit = _validate_bool("commit", args.get("commit"), default=False)
        allow_duplicate = _validate_bool("allow_duplicate", args.get("allow_duplicate"), default=False)

        if commit:
            _shared_require_dm_only(
                caller,
                error_cls=AdapterError,
                message="正式录入生产现场巡检记录仅允许在私聊中进行，群聊或缺失会话类型不可提交。",
            )
            note = _validate_note(args.get("note"))
            token = str(args.get("preview_token") or "").strip()
            _verify_preview_header(token)
        else:
            note = _validate_clean_text("note", args.get("note"), max_len=200)
            token = ""

        plan, warnings = build_patrol_plan(args, inspector, caller=caller)
        token_payload = {
            "department": plan["department"],
            "inspector": plan["inspector"],
            "patrol_date": plan["patrol_date"],
            "models": plan["models"],
            "items": [
                {"index": it["index"], "results": it["results"], "note": it["note"]}
                for it in plan["items"]
            ],
            "anomaly_text": plan["anomaly_text"],
            "dept_opinion": plan["dept_opinion"],
            "dept_signer": plan["dept_signer"],
            "dept_sign_date": plan["dept_sign_date"],
            "verify_result": plan["verify_result"],
            "verify_signer": plan["verify_signer"],
            "verify_date": plan["verify_date"],
            "allow_duplicate": allow_duplicate,
        }

        ps_payload = {
            "action": "create",
            "commit": commit,
            "allow_duplicate": allow_duplicate,
            "department": plan["department"],
            "inspector": plan["inspector"],
            "patrol_date": plan["patrol_date"],
            "item_summary": plan["item_summary"],
            "models": plan["models"],
            "items": plan["items"],
            "anomaly_text": plan["anomaly_text"],
            "dept_opinion": plan["dept_opinion"],
            "dept_signer": plan["dept_signer"],
            "dept_sign_date": plan["dept_sign_date"],
            "verify_result": plan["verify_result"],
            "verify_signer": plan["verify_signer"],
            "verify_date": plan["verify_date"],
            "note": note,
            "caller": {
                "principal": str(caller.get("principal") or ""),
                "contact_id": str(caller.get("contact_id") or ""),
            },
        }

        if not commit:
            dry_res = _invoke_ps(ps_payload, timeout_sec=60.0)
            preview_token, exp_ts = _mint_preview_token(
                caller=caller,
                inspector=inspector,
                payload=token_payload,
            )
            dry_out: dict[str, Any] = {
                "ok": True,
                "action": "create",
                "mode": "dry_run",
                "inspector": inspector,
                "source_inspector": plan["source_inspector"],
                "department": plan["department"],
                "patrol_date": plan["patrol_date"],
                "models": plan["models"],
                "anomaly_text": plan["anomaly_text"],
                "dept_opinion": plan["dept_opinion"],
                "dept_signer": plan["dept_signer"],
                "dept_sign_date": plan["dept_sign_date"],
                "verify_result": plan["verify_result"],
                "verify_signer": plan["verify_signer"],
                "verify_date": plan["verify_date"],
                "items_summary": _summarize_items(plan["items"]),
                "preview_id": dry_res.get("preview_id"),
                "preview_list_seq": dry_res.get("preview_list_seq"),
                "preview_patrol_no": dry_res.get("preview_patrol_no"),
                "record_name": dry_res.get("record_name"),
                "link_name": dry_res.get("link_name"),
                "xls_target_path": dry_res.get("xls_target_path"),
                "existing_same_day": dry_res.get("existing_same_day", []),
                "preview_token": preview_token,
                "preview_expires_at": exp_ts,
                "status_hint": (
                    "预演通过（SQL 双表试插已回滚，未生成共享盘 .xls）。"
                    "请向巡检员展示拟分配单号、日期、部门、机型、异常汇总及底部签字/验证字段，"
                    "确认后凭 preview_token + note 调用 commit=true 正式落库。"
                ),
            }
            if warnings:
                dry_out["warnings"] = warnings
            return dry_out

        _verify_and_consume_preview_token(
            token,
            caller=caller,
            inspector=inspector,
            payload=token_payload,
        )
        exec_res = _invoke_ps(ps_payload, timeout_sec=120.0)
        result: dict[str, Any] = {
            "ok": True,
            "action": "create",
            "mode": "commit",
            "inspector": inspector,
            "department": plan["department"],
            "patrol_date": plan["patrol_date"],
            "models": plan["models"],
            "anomaly_text": plan["anomaly_text"],
            "items_summary": _summarize_items(plan["items"]),
            "id": exec_res.get("id"),
            "list_seq": exec_res.get("list_seq"),
            "patrol_no": exec_res.get("patrol_no"),
            "record_name": exec_res.get("record_name"),
            "link_name": exec_res.get("link_name"),
            "xls_path": exec_res.get("xls_path"),
            "xls_bytes": exec_res.get("xls_bytes"),
            "audit_log": exec_res.get("audit_log", ""),
            "status_hint": "已正式落库（质量巡检记录 + 质量巡检清单 双表提交成功，并已同步生成共享盘 .xls 文件）。",
        }
        if exec_res.get("audit_warning"):
            result["audit_warning"] = str(exec_res["audit_warning"])
        return result

    raise AdapterError("UNKNOWN_ACTION", f"Unsupported action {action!r}")


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8")
            except Exception:
                pass


def main() -> int:
    _configure_utf8_stdio()
    if "--describe" in sys.argv[1:]:
        print(json.dumps(describe_tools(), ensure_ascii=False))
        return 0
    raw = sys.stdin.read()
    try:
        req = json.loads(raw or "{}")
        if not isinstance(req, dict):
            raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object")
        res = handle_request(req)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    except AdapterError as exc:
        print(
            json.dumps(
                {"ok": False, "error_code": exc.code, "error": exc.message, "details": exc.details or {}},
                ensure_ascii=False,
            )
        )
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error_code": "INTERNAL_ERROR", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
