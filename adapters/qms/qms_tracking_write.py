#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter for QMS raw material tracking form writeback & DingTalk OA parser.

Target table: `NUVOSQL.dbo.试用跟踪记录` (61 columns; PK `ID int`, form number `跟踪单号 nvarchar(50)`).

Protocol:
  - `--describe`: print JSON `{"tools": [...]}` for ToolGatewayServer auto-discovery.
  - stdin -> stdout: read one JSON request injected by Pulsar ToolGatewayServer
    (`tool`, `action`, `service`, `arguments`, `caller`) and print one JSON result.

Security & safety invariants:
  1. Caller identity (`caller.account` / `caller.accounts["qms"]`) comes strictly from the
     verified PULSAR_CAP_TOKEN minted by Pulsar; arguments can never override it.
  2. `跟踪单号` is NOT unique in live DB (e.g. NG20260904 has 3 rows ID=1315, 1316, 1317).
     `qms_tracking_lookup` returns all matching rows; `qms_tracking_write` MUST require
     `record_id` (`ID`) whenever `tracking_no` matches >1 row, and SQL updates strictly with
     `WHERE ID = @id AND 跟踪单号 = @trackingNo` + `@@ROWCOUNT = 1` check.
  3. Two write modes:
     - `oa_sync`: requires `oa_instance_id` and section `signer_name` matching the configured
       signer role map (except open sections such as `outsource_track` / `applicant_opinion`).
     - `self_sign`: zero impersonation — caller can ONLY sign sections where their OWN bound
       QMS real name is authorized for that section.
  4. Overwrite protection: refuses to overwrite any non-empty target column (`COLUMN_ALREADY_FILLED`)
     unless `allow_overwrite=true`.
  5. Two-phase write closure: `commit=false` (dry-run, executed via SQL transaction + ROLLBACK)
     mints a short-lived HMAC `preview_token` (`ptrk.<exp>.<digest>.<sig>`) bound to caller +
     exact payload; `commit=true` requires that single-use token plus a confirmation `note`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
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

DEFAULT_OA_SYNC_OPERATORS: frozenset[str] = frozenset({"庄海燕", "蔡谓明", "沈曙光", "马凌良", "杨洪"})

PREVIEW_TTL_SEC = 300
PREVIEW_PREFIX = "ptrk"
_SENTINEL_PREFIX = "NUVO_QMS_JSON~"
_SENTINEL_SUFFIX = "~END"

_SAFE_TRACKING_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,49}$")
_SAFE_OA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{2,127}$")
_FORBIDDEN_NOTE_CHARS = frozenset({"'", '"', "`", "$", "\\"})
_FORBIDDEN_NAME_CHARS = frozenset({"'", '"', "`", "$", "\\", ";"})


@dataclass(frozen=True)
class SectionSpec:
    key: str
    label: str
    default_signers: tuple[str, ...]
    columns: tuple[str, ...]
    required_for_oa: bool = True
    primary_opinion_col: str = ""
    signer_col: str = ""
    date_col: str = ""


SECTION_SPECS: dict[str, SectionSpec] = {
    "warehouse_issue": SectionSpec(
        key="warehouse_issue",
        label="仓库发料",
        default_signers=("何建军", "赵利燕", "吴丽英"),
        columns=("料单流水号", "实发数", "发料员", "仓库", "仓库日期"),
        required_for_oa=True,
        signer_col="发料员",
        date_col="仓库日期",
    ),
    "workshop_track": SectionSpec(
        key="workshop_track",
        label="车间跟踪",
        default_signers=("韩建波", "蒋宇安", "洪辉"),
        columns=("跟踪日期", "跟踪数量", "不良数", "产品序号", "车间负责人", "制造部", "制造日期"),
        required_for_oa=True,
        signer_col="车间负责人",
        date_col="制造日期",
    ),
    "outsource_track": SectionSpec(
        key="outsource_track",
        label="外包跟踪",
        default_signers=(),
        columns=("外包跟踪数量", "外包不良数", "外包流水号", "外包跟踪结果", "外包单位", "外包日期"),
        required_for_oa=False,
        date_col="外包日期",
    ),
    "qa_verify": SectionSpec(
        key="qa_verify",
        label="质量部门QA成品验证",
        default_signers=("庄海燕", "王建"),
        columns=("质管部意见", "使用订单号", "整机型号", "试用结果", "质管部", "质管日期"),
        required_for_oa=True,
        primary_opinion_col="质管部意见",
        signer_col="质管部",
        date_col="质管日期",
    ),
    "quality_dept_opinion": SectionSpec(
        key="quality_dept_opinion",
        label="质量部意见",
        default_signers=("蔡谓明",),
        columns=("部品审核", "部品部", "部品日期", "下批试用性质"),
        required_for_oa=True,
        primary_opinion_col="部品审核",
        signer_col="部品部",
        date_col="部品日期",
    ),
    "track_result_review": SectionSpec(
        key="track_result_review",
        label="跟踪结果审核",
        default_signers=("沈曙光",),
        columns=("部品审核", "部品部", "部品日期"),
        required_for_oa=True,
        primary_opinion_col="部品审核",
        signer_col="部品部",
        date_col="部品日期",
    ),
    "vp_approval": SectionSpec(
        key="vp_approval",
        label="批准意见（技术质量副总）",
        default_signers=("杨洪", "马凌良"),
        columns=("副总审批",),
        required_for_oa=True,
        primary_opinion_col="副总审批",
    ),
    "applicant_opinion": SectionSpec(
        key="applicant_opinion",
        label="申请部门意见",
        default_signers=(),
        columns=("申请部门意见",),
        required_for_oa=False,
        primary_opinion_col="申请部门意见",
    ),
}

SMALLINT_COLUMNS = frozenset({"不良数", "外包不良数"})
DATETIME_COLUMNS = frozenset({"跟踪日期"})
ALL_BOTTOM_HALF_COLUMNS: tuple[str, ...] = tuple(
    dict.fromkeys(col for spec in SECTION_SPECS.values() for col in spec.columns)
)

