#!/usr/bin/env python3
"""Read-only DingTalk OA payment voucher renderer (`oa_payment_voucher_render`).

Fetches an approved/in-progress OA payment request by `procInstId` using the host's
`dws` CLI session, enforces fail-closed DM-only + processCode allowlist + participant
access control, and renders the approved A4 portrait 7-row `用款申请单` PDF plus a
150dpi PNG preview under an allowed print export directory.
"""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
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

DEFAULT_DWS_BIN = r"C:\Users\pc\Application Data\npm\dws.exe"
DEFAULT_EDGE_BIN = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
DEFAULT_PROCESS_CODES = ("PROC-BDCED8E0-28F9-4B75-9AFA-82B6D7C4B59E",)
DEFAULT_ADMIN_PRINCIPALS = frozenset({"owner", "MALL", "MATZ"})
DEFAULT_EXPORT_DIR = r"D:\work\sksoft-erp\exports\oa-vouchers"

_PROC_INST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TZ_SH = timezone(timedelta(hours=8))

DwsRunner = Callable[[list[str], float], tuple[int, str, str]]


def _dws_bin() -> str:
    return (os.environ.get("NUVO_DWS_BIN") or DEFAULT_DWS_BIN).strip() or DEFAULT_DWS_BIN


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


def _make_name_resolver(runner: DwsRunner) -> Callable[[str], str]:
    cache: dict[str, str] = {}

    def _resolve(uid: str) -> str:
        key = str(uid or "").strip()
        if not key:
            return ""
        if key in cache:
            return cache[key]
        name = key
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
                    if cand:
                        name = cand
        except AdapterError:
            name = key
        cache[key] = name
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


def _extract_approval_slots(
    detail: dict[str, Any],
    resolve_name: Callable[[str], str],
) -> list[dict[str, str]]:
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

    def _fmt_entry(op: dict[str, Any]) -> dict[str, str]:
        res = str(op.get("result") or "").strip().upper()
        status_label = {
            "AGREE": "已同意",
            "REFUSE": "已拒绝",
            "REDIRECT": "已转交",
            "NONE": "已处理",
        }.get(res, res or "已处理")
        name = resolve_name(str(op.get("userId") or ""))
        dt_str = _format_ts(op.get("date"), date_only=False)
        remark = str(op.get("remark") or "").strip()
        meta = f"{dt_str} · {remark}" if (dt_str and remark) else (dt_str or remark)
        return {"status": status_label, "name": name, "meta": meta}

    slots: list[list[dict[str, str]]] = [[], [], []]
    unplaced: list[dict[str, str]] = []
    for op in ops:
        show_name = str(op.get("showName") or "").strip()
        entry = _fmt_entry(op)
        if "部门主管" in show_name:
            slots[0].append(entry)
        elif "财务主管" in show_name or "会计主管" in show_name:
            slots[1].append(entry)
        elif "总经理" in show_name:
            slots[2].append(entry)
        else:
            unplaced.append(entry)

    if unplaced:
        empty_idxs = [i for i, bucket in enumerate(slots) if not bucket]
        if len(unplaced) <= len(empty_idxs):
            for idx, entry in zip(empty_idxs, unplaced):
                slots[idx].append(entry)
        elif len(empty_idxs) == 3:
            slots[0].append(unplaced[0])
            slots[1].extend(unplaced[1:-1])
            slots[2].append(unplaced[-1])
        else:
            for entry in unplaced:
                target = empty_idxs[0] if empty_idxs else 1
                slots[target].append(entry)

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
    return rendered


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

    return {
        "business_id": str(detail.get("businessId") or "").strip()
        or str(detail.get("processInstanceId") or "").strip(),
        "apply_date": apply_date,
        "dept": str(detail.get("originatorDeptName") or "").strip(),
        "applicant": applicant,
        "payee": _val("收款单位"),
        "account": _val("账号"),
        "bank": _val("开户银行"),
        "amount_num": amount_num,
        "amount_upper": amount_upper,
        "purpose": _val("用款用途"),
        "status": str(detail.get("status") or "").strip(),
        "process_result": str(detail.get("processInstanceResult") or "").strip(),
        "slots": _extract_approval_slots(detail, resolve_name),
    }


def render_voucher_html(data: dict[str, Any]) -> str:
    esc = html.escape
    labels = ("部门主管", "会计主管", "总经理")
    sign_cells: list[str] = []
    for label, slot in zip(labels, data["slots"]):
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
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""


def _default_render_pdf_and_png(html_doc: str, pdf_path: Path, png_path: Path) -> int:
    edge = _edge_bin()
    if not Path(edge).exists():
        raise AdapterError("EDGE_NOT_FOUND", f"未找到无头渲染浏览器：{edge}")
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_html_str = tempfile.mkstemp(prefix="voucher_", suffix=".html", dir=str(pdf_path.parent))
    tmp_html = Path(tmp_html_str)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(html_doc)
        cmd = [
            edge,
            "--headless=new",
            "--disable-gpu",
            "--no-pdf-header-footer",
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

    import pymupdf

    with pymupdf.open(str(pdf_path)) as doc:
        pages = len(doc)
        if pages < 1:
            raise AdapterError("PDF_RENDER_FAILED", "生成的 PDF 页数为 0。")
        doc[0].get_pixmap(dpi=150).save(str(png_path))
    return pages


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
    if not process_code or process_code not in allowed_codes:
        raise AdapterError(
            "PROCESS_CODE_NOT_ALLOWED",
            "该审批模板不在允许套打的白名单内，已拒绝读取。",
        )

    participants = _collect_participants(detail)
    if caller_uid not in participants and caller_principal not in _admin_principals():
        raise AdapterError(
            "ACCESS_DENIED",
            "你不是该审批单的发起人、审批人或抄送人，无权读取并打印该单据。",
        )

    resolve_name = _make_name_resolver(runner)
    data = extract_voucher_data(detail, resolve_name)
    html_doc = render_voucher_html(data)

    safe_uid = _safe_segment(caller_uid, "user")
    safe_biz = _safe_segment(data["business_id"], "voucher")
    out_dir = _export_root() / safe_uid
    pdf_path = out_dir / f"用款申请单_{safe_biz}.pdf"
    png_path = out_dir / f"用款申请单_{safe_biz}.png"

    renderer = pdf_renderer or _default_render_pdf_and_png
    pages = renderer(html_doc, pdf_path, png_path)

    return {
        "ok": True,
        "business_id": data["business_id"],
        "proc_inst_id": proc_inst_id,
        "pdf_path": str(pdf_path),
        "preview_png_path": str(png_path),
        "pages": pages,
        "summary": {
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
        },
    }


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "action": TOOL_NAME,
                "lock": LOCK_NAME,
                "description": (
                    "只读拉取钉钉「用款申请」OA 审批单（通过 procInstId），"
                    "校验私聊 + 模板白名单 + 审批参与者权限后，按公司标准 A4 竖版「用款申请单」格式"
                    "生成 PDF 与 150dpi 预览 PNG（账号/开户行未填留空，底栏印电子审批文字记录，无免责脚注）。"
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
