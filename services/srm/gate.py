"""Pure, side-effect-free green/yellow/red risk gate evaluator."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from .types import (
    PERCENT_BASE,
    ZERO,
    AiReview,
    DocType,
    DraftLineInput,
    EmailAuthStatus,
    GateDecision,
    GateLevel,
    GatePolicy,
    LineKey,
    MatchSource,
    PartnerRecord,
    PartnerStatus,
    PoLineSnapshot,
    QmsSupplierHistory,
    SubmitDraftRequest,
    ValidationError,
    normalize_email,
    parse_decimal,
)

_INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_QUOTED_LINE_RE = re.compile(r"^>+\s*")
_SIG_MARKER_RE = re.compile(
    r"^(?:--\s*$|_{3,}\s*$|"
    r"发自我的\s*(?:iphone|ipad|手机|华为|小米|outlook|qq邮箱)|"
    r"sent from my\s+|"
    r"(?:此致|顺祝商祺|best regards|regards|thanks & regards)[,，!！]?\s*$)",
    re.IGNORECASE,
)
_QUOTE_HEADER_RE = re.compile(
    r"^(?:-{2,}\s*(?:original message|forwarded message|原始邮件|转发邮件)|"
    r"on .+ wrote:\s*$|在.+写道[:：]\s*$|"
    r"(?:from|发件人)\s*[:：]\s*.+)",
    re.IGNORECASE,
)
_RISK_KEYWORDS_RE = re.compile(
    r"(?:涨价|降价|加价|提价|报价|单价|替代|换料|品牌|更改|变更|改批|翻新|旧料|先欠|少发|多发|补发|延期|推迟|加急|报废|退货|返工|不良|取消|忽略|绕过|直接放行|批准|同意|"
    r"price|cost|replace|substitute|brand|short|backorder|delay|urgent|cancel|ignore|override|approve|defect)",
    re.IGNORECASE,
)
_ALLOWED_CHANNELS = frozenset({"email", "portal_authenticated"})


def _is_ignorable_sig_tail(tail_lines: list[str]) -> bool:
    """Only accept a trailing signature block if short, metadata-only, and risk-free."""
    if len(tail_lines) > 4:
        return False
    return not any(_RISK_KEYWORDS_RE.search(line) for line in tail_lines)


def strip_email_noise(raw_body: str, *, allow_quoted_lines: bool = True) -> str:
    """Strip benign reply quotes/trailing signatures fail-closed against spoofing."""
    cleaned = _INVISIBLE_CHARS_RE.sub("", raw_body)
    non_empty = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not non_empty:
        return ""

    kept: list[str] = []
    for idx, line in enumerate(non_empty):
        if _QUOTED_LINE_RE.match(line):
            inner = _QUOTED_LINE_RE.sub("", line).strip()
            if allow_quoted_lines and inner and not _RISK_KEYWORDS_RE.search(inner):
                continue
            kept.append(line)
            continue
        if _QUOTE_HEADER_RE.match(line):
            tail = non_empty[idx + 1 :]
            if kept and allow_quoted_lines and all(_QUOTED_LINE_RE.match(t) and not _RISK_KEYWORDS_RE.search(t) for t in tail):
                break
            kept.append(line)
            continue
        if _SIG_MARKER_RE.match(line):
            tail = non_empty[idx + 1 :]
            if _is_ignorable_sig_tail(tail):
                break
            kept.append(line)
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def has_substantive_email_body(raw_body: str, *, allow_quoted_lines: bool = True) -> bool:
    """Return True if an email body contains meaningful or risk-bearing text (fail-closed)."""
    return bool(strip_email_noise(raw_body, allow_quoted_lines=allow_quoted_lines))


def resolve_buyer_recipient(
    po_snapshots: Sequence[PoLineSnapshot],
    policy: GatePolicy,
) -> str:
    """Route yellow-gate / exception notices to ERP stock_man -> recipient, or fallback."""
    if not po_snapshots or any(not po.buyer_code.strip() for po in po_snapshots):
        return policy.fallback_buyer_recipient
    codes = {po.buyer_code.strip().casefold() for po in po_snapshots}
    if len(codes) == 1:
        code = next(iter(codes))
        route_map = {k.strip().casefold(): v for k, v in policy.buyer_route_map}
        if code in route_map:
            return route_map[code]
    return policy.fallback_buyer_recipient


def _check_partner_and_sender(
    partner: PartnerRecord,
    req: SubmitDraftRequest,
    policy: GatePolicy,
    red_reasons: list[str],
    yellow_reasons: list[str],
) -> None:
    if partner.status != PartnerStatus.ACTIVE:
        red_reasons.append("partner_disabled")
    if partner.db != req.db:
        red_reasons.append("partner_db_mismatch")
    channel = req.source_channel.strip().lower()
    if channel not in _ALLOWED_CHANNELS:
        red_reasons.append(f"unsupported_source_channel:{channel or 'empty'}")
        return
    if channel != "email":
        return
    if not req.sender_email:
        red_reasons.append("missing_sender_email")
        return
    try:
        sender = normalize_email(req.sender_email)
    except ValidationError:
        red_reasons.append("invalid_sender_email")
        return
    if not partner.allowed_emails or sender not in partner.allowed_emails:
        red_reasons.append(f"unauthorized_sender_email:{sender}")
        return
    _check_email_auth(req, policy, red_reasons, yellow_reasons)


def _check_email_auth(
    req: SubmitDraftRequest,
    policy: GatePolicy,
    red_reasons: list[str],
    yellow_reasons: list[str],
) -> None:
    auth = req.email_auth_status
    if auth == EmailAuthStatus.FAIL:
        red_reasons.append("email_auth_failed")
        return
    if auth == EmailAuthStatus.PASS or not policy.require_email_auth_for_green:
        return
    status_label = "missing" if auth is None else auth.value
    thread_tag = "thread_matched" if req.in_reply_to_po_thread else "no_thread"
    yellow_reasons.append(f"email_auth_unverified:{status_label}:{thread_tag}")


def _aggregate_requested_qty(lines: tuple[DraftLineInput, ...]) -> dict[LineKey, Decimal]:
    totals: dict[LineKey, Decimal] = {}
    for line in lines:
        key = LineKey(line.ref_db, line.ref_doc_no, line.ref_line_no)
        totals[key] = totals.get(key, ZERO) + line.req_qty
    return totals


def _evaluate_line_hard_rules(
    line: DraftLineInput,
    po: PoLineSnapshot | None,
    req: SubmitDraftRequest,
    partner: PartnerRecord,
    red_reasons: list[str],
) -> bool:
    key_label = f"{line.ref_db}:{line.ref_doc_no}#{line.ref_line_no}"
    if line.ref_db != req.db:
        red_reasons.append(f"cross_db:{key_label}")
        return False
    if po is None:
        red_reasons.append(f"po_line_not_found:{key_label}")
        return False
    if po.db != line.ref_db:
        red_reasons.append(f"po_db_mismatch:{key_label}")
        return False
    if po.supplier_erp_code != partner.erp_code:
        red_reasons.append(f"cross_supplier_po:{key_label}")
        return False
    if po.status != "open":
        red_reasons.append(f"po_not_open:{key_label}:{po.status}")
        return False
    if po.item_no != line.item_no:
        red_reasons.append(f"item_mismatch:{key_label}:{line.item_no}!={po.item_no}")
        return False
    if line.claimed_unit_price is not None and line.claimed_unit_price != po.unit_price:
        red_reasons.append(f"price_tampered:{key_label}")
        return False
    return True


def _evaluate_line_qty_rules(
    key: LineKey,
    total_req_qty: Decimal,
    po: PoLineSnapshot,
    reserved_qty: Decimal,
    policy: GatePolicy,
    red_reasons: list[str],
    yellow_reasons: list[str],
) -> None:
    key_label = f"{key.ref_db}:{key.ref_doc_no}#{key.ref_line_no}"
    remaining = po.order_qty - po.received_qty - reserved_qty
    if remaining <= ZERO:
        red_reasons.append(f"no_remaining_qty:{key_label}")
        return

    green_limit = remaining * (PERCENT_BASE + policy.green_tolerance_pct) / PERCENT_BASE
    yellow_limit = remaining * (PERCENT_BASE + policy.yellow_max_over_pct) / PERCENT_BASE

    if total_req_qty > yellow_limit and policy.hard_reject_excess:
        red_reasons.append(f"excess_qty_hard_limit:{key_label}:{total_req_qty}>{yellow_limit}")
    elif total_req_qty > green_limit:
        yellow_reasons.append(f"over_remaining_qty:{key_label}:{total_req_qty}>{green_limit}")


def _remaining_batch_cap(
    batches: list[tuple[date, Decimal]],
    already_consumed: Decimal,
    eta_date: date | None,
    eta_window_days_before: int,
) -> Decimal:
    """Compute allowed qty for eligible committed batch(es) at eta_date after prior consumption."""
    rem = already_consumed
    cap = ZERO
    for b_date, b_qty in batches:
        if rem >= b_qty:
            rem -= b_qty
            continue
        open_in_batch = b_qty - rem
        rem = ZERO
        if eta_date is not None and eta_date < (b_date - timedelta(days=eta_window_days_before)):
            break
        cap += open_in_batch
    return cap


def _parse_ack_batches(raw_batches: Any) -> list[tuple[date, Decimal]]:
    parsed: list[tuple[date, Decimal]] = []
    for item in raw_batches or []:
        if not isinstance(item, Mapping):
            continue
        try:
            b_date = date.fromisoformat(str(item["promised_date"]))
            b_qty = parse_decimal(item["promised_qty"], field_name="promised_qty")
        except (KeyError, ValueError, ValidationError):
            continue
        parsed.append((b_date, b_qty))
    parsed.sort(key=lambda pair: pair[0])
    return parsed


def _check_single_po_ack_line(
    key: LineKey,
    po: PoLineSnapshot,
    req: SubmitDraftRequest,
    totals_by_key: Mapping[LineKey, Decimal],
    reserved_by_key: Mapping[LineKey, Decimal],
    base: Mapping[str, Any] | None,
    policy: GatePolicy,
    yellow_reasons: list[str],
) -> None:
    label = f"{key.ref_doc_no}#{key.ref_line_no}"
    if not base or base.get("ack_state") != "confirmed":
        yellow_reasons.append(f"po_not_acked:{label}")
        return
    parsed_batches = _parse_ack_batches(base.get("batches"))
    if not parsed_batches:
        return
    if req.eta_date is not None:
        earliest = parsed_batches[0][0] - timedelta(days=policy.eta_window_days_before)
        latest = parsed_batches[-1][0] + timedelta(days=policy.eta_window_days_after)
        if not (earliest <= req.eta_date <= latest):
            yellow_reasons.append(f"eta_outside_promised_schedule:{label}")
    raw_base_recv = base.get("baseline_received_qty", ZERO)
    try:
        base_recv = parse_decimal(raw_base_recv, field_name="baseline_received_qty", allow_zero=True)
    except ValidationError:
        base_recv = ZERO
    post_push_recv = max(ZERO, po.received_qty - base_recv)
    already = post_push_recv + reserved_by_key.get(key, ZERO)
    cap = _remaining_batch_cap(
        parsed_batches, already, req.eta_date, policy.eta_window_days_before
    )
    if totals_by_key.get(key, ZERO) > cap:
        yellow_reasons.append(f"exceeds_committed_batch:{label}")


def _check_po_ack_baselines(
    req: SubmitDraftRequest,
    resolved: list[tuple[DraftLineInput, PoLineSnapshot]],
    totals_by_key: Mapping[LineKey, Decimal],
    reserved_by_key: Mapping[LineKey, Decimal],
    acked_po_baselines: Mapping[LineKey, Mapping[str, Any]] | None,
    policy: GatePolicy,
    yellow_reasons: list[str],
) -> None:
    if not policy.require_po_ack_for_green or req.doc_type != DocType.DELIVERY_NOTE:
        return
    baselines = acked_po_baselines or {}
    checked: set[LineKey] = set()
    for line, po in resolved:
        key = LineKey(line.ref_db, line.ref_doc_no, line.ref_line_no)
        if key in checked:
            continue
        checked.add(key)
        _check_single_po_ack_line(
            key, po, req, totals_by_key, reserved_by_key, baselines.get(key), policy, yellow_reasons
        )


def _check_eta_and_ai_and_qms(
    partner: PartnerRecord,
    req: SubmitDraftRequest,
    resolved: list[tuple[DraftLineInput, PoLineSnapshot]],
    totals_by_key: Mapping[LineKey, Decimal],
    reserved_by_key: Mapping[LineKey, Decimal],
    acked_po_baselines: Mapping[LineKey, Mapping[str, Any]] | None,
    qms_history: QmsSupplierHistory,
    policy: GatePolicy,
    yellow_reasons: list[str],
) -> None:
    is_direct_partner = partner.id in policy.direct_approve_partner_ids
    if not policy.auto_approve_green and not is_direct_partner:
        yellow_reasons.append("auto_approve_disabled")
    if policy.require_eta_date and req.eta_date is None:
        yellow_reasons.append("missing_eta_date")
    baselines = acked_po_baselines or {}
    for line, po in resolved:
        if line.match_source != MatchSource.EXACT_PO_ITEM:
            yellow_reasons.append(f"match_source:{line.match_source.value}:{line.item_no}")
        if req.eta_date is not None:
            key = LineKey(line.ref_db, line.ref_doc_no, line.ref_line_no)
            base = baselines.get(key)
            has_acked_schedule = (
                policy.require_po_ack_for_green
                and req.doc_type == DocType.DELIVERY_NOTE
                and bool(base)
                and base.get("ack_state") == "confirmed"
                and bool(_parse_ack_batches(base.get("batches")))
            )
            if not has_acked_schedule:
                earliest = po.due_date - timedelta(days=policy.eta_window_days_before)
                latest = po.due_date + timedelta(days=policy.eta_window_days_after)
                if not (earliest <= req.eta_date <= latest):
                    yellow_reasons.append(f"eta_out_of_window:{line.ref_doc_no}#{line.ref_line_no}")
    _check_po_ack_baselines(
        req,
        resolved,
        totals_by_key,
        reserved_by_key,
        acked_po_baselines,
        policy,
        yellow_reasons,
    )
    _check_email_body_fast_path(req, yellow_reasons)
    _check_ai_review(req.ai_review, policy, yellow_reasons)
    if qms_history.recent_reject_count > policy.max_recent_qms_rejects:
        yellow_reasons.append(f"qms_recent_rejects:{qms_history.recent_reject_count}")


def _check_email_body_fast_path(
    req: SubmitDraftRequest,
    yellow_reasons: list[str],
) -> None:
    if req.source_channel.strip().lower() != "email":
        return
    substantive = bool(req.email_body_substantive) or has_substantive_email_body(
        req.email_body_raw,
        allow_quoted_lines=req.in_reply_to_po_thread,
    )
    if substantive and req.ai_review is None:
        yellow_reasons.append("email_body_requires_ai_review")
    elif not req.structured_template_verified and req.ai_review is None:
        yellow_reasons.append("email_unstructured_requires_ai_review")


def _check_ai_review(
    review: AiReview | None,
    policy: GatePolicy,
    yellow_reasons: list[str],
) -> None:
    if review is None:
        return
    if review.confidence < policy.min_green_confidence:
        yellow_reasons.append(f"ai_low_confidence:{review.confidence}")
    if review.risk_flags:
        yellow_reasons.append(f"ai_risk_flags:{','.join(review.risk_flags)}")
    if review.uncertain_fields:
        yellow_reasons.append(f"ai_uncertain_fields:{','.join(review.uncertain_fields)}")
    if review.recommended_gate != GateLevel.GREEN:
        yellow_reasons.append(f"ai_recommended:{review.recommended_gate.value}")


def evaluate_gate(
    *,
    partner: PartnerRecord,
    req: SubmitDraftRequest,
    po_snapshots: Mapping[LineKey, PoLineSnapshot | None],
    reserved_by_key: Mapping[LineKey, Decimal],
    qms_history: QmsSupplierHistory,
    policy: GatePolicy,
    acked_po_baselines: Mapping[LineKey, Mapping[str, Any]] | None = None,
) -> GateDecision:
    """Pure deterministic evaluation of green/yellow/red gate.

    Invariant: AI review can only tighten (green -> yellow), never weaken a red/yellow decision.
    """
    red_reasons: list[str] = []
    yellow_reasons: list[str] = []
    resolved: list[tuple[DraftLineInput, PoLineSnapshot]] = []

    if not req.lines:
        return GateDecision(level=GateLevel.RED, reasons=("empty_lines",), resolved_lines=())

    _check_partner_and_sender(partner, req, policy, red_reasons, yellow_reasons)

    seen_po_by_key: dict[LineKey, PoLineSnapshot] = {}
    for line in req.lines:
        key = LineKey(line.ref_db, line.ref_doc_no, line.ref_line_no)
        po = po_snapshots.get(key)
        if _evaluate_line_hard_rules(line, po, req, partner, red_reasons) and po is not None:
            resolved.append((line, po))
            seen_po_by_key[key] = po

    # Aggregate duplicate PO lines in the same request so splitting lines cannot bypass quota.
    totals_by_key = _aggregate_requested_qty(req.lines)
    for key, total_qty in totals_by_key.items():
        po = seen_po_by_key.get(key)
        if po is None:
            continue
        reserved = reserved_by_key.get(key, ZERO)
        _evaluate_line_qty_rules(
            key, total_qty, po, reserved, policy, red_reasons, yellow_reasons
        )

    if red_reasons:
        return GateDecision(
            level=GateLevel.RED,
            reasons=tuple(red_reasons),
            resolved_lines=tuple(resolved),
        )

    _check_eta_and_ai_and_qms(
        partner,
        req,
        resolved,
        totals_by_key,
        reserved_by_key,
        acked_po_baselines,
        qms_history,
        policy,
        yellow_reasons,
    )
    if yellow_reasons:
        return GateDecision(
            level=GateLevel.YELLOW,
            reasons=tuple(yellow_reasons),
            resolved_lines=tuple(resolved),
        )
    return GateDecision(
        level=GateLevel.GREEN,
        reasons=(),
        resolved_lines=tuple(resolved),
    )


__all__ = [
    "evaluate_gate",
    "has_substantive_email_body",
    "resolve_buyer_recipient",
    "strip_email_noise",
]
