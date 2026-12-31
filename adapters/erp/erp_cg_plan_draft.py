#!/usr/bin/env python3
"""Controlled-write adapter for SKSoft ERP 010611/010701 (采购计划录入, cg_plan_account).

Exposes one tool under the unified ``erp`` gateway service:
  ``erp_cg_plan_draft`` (``lock="erp_cg_plan_draft"``, ``dry_run_when={"commit": False}``):
    - Enforces an explicit database allowlist via ``NUVO_ERP_CG_PLAN_ALLOWED_DBS``
      (default ``("hangka",)`` — fail-closed; supports enabling ``newnuvo`` via env,
      rejects ``nuvo``/``maixu`` unless explicitly allowlisted).
    - Draft-only: writes ``cg_plan_account`` rows with ``state='新计划'``, leaving
      ``shr``/``shrq``/``jsr``/``jsrq``/``stock_no``/``record`` NULL for desktop
      approval under menu ``010702`` (姚虎).
    - Auto-fills missing supplier (``jc_itemdata.supply_no``), buyer
      (``jc_itemdata.plan_man``), tax-included unit price (latest row in
      ``cg_supply_item_info``), and expected delivery date (``pur_lead`` or +7d).
    - Groups rows into sequential ``YYYYMMDDNN`` plan numbers per buyer by default
      (``group_by_buyer=True``), matching historical ``hangka`` convention.
    - Strict two-phase commit: ``commit=false`` performs live permission/master checks
      plus real SQL rollback try-insert and mints a single-use ``pcgp.*`` preview_token;
      ``commit=true`` requires DM-only, valid token, unchanged payload/prices/buyers,
      and descriptive ``note`` (>= 4 chars) in a subsequent turn.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import (  # noqa: E402
    AdapterError,
    TwoPhaseGuard,
    append_audit_jsonl,
    is_sqlite_store_path,
    require_dm_only,
    resolve_preview_store_path,
    run_exec_cli,
)
from adapters.erp._erp_cli import (  # noqa: E402
    ALLOWED_DATABASES,
    check_cp936_bytes,
    check_safe_text,
    ensure_session,
    erp_exec,
    erp_exec_tx_plan,
    erp_query,
    erp_root,
    parse_sentinel_rows,
    resolve_erp_bh,
    sql_ascii_expr,
    validate_bool,
    validate_note,
)
from services.sksoft_erp.erp_sql import build_cg_plan_new_plan  # noqa: E402

PREVIEW_PREFIX = "pcgp"
DEFAULT_ALLOWED_DBS: tuple[str, ...] = ("hangka",)
DEFAULT_DATABASE = "hangka"
MAX_ITEMS_PER_CALL = 50
MAX_BYTES_ITEM_NO = 40
MAX_BYTES_CLIENT_NO = 20
MAX_BYTES_CGY = 10
MAX_BYTES_REMARK = 100
DEFAULT_LEAD_DAYS = 7

_DRAFT_STATE = "新计划"
_ITEM_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,39}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_TOP_ALLOWED_KEYS = frozenset(
    {
        "database",
        "items",
        "yqdhrq",
        "xqstardate",
        "xqenddate",
        "remark",
        "group_by_buyer",
        "commit",
        "preview_token",
        "note",
    }
)
_ITEM_ALLOWED_KEYS = frozenset(
    {
        "item_no",
        "jhsl",
        "client_no",
        "cgy",
        "price_tax",
        "yqdhrq",
        "xqsl",
        "jhrkcsl",
        "ztsl",
        "qlsl",
        "remark",
    }
)

_INTERNAL_LEAK_RE = re.compile(
    r"(erp\.ps1|erp-bridge\.ps1|powershell|select\s+|update\s+|insert\s+|delete\s+|"
    r"cg_plan_account|cg_supply_item_info|cg_supply_info|jc_itemdata|xt_yhqx|xt_rz|"
    r"NUVO_|cg-plan-new|tx-plan|-PlanFile|SessionFile|-CgPlanJsonB64|\.json\b|\.jsonl\b|"
    r"[a-zA-Z]:[/\\][^\s]+|/tmp/[^\s]+|/Users/[^\s]+|\\\\[a-zA-Z0-9._-]+\\)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RawPlanLine:
    item_no: str
    jhsl: Decimal
    client_no: str | None
    cgy: str | None
    price_tax: Decimal | None
    yqdhrq: str | None
    xqsl: Decimal
    jhrkcsl: Decimal
    ztsl: Decimal
    qlsl: Decimal
    remark: str | None


@dataclass(frozen=True)
class ItemMaster:
    item_no: str
    item_name: str
    xhgg: str
    unit: str
    item_source: str
    supply_no: str
    plan_man: str
    pur_lead: int


@dataclass(frozen=True)
class ResolvedPlanLine:
    item_no: str
    item_name: str
    xhgg: str
    unit: str
    jhsl: Decimal
    client_no: str
    client_name: str
    client_source: str
    cgy: str
    cgy_source: str
    price_tax: Decimal
    price_source: str
    yqdhrq: str
    yqdhrq_source: str
    xqsl: Decimal
    jhrkcsl: Decimal
    ztsl: Decimal
    qlsl: Decimal
    remark: str
    group_key: str


@dataclass(frozen=True)
class VerifiedCgPlanRow:
    row_id: str
    plan_no: str
    item_no: str
    client_no: str
    cgy: str
    jhsl: str
    price_tax: str
    yqdhrq: str
    state: str
    jhy: str


@dataclass(frozen=True)
class _ValidatedArgs:
    database: str
    group_by_buyer: bool
    xqstardate: str
    xqenddate: str
    default_yqdhrq: str | None
    default_remark: str
    lines: list[RawPlanLine]
    today: date


def _state_path(env_key: str, filename: str) -> Path:
    raw = str(os.environ.get(env_key) or "").strip()
    if raw:
        return Path(raw)
    return erp_root() / "state" / filename


def _build_guard() -> TwoPhaseGuard:
    used_path = resolve_preview_store_path("NUVO_ERP_CG_PLAN_USED_STORE")
    minted_raw = str(os.environ.get("NUVO_ERP_CG_PLAN_MINTED_STORE") or "").strip()
    minted_path = (
        Path(minted_raw)
        if minted_raw
        else (used_path if is_sqlite_store_path(used_path) else used_path.with_name(f"{used_path.stem}.minted.json"))
    )
    return TwoPhaseGuard(
        prefix=PREVIEW_PREFIX,
        used_store_path=used_path,
        minted_store_path=minted_path,
        known_prefixes=(PREVIEW_PREFIX, "pplan", "pmrp", "ppoc", "p2001", "pstock"),
    )


def _audit_log_path() -> Path:
    return _state_path("NUVO_ERP_CG_PLAN_AUDIT_LOG", "cg-plan-audit.jsonl")


def allowed_databases() -> tuple[str, ...]:
    """Return configured database allowlist (default ``('hangka',)``, fail-closed)."""
    raw = os.environ.get("NUVO_ERP_CG_PLAN_ALLOWED_DBS")
    if raw is None:
        return DEFAULT_ALLOWED_DBS
    parsed = [part.strip().lower() for part in raw.split(",") if part.strip()]
    return tuple(db for db in dict.fromkeys(parsed) if db in ALLOWED_DATABASES)


def _resolve_allowed_db(raw: Any) -> str:
    allowed = allowed_databases()
    if not allowed:
        raise AdapterError("DATABASE_NOT_ALLOWED", "采购计划草稿录入未开放任何可用账套，请联系管理员配置。")
    if raw is None:
        raise AdapterError(
            "INVALID_DATABASE",
            "必须明确指定目标 ERP 账套 database（如 hangka 或 newnuvo）。",
        )
    if not isinstance(raw, str):
        raise AdapterError("INVALID_DATABASE", "database 必须是字符串。")
    db = raw.strip().lower()
    if not db:
        raise AdapterError(
            "INVALID_DATABASE",
            "必须明确指定目标 ERP 账套 database（如 hangka 或 newnuvo）。",
        )
    if db not in allowed:
        raise AdapterError(
            "DATABASE_NOT_ALLOWED",
            f"当前阶段采购计划草稿录入仅开放账套 {', '.join(allowed)}，暂不支持 {db!r}。",
            details={"requested": db, "allowed": list(allowed)},
        )
    return db


def _sanitize_error(exc: AdapterError, fallback: str) -> AdapterError:
    msg = exc.message or fallback
    if _INTERNAL_LEAK_RE.search(msg):
        return AdapterError(exc.code, fallback)
    return exc


def _validate_date_opt(name: str, raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{name} 必须是 YYYY-MM-DD 格式字符串。")
    s = raw.strip()
    if not s:
        return None
    if not _DATE_RE.fullmatch(s):
        raise AdapterError("INVALID_ARG", f"{name} 必须是 YYYY-MM-DD 格式（收到 {raw!r}）。")
    try:
        parsed = date.fromisoformat(s)
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", f"{name} 不是有效日期：{raw!r}。") from exc
    if not (1990 <= parsed.year <= 2099):
        raise AdapterError("INVALID_ARG", f"{name} 年份超出有效范围（1990..2099）。")
    return parsed.isoformat()


def _parse_dec(
    name: str,
    raw: Any,
    *,
    allow_zero: bool = True,
    allow_negative: bool = False,
    scale: str = "0.01",
    max_abs: Decimal = Decimal("999999999"),
) -> Decimal:
    if isinstance(raw, bool) or raw is None or isinstance(raw, (dict, list)):
        raise AdapterError("INVALID_ARG", f"{name} 必须是数字。")
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise AdapterError("INVALID_ARG", f"{name} 不是有效数字：{raw!r}。") from exc
    if not val.is_finite():
        raise AdapterError("INVALID_ARG", f"{name} 必须是有限数字。")
    if not allow_negative:
        if allow_zero and val < 0:
            raise AdapterError("INVALID_ARG", f"{name} 不能为负数：{val}。")
        if not allow_zero and val <= 0:
            raise AdapterError("INVALID_ARG", f"{name} 必须大于 0：{val}。")
    if abs(val) > max_abs:
        raise AdapterError("INVALID_ARG", f"{name} 超出允许上限 {max_abs}。")
    q = val.quantize(Decimal(scale), rounding=ROUND_HALF_UP)
    if val != q:
        raise AdapterError("INVALID_ARG", f"{name} 小数位超出允许精度（{scale}）：{val}，拒绝静默舍入。")
    return q


def _opt_str(name: str, raw: Any, *, max_bytes: int) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{name} 必须是字符串。")
    s = raw.strip()
    if not s:
        return None
    check_safe_text(name, s)
    return check_cp936_bytes(name, s, max_bytes)


def _fmt_dec(val: Decimal) -> str:
    s = format(val, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _validate_args(args: dict[str, Any], *, today: date | None = None) -> _ValidatedArgs:
    if not isinstance(args, dict):
        raise AdapterError("INVALID_ARG", "请求参数必须是对象。")
    extra_top = set(args.keys()) - _TOP_ALLOWED_KEYS
    if extra_top:
        raise AdapterError("INVALID_ARG", f"包含不支持的参数：{', '.join(sorted(extra_top))}。")

    db = _resolve_allowed_db(args.get("database"))
    group_by_buyer = validate_bool("group_by_buyer", args.get("group_by_buyer"), default=True)
    default_yqdhrq = _validate_date_opt("yqdhrq", args.get("yqdhrq"))
    xqstardate = _validate_date_opt("xqstardate", args.get("xqstardate")) or ""
    xqenddate = _validate_date_opt("xqenddate", args.get("xqenddate")) or ""
    if xqstardate and xqenddate and xqstardate > xqenddate:
        raise AdapterError("INVALID_ARG", "需求开始日期不能晚于需求结束日期。")
    default_remark = _opt_str("remark", args.get("remark"), max_bytes=MAX_BYTES_REMARK) or ""

    raw_items = args.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise AdapterError("INVALID_ARG", "items 必须是非空明细列表（1..50 行）。")
    if len(raw_items) > MAX_ITEMS_PER_CALL:
        raise AdapterError("INVALID_ARG", f"单批最多 {MAX_ITEMS_PER_CALL} 行（收到 {len(raw_items)} 行）。")

    lines: list[RawPlanLine] = []
    seen_items: set[str] = set()
    for idx, entry in enumerate(raw_items, 1):
        if not isinstance(entry, dict):
            raise AdapterError("INVALID_ARG", f"items[{idx}] 必须是对象。")
        extra = set(entry.keys()) - _ITEM_ALLOWED_KEYS
        if extra:
            raise AdapterError("INVALID_ARG", f"items[{idx}] 包含不支持的字段：{', '.join(sorted(extra))}。")
        raw_ino = entry.get("item_no")
        if not isinstance(raw_ino, str):
            raise AdapterError("INVALID_ARG", f"items[{idx}].item_no 必填且必须是字符串。")
        item_no = raw_ino.strip().upper()
        if not item_no or not _ITEM_NO_RE.match(item_no):
            raise AdapterError("INVALID_ARG", f"items[{idx}].item_no 格式非法：{raw_ino!r}。")
        check_cp936_bytes(f"items[{idx}].item_no", item_no, MAX_BYTES_ITEM_NO)
        if item_no in seen_items:
            raise AdapterError("INVALID_ARG", f"同一批明细内存在重复物料编号：{item_no}。")
        seen_items.add(item_no)

        jhsl = _parse_dec(f"items[{idx}].jhsl", entry.get("jhsl"), allow_zero=False, scale="0.01")
        client_no = _opt_str(f"items[{idx}].client_no", entry.get("client_no"), max_bytes=MAX_BYTES_CLIENT_NO)
        cgy = _opt_str(f"items[{idx}].cgy", entry.get("cgy"), max_bytes=MAX_BYTES_CGY)
        raw_price = entry.get("price_tax")
        price_tax = (
            None
            if raw_price is None or (isinstance(raw_price, str) and not raw_price.strip())
            else _parse_dec(f"items[{idx}].price_tax", raw_price, allow_zero=True, scale="0.0001")
        )
        yqdhrq = _validate_date_opt(f"items[{idx}].yqdhrq", entry.get("yqdhrq"))
        xqsl = (
            Decimal("0")
            if entry.get("xqsl") is None
            else _parse_dec(f"items[{idx}].xqsl", entry.get("xqsl"), allow_zero=True, scale="0.01")
        )
        jhrkcsl = (
            Decimal("0")
            if entry.get("jhrkcsl") is None
            else _parse_dec(f"items[{idx}].jhrkcsl", entry.get("jhrkcsl"), allow_zero=True, scale="0.01")
        )
        ztsl = (
            Decimal("0")
            if entry.get("ztsl") is None
            else _parse_dec(f"items[{idx}].ztsl", entry.get("ztsl"), allow_zero=True, scale="0.01")
        )
        qlsl = (
            Decimal("0")
            if entry.get("qlsl") is None
            else _parse_dec(
                f"items[{idx}].qlsl",
                entry.get("qlsl"),
                allow_zero=True,
                allow_negative=True,
                scale="0.01",
            )
        )
        remark = _opt_str(f"items[{idx}].remark", entry.get("remark"), max_bytes=MAX_BYTES_REMARK)
        lines.append(
            RawPlanLine(
                item_no=item_no,
                jhsl=jhsl,
                client_no=client_no,
                cgy=cgy,
                price_tax=price_tax,
                yqdhrq=yqdhrq,
                xqsl=xqsl,
                jhrkcsl=jhrkcsl,
                ztsl=ztsl,
                qlsl=qlsl,
                remark=remark,
            )
        )

    return _ValidatedArgs(
        database=db,
        group_by_buyer=group_by_buyer,
        xqstardate=xqstardate,
        xqenddate=xqenddate,
        default_yqdhrq=default_yqdhrq,
        default_remark=default_remark,
        lines=lines,
        today=today or date.today(),
    )


def _check_menu_permission(
    session_file: Path,
    database: str,
    bh: str,
    query_fn: Callable[[Path | None, str, str], str],
) -> list[str]:
    sql = (
        "SELECT 'NUVO_CGPLAN_PERM~' + RTRIM(cdbh) + '~END' FROM xt_yhqx "
        f"WHERE LTRIM(RTRIM(bh))={sql_ascii_expr(bh)} "
        "AND cdbh IN ('010701','010611') AND qx=1 AND ks=1 "
        "UNION ALL SELECT 'NUVO_CGPLAN_PERM_DONE'"
    )
    rows = parse_sentinel_rows(
        query_fn(session_file, database, sql),
        row_prefix="NUVO_CGPLAN_PERM",
        done_marker="NUVO_CGPLAN_PERM_DONE",
        expected_cols=1,
    )
    menus = sorted({r[0] for r in rows if r[0] in {"010701", "010611"}})
    if not menus:
        raise AdapterError(
            "ERP_PERMISSION_DENIED",
            f"当前操作员在 {database} 账套缺少采购计划录入权限（菜单 010701 或 010611）。",
        )
    return menus


def _fetch_item_masters(
    session_file: Path,
    database: str,
    item_nos: list[str],
    query_fn: Callable[[Path | None, str, str], str],
) -> dict[str, ItemMaster]:
    in_list = ", ".join(sql_ascii_expr(ino) for ino in item_nos)
    sql = (
        "SELECT 'NUVO_CGPLAN_ITEM~' + UPPER(LTRIM(RTRIM(item_no))) + '~' "
        "+ LEFT(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(item_name,''))),'~',' '),CHAR(13),' '),CHAR(10),' '), 25) + '~' "
        "+ LEFT(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(xhgg,''))),'~',' '),CHAR(13),' '),CHAR(10),' '), 25) + '~' "
        "+ LEFT(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(unit,''))),'~',' '),CHAR(13),' '),CHAR(10),' '), 8) + '~' "
        "+ LEFT(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(item_source,''))),'~',' '),CHAR(13),' '),CHAR(10),' '), 8) + '~' "
        "+ REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(supply_no,''))),'~',' '),CHAR(13),' '),CHAR(10),' ') + '~' "
        "+ REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(plan_man,''))),'~',' '),CHAR(13),' '),CHAR(10),' ') + '~' "
        "+ CAST(ISNULL(pur_lead,0) AS varchar(20)) + '~END' "
        f"FROM jc_itemdata WHERE item_no IN ({in_list}) "
        "UNION ALL SELECT 'NUVO_CGPLAN_ITEM_DONE'"
    )
    rows = parse_sentinel_rows(
        query_fn(session_file, database, sql),
        row_prefix="NUVO_CGPLAN_ITEM",
        done_marker="NUVO_CGPLAN_ITEM_DONE",
        expected_cols=8,
    )
    result: dict[str, ItemMaster] = {}
    for cols in rows:
        lead = 0
        try:
            parsed_lead = int(Decimal(cols[7] or "0"))
            lead = parsed_lead if 0 < parsed_lead <= 3650 else 0
        except (InvalidOperation, ValueError):
            lead = 0
        result[cols[0].upper()] = ItemMaster(
            item_no=cols[0].upper(),
            item_name=cols[1],
            xhgg=cols[2],
            unit=cols[3],
            item_source=cols[4],
            supply_no=cols[5],
            plan_man=cols[6],
            pur_lead=lead,
        )
    missing = [ino for ino in item_nos if ino.upper() not in result]
    if missing:
        raise AdapterError(
            "ITEM_NOT_FOUND",
            f"以下物料编号在 {database} 账套物料主数据中不存在：{', '.join(missing)}。",
            details={"missing_items": missing},
        )
    return result


def _fetch_supplier_names(
    session_file: Path,
    database: str,
    client_nos: list[str],
    query_fn: Callable[[Path | None, str, str], str],
) -> dict[str, str]:
    if not client_nos:
        return {}
    in_list = ", ".join(sql_ascii_expr(c) for c in sorted(set(client_nos)))
    sql = (
        "SELECT 'NUVO_CGPLAN_SUP~' + UPPER(LTRIM(RTRIM(client_no))) + '~' "
        "+ LEFT(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(client_name,''))),'~',' '),CHAR(13),' '),CHAR(10),' '), 60) + '~END' "
        f"FROM cg_supply_info WHERE client_no IN ({in_list}) "
        "UNION ALL SELECT 'NUVO_CGPLAN_SUP_DONE'"
    )
    rows = parse_sentinel_rows(
        query_fn(session_file, database, sql),
        row_prefix="NUVO_CGPLAN_SUP",
        done_marker="NUVO_CGPLAN_SUP_DONE",
        expected_cols=2,
    )
    sup_map = {cols[0].upper(): cols[1] for cols in rows}
    missing = [c for c in sorted(set(client_nos)) if c.upper() not in sup_map]
    if missing:
        raise AdapterError(
            "SUPPLIER_NOT_FOUND",
            f"以下供应商编号在 {database} 账套供应商档案中不存在：{', '.join(missing)}。",
            details={"missing_suppliers": missing},
        )
    return sup_map


def _fetch_supplier_prices(
    session_file: Path,
    database: str,
    pairs: list[tuple[str, str]],
    query_fn: Callable[[Path | None, str, str], str],
) -> dict[tuple[str, str], Decimal]:
    if not pairs:
        return {}
    preds = " OR ".join(
        f"(item_no={sql_ascii_expr(ino)} AND client_no={sql_ascii_expr(cno)})"
        for ino, cno in sorted(set(pairs))
    )
    sql = (
        "SELECT 'NUVO_CGPLAN_PRICE~' + UPPER(LTRIM(RTRIM(item_no))) + '~' + UPPER(LTRIM(RTRIM(client_no))) + '~' "
        "+ CAST(CAST(ISNULL(price,0) AS decimal(18,4)) AS varchar(40)) + '~' "
        "+ ISNULL(CONVERT(varchar(19), last_updatedate, 120), '') + '~END' "
        f"FROM cg_supply_item_info WHERE {preds} "
        "UNION ALL SELECT 'NUVO_CGPLAN_PRICE_DONE'"
    )
    rows = parse_sentinel_rows(
        query_fn(session_file, database, sql),
        row_prefix="NUVO_CGPLAN_PRICE",
        done_marker="NUVO_CGPLAN_PRICE_DONE",
        expected_cols=4,
    )
    best: dict[tuple[str, str], tuple[str, Decimal]] = {}
    for ino, cno, price_s, upd in rows:
        key = (ino.upper(), cno.upper())
        try:
            pval = Decimal(price_s or "0").quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, ValueError):
            continue
        if pval < 0:
            continue
        prev = best.get(key)
        if prev is None or upd > prev[0] or (upd == prev[0] and pval < prev[1]):
            best[key] = (upd, pval)
    return {k: v[1] for k, v in best.items()}


def _fetch_existing_plans(
    session_file: Path,
    database: str,
    item_nos: list[str],
    query_fn: Callable[[Path | None, str, str], str],
) -> list[dict[str, str]]:
    in_list = ", ".join(sql_ascii_expr(ino) for ino in item_nos)
    sql = (
        "SELECT TOP 500 'NUVO_CGPLAN_EXIST~' + LTRIM(RTRIM(ISNULL(plan_no,''))) + '~' "
        "+ UPPER(LTRIM(RTRIM(ISNULL(item_no,'')))) + '~' "
        "+ CAST(ISNULL(jhsl,0) AS varchar(30)) + '~' "
        "+ ISNULL(CONVERT(varchar(10), bzrq, 120), '') + '~' "
        "+ LEFT(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(state,''))),'~',' '),CHAR(13),' '),CHAR(10),' '), 16) + '~' "
        "+ LEFT(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(cgy,''))),'~',' '),CHAR(13),' '),CHAR(10),' '), 16) + '~END' "
        f"FROM cg_plan_account WHERE item_no IN ({in_list}) "
        f"AND (RTRIM(ISNULL(state,''))={sql_ascii_expr(_DRAFT_STATE)} OR bzrq >= DATEADD(day, -7, GETDATE())) "
        "UNION ALL SELECT 'NUVO_CGPLAN_EXIST_DONE'"
    )
    rows = parse_sentinel_rows(
        query_fn(session_file, database, sql),
        row_prefix="NUVO_CGPLAN_EXIST",
        done_marker="NUVO_CGPLAN_EXIST_DONE",
        expected_cols=6,
    )
    items = [
        {
            "plan_no": c[0],
            "item_no": c[1],
            "jhsl": c[2],
            "bzrq": c[3],
            "state": c[4],
            "cgy": c[5],
        }
        for c in rows
    ]
    items.sort(key=lambda r: (r["bzrq"], r["plan_no"]), reverse=True)
    return items[:200]


def _resolve_lines(
    validated: _ValidatedArgs,
    session_file: Path,
    query_fn: Callable[[Path | None, str, str], str],
) -> tuple[list[ResolvedPlanLine], list[dict[str, str]]]:
    item_nos = [ln.item_no for ln in validated.lines]
    item_map = _fetch_item_masters(session_file, validated.database, item_nos, query_fn)

    prelim_clients: list[str] = []
    price_pairs: list[tuple[str, str]] = []
    for ln in validated.lines:
        im = item_map[ln.item_no]
        cno = ln.client_no if ln.client_no is not None else im.supply_no
        if cno:
            prelim_clients.append(cno)
            if ln.price_tax is None:
                price_pairs.append((ln.item_no, cno))

    sup_names = _fetch_supplier_names(session_file, validated.database, prelim_clients, query_fn)
    price_map = _fetch_supplier_prices(session_file, validated.database, price_pairs, query_fn)
    existing_plans = _fetch_existing_plans(session_file, validated.database, item_nos, query_fn)

    resolved: list[ResolvedPlanLine] = []
    for ln in validated.lines:
        im = item_map[ln.item_no]
        if ln.client_no is not None:
            client_no, client_source = ln.client_no, "explicit"
        elif im.supply_no:
            client_no, client_source = im.supply_no, "item_default"
        else:
            client_no, client_source = "", "empty"
        client_name = sup_names.get(client_no.upper(), "")

        if ln.cgy is not None:
            cgy, cgy_source = ln.cgy, "explicit"
        elif im.plan_man:
            cgy, cgy_source = im.plan_man, "item_default"
        else:
            cgy, cgy_source = "", "empty"
        if cgy:
            check_cp936_bytes("cgy", cgy, MAX_BYTES_CGY)

        price_key = (ln.item_no.upper(), client_no.upper())
        if ln.price_tax is not None:
            price_tax, price_source = ln.price_tax, "explicit"
        elif price_key in price_map:
            price_tax, price_source = price_map[price_key], "supplier_price"
        else:
            price_tax, price_source = Decimal("0.0000"), "default_zero"

        if ln.yqdhrq is not None:
            yqdhrq, yqdhrq_source = ln.yqdhrq, "explicit"
        elif validated.default_yqdhrq is not None:
            yqdhrq, yqdhrq_source = validated.default_yqdhrq, "batch_default"
        elif im.pur_lead > 0:
            yqdhrq = (validated.today + timedelta(days=im.pur_lead)).isoformat()
            yqdhrq_source = "item_pur_lead"
        else:
            yqdhrq = (validated.today + timedelta(days=DEFAULT_LEAD_DAYS)).isoformat()
            yqdhrq_source = f"default_{DEFAULT_LEAD_DAYS}d"

        remark = ln.remark if ln.remark is not None else validated.default_remark
        group_key = cgy if validated.group_by_buyer else "__ALL__"
        resolved.append(
            ResolvedPlanLine(
                item_no=ln.item_no,
                item_name=im.item_name,
                xhgg=im.xhgg,
                unit=im.unit,
                jhsl=ln.jhsl,
                client_no=client_no,
                client_name=client_name,
                client_source=client_source,
                cgy=cgy,
                cgy_source=cgy_source,
                price_tax=price_tax,
                price_source=price_source,
                yqdhrq=yqdhrq,
                yqdhrq_source=yqdhrq_source,
                xqsl=ln.xqsl,
                jhrkcsl=ln.jhrkcsl,
                ztsl=ln.ztsl,
                qlsl=ln.qlsl,
                remark=remark,
                group_key=group_key,
            )
        )
    return resolved, existing_plans


def _build_ps_payload(validated: _ValidatedArgs, resolved: list[ResolvedPlanLine], note: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "group_by_buyer": validated.group_by_buyer,
        "xqstardate": validated.xqstardate,
        "xqenddate": validated.xqenddate,
        "items": [
            {
                "item_no": r.item_no,
                "client_no": r.client_no,
                "cgy": r.cgy,
                "jhsl": _fmt_dec(r.jhsl),
                "price_tax": _fmt_dec(r.price_tax),
                "yqdhrq": r.yqdhrq,
                "xqsl": _fmt_dec(r.xqsl),
                "jhrkcsl": _fmt_dec(r.jhrkcsl),
                "ztsl": _fmt_dec(r.ztsl),
                "qlsl": _fmt_dec(r.qlsl),
                "remark": r.remark,
            }
            for r in resolved
        ],
    }
    if note:
        payload["note"] = note
    return payload


def _build_digest_payload(
    caller: dict[str, Any],
    database: str,
    bh: str,
    validated: _ValidatedArgs,
    resolved: list[ResolvedPlanLine],
) -> dict[str, Any]:
    return {
        "action": "erp_cg_plan_draft",
        "database": database,
        "operator_bh": bh,
        "principal": str(caller.get("principal") or ""),
        "group_by_buyer": validated.group_by_buyer,
        "xqstardate": validated.xqstardate,
        "xqenddate": validated.xqenddate,
        "items": [
            {
                "item_no": r.item_no,
                "client_no": r.client_no,
                "cgy": r.cgy,
                "jhsl": format(r.jhsl, ".2f"),
                "price_tax": format(r.price_tax, ".4f"),
                "yqdhrq": r.yqdhrq,
                "xqsl": format(r.xqsl, ".2f"),
                "jhrkcsl": format(r.jhrkcsl, ".2f"),
                "ztsl": format(r.ztsl, ".2f"),
                "qlsl": format(r.qlsl, ".2f"),
                "remark": r.remark,
            }
            for r in sorted(resolved, key=lambda x: x.item_no)
        ],
    }


def _parse_verified_rows(stdout: str, expected_items: list[str]) -> list[VerifiedCgPlanRow]:
    raw_rows = parse_sentinel_rows(
        stdout,
        row_prefix="NUVO_CGPLAN_ROW",
        expected_cols=10,
    )
    verified = [
        VerifiedCgPlanRow(
            row_id=c[0],
            plan_no=c[1],
            item_no=c[2].upper(),
            client_no=c[3],
            cgy=c[4],
            jhsl=c[5],
            price_tax=c[6],
            yqdhrq=c[7],
            state=c[8],
            jhy=c[9],
        )
        for c in raw_rows
    ]
    if len(verified) != len(expected_items):
        raise AdapterError(
            "ERP_VERIFY_MISMATCH",
            f"采购计划写入核验行数不符（预期 {len(expected_items)}，实际 {len(verified)}）。",
        )
    got_items = sorted(r.item_no for r in verified)
    exp_items = sorted(i.upper() for i in expected_items)
    if got_items != exp_items:
        raise AdapterError("ERP_VERIFY_MISMATCH", "采购计划写入核验物料集合与请求不一致。")
    bad_states = [r.state for r in verified if r.state != _DRAFT_STATE]
    if bad_states:
        raise AdapterError(
            "ERP_VERIFY_MISMATCH",
            f"采购计划状态异常（预期「{_DRAFT_STATE}」，实际 {bad_states}）。",
        )
    return verified


def _exec_cg_plan(
    session_file: Path,
    database: str,
    ps_payload: dict[str, Any],
    expected_items: list[str],
    *,
    commit: bool,
    note: str,
    exec_fn: Callable[[str, list[str]], str],
) -> list[VerifiedCgPlanRow]:
    try:
        plan = build_cg_plan_new_plan(ps_payload, note=note if commit else "")
        stdout = erp_exec_tx_plan(
            plan,
            database=database,
            session_file=session_file,
            commit=commit,
            note=note if commit else "",
            exec_fn=exec_fn,
        )
    except ValueError as exc:
        raise AdapterError("INVALID_INPUT", str(exc)) from exc
    if commit and "[committed]" not in stdout:
        raise AdapterError("ERP_COMMIT_UNCONFIRMED", "正式提交未收到成功回执，请先查询核实后再重试。")
    if not commit and "[dry-run]" not in stdout:
        raise AdapterError("ERP_DRYRUN_UNCONFIRMED", "预演试插未收到回滚确认回执。")
    return _parse_verified_rows(stdout, expected_items)


def _format_result(
    *,
    database: str,
    bh: str,
    menus: list[str],
    resolved: list[ResolvedPlanLine],
    verified: list[VerifiedCgPlanRow],
    existing_plans: list[dict[str, str]],
    commit: bool,
    preview_token: str | None,
    note: str,
    audit_warning: str | None,
) -> dict[str, Any]:
    by_item = {v.item_no: v for v in verified}
    plan_nos = sorted({v.plan_no for v in verified})
    total_qty = sum((r.jhsl for r in resolved), Decimal("0"))
    total_amt = sum((r.jhsl * r.price_tax for r in resolved), Decimal("0")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    jhy = verified[0].jhy if verified else ""
    items_out = []
    for r in resolved:
        v = by_item[r.item_no]
        items_out.append(
            {
                "plan_no": v.plan_no,
                "item_no": r.item_no,
                "item_name": r.item_name,
                "xhgg": r.xhgg,
                "unit": r.unit,
                "jhsl": _fmt_dec(r.jhsl),
                "client_no": r.client_no,
                "client_name": r.client_name,
                "client_source": r.client_source,
                "cgy": r.cgy,
                "cgy_source": r.cgy_source,
                "price_tax": format(r.price_tax, ".4f"),
                "price_source": r.price_source,
                "line_amount": format((r.jhsl * r.price_tax).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f"),
                "yqdhrq": r.yqdhrq,
                "yqdhrq_source": r.yqdhrq_source,
                "state": v.state,
                "jhy": v.jhy,
                "remark": r.remark,
            }
        )
    res: dict[str, Any] = {
        "ok": True,
        "mode": "committed" if commit else "dry_run",
        "database": database,
        "operator_bh": bh,
        "operator_name": jhy,
        "authorized_menus": menus,
        "state": _DRAFT_STATE,
        "plan_count": len(plan_nos),
        "row_count": len(items_out),
        "plan_nos": plan_nos,
        "total_jhsl": _fmt_dec(total_qty),
        "total_amount_est": format(total_amt, ".2f"),
        "missing_buyer_items": [r.item_no for r in resolved if not r.cgy],
        "zero_price_items": [r.item_no for r in resolved if r.price_tax == 0],
        "existing_open_plans": existing_plans,
        "items": items_out,
    }
    if commit:
        res["note"] = note
        res["next_step"] = "已写入「新计划」未审批草稿，请通知姚总在 ERP 010702（采购计划审批）中审批。"
        if audit_warning:
            res["audit_warning"] = audit_warning
    else:
        res["preview_token"] = preview_token
        res["message"] = (
            "以上为真实试插回滚预演结果（尚未正式写入 ERP）。"
            "请核对供应商、采购员、含税价、数量和预计到货日期无误后，在下一条私聊消息中确认并附说明（不少于 4 个字）。"
        )
    return res


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "erp_cg_plan_draft",
                "action": "erp_cg_plan_draft",
                "lock": "erp_cg_plan_draft",
                "dry_run_when": {"commit": False},
                "description": (
                    "在 SKSoft ERP「采购计划维护（010701 / 010611）」中录入采购计划草稿（仅写状态为「新计划」的未审批草稿，"
                    "绝不审批或生成采购订单，交由姚总在 010702 审批；010705 为只读查询）。支持杭咖（hangka）与新罗孚（newnuvo）账套"
                    "（实际可写账套受运行时允许列表控制，默认仅开放 hangka，调用时必须显式传入 database）。"
                    "支持 1~50 行物料，自动从物料主数据与供应商供货价表补全供应商、采购员、含税价和预计到货日期，默认按采购员分别生成独立计划单号（可设 group_by_buyer=false 合并为单张）。"
                    "严格两段式提交：必须先以 commit=false 执行预演并拿到 preview_token，向用户逐行核对确认后，"
                    "再于下一轮私聊消息中携带 preview_token 和 note（不少于 4 字）调用 commit=true 正式提交（严禁同轮提交）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "database": {
                            "type": "string",
                            "enum": ["hangka", "newnuvo"],
                            "description": "必填：目标 ERP 账套（支持 hangka 杭咖、newnuvo 新罗孚；实际开放范围以运行时允许列表为准，默认仅 hangka）。",
                        },
                        "group_by_buyer": {
                            "type": "boolean",
                            "default": True,
                            "description": "是否按采购员分别生成独立计划单号（默认 true，与杭咖及新罗孚历史口径一致；设 false 可合并为单张计划单号）。",
                        },
                        "yqdhrq": {
                            "type": "string",
                            "description": "可选：整批默认预计到货日期 YYYY-MM-DD（未传时按物料采购提前期或今日+7天推算）。",
                        },
                        "xqstardate": {
                            "type": "string",
                            "description": "可选：需求开始日期 YYYY-MM-DD。",
                        },
                        "xqenddate": {
                            "type": "string",
                            "description": "可选：需求结束日期 YYYY-MM-DD。",
                        },
                        "remark": {
                            "type": "string",
                            "description": "可选：整批默认行备注（CP936 不超过 100 字节）。",
                        },
                        "items": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 50,
                            "description": "采购计划明细行（同批内 item_no 不可重复）。",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "item_no": {"type": "string", "description": "物料编号（须存在于物料主数据）。"},
                                    "jhsl": {
                                        "type": "number",
                                        "exclusiveMinimum": 0,
                                        "description": "计划数量（> 0，最多 2 位小数）。",
                                    },
                                    "client_no": {"type": "string", "description": "可选：供应商编号（默认取物料默认供应商）。"},
                                    "cgy": {"type": "string", "description": "可选：采购员姓名（默认取物料默认计划/采购员）。"},
                                    "price_tax": {
                                        "type": "number",
                                        "minimum": 0,
                                        "description": "可选：含税单价（默认取供应商供货最新价，无则 0）。",
                                    },
                                    "yqdhrq": {"type": "string", "description": "可选：行级预计到货日期 YYYY-MM-DD。"},
                                    "xqsl": {"type": "number", "minimum": 0, "description": "可选：需求数量。"},
                                    "jhrkcsl": {"type": "number", "minimum": 0, "description": "可选：计划时库存数量。"},
                                    "ztsl": {"type": "number", "minimum": 0, "description": "可选：在途数量。"},
                                    "qlsl": {"type": "number", "description": "可选：缺料数量。"},
                                    "remark": {"type": "string", "description": "可选：行备注（<= 100 GBK 字节）。"},
                                },
                                "required": ["item_no", "jhsl"],
                                "additionalProperties": False,
                            },
                        },
                        "commit": {
                            "type": "boolean",
                            "default": False,
                            "description": "false=干跑预演并签发 preview_token；true=正式写入「新计划」草稿（仅私聊下一轮）。",
                        },
                        "preview_token": {
                            "type": "string",
                            "description": "commit=true 必填：上一轮预演返回的 pcgp.* 一次性令牌。",
                        },
                        "note": {
                            "type": "string",
                            "description": "commit=true 必填：不少于 4 个字的确认说明（如「翁杏娟确认，录入新罗孚/杭咖采购计划草稿」）。",
                        },
                    },
                    "required": ["database", "items"],
                    "additionalProperties": False,
                },
            }
        ]
    }


def execute_cg_plan_draft(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    ensure_session_fn: Callable[[str, str], Path] | None = None,
    query_fn: Callable[[Path | None, str, str], str] | None = None,
    exec_fn: Callable[[str, list[str]], str] | None = None,
    guard: TwoPhaseGuard | None = None,
    audit_log_path: Path | None = None,
    today: date | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    if not isinstance(caller, dict):
        raise AdapterError("MISSING_CALLER", "缺少网关调用人上下文。")
    if not isinstance(args, dict):
        raise AdapterError("INVALID_ARG", "arguments 必须是对象。")

    validated = _validate_args(args, today=today)
    commit = validate_bool("commit", args.get("commit"), default=False)
    bh = resolve_erp_bh(caller, validated.database)
    raw_token = args.get("preview_token")
    if raw_token is not None and not isinstance(raw_token, str):
        raise AdapterError("INVALID_ARG", "preview_token 必须是字符串。")
    token = (raw_token or "").strip()
    active_guard = guard or _build_guard()
    note = ""

    if commit:
        require_dm_only(caller, message="正式提交采购计划草稿仅允许在私聊中进行，群聊不可提交。")
        note = validate_note(args.get("note"))
        if not token:
            raise AdapterError("PREVIEW_REQUIRED", "正式提交必须携带 commit=false 预演返回的 preview_token（pcgp.*）。")
        active_guard.preflight_commit_guard(token, caller, now_ts=now_ts)

    _ensure = ensure_session_fn or ensure_session
    _query = query_fn or erp_query
    _exec = exec_fn or erp_exec

    session_file = _ensure(bh, validated.database)
    menus = _check_menu_permission(session_file, validated.database, bh, _query)
    resolved, existing_plans = _resolve_lines(validated, session_file, _query)
    digest_payload = _build_digest_payload(caller, validated.database, bh, validated, resolved)
    ps_payload = _build_ps_payload(validated, resolved, note if commit else "")
    expected_items = [r.item_no for r in resolved]

    if not commit:
        verified = _exec_cg_plan(
            session_file,
            validated.database,
            ps_payload,
            expected_items,
            commit=False,
            note="",
            exec_fn=_exec,
        )
        preview_token = active_guard.mint(digest_payload, caller, now_ts=now_ts)
        return _format_result(
            database=validated.database,
            bh=bh,
            menus=menus,
            resolved=resolved,
            verified=verified,
            existing_plans=existing_plans,
            commit=False,
            preview_token=preview_token,
            note="",
            audit_warning=None,
        )

    active_guard.consume(token, digest_payload, caller, now_ts=now_ts)
    verified = _exec_cg_plan(
        session_file,
        validated.database,
        ps_payload,
        expected_items,
        commit=True,
        note=note,
        exec_fn=_exec,
    )
    audit_warning = append_audit_jsonl(
        audit_log_path or _audit_log_path(),
        {
            "action": "erp_cg_plan_draft",
            "database": validated.database,
            "operator_bh": bh,
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
            "run_id": str(caller.get("run_id") or ""),
            "plan_nos": sorted({v.plan_no for v in verified}),
            "row_count": len(verified),
            "note": note,
        },
    )
    return _format_result(
        database=validated.database,
        bh=bh,
        menus=menus,
        resolved=resolved,
        verified=verified,
        existing_plans=existing_plans,
        commit=True,
        preview_token=None,
        note=note,
        audit_warning=audit_warning,
    )


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    action = str(req.get("action") or req.get("tool") or "").strip()
    if action not in {"erp_cg_plan_draft", "mcp__erp__erp_cg_plan_draft"}:
        raise AdapterError("UNKNOWN_ACTION", f"Unsupported action {action!r}")
    raw_args = req.get("arguments")
    raw_caller = req.get("caller")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    caller: dict[str, Any] = raw_caller if isinstance(raw_caller, dict) else {}
    try:
        return execute_cg_plan_draft(args, caller)
    except AdapterError as exc:
        raise _sanitize_error(exc, "采购计划草稿处理失败，请检查输入或稍后重试。") from exc


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=AdapterError)


if __name__ == "__main__":
    raise SystemExit(main())
