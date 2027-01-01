"""Theorem 5: Real multi-threaded SQLite WAL concurrency linearizability proofs."""

from __future__ import annotations

import threading
from decimal import Decimal
from pathlib import Path

from services.srm.types import (
    AlreadyReceivedError,
    DocType,
    DraftLineInput,
    EmailAuthStatus,
    GateLevel,
    GatePolicy,
    GateRejectedError,
    RoleLock,
    ScanLineInput,
    SubmitDraftRequest,
)

from .conftest import make_env, make_po, seed_supplier

THREADS = 16


def test_theorem5_concurrent_oversupply_only_one_winner(tmp_path: Path) -> None:
    policy = GatePolicy(
        green_tolerance_pct=Decimal("0"),
        yellow_max_over_pct=Decimal("0"),
        hard_reject_excess=True,
    )
    _store, engine, erp, _qms, _notif, _clock = make_env(tmp_path, policy=policy)
    seed_supplier(engine)
    po = make_po(order_qty=Decimal("100"), received_qty=Decimal("0"))
    erp.put_po_line(po)

    barrier = threading.Barrier(THREADS)
    outcomes: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        try:
            doc = engine.submit_draft(
                RoleLock.COLLAB_INTAKE_AI,
                SubmitDraftRequest(
                    db="newnuvo",
                    partner_id="sup_a",
                    doc_type=DocType.DELIVERY_NOTE,
                    source_channel="email",
                    source_ref=f"race-{idx}",
                    actor="ai",
                    sender_email="ship@sup-a.example",
                    email_auth_status=EmailAuthStatus.PASS,
                    structured_template_verified=True,
                    lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("60")),),
                ),
            )
            res = (doc.gate_level.value, doc.doc_no)
        except GateRejectedError:
            res = ("red", "")
        with lock:
            outcomes.append(res)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
        assert not t.is_alive()

    greens = [o for o in outcomes if o[0] == GateLevel.GREEN.value]
    reds = [o for o in outcomes if o[0] == "red"]
    assert len(greens) == 1, f"expected strictly 1 green winner, got {outcomes}"
    assert len(reds) == THREADS - 1


def test_theorem5_concurrent_double_scan_calls_erp_exactly_once(tmp_path: Path) -> None:
    _store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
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
            source_ref="scan-race-doc",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("50")),),
        ),
    )
    assert doc.qr_token is not None

    barrier = threading.Barrier(THREADS)
    results: list[str] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        try:
            engine.scan_receive(
                RoleLock.COLLAB_WAREHOUSE,
                qr_token=doc.qr_token or "",
                scanned_lines=(ScanLineInput(1, Decimal("50")),),
                actor=f"wh-{idx}",
                idempotency_key=f"scan-race-{idx}",
            )
            tag = "ok"
        except AlreadyReceivedError:
            tag = "already"
        with lock:
            results.append(tag)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
        assert not t.is_alive()

    assert results.count("ok") == 1, results
    assert results.count("already") == THREADS - 1
    assert len(erp.write_calls) == 1


def test_theorem5_concurrent_doc_no_allocation_unique_and_gap_free(tmp_path: Path) -> None:
    _store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
    seed_supplier(engine)
    po = make_po(order_qty=Decimal("1000"))
    erp.put_po_line(po)

    barrier = threading.Barrier(THREADS)
    doc_nos: list[str] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        doc = engine.submit_draft(
            RoleLock.COLLAB_INTAKE_AI,
            SubmitDraftRequest(
                db="newnuvo",
                partner_id="sup_a",
                doc_type=DocType.DELIVERY_NOTE,
                source_channel="email",
                source_ref=f"seq-{idx}",
                actor="ai",
                sender_email="ship@sup-a.example",
                email_auth_status=EmailAuthStatus.PASS,
                structured_template_verified=True,
                lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("10")),),
            ),
        )
        with lock:
            doc_nos.append(doc.doc_no)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
        assert not t.is_alive()

    expected = [f"SN20270105-{i:03d}" for i in range(1, THREADS + 1)]
    assert sorted(doc_nos) == expected
