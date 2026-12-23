r"""Minimal SQLite state store for SMT barcode scanning (D:\work\erp-state\smt.sqlite3).

Strict boundary: NEVER duplicates ERP master/order/inventory tables.
Stores ONLY the 4 lightweight operational artifacts absent from SKSoft ERP:
  1) barcode_map        — scan-to-learn supplier barcode / part-no -> ERP item_no
  2) smt_exceptions     — the 4 PPT acceptance exception ledgers (no_po / short_over / qc_reject / loc_or_label)
  3) qms_precheck_cache — QMS records inspected before dock arrival (bridges real IQC-first workflow)
  4) scan_audit_log     — local PDA action log + offline client_tx_id idempotency guard
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import os
import sqlite3
from collections.abc import Sequence
from contextlib import contextmanager
from typing import Any

DEFAULT_DB_PATH = os.environ.get("SMT_STATE_DB", r"D:\work\erp-state\smt.sqlite3")

EXCEPTION_TYPES = {
    "no_po": "无单到货",
    "short_over": "超短装",
    "qc_reject": "不合格退货",
    "loc_or_label": "货位/标签异常",
}


def _now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def norm_code(raw: str) -> str:
    return "".join((raw or "").strip().split()).upper()


class SmtStore:
    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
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
                    updated_at TEXT NOT NULL,
                    UNIQUE(accept_no, record, erp_mode)
                );
                CREATE INDEX IF NOT EXISTS idx_iqc_flow_stage ON smt_pda_iqc_flow(erp_mode, stage, updated_at);
                CREATE INDEX IF NOT EXISTS idx_iqc_flow_item ON smt_pda_iqc_flow(item_no, delivery_no);
                """
            )
            # Idempotent column migration for existing SQLite databases
            existing_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(smt_pda_iqc_flow)").fetchall()
            }
            if "client_no" not in existing_cols:
                conn.execute("ALTER TABLE smt_pda_iqc_flow ADD COLUMN client_no TEXT NOT NULL DEFAULT ''")
            if "qms_sync_json" not in existing_cols:
                conn.execute("ALTER TABLE smt_pda_iqc_flow ADD COLUMN qms_sync_json TEXT NOT NULL DEFAULT ''")
            ex_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(smt_exceptions)").fetchall()
            }
            if "buyer" not in ex_cols:
                conn.execute("ALTER TABLE smt_exceptions ADD COLUMN buyer TEXT NOT NULL DEFAULT ''")

    # ---- barcode_map (scan-to-learn)
    def find_barcode(self, raw_or_part: str) -> dict[str, Any] | None:
        nc = norm_code(raw_or_part)
        if not nc:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM barcode_map WHERE norm_code = ? OR UPPER(supplier_part_no) = ? ORDER BY hit_count DESC LIMIT 1",
                (nc, nc),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE barcode_map SET hit_count = hit_count + 1, updated_at = ? WHERE id = ?",
                (_now_iso(), row["id"]),
            )
            return dict(row)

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
        expected_qty: float = 0.0,
        actual_qty: float = 0.0,
        dedup_key: str | None = None,
    ) -> dict[str, Any]:
        if ex_type not in EXCEPTION_TYPES:
            raise ValueError(f"ex_type must be one of {list(EXCEPTION_TYPES)}")
        now = _now_iso()
        with self._conn() as conn:
            if dedup_key:
                existing = conn.execute("SELECT * FROM smt_exceptions WHERE dedup_key = ?", (dedup_key,)).fetchone()
                if existing:
                    return dict(existing)
            cur = conn.execute(
                """
                INSERT INTO smt_exceptions (
                    ex_type, item_no, item_name, po_no, accept_no, delivery_no, supplier_name, buyer,
                    expected_qty, actual_qty, detail, status, operator_bh, dedup_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
                """,
                (
                    ex_type, item_no.strip(), item_name.strip(), po_no.strip(), accept_no.strip(),
                    delivery_no.strip(), supplier_name.strip(), buyer.strip(), float(expected_qty or 0),
                    float(actual_qty or 0), detail.strip(), operator_bh.strip(), dedup_key, now,
                ),
            )
            row = conn.execute("SELECT * FROM smt_exceptions WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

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
            out = []
            for r in rows:
                d = dict(r)
                d["ex_type_label"] = EXCEPTION_TYPES.get(d["ex_type"], d["ex_type"])
                out.append(d)
            return out

    def resolve_exception(self, ex_id: int, resolved_by: str, resolve_note: str = "") -> dict[str, Any] | None:
        now = _now_iso()
        with self._conn() as conn:
            conn.execute(
                "UPDATE smt_exceptions SET status='resolved', resolved_at=?, resolved_by=?, resolve_note=? WHERE id=?",
                (now, resolved_by.strip(), resolve_note.strip(), int(ex_id)),
            )
            row = conn.execute("SELECT * FROM smt_exceptions WHERE id = ?", (int(ex_id),)).fetchone()
            return dict(row) if row else None

    def export_exceptions_csv(self) -> str:
        rows = self.list_exceptions(limit=5000)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["ID", "异常类别", "状态", "物料编码", "物料名称", "采购单号", "收货单号", "送货单号", "供应商", "应收/单据数", "实收数", "异常说明", "登记人", "登记时间", "结案人", "结案时间", "结案备注"])
        for r in rows:
            w.writerow([
                r["id"], r["ex_type_label"], r["status"], r["item_no"], r["item_name"],
                r["po_no"], r["accept_no"], r["delivery_no"], r["supplier_name"],
                r["expected_qty"], r["actual_qty"], r["detail"], r["operator_bh"],
                r["created_at"], r["resolved_by"], r["resolved_at"], r["resolve_note"],
            ])
        return "\ufeff" + buf.getvalue()

    @staticmethod
    def _clean_num(val: float) -> int | float:
        r = round(float(val or 0.0), 4)
        return int(r) if r.is_integer() else r

    def _arrival_diff_rows(self, month: str | None = None) -> list[dict[str, Any]]:
        clauses = ["ex_type IN ('short_over', 'no_po')"]
        params: list[Any] = []
        m_clean = (month or "").strip()
        if m_clean:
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
                "sheet_key": sheet_key,
                "date_str": dt_str,
                "delivery_no": str(r.get("delivery_no") or r.get("accept_no") or "").strip(),
                "po_no": po_base,
                "item_no": str(r.get("item_no") or "").strip(),
                "item_name": str(r.get("item_name") or "").strip(),
                "buyer": str(r.get("buyer") or "").strip(),
                "actual_qty": self._clean_num(actual),
                "diff_qty": self._clean_num(diff_val),
                "followup_po": "",
                "resolve_note": str(r.get("resolve_note") or "").strip(),
            })
        return out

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
        import datetime as _dt
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, Side

        headers = ["日期", "单据号", "订单号", "物料编号", "物料名称", "采购员", "到货数量", "订单差异数", "后续订单", "采购员处理意见"]
        col_widths = [12, 14, 14, 18, 16, 10, 11, 12, 14, 22]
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
        title_font = Font(size=14, bold=True)
        hdr_font = Font(size=10, bold=True)
        body_font = Font(size=10)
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
            ws.row_dimensions[1].height = 26
            for col_i, (hdr, width) in enumerate(zip(headers, col_widths, strict=False), 1):
                c = ws.cell(2, col_i, hdr)
                c.font = hdr_font
                c.alignment = center
                c.border = border
                ws.column_dimensions[openpyxl.utils.get_column_letter(col_i)].width = width
            ws.row_dimensions[2].height = 20
            for r_i, it in enumerate(items, 3):
                dt_val: Any = it["date_str"]
                if len(it["date_str"]) == 10:
                    try:
                        dt_val = _dt.date.fromisoformat(it["date_str"])
                    except ValueError:
                        dt_val = it["date_str"]
                vals = [
                    dt_val, it["delivery_no"], it["po_no"], it["item_no"], it["item_name"],
                    it["buyer"], it["actual_qty"], it["diff_qty"], it["followup_po"], it["resolve_note"],
                ]
                for col_i, v in enumerate(vals, 1):
                    cell = ws.cell(r_i, col_i, v)
                    cell.font = body_font
                    cell.border = border
                    if col_i == 1 and isinstance(v, _dt.date):
                        cell.number_format = "yyyy/m/d"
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
                    float(rec.get("qty", 0) or 0),
                    float(rec.get("pass_qty", 0) or 0),
                    float(rec.get("reject_qty", 0) or 0),
                    str(rec.get("qc_result", "")).strip(),
                    str(rec.get("handle_note", "")).strip(),
                    str(rec.get("inspector", "")).strip(),
                    str(rec.get("synced_accept_no", "")).strip(),
                    now,
                ),
            )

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
    ) -> None:
        tx = (client_tx_id or "").strip() or None
        with self._conn() as conn:
            conn.execute(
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

    # ---- smt_pda_iqc_flow (2-PDA Warehouse <-> Quality Dept handoff & IQC log)
    def next_drill_accept_no(self) -> str:
        prefix = f"DRILL-{_dt.date.today().strftime('%m%d')}-"
        with self._conn() as conn:
            row = conn.execute(
                "SELECT accept_no FROM smt_pda_iqc_flow WHERE accept_no LIKE ? ORDER BY id DESC LIMIT 1",
                (prefix + "%",),
            ).fetchone()
            seq = 1
            if row:
                tail = str(row["accept_no"]).split("-")[-1]
                if tail.isdigit():
                    seq = int(tail) + 1
            return f"{prefix}{seq:03d}"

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
    ) -> dict[str, Any]:
        now = _now_iso()
        acc = (accept_no or "").strip()
        rec_i = int(record or 1)
        mode = (erp_mode or "dry_run").strip()
        with self._conn() as conn:
            conn.execute(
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
            row = conn.execute(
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
    ) -> dict[str, Any]:
        now = _now_iso()
        acc = (accept_no or "").strip()
        rec_i = int(record or 1)
        mode = (erp_mode or "dry_run").strip()
        res_c = (result or "").strip().lower()
        stage = "ready_putaway" if res_c == "pass" else "qc_rejected"
        disposition = "" if res_c == "pass" else "pending_warehouse"
        with self._conn() as conn:
            conn.execute(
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
            row = conn.execute(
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
        with self._conn() as conn:
            conn.execute(
                "UPDATE smt_pda_iqc_flow SET qms_sync_json = ?, updated_at = ? "
                "WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                (
                    json.dumps(qms_sync or {}, ensure_ascii=False),
                    now,
                    (accept_no or "").strip(),
                    int(record or 1),
                    (erp_mode or "dry_run").strip(),
                ),
            )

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
            rows = conn.execute(
                "SELECT qms_sync_json FROM smt_pda_iqc_flow WHERE erp_mode = ? AND qms_sync_json LIKE '%\"pending\"%'",
                (mode,),
            ).fetchall()
        cnt = 0
        for r in rows:
            try:
                data = json.loads(r["qms_sync_json"] or "{}")
            except Exception:
                continue
            if isinstance(data, dict) and data.get("status") == "pending":
                cnt += 1
        return cnt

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
        # Chunk to stay well below SQLite max bind parameter limit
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
    ) -> dict[str, Any] | None:
        now = _now_iso()
        acc = (accept_no or "").strip()
        rec_i = int(record or 1)
        mode = (erp_mode or "dry_run").strip()
        extra = " AND qc_result = 'pass'" if require_pass else ""
        with self._conn() as conn:
            conn.execute(
                f"UPDATE smt_pda_iqc_flow SET stage = 'completed', updated_at = ? "
                f"WHERE accept_no = ? AND record = ? AND erp_mode = ?{extra}",
                (now, acc, rec_i, mode),
            )
            row = conn.execute(
                "SELECT * FROM smt_pda_iqc_flow WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                (acc, rec_i, mode),
            ).fetchone()
            return dict(row) if row else None

    def resolve_exceptions_by_dedup_prefix(self, dedup_key: str, resolved_by: str, resolve_note: str = "") -> int:
        now = _now_iso()
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE smt_exceptions SET status='resolved', resolved_at=?, resolved_by=?, resolve_note=? "
                "WHERE status='open' AND dedup_key = ?",
                (now, resolved_by.strip(), resolve_note.strip(), dedup_key.strip()),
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
