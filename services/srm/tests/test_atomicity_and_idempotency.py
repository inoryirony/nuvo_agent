"""Theorem 6: Idempotency, conflict detection, ERP fault rollback, and notify decoupling proofs."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from services.srm.store import SrmStore
from services.srm.types import (
    AlreadyReceivedError,
    DecisionKind,
    DocStatus,
    DocType,
    DraftLineInput,
    EmailAuthStatus,
    ExternalBridgeError,
    GatePolicy,
    GateRejectedError,
    IdempotencyConflictError,
    InvalidTransitionError,
    NotFoundError,
    PartnerMismatchError,
    PartnerType,
    RoleLock,
    ScanLineInput,
    SubmitDraftRequest,
    ValidationError,
)

from .conftest import make_env, make_po, seed_supplier


def test_theorem6_submit_idempotency_and_payload_conflict(tmp_path: Path) -> None:
    _store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
    seed_supplier(engine)
    po = make_po(order_qty=Decimal("100"))
    erp.put_po_line(po)

    req1 = SubmitDraftRequest(
        db="newnuvo",
        partner_id="sup_a",
        doc_type=DocType.DELIVERY_NOTE,
        source_channel="email",
        source_ref="msg-idem-1",
        actor="ai",
        sender_email="ship@sup-a.example",
        email_auth_status=EmailAuthStatus.PASS,
        structured_template_verified=True,
        lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("20")),),
    )
    first = engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, req1)
    second = engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, req1)
    assert second == first

    req_tampered = SubmitDraftRequest(
        db="newnuvo",
        partner_id="sup_a",
        doc_type=DocType.DELIVERY_NOTE,
        source_channel="email",
        source_ref="msg-idem-1",
        actor="ai",
        sender_email="ship@sup-a.example",
        email_auth_status=EmailAuthStatus.PASS,
        structured_template_verified=True,
        lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("25")),),
    )
    with pytest.raises(IdempotencyConflictError):
        engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, req_tampered)


def test_theorem6_erp_write_failure_rolls_back_and_retry_succeeds(tmp_path: Path) -> None:
    store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
    seed_supplier(engine)
    po = make_po(order_qty=Decimal("100"))
    erp.put_po_line(po)

    doc = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="erp-fail-doc",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("30")),),
        ),
    )
    assert doc.qr_token is not None

    erp.fail_next_write = RuntimeError("named pipe timeout")
    with pytest.raises(ExternalBridgeError, match="named pipe timeout"):
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=doc.qr_token,
            scanned_lines=(ScanLineInput(1, Decimal("30")),),
            actor="wh",
            idempotency_key="scan-retry-1",
        )

    with store.read_conn() as conn:
        reloaded = store.get_doc(conn, doc.doc_no)
        assert reloaded is not None
        assert reloaded.status == DocStatus.APPROVED_READY
        assert reloaded.erp_ref == {}
        assert reloaded.lines[0].actual_qty is None
        events = [e.event_type for e in store.list_events(conn, doc.doc_no)]
        assert "scan_erp_failed" in events

    # Retry succeeds and replays cleanly with same idempotency key
    ok_doc = engine.scan_receive(
        RoleLock.COLLAB_WAREHOUSE,
        qr_token=doc.qr_token,
        scanned_lines=(ScanLineInput(1, Decimal("28"), diff_reason="short 2"),),
        actor="wh",
        idempotency_key="scan-retry-1",
    )
    assert ok_doc.status == DocStatus.ARRIVED_PENDING_IQC
    assert ok_doc.lines[0].diff_qty == Decimal("-2.0000")
    assert ok_doc.erp_ref["receipt_no"] == "RC00001"
    replay = engine.scan_receive(
        RoleLock.COLLAB_WAREHOUSE,
        qr_token=doc.qr_token,
        scanned_lines=(ScanLineInput(1, Decimal("28"), diff_reason="short 2"),),
        actor="wh",
        idempotency_key="scan-retry-1",
    )
    assert replay == ok_doc
    assert len(erp.write_calls) == 1

    with pytest.raises(IdempotencyConflictError):
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=doc.qr_token,
            scanned_lines=(ScanLineInput(1, Decimal("30")),),
            actor="wh",
            idempotency_key="scan-retry-1",
        )


def test_theorem6_notify_failure_never_rolls_back_erp_receipt(tmp_path: Path) -> None:
    store, engine, erp, _qms, notif, _clock = make_env(tmp_path)
    seed_supplier(engine)
    po = make_po(order_qty=Decimal("100"))
    erp.put_po_line(po)
    doc = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="notif-fail-doc",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("15")),),
        ),
    )
    assert doc.qr_token is not None

    notif.fail_next = RuntimeError("SMTP 550 temporary failure")
    received = engine.scan_receive(
        RoleLock.COLLAB_WAREHOUSE,
        qr_token=doc.qr_token,
        scanned_lines=(ScanLineInput(1, Decimal("15")),),
        actor="wh",
        idempotency_key="scan-notif-fail",
    )
    assert received.status == DocStatus.ARRIVED_PENDING_IQC
    assert received.erp_ref["receipt_no"] == "RC00001"
    assert len(erp.write_calls) == 1

    with store.read_conn() as conn:
        events = [e.event_type for e in store.list_events(conn, doc.doc_no)]
        assert "notify_failed" in events


def test_theorem6_modify_approve_enforces_hard_gate_and_full_idempotency(tmp_path: Path) -> None:
    policy = GatePolicy(green_tolerance_pct=Decimal("0"), yellow_max_over_pct=Decimal("0"))
    store, engine, erp, _qms, _notif, _clock = make_env(tmp_path, policy=policy)
    seed_supplier(engine)
    po = make_po(order_qty=Decimal("100"))
    po_other_db = make_po(db="oldnuvo", po_no="PO-OLD", order_qty=Decimal("100"))
    erp.put_po_line(po)
    erp.put_po_line(po_other_db)

    # Create a YELLOW pending_approval doc (auto_approve_green=False path simulated via mpn_infer).
    from services.srm.types import MatchSource

    pending = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="mod-gate-1",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("10"), MatchSource.MPN_HISTORY),),
        ),
    )
    assert pending.status == DocStatus.PENDING_APPROVAL

    # P0-1: over-qty, duplicate-line split over-qty, cross-db, price tamper all blocked!
    for idx, bad_lines in enumerate([
        (DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("101")),),
        (
            DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("60")),
            DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("50")),
        ),
        (DraftLineInput("oldnuvo", po_other_db.po_no, 1, po_other_db.item_no, Decimal("10")),),
        (
            DraftLineInput(
                "newnuvo", po.po_no, 1, po.item_no, Decimal("10"), claimed_unit_price=Decimal("0.01")
            ),
        ),
    ]):
        with pytest.raises(GateRejectedError):
            engine.decide(
                RoleLock.COLLAB_BUYER,
                doc_no=pending.doc_no,
                decision=DecisionKind.MODIFY_APPROVE,
                actor="buyer",
                reason="attack",
                idempotency_key=f"bad-{idx}",
                revised_lines=bad_lines,
            )

    # Valid modify succeeds; P1-3: changing warehouse/batch_no with same idempotency_key conflicts.
    ok_mod = engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=pending.doc_no,
        decision=DecisionKind.MODIFY_APPROVE,
        actor="buyer",
        reason="ok",
        idempotency_key="mod-ok-1",
        revised_lines=(
            DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("20"), warehouse="01", batch_no="B1"),
        ),
    )
    assert ok_mod.status == DocStatus.APPROVED_READY
    with pytest.raises(IdempotencyConflictError):
        engine.decide(
            RoleLock.COLLAB_BUYER,
            doc_no=pending.doc_no,
            decision=DecisionKind.MODIFY_APPROVE,
            actor="buyer",
            reason="ok",
            idempotency_key="mod-ok-1",
            revised_lines=(
                DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("20"), warehouse="99", batch_no="B2"),
            ),
        )
    # P0-1: cannot modify_approve an already APPROVED_READY doc.
    with pytest.raises(InvalidTransitionError):
        engine.decide(
            RoleLock.COLLAB_BUYER,
            doc_no=ok_mod.doc_no,
            decision=DecisionKind.MODIFY_APPROVE,
            actor="buyer",
            reason="illegal",
            idempotency_key="mod-illegal-approved",
            revised_lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("10")),),
        )
    # P1-5: push_po verifies ERP PO existence and does not collide with submit_draft source_ref.
    with pytest.raises(NotFoundError):
        engine.push_po(
            RoleLock.COLLAB_BUYER,
            db="newnuvo",
            partner_id="sup_a",
            po_no="MISSING-PO",
            actor="buyer",
            idempotency_key="pp-miss",
        )
    pp = engine.push_po(
        RoleLock.COLLAB_BUYER,
        db="newnuvo",
        partner_id="sup_a",
        po_no=po.po_no,
        actor="buyer",
        idempotency_key="mod-gate-1",
    )
    assert pp.doc_type == DocType.PO_PUSH
    with pytest.raises(InvalidTransitionError):
        engine.decide(
            RoleLock.COLLAB_BUYER,
            doc_no=pp.doc_no,
            decision=DecisionKind.MODIFY_APPROVE,
            actor="buyer",
            reason="illegal",
            idempotency_key="mod-illegal-pp",
            revised_lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("10")),),
        )
    with store.read_conn() as conn:
        assert store.get_doc(conn, pending.doc_no) is not None


def test_theorem6_scan_over_qty_zero_scan_and_lock_free_erp_call(tmp_path: Path) -> None:
    store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
    seed_supplier(engine)
    po = make_po(order_qty=Decimal("100"))
    erp.put_po_line(po)
    doc = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="scan-guards",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("10")),),
        ),
    )
    assert doc.qr_token is not None

    # P0-3: over-scan and all-zero scan rejected with zero ERP writes.
    with pytest.raises(GateRejectedError, match="over-quantity"):
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=doc.qr_token,
            scanned_lines=(ScanLineInput(1, Decimal("11")),),
            actor="wh",
            idempotency_key="scan-over",
        )
    with pytest.raises(ValidationError, match="zero"):
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=doc.qr_token,
            scanned_lines=(ScanLineInput(1, Decimal("0")),),
            actor="wh",
            idempotency_key="scan-zero",
        )
    assert len(erp.write_calls) == 0

    # P0-5: prove external ERP call happens OUTSIDE SQLite write lock (another conn writes freely).
    orig_write = erp.write_inbound
    side_write_ok = False
    second_scan_blocked = False

    def checked_write(doc, scanned_lines, *, idempotency_key: str):
        nonlocal side_write_ok, second_scan_blocked
        other_store = SrmStore(store.db_path)
        with other_store.write_tx() as conn:
            other_store.append_event(
                conn,
                doc_no=doc.doc_no,
                event_type="concurrent_probe",
                actor="probe",
                channel="test",
                payload={"ok": True},
                created_at="2027-01-05T00:00:00+00:00",
            )
            side_write_ok = True
        try:
            engine.scan_receive(
                RoleLock.COLLAB_WAREHOUSE,
                qr_token=doc.qr_token or "",
                scanned_lines=scanned_lines,
                actor="wh-dup",
                idempotency_key="scan-different-key",
            )
        except AlreadyReceivedError:
            second_scan_blocked = True
        return orig_write(doc, scanned_lines, idempotency_key=idempotency_key)

    erp.write_inbound = checked_write  # type: ignore[invalid-assignment]
    ok = engine.scan_receive(
        RoleLock.COLLAB_WAREHOUSE,
        qr_token=doc.qr_token,
        scanned_lines=(ScanLineInput(1, Decimal("10")),),
        actor="wh",
        idempotency_key="scan-clean",
    )
    assert ok.status == DocStatus.ARRIVED_PENDING_IQC
    assert side_write_ok is True
    assert second_scan_blocked is True
    assert len(erp.write_calls) == 1

    # P2-5: idempotent sync replay on advance_iqc & mark_stocked.
    iqc1 = engine.advance_iqc(
        RoleLock.COLLAB_BUYER, doc_no=doc.doc_no, actor="qms", qms_status="testing", idempotency_key="iqc-1"
    )
    iqc2 = engine.advance_iqc(
        RoleLock.COLLAB_BUYER, doc_no=doc.doc_no, actor="qms", qms_status="testing", idempotency_key="iqc-1"
    )
    assert iqc1 == iqc2
    st1 = engine.mark_stocked(
        RoleLock.COLLAB_BUYER, doc_no=doc.doc_no, actor="wh", qms_status="pass", idempotency_key="stk-1"
    )
    st2 = engine.mark_stocked(
        RoleLock.COLLAB_BUYER, doc_no=doc.doc_no, actor="wh", qms_status="pass", idempotency_key="stk-1"
    )
    assert st1 == st2


def test_theorem6_doc_no_past_999_red_retry_and_duplicate_partner(tmp_path: Path) -> None:
    store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
    seed_supplier(engine)
    # P2-4: duplicate partner raises domain IdempotencyConflictError.
    with pytest.raises(IdempotencyConflictError):
        engine.register_partner(
            RoleLock.COLLAB_BUYER,
            partner_id="sup_a",
            partner_type=PartnerType.SUPPLIER,
            db="newnuvo",
            erp_code="SUPA",
            name="Dup",
            allowed_emails=("ship@sup-a.example",),
        )
    # P0-4: numeric MAX past 999 avoids lexicographic "999" > "1000" collision.
    with store.write_tx() as conn:
        for seq in (998, 999, 1000):
            conn.execute(
                """
                INSERT INTO collab_docs (
                    doc_no, doc_type, db, partner_id, status, gate_level, version, qr_token,
                    source_channel, source_ref, payload_hash, ai_review_json, erp_ref_json,
                    extra_json, pdf_path, created_at, updated_at
                ) VALUES (?, 'delivery_note', 'newnuvo', 'sup_a', 'voided', 'green', 1, NULL,
                          'email', ?, 'h', '{}', '{}', '{}', '', '2027-01-05T00:00:00+00:00',
                          '2027-01-05T00:00:00+00:00');
                """,
                (f"SN20270105-{seq}", f"seed-{seq}"),
            )
        assert store.next_doc_no(conn, "SN", "20270105") == "SN20270105-1001"

    # P1-4: RED-rejected submission does not block retry once ERP PO quota is replenished.
    po = make_po(po_no="PO-RETRY", order_qty=Decimal("10"))
    erp.put_po_line(po)
    req = SubmitDraftRequest(
        db="newnuvo",
        partner_id="sup_a",
        doc_type=DocType.DELIVERY_NOTE,
        source_channel="email",
        source_ref="retry-after-red",
        actor="ai",
        sender_email="ship@sup-a.example",
        email_auth_status=EmailAuthStatus.PASS,
        structured_template_verified=True,
        lines=(DraftLineInput("newnuvo", "PO-RETRY", 1, po.item_no, Decimal("50")),),
    )
    with pytest.raises(GateRejectedError):
        engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, req)
    erp.put_po_line(make_po(po_no="PO-RETRY", order_qty=Decimal("100")))
    ok = engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, req)
    assert ok.status == DocStatus.APPROVED_READY
    assert ok.doc_no == "SN20270105-1001"

    # P1-5: partner mismatch on push_po rejected cleanly.
    seed_supplier(engine, partner_id="sup_b", erp_code="SUPB", emails=("b@sup-b.example",))
    with pytest.raises(PartnerMismatchError):
        engine.push_po(
            RoleLock.COLLAB_BUYER,
            db="newnuvo",
            partner_id="sup_b",
            po_no="PO-RETRY",
            actor="buyer",
            idempotency_key="pp-wrong-sup",
        )
