"""Deterministic Pulsar worker for SMT IQC -> ERP sync (ZERO LLM cost).

Accepts Pulsar event payload via `--event-json`, `--event-file`, env `PULSAR_EVENT_PAYLOAD`,
or stdin. Strictly matches QMS `检验单` records to ERP `cg_accept_account(status='新单')`:
  - Exact delivery_no + item_no match (Tier 1)
  - Same item_no + supplier_name substring + date within ±3d + qty match (Tier 2)
  - Ambiguous (>1 ERP candidate): NEVER guesses -> logs exception & alerts human
  - Zero ERP candidate: stores in `qms_precheck_cache` (bridges IQC-first arrival flow);
    if rejected (`不合格`), logs `qc_reject` exception immediately.

Default mode is DRY-RUN (`commit=False`). Pass `--commit --session-file ...` for live ERP write.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from pathlib import Path

_ERP_PLATFORM_ROOT = str(Path(__file__).resolve().parents[2])
if _ERP_PLATFORM_ROOT not in sys.path:
    sys.path.insert(0, _ERP_PLATFORM_ROOT)
from integration.sksoft.smt_ops import SmtErpOps, SmtOpsError  # noqa: E402
from integration.smt_store import SmtStore  # noqa: E402


def _norm_deliv(s: str) -> str:
    return (s or "").strip().rstrip("*").lstrip("0")


def _days_apart(d1: str, d2: str) -> int:
    try:
        return abs((_dt.date.fromisoformat(d1[:10]) - _dt.date.fromisoformat(d2[:10])).days)
    except Exception:
        return 999


_REGION_PREFIX_RE = re.compile(
    r"^(?:中国|广东省?|江苏省?|浙江省?|山东省?|福建省?|安徽省?|四川省?|湖北省?|湖南省?|河南省?|河北省?|江西省?|辽宁省?|上海市?|北京市?|天津市?|重庆市?|深圳市?|广州市?|东莞市?|佛山市?|中山市?|珠海市?|惠州市?|苏州市?|无锡市?|昆山市?|常州市?|南通市?|南京市?|杭州市?|宁波市?|温州市?|嘉兴市?|绍兴市?|台州市?|金华市?|厦门市?|泉州市?|福州市?|合肥市?|成都市?|武汉市?|长沙市?|西安市?|青岛市?)"
)
_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")
_CORP_SUFFIX_RE = re.compile(
    r"(?:(?:科技|实业|贸易)?(?:股份|责任)?(?:有限公司|公司|集团|工厂|厂)|科技)$"
)


def _norm_supplier_name(name: str) -> str:
    """Normalize supplier name by stripping trailing '*', parenthetical tags, region prefixes, and legal suffixes."""
    s = (name or "").strip().rstrip("*")
    if not s:
        return ""
    s = _PAREN_RE.sub("", s)
    s = re.sub(r"\s+", "", s).upper()
    prev = None
    while prev != s and len(s) > 2:
        prev = s
        s = _REGION_PREFIX_RE.sub("", s)
    prev = None
    while prev != s and len(s) > 2:
        prev = s
        s = _CORP_SUFFIX_RE.sub("", s)
    return s.strip()


def classify_qms_result(qc_result: str, handle_note: str = "") -> str:
    """Classify QMS result deterministically; reject checks are explicit and fail-closed."""
    r = (qc_result or "").strip()
    h = (handle_note or "").strip()
    has_concession = any(k in r or k in h for k in ("特采", "让步"))
    has_reject = any(k in r for k in ("不合格", "退货", "拒收", "判退", "不良"))
    if has_reject:
        return "pass" if has_concession else "reject"
    # Only evaluate positive keywords after ruling out explicit reject terms (e.g. '不合格' contains '合格').
    if has_concession or any(k in r for k in ("合格", "免检")):
        return "pass"
    return "reject"


def match_erp_accept_row(
    qms: dict[str, Any],
    erp_pending: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Return ('exact', [row]) | ('ambiguous', rows) | ('none', [])."""
    item_no = (qms.get("item_no") or "").strip()
    same_item = [r for r in erp_pending if r.get("item_no") == item_no and r.get("stage") == "pending_iqc"]
    if not same_item:
        return ("none", [])

    q_deliv = _norm_deliv(str(qms.get("delivery_no") or ""))
    q_date = str(qms.get("inspect_date") or "")[:10]
    q_sup_code = str(qms.get("supplier_code") or qms.get("client_no") or "").strip()
    q_sup_norm = _norm_supplier_name(str(qms.get("supplier_name") or ""))
    q_qty = float(qms.get("qty") or 0)

    # Tier 1: exact normalized delivery_no match within ±14 days (guards against QMS INT delivery_no reuse across years!)
    if q_deliv:
        t1 = [
            r for r in same_item
            if _norm_deliv(r.get("delivery_no", "")) == q_deliv
            and _days_apart(q_date, r.get("accept_date", "")) <= 14
        ]
        if len(t1) == 1:
            return ("exact", t1)
        if len(t1) > 1:
            return ("ambiguous", t1)

    # Tier 2: exact supplier code OR exact normalized supplier name + ±3 days + exact qty match
    t2 = []
    for r in same_item:
        r_sup_code = str(r.get("client_no") or r.get("supplier_code") or "").strip()
        if q_sup_code and r_sup_code:
            sup_ok = q_sup_code == r_sup_code
        elif q_sup_norm:
            sup_r_norm = _norm_supplier_name(str(r.get("supplier_name") or ""))
            sup_ok = bool(sup_r_norm) and (q_sup_norm == sup_r_norm)
        else:
            sup_ok = True
        date_ok = _days_apart(q_date, r.get("accept_date", "")) <= 3
        qty_ok = abs(float(r.get("should_amount") or 0) - q_qty) < 1e-3
        if sup_ok and date_ok and qty_ok:
            t2.append(r)
    if len(t2) == 1:
        return ("exact", t2)
    if len(t2) > 1:
        return ("ambiguous", t2)
    return ("none", [])


