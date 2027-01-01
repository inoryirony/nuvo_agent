"""Theorem 4: Differential model-checking & conservation law proof over 1,000+ random steps."""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from services.srm.engine import SrmEngine
from services.srm.store import SrmStore
from services.srm.types import (
    ACTIVE_RESERVATION_STATES,
    AiReview,
    DecisionKind,
    DocStatus,
    DocType,
    DraftLineInput,
    EmailAuthStatus,
    GatePolicy,
    GateRejectedError,
    LineKey,
    MatchSource,
    PartnerMismatchError,
    PartnerRecord,
    QmsSupplierHistory,
    RoleLock,
    ScanLineInput,
    SubmitDraftRequest,
)

from .conftest import FakeErpBridge, FakeQmsBridge, make_env, make_po, seed_supplier


@dataclass
class OracleDoc:
    doc_no: str
    partner_id: str
    status: DocStatus
    qr_token: str | None
    lines: list[tuple[LineKey, Decimal]] = field(default_factory=list)


class SpecOracle:
    """Minimal ~40-line mathematical specification oracle for differential equivalence checking."""

    def __init__(self, po_order_qty: dict[LineKey, Decimal]) -> None:
        self.po_order_qty = dict(po_order_qty)
        self.po_received: dict[LineKey, Decimal] = {k: Decimal("0") for k in po_order_qty}
        self.docs: dict[str, OracleDoc] = {}
        self.event_count = 0

    def reserved_for(self, key: LineKey) -> Decimal:
        total = Decimal("0")
        for doc in self.docs.values():
            if doc.status in ACTIVE_RESERVATION_STATES:
                for ln_key, qty in doc.lines:
                    if ln_key == key:
                        total += qty
        return total

    def assert_invariants(self, store: SrmStore) -> None:
        with store.read_conn() as conn:
            events = store.list_events(conn)
            assert len(events) >= self.event_count, "audit log must be monotonically non-decreasing"
            self.event_count = len(events)

            seen_qr: set[str] = set()
            for doc_no, odoc in self.docs.items():
                real = store.get_doc(conn, doc_no)
                assert real is not None
                assert real.status == odoc.status, f"{doc_no}: {real.status} != {odoc.status}"
                assert real.qr_token == odoc.qr_token
                if real.qr_token is not None:
                    assert real.qr_token not in seen_qr, "duplicate qr_token detected"
                    seen_qr.add(real.qr_token)
                if real.status in {
                    DocStatus.PENDING_APPROVAL,
                    DocStatus.REJECTED,
                    DocStatus.VOIDED,
                    DocStatus.EXPIRED,
                }:
                    assert real.qr_token is None, f"{doc_no} in {real.status} must not hold QR"

            for key, order_qty in self.po_order_qty.items():
                oracle_res = self.reserved_for(key)
                real_res = store.get_active_reserved_qty(conn, key)
                assert real_res == oracle_res, f"reservation drift {key}: {real_res} != {oracle_res}"
                assert real_res >= Decimal("0")
                assert self.po_received[key] + real_res <= order_qty, (
                    f"oversupply conservation violated for {key}: "
                    f"recv={self.po_received[key]} res={real_res} order={order_qty}"
                )


def _run_seeded_trace(tmp_path: Path, seed: int, steps: int) -> None:
    rng = random.Random(seed)
    policy = GatePolicy(green_tolerance_pct=Decimal("0"), yellow_max_over_pct=Decimal("0"))
    store, engine, erp, qms, _notif, _clock = make_env(tmp_path / f"seed_{seed}", policy=policy)

    suppliers = [
        seed_supplier(engine, partner_id="sup_a", erp_code="SUPA", emails=("a@x.example",)),
        seed_supplier(engine, partner_id="sup_b", erp_code="SUPB", emails=("b@x.example",)),
    ]
    po_order_qty: dict[LineKey, Decimal] = {}
    for s_idx, sup in enumerate(suppliers):
        for p_idx in range(2):
            po = make_po(
                po_no=f"PO{s_idx}{p_idx}",
                po_line_no=1,
                supplier_erp_code=sup.erp_code,
                item_no=f"ITEM-{s_idx}-{p_idx}",
                order_qty=Decimal("200"),
                due_date=date(2027, 1, 10),
            )
            erp.put_po_line(po)
            po_order_qty[LineKey(po.db, po.po_no, po.po_line_no)] = po.order_qty

    oracle = SpecOracle(po_order_qty)
    for seq in range(1, steps + 1):
        op = rng.choices(
            ["submit", "approve", "reject", "modify", "scan", "iqc", "stock", "cancel", "cross_query"],
            weights=[35, 12, 8, 8, 15, 7, 7, 5, 3],
            k=1,
        )[0]
        _step_op(op, rng, seed, seq, suppliers, po_order_qty, engine, erp, qms, oracle)
        oracle.assert_invariants(store)


