"""SQLite WAL storage for the 4-table SRM core with engine-level invariants."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from .types import (
    ACTIVE_RESERVATION_STATES,
    ZERO,
    DocLineRecord,
    DocRecord,
    DocStatus,
    DocType,
    EventRecord,
    GateLevel,
    LineKey,
    MatchSource,
    PartnerRecord,
    PartnerStatus,
    PartnerType,
    parse_decimal,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS partners (
    id TEXT PRIMARY KEY,
    partner_type TEXT NOT NULL CHECK (partner_type IN ('supplier', 'customer', 'outsource')),
    db TEXT NOT NULL,
    erp_code TEXT NOT NULL,
    name TEXT NOT NULL,
    allowed_emails_json TEXT NOT NULL,
    notify_channels_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
    created_at TEXT NOT NULL,
    UNIQUE (partner_type, db, erp_code)
);

CREATE TABLE IF NOT EXISTS collab_docs (
    doc_no TEXT PRIMARY KEY,
    doc_type TEXT NOT NULL CHECK (doc_type IN ('delivery_note', 'po_push', 'rma')),
    db TEXT NOT NULL,
    partner_id TEXT NOT NULL REFERENCES partners(id) ON DELETE RESTRICT,
    status TEXT NOT NULL CHECK (status IN (
        'pending_approval',
        'approved_ready',
        'arrived_pending_iqc',
        'in_iqc',
        'stocked',
        'rejected',
        'voided',
        'expired'
    )),
    gate_level TEXT NOT NULL CHECK (gate_level IN ('green', 'yellow', 'red')),
    version INTEGER NOT NULL CHECK (version >= 1),
    qr_token TEXT UNIQUE,
    source_channel TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    ai_review_json TEXT NOT NULL,
    erp_ref_json TEXT NOT NULL,
    extra_json TEXT NOT NULL,
    pdf_path TEXT NOT NULL DEFAULT '',
    expires_at TEXT,
    routed_buyer TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_collab_docs_source_ref
    ON collab_docs (doc_type, source_channel, source_ref);

CREATE INDEX IF NOT EXISTS idx_collab_docs_partner
    ON collab_docs (partner_id, status);

CREATE INDEX IF NOT EXISTS idx_collab_docs_expiry
    ON collab_docs (status, expires_at);

CREATE TABLE IF NOT EXISTS collab_doc_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_no TEXT NOT NULL REFERENCES collab_docs(doc_no) ON DELETE RESTRICT,
    line_no INTEGER NOT NULL CHECK (line_no >= 1),
    ref_db TEXT NOT NULL,
    ref_doc_no TEXT NOT NULL,
    ref_line_no INTEGER NOT NULL CHECK (ref_line_no >= 1),
    item_no TEXT NOT NULL,
    item_name TEXT NOT NULL,
    spec TEXT NOT NULL,
    unit TEXT NOT NULL,
    req_qty TEXT NOT NULL,
    actual_qty TEXT,
    diff_qty TEXT,
    diff_reason TEXT NOT NULL DEFAULT '',
    match_source TEXT NOT NULL CHECK (match_source IN ('exact_po_item', 'mpn_history', 'ai_inferred')),
    batch_no TEXT NOT NULL DEFAULT '',
    warehouse TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    qms_status TEXT NOT NULL DEFAULT '',
    extra_json TEXT NOT NULL,
    UNIQUE (doc_no, line_no)
);

CREATE INDEX IF NOT EXISTS idx_collab_doc_lines_ref
    ON collab_doc_lines (ref_db, ref_doc_no, ref_line_no);

CREATE TABLE IF NOT EXISTS collab_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_no TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    channel TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    idempotency_key TEXT,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_collab_events_idem
    ON collab_events (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_collab_events_doc
    ON collab_events (doc_no, id);

CREATE TRIGGER IF NOT EXISTS trg_collab_events_no_update
BEFORE UPDATE ON collab_events
BEGIN
    SELECT RAISE(ABORT, 'collab_events is append-only: UPDATE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_collab_events_no_delete
BEFORE DELETE ON collab_events
BEGIN
    SELECT RAISE(ABORT, 'collab_events is append-only: DELETE forbidden');
END;
"""

BUSINESS_TABLES: frozenset[str] = frozenset(
    {"partners", "collab_docs", "collab_doc_lines", "collab_events"}
)