def process_iqc_event(
    payload: dict[str, Any],
    ops: SmtErpOps,
    store: SmtStore,
    commit: bool = False,
    session_file: str = "",
    operator_bh: str = "agent001",
) -> dict[str, Any]:
    qms = payload.get("qms") or payload
    rec_no = str(qms.get("qms_record_no") or "").strip()
    item_no = str(qms.get("item_no") or "").strip()
    if not rec_no or not item_no:
        return {"ok": False, "error": "missing qms_record_no or item_no"}

    outcome = classify_qms_result(qms.get("qc_result", ""), qms.get("handle_note", ""))
    erp_pending = ops.list_smt_queue(status_filter=["新单"], days=21, limit=300)
    match_kind, cands = match_erp_accept_row(qms, erp_pending)

    if match_kind == "none":
        ex = None
        if commit:
            store.upsert_qms_precheck(qms)
            if outcome == "reject":
                ex = store.create_exception(
                    ex_type="qc_reject",
                    item_no=item_no,
                    item_name=qms.get("item_name", ""),
                    delivery_no=str(qms.get("delivery_no", "")),
                    supplier_name=qms.get("supplier_name", ""),
                    expected_qty=float(qms.get("qty") or 0),
                    actual_qty=float(qms.get("reject_qty") or 0),
                    detail=f"QMS先检不合格({rec_no}): {qms.get('qc_result')} / {qms.get('handle_note')}",
                    operator_bh=qms.get("inspector", "QMS"),
                    dedup_key=f"qms-reject:{rec_no}",
                )
        return {
            "ok": True,
            "action": "cached_precheck" if commit else "dry_run_would_cache",
            "dry_run": not commit,
            "qms_record_no": rec_no,
            "item_no": item_no,
            "outcome": outcome,
            "exception_id": ex["id"] if ex else None,
            "would_create_exception": (not commit and outcome == "reject"),
            "notify_text": (
                f"[SMT-IQC不合格] {item_no} ({qms.get('item_name','')}) 供应商:{qms.get('supplier_name','')} "
                f"检验单:{rec_no} 不合格数:{qms.get('reject_qty')}，尚未在ERP扫码收货，已记入异常台账"
                if outcome == "reject" else ""
            ),
        }

    if match_kind == "ambiguous":
        ex = None
        if commit:
            ex = store.create_exception(
                ex_type="loc_or_label",
                item_no=item_no,
                item_name=qms.get("item_name", ""),
                delivery_no=str(qms.get("delivery_no", "")),
                supplier_name=qms.get("supplier_name", ""),
                detail=f"QMS检验单 {rec_no} 匹配到 {len(cands)} 条ERP待检收货单({[c['accept_no'] for c in cands]})，拒绝自动猜测，请人工核对放行",
                operator_bh="pulsar-iqc",
                dedup_key=f"qms-ambig:{rec_no}",
            )
        ex_id = ex["id"] if ex else None
        return {
            "ok": True,
            "action": "ambiguous_blocked",
            "dry_run": not commit,
            "qms_record_no": rec_no,
            "candidates": [f"{c['accept_no']}#{c['record']}" for c in cands],
            "exception_id": ex_id,
            "would_create_exception": not commit,
            "notify_text": (
                f"[SMT-IQC人工确认] {item_no} QMS单{rec_no} 匹配到多条待检收货单，已转异常#{ex_id}"
                if ex_id is not None
                else f"[SMT-IQC人工确认][DRY-RUN] {item_no} QMS单{rec_no} 匹配到多条待检收货单，未写入异常台账"
            ),
        }

    # Unambiguous single ERP match -> idempotent writeback
    target = cands[0]
    pass_qty = float(qms.get("pass_qty") or 0)
    reject_qty = float(qms.get("reject_qty") or 0)
    if outcome == "pass" and pass_qty <= 0:
        pass_qty = float(target.get("should_amount") or qms.get("qty") or 0)
    if outcome == "reject" and reject_qty <= 0:
        reject_qty = float(target.get("should_amount") or qms.get("qty") or 0)

    res = ops.accept_qc_pass(
        accept_no=target["accept_no"],
        record=int(target["record"]),
        result=outcome,
        pass_qty=pass_qty,
        reject_qty=reject_qty,
        check_man=qms.get("inspector") or "QMS",
        check_info=f"{qms.get('qc_result','')} {qms.get('handle_note','')}".strip(),
        qms_record_no=rec_no,
        operator_bh=operator_bh,
        commit=commit,
        note=f"QMS自动联动:{rec_no}->{target['accept_no']}#{target['record']}",
        session_file=session_file,
    )
    if commit:
        qms_copy = dict(qms)
        qms_copy["synced_accept_no"] = f"{target['accept_no']}#{target['record']}"
        store.upsert_qms_precheck(qms_copy)

    if outcome == "reject":
        if commit:
            store.create_exception(
                ex_type="qc_reject",
                item_no=item_no,
                item_name=target.get("item_name", ""),
                po_no=target.get("stock_no", ""),
                accept_no=target["accept_no"],
                delivery_no=target.get("delivery_no", ""),
                supplier_name=target.get("supplier_name", ""),
                expected_qty=float(target.get("should_amount") or 0),
                actual_qty=reject_qty,
                detail=f"QMS检验不合格({rec_no}): {qms.get('qc_result')} {qms.get('handle_note')}",
                operator_bh=qms.get("inspector", "QMS"),
                dedup_key=f"qms-reject:{rec_no}",
            )
        notify = (
            f"[SMT-IQC退货] 收货单 {target['accept_no']}#{target['record']} | {item_no} | "
            f"供应商:{target.get('supplier_name','')} | 拒收:{reject_qty} | QMS:{rec_no}，请采购跟进退换货"
        )
    else:
        loc_hint = target.get("location") or "待分配新货位"
        notify = (
            f"[SMT可上架] 收货单 {target['accept_no']}#{target['record']} | {item_no} ({target.get('item_name','')}) | "
            f"合格数:{pass_qty} | 推荐货位:{loc_hint} | 模式:{res['mode']}"
        )
    return {
        "ok": True,
        "action": "synced_to_erp",
        "mode": res["mode"],
        "accept_no": target["accept_no"],
        "record": target["record"],
        "outcome": outcome,
        "location": target.get("location", ""),
        "erp_result": res,
        "notify_text": notify,
    }


