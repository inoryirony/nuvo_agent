#!/usr/bin/env python3
"""Pure-Python SQL Server 2000 transaction plan builders for `erp.ps1 tx-plan`.

Keeps all business validation, SQL generation, CP936 byte-width checks, and
TOCTOU assertions in Python (unit-testable on macOS/Linux/Windows), while
`services/sksoft_erp/erp.ps1 tx-plan` remains a thin, fail-closed TDS
transport with live session, menu-permit, protected-operator, and statement
guards.

Zero third-party dependencies (stdlib only).
"""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

SESSION_YHMC_LIT = "{{SESSION_YHMC_LIT}}"
SESSION_BH_LIT = "{{SESSION_BH_LIT}}"

MAX_TX_PLAN_BYTES = 2097152
MAX_TX_PLAN_STMTS = 2500
MAX_TX_PLAN_MENUS = 10

EVENT_CDBH_MAP: dict[str, str] = {
    "1001": "011001",  # PO receipt (writes back cg_stock_detail)
    "1002": "011002",  # workshop production in
    "1003": "011002",
    "1004": "011003",  # outside processing in
    "1013": "011004",  # outside processing return
    "1005": "011005",  # misc in
    "1006": "011005",  # repair in -> misc-in menu
    "1007": "011005",  # stocktake gain -> misc-in menu
    "1010": "011001",  # sales return in -> receipt menu
    "1011": "011002",  # workshop return -> production-in menu
    "1012": "011005",  # gift in -> misc-in
    "1014": "011005",  # tool return -> misc-in
    "2002": "011008",  # production material out
    "2003": "011009",  # production supplementary out
    "2009": "011010",  # PO return out
    "2013": "011011",  # outside processing out
    "2001": "011012",  # sales/finished goods out
    "2005": "011013",  # misc out
    "2004": "011013",  # rework out -> misc-out
    "2006": "011013",  # stocktake loss -> misc-out
    "2007": "011013",  # scrap -> misc-out
    "2010": "011013",  # gift out -> misc-out
    "2014": "011011",  # outside supplementary -> outside-out
    "2015": "011013",  # tool issue -> misc-out
    "2016": "011013",  # tool loss -> misc-out
}
_TWO_SIDED_OR_UNSUPPORTED_EVENTS: dict[str, str] = {
    "1008": "event 1008 (transfer-in) is a two-sided operation - create it in the desktop ERP",
    "2008": "event 2008 (transfer-out) is a two-sided operation - create it in the desktop ERP",
    "1009": "event 1009 (bin move) is a two-sided operation - create it in the desktop ERP",
    "2011": "event 2011/2012 (branch office shipment) unsupported - use desktop ERP",
    "2012": "event 2011/2012 (branch office shipment) unsupported - use desktop ERP",
}
HAS_H_AMOUNT_EVENTS: frozenset[str] = frozenset(
    {"1001", "1002", "1004", "2009", "2013", "2001", "2002"}
)
_PLAIN_POS_DEC_RE = re.compile(r"^\d{1,9}(\.\d{1,4})?$")
_PLAN_XH_RE = re.compile(r"^\d{1,12}$")

_OP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_MENU_RE = re.compile(r"^\d{6}$")
_PERM_TARGET_RE = re.compile(r"^[A-Za-z0-9._-]{1,20}$")
_CDBH_PREFIX_RE = re.compile(r"^[0-9]{2,6}[*%]$")
_CDBH_EXACT_RE = re.compile(r"^[0-9]{2,6}$")
_ITEM_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,39}$")
_PO_NO_RE = re.compile(r"^[A-Za-z0-9._-]{1,10}$")
_DATE_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FORBIDDEN_SQL_CHARS = frozenset({"'", '"', "`", "$", "\\", ";", "~"})
_FORBIDDEN_SQL_SUBSTRINGS = ("--", "/*", "*/", "{{", "}}")


@dataclass(frozen=True)
class TxPlan:
    """Self-contained transactional SQL payload executed by `erp.ps1 tx-plan`."""

    op: str
    menu_cdbhs: tuple[str, ...]
    stmts: tuple[str, ...]
    verify_sql: str
    target: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        op = self.op.strip().lower()
        if not _OP_RE.match(op):
            raise ValueError(f"invalid tx-plan op: {self.op!r}")
        if not (1 <= len(self.menu_cdbhs) <= MAX_TX_PLAN_MENUS):
            raise ValueError(f"menu_cdbhs must have 1..{MAX_TX_PLAN_MENUS} items")
        for mc in self.menu_cdbhs:
            if not _MENU_RE.match(mc):
                raise ValueError(f"invalid menu_cdbh: {mc!r}")
        if not (1 <= len(self.stmts) <= MAX_TX_PLAN_STMTS):
            raise ValueError(f"stmts must have 1..{MAX_TX_PLAN_STMTS} items")
        for idx, stmt in enumerate(self.stmts):
            if not isinstance(stmt, str) or not stmt.strip():
                raise ValueError(f"stmts[{idx}] must be non-empty SQL string")
        if not isinstance(self.verify_sql, str) or not self.verify_sql.strip():
            raise ValueError("verify_sql must be non-empty SQL string")
        object.__setattr__(self, "op", op)
        object.__setattr__(self, "target", self.target.strip()[:120])
        object.__setattr__(self, "note", self.note.strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "menu_cdbhs": list(self.menu_cdbhs),
            "stmts": list(self.stmts),
            "verify_sql": self.verify_sql,
            "target": self.target,
            "note": self.note,
        }


def validate_tx_plan_size(plan: TxPlan) -> bytes:
    """Serialize `plan` to UTF-8 JSON and assert it fits `MAX_TX_PLAN_BYTES`."""
    raw = json.dumps(plan.to_dict(), ensure_ascii=False).encode("utf-8")
    if not (0 < len(raw) <= MAX_TX_PLAN_BYTES):
        raise ValueError(
            f"tx-plan payload size {len(raw)} bytes outside 1..{MAX_TX_PLAN_BYTES}"
        )
    return raw


@contextmanager
def write_tx_plan_file(plan: TxPlan) -> Iterator[Path]:
    """Write `plan` as UTF-8 JSON to a short-lived temp file and clean up on exit."""
    raw = validate_tx_plan_size(plan)
    with tempfile.TemporaryDirectory(prefix="nuvo_txplan_") as tmpdir:
        path = Path(tmpdir) / "tx-plan.json"
        path.write_bytes(raw)
        yield path


def sql_lit(value: str) -> str:
    """Quote a SQL Server 2000 string literal (escaping single quotes)."""
    return "'" + str(value).replace("'", "''") + "'"


def num_lit(value: int | float | Decimal | str, places: int | None = None) -> str:
    """Format a finite numeric value without scientific notation or grouping."""
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid numeric value: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"non-finite numeric value: {value!r}")
    if places is not None:
        quant = Decimal("1") if places == 0 else Decimal(10) ** (-places)
        dec = dec.quantize(quant, rounding=ROUND_HALF_UP)
        if dec == 0:
            dec = Decimal(0).quantize(quant)
        return f"{dec:.{places}f}"
    norm = format(dec, "f")
    if "." in norm:
        norm = norm.rstrip("0").rstrip(".")
    return "0" if norm in ("", "-0") else norm


def validate_cp936_field(name: str, val: str, max_bytes: int) -> None:
    """Ensure `val` round-trips losslessly through CP936/GBK and fits `max_bytes`."""
    if not val:
        return
    try:
        encoded = val.encode("gbk")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{name} contains non-CP936 characters: {val!r}") from exc
    if len(encoded) > max_bytes:
        raise ValueError(f"{name} exceeds {max_bytes} GBK bytes ({len(encoded)} bytes)")
    if encoded.decode("gbk") != val:
        raise ValueError(f"{name} is not losslessly CP936-representable: {val!r}")


def truncate_cp936(val: str, max_bytes: int) -> str:
    """Truncate `val` to at most `max_bytes` GBK/CP936 bytes without splitting a character."""
    if not val or max_bytes <= 0:
        return ""
    if len(val.encode("gbk")) <= max_bytes:
        return val
    out: list[str] = []
    used = 0
    for ch in val:
        cb = len(ch.encode("gbk"))
        if used + cb > max_bytes:
            break
        out.append(ch)
        used += cb
    return "".join(out)


def resolve_event_cdbh(event_no: str) -> str:
    """Map a single-sided stock `event_no` to its required SKSoft ERP menu code (`cdbh`)."""
    ev = str(event_no or "").strip()
    if ev in _TWO_SIDED_OR_UNSUPPORTED_EVENTS:
        raise ValueError(_TWO_SIDED_OR_UNSUPPORTED_EVENTS[ev])
    cdbh = EVENT_CDBH_MAP.get(ev)
    if not cdbh:
        raise ValueError(f"unknown event_no {ev} - see kc_event_type (1001-1014 in, 2001-2016 out)")
    return cdbh


def parse_stock_items_arg(items_text: str) -> list[dict[str, Any]]:
    """Parse `item:qty[:price[:location[:order_no[:plan_xh]]]];...` (matches `ConvertFrom-Items`)."""
    rows: list[dict[str, Any]] = []
    for part in re.split(r"[;,]", str(items_text or "")):
        raw = part.strip()
        if not raw:
            continue
        fields = raw.split(":")
        if len(fields) < 2:
            raise ValueError(
                f"bad -Items spec (want item:qty[:price[:location[:order_no[:plan_xh]]]]): {raw}"
            )
        item_no = fields[0].strip()
        qty_s = fields[1].strip()
        if not _PLAIN_POS_DEC_RE.match(qty_s) or Decimal(qty_s) <= 0:
            raise ValueError(f"bad qty (want plain positive decimal like 100 or 1.5): {raw}")
        has_price = False
        price_val = Decimal("0")
        if len(fields) >= 3 and fields[2].strip():
            price_s = fields[2].strip()
            if not _PLAIN_POS_DEC_RE.match(price_s):
                raise ValueError(f"bad price (want plain decimal): {raw}")
            price_val = Decimal(price_s)
            has_price = True
        loc = fields[3].strip() if len(fields) >= 4 else ""
        ord_no = fields[4].strip() if len(fields) >= 5 else ""
        plan_xh = fields[5].strip() if len(fields) >= 6 else ""
        if plan_xh and not _PLAN_XH_RE.match(plan_xh):
            raise ValueError(f"bad plan reference (want kc_mrp.id digits): {raw}")
        rows.append(
            {
                "item_no": item_no,
                "qty": Decimal(qty_s),
                "price": price_val if has_price else None,
                "has_price": has_price,
                "location": loc,
                "order_no": ord_no,
                "plan_xh": plan_xh,
            }
        )
    if not rows:
        raise ValueError("empty -Items")
    return rows


def validate_no_forbidden_chars(name: str, val: str) -> None:
    """Reject control characters, quotes, delimiters, comments, and sentinel chars."""
    if not val:
        return
    for ch in val:
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            raise ValueError(f"{name} contains control character (0x{code:02x})")
        if ch in _FORBIDDEN_SQL_CHARS:
            raise ValueError(f"{name} contains forbidden character {ch!r}")
    for sub in _FORBIDDEN_SQL_SUBSTRINGS:
        if sub in val:
            raise ValueError(f"{name} contains forbidden token {sub!r}")


def validate_date_ymd(name: str, val: str) -> str:
    """Validate strict YYYY-MM-DD calendar date string."""
    s = str(val or "").strip()
    if not _DATE_YMD_RE.match(s):
        raise ValueError(f"{name} must be YYYY-MM-DD, got {val!r}")
    try:
        date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid calendar date: {val!r}") from exc
    return s


def _parse_dec(name: str, raw: Any) -> Decimal:
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid {name}: {raw!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"invalid {name}: non-finite")
    return dec


def _parse_int(name: str, raw: Any) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"invalid {name}: boolean not allowed")
    s = str(raw).strip()
    if not re.fullmatch(r"-?\d+", s):
        raise ValueError(f"invalid {name}: {raw!r}")
    return int(s)


def _opt_str(obj: dict[str, Any], key: str) -> str:
    val = obj.get(key)
    return "" if val is None else str(val).strip()


def _sql_clean_expr(expr: str) -> str:
    """Strip ~, CR, LF from SQL varchar expressions so tilde-delimited sentinels stay intact."""
    return f"REPLACE(REPLACE(REPLACE({expr},'~',' '),CHAR(13),' '),CHAR(10),' ')"


def _build_perm_change_plan(op: str, target: str, cdbh: str, qx_val: int, *, note: str = "") -> TxPlan:
    bh = str(target or "").strip()
    code = str(cdbh or "").strip()
    if not bh or not _PERM_TARGET_RE.match(bh):
        raise ValueError(f"invalid target operator: {target!r}")
    if not code:
        raise ValueError("cdbh is required")
    if code.upper() == "ALL":
        cond = "1=1"
    elif _CDBH_PREFIX_RE.match(code):
        cond = f"cdbh LIKE {sql_lit(code[:-1] + '%')}"
    elif _CDBH_EXACT_RE.match(code):
        cond = f"cdbh={sql_lit(code)}"
    else:
        raise ValueError(f"bad cdbh (want 010707 / 0107* / ALL): {cdbh!r}")

    bh_lit = sql_lit(bh)
    stmts = (
        f"DELETE FROM xt_yhqx WHERE LTRIM(RTRIM(bh))={bh_lit} "
        f"AND cdbh IN (SELECT cdbh FROM xt_xtcd WHERE {cond})",
        f"INSERT xt_yhqx(bh, cdbh, lmc, qx, ks) "
        f"SELECT {bh_lit}, cdbh, lmc, {qx_val}, 1 FROM xt_xtcd WHERE {cond}",
    )
    if qx_val == 1:
        verify_sql = f"SELECT CAST(COUNT(*) AS varchar) FROM xt_yhqx WHERE LTRIM(RTRIM(bh))={bh_lit} AND qx=1"
    else:
        verify_sql = (
            "SELECT CAST(COUNT(*) AS varchar) + CHAR(126) + CAST(ISNULL(SUM(qx), 0) AS varchar) "
            f"FROM xt_yhqx WHERE LTRIM(RTRIM(bh))={bh_lit}"
        )
    return TxPlan(
        op=op,
        menu_cdbhs=("010117",),
        stmts=stmts,
        verify_sql=verify_sql,
        target=bh,
        note=note,
    )


def build_grant_plan(target: str, cdbh: str, *, note: str = "") -> TxPlan:
    """Build 010117 `xt_yhqx` grant plan (qx=1, ks=1)."""
    return _build_perm_change_plan("grant", target, cdbh, 1, note=note)


def build_revoke_plan(target: str, cdbh: str, *, note: str = "") -> TxPlan:
    """Build 010117 `xt_yhqx` revoke plan (qx=0, ks=1)."""
    return _build_perm_change_plan("revoke", target, cdbh, 0, note=note)


