#!/usr/bin/env python3
"""ERP PO two-stage batch confirmation adapter (Option C: Native PB State Machine).

Tools exposed (wired into ``adapters/erp/erp_service.py``):
  1. ``erp_po_confirm_list`` (``lock="erp_read"``, read-only):
     Lists pending purchase orders across one or all 4 company databases
     (``newnuvo``, ``nuvo``, ``maixu``, ``hangka``), summing detail amounts and
     reporting live caller stage permissions (``010707`` / ``010708``).
  2. ``erp_po_confirm`` (``lock="erp_po_confirm"``, ``dry_run_when={"commit": False}``):
     Two-phase batch state transition matching native PB ``cggl_w.pbd``:
       - ``buyer_confirm`` (010707): ``新单`` -> ``采购员确认`` (master status only)
       - ``audit_confirm`` (010708): ``采购员确认`` -> ``已确认`` (master + ok_man/ok_date + details)
"""

from __future__ import annotations

import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from adapters._two_phase import (  # noqa: E402
    AdapterError,
    TwoPhaseGuard,
    is_sqlite_store_path,
    require_dm_only,
    resolve_preview_store_path,
    run_exec_cli,
)
from adapters.erp._erp_cli import (  # noqa: E402
    ALLOWED_DATABASES,
    TransitionSpec,
    check_safe_text,
    ensure_session,
    erp_exec,
    erp_exec_tx_plan,
    erp_query,
    erp_root,
    parse_sentinel_rows,
    resolve_erp_bh,
    run_two_phase_transition,
    sql_ascii_expr,
    validate_bool,
    validate_note,
)
from services.sksoft_erp.erp_sql import build_po_confirm_plan  # noqa: E402

PREVIEW_PREFIX = "ppoc"
PREVIEW_TTL_SEC = 300
DEFAULT_STAGE = "buyer_confirm"
MAX_BATCH_SIZE = 50
_LINE_QUERY_CHUNK_SIZE = 25
PO_NO_RE = re.compile(r"^[A-Za-z0-9._-]{1,10}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SQL_ERR_RE = re.compile(
    r"(?i)(\[error\]|\[reject\]|\[denied\]|Msg\s+\d+,\s*Level\s+\d+|ROLLBACK\s+TRAN|SqlException|RAISERROR)"
)
_INTERNAL_LEAK_RE = re.compile(
    r"(?i)(\.ps1|\.json|powershell|NUVO_|tx-plan|-PlanFile|\\\\\.\\pipe|[A-Za-z]:\\|/(?:tmp|var|opt|Users)/|"
    r"cg_stock_|cg_supply_|jc_itemdata|xt_yh|\bSELECT\b|\bUPDATE\b)"
)
_LIST_ALLOWED_ARGS = frozenset(
    {"db", "stage", "po_no", "since", "until", "by_man", "supplier", "include_lines", "include_empty"}
)
_CONFIRM_ALLOWED_ARGS = frozenset({"db", "po_nos", "stage", "commit", "preview_token", "note"})


@dataclass(frozen=True)
class StageSpec:
    stage: str
    from_status: str
    to_status: str
    menu_cdbh: str
    label: str
    wrong_status_code: str
    updates_ok_man: bool
    updates_detail_status: bool


STAGE_SPECS: dict[str, StageSpec] = {
    "buyer_confirm": StageSpec(
        stage="buyer_confirm",
        from_status="新单",
        to_status="采购员确认",
        menu_cdbh="010707",
        label="采购员确认（一阶段）",
        wrong_status_code="STATUS_NOT_NEW",
        updates_ok_man=False,
        updates_detail_status=False,
    ),
    "audit_confirm": StageSpec(
        stage="audit_confirm",
        from_status="采购员确认",
        to_status="已确认",
        menu_cdbh="010708",
        label="采购审核确认（二阶段）",
        wrong_status_code="STATUS_MISMATCH",
        updates_ok_man=True,
        updates_detail_status=True,
    ),
}


@dataclass(frozen=True)
class PoHeader:
    po_no: str
    client_no: str
    supplier_name: str
    stock_date: str
    delivery_date: str
    stock_man: str
    make_man: str
    make_date: str
    ok_man: str
    ok_date: str
    status: str
    remark: str
    line_count: int
    total_amount_str: str
    total_qty_str: str


@dataclass(frozen=True)
class PoLine:
    po_no: str
    record: int
    item_no: str
    item_name: str
    xhgg: str
    unit: str
    amount: str
    price: str
    price_tax: str
    sum_money: str
    delivery_date: str
    status: str


@dataclass(frozen=True)
class PoConfirmRow:
    po_no: str
    status: str
    ok_man: str
    detail_total: int
    detail_matched: int


@dataclass(frozen=True)
class ValidatedConfirm:
    database: str
    stage_spec: StageSpec
    po_nos: tuple[str, ...]
    sorted_po_nos: tuple[str, ...]


@dataclass(frozen=True)
class PoConfirmState:
    permissions: frozenset[str]
    headers_by_no: dict[str, PoHeader]
    lines_by_no: dict[str, list[PoLine]]


def _state_path(env_key: str, filename: str) -> Path:
    raw = os.environ.get(env_key, "").strip()
    return Path(raw) if raw else (erp_root() / "state" / filename)


def _make_guard() -> TwoPhaseGuard:
    used_path = resolve_preview_store_path("NUVO_ERP_PO_CONFIRM_USED_STORE")
    minted_raw = os.environ.get("NUVO_ERP_PO_CONFIRM_MINTED_STORE", "").strip()
    minted_path = (
        Path(minted_raw)
        if minted_raw
        else (used_path if is_sqlite_store_path(used_path) else used_path.with_name(f"{used_path.stem}.minted.json"))
    )
    return TwoPhaseGuard(
        prefix=PREVIEW_PREFIX,
        used_store_path=used_path,
        minted_store_path=minted_path,
        ttl_sec=PREVIEW_TTL_SEC,
        known_prefixes=(PREVIEW_PREFIX, "pplan", "pmrp", "p2001", "pstock", "pproc", "ppat", "ptrk", "pqa"),
    )


def _audit_log_path() -> Path:
    return _state_path("NUVO_ERP_PO_CONFIRM_AUDIT_LOG", "po-confirm-audit.jsonl")


