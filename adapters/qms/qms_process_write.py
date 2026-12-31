#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter for QMS 过程检验 (Process Inspection) lookup, entry, and repair.

Target table: `NUVOSQL.dbo.[过程失效]` (PK `过程ID int NOT NULL`, NOT IDENTITY).

Protocol:
  - `--describe`: print JSON `{"tools": [...]}` for ToolGatewayServer auto-discovery (service `qms_process`).
  - stdin -> stdout: read one JSON request injected by Pulsar ToolGatewayServer
    (`tool`, `action`, `service`, `arguments`, `caller`) and print one JSON result.

Security & safety invariants:
  1. Caller identity (`caller.account` / `caller.accounts["qms"]`) comes strictly from the
     verified PULSAR_CAP_TOKEN minted by Pulsar; `录入人` is ALWAYS derived from caller, never arguments.
  2. Workshop line (`班组`) scope guard defaults to `("二工段装配一", "二工段装配二", "三工段")`,
     overridable via `NUVO_QMS_PROCESS_LINES`, enforced on both create and repair.
  3. Non-IDENTITY PK `过程ID` is allocated atomically in `qms_process_exec.ps1` inside a
     `SERIALIZABLE` transaction using `SELECT ISNULL(MAX([过程ID]), 0) + 1 FROM dbo.[过程失效] WITH (TABLOCKX, HOLDLOCK)`.
  4. Two-phase write closure: `commit=false` validates/normalizes and mints a 5-minute single-use
     HMAC `preview_token` (`pproc.<exp>.<digest>.<sig>`); `commit=true` requires `preview_token` + `note`.
     For `qms_process_repair`, `before_snapshot` of all mutable columns is bound into the token digest
     and re-verified against live DB before UPDATE (`PREVIEW_MISMATCH` on concurrent modification).
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._common import (  # noqa: E402
    decode_ps_bytes as _shared_decode_ps_bytes,
    get_preview_secret as _shared_get_preview_secret,
    payload_digest as _shared_payload_digest,
    verify_adapter_preview_header as _shared_verify_preview_header,
)
from adapters._two_phase import (  # noqa: E402
    TwoPhaseGuard,
    resolve_preview_store_path,
)
from adapters.qms import _qms_sql  # noqa: E402
from adapters.qms._qms_common import (  # noqa: E402
    DEFAULT_QMS_SHORT_NAME_MAP,
    require_dm_only as _shared_require_dm_only,
    resolve_qms_operator as _shared_resolve_qms_operator,
)

SERVICE_NAME = "qms_process"
PREVIEW_TTL_SEC = 300
PREVIEW_PREFIX = "pproc"
MAX_BATCH_ROWS = 20

_SENTINEL_START = "NUVO_PROC_JSON_START"
_SENTINEL_END = "NUVO_PROC_JSON_END"

DEFAULT_ALLOWED_LINES: tuple[str, ...] = ("二工段装配一", "二工段装配二", "三工段")
DEFAULT_LINE_TO_STAGE: dict[str, str] = {
    "二工段装配一": "半成品",
    "二工段装配二": "成品",
    "三工段": "基板",
}
ALLOWED_STAGES: frozenset[str] = frozenset({"基板", "半成品", "成品"})
ALLOWED_CLEAN_BAD_UNIT: frozenset[str] = frozenset({"非清坏机", "清坏机"})

_FORBIDDEN_NOTE_CHARS = frozenset({"'", '"', "`", "$", "\\"})
_FORBIDDEN_NAME_CHARS = frozenset({"'", '"', "`", "$", "\\", ";"})

ALL_CATEGORY_BITS: tuple[str, ...] = (
    "电性能",
    "外观",
    "耐压测试",
    "软件升级",
    "工艺检查",
    "产品老化",
    "更新软件",
)

PRIMARY_CAUSE_COLUMNS: tuple[str, ...] = (
    "贴片厂",
    "原材料",
    "基板人为",
    "装配人为",
    "其它原因",
    "误判",
)

SECONDARY_CAUSE_COLUMNS: tuple[str, ...] = (
    "外观检验",
    "测耐压",
    "老化",
    "烧程序",
    "查工艺",
    "软件",
    "基板返修",
    "电性能失效",
    "内贸返修",
)

SECONDARY_CAUSE_RATE_MAP: dict[str, tuple[tuple[str, ...], str]] = {
    "外观检验": (("外观不良率",), "外观合格率"),
    "测耐压": (("耐压不良率",), "耐压测试合格率"),
    "老化": ((), "老化合格率"),
    "烧程序": (("烧程序不良率", "升级程序不良率"), ""),
    "查工艺": ((), "工艺检查合格率"),
    "软件": (("软件失效率",), ""),
    "电性能失效": (("电性能不良率",), "电性能合格率"),
    "基板返修": ((), "基板返修合格率"),
    "内贸返修": ((), "内贸返修合格率"),
}

ALLOWED_REPAIR_CAUSE_COLUMNS: tuple[str, ...] = PRIMARY_CAUSE_COLUMNS + SECONDARY_CAUSE_COLUMNS

ALL_COUNT_COLUMNS: tuple[str, ...] = (
    "贴片厂",
    "基板人为",
    "装配人为",
    "原材料",
    "其它原因",
    "误判",
    "测耐压",
    "外观检验",
    "烧程序",
    "老化",
    "查工艺",
    "电性能失效",
    "内贸返修",
    "基板返修",
    "软件",
    "机插检验",
)

ALL_FAIL_RATE_COLUMNS: tuple[str, ...] = (
    "电性能不良率",
    "外观不良率",
    "耐压不良率",
    "升级程序不良率",
    "烧程序不良率",
    "软件失效率",
    "贴片失效率",
    "基板人为失效率",
    "装配人为失效率",
    "原材料失效率",
    "原因不明率",
)

ALL_PASS_RATE_COLUMNS: tuple[str, ...] = (
    "电性能合格率",
    "外观合格率",
    "耐压测试合格率",
    "老化合格率",
    "工艺检查合格率",
    "基板返修合格率",
    "内贸返修合格率",
)

REPAIR_MUTABLE_COLUMNS: tuple[str, ...] = (
    "班组",
    "产品型号",
    "失效类别",
    "故障现象",
    "段落",
    "修理记录",
    "修理结果",
    "修理员",
    "物料型号",
    "复检日期",
    "复检结果",
    "复检检验员",
    "备注",
    "生产数",
    "交检缺陷数",
    "不合格数",
    "总合格数",
    "总合格率",
    "贴片失效率",
    "基板人为失效率",
    "装配人为失效率",
    "原材料失效率",
    "原因不明率",
    "电性能不良率",
    "电性能合格率",
    "外观不良率",
    "外观合格率",
    "耐压不良率",
    "耐压测试合格率",
    "老化合格率",
    "烧程序不良率",
    "升级程序不良率",
    "工艺检查合格率",
    "软件失效率",
    "基板返修合格率",
    "内贸返修合格率",
) + ALLOWED_REPAIR_CAUSE_COLUMNS

SINGLE_ROW_CREATE_FIELDS: frozenset[str] = frozenset(
    {
        "production_date",
        "line",
        "stage",
        "category",
        "model",
        "produced_qty",
        "defect_qty",
        "inspector",
        "clean_bad_unit",
        "order_no",
        "order_qty",
        "segment",
        "serial_no",
        "fault_phenomenon",
        "remark",
        "customer",
    }
)


@dataclass(frozen=True)
class CategorySpec:
    canonical: str
    aliases: tuple[str, ...]
    bit_col: str
    defect_col: str
    fail_rate_cols: tuple[str, ...] = ()
    pass_rate_col: str = ""
    is_machine_insert: bool = False


CATEGORY_SPECS: tuple[CategorySpec, ...] = (
    CategorySpec(
        canonical="电性能检验",
        aliases=("电性能",),
        bit_col="电性能",
        defect_col="电性能失效",
        fail_rate_cols=("电性能不良率",),
        pass_rate_col="电性能合格率",
    ),
    CategorySpec(
        canonical="外观检验",
        aliases=("外观",),
        bit_col="外观",
        defect_col="外观检验",
        fail_rate_cols=("外观不良率",),
        pass_rate_col="外观合格率",
    ),
    CategorySpec(
        canonical="安全测试",
        aliases=("耐压测试", "测耐压"),
        bit_col="耐压测试",
        defect_col="测耐压",
        fail_rate_cols=("耐压不良率",),
        pass_rate_col="耐压测试合格率",
    ),
    CategorySpec(
        canonical="老化试验",
        aliases=("常温老化", "产品老化", "老化"),
        bit_col="产品老化",
        defect_col="老化",
        fail_rate_cols=(),
        pass_rate_col="老化合格率",
    ),
    CategorySpec(
        canonical="烧程序",
        aliases=("烧(升)程序", "烧（升）程序", "软件升级"),
        bit_col="软件升级",
        defect_col="烧程序",
        fail_rate_cols=("烧程序不良率", "升级程序不良率"),
        pass_rate_col="",
    ),
    CategorySpec(
        canonical="软件",
        aliases=("更新软件",),
        bit_col="更新软件",
        defect_col="软件",
        fail_rate_cols=("软件失效率",),
        pass_rate_col="",
    ),
    CategorySpec(
        canonical="工艺检查",
        aliases=("查工艺",),
        bit_col="工艺检查",
        defect_col="查工艺",
        fail_rate_cols=(),
        pass_rate_col="工艺检查合格率",
    ),
    CategorySpec(
        canonical="机插检验",
        aliases=("机插",),
        bit_col="",
        defect_col="机插检验",
        fail_rate_cols=(),
        pass_rate_col="",
        is_machine_insert=True,
    ),
)

_CATEGORY_LOOKUP: dict[str, CategorySpec] = {}
for _spec in CATEGORY_SPECS:
    _CATEGORY_LOOKUP[_spec.canonical] = _spec
    for _alias in _spec.aliases:
        _CATEGORY_LOOKUP[_alias] = _spec


class AdapterError(Exception):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _create_row_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "production_date": {
                "type": "string",
                "description": "生产日期 (YYYY-MM-DD, required).",
            },
            "line": {
                "type": "string",
                "description": "班组 (required; default allowed: 二工段装配一 / 二工段装配二 / 三工段).",
            },
            "stage": {
                "type": "string",
                "enum": ["基板", "半成品", "成品"],
                "description": "生产工段 (optional; auto-derived from 班组 when omitted).",
            },
            "category": {
                "type": "string",
                "description": (
                    "失效类别 (required; canonical or alias for: 电性能检验, 外观检验, 安全测试, "
                    "老化试验, 烧程序, 软件, 工艺检查, 机插检验)."
                ),
            },
            "model": {
                "type": "string",
                "description": "产品型号 (required, non-empty).",
            },
            "produced_qty": {
                "type": "integer",
                "minimum": 1,
                "description": "生产数 (required int > 0).",
            },
            "defect_qty": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
                "description": "交检缺陷数 (optional int >= 0, default 0, must be <= produced_qty).",
            },
            "inspector": {
                "type": "string",
                "description": "检验员 (required, non-empty).",
            },
            "clean_bad_unit": {
                "type": "string",
                "enum": ["非清坏机", "清坏机"],
                "default": "非清坏机",
                "description": "清坏机 (optional, default '非清坏机').",
            },
            "order_no": {"type": "string", "description": "订单号 (optional)."},
            "order_qty": {"type": "integer", "minimum": 0, "default": 0, "description": "订单数 (optional int >= 0)."},
            "segment": {"type": "string", "description": "段落 (optional)."},
            "serial_no": {"type": "string", "description": "序列号 (optional)."},
            "fault_phenomenon": {
                "type": "string",
                "description": "故障现象 (required non-empty whenever defect_qty > 0).",
            },
            "remark": {"type": "string", "description": "备注 (optional)."},
            "customer": {"type": "string", "description": "客户名 (optional)."},
        },
        "required": ["production_date", "line", "category", "model", "produced_qty", "inspector"],
    }


