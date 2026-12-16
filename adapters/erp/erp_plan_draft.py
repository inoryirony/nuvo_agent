#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter for ERP 010601 计划录入 (kc_ddjh) Draft-Only write.

Writes unapproved production/order plan draft lines (`status='新单'`) into SKSoft ERP
`kc_ddjh` via `erp.ps1 plan-new`, under the caller's own verified ERP operator session.

Protocol:
  - `--describe`: print JSON `{"tools": [...]}` for ToolGatewayServer auto-discovery.
  - stdin -> stdout: read one JSON request injected by Pulsar ToolGatewayServer
    (`tool`, `action`, `service`, `arguments`, `caller`) and print one JSON result.

Security invariants:
  1. Caller identity (`caller.account` / `caller.accounts.erp`) comes strictly from the
     verified PULSAR_CAP_TOKEN minted by Pulsar; arguments can never override it.
  2. Requires explicit per-database mapping (e.g. `{"newnuvo": "clj", "hangka": "clj"}`).
  3. Runs under the caller's own ERP operator session (`erp-bridge.ps1 ensure` -> `erp.ps1`),
     enforcing live `xt_yhqx` menu `010601` (`qx=1 AND ks=1`) in the target database.
  4. Hardcoded draft-only semantics: `status='新单'`, `wcsl=0`, `wcrq=NULL`, `is_sfybj='n'`,
     `input_man=<session yhmc>`, `input_date=GETDATE()`, `custom1..5=NULL` (never approves
     via `010602` and never generates `kc_mrp` via `010604`).
  5. Pre-flight verification (single atomic UNION ALL query with mandatory DONE sentinel):
     - Every `item_no` must exist in `jc_itemdata` (`item_source` auto-populated from master).
     - No duplicate `item_no` inside the batch and no existing `(order_no, item_no)` in `kc_ddjh`.
     - Every string field is strictly checked for CP936 (GBK) encodability, forbidden syntax,
       control characters, and column byte width.
  6. Two-phase write closure: `commit=false` executes live pre-flight + real SQL `BEGIN TRAN ...
     ROLLBACK` dry-run via `erp.ps1 plan-new` and mints a short-lived HMAC `preview_token`
     (`pplan.*`, 300s TTL) bound to caller + database + operator + exact canonical payload +
     pre-flight state snapshot (item master statuses/sources & existing order lines).
     `commit=true` requires that token (single-use, file-locked atomic replay guard), rejects
     same-turn `dry_run -> commit` (`mint_run_id == commit_run_id`), and transmits `note`
     inside Base64 UTF-8 JSON to eliminate Windows PowerShell CLI encoding/argument injection.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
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

SERVICE_NAME = "erp_plan"
MENU_CDBH = "010601"
ALLOWED_DATABASES = frozenset({"newnuvo", "nuvo", "maixu", "hangka"})
DEFAULT_DATABASE = "newnuvo"
PREVIEW_PREFIX = "pplan"
PREVIEW_TTL_SEC = 300
MAX_ITEMS_PER_CALL = 50
MAX_QTY = Decimal("1000000")
MAX_PRICE = Decimal("100000000")
MAX_MONEY = Decimal("1000000000000")  # 1e12, safely within SQL Server decimal(18,2)
MAX_B64_CHARS = 24000  # Keep well below Windows CreateProcess 32,767-char CLI ceiling

# Exact SQL Server 2000 CP936 column byte widths on dbo.kc_ddjh
MAX_BYTES_ORDER_NO = 20
MAX_BYTES_ITEM_NO = 40
MAX_BYTES_CLIENT_NO = 10
MAX_BYTES_CLIENT_NAME = 80
MAX_BYTES_XSGJ = 40
MAX_BYTES_SCDW = 20
MAX_BYTES_REMARK = 200
MAX_BYTES_ORDER_MT = 100
MAX_BYTES_NOTE = 200

_TOP_LEVEL_ARG_KEYS = frozenset(
    {
        "database",
        "order_no",
        "jhrq",
        "xsgj",
        "client_no",
        "client_name",
        "scdw",
        "items",
        "commit",
        "preview_token",
        "note",
    }
)

_SAFE_BH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,23}$")
_SAFE_ITEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,39}$")
_SAFE_CLIENT_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,9}$")
_FORBIDDEN_CHARS = frozenset({"'", '"', "`", "$", "\\", ";", "~"})
_FORBIDDEN_SUBSTRINGS = ("--", "/*", "*/")
_ERROR_LINE_PREFIXES = ("[err", "[fail", "[reject", "[deny", "[denied")

_ITEM_SENTINEL = "NUVO_PLAN_ITEM~"
_EXIST_SENTINEL = "NUVO_PLAN_EXIST~"
_PREFLIGHT_DONE_SENTINEL = "NUVO_PLAN_PREFLIGHT_DONE~END"
_ROW_SENTINEL = "NUVO_PLAN_ROW~"
_SENTINEL_END = "END"


@dataclass(frozen=True)
class PlanLine:
    item_no: str
    scsl: Decimal
    price: Decimal
    xs_money: Decimal
    remark: str
    order_mt: str


@dataclass(frozen=True)
class ItemMasterInfo:
    item_no: str
    item_name: str
    xhgg: str
    item_source: str
    unit: str
    item_status: str


@dataclass(frozen=True)
class ExistingOrderLine:
    order_no: str
    item_no: str
    scsl: str
    jhrq: str
    status: str


@dataclass(frozen=True)
class VerifiedInsertedRow:
    order_no: str
    item_no: str
    item_source: str
    scsl: str
    jhrq: str
    status: str
    input_man: str


