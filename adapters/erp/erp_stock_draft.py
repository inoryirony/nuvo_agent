#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter for single-sided ERP warehouse stock drafts.

Supports safe single-sided receipt (`1xxx`) and issue (`2xxx`) drafts via SKSoft ERP
`erp.ps1 stock-new`, plus backward-compatible `stock_out_2001` and `check_stock`.

Protocol:
  - `--describe`: print JSON `{"tools": [...]}` for ToolGatewayServer auto-discovery.
  - stdin -> stdout: read one JSON request injected by Pulsar ToolGatewayServer
    (`tool`, `action`, `service`, `arguments`, `caller`) and print one JSON result.

Security invariants:
  1. Caller identity (`caller.account` / `caller.accounts`) comes strictly from the
     verified PULSAR_CAP_TOKEN minted by Pulsar; arguments can never override it.
  2. Requires explicit per-database mapping (e.g. `{"newnuvo": "zly"}` or `{"*": "op"}`)
     so no user accidentally gains cross-database access.
  3. All ERP write/draft calls (`stock_draft`, `stock_out_2001`, both dry-run and commit)
     execute under that caller's own ERP operator session (`erp-bridge.ps1 ensure` -> `erp.ps1`),
     so ERP's native `xt_yhqx` and protected-operator guardrails enforce per-event permissions.
     Pure read-only `check_stock` relies on gateway `erp_read` + `resolve_erp_bh` and runs
     `erp.ps1 query` (`Assert-ReadOnly`) directly without requiring a write session.
  4. Event allowlist is fail-closed: only the 11 verified single-sided events are ever
     allowed; dual-sided / transfer events (`1008`, `2008`, `1009`) and unknown codes are
     hard-forbidden even if listed in `NUVO_ERP_ALLOWED_EVENTS`.
  5. Pre-flight inventory check:
     - Outbound (`2xxx`): checks available stock (`kc_kczz.amount_now - unapproved outbound
       draft qty`) and hard-blocks shortages by default. For picking drafts (`2002`/`2003`/`2013`),
       callers may explicitly set `allow_shortage=true` (bound into `preview_token`) to create
       a full unapproved `新单` draft with shortages surfaced as warnings, matching SKSoft ERP
       desktop behavior (`011014` audit still gates posting).
     - Inbound (`1xxx`): verifies every `item_no` exists in `jc_itemdata` (fail loud on
       ghost SKU) and returns the current stock snapshot without blocking on low stock.
     Uses pure-ASCII `NCHAR(...)` and sentinel-framed output (`NUVO_STK~...~END`).
  6. Two-phase write closure: `commit=false` (dry-run) mints a short-lived HMAC
     `preview_token` bound to caller + `event_no` + `po_no` + exact order payload;
     `commit=true` MUST present that token (single-use, file-locked, atomic replay guard)
     plus a confirmation `note`.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._common import (  # noqa: E402
    PREVIEW_ERROR_CODE_MAP,
    PreviewTokenError,
    decode_ps_bytes as _shared_decode_ps_bytes,
    get_preview_secret as _shared_get_preview_secret,
    mint_adapter_preview_token as _shared_mint_preview_token,
    payload_digest as _shared_payload_digest,
    verify_and_consume_adapter_token as _shared_verify_and_consume_token,
    verify_token as _shared_verify_token,
)
from adapters._two_phase import (  # noqa: E402
    AdapterError,
    TwoPhaseGuard,
    require_dm_only,
    run_exec_cli,
)
from adapters.erp._erp_cli import (  # noqa: E402
    ALLOWED_DATABASES as _ALLOWED_DBS_TUPLE,
    DEFAULT_DATABASE,
    check_cp936_bytes,
    check_safe_text,
    ensure_session,
    erp_root as _erp_root,
    resolve_database,
    resolve_erp_bh,
    run_powershell,
    validate_bool,
    validate_note,
)

ALLOWED_DATABASES = frozenset(_ALLOWED_DBS_TUPLE)
DEFAULT_WAREHOUSE = "10"
DEFAULT_DEPT_NO = "0113"
PREVIEW_TTL_SEC = 300
MAX_QTY = Decimal("1000000")
MAX_PRICE = Decimal("100000000")
MAX_BYTES_ITEM_NO = 40
MAX_BYTES_TEXT_FIELD = 20
MAX_BYTES_LOCATION = 40
MAX_BYTES_NOTE = 200

# Strict allowlists: never allow leading '-' (blocks PowerShell parameter injection),
# never allow '..' or shell/SQL/ConvertFrom-Items delimiter characters.
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
_SAFE_SHORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$")
_SAFE_CLIENT_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,19}$")
_FORBIDDEN_TEXT_CHARS = frozenset({"'", '"', "`", "$", "\\", ";", ",", ":", "~"})
_SENTINEL_PREFIX = "NUVO_STK~"
_SENTINEL_SUFFIX = "END"

FORBIDDEN_EVENTS = frozenset({"1008", "2008", "1009"})
ALLOW_SHORTAGE_EVENTS = frozenset({"2002", "2003", "2013"})
# Outbound events whose already-drafted twin must block a second identical draft
# (cross-account: the check is content-based, not operator-based).
DUPLICATE_GUARD_EVENTS = frozenset({"2001", "2002", "2003", "2005", "2007", "2009", "2013"})
# Same-content repeats in the real ledger are same-day (60 days of 2002/01 history: 9 pairs at gap
# 0 days, zero at gap 1 day, and the only cross-day repeats were 18-26 days apart = genuinely new
# batches). Guard today + yesterday, never wider by default.
DEFAULT_DUP_WINDOW_DAYS = 2
DUP_DJ_WINDOW_DAYS = 30
_DUP_SENTINEL = "NUVO_DUP~"


def _approver_label() -> str:
    """Return configurable business approver role/name (`NUVO_STOCK_APPROVER_LABEL` or generic role)."""
    return str(os.environ.get("NUVO_STOCK_APPROVER_LABEL") or "").strip() or "业务审批负责人"


@dataclass(frozen=True)
class EventSpec:
    event_no: str
    direction: str  # "in" (1xxx receipt) or "out" (2xxx issue)
    name: str
    menu_no: str
    doc_prefix: str  # "s" for 1xxx receipts, "f" for 2xxx issues


SAFE_EVENTS: dict[str, EventSpec] = {
    "1002": EventSpec("1002", "in", "产成品入库", "011002", "s"),
    "1003": EventSpec("1003", "in", "半成品/车间入库", "011002", "s"),
    "1005": EventSpec("1005", "in", "其他/杂项入库", "011005", "s"),
    "1013": EventSpec("1013", "in", "委外/外协退料入库", "011004", "s"),
    "2001": EventSpec("2001", "out", "成品/销售出库", "011012", "f"),
    "2002": EventSpec("2002", "out", "车间生产领料出库", "011008", "f"),
    "2003": EventSpec("2003", "out", "车间生产补领料出库", "011009", "f"),
    "2005": EventSpec("2005", "out", "其他/杂项出库", "011013", "f"),
    "2007": EventSpec("2007", "out", "报废出库", "011013", "f"),
    "2009": EventSpec("2009", "out", "采购/来料退货出库", "011010", "f"),
    "2013": EventSpec("2013", "out", "外协加工领料出库", "011011", "f"),
}


