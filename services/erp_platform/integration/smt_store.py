r"""Minimal SQLite state store for SMT barcode scanning (D:\work\erp-state\smt.sqlite3).

Strict boundary: NEVER duplicates ERP master/order/inventory tables.
Stores lightweight operational artifacts absent from SKSoft ERP:
  1) barcode_map        — scan-to-learn supplier barcode / part-no -> ERP item_no
  2) smt_exceptions     — the 4 PPT acceptance exception ledgers (no_po / short_over / qc_reject / loc_or_label)
  3) qms_precheck_cache — QMS records inspected before dock arrival (bridges real IQC-first workflow)
  4) scan_audit_log     — local PDA action log + offline client_tx_id idempotency guard
  5) smt_pda_iqc_flow   — 2-PDA Warehouse <-> Quality Dept handoff & IQC log
  6) outbox_events      — persistent notification outbox with lease & backoff retry
  7) seq_counters       — atomic local sequence counters (e.g. DRILL-MMDD-NNN)
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import os
import sqlite3
import sys
import time
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from typing import Any


def _safe_float(val: Any, default: float = 0.0) -> float:
    import math

    try:
        s = str(val if val is not None else "").strip()
        if not s:
            return default
        num = float(s)
        return num if math.isfinite(num) else default
    except (ValueError, TypeError):
        return default


def _default_db_path() -> str:
    env = os.environ.get("SMT_STATE_DB", "").strip()
    if env:
        return env
    if sys.platform == "win32":
        return r"D:\work\erp-state\smt.sqlite3"
    return os.path.join(os.path.expanduser("~"), ".nuvo-erp-state", "smt.sqlite3")


DEFAULT_DB_PATH = _default_db_path()

EXCEPTION_TYPES = {
    "no_po": "无单到货",
    "short_over": "超短装",
    "qc_reject": "不合格退货",
    "loc_or_label": "货位/标签异常",
}

DEFAULT_QMS_SYNC_LEASE_SEC = 120.0


def _now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def norm_code(raw: str) -> str:
    return "".join((raw or "").strip().split()).upper()


def derive_qms_sync_status(qms_sync: dict[str, Any] | None) -> str:
    """Derive indexed status string from a qms_sync payload dict."""
    if not isinstance(qms_sync, dict) or not qms_sync:
        return ""
    st = str(qms_sync.get("status") or "").strip().lower()
    if st in ("pending", "synced", "skipped", "failed"):
        return st
    if qms_sync.get("synced") is True:
        return "synced"
    if qms_sync.get("reason") == "inspector_not_in_pilot":
        return "skipped"
    return "failed"


def _escape_like_prefix(prefix: str) -> str:
    return (prefix or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_iso_epoch(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = _dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.timestamp()


class SmtStore:
    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self, *, immediate: bool = False):
        conn = sqlite3.connect(
            self.db_path,
            timeout=5.0,
            isolation_level=None if immediate else "",
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if immediate:
                conn.execute("COMMIT")
            else:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        """Run multiple store operations atomically inside one BEGIN IMMEDIATE transaction."""
        with self._conn(immediate=True) as conn:
            yield conn

    @contextmanager
    def _use_conn(self, conn: sqlite3.Connection | None = None, *, immediate: bool = False):
        if conn is not None:
            yield conn
            return
        with self._conn(immediate=immediate) as own:
            yield own

    def _init_schema(self) -> None:
        with self._conn() as conn:
            if self.db_path != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS barcode_map (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    raw_code TEXT NOT NULL,
                    norm_code TEXT NOT NULL UNIQUE,
                    code_type TEXT NOT NULL DEFAULT 'supplier_barcode',
                    item_no TEXT NOT NULL,
                    item_name TEXT NOT NULL DEFAULT '',
                    supplier_no TEXT NOT NULL DEFAULT '',
                    supplier_name TEXT NOT NULL DEFAULT '',
                    supplier_part_no TEXT NOT NULL DEFAULT '',
                    default_qty REAL NOT NULL DEFAULT 0,
                    hit_count INTEGER NOT NULL DEFAULT 1,
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bm_item ON barcode_map(item_no);
                CREATE INDEX IF NOT EXISTS idx_bm_spn ON barcode_map(supplier_part_no);

                CREATE TABLE IF NOT EXISTS smt_exceptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ex_type TEXT NOT NULL,
                    item_no TEXT NOT NULL DEFAULT '',
                    item_name TEXT NOT NULL DEFAULT '',
                    po_no TEXT NOT NULL DEFAULT '',
                    accept_no TEXT NOT NULL DEFAULT '',
                    delivery_no TEXT NOT NULL DEFAULT '',
                    supplier_name TEXT NOT NULL DEFAULT '',
                    buyer TEXT NOT NULL DEFAULT '',
                    followup_po TEXT NOT NULL DEFAULT '',
                    expected_qty REAL NOT NULL DEFAULT 0,
                    actual_qty REAL NOT NULL DEFAULT 0,
                    detail TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    operator_bh TEXT NOT NULL DEFAULT '',
                    dedup_key TEXT UNIQUE,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT NOT NULL DEFAULT '',
                    resolved_by TEXT NOT NULL DEFAULT '',
                    resolve_note TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_ex_status_type ON smt_exceptions(status, ex_type);

                CREATE TABLE IF NOT EXISTS qms_precheck_cache (
                    qms_record_no TEXT PRIMARY KEY,
                    item_no TEXT NOT NULL,
                    item_name TEXT NOT NULL DEFAULT '',
                    supplier_name TEXT NOT NULL DEFAULT '',
                    delivery_no TEXT NOT NULL DEFAULT '',
                    inspect_date TEXT NOT NULL DEFAULT '',
                    qty REAL NOT NULL DEFAULT 0,
                    pass_qty REAL NOT NULL DEFAULT 0,
                    reject_qty REAL NOT NULL DEFAULT 0,
                    qc_result TEXT NOT NULL DEFAULT '',
                    handle_note TEXT NOT NULL DEFAULT '',
                    inspector TEXT NOT NULL DEFAULT '',
                    synced_accept_no TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_qpc_item ON qms_precheck_cache(item_no, inspect_date);

                CREATE TABLE IF NOT EXISTS scan_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_tx_id TEXT UNIQUE,
                    action TEXT NOT NULL,
                    operator_bh TEXT NOT NULL DEFAULT '',
                    erp_mode TEXT NOT NULL DEFAULT 'dry_run',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    result_ok INTEGER NOT NULL DEFAULT 1,
                    result_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS smt_pda_iqc_flow (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    accept_no TEXT NOT NULL,
                    record INTEGER NOT NULL DEFAULT 1,
                    stock_no TEXT NOT NULL DEFAULT '',
                    stock_xh INTEGER NOT NULL DEFAULT 0,
                    item_no TEXT NOT NULL,
                    item_name TEXT NOT NULL DEFAULT '',
                    item_spec TEXT NOT NULL DEFAULT '',
                    client_no TEXT NOT NULL DEFAULT '',
                    supplier_name TEXT NOT NULL DEFAULT '',
                    delivery_no TEXT NOT NULL DEFAULT '',
                    qty REAL NOT NULL DEFAULT 0,
                    location TEXT NOT NULL DEFAULT '',
                    stage TEXT NOT NULL DEFAULT 'pending_iqc',
                    erp_mode TEXT NOT NULL DEFAULT 'dry_run',
                    received_by TEXT NOT NULL DEFAULT '',
                    received_at TEXT NOT NULL DEFAULT '',
                    qc_result TEXT NOT NULL DEFAULT '',
                    qc_inspector TEXT NOT NULL DEFAULT '',
                    qc_note TEXT NOT NULL DEFAULT '',
                    qc_at TEXT NOT NULL DEFAULT '',
                    disposition TEXT NOT NULL DEFAULT '',
                    qms_sync_json TEXT NOT NULL DEFAULT '',
                    qms_sync_status TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    UNIQUE(accept_no, record, erp_mode)
                );
                CREATE INDEX IF NOT EXISTS idx_iqc_flow_stage ON smt_pda_iqc_flow(erp_mode, stage, updated_at);
                CREATE INDEX IF NOT EXISTS idx_iqc_flow_item ON smt_pda_iqc_flow(item_no, delivery_no);

                CREATE TABLE IF NOT EXISTS seq_counters (
                    name TEXT PRIMARY KEY,
                    value INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS outbox_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_key TEXT UNIQUE,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5,
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    lease_owner TEXT NOT NULL DEFAULT '',
                    lease_expires_at REAL NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox_events(status, next_retry_at);
                """
            )
            # Idempotent column migrations for existing SQLite databases
            existing_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(smt_pda_iqc_flow)").fetchall()
            }
            if "client_no" not in existing_cols:
                conn.execute("ALTER TABLE smt_pda_iqc_flow ADD COLUMN client_no TEXT NOT NULL DEFAULT ''")
            if "qms_sync_json" not in existing_cols:
                conn.execute("ALTER TABLE smt_pda_iqc_flow ADD COLUMN qms_sync_json TEXT NOT NULL DEFAULT ''")
            if "qms_sync_status" not in existing_cols:
                conn.execute("ALTER TABLE smt_pda_iqc_flow ADD COLUMN qms_sync_status TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_iqc_flow_qms_status ON smt_pda_iqc_flow(erp_mode, qms_sync_status)"
            )
            # Backfill qms_sync_status for legacy rows written before the explicit column existed
            legacy_rows = conn.execute(
                "SELECT id, qms_sync_json FROM smt_pda_iqc_flow WHERE qms_sync_status = '' AND qms_sync_json <> ''"
            ).fetchall()
            for lr in legacy_rows:
                try:
                    parsed = json.loads(lr["qms_sync_json"] or "{}")
                except Exception:
                    continue
                st_val = derive_qms_sync_status(parsed if isinstance(parsed, dict) else None)
                if st_val:
                    conn.execute(
                        "UPDATE smt_pda_iqc_flow SET qms_sync_status = ? WHERE id = ?",
                        (st_val, int(lr["id"])),
                    )

            ex_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(smt_exceptions)").fetchall()
            }
            if "buyer" not in ex_cols:
                conn.execute("ALTER TABLE smt_exceptions ADD COLUMN buyer TEXT NOT NULL DEFAULT ''")
            if "followup_po" not in ex_cols:
                conn.execute("ALTER TABLE smt_exceptions ADD COLUMN followup_po TEXT NOT NULL DEFAULT ''")

    # ---- barcode_map (scan-to-learn)
    def find_barcode(self, raw_or_part: str) -> dict[str, Any] | None:
        """Pure read-only lookup (no write side effects on scan)."""
        nc = norm_code(raw_or_part)
        if not nc:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM barcode_map WHERE norm_code = ? OR UPPER(supplier_part_no) = ? ORDER BY hit_count DESC LIMIT 1",
                (nc, nc),
            ).fetchone()
            return dict(row) if row else None

    def learn_barcode(
        self,
        raw_code: str,
        item_no: str,
        item_name: str = "",
        supplier_no: str = "",
        supplier_name: str = "",
        supplier_part_no: str = "",
        default_qty: float = 0.0,
        code_type: str = "supplier_barcode",
        operator_bh: str = "",
    ) -> dict[str, Any]:
        nc = norm_code(raw_code)
        if not nc or not (item_no or "").strip():
            raise ValueError("raw_code and item_no are required")
        now = _now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO barcode_map (
                    raw_code, norm_code, code_type, item_no, item_name,
                    supplier_no, supplier_name, supplier_part_no, default_qty,
                    hit_count, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(norm_code) DO UPDATE SET
                    item_no = excluded.item_no,
                    item_name = COALESCE(NULLIF(excluded.item_name,''), barcode_map.item_name),
                    supplier_no = COALESCE(NULLIF(excluded.supplier_no,''), barcode_map.supplier_no),
                    supplier_name = COALESCE(NULLIF(excluded.supplier_name,''), barcode_map.supplier_name),
                    supplier_part_no = COALESCE(NULLIF(excluded.supplier_part_no,''), barcode_map.supplier_part_no),
                    default_qty = CASE WHEN excluded.default_qty > 0 THEN excluded.default_qty ELSE barcode_map.default_qty END,
                    hit_count = barcode_map.hit_count + 1,
                    updated_at = excluded.updated_at
                """,
                (
                    raw_code.strip(), nc, code_type, item_no.strip(), item_name.strip(),
                    supplier_no.strip(), supplier_name.strip(), supplier_part_no.strip(),
                    float(default_qty or 0), operator_bh.strip(), now, now,
                ),
            )
            row = conn.execute("SELECT * FROM barcode_map WHERE norm_code = ?", (nc,)).fetchone()
            return dict(row)

    def delete_barcode(
        self,
        *,
        barcode_id: int | None = None,
        raw_code: str = "",
    ) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = None
            if barcode_id is not None:
                row = conn.execute("SELECT * FROM barcode_map WHERE id = ?", (int(barcode_id),)).fetchone()
            elif raw_code.strip():
                nc = norm_code(raw_code)
                row = conn.execute(
                    "SELECT * FROM barcode_map WHERE norm_code = ? OR UPPER(supplier_part_no) = ? ORDER BY id DESC LIMIT 1",
                    (nc, nc),
                ).fetchone()
            if not row:
                return None
            rec = dict(row)
            conn.execute("DELETE FROM barcode_map WHERE id = ?", (int(rec["id"]),))
            return rec

    def list_barcodes(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM barcode_map ORDER BY updated_at DESC, hit_count DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---- smt_exceptions (4 PPT exception ledgers)
    @staticmethod
    def _decorate_exception(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d.setdefault("followup_po", "")
        d["ex_type_label"] = EXCEPTION_TYPES.get(d["ex_type"], d["ex_type"])
        return d

    def create_exception(
        self,
        ex_type: str,
        detail: str,
        operator_bh: str = "",
        item_no: str = "",
        item_name: str = "",
        po_no: str = "",
        accept_no: str = "",
        delivery_no: str = "",
        supplier_name: str = "",
        buyer: str = "",
        followup_po: str = "",
        expected_qty: float = 0.0,
        actual_qty: float = 0.0,
        dedup_key: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        if ex_type not in EXCEPTION_TYPES:
            raise ValueError(f"ex_type must be one of {list(EXCEPTION_TYPES)}")
        now = _now_iso()
        dk = (dedup_key or "").strip() or None
        with self._use_conn(conn) as cx:
            cur = cx.execute(
                """
                INSERT INTO smt_exceptions (
                    ex_type, item_no, item_name, po_no, accept_no, delivery_no, supplier_name,
                    buyer, followup_po, expected_qty, actual_qty, detail, status, operator_bh,
                    dedup_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
                ON CONFLICT(dedup_key) DO NOTHING
                """,
                (
                    ex_type, item_no.strip(), item_name.strip(), po_no.strip(), accept_no.strip(),
                    delivery_no.strip(), supplier_name.strip(), buyer.strip(), followup_po.strip(),
                    float(expected_qty or 0), float(actual_qty or 0), detail.strip(),
                    operator_bh.strip(), dk, now,
                ),
            )
            if cur.rowcount == 0 and dk:
                row = cx.execute("SELECT * FROM smt_exceptions WHERE dedup_key = ?", (dk,)).fetchone()
            else:
                row = cx.execute("SELECT * FROM smt_exceptions WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._decorate_exception(row)

    def list_exceptions(self, status: str | None = None, ex_type: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if ex_type:
            clauses.append("ex_type = ?")
            params.append(ex_type)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(int(limit))
        with self._conn() as conn:
            rows = conn.execute(f"SELECT * FROM smt_exceptions {where} ORDER BY id DESC LIMIT ?", params).fetchall()
            return [self._decorate_exception(r) for r in rows]

    def update_exception(
        self,
        ex_id: int,
        *,
        buyer: str | None = None,
        followup_po: str | None = None,
        resolve_note: str | None = None,
        resolved_by: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = []
        if buyer is not None:
            sets.append("buyer = ?")
            params.append(buyer.strip())
        if followup_po is not None:
            sets.append("followup_po = ?")
            params.append(followup_po.strip())
        if resolve_note is not None:
            sets.append("resolve_note = ?")
            params.append(resolve_note.strip())
        if status is not None:
            st = status.strip().lower()
            if st not in ("open", "resolved"):
                raise ValueError("status must be 'open' or 'resolved'")
            sets.append("status = ?")
            params.append(st)
            if st == "resolved":
                sets.append("resolved_at = ?")
                params.append(_now_iso())
                if resolved_by is not None:
                    sets.append("resolved_by = ?")
                    params.append(resolved_by.strip())
            else:
                sets.append("resolved_at = ''")
                sets.append("resolved_by = ''")
        elif resolved_by is not None:
            sets.append("resolved_by = ?")
            params.append(resolved_by.strip())
        with self._conn() as conn:
            if sets:
                params.append(int(ex_id))
                conn.execute(f"UPDATE smt_exceptions SET {', '.join(sets)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM smt_exceptions WHERE id = ?", (int(ex_id),)).fetchone()
            return self._decorate_exception(row) if row else None

    def resolve_exception(
        self,
        ex_id: int,
        resolved_by: str,
        resolve_note: str = "",
        *,
        followup_po: str | None = None,
        buyer: str | None = None,
    ) -> dict[str, Any] | None:
        return self.update_exception(
            ex_id,
            buyer=buyer,
            followup_po=followup_po,
            resolve_note=resolve_note,
            resolved_by=resolved_by,
            status="resolved",
        )

    def export_exceptions_csv(self, limit: int | None = None, *, batch_size: int = 2000) -> str:
        """Export exceptions CSV without silently truncating at 5000 rows."""
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([
            "ID", "异常类别", "状态", "物料编码", "物料名称", "采购单号", "收货单号", "送货单号",
            "供应商", "采购员", "后续订单", "应收/单据数", "实收数", "异常说明", "登记人",
            "登记时间", "结案人", "结案时间", "结案备注",
        ])
        remaining = int(limit) if limit is not None else None
        cursor_id: int | None = None
        step = max(1, int(batch_size))
        with self._conn() as conn:
            while True:
                fetch_n = step if remaining is None else min(step, remaining)
                if fetch_n <= 0:
                    break
                if cursor_id is None:
                    rows = conn.execute(
                        "SELECT * FROM smt_exceptions ORDER BY id DESC LIMIT ?",
                        (fetch_n,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM smt_exceptions WHERE id < ? ORDER BY id DESC LIMIT ?",
                        (cursor_id, fetch_n),
                    ).fetchall()
                if not rows:
                    break
                for raw in rows:
                    r = self._decorate_exception(raw)
                    w.writerow([
                        r["id"], r["ex_type_label"], r["status"], r["item_no"], r["item_name"],
                        r["po_no"], r["accept_no"], r["delivery_no"], r["supplier_name"],
                        r["buyer"], r["followup_po"], r["expected_qty"], r["actual_qty"],
                        r["detail"], r["operator_bh"], r["created_at"], r["resolved_by"],
                        r["resolved_at"], r["resolve_note"],
                    ])
                cursor_id = int(rows[-1]["id"])
                if remaining is not None:
                    remaining -= len(rows)
                if len(rows) < fetch_n:
                    break
        return "\ufeff" + buf.getvalue()

    @staticmethod
    def _clean_num(val: float) -> int | float:
        r = round(float(val or 0.0), 4)
        return int(r) if r.is_integer() else r

    def _arrival_diff_rows(self, month: str | None = None, day: str | None = None) -> list[dict[str, Any]]:
        clauses = ["ex_type IN ('short_over', 'no_po')"]
        params: list[Any] = []
        d_clean = (day or "").strip()
        m_clean = (month or "").strip()
        if d_clean:
            clauses.append("substr(created_at, 1, 10) = ?")
            params.append(d_clean)
        elif m_clean:
            clauses.append("substr(created_at, 1, 7) = ?")
            params.append(m_clean)
        where = "WHERE " + " AND ".join(clauses)
        with self._conn() as conn:
            raw = conn.execute(f"SELECT * FROM smt_exceptions {where} ORDER BY created_at ASC, id ASC", params).fetchall()
        out: list[dict[str, Any]] = []
        for row in raw:
            r = dict(row)
            po_raw = str(r.get("po_no") or "").strip()
            po_base = po_raw.split("#", 1)[0].strip() if po_raw else ""
            actual = float(r.get("actual_qty") or 0.0)
            expected = float(r.get("expected_qty") or 0.0)
            diff_val = actual if r.get("ex_type") == "no_po" and expected <= 0 else round(actual - expected, 4)
            created = str(r.get("created_at") or "")
            dt_str = created[:10]
            sheet_key = f"{dt_str[:4]}-{int(dt_str[5:7])}" if len(dt_str) >= 7 and dt_str[5:7].isdigit() else "未分类"
            out.append({
                "id": int(r["id"]),
                "ex_type": str(r.get("ex_type") or ""),
                "status": str(r.get("status") or "open"),
                "sheet_key": sheet_key,
                "date_str": dt_str,
                "delivery_no": str(r.get("delivery_no") or r.get("accept_no") or "").strip(),
                "po_no": po_base,
                "item_no": str(r.get("item_no") or "").strip(),
                "item_name": str(r.get("item_name") or "").strip(),
                "supplier_name": str(r.get("supplier_name") or "").strip(),
                "buyer": str(r.get("buyer") or "").strip(),
                "expected_qty": self._clean_num(expected),
                "actual_qty": self._clean_num(actual),
                "diff_qty": self._clean_num(diff_val),
                "followup_po": str(r.get("followup_po") or "").strip(),
                "resolve_note": str(r.get("resolve_note") or "").strip(),
                "detail": str(r.get("detail") or "").strip(),
            })
        return out

    def summarize_arrival_diff(
        self,
        date_str: str | None = None,
        month: str | None = None,
        *,
        max_month_rows: int = 500,
    ) -> dict[str, Any]:
        """Summarize today's and month-to-date arrival discrepancy ledger."""
        eff_date = (date_str or _dt.date.today().isoformat()).strip()[:10]
        eff_month = (month or eff_date[:7]).strip()[:7]
        month_rows = self._arrival_diff_rows(month=eff_month)
        today_rows = [r for r in month_rows if r["date_str"] == eff_date]
        if eff_date[:7] != eff_month:
            today_rows = self._arrival_diff_rows(day=eff_date)
        by_buyer: dict[str, int] = {}
        for r in month_rows:
            bk = r["buyer"] or "未分配"
            by_buyer[bk] = by_buyer.get(bk, 0) + 1
        truncated = len(month_rows) > max_month_rows
        return {
            "date": eff_date,
            "month": eff_month,
            "today_count": len(today_rows),
            "today_short_over": sum(1 for r in today_rows if r["ex_type"] == "short_over"),
            "today_no_po": sum(1 for r in today_rows if r["ex_type"] == "no_po"),
            "today_open": sum(1 for r in today_rows if r["status"] == "open"),
            "today_rows": today_rows,
            "month_count": len(month_rows),
            "month_short_over": sum(1 for r in month_rows if r["ex_type"] == "short_over"),
            "month_no_po": sum(1 for r in month_rows if r["ex_type"] == "no_po"),
            "month_open": sum(1 for r in month_rows if r["status"] == "open"),
            "month_resolved": sum(1 for r in month_rows if r["status"] == "resolved"),
            "month_by_buyer": by_buyer,
            "month_truncated": truncated,
            "month_rows": month_rows[:max_month_rows],
        }

    def export_arrival_diff_csv(self, month: str | None = None) -> str:
        """Export short_over / no_po records matching 2026年Nuvo到货差异表.xlsx exact 10 columns."""
        headers = ["日期", "单据号", "订单号", "物料编号", "物料名称", "采购员", "到货数量", "订单差异数", "后续订单", "采购员处理意见"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(headers)
        for r in self._arrival_diff_rows(month=month):
            w.writerow([
                r["date_str"], r["delivery_no"], r["po_no"], r["item_no"], r["item_name"],
                r["buyer"], r["actual_qty"], r["diff_qty"], r["followup_po"], r["resolve_note"],
            ])
        return "\ufeff" + buf.getvalue()

    def export_arrival_diff_xlsx(self, month: str | None = None) -> bytes:
        """Export short_over / no_po records as .xlsx matching 2026年Nuvo到货差异表.xlsx."""
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, Side

        headers = ["日期", "单据号", "订单号", "物料编号", "物料名称", "采购员", "到货数量", "订单差异数", "后续订单", "采购员处理意见"]
        col_widths = [12, 12, 14, 18, 14, 10, 11, 12, 14, 22]
        rows = self._arrival_diff_rows(month=month)
        by_sheet: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_sheet.setdefault(r["sheet_key"], []).append(r)
        if not by_sheet:
            today = _dt.date.today()
            m_clean = (month or "").strip()
            if len(m_clean) == 7 and m_clean[4] == "-" and m_clean[:4].isdigit() and m_clean[5:7].isdigit():
                by_sheet[f"{m_clean[:4]}-{int(m_clean[5:7])}"] = []
            else:
                by_sheet[f"{today.year}-{today.month}"] = []

        wb = openpyxl.Workbook()
        wb.remove(wb.active)
        thin = Side(style="thin", color="888888")
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        title_font = Font(name="宋体", size=14, bold=True)
        hdr_font = Font(name="宋体", size=14, bold=True)
        body_font = Font(name="宋体", size=12)
        body_red_font = Font(name="宋体", size=12, color="FFFF0000")
        center = Alignment(horizontal="center", vertical="center")
        left = Alignment(horizontal="left", vertical="center")

        for sheet_name, items in by_sheet.items():
            ws = wb.create_sheet(title=sheet_name)
            parts = sheet_name.split("-")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                title_txt = f"{parts[0][-2:]}年{int(parts[1])}月份订单到货差异明细表"
            else:
                title_txt = "订单到货差异明细表"
            ws.merge_cells("A1:J1")
            c_title = ws.cell(1, 1, title_txt)
            c_title.font = title_font
            c_title.alignment = center
            ws.row_dimensions[1].height = 24
            for col_i, (hdr, width) in enumerate(zip(headers, col_widths, strict=False), 1):
                c = ws.cell(2, col_i, hdr)
                c.font = hdr_font
                c.alignment = center
                c.border = border
                ws.column_dimensions[openpyxl.utils.get_column_letter(col_i)].width = width
            ws.row_dimensions[2].height = 22
            for r_i, it in enumerate(items, 3):
                dt_val: Any = it["date_str"]
                if len(it["date_str"]) == 10:
                    try:
                        dt_val = _dt.date.fromisoformat(it["date_str"])
                    except ValueError:
                        dt_val = it["date_str"]
                row_font = body_red_font if str(it.get("followup_po") or "").strip() else body_font
                ws.row_dimensions[r_i].height = 20
                vals = [
                    dt_val, it["delivery_no"], it["po_no"], it["item_no"], it["item_name"],
                    it["buyer"], it["actual_qty"], it["diff_qty"], it["followup_po"], it["resolve_note"],
                ]
                for col_i, v in enumerate(vals, 1):
                    cell = ws.cell(r_i, col_i, v)
                    cell.font = row_font
                    cell.border = border
                    if col_i == 1 and isinstance(v, _dt.date):
                        cell.number_format = 'm"月"d"日"'
                        cell.alignment = center
                    elif col_i in (6, 7, 8):
                        cell.alignment = center
                    else:
                        cell.alignment = left

        bio = io.BytesIO()
        wb.save(bio)
        return bio.getvalue()

    # ---- qms_precheck_cache
    def upsert_qms_precheck(self, rec: dict[str, Any]) -> None:
        now = _now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO qms_precheck_cache (
                    qms_record_no, item_no, item_name, supplier_name, delivery_no,
                    inspect_date, qty, pass_qty, reject_qty, qc_result, handle_note,
                    inspector, synced_accept_no, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qms_record_no) DO UPDATE SET
                    qc_result = excluded.qc_result,
                    pass_qty = excluded.pass_qty,
                    reject_qty = excluded.reject_qty,
                    handle_note = excluded.handle_note,
                    synced_accept_no = COALESCE(NULLIF(excluded.synced_accept_no,''), qms_precheck_cache.synced_accept_no),
                    updated_at = excluded.updated_at
                """,
                (
                    str(rec["qms_record_no"]).strip(),
                    str(rec["item_no"]).strip(),
                    str(rec.get("item_name", "")).strip(),
                    str(rec.get("supplier_name", "")).strip(),
                    str(rec.get("delivery_no", "")).strip(),
                    str(rec.get("inspect_date", "")).strip(),
                    _safe_float(rec.get("qty")),
                    _safe_float(rec.get("pass_qty")),
                    _safe_float(rec.get("reject_qty")),
                    str(rec.get("qc_result", "")).strip(),
                    str(rec.get("handle_note", "")).strip(),
                    str(rec.get("inspector", "")).strip(),
                    str(rec.get("synced_accept_no", "")).strip(),
                    now,
                ),
            )

    def get_qms_precheck_by_nos(self, record_nos: Sequence[str]) -> set[str]:
        """Exact primary-key lookup returning which qms_record_no values are cached."""
        clean = sorted({str(n or "").strip() for n in record_nos if str(n or "").strip()})
        if not clean:
            return set()
        found: set[str] = set()
        chunk_size = 400
        with self._conn() as conn:
            for i in range(0, len(clean), chunk_size):
                chunk = clean[i : i + chunk_size]
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT qms_record_no FROM qms_precheck_cache WHERE qms_record_no IN ({ph})",
                    chunk,
                ).fetchall()
                for r in rows:
                    found.add(str(r["qms_record_no"]))
        return found

    def find_qms_precheck(self, item_no: str, delivery_no: str = "", days: int = 14) -> list[dict[str, Any]]:
        since = (_dt.date.today() - _dt.timedelta(days=days)).isoformat()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM qms_precheck_cache
                WHERE item_no = ? AND inspect_date >= ?
                ORDER BY inspect_date DESC, qms_record_no DESC LIMIT 10
                """,
                (item_no.strip(), since),
            ).fetchall()
            out = [dict(r) for r in rows]
            if delivery_no:
                d_clean = delivery_no.strip().rstrip("*")
                out.sort(key=lambda r: (0 if r["delivery_no"].rstrip("*") == d_clean else 1, r["inspect_date"]), reverse=False)
            return out

    # ---- scan_audit_log + offline idempotency
    def get_tx(self, client_tx_id: str) -> dict[str, Any] | None:
        if not (client_tx_id or "").strip():
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM scan_audit_log WHERE client_tx_id = ?", (client_tx_id.strip(),)).fetchone()
            return dict(row) if row else None

    def record_audit(
        self,
        action: str,
        operator_bh: str,
        erp_mode: str,
        payload: dict[str, Any],
        result_ok: bool,
        result: dict[str, Any],
        client_tx_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        tx = (client_tx_id or "").strip() or None
        with self._use_conn(conn) as cx:
            cx.execute(
                """
                INSERT OR IGNORE INTO scan_audit_log (
                    client_tx_id, action, operator_bh, erp_mode, payload_json, result_ok, result_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tx, action, operator_bh.strip(), erp_mode,
                    json.dumps(payload, ensure_ascii=False),
                    1 if result_ok else 0,
                    json.dumps(result, ensure_ascii=False),
                    _now_iso(),
                ),
            )

    def update_audit_result(self, client_tx_id: str, result: dict[str, Any]) -> None:
        tx = (client_tx_id or "").strip()
        if not tx:
            return
        with self._conn() as conn:
            conn.execute(
                "UPDATE scan_audit_log SET result_json = ? WHERE client_tx_id = ?",
                (json.dumps(result, ensure_ascii=False), tx),
            )

    # ---- smt_pda_iqc_flow (2-PDA Warehouse <-> Quality Dept handoff & IQC log)
    def next_drill_accept_no(self, conn: sqlite3.Connection | None = None) -> str:
        prefix = f"DRILL-{_dt.date.today().strftime('%m%d')}-"
        counter_name = f"drill:{prefix}"
        with self._use_conn(conn, immediate=True) as cx:
            row_cnt = cx.execute(
                "SELECT value FROM seq_counters WHERE name = ?",
                (counter_name,),
            ).fetchone()
            cur_val = int(row_cnt["value"]) if row_cnt else 0
            existing_rows = cx.execute(
                "SELECT accept_no FROM smt_pda_iqc_flow WHERE accept_no LIKE ?",
                (prefix + "%",),
            ).fetchall()
            max_existing = 0
            for er in existing_rows:
                tail = str(er["accept_no"]).split("-")[-1]
                if tail.isdigit():
                    max_existing = max(max_existing, int(tail))
            next_seq = max(cur_val, max_existing) + 1
            cx.execute(
                "INSERT INTO seq_counters (name, value) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                (counter_name, next_seq),
            )
            return f"{prefix}{next_seq:03d}"

    def upsert_iqc_flow_receive(
        self,
        accept_no: str,
        record: int,
        item_no: str,
        item_name: str = "",
        item_spec: str = "",
        supplier_name: str = "",
        client_no: str = "",
        stock_no: str = "",
        stock_xh: int = 0,
        delivery_no: str = "",
        qty: float = 0.0,
        location: str = "",
        erp_mode: str = "dry_run",
        received_by: str = "",
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        now = _now_iso()
        acc = (accept_no or "").strip()
        rec_i = int(record or 1)
        mode = (erp_mode or "dry_run").strip()
        with self._use_conn(conn) as cx:
            cx.execute(
                """
                INSERT INTO smt_pda_iqc_flow (
                    accept_no, record, stock_no, stock_xh, item_no, item_name, item_spec,
                    client_no, supplier_name, delivery_no, qty, location, stage, erp_mode,
                    received_by, received_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_iqc', ?, ?, ?, ?)
                ON CONFLICT(accept_no, record, erp_mode) DO UPDATE SET
                    stock_no = COALESCE(NULLIF(excluded.stock_no, ''), smt_pda_iqc_flow.stock_no),
                    stock_xh = CASE WHEN excluded.stock_xh > 0 THEN excluded.stock_xh ELSE smt_pda_iqc_flow.stock_xh END,
                    item_no = excluded.item_no,
                    item_name = COALESCE(NULLIF(excluded.item_name, ''), smt_pda_iqc_flow.item_name),
                    item_spec = COALESCE(NULLIF(excluded.item_spec, ''), smt_pda_iqc_flow.item_spec),
                    client_no = COALESCE(NULLIF(excluded.client_no, ''), smt_pda_iqc_flow.client_no),
                    supplier_name = COALESCE(NULLIF(excluded.supplier_name, ''), smt_pda_iqc_flow.supplier_name),
                    delivery_no = COALESCE(NULLIF(excluded.delivery_no, ''), smt_pda_iqc_flow.delivery_no),
                    qty = CASE WHEN excluded.qty > 0 THEN excluded.qty ELSE smt_pda_iqc_flow.qty END,
                    location = COALESCE(NULLIF(excluded.location, ''), smt_pda_iqc_flow.location),
                    updated_at = excluded.updated_at
                """,
                (
                    acc, rec_i, (stock_no or "").strip(), int(stock_xh or 0),
                    (item_no or "").strip(), (item_name or "").strip(), (item_spec or "").strip(),
                    (client_no or "").strip(), (supplier_name or "").strip(), (delivery_no or "").strip(),
                    float(qty or 0.0), (location or "").strip(), mode,
                    (received_by or "").strip(), now, now,
                ),
            )
            row = cx.execute(
                "SELECT * FROM smt_pda_iqc_flow WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                (acc, rec_i, mode),
            ).fetchone()
            return dict(row)

    def record_iqc_decision(
        self,
        accept_no: str,
        record: int,
        result: str,
        inspector: str,
        item_no: str = "",
        item_name: str = "",
        item_spec: str = "",
        supplier_name: str = "",
        client_no: str = "",
        stock_no: str = "",
        stock_xh: int = 0,
        delivery_no: str = "",
        qty: float = 0.0,
        location: str = "",
        note: str = "",
        erp_mode: str = "dry_run",
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        now = _now_iso()
        acc = (accept_no or "").strip()
        rec_i = int(record or 1)
        mode = (erp_mode or "dry_run").strip()
        res_c = (result or "").strip().lower()
        stage = "ready_putaway" if res_c == "pass" else "qc_rejected"
        disposition = "" if res_c == "pass" else "pending_warehouse"
        with self._use_conn(conn) as cx:
            cx.execute(
                """
                INSERT INTO smt_pda_iqc_flow (
                    accept_no, record, stock_no, stock_xh, item_no, item_name, item_spec,
                    client_no, supplier_name, delivery_no, qty, location, stage, erp_mode,
                    qc_result, qc_inspector, qc_note, qc_at, disposition, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(accept_no, record, erp_mode) DO UPDATE SET
                    item_no = COALESCE(NULLIF(excluded.item_no, ''), smt_pda_iqc_flow.item_no),
                    item_name = COALESCE(NULLIF(excluded.item_name, ''), smt_pda_iqc_flow.item_name),
                    item_spec = COALESCE(NULLIF(excluded.item_spec, ''), smt_pda_iqc_flow.item_spec),
                    client_no = COALESCE(NULLIF(excluded.client_no, ''), smt_pda_iqc_flow.client_no),
                    supplier_name = COALESCE(NULLIF(excluded.supplier_name, ''), smt_pda_iqc_flow.supplier_name),
                    stock_no = COALESCE(NULLIF(excluded.stock_no, ''), smt_pda_iqc_flow.stock_no),
                    stock_xh = CASE WHEN excluded.stock_xh > 0 THEN excluded.stock_xh ELSE smt_pda_iqc_flow.stock_xh END,
                    delivery_no = COALESCE(NULLIF(excluded.delivery_no, ''), smt_pda_iqc_flow.delivery_no),
                    qty = CASE WHEN excluded.qty > 0 THEN excluded.qty ELSE smt_pda_iqc_flow.qty END,
                    location = COALESCE(NULLIF(excluded.location, ''), smt_pda_iqc_flow.location),
                    stage = excluded.stage,
                    qc_result = excluded.qc_result,
                    qc_inspector = excluded.qc_inspector,
                    qc_note = excluded.qc_note,
                    qc_at = excluded.qc_at,
                    disposition = excluded.disposition,
                    updated_at = excluded.updated_at
                """,
                (
                    acc, rec_i, (stock_no or "").strip(), int(stock_xh or 0),
                    (item_no or "").strip(), (item_name or "").strip(), (item_spec or "").strip(),
                    (client_no or "").strip(), (supplier_name or "").strip(), (delivery_no or "").strip(),
                    float(qty or 0.0), (location or "").strip(), stage, mode,
                    res_c, (inspector or "").strip(), (note or "").strip(), now, disposition, now,
                ),
            )
            row = cx.execute(
                "SELECT * FROM smt_pda_iqc_flow WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                (acc, rec_i, mode),
            ).fetchone()
            return dict(row)

    def update_iqc_flow_qms_sync(
        self,
        accept_no: str,
        record: int,
        erp_mode: str,
        qms_sync: dict[str, Any],
    ) -> None:
        now = _now_iso()
        payload = qms_sync or {}
        st_val = derive_qms_sync_status(payload)
        with self._conn() as conn:
            conn.execute(
                "UPDATE smt_pda_iqc_flow SET qms_sync_json = ?, qms_sync_status = ?, updated_at = ? "
                "WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                (
                    json.dumps(payload, ensure_ascii=False),
                    st_val,
                    now,
                    (accept_no or "").strip(),
                    int(record or 1),
                    (erp_mode or "dry_run").strip(),
                ),
            )

    def update_iqc_flow_qms_sync_if_attempt(
        self,
        accept_no: str,
        record: int,
        erp_mode: str,
        attempt_id: str,
        qms_sync: dict[str, Any],
    ) -> bool:
        """Atomically persist QMS sync result only if attempt_id still matches the active lease."""
        now = _now_iso()
        acc = (accept_no or "").strip()
        rec_i = int(record or 1)
        mode = (erp_mode or "dry_run").strip()
        payload = dict(qms_sync or {})
        payload.setdefault("attempt_id", attempt_id)
        st_val = derive_qms_sync_status(payload)
        with self._conn(immediate=True) as conn:
            row = conn.execute(
                "SELECT qms_sync_json FROM smt_pda_iqc_flow WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                (acc, rec_i, mode),
            ).fetchone()
            if not row:
                return False
            try:
                cur = json.loads(row["qms_sync_json"] or "{}")
            except Exception:
                return False
            if not isinstance(cur, dict):
                return False
            cur_attempt = str(cur.get("attempt_id") or "").strip()
            if attempt_id and cur_attempt and cur_attempt != attempt_id:
                return False
            conn.execute(
                "UPDATE smt_pda_iqc_flow SET qms_sync_json = ?, qms_sync_status = ?, updated_at = ? "
                "WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                (json.dumps(payload, ensure_ascii=False), st_val, now, acc, rec_i, mode),
            )
            return True

    def reclaim_stale_qms_pending(
        self,
        *,
        now_epoch: float | None = None,
        default_lease_sec: float = DEFAULT_QMS_SYNC_LEASE_SEC,
        erp_mode: str | None = None,
    ) -> int:
        """Recover expired 'pending' QMS sync rows so restarts/crashes never deadlock retry."""
        now_e = float(now_epoch if now_epoch is not None else time.time())
        now_s = _now_iso()
        clauses = ["qms_sync_status = 'pending'"]
        params: list[Any] = []
        if erp_mode:
            clauses.append("erp_mode = ?")
            params.append(erp_mode.strip())
        recovered = 0
        with self._conn(immediate=True) as conn:
            rows = conn.execute(
                f"SELECT id, qms_sync_json FROM smt_pda_iqc_flow WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()
            for r in rows:
                try:
                    data = json.loads(r["qms_sync_json"] or "{}")
                except Exception:
                    data = {}
                if not isinstance(data, dict):
                    data = {}
                lease_exp = data.get("lease_expires_at")
                expired = False
                if lease_exp is not None:
                    try:
                        expired = now_e >= float(lease_exp)
                    except (TypeError, ValueError):
                        expired = True
                else:
                    started_ep = _parse_iso_epoch(data.get("started_at"))
                    if started_ep is None or (now_e - started_ep) >= default_lease_sec:
                        expired = True
                if not expired:
                    continue
                data.update({
                    "status": "failed",
                    "synced": False,
                    "reason": "lease_expired_recovered",
                    "message": "后台同步超时或服务重启，已自动回收，请点击重试同步 QMS",
                    "recovered_at": now_s,
                })
                conn.execute(
                    "UPDATE smt_pda_iqc_flow SET qms_sync_json = ?, qms_sync_status = 'failed', updated_at = ? WHERE id = ?",
                    (json.dumps(data, ensure_ascii=False), now_s, int(r["id"])),
                )
                recovered += 1
        return recovered

    def get_iqc_flow(self, accept_no: str, record: int = 1, erp_mode: str = "commit") -> dict[str, Any] | None:
        acc = (accept_no or "").strip()
        if not acc:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM smt_pda_iqc_flow WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                (acc, int(record or 1), (erp_mode or "commit").strip()),
            ).fetchone()
            return dict(row) if row else None

    def get_iqc_flow_by_id(self, flow_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM smt_pda_iqc_flow WHERE id = ?",
                (int(flow_id),),
            ).fetchone()
            return dict(row) if row else None

    def count_pending_qms_sync(self, erp_mode: str = "commit") -> int:
        mode = (erp_mode or "commit").strip()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM smt_pda_iqc_flow WHERE erp_mode = ? AND qms_sync_status = 'pending'",
                (mode,),
            ).fetchone()
            return int(row["cnt"] if row else 0)

    def get_iqc_flows_by_keys(
        self,
        keys: Sequence[tuple[str, int]],
        erp_mode: str = "commit",
    ) -> dict[tuple[str, int], dict[str, Any]]:
        clean_keys = sorted({((a or "").strip(), int(r or 1)) for a, r in keys if (a or "").strip()})
        if not clean_keys:
            return {}
        mode = (erp_mode or "commit").strip()
        out: dict[tuple[str, int], dict[str, Any]] = {}
        chunk_size = 200
        with self._conn() as conn:
            for i in range(0, len(clean_keys), chunk_size):
                chunk = clean_keys[i : i + chunk_size]
                clauses = " OR ".join("(accept_no = ? AND record = ?)" for _ in chunk)
                params: list[Any] = [mode]
                for acc, rec in chunk:
                    params.extend([acc, rec])
                rows = conn.execute(
                    f"SELECT * FROM smt_pda_iqc_flow WHERE erp_mode = ? AND ({clauses})",
                    params,
                ).fetchall()
                for row in rows:
                    d = dict(row)
                    out[(d["accept_no"], int(d["record"]))] = d
        return out

    def mark_iqc_flow_completed(
        self,
        accept_no: str,
        record: int = 1,
        erp_mode: str = "dry_run",
        require_pass: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        now = _now_iso()
        acc = (accept_no or "").strip()
        rec_i = int(record or 1)
        mode = (erp_mode or "dry_run").strip()
        extra = " AND qc_result = 'pass'" if require_pass else ""
        with self._use_conn(conn) as cx:
            cx.execute(
                f"UPDATE smt_pda_iqc_flow SET stage = 'completed', updated_at = ? "
                f"WHERE accept_no = ? AND record = ? AND erp_mode = ?{extra}",
                (now, acc, rec_i, mode),
            )
            row = cx.execute(
                "SELECT * FROM smt_pda_iqc_flow WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                (acc, rec_i, mode),
            ).fetchone()
            return dict(row) if row else None

    def resolve_exceptions_by_dedup_prefix(
        self,
        dedup_prefix: str,
        resolved_by: str,
        resolve_note: str = "",
        conn: sqlite3.Connection | None = None,
    ) -> int:
        prefix = (dedup_prefix or "").strip()
        if not prefix:
            return 0
        pattern = _escape_like_prefix(prefix) + "%"
        now = _now_iso()
        with self._use_conn(conn) as cx:
            cur = cx.execute(
                "UPDATE smt_exceptions SET status='resolved', resolved_at=?, resolved_by=?, resolve_note=? "
                "WHERE status='open' AND dedup_key LIKE ? ESCAPE '\\'",
                (now, resolved_by.strip(), resolve_note.strip(), pattern),
            )
            return int(cur.rowcount or 0)

    def list_iqc_flow(
        self,
        erp_mode: str | None = None,
        stage: str | None = None,
        judged_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        where = []
        args: list[Any] = []
        if erp_mode:
            where.append("erp_mode = ?")
            args.append(erp_mode)
        if stage:
            where.append("stage = ?")
            args.append(stage)
        if judged_only:
            where.append("qc_result <> ''")
        sql = "SELECT * FROM smt_pda_iqc_flow"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        args.append(int(limit))
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    # ---- outbox_events (durable notification delivery)
    def enqueue_outbox_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        dedup_key: str | None = None,
        max_attempts: int = 5,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        et = (event_type or "").strip()
        if not et:
            raise ValueError("event_type is required")
        now_s = _now_iso()
        dk = (dedup_key or "").strip() or None
        with self._use_conn(conn) as cx:
            cur = cx.execute(
                """
                INSERT INTO outbox_events (
                    dedup_key, event_type, payload_json, status, attempts, max_attempts,
                    next_retry_at, last_error, lease_owner, lease_expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'pending', 0, ?, 0, '', '', 0, ?, ?)
                ON CONFLICT(dedup_key) DO NOTHING
                """,
                (dk, et, json.dumps(payload or {}, ensure_ascii=False), max(1, int(max_attempts)), now_s, now_s),
            )
            duplicate = cur.rowcount == 0 and dk is not None
            if duplicate:
                row = cx.execute("SELECT id, status FROM outbox_events WHERE dedup_key = ?", (dk,)).fetchone()
            else:
                row = cx.execute("SELECT id, status FROM outbox_events WHERE id = ?", (cur.lastrowid,)).fetchone()
            return {
                "id": int(row["id"]) if row else None,
                "queued": True,
                "duplicate": duplicate,
                "status": str(row["status"]) if row else "pending",
            }

    def reclaim_stale_outbox_events(self, *, now_epoch: float | None = None) -> int:
        now_e = float(now_epoch if now_epoch is not None else time.time())
        now_s = _now_iso()
        with self._conn(immediate=True) as conn:
            cur = conn.execute(
                """
                UPDATE outbox_events
                SET status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'pending' END,
                    lease_owner = '',
                    lease_expires_at = 0,
                    last_error = CASE WHEN last_error = '' THEN 'lease_expired_recovered' ELSE last_error END,
                    updated_at = ?
                WHERE status = 'processing' AND lease_expires_at <= ?
                """,
                (now_s, now_e),
            )
            return int(cur.rowcount or 0)

    def claim_due_outbox_events(
        self,
        *,
        limit: int = 10,
        lease_sec: float = 60.0,
        owner: str = "pda",
        now_epoch: float | None = None,
    ) -> list[dict[str, Any]]:
        now_e = float(now_epoch if now_epoch is not None else time.time())
        now_s = _now_iso()
        lease_exp = now_e + max(5.0, float(lease_sec))
        with self._conn(immediate=True) as conn:
            rows = conn.execute(
                """
                SELECT * FROM outbox_events
                WHERE (status = 'pending' AND next_retry_at <= ?)
                   OR (status = 'processing' AND lease_expires_at <= ?)
                ORDER BY id ASC
                LIMIT ?
                """,
                (now_e, now_e, int(limit)),
            ).fetchall()
            claimed: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                attempts = int(d["attempts"] or 0) + 1
                if attempts > int(d["max_attempts"] or 5):
                    conn.execute(
                        "UPDATE outbox_events SET status = 'dead', lease_owner = '', lease_expires_at = 0, updated_at = ? WHERE id = ?",
                        (now_s, int(d["id"])),
                    )
                    continue
                conn.execute(
                    "UPDATE outbox_events SET status = 'processing', attempts = ?, lease_owner = ?, lease_expires_at = ?, updated_at = ? WHERE id = ?",
                    (attempts, owner, lease_exp, now_s, int(d["id"])),
                )
                d["status"] = "processing"
                d["attempts"] = attempts
                d["lease_owner"] = owner
                d["lease_expires_at"] = lease_exp
                try:
                    d["payload"] = json.loads(d["payload_json"] or "{}")
                except Exception:
                    d["payload"] = {}
                claimed.append(d)
            return claimed

    def complete_outbox_event(self, event_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE outbox_events SET status = 'sent', last_error = '', lease_owner = '', lease_expires_at = 0, updated_at = ? WHERE id = ?",
                (_now_iso(), int(event_id)),
            )

    def fail_outbox_event(
        self,
        event_id: int,
        error: str,
        *,
        backoff_sec: float | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        now_e = float(now_epoch if now_epoch is not None else time.time())
        now_s = _now_iso()
        err_txt = str(error or "")[:500]
        with self._conn(immediate=True) as conn:
            row = conn.execute(
                "SELECT attempts, max_attempts FROM outbox_events WHERE id = ?",
                (int(event_id),),
            ).fetchone()
            if not row:
                return None
            attempts = int(row["attempts"] or 0)
            max_att = int(row["max_attempts"] or 5)
            if attempts >= max_att:
                next_st = "dead"
                next_retry = 0.0
            else:
                next_st = "pending"
                delay = float(backoff_sec) if backoff_sec is not None else min(300.0, float(2 ** min(attempts, 8)))
                next_retry = now_e + max(0.0, delay)
            conn.execute(
                "UPDATE outbox_events SET status = ?, next_retry_at = ?, last_error = ?, lease_owner = '', lease_expires_at = 0, updated_at = ? WHERE id = ?",
                (next_st, next_retry, err_txt, now_s, int(event_id)),
            )
            return {"id": int(event_id), "status": next_st, "attempts": attempts, "next_retry_at": next_retry}

    def list_outbox_events(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses = []
        args: list[Any] = []
        if status:
            clauses.append("status = ?")
            args.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(int(limit))
        with self._conn() as conn:
            rows = conn.execute(f"SELECT * FROM outbox_events {where} ORDER BY id DESC LIMIT ?", args).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["payload"] = json.loads(d["payload_json"] or "{}")
                except Exception:
                    d["payload"] = {}
                out.append(d)
            return out

    def count_outbox_events(self) -> dict[str, int]:
        counts = {"pending": 0, "processing": 0, "sent": 0, "dead": 0}
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM outbox_events GROUP BY status"
            ).fetchall()
        for r in rows:
            st = str(r["status"])
            counts[st] = int(r["cnt"])
        return counts

    def claim_sync_notify_dedup(
        self,
        dedup_key: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        lease_sec: float = 60.0,
        owner: str = "pda-sync",
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Atomically acquire a persistent SQLite dedup lease in outbox_events for synchronous sends."""
        dk = (dedup_key or "").strip()
        et = (event_type or "").strip()
        if not dk:
            raise ValueError("dedup_key is required")
        if not et:
            raise ValueError("event_type is required")
        now_e = float(now_epoch if now_epoch is not None else time.time())
        now_s = _now_iso()
        lease_exp = now_e + max(5.0, float(lease_sec))
        owner_prefix = (owner or "pda-sync").strip() or "pda-sync"
        lease_token = f"{owner_prefix}:{uuid.uuid4().hex[:12]}"
        payload_s = json.dumps(payload or {}, ensure_ascii=False)
        with self._conn(immediate=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO outbox_events (
                    dedup_key, event_type, payload_json, status, attempts, max_attempts,
                    next_retry_at, last_error, lease_owner, lease_expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'sync_inflight', 1, 1, 0, '', ?, ?, ?, ?)
                ON CONFLICT(dedup_key) DO NOTHING
                """,
                (dk, et, payload_s, lease_token, lease_exp, now_s, now_s),
            )
            if cur.rowcount == 1:
                return {
                    "acquired": True,
                    "id": int(cur.lastrowid),
                    "status": "sync_inflight",
                    "recovered": False,
                    "lease_token": lease_token,
                }
            row = conn.execute(
                "SELECT id, status, lease_expires_at FROM outbox_events WHERE dedup_key = ?",
                (dk,),
            ).fetchone()
            if not row:
                return {
                    "acquired": False,
                    "id": None,
                    "status": "unknown",
                    "reason": "conflict_missing",
                    "lease_token": "",
                }
            st = str(row["status"] or "")
            if st == "sent":
                return {
                    "acquired": False,
                    "id": int(row["id"]),
                    "status": "sent",
                    "reason": "already_sent",
                    "lease_token": "",
                }
            if st == "sync_inflight":
                exp = float(row["lease_expires_at"] or 0.0)
                if exp > now_e:
                    return {
                        "acquired": False,
                        "id": int(row["id"]),
                        "status": "sync_inflight",
                        "reason": "inflight",
                        "lease_token": "",
                    }
                conn.execute(
                    """
                    UPDATE outbox_events
                    SET payload_json = ?, attempts = attempts + 1, lease_owner = ?, lease_expires_at = ?,
                        last_error = '', updated_at = ?
                    WHERE id = ? AND status = 'sync_inflight'
                    """,
                    (payload_s, lease_token, lease_exp, now_s, int(row["id"])),
                )
                return {
                    "acquired": True,
                    "id": int(row["id"]),
                    "status": "sync_inflight",
                    "recovered": True,
                    "lease_token": lease_token,
                }
            conn.execute(
                """
                UPDATE outbox_events
                SET event_type = ?, payload_json = ?, status = 'sync_inflight',
                    attempts = attempts + 1, lease_owner = ?, lease_expires_at = ?,
                    last_error = '', updated_at = ?
                WHERE id = ?
                """,
                (et, payload_s, lease_token, lease_exp, now_s, int(row["id"])),
            )
            return {
                "acquired": True,
                "id": int(row["id"]),
                "status": "sync_inflight",
                "recovered": True,
                "lease_token": lease_token,
            }

    def finalize_sync_notify_dedup(
        self,
        dedup_key: str,
        *,
        sent: bool,
        lease_token: str = "",
        event_type: str = "iqc_sync_notify",
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Mark a sync notification dedup lease as permanently sent, or release only the matching lease."""
        dk = (dedup_key or "").strip()
        if not dk:
            return
        now_s = _now_iso()
        with self._conn(immediate=True) as conn:
            if sent:
                cur = conn.execute(
                    """
                    UPDATE outbox_events
                    SET status = 'sent', last_error = '', lease_owner = '', lease_expires_at = 0, updated_at = ?
                    WHERE dedup_key = ?
                    """,
                    (now_s, dk),
                )
                if cur.rowcount == 0:
                    et = (event_type or "iqc_sync_notify").strip() or "iqc_sync_notify"
                    payload_s = json.dumps(payload or {}, ensure_ascii=False)
                    conn.execute(
                        """
                        INSERT INTO outbox_events (
                            dedup_key, event_type, payload_json, status, attempts, max_attempts,
                            next_retry_at, last_error, lease_owner, lease_expires_at, created_at, updated_at
                        ) VALUES (?, ?, ?, 'sent', 1, 1, 0, '', '', 0, ?, ?)
                        ON CONFLICT(dedup_key) DO UPDATE SET
                            status = 'sent',
                            last_error = '',
                            lease_owner = '',
                            lease_expires_at = 0,
                            updated_at = excluded.updated_at
                        """,
                        (dk, et, payload_s, now_s, now_s),
                    )
            else:
                lt = (lease_token or "").strip()
                if not lt:
                    return
                conn.execute(
                    "DELETE FROM outbox_events WHERE dedup_key = ? AND status = 'sync_inflight' AND lease_owner = ?",
                    (dk, lt),
                )