def canonical_json(data: Any) -> str:
    """Serialize JSON deterministically for hashing and storage."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class SrmStore:
    """Thread-safe connection factory and SQL helper for the 4-table SRM SQLite database."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(SCHEMA_SQL)
        finally:
            conn.close()

    @contextmanager
    def read_conn(self) -> Generator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Generator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @staticmethod
    def list_business_tables(conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
        ).fetchall()
        return {str(r["name"]) for r in rows}

    @staticmethod
    def next_doc_no(conn: sqlite3.Connection, prefix: str, yyyymmdd: str) -> str:
        """Allocate a strictly monotonic, gap-free document number using numeric MAX (safe past 999)."""
        if not prefix.isalnum() or not yyyymmdd.isdigit() or len(yyyymmdd) != 8:
            raise ValueError(f"invalid doc_no prefix/date: {prefix!r}/{yyyymmdd!r}")
        head = f"{prefix}{yyyymmdd}-"
        offset = len(head) + 1
        row = conn.execute(
            """
            SELECT MAX(CAST(substr(doc_no, ?) AS INTEGER)) AS max_seq
            FROM collab_docs
            WHERE doc_no GLOB ?
              AND length(substr(doc_no, ?)) > 0
              AND substr(doc_no, ?) NOT GLOB '*[^0-9]*';
            """,
            (offset, f"{head}[0-9]*", offset, offset),
        ).fetchone()
        max_seq = 0 if row is None or row["max_seq"] is None else int(row["max_seq"])
        return f"{head}{max_seq + 1:03d}"

    @staticmethod
    def get_active_reserved_qty(
        conn: sqlite3.Connection,
        key: LineKey,
        *,
        exclude_doc_no: str | None = None,
    ) -> Decimal:
        """Exact Decimal sum of active reserved req_qty (never SQLite float SUM)."""
        active_vals = tuple(s.value for s in ACTIVE_RESERVATION_STATES)
        placeholders = ",".join("?" for _ in active_vals)
        params: list[Any] = [key.ref_db, key.ref_doc_no, key.ref_line_no, *active_vals]
        sql = (
            f"SELECT l.req_qty FROM collab_doc_lines l "
            f"JOIN collab_docs d ON d.doc_no = l.doc_no "
            f"WHERE l.ref_db = ? AND l.ref_doc_no = ? AND l.ref_line_no = ? "
            f"AND d.doc_type = 'delivery_note' "
            f"AND d.status IN ({placeholders})"
        )
        if exclude_doc_no is not None:
            sql += " AND d.doc_no != ?"
            params.append(exclude_doc_no)
        rows = conn.execute(sql, params).fetchall()
        total = ZERO
        for row in rows:
            total += parse_decimal(str(row["req_qty"]), field_name="req_qty")
        return total

    @staticmethod
    def get_partner(conn: sqlite3.Connection, partner_id: str) -> PartnerRecord | None:
        row = conn.execute("SELECT * FROM partners WHERE id = ?;", (partner_id,)).fetchone()
        if row is None:
            return None
        return _row_to_partner(row)

    @staticmethod
    def list_partners(conn: sqlite3.Connection) -> tuple[PartnerRecord, ...]:
        rows = conn.execute("SELECT * FROM partners ORDER BY id;").fetchall()
        return tuple(_row_to_partner(r) for r in rows)

    @staticmethod
    def get_doc(
        conn: sqlite3.Connection, doc_no: str, *, include_lines: bool = True
    ) -> DocRecord | None:
        row = conn.execute("SELECT * FROM collab_docs WHERE doc_no = ?;", (doc_no,)).fetchone()
        if row is None:
            return None
        lines = _fetch_doc_lines(conn, doc_no) if include_lines else ()
        return _row_to_doc(row, lines)

    @staticmethod
    def get_doc_by_source_ref(
        conn: sqlite3.Connection,
        doc_type: DocType,
        source_channel: str,
        source_ref: str,
    ) -> DocRecord | None:
        row = conn.execute(
            "SELECT * FROM collab_docs WHERE doc_type = ? AND source_channel = ? AND source_ref = ?;",
            (doc_type.value, source_channel, source_ref),
        ).fetchone()
        if row is None:
            return None
        return _row_to_doc(row, _fetch_doc_lines(conn, str(row["doc_no"])))

    @staticmethod
    def get_doc_by_qr(conn: sqlite3.Connection, qr_token: str) -> DocRecord | None:
        row = conn.execute("SELECT * FROM collab_docs WHERE qr_token = ?;", (qr_token,)).fetchone()
        if row is None:
            return None
        return _row_to_doc(row, _fetch_doc_lines(conn, str(row["doc_no"])))

    @staticmethod
    def list_docs_for_partner(
        conn: sqlite3.Connection, partner_id: str
    ) -> tuple[DocRecord, ...]:
        rows = conn.execute(
            "SELECT * FROM collab_docs WHERE partner_id = ? ORDER BY created_at, doc_no;",
            (partner_id,),
        ).fetchall()
        return tuple(_row_to_doc(r, _fetch_doc_lines(conn, str(r["doc_no"]))) for r in rows)

    @staticmethod
    def list_expirable_docs(
        conn: sqlite3.Connection, *, now_iso: str
    ) -> tuple[DocRecord, ...]:
        rows = conn.execute(
            """
            SELECT * FROM collab_docs
            WHERE doc_type = 'delivery_note'
              AND status = 'approved_ready'
              AND expires_at IS NOT NULL
              AND expires_at <= ?
            ORDER BY expires_at, doc_no;
            """,
            (now_iso,),
        ).fetchall()
        return tuple(_row_to_doc(r, _fetch_doc_lines(conn, str(r["doc_no"]))) for r in rows)

    @staticmethod
    def list_confirmed_po_pushes(
        conn: sqlite3.Connection, db: str, po_nos: Sequence[str]
    ) -> tuple[DocRecord, ...]:
        """Return confirmed require_ack PO_PUSH docs in confirmation order (oldest -> newest)."""
        wanted = {str(p).strip() for p in po_nos if str(p).strip()}
        if not wanted:
            return ()
        rows = conn.execute(
            """
            SELECT * FROM collab_docs
            WHERE doc_type = 'po_push'
              AND db = ?
              AND status = 'approved_ready'
            ORDER BY updated_at, created_at, doc_no;
            """,
            (db,),
        ).fetchall()
        matched: list[DocRecord] = []
        for row in rows:
            doc = _row_to_doc(row, _fetch_doc_lines(conn, str(row["doc_no"])))
            po_no = str(doc.extra.get("po_no") or doc.erp_ref.get("po_no") or "").strip()
            if po_no not in wanted or not doc.lines:
                continue
            if doc.extra.get("require_ack") and doc.extra.get("ack_state") != "confirmed":
                continue
            matched.append(doc)

        def _seq_key(doc: DocRecord) -> tuple[str, str, int, str]:
            parts = doc.doc_no.rsplit("-", 1)
            seq_num = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else 0
            return (doc.updated_at, doc.created_at, seq_num, doc.doc_no)

        matched.sort(key=_seq_key)
        return tuple(matched)

    @staticmethod
    def list_all_docs(conn: sqlite3.Connection) -> tuple[DocRecord, ...]:
        rows = conn.execute("SELECT * FROM collab_docs ORDER BY created_at, doc_no;").fetchall()
        return tuple(_row_to_doc(r, _fetch_doc_lines(conn, str(r["doc_no"]))) for r in rows)

    @staticmethod
    def get_event_by_idempotency_key(
        conn: sqlite3.Connection, idempotency_key: str
    ) -> EventRecord | None:
        row = conn.execute(
            "SELECT * FROM collab_events WHERE idempotency_key = ?;",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            return None
        return _row_to_event(row)

    @staticmethod
    def list_events(
        conn: sqlite3.Connection, doc_no: str | None = None
    ) -> tuple[EventRecord, ...]:
        if doc_no is None:
            rows = conn.execute("SELECT * FROM collab_events ORDER BY id;").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM collab_events WHERE doc_no = ? ORDER BY id;",
                (doc_no,),
            ).fetchall()
        return tuple(_row_to_event(r) for r in rows)

    @staticmethod
    def append_event(
        conn: sqlite3.Connection,
        *,
        doc_no: str,
        event_type: str,
        actor: str,
        channel: str,
        payload: dict[str, Any],
        created_at: str,
        idempotency_key: str | None = None,
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO collab_events (
                doc_no, event_type, actor, channel, payload_json, idempotency_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            (
                doc_no,
                event_type,
                actor,
                channel,
                canonical_json(payload),
                idempotency_key,
                created_at,
            ),
        )
        return int(cur.lastrowid or 0)


def _fetch_doc_lines(conn: sqlite3.Connection, doc_no: str) -> tuple[DocLineRecord, ...]:
    rows = conn.execute(
        "SELECT * FROM collab_doc_lines WHERE doc_no = ? ORDER BY line_no;",
        (doc_no,),
    ).fetchall()
    return tuple(_row_to_line(r) for r in rows)


def _row_to_partner(row: sqlite3.Row) -> PartnerRecord:
    return PartnerRecord(
        id=str(row["id"]),
        partner_type=PartnerType(str(row["partner_type"])),
        db=str(row["db"]),
        erp_code=str(row["erp_code"]),
        name=str(row["name"]),
        allowed_emails=tuple(json.loads(str(row["allowed_emails_json"]))),
        notify_channels=tuple(json.loads(str(row["notify_channels_json"]))),
        status=PartnerStatus(str(row["status"])),
        created_at=str(row["created_at"]),
    )


def _row_to_line(row: sqlite3.Row) -> DocLineRecord:
    actual_raw = row["actual_qty"]
    diff_raw = row["diff_qty"]
    return DocLineRecord(
        id=int(row["id"]),
        doc_no=str(row["doc_no"]),
        line_no=int(row["line_no"]),
        ref_db=str(row["ref_db"]),
        ref_doc_no=str(row["ref_doc_no"]),
        ref_line_no=int(row["ref_line_no"]),
        item_no=str(row["item_no"]),
        item_name=str(row["item_name"]),
        spec=str(row["spec"]),
        unit=str(row["unit"]),
        req_qty=parse_decimal(str(row["req_qty"]), field_name="req_qty"),
        actual_qty=(
            None
            if actual_raw is None
            else parse_decimal(str(actual_raw), field_name="actual_qty", allow_zero=True)
        ),
        diff_qty=(
            None
            if diff_raw is None
            else parse_decimal(
                str(diff_raw), field_name="diff_qty", allow_zero=True, allow_negative=True
            )
        ),
        diff_reason=str(row["diff_reason"]),
        match_source=MatchSource(str(row["match_source"])),
        batch_no=str(row["batch_no"]),
        warehouse=str(row["warehouse"]),
        location=str(row["location"]),
        qms_status=str(row["qms_status"]),
        extra=dict(json.loads(str(row["extra_json"]))),
    )


def _row_to_doc(row: sqlite3.Row, lines: tuple[DocLineRecord, ...]) -> DocRecord:
    qr_raw = row["qr_token"]
    expires_raw = row["expires_at"]
    return DocRecord(
        doc_no=str(row["doc_no"]),
        doc_type=DocType(str(row["doc_type"])),
        db=str(row["db"]),
        partner_id=str(row["partner_id"]),
        status=DocStatus(str(row["status"])),
        gate_level=GateLevel(str(row["gate_level"])),
        version=int(row["version"]),
        qr_token=None if qr_raw is None else str(qr_raw),
        source_channel=str(row["source_channel"]),
        source_ref=str(row["source_ref"]),
        payload_hash=str(row["payload_hash"]),
        ai_review=dict(json.loads(str(row["ai_review_json"]))),
        erp_ref=dict(json.loads(str(row["erp_ref_json"]))),
        extra=dict(json.loads(str(row["extra_json"]))),
        pdf_path=str(row["pdf_path"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        expires_at=None if expires_raw is None else str(expires_raw),
        routed_buyer=str(row["routed_buyer"]),
        lines=lines,
    )


def _row_to_event(row: sqlite3.Row) -> EventRecord:
    idem = row["idempotency_key"]
    return EventRecord(
        id=int(row["id"]),
        doc_no=str(row["doc_no"]),
        event_type=str(row["event_type"]),
        actor=str(row["actor"]),
        channel=str(row["channel"]),
        payload=dict(json.loads(str(row["payload_json"]))),
        idempotency_key=None if idem is None else str(idem),
        created_at=str(row["created_at"]),
    )


__all__ = ["BUSINESS_TABLES", "SCHEMA_SQL", "SrmStore", "canonical_json"]