def build_plan_new_plan(payload: dict[str, Any], *, note: str = "") -> TxPlan:
    """Build 010601 `kc_ddjh` draft-only batch insert plan."""
    order_no = _opt_str(payload, "order_no")
    jhrq_raw = _opt_str(payload, "jhrq")
    xsgj = _opt_str(payload, "xsgj")
    client_no = _opt_str(payload, "client_no")
    client_name = _opt_str(payload, "client_name")
    scdw = _opt_str(payload, "scdw")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= 50):
        raise ValueError("items must be a list of 1..50 entries")
    if not order_no or not jhrq_raw:
        raise ValueError("order_no, jhrq and non-empty items are required")
    jhrq = validate_date_ymd("jhrq", jhrq_raw)

    validate_no_forbidden_chars("order_no", order_no)
    validate_cp936_field("order_no", order_no, 20)
    validate_no_forbidden_chars("xsgj", xsgj)
    validate_cp936_field("xsgj", xsgj, 40)
    validate_no_forbidden_chars("client_no", client_no)
    validate_cp936_field("client_no", client_no, 10)
    validate_no_forbidden_chars("client_name", client_name)
    validate_cp936_field("client_name", client_name, 80)
    validate_no_forbidden_chars("scdw", scdw)
    validate_cp936_field("scdw", scdw, 20)

    eff_note = note.strip() if note and note.strip() else _opt_str(payload, "note")
    if eff_note:
        validate_cp936_field("note", eff_note, 200)

    seen_items: set[str] = set()
    clean_items: list[dict[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, dict):
            raise ValueError("each item must be an object")
        ino = _opt_str(it, "item_no").upper()
        if not ino or not _ITEM_NO_RE.match(ino):
            raise ValueError(f"invalid item_no: {ino!r}")
        if ino in seen_items:
            raise ValueError(f"duplicate item_no in batch: {ino}")
        seen_items.add(ino)
        validate_cp936_field("item_no", ino, 40)

        qty = _parse_dec(f"scsl for {ino}", it.get("scsl"))
        if qty <= 0:
            raise ValueError(f"invalid scsl for {ino}: must be > 0")
        qty_q = qty.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        prc_raw = it.get("price")
        if prc_raw is None or str(prc_raw).strip() == "":
            prc = Decimal("0")
        else:
            prc = _parse_dec(f"price for {ino}", prc_raw)
            if prc < 0:
                raise ValueError(f"invalid price for {ino}: must be >= 0")
        prc_q = prc.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        # Match original erp.ps1: xs_money = round(qty * price, 2)
        amt_q = (qty * prc).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        rmk = _opt_str(it, "remark")
        omt = _opt_str(it, "order_mt")
        validate_no_forbidden_chars(f"remark for {ino}", rmk)
        validate_cp936_field("remark", rmk, 200)
        validate_no_forbidden_chars(f"order_mt for {ino}", omt)
        validate_cp936_field("order_mt", omt, 100)
        clean_items.append(
            {
                "item_no": ino,
                "scsl": num_lit(qty_q),
                "price": num_lit(prc_q),
                "xs_money": num_lit(amt_q),
                "remark": rmk,
                "order_mt": omt,
            }
        )

    ord_lit = sql_lit(order_no)
    jhrq_lit = sql_lit(jhrq)
    xsgj_lit = sql_lit(xsgj) if xsgj else "NULL"
    c_no_lit = sql_lit(client_no) if client_no else "NULL"
    c_name_lit = sql_lit(client_name) if client_name else "NULL"
    scdw_lit = sql_lit(scdw) if scdw else "NULL"
    in_list = ",".join(sql_lit(ci["item_no"]) for ci in clean_items)

    stmts: list[str] = [
        f"IF EXISTS (SELECT 1 FROM kc_ddjh WITH (UPDLOCK, HOLDLOCK) "
        f"WHERE order_no={ord_lit} AND item_no IN ({in_list})) "
        f"BEGIN RAISERROR('duplicate (order_no, item_no) already exists in kc_ddjh', 16, 1); "
        f"ROLLBACK TRAN; RETURN END"
    ]
    for ci in clean_items:
        ino_lit = sql_lit(ci["item_no"])
        rmk_lit = sql_lit(ci["remark"]) if ci["remark"] else "NULL"
        omt_lit = sql_lit(ci["order_mt"]) if ci["order_mt"] else "NULL"
        # Resolve item_source atomically inside the transaction (zero TOCTOU, one fewer pre-query)
        stmts.append(
            "INSERT kc_ddjh(order_no, item_no, item_source, client_no, client_name, xsgj, "
            "scsl, price, xs_money, jhrq, wcsl, status, scdw, input_date, input_man, "
            "remark, order_mt, is_sfybj) "
            f"SELECT {ord_lit}, {ino_lit}, NULLIF(RTRIM(ISNULL(i.item_source,'')), ''), "
            f"{c_no_lit}, {c_name_lit}, {xsgj_lit}, {ci['scsl']}, {ci['price']}, {ci['xs_money']}, "
            f"{jhrq_lit}, 0, '新单', {scdw_lit}, GETDATE(), {SESSION_YHMC_LIT}, "
            f"{rmk_lit}, {omt_lit}, 'n' "
            f"FROM jc_itemdata i WHERE i.item_no={ino_lit}"
        )
        stmts.append(
            "IF @@ROWCOUNT <> 1 "
            "BEGIN RAISERROR('unknown item_no in jc_itemdata', 16, 1); "
            "ROLLBACK TRAN; RETURN END"
        )

    verify_sql = (
        "SELECT 'NUVO_PLAN_ROW~' + "
        + _sql_clean_expr("RTRIM(order_no)")
        + " + '~' + UPPER(RTRIM(item_no)) + '~' + "
        + _sql_clean_expr("RTRIM(ISNULL(item_source,''))")
        + " + '~' + CAST(ISNULL(scsl,0) AS varchar(30)) + '~' + "
        + "ISNULL(CONVERT(varchar(10), jhrq, 120), '') + '~' + "
        + _sql_clean_expr("RTRIM(ISNULL(status,''))")
        + " + '~' + "
        + _sql_clean_expr("RTRIM(ISNULL(input_man,''))")
        + f" + '~END' FROM kc_ddjh WHERE order_no={ord_lit} AND item_no IN ({in_list}) ORDER BY item_no"
    )
    return TxPlan(
        op="plan-new",
        menu_cdbhs=("010601",),
        stmts=tuple(stmts),
        verify_sql=verify_sql,
        target=order_no,
        note=eff_note,
    )


def build_po_confirm_plan(
    payload: dict[str, Any],
    *,
    commit: bool = False,
    note: str = "",
) -> TxPlan:
    """Build 010707 / 010708 `cg_stock_master/detail` confirmation plan."""
    stage = _opt_str(payload, "stage").lower()
    if stage == "buyer_confirm":
        cdbh = "010707"
        from_status = "新单"
        to_status = "采购员确认"
        is_audit = False
    elif stage == "audit_confirm":
        cdbh = "010708"
        from_status = "采购员确认"
        to_status = "已确认"
        is_audit = True
    else:
        raise ValueError(f"invalid stage: {stage!r} (allowed: buyer_confirm, audit_confirm)")

    raw_nos = payload.get("po_nos")
    if not isinstance(raw_nos, list) or not (1 <= len(raw_nos) <= 50):
        raise ValueError("po_nos must have 1..50 items")
    clean_nos: list[str] = []
    seen_nos: set[str] = set()
    for pn in raw_nos:
        p_str = "" if pn is None else str(pn).strip()
        if not p_str or not _PO_NO_RE.match(p_str):
            raise ValueError(f"bad po_no: {p_str!r}")
        if p_str in seen_nos:
            raise ValueError(f"duplicate po_no: {p_str}")
        seen_nos.add(p_str)
        clean_nos.append(p_str)

    has_cnt = payload.get("expected_line_count") is not None
    raw_amt = payload.get("expected_total_amount")
    raw_qty = payload.get("expected_total_qty")
    has_amt = raw_amt is not None and str(raw_amt).strip() != ""
    has_qty = raw_qty is not None and str(raw_qty).strip() != ""
    if commit and not (has_cnt and has_amt and has_qty):
        raise ValueError(
            "commit requires expected_line_count, expected_total_amount, and expected_total_qty"
        )

    exp_cnt = 0
    exp_amt = Decimal("0")
    exp_qty = Decimal("0")
    if has_cnt:
        exp_cnt = _parse_int("expected_line_count", payload.get("expected_line_count"))
        if exp_cnt < 1:
            raise ValueError("invalid expected_line_count: must be >= 1")
    if has_amt:
        exp_amt = _parse_dec("expected_total_amount", raw_amt)
        if exp_amt < 0:
            raise ValueError("invalid expected_total_amount: must be >= 0")
    if has_qty:
        exp_qty = _parse_dec("expected_total_qty", raw_qty)
        if exp_qty < 0:
            raise ValueError("invalid expected_total_qty: must be >= 0")

    eff_note = note.strip() if note and note.strip() else _opt_str(payload, "note")
    in_list = ",".join(sql_lit(p) for p in clean_nos)
    expected_cnt = len(clean_nos)
    from_lit = sql_lit(from_status)
    to_lit = sql_lit(to_status)

    stmts: list[str] = [
        f"IF (SELECT COUNT(*) FROM cg_stock_master WITH (UPDLOCK, HOLDLOCK) "
        f"WHERE stock_no IN ({in_list}) AND LTRIM(RTRIM(ISNULL(status,'')))={from_lit}) <> {expected_cnt} "
        f"BEGIN RAISERROR('po-confirm precheck failed: missing or status changed', 16, 1); "
        f"ROLLBACK TRAN; RETURN END",
        f"IF (SELECT COUNT(DISTINCT stock_no) FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) "
        f"WHERE stock_no IN ({in_list})) <> {expected_cnt} "
        f"BEGIN RAISERROR('po-confirm precheck failed: empty detail lines', 16, 1); "
        f"ROLLBACK TRAN; RETURN END",
    ]
    if not is_audit:
        stmts.append(
            f"IF EXISTS (SELECT 1 FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) "
            f"WHERE stock_no IN ({in_list}) "
            f"AND LTRIM(RTRIM(ISNULL(status,''))) IN ('已确认','已完成','已取消')) "
            f"BEGIN RAISERROR('po-confirm precheck failed: detail status already confirmed or closed', 16, 1); "
            f"ROLLBACK TRAN; RETURN END"
        )
    if has_cnt and has_amt and has_qty:
        amt_lit = num_lit(exp_amt, places=2)
        qty_lit = num_lit(exp_qty, places=4)
        stmts.append(
            f"IF NOT EXISTS (SELECT 1 FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) "
            f"WHERE stock_no IN ({in_list}) HAVING COUNT(*)={exp_cnt} "
            f"AND CAST(ISNULL(SUM(COALESCE(sum_money, money, 0)), 0) AS decimal(18,2))=CAST({amt_lit} AS decimal(18,2)) "
            f"AND CAST(ISNULL(SUM(ISNULL(amount, 0)), 0) AS decimal(18,4))=CAST({qty_lit} AS decimal(18,4))) "
            f"BEGIN RAISERROR('po-confirm precheck failed: line_count/amount/qty changed before commit', 16, 1); "
            f"ROLLBACK TRAN; RETURN END"
        )

    if is_audit:
        stmts.append(
            f"UPDATE cg_stock_master SET status={to_lit}, ok_man={SESSION_YHMC_LIT}, ok_date=GETDATE() "
            f"WHERE stock_no IN ({in_list}) AND LTRIM(RTRIM(ISNULL(status,'')))={from_lit}"
        )
        stmts.append(
            f"IF @@ROWCOUNT <> {expected_cnt} "
            f"BEGIN RAISERROR('po-confirm master rowcount mismatch', 16, 1); "
            f"ROLLBACK TRAN; RETURN END"
        )
        stmts.append(f"UPDATE cg_stock_detail SET status={to_lit} WHERE stock_no IN ({in_list})")
        stmts.append(
            f"IF @@ROWCOUNT < {expected_cnt} "
            f"BEGIN RAISERROR('po-confirm detail rowcount mismatch', 16, 1); "
            f"ROLLBACK TRAN; RETURN END"
        )
        det_match_expr = f"SUM(CASE WHEN LTRIM(RTRIM(ISNULL(d.status,'')))={to_lit} THEN 1 ELSE 0 END)"
    else:
        stmts.append(
            f"UPDATE cg_stock_master SET status={to_lit} "
            f"WHERE stock_no IN ({in_list}) AND LTRIM(RTRIM(ISNULL(status,'')))={from_lit}"
        )
        stmts.append(
            f"IF @@ROWCOUNT <> {expected_cnt} "
            f"BEGIN RAISERROR('po-confirm master rowcount mismatch', 16, 1); "
            f"ROLLBACK TRAN; RETURN END"
        )
        det_match_expr = (
            "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(d.status,''))) NOT IN ('已确认','已完成','已取消') "
            "THEN 1 ELSE 0 END)"
        )

    if has_cnt and has_amt and has_qty:
        amt_lit = num_lit(exp_amt, places=2)
        qty_lit = num_lit(exp_qty, places=4)
        stmts.append(
            f"IF NOT EXISTS (SELECT 1 FROM cg_stock_detail WHERE stock_no IN ({in_list}) "
            f"HAVING COUNT(*)={exp_cnt} "
            f"AND CAST(ISNULL(SUM(COALESCE(sum_money, money, 0)), 0) AS decimal(18,2))=CAST({amt_lit} AS decimal(18,2)) "
            f"AND CAST(ISNULL(SUM(ISNULL(amount, 0)), 0) AS decimal(18,4))=CAST({qty_lit} AS decimal(18,4))) "
            f"BEGIN RAISERROR('po-confirm verify failed: line_count/amount/qty changed before commit', 16, 1); "
            f"ROLLBACK TRAN; RETURN END"
        )

    verify_sql = (
        "SELECT 'NUVO_PO_CONFIRM_ROW~' + LTRIM(RTRIM(m.stock_no)) + '~' + "
        + _sql_clean_expr("LTRIM(RTRIM(ISNULL(m.status,'')))")
        + " + '~' + "
        + _sql_clean_expr("LTRIM(RTRIM(ISNULL(m.ok_man,'')))")
        + " + '~' + CAST(ISNULL(da.d_total,0) AS varchar(16)) + '~' + "
        + "CAST(ISNULL(da.d_matched,0) AS varchar(16)) + '~END' "
        + "FROM cg_stock_master m LEFT JOIN ("
        + f"SELECT d.stock_no, COUNT(*) AS d_total, {det_match_expr} AS d_matched "
        + f"FROM cg_stock_detail d WHERE d.stock_no IN ({in_list}) GROUP BY d.stock_no"
        + f") da ON da.stock_no = m.stock_no WHERE m.stock_no IN ({in_list}) ORDER BY m.stock_no"
    )
    target = ",".join(clean_nos)[:120]
    return TxPlan(
        op="po-confirm",
        menu_cdbhs=(cdbh,),
        stmts=tuple(stmts),
        verify_sql=verify_sql,
        target=target,
        note=eff_note,
    )


def build_mrp_compile_plan(
    payload: dict[str, Any],
    *,
    commit: bool = False,
    note: str = "",
) -> TxPlan:
    """Build 010604 `kc_ddjh -> @mrp_tmp -> kc_mrp` BOM explosion compile plan."""
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= 20):
        raise ValueError("items must have 1..20 entries")

    clean_pairs: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for it in raw_items:
        if not isinstance(it, dict):
            raise ValueError("each item must be an object")
        ord_no = _opt_str(it, "order_no")
        ino = _opt_str(it, "item_no")
        if not ord_no or not ino:
            raise ValueError("each item requires non-empty order_no and item_no")
        validate_no_forbidden_chars("order_no", ord_no)
        validate_no_forbidden_chars("item_no", ino)
        validate_cp936_field("order_no", ord_no, 20)
        validate_cp936_field("item_no", ino, 40)
        pkey = (ord_no.upper(), ino.upper())
        if pkey in seen_pairs:
            raise ValueError(f"duplicate (order_no, item_no) in batch: {ord_no} / {ino}")
        seen_pairs.add(pkey)

        has_exp = "expected_mrp_cnt" in it and it.get("expected_mrp_cnt") is not None
        if commit and not has_exp:
            raise ValueError(
                f"commit requires expected_* baseline fields for item: {ord_no} / {ino}"
            )
        exp_obj: dict[str, Any] | None = None
        if has_exp:
            exp_scsl = _parse_dec("expected_scsl", it.get("expected_scsl"))
            if exp_scsl <= 0:
                raise ValueError("invalid expected_scsl: must be > 0")
            exp_sum = _parse_dec("expected_sum_xqsl", it.get("expected_sum_xqsl"))
            if exp_sum < 0:
                raise ValueError("invalid expected_sum_xqsl: must be >= 0")
            exp_cnt = _parse_int("expected_mrp_cnt", it.get("expected_mrp_cnt"))
            if not (2 <= exp_cnt <= 5000):
                raise ValueError("invalid expected_mrp_cnt: must be 2..5000")
            exp_lvl = _parse_int("expected_max_lvl", it.get("expected_max_lvl"))
            if not (2 <= exp_lvl <= 20):
                raise ValueError("invalid expected_max_lvl: must be 2..20")
            exp_counts: dict[str, int] = {}
            for key in (
                "expected_m_cnt",
                "expected_w_cnt",
                "expected_x_cnt",
                "expected_rkbj_n_cnt",
                "expected_client_no_cnt",
                "expected_custom2_yes_cnt",
            ):
                val = _parse_int(key, it.get(key))
                if val < 0:
                    raise ValueError(f"invalid {key}: must be >= 0")
                exp_counts[key] = val
            exp_obj = {
                "scsl": num_lit(exp_scsl),
                "sum_xqsl": num_lit(exp_sum),
                "mrp_cnt": exp_cnt,
                "max_lvl": exp_lvl,
                **exp_counts,
            }
        clean_pairs.append({"order_no": ord_no, "item_no": ino, "expected": exp_obj})

    clean_pairs.sort(key=lambda x: (x["order_no"].upper(), x["item_no"].upper()))
    eff_note = note.strip() if note and note.strip() else _opt_str(payload, "note")
    target = ",".join(f"{cp['order_no']}:{cp['item_no']}" for cp in clean_pairs)[:120]

    stmts: list[str] = [
        "SET NOCOUNT ON",
        "DECLARE @mrp_tmp TABLE (order_no varchar(20), m_item_no varchar(40), f_item_no varchar(40), "
        "item_no varchar(40), r_amount_theory decimal(18,4), r_amount decimal(18,4), r_date datetime, "
        "item_source varchar(1), dept_no varchar(20), warehouse varchar(20), remark varchar(200), "
        "supply_no varchar(20), item_custom2 varchar(30), split_level int)",
        "DECLARE @lvl int",
        "DECLARE @rc int",
        "DECLARE @tot int",
        "DECLARE @m_src varchar(1)",
    ]
    ddjh_preds: list[str] = []
    mrp_preds: list[str] = []
    for cp in clean_pairs:
        ord_lit = sql_lit(cp["order_no"])
        ino_lit = sql_lit(cp["item_no"])
        ddjh_preds.append(f"(d.order_no={ord_lit} AND d.item_no={ino_lit})")
        mrp_preds.append(f"(m.order_no={ord_lit} AND m.m_item_no={ino_lit})")
        stmts.extend(
            [
                f"IF (SELECT COUNT(*) FROM kc_ddjh WITH (UPDLOCK, HOLDLOCK) "
                f"WHERE order_no={ord_lit} AND item_no={ino_lit}) <> 1 "
                f"BEGIN RAISERROR('mrp-compile precheck failed: kc_ddjh missing or duplicated', 16, 1); "
                f"ROLLBACK TRAN; RETURN END",
                f"IF (SELECT COUNT(*) FROM kc_ddjh "
                f"WHERE order_no={ord_lit} AND item_no={ino_lit} "
                f"AND LTRIM(RTRIM(ISNULL(status,'')))='已审核') <> 1 "
                f"BEGIN RAISERROR('mrp-compile precheck failed: kc_ddjh not 已审核', 16, 1); "
                f"ROLLBACK TRAN; RETURN END",
                f"IF EXISTS (SELECT 1 FROM kc_ddjh "
                f"WHERE order_no={ord_lit} AND item_no={ino_lit} "
                f"AND LTRIM(RTRIM(ISNULL(status,'')))='已审核' AND ISNULL(scsl,0) <= 0) "
                f"BEGIN RAISERROR('mrp-compile precheck failed: scsl must be > 0', 16, 1); "
                f"ROLLBACK TRAN; RETURN END",
                f"IF EXISTS (SELECT 1 FROM kc_mrp WITH (UPDLOCK, HOLDLOCK) "
                f"WHERE order_no={ord_lit} AND m_item_no={ino_lit}) "
                f"BEGIN RAISERROR('mrp-compile precheck failed: kc_mrp rows already exist', 16, 1); "
                f"ROLLBACK TRAN; RETURN END",
                f"IF NOT EXISTS (SELECT 1 FROM jc_itemdata WHERE item_no={ino_lit}) "
                f"BEGIN RAISERROR('mrp-compile precheck failed: item_no missing in jc_itemdata', 16, 1); "
                f"ROLLBACK TRAN; RETURN END",
                f"IF NOT EXISTS (SELECT 1 FROM jc_bom WHERE f_item_no={ino_lit}) "
                f"BEGIN RAISERROR('mrp-compile precheck failed: product has no BOM in jc_bom', 16, 1); "
                f"ROLLBACK TRAN; RETURN END",
            ]
        )
        exp = cp["expected"]
        if exp is not None:
            stmts.append(
                f"IF NOT EXISTS (SELECT 1 FROM kc_ddjh "
                f"WHERE order_no={ord_lit} AND item_no={ino_lit} "
                f"AND CAST(ISNULL(scsl,0) AS decimal(18,4)) = CAST({exp['scsl']} AS decimal(18,4))) "
                f"BEGIN RAISERROR('mrp-compile failed: TOCTOU scsl changed before commit', 16, 1); "
                f"ROLLBACK TRAN; RETURN END"
            )
        stmts.extend(
            [
                "DELETE FROM @mrp_tmp WHERE 1=1",
                "INSERT INTO @mrp_tmp (order_no, m_item_no, f_item_no, item_no, r_amount_theory, "
                "r_amount, r_date, item_source, dept_no, warehouse, remark, supply_no, item_custom2, split_level) "
                "SELECT LTRIM(RTRIM(d.order_no)), LTRIM(RTRIM(d.item_no)), LTRIM(RTRIM(d.item_no)), "
                "LTRIM(RTRIM(d.item_no)), CAST(d.scsl AS decimal(18,4)), CAST(d.scsl AS decimal(18,4)), "
                "d.jhrq, LEFT(LTRIM(RTRIM(ISNULL(i.item_source,''))),1), "
                "LTRIM(RTRIM(ISNULL(i.produce_shop,''))), LTRIM(RTRIM(ISNULL(i.warehouse,''))), "
                "ISNULL(d.remark,''), LTRIM(RTRIM(ISNULL(i.supply_no,''))), "
                "LTRIM(RTRIM(ISNULL(i.custom2,''))), 1 "
                "FROM kc_ddjh d INNER JOIN jc_itemdata i ON d.item_no=i.item_no "
                f"WHERE d.order_no={ord_lit} AND d.item_no={ino_lit} "
                "AND LTRIM(RTRIM(ISNULL(d.status,'')))='已审核'",
                "SET @rc = @@ROWCOUNT",
                "SET @tot = @rc",
                "SET @lvl = 1",
                "WHILE @rc > 0 AND @lvl <= 20",
                "BEGIN",
                "IF EXISTS (SELECT 1 FROM @mrp_tmp t INNER JOIN jc_bom b ON b.f_item_no=t.item_no "
                "LEFT JOIN jc_itemdata a ON a.item_no=b.item_no WHERE t.split_level=@lvl "
                "AND (t.split_level = 1 OR UPPER(LTRIM(RTRIM(ISNULL(t.item_source,'')))) <> 'X') "
                "AND a.item_no IS NULL) "
                "BEGIN RAISERROR('mrp-compile failed: BOM child missing in jc_itemdata', 16, 1); "
                "ROLLBACK TRAN; RETURN END",
                "IF EXISTS (SELECT 1 FROM @mrp_tmp t INNER JOIN jc_bom b ON b.f_item_no=t.item_no "
                "WHERE t.split_level=@lvl "
                "AND (t.split_level = 1 OR UPPER(LTRIM(RTRIM(ISNULL(t.item_source,'')))) <> 'X') "
                "AND (ISNULL(b.amount,0) < 0 OR ISNULL(b.fpl,0) < 0)) "
                "BEGIN RAISERROR('mrp-compile failed: negative BOM amount or scrap rate', 16, 1); "
                "ROLLBACK TRAN; RETURN END",
                "INSERT INTO @mrp_tmp (order_no, m_item_no, f_item_no, item_no, r_amount_theory, "
                "r_amount, r_date, item_source, dept_no, warehouse, remark, supply_no, item_custom2, split_level) "
                "SELECT t.order_no, t.m_item_no, LTRIM(RTRIM(b.f_item_no)), LTRIM(RTRIM(b.item_no)), "
                "ROUND(CAST(ISNULL(b.amount,0) AS decimal(18,4)), 0), "
                "CAST(t.r_amount * CAST(ISNULL(b.amount,0) AS decimal(18,6)) * "
                "(CAST(1 AS decimal(18,6)) + CAST(ISNULL(b.fpl,0) AS decimal(18,6))) AS decimal(18,4)), "
                "t.r_date, LEFT(LTRIM(RTRIM(ISNULL(a.item_source,''))),1), "
                "LTRIM(RTRIM(ISNULL(a.produce_shop,''))), LTRIM(RTRIM(ISNULL(a.warehouse,''))), "
                "t.remark, LTRIM(RTRIM(ISNULL(a.supply_no,''))), LTRIM(RTRIM(ISNULL(a.custom2,''))), @lvl + 1 "
                "FROM @mrp_tmp t INNER JOIN jc_bom b ON b.f_item_no=t.item_no "
                "INNER JOIN jc_itemdata a ON a.item_no=b.item_no WHERE t.split_level = @lvl "
                "AND (t.split_level = 1 OR UPPER(LTRIM(RTRIM(ISNULL(t.item_source,'')))) <> 'X')",
                "SET @rc = @@ROWCOUNT",
                "SET @tot = @tot + @rc",
                "IF @tot > 5000 "
                "BEGIN RAISERROR('mrp-compile failed: BOM explosion exceeded 5000 rows', 16, 1); "
                "ROLLBACK TRAN; RETURN END",
                "SET @lvl = @lvl + 1",
                "END",
                "IF @lvl > 20 AND @rc > 0 "
                "BEGIN RAISERROR('mrp-compile failed: BOM depth exceeded 20 levels', 16, 1); "
                "ROLLBACK TRAN; RETURN END",
                "SET @m_src = ''",
                f"SELECT @m_src = LEFT(UPPER(LTRIM(RTRIM(ISNULL(item_source,'')))),1) "
                f"FROM jc_itemdata WHERE item_no={ino_lit}",
                "INSERT INTO kc_mrp (order_no, m_item_no, f_item_no, scsl, item_no, item_source, rkbj, "
                "dept_no, warehouse, one_sl, xqsl, xqrq, bzrq, bz_man, ok_man, ok_date, sfsl, flrq, "
                "update_man, remark, custom4, custom5, client_no, custom2, status) "
                "SELECT order_no, m_item_no, f_item_no, 0, item_no, item_source, "
                "CASE WHEN LOWER(item_custom2)='n' THEN 'n' ELSE 'y' END, dept_no, warehouse, "
                "r_amount_theory, CEILING(r_amount), r_date, "
                f"CAST(CONVERT(varchar(10), GETDATE(), 120) AS datetime), {SESSION_YHMC_LIT}, '', NULL, 0, NULL, "
                "'', remark, CEILING(r_amount), split_level, "
                "CASE WHEN UPPER(item_source)='X' THEN NULLIF(supply_no,'') ELSE NULL END, "
                "CASE WHEN UPPER(item_source)='X' AND @m_src='X' AND item_no=m_item_no THEN '是' "
                "WHEN UPPER(item_source)='X' THEN '否' ELSE NULL END, '新计划' FROM @mrp_tmp",
                "IF @@ROWCOUNT < 2 "
                "BEGIN RAISERROR('mrp-compile failed: fewer than 2 kc_mrp rows inserted', 16, 1); "
                "ROLLBACK TRAN; RETURN END",
            ]
        )
        if exp is not None:
            stmts.append(
                f"IF NOT EXISTS (SELECT 1 FROM kc_mrp WHERE order_no={ord_lit} AND m_item_no={ino_lit} "
                f"HAVING COUNT(*)={exp['mrp_cnt']} "
                f"AND MAX(CAST(ISNULL(custom5,0) AS int))={exp['max_lvl']} "
                f"AND SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(item_source,''))))='M' THEN 1 ELSE 0 END)={exp['expected_m_cnt']} "
                f"AND SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(item_source,''))))='W' THEN 1 ELSE 0 END)={exp['expected_w_cnt']} "
                f"AND SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(item_source,''))))='X' THEN 1 ELSE 0 END)={exp['expected_x_cnt']} "
                f"AND CAST(ISNULL(SUM(ISNULL(xqsl,0)),0) AS decimal(38,4))=CAST({exp['sum_xqsl']} AS decimal(38,4)) "
                f"AND SUM(CASE WHEN LOWER(LTRIM(RTRIM(ISNULL(rkbj,''))))='n' THEN 1 ELSE 0 END)={exp['expected_rkbj_n_cnt']} "
                f"AND SUM(CASE WHEN LTRIM(RTRIM(ISNULL(client_no,'')))<>'' THEN 1 ELSE 0 END)={exp['expected_client_no_cnt']} "
                f"AND SUM(CASE WHEN LTRIM(RTRIM(ISNULL(custom2,'')))='是' THEN 1 ELSE 0 END)={exp['expected_custom2_yes_cnt']}) "
                "BEGIN RAISERROR('mrp-compile failed: TOCTOU baseline mismatch before commit', 16, 1); "
                "ROLLBACK TRAN; RETURN END"
            )
        stmts.extend(
            [
                f"UPDATE kc_ddjh SET status = '已编制' "
                f"WHERE order_no={ord_lit} AND item_no={ino_lit} "
                f"AND LTRIM(RTRIM(ISNULL(status,'')))='已审核'",
                "IF @@ROWCOUNT <> 1 "
                "BEGIN RAISERROR('mrp-compile failed: kc_ddjh status update rowcount mismatch', 16, 1); "
                "ROLLBACK TRAN; RETURN END",
            ]
        )

    ddjh_where = " OR ".join(ddjh_preds)
    mrp_where = " OR ".join(mrp_preds)
    verify_sql = (
        "SELECT 'NUVO_MRP_COMPILE_ROW~' + "
        + _sql_clean_expr("LTRIM(RTRIM(d.order_no))")
        + " + '~' + "
        + _sql_clean_expr("LTRIM(RTRIM(d.item_no))")
        + " + '~' + "
        + _sql_clean_expr("LTRIM(RTRIM(ISNULL(d.status,'')))")
        + " + '~' + CAST(ISNULL(ma.mrp_cnt,0) AS varchar(16)) + '~' + "
        + "CAST(ISNULL(ma.max_lvl,0) AS varchar(16)) + '~' + "
        + "CAST(ISNULL(ma.m_cnt,0) AS varchar(16)) + '~' + "
        + "CAST(ISNULL(ma.w_cnt,0) AS varchar(16)) + '~' + "
        + "CAST(ISNULL(ma.x_cnt,0) AS varchar(16)) + '~' + "
        + "CAST(CAST(ISNULL(ma.sum_xqsl,0) AS decimal(38,4)) AS varchar(40)) + '~' + "
        + "CAST(ISNULL(ma.rkbj_n_cnt,0) AS varchar(16)) + '~' + "
        + "CAST(ISNULL(ma.client_no_cnt,0) AS varchar(16)) + '~' + "
        + "CAST(ISNULL(ma.custom2_yes_cnt,0) AS varchar(16)) + '~END' "
        + "FROM kc_ddjh d LEFT JOIN ("
        + "SELECT LTRIM(RTRIM(m.order_no)) AS order_no, LTRIM(RTRIM(m.m_item_no)) AS m_item_no, "
        + "COUNT(*) AS mrp_cnt, MAX(CAST(ISNULL(m.custom5,0) AS int)) AS max_lvl, "
        + "SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(m.item_source,''))))='M' THEN 1 ELSE 0 END) AS m_cnt, "
        + "SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(m.item_source,''))))='W' THEN 1 ELSE 0 END) AS w_cnt, "
        + "SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(m.item_source,''))))='X' THEN 1 ELSE 0 END) AS x_cnt, "
        + "SUM(ISNULL(m.xqsl,0)) AS sum_xqsl, "
        + "SUM(CASE WHEN LOWER(LTRIM(RTRIM(ISNULL(m.rkbj,''))))='n' THEN 1 ELSE 0 END) AS rkbj_n_cnt, "
        + "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(m.client_no,'')))<>'' THEN 1 ELSE 0 END) AS client_no_cnt, "
        + "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(m.custom2,'')))='是' THEN 1 ELSE 0 END) AS custom2_yes_cnt "
        + f"FROM kc_mrp m WHERE {mrp_where} GROUP BY LTRIM(RTRIM(m.order_no)), LTRIM(RTRIM(m.m_item_no))"
        + ") ma ON ma.order_no = LTRIM(RTRIM(d.order_no)) AND ma.m_item_no = LTRIM(RTRIM(d.item_no)) "
        + f"WHERE {ddjh_where} ORDER BY LTRIM(RTRIM(d.order_no)), LTRIM(RTRIM(d.item_no))"
    )
    return TxPlan(
        op="mrp-compile",
        menu_cdbhs=("010604",),
        stmts=tuple(stmts),
        verify_sql=verify_sql,
        target=target,
        note=eff_note,
    )