@dataclass(frozen=True)
class StockLine:
    item_no: str
    qty: Decimal
    price: Decimal | None = None
    location: str = ""
    order_no: str = ""
    plan_xh: str = ""


@dataclass(frozen=True)
class StockSnapshot:
    item_no: str
    stock_now: Decimal
    pending_out: Decimal

    @property
    def available(self) -> Decimal:
        return self.stock_now - self.pending_out


def get_allowed_events() -> frozenset[str]:
    """Return the active runtime allowlist of safe single-sided event codes.

    When `NUVO_ERP_ALLOWED_EVENTS` is unset or empty, defaults to all 11 safe events.
    When set, strictly intersects with `SAFE_EVENTS` (never enables forbidden or unknown
    events, and never falls back to all 11 if the configured subset contains no safe events).
    """
    raw = os.environ.get("NUVO_ERP_ALLOWED_EVENTS")
    if raw is None or raw == "":
        return frozenset(SAFE_EVENTS.keys())
    requested = {part.strip() for part in raw.split(",") if part.strip()}
    return frozenset(ev for ev in requested if ev in SAFE_EVENTS and ev not in FORBIDDEN_EVENTS)


def resolve_event(raw: Any) -> EventSpec:
    if isinstance(raw, (bool, dict, list)) or raw is None:
        raise AdapterError(
            "EVENT_NOT_ALLOWED",
            f"Unsupported or missing ERP event_no: {raw!r}",
            details={"event_no": raw, "allowed_events": sorted(get_allowed_events())},
        )
    ev = str(raw).strip()
    if ev in FORBIDDEN_EVENTS:
        raise AdapterError(
            "EVENT_NOT_ALLOWED",
            f"Dual-sided / transfer event {ev!r} is strictly forbidden; only single-sided drafts are supported.",
            details={"event_no": ev, "allowed_events": sorted(get_allowed_events())},
        )
    spec = SAFE_EVENTS.get(ev)
    if spec is None:
        raise AdapterError(
            "EVENT_NOT_ALLOWED",
            f"Unsupported ERP event_no {ev!r}; allowed single-sided events: {', '.join(sorted(SAFE_EVENTS))}",
            details={"event_no": ev, "allowed_events": sorted(get_allowed_events())},
        )
    allowed = get_allowed_events()
    if ev not in allowed:
        raise AdapterError(
            "EVENT_NOT_ALLOWED",
            f"ERP event_no {ev!r} ({spec.name}) is disabled by NUVO_ERP_ALLOWED_EVENTS.",
            details={"event_no": ev, "allowed_events": sorted(allowed)},
        )
    return spec


def _items_schema() -> dict[str, Any]:
    return {
        "type": "array",
        "minItems": 1,
        "maxItems": 50,
        "items": {
            "type": "object",
            "properties": {
                "item_no": {"type": "string"},
                "qty": {"type": "number", "exclusiveMinimum": 0},
                "price": {"type": "number", "minimum": 0},
                "location": {"type": "string"},
                "order_no": {"type": "string"},
                "plan_xh": {"type": "string"},
            },
            "required": ["item_no", "qty"],
        },
    }


def _check_stock_tool_spec() -> dict[str, Any]:
    return {
        "name": "check_stock",
        "action": "check_stock",
        "lock": "erp_read",
        "description": (
            "Query real-time ERP warehouse inventory (on-hand, unapproved outbound draft qty, "
            "and available qty) for one or more item numbers under the caller's bound ERP account."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "database": {
                    "type": "string",
                    "enum": sorted(ALLOWED_DATABASES),
                    "default": DEFAULT_DATABASE,
                },
                "warehouse": {
                    "type": "string",
                    "description": "Warehouse code, e.g. '10' for finished goods.",
                    "default": DEFAULT_WAREHOUSE,
                },
                "items": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 50,
                },
            },
            "required": ["items"],
        },
    }


def _stock_out_2001_tool_spec() -> dict[str, Any]:
    return {
        "name": "stock_out_2001",
        "action": "stock_out_2001",
        "lock": "erp_stock_draft",
        "dry_run_when": {"commit": False},
        "description": (
            "Create an ERP 2001 finished-goods stock-out draft (status='新单', unapproved; "
            "never deducts stock automatically). Enforces real-time inventory check, ERP xt_yhqx "
            "menu 011012 permission check, and two-phase preview_token confirmation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "database": {
                    "type": "string",
                    "enum": sorted(ALLOWED_DATABASES),
                    "default": DEFAULT_DATABASE,
                },
                "warehouse": {"type": "string", "default": DEFAULT_WAREHOUSE},
                "dept_no": {"type": "string", "default": DEFAULT_DEPT_NO},
                "dj_no": {
                    "type": "string",
                    "description": "External document / export reference number.",
                },
                "by_man": {
                    "type": "string",
                    "description": "Handler / salesperson name (optional).",
                },
                "po_no": {
                    "type": "string",
                    "description": "Related order / PO reference number (optional).",
                },
                "items": _items_schema(),
                "commit": {
                    "type": "boolean",
                    "default": False,
                    "description": "False = dry-run returning preview_token; True = write draft.",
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
            "required": ["items"],
        },
    }


def _stock_draft_tool_spec() -> dict[str, Any]:
    event_desc = (
        "Single-sided ERP warehouse event code. "
        "Inbound receipts (1xxx): 1002=产成品入库, 1003=半成品/车间入库, 1005=其他/杂项入库, 1013=委外/外协退料入库. "
        "Outbound issues (2xxx; enforce real-time stock sufficiency by default, with optional "
        "allow_shortage=true on picking events 2002/2003/2013): "
        "2001=成品/销售出库, 2002=车间生产领料出库, 2003=车间生产补领料出库, "
        "2005=其他/杂项出库, 2007=报废出库, 2009=采购/来料退货出库, 2013=外协加工领料出库."
    )
    return {
        "name": "stock_draft",
        "action": "stock_draft",
        "lock": "erp_stock_draft",
        "dry_run_when": {"commit": False},
        "description": (
            "Create a single-sided ERP warehouse receipt (1xxx) or issue (2xxx) draft "
            "(status='新单', unapproved; never posts stock automatically). Verifies jc_itemdata "
            "items for all events, checks real-time available stock for 2xxx issues (hard-blocking "
            "shortages by default; picking events 2002/2003/2013 support allow_shortage=true to "
            "keep short items in a complete unapproved '新单' draft with explicit shortage warnings), "
            "for 2xxx issues it also refuses to draft a second identical document (same event, "
            "warehouse and line set, or same dj_no) while an identical 新单/审核 document from ANY "
            "account exists for today or yesterday (dj_no: last 30 days) - void the old doc first, "
            "never duplicate drafts, "
            "enforces ERP xt_yhqx menu permissions, and requires two-phase preview_token "
            "confirmation bound to event_no, warehouse, dept_no, client_no, po_no, allow_shortage, and order payload. "
            "When stock is insufficient, the employee must ask the business approver "
            "(业务审批负责人) for release (business approval, not an ERP menu permission)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "database": {
                    "type": "string",
                    "enum": sorted(ALLOWED_DATABASES),
                    "default": DEFAULT_DATABASE,
                },
                "event_no": {
                    "type": "string",
                    "enum": sorted(SAFE_EVENTS.keys()),
                    "description": event_desc,
                },
                "warehouse": {
                    "type": "string",
                    "description": "Target ERP warehouse code (required, e.g. '10').",
                },
                "dept_no": {
                    "type": "string",
                    "description": "Department code (optional).",
                },
                "client_no": {
                    "type": "string",
                    "description": (
                        "Outsourcing unit / supplier code in cg_supply_info (optional). "
                        "For 2013 outsourcing issue, 1013 outsourcing return, and 2009 purchase return, "
                        "the ERP UI labels this field '发生部门/外协单位' — pass client_no and leave dept_no empty "
                        "(e.g. '20093' for K车间, '00300' for 浙江纳睿科技有限公司)."
                    ),
                },
                "dj_no": {
                    "type": "string",
                    "description": "External document / reference number (optional).",
                },
                "by_man": {
                    "type": "string",
                    "description": "Handler / operator name (optional).",
                },
                "po_no": {
                    "type": "string",
                    "description": "Related order / purchase order / work order number (optional).",
                },
                "items": _items_schema(),
                "allow_shortage": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Optional (only permitted for picking events 2002/2003/2013). When true, "
                        "allows drafting a complete unapproved '新单' even if some items currently "
                        "have insufficient available stock, returning shortages as warnings instead "
                        "of blocking. Bound into preview_token."
                    ),
                },
                "commit": {
                    "type": "boolean",
                    "default": False,
                    "description": "False = dry-run returning preview_token; True = write draft.",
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
            "required": ["event_no", "warehouse", "items"],
        },
    }


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            _check_stock_tool_spec(),
            _stock_out_2001_tool_spec(),
            _stock_draft_tool_spec(),
        ]
    }


