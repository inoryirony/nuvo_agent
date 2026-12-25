"""Pulsar command endpoint probe: SMT IQC sync (QMS NUVOSQL -> ERP cg_accept_account).

Follows exact Pulsar `command` endpoint contract:
  stdout -> {"events": [{"event_id": "...", "payload": {...}}]}

Key safety improvement over `custom_pack_iqc_alert.py`:
  Does NOT blindly mark records seen before worker execution. Instead, cross-checks
  live ERP `cg_accept_account` (`status='新单'`) AND `qms_precheck_cache` so any
  un-synced ERP receipt is reliably retried until ERP `check_result='y'` or `status='检验'`.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import sys
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from pathlib import Path

_ERP_PLATFORM_ROOT = str(Path(__file__).resolve().parents[2])
if _ERP_PLATFORM_ROOT not in sys.path:
    sys.path.insert(0, _ERP_PLATFORM_ROOT)
from integration.sksoft.smt_ops import SmtErpOps  # noqa: E402
from integration.smt_store import SmtStore  # noqa: E402

QMS_QUERY_PY = os.environ.get("SMT_QMS_QUERY_PY", r"D:\work\kustom-qms\qmsquery\qms_query.py")
QMS_ACCOUNT = os.environ.get("SMT_QMS_ACCOUNT", "zhy")
LOOKBACK_DAYS = int(os.environ.get("SMT_IQC_LOOKBACK_DAYS", "7"))


def _to_float(val: Any, default: float = 0.0) -> float:
    import math

    try:
        s = str(val if val is not None else "").strip()
        if not s:
            return default
        num = float(s)
        return num if math.isfinite(num) else default
    except (ValueError, TypeError):
        return default


def is_smt_item(code: str, name: str) -> bool:
    c = (code or "").strip().upper()
    n = (name or "").strip()
    return c.startswith(("N1S", "1S", "N11C", "11C")) or "贴片" in n or "集成电路" in n


def fetch_qms_smt_records(days: int = LOOKBACK_DAYS) -> list[dict[str, Any]]:
    today = _dt.date.today()
    start = today - _dt.timedelta(days=max(1, days))
    cmd = [
        sys.executable, QMS_QUERY_PY, "iqc_records",
        "--account", QMS_ACCOUNT,
        "--since", start.isoformat(),
        "--until", today.isoformat(),
        "--limit", "1000",
        "--json",
    ]
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    ps_mod = env.get("PSModulePath") or ""
    if sys.platform == "win32" and "WindowsPowerShell" not in ps_mod:
        env["PSModulePath"] = r"C:\Windows\system32\WindowsPowerShell\v1.0\Modules" + (";" + ps_mod if ps_mod else "")
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=25)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout)[:300]
        raise RuntimeError(f"qms_query failed rc={proc.returncode}: {err}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"qms_query returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("qms_query response must be a JSON object")
    cols = data.get("cols") or []
    idx = {c: i for i, c in enumerate(cols)}
    need = ["送货日期", "物料编码", "物料名", "供应商名", "数量", "合格数", "不合格数",
            "检验结果", "不合格处理", "检验人员", "检验记录", "送货单号"]
    missing = [k for k in need if k not in idx]
    if missing:
        raise RuntimeError(f"qms_query missing required columns: {missing}")
    out: list[dict[str, Any]] = []
    for row in data.get("rows") or []:
        code = str(row[idx["物料编码"]] or "").strip()
        name = str(row[idx["物料名"]] or "").strip()
        if not is_smt_item(code, name):
            continue
        # Only pick finalized/inspected records (must have non-empty 检验结果)
        result = str(row[idx["检验结果"]] or "").strip()
        if not result:
            continue
        rec_no = str(row[idx["检验记录"]] or "").strip()
        if not rec_no:
            rec_no = (
                f"{code}@{str(row[idx['送货日期']] or '').strip()[:10]}"
                f"@{str(row[idx['送货单号']] or '').strip()}"
            )
        out.append({
            "qms_record_no": rec_no,
            "item_no": code,
            "item_name": name,
            "supplier_name": str(row[idx["供应商名"]] or "").strip(),
            "delivery_no": str(row[idx["送货单号"]] or "").strip(),
            "inspect_date": str(row[idx["送货日期"]] or "").strip()[:10],
            "qty": _to_float(row[idx["数量"]]),
            "pass_qty": _to_float(row[idx["合格数"]]),
            "reject_qty": _to_float(row[idx["不合格数"]]),
            "qc_result": result,
            "handle_note": str(row[idx["不合格处理"]] or "").strip(),
            "inspector": str(row[idx["检验人员"]] or "").strip(),
            "buyer": str(row[idx["采购"]] or "").strip() if "采购" in idx else "",
            "supplier_code": str(row[idx["供应商编码"]] or "").strip() if "供应商编码" in idx else "",
        })
    return out


def build_events(
    qms_records: list[dict[str, Any]],
    erp_pending: list[dict[str, Any]],
    store: SmtStore,
) -> list[dict[str, Any]]:
    """Emit deterministic Pulsar events for QMS records needing ERP sync or pre-check caching."""
    pending_by_item: dict[str, list[dict[str, Any]]] = {}
    for row in erp_pending:
        if row.get("stage") == "pending_iqc":
            pending_by_item.setdefault(row["item_no"], []).append(row)

    # Exact primary-key lookup by qms_record_no (no LIMIT 10 blind spot)
    all_rec_nos = [str(r.get("qms_record_no") or "").strip() for r in qms_records if str(r.get("qms_record_no") or "").strip()]
    if hasattr(store, "get_qms_precheck_by_nos"):
        cached_nos = store.get_qms_precheck_by_nos(all_rec_nos)
    else:
        cached_nos = set()
        for r in qms_records:
            ino = str(r.get("item_no") or "").strip()
            if ino:
                for c in store.find_qms_precheck(ino, days=LOOKBACK_DAYS + 7):
                    cached_nos.add(str(c.get("qms_record_no") or "").strip())

    events: list[dict[str, Any]] = []
    seen_event_ids: set[str] = set()
    for rec in qms_records:
        rec_no = str(rec.get("qms_record_no") or "").strip()
        item_no = str(rec.get("item_no") or "").strip()
        if not rec_no or not item_no:
            continue
        candidates = pending_by_item.get(item_no, [])
        already_cached = rec_no in cached_nos

        # Case A: there is an ERP pending_iqc row for this item -> always emit so worker matches & syncs
        if candidates:
            ev_id = f"smt-iqc-sync:{rec_no}:{candidates[0]['accept_no']}"
            if ev_id not in seen_event_ids:
                seen_event_ids.add(ev_id)
                events.append({
                    "event_id": ev_id,
                    "payload": {"kind": "erp_sync", "qms": rec},
                })
        # Case B: QMS inspected BEFORE dock arrival & not cached yet -> emit once to cache + flag reject
        elif not already_cached:
            ev_id = f"smt-iqc-precheck:{rec_no}"
            if ev_id not in seen_event_ids:
                seen_event_ids.add(ev_id)
                events.append({
                    "event_id": ev_id,
                    "payload": {"kind": "precheck_cache", "qms": rec},
                })
    return events


def main() -> int:
    try:
        qms_recs = fetch_qms_smt_records()
        if not qms_recs:
            print(json.dumps({"events": []}, ensure_ascii=False))
            return 0
        ops = SmtErpOps()
        erp_pending = ops.list_smt_queue(status_filter=["新单"], days=LOOKBACK_DAYS + 7, limit=300)
        store = SmtStore()
        events = build_events(qms_recs, erp_pending, store)
        print(json.dumps({"events": events}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(f"[probe_smt_iqc error] {exc}", file=sys.stderr)
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
