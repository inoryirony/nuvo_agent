#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter for ERP 2001 finished-goods stock-out.

Protocol:
  - `--describe`: print JSON `{"tools": [...]}` for ToolGatewayServer auto-discovery.
  - stdin -> stdout: read one JSON request injected by Pulsar ToolGatewayServer
    (`tool`, `action`, `service`, `arguments`, `caller`) and print one JSON result.

Security invariants:
  1. Caller identity (`caller.account` / `caller.accounts`) comes strictly from the
     verified PULSAR_CAP_TOKEN minted by Pulsar; arguments can never override it.
  2. Requires explicit per-database mapping (e.g. `{"newnuvo": "zly"}` or `{"*": "op"}`)
     so no user accidentally gains cross-database access.
  3. All ERP calls execute under that caller's own ERP operator session (`erp-bridge.ps1
     ensure` -> `erp.ps1`), so ERP's native `xt_yhqx` (menu `011012`) enforces permissions.
  4. Hard pre-flight inventory check: blocks when requested qty > available stock
     (`kc_kczz.stock_now - unapproved outbound draft qty`). Uses pure-ASCII `NCHAR(...)`
     and sentinel-framed output (`NUVO_STK~...~END`) to fail loud on encoding/truncation.
  5. Two-phase write closure: `commit=false` (dry-run) mints a short-lived HMAC
     `preview_token` bound to caller + exact order payload; `commit=true` MUST present
     that token (single-use, replay-protected) plus a confirmation `note`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

ALLOWED_DATABASES = frozenset({"newnuvo", "nuvo", "maixu", "hangka"})
DEFAULT_DATABASE = "newnuvo"
DEFAULT_WAREHOUSE = "10"
DEFAULT_DEPT_NO = "0113"
PREVIEW_TTL_SEC = 300
MAX_QTY = Decimal("1000000")
MAX_PRICE = Decimal("100000000")

# Strict allowlists: never allow leading '-' (blocks PowerShell parameter injection),
# never allow '..' or shell/SQL quote characters.
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
_SAFE_SHORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$")
_SAFE_BH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,23}$")
_FORBIDDEN_TEXT_CHARS = frozenset({"'", '"', "`", "$", "\\", ";", ":"})
_FORBIDDEN_NOTE_CHARS = frozenset({"'", '"', "`", "$", "\\"})
_SENTINEL_PREFIX = "NUVO_STK~"
_SENTINEL_SUFFIX = "END"


class AdapterError(Exception):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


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


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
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
            },
            {
                "name": "stock_out_2001",
                "action": "stock_out_2001",
                "lock": "erp_stock_out",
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
                        "items": {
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
                    "required": ["items"],
                },
            },
        ]
    }


def resolve_database(raw: Any) -> str:
    db = str(raw or DEFAULT_DATABASE).strip().lower()
    if db not in ALLOWED_DATABASES:
        raise AdapterError(
            "INVALID_DATABASE",
            f"Unsupported database {db!r}; allowed: {', '.join(sorted(ALLOWED_DATABASES))}",
        )
    return db


