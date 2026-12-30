#!/usr/bin/env python3
"""Daily 09:00 SMT arrival discrepancy report & DingTalk push script.

Summarizes today's and month-to-date arrival discrepancies (`short_over` / `no_po`)
from `smt.sqlite3` (or the live PDA HTTP API), exports the 10-column Excel sheet
matching `2026年Nuvo到货差异表.xlsx`, and sends both a Markdown summary and the
`.xlsx` attachment.

Defaults to the NuVo enterprise robot OpenAPI (`--transport robot`, sending as
the AI assistant rather than a personal user account) and resolves recipients
from `iqc-notify-targets.json` (Zhao Liyan + purchasing department members).
Legacy `--transport dws` mode is retained for compatibility.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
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
DEFAULT_PILOT_ENV_FILE = r"D:\work\erp-pilot\pilot-env.json" if sys.platform == "win32" else ""
DEFAULT_TARGETS_FILE = r"D:\work\erp-state\iqc-notify-targets.json" if sys.platform == "win32" else ""

DINGTALK_TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"
DINGTALK_MEDIA_UPLOAD_URL = "https://oapi.dingtalk.com/media/upload"
DINGTALK_ROBOT_DM_URL = "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend"
DINGTALK_ROBOT_GROUP_URL = "https://api.dingtalk.com/v1.0/robot/groupMessages/send"

_TOKEN_QS_RE = re.compile(r"(access_token=)[^&\s\"']+")


def _redact_secret_url(text: str) -> str:
    return _TOKEN_QS_RE.sub(r"\1***", str(text or ""))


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


def _load_robot_creds(pilot_env_file: str) -> tuple[str, str]:
    cid = os.environ.get("DWS_CLIENT_ID", "").strip()
    csec = os.environ.get("DWS_CLIENT_SECRET", "").strip()
    if cid and csec:
        return cid, csec
    env_path = (pilot_env_file or "").strip()
    if env_path and os.path.isfile(env_path):
        with open(env_path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return (
                cid or str(data.get("DWS_CLIENT_ID") or "").strip(),
                csec or str(data.get("DWS_CLIENT_SECRET") or "").strip(),
            )
    return cid, csec


def _normalize_recipient(entry: Any, *, default_name: str = "", default_dept: str = "") -> dict[str, str] | None:
    if isinstance(entry, str):
        uid = entry.strip()
        if not uid:
            return None
        name = default_name or (DEFAULT_RECIPIENT_NAME if uid == DEFAULT_RECIPIENT_ID else "")
        dept = default_dept or ("仓库" if uid == DEFAULT_RECIPIENT_ID else "")
        return {"userId": uid, "name": name, "dept": dept}
    if isinstance(entry, dict):
        uid = str(entry.get("userId") or entry.get("id") or entry.get("openConversationId") or "").strip()
        if not uid:
            return None
        name = str(entry.get("name") or default_name or (DEFAULT_RECIPIENT_NAME if uid == DEFAULT_RECIPIENT_ID else "")).strip()
        dept = str(entry.get("dept") or default_dept or "").strip()
        return {"userId": uid, "name": name, "dept": dept}
    return None


def _dedup_recipients(entries: list[dict[str, str]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in entries:
        uid = str(item.get("userId") or "").strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        out.append({"userId": uid, "name": str(item.get("name") or "").strip(), "dept": str(item.get("dept") or "").strip()})
    return out


def _resolve_recipients(args: argparse.Namespace, cfg: dict[str, Any], targets_file: str) -> list[dict[str, str]]:
    # Priority 1: explicit override (prevents directed tests or targeted runs from fanning out)
    explicit_raw = (args.target or os.environ.get("NUVO_ARRIVAL_DIFF_TARGET", "")).strip()
    if explicit_raw:
        explicit_name = (args.target_name or os.environ.get("NUVO_ARRIVAL_DIFF_TARGET_NAME", "")).strip()
        parts = [p.strip() for p in explicit_raw.split(",") if p.strip()]
        entries: list[dict[str, str]] = []
        for uid in parts:
            nm = explicit_name if len(parts) == 1 else ""
            item = _normalize_recipient(uid, default_name=nm)
            if item:
                entries.append(item)
        return _dedup_recipients(entries)

    cfg_list = cfg.get("recipients")
    if isinstance(cfg_list, list) and cfg_list:
        parsed = [x for x in (_normalize_recipient(e) for e in cfg_list) if x]
        if parsed:
            return _dedup_recipients(parsed)

    cfg_single = str(cfg.get("recipient_id") or "").strip()
    if cfg_single:
        cfg_name = str(cfg.get("recipient_name") or "").strip()
        item = _normalize_recipient(cfg_single, default_name=cfg_name)
        if item:
            return [item]

    # Priority 2: production targets file (`iqc-notify-targets.json`)
    t_path = (targets_file or "").strip()
    if t_path and os.path.isfile(t_path):
        with open(t_path, encoding="utf-8-sig") as fh:
            t_data = json.load(fh)
        if isinstance(t_data, dict):
            override = t_data.get("arrival_diff_recipients")
            if isinstance(override, list) and override:
                parsed = [x for x in (_normalize_recipient(e) for e in override) if x]
                if parsed:
                    return _dedup_recipients(parsed)
            assembled: list[dict[str, str]] = [
                {"userId": DEFAULT_RECIPIENT_ID, "name": DEFAULT_RECIPIENT_NAME, "dept": "仓库"}
            ]
            buyer_dir = t_data.get("buyer_directory")
            if isinstance(buyer_dir, dict):
                for key, val in buyer_dir.items():
                    if isinstance(val, dict) and str(val.get("dept") or "").strip() == "采购部":
                        item = _normalize_recipient(val, default_name=str(key).strip(), default_dept="采购部")
                        if item:
                            assembled.append(item)
            rec_list = t_data.get("recipients")
            if isinstance(rec_list, list):
                for val in rec_list:
                    if isinstance(val, dict) and str(val.get("dept") or "").strip() == "采购部":
                        item = _normalize_recipient(val, default_dept="采购部")
                        if item:
                            assembled.append(item)
            return _dedup_recipients(assembled)

    # Priority 3: offline/unit fallback
    return [{"userId": DEFAULT_RECIPIENT_ID, "name": DEFAULT_RECIPIENT_NAME, "dept": "仓库"}]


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


def build_markdown_summary(
    summary: dict[str, Any],
    *,
    recipient_name: str = "",
    recipient_count: int = 1,
) -> tuple[str, str]:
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

    if recipient_count > 1:
        lines.append(f"\n> 附件为 **{month}** 全量 10 列 Excel 到货差异明细表，请仓库与采购部相关同事查收并在 PDA 异常台账及时补录「采购员 / 后续订单 / 处理意见」。")
    elif recipient_name:
        lines.append(f"\n> 附件为 **{month}** 全量 10 列 Excel 到货差异明细表，请 {recipient_name} 查收并在 PDA 异常台账及时补录「采购员 / 后续订单 / 处理意见」。")
    else:
        lines.append(f"\n> 附件为 **{month}** 全量 10 列 Excel 到货差异明细表，请在 PDA 异常台账及时补录「采购员 / 后续订单 / 处理意见」。")
    return title, "\n".join(lines)


def _robot_get_token(cid: str, csec: str, *, timeout_s: float = 15.0) -> str:
    req = urllib.request.Request(
        DINGTALK_TOKEN_URL,
        data=json.dumps({"appKey": cid, "appSecret": csec}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(_redact_secret_url(f"钉钉取 token 失败 HTTP {exc.code}: {err_body}")) from exc
    except Exception as exc:
        raise RuntimeError(_redact_secret_url(f"钉钉取 token 失败: {exc}")) from exc
    tok = str(data.get("accessToken") or "").strip() if isinstance(data, dict) else ""
    if not tok:
        raise RuntimeError(_redact_secret_url(f"钉钉 accessToken 缺失: {data}"))
    return tok


def _robot_upload_file(token: str, file_path: str, *, timeout_s: float = 60.0) -> str:
    p = Path(file_path)
    name = re.sub(r'[\r\n"]', "_", p.name)
    data = p.read_bytes()
    boundary = "----NuVoArrivalDiff" + uuid.uuid4().hex
    content_type = mimetypes.guess_type(name)[0] or "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    body = b"".join([
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="media"; filename="{name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode(),
        data,
        f"\r\n--{boundary}--\r\n".encode("ascii"),
    ])
    url = f"{DINGTALK_MEDIA_UPLOAD_URL}?access_token={urllib.parse.quote(token, safe='')}&type=file"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(_redact_secret_url(f"钉钉 media/upload 失败 HTTP {exc.code}: {err_body}")) from exc
    except Exception as exc:
        raise RuntimeError(_redact_secret_url(f"钉钉 media/upload 失败: {exc}")) from exc
    payload = json.loads(raw) if raw else {}
    media_id = str(payload.get("media_id") or "").strip() if isinstance(payload, dict) else ""
    if not media_id:
        raise RuntimeError(_redact_secret_url(f"钉钉 media_id 缺失: {payload}"))
    return media_id


def _robot_send_dm_batch(
    token: str,
    robot_code: str,
    user_ids: list[str],
    msg_key: str,
    msg_param: dict[str, Any],
    *,
    timeout_s: float = 15.0,
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for i in range(0, len(user_ids), 20):
        chunk = user_ids[i:i + 20]
        body = {
            "robotCode": robot_code,
            "userIds": chunk,
            "msgKey": msg_key,
            "msgParam": json.dumps(msg_param, ensure_ascii=False),
        }
        req = urllib.request.Request(
            DINGTALK_ROBOT_DM_URL,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-acs-dingtalk-access-token": token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(_redact_secret_url(f"机器人单聊发送失败 ({msg_key}) HTTP {exc.code}: {err_body}")) from exc
        except Exception as exc:
            raise RuntimeError(_redact_secret_url(f"机器人单聊发送失败 ({msg_key}): {exc}")) from exc
        pqk = str(resp_data.get("processQueryKey") or "").strip() if isinstance(resp_data, dict) else ""
        if not pqk:
            raise RuntimeError(_redact_secret_url(f"机器人单聊发送缺少 processQueryKey ({msg_key}): {resp_data}"))
        invalid = list(resp_data.get("invalidStaffIdList") or [])
        chunks.append({"userIds": chunk, "processQueryKey": pqk, "invalidStaffIdList": invalid})
    return chunks


def _robot_send_group(
    token: str,
    robot_code: str,
    open_cid: str,
    msg_key: str,
    msg_param: dict[str, Any],
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    body = {
        "robotCode": robot_code,
        "openConversationId": open_cid,
        "msgKey": msg_key,
        "msgParam": json.dumps(msg_param, ensure_ascii=False),
    }
    req = urllib.request.Request(
        DINGTALK_ROBOT_GROUP_URL,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-acs-dingtalk-access-token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(_redact_secret_url(f"机器人群发失败 ({msg_key}, {open_cid}) HTTP {exc.code}: {err_body}")) from exc
    except Exception as exc:
        raise RuntimeError(_redact_secret_url(f"机器人群发失败 ({msg_key}, {open_cid}): {exc}")) from exc
    pqk = str(resp_data.get("processQueryKey") or "").strip() if isinstance(resp_data, dict) else ""
    if not pqk:
        raise RuntimeError(_redact_secret_url(f"机器人群发缺少 processQueryKey ({msg_key}, {open_cid}): {resp_data}"))
    return {"openConversationId": open_cid, "processQueryKey": pqk}


def _send_via_robot(
    cid: str,
    csec: str,
    recipients: list[dict[str, str]],
    title: str,
    markdown: str,
    xlsx_path: str,
) -> dict[str, Any]:
    if not recipients:
        raise RuntimeError("机器人发送接收人列表为空")
    dm_ids = [r["userId"] for r in recipients if not r["userId"].startswith("cid")]
    group_ids = [r["userId"] for r in recipients if r["userId"].startswith("cid")]

    token = _robot_get_token(cid, csec)
    media_id = _robot_upload_file(token, xlsx_path)
    file_name = re.sub(r'[\r\n"]', "_", os.path.basename(xlsx_path))
    md_param = {"title": title, "text": markdown}
    file_param = {"mediaId": media_id, "fileName": file_name, "fileType": "xlsx"}

    dm_md_chunks: list[dict[str, Any]] = []
    dm_file_chunks: list[dict[str, Any]] = []
    invalid_all: set[str] = set()
    if dm_ids:
        dm_md_chunks = _robot_send_dm_batch(token, cid, dm_ids, "sampleMarkdown", md_param)
        dm_file_chunks = _robot_send_dm_batch(token, cid, dm_ids, "sampleFile", file_param)
        for ch in dm_md_chunks + dm_file_chunks:
            for bad in ch.get("invalidStaffIdList") or []:
                invalid_all.add(str(bad))

    group_md_res: list[dict[str, Any]] = []
    group_file_res: list[dict[str, Any]] = []
    for gid in group_ids:
        group_md_res.append(_robot_send_group(token, cid, gid, "sampleMarkdown", md_param))
        group_file_res.append(_robot_send_group(token, cid, gid, "sampleFile", file_param))

    valid_dm_count = len([u for u in dm_ids if u not in invalid_all])
    if dm_ids and valid_dm_count == 0 and not group_ids:
        raise RuntimeError(f"机器人单聊接收人全部无效: {sorted(invalid_all)}")

    return {
        "ok": True,
        "media_id": media_id,
        "dm_recipient_count": len(dm_ids),
        "valid_dm_count": valid_dm_count,
        "invalid_staff_ids": sorted(invalid_all),
        "group_count": len(group_ids),
        "dm_md": dm_md_chunks,
        "dm_file": dm_file_chunks,
        "group_md": group_md_res,
        "group_file": group_file_res,
    }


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
    ap = argparse.ArgumentParser(description="Daily SMT arrival discrepancy push via NuVo robot or DingTalk dws")
    ap.add_argument("--config", default=os.environ.get("NUVO_ARRIVAL_DIFF_CONFIG", ""), help="Optional JSON config file")
    ap.add_argument("--transport", default="", choices=["", "robot", "dws"], help="Send transport (default: robot)")
    ap.add_argument("--pilot-env", default="", help="Path to pilot-env.json holding DWS_CLIENT_ID/SECRET")
    ap.add_argument("--targets-file", default="", help="Path to iqc-notify-targets.json")
    ap.add_argument("--db", default="", help="SQLite path (overrides SMT_STATE_DB)")
    ap.add_argument("--api-base", default="", help="PDA HTTP base URL, e.g. http://127.0.0.1:8860")
    ap.add_argument("--date", default="", help="Report date YYYY-MM-DD (default: today)")
    ap.add_argument("--month", default="", help="Report month YYYY-MM (default: date[:7])")
    ap.add_argument("--target", default="", help="Explicit recipient ID(s), comma-separated")
    ap.add_argument("--target-name", default="", help="Explicit single recipient display name")
    ap.add_argument("--target-type", default="", choices=["", "open_dingtalk_id", "user", "conversation"])
    ap.add_argument("--dws-bin", default="", help="Path to dws binary (overrides NUVO_DWS_BIN)")
    ap.add_argument("--output-dir", default="", help="Directory for generated .xlsx file")
    ap.add_argument("--skip-empty", action="store_true", help="Skip sending when both today_count and month_count are 0")
    ap.add_argument("--skip-no-new", action="store_true", help="Skip sending when today_count is 0 (no new discrepancies today)")
    ap.add_argument("--dry-run", action="store_true", help="Generate xlsx & summary without sending")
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

    transport = (
        args.transport
        or os.environ.get("NUVO_ARRIVAL_DIFF_TRANSPORT", "")
        or str(cfg.get("transport") or "")
        or "robot"
    ).strip().lower()
    if transport not in ("robot", "dws"):
        print(json.dumps({"ok": False, "error": f"不支持的 transport: {transport}"}, ensure_ascii=False), file=sys.stderr)
        return 2

    pilot_env_file = (
        args.pilot_env
        or os.environ.get("NUVO_PILOT_ENV_FILE", "")
        or str(cfg.get("pilot_env_file") or "")
        or DEFAULT_PILOT_ENV_FILE
    ).strip()
    targets_file = (
        args.targets_file
        or os.environ.get("SMT_NOTIFY_TARGETS_FILE", "")
        or str(cfg.get("targets_file") or "")
        or DEFAULT_TARGETS_FILE
    ).strip()

    recipients = _resolve_recipients(args, cfg, targets_file)
    target = ",".join(r["userId"] for r in recipients)
    target_name = recipients[0]["name"] if len(recipients) == 1 else ",".join(r["name"] or r["userId"] for r in recipients)
    target_type = (
        args.target_type
        or os.environ.get("NUVO_ARRIVAL_DIFF_TARGET_TYPE", "")
        or str(cfg.get("target_type") or "")
    ).strip()
    target_flag = _detect_target_flag(recipients[0]["userId"] if recipients else "", target_type)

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

    title, markdown = build_markdown_summary(
        summary,
        recipient_name=target_name if len(recipients) == 1 else "",
        recipient_count=len(recipients),
    )

    result: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "transport": transport,
        "source": source,
        "date": date_str,
        "month": month,
        "recipients": recipients,
        "target": target,
        "target_name": target_name,
        "target_flag": target_flag,
        "xlsx_path": xlsx_path,
        "xlsx_bytes": len(xlsx_bytes),
        "title": title,
        "summary": {k: v for k, v in summary.items() if k not in ("today_rows", "month_rows")},
        "markdown": markdown,
    }

    dws_commands: list[tuple[list[str], list[str]]] = []
    if transport == "dws":
        dws_exe = dws_bin or "dws"
        all_cmds: list[list[str]] = []
        for idx, rec in enumerate(recipients):
            r_id = rec["userId"]
            r_flag = _detect_target_flag(r_id, target_type if len(recipients) == 1 else "")
            key_suffix = "" if idx == 0 else f"-{idx + 1}"
            cmd_md = [
                dws_exe, "chat", "+messages-send",
                "--identity", "user",
                r_flag, r_id,
                "--title", title,
                "--markdown", markdown,
                "--idempotency-key", f"arrival-diff-{date_str}-{month}-md{key_suffix}",
                "--wait-delivery",
                "--yes",
                "-f", "json",
            ]
            cmd_file = [
                dws_exe, "chat", "+messages-send",
                "--identity", "user",
                r_flag, r_id,
                "--file", f"./{os.path.basename(xlsx_path)}",
                "--idempotency-key", f"arrival-diff-{date_str}-{month}-xlsx{key_suffix}",
                "--yes",
                "-f", "json",
            ]
            dws_commands.append((cmd_md, cmd_file))
            all_cmds.extend([cmd_md, cmd_file])
        result["dws_bin"] = dws_bin
        result["dws_commands"] = all_cmds

    if args.skip_empty and int(summary.get("today_count") or 0) == 0 and int(summary.get("month_count") or 0) == 0:
        result["skipped"] = True
        result["reason"] = "no_discrepancies"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.skip_no_new and int(summary.get("today_count") or 0) == 0:
        result["skipped"] = True
        result["reason"] = "no_new_discrepancies"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if transport == "robot":
        cid, csec = _load_robot_creds(pilot_env_file)
        if not cid or not csec:
            result["ok"] = False
            result["sent"] = False
            result["error"] = "缺少机器人凭据 DWS_CLIENT_ID / DWS_CLIENT_SECRET"
            print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        try:
            robot_resp = _send_via_robot(cid, csec, recipients, title, markdown, xlsx_path)
            result["sent"] = True
            result["robot_response"] = robot_resp
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            result["ok"] = False
            result["sent"] = False
            result["error"] = _redact_secret_url(str(exc))
            print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1

    if not dws_bin:
        result["ok"] = False
        result["error"] = "未找到 dws 可执行文件，请设置 NUVO_DWS_BIN 或确保 dws 在 PATH 中"
        print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    try:
        md_resps: list[dict[str, Any]] = []
        file_resps: list[dict[str, Any]] = []
        for cmd_md, cmd_file in dws_commands:
            md_resps.append(_send_via_dws(cmd_md))
            file_resps.append(_send_via_dws(cmd_file, cwd=output_dir))
        result["sent"] = True
        result["md_response"] = md_resps[0] if len(md_resps) == 1 else md_resps
        result["file_response"] = file_resps[0] if len(file_resps) == 1 else file_resps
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
