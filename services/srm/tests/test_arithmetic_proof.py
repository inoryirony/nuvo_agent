"""Theorem 2: Fixed-point Decimal arithmetic & split-line aggregation proof."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from services.srm.gate import evaluate_gate
from services.srm.types import (
    DocType,
    DraftLineInput,
    EmailAuthStatus,
    GateLevel,
    GatePolicy,
    LineKey,
    PartnerRecord,
    PartnerStatus,
    PartnerType,
    QmsSupplierHistory,
    SubmitDraftRequest,
    ValidationError,
    format_decimal,
    parse_decimal,
)

from .conftest import make_po


def test_theorem2_exact_decimal_no_binary_float_drift() -> None:
    acc = parse_decimal("0.1") + parse_decimal("0.2")
    assert acc == parse_decimal("0.3")
    assert format_decimal(acc) == "0.3000"

    total = Decimal("0.0000")
    for _ in range(1000):
        total += parse_decimal("0.0001")
    assert total == parse_decimal("0.1000")
    assert format_decimal(parse_decimal("-0.0000", allow_zero=True)) == "0.0000"


@pytest.mark.parametrize(
    "bad_value",
    [
        True,
        False,
        0.1,
        1.5,
        float("nan"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        "not-a-number",
        "",
        "   ",
        "1.23456",
        Decimal("0.00001"),
        Decimal("1.00000"),
        "1_000",
        "1_2.3_4",
        "1E5",
        "1e-4",
        "1e50",
        Decimal("10000000000000000000000000"),
        Decimal("100000000000000000000000.00001"),
        "-1",
        "0",
        None,
        [],
    ],
)
def test_theorem2_invalid_numeric_inputs_rejected(bad_value: Any) -> None:
    with pytest.raises(ValidationError):
        parse_decimal(bad_value, field_name="qty")


def test_theorem2_custom_max_scale_and_policy_bounds() -> None:
    assert str(parse_decimal("1.23456", max_scale=6)) == "1.234560"
    with pytest.raises(ValidationError):
        GatePolicy(eta_window_days_before=-1)
    with pytest.raises(ValidationError):
        GatePolicy(eta_window_days_after=-1)
    with pytest.raises(ValidationError):
        GatePolicy(max_recent_qms_rejects=-1)


def test_theorem2_split_lines_cannot_bypass_remaining_quota() -> None:
    partner = PartnerRecord(
        id="sup_a",
        partner_type=PartnerType.SUPPLIER,
        db="newnuvo",
        erp_code="SUP001",
        name="Sup A",
        allowed_emails=("ship@sup-a.example",),
        notify_channels=("email",),
        status=PartnerStatus.ACTIVE,
        created_at="2027-01-05T00:00:00+00:00",
    )
    po = make_po(order_qty=Decimal("100"), received_qty=Decimal("0"))
    key = LineKey(po.db, po.po_no, po.po_line_no)
    policy = GatePolicy(green_tolerance_pct=Decimal("0"), yellow_max_over_pct=Decimal("5"))

    # Three split lines: 40 + 40 + 20.0001 = 100.0001 > 100.0000 -> MUST be YELLOW
    req_over = SubmitDraftRequest(
        db="newnuvo",
        partner_id="sup_a",
        doc_type=DocType.DELIVERY_NOTE,
        source_channel="email",
        source_ref="split-over",
        actor="ai",
        sender_email="ship@sup-a.example",
        email_auth_status=EmailAuthStatus.PASS,
        structured_template_verified=True,
        eta_date=date(2027, 1, 10),
        lines=(
            DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("40")),
            DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("40")),
            DraftLineInput("newnuvo", po.po_no, 1, po.item_no, Decimal("20.0001")),
        ),
    )
    dec_over = evaluate_gate(
        partner=partner,
        req=req_over,
        po_snapshots={key: po},
        reserved_by_key={},
        qms_history=QmsSupplierHistory(),
        policy=policy,
    )
    assert dec_over.level == GateLevel.YELLOW
    assert any("over_remaining_qty" in r for r in dec_over.reasons)

    # Exact tolerance boundary: 100 * 1.02 = 102.0000 -> GREEN; 102.0001 -> YELLOW; 105.0001 -> RED
    tol_policy = GatePolicy(green_tolerance_pct=Decimal("2"), yellow_max_over_pct=Decimal("5"))
    for qty, expected in [
        (Decimal("102.0000"), GateLevel.GREEN),
        (Decimal("102.0001"), GateLevel.YELLOW),
        (Decimal("105.0000"), GateLevel.YELLOW),
        (Decimal("105.0001"), GateLevel.RED),
    ]:
        req = SubmitDraftRequest(
            db="newnuvo",
            partner_id="sup_a",
            doc_type=DocType.DELIVERY_NOTE,
            source_channel="email",
            source_ref=f"tol-{qty}",
            actor="ai",
            sender_email="ship@sup-a.example",
            email_auth_status=EmailAuthStatus.PASS,
            structured_template_verified=True,
            lines=(DraftLineInput("newnuvo", po.po_no, 1, po.item_no, qty),),
        )
        res = evaluate_gate(
            partner=partner,
            req=req,
            po_snapshots={key: po},
            reserved_by_key={},
            qms_history=QmsSupplierHistory(),
            policy=tol_policy,
        )
        assert res.level == expected, f"qty={qty} expected={expected} got={res}"