_APPROVED_OP_TYPES = frozenset(
    {
        "EXECUTE_TASK_NORMAL",
        "EXECUTE_TASK_AGENT",
        "AGREE",
        "APPROVE",
        "APPROVED",
        "PASS",
        "同意",
        "通过",
    }
)
_COMMENT_OP_TYPES = frozenset({"ADD_REMARK", "COMMENT", "REMARK", "评论", "备注"})
_REJECTED_OP_TYPES = frozenset(
    {
        "REFUSE",
        "REJECT",
        "REJECTED",
        "TERMINATE",
        "CANCEL",
        "DENY",
        "拒绝",
        "驳回",
        "退回",
        "终止",
        "撤销",
    }
)
_INITIATE_OP_TYPES = frozenset({"START_PROCESS_INSTANCE", "INITIATE", "SUBMIT", "发起", "提交"})
_IGNORED_OP_TYPES = frozenset({"NONE", "REDIRECT_TASK", "CC", "TRANSFER", "转交", "抄送", "知会"})


class AdapterError(Exception):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def describe_tools() -> dict[str, Any]:
    section_enum = list(SECTION_SPECS.keys())
    return {
        "tools": [
            {
                "name": "qms_tracking_lookup",
                "action": "lookup",
                "lock": "qms_read",
                "description": (
                    "Query all rows in NUVOSQL.dbo.试用跟踪记录 matching a tracking_no (跟踪单号). "
                    "Returns ID, 物料编码, 型号规格, and all bottom-half fields. Note that 跟踪单号 "
                    "is NOT unique; always inspect all returned rows and lock record_id before writing."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "tracking_no": {
                            "type": "string",
                            "description": "Tracking form number (跟踪单号), e.g. 'NG20260904'.",
                        },
                        "record_id": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Optional specific primary key ID to filter.",
                        },
                    },
                    "required": ["tracking_no"],
                },
            },
            {
                "name": "qms_tracking_parse_oa",
                "action": "parse_oa",
                "lock": "qms_read",
                "description": (
                    "Pure parser that maps DingTalk OA approval operation_records and optional "
                    "form_values to the 7 QMS bottom-half sections using the configured signer map. "
                    "Flags unrecognized signers, missing required sections, and rejected tasks. Never writes to DB."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "oa_instance_id": {
                            "type": "string",
                            "description": "DingTalk OA process instance ID.",
                        },
                        "tracking_no": {
                            "type": "string",
                            "description": "Optional tracking_no (跟踪单号); also extracted from form_values if present.",
                        },
                        "operation_records": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "user_name": {"type": "string"},
                                    "user_id": {"type": "string"},
                                    "operation_type": {"type": "string"},
                                    "remark": {"type": "string"},
                                    "date": {"type": "string"},
                                },
                                "required": ["user_name", "operation_type"],
                            },
                        },
                        "form_values": {
                            "type": "object",
                            "description": "Optional DingTalk OA form fields (e.g. 料单流水号, 实发数, 跟踪数量, 不良数, 使用订单号).",
                        },
                    },
                    "required": ["oa_instance_id", "operation_records"],
                },
            },
            {
                "name": "qms_tracking_write",
                "action": "write",
                "lock": "qms_tracking_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "Safely write bottom-half fields to NUVOSQL.dbo.试用跟踪记录 with strict multi-row "
                    "ID disambiguation, signer authorization (oa_sync or self_sign), overwrite protection, "
                    "Serializable SQL transaction, and two-phase HMAC preview_token confirmation."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "tracking_no": {
                            "type": "string",
                            "description": "Tracking form number (跟踪单号), e.g. 'NG20260904'.",
                        },
                        "record_id": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Primary key ID. REQUIRED whenever tracking_no matches >1 row.",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["oa_sync", "self_sign"],
                            "description": "oa_sync = write validated DingTalk OA approvals; self_sign = caller signs own authorized section(s) only.",
                        },
                        "oa_instance_id": {
                            "type": "string",
                            "description": "Required when mode='oa_sync'. DingTalk OA approval instance ID.",
                        },
                        "sections": {
                            "type": "array",
                            "minItems": 1,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "section": {"type": "string", "enum": section_enum},
                                    "signer_name": {"type": "string"},
                                    "fields": {"type": "object"},
                                },
                                "required": ["section", "fields"],
                            },
                        },
                        "allow_overwrite": {
                            "type": "boolean",
                            "default": False,
                            "description": "False (default) refuses overwriting non-empty DB columns.",
                        },
                        "commit": {
                            "type": "boolean",
                            "default": False,
                            "description": "False = SQL dry-run (ROLLBACK) returning preview_token; True = commit with audit log.",
                        },
                        "preview_token": {
                            "type": "string",
                            "description": "Required when commit=true; exact token returned by dry-run.",
                        },
                        "note": {
                            "type": "string",
                            "description": "Required when commit=true; explicit confirmation note (4-200 chars).",
                        },
                    },
                    "required": ["tracking_no", "mode", "sections"],
                },
            },
        ]
    }


def get_section_signers() -> dict[str, tuple[str, ...]]:
    """Return section -> allowed signer real names, applying optional NUVO_QMS_TRACKING_SIGNERS override."""
    signers: dict[str, tuple[str, ...]] = {
        key: spec.default_signers for key, spec in SECTION_SPECS.items()
    }
    raw_override = str(os.environ.get("NUVO_QMS_TRACKING_SIGNERS") or "").strip()
    if not raw_override:
        return signers
    try:
        parsed = json.loads(raw_override)
    except json.JSONDecodeError as exc:
        raise AdapterError(
            "INVALID_SIGNER_CONFIG",
            f"NUVO_QMS_TRACKING_SIGNERS is not valid JSON: {exc}",
        ) from exc
    if not isinstance(parsed, dict):
        raise AdapterError(
            "INVALID_SIGNER_CONFIG",
            "NUVO_QMS_TRACKING_SIGNERS must be a JSON object mapping section keys to lists of signer names.",
        )
    for sec_key, raw_list in parsed.items():
        if sec_key not in SECTION_SPECS:
            raise AdapterError(
                "INVALID_SIGNER_CONFIG",
                f"Unknown section {sec_key!r} in NUVO_QMS_TRACKING_SIGNERS.",
            )
        if not isinstance(raw_list, list) or not all(isinstance(x, str) and x.strip() for x in raw_list):
            raise AdapterError(
                "INVALID_SIGNER_CONFIG",
                f"Signers for section {sec_key!r} must be a list of non-empty strings.",
            )
        signers[sec_key] = tuple(dict.fromkeys(x.strip() for x in raw_list))
    return signers


def _oa_sync_operators() -> set[str]:
    raw = str(os.environ.get("NUVO_QMS_OA_SYNC_OPERATORS") or "").strip()
    if not raw:
        return set(DEFAULT_OA_SYNC_OPERATORS)
    return {part.strip() for part in raw.split(",") if part.strip()}