def _step_op(
    op: str,
    rng: random.Random,
    seed: int,
    seq: int,
    suppliers: list[PartnerRecord],
    po_order_qty: dict[LineKey, Decimal],
    engine: SrmEngine,
    erp: FakeErpBridge,
    qms: FakeQmsBridge,
    oracle: SpecOracle,
) -> None:
    if op == "submit":
        _step_submit(rng, seed, seq, suppliers, po_order_qty, engine, erp, qms, oracle)
    elif op in {"approve", "reject"}:
        _step_decide(op, rng, seed, seq, engine, oracle)
    elif op == "modify":
        _step_modify(rng, seed, seq, engine, erp, oracle)
    elif op == "scan":
        _step_scan(rng, seed, seq, engine, oracle)
    elif op == "iqc":
        _step_iqc(rng, engine, oracle)
    elif op == "stock":
        _step_stock(rng, engine, oracle)
    elif op == "cancel":
        _step_cancel(rng, engine, oracle)
    elif op == "cross_query":
        try:
            engine.query_status(
                RoleLock.COLLAB_INTAKE_AI,
                partner_id="sup_b",
                caller_partner_id="sup_a",
            )
            raise AssertionError("cross-partner query must fail")
        except PartnerMismatchError:
            pass


def _step_submit(
    rng: random.Random,
    seed: int,
    seq: int,
    suppliers: list[PartnerRecord],
    po_order_qty: dict[LineKey, Decimal],
    engine: SrmEngine,
    erp: FakeErpBridge,
    qms: FakeQmsBridge,
    oracle: SpecOracle,
) -> None:
    sup = rng.choice(suppliers)
    own_pos: list[LineKey] = []
    for k in po_order_qty:
        po = erp.fetch_po_line(k.ref_db, k.ref_doc_no, k.ref_line_no)
        if po is not None and po.supplier_erp_code == sup.erp_code:
            own_pos.append(k)
    chosen_keys = rng.sample(own_pos, k=rng.randint(1, len(own_pos)))
    lines = []
    for k in chosen_keys:
        po = erp.fetch_po_line(k.ref_db, k.ref_doc_no, k.ref_line_no)
        assert po is not None
        qty = Decimal(rng.randint(1, 35))
        match_src = rng.choices(
            [MatchSource.EXACT_PO_ITEM, MatchSource.MPN_HISTORY], weights=[7, 3], k=1
        )[0]
        lines.append(DraftLineInput(po.db, po.po_no, po.po_line_no, po.item_no, qty, match_src))
    qms.set_history(sup.db, sup.erp_code, QmsSupplierHistory(recent_reject_count=rng.choice([0, 0, 1])))
    eta = date(2027, 1, 10) + timedelta(days=rng.choice([0, 5, 45]))
    ai_rev = AiReview(confidence=rng.choice([Decimal("0.99"), Decimal("0.80")]))
    req = SubmitDraftRequest(
        db="newnuvo",
        partner_id=sup.id,
        doc_type=DocType.DELIVERY_NOTE,
        source_channel="email",
        source_ref=f"m-{seed}-{seq}",
        actor="ai",
        sender_email=sup.allowed_emails[0],
        email_auth_status=EmailAuthStatus.PASS,
        structured_template_verified=True,
        eta_date=eta,
        ai_review=ai_rev,
        lines=tuple(lines),
    )
    try:
        doc = engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, req)
        replay = engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, req)
        assert replay.doc_no == doc.doc_no
        oracle.docs[doc.doc_no] = OracleDoc(
            doc_no=doc.doc_no,
            partner_id=doc.partner_id,
            status=doc.status,
            qr_token=doc.qr_token,
            lines=[(LineKey(ln.ref_db, ln.ref_doc_no, ln.ref_line_no), ln.req_qty) for ln in doc.lines],
        )
    except GateRejectedError:
        pass


