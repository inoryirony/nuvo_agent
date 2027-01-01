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

import contextlib
import html
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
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
    resolve_qms_operator as _shared_resolve_qms_operator,
    resolve_qms_state_path as _shared_resolve_qms_state_path,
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
    completion_cols: tuple[str, ...] = ()


# Finalized 8-section roster approved by 马凌良 (2026-12-11):
# 仓库(赵利燕) / 制造部(韩建波) / 外包(柯尚水) / IQC(沈曙光) /
# QA(庄海燕) / 技术部审核(杨洪) / 质量总监批准(蔡谓明) / 申请部门(开放)
# All 8 sections map to 100% disjoint columns in NUVOSQL.dbo.试用跟踪记录.
SECTION_SPECS: dict[str, SectionSpec] = {
    "warehouse_issue": SectionSpec(
        key="warehouse_issue",
        label="仓库",
        default_signers=("赵利燕",),
        columns=("料单流水号", "实发数", "发料员", "仓库", "仓库日期"),
        required_for_oa=True,
        signer_col="发料员",
        date_col="仓库日期",
        completion_cols=("发料员", "仓库日期"),
    ),
    "workshop_track": SectionSpec(
        key="workshop_track",
        label="制造部",
        default_signers=("韩建波",),
        columns=("跟踪日期", "跟踪数量", "不良数", "产品序号", "车间负责人", "制造部", "制造日期"),
        required_for_oa=True,
        signer_col="车间负责人",
        date_col="制造日期",
        completion_cols=("车间负责人", "制造部", "制造日期"),
    ),
    "outsource_track": SectionSpec(
        key="outsource_track",
        label="外包",
        default_signers=("柯尚水",),
        columns=("外包跟踪数量", "外包不良数", "外包流水号", "外包跟踪结果", "外包单位", "外包日期"),
        required_for_oa=False,
        primary_opinion_col="外包跟踪结果",
        date_col="外包日期",
        completion_cols=("外包跟踪结果", "外包流水号", "外包单位", "外包日期"),
    ),
    "iqc_review": SectionSpec(
        key="iqc_review",
        label="IQC",
        default_signers=("沈曙光",),
        columns=("部品审核", "部品部", "部品日期", "下批试用性质"),
        required_for_oa=True,
        primary_opinion_col="部品审核",
        signer_col="部品部",
        date_col="部品日期",
        completion_cols=("部品审核", "部品部", "部品日期"),
    ),
    "qa_verify": SectionSpec(
        key="qa_verify",
        label="QA",
        default_signers=("庄海燕",),
        columns=("质管部意见", "使用订单号", "整机型号", "试用结果", "质管部", "质管日期"),
        required_for_oa=True,
        primary_opinion_col="质管部意见",
        signer_col="质管部",
        date_col="质管日期",
        completion_cols=("质管部意见", "质管部", "质管日期"),
    ),
    "tech_review": SectionSpec(
        key="tech_review",
        label="技术部审核",
        default_signers=("杨洪",),
        columns=("技术部意见", "技术部", "技术日期"),
        required_for_oa=True,
        primary_opinion_col="技术部意见",
        signer_col="技术部",
        date_col="技术日期",
        completion_cols=("技术部", "技术日期"),
    ),
    "quality_director_approval": SectionSpec(
        key="quality_director_approval",
        label="质量总监批准",
        default_signers=("蔡谓明",),
        columns=("副总审批",),
        required_for_oa=True,
        primary_opinion_col="副总审批",
        completion_cols=("副总审批",),
    ),
    "applicant_opinion": SectionSpec(
        key="applicant_opinion",
        label="申请部门",
        default_signers=(),
        columns=("申请部门意见",),
        required_for_oa=False,
        primary_opinion_col="申请部门意见",
        completion_cols=("申请部门意见",),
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
                            "description": "Tracking form number (跟踪单号), e.g. 'NG20261106'.",
                        },
                        "record_id": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Optional specific primary key ID to filter.",
                        },
                        "render_archive_pdf": {
                            "type": "boolean",
                            "default": False,
                            "description": "If true (requires unique matching row or record_id), renders the NK-QR-16-03 archival A4 PDF locally without printing.",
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
                    "form_values to the 8 QMS tracking sign-off sections using the configured signer map. "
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
                    "Safely write bottom-half/review sign-off fields to NUVOSQL.dbo.试用跟踪记录 with strict multi-row "
                    "ID disambiguation, signer authorization (oa_sync or self_sign), overwrite protection, "
                    "Serializable SQL transaction, relay progress tracking, and two-phase HMAC preview_token confirmation. "
                    "This tool ONLY writes to the QMS database and returns relay/archival next_action_hint; "
                    "PDF export is done via qms_tracking_lookup(render_archive_pdf=true) and printing via the agent's printer tools."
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
    if isinstance(raw, (bool, dict, list)):
        raise AdapterError("INVALID_ARG", "record_id must be a positive integer")
    if isinstance(raw, str) and not re.match(r"^\d+$", raw):
        raise AdapterError("INVALID_ARG", f"Invalid record_id: {raw!r}")
    if isinstance(raw, float) and not raw.is_integer():
        raise AdapterError("INVALID_ARG", f"record_id must be an integer, got {raw!r}")
    try:
        rec_id = int(raw)
    except (TypeError, ValueError) as exc:
        raise AdapterError("INVALID_ARG", f"Invalid record_id: {raw!r}") from exc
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


_OA_NODE_SECTION_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("quality_director_approval", ("副总", "质量总监", "品质总监", "总监", "director", "vp_approve")),
    ("warehouse_issue", ("仓库", "发料", "仓管", "warehouse")),
    ("workshop_track", ("车间", "制造", "生产", "workshop", "mfg")),
    ("outsource_track", ("外包", "委外", "外协", "outsource")),
    ("iqc_review", ("部品", "来料", "iqc")),
    ("qa_verify", ("质管", "品质", "qa_verify", "qa")),
    ("tech_review", ("技术", "研发", "工程", "tech")),
    ("applicant_opinion", ("申请", "发起", "applicant", "originator")),
)


def _match_sections_from_oa_node(activity_id: Any, show_name: Any) -> list[str]:
    """Infer target QMS section(s) from DingTalk OA node activityId/showName before name fallback."""
    tokens = [str(show_name or "").strip().lower(), str(activity_id or "").strip().lower()]
    combined = " ".join(t for t in tokens if t)
    if not combined:
        return []
    matched: list[str] = []
    for sec_key, kws in _OA_NODE_SECTION_KEYWORDS:
        if sec_key not in SECTION_SPECS:
            continue
        if any(kw in combined for kw in kws):
            matched.append(sec_key)
    return matched


def _dws_bin() -> str:
    explicit = str(os.environ.get("NUVO_DWS_BIN") or "").strip()
    if explicit:
        return explicit
    return shutil.which("dws") or "dws"