def _load_event(args: argparse.Namespace) -> dict[str, Any]:
    if args.event_json:
        return json.loads(args.event_json)
    if args.event_file:
        with open(args.event_file, encoding="utf-8") as fh:
            return json.load(fh)
    env_p = os.environ.get("PULSAR_EVENT_PAYLOAD") or os.environ.get("PULSAR_TRIGGER_PAYLOAD")
    if env_p:
        return json.loads(env_p)
    if not sys.stdin.isatty():
        raw = sys.stdin.read().strip()
        if raw:
            return json.loads(raw)
    return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic SMT IQC -> ERP Sync Worker")
    ap.add_argument("--event-json", default="")
    ap.add_argument("--event-file", default="")
    ap.add_argument("--commit", action="store_true", help="Enable live ERP write (default: DRY-RUN)")
    ap.add_argument("--session-file", default=os.environ.get("SMT_ERP_SESSION_FILE", ""))
    ap.add_argument("--operator", default=os.environ.get("SMT_IQC_OPERATOR", "agent001"))
    args = ap.parse_args(argv)

    payload = _load_event(args)
    if not payload:
        print(json.dumps({"ok": True, "action": "noop_empty_payload"}, ensure_ascii=False))
        return 0
    ops = SmtErpOps()
    store = SmtStore()
    try:
        res = process_iqc_event(
            payload, ops, store,
            commit=args.commit,
            session_file=args.session_file,
            operator_bh=args.operator,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except SmtOpsError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