def build_cg_plan_new_plan(payload: dict[str, Any], *, note: str = "") -> TxPlan:
    """Build 010701 / 010611 `cg_plan_account` draft-only batch insert plan."""
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= 50):
        raise ValueError("items must have 1..50 entries")

    group_by_buyer = True
    if "group_by_buyer" in payload and payload.get("group_by_buyer") is not None:
        group_by_buyer = bool(payload.get("group_by_buyer"))

    xq_start = _opt_str(payload, "xqstardate")
    xq_end = _opt_str(payload, "xqenddate")
    if xq_start:
        xq_start = validate_date_ymd("xqstardate", xq_start)
    if xq_end:
        xq_end = validate_date_ymd("xqenddate", xq_end)

    eff_note = note.strip() if note and note.strip() else _opt_str(payload, "note")
    if eff_note:
        validate_cp936_field("note", eff_note, 200)

    seen_items: set[str] = set()
    clean_items: list[dict[str, Any]] = []
    sup_map: dict[str, str] = {}
    for row_idx, it in enumerate(raw_items, start=1):
        if not isinstance(it, dict):
            raise ValueError("each item must be an object")
        ino = _opt_str(it, "item_no").upper()
        if not ino or not _ITEM_NO_RE.match(ino):
            raise ValueError(f"invalid item_no: {ino!r}")
        if ino in seen_items:
            raise ValueError(f"duplicate item_no in batch: {ino}")
        seen_items.add(ino)
        validate_cp936_field("item_no", ino, 40)

        c_no = _opt_str(it, "client_no")
        if c_no:
            validate_no_forbidden_chars(f"client_no for {ino}", c_no)
            validate_cp936_field("client_no", c_no, 20)
            sup_map.setdefault(c_no.upper(), c_no)

        cgy = _opt_str(it, "cgy")
        if cgy:
            validate_no_forbidden_chars(f"cgy for {ino}", cgy)
            validate_cp936_field("cgy", cgy, 10)

        yq_raw = _opt_str(it, "yqdhrq")
        if not yq_raw:
            raise ValueError(f"yqdhrq is required for {ino}")
        yq_str = validate_date_ymd(f"yqdhrq for {ino}", yq_raw)

        jhsl = _parse_dec(f"jhsl for {ino}", it.get("jhsl"))
        if jhsl <= 0:
            raise ValueError(f"invalid jhsl for {ino}: must be > 0")

        def _opt_nonneg(field: str, _it: dict[str, Any] = it, _ino: str = ino) -> Decimal:
            rv = _it.get(field)
            if rv is None or str(rv).strip() == "":
                return Decimal("0")
            dv = _parse_dec(f"{field} for {_ino}", rv)
            if dv < 0:
                raise ValueError(f"invalid {field} for {_ino}: must be >= 0")
            return dv

        ptax = _opt_nonneg("price_tax")
        xqsl = _opt_nonneg("xqsl")
        jhrkc = _opt_nonneg("jhrkcsl")
        ztsl = _opt_nonneg("ztsl")
        ql_raw = it.get("qlsl")
        qlsl = Decimal("0") if (ql_raw is None or str(ql_raw).strip() == "") else _parse_dec(f"qlsl for {ino}", ql_raw)

        rmk = _opt_str(it, "remark")
        if rmk:
            validate_no_forbidden_chars(f"remark for {ino}", rmk)
            validate_cp936_field("remark", rmk, 100)

        clean_items.append(
            {
                "idx": row_idx,
                "item_no": ino,
                "client_no": c_no,
                "cgy": cgy,
                "yqdhrq": yq_str,
                "jhsl": num_lit(jhsl, places=2),
                "price_tax": num_lit(ptax, places=4),
                "xqsl": num_lit(xqsl, places=2),
                "jhrkcsl": num_lit(jhrkc, places=2),
                "ztsl": num_lit(ztsl, places=2),
                "qlsl": num_lit(qlsl, places=2),
                "remark": rmk,
                "group_key": cgy.upper() if group_by_buyer else "__ALL__",
            }
        )

    group_order: list[str] = []
    group_idx_map: dict[str, int] = {}
    for ci in sorted(clean_items, key=lambda x: (x["group_key"], x["idx"])):
        gk = ci["group_key"]
        if gk not in group_idx_map:
            group_idx_map[gk] = len(group_order)
            group_order.append(gk)
    group_count = len(group_order)
    if group_count > 50:
        raise ValueError("too many buyer groups (max 50)")

    item_in_list = ",".join(sql_lit(ci["item_no"]) for ci in clean_items)
    xq_start_lit = sql_lit(xq_start) if xq_start else "NULL"
    xq_end_lit = sql_lit(xq_end) if xq_end else "NULL"

    stmts: list[str] = [
        "SET NOCOUNT ON",
        # In-transaction master existence checks (zero TOCTOU, fewer pre-queries)
        f"IF (SELECT COUNT(DISTINCT UPPER(RTRIM(item_no))) FROM jc_itemdata "
        f"WHERE item_no IN ({item_in_list})) <> {len(clean_items)} "
        f"BEGIN RAISERROR('cg-plan-new failed: unknown item_no in jc_itemdata', 16, 1); "
        f"ROLLBACK TRAN; RETURN END",
    ]
    if sup_map:
        sup_in_list = ",".join(sql_lit(sup_map[k]) for k in sorted(sup_map))
        stmts.append(
            f"IF (SELECT COUNT(DISTINCT UPPER(RTRIM(client_no))) FROM cg_supply_info "
            f"WHERE client_no IN ({sup_in_list})) <> {len(sup_map)} "
            f"BEGIN RAISERROR('cg-plan-new failed: unknown client_no in cg_supply_info', 16, 1); "
            f"ROLLBACK TRAN; RETURN END"
        )

    stmts.extend(
        [
            "DECLARE @today8 char(8)",
            "SET @today8 = CONVERT(char(8), GETDATE(), 112)",
            "DECLARE @bzrq datetime",
            "SET @bzrq = CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120), 120)",
            "DECLARE @max_no varchar(20)",
            "DECLARE @seq int",
            "SELECT @max_no = MAX(RTRIM(plan_no)) FROM cg_plan_account WITH (UPDLOCK, HOLDLOCK) "
            "WHERE LEFT(plan_no, 8) = @today8 AND LEN(RTRIM(plan_no)) = 10 "
            "AND SUBSTRING(plan_no, 9, 2) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
            "IF @max_no IS NULL OR LEN(@max_no) < 10 SET @seq = 1 "
            "ELSE SET @seq = CAST(SUBSTRING(@max_no, 9, 2) AS int) + 1",
            f"IF (@seq + {group_count - 1}) > 99 "
            f"BEGIN RAISERROR('cg-plan-new failed: daily plan_no sequence exhausted (>99)', 16, 1); "
            f"ROLLBACK TRAN; RETURN END",
        ]
    )

    pno_vars: list[str] = []
    for g in range(group_count):
        pv = f"@pno_{g}"
        pno_vars.append(pv)
        stmts.extend(
            [
                f"DECLARE {pv} char(10)",
                f"SET {pv} = @today8 + RIGHT('00' + CAST(@seq + {g} AS varchar(4)), 2)",
                f"IF EXISTS (SELECT 1 FROM cg_plan_account WITH (UPDLOCK, HOLDLOCK) WHERE plan_no = {pv}) "
                f"BEGIN RAISERROR('cg-plan-new failed: plan_no collision', 16, 1); "
                f"ROLLBACK TRAN; RETURN END",
            ]
        )

    for ci in clean_items:
        pv = f"@pno_{group_idx_map[ci['group_key']]}"
        c_no_lit = sql_lit(ci["client_no"]) if ci["client_no"] else "NULL"
        cgy_lit = sql_lit(ci["cgy"]) if ci["cgy"] else "NULL"
        rmk_lit = sql_lit(ci["remark"]) if ci["remark"] else "NULL"
        stmts.extend(
            [
                "INSERT cg_plan_account(plan_no, item_no, client_no, price_tax, jhsl, ylsl, cgbmsl, "
                "xqsl, jhrkcsl, ztsl, qlsl, xzqyjxqsl, cgy, yqdhrq, jhy, bzrq, xqstardate, xqenddate, "
                "state, shr, shrq, jsr, jsrq, remark, stock_no, record) "
                f"VALUES({pv}, {sql_lit(ci['item_no'])}, {c_no_lit}, {ci['price_tax']}, {ci['jhsl']}, 0, "
                f"{ci['jhsl']}, {ci['xqsl']}, {ci['jhrkcsl']}, {ci['ztsl']}, {ci['qlsl']}, 0, {cgy_lit}, "
                f"{sql_lit(ci['yqdhrq'])}, {SESSION_YHMC_LIT}, @bzrq, {xq_start_lit}, {xq_end_lit}, "
                f"'新计划', NULL, NULL, NULL, NULL, {rmk_lit}, NULL, NULL)",
                "IF @@ROWCOUNT <> 1 "
                "BEGIN RAISERROR('cg-plan-new failed: insert rowcount mismatch', 16, 1); "
                "ROLLBACK TRAN; RETURN END",
            ]
        )

    pno_in_list = ", ".join(pno_vars)
    verify_sql = (
        "SELECT 'NUVO_CGPLAN_ROW~' + CAST(id AS varchar(30)) + '~' + "
        + "RTRIM(ISNULL(plan_no,'')) + '~' + UPPER(RTRIM(ISNULL(item_no,''))) + '~' + "
        + _sql_clean_expr("RTRIM(ISNULL(client_no,''))")
        + " + '~' + "
        + _sql_clean_expr("RTRIM(ISNULL(cgy,''))")
        + " + '~' + CAST(ISNULL(jhsl,0) AS varchar(30)) + '~' + "
        + "CAST(ISNULL(price_tax,0) AS varchar(30)) + '~' + "
        + "ISNULL(CONVERT(varchar(10), yqdhrq, 120), '') + '~' + "
        + _sql_clean_expr("RTRIM(ISNULL(state,''))")
        + " + '~' + "
        + _sql_clean_expr("RTRIM(ISNULL(jhy,''))")
        + f" + '~END' FROM cg_plan_account WHERE plan_no IN ({pno_in_list}) "
        + f"AND RTRIM(ISNULL(jhy,'')) = {SESSION_YHMC_LIT} ORDER BY plan_no, item_no"
    )
    target = f"{len(clean_items)} items/{group_count} plan(s)"
    return TxPlan(
        op="cg-plan-new",
        menu_cdbhs=("010701", "010611"),
        stmts=tuple(stmts),
        verify_sql=verify_sql,
        target=target,
        note=eff_note,
    )