def fetch_oa_instance(oa_instance_id: str, *, timeout_sec: float = 15.0) -> dict[str, Any]:
    """Fetch DingTalk OA approval instance server-side via dws CLI (injectable for tests)."""
    dws_bin = _dws_bin()
    cmd = [dws_bin, "oa", "approval", "detail", "--id", oa_instance_id, "--format", "json"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdapterError(
            "OA_FETCH_TIMEOUT",
            f"Fetching OA instance {oa_instance_id} timed out after {timeout_sec:.0f}s.",
            details={"oa_instance_id": oa_instance_id, "timeout_sec": timeout_sec},
        ) from exc
    except OSError as exc:
        raise AdapterError(
            "OA_INSTANCE_UNVERIFIED",
            f"Failed to invoke dws CLI to verify OA instance {oa_instance_id}: {exc}",
            details={"oa_instance_id": oa_instance_id},
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise AdapterError(
            "OA_INSTANCE_UNVERIFIED",
            f"OA instance {oa_instance_id} lookup failed (rc={proc.returncode}): {detail}",
            details={"oa_instance_id": oa_instance_id, "returncode": proc.returncode},
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AdapterError(
            "OA_INSTANCE_UNVERIFIED",
            f"Malformed JSON returned while verifying OA instance {oa_instance_id}: {exc}",
        ) from exc
    if not isinstance(payload, dict):
        raise AdapterError("OA_INSTANCE_UNVERIFIED", f"Unexpected OA response type for {oa_instance_id}.")
    result = payload.get("result")
    if isinstance(result, dict):
        return result
    if payload.get("status") or payload.get("operationRecords") or payload.get("operation_records"):
        return payload
    raise AdapterError(
        "OA_INSTANCE_NOT_FOUND",
        f"OA instance {oa_instance_id} not found or empty response.",
        details={"oa_instance_id": oa_instance_id},
    )


def verify_oa_sync_instance(
    oa_instance_id: str,
    sections: list[dict[str, Any]],
    *,
    signers_map: dict[str, tuple[str, ...]],
    fetcher: Any = None,
) -> dict[str, Any]:
    """Server-side verification for mode='oa_sync': instance exists, COMPLETED+agree, and matches sections/signers."""
    fn = fetcher if fetcher is not None else fetch_oa_instance
    detail = fn(oa_instance_id)
    if not isinstance(detail, dict):
        raise AdapterError("OA_INSTANCE_UNVERIFIED", f"Invalid OA detail payload for {oa_instance_id}.")

    status = str(detail.get("status") or "").strip().upper()
    proc_result = str(detail.get("processInstanceResult") or detail.get("result") or "").strip().lower()
    if status != "COMPLETED" or proc_result != "agree":
        raise AdapterError(
            "OA_INSTANCE_NOT_APPROVED",
            f"OA instance {oa_instance_id} is not completed+agree (status={status!r}, result={proc_result!r}).",
            details={"oa_instance_id": oa_instance_id, "status": status, "result": proc_result},
        )

    raw_ops = detail.get("operationRecords")
    if raw_ops is None:
        raw_ops = detail.get("operation_records")
    raw_forms = detail.get("formValueVOS")
    if raw_forms is None:
        raw_forms = detail.get("form_values")
    if not isinstance(raw_ops, list) or not raw_ops:
        raise AdapterError(
            "OA_INSTANCE_UNVERIFIED",
            f"OA instance {oa_instance_id} has no operationRecords to verify section approvals.",
            details={"oa_instance_id": oa_instance_id},
        )

    form_dict: dict[str, Any] = {}
    if isinstance(raw_forms, dict):
        form_dict = raw_forms
    elif isinstance(raw_forms, list):
        for item in raw_forms:
            if isinstance(item, dict):
                key = str(item.get("name") or item.get("id") or "").strip()
                if key:
                    form_dict[key] = item.get("value")

    parsed = parse_oa_records(
        oa_instance_id=oa_instance_id,
        operation_records=raw_ops,
        form_values=form_dict,
    )
    raw_matched = parsed.get("matched_sections")
    verified_map: dict[str, dict[str, Any]] = {}
    if isinstance(raw_matched, dict):
        for k, entry in raw_matched.items():
            if isinstance(entry, dict):
                verified_map[str(k)] = entry

    for sec in sections:
        sec_key = str(sec.get("section") or "").strip()
        req_signer = str(sec.get("signer_name") or "").strip()
        matched = verified_map.get(sec_key)
        if matched is None:
            raise AdapterError(
                "OA_APPROVAL_MISMATCH",
                f"OA instance {oa_instance_id} has no approved server-side record for section {sec_key!r}.",
                details={"oa_instance_id": oa_instance_id, "section": sec_key},
            )
        srv_signer = str(matched.get("signer_name") or matched.get("user_name") or "").strip()
        if req_signer and srv_signer and req_signer != srv_signer:
            raise AdapterError(
                "OA_APPROVAL_MISMATCH",
                f"Section {sec_key!r} signer mismatch: requested {req_signer!r}, OA instance shows {srv_signer!r}.",
                details={
                    "oa_instance_id": oa_instance_id,
                    "section": sec_key,
                    "requested_signer": req_signer,
                    "oa_signer": srv_signer,
                },
            )
    return {"status": status, "result": proc_result, "verified_sections": sorted(verified_map.keys())}


def parse_oa_records(
    *,
    oa_instance_id: str,
    operation_records: Any,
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

        node_activity_id = str(rec.get("activity_id") or rec.get("activityId") or "").strip()
        node_show_name = str(
            rec.get("show_name") or rec.get("showName") or rec.get("task_name") or rec.get("activityName") or ""
        ).strip()
        node_sections = _match_sections_from_oa_node(node_activity_id, node_show_name)
        name_sections = signer_to_sections.get(user_name, [])
        if node_sections:
            candidate_sections = node_sections
        else:
            candidate_sections = name_sections
            if len(candidate_sections) > 1:
                warnings.append(
                    f"签核人 {user_name} 缺少 OA 节点名且配置在多个环节 {candidate_sections}，默认映射到 {candidate_sections[0]}，请人工复核。"
                )
        if not candidate_sections:
            unrecognized_signers.append(
                {
                    "index": idx,
                    "user_name": user_name,
                    "user_id": user_id,
                    "operation_type": raw_op,
                    "remark": remark,
                    "date": raw_date,
                    "reason": "Signer not found in configured QMS bottom-half signer role map and OA node unmatched",
                }
            )
            continue

        sec_key = candidate_sections[0]
        if node_sections and len(node_sections) > 1:
            warnings.append(
                f"OA 节点 {node_show_name or node_activity_id!r} 同时匹配多个环节 {node_sections}，默认映射到 {sec_key}，请人工复核。"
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
        outsource_signers = signers_map.get("outsource_track", ())
        if outsource_signers:
            meaningful = {
                k: v
                for k, v in outsource_fields.items()
                if not (k in ("外包跟踪数量", "外包不良数") and str(v).strip() == "0")
            }
            if meaningful:
                warnings.append(
                    f"OA 表单包含外包字段（{', '.join(meaningful.keys())}），但未见外包签核人"
                    f"（{'/'.join(outsource_signers)}）审批记录，已跳过外包栏回写。"
                )
        else:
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
    return _shared_get_preview_secret(AdapterError)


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
    completes_all_required: bool = False,
    overwrite_before: dict[str, Any] | None = None,
) -> str:
    return _shared_payload_digest(
        {
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
            "operator": operator,
            "tracking_no": tracking_no,
            "record_id": record_id,
            "mode": mode,
            "oa_instance_id": oa_instance_id,
            "allow_overwrite": allow_overwrite,
            "completes_all_required": completes_all_required,
            "overwrite_before": overwrite_before if allow_overwrite else None,
            "sections": [
                {"section": s["section"], "signer_name": s["signer_name"], "fields": s["fields"]}
                for s in sections
            ],
            "updates": updates,
        }
    )


_KNOWN_PREVIEW_PREFIXES = (
    "ptrk",
    "pproc",
    "pqa",
    "pqt",
    "pqaa",
    "pqau",
    "ppat",
    "pplan",
    "ppoc",
    "pmrp",
    "pstock",
    "p2001",
)


def _used_token_store_path() -> Path:
    return resolve_preview_store_path("NUVO_QMS_TRACKING_PREVIEW_STORE")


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
    caller: dict[str, Any],
    operator: str,
    tracking_no: str,
    record_id: int,
    mode: str,
    oa_instance_id: str,
    allow_overwrite: bool,
    sections: list[dict[str, Any]],
    updates: dict[str, Any],
    completes_all_required: bool = False,
    overwrite_before: dict[str, Any] | None = None,
    now_ts: int | None = None,
) -> tuple[str, int]:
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
        completes_all_required=completes_all_required,
        overwrite_before=overwrite_before,
    )
    return _make_guard().mint_digest(digest, caller, now_ts=now_ts)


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
    return _shared_verify_preview_header(
        token,
        expected_prefix=PREVIEW_PREFIX,
        now_ts=now_ts,
        error_cls=AdapterError,
    )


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
    completes_all_required: bool = False,
    overwrite_before: dict[str, Any] | None = None,
    now_ts: int | None = None,
) -> None:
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
        completes_all_required=completes_all_required,
        overwrite_before=overwrite_before,
    )
    _make_guard().consume_digest(token, expected_digest, caller, now_ts=now_ts)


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
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_sec,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdapterError(
            "QMS_EXEC_TIMEOUT",
            f"{script_path.name} timed out after {timeout_sec:.0f}s.",
            details={"script": script_path.name, "timeout_sec": timeout_sec},
        ) from exc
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


