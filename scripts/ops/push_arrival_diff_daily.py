#!/usr/bin/env python3
"""Daily 09:00 SMT arrival discrepancy report & DingTalk push script.

Summarizes today's and month-to-date arrival discrepancies (`short_over` / `no_po`)
from `smt.sqlite3` (or the live PDA HTTP API), exports the 10-column Excel sheet
matching `2026年Nuvo到货差异表.xlsx`, and sends both a Markdown summary and the
`.xlsx` attachment via DingTalk `dws`.

Defaults to Zhao Liyan's enterprise userId (`015362621635481857`),
overridable via `--config`, `--target`, or environment variables.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ERP_PLATFORM_ROOT = _REPO_ROOT / "services" / "erp_platform"
if str(_ERP_PLATFORM_ROOT) not in sys.path:
    sys.path.insert(0, str(_ERP_PLATFORM_ROOT))

from integration.smt_store import (  # noqa: E402  # ty: ignore[import-not-found]
    DEFAULT_DB_PATH,
    SmtStore,
)

DEFAULT_RECIPIENT_ID = "015362621635481857"
DEFAULT_RECIPIENT_NAME = "赵利燕"


def _default_output_dir() -> str:
    env = os.environ.get("NUVO_ARRIVAL_DIFF_OUTPUT_DIR", "").strip()
    if env:
        return env
    if sys.platform == "win32":
        return r"D:\work\erp-state\reports"
    return os.path.join(os.path.expanduser("~"), ".nuvo-erp-state", "reports")


def _detect_target_flag(target: str, target_type: str = "") -> str:
    tt = (target_type or "").strip().lower()
    if tt in ("conversation", "conversation_id", "group"):
        return "--group"
    if tt in ("user", "userid", "user_id"):
        return "--user"
    if tt in ("open_dingtalk_id", "opendingtalkid", "open_id"):
        return "--open-dingtalk-id"
    t = (target or "").strip()
    if t.startswith("cid"):
        return "--group"
    if t.isdigit():
        return "--user"
    return "--open-dingtalk-id"


def _resolve_dws_bin(explicit: str = "") -> str:
    cand = (explicit or os.environ.get("NUVO_DWS_BIN", "")).strip()
    if cand:
        return cand
    found = shutil.which("dws")
    return found or ""


def _load_config(path: str) -> dict[str, Any]:
    p = (path or "").strip()
    if not p:
        return {}
    if not os.path.isfile(p):
        raise FileNotFoundError(f"配置文件不存在: {p}")
    with open(p, encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"配置文件根节点必须为 JSON 对象: {p}")
    return data


def _fetch_from_api(api_base: str, date_str: str, month: str, timeout_s: float = 15.0) -> tuple[dict[str, Any], bytes]:
    base = api_base.rstrip("/")
    qs_sum = urllib.parse.urlencode({"date": date_str, "month": month})
    with urllib.request.urlopen(f"{base}/api/exceptions/arrival-diff/summary?{qs_sum}", timeout=timeout_s) as resp:
        summary = json.loads(resp.read().decode("utf-8"))
    if not summary.get("ok"):
        raise RuntimeError(f"PDA summary 接口返回异常: {summary}")
    qs_xlsx = urllib.parse.urlencode({"month": month})
    with urllib.request.urlopen(f"{base}/api/exceptions/arrival-diff.xlsx?{qs_xlsx}", timeout=timeout_s) as resp:
        xlsx_bytes = resp.read()
    return summary, xlsx_bytes


def _fetch_from_store(db_path: str, date_str: str, month: str) -> tuple[dict[str, Any], bytes]:
    store = SmtStore(db_path)
    summary = store.summarize_arrival_diff(date_str=date_str, month=month)
    xlsx_bytes = store.export_arrival_diff_xlsx(month=month)
    return summary, xlsx_bytes


def build_markdown_summary(summary: dict[str, Any], *, recipient_name: str = "") -> tuple[str, str]:
    date_str = str(summary.get("date") or _dt.date.today().isoformat())
    month = str(summary.get("month") or date_str[:7])
    today_cnt = int(summary.get("today_count") or 0)
    today_so = int(summary.get("today_short_over") or 0)
    today_np = int(summary.get("today_no_po") or 0)
    today_open = int(summary.get("today_open") or 0)
    month_cnt = int(summary.get("month_count") or 0)
    month_so = int(summary.get("month_short_over") or 0)
    month_np = int(summary.get("month_no_po") or 0)
    month_open = int(summary.get("month_open") or 0)
    month_resolved = int(summary.get("month_resolved") or 0)

    title = f"到货差异日报（{date_str}）· 当日{today_cnt}条 / 当月{month_cnt}条"
    lines = [
        f"### 到货差异日报（{date_str}）",
        f"- **当日新增（{date_str}）**：共 **{today_cnt}** 条（超短装 {today_so} / 无单到货 {today_np}，未结案 {today_open}）",
        f"- **本月累计（{month}）**：共 **{month_cnt}** 条（超短装 {month_so} / 无单到货 {month_np}，未结案 {month_open} / 已结案 {month_resolved}）",
    ]
    by_buyer = summary.get("month_by_buyer") or {}
    if isinstance(by_buyer, dict) and by_buyer:
        buyer_parts = [f"{k}:{v}" for k, v in sorted(by_buyer.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))]
        lines.append(f"- **本月按采购员**：{' / '.join(buyer_parts[:10])}")

    today_rows = list(summary.get("today_rows") or [])
    if today_rows:
        lines.append("\n**当日差异明细（前 10 条）：**")
        for r in today_rows[:10]:
            po = r.get("po_no") or "无PO"
            buyer = r.get("buyer") or "未分配"
            fp = r.get("followup_po") or "-"
            note = (r.get("resolve_note") or "").strip() or "待处理"
            lines.append(
                f"- `{r.get('delivery_no') or '-'}` | `{po}` | `{r.get('item_no') or '-'}` "
                f"{r.get('item_name') or ''} | 实收:{r.get('actual_qty', 0)} 差异:{r.get('diff_qty', 0)} "
                f"| 采购:{buyer} | 后续订单:{fp} | {note}"
            )
    else:
        lines.append("\n- 当日暂无新增到货差异记录。")

    open_month_rows = [r for r in (summary.get("month_rows") or []) if r.get("status") == "open"]
    if open_month_rows and len(open_month_rows) > len([r for r in today_rows if r.get("status") == "open"]):
        lines.append(f"\n**本月仍未结案（共 {month_open} 条，展示前 5 条）：**")
        for r in open_month_rows[:5]:
            lines.append(
                f"- `{r.get('date_str') or ''}` `{r.get('item_no') or '-'}` "
                f"差异:{r.get('diff_qty', 0)} | 采购:{r.get('buyer') or '未分配'} | 后续订单:{r.get('followup_po') or '-'}"
            )

    if recipient_name:
        lines.append(f"\n> 附件为 **{month}** 全量 10 列 Excel 到货差异明细表，请 {recipient_name} 查收并在 PDA 异常台账及时补录「采购员 / 后续订单 / 处理意见」。")
    else:
        lines.append(f"\n> 附件为 **{month}** 全量 10 列 Excel 到货差异明细表，请在 PDA 异常台账及时补录「采购员 / 后续订单 / 处理意见」。")
    return title, "\n".join(lines)


def _send_via_dws(cmd: list[str], *, cwd: str | None = None, timeout_s: int = 120) -> dict[str, Any]:
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout).strip()
        if "Request is repeated with uuid" in err_text:
            return {"ok": True, "deduplicated": True, "detail": err_text[:400]}
        raise RuntimeError(f"dws 发送失败 (rc={proc.returncode}): {err_text[:400]}")
    raw = (proc.stdout or "").strip()
    try:
        data = json.loads(raw) if raw else {"ok": True}
    except json.JSONDecodeError:
        return {"ok": True, "stdout": raw[:400]}
    if isinstance(data, dict):
        if data.get("ok") is False or int(data.get("failedCount") or 0) > 0:
            raise RuntimeError(f"dws 发送返回失败: {json.dumps(data, ensure_ascii=False)[:400]}")
        return data
    return {"ok": True, "data": data}


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Daily SMT arrival discrepancy push via DingTalk dws")
    ap.add_argument("--config", default=os.environ.get("NUVO_ARRIVAL_DIFF_CONFIG", ""), help="Optional JSON config file")
    ap.add_argument("--db", default="", help="SQLite path (overrides SMT_STATE_DB)")
    ap.add_argument("--api-base", default="", help="PDA HTTP base URL, e.g. http://127.0.0.1:8860")
    ap.add_argument("--date", default="", help="Report date YYYY-MM-DD (default: today)")
    ap.add_argument("--month", default="", help="Report month YYYY-MM (default: date[:7])")
    ap.add_argument("--target", default="", help="Recipient ID (default: Zhao Liyan enterprise userId)")
    ap.add_argument("--target-name", default="", help="Recipient display name")
    ap.add_argument("--target-type", default="", choices=["", "open_dingtalk_id", "user", "conversation"])
    ap.add_argument("--dws-bin", default="", help="Path to dws binary (overrides NUVO_DWS_BIN)")
    ap.add_argument("--output-dir", default="", help="Directory for generated .xlsx file")
    ap.add_argument("--skip-empty", action="store_true", help="Skip sending when both today_count and month_count are 0")
    ap.add_argument("--dry-run", action="store_true", help="Generate xlsx & summary without invoking dws")
    return ap


def main(argv: list[str] | None = None) -> int:
    reconf_out = getattr(sys.stdout, "reconfigure", None)
    if callable(reconf_out):
        reconf_out(encoding="utf-8")
    args = _build_parser().parse_args(argv)
    cfg = _load_config(args.config)

    date_str = (args.date or _dt.date.today().isoformat()).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        print(json.dumps({"ok": False, "error": f"非法日期格式: {date_str}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    month = (args.month or date_str[:7]).strip()
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        print(json.dumps({"ok": False, "error": f"非法月份格式: {month}"}, ensure_ascii=False), file=sys.stderr)
        return 2

    target = (
        args.target
        or os.environ.get("NUVO_ARRIVAL_DIFF_TARGET", "")
        or str(cfg.get("recipient_id") or "")
        or DEFAULT_RECIPIENT_ID
    ).strip()
    target_name = (
        args.target_name
        or os.environ.get("NUVO_ARRIVAL_DIFF_TARGET_NAME", "")
        or str(cfg.get("recipient_name") or "")
        or (DEFAULT_RECIPIENT_NAME if target == DEFAULT_RECIPIENT_ID else "")
    ).strip()
    target_type = (
        args.target_type
        or os.environ.get("NUVO_ARRIVAL_DIFF_TARGET_TYPE", "")
        or str(cfg.get("target_type") or "")
    ).strip()
    target_flag = _detect_target_flag(target, target_type)

    api_base = (args.api_base or os.environ.get("NUVO_SMT_PDA_URL", "") or str(cfg.get("api_base") or "")).strip()
    db_path = (args.db or os.environ.get("SMT_STATE_DB", "") or str(cfg.get("db_path") or "") or DEFAULT_DB_PATH).strip()
    output_dir = (args.output_dir or str(cfg.get("output_dir") or "") or _default_output_dir()).strip()
    dws_bin = _resolve_dws_bin(args.dws_bin or str(cfg.get("dws_bin") or ""))

    if api_base:
        summary, xlsx_bytes = _fetch_from_api(api_base, date_str=date_str, month=month)
        source = f"api:{api_base}"
    else:
        summary, xlsx_bytes = _fetch_from_store(db_path, date_str=date_str, month=month)
        source = f"sqlite:{db_path}"

    os.makedirs(output_dir, exist_ok=True)
    xlsx_path = os.path.join(output_dir, f"arrival_diff_{month}_{date_str}.xlsx")
    with open(xlsx_path, "wb") as fh:
        fh.write(xlsx_bytes)

    title, markdown = build_markdown_summary(summary, recipient_name=target_name)
    dws_exe = dws_bin or "dws"
    cmd_md = [
        dws_exe, "chat", "+messages-send",
        "--identity", "user",
        target_flag, target,
        "--title", title,
        "--markdown", markdown,
        "--idempotency-key", f"arrival-diff-{date_str}-{month}-md",
        "--wait-delivery",
        "--yes",
        "-f", "json",
    ]
    cmd_file = [
        dws_exe, "chat", "+messages-send",
        "--identity", "user",
        target_flag, target,
        "--file", f"./{os.path.basename(xlsx_path)}",
        "--idempotency-key", f"arrival-diff-{date_str}-{month}-xlsx",
        "--yes",
        "-f", "json",
    ]

    result: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "source": source,
        "date": date_str,
        "month": month,
        "target": target,
        "target_name": target_name,
        "target_flag": target_flag,
        "xlsx_path": xlsx_path,
        "xlsx_bytes": len(xlsx_bytes),
        "title": title,
        "summary": {k: v for k, v in summary.items() if k not in ("today_rows", "month_rows")},
        "markdown": markdown,
        "dws_bin": dws_bin,
        "dws_commands": [cmd_md, cmd_file],
    }

    if args.skip_empty and int(summary.get("today_count") or 0) == 0 and int(summary.get("month_count") or 0) == 0:
        result["skipped"] = True
        result["reason"] = "no_discrepancies"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if not dws_bin:
        result["ok"] = False
        result["error"] = "未找到 dws 可执行文件，请设置 NUVO_DWS_BIN 或确保 dws 在 PATH 中"
        print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    try:
        md_resp = _send_via_dws(cmd_md)
        file_resp = _send_via_dws(cmd_file, cwd=output_dir)
        result["sent"] = True
        result["md_response"] = md_resp
        result["file_response"] = file_resp
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        result["ok"] = False
        result["sent"] = False
        result["error"] = str(exc)
        print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