def build_po_new_plan(
    *,
    client_no: str,
    items: list[dict[str, Any]],
    delivery_date: str = "",
    money_code: str = "RMB",
    tax_rate: int | float | Decimal | str | None = 13,
    dept_no: str = "",
    stock_man: str = "",
    note: str = "",
) -> TxPlan:
    """Build TxPlan for `po-new` (`010707`, `cg_stock_master` + `cg_stock_detail`)."""
    client = str(client_no or "").strip()
    if not client:
        raise ValueError("client_no is required")
    validate_no_forbidden_chars("client_no", client)
    validate_cp936_field("client_no", client, 20)

    if not items or len(items) > 500:
        raise ValueError("items must contain 1..500 rows")

    dd = str(delivery_date or "").strip()
    if dd:
        dd = validate_date_ymd("delivery_date", dd)
        dd_lit = sql_lit(dd)
    else:
        dd_lit = "NULL"

    mc = str(money_code or "RMB").strip().upper() or "RMB"
    validate_no_forbidden_chars("money_code", mc)
    validate_cp936_field("money_code", mc, 10)

    tr_dec = Decimal("13") if tax_rate is None else _parse_dec("tax_rate", tax_rate)
    if tr_dec < 0 or tr_dec > 100:
        raise ValueError(f"tax_rate must be within 0..100, got {tax_rate!r}")
    if tr_dec != tr_dec.quantize(Decimal("0.0001")):
        raise ValueError(f"tax_rate supports at most 4 decimal places, got {tax_rate!r}")

    dept = str(dept_no or "").strip()
    if dept:
        validate_no_forbidden_chars("dept_no", dept)
        validate_cp936_field("dept_no", dept, 16)

    sm = str(stock_man or "").strip()
    if sm:
        validate_no_forbidden_chars("stock_man", sm)
        validate_cp936_field("stock_man", sm, 20)

    clean_rows: list[dict[str, Any]] = []
    for idx, row in enumerate(items, start=1):
        item_no = _opt_str(row, "item_no")
        if not item_no:
            raise ValueError(f"items[{idx - 1}].item_no is required")
        validate_no_forbidden_chars(f"items[{idx - 1}].item_no", item_no)
        validate_cp936_field(f"items[{idx - 1}].item_no", item_no, 40)
        qty = _parse_dec(f"items[{idx - 1}].qty", row.get("qty"))
        if qty <= 0 or qty >= Decimal("1000000000"):
            raise ValueError(f"items[{idx - 1}].qty must be > 0 and < 1e9")
        raw_price = row.get("price")
        price: Decimal | None = None
        if raw_price is not None and str(raw_price).strip() != "":
            p = _parse_dec(f"items[{idx - 1}].price", raw_price)
            if p < 0 or p >= Decimal("1000000000"):
                raise ValueError(f"items[{idx - 1}].price must be >= 0 and < 1e9")
            if p > 0:
                price = p
        clean_rows.append({"item_no": item_no, "qty": qty, "price": price})

    hdr_cols = "stock_no, client_no, stock_date, make_man, make_date, status, money_code"
    hdr_vals = (
        f"@no, {sql_lit(client)}, GETDATE(), {SESSION_YHMC_LIT}, GETDATE(), '新单', {sql_lit(mc)}"
    )
    if dept:
        hdr_cols += ", dept_no"
        hdr_vals += f", {sql_lit(dept)}"
    hdr_cols += ", stock_man, tax_rate"
    hdr_vals += f", {sql_lit(sm) if sm else SESSION_YHMC_LIT}, {num_lit(tr_dec)}"

    stmts: list[str] = [
        "DECLARE @no varchar(10)",
        "SELECT @no = CAST(YEAR(GETDATE()) AS varchar) + RIGHT('000000' + "
        "CAST(ISNULL(MAX(CAST(RIGHT(RTRIM(stock_no), 6) AS int)), 0) + 1 AS varchar), 6) "
        "FROM cg_stock_master WITH (UPDLOCK, HOLDLOCK) "
        "WHERE stock_no LIKE CAST(YEAR(GETDATE()) AS varchar) + '%' "
        "AND LEN(RTRIM(stock_no)) = 10 "
        "AND RIGHT(RTRIM(stock_no), 6) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
        f"INSERT cg_stock_master({hdr_cols}) VALUES({hdr_vals})",
        "IF EXISTS (SELECT 1 FROM cg_stock_detail d WHERE d.stock_no=@no) "
        "BEGIN RAISERROR('doc numbering collision - retry', 16, 1); ROLLBACK TRAN; RETURN END",
    ]

    div_lit = num_lit(Decimal("1") + tr_dec / Decimal("100"))
    for idx, row in enumerate(clean_rows, start=1):
        item_lit = sql_lit(row["item_no"])
        qty_dec: Decimal = row["qty"]
        qty_lit = num_lit(qty_dec)
        quoted: Decimal | None = row["price"]
        if quoted is not None and quoted > 0:
            pt = quoted.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            pex = (
                (quoted / (Decimal("1") + tr_dec / Decimal("100"))).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )
                if tr_dec > 0
                else pt
            )
            money = (qty_dec * pex).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            sum_m = (qty_dec * pt).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            tax = (sum_m - money).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            stmts.append(
                "INSERT cg_stock_detail(stock_no, record, item_no, amount, delivery_amount, "
                "price, price_tax, money, tax_money, sum_money, stock_type, delivery_date, status) "
                f"VALUES(@no, {idx}, {item_lit}, {qty_lit}, 0, {num_lit(pex)}, {num_lit(pt)}, "
                f"{num_lit(money)}, {num_lit(tax)}, {num_lit(sum_m)}, '生产采购', {dd_lit}, '新单')"
            )
        else:
            # Atomic fallback to jc_itemdata.price_plan (eliminates pre-query TOCTOU)
            pt_expr = "ROUND(CAST(ISNULL(i.price_plan,0) AS decimal(18,4)), 4)"
            pex_expr = (
                f"ROUND(CAST(ISNULL(i.price_plan,0) AS decimal(18,4)) / {div_lit}, 4)"
                if tr_dec > 0
                else pt_expr
            )
            stmts.append(
                "INSERT cg_stock_detail(stock_no, record, item_no, amount, delivery_amount, "
                "price, price_tax, money, tax_money, sum_money, stock_type, delivery_date, status) "
                f"SELECT @no, {idx}, i.item_no, {qty_lit}, 0, "
                f"CASE WHEN ISNULL(i.price_plan,0) > 0 THEN {pex_expr} ELSE NULL END, "
                f"CASE WHEN ISNULL(i.price_plan,0) > 0 THEN {pt_expr} ELSE NULL END, "
                f"CASE WHEN ISNULL(i.price_plan,0) > 0 THEN ROUND({qty_lit} * ({pex_expr}), 2) ELSE NULL END, "
                f"CASE WHEN ISNULL(i.price_plan,0) > 0 THEN ROUND({qty_lit} * ({pt_expr}), 2) - ROUND({qty_lit} * ({pex_expr}), 2) ELSE NULL END, "
                f"CASE WHEN ISNULL(i.price_plan,0) > 0 THEN ROUND({qty_lit} * ({pt_expr}), 2) ELSE NULL END, "
                f"'生产采购', {dd_lit}, '新单' FROM jc_itemdata i WHERE i.item_no={item_lit}"
            )
            stmts.append(
                "IF @@ROWCOUNT <> 1 "
                "BEGIN RAISERROR('unknown item_no in -Items (check jc_itemdata)', 16, 1); "
                "ROLLBACK TRAN; RETURN END"
            )

    stmts.extend(
        [
            "IF EXISTS (SELECT 1 FROM cg_stock_detail d WHERE d.stock_no=@no "
            "AND NOT EXISTS (SELECT 1 FROM jc_itemdata i WHERE i.item_no=d.item_no)) "
            "BEGIN RAISERROR('unknown item_no in -Items (check jc_itemdata)', 16, 1); "
            "ROLLBACK TRAN; RETURN END",
            f"IF NOT EXISTS (SELECT 1 FROM cg_supply_info WHERE client_no={sql_lit(client)}) "
            "BEGIN RAISERROR('unknown -Client supplier (check cg_supply_info)', 16, 1); "
            "ROLLBACK TRAN; RETURN END",
            "UPDATE cg_stock_master SET sum_money = "
            "(SELECT ISNULL(SUM(ISNULL(sum_money, money)), 0) FROM cg_stock_detail WHERE stock_no = @no) "
            "WHERE stock_no = @no",
        ]
    )
    verify_sql = (
        "SELECT @no + CHAR(126) + RTRIM(status) + CHAR(126) + CAST(sum_money AS varchar) "
        "FROM cg_stock_master WHERE stock_no=@no"
    )
    return TxPlan(
        op="po-new",
        menu_cdbhs=("010707",),
        stmts=tuple(stmts),
        verify_sql=verify_sql,
        target=f"{client}({len(clean_rows)})",
        note=str(note or "").strip(),
    )