def resolve_erp_bh(caller: dict[str, Any], database: str) -> str:
    """Resolve the caller's ERP operator code for `database` strictly from gateway-verified claims.

    Requires explicit per-database mapping (`{"newnuvo": "op"}` or `{"*": "op"}`) so a user
    never inherits accidental cross-database access.
    """
    account = caller.get("account")
    if account is None and isinstance(caller.get("accounts"), dict):
        account = caller["accounts"].get("erp")
    bh = ""
    if isinstance(account, dict):
        lowered = {str(k).strip().lower(): str(v).strip() for k, v in account.items() if str(k).strip()}
        bh = lowered.get(database) or lowered.get("*") or ""
    elif isinstance(account, str) and account.strip():
        raise AdapterError(
            "AMBIGUOUS_ACCOUNT_BINDING",
            "ERP account binding must be an explicit per-database object (e.g. {\"newnuvo\": \"op\"}).",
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


def _validate_short_code(name: str, raw: Any, default: str) -> str:
    val = str(raw if raw is not None else default).strip()
    if not val or not _SAFE_SHORT_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {val!r}")
    return val


def _validate_item_code(raw: Any) -> str:
    val = str(raw or "").strip().upper()
    if not val or ".." in val or not _SAFE_CODE_RE.match(val):
        raise AdapterError("INVALID_ARG", f"Invalid item_no: {raw!r}")
    return val


def _validate_optional_text(name: str, raw: Any, *, max_len: int = 80) -> str:
    if raw is None:
        return ""
    val = str(raw).strip()
    if not val:
        return ""
    if len(val) > max_len or val.startswith("-"):
        raise AdapterError("INVALID_ARG", f"Invalid {name}: {val!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_TEXT_CHARS for ch in val):
        raise AdapterError("INVALID_ARG", f"Forbidden character in {name}: {val!r}")
    return val


def _validate_note(raw: Any) -> str:
    val = str(raw or "").strip()
    if len(val) < 4 or len(val) > 200 or val.startswith("-"):
        raise AdapterError("CONFIRM_NOTE_REQUIRED", "Formal commit requires a clear confirmation note (4-200 chars).")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_NOTE_CHARS for ch in val):
        raise AdapterError("INVALID_ARG", "Confirmation note contains forbidden control or quote characters.")
    return val


def _parse_decimal(name: str, raw: Any, *, allow_zero: bool, max_val: Decimal) -> Decimal:
    if isinstance(raw, bool) or raw is None or isinstance(raw, (dict, list)):
        raise AdapterError("INVALID_ARG", f"{name} must be a number")
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        raise AdapterError("INVALID_ARG", f"Invalid decimal for {name}: {raw!r}")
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
        location = _validate_optional_text(f"items[{idx}].location", entry.get("location"))
        order_no = _validate_optional_text(f"items[{idx}].order_no", entry.get("order_no"))
        plan_xh = _validate_optional_text(f"items[{idx}].plan_xh", entry.get("plan_xh"))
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
    database: str,
    bh: str,
    warehouse: str,
    dept_no: str,
    dj_no: str,
    by_man: str,
    items_arg: str,
) -> str:
    canonical = json.dumps(
        {
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
            "database": database,
            "bh": bh,
            "warehouse": warehouse,
            "dept_no": dept_no,
            "dj_no": dj_no,
            "by_man": by_man,
            "items_arg": items_arg,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def mint_preview_token(
    *,
    caller: dict[str, Any],
    database: str,
    bh: str,
    warehouse: str,
    dept_no: str,
    dj_no: str,
    by_man: str,
    items_arg: str,
    now_ts: int | None = None,
) -> tuple[str, int]:
    now = int(time.time()) if now_ts is None else int(now_ts)
    exp = now + PREVIEW_TTL_SEC
    digest = _preview_payload_digest(
        caller=caller,
        database=database,
        bh=bh,
        warehouse=warehouse,
        dept_no=dept_no,
        dj_no=dj_no,
        by_man=by_man,
        items_arg=items_arg,
    )
    body = f"p2001.{exp}.{digest}"
    sig = hmac.new(_preview_secret().encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return f"{body}.{sig}", exp


def _used_token_store_path() -> Path:
    custom = str(os.environ.get("NUVO_PREVIEW_STORE") or "").strip()
    if custom:
        return Path(custom)
    return _erp_root() / "sessions" / ".stock_out_2001_used.json"


def verify_and_consume_preview_token(
    token: str,
    *,
    caller: dict[str, Any],
    database: str,
    bh: str,
    warehouse: str,
    dept_no: str,
    dj_no: str,
    by_man: str,
    items_arg: str,
    now_ts: int | None = None,
) -> None:
    raw = str(token or "").strip()
    parts = raw.split(".")
    if len(parts) != 4 or parts[0] != "p2001":
        raise AdapterError(
            "PREVIEW_REQUIRED",
            "Formal commit requires a valid preview_token obtained from a dry-run (commit=false) of the exact same order.",
        )
    try:
        exp = int(parts[1])
    except ValueError:
        raise AdapterError("PREVIEW_INVALID", "Malformed preview_token expiration.")
    now = int(time.time()) if now_ts is None else int(now_ts)
    if now > exp:
        raise AdapterError("PREVIEW_EXPIRED", "preview_token has expired; please run a fresh dry-run preview.")
    expected_digest = _preview_payload_digest(
        caller=caller,
        database=database,
        bh=bh,
        warehouse=warehouse,
        dept_no=dept_no,
        dj_no=dj_no,
        by_man=by_man,
        items_arg=items_arg,
    )
    if not hmac.compare_digest(parts[2], expected_digest):
        raise AdapterError(
            "PREVIEW_MISMATCH",
            "Order parameters or caller changed since dry-run; run a new dry-run preview before committing.",
        )
    body = f"{parts[0]}.{parts[1]}.{parts[2]}"
    expected_sig = hmac.new(_preview_secret().encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(parts[3], expected_sig):
        raise AdapterError("PREVIEW_INVALID", "Invalid preview_token signature.")

    # Single-use replay / duplicate-submit guard persisted under sessions/.
    tok_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    store = _used_token_store_path()
    try:
        store.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, int] = {}
        if store.exists():
            parsed = json.loads(store.read_text(encoding="utf-8") or "{}")
            if isinstance(parsed, dict):
                existing = {str(k): int(v) for k, v in parsed.items() if int(v) >= now - 3600}
        if tok_hash in existing:
            raise AdapterError(
                "PREVIEW_ALREADY_USED",
                "This preview_token was already committed; refusing duplicate stock-out draft.",
            )
        existing[tok_hash] = exp
        tmp = store.with_suffix(".tmp")
        tmp.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, store)
    except AdapterError:
        raise
    except OSError as exc:
        raise AdapterError("PREVIEW_STORE_ERROR", f"Cannot persist single-use token guard: {exc}")


def _erp_root() -> Path:
    return Path(os.environ.get("NUVO_ERP_ROOT") or r"D:\work\sksoft-erp")


def _powershell_bin() -> str:
    return os.environ.get("NUVO_POWERSHELL_BIN") or "powershell.exe"


def _decode_ps_bytes(raw: bytes) -> str:
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def run_powershell(script_path: Path, args: list[str], *, timeout_sec: float = 25.0) -> tuple[int, str, str]:
    """Execute a PowerShell script safely with shell=False and UTF-8 / GB18030 decoding."""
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


def ensure_session(bh: str, database: str) -> Path:
    root = _erp_root()
    bridge = root / "erp-bridge.ps1"
    if not bridge.exists():
        raise AdapterError("ERP_BRIDGE_MISSING", f"erp-bridge.ps1 not found at {bridge}")
    rc, out, err = run_powershell(bridge, ["ensure", "-Bh", bh, "-Database", database])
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


def _build_stock_query_sql(warehouse: str, item_nos: list[str]) -> str:
    quoted = ",".join(f"'{code}'" for code in item_nos)
    # Use pure-ASCII NCHAR(26032)+NCHAR(21333) for '新单' to stay immune to Windows CP936 / collation issues,
    # and frame each row with a sentinel prefix & suffix so 80-col wrapping/truncation fails loud.
    # Verified against SKSoft ERP (erp.ps1 / kcgl_w.pbd): master item table is jc_itemdata,
    # warehouse ledger qty column is kc_kczz.amount_now, and stock doc join key is m.id=d.id.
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
        if low.startswith("[err") or low.startswith("[reject") or low.startswith("[deny"):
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


def query_stock(session_file: Path, database: str, warehouse: str, item_nos: list[str]) -> dict[str, StockSnapshot]:
    erp_ps1 = _erp_root() / "erp.ps1"
    if not erp_ps1.exists():
        raise AdapterError("ERP_SCRIPT_MISSING", f"erp.ps1 not found at {erp_ps1}")
    sql = _build_stock_query_sql(warehouse, item_nos)
    rc, out, err = run_powershell(
        erp_ps1,
        ["query", "-Sql", sql, "-Database", database, "-SessionFile", str(session_file)],
    )
    if rc != 0:
        raise AdapterError("ERP_QUERY_ERROR", f"Stock query failed: {(err or out).strip()[:300]}")
    return parse_stock_query_output(out, item_nos)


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


def run_stock_new_2001(
    *,
    session_file: Path,
    database: str,
    warehouse: str,
    dept_no: str,
    items_arg: str,
    dj_no: str,
    by_man: str,
    commit: bool,
    note: str,
) -> dict[str, Any]:
    erp_ps1 = _erp_root() / "erp.ps1"
    if not erp_ps1.exists():
        raise AdapterError("ERP_SCRIPT_MISSING", f"erp.ps1 not found at {erp_ps1}")
    ps_args = [
        "stock-new",
        "-Event",
        "2001",
        "-Warehouse",
        warehouse,
        "-DeptNo",
        dept_no,
        "-Items",
        items_arg,
        "-Database",
        database,
        "-SessionFile",
        str(session_file),
    ]
    if dj_no:
        ps_args.extend(["-DjNo", dj_no])
    if by_man:
        ps_args.extend(["-ByMan", by_man])
    if commit:
        ps_args.extend(["-Commit", "-Note", note])

    rc, out, err = run_powershell(erp_ps1, ps_args)
    combined = "\n".join(x for x in (out, err) if x).strip()
    has_err_line = any(
        ln.strip().lower().startswith(("[err", "[reject", "[deny"))
        for ln in combined.splitlines()
    )
    if rc != 0 or has_err_line:
        raise AdapterError("ERP_STOCK_NEW_FAILED", combined[:500] or f"erp.ps1 exited with code {rc}")
    doc_match = re.search(r"\b(f\d{8,12})\b", combined)
    return {
        "account_no": doc_match.group(1) if doc_match else "",
        "raw_output": combined[:1500],
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    action = str(req.get("action") or "").strip()
    args = req.get("arguments") if isinstance(req.get("arguments"), dict) else {}
    caller = req.get("caller") if isinstance(req.get("caller"), dict) else {}

    database = resolve_database(args.get("database"))
    bh = resolve_erp_bh(caller, database)
    warehouse = _validate_short_code("warehouse", args.get("warehouse"), DEFAULT_WAREHOUSE)

    if action == "check_stock":
        raw_items = args.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise AdapterError("INVALID_ARG", "items must be a non-empty list of item_no strings")
        item_nos = list(dict.fromkeys(_validate_item_code(x) for x in raw_items))
        session_file = ensure_session(bh, database)
        snaps = query_stock(session_file, database, warehouse, item_nos)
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
        dept_no = _validate_short_code("dept_no", args.get("dept_no"), DEFAULT_DEPT_NO)
        dj_no = _validate_optional_text("dj_no", args.get("dj_no"))
        by_man = _validate_optional_text("by_man", args.get("by_man"))
        lines = parse_stock_lines(args.get("items"))
        commit = bool(args.get("commit", False))
        if not isinstance(args.get("commit", False), bool):
            raise AdapterError("INVALID_ARG", "commit must be a boolean")
        items_arg = format_items_arg(lines)

        note = ""
        if commit:
            note = _validate_note(args.get("note"))
            verify_and_consume_preview_token(
                str(args.get("preview_token") or ""),
                caller=caller,
                database=database,
                bh=bh,
                warehouse=warehouse,
                dept_no=dept_no,
                dj_no=dj_no,
                by_man=by_man,
                items_arg=items_arg,
            )

        requested = aggregate_requested_qty(lines)
        session_file = ensure_session(bh, database)
        snaps = query_stock(session_file, database, warehouse, list(requested.keys()))
        shortages = check_stock_sufficiency(requested, snaps)
        if shortages:
            raise AdapterError(
                "INSUFFICIENT_STOCK",
                "Stock insufficient for one or more items; refusing to create 2001 outbound draft.",
                details={
                    "database": database,
                    "warehouse": warehouse,
                    "shortages": shortages,
                },
            )

        erp_res = run_stock_new_2001(
            session_file=session_file,
            database=database,
            warehouse=warehouse,
            dept_no=dept_no,
            items_arg=items_arg,
            dj_no=dj_no,
            by_man=by_man,
            commit=commit,
            note=note,
        )
        result: dict[str, Any] = {
            "ok": True,
            "action": action,
            "mode": "commit" if commit else "dry_run",
            "database": database,
            "warehouse": warehouse,
            "dept_no": dept_no,
            "dj_no": dj_no,
            "operator": bh,
            "status_hint": "新单（未审核，不扣库存；请在桌面 011014 人工复核审单）" if commit else "预演通过（未落库）",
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
        if not commit:
            preview_token, exp_ts = mint_preview_token(
                caller=caller,
                database=database,
                bh=bh,
                warehouse=warehouse,
                dept_no=dept_no,
                dj_no=dj_no,
                by_man=by_man,
                items_arg=items_arg,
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
