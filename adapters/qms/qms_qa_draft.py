#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter for QMS QA Final Inspection Draft (#7).

Protocol:
  - `--describe`: print JSON `{"tools": [...]}` for ToolGatewayServer auto-discovery.
  - stdin -> stdout: read one JSON request injected by Pulsar ToolGatewayServer
    (`tool`, `action`, `service`, `arguments`, `caller`) and print one JSON result.

Security invariants:
  1. Caller identity (`caller.account` / `caller.accounts["qms"]`) comes strictly from
     the verified PULSAR_CAP_TOKEN minted by Pulsar; arguments can never override the
     inspector name (`检验员`).
  2. Pilot allowlist (`NUVO_QMS_QA_INSPECTORS`) gates who may create QA inspection drafts.
  3. Unaudited draft invariant: ALWAYS writes `审核=0`, `已入库=0`, and `NULL` for
     `审核人`, `车间意见`, `车间签字`, `入库签单`, `签单日期`; `.txt` always omits the
     3 trailing audited lines (162 lines for standard templates).
  4. Two-phase write closure: `commit=false` (dry-run) validates parameters, clones the
     template `.txt` in memory, runs a rolled-back SQL dry-run via `qms_qa_exec.ps1`,
     and mints a short-lived HMAC `preview_token` (`pqa.<exp>.<digest>.<sig>`);
     `commit=true` MUST present that exact single-use token plus a confirmation `note`.
  5. Zero SQL string interpolation: `qms_qa_exec.ps1` binds 100% of SQL values with
     `SqlParameter` inside a `Serializable` transaction and atomically writes the
     GB18030 CRLF `.txt` file.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
import ntpath
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ADAPTERS_DIR = str(Path(__file__).resolve().parent.parent)
if _ADAPTERS_DIR not in sys.path:
    sys.path.insert(0, _ADAPTERS_DIR)

from _common import (  # noqa: E402
    DEFAULT_QMS_SHORT_NAME_MAP,
    consume_token_once as _shared_consume_token_once,
    decode_ps_bytes as _shared_decode_ps_bytes,
    resolve_qms_operator as _shared_resolve_qms_operator,
)

PREVIEW_TTL_SEC = 300
DEFAULT_INSPECTOR_MAP: dict[str, str] = {
    "wj": "王建",
    "zhy": "庄海燕",
    "cwm": "蔡谓明",
    "Maxu": "马凌良",
}
DEFAULT_PILOT_INSPECTORS: tuple[str, ...] = ("王建", "庄海燕", "蔡谓明", "马凌良")
DEFAULT_TXT_DIR = r"\\ZLGL\N-质量管理\QA检验记录"
DEFAULT_TEMPLATE_DIR = r"D:\work\kustom-qms\qa-templates"
DEFAULT_OFFICIAL_TEMPLATE_DIR = r"\\ZLGL\技术资料\QA模板"
DEFAULT_ALLOWED_IMPORT_DIRS: tuple[str, ...] = (
    r"D:\work\erp-pilot\robot-inbox",
    r"D:\work\kustom-qms\qa-templates",
    r"\\ZLGL\技术资料\QA模板",
    r"\\ZLGL\N-质量管理\QA检验记录",
    r"\\ZLGL\N-质量管理\system\data",
)
DEFAULT_DB_CONFIG = r"D:\work\kustom-qms\qms-db.json"
DEFAULT_AUDIT_LOG = r"D:\work\kustom-qms\qmsquery\_logs\qa-write-audit.jsonl"

# Exact 35-slot layout verified against VB6 QALR.frm and live 162-line GB18030 .txt files:
#   - 32 slots have 4 lines: [item_text, maj_result, min_result, defect_note]
#   - 3 slots (#7, #21, #34) have 3 lines (no min column): [item_text, maj_result, defect_note]
#   - Total middle lines = 32*4 + 3*3 = 137 ([20..156] inclusive); 20 + 137 + 5 = 162 lines.
THREE_LINE_SLOTS: frozenset[int] = frozenset({7, 21, 34})


def _build_qa_txt_slots() -> tuple[tuple[int, int, int], ...]:
    """Return 35 tuples of (slot_no_1based, txt_start_idx, stride)."""
    slots: list[tuple[int, int, int]] = []
    idx = 20
    for slot_no in range(1, 36):
        stride = 3 if slot_no in THREE_LINE_SLOTS else 4
        slots.append((slot_no, idx, stride))
        idx += stride
    assert idx == 157, f"Expected 157, got {idx}"
    return tuple(slots)


QA_TXT_SLOTS: tuple[tuple[int, int, int], ...] = _build_qa_txt_slots()

ALLOWED_RESULTS = ("合格", "不合格", "批退")
ALLOWED_REJECT_CATEGORIES = ("elec", "acc", "pkg")

# GB/T 2828.1-2012 (ISO 2859-1) Table 2-A Normal Single-Sampling Ac values.
AQL_SAMPLE_SIZES: tuple[int, ...] = (1, 2, 3, 5, 8, 13, 20, 32, 50, 80, 125, 200)
AQL_AC_TABLE: dict[str, dict[int, int]] = {
    "0": {n: 0 for n in AQL_SAMPLE_SIZES},
    "0.65": {
        1: 0,
        2: 0,
        3: 0,
        5: 0,
        8: 0,
        13: 0,
        20: 0,
        32: 0,
        50: 0,
        80: 1,
        125: 2,
        200: 3,
    },
    "1.0": {
        1: 0,
        2: 0,
        3: 0,
        5: 0,
        8: 0,
        13: 0,
        20: 0,
        32: 1,
        50: 1,
        80: 2,
        125: 3,
        200: 5,
    },
    "1.5": {
        1: 0,
        2: 0,
        3: 0,
        5: 0,
        8: 0,
        13: 0,
        20: 0,
        32: 1,
        50: 2,
        80: 3,
        125: 5,
        200: 7,
    },
    "2.5": {
        1: 0,
        2: 0,
        3: 0,
        5: 0,
        8: 0,
        13: 1,
        20: 1,
        32: 2,
        50: 3,
        80: 5,
        125: 7,
        200: 10,
    },
    "4.0": {
        1: 0,
        2: 0,
        3: 0,
        5: 0,
        8: 1,
        13: 1,
        20: 2,
        32: 3,
        50: 5,
        80: 7,
        125: 10,
        200: 14,
    },
}

_QA_NO_RE = re.compile(r"^QA\d{8}$")
_YYMM_RE = re.compile(r"^\d{4}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DIGITS_RE = re.compile(r"^\d+$")
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-/]{0,47}$")
_OFFICIAL_SKU_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,47}$")
_AQL_RE = re.compile(r"^\d+(?:\.\d{1,3})?$")
_NA_FLAG_TOKENS = frozenset({"—", "——", "-", "--", "－", "–", "―", "/", "∕", "n/a", "na"})
_OFFICIAL_FLAG_ALLOWED = frozenset({"", "0"}) | _NA_FLAG_TOKENS
_LINE_SPLIT_RE = re.compile(r"\r\n|\n|\r")
_INVALID_WIN_FILENAME_RE = re.compile(r'[/\\:*?"<>|]')
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)
_FORBIDDEN_TEXT_CHARS = frozenset({"'", "`", "$", "\\", ";", "\r", "\n"})
_FORBIDDEN_NOTE_CHARS = frozenset({"'", "`", "$", "\\", "\r", "\n"})
_MAX_QTY = 1_000_000


class AdapterError(Exception):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class QaDraftSpec:
    qa_no: str  # Empty string means auto-allocate in SQL Serializable tx
    order_no: str
    product_name: str
    model_spec: str
    item_no: str
    cycle_code: str
    dest_country: str
    voltage: str
    inspect_date: str  # YYYY-MM-DD
    order_qty: int
    inspected_qty: int
    sample_qty: int
    sample_qty_minor: str
    pass_qty: int
    defect_qty: int
    result: str
    defect_reason: str
    remark: str
    aql_cr: str
    aql_maj: str
    aql_min: str
    ac_cr: str
    ac_maj: str
    ac_min: str
    cr_defects: int
    maj_defects: int
    min_defects: int
    is_full_inspect: bool
    check_elec: bool
    check_acc: bool
    check_pkg: bool
    reject_categories: tuple[str, ...]
    is_recheck: bool
    template_record: str
    source_file: str
    item_overrides: tuple[tuple[str, str, str], ...]  # (kind: 'slot'|'match', key, text)
    allow_dup: bool
    inspector: str


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "qms_qa_lookup",
                "action": "lookup",
                "lock": "qms_read",
                "description": (
                    "Query historical QMS QA final inspection records (NUVOSQL.dbo.QA检验单) by "
                    "model_spec, item_no, or qa_no, check saved / official SKU (\\\\ZLGL\\技术资料\\QA模板) / "
                    "historical template .txt availability, and return the next available QA sequence "
                    "number for target YYMM."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "model_spec": {
                            "type": "string",
                            "description": "Model specification keyword (型号规格), e.g. 'B100C (0FG)'.",
                        },
                        "item_no": {
                            "type": "string",
                            "description": "Material / item code (物料编码), e.g. '02KB100C01AQ'.",
                        },
                        "qa_no": {
                            "type": "string",
                            "description": "Exact QA inspection number (检验编号), e.g. 'QA26120041'.",
                        },
                        "yymm": {
                            "type": "string",
                            "description": "Target 4-digit YYMM for next sequence lookup (default: current month).",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 20,
                            "default": 5,
                        },
                    },
                },
            },
            {
                "name": "qms_qa_draft",
                "action": "draft",
                "lock": "qms_qa_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "Create an unaudited QMS QA final inspection draft in NUVOSQL.dbo.QA检验单 "
                    "(always 审核=0, 已入库=0) and matching 162-line GB18030 .txt record cloned from "
                    "a historical template. Enforces caller-derived inspector identity, pilot allowlist, "
                    "and two-phase preview_token confirmation."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "order_no": {"type": "string", "description": "Order number (订单号)."},
                        "product_name": {"type": "string", "description": "Finished product name (整机名称)."},
                        "model_spec": {"type": "string", "description": "Model specification (型号规格)."},
                        "item_no": {"type": "string", "description": "Material / item code (物料编码)."},
                        "order_qty": {"type": "integer", "minimum": 1, "description": "Order quantity (订单数)."},
                        "inspected_qty": {"type": "integer", "minimum": 1, "description": "Submitted quantity (送检数)."},
                        "sample_qty": {"type": "integer", "minimum": 1, "description": "Sample quantity (抽样数)."},
                        "sample_qty_minor": {
                            "type": ["integer", "string"],
                            "description": "Minor-defect sample size (抽样数轻); defaults to sample_qty.",
                        },
                        "qa_no": {
                            "type": "string",
                            "description": "Optional explicit QA number matching ^QA\\d{8}$; auto-allocated if omitted.",
                        },
                        "inspect_date": {
                            "type": "string",
                            "description": "Inspection date YYYY-MM-DD (检验日期); defaults to today.",
                        },
                        "cycle_code": {"type": "string", "description": "Cycle / date code (周期码)."},
                        "dest_country": {"type": "string", "description": "Destination country (销往国)."},
                        "voltage": {"type": "string", "description": "Operating voltage (工作电压)."},
                        "defect_qty": {
                            "type": "integer",
                            "minimum": 0,
                            "default": 0,
                            "description": "Total defective quantity (不合格数).",
                        },
                        "result": {
                            "type": "string",
                            "enum": list(ALLOWED_RESULTS),
                            "default": "合格",
                            "description": "Inspection result (检验结果).",
                        },
                        "defect_reason": {"type": "string", "description": "Defect reason (不合格原因)."},
                        "remark": {"type": "string", "description": "Remark (备注)."},
                        "aql_cr": {
                            "type": "string",
                            "description": "Optional Cr AQL override; inherits template line [10] when omitted (fallback '0').",
                        },
                        "aql_maj": {
                            "type": "string",
                            "description": "Optional Maj AQL override; inherits template line [11] when omitted (fallback '1.0').",
                        },
                        "aql_min": {
                            "type": "string",
                            "description": "Optional Min AQL override; inherits template line [12] when omitted (fallback '2.5').",
                        },
                        "ac_cr": {"type": ["integer", "string"], "description": "Optional override for 致命缺陷 Ac."},
                        "ac_maj": {"type": ["integer", "string"], "description": "Optional override for 重缺陷 Ac."},
                        "ac_min": {"type": ["integer", "string"], "description": "Optional override for 轻缺陷 Ac."},
                        "cr_defects": {"type": "integer", "minimum": 0, "default": 0},
                        "maj_defects": {"type": "integer", "minimum": 0, "default": 0},
                        "min_defects": {"type": "integer", "minimum": 0, "default": 0},
                        "is_full_inspect": {"type": "boolean", "default": False},
                        "check_elec": {"type": "boolean", "default": True},
                        "check_acc": {"type": "boolean", "default": True},
                        "check_pkg": {"type": "boolean", "default": True},
                        "reject_categories": {
                            "type": "array",
                            "items": {"type": "string", "enum": list(ALLOWED_REJECT_CATEGORIES)},
                            "description": "Rejected inspection categories when sampling fails (defaults to ['elec']).",
                        },
                        "is_recheck": {"type": "boolean", "default": False},
                        "template_record": {
                            "type": "string",
                            "description": (
                                "Saved template name (tpl:<name>), official Technical Dept SKU template "
                                "(official:<item_no> from \\\\ZLGL\\技术资料\\QA模板), or historical 检验记录 "
                                "stem to clone inspection items from."
                            ),
                        },
                        "source_file": {
                            "type": "string",
                            "description": (
                                "Optional path to a user-uploaded .xls/.xlsx/.txt inspection sheet inside "
                                "allowed inbox/template dirs; parses inspection items and AQL directly "
                                "for this draft without pre-importing."
                            ),
                        },
                        "item_overrides": {
                            "type": "array",
                            "description": (
                                "Optional targeted overrides to individual inspection items (e.g. updating "
                                "firmware/packaging version lines without re-uploading a whole Excel)."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "slot": {
                                        "type": "integer",
                                        "minimum": 1,
                                        "maximum": 35,
                                        "description": "1-based inspection item slot (1..35).",
                                    },
                                    "match": {
                                        "type": "string",
                                        "description": "Unique substring matching an existing inspection item.",
                                    },
                                    "text": {
                                        "type": "string",
                                        "description": "Replacement inspection item text (empty string clears slot).",
                                    },
                                },
                                "required": ["text"],
                            },
                        },
                        "allow_dup": {"type": "boolean", "default": False},
                        "commit": {
                            "type": "boolean",
                            "default": False,
                            "description": "False = dry-run returning preview_token; True = write DB + atomic .txt.",
                        },
                        "preview_token": {
                            "type": "string",
                            "description": "Required when commit=true; exact token returned by dry-run.",
                        },
                        "note": {
                            "type": "string",
                            "description": "Required when commit=true; user's explicit confirmation summary.",
                        },
                    },
                    "required": [
                        "order_no",
                        "product_name",
                        "model_spec",
                        "item_no",
                        "order_qty",
                        "inspected_qty",
                        "sample_qty",
                    ],
                },
            },
            {
                "name": "qms_qa_import_template",
                "action": "import_template",
                "lock": "qms_qa_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "Fast-import or update a reusable QMS QA inspection template (162-line GB18030 .txt + "
                    "metadata) into qa-templates from a user-sent .xls/.xlsx/.txt file, an existing template "
                    "with item_overrides, or a structured items list. Uses two-phase preview_token confirmation."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "template_name": {
                            "type": "string",
                            "description": "Short unique template name (e.g. 'NQ-A2060-G2-标准', 'M300-美国120V').",
                        },
                        "source_file": {
                            "type": "string",
                            "description": (
                                "Path to a user-sent .xls/.xlsx/.txt QA sheet inside allowed inbox/template dirs."
                            ),
                        },
                        "base_template": {
                            "type": "string",
                            "description": (
                                "Existing saved template name (tpl:<name>), official Technical Dept SKU "
                                "template (official:<item_no>), or historical 检验记录 stem to clone from."
                            ),
                        },
                        "items": {
                            "type": "array",
                            "description": "Structured list of 1..35 inspection items (strings or {text, maj_na, min_na}).",
                            "items": {
                                "oneOf": [
                                    {"type": "string"},
                                    {
                                        "type": "object",
                                        "properties": {
                                            "slot": {"type": "integer", "minimum": 1, "maximum": 35},
                                            "text": {"type": "string"},
                                            "maj_na": {"type": "boolean", "default": False},
                                            "min_na": {"type": "boolean", "default": False},
                                        },
                                        "required": ["text"],
                                    },
                                ]
                            },
                        },
                        "item_overrides": {
                            "type": "array",
                            "description": "Optional per-item overrides applied on top of source_file/base_template.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "slot": {"type": "integer", "minimum": 1, "maximum": 35},
                                    "match": {"type": "string"},
                                    "text": {"type": "string"},
                                },
                                "required": ["text"],
                            },
                        },
                        "model_spec": {"type": "string", "description": "Optional model specification override."},
                        "item_no": {"type": "string", "description": "Optional material code for lookup indexing."},
                        "voltage": {"type": "string", "description": "Optional default voltage."},
                        "dest_country": {"type": "string", "description": "Optional default destination country."},
                        "aql_cr": {"type": "string", "description": "Optional Cr AQL override."},
                        "aql_maj": {"type": "string", "description": "Optional Maj AQL override."},
                        "aql_min": {"type": "string", "description": "Optional Min AQL override."},
                        "overwrite": {
                            "type": "boolean",
                            "default": False,
                            "description": "Set true to replace an existing template with the same name.",
                        },
                        "commit": {
                            "type": "boolean",
                            "default": False,
                            "description": "False = dry-run preview returning parsed items & preview_token; True = save.",
                        },
                        "preview_token": {"type": "string"},
                        "note": {"type": "string"},
                    },
                    "required": ["template_name"],
                },
            },
        ]
    }