def _sanitize_error(exc: AdapterError, fallback: str) -> AdapterError:
    if _INTERNAL_LEAK_RE.search(exc.message or ""):
        return AdapterError(exc.code, fallback)
    return exc


def _fmt_decimal(raw: str, places: int = 2) -> str:
    txt = (raw or "").strip() or "0"
    try:
        val = Decimal(txt)
    except InvalidOperation:
        return f"{Decimal(0):.{places}f}"
    return f"{val:.{places}f}"


def _fmt_qty(raw: str) -> str:
    txt = (raw or "").strip() or "0"
    try:
        val = Decimal(txt)
    except InvalidOperation:
        return "0"
    norm = format(val.normalize(), "f")
    return norm.rstrip("0").rstrip(".") if "." in norm else norm


def _reject_unknown_args(args: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(args.keys()) - allowed)
    if unknown:
        raise AdapterError("UNKNOWN_ARG", f"不支持的参数：{', '.join(unknown)}")


def _require_db(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise AdapterError("DB_REQUIRED", f"必须指定账套 db（允许值：{', '.join(ALLOWED_DATABASES)}）。")
    if not isinstance(raw, str):
        raise AdapterError("DB_NOT_ALLOWED", f"账套 db 必须为字符串（允许值：{', '.join(ALLOWED_DATABASES)}）。")
    db = raw.strip().lower()
    if db not in ALLOWED_DATABASES:
        raise AdapterError("DB_NOT_ALLOWED", f"不支持的账套 {db!r}，允许值：{', '.join(ALLOWED_DATABASES)}。")
    return db


def _optional_db(raw: Any) -> str | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    return _require_db(raw)


def _validate_stage(raw: Any, *, allow_all: bool = False) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_STAGE
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", "stage 必须为字符串。")
    val = raw.strip().lower()
    allowed = (*STAGE_SPECS.keys(), "all") if allow_all else tuple(STAGE_SPECS.keys())
    if val not in allowed:
        raise AdapterError("INVALID_ARG", f"无效的 stage {val!r}，允许值：{', '.join(allowed)}。")
    return val


def _validate_po_no(raw: Any, field: str = "po_no") -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise AdapterError("INVALID_ARG", f"{field} 必须为非空采购单号。")
    val = raw.strip()
    if not PO_NO_RE.match(val):
        raise AdapterError("INVALID_ARG", f"{field} 格式无效：{val!r}（仅支持 1-10 位字母/数字/.-_）。")
    return val


def _validate_po_nos(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise AdapterError("INVALID_ARG", "po_nos 必须为包含 1~50 个采购单号的非空数组。")
    if len(raw) > MAX_BATCH_SIZE:
        raise AdapterError("INVALID_ARG", f"单批最多确认 {MAX_BATCH_SIZE} 张采购订单（当前 {len(raw)} 张）。")
    seen: set[str] = set()
    out: list[str] = []
    for idx, item in enumerate(raw):
        po_no = _validate_po_no(item, field=f"po_nos[{idx}]")
        if po_no in seen:
            raise AdapterError("INVALID_ARG", f"po_nos 包含重复单号：{po_no}。")
        seen.add(po_no)
        out.append(po_no)
    return tuple(out)


def _validate_date(name: str, raw: Any) -> str | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{name} 必须为 YYYY-MM-DD 日期字符串。")
    val = raw.strip()
    if not DATE_RE.match(val):
        raise AdapterError("INVALID_ARG", f"{name} 格式须为 YYYY-MM-DD，收到 {val!r}。")
    try:
        datetime.strptime(val, "%Y-%m-%d")
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", f"{name} 不是有效日期：{val!r}。") from exc
    return val


def _validate_search_text(name: str, raw: Any) -> str | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{name} 必须为字符串。")
    val = raw.strip()
    check_safe_text(name, val)
    if len(val) > 60:
        raise AdapterError("INVALID_ARG", f"{name} 长度不能超过 60 个字符。")
    return val


def _validate_commit_note(raw: Any) -> str:
    if raw is None or not isinstance(raw, str) or len(raw.strip()) < 4:
        raise AdapterError("NOTE_REQUIRED", "正式提交必须提供不少于 4 个字的确认说明 note。")
    return validate_note(raw)


def _sql_clean_text(col: str, max_len: int | None = None) -> str:
    expr = f"REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL({col},''))),'~',' '),CHAR(13),' '),CHAR(10),' ')"
    return f"LEFT({expr}, {max_len})" if max_len is not None else expr


def _sql_like_expr(text: str) -> str:
    escaped = text.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
    return f"'%' + {sql_ascii_expr(escaped)} + '%'"


def _optional_po_no(raw: Any) -> str | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    return _validate_po_no(raw, field="po_no")


def _validate_preview_token_arg(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", "preview_token 必须为字符串。")
    return raw.strip()


def _run_query_and_parse(
    query_fn: Callable[..., str],
    session_file: Path | None,
    database: str,
    sql: str,
    *,
    row_prefix: str,
    expected_cols: int,
    done_marker: str,
) -> list[list[str]]:
    try:
        out = query_fn(session_file, database, sql)
        return parse_sentinel_rows(
            out,
            row_prefix=row_prefix,
            expected_cols=expected_cols,
            done_marker=done_marker,
        )
    except AdapterError as exc:
        raise _sanitize_error(exc, f"查询 ERP 账套 {database} 失败，请稍后重试或联系管理员。") from exc


def _query_caller_permissions(
    session_file: Path | None,
    database: str,
    bh: str,
    *,
    query_fn: Callable[..., str] = erp_query,
) -> frozenset[str]:
    sql = (
        "SELECT 'NUVO_PO_PERM~' + LTRIM(RTRIM(cdbh)) + '~END' AS row_text "
        "FROM xt_yhqx "
        f"WHERE LTRIM(RTRIM(bh))={sql_ascii_expr(bh)} "
        "AND cdbh IN ('010707','010708') AND qx=1 AND ks=1 "
        "UNION ALL SELECT 'NUVO_PO_PERM_DONE~END'"
    )
    rows = _run_query_and_parse(
        query_fn,
        session_file,
        database,
        sql,
        row_prefix="NUVO_PO_PERM~",
        expected_cols=1,
        done_marker="NUVO_PO_PERM_DONE~END",
    )
    return frozenset(r[0].strip() for r in rows if r and r[0].strip())


def _query_po_headers(
    session_file: Path | None,
    database: str,
    *,
    statuses: tuple[str, ...] | None = None,
    po_nos: tuple[str, ...] | None = None,
    since: str | None = None,
    until: str | None = None,
    by_man: str | None = None,
    supplier: str | None = None,
    include_empty: bool = True,
    query_fn: Callable[..., str] = erp_query,
) -> list[PoHeader]:
    where: list[str] = ["1=1"]
    detail_where = ""
    if statuses:
        status_exprs = ", ".join(sql_ascii_expr(s) for s in statuses)
        where.append(f"LTRIM(RTRIM(ISNULL(m.status,''))) IN ({status_exprs})")
        detail_where = (
            "WHERE LTRIM(RTRIM(d.stock_no)) IN ("
            "SELECT LTRIM(RTRIM(m2.stock_no)) FROM cg_stock_master m2 "
            f"WHERE LTRIM(RTRIM(ISNULL(m2.status,''))) IN ({status_exprs}))"
        )
    if po_nos:
        in_list = ", ".join(sql_ascii_expr(p) for p in po_nos)
        where.append(f"LTRIM(RTRIM(m.stock_no)) IN ({in_list})")
        detail_where = f"WHERE LTRIM(RTRIM(d.stock_no)) IN ({in_list})"
    if since:
        where.append(f"m.stock_date >= CONVERT(datetime, {sql_ascii_expr(since)}, 120)")
    if until:
        where.append(f"m.stock_date < DATEADD(day, 1, CONVERT(datetime, {sql_ascii_expr(until)}, 120))")
    if by_man:
        lk = _sql_like_expr(by_man)
        where.append(
            f"(LTRIM(RTRIM(ISNULL(m.stock_man,''))) LIKE {lk} OR LTRIM(RTRIM(ISNULL(m.make_man,''))) LIKE {lk})"
        )
    if supplier:
        lk = _sql_like_expr(supplier)
        where.append(
            f"(LTRIM(RTRIM(ISNULL(m.client_no,''))) LIKE {lk} OR LTRIM(RTRIM(ISNULL(s.client_name,''))) LIKE {lk})"
        )
    if not include_empty:
        where.append("ISNULL(da.line_count, 0) > 0")

    # Split across 5 columns so every varchar stays strictly below TDS 4.2's 255-byte single-column ceiling
    # even in worst-case all-CJK (2 CP936 bytes per char).
    sql = (
        "SELECT 'NUVO_PO_HDR~' + LEFT(LTRIM(RTRIM(m.stock_no)), 10) + '~' "
        f"+ {_sql_clean_text('m.client_no', 20)} + '~' AS c1, "
        f"{_sql_clean_text('s.client_name', 80)} + '~' AS c2, "
        "ISNULL(CONVERT(varchar(10), m.stock_date, 120), '') + '~' "
        "+ ISNULL(CONVERT(varchar(10), m.delivery_date, 120), '') + '~' "
        f"+ {_sql_clean_text('m.stock_man', 20)} + '~' "
        f"+ {_sql_clean_text('m.make_man', 20)} + '~' "
        "+ ISNULL(CONVERT(varchar(19), m.make_date, 120), '') + '~' "
        f"+ {_sql_clean_text('m.ok_man', 20)} + '~' "
        "+ ISNULL(CONVERT(varchar(19), m.ok_date, 120), '') + '~' "
        f"+ {_sql_clean_text('m.status', 16)} + '~' AS c3, "
        f"{_sql_clean_text('m.remark', 120)} + '~' AS c4, "
        "CAST(ISNULL(da.line_count, 0) AS varchar(16)) + '~' "
        "+ CAST(ISNULL(da.total_amount, 0) AS varchar(30)) + '~' "
        "+ CAST(ISNULL(da.total_qty, 0) AS varchar(30)) + '~END' AS c5 "
        "FROM cg_stock_master m "
        "LEFT JOIN cg_supply_info s ON RTRIM(s.client_no) = RTRIM(m.client_no) "
        "LEFT JOIN ("
        "SELECT LTRIM(RTRIM(d.stock_no)) AS stock_no, COUNT(*) AS line_count, "
        "ISNULL(SUM(COALESCE(d.sum_money, d.money, 0)), 0) AS total_amount, "
        "ISNULL(SUM(ISNULL(d.amount, 0)), 0) AS total_qty "
        f"FROM cg_stock_detail d {detail_where} "
        "GROUP BY LTRIM(RTRIM(d.stock_no))"
        ") da ON da.stock_no = LTRIM(RTRIM(m.stock_no)) "
        f"WHERE {' AND '.join(where)} "
        "UNION ALL SELECT 'NUVO_PO_HDR_DONE~END', '', '', '', ''"
    )
    rows = _run_query_and_parse(
        query_fn,
        session_file,
        database,
        sql,
        row_prefix="NUVO_PO_HDR~",
        expected_cols=15,
        done_marker="NUVO_PO_HDR_DONE~END",
    )
    headers: list[PoHeader] = []
    for cols in rows:
        try:
            line_count = int(cols[12].strip() or "0")
        except ValueError:
            line_count = 0
        headers.append(
            PoHeader(
                po_no=cols[0].strip(),
                client_no=cols[1].strip(),
                supplier_name=cols[2].strip(),
                stock_date=cols[3].strip(),
                delivery_date=cols[4].strip(),
                stock_man=cols[5].strip(),
                make_man=cols[6].strip(),
                make_date=cols[7].strip(),
                ok_man=cols[8].strip(),
                ok_date=cols[9].strip(),
                status=cols[10].strip(),
                remark=cols[11].strip(),
                line_count=line_count,
                total_amount_str=_fmt_decimal(cols[13], 2),
                total_qty_str=_fmt_qty(cols[14]),
            )
        )
    headers.sort(key=lambda h: (h.stock_date, h.po_no), reverse=True)
    return headers


def _query_po_lines(
    session_file: Path | None,
    database: str,
    po_nos: tuple[str, ...],
    *,
    query_fn: Callable[..., str] = erp_query,
) -> dict[str, list[PoLine]]:
    if not po_nos:
        return {}
    unit_expr = (
        "COALESCE(NULLIF(LTRIM(RTRIM(ISNULL(d.unit,''))),''), "
        "NULLIF(LTRIM(RTRIM(ISNULL(i.unit,''))),''), '')"
    )
    by_no: dict[str, list[PoLine]] = {}
    for offset in range(0, len(po_nos), _LINE_QUERY_CHUNK_SIZE):
        chunk = po_nos[offset : offset + _LINE_QUERY_CHUNK_SIZE]
        in_list = ", ".join(sql_ascii_expr(p) for p in chunk)
        # Split across 4 columns so every varchar stays strictly below TDS 4.2's 255-byte single-column ceiling.
        sql = (
            "SELECT 'NUVO_PO_LINE~' + LEFT(LTRIM(RTRIM(d.stock_no)), 10) + '~' "
            "+ CAST(ISNULL(d.record, 0) AS varchar(12)) + '~' "
            f"+ {_sql_clean_text('d.item_no', 32)} + '~' AS c1, "
            f"{_sql_clean_text('i.item_name', 80)} + '~' AS c2, "
            f"{_sql_clean_text('i.xhgg', 80)} + '~' AS c3, "
            f"{_sql_clean_text(unit_expr, 20)} + '~' "
            "+ CAST(ISNULL(d.amount, 0) AS varchar(30)) + '~' "
            "+ CAST(ISNULL(d.price, 0) AS varchar(30)) + '~' "
            "+ CAST(ISNULL(d.price_tax, 0) AS varchar(30)) + '~' "
            "+ CAST(COALESCE(d.sum_money, d.money, 0) AS varchar(30)) + '~' "
            "+ ISNULL(CONVERT(varchar(10), d.delivery_date, 120), '') + '~' "
            f"+ {_sql_clean_text('d.status', 16)} + '~END' AS c4 "
            "FROM cg_stock_detail d "
            "LEFT JOIN jc_itemdata i ON RTRIM(i.item_no) = RTRIM(d.item_no) "
            f"WHERE LTRIM(RTRIM(d.stock_no)) IN ({in_list}) "
            "UNION ALL SELECT 'NUVO_PO_LINE_DONE~END', '', '', ''"
        )
        rows = _run_query_and_parse(
            query_fn,
            session_file,
            database,
            sql,
            row_prefix="NUVO_PO_LINE~",
            expected_cols=12,
            done_marker="NUVO_PO_LINE_DONE~END",
        )
        for cols in rows:
            try:
                rec = int(cols[1].strip() or "0")
            except ValueError:
                rec = 0
            line = PoLine(
                po_no=cols[0].strip(),
                record=rec,
                item_no=cols[2].strip(),
                item_name=cols[3].strip(),
                xhgg=cols[4].strip(),
                unit=cols[5].strip(),
                amount=_fmt_qty(cols[6]),
                price=_fmt_qty(cols[7]),
                price_tax=_fmt_qty(cols[8]),
                sum_money=_fmt_decimal(cols[9], 2),
                delivery_date=cols[10].strip(),
                status=cols[11].strip(),
            )
            by_no.setdefault(line.po_no, []).append(line)
    for lines in by_no.values():
        lines.sort(key=lambda ln: ln.record)
    return by_no


def _header_to_dict(hdr: PoHeader, *, db: str, lines: list[PoLine] | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "db": db,
        "po_no": hdr.po_no,
        "client_no": hdr.client_no,
        "supplier_name": hdr.supplier_name,
        "stock_date": hdr.stock_date,
        "delivery_date": hdr.delivery_date,
        "stock_man": hdr.stock_man,
        "make_man": hdr.make_man,
        "make_date": hdr.make_date,
        "ok_man": hdr.ok_man,
        "ok_date": hdr.ok_date,
        "status": hdr.status,
        "remark": hdr.remark,
        "line_count": hdr.line_count,
        "total_qty": hdr.total_qty_str,
        "total_amount": hdr.total_amount_str,
    }
    if lines is not None:
        item["lines"] = [
            {
                "record": ln.record,
                "item_no": ln.item_no,
                "item_name": ln.item_name,
                "xhgg": ln.xhgg,
                "unit": ln.unit,
                "amount": ln.amount,
                "price": ln.price,
                "price_tax": ln.price_tax,
                "sum_money": ln.sum_money,
                "delivery_date": ln.delivery_date,
                "status": ln.status,
            }
            for ln in lines
        ]
    return item


def _assert_preflight_eligible(validated: ValidatedConfirm, state: PoConfirmState) -> None:
    spec = validated.stage_spec
    missing = [p for p in validated.po_nos if p not in state.headers_by_no]
    if missing:
        raise AdapterError(
            "PO_NOT_FOUND",
            f"账套 {validated.database} 中未找到采购订单：{', '.join(missing)}。",
            details={"db": validated.database, "missing_po_nos": missing},
        )
    wrong = [
        {"po_no": p, "status": state.headers_by_no[p].status, "ok_man": state.headers_by_no[p].ok_man}
        for p in validated.po_nos
        if state.headers_by_no[p].status != spec.from_status
    ]
    if wrong:
        summary = "；".join(f"{w['po_no']}（当前状态：{w['status'] or '空'}）" for w in wrong)
        raise AdapterError(
            spec.wrong_status_code,
            f"以下采购订单当前状态不是「{spec.from_status}」，无法执行{spec.label}：{summary}。",
            details={
                "db": validated.database,
                "stage": spec.stage,
                "expected_status": spec.from_status,
                "mismatched": wrong,
            },
        )
    empty = [p for p in validated.po_nos if state.headers_by_no[p].line_count <= 0]
    if empty:
        raise AdapterError(
            "EMPTY_PO_LINES",
            f"以下采购订单没有明细行，已拒绝确认：{', '.join(empty)}。",
            details={"db": validated.database, "empty_po_nos": empty},
        )


def _parse_and_verify_confirm_output(
    stdout: str,
    *,
    validated: ValidatedConfirm,
    state: PoConfirmState,
    commit: bool,
) -> list[PoConfirmRow]:
    has_committed = "[committed]" in stdout
    has_dry_run = "[dry-run]" in stdout
    if commit and (not has_committed or has_dry_run):
        raise AdapterError(
            "ERP_WRITE_UNCONFIRMED",
            "ERP 未返回明确的正式提交标记，请先核查采购订单状态后再决定后续操作。",
        )
    if not commit and (not has_dry_run or has_committed):
        raise AdapterError(
            "ERP_WRITE_UNCONFIRMED",
            "ERP 预演未返回预期的回滚标记，已中止确认流程。",
        )
    if _SQL_ERR_RE.search(stdout):
        raise AdapterError(
            "ERP_WRITE_UNCONFIRMED",
            "ERP 执行输出包含异常错误标记，已判定本次确认结果未验证通过。",
        )

    try:
        raw_rows = parse_sentinel_rows(stdout, row_prefix="NUVO_PO_CONFIRM_ROW~", expected_cols=5)
    except AdapterError as exc:
        raise AdapterError("ERP_WRITE_UNCONFIRMED", "ERP 确认回执格式异常，未验证通过。") from exc
    parsed: dict[str, PoConfirmRow] = {}
    for cols in raw_rows:
        po_no = cols[0].strip()
        if po_no in parsed:
            raise AdapterError("ERP_WRITE_UNCONFIRMED", f"ERP 回执包含重复单号 {po_no}。")
        try:
            d_total = int(cols[3].strip())
            d_matched = int(cols[4].strip())
        except ValueError as exc:
            raise AdapterError("ERP_WRITE_UNCONFIRMED", f"ERP 回执中单号 {po_no} 的明细计数格式异常。") from exc
        parsed[po_no] = PoConfirmRow(
            po_no=po_no,
            status=cols[1].strip(),
            ok_man=cols[2].strip(),
            detail_total=d_total,
            detail_matched=d_matched,
        )

    expected_set = set(validated.po_nos)
    if set(parsed.keys()) != expected_set:
        raise AdapterError(
            "ERP_WRITE_UNCONFIRMED",
            f"ERP 回执单号集合与请求不一致（请求 {len(expected_set)} 张，回执 {len(parsed)} 张）。",
        )

    spec = validated.stage_spec
    verified: list[PoConfirmRow] = []
    for po_no in validated.po_nos:
        row = parsed[po_no]
        pre = state.headers_by_no[po_no]
        if row.status != spec.to_status:
            raise AdapterError(
                "ERP_WRITE_UNCONFIRMED",
                f"采购订单 {po_no} 回执状态为「{row.status}」，与预期「{spec.to_status}」不符。",
            )
        if row.detail_total <= 0 or row.detail_total != pre.line_count:
            raise AdapterError(
                "ERP_WRITE_UNCONFIRMED",
                f"采购订单 {po_no} 明细行数回执异常（预期 {pre.line_count}，实际 {row.detail_total}）。",
            )
        if row.detail_matched != row.detail_total:
            raise AdapterError(
                "ERP_WRITE_UNCONFIRMED",
                f"采购订单 {po_no} 明细状态回执不一致（{row.detail_matched}/{row.detail_total}）。",
            )
        if spec.updates_ok_man and not row.ok_man:
            raise AdapterError(
                "ERP_WRITE_UNCONFIRMED",
                f"采购订单 {po_no} 二阶段确认未写入审核人。",
            )
        if not spec.updates_ok_man and row.ok_man != pre.ok_man:
            raise AdapterError(
                "ERP_WRITE_UNCONFIRMED",
                f"采购订单 {po_no} 一阶段确认出现非预期审核人变更。",
            )
        verified.append(row)
    return verified


def handle_po_confirm_list(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    ensure_session_fn: Callable[[str, str], Path] | None = None,
    query_fn: Callable[..., str] | None = None,
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise AdapterError("INVALID_ARG", "arguments 必须为对象。")
    if not isinstance(caller, dict):
        raise AdapterError("MISSING_CALLER", "缺少网关调用者身份上下文。")

    _reject_unknown_args(args, _LIST_ALLOWED_ARGS)
    db_opt = _optional_db(args.get("db"))
    stage = _validate_stage(args.get("stage"), allow_all=True)
    po_no = _optional_po_no(args.get("po_no"))
    since = _validate_date("since", args.get("since"))
    until = _validate_date("until", args.get("until"))
    if since and until and since > until:
        raise AdapterError("INVALID_ARG", f"开始日期 {since} 不能晚于结束日期 {until}。")
    by_man = _validate_search_text("by_man", args.get("by_man"))
    supplier = _validate_search_text("supplier", args.get("supplier"))
    include_lines = validate_bool("include_lines", args.get("include_lines"), default=False)
    include_empty = validate_bool("include_empty", args.get("include_empty"), default=False)

    statuses = (
        ("新单", "采购员确认")
        if stage == "all"
        else (STAGE_SPECS[stage].from_status,)
    )
    target_dbs = (db_opt,) if db_opt else ALLOWED_DATABASES
    _ = ensure_session_fn  # Unused: read-only list runs `erp.ps1 query` without a write session.
    q_fn = query_fn or erp_query

    all_orders: list[dict[str, Any]] = []
    perms_by_db: dict[str, dict[str, bool]] = {}
    by_db_summary: dict[str, dict[str, Any]] = {}
    db_errors: dict[str, str] = {}
    total_amount = Decimal("0.00")
    total_lines = 0
    succeeded = 0
    first_unmapped_err: AdapterError | None = None
    first_query_err: AdapterError | None = None

    try:
        for db in target_dbs:
            try:
                bh = resolve_erp_bh(caller, db)
            except AdapterError as exc:
                if db_opt is not None:
                    raise _sanitize_error(exc, "当前账号尚未绑定 ERP 操作员，无法查询采购订单。") from exc
                if first_unmapped_err is None:
                    first_unmapped_err = exc
                db_errors[db] = "当前账号未绑定该账套 ERP 操作员"
                continue

            # Pure read-only query: `erp.ps1 query` enforces Assert-ReadOnly directly without
            # loading a named operator write session, so protected admin operators (e.g. `mll`)
            # can inspect pending POs while `erp_po_confirm` writes remain fail-closed.
            try:
                perms = _query_caller_permissions(None, db, bh, query_fn=q_fn)
                headers = _query_po_headers(
                    None,
                    db,
                    statuses=statuses,
                    po_nos=(po_no,) if po_no else None,
                    since=since,
                    until=until,
                    by_man=by_man,
                    supplier=supplier,
                    include_empty=include_empty,
                    query_fn=q_fn,
                )
                lines_by_no = (
                    _query_po_lines(None, db, tuple(h.po_no for h in headers), query_fn=q_fn)
                    if include_lines and headers
                    else {}
                )
            except AdapterError as exc:
                sanitized = _sanitize_error(exc, f"查询 ERP 账套 {db} 失败，请稍后重试或联系管理员。")
                if db_opt is not None or exc.code in (
                    "ERP_PARSE_ERROR",
                    "ERP_QUERY_INCOMPLETE",
                    "ERP_SCRIPT_MISSING",
                ):
                    raise sanitized from exc
                if first_query_err is None:
                    first_query_err = sanitized
                db_errors[db] = sanitized.message
                continue

            perms_by_db[db] = {
                "buyer_confirm": "010707" in perms,
                "audit_confirm": "010708" in perms,
            }
            db_amount = Decimal("0.00")
            db_lines = 0
            for hdr in headers:
                db_amount += Decimal(hdr.total_amount_str)
                db_lines += hdr.line_count
                all_orders.append(_header_to_dict(hdr, db=db, lines=lines_by_no.get(hdr.po_no) if include_lines else None))
            total_amount += db_amount
            total_lines += db_lines
            by_db_summary[db] = {
                "po_count": len(headers),
                "line_count": db_lines,
                "total_amount": f"{db_amount:.2f}",
            }
            succeeded += 1

        if succeeded == 0:
            if first_query_err is not None:
                raise _sanitize_error(first_query_err, "所有目标账套查询失败，未能获取采购订单清单。")
            if first_unmapped_err is not None:
                raise _sanitize_error(first_unmapped_err, "当前账号尚未绑定 ERP 操作员，无法查询采购订单。")
            raise AdapterError("ERP_QUERY_ERROR", "所有目标账套查询失败，未能获取采购订单清单。")
    except AdapterError as exc:
        raise _sanitize_error(exc, f"查询采购订单清单失败（{exc.code}）。") from exc

    result: dict[str, Any] = {
        "ok": True,
        "stage": stage,
        "databases_queried": list(target_dbs),
        "caller_permissions": perms_by_db,
        "summary": {
            "total_po_count": len(all_orders),
            "total_line_count": total_lines,
            "total_amount": f"{total_amount:.2f}",
            "by_db": by_db_summary,
        },
        "orders": all_orders,
    }
    if db_errors:
        result["db_errors"] = db_errors
    return result


def handle_po_confirm(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    ensure_session_fn: Callable[[str, str], Path] | None = None,
    query_fn: Callable[..., str] | None = None,
    exec_fn: Callable[..., str] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise AdapterError("INVALID_ARG", "arguments 必须为对象。")
    if not isinstance(caller, dict):
        raise AdapterError("MISSING_CALLER", "缺少网关调用者身份上下文。")

    _reject_unknown_args(args, _CONFIRM_ALLOWED_ARGS)
    db = _require_db(args.get("db"))
    stage_key = _validate_stage(args.get("stage"), allow_all=False)
    stage_spec = STAGE_SPECS[stage_key]
    if "commit" not in args or args.get("commit") is None:
        raise AdapterError("INVALID_ARG", "必须显式传入布尔参数 commit（false=预演，true=正式确认）。")
    commit = validate_bool("commit", args.get("commit"), default=False)
    po_nos = _validate_po_nos(args.get("po_nos"))

    guard = _make_guard()
    token_str = _validate_preview_token_arg(args.get("preview_token"))
    try:
        if commit:
            require_dm_only(caller, message="采购订单正式确认仅允许在私聊中进行，群聊或合成会话不可提交。")
            if token_str:
                guard.preflight_commit_guard(token_str, caller, now_ts=now_ts)
            _validate_commit_note(args.get("note"))
    except AdapterError as exc:
        raise _sanitize_error(exc, f"采购订单确认前置校验失败（{exc.code}）。") from exc

    q_fn = query_fn or erp_query
    e_fn = exec_fn or erp_exec
    sess_base = ensure_session_fn or ensure_session

    def _safe_ensure_session(bh: str, database: str) -> Path:
        try:
            return sess_base(bh, database)
        except AdapterError as exc:
            raise _sanitize_error(exc, f"无法登录 ERP 账套 {database}。") from exc

    spec = TransitionSpec(
        prefix=PREVIEW_PREFIX,
        menu_cdbh=stage_spec.menu_cdbh,
        guard=guard,
        audit_log_path=_audit_log_path(),
        dm_only_commit=True,
        dm_only_message="采购订单正式确认仅允许在私聊中进行，群聊或合成会话不可提交。",
    )

    def _validate(_a: dict[str, Any], database: str, _bh: str) -> ValidatedConfirm:
        return ValidatedConfirm(
            database=database,
            stage_spec=stage_spec,
            po_nos=po_nos,
            sorted_po_nos=tuple(sorted(po_nos)),
        )

    def _fetch_state(session_file: Path, database: str, bh: str, validated: ValidatedConfirm) -> PoConfirmState:
        perms = _query_caller_permissions(session_file, database, bh, query_fn=q_fn)
        if validated.stage_spec.menu_cdbh not in perms:
            raise AdapterError(
                "NO_PERMISSION",
                f"当前操作员在账套 {database} 中没有菜单 {validated.stage_spec.menu_cdbh}"
                f"（{validated.stage_spec.label}）的确认权限。",
                details={"db": database, "menu_cdbh": validated.stage_spec.menu_cdbh, "stage": validated.stage_spec.stage},
            )
        headers = _query_po_headers(session_file, database, po_nos=validated.po_nos, include_empty=True, query_fn=q_fn)
        by_no = {h.po_no: h for h in headers}
        found_nos = tuple(p for p in validated.po_nos if p in by_no)
        lines_by_no = _query_po_lines(session_file, database, found_nos, query_fn=q_fn) if (not commit and found_nos) else {}
        return PoConfirmState(permissions=perms, headers_by_no=by_no, lines_by_no=lines_by_no)

    def _build_digest(
        req_caller: dict[str, Any],
        database: str,
        bh: str,
        validated: ValidatedConfirm,
        state: PoConfirmState,
    ) -> dict[str, Any]:
        snapshot: list[list[Any]] = []
        for po_no in validated.sorted_po_nos:
            hdr = state.headers_by_no.get(po_no)
            if hdr is None:
                snapshot.append([po_no, "<missing>", 0, "0.00", "", "", "", "0"])
            else:
                snapshot.append(
                    [
                        po_no,
                        hdr.status,
                        hdr.line_count,
                        hdr.total_amount_str,
                        hdr.ok_man,
                        hdr.client_no,
                        hdr.delivery_date,
                        hdr.total_qty_str,
                    ]
                )
        return {
            "principal": str(req_caller.get("principal") or ""),
            "contact_id": str(req_caller.get("contact_id") or ""),
            "bh": bh,
            "db": database,
            "stage": validated.stage_spec.stage,
            "po_nos": list(validated.sorted_po_nos),
            "snapshot": snapshot,
        }

    def _exec(
        session_file: Path,
        database: str,
        _bh: str,
        validated: ValidatedConfirm,
        state: PoConfirmState,
        *,
        commit: bool,
        note: str,
    ) -> list[PoConfirmRow]:
        _assert_preflight_eligible(validated, state)
        expected_line_count = sum(state.headers_by_no[p].line_count for p in validated.po_nos)
        expected_total_amount = sum(
            (Decimal(state.headers_by_no[p].total_amount_str) for p in validated.po_nos),
            Decimal("0.00"),
        )
        expected_total_qty = sum(
            (Decimal(state.headers_by_no[p].total_qty_str) for p in validated.po_nos),
            Decimal("0"),
        )
        payload = {
            "stage": validated.stage_spec.stage,
            "po_nos": list(validated.po_nos),
            "expected_line_count": expected_line_count,
            "expected_total_amount": f"{expected_total_amount:.2f}",
            "expected_total_qty": f"{expected_total_qty:.4f}",
            "note": note,
        }
        try:
            plan = build_po_confirm_plan(payload, commit=commit, note=note)
            stdout = erp_exec_tx_plan(
                plan,
                database=database,
                session_file=session_file,
                commit=commit,
                note=note,
                exec_fn=e_fn,
            )
        except ValueError as exc:
            raise AdapterError("INVALID_INPUT", str(exc)) from exc
        except AdapterError as exc:
            if exc.code == "ERP_PERMISSION_DENIED":
                raise AdapterError(
                    "NO_PERMISSION",
                    f"当前操作员在账套 {database} 中没有菜单 {validated.stage_spec.menu_cdbh} 的确认权限。",
                ) from exc
            raise _sanitize_error(exc, f"ERP 采购订单确认调用失败（账套 {database}）。") from exc
        return _parse_and_verify_confirm_output(
            stdout, validated=validated, state=state, commit=commit
        )

    def _audit_record(
        *,
        caller: dict[str, Any],
        database: str,
        bh: str,
        validated: ValidatedConfirm,
        state: PoConfirmState,
        exec_result: list[PoConfirmRow],
        note: str,
    ) -> dict[str, Any]:
        total_amt = sum((Decimal(state.headers_by_no[r.po_no].total_amount_str) for r in exec_result), Decimal("0.00"))
        now = int(now_ts if now_ts is not None else time.time())
        return {
            "ts": now,
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "action": "erp_po_confirm",
            "database": database,
            "stage": validated.stage_spec.stage,
            "menu_cdbh": validated.stage_spec.menu_cdbh,
            "from_status": validated.stage_spec.from_status,
            "to_status": validated.stage_spec.to_status,
            "operator_bh": bh,
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
            "chat_type": str(caller.get("chat_type") or ""),
            "run_id": str(caller.get("run_id") or ""),
            "preview_token_fp": guard.token_fingerprint(token_str),
            "note": note,
            "po_count": len(exec_result),
            "po_nos": [r.po_no for r in exec_result],
            "total_amount": f"{total_amt:.2f}",
            "results": [
                {
                    "po_no": r.po_no,
                    "from_status": state.headers_by_no[r.po_no].status,
                    "to_status": r.status,
                    "ok_man": r.ok_man,
                    "line_count": r.detail_total,
                    "total_amount": state.headers_by_no[r.po_no].total_amount_str,
                }
                for r in exec_result
            ],
        }

    def _format_result(
        *,
        database: str,
        bh: str,
        validated: ValidatedConfirm,
        state: PoConfirmState,
        exec_result: list[PoConfirmRow],
        commit: bool,
        preview_token: str | None,
        note: str,
        audit_warning: str | None,
    ) -> dict[str, Any]:
        total_amt = sum((Decimal(state.headers_by_no[r.po_no].total_amount_str) for r in exec_result), Decimal("0.00"))
        total_lines = sum(r.detail_total for r in exec_result)
        orders_out: list[dict[str, Any]] = []
        for row in exec_result:
            hdr = state.headers_by_no[row.po_no]
            entry = _header_to_dict(hdr, db=database, lines=state.lines_by_no.get(row.po_no) if not commit else None)
            entry["from_status"] = hdr.status
            entry["to_status"] = row.status
            entry["verified_ok_man"] = row.ok_man
            entry["detail_matched"] = row.detail_matched
            orders_out.append(entry)

        res: dict[str, Any] = {
            "ok": True,
            "mode": "committed" if commit else "dry_run",
            "db": database,
            "stage": validated.stage_spec.stage,
            "stage_label": validated.stage_spec.label,
            "menu_cdbh": validated.stage_spec.menu_cdbh,
            "from_status": validated.stage_spec.from_status,
            "to_status": validated.stage_spec.to_status,
            "operator_bh": bh,
            "summary": {
                "po_count": len(exec_result),
                "line_count": total_lines,
                "total_amount": f"{total_amt:.2f}",
            },
            "orders": orders_out,
        }
        if not commit:
            res["preview_token"] = preview_token
            res["preview_ttl_sec"] = PREVIEW_TTL_SEC
            res["status_hint"] = (
                f"预演通过（未落库）：共 {len(exec_result)} 张采购订单，合计金额 {total_amt:.2f}，"
                f"拟由「{validated.stage_spec.from_status}」流转至「{validated.stage_spec.to_status}」。"
                "请向用户展示完整明细并等待下一轮明确确认后再调用 commit=true。"
            )
        else:
            res["note"] = note
            res["status_hint"] = (
                f"已正式完成{validated.stage_spec.label}：共 {len(exec_result)} 张采购订单（合计金额 {total_amt:.2f}）"
                f"已流转至「{validated.stage_spec.to_status}」。"
            )
            if audit_warning:
                res["audit_warning"] = "审计日志本地追加失败，但 ERP 确认已正式生效。"
        return res

    adapted_args = {**args, "database": db}
    try:
        return run_two_phase_transition(
            spec,
            args=adapted_args,
            caller=caller,
            validate_fn=_validate,
            fetch_state_fn=_fetch_state,
            build_digest_payload_fn=_build_digest,
            exec_fn=_exec,
            format_result_fn=_format_result,
            ensure_session_fn=_safe_ensure_session,
            audit_record_fn=_audit_record,
            now_ts=now_ts,
        )
    except AdapterError as exc:
        raise _sanitize_error(exc, f"采购订单确认处理失败（{exc.code}）。") from exc


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "erp_po_confirm_list",
                "action": "erp_po_confirm_list",
                "lock": "erp_read",
                "description": (
                    "只读查询 ERP 待确认采购订单清单（支持单账套或一次查全部 4 个账套：newnuvo/nuvo/maixu/hangka），"
                    "汇总各单明细行含税金额，并返回当前调用者在各账套的 010707（采购员确认）与 010708（采购审核确认）实时权限。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "db": {
                            "type": "string",
                            "enum": list(ALLOWED_DATABASES),
                            "description": "可选账套名；省略时查询全部 4 个账套。",
                        },
                        "stage": {
                            "type": "string",
                            "enum": ["buyer_confirm", "audit_confirm", "all"],
                            "default": "buyer_confirm",
                            "description": "待办阶段：buyer_confirm（新单，默认）、audit_confirm（采购员确认）、all（两阶段全部）。",
                        },
                        "po_no": {"type": "string", "description": "可选，按采购单号精确筛选（最长 10 位）。"},
                        "since": {"type": "string", "description": "可选，起始采购日期 YYYY-MM-DD。"},
                        "until": {"type": "string", "description": "可选，截止采购日期 YYYY-MM-DD。"},
                        "by_man": {"type": "string", "description": "可选，按采购员或制单人关键词筛选。"},
                        "supplier": {"type": "string", "description": "可选，按供应商编号或名称关键词筛选。"},
                        "include_lines": {"type": "boolean", "default": False, "description": "是否返回物料明细行。"},
                        "include_empty": {
                            "type": "boolean",
                            "default": False,
                            "description": "是否包含 0 明细行的空壳单据（默认 false 排除）。",
                        },
                    },
                },
            },
            {
                "name": "erp_po_confirm",
                "action": "erp_po_confirm",
                "lock": "erp_po_confirm",
                "dry_run_when": {"commit": False},
                "description": (
                    "ERP 采购订单两阶段批量确认（双阶段安全闸门）："
                    "buyer_confirm（010707，默认）将「新单」流转至「采购员确认」（仅更新主表状态，交由审核复核）；"
                    "audit_confirm（010708）将「采购员确认」流转至「已确认」（同步更新审核人/审核日期及全部明细行状态）。"
                    "必须先以 commit=false 预演并展示结果，待用户下一轮明确回复后再带 preview_token 与 note 执行 commit=true。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["db", "po_nos", "commit"],
                    "properties": {
                        "db": {
                            "type": "string",
                            "enum": list(ALLOWED_DATABASES),
                            "description": "目标账套（必填，不可跨账套混批）。",
                        },
                        "po_nos": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": MAX_BATCH_SIZE,
                            "description": "待确认采购单号数组（1~50 个不重复单号）。",
                        },
                        "stage": {
                            "type": "string",
                            "enum": ["buyer_confirm", "audit_confirm"],
                            "default": "buyer_confirm",
                            "description": "确认阶段：buyer_confirm（010707，默认）或 audit_confirm（010708）。",
                        },
                        "commit": {
                            "type": "boolean",
                            "description": "false=干跑预演并回滚，返回 preview_token；true=正式提交（仅私聊、需新回合）。",
                        },
                        "preview_token": {
                            "type": "string",
                            "description": "commit=true 时必填，由上一轮 commit=false 返回的 ppoc.* 一次性令牌（300 秒有效）。",
                        },
                        "note": {
                            "type": "string",
                            "description": "commit=true 时必填，单行确认审批说明（4 个字以上，最多 200 GBK 字节）。",
                        },
                    },
                },
            },
        ]
    }


