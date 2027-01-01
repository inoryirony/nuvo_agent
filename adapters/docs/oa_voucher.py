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
import importlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._export_deliver import build_safe_subprocess_env  # noqa: E402
from adapters._tool_compat import is_reparse_or_symlink  # noqa: E402
from adapters._two_phase import AdapterError, require_dm_only, run_exec_cli  # noqa: E402

_DWS_ALLOWED_ENV_KEYS = (
    "HOME",
    "XDG_CONFIG_HOME",
    "DWS_CLIENT_ID",
    "DWS_CLIENT_SECRET",
    "DWS_PROFILE",
    "DWS_CONFIG_DIR",
    "DWS_CONFIG_PATH",
    "DWS_HOME",
    "NUVO_DWS_BIN",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)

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
DEFAULT_TEMPLATES_DIR = Path(_REPO_ROOT) / "templates" / "oa"
USER_CACHE_TTL_SECONDS = 86400.0
SUPPORTED_LAYOUT_KINDS = (
    "payment_grid",
    "reimbursement_grid",
    "material_issue_grid",
    "generic_kv_table",
)

_PROC_INST_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{7,127}$")
_BAD_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_MAX_ATTACHMENTS = 20
_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_PT_PER_MM = 72.0 / 25.4
_A4_PORTRAIT_W_PT = 210.0 * _PT_PER_MM
_A4_PORTRAIT_H_PT = 297.0 * _PT_PER_MM
_ATTACH_MARGIN_MM = 6.0
_HALF_A4_MAX_W_MM = 210.0 - 2.0 * _ATTACH_MARGIN_MM
_HALF_A4_MAX_H_MM = 148.5 - 2.0 * _ATTACH_MARGIN_MM
_FULL_A4_MAX_W_MM = 210.0 - 2.0 * _ATTACH_MARGIN_MM
_FULL_A4_MAX_H_MM = 297.0 - 2.0 * _ATTACH_MARGIN_MM
_IMAGE_EXTS = frozenset({"jpg", "jpeg", "png", "webp", "bmp"})
_OFFICE_EXTS = frozenset({"xlsx", "xls", "docx", "doc"})
_SOFFICE_CANDIDATES = (
    r"D:\tools\LibreOffice\program\soffice.exe",
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    "/usr/bin/soffice",
    "/usr/local/bin/soffice",
)
_SOFFICE_ALLOWED_ENV_KEYS = (
    "HOME",
    "XDG_CONFIG_HOME",
    "FONTCONFIG_PATH",
    "PULSAR_SOFFICE_BIN",
    "NUVO_SOFFICE_BIN",
)
_DOCX_SECTPR_RE = re.compile(r"(<w:sectPr\b[^>]*>)(.*?)(</w:sectPr>)", re.DOTALL)
_DOCX_PGSZ_RE = re.compile(r"<w:pgSz\b[^>]*?(?:/>|></w:pgSz>)")
_DOCX_PGMAR_RE = re.compile(r"<w:pgMar\b")
_DOCX_A4_LANDSCAPE_PGSZ = '<w:pgSz w:w="16838" w:h="11906" w:orient="landscape"/>'
_ALLOWED_DOWNLOAD_HOST_SUFFIXES = (".aliyuncs.com", ".dingtalk.com", ".dingtalkapps.com")
UrlFetcher = Callable[[str, int], bytes]


def _safe_filename_title(raw: str, default: str = "voucher") -> str:
    cleaned = _BAD_FILENAME_CHARS_RE.sub("_", str(raw or "").strip())
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.strip(" ._")[:64]
    return cleaned or default
_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TZ_SH = timezone(timedelta(hours=8))
_TEMPLATE_CACHE: dict[
    str,
    tuple[tuple[tuple[str, str, int, int], ...], dict[str, VoucherSpec]],
] = {}

DwsRunner = Callable[[list[str], float], tuple[int, str, str]]


def _dws_bin() -> str:
    explicit = (os.environ.get("NUVO_DWS_BIN") or "").strip()
    if explicit:
        return explicit
    return shutil.which("dws") or DEFAULT_DWS_BIN


def _edge_bin() -> str:
    return (os.environ.get("NUVO_EDGE_BIN") or DEFAULT_EDGE_BIN).strip() or DEFAULT_EDGE_BIN


def _state_templates_root() -> Path | None:
    raw = (os.environ.get("NUVO_OA_STATE_TEMPLATES_DIR") or "").strip()
    return Path(raw) if raw else None


def _templates_dir() -> Path:
    raw = (os.environ.get("NUVO_OA_TEMPLATES_DIR") or "").strip()
    return Path(raw) if raw else DEFAULT_TEMPLATES_DIR


def _allowed_process_codes(active_codes: Iterable[str] | None = None) -> frozenset[str]:
    base = frozenset(active_codes) if active_codes is not None else frozenset(DEFAULT_PROCESS_CODES)
    raw = os.environ.get("NUVO_OA_VOUCHER_PROCESS_CODES")
    if raw is None or not raw.strip():
        return base
    explicit = frozenset(x.strip() for x in raw.split(",") if x.strip())
    return explicit & base


def _admin_principals() -> frozenset[str]:
    raw = os.environ.get("NUVO_OA_VOUCHER_ADMIN_PRINCIPALS")
    if raw is None or not raw.strip():
        return DEFAULT_ADMIN_PRINCIPALS
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _voucher_read_grants() -> dict[str, frozenset[str]]:
    raw = (os.environ.get("NUVO_OA_VOUCHER_READ_GRANTS") or "").strip()
    if not raw:
        return {}
    grants: dict[str, set[str]] = {}
    for raw_entry in raw.split(";"):
        entry = raw_entry.strip()
        if not entry or ":" not in entry:
            continue
        principal, raw_types = entry.split(":", 1)
        p = principal.strip()
        if not p:
            continue
        types = {t.strip() for t in raw_types.split(",") if t.strip()}
        if types:
            grants.setdefault(p, set()).update(types)
    return {k: frozenset(v) for k, v in grants.items()}


def _export_root(caller: Mapping[str, Any] | None = None) -> Path:
    from adapters._tool_compat import (
        is_owner_caller as _is_owner,
        is_reparse_or_symlink as _is_reparse,
        validate_lane_dir as _validate_lane,
    )

    lane_dir, lane_err = _validate_lane(caller.get("lane_dir") if isinstance(caller, Mapping) else None)
    if lane_err:
        raise AdapterError("INVALID_OUTPUT_PATH", f"非法的 lane_dir：{lane_err}")
    if lane_dir is not None:
        exp_dir = lane_dir / "exports"
        if _is_reparse(exp_dir):
            raise AdapterError("INVALID_OUTPUT_PATH", "lane exports 目录不能是符号链接或重解析点。")
        exp_dir.mkdir(parents=True, exist_ok=True)
        return exp_dir
    if isinstance(caller, Mapping) and not _is_owner(caller):
        raise AdapterError("MISSING_LANE_DIR", "非 owner 调用缺少合法 lane_dir，拒绝写入全局导出目录。")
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
        env=build_safe_subprocess_env(_DWS_ALLOWED_ENV_KEYS),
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
    for k in ("ccUserIds", "ccUserids"):
        cc_list = detail.get(k)
        if isinstance(cc_list, (list, tuple)):
            for cc in cc_list:
                if cc is None:
                    continue
                v = str(cc).strip()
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
            for k in ("ccUserIds", "ccUserids"):
                cc_list = op.get(k)
                if isinstance(cc_list, (list, tuple)):
                    for cc in cc_list:
                        if cc is None:
                            continue
                        cv = str(cc).strip()
                        if cv:
                            users.add(cv)
    return users


def _format_ts(ms_val: Any, *, date_only: bool = False) -> str:
    if ms_val is None or ms_val == "":
        return ""
    ms = _op_date_ms(ms_val)
    if ms is None:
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