def build_po_status_plan(
    *,
    stock_no: str,
    status: str = "confirmed",
    note: str = "",
) -> TxPlan:
    """Build TxPlan for `po-status` (`010708` confirm / `010711` cancel)."""
    sn = str(stock_no or "").strip()
    if not sn:
        raise ValueError("stock_no is required")
    validate_no_forbidden_chars("stock_no", sn)
    validate_cp936_field("stock_no", sn, 20)

    st = str(status or "confirmed").strip().lower()
    if st == "confirmed":
        op, menu, zh_status, man_col, date_col = (
            "po-status-confirm",
            "010708",
            "已确认",
            "ok_man",
            "ok_date",
        )
    elif st == "cancelled":
        op, menu, zh_status, man_col, date_col = (
            "po-status-cancel",
            "010711",
            "已取消",
            "over_man",
            "over_date",
        )
    else:
        raise ValueError(f"status must be confirmed|cancelled, got {status!r}")

    sn_lit = sql_lit(sn)
    stmts = (
        f"UPDATE cg_stock_master SET status={sql_lit(zh_status)}, "
        f"{man_col}={SESSION_YHMC_LIT}, {date_col}=GETDATE() "
        f"WHERE stock_no={sn_lit} AND status='新单'",
        "IF @@ROWCOUNT = 0 BEGIN RAISERROR('doc is not 新单 (or not found) - cannot change status', 16, 1); "
        "ROLLBACK TRAN; RETURN END",
    )
    verify_sql = (
        "SELECT stock_no + CHAR(126) + RTRIM(status) + CHAR(126) + "
        "RTRIM(ISNULL(ok_man, '-')) + CHAR(126) + RTRIM(ISNULL(over_man, '-')) "
        f"FROM cg_stock_master WHERE stock_no={sn_lit}"
    )
    return TxPlan(
        op=op,
        menu_cdbhs=(menu,),
        stmts=stmts,
        verify_sql=verify_sql,
        target=sn,
        note=str(note or "").strip(),
    )


def build_stock_new_plan(
    *,
    event_no: str,
    warehouse: str,
    items: list[dict[str, Any]],
    dept_no: str = "",
    client_no: str = "",
    dj_no: str = "",
    by_man: str = "",
    po_no: str = "",
    default_location: str = "",
    note: str = "",
) -> TxPlan:
    """Build TxPlan for `stock-new` (`kc_account_master` + `kc_account_detail`)."""
    ev = str(event_no or "").strip()
    cdbh = resolve_event_cdbh(ev)

    wh = str(warehouse or "").strip()
    if not wh:
        raise ValueError("warehouse is required")
    validate_no_forbidden_chars("warehouse", wh)
    validate_cp936_field("warehouse", wh, 16)

    dj = str(dj_no or "").strip()
    if dj:
        validate_no_forbidden_chars("dj_no", dj)
        validate_cp936_field("dj_no", dj, 20)

    dept = str(dept_no or "").strip()
    if dept:
        validate_no_forbidden_chars("dept_no", dept)
        validate_cp936_field("dept_no", dept, 16)

    client = str(client_no or "").strip()
    if client:
        validate_no_forbidden_chars("client_no", client)
        validate_cp936_field("client_no", client, 20)

    bm = str(by_man or "").strip()
    if bm:
        validate_no_forbidden_chars("by_man", bm)
        validate_cp936_field("by_man", bm, 20)

    po = str(po_no or "").strip()
    if po:
        validate_no_forbidden_chars("po_no", po)
        validate_cp936_field("po_no", po, 20)

    if ev == "1001" and po and client:
        raise ValueError("cannot specify both client_no and po_no for event_no 1001")

    def_loc = str(default_location or "").strip()
    if def_loc:
        validate_no_forbidden_chars("location", def_loc)
        validate_cp936_field("location", def_loc, 40)

    if not items or len(items) > 2000:
        raise ValueError("items must contain 1..2000 rows")

    pfx = "s" if int(ev) < 2000 else "f"
    has_h = ev in HAS_H_AMOUNT_EVENTS

    hdr_cols = "id, event_no, sf_flag, is_tzd, warehouse, kd_man, h_date, i_date, status"
    sel_vals = (
        f"@id, e.event_no, '{pfx}', 'n', {sql_lit(wh)}, {SESSION_YHMC_LIT}, "
        "CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120), 120), GETDATE(), '新单'"
    )
    if dj:
        hdr_cols += ", dj_no"
        sel_vals += f", {sql_lit(dj)}"
    if client:
        hdr_cols += ", client_no"
        sel_vals += f", {sql_lit(client)}"
    if dept:
        hdr_cols += ", dept_no"
        sel_vals += f", {sql_lit(dept)}"
    if bm:
        hdr_cols += ", by_man"
        sel_vals += f", {sql_lit(bm)}"

    stmts: list[str] = [
        "DECLARE @id varchar(10)",
        f"SELECT @id = '{pfx}' + CAST(YEAR(GETDATE()) AS varchar) + "
        "RIGHT('00000' + CAST(ISNULL(MAX(CAST(SUBSTRING(id, 6, 5) AS int)), 0) + 1 AS varchar), 5) "
        "FROM kc_account_master WITH (UPDLOCK, HOLDLOCK) "
        f"WHERE id LIKE '{pfx}' + CAST(YEAR(GETDATE()) AS varchar) + '%' "
        "AND LEN(RTRIM(id)) = 10 "
        "AND SUBSTRING(id, 6, 5) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
        f"INSERT kc_account_master({hdr_cols}) SELECT {sel_vals} "
        f"FROM kc_event_type e WHERE e.event_no={sql_lit(ev)}",
        f"IF @@ROWCOUNT = 0 BEGIN RAISERROR('unknown event_no {ev}', 16, 1); ROLLBACK TRAN; RETURN END",
        "IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=@id) "
        "BEGIN RAISERROR('doc numbering collision - retry', 16, 1); ROLLBACK TRAN; RETURN END",
    ]

    any_plan = False
    for idx, row in enumerate(items, start=1):
        item_no = _opt_str(row, "item_no")
        if not item_no:
            raise ValueError(f"items[{idx - 1}].item_no is required")
        validate_no_forbidden_chars(f"items[{idx - 1}].item_no", item_no)
        validate_cp936_field(f"items[{idx - 1}].item_no", item_no, 40)

        qty = _parse_dec(f"items[{idx - 1}].qty", row.get("qty"))
        if qty <= 0 or qty >= Decimal("1000000000"):
            raise ValueError(f"items[{idx - 1}].qty must be > 0 and < 1e9")
        qty_lit = num_lit(qty)

        has_price = bool(row.get("has_price"))
        price_dec: Decimal | None = None
        raw_price = row.get("price")
        if has_price or (raw_price is not None and str(raw_price).strip() != ""):
            p = _parse_dec(f"items[{idx - 1}].price", raw_price)
            if p < 0 or p >= Decimal("1000000000"):
                raise ValueError(f"items[{idx - 1}].price must be >= 0 and < 1e9")
            price_dec = p

        loc = _opt_str(row, "location") or def_loc or item_no
        validate_no_forbidden_chars(f"items[{idx - 1}].location", loc)
        validate_cp936_field(f"items[{idx - 1}].location", loc, 40)

        ord_no = _opt_str(row, "order_no") or po
        if ord_no:
            validate_no_forbidden_chars(f"items[{idx - 1}].order_no", ord_no)
            validate_cp936_field(f"items[{idx - 1}].order_no", ord_no, 20)

        plan_xh = _opt_str(row, "plan_xh") or _opt_str(row, "plan")
        if plan_xh:
            if not _PLAN_XH_RE.match(plan_xh):
                raise ValueError(f"items[{idx - 1}].plan_xh must be digits: {plan_xh!r}")
            any_plan = True

        cols = "id, xh, item_no, location, h_amount, amount"
        vals = f"@id, {idx}, {sql_lit(item_no)}, {sql_lit(loc)}, {qty_lit if has_h else 'NULL'}, {qty_lit}"
        if price_dec is not None:
            money = (qty * price_dec).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            cols += ", price, money"
            vals += f", {num_lit(price_dec)}, {num_lit(money)}"
        if ord_no:
            cols += ", order_no"
            vals += f", {sql_lit(ord_no)}"
        if plan_xh:
            cols += ", plan_xh"
            vals += f", {sql_lit(plan_xh)}"
        stmts.append(f"INSERT kc_account_detail({cols}) VALUES({vals})")

    if any_plan:
        stmts.append(
            "UPDATE d SET d.order_no = m.order_no, d.custom2 = m.m_item_no, d.custom4 = m.f_item_no "
            "FROM kc_account_detail d JOIN kc_mrp m "
            "ON RTRIM(CAST(m.id AS varchar(20))) = RTRIM(CAST(d.plan_xh AS varchar(20))) "
            "WHERE d.id=@id AND ISNULL(RTRIM(CAST(d.plan_xh AS varchar(20))), '') <> ''"
        )
        stmts.append(
            "IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=@id "
            "AND ISNULL(RTRIM(CAST(d.plan_xh AS varchar(20))), '') <> '' "
            "AND NOT EXISTS (SELECT 1 FROM kc_mrp m "
            "WHERE RTRIM(CAST(m.id AS varchar(20))) = RTRIM(CAST(d.plan_xh AS varchar(20))) "
            "AND RTRIM(m.item_no) = RTRIM(d.item_no))) "
            "BEGIN RAISERROR('plan reference (kc_mrp.id) not found, or its item_no differs from the line - "
            "check the 6th -Items field', 16, 1); ROLLBACK TRAN; RETURN END"
        )

    stmts.extend(
        [
            "IF EXISTS (SELECT 1 FROM kc_account_detail d WHERE d.id=@id "
            "AND NOT EXISTS (SELECT 1 FROM jc_itemdata i WHERE i.item_no=d.item_no)) "
            "BEGIN RAISERROR('unknown item_no in -Items (check jc_itemdata)', 16, 1); "
            "ROLLBACK TRAN; RETURN END",
            f"IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse={sql_lit(wh)}) "
            "BEGIN RAISERROR('unknown -Warehouse (check kc_warehouse)', 16, 1); "
            "ROLLBACK TRAN; RETURN END",
        ]
    )
    if client:
        stmts.append(
            f"IF NOT EXISTS (SELECT 1 FROM cg_supply_info WHERE client_no={sql_lit(client)}) "
            "BEGIN RAISERROR('unknown client_no (check cg_supply_info)', 16, 1); "
            "ROLLBACK TRAN; RETURN END"
        )
    if dept:
        stmts.append(
            f"IF NOT EXISTS (SELECT 1 FROM rs_dept WHERE dept_no={sql_lit(dept)}) "
            "BEGIN RAISERROR('unknown -DeptNo (check rs_dept, e.g. 010501)', 16, 1); "
            "ROLLBACK TRAN; RETURN END"
        )
    if po and ev == "1001":
        po_lit = sql_lit(po)
        stmts.append(
            f"IF NOT EXISTS (SELECT 1 FROM cg_stock_master WHERE stock_no={po_lit}) "
            "BEGIN RAISERROR('unknown -PoNo purchase order (check cg_stock_master)', 16, 1); "
            "ROLLBACK TRAN; RETURN END"
        )
        stmts.append(
            "UPDATE m SET m.client_no = p.client_no FROM kc_account_master m "
            f"JOIN cg_stock_master p ON p.stock_no={po_lit} WHERE m.id=@id"
        )

    verify_sql = (
        "SELECT @id + CHAR(126) + RTRIM(m.event_no) + CHAR(126) + CAST(m.sf_flag AS varchar) + "
        "CHAR(126) + RTRIM(m.status) + CHAR(126) + "
        "CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@id) AS varchar) + CHAR(126) + "
        "RTRIM(ISNULL(m.client_no, '-')) + CHAR(126) + "
        "CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@id "
        "AND ISNULL(RTRIM(CAST(plan_xh AS varchar(20))), '') <> '') AS varchar) + CHAR(126) + "
        "CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@id "
        "AND ISNULL(RTRIM(order_no), '') <> '') AS varchar) + CHAR(126) + "
        "CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@id "
        "AND ISNULL(RTRIM(custom2), '') <> '') AS varchar) + CHAR(126) + "
        "CAST(ISNULL((SELECT SUM(amount) FROM kc_account_detail WHERE id=@id), 0) AS varchar) "
        "FROM kc_account_master m WHERE m.id=@id"
    )
    return TxPlan(
        op="stock-new",
        menu_cdbhs=(cdbh,),
        stmts=tuple(stmts),
        verify_sql=verify_sql,
        target=f"{ev}/{wh}({len(items)})",
        note=str(note or "").strip(),
    )


