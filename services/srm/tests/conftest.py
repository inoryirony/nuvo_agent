"""Shared test fixtures, in-memory protocol fakes, and full-DB snapshot helpers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from services.srm.engine import SrmEngine
from services.srm.store import BUSINESS_TABLES, SrmStore
from services.srm.types import (
    DocRecord,
    GatePolicy,
    InboundWriteResult,
    LineKey,
    NotificationMessage,
    PartnerRecord,
    PartnerStatus,
    PartnerType,
    PoLineSnapshot,
    QmsSupplierHistory,
    RoleLock,
    ScanLineInput,
)


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2027, 1, 5, 9, 0, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now

    def advance(self, **kwargs: Any) -> datetime:
        self._now += timedelta(**kwargs)
        return self._now


class FakeErpBridge:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.po_lines: dict[LineKey, PoLineSnapshot] = {}
        self.write_calls: list[tuple[str, tuple[ScanLineInput, ...], str]] = []
        self.fail_next_write: Exception | None = None
        self.write_hook: Any = None
        self._seq = 0

    def put_po_line(self, po: PoLineSnapshot) -> None:
        with self._lock:
            self.po_lines[LineKey(po.db, po.po_no, po.po_line_no)] = po

    def set_status(self, key: LineKey, status: str) -> None:
        with self._lock:
            po = self.po_lines[key]
            self.po_lines[key] = PoLineSnapshot(
                db=po.db,
                po_no=po.po_no,
                po_line_no=po.po_line_no,
                supplier_erp_code=po.supplier_erp_code,
                item_no=po.item_no,
                item_name=po.item_name,
                spec=po.spec,
                unit=po.unit,
                order_qty=po.order_qty,
                received_qty=po.received_qty,
                unit_price=po.unit_price,
                due_date=po.due_date,
                status=status,
                buyer_code=po.buyer_code,
            )

    def fetch_po_line(self, db: str, po_no: str, po_line_no: int) -> PoLineSnapshot | None:
        with self._lock:
            return self.po_lines.get(LineKey(db, po_no, po_line_no))

    def write_inbound(
        self,
        doc: DocRecord,
        scanned_lines: Sequence[ScanLineInput],
        *,
        idempotency_key: str,
    ) -> InboundWriteResult:
        if self.write_hook is not None:
            self.write_hook()
        with self._lock:
            if self.fail_next_write is not None:
                exc = self.fail_next_write
                self.fail_next_write = None
                raise exc
            self._seq += 1
            seq = self._seq
            self.write_calls.append((doc.doc_no, tuple(scanned_lines), idempotency_key))
            line_map = {ln.line_no: ln for ln in doc.lines}
            for sl in scanned_lines:
                orig = line_map[sl.line_no]
                key = LineKey(orig.ref_db, orig.ref_doc_no, orig.ref_line_no)
                po = self.po_lines[key]
                self.po_lines[key] = PoLineSnapshot(
                    db=po.db,
                    po_no=po.po_no,
                    po_line_no=po.po_line_no,
                    supplier_erp_code=po.supplier_erp_code,
                    item_no=po.item_no,
                    item_name=po.item_name,
                    spec=po.spec,
                    unit=po.unit,
                    order_qty=po.order_qty,
                    received_qty=po.received_qty + sl.actual_qty,
                    unit_price=po.unit_price,
                    due_date=po.due_date,
                    status=po.status,
                    buyer_code=po.buyer_code,
                )
            return InboundWriteResult(
                receipt_no=f"RC{seq:05d}",
                stock_draft_no=f"1001-{seq:05d}",
            )


class FakeQmsBridge:
    def __init__(self) -> None:
        self.histories: dict[tuple[str, str], QmsSupplierHistory] = {}

    def set_history(self, db: str, erp_code: str, hist: QmsSupplierHistory) -> None:
        self.histories[(db, erp_code)] = hist

    def get_supplier_history(self, db: str, supplier_erp_code: str) -> QmsSupplierHistory:
        return self.histories.get((db, supplier_erp_code), QmsSupplierHistory())


class FakeNotifier:
    def __init__(self) -> None:
        self.messages: list[NotificationMessage] = []
        self.fail_next: Exception | None = None

    def notify(self, msg: NotificationMessage) -> None:
        if self.fail_next is not None:
            exc = self.fail_next
            self.fail_next = None
            raise exc
        self.messages.append(msg)


def db_state_digest(db_path: Path) -> str:
    """Compute a bit-exact SHA-256 hash over every row of every business table."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        snapshot: dict[str, list[dict[str, Any]]] = {}
        for table in sorted(BUSINESS_TABLES):
            rows = conn.execute(f"SELECT * FROM {table};").fetchall()
            snapshot[table] = [dict(r) for r in rows]
        payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
    finally:
        conn.close()


def make_po(
    *,
    db: str = "newnuvo",
    po_no: str = "PO20270001",
    po_line_no: int = 1,
    supplier_erp_code: str = "SUP001",
    item_no: str = "CAP-0402-10UF",
    order_qty: Decimal = Decimal("100"),
    received_qty: Decimal = Decimal("0"),
    unit_price: Decimal = Decimal("0.1500"),
    due_date: date | None = None,
    status: str = "open",
    buyer_code: str = "",
) -> PoLineSnapshot:
    return PoLineSnapshot(
        db=db,
        po_no=po_no,
        po_line_no=po_line_no,
        supplier_erp_code=supplier_erp_code,
        item_no=item_no,
        item_name="Ceramic Capacitor",
        spec="0402 10uF",
        unit="PCS",
        order_qty=order_qty,
        received_qty=received_qty,
        unit_price=unit_price,
        due_date=due_date or date(2027, 1, 10),
        status=status,
        buyer_code=buyer_code,
    )


def make_env(
    tmp_path: Path, *, policy: GatePolicy | None = None
) -> tuple[SrmStore, SrmEngine, FakeErpBridge, FakeQmsBridge, FakeNotifier, FakeClock]:
    store = SrmStore(tmp_path / "collab.sqlite3")
    erp = FakeErpBridge()
    qms = FakeQmsBridge()
    notifier = FakeNotifier()
    clock = FakeClock()
    engine = SrmEngine(store, erp=erp, qms=qms, notifier=notifier, policy=policy, clock=clock)
    return store, engine, erp, qms, notifier, clock


def seed_supplier(
    engine: SrmEngine,
    *,
    partner_id: str = "sup_a",
    db: str = "newnuvo",
    erp_code: str = "SUP001",
    emails: Sequence[str] = ("ship@sup-a.example",),
    status: PartnerStatus = PartnerStatus.ACTIVE,
) -> PartnerRecord:
    return engine.register_partner(
        RoleLock.COLLAB_BUYER,
        partner_id=partner_id,
        partner_type=PartnerType.SUPPLIER,
        db=db,
        erp_code=erp_code,
        name=f"Supplier {erp_code}",
        allowed_emails=emails,
        status=status,
    )


@pytest.fixture()
def srm_env(
    tmp_path: Path,
) -> tuple[SrmStore, SrmEngine, FakeErpBridge, FakeQmsBridge, FakeNotifier, FakeClock]:
    return make_env(tmp_path)