def resolve_qms_account(caller: dict[str, Any]) -> str:
    """Resolve the caller's bound QMS real name strictly from gateway-verified claims."""
    _, name = _shared_resolve_qms_operator(caller, short_name_map=DEFAULT_QMS_SHORT_NAME_MAP)

    if not name:
        raise AdapterError(
            "UNBOUND_QMS_ACCOUNT",
            f"Current user ({caller.get('principal') or 'unknown'}) has no QMS account bound.",
            details={"principal": caller.get("principal")},
        )
    if len(name) > 40 or name.startswith("-") or any(ord(c) < 32 or ord(c) == 127 or c in _FORBIDDEN_NAME_CHARS for c in name):
        raise AdapterError("INVALID_QMS_ACCOUNT", f"Invalid bound QMS account name {name!r}")
    return name


def _validate_tracking_no(raw: Any) -> str:
    val = str(raw or "").strip()
    if not val or ".." in val or not _SAFE_TRACKING_NO_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid tracking_no: {raw!r}")
    return val


def _validate_record_id(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise AdapterError("INVALID_ARG", "record_id must be a positive integer")
    try:
        rec_id = int(raw)
    except (TypeError, ValueError) as exc:
        raise AdapterError("INVALID_ARG", f"Invalid record_id: {raw!r}") from exc
    if isinstance(raw, float) and not raw.is_integer():
        raise AdapterError("INVALID_ARG", f"record_id must be an integer, got {raw!r}")
    if rec_id <= 0:
        raise AdapterError("INVALID_ARG", f"record_id must be > 0, got {rec_id}")
    return rec_id


def _validate_oa_instance_id(raw: Any, *, required: bool) -> str:
    val = str(raw or "").strip()
    if not val:
        if required:
            raise AdapterError("OA_INSTANCE_ID_REQUIRED", "oa_instance_id is required when mode='oa_sync'.")
        return ""
    if ".." in val or not _SAFE_OA_ID_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid oa_instance_id: {raw!r}")
    return val


def _validate_note(raw: Any) -> str:
    val = str(raw or "").strip()
    if len(val) < 4 or len(val) > 200 or val.startswith("-"):
        raise AdapterError(
            "CONFIRM_NOTE_REQUIRED",
            "Formal commit requires a clear confirmation note (4-200 chars).",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_NOTE_CHARS for ch in val):
        raise AdapterError("INVALID_ARG", "Confirmation note contains forbidden control or quote characters.")
    return val


def _validate_signer_name(raw: Any) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if len(val) > 40 or val.startswith("-") or any(ord(c) < 32 or ord(c) == 127 or c in _FORBIDDEN_NAME_CHARS for c in val):
        raise AdapterError("INVALID_ARG", f"Invalid signer_name: {raw!r}")
    return val


def _normalize_date_dotted(raw: Any) -> str:
    """Normalize ISO / slash / dot date strings into QMS sign-off style (e.g. '2026.11.13' or '12.11')."""
    text = str(raw or "").strip()
    if not text:
        return ""
    m_ymd = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T\s].*)?$", text)
    if m_ymd:
        y, mo, d = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
        return f"{y:04d}.{mo:02d}.{d:02d}"
    m_md = re.match(r"^(\d{1,2})[-/.](\d{1,2})$", text)
    if m_md:
        mo, d = int(m_md.group(1)), int(m_md.group(2))
        return f"{mo:02d}.{d:02d}"
    return text


