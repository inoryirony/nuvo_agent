"""Deterministic SRM collaborative core engine enforcing RBAC, FSM, idempotency, and atomicity."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from .gate import evaluate_gate, has_substantive_email_body, resolve_buyer_recipient
from .store import SrmStore, canonical_json
from .types import (
    ALLOWED_TRANSITIONS,
    PERCENT_BASE,
    RECEIVED_STATES,
    ROLE_ACTION_MATRIX,
    ZERO,
    AccessDeniedError,
    Action,
    AlreadyReceivedError,
    Clock,
    DecisionKind,
    DocRecord,
    DocStatus,
    DocType,
    DraftLineInput,
    ErpBridge,
    ExternalBridgeError,
    GateLevel,
    GatePolicy,
    GateRejectedError,
    IdempotencyConflictError,
    InvalidTransitionError,
    LineKey,
    NotFoundError,
    NotificationMessage,
    Notifier,
    PartnerMismatchError,
    PartnerRecord,
    PartnerStatus,
    PartnerType,
    PoLineSnapshot,
    QmsBridge,
    QmsSupplierHistory,
    RoleLock,
    ScanLineInput,
    SubmitDraftRequest,
    UtcClock,
    ValidationError,
    format_decimal,
    normalize_email,
    parse_decimal,
    require_non_empty,
)

_PENDING_ERP_WRITE_KEY = "_pending_erp_write"


def _assert_role(role: RoleLock, action: Action) -> None:
    if action not in ROLE_ACTION_MATRIX.get(role, frozenset()):
        raise AccessDeniedError(f"role {role.value} is not allowed to perform {action.value}")


def _assert_transition(current: DocStatus, target: DocStatus, doc_no: str) -> None:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransitionError(
            f"illegal transition for {doc_no}: {current.value} -> {target.value}"
        )


def _require_doc(doc: DocRecord | None, label: str) -> DocRecord:
    if doc is None:
        raise RuntimeError(f"internal invariant violation: expected persisted doc ({label})")
    return doc


def _hash_payload(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def _serialize_line(line: DraftLineInput) -> dict[str, Any]:
    return {
        "ref_db": line.ref_db,
        "ref_doc_no": line.ref_doc_no,
        "ref_line_no": line.ref_line_no,
        "item_no": line.item_no,
        "req_qty": format_decimal(line.req_qty),
        "match_source": line.match_source.value,
        "claimed_unit_price": (
            None if line.claimed_unit_price is None else format_decimal(line.claimed_unit_price)
        ),
        "batch_no": line.batch_no,
        "warehouse": line.warehouse,
        "extra": dict(line.extra),
    }


def _normalize_submit_request(req: SubmitDraftRequest) -> SubmitDraftRequest:
    return SubmitDraftRequest(
        db=require_non_empty(req.db, field_name="db"),
        partner_id=require_non_empty(req.partner_id, field_name="partner_id"),
        doc_type=req.doc_type,
        source_channel=require_non_empty(req.source_channel, field_name="source_channel").lower(),
        source_ref=require_non_empty(req.source_ref, field_name="source_ref"),
        actor=require_non_empty(req.actor, field_name="actor"),
        sender_email=None if req.sender_email is None else req.sender_email.strip(),
        eta_date=req.eta_date,
        ai_review=req.ai_review,
        email_auth_status=req.email_auth_status,
        in_reply_to_po_thread=bool(req.in_reply_to_po_thread),
        structured_template_verified=bool(req.structured_template_verified),
        email_body_raw=req.email_body_raw,
        email_body_substantive=req.email_body_substantive,
        lines=tuple(req.lines),
        extra=dict(req.extra),
    )


def _serialize_submit_request(req: SubmitDraftRequest) -> dict[str, Any]:
    # Keep raw stripped sender_email here so malformed addresses reach evaluate_gate
    # and get recorded as submit_rejected_red audit events instead of skipping audit.
    return {
        "db": req.db,
        "partner_id": req.partner_id,
        "doc_type": req.doc_type.value,
        "source_channel": req.source_channel,
        "source_ref": req.source_ref,
        "sender_email": None if req.sender_email is None else req.sender_email.lower(),
        "eta_date": None if req.eta_date is None else req.eta_date.isoformat(),
        "email_auth_status": None if req.email_auth_status is None else req.email_auth_status.value,
        "in_reply_to_po_thread": bool(req.in_reply_to_po_thread),
        "structured_template_verified": bool(req.structured_template_verified),
        "email_body_raw": req.email_body_raw,
        "email_body_substantive": req.email_body_substantive,
        "lines": [_serialize_line(line) for line in req.lines],
        "ai_review": (
            None
            if req.ai_review is None
            else {
                "confidence": format_decimal(req.ai_review.confidence),
                "recommended_gate": req.ai_review.recommended_gate.value,
                "risk_flags": list(req.ai_review.risk_flags),
                "summary": req.ai_review.summary,
                "uncertain_fields": list(req.ai_review.uncertain_fields),
            }
        ),
        "extra": dict(req.extra),
    }


def _new_qr_token() -> str:
    return secrets.token_urlsafe(24)


def _doc_prefix(doc_type: DocType) -> str:
    if doc_type == DocType.DELIVERY_NOTE:
        return "SN"
    if doc_type == DocType.PO_PUSH:
        return "PP"
    return "RM"


def _scan_payload_hash(qr_token: str, scanned_lines: Sequence[ScanLineInput]) -> str:
    return _hash_payload(
        {
            "qr_token": qr_token,
            "lines": [
                {
                    "line_no": ln.line_no,
                    "actual_qty": format_decimal(ln.actual_qty),
                    "diff_reason": ln.diff_reason,
                    "warehouse": ln.warehouse,
                    "location": ln.location,
                    "batch_no": ln.batch_no,
                }
                for ln in sorted(scanned_lines, key=lambda x: x.line_no)
            ],
        }
    )


def _compute_expires_at(now_utc: datetime, eta_date: date | None, expiry_days: int) -> str:
    base_utc = now_utc.astimezone(UTC)
    min_expiry = (base_utc + timedelta(days=expiry_days)).replace(microsecond=0)
    if eta_date is None:
        return min_expiry.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    eta_end = datetime.combine(
        eta_date + timedelta(days=expiry_days),
        time(23, 59, 59),
        tzinfo=UTC,
    )
    return max(eta_end, min_expiry).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _parse_iso_utc(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _insert_doc_lines(
    conn: sqlite3.Connection,
    doc_no: str,
    resolved_lines: tuple[tuple[DraftLineInput, PoLineSnapshot], ...],
) -> None:
    for idx, (line, po) in enumerate(resolved_lines, start=1):
        conn.execute(
            """
            INSERT INTO collab_doc_lines (
                doc_no, line_no, ref_db, ref_doc_no, ref_line_no,
                item_no, item_name, spec, unit, req_qty, actual_qty, diff_qty,
                diff_reason, match_source, batch_no, warehouse, location, qms_status, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, '', ?, ?, ?, '', '', ?);
            """,
            (
                doc_no,
                idx,
                line.ref_db,
                line.ref_doc_no,
                line.ref_line_no,
                po.item_no,
                po.item_name,
                po.spec,
                po.unit,
                format_decimal(line.req_qty),
                line.match_source.value,
                line.batch_no,
                line.warehouse,
                canonical_json(dict(line.extra)),
            ),
        )


def _insert_doc_row(
    conn: sqlite3.Connection,
    *,
    doc_no: str,
    doc_type: DocType,
    db: str,
    partner_id: str,
    status: DocStatus,
    gate_level: GateLevel,
    version: int,
    qr_token: str | None,
    source_channel: str,
    source_ref: str,
    payload_hash: str,
    ai_review: dict[str, Any],
    erp_ref: dict[str, Any],
    extra: dict[str, Any],
    now_iso: str,
    expires_at: str | None = None,
    routed_buyer: str = "",
) -> None:
    conn.execute(
        """
        INSERT INTO collab_docs (
            doc_no, doc_type, db, partner_id, status, gate_level, version, qr_token,
            source_channel, source_ref, payload_hash, ai_review_json, erp_ref_json,
            extra_json, pdf_path, expires_at, routed_buyer, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            doc_no,
            doc_type.value,
            db,
            partner_id,
            status.value,
            gate_level.value,
            version,
            qr_token,
            source_channel,
            source_ref,
            payload_hash,
            canonical_json(ai_review),
            canonical_json(erp_ref),
            canonical_json(extra),
            "",
            expires_at,
            routed_buyer,
            now_iso,
            now_iso,
        ),
    )