def _validate_short_code(name: str, raw: Any, default: str) -> str:
    if isinstance(raw, (bool, dict, list)):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {raw!r}")
    val = str(raw if raw is not None else default).strip()
    if not val or ".." in val or not _SAFE_SHORT_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {val!r}")
    return val


def _validate_optional_short_code(name: str, raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (bool, dict, list)):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {raw!r}")
    val = str(raw).strip()
    if not val:
        return ""
    if ".." in val or not _SAFE_SHORT_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {val!r}")
    return val


def _validate_optional_client_no(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"Invalid client_no: {raw!r}")
    val = raw.strip()
    if not val:
        return ""
    if not _SAFE_CLIENT_NO_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid client_no: {val!r}")
    return val


def _validate_item_code(raw: Any) -> str:
    if isinstance(raw, (bool, dict, list)):
        raise AdapterError("INVALID_ARG", f"Invalid item_no: {raw!r}")
    val = str(raw or "").strip().upper()
    if not val or ".." in val or not _SAFE_CODE_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid item_no: {raw!r}")
    return check_cp936_bytes("item_no", val, MAX_BYTES_ITEM_NO)


def _validate_optional_text(name: str, raw: Any, *, max_bytes: int = MAX_BYTES_TEXT_FIELD) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (bool, dict, list)):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {raw!r}")
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {raw!r}")
    val = raw.strip()
    if not val:
        return ""
    if val.startswith("-") or ".." in val:
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {val!r}")
    if any(ch in _FORBIDDEN_TEXT_CHARS for ch in val):
        raise AdapterError("INVALID_ARG", f"Forbidden character in {name}: {val!r}")
    check_safe_text(name, val)
    return check_cp936_bytes(name, val, max_bytes)


def _validate_note(raw: Any) -> str:
    if not isinstance(raw, str) or len(raw.strip()) < 4:
        raise AdapterError("CONFIRM_NOTE_REQUIRED", "Formal commit requires a clear confirmation note (4-200 chars).")
    return validate_note(raw, min_len=4, max_bytes=MAX_BYTES_NOTE)


def _parse_decimal(name: str, raw: Any, *, allow_zero: bool, max_val: Decimal) -> Decimal:
    if isinstance(raw, bool) or raw is None or isinstance(raw, (dict, list)):
        raise AdapterError("INVALID_ARG", f"{name} must be a number")
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise AdapterError("INVALID_ARG", f"Invalid decimal for {name}: {raw!r}") from exc
    if not dec.is_finite():
        raise AdapterError("INVALID_ARG", f"{name} must be finite")
    if allow_zero:
        if dec < 0:
            raise AdapterError("INVALID_ARG", f"{name} must be >= 0")
    else:
        if dec <= 0:
            raise AdapterError("INVALID_ARG", f"{name} must be > 0")
    if dec > max_val:
        raise AdapterError("INVALID_ARG", f"{name} exceeds upper bound {max_val}")
    q = dec.quantize(Decimal("0.0001"))
    if not allow_zero and q <= 0:
        raise AdapterError("INVALID_ARG", f"{name} is below minimum unit 0.0001")
    return q