def build_po_inbound_new_plan(
    *,
    po_no: str,
    warehouse: str,
    delivery_no: str,
    items: list[dict[str, Any]],
    dept_no: str = "0111",
    remark: str = "",
    allow_over: bool = False,
    allow_loc_mismatch: bool = False,
    note: str = "",
) -> TxPlan:
    """Build TxPlan for atomic `po-inbound-new` (`010718` + `011001`)."""
    po = str(po_no or "").strip()
    wh = str(warehouse or "").strip()
    dj = str(delivery_no or "").strip()
    if not po or not wh or not dj:
        raise ValueError("po_no, warehouse, and delivery_no are required")
    validate_no_forbidden_chars("po_no", po)
    validate_cp936_field("po_no", po, 20)
    validate_no_forbidden_chars("warehouse", wh)
    validate_cp936_field("warehouse", wh, 16)
    validate_no_forbidden_chars("delivery_no", dj)
    validate_cp936_field("delivery_no", dj, 30)

    dept = str(dept_no or "0111").strip() or "0111"
    validate_no_forbidden_chars("dept_no", dept)
    validate_cp936_field("dept_no", dept, 16)

    rmk = str(remark or "").strip()
    if rmk:
        validate_no_forbidden_chars("remark", rmk)
        validate_cp936_field("remark", rmk, 400)

    if not items or len(items) > 276:
        raise ValueError("items must contain 1..276 rows")

    parsed_lines: list[dict[str, Any]] = []
    seen_xh: set[int] = set()
    for idx, row in enumerate(items, start=1):
        xh = _parse_int(f"items[{idx - 1}].po_xh", row.get("po_xh"))
        if xh <= 0:
            raise ValueError(f"items[{idx - 1}].po_xh must be > 0")
        if xh in seen_xh:
            raise ValueError(f"duplicate po_xh in items: {xh}")
        seen_xh.add(xh)
        qty = _parse_dec(f"items[{idx - 1}].qty", row.get("qty"))
        if qty <= 0 or qty >= Decimal("1000000000"):
            raise ValueError(f"items[{idx - 1}].qty must be > 0 and < 1e9")
        qty = qty.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        loc = _opt_str(row, "location")
        if loc:
            validate_no_forbidden_chars(f"items[{idx - 1}].location", loc)
            validate_cp936_field(f"items[{idx - 1}].location", loc, 40)
        parsed_lines.append({"po_xh": xh, "qty": qty, "location": loc})

    dj_short = truncate_cp936(dj, 10)
    remark_use = truncate_cp936(rmk if rmk else f"采购单号:{po}", 100)
    acc_remark_sql = sql_lit(truncate_cp936(rmk, 60)) if rmk else f"'AI采购收货:' + {SESSION_BH_LIT}"
    po_lit = sql_lit(po)
    wh_lit = sql_lit(wh)
    dj_lit = sql_lit(dj)
    dj_short_lit = sql_lit(dj_short)
    dept_lit = sql_lit(dept)

    stmts: list[str] = [
        "DECLARE @accept_no varchar(10)",
        "DECLARE @rkd_id varchar(10)",
        "DECLARE @yr varchar(4)",
        "SET @yr = CAST(YEAR(GETDATE()) AS varchar(4))",
        f"IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse={wh_lit}) "
        "BEGIN RAISERROR('unknown -Warehouse (check kc_warehouse)', 16, 1); ROLLBACK TRAN; RETURN END",
        f"IF NOT EXISTS (SELECT 1 FROM rs_dept WHERE dept_no={dept_lit}) "
        "BEGIN RAISERROR('unknown -DeptNo (check rs_dept)', 16, 1); ROLLBACK TRAN; RETURN END",
        "IF NOT EXISTS (SELECT 1 FROM cg_stock_master WITH (UPDLOCK, HOLDLOCK) "
        f"WHERE stock_no={po_lit} AND RTRIM(ISNULL(status,''))='已确认') "
        "BEGIN RAISERROR('PO not found or status is not 已确认', 16, 1); ROLLBACK TRAN; RETURN END",
        "IF EXISTS (SELECT 1 FROM kc_account_master m WITH (UPDLOCK, HOLDLOCK) "
        f"JOIN cg_stock_master p WITH (UPDLOCK, HOLDLOCK) ON p.stock_no={po_lit} "
        f"WHERE m.event_no='1001' AND m.dj_no={dj_short_lit} AND m.client_no=p.client_no "
        "AND RTRIM(ISNULL(m.status,'')) IN ('新单','审核') "
        "AND m.i_date >= DATEADD(day, -30, GETDATE())) "
        "BEGIN RAISERROR('duplicate 1001 dj_no already exists for this supplier within 30 days', 16, 1); "
        "ROLLBACK TRAN; RETURN END",
        "SELECT @accept_no = @yr + RIGHT('000000' + "
        "CAST(ISNULL(MAX(CAST(SUBSTRING(accept_no, 5, 6) AS int)), 0) + 1 AS varchar(6)), 6) "
        "FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
        "WHERE SUBSTRING(accept_no, 1, 4) = @yr AND LEN(RTRIM(accept_no)) = 10 "
        "AND SUBSTRING(accept_no, 5, 6) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
        "SELECT @rkd_id = 's' + @yr + RIGHT('00000' + "
        "CAST(ISNULL(MAX(CAST(SUBSTRING(id, 6, 5) AS int)), 0) + 1 AS varchar(5)), 5) "
        "FROM kc_account_master WITH (UPDLOCK, HOLDLOCK) "
        "WHERE SUBSTRING(id, 1, 5) = 's' + @yr AND LEN(RTRIM(id)) = 10 "
        "AND SUBSTRING(id, 6, 5) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
        "IF EXISTS (SELECT 1 FROM kc_account_detail WHERE id=@rkd_id) "
        "BEGIN RAISERROR('1001 doc numbering collision - retry', 16, 1); ROLLBACK TRAN; RETURN END",
        "INSERT kc_account_master(id, dj_no, event_no, sf_flag, is_tzd, warehouse, client_no, "
        "dept_no, kd_man, h_date, i_date, by_man, status, remark) "
        f"SELECT @rkd_id, {dj_short_lit}, '1001', 's', 'n', {wh_lit}, p.client_no, {dept_lit}, "
        f"{SESSION_YHMC_LIT}, CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120), 120), "
        f"GETDATE(), '', '新单', {sql_lit(remark_use)} "
        f"FROM cg_stock_master p WHERE RTRIM(p.stock_no)={po_lit}",
        "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('failed to insert kc_account_master', 16, 1); "
        "ROLLBACK TRAN; RETURN END",
    ]

    for idx, ln in enumerate(parsed_lines, start=1):
        xh = ln["po_xh"]
        qv = num_lit(ln["qty"])
        loc = ln["location"]
        stmts.append(
            "IF NOT EXISTS (SELECT 1 FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) "
            f"WHERE stock_no={po_lit} AND record={xh} "
            "AND RTRIM(ISNULL(status,'')) NOT IN ('已完成','已取消','中止','关闭')) "
            f"BEGIN RAISERROR('PO line {xh} not found or already closed', 16, 1); "
            "ROLLBACK TRAN; RETURN END"
        )
        stmts.append(
            "IF EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
            f"WHERE stock_no={po_lit} AND stock_xh={xh} AND RTRIM(ISNULL(custom2,''))={dj_lit}) "
            f"BEGIN RAISERROR('duplicate delivery note already received for PO line {xh}', 16, 1); "
            "ROLLBACK TRAN; RETURN END"
        )
        if not allow_over:
            stmts.append(
                "IF EXISTS (SELECT 1 FROM cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) "
                f"WHERE d.stock_no={po_lit} AND d.record={xh} AND {qv} > "
                "(ISNULL(d.amount,0) - ISNULL(d.delivery_amount,0) - "
                "ISNULL((SELECT SUM(ISNULL(a.should_amount,0)) FROM cg_accept_account a WITH (UPDLOCK, HOLDLOCK) "
                "WHERE a.stock_no=d.stock_no AND a.stock_xh=d.record "
                "AND RTRIM(ISNULL(a.status,'')) IN ('新单','可入库','检验') "
                "AND ISNULL(a.should_amount,0) > 0), 0) + 0.0001)) "
                f"BEGIN RAISERROR('over-delivery blocked on PO line {xh} (pass -AllowOver to override)', 16, 1); "
                "ROLLBACK TRAN; RETURN END"
            )
        stmts.append(
            "IF (SELECT COUNT(*) FROM kc_kczz k JOIN cg_stock_detail d ON k.item_no=d.item_no "
            f"WHERE d.stock_no={po_lit} AND d.record={xh} AND k.warehouse={wh_lit}) > 1 "
            f"BEGIN RAISERROR('multi-location kc_kczz redline blocked on PO line {xh}', 16, 1); "
            "ROLLBACK TRAN; RETURN END"
        )
        if loc and not allow_loc_mismatch:
            stmts.append(
                "IF EXISTS (SELECT 1 FROM kc_kczz k JOIN cg_stock_detail d ON k.item_no=d.item_no "
                f"WHERE d.stock_no={po_lit} AND d.record={xh} AND k.warehouse={wh_lit} "
                "AND RTRIM(ISNULL(k.location,'')) <> '' "
                f"AND UPPER(RTRIM(k.location)) <> UPPER({sql_lit(loc)})) "
                f"BEGIN RAISERROR('location mismatch with existing kc_kczz.location on PO line {xh}', 16, 1); "
                "ROLLBACK TRAN; RETURN END"
            )
        stmts.append(
            "INSERT cg_accept_account(accept_no, record, client_no, stock_no, stock_xh, accept_date, "
            "item_no, unit, price, money_code, should_amount, fact_amount, refuse_amount, amount, money, "
            "check_info, check_man, check_date, check_result, store_no, store_man, stock_man, invoice_bz, "
            "status, remark, custom2) "
            f"SELECT @accept_no, {idx}, m.client_no, m.stock_no, d.record, "
            "CONVERT(varchar(10), GETDATE(), 120), d.item_no, "
            "COALESCE(NULLIF(RTRIM(ISNULL(d.unit,'')), ''), RTRIM(ISNULL(i.unit,'')), ''), "
            "COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0), ISNULL(m.money_code,''), "
            f"{qv}, {qv}, 0, {qv}, "
            f"ROUND(COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0) * {qv}, 2), "
            f"'', '', NULL, 'y', {wh_lit}, {SESSION_YHMC_LIT}, ISNULL(m.stock_man,''), 'n', '可入库', "
            f"{acc_remark_sql}, {dj_lit} "
            "FROM cg_stock_master m JOIN cg_stock_detail d ON m.stock_no=d.stock_no "
            f"JOIN jc_itemdata i ON d.item_no=i.item_no WHERE m.stock_no={po_lit} AND d.record={xh}"
        )
        stmts.append(
            f"IF @@ROWCOUNT <> 1 BEGIN RAISERROR('failed to insert cg_accept_account line {xh}', 16, 1); "
            "ROLLBACK TRAN; RETURN END"
        )
        loc_expr = (
            sql_lit(loc)
            if loc
            else "COALESCE(NULLIF(RTRIM(ISNULL(k.location,'')), ''), NULLIF(RTRIM(ISNULL(i.whlocation,'')), ''), '')"
        )
        stmts.append(
            "INSERT kc_account_detail(id, xh, item_no, location, order_no, h_amount, amount, "
            "price, money, plan_no, plan_xh, status) "
            f"SELECT @rkd_id, {idx}, d.item_no, {loc_expr}, {po_lit}, {qv}, {qv}, "
            "COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0), "
            f"ROUND(COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0) * {qv}, 2), "
            "@accept_no, "
            f"{idx}, '' FROM cg_stock_detail d JOIN jc_itemdata i ON d.item_no=i.item_no "
            f"LEFT JOIN kc_kczz k ON k.warehouse={wh_lit} AND k.item_no=d.item_no "
            f"WHERE d.stock_no={po_lit} AND d.record={xh}"
        )
        stmts.append(
            f"IF @@ROWCOUNT <> 1 BEGIN RAISERROR('failed to insert kc_account_detail line {xh}', 16, 1); "
            "ROLLBACK TRAN; RETURN END"
        )

    verify_sql = (
        "SELECT RTRIM(@accept_no) + CHAR(126) + RTRIM(@rkd_id) + CHAR(126) + RTRIM(m.status) + "
        "CHAR(126) + CAST((SELECT COUNT(*) FROM kc_account_detail WHERE id=@rkd_id) AS varchar) + "
        "CHAR(126) + RTRIM(ISNULL(m.client_no, '-')) + CHAR(126) + "
        "CAST(ISNULL((SELECT SUM(amount) FROM kc_account_detail WHERE id=@rkd_id), 0) AS varchar) + "
        "CHAR(126) + CAST(ISNULL((SELECT SUM(money) FROM kc_account_detail WHERE id=@rkd_id), 0) AS varchar) "
        "FROM kc_account_master m WHERE m.id=@rkd_id"
    )
    return TxPlan(
        op="po-inbound-new",
        menu_cdbhs=("010718", "011001"),
        stmts=tuple(stmts),
        verify_sql=verify_sql,
        target=f"{po}/{dj}",
        note=str(note or "").strip(),
    )


# ---------------------------------------------------------------------------
# Wave 3: SMT PDA receiving / batch receiving / putaway-to-1001 builders
# ---------------------------------------------------------------------------


