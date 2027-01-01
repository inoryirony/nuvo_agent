"""Core proofs for PO push/ack baseline, split-batch guard, and direct-approve whitelist."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from services.srm.engine import SrmEngine
from services.srm.store import BUSINESS_TABLES, SrmStore
from services.srm.tests.conftest import (
    FakeClock,
    FakeErpBridge,
    FakeNotifier,
    FakeQmsBridge,
)
from services.srm.types import (
    AccessDeniedError,
    DecisionKind,
    DocStatus,
    DocType,
    DraftLineInput,
    GateLevel,
    GatePolicy,
    IdempotencyConflictError,
    InvalidTransitionError,
    LineKey,
    PartnerMismatchError,
    PartnerType,
    PoLineSnapshot,
    RoleLock,
    SubmitDraftRequest,
    ValidationError,
)


def _setup_phase1_engine(
    tmp_path: Path, *, policy: GatePolicy
) -> tuple[SrmEngine, SrmStore, FakeErpBridge, FakeClock, FakeNotifier]:
    store = SrmStore(tmp_path / "phase1.sqlite3")
    erp = FakeErpBridge()
    qms = FakeQmsBridge()
    notifier = FakeNotifier()
    clock = FakeClock(datetime(2027, 1, 5, 9, 0, 0, tzinfo=UTC))
    engine = SrmEngine(store, erp=erp, qms=qms, notifier=notifier, policy=policy, clock=clock)
    engine.register_partner(
        RoleLock.COLLAB_BUYER,
        partner_id="sup_a",
        partner_type=PartnerType.SUPPLIER,
        db="newnuvo",
        erp_code="V-001",
        name="华立测试",
        allowed_emails=("ship@sup-a.example",),
        notify_channels=("wechat_service", "email"),
    )
    engine.register_partner(
        RoleLock.COLLAB_BUYER,
        partner_id="sup_wechat_only",
        partner_type=PartnerType.SUPPLIER,
        db="newnuvo",
        erp_code="V-002",
        name="个体小厂无邮箱",
        allowed_emails=(),
        notify_channels=("wechat_service",),
    )
    erp.put_po_line(
        PoLineSnapshot(
            db="newnuvo",
            po_no="PO100",
            po_line_no=1,
            supplier_erp_code="V-001",
            item_no="ITEM-A",
            item_name="贴片电容",
            spec="0402",
            unit="PCS",
            order_qty=Decimal("1000"),
            received_qty=Decimal("0"),
            unit_price=Decimal("0.1000"),
            due_date=date(2027, 1, 8),
            status="open",
            buyer_code="王小丽",
        )
    )
    erp.put_po_line(
        PoLineSnapshot(
            db="newnuvo",
            po_no="PO200",
            po_line_no=1,
            supplier_erp_code="V-002",
            item_no="ITEM-B",
            item_name="五金支架",
            spec="CNC",
            unit="PCS",
            order_qty=Decimal("300"),
            received_qty=Decimal("0"),
            unit_price=Decimal("4.5000"),
            due_date=date(2027, 1, 10),
            status="open",
            buyer_code="陈敏",
        )
    )
    return engine, store, erp, clock, notifier


def _h5_delivery_req(
    *,
    partner_id: str = "sup_a",
    po_no: str = "PO100",
    item_no: str = "ITEM-A",
    qty: str = "400",
    eta: date = date(2027, 1, 8),
    ref: str = "h5-1",
) -> SubmitDraftRequest:
    return SubmitDraftRequest(
        db="newnuvo",
        partner_id=partner_id,
        doc_type=DocType.DELIVERY_NOTE,
        source_channel="portal_authenticated",
        source_ref=ref,
        actor="supplier_h5",
        eta_date=eta,
        lines=(
            DraftLineInput(
                ref_db="newnuvo",
                ref_doc_no=po_no,
                ref_line_no=1,
                item_no=item_no,
                req_qty=Decimal(qty),
            ),
        ),
    )


def test_po_push_ack_does_not_reserve_quota_or_expire_and_enforces_whitelist(
    tmp_path: Path,
) -> None:
    policy = GatePolicy(
        auto_approve_green=False,
        direct_approve_partner_ids=("sup_a",),
        require_po_ack_for_green=True,
        buyer_route_map=(("王小丽", "buyer_wxl"),),
    )
    engine, store, _erp, clock, notifier = _setup_phase1_engine(tmp_path, policy=policy)

    # Un-acked PO must go yellow even for direct-approve whitelist partner.
    unacked = engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="200", ref="unacked-1"))
    assert unacked.gate_level == GateLevel.YELLOW
    assert unacked.status == DocStatus.PENDING_APPROVAL
    assert "po_not_acked:PO100#1" in unacked.ai_review["gate_reasons"]
    assert "auto_approve_disabled" not in unacked.ai_review["gate_reasons"]

    # Reject the un-acked draft to free quota, then push PO with require_ack=True.
    engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=unacked.doc_no,
        decision=DecisionKind.REJECT,
        actor="buyer_wxl",
        reason="先回签再发单",
        idempotency_key="rej-unacked",
    )

    pushed = engine.push_po(
        RoleLock.COLLAB_BUYER,
        db="newnuvo",
        partner_id="sup_a",
        po_no="PO100",
        actor="buyer_wxl",
        idempotency_key="push-100",
        require_ack=True,
    )
    assert pushed.doc_type == DocType.PO_PUSH
    assert pushed.status == DocStatus.PENDING_APPROVAL
    assert pushed.extra["ack_state"] == "awaiting_supplier"
    assert len(pushed.lines) == 1
    assert any(m.channel == "wechat_service" and m.doc_no == pushed.doc_no for m in notifier.messages)

    # PO_PUSH lines must NEVER reserve delivery quota.
    with store.read_conn() as conn:
        assert store.get_active_reserved_qty(conn, LineKey("newnuvo", "PO100", 1)) == Decimal("0")
        assert store.list_business_tables(conn) == BUSINESS_TABLES

    # Clean ack confirms immediately without buyer action and still leaves reserved qty at 0.
    acked = engine.ack_po(
        RoleLock.COLLAB_INTAKE_AI,
        doc_no=pushed.doc_no,
        partner_id="sup_a",
        actor="sup_a_h5",
        idempotency_key="ack-100",
    )
    assert acked.status == DocStatus.APPROVED_READY
    assert acked.gate_level == GateLevel.GREEN
    assert acked.qr_token is None
    assert acked.expires_at is None
    assert acked.extra["ack_state"] == "confirmed"

    # Idempotent replay returns identical doc; conflicting payload raises IdempotencyConflictError.
    replay = engine.ack_po(
        RoleLock.COLLAB_INTAKE_AI,
        doc_no=pushed.doc_no,
        partner_id="sup_a",
        actor="sup_a_h5",
        idempotency_key="ack-100",
    )
    assert replay.doc_no == acked.doc_no
    with pytest.raises(IdempotencyConflictError):
        engine.ack_po(
            RoleLock.COLLAB_INTAKE_AI,
            doc_no=pushed.doc_no,
            partner_id="sup_a",
            actor="sup_a_h5",
            idempotency_key="ack-100",
            note="改备注冲突",
        )

    # Confirmed PO_PUSH baseline must NEVER expire even after 30 days.
    clock.advance(days=30)
    expired = engine.expire_stale_docs(RoleLock.COLLAB_BUYER, actor="cron")
    assert expired == ()

    # Now whitelist partner submitting against confirmed PO goes GREEN with QR immediately.
    clock.advance(days=-30)
    green_doc = engine.submit_draft(RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="400", ref="acked-ok"))
    assert green_doc.gate_level == GateLevel.GREEN
    assert green_doc.status == DocStatus.APPROVED_READY
    assert green_doc.qr_token is not None

    # Non-whitelist WeChat-only supplier (zero emails) can push & clean-ack, but delivery defaults to buyer confirm.
    pushed_wx = engine.push_po(
        RoleLock.COLLAB_BUYER,
        db="newnuvo",
        partner_id="sup_wechat_only",
        po_no="PO200",
        actor="buyer_cm",
        idempotency_key="push-200",
        require_ack=True,
    )
    acked_wx = engine.ack_po(
        RoleLock.COLLAB_INTAKE_AI,
        doc_no=pushed_wx.doc_no,
        partner_id="sup_wechat_only",
        actor="wx_user",
        idempotency_key="ack-200",
    )
    assert acked_wx.status == DocStatus.APPROVED_READY
    wx_del = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        _h5_delivery_req(
            partner_id="sup_wechat_only",
            po_no="PO200",
            item_no="ITEM-B",
            qty="100",
            eta=date(2027, 1, 10),
            ref="wx-del-1",
        ),
    )
    assert wx_del.gate_level == GateLevel.YELLOW
    assert wx_del.status == DocStatus.PENDING_APPROVAL
    assert wx_del.ai_review["gate_reasons"] == ["auto_approve_disabled"]


def test_split_batch_ack_requires_buyer_approval_and_guards_batch_qty_and_eta(
    tmp_path: Path,
) -> None:
    policy = GatePolicy(
        auto_approve_green=True,
        require_po_ack_for_green=True,
        eta_window_days_before=2,
        eta_window_days_after=3,
        buyer_route_map=(("王小丽", "buyer_wxl"),),
    )
    engine, _store, _erp, _clock, _notifier = _setup_phase1_engine(tmp_path, policy=policy)
    pushed = engine.push_po(
        RoleLock.COLLAB_BUYER,
        db="newnuvo",
        partner_id="sup_a",
        po_no="PO100",
        actor="buyer_wxl",
        idempotency_key="push-split",
        require_ack=True,
    )

    # Buyer cannot approve PO_PUSH before supplier responds; modify_approve forbidden on PO_PUSH.
    with pytest.raises(InvalidTransitionError):
        engine.decide(
            RoleLock.COLLAB_BUYER,
            doc_no=pushed.doc_no,
            decision=DecisionKind.APPROVE,
            actor="buyer_wxl",
            reason="提前批",
            idempotency_key="premature-approve",
        )
    with pytest.raises(InvalidTransitionError):
        engine.decide(
            RoleLock.COLLAB_BUYER,
            doc_no=pushed.doc_no,
            decision=DecisionKind.MODIFY_APPROVE,
            actor="buyer_wxl",
            reason="不允许改单",
            idempotency_key="bad-mod",
            revised_lines=(
                DraftLineInput(ref_db="newnuvo", ref_doc_no="PO100", ref_line_no=1, item_no="ITEM-A", req_qty=Decimal("500")),
            ),
        )

    # RBAC & partner isolation on ack_po.
    with pytest.raises(AccessDeniedError):
        engine.ack_po(
            RoleLock.COLLAB_BUYER,
            doc_no=pushed.doc_no,
            partner_id="sup_a",
            actor="buyer_wxl",
            idempotency_key="bad-role",
        )
    with pytest.raises(PartnerMismatchError):
        engine.ack_po(
            RoleLock.COLLAB_INTAKE_AI,
            doc_no=pushed.doc_no,
            partner_id="sup_wechat_only",
            actor="spoof",
            idempotency_key="bad-partner",
        )

    # Supplier splits into 2 batches (400 on 01-08, 600 on 01-14) with delay + note -> awaiting_buyer.
    pending_ack = engine.ack_po(
        RoleLock.COLLAB_INTAKE_AI,
        doc_no=pushed.doc_no,
        partner_id="sup_a",
        actor="sup_a_h5",
        idempotency_key="ack-split",
        promised_batches=[
            {"po_line_no": 1, "promised_date": "2027-01-08", "promised_qty": "400"},
            {"po_line_no": 1, "promised_date": "2027-01-14", "promised_qty": "600"},
        ],
        note="产能紧张，分两批交货",
    )
    assert pending_ack.status == DocStatus.PENDING_APPROVAL
    assert pending_ack.extra["ack_state"] == "awaiting_buyer"
    assert "ack_split_batches:PO100#1:2" in pending_ack.extra["ack_diff_reasons"]
    assert "ack_date_delayed:PO100#1" in pending_ack.extra["ack_diff_reasons"]
    assert "ack_has_supplier_note" in pending_ack.extra["ack_diff_reasons"]

    # Buyer approves split schedule -> confirmed, qr_token stays None.
    confirmed = engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=pushed.doc_no,
        decision=DecisionKind.APPROVE,
        actor="buyer_wxl",
        reason="同意分两批",
        idempotency_key="approve-split",
    )
    assert confirmed.status == DocStatus.APPROVED_READY
    assert confirmed.qr_token is None
    assert confirmed.extra["ack_state"] == "confirmed"

    # Dumping 700 on batch-1 date exceeds batch-1 cap (400) -> yellow.
    over_batch = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="700", eta=date(2027, 1, 8), ref="over-batch")
    )
    assert over_batch.gate_level == GateLevel.YELLOW
    assert "exceeds_committed_batch:PO100#1" in over_batch.ai_review["gate_reasons"]
    engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=over_batch.doc_no,
        decision=DecisionKind.REJECT,
        actor="buyer_wxl",
        reason="按首批数量送",
        idempotency_key="rej-over-batch",
    )

    # Delivering within batch-1 cap (400) on 01-08 -> green!
    ok_batch1 = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="400", eta=date(2027, 1, 8), ref="ok-batch-1")
    )
    assert ok_batch1.gate_level == GateLevel.GREEN
    assert ok_batch1.status == DocStatus.APPROVED_READY

    # Delivering outside promised schedule window (2027-01-25 > 01-14 + 3d) -> yellow.
    late_doc = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="200", eta=date(2027, 1, 25), ref="late-eta")
    )
    assert late_doc.gate_level == GateLevel.YELLOW
    assert "eta_outside_promised_schedule:PO100#1" in late_doc.ai_review["gate_reasons"]
    engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=late_doc.doc_no,
        decision=DecisionKind.REJECT,
        actor="buyer_wxl",
        reason="交期超窗驳回",
        idempotency_key="rej-late-eta",
    )

    # P0-2 regression: consecutive second delivery on batch-1 date (01-08) CANNOT pull batch-2 (01-14, before=2 -> earliest 01-12)!
    early_dump = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="600", eta=date(2027, 1, 8), ref="early-dump-b2")
    )
    assert early_dump.gate_level == GateLevel.YELLOW
    assert "exceeds_committed_batch:PO100#1" in early_dump.ai_review["gate_reasons"]
    engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=early_dump.doc_no,
        decision=DecisionKind.REJECT,
        actor="buyer_wxl",
        reason="不能提前透支二批",
        idempotency_key="rej-early-dump-b2",
    )

    # Delivering batch-2 on 01-12 (within 2d window before 01-14) -> green!
    ok_batch2 = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="600", eta=date(2027, 1, 12), ref="ok-batch-2")
    )
    assert ok_batch2.gate_level == GateLevel.GREEN
    assert ok_batch2.status == DocStatus.APPROVED_READY


def test_p0_reduced_batch_exhausted_cap_and_pre_push_received_qty(tmp_path: Path) -> None:
    """P0-1 & P0-3: single reduced batch, cap==0 exhaustion, and pre-push received_qty baseline."""
    policy = GatePolicy(
        auto_approve_green=True,
        require_po_ack_for_green=True,
        eta_window_days_before=2,
        eta_window_days_after=3,
    )
    engine, _store, erp, _clock, _notifier = _setup_phase1_engine(tmp_path, policy=policy)
    # Add line 2 with pre-existing received_qty=200 out of 2000 (open=1800)
    erp.put_po_line(
        PoLineSnapshot(
            db="newnuvo",
            po_no="PO100",
            po_line_no=2,
            supplier_erp_code="V-001",
            item_no="R0603-10K",
            item_name="贴片电阻 10K",
            spec="0603",
            unit="PCS",
            order_qty=Decimal("2000"),
            received_qty=Decimal("200"),
            unit_price=Decimal("0.0100"),
            due_date=date(2027, 1, 8),
            status="open",
            buyer_code="王小丽",
        )
    )

    # Push line 1 only: supplier commits single reduced batch of 600 (out of 1000) -> buyer approves.
    pp1 = engine.push_po(
        RoleLock.COLLAB_BUYER,
        db="newnuvo",
        partner_id="sup_a",
        po_no="PO100",
        actor="buyer_wxl",
        idempotency_key="push-l1-only",
        po_line_nos=[1],
        require_ack=True,
    )
    engine.ack_po(
        RoleLock.COLLAB_INTAKE_AI,
        doc_no=pp1.doc_no,
        partner_id="sup_a",
        actor="sup_user",
        idempotency_key="ack-reduced-600",
        promised_batches=[{"po_line_no": 1, "promised_date": "2027-01-08", "promised_qty": Decimal("600")}],
        note="--\n只能先交 600",
        source_channel="portal_authenticated",
    )
    engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=pp1.doc_no,
        decision=DecisionKind.APPROVE,
        actor="buyer_wxl",
        reason="同意先交 600",
        idempotency_key="app-reduced-600",
    )

    # Single reduced batch: requesting 700 > 600 MUST trigger exceeds_committed_batch!
    over_single = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="700", eta=date(2027, 1, 8), ref="over-single-600")
    )
    assert over_single.gate_level == GateLevel.YELLOW
    assert "exceeds_committed_batch:PO100#1" in over_single.ai_review["gate_reasons"]
    engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=over_single.doc_no,
        decision=DecisionKind.REJECT,
        actor="buyer_wxl",
        reason="超首批承诺驳回",
        idempotency_key="rej-over-single-600",
    )

    # Consume all 600 -> cap drops to ZERO -> extra 200 MUST still trigger exceeds_committed_batch!
    ok_600 = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="600", eta=date(2027, 1, 8), ref="consume-600")
    )
    assert ok_600.gate_level == GateLevel.GREEN
    over_zero = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI, _h5_delivery_req(qty="200", eta=date(2027, 1, 8), ref="over-zero-cap")
    )
    assert over_zero.gate_level == GateLevel.YELLOW
    assert "exceeds_committed_batch:PO100#1" in over_zero.ai_review["gate_reasons"]

    # P1-1 & P0-3: now push line 2 separately (does NOT wipe line 1 baseline!) & split 1800 into 1000+800
    pp2 = engine.push_po(
        RoleLock.COLLAB_BUYER,
        db="newnuvo",
        partner_id="sup_a",
        po_no="PO100",
        actor="buyer_wxl",
        idempotency_key="push-l2-only",
        po_line_nos=[2],
        require_ack=True,
    )
    engine.ack_po(
        RoleLock.COLLAB_INTAKE_AI,
        doc_no=pp2.doc_no,
        partner_id="sup_a",
        actor="sup_user",
        idempotency_key="ack-l2-split",
        promised_batches=[
            {"po_line_no": 2, "promised_date": "2027-01-08", "promised_qty": "1000"},
            {"po_line_no": 2, "promised_date": "2027-01-20", "promised_qty": "800"},
        ],
        source_channel="portal_authenticated",
    )
    engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=pp2.doc_no,
        decision=DecisionKind.APPROVE,
        actor="buyer_wxl",
        reason="同意分批",
        idempotency_key="app-l2-split",
    )
    # Also fire a legacy require_ack=False push_po -> must NOT erase line 1 or line 2 baselines!
    engine.push_po(
        RoleLock.COLLAB_BUYER,
        db="newnuvo",
        partner_id="sup_a",
        po_no="PO100",
        actor="buyer_wxl",
        idempotency_key="push-legacy-no-ack",
        require_ack=False,
    )

    # First delivery of 1000 on line 2 MUST pass GREEN (pre-push received_qty=200 not double-counted)!
    l2_b1 = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="portal_authenticated",
            source_ref="l2-batch1-1000",
            actor="sup_user",
            eta_date=date(2027, 1, 8),
            lines=(
                DraftLineInput(
                    ref_db="newnuvo",
                    ref_doc_no="PO100",
                    ref_line_no=2,
                    item_no="R0603-10K",
                    req_qty=Decimal("1000"),
                ),
            ),
        ),
    )
    assert l2_b1.gate_level == GateLevel.GREEN

    # P1-2 regression: delayed batch-2 delivery on 2027-01-20 (> original po.due_date 01-08 + 3d)
    # MUST pass GREEN because buyer already approved 2027-01-20!
    l2_b2 = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="portal_authenticated",
            source_ref="l2-batch2-delayed",
            actor="sup_user",
            eta_date=date(2027, 1, 20),
            lines=(
                DraftLineInput(
                    ref_db="newnuvo",
                    ref_doc_no="PO100",
                    ref_line_no=2,
                    item_no="R0603-10K",
                    req_qty=Decimal("800"),
                ),
            ),
        ),
    )
    assert l2_b2.gate_level == GateLevel.GREEN


def test_p1_validation_hardening_and_h5_note_not_stripped(tmp_path: Path) -> None:
    """P1-3, P1-4, P1-5: invalid po_line_nos, malformed promised_batches, and H5 note starting with '--'."""
    engine, _store, _erp, _clock, _notifier = _setup_phase1_engine(tmp_path, policy=GatePolicy())

    with pytest.raises(ValidationError):
        engine.push_po(
            RoleLock.COLLAB_BUYER,
            db="newnuvo",
            partner_id="sup_a",
            po_no="PO100",
            actor="buyer_wxl",
            idempotency_key="dup-lines",
            po_line_nos=[1, 1],
            require_ack=True,
        )
    with pytest.raises(ValidationError):
        engine.push_po(
            RoleLock.COLLAB_BUYER,
            db="newnuvo",
            partner_id="sup_a",
            po_no="PO100",
            actor="buyer_wxl",
            idempotency_key="bad-line-zero",
            po_line_nos=[0],
            require_ack=True,
        )

    pp = engine.push_po(
        RoleLock.COLLAB_BUYER,
        db="newnuvo",
        partner_id="sup_a",
        po_no="PO100",
        actor="buyer_wxl",
        idempotency_key="push-valid-1",
        po_line_nos=[1],
        require_ack=True,
    )
    bad_batches: Any = ["bad"]
    with pytest.raises(ValidationError):
        engine.ack_po(
            RoleLock.COLLAB_INTAKE_AI,
            doc_no=pp.doc_no,
            partner_id="sup_a",
            actor="sup_user",
            idempotency_key="ack-bad-item",
            promised_batches=bad_batches,
        )

    # H5 note starting with "--" MUST NOT be stripped as an email signature -> routes to buyer!
    acked = engine.ack_po(
        RoleLock.COLLAB_INTAKE_AI,
        doc_no=pp.doc_no,
        partner_id="sup_a",
        actor="sup_user",
        idempotency_key="ack-h5-dash-note",
        note="--\n周六仓库无人收货请改周一",
        source_channel="portal_authenticated",
    )
    assert acked.status == DocStatus.PENDING_APPROVAL
    assert acked.extra["ack_state"] == "awaiting_buyer"
    assert "ack_has_supplier_note" in acked.extra["ack_diff_reasons"]


def test_demo_server_policy_preserve_and_non_1_po_import_push(tmp_path: Path) -> None:
    """P0-4, P1-5, P2-3: /api/policy preserves eta windows, imported line-10 lowercase erp_code pushes, PP pdf blocked."""
    import json
    import threading
    from urllib import error, request

    from services.srm.demo.server import create_server

    srv, session = create_server(host="127.0.0.1", port=0, db_path=tmp_path / "demo_p04.sqlite3")
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        def _req(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
            data = None if payload is None else json.dumps(payload).encode("utf-8")
            req = request.Request(base + path, data=data, method=method)
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        # P0-4: update_policy preserves eta_window_days_before/after (3, 14) and rejects unknown partner
        st, _ = _req("POST", "/api/policy", {"green_tolerance_pct": "1.0"})
        assert st == 200
        assert session.policy.eta_window_days_before == 3
        assert session.policy.eta_window_days_after == 14
        st_bad_bool, _ = _req("POST", "/api/policy", {"auto_approve_green": "maybe"})
        assert st_bad_bool == 400
        st_bad_pid, _ = _req("POST", "/api/policy", {"direct_approve_partner_ids": ["nonexistent"]})
        assert st_bad_pid == 400

        # P1-5: import PO with line_no=10 and lowercase erp_code 'v-0108' -> push & ack work cleanly!
        tsv = (
            "采购订单号\t行号\t供应商编码\t供应商名称\t物料编码\t物料名称\t规格型号\t单位\t订单数量\t已收数量\t单价\t交期\t采购员\n"
            "PO-LINE10\t10\tv-0108\t华立电子\tC0402-10UF\t电容\t0402\tPCS\t500\t0\t0.12\t2027-01-10\t王小丽\n"
        )
        st_imp, imp = _req("POST", "/api/import/po", {"raw_text": tsv})
        assert st_imp == 200 and imp["imported_pos"] == 1
        st_push, pushed = _req("POST", "/api/po-push", {"db": "newnuvo", "po_no": "PO-LINE10"})
        assert st_push == 200
        pp_no = pushed["doc"]["doc_no"]
        assert pushed["doc"]["lines"][0]["ref_line_no"] == 10

        # P1-3 HTTP: malformed promised_batches returns 400 (never 500)
        st_bad_ack, _ = _req("POST", "/api/po-ack", {"doc_no": pp_no, "promised_batches": ["bad"]})
        assert st_bad_ack == 400

        # P2-3: PDF on PP doc returns 400
        st_pp_pdf, _ = _req("GET", f"/api/docs/{pp_no}/pdf")
        assert st_pp_pdf == 400
    finally:
        srv.shutdown()
        srv.server_close()
