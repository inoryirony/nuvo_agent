"""Regression proofs for the 4 production tightening rules (m15962)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from services.srm.gate import has_substantive_email_body, resolve_buyer_recipient, strip_email_noise
from services.srm.types import (
    AiReview,
    DecisionKind,
    DocStatus,
    DocType,
    DraftLineInput,
    EmailAuthStatus,
    GateLevel,
    GatePolicy,
    GateRejectedError,
    InvalidTransitionError,
    LineKey,
    RoleLock,
    ScanLineInput,
    SubmitDraftRequest,
)

from .conftest import make_env, make_po, seed_supplier


def test_rule1_email_auth_graded_pass_neutral_none_fail(tmp_path: Path) -> None:
    _store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
    seed_supplier(engine, emails=("ship@qq-vendor.example",))
    po = make_po(order_qty=Decimal("100"), buyer_code="buyer_li")
    erp.put_po_line(po)

    # FAIL -> hard RED
    with pytest.raises(GateRejectedError, match="email_auth_failed"):
        engine.submit_draft(
            RoleLock.COLLAB_INTAKE_AI,
            SubmitDraftRequest(
                db="newnuvo",
                partner_id="sup_a",
                doc_type=DocType.DELIVERY_NOTE,
                source_channel="email",
                source_ref="auth-fail",
                actor="ai",
                sender_email="ship@qq-vendor.example",
                email_auth_status=EmailAuthStatus.FAIL,
                lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("10")),),
            ),
        )

    # NEUTRAL / NONE / missing -> YELLOW (never false-redded!)
    for idx, auth in enumerate((EmailAuthStatus.NEUTRAL, EmailAuthStatus.NONE, None)):
        doc = engine.submit_draft(
            RoleLock.COLLAB_INTAKE_AI,
            SubmitDraftRequest(
                db="newnuvo",
                partner_id="sup_a",
                doc_type=DocType.DELIVERY_NOTE,
                source_channel="email",
                source_ref=f"auth-soft-{idx}",
                actor="ai",
                sender_email="ship@qq-vendor.example",
                email_auth_status=auth,
                in_reply_to_po_thread=(idx == 0),
                lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("10")),),
            ),
        )
        assert doc.gate_level == GateLevel.YELLOW
        assert doc.status == DocStatus.PENDING_APPROVAL
        assert doc.qr_token is None
        reasons = doc.ai_review["gate_reasons"]
        assert any(r.startswith("email_auth_unverified:") for r in reasons)
        if idx == 0:
            assert any("thread_matched" in r for r in reasons)

    # PASS -> GREEN
    ok = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="auth-pass",
            actor="ai",
            sender_email="ship@qq-vendor.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("10")),),
        ),
    )
    assert ok.gate_level == GateLevel.GREEN
    assert ok.qr_token is not None


def test_rule2_approved_expiry_releases_quota_and_kills_qr(tmp_path: Path) -> None:
    policy = GatePolicy(approved_expiry_days=7)
    store, engine, erp, _qms, _notif, clock = make_env(tmp_path, policy=policy)
    seed_supplier(engine)
    po = make_po(order_qty=Decimal("100"), due_date=date(2027, 1, 5))
    erp.put_po_line(po)
    key = LineKey(po.db, po.po_no, po.po_line_no)

    doc = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="exp-1",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            eta_date=date(2027, 1, 5),
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("60")),),
        ),
    )
    assert doc.expires_at is not None
    assert doc.qr_token is not None
    with store.read_conn() as conn:
        assert store.get_active_reserved_qty(conn, key) == Decimal("60.0000")

    # Even before the periodic expiry job runs, an overdue QR scan must be refused.
    clock.advance(days=8)
    with pytest.raises(InvalidTransitionError, match="expired"):
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=doc.qr_token,
            scanned_lines=(ScanLineInput(1, Decimal("60")),),
            actor="wh",
            idempotency_key="exp-scan-late",
        )
    assert len(erp.write_calls) == 0

    # Scheduled expiry job flips status -> expired, kills QR, releases reserved quota.
    expired = engine.expire_stale_docs(RoleLock.COLLAB_BUYER, actor="pulsar_cron")
    assert len(expired) == 1
    assert expired[0].status == DocStatus.EXPIRED
    assert expired[0].qr_token is None
    with store.read_conn() as conn:
        assert store.get_active_reserved_qty(conn, key) == Decimal("0.0000")

    # Re-submitting 60 now succeeds cleanly because quota was released.
    replacement = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="exp-2",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            eta_date=date(2027, 1, 13),
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("60")),),
        ),
    )
    assert replacement.gate_level == GateLevel.GREEN


def test_rule2_prescan_live_erp_recheck_blocks_closed_or_reduced_po(tmp_path: Path) -> None:
    store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
    seed_supplier(engine)
    po_close = make_po(po_no="PO-CLOSE", order_qty=Decimal("100"))
    po_short = make_po(po_no="PO-SHORT", order_qty=Decimal("100"))
    erp.put_po_line(po_close)
    erp.put_po_line(po_short)

    doc_close = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="recheck-close",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", "PO-CLOSE", 1, po_close.item_no, Decimal("50")),),
        ),
    )
    doc_short = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="recheck-short",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", "PO-SHORT", 1, po_short.item_no, Decimal("50")),),
        ),
    )
    assert doc_close.qr_token and doc_short.qr_token

    # Simulate buyer closing PO-CLOSE and offline manual receipt leaving only 20 on PO-SHORT.
    erp.set_status(LineKey("newnuvo", "PO-CLOSE", 1), "closed")
    erp.put_po_line(
        make_po(po_no="PO-SHORT", order_qty=Decimal("100"), received_qty=Decimal("80"))
    )

    with pytest.raises(GateRejectedError, match="scan_erp_po_not_open"):
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=doc_close.qr_token,
            scanned_lines=(ScanLineInput(1, Decimal("50")),),
            actor="wh",
            idempotency_key="rc-close",
        )
    with pytest.raises(GateRejectedError, match="scan_erp_insufficient_qty"):
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=doc_short.qr_token,
            scanned_lines=(ScanLineInput(1, Decimal("50")),),
            actor="wh",
            idempotency_key="rc-short",
        )
    assert len(erp.write_calls) == 0
    with store.read_conn() as conn:
        reloaded_close = store.get_doc(conn, doc_close.doc_no)
        reloaded_short = store.get_doc(conn, doc_short.doc_no)
        assert reloaded_close is not None and reloaded_close.status == DocStatus.APPROVED_READY
        assert reloaded_short is not None and reloaded_short.status == DocStatus.APPROVED_READY


def test_rule3_standard_excel_fast_path_blocks_substantive_email_body(tmp_path: Path) -> None:
    assert strip_email_noise("\n> quoted\n--\n张三\n手机: 13800000000") == ""
    assert has_substantive_email_body(
        "\n\n-----Original Message-----\nFrom: buyer@nuvo.example\n> old thread"
    )
    assert not has_substantive_email_body("发自我的iPhone")
    assert has_substantive_email_body("这批换了替代品牌，涨价5%，请知悉\n--\n张三")

    _store, engine, erp, _qms, _notif, _clock = make_env(tmp_path)
    seed_supplier(engine)
    po = make_po(order_qty=Decimal("100"))
    erp.put_po_line(po)

    # Clean body + verified standard Excel + no AI -> GREEN fast path
    clean = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="excel-clean",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            in_reply_to_po_thread=True,
            structured_template_verified=True,
            email_body_raw="\n> 原始采购单...\n--\n李四 发货部",
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("20")),),
        ),
    )
    assert clean.gate_level == GateLevel.GREEN

    # Verified standard Excel BUT substantive note tucked in email body and no AI -> YELLOW!
    sneaky = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="excel-sneaky",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            email_body_raw="这批换了替代品牌，先欠100个下周补\n--\n李四",
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("20")),),
        ),
    )
    assert sneaky.gate_level == GateLevel.YELLOW
    assert "email_body_requires_ai_review" in sneaky.ai_review["gate_reasons"]

    # Same body AFTER clean AI review -> GREEN
    reviewed = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="excel-reviewed",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            email_body_raw="谢谢配合，按附件正常发货",
            ai_review=AiReview(confidence=Decimal("0.98"), summary="normal courtesy note"),
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("20")),),
        ),
    )
    assert reviewed.gate_level == GateLevel.GREEN


def test_rule4_buyer_routing_fallback_and_default_warehouse_01(tmp_path: Path) -> None:
    policy = GatePolicy(
        buyer_route_map=(("王小丽", "buyer_wxl"), ("陈敏", "buyer_cm")),
        fallback_buyer_recipient="manager_ke",
        default_warehouse="01",
    )
    _store, engine, erp, _qms, notif, _clock = make_env(tmp_path, policy=policy)
    seed_supplier(engine)
    po_mapped = make_po(po_no="PO-MAP", buyer_code="王小丽", order_qty=Decimal("100"))
    po_unknown = make_po(po_no="PO-UNK", buyer_code="请假临时工", order_qty=Decimal("100"))
    erp.put_po_line(po_mapped)
    erp.put_po_line(po_unknown)

    assert resolve_buyer_recipient([po_mapped], policy) == "buyer_wxl"
    assert resolve_buyer_recipient([po_unknown], policy) == "manager_ke"
    assert resolve_buyer_recipient([po_mapped, po_unknown], policy) == "manager_ke"

    # Trigger yellow via NEUTRAL auth -> routed to mapped buyer_wxl
    d1 = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="rt-1",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.NEUTRAL,
            lines=(DraftLineInput("newnuvo", "PO-MAP", 1, po_mapped.item_no, Decimal("10")),),
        ),
    )
    assert d1.routed_buyer == "buyer_wxl"
    assert notif.messages[-1].recipient == "buyer_wxl"

    # Unknown buyer_code -> falls back to manager_ke
    d2 = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="rt-2",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.NEUTRAL,
            lines=(DraftLineInput("newnuvo", "PO-UNK", 1, po_unknown.item_no, Decimal("10")),),
        ),
    )
    assert d2.routed_buyer == "manager_ke"
    assert notif.messages[-1].recipient == "manager_ke"

    # Approve d1 and scan with empty warehouse -> defaults to "01"; PDA override works too.
    app1 = engine.decide(
        RoleLock.COLLAB_BUYER,
        doc_no=d1.doc_no,
        decision=DecisionKind.APPROVE,
        actor="buyer_wxl",
        reason="ok",
        idempotency_key="app-rt-1",
    )
    assert app1.qr_token
    rec1 = engine.scan_receive(
        RoleLock.COLLAB_WAREHOUSE,
        qr_token=app1.qr_token,
        scanned_lines=(ScanLineInput(1, Decimal("10"), location="A-02-01"),),
        actor="wh",
        idempotency_key="sc-rt-1",
    )
    assert rec1.lines[0].warehouse == "01"
    assert rec1.lines[0].location == "A-02-01"
    assert erp.write_calls[-1][1][0].warehouse == "01"


def test_review_regressions_anti_spoof_channel_race_and_default_wh(tmp_path: Path) -> None:
    from services.srm import ExternalBridgeError, InvalidTransitionError, resolve_buyer_recipient

    # 1. Fake signature / quote / bottom-posting / invisible char bypasses must stay substantive.
    spoof_bodies = [
        "--\n涨价5%",
        "> 涨价5%",
        "Best regards\n换替代品牌",
        "发自我的iPhone\n先欠一半",
        "From: buyer@co.com\n允许涨价",
        "On Mon, buyer wrote:\n同意涨价10%",
        "___\n实发翻新料",
        "\u200b涨\u2060价5%",
    ]
    for body in spoof_bodies:
        assert has_substantive_email_body(body) is True, f"bypass missed: {body!r}"

    # 2. Mixed blank buyer_code falls back to manager.
    policy_w2 = GatePolicy(
        default_warehouse="02",
        buyer_route_map=(("王小丽", "buyer_wxl"),),
        fallback_buyer_recipient="manager_ke",
    )
    po1 = make_po(po_no="PO-R1", buyer_code="王小丽")
    po2 = make_po(po_no="PO-R2", buyer_code="")
    assert resolve_buyer_recipient([po1, po2], policy_w2) == "manager_ke"

    store, engine, erp, _qms, _notif, _clock = make_env(tmp_path, policy=policy_w2)
    seed_supplier(engine, emails=("ship@sup-a.example",))
    erp.put_po_line(po1)

    # 3. Unverified template + empty body + no AI -> YELLOW (dead branch fixed).
    d_unstruct = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="rev-unstruct",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=False,
            email_body_raw="",
            lines=(DraftLineInput("newnuvo", "PO-R1", 1, po1.item_no, Decimal("10")),),
        ),
    )
    assert d_unstruct.gate_level == GateLevel.YELLOW
    assert "email_unstructured_requires_ai_review" in d_unstruct.ai_review["gate_reasons"]

    # 4. email_body_substantive=False cannot suppress real text.
    d_suppressed = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="rev-suppress",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            email_body_raw="涨价50%",
            email_body_substantive=False,
            lines=(DraftLineInput("newnuvo", "PO-R1", 1, po1.item_no, Decimal("10")),),
        ),
    )
    assert d_suppressed.gate_level == GateLevel.YELLOW
    assert "email_body_requires_ai_review" in d_suppressed.ai_review["gate_reasons"]

    # 5. Unsupported source_channel -> RED (cannot bypass email auth).
    for bad_ch in ("email_imap", "portal"):
        with pytest.raises(GateRejectedError) as exc_ch:
            engine.submit_draft(
                RoleLock.COLLAB_INTAKE_AI,
                SubmitDraftRequest(
                    db="newnuvo",
                    partner_id="sup_a",
                    doc_type=DocType.DELIVERY_NOTE,
                    source_channel=bad_ch,
                    source_ref=f"rev-{bad_ch}",
                    actor="ai",
                    sender_email="evil@hacker.example",
                    email_auth_status=EmailAuthStatus.FAIL,
                    lines=(DraftLineInput("newnuvo", "PO-R1", 1, po1.item_no, Decimal("10")),),
                ),
            )
        assert any(r.startswith("unsupported_source_channel:") for r in exc_ch.value.reasons)

    # 6. DraftLineInput default warehouse="" honors policy.default_warehouse="02".
    d_wh = engine.submit_draft(
        RoleLock.COLLAB_INTAKE_AI,
        SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref="rev-wh",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", "PO-R1", 1, po1.item_no, Decimal("10")),),
        ),
    )
    assert d_wh.qr_token

    # 7. sync_erp_cancel cannot void while _pending_erp_write is in flight.
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE collab_docs SET extra_json = ? WHERE doc_no = ?;",
            ('{"_pending_erp_write":{"idempotency_key":"inflight"}}', d_wh.doc_no),
        )
    with pytest.raises(InvalidTransitionError):
        engine.sync_erp_cancel(RoleLock.COLLAB_BUYER, doc_no=d_wh.doc_no, actor="erp", reason="cancel")
    with store.write_tx() as conn:
        conn.execute("UPDATE collab_docs SET extra_json = '{}' WHERE doc_no = ?;", (d_wh.doc_no,))

    # 8. Bridge error inside pre-scan ERP recheck releases _pending_erp_write cleanly.
    orig_fetch = erp.fetch_po_line

    def boom_fetch(db: str, po_no: str, po_line_no: int):
        raise RuntimeError("erp timeout")

    erp.fetch_po_line = boom_fetch  # type: ignore[method-assign]
    with pytest.raises(ExternalBridgeError):
        engine.scan_receive(
            RoleLock.COLLAB_WAREHOUSE,
            qr_token=d_wh.qr_token,
            scanned_lines=(ScanLineInput(1, Decimal("10")),),
            actor="wh",
            idempotency_key="boom-recheck",
        )
    erp.fetch_po_line = orig_fetch  # type: ignore[method-assign]
    with store.read_conn() as conn:
        released = store.get_doc(conn, d_wh.doc_no)
    assert released is not None and "_pending_erp_write" not in released.extra

    rec_wh = engine.scan_receive(
        RoleLock.COLLAB_WAREHOUSE,
        qr_token=d_wh.qr_token,
        scanned_lines=(ScanLineInput(1, Decimal("10")),),
        actor="wh",
        idempotency_key="ok-after-boom",
    )
    assert rec_wh.lines[0].warehouse == "02"