def _op_date_ms(val: Any) -> int | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        if not math.isfinite(float(val)):
            return None
        return int(val)
    text = str(val).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_TZ_SH)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def _dedup_execute_ops(detail: dict[str, Any]) -> list[dict[str, Any]]:
    raw_ops = [
        op
        for op in (detail.get("operationRecords") or ())
        if isinstance(op, dict)
        and str(op.get("type") or "").strip() in ("EXECUTE_TASK_NORMAL", "EXECUTE_TASK_AUTO")
        and str(op.get("userId") or "").strip()
    ]
    raw_ops.sort(key=lambda op: (0, _op_date_ms(op.get("date"))) if _op_date_ms(op.get("date")) is not None else (1, 0))
    # Deduplicate trailing EXECUTE_TASK_AUTO emitted milliseconds after EXECUTE_TASK_NORMAL
    ops: list[dict[str, Any]] = []
    for op in raw_ops:
        op_type = str(op.get("type") or "").strip()
        uid = str(op.get("userId") or "").strip()
        res = str(op.get("result") or "").strip().upper()
        ts = _op_date_ms(op.get("date"))
        if ops and op_type == "EXECUTE_TASK_AUTO" and ts is not None:
            prev = ops[-1]
            prev_ts = _op_date_ms(prev.get("date"))
            if (
                prev_ts is not None
                and str(prev.get("type") or "").strip() == "EXECUTE_TASK_NORMAL"
                and str(prev.get("userId") or "").strip() == uid
                and str(prev.get("result") or "").strip().upper() == res
                and abs(ts - prev_ts) <= 5000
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
    slots: list[dict[str, Any]] = list(data.get("slots") or ())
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
    slots: list[dict[str, Any]] = list(data.get("slots") or ())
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
    require_business_id_in_pdf: bool = True
    expected_pages: int = 1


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
        require_business_id_in_pdf=False,
    ),
    MATERIAL_ISSUE_PROCESS_CODE: VoucherSpec(
        voucher_type="material_issue",
        title="领料单",
        extractor=extract_material_issue_data,
        renderer=render_material_issue_html,
        summary_builder=_build_material_issue_summary,
    ),
}


def _index_form_fields(detail: dict[str, Any]) -> dict[str, dict[str, Any]]:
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
    return fields


def _lookup_form_field(
    fields: dict[str, dict[str, Any]],
    form_names: Iterable[str],
) -> dict[str, Any]:
    for name in form_names:
        key = str(name or "").strip()
        if key and key in fields:
            return fields[key]
    return {}


def _resolve_user_field_value(raw_val: Any, resolve_name: Callable[[str], str]) -> str:
    if raw_val is None or raw_val == "":
        return ""
    if isinstance(raw_val, list):
        names = [_resolve_user_field_value(item, resolve_name) for item in raw_val]
        return "、".join(n for n in names if n)
    if isinstance(raw_val, dict):
        uid = str(raw_val.get("emplId") or raw_val.get("userId") or raw_val.get("id") or "").strip()
        if uid:
            return resolve_name(uid)
        return str(raw_val.get("name") or "").strip()
    text = str(raw_val).strip()
    if text.startswith(("[", "{")):
        try:
            parsed = json.loads(text)
            return _resolve_user_field_value(parsed, resolve_name)
        except json.JSONDecodeError:
            pass
    if text.isdigit() and len(text) >= 6:
        return resolve_name(text)
    return text


def _stringify_generic_value(raw_val: Any) -> str:
    if raw_val is None:
        return ""
    if isinstance(raw_val, list):
        return "、".join(_stringify_generic_value(x) for x in raw_val if _stringify_generic_value(x))
    if isinstance(raw_val, dict):
        for k in ("label", "name", "value", "text"):
            if k in raw_val and raw_val[k] is not None:
                return str(raw_val[k]).strip()
        return json.dumps(raw_val, ensure_ascii=False)
    return str(raw_val).strip()