def _inspector_map() -> dict[str, str]:
    merged: dict[str, str] = {k.strip().lower(): v.strip() for k, v in DEFAULT_INSPECTOR_MAP.items()}
    raw = str(os.environ.get("NUVO_QMS_INSPECTOR_MAP") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AdapterError("INVALID_CONFIG", f"NUVO_QMS_INSPECTOR_MAP is not valid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise AdapterError("INVALID_CONFIG", "NUVO_QMS_INSPECTOR_MAP must be a JSON object")
        for k, v in parsed.items():
            ks = str(k).strip().lower()
            vs = str(v).strip()
            if ks and vs:
                merged[ks] = vs
    return merged


def _pilot_inspectors() -> set[str]:
    raw = str(os.environ.get("NUVO_QMS_QA_INSPECTORS") or "").strip()
    if not raw:
        return set(DEFAULT_PILOT_INSPECTORS)
    return {part.strip() for part in raw.split(",") if part.strip()}


def resolve_qms_inspector(caller: dict[str, Any]) -> str:
    """Resolve inspector display name strictly from Pulsar-verified caller identity."""
    imap = {**DEFAULT_QMS_SHORT_NAME_MAP, **_inspector_map()}
    _, resolved = _shared_resolve_qms_operator(caller, short_name_map=imap)

    if not resolved:
        raise AdapterError(
            "UNBOUND_QMS_ACCOUNT",
            f"Current user ({caller.get('principal') or 'unknown'}) has no QMS account bound.",
            details={"principal": caller.get("principal")},
        )
    if len(resolved) > 32 or resolved.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_TEXT_CHARS for ch in resolved):
        raise AdapterError("INVALID_QMS_ACCOUNT", f"Invalid bound QMS inspector name: {resolved!r}")
    return resolved


def enforce_pilot_inspector(inspector: str) -> None:
    allowed = _pilot_inspectors()
    if inspector not in allowed:
        raise AdapterError(
            "INSPECTOR_NOT_ALLOWED",
            f"Inspector {inspector!r} is not in the QMS QA draft pilot allowlist.",
            details={"inspector": inspector, "allowed_inspectors": sorted(allowed)},
        )


def _validate_text(name: str, raw: Any, *, required: bool = False, max_len: int = 120) -> str:
    if raw is None:
        if required:
            raise AdapterError("INVALID_ARG", f"{name} is required")
        return ""
    val = str(raw).strip()
    if not val:
        if required:
            raise AdapterError("INVALID_ARG", f"{name} is required")
        return ""
    if len(val) > max_len or val.startswith("-"):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {val!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_TEXT_CHARS for ch in val):
        raise AdapterError("INVALID_ARG", f"Forbidden character in {name}: {val!r}")
    return val


def _validate_code(name: str, raw: Any, *, required: bool = False) -> str:
    if raw is None or not str(raw).strip():
        if required:
            raise AdapterError("INVALID_ARG", f"{name} is required")
        return ""
    val = str(raw).strip()
    if ".." in val or not _SAFE_CODE_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {raw!r}")
    return val


def _validate_positive_int(name: str, raw: Any, *, min_val: int = 1, max_val: int = _MAX_QTY) -> int:
    if isinstance(raw, bool) or raw is None or isinstance(raw, (dict, list, float)):
        raise AdapterError("INVALID_ARG", f"{name} must be an integer")
    try:
        val = int(str(raw).strip())
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", f"Invalid integer for {name}: {raw!r}") from exc
    if val < min_val or val > max_val:
        raise AdapterError("INVALID_ARG", f"{name} must be between {min_val} and {max_val}")
    return val


def _validate_bool(name: str, raw: Any, default: bool) -> bool:
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise AdapterError("INVALID_ARG", f"{name} must be a boolean")
    return raw


def _validate_date(raw: Any) -> str:
    if raw is None or not str(raw).strip():
        return dt.date.today().isoformat()
    val = str(raw).strip()
    if not _DATE_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid inspect_date (expected YYYY-MM-DD): {val!r}")
    try:
        dt.date.fromisoformat(val)
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", f"Invalid calendar date for inspect_date: {val!r}") from exc
    return val


def _validate_yymm(raw: Any) -> str:
    if raw is None or not str(raw).strip():
        return dt.date.today().strftime("%y%m")
    val = str(raw).strip()
    if not _YYMM_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid yymm (expected 4 digits YYMM): {val!r}")
    mm = int(val[2:4])
    if mm < 1 or mm > 12:
        raise AdapterError("INVALID_ARG", f"Invalid month in yymm: {val!r}")
    return val


def _validate_qa_no(raw: Any) -> str:
    if raw is None or not str(raw).strip():
        return ""
    val = str(raw).strip().upper()
    if not _QA_NO_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid qa_no (expected ^QA\\d{{8}}$): {raw!r}")
    mm = int(val[4:6])
    seq = int(val[6:10])
    if mm < 1 or mm > 12 or seq < 1:
        raise AdapterError("INVALID_ARG", f"Invalid month or sequence in qa_no: {val!r}")
    return val


def _validate_note(raw: Any) -> str:
    val = str(raw or "").strip()
    if len(val) < 4 or len(val) > 200 or val.startswith("-"):
        raise AdapterError("CONFIRM_NOTE_REQUIRED", "Formal commit requires a clear confirmation note (4-200 chars).")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_NOTE_CHARS for ch in val):
        raise AdapterError("INVALID_ARG", "Confirmation note contains forbidden control or quote characters.")
    return val