_SQL_ALLOWED_WRITE_COLUMNS: dict[str, str] = {
    "料单流水号": "nvarchar",
    "实发数": "nvarchar",
    "发料员": "nvarchar",
    "仓库": "nvarchar",
    "仓库日期": "nvarchar",
    "跟踪日期": "datetime",
    "跟踪数量": "nvarchar",
    "不良数": "smallint",
    "产品序号": "nvarchar",
    "车间负责人": "nvarchar",
    "制造部": "nvarchar",
    "制造日期": "nvarchar",
    "外包跟踪数量": "nvarchar",
    "外包不良数": "smallint",
    "外包流水号": "nvarchar",
    "外包跟踪结果": "nvarchar",
    "外包单位": "nvarchar",
    "外包日期": "nvarchar",
    "质管部意见": "nvarchar",
    "使用订单号": "nvarchar",
    "整机型号": "nvarchar",
    "试用结果": "nvarchar",
    "质管部": "nvarchar",
    "质管日期": "nvarchar",
    "部品审核": "nvarchar",
    "部品部": "nvarchar",
    "部品日期": "nvarchar",
    "下批试用性质": "nvarchar",
    "技术部意见": "nvarchar",
    "技术部": "nvarchar",
    "技术日期": "nvarchar",
    "副总审批": "nvarchar",
    "申请部门意见": "nvarchar",
}

_SQL_HEADER_COLUMNS: tuple[str, ...] = (
    "ID", "跟踪单号", "供应商名称", "物料编码", "物料名称", "型号规格", "分类",
    "计划用料", "计划员", "到货数量", "检验日期", "检验结果", "RoHS结论",
    "上线意见", "部品意见", "跟踪要求", "部品经理", "检验员", "开单部门", "开单人",
    "跟踪属性", "安全件确认", "备注",
)

_SQL_ALL_SELECT_COLUMNS: tuple[str, ...] = _SQL_HEADER_COLUMNS + tuple(_SQL_ALLOWED_WRITE_COLUMNS.keys())
_SQL_SELECT_LIST = ", ".join(f"[{c}]" for c in _SQL_ALL_SELECT_COLUMNS)
_SQL_MAX_DEADLOCK_ATTEMPTS = 4
_SQL_RETRY_DELAYS_SEC: tuple[float, ...] = (0.2, 0.5, 1.1)


def _convert_tracking_db_row(raw_row: Any, cols: list[str]) -> dict[str, Any]:
    mapped = _qms_sql.row_to_dict(raw_row, cols)
    row: dict[str, Any] = {}
    bottom: dict[str, Any] = {}
    filled: list[str] = []
    for col in cols:
        val = _qms_sql.serialize_sql_value(
            mapped.get(col),
            col_name=col,
            date_fmt="%Y-%m-%d %H:%M:%S",
            strip_str=True,
            bool_as_int=False,
        )
        if col in _SQL_ALLOWED_WRITE_COLUMNS:
            bottom[col] = val
            if val is not None and str(val).strip() != "":
                filled.append(col)
        else:
            row[col] = val
    row["bottom_half"] = bottom
    row["filled_columns"] = filled
    return row


