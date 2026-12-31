#!/usr/bin/env python3
"""Controlled-write adapter for SKSoft ERP 010604 (物料需求计划编制).

Exposes two tools under the unified ``erp`` gateway service:
  1. ``erp_mrp_compile_list`` (``lock="erp_read"``, read-only):
     Lists ``kc_ddjh`` production plans (default ``status='已审核'``), reports
     BOM readiness and existing ``kc_mrp`` counts, and surfaces live caller
     ``010604`` menu permission across one or all bound company databases.
  2. ``erp_mrp_compile`` (``lock="erp_mrp_compile"``, ``dry_run_when={"commit": False}``):
     Two-phase controlled batch BOM explosion (1..20 ``(order_no, item_no)`` pairs
     in a single database): explodes multi-level ``jc_bom`` into ``kc_mrp``
     (``status='新计划'``, native ``client_no`` / ``rkbj`` / ``custom2`` updates)
     and transitions ``kc_ddjh.status`` from ``已审核`` to ``已编制`` atomically.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import (  # noqa: E402
    AdapterError,
    TwoPhaseGuard,
    is_sqlite_store_path,
    resolve_preview_store_path,
    run_exec_cli,
)
from adapters.erp._erp_cli import (  # noqa: E402
    ALLOWED_DATABASES,
    TransitionSpec,
    check_cp936_bytes,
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
)
from services.sksoft_erp.erp_sql import build_mrp_compile_plan  # noqa: E402

MENU_CDBH = "010604"
MAX_BATCH_SIZE = 20
MAX_BOM_DEPTH = 20
MAX_LIST_LIMIT = 100
DEFAULT_LIST_LIMIT = 50
PREVIEW_LINE_CAP = 100
MAX_BATCH_PREVIEW_LINES = 300
MAX_EXPLODED_ROWS = 5000

MAX_BYTES_ORDER_NO = 20
MAX_BYTES_ITEM_NO = 40

STATUS_PENDING = "已审核"
STATUS_COMPILED = "已编制"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LIST_ALLOWED_ARGS = frozenset({"db", "status", "order_no", "item_no", "since", "until", "limit"})
_COMPILE_ALLOWED_ARGS = frozenset({"db", "items", "commit", "preview_token", "note"})
_ITEM_ALLOWED_KEYS = frozenset({"order_no", "item_no"})
_LIST_STATUS_MAP: dict[str, tuple[str, ...]] = {
    "pending": (STATUS_PENDING,),
    "compiled": (STATUS_COMPILED,),
    "all": (STATUS_PENDING, STATUS_COMPILED),
}

_INTERNAL_LEAK_RE = re.compile(
    r"(erp\.ps1|erp-bridge\.ps1|powershell|select\s+|update\s+|insert\s+|delete\s+|"
    r"kc_ddjh|kc_mrp|jc_bom|jc_itemdata|xt_yhqx|xt_yh|xt_xtcd|xt_rz|sc_mrp_temp|"
    r"NUVO_|mrp-compile|tx-plan|-PlanFile|SessionFile|-MrpJsonB64|\.json\b|\.jsonl\b|"
    r"[a-zA-Z]:[/\\][^\s]+|/tmp/[^\s]+|/Users/[^\s]+|\\\\[a-zA-Z0-9._-]+\\)",
    re.IGNORECASE,
)

_FOUR_DP = Decimal("0.0001")
_ZERO_DP = Decimal("1")


def _state_path(env_key: str, filename: str) -> Path:
    raw = str(os.environ.get(env_key) or "").strip()
    if raw:
        return Path(raw)
    return erp_root() / "state" / filename


def _build_guard() -> TwoPhaseGuard:
    used_path = resolve_preview_store_path("NUVO_ERP_MRP_COMPILE_USED_STORE")
    minted_raw = str(os.environ.get("NUVO_ERP_MRP_COMPILE_MINTED_STORE") or "").strip()
    minted_path = (
        Path(minted_raw)
        if minted_raw
        else (used_path if is_sqlite_store_path(used_path) else used_path.with_name(f"{used_path.stem}.minted.json"))
    )
    return TwoPhaseGuard(
        prefix="pmrp",
        used_store_path=used_path,
        minted_store_path=minted_path,
        known_prefixes=("pmrp", "ppoc", "pplan", "p2001", "pstock", "pproc", "ppat", "ptrk", "pqa"),
    )


def _audit_log_path() -> Path:
    return _state_path("NUVO_ERP_MRP_COMPILE_AUDIT_LOG", "mrp-compile-audit.jsonl")


def _sanitize_error(exc: AdapterError, fallback: str) -> AdapterError:
    msg = exc.message or fallback
    if _INTERNAL_LEAK_RE.search(msg):
        return AdapterError(exc.code, fallback)
    if exc.details is not None:
        try:
            details_text = json.dumps(exc.details, ensure_ascii=False, default=str)
        except Exception:
            details_text = str(exc.details)
        if _INTERNAL_LEAK_RE.search(details_text):
            return AdapterError(exc.code, msg)
    return exc


def _reject_unknown_args(args: dict[str, Any], allowed: frozenset[str]) -> None:
    extra = sorted(set(args.keys()) - allowed)
    if extra:
        raise AdapterError("UNKNOWN_ARG", f"包含不支持的参数：{', '.join(extra)}")


def _optional_db(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AdapterError("INVALID_DATABASE", "账套参数 db 必须为字符串。")
    val = raw.strip().lower()
    if not val:
        return None
    if val not in ALLOWED_DATABASES:
        raise AdapterError(
            "INVALID_DATABASE",
            f"不支持的账套 {val!r}，可选账套：{', '.join(ALLOWED_DATABASES)}。",
        )
    return val


def _allowed_write_dbs() -> frozenset[str] | None:
    raw = os.environ.get("NUVO_ERP_MRP_COMPILE_WRITE_DBS")
    if raw is None:
        return None
    if not raw.strip():
        return frozenset()
    return frozenset(
        part.strip().lower()
        for part in raw.split(",")
        if part.strip() and part.strip().lower() in ALLOWED_DATABASES
    )


def _require_db(raw: Any) -> str:
    db = _optional_db(raw)
    if db is None:
        raise AdapterError(
            "INVALID_DATABASE",
            f"必须指定单个目标账套 db（可选：{', '.join(ALLOWED_DATABASES)}）。",
        )
    return db


def _validate_date(field: str, raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{field} 必须为 YYYY-MM-DD 格式字符串。")
    val = raw.strip()
    if not val:
        return None
    if not _DATE_RE.match(val):
        raise AdapterError("INVALID_ARG", f"{field} 格式错误，须为 YYYY-MM-DD。")
    try:
        datetime.strptime(val, "%Y-%m-%d")
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", f"{field} 不是有效日期：{val}") from exc
    return val


def _validate_limit(raw: Any) -> int:
    if raw is None:
        return DEFAULT_LIST_LIMIT
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise AdapterError("INVALID_ARG", "limit 必须为整数。")
    if raw < 1 or raw > MAX_LIST_LIMIT:
        raise AdapterError("INVALID_ARG", f"limit 必须在 1~{MAX_LIST_LIMIT} 之间。")
    return raw


def _validate_identifier(field: str, raw: Any, *, max_bytes: int) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise AdapterError("INVALID_ARG", f"{field} 不能为空。")
    val = raw.strip()
    if "\r" in val or "\n" in val or "\x00" in val:
        raise AdapterError("INVALID_ARG", f"{field} 不能包含换行符或控制字符。")
    check_safe_text(field, val)
    return check_cp936_bytes(field, val, max_bytes)


def _optional_identifier(field: str, raw: Any, *, max_bytes: int) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{field} 必须为字符串。")
    if not raw.strip():
        return None
    return _validate_identifier(field, raw, max_bytes=max_bytes)


def _dec(raw: str, *, field: str = "number") -> Decimal:
    s = (raw or "").strip()
    if not s:
        return Decimal("0")
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise AdapterError("ERP_PARSE_ERROR", f"ERP 返回的数值格式异常（{field}）。") from exc
    if not d.is_finite():
        raise AdapterError("ERP_PARSE_ERROR", f"ERP 返回了非有限数值（{field}）。")
    return d


def _fmt_dec(val: Decimal) -> str:
    normalized = val.normalize()
    s = format(normalized, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _sql_clean(expr: str, *, max_chars: int | None = None) -> str:
    base = (
        f"REPLACE(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL({expr},''))),"
        f"'~',' '),CHAR(13),' '),CHAR(10),' '),CHAR(9),' ')"
    )
    if max_chars is not None:
        return f"LEFT({base},{max_chars})"
    return base


@dataclass(frozen=True)
class TargetPair:
    order_no: str
    item_no: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.order_no.upper(), self.item_no.upper())


@dataclass(frozen=True)
class PlanRow:
    order_no: str
    item_no: str
    item_name: str
    item_spec: str
    item_source: str
    scsl: Decimal
    jhrq: str
    client_no: str
    client_name: str
    status: str
    input_man: str
    input_date: str
    produce_shop: str
    warehouse: str
    remark: str
    item_exists: bool
    bom_child_count: int
    existing_mrp_rows: int
    custom2: str = ""
    supply_no: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.order_no.upper(), self.item_no.upper())

    @property
    def block_reason(self) -> str | None:
        if self.status != STATUS_PENDING:
            return f"当前状态为「{self.status or '空'}」，仅「{STATUS_PENDING}」状态可编制"
        if self.scsl <= 0:
            return "生产数量必须大于 0"
        if not self.item_exists:
            return "产品编号在物料档案中不存在"
        if self.bom_child_count <= 0:
            return "该产品未维护有效 BOM 结构"
        if self.existing_mrp_rows > 0:
            return f"已存在 {self.existing_mrp_rows} 条物料需求明细，禁止重复编制"
        return None


@dataclass(frozen=True)
class BomEdge:
    f_item_no: str
    item_no: str
    amount: Decimal
    fpl: Decimal
    item_source: str
    produce_shop: str
    warehouse: str
    supply_no: str
    custom2: str
    item_name: str
    item_spec: str
    item_exists: bool = True


@dataclass(frozen=True)
class ExplodedLine:
    order_no: str
    m_item_no: str
    f_item_no: str
    item_no: str
    item_name: str
    item_spec: str
    split_level: int
    one_sl: Decimal
    xqsl: Decimal
    item_source: str
    rkbj: str
    dept_no: str
    warehouse: str
    client_no: str
    custom2: str


@dataclass(frozen=True)
class PlanPreview:
    plan: PlanRow
    lines: tuple[ExplodedLine, ...]
    max_level: int
    m_cnt: int
    w_cnt: int
    x_cnt: int
    total_xqsl: Decimal
    rkbj_n_cnt: int
    client_no_cnt: int
    custom2_yes_cnt: int
    bom_sha256: str
    zero_rounded_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerifiedCompileRow:
    order_no: str
    m_item_no: str
    ddjh_status: str
    mrp_row_count: int
    max_level: int
    m_cnt: int
    w_cnt: int
    x_cnt: int
    total_xqsl: Decimal
    rkbj_n_cnt: int
    client_no_cnt: int
    custom2_yes_cnt: int

    @property
    def key(self) -> tuple[str, str]:
        return (self.order_no.upper(), self.m_item_no.upper())


def _query_has_010604(
    session_file: Path | None,
    db: str,
    bh: str,
    *,
    query_fn: Callable[..., str],
) -> bool:
    sql = (
        "SELECT 'NUVO_MRP_PERM~' + LTRIM(RTRIM(cdbh)) + '~END' "
        "FROM xt_yhqx "
        f"WHERE LTRIM(RTRIM(bh))={sql_ascii_expr(bh)} "
        f"AND LTRIM(RTRIM(cdbh))={sql_ascii_expr(MENU_CDBH)} "
        "AND qx=1 AND ks=1 "
        "UNION ALL SELECT 'NUVO_MRP_PERM_DONE'"
    )
    out = query_fn(session_file, db, sql)
    rows = parse_sentinel_rows(
        out,
        row_prefix="NUVO_MRP_PERM",
        done_marker="NUVO_MRP_PERM_DONE",
        expected_cols=1,
    )
    return any(r[0].strip() == MENU_CDBH for r in rows)


def _query_plans(
    session_file: Path | None,
    db: str,
    *,
    statuses: tuple[str, ...] | None = None,
    pairs: tuple[TargetPair, ...] | None = None,
    order_no: str | None = None,
    item_no: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    truncated_out: list[bool] | None = None,
    query_fn: Callable[..., str],
) -> list[PlanRow]:
    where_parts: list[str] = []
    if pairs is None:
        where_parts.extend(
            [
                f"RTRIM(ISNULL(d.order_no,'')) NOT LIKE {sql_ascii_expr('统计用%')}",
                f"RTRIM(ISNULL(d.order_no,'')) <> {sql_ascii_expr('安全库存')}",
                f"RTRIM(ISNULL(d.order_no,'')) NOT LIKE {sql_ascii_expr('%-测试')}",
                f"RTRIM(ISNULL(d.order_no,'')) NOT LIKE {sql_ascii_expr('测试%')}",
            ]
        )
    if statuses:
        st_lits = ",".join(sql_ascii_expr(s) for s in statuses)
        where_parts.append(f"LTRIM(RTRIM(ISNULL(d.status,''))) IN ({st_lits})")
    if pairs:
        pair_preds = [
            f"(d.order_no={sql_ascii_expr(p.order_no)} AND d.item_no={sql_ascii_expr(p.item_no)})"
            for p in pairs
        ]
        where_parts.append("(" + " OR ".join(pair_preds) + ")")
    if order_no:
        where_parts.append(f"d.order_no={sql_ascii_expr(order_no)}")
    if item_no:
        where_parts.append(f"d.item_no={sql_ascii_expr(item_no)}")
    if since:
        where_parts.append(f"CONVERT(varchar(10), d.jhrq, 120) >= {sql_ascii_expr(since)}")
    if until:
        where_parts.append(f"CONVERT(varchar(10), d.jhrq, 120) <= {sql_ascii_expr(until)}")

    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
    # Split across 3 columns so each varchar stays well below TDS 4.2's 255-byte single-column ceiling.
    cols_expr = (
        "'NUVO_MRP_PLAN~' + "
        f"{_sql_clean('d.order_no')} + '~' + "
        f"{_sql_clean('d.item_no')} + '~' + "
        f"{_sql_clean('i.item_name', max_chars=30)} + '~' + "
        f"{_sql_clean('i.xhgg', max_chars=30)} + '~' + "
        f"{_sql_clean('i.item_source')} + '~' AS c1, "
        "CAST(CAST(ISNULL(d.scsl,0) AS decimal(18,4)) AS varchar(40)) + '~' + "
        "ISNULL(CONVERT(varchar(10), d.jhrq, 120), '') + '~' + "
        f"{_sql_clean('d.client_no')} + '~' + "
        f"{_sql_clean('d.client_name', max_chars=30)} + '~' + "
        f"{_sql_clean('d.status')} + '~' + "
        f"{_sql_clean('d.input_man')} + '~' + "
        "ISNULL(CONVERT(varchar(10), d.input_date, 120), '') + '~' + "
        f"{_sql_clean('i.produce_shop')} + '~' + "
        f"{_sql_clean('i.warehouse')} + '~' AS c2, "
        f"{_sql_clean('d.remark', max_chars=60)} + '~' + "
        "CASE WHEN i.item_no IS NULL THEN '0' ELSE '1' END + '~' + "
        "CAST(ISNULL((SELECT COUNT(*) FROM jc_bom b WHERE b.f_item_no=d.item_no), 0) AS varchar(16)) + '~' + "
        "CAST(ISNULL((SELECT COUNT(*) FROM kc_mrp m WHERE m.order_no=d.order_no AND m.m_item_no=d.item_no), 0) AS varchar(16)) + '~' + "
        f"{_sql_clean('i.custom2')} + '~' + "
        f"{_sql_clean('i.supply_no')} + '~END' AS c3"
    )
    from_join = f"FROM kc_ddjh d LEFT JOIN jc_itemdata i ON d.item_no=i.item_no{where_sql}"
    if limit is not None:
        # SQL Server 2000 Msg 104: ORDER BY items inside a query containing UNION must appear in the select list.
        sql = (
            "SELECT c1, c2, c3 FROM ("
            f"SELECT TOP {limit + 1} {cols_expr}, d.jhrq, d.order_no, d.item_no "
            f"{from_join} "
            "ORDER BY d.jhrq DESC, d.order_no, d.item_no"
            ") q "
            "UNION ALL SELECT 'NUVO_MRP_PLAN_DONE', '', ''"
        )
    else:
        sql = (
            f"SELECT {cols_expr} {from_join} "
            "UNION ALL SELECT 'NUVO_MRP_PLAN_DONE', '', ''"
        )
    out = query_fn(session_file, db, sql)
    raw_rows = parse_sentinel_rows(
        out,
        row_prefix="NUVO_MRP_PLAN",
        done_marker="NUVO_MRP_PLAN_DONE",
        expected_cols=20,
    )
    if limit is not None and len(raw_rows) > limit:
        raw_rows = raw_rows[:limit]
        if truncated_out is not None:
            truncated_out.append(True)
    plans: list[PlanRow] = []
    for r in raw_rows:
        try:
            bom_cnt = int(r[16].strip() or "0")
            mrp_cnt = int(r[17].strip() or "0")
        except ValueError as exc:
            raise AdapterError("ERP_PARSE_ERROR", "ERP 返回的计划计数格式异常。") from exc
        plans.append(
            PlanRow(
                order_no=r[0].strip(),
                item_no=r[1].strip(),
                item_name=r[2].strip(),
                item_spec=r[3].strip(),
                item_source=r[4].strip().upper(),
                scsl=_dec(r[5], field="scsl"),
                jhrq=r[6].strip(),
                client_no=r[7].strip(),
                client_name=r[8].strip(),
                status=r[9].strip(),
                input_man=r[10].strip(),
                input_date=r[11].strip(),
                produce_shop=r[12].strip(),
                warehouse=r[13].strip(),
                remark=r[14].strip(),
                item_exists=(r[15].strip() == "1"),
                bom_child_count=bom_cnt,
                existing_mrp_rows=mrp_cnt,
                custom2=r[18].strip().lower(),
                supply_no=r[19].strip(),
            )
        )
    return plans


def _query_bom_children_batch(
    session_file: Path | None,
    db: str,
    parent_items: list[str],
    *,
    query_fn: Callable[..., str],
) -> dict[str, list[BomEdge]]:
    result: dict[str, list[BomEdge]] = {}
    unique_parents = list(dict.fromkeys(p.strip() for p in parent_items if p.strip()))
    if not unique_parents:
        return result

    chunk_size = 40
    for idx in range(0, len(unique_parents), chunk_size):
        chunk = unique_parents[idx : idx + chunk_size]
        in_list = ",".join(sql_ascii_expr(p) for p in chunk)
        sql = (
            "SELECT 'NUVO_MRP_BOM~' + "
            f"{_sql_clean('b.f_item_no')} + '~' + "
            f"{_sql_clean('b.item_no')} + '~' + "
            "CAST(CAST(ISNULL(b.amount,0) AS decimal(18,6)) AS varchar(40)) + '~' + "
            "CAST(CAST(ISNULL(b.fpl,0) AS decimal(18,6)) AS varchar(40)) + '~' + "
            f"{_sql_clean('a.item_source')} + '~' + "
            f"{_sql_clean('a.produce_shop')} + '~' + "
            f"{_sql_clean('a.warehouse')} + '~' + "
            f"{_sql_clean('a.supply_no')} + '~' + "
            f"{_sql_clean('a.custom2')} + '~' AS c1, "
            f"{_sql_clean('a.item_name', max_chars=40)} + '~' + "
            f"{_sql_clean('a.xhgg', max_chars=40)} + '~' + "
            "CASE WHEN a.item_no IS NULL THEN '0' ELSE '1' END + '~END' AS c2 "
            "FROM jc_bom b "
            "LEFT JOIN jc_itemdata a ON a.item_no=b.item_no "
            f"WHERE b.f_item_no IN ({in_list}) "
            "UNION ALL SELECT 'NUVO_MRP_BOM_DONE', ''"
        )
        out = query_fn(session_file, db, sql)
        rows = parse_sentinel_rows(
            out,
            row_prefix="NUVO_MRP_BOM",
            done_marker="NUVO_MRP_BOM_DONE",
            expected_cols=12,
        )
        for r in rows:
            edge = BomEdge(
                f_item_no=r[0].strip(),
                item_no=r[1].strip(),
                amount=_dec(r[2], field="bom_amount"),
                fpl=_dec(r[3], field="bom_fpl"),
                item_source=r[4].strip().upper(),
                produce_shop=r[5].strip(),
                warehouse=r[6].strip(),
                supply_no=r[7].strip(),
                custom2=r[8].strip().lower(),
                item_name=r[9].strip(),
                item_spec=r[10].strip(),
                item_exists=(r[11].strip() == "1"),
            )
            result.setdefault(edge.f_item_no.upper(), []).append(edge)
    for edges in result.values():
        edges.sort(key=lambda e: e.item_no.upper())
    return result


def _explode_plan_bom(
    session_file: Path | None,
    db: str,
    plan: PlanRow,
    bom_cache: dict[str, list[BomEdge]],
    *,
    query_fn: Callable[..., str],
) -> PlanPreview:
    """Replicate native SKSoft PB 010604 multi-level BOM explosion in read-only Python."""
    m_src = plan.item_source.upper()
    root_r_amount = plan.scsl.quantize(_FOUR_DP, rounding=ROUND_HALF_UP)
    root_xqsl = root_r_amount.quantize(_ZERO_DP, rounding=ROUND_CEILING)
    root_rkbj = "n" if plan.custom2 == "n" else "y"
    root_client = plan.supply_no if m_src == "X" else ""
    root_custom2 = "是" if m_src == "X" else ""

    root_line = ExplodedLine(
        order_no=plan.order_no,
        m_item_no=plan.item_no,
        f_item_no=plan.item_no,
        item_no=plan.item_no,
        item_name=plan.item_name,
        item_spec=plan.item_spec,
        split_level=1,
        one_sl=root_r_amount,
        xqsl=root_xqsl,
        item_source=m_src,
        rkbj=root_rkbj,
        dept_no=plan.produce_shop,
        warehouse=plan.warehouse,
        client_no=root_client,
        custom2=root_custom2,
    )

    all_lines: list[ExplodedLine] = [root_line]
    zero_rounded: list[str] = []
    if root_r_amount > 0 and root_xqsl == 0:
        zero_rounded.append(f"第1层 {plan.item_no}: 理论量 {_fmt_dec(root_r_amount)} 向上取整为 0")
    frontier: list[tuple[str, Decimal, frozenset[str]]] = [
        (plan.item_no, root_r_amount, frozenset({plan.item_no.upper()}))
    ]
    lvl = 1

    while frontier:
        missing_parents = [p for p, _, _ in frontier if p.upper() not in bom_cache]
        if missing_parents:
            fetched = _query_bom_children_batch(session_file, db, missing_parents, query_fn=query_fn)
            for p in missing_parents:
                bom_cache[p.upper()] = fetched.get(p.upper(), [])

        next_frontier: list[tuple[str, Decimal, frozenset[str]]] = []
        for parent_item, parent_r_amount, ancestors in frontier:
            edges = bom_cache.get(parent_item.upper(), [])
            for edge in edges:
                if not edge.item_exists:
                    raise AdapterError(
                        "BOM_CHILD_MISSING_ITEMDATA",
                        f"订单 {plan.order_no} 产品 {plan.item_no} 的 BOM 子件 {edge.item_no}（父件 {edge.f_item_no}）缺失物料档案，已中止编制。",
                        details={
                            "order_no": plan.order_no,
                            "item_no": plan.item_no,
                            "parent_item_no": edge.f_item_no,
                            "missing_child_item_no": edge.item_no,
                        },
                    )
                if edge.amount < 0 or edge.fpl < 0:
                    raise AdapterError(
                        "BOM_INVALID_QUANTITY",
                        f"订单 {plan.order_no} 产品 {plan.item_no} 的 BOM 子件 {edge.item_no} 存在负数单耗或负损耗率，已中止编制。",
                        details={
                            "order_no": plan.order_no,
                            "item_no": plan.item_no,
                            "child_item_no": edge.item_no,
                        },
                    )
                child_key = edge.item_no.upper()
                if child_key in ancestors:
                    raise AdapterError(
                        "BOM_CYCLE_DETECTED",
                        f"订单 {plan.order_no} 产品 {plan.item_no} 的 BOM 在 {edge.f_item_no} -> {edge.item_no} 处存在循环引用，已中止编制。",
                        details={
                            "order_no": plan.order_no,
                            "item_no": plan.item_no,
                            "cycle_edge": f"{edge.f_item_no}->{edge.item_no}",
                        },
                    )
                child_r_amount = (
                    parent_r_amount * edge.amount * (Decimal("1") + edge.fpl)
                ).quantize(_FOUR_DP, rounding=ROUND_HALF_UP)
                child_one_sl = edge.amount.quantize(_ZERO_DP, rounding=ROUND_HALF_UP)
                child_xqsl = child_r_amount.quantize(_ZERO_DP, rounding=ROUND_CEILING)
                if child_r_amount > 0 and child_xqsl == 0:
                    zero_rounded.append(
                        f"第{lvl + 1}层 {edge.item_no}（父件 {edge.f_item_no}）: 理论量 {_fmt_dec(child_r_amount)} 向上取整为 0"
                    )
                child_src = edge.item_source.upper()
                child_rkbj = "n" if edge.custom2 == "n" else "y"
                child_client = edge.supply_no if child_src == "X" else ""
                if child_src == "X":
                    child_custom2 = "是" if (m_src == "X" and child_key == plan.item_no.upper()) else "否"
                else:
                    child_custom2 = ""

                all_lines.append(
                    ExplodedLine(
                        order_no=plan.order_no,
                        m_item_no=plan.item_no,
                        f_item_no=edge.f_item_no,
                        item_no=edge.item_no,
                        item_name=edge.item_name,
                        item_spec=edge.item_spec,
                        split_level=lvl + 1,
                        one_sl=child_one_sl,
                        xqsl=child_xqsl,
                        item_source=child_src,
                        rkbj=child_rkbj,
                        dept_no=edge.produce_shop,
                        warehouse=edge.warehouse,
                        client_no=child_client,
                        custom2=child_custom2,
                    )
                )
                if len(all_lines) > MAX_EXPLODED_ROWS:
                    raise AdapterError(
                        "BOM_ROW_LIMIT_EXCEEDED",
                        f"订单 {plan.order_no} 产品 {plan.item_no} 的 BOM 展开超过 {MAX_EXPLODED_ROWS} 行上限，已中止编制。",
                        details={
                            "order_no": plan.order_no,
                            "item_no": plan.item_no,
                            "max_rows": MAX_EXPLODED_ROWS,
                        },
                    )
                # Desktop 010604 default: root X explodes its L2 children, non-root X stops expanding.
                if child_src != "X":
                    next_frontier.append((edge.item_no, child_r_amount, ancestors | {child_key}))

        if not next_frontier:
            break
        lvl += 1
        if lvl > MAX_BOM_DEPTH:
            raise AdapterError(
                "BOM_CYCLE_DETECTED",
                f"订单 {plan.order_no} 产品 {plan.item_no} 的 BOM 展开超过 {MAX_BOM_DEPTH} 层，疑似存在循环引用，已中止编制。",
                details={"order_no": plan.order_no, "item_no": plan.item_no, "max_depth": MAX_BOM_DEPTH},
            )
        frontier = next_frontier

    if len(all_lines) < 2:
        raise AdapterError(
            "BOM_MISSING",
            f"订单 {plan.order_no} 产品 {plan.item_no} 未展开出有效子件（可能子件缺失物料档案），无法编制。",
            details={"order_no": plan.order_no, "item_no": plan.item_no},
        )

    m_cnt = sum(1 for ln in all_lines if ln.item_source == "M")
    w_cnt = sum(1 for ln in all_lines if ln.item_source == "W")
    x_cnt = sum(1 for ln in all_lines if ln.item_source == "X")
    rkbj_n_cnt = sum(1 for ln in all_lines if ln.rkbj == "n")
    client_no_cnt = sum(1 for ln in all_lines if bool(ln.client_no))
    custom2_yes_cnt = sum(1 for ln in all_lines if ln.custom2 == "是")
    total_xqsl = sum((ln.xqsl for ln in all_lines), Decimal("0"))
    max_level = max(ln.split_level for ln in all_lines)

    canonical_rows = sorted(
        (
            ln.split_level,
            ln.f_item_no.upper(),
            ln.item_no.upper(),
            _fmt_dec(ln.one_sl),
            _fmt_dec(ln.xqsl),
            ln.item_source,
            ln.rkbj,
            ln.dept_no,
            ln.warehouse,
            ln.client_no,
            ln.custom2,
        )
        for ln in all_lines
    )
    bom_sha256 = hashlib.sha256(
        json.dumps(canonical_rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return PlanPreview(
        plan=plan,
        lines=tuple(all_lines),
        max_level=max_level,
        m_cnt=m_cnt,
        w_cnt=w_cnt,
        x_cnt=x_cnt,
        total_xqsl=total_xqsl,
        rkbj_n_cnt=rkbj_n_cnt,
        client_no_cnt=client_no_cnt,
        custom2_yes_cnt=custom2_yes_cnt,
        bom_sha256=bom_sha256,
        zero_rounded_warnings=tuple(zero_rounded[:20]),
    )


def _plan_to_dict(plan: PlanRow, *, db: str) -> dict[str, Any]:
    reason = plan.block_reason
    item: dict[str, Any] = {
        "db": db,
        "order_no": plan.order_no,
        "item_no": plan.item_no,
        "item_name": plan.item_name,
        "item_spec": plan.item_spec,
        "item_source": plan.item_source,
        "scsl": _fmt_dec(plan.scsl),
        "jhrq": plan.jhrq,
        "client_no": plan.client_no,
        "client_name": plan.client_name,
        "status": plan.status,
        "input_man": plan.input_man,
        "input_date": plan.input_date,
        "produce_shop": plan.produce_shop,
        "warehouse": plan.warehouse,
        "remark": plan.remark,
        "has_bom": plan.bom_child_count > 0,
        "bom_child_count": plan.bom_child_count,
        "existing_mrp_rows": plan.existing_mrp_rows,
        "eligible": reason is None,
    }
    if reason is not None:
        item["block_reason"] = reason
    return item


def handle_mrp_compile_list(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    query_fn: Callable[..., str] | None = None,
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise AdapterError("INVALID_ARG", "arguments 必须为对象。")
    if not isinstance(caller, dict):
        raise AdapterError("MISSING_CALLER", "缺少网关调用者身份上下文。")

    _reject_unknown_args(args, _LIST_ALLOWED_ARGS)
    db_opt = _optional_db(args.get("db"))
    allowed_write_dbs = _allowed_write_dbs()
    raw_status = args.get("status")
    if raw_status is None:
        status_key = "pending"
    elif isinstance(raw_status, str) and raw_status.strip().lower() in _LIST_STATUS_MAP:
        status_key = raw_status.strip().lower()
    else:
        raise AdapterError("INVALID_ARG", "status 仅支持 pending、compiled 或 all。")
    statuses = _LIST_STATUS_MAP[status_key]

    order_no = _optional_identifier("order_no", args.get("order_no"), max_bytes=MAX_BYTES_ORDER_NO)
    item_no = _optional_identifier("item_no", args.get("item_no"), max_bytes=MAX_BYTES_ITEM_NO)
    since = _validate_date("since", args.get("since"))
    until = _validate_date("until", args.get("until"))
    if since and until and since > until:
        raise AdapterError("INVALID_ARG", "since 不能晚于 until。")
    limit = _validate_limit(args.get("limit"))

    q_fn = query_fn or erp_query
    target_dbs: tuple[str, ...] = (db_opt,) if db_opt else ALLOWED_DATABASES

    all_plans: list[dict[str, Any]] = []
    perms_by_db: dict[str, dict[str, bool]] = {}
    by_db_summary: dict[str, dict[str, Any]] = {}
    db_errors: dict[str, str] = {}
    ready_count = 0
    compiled_count = 0
    blocked_no_bom = 0
    blocked_already_mrp = 0
    blocked_other = 0
    succeeded = 0
    first_unmapped_err: AdapterError | None = None
    first_query_err: AdapterError | None = None

    try:
        for db in target_dbs:
            try:
                bh = resolve_erp_bh(caller, db)
            except AdapterError as exc:
                if db_opt is not None:
                    raise _sanitize_error(exc, "当前账号尚未绑定目标账套的 ERP 操作员，无法查询。") from exc
                if first_unmapped_err is None:
                    first_unmapped_err = exc
                db_errors[db] = "当前账号未绑定该账套 ERP 操作员"
                continue

            db_truncated: list[bool] = []
            try:
                has_perm = _query_has_010604(None, db, bh, query_fn=q_fn)
                plans = _query_plans(
                    None,
                    db,
                    statuses=statuses,
                    order_no=order_no,
                    item_no=item_no,
                    since=since,
                    until=until,
                    limit=limit,
                    truncated_out=db_truncated,
                    query_fn=q_fn,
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

            perm_entry: dict[str, bool] = {"mrp_compile": has_perm}
            if allowed_write_dbs is not None:
                perm_entry["write_allowed"] = db in allowed_write_dbs
            perms_by_db[db] = perm_entry
            db_ready = 0
            db_compiled = 0
            db_no_bom = 0
            db_existing = 0
            db_other_blocked = 0
            for plan in plans:
                if plan.status == STATUS_COMPILED:
                    db_compiled += 1
                elif plan.block_reason is None:
                    db_ready += 1
                elif plan.status != STATUS_PENDING or plan.scsl <= 0 or not plan.item_exists:
                    db_other_blocked += 1
                elif plan.bom_child_count <= 0:
                    db_no_bom += 1
                elif plan.existing_mrp_rows > 0:
                    db_existing += 1
                else:
                    db_other_blocked += 1
                all_plans.append(_plan_to_dict(plan, db=db))

            ready_count += db_ready
            compiled_count += db_compiled
            blocked_no_bom += db_no_bom
            blocked_already_mrp += db_existing
            blocked_other += db_other_blocked
            by_db_summary[db] = {
                "plan_count": len(plans),
                "truncated": bool(db_truncated),
                "ready_count": db_ready,
                "compiled_count": db_compiled,
                "blocked_no_bom_count": db_no_bom,
                "blocked_already_mrp_count": db_existing,
                "blocked_other_count": db_other_blocked,
            }
            succeeded += 1

        if succeeded == 0:
            if first_query_err is not None:
                raise _sanitize_error(first_query_err, "所有目标账套查询失败，未能获取订单计划清单。")
            if first_unmapped_err is not None:
                raise _sanitize_error(first_unmapped_err, "当前账号尚未绑定 ERP 操作员，无法查询订单计划。")
            raise AdapterError("ERP_QUERY_ERROR", "所有目标账套查询失败，未能获取订单计划清单。")
    except AdapterError as exc:
        raise _sanitize_error(exc, f"查询待编制订单计划失败（{exc.code}）。") from exc

    result: dict[str, Any] = {
        "ok": True,
        "status_filter": status_key,
        "databases_queried": list(target_dbs),
        "caller_permissions": perms_by_db,
        "summary": {
            "total_plan_count": len(all_plans),
            "truncated": any(bool(v.get("truncated")) for v in by_db_summary.values()),
            "ready_count": ready_count,
            "compiled_count": compiled_count,
            "blocked_no_bom_count": blocked_no_bom,
            "blocked_already_mrp_count": blocked_already_mrp,
            "blocked_other_count": blocked_other,
            "by_db": by_db_summary,
        },
        "plans": all_plans,
    }
    if db_errors:
        result["db_errors"] = db_errors
    return result


def _validate_target_items(raw_items: Any) -> tuple[TargetPair, ...]:
    if not isinstance(raw_items, list) or not raw_items:
        raise AdapterError("INVALID_ARG", "items 必须为非空数组（1~20 条订单产品）。")
    if len(raw_items) > MAX_BATCH_SIZE:
        raise AdapterError("BATCH_TOO_LARGE", f"单批最多编制 {MAX_BATCH_SIZE} 条订单产品。")

    pairs: list[TargetPair] = []
    seen: set[tuple[str, str]] = set()
    for idx, raw in enumerate(raw_items, start=1):
        if not isinstance(raw, dict):
            raise AdapterError("INVALID_ARG", f"items[{idx}] 必须为包含 order_no 与 item_no 的对象。")
        extra = sorted(set(raw.keys()) - _ITEM_ALLOWED_KEYS)
        if extra:
            raise AdapterError("UNKNOWN_ARG", f"items[{idx}] 包含不支持的字段：{', '.join(extra)}")
        order_no = _validate_identifier(f"items[{idx}].order_no", raw.get("order_no"), max_bytes=MAX_BYTES_ORDER_NO)
        item_no = _validate_identifier(f"items[{idx}].item_no", raw.get("item_no"), max_bytes=MAX_BYTES_ITEM_NO)
        pair = TargetPair(order_no=order_no, item_no=item_no)
        if pair.key in seen:
            raise AdapterError("DUPLICATE_ITEM", f"批次内存在重复的订单产品：{order_no} / {item_no}")
        seen.add(pair.key)
        pairs.append(pair)
    return tuple(pairs)


def _parse_verified_rows(
    stdout: str,
    expected_pairs: tuple[TargetPair, ...],
    *,
    commit: bool = False,
) -> dict[tuple[str, str], VerifiedCompileRow]:
    raw_rows = parse_sentinel_rows(stdout, row_prefix="NUVO_MRP_COMPILE_ROW", expected_cols=12)
    expected_keys = {p.key for p in expected_pairs}
    parsed: dict[tuple[str, str], VerifiedCompileRow] = {}
    commit_hint = "（注意：数据库可能已提交，请人工核查 ERP 后再决定后续操作）" if commit else ""
    for r in raw_rows:
        try:
            row = VerifiedCompileRow(
                order_no=r[0].strip(),
                m_item_no=r[1].strip(),
                ddjh_status=r[2].strip(),
                mrp_row_count=int(r[3].strip() or "0"),
                max_level=int(r[4].strip() or "0"),
                m_cnt=int(r[5].strip() or "0"),
                w_cnt=int(r[6].strip() or "0"),
                x_cnt=int(r[7].strip() or "0"),
                total_xqsl=_dec(r[8], field="sum_xqsl"),
                rkbj_n_cnt=int(r[9].strip() or "0"),
                client_no_cnt=int(r[10].strip() or "0"),
                custom2_yes_cnt=int(r[11].strip() or "0"),
            )
        except ValueError as exc:
            raise AdapterError("ERP_PARSE_ERROR", f"ERP 编制回执字段格式异常。{commit_hint}") from exc
        if row.key in parsed:
            raise AdapterError(
                "ERP_VERIFY_MISMATCH",
                f"ERP 编制回执出现重复订单产品 {row.order_no}/{row.m_item_no}。{commit_hint}",
            )
        if row.key not in expected_keys:
            raise AdapterError(
                "ERP_VERIFY_MISMATCH",
                f"ERP 编制回执包含未请求的订单产品 {row.order_no}/{row.m_item_no}。{commit_hint}",
            )
        parsed[row.key] = row

    missing = [f"{p.order_no}/{p.item_no}" for p in expected_pairs if p.key not in parsed]
    if missing:
        raise AdapterError(
            "ERP_VERIFY_INCOMPLETE",
            f"ERP 编制回执缺少以下订单产品：{', '.join(missing)}{commit_hint}",
            details={"missing": missing},
        )
    return parsed


def _verify_exec_matches_previews(
    previews: tuple[PlanPreview, ...],
    verified: dict[tuple[str, str], VerifiedCompileRow],
    *,
    commit: bool = False,
) -> None:
    suffix = "数据库可能已提交，请人工核查 ERP。" if commit else "预演已自动回滚，未写入 ERP。"
    for pv in previews:
        row = verified.get(pv.plan.key)
        if row is None:
            raise AdapterError(
                "ERP_VERIFY_INCOMPLETE",
                f"ERP 编制回执缺少订单产品 {pv.plan.order_no} / {pv.plan.item_no}。{suffix}",
            )
        if row.ddjh_status != STATUS_COMPILED:
            raise AdapterError(
                "ERP_VERIFY_MISMATCH",
                f"订单 {pv.plan.order_no} 产品 {pv.plan.item_no} 编制后状态异常（实际：{row.ddjh_status}，预期：{STATUS_COMPILED}）。{suffix}",
            )
        if (
            row.mrp_row_count != len(pv.lines)
            or row.max_level != pv.max_level
            or row.m_cnt != pv.m_cnt
            or row.w_cnt != pv.w_cnt
            or row.x_cnt != pv.x_cnt
            or row.total_xqsl != pv.total_xqsl
            or row.rkbj_n_cnt != pv.rkbj_n_cnt
            or row.client_no_cnt != pv.client_no_cnt
            or row.custom2_yes_cnt != pv.custom2_yes_cnt
        ):
            raise AdapterError(
                "ERP_VERIFY_MISMATCH",
                f"订单 {pv.plan.order_no} 产品 {pv.plan.item_no} 的 BOM 展开结果在预演与执行间发生不一致。{suffix}",
                details={
                    "order_no": pv.plan.order_no,
                    "item_no": pv.plan.item_no,
                    "expected": {
                        "mrp_row_count": len(pv.lines),
                        "max_level": pv.max_level,
                        "m_cnt": pv.m_cnt,
                        "w_cnt": pv.w_cnt,
                        "x_cnt": pv.x_cnt,
                        "total_xqsl": _fmt_dec(pv.total_xqsl),
                        "rkbj_n_cnt": pv.rkbj_n_cnt,
                        "client_no_cnt": pv.client_no_cnt,
                        "custom2_yes_cnt": pv.custom2_yes_cnt,
                    },
                    "actual": {
                        "mrp_row_count": row.mrp_row_count,
                        "max_level": row.max_level,
                        "m_cnt": row.m_cnt,
                        "w_cnt": row.w_cnt,
                        "x_cnt": row.x_cnt,
                        "total_xqsl": _fmt_dec(row.total_xqsl),
                        "rkbj_n_cnt": row.rkbj_n_cnt,
                        "client_no_cnt": row.client_no_cnt,
                        "custom2_yes_cnt": row.custom2_yes_cnt,
                    },
                },
            )


def handle_mrp_compile(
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

    _reject_unknown_args(args, _COMPILE_ALLOWED_ARGS)
    db = _require_db(args.get("db"))

    allowed_write_dbs = _allowed_write_dbs()
    if allowed_write_dbs is not None and db not in allowed_write_dbs:
        allowed_label = "、".join(sorted(allowed_write_dbs)) or "无"
        raise AdapterError(
            "DB_WRITE_RESTRICTED",
            f"账套 {db} 当前未开放 {MENU_CDBH}（物料需求计划编制）受控写入，当前仅允许：{allowed_label}。",
            details={"database": db, "allowed_write_dbs": sorted(allowed_write_dbs)},
        )

    q_fn = query_fn or erp_query
    e_fn = exec_fn or erp_exec
    es_fn = ensure_session_fn or ensure_session

    spec = TransitionSpec(
        prefix="pmrp",
        menu_cdbh=MENU_CDBH,
        guard=_build_guard(),
        audit_log_path=_audit_log_path(),
        dm_only_commit=True,
        dm_only_message="正式编制物料需求计划仅允许在私聊中进行，群聊或合成会话不可提交。",
    )

    def _validate(raw_args: dict[str, Any], _database: str, _bh: str) -> tuple[TargetPair, ...]:
        return _validate_target_items(raw_args.get("items"))

    def _fetch_state(
        session_file: Path,
        database: str,
        bh: str,
        pairs: tuple[TargetPair, ...],
    ) -> tuple[PlanPreview, ...]:
        has_perm = _query_has_010604(session_file, database, bh, query_fn=q_fn)
        if not has_perm:
            raise AdapterError(
                "ERP_PERMISSION_DENIED",
                f"当前操作员（{bh}）在账套 {database} 缺少菜单 {MENU_CDBH}（物料需求计划编制）权限。",
                details={"database": database, "operator_bh": bh, "menu_cdbh": MENU_CDBH},
            )

        found = _query_plans(session_file, database, pairs=pairs, query_fn=q_fn)
        by_key: dict[tuple[str, str], list[PlanRow]] = {}
        for row in found:
            by_key.setdefault(row.key, []).append(row)

        problems: list[dict[str, str]] = []
        ordered_plans: list[PlanRow] = []
        for pair in pairs:
            matches = by_key.get(pair.key, [])
            if not matches:
                problems.append(
                    {
                        "order_no": pair.order_no,
                        "item_no": pair.item_no,
                        "reason": "在目标账套中未找到该订单产品计划",
                    }
                )
                continue
            if len(matches) > 1:
                problems.append(
                    {
                        "order_no": pair.order_no,
                        "item_no": pair.item_no,
                        "reason": f"匹配到 {len(matches)} 条重复计划记录，为避免歧义已拒绝",
                    }
                )
                continue
            plan = matches[0]
            reason = plan.block_reason
            if reason is not None:
                problems.append(
                    {
                        "order_no": plan.order_no,
                        "item_no": plan.item_no,
                        "status": plan.status,
                        "reason": reason,
                    }
                )
                continue
            ordered_plans.append(plan)

        if problems:
            summary_lines = "; ".join(f"{p['order_no']}/{p['item_no']}: {p['reason']}" for p in problems[:5])
            raise AdapterError(
                "PLAN_NOT_ELIGIBLE",
                f"批次内有 {len(problems)} 条订单产品不满足编制条件，整批已拦截：{summary_lines}",
                details={"database": database, "problems": problems},
            )

        bom_cache: dict[str, list[BomEdge]] = {}
        previews: list[PlanPreview] = []
        for plan in ordered_plans:
            previews.append(_explode_plan_bom(session_file, database, plan, bom_cache, query_fn=q_fn))
        return tuple(previews)

    def _build_digest(
        caller_ctx: dict[str, Any],
        database: str,
        bh: str,
        _pairs: tuple[TargetPair, ...],
        previews: tuple[PlanPreview, ...],
    ) -> dict[str, Any]:
        return {
            "action": "erp_mrp_compile",
            "menu_cdbh": MENU_CDBH,
            "database": database,
            "operator_bh": bh,
            "principal": str(caller_ctx.get("principal") or ""),
            "contact_id": str(caller_ctx.get("contact_id") or ""),
            "plans": [
                {
                    "order_no": pv.plan.order_no,
                    "item_no": pv.plan.item_no,
                    "status": pv.plan.status,
                    "scsl": _fmt_dec(pv.plan.scsl),
                    "jhrq": pv.plan.jhrq,
                    "item_source": pv.plan.item_source,
                    "remark": pv.plan.remark,
                    "mrp_row_count": len(pv.lines),
                    "total_xqsl": _fmt_dec(pv.total_xqsl),
                    "rkbj_n_cnt": pv.rkbj_n_cnt,
                    "client_no_cnt": pv.client_no_cnt,
                    "custom2_yes_cnt": pv.custom2_yes_cnt,
                    "bom_sha256": pv.bom_sha256,
                }
                for pv in sorted(previews, key=lambda x: x.plan.key)
            ],
        }

    def _exec(
        session_file: Path,
        database: str,
        _bh: str,
        pairs: tuple[TargetPair, ...],
        previews: tuple[PlanPreview, ...],
        *,
        commit: bool,
        note: str,
    ) -> dict[tuple[str, str], VerifiedCompileRow]:
        payload: dict[str, Any] = {
            "items": [
                {
                    "order_no": pv.plan.order_no,
                    "item_no": pv.plan.item_no,
                    "expected_scsl": _fmt_dec(pv.plan.scsl),
                    "expected_mrp_cnt": len(pv.lines),
                    "expected_max_lvl": pv.max_level,
                    "expected_m_cnt": pv.m_cnt,
                    "expected_w_cnt": pv.w_cnt,
                    "expected_x_cnt": pv.x_cnt,
                    "expected_sum_xqsl": _fmt_dec(pv.total_xqsl),
                    "expected_rkbj_n_cnt": pv.rkbj_n_cnt,
                    "expected_client_no_cnt": pv.client_no_cnt,
                    "expected_custom2_yes_cnt": pv.custom2_yes_cnt,
                }
                for pv in previews
            ],
        }
        if commit and note:
            payload["note"] = note
        try:
            plan = build_mrp_compile_plan(payload, commit=commit, note=note)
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
        verified = _parse_verified_rows(stdout, pairs, commit=commit)
        _verify_exec_matches_previews(previews, verified, commit=commit)
        return verified

    def _audit_record(
        *,
        caller: dict[str, Any],
        database: str,
        bh: str,
        validated: tuple[TargetPair, ...],
        state: tuple[PlanPreview, ...],
        exec_result: dict[tuple[str, str], VerifiedCompileRow],
        note: str,
    ) -> dict[str, Any]:
        return {
            "action": "erp_mrp_compile",
            "menu_cdbh": MENU_CDBH,
            "database": database,
            "operator_bh": bh,
            "principal": str(caller.get("principal") or ""),
            "contact_id": str(caller.get("contact_id") or ""),
            "run_id": str(caller.get("run_id") or ""),
            "plan_count": len(validated),
            "total_mrp_rows": sum(len(pv.lines) for pv in state),
            "items": [
                {
                    "order_no": pv.plan.order_no,
                    "item_no": pv.plan.item_no,
                    "mrp_row_count": exec_result[pv.plan.key].mrp_row_count,
                    "total_xqsl": _fmt_dec(exec_result[pv.plan.key].total_xqsl),
                }
                for pv in state
            ],
            "note": note,
        }

    def _format_result(
        *,
        database: str,
        bh: str,
        validated: tuple[TargetPair, ...],
        state: tuple[PlanPreview, ...],
        exec_result: dict[tuple[str, str], VerifiedCompileRow],
        commit: bool,
        preview_token: str | None,
        note: str,
        audit_warning: str | None,
    ) -> dict[str, Any]:
        total_mrp_rows = 0
        total_m = 0
        total_w = 0
        total_x = 0
        total_xqsl = Decimal("0")
        remaining_line_budget = MAX_BATCH_PREVIEW_LINES
        shown_total_lines = 0
        plan_entries: list[dict[str, Any]] = []

        for pv in state:
            vrow = exec_result[pv.plan.key]
            total_mrp_rows += vrow.mrp_row_count
            total_m += vrow.m_cnt
            total_w += vrow.w_cnt
            total_x += vrow.x_cnt
            total_xqsl += vrow.total_xqsl

            plan_cap = min(PREVIEW_LINE_CAP, remaining_line_budget)
            shown_lines = pv.lines[:plan_cap]
            remaining_line_budget -= len(shown_lines)
            shown_total_lines += len(shown_lines)
            truncated = len(shown_lines) < len(pv.lines)
            entry: dict[str, Any] = {
                "order_no": pv.plan.order_no,
                "item_no": pv.plan.item_no,
                "item_name": pv.plan.item_name,
                "item_spec": pv.plan.item_spec,
                "scsl": _fmt_dec(pv.plan.scsl),
                "jhrq": pv.plan.jhrq,
                "from_status": STATUS_PENDING,
                "to_status": vrow.ddjh_status,
                "mrp_row_count": vrow.mrp_row_count,
                "max_level": vrow.max_level,
                "source_counts": {
                    "M": vrow.m_cnt,
                    "W": vrow.w_cnt,
                    "X": vrow.x_cnt,
                },
                "total_xqsl": _fmt_dec(vrow.total_xqsl),
                "shown_line_count": len(shown_lines),
                "total_line_count": len(pv.lines),
                "lines_truncated": truncated,
                "bom_lines": [
                    {
                        "level": ln.split_level,
                        "f_item_no": ln.f_item_no,
                        "item_no": ln.item_no,
                        "item_name": ln.item_name,
                        "item_spec": ln.item_spec,
                        "item_source": ln.item_source,
                        "one_sl": _fmt_dec(ln.one_sl),
                        "xqsl": _fmt_dec(ln.xqsl),
                        "rkbj": ln.rkbj,
                        "dept_no": ln.dept_no,
                        "warehouse": ln.warehouse,
                        "client_no": ln.client_no,
                        "custom2": ln.custom2,
                    }
                    for ln in shown_lines
                ],
            }
            if pv.zero_rounded_warnings:
                entry["warnings"] = list(pv.zero_rounded_warnings)
            plan_entries.append(entry)

        out: dict[str, Any] = {
            "ok": True,
            "mode": "commit" if commit else "dry_run",
            "database": database,
            "operator_bh": bh,
            "menu_cdbh": MENU_CDBH,
            "summary": {
                "plan_count": len(validated),
                "total_mrp_rows": total_mrp_rows,
                "shown_line_count": shown_total_lines,
                "total_line_count": total_mrp_rows,
                "source_counts": {
                    "M": total_m,
                    "W": total_w,
                    "X": total_x,
                },
                "total_xqsl": _fmt_dec(total_xqsl),
            },
            "plans": plan_entries,
        }
        if not commit and preview_token:
            out["preview_token"] = preview_token
            out["expires_in_sec"] = spec.guard.ttl_sec
            out["next_step"] = (
                "以上为 BOM 展开预演结果（已自动回滚，未正式写入 ERP）。"
                "请向用户展示核对清单，待用户在下一条私聊消息中明确确认后，携带 preview_token 与 note 调用 commit=true 正式提交。"
            )
        if commit:
            out["note"] = note
        if audit_warning:
            out["audit_warning"] = "编制已正式提交至 ERP，但本地审计日志追加失败，请联系管理员排查。"
        return out

    normalized_args = dict(args)
    normalized_args["database"] = db
    try:
        return run_two_phase_transition(
            spec,
            args=normalized_args,
            caller=caller,
            validate_fn=_validate,
            fetch_state_fn=_fetch_state,
            build_digest_payload_fn=_build_digest,
            exec_fn=_exec,
            format_result_fn=_format_result,
            ensure_session_fn=es_fn,
            audit_record_fn=_audit_record,
            now_ts=now_ts,
        )
    except AdapterError as exc:
        raise _sanitize_error(exc, f"物料需求计划编制失败（{exc.code}）。") from exc


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "erp_mrp_compile_list",
                "action": "erp_mrp_compile_list",
                "lock": "erp_read",
                "description": (
                    "只读查询 ERP 010604 物料需求计划待编制清单（默认查询已审核订单计划），"
                    "返回 BOM 完备性、已有需求明细条数及调用者在各账套的 010604 菜单权限。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "db": {
                            "type": "string",
                            "enum": list(ALLOWED_DATABASES),
                            "description": "可选目标账套；省略时查询当前账号已绑定的全部账套。",
                        },
                        "status": {
                            "type": "string",
                            "enum": ["pending", "compiled", "all"],
                            "default": "pending",
                            "description": "筛选状态：pending（已审核待编制，默认）、compiled（已编制）或 all。",
                        },
                        "order_no": {
                            "type": "string",
                            "description": "可选按精确订单号筛选。",
                        },
                        "item_no": {
                            "type": "string",
                            "description": "可选按精确产品编号筛选。",
                        },
                        "since": {
                            "type": "string",
                            "description": "可选交货日期起（YYYY-MM-DD，含当天）。",
                        },
                        "until": {
                            "type": "string",
                            "description": "可选交货日期止（YYYY-MM-DD，含当天）。",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_LIST_LIMIT,
                            "default": DEFAULT_LIST_LIMIT,
                            "description": "每个账套最多返回条数（1~100，默认 50）。",
                        },
                    },
                },
            },
            {
                "name": "erp_mrp_compile",
                "action": "erp_mrp_compile",
                "lock": "erp_mrp_compile",
                "dry_run_when": {"commit": False},
                "description": (
                    "ERP 010604 物料需求计划批量编制（双阶段安全闸门）："
                    "将指定单个账套内「已审核」的订单产品按当前多层 BOM（含损耗率）展开写入新计划明细，"
                    "并原子更新订单计划状态为「已编制」。"
                    "必须先以 commit=false 干跑预演并向用户展示展开清单，待用户下一轮私聊明确确认后再带 preview_token 与 note 执行 commit=true。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["db", "items", "commit"],
                    "properties": {
                        "db": {
                            "type": "string",
                            "enum": list(ALLOWED_DATABASES),
                            "description": "目标账套（必填，不可跨账套混批）。",
                        },
                        "items": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": MAX_BATCH_SIZE,
                            "description": "待编制订单产品数组（1~20 条不重复的 {order_no, item_no}）。",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["order_no", "item_no"],
                                "properties": {
                                    "order_no": {
                                        "type": "string",
                                        "description": "订单号（不超过 20 GBK 字节）。",
                                    },
                                    "item_no": {
                                        "type": "string",
                                        "description": "产品编号（不超过 40 GBK 字节）。",
                                    },
                                },
                            },
                        },
                        "commit": {
                            "type": "boolean",
                            "description": "false=干跑预演并回滚，返回 preview_token；true=正式提交（仅私聊、需新回合）。",
                        },
                        "preview_token": {
                            "type": "string",
                            "description": "commit=true 时必填，由上一轮 commit=false 返回的 pmrp.* 一次性令牌（300 秒有效）。",
                        },
                        "note": {
                            "type": "string",
                            "description": "commit=true 时必填，单行审批说明（4 个字以上，最多 200 GBK 字节）。",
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
    if action in ("erp_mrp_compile_list", "list"):
        return handle_mrp_compile_list(raw_args, raw_caller, query_fn=query_fn)
    if action in ("erp_mrp_compile", "compile"):
        return handle_mrp_compile(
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
