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

MAX_TX_PLAN_BYTES = 524288
MAX_TX_PLAN_STMTS = 1000
MAX_TX_PLAN_MENUS = 10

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


@contextmanager
def write_tx_plan_file(plan: TxPlan) -> Iterator[Path]:
    """Write `plan` as UTF-8 JSON to a short-lived temp file and clean up on exit."""
    raw = json.dumps(plan.to_dict(), ensure_ascii=False).encode("utf-8")
    if not (0 < len(raw) <= MAX_TX_PLAN_BYTES):
        raise ValueError(
            f"tx-plan payload size {len(raw)} bytes outside 1..{MAX_TX_PLAN_BYTES}"
        )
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
