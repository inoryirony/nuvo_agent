"""Shared cross-session atomic delivery-note NO ledger (tool-gateway exec adapter).

Eliminates duplicate delivery-note numbers across isolated DM and group lanes by
backing all number allocations (`NO:{N|H|M}{YY}{SEQ5}`) in a single SQLite DB
configured via `NUVO_DELIVERY_LEDGER_DB`.

Tools:
- delivery_note_reserve        atomically allocate 1..20 sequential numbers
- delivery_note_record         mark reserved numbers printed or register external numbers
- delivery_note_void           permanently void a number (never decrements counter)
- delivery_note_ledger_status  read-only series next numbers + recent ledger entries
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

SERVICE_NAME = "delivery_ledger"
LOCK_NAME = "delivery_ledger"
ENV_DB_PATH = "NUVO_DELIVERY_LEDGER_DB"

TZ_CN = timezone(timedelta(hours=8))
MAX_RESERVE_COUNT = 20
DEFAULT_STATUS_LIMIT = 25
MAX_STATUS_LIMIT = 100

COMPANIES: dict[str, dict[str, str]] = {
    "N": {"code": "N", "name": "罗孚", "title": "杭州罗孚音响有限公司"},
    "H": {"code": "H", "name": "杭咖", "title": "杭咖智能制造（杭州）有限公司"},
    "M": {"code": "M", "name": "迈旭", "title": "迈旭电子科技（泰国）有限公司"},
}

COMPANY_ALIASES: dict[str, str] = {
    "n": "N",
    "罗孚": "N",
    "杭州罗孚": "N",
    "杭州罗孚音响有限公司": "N",
    "nuvo": "N",
    "h": "H",
    "杭咖": "H",
    "杭州杭咖": "H",
    "杭咖智能制造（杭州）有限公司": "H",
    "杭咖智能制造(杭州)有限公司": "H",
    "hangka": "H",
    "m": "M",
    "迈旭": "M",
    "迈旭电子科技（泰国）有限公司": "M",
    "迈旭电子科技(泰国)有限公司": "M",
    "maxu": "M",
}

_CANON_NO_RE = re.compile(r"^(?:NO[:：]?|№)?\s*([NHM])?(\d{2})(\d{5})$", re.IGNORECASE)


def _now_cn() -> datetime:
    return datetime.now(TZ_CN)


def _now_iso() -> str:
    return _now_cn().strftime("%Y-%m-%d %H:%M:%S")


def _today_cn() -> str:
    return _now_cn().strftime("%Y-%m-%d")


def _resolve_db_path() -> Path:
    raw = str(os.environ.get(ENV_DB_PATH) or "").strip()
    if not raw:
        raise AdapterError(
            "CONFIG_ERROR",
            f"未配置共享送货单台账环境变量 {ENV_DB_PATH}，拒绝回退到各会话隔离文件。",
        )
    path = Path(raw)
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    return path


def resolve_company_code(raw: Any) -> str:
    text = str(raw if raw is not None else "").strip()
    if not text:
        return "N"
    code = COMPANY_ALIASES.get(text.lower()) or COMPANY_ALIASES.get(text)
    if not code:
        raise AdapterError(
            "INVALID_COMPANY",
            f"不支持的公司抬头 {text!r}，仅支持：罗孚(N)、杭咖(H)、迈旭(M)。",
        )
    return code


def resolve_year_2d(raw: Any) -> int:
    if raw is None or str(raw).strip() == "":
        return _now_cn().year % 100
    text = str(raw).strip()
    if not text.isdigit():
        raise AdapterError("INVALID_YEAR", f"年份必须是两位或四位数字：{raw!r}")
    val = int(text)
    if 2000 <= val <= 2099:
        return val % 100
    if 0 <= val <= 99:
        return val
    raise AdapterError("INVALID_YEAR", f"年份超出合理范围：{raw!r}")


def format_no(company_code: str, year_2d: int, seq: int) -> str:
    if seq < 1 or seq > 99999:
        raise AdapterError("SEQ_OVERFLOW", f"流水号超出 5 位上限：{seq}")
    return f"NO:{company_code}{year_2d:02d}{seq:05d}"


def parse_no(raw: Any, *, default_company: str = "N") -> tuple[str, int, int, str]:
    text = str(raw or "").strip()
    match = _CANON_NO_RE.match(text)
    if not match:
        raise AdapterError(
            "INVALID_NO",
            f"送货单号格式无效：{raw!r}（预期如 NO:N2600015、NO:H2600002 或旧格式 NO2600014）。",
        )
    code = (match.group(1) or default_company).upper()
    if code not in COMPANIES:
        raise AdapterError("INVALID_COMPANY", f"不支持的公司前缀：{code!r}")
    year_2d = int(match.group(2))
    seq = int(match.group(3))
    if seq < 1:
        raise AdapterError("INVALID_NO", f"送货单流水号必须 >= 1：{raw!r}")
    return code, year_2d, seq, format_no(code, year_2d, seq)


def _clean_text(val: Any, *, max_len: int = 500) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        text = ",".join(str(x).strip() for x in val if str(x).strip())
    else:
        text = str(val).strip()
    text = re.sub(r"[\r\n\t]+", " ", text)
    return text[:max_len]


def _caller_meta(caller: dict[str, Any]) -> tuple[str, str, str]:
    contact_id = _clean_text(
        caller.get("user_id") or caller.get("sender_id") or caller.get("id"),
        max_len=128,
    )
    caller_name = _clean_text(
        caller.get("name") or caller.get("display_name") or caller.get("sender_name"),
        max_len=64,
    )
    chat_type = _clean_text(caller.get("chat_type") or caller.get("conversation_type"), max_len=32)
    return contact_id, caller_name, chat_type


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS delivery_note_counters (
            company_code TEXT NOT NULL,
            year_2d INTEGER NOT NULL,
            last_seq INTEGER NOT NULL CHECK (last_seq >= 0),
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_code, year_2d)
        );

        CREATE TABLE IF NOT EXISTS delivery_note_log (
            no TEXT PRIMARY KEY,
            company_code TEXT NOT NULL,
            year_2d INTEGER NOT NULL,
            seq INTEGER NOT NULL CHECK (seq >= 1),
            status TEXT NOT NULL CHECK (status IN ('reserved', 'printed', 'voided')),
            supplier TEXT NOT NULL DEFAULT '',
            purchase_orders TEXT NOT NULL DEFAULT '',
            doc_date TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            printed_by TEXT NOT NULL DEFAULT '',
            contact_id TEXT NOT NULL DEFAULT '',
            chat_type TEXT NOT NULL DEFAULT '',
            printer TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            source_no TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (company_code, year_2d, seq)
        );

        CREATE INDEX IF NOT EXISTS idx_delivery_note_log_series
            ON delivery_note_log (company_code, year_2d, seq DESC);

        CREATE TABLE IF NOT EXISTS delivery_note_reserve_keys (
            idempotency_key TEXT PRIMARY KEY,
            company_code TEXT NOT NULL,
            year_2d INTEGER NOT NULL,
            numbers_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )


@contextmanager
def _connect(db_path: Path | None = None) -> Generator[sqlite3.Connection]:
    target = db_path if db_path is not None else _resolve_db_path()
    conn = sqlite3.connect(str(target), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        for attempt in range(20):
            try:
                mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                if mode != "wal":
                    conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA foreign_keys=ON")
                _init_schema(conn)
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 19:
                    raise
                time.sleep(0.05 * (attempt + 1))
        yield conn
    finally:
        conn.close()


def _get_last_seq(conn: sqlite3.Connection, company_code: str, year_2d: int) -> int:
    row = conn.execute(
        "SELECT last_seq FROM delivery_note_counters WHERE company_code = ? AND year_2d = ?",
        (company_code, year_2d),
    ).fetchone()
    ctr_seq = int(row["last_seq"]) if row else 0
    max_row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM delivery_note_log WHERE company_code = ? AND year_2d = ?",
        (company_code, year_2d),
    ).fetchone()
    log_seq = int(max_row["max_seq"]) if max_row else 0
    return max(ctr_seq, log_seq)


def _bump_counter(conn: sqlite3.Connection, company_code: str, year_2d: int, seq: int, now: str) -> None:
    current = _get_last_seq(conn, company_code, year_2d)
    new_val = max(current, seq)
    conn.execute(
        """
        INSERT INTO delivery_note_counters (company_code, year_2d, last_seq, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(company_code, year_2d) DO UPDATE SET
            last_seq = MAX(delivery_note_counters.last_seq, excluded.last_seq),
            updated_at = excluded.updated_at
        """,
        (company_code, year_2d, new_val, now),
    )


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "no": row["no"],
        "company_code": row["company_code"],
        "company": COMPANIES.get(row["company_code"], {}).get("name", row["company_code"]),
        "year_2d": int(row["year_2d"]),
        "seq": int(row["seq"]),
        "status": row["status"],
        "supplier": row["supplier"],
        "purchase_orders": row["purchase_orders"],
        "doc_date": row["doc_date"],
        "summary": row["summary"],
        "printed_by": row["printed_by"],
        "chat_type": row["chat_type"],
        "printer": row["printer"],
        "note": row["note"],
        "source_no": row["source_no"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _series_snapshot(conn: sqlite3.Connection, year_2d: int) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for code, meta in COMPANIES.items():
        last_seq = _get_last_seq(conn, code, year_2d)
        next_seq = last_seq + 1
        out[code] = {
            "company": meta["name"],
            "title": meta["title"],
            "year_2d": year_2d,
            "last_seq": last_seq,
            "next_seq": next_seq,
            "next_no": format_no(code, year_2d, next_seq) if next_seq <= 99999 else "",
        }
    return out


def handle_reserve(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    db_path: Path | None = None,
) -> dict[str, Any]:
    company_code = resolve_company_code(args.get("company"))
    year_2d = resolve_year_2d(args.get("year"))
    raw_count = args.get("count", 1)
    if isinstance(raw_count, bool) or not isinstance(raw_count, int):
        raise AdapterError("INVALID_COUNT", f"count 必须是 1..{MAX_RESERVE_COUNT} 的整数：{raw_count!r}")
    if raw_count < 1 or raw_count > MAX_RESERVE_COUNT:
        raise AdapterError("INVALID_COUNT", f"count 必须在 1..{MAX_RESERVE_COUNT} 之间：{raw_count}")

    contact_id, caller_name, chat_type = _caller_meta(caller)
    supplier = _clean_text(args.get("supplier"), max_len=200)
    purchase_orders = _clean_text(args.get("purchase_orders"), max_len=300)
    doc_date = _clean_text(args.get("doc_date"), max_len=32) or _today_cn()
    summary = _clean_text(args.get("summary"), max_len=400)
    printed_by = _clean_text(args.get("printed_by"), max_len=64) or caller_name
    printer = _clean_text(args.get("printer"), max_len=160)
    note = _clean_text(args.get("note"), max_len=400)
    idempotency_key = _clean_text(args.get("idempotency_key"), max_len=128)
    now = _now_iso()

    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if idempotency_key:
                existing_key = conn.execute(
                    "SELECT company_code, year_2d, numbers_json FROM delivery_note_reserve_keys WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing_key:
                    numbers = json.loads(existing_key["numbers_json"])
                    series = _series_snapshot(conn, int(existing_key["year_2d"]))
                    conn.execute("COMMIT")
                    return {
                        "ok": True,
                        "reused": True,
                        "company_code": existing_key["company_code"],
                        "company": COMPANIES[existing_key["company_code"]]["name"],
                        "numbers": numbers,
                        "first_no": numbers[0],
                        "last_no": numbers[-1],
                        "next_no_preview": series[existing_key["company_code"]]["next_no"],
                        "doc_date": doc_date,
                    }

            last_seq = _get_last_seq(conn, company_code, year_2d)
            if last_seq + raw_count > 99999:
                raise AdapterError("SEQ_OVERFLOW", f"当年 {company_code} 系列流水号即将超过 99999。")

            numbers: list[str] = []
            for offset in range(1, raw_count + 1):
                seq = last_seq + offset
                no = format_no(company_code, year_2d, seq)
                conn.execute(
                    """
                    INSERT INTO delivery_note_log (
                        no, company_code, year_2d, seq, status,
                        supplier, purchase_orders, doc_date, summary,
                        printed_by, contact_id, chat_type, printer, note,
                        source_no, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'reserved', ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                    """,
                    (
                        no,
                        company_code,
                        year_2d,
                        seq,
                        supplier,
                        purchase_orders,
                        doc_date,
                        summary,
                        printed_by,
                        contact_id,
                        chat_type,
                        printer,
                        note,
                        now,
                        now,
                    ),
                )
                numbers.append(no)

            _bump_counter(conn, company_code, year_2d, last_seq + raw_count, now)
            if idempotency_key:
                conn.execute(
                    """
                    INSERT INTO delivery_note_reserve_keys (
                        idempotency_key, company_code, year_2d, numbers_json, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (idempotency_key, company_code, year_2d, json.dumps(numbers, ensure_ascii=False), now),
                )
            series = _series_snapshot(conn, year_2d)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return {
        "ok": True,
        "reused": False,
        "company_code": company_code,
        "company": COMPANIES[company_code]["name"],
        "title": COMPANIES[company_code]["title"],
        "numbers": numbers,
        "first_no": numbers[0],
        "last_no": numbers[-1],
        "next_no_preview": series[company_code]["next_no"],
        "doc_date": doc_date,
    }


def handle_record(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    db_path: Path | None = None,
) -> dict[str, Any]:
    raw_numbers = args.get("numbers")
    if isinstance(raw_numbers, str):
        raw_list = [raw_numbers]
    elif isinstance(raw_numbers, list) and raw_numbers:
        raw_list = [str(x) for x in raw_numbers]
    elif args.get("no"):
        raw_list = [str(args.get("no"))]
    else:
        raise AdapterError("INVALID_REQUEST", "必须提供 no 或非空 numbers 列表。")
    if len(raw_list) > MAX_RESERVE_COUNT:
        raise AdapterError("INVALID_COUNT", f"单次最多登记 {MAX_RESERVE_COUNT} 个单号。")

    default_company = resolve_company_code(args.get("company"))
    contact_id, caller_name, chat_type = _caller_meta(caller)
    supplier = _clean_text(args.get("supplier"), max_len=200)
    purchase_orders = _clean_text(args.get("purchase_orders"), max_len=300)
    doc_date = _clean_text(args.get("doc_date"), max_len=32)
    summary = _clean_text(args.get("summary"), max_len=400)
    printed_by = _clean_text(args.get("printed_by"), max_len=64) or caller_name
    printer = _clean_text(args.get("printer"), max_len=160)
    note = _clean_text(args.get("note"), max_len=400)
    now = _now_iso()

    parsed = [(raw_no, *parse_no(raw_no, default_company=default_company)) for raw_no in raw_list]
    recorded: list[dict[str, Any]] = []

    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for raw_no, code, year_2d, seq, canon_no in parsed:
                existing = conn.execute(
                    "SELECT * FROM delivery_note_log WHERE no = ?",
                    (canon_no,),
                ).fetchone()
                if existing:
                    if existing["status"] == "voided":
                        raise AdapterError(
                            "NUMBER_VOIDED",
                            f"单号 {canon_no} 已作废，不允许重新登记为已打印。",
                        )
                    conn.execute(
                        """
                        UPDATE delivery_note_log SET
                            status = 'printed',
                            supplier = CASE WHEN ? != '' THEN ? ELSE supplier END,
                            purchase_orders = CASE WHEN ? != '' THEN ? ELSE purchase_orders END,
                            doc_date = CASE WHEN ? != '' THEN ? ELSE doc_date END,
                            summary = CASE WHEN ? != '' THEN ? ELSE summary END,
                            printed_by = CASE WHEN ? != '' THEN ? ELSE printed_by END,
                            printer = CASE WHEN ? != '' THEN ? ELSE printer END,
                            note = CASE WHEN ? != '' THEN ? ELSE note END,
                            updated_at = ?
                        WHERE no = ?
                        """,
                        (
                            supplier,
                            supplier,
                            purchase_orders,
                            purchase_orders,
                            doc_date,
                            doc_date,
                            summary,
                            summary,
                            printed_by,
                            printed_by,
                            printer,
                            printer,
                            note,
                            note,
                            now,
                            canon_no,
                        ),
                    )
                    action = "updated"
                else:
                    conn.execute(
                        """
                        INSERT INTO delivery_note_log (
                            no, company_code, year_2d, seq, status,
                            supplier, purchase_orders, doc_date, summary,
                            printed_by, contact_id, chat_type, printer, note,
                            source_no, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'printed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            canon_no,
                            code,
                            year_2d,
                            seq,
                            supplier,
                            purchase_orders,
                            doc_date or _today_cn(),
                            summary,
                            printed_by,
                            contact_id,
                            chat_type,
                            printer,
                            note,
                            _clean_text(raw_no, max_len=64),
                            now,
                            now,
                        ),
                    )
                    action = "registered_external"
                _bump_counter(conn, code, year_2d, seq, now)
                row = conn.execute("SELECT * FROM delivery_note_log WHERE no = ?", (canon_no,)).fetchone()
                item = _row_to_dict(row)
                item["record_action"] = action
                recorded.append(item)

            years = {y for _, _, y, _, _ in parsed}
            series = {f"20{y:02d}": _series_snapshot(conn, y) for y in sorted(years)}
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return {
        "ok": True,
        "recorded": recorded,
        "series": series,
    }


def handle_void(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    db_path: Path | None = None,
) -> dict[str, Any]:
    raw_no = args.get("no")
    reason = _clean_text(args.get("reason"), max_len=300)
    if not raw_no:
        raise AdapterError("INVALID_REQUEST", "必须提供要作废的单号 no。")
    if not reason:
        raise AdapterError("INVALID_REQUEST", "作废必须填写原因 reason（不可留空）。")
    default_company = resolve_company_code(args.get("company"))
    code, year_2d, seq, canon_no = parse_no(raw_no, default_company=default_company)
    contact_id, caller_name, chat_type = _caller_meta(caller)
    now = _now_iso()

    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute("SELECT * FROM delivery_note_log WHERE no = ?", (canon_no,)).fetchone()
            if existing:
                old_note = str(existing["note"] or "").strip()
                merged_note = f"{old_note} | 作废：{reason}" if old_note else f"作废：{reason}"
                conn.execute(
                    "UPDATE delivery_note_log SET status = 'voided', note = ?, updated_at = ? WHERE no = ?",
                    (merged_note[:400], now, canon_no),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO delivery_note_log (
                        no, company_code, year_2d, seq, status,
                        supplier, purchase_orders, doc_date, summary,
                        printed_by, contact_id, chat_type, printer, note,
                        source_no, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'voided', '', '', ?, '', ?, ?, ?, '', ?, ?, ?, ?)
                    """,
                    (
                        canon_no,
                        code,
                        year_2d,
                        seq,
                        _today_cn(),
                        caller_name,
                        contact_id,
                        chat_type,
                        f"作废：{reason}",
                        _clean_text(raw_no, max_len=64),
                        now,
                        now,
                    ),
                )
            _bump_counter(conn, code, year_2d, seq, now)
            row = conn.execute("SELECT * FROM delivery_note_log WHERE no = ?", (canon_no,)).fetchone()
            series = _series_snapshot(conn, year_2d)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return {
        "ok": True,
        "voided": _row_to_dict(row),
        "next_no_preview": series[code]["next_no"],
    }


def handle_status(
    args: dict[str, Any],
    _caller: dict[str, Any],
    *,
    db_path: Path | None = None,
) -> dict[str, Any]:
    year_2d = resolve_year_2d(args.get("year"))
    company_raw = args.get("company")
    company_code = resolve_company_code(company_raw) if company_raw not in (None, "") else ""
    search = _clean_text(args.get("search"), max_len=100)
    raw_limit = args.get("limit", DEFAULT_STATUS_LIMIT)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
        limit = DEFAULT_STATUS_LIMIT
    else:
        limit = max(1, min(raw_limit, MAX_STATUS_LIMIT))

    clauses = ["year_2d = ?"]
    params: list[Any] = [year_2d]
    if company_code:
        clauses.append("company_code = ?")
        params.append(company_code)
    if search:
        like = f"%{search}%"
        clauses.append("(no LIKE ? OR supplier LIKE ? OR purchase_orders LIKE ? OR printed_by LIKE ? OR note LIKE ?)")
        params.extend([like, like, like, like, like])
    where_sql = " AND ".join(clauses)

    with _connect(db_path) as conn:
        series = _series_snapshot(conn, year_2d)
        rows = conn.execute(
            f"""
            SELECT * FROM delivery_note_log
            WHERE {where_sql}
            ORDER BY updated_at DESC, seq DESC
            LIMIT ?
            """,
            (*params, limit),
        ).fetchall()

    return {
        "ok": True,
        "year": f"20{year_2d:02d}",
        "series": series,
        "count": len(rows),
        "rows": [_row_to_dict(r) for r in rows],
    }


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "delivery_note_reserve",
                "action": "delivery_note_reserve",
                "lock": LOCK_NAME,
                "description": (
                    "全公司跨会话（私聊+群聊共用）原子领取送货单 NO 单号，彻底避免重号。"
                    "开罗孚(N)/杭咖(H)/迈旭(M)送货单前必须先调用本工具占号（明细超过10行需多张表时传 count），"
                    "严禁再读写各自会话本地的送货单_单号台账.json。"
                    "打印完成后调用 delivery_note_record 补齐打印机和备注；作废调用 delivery_note_void。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "company": {
                            "type": "string",
                            "description": "抬头公司：罗孚(N，默认)、杭咖(H)、迈旭(M)。",
                        },
                        "count": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_RESERVE_COUNT,
                            "description": "连续领取单号张数（默认 1；超10行拆多张时传实际张数）。",
                        },
                        "year": {"type": "string", "description": "可选年份（默认当年）。"},
                        "supplier": {"type": "string", "description": "供应商全称。"},
                        "purchase_orders": {"type": "string", "description": "采购订单号（多单逗号分隔）。"},
                        "doc_date": {"type": "string", "description": "单据日期 YYYY-MM-DD（默认今日）。"},
                        "summary": {"type": "string", "description": "物料/行号/数量摘要。"},
                        "printed_by": {"type": "string", "description": "经办人姓名（默认取当前会话人）。"},
                        "printer": {"type": "string", "description": "目标打印机名称。"},
                        "note": {"type": "string", "description": "备注。"},
                        "idempotency_key": {
                            "type": "string",
                            "description": "可选幂等键（同键重试返回原单号不重复消耗）。",
                        },
                    },
                },
            },
            {
                "name": "delivery_note_record",
                "action": "delivery_note_record",
                "lock": LOCK_NAME,
                "description": (
                    "将已领取的送货单号标记为已打印（补齐供应商/采购单/打印机/摘要），"
                    "或把采购部/仓库外部手动用掉的单号补登进全公司台账，确保后续自动发号自动跳过不撞号。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "no": {"type": "string", "description": "单个单号，如 NO:N2600015 或 NO2600015。"},
                        "numbers": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "批量单号列表。",
                        },
                        "company": {"type": "string", "description": "无字母前缀旧号时的公司（默认罗孚/N）。"},
                        "supplier": {"type": "string"},
                        "purchase_orders": {"type": "string"},
                        "doc_date": {"type": "string"},
                        "summary": {"type": "string"},
                        "printed_by": {"type": "string"},
                        "printer": {"type": "string"},
                        "note": {"type": "string"},
                    },
                },
            },
            {
                "name": "delivery_note_void",
                "action": "delivery_note_void",
                "lock": LOCK_NAME,
                "description": "将已发出或重号/跳号的送货单号标记为作废（永不回退流水号，防止被复用）。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["no", "reason"],
                    "properties": {
                        "no": {"type": "string", "description": "要作废的单号。"},
                        "reason": {"type": "string", "description": "必填作废原因。"},
                        "company": {"type": "string", "description": "无字母前缀旧号时的公司（默认罗孚/N）。"},
                    },
                },
            },
            {
                "name": "delivery_note_ledger_status",
                "action": "delivery_note_ledger_status",
                "lock": LOCK_NAME,
                "description": "只读查询全公司共享送货单台账：返回罗孚(N)/杭咖(H)/迈旭(M)当前已用最大号、下一可用号及最近记录。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "company": {"type": "string", "description": "可选过滤公司：N/H/M 或中文名。"},
                        "year": {"type": "string", "description": "可选年份（默认当年）。"},
                        "search": {"type": "string", "description": "按单号、供应商、订单号、经办人模糊检索。"},
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_STATUS_LIMIT,
                            "description": "返回最近条数（默认 25，最大 100）。",
                        },
                    },
                },
            },
        ]
    }


_HANDLERS = {
    "delivery_note_reserve": handle_reserve,
    "delivery_note_record": handle_record,
    "delivery_note_void": handle_void,
    "delivery_note_ledger_status": handle_status,
}


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    tool = str(req.get("tool") or req.get("action") or "").strip()
    if tool.startswith(f"mcp__{SERVICE_NAME}__"):
        tool = tool[len(f"mcp__{SERVICE_NAME}__") :]
    handler = _HANDLERS.get(tool)
    if handler is None:
        raise AdapterError("UNKNOWN_TOOL", f"未知工具：{tool!r}")
    args = req.get("arguments")
    if args is None:
        args = req.get("args") or {}
    if not isinstance(args, dict):
        raise AdapterError("INVALID_REQUEST", "arguments 必须为 JSON 对象。")
    caller = req.get("caller") or {}
    if not isinstance(caller, dict):
        raise AdapterError("INVALID_REQUEST", "caller 必须为 JSON 对象。")
    return handler(args, caller)


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