def describe_tools() -> dict[str, Any]:
    row_schema = _create_row_schema()
    create_props: dict[str, Any] = dict(row_schema["properties"])
    create_props["rows"] = {
        "type": "array",
        "minItems": 1,
        "maxItems": MAX_BATCH_ROWS,
        "items": row_schema,
        "description": "Optional batch of 1-20 inspection rows to insert atomically in one transaction (mutually exclusive with top-level row fields).",
    }
    create_props["commit"] = {
        "type": "boolean",
        "default": False,
        "description": "False = validation dry-run returning rows_preview + preview_token; True = atomic INSERT commit.",
    }
    create_props["preview_token"] = {
        "type": "string",
        "description": "Required when commit=true; single-use pproc.* token from dry-run.",
    }
    create_props["note"] = {
        "type": "string",
        "description": "Required when commit=true; explicit confirmation note (4-200 chars).",
    }

    cause_props = {
        col: {"type": "integer", "minimum": 0}
        for col in ALLOWED_REPAIR_CAUSE_COLUMNS
    }

    return {
        "service": SERVICE_NAME,
        "tools": [
            {
                "name": "qms_process_lookup",
                "action": "lookup",
                "lock": "qms_read",
                "description": (
                    "Read-only query of NUVOSQL.dbo.[过程失效] (过程检验/过程失效记录). "
                    "Supports filtering by process_id, date_from/date_to (YYYY-MM-DD inclusive), "
                    "line (班组), model (产品型号 substring), category (失效类别), and unrepaired_only."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "process_id": {"type": "integer", "minimum": 1, "description": "Primary key 过程ID."},
                        "date_from": {"type": "string", "description": "Start 生产日期 (YYYY-MM-DD, inclusive)."},
                        "date_to": {"type": "string", "description": "End 生产日期 (YYYY-MM-DD, inclusive)."},
                        "line": {"type": "string", "description": "班组 exact match."},
                        "model": {"type": "string", "description": "产品型号 substring filter."},
                        "category": {"type": "string", "description": "失效类别 (canonical name or alias)."},
                        "unrepaired_only": {
                            "type": "boolean",
                            "default": False,
                            "description": "If true, filter to 修理记录 = 0 AND 交检缺陷数 > 0.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 50,
                            "default": 20,
                            "description": "Maximum rows to return (default 20, max 50).",
                        },
                    },
                },
            },
            {
                "name": "qms_process_create",
                "action": "create",
                "lock": "qms_process_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "Window 1 (QC检验录入): INSERT one or more (up to 20) process inspection records into "
                    "NUVOSQL.dbo.[过程失效] in one atomic SERIALIZABLE transaction. Enforces allowed 班组 scope, "
                    "derives 生产工段, normalizes all 8 失效类别 + bit flags + defect counts + rates, derives 录入人 "
                    "strictly from verified caller QMS identity, and requires two-phase HMAC preview_token + note to commit."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": create_props,
                },
            },
            {
                "name": "qms_process_repair",
                "action": "repair",
                "lock": "qms_process_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "Window 2 (过程失效录入): UPDATE repair result, QC recheck record, responsibility "
                    "attribution counts/rates, or metadata such as 段落 (segment) on existing 过程ID(s) in "
                    "NUVOSQL.dbo.[过程失效]. Supports single `process_id` or batch `process_ids` (1-20, "
                    "metadata-only segment/remark backfill without marking 修理记录=1). Enforces allowed 班组 "
                    "scope, primary cause sum <= 交检缺陷数, 误判 pass-rate restoration, concurrent-modification "
                    "guard via before_snapshot bound in preview_token, and two-phase confirmation."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "process_id": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Existing primary key 过程ID to update (mutually exclusive with process_ids).",
                        },
                        "process_ids": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": 1},
                            "minItems": 1,
                            "maxItems": MAX_BATCH_ROWS,
                            "description": (
                                "Optional batch list of 过程IDs (1-20, mutually exclusive with process_id) for "
                                "metadata-only updates such as backfilling segment (段落) without marking 修理记录=1."
                            ),
                        },
                        "segment": {
                            "type": "string",
                            "description": (
                                "段落 (optional, max 50 chars; pass '' to clear). Can be updated alone (single "
                                "process_id or batch process_ids) without setting 修理记录=1, or alongside repair_result."
                            ),
                        },
                        "repair_result": {
                            "type": "string",
                            "description": "修理结果 (required when updating repair/recheck/cause fields; omit for segment-only backfill).",
                        },
                        "repairer": {"type": "string", "description": "修理员 (optional)."},
                        "material_model": {
                            "type": "string",
                            "description": "物料型号 (optional; pass empty string '' to clear to NULL).",
                        },
                        "recheck_date": {"type": "string", "description": "复检日期 (YYYY-MM-DD, optional)."},
                        "recheck_result": {"type": "string", "description": "复检结果, e.g. '合格' / '不合格' (optional)."},
                        "recheck_inspector": {"type": "string", "description": "复检检验员 (optional)."},
                        "causes": {
                            "type": "object",
                            "properties": cause_props,
                            "additionalProperties": False,
                            "description": (
                                "Optional dict of non-negative int attribution counts. Primary 6 "
                                "(贴片厂, 原材料, 基板人为, 装配人为, 其它原因, 误判) sum must not exceed 交检缺陷数."
                            ),
                        },
                        "remark": {"type": "string", "description": "备注 (optional)."},
                        "commit": {
                            "type": "boolean",
                            "default": False,
                            "description": "False = dry-run preview returning diff + preview_token; True = atomic UPDATE commit.",
                        },
                        "preview_token": {
                            "type": "string",
                            "description": "Required when commit=true; single-use pproc.* token from dry-run.",
                        },
                        "note": {
                            "type": "string",
                            "description": "Required when commit=true; explicit confirmation note (4-200 chars).",
                        },
                    },
                    "required": [],
                },
            },
        ],
    }


def get_allowed_lines() -> tuple[str, ...]:
    """Return allowed 班组 scope, overridable via NUVO_QMS_PROCESS_LINES (comma-separated)."""
    raw = str(os.environ.get("NUVO_QMS_PROCESS_LINES") or "").strip()
    if not raw:
        return DEFAULT_ALLOWED_LINES
    items = tuple(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))
    if not items:
        return DEFAULT_ALLOWED_LINES
    return items


def _check_line_allowed(line: Any, *, context: str = "") -> str:
    if not isinstance(line, str):
        raise AdapterError("INVALID_ARG", f"班组 (line) must be a string{f' ({context})' if context else ''}.")
    clean = line.strip()
    allowed = get_allowed_lines()
    if not clean:
        raise AdapterError("INVALID_ARG", f"班组 (line) cannot be empty{f' ({context})' if context else ''}.")
    if "*" not in allowed and clean not in allowed:
        raise AdapterError(
            "LINE_NOT_ALLOWED",
            f"班组 {clean!r} 不在允许的过程检验操作范围内（允许：{', '.join(allowed)}）。",
            details={"line": clean, "allowed_lines": list(allowed)},
        )
    return clean


def resolve_qms_operator_name(caller: dict[str, Any]) -> str:
    """Resolve the caller's bound Chinese QMS name strictly from gateway-verified claims."""
    _, name = _shared_resolve_qms_operator(caller, short_name_map=DEFAULT_QMS_SHORT_NAME_MAP)
    if not name:
        raise AdapterError(
            "UNBOUND_QMS_ACCOUNT",
            f"Current user ({caller.get('principal') or 'unknown'}) has no QMS account bound.",
            details={"principal": caller.get("principal")},
        )
    if (
        len(name) > 40
        or name.startswith("-")
        or any(ord(c) < 32 or ord(c) == 127 or c in _FORBIDDEN_NAME_CHARS for c in name)
    ):
        raise AdapterError("INVALID_QMS_ACCOUNT", f"Invalid bound QMS account name {name!r}")
    return name


def normalize_category(raw: Any) -> CategorySpec:
    if not isinstance(raw, str):
        raise AdapterError("INVALID_CATEGORY", "失效类别 (category) must be a string.")
    val = raw.strip()
    if not val:
        raise AdapterError("INVALID_CATEGORY", "失效类别 (category) is required.")
    spec = _CATEGORY_LOOKUP.get(val)
    if spec is None:
        canonical_names = [s.canonical for s in CATEGORY_SPECS]
        raise AdapterError(
            "INVALID_CATEGORY",
            f"Unsupported 失效类别 {val!r}; supported: {', '.join(canonical_names)}.",
            details={"category": val, "allowed_categories": canonical_names},
        )
    return spec


def _validate_date_ymd(field: str, raw: Any, *, required: bool = True) -> str:
    if raw is None:
        if required:
            raise AdapterError("INVALID_ARG", f"{field} is required (expected YYYY-MM-DD).")
        return ""
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{field} must be a date string (YYYY-MM-DD), got {type(raw).__name__}.")
    text = raw.strip()
    if not text:
        if required:
            raise AdapterError("INVALID_ARG", f"{field} is required (expected YYYY-MM-DD).")
        return ""
    normalized = text.replace("/", "-").replace(".", "-")
    if not re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", normalized):
        raise AdapterError("INVALID_ARG", f"Invalid date for {field}: {raw!r} (expected YYYY-MM-DD).")
    try:
        dt = datetime.strptime(normalized, "%Y-%m-%d")
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", f"Invalid calendar date for {field}: {raw!r}.") from exc
    if dt.year < 1753 or dt.year > 9999:
        raise AdapterError(
            "INVALID_ARG",
            f"Year out of SQL Server datetime range (1753-9999) for {field}: {raw!r}.",
        )
    return dt.strftime("%Y-%m-%d")


def _validate_int(field: str, raw: Any, *, min_val: int = 0, max_val: int = 10_000_000, default: int | None = None) -> int:
    if raw is None or raw == "":
        if default is not None:
            return default
        raise AdapterError("INVALID_ARG", f"{field} is required and must be an integer.")
    if isinstance(raw, (bool, dict, list)):
        raise AdapterError("INVALID_ARG", f"{field} must be an integer, got {type(raw).__name__}.")
    if isinstance(raw, float):
        if not raw.is_integer():
            raise AdapterError("INVALID_ARG", f"{field} must be an integer, got {raw!r}.")
        val = int(raw)
    elif isinstance(raw, int):
        val = raw
    else:
        s = str(raw).strip()
        if not re.match(r"^-?\d+$", s):
            raise AdapterError("INVALID_ARG", f"{field} must be an integer, got {raw!r}.")
        val = int(s)
    if val < min_val or val > max_val:
        raise AdapterError("INVALID_ARG", f"{field} out of range ({min_val}..{max_val}): {val}.")
    return val