@dataclass
class AdapterError(Exception):
    code: str
    message: str
    details: dict[str, Any] | None = None

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "erp_plan_draft",
                "action": "erp_plan_draft",
                "lock": "erp_plan_draft",
                "dry_run_when": {"commit": False},
                "description": (
                    "在 SKSoft ERP「计划录入（010601 / kc_ddjh）」中录入订单产品计划草稿（仅写状态为「新单」的未审核草稿，"
                    "不触发 010602 计划审核，也不生成 010604 物料需求计划 kc_mrp）。"
                    "支持同一订单号下一次原子批量录入多行产品（1~50行），自动从 jc_itemdata 校验料号并回填 item_source。"
                    "严格两段式提交：必须先调用 commit=false 执行实时干跑预演（含 ERP 010601 权限校验、料号/重单校验及真实 SQL 回滚试插），"
                    "拿到 preview_token 并向用户逐行核对确认后，再于新一轮对话携带 preview_token 和 note 调用 commit=true 正式落库"
                    "（同一轮对话内禁止连续干跑并提交）。操作员与制单人恒取当前登录人 ERP 实名，禁止代录或绕过确认。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "database": {
                            "type": "string",
                            "enum": ["newnuvo", "nuvo", "maixu", "hangka"],
                            "default": "newnuvo",
                            "description": "目标 ERP 账套，默认 newnuvo（杭州罗孚）。",
                        },
                        "order_no": {
                            "type": "string",
                            "description": "订单号（必填，CP936 编码不超过 20 字节，如 PO.P026A09009、PO.211537-泰）。",
                        },
                        "jhrq": {
                            "type": "string",
                            "description": "交货日期 YYYY-MM-DD（必填，如 2027-01-11）。",
                        },
                        "xsgj": {
                            "type": "string",
                            "description": "可选：销售国家（如 英国、美国、澳大利亚，不超过 40 字节）。不确定时留空并向用户确认，严禁按币种臆测。",
                        },
                        "client_no": {
                            "type": "string",
                            "description": "可选：客户编号（通常留空，不超过 10 字节）。",
                        },
                        "client_name": {
                            "type": "string",
                            "description": "可选：客户名称（通常留空，不超过 80 字节）。",
                        },
                        "scdw": {
                            "type": "string",
                            "description": "可选：生产单位（通常留空，不超过 20 字节）。",
                        },
                        "items": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 50,
                            "description": "产品计划明细行（同单号下 item_no 不可重复，最多 50 行）。",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "item_no": {
                                        "type": "string",
                                        "description": "产品编号（须存在于 ERP jc_itemdata，如 02WB12V161AQ）。",
                                    },
                                    "scsl": {
                                        "type": "number",
                                        "exclusiveMinimum": 0,
                                        "description": "生产数量（必须 > 0，最多 2 位小数，不允许静默舍入）。",
                                    },
                                    "price": {
                                        "type": "number",
                                        "minimum": 0,
                                        "description": "可选：单价（默认 0，最多 4 位小数；如填写则自动计算 xs_money = scsl * price）。",
                                    },
                                    "remark": {
                                        "type": "string",
                                        "description": "可选：行备注（CP936 不超过 200 字节，不含分号/SQL注释符）。",
                                    },
                                    "order_mt": {
                                        "type": "string",
                                        "description": "可选：客户订单号/唛头（CP936 不超过 100 字节）。",
                                    },
                                },
                                "required": ["item_no", "scsl"],
                                "additionalProperties": False,
                            },
                        },
                        "commit": {
                            "type": "boolean",
                            "default": False,
                            "description": "false=干跑预演并回滚（默认）；true=正式写入 kc_ddjh 新单草稿（必须显式传 false 做干跑）。",
                        },
                        "preview_token": {
                            "type": "string",
                            "description": "commit=true 必填：干跑预演返回的 pplan.* 一次性令牌。",
                        },
                        "note": {
                            "type": "string",
                            "description": "commit=true 必填：用户明确确认后的审计备注（至少 4 字符、CP936 不超 200 字节，写入 write-log.jsonl）。",
                        },
                    },
                    "required": ["order_no", "jhrq", "items"],
                    "additionalProperties": False,
                },
            }
        ]
    }


def _erp_root() -> Path:
    return Path(os.environ.get("NUVO_ERP_ROOT") or r"D:\work\sksoft-erp")


def _powershell_bin() -> str:
    return str(os.environ.get("NUVO_POWERSHELL_BIN") or "powershell.exe").strip() or "powershell.exe"


def _used_token_store_path() -> Path:
    explicit = str(os.environ.get("NUVO_PLAN_TOKEN_STORE") or "").strip()
    if explicit:
        return Path(explicit)
    return _erp_root() / "sessions" / ".used-plan-preview-tokens.json"


def _mint_store_path() -> Path:
    used = _used_token_store_path()
    return used.with_name(used.stem + ".minted.json")


def _token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _check_token_not_already_used(token: str, *, store_path: Path) -> None:
    """Fast-fail read-only check before calling ERP so replayed tokens report PREVIEW_ALREADY_USED immediately."""
    data = _read_json_dict(store_path)
    used_map = data.get("used") if isinstance(data.get("used"), dict) else data
    if not isinstance(used_map, dict):
        return
    if token in used_map or _token_fingerprint(token) in used_map:
        raise AdapterError(
            "PREVIEW_ALREADY_USED",
            "preview_token has already been consumed; run a fresh dry-run (commit=false) before committing again.",
        )


