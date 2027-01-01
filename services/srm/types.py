"""Strict domain types, invariants, fixed-point math, and protocol boundaries for SRM core."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Protocol

QTY_QUANT = Decimal("0.0001")
ZERO = Decimal("0.0000")
ONE = Decimal("1.0000")
PERCENT_BASE = Decimal("100")
DECIMAL_MAX_SCALE = 4
MAX_ABS_DECIMAL = Decimal("999999999999.9999")
_FIXED_DECIMAL_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_EMAIL_RE = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


class SrmError(Exception):
    """Base error for all SRM core failures."""

    code: str = "SRM_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ValidationError(SrmError):
    code = "VALIDATION_ERROR"


class AccessDeniedError(SrmError):
    code = "ACCESS_DENIED"


class PartnerMismatchError(SrmError):
    code = "PARTNER_MISMATCH"


class InvalidTransitionError(SrmError):
    code = "INVALID_TRANSITION"


class IdempotencyConflictError(SrmError):
    code = "IDEMPOTENCY_CONFLICT"


class AlreadyReceivedError(SrmError):
    code = "ALREADY_RECEIVED"


class NotFoundError(SrmError):
    code = "NOT_FOUND"


class GateRejectedError(SrmError):
    code = "GATE_REJECTED"

    def __init__(self, message: str, *, reasons: tuple[str, ...]) -> None:
        super().__init__(message, code="GATE_REJECTED")
        self.reasons = reasons


class ExternalBridgeError(SrmError):
    code = "EXTERNAL_BRIDGE_ERROR"


class PartnerType(StrEnum):
    SUPPLIER = "supplier"
    CUSTOMER = "customer"
    OUTSOURCE = "outsource"


class PartnerStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


class DocType(StrEnum):
    DELIVERY_NOTE = "delivery_note"
    PO_PUSH = "po_push"
    RMA = "rma"


class DocStatus(StrEnum):
    PENDING_APPROVAL = "pending_approval"
    APPROVED_READY = "approved_ready"
    ARRIVED_PENDING_IQC = "arrived_pending_iqc"
    IN_IQC = "in_iqc"
    STOCKED = "stocked"
    REJECTED = "rejected"
    VOIDED = "voided"
    EXPIRED = "expired"


class EmailAuthStatus(StrEnum):
    PASS = "pass"
    NEUTRAL = "neutral"
    NONE = "none"
    FAIL = "fail"


class GateLevel(StrEnum):
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"


class RoleLock(StrEnum):
    COLLAB_INTAKE_AI = "collab_intake_ai"
    COLLAB_BUYER = "collab_buyer"
    COLLAB_WAREHOUSE = "collab_warehouse"


class Action(StrEnum):
    QUERY_STATUS = "query_status"
    SUBMIT_DRAFT = "submit_draft"
    PUSH_PO = "push_po"
    DECIDE = "decide"
    SCAN_RECEIVE = "scan_receive"
    MANAGE_PARTNER = "manage_partner"
    SYNC_STATUS = "sync_status"


class MatchSource(StrEnum):
    EXACT_PO_ITEM = "exact_po_item"
    MPN_HISTORY = "mpn_history"
    AI_INFERRED = "ai_inferred"


class DecisionKind(StrEnum):
    APPROVE = "approve"
    MODIFY_APPROVE = "modify_approve"
    REJECT = "reject"


INITIAL_STATES: frozenset[DocStatus] = frozenset(
    {DocStatus.PENDING_APPROVAL, DocStatus.APPROVED_READY}
)

ACTIVE_RESERVATION_STATES: frozenset[DocStatus] = frozenset(
    {DocStatus.PENDING_APPROVAL, DocStatus.APPROVED_READY}
)

RECEIVED_STATES: frozenset[DocStatus] = frozenset(
    {DocStatus.ARRIVED_PENDING_IQC, DocStatus.IN_IQC, DocStatus.STOCKED}
)

TERMINAL_STATES: frozenset[DocStatus] = frozenset(
    {DocStatus.STOCKED, DocStatus.REJECTED, DocStatus.VOIDED, DocStatus.EXPIRED}
)

ALLOWED_TRANSITIONS: dict[DocStatus, frozenset[DocStatus]] = {
    DocStatus.PENDING_APPROVAL: frozenset(
        {DocStatus.APPROVED_READY, DocStatus.REJECTED, DocStatus.VOIDED}
    ),
    DocStatus.APPROVED_READY: frozenset(
        {DocStatus.ARRIVED_PENDING_IQC, DocStatus.VOIDED, DocStatus.EXPIRED}
    ),
    DocStatus.ARRIVED_PENDING_IQC: frozenset({DocStatus.IN_IQC}),
    DocStatus.IN_IQC: frozenset({DocStatus.STOCKED}),
    DocStatus.STOCKED: frozenset(),
    DocStatus.REJECTED: frozenset(),
    DocStatus.VOIDED: frozenset(),
    DocStatus.EXPIRED: frozenset(),
}

# Physical separation of duties:
# - collab_intake_ai (untrusted email AI worker) can ONLY query status and submit drafts.
# - collab_buyer manages partners, pushes POs, decides exceptions, and syncs status.
# - collab_warehouse only scans/receives approved notes and queries status.
ROLE_ACTION_MATRIX: dict[RoleLock, frozenset[Action]] = {
    RoleLock.COLLAB_INTAKE_AI: frozenset({Action.QUERY_STATUS, Action.SUBMIT_DRAFT}),
    RoleLock.COLLAB_BUYER: frozenset(
        {
            Action.QUERY_STATUS,
            Action.PUSH_PO,
            Action.DECIDE,
            Action.MANAGE_PARTNER,
            Action.SYNC_STATUS,
        }
    ),
    RoleLock.COLLAB_WAREHOUSE: frozenset({Action.QUERY_STATUS, Action.SCAN_RECEIVE}),
}


def _coerce_raw_decimal(value: Decimal | int | str, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValidationError(f"{field_name} must not be a boolean")
    if isinstance(value, float):
        raise ValidationError(f"{field_name} must not be a float; pass Decimal, int, or str")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw or not _FIXED_DECIMAL_RE.fullmatch(raw):
            raise ValidationError(f"{field_name} must be a plain fixed-point decimal: {value!r}")
        try:
            return Decimal(raw)
        except InvalidOperation as exc:
            raise ValidationError(f"{field_name} is not a valid decimal: {value!r}") from exc
    raise ValidationError(f"{field_name} has unsupported type: {type(value).__name__}")


def _validate_decimal_scale(dec: Decimal, field_name: str, max_scale: int, raw_value: Any) -> None:
    if not dec.is_finite():
        raise ValidationError(f"{field_name} must be finite")
    if abs(dec) > MAX_ABS_DECIMAL:
        raise ValidationError(f"{field_name} exceeds maximum magnitude {MAX_ABS_DECIMAL}: {raw_value!r}")
    exponent = dec.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -max_scale:
        raise ValidationError(
            f"{field_name} exceeds maximum scale of {max_scale} decimal places: {raw_value!r}"
        )


def parse_decimal(
    value: Decimal | int | str,
    *,
    field_name: str = "value",
    allow_zero: bool = False,
    allow_negative: bool = False,
    max_scale: int = DECIMAL_MAX_SCALE,
) -> Decimal:
    """Parse an exact fixed-point Decimal, rejecting bool/float/NaN/Inf/exp/underscores/rounding."""
    if isinstance(max_scale, bool) or max_scale < 0 or max_scale > 8:
        raise ValidationError(f"max_scale must be an integer in [0, 8], got {max_scale!r}")
    dec = _coerce_raw_decimal(value, field_name)
    _validate_decimal_scale(dec, field_name, max_scale, value)

    quant = Decimal(10) ** -max_scale
    try:
        quantized = dec.quantize(quant)
    except InvalidOperation as exc:
        raise ValidationError(f"{field_name} cannot be represented at scale {max_scale}: {value!r}") from exc
    if quantized == 0:
        quantized = Decimal(0).quantize(quant)

    if not allow_negative and quantized < 0:
        raise ValidationError(f"{field_name} must not be negative: {quantized}")
    if not allow_zero and quantized == 0:
        raise ValidationError(f"{field_name} must not be zero")
    return quantized


def format_decimal(value: Decimal) -> str:
    """Format a validated Decimal as a canonical 4-decimal-place string."""
    quantized = parse_decimal(value, allow_zero=True, allow_negative=True)
    return format(quantized, "f")


def require_non_empty(value: str, *, field_name: str) -> str:
    """Strip and require a non-empty string."""
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string")
    stripped = value.strip()
    if not stripped:
        raise ValidationError(f"{field_name} must not be empty")
    return stripped


def normalize_email(email: str) -> str:
    """Normalize and strictly validate an email address (rejecting whitespace/newlines/header injection)."""
    cleaned = require_non_empty(email, field_name="email").lower()
    if not _EMAIL_RE.fullmatch(cleaned):
        raise ValidationError(f"invalid email address: {email!r}")
    return cleaned


@dataclass(frozen=True)
class PoLineSnapshot:
    """Real-time ERP purchase order line snapshot."""

    db: str
    po_no: str
    po_line_no: int
    supplier_erp_code: str
    item_no: str
    item_name: str
    spec: str
    unit: str
    order_qty: Decimal
    received_qty: Decimal
    unit_price: Decimal
    due_date: date
    status: str  # "open", "closed", "cancelled"
    buyer_code: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "order_qty", parse_decimal(self.order_qty, field_name="order_qty"))
        object.__setattr__(
            self,
            "received_qty",
            parse_decimal(self.received_qty, field_name="received_qty", allow_zero=True),
        )
        object.__setattr__(
            self,
            "unit_price",
            parse_decimal(self.unit_price, field_name="unit_price", allow_zero=True),
        )


@dataclass(frozen=True)
class QmsSupplierHistory:
    """Recent QMS quality snapshot for a supplier."""

    recent_reject_count: int = 0
    recent_pass_count: int = 0
    window_days: int = 30


@dataclass(frozen=True)
class AiReview:
    """Structured advisory output from the isolated AI glue worker (never authoritative)."""

    confidence: Decimal = ONE
    recommended_gate: GateLevel = GateLevel.GREEN
    risk_flags: tuple[str, ...] = ()
    summary: str = ""
    uncertain_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        conf = parse_decimal(self.confidence, field_name="confidence", allow_zero=True)
        if conf > ONE:
            raise ValidationError(f"confidence must be <= 1, got {conf}")
        object.__setattr__(self, "confidence", conf)


@dataclass(frozen=True)
class GatePolicy:
    """Configurable business thresholds for the green/yellow/red gate."""

    auto_approve_green: bool = True
    green_tolerance_pct: Decimal = ZERO
    yellow_max_over_pct: Decimal = Decimal("5.0000")
    hard_reject_excess: bool = True
    eta_window_days_before: int = 30
    eta_window_days_after: int = 30
    require_eta_date: bool = False
    min_green_confidence: Decimal = Decimal("0.9500")
    max_recent_qms_rejects: int = 0
    max_scan_over_pct: Decimal = ZERO
    allow_zero_scan: bool = False
    require_email_auth_for_green: bool = True
    approved_expiry_days: int = 7
    default_warehouse: str = "01"
    buyer_route_map: tuple[tuple[str, str], ...] = ()
    fallback_buyer_recipient: str = "buyer_fallback"
    recheck_erp_before_scan: bool = True
    direct_approve_partner_ids: tuple[str, ...] = ()
    require_po_ack_for_green: bool = False

    def __post_init__(self) -> None:
        gtol = parse_decimal(
            self.green_tolerance_pct, field_name="green_tolerance_pct", allow_zero=True
        )
        ymax = parse_decimal(
            self.yellow_max_over_pct, field_name="yellow_max_over_pct", allow_zero=True
        )
        min_conf = parse_decimal(
            self.min_green_confidence, field_name="min_green_confidence", allow_zero=True
        )
        scan_over = parse_decimal(
            self.max_scan_over_pct, field_name="max_scan_over_pct", allow_zero=True
        )
        if gtol > ymax:
            raise ValidationError("green_tolerance_pct must be <= yellow_max_over_pct")
        if min_conf > ONE:
            raise ValidationError("min_green_confidence must be <= 1")
        if self.eta_window_days_before < 0 or self.eta_window_days_after < 0:
            raise ValidationError("eta window days must be non-negative")
        if self.max_recent_qms_rejects < 0:
            raise ValidationError("max_recent_qms_rejects must be non-negative")
        if isinstance(self.approved_expiry_days, bool) or self.approved_expiry_days < 1:
            raise ValidationError("approved_expiry_days must be an integer >= 1")
        clean_wh = require_non_empty(self.default_warehouse, field_name="default_warehouse")
        clean_fb = require_non_empty(
            self.fallback_buyer_recipient, field_name="fallback_buyer_recipient"
        )
        norm_map = tuple(
            (
                require_non_empty(k, field_name="buyer_route_map key"),
                require_non_empty(v, field_name="buyer_route_map value"),
            )
            for k, v in self.buyer_route_map
        )
        norm_direct = tuple(
            dict.fromkeys(
                require_non_empty(pid, field_name="direct_approve_partner_ids item")
                for pid in self.direct_approve_partner_ids
            )
        )
        object.__setattr__(self, "green_tolerance_pct", gtol)
        object.__setattr__(self, "yellow_max_over_pct", ymax)
        object.__setattr__(self, "min_green_confidence", min_conf)
        object.__setattr__(self, "max_scan_over_pct", scan_over)
        object.__setattr__(self, "default_warehouse", clean_wh)
        object.__setattr__(self, "fallback_buyer_recipient", clean_fb)
        object.__setattr__(self, "buyer_route_map", norm_map)
        object.__setattr__(self, "direct_approve_partner_ids", norm_direct)
        object.__setattr__(self, "require_po_ack_for_green", bool(self.require_po_ack_for_green))


@dataclass(frozen=True)
class LineKey:
    """Unique ERP PO line key used to aggregate duplicate lines and reserve quantities."""

    ref_db: str
    ref_doc_no: str
    ref_line_no: int


@dataclass(frozen=True)
class DraftLineInput:
    """Inbound delivery note line submitted by email AI worker or H5 adapter."""

    ref_db: str
    ref_doc_no: str
    ref_line_no: int
    item_no: str
    req_qty: Decimal
    match_source: MatchSource = MatchSource.EXACT_PO_ITEM
    claimed_unit_price: Decimal | None = None
    batch_no: str = ""
    warehouse: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.ref_line_no <= 0 or isinstance(self.ref_line_no, bool):
            raise ValidationError("ref_line_no must be a positive integer")
        object.__setattr__(self, "req_qty", parse_decimal(self.req_qty, field_name="req_qty"))
        if self.claimed_unit_price is not None:
            object.__setattr__(
                self,
                "claimed_unit_price",
                parse_decimal(
                    self.claimed_unit_price,
                    field_name="claimed_unit_price",
                    allow_zero=True,
                ),
            )


@dataclass(frozen=True)
class SubmitDraftRequest:
    """Request to validate and submit a delivery note draft."""

    db: str
    partner_id: str
    doc_type: DocType
    source_channel: str
    source_ref: str
    lines: tuple[DraftLineInput, ...]
    actor: str
    sender_email: str | None = None
    eta_date: date | None = None
    ai_review: AiReview | None = None
    email_auth_status: EmailAuthStatus | None = None
    in_reply_to_po_thread: bool = False
    structured_template_verified: bool = False
    email_body_raw: str = ""
    email_body_substantive: bool | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ScanLineInput:
    """Actual quantity scanned by warehouse PDA for one doc_line_no."""

    line_no: int
    actual_qty: Decimal
    diff_reason: str = ""
    warehouse: str = ""
    location: str = ""
    batch_no: str = ""

    def __post_init__(self) -> None:
        if self.line_no <= 0 or isinstance(self.line_no, bool):
            raise ValidationError("line_no must be a positive integer")
        object.__setattr__(
            self,
            "actual_qty",
            parse_decimal(self.actual_qty, field_name="actual_qty", allow_zero=True),
        )


@dataclass(frozen=True)
class InboundWriteResult:
    """ERP receipt + 1001 draft write receipt returned by ErpBridge."""

    receipt_no: str
    stock_draft_no: str


@dataclass(frozen=True)
class NotificationMessage:
    """Outbound channel-agnostic notification payload."""

    channel: str
    recipient: str
    subject: str
    body: str
    doc_no: str
    event_type: str


@dataclass(frozen=True)
class PartnerRecord:
    id: str
    partner_type: PartnerType
    db: str
    erp_code: str
    name: str
    allowed_emails: tuple[str, ...]
    notify_channels: tuple[str, ...]
    status: PartnerStatus
    created_at: str


@dataclass(frozen=True)
class DocLineRecord:
    id: int
    doc_no: str
    line_no: int
    ref_db: str
    ref_doc_no: str
    ref_line_no: int
    item_no: str
    item_name: str
    spec: str
    unit: str
    req_qty: Decimal
    actual_qty: Decimal | None
    diff_qty: Decimal | None
    diff_reason: str
    match_source: MatchSource
    batch_no: str
    warehouse: str
    location: str
    qms_status: str
    extra: dict[str, Any]


@dataclass(frozen=True)
class DocRecord:
    doc_no: str
    doc_type: DocType
    db: str
    partner_id: str
    status: DocStatus
    gate_level: GateLevel
    version: int
    qr_token: str | None
    source_channel: str
    source_ref: str
    payload_hash: str
    ai_review: dict[str, Any]
    erp_ref: dict[str, Any]
    extra: dict[str, Any]
    pdf_path: str
    created_at: str
    updated_at: str
    expires_at: str | None = None
    routed_buyer: str = ""
    lines: tuple[DocLineRecord, ...] = ()


@dataclass(frozen=True)
class EventRecord:
    id: int
    doc_no: str
    event_type: str
    actor: str
    channel: str
    payload: dict[str, Any]
    idempotency_key: str | None
    created_at: str


@dataclass(frozen=True)
class GateDecision:
    level: GateLevel
    reasons: tuple[str, ...]
    resolved_lines: tuple[tuple[DraftLineInput, PoLineSnapshot], ...]


class Clock(Protocol):
    def now_utc(self) -> datetime: ...


class UtcClock:
    """Default wall-clock returning timezone-aware UTC timestamps."""

    def now_utc(self) -> datetime:
        return datetime.now(tz=UTC)


class ErpBridge(Protocol):
    def fetch_po_line(self, db: str, po_no: str, po_line_no: int) -> PoLineSnapshot | None: ...

    def write_inbound(
        self,
        doc: DocRecord,
        scanned_lines: Sequence[ScanLineInput],
        *,
        idempotency_key: str,
    ) -> InboundWriteResult: ...


class QmsBridge(Protocol):
    def get_supplier_history(self, db: str, supplier_erp_code: str) -> QmsSupplierHistory: ...


class Notifier(Protocol):
    def notify(self, msg: NotificationMessage) -> None: ...


__all__ = [
    "ACTIVE_RESERVATION_STATES",
    "ALLOWED_TRANSITIONS",
    "DECIMAL_MAX_SCALE",
    "INITIAL_STATES",
    "ONE",
    "PERCENT_BASE",
    "QTY_QUANT",
    "RECEIVED_STATES",
    "ROLE_ACTION_MATRIX",
    "TERMINAL_STATES",
    "ZERO",
    "AccessDeniedError",
    "Action",
    "AiReview",
    "AlreadyReceivedError",
    "Clock",
    "DecisionKind",
    "DocLineRecord",
    "DocRecord",
    "DocStatus",
    "DocType",
    "DraftLineInput",
    "EmailAuthStatus",
    "ErpBridge",
    "EventRecord",
    "ExternalBridgeError",
    "GateDecision",
    "GateLevel",
    "GatePolicy",
    "GateRejectedError",
    "IdempotencyConflictError",
    "InboundWriteResult",
    "InvalidTransitionError",
    "LineKey",
    "MatchSource",
    "NotFoundError",
    "NotificationMessage",
    "Notifier",
    "PartnerMismatchError",
    "PartnerRecord",
    "PartnerStatus",
    "PartnerType",
    "PoLineSnapshot",
    "QmsBridge",
    "QmsSupplierHistory",
    "RoleLock",
    "ScanLineInput",
    "SrmError",
    "SubmitDraftRequest",
    "UtcClock",
    "ValidationError",
    "format_decimal",
    "normalize_email",
    "parse_decimal",
    "require_non_empty",
]
