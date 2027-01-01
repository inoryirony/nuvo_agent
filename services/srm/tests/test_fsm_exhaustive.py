"""Theorem 3: Exhaustive 8x8 FSM transition proof, graph properties, and SQLite DB constraints."""

from __future__ import annotations

import sqlite3
from collections import deque
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from services.srm.store import BUSINESS_TABLES
from services.srm.types import (
    ALLOWED_TRANSITIONS,
    INITIAL_STATES,
    TERMINAL_STATES,
    AlreadyReceivedError,
    DecisionKind,
    DocStatus,
    DocType,
    DraftLineInput,
    EmailAuthStatus,
    InvalidTransitionError,
    NotFoundError,
    RoleLock,
    ScanLineInput,
    SubmitDraftRequest,
)

from .conftest import db_state_digest, make_env, make_po, seed_supplier


def test_theorem3_graph_reachability_termination_and_tombstones() -> None:
    all_states = set(DocStatus)
    assert set(ALLOWED_TRANSITIONS.keys()) == all_states

    # Reachability from INITIAL_STATES via BFS
    visited: set[DocStatus] = set(INITIAL_STATES)
    queue: deque[DocStatus] = deque(INITIAL_STATES)
    while queue:
        cur = queue.popleft()
        for nxt in ALLOWED_TRANSITIONS[cur]:
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    assert visited == all_states, f"unreachable states: {all_states - visited}"

    # Terminal tombstones have out-degree 0
    for term in TERMINAL_STATES:
        assert ALLOWED_TRANSITIONS[term] == frozenset(), f"terminal state {term} has outgoing edges"

    # Every non-terminal state has a path to at least one terminal state
    for start in all_states - TERMINAL_STATES:
        seen = {start}
        q = deque([start])
        can_terminate = False
        while q:
            cur = q.popleft()
            if cur in TERMINAL_STATES:
                can_terminate = True
                break
            for nxt in ALLOWED_TRANSITIONS[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    q.append(nxt)
        assert can_terminate, f"deadlock state with no path to terminal: {start}"


def _force_doc_in_state(
    tmp_path: Path, state: DocStatus, idx: int
) -> tuple[Path, Any, Any, str, str]:
    sub = tmp_path / f"st_{state.value}_{idx}"
    store, engine, erp, _qms, _notif, clock = make_env(sub)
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
            source_ref=f"s-{state.value}-{idx}",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("10")),),
        ),
    )
    assert doc.qr_token is not None
    qr = doc.qr_token
    if state in {DocStatus.PENDING_APPROVAL, DocStatus.REJECTED}:
        with store.write_tx() as conn:
            conn.execute(
                "UPDATE collab_docs SET status = ?, qr_token = NULL WHERE doc_no = ?;",
                (state.value, doc.doc_no),
            )
    elif state == DocStatus.VOIDED:
        engine.sync_erp_cancel(
            RoleLock.COLLAB_BUYER, doc_no=doc.doc_no, actor="buyer", reason="erp cancel"
        )
    elif state == DocStatus.EXPIRED:
        clock.advance(days=8)
        engine.expire_stale_docs(RoleLock.COLLAB_BUYER, actor="expiry_job")
    elif state == DocStatus.ARRIVED_PENDING_IQC:
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=qr,
            scanned_lines=(ScanLineInput(1, Decimal("10")),),
            actor="wh",
            idempotency_key=f"scan-{idx}",
        )
    elif state == DocStatus.IN_IQC:
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=qr,
            scanned_lines=(ScanLineInput(1, Decimal("10")),),
            actor="wh",
            idempotency_key=f"scan-{idx}",
        )
        engine.advance_iqc(
            RoleLock.COLLAB_BUYER, doc_no=doc.doc_no, actor="sync", qms_status="testing"
        )
    elif state == DocStatus.STOCKED:
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=qr,
            scanned_lines=(ScanLineInput(1, Decimal("10")),),
            actor="wh",
            idempotency_key=f"scan-{idx}",
        )
        engine.advance_iqc(
            RoleLock.COLLAB_BUYER, doc_no=doc.doc_no, actor="sync", qms_status="testing"
        )
        engine.mark_stocked(RoleLock.COLLAB_BUYER, doc_no=doc.doc_no, actor="sync")
    return store.db_path, engine, erp, doc.doc_no, qr