def _validate_datetime_value(col: str, raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        raise AdapterError("INVALID_ARG", f"Column {col!r} requires a valid date/datetime string.")
    normalized = text.replace(".", "-").replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(normalized, fmt)
            return dt.strftime("%Y-%m-%d %H:%M:%S") if " " in fmt else dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise AdapterError(
        "INVALID_ARG",
        f"Invalid datetime value for {col!r}: {raw!r} (expected YYYY-MM-DD or YYYY-MM-DD HH:MM:SS).",
    )


def _validate_smallint_value(col: str, raw: Any) -> int:
    if isinstance(raw, bool) or raw is None or isinstance(raw, (dict, list)):
        raise AdapterError("INVALID_ARG", f"Column {col!r} must be a non-negative smallint integer (0..32767).")
    if isinstance(raw, float):
        if not raw.is_integer():
            raise AdapterError("INVALID_ARG", f"Column {col!r} must be an integer, got {raw!r}")
        val = int(raw)
    else:
        s = str(raw).strip()
        if not re.match(r"^\d+$", s):
            raise AdapterError("INVALID_ARG", f"Column {col!r} must be a non-negative integer, got {raw!r}")
        val = int(s)
    if val < 0 or val > 32767:
        raise AdapterError("INVALID_ARG", f"Column {col!r} out of smallint range (0..32767): {val}")
    return val


def _validate_text_value(col: str, raw: Any, *, max_len: int = 400) -> str:
    if raw is None or isinstance(raw, (bool, dict, list)):
        raise AdapterError("INVALID_ARG", f"Column {col!r} must be a non-empty text/number value.")
    val = str(raw).strip()
    if not val:
        raise AdapterError("INVALID_ARG", f"Column {col!r} cannot be empty.")
    if len(val) > max_len:
        raise AdapterError("INVALID_ARG", f"Column {col!r} exceeds maximum length {max_len}.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise AdapterError("INVALID_ARG", f"Column {col!r} contains forbidden control characters.")
    return val


def validate_column_value(col: str, raw: Any) -> Any:
    if col in SMALLINT_COLUMNS:
        return _validate_smallint_value(col, raw)
    if col in DATETIME_COLUMNS:
        return _validate_datetime_value(col, raw)
    return _validate_text_value(col, raw)


def format_signoff_text(remark: str, signer_name: str, date_str: str = "") -> str:
    """Format QMS sign-off text following NG20260904 convention: '<remark> <signer> <YYYY.MM.DD>'."""
    clean_remark = re.sub(r"\s+", " ", str(remark or "").strip())
    clean_signer = str(signer_name or "").strip()
    clean_date = _normalize_date_dotted(date_str)

    parts: list[str] = []
    if clean_remark:
        parts.append(clean_remark)
    if clean_signer and clean_signer not in clean_remark:
        parts.append(clean_signer)
    if clean_date and clean_date not in clean_remark:
        parts.append(clean_date)
    return " ".join(parts).strip()


def _classify_operation_type(raw_op: Any) -> str:
    text = str(raw_op or "").strip()
    upper = text.upper()
    if upper in _REJECTED_OP_TYPES or text in _REJECTED_OP_TYPES:
        return "rejected"
    if upper in _APPROVED_OP_TYPES or text in _APPROVED_OP_TYPES:
        return "approved"
    if upper in _COMMENT_OP_TYPES or text in _COMMENT_OP_TYPES:
        return "comment"
    if upper in _INITIATE_OP_TYPES or text in _INITIATE_OP_TYPES:
        return "initiate"
    if upper in _IGNORED_OP_TYPES or text in _IGNORED_OP_TYPES:
        return "ignored"
    return "unknown"


def _extract_form_field(form_values: dict[str, Any], *aliases: str) -> Any:
    for key in aliases:
        if key in form_values and form_values[key] is not None and str(form_values[key]).strip() != "":
            return form_values[key]
    return None


def parse_oa_records(
    *,
    oa_instance_id: str,
    operation_records: list[dict[str, Any]],
    form_values: dict[str, Any] | None = None,
    tracking_no: str = "",
) -> dict[str, Any]:
    """Pure parser mapping DingTalk OA operation_records + form_values to QMS bottom-half sections.

    Never writes to DB. Flags unrecognized signers, missing required sections, and rejected tasks.
    """
    oa_id = _validate_oa_instance_id(oa_instance_id, required=True)
    if not isinstance(operation_records, list):
        raise AdapterError("INVALID_ARG", "operation_records must be a list of objects")
    forms = form_values if isinstance(form_values, dict) else {}

    resolved_tracking_no = str(tracking_no or "").strip()
    if not resolved_tracking_no:
        candidate = _extract_form_field(forms, "跟踪单号", "tracking_no", "单号")
        if candidate is not None:
            resolved_tracking_no = str(candidate).strip()

    signers_map = get_section_signers()
    signer_to_sections: dict[str, list[str]] = {}
    for sec_key, names in signers_map.items():
        for name in names:
            signer_to_sections.setdefault(name, []).append(sec_key)

    matched_sections: dict[str, dict[str, Any]] = {}
    unrecognized_signers: list[dict[str, Any]] = []
    rejected_records: list[dict[str, Any]] = []
    ignored_records: list[dict[str, Any]] = []
    warnings: list[str] = []

    for idx, rec in enumerate(operation_records, start=1):
        if not isinstance(rec, dict):
            raise AdapterError("INVALID_ARG", f"operation_records[{idx}] must be an object")
        user_name = str(rec.get("user_name") or rec.get("userName") or "").strip()
        user_id = str(rec.get("user_id") or rec.get("userId") or "").strip()
        raw_op = str(rec.get("operation_type") or rec.get("operationType") or "").strip()
        raw_result = str(rec.get("operation_result") or rec.get("operationResult") or "").strip()
        effective_op = raw_result if (raw_op.upper() in ("EXECUTE_TASK_NORMAL", "EXECUTE_TASK_AGENT") and raw_result) else raw_op
        remark = str(rec.get("remark") or "").strip()
        raw_date = str(rec.get("date") or rec.get("createTime") or "").strip()
        date_dotted = _normalize_date_dotted(raw_date)
        kind = _classify_operation_type(effective_op)

        if kind == "rejected":
            rejected_records.append(
                {
                    "index": idx,
                    "user_name": user_name,
                    "user_id": user_id,
                    "operation_type": raw_op,
                    "remark": remark,
                    "date": raw_date,
                    "matched_sections": signer_to_sections.get(user_name, []),
                }
            )
            continue

        if kind == "initiate":
            if remark:
                matched_sections["applicant_opinion"] = {
                    "section": "applicant_opinion",
                    "section_label": SECTION_SPECS["applicant_opinion"].label,
                    "signer_name": user_name,
                    "user_id": user_id,
                    "operation_type": raw_op,
                    "remark": remark,
                    "date": date_dotted,
                    "signoff_text": format_signoff_text(remark, user_name, date_dotted),
                    "fields": {"申请部门意见": format_signoff_text(remark, user_name, date_dotted)},
                }
            else:
                ignored_records.append(
                    {"index": idx, "user_name": user_name, "operation_type": raw_op, "reason": "initiator_without_remark"}
                )
            continue

        if kind == "ignored":
            ignored_records.append(
                {"index": idx, "user_name": user_name, "operation_type": raw_op, "reason": "non_approval_event"}
            )
            continue

        if kind not in ("approved", "comment"):
            unrecognized_signers.append(
                {
                    "index": idx,
                    "user_name": user_name,
                    "user_id": user_id,
                    "operation_type": raw_op,
                    "remark": remark,
                    "date": raw_date,
                    "reason": f"Unsupported operation_type {raw_op!r}",
                }
            )
            continue

        candidate_sections = signer_to_sections.get(user_name, [])
        if not candidate_sections:
            unrecognized_signers.append(
                {
                    "index": idx,
                    "user_name": user_name,
                    "user_id": user_id,
                    "operation_type": raw_op,
                    "remark": remark,
                    "date": raw_date,
                    "reason": "Signer not found in configured QMS bottom-half signer role map",
                }
            )
            continue

        sec_key = candidate_sections[0]
        if len(candidate_sections) > 1:
            warnings.append(
                f"签核人 {user_name} 同时配置在多个环节 {candidate_sections}，默认映射到 {sec_key}，请人工复核。"
            )

        spec = SECTION_SPECS[sec_key]
        eff_remark = remark or ("同意" if kind == "approved" else "")
        signoff_text = format_signoff_text(eff_remark, user_name, date_dotted) if eff_remark else ""
        fields: dict[str, Any] = {}

        if spec.primary_opinion_col and signoff_text:
            fields[spec.primary_opinion_col] = signoff_text
        if spec.signer_col and user_name:
            fields[spec.signer_col] = user_name
        if spec.date_col and date_dotted:
            fields[spec.date_col] = date_dotted

        # Enrich from optional form_values for allowed columns of this section
        for col in spec.columns:
            if col in fields:
                continue
            val = _extract_form_field(forms, col)
            if val is not None:
                try:
                    fields[col] = validate_column_value(col, val)
                except AdapterError as exc:
                    warnings.append(f"OA 表单字段 {col} 校验失败已跳过：{exc.message}")

        # Skip empty follow-up remarks that carry neither opinion nor form data,
        # and never let a plain comment overwrite an earlier formal approval.
        prev_entry = matched_sections.get(sec_key)
        if kind == "comment" and not remark and not any(k not in (spec.signer_col, spec.date_col) for k in fields):
            continue
        if prev_entry and prev_entry.get("operation_kind") == "approved" and kind == "comment":
            continue

        matched_sections[sec_key] = {
            "section": sec_key,
            "section_label": spec.label,
            "signer_name": user_name,
            "user_id": user_id,
            "operation_type": raw_op,
            "operation_kind": kind,
            "remark": remark,
            "date": date_dotted,
            "signoff_text": signoff_text,
            "fields": fields,
        }

    # Check optional outsource_track fields from form_values
    outsource_fields: dict[str, Any] = {}
    for col in SECTION_SPECS["outsource_track"].columns:
        val = _extract_form_field(forms, col)
        if val is not None:
            try:
                outsource_fields[col] = validate_column_value(col, val)
            except AdapterError as exc:
                warnings.append(f"OA 外包字段 {col} 校验失败已跳过：{exc.message}")
    if outsource_fields and "outsource_track" not in matched_sections:
        matched_sections["outsource_track"] = {
            "section": "outsource_track",
            "section_label": SECTION_SPECS["outsource_track"].label,
            "signer_name": "",
            "user_id": "",
            "operation_type": "FORM_VALUE",
            "operation_kind": "form",
            "remark": "",
            "date": str(outsource_fields.get("外包日期") or ""),
            "signoff_text": "",
            "fields": outsource_fields,
        }

    # Check applicant_opinion from form_values if not already captured
    if "applicant_opinion" not in matched_sections:
        app_op = _extract_form_field(forms, "申请部门意见")
        if app_op is not None:
            matched_sections["applicant_opinion"] = {
                "section": "applicant_opinion",
                "section_label": SECTION_SPECS["applicant_opinion"].label,
                "signer_name": "",
                "user_id": "",
                "operation_type": "FORM_VALUE",
                "operation_kind": "form",
                "remark": str(app_op).strip(),
                "date": "",
                "signoff_text": str(app_op).strip(),
                "fields": {"申请部门意见": str(app_op).strip()},
            }

    required_keys = [k for k, spec in SECTION_SPECS.items() if spec.required_for_oa]
    missing_required = [k for k in required_keys if k not in matched_sections]

    if "quality_dept_opinion" in matched_sections and "track_result_review" in matched_sections:
        warnings.append(
            "quality_dept_opinion（蔡谓明）与 track_result_review（沈曙光）均对应列 [部品审核/部品部/部品日期]，"
            "回写前请确认是否合并文本或仅回写其一，避免同次写入列冲突。"
        )

    has_rejection = len(rejected_records) > 0
    if has_rejection:
        warnings.append(
            f"检测到 {len(rejected_records)} 条驳回/终止记录，禁止直接自动回写 QMS，请先核实 OA 审批状态。"
        )
    if unrecognized_signers:
        warnings.append(
            f"检测到 {len(unrecognized_signers)} 条未在签核人白名单中的记录，已隔离在 unrecognized_signers 中。"
        )

    suggested_updates: list[dict[str, Any]] = []
    if not has_rejection:
        for sec_key in SECTION_SPECS:
            entry = matched_sections.get(sec_key)
            if entry and entry.get("fields"):
                suggested_updates.append(
                    {
                        "section": sec_key,
                        "signer_name": entry["signer_name"],
                        "fields": entry["fields"],
                    }
                )

    return {
        "ok": True,
        "action": "parse_oa",
        "oa_instance_id": oa_id,
        "tracking_no": resolved_tracking_no,
        "has_rejection": has_rejection,
        "ready_for_write": (not has_rejection) and len(suggested_updates) > 0,
        "matched_sections": matched_sections,
        "suggested_updates": suggested_updates,
        "unrecognized_signers": unrecognized_signers,
        "missing_required_sections": missing_required,
        "rejected_records": rejected_records,
        "ignored_records": ignored_records,
        "warnings": warnings,
    }


def parse_and_authorize_sections(
    raw_sections: Any,
    *,
    mode: str,
    operator: str,
    signers_map: dict[str, tuple[str, ...]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate section updates, enforce mode authorization, and flatten into column -> value map."""
    if not isinstance(raw_sections, list) or not raw_sections:
        raise AdapterError("INVALID_ARG", "sections must be a non-empty list")

    normalized_sections: list[dict[str, Any]] = []
    flattened_updates: dict[str, Any] = {}
    column_sources: dict[str, str] = {}

    for idx, entry in enumerate(raw_sections, start=1):
        if not isinstance(entry, dict):
            raise AdapterError("INVALID_ARG", f"sections[{idx}] must be an object")
        sec_key = str(entry.get("section") or "").strip()
        if sec_key not in SECTION_SPECS:
            raise AdapterError(
                "INVALID_SECTION",
                f"Unknown section {sec_key!r}; allowed: {', '.join(SECTION_SPECS.keys())}",
            )
        spec = SECTION_SPECS[sec_key]
        allowed_signers = signers_map[sec_key]
        signer_name = _validate_signer_name(entry.get("signer_name"))

        if mode == "oa_sync":
            allowed_sync_ops = _oa_sync_operators()
            if "*" not in allowed_sync_ops and operator not in allowed_sync_ops:
                raise AdapterError(
                    "OA_SYNC_OPERATOR_FORBIDDEN",
                    f"Operator {operator!r} is not authorized to invoke oa_sync; only authorized quality/admin coordinators may sync OA approvals.",
                    details={"operator": operator, "allowed_oa_sync_operators": sorted(allowed_sync_ops)},
                )
            if allowed_signers:
                if not signer_name:
                    raise AdapterError(
                        "SIGNER_REQUIRED",
                        f"Section {sec_key!r} ({spec.label}) requires signer_name in oa_sync mode.",
                        details={"section": sec_key, "allowed_signers": list(allowed_signers)},
                    )
                if signer_name not in allowed_signers:
                    raise AdapterError(
                        "UNAUTHORIZED_SIGNER",
                        f"Signer {signer_name!r} is not authorized for section {sec_key!r} ({spec.label}).",
                        details={
                            "section": sec_key,
                            "signer_name": signer_name,
                            "allowed_signers": list(allowed_signers),
                        },
                    )
        elif mode == "self_sign":
            if signer_name and signer_name != operator:
                raise AdapterError(
                    "SELF_SIGN_IMPERSONATION_BLOCKED",
                    f"self_sign mode forbids impersonation: caller is {operator!r}, cannot sign as {signer_name!r}.",
                    details={"section": sec_key, "operator": operator, "requested_signer": signer_name},
                )
            signer_name = operator
            if allowed_signers and operator not in allowed_signers:
                raise AdapterError(
                    "SELF_SIGN_UNAUTHORIZED_SECTION",
                    f"Caller {operator!r} is not an authorized signer for section {sec_key!r} ({spec.label}).",
                    details={
                        "section": sec_key,
                        "operator": operator,
                        "allowed_signers": list(allowed_signers),
                    },
                )
        else:
            raise AdapterError("INVALID_MODE", f"Unsupported write mode {mode!r}; expected 'oa_sync' or 'self_sign'.")

        raw_fields = entry.get("fields")
        if not isinstance(raw_fields, dict) or not raw_fields:
            raise AdapterError("INVALID_ARG", f"sections[{idx}].fields must be a non-empty object")

        clean_fields: dict[str, Any] = {}
        allowed_cols = set(spec.columns)
        for col, raw_val in raw_fields.items():
            col_name = str(col or "").strip()
            if col_name not in allowed_cols:
                raise AdapterError(
                    "COLUMN_NOT_ALLOWED_FOR_SECTION",
                    f"Column {col_name!r} is not allowed in section {sec_key!r} ({spec.label}).",
                    details={"section": sec_key, "column": col_name, "allowed_columns": list(spec.columns)},
                )
            clean_val = validate_column_value(col_name, raw_val)
            if spec.signer_col and col_name == spec.signer_col and signer_name and clean_val != signer_name:
                raise AdapterError(
                    "SIGNER_COLUMN_MISMATCH",
                    f"Column {col_name!r} value {clean_val!r} must match authorized signer_name {signer_name!r}.",
                    details={"section": sec_key, "column": col_name, "value": clean_val, "signer_name": signer_name},
                )
            if col_name in flattened_updates:
                raise AdapterError(
                    "CONFLICTING_COLUMN_UPDATE",
                    f"Column {col_name!r} is targeted by multiple sections ({column_sources[col_name]} and {sec_key}) in one write.",
                    details={"column": col_name, "sections": [column_sources[col_name], sec_key]},
                )
            clean_fields[col_name] = clean_val
            flattened_updates[col_name] = clean_val
            column_sources[col_name] = sec_key

        normalized_sections.append(
            {
                "section": sec_key,
                "section_label": spec.label,
                "signer_name": signer_name,
                "fields": clean_fields,
            }
        )

    return normalized_sections, flattened_updates


def _preview_secret() -> str:
    secret = str(os.environ.get("NUVO_PREVIEW_SECRET") or "").strip()
    if not secret:
        raise AdapterError(
            "PREVIEW_SECRET_UNCONFIGURED",
            "NUVO_PREVIEW_SECRET env var must be configured in tool-gateway.json for two-phase confirmation.",
        )
    return secret


def _preview_payload_digest(
    *,
    caller: dict[str, Any],
    operator: str,
    tracking_no: str,
    record_id: int,
    mode: str,
    oa_instance_id: str,
    allow_overwrite: bool,
    sections: list[dict[str, Any]],
    updates: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
            "operator": operator,
            "tracking_no": tracking_no,
            "record_id": record_id,
            "mode": mode,
            "oa_instance_id": oa_instance_id,
            "allow_overwrite": allow_overwrite,
            "sections": [
                {"section": s["section"], "signer_name": s["signer_name"], "fields": s["fields"]}
                for s in sections
            ],
            "updates": updates,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def mint_preview_token(
    *,
    caller: dict[str, Any],
    operator: str,
    tracking_no: str,
    record_id: int,
    mode: str,
    oa_instance_id: str,
    allow_overwrite: bool,
    sections: list[dict[str, Any]],
    updates: dict[str, Any],
    now_ts: int | None = None,
) -> tuple[str, int]:
    now = int(time.time()) if now_ts is None else int(now_ts)
    exp = now + PREVIEW_TTL_SEC
    digest = _preview_payload_digest(
        caller=caller,
        operator=operator,
        tracking_no=tracking_no,
        record_id=record_id,
        mode=mode,
        oa_instance_id=oa_instance_id,
        allow_overwrite=allow_overwrite,
        sections=sections,
        updates=updates,
    )
    body = f"{PREVIEW_PREFIX}.{exp}.{digest}"
    sig = hmac.new(_preview_secret().encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return f"{body}.{sig}", exp


def _used_token_store_path() -> Path:
    custom = str(os.environ.get("NUVO_PREVIEW_STORE") or "").strip()
    if custom:
        return Path(custom)
    qms_root = str(os.environ.get("NUVO_QMS_ROOT") or "").strip()
    if qms_root:
        return Path(qms_root) / "sessions" / ".qms_tracking_write_used.json"
    return Path(tempfile.gettempdir()) / "nuvo-qms-tracking-used-tokens.json"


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
    explicit = str(os.environ.get("NUVO_QMS_TRACKING_AUDIT_LOG") or os.environ.get("NUVO_QMS_AUDIT_LOG") or "").strip()
    if explicit:
        return explicit
    qms_root = str(os.environ.get("NUVO_QMS_ROOT") or "").strip()
    if qms_root:
        return str(Path(qms_root) / "qmsquery" / "_logs" / "tracking-write-audit.jsonl")
    return ""


def _parse_preview_token_parts(token: str, *, now_ts: int | None = None) -> tuple[str, int, str, str]:
    raw = str(token or "").strip()
    parts = raw.split(".")
    if len(parts) != 4 or parts[0] != PREVIEW_PREFIX:
        raise AdapterError(
            "PREVIEW_REQUIRED",
            "Formal commit requires a valid preview_token obtained from a dry-run (commit=false) of the exact same write.",
        )
    try:
        exp = int(parts[1])
    except ValueError as exc:
        raise AdapterError("PREVIEW_INVALID", "Malformed preview_token expiration.") from exc
    now = int(time.time()) if now_ts is None else int(now_ts)
    if now > exp:
        raise AdapterError("PREVIEW_EXPIRED", "preview_token has expired; please run a fresh dry-run preview.")
    body = f"{parts[0]}.{parts[1]}.{parts[2]}"
    expected_sig = hmac.new(_preview_secret().encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(parts[3], expected_sig):
        raise AdapterError("PREVIEW_INVALID", "Invalid preview_token signature.")
    return raw, exp, parts[2], parts[3]


def verify_and_consume_preview_token(
    token: str,
    *,
    caller: dict[str, Any],
    operator: str,
    tracking_no: str,
    record_id: int,
    mode: str,
    oa_instance_id: str,
    allow_overwrite: bool,
    sections: list[dict[str, Any]],
    updates: dict[str, Any],
    now_ts: int | None = None,
) -> None:
    now = int(time.time()) if now_ts is None else int(now_ts)
    raw, exp, tok_digest, _sig = _parse_preview_token_parts(token, now_ts=now)
    expected_digest = _preview_payload_digest(
        caller=caller,
        operator=operator,
        tracking_no=tracking_no,
        record_id=record_id,
        mode=mode,
        oa_instance_id=oa_instance_id,
        allow_overwrite=allow_overwrite,
        sections=sections,
        updates=updates,
    )
    if not hmac.compare_digest(tok_digest, expected_digest):
        raise AdapterError(
            "PREVIEW_MISMATCH",
            "Write parameters, target record_id, or caller changed since dry-run; run a new dry-run preview before committing.",
        )

    tok_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    store = _used_token_store_path()
    try:
        accepted = _shared_consume_token_once(store, tok_hash, now)
    except OSError as exc:
        raise AdapterError("PREVIEW_STORE_ERROR", f"Cannot persist single-use token guard: {exc}") from exc
    if not accepted:
        raise AdapterError(
            "PREVIEW_ALREADY_USED",
            "This preview_token was already committed; refusing duplicate QMS writeback.",
        )


def _powershell_bin() -> str:
    return os.environ.get("NUVO_POWERSHELL_BIN") or "powershell.exe"


def _ps_exec_script() -> Path:
    custom = str(os.environ.get("NUVO_QMS_EXEC_SCRIPT") or "").strip()
    if custom:
        return Path(custom)
    return Path(__file__).resolve().parent / "qms_tracking_exec.ps1"


def _decode_ps_bytes(raw: bytes) -> str:
    return _shared_decode_ps_bytes(raw)


def run_powershell(script_path: Path, args: list[str], *, timeout_sec: float = 25.0) -> tuple[int, str, str]:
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


def parse_framed_ps_json(stdout: str, stderr: str, rc: int) -> dict[str, Any]:
    """Extract sentinel-framed JSON from qms_tracking_exec.ps1 output (fail-loud on truncation/errors)."""
    for line in stdout.splitlines():
        text = line.strip()
        if _SENTINEL_PREFIX not in text:
            continue
        start = text.index(_SENTINEL_PREFIX) + len(_SENTINEL_PREFIX)
        if not text.endswith(_SENTINEL_SUFFIX):
            raise AdapterError(
                "QMS_PS_PARSE_ERROR",
                f"Truncated JSON frame from qms_tracking_exec.ps1: {text[:160]!r}",
            )
        json_str = text[start : -len(_SENTINEL_SUFFIX)]
        try:
            parsed = json.loads(json_str)
        except json.JSONDecodeError as exc:
            raise AdapterError(
                "QMS_PS_PARSE_ERROR",
                f"Malformed JSON frame from qms_tracking_exec.ps1: {exc}",
            ) from exc
        if not isinstance(parsed, dict):
            raise AdapterError("QMS_PS_PARSE_ERROR", "Expected JSON object from qms_tracking_exec.ps1")
        if parsed.get("ok") is True and rc == 0:
            return parsed
        raise AdapterError(
            str(parsed.get("error_code") or "QMS_EXEC_FAILED"),
            str(parsed.get("error") or f"QMS executor returned failure (exit code {rc})."),
            details=parsed.get("details") if isinstance(parsed.get("details"), dict) else {},
        )

    combined = "\n".join(x for x in (stdout, stderr) if x).strip()
    raise AdapterError(
        "QMS_EXEC_FAILED",
        combined[:500] or f"qms_tracking_exec.ps1 exited with code {rc} without framed JSON output.",
    )


def lookup_tracking_rows(tracking_no: str, *, record_id: int | None = None) -> list[dict[str, Any]]:
    script = _ps_exec_script()
    if not script.exists():
        raise AdapterError("QMS_SCRIPT_MISSING", f"qms_tracking_exec.ps1 not found at {script}")
    ps_args = ["-Action", "lookup", "-TrackingNo", tracking_no]
    if record_id is not None:
        ps_args.extend(["-RecordId", str(record_id)])
    cfg_path = _qms_db_config_path()
    if cfg_path:
        ps_args.extend(["-Config", cfg_path])
    rc, out, err = run_powershell(script, ps_args)
    data = parse_framed_ps_json(out, err, rc)
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise AdapterError("QMS_PS_PARSE_ERROR", "Lookup response missing rows array")
    return rows


def execute_tracking_write(
    *,
    tracking_no: str,
    record_id: int,
    mode: str,
    oa_instance_id: str,
    operator: str,
    caller: dict[str, Any],
    note: str,
    allow_overwrite: bool,
    sections: list[dict[str, Any]],
    updates: dict[str, Any],
    commit: bool,
) -> dict[str, Any]:
    script = _ps_exec_script()
    if not script.exists():
        raise AdapterError("QMS_SCRIPT_MISSING", f"qms_tracking_exec.ps1 not found at {script}")

    payload = {
        "tracking_no": tracking_no,
        "record_id": record_id,
        "mode": mode,
        "oa_instance_id": oa_instance_id,
        "operator": operator,
        "caller": {
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
        },
        "note": note,
        "allow_overwrite": allow_overwrite,
        "sections": sections,
        "updates": updates,
    }

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".json",
            prefix="nuvo_qms_trk_",
            delete=False,
        ) as fh:
            json.dump(payload, fh, ensure_ascii=False)
            tmp_path = Path(fh.name)

        ps_args = ["-Action", "write", "-PayloadFile", str(tmp_path)]
        cfg_path = _qms_db_config_path()
        if cfg_path:
            ps_args.extend(["-Config", cfg_path])
        audit_path = _qms_audit_log_path()
        if audit_path:
            ps_args.extend(["-AuditLogPath", audit_path])
        if commit:
            ps_args.append("-Commit")
        rc, out, err = run_powershell(script, ps_args)
        return parse_framed_ps_json(out, err, rc)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _select_target_row(
    rows: list[dict[str, Any]],
    *,
    tracking_no: str,
    record_id: int | None,
) -> dict[str, Any]:
    if not rows:
        raise AdapterError(
            "TRACKING_RECORD_NOT_FOUND",
            f"No record found in NUVOSQL.dbo.试用跟踪记录 for 跟踪单号={tracking_no!r}"
            + (f" and ID={record_id}" if record_id is not None else ""),
            details={"tracking_no": tracking_no, "record_id": record_id},
        )
    if record_id is None:
        if len(rows) > 1:
            summary = [
                {
                    "ID": r.get("ID"),
                    "物料编码": r.get("物料编码"),
                    "型号规格": r.get("型号规格"),
                }
                for r in rows
            ]
            raise AdapterError(
                "RECORD_ID_REQUIRED",
                f"跟踪单号 {tracking_no!r} matches {len(rows)} rows; record_id (ID) is required to disambiguate.",
                details={
                    "tracking_no": tracking_no,
                    "row_count": len(rows),
                    "matching_rows": summary,
                },
            )
        return rows[0]

    for row in rows:
        if row.get("ID") == record_id:
            return row
    raise AdapterError(
        "TRACKING_RECORD_NOT_FOUND",
        f"Record ID={record_id} not found under 跟踪单号={tracking_no!r}.",
        details={
            "tracking_no": tracking_no,
            "record_id": record_id,
            "available_ids": [r.get("ID") for r in rows],
        },
    )


def check_overwrite_protection(
    target_row: dict[str, Any],
    updates: dict[str, Any],
    *,
    allow_overwrite: bool,
    tracking_no: str,
    record_id: int,
) -> None:
    if allow_overwrite:
        return
    bottom = target_row.get("bottom_half") if isinstance(target_row.get("bottom_half"), dict) else target_row
    filled_conflicts: list[dict[str, Any]] = []
    for col, proposed in updates.items():
        existing = bottom.get(col)
        if existing is not None and str(existing).strip() != "":
            filled_conflicts.append({"column": col, "existing": existing, "proposed": proposed})
    if filled_conflicts:
        raise AdapterError(
            "COLUMN_ALREADY_FILLED",
            f"Refusing to overwrite {len(filled_conflicts)} non-empty column(s) on ID={record_id} ({tracking_no}); pass allow_overwrite=true after confirming old values.",
            details={
                "tracking_no": tracking_no,
                "record_id": record_id,
                "filled_columns": filled_conflicts,
            },
        )


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    action = str(req.get("action") or "").strip()
    args = req.get("arguments") if isinstance(req.get("arguments"), dict) else {}
    caller = req.get("caller") if isinstance(req.get("caller"), dict) else {}

    operator = resolve_qms_account(caller)

    if action == "lookup":
        tracking_no = _validate_tracking_no(args.get("tracking_no"))
        record_id = _validate_record_id(args.get("record_id"))
        rows = lookup_tracking_rows(tracking_no, record_id=record_id)
        return {
            "ok": True,
            "action": "lookup",
            "operator": operator,
            "tracking_no": tracking_no,
            "row_count": len(rows),
            "requires_record_id": len(rows) > 1,
            "rows": rows,
        }

    if action == "parse_oa":
        res = parse_oa_records(
            oa_instance_id=str(args.get("oa_instance_id") or ""),
            operation_records=args.get("operation_records"),  # type: ignore[arg-type]
            form_values=args.get("form_values") if isinstance(args.get("form_values"), dict) else None,
            tracking_no=str(args.get("tracking_no") or ""),
        )
        res["operator"] = operator
        return res

    if action == "write":
        tracking_no = _validate_tracking_no(args.get("tracking_no"))
        requested_record_id = _validate_record_id(args.get("record_id"))
        mode = str(args.get("mode") or "").strip()
        if mode not in ("oa_sync", "self_sign"):
            raise AdapterError("INVALID_MODE", f"mode must be 'oa_sync' or 'self_sign', got {mode!r}")
        oa_instance_id = _validate_oa_instance_id(args.get("oa_instance_id"), required=(mode == "oa_sync"))

        raw_allow_overwrite = args.get("allow_overwrite", False)
        if not isinstance(raw_allow_overwrite, bool):
            raise AdapterError("INVALID_ARG", "allow_overwrite must be a boolean")
        allow_overwrite = raw_allow_overwrite

        raw_commit = args.get("commit", False)
        if not isinstance(raw_commit, bool):
            raise AdapterError("INVALID_ARG", "commit must be a boolean")
        commit = raw_commit

        signers_map = get_section_signers()
        sections, updates = parse_and_authorize_sections(
            args.get("sections"),
            mode=mode,
            operator=operator,
            signers_map=signers_map,
        )

        note = ""
        if commit:
            note = _validate_note(args.get("note"))
            # Fast-fail missing/malformed/expired/bad-signature preview_token before touching DB
            _parse_preview_token_parts(str(args.get("preview_token") or ""))

        rows = lookup_tracking_rows(tracking_no)
        target_row = _select_target_row(rows, tracking_no=tracking_no, record_id=requested_record_id)
        resolved_record_id = int(target_row["ID"])

        check_overwrite_protection(
            target_row,
            updates,
            allow_overwrite=allow_overwrite,
            tracking_no=tracking_no,
            record_id=resolved_record_id,
        )

        if commit:
            verify_and_consume_preview_token(
                str(args.get("preview_token") or ""),
                caller=caller,
                operator=operator,
                tracking_no=tracking_no,
                record_id=resolved_record_id,
                mode=mode,
                oa_instance_id=oa_instance_id,
                allow_overwrite=allow_overwrite,
                sections=sections,
                updates=updates,
            )

        exec_res = execute_tracking_write(
            tracking_no=tracking_no,
            record_id=resolved_record_id,
            mode=mode,
            oa_instance_id=oa_instance_id,
            operator=operator,
            caller=caller,
            note=note,
            allow_overwrite=allow_overwrite,
            sections=sections,
            updates=updates,
            commit=commit,
        )

        result: dict[str, Any] = {
            "ok": True,
            "action": "write",
            "mode": "commit" if commit else "dry_run",
            "write_mode": mode,
            "oa_instance_id": oa_instance_id,
            "operator": operator,
            "tracking_no": tracking_no,
            "record_id": resolved_record_id,
            "material_code": target_row.get("物料编码"),
            "model_spec": target_row.get("型号规格"),
            "allow_overwrite": allow_overwrite,
            "sections": sections,
            "before": exec_res.get("before", {}),
            "after": exec_res.get("after", {}),
            "diff": exec_res.get("diff", []),
            "audit_log": exec_res.get("audit_log", ""),
            "status_hint": (
                "已正式落库（Serializable 事务提交，已写入 tracking-write-audit.jsonl 审计日志）"
                if commit
                else "预演通过（SQL 事务已 ROLLBACK，未落库）"
            ),
        }
        if not commit:
            preview_token, exp_ts = mint_preview_token(
                caller=caller,
                operator=operator,
                tracking_no=tracking_no,
                record_id=resolved_record_id,
                mode=mode,
                oa_instance_id=oa_instance_id,
                allow_overwrite=allow_overwrite,
                sections=sections,
                updates=updates,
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