def _normalize_compare_value(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _get_tracking_column_schema(cur: Any) -> dict[str, dict[str, Any]]:
    cur.execute(
        "SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH "
        "FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = N'dbo' AND TABLE_NAME = N'试用跟踪记录'"
    )
    schema: dict[str, dict[str, Any]] = {}
    for raw in cur.fetchall():
        if isinstance(raw, dict):
            col = str(raw.get("COLUMN_NAME") or "").strip()
            dtype = str(raw.get("DATA_TYPE") or "").strip().lower()
            raw_len = raw.get("CHARACTER_MAXIMUM_LENGTH")
        else:
            col = str(raw[0] or "").strip()
            dtype = str(raw[1] or "").strip().lower()
            raw_len = raw[2]
        max_len = int(raw_len) if raw_len is not None else 0
        if col:
            schema[col] = {"data_type": dtype, "max_length": max_len}
    return schema


def _coerce_tracking_sql_param(
    col_type: str,
    value: Any,
    param_name: str,
    *,
    max_length: int = 0,
) -> Any:
    if value is None:
        return None
    dtype = col_type.strip().lower()
    if dtype == "smallint":
        if isinstance(value, bool):
            raise ValueError(f"Invalid smallint value {value!r} for parameter {param_name}")
        text = str(value).strip()
        if not re.match(r"^\d+$", text):
            raise ValueError(f"Invalid smallint value {value!r} for parameter {param_name}")
        parsed = int(text)
        if parsed < 0 or parsed > 32767:
            raise ValueError(f"Invalid smallint value {value!r} for parameter {param_name}")
        return parsed
    if dtype == "int":
        if isinstance(value, bool):
            raise ValueError(f"Invalid int value {value!r} for parameter {param_name}")
        text = str(value).strip()
        if not re.match(r"^-?\d+$", text):
            raise ValueError(f"Invalid int value {value!r} for parameter {param_name}")
        return int(text)
    if dtype == "tinyint":
        if isinstance(value, bool):
            raise ValueError(f"Invalid tinyint value {value!r} for parameter {param_name}")
        text = str(value).strip()
        if not re.match(r"^\d+$", text):
            raise ValueError(f"Invalid tinyint value {value!r} for parameter {param_name}")
        parsed = int(text)
        if parsed < 0 or parsed > 255:
            raise ValueError(f"Invalid tinyint value {value!r} for parameter {param_name}")
        return parsed
    if dtype in ("datetime", "smalldatetime"):
        return _qms_sql.parse_datetime_param(value, param_name)
    text = str(value)
    if max_length > 0 and len(text) > max_length:
        raise ValueError(
            f"VALUE_TOO_LONG:Parameter {param_name} exceeds column max length ({len(text)} > {max_length})"
        )
    return text


def _read_tracking_row_sql(
    cur: Any,
    rec_id: int,
    track_no: str,
    *,
    with_lock: bool = False,
) -> dict[str, Any] | None:
    lock_hint = " WITH (UPDLOCK, HOLDLOCK)" if with_lock else ""
    cur.execute(
        f"SELECT {_SQL_SELECT_LIST} FROM dbo.[试用跟踪记录]{lock_hint} "
        "WHERE [ID] = %s AND [跟踪单号] = %s",
        (int(rec_id), track_no),
    )
    cols = _qms_sql.cursor_columns(cur) or list(_SQL_ALL_SELECT_COLUMNS)
    raw = cur.fetchone()
    if raw is None:
        return None
    extra = cur.fetchone()
    if extra is not None:
        raise RuntimeError(f"Unexpected duplicate rows returned for ID={rec_id} and 跟踪单号={track_no}")
    return _convert_tracking_db_row(raw, cols)


def _resolve_tracking_pytds_config(db_config: Any) -> Any:
    if db_config is not None:
        return db_config
    cfg_path = _qms_db_config_path()
    try:
        return _qms_sql.load_qms_db_config(
            config_path=cfg_path,
            default_database="NUVOSQL",
            use_config_database=False,
            prefer_readonly=False,
            allowed_databases=("NUVOSQL",),
            allow_env_fallback=True,
        )
    except ValueError as exc:
        raise AdapterError("QMS_DB_UNCONFIGURED", str(exc)) from exc


def _resolve_tracking_pytds_audit_path() -> str:
    return _qms_sql.resolve_qms_audit_log_path(
        "tracking-write-audit.jsonl",
        explicit_path=_qms_audit_log_path(),
        env_keys=("NUVO_QMS_TRACKING_AUDIT_LOG", "NUVO_QMS_AUDIT_LOG"),
    )


def _should_use_python_tracking_backend(connector: Callable[..., Any] | None) -> bool:
    raw_backend = str(os.environ.get("NUVO_QMS_SQL_BACKEND") or "auto").strip().lower() or "auto"
    if raw_backend not in _qms_sql.VALID_BACKENDS:
        raise ValueError(
            f"Invalid NUVO_QMS_SQL_BACKEND={raw_backend!r}; expected one of 'auto', 'python', 'ps1'."
        )
    custom_ps_script = str(os.environ.get("NUVO_QMS_EXEC_SCRIPT") or "").strip()
    if not custom_ps_script or connector is not None or raw_backend == "python":
        return _qms_sql.resolve_sql_backend(connector=connector) == "python"
    return False


def _invoke_sql_lookup_tracking(
    cfg: Any,
    tracking_no: str,
    *,
    record_id: int | None = None,
    connector: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    track_clean = str(tracking_no or "").strip()
    if not track_clean:
        raise AdapterError("INVALID_ARG", "TrackingNo is required for lookup.")
    sql = f"SELECT {_SQL_SELECT_LIST} FROM dbo.[试用跟踪记录] WHERE [跟踪单号] = %s"
    params: list[Any] = [track_clean]
    if record_id is not None:
        if isinstance(record_id, float):
            raise AdapterError("INVALID_ARG", f"record_id must be a positive integer, got {record_id!r}.")
        validated_rec_id = _validate_record_id(record_id)
        if validated_rec_id is not None:
            sql += " AND [ID] = %s"
            params.append(validated_rec_id)
    sql += " ORDER BY [ID] ASC"

    conn = _qms_sql.connect_qms_sql(
        cfg,
        readonly=True,
        timeout=25,
        login_timeout=10,
        app_name="nuvo-qms-tracking",
        connector=connector,
    )
    try:
        cur = conn.cursor()
        try:
            cur.execute(sql, tuple(params))
            cols = _qms_sql.cursor_columns(cur) or list(_SQL_ALL_SELECT_COLUMNS)
            return [_convert_tracking_db_row(r, cols) for r in cur.fetchall()]
        finally:
            close_cur = getattr(cur, "close", None)
            if callable(close_cur):
                close_cur()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _invoke_sql_write_tracking(
    cfg: Any,
    payload: dict[str, Any],
    *,
    commit: bool,
    audit_path: str,
    connector: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    track_no = str(payload.get("tracking_no") or "")
    raw_rec_id = payload.get("record_id")
    if isinstance(raw_rec_id, float):
        raise AdapterError("INVALID_ARG", f"record_id must be a positive integer, got {raw_rec_id!r}.")
    rec_id = _validate_record_id(raw_rec_id) or 0
    allow_overwrite = bool(payload.get("allow_overwrite", False))
    mode = str(payload.get("mode") or "")
    oa_instance_id = str(payload.get("oa_instance_id") or "")
    operator = str(payload.get("operator") or "")
    note = str(payload.get("note") or "")
    overwrite_before_obj = payload.get("overwrite_before")

    if not track_no.strip() or rec_id <= 0:
        raise AdapterError(
            "INVALID_ARG",
            "Payload must specify non-empty tracking_no and positive integer record_id.",
        )

    update_pairs: dict[str, Any] = {}
    raw_updates = payload.get("updates")
    if isinstance(raw_updates, dict):
        for col_name, col_val in raw_updates.items():
            if col_name not in _SQL_ALLOWED_WRITE_COLUMNS:
                raise AdapterError(
                    "COLUMN_NOT_ALLOWED",
                    f"Column {col_name!r} is not in the SQL write allowlist.",
                    details={"column": col_name},
                )
            update_pairs[col_name] = col_val
    if not update_pairs:
        raise AdapterError(
            "INVALID_ARG",
            "Payload updates must contain at least one allowed bottom-half column.",
        )

    for attempt in range(1, _SQL_MAX_DEADLOCK_ATTEMPTS + 1):
        conn = None
        committed = False
        should_retry = False
        try:
            conn = _qms_sql.connect_qms_sql(
                cfg,
                readonly=False,
                timeout=25,
                login_timeout=10,
                app_name="nuvo-qms-tracking",
                connector=connector,
            )
            cur = conn.cursor()
            cur.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            before_row = _read_tracking_row_sql(cur, rec_id, track_no, with_lock=True)
            if before_row is None:
                raise AdapterError(
                    "TRACKING_RECORD_NOT_FOUND",
                    f"No row found in dbo.试用跟踪记录 for ID={rec_id} and 跟踪单号={track_no}.",
                    details={"record_id": rec_id, "tracking_no": track_no},
                )

            bottom_before = before_row["bottom_half"]
            if not allow_overwrite:
                conflicts = [
                    {"column": col_name, "existing": bottom_before.get(col_name), "proposed": col_val}
                    for col_name, col_val in update_pairs.items()
                    if bottom_before.get(col_name) is not None and str(bottom_before.get(col_name)).strip() != ""
                ]
                if conflicts:
                    raise AdapterError(
                        "COLUMN_ALREADY_FILLED",
                        "Refusing to overwrite non-empty QMS tracking column(s) without allow_overwrite=true.",
                        details={
                            "record_id": rec_id,
                            "tracking_no": track_no,
                            "filled_columns": conflicts,
                        },
                    )
            else:
                mismatches: list[dict[str, Any]] = []
                for col_name in update_pairs:
                    actual_norm = _normalize_compare_value(bottom_before.get(col_name))
                    if isinstance(overwrite_before_obj, dict) and col_name in overwrite_before_obj:
                        expected_norm = _normalize_compare_value(overwrite_before_obj.get(col_name))
                        if expected_norm != actual_norm:
                            mismatches.append(
                                {
                                    "column": col_name,
                                    "expected": overwrite_before_obj.get(col_name),
                                    "actual": bottom_before.get(col_name),
                                }
                            )
                    elif actual_norm:
                        mismatches.append(
                            {
                                "column": col_name,
                                "expected": None,
                                "actual": bottom_before.get(col_name),
                            }
                        )
                if mismatches:
                    raise AdapterError(
                        "OVERWRITE_CONFLICT",
                        "Concurrent modification or missing overwrite_before snapshot detected under UPDLOCK; "
                        "re-preview before overwriting.",
                        details={
                            "record_id": rec_id,
                            "tracking_no": track_no,
                            "mismatches": mismatches,
                        },
                    )

            column_schema = _get_tracking_column_schema(cur)
            set_clauses: list[str] = []
            params: list[Any] = []
            for idx, (col_name, col_val) in enumerate(update_pairs.items()):
                if col_name not in _SQL_ALLOWED_WRITE_COLUMNS:
                    raise AdapterError(
                        "COLUMN_NOT_ALLOWED",
                        f"Column {col_name!r} failed allowlist verification.",
                    )
                col_type = _SQL_ALLOWED_WRITE_COLUMNS[col_name]
                col_max_len = 0
                if col_name in column_schema:
                    col_type = str(column_schema[col_name]["data_type"])
                    col_max_len = int(column_schema[col_name]["max_length"])
                set_clauses.append(f"[{col_name}] = %s")
                params.append(
                    _coerce_tracking_sql_param(col_type, col_val, f"@p{idx}", max_length=col_max_len)
                )
            params.extend([rec_id, track_no])
            cur.execute(
                f"UPDATE dbo.[试用跟踪记录] SET {', '.join(set_clauses)} "
                "WHERE [ID] = %s AND [跟踪单号] = %s",
                tuple(params),
            )
            affected = int(getattr(cur, "rowcount", -1))
            if affected != 1:
                raise AdapterError(
                    "ROWCOUNT_MISMATCH",
                    f"Expected @@ROWCOUNT = 1, got {affected}; transaction rolled back.",
                    details={"record_id": rec_id, "tracking_no": track_no, "rowcount": affected},
                )

            after_row = _read_tracking_row_sql(cur, rec_id, track_no)
            if after_row is None:
                raise AdapterError(
                    "POST_UPDATE_READ_FAILED",
                    "Row disappeared after UPDATE; transaction rolled back.",
                )

            bottom_after = after_row["bottom_half"]
            before_subset = {c: bottom_before.get(c) for c in update_pairs}
            after_subset = {c: bottom_after.get(c) for c in update_pairs}
            diff_list = [
                {"column": c, "before": bottom_before.get(c), "after": bottom_after.get(c)}
                for c in update_pairs
            ]

            audit_warning = ""
            audit_written = False
            if commit:
                conn.commit()
                committed = True
                audit_res = _qms_sql.append_qms_audit_log(
                    audit_path,
                    {
                        "timestamp": datetime.now(UTC).isoformat(),
                        "action": "qms_tracking_write",
                        "mode": mode,
                        "oa_instance_id": oa_instance_id,
                        "tracking_no": track_no,
                        "record_id": rec_id,
                        "operator": operator,
                        "caller": payload.get("caller") or {},
                        "note": note,
                        "allow_overwrite": allow_overwrite,
                        "sections": payload.get("sections") or [],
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

            out_payload: dict[str, Any] = {
                "ok": True,
                "action": "write",
                "mode": "commit" if commit else "dry_run",
                "committed": commit,
                "audit_log_written": audit_written,
                "tracking_no": track_no,
                "record_id": rec_id,
                "rowcount": affected,
                "before": before_subset,
                "after": after_subset,
                "before_row": before_row,
                "after_row": after_row,
                "diff": diff_list,
                "audit_log": audit_path if commit else "",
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
    raise AdapterError("QMS_SQL_ERROR", "Exhausted deadlock retry attempts during tracking write.")


def lookup_tracking_rows(
    tracking_no: str,
    *,
    record_id: int | None = None,
    connector: Callable[..., Any] | None = None,
    db_config: Any = None,
) -> list[dict[str, Any]]:
    if _should_use_python_tracking_backend(connector):
        cfg = _resolve_tracking_pytds_config(db_config)
        return _invoke_sql_lookup_tracking(
            cfg,
            tracking_no,
            record_id=record_id,
            connector=connector,
        )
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
    overwrite_before: dict[str, Any] | None = None,
    sections: list[dict[str, Any]],
    updates: dict[str, Any],
    commit: bool,
    connector: Callable[..., Any] | None = None,
    db_config: Any = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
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
    if allow_overwrite and overwrite_before is not None:
        payload["overwrite_before"] = overwrite_before

    if _should_use_python_tracking_backend(connector):
        cfg = _resolve_tracking_pytds_config(db_config)
        audit_path = _resolve_tracking_pytds_audit_path()
        return _invoke_sql_write_tracking(
            cfg,
            payload,
            commit=commit,
            audit_path=audit_path,
            connector=connector,
        )

    script = _ps_exec_script()
    if not script.exists():
        raise AdapterError("QMS_SCRIPT_MISSING", f"qms_tracking_exec.ps1 not found at {script}")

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
    raw_bottom = target_row.get("bottom_half")
    bottom: dict[str, Any] = raw_bottom if isinstance(raw_bottom, dict) else target_row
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


def _merge_row_with_updates(row: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = dict(row)
    raw_bottom = row.get("bottom_half")
    bottom: dict[str, Any] = dict(raw_bottom) if isinstance(raw_bottom, dict) else {}
    for col, val in updates.items():
        bottom[col] = val
    merged["bottom_half"] = bottom
    return merged


def _has_col(bottom: dict[str, Any], col: str) -> bool:
    val = bottom.get(col)
    return val is not None and str(val).strip() != ""


def _is_section_done(sec_key: str, bottom: dict[str, Any]) -> bool:
    """Require key signer/date/opinion fields rather than loose any() presence."""
    if sec_key == "warehouse_issue":
        return _has_col(bottom, "发料员") and _has_col(bottom, "仓库日期")
    if sec_key == "workshop_track":
        return _has_col(bottom, "车间负责人") and _has_col(bottom, "制造日期")
    if sec_key == "outsource_track":
        return _has_col(bottom, "外包跟踪结果") and (
            _has_col(bottom, "外包单位") or _has_col(bottom, "外包日期") or _has_col(bottom, "外包流水号")
        )
    if sec_key == "iqc_review":
        return _has_col(bottom, "部品部") and (_has_col(bottom, "部品日期") or _has_col(bottom, "部品审核"))
    if sec_key == "qa_verify":
        return _has_col(bottom, "质管部") and (_has_col(bottom, "质管日期") or _has_col(bottom, "质管部意见"))
    if sec_key == "tech_review":
        return _has_col(bottom, "技术部") and _has_col(bottom, "技术日期")
    if sec_key == "quality_director_approval":
        return _has_col(bottom, "副总审批")
    if sec_key == "applicant_opinion":
        return _has_col(bottom, "申请部门意见")
    spec = SECTION_SPECS[sec_key]
    check_cols = spec.completion_cols or spec.columns
    return all(_has_col(bottom, col) for col in check_cols)


def compute_relay_status(
    row: dict[str, Any],
    signers_map: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, Any]:
    """Compute per-section sign-off completion and next relay signer from a tracking row."""
    smap = get_section_signers() if signers_map is None else signers_map
    raw_bottom = row.get("bottom_half")
    bottom: dict[str, Any] = raw_bottom if isinstance(raw_bottom, dict) else row

    completed_sections: list[str] = []
    completed_details: list[dict[str, Any]] = []
    remaining_required: list[dict[str, Any]] = []
    optional_pending: list[dict[str, Any]] = []

    for sec_key, spec in SECTION_SPECS.items():
        is_done = _is_section_done(sec_key, bottom)
        item = {
            "section": sec_key,
            "label": spec.label,
            "signers": list(smap.get(sec_key, spec.default_signers)),
        }
        if is_done:
            completed_sections.append(sec_key)
            completed_details.append(item)
        elif spec.required_for_oa:
            remaining_required.append(item)
        else:
            optional_pending.append(item)

    return {
        "completed_sections": completed_sections,
        "completed_details": completed_details,
        "remaining_required_sections": remaining_required,
        "optional_pending_sections": optional_pending,
        "next_section": remaining_required[0] if remaining_required else None,
        "all_required_signed": len(remaining_required) == 0,
    }


def _archive_output_dir() -> Path:
    return _shared_resolve_qms_state_path(
        "tracking-archive",
        env_override="NUVO_QMS_TRACKING_ARCHIVE_DIR",
        subdir="exports",
    )


def _edge_exe_path() -> str:
    explicit = str(os.environ.get("NUVO_EDGE_EXE") or "").strip()
    if explicit:
        return explicit
    for cand in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if Path(cand).exists():
            return cand
    return r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def _format_section_heading(
    num: str,
    sec_key: str,
    signers_map: dict[str, tuple[str, ...]],
    suffix: str = "",
    *,
    include_signers: bool = True,
) -> str:
    spec = SECTION_SPECS[sec_key]
    label = "质管部（QA）" if sec_key == "qa_verify" else spec.label
    parts: list[str] = []
    if include_signers:
        names = signers_map.get(sec_key, spec.default_signers)
        if names:
            parts.append("/".join(names))
    if suffix:
        parts.append(suffix)
    bracket = f"（{'，'.join(parts)}）" if parts else ""
    return html.escape(f"{num}、{label}{bracket}")


def render_tracking_archive_html(
    row: dict[str, Any],
    *,
    audit_meta: dict[str, Any] | None = None,
    relay_status: dict[str, Any] | None = None,
    signers_map: dict[str, tuple[str, ...]] | None = None,
) -> str:
    """Render an A4 NK-QR-16-03 archival/draft HTML page from a NUVOSQL tracking row."""
    smap = get_section_signers() if signers_map is None else signers_map
    rstatus = compute_relay_status(row, smap) if relay_status is None else relay_status
    is_final_archive = bool(rstatus.get("all_required_signed"))
    raw_bottom = row.get("bottom_half")
    bottom: dict[str, Any] = raw_bottom if isinstance(raw_bottom, dict) else {}

    def _val(key: str) -> str:
        raw = bottom.get(key) if key in bottom else row.get(key)
        if raw is None:
            return ""
        text = str(raw).strip()
        return html.escape(text).replace("\r\n", "<br>").replace("\n", "<br>")

    meta = audit_meta or {}
    generated_at = html.escape(str(meta.get("generated_at") or datetime.now(UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")))
    operator = html.escape(str(meta.get("operator") or ""))
    write_mode = html.escape(str(meta.get("write_mode") or ("电子会签存档" if is_final_archive else "草稿预览")))
    oa_id = html.escape(str(meta.get("oa_instance_id") or ""))
    oa_part = f" | OA单号：{oa_id}" if oa_id else ""

    if is_final_archive:
        doc_badge = "表单编号：NK-QR-16-03（钉钉实名电子会签存档件）"
        draft_banner = ""
        footer_statement = (
            "<strong>电子会签归档声明：</strong>本存档件由钉钉实名接力会签写库系统自动生成，"
            "依据公司审批口径替代纸质手签用于 ISO 质量体系归档。"
        )
    else:
        rem = rstatus.get("remaining_required_sections") or []
        rem_text = html.escape("、".join(f"{item['label']}({'/'.join(item.get('signers') or [])})" for item in rem) or "未知环节")
        doc_badge = "表单编号：NK-QR-16-03（草稿预览件 — 会签未完成）"
        draft_banner = (
            f'<div class="draft-banner">草稿预览 — 会签未完成（待签：{rem_text}），不可用于正式 ISO 归档</div>'
        )
        footer_statement = (
            f"<strong>草稿提示：</strong>本单尚有必填环节未完成签核（{rem_text}），仅作核对预览，"
            "不可替代纸质手签用于正式 ISO 归档。"
        )

    h1 = _format_section_heading("一", "warehouse_issue", smap)
    h2 = _format_section_heading("二", "workshop_track", smap)
    h3 = _format_section_heading("三", "outsource_track", smap, "可选")
    h4 = _format_section_heading("四", "iqc_review", smap)
    h5 = _format_section_heading("五", "qa_verify", smap, include_signers=False)
    h6 = _format_section_heading("六", "tech_review", smap)
    h7 = _format_section_heading("七", "quality_director_approval", smap)
    h8 = _format_section_heading("八", "applicant_opinion", smap, "可选")
    qa_signer_parts = [p for p in (_val("质管部"), _val("质管日期")) if p]
    qa_signer_display = " / ".join(qa_signer_parts)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>原材料质量跟踪单 {_val("跟踪单号")}</title>
<style>
  @page {{ size: A4 portrait; margin: 10mm 12mm; }}
  body {{ font-family: "Microsoft YaHei", "SimSun", sans-serif; font-size: 11px; color: #111; margin: 0; }}
  .doc-head {{ display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 4px; }}
  .doc-title {{ text-align: center; font-size: 17px; font-weight: 700; letter-spacing: 2px; margin: 2px 0 6px; }}
  .sub-meta {{ font-size: 10px; color: #333; }}
  .draft-banner {{ border: 1.5px solid #b91c1c; background: #fef2f2; color: #991b1b; padding: 5px 8px; margin-bottom: 6px; font-weight: 700; text-align: center; }}
  table {{ width: 100%; border-collapse: collapse; table-layout: fixed; margin-bottom: 6px; }}
  th, td {{ border: 1px solid #333; padding: 4px 6px; vertical-align: top; overflow-wrap: anywhere; line-height: 1.4; }}
  th {{ background: #f2f4f7; font-weight: 700; text-align: left; width: 13%; }}
  .sec-hd {{ background: #e6ebf2; font-weight: 700; font-size: 11.5px; text-align: left; }}
  .footer {{ border: 1px dashed #666; background: #fafafa; padding: 6px 8px; font-size: 10px; color: #222; line-height: 1.5; }}
</style>
</head>
<body>
  <div class="doc-head">
    <div class="sub-meta">{doc_badge}</div>
    <div class="sub-meta">记录 ID：{_val("ID")} &nbsp;|&nbsp; 跟踪单号：<strong>{_val("跟踪单号")}</strong></div>
  </div>
  <div class="doc-title">原材料质量跟踪单</div>
  {draft_banner}

  <table>
    <tr>
      <th>供应商名称</th><td colspan="3">{_val("供应商名称")}</td>
      <th>开单部门/人</th><td>{_val("开单部门")} / {_val("开单人")}</td>
    </tr>
    <tr>
      <th>物料编码</th><td>{_val("物料编码")}</td>
      <th>物料名称</th><td>{_val("物料名称")}</td>
      <th>型号规格</th><td>{_val("型号规格")}</td>
    </tr>
    <tr>
      <th>分类 / 属性</th><td>{_val("分类")} / {_val("跟踪属性")}</td>
      <th>到货数量</th><td>{_val("到货数量")}</td>
      <th>计划用料 / 计划员</th><td>{_val("计划用料")} / {_val("计划员")}</td>
    </tr>
    <tr>
      <th>检验日期 / 检验员</th><td>{_val("检验日期")} / {_val("检验员")}</td>
      <th>检验结果 / RoHS</th><td>{_val("检验结果")} / {_val("RoHS结论")}</td>
      <th>上线意见 / 部品经理</th><td>{_val("上线意见")} / {_val("部品经理")}</td>
    </tr>
    <tr>
      <th>部品检验意见</th><td colspan="5">{_val("部品意见")}</td>
    </tr>
    <tr>
      <th>跟踪要求</th><td colspan="2">{_val("跟踪要求")}</td>
      <th>安全件确认 / 备注</th><td colspan="2">{_val("安全件确认")} {_val("备注")}</td>
    </tr>
  </table>

  <table>
    <tr><td class="sec-hd" colspan="6">{h1}</td></tr>
    <tr>
      <th>料单流水号</th><td>{_val("料单流水号")}</td>
      <th>实发数</th><td>{_val("实发数")}</td>
      <th>发料员 / 仓库 / 日期</th><td>{_val("发料员")} / {_val("仓库")} / {_val("仓库日期")}</td>
    </tr>

    <tr><td class="sec-hd" colspan="6">{h2}</td></tr>
    <tr>
      <th>跟踪日期</th><td>{_val("跟踪日期")}</td>
      <th>跟踪数量 / 不良数</th><td>{_val("跟踪数量")} / {_val("不良数")}</td>
      <th>产品序号</th><td>{_val("产品序号")}</td>
    </tr>
    <tr>
      <th>车间负责人</th><td colspan="2">{_val("车间负责人")}</td>
      <th>制造部 / 日期</th><td colspan="2">{_val("制造部")} / {_val("制造日期")}</td>
    </tr>

    <tr><td class="sec-hd" colspan="6">{h3}</td></tr>
    <tr>
      <th>外包流水号 / 单位</th><td>{_val("外包流水号")} / {_val("外包单位")}</td>
      <th>外包数量 / 不良数</th><td>{_val("外包跟踪数量")} / {_val("外包不良数")}</td>
      <th>外包日期</th><td>{_val("外包日期")}</td>
    </tr>
    <tr>
      <th>外包跟踪结果</th><td colspan="5">{_val("外包跟踪结果")}</td>
    </tr>

    <tr><td class="sec-hd" colspan="6">{h4}</td></tr>
    <tr>
      <th>部品审核意见</th><td colspan="3">{_val("部品审核")}</td>
      <th>下批试用性质</th><td>{_val("下批试用性质")}</td>
    </tr>
    <tr>
      <th>部品部 / 日期</th><td colspan="5">{_val("部品部")} / {_val("部品日期")}</td>
    </tr>

    <tr><td class="sec-hd" colspan="6">{h5}</td></tr>
    <tr>
      <th>使用订单号</th><td>{_val("使用订单号")}</td>
      <th>整机型号</th><td>{_val("整机型号")}</td>
      <th>试用结果</th><td>{_val("试用结果")}</td>
    </tr>
    <tr>
      <th style="vertical-align: middle;">质管部</th><td colspan="5">
        <div style="min-height: 36px; display: flex; flex-direction: column; justify-content: space-between; gap: 6px;">
          <div>整机检验确认：{_val("质管部意见")}</div>
          <div style="text-align: right; white-space: nowrap;">QA 检验员/日期：{qa_signer_display}</div>
        </div>
      </td>
    </tr>

    <tr><td class="sec-hd" colspan="6">{h6}</td></tr>
    <tr>
      <th>技术部意见</th><td colspan="3">{_val("技术部意见")}</td>
      <th>技术部 / 日期</th><td>{_val("技术部")} / {_val("技术日期")}</td>
    </tr>

    <tr><td class="sec-hd" colspan="6">{h7}</td></tr>
    <tr>
      <th>质量总监批准意见</th><td colspan="5">{_val("副总审批")}</td>
    </tr>

    <tr><td class="sec-hd" colspan="6">{h8}</td></tr>
    <tr>
      <th>申请部门意见</th><td colspan="5">{_val("申请部门意见")}</td>
    </tr>
  </table>

  <div class="footer">
    {footer_statement}<br>
    归档生成时间：{generated_at} | 触发人：{operator} | 模式：{write_mode}{oa_part}
  </div>
</body>
</html>
"""


def render_html_to_pdf(html_content: str, pdf_path: Path) -> Path:
    """Render HTML string to A4 PDF via Microsoft Edge headless with an isolated profile."""
    edge_exe = _edge_exe_path()
    if not Path(edge_exe).exists():
        raise AdapterError("ARCHIVE_RENDER_ERROR", f"Edge executable not found for PDF rendering: {edge_exe}")
    abs_pdf = pdf_path.resolve()
    abs_pdf.parent.mkdir(parents=True, exist_ok=True)

    tmp_html: Path | None = None
    tmp_profile: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".html",
            prefix="nuvo_trk_arch_",
            dir=str(abs_pdf.parent),
            delete=False,
        ) as fh:
            fh.write(html_content)
            tmp_html = Path(fh.name)
        tmp_profile = Path(tempfile.mkdtemp(prefix="nuvo_edge_prof_"))

        cmd = [
            edge_exe,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-pdf-header-footer",
            f"--user-data-dir={tmp_profile}",
            f"--print-to-pdf={abs_pdf}",
            tmp_html.resolve().as_uri(),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=25, shell=False, check=False)
        if proc.returncode != 0 or not abs_pdf.exists() or abs_pdf.stat().st_size == 0:
            err_msg = _decode_ps_bytes(proc.stderr) or _decode_ps_bytes(proc.stdout)
            raise AdapterError(
                "ARCHIVE_RENDER_ERROR",
                f"Edge PDF render failed (rc={proc.returncode}): {err_msg[:300]}",
            )
        return abs_pdf
    finally:
        if tmp_html is not None:
            try:
                tmp_html.unlink(missing_ok=True)
            except OSError:
                pass
        if tmp_profile is not None:
            shutil.rmtree(tmp_profile, ignore_errors=True)


def build_archive_pdf_path(tracking_no: str, record_id: int) -> Path:
    safe_no = re.sub(r"[^A-Za-z0-9_.-]+", "_", tracking_no).strip("_") or "tracking"
    stamp = datetime.now(UTC).astimezone().strftime("%Y%m%d_%H%M%S")
    return _archive_output_dir() / f"{safe_no}-ID{record_id}-{stamp}.pdf"


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    action = str(req.get("action") or "").strip()
    raw_args = req.get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    raw_caller = req.get("caller")
    caller: dict[str, Any] = raw_caller if isinstance(raw_caller, dict) else {}

    operator = resolve_qms_account(caller)

    if action == "lookup":
        tracking_no = _validate_tracking_no(args.get("tracking_no"))
        record_id = _validate_record_id(args.get("record_id"))
        raw_render = args.get("render_archive_pdf", False)
        if not isinstance(raw_render, bool):
            raise AdapterError("INVALID_ARG", "render_archive_pdf must be a boolean")

        rows = lookup_tracking_rows(tracking_no, record_id=record_id)
        signers_map = get_section_signers()
        enriched_rows = [{**row, "relay_status": compute_relay_status(row, signers_map)} for row in rows]

        res: dict[str, Any] = {
            "ok": True,
            "action": "lookup",
            "operator": operator,
            "tracking_no": tracking_no,
            "row_count": len(enriched_rows),
            "requires_record_id": len(enriched_rows) > 1,
            "rows": enriched_rows,
        }
        if raw_render:
            import secrets as _secrets

            from adapters._tool_compat import (
                is_owner_caller as _is_owner,
                is_reparse_or_symlink as _is_reparse,
                validate_lane_dir as _validate_lane,
            )

            owner = _is_owner(caller)
            lane_dir, lane_err = _validate_lane(caller.get("lane_dir"))
            if lane_err:
                raise AdapterError("INVALID_LANE_DIR", f"非法的 lane_dir：{lane_err}")
            if lane_dir is None and not owner:
                raise AdapterError("MISSING_LANE_DIR", "非 owner 调用缺少合法 lane_dir，拒绝渲染并归档追踪单 PDF。")

            target = _select_target_row(enriched_rows, tracking_no=tracking_no, record_id=record_id)
            rec_id = int(target["ID"])
            target_relay = target["relay_status"]
            html_str = render_tracking_archive_html(
                target,
                audit_meta={"operator": operator},
                relay_status=target_relay,
                signers_map=signers_map,
            )
            pdf_path = render_html_to_pdf(html_str, build_archive_pdf_path(tracking_no, rec_id))
            exposed_pdf_path = pdf_path
            if lane_dir is not None:
                lane_exports = lane_dir / "exports"
                if _is_reparse(lane_exports):
                    raise AdapterError("INVALID_LANE_DIR", "lane exports 目录不能是符号链接或重解析点。")
                lane_exports.mkdir(parents=True, exist_ok=True)
                lane_copy = lane_exports / pdf_path.name
                if lane_copy.exists() or lane_copy.is_symlink():
                    lane_copy = lane_exports / f"{pdf_path.stem}_{_secrets.token_hex(4)}{pdf_path.suffix}"
                if _is_reparse(lane_copy):
                    raise AdapterError("INVALID_LANE_DIR", "lane 预览目标不能是符号链接或重解析点。")
                tmp_copy = lane_exports / f".{lane_copy.name}.{_secrets.token_hex(4)}.tmp"
                try:
                    shutil.copy2(pdf_path, tmp_copy)
                    os.replace(tmp_copy, lane_copy)
                except OSError as exc:
                    with contextlib.suppress(OSError):
                        tmp_copy.unlink(missing_ok=True)
                    raise AdapterError("EXPORT_COPY_FAILED", f"复制归档 PDF 到会话目录失败：{exc}") from exc
                exposed_pdf_path = lane_copy
                if owner:
                    res["archive_original_pdf_path"] = str(pdf_path)
            res["archive_pdf_path"] = str(exposed_pdf_path)
            res["archive_is_draft"] = not bool(target_relay["all_required_signed"])
            if target_relay["all_required_signed"]:
                res["next_action_hint"] = (
                    f"正式 ISO 归档 PDF 已生成：{exposed_pdf_path}。"
                    "若为本次完签首次归档或用户明确要求补打，请使用打印功能（先用 printers 确认可用的 A4 办公或品管打印机、避开条码/标签机，再用 print_file 打印 1 份存档）并反馈物理机位；"
                    "若打印失败，请告知用户切换其他可用 A4 打印机或交付该 PDF 手动打印。"
                )
            else:
                res["next_action_hint"] = (
                    f"草稿预览 PDF 已生成：{exposed_pdf_path}（会签尚未完成，不可作正式 ISO 归档，仅限核对预览）。"
                )
        return res

    if action == "parse_oa":
        raw_form_values = args.get("form_values")
        res = parse_oa_records(
            oa_instance_id=str(args.get("oa_instance_id") or ""),
            operation_records=args.get("operation_records"),
            form_values=raw_form_values if isinstance(raw_form_values, dict) else None,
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
        if mode == "oa_sync":
            verify_oa_sync_instance(
                oa_instance_id,
                sections,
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

        # Compute pre-write relay status & projected completion transition so preview_token
        # binds exact sign-off completion transition + overwrite old values (anti-TOCTOU).
        before_relay_pre = compute_relay_status(target_row, signers_map)
        projected_relay = compute_relay_status(_merge_row_with_updates(target_row, updates), signers_map)
        completes_all_required_plan = bool(
            not before_relay_pre["all_required_signed"]
            and projected_relay["all_required_signed"]
        )
        raw_target_bottom = target_row.get("bottom_half")
        target_bottom: dict[str, Any] = raw_target_bottom if isinstance(raw_target_bottom, dict) else target_row
        overwrite_before = {col: target_bottom.get(col) for col in updates} if allow_overwrite else None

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
                completes_all_required=completes_all_required_plan,
                overwrite_before=overwrite_before,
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
            overwrite_before=overwrite_before,
            sections=sections,
            updates=updates,
            commit=commit,
        )

        before_row_tx = (
            exec_res["before_row"]
            if isinstance(exec_res.get("before_row"), dict)
            else target_row
        )
        after_row = (
            exec_res["after_row"]
            if isinstance(exec_res.get("after_row"), dict)
            else _merge_row_with_updates(before_row_tx, updates)
        )
        before_relay_tx = compute_relay_status(before_row_tx, signers_map)
        relay_status_tx = compute_relay_status(after_row, signers_map)
        just_completed_tx = bool(
            not before_relay_tx["all_required_signed"]
            and relay_status_tx["all_required_signed"]
        )
        # Keep dry-run output fields and preview_token bound to the same pre-tx snapshot;
        # commit output uses the Serializable transaction's actual before/after rows.
        relay_status = relay_status_tx if commit else projected_relay
        just_completed_all_required = just_completed_tx if commit else completes_all_required_plan

        if not commit:
            if just_completed_all_required:
                next_action_hint = (
                    "预演通过。本次提交后 6 个必填环节将全部完签；请待用户确认后传 preview_token + note 正式落库，"
                    "落库后再调用 qms_tracking_lookup(render_archive_pdf=true) 生成归档 PDF 并使用打印功能（printers / print_file）打印 1 份存档。"
                )
            elif relay_status.get("next_section"):
                nxt = relay_status["next_section"]
                nxt_signers = "/".join(nxt.get("signers") or []) or "对应责任人"
                next_action_hint = (
                    f"预演通过。待用户确认后传 preview_token + note 正式落库；落库后下一棒为 {nxt['label']}（{nxt_signers}）。"
                )
            else:
                next_action_hint = "预演通过。待用户确认后传 preview_token + note 正式落库。"
        elif just_completed_all_required:
            next_action_hint = (
                f"全流程 6 个必填会签已全部落库完成（跟踪单号 {tracking_no}，ID={resolved_record_id}）。"
                f"请按存档口径执行两步：(1) 调用 qms_tracking_lookup(tracking_no='{tracking_no}', record_id={resolved_record_id}, render_archive_pdf=true) 生成正式 NK-QR-16-03 A4 归档 PDF；"
                "(2) 调用打印功能（先用 printers 确认可用 A4 办公/品管打印机、避开条码/标签机，再用 print_file 打印 1 份存档）并向用户反馈物理机位。"
                "若导出或打印失败，请明确告知用户数据库签核已成功落库，尝试切换其他可用 A4 打印机或将归档 PDF 交付给用户手动打印。"
            )
        elif before_relay_tx["all_required_signed"]:
            next_action_hint = (
                "已正式落库（本单此前已完签，无需重复自动归档打印；如用户要求补打，可调用 "
                f"qms_tracking_lookup(tracking_no='{tracking_no}', record_id={resolved_record_id}, render_archive_pdf=true) 后使用打印功能）。"
            )
        elif relay_status.get("next_section"):
            nxt = relay_status["next_section"]
            nxt_signers = "/".join(nxt.get("signers") or []) or "对应责任人"
            next_action_hint = (
                f"已正式落库。下一棒待签：{nxt['label']}（{nxt_signers}），请提醒当前用户或私聊催签下一棒责任人。"
            )
        else:
            next_action_hint = "已正式落库。"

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
            "relay_status": relay_status,
            "just_completed_all_required": just_completed_all_required,
            "next_action_hint": next_action_hint,
            "audit_log": exec_res.get("audit_log", ""),
            "status_hint": (
                "已正式落库（Serializable 事务提交，已写入 tracking-write-audit.jsonl 审计日志）"
                if commit
                else "预演通过（SQL 事务已 ROLLBACK，未落库）"
            ),
        }
        if exec_res.get("audit_warning"):
            result["audit_warning"] = str(exec_res["audit_warning"])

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
                completes_all_required=completes_all_required_plan,
                overwrite_before=overwrite_before,
            )
            result["preview_token"] = preview_token
            result["preview_expires_at"] = exp_ts
            return result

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