def _format_dec(val: Decimal) -> str:
    norm = val.normalize()
    text = format(norm, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def parse_stock_lines(raw_items: Any) -> list[StockLine]:
    if not isinstance(raw_items, list) or not raw_items:
        raise AdapterError("INVALID_ARG", "items must be a non-empty list")
    if len(raw_items) > 50:
        raise AdapterError("INVALID_ARG", "items cannot exceed 50 lines per document")
    lines: list[StockLine] = []
    for idx, entry in enumerate(raw_items, start=1):
        if not isinstance(entry, dict):
            raise AdapterError("INVALID_ARG", f"items[{idx}] must be an object")
        item_no = _validate_item_code(entry.get("item_no"))
        qty = _parse_decimal(f"items[{idx}].qty", entry.get("qty"), allow_zero=False, max_val=MAX_QTY)
        price: Decimal | None = None
        if entry.get("price") is not None:
            price = _parse_decimal(f"items[{idx}].price", entry.get("price"), allow_zero=True, max_val=MAX_PRICE)
        location = _validate_optional_text(f"items[{idx}].location", entry.get("location"), max_bytes=MAX_BYTES_LOCATION)
        order_no = _validate_optional_text(f"items[{idx}].order_no", entry.get("order_no"), max_bytes=MAX_BYTES_TEXT_FIELD)
        plan_xh = _validate_optional_text(f"items[{idx}].plan_xh", entry.get("plan_xh"), max_bytes=MAX_BYTES_TEXT_FIELD)
        lines.append(
            StockLine(
                item_no=item_no,
                qty=qty,
                price=price,
                location=location,
                order_no=order_no,
                plan_xh=plan_xh,
            )
        )
    return lines


def format_items_arg(lines: list[StockLine]) -> str:
    """Format lines into `erp.ps1 stock-new -Items` syntax (`item:qty[:price[:loc[:order_no[:plan_xh]]]]`).

    Preserves empty price field (`""`) when `price is None` so ERP default pricing is never clobbered with `0`.
    """
    parts: list[str] = []
    for ln in lines:
        fields = [
            ln.item_no,
            _format_dec(ln.qty),
            _format_dec(ln.price) if ln.price is not None else "",
            ln.location,
            ln.order_no,
            ln.plan_xh,
        ]
        while len(fields) > 2 and fields[-1] == "":
            fields.pop()
        parts.append(":".join(fields))
    return ";".join(parts)


def aggregate_requested_qty(lines: list[StockLine]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for ln in lines:
        totals[ln.item_no] = totals.get(ln.item_no, Decimal("0")) + ln.qty
    return totals


def _preview_secret() -> str:
    return _shared_get_preview_secret(AdapterError)


def _shortage_signature(shortages: list[dict[str, Any]]) -> list[list[str]]:
    return sorted([str(s["item_no"]), str(s["shortage"])] for s in shortages)


def _preview_payload_dict(
    *,
    caller: dict[str, Any],
    database: str,
    bh: str,
    event_no: str,
    warehouse: str,
    dept_no: str,
    dj_no: str,
    by_man: str,
    client_no: str = "",
    po_no: str = "",
    allow_shortage: bool = False,
    shortage_sig: list[list[str]] | None = None,
    items_arg: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "principal": str(caller.get("principal") or ""),
        "contact_id": str(caller.get("contact_id") or ""),
        "database": database,
        "bh": bh,
        "event_no": event_no,
        "warehouse": warehouse,
        "dept_no": dept_no,
        "dj_no": dj_no,
        "by_man": by_man,
        "po_no": po_no,
        "allow_shortage": bool(allow_shortage),
        "shortage_sig": shortage_sig if allow_shortage and shortage_sig else [],
        "items_arg": items_arg,
    }
    if client_no:
        payload["client_no"] = client_no
    return payload


def _preview_payload_digest(
    *,
    caller: dict[str, Any],
    database: str,
    bh: str,
    event_no: str,
    warehouse: str,
    dept_no: str,
    dj_no: str,
    by_man: str,
    client_no: str = "",
    po_no: str = "",
    allow_shortage: bool = False,
    shortage_sig: list[list[str]] | None = None,
    items_arg: str,
) -> str:
    return _shared_payload_digest(
        _preview_payload_dict(
            caller=caller,
            database=database,
            bh=bh,
            event_no=event_no,
            warehouse=warehouse,
            dept_no=dept_no,
            dj_no=dj_no,
            by_man=by_man,
            client_no=client_no,
            po_no=po_no,
            allow_shortage=allow_shortage,
            shortage_sig=shortage_sig,
            items_arg=items_arg,
        )
    )


def mint_preview_token(
    *,
    caller: dict[str, Any],
    database: str,
    bh: str,
    event_no: str,
    warehouse: str,
    dept_no: str,
    dj_no: str,
    by_man: str,
    client_no: str = "",
    po_no: str = "",
    allow_shortage: bool = False,
    shortage_sig: list[list[str]] | None = None,
    items_arg: str,
    token_prefix: str = "pstock",
    now_ts: int | None = None,
) -> tuple[str, int]:
    digest = _preview_payload_digest(
        caller=caller,
        database=database,
        bh=bh,
        event_no=event_no,
        warehouse=warehouse,
        dept_no=dept_no,
        dj_no=dj_no,
        by_man=by_man,
        client_no=client_no,
        po_no=po_no,
        allow_shortage=allow_shortage,
        shortage_sig=shortage_sig,
        items_arg=items_arg,
    )
    return _shared_mint_preview_token(
        prefix=token_prefix,
        digest=digest,
        ttl_sec=PREVIEW_TTL_SEC,
        now_ts=now_ts,
        error_cls=AdapterError,
    )


def _used_token_store_path() -> Path:
    custom = str(os.environ.get("NUVO_ERP_STOCK_DRAFT_PREVIEW_STORE") or "").strip()
    if custom:
        return Path(custom)
    return _erp_root() / "sessions" / ".stock_draft_used.json"


def _make_guard(token_prefix: str) -> TwoPhaseGuard:
    used_path = _used_token_store_path()
    return TwoPhaseGuard(
        prefix=token_prefix,
        used_store_path=used_path,
        minted_store_path=used_path.with_name(f"{used_path.stem}.minted.json"),
        ttl_sec=PREVIEW_TTL_SEC,
        known_prefixes=("pstock", "p2001", "pplan", "ppoc", "pmrp"),
    )


def verify_and_consume_preview_token(
    token: str,
    *,
    caller: dict[str, Any],
    database: str,
    bh: str,
    event_no: str,
    warehouse: str,
    dept_no: str,
    dj_no: str,
    by_man: str,
    client_no: str = "",
    po_no: str = "",
    allow_shortage: bool = False,
    shortage_sig: list[list[str]] | None = None,
    items_arg: str,
    expected_prefix: str = "pstock",
    now_ts: int | None = None,
) -> None:
    expected_digest = _preview_payload_digest(
        caller=caller,
        database=database,
        bh=bh,
        event_no=event_no,
        warehouse=warehouse,
        dept_no=dept_no,
        dj_no=dj_no,
        by_man=by_man,
        client_no=client_no,
        po_no=po_no,
        allow_shortage=allow_shortage,
        shortage_sig=shortage_sig,
        items_arg=items_arg,
    )
    _shared_verify_and_consume_token(
        token,
        expected_prefix=expected_prefix,
        known_prefixes=("pstock", "p2001"),
        expected_digest=expected_digest,
        store_path=_used_token_store_path(),
        now_ts=now_ts,
        error_cls=AdapterError,
    )


def _decode_ps_bytes(raw: bytes) -> str:
    return _shared_decode_ps_bytes(raw)


def _build_stock_query_sql(warehouse: str, item_nos: list[str]) -> str:
    quoted = ",".join(f"'{code}'" for code in item_nos)
    # Use pure-ASCII NCHAR(26032)+NCHAR(21333) for '新单' to stay immune to Windows CP936 / collation issues,
    # and frame each row with a sentinel prefix & suffix so 80-col wrapping/truncation fails loud.
    # Verified against SKSoft ERP (erp.ps1 / kcgl_w.pbd): master item table is jc_itemdata,
    # warehouse ledger qty column is kc_kczz.amount_now (summed across locations), stock doc
    # join key is m.id=d.id, and unapproved outbound drafts have sf_flag='f' (event_no LIKE '2%').
    return (
        "SELECT 'NUVO_STK~' + UPPER(RTRIM(i.item_no)) + '~' + "
        "CAST(ISNULL((SELECT SUM(ISNULL(z.amount_now, 0)) FROM kc_kczz z "
        f"WHERE z.item_no=i.item_no AND RTRIM(z.warehouse)='{warehouse}'), 0) AS varchar(30)) + '~' + "
        "CAST(ISNULL((SELECT SUM(ISNULL(d.amount, 0)) FROM kc_account_master m "
        "JOIN kc_account_detail d ON m.id=d.id "
        f"WHERE RTRIM(m.warehouse)='{warehouse}' AND d.item_no=i.item_no "
        "AND m.sf_flag='f' AND RTRIM(ISNULL(m.status,''))=NCHAR(26032)+NCHAR(21333)), 0) AS varchar(30)) + '~END' "
        f"FROM jc_itemdata i WHERE UPPER(RTRIM(i.item_no)) IN ({quoted})"
    )


def parse_stock_query_output(stdout: str, item_nos: list[str]) -> dict[str, StockSnapshot]:
    """Parse sentinel-framed stock rows strictly (fail-loud on truncation, errors, or corrupt values)."""
    snapshots: dict[str, StockSnapshot] = {}
    for line in stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        low = text.lower()
        if low.startswith(("[err", "[reject", "[deny")):
            raise AdapterError("ERP_QUERY_ERROR", f"ERP query error: {text[:300]}")
        if _SENTINEL_PREFIX not in text:
            continue
        payload = text[text.index(_SENTINEL_PREFIX) :]
        parts = payload.split("~")
        if len(parts) != 5 or parts[0] != "NUVO_STK" or parts[4] != _SENTINEL_SUFFIX:
            raise AdapterError(
                "ERP_STOCK_PARSE_ERROR",
                f"Malformed or truncated stock row from ERP: {payload[:120]!r}",
            )
        code = parts[1].strip().upper()
        try:
            stock_now = Decimal(parts[2].strip())
            pending_out = Decimal(parts[3].strip())
        except InvalidOperation as exc:
            raise AdapterError(
                "ERP_STOCK_PARSE_ERROR",
                f"Invalid numeric value in stock row for {code!r}: {payload[:120]!r}",
            ) from exc
        snapshots[code] = StockSnapshot(item_no=code, stock_now=stock_now, pending_out=pending_out)

    missing = [code for code in item_nos if code not in snapshots]
    if missing:
        raise AdapterError(
            "ITEM_NOT_FOUND",
            f"Item number(s) not found in ERP jc_itemdata master: {', '.join(missing)}",
            details={"missing_items": missing},
        )
    return snapshots


def query_stock(
    session_file: Path | None,
    database: str,
    warehouse: str,
    item_nos: list[str],
) -> dict[str, StockSnapshot]:
    erp_ps1 = _erp_root() / "erp.ps1"
    if not erp_ps1.exists():
        raise AdapterError("ERP_SCRIPT_MISSING", f"erp.ps1 not found at {erp_ps1}")
    sql = _build_stock_query_sql(warehouse, item_nos)
    cmd_args = ["query", "-Sql", sql, "-Database", database]
    if session_file is not None:
        cmd_args.extend(["-SessionFile", str(session_file)])
    rc, out, err = run_powershell(erp_ps1, cmd_args)
    if rc != 0:
        raise AdapterError("ERP_QUERY_ERROR", f"Stock query failed: {(err or out).strip()[:300]}")
    return parse_stock_query_output(out, item_nos)


def _dup_guard_enabled() -> bool:
    return str(os.environ.get("NUVO_STOCK_DUP_GUARD") or "1").strip() not in {"0", "off", "false", "no"}


def _dup_window_days() -> int:
    raw = str(os.environ.get("NUVO_STOCK_DUP_WINDOW_DAYS") or "").strip()
    try:
        days = int(raw)
    except (TypeError, ValueError):
        days = 0
    return days if 1 <= days <= 365 else DEFAULT_DUP_WINDOW_DAYS


def _build_recent_doc_query_sql(
    *,
    event_no: str,
    warehouse: str,
    window_days: int,
    dj_no: str = "",
    dj_window_days: int = DUP_DJ_WINDOW_DAYS,
) -> str:
    """Read-only: every 新单/审核 doc of the same event+warehouse that is either recent enough
    to collide by content, or carries the same external document number, with each detail line
    framed by a sentinel so truncation fails loud.

    新单 = U+65B0 U+5355 and 审核 = U+5BA1 U+6838 are emitted as NCHAR(...) so the query stays
    immune to Windows CP936 / collation differences (same trick as the stock snapshot query).
    """
    status_filter = "NCHAR(26032)+NCHAR(21333), NCHAR(23457)+NCHAR(26680)"
    time_filter = f"m.i_date >= DATEADD(day, -{int(window_days)}, GETDATE())"
    if dj_no:
        time_filter = (
            f"({time_filter} OR (RTRIM(ISNULL(m.dj_no, '')) = '{dj_no}' "
            f"AND m.i_date >= DATEADD(day, -{int(dj_window_days)}, GETDATE())))"
        )
    return (
        f"SELECT '{_DUP_SENTINEL}' + RTRIM(m.id) + '~' + "
        "CONVERT(varchar(10), m.i_date, 120) + '~' + "
        "REPLACE(REPLACE(REPLACE(RTRIM(ISNULL(m.kd_man, '')), '~', ' '), CHAR(13), ' '), CHAR(10), ' ') + '~' + "
        "RTRIM(ISNULL(m.status, '')) + '~' + "
        "REPLACE(REPLACE(REPLACE(RTRIM(ISNULL(m.dj_no, '')), '~', ' '), CHAR(13), ' '), CHAR(10), ' ') + '~' + "
        "UPPER(RTRIM(d.item_no)) + '~' + "
        "CAST(ISNULL(d.amount, 0) AS varchar(30)) + '~END' "
        "FROM kc_account_master m JOIN kc_account_detail d ON m.id = d.id "
        f"WHERE RTRIM(m.event_no) = '{event_no}' "
        f"AND RTRIM(m.warehouse) = '{warehouse}' "
        f"AND RTRIM(ISNULL(m.status, '')) IN ({status_filter}) "
        f"AND {time_filter} "
        "ORDER BY m.id, d.xh"
    )


def parse_recent_doc_rows(stdout: str) -> dict[str, dict[str, Any]]:
    """Parse sentinel-framed doc/line rows into {doc_id: {date, kd_man, status, dj_no, lines}}."""
    docs: dict[str, dict[str, Any]] = {}
    for line in stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        low = text.lower()
        if low.startswith(("[err", "[reject", "[deny", "msg ")) or "sqlexception" in low:
            raise AdapterError("ERP_QUERY_ERROR", f"Duplicate-check query rejected: {text[:300]}")
        if text == "...[truncated]" or text.endswith("...[truncated]"):
            raise AdapterError("ERP_QUERY_INCOMPLETE", f"Duplicate-check query truncated: {text[:200]}")
        if not text.startswith(_DUP_SENTINEL):
            continue
        body = text[len(_DUP_SENTINEL):]
        if not body.endswith("~END"):
            raise AdapterError("ERP_QUERY_ERROR", f"Truncated duplicate-check row: {text[:200]}")
        parts = body[: -len("~END")].split("~")
        if len(parts) != 7:
            raise AdapterError("ERP_QUERY_ERROR", f"Corrupt duplicate-check row: {text[:200]}")
        doc_id, h_date, kd_man, status, dj_no, item_no, qty_raw = (p.strip() for p in parts)
        if not doc_id:
            continue
        try:
            qty = Decimal(qty_raw).quantize(Decimal("0.0001"))
        except (InvalidOperation, ValueError) as exc:
            raise AdapterError("ERP_QUERY_ERROR", f"Corrupt amount in duplicate-check row: {text[:200]}") from exc
        doc = docs.setdefault(
            doc_id,
            {"doc_id": doc_id, "date": h_date, "kd_man": kd_man, "status": status, "dj_no": dj_no, "lines": []},
        )
        doc["lines"].append((item_no, qty))
    return docs


def query_recent_docs(
    session_file: Path,
    database: str,
    *,
    event_no: str,
    warehouse: str,
    window_days: int | None = None,
    dj_no: str = "",
) -> dict[str, dict[str, Any]]:
    erp_ps1 = _erp_root() / "erp.ps1"
    if not erp_ps1.exists():
        raise AdapterError("ERP_SCRIPT_MISSING", f"erp.ps1 not found at {erp_ps1}")
    days = window_days if window_days else _dup_window_days()
    sql = _build_recent_doc_query_sql(event_no=event_no, warehouse=warehouse, window_days=days, dj_no=dj_no)
    rc, out, err = run_powershell(
        erp_ps1,
        ["query", "-Sql", sql, "-Database", database, "-SessionFile", str(session_file)],
        timeout_sec=25.0,
    )
    if rc != 0:
        raise AdapterError("ERP_QUERY_ERROR", f"Duplicate-check query failed: {(err or out).strip()[:300]}")
    return parse_recent_doc_rows(out)


def _line_signature(lines: list[tuple[str, Decimal]]) -> dict[str, int]:
    sig: dict[str, int] = {}
    for item_no, qty in lines:
        key = f"{str(item_no).upper()}|{_format_dec(qty)}"
        sig[key] = sig.get(key, 0) + 1
    return sig


def find_duplicate_docs(
    lines: list[StockLine],
    existing_docs: dict[str, dict[str, Any]],
    *,
    dj_no: str = "",
    content_window_days: int | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Return existing docs that are the same draft.

    - identical line multiset dated within `content_window_days` (default 2 = today+yesterday) blocks;
    - a matching non-empty dj_no blocks within `DUP_DJ_WINDOW_DAYS`;
    - older identical-content docs are legitimate new batches and never block.
    """
    content_days = content_window_days if content_window_days else _dup_window_days()
    today_d = today or date.today()
    target = _line_signature([(ln.item_no, ln.qty) for ln in lines])
    hits: list[dict[str, Any]] = []
    for doc in existing_docs.values():
        doc_dj = str(doc.get("dj_no") or "").strip()
        if dj_no and doc_dj and doc_dj == dj_no:
            hits.append(doc)
            continue
        if _line_signature(list(doc.get("lines") or [])) != target:
            continue
        try:
            doc_date = date.fromisoformat(str(doc.get("date") or "")[:10])
        except ValueError:
            continue
        if 0 <= (today_d - doc_date).days < content_days:
            hits.append(doc)
    return hits


def check_stock_sufficiency(
    requested: dict[str, Decimal],
    snapshots: dict[str, StockSnapshot],
) -> list[dict[str, Any]]:
    shortages: list[dict[str, Any]] = []
    for item_no, req_qty in requested.items():
        snap = snapshots[item_no]
        if req_qty > snap.available:
            shortages.append(
                {
                    "item_no": item_no,
                    "requested": _format_dec(req_qty),
                    "stock_now": _format_dec(snap.stock_now),
                    "pending_out": _format_dec(snap.pending_out),
                    "available": _format_dec(snap.available),
                    "shortage": _format_dec(req_qty - snap.available),
                }
            )
    return shortages


def run_stock_new(
    *,
    event_no: str,
    session_file: Path,
    database: str,
    warehouse: str,
    dept_no: str,
    items_arg: str,
    dj_no: str,
    by_man: str,
    client_no: str = "",
    po_no: str = "",
    commit: bool,
    note: str,
) -> dict[str, Any]:
    spec = resolve_event(event_no)
    erp_ps1 = _erp_root() / "erp.ps1"
    if not erp_ps1.exists():
        raise AdapterError("ERP_SCRIPT_MISSING", f"erp.ps1 not found at {erp_ps1}")
    from services.sksoft_erp.erp_sql import (
        build_stock_new_plan,
        parse_stock_items_arg,
        write_tx_plan_file,
    )

    try:
        parsed_items = parse_stock_items_arg(items_arg)
        tx_plan = build_stock_new_plan(
            event_no=spec.event_no,
            warehouse=warehouse,
            items=parsed_items,
            dept_no=dept_no,
            client_no=client_no,
            dj_no=dj_no,
            by_man=by_man,
            po_no=po_no,
            note=note if commit else "",
        )
        with write_tx_plan_file(tx_plan) as plan_file:
            ps_args = [
                "tx-plan",
                "-PlanFile",
                str(plan_file),
                "-Database",
                database,
                "-SessionFile",
                str(session_file),
            ]
            if commit:
                ps_args.append("-Commit")
            rc, out, err = run_powershell(erp_ps1, ps_args)
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", str(exc)) from exc
    combined = "\n".join(x for x in (out, err) if x).strip()
    has_err_line = any(
        ln.strip().lower().startswith(("[err", "[reject", "[deny"))
        for ln in combined.splitlines()
    )
    if rc != 0 or has_err_line:
        raise AdapterError("ERP_STOCK_NEW_FAILED", combined[:500] or f"erp.ps1 exited with code {rc}")
    saw_committed = any(
        ln.strip().lower() == "[committed]" or ln.strip().lower().startswith("[committed] ")
        for ln in out.splitlines()
    )
    saw_dry_run = any(ln.strip().lower().startswith("[dry-run]") for ln in out.splitlines())
    if commit and (not saw_committed or saw_dry_run):
        raise AdapterError(
            "ERP_WRITE_UNCONFIRMED",
            f"Expected [committed] marker without [dry-run] from erp.ps1 tx-plan; got: {combined[:300]}",
        )
    if not commit and (not saw_dry_run or saw_committed):
        raise AdapterError(
            "ERP_WRITE_UNCONFIRMED",
            f"Expected [dry-run] marker without [committed] from erp.ps1 tx-plan; got: {combined[:300]}",
        )
    doc_re = re.compile(rf"^({re.escape(spec.doc_prefix)}\d{{8,12}})(?:~|\s|$)")
    account_no = ""
    for ln in out.splitlines():
        m = doc_re.match(ln.strip())
        if m:
            account_no = m.group(1)
            break
    out_dict: dict[str, Any] = {
        "account_no": account_no,
        "raw_output": combined[:1500],
    }
    if commit and not account_no:
        out_dict["account_no_warning"] = (
            "erp.ps1 returned [committed] on commit, but no document number line matched expected pattern; inspect raw_output."
        )
    return out_dict


def _handle_stock_draft(
    *,
    action: str,
    args: dict[str, Any],
    caller: dict[str, Any],
    database: str,
    bh: str,
    event_no_raw: Any,
    warehouse: str,
    dept_no: str,
    client_no: str = "",
    token_prefix: str,
    ensure_session_fn: Callable[[str, str], Path],
    query_stock_fn: Callable[[Path, str, str, list[str]], dict[str, StockSnapshot]],
    run_stock_new_fn: Callable[..., dict[str, Any]],
    query_dup_fn: Callable[..., dict[str, dict[str, Any]]] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    approver = _approver_label()
    spec = resolve_event(event_no_raw)
    dj_no = _validate_optional_text("dj_no", args.get("dj_no"), max_bytes=MAX_BYTES_TEXT_FIELD)
    by_man = _validate_optional_text("by_man", args.get("by_man"), max_bytes=MAX_BYTES_TEXT_FIELD)
    po_no = _validate_optional_text("po_no", args.get("po_no"), max_bytes=MAX_BYTES_TEXT_FIELD)
    lines = parse_stock_lines(args.get("items"))
    commit = validate_bool("commit", args.get("commit"), default=False)
    if "allow_shortage" in args and not isinstance(args.get("allow_shortage"), bool):
        raise AdapterError("INVALID_ARG", "allow_shortage must be a boolean (true or false).")
    allow_shortage = validate_bool("allow_shortage", args.get("allow_shortage"), default=False)
    if allow_shortage and spec.event_no not in ALLOW_SHORTAGE_EVENTS:
        raise AdapterError(
            "ALLOW_SHORTAGE_NOT_PERMITTED",
            (
                f"allow_shortage=true is only permitted for picking events "
                f"({', '.join(sorted(ALLOW_SHORTAGE_EVENTS))}), not event {spec.event_no}."
            ),
            details={
                "event_no": spec.event_no,
                "allow_shortage_events": sorted(ALLOW_SHORTAGE_EVENTS),
            },
        )
    items_arg = format_items_arg(lines)

    guard = _make_guard(token_prefix)
    note = ""
    raw_preview_token = str(args.get("preview_token") or "").strip()
    if commit:
        require_dm_only(
            caller,
            message="出入库草稿正式提交仅允许在私聊中进行，群聊或合成会话不可提交。",
        )
        note = _validate_note(args.get("note"))
        if not raw_preview_token:
            raise AdapterError(
                "PREVIEW_REQUIRED",
                f"Formal commit requires preview_token ({token_prefix}.*) from a commit=false dry-run.",
            )
        # Fast-fail BEFORE touching ERP: HMAC header, cross-tool prefix, expiry, same-turn, and replay checks
        guard.preflight_commit_guard(raw_preview_token, caller, now_ts=now_ts)
        if not allow_shortage:
            # Verify canonical payload (without consuming yet) so allow_shortage tampering
            # fails with PREVIEW_MISMATCH before stock checks, while TOCTOU stock drops
            # still fail with INSUFFICIENT_STOCK without burning the token.
            base_digest = _preview_payload_digest(
                caller=caller,
                database=database,
                bh=bh,
                event_no=spec.event_no,
                warehouse=warehouse,
                dept_no=dept_no,
                dj_no=dj_no,
                by_man=by_man,
                client_no=client_no,
                po_no=po_no,
                allow_shortage=False,
                shortage_sig=[],
                items_arg=items_arg,
            )
            try:
                _shared_verify_token(
                    raw_preview_token,
                    expected_prefix=token_prefix,
                    expected_digest=base_digest,
                    secret=_preview_secret(),
                    now_ts=now_ts,
                )
            except PreviewTokenError as exc:
                mapped_code = PREVIEW_ERROR_CODE_MAP.get(str(getattr(exc, "code", "")), "PREVIEW_MISMATCH")
                raise AdapterError(mapped_code, str(exc)) from exc

    requested = aggregate_requested_qty(lines)
    session_file = ensure_session_fn(bh, database)

    # Cross-account duplicate guard (fail-closed): an identical outbound draft already sitting in 新单/审核
    # (by anyone) must never be created twice - and query failures block the draft instead of failing open.
    duplicate_check_state = "not_checked"
    if spec.direction == "out" and spec.event_no in DUPLICATE_GUARD_EVENTS and _dup_guard_enabled():
        dup_fn = query_dup_fn or query_recent_docs
        window_days = _dup_window_days()
        existing_docs = dup_fn(
            session_file,
            database,
            event_no=spec.event_no,
            warehouse=warehouse,
            window_days=window_days,
            dj_no=dj_no,
        )
        duplicate_check_state = "clear"
        dup_hits = find_duplicate_docs(lines, existing_docs, dj_no=dj_no, content_window_days=window_days)
        if dup_hits:
            summaries = [
                {
                    "doc_id": d["doc_id"],
                    "date": d["date"],
                    "kd_man": d["kd_man"],
                    "status": d["status"],
                    "lines": len(d["lines"]),
                }
                for d in dup_hits
            ]
            first = summaries[0]
            raise AdapterError(
                "DUPLICATE_STOCK_DOC",
                (
                    f"An identical {spec.event_no} {spec.name} draft already exists: "
                    f"{first['doc_id']} ({first['date']}, opened by {first['kd_man'] or '未知'}, "
                    f"status {first['status']}). The same draft must not be created twice, "
                    f"whichever account asks. If it really has to be re-issued, void the existing "
                    f"doc in the ERP desktop first - voided docs no longer block."
                ),
                details={
                    "database": database,
                    "warehouse": warehouse,
                    "event_no": spec.event_no,
                    "window_days": window_days,
                    "dj_window_days": DUP_DJ_WINDOW_DAYS,
                    "existing_docs": summaries,
                    "next_action": f"先在 ERP 客户端作废原单再重开；不明情况请联系{approver}或原开单人，不要重复建单",
                },
            )

    # Always query jc_itemdata + current warehouse stock snapshot for BOTH 1xxx and 2xxx:
    # - Fails loud with ITEM_NOT_FOUND on ghost SKUs even for inbound receipts.
    # - Provides live warehouse stock visibility in the response.
    snaps = query_stock_fn(session_file, database, warehouse, list(requested.keys()))

    shortages: list[dict[str, Any]] = []
    if spec.direction == "out":
        shortages = check_stock_sufficiency(requested, snaps)
        if shortages and not allow_shortage:
            hint = (
                " For 2002/2003/2013 picking drafts, re-run dry-run with allow_shortage=true "
                "to draft the complete unapproved '新单' (including short items) and present "
                "all shortages for explicit user confirmation."
                if spec.event_no in ALLOW_SHORTAGE_EVENTS
                else ""
            )
            raise AdapterError(
                "INSUFFICIENT_STOCK",
                f"Stock insufficient for one or more items; refusing to create {spec.event_no} outbound draft.{hint}",
                details={
                    "database": database,
                    "warehouse": warehouse,
                    "event_no": spec.event_no,
                    "allow_shortage_supported": spec.event_no in ALLOW_SHORTAGE_EVENTS,
                    "shortages": shortages,
                    "next_action": (
                        f"超库存建单被拒后向{approver}申请放行（属业务审批，不是申请 ERP 菜单权限）；"
                        "2002/2003/2013 生产线领料也可改用 allow_shortage=true 开含欠料新单"
                        if spec.event_no in ALLOW_SHORTAGE_EVENTS
                        else f"超库存建单被拒后向{approver}申请放行（属业务审批，不是申请 ERP 菜单权限）"
                    ),
                },
            )
        if not commit and allow_shortage and not shortages:
            raise AdapterError(
                "ALLOW_SHORTAGE_NOT_NEEDED",
                (
                    "All items currently have sufficient available stock; re-run dry-run with "
                    "default allow_shortage=false instead of minting a shortage-override token."
                ),
                details={
                    "database": database,
                    "warehouse": warehouse,
                    "event_no": spec.event_no,
                },
            )

    shortage_sig = _shortage_signature(shortages) if allow_shortage else []
    payload_dict = _preview_payload_dict(
        caller=caller,
        database=database,
        bh=bh,
        event_no=spec.event_no,
        warehouse=warehouse,
        dept_no=dept_no,
        dj_no=dj_no,
        by_man=by_man,
        client_no=client_no,
        po_no=po_no,
        allow_shortage=allow_shortage,
        shortage_sig=shortage_sig,
        items_arg=items_arg,
    )
    effective_note = note
    if commit and shortages and "欠料" not in effective_note and len(effective_note) + 6 <= 200:
        effective_note = f"{effective_note} [含欠料]"

    if commit:
        from services.sksoft_erp.erp_sql import (
            build_stock_new_plan,
            parse_stock_items_arg,
            validate_tx_plan_size,
        )

        try:
            _pre_plan = build_stock_new_plan(
                event_no=spec.event_no,
                warehouse=warehouse,
                items=parse_stock_items_arg(items_arg),
                dept_no=dept_no,
                client_no=client_no,
                dj_no=dj_no,
                by_man=by_man,
                po_no=po_no,
                note=effective_note,
            )
            validate_tx_plan_size(_pre_plan)
        except ValueError as exc:
            raise AdapterError("INVALID_ARG", str(exc)) from exc
        guard.consume(raw_preview_token, payload_dict, caller, now_ts=now_ts)

    erp_res = run_stock_new_fn(
        event_no=spec.event_no,
        session_file=session_file,
        database=database,
        warehouse=warehouse,
        dept_no=dept_no,
        client_no=client_no,
        items_arg=items_arg,
        dj_no=dj_no,
        by_man=by_man,
        po_no=po_no,
        commit=commit,
        note=effective_note,
    )

    if not commit:
        if shortages:
            status_hint = "预演通过（含欠料项，未落库；请向用户逐项明示欠料差额并获确认后再正式落『新单』草稿）"
        else:
            status_hint = "预演通过（未落库）"
    elif spec.event_no in ALLOW_SHORTAGE_EVENTS:
        if shortages:
            status_hint = f"新单（含欠料项，未审核、不扣库存；请交由{approver}复核审批，待齐料后在桌面 011014 人工审单过账）"
        else:
            status_hint = f"新单（未审核，不扣库存；请交由{approver}复核审批后在桌面 011014 人工审单过账）"
    elif spec.direction == "out":
        status_hint = "新单（未审核，不扣库存；请在桌面 011014 人工复核审单）"
    else:
        status_hint = "新单（未审核，未入账库存；请在 ERP 桌面入库单审核界面人工复核审单）"

    if spec.direction != "out":
        stock_check_mode = "snapshot_only"
    elif allow_shortage and shortages:
        stock_check_mode = "warning_only_allow_shortage"
    elif allow_shortage:
        stock_check_mode = "allow_shortage"
    else:
        stock_check_mode = "enforced"

    result: dict[str, Any] = {
        "ok": True,
        "action": action,
        "mode": "commit" if commit else "dry_run",
        "event_no": spec.event_no,
        "event_name": spec.name,
        "direction": spec.direction,
        "menu_no": spec.menu_no,
        "database": database,
        "warehouse": warehouse,
        "dept_no": dept_no,
        "client_no": client_no,
        "dj_no": dj_no,
        "po_no": po_no,
        "operator": bh,
        "allow_shortage": allow_shortage,
        "stock_check": stock_check_mode,
        "duplicate_check": duplicate_check_state,
        "status_hint": status_hint,
        "account_no": erp_res["account_no"],
        "inventory_check": [
            {
                "item_no": code,
                "requested": _format_dec(req_qty),
                "stock_now": _format_dec(snaps[code].stock_now),
                "pending_out": _format_dec(snaps[code].pending_out),
                "available": _format_dec(snaps[code].available),
            }
            for code, req_qty in requested.items()
        ],
        "erp_output": erp_res["raw_output"],
    }
    if shortages:
        result["shortages"] = shortages
    if erp_res.get("account_no_warning"):
        result["account_no_warning"] = str(erp_res["account_no_warning"])
    if not commit:
        preview_token = guard.mint(payload_dict, caller, now_ts=now_ts)
        exp_ts = int(preview_token.split(".")[1]) if "." in preview_token else 0
        result["preview_token"] = preview_token
        result["preview_expires_at"] = exp_ts
    return result


def handle_request(
    req: dict[str, Any],
    *,
    ensure_session_fn: Callable[[str, str], Path] | None = None,
    query_stock_fn: Callable[[Path | None, str, str, list[str]], dict[str, StockSnapshot]] | None = None,
    run_stock_new_fn: Callable[..., dict[str, Any]] | None = None,
    query_dup_fn: Callable[..., dict[str, dict[str, Any]]] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    action = str(req.get("action") or "").strip()
    raw_args = req.get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    raw_caller = req.get("caller")
    caller: dict[str, Any] = raw_caller if isinstance(raw_caller, dict) else {}

    database = resolve_database(args.get("database"))
    bh = resolve_erp_bh(caller, database)

    ensure_fn = ensure_session_fn or ensure_session
    query_fn = query_stock_fn or query_stock
    write_fn = run_stock_new_fn or run_stock_new

    if action == "check_stock":
        warehouse = _validate_short_code("warehouse", args.get("warehouse"), DEFAULT_WAREHOUSE)
        raw_items = args.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise AdapterError("INVALID_ARG", "items must be a non-empty list of item_no strings")
        if len(raw_items) > 50:
            raise AdapterError("INVALID_ARG", "items cannot exceed 50 items per query")
        item_nos = list(dict.fromkeys(_validate_item_code(x) for x in raw_items))
        # Pure read-only query: `erp.ps1 query` enforces Assert-ReadOnly directly without
        # needing a named operator write session, so protected admin operators (e.g. `mll`)
        # can check stock while all write actions remain fail-closed via `ensure_session`.
        snaps = query_fn(None, database, warehouse, item_nos)
        return {
            "ok": True,
            "action": action,
            "database": database,
            "warehouse": warehouse,
            "operator": bh,
            "items": [
                {
                    "item_no": code,
                    "stock_now": _format_dec(snaps[code].stock_now),
                    "pending_out": _format_dec(snaps[code].pending_out),
                    "available": _format_dec(snaps[code].available),
                }
                for code in item_nos
            ],
        }

    if action == "stock_out_2001":
        warehouse = _validate_short_code("warehouse", args.get("warehouse"), DEFAULT_WAREHOUSE)
        dept_no = _validate_short_code("dept_no", args.get("dept_no"), DEFAULT_DEPT_NO)
        return _handle_stock_draft(
            action=action,
            args=args,
            caller=caller,
            database=database,
            bh=bh,
            event_no_raw="2001",
            warehouse=warehouse,
            dept_no=dept_no,
            token_prefix="p2001",
            ensure_session_fn=ensure_fn,
            query_stock_fn=query_fn,
            run_stock_new_fn=write_fn,
            query_dup_fn=query_dup_fn,
            now_ts=now_ts,
        )

    if action == "stock_draft":
        raw_wh = args.get("warehouse")
        if raw_wh is None or (isinstance(raw_wh, str) and not raw_wh.strip()):
            raise AdapterError("INVALID_ARG", "warehouse is required for stock_draft")
        warehouse = _validate_short_code("warehouse", raw_wh, "")
        dept_no = _validate_optional_short_code("dept_no", args.get("dept_no"))
        client_no = _validate_optional_client_no(args.get("client_no"))
        return _handle_stock_draft(
            action=action,
            args=args,
            caller=caller,
            database=database,
            bh=bh,
            event_no_raw=args.get("event_no"),
            warehouse=warehouse,
            dept_no=dept_no,
            client_no=client_no,
            token_prefix="pstock",
            ensure_session_fn=ensure_fn,
            query_stock_fn=query_fn,
            run_stock_new_fn=write_fn,
            query_dup_fn=query_dup_fn,
            now_ts=now_ts,
        )

    raise AdapterError("UNKNOWN_ACTION", f"Unsupported action {action!r}")


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