_SMT_CTRL_RE = re.compile(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean_smt_text(
    val: Any,
    field: str,
    max_bytes: int = 0,
    *,
    required: bool = False,
    default: str = "",
    strip_semicolon: bool = False,
) -> str:
    """Normalize single-line SMT text, guard control/placeholder tokens, and verify CP936 width."""
    if val is None:
        text = ""
    else:
        raw = str(val)
        if _SMT_CTRL_RE.search(raw):
            raise ValueError(f"{field} contains forbidden control character")
        pattern = r"[\x00\r\n;]" if strip_semicolon else r"[\x00\r\n]"
        text = re.sub(pattern, " ", raw).strip()
    if not text:
        text = default
    if required and not text:
        raise ValueError(f"{field} is required")
    if "{{" in text or "}}" in text:
        raise ValueError(f"{field} contains forbidden placeholder delimiter")
    if max_bytes > 0:
        validate_cp936_field(field, text, max_bytes)
    return text


_SMT_BAD_ID_RE = re.compile(r"[\s;'\"\\]|--|/\*|\*/")


def _clean_smt_id(
    val: Any,
    field: str,
    max_bytes: int = 0,
    *,
    required: bool = False,
    default: str = "",
) -> str:
    """Validate identifier-like SMT fields (no whitespace, quotes, semicolons, or comments)."""
    text = _clean_smt_text(val, field, max_bytes, required=required, default=default)
    if text and _SMT_BAD_ID_RE.search(text):
        raise ValueError(f"{field} contains forbidden characters")
    return text


def _parse_smt_pos_int(val: Any, field: str) -> int:
    num = _parse_int(field, val)
    if num <= 0:
        raise ValueError(f"{field} must be > 0")
    return num


def _parse_smt_nonneg_int(val: Any, field: str) -> int:
    num = _parse_int(field, val)
    if num < 0:
        raise ValueError(f"{field} must be >= 0")
    return num


def _parse_smt_pos_dec(val: Any, field: str, max_scale: int = 6) -> Decimal:
    quant = Decimal("1").scaleb(-max_scale)
    dec = _parse_dec(field, val).quantize(quant, rounding=ROUND_HALF_UP)
    if dec <= 0 or dec >= Decimal("1000000000"):
        raise ValueError(f"{field} must be > 0 and < 1e9")
    return dec


def _parse_smt_nonneg_dec(val: Any, field: str, max_scale: int = 6) -> Decimal:
    quant = Decimal("1").scaleb(-max_scale)
    dec = _parse_dec(field, val).quantize(quant, rounding=ROUND_HALF_UP)
    if dec < 0 or dec >= Decimal("1000000000"):
        raise ValueError(f"{field} must be >= 0 and < 1e9")
    return dec


def _validate_smt_date(val: Any, field: str) -> str:
    s = "" if val is None else str(val).strip()
    if not s:
        return date.today().isoformat()
    return validate_date_ymd(field, s)


def _smt_accept_no_alloc_stmts(yr_lit: str) -> list[str]:
    return [
        "DECLARE @accept_no CHAR(10)",
        f"SELECT @accept_no = {yr_lit} + RIGHT('000000' + "
        "CAST(ISNULL(MAX(CAST(SUBSTRING(accept_no,5,6) AS INT)),0) + 1 AS VARCHAR(6)), 6) "
        "FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
        f"WHERE SUBSTRING(accept_no,1,4) = {yr_lit} AND LEN(RTRIM(accept_no)) = 10 "
        "AND SUBSTRING(accept_no,5,6) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
    ]


def _smt_po_guard_stmts(
    *,
    po_no: str,
    po_xh: int,
    client_no: str,
    item_no: str,
    deliv_no: str,
    qty_lit: str,
    allow_over: bool,
) -> list[str]:
    po_lit = sql_lit(po_no)
    client_lit = sql_lit(client_no)
    item_lit = sql_lit(item_no)
    deliv_lit = sql_lit(deliv_no)
    stmts = [
        "IF NOT EXISTS (SELECT 1 FROM cg_stock_master m WITH (UPDLOCK, HOLDLOCK) "
        "JOIN cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) ON m.stock_no = d.stock_no "
        f"WHERE m.stock_no={po_lit} AND d.record={po_xh} AND m.client_no={client_lit} "
        f"AND d.item_no={item_lit} AND RTRIM(ISNULL(m.status,''))='已确认' "
        "AND RTRIM(ISNULL(d.status,'')) NOT IN ('已完成','已取消','中止','关闭')) "
        "BEGIN RAISERROR('po_not_confirmed_or_closed', 16, 1); ROLLBACK TRAN; RETURN END",
        "IF EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
        f"WHERE stock_no={po_lit} AND stock_xh={po_xh} "
        f"AND RTRIM(ISNULL(custom2,''))={deliv_lit}) "
        "BEGIN RAISERROR('duplicate_delivery_scan', 16, 1); ROLLBACK TRAN; RETURN END",
    ]
    if not allow_over:
        stmts.append(
            "IF EXISTS (SELECT 1 FROM cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) "
            f"WHERE d.stock_no={po_lit} AND d.record={po_xh} AND {qty_lit} > "
            "(ISNULL(d.amount,0) - ISNULL(d.delivery_amount,0) - "
            "ISNULL((SELECT SUM(ISNULL(a.should_amount,0)) FROM cg_accept_account a WITH (UPDLOCK, HOLDLOCK) "
            "WHERE a.stock_no=d.stock_no AND a.stock_xh=d.record "
            "AND RTRIM(ISNULL(a.status,'')) IN ('新单','可入库','检验') "
            "AND ISNULL(a.should_amount,0) > 0), 0) + 0.0001)) "
            "BEGIN RAISERROR('over_delivery_blocked', 16, 1); ROLLBACK TRAN; RETURN END"
        )
    return stmts


def _smt_accept_insert_stmts(
    *,
    record_idx: int,
    po_no: str,
    po_xh: int,
    client_no: str,
    item_no: str,
    dt_lit: str,
    wh_lit: str,
    qty_lit: str,
    unit_lit: str,
    mcode_lit: str,
    sman_lit: str,
    rmk_sql: str,
    deliv_lit: str,
) -> list[str]:
    return [
        "INSERT INTO cg_accept_account (accept_no, record, client_no, stock_no, stock_xh, "
        "accept_date, item_no, unit, price, money_code, should_amount, fact_amount, refuse_amount, "
        "amount, money, check_info, check_man, check_date, check_result, store_no, store_man, "
        "stock_man, invoice_bz, status, remark, custom2) "
        f"SELECT @accept_no, {record_idx}, m.client_no, m.stock_no, d.record, {dt_lit}, d.item_no, "
        f"COALESCE(NULLIF(RTRIM(ISNULL(d.unit,'')),''), RTRIM(ISNULL(i.unit,'')), {unit_lit}), "
        "COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0), "
        f"COALESCE(NULLIF(RTRIM(ISNULL(m.money_code,'')),''), {mcode_lit}), "
        f"{qty_lit}, {qty_lit}, 0, {qty_lit}, "
        f"ROUND(COALESCE(NULLIF(d.price_tax,0), NULLIF(d.price,0), 0) * {qty_lit}, 2), "
        f"'', '', NULL, 'n', {wh_lit}, '', "
        f"COALESCE(NULLIF(RTRIM(ISNULL(m.stock_man,'')),''), {sman_lit}), "
        f"'n', '新单', {rmk_sql}, {deliv_lit} "
        "FROM cg_stock_master m WITH (UPDLOCK, HOLDLOCK) "
        "JOIN cg_stock_detail d WITH (UPDLOCK, HOLDLOCK) ON m.stock_no = d.stock_no "
        "JOIN jc_itemdata i ON d.item_no = i.item_no "
        f"WHERE m.stock_no={sql_lit(po_no)} AND d.record={po_xh} "
        f"AND m.client_no={sql_lit(client_no)} AND d.item_no={sql_lit(item_no)} "
        "AND RTRIM(ISNULL(m.status,''))='已确认' "
        "AND RTRIM(ISNULL(d.status,'')) NOT IN ('已完成','已取消','中止','关闭')",
        "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('po_insert_mismatch', 16, 1); ROLLBACK TRAN; RETURN END",
    ]


def build_smt_accept_new_plan(payload: dict[str, Any], *, note: str = "") -> TxPlan:
    """Build TxPlan for `smt-accept-new` (010718 -> `cg_accept_account`, `status='新单'`)."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    po_no = _clean_smt_id(payload.get("po_no"), "po_no", 20, required=True)
    po_xh = _parse_smt_pos_int(payload.get("po_xh"), "po_xh")
    qty = _parse_smt_pos_dec(payload.get("qty"), "qty", max_scale=4)
    if payload.get("price") is not None and str(payload.get("price")).strip() != "":
        _parse_smt_nonneg_dec(payload.get("price"), "price", max_scale=6)
    deliv_no = _clean_smt_text(payload.get("delivery_no"), "delivery_no", 30, required=True)
    dt_str = _validate_smt_date(payload.get("accept_date"), "accept_date")
    yr = dt_str[:4]
    wh = _clean_smt_id(payload.get("warehouse"), "warehouse", 16, default="01")
    client_no = _clean_smt_id(payload.get("client_no"), "client_no", 20, required=True)
    item_no = _clean_smt_id(payload.get("item_no"), "item_no", 40, required=True)
    unit = _clean_smt_text(payload.get("unit"), "unit", 20)
    m_code = _clean_smt_text(payload.get("money_code"), "money_code", 10, default="RMB")
    s_man = _clean_smt_text(payload.get("stock_man"), "stock_man", 20)
    rmk = _clean_smt_text(payload.get("remark"), "remark", 60)
    rmk_sql = sql_lit(rmk) if rmk else f"'PDA扫码收货:' + {SESSION_BH_LIT}"
    allow_over = bool(payload.get("allow_over"))

    qty_lit = num_lit(qty)
    wh_lit = sql_lit(wh)
    stmts: list[str] = [
        f"IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse={wh_lit}) "
        "BEGIN RAISERROR('unknown_warehouse', 16, 1); ROLLBACK TRAN; RETURN END",
        *_smt_po_guard_stmts(
            po_no=po_no,
            po_xh=po_xh,
            client_no=client_no,
            item_no=item_no,
            deliv_no=deliv_no,
            qty_lit=qty_lit,
            allow_over=allow_over,
        ),
        *_smt_accept_no_alloc_stmts(sql_lit(yr)),
        *_smt_accept_insert_stmts(
            record_idx=1,
            po_no=po_no,
            po_xh=po_xh,
            client_no=client_no,
            item_no=item_no,
            dt_lit=sql_lit(dt_str),
            wh_lit=wh_lit,
            qty_lit=qty_lit,
            unit_lit=sql_lit(unit),
            mcode_lit=sql_lit(m_code),
            sman_lit=sql_lit(s_man),
            rmk_sql=rmk_sql,
            deliv_lit=sql_lit(deliv_no),
        ),
    ]
    return TxPlan(
        op="smt-accept-new",
        menu_cdbhs=("010718",),
        stmts=tuple(stmts),
        verify_sql="SELECT 'NUVO_SMT_ACCEPT~' + RTRIM(@accept_no) + '~END'",
        target=f"{po_no}#{po_xh}",
        note=str(note or "").strip(),
    )


def build_smt_accept_batch_plan(payload: dict[str, Any], *, note: str = "") -> TxPlan:
    """Build TxPlan for `smt-accept-batch` (010718 -> 1..50 lines under one `accept_no`)."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    deliv_no = _clean_smt_text(payload.get("delivery_no"), "delivery_no", 30, required=True)
    dt_str = _validate_smt_date(payload.get("accept_date"), "accept_date")
    yr = dt_str[:4]
    wh = _clean_smt_id(payload.get("warehouse"), "warehouse", 16, default="01")
    client_no = _clean_smt_id(payload.get("client_no"), "client_no", 20, required=True)
    rmk = _clean_smt_text(payload.get("remark"), "remark", 60)
    top_rmk_sql = sql_lit(rmk) if rmk else f"'PDA批量收货:' + {SESSION_BH_LIT}"
    allow_over = bool(payload.get("allow_over"))
    lines = payload.get("lines")
    if not isinstance(lines, list) or not (1 <= len(lines) <= 50):
        raise ValueError("delivery_no, client_no, and 1..50 lines are required")

    wh_lit = sql_lit(wh)
    stmts: list[str] = [
        f"IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse={wh_lit}) "
        "BEGIN RAISERROR('unknown_warehouse', 16, 1); ROLLBACK TRAN; RETURN END",
    ]
    insert_stmts: list[str] = []
    seen_keys: set[str] = set()
    for rec_idx, ln in enumerate(lines, start=1):
        if not isinstance(ln, dict):
            raise ValueError(f"line {rec_idx} must be a dict")
        po_no = _clean_smt_id(ln.get("po_no"), f"lines[{rec_idx - 1}].po_no", 20, required=True)
        po_xh = _parse_smt_pos_int(ln.get("po_xh"), f"lines[{rec_idx - 1}].po_xh")
        ln_client = _clean_smt_id(ln.get("client_no"), f"lines[{rec_idx - 1}].client_no", 20, default=client_no)
        if ln_client != client_no:
            raise ValueError(f"mixed_suppliers_blocked at line {rec_idx}")
        key = f"{po_no}#{po_xh}"
        if key in seen_keys:
            raise ValueError(f"invalid or duplicate po line: {key}")
        seen_keys.add(key)
        item_no = _clean_smt_id(ln.get("item_no"), f"lines[{rec_idx - 1}].item_no", 40, required=True)
        qty = _parse_smt_pos_dec(ln.get("qty"), f"lines[{rec_idx - 1}].qty", max_scale=4)
        if ln.get("price") is not None and str(ln.get("price")).strip() != "":
            _parse_smt_nonneg_dec(ln.get("price"), f"lines[{rec_idx - 1}].price", max_scale=6)
        unit = _clean_smt_text(ln.get("unit"), f"lines[{rec_idx - 1}].unit", 20)
        m_code = _clean_smt_text(ln.get("money_code"), f"lines[{rec_idx - 1}].money_code", 10, default="RMB")
        s_man = _clean_smt_text(ln.get("stock_man"), f"lines[{rec_idx - 1}].stock_man", 20)
        ln_rmk = _clean_smt_text(ln.get("remark"), f"lines[{rec_idx - 1}].remark", 60)
        ln_rmk_sql = sql_lit(ln_rmk) if ln_rmk else top_rmk_sql

        qty_lit = num_lit(qty)
        stmts.extend(
            _smt_po_guard_stmts(
                po_no=po_no,
                po_xh=po_xh,
                client_no=client_no,
                item_no=item_no,
                deliv_no=deliv_no,
                qty_lit=qty_lit,
                allow_over=allow_over,
            )
        )
        insert_stmts.extend(
            _smt_accept_insert_stmts(
                record_idx=rec_idx,
                po_no=po_no,
                po_xh=po_xh,
                client_no=client_no,
                item_no=item_no,
                dt_lit=sql_lit(dt_str),
                wh_lit=wh_lit,
                qty_lit=qty_lit,
                unit_lit=sql_lit(unit),
                mcode_lit=sql_lit(m_code),
                sman_lit=sql_lit(s_man),
                rmk_sql=ln_rmk_sql,
                deliv_lit=sql_lit(deliv_no),
            )
        )

    stmts.extend(_smt_accept_no_alloc_stmts(sql_lit(yr)))
    stmts.extend(insert_stmts)
    return TxPlan(
        op="smt-accept-batch",
        menu_cdbhs=("010718",),
        stmts=tuple(stmts),
        verify_sql="SELECT 'NUVO_SMT_ACCEPT~' + RTRIM(@accept_no) + '~END'",
        target=f"{deliv_no}({len(lines)}行)",
        note=str(note or "").strip(),
    )


def build_smt_accept_to_1001_plan(payload: dict[str, Any], *, note: str = "") -> TxPlan:
    """Build TxPlan for `smt-accept-to-1001` (011001 -> optional promote/split/adjust + 1001 draft)."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    acc_no = _clean_smt_id(payload.get("accept_no"), "accept_no", 10, required=True)
    wh = _clean_smt_id(payload.get("warehouse"), "warehouse", 16, default="01")
    client_no = _clean_smt_id(payload.get("client_no"), "client_no", 20, required=True)
    dept_no = _clean_smt_id(payload.get("dept_no"), "dept_no", 16, default="0111")
    dj_val = _clean_smt_text(payload.get("dj_no"), "dj_no", 10)
    rmk = _clean_smt_text(payload.get("remark"), "remark", 100)
    today = _validate_smt_date(payload.get("bill_date"), "bill_date")
    yr = today[:4]
    chk_man = _clean_smt_text(payload.get("iqc_inspector"), "iqc_inspector", 10)
    chk_info = _clean_smt_text(payload.get("iqc_note"), "iqc_note", 60, default="PDA-IQC合格放行")
    req_lines = payload.get("lines")
    if not isinstance(req_lines, list) or not (1 <= len(req_lines) <= 50):
        raise ValueError("accept_no, client_no and 1..50 lines are required")

    has_promote = any(isinstance(ln, dict) and bool(ln.get("promote")) for ln in req_lines)
    if has_promote and not chk_man:
        raise ValueError("promote=true requires non-empty iqc_inspector")

    acc_lit = sql_lit(acc_no)
    wh_lit = sql_lit(wh)
    client_lit = sql_lit(client_no)
    dept_lit = sql_lit(dept_no)
    stmts: list[str] = [
        f"IF NOT EXISTS (SELECT 1 FROM kc_warehouse WHERE warehouse={wh_lit}) "
        "BEGIN RAISERROR('unknown_warehouse', 16, 1); ROLLBACK TRAN; RETURN END",
        f"IF NOT EXISTS (SELECT 1 FROM rs_dept WHERE dept_no={dept_lit}) "
        "BEGIN RAISERROR('unknown_dept', 16, 1); ROLLBACK TRAN; RETURN END",
    ]
    detail_stmts: list[str] = []
    seen_xh: set[int] = set()
    seen_plan_xh: set[int] = set()
    has_split = False
    split_count = 0

    for idx, ln in enumerate(req_lines, start=1):
        if not isinstance(ln, dict):
            raise ValueError(f"line {idx} must be a dict")
        xh = _parse_smt_pos_int(ln.get("xh"), f"lines[{idx - 1}].xh")
        plan_xh = _parse_smt_pos_int(ln.get("plan_xh"), f"lines[{idx - 1}].plan_xh")
        if xh in seen_xh or plan_xh in seen_plan_xh:
            raise ValueError("duplicate xh or plan_xh in lines")
        seen_xh.add(xh)
        seen_plan_xh.add(plan_xh)

        amt = _parse_smt_pos_dec(ln.get("amount"), f"lines[{idx - 1}].amount", max_scale=4)
        prc = _parse_smt_nonneg_dec(ln.get("price"), f"lines[{idx - 1}].price", max_scale=6)
        q_mode = _clean_smt_text(ln.get("qty_mode"), f"lines[{idx - 1}].qty_mode", default="exact").lower()
        if q_mode not in ("exact", "split", "adjust"):
            raise ValueError(f"invalid qty_mode: {q_mode!r}")

        orig_amt_raw = ln.get("orig_amount")
        if orig_amt_raw is not None and str(orig_amt_raw).strip() != "":
            orig_amt = _parse_smt_nonneg_dec(orig_amt_raw, f"lines[{idx - 1}].orig_amount")
        else:
            orig_amt = amt

        split_rem_raw = ln.get("split_remainder")
        if split_rem_raw is not None and str(split_rem_raw).strip() != "":
            split_rem = _parse_smt_nonneg_dec(split_rem_raw, f"lines[{idx - 1}].split_remainder")
        else:
            split_rem = Decimal("0")

        stock_xh_raw = ln.get("stock_xh")
        if stock_xh_raw is not None and str(stock_xh_raw).strip() != "":
            stock_xh = _parse_smt_nonneg_int(stock_xh_raw, f"lines[{idx - 1}].stock_xh")
        else:
            stock_xh = 0

        q_reason = _clean_smt_text(ln.get("qty_reason"), f"lines[{idx - 1}].qty_reason", 40, strip_semicolon=True)
        if q_mode == "split" and (split_rem <= 0 or len(req_lines) != 1):
            raise ValueError("split requires single line and positive split_remainder")

        mny = (prc * amt).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ino = _clean_smt_id(ln.get("item_no"), f"lines[{idx - 1}].item_no", 40, required=True)
        loc = _clean_smt_text(ln.get("location"), f"lines[{idx - 1}].location", 40, required=True)
        ord_no = _clean_smt_id(ln.get("order_no"), f"lines[{idx - 1}].order_no", 20)
        promote = bool(ln.get("promote"))

        ino_lit = sql_lit(ino)
        loc_lit = sql_lit(loc)
        ord_lit = sql_lit(ord_no)
        amt_lit = num_lit(amt)
        prc_lit = num_lit(prc)
        mny_lit = num_lit(mny, 2)

        stmts.append(
            f"IF (SELECT COUNT(*) FROM kc_kczz WHERE item_no={ino_lit} AND warehouse={wh_lit}) > 1 "
            "BEGIN RAISERROR('multi_location_redline', 16, 1); ROLLBACK TRAN; RETURN END"
        )
        stmts.append(
            "IF EXISTS (SELECT 1 FROM kc_account_detail d WITH (UPDLOCK, HOLDLOCK) "
            "JOIN kc_account_master m ON d.id = m.id "
            f"WHERE d.plan_no={acc_lit} AND d.plan_xh={plan_xh} AND m.event_no='1001') "
            "BEGIN RAISERROR('duplicate_1001_blocked', 16, 1); ROLLBACK TRAN; RETURN END"
        )
        if ord_no and stock_xh > 0:
            tot_need = (amt + split_rem) if q_mode == "split" else amt
            tot_need_lit = num_lit(tot_need)
            stmts.extend(
                [
                    f"DECLARE @po_qty_{xh} DECIMAL(18,4), @po_deliv_{xh} DECIMAL(18,4), @other_open_{xh} DECIMAL(18,4)",
                    f"SELECT @po_qty_{xh} = ISNULL(amount,0), @po_deliv_{xh} = ISNULL(delivery_amount,0) "
                    f"FROM cg_stock_detail WITH (UPDLOCK, HOLDLOCK) WHERE stock_no={ord_lit} AND record={stock_xh}",
                    f"SELECT @other_open_{xh} = ISNULL(SUM(CASE WHEN ISNULL(amount,0) > 0 THEN ISNULL(amount,0) "
                    "ELSE ISNULL(should_amount,0) END), 0) FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
                    f"WHERE stock_no={ord_lit} AND stock_xh={stock_xh} "
                    "AND RTRIM(ISNULL(status,'')) IN ('新单','可入库','检验') "
                    f"AND NOT (accept_no={acc_lit} AND record={plan_xh})",
                    f"IF ISNULL(@po_qty_{xh}, 0) > 0 AND "
                    f"(@po_deliv_{xh} + ISNULL(@other_open_{xh}, 0) + {tot_need_lit}) > (@po_qty_{xh} + 0.0001) "
                    "BEGIN RAISERROR('over_po_qty_blocked', 16, 1); ROLLBACK TRAN; RETURN END",
                ]
            )
        if q_mode == "split" and split_rem > 0:
            split_count += 1
            if split_count > 1:
                raise ValueError("at most one split line is allowed per smt-accept-to-1001 call")
            has_split = True
            rem_lit = num_lit(split_rem)
            rem_mny = (prc * split_rem).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            rem_mny_lit = num_lit(rem_mny, 2)
            split_info = f"分批拆自#{plan_xh}"
            split_chk_expr = (
                f"CASE WHEN RTRIM(ISNULL(check_man,''))='' THEN {sql_lit(chk_man)} ELSE check_man END"
                if chk_man
                else "check_man"
            )
            stmts.extend(
                [
                    "DECLARE @split_rec INT",
                    "SELECT @split_rec = ISNULL(MAX(record), 0) + 1 "
                    f"FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) WHERE accept_no={acc_lit}",
                    "INSERT INTO cg_accept_account (accept_no, record, client_no, stock_no, stock_xh, "
                    "accept_date, item_no, unit, price, money_code, should_amount, fact_amount, refuse_amount, "
                    "amount, money, check_info, check_man, check_date, check_result, store_no, store_man, "
                    "stock_man, invoice_bz, invoice_no, status, remark, custom2, color) "
                    "SELECT accept_no, @split_rec, client_no, stock_no, stock_xh, accept_date, item_no, "
                    f"unit, price, money_code, {rem_lit}, {rem_lit}, 0, {rem_lit}, {rem_mny_lit}, "
                    f"{sql_lit(split_info)}, {split_chk_expr}, ISNULL(check_date, GETDATE()), 'y', "
                    "store_no, store_man, stock_man, invoice_bz, invoice_no, '可入库', remark, custom2, color "
                    f"FROM cg_accept_account WHERE accept_no={acc_lit} AND record={plan_xh} "
                    f"AND item_no={ino_lit} AND client_no={client_lit} "
                    "AND RTRIM(ISNULL(status,'')) IN ('新单','可入库')",
                    "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('cg_accept_split_failed', 16, 1); ROLLBACK TRAN; RETURN END",
                ]
            )
        if promote:
            should_part = f"should_amount={amt_lit}, " if q_mode == "split" else ""
            stmts.extend(
                [
                    f"UPDATE cg_accept_account SET status='可入库', check_result='y', {should_part}"
                    f"fact_amount={amt_lit}, refuse_amount=0, amount={amt_lit}, money={mny_lit}, "
                    f"check_man={sql_lit(chk_man)}, check_date=GETDATE(), check_info={sql_lit(chk_info)} "
                    f"WHERE accept_no={acc_lit} AND record={plan_xh} AND item_no={ino_lit} "
                    f"AND client_no={client_lit} AND RTRIM(ISNULL(status,''))='新单'",
                    "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('cg_accept_account_state_changed', 16, 1); "
                    "ROLLBACK TRAN; RETURN END",
                ]
            )
        elif q_mode == "split":
            stmts.extend(
                [
                    f"UPDATE cg_accept_account SET should_amount={amt_lit}, fact_amount={amt_lit}, "
                    f"amount={amt_lit}, money={mny_lit} "
                    f"WHERE accept_no={acc_lit} AND record={plan_xh} AND item_no={ino_lit} "
                    f"AND client_no={client_lit} AND RTRIM(ISNULL(status,''))='可入库' "
                    "AND LOWER(RTRIM(ISNULL(check_result,'')))='y'",
                    "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('cg_accept_account_not_ready', 16, 1); "
                    "ROLLBACK TRAN; RETURN END",
                ]
            )
        elif q_mode == "adjust" and abs(amt - orig_amt) > Decimal("0.0001"):
            adj_note = truncate_cp936(f"少入:{q_reason}", 30)
            stmts.extend(
                [
                    "IF NOT EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
                    f"WHERE accept_no={acc_lit} AND record={plan_xh} AND item_no={ino_lit} "
                    f"AND client_no={client_lit} AND RTRIM(ISNULL(status,''))='可入库' "
                    "AND LOWER(RTRIM(ISNULL(check_result,'')))='y' "
                    f"AND ISNULL(amount,0) + 0.0001 >= {amt_lit}) "
                    "BEGIN RAISERROR('exceeds_iqc_pass_qty', 16, 1); ROLLBACK TRAN; RETURN END",
                    f"UPDATE cg_accept_account SET fact_amount={amt_lit}, "
                    f"refuse_amount=ISNULL(refuse_amount,0)+(ISNULL(amount,0)-{amt_lit}), "
                    f"amount={amt_lit}, money={mny_lit}, "
                    "remark=CASE WHEN DATALENGTH(RTRIM(ISNULL(remark,''))) <= 25 "
                    f"THEN RTRIM(ISNULL(remark,'')) + ' ' + {sql_lit(adj_note)} "
                    "ELSE RTRIM(ISNULL(remark,'')) END "
                    f"WHERE accept_no={acc_lit} AND record={plan_xh} AND item_no={ino_lit} "
                    f"AND client_no={client_lit} AND RTRIM(ISNULL(status,''))='可入库' "
                    "AND LOWER(RTRIM(ISNULL(check_result,'')))='y'",
                    "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('cg_accept_account_not_ready', 16, 1); "
                    "ROLLBACK TRAN; RETURN END",
                ]
            )
        else:
            stmts.append(
                "IF NOT EXISTS (SELECT 1 FROM cg_accept_account WITH (UPDLOCK, HOLDLOCK) "
                f"WHERE accept_no={acc_lit} AND record={plan_xh} AND item_no={ino_lit} "
                f"AND client_no={client_lit} AND RTRIM(ISNULL(status,''))='可入库' "
                "AND LOWER(RTRIM(ISNULL(check_result,'')))='y') "
                "BEGIN RAISERROR('cg_accept_account_not_ready', 16, 1); ROLLBACK TRAN; RETURN END"
            )
        detail_stmts.append(
            "INSERT INTO kc_account_detail (id, xh, item_no, location, order_no, h_amount, amount, "
            "price, money, plan_no, plan_xh, status) VALUES "
            f"(@rkd_id, {xh}, {ino_lit}, {loc_lit}, {ord_lit}, {amt_lit}, {amt_lit}, {prc_lit}, "
            f"{mny_lit}, {acc_lit}, {plan_xh}, '')"
        )

    stmts.extend(
        [
            "DECLARE @rkd_id CHAR(10)",
            f"SELECT @rkd_id = 's' + {sql_lit(yr)} + RIGHT('00000' + "
            "CAST(ISNULL(MAX(CAST(SUBSTRING(id,6,5) AS INT)),0) + 1 AS VARCHAR(5)), 5) "
            "FROM kc_account_master WITH (UPDLOCK, HOLDLOCK) "
            f"WHERE id LIKE {sql_lit('s' + yr + '%')} AND LEN(RTRIM(id)) = 10 "
            "AND SUBSTRING(id,6,5) NOT LIKE '%[^0-9]%' COLLATE Chinese_PRC_BIN",
            "IF EXISTS (SELECT 1 FROM kc_account_detail WHERE id = @rkd_id) "
            "BEGIN RAISERROR('rkd_id_collision', 16, 1); ROLLBACK TRAN; RETURN END",
            "INSERT INTO kc_account_master (id, dj_no, event_no, sf_flag, is_tzd, warehouse, "
            "client_no, dept_no, kd_man, h_date, i_date, by_man, status, remark) VALUES "
            f"(@rkd_id, {sql_lit(dj_val)}, '1001', 's', 'n', {wh_lit}, {client_lit}, {dept_lit}, "
            f"{SESSION_YHMC_LIT}, {sql_lit(today)}, GETDATE(), '', '新单', {sql_lit(rmk)})",
            *detail_stmts,
        ]
    )
    verify_sql = (
        "SELECT 'NUVO_SMT_1001~' + RTRIM(@rkd_id) + '~END' + CHAR(10) + "
        "'NUVO_SMT_SPLIT~' + CAST(@split_rec AS VARCHAR(10)) + '~END'"
        if has_split
        else "SELECT 'NUVO_SMT_1001~' + RTRIM(@rkd_id) + '~END'"
    )
    return TxPlan(
        op="smt-accept-to-1001",
        menu_cdbhs=("011001",),
        stmts=tuple(stmts),
        verify_sql=verify_sql,
        target=acc_no,
        note=str(note or "").strip(),
    )