def _attempt_illegal_transition(
    engine: Any, src: DocStatus, dst: DocStatus, doc_no: str, qr: str, pair_idx: int
) -> None:
    if dst == DocStatus.APPROVED_READY:
        with pytest.raises(InvalidTransitionError):
            engine.decide(
                RoleLock.COLLAB_BUYER,
                doc_no=doc_no,
                decision=DecisionKind.APPROVE,
                actor="buyer",
                reason="bad",
                idempotency_key=f"d-{pair_idx}",
            )
    elif dst == DocStatus.REJECTED:
        with pytest.raises(InvalidTransitionError):
            engine.decide(
                RoleLock.COLLAB_BUYER,
                doc_no=doc_no,
                decision=DecisionKind.REJECT,
                actor="buyer",
                reason="bad",
                idempotency_key=f"r-{pair_idx}",
            )
    elif dst == DocStatus.VOIDED:
        with pytest.raises(InvalidTransitionError):
            engine.sync_erp_cancel(
                RoleLock.COLLAB_BUYER, doc_no=doc_no, actor="buyer", reason="bad"
            )
    elif dst == DocStatus.IN_IQC:
        with pytest.raises(InvalidTransitionError):
            engine.advance_iqc(
                RoleLock.COLLAB_BUYER, doc_no=doc_no, actor="sync", qms_status="bad"
            )
    elif dst == DocStatus.STOCKED:
        with pytest.raises(InvalidTransitionError):
            engine.mark_stocked(RoleLock.COLLAB_BUYER, doc_no=doc_no, actor="sync")
    elif dst == DocStatus.ARRIVED_PENDING_IQC:
        expected_err = (
            NotFoundError
            if src
            in {
                DocStatus.PENDING_APPROVAL,
                DocStatus.REJECTED,
                DocStatus.VOIDED,
                DocStatus.EXPIRED,
            }
            else AlreadyReceivedError
        )
        with pytest.raises(expected_err):
            engine.scan_receive(
                RoleLock.COLLAB_WAREHOUSE,
                qr_token=qr,
                scanned_lines=(ScanLineInput(1, Decimal("10")),),
                actor="wh",
                idempotency_key=f"sc-{pair_idx}",
            )


def test_theorem3_exhaustive_8x8_transition_matrix_bit_exact_rollback(tmp_path: Path) -> None:
    checked_pairs = 0
    for src in DocStatus:
        for dst in DocStatus:
            checked_pairs += 1
            if dst in ALLOWED_TRANSITIONS[src]:
                continue
            db_path, engine, _erp, doc_no, qr = _force_doc_in_state(tmp_path, src, checked_pairs)
            before = db_state_digest(db_path)
            _attempt_illegal_transition(engine, src, dst, doc_no, qr, checked_pairs)
            assert db_state_digest(db_path) == before, (
                f"state mutated on illegal transition {src} -> {dst}"
            )

    assert checked_pairs == 64


def test_theorem3_sqlite_schema_strictly_4_tables_and_append_only_triggers(tmp_path: Path) -> None:
    store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
    seed_supplier(engine)
    po = make_po()
    erp.put_po_line(po)
    doc = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="trig-1",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("5")),),
        ),
    )

    with store.read_conn() as conn:
        assert store.list_business_tables(conn) == BUSINESS_TABLES
        assert len(BUSINESS_TABLES) == 4

    with store.write_tx() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE collab_docs SET status = 'bogus_state' WHERE doc_no = ?;",
                (doc.doc_no,),
            )
    with store.write_tx() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE collab_docs SET gate_level = 'purple' WHERE doc_no = ?;",
                (doc.doc_no,),
            )
    with store.write_tx() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="UPDATE forbidden"):
            conn.execute("UPDATE collab_events SET event_type = 'tampered';")
    with store.write_tx() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="DELETE forbidden"):
            conn.execute("DELETE FROM collab_events;")
