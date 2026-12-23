#!/usr/bin/env python3
"""Read-only DingTalk OA voucher renderer (`oa_payment_voucher_render`).

Fetches an approved/in-progress OA payment request (`用款申请`), reimbursement
(`报销`), or material issue (`领料出库`) by `procInstId` using the host's `dws`
CLI session, enforces fail-closed DM-only + processCode allowlist + participant
access control, and renders an A4 portrait `用款申请单`, `费用报销单`, or
`领料单` PDF plus a 150dpi PNG preview under an allowed print export directory.
No handwritten signature images are embedded.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import AdapterError, require_dm_only, run_exec_cli  # noqa: E402

SERVICE_NAME = "oa_voucher"
TOOL_NAME = "oa_payment_voucher_render"
LOCK_NAME = "oa_voucher"

DEFAULT_DWS_BIN = "dws"
DEFAULT_EDGE_BIN = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
PAYMENT_PROCESS_CODE = "PROC-BDCED8E0-28F9-4B75-9AFA-82B6D7C4B59E"
REIMBURSEMENT_PROCESS_CODE = "PROC-EF6YCS6WO2-YRG623TSO3NA36GI5NRP1-U7P1SGII-M3"
MATERIAL_ISSUE_PROCESS_CODE = "PROC-EF6YCS6WO2-YRG623TSO3NA36GI5NRP1-L9P1SGII-P3"
DEFAULT_PROCESS_CODES = (
    PAYMENT_PROCESS_CODE,
    REIMBURSEMENT_PROCESS_CODE,
    MATERIAL_ISSUE_PROCESS_CODE,
)
DEFAULT_ADMIN_PRINCIPALS = frozenset({"owner", "MALL", "MATZ"})
DEFAULT_EXPORT_DIR = r"D:\work\sksoft-erp\exports\oa-vouchers"
DEFAULT_USER_CACHE_FILE = r"D:\work\erp-state\oa-user-name-cache.json"
USER_CACHE_TTL_SECONDS = 86400.0

_PROC_INST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TZ_SH = timezone(timedelta(hours=8))

DwsRunner = Callable[[list[str], float], tuple[int, str, str]]


def _dws_bin() -> str:
    explicit = (os.environ.get("NUVO_DWS_BIN") or "").strip()
    if explicit:
        return explicit
    return shutil.which("dws") or DEFAULT_DWS_BIN


def _edge_bin() -> str:
    return (os.environ.get("NUVO_EDGE_BIN") or DEFAULT_EDGE_BIN).strip() or DEFAULT_EDGE_BIN


def _allowed_process_codes() -> frozenset[str]:
    raw = os.environ.get("NUVO_OA_VOUCHER_PROCESS_CODES")
    if raw is None or not raw.strip():
        return frozenset(DEFAULT_PROCESS_CODES)
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _admin_principals() -> frozenset[str]:
    raw = os.environ.get("NUVO_OA_VOUCHER_ADMIN_PRINCIPALS")
    if raw is None or not raw.strip():
        return DEFAULT_ADMIN_PRINCIPALS
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _export_root() -> Path:
    raw = (os.environ.get("NUVO_OA_VOUCHER_EXPORT_DIR") or DEFAULT_EXPORT_DIR).strip()
    return Path(raw or DEFAULT_EXPORT_DIR)


def _user_cache_file() -> Path:
    raw = (os.environ.get("NUVO_OA_USER_CACHE_FILE") or DEFAULT_USER_CACHE_FILE).strip()
    return Path(raw or DEFAULT_USER_CACHE_FILE)


def _load_user_name_cache(path: Path, now: float) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    valid: dict[str, dict[str, Any]] = {}
    for uid, entry in raw.items():
        if not isinstance(uid, str) or not uid.strip() or not isinstance(entry, dict):
            continue
        name = entry.get("name")
        ts = entry.get("ts")
        if (
            not isinstance(name, str)
            or not name.strip()
            or isinstance(ts, bool)
            or not isinstance(ts, (int, float))
            or not math.isfinite(ts)
        ):
            continue
        age = now - float(ts)
        if 0.0 <= age < USER_CACHE_TTL_SECONDS:
            valid[uid.strip()] = {"name": name.strip(), "ts": float(ts)}
    return valid


def _save_user_name_cache(path: Path, entries: dict[str, dict[str, Any]], now: float) -> None:
    fresh = {
        uid: rec
        for uid, rec in entries.items()
        if 0.0 <= (now - float(rec["ts"])) < USER_CACHE_TTL_SECONDS
    }
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_str = tempfile.mkstemp(
            prefix=".oa_user_cache_",
            suffix=".tmp",
            dir=str(path.parent),
        )
        tmp_path = Path(tmp_str)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(fresh, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.flush()
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _safe_segment(raw: str, fallback: str = "item") -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", str(raw or "").strip()).strip("._-")
    return cleaned[:64] or fallback


def _extract_caller_uid(caller: dict[str, Any]) -> str:
    raw = str(caller.get("contact_id") or "").strip()
    if not raw:
        accounts = caller.get("accounts")
        if isinstance(accounts, dict):
            raw = str(accounts.get("dws") or "").strip()
    if not raw:
        raise AdapterError("CALLER_REQUIRED", "无法识别当前提问人身份，拒绝读取审批单。")
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        if prefix.strip().lower() != "dws":
            raise AdapterError("CHANNEL_MISMATCH", "调用者渠道前缀不匹配（期望 dws）。")
        raw = rest.strip()
    if not raw:
        raise AdapterError("CALLER_REQUIRED", "无法识别当前提问人身份，拒绝读取审批单。")
    return raw


def _default_dws_runner(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        shell=False,
        check=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _run_dws_json(args: list[str], *, runner: DwsRunner, timeout_s: float = 20.0) -> dict[str, Any]:
    cmd = [_dws_bin(), *args, "--format", "json"]
    try:
        rc, out, err = runner(cmd, timeout_s)
    except OSError as exc:
        raise AdapterError("DWS_EXEC_FAILED", f"调用 dws 失败：{exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AdapterError("DWS_TIMEOUT", "读取钉钉审批接口超时，请稍后重试。") from exc
    if rc != 0:
        detail = (err or out or f"exit {rc}").strip()[:300]
        raise AdapterError("DWS_CALL_FAILED", f"钉钉接口调用失败：{detail}")
    try:
        parsed = json.loads(out or "{}")
    except json.JSONDecodeError as exc:
        raise AdapterError("DWS_BAD_JSON", f"钉钉接口返回异常 JSON：{exc}") from exc
    if not isinstance(parsed, dict):
        raise AdapterError("DWS_BAD_JSON", "钉钉接口返回非对象结构。")
    return parsed


def _fetch_oa_detail(proc_inst_id: str, *, runner: DwsRunner) -> dict[str, Any]:
    payload = _run_dws_json(
        ["oa", "approval", "detail", "--instance-id", proc_inst_id],
        runner=runner,
        timeout_s=20.0,
    )
    result = payload.get("result")
    if not isinstance(result, dict):
        err_msg = str(payload.get("errorMessage") or payload.get("errmsg") or "未返回审批单详情")
        raise AdapterError("OA_DETAIL_NOT_FOUND", f"未查询到审批单：{err_msg}")
    return result


def _make_name_resolver(
    runner: DwsRunner,
    *,
    cache_path: Path | None = None,
    now_fn: Callable[[], float] | None = None,
) -> Callable[[str], str]:
    clock = now_fn or time.time
    target_path = cache_path if cache_path is not None else _user_cache_file()
    disk_cache = _load_user_name_cache(target_path, clock())
    mem_cache: dict[str, str] = {uid: rec["name"] for uid, rec in disk_cache.items()}

    def _resolve(uid: str) -> str:
        key = str(uid or "").strip()
        if not key:
            return ""
        if key in mem_cache:
            return mem_cache[key]
        name = ""
        try:
            payload = _run_dws_json(
                ["contact", "user", "get", "--user-id", key],
                runner=runner,
                timeout_s=12.0,
            )
            res = payload.get("result")
            if isinstance(res, list) and res and isinstance(res[0], dict):
                emp = res[0].get("orgEmployeeModel")
                if isinstance(emp, dict):
                    cand = str(emp.get("orgUserName") or "").strip()
                    if cand and not (cand == key and key.isdigit()):
                        name = cand
        except AdapterError as exc:
            raise AdapterError(
                "USER_NAME_UNRESOLVED",
                f"无法解析钉钉用户姓名（uid={key}）：{exc.message}",
            ) from exc
        if not name:
            raise AdapterError(
                "USER_NAME_UNRESOLVED",
                f"无法解析钉钉用户姓名（uid={key}），拒绝将数字 UID 写入正式凭证。",
            )
        mem_cache[key] = name
        now = clock()
        disk_cache[key] = {"name": name, "ts": now}
        _save_user_name_cache(target_path, disk_cache, now)
        return name

    return _resolve


def _collect_participants(detail: dict[str, Any]) -> set[str]:
    users: set[str] = set()
    for k in ("originatorUserid", "originatorUserId"):
        v = str(detail.get(k) or "").strip()
        if v:
            users.add(v)
    for cc in detail.get("ccUserIds") or ():
        v = str(cc or "").strip()
        if v:
            users.add(v)
    for task in detail.get("tasks") or ():
        if isinstance(task, dict):
            v = str(task.get("userId") or "").strip()
            if v:
                users.add(v)
    for op in detail.get("operationRecords") or ():
        if isinstance(op, dict):
            v = str(op.get("userId") or "").strip()
            if v:
                users.add(v)
    return users


def _format_ts(ms_val: Any, *, date_only: bool = False) -> str:
    if ms_val is None or ms_val == "":
        return ""
    try:
        ms = int(ms_val)
    except (TypeError, ValueError):
        return str(ms_val).strip()
    dt = datetime.fromtimestamp(ms / 1000.0, tz=_TZ_SH)
    return dt.strftime("%Y-%m-%d" if date_only else "%Y-%m-%d %H:%M")


def _amount_to_chinese_upper(value: Decimal) -> str:
    digits = "零壹贰叁肆伍陆柒捌玖"
    units = ["", "拾", "佰", "仟"]
    big_units = ["", "万", "亿", "兆"]
    q = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    neg = q < 0
    if neg:
        q = -q
    total_fen = int((q * 100).to_integral_value(rounding=ROUND_HALF_UP))
    yuan, fen = divmod(total_fen, 100)
    jiao, fen_rem = divmod(fen, 10)
    parts: list[str] = []
    if yuan == 0:
        parts.append("零元")
    else:
        groups: list[int] = []
        tmp = yuan
        while tmp > 0:
            groups.append(tmp % 10000)
            tmp //= 10000
        seg_texts: list[str] = []
        need_zero = False
        for idx in range(len(groups) - 1, -1, -1):
            g = groups[idx]
            if g == 0:
                if seg_texts:
                    need_zero = True
                continue
            if need_zero or (seg_texts and g < 1000):
                seg_texts.append("零")
            need_zero = False
            s = ""
            zero_flag = False
            for pos in range(3, -1, -1):
                d = (g // (10**pos)) % 10
                if d == 0:
                    if s:
                        zero_flag = True
                else:
                    if zero_flag:
                        s += "零"
                        zero_flag = False
                    s += digits[d] + units[pos]
            seg_texts.append(s + big_units[idx])
        parts.append("".join(seg_texts) + "元")
    if jiao == 0 and fen_rem == 0:
        parts.append("整")
    else:
        if jiao > 0:
            parts.append(digits[jiao] + "角")
        elif fen_rem > 0 and yuan > 0:
            parts.append("零")
        if fen_rem > 0:
            parts.append(digits[fen_rem] + "分")
    return ("负" if neg else "") + "".join(parts)


def _format_amount(raw_val: Any, ext_raw: Any) -> tuple[str, str]:
    text = str(raw_val or "").strip().replace(",", "")
    dec: Decimal | None = None
    if text:
        try:
            dec = Decimal(text).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            dec = None
    formatted = f"{dec:,.2f}" if dec is not None else str(raw_val or "").strip()
    upper = ""
    if isinstance(ext_raw, str) and ext_raw.strip().startswith("{"):
        try:
            ext = json.loads(ext_raw)
            if isinstance(ext, dict):
                upper = str(ext.get("upper") or "").strip()
        except json.JSONDecodeError:
            upper = ""
    elif isinstance(ext_raw, dict):
        upper = str(ext_raw.get("upper") or "").strip()
    if not upper and dec is not None:
        upper = _amount_to_chinese_upper(dec)
    return formatted, upper


_OP_STATUS_LABELS = {
    "AGREE": "已同意",
    "REFUSE": "已拒绝",
    "REDIRECT": "已转交",
    "NONE": "已处理",
}


def _dedup_execute_ops(detail: dict[str, Any]) -> list[dict[str, Any]]:
    raw_ops = [
        op
        for op in (detail.get("operationRecords") or ())
        if isinstance(op, dict)
        and str(op.get("type") or "").strip() in ("EXECUTE_TASK_NORMAL", "EXECUTE_TASK_AUTO")
        and str(op.get("userId") or "").strip()
    ]
    raw_ops.sort(key=lambda op: int(op.get("date") or 0))
    # Deduplicate trailing EXECUTE_TASK_AUTO emitted milliseconds after EXECUTE_TASK_NORMAL
    ops: list[dict[str, Any]] = []
    for op in raw_ops:
        op_type = str(op.get("type") or "").strip()
        uid = str(op.get("userId") or "").strip()
        res = str(op.get("result") or "").strip().upper()
        ts = int(op.get("date") or 0)
        if ops and op_type == "EXECUTE_TASK_AUTO":
            prev = ops[-1]
            if (
                str(prev.get("type") or "").strip() == "EXECUTE_TASK_NORMAL"
                and str(prev.get("userId") or "").strip() == uid
                and str(prev.get("result") or "").strip().upper() == res
                and abs(ts - int(prev.get("date") or 0)) <= 5000
            ):
                continue
        ops.append(op)
    return ops


def _format_approval_entry(op: dict[str, Any], resolve_name: Callable[[str], str]) -> dict[str, str]:
    res = str(op.get("result") or "").strip().upper()
    status_label = _OP_STATUS_LABELS.get(res, res or "已处理")
    name = resolve_name(str(op.get("userId") or ""))
    dt_str = _format_ts(op.get("date"), date_only=False)
    remark = str(op.get("remark") or "").strip()
    meta = f"{dt_str} · {remark}" if (dt_str and remark) else (dt_str or remark)
    return {"status": status_label, "name": name, "meta": meta}


def _extract_routed_approval_slots(
    detail: dict[str, Any],
    resolve_name: Callable[[str], str],
    slot_matchers: tuple[Callable[[str], bool], ...],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    slots: list[list[dict[str, str]]] = [[] for _ in slot_matchers]
    extra_approvals: list[dict[str, str]] = []
    for op in _dedup_execute_ops(detail):
        show_name = str(op.get("showName") or "").strip()
        entry = _format_approval_entry(op, resolve_name)
        placed = False
        for idx, matcher in enumerate(slot_matchers):
            if matcher(show_name):
                slots[idx].append(entry)
                placed = True
                break
        if not placed:
            extra_approvals.append({"role": show_name, **entry})

    rendered: list[dict[str, str]] = []
    for bucket in slots:
        if not bucket:
            rendered.append({"status": "", "name": "", "meta": ""})
        elif len(bucket) == 1:
            rendered.append(bucket[0])
        else:
            rendered.append(
                {
                    "status": bucket[-1]["status"],
                    "name": " / ".join(x["name"] for x in bucket if x["name"]),
                    "meta": bucket[-1]["meta"],
                }
            )
    return rendered, extra_approvals


def _extract_approval_slots(
    detail: dict[str, Any],
    resolve_name: Callable[[str], str],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    return _extract_routed_approval_slots(
        detail,
        resolve_name,
        (
            lambda sn: "部门主管" in sn or "直接主管" in sn,
            lambda sn: "财务主管" in sn or "会计主管" in sn,
            lambda sn: "总经理" in sn and "副总经理" not in sn,
        ),
    )


def extract_voucher_data(
    detail: dict[str, Any],
    resolve_name: Callable[[str], str],
) -> dict[str, Any]:
    fields: dict[str, dict[str, Any]] = {}
    for fv in detail.get("formValueVOS") or ():
        if not isinstance(fv, dict):
            continue
        name = str(fv.get("name") or "").strip()
        if name:
            fields[name] = fv

    def _val(key: str) -> str:
        fv = fields.get(key)
        return str(fv.get("value") or "").strip() if fv else ""

    apply_date = _val("申请日期") or _format_ts(detail.get("createTime"), date_only=True)
    amt_fv = fields.get("付款金额（元）") or fields.get("本次付款金额（元）") or {}
    amount_num, amount_upper = _format_amount(amt_fv.get("value"), amt_fv.get("extValue"))

    orig_uid = str(detail.get("originatorUserid") or detail.get("originatorUserId") or "").strip()
    applicant = resolve_name(orig_uid) if orig_uid else ""
    payee = _val("收款单位")
    purpose = _val("用款用途")
    slots, extra_approvals = _extract_approval_slots(detail, resolve_name)

    warnings: list[str] = []
    if not applicant:
        warnings.append("缺少申请人信息")
    if not payee:
        warnings.append("缺少收款单位")
    if _to_decimal(amt_fv.get("value")) is None:
        warnings.append("缺少或无法解析付款金额")
    if not purpose:
        warnings.append("缺少用款用途")

    return {
        "business_id": str(detail.get("businessId") or "").strip()
        or str(detail.get("processInstanceId") or "").strip(),
        "apply_date": apply_date,
        "dept": str(detail.get("originatorDeptName") or "").strip(),
        "applicant": applicant,
        "payee": payee,
        "account": _val("账号"),
        "bank": _val("开户银行"),
        "amount_num": amount_num,
        "amount_upper": amount_upper,
        "purpose": purpose,
        "status": str(detail.get("status") or "").strip(),
        "process_result": str(detail.get("processInstanceResult") or "").strip(),
        "slots": slots,
        "extra_approvals": extra_approvals,
        "warnings": warnings,
    }


def render_voucher_html(data: dict[str, Any]) -> str:
    esc = html.escape
    labels = ("部门主管", "会计主管", "总经理")
    sign_cells: list[str] = []
    for label, slot in zip(labels, data["slots"], strict=False):
        if slot.get("status") or slot.get("name"):
            meta_html = (
                f'<span class="meta">{esc(slot["meta"])}</span>' if slot.get("meta") else ""
            )
            inner = (
                f'<div class="agree">{esc(slot["status"])}'
                f'<span class="name">{esc(slot["name"])}</span>'
                f"{meta_html}</div>"
            )
        else:
            inner = ""
        sign_cells.append(f'<td class="slbl">{esc(label)}</td><td class="sval">{inner}</td>')

    extra_rows_html = ""
    extra_approvals = list(data.get("extra_approvals") or ())
    if extra_approvals:
        extra_items: list[str] = []
        for entry in extra_approvals:
            role = str(entry.get("role") or "").strip()
            role_html = f'<span class="role">{esc(role)}：</span>' if role else ""
            status = str(entry.get("status") or "").strip()
            name = str(entry.get("name") or "").strip()
            meta = str(entry.get("meta") or "").strip()
            meta_html = f'<span class="meta">{esc(meta)}</span>' if meta else ""
            extra_items.append(
                f'<span class="extra-approval">{role_html}{esc(status)}'
                f'<span class="name">{esc(name)}</span>{meta_html}</span>'
            )
        extra_rows_html = (
            '<tr><td class="slbl slbl-extra">其他审批</td>'
            f'<td colspan="5" class="sval-extra"><div class="extra-approvals">{"".join(extra_items)}</div></td></tr>'
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  @page {{ size: A4 portrait; margin: 12mm 8mm; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 0;
    font-family: "SimSun", "STSong", "Songti SC", "Microsoft YaHei", serif;
    color: #000;
    background: #fff;
  }}
  h1 {{
    text-align: center;
    font-size: 25pt;
    font-weight: 700;
    letter-spacing: 3px;
    margin: 4mm 0 4.5mm 0;
  }}
  table.main {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    font-size: 11pt;
  }}
  table.main td {{
    border: 1px solid #111;
    padding: 3.2mm 3mm;
    vertical-align: middle;
    word-break: break-all;
    line-height: 1.38;
  }}
  td.lbl {{ width: 15.5%; white-space: nowrap; }}
  td.val {{ width: 34.5%; }}
  td.sign-wrap {{
    padding: 0 !important;
    border: none !important;
  }}
  table.sign {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    font-size: 10.5pt;
    margin-top: -1px;
  }}
  table.sign td {{
    border: 1px solid #111;
    padding: 2.5mm 2.2mm;
    height: 18mm;
    vertical-align: middle;
    line-height: 1.32;
  }}
  td.slbl {{ width: 11.5%; white-space: nowrap; }}
  td.sval {{ width: 21.833%; }}
  .agree .name {{ font-weight: 600; margin-left: 4px; }}
  .agree .meta {{ display: block; font-size: 8.2pt; color: #444; margin-top: 1.2mm; }}
  td.slbl-extra {{ height: auto; min-height: 11mm; }}
  td.sval-extra {{ width: auto; height: auto; min-height: 11mm; padding: 2.2mm 2.6mm; }}
  .extra-approvals {{ display: flex; flex-wrap: wrap; gap: 1.5mm 5mm; }}
  .extra-approval .role {{ color: #333; }}
  .extra-approval .name {{ font-weight: 600; margin-left: 4px; }}
  .extra-approval .meta {{ font-size: 8.2pt; color: #444; margin-left: 4px; }}
  @media print {{
    thead {{ display: table-header-group; }}
    tr {{ break-inside: avoid; page-break-inside: avoid; }}
    table.sign {{ break-inside: avoid; page-break-inside: avoid; }}
  }}
</style>
</head>
<body>
  <h1>用款申请单</h1>
  <table class="main">
    <colgroup>
      <col style="width:15.5%" />
      <col style="width:34.5%" />
      <col style="width:15.5%" />
      <col style="width:34.5%" />
    </colgroup>
    <tr>
      <td class="lbl">审批编号</td>
      <td class="val">{esc(data["business_id"])}</td>
      <td class="lbl">申请时间</td>
      <td class="val">{esc(data["apply_date"])}</td>
    </tr>
    <tr>
      <td class="lbl">申请人部门</td>
      <td class="val">{esc(data["dept"])}</td>
      <td class="lbl">申请人</td>
      <td class="val">{esc(data["applicant"])}</td>
    </tr>
    <tr>
      <td class="lbl">收款单位</td>
      <td colspan="3">{esc(data["payee"])}</td>
    </tr>
    <tr>
      <td class="lbl">账号</td>
      <td class="val">{esc(data["account"])}</td>
      <td class="lbl">开户银行</td>
      <td class="val">{esc(data["bank"])}</td>
    </tr>
    <tr>
      <td class="lbl">付款金额（元）</td>
      <td class="val">{esc(data["amount_num"])}</td>
      <td colspan="2">{esc(data["amount_upper"])}</td>
    </tr>
    <tr>
      <td class="lbl">用款用途</td>
      <td colspan="3">{esc(data["purpose"])}</td>
    </tr>
    <tr>
      <td colspan="4" class="sign-wrap">
        <table class="sign">
          <tr>{"".join(sign_cells)}</tr>
          {extra_rows_html}
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _to_decimal(raw_val: Any) -> Decimal | None:
    text = str(raw_val or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


def extract_reimbursement_data(
    detail: dict[str, Any],
    resolve_name: Callable[[str], str],
) -> dict[str, Any]:
    fields: dict[str, dict[str, Any]] = {}
    for fv in detail.get("formValueVOS") or ():
        if not isinstance(fv, dict):
            continue
        name = str(fv.get("name") or "").strip()
        if name:
            fields[name] = fv
        fid = str(fv.get("id") or "").strip()
        if fid and fid not in fields:
            fields[fid] = fv

    table_fv = fields.get("报销明细") or fields.get("TableField-MINGXI") or {}
    rows: list[dict[str, str]] = []
    running_total = Decimal("0.00")
    has_numeric_row = False
    for raw_row in _parse_json_list(table_fv.get("value")):
        if not isinstance(raw_row, dict):
            continue
        content = ""
        amt_raw: Any = ""
        for cell in raw_row.get("rowValue") or ():
            if not isinstance(cell, dict):
                continue
            label = str(cell.get("label") or "").strip()
            key = str(cell.get("key") or "").strip()
            val = cell.get("value")
            if "金额" in label or key.startswith("MoneyField"):
                amt_raw = val
            elif "报销内容" in label or "内容" in label or key == "报销类别":
                content = str(val or "").strip()
        dec = _to_decimal(amt_raw)
        if dec is not None:
            running_total += dec
            has_numeric_row = True
            amt_str = f"{dec:,.2f}"
        else:
            amt_str = str(amt_raw or "").strip()
        if content or amt_str:
            rows.append({"content": content, "amount": amt_str})

    ext = _parse_json_dict(table_fv.get("extValue"))
    stat_list = ext.get("statValue") if isinstance(ext.get("statValue"), list) else []
    stat0 = stat_list[0] if stat_list and isinstance(stat_list[0], dict) else {}
    total_raw = stat0.get("num")
    if total_raw is None or str(total_raw).strip() == "":
        total_raw = str(running_total) if has_numeric_row else ""
    total_num, total_upper = _format_amount(total_raw, stat0)

    photo_count = len(_parse_json_list((fields.get("图片") or {}).get("value")))
    attach_count = len(_parse_json_list((fields.get("附件") or {}).get("value")))

    orig_uid = str(detail.get("originatorUserid") or detail.get("originatorUserId") or "").strip()
    applicant = resolve_name(orig_uid) if orig_uid else ""
    dept = str(detail.get("originatorDeptName") or "").strip()
    if not dept:
        dept = str((fields.get("报销部门") or fields.get("申请部门") or {}).get("value") or "").strip()
    slots, extra_approvals = _extract_approval_slots(detail, resolve_name)

    warnings: list[str] = []
    if not applicant:
        warnings.append("缺少报销人信息")
    if not rows:
        warnings.append("缺少或无法解析报销明细")
    if _to_decimal(total_raw) is None:
        warnings.append("缺少或无法解析报销总金额")

    return {
        "voucher_type": "reimbursement",
        "title": "费用报销单",
        "business_id": str(detail.get("businessId") or "").strip()
        or str(detail.get("processInstanceId") or "").strip(),
        "apply_date": _format_ts(detail.get("createTime"), date_only=True),
        "dept": dept,
        "applicant": applicant,
        "items": rows,
        "amount_num": total_num,
        "amount_upper": total_upper,
        "photo_count": photo_count,
        "attach_count": attach_count,
        "status": str(detail.get("status") or "").strip(),
        "process_result": str(detail.get("processInstanceResult") or "").strip(),
        "slots": slots,
        "extra_approvals": extra_approvals,
        "warnings": warnings,
    }


def render_reimbursement_html(data: dict[str, Any]) -> str:
    esc = html.escape
    slots = list(data.get("slots") or ())
    while len(slots) < 3:
        slots.append({})
    # Match sample PDF order: 主管签字 (slot 0) / 总经理签字 (slot 2) / 财务签字 (slot 1)
    sign_order = (
        ("主管签字", slots[0]),
        ("总经理签字", slots[2]),
        ("财务签字", slots[1]),
    )
    sign_cells: list[str] = []
    for label, slot in sign_order:
        name = str(slot.get("name") or "").strip()
        status = str(slot.get("status") or "").strip()
        if name and status:
            sig_text = f"{name}（{status}）"
        else:
            sig_text = name or status
        sig_html = f'<span class="sigval">{esc(sig_text)}</span>' if sig_text else ""
        sign_cells.append(f'<div class="sigitem"><span class="siglbl">{esc(label)}</span>{sig_html}</div>')

    extra_sign_html = ""
    extra_approvals = list(data.get("extra_approvals") or ())
    if extra_approvals:
        extra_items: list[str] = []
        for entry in extra_approvals:
            role = str(entry.get("role") or "").strip()
            name = str(entry.get("name") or "").strip()
            status = str(entry.get("status") or "").strip()
            if name and status:
                body = f"{name}（{status}）"
            else:
                body = name or status
            text = f"{role}：{body}" if (role and body) else (role or body)
            if text:
                extra_items.append(f'<span class="extra-sigitem sigval">{esc(text)}</span>')
        if extra_items:
            extra_sign_html = (
                '<div class="extra-sign-row"><span class="siglbl">其他审批</span>'
                f'<div class="extra-sign-list">{"".join(extra_items)}</div></div>'
            )

    item_rows: list[str] = []
    items = list(data.get("items") or ())
    min_rows = max(3, len(items))
    for idx in range(min_rows):
        if idx < len(items):
            it = items[idx]
            item_rows.append(
                f'<tr>'
                f'<td class="idx">{idx + 1}</td>'
                f'<td class="desc">{esc(it["content"])}</td>'
                f'<td class="amt">{esc(it["amount"])}</td>'
                f'</tr>'
            )
        else:
            item_rows.append(
                '<tr><td class="idx">&nbsp;</td><td class="desc">&nbsp;</td><td class="amt">&nbsp;</td></tr>'
            )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  @page {{ size: A4 portrait; margin: 16mm 18mm; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 0;
    font-family: "SimSun", "STSong", "Songti SC", "Microsoft YaHei", serif;
    color: #000;
    background: #fff;
  }}
  h1 {{
    text-align: center;
    font-family: "Microsoft YaHei", "SimHei", "PingFang SC", sans-serif;
    font-size: 20pt;
    font-weight: 700;
    letter-spacing: 2px;
    margin: 2mm 0 5.5mm 0;
  }}
  .meta-row {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    font-size: 10.5pt;
    margin: 0 2mm 2.5mm 2mm;
    gap: 6mm;
  }}
  .meta-item {{
    white-space: nowrap;
  }}
  .meta-lbl {{
    margin-right: 2.5mm;
  }}
  table.grid {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    font-size: 10.5pt;
  }}
  table.grid td, table.grid th {{
    border: 1px solid #111;
    padding: 2.4mm 2.6mm;
    height: 9.2mm;
    vertical-align: middle;
    word-break: break-all;
    line-height: 1.35;
  }}
  table.grid th {{
    font-weight: 400;
    text-align: center;
  }}
  td.idx {{ text-align: center; }}
  td.desc {{ text-align: left; padding-left: 3mm; }}
  td.amt {{ text-align: center; white-space: nowrap; }}
  table.summary {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    font-size: 10.5pt;
    margin-top: -1px;
  }}
  table.summary td {{
    border: 1px solid #111;
    padding: 2.4mm 2.6mm;
    height: 9.2mm;
    vertical-align: middle;
    word-break: break-all;
    line-height: 1.35;
  }}
  td.sum-lbl {{ text-align: center; }}
  td.sum-val {{ text-align: center; white-space: nowrap; }}
  td.sum-upper {{ text-align: left; padding-left: 3mm; }}
  .sign-row {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    font-size: 10.5pt;
    margin: 4mm 2mm 0 2mm;
    gap: 4mm;
  }}
  .sigitem {{
    flex: 1 1 0;
    white-space: nowrap;
  }}
  .siglbl {{
    margin-right: 2.5mm;
  }}
  .sigval {{
    font-size: 9.5pt;
    color: #222;
  }}
  .extra-sign-row {{
    display: flex;
    align-items: baseline;
    font-size: 10pt;
    margin: 2.5mm 2mm 0 2mm;
    gap: 2mm;
  }}
  .extra-sign-list {{
    display: flex;
    flex-wrap: wrap;
    gap: 1.5mm 5mm;
    flex: 1 1 auto;
  }}
  .extra-sigitem {{
    white-space: nowrap;
  }}
  @media print {{
    thead {{ display: table-header-group; }}
    tr {{ break-inside: avoid; page-break-inside: avoid; }}
    table.summary, .sign-row, .extra-sign-row {{ break-inside: avoid; page-break-inside: avoid; }}
  }}
</style>
</head>
<body>
  <h1>费用报销单</h1>
  <div class="meta-row">
    <div class="meta-item"><span class="meta-lbl">申请部门</span><span>{esc(data["dept"])}</span></div>
    <div class="meta-item"><span class="meta-lbl">报销人</span><span>{esc(data["applicant"])}</span></div>
    <div class="meta-item"><span class="meta-lbl">申请时间</span><span>{esc(data["apply_date"])}</span></div>
  </div>
  <table class="grid">
    <colgroup>
      <col style="width:10.5%" />
      <col style="width:61.5%" />
      <col style="width:28%" />
    </colgroup>
    <thead>
      <tr>
        <th>序号</th>
        <th>报销内容</th>
        <th>金额（元）</th>
      </tr>
    </thead>
    <tbody>
      {"".join(item_rows)}
    </tbody>
  </table>
  <table class="summary">
    <colgroup>
      <col style="width:10.5%" />
      <col style="width:28.5%" />
      <col style="width:21%" />
      <col style="width:40%" />
    </colgroup>
    <tr>
      <td class="sum-lbl">汇总</td>
      <td class="sum-val">{esc(data["amount_num"])}</td>
      <td class="sum-lbl">汇总（大写）</td>
      <td class="sum-upper">{esc(data["amount_upper"])}</td>
    </tr>
  </table>
  <div class="sign-row">
    {"".join(sign_cells)}
  </div>
  {extra_sign_html}
</body>
</html>
"""