def _validate_text(
    field: str,
    raw: Any,
    *,
    required: bool = False,
    max_len: int = 200,
    forbid_name_chars: bool = False,
) -> str:
    if raw is None:
        if required:
            raise AdapterError("INVALID_ARG", f"{field} is required.")
        return ""
    if isinstance(raw, (bool, dict, list)):
        raise AdapterError("INVALID_ARG", f"{field} must be a text string.")
    val = str(raw).strip()
    if not val:
        if required:
            raise AdapterError("INVALID_ARG", f"{field} cannot be empty.")
        return ""
    if len(val) > max_len:
        raise AdapterError("INVALID_ARG", f"{field} exceeds maximum length {max_len}.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise AdapterError("INVALID_ARG", f"{field} contains forbidden control characters.")
    if forbid_name_chars and (val.startswith("-") or any(ch in _FORBIDDEN_NAME_CHARS for ch in val)):
        raise AdapterError("INVALID_ARG", f"{field} contains forbidden characters: {val!r}.")
    return val


def _validate_note(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AdapterError(
            "CONFIRM_NOTE_REQUIRED",
            "Formal commit requires a string confirmation note (4-200 chars).",
        )
    val = raw.strip()
    if len(val) < 4 or len(val) > 200 or val.startswith("-"):
        raise AdapterError(
            "CONFIRM_NOTE_REQUIRED",
            "Formal commit requires a clear confirmation note (4-200 chars).",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_NOTE_CHARS for ch in val):
        raise AdapterError("INVALID_ARG", "Confirmation note contains forbidden control or quote characters.")
    return val


def _safe_int(raw: Any, default: int = 0) -> int:
    if raw is None or raw == "" or isinstance(raw, bool):
        return default
    try:
        return int(round(float(raw)))
    except (TypeError, ValueError):
        return default


def _normalize_snapshot_value(col: str, val: Any) -> Any:
    """Normalize DB column values for deterministic before_snapshot hashing."""
    if val is None:
        return None
    if isinstance(val, bool):
        return 1 if val else 0
    if col in ("修理记录",):
        return 1 if _safe_int(val, 0) != 0 else 0
    if col in (
        "生产数",
        "交检缺陷数",
        "不合格数",
        "总合格数",
    ) or col in ALLOWED_REPAIR_CAUSE_COLUMNS:
        return _safe_int(val, 0)
    if col in ("总合格率",) or col in ALL_FAIL_RATE_COLUMNS or col in ALL_PASS_RATE_COLUMNS:
        try:
            return round(float(val), 2)
        except (TypeError, ValueError):
            return 0.0
    if col == "复检日期":
        s = str(val).strip()
        if not s:
            return None
        m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
        if m:
            return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        return s
    s = str(val).strip()
    return s if s != "" else None


def extract_before_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    """Capture canonical mutable columns of an existing dbo.[过程失效] row for anti-TOCTOU binding."""
    return {col: _normalize_snapshot_value(col, row.get(col)) for col in REPAIR_MUTABLE_COLUMNS}


def normalize_create_row(raw_row: dict[str, Any], *, operator: str, row_index: int = 1) -> dict[str, Any]:
    """Validate and expand one QC inspection row into the full dbo.[过程失效] INSERT column dict."""
    if not isinstance(raw_row, dict):
        raise AdapterError("INVALID_ARG", f"rows[{row_index}] must be an object.")

    ctx = f"rows[{row_index}]"
    prod_date = _validate_date_ymd(f"{ctx}.production_date", raw_row.get("production_date"), required=True)
    dt = datetime.strptime(prod_date, "%Y-%m-%d")

    line = _check_line_allowed(raw_row.get("line"), context=ctx)
    raw_stage_val = raw_row.get("stage")
    if raw_stage_val is not None and not isinstance(raw_stage_val, str):
        raise AdapterError("INVALID_ARG", f"{ctx}.stage must be a string.")
    raw_stage = (raw_stage_val or "").strip()
    if raw_stage:
        if raw_stage not in ALLOWED_STAGES:
            raise AdapterError(
                "INVALID_ARG",
                f"{ctx}.stage must be one of {sorted(ALLOWED_STAGES)}, got {raw_stage!r}.",
            )
        stage = raw_stage
    else:
        stage = DEFAULT_LINE_TO_STAGE.get(line, "")
        if not stage:
            raise AdapterError(
                "INVALID_ARG",
                f"{ctx}.stage is required for custom line {line!r} (allowed: 基板/半成品/成品).",
            )

    cat_spec = normalize_category(raw_row.get("category"))
    model = _validate_text(f"{ctx}.model", raw_row.get("model"), required=True, max_len=100)
    produced_qty = _validate_int(f"{ctx}.produced_qty", raw_row.get("produced_qty"), min_val=1)
    defect_qty = _validate_int(f"{ctx}.defect_qty", raw_row.get("defect_qty"), min_val=0, default=0)
    if defect_qty > produced_qty:
        raise AdapterError(
            "INVALID_ARG",
            f"{ctx}.defect_qty ({defect_qty}) cannot exceed produced_qty ({produced_qty}).",
            details={"row_index": row_index, "produced_qty": produced_qty, "defect_qty": defect_qty},
        )

    inspector = _validate_text(
        f"{ctx}.inspector",
        raw_row.get("inspector"),
        required=True,
        max_len=40,
        forbid_name_chars=True,
    )

    raw_clean_val = raw_row.get("clean_bad_unit")
    if raw_clean_val is None or raw_clean_val == "":
        raw_clean = "非清坏机"
    elif not isinstance(raw_clean_val, str):
        raise AdapterError("INVALID_ARG", f"{ctx}.clean_bad_unit must be a string ('非清坏机' or '清坏机').")
    else:
        raw_clean = raw_clean_val.strip()
    if raw_clean not in ALLOWED_CLEAN_BAD_UNIT:
        raise AdapterError(
            "INVALID_ARG",
            f"{ctx}.clean_bad_unit must be '非清坏机' or '清坏机', got {raw_clean!r}.",
        )

    order_no = _validate_text(f"{ctx}.order_no", raw_row.get("order_no"), required=False, max_len=100)
    order_qty = _validate_int(f"{ctx}.order_qty", raw_row.get("order_qty"), min_val=0, default=0)
    segment = _validate_text(f"{ctx}.segment", raw_row.get("segment"), required=False, max_len=50)
    serial_no = _validate_text(f"{ctx}.serial_no", raw_row.get("serial_no"), required=False, max_len=100)
    fault_phenomenon = _validate_text(
        f"{ctx}.fault_phenomenon", raw_row.get("fault_phenomenon"), required=False, max_len=500
    )
    remark = _validate_text(f"{ctx}.remark", raw_row.get("remark"), required=False, max_len=250)
    customer = _validate_text(f"{ctx}.customer", raw_row.get("customer"), required=False, max_len=100)

    if defect_qty > 0 and not fault_phenomenon:
        raise AdapterError(
            "FAULT_PHENOMENON_REQUIRED",
            f"{ctx}: 交检缺陷数 > 0 ({defect_qty}) 时必须填写故障现象 (fault_phenomenon)。",
            details={"row_index": row_index, "defect_qty": defect_qty},
        )

    pass_qty = produced_qty - defect_qty
    pass_rate = round(pass_qty * 100.0 / produced_qty, 2)
    fail_rate = round(defect_qty * 100.0 / produced_qty, 2)

    record: dict[str, Any] = {
        "生产日期": prod_date,
        "年度": dt.year,
        "月份": dt.month,
        "班组": line,
        "生产工段": stage,
        "失效类别": cat_spec.canonical,
        "产品型号": model,
        "订单号": order_no,
        "订单数": order_qty,
        "段落": segment,
        "序列号": serial_no,
        "生产数": produced_qty,
        "交检缺陷数": defect_qty,
        "合格数": pass_qty,
        "不合格数": defect_qty,
        "总合格数": pass_qty,
        "合格率": pass_rate,
        "总合格率": pass_rate,
        "失效率": fail_rate,
        "故障现象": fault_phenomenon,
        "检验员": inspector,
        "清坏机": raw_clean,
        "备注": remark,
        "客户名": customer,
        "录入人": operator,
    }

    # Explicit 7 category bit flags + 修理记录 = 0
    for bit_col in ALL_CATEGORY_BITS:
        record[bit_col] = 1 if (cat_spec.bit_col and bit_col == cat_spec.bit_col) else 0
    record["修理记录"] = 0

    # Initialize all 16 count columns to 0, then set active category defect column
    for cnt_col in ALL_COUNT_COLUMNS:
        record[cnt_col] = 0
    record[cat_spec.defect_col] = defect_qty

    # Initialize all rate columns
    for fr_col in ALL_FAIL_RATE_COLUMNS:
        record[fr_col] = 0.0
    for pr_col in ALL_PASS_RATE_COLUMNS:
        record[pr_col] = 100.0
    if cat_spec.is_machine_insert:
        record["机插检验合格率"] = min(99, int(pass_rate)) if defect_qty > 0 else 100
    else:
        record["机插检验合格率"] = 0

    if defect_qty > 0:
        for fr_col in cat_spec.fail_rate_cols:
            record[fr_col] = fail_rate
        if cat_spec.pass_rate_col:
            record[cat_spec.pass_rate_col] = pass_rate

    return record


def extract_create_rows(args: dict[str, Any], *, operator: str) -> list[dict[str, Any]]:
    """Support either single-record top-level fields OR `rows: [...]` batch (1..20)."""
    has_rows_key = "rows" in args and args.get("rows") is not None
    has_top_fields = any(
        k in args and args.get(k) is not None and args.get(k) != ""
        for k in SINGLE_ROW_CREATE_FIELDS
    )

    if has_rows_key and has_top_fields:
        raise AdapterError(
            "INVALID_ARG",
            "Pass either top-level single-row fields OR `rows` array, not both.",
        )

    if has_rows_key:
        raw_list = args.get("rows")
        if not isinstance(raw_list, list) or len(raw_list) == 0:
            raise AdapterError("INVALID_ARG", "rows must be a non-empty array of inspection objects.")
        if len(raw_list) > MAX_BATCH_ROWS:
            raise AdapterError(
                "BATCH_LIMIT_EXCEEDED",
                f"Batch create supports at most {MAX_BATCH_ROWS} rows per transaction, got {len(raw_list)}.",
                details={"max_rows": MAX_BATCH_ROWS, "requested_rows": len(raw_list)},
            )
        return [normalize_create_row(item, operator=operator, row_index=idx) for idx, item in enumerate(raw_list, start=1)]

    return [normalize_create_row(args, operator=operator, row_index=1)]


def build_repair_plan(
    row: dict[str, Any],
    args: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], int, int, dict[str, int], bool, list[str]]:
    """Validate repair/segment inputs against existing DB row and compute updates, before_snapshot, primary_sum, unallocated_defects, effective_primary, already_repaired, warnings."""
    process_id = _safe_int(row.get("过程ID"))
    _check_line_allowed(str(row.get("班组") or ""), context=f"过程ID={process_id}")

    has_repair_result = "repair_result" in args and args.get("repair_result") is not None
    repair_result = (
        _validate_text("repair_result", args.get("repair_result"), required=True, max_len=500)
        if has_repair_result
        else ""
    )
    has_segment = "segment" in args and args.get("segment") is not None
    segment = (
        _validate_text("segment", args.get("segment"), required=False, max_len=50)
        if has_segment
        else ""
    )
    has_repair_only_field = any(
        k in args and args.get(k) is not None
        for k in ("repairer", "material_model", "recheck_date", "recheck_result", "recheck_inspector", "causes")
    )
    if has_repair_only_field and not has_repair_result:
        raise AdapterError(
            "INVALID_ARG",
            "repair_result is required when updating repair/recheck/cause fields.",
        )
    if not has_repair_result and not has_segment:
        raise AdapterError(
            "INVALID_ARG",
            "Must provide repair_result and/or segment.",
        )

    repairer = _validate_text("repairer", args.get("repairer"), required=False, max_len=40, forbid_name_chars=True)
    material_model = _validate_text("material_model", args.get("material_model"), required=False, max_len=250)
    recheck_date = _validate_date_ymd("recheck_date", args.get("recheck_date"), required=False)
    recheck_result = _validate_text("recheck_result", args.get("recheck_result"), required=False, max_len=50)
    recheck_inspector = _validate_text(
        "recheck_inspector", args.get("recheck_inspector"), required=False, max_len=40, forbid_name_chars=True
    )
    remark = _validate_text("remark", args.get("remark"), required=False, max_len=250)

    raw_causes = args.get("causes")
    clean_causes: dict[str, int] = {}
    if raw_causes is not None:
        if not isinstance(raw_causes, dict):
            raise AdapterError("INVALID_ARG", "causes must be an object mapping cause column names to non-negative ints.")
        allowed_cause_set = set(ALLOWED_REPAIR_CAUSE_COLUMNS)
        for k, v in raw_causes.items():
            if not isinstance(k, str):
                raise AdapterError("INVALID_ARG", "causes keys must be column name strings.")
            col_name = k.strip()
            if col_name not in allowed_cause_set:
                raise AdapterError(
                    "CAUSE_COLUMN_NOT_ALLOWED",
                    f"Unknown cause column {col_name!r}; allowed: {', '.join(ALLOWED_REPAIR_CAUSE_COLUMNS)}.",
                    details={"column": col_name, "allowed_causes": list(ALLOWED_REPAIR_CAUSE_COLUMNS)},
                )
            clean_causes[col_name] = _validate_int(f"causes.{col_name}", v, min_val=0)

    row_produced = _safe_int(row.get("生产数"), 0)
    row_defects = _safe_int(row.get("交检缺陷数"), 0)
    row_unqualified = row_defects if row.get("不合格数") is None else _safe_int(row.get("不合格数"), row_defects)
    already_repaired = _safe_int(row.get("修理记录"), 0) != 0

    warnings: list[str] = []
    if has_repair_result:
        if already_repaired:
            warnings.append(f"过程ID={process_id} 已有修理记录（修理记录=1），本次操作将覆盖/追加现有修理内容，请仔细核对 retained causes 与 diff。")
        if row_defects == 0:
            warnings.append(f"过程ID={process_id} 交检缺陷数为 0（全合格记录），确认是否确实需要标记 修理记录=1。")

    effective_primary: dict[str, int] = {
        col: (clean_causes[col] if col in clean_causes else _safe_int(row.get(col), 0))
        for col in PRIMARY_CAUSE_COLUMNS
    }
    primary_sum = sum(effective_primary.values())
    has_primary_input = any(col in clean_causes for col in PRIMARY_CAUSE_COLUMNS)
    has_secondary_input = any(col in clean_causes for col in SECONDARY_CAUSE_COLUMNS)

    if (has_primary_input or has_secondary_input) and row_produced <= 0:
        raise AdapterError(
            "INVALID_ROW_STATE",
            f"过程ID={process_id} 的生产数为 {row_produced}，无法重算不良率/合格率，拒绝写入责任归因数量。",
            details={"process_id": process_id, "produced_qty": row_produced},
        )

    if has_primary_input and primary_sum > row_defects:
        raise AdapterError(
            "CAUSE_SUM_EXCEEDS_DEFECTS",
            f"责任归因 6 项之和 ({primary_sum}) 超过该记录交检缺陷数 ({row_defects})，拒绝写入。",
            details={
                "process_id": process_id,
                "primary_sum": primary_sum,
                "defect_qty": row_defects,
                "effective_primary": effective_primary,
            },
        )

    for sec_col in SECONDARY_CAUSE_COLUMNS:
        if sec_col in clean_causes:
            sec_val = clean_causes[sec_col]
            if sec_val > row_defects or sec_val > row_produced:
                raise AdapterError(
                    "CAUSE_SUM_EXCEEDS_DEFECTS",
                    f"辅助分类列 {sec_col} ({sec_val}) 超过该记录交检缺陷数 ({row_defects}) 或生产数 ({row_produced})，拒绝写入。",
                    details={
                        "process_id": process_id,
                        "column": sec_col,
                        "value": sec_val,
                        "defect_qty": row_defects,
                        "produced_qty": row_produced,
                    },
                )

    unallocated_defects = row_defects - primary_sum

    updates: dict[str, Any] = {}
    if has_repair_result:
        updates["修理记录"] = 1
        updates["修理结果"] = repair_result
    if has_segment:
        updates["段落"] = segment
    if repairer:
        updates["修理员"] = repairer
    if "material_model" in args and args.get("material_model") is not None:
        updates["物料型号"] = material_model if material_model else None
    if recheck_date:
        updates["复检日期"] = recheck_date
    if recheck_result:
        updates["复检结果"] = recheck_result
    if recheck_inspector:
        updates["复检检验员"] = recheck_inspector
    if remark:
        updates["备注"] = remark

    for col_name, val in clean_causes.items():
        updates[col_name] = val

    if has_primary_input and row_produced > 0:
        misjudge = effective_primary["误判"]
        total_pass = min(row_produced, row_produced - max(0, row_unqualified - misjudge))
        updates["总合格数"] = total_pass
        updates["总合格率"] = round(total_pass * 100.0 / row_produced, 2)
        updates["贴片失效率"] = round(effective_primary["贴片厂"] * 100.0 / row_produced, 2)
        updates["基板人为失效率"] = round(effective_primary["基板人为"] * 100.0 / row_produced, 2)
        updates["装配人为失效率"] = round(effective_primary["装配人为"] * 100.0 / row_produced, 2)
        updates["原材料失效率"] = round(effective_primary["原材料"] * 100.0 / row_produced, 2)
        updates["原因不明率"] = round(effective_primary["其它原因"] * 100.0 / row_produced, 2)

    if has_secondary_input and row_produced > 0:
        for sec_col in SECONDARY_CAUSE_COLUMNS:
            if sec_col not in clean_causes:
                continue
            sec_val = clean_causes[sec_col]
            sec_fail_rate = round(sec_val * 100.0 / row_produced, 2)
            sec_pass_rate = round((row_produced - sec_val) * 100.0 / row_produced, 2)
            fail_cols, pass_col = SECONDARY_CAUSE_RATE_MAP[sec_col]
            for fc in fail_cols:
                updates[fc] = sec_fail_rate
            if pass_col:
                updates[pass_col] = sec_pass_rate

    before_snapshot = extract_before_snapshot(row)
    return updates, before_snapshot, primary_sum, unallocated_defects, effective_primary, already_repaired, warnings


def _preview_secret() -> str:
    return _shared_get_preview_secret(AdapterError)


def _preview_payload_digest(
    *,
    action: str,
    caller: dict[str, Any],
    operator: str,
    payload: dict[str, Any],
) -> str:
    return _shared_payload_digest(
        {
            "action": action,
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
            "operator": operator,
            "payload": payload,
        }
    )


_KNOWN_PREVIEW_PREFIXES = (
    "pproc",
    "pqa",
    "pqt",
    "pqaa",
    "pqau",
    "ptrk",
    "ppat",
    "pplan",
    "ppoc",
    "pmrp",
    "pstock",
    "p2001",
)


def _used_token_store_path() -> Path:
    return resolve_preview_store_path("NUVO_QMS_PROCESS_PREVIEW_STORE")


def _make_guard() -> TwoPhaseGuard:
    return TwoPhaseGuard(
        prefix=PREVIEW_PREFIX,
        used_store_path=_used_token_store_path(),
        ttl_sec=PREVIEW_TTL_SEC,
        known_prefixes=_KNOWN_PREVIEW_PREFIXES,
        require_run_id=False,
        error_cls=AdapterError,
    )


def mint_preview_token(
    *,
    action: str,
    caller: dict[str, Any],
    operator: str,
    payload: dict[str, Any],
    now_ts: int | None = None,
) -> tuple[str, int]:
    digest = _preview_payload_digest(action=action, caller=caller, operator=operator, payload=payload)
    return _make_guard().mint_digest(digest, caller, now_ts=now_ts)


def _parse_preview_token_parts(token: str, *, now_ts: int | None = None) -> tuple[str, int, str, str]:
    return _shared_verify_preview_header(
        token,
        expected_prefix=PREVIEW_PREFIX,
        now_ts=now_ts,
        error_cls=AdapterError,
    )


def verify_and_consume_preview_token(
    token: str,
    *,
    action: str,
    caller: dict[str, Any],
    operator: str,
    payload: dict[str, Any],
    now_ts: int | None = None,
) -> None:
    expected_digest = _preview_payload_digest(action=action, caller=caller, operator=operator, payload=payload)
    _make_guard().consume_digest(token, expected_digest, caller, now_ts=now_ts)


def _powershell_bin() -> str:
    return os.environ.get("NUVO_POWERSHELL_BIN") or "powershell.exe"


def _ps_exec_script() -> Path:
    custom = str(os.environ.get("NUVO_QMS_PROCESS_EXEC_SCRIPT") or "").strip()
    if custom:
        return Path(custom)
    return Path(__file__).resolve().parent / "qms_process_exec.ps1"


def _qms_db_config_path() -> str:
    explicit = str(os.environ.get("NUVO_QMS_DB_CONFIG") or "").strip()
    if explicit:
        return explicit
    qms_root = str(os.environ.get("NUVO_QMS_ROOT") or "").strip()
    if qms_root:
        candidate = Path(qms_root) / "qms-db.json"
        if candidate.exists():
            return str(candidate)
    return ""


def _qms_audit_log_path() -> str:
    explicit = str(
        os.environ.get("NUVO_QMS_PROCESS_AUDIT_LOG") or os.environ.get("NUVO_QMS_AUDIT_LOG") or ""
    ).strip()
    if explicit:
        return explicit
    qms_root = str(os.environ.get("NUVO_QMS_ROOT") or "").strip()
    if qms_root:
        return str(Path(qms_root) / "qmsquery" / "_logs" / "process-write-audit.jsonl")
    return ""


def run_powershell_stdin(
    script_path: Path,
    payload: dict[str, Any],
    *,
    timeout_sec: float = 30.0,
) -> tuple[int, str, str]:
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
            f"qms_process_exec.ps1 timed out after {timeout_sec:.0f}s.",
            details={"timeout_sec": timeout_sec},
        ) from exc
    return proc.returncode, _shared_decode_ps_bytes(proc.stdout), _shared_decode_ps_bytes(proc.stderr)


