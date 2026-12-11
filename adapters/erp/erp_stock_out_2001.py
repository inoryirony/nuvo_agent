#!/usr/bin/env python3
"""Backward-compatible Pulsar `kind: exec` adapter for ERP 2001 finished-goods stock-out.

Delegates all core logic to `erp_stock_draft.py` while preserving the original
2-tool `--describe` contract (`check_stock`, `stock_out_2001`) and all public
function signatures for standalone execution and existing imports.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

if __package__:
    from . import erp_stock_draft as _draft
else:
    _here = str(Path(__file__).resolve().parent)
    if _here not in sys.path:
        sys.path.insert(0, _here)
    import erp_stock_draft as _draft  # type: ignore[no-redef]

ALLOWED_DATABASES = _draft.ALLOWED_DATABASES
DEFAULT_DATABASE = _draft.DEFAULT_DATABASE
DEFAULT_WAREHOUSE = _draft.DEFAULT_WAREHOUSE
DEFAULT_DEPT_NO = _draft.DEFAULT_DEPT_NO
PREVIEW_TTL_SEC = _draft.PREVIEW_TTL_SEC
MAX_QTY = _draft.MAX_QTY
MAX_PRICE = _draft.MAX_PRICE

AdapterError = _draft.AdapterError
StockLine = _draft.StockLine
StockSnapshot = _draft.StockSnapshot

resolve_database = _draft.resolve_database
resolve_erp_bh = _draft.resolve_erp_bh
_validate_short_code = _draft._validate_short_code
_validate_item_code = _draft._validate_item_code
_validate_optional_text = _draft._validate_optional_text
_validate_note = _draft._validate_note
_parse_decimal = _draft._parse_decimal
_format_dec = _draft._format_dec
parse_stock_lines = _draft.parse_stock_lines
format_items_arg = _draft.format_items_arg
aggregate_requested_qty = _draft.aggregate_requested_qty
_preview_secret = _draft._preview_secret
_used_token_store_path = _draft._used_token_store_path
_erp_root = _draft._erp_root
_powershell_bin = _draft._powershell_bin
_decode_ps_bytes = _draft._decode_ps_bytes
run_powershell = _draft.run_powershell
ensure_session = _draft.ensure_session
_build_stock_query_sql = _draft._build_stock_query_sql
parse_stock_query_output = _draft.parse_stock_query_output
query_stock = _draft.query_stock
check_stock_sufficiency = _draft.check_stock_sufficiency
_configure_utf8_stdio = _draft._configure_utf8_stdio


def describe_tools() -> dict[str, Any]:
    all_tools = _draft.describe_tools()["tools"]
    return {
        "tools": [t for t in all_tools if t["name"] in {"check_stock", "stock_out_2001"}],
    }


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
    po_no: str = "",
) -> str:
    return _draft._preview_payload_digest(
        caller=caller,
        database=database,
        bh=bh,
        event_no="2001",
        warehouse=warehouse,
        dept_no=dept_no,
        dj_no=dj_no,
        by_man=by_man,
        po_no=po_no,
        items_arg=items_arg,
    )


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
    po_no: str = "",
    now_ts: int | None = None,
) -> tuple[str, int]:
    return _draft.mint_preview_token(
        caller=caller,
        database=database,
        bh=bh,
        event_no="2001",
        warehouse=warehouse,
        dept_no=dept_no,
        dj_no=dj_no,
        by_man=by_man,
        po_no=po_no,
        items_arg=items_arg,
        token_prefix="p2001",
        now_ts=now_ts,
    )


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
    po_no: str = "",
    now_ts: int | None = None,
) -> None:
    _draft.verify_and_consume_preview_token(
        token,
        caller=caller,
        database=database,
        bh=bh,
        event_no="2001",
        warehouse=warehouse,
        dept_no=dept_no,
        dj_no=dj_no,
        by_man=by_man,
        po_no=po_no,
        items_arg=items_arg,
        expected_prefix="p2001",
        now_ts=now_ts,
    )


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
    po_no: str = "",
) -> dict[str, Any]:
    return _draft.run_stock_new(
        event_no="2001",
        session_file=session_file,
        database=database,
        warehouse=warehouse,
        dept_no=dept_no,
        items_arg=items_arg,
        dj_no=dj_no,
        by_man=by_man,
        po_no=po_no,
        commit=commit,
        note=note,
    )


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    action = str(req.get("action") or "").strip()
    if action not in {"check_stock", "stock_out_2001"}:
        raise AdapterError("UNKNOWN_ACTION", f"Unsupported action {action!r}")

    def _run_2001_bridge(**kwargs: Any) -> dict[str, Any]:
        call_kwargs: dict[str, Any] = {
            "session_file": kwargs["session_file"],
            "database": kwargs["database"],
            "warehouse": kwargs["warehouse"],
            "dept_no": kwargs["dept_no"],
            "items_arg": kwargs["items_arg"],
            "dj_no": kwargs["dj_no"],
            "by_man": kwargs["by_man"],
            "commit": kwargs["commit"],
            "note": kwargs["note"],
        }
        if kwargs.get("po_no"):
            call_kwargs["po_no"] = kwargs["po_no"]
        return run_stock_new_2001(**call_kwargs)

    return _draft.handle_request(
        req,
        ensure_session_fn=ensure_session,
        query_stock_fn=query_stock,
        run_stock_new_fn=_run_2001_bridge,
    )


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