def _extract_material_issue_slots(
    detail: dict[str, Any],
    resolve_name: Callable[[str], str],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    return _extract_routed_approval_slots(
        detail,
        resolve_name,
        (
            lambda sn: "部门主管" in sn or "直接主管" in sn,
            lambda sn: "仓管员" in sn or "仓库" in sn,
        ),
    )


def extract_material_issue_data(
    detail: dict[str, Any],
    resolve_name: Callable[[str], str],
) -> dict[str, Any]:
    fields: dict[str, dict[str, Any]] = {}
    for fv in detail.get("formValueVOS") or ():
        if not isinstance(fv, dict):
            continue
        name = str(fv.get("name") or "").strip()
        if name:
            fields[name] = fv
        fid = str(fv.get("id") or "").strip()
        if fid and fid not in fields:
            fields[fid] = fv

    table_fv = fields.get("物品明细") or fields.get("TableField-MINGXI") or {}
    rows: list[dict[str, str]] = []
    for raw_row in _parse_json_list(table_fv.get("value")):
        if not isinstance(raw_row, dict):
            continue
        code = ""
        mat_name = ""
        qty = ""
        purpose = ""
        for cell in raw_row.get("rowValue") or ():
            if not isinstance(cell, dict):
                continue
            label = str(cell.get("label") or "").strip()
            key = str(cell.get("key") or "").strip()
            val = str(cell.get("value") or "").strip()
            if "物料编码" in label or key == "物品名称":
                code = val
            elif "物料名称" in label:
                mat_name = val
            elif "数量" in label or key == "数量":
                qty = val
            elif "物料用途" in label or "用途" in label or key == "物品用途":
                purpose = val
        if code or mat_name or qty or purpose:
            rows.append({"code": code, "name": mat_name, "qty": qty, "purpose": purpose})

    orig_uid = str(detail.get("originatorUserid") or detail.get("originatorUserId") or "").strip()
    applicant = resolve_name(orig_uid) if orig_uid else ""
    dept = str(detail.get("originatorDeptName") or "").strip()
    if not dept:
        dept = str((fields.get("申请人部门") or fields.get("申请部门") or {}).get("value") or "").strip()
    slots, extra_approvals = _extract_material_issue_slots(detail, resolve_name)

    warnings: list[str] = []
    if not applicant:
        warnings.append("缺少申请人信息")
    if not rows:
        warnings.append("缺少或无法解析物品明细")

    return {
        "voucher_type": "material_issue",
        "title": "领料单",
        "business_id": str(detail.get("businessId") or "").strip()
        or str(detail.get("processInstanceId") or "").strip(),
        "apply_date": _format_ts(detail.get("createTime"), date_only=True),
        "applicant": applicant,
        "dept": dept,
        "items": rows,
        "status": str(detail.get("status") or "").strip(),
        "process_result": str(detail.get("processInstanceResult") or "").strip(),
        "slots": slots,
        "extra_approvals": extra_approvals,
        "warnings": warnings,
    }


def render_material_issue_html(data: dict[str, Any]) -> str:
    esc = html.escape
    slots = list(data.get("slots") or ())
    while len(slots) < 2:
        slots.append({})
    sign_order = (
        ("部门主管", slots[0]),
        ("仓管员", slots[1]),
    )
    sign_cells: list[str] = []
    for label, slot in sign_order:
        name = str(slot.get("name") or "").strip()
        status = str(slot.get("status") or "").strip()
        if name and status:
            sig_text = f"{name}（{status}）"
        else:
            sig_text = name or status
        sig_html = f'<span class="sigval">{esc(sig_text)}</span>' if sig_text else ""
        sign_cells.append(f'<div class="sigitem"><span class="siglbl">{esc(label)}</span>{sig_html}</div>')

    extra_sign_html = ""
    extra_approvals = list(data.get("extra_approvals") or ())
    if extra_approvals:
        extra_items: list[str] = []
        for entry in extra_approvals:
            role = str(entry.get("role") or "").strip()
            name = str(entry.get("name") or "").strip()
            status = str(entry.get("status") or "").strip()
            if name and status:
                body = f"{name}（{status}）"
            else:
                body = name or status
            text = f"{role}：{body}" if (role and body) else (role or body)
            if text:
                extra_items.append(f'<span class="extra-sigitem sigval">{esc(text)}</span>')
        if extra_items:
            extra_sign_html = (
                '<div class="extra-sign-row"><span class="siglbl">其他审批</span>'
                f'<div class="extra-sign-list">{"".join(extra_items)}</div></div>'
            )

    item_rows: list[str] = []
    items = list(data.get("items") or ())
    min_rows = max(1, len(items))
    for idx in range(min_rows):
        if idx < len(items):
            it = items[idx]
            item_rows.append(
                f"<tr>"
                f'<td class="idx">{idx + 1}</td>'
                f'<td class="code">{esc(it["code"])}</td>'
                f'<td class="name">{esc(it["name"])}</td>'
                f'<td class="qty">{esc(it["qty"])}</td>'
                f'<td class="purpose">{esc(it["purpose"])}</td>'
                f"</tr>"
            )
        else:
            item_rows.append(
                '<tr><td class="idx">&nbsp;</td><td class="code">&nbsp;</td>'
                '<td class="name">&nbsp;</td><td class="qty">&nbsp;</td>'
                '<td class="purpose">&nbsp;</td></tr>'
            )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  @page {{ size: A4 portrait; margin: 16mm 18mm; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 0;
    font-family: "SimSun", "STSong", "Songti SC", "Microsoft YaHei", serif;
    color: #000;
    background: #fff;
  }}
  h1 {{
    text-align: center;
    font-family: "Microsoft YaHei", "SimHei", "PingFang SC", sans-serif;
    font-size: 20pt;
    font-weight: 700;
    letter-spacing: 3px;
    margin: 2mm 0 4.5mm 0;
  }}
  .org-line {{
    font-size: 10.5pt;
    margin: 0 0 1.8mm 0.5mm;
  }}
  table.grid {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    font-size: 10.5pt;
  }}
  table.grid td, table.grid th {{
    border: 1px solid #111;
    padding: 2.3mm 2.6mm;
    height: 9mm;
    vertical-align: middle;
    word-break: break-all;
    line-height: 1.35;
  }}
  table.grid.meta-grid tr:last-child td {{
    border-bottom: none;
  }}
  table.grid th {{
    font-weight: 400;
    text-align: center;
  }}
  td.lbl {{ text-align: center; }}
  td.val {{ text-align: left; padding-left: 3mm; }}
  td.idx {{ text-align: center; }}
  td.code {{ text-align: center; }}
  td.name {{ text-align: center; }}
  td.qty {{ text-align: center; white-space: nowrap; }}
  td.purpose {{ text-align: left; padding-left: 3mm; }}
  .sign-row {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    font-size: 10.5pt;
    margin: 3.6mm 2mm 0 2mm;
    gap: 8mm;
  }}
  .sigitem {{
    flex: 1 1 0;
    white-space: nowrap;
  }}
  .siglbl {{
    margin-right: 2.5mm;
  }}
  .sigval {{
    font-size: 9.5pt;
    color: #222;
  }}
  .extra-sign-row {{
    display: flex;
    align-items: baseline;
    font-size: 10pt;
    margin: 2.5mm 2mm 0 2mm;
    gap: 2mm;
  }}
  .extra-sign-list {{
    display: flex;
    flex-wrap: wrap;
    gap: 1.5mm 5mm;
    flex: 1 1 auto;
  }}
  .extra-sigitem {{
    white-space: nowrap;
  }}
  @media print {{
    thead {{ display: table-header-group; }}
    tr {{ break-inside: avoid; page-break-inside: avoid; }}
    .sign-row, .extra-sign-row {{ break-inside: avoid; page-break-inside: avoid; }}
  }}