def parse_framed_ps_json(stdout: str, stderr: str, rc: int) -> dict[str, Any]:
    """Extract NUVO_PROC_JSON_START ... NUVO_PROC_JSON_END framed JSON from PS1 stdout."""
    for line in stdout.splitlines():
        text = line.strip()
        if _SENTINEL_START not in text:
            continue
        start = text.index(_SENTINEL_START) + len(_SENTINEL_START)
        if not text.endswith(_SENTINEL_END):
            raise AdapterError(
                "QMS_PS_PARSE_ERROR",
                f"Truncated JSON frame from qms_process_exec.ps1: {text[:160]!r}",
            )
        json_str = text[start : -len(_SENTINEL_END)]
        try:
            parsed = json.loads(json_str)
        except json.JSONDecodeError as exc:
            raise AdapterError(
                "QMS_PS_PARSE_ERROR",
                f"Malformed JSON frame from qms_process_exec.ps1: {exc}",
            ) from exc
        if not isinstance(parsed, dict):
            raise AdapterError("QMS_PS_PARSE_ERROR", "Expected JSON object from qms_process_exec.ps1")
        if parsed.get("ok") is True and rc == 0:
            return parsed
        raise AdapterError(
            str(parsed.get("error_code") or "QMS_EXEC_FAILED"),
            str(parsed.get("error") or f"QMS process executor returned failure (exit code {rc})."),
            details=parsed.get("details") if isinstance(parsed.get("details"), dict) else {},
        )

    combined = "\n".join(x for x in (stdout, stderr) if x).strip()
    raise AdapterError(
        "QMS_EXEC_FAILED",
        combined[:500] or f"qms_process_exec.ps1 exited with code {rc} without framed JSON output.",
    )


_SQL_ALLOWED_SELECT_COLUMNS: tuple[str, ...] = (
    "过程ID", "生产日期", "年度", "月份", "班组", "生产工段", "失效类别", "产品型号",
    "订单号", "订单数", "段落", "序列号", "生产数", "交检缺陷数", "合格数", "不合格数",
    "总合格数", "合格率", "总合格率", "失效率", "故障现象", "检验员", "清坏机", "备注",
    "客户名", "录入日期", "录入人",
    "电性能", "外观", "耐压测试", "软件升级", "工艺检查", "产品老化", "更新软件", "修理记录",
    "贴片厂", "基板人为", "装配人为", "原材料", "其它原因", "误判",
    "测耐压", "外观检验", "烧程序", "老化", "查工艺", "电性能失效", "内贸返修", "基板返修", "软件", "机插检验",
    "电性能不良率", "外观不良率", "耐压不良率", "升级程序不良率", "烧程序不良率", "软件失效率",
    "贴片失效率", "基板人为失效率", "装配人为失效率", "原材料失效率", "原因不明率",
    "电性能合格率", "外观合格率", "耐压测试合格率", "老化合格率", "工艺检查合格率", "基板返修合格率", "内贸返修合格率",
    "机插检验合格率",
    "修理结果", "修理员", "物料型号", "复检日期", "复检结果", "复检检验员",
)

_SQL_ALLOWED_SELECT_SET: frozenset[str] = frozenset(_SQL_ALLOWED_SELECT_COLUMNS)

_SQL_ALLOWED_INSERT_COLUMNS: dict[str, str] = {
    "生产日期": "datetime",
    "年度": "int",
    "月份": "int",
    "班组": "nvarchar",
    "生产工段": "nvarchar",
    "失效类别": "nvarchar",
    "产品型号": "nvarchar",
    "订单号": "nvarchar",
    "订单数": "int",
    "段落": "nvarchar",
    "序列号": "nvarchar",
    "生产数": "int",
    "交检缺陷数": "int",
    "合格数": "int",
    "不合格数": "int",
    "总合格数": "int",
    "合格率": "decimal",
    "总合格率": "decimal",
    "失效率": "decimal",
    "故障现象": "nvarchar",
    "检验员": "nvarchar",
    "清坏机": "nvarchar",
    "备注": "nvarchar",
    "客户名": "nvarchar",
    "录入人": "nvarchar",
    "电性能": "bit",
    "外观": "bit",
    "耐压测试": "bit",
    "软件升级": "bit",
    "工艺检查": "bit",
    "产品老化": "bit",
    "更新软件": "bit",
    "修理记录": "bit",
    "贴片厂": "int",
    "基板人为": "int",
    "装配人为": "int",
    "原材料": "int",
    "其它原因": "int",
    "误判": "int",
    "测耐压": "int",
    "外观检验": "int",
    "烧程序": "int",
    "老化": "int",
    "查工艺": "int",
    "电性能失效": "int",
    "内贸返修": "int",
    "基板返修": "int",
    "软件": "int",
    "机插检验": "int",
    "电性能不良率": "decimal",
    "外观不良率": "decimal",
    "耐压不良率": "decimal",
    "升级程序不良率": "decimal",
    "烧程序不良率": "decimal",
    "软件失效率": "decimal",
    "贴片失效率": "decimal",
    "基板人为失效率": "decimal",
    "装配人为失效率": "decimal",
    "原材料失效率": "decimal",
    "原因不明率": "decimal",
    "电性能合格率": "decimal",
    "外观合格率": "decimal",
    "耐压测试合格率": "decimal",
    "老化合格率": "decimal",
    "工艺检查合格率": "decimal",
    "基板返修合格率": "decimal",
    "内贸返修合格率": "decimal",
    "机插检验合格率": "int",
}