def _canonicalize_aql_str(val: str) -> str | None:
    s = str(val or "").strip()
    if not s or not _AQL_RE.match(s):
        return None
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None
    if dec == 0:
        return "0"
    for key in AQL_AC_TABLE:
        if Decimal(key) == dec:
            return key
    normalized = format(dec.normalize(), "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    return normalized


def _normalize_aql(name: str, raw: Any, default: str) -> str:
    if raw is None or not str(raw).strip():
        return default
    canon = _canonicalize_aql_str(str(raw).strip())
    if canon is None:
        raise AdapterError("INVALID_ARG", f"Invalid AQL for {name}: {raw!r}")
    return canon


def lookup_aql_ac(sample_size: int, aql: str) -> str:
    """Look up GB/T 2828.1 normal single-sampling acceptance number (Ac) as string."""
    norm_aql = _normalize_aql("aql", aql, "0")
    if norm_aql == "0":
        return "0"
    table = AQL_AC_TABLE.get(norm_aql)
    if table is None:
        raise AdapterError(
            "INVALID_ARG",
            f"Unsupported AQL {aql!r} for automatic GB/T 2828.1 lookup; provide explicit ac_* override.",
            details={"supported_aql": sorted(AQL_AC_TABLE.keys())},
        )
    if sample_size in table:
        return str(table[sample_size])
    # Snap conservatively to the largest standard sample size <= sample_size (clamped to min/max).
    matched = AQL_SAMPLE_SIZES[0]
    for n in AQL_SAMPLE_SIZES:
        if n <= sample_size:
            matched = n
        else:
            break
    return str(table[matched])


def _resolve_ac(name: str, explicit: Any, sample_size: int, aql: str) -> str:
    if explicit is not None and str(explicit).strip() != "":
        val = _validate_positive_int(name, explicit, min_val=0, max_val=9999)
        return str(val)
    return lookup_aql_ac(sample_size, aql)


def sanitize_spec_for_filename(model_spec: str) -> str:
    safe = model_spec.replace("*", "×")
    safe = _INVALID_WIN_FILENAME_RE.sub("_", safe)
    return safe.strip().rstrip(".")


def build_record_name(qa_no: str, model_spec: str) -> str:
    safe_spec = sanitize_spec_for_filename(model_spec)
    return f"{qa_no}-{safe_spec}"[:50].rstrip(" .")


def compute_stats_flags(
    *,
    is_full_inspect: bool,
    result: str,
    check_elec: bool,
    check_acc: bool,
    check_pkg: bool,
    reject_categories: tuple[str, ...],
    cr_defects: int,
    maj_defects: int,
    min_defects: int,
    is_recheck: bool,
) -> dict[str, int]:
    """Compute the 26 monthly statistics & classification flags for QA检验单."""
    passed = result == "合格"
    elec_i = int(check_elec)
    acc_i = int(check_acc)
    pkg_i = int(check_pkg)
    recheck_i = int(is_recheck)

    if is_full_inspect:
        return {
            "抽检": 0,
            "全检": 1,
            "电性能": elec_i,
            "附件": acc_i,
            "包装": pkg_i,
            "总检验批": 1,
            "总抽检批": 0,
            "整机抽检批": 0,
            "附件抽检批": 0,
            "包装抽检批": 0,
            "总合格批": 1 if passed else 0,
            "总批退批": 0 if passed else 1,
            "整机合格批": 0,
            "整机批退批": 0,
            "附件合格批": 0,
            "附件批退批": 0,
            "包装合格批": 0,
            "包装批退批": 0,
            "总全检批": 1,
            "全检合格批": 1 if passed else 0,
            "全检不合格批": 0 if passed else 1,
            "CR不合格": cr_defects,
            "Maj不合格": maj_defects,
            "Min不合格": min_defects,
            "批退复检": recheck_i,
            "复检批": recheck_i,
        }

    if passed:
        return {
            "抽检": 1,
            "全检": 0,
            "电性能": elec_i,
            "附件": acc_i,
            "包装": pkg_i,
            "总检验批": 1,
            "总抽检批": 1,
            "整机抽检批": elec_i,
            "附件抽检批": acc_i,
            "包装抽检批": pkg_i,
            "总合格批": 1,
            "总批退批": 0,
            "整机合格批": elec_i,
            "整机批退批": 0,
            "附件合格批": acc_i,
            "附件批退批": 0,
            "包装合格批": pkg_i,
            "包装批退批": 0,
            "总全检批": 0,
            "全检合格批": 0,
            "全检不合格批": 0,
            "CR不合格": cr_defects,
            "Maj不合格": maj_defects,
            "Min不合格": min_defects,
            "批退复检": recheck_i,
            "复检批": recheck_i,
        }

    rej = set(reject_categories) if reject_categories else {"elec"}
    elec_rej = 1 if (check_elec and "elec" in rej) else 0
    acc_rej = 1 if (check_acc and "acc" in rej) else 0
    pkg_rej = 1 if (check_pkg and "pkg" in rej) else 0
    return {
        "抽检": 1,
        "全检": 0,
        "电性能": elec_i,
        "附件": acc_i,
        "包装": pkg_i,
        "总检验批": 1,
        "总抽检批": 1,
        "整机抽检批": elec_i,
        "附件抽检批": acc_i,
        "包装抽检批": pkg_i,
        "总合格批": 0,
        "总批退批": 1,
        "整机合格批": 1 if (check_elec and not elec_rej) else 0,
        "整机批退批": elec_rej,
        "附件合格批": 1 if (check_acc and not acc_rej) else 0,
        "附件批退批": acc_rej,
        "包装合格批": 1 if (check_pkg and not pkg_rej) else 0,
        "包装批退批": pkg_rej,
        "总全检批": 0,
        "全检合格批": 0,
        "全检不合格批": 0,
        "CR不合格": cr_defects,
        "Maj不合格": maj_defects,
        "Min不合格": min_defects,
        "批退复检": recheck_i,
        "复检批": recheck_i,
    }


def extract_template_middle_lines(template_lines: list[str], *, audited_hint: bool | None = None) -> list[str]:
    """Extract the inspection-item lines from a historical QA .txt template.

    - Standard unaudited template: 162 lines -> lines[20:157] (137 lines, 35 items).
    - Standard audited template: 165 lines -> trim trailing 3 audit lines -> lines[20:157].
    - Non-standard valid template (>= 25 lines): preserve lines[20:-8] if audited else lines[20:-5].
    """
    total = len(template_lines)
    if total < 25:
        raise AdapterError(
            "INVALID_TEMPLATE",
            f"Template .txt has too few lines ({total}); minimum valid template length is 25.",
        )
    if total == 165:
        return list(template_lines[20:157])
    if total == 162:
        return list(template_lines[20:157])

    if audited_hint is True:
        return list(template_lines[20:-8])
    if audited_hint is False:
        return list(template_lines[20:-5])

    # Auto-detect audited vs unaudited on non-standard lengths:
    # Unaudited footer[-5:-2] holds 3 numeric defect counts; audited shifts them to [-8:-5].
    def _three_digits(slice_lines: list[str]) -> bool:
        return len(slice_lines) == 3 and all(_DIGITS_RE.match(s.strip()) for s in slice_lines)

    if total >= 28 and _three_digits(template_lines[-8:-5]) and not _three_digits(template_lines[-5:-2]):
        return list(template_lines[20:-8])
    return list(template_lines[20:-5])


def _template_dir() -> Path:
    custom = str(os.environ.get("NUVO_QMS_QA_TEMPLATE_DIR") or "").strip()
    if custom:
        return Path(custom)
    return Path(DEFAULT_TEMPLATE_DIR)


def _official_template_dir() -> Path:
    custom = str(os.environ.get("NUVO_QMS_OFFICIAL_TEMPLATE_DIR") or "").strip()
    if custom:
        return Path(custom)
    return Path(DEFAULT_OFFICIAL_TEMPLATE_DIR)


def _allowed_import_dirs() -> list[Path]:
    raw = str(os.environ.get("NUVO_QMS_ALLOWED_IMPORT_DIRS") or "").strip()
    if raw:
        # Support both ';' (Windows) and os.pathsep when splitting custom dir lists.
        sep = ";" if ";" in raw else os.pathsep
        parts = [p.strip() for p in raw.split(sep) if p.strip()]
    else:
        parts = [
            *DEFAULT_ALLOWED_IMPORT_DIRS,
            str(_template_dir()),
            str(_official_template_dir()),
            str(_txt_dir()),
        ]
    out: list[Path] = []
    seen: set[str] = set()
    for p in parts:
        key = p.lower()
        if key not in seen:
            seen.add(key)
            out.append(Path(p))
    return out


def _lexical_norm(raw_path: str) -> str:
    """Purely lexical path normalization (never touches disk or network shares)."""
    s = raw_path.strip()
    is_win_like = os.name == "nt" or s.startswith("\\\\") or (len(s) >= 2 and s[1] == ":")
    if is_win_like:
        norm = ntpath.normpath(s.replace("/", "\\"))
        return norm.lower()
    return os.path.normpath(s)


def _is_lexical_under(cand_norm: str, base_norm: str) -> bool:
    if cand_norm == base_norm:
        return True
    sep = "\\" if (os.name == "nt" or base_norm.startswith("\\\\") or (len(base_norm) >= 2 and base_norm[1] == ":")) else os.sep
    prefix = base_norm if base_norm.endswith(sep) else base_norm + sep
    return cand_norm.startswith(prefix)


def _is_under_dir_resolved(candidate: Path, base: Path) -> bool:
    try:
        resolved_cand = candidate.resolve(strict=False)
        resolved_base = base.resolve(strict=False)
    except OSError:
        return False
    cand_s = _lexical_norm(str(resolved_cand))
    base_s = _lexical_norm(str(resolved_base))
    return _is_lexical_under(cand_s, base_s)


def _is_safe_official_sku(code: str) -> bool:
    c = str(code or "").strip().upper()
    if not c or ".." in c or c.endswith(".") or not _OFFICIAL_SKU_RE.match(c):
        return False
    if c in _WIN_RESERVED_NAMES:
        return False
    return True


def _read_txt_bytes_safe(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise AdapterError(
            "TEMPLATE_READ_ERROR",
            f"Cannot read QA template {path.name!r}: {exc}",
            details={"path": str(path)},
        ) from exc


def _resolve_file_under_dir(candidate: Path, base_dir: Path) -> Path | None:
    """Resolve candidate strictly and return it only if it is a regular file inside base_dir."""
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not _is_under_dir_resolved(resolved, base_dir):
        return None
    try:
        if not resolved.is_file():
            return None
    except OSError:
        return None
    return resolved


def _resolve_allowed_import_path(raw_path: Any) -> Path:
    raw = str(raw_path or "").strip()
    if not raw:
        raise AdapterError("INVALID_ARG", "source_file is empty")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in {"\r", "\n"} for ch in raw):
        raise AdapterError("INVALID_ARG", "source_file contains control characters")
    # Block Windows device/extended path prefixes (including mixed slashes like \/?\) before any filesystem/SMB call
    slash_norm = raw.replace("/", "\\")
    if slash_norm.startswith("\\\\?\\") or slash_norm.startswith("\\\\.\\"):
        raise AdapterError("SOURCE_FILE_FORBIDDEN", "Device or extended path prefixes are forbidden in source_file.")

    # 1. Pure lexical allowlist check BEFORE any disk/SMB access (prevents UNC NTLM leaks & file probing)
    allowed = _allowed_import_dirs()
    cand_lex = _lexical_norm(raw)
    if not any(_is_lexical_under(cand_lex, _lexical_norm(str(base))) for base in allowed):
        raise AdapterError(
            "SOURCE_FILE_FORBIDDEN",
            "source_file must reside inside an allowed inbox/template directory.",
            details={
                "source_file": raw,
                "allowed_dirs": [str(d) for d in allowed],
            },
        )

    ext = Path(raw).suffix.lower()
    if ext not in (".xls", ".xlsx", ".txt"):
        raise AdapterError(
            "UNSUPPORTED_FILE_TYPE",
            f"Unsupported template file extension {ext!r}; allowed: .xls, .xlsx, .txt",
        )

    # 2. Resolve symlinks strictly (fail closed on OSError) and verify resolved path is still inside allowlist
    try:
        resolved = Path(raw).resolve(strict=True)
    except FileNotFoundError as exc:
        raise AdapterError(
            "SOURCE_FILE_NOT_FOUND",
            f"Source file not found: {raw}",
            details={"source_file": raw},
        ) from exc
    except OSError as exc:
        raise AdapterError(
            "SOURCE_FILE_FORBIDDEN",
            f"Cannot safely resolve source_file: {exc}",
            details={"source_file": raw},
        ) from exc

    if not any(_is_under_dir_resolved(resolved, base) for base in allowed):
        raise AdapterError(
            "SOURCE_FILE_FORBIDDEN",
            "Resolved source_file escapes allowed inbox/template directories.",
            details={
                "source_file": raw,
                "allowed_dirs": [str(d) for d in allowed],
            },
        )
    if not resolved.is_file():
        raise AdapterError(
            "SOURCE_FILE_NOT_FOUND",
            f"Source path is not a regular file: {raw}",
            details={"source_file": raw},
        )
    return resolved


def _validate_template_name(raw: Any) -> str:
    val = str(raw or "").strip()
    if not val or len(val) > 64 or val.startswith("-") or val.startswith("."):
        raise AdapterError("INVALID_ARG", f"Invalid template_name: {raw!r}")
    if ".." in val or "/" in val or "\\" in val or ":" in val:
        raise AdapterError("INVALID_ARG", f"Invalid template_name (path chars forbidden): {raw!r}")
    if _INVALID_WIN_FILENAME_RE.search(val) or any(
        ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_TEXT_CHARS for ch in val
    ):
        raise AdapterError("INVALID_ARG", f"Invalid character in template_name: {raw!r}")
    if val.lower().endswith(".txt"):
        val = val[:-4].strip()
    if not val or val.endswith(".") or val.upper() in _WIN_RESERVED_NAMES:
        raise AdapterError("INVALID_ARG", f"Invalid Windows template_name: {raw!r}")
    return val


def _sanitize_item_text(raw: Any, *, allow_empty: bool = False) -> str:
    val = (
        str(raw if raw is not None else "")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\t", " ")
        .strip()
    )
    if not val:
        if allow_empty:
            return ""
        raise AdapterError("INVALID_ARG", "Inspection item text cannot be empty")
    if len(val) > 200:
        raise AdapterError("INVALID_ARG", f"Inspection item text too long ({len(val)} > 200): {val[:40]!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise AdapterError("INVALID_ARG", "Inspection item text contains forbidden control characters")
    try:
        val.encode("gb18030")
    except UnicodeEncodeError as exc:
        raise AdapterError("ENCODING_ERROR", f"Inspection item text cannot be encoded in GB18030: {exc}") from exc
    return val


def _parse_item_overrides(raw: Any) -> tuple[tuple[str, str, str], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise AdapterError("INVALID_ARG", "item_overrides must be a list of objects")
    if len(raw) > 35:
        raise AdapterError("INVALID_ARG", "item_overrides cannot exceed 35 entries")
    parsed: list[tuple[str, str, str]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise AdapterError("INVALID_ARG", f"item_overrides[{idx}] must be an object")
        has_slot = entry.get("slot") is not None
        has_match = entry.get("match") is not None and str(entry.get("match")).strip() != ""
        if has_slot == has_match:
            raise AdapterError(
                "INVALID_ARG",
                f"item_overrides[{idx}] must specify exactly one of 'slot' (1..35) or 'match'.",
            )
        if "text" not in entry or entry["text"] is None:
            raise AdapterError("INVALID_ARG", f"item_overrides[{idx}] requires 'text' (use '' to clear slot).")
        new_text = _sanitize_item_text(entry["text"], allow_empty=True)
        if has_slot:
            slot_no = _validate_positive_int(f"item_overrides[{idx}].slot", entry["slot"], min_val=1, max_val=35)
            parsed.append(("slot", str(slot_no), new_text))
        else:
            match_key = _sanitize_item_text(entry["match"], allow_empty=False)
            parsed.append(("match", match_key, new_text))
    return tuple(parsed)


def extract_slots_summary(lines: list[str]) -> list[dict[str, Any]]:
    """Extract non-empty inspection items with 1-based slot numbers from a 162/165-line template."""
    middle = extract_template_middle_lines(lines)
    if len(middle) != 137:
        return []
    out: list[dict[str, Any]] = []
    for slot_no, start_idx, stride in QA_TXT_SLOTS:
        rel = start_idx - 20
        text = str(middle[rel] or "").strip()
        if not text:
            continue
        maj_val = str(middle[rel + 1] or "").strip()
        min_val = str(middle[rel + 2] or "").strip() if stride == 4 else ""
        out.append({"slot": slot_no, "text": text, "maj": maj_val, "min": min_val})
    return out


def apply_item_overrides(
    template_lines: list[str],
    overrides: tuple[tuple[str, str, str], ...],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Apply targeted slot/substring overrides to a standard 162/165-line template."""
    if not overrides:
        return list(template_lines), []
    middle = extract_template_middle_lines(template_lines)
    if len(middle) != 137:
        raise AdapterError(
            "INVALID_TEMPLATE",
            f"item_overrides requires a standard 35-slot template (137 middle lines), got {len(middle)}.",
        )
    new_lines = list(template_lines[:20]) + list(middle) + list(template_lines[157:162])
    if len(new_lines) < 162:
        new_lines.extend(["0", "0", "0", "∕", ""][: 162 - len(new_lines)])
    changes: list[dict[str, Any]] = []
    for kind, key, new_text in overrides:
        if kind == "slot":
            target_slot = int(key)
            _, start_idx, stride = QA_TXT_SLOTS[target_slot - 1]
        else:
            hits: list[tuple[int, int, int]] = []
            for slot_no, start_idx, stride in QA_TXT_SLOTS:
                if key in new_lines[start_idx]:
                    hits.append((slot_no, start_idx, stride))
            if not hits:
                raise AdapterError(
                    "OVERRIDE_MATCH_NOT_FOUND",
                    f"No inspection item matched substring {key!r}.",
                )
            if len(hits) > 1:
                raise AdapterError(
                    "OVERRIDE_MATCH_AMBIGUOUS",
                    f"Substring {key!r} matched {len(hits)} inspection items (slots {[h[0] for h in hits]}); "
                    "use a more specific substring or explicit slot number.",
                    details={"matched_slots": [h[0] for h in hits]},
                )
            target_slot, start_idx, stride = hits[0]
        old_text = new_lines[start_idx]
        new_lines[start_idx] = new_text
        if not new_text:
            for offset in range(1, stride):
                new_lines[start_idx + offset] = ""
        else:
            if not new_lines[start_idx + 1]:
                new_lines[start_idx + 1] = "0"
            if stride == 4 and not new_lines[start_idx + 2]:
                new_lines[start_idx + 2] = "0"
            new_lines[start_idx + stride - 1] = ""
        changes.append({"slot": target_slot, "before": old_text, "after": new_text})
    return new_lines, changes


def _clean_excel_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float):
        if val.is_integer():
            return str(int(val))
        return f"{val:g}"
    return str(val).replace("\r", " ").replace("\n", " ").strip()


def _normalize_excel_aql_val(raw: str, default: str) -> str:
    val = raw.strip()
    if not val:
        return default
    canon = _canonicalize_aql_str(val)
    if canon is not None:
        return canon
    return default


def _read_excel_grid(path: Path) -> list[list[str]]:
    ext = path.suffix.lower()
    if ext == ".xls":
        try:
            import xlrd  # type: ignore[import-untyped]
        except ImportError as exc:
            raise AdapterError(
                "MISSING_DEPENDENCY",
                "xlrd is required to parse .xls QA templates; install xlrd in the gateway Python venv.",
            ) from exc
        wb = xlrd.open_workbook(str(path))
        sh = wb.sheet_by_index(0)
        return [
            [_clean_excel_cell(sh.cell_value(r, c)) for c in range(min(sh.ncols, 12))]
            for r in range(min(sh.nrows, 50))
        ]
    if ext == ".xlsx":
        try:
            import openpyxl  # type: ignore[import-untyped]
        except ImportError as exc:
            raise AdapterError(
                "MISSING_DEPENDENCY",
                "openpyxl is required to parse .xlsx QA templates; install openpyxl in the gateway Python venv.",
            ) from exc
        wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
        try:
            sh = wb.worksheets[0]
            rows: list[list[str]] = []
            for r_idx, row in enumerate(sh.iter_rows(min_row=1, max_row=50, min_col=1, max_col=12, values_only=True)):
                if r_idx >= 50:
                    break
                rows.append([_clean_excel_cell(v) for v in row])
            return rows
        finally:
            wb.close()
    raise AdapterError("UNSUPPORTED_FILE_TYPE", f"Unsupported Excel extension: {ext}")


def _cell_at(grid: list[list[str]], row_1based: int, col_1based: int) -> str:
    r = row_1based - 1
    c = col_1based - 1
    if r < 0 or r >= len(grid) or c < 0 or c >= len(grid[r]):
        return ""
    return grid[r][c]


def _normalize_flag_cell(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if s in _NA_FLAG_TOKENS:
        return "—"
    return "0"


def build_template_lines_from_items(
    items: list[Any],
    *,
    model_spec: str = "",
    voltage: str = "",
    dest_country: str = "",
    item_no: str = "",
    aql_cr: str = "0",
    aql_maj: str = "1.0",
    aql_min: str = "2.5",
    mode_line: str = "■抽检  □全检",
    items_line: str = "■电性能■包装■附件",
    inspector: str = "",
) -> tuple[list[str], int]:
    """Build a standard 162-line GB18030 QA template from 1..35 structured items."""
    if not isinstance(items, list) or not items:
        raise AdapterError("INVALID_ARG", "items must be a non-empty list of 1..35 inspection items.")
    if len(items) > 35:
        raise AdapterError(
            "TOO_MANY_ITEMS",
            f"QA template supports at most 35 inspection items, got {len(items)}.",
        )

    slot_map: dict[int, tuple[str, str, str]] = {}
    next_auto_slot = 1
    for idx, raw in enumerate(items):
        if isinstance(raw, str):
            text = _sanitize_item_text(raw, allow_empty=False)
            maj_v, min_v = "0", "0"
            slot_no = next_auto_slot
        elif isinstance(raw, dict):
            text = _sanitize_item_text(raw.get("text"), allow_empty=False)
            maj_v = "—" if bool(raw.get("maj_na", False)) else "0"
            min_v = "—" if bool(raw.get("min_na", False)) else "0"
            if raw.get("slot") is not None:
                slot_no = _validate_positive_int(f"items[{idx}].slot", raw["slot"], min_val=1, max_val=35)
            else:
                slot_no = next_auto_slot
        else:
            raise AdapterError("INVALID_ARG", f"items[{idx}] must be a string or object.")
        while slot_no in slot_map and next_auto_slot <= 35:
            next_auto_slot += 1
            if not (isinstance(raw, dict) and raw.get("slot") is not None):
                slot_no = next_auto_slot
        if slot_no < 1 or slot_no > 35:
            raise AdapterError("TOO_MANY_ITEMS", "Item slot exceeds maximum 35 slots.")
        if slot_no in slot_map:
            raise AdapterError("INVALID_ARG", f"Duplicate slot number {slot_no} in items.")
        slot_map[slot_no] = (text, maj_v, min_v)
        next_auto_slot = max(next_auto_slot, slot_no + 1)

    header = [
        "TEMPLATE",  # [0]
        model_spec,  # [1]
        voltage,  # [2]
        dest_country,  # [3]
        "",  # [4] 订单号
        "0",  # [5] 订单数
        "∕",  # [6] 周期码
        dt.date.today().isoformat(),  # [7]
        "0",  # [8] 送检数
        "0",  # [9] 抽样数
        _normalize_aql("aql_cr", aql_cr, "0"),  # [10]
        _normalize_aql("aql_maj", aql_maj, "1.0"),  # [11]
        _normalize_aql("aql_min", aql_min, "2.5"),  # [12]
        item_no,  # [13]
        mode_line or "■抽检  □全检",  # [14]
        items_line or "■电性能■包装■附件",  # [15]
        "0",  # [16]
        "0",  # [17]
        "0",  # [18]
        "合格",  # [19]
    ]
    middle: list[str] = []
    for slot_no, _, stride in QA_TXT_SLOTS:
        entry = slot_map.get(slot_no)
        if entry is None:
            middle.extend([""] * stride)
        else:
            text, maj_v, min_v = entry
            if stride == 3:
                middle.extend([text, maj_v, ""])
            else:
                middle.extend([text, maj_v, min_v, ""])
    footer = ["0", "0", "0", "∕", inspector]
    lines = header + middle + footer
    assert len(lines) == 162
    encode_qa_txt_bytes(lines)
    return lines, len(slot_map)


def _split_txt_lines(text: str) -> list[str]:
    """Split text strictly on CR/LF boundaries (never on \\v, \\f, \\x85, \\u2028, \\u2029)."""
    if not text:
        return []
    lines = _LINE_SPLIT_RE.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _decode_qa_txt_bytes(raw: bytes, *, source_name: str = "") -> list[str]:
    """Decode QA .txt file safely (supports both modern UTF-8/BOM and legacy GB18030)."""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return _split_txt_lines(raw.decode("utf-8-sig"))
        except UnicodeDecodeError as exc:
            raise AdapterError("ENCODING_ERROR", f"Cannot decode UTF-8 QA .txt {source_name!r}: {exc}") from exc
    try:
        return _split_txt_lines(raw.decode("utf-8"))
    except UnicodeDecodeError:
        try:
            return _split_txt_lines(raw.decode("gb18030"))
        except UnicodeDecodeError as exc:
            raise AdapterError("ENCODING_ERROR", f"Cannot decode QA .txt {source_name!r} as UTF-8 or GB18030: {exc}") from exc


def _reset_middle_item_results(middle: list[str]) -> list[str]:
    """Reset historical per-item defect counts and notes to clean '0' while preserving '—' N/A markers."""
    if len(middle) != 137:
        return list(middle)
    out = list(middle)
    for _, start_idx, stride in QA_TXT_SLOTS:
        rel = start_idx - 20
        text = str(out[rel]).strip()
        if not text:
            for k in range(stride):
                out[rel + k] = ""
            continue
        out[rel + 1] = "—" if _normalize_flag_cell(out[rel + 1]) == "—" else "0"
        if stride == 4:
            out[rel + 2] = "—" if _normalize_flag_cell(out[rel + 2]) == "—" else "0"
            out[rel + 3] = ""  # Clear historical defect note
        else:
            out[rel + 2] = ""  # Clear historical defect note
    return out


def _is_official_qa_template_lines(lines: list[str]) -> bool:
    """Detect official Technical Dept 42-line SKU template format (\\ZLGL\\技术资料\\QA模板\\<SKU>\\<SKU>.txt).

    Empirical factory catalog (1,035 SKUs) has 42-44 lines (VB6 export trailing blank lines);
    41 lines is also accepted when line [41] is empty without a trailing CRLF.
    """
    if len(lines) < 41 or len(lines) > 60:
        return False
    if any(str(x).strip() != "" for x in lines[42:]):
        return False
    maj = _canonicalize_aql_str(str(lines[1]).strip())
    minor = _canonicalize_aql_str(str(lines[2]).strip())
    valid_aqls = set(AQL_AC_TABLE.keys()) | {"0"}
    if maj not in valid_aqls or minor not in valid_aqls:
        return False
    flag_cells = list(lines[38:42])
    if len(flag_cells) < 4:
        flag_cells.extend([""] * (4 - len(flag_cells)))
    if any(str(x).strip().lower() not in _OFFICIAL_FLAG_ALLOWED for x in flag_cells):
        return False
    return any(str(x).strip() != "" for x in lines[3:38])


def parse_official_qa_template_lines(
    lines: list[str],
    *,
    item_no: str = "",
    model_spec: str = "",
) -> dict[str, Any]:
    """Convert official 42-line factory QA template into standard 162-line QMS QA template data.

    Verified against \\ZLGL\\技术资料\\QA模板\\<SKU>\\<SKU>.txt and live 166-line records:
      [0]      = default voltage (e.g. '120V' or '/')
      [1]      = Maj AQL (e.g. '1.0')
      [2]      = Min AQL (e.g. '4.0' or '2.5')
      [3..37]  = 35 fixed inspection item slots (blank line = empty slot)
      [38..39] = Slot 15 (▲抗电强度) [Cr_flag, Maj_flag] ('0', '', or N/A dash/slash)
      [40..41] = Slot 16 (▲接地电阻) [Cr_flag, Maj_flag] ('0', '', or N/A dash/slash)
    """
    if not _is_official_qa_template_lines(lines):
        raise AdapterError(
            "INVALID_TEMPLATE",
            f"File does not match official 42-line QA template layout (lines={len(lines)}).",
        )
    raw_volt = str(lines[0]).strip()
    voltage = "" if raw_volt in ("", "/", "∕") else raw_volt
    aql_cr = "0"
    aql_maj = _normalize_excel_aql_val(str(lines[1]), "1.0")
    aql_min = _normalize_excel_aql_val(str(lines[2]), "2.5")

    flag_cells = list(lines[38:42])
    if len(flag_cells) < 4:
        flag_cells.extend([""] * (4 - len(flag_cells)))
    s15_f1_na = _normalize_flag_cell(str(flag_cells[0])) == "—"
    s15_f2_na = _normalize_flag_cell(str(flag_cells[1])) == "—"
    s16_f1_na = _normalize_flag_cell(str(flag_cells[2])) == "—"
    s16_f2_na = _normalize_flag_cell(str(flag_cells[3])) == "—"

    structured_items: list[dict[str, Any]] = []
    for slot_no in range(1, 36):
        text = str(lines[2 + slot_no]).strip()
        if not text:
            continue
        if slot_no == 15:
            maj_na, min_na = s15_f1_na, s15_f2_na
        elif slot_no == 16:
            maj_na, min_na = s16_f1_na, s16_f2_na
        else:
            maj_na, min_na = False, False
        structured_items.append(
            {
                "slot": slot_no,
                "text": text,
                "maj_na": maj_na,
                "min_na": min_na,
            }
        )

    if not structured_items:
        raise AdapterError("INVALID_TEMPLATE", "Official QA template contains no inspection items.")

    std_lines, _ = build_template_lines_from_items(
        structured_items,
        model_spec=model_spec,
        voltage=voltage,
        item_no=item_no,
        aql_cr=aql_cr,
        aql_maj=aql_maj,
        aql_min=aql_min,
    )
    return {
        "lines": std_lines,
        "model_spec": model_spec,
        "voltage": voltage,
        "dest_country": "",
        "item_no": item_no,
        "aql": {"cr": aql_cr, "maj": aql_maj, "min": aql_min},
        "items": extract_slots_summary(std_lines),
        "source_format": "official_sku_txt",
    }


def _find_official_sku_template(item_no: str) -> Path | None:
    """Locate \\ZLGL\\技术资料\\QA模板\\<SKU>\\<SKU>.txt for a validated ERP item_no (fail-closed on symlinks)."""
    code = str(item_no or "").strip().upper()
    if not _is_safe_official_sku(code):
        return None
    odir = _official_template_dir()
    for cand in (odir / code / f"{code}.txt", odir / f"{code}.txt"):
        resolved = _resolve_file_under_dir(cand, odir)
        if resolved is not None:
            return resolved
    return None


def _inspect_official_sku_template(item_no: str) -> dict[str, Any] | None:
    code = str(item_no or "").strip().upper()
    path = _find_official_sku_template(code)
    if path is None:
        return None
    try:
        raw_lines = _decode_qa_txt_bytes(_read_txt_bytes_safe(path), source_name=path.name)
        parsed = parse_official_qa_template_lines(raw_lines, item_no=code)
    except (OSError, AdapterError) as exc:
        return {
            "valid": False,
            "template_ref": f"official:{code}",
            "item_no": code,
            "txt_path": str(path),
            "error": str(exc),
        }
    return {
        "valid": True,
        "template_ref": f"official:{code}",
        "item_no": code,
        "voltage": parsed["voltage"],
        "aql": parsed["aql"],
        "item_count": len(parsed["items"]),
        "txt_path": str(path),
    }


def parse_qa_source_file(path: Path) -> dict[str, Any]:
    """Parse a user-sent .xls/.xlsx/.txt QA inspection sheet into standard 162-line template data."""
    ext = path.suffix.lower()
    if ext == ".txt":
        lines = _decode_qa_txt_bytes(_read_txt_bytes_safe(path), source_name=path.name)
        if _is_official_qa_template_lines(lines):
            stem_code = path.stem.strip().upper()
            inferred_item = stem_code if _is_safe_official_sku(stem_code) else ""
            return parse_official_qa_template_lines(lines, item_no=inferred_item)
        middle = extract_template_middle_lines(lines)
        if len(middle) != 137:
            raise AdapterError(
                "INVALID_TEMPLATE",
                f"Text file {path.name!r} is not a standard 35-slot QA .txt template (middle={len(middle)}, expected 137).",
            )
        clean_middle = _reset_middle_item_results(middle)
        base_lines = list(lines[:20]) + clean_middle + ["0", "0", "0", "∕", ""]
        tpl_aql = extract_template_aql(base_lines)
        return {
            "lines": base_lines,
            "model_spec": base_lines[1] if len(base_lines) > 1 else "",
            "voltage": base_lines[2] if len(base_lines) > 2 else "",
            "dest_country": base_lines[3] if len(base_lines) > 3 else "",
            "item_no": base_lines[13] if len(base_lines) > 13 else "",
            "aql": {"cr": tpl_aql[0] or "0", "maj": tpl_aql[1] or "1.0", "min": tpl_aql[2] or "2.5"},
            "items": extract_slots_summary(base_lines),
            "source_format": "txt",
        }

    grid = _read_excel_grid(path)
    if len(grid) < 10:
        raise AdapterError("INVALID_TEMPLATE", f"Excel sheet {path.name!r} has too few rows ({len(grid)}).")

    # Verify standard QMS QA sheet layout (header row 3 has 型号, row 7 has 检验项目)
    r3_label = _cell_at(grid, 3, 1)
    r7_label = _cell_at(grid, 7, 1)
    if "型号" not in r3_label and "检验项目" not in r7_label:
        raise AdapterError(
            "INVALID_TEMPLATE",
            f"Excel sheet {path.name!r} does not match the NuVo/Kustom QA inspection form layout "
            f"(expected '型号' at A3 and '检验项目' at A7, got {r3_label!r} / {r7_label!r}).",
        )

    model_spec = _cell_at(grid, 3, 3)
    voltage = _cell_at(grid, 3, 5)
    dest_country = _cell_at(grid, 3, 7)
    item_no = _cell_at(grid, 6, 11)  # K6 holds ERP item_no (e.g. 02A2060G21AQ)
    aql_cr = _normalize_excel_aql_val(_cell_at(grid, 5, 8), "0")
    aql_maj = _normalize_excel_aql_val(_cell_at(grid, 5, 9), "1.0")
    aql_min = _normalize_excel_aql_val(_cell_at(grid, 5, 10), "2.5")
    mode_line = _cell_at(grid, 6, 3) or "■抽检  □全检"
    items_line = _cell_at(grid, 6, 5) or "■电性能■包装■附件"

    def _slot_flags(r_1based: int, text: str) -> tuple[bool, bool]:
        # Safety critical rows (Row 22/23 or ▲ marked items: 抗电强度/接地电阻) use Col H(8)=Cr & Col I(9)=Maj;
        # regular rows use Col I(9)=Maj & Col J(10)=Min.
        is_safety_row = r_1based in (22, 23) or "▲" in text
        if is_safety_row:
            col8 = _cell_at(grid, r_1based, 8)
            col9 = _cell_at(grid, r_1based, 9)
            if col8 or _normalize_flag_cell(col9) == "—":
                return (
                    _normalize_flag_cell(col8) == "—",
                    _normalize_flag_cell(col9) == "—",
                )
        return (
            _normalize_flag_cell(_cell_at(grid, r_1based, 9)) == "—",
            _normalize_flag_cell(_cell_at(grid, r_1based, 10)) == "—",
        )

    # QALR.frm maps Excel rows 8..31 (24 rows) and 33..43 (11 rows) -> 35 fixed slots (row 32 is normally blank).
    row32_text = _cell_at(grid, 32, 2)
    structured_items: list[dict[str, Any]] = []
    if not row32_text:
        excel_rows = [*range(8, 32), *range(33, 44)]  # exact 35 slots
        for slot_no, r_1based in enumerate(excel_rows, 1):
            text = _cell_at(grid, r_1based, 2)
            if not text:
                continue
            f1_na, f2_na = _slot_flags(r_1based, text)
            structured_items.append(
                {
                    "slot": slot_no,
                    "text": text,
                    "maj_na": f1_na,
                    "min_na": f2_na,
                }
            )
    else:
        # Row 32 is populated: compact all non-empty rows in 8..43 into slots 1..35 (error if > 35).
        for r_1based in range(8, 44):
            text = _cell_at(grid, r_1based, 2)
            if not text:
                continue
            f1_na, f2_na = _slot_flags(r_1based, text)
            structured_items.append(
                {
                    "text": text,
                    "maj_na": f1_na,
                    "min_na": f2_na,
                }
            )

    if not structured_items:
        raise AdapterError("INVALID_TEMPLATE", f"No inspection items found in column B (rows 8..43) of {path.name!r}.")

    lines, _ = build_template_lines_from_items(
        structured_items,
        model_spec=model_spec,
        voltage=voltage,
        dest_country=dest_country,
        item_no=item_no,
        aql_cr=aql_cr,
        aql_maj=aql_maj,
        aql_min=aql_min,
        mode_line=mode_line,
        items_line=items_line,
    )
    return {
        "lines": lines,
        "model_spec": model_spec,
        "voltage": voltage,
        "dest_country": dest_country,
        "item_no": item_no,
        "aql": {"cr": aql_cr, "maj": aql_maj, "min": aql_min},
        "items": extract_slots_summary(lines),
        "source_format": ext.lstrip("."),
    }


def list_saved_templates(*, model_spec: str = "", item_no: str = "") -> list[dict[str, Any]]:
    tdir = _template_dir()
    if not tdir.exists() or not tdir.is_dir():
        return []
    m_low = model_spec.strip().lower()
    i_low = item_no.strip().lower()
    results: list[dict[str, Any]] = []
    for txt_path in sorted(tdir.glob("*.txt")):
        name = txt_path.stem
        meta_path = tdir / f"{name}.meta.json"
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                parsed = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    meta = parsed
            except (OSError, json.JSONDecodeError):
                meta = {}
        rec_model = str(meta.get("model_spec") or "")
        rec_item = str(meta.get("item_no") or "")
        if m_low and m_low not in rec_model.lower() and m_low not in name.lower():
            continue
        if i_low and i_low != rec_item.lower() and i_low not in name.lower():
            continue
        results.append(
            {
                "template_name": name,
                "model_spec": rec_model,
                "item_no": rec_item,
                "voltage": str(meta.get("voltage") or ""),
                "dest_country": str(meta.get("dest_country") or ""),
                "aql": meta.get("aql"),
                "item_count": meta.get("item_count"),
                "updated_by": str(meta.get("updated_by") or ""),
                "updated_at": str(meta.get("updated_at") or ""),
                "source": str(meta.get("source") or ""),
                "txt_path": str(txt_path),
            }
        )
    return results


def _append_local_audit(event: dict[str, Any]) -> None:
    log_path = Path(_audit_log_path())
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        # Never hide an already-committed template save behind an audit path error
        pass


def _validate_template_ref(raw_tpl: Any, *, field_name: str = "template_record") -> tuple[str, str]:
    """Validate template reference string and return (prefix_kind, cleaned_body)."""
    raw = str(raw_tpl or "").strip()
    if not raw:
        raise AdapterError("TEMPLATE_REQUIRED", f"{field_name} is required when no historical template was resolved.")
    low = raw.lower()
    prefix = ""
    body = raw
    if low.startswith("tpl:"):
        prefix = "tpl"
        body = raw[4:].strip()
    elif low.startswith("official:"):
        prefix = "official"
        body = raw[9:].strip()
    if (
        not body
        or len(body) > 120
        or body.startswith("-")
        or ".." in body
        or "/" in body
        or "\\" in body
        or ":" in body
        or any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_TEXT_CHARS for ch in body)
    ):
        raise AdapterError("INVALID_ARG", f"Invalid {field_name}: {raw_tpl!r}")
    return prefix, body


def _load_and_normalize_template_file(resolved_path: Path, *, item_no_hint: str = "") -> list[str]:
    """Decode a resolved .txt template and normalize 42-line official format into 162-line layout."""
    loaded = _decode_qa_txt_bytes(_read_txt_bytes_safe(resolved_path), source_name=resolved_path.name)
    if _is_official_qa_template_lines(loaded):
        stem = item_no_hint or resolved_path.stem.strip().upper()
        inferred = stem if _is_safe_official_sku(stem) else ""
        return list(parse_official_qa_template_lines(loaded, item_no=inferred)["lines"])
    return loaded


def load_template_lines(txt_dir: Path, template_record: str) -> tuple[Path, list[str]]:
    """Safely load a template .txt (GB18030) from qa-templates, official SKU dir, or historical txt_dir.

    Lookup order matches automatic resolution: saved (qa-templates) -> official SKU -> historical (QA检验记录).
    All resolved file paths are symlink-checked against their base directory (fail-closed).
    """
    prefix, body = _validate_template_ref(template_record, field_name="template_record")

    if prefix == "official":
        sku = body[:-4].strip() if body.lower().endswith(".txt") else body
        if not _is_safe_official_sku(sku):
            raise AdapterError("INVALID_ARG", f"Invalid official SKU in template_record: {template_record!r}")
        opath = _find_official_sku_template(sku)
        if opath is None:
            raise AdapterError(
                "TEMPLATE_NOT_FOUND",
                f"Official QA template not found for item_no={sku!r}",
                details={"item_no": sku, "official_template_dir": str(_official_template_dir())},
            )
        parsed = parse_official_qa_template_lines(
            _decode_qa_txt_bytes(_read_txt_bytes_safe(opath), source_name=opath.name),
            item_no=sku.upper(),
        )
        return opath, list(parsed["lines"])

    fname = body if body.lower().endswith(".txt") else f"{body}.txt"

    # 1. Check saved template library first
    tdir = _template_dir()
    tpath = _resolve_file_under_dir(tdir / fname, tdir)
    if tpath is not None:
        return tpath, _load_and_normalize_template_file(tpath)

    # 2. Check official SKU dir, then historical QA检验记录 dir unless caller explicitly pinned tpl:
    if prefix != "tpl":
        sku = body[:-4].strip() if body.lower().endswith(".txt") else body
        opath = _find_official_sku_template(sku)
        if opath is not None:
            parsed = parse_official_qa_template_lines(
                _decode_qa_txt_bytes(_read_txt_bytes_safe(opath), source_name=opath.name),
                item_no=sku.upper(),
            )
            return opath, list(parsed["lines"])
        hpath = _resolve_file_under_dir(txt_dir / fname, txt_dir)
        if hpath is not None:
            return hpath, _load_and_normalize_template_file(hpath)

    raise AdapterError(
        "TEMPLATE_NOT_FOUND",
        f"Template .txt not found: {fname}",
        details={"template_record": body, "template_dir": str(tdir), "txt_dir": str(txt_dir)},
    )


def render_qa_txt_lines(spec: QaDraftSpec, template_lines: list[str], *, audited_hint: bool | None = None) -> list[str]:
    """Render unaudited QA .txt lines (162 lines for standard templates), resetting old defect counts."""
    middle = _reset_middle_item_results(extract_template_middle_lines(template_lines, audited_hint=audited_hint))
    mode_line = "□抽检  ■全检" if spec.is_full_inspect else "■抽检  □全检"
    items_line = (
        f"{'■' if spec.check_elec else '□'}电性能"
        f"{'■' if spec.check_pkg else '□'}包装"
        f"{'■' if spec.check_acc else '□'}附件"
    )
    header = [
        spec.qa_no,  # [0] 检验编号 (updated inside PS1 tx if auto-allocated)
        spec.model_spec,  # [1] 型号规格
        spec.voltage,  # [2] 工作电压
        spec.dest_country,  # [3] 销往国
        spec.order_no,  # [4] 订单号
        str(spec.order_qty),  # [5] 订单数
        spec.cycle_code or "∕",  # [6] 周期码
        spec.inspect_date,  # [7] 检验日期
        str(spec.inspected_qty),  # [8] 送检数
        str(spec.sample_qty),  # [9] 抽样数
        spec.aql_cr,  # [10] AQL cr
        spec.aql_maj,  # [11] AQL maj
        spec.aql_min,  # [12] AQL min
        spec.item_no,  # [13] 物料编码
        mode_line,  # [14] 检验方式
        items_line,  # [15] 检验项目
        spec.ac_cr,  # [16] 致命缺陷 Ac
        spec.ac_maj,  # [17] 重缺陷 Ac
        spec.ac_min,  # [18] 轻缺陷 Ac
        spec.result,  # [19] 检验结果
    ]
    footer = [
        str(spec.cr_defects),  # [157] CR 不合格数
        str(spec.maj_defects),  # [158] Maj 不合格数
        str(spec.min_defects),  # [159] Min 不合格数
        spec.remark or "∕",  # [160] 备注
        spec.inspector,  # [161] 检验员
    ]
    return header + middle + footer


def encode_qa_txt_bytes(lines: list[str]) -> bytes:
    """Encode rendered QA .txt lines in GB18030 with CRLF line endings."""
    content = "\r\n".join(lines) + "\r\n"
    try:
        return content.encode("gb18030")
    except UnicodeEncodeError as exc:
        raise AdapterError("ENCODING_ERROR", f"Cannot encode QA .txt as GB18030: {exc}") from exc


def extract_template_aql(template_lines: list[str]) -> tuple[str | None, str | None, str | None]:
    """Read valid standard AQL values from historical template .txt lines [10]/[11]/[12]."""
    if len(template_lines) < 13:
        return (None, None, None)
    out: list[str | None] = []
    for idx in (10, 11, 12):
        raw = str(template_lines[idx] or "").strip()
        if not raw or not _AQL_RE.match(raw):
            out.append(None)
            continue
        try:
            norm = _normalize_aql(f"template_line_{idx}", raw, "")
        except AdapterError:
            out.append(None)
            continue
        out.append(norm)
    return (out[0], out[1], out[2])


def parse_draft_spec(
    args: dict[str, Any],
    inspector: str,
    *,
    template_aql: tuple[str | None, str | None, str | None] | None = None,
) -> QaDraftSpec:
    # Block inspector spoofing via arguments
    raw_insp_arg = args.get("inspector")
    if raw_insp_arg is not None and str(raw_insp_arg).strip() and str(raw_insp_arg).strip() != inspector:
        raise AdapterError(
            "INSPECTOR_OVERRIDE_FORBIDDEN",
            "Inspector name is strictly bound to caller identity and cannot be overridden by arguments.",
            details={"caller_inspector": inspector, "requested_inspector": str(raw_insp_arg).strip()},
        )

    qa_no = _validate_qa_no(args.get("qa_no"))
    order_no = _validate_text("order_no", args.get("order_no"), required=True, max_len=64)
    product_name = _validate_text("product_name", args.get("product_name"), required=True, max_len=100)
    model_spec = _validate_text("model_spec", args.get("model_spec"), required=True, max_len=100)
    item_no = _validate_code("item_no", args.get("item_no"), required=True).upper()
    cycle_code = _validate_text("cycle_code", args.get("cycle_code"), required=False, max_len=40)
    dest_country = _validate_text("dest_country", args.get("dest_country"), required=False, max_len=60)
    voltage = _validate_text("voltage", args.get("voltage"), required=False, max_len=40)
    inspect_date = _validate_date(args.get("inspect_date"))

    order_qty = _validate_positive_int("order_qty", args.get("order_qty"), min_val=1)
    inspected_qty = _validate_positive_int("inspected_qty", args.get("inspected_qty"), min_val=1)
    sample_qty = _validate_positive_int("sample_qty", args.get("sample_qty"), min_val=1)

    raw_minor = args.get("sample_qty_minor")
    if raw_minor is None or str(raw_minor).strip() == "":
        sample_qty_minor = str(sample_qty)
        minor_n = sample_qty
    else:
        minor_n = _validate_positive_int("sample_qty_minor", raw_minor, min_val=1)
        sample_qty_minor = str(minor_n)

    defect_qty = _validate_positive_int("defect_qty", args.get("defect_qty", 0), min_val=0)
    is_full_inspect = _validate_bool("is_full_inspect", args.get("is_full_inspect"), False)
    base_qty = inspected_qty if is_full_inspect else sample_qty
    pass_qty = max(0, base_qty - defect_qty)

    result = str(args.get("result") or "合格").strip()
    if result not in ALLOWED_RESULTS:
        raise AdapterError(
            "INVALID_ARG",
            f"Invalid result {result!r}; allowed: {', '.join(ALLOWED_RESULTS)}",
        )
    defect_reason = _validate_text("defect_reason", args.get("defect_reason"), required=False, max_len=200)
    remark = _validate_text("remark", args.get("remark"), required=False, max_len=200)

    tpl_cr, tpl_maj, tpl_min = template_aql if template_aql is not None else (None, None, None)
    aql_cr = _normalize_aql("aql_cr", args.get("aql_cr"), tpl_cr or "0")
    aql_maj = _normalize_aql("aql_maj", args.get("aql_maj"), tpl_maj or "1.0")
    aql_min = _normalize_aql("aql_min", args.get("aql_min"), tpl_min or "2.5")

    ac_cr = _resolve_ac("ac_cr", args.get("ac_cr"), sample_qty, aql_cr)
    ac_maj = _resolve_ac("ac_maj", args.get("ac_maj"), sample_qty, aql_maj)
    ac_min = _resolve_ac("ac_min", args.get("ac_min"), minor_n, aql_min)

    cr_defects = _validate_positive_int("cr_defects", args.get("cr_defects", 0), min_val=0)
    maj_defects = _validate_positive_int("maj_defects", args.get("maj_defects", 0), min_val=0)
    min_defects = _validate_positive_int("min_defects", args.get("min_defects", 0), min_val=0)

    check_elec = _validate_bool("check_elec", args.get("check_elec"), True)
    check_acc = _validate_bool("check_acc", args.get("check_acc"), True)
    check_pkg = _validate_bool("check_pkg", args.get("check_pkg"), True)
    if not (check_elec or check_acc or check_pkg):
        raise AdapterError("INVALID_ARG", "At least one of check_elec, check_acc, check_pkg must be true.")

    raw_rej = args.get("reject_categories")
    reject_categories: tuple[str, ...] = ()
    if raw_rej is not None:
        if not isinstance(raw_rej, list):
            raise AdapterError("INVALID_ARG", "reject_categories must be a list of strings")
        cleaned: list[str] = []
        for cat in raw_rej:
            c = str(cat).strip().lower()
            if c not in ALLOWED_REJECT_CATEGORIES:
                raise AdapterError(
                    "INVALID_ARG",
                    f"Invalid reject category {cat!r}; allowed: {', '.join(ALLOWED_REJECT_CATEGORIES)}",
                )
            if c not in cleaned:
                cleaned.append(c)
        if not is_full_inspect and result != "合格":
            enabled_map = {"elec": check_elec, "acc": check_acc, "pkg": check_pkg}
            for c in cleaned:
                if not enabled_map[c]:
                    raise AdapterError(
                        "INVALID_ARG",
                        f"reject_categories contains {c!r}, but that inspection category is disabled.",
                    )
        reject_categories = tuple(cleaned)
    elif not is_full_inspect and result != "合格":
        if check_elec:
            reject_categories = ("elec",)
        elif check_acc:
            reject_categories = ("acc",)
        else:
            reject_categories = ("pkg",)

    is_recheck = _validate_bool("is_recheck", args.get("is_recheck"), False)
    allow_dup = _validate_bool("allow_dup", args.get("allow_dup"), False)

    raw_tpl = args.get("template_record")
    template_record = ""
    if raw_tpl is not None and str(raw_tpl).strip():
        template_record = str(raw_tpl).strip()
        _validate_template_ref(template_record, field_name="template_record")

    raw_src = args.get("source_file")
    source_file = str(raw_src).strip() if raw_src is not None and str(raw_src).strip() else ""
    if source_file and template_record:
        raise AdapterError(
            "INVALID_ARG",
            "Specify either template_record or source_file, not both.",
        )
    item_overrides = _parse_item_overrides(args.get("item_overrides"))

    return QaDraftSpec(
        qa_no=qa_no,
        order_no=order_no,
        product_name=product_name,
        model_spec=model_spec,
        item_no=item_no,
        cycle_code=cycle_code,
        dest_country=dest_country,
        voltage=voltage,
        inspect_date=inspect_date,
        order_qty=order_qty,
        inspected_qty=inspected_qty,
        sample_qty=sample_qty,
        sample_qty_minor=sample_qty_minor,
        pass_qty=pass_qty,
        defect_qty=defect_qty,
        result=result,
        defect_reason=defect_reason,
        remark=remark,
        aql_cr=aql_cr,
        aql_maj=aql_maj,
        aql_min=aql_min,
        ac_cr=ac_cr,
        ac_maj=ac_maj,
        ac_min=ac_min,
        cr_defects=cr_defects,
        maj_defects=maj_defects,
        min_defects=min_defects,
        is_full_inspect=is_full_inspect,
        check_elec=check_elec,
        check_acc=check_acc,
        check_pkg=check_pkg,
        reject_categories=reject_categories,
        is_recheck=is_recheck,
        template_record=template_record,
        source_file=source_file,
        item_overrides=item_overrides,
        allow_dup=allow_dup,
        inspector=inspector,
    )


def _preview_secret() -> str:
    secret = str(os.environ.get("NUVO_PREVIEW_SECRET") or "").strip()
    if not secret:
        raise AdapterError(
            "PREVIEW_SECRET_UNCONFIGURED",
            "NUVO_PREVIEW_SECRET env var must be configured in tool-gateway.json for two-phase confirmation.",
        )
    return secret


def _qms_root() -> Path:
    return Path(os.environ.get("NUVO_QMS_ROOT") or r"D:\work\kustom-qms")


def _used_token_store_path() -> Path:
    custom = str(os.environ.get("NUVO_QMS_QA_PREVIEW_STORE") or "").strip()
    if custom:
        return Path(custom)
    return _qms_root() / "sessions" / ".qms_qa_draft_used.json"


def _txt_dir() -> Path:
    return Path(os.environ.get("NUVO_QMS_QA_TXT_DIR") or DEFAULT_TXT_DIR)


def _db_config_path() -> str:
    return str(os.environ.get("NUVO_QMS_DB_CONFIG") or DEFAULT_DB_CONFIG)


def _audit_log_path() -> str:
    return str(os.environ.get("NUVO_QMS_QA_AUDIT_LOG") or DEFAULT_AUDIT_LOG)


def _exec_ps1_path() -> Path:
    custom = str(os.environ.get("NUVO_QMS_QA_EXEC_PS1") or "").strip()
    if custom:
        return Path(custom)
    return Path(__file__).resolve().with_name("qms_qa_exec.ps1")


def _powershell_bin() -> str:
    return os.environ.get("NUVO_POWERSHELL_BIN") or "powershell.exe"


def _preview_payload_digest(
    *,
    caller: dict[str, Any],
    spec: QaDraftSpec,
    content_sha256: str = "",
) -> str:
    canonical = json.dumps(
        {
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
            "inspector": spec.inspector,
            "qa_no": spec.qa_no,
            "order_no": spec.order_no,
            "product_name": spec.product_name,
            "model_spec": spec.model_spec,
            "item_no": spec.item_no,
            "cycle_code": spec.cycle_code,
            "dest_country": spec.dest_country,
            "voltage": spec.voltage,
            "inspect_date": spec.inspect_date,
            "order_qty": spec.order_qty,
            "inspected_qty": spec.inspected_qty,
            "sample_qty": spec.sample_qty,
            "sample_qty_minor": spec.sample_qty_minor,
            "pass_qty": spec.pass_qty,
            "defect_qty": spec.defect_qty,
            "result": spec.result,
            "defect_reason": spec.defect_reason,
            "remark": spec.remark,
            "aql_cr": spec.aql_cr,
            "aql_maj": spec.aql_maj,
            "aql_min": spec.aql_min,
            "ac_cr": spec.ac_cr,
            "ac_maj": spec.ac_maj,
            "ac_min": spec.ac_min,
            "cr_defects": spec.cr_defects,
            "maj_defects": spec.maj_defects,
            "min_defects": spec.min_defects,
            "is_full_inspect": spec.is_full_inspect,
            "check_elec": spec.check_elec,
            "check_acc": spec.check_acc,
            "check_pkg": spec.check_pkg,
            "reject_categories": list(spec.reject_categories),
            "is_recheck": spec.is_recheck,
            "template_record": spec.template_record,
            "source_file": spec.source_file,
            "item_overrides": [list(x) for x in spec.item_overrides],
            "content_sha256": content_sha256,
            "allow_dup": spec.allow_dup,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _consume_token_once(raw_token: str, *, exp: int, now: int) -> None:
    tok_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()[:32]
    store = _used_token_store_path()
    try:
        accepted = _shared_consume_token_once(store, tok_hash, now)
    except OSError as exc:
        raise AdapterError("PREVIEW_STORE_ERROR", f"Cannot persist single-use token guard: {exc}") from exc
    if not accepted:
        raise AdapterError(
            "PREVIEW_ALREADY_USED",
            "This preview_token was already committed; refusing duplicate operation.",
        )


def _mint_generic_token(prefix: str, digest: str, *, now_ts: int | None = None) -> tuple[str, int]:
    now = int(time.time()) if now_ts is None else int(now_ts)
    exp = now + PREVIEW_TTL_SEC
    body = f"{prefix}.{exp}.{digest}"
    sig = hmac.new(_preview_secret().encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return f"{body}.{sig}", exp


def _verify_and_consume_generic_token(
    token: str,
    *,
    prefix: str,
    expected_digest: str,
    now_ts: int | None = None,
) -> None:
    raw = str(token or "").strip()
    parts = raw.split(".")
    if len(parts) != 4 or parts[0] != prefix:
        raise AdapterError(
            "PREVIEW_REQUIRED",
            "Formal commit requires a valid preview_token obtained from a dry-run (commit=false) of the exact same request.",
        )
    try:
        exp = int(parts[1])
    except ValueError as exc:
        raise AdapterError("PREVIEW_INVALID", "Malformed preview_token expiration.") from exc
    now = int(time.time()) if now_ts is None else int(now_ts)
    if now > exp:
        raise AdapterError("PREVIEW_EXPIRED", "preview_token has expired; please run a fresh dry-run preview.")
    if not hmac.compare_digest(parts[2], expected_digest):
        raise AdapterError(
            "PREVIEW_MISMATCH",
            "Parameters or caller changed since dry-run; run a new dry-run preview before committing.",
        )
    body = f"{parts[0]}.{parts[1]}.{parts[2]}"
    expected_sig = hmac.new(_preview_secret().encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(parts[3], expected_sig):
        raise AdapterError("PREVIEW_INVALID", "Invalid preview_token signature.")
    _consume_token_once(raw, exp=exp, now=now)


def mint_preview_token(
    *,
    caller: dict[str, Any],
    spec: QaDraftSpec,
    content_sha256: str = "",
    now_ts: int | None = None,
) -> tuple[str, int]:
    digest = _preview_payload_digest(caller=caller, spec=spec, content_sha256=content_sha256)
    return _mint_generic_token("pqa", digest, now_ts=now_ts)


def verify_and_consume_preview_token(
    token: str,
    *,
    caller: dict[str, Any],
    spec: QaDraftSpec,
    content_sha256: str = "",
    now_ts: int | None = None,
) -> None:
    expected_digest = _preview_payload_digest(caller=caller, spec=spec, content_sha256=content_sha256)
    _verify_and_consume_generic_token(token, prefix="pqa", expected_digest=expected_digest, now_ts=now_ts)


def _decode_ps_bytes(raw: bytes) -> str:
    return _shared_decode_ps_bytes(raw)


def run_powershell(script_path: Path, args: list[str], *, timeout_sec: float = 30.0) -> tuple[int, str, str]:
    cmd = [
        _powershell_bin(),
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
        *args,
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        timeout=timeout_sec,
        shell=False,
        check=False,
    )
    return proc.returncode, _decode_ps_bytes(proc.stdout), _decode_ps_bytes(proc.stderr)


def _parse_ps_json_output(rc: int, out: str, err: str) -> dict[str, Any]:
    text = out.strip()
    parsed: dict[str, Any] | None = None
    if text:
        # Take the last JSON object line if PowerShell emitted any preamble.
        for candidate in [text, *reversed(text.splitlines())]:
            cand = candidate.strip()
            if not cand.startswith("{"):
                continue
            try:
                obj = json.loads(cand)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue
    if parsed is not None:
        if parsed.get("ok") is True and rc == 0:
            return parsed
        raise AdapterError(
            str(parsed.get("error_code") or "QMS_EXEC_FAILED"),
            str(parsed.get("error") or err.strip() or f"qms_qa_exec.ps1 failed with exit code {rc}"),
            details=parsed.get("details") if isinstance(parsed.get("details"), dict) else {},
        )
    combined = "\n".join(x for x in (out, err) if x).strip()
    raise AdapterError("QMS_EXEC_FAILED", combined[:500] or f"qms_qa_exec.ps1 exited with code {rc}")


def invoke_qms_exec(
    action: str,
    payload: dict[str, Any],
    *,
    commit: bool = False,
    note: str = "",
) -> dict[str, Any]:
    script = _exec_ps1_path()
    if not script.exists():
        raise AdapterError("QMS_SCRIPT_MISSING", f"qms_qa_exec.ps1 not found at {script}")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".json",
            prefix="qms_qa_",
            delete=False,
        ) as fh:
            json.dump(payload, fh, ensure_ascii=False)
            tmp_path = Path(fh.name)

        ps_args = [
            "-Action",
            action,
            "-Config",
            _db_config_path(),
            "-TxtDir",
            str(_txt_dir()),
            "-AuditLog",
            _audit_log_path(),
            "-PayloadFile",
            str(tmp_path),
        ]
        if commit:
            ps_args.extend(["-Commit", "-Note", note])

        rc, out, err = run_powershell(script, ps_args)
        return _parse_ps_json_output(rc, out, err)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _resolve_template_for_spec(spec: QaDraftSpec) -> tuple[str, Path, list[str], str]:
    """Resolve template lines from source_file, saved qa-templates, official SKU dir, or historical QA检验记录."""
    if spec.source_file:
        src_path = _resolve_allowed_import_path(spec.source_file)
        parsed = parse_qa_source_file(src_path)
        return f"file:{src_path.name}", src_path, list(parsed["lines"]), "source_file"

    txt_dir = _txt_dir()
    tpl_name = spec.template_record
    if tpl_name:
        tpl_path, tpl_lines = load_template_lines(txt_dir, tpl_name)
        if _is_under_dir_resolved(tpl_path, _template_dir()):
            origin = "saved_template"
        elif _is_under_dir_resolved(tpl_path, _official_template_dir()):
            origin = "official_sku_template"
        else:
            origin = "historical_record"
        return tpl_name, tpl_path, tpl_lines, origin

    # 1. Auto-match saved custom templates by exact/substring model_spec or item_no first
    saved = list_saved_templates(model_spec=spec.model_spec)
    if not saved and spec.item_no:
        saved = list_saved_templates(item_no=spec.item_no)
    if saved:
        exact = [s for s in saved if s.get("model_spec", "").strip().lower() == spec.model_spec.strip().lower()]
        chosen = exact[0] if exact else saved[0]
        tpl_path, tpl_lines = load_template_lines(txt_dir, f"tpl:{chosen['template_name']}")
        return f"tpl:{chosen['template_name']}", tpl_path, tpl_lines, "saved_template"

    # 2. Auto-match official Technical Dept SKU template (\\ZLGL\技术资料\QA模板\<SKU>\<SKU>.txt)
    if spec.item_no:
        opath = _find_official_sku_template(spec.item_no)
        if opath is not None:
            parsed = parse_official_qa_template_lines(
                _decode_qa_txt_bytes(_read_txt_bytes_safe(opath), source_name=opath.name),
                item_no=spec.item_no,
                model_spec=spec.model_spec,
            )
            return f"official:{spec.item_no}", opath, list(parsed["lines"]), "official_sku_template"

    # 3. Fallback to historical NUVOSQL lookup
    lookup_res = invoke_qms_exec(
        "lookup",
        {
            "model_spec": spec.model_spec,
            "item_no": spec.item_no,
            "qa_no": "",
            "yymm": spec.inspect_date[2:4] + spec.inspect_date[5:7],
            "limit": 5,
        },
    )
    rows = lookup_res.get("rows") if isinstance(lookup_res.get("rows"), list) else []
    for row in rows:
        rec = str(row.get("检验记录") or "").strip()
        if rec and (txt_dir / (rec if rec.lower().endswith(".txt") else f"{rec}.txt")).is_file():
            tpl_name = rec
            break
    if not tpl_name:
        raise AdapterError(
            "TEMPLATE_NOT_FOUND",
            f"No saved, official SKU, or historical template found for model_spec={spec.model_spec!r} / item_no={spec.item_no!r}; "
            "pass source_file (.xls/.xlsx/.txt) or import a template with qms_qa_import_template first.",
            details={"model_spec": spec.model_spec, "item_no": spec.item_no, "txt_dir": str(txt_dir)},
        )
    tpl_path, tpl_lines = load_template_lines(txt_dir, tpl_name)
    return tpl_name, tpl_path, tpl_lines, "historical_record"


def _handle_import_template(args: dict[str, Any], caller: dict[str, Any], inspector: str) -> dict[str, Any]:
    enforce_pilot_inspector(inspector)
    commit_raw = args.get("commit", False)
    if not isinstance(commit_raw, bool):
        raise AdapterError("INVALID_ARG", "commit must be a boolean")
    commit = commit_raw
    overwrite = _validate_bool("overwrite", args.get("overwrite"), False)
    template_name = _validate_template_name(args.get("template_name"))

    raw_src = str(args.get("source_file") or "").strip()
    raw_base = str(args.get("base_template") or "").strip()
    raw_items = args.get("items")
    sources_provided = sum(1 for x in (bool(raw_src), bool(raw_base), raw_items is not None) if x)
    if sources_provided != 1:
        raise AdapterError(
            "INVALID_ARG",
            "Provide exactly one of 'source_file', 'base_template', or 'items'.",
        )

    item_overrides = _parse_item_overrides(args.get("item_overrides"))
    source_desc = ""
    meta_model = ""
    meta_voltage = ""
    meta_country = ""
    meta_item_no = ""
    meta_aql: tuple[str, str, str] = ("0", "1.0", "2.5")

    if raw_src:
        src_path = _resolve_allowed_import_path(raw_src)
        parsed = parse_qa_source_file(src_path)
        base_lines = list(parsed["lines"])
        meta_model = str(parsed.get("model_spec") or "")
        meta_voltage = str(parsed.get("voltage") or "")
        meta_country = str(parsed.get("dest_country") or "")
        meta_item_no = str(parsed.get("item_no") or "")
        aql_d = parsed.get("aql") or {}
        meta_aql = (str(aql_d.get("cr") or "0"), str(aql_d.get("maj") or "1.0"), str(aql_d.get("min") or "2.5"))
        source_desc = f"file:{src_path.name}"
    elif raw_base:
        base_path, loaded_lines = load_template_lines(_txt_dir(), raw_base)
        middle = extract_template_middle_lines(loaded_lines)
        if len(middle) != 137:
            raise AdapterError(
                "INVALID_TEMPLATE",
                f"base_template {raw_base!r} is not a standard 35-slot template (middle={len(middle)}).",
            )
        base_lines = list(loaded_lines[:20]) + _reset_middle_item_results(middle) + ["0", "0", "0", "∕", inspector]
        meta_model = base_lines[1] if len(base_lines) > 1 else ""
        meta_voltage = base_lines[2] if len(base_lines) > 2 else ""
        meta_country = base_lines[3] if len(base_lines) > 3 else ""
        meta_item_no = base_lines[13] if len(base_lines) > 13 else ""
        tpl_aql = extract_template_aql(base_lines)
        meta_aql = (tpl_aql[0] or "0", tpl_aql[1] or "1.0", tpl_aql[2] or "2.5")
        if raw_base.lower().startswith("official:") or _is_under_dir_resolved(base_path, _official_template_dir()):
            source_desc = f"clone:official:{base_path.stem}"
        else:
            source_desc = f"clone:{base_path.stem}"
    else:
        base_lines, _ = build_template_lines_from_items(raw_items, inspector=inspector)
        source_desc = "items_json"

    # Apply optional metadata overrides
    model_spec = _validate_text("model_spec", args.get("model_spec"), required=False, max_len=100) or meta_model
    item_no = _validate_code("item_no", args.get("item_no"), required=False).upper() or meta_item_no
    voltage = _validate_text("voltage", args.get("voltage"), required=False, max_len=40) or meta_voltage
    dest_country = _validate_text("dest_country", args.get("dest_country"), required=False, max_len=60) or meta_country
    aql_cr = _normalize_aql("aql_cr", args.get("aql_cr"), meta_aql[0])
    aql_maj = _normalize_aql("aql_maj", args.get("aql_maj"), meta_aql[1])
    aql_min = _normalize_aql("aql_min", args.get("aql_min"), meta_aql[2])

    base_lines[0] = "TEMPLATE"
    base_lines[1] = model_spec
    base_lines[2] = voltage
    base_lines[3] = dest_country
    base_lines[4] = ""
    base_lines[5] = "0"
    base_lines[6] = "∕"
    base_lines[7] = dt.date.today().isoformat()
    base_lines[8] = "0"
    base_lines[9] = "0"
    base_lines[10] = aql_cr
    base_lines[11] = aql_maj
    base_lines[12] = aql_min
    base_lines[13] = item_no
    base_lines[161] = inspector

    final_lines, override_changes = apply_item_overrides(base_lines, item_overrides)
    txt_bytes = encode_qa_txt_bytes(final_lines)
    content_sha256 = hashlib.sha256(txt_bytes).hexdigest()
    items_summary = extract_slots_summary(final_lines)

    tdir = _template_dir()
    target_txt = tdir / f"{template_name}.txt"
    target_meta = tdir / f"{template_name}.meta.json"
    already_exists = target_txt.exists()
    if already_exists and not overwrite:
        raise AdapterError(
            "TEMPLATE_ALREADY_EXISTS",
            f"Template {template_name!r} already exists; pass overwrite=true to replace it.",
            details={"template_name": template_name, "txt_path": str(target_txt)},
        )

    digest_canonical = json.dumps(
        {
            "action": "import_template",
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
            "inspector": inspector,
            "template_name": template_name,
            "overwrite": overwrite,
            "model_spec": model_spec,
            "item_no": item_no,
            "voltage": voltage,
            "dest_country": dest_country,
            "aql": [aql_cr, aql_maj, aql_min],
            "content_sha256": content_sha256,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(digest_canonical.encode("utf-8")).hexdigest()[:24]

    note = ""
    if commit:
        note = _validate_note(args.get("note"))
        _verify_and_consume_generic_token(
            str(args.get("preview_token") or ""),
            prefix="pqt",
            expected_digest=digest,
        )
        tdir.mkdir(parents=True, exist_ok=True)
        # Atomic write .txt and .meta.json
        tmp_txt = target_txt.with_suffix(".txt.tmp")
        tmp_txt.write_bytes(txt_bytes)
        os.replace(tmp_txt, target_txt)

        now_iso = dt.datetime.now().isoformat(timespec="seconds")
        meta_obj = {
            "template_name": template_name,
            "model_spec": model_spec,
            "item_no": item_no,
            "voltage": voltage,
            "dest_country": dest_country,
            "aql": {"cr": aql_cr, "maj": aql_maj, "min": aql_min},
            "item_count": len(items_summary),
            "source": source_desc,
            "content_sha256": content_sha256,
            "updated_by": inspector,
            "updated_at": now_iso,
            "note": note,
        }
        tmp_meta = target_meta.with_suffix(".json.tmp")
        tmp_meta.write_text(json.dumps(meta_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_meta, target_meta)
        _append_local_audit(
            {
                "ts": now_iso,
                "action": "import_template",
                "template_name": template_name,
                "overwrite": overwrite,
                "inspector": inspector,
                "principal": str(caller.get("principal") or ""),
                "source": source_desc,
                "item_count": len(items_summary),
                "content_sha256": content_sha256,
                "note": note,
            }
        )

    res: dict[str, Any] = {
        "ok": True,
        "action": "import_template",
        "mode": "commit" if commit else "dry_run",
        "inspector": inspector,
        "template_name": template_name,
        "template_ref": f"tpl:{template_name}",
        "overwrite": overwrite,
        "existed_before": already_exists,
        "source": source_desc,
        "txt_path": str(target_txt),
        "meta_path": str(target_meta),
        "txt_line_count": len(final_lines),
        "txt_bytes": len(txt_bytes),
        "content_sha256": content_sha256,
        "summary": {
            "model_spec": model_spec,
            "item_no": item_no,
            "voltage": voltage,
            "dest_country": dest_country,
            "aql": {"cr": aql_cr, "maj": aql_maj, "min": aql_min},
            "item_count": len(items_summary),
            "items": items_summary,
            "override_changes": override_changes,
        },
        "status_hint": (
            f"QA 模板 {template_name!r} 已录入（{len(items_summary)} 项检验项目，AQL {aql_cr}/{aql_maj}/{aql_min}）；后续可直接引用 tpl:{template_name} 生成检验草稿"
            if commit
            else f"模板预演通过（共解析 {len(items_summary)} 项检验项目，AQL {aql_cr}/{aql_maj}/{aql_min}，尚未落盘）"
        ),
    }
    if not commit:
        tok, exp_ts = _mint_generic_token("pqt", digest)
        res["preview_token"] = tok
        res["preview_expires_at"] = exp_ts
    return res


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    action = str(req.get("action") or "").strip()
    args = req.get("arguments") if isinstance(req.get("arguments"), dict) else {}
    caller = req.get("caller") if isinstance(req.get("caller"), dict) else {}

    inspector = resolve_qms_inspector(caller)

    if action == "lookup":
        model_spec = _validate_text("model_spec", args.get("model_spec"), required=False, max_len=100)
        item_no = _validate_code("item_no", args.get("item_no"), required=False).upper()
        qa_no = _validate_qa_no(args.get("qa_no"))
        yymm = _validate_yymm(args.get("yymm"))
        limit = _validate_positive_int("limit", args.get("limit", 5), min_val=1, max_val=20)
        res = invoke_qms_exec(
            "lookup",
            {
                "model_spec": model_spec,
                "item_no": item_no,
                "qa_no": qa_no,
                "yymm": yymm,
                "limit": limit,
            },
        )
        saved_templates = list_saved_templates(model_spec=model_spec, item_no=item_no)
        official_template = _inspect_official_sku_template(item_no) if item_no else None
        return {
            "ok": True,
            "action": "lookup",
            "inspector": inspector,
            "yymm": res.get("yymm", yymm),
            "next_seq": res.get("next_seq"),
            "next_qa_no": res.get("next_qa_no"),
            "saved_templates": saved_templates,
            "official_template": official_template,
            "rows": res.get("rows", []),
        }

    if action == "import_template":
        return _handle_import_template(args, caller, inspector)

    if action == "draft":
        enforce_pilot_inspector(inspector)
        commit_raw = args.get("commit", False)
        if not isinstance(commit_raw, bool):
            raise AdapterError("INVALID_ARG", "commit must be a boolean")
        commit = commit_raw

        spec_initial = parse_draft_spec(args, inspector)
        tpl_name, tpl_path, raw_tpl_lines, tpl_origin = _resolve_template_for_spec(spec_initial)
        tpl_lines, override_changes = apply_item_overrides(raw_tpl_lines, spec_initial.item_overrides)
        tpl_aql = extract_template_aql(tpl_lines)
        spec = parse_draft_spec(args, inspector, template_aql=tpl_aql)

        def _aql_src(arg_key: str, tpl_val: str | None) -> str:
            raw_v = args.get(arg_key)
            if raw_v is not None and str(raw_v).strip() != "":
                return "explicit"
            return "template" if tpl_val is not None else "default"

        aql_source = {
            "cr": _aql_src("aql_cr", tpl_aql[0]),
            "maj": _aql_src("aql_maj", tpl_aql[1]),
            "min": _aql_src("aql_min", tpl_aql[2]),
        }

        txt_lines = render_qa_txt_lines(spec, tpl_lines)
        # Validate GB18030 encoding up front before touching SQL Server & hash exact content into token
        txt_bytes_preview = encode_qa_txt_bytes(txt_lines)
        content_sha256 = hashlib.sha256(txt_bytes_preview).hexdigest()

        note = ""
        if commit:
            note = _validate_note(args.get("note"))
            verify_and_consume_preview_token(
                str(args.get("preview_token") or ""),
                caller=caller,
                spec=spec,
                content_sha256=content_sha256,
            )

        stats = compute_stats_flags(
            is_full_inspect=spec.is_full_inspect,
            result=spec.result,
            check_elec=spec.check_elec,
            check_acc=spec.check_acc,
            check_pkg=spec.check_pkg,
            reject_categories=spec.reject_categories,
            cr_defects=spec.cr_defects,
            maj_defects=spec.maj_defects,
            min_defects=spec.min_defects,
            is_recheck=spec.is_recheck,
        )

        safe_spec = sanitize_spec_for_filename(spec.model_spec)
        write_payload = {
            "qa_no": spec.qa_no,
            "order_no": spec.order_no,
            "product_name": spec.product_name,
            "model_spec": spec.model_spec,
            "safe_spec": safe_spec,
            "item_no": spec.item_no,
            "cycle_code": spec.cycle_code,
            "dest_country": spec.dest_country,
            "voltage": spec.voltage,
            "inspect_date": spec.inspect_date,
            "order_qty": spec.order_qty,
            "inspected_qty": spec.inspected_qty,
            "sample_qty": spec.sample_qty,
            "sample_qty_minor": spec.sample_qty_minor,
            "pass_qty": spec.pass_qty,
            "defect_qty": spec.defect_qty,
            "result": spec.result,
            "defect_reason": spec.defect_reason,
            "inspector": spec.inspector,
            "remark": spec.remark,
            "aql_cr": spec.aql_cr,
            "aql_maj": spec.aql_maj,
            "aql_min": spec.aql_min,
            "ac_cr": spec.ac_cr,
            "ac_maj": spec.ac_maj,
            "ac_min": spec.ac_min,
            "stats": stats,
            "allow_dup": spec.allow_dup,
            "txt_lines": txt_lines,
            "caller": {
                "principal": str(caller.get("principal") or ""),
                "contact_id": str(caller.get("contact_id") or ""),
            },
        }

        exec_res = invoke_qms_exec("write", write_payload, commit=commit, note=note)
        final_qa_no = str(exec_res.get("qa_no") or spec.qa_no)
        final_record_name = str(exec_res.get("record_name") or build_record_name(final_qa_no, spec.model_spec))
        if not commit and exec_res.get("txt_exists_conflict"):
            raise AdapterError(
                "TXT_ALREADY_EXISTS",
                f"Target QA .txt already exists: {exec_res.get('txt_path') or final_record_name}. Refusing dry-run preview.",
                details={"qa_no": final_qa_no, "txt_path": exec_res.get("txt_path")},
            )

        result: dict[str, Any] = {
            "ok": True,
            "action": "draft",
            "mode": "commit" if commit else "dry_run",
            "inspector": spec.inspector,
            "qa_no": final_qa_no,
            "seq_no": exec_res.get("seq_no"),
            "inserted_id": exec_res.get("inserted_id"),
            "record_name": final_record_name,
            "template_record": tpl_name,
            "template_origin": tpl_origin,
            "template_path": str(tpl_path),
            "txt_path": exec_res.get("txt_path") or str(_txt_dir() / f"{final_record_name}.txt"),
            "txt_line_count": len(txt_lines),
            "txt_bytes": exec_res.get("txt_bytes") or len(txt_bytes_preview),
            "audited": False,
            "status_hint": (
                f"未审核草稿已落库并生成 {len(txt_lines)} 行检验记录 .txt（审核=0、已入库=0；请在 QMS 客户端人工复核审单）"
                if commit
                else "预演通过（SQL 已回滚、未写入 .txt）"
            ),
            "summary": {
                "order_no": spec.order_no,
                "product_name": spec.product_name,
                "model_spec": spec.model_spec,
                "item_no": spec.item_no,
                "inspect_date": spec.inspect_date,
                "order_qty": spec.order_qty,
                "inspected_qty": spec.inspected_qty,
                "sample_qty": spec.sample_qty,
                "sample_qty_minor": spec.sample_qty_minor,
                "pass_qty": spec.pass_qty,
                "defect_qty": spec.defect_qty,
                "result": spec.result,
                "aql": {"cr": spec.aql_cr, "maj": spec.aql_maj, "min": spec.aql_min},
                "aql_source": aql_source,
                "template_aql": {"cr": tpl_aql[0], "maj": tpl_aql[1], "min": tpl_aql[2]},
                "ac": {"cr": spec.ac_cr, "maj": spec.ac_maj, "min": spec.ac_min},
                "defects": {"cr": spec.cr_defects, "maj": spec.maj_defects, "min": spec.min_defects},
                "is_full_inspect": spec.is_full_inspect,
                "is_recheck": spec.is_recheck,
                "override_changes": override_changes,
                "stats": stats,
            },
        }
        if not commit:
            preview_token, exp_ts = mint_preview_token(
                caller=caller,
                spec=spec,
                content_sha256=content_sha256,
            )
            result["preview_token"] = preview_token
            result["preview_expires_at"] = exp_ts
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
                {"ok": False, "error_code": exc.code, "error": exc.message, "details": exc.details},
                ensure_ascii=False,
            )
        )
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error_code": "INTERNAL_ERROR", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