</style>
</head>
<body>
  <h1>领料单</h1>
  <div class="org-line">杭州罗孚音响有限公司</div>
  <table class="grid meta-grid">
    <colgroup>
      <col style="width:13%" />
      <col style="width:20%" />
      <col style="width:16%" />
      <col style="width:15%" />
      <col style="width:36%" />
    </colgroup>
    <tbody>
      <tr>
        <td class="lbl">审批编号</td>
        <td class="val" colspan="2">{esc(data["business_id"])}</td>
        <td class="lbl">申请时间</td>
        <td class="val">{esc(data["apply_date"])}</td>
      </tr>
      <tr>
        <td class="lbl">申请人</td>
        <td class="val" colspan="2">{esc(data["applicant"])}</td>
        <td class="lbl">申请人部门</td>
        <td class="val">{esc(data["dept"])}</td>
      </tr>
    </tbody>
  </table>
  <table class="grid item-grid">
    <colgroup>
      <col style="width:13%" />
      <col style="width:20%" />
      <col style="width:16%" />
      <col style="width:15%" />
      <col style="width:36%" />
    </colgroup>
    <thead>
      <tr>
        <th>序号</th>
        <th>物料编码</th>
        <th>物料名称</th>
        <th>数量</th>
        <th>物料用途</th>
      </tr>
    </thead>
    <tbody>
      {"".join(item_rows)}
    </tbody>
  </table>
  <div class="sign-row">
    {"".join(sign_cells)}
  </div>
  {extra_sign_html}