def _extract_generic_approval_slots(
    detail: dict[str, Any],
    resolve_name: Callable[[str], str],
    slot_defs: list[dict[str, Any]],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    matchers: list[Callable[[str], bool]] = []
    for sd in slot_defs:
        mk = tuple(str(k).strip() for k in (sd.get("match_keywords") or ()) if str(k).strip())
        ek = tuple(str(k).strip() for k in (sd.get("exclude_keywords") or ()) if str(k).strip())
        matchers.append(
            lambda sn, _mk=mk, _ek=ek: any(k in sn for k in _mk) and not any(k in sn for k in _ek)
        )
    return _extract_routed_approval_slots(detail, resolve_name, tuple(matchers))


def extract_generic_voucher_data(
    template: dict[str, Any],
    detail: dict[str, Any],
    resolve_name: Callable[[str], str],
) -> dict[str, Any]:
    fields_map = _index_form_fields(detail)
    business_id = str(detail.get("businessId") or "").strip() or str(
        detail.get("processInstanceId") or ""
    ).strip()
    orig_uid = str(detail.get("originatorUserid") or detail.get("originatorUserId") or "").strip()
    applicant = resolve_name(orig_uid) if orig_uid else ""
    dept_default = str(detail.get("originatorDeptName") or "").strip()
    apply_date_default = _format_ts(detail.get("createTime"), date_only=True)

    rendered_fields: list[dict[str, Any]] = []
    field_values: dict[str, str] = {}
    money_meta: dict[str, tuple[Decimal | None, str]] = {}
    warnings: list[str] = []

    for fdef in template.get("fields") or ():
        if not isinstance(fdef, dict):
            continue
        key = str(fdef.get("key") or "").strip()
        label = str(fdef.get("label") or key).strip()
        kind = str(fdef.get("kind") or "text").strip()
        required = bool(fdef.get("required"))
        form_names = fdef.get("form_names") or ()
        span = 2 if (int(fdef.get("span") or 1) >= 2 or kind == "multiline") else 1
        fallback = str(fdef.get("fallback") or "").strip()
        fv = _lookup_form_field(fields_map, form_names) if form_names else {}

        val = ""
        if kind == "business_id":
            val = business_id or _stringify_generic_value(fv.get("value")) or fallback
        elif kind == "date":
            val = _stringify_generic_value(fv.get("value")) or apply_date_default or fallback
        elif kind == "dept":
            val = dept_default or _stringify_generic_value(fv.get("value")) or fallback
        elif kind == "user":
            if form_names and fv:
                val = _resolve_user_field_value(fv.get("value"), resolve_name)
            else:
                val = applicant
            if not val:
                val = fallback
        elif kind == "money":
            raw_amt = fv.get("value") if fv else fallback
            dec = _to_decimal(raw_amt)
            num_str, upper_str = _format_amount(raw_amt, fv.get("extValue") if fv else None)
            val = num_str
            money_meta[key] = (dec, upper_str)
            if required and dec is None:
                warnings.append(f"缺少或无法解析{label}")
        elif kind == "amount_upper":
            src_key = str(fdef.get("ext_upper_from") or "").strip()
            if src_key and src_key in money_meta:
                val = money_meta[src_key][1]
            elif fv:
                _, val = _format_amount(fv.get("value"), fv.get("extValue"))
            if not val:
                val = fallback
        elif kind == "status":
            status_raw = str(detail.get("status") or "").strip()
            res_raw = str(detail.get("processInstanceResult") or "").strip()
            val = f"{status_raw} / {res_raw}".strip(" /") if (status_raw or res_raw) else fallback
        elif kind == "count":
            val = str(len(_parse_json_list(fv.get("value")))) if fv else (fallback or "0")
        else:
            val = _stringify_generic_value(fv.get("value")) or fallback

        if required and kind != "money" and not val:
            warnings.append(f"缺少{label}")

        field_values[key] = val
        rendered_fields.append(
            {
                "key": key,
                "label": label,
                "kind": kind,
                "value": val,
                "span": span,
            }
        )

    if not applicant and "缺少申请人信息" not in warnings:
        warnings.append("缺少申请人信息")

    table_def = template.get("detail_table")
    table_data: dict[str, Any] | None = None
    if isinstance(table_def, dict):
        t_names = table_def.get("form_names") or ()
        t_fv = _lookup_form_field(fields_map, t_names)
        cols = [c for c in (table_def.get("columns") or ()) if isinstance(c, dict)]
        rows: list[dict[str, str]] = []
        total_col_key = str(table_def.get("total_column_key") or "").strip()
        if not total_col_key:
            for c in cols:
                if str(c.get("kind") or "") == "money":
                    total_col_key = str(c.get("key") or "")
                    break
        running_total = Decimal("0.00")
        has_money_val = False
        for raw_row in _parse_json_list(t_fv.get("value")):
            if not isinstance(raw_row, dict):
                continue
            row_out: dict[str, str] = {str(c.get("key") or ""): "" for c in cols}
            has_any = False
            for cell in raw_row.get("rowValue") or ():
                if not isinstance(cell, dict):
                    continue
                c_label = str(cell.get("label") or "").strip()
                c_key = str(cell.get("key") or "").strip()
                raw_cv = cell.get("value")
                for col in cols:
                    col_key = str(col.get("key") or "")
                    m_labels = col.get("match_labels") or ()
                    m_keys = col.get("match_keys") or ()
                    matched = any(str(ml) in c_label for ml in m_labels if ml) or any(
                        str(mk) == c_key or (mk and c_key.startswith(str(mk))) for mk in m_keys
                    )
                    if not matched:
                        continue
                    c_kind = str(col.get("kind") or "text")
                    if c_kind == "money":
                        dec = _to_decimal(raw_cv)
                        if dec is not None:
                            val_s = f"{dec:,.2f}"
                            if col_key == total_col_key:
                                running_total += dec
                                has_money_val = True
                        else:
                            val_s = _stringify_generic_value(raw_cv)
                    elif c_kind == "user":
                        val_s = _resolve_user_field_value(raw_cv, resolve_name)
                    else:
                        val_s = _stringify_generic_value(raw_cv)
                    row_out[col_key] = val_s
                    if val_s:
                        has_any = True
                    break
            if has_any:
                rows.append(row_out)

        if bool(table_def.get("required")) and not rows:
            t_title = str(table_def.get("title") or "明细")
            warnings.append(f"缺少或无法解析{t_title}")

        total_num = ""
        total_upper = ""
        if bool(table_def.get("show_total")):
            ext = _parse_json_dict(t_fv.get("extValue"))
            stat_list = ext.get("statValue") if isinstance(ext.get("statValue"), list) else []
            stat0 = stat_list[0] if stat_list and isinstance(stat_list[0], dict) else {}
            total_raw = stat0.get("num")
            if total_raw is None or str(total_raw).strip() == "":
                total_raw = str(running_total) if has_money_val else ""
            total_num, total_upper = _format_amount(total_raw, stat0)

        table_data = {
            "title": str(table_def.get("title") or ""),
            "columns": cols,
            "rows": rows,
            "min_rows": int(table_def.get("min_rows") or 0),
            "show_total": bool(table_def.get("show_total")),
            "total_label": str(table_def.get("total_label") or "合计"),
            "total_num": total_num,
            "total_upper": total_upper,
        }

    slot_defs = [s for s in (template.get("approval_slots") or ()) if isinstance(s, dict)]
    slots, extra_approvals = _extract_generic_approval_slots(detail, resolve_name, slot_defs)

    return {
        "voucher_type": str(template.get("voucher_type") or template.get("template_id") or "generic"),
        "title": str(template.get("title") or "审批单"),
        "org_name": str(template.get("org_name") or ""),
        "page_orientation": str(template.get("page_orientation") or "portrait"),
        "business_id": business_id,
        "apply_date": field_values.get("apply_date") or apply_date_default,
        "dept": field_values.get("dept") or dept_default,
        "applicant": applicant,
        "fields": rendered_fields,
        "field_values": field_values,
        "detail_table": table_data,
        "slot_labels": [str(s.get("label") or "") for s in slot_defs],
        "slots": slots,
        "extra_approvals": extra_approvals,
        "status": str(detail.get("status") or "").strip(),
        "process_result": str(detail.get("processInstanceResult") or "").strip(),
        "warnings": warnings,
    }


def render_generic_kv_html(template: dict[str, Any], data: dict[str, Any]) -> str:
    esc = html.escape
    title = str(template.get("title") or data.get("title") or "审批单")
    org_name = str(template.get("org_name") or data.get("org_name") or "")
    orientation = "landscape" if str(template.get("page_orientation") or "portrait") == "landscape" else "portrait"

    kv_rows: list[str] = []
    pending_pair: list[dict[str, Any]] = []
    rendered_fields: list[dict[str, Any]] = list(data.get("fields") or ())
    has_biz_field = any(f.get("kind") == "business_id" for f in rendered_fields)
    if not has_biz_field and data.get("business_id"):
        rendered_fields.insert(
            0,
            {
                "key": "business_id",
                "label": "审批编号",
                "kind": "business_id",
                "value": data["business_id"],
                "span": 2,
            },
        )

    def _flush_pair() -> None:
        if not pending_pair:
            return
        if len(pending_pair) == 1:
            f0 = pending_pair[0]
            kv_rows.append(
                f'<tr><td class="lbl">{esc(str(f0["label"]))}</td>'
                f'<td class="val" colspan="3">{esc(str(f0["value"]))}</td></tr>'
            )
        else:
            f0, f1 = pending_pair[0], pending_pair[1]
            kv_rows.append(
                f'<tr><td class="lbl">{esc(str(f0["label"]))}</td>'
                f'<td class="val">{esc(str(f0["value"]))}</td>'
                f'<td class="lbl">{esc(str(f1["label"]))}</td>'
                f'<td class="val">{esc(str(f1["value"]))}</td></tr>'
            )
        pending_pair.clear()

    for fld in rendered_fields:
        if int(fld.get("span") or 1) >= 2:
            _flush_pair()
            cls = "val multiline" if fld.get("kind") == "multiline" else "val"
            kv_rows.append(
                f'<tr><td class="lbl">{esc(str(fld["label"]))}</td>'
                f'<td class="{cls}" colspan="3">{esc(str(fld["value"]))}</td></tr>'
            )
        else:
            pending_pair.append(fld)
            if len(pending_pair) == 2:
                _flush_pair()
    _flush_pair()

    table_html = ""
    table_data = data.get("detail_table")
    if isinstance(table_data, dict):
        cols = list(table_data.get("columns") or ())
        rows = list(table_data.get("rows") or ())
        min_rows = max(int(table_data.get("min_rows") or 0), len(rows))
        idx_w = 8.0
        explicit_ws = [float(c["width_pct"]) for c in cols if c.get("width_pct")]
        rem_cols = len(cols) - len(explicit_ws)
        auto_w = max(8.0, (100.0 - idx_w - sum(explicit_ws)) / rem_cols) if rem_cols > 0 else 10.0

        colgroup_parts = [f'<col style="width:{idx_w:.2f}%" />']
        th_parts = ["<th>序号</th>"]
        for col in cols:
            w = float(col["width_pct"]) if col.get("width_pct") else auto_w
            colgroup_parts.append(f'<col style="width:{w:.2f}%" />')
            th_parts.append(f'<th>{esc(str(col.get("label") or ""))}</th>')

        body_rows: list[str] = []
        for idx in range(min_rows):
            if idx < len(rows):
                r = rows[idx]
                cells = [f'<td class="idx">{idx + 1}</td>']
                for col in cols:
                    ckey = str(col.get("key") or "")
                    align = str(col.get("align") or "left")
                    if align not in ("left", "center", "right"):
                        align = "left"
                    cells.append(f'<td class="align-{align}">{esc(str(r.get(ckey) or ""))}</td>')
                body_rows.append(f'<tr>{"".join(cells)}</tr>')
            else:
                empty_cells = "".join("<td>&nbsp;</td>" for _ in cols)
                body_rows.append(f'<tr><td class="idx">&nbsp;</td>{empty_cells}</tr>')

        total_row_html = ""
        if table_data.get("show_total"):
            col_span = len(cols) + 1
            t_lbl = str(table_data.get("total_label") or "合计")
            t_num = str(table_data.get("total_num") or "")
            t_upper = str(table_data.get("total_upper") or "")
            upper_part = f"（大写：{esc(t_upper)}）" if t_upper else ""
            total_row_html = (
                f'<tr class="total-row">'
                f'<td class="lbl">{esc(t_lbl)}</td>'
                f'<td colspan="{col_span - 1}" class="total-val">{esc(t_num)}{upper_part}</td>'
                f"</tr>"
            )

        t_title = str(table_data.get("title") or "").strip()
        t_heading = f'<div class="section-title">{esc(t_title)}</div>' if t_title else ""
        table_html = (
            f"{t_heading}"
            '<table class="detail">'
            f'<colgroup>{"".join(colgroup_parts)}</colgroup>'
            f'<thead><tr>{"".join(th_parts)}</tr></thead>'
            f'<tbody>{"".join(body_rows)}{total_row_html}</tbody>'
            "</table>"
        )

    slot_labels = list(data.get("slot_labels") or ())
    slots = list(data.get("slots") or ())
    sign_cells: list[str] = []
    for label, slot in zip(slot_labels, slots, strict=False):
        if slot.get("status") or slot.get("name"):
            meta_html = f'<span class="meta">{esc(slot["meta"])}</span>' if slot.get("meta") else ""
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
        colspan = max(1, len(slot_labels) * 2 - 1)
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
        if slot_labels:
            extra_rows_html = (
                '<tr><td class="slbl slbl-extra">其他审批</td>'
                f'<td colspan="{colspan}" class="sval-extra"><div class="extra-approvals">{"".join(extra_items)}</div></td></tr>'
            )
        else:
            extra_rows_html = (
                '<tr><td class="slbl slbl-extra">审批记录</td>'
                f'<td class="sval-extra"><div class="extra-approvals">{"".join(extra_items)}</div></td></tr>'
            )

    sign_html = ""
    if sign_cells or extra_rows_html:
        slot_row = f"<tr>{''.join(sign_cells)}</tr>" if sign_cells else ""
        sign_html = f'<table class="sign">{slot_row}{extra_rows_html}</table>'

    org_line_html = f'<div class="org-line">{esc(org_name)}</div>' if org_name else ""

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  @page {{ size: A4 {orientation}; margin: 14mm 12mm; }}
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
    font-size: 21pt;
    font-weight: 700;
    letter-spacing: 3px;
    margin: 2mm 0 3mm 0;
  }}
  .org-line {{
    font-size: 10.5pt;
    margin: 0 0 2mm 0.5mm;
  }}
  .section-title {{
    font-size: 10.5pt;
    font-weight: 600;
    margin: 3mm 0 1.2mm 0.5mm;
  }}
  table.main, table.detail, table.sign {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    font-size: 10.5pt;
  }}
  table.main td, table.detail td, table.detail th, table.sign td {{
    border: 1px solid #111;
    padding: 2.5mm 2.8mm;
    vertical-align: middle;
    word-break: break-all;
    line-height: 1.38;
  }}
  table.detail {{ margin-top: -1px; }}
  table.detail th {{
    font-weight: 600;
    text-align: center;
    background: #f7f7f7;
  }}
  table.sign {{ margin-top: -1px; }}
  td.lbl {{ width: 15.5%; text-align: center; white-space: nowrap; background: #fafafa; }}
  td.val {{ width: 34.5%; }}
  td.multiline {{ white-space: pre-wrap; }}
  td.idx {{ text-align: center; }}
  td.align-left {{ text-align: left; }}
  td.align-center {{ text-align: center; }}
  td.align-right {{ text-align: right; white-space: nowrap; }}
  tr.total-row td.total-val {{ font-weight: 600; text-align: left; padding-left: 3mm; }}
  td.slbl {{ width: 11.5%; white-space: nowrap; text-align: center; background: #fafafa; }}
  td.sval {{ min-height: 16mm; }}
  .agree .name {{ font-weight: 600; margin-left: 4px; }}
  .agree .meta {{ display: block; font-size: 8.2pt; color: #444; margin-top: 1.2mm; }}
  td.slbl-extra {{ height: auto; min-height: 10mm; }}
  td.sval-extra {{ width: auto; height: auto; min-height: 10mm; padding: 2.2mm 2.6mm; }}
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
  <h1>{esc(title)}</h1>
  {org_line_html}
  <table class="main">
    <colgroup>
      <col style="width:15.5%" />
      <col style="width:34.5%" />
      <col style="width:15.5%" />
      <col style="width:34.5%" />
    </colgroup>
    <tbody>
      {"".join(kv_rows)}
    </tbody>
  </table>
  {table_html}
  {sign_html}
</body>
</html>
"""


def _build_generic_summary(template: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "voucher_type": data["voucher_type"],
        "title": str(template.get("title") or data["title"]),
        "org_name": str(template.get("org_name") or data.get("org_name") or ""),
        "apply_date": data["apply_date"],
        "dept": data["dept"],
        "applicant": data["applicant"],
        "fields": dict(data.get("field_values") or {}),
        "status": data["status"],
        "process_result": data["process_result"],
        "approvals": data["slots"],
        "extra_approvals": data["extra_approvals"],
    }
    if isinstance(data.get("detail_table"), dict):
        out["items"] = data["detail_table"]["rows"]
        if data["detail_table"].get("show_total"):
            out["amount_num"] = data["detail_table"]["total_num"]
            out["amount_upper"] = data["detail_table"]["total_upper"]
    return out


def _warn_template(path: Path, reason: str) -> None:
    try:
        sys.stderr.write(f"[oa_voucher] skipping template {path.name}: {reason}\n")
    except OSError:
        pass


def _validate_template_spec_fields(template: dict[str, Any]) -> tuple[bool, int]:
    """Validate structural/numeric constraints needed for safe dynamic voucher loading."""
    if "require_business_id_in_pdf" in template:
        req_biz = template["require_business_id_in_pdf"]
        if not isinstance(req_biz, bool):
            raise ValueError(f"require_business_id_in_pdf must be boolean: {req_biz!r}")
    else:
        req_biz = True

    if "expected_pages" in template:
        exp_pages = template["expected_pages"]
        if isinstance(exp_pages, bool) or not isinstance(exp_pages, int) or not (1 <= exp_pages <= 20):
            raise ValueError(f"expected_pages must be int in 1..20: {exp_pages!r}")
    else:
        exp_pages = 1

    fields = template.get("fields")
    if fields is not None:
        if not isinstance(fields, list):
            raise ValueError("fields must be a list")
        for idx, fld in enumerate(fields):
            if not isinstance(fld, dict):
                raise ValueError(f"fields[{idx}] must be an object")
            if "span" in fld:
                span = fld["span"]
                if isinstance(span, bool) or not isinstance(span, int) or span not in (1, 2):
                    raise ValueError(f"fields[{idx}].span must be int 1 or 2: {span!r}")

    table = template.get("detail_table")
    if table is not None:
        if not isinstance(table, dict):
            raise ValueError("detail_table must be an object or null")
        if "min_rows" in table:
            min_rows = table["min_rows"]
            if isinstance(min_rows, bool) or not isinstance(min_rows, int) or not (0 <= min_rows <= 30):
                raise ValueError(f"detail_table.min_rows must be int in 0..30: {min_rows!r}")
        cols = table.get("columns")
        if cols is not None:
            if not isinstance(cols, list):
                raise ValueError("detail_table.columns must be a list")
            for idx, col in enumerate(cols):
                if not isinstance(col, dict):
                    raise ValueError(f"detail_table.columns[{idx}] must be an object")
                if "width_pct" in col:
                    w = col["width_pct"]
                    if (
                        isinstance(w, bool)
                        or not isinstance(w, (int, float))
                        or not math.isfinite(w)
                        or not (0.0 < float(w) <= 100.0)
                    ):
                        raise ValueError(
                            f"detail_table.columns[{idx}].width_pct must be finite number in (0, 100]: {w!r}"
                        )
    return req_biz, exp_pages


def build_voucher_spec(template: dict[str, Any]) -> VoucherSpec:
    """Construct a `VoucherSpec` from a declarative template dict."""
    req_biz, exp_pages = _validate_template_spec_fields(template)
    layout_kind = str(template.get("layout_kind") or "").strip()
    if layout_kind == "payment_grid":
        return VoucherSpec(
            voucher_type="payment",
            title="用款申请单",
            extractor=extract_voucher_data,
            renderer=render_voucher_html,
            summary_builder=_build_payment_summary,
            require_business_id_in_pdf=req_biz,
            expected_pages=exp_pages,
        )
    if layout_kind == "reimbursement_grid":
        return VoucherSpec(
            voucher_type="reimbursement",
            title="费用报销单",
            extractor=extract_reimbursement_data,
            renderer=render_reimbursement_html,
            summary_builder=_build_reimbursement_summary,
            require_business_id_in_pdf=req_biz,
            expected_pages=exp_pages,
        )
    if layout_kind == "material_issue_grid":
        return VoucherSpec(
            voucher_type="material_issue",
            title="领料单",
            extractor=extract_material_issue_data,
            renderer=render_material_issue_html,
            summary_builder=_build_material_issue_summary,
            require_business_id_in_pdf=req_biz,
            expected_pages=exp_pages,
        )
    if layout_kind == "generic_kv_table":
        tpl_copy = json.loads(json.dumps(template, ensure_ascii=False))
        return VoucherSpec(
            voucher_type=str(tpl_copy.get("voucher_type") or tpl_copy.get("template_id") or "generic"),
            title=str(tpl_copy.get("title") or "审批单"),
            extractor=lambda detail, resolve_name, _t=tpl_copy: extract_generic_voucher_data(
                _t, detail, resolve_name
            ),
            renderer=lambda data, _t=tpl_copy: render_generic_kv_html(_t, data),
            summary_builder=lambda data, _t=tpl_copy: _build_generic_summary(_t, data),
            require_business_id_in_pdf=req_biz,
            expected_pages=exp_pages,
        )
    raise ValueError(f"Unsupported layout_kind: {layout_kind!r}")


def _load_active_templates(tpl_dir: Path | None = None) -> dict[str, VoucherSpec]:
    """Dynamically load `status == 'active'` templates from baseline + optional state `active/` dir."""
    if tpl_dir is not None:
        dirs_to_scan = [("explicit", tpl_dir)]
    else:
        dirs_to_scan = [("repo", _templates_dir())]
        state_root = _state_templates_root()
        if state_root is not None:
            dirs_to_scan.append(("self_service", state_root / "active"))

    cache_key = "|".join(f"{src}:{d.resolve()}" for src, d in dirs_to_scan)
    entries: list[tuple[str, Path, str, int, int]] = []
    sig_items: list[tuple[str, str, int, int]] = []
    for src, target_dir in dirs_to_scan:
        if not target_dir.is_dir():
            sig_items.append((src, "<missing>", -1, -1))
            continue
        for p in sorted(target_dir.iterdir(), key=lambda x: x.name):
            if p.name.startswith(".") or p.suffix.lower() != ".json":
                continue
            if is_reparse_or_symlink(p):
                _warn_template(p, "symlink/reparse point rejected")
                continue
            if not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError as exc:
                _warn_template(p, f"stat failed ({exc})")
                continue
            entries.append((src, p, p.name, int(st.st_mtime_ns), int(st.st_size)))
            sig_items.append((src, p.name, int(st.st_mtime_ns), int(st.st_size)))

    sig = tuple(sig_items)
    cached = _TEMPLATE_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return cached[1]

    specs_by_code: dict[str, VoucherSpec] = {}
    colliding_codes: set[str] = set()
    # Track per-source ids/codes so self_service can override repo ONLY when (template_id, process_code) match.
    code_owner_by_source: dict[str, dict[str, str]] = {}
    id_code_by_source: dict[str, dict[str, str]] = {}
    merged_id_code: dict[str, str] = {}
    merged_code_id: dict[str, str] = {}

    for src, p, _, _, _ in entries:
        try:
            tpl = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            _warn_template(p, f"invalid JSON ({exc})")
            continue
        if not isinstance(tpl, dict):
            _warn_template(p, "template root must be a JSON object")
            continue
        if str(tpl.get("status") or "").strip() != "active":
            continue
        process_code = str(tpl.get("process_code") or "").strip()
        template_id = str(tpl.get("template_id") or "").strip()
        if not process_code or not template_id:
            _warn_template(p, "missing process_code or template_id")
            continue
        missing_meta = [
            key
            for key in ("confirmed_by", "approved_by_msg_id", "org_name")
            if not isinstance(tpl.get(key), str) or not str(tpl.get(key)).strip()
        ]
        if missing_meta:
            _warn_template(p, f"active template missing required non-empty fields: {missing_meta}")
            continue
        try:
            spec = build_voucher_spec(tpl)
        except ValueError as exc:
            _warn_template(p, str(exc))
            continue

        src_ids = id_code_by_source.setdefault(src, {})
        src_codes = code_owner_by_source.setdefault(src, {})
        if template_id in src_ids:
            prev_code = src_ids[template_id]
            _warn_template(p, f"duplicate active template_id {template_id!r} in {src}")
            colliding_codes.add(prev_code)
            colliding_codes.add(process_code)
            continue
        if process_code in src_codes:
            _warn_template(p, f"duplicate active process_code {process_code!r} in {src}")
            colliding_codes.add(process_code)
            continue
        src_ids[template_id] = process_code
        src_codes[process_code] = template_id

        prev_code_for_id = merged_id_code.get(template_id)
        prev_id_for_code = merged_code_id.get(process_code)
        if prev_code_for_id is not None and prev_code_for_id != process_code:
            _warn_template(
                p,
                f"template_id {template_id!r} conflicts across sources ({prev_code_for_id!r} vs {process_code!r})",
            )
            colliding_codes.add(prev_code_for_id)
            colliding_codes.add(process_code)
            continue
        if prev_id_for_code is not None and prev_id_for_code != template_id:
            _warn_template(
                p,
                f"process_code {process_code!r} claimed by both {prev_id_for_code!r} and {template_id!r}",
            )
            colliding_codes.add(process_code)
            continue

        merged_id_code[template_id] = process_code
        merged_code_id[process_code] = template_id
        specs_by_code[process_code] = spec

    for bad_code in colliding_codes:
        specs_by_code.pop(bad_code, None)

    _TEMPLATE_CACHE[cache_key] = (sig, specs_by_code)
    return specs_by_code


def _active_voucher_registry() -> dict[str, VoucherSpec]:
    return _load_active_templates()


def _validate_rendered_pdf(
    pdf_path: Path,
    png_path: Path,
    *,
    expected_business_id: str | None = "",
    expected_pages: int | None = 1,
) -> int:
    """Verify rendered PDF page count, non-empty text, and optional expected business_id."""
    full_text = ""
    pages = 0
    try:
        import importlib

        pymupdf = importlib.import_module("pymupdf")

        with pymupdf.open(str(pdf_path)) as doc:
            pages = len(doc)
            if pages < 1:
                raise AdapterError("PDF_RENDER_FAILED", "生成的 PDF 页数为 0。")
            full_text = "\n".join(page.get_text("text") or "" for page in doc)
            doc[0].get_pixmap(dpi=150).save(str(png_path))
    except ImportError:
        try:
            PdfReader = importlib.import_module("pypdf").PdfReader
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

    if expected_pages is not None and pages != expected_pages:
        raise AdapterError(
            "PDF_RENDER_FAILED",
            f"生成的 PDF 页数为 {pages}，预期为 {expected_pages} 页，拒绝输出。",
        )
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
    expected_business_id: str | None = "",
    expected_pages: int | None = 1,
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
            "--disable-extensions",
            "--no-pdf-header-footer",
            f"--user-data-dir={edge_profile_dir}",
            f"--print-to-pdf={pdf_path}",
            tmp_html.resolve().as_uri(),
        ]
        proc = subprocess.run(
            cmd,
            env=build_safe_subprocess_env(),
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

    return _validate_rendered_pdf(
        pdf_path,
        png_path,
        expected_business_id=expected_business_id,
        expected_pages=expected_pages,
    )


def _infer_file_ext(file_name: str, file_type: str = "", url: str = "") -> str:
    ft = str(file_type or "").strip().lower().lstrip(".")
    if ft and re.fullmatch(r"[a-z0-9]{1,10}", ft):
        return ft
    for candidate in (file_name, urllib.parse.urlsplit(url).path if url else ""):
        suffix = Path(str(candidate or "")).suffix.lower().lstrip(".")
        if suffix and re.fullmatch(r"[a-z0-9]{1,10}", suffix):
            return suffix
    return ""


def _printable_kind_for_ext(ext: str) -> str:
    low = ext.lower().lstrip(".")
    if low == "pdf":
        return "pdf"
    if low in _IMAGE_EXTS:
        return "image"
    if low in _OFFICE_EXTS:
        return "office"
    return "unsupported"


def _extract_voucher_attachments(detail: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    truncated = False
    photo_seq = 0
    for fv in detail.get("formValueVOS") or ():
        if not isinstance(fv, dict):
            continue
        field_name = str(fv.get("name") or "").strip()
        comp_type = str(fv.get("componentType") or "").strip()
        raw_val = fv.get("value")
        parsed_list = _parse_json_list(raw_val)
        if not parsed_list:
            continue

        is_att_field = comp_type == "DDAttachment" or (
            "附件" in field_name and any(isinstance(x, dict) and x.get("fileId") for x in parsed_list)
        )
        is_photo_field = comp_type == "DDPhotoField" or (
            ("图片" in field_name or "照片" in field_name)
            and any(isinstance(x, str) and x.strip().lower().startswith(("http://", "https://")) for x in parsed_list)
        )

        if is_att_field:
            for entry in parsed_list:
                if not isinstance(entry, dict):
                    continue
                file_id = str(entry.get("fileId") or "").strip()
                if not file_id:
                    continue
                key = ("attachment", file_id)
                if key in seen:
                    continue
                if len(items) >= _MAX_ATTACHMENTS:
                    truncated = True
                    continue
                seen.add(key)
                file_name = str(entry.get("fileName") or f"attachment_{file_id}").strip()
                ext = _infer_file_ext(file_name, str(entry.get("fileType") or ""))
                try:
                    file_size = int(entry["fileSize"]) if entry.get("fileSize") is not None else None
                except (TypeError, ValueError):
                    file_size = None
                items.append(
                    {
                        "kind": "attachment",
                        "field": field_name or "附件",
                        "file_id": file_id,
                        "file_name": file_name,
                        "file_type": ext,
                        "file_size": file_size,
                        "printable_kind": _printable_kind_for_ext(ext),
                    }
                )
        elif is_photo_field:
            for entry in parsed_list:
                if not isinstance(entry, str):
                    continue
                url = entry.strip()
                if not url.lower().startswith(("http://", "https://")):
                    continue
                key = ("photo", url)
                if key in seen:
                    continue
                if len(items) >= _MAX_ATTACHMENTS:
                    truncated = True
                    continue
                seen.add(key)
                photo_seq += 1
                ext = _infer_file_ext("", "", url) or "jpg"
                items.append(
                    {
                        "kind": "photo",
                        "field": field_name or "图片",
                        "file_id": "",
                        "file_name": f"{field_name or '图片'}_{photo_seq:02d}.{ext}",
                        "file_type": ext,
                        "file_size": None,
                        "url": url,
                        "printable_kind": "image",
                    }
                )
    return items, truncated


def _validate_attachment_download_url(url: str, *, require_https: bool = False) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        raise AdapterError("INVALID_DOWNLOAD_URL", "附件下载链接为空。")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    allowed_schemes = ("https",) if require_https else ("http", "https")
    if scheme not in allowed_schemes:
        raise AdapterError("INVALID_DOWNLOAD_URL", f"不支持的下载协议：{scheme!r}")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise AdapterError("INVALID_DOWNLOAD_URL", "下载链接不允许包含用户凭证。")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or not any(host == suf[1:] or host.endswith(suf) for suf in _ALLOWED_DOWNLOAD_HOST_SUFFIXES):
        raise AdapterError("INVALID_DOWNLOAD_URL", f"下载域名不在允许白名单内：{host!r}")
    return cleaned


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, require_https: bool) -> None:
        super().__init__()
        self._require_https = require_https

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        _validate_attachment_download_url(newurl, require_https=self._require_https)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_url_bytes(
    url: str,
    max_bytes: int = _MAX_ATTACHMENT_BYTES,
    *,
    timeout_sec: float = 15.0,
    require_https: bool = False,
) -> bytes:
    validated = _validate_attachment_download_url(url, require_https=require_https)
    opener = urllib.request.build_opener(_SafeRedirectHandler(require_https=require_https))
    req = urllib.request.Request(validated, headers={"User-Agent": "nuvo-oa-voucher/1.0"})
    chunks: list[bytes] = []
    total = 0
    with opener.open(req, timeout=timeout_sec) as resp:
        while True:
            buf = resp.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise AdapterError("ATTACHMENT_TOO_LARGE", f"附件超过大小上限（{max_bytes} 字节）。")
            chunks.append(buf)
    return b"".join(chunks)


def _fetch_attachment_download_url(proc_inst_id: str, file_id: str, *, runner: DwsRunner) -> str:
    cmd = [
        _dws_bin(),
        "oa",
        "approval",
        "attachment",
        "download-url",
        "--instance-id",
        proc_inst_id,
        "--file-id",
        file_id,
        "--format",
        "json",
    ]
    rc, stdout, stderr = runner(cmd, 30.0)
    if rc != 0:
        raise AdapterError(
            "ATTACHMENT_URL_FAILED",
            f"获取附件下载链接失败（rc={rc}）：{(stderr or stdout).strip()[:200]}",
        )
    try:
        payload = json.loads((stdout or "").strip())
    except json.JSONDecodeError as exc:
        raise AdapterError("ATTACHMENT_URL_FAILED", f"附件下载链接返回非 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise AdapterError("ATTACHMENT_URL_FAILED", "附件下载链接返回结构异常。")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else None
    result = payload.get("result") if isinstance(payload.get("result"), dict) else None
    uri = ""
    for node in (data, result, payload):
        if isinstance(node, dict):
            val = node.get("downloadUri") or node.get("downloadUrl") or node.get("url")
            if isinstance(val, str) and val.strip():
                uri = val.strip()
                break
    return _validate_attachment_download_url(uri, require_https=False)


def _maybe_exif_transpose_image_bytes(img_path: Path) -> tuple[bytes, str] | None:
    try:
        pil_image = importlib.import_module("PIL.Image")
        pil_ops = importlib.import_module("PIL.ImageOps")
    except Exception:
        return None
    try:
        with pil_image.open(str(img_path)) as img:
            exif = img.getexif()
            orientation = exif.get(274, 1) if exif else 1
            if orientation == 1:
                return None
            fixed = pil_ops.exif_transpose(img)
            out = io.BytesIO()
            fmt = (img.format or "JPEG").upper()
            if fmt not in ("JPEG", "PNG", "WEBP", "BMP"):
                fmt = "PNG"
            if fmt == "JPEG" and fixed.mode not in ("RGB", "L"):
                fixed = fixed.convert("RGB")
            fixed.save(out, format=fmt)
            return out.getvalue(), fmt.lower()
    except Exception:
        return None


def _render_image_to_a4_pdf(img_path: Path, out_pdf: Path) -> str:
    try:
        pymupdf = importlib.import_module("pymupdf")
    except ImportError as exc:
        raise AdapterError("PDF_CONVERSION_UNAVAILABLE", "缺少 pymupdf，无法将图片附件转为 A4 PDF。") from exc

    transposed = _maybe_exif_transpose_image_bytes(img_path)
    if transposed is not None:
        raw_bytes, filetype = transposed
        img_ctx = pymupdf.open(stream=raw_bytes, filetype=filetype)
    else:
        img_ctx = pymupdf.open(str(img_path))

    with img_ctx as img_doc:
        pdf_bytes = img_doc.convert_to_pdf()

    with pymupdf.open("pdf", pdf_bytes) as src_pdf:
        if len(src_pdf) < 1:
            raise AdapterError("IMAGE_CONVERT_FAILED", "图片转换 PDF 后页数为 0。")
        rect = src_pdf[0].rect
        w_mm = float(rect.width) / _PT_PER_MM
        h_mm = float(rect.height) / _PT_PER_MM
        if w_mm <= 0 or h_mm <= 0:
            raise AdapterError("IMAGE_CONVERT_FAILED", "图片尺寸非法。")
        is_landscape = w_mm > h_mm
        max_w_mm = _HALF_A4_MAX_W_MM if is_landscape else _FULL_A4_MAX_W_MM
        max_h_mm = _HALF_A4_MAX_H_MM if is_landscape else _FULL_A4_MAX_H_MM
        scale = min(max_w_mm / w_mm, max_h_mm / h_mm)
        draw_w_mm = w_mm * scale
        draw_h_mm = h_mm * scale
        x0_pt = ((210.0 - draw_w_mm) / 2.0) * _PT_PER_MM
        if is_landscape:
            y0_pt = _ATTACH_MARGIN_MM * _PT_PER_MM
            layout = "half_a4_top_of_a4_portrait"
        else:
            y0_pt = ((297.0 - draw_h_mm) / 2.0) * _PT_PER_MM
            layout = "a4_portrait"
        target_rect = pymupdf.Rect(
            x0_pt,
            y0_pt,
            x0_pt + draw_w_mm * _PT_PER_MM,
            y0_pt + draw_h_mm * _PT_PER_MM,
        )
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        with pymupdf.open() as dst_doc:
            dst_page = dst_doc.new_page(width=_A4_PORTRAIT_W_PT, height=_A4_PORTRAIT_H_PT)
            dst_page.show_pdf_page(target_rect, src_pdf, 0, keep_proportion=True)
            dst_doc.save(str(out_pdf))
    return layout


def _resolve_soffice_bin() -> str | None:
    for env_key in ("PULSAR_SOFFICE_BIN", "NUVO_SOFFICE_BIN"):
        raw = (os.environ.get(env_key) or "").strip()
        if raw and Path(raw).is_file():
            return raw
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    for cand in _SOFFICE_CANDIDATES:
        if Path(cand).is_file():
            return cand
    return None


def _prepare_xlsx_a4_landscape(src_xlsx: Path, dst_xlsx: Path) -> Path:
    try:
        openpyxl = importlib.import_module("openpyxl")
        wb = openpyxl.load_workbook(str(src_xlsx))
        try:
            for ws in wb.worksheets:
                ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
                ws.page_setup.paperSize = ws.PAPERSIZE_A4
                ws.page_setup.fitToWidth = 1
                ws.page_setup.fitToHeight = 0
                ws.sheet_properties.pageSetUpPr.fitToPage = True
            dst_xlsx.parent.mkdir(parents=True, exist_ok=True)
            wb.save(str(dst_xlsx))
        finally:
            wb.close()
        return dst_xlsx
    except Exception:
        return src_xlsx


def _rewrite_docx_document_xml_a4_landscape(xml_bytes: bytes) -> bytes:
    xml_text = xml_bytes.decode("utf-8")

    def _replace_sectpr(match: re.Match[str]) -> str:
        open_tag, body, close_tag = match.group(1), match.group(2), match.group(3)
        if _DOCX_PGSZ_RE.search(body):
            new_body = _DOCX_PGSZ_RE.sub(_DOCX_A4_LANDSCAPE_PGSZ, body)
        elif _DOCX_PGMAR_RE.search(body):
            new_body = _DOCX_PGMAR_RE.sub(
                lambda m: f"{_DOCX_A4_LANDSCAPE_PGSZ}{m.group(0)}",
                body,
                count=1,
            )
        else:
            new_body = f"{_DOCX_A4_LANDSCAPE_PGSZ}{body}"
        return f"{open_tag}{new_body}{close_tag}"

    updated = _DOCX_SECTPR_RE.sub(_replace_sectpr, xml_text)
    return updated.encode("utf-8")


def _prepare_docx_a4_landscape(src_docx: Path, dst_docx: Path) -> Path:
    import zipfile

    try:
        dst_docx.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(src_docx, "r") as zin:
            if "word/document.xml" not in zin.namelist():
                return src_docx
            with zipfile.ZipFile(dst_docx, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for info in zin.infolist():
                    data = zin.read(info.filename)
                    if info.filename == "word/document.xml":
                        data = _rewrite_docx_document_xml_a4_landscape(data)
                    zout.writestr(info, data)
        return dst_docx
    except Exception:
        return src_docx


def _run_soffice_convert(
    soffice_bin: str,
    src: Path,
    target_format: str,
    out_dir: Path,
    *,
    timeout_sec: float = 45.0,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nuvo_lo_profile_") as profile_dir:
        profile_uri = Path(profile_dir).resolve().as_uri()
        cmd = [
            soffice_bin,
            "--headless",
            "--nologo",
            "--nodefault",
            "--nofirststartwizard",
            f"-env:UserInstallation={profile_uri}",
            "--convert-to",
            target_format,
            "--outdir",
            str(out_dir),
            str(src),
        ]
        try:
            proc = subprocess.run(
                cmd,
                env=build_safe_subprocess_env(_SOFFICE_ALLOWED_ENV_KEYS),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                shell=False,
                check=False,
            )
        except OSError as exc:
            raise AdapterError("OFFICE_CONVERT_FAILED", f"启动 LibreOffice 失败：{exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise AdapterError("OFFICE_CONVERT_TIMEOUT", f"LibreOffice 转换超时（>{timeout_sec:.0f}s）。") from exc
    out_ext = target_format.split(":", 1)[0].strip().lower()
    expected = out_dir / f"{src.stem}.{out_ext}"
    if proc.returncode != 0 or not expected.is_file() or expected.stat().st_size == 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:240]
        raise AdapterError("OFFICE_CONVERT_FAILED", f"LibreOffice 转换 {target_format} 失败：{detail}")
    return expected


def _render_office_to_a4_landscape_pdf(office_path: Path, out_pdf: Path, *, ext: str) -> None:
    soffice_bin = _resolve_soffice_bin()
    if not soffice_bin:
        raise AdapterError("OFFICE_CONVERTER_UNAVAILABLE", "未找到 LibreOffice（soffice），无法转换 Excel/Word 附件。")

    low_ext = ext.lower().lstrip(".")
    with tempfile.TemporaryDirectory(prefix="nuvo_office_pdf_") as work_dir_str:
        work_dir = Path(work_dir_str)
        src_for_pdf = office_path
        if low_ext == "xls":
            converted_xlsx = _run_soffice_convert(soffice_bin, office_path, "xlsx", work_dir / "stage_xlsx")
            src_for_pdf = _prepare_xlsx_a4_landscape(converted_xlsx, work_dir / "prep.xlsx")
        elif low_ext == "xlsx":
            src_for_pdf = _prepare_xlsx_a4_landscape(office_path, work_dir / "prep.xlsx")
        elif low_ext == "doc":
            converted_docx = _run_soffice_convert(soffice_bin, office_path, "docx", work_dir / "stage_docx")
            src_for_pdf = _prepare_docx_a4_landscape(converted_docx, work_dir / "prep.docx")
        elif low_ext == "docx":
            src_for_pdf = _prepare_docx_a4_landscape(office_path, work_dir / "prep.docx")
        else:
            raise AdapterError("UNSUPPORTED_OFFICE_EXT", f"不支持的 Office 附件格式：.{low_ext}")

        rendered_pdf = _run_soffice_convert(soffice_bin, src_for_pdf, "pdf", work_dir / "stage_pdf")
        data = rendered_pdf.read_bytes()
        if not data or b"%PDF-" not in data[:1024]:
            raise AdapterError("OFFICE_CONVERT_FAILED", "LibreOffice 生成的 PDF 内容无效。")
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(data)


def _count_pdf_pages(pdf_path: Path) -> int | None:
    try:
        pymupdf = importlib.import_module("pymupdf")
        with pymupdf.open(str(pdf_path)) as doc:
            return len(doc)
    except Exception:
        pass
    try:
        pypdf = importlib.import_module("pypdf")
        reader = pypdf.PdfReader(str(pdf_path))
        return len(reader.pages)
    except Exception:
        return None


def _materialize_voucher_attachments(
    items: list[dict[str, Any]],
    *,
    proc_inst_id: str,
    att_dir: Path,
    export_root: Path,
    runner: DwsRunner,
    url_fetcher: UrlFetcher | None = None,
) -> list[dict[str, Any]]:
    resolved_dir = att_dir.resolve()
    if not resolved_dir.is_relative_to(export_root):
        raise AdapterError("INVALID_OUTPUT_PATH", "附件输出目录超出允许导出目录。")
    if resolved_dir.exists() and is_reparse_or_symlink(resolved_dir):
        raise AdapterError("INVALID_OUTPUT_PATH", "附件输出目录不能是符号链接。")

    results: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        rec = {k: v for k, v in item.items() if k != "url"}
        pkind = str(item.get("printable_kind") or "unsupported")
        if pkind == "unsupported":
            ext_label = item.get("file_type") or "未知格式"
            rec["status"] = "skipped_unsupported"
            rec["printable"] = False
            rec["skip_reason"] = f"不支持自动打印的附件格式（.{ext_label}），请单独确认版式后打印。"
            results.append(rec)
            continue

        ext = str(item.get("file_type") or ("pdf" if pkind == "pdf" else "jpg")).lower()
        stem = _safe_filename_title(Path(str(item.get("file_name") or f"file_{idx}")).stem, f"file_{idx}")
        dst = (resolved_dir / f"{idx:02d}_{stem}.{ext}").resolve()
        if not dst.is_relative_to(export_root):
            rec["status"] = "download_failed"
            rec["printable"] = False
            rec["error"] = "附件保存路径超出允许导出目录。"
            results.append(rec)
            continue

        try:
            require_https = item.get("kind") == "photo"
            if require_https:
                dl_url = _validate_attachment_download_url(str(item.get("url") or ""), require_https=True)
            else:
                dl_url = _fetch_attachment_download_url(proc_inst_id, str(item["file_id"]), runner=runner)

            if url_fetcher is not None:
                raw_bytes = url_fetcher(dl_url, _MAX_ATTACHMENT_BYTES)
            else:
                raw_bytes = _download_url_bytes(dl_url, _MAX_ATTACHMENT_BYTES, require_https=require_https)

            if pkind == "pdf":
                if not raw_bytes or b"%PDF-" not in raw_bytes[:1024]:
                    raise AdapterError("INVALID_PDF_CONTENT", "下载内容不是有效的 PDF 文件。")
                resolved_dir.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(raw_bytes)
                rec.update(
                    {
                        "status": "downloaded",
                        "printable": True,
                        "local_path": str(dst),
                        "print_path": str(dst),
                        "bytes": len(raw_bytes),
                        "pages": _count_pdf_pages(dst),
                        "print_settings_hint": "portrait,noscale",
                    }
                )
            elif pkind == "office":
                if not raw_bytes:
                    raise AdapterError("INVALID_OFFICE_CONTENT", "下载的 Office 附件内容为空。")
                resolved_dir.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(raw_bytes)
                out_pdf = (resolved_dir / f"{idx:02d}_{stem}_A4横向.pdf").resolve()
                if not out_pdf.is_relative_to(export_root):
                    raise AdapterError("INVALID_OUTPUT_PATH", "Office 转换 PDF 路径超出允许导出目录。")
                try:
                    _render_office_to_a4_landscape_pdf(dst, out_pdf, ext=ext)
                except Exception as conv_exc:
                    rec.update(
                        {
                            "status": "convert_failed",
                            "printable": False,
                            "local_path": str(dst),
                            "bytes": len(raw_bytes),
                            "error": str(conv_exc),
                        }
                    )
                else:
                    rec.update(
                        {
                            "status": "downloaded",
                            "printable": True,
                            "local_path": str(dst),
                            "print_path": str(out_pdf),
                            "bytes": len(raw_bytes),
                            "layout": "a4_landscape",
                            "pages": _count_pdf_pages(out_pdf),
                            "print_settings_hint": "landscape,fit",
                        }
                    )
            else:
                if not raw_bytes:
                    raise AdapterError("INVALID_IMAGE_CONTENT", "下载的图片内容为空。")
                resolved_dir.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(raw_bytes)
                out_pdf = (resolved_dir / f"{idx:02d}_{stem}_A4.pdf").resolve()
                if not out_pdf.is_relative_to(export_root):
                    raise AdapterError("INVALID_OUTPUT_PATH", "图片转换 PDF 路径超出允许导出目录。")
                try:
                    layout = _render_image_to_a4_pdf(dst, out_pdf)
                except Exception as conv_exc:
                    rec.update(
                        {
                            "status": "convert_failed",
                            "printable": False,
                            "local_path": str(dst),
                            "bytes": len(raw_bytes),
                            "error": str(conv_exc),
                        }
                    )
                else:
                    rec.update(
                        {
                            "status": "downloaded",
                            "printable": True,
                            "local_path": str(dst),
                            "print_path": str(out_pdf),
                            "bytes": len(raw_bytes),
                            "layout": layout,
                            "pages": 1,
                            "print_settings_hint": "portrait,noscale",
                        }
                    )
        except (AdapterError, OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
            rec.update(
                {
                    "status": "download_failed",
                    "printable": False,
                    "error": str(exc),
                }
            )
        results.append(rec)
    return results


def _build_attachment_counts(attachments: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(attachments),
        "downloaded": sum(1 for a in attachments if a.get("status") == "downloaded"),
        "printable": sum(1 for a in attachments if a.get("printable")),
        "skipped": sum(1 for a in attachments if str(a.get("status") or "").startswith("skipped_")),
        "failed": sum(1 for a in attachments if str(a.get("status") or "").endswith("_failed")),
    }


def handle_render(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    dws_runner: DwsRunner | None = None,
    pdf_renderer: Callable[[str, Path, Path], int] | None = None,
    url_fetcher: UrlFetcher | None = None,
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
    active_registry = _active_voucher_registry()
    allowed_codes = _allowed_process_codes(active_registry.keys())
    spec = active_registry.get(process_code)
    if spec is None and process_code and _state_templates_root() is not None:
        from adapters.docs import oa_template_workflow

        sync_hit = oa_template_workflow.try_sync_pending_for_process_code(process_code)
        if isinstance(sync_hit, dict):
            sact = sync_hit.get("action")
            if sact == "promoted":
                active_registry = _active_voucher_registry()
                allowed_codes = _allowed_process_codes(active_registry.keys())
                spec = active_registry.get(process_code)
            elif sact == "still_pending":
                oa_id = str(sync_hit.get("oa_proc_inst_id") or "")
                st = str(sync_hit.get("oa_status") or "RUNNING")
                raise AdapterError(
                    "TEMPLATE_PENDING_APPROVAL",
                    f"该审批模板正在钉钉审批中（审批单号：{oa_id}，状态：{st}），审批通过后将自动生效。",
                )
            elif sact in ("rejected", "canceled"):
                reason = str(sync_hit.get("reject_reason") or "").strip()
                raise AdapterError(
                    "TEMPLATE_APPROVAL_CLOSED",
                    f"该审批模板审批未通过或已撤销（状态：{sact}"
                    + (f"，原因：{reason}" if reason else "")
                    + "），请调整草稿后重新提交。",
                )
            elif sact == "error":
                raise AdapterError(
                    "TEMPLATE_SYNC_FAILED",
                    f"同步该模板审批状态失败：{sync_hit.get('error') or '未知错误'}",
                )
    if not process_code or process_code not in allowed_codes or spec is None:
        raise AdapterError(
            "PROCESS_CODE_NOT_ALLOWED",
            "该审批模板不在已注册的套打白名单内，已拒绝读取。",
        )

    participants = _collect_participants(detail)
    read_types = _voucher_read_grants().get(caller_principal, frozenset())
    has_read_grant = spec.voucher_type in read_types or "*" in read_types
    if caller_uid not in participants and caller_principal not in _admin_principals() and not has_read_grant:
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
    safe_title = _safe_filename_title(doc_title, "voucher")
    export_root = _export_root(caller).resolve()
    out_dir = export_root / safe_uid
    pdf_path = (out_dir / f"{safe_title}_{safe_biz}.pdf").resolve()
    png_path = (out_dir / f"{safe_title}_{safe_biz}.png").resolve()
    if not pdf_path.is_relative_to(export_root) or not png_path.is_relative_to(export_root):
        raise AdapterError("INVALID_OUTPUT_PATH", "输出文件路径超出允许导出目录。")

    if pdf_renderer is not None:
        pages = pdf_renderer(html_doc, pdf_path, png_path)
    else:
        pages = _default_render_pdf_and_png(
            html_doc,
            pdf_path,
            png_path,
            expected_business_id=data["business_id"] if spec.require_business_id_in_pdf else None,
            expected_pages=spec.expected_pages,
        )

    raw_attachments, attachments_truncated = _extract_voucher_attachments(detail)
    include_attachments = bool(args.get("include_attachments", False))
    if include_attachments and raw_attachments:
        att_dir = out_dir / f"{safe_biz}_attachments"
        attachments = _materialize_voucher_attachments(
            raw_attachments,
            proc_inst_id=proc_inst_id,
            att_dir=att_dir,
            export_root=export_root,
            runner=runner,
            url_fetcher=url_fetcher,
        )
    else:
        attachments = [
            {
                **{k: v for k, v in item.items() if k != "url"},
                "status": "not_downloaded",
                "printable": item.get("printable_kind") in {"pdf", "image", "office"},
            }
            for item in raw_attachments
        ]

    printable_items: list[dict[str, Any]] = [
        {
            "path": str(pdf_path),
            "file_name": pdf_path.name,
            "print_settings_hint": "portrait,noscale",
            "pages": pages,
            "layout": "a4_portrait",
        }
    ]
    if include_attachments:
        for att in attachments:
            if att.get("printable") and att.get("print_path"):
                printable_items.append(
                    {
                        "path": str(att["print_path"]),
                        "file_name": str(att.get("file_name") or Path(str(att["print_path"])).name),
                        "print_settings_hint": str(att.get("print_settings_hint") or "portrait,noscale"),
                        "pages": att.get("pages"),
                        "layout": att.get("layout"),
                    }
                )
    printable_files = [item["path"] for item in printable_items]
    total_printable_pages = sum(
        int(item["pages"])
        for item in printable_items
        if isinstance(item.get("pages"), int) and not isinstance(item.get("pages"), bool) and item["pages"] > 0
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
        "attachments": attachments,
        "attachments_truncated": attachments_truncated,
        "attachment_counts": _build_attachment_counts(attachments),
        "printable_files": printable_files,
        "printable_items": printable_items,
        "total_printable_pages": total_printable_pages,
    }


def describe_tools() -> dict[str, Any]:
    from adapters.docs import oa_template_workflow

    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "action": TOOL_NAME,
                "lock": LOCK_NAME,
                "description": (
                    "只读拉取钉钉已审批通过且已注册模板的 OA 审批单（通过 procInstId），"
                    "校验私聊 + 模板白名单 + 审批参与者权限后，自动按模板对应 A4 竖版格式生成"
                    "正式凭证 PDF 与 150dpi 预览 PNG（底栏印电子审批文字记录，不含手写签名图与免责脚注）。"
                    "返回 pdf_path、preview_png_path 及附件清单 attachments；"
                    "若用户要求连同 PDF 发票、图片或 Excel/Word 附件一起打印，传 include_attachments=true，"
                    "工具会自动下载并把图片转为 A4 PDF（横版排上半页）、把 Excel/Word（.xlsx/.xls/.docx/.doc）"
                    "转为 A4 横向 PDF，汇总至 printable_files / printable_items / total_printable_pages。"
                    "请先用 read 视觉验收，再按 printable_items 每项各自的 print_settings_hint 调用 print_file 打印。"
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
                        "include_attachments": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "是否同时下载并转换申请单里的 PDF、图片（横版置顶上半页）及 "
                                "Excel/Word（.xlsx/.xls/.docx/.doc 自动转 A4 横向 PDF）附件，"
                                "汇总到 printable_files / printable_items；默认 false（仅返回附件清单）。"
                            ),
                        },
                    },
                },
            },
            *oa_template_workflow.workflow_tool_specs(LOCK_NAME),
        ]
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    tool = str(req.get("tool") or req.get("action") or "").strip()
    if tool.startswith(f"mcp__{SERVICE_NAME}__"):
        tool = tool[len(f"mcp__{SERVICE_NAME}__") :]
    args = req.get("arguments")
    if args is None:
        args = req.get("args") or {}
    if not isinstance(args, dict):
        raise AdapterError("INVALID_REQUEST", "arguments 必须为 JSON 对象。")
    caller = req.get("caller") or {}
    if not isinstance(caller, dict):
        raise AdapterError("INVALID_REQUEST", "caller 必须为 JSON 对象。")
    if not tool or tool == TOOL_NAME:
        return handle_render(args, caller)
    from adapters.docs import oa_template_workflow

    if tool == oa_template_workflow.PROPOSE_TOOL:
        return oa_template_workflow.handle_propose(args, caller)
    if tool == oa_template_workflow.SUBMIT_TOOL:
        return oa_template_workflow.handle_submit(args, caller)
    if tool == oa_template_workflow.STATUS_TOOL:
        return oa_template_workflow.handle_status(args, caller)
    raise AdapterError("UNKNOWN_TOOL", f"未知工具：{tool!r}")


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
