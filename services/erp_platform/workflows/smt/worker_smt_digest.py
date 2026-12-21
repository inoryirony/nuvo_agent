"""Daily 17:30 SMT Warehouse Digest Worker (Pulsar wall_clock).

Combines live ERP SMT queue + unaudited 1001 slips + SQLite 4-exception ledgers into
a concise daily operations digest (Markdown + JSON) for DingTalk group notification.
"""
from __future__ import annotations

import datetime as _dt
import json
import sys
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from pathlib import Path

_ERP_PLATFORM_ROOT = str(Path(__file__).resolve().parents[2])
if _ERP_PLATFORM_ROOT not in sys.path:
    sys.path.insert(0, _ERP_PLATFORM_ROOT)
from integration.sksoft.smt_ops import SmtErpOps  # noqa: E402
from integration.smt_store import EXCEPTION_TYPES, SmtStore  # noqa: E402


def build_daily_digest(ops: SmtErpOps, store: SmtStore, days: int = 14) -> dict[str, Any]:
    queue = ops.list_smt_queue(days=days, limit=300)
    unaudited = ops.list_unaudited_1001_smt(days=days, limit=100)
    open_ex = store.list_exceptions(status="open", limit=200)

    pending_iqc = [r for r in queue if r["stage"] == "pending_iqc"]
    ready_putaway = [r for r in queue if r["stage"] == "ready_putaway"]
    qc_rejected = [r for r in queue if r["stage"] == "qc_rejected"]

    ex_counts = {k: 0 for k in EXCEPTION_TYPES}
    for e in open_ex:
        ex_counts[e["ex_type"]] = ex_counts.get(e["ex_type"], 0) + 1

    today = _dt.date.today().isoformat()
    lines = [
        f"### 罗孚 SMT 贴片库扫码日清汇总（{today}）",
        f"- **待检队列（新单）**：{len(pending_iqc)} 批",
        f"- **已检待上架（可入库）**：{len(ready_putaway)} 批",
        f"- **待桌面审核 1001 入库单**：{len(unaudited)} 张",
        f"- **检验不合格/待退货**：{len(qc_rejected)} 批",
        f"- **未结案异常台账**：共 {len(open_ex)} 条（"
        + " / ".join(f"{EXCEPTION_TYPES[k]}:{ex_counts[k]}" for k in EXCEPTION_TYPES)
        + "）",
    ]
    if unaudited:
        lines.append("\n**请仓管下班前在 ERP `011006` 审核以下 1001 单据：**")
        for u in unaudited[:10]:
            lines.append(f"- `{u['id']}` | {u['bill_date']} | {u['supplier_name']} | {u['line_count']}行 | 制单:{u['maker']}")
    if ready_putaway:
        lines.append("\n**IQC已放行待扫码上架：**")
        for r in ready_putaway[:10]:
            lines.append(f"- `{r['accept_no']}#{r['record']}` | `{r['item_no']}` | 数量:{r['amount']} | 货位:`{r['location'] or '未建'}`")
    if open_ex:
        lines.append("\n**未结案异常 Top 5：**")
        for e in open_ex[:5]:
            lines.append(f"- `#{e['id']}` [{e['ex_type_label']}] `{e['item_no']}` {e['detail'][:60]}")

    return {
        "ok": True,
        "date": today,
        "summary": {
            "pending_iqc": len(pending_iqc),
            "ready_putaway": len(ready_putaway),
            "unaudited_1001": len(unaudited),
            "qc_rejected": len(qc_rejected),
            "open_exceptions": len(open_ex),
            "exception_breakdown": ex_counts,
        },
        "markdown": "\n".join(lines),
    }


def main() -> int:
    res = build_daily_digest(SmtErpOps(), SmtStore())
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