def _resolve_action(req: dict[str, Any]) -> str:
    raw = str(req.get("action") or req.get("tool") or "").strip()
    if raw.startswith("mcp__"):
        parts = raw.split("__", 2)
        if len(parts) == 3:
            raw = parts[2]
    return raw


def handle_request(
    req: dict[str, Any],
    *,
    ensure_session_fn: Callable[[str, str], Path] | None = None,
    query_fn: Callable[..., str] | None = None,
    exec_fn: Callable[..., str] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    action = _resolve_action(req)
    raw_args = {} if req.get("arguments") is None else req.get("arguments")
    raw_caller = req.get("caller")
    if not isinstance(raw_args, dict):
        raise AdapterError("INVALID_ARG", "arguments 必须为对象。")
    if not isinstance(raw_caller, dict):
        raise AdapterError("MISSING_CALLER", "缺少网关调用者身份上下文。")
    if action in ("erp_po_confirm_list", "list"):
        return handle_po_confirm_list(
            raw_args,
            raw_caller,
            ensure_session_fn=ensure_session_fn,
            query_fn=query_fn,
        )
    if action in ("erp_po_confirm", "confirm"):
        return handle_po_confirm(
            raw_args,
            raw_caller,
            ensure_session_fn=ensure_session_fn,
            query_fn=query_fn,
            exec_fn=exec_fn,
            now_ts=now_ts,
        )
    raise AdapterError("UNKNOWN_ACTION", f"不支持的操作：{action!r}")


def main(argv: list[str] | None = None) -> int:
    return run_exec_cli(describe_tools, handle_request, argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