_SQL_ALLOWED_REPAIR_COLUMNS: dict[str, str] = {
    "段落": "nvarchar",
    "修理记录": "bit",
    "修理结果": "nvarchar",
    "修理员": "nvarchar",
    "物料型号": "nvarchar",
    "复检日期": "datetime",
    "复检结果": "nvarchar",
    "复检检验员": "nvarchar",
    "备注": "nvarchar",
    "贴片厂": "int",
    "原材料": "int",
    "基板人为": "int",
    "装配人为": "int",
    "其它原因": "int",
    "误判": "int",
    "外观检验": "int",
    "测耐压": "int",
    "老化": "int",
    "烧程序": "int",
    "查工艺": "int",
    "软件": "int",
    "基板返修": "int",
    "电性能失效": "int",
    "内贸返修": "int",
    "总合格数": "int",
    "总合格率": "decimal",
    "贴片失效率": "decimal",
    "基板人为失效率": "decimal",
    "装配人为失效率": "decimal",
    "原材料失效率": "decimal",
    "原因不明率": "decimal",
    "电性能不良率": "decimal",
    "电性能合格率": "decimal",
    "外观不良率": "decimal",
    "外观合格率": "decimal",
    "耐压不良率": "decimal",
    "耐压测试合格率": "decimal",
    "老化合格率": "decimal",
    "烧程序不良率": "decimal",
    "升级程序不良率": "decimal",
    "工艺检查合格率": "decimal",
    "软件失效率": "decimal",
    "基板返修合格率": "decimal",
    "内贸返修合格率": "decimal",
}

_SQL_SNAPSHOT_INT_COLS: frozenset[str] = frozenset(
    {
        "生产数", "交检缺陷数", "不合格数", "总合格数",
        "贴片厂", "原材料", "基板人为", "装配人为", "其它原因", "误判",
        "外观检验", "测耐压", "老化", "烧程序", "查工艺", "软件", "基板返修", "电性能失效", "内贸返修",
    }
)
_SQL_SNAPSHOT_RATE_COLS: frozenset[str] = frozenset(
    {
        "总合格率", "贴片失效率", "基板人为失效率", "装配人为失效率", "原材料失效率", "原因不明率",
        "电性能不良率", "电性能合格率", "外观不良率", "外观合格率",
        "耐压不良率", "耐压测试合格率", "老化合格率", "烧程序不良率", "升级程序不良率",
        "工艺检查合格率", "软件失效率", "基板返修合格率", "内贸返修合格率",
    }
)
_SQL_DATETIME_FULL_COLS: frozenset[str] = frozenset({"录入日期"})
_SQL_SELECT_LIST = ", ".join(f"[{c}]" for c in _SQL_ALLOWED_SELECT_COLUMNS)
_SQL_MAX_DEADLOCK_ATTEMPTS = 4
_SQL_RETRY_DELAYS_SEC: tuple[float, ...] = (0.2, 0.5, 1.1)


def _convert_process_db_row(raw_row: Any, cols: list[str]) -> dict[str, Any]:
    mapped = _qms_sql.row_to_dict(raw_row, cols)
    out: dict[str, Any] = {}
    for col in cols:
        out[col] = _qms_sql.serialize_sql_value(
            mapped.get(col),
            col_name=col,
            date_fmt="%Y-%m-%d %H:%M:%S",
            date_only_fmt="%Y-%m-%d",
            datetime_full_cols=_SQL_DATETIME_FULL_COLS,
            strip_str=True,
            bool_as_int=True,
        )
    return out


def _coerce_process_sql_param(col_type: str, value: Any, param_name: str) -> Any:
    if value is None:
        return None
    if col_type == "int":
        if isinstance(value, bool):
            raise ValueError(f"Invalid int value {value!r} for parameter {param_name}")
        text = str(value).strip()
        if not re.match(r"^-?\d+$", text):
            raise ValueError(f"Invalid int value {value!r} for parameter {param_name}")
        return int(text)
    if col_type == "bit":
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return value == 1
        text = str(value).strip()
        if text in ("0", "1"):
            return text == "1"
        raise ValueError(f"Invalid bit value {value!r} for parameter {param_name}")
    if col_type == "decimal":
        return _qms_sql.parse_decimal_param(value, param_name)
    if col_type == "datetime":
        return _qms_sql.parse_datetime_param(value, param_name)
    return str(value)