def _record_minted_run_id(token: str, run_id: str, exp_ts: int, *, now_ts: int | None = None) -> None:
    if not run_id:
        return
    path = _mint_store_path()
    now = int(time.time()) if now_ts is None else int(now_ts)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = _read_json_dict(path)
        cleaned = {
            k: v
            for k, v in existing.items()
            if isinstance(v, dict) and int(v.get("exp") or 0) + 3600 >= now
        }
        cleaned[_token_fingerprint(token)] = {"run_id": run_id, "exp": int(exp_ts)}
        tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(cleaned, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        # Best-effort atomic sidecar; fail-closed checks below still enforce HMAC + replay store
        pass


def _assert_not_same_turn_commit(token: str, caller: dict[str, Any]) -> None:
    commit_run_id = str(caller.get("run_id") or "").strip()
    if not commit_run_id:
        return
    existing = _read_json_dict(_mint_store_path())
    rec = existing.get(_token_fingerprint(token))
    if isinstance(rec, dict):
        mint_run_id = str(rec.get("run_id") or "").strip()
        if mint_run_id and mint_run_id == commit_run_id:
            raise AdapterError(
                "SAME_TURN_COMMIT_FORBIDDEN",
                "Dry-run preview (commit=false) and formal commit (commit=true) cannot run in the same turn; "
                "show the preview table to the user and wait for explicit confirmation in a new turn.",
                details={"run_id": commit_run_id},
            )


def resolve_database(raw: Any) -> str:
    if raw is None:
        return DEFAULT_DATABASE
    if not isinstance(raw, str):
        raise AdapterError("INVALID_DATABASE", f"Database must be a string, got {type(raw).__name__}: {raw!r}")
    db = raw.strip().lower()
    if not db:
        return DEFAULT_DATABASE
    if db not in ALLOWED_DATABASES:
        raise AdapterError(
            "INVALID_DATABASE",
            f"Unsupported database {db!r}; allowed: {', '.join(sorted(ALLOWED_DATABASES))}",
        )
    return db


def resolve_erp_bh(caller: dict[str, Any], database: str) -> str:
    """Resolve the caller's ERP operator code for `database` strictly from gateway-verified claims."""
    account = caller.get("account")
    if account is None and isinstance(caller.get("accounts"), dict):
        account = caller["accounts"].get("erp")
    bh = ""
    if isinstance(account, dict):
        lowered: dict[str, str] = {}
        for k, v in account.items():
            if not isinstance(k, str) or not k.strip():
                continue
            if v is None:
                continue
            if not isinstance(v, str):
                raise AdapterError(
                    "INVALID_ERP_ACCOUNT",
                    f"ERP account mapping for {k!r} must be a string, got {type(v).__name__}.",
                )
            val = v.strip()
            if val:
                lowered[k.strip().lower()] = val
        bh = lowered.get(database) or lowered.get("*") or ""
    elif isinstance(account, str) and account.strip():
        raise AdapterError(
            "AMBIGUOUS_ACCOUNT_BINDING",
            'ERP account binding must be an explicit per-database object (e.g. {"newnuvo": "op"}).',
            details={"database": database, "principal": caller.get("principal")},
        )
    if not bh:
        raise AdapterError(
            "UNBOUND_ERP_ACCOUNT",
            f"Current user ({caller.get('principal') or 'unknown'}) has no ERP operator bound for database {database!r}.",
            details={"database": database, "principal": caller.get("principal")},
        )
    if not _SAFE_BH_RE.match(bh) or ".." in bh:
        raise AdapterError("INVALID_ERP_ACCOUNT", f"Invalid bound ERP operator code {bh!r}")
    return bh


def _check_cp936_bytes(name: str, text: str, max_bytes: int) -> str:
    try:
        encoded = text.encode("gbk")
    except UnicodeEncodeError as exc:
        raise AdapterError(
            "INVALID_ENCODING",
            f"{name} contains characters not supported by ERP SQL Server CP936/GBK encoding: {text!r}",
        ) from exc
    if len(encoded) > max_bytes:
        raise AdapterError(
            "FIELD_TOO_LONG",
            f"{name} exceeds ERP column limit of {max_bytes} GBK bytes (got {len(encoded)} bytes): {text!r}",
            details={"field": name, "max_bytes": max_bytes, "actual_bytes": len(encoded)},
        )
    return text


def _check_safe_text_chars(name: str, s: str) -> None:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        raise AdapterError("INVALID_ARG", f"{name} contains forbidden control characters.")
    if any(ch in _FORBIDDEN_CHARS for ch in s):
        raise AdapterError("INVALID_ARG", f"{name} contains forbidden characters (quotes/semicolon/tilde/backslash/dollar).")
    if any(sub in s for sub in _FORBIDDEN_SUBSTRINGS):
        raise AdapterError("INVALID_ARG", f"{name} contains forbidden SQL comment token (--, /*, or */).")


def _validate_order_no(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", "order_no is required and must be a string.")
    s = raw.strip()
    if not s:
        raise AdapterError("INVALID_ARG", "order_no cannot be empty.")
    if s.startswith("-"):
        raise AdapterError("INVALID_ARG", f"order_no cannot start with '-': {s!r}")
    if ".." in s:
        raise AdapterError("INVALID_ARG", f"order_no cannot contain '..': {s!r}")
    _check_safe_text_chars("order_no", s)
    return _check_cp936_bytes("order_no", s, MAX_BYTES_ORDER_NO)


def _validate_date(name: str, raw: Any) -> date:
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{name} is required (YYYY-MM-DD).")
    s = raw.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise AdapterError("INVALID_ARG", f"{name} must be YYYY-MM-DD, got {raw!r}.")
    try:
        parsed = date.fromisoformat(s)
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", f"{name} is not a valid calendar date: {raw!r}.") from exc
    if not (1990 <= parsed.year <= 2099):
        raise AdapterError("INVALID_ARG", f"{name} year out of range (1990..2099): {parsed.year}.")
    return parsed


def _validate_optional_text(name: str, raw: Any, *, max_bytes: int) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{name} must be a string.")
    s = raw.strip()
    if not s:
        return ""
    _check_safe_text_chars(name, s)
    return _check_cp936_bytes(name, s, max_bytes)


def _validate_optional_client_no(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", "client_no must be a string.")
    s = raw.strip()
    if not s:
        return ""
    if ".." in s or not _SAFE_CLIENT_NO_RE.match(s):
        raise AdapterError("INVALID_ARG", f"Invalid client_no: {s!r}")
    return _check_cp936_bytes("client_no", s, MAX_BYTES_CLIENT_NO)


def _validate_note(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", "Formal commit requires a descriptive `note` (>= 4 characters).")
    s = raw.strip()
    if len(s) < 4:
        raise AdapterError("INVALID_ARG", "Formal commit requires a descriptive `note` (>= 4 characters).")
    if s.startswith("-"):
        raise AdapterError("INVALID_ARG", "note cannot start with '-'.")
    if ".." in s:
        raise AdapterError("INVALID_ARG", "note cannot contain '..'.")
    _check_safe_text_chars("note", s)
    return _check_cp936_bytes("note", s, MAX_BYTES_NOTE)


def _parse_decimal(name: str, raw: Any, *, allow_zero: bool, max_val: Decimal, scale: str) -> Decimal:
    if isinstance(raw, bool) or raw is None or isinstance(raw, (dict, list)):
        raise AdapterError("INVALID_ARG", f"{name} must be a number.")
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise AdapterError("INVALID_ARG", f"Invalid numeric value for {name}: {raw!r}") from exc
    if not val.is_finite():
        raise AdapterError("INVALID_ARG", f"{name} must be finite.")
    if allow_zero:
        if val < 0:
            raise AdapterError("INVALID_ARG", f"{name} cannot be negative: {val}")
    else:
        if val <= 0:
            raise AdapterError("INVALID_ARG", f"{name} must be > 0: {val}")
    if val > max_val:
        raise AdapterError("INVALID_ARG", f"{name} exceeds upper bound {max_val}: {val}")
    q = val.quantize(Decimal(scale), rounding=ROUND_HALF_UP)
    if val != q:
        raise AdapterError(
            "INVALID_ARG",
            f"{name} has excess decimal precision (allowed scale {scale}, got {val}); refusing silent rounding.",
        )
    if not allow_zero and q <= 0:
        raise AdapterError("INVALID_ARG", f"{name} is below minimum unit {scale}: {val}")
    return q


def _format_dec(val: Decimal) -> str:
    s = format(val, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _parse_items(raw: Any) -> list[PlanLine]:
    if not isinstance(raw, list) or not raw:
        raise AdapterError("INVALID_ARG", "items must be a non-empty list.")
    if len(raw) > MAX_ITEMS_PER_CALL:
        raise AdapterError("INVALID_ARG", f"Too many items ({len(raw)} > {MAX_ITEMS_PER_CALL}).")
    lines: list[PlanLine] = []
    seen_upper: set[str] = set()
    for idx, entry in enumerate(raw, 1):
        if not isinstance(entry, dict):
            raise AdapterError("INVALID_ARG", f"items[{idx}] must be an object.")
        allowed_keys = {"item_no", "scsl", "price", "remark", "order_mt"}
        extra = set(entry.keys()) - allowed_keys
        if extra:
            raise AdapterError("INVALID_ARG", f"items[{idx}] has unknown fields: {', '.join(sorted(extra))}")
        raw_code = entry.get("item_no")
        if not isinstance(raw_code, str):
            raise AdapterError("INVALID_ARG", f"items[{idx}].item_no is required and must be a string.")
        item_no = raw_code.strip().upper()
        if not item_no or ".." in item_no or not _SAFE_ITEM_RE.match(item_no):
            raise AdapterError("INVALID_ARG", f"items[{idx}].item_no is invalid: {raw_code!r}")
        _check_cp936_bytes(f"items[{idx}].item_no", item_no, MAX_BYTES_ITEM_NO)
        if item_no in seen_upper:
            raise AdapterError(
                "DUPLICATE_ITEM_IN_BATCH",
                f"Duplicate item_no {item_no!r} in items (kc_ddjh primary key is order_no + item_no).",
                details={"item_no": item_no},
            )
        seen_upper.add(item_no)
        scsl = _parse_decimal(f"items[{idx}].scsl", entry.get("scsl"), allow_zero=False, max_val=MAX_QTY, scale="0.01")
        if entry.get("price") is None or entry.get("price") == "":
            price = Decimal("0.0000")
        else:
            price = _parse_decimal(
                f"items[{idx}].price", entry.get("price"), allow_zero=True, max_val=MAX_PRICE, scale="0.0001"
            )
        xs_money = (scsl * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if price > 0 else Decimal("0.00")
        if xs_money > MAX_MONEY:
            raise AdapterError(
                "INVALID_ARG",
                f"items[{idx}] line amount xs_money={xs_money} exceeds upper bound {MAX_MONEY}.",
            )
        remark = _validate_optional_text(f"items[{idx}].remark", entry.get("remark"), max_bytes=MAX_BYTES_REMARK)
        order_mt = _validate_optional_text(f"items[{idx}].order_mt", entry.get("order_mt"), max_bytes=MAX_BYTES_ORDER_MT)
        lines.append(
            PlanLine(
                item_no=item_no,
                scsl=scsl,
                price=price,
                xs_money=xs_money,
                remark=remark,
                order_mt=order_mt,
            )
        )
    return lines


def _sql_ascii_expr(text: str) -> str:
    """Encode any Unicode string as a 100% 7-bit ASCII T-SQL expression using NCHAR(...) for non-ASCII chars."""
    if not text:
        return "''"
    parts: list[str] = []
    buf: list[str] = []

    def _flush() -> None:
        if buf:
            escaped = "".join(buf).replace("'", "''")
            parts.append(f"'{escaped}'")
            buf.clear()

    for ch in text:
        code = ord(ch)
        if 32 <= code <= 126:
            buf.append(ch)
        else:
            _flush()
            parts.append(f"NCHAR({code})")
    _flush()
    return "+".join(parts)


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
    return proc.returncode, _shared_decode_ps_bytes(proc.stdout), _shared_decode_ps_bytes(proc.stderr)


def ensure_session(bh: str, database: str) -> Path:
    root = _erp_root()
    bridge = root / "erp-bridge.ps1"
    if not bridge.exists():
        raise AdapterError("ERP_BRIDGE_MISSING", f"erp-bridge.ps1 not found at {bridge}")
    rc, out, err = run_powershell(bridge, ["ensure", "-Bh", bh, "-Database", database], timeout_sec=30.0)
    if rc != 0:
        raise AdapterError(
            "ERP_SESSION_ERROR",
            f"Failed to ensure ERP session for {bh}@{database}: {(err or out).strip()[:300]}",
        )
    safe_bh = re.sub(r"[^A-Za-z0-9._-]", "_", bh)
    session_file = root / "sessions" / f"erp-{safe_bh}-{database}.json"
    if not session_file.exists():
        raise AdapterError("ERP_SESSION_MISSING", f"Session file not created: {session_file.name}")
    return session_file


def _sql_clean_text(col: str, *, max_len: int | None = None) -> str:
    expr = f"REPLACE(REPLACE(REPLACE(RTRIM(ISNULL({col},'')),'~',' '),CHAR(13),' '),CHAR(10),' ')"
    if max_len is not None:
        return f"LEFT({expr},{max_len})"
    return expr


def _normalize_confusable_order_no(order_no: str) -> str:
    """Fold visually confusable Latin/digit chars (O<->0, I/L<->1) for duplicate-order detection."""
    s = order_no.strip().upper()
    return s.replace("O", "0").replace("I", "1").replace("L", "1")


def _build_preflight_sql(order_no: str, item_nos: list[str]) -> str:
    """Single read-only UNION ALL SQL returning item masters, existing/similar order lines, and DONE sentinel."""
    quoted = ",".join(f"'{code}'" for code in item_nos)
    ord_expr = _sql_ascii_expr(order_no)
    norm_order = _normalize_confusable_order_no(order_no)
    has_confusable = any(ch in order_no.upper() for ch in ("0", "O", "1", "I", "L"))
    if has_confusable:
        norm_ord_expr = _sql_ascii_expr(norm_order)
        norm_col = (
            "REPLACE(REPLACE(REPLACE(UPPER(RTRIM(ISNULL(order_no,''))),'O','0'),'I','1'),'L','1')"
        )
        exist_where = (
            f"RTRIM(order_no) = {ord_expr} "
            f"OR (LEN(RTRIM(ISNULL(order_no,''))) = {len(order_no)} "
            f"AND {norm_col} = {norm_ord_expr} AND UPPER(RTRIM(item_no)) IN ({quoted}))"
        )
    else:
        exist_where = f"RTRIM(order_no) = {ord_expr}"
    return (
        "SELECT 'NUVO_PLAN_ITEM~' + UPPER(RTRIM(item_no)) + '~' + "
        f"{_sql_clean_text('item_name', max_len=40)} + '~' + "
        f"{_sql_clean_text('xhgg', max_len=40)} + '~' + "
        f"{_sql_clean_text('item_source', max_len=20)} + '~' + "
        f"{_sql_clean_text('unit', max_len=16)} + '~' + "
        f"{_sql_clean_text('item_status', max_len=20)} + '~END' AS row_text "
        f"FROM jc_itemdata WHERE UPPER(RTRIM(item_no)) IN ({quoted}) "
        "UNION ALL "
        "SELECT 'NUVO_PLAN_EXIST~' + "
        f"{_sql_clean_text('order_no', max_len=20)} + '~' + "
        "UPPER(RTRIM(item_no)) + '~' + "
        "CAST(ISNULL(scsl,0) AS varchar(30)) + '~' + "
        "ISNULL(CONVERT(varchar(10), jhrq, 120), '') + '~' + "
        f"{_sql_clean_text('status', max_len=16)} + '~END' AS row_text "
        f"FROM kc_ddjh WHERE {exist_where} "
        "UNION ALL "
        f"SELECT '{_PREFLIGHT_DONE_SENTINEL}' AS row_text"
    )


def _check_stream_errors(stdout: str, stderr: str, *, error_code: str) -> None:
    for raw_line in (*stdout.splitlines(), *stderr.splitlines()):
        text = raw_line.strip()
        if not text:
            continue
        low = text.lower()
        if low.startswith(("[denied", "[deny")):
            raise AdapterError("ERP_PERMISSION_DENIED", text[:300])
        if low.startswith(_ERROR_LINE_PREFIXES) or low.startswith("msg ") or "sqlexception" in low:
            raise AdapterError(error_code, text[:300])


def parse_preflight_output(
    stdout: str,
    item_nos: list[str],
    *,
    stderr: str = "",
) -> tuple[dict[str, ItemMasterInfo], list[ExistingOrderLine]]:
    _check_stream_errors(stdout, stderr, error_code="ERP_QUERY_ERROR")
    items: dict[str, ItemMasterInfo] = {}
    existing: list[ExistingOrderLine] = []
    saw_done = False

    for line in stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        if _PREFLIGHT_DONE_SENTINEL in text:
            saw_done = True
            continue
        if _ITEM_SENTINEL in text:
            payload = text[text.index(_ITEM_SENTINEL) :]
            parts = payload.split("~")
            if len(parts) != 8 or parts[0] != "NUVO_PLAN_ITEM" or parts[7] != _SENTINEL_END:
                raise AdapterError("ERP_PARSE_ERROR", f"Malformed item row from ERP: {payload[:140]!r}")
            code = parts[1].strip().upper()
            items[code] = ItemMasterInfo(
                item_no=code,
                item_name=parts[2].strip(),
                xhgg=parts[3].strip(),
                item_source=parts[4].strip(),
                unit=parts[5].strip(),
                item_status=parts[6].strip(),
            )
            continue
        if _EXIST_SENTINEL in text:
            payload = text[text.index(_EXIST_SENTINEL) :]
            parts = payload.split("~")
            if len(parts) != 7 or parts[0] != "NUVO_PLAN_EXIST" or parts[6] != _SENTINEL_END:
                raise AdapterError("ERP_PARSE_ERROR", f"Malformed existing-order row from ERP: {payload[:140]!r}")
            existing.append(
                ExistingOrderLine(
                    order_no=parts[1].strip(),
                    item_no=parts[2].strip().upper(),
                    scsl=parts[3].strip(),
                    jhrq=parts[4].strip(),
                    status=parts[5].strip(),
                )
            )

    if not saw_done:
        raise AdapterError(
            "ERP_QUERY_INCOMPLETE",
            f"Pre-flight query did not return completion sentinel {_PREFLIGHT_DONE_SENTINEL!r}: {stdout[:240]!r}",
        )

    missing = [code for code in item_nos if code not in items]
    if missing:
        raise AdapterError(
            "ITEM_NOT_FOUND",
            f"Item number(s) not found in ERP jc_itemdata master: {', '.join(missing)}",
            details={"missing_items": missing},
        )
    return items, existing


def parse_plan_new_output(
    stdout: str,
    *,
    expected_order_no: str,
    expected_jhrq: str,
    expected_scsl_by_item: dict[str, Decimal],
    committed: bool,
    stderr: str = "",
) -> list[VerifiedInsertedRow]:
    _check_stream_errors(stdout, stderr, error_code="ERP_WRITE_FAILED")
    rows: list[VerifiedInsertedRow] = []
    saw_committed = False
    saw_dry_run = False

    for line in stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        low = text.lower()
        if low == "[committed]" or low.startswith("[committed] "):
            saw_committed = True
            continue
        if low.startswith("[dry-run]"):
            saw_dry_run = True
            continue
        if _ROW_SENTINEL not in text:
            continue
        payload = text[text.index(_ROW_SENTINEL) :]
        parts = payload.split("~")
        if len(parts) != 9 or parts[0] != "NUVO_PLAN_ROW" or parts[8] != _SENTINEL_END:
            raise AdapterError("ERP_PARSE_ERROR", f"Malformed plan-new verify row: {payload[:140]!r}")
        rows.append(
            VerifiedInsertedRow(
                order_no=parts[1].strip(),
                item_no=parts[2].strip().upper(),
                item_source=parts[3].strip(),
                scsl=parts[4].strip(),
                jhrq=parts[5].strip(),
                status=parts[6].strip(),
                input_man=parts[7].strip(),
            )
        )

    if committed:
        if not saw_committed or saw_dry_run:
            raise AdapterError(
                "ERP_WRITE_UNCONFIRMED",
                f"Expected [committed] without [dry-run] marker; got stdout={stdout[:300]!r}",
            )
    else:
        if not saw_dry_run or saw_committed:
            raise AdapterError(
                "ERP_DRY_RUN_UNCONFIRMED",
                f"Expected [dry-run] without [committed] marker; got stdout={stdout[:300]!r}",
            )

    expected_count = len(expected_scsl_by_item)
    if len(rows) != expected_count:
        raise AdapterError(
            "ERP_ROW_COUNT_MISMATCH",
            f"Expected {expected_count} verified kc_ddjh rows, got {len(rows)}.",
            details={"expected": expected_count, "actual": len(rows)},
        )

    seen_items: set[str] = set()
    for row in rows:
        if row.status != "新单":
            raise AdapterError(
                "ERP_UNEXPECTED_STATUS",
                f"Inserted row {row.order_no}/{row.item_no} had unexpected status {row.status!r} (expected '新单').",
            )
        if row.order_no != expected_order_no:
            raise AdapterError(
                "ERP_VERIFY_MISMATCH",
                f"Verified row order_no {row.order_no!r} != expected {expected_order_no!r}.",
            )
        if row.jhrq != expected_jhrq:
            raise AdapterError(
                "ERP_VERIFY_MISMATCH",
                f"Verified row {row.item_no} jhrq {row.jhrq!r} != expected {expected_jhrq!r}.",
            )
        if not row.input_man:
            raise AdapterError(
                "ERP_VERIFY_MISMATCH",
                f"Verified row {row.item_no} returned empty input_man.",
            )
        if row.item_no not in expected_scsl_by_item or row.item_no in seen_items:
            raise AdapterError(
                "ERP_VERIFY_MISMATCH",
                f"Verified row item_no {row.item_no!r} does not match expected batch items.",
            )
        seen_items.add(row.item_no)
        try:
            actual_qty = Decimal(row.scsl)
        except InvalidOperation as exc:
            raise AdapterError("ERP_PARSE_ERROR", f"Invalid verified scsl {row.scsl!r} for {row.item_no}") from exc
        if actual_qty != expected_scsl_by_item[row.item_no]:
            raise AdapterError(
                "ERP_VERIFY_MISMATCH",
                f"Verified row {row.item_no} scsl {actual_qty} != expected {expected_scsl_by_item[row.item_no]}.",
            )
    return rows


def query_preflight(
    session_file: Path,
    database: str,
    order_no: str,
    item_nos: list[str],
) -> tuple[dict[str, ItemMasterInfo], list[ExistingOrderLine]]:
    erp_ps1 = _erp_root() / "erp.ps1"
    if not erp_ps1.exists():
        raise AdapterError("ERP_SCRIPT_MISSING", f"erp.ps1 not found at {erp_ps1}")

    sql = _build_preflight_sql(order_no, item_nos)
    rc, out, err = run_powershell(
        erp_ps1,
        ["query", "-Sql", sql, "-Database", database, "-SessionFile", str(session_file)],
        timeout_sec=30.0,
    )
    if rc != 0:
        raise AdapterError("ERP_QUERY_ERROR", f"ERP pre-flight query failed (rc={rc}): {(err or out).strip()[:300]}")
    return parse_preflight_output(out, item_nos, stderr=err)


def encode_plan_payload_b64(payload: dict[str, Any]) -> str:
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    b64 = base64.b64encode(raw_json).decode("ascii")
    if len(b64) > MAX_B64_CHARS:
        raise AdapterError(
            "PAYLOAD_TOO_LARGE",
            f"Encoded payload ({len(b64)} chars) exceeds safe Windows command-line limit ({MAX_B64_CHARS}); "
            "please split the order into smaller batches.",
            details={"encoded_chars": len(b64), "limit": MAX_B64_CHARS},
        )
    return b64


def run_plan_new(
    session_file: Path,
    database: str,
    payload: dict[str, Any],
    *,
    commit: bool,
    note: str = "",
) -> list[VerifiedInsertedRow]:
    erp_ps1 = _erp_root() / "erp.ps1"
    if not erp_ps1.exists():
        raise AdapterError("ERP_SCRIPT_MISSING", f"erp.ps1 not found at {erp_ps1}")

    wire_payload = dict(payload)
    if commit:
        wire_payload["note"] = note
    b64 = encode_plan_payload_b64(wire_payload)
    args = [
        "plan-new",
        "-Database",
        database,
        "-SessionFile",
        str(session_file),
        "-PlanJsonB64",
        b64,
    ]
    if commit:
        args.append("-Commit")
    rc, out, err = run_powershell(erp_ps1, args, timeout_sec=45.0)
    combined = "\n".join(part for part in (out.strip(), err.strip()) if part)
    if rc != 0:
        low_comb = combined.lower()
        if "[denied" in low_comb or "[deny" in low_comb:
            raise AdapterError("ERP_PERMISSION_DENIED", combined[:400])
        raise AdapterError("ERP_WRITE_FAILED", f"erp.ps1 plan-new failed (rc={rc}): {combined[:400]}")

    expected_scsl = {str(it["item_no"]).upper(): Decimal(str(it["scsl"])) for it in payload["items"]}
    return parse_plan_new_output(
        out,
        expected_order_no=str(payload["order_no"]),
        expected_jhrq=str(payload["jhrq"]),
        expected_scsl_by_item=expected_scsl,
        committed=commit,
        stderr=err,
    )


def _canonical_token_payload(
    *,
    caller: dict[str, Any],
    database: str,
    bh: str,
    order_no: str,
    jhrq: str,
    xsgj: str,
    client_no: str,
    client_name: str,
    scdw: str,
    lines: list[PlanLine],
    item_map: dict[str, ItemMasterInfo],
    existing_order_lines: list[ExistingOrderLine],
) -> dict[str, Any]:
    return {
        "service": SERVICE_NAME,
        "action": "draft",
        "principal": str(caller.get("principal") or ""),
        "contact_id": str(caller.get("contact_id") or ""),
        "database": database,
        "bh": bh,
        "order_no": order_no,
        "jhrq": jhrq,
        "xsgj": xsgj,
        "client_no": client_no,
        "client_name": client_name,
        "scdw": scdw,
        "items": [
            {
                "item_no": ln.item_no,
                "scsl": _format_dec(ln.scsl),
                "price": _format_dec(ln.price),
                "xs_money": _format_dec(ln.xs_money),
                "remark": ln.remark,
                "order_mt": ln.order_mt,
                "item_source": item_map[ln.item_no].item_source,
                "item_status": item_map[ln.item_no].item_status,
            }
            for ln in lines
        ],
        "existing_order_sig": sorted(
            f"{r.order_no}:{r.item_no}:{r.scsl}:{r.jhrq}:{r.status}" for r in existing_order_lines
        ),
    }


def handle_request(
    req: dict[str, Any],
    *,
    ensure_session_fn: Callable[[str, str], Path] | None = None,
    query_preflight_fn: Callable[[Path, str, str, list[str]], tuple[dict[str, ItemMasterInfo], list[ExistingOrderLine]]]
    | None = None,
    run_plan_new_fn: Callable[..., list[VerifiedInsertedRow]] | None = None,
    today_fn: Callable[[], date] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    action = str(req.get("action") or req.get("tool") or "").strip()
    if action in {
        "erp_plan_draft",
        "mcp__erp__erp_plan_draft",
        "mcp__erp_plan__erp_plan_draft",
        "mcp__erp_plan__draft",
    }:
        action = "draft"
    if action != "draft":
        raise AdapterError("UNKNOWN_ACTION", f"Unsupported action {action!r}")

    args = req.get("arguments")
    if not isinstance(args, dict):
        raise AdapterError("INVALID_ARG", "arguments must be an object.")
    unknown_top = set(args.keys()) - _TOP_LEVEL_ARG_KEYS
    if unknown_top:
        raise AdapterError("INVALID_ARG", f"Unknown top-level argument(s): {', '.join(sorted(unknown_top))}")
    caller = req.get("caller")
    if not isinstance(caller, dict):
        raise AdapterError("MISSING_CALLER", "Gateway caller context is required.")

    raw_commit = args.get("commit", False)
    if not isinstance(raw_commit, bool):
        raise AdapterError("INVALID_ARG", "commit must be a boolean (true or false).")
    commit = raw_commit

    database = resolve_database(args.get("database"))
    bh = resolve_erp_bh(caller, database)
    order_no = _validate_order_no(args.get("order_no"))
    jhrq_date = _validate_date("jhrq", args.get("jhrq"))
    jhrq = jhrq_date.isoformat()
    xsgj = _validate_optional_text("xsgj", args.get("xsgj"), max_bytes=MAX_BYTES_XSGJ)
    client_no = _validate_optional_client_no(args.get("client_no"))
    client_name = _validate_optional_text("client_name", args.get("client_name"), max_bytes=MAX_BYTES_CLIENT_NAME)
    scdw = _validate_optional_text("scdw", args.get("scdw"), max_bytes=MAX_BYTES_SCDW)
    lines = _parse_items(args.get("items"))

    token = str(args.get("preview_token") or "").strip()
    note = ""
    if commit:
        note = _validate_note(args.get("note"))
        if not token:
            raise AdapterError(
                "PREVIEW_REQUIRED",
                "Formal commit requires preview_token from a commit=false dry-run with identical parameters.",
            )
        # Fast-fail before hitting ERP: validate HMAC header, same-turn guard, and replay store
        _shared_verify_preview_header(
            token,
            expected_prefix=PREVIEW_PREFIX,
            now_ts=now_ts,
            error_cls=AdapterError,
        )
        _assert_not_same_turn_commit(token, caller)
        _check_token_not_already_used(token, store_path=_used_token_store_path())

    ps_payload = {
        "order_no": order_no,
        "jhrq": jhrq,
        "xsgj": xsgj,
        "client_no": client_no,
        "client_name": client_name,
        "scdw": scdw,
        "items": [
            {
                "item_no": ln.item_no,
                "scsl": _format_dec(ln.scsl),
                "price": _format_dec(ln.price),
                "xs_money": _format_dec(ln.xs_money),
                "remark": ln.remark,
                "order_mt": ln.order_mt,
            }
            for ln in lines
        ],
    }
    # Fail-fast before hitting ERP if serialized payload exceeds safe Windows CLI length
    encode_plan_payload_b64({**ps_payload, "note": note} if commit else ps_payload)

    ensure_fn = ensure_session_fn or ensure_session
    preflight_fn = query_preflight_fn or query_preflight
    write_fn = run_plan_new_fn or run_plan_new
    today = (today_fn or date.today)()

    session_file = ensure_fn(bh, database)
    item_nos = [ln.item_no for ln in lines]
    item_map, all_existing_lines = preflight_fn(session_file, database, order_no, item_nos)
    exact_existing_lines = [r for r in all_existing_lines if r.order_no.strip().upper() == order_no.upper()]
    similar_existing_lines = [r for r in all_existing_lines if r.order_no.strip().upper() != order_no.upper()]

    existing_by_item = {row.item_no.upper(): row for row in exact_existing_lines}
    collisions = [
        {
            "order_no": existing_by_item[ln.item_no].order_no,
            "item_no": ln.item_no,
            "existing_scsl": existing_by_item[ln.item_no].scsl,
            "existing_jhrq": existing_by_item[ln.item_no].jhrq,
            "existing_status": existing_by_item[ln.item_no].status,
        }
        for ln in lines
        if ln.item_no in existing_by_item
    ]
    if collisions:
        raise AdapterError(
            "DUPLICATE_PLAN_LINE",
            f"kc_ddjh already contains {len(collisions)} line(s) for order_no {order_no!r}: "
            + ", ".join(c["item_no"] for c in collisions),
            details={"order_no": order_no, "collisions": collisions},
        )

    canonical = _canonical_token_payload(
        caller=caller,
        database=database,
        bh=bh,
        order_no=order_no,
        jhrq=jhrq,
        xsgj=xsgj,
        client_no=client_no,
        client_name=client_name,
        scdw=scdw,
        lines=lines,
        item_map=item_map,
        existing_order_lines=exact_existing_lines,
    )
    digest = _shared_payload_digest(canonical)

    warnings: list[str] = []
    if jhrq_date < today:
        warnings.append(f"交货日期 {jhrq} 早于当前日期 {today.isoformat()}，请再次核对。")
    elif (jhrq_date - today).days > 730:
        warnings.append(f"交货日期 {jhrq} 距今超过 2 年，请再次核对年份。")
    if not xsgj:
        warnings.append("销售国家 (xsgj) 当前留空，如需填写（如 英国/美国）请在正式提交前补齐。")
    if exact_existing_lines:
        warnings.append(
            f"ERP 中已存在同订单号 {order_no} 的 {len(exact_existing_lines)} 条其他物料计划，本次为该订单号追加新行。"
        )
    if similar_existing_lines:
        sim_orders = sorted({r.order_no for r in similar_existing_lines})
        if commit:
            warnings.append(
                f"【疑似重单留痕】ERP 中同时存在形似订单号 {', '.join(sim_orders)}（0/O 或 1/I/L 差异）的 "
                f"{len(similar_existing_lines)} 条同物料计划；本次已按用户确认正式写入 {order_no}。"
            )
        else:
            warnings.append(
                f"【疑似重单告警】ERP 中已存在形似订单号 {', '.join(sim_orders)}（0/O 或 1/I/L 差异）的 "
                f"{len(similar_existing_lines)} 条同物料计划！请务必先发给用户核对是否为同一张订单，确认无重复后再提交。"
            )
    for ln in lines:
        info = item_map[ln.item_no]
        if info.item_status and info.item_status != "在生产":
            warnings.append(f"物料 {ln.item_no}（{info.item_name}）当前状态为「{info.item_status}」，非「在生产」。")
        if not info.item_source:
            warnings.append(f"物料 {ln.item_no} 在 jc_itemdata 中 item_source 为空。")

    total_qty = sum((ln.scsl for ln in lines), Decimal("0"))
    total_money = sum((ln.xs_money for ln in lines), Decimal("0"))
    enriched_lines = [
        {
            "item_no": ln.item_no,
            "item_name": item_map[ln.item_no].item_name,
            "xhgg": item_map[ln.item_no].xhgg,
            "item_source": item_map[ln.item_no].item_source,
            "unit": item_map[ln.item_no].unit,
            "item_status": item_map[ln.item_no].item_status,
            "scsl": _format_dec(ln.scsl),
            "price": _format_dec(ln.price),
            "xs_money": _format_dec(ln.xs_money),
            "remark": ln.remark,
            "order_mt": ln.order_mt,
        }
        for ln in lines
    ]

    if not commit:
        verified_rows = write_fn(session_file, database, ps_payload, commit=False)
        preview_token, exp_ts = _shared_mint_preview_token(
            prefix=PREVIEW_PREFIX,
            digest=digest,
            ttl_sec=PREVIEW_TTL_SEC,
            now_ts=now_ts,
            error_cls=AdapterError,
        )
        _record_minted_run_id(preview_token, str(caller.get("run_id") or "").strip(), exp_ts, now_ts=now_ts)
        input_man = verified_rows[0].input_man if verified_rows else ""
        out: dict[str, Any] = {
            "ok": True,
            "action": "draft",
            "mode": "dry_run",
            "database": database,
            "menu_cdbh": MENU_CDBH,
            "operator_bh": bh,
            "input_man": input_man,
            "order_no": order_no,
            "jhrq": jhrq,
            "xsgj": xsgj,
            "client_no": client_no,
            "client_name": client_name,
            "scdw": scdw,
            "status": "新单",
            "total_lines": len(lines),
            "total_qty": _format_dec(total_qty),
            "total_money": _format_dec(total_money),
            "items": enriched_lines,
            "dry_run_verified": True,
            "preview_token": preview_token,
            "preview_expires_at": exp_ts,
            "status_hint": (
                "预演通过（已完成 ERP 010601 权限核验、料号/重单校验及真实 SQL 试插回滚，未正式落库）。"
                "请向用户完整展示订单号、交货日期、国家、每行物料编号/品名/规格/数量与「新单」状态（以及已有同单号计划行/告警），"
                "等待用户在新一轮对话明确确认后再凭 preview_token + note 调用 commit=true 正式写入。"
            ),
        }
        if exact_existing_lines:
            out["existing_order_lines"] = [
                {
                    "order_no": r.order_no,
                    "item_no": r.item_no,
                    "scsl": r.scsl,
                    "jhrq": r.jhrq,
                    "status": r.status,
                }
                for r in exact_existing_lines
            ]
        if similar_existing_lines:
            out["similar_order_lines"] = [
                {
                    "order_no": r.order_no,
                    "item_no": r.item_no,
                    "scsl": r.scsl,
                    "jhrq": r.jhrq,
                    "status": r.status,
                }
                for r in similar_existing_lines
            ]
        if warnings:
            out["warnings"] = warnings
        return out

    _shared_verify_and_consume_token(
        token,
        expected_prefix=PREVIEW_PREFIX,
        known_prefixes=(PREVIEW_PREFIX,),
        expected_digest=digest,
        store_path=_used_token_store_path(),
        now_ts=now_ts,
        error_cls=AdapterError,
    )
    verified_rows = write_fn(session_file, database, ps_payload, commit=True, note=note)
    input_man = verified_rows[0].input_man if verified_rows else ""
    res: dict[str, Any] = {
        "ok": True,
        "action": "draft",
        "mode": "committed",
        "database": database,
        "menu_cdbh": MENU_CDBH,
        "operator_bh": bh,
        "input_man": input_man,
        "order_no": order_no,
        "jhrq": jhrq,
        "xsgj": xsgj,
        "status": "新单",
        "inserted_count": len(verified_rows),
        "total_qty": _format_dec(total_qty),
        "total_money": _format_dec(total_money),
        "rows": [
            {
                "order_no": r.order_no,
                "item_no": r.item_no,
                "item_source": r.item_source,
                "scsl": r.scsl,
                "jhrq": r.jhrq,
                "status": r.status,
                "input_man": r.input_man,
            }
            for r in verified_rows
        ],
        "status_hint": (
            f"已正式写入 ERP 计划录入（010601 / kc_ddjh）共 {len(verified_rows)} 行，状态均为「新单」。"
            "后续 010602 计划审核及 010604 物料需求计划编制请在 ERP 桌面端按既有流程处理。"
        ),
    }
    if warnings:
        res["warnings"] = warnings
    return res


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