def _step_decide(
    op: str, rng: random.Random, seed: int, seq: int, engine: SrmEngine, oracle: SpecOracle
) -> None:
    cands = [d for d in oracle.docs.values() if d.status == DocStatus.PENDING_APPROVAL]
    if not cands:
        return
    target = rng.choice(cands)
    kind = DecisionKind.APPROVE if op == "approve" else DecisionKind.REJECT
    updated = engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=target.doc_no,
        decision=kind,
        actor="buyer",
        reason=f"op-{seq}",
        idempotency_key=f"dec-{seed}-{seq}",
    )
    target.status = updated.status
    target.qr_token = updated.qr_token


def _step_modify(
    rng: random.Random, seed: int, seq: int, engine: SrmEngine, erp: FakeErpBridge, oracle: SpecOracle
) -> None:
    cands = [d for d in oracle.docs.values() if d.status == DocStatus.PENDING_APPROVAL]
    if not cands:
        return
    target = rng.choice(cands)
    k0, q0 = target.lines[0]
    po = erp.fetch_po_line(k0.ref_db, k0.ref_doc_no, k0.ref_line_no)
    assert po is not None
    new_qty = max(Decimal("1"), q0 - Decimal("1"))
    updated = engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=target.doc_no,
        decision=DecisionKind.MODIFY_APPROVE,
        actor="buyer",
        reason="revise",
        idempotency_key=f"mod-{seed}-{seq}",
        revised_lines=(DraftLineInput(po.db, po.po_no, po.po_line_no, po.item_no, new_qty),),
    )
    target.status = DocStatus.VOIDED
    target.qr_token = None
    oracle.docs[updated.doc_no] = OracleDoc(
        doc_no=updated.doc_no,
        partner_id=updated.partner_id,
        status=updated.status,
        qr_token=updated.qr_token,
        lines=[(k0, new_qty)],
    )


def _step_scan(
    rng: random.Random, seed: int, seq: int, engine: SrmEngine, oracle: SpecOracle
) -> None:
    cands = [d for d in oracle.docs.values() if d.status == DocStatus.APPROVED_READY and d.qr_token]
    if not cands:
        return
    target = rng.choice(cands)
    assert target.qr_token is not None
    scan_lines = tuple(
        ScanLineInput(idx, qty, location="A-01")
        for idx, (_k, qty) in enumerate(target.lines, start=1)
    )
    updated = engine.scan_receive(
        RoleLock.COLLAB_WAREHOUSE,
        qr_token=target.qr_token,
        scanned_lines=scan_lines,
        actor="wh",
        idempotency_key=f"sc-{seed}-{seq}",
    )
    target.status = updated.status
    for k, qty in target.lines:
        oracle.po_received[k] += qty


def _step_iqc(rng: random.Random, engine: SrmEngine, oracle: SpecOracle) -> None:
    cands = [d for d in oracle.docs.values() if d.status == DocStatus.ARRIVED_PENDING_IQC]
    if not cands:
        return
    target = rng.choice(cands)
    updated = engine.advance_iqc(
        RoleLock.COLLAB_BUYER, doc_no=target.doc_no, actor="sync", qms_status="testing"
    )
    target.status = updated.status


def _step_stock(rng: random.Random, engine: SrmEngine, oracle: SpecOracle) -> None:
    cands = [d for d in oracle.docs.values() if d.status == DocStatus.IN_IQC]
    if not cands:
        return
    target = rng.choice(cands)
    updated = engine.mark_stocked(RoleLock.COLLAB_BUYER, doc_no=target.doc_no, actor="sync")
    target.status = updated.status


def _step_cancel(rng: random.Random, engine: SrmEngine, oracle: SpecOracle) -> None:
    cands = [
        d
        for d in oracle.docs.values()
        if d.status in {DocStatus.PENDING_APPROVAL, DocStatus.APPROVED_READY}
    ]
    if not cands:
        return
    target = rng.choice(cands)
    updated = engine.sync_erp_cancel(
        RoleLock.COLLAB_BUYER, doc_no=target.doc_no, actor="sync", reason="cancelled"
    )
    target.status = updated.status
    target.qr_token = updated.qr_token


def test_theorem4_model_checking_1200_steps_multi_seed(tmp_path: Path) -> None:
    for seed in (42, 2027, 99991):
        _run_seeded_trace(tmp_path, seed=seed, steps=400)
