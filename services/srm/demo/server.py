"""Isolated local interactive HTTP server for the SRM Demo (100% pure stdlib)."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import mimetypes
import os
import re
import tempfile
import threading
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from ..engine import SrmEngine
from ..store import SrmStore, canonical_json
from ..types import (
    ZERO,
    DecisionKind,
    DocRecord,
    DocStatus,
    DocType,
    DraftLineInput,
    InboundWriteResult,
    LineKey,
    NotificationMessage,
    PartnerType,
    PoLineSnapshot,
    QmsSupplierHistory,
    RoleLock,
    ScanLineInput,
    SrmError,
    SubmitDraftRequest,
    UtcClock,
    ValidationError,
    format_decimal,
    parse_decimal,
)
from ..wechat import WeChatConfig, WeChatHttpBridge, WeChatHttpResponse, WeChatServiceNotifier
from .importer import (
    DELIVERY_TEMPLATE_HEADERS,
    DELIVERY_TEMPLATE_ROWS,
    MAX_UPLOAD_BYTES,
    PO_TEMPLATE_HEADERS,
    PO_TEMPLATE_ROWS,
    build_csv_template_bytes,
    build_xlsx_template_bytes,
    parse_delivery_import,
    parse_pasted_table,
    parse_po_import_rows,
    parse_spreadsheet_bytes,
)
from .sandbox_data import (
    DEFAULT_DEMO_POLICY,
    DEMO_START_UTC,
    SCENARIO_PRESETS,
    build_ai_review,
    parse_auth_status,
    parse_match_source,
    seed_demo_engine,
)
from .slip import render_delivery_slip_html, render_delivery_slip_pdf

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = 4_194_304


def _decode_b64_upload(raw_b64: str) -> bytes:
    cleaned = "".join(raw_b64.split())
    if not cleaned:
        return b""
    try:
        data = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValidationError("上传文件编码无效，请重新选择文件") from exc
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValidationError("上传文件超过 2 MB 上限")
    return data


def _serialize_po_snapshot(po: PoLineSnapshot) -> dict[str, Any]:
    return {
        "db": po.db,
        "po_no": po.po_no,
        "po_line_no": po.po_line_no,
        "supplier_erp_code": po.supplier_erp_code,
        "item_no": po.item_no,
        "item_name": po.item_name,
        "spec": po.spec,
        "unit": po.unit,
        "order_qty": format_decimal(po.order_qty),
        "received_qty": format_decimal(po.received_qty),
        "unit_price": format_decimal(po.unit_price),
        "due_date": po.due_date.isoformat(),
        "status": po.status,
        "buyer_code": po.buyer_code,
    }


def _deserialize_po_snapshot(raw: dict[str, Any]) -> PoLineSnapshot:
    return PoLineSnapshot(
        db=str(raw["db"]),
        po_no=str(raw["po_no"]),
        po_line_no=int(raw["po_line_no"]),
        supplier_erp_code=str(raw["supplier_erp_code"]),
        item_no=str(raw["item_no"]),
        item_name=str(raw.get("item_name") or raw["item_no"]),
        spec=str(raw.get("spec") or ""),
        unit=str(raw.get("unit") or "PCS"),
        order_qty=parse_decimal(raw["order_qty"], field_name="order_qty"),
        received_qty=parse_decimal(raw.get("received_qty") or "0", field_name="received_qty", allow_zero=True),
        unit_price=parse_decimal(raw.get("unit_price") or "0", field_name="unit_price", allow_zero=True),
        due_date=date.fromisoformat(str(raw["due_date"])),
        status=str(raw.get("status") or "open"),
        buyer_code=str(raw.get("buyer_code") or ""),
    )


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".srm_tmp_", suffix=".json", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _parse_bool(raw: Any, field_name: str, *, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValidationError(f"invalid boolean for {field_name}: {raw!r}")


class DemoClock:
    def __init__(self, start: datetime = DEMO_START_UTC) -> None:
        self._now = start

    def now_utc(self) -> datetime:
        return self._now

    def advance_days(self, days: int) -> datetime:
        self._now += timedelta(days=days)
        return self._now

    def reset(self) -> None:
        self._now = DEMO_START_UTC


class DemoErpBridge:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.po_lines: dict[LineKey, PoLineSnapshot] = {}
        self.receipts: list[dict[str, Any]] = []
        self._seq = 0

    def reset(self) -> None:
        with self._lock:
            self.po_lines.clear()
            self.receipts.clear()
            self._seq = 0

    def put_po_line(self, po: PoLineSnapshot) -> None:
        with self._lock:
            self.po_lines[LineKey(po.db, po.po_no, po.po_line_no)] = po

    def fetch_po_line(self, db: str, po_no: str, po_line_no: int) -> PoLineSnapshot | None:
        with self._lock:
            return self.po_lines.get(LineKey(db, po_no, po_line_no))

    def list_pos(self) -> list[PoLineSnapshot]:
        with self._lock:
            return sorted(self.po_lines.values(), key=lambda p: (p.db, p.po_no, p.po_line_no))

    def mutate_po(
        self,
        key: LineKey,
        *,
        status: str | None = None,
        order_qty: Decimal | None = None,
        add_received_qty: Decimal | None = None,
    ) -> PoLineSnapshot:
        with self._lock:
            po = self.po_lines.get(key)
            if po is None:
                raise ValidationError(f"PO line not found: {key.ref_doc_no}#{key.ref_line_no}")
            new_recv = po.received_qty + (add_received_qty or Decimal("0"))
            new_order = order_qty if order_qty is not None else po.order_qty
            updated = PoLineSnapshot(
                db=po.db,
                po_no=po.po_no,
                po_line_no=po.po_line_no,
                supplier_erp_code=po.supplier_erp_code,
                item_no=po.item_no,
                item_name=po.item_name,
                spec=po.spec,
                unit=po.unit,
                order_qty=new_order,
                received_qty=new_recv,
                unit_price=po.unit_price,
                due_date=po.due_date,
                status=status if status is not None else po.status,
                buyer_code=po.buyer_code,
            )
            self.po_lines[key] = updated
            return updated

    def write_inbound(
        self,
        doc: DocRecord,
        scanned_lines: Sequence[ScanLineInput],
        *,
        idempotency_key: str,
    ) -> InboundWriteResult:
        with self._lock:
            self._seq += 1
            seq = self._seq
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
            receipt_no = f"RC{seq:05d}"
            stock_draft_no = f"1001-{seq:05d}"
            self.receipts.append(
                {
                    "receipt_no": receipt_no,
                    "stock_draft_no": stock_draft_no,
                    "doc_no": doc.doc_no,
                    "idempotency_key": idempotency_key,
                    "lines": [
                        {"line_no": s.line_no, "actual_qty": format_decimal(s.actual_qty), "warehouse": s.warehouse, "location": s.location}
                        for s in scanned_lines
                    ],
                }
            )
            return InboundWriteResult(receipt_no=receipt_no, stock_draft_no=stock_draft_no)


class DemoQmsBridge:
    def __init__(self) -> None:
        self.histories: dict[tuple[str, str], QmsSupplierHistory] = {}

    def reset(self) -> None:
        self.histories.clear()

    def set_history(self, db: str, erp_code: str, hist: QmsSupplierHistory) -> None:
        self.histories[(db, erp_code)] = hist

    def get_supplier_history(self, db: str, supplier_erp_code: str) -> QmsSupplierHistory:
        return self.histories.get((db, supplier_erp_code), QmsSupplierHistory())


class DemoNotifier:
    def __init__(self) -> None:
        self.messages: list[dict[str, str]] = []
        self.fail_enabled = False

    def reset(self) -> None:
        self.messages.clear()
        self.fail_enabled = False

    def notify(self, msg: NotificationMessage) -> None:
        if self.fail_enabled:
            raise RuntimeError("模拟通知故障：钉钉/SMTP 暂时不可达")
        self.messages.append(
            {
                "channel": msg.channel,
                "recipient": msg.recipient,
                "subject": msg.subject,
                "body": msg.body,
                "doc_no": msg.doc_no,
                "event_type": msg.event_type,
            }
        )


def _default_db_path() -> Path:
    return Path(tempfile.gettempdir()) / "srm-local-demo" / "srm_demo.sqlite3"


def _serialize_doc(doc: DocRecord) -> dict[str, Any]:
    return {
        "doc_no": doc.doc_no,
        "doc_type": doc.doc_type.value,
        "db": doc.db,
        "partner_id": doc.partner_id,
        "status": doc.status.value,
        "gate_level": doc.gate_level.value,
        "version": doc.version,
        "qr_token": doc.qr_token,
        "source_channel": doc.source_channel,
        "source_ref": doc.source_ref,
        "ai_review": doc.ai_review,
        "erp_ref": doc.erp_ref,
        "extra": doc.extra,
        "expires_at": doc.expires_at,
        "routed_buyer": doc.routed_buyer,
        "created_at": doc.created_at,
        "updated_at": doc.updated_at,
        "lines": [
            {
                "line_no": ln.line_no,
                "ref_db": ln.ref_db,
                "ref_doc_no": ln.ref_doc_no,
                "ref_line_no": ln.ref_line_no,
                "item_no": ln.item_no,
                "item_name": ln.item_name,
                "spec": ln.spec,
                "unit": ln.unit,
                "req_qty": format_decimal(ln.req_qty),
                "actual_qty": None if ln.actual_qty is None else format_decimal(ln.actual_qty),
                "diff_qty": None if ln.diff_qty is None else format_decimal(ln.diff_qty),
                "diff_reason": ln.diff_reason,
                "warehouse": ln.warehouse,
                "location": ln.location,
                "batch_no": ln.batch_no,
            }
            for ln in doc.lines
        ],
    }


def _parse_int(raw: Any, field_name: str, *, default: int = 1, minimum: int = 1) -> int:
    if raw in (None, ""):
        return default
    if isinstance(raw, bool):
        raise ValidationError(f"{field_name} must be an integer")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field_name} must be an integer") from exc
    if val < minimum:
        raise ValidationError(f"{field_name} must be >= {minimum}")
    return val


def _safe_enum(enum_cls: type[Any], raw: str, field_name: str) -> Any:
    try:
        return enum_cls(raw)
    except ValueError as exc:
        raise ValidationError(f"invalid {field_name}: {raw!r}") from exc


def _parse_draft_lines(db: str, raw_lines: Any) -> tuple[DraftLineInput, ...]:
    if not isinstance(raw_lines, list) or not raw_lines:
        raise ValidationError("lines must be a non-empty array")
    out: list[DraftLineInput] = []
    for item in raw_lines:
        if not isinstance(item, dict):
            raise ValidationError("each line must be an object")
        price_raw = item.get("claimed_unit_price")
        price = None if price_raw in (None, "") else parse_decimal(price_raw, field_name="claimed_unit_price", allow_zero=True)
        try:
            ms = parse_match_source(item.get("match_source"))
        except ValueError as exc:
            raise ValidationError(f"invalid match_source: {item.get('match_source')!r}") from exc
        out.append(
            DraftLineInput(
                ref_db=str(item.get("ref_db") or db),
                ref_doc_no=str(item.get("po_no") or "").strip(),
                ref_line_no=_parse_int(item.get("po_line_no"), "po_line_no"),
                item_no=str(item.get("item_no") or "").strip(),
                req_qty=parse_decimal(item.get("req_qty"), field_name="req_qty"),
                match_source=ms,
                claimed_unit_price=price,
                warehouse=str(item.get("warehouse") or "").strip(),
                batch_no=str(item.get("batch_no") or "").strip(),
            )
        )
    return tuple(out)


def _parse_scan_lines(raw_lines: Any) -> tuple[ScanLineInput, ...]:
    if not isinstance(raw_lines, list) or not raw_lines:
        raise ValidationError("lines must be a non-empty array")
    out: list[ScanLineInput] = []
    for item in raw_lines:
        if not isinstance(item, dict):
            raise ValidationError("each scan line must be an object")
        out.append(
            ScanLineInput(
                line_no=_parse_int(item.get("line_no"), "line_no"),
                actual_qty=parse_decimal(item.get("actual_qty"), field_name="actual_qty", allow_zero=True),
                diff_reason=str(item.get("diff_reason") or "").strip(),
                warehouse=str(item.get("warehouse") or "").strip(),
                location=str(item.get("location") or "").strip(),
                batch_no=str(item.get("batch_no") or "").strip(),
            )
        )
    return tuple(out)


class DemoSession:
    """Thread-safe container holding the isolated sandbox SRM database and fakes."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = (db_path or _default_db_path()).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.imported_pos_path = self.db_path.with_name(f"{self.db_path.stem}.imported_pos.json")
        self.lock = threading.Lock()
        self.clock = DemoClock()
        self.erp = DemoErpBridge()
        self.qms = DemoQmsBridge()
        self.notifier = DemoNotifier()
        self.policy = DEFAULT_DEMO_POLICY
        self.store = SrmStore(self.db_path)
        self.wechat = WeChatHttpBridge(
            store=self.store,
            config=WeChatConfig.from_env(),
            clock=UtcClock(),
        )
        self.engine = self._build_engine()
        self._seed_if_empty()

    def _build_engine(self) -> SrmEngine:
        notifier: Any = (
            WeChatServiceNotifier(
                self.store,
                self.wechat.client,
                fallback=self.notifier,
                clock=UtcClock(),
            )
            if self.wechat.config.is_api_configured
            else self.notifier
        )
        return SrmEngine(
            self.store,
            erp=self.erp,
            qms=self.qms,
            notifier=notifier,
            policy=self.policy,
            clock=self.clock,
        )

    def _load_imported_pos(self) -> dict[str, dict[str, Any]]:
        if not self.imported_pos_path.exists():
            return {}
        try:
            data = json.loads(self.imported_pos_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _restore_imported_pos(self) -> None:
        for raw_po in self._load_imported_pos().values():
            if isinstance(raw_po, dict):
                self.erp.put_po_line(_deserialize_po_snapshot(raw_po))

    def _replay_received_quantities(self) -> None:
        with self.store.read_conn() as conn:
            for doc in self.store.list_all_docs(conn):
                for ln in doc.lines:
                    if ln.actual_qty is not None and ln.actual_qty > Decimal("0"):
                        key = LineKey(ln.ref_db, ln.ref_doc_no, ln.ref_line_no)
                        if self.erp.fetch_po_line(key.ref_db, key.ref_doc_no, key.ref_line_no) is not None:
                            self.erp.mutate_po(key, add_received_qty=ln.actual_qty)

    def _seed_if_empty(self) -> None:
        with self.store.read_conn() as conn:
            has_partners = bool(self.store.list_partners(conn))
        if not has_partners:
            seed_demo_engine(self.engine, self.erp, self.qms)
            self._restore_imported_pos()
            return
        self.erp.reset()
        self.qms.reset()
        from .sandbox_data import POS_SEED, SUPPLIERS_SEED

        for po in POS_SEED:
            self.erp.put_po_line(po)
        self._restore_imported_pos()
        self._replay_received_quantities()
        for sup in SUPPLIERS_SEED:
            self.qms.set_history(
                sup["db"],
                sup["erp_code"],
                QmsSupplierHistory(recent_reject_count=int(sup["qms_recent_rejects"])),
            )

    def reset(self) -> dict[str, Any]:
        with self.lock:
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{self.db_path}{suffix}")
                if p.exists():
                    p.unlink()
            if self.imported_pos_path.exists():
                self.imported_pos_path.unlink(missing_ok=True)
            self.clock.reset()
            self.erp.reset()
            self.qms.reset()
            self.notifier.reset()
            self.policy = DEFAULT_DEMO_POLICY
            self.store = SrmStore(self.db_path)
            self.wechat = WeChatHttpBridge(
                store=self.store,
                config=self.wechat.config,
                client=self.wechat.client,
                clock=UtcClock(),
            )
            self.engine = self._build_engine()
            seed_demo_engine(self.engine, self.erp, self.qms)
            return self._snapshot_locked()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        with self.store.read_conn() as conn:
            partners = self.store.list_partners(conn)
            docs = self.store.list_all_docs(conn)
            events = self.store.list_events(conn)
            po_ack_map: dict[str, dict[str, Any]] = {}
            for d in docs:
                if d.doc_type != DocType.PO_PUSH or d.status == DocStatus.VOIDED:
                    continue
                po_no = str(d.extra.get("po_no") or d.erp_ref.get("po_no") or "").strip()
                if not po_no:
                    continue
                po_ack_map[f"{d.db}|{po_no}"] = {
                    "doc_no": d.doc_no,
                    "partner_id": d.partner_id,
                    "status": d.status.value,
                    "ack_state": str(d.extra.get("ack_state") or "confirmed"),
                    "promised_schedule": list(d.extra.get("promised_schedule") or []),
                    "ack_diff_reasons": list(d.extra.get("ack_diff_reasons") or []),
                    "supplier_note": str(d.extra.get("supplier_note") or ""),
                    "po_due_dates": dict(d.extra.get("po_due_dates") or {}),
                    "routed_buyer": d.routed_buyer,
                }
            po_rows = []
            for po in self.erp.list_pos():
                key = LineKey(po.db, po.po_no, po.po_line_no)
                reserved = self.store.get_active_reserved_qty(conn, key)
                avail = po.order_qty - po.received_qty - reserved
                ack_info = po_ack_map.get(f"{po.db}|{po.po_no}")
                po_rows.append(
                    {
                        "db": po.db,
                        "po_no": po.po_no,
                        "po_line_no": po.po_line_no,
                        "supplier_erp_code": po.supplier_erp_code,
                        "item_no": po.item_no,
                        "item_name": po.item_name,
                        "spec": po.spec,
                        "unit": po.unit,
                        "order_qty": format_decimal(po.order_qty),
                        "received_qty": format_decimal(po.received_qty),
                        "reserved_qty": format_decimal(reserved),
                        "available_qty": format_decimal(avail),
                        "due_date": po.due_date.isoformat(),
                        "status": po.status,
                        "buyer_code": po.buyer_code,
                        "ack_state": ack_info["ack_state"] if ack_info else "unpushed",
                        "ack_doc_no": ack_info["doc_no"] if ack_info else "",
                        "invariant_ok": (po.received_qty + reserved) <= po.order_qty,
                    }
                )
        direct_ids = set(self.policy.direct_approve_partner_ids)
        return {
            "now_utc": self.clock.now_utc().isoformat(),
            "isolation": {
                "mode": "local_sandbox_only",
                "db_path": str(self.db_path),
                "aide_coupled": False,
                "erp_coupled": False,
            },
            "notifier_fail_enabled": self.notifier.fail_enabled,
            "policy": {
                "auto_approve_green": self.policy.auto_approve_green,
                "direct_approve_partner_ids": list(self.policy.direct_approve_partner_ids),
                "require_po_ack_for_green": self.policy.require_po_ack_for_green,
                "green_tolerance_pct": format_decimal(self.policy.green_tolerance_pct),
                "yellow_max_over_pct": format_decimal(self.policy.yellow_max_over_pct),
                "min_green_confidence": format_decimal(self.policy.min_green_confidence),
                "max_recent_qms_rejects": self.policy.max_recent_qms_rejects,
                "approved_expiry_days": self.policy.approved_expiry_days,
                "default_warehouse": self.policy.default_warehouse,
                "require_email_auth_for_green": self.policy.require_email_auth_for_green,
                "recheck_erp_before_scan": self.policy.recheck_erp_before_scan,
                "buyer_route_map": [{"erp_code": k, "recipient": v} for k, v in self.policy.buyer_route_map],
                "fallback_buyer_recipient": self.policy.fallback_buyer_recipient,
            },
            "partners": [
                {
                    "id": p.id,
                    "db": p.db,
                    "erp_code": p.erp_code,
                    "name": p.name,
                    "allowed_emails": list(p.allowed_emails),
                    "notify_channels": list(p.notify_channels),
                    "direct_approved": p.id in direct_ids,
                    "status": p.status.value,
                }
                for p in partners
            ],
            "erp_po_ledger": po_rows,
            "po_ack_map": po_ack_map,
            "po_pushes": [_serialize_doc(d) for d in reversed(docs) if d.doc_type == DocType.PO_PUSH],
            "receipts": list(reversed(self.erp.receipts)),
            "docs": [_serialize_doc(d) for d in reversed(docs)],
            "events": [
                {
                    "event_id": e.id,
                    "doc_no": e.doc_no,
                    "event_type": e.event_type,
                    "actor": e.actor,
                    "channel": e.channel,
                    "payload": e.payload,
                    "created_at": e.created_at,
                }
                for e in reversed(events[-120:])
            ],
            "notifications": list(reversed(self.notifier.messages[-40:])),
            "presets": list(SCENARIO_PRESETS),
        }

    def update_policy(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            raw_direct = body.get("direct_approve_partner_ids")
            if raw_direct is None:
                direct_ids = self.policy.direct_approve_partner_ids
            elif isinstance(raw_direct, list):
                cleaned: list[str] = []
                with self.store.read_conn() as conn:
                    for item in raw_direct:
                        pid = str(item).strip()
                        if not pid:
                            continue
                        if self.store.get_partner(conn, pid) is None:
                            raise ValidationError(f"partner not found: {pid}")
                        if pid not in cleaned:
                            cleaned.append(pid)
                direct_ids = tuple(cleaned)
            else:
                raise ValidationError("direct_approve_partner_ids must be a list")
            self.policy = replace(
                self.policy,
                green_tolerance_pct=parse_decimal(
                    body.get("green_tolerance_pct", self.policy.green_tolerance_pct),
                    field_name="green_tolerance_pct",
                    allow_zero=True,
                ),
                yellow_max_over_pct=parse_decimal(
                    body.get("yellow_max_over_pct", self.policy.yellow_max_over_pct),
                    field_name="yellow_max_over_pct",
                    allow_zero=True,
                ),
                min_green_confidence=parse_decimal(
                    body.get("min_green_confidence", self.policy.min_green_confidence),
                    field_name="min_green_confidence",
                    allow_zero=True,
                ),
                max_recent_qms_rejects=_parse_int(body.get("max_recent_qms_rejects"), "max_recent_qms_rejects", default=self.policy.max_recent_qms_rejects, minimum=0),
                auto_approve_green=_parse_bool(
                    body.get("auto_approve_green"), "auto_approve_green", default=self.policy.auto_approve_green
                ),
                direct_approve_partner_ids=direct_ids,
                require_po_ack_for_green=_parse_bool(
                    body.get("require_po_ack_for_green"),
                    "require_po_ack_for_green",
                    default=self.policy.require_po_ack_for_green,
                ),
                require_email_auth_for_green=_parse_bool(
                    body.get("require_email_auth_for_green"),
                    "require_email_auth_for_green",
                    default=self.policy.require_email_auth_for_green,
                ),
                approved_expiry_days=_parse_int(body.get("approved_expiry_days"), "approved_expiry_days", default=self.policy.approved_expiry_days, minimum=1),
                default_warehouse=str(body.get("default_warehouse", self.policy.default_warehouse)).strip() or "01",
                recheck_erp_before_scan=_parse_bool(
                    body.get("recheck_erp_before_scan"),
                    "recheck_erp_before_scan",
                    default=self.policy.recheck_erp_before_scan,
                ),
            )
            self.engine = self._build_engine()
            return self._snapshot_locked()

    def toggle_direct_whitelist(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            pid = str(body.get("partner_id") or "").strip()
            if not pid:
                raise ValidationError("partner_id is required")
            with self.store.read_conn() as conn:
                if self.store.get_partner(conn, pid) is None:
                    raise ValidationError(f"partner not found: {pid}")
            current = list(self.policy.direct_approve_partner_ids)
            enabled = body.get("enabled")
            want_on = (pid not in current) if enabled is None else _parse_bool(enabled, "enabled", default=True)
            if want_on and pid not in current:
                current.append(pid)
            elif not want_on and pid in current:
                current.remove(pid)
            self.policy = replace(self.policy, direct_approve_partner_ids=tuple(current))
            self.engine = self._build_engine()
            return {
                "ok": True,
                "partner_id": pid,
                "enabled": pid in self.policy.direct_approve_partner_ids,
                "direct_approve_partner_ids": list(self.policy.direct_approve_partner_ids),
                "state": self._snapshot_locked(),
            }

    def po_push(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            db = str(body.get("db") or "newnuvo").strip() or "newnuvo"
            po_no = str(body.get("po_no") or "").strip()
            if not po_no:
                raise ValidationError("po_no is required")
            matching_pos = [po for po in self.erp.list_pos() if po.db == db and po.po_no == po_no]
            open_pos = [po for po in matching_pos if po.status == "open" and (po.order_qty - po.received_qty) > ZERO]
            partner_id = str(body.get("partner_id") or "").strip()
            if not partner_id:
                po_head = open_pos[0] if open_pos else (matching_pos[0] if matching_pos else None)
                if po_head is None:
                    raise ValidationError(f"PO not found: {db}:{po_no}")
                with self.store.read_conn() as conn:
                    match = next(
                        (
                            p
                            for p in self.store.list_partners(conn)
                            if p.db == db and p.erp_code.lower() == po_head.supplier_erp_code.lower()
                        ),
                        None,
                    )
                if match is None:
                    raise ValidationError(f"no partner registered for supplier {po_head.supplier_erp_code}")
                partner_id = match.id
            raw_line_nos = body.get("po_line_nos")
            if raw_line_nos is not None and not isinstance(raw_line_nos, list):
                raise ValidationError("po_line_nos must be a list of positive integers")
            if isinstance(raw_line_nos, list):
                if not raw_line_nos:
                    raise ValidationError("po_line_nos cannot be empty")
                po_line_nos: list[int] | None = [_parse_int(x, "po_line_nos item") for x in raw_line_nos]
            elif open_pos:
                po_line_nos = [po.po_line_no for po in open_pos]
            elif matching_pos:
                po_line_nos = [matching_pos[0].po_line_no]
            else:
                po_line_nos = None
            doc = self.engine.push_po(
                RoleLock.COLLAB_BUYER,
                db=db,
                partner_id=partner_id,
                po_no=po_no,
                actor=str(body.get("actor") or "demo_buyer").strip(),
                idempotency_key=str(body.get("idempotency_key") or f"push-{uuid.uuid4().hex[:10]}"),
                po_line_nos=po_line_nos,
                require_ack=True,
            )
            return {"ok": True, "doc": _serialize_doc(doc), "state": self._snapshot_locked()}

    def po_ack(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            doc_no = str(body.get("doc_no") or "").strip()
            if not doc_no:
                raise ValidationError("doc_no is required")
            partner_id = str(body.get("partner_id") or "").strip()
            if not partner_id:
                with self.store.read_conn() as conn:
                    orig = self.store.get_doc(conn, doc_no, include_lines=False)
                if orig is None:
                    raise ValidationError(f"doc not found: {doc_no}")
                partner_id = orig.partner_id
            raw_batches = body.get("promised_batches")
            if raw_batches is not None and not isinstance(raw_batches, list):
                raise ValidationError("promised_batches must be a list")
            doc = self.engine.ack_po(
                RoleLock.COLLAB_INTAKE_AI,
                doc_no=doc_no,
                partner_id=partner_id,
                actor=str(body.get("actor") or "supplier_wechat_h5").strip(),
                idempotency_key=str(body.get("idempotency_key") or f"ack-{uuid.uuid4().hex[:10]}"),
                promised_batches=raw_batches,
                note=str(body.get("note") or ""),
                source_channel=str(body.get("source_channel") or "portal_authenticated").strip(),
            )
            return {"ok": True, "doc": _serialize_doc(doc), "state": self._snapshot_locked()}

    def _submit_draft_locked(self, body: dict[str, Any]) -> dict[str, Any]:
        db = str(body.get("db") or "newnuvo").strip()
        eta_raw = str(body.get("eta_date") or "").strip()
        try:
            eta_val = date.fromisoformat(eta_raw) if eta_raw else None
        except ValueError as exc:
            raise ValidationError(f"invalid eta_date: {eta_raw!r}") from exc
        try:
            auth_val = parse_auth_status(body.get("email_auth_status"))
        except ValueError as exc:
            raise ValidationError(f"invalid email_auth_status: {body.get('email_auth_status')!r}") from exc
        src_ref = str(body.get("source_ref") or f"demo-{uuid.uuid4().hex[:10]}").strip()
        req = SubmitDraftRequest(
            db=db,
            partner_id=str(body.get("partner_id") or "").strip(),
            doc_type=DocType.DELIVERY_NOTE,
            source_channel=str(body.get("source_channel") or "email").strip(),
            source_ref=src_ref,
            actor=str(body.get("actor") or "demo_intake").strip(),
            sender_email=str(body.get("sender_email") or "").strip() or None,
            eta_date=eta_val,
            ai_review=build_ai_review(str(body.get("ai_mode") or "none")),
            email_auth_status=auth_val,
            in_reply_to_po_thread=bool(body.get("in_reply_to_po_thread", False)),
            structured_template_verified=bool(body.get("structured_template_verified", False)),
            email_body_raw=str(body.get("email_body_raw") or ""),
            lines=_parse_draft_lines(db, body.get("lines")),
        )
        doc = self.engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, req)
        return {"ok": True, "doc": _serialize_doc(doc), "state": self._snapshot_locked()}

    def submit_draft(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            return self._submit_draft_locked(body)

    def _ensure_partner_for_import(
        self, db: str, erp_code: str, name: str, email_addr: str
    ) -> tuple[bool, str]:
        with self.store.read_conn() as conn:
            partners = self.store.list_partners(conn)
        existing = next((p for p in partners if p.db == db and p.erp_code.lower() == erp_code.lower()), None)
        clean_email = email_addr.strip().lower()
        if existing is not None:
            if clean_email and clean_email not in {e.lower() for e in existing.allowed_emails}:
                updated_emails = sorted({*existing.allowed_emails, clean_email})
                with self.store.write_tx() as conn:
                    conn.execute(
                        "UPDATE partners SET allowed_emails_json = ? WHERE id = ?;",
                        (canonical_json(updated_emails), existing.id),
                    )
            return False, existing.erp_code
        slug = re.sub(r"[^a-z0-9]+", "_", erp_code.lower()).strip("_")
        suffix = hashlib.sha256(f"{db}:{erp_code}".encode()).hexdigest()[:6]
        pid = f"imp_{slug}_{suffix}" if slug else f"imp_{suffix}"
        emails = (clean_email,) if clean_email else (f"import_{suffix}@demo.example",)
        self.engine.register_partner(
            RoleLock.COLLAB_BUYER,
            partner_id=pid,
            partner_type=PartnerType.SUPPLIER,
            db=db,
            erp_code=erp_code,
            name=name or erp_code,
            allowed_emails=emails,
            notify_channels=("wechat_service", "email"),
        )
        return True, erp_code

    def import_po(self, body: dict[str, Any]) -> dict[str, Any]:
        filename = str(body.get("filename") or "").strip()
        raw_b64 = str(body.get("content_b64") or "")
        raw_text = str(body.get("raw_text") or "")
        db = str(body.get("db") or "newnuvo").strip() or "newnuvo"

        if raw_b64.strip():
            rows = parse_spreadsheet_bytes(_decode_b64_upload(raw_b64), filename or "po.xlsx")
        elif raw_text.strip():
            rows = parse_pasted_table(raw_text)
        else:
            raise ValidationError("请上传采购订单表格（.xlsx/.csv）或在文本框粘贴表格内容")

        with self.lock:
            default_due = self.clock.now_utc().date() + timedelta(days=7)
            parsed_items, warnings = parse_po_import_rows(rows, default_db=db, default_due_date=default_due)
            persisted = self._load_imported_pos()
            new_partners = 0
            for item in parsed_items:
                created, canonical_code = self._ensure_partner_for_import(
                    item["db"], item["supplier_erp_code"], item["supplier_name"], item["sender_email"]
                )
                if created:
                    new_partners += 1
                item["supplier_erp_code"] = canonical_code
                snap = _deserialize_po_snapshot(item)
                self.erp.put_po_line(snap)
                persisted[f"{snap.db}|{snap.po_no}|{snap.po_line_no}"] = _serialize_po_snapshot(snap)
            _atomic_write_json(self.imported_pos_path, persisted)
            return {
                "ok": True,
                "imported_pos": len(parsed_items),
                "imported_partners": new_partners,
                "warnings": warnings,
                "state": self._snapshot_locked(),
            }

    def import_delivery(self, body: dict[str, Any]) -> dict[str, Any]:
        filename = str(body.get("filename") or "").strip()
        raw_b64 = str(body.get("content_b64") or "")
        raw_text = str(body.get("raw_text") or "")
        mode = str(body.get("mode") or "preview").strip().lower()
        raw_bytes = _decode_b64_upload(raw_b64) if raw_b64.strip() else None

        overrides: dict[str, Any] = {}
        for k in ("partner_id", "sender_email", "email_auth_status", "in_reply_to_po_thread"):
            if body.get(k) not in (None, ""):
                overrides[k] = body[k]

        with self.lock:
            with self.store.read_conn() as conn:
                partners = list(self.store.list_partners(conn))
            po_lines = self.erp.list_pos()
            default_eta = self.clock.now_utc().date() + timedelta(days=3)
            parsed = parse_delivery_import(
                filename=filename,
                raw_bytes=raw_bytes,
                raw_text=raw_text,
                partners=partners,
                po_lines=po_lines,
                default_eta=default_eta,
                overrides=overrides,
            )
            if mode == "submit":
                if not parsed["can_submit"]:
                    hint = "；".join(parsed["warnings"]) or "未能识别出有效的采购订单明细或对应供应商，请先点「先识别填到表单」核对"
                    raise ValidationError(hint)
                payload = dict(parsed["parsed_payload"])
                payload["source_ref"] = f"imp-{uuid.uuid4().hex[:10]}-{filename[:24]}" if filename else f"imp-{uuid.uuid4().hex[:10]}"
                sub = self._submit_draft_locked(payload)
                return {
                    "ok": True,
                    "doc": sub["doc"],
                    "parsed_payload": payload,
                    "summary": parsed["summary"],
                    "warnings": parsed["warnings"],
                    "state": sub["state"],
                }
            return {
                "ok": True,
                "parsed_payload": parsed["parsed_payload"],
                "summary": parsed["summary"],
                "warnings": parsed["warnings"],
                "can_submit": parsed["can_submit"],
                "source_kind": parsed["source_kind"],
                "state": self._snapshot_locked(),
            }

    def decide(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            doc_no = str(body.get("doc_no") or "").strip()
            kind = _safe_enum(DecisionKind, str(body.get("decision") or "approve").strip().lower(), "decision")
            revised = None
            if kind == DecisionKind.MODIFY_APPROVE:
                with self.store.read_conn() as conn:
                    orig = self.store.get_doc(conn, doc_no)
                if orig is None:
                    raise ValidationError(f"doc not found: {doc_no}")
                revised = _parse_draft_lines(orig.db, body.get("revised_lines"))
            doc = self.engine.decide(
                RoleLock.COLLAB_BUYER,
                doc_no=doc_no,
                decision=kind,
                actor=str(body.get("actor") or "demo_buyer").strip(),
                reason=str(body.get("reason") or "沙箱人工复核").strip(),
                idempotency_key=str(body.get("idempotency_key") or f"dec-{uuid.uuid4().hex[:10]}"),
                revised_lines=revised,
            )
            return {"ok": True, "doc": _serialize_doc(doc), "state": self._snapshot_locked()}

    def scan(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            qr_token = str(body.get("qr_token") or "").strip()
            doc = self.engine.scan_receive(
                RoleLock.COLLAB_WAREHOUSE,
                qr_token=qr_token,
                scanned_lines=_parse_scan_lines(body.get("lines")),
                actor=str(body.get("actor") or "demo_warehouse").strip(),
                idempotency_key=str(body.get("idempotency_key") or f"scan-{uuid.uuid4().hex[:10]}"),
            )
            return {"ok": True, "doc": _serialize_doc(doc), "state": self._snapshot_locked()}

    def get_doc_and_partner(self, doc_no: str) -> tuple[DocRecord, Any]:
        with self.lock:
            with self.store.read_conn() as conn:
                doc = self.store.get_doc(conn, doc_no)
                if doc is None:
                    raise ValidationError(f"doc not found: {doc_no}")
                partner = self.store.get_partner(conn, doc.partner_id)
                if partner is None:
                    raise ValidationError(f"partner not found: {doc.partner_id}")
                return doc, partner


class _DemoHandler(BaseHTTPRequestHandler):
    session: DemoSession

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | Sequence[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        if extra_headers:
            items = extra_headers.items() if isinstance(extra_headers, dict) else extra_headers
            for k, v in items:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _read_raw_body(self) -> bytes:
        length_raw = self.headers.get("Content-Length", "0")
        try:
            length = int(length_raw)
        except ValueError as exc:
            raise ValidationError("invalid Content-Length") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValidationError("request body size out of bounds")
        return b"" if length == 0 else self.rfile.read(length)

    def _read_json(self) -> dict[str, Any]:
        raw = self._read_raw_body()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("invalid JSON body") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("JSON body must be an object")
        return parsed

    def _send_wechat_response(self, resp: WeChatHttpResponse) -> None:
        extra = resp.extra_headers if resp.extra_headers else None
        self._send_bytes(resp.status, resp.body, resp.content_type, extra_headers=extra)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/" or self.session.wechat.is_spa_route(path):
            self._serve_static("index.html")
            return
        wc_resp = self.session.wechat.handle_get(
            path, parse_qs(parsed.query), dict(self.headers.items())
        )
        if wc_resp is not None:
            self._send_wechat_response(wc_resp)
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/") :])
            return
        if path == "/api/state":
            self._send_json(200, self.session.snapshot())
            return
        if path.startswith("/api/templates/"):
            self._serve_template(path[len("/api/templates/") :])
            return
        if path.startswith("/api/docs/") and path.endswith("/slip"):
            self._serve_slip_html(path[len("/api/docs/") : -len("/slip")])
            return
        if path.startswith("/api/docs/") and path.endswith("/pdf"):
            self._serve_slip_pdf(path[len("/api/docs/") : -len("/pdf")])
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path.startswith("/api/wechat/"):
            try:
                raw_body = self._read_raw_body()
            except SrmError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            wc_resp = self.session.wechat.handle_post(path, parse_qs(parsed.query), raw_body)
            if wc_resp is not None:
                self._send_wechat_response(wc_resp)
                return
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        try:
            body = self._read_json()
            result = self._dispatch_post(path, body)
            self._send_json(200, result)
        except _UnknownRouteError as exc:
            self._send_json(404, {"ok": False, "error_type": "NotFound", "error": str(exc)})
        except SrmError as exc:
            self._send_json(
                400,
                {
                    "ok": False,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "reasons": list(getattr(exc, "reasons", ())),
                    "state": self.session.snapshot(),
                },
            )
        except Exception as exc:  # pragma: no cover - safety net
            self._send_json(500, {"ok": False, "error_type": type(exc).__name__, "error": str(exc)})

    def _toggle_notifier(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.session.lock:
            self.session.notifier.fail_enabled = bool(body.get("enabled", not self.session.notifier.fail_enabled))
            return {"ok": True, "state": self.session._snapshot_locked()}

    def _advance_clock(self, body: dict[str, Any]) -> dict[str, Any]:
        days = min(90, _parse_int(body.get("days"), "days", default=8, minimum=1))
        with self.session.lock:
            self.session.clock.advance_days(days)
            return {"ok": True, "state": self.session._snapshot_locked()}

    def _expire_stale(self, _body: dict[str, Any]) -> dict[str, Any]:
        with self.session.lock:
            expired = self.session.engine.expire_stale_docs(RoleLock.COLLAB_BUYER, actor="demo_cron")
            return {
                "ok": True,
                "expired_doc_nos": [d.doc_no for d in expired],
                "state": self.session._snapshot_locked(),
            }

    def _advance_iqc(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.session.lock:
            doc = self.session.engine.advance_iqc(
                RoleLock.COLLAB_BUYER,
                doc_no=str(body.get("doc_no") or "").strip(),
                actor="demo_qms",
                qms_status=str(body.get("qms_status") or "testing"),
            )
            return {"ok": True, "doc": _serialize_doc(doc), "state": self.session._snapshot_locked()}

    def _mark_stocked(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.session.lock:
            doc = self.session.engine.mark_stocked(
                RoleLock.COLLAB_BUYER,
                doc_no=str(body.get("doc_no") or "").strip(),
                actor="demo_warehouse",
                qms_status=str(body.get("qms_status") or "pass"),
            )
            return {"ok": True, "doc": _serialize_doc(doc), "state": self.session._snapshot_locked()}

    def _dispatch_post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        routes = {
            "/api/reset": lambda _b: {"ok": True, "state": self.session.reset()},
            "/api/policy": lambda b: {"ok": True, "state": self.session.update_policy(b)},
            "/api/toggle-direct-whitelist": self.session.toggle_direct_whitelist,
            "/api/toggle-notifier-fault": self._toggle_notifier,
            "/api/clock-advance": self._advance_clock,
            "/api/expire-stale": self._expire_stale,
            "/api/erp-mutate": self._mutate_erp,
            "/api/po-push": self.session.po_push,
            "/api/po-ack": self.session.po_ack,
            "/api/submit": self.session.submit_draft,
            "/api/import/po": self.session.import_po,
            "/api/import/delivery": self.session.import_delivery,
            "/api/decide": self.session.decide,
            "/api/scan": self.session.scan,
            "/api/advance-iqc": self._advance_iqc,
            "/api/mark-stocked": self._mark_stocked,
        }
        fn = routes.get(path)
        if fn is None:
            raise _UnknownRouteError(f"unknown POST endpoint: {path}")
        return fn(body)

    def _mutate_erp(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.session.lock:
            key = LineKey(
                str(body.get("db") or "newnuvo").strip(),
                str(body.get("po_no") or "").strip(),
                _parse_int(body.get("po_line_no"), "po_line_no"),
            )
            status = str(body["status"]).strip() if body.get("status") else None
            order_qty = (
                parse_decimal(body["order_qty"], field_name="order_qty", allow_zero=True)
                if body.get("order_qty") not in (None, "")
                else None
            )
            add_recv = (
                parse_decimal(body["add_received_qty"], field_name="add_received_qty", allow_zero=True)
                if body.get("add_received_qty") not in (None, "")
                else None
            )
            self.session.erp.mutate_po(key, status=status, order_qty=order_qty, add_received_qty=add_recv)
            return {"ok": True, "state": self.session._snapshot_locked()}

    def _serve_static(self, rel_name: str) -> None:
        static_root = STATIC_DIR.resolve()
        candidate = (STATIC_DIR / rel_name).resolve()
        if not candidate.is_relative_to(static_root) or not candidate.is_file():
            self._send_json(404, {"ok": False, "error": "static_not_found"})
            return
        ctype, _ = mimetypes.guess_type(candidate.name)
        mime = ctype or "application/octet-stream"
        content_type = f"{mime}; charset=utf-8" if mime.startswith("text/") or mime == "application/javascript" else mime
        extra: dict[str, str] = {}
        if candidate.name == "index.html":
            extra["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; frame-src 'self'; object-src 'none'; base-uri 'self';"
            )
        self._send_bytes(200, candidate.read_bytes(), content_type, extra_headers=extra or None)

    def _serve_template(self, name: str) -> None:
        templates = {
            "po.xlsx": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                lambda: build_xlsx_template_bytes("采购订单导入", PO_TEMPLATE_HEADERS, PO_TEMPLATE_ROWS),
                "srm_po_template.xlsx",
            ),
            "po.csv": (
                "text/csv; charset=utf-8",
                lambda: build_csv_template_bytes(PO_TEMPLATE_HEADERS, PO_TEMPLATE_ROWS),
                "srm_po_template.csv",
            ),
            "delivery.xlsx": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                lambda: build_xlsx_template_bytes("标准送货回执", DELIVERY_TEMPLATE_HEADERS, DELIVERY_TEMPLATE_ROWS),
                "srm_delivery_template.xlsx",
            ),
            "delivery.csv": (
                "text/csv; charset=utf-8",
                lambda: build_csv_template_bytes(DELIVERY_TEMPLATE_HEADERS, DELIVERY_TEMPLATE_ROWS),
                "srm_delivery_template.csv",
            ),
        }
        entry = templates.get(name)
        if entry is None:
            self._send_json(404, {"ok": False, "error": "template_not_found"})
            return
        ctype, builder, dl_name = entry
        self._send_bytes(
            200,
            builder(),
            ctype,
            extra_headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
        )

    def _serve_slip_html(self, doc_no: str) -> None:
        try:
            doc, partner = self.session.get_doc_and_partner(doc_no)
        except SrmError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
            return
        if doc.doc_type != DocType.DELIVERY_NOTE:
            self._send_json(400, {"ok": False, "error": "only delivery_note supports slip preview"})
            return
        html_str = render_delivery_slip_html(doc, partner)
        self._send_bytes(
            200,
            html_str.encode("utf-8"),
            "text/html; charset=utf-8",
            extra_headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:;"},
        )

    def _serve_slip_pdf(self, doc_no: str) -> None:
        try:
            doc, partner = self.session.get_doc_and_partner(doc_no)
        except SrmError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
            return
        if doc.doc_type != DocType.DELIVERY_NOTE:
            self._send_json(400, {"ok": False, "error": "only delivery_note supports PDF export"})
            return
        pdf_bytes, engine_name = render_delivery_slip_pdf(doc, partner)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", doc.doc_no)
        self._send_bytes(
            200,
            pdf_bytes,
            "application/pdf",
            extra_headers={
                "Content-Disposition": f'inline; filename="{safe_name}.pdf"',
                "X-SRM-PDF-Engine": engine_name,
            },
        )


class _UnknownRouteError(Exception):
    pass


def _make_handler(session: DemoSession) -> type[BaseHTTPRequestHandler]:
    return type("BoundDemoHandler", (_DemoHandler,), {"session": session})


def create_server(host: str = "127.0.0.1", port: int = 18950, db_path: Path | None = None) -> tuple[ThreadingHTTPServer, DemoSession]:
    session = DemoSession(db_path=db_path)
    server = ThreadingHTTPServer((host, port), _make_handler(session))
    server.daemon_threads = True
    return server, session


def main() -> None:
    parser = argparse.ArgumentParser(description="Isolated local SRM interactive demo server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18950)
    parser.add_argument("--db", default="")
    args = parser.parse_args()
    db_path = Path(args.db) if args.db else None
    server, session = create_server(host=args.host, port=args.port, db_path=db_path)
    addr = server.server_address
    print(f"SRM local demo listening on http://{addr[0]}:{addr[1]} (db={session.db_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()


__all__ = ["DemoSession", "create_server"]