def _ps_normalize_snapshot_val(col_name: str, value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if col_name == "修理记录":
        try:
            return "1" if float(value) != 0 else "0"
        except (TypeError, ValueError):
            return "0"
    if col_name in _SQL_SNAPSHOT_INT_COLS:
        try:
            return str(int(round(float(value))))
        except (TypeError, ValueError):
            return "0"
    if col_name in _SQL_SNAPSHOT_RATE_COLS:
        try:
            return f"{round(float(value), 2):.2f}"
        except (TypeError, ValueError):
            return "0.00"
    if col_name == "复检日期":
        s = str(value).strip()
        if not s:
            return None
        m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
        if m:
            return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        return s
    s = str(value).strip()
    return s if s else None


def _parse_single_positive_int_id(raw_item: Any, *, field_label: str) -> int:
    if raw_item is None or isinstance(raw_item, (bool, float, dict, list)):
        raise AdapterError("INVALID_ARG", f"{field_label} must be a positive integer.")
    if isinstance(raw_item, str) and not re.match(r"^\d+$", raw_item):
        raise AdapterError("INVALID_ARG", f"{field_label} must be a positive integer.")
    try:
        pid = int(raw_item)
    except (TypeError, ValueError) as exc:
        raise AdapterError("INVALID_ARG", f"{field_label} must be a positive integer.") from exc
    if pid <= 0:
        raise AdapterError("INVALID_ARG", f"{field_label} must be a positive integer.")
    return pid


def _parse_positive_int_id_list(raw_ids: Any, *, field_label: str) -> list[int]:
    if not isinstance(raw_ids, list):
        raise AdapterError("INVALID_ARG", f"{field_label} must contain positive integers.")
    parsed_ids: list[int] = []
    seen: set[int] = set()
    for raw_item in raw_ids:
        try:
            pid = _parse_single_positive_int_id(raw_item, field_label=field_label)
        except AdapterError as exc:
            raise AdapterError("INVALID_ARG", f"{field_label} must contain positive integers.") from exc
        if pid not in seen:
            seen.add(pid)
            parsed_ids.append(pid)
    return parsed_ids


def _read_process_row_sql(cur: Any, process_id: int, *, with_lock: bool = False) -> dict[str, Any] | None:
    lock_hint = " WITH (UPDLOCK, HOLDLOCK)" if with_lock else ""
    cur.execute(
        f"SELECT {_SQL_SELECT_LIST} FROM dbo.[过程失效]{lock_hint} WHERE [过程ID] = %s",
        (int(process_id),),
    )
    cols = _qms_sql.cursor_columns(cur) or list(_SQL_ALLOWED_SELECT_COLUMNS)
    raw = cur.fetchone()
    if raw is None:
        return None
    extra = cur.fetchone()
    if extra is not None:
        raise RuntimeError(f"Unexpected duplicate rows returned for 过程ID={process_id}")
    return _convert_process_db_row(raw, cols)


def _verify_snapshot_match(
    *,
    process_id: int,
    before_row: dict[str, Any],
    expected_snapshot: dict[str, Any],
) -> None:
    if not expected_snapshot:
        raise AdapterError("INVALID_ARG", f"Empty expected_before snapshot for 过程ID={process_id}.")
    for snap_col, expected_val in expected_snapshot.items():
        if snap_col not in _SQL_ALLOWED_SELECT_SET:
            raise AdapterError(
                "COLUMN_NOT_ALLOWED",
                f"Snapshot column {snap_col!r} is not in the SQL SELECT allowlist.",
            )
        actual_norm = _ps_normalize_snapshot_val(snap_col, before_row.get(snap_col))
        expected_norm = _ps_normalize_snapshot_val(snap_col, expected_val)
        if actual_norm != expected_norm:
            raise AdapterError(
                "PREVIEW_MISMATCH",
                f"Concurrent modification detected on 过程ID={process_id} column {snap_col!r}: "
                "please re-run dry-run preview before committing.",
                details={
                    "process_id": process_id,
                    "column": snap_col,
                    "expected": expected_norm,
                    "actual": actual_norm,
                },
            )


def _resolve_pytds_config(payload: dict[str, Any], db_config: Any) -> Any:
    if db_config is not None:
        return db_config
    cfg_override = str(payload.get("config") or "").strip()
    try:
        return _qms_sql.load_qms_db_config(
            config_path=cfg_override,
            default_database="NUVOSQL",
            use_config_database=False,
            prefer_readonly=False,
            allowed_databases=("NUVOSQL",),
            allow_env_fallback=True,
        )
    except ValueError as exc:
        raise AdapterError("QMS_DB_UNCONFIGURED", str(exc)) from exc


def _resolve_pytds_audit_path(payload: dict[str, Any]) -> str:
    explicit = str(payload.get("audit_log_path") or "").strip()
    return _qms_sql.resolve_qms_audit_log_path(
        "process-write-audit.jsonl",
        explicit_path=explicit,
        env_keys=("NUVO_QMS_PROCESS_AUDIT_LOG", "NUVO_QMS_AUDIT_LOG"),
    )


def _invoke_sql_lookup_process(
    cfg: Any,
    payload: dict[str, Any],
    *,
    connector: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    process_id_val = payload.get("process_id")
    process_ids_val = payload.get("process_ids")
    date_from = str(payload.get("date_from") or "").strip()
    date_to_next = str(payload.get("date_to_next") or "").strip()
    line = str(payload.get("line") or "").strip()
    model = str(payload.get("model") or "").strip()
    category = str(payload.get("category") or "").strip()
    unrepaired_only = bool(payload.get("unrepaired_only", False))
    try:
        limit = int(payload.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(50, limit))

    where_clauses = ["1 = 1"]
    params: list[Any] = []
    if process_id_val is not None:
        lookup_pid = _parse_single_positive_int_id(process_id_val, field_label="process_id")
        where_clauses.append("[过程ID] = %s")
        params.append(lookup_pid)
    if process_ids_val is not None:
        lookup_ids = _parse_positive_int_id_list(process_ids_val, field_label="lookup process_ids")
        if not lookup_ids or len(lookup_ids) > MAX_BATCH_ROWS:
            raise AdapterError("INVALID_ARG", "lookup process_ids must contain 1 to 20 positive integers.")
        placeholders = ", ".join("%s" for _ in lookup_ids)
        where_clauses.append(f"[过程ID] IN ({placeholders})")
        params.extend(lookup_ids)
    if date_from:
        where_clauses.append("[生产日期] >= %s")
        params.append(_coerce_process_sql_param("datetime", date_from, "@dateFrom"))
    if date_to_next:
        where_clauses.append("[生产日期] < %s")
        params.append(_coerce_process_sql_param("datetime", date_to_next, "@dateToNext"))
    if line:
        where_clauses.append("[班组] = %s")
        params.append(line)
    if model:
        where_clauses.append("CHARINDEX(%s, [产品型号]) > 0")
        params.append(model)
    if category:
        where_clauses.append("[失效类别] = %s")
        params.append(category)
    if unrepaired_only:
        where_clauses.append("ISNULL([修理记录], 0) = 0 AND ISNULL([交检缺陷数], 0) > 0")

    sql = (
        f"SELECT TOP {limit} {_SQL_SELECT_LIST} FROM dbo.[过程失效] "
        f"WHERE {' AND '.join(where_clauses)} ORDER BY [过程ID] DESC"
    )
    conn = _qms_sql.connect_qms_sql(
        cfg,
        readonly=True,
        timeout=30,
        login_timeout=10,
        app_name="nuvo-qms-process",
        connector=connector,
    )
    try:
        cur = conn.cursor()
        try:
            if params:
                cur.execute(sql, tuple(params))
            else:
                cur.execute(sql)
            cols = _qms_sql.cursor_columns(cur) or list(_SQL_ALLOWED_SELECT_COLUMNS)
            rows = [_convert_process_db_row(r, cols) for r in cur.fetchall()]
        finally:
            close_cur = getattr(cur, "close", None)
            if callable(close_cur):
                close_cur()
        return {"ok": True, "action": "lookup", "count": len(rows), "rows": rows}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _invoke_sql_create_process(
    cfg: Any,
    payload: dict[str, Any],
    audit_path: str,
    *,
    connector: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    do_commit = bool(payload.get("commit", False))
    operator = str(payload.get("operator") or "")
    note = str(payload.get("note") or "")
    caller_obj = payload.get("caller") if isinstance(payload.get("caller"), dict) else {}
    raw_rows = payload.get("rows")
    if raw_rows is None or not isinstance(raw_rows, list):
        raise AdapterError("INVALID_ARG", "Payload rows is required for create.")
    if len(raw_rows) < 1 or len(raw_rows) > MAX_BATCH_ROWS:
        raise AdapterError(
            "INVALID_ARG",
            f"Batch size must be between 1 and {MAX_BATCH_ROWS} rows, got {len(raw_rows)}.",
        )

    validated_rows: list[dict[str, Any]] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            raise AdapterError("INVALID_ARG", "Each row in create payload must be an object.")
        col_map: dict[str, Any] = {}
        for col_name, col_val in row.items():
            if col_name not in _SQL_ALLOWED_INSERT_COLUMNS:
                raise AdapterError(
                    "COLUMN_NOT_ALLOWED",
                    f"Column {col_name!r} is not in the SQL INSERT allowlist.",
                    details={"column": col_name},
                )
            col_map[col_name] = col_val
        if not col_map:
            raise AdapterError("INVALID_ARG", "Each row in create payload must contain at least one allowed column.")
        validated_rows.append(col_map)

    for attempt in range(1, _SQL_MAX_DEADLOCK_ATTEMPTS + 1):
        conn = None
        committed = False
        should_retry = False
        try:
            conn = _qms_sql.connect_qms_sql(
                cfg,
                readonly=False,
                timeout=30,
                login_timeout=10,
                app_name="nuvo-qms-process",
                connector=connector,
            )
            cur = conn.cursor()
            cur.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            cur.execute("SELECT ISNULL(MAX([过程ID]), 0) + 1 FROM dbo.[过程失效] WITH (TABLOCKX, HOLDLOCK)")
            scalar_row = cur.fetchone()
            if scalar_row is None:
                raise RuntimeError("Failed to allocate next 过程ID.")
            next_id = int(next(iter(scalar_row.values())) if isinstance(scalar_row, dict) else scalar_row[0])

            now_dt = datetime.now().replace(microsecond=0)  # noqa: DTZ005
            inserted_ids: list[int] = []
            inserted_rows: list[dict[str, Any]] = []

            for col_map in validated_rows:
                proc_id = next_id
                next_id += 1
                cols_sql = ["[过程ID]", "[录入日期]"]
                params: list[Any] = [proc_id, now_dt]
                for idx, (col_name, col_val) in enumerate(col_map.items()):
                    if col_name not in _SQL_ALLOWED_INSERT_COLUMNS:
                        raise AdapterError(
                            "COLUMN_NOT_ALLOWED",
                            f"Column {col_name!r} failed INSERT allowlist verification.",
                        )
                    cols_sql.append(f"[{col_name}]")
                    params.append(
                        _coerce_process_sql_param(_SQL_ALLOWED_INSERT_COLUMNS[col_name], col_val, f"@p{idx}")
                    )
                placeholders = ", ".join("%s" for _ in cols_sql)
                cur.execute(
                    f"INSERT INTO dbo.[过程失效] ({', '.join(cols_sql)}) VALUES ({placeholders})",
                    tuple(params),
                )
                affected = int(getattr(cur, "rowcount", -1))
                if affected != 1:
                    raise AdapterError(
                        "ROWCOUNT_MISMATCH",
                        f"Expected INSERT @@ROWCOUNT = 1 for 过程ID={proc_id}, got {affected}.",
                    )
                read_back = _read_process_row_sql(cur, proc_id)
                if read_back is None:
                    raise AdapterError(
                        "POST_INSERT_READ_FAILED",
                        f"Inserted row 过程ID={proc_id} could not be read back.",
                    )
                inserted_ids.append(proc_id)
                inserted_rows.append(read_back)

            audit_warning = ""
            audit_written = False
            if do_commit:
                conn.commit()
                committed = True
                audit_res = _qms_sql.append_qms_audit_log(
                    audit_path,
                    {
                        "timestamp": datetime.now(UTC).isoformat(),
                        "action": "qms_process_create",
                        "operator": operator,
                        "caller": caller_obj,
                        "note": note,
                        "process_ids": inserted_ids,
                        "row_count": len(inserted_ids),
                        "rows": inserted_rows,
                    },
                )
                audit_written = bool(audit_res["written"])
                if not audit_written:
                    audit_warning = (
                        f"Committed to NUVOSQL successfully, but failed to append audit log: {audit_res['warning']}"
                    )
            else:
                conn.rollback()

            out_payload: dict[str, Any] = {
                "ok": True,
                "action": "create",
                "mode": "commit" if do_commit else "dry_run",
                "committed": do_commit,
                "audit_log_written": audit_written,
                "process_ids": inserted_ids,
                "row_count": len(inserted_ids),
                "rows": inserted_rows,
                "audit_log": audit_path if do_commit else "",
            }
            if attempt > 1:
                out_payload["deadlock_retries"] = attempt - 1
            if audit_warning:
                out_payload["audit_warning"] = audit_warning
            return out_payload
        except AdapterError:
            if not committed and conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        except Exception as exc:
            if not committed and conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if not committed and attempt < _SQL_MAX_DEADLOCK_ATTEMPTS and _qms_sql.is_sql_deadlock(exc):
                should_retry = True
            else:
                raise AdapterError(
                    "QMS_SQL_ERROR",
                    str(exc),
                    details={"attempts": attempt, "deadlock_retries": attempt - 1},
                ) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if should_retry:
            time.sleep(_SQL_RETRY_DELAYS_SEC[attempt - 1] + random.uniform(0.0, 0.15))
    raise AdapterError("QMS_SQL_ERROR", "Exhausted deadlock retry attempts during create.")


def _invoke_sql_repair_process(
    cfg: Any,
    payload: dict[str, Any],
    audit_path: str,
    *,
    connector: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    do_commit = bool(payload.get("commit", False))
    process_id_val = payload.get("process_id")
    process_ids_val = payload.get("process_ids")
    operator = str(payload.get("operator") or "")
    note = str(payload.get("note") or "")
    caller_obj = payload.get("caller") if isinstance(payload.get("caller"), dict) else {}
    updates_obj = payload.get("updates")
    expected_before_obj = payload.get("expected_before")
    expected_before_by_id_obj = payload.get("expected_before_by_id")

    is_batch = process_ids_val is not None
    if is_batch and process_id_val is not None:
        raise AdapterError("INVALID_ARG", "Payload must specify either process_id or process_ids, not both.")

    update_pairs: dict[str, Any] = {}
    if isinstance(updates_obj, dict):
        for col_name, col_val in updates_obj.items():
            if col_name not in _SQL_ALLOWED_REPAIR_COLUMNS:
                raise AdapterError(
                    "COLUMN_NOT_ALLOWED",
                    f"Column {col_name!r} is not in the SQL repair allowlist.",
                    details={"column": col_name},
                )
            update_pairs[col_name] = col_val
    if not update_pairs:
        raise AdapterError("INVALID_ARG", "Payload updates must contain at least one allowed repair column.")

    if is_batch:
        batch_ids = _parse_positive_int_id_list(process_ids_val, field_label="process_ids")
        if len(batch_ids) != len(process_ids_val):
            raise AdapterError("INVALID_ARG", "Duplicate process_id in process_ids.")
        if not batch_ids or len(batch_ids) > MAX_BATCH_ROWS:
            raise AdapterError("INVALID_ARG", f"process_ids must contain 1 to {MAX_BATCH_ROWS} unique positive integers.")
        batch_ids.sort()
        if do_commit and not isinstance(expected_before_by_id_obj, dict):
            raise AdapterError("INVALID_ARG", "Batch commit repair requires expected_before_by_id snapshot map.")

        for attempt in range(1, _SQL_MAX_DEADLOCK_ATTEMPTS + 1):
            conn = None
            committed = False
            should_retry = False
            try:
                conn = _qms_sql.connect_qms_sql(
                    cfg,
                    readonly=False,
                    timeout=30,
                    login_timeout=10,
                    app_name="nuvo-qms-process",
                    connector=connector,
                )
                cur = conn.cursor()
                cur.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                before_by_id: dict[str, dict[str, Any]] = {}
                after_by_id: dict[str, dict[str, Any]] = {}
                rows_out: list[dict[str, Any]] = []

                for pid_item in batch_ids:
                    pid_str = str(pid_item)
                    before_row = _read_process_row_sql(cur, pid_item, with_lock=True)
                    if before_row is None:
                        raise AdapterError(
                            "PROCESS_RECORD_NOT_FOUND",
                            f"No row found in dbo.[过程失效] for 过程ID={pid_item}.",
                            details={"process_id": pid_item},
                        )
                    snap_for_id = expected_before_by_id_obj.get(pid_str) if isinstance(expected_before_by_id_obj, dict) else None
                    if do_commit and not isinstance(snap_for_id, dict):
                        raise AdapterError("INVALID_ARG", f"Missing expected_before_by_id entry for 过程ID={pid_item}.")
                    if isinstance(snap_for_id, dict):
                        _verify_snapshot_match(
                            process_id=pid_item,
                            before_row=before_row,
                            expected_snapshot=snap_for_id,
                        )

                    set_clauses: list[str] = []
                    params: list[Any] = []
                    for idx, (col_name, col_val) in enumerate(update_pairs.items()):
                        if col_name not in _SQL_ALLOWED_REPAIR_COLUMNS:
                            raise AdapterError(
                                "COLUMN_NOT_ALLOWED",
                                f"Column {col_name!r} failed repair allowlist verification.",
                            )
                        set_clauses.append(f"[{col_name}] = %s")
                        params.append(
                            _coerce_process_sql_param(_SQL_ALLOWED_REPAIR_COLUMNS[col_name], col_val, f"@p{idx}")
                        )
                    params.append(pid_item)
                    cur.execute(
                        f"UPDATE dbo.[过程失效] SET {', '.join(set_clauses)} WHERE [过程ID] = %s",
                        tuple(params),
                    )
                    affected = int(getattr(cur, "rowcount", -1))
                    if affected != 1:
                        raise AdapterError(
                            "ROWCOUNT_MISMATCH",
                            f"Expected UPDATE @@ROWCOUNT = 1 for 过程ID={pid_item}, got {affected}.",
                            details={"process_id": pid_item, "rowcount": affected},
                        )
                    after_row = _read_process_row_sql(cur, pid_item)
                    if after_row is None:
                        raise AdapterError(
                            "POST_UPDATE_READ_FAILED",
                            f"Row 过程ID={pid_item} disappeared after UPDATE.",
                        )
                    before_subset = {c: before_row.get(c) for c in update_pairs}
                    after_subset = {c: after_row.get(c) for c in update_pairs}
                    diff_list = [
                        {"column": c, "before": before_row.get(c), "after": after_row.get(c)}
                        for c in update_pairs
                    ]
                    before_by_id[pid_str] = before_subset
                    after_by_id[pid_str] = after_subset
                    rows_out.append(
                        {
                            "process_id": pid_item,
                            "rowcount": affected,
                            "before": before_subset,
                            "after": after_subset,
                            "diff": diff_list,
                        }
                    )

                audit_warning = ""
                audit_written = False
                if do_commit:
                    conn.commit()
                    committed = True
                    audit_res = _qms_sql.append_qms_audit_log(
                        audit_path,
                        {
                            "timestamp": datetime.now(UTC).isoformat(),
                            "action": "qms_process_repair_batch",
                            "process_ids": batch_ids,
                            "operator": operator,
                            "caller": caller_obj,
                            "note": note,
                            "changed_columns": list(update_pairs.keys()),
                            "before_by_id": before_by_id,
                            "after_by_id": after_by_id,
                        },
                    )
                    audit_written = bool(audit_res["written"])
                    if not audit_written:
                        audit_warning = (
                            f"Committed batch to NUVOSQL successfully, but failed to append audit log: {audit_res['warning']}"
                        )
                else:
                    conn.rollback()

                out_payload: dict[str, Any] = {
                    "ok": True,
                    "action": "repair",
                    "mode": "commit" if do_commit else "dry_run",
                    "committed": do_commit,
                    "audit_log_written": audit_written,
                    "process_ids": batch_ids,
                    "row_count": len(batch_ids),
                    "rows": rows_out,
                    "audit_log": audit_path if do_commit else "",
                }
                if attempt > 1:
                    out_payload["deadlock_retries"] = attempt - 1
                if audit_warning:
                    out_payload["audit_warning"] = audit_warning
                return out_payload
            except AdapterError:
                if not committed and conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                raise
            except Exception as exc:
                if not committed and conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                if not committed and attempt < _SQL_MAX_DEADLOCK_ATTEMPTS and _qms_sql.is_sql_deadlock(exc):
                    should_retry = True
                else:
                    raise AdapterError(
                        "QMS_SQL_ERROR",
                        str(exc),
                        details={"attempts": attempt, "deadlock_retries": attempt - 1},
                    ) from exc
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            if should_retry:
                time.sleep(_SQL_RETRY_DELAYS_SEC[attempt - 1] + random.uniform(0.0, 0.15))
        raise AdapterError("QMS_SQL_ERROR", "Exhausted deadlock retry attempts during batch repair.")

    proc_id = _parse_single_positive_int_id(process_id_val, field_label="process_id")
    if do_commit and not isinstance(expected_before_obj, dict):
        raise AdapterError(
            "INVALID_ARG",
            "Commit repair requires expected_before snapshot for in-transaction TOCTOU verification.",
        )

    for attempt in range(1, _SQL_MAX_DEADLOCK_ATTEMPTS + 1):
        conn = None
        committed = False
        should_retry = False
        try:
            conn = _qms_sql.connect_qms_sql(
                cfg,
                readonly=False,
                timeout=30,
                login_timeout=10,
                app_name="nuvo-qms-process",
                connector=connector,
            )
            cur = conn.cursor()
            cur.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            before_row = _read_process_row_sql(cur, proc_id, with_lock=True)
            if before_row is None:
                raise AdapterError(
                    "PROCESS_RECORD_NOT_FOUND",
                    f"No row found in dbo.[过程失效] for 过程ID={proc_id}.",
                    details={"process_id": proc_id},
                )
            if isinstance(expected_before_obj, dict):
                _verify_snapshot_match(
                    process_id=proc_id,
                    before_row=before_row,
                    expected_snapshot=expected_before_obj,
                )

            set_clauses = []
            params = []
            for idx, (col_name, col_val) in enumerate(update_pairs.items()):
                if col_name not in _SQL_ALLOWED_REPAIR_COLUMNS:
                    raise AdapterError(
                        "COLUMN_NOT_ALLOWED",
                        f"Column {col_name!r} failed repair allowlist verification.",
                    )
                set_clauses.append(f"[{col_name}] = %s")
                params.append(
                    _coerce_process_sql_param(_SQL_ALLOWED_REPAIR_COLUMNS[col_name], col_val, f"@p{idx}")
                )
            params.append(proc_id)
            cur.execute(
                f"UPDATE dbo.[过程失效] SET {', '.join(set_clauses)} WHERE [过程ID] = %s",
                tuple(params),
            )
            affected = int(getattr(cur, "rowcount", -1))
            if affected != 1:
                raise AdapterError(
                    "ROWCOUNT_MISMATCH",
                    f"Expected UPDATE @@ROWCOUNT = 1 for 过程ID={proc_id}, got {affected}.",
                    details={"process_id": proc_id, "rowcount": affected},
                )
            after_row = _read_process_row_sql(cur, proc_id)
            if after_row is None:
                raise AdapterError(
                    "POST_UPDATE_READ_FAILED",
                    f"Row 过程ID={proc_id} disappeared after UPDATE.",
                )

            before_subset = {c: before_row.get(c) for c in update_pairs}
            after_subset = {c: after_row.get(c) for c in update_pairs}
            diff_list = [
                {"column": c, "before": before_row.get(c), "after": after_row.get(c)}
                for c in update_pairs
            ]
            audit_warning = ""
            audit_written = False
            if do_commit:
                conn.commit()
                committed = True
                audit_res = _qms_sql.append_qms_audit_log(
                    audit_path,
                    {
                        "timestamp": datetime.now(UTC).isoformat(),
                        "action": "qms_process_repair",
                        "process_id": proc_id,
                        "operator": operator,
                        "caller": caller_obj,
                        "note": note,
                        "changed_columns": list(update_pairs.keys()),
                        "before": before_subset,
                        "after": after_subset,
                    },
                )
                audit_written = bool(audit_res["written"])
                if not audit_written:
                    audit_warning = (
                        f"Committed to NUVOSQL successfully, but failed to append audit log: {audit_res['warning']}"
                    )
            else:
                conn.rollback()

            out_payload = {
                "ok": True,
                "action": "repair",
                "mode": "commit" if do_commit else "dry_run",
                "committed": do_commit,
                "audit_log_written": audit_written,
                "process_id": proc_id,
                "rowcount": affected,
                "before": before_subset,
                "after": after_subset,
                "before_row": before_row,
                "after_row": after_row,
                "diff": diff_list,
                "audit_log": audit_path if do_commit else "",
            }
            if attempt > 1:
                out_payload["deadlock_retries"] = attempt - 1
            if audit_warning:
                out_payload["audit_warning"] = audit_warning
            return out_payload
        except AdapterError:
            if not committed and conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        except Exception as exc:
            if not committed and conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if not committed and attempt < _SQL_MAX_DEADLOCK_ATTEMPTS and _qms_sql.is_sql_deadlock(exc):
                should_retry = True
            else:
                raise AdapterError(
                    "QMS_SQL_ERROR",
                    str(exc),
                    details={"attempts": attempt, "deadlock_retries": attempt - 1},
                ) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if should_retry:
            time.sleep(_SQL_RETRY_DELAYS_SEC[attempt - 1] + random.uniform(0.0, 0.15))
    raise AdapterError("QMS_SQL_ERROR", "Exhausted deadlock retry attempts during repair.")


def _invoke_python_sql(
    payload: dict[str, Any],
    *,
    connector: Callable[..., Any] | None = None,
    db_config: Any = None,
) -> dict[str, Any]:
    cfg = _resolve_pytds_config(payload, db_config)
    audit_path = _resolve_pytds_audit_path(payload)
    action = str(payload.get("action") or "")
    if action == "lookup":
        return _invoke_sql_lookup_process(cfg, payload, connector=connector)
    if action == "create":
        return _invoke_sql_create_process(cfg, payload, audit_path, connector=connector)
    if action == "repair":
        return _invoke_sql_repair_process(cfg, payload, audit_path, connector=connector)
    raise AdapterError("UNKNOWN_ACTION", f"Unsupported action {action!r}.")


def _invoke_ps(
    payload: dict[str, Any],
    *,
    connector: Callable[..., Any] | None = None,
    db_config: Any = None,
) -> dict[str, Any]:
    req = dict(payload)
    cfg = _qms_db_config_path()
    if cfg and "config" not in req:
        req["config"] = cfg
    audit = _qms_audit_log_path()
    if audit and "audit_log_path" not in req:
        req["audit_log_path"] = audit

    raw_backend = str(os.environ.get("NUVO_QMS_SQL_BACKEND") or "auto").strip().lower() or "auto"
    if raw_backend not in _qms_sql.VALID_BACKENDS:
        raise ValueError(
            f"Invalid NUVO_QMS_SQL_BACKEND={raw_backend!r}; expected one of 'auto', 'python', 'ps1'."
        )
    custom_ps_script = str(os.environ.get("NUVO_QMS_PROCESS_EXEC_SCRIPT") or "").strip()
    if not custom_ps_script or connector is not None or raw_backend == "python":
        backend = _qms_sql.resolve_sql_backend(connector=connector)
        if backend == "python":
            return _invoke_python_sql(req, connector=connector, db_config=db_config)

    script = _ps_exec_script()
    if not script.exists():
        raise AdapterError("QMS_SCRIPT_MISSING", f"qms_process_exec.ps1 not found at {script}")
    rc, out, err = run_powershell_stdin(script, req)
    return parse_framed_ps_json(out, err, rc)


def lookup_process_rows(
    *,
    process_id: int | None = None,
    date_from: str = "",
    date_to: str = "",
    line: str = "",
    model: str = "",
    category: str = "",
    unrepaired_only: bool = False,
    limit: int = 20,
    connector: Callable[..., Any] | None = None,
    db_config: Any = None,
) -> list[dict[str, Any]]:
    date_to_next = ""
    if date_to:
        dt_to = datetime.strptime(date_to, "%Y-%m-%d")
        date_to_next = (dt_to + timedelta(days=1)).strftime("%Y-%m-%d")

    payload: dict[str, Any] = {
        "action": "lookup",
        "process_id": process_id,
        "date_from": date_from,
        "date_to_next": date_to_next,
        "line": line,
        "model": model,
        "category": category,
        "unrepaired_only": unrepaired_only,
        "limit": limit,
    }
    res = (
        _invoke_ps(payload)
        if connector is None and db_config is None
        else _invoke_ps(payload, connector=connector, db_config=db_config)
    )
    rows = res.get("rows")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        raise AdapterError("QMS_PS_PARSE_ERROR", "Lookup response missing rows array.")
    return rows


def lookup_process_rows_batch(
    process_ids: list[int],
    *,
    connector: Callable[..., Any] | None = None,
    db_config: Any = None,
) -> list[dict[str, Any]]:
    """Fetch up to 20 rows by exact 过程IDs in a single SQL roundtrip."""
    payload: dict[str, Any] = {
        "action": "lookup",
        "process_ids": process_ids,
        "limit": max(1, min(MAX_BATCH_ROWS, len(process_ids))),
    }
    res = (
        _invoke_ps(payload)
        if connector is None and db_config is None
        else _invoke_ps(payload, connector=connector, db_config=db_config)
    )
    rows = res.get("rows")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        raise AdapterError("QMS_PS_PARSE_ERROR", "Batch lookup response missing rows array.")
    return rows


def execute_process_create(
    *,
    rows: list[dict[str, Any]],
    operator: str,
    caller: dict[str, Any],
    note: str,
    commit: bool,
    connector: Callable[..., Any] | None = None,
    db_config: Any = None,
) -> dict[str, Any]:
    payload = {
        "action": "create",
        "commit": commit,
        "operator": operator,
        "caller": {
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
        },
        "note": note,
        "rows": rows,
    }
    return (
        _invoke_ps(payload)
        if connector is None and db_config is None
        else _invoke_ps(payload, connector=connector, db_config=db_config)
    )


def execute_process_repair(
    *,
    process_id: int,
    updates: dict[str, Any],
    expected_before: dict[str, Any] | None = None,
    operator: str,
    caller: dict[str, Any],
    note: str,
    commit: bool,
    connector: Callable[..., Any] | None = None,
    db_config: Any = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "repair",
        "commit": commit,
        "process_id": process_id,
        "operator": operator,
        "caller": {
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
        },
        "note": note,
        "updates": updates,
    }
    if expected_before is not None:
        payload["expected_before"] = expected_before
    return (
        _invoke_ps(payload)
        if connector is None and db_config is None
        else _invoke_ps(payload, connector=connector, db_config=db_config)
    )


def execute_process_repair_batch(
    *,
    process_ids: list[int],
    updates: dict[str, Any],
    expected_before_by_id: dict[str, dict[str, Any]],
    operator: str,
    caller: dict[str, Any],
    note: str,
    commit: bool,
    connector: Callable[..., Any] | None = None,
    db_config: Any = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "repair",
        "commit": commit,
        "process_ids": process_ids,
        "operator": operator,
        "caller": {
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
        },
        "note": note,
        "updates": updates,
        "expected_before_by_id": expected_before_by_id,
    }
    return (
        _invoke_ps(payload)
        if connector is None and db_config is None
        else _invoke_ps(payload, connector=connector, db_config=db_config)
    )


def _resolve_action(req: dict[str, Any]) -> str:
    action = str(req.get("action") or "").strip()
    if action:
        return action
    tool = str(req.get("tool") or "").strip()
    if tool.startswith("mcp__qms_process__"):
        tool = tool[len("mcp__qms_process__") :]
    return {
        "qms_process_lookup": "lookup",
        "qms_process_create": "create",
        "qms_process_repair": "repair",
    }.get(tool, "")


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    action = _resolve_action(req)
    raw_args = req.get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    raw_caller = req.get("caller")
    caller: dict[str, Any] = raw_caller if isinstance(raw_caller, dict) else {}

    operator = resolve_qms_operator_name(caller)

    if action == "lookup":
        process_id = (
            _validate_int("process_id", args.get("process_id"), min_val=1)
            if args.get("process_id") is not None and args.get("process_id") != ""
            else None
        )
        date_from = _validate_date_ymd("date_from", args.get("date_from"), required=False)
        date_to = _validate_date_ymd("date_to", args.get("date_to"), required=False)
        if date_from and date_to and date_from > date_to:
            raise AdapterError("INVALID_ARG", f"date_from ({date_from}) cannot be later than date_to ({date_to}).")
        line = _validate_text("line", args.get("line"), required=False, max_len=50)
        model = _validate_text("model", args.get("model"), required=False, max_len=100)
        raw_cat = str(args.get("category") or "").strip()
        category = normalize_category(raw_cat).canonical if raw_cat else ""
        raw_unrep = args.get("unrepaired_only", False)
        if not isinstance(raw_unrep, bool):
            raise AdapterError("INVALID_ARG", "unrepaired_only must be a boolean.")
        limit = _validate_int("limit", args.get("limit"), min_val=1, max_val=50, default=20)

        rows = lookup_process_rows(
            process_id=process_id,
            date_from=date_from,
            date_to=date_to,
            line=line,
            model=model,
            category=category,
            unrepaired_only=raw_unrep,
            limit=limit,
        )
        return {
            "ok": True,
            "action": "lookup",
            "operator": operator,
            "count": len(rows),
            "rows": rows,
        }

    if action == "create":
        raw_commit = args.get("commit", False)
        if not isinstance(raw_commit, bool):
            raise AdapterError("INVALID_ARG", "commit must be a boolean.")
        commit = raw_commit

        normalized_rows = extract_create_rows(args, operator=operator)
        token_payload = {"rows": normalized_rows}

        if not commit:
            seen_keys: dict[tuple[Any, ...], int] = {}
            duplicate_warnings: list[str] = []
            for idx, r in enumerate(normalized_rows, start=1):
                key = (
                    r.get("生产日期"),
                    r.get("班组"),
                    r.get("失效类别"),
                    r.get("产品型号"),
                    r.get("序列号"),
                    r.get("生产数"),
                    r.get("交检缺陷数"),
                    r.get("故障现象"),
                )
                if key in seen_keys:
                    duplicate_warnings.append(
                        f"rows[{idx}] 与 rows[{seen_keys[key]}] 关键字段完全相同（{r.get('产品型号')}/{r.get('失效类别')}/{r.get('序列号') or '无序列号'}），请确认非重复转录。"
                    )
                else:
                    seen_keys[key] = idx
            preview_token, exp_ts = mint_preview_token(
                action="create",
                caller=caller,
                operator=operator,
                payload=token_payload,
            )
            dry_res: dict[str, Any] = {
                "ok": True,
                "action": "create",
                "mode": "dry_run",
                "operator": operator,
                "row_count": len(normalized_rows),
                "rows_preview": normalized_rows,
                "preview_token": preview_token,
                "preview_expires_at": exp_ts,
                "status_hint": f"预演校验通过（共 {len(normalized_rows)} 条，未写库）。请向用户展示完整明细，私聊确认后凭 preview_token + note 执行 commit=true。",
            }
            if duplicate_warnings:
                dry_res["duplicate_warnings"] = duplicate_warnings
            return dry_res

        _shared_require_dm_only(
            caller,
            error_cls=AdapterError,
            message="正式录入过程检验记录仅允许在私聊中进行，群聊或缺失会话类型不可提交。",
        )
        note = _validate_note(args.get("note"))
        verify_and_consume_preview_token(
            str(args.get("preview_token") or ""),
            action="create",
            caller=caller,
            operator=operator,
            payload=token_payload,
        )

        exec_res = execute_process_create(
            rows=normalized_rows,
            operator=operator,
            caller=caller,
            note=note,
            commit=True,
        )
        raw_inserted = exec_res.get("rows")
        inserted_rows: list[Any] = raw_inserted if isinstance(raw_inserted, list) else []
        raw_pids = exec_res.get("process_ids")
        process_ids: list[Any] = raw_pids if isinstance(raw_pids, list) else []
        result: dict[str, Any] = {
            "ok": True,
            "action": "create",
            "mode": "commit",
            "operator": operator,
            "row_count": len(process_ids) or len(normalized_rows),
            "process_ids": process_ids,
            "rows": inserted_rows,
            "audit_log": exec_res.get("audit_log", ""),
            "status_hint": "已正式落库（SERIALIZABLE 事务分配 过程ID 并提交，已写入 process-write-audit.jsonl 审计日志）。",
        }
        if exec_res.get("audit_warning"):
            result["audit_warning"] = str(exec_res["audit_warning"])
        return result

    if action == "repair":
        raw_commit = args.get("commit", False)
        if not isinstance(raw_commit, bool):
            raise AdapterError("INVALID_ARG", "commit must be a boolean.")
        commit = raw_commit

        has_pid = "process_id" in args and args.get("process_id") is not None and args.get("process_id") != ""
        has_pids = "process_ids" in args and args.get("process_ids") is not None
        if has_pid and has_pids:
            raise AdapterError("INVALID_ARG", "Pass either process_id or process_ids, not both.")
        if not has_pid and not has_pids:
            raise AdapterError("INVALID_ARG", "Must specify process_id or process_ids.")

        note = ""
        if commit:
            _shared_require_dm_only(
                caller,
                error_cls=AdapterError,
                message="正式修订过程检验记录仅允许在私聊中进行，群聊或缺失会话类型不可提交。",
            )
            note = _validate_note(args.get("note"))
            # Fast-fail missing/malformed/expired/bad-signature token before DB lookup
            _parse_preview_token_parts(str(args.get("preview_token") or ""))

        if has_pids:
            raw_pids = args.get("process_ids")
            if not isinstance(raw_pids, list) or len(raw_pids) == 0:
                raise AdapterError("INVALID_ARG", "process_ids must be a non-empty array of positive integers.")
            if len(raw_pids) > MAX_BATCH_ROWS:
                raise AdapterError(
                    "BATCH_LIMIT_EXCEEDED",
                    f"Batch repair supports at most {MAX_BATCH_ROWS} rows per transaction, got {len(raw_pids)}.",
                    details={"max_rows": MAX_BATCH_ROWS, "requested_rows": len(raw_pids)},
                )
            process_ids: list[int] = []
            seen_pids: set[int] = set()
            for idx, item in enumerate(raw_pids, start=1):
                pid = _validate_int(f"process_ids[{idx}]", item, min_val=1)
                if pid not in seen_pids:
                    seen_pids.add(pid)
                    process_ids.append(pid)

            for repair_only_key in (
                "repair_result",
                "repairer",
                "material_model",
                "recheck_date",
                "recheck_result",
                "recheck_inspector",
                "causes",
            ):
                if repair_only_key in args and args.get(repair_only_key) is not None:
                    raise AdapterError(
                        "INVALID_ARG",
                        "Batch process_ids mode only supports metadata updates (segment and optional remark); "
                        f"cannot combine with {repair_only_key!r}.",
                    )
            if not ("segment" in args and args.get("segment") is not None):
                raise AdapterError(
                    "INVALID_ARG",
                    "Batch process_ids mode requires segment.",
                )

            rows_preview: list[dict[str, Any]] = []
            before_snapshots: dict[str, dict[str, Any]] = {}
            common_updates: dict[str, Any] = {}
            fetched_rows = lookup_process_rows_batch(process_ids)
            rows_by_pid = {
                _safe_int(r.get("过程ID")): r for r in fetched_rows if _safe_int(r.get("过程ID")) > 0
            }
            for pid in process_ids:
                target_row = rows_by_pid.get(pid)
                if target_row is None:
                    raise AdapterError(
                        "PROCESS_RECORD_NOT_FOUND",
                        f"No record found in NUVOSQL.dbo.[过程失效] for 过程ID={pid}.",
                        details={"process_id": pid},
                    )
                row_updates, row_snap, _, _, _, _, _ = build_repair_plan(target_row, args)
                if not common_updates:
                    common_updates = row_updates
                before_snapshots[str(pid)] = row_snap
                row_diff = [
                    {
                        "column": col,
                        "before": (
                            (target_row.get(col) or "")
                            if col == "段落"
                            else (row_snap.get(col) if col in row_snap else target_row.get(col))
                        ),
                        "after": val,
                    }
                    for col, val in row_updates.items()
                ]
                rows_preview.append(
                    {
                        "process_id": pid,
                        "line": target_row.get("班组"),
                        "model": target_row.get("产品型号"),
                        "before_segment": target_row.get("段落") or "",
                        "after_segment": row_updates.get("段落", target_row.get("段落") or ""),
                        "diff": row_diff,
                    }
                )

            batch_token_payload = {
                "process_ids": process_ids,
                "updates": common_updates,
                "before_snapshots": before_snapshots,
            }
            if not commit:
                preview_token, exp_ts = mint_preview_token(
                    action="repair",
                    caller=caller,
                    operator=operator,
                    payload=batch_token_payload,
                )
                return {
                    "ok": True,
                    "action": "repair",
                    "mode": "dry_run",
                    "operator": operator,
                    "process_ids": process_ids,
                    "row_count": len(process_ids),
                    "updates": common_updates,
                    "rows_preview": rows_preview,
                    "preview_token": preview_token,
                    "preview_expires_at": exp_ts,
                    "status_hint": (
                        f"批量预演通过（共 {len(process_ids)} 条，未写库，未改动 修理记录，"
                        "before_snapshots 已绑定至 preview_token）。请向用户展示变更明细，私聊确认后凭 preview_token + note 提交。"
                    ),
                }

            verify_and_consume_preview_token(
                str(args.get("preview_token") or ""),
                action="repair",
                caller=caller,
                operator=operator,
                payload=batch_token_payload,
            )
            exec_res = execute_process_repair_batch(
                process_ids=process_ids,
                updates=common_updates,
                expected_before_by_id=before_snapshots,
                operator=operator,
                caller=caller,
                note=note,
                commit=True,
            )
            batch_result: dict[str, Any] = {
                "ok": True,
                "action": "repair",
                "mode": "commit",
                "operator": operator,
                "process_ids": process_ids,
                "row_count": len(process_ids),
                "updates": common_updates,
                "rows": exec_res.get("rows", rows_preview),
                "audit_log": exec_res.get("audit_log", ""),
                "status_hint": (
                    f"已批量落库（SERIALIZABLE 单事务更新 {len(process_ids)} 条，未改动 修理记录，"
                    "已写入 process-write-audit.jsonl 审计日志）。"
                ),
            }
            if exec_res.get("audit_warning"):
                batch_result["audit_warning"] = str(exec_res["audit_warning"])
            return batch_result

        process_id = _validate_int("process_id", args.get("process_id"), min_val=1)
        found = lookup_process_rows(process_id=process_id, limit=2)
        target_row = next((r for r in found if _safe_int(r.get("过程ID")) == process_id), None)
        if target_row is None:
            raise AdapterError(
                "PROCESS_RECORD_NOT_FOUND",
                f"No record found in NUVOSQL.dbo.[过程失效] for 过程ID={process_id}.",
                details={"process_id": process_id},
            )

        (
            updates,
            before_snapshot,
            primary_sum,
            unallocated_defects,
            effective_primary,
            already_repaired,
            warnings,
        ) = build_repair_plan(target_row, args)
        marks_repaired = "修理记录" in updates
        token_payload = {
            "process_id": process_id,
            "updates": updates,
            "before_snapshot": before_snapshot,
        }
        diff = [
            {
                "column": col,
                "before": before_snapshot.get(col) if col in before_snapshot else target_row.get(col),
                "after": val,
            }
            for col, val in updates.items()
        ]

        if not commit:
            preview_token, exp_ts = mint_preview_token(
                action="repair",
                caller=caller,
                operator=operator,
                payload=token_payload,
            )
            dry_repair: dict[str, Any] = {
                "ok": True,
                "action": "repair",
                "mode": "dry_run",
                "operator": operator,
                "process_id": process_id,
                "line": target_row.get("班组"),
                "model": target_row.get("产品型号"),
                "produced_qty": _safe_int(target_row.get("生产数"), 0),
                "defect_qty": _safe_int(target_row.get("交检缺陷数"), 0),
                "already_repaired": already_repaired,
                "effective_primary": effective_primary,
                "primary_cause_sum": primary_sum,
                "unallocated_defects": unallocated_defects,
                "before_snapshot": before_snapshot,
                "updates": updates,
                "diff": diff,
                "preview_token": preview_token,
                "preview_expires_at": exp_ts,
                "status_hint": (
                    "预演通过（未写库，before_snapshot 已绑定至 preview_token）。请向用户展示变更明细，私聊确认后凭 preview_token + note 提交。"
                    if marks_repaired
                    else "预演通过（未写库，未改动 修理记录，before_snapshot 已绑定至 preview_token）。请向用户展示变更明细，私聊确认后凭 preview_token + note 提交。"
                ),
            }
            if warnings:
                dry_repair["warnings"] = warnings
            return dry_repair

        verify_and_consume_preview_token(
            str(args.get("preview_token") or ""),
            action="repair",
            caller=caller,
            operator=operator,
            payload=token_payload,
        )

        exec_res = execute_process_repair(
            process_id=process_id,
            updates=updates,
            expected_before=before_snapshot,
            operator=operator,
            caller=caller,
            note=note,
            commit=True,
        )
        result = {
            "ok": True,
            "action": "repair",
            "mode": "commit",
            "operator": operator,
            "process_id": process_id,
            "line": target_row.get("班组"),
            "model": target_row.get("产品型号"),
            "primary_cause_sum": primary_sum,
            "unallocated_defects": unallocated_defects,
            "before": exec_res.get("before", {}),
            "after": exec_res.get("after", {}),
            "diff": exec_res.get("diff", diff),
            "audit_log": exec_res.get("audit_log", ""),
            "status_hint": (
                "已正式落库（SERIALIZABLE 事务更新完成，修理记录=1，已写入 process-write-audit.jsonl 审计日志）。"
                if marks_repaired
                else "已正式落库（SERIALIZABLE 事务更新完成，未改动 修理记录，已写入 process-write-audit.jsonl 审计日志）。"
            ),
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