class SrmEngine:
    """Pure Python, channel-agnostic SRM core engine backed by 4 SQLite tables.

    Concurrency & atomicity contract:
    - All external ERP/QMS/Notifier calls execute OUTSIDE SQLite write locks.
    - `scan_receive` persists a `_pending_erp_write` claim before calling `erp.write_inbound`,
      preventing double-receive even under crashes between ERP success and SQLite commit.
    - A RED-rejected `submit_draft` does NOT insert into `collab_docs`; retrying with the same
      `source_ref` after ERP quota replenishment or fix is permitted and audited.
    """

    def __init__(
        self,
        store: SrmStore,
        *,
        erp: ErpBridge,
        qms: QmsBridge,
        notifier: Notifier,
        policy: GatePolicy | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.store = store
        self.erp = erp
        self.qms = qms
        self.notifier = notifier
        self.policy = policy or GatePolicy()
        self.clock = clock or UtcClock()

    def _now_stamp(self) -> tuple[str, str]:
        now = self.clock.now_utc().astimezone(UTC)
        return now.strftime("%Y-%m-%dT%H:%M:%S+00:00"), now.strftime("%Y%m%d")

    def register_partner(
        self,
        role: RoleLock,
        *,
        partner_id: str,
        partner_type: PartnerType,
        db: str,
        erp_code: str,
        name: str,
        allowed_emails: Sequence[str],
        notify_channels: Sequence[str] = ("email",),
        status: PartnerStatus = PartnerStatus.ACTIVE,
    ) -> PartnerRecord:
        _assert_role(role, Action.MANAGE_PARTNER)
        pid = require_non_empty(partner_id, field_name="partner_id")
        clean_db = require_non_empty(db, field_name="db")
        clean_code = require_non_empty(erp_code, field_name="erp_code")
        clean_name = require_non_empty(name, field_name="name")
        emails = tuple(sorted({normalize_email(e) for e in allowed_emails}))
        channels = tuple(sorted({require_non_empty(c, field_name="channel") for c in notify_channels}))
        now_iso, _ = self._now_stamp()

        try:
            with self.store.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO partners (
                        id, partner_type, db, erp_code, name,
                        allowed_emails_json, notify_channels_json, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        pid,
                        partner_type.value,
                        clean_db,
                        clean_code,
                        clean_name,
                        canonical_json(list(emails)),
                        canonical_json(list(channels)),
                        status.value,
                        now_iso,
                    ),
                )
                created = self.store.get_partner(conn, pid)
        except sqlite3.IntegrityError as exc:
            raise IdempotencyConflictError(
                f"partner already exists or duplicates (type, db, erp_code): {pid}"
            ) from exc
        if created is None:
            raise RuntimeError(f"failed to reload created partner {pid}")
        return created

    def _fetch_po_lines_for_push(
        self,
        clean_db: str,
        clean_po: str,
        norm_line_nos: list[int] | None,
        *,
        require_ack: bool,
    ) -> list[PoLineSnapshot]:
        if not require_ack:
            po_head = self.erp.fetch_po_line(clean_db, clean_po, 1)
            return [] if po_head is None else [po_head]
        po_lines: list[PoLineSnapshot] = []
        if norm_line_nos:
            for ln_no in norm_line_nos:
                snap = self.erp.fetch_po_line(clean_db, clean_po, ln_no)
                if snap is None:
                    raise NotFoundError(f"PO not found in ERP: {clean_db}:{clean_po}#{ln_no}")
                po_lines.append(snap)
            return po_lines
        for ln_no in range(1, 51):
            snap = self.erp.fetch_po_line(clean_db, clean_po, ln_no)
            if snap is None:
                break
            po_lines.append(snap)
        return po_lines

    def _notify_po_pushed(
        self, doc: DocRecord, partner: PartnerRecord, clean_po: str, *, require_ack: bool
    ) -> None:
        use_wechat = "wechat_service" in partner.notify_channels
        notify_channel = "wechat_service" if use_wechat else "email"
        notify_recipient = (
            partner.id
            if use_wechat
            else (partner.allowed_emails[0] if partner.allowed_emails else partner.id)
        )
        self._notify_best_effort(
            doc_no=doc.doc_no,
            msg=NotificationMessage(
                channel=notify_channel,
                recipient=notify_recipient,
                subject=f"[PO:{clean_po}] {'新采购订单待回签' if require_ack else 'Purchase Order'}",
                body=f"PO {clean_po} pushed as {doc.doc_no}",
                doc_no=doc.doc_no,
                event_type="po_pushed",
            ),
        )

    def push_po(
        self,
        role: RoleLock,
        *,
        db: str,
        partner_id: str,
        po_no: str,
        actor: str,
        idempotency_key: str,
        po_line_nos: Sequence[int] | None = None,
        require_ack: bool = False,
    ) -> DocRecord:
        _assert_role(role, Action.PUSH_PO)
        clean_db = require_non_empty(db, field_name="db")
        clean_pid = require_non_empty(partner_id, field_name="partner_id")
        clean_po = require_non_empty(po_no, field_name="po_no")
        clean_actor = require_non_empty(actor, field_name="actor")
        idem = require_non_empty(idempotency_key, field_name="idempotency_key")
        norm_line_nos = _validate_push_line_nos(po_line_nos)
        hash_obj: dict[str, Any] = {"db": clean_db, "partner_id": clean_pid, "po_no": clean_po}
        if require_ack or norm_line_nos is not None:
            hash_obj["require_ack"] = bool(require_ack)
            hash_obj["po_line_nos"] = norm_line_nos
        p_hash = _hash_payload(hash_obj)
        now_iso, yyyymmdd = self._now_stamp()

        # Verify ERP PO line(s) outside SQLite write lock.
        po_lines = self._fetch_po_lines_for_push(
            clean_db, clean_po, norm_line_nos, require_ack=require_ack
        )
        po_head = po_lines[0] if po_lines else None

        with self.store.write_tx() as conn:
            existing = self.store.get_doc_by_source_ref(
                conn, DocType.PO_PUSH, "portal_authenticated", idem
            ) or self.store.get_doc_by_source_ref(conn, DocType.PO_PUSH, "dingtalk", idem)
            if existing is not None:
                if existing.payload_hash != p_hash:
                    raise IdempotencyConflictError(f"push_po key reused with different payload: {idem}")
                return existing
            partner = self._validate_push_partner(
                conn, clean_pid, clean_db, clean_po, po_head, require_ack=require_ack
            )
            doc = self._persist_po_push(
                conn,
                clean_db=clean_db,
                clean_po=clean_po,
                clean_actor=clean_actor,
                idem=idem,
                p_hash=p_hash,
                now_iso=now_iso,
                yyyymmdd=yyyymmdd,
                partner=partner,
                po_lines=po_lines,
                require_ack=require_ack,
            )

        self._notify_po_pushed(doc, partner, clean_po, require_ack=require_ack)
        return doc

    def _persist_po_push(
        self,
        conn: sqlite3.Connection,
        *,
        clean_db: str,
        clean_po: str,
        clean_actor: str,
        idem: str,
        p_hash: str,
        now_iso: str,
        yyyymmdd: str,
        partner: PartnerRecord,
        po_lines: list[PoLineSnapshot],
        require_ack: bool,
    ) -> DocRecord:
        if require_ack:
            resolved_push_lines = self._build_push_lines(partner.id, clean_po, partner, po_lines)
            routed_buyer = resolve_buyer_recipient(po_lines, self.policy)
            extra_payload: dict[str, Any] = {
                "po_no": clean_po,
                "require_ack": True,
                "ack_state": "awaiting_supplier",
                "po_due_dates": {str(p.po_line_no): p.due_date.isoformat() for p in po_lines},
                "promised_schedule": [],
                "ack_diff_reasons": [],
                "supplier_note": "",
            }
            init_status = DocStatus.PENDING_APPROVAL
            init_gate = GateLevel.YELLOW
        else:
            resolved_push_lines = ()
            routed_buyer = ""
            extra_payload = {"po_no": clean_po}
            init_status = DocStatus.APPROVED_READY
            init_gate = GateLevel.GREEN

        doc_no = self.store.next_doc_no(conn, "PP", yyyymmdd)
        _insert_doc_row(
            conn,
            doc_no=doc_no,
            doc_type=DocType.PO_PUSH,
            db=clean_db,
            partner_id=partner.id,
            status=init_status,
            gate_level=init_gate,
            version=1,
            qr_token=None,
            source_channel="portal_authenticated",
            source_ref=idem,
            payload_hash=p_hash,
            ai_review={},
            erp_ref={"po_no": clean_po},
            extra=extra_payload,
            now_iso=now_iso,
            routed_buyer=routed_buyer,
        )
        if resolved_push_lines:
            _insert_doc_lines(conn, doc_no, resolved_push_lines)
        self.store.append_event(
            conn,
            doc_no=doc_no,
            event_type="po_pushed",
            actor=clean_actor,
            channel="dingtalk",
            payload={
                "po_no": clean_po,
                "partner_id": partner.id,
                "require_ack": bool(require_ack),
                "line_count": len(resolved_push_lines),
            },
            created_at=now_iso,
            idempotency_key=f"po_pushed:{idem}",
        )
        return _require_doc(self.store.get_doc(conn, doc_no), doc_no)

    @staticmethod
    def _build_push_lines(
        partner_id: str,
        po_no: str,
        partner: PartnerRecord,
        po_lines: list[PoLineSnapshot],
    ) -> tuple[tuple[DraftLineInput, PoLineSnapshot], ...]:
        resolved: list[tuple[DraftLineInput, PoLineSnapshot]] = []
        for po in po_lines:
            if po.supplier_erp_code != partner.erp_code:
                raise PartnerMismatchError(
                    f"PO {po_no}#{po.po_line_no} does not belong to partner {partner_id}"
                )
            if po.status != "open":
                raise GateRejectedError(
                    f"PO {po_no}#{po.po_line_no} is not open ({po.status})",
                    reasons=("po_not_open",),
                )
            open_qty = po.order_qty - po.received_qty
            if open_qty <= ZERO:
                raise GateRejectedError(
                    f"PO {po_no}#{po.po_line_no} has no remaining qty",
                    reasons=("no_remaining_qty",),
                )
            resolved.append(
                (
                    DraftLineInput(
                        ref_db=po.db,
                        ref_doc_no=po.po_no,
                        ref_line_no=po.po_line_no,
                        item_no=po.item_no,
                        req_qty=open_qty,
                        extra={
                            "due_date": po.due_date.isoformat(),
                            "baseline_received_qty": format_decimal(po.received_qty),
                        },
                    ),
                    po,
                )
            )
        return tuple(resolved)

    def _validate_push_partner(
        self,
        conn: sqlite3.Connection,
        partner_id: str,
        db: str,
        po_no: str,
        po_head: PoLineSnapshot | None,
        *,
        require_ack: bool = False,
    ) -> PartnerRecord:
        partner = self.store.get_partner(conn, partner_id)
        if partner is None:
            raise NotFoundError(f"partner not found: {partner_id}")
        if partner.status != PartnerStatus.ACTIVE or partner.db != db:
            raise PartnerMismatchError(f"partner {partner_id} inactive or db mismatch")
        has_portal_channel = any(
            ch in ("wechat_service", "portal") for ch in partner.notify_channels
        )
        if not partner.allowed_emails and not (require_ack and has_portal_channel):
            raise ValidationError(f"partner {partner_id} has no allowed email")
        if po_head is None:
            raise NotFoundError(f"PO not found in ERP: {db}:{po_no}#1")
        if po_head.supplier_erp_code != partner.erp_code:
            raise PartnerMismatchError(f"PO {po_no} does not belong to partner {partner_id}")
        if po_head.status != "open":
            raise GateRejectedError(f"PO {po_no} is not open ({po_head.status})", reasons=("po_not_open",))
        return partner

    def _validate_ack_doc(
        self, conn: sqlite3.Connection, clean_doc_no: str, clean_pid: str
    ) -> DocRecord:
        doc = self.store.get_doc(conn, clean_doc_no)
        if doc is None:
            raise NotFoundError(f"doc not found: {clean_doc_no}")
        if doc.doc_type != DocType.PO_PUSH:
            raise InvalidTransitionError(f"ack_po only applies to po_push, got {doc.doc_type.value}")
        if doc.partner_id != clean_pid:
            raise PartnerMismatchError(f"partner {clean_pid} cannot acknowledge {clean_doc_no}")
        if doc.status != DocStatus.PENDING_APPROVAL or doc.extra.get("ack_state") != "awaiting_supplier":
            raise InvalidTransitionError(
                f"doc {clean_doc_no} is not awaiting supplier acknowledgement"
            )
        partner = self.store.get_partner(conn, clean_pid)
        if partner is None or partner.status != PartnerStatus.ACTIVE:
            raise PartnerMismatchError(f"partner {clean_pid} not active")
        return doc

    def ack_po(
        self,
        role: RoleLock,
        *,
        doc_no: str,
        partner_id: str,
        actor: str,
        idempotency_key: str,
        promised_batches: Sequence[Mapping[str, Any]] | None = None,
        note: str = "",
        source_channel: str = "portal_authenticated",
    ) -> DocRecord:
        """Supplier confirms a pushed PO (clean auto-confirms; split/delay/note routes to buyer)."""
        _assert_role(role, Action.SUBMIT_DRAFT)
        clean_doc_no = require_non_empty(doc_no, field_name="doc_no")
        clean_pid = require_non_empty(partner_id, field_name="partner_id")
        clean_actor = require_non_empty(actor, field_name="actor")
        idem = require_non_empty(idempotency_key, field_name="idempotency_key")
        clean_channel = require_non_empty(source_channel, field_name="source_channel").lower()
        if clean_channel not in ("portal_authenticated", "email"):
            raise ValidationError(f"unsupported source_channel for ack_po: {clean_channel!r}")
        clean_note = note.strip() if isinstance(note, str) else ""
        safe_raw_batches = _canonicalize_raw_ack_batches(promised_batches)
        now_iso, _ = self._now_stamp()
        p_hash = _hash_payload(
            {
                "doc_no": clean_doc_no,
                "partner_id": clean_pid,
                "source_channel": clean_channel,
                "note": clean_note,
                "promised_batches": safe_raw_batches,
            }
        )

        notify_buyer = ""
        notify_reasons: list[str] = []
        with self.store.write_tx() as conn:
            prev_ev = self.store.get_event_by_idempotency_key(conn, f"ack_po:{idem}")
            if prev_ev is not None:
                if prev_ev.payload.get("payload_hash") != p_hash:
                    raise IdempotencyConflictError(f"ack_po key reused with different payload: {idem}")
                return _require_doc(self.store.get_doc(conn, prev_ev.doc_no), prev_ev.doc_no)

            doc = self._validate_ack_doc(conn, clean_doc_no, clean_pid)
            normalized_batches, diff_reasons = _evaluate_po_ack_batches(
                doc, promised_batches, clean_note, source_channel=clean_channel
            )
            result = self._persist_po_ack(
                conn,
                doc=doc,
                normalized_batches=normalized_batches,
                diff_reasons=diff_reasons,
                clean_note=clean_note,
                clean_channel=clean_channel,
                clean_actor=clean_actor,
                p_hash=p_hash,
                idem=idem,
                now_iso=now_iso,
            )
            if diff_reasons:
                notify_buyer = doc.routed_buyer
                notify_reasons = list(diff_reasons)

        if notify_buyer:
            self._notify_best_effort(
                doc_no=result.doc_no,
                msg=NotificationMessage(
                    channel="dingtalk",
                    recipient=notify_buyer,
                    subject=f"[回签待确认] {result.doc_no}",
                    body=f"供应商回签存在分批或交期调整（{', '.join(notify_reasons)}），请采购确认。",
                    doc_no=result.doc_no,
                    event_type="po_ack_pending_buyer",
                ),
            )
        return result

    def _persist_po_ack(
        self,
        conn: sqlite3.Connection,
        *,
        doc: DocRecord,
        normalized_batches: list[dict[str, Any]],
        diff_reasons: list[str],
        clean_note: str,
        clean_channel: str,
        clean_actor: str,
        p_hash: str,
        idem: str,
        now_iso: str,
    ) -> DocRecord:
        next_extra = dict(doc.extra)
        next_extra.update(
            {
                "promised_schedule": normalized_batches,
                "ack_diff_reasons": diff_reasons,
                "supplier_note": clean_note,
                "acked_at": now_iso,
                "ack_channel": clean_channel,
                "ack_state": "confirmed" if not diff_reasons else "awaiting_buyer",
            }
        )
        if not diff_reasons:
            conn.execute(
                "UPDATE collab_docs SET status = ?, gate_level = ?, extra_json = ?, updated_at = ? WHERE doc_no = ?;",
                (DocStatus.APPROVED_READY.value, GateLevel.GREEN.value, canonical_json(next_extra), now_iso, doc.doc_no),
            )
            ev_type = "po_acked_confirmed"
        else:
            conn.execute(
                "UPDATE collab_docs SET extra_json = ?, updated_at = ? WHERE doc_no = ?;",
                (canonical_json(next_extra), now_iso, doc.doc_no),
            )
            ev_type = "po_ack_pending_buyer"
        self.store.append_event(
            conn,
            doc_no=doc.doc_no,
            event_type=ev_type,
            actor=clean_actor,
            channel=clean_channel,
            payload={"payload_hash": p_hash, "diff_reasons": diff_reasons, "batch_count": len(normalized_batches)},
            created_at=now_iso,
            idempotency_key=f"ack_po:{idem}",
        )
        return _require_doc(self.store.get_doc(conn, doc.doc_no), doc.doc_no)

    def submit_draft(self, role: RoleLock, req: SubmitDraftRequest) -> DocRecord:
        _assert_role(role, Action.SUBMIT_DRAFT)
        norm_req = _normalize_submit_request(req)
        serialized = _serialize_submit_request(norm_req)
        p_hash = _hash_payload(serialized)
        now_iso, yyyymmdd = self._now_stamp()

        # Pre-fetch read-only external snapshots outside SQLite write lock.
        po_snapshots, qms_hist = self._prefetch_external_context(norm_req)

        with self.store.write_tx() as conn:
            existing = self.store.get_doc_by_source_ref(
                conn, norm_req.doc_type, norm_req.source_channel, norm_req.source_ref
            )
            if existing is not None:
                if existing.payload_hash != p_hash:
                    raise IdempotencyConflictError(
                        f"source_ref reused with different payload: "
                        f"{norm_req.source_channel}:{norm_req.source_ref}"
                    )
                return existing

            partner = self.store.get_partner(conn, norm_req.partner_id)
            if partner is None:
                raise NotFoundError(f"partner not found: {norm_req.partner_id}")

            reserved_by_key = self._read_reservations(conn, norm_req.lines)
            acked_baselines = self._read_acked_po_baselines(conn, norm_req.db, norm_req.lines)
            decision = evaluate_gate(
                partner=partner,
                req=norm_req,
                po_snapshots=po_snapshots,
                reserved_by_key=reserved_by_key,
                qms_history=qms_hist,
                policy=self.policy,
                acked_po_baselines=acked_baselines,
            )

            if decision.level == GateLevel.RED:
                self._record_red_rejection(conn, norm_req, p_hash, decision.reasons, now_iso)
                reasons_to_raise = decision.reasons
                persisted: DocRecord | None = None
            else:
                persisted = self._persist_submitted_doc(
                    conn,
                    norm_req,
                    p_hash,
                    serialized,
                    decision.level,
                    decision.reasons,
                    decision.resolved_lines,
                    now_iso,
                    yyyymmdd,
                )
                reasons_to_raise = ()

        if reasons_to_raise:
            raise GateRejectedError(
                f"draft rejected by hard gate: {'; '.join(reasons_to_raise)}",
                reasons=reasons_to_raise,
            )
        result = _require_doc(persisted, norm_req.source_ref)
        if result.status == DocStatus.PENDING_APPROVAL and result.routed_buyer:
            self._notify_best_effort(
                doc_no=result.doc_no,
                msg=NotificationMessage(
                    channel="dingtalk",
                    recipient=result.routed_buyer,
                    subject=f"[待审] {result.doc_no}",
                    body=f"黄灯送货单 {result.doc_no} 待核准（{', '.join(result.ai_review.get('gate_reasons', []))}）",
                    doc_no=result.doc_no,
                    event_type="pending_approval",
                ),
            )
        return result

    def _prefetch_external_context(
        self, req: SubmitDraftRequest
    ) -> tuple[dict[LineKey, PoLineSnapshot | None], QmsSupplierHistory]:
        po_snapshots: dict[LineKey, PoLineSnapshot | None] = {}
        for line in req.lines:
            key = LineKey(line.ref_db, line.ref_doc_no, line.ref_line_no)
            if key not in po_snapshots:
                po_snapshots[key] = self.erp.fetch_po_line(key.ref_db, key.ref_doc_no, key.ref_line_no)
        with self.store.read_conn() as conn:
            partner = self.store.get_partner(conn, req.partner_id)
        qms_hist = (
            self.qms.get_supplier_history(partner.db, partner.erp_code)
            if partner is not None
            else QmsSupplierHistory()
        )
        return po_snapshots, qms_hist

    def _fetch_po_snapshots(
        self, lines: Sequence[DraftLineInput]
    ) -> dict[LineKey, PoLineSnapshot | None]:
        po_snapshots: dict[LineKey, PoLineSnapshot | None] = {}
        for line in lines:
            key = LineKey(line.ref_db, line.ref_doc_no, line.ref_line_no)
            if key not in po_snapshots:
                po_snapshots[key] = self.erp.fetch_po_line(key.ref_db, key.ref_doc_no, key.ref_line_no)
        return po_snapshots

    def _read_reservations(
        self,
        conn: sqlite3.Connection,
        lines: Sequence[DraftLineInput],
        *,
        exclude_doc_no: str | None = None,
    ) -> dict[LineKey, Decimal]:
        reserved: dict[LineKey, Decimal] = {}
        for line in lines:
            key = LineKey(line.ref_db, line.ref_doc_no, line.ref_line_no)
            if key not in reserved:
                reserved[key] = self.store.get_active_reserved_qty(
                    conn, key, exclude_doc_no=exclude_doc_no
                )
        return reserved

    def _read_acked_po_baselines(
        self,
        conn: sqlite3.Connection,
        db: str,
        lines: Sequence[DraftLineInput],
    ) -> dict[LineKey, dict[str, Any]]:
        po_nos = [line.ref_doc_no for line in lines if line.ref_db == db]
        confirmed_pushes = self.store.list_confirmed_po_pushes(conn, db, po_nos)
        baselines: dict[LineKey, dict[str, Any]] = {}
        for push_doc in confirmed_pushes:
            po_no = str(push_doc.extra.get("po_no") or push_doc.erp_ref.get("po_no") or "").strip()
            schedule = push_doc.extra.get("promised_schedule") or []
            by_line: dict[int, list[dict[str, Any]]] = {}
            for item in schedule:
                if isinstance(item, dict) and item.get("po_line_no") is not None:
                    ln_no = int(item["po_line_no"])
                    by_line.setdefault(ln_no, []).append(item)
            for push_line in push_doc.lines:
                key = LineKey(push_line.ref_db, po_no, push_line.ref_line_no)
                baselines[key] = {
                    "doc_no": push_doc.doc_no,
                    "ack_state": "confirmed",
                    "batches": by_line.get(push_line.ref_line_no, []),
                    "baseline_received_qty": str(
                        push_line.extra.get("baseline_received_qty", "0.0000")
                    ),
                }
        return baselines

    def _record_red_rejection(
        self,
        conn: sqlite3.Connection,
        req: SubmitDraftRequest,
        payload_hash: str,
        reasons: tuple[str, ...],
        now_iso: str,
    ) -> None:
        idem_key = f"submit_red:{req.doc_type.value}:{req.source_channel}:{req.source_ref}:{payload_hash}"
        if self.store.get_event_by_idempotency_key(conn, idem_key) is not None:
            return
        self.store.append_event(
            conn,
            doc_no=f"RED:{req.source_ref}",
            event_type="submit_rejected_red",
            actor=req.actor,
            channel=req.source_channel,
            payload={"partner_id": req.partner_id, "reasons": list(reasons)},
            created_at=now_iso,
            idempotency_key=idem_key,
        )

    def _persist_submitted_doc(
        self,
        conn: sqlite3.Connection,
        req: SubmitDraftRequest,
        payload_hash: str,
        serialized: dict[str, Any],
        level: GateLevel,
        reasons: tuple[str, ...],
        resolved_lines: tuple[tuple[DraftLineInput, PoLineSnapshot], ...],
        now_iso: str,
        yyyymmdd: str,
    ) -> DocRecord:
        doc_no = self.store.next_doc_no(conn, _doc_prefix(req.doc_type), yyyymmdd)
        is_green = level == GateLevel.GREEN
        ai_payload = dict(serialized["ai_review"] or {})
        ai_payload["gate_reasons"] = list(reasons)
        routed_buyer = resolve_buyer_recipient([po for _, po in resolved_lines], self.policy)
        expires_at = (
            _compute_expires_at(
                _parse_iso_utc(now_iso), req.eta_date, self.policy.approved_expiry_days
            )
            if is_green
            else None
        )
        extra_payload = dict(req.extra)
        if req.eta_date is not None:
            extra_payload.setdefault("eta_date", req.eta_date.isoformat())
        _insert_doc_row(
            conn,
            doc_no=doc_no,
            doc_type=req.doc_type,
            db=req.db,
            partner_id=req.partner_id,
            status=DocStatus.APPROVED_READY if is_green else DocStatus.PENDING_APPROVAL,
            gate_level=level,
            version=1,
            qr_token=_new_qr_token() if is_green else None,
            source_channel=req.source_channel,
            source_ref=req.source_ref,
            payload_hash=payload_hash,
            ai_review=ai_payload,
            erp_ref={},
            extra=extra_payload,
            now_iso=now_iso,
            expires_at=expires_at,
            routed_buyer=routed_buyer,
        )
        _insert_doc_lines(conn, doc_no, resolved_lines)
        self.store.append_event(
            conn,
            doc_no=doc_no,
            event_type="auto_approved" if is_green else "pending_approval",
            actor=req.actor,
            channel=req.source_channel,
            payload={
                "gate_level": level.value,
                "reasons": list(reasons),
                "routed_buyer": routed_buyer,
                "expires_at": expires_at,
            },
            created_at=now_iso,
            idempotency_key=f"submit:{req.doc_type.value}:{req.source_channel}:{req.source_ref}",
        )
        return _require_doc(self.store.get_doc(conn, doc_no), doc_no)

    def decide(
        self,
        role: RoleLock,
        *,
        doc_no: str,
        decision: DecisionKind,
        actor: str,
        reason: str,
        idempotency_key: str,
        revised_lines: Sequence[DraftLineInput] | None = None,
    ) -> DocRecord:
        _assert_role(role, Action.DECIDE)
        clean_actor = require_non_empty(actor, field_name="actor")
        clean_reason = require_non_empty(reason, field_name="reason")
        idem = require_non_empty(idempotency_key, field_name="idempotency_key")
        p_hash = _hash_payload(
            {
                "doc_no": doc_no,
                "decision": decision.value,
                "reason": clean_reason,
                "revised_lines": (
                    None
                    if revised_lines is None
                    else [_serialize_line(ln) for ln in revised_lines]
                ),
            }
        )
        now_iso, yyyymmdd = self._now_stamp()

        # Pre-fetch PO snapshots outside write lock (single snapshot eliminates TOCTOU).
        po_snapshots = (
            self._fetch_po_snapshots(revised_lines)
            if decision == DecisionKind.MODIFY_APPROVE and revised_lines
            else {}
        )

        with self.store.write_tx() as conn:
            prev_ev = self.store.get_event_by_idempotency_key(conn, f"decide:{idem}")
            if prev_ev is not None:
                if prev_ev.payload.get("payload_hash") != p_hash:
                    raise IdempotencyConflictError(f"decide key reused with different payload: {idem}")
                return _require_doc(
                    self.store.get_doc(conn, str(prev_ev.payload["result_doc_no"])),
                    "decide replay",
                )

            doc = self.store.get_doc(conn, doc_no)
            if doc is None:
                raise NotFoundError(f"doc not found: {doc_no}")
            if decision == DecisionKind.MODIFY_APPROVE:
                return self._modify_and_approve(
                    conn,
                    doc,
                    revised_lines,
                    po_snapshots,
                    clean_actor,
                    clean_reason,
                    p_hash,
                    idem,
                    now_iso,
                    yyyymmdd,
                )
            return self._simple_decision(
                conn, doc, decision, clean_actor, clean_reason, p_hash, idem, now_iso
            )

    def _simple_decision(
        self,
        conn: sqlite3.Connection,
        doc: DocRecord,
        decision: DecisionKind,
        actor: str,
        reason: str,
        p_hash: str,
        idem: str,
        now_iso: str,
    ) -> DocRecord:
        target = DocStatus.APPROVED_READY if decision == DecisionKind.APPROVE else DocStatus.REJECTED
        _assert_transition(doc.status, target, doc.doc_no)
        if doc.doc_type == DocType.PO_PUSH:
            if doc.extra.get("ack_state") != "awaiting_buyer":
                raise InvalidTransitionError(
                    f"po_push {doc.doc_no} is not awaiting buyer decision"
                )
            next_extra = dict(doc.extra)
            next_extra["ack_state"] = "confirmed" if target == DocStatus.APPROVED_READY else "rejected"
            next_extra["buyer_decision_reason"] = reason
            next_extra["buyer_decided_at"] = now_iso
            next_gate = GateLevel.GREEN.value if target == DocStatus.APPROVED_READY else doc.gate_level.value
            conn.execute(
                """
                UPDATE collab_docs
                SET status = ?, gate_level = ?, qr_token = NULL, expires_at = NULL, extra_json = ?, updated_at = ?
                WHERE doc_no = ?;
                """,
                (target.value, next_gate, canonical_json(next_extra), now_iso, doc.doc_no),
            )
            self.store.append_event(
                conn,
                doc_no=doc.doc_no,
                event_type="po_ack_approved" if target == DocStatus.APPROVED_READY else "po_ack_rejected",
                actor=actor,
                channel="dingtalk",
                payload={
                    "reason": reason,
                    "payload_hash": p_hash,
                    "result_doc_no": doc.doc_no,
                },
                created_at=now_iso,
                idempotency_key=f"decide:{idem}",
            )
            return _require_doc(self.store.get_doc(conn, doc.doc_no), doc.doc_no)

        qr_token = _new_qr_token() if target == DocStatus.APPROVED_READY else None
        eta_raw = doc.extra.get("eta_date")
        eta_val = date.fromisoformat(eta_raw) if isinstance(eta_raw, str) and eta_raw else None
        expires_at = (
            _compute_expires_at(_parse_iso_utc(now_iso), eta_val, self.policy.approved_expiry_days)
            if target == DocStatus.APPROVED_READY
            else None
        )
        conn.execute(
            "UPDATE collab_docs SET status = ?, qr_token = ?, expires_at = ?, updated_at = ? WHERE doc_no = ?;",
            (target.value, qr_token, expires_at, now_iso, doc.doc_no),
        )
        self.store.append_event(
            conn,
            doc_no=doc.doc_no,
            event_type="approved" if target == DocStatus.APPROVED_READY else "rejected",
            actor=actor,
            channel="dingtalk",
            payload={
                "reason": reason,
                "payload_hash": p_hash,
                "result_doc_no": doc.doc_no,
                "expires_at": expires_at,
            },
            created_at=now_iso,
            idempotency_key=f"decide:{idem}",
        )
        return _require_doc(self.store.get_doc(conn, doc.doc_no), doc.doc_no)

    def _modify_and_approve(
        self,
        conn: sqlite3.Connection,
        old_doc: DocRecord,
        revised_lines: Sequence[DraftLineInput] | None,
        po_snapshots: dict[LineKey, PoLineSnapshot | None],
        actor: str,
        reason: str,
        p_hash: str,
        idem: str,
        now_iso: str,
        yyyymmdd: str,
    ) -> DocRecord:
        if old_doc.doc_type != DocType.DELIVERY_NOTE:
            raise InvalidTransitionError(
                f"modify_approve only allowed on delivery_note, got {old_doc.doc_type.value}"
            )
        if old_doc.status != DocStatus.PENDING_APPROVAL:
            raise InvalidTransitionError(
                f"modify_approve only allowed from pending_approval, got {old_doc.status.value}"
            )
        if not revised_lines:
            raise ValidationError("modify_approve requires non-empty revised_lines")
        partner = self.store.get_partner(conn, old_doc.partner_id)
        if partner is None:
            raise NotFoundError(f"partner not found: {old_doc.partner_id}")

        lines_tuple = tuple(revised_lines)
        reserved_by_key = self._read_reservations(conn, lines_tuple, exclude_doc_no=old_doc.doc_no)
        synth_req = SubmitDraftRequest(
            db=old_doc.db,
            partner_id=old_doc.partner_id,
            doc_type=old_doc.doc_type,
            source_channel="portal_authenticated",
            source_ref=f"modify:{old_doc.doc_no}:{idem}",
            actor=actor,
            lines=lines_tuple,
        )
        # Re-run single-source-of-truth gate: cross-db, disabled partner, wrong supplier,
        # price tamper, duplicate PO line aggregation, remaining qty & yellow_max_over_pct.
        decision = evaluate_gate(
            partner=partner,
            req=synth_req,
            po_snapshots=po_snapshots,
            reserved_by_key=reserved_by_key,
            qms_history=QmsSupplierHistory(),
            policy=self.policy,
        )
        if decision.level == GateLevel.RED:
            raise GateRejectedError(
                f"revised lines rejected by hard gate: {'; '.join(decision.reasons)}",
                reasons=decision.reasons,
            )

        conn.execute(
            "UPDATE collab_docs SET status = ?, qr_token = NULL, expires_at = NULL, updated_at = ? WHERE doc_no = ?;",
            (DocStatus.VOIDED.value, now_iso, old_doc.doc_no),
        )
        new_doc_no = self.store.next_doc_no(conn, _doc_prefix(old_doc.doc_type), yyyymmdd)
        eta_raw = old_doc.extra.get("eta_date")
        eta_val = date.fromisoformat(eta_raw) if isinstance(eta_raw, str) and eta_raw else None
        new_expires = _compute_expires_at(
            _parse_iso_utc(now_iso), eta_val, self.policy.approved_expiry_days
        )
        routed_buyer = resolve_buyer_recipient(
            [po for _, po in decision.resolved_lines], self.policy
        )
        _insert_doc_row(
            conn,
            doc_no=new_doc_no,
            doc_type=old_doc.doc_type,
            db=old_doc.db,
            partner_id=old_doc.partner_id,
            status=DocStatus.APPROVED_READY,
            gate_level=decision.level,
            version=old_doc.version + 1,
            qr_token=_new_qr_token(),
            source_channel="portal_authenticated",
            source_ref=synth_req.source_ref,
            payload_hash=p_hash,
            ai_review={"supersedes": old_doc.doc_no, "reason": reason, "gate_reasons": list(decision.reasons)},
            erp_ref={},
            extra=dict(old_doc.extra),
            now_iso=now_iso,
            expires_at=new_expires,
            routed_buyer=routed_buyer,
        )
        _insert_doc_lines(conn, new_doc_no, decision.resolved_lines)
        self.store.append_event(
            conn,
            doc_no=old_doc.doc_no,
            event_type="voided",
            actor=actor,
            channel="dingtalk",
            payload={"reason": reason, "superseded_by": new_doc_no},
            created_at=now_iso,
        )
        self.store.append_event(
            conn,
            doc_no=new_doc_no,
            event_type="approved",
            actor=actor,
            channel="dingtalk",
            payload={
                "reason": reason,
                "supersedes": old_doc.doc_no,
                "payload_hash": p_hash,
                "result_doc_no": new_doc_no,
            },
            created_at=now_iso,
            idempotency_key=f"decide:{idem}",
        )
        return _require_doc(self.store.get_doc(conn, new_doc_no), new_doc_no)

    def scan_receive(
        self,
        role: RoleLock,
        *,
        qr_token: str,
        scanned_lines: Sequence[ScanLineInput],
        actor: str,
        idempotency_key: str,
    ) -> DocRecord:
        _assert_role(role, Action.SCAN_RECEIVE)
        clean_qr = require_non_empty(qr_token, field_name="qr_token")
        clean_actor = require_non_empty(actor, field_name="actor")
        idem = require_non_empty(idempotency_key, field_name="idempotency_key")
        if not scanned_lines:
            raise ValidationError("scanned_lines must not be empty")
        p_hash = _scan_payload_hash(clean_qr, scanned_lines)
        now_iso, _ = self._now_stamp()

        claimed_doc, replayed = self._claim_scan_write(
            clean_qr, scanned_lines, clean_actor, p_hash, idem, now_iso
        )
        if replayed is not None:
            return replayed

        resolved_scan_lines = self._resolve_scan_warehouses(claimed_doc, scanned_lines)
        # Re-check live ERP PO status & remaining quota right before writing 010718+1001.
        if self.policy.recheck_erp_before_scan:
            try:
                self._recheck_erp_before_scan(claimed_doc, resolved_scan_lines, idem, clean_actor, now_iso)
            except (GateRejectedError, NotFoundError):
                raise
            except Exception as exc:
                self._release_scan_claim_on_error(
                    claimed_doc.doc_no, idem, clean_actor, f"recheck_error:{exc}", now_iso
                )
                raise ExternalBridgeError(f"pre-scan ERP recheck error: {exc}") from exc

        # External ERP call runs strictly OUTSIDE any SQLite transaction/lock.
        try:
            erp_res = self.erp.write_inbound(claimed_doc, resolved_scan_lines, idempotency_key=idem)
        except Exception as exc:
            self._release_scan_claim_on_error(claimed_doc.doc_no, idem, clean_actor, str(exc), now_iso)
            raise ExternalBridgeError(f"ERP inbound write failed: {exc}") from exc

        result_doc, notify_recipient = self._finalize_scan_commit(
            claimed_doc.doc_no, resolved_scan_lines, erp_res, clean_actor, p_hash, idem, now_iso
        )
        if notify_recipient is not None:
            self._notify_best_effort(
                doc_no=result_doc.doc_no,
                msg=NotificationMessage(
                    channel="email",
                    recipient=notify_recipient,
                    subject=f"Received {result_doc.doc_no}",
                    body=f"ERP receipt {result_doc.erp_ref.get('receipt_no')}",
                    doc_no=result_doc.doc_no,
                    event_type="scanned",
                ),
            )
        return result_doc

    def _claim_scan_write(
        self,
        clean_qr: str,
        scanned_lines: Sequence[ScanLineInput],
        actor: str,
        p_hash: str,
        idem: str,
        now_iso: str,
    ) -> tuple[DocRecord, DocRecord | None]:
        with self.store.write_tx() as conn:
            prev_ev = self.store.get_event_by_idempotency_key(conn, f"scan:{idem}")
            if prev_ev is not None:
                if prev_ev.payload.get("payload_hash") != p_hash:
                    raise IdempotencyConflictError(
                        f"scan idempotency_key reused with different payload: {idem}"
                    )
                return (
                    _require_doc(self.store.get_doc(conn, prev_ev.doc_no), prev_ev.doc_no),
                    _require_doc(self.store.get_doc(conn, prev_ev.doc_no), prev_ev.doc_no),
                )

            doc = self.store.get_doc_by_qr(conn, clean_qr)
            if doc is None:
                raise NotFoundError("qr_token not found or invalidated")
            if doc.doc_type != DocType.DELIVERY_NOTE:
                raise InvalidTransitionError(f"cannot scan non-delivery doc {doc.doc_no}")
            if doc.status in RECEIVED_STATES:
                raise AlreadyReceivedError(f"doc {doc.doc_no} already received ({doc.status.value})")
            _assert_transition(doc.status, DocStatus.ARRIVED_PENDING_IQC, doc.doc_no)
            if doc.expires_at is not None and _parse_iso_utc(doc.expires_at) <= _parse_iso_utc(now_iso):
                raise InvalidTransitionError(f"doc {doc.doc_no} expired at {doc.expires_at}")
            self._validate_scan_lines(doc, scanned_lines)

            pending = doc.extra.get(_PENDING_ERP_WRITE_KEY)
            if isinstance(pending, dict):
                if pending.get("idempotency_key") == idem:
                    if pending.get("payload_hash") != p_hash:
                        raise IdempotencyConflictError(
                            f"scan idempotency_key reused with different payload: {idem}"
                        )
                    return doc, None
                raise AlreadyReceivedError(f"doc {doc.doc_no} ERP inbound write already in progress")

            next_extra = dict(doc.extra)
            next_extra[_PENDING_ERP_WRITE_KEY] = {
                "idempotency_key": idem,
                "payload_hash": p_hash,
                "actor": actor,
                "started_at": now_iso,
            }
            conn.execute(
                "UPDATE collab_docs SET extra_json = ?, updated_at = ? WHERE doc_no = ?;",
                (canonical_json(next_extra), now_iso, doc.doc_no),
            )
            return doc, None

    def _release_scan_claim_on_error(
        self, doc_no: str, idem: str, actor: str, error: str, now_iso: str
    ) -> None:
        with self.store.write_tx() as conn:
            doc = self.store.get_doc(conn, doc_no, include_lines=False)
            if doc is not None:
                pending = doc.extra.get(_PENDING_ERP_WRITE_KEY)
                if isinstance(pending, dict) and pending.get("idempotency_key") == idem:
                    next_extra = dict(doc.extra)
                    next_extra.pop(_PENDING_ERP_WRITE_KEY, None)
                    conn.execute(
                        "UPDATE collab_docs SET extra_json = ?, updated_at = ? WHERE doc_no = ?;",
                        (canonical_json(next_extra), now_iso, doc_no),
                    )
            self.store.append_event(
                conn,
                doc_no=doc_no,
                event_type="scan_erp_failed",
                actor=actor,
                channel="pda",
                payload={"error": error},
                created_at=now_iso,
            )

    def _validate_scan_lines(
        self, doc: DocRecord, scanned_lines: Sequence[ScanLineInput]
    ) -> None:
        line_map = {ln.line_no: ln for ln in doc.lines}
        got_list = [ln.line_no for ln in scanned_lines]
        if len(got_list) != len(set(got_list)):
            raise ValidationError("duplicate line_no in scanned_lines")
        if set(got_list) != set(line_map.keys()):
            raise ValidationError(
                f"scanned_lines mismatch: expected {sorted(line_map.keys())}, got {sorted(got_list)}"
            )
        if not self.policy.allow_zero_scan and all(sl.actual_qty == ZERO for sl in scanned_lines):
            raise ValidationError("all scanned lines have zero actual_qty")
        for sl in scanned_lines:
            orig = line_map[sl.line_no]
            max_allowed = (
                orig.req_qty * (PERCENT_BASE + self.policy.max_scan_over_pct) / PERCENT_BASE
            )
            if sl.actual_qty > max_allowed:
                raise GateRejectedError(
                    f"scan over-quantity rejected for line {sl.line_no}: {sl.actual_qty}>{max_allowed}",
                    reasons=(f"scan_over_qty:{doc.doc_no}#{sl.line_no}",),
                )

    def _resolve_scan_warehouses(
        self, doc: DocRecord, scanned_lines: Sequence[ScanLineInput]
    ) -> tuple[ScanLineInput, ...]:
        line_map = {ln.line_no: ln for ln in doc.lines}
        resolved: list[ScanLineInput] = []
        for sl in scanned_lines:
            orig = line_map[sl.line_no]
            wh = sl.warehouse.strip() or orig.warehouse.strip() or self.policy.default_warehouse
            resolved.append(
                ScanLineInput(
                    line_no=sl.line_no,
                    actual_qty=sl.actual_qty,
                    diff_reason=sl.diff_reason,
                    warehouse=wh,
                    location=sl.location,
                    batch_no=sl.batch_no,
                )
            )
        return tuple(resolved)

    def _recheck_erp_before_scan(
        self,
        doc: DocRecord,
        scanned_lines: Sequence[ScanLineInput],
        idem: str,
        actor: str,
        now_iso: str,
    ) -> None:
        with self.store.read_conn() as conn:
            partner = self.store.get_partner(conn, doc.partner_id)
        if partner is None:
            self._release_scan_claim_on_error(doc.doc_no, idem, actor, "partner_not_found", now_iso)
            raise NotFoundError(f"partner not found: {doc.partner_id}")
        if partner.status != PartnerStatus.ACTIVE or partner.db != doc.db:
            reason = "scan_partner_disabled" if partner.status != PartnerStatus.ACTIVE else "scan_partner_db_mismatch"
            self._release_scan_claim_on_error(doc.doc_no, idem, actor, reason, now_iso)
            raise GateRejectedError(f"pre-scan partner check failed: {reason}", reasons=(reason,))

        line_map = {ln.line_no: ln for ln in doc.lines}
        qty_by_key: dict[LineKey, Decimal] = {}
        po_by_key: dict[LineKey, PoLineSnapshot | None] = {}
        reasons: list[str] = []
        for sl in scanned_lines:
            orig = line_map[sl.line_no]
            key = LineKey(orig.ref_db, orig.ref_doc_no, orig.ref_line_no)
            qty_by_key[key] = qty_by_key.get(key, ZERO) + sl.actual_qty
            if key not in po_by_key:
                po = self.erp.fetch_po_line(key.ref_db, key.ref_doc_no, key.ref_line_no)
                po_by_key[key] = po
                reasons.extend(_check_live_po_for_scan(key, orig.item_no, partner.erp_code, po))

        for key, actual_total in qty_by_key.items():
            po = po_by_key[key]
            if po is None or po.status != "open":
                continue
            remaining = po.order_qty - po.received_qty
            if actual_total > remaining:
                reasons.append(
                    f"scan_erp_insufficient_qty:{key.ref_doc_no}#{key.ref_line_no}:{actual_total}>{remaining}"
                )

        if reasons:
            self._release_scan_claim_on_error(
                doc.doc_no, idem, actor, f"recheck_failed:{';'.join(reasons)}", now_iso
            )
            raise GateRejectedError(
                f"pre-scan ERP recheck failed: {'; '.join(reasons)}",
                reasons=tuple(reasons),
            )

    def _finalize_scan_commit(
        self,
        doc_no: str,
        scanned_lines: Sequence[ScanLineInput],
        erp_res: Any,
        actor: str,
        p_hash: str,
        idem: str,
        now_iso: str,
    ) -> tuple[DocRecord, str | None]:
        with self.store.write_tx() as conn:
            doc = _require_doc(self.store.get_doc(conn, doc_no), doc_no)
            claim = doc.extra.get(_PENDING_ERP_WRITE_KEY)
            if doc.status != DocStatus.APPROVED_READY or not isinstance(claim, dict) or claim.get("idempotency_key") != idem:
                self.store.append_event(
                    conn,
                    doc_no=doc.doc_no,
                    event_type="scan_finalize_conflict",
                    actor=actor,
                    channel="pda",
                    payload={"status": doc.status.value, "idempotency_key": idem},
                    created_at=now_iso,
                )
                raise InvalidTransitionError(
                    f"scan finalize rejected for {doc_no}: status={doc.status.value}"
                )
            line_map = {ln.line_no: ln for ln in doc.lines}
            for sl in scanned_lines:
                orig = line_map[sl.line_no]
                diff = sl.actual_qty - orig.req_qty
                conn.execute(
                    """
                    UPDATE collab_doc_lines
                    SET actual_qty = ?, diff_qty = ?, diff_reason = ?, warehouse = ?, location = ?,
                        batch_no = CASE WHEN ? != '' THEN ? ELSE batch_no END
                    WHERE doc_no = ? AND line_no = ?;
                    """,
                    (
                        format_decimal(sl.actual_qty),
                        format_decimal(diff),
                        sl.diff_reason,
                        sl.warehouse or orig.warehouse or self.policy.default_warehouse,
                        sl.location,
                        sl.batch_no,
                        sl.batch_no,
                        doc.doc_no,
                        sl.line_no,
                    ),
                )
            erp_ref = {
                "receipt_no": erp_res.receipt_no,
                "stock_draft_no": erp_res.stock_draft_no,
            }
            clean_extra = dict(doc.extra)
            clean_extra.pop(_PENDING_ERP_WRITE_KEY, None)
            conn.execute(
                """
                UPDATE collab_docs
                SET status = ?, erp_ref_json = ?, extra_json = ?, updated_at = ?
                WHERE doc_no = ?;
                """,
                (
                    DocStatus.ARRIVED_PENDING_IQC.value,
                    canonical_json(erp_ref),
                    canonical_json(clean_extra),
                    now_iso,
                    doc.doc_no,
                ),
            )
            self.store.append_event(
                conn,
                doc_no=doc.doc_no,
                event_type="scanned",
                actor=actor,
                channel="pda",
                payload={"erp_ref": erp_ref, "payload_hash": p_hash},
                created_at=now_iso,
                idempotency_key=f"scan:{idem}",
            )
            updated = _require_doc(self.store.get_doc(conn, doc.doc_no), doc.doc_no)
            partner = self.store.get_partner(conn, doc.partner_id)
            notify_recipient = (
                partner.allowed_emails[0] if partner and partner.allowed_emails else None
            )
            return updated, notify_recipient

    def advance_iqc(
        self,
        role: RoleLock,
        *,
        doc_no: str,
        actor: str,
        qms_status: str,
        idempotency_key: str | None = None,
    ) -> DocRecord:
        _assert_role(role, Action.SYNC_STATUS)
        clean_actor = require_non_empty(actor, field_name="actor")
        clean_status = require_non_empty(qms_status, field_name="qms_status")
        return self._sync_transition(
            doc_no=doc_no,
            target=DocStatus.IN_IQC,
            event_type="iqc_started",
            actor=clean_actor,
            payload={"qms_status": clean_status},
            qms_status=clean_status,
            clear_qr=False,
            idempotency_key=idempotency_key,
        )

    def mark_stocked(
        self,
        role: RoleLock,
        *,
        doc_no: str,
        actor: str,
        qms_status: str = "pass",
        idempotency_key: str | None = None,
    ) -> DocRecord:
        _assert_role(role, Action.SYNC_STATUS)
        clean_actor = require_non_empty(actor, field_name="actor")
        clean_status = require_non_empty(qms_status, field_name="qms_status")
        return self._sync_transition(
            doc_no=doc_no,
            target=DocStatus.STOCKED,
            event_type="stocked",
            actor=clean_actor,
            payload={"qms_status": clean_status},
            qms_status=clean_status,
            clear_qr=False,
            idempotency_key=idempotency_key,
        )

    def sync_erp_cancel(
        self,
        role: RoleLock,
        *,
        doc_no: str,
        actor: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> DocRecord:
        _assert_role(role, Action.SYNC_STATUS)
        clean_actor = require_non_empty(actor, field_name="actor")
        clean_reason = require_non_empty(reason, field_name="reason")
        return self._sync_transition(
            doc_no=doc_no,
            target=DocStatus.VOIDED,
            event_type="voided",
            actor=clean_actor,
            payload={"reason": clean_reason, "origin": "erp_cancel"},
            qms_status=None,
            clear_qr=True,
            idempotency_key=idempotency_key,
        )

    def expire_stale_docs(
        self,
        role: RoleLock,
        *,
        actor: str = "system_expiry_job",
    ) -> tuple[DocRecord, ...]:
        """Auto-expire overdue approved_ready notes to release PO quota and kill stale QR codes."""
        _assert_role(role, Action.SYNC_STATUS)
        clean_actor = require_non_empty(actor, field_name="actor")
        now_iso, _ = self._now_stamp()
        expired_docs: list[DocRecord] = []
        with self.store.write_tx() as conn:
            for doc in self.store.list_expirable_docs(conn, now_iso=now_iso):
                if isinstance(doc.extra.get(_PENDING_ERP_WRITE_KEY), dict):
                    continue
                conn.execute(
                    "UPDATE collab_docs SET status = ?, qr_token = NULL, updated_at = ? WHERE doc_no = ?;",
                    (DocStatus.EXPIRED.value, now_iso, doc.doc_no),
                )
                self.store.append_event(
                    conn,
                    doc_no=doc.doc_no,
                    event_type="doc_expired",
                    actor=clean_actor,
                    channel="sync",
                    payload={"expired_at": doc.expires_at, "released_at": now_iso},
                    created_at=now_iso,
                    idempotency_key=f"expire:{doc.doc_no}",
                )
                expired_docs.append(_require_doc(self.store.get_doc(conn, doc.doc_no), doc.doc_no))
        return tuple(expired_docs)

    def _sync_transition(
        self,
        *,
        doc_no: str,
        target: DocStatus,
        event_type: str,
        actor: str,
        payload: dict[str, Any],
        qms_status: str | None,
        clear_qr: bool,
        idempotency_key: str | None,
    ) -> DocRecord:
        now_iso, _ = self._now_stamp()
        ev_idem = None if idempotency_key is None else f"sync:{event_type}:{require_non_empty(idempotency_key, field_name='idempotency_key')}"
        p_hash = _hash_payload({"doc_no": doc_no, "target": target.value, "payload": payload})
        with self.store.write_tx() as conn:
            if ev_idem is not None:
                prev_ev = self.store.get_event_by_idempotency_key(conn, ev_idem)
                if prev_ev is not None:
                    if prev_ev.payload.get("payload_hash") != p_hash:
                        raise IdempotencyConflictError(
                            f"sync idempotency_key reused with different payload: {idempotency_key}"
                        )
                    return _require_doc(self.store.get_doc(conn, prev_ev.doc_no), prev_ev.doc_no)

            doc = self.store.get_doc(conn, doc_no)
            if doc is None:
                raise NotFoundError(f"doc not found: {doc_no}")
            if target == DocStatus.VOIDED and isinstance(doc.extra.get(_PENDING_ERP_WRITE_KEY), dict):
                raise InvalidTransitionError(
                    f"cannot void {doc_no} while ERP inbound write is in flight"
                )
            _assert_transition(doc.status, target, doc_no)
            if clear_qr:
                conn.execute(
                    "UPDATE collab_docs SET status = ?, qr_token = NULL, updated_at = ? WHERE doc_no = ?;",
                    (target.value, now_iso, doc_no),
                )
            else:
                conn.execute(
                    "UPDATE collab_docs SET status = ?, updated_at = ? WHERE doc_no = ?;",
                    (target.value, now_iso, doc_no),
                )
            if qms_status is not None:
                conn.execute(
                    "UPDATE collab_doc_lines SET qms_status = ? WHERE doc_no = ?;",
                    (qms_status, doc_no),
                )
            ev_payload = dict(payload)
            ev_payload["payload_hash"] = p_hash
            self.store.append_event(
                conn,
                doc_no=doc_no,
                event_type=event_type,
                actor=actor,
                channel="sync",
                payload=ev_payload,
                created_at=now_iso,
                idempotency_key=ev_idem,
            )
            return _require_doc(self.store.get_doc(conn, doc_no), doc_no)

    def query_status(
        self,
        role: RoleLock,
        *,
        partner_id: str | None = None,
        doc_no: str | None = None,
        caller_partner_id: str | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Quantity & QMS status projection only (strict partner isolation, zero financial amounts)."""
        _assert_role(role, Action.QUERY_STATUS)
        if role == RoleLock.COLLAB_INTAKE_AI and not caller_partner_id:
            raise AccessDeniedError("collab_intake_ai must specify caller_partner_id")
        if caller_partner_id is not None:
            clean_caller = require_non_empty(caller_partner_id, field_name="caller_partner_id")
            if partner_id is not None and partner_id.strip() != clean_caller:
                raise PartnerMismatchError("cannot query another partner's documents")
            effective_partner = clean_caller
        else:
            effective_partner = None if partner_id is None else partner_id.strip()

        with self.store.read_conn() as conn:
            if doc_no is not None:
                doc = self.store.get_doc(conn, doc_no)
                if doc is None:
                    return ()
                if effective_partner is not None and doc.partner_id != effective_partner:
                    raise PartnerMismatchError("cannot access another partner's document")
                return (_project_status_doc(doc),)
            if not effective_partner:
                raise ValidationError("partner_id or doc_no is required")
            docs = self.store.list_docs_for_partner(conn, effective_partner)
            return tuple(_project_status_doc(d) for d in docs)

    def _notify_best_effort(self, *, doc_no: str, msg: NotificationMessage) -> None:
        now_iso, _ = self._now_stamp()
        try:
            self.notifier.notify(msg)
        except Exception as exc:
            with self.store.write_tx() as conn:
                self.store.append_event(
                    conn,
                    doc_no=doc_no,
                    event_type="notify_failed",
                    actor="system",
                    channel=msg.channel,
                    payload={"error": str(exc), "recipient": msg.recipient},
                    created_at=now_iso,
                )
            return
        with self.store.write_tx() as conn:
            self.store.append_event(
                conn,
                doc_no=doc_no,
                event_type="notify_sent",
                actor="system",
                channel=msg.channel,
                payload={"recipient": msg.recipient, "subject": msg.subject},
                created_at=now_iso,
            )


def _parse_single_ack_batch(
    item: Any, valid_line_nos: set[int], doc_no: str
) -> tuple[int, date, Decimal]:
    if not isinstance(item, Mapping):
        raise ValidationError("each promised batch must be an object")
    ln_raw = item.get("po_line_no")
    if isinstance(ln_raw, bool) or ln_raw in (None, ""):
        raise ValidationError("po_line_no is required in promised_batches")
    try:
        po_line_no = int(ln_raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid po_line_no: {ln_raw!r}") from exc
    if po_line_no not in valid_line_nos:
        raise ValidationError(f"po_line_no {po_line_no} not found in {doc_no}")
    date_raw = str(item.get("promised_date") or "").strip()
    try:
        p_date = date.fromisoformat(date_raw)
    except ValueError as exc:
        raise ValidationError(f"invalid promised_date: {date_raw!r}") from exc
    p_qty = parse_decimal(item.get("promised_qty"), field_name="promised_qty")
    return po_line_no, p_date, p_qty


def _validate_push_line_nos(po_line_nos: Sequence[int] | None) -> list[int] | None:
    if po_line_nos is None:
        return None
    if isinstance(po_line_nos, (str, bytes)):
        raise ValidationError("po_line_nos must be a sequence of positive integers")
    out: list[int] = []
    seen: set[int] = set()
    for raw in po_line_nos:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise ValidationError(f"invalid po_line_no in push_po: {raw!r}")
        if raw in seen:
            raise ValidationError(f"duplicate po_line_no in push_po: {raw}")
        seen.add(raw)
        out.append(raw)
    if not out:
        raise ValidationError("po_line_nos cannot be empty")
    return out


def _canonicalize_raw_ack_batches(
    promised_batches: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    if promised_batches is None:
        return None
    if isinstance(promised_batches, (str, bytes)):
        raise ValidationError("promised_batches must be a list of objects")
    safe: list[dict[str, Any]] = []
    for item in promised_batches:
        if not isinstance(item, Mapping):
            raise ValidationError("each promised_batches entry must be an object")
        row: dict[str, Any] = {}
        for k, v in item.items():
            row[str(k)] = format_decimal(v) if isinstance(v, Decimal) else (
                v.isoformat() if isinstance(v, date) else v
            )
        safe.append(row)
    return safe


def _collect_ack_diff_reasons(
    po_no: str,
    line_by_po_line: dict[int, Any],
    grouped: dict[int, list[tuple[date, Decimal]]],
    due_dates: dict[str, Any],
    clean_note: str,
    *,
    source_channel: str = "portal_authenticated",
) -> list[str]:
    diff_reasons: list[str] = []
    for po_line_no, ln in sorted(line_by_po_line.items()):
        batches = grouped[po_line_no]
        total_qty = sum((q for _, q in batches), ZERO)
        if total_qty != ln.req_qty:
            diff_reasons.append(f"ack_qty_changed:{po_no}#{po_line_no}:{total_qty}!={ln.req_qty}")
        if len(batches) > 1:
            diff_reasons.append(f"ack_split_batches:{po_no}#{po_line_no}:{len(batches)}")
        orig_due_raw = str(due_dates.get(str(po_line_no)) or ln.extra.get("due_date") or "").strip()
        if orig_due_raw and any(b_date > date.fromisoformat(orig_due_raw) for b_date, _ in batches):
            diff_reasons.append(f"ack_date_delayed:{po_no}#{po_line_no}")
    if clean_note and (
        source_channel != "email"
        or has_substantive_email_body(clean_note, allow_quoted_lines=False)
    ):
        diff_reasons.append("ack_has_supplier_note")
    return diff_reasons


def _evaluate_po_ack_batches(
    doc: DocRecord,
    promised_batches: Sequence[Mapping[str, Any]] | None,
    clean_note: str,
    *,
    source_channel: str = "portal_authenticated",
) -> tuple[list[dict[str, Any]], list[str]]:
    """Normalize supplier PO acknowledgement batches and detect schedule/qty/note diffs."""
    po_no = str(doc.extra.get("po_no") or doc.erp_ref.get("po_no") or "")
    raw_due = doc.extra.get("po_due_dates")
    due_dates: dict[str, Any] = raw_due if isinstance(raw_due, dict) else {}
    line_by_po_line = {ln.ref_line_no: ln for ln in doc.lines}
    if not line_by_po_line:
        raise ValidationError(f"po_push {doc.doc_no} has no lines to acknowledge")

    raw_items: list[Mapping[str, Any]] = (
        [
            {
                "po_line_no": ln.ref_line_no,
                "promised_date": str(due_dates.get(str(ln.ref_line_no)) or ln.extra.get("due_date") or ""),
                "promised_qty": format_decimal(ln.req_qty),
            }
            for ln in doc.lines
        ]
        if promised_batches is None
        else list(promised_batches)
    )
    if not raw_items:
        raise ValidationError("promised_batches must not be empty")

    grouped: dict[int, list[tuple[date, Decimal]]] = {}
    normalized: list[dict[str, Any]] = []
    valid_line_nos = set(line_by_po_line)
    for item in raw_items:
        po_line_no, p_date, p_qty = _parse_single_ack_batch(item, valid_line_nos, doc.doc_no)
        grouped.setdefault(po_line_no, []).append((p_date, p_qty))
        normalized.append(
            {
                "po_line_no": po_line_no,
                "promised_date": p_date.isoformat(),
                "promised_qty": format_decimal(p_qty),
            }
        )

    missing_lines = [ln_no for ln_no in line_by_po_line if ln_no not in grouped]
    if missing_lines:
        raise ValidationError(f"missing promised_batches for PO lines: {missing_lines}")
    normalized.sort(key=lambda b: (int(b["po_line_no"]), str(b["promised_date"])))
    diff_reasons = _collect_ack_diff_reasons(
        po_no, line_by_po_line, grouped, due_dates, clean_note, source_channel=source_channel
    )
    return normalized, diff_reasons


def _check_live_po_for_scan(
    key: LineKey,
    expected_item_no: str,
    expected_supplier: str,
    po: PoLineSnapshot | None,
) -> list[str]:
    label = f"{key.ref_doc_no}#{key.ref_line_no}"
    if po is None:
        return [f"scan_erp_po_missing:{label}"]
    if po.db != key.ref_db:
        return [f"scan_erp_db_mismatch:{label}"]
    if po.supplier_erp_code != expected_supplier:
        return [f"scan_erp_supplier_mismatch:{label}"]
    if po.status != "open":
        return [f"scan_erp_po_not_open:{label}:{po.status}"]
    if po.item_no != expected_item_no:
        return [f"scan_erp_item_mismatch:{label}"]
    return []


def _project_status_doc(doc: DocRecord) -> dict[str, Any]:
    return {
        "doc_no": doc.doc_no,
        "doc_type": doc.doc_type.value,
        "db": doc.db,
        "partner_id": doc.partner_id,
        "status": doc.status.value,
        "gate_level": doc.gate_level.value,
        "version": doc.version,
        "expires_at": doc.expires_at,
        "erp_ref": dict(doc.erp_ref),
        "lines": [
            {
                "line_no": ln.line_no,
                "ref_db": ln.ref_db,
                "ref_doc_no": ln.ref_doc_no,
                "ref_line_no": ln.ref_line_no,
                "item_no": ln.item_no,
                "item_name": ln.item_name,
                "req_qty": format_decimal(ln.req_qty),
                "actual_qty": None if ln.actual_qty is None else format_decimal(ln.actual_qty),
                "diff_qty": None if ln.diff_qty is None else format_decimal(ln.diff_qty),
                "qms_status": ln.qms_status,
            }
            for ln in doc.lines
        ],
    }


__all__ = ["SrmEngine"]