</body>
</html>
"""


@dataclass(frozen=True)
class VoucherSpec:
    voucher_type: str
    title: str
    extractor: Callable[[dict[str, Any], Callable[[str], str]], dict[str, Any]]
    renderer: Callable[[dict[str, Any]], str]
    summary_builder: Callable[[dict[str, Any]], dict[str, Any]]


def _build_material_issue_summary(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "voucher_type": "material_issue",
        "title": "领料单",
        "apply_date": data["apply_date"],
        "applicant": data["applicant"],
        "dept": data["dept"],
        "items": data["items"],
        "status": data["status"],
        "process_result": data["process_result"],
        "approvals": data["slots"],
        "extra_approvals": data["extra_approvals"],
    }


def _build_reimbursement_summary(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "voucher_type": "reimbursement",
        "title": "费用报销单",
        "apply_date": data["apply_date"],
        "dept": data["dept"],
        "applicant": data["applicant"],
        "items": data["items"],
        "amount_num": data["amount_num"],
        "amount_upper": data["amount_upper"],
        "photo_count": data["photo_count"],
        "attach_count": data["attach_count"],
        "status": data["status"],
        "process_result": data["process_result"],
        "approvals": data["slots"],
        "extra_approvals": data["extra_approvals"],
    }


def _build_payment_summary(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "voucher_type": "payment",
        "title": "用款申请单",
        "apply_date": data["apply_date"],
        "dept": data["dept"],
        "applicant": data["applicant"],
        "payee": data["payee"],
        "account": data["account"],
        "bank": data["bank"],
        "amount_num": data["amount_num"],
        "amount_upper": data["amount_upper"],
        "purpose": data["purpose"],
        "status": data["status"],
        "process_result": data["process_result"],
        "approvals": data["slots"],
        "extra_approvals": data["extra_approvals"],
    }


VOUCHER_REGISTRY: dict[str, VoucherSpec] = {
    PAYMENT_PROCESS_CODE: VoucherSpec(
        voucher_type="payment",
        title="用款申请单",
        extractor=extract_voucher_data,
        renderer=render_voucher_html,
        summary_builder=_build_payment_summary,
    ),
    REIMBURSEMENT_PROCESS_CODE: VoucherSpec(
        voucher_type="reimbursement",
        title="费用报销单",
        extractor=extract_reimbursement_data,
        renderer=render_reimbursement_html,
        summary_builder=_build_reimbursement_summary,
    ),
    MATERIAL_ISSUE_PROCESS_CODE: VoucherSpec(
        voucher_type="material_issue",
        title="领料单",
        extractor=extract_material_issue_data,
        renderer=render_material_issue_html,
        summary_builder=_build_material_issue_summary,
    ),
}


def _validate_rendered_pdf(pdf_path: Path, png_path: Path, *, expected_business_id: str = "") -> int:
    """Verify rendered PDF has pages > 0, non-empty text, and contains expected business_id."""
    full_text = ""
    pages = 0
    try:
        import pymupdf

        with pymupdf.open(str(pdf_path)) as doc:
            pages = len(doc)
            if pages < 1:
                raise AdapterError("PDF_RENDER_FAILED", "生成的 PDF 页数为 0。")
            full_text = "\n".join(page.get_text("text") or "" for page in doc)
            doc[0].get_pixmap(dpi=150).save(str(png_path))
    except ImportError:
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise AdapterError(
                "PDF_VALIDATION_UNAVAILABLE",
                "缺少 pymupdf 与 pypdf，无法校验生成的 PDF 内容。",
            ) from exc
        reader = PdfReader(str(pdf_path))
        pages = len(reader.pages)
        if pages < 1:
            raise AdapterError("PDF_RENDER_FAILED", "生成的 PDF 页数为 0。") from None
        full_text = "\n".join(page.extract_text() or "" for page in reader.pages)

    if not full_text.strip():
        raise AdapterError("PDF_RENDER_FAILED", "生成的 PDF 文本为空，拒绝作为正式凭证输出。")
    if expected_business_id and expected_business_id not in full_text:
        raise AdapterError(
            "PDF_RENDER_FAILED",
            f"生成的 PDF 缺少审批单号 {expected_business_id}，拒绝输出。",
        )
    return pages


def _default_render_pdf_and_png(
    html_doc: str,
    pdf_path: Path,
    png_path: Path,
    *,
    expected_business_id: str = "",
) -> int:
    edge = _edge_bin()
    if not Path(edge).exists():
        raise AdapterError("EDGE_NOT_FOUND", f"未找到无头渲染浏览器：{edge}")
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_html_str = tempfile.mkstemp(prefix="voucher_", suffix=".html", dir=str(pdf_path.parent))
    tmp_html = Path(tmp_html_str)
    edge_profile_dir = Path(tempfile.mkdtemp(prefix="nuvo_edge_voucher_"))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(html_doc)
        cmd = [
            edge,
            "--headless=new",
            "--disable-gpu",
            "--no-pdf-header-footer",
            f"--user-data-dir={edge_profile_dir}",
            f"--print-to-pdf={pdf_path}",
            tmp_html.resolve().as_uri(),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            shell=False,
            check=False,
        )
        if proc.returncode != 0 or not pdf_path.exists() or pdf_path.stat().st_size == 0:
            raise AdapterError(
                "PDF_RENDER_FAILED",
                f"Edge 渲染 PDF 失败（rc={proc.returncode}）：{(proc.stderr or proc.stdout)[:240]}",
            )
    finally:
        tmp_html.unlink(missing_ok=True)
        shutil.rmtree(edge_profile_dir, ignore_errors=True)

    return _validate_rendered_pdf(pdf_path, png_path, expected_business_id=expected_business_id)


def handle_render(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    dws_runner: DwsRunner | None = None,
    pdf_renderer: Callable[[str, Path, Path], int] | None = None,
) -> dict[str, Any]:
    require_dm_only(caller, message="审批单套打仅支持在私聊中使用。")
    caller_uid = _extract_caller_uid(caller)
    caller_principal = str(caller.get("principal") or "").strip()

    proc_inst_id = str(args.get("proc_inst_id") or "").strip()
    if not _PROC_INST_ID_RE.fullmatch(proc_inst_id):
        raise AdapterError("INVALID_PROC_INST_ID", f"无效的审批实例 ID：{proc_inst_id!r}")

    runner = dws_runner or _default_dws_runner
    detail = _fetch_oa_detail(proc_inst_id, runner=runner)

    process_code = str(detail.get("processCode") or "").strip()
    allowed_codes = _allowed_process_codes()
    spec = VOUCHER_REGISTRY.get(process_code)
    if not process_code or process_code not in allowed_codes or spec is None:
        raise AdapterError(
            "PROCESS_CODE_NOT_ALLOWED",
            "该审批模板不在已注册的套打白名单内，已拒绝读取。",
        )

    participants = _collect_participants(detail)
    if caller_uid not in participants and caller_principal not in _admin_principals():
        raise AdapterError(
            "ACCESS_DENIED",
            "你不是该审批单的发起人、审批人或抄送人，无权读取并打印该单据。",
        )

    status = str(detail.get("status") or "").strip().upper()
    proc_result = str(detail.get("processInstanceResult") or "").strip().lower()
    if status != "COMPLETED" or proc_result != "agree":
        raise AdapterError(
            "OA_INSTANCE_NOT_APPROVED",
            f"仅已审批通过（COMPLETED + agree）的审批单允许套打正式凭证（当前状态：{status or 'UNKNOWN'} / {proc_result or 'UNKNOWN'}）。",
        )

    resolve_name = _make_name_resolver(runner)
    data = spec.extractor(detail, resolve_name)
    missing_warnings = list(data.get("warnings") or ())
    if missing_warnings:
        raise AdapterError(
            "REQUIRED_FIELDS_MISSING",
            f"{spec.title}缺少必填核心字段，拒绝生成正式凭证：{'；'.join(missing_warnings)}",
        )
    html_doc = spec.renderer(data)
    doc_title = spec.title
    summary = spec.summary_builder(data)

    safe_uid = _safe_segment(caller_uid, "user")
    safe_biz = _safe_segment(data["business_id"], "voucher")
    out_dir = _export_root() / safe_uid
    pdf_path = out_dir / f"{doc_title}_{safe_biz}.pdf"
    png_path = out_dir / f"{doc_title}_{safe_biz}.png"

    if pdf_renderer is not None:
        pages = pdf_renderer(html_doc, pdf_path, png_path)
    else:
        pages = _default_render_pdf_and_png(
            html_doc,
            pdf_path,
            png_path,
            expected_business_id=data["business_id"],
        )

    return {
        "ok": True,
        "business_id": data["business_id"],
        "proc_inst_id": proc_inst_id,
        "pdf_path": str(pdf_path),
        "preview_png_path": str(png_path),
        "pages": pages,
        "warnings": [],
        "summary": summary,
    }


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "action": TOOL_NAME,
                "lock": LOCK_NAME,
                "description": (
                    "只读拉取钉钉「用款申请」、「报销」或「领料出库」OA 审批单（通过 procInstId），"
                    "校验私聊 + 模板白名单 + 审批参与者权限后，自动按模板对应 A4 竖版格式生成"
                    "「用款申请单」、「费用报销单」或「领料单」PDF 与 150dpi 预览 PNG"
                    "（底栏印电子审批文字记录，不含手写签名图与免责脚注）。"
                    "返回 pdf_path 与 preview_png_path，请先用 read 视觉验收后再调用 printers / print_file 打印。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["proc_inst_id"],
                    "properties": {
                        "proc_inst_id": {
                            "type": "string",
                            "description": "钉钉审批实例 ID（来自 [审批卡片 procInstId=...]）。",
                        },
                    },
                },
            }
        ]
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    tool = str(req.get("tool") or req.get("action") or "").strip()
    if tool.startswith(f"mcp__{SERVICE_NAME}__"):
        tool = tool[len(f"mcp__{SERVICE_NAME}__") :]
    if tool and tool != TOOL_NAME:
        raise AdapterError("UNKNOWN_TOOL", f"未知工具：{tool!r}")
    args = req.get("arguments")
    if args is None:
        args = req.get("args") or {}
    if not isinstance(args, dict):
        raise AdapterError("INVALID_REQUEST", "arguments 必须为 JSON 对象。")
    caller = req.get("caller") or {}
    if not isinstance(caller, dict):
        raise AdapterError("INVALID_REQUEST", "caller 必须为 JSON 对象。")
    return handle_render(args, caller)


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
