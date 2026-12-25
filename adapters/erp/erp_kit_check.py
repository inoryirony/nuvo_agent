#!/usr/bin/env python3
r"""Deterministic, read-only ERP material kitting / shortage checker (`erp_kit_check`).

Computes order material shortages deterministically in Python/SQL instead of delegating
multi-table arithmetic to an LLM:
  - Demand: `kc_mrp` pending rows (`ISNULL(xqsl, 0) > ISNULL(sfsl, 0)`), excluding
    top-level finished products (`item_no == m_item_no`) and `exclude_prefixes` (default `["01"]`).
  - Finished-order exclusion: per `(order_no, product_no)` using `kc_ddjh` and audited
    `1002`/`1005` finished-goods inbound rows (`kc_account_master` joined on `d.id = m.id`).
  - Supply: `max(0, available_stock)` (`SUM(kc_kczz.amount_ava)`) + unposted qualified
    arrivals (ERP un-audited `1001` drafts + QMS `dbo.检验单` deduplicated by `dj_no` /
    `送货单号` against audited `1001`/`1004`/`1005`/`1006`/`1012` inbound rows and
    `kc_kczz.update_date`) + outsourcing in-transit (`kc_ddjh` `item_source='X'`
    excluding `车间贴`/`K车间` remarks).
  - Purchase orders in transit (`cg_stock_master`/`cg_stock_detail`): display-only reference
    (`po_open_deducted=False`) + latest buyer lookup (never deducted from shortage).
  - Fail-closed truncation: queries `TOP (max_plan_rows + 1)` and raises `RESULT_TRUNCATED`
    by default instead of emitting a partial shortage table.
  - Self-attesting output: every response carries `applied_rules` and `warnings` reflecting
    the exact rules actually executed (never claims a check ran if it did not).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._common import decode_ps_bytes  # noqa: E402
from adapters._export_deliver import (  # noqa: E402
    build_safe_subprocess_env,
    is_bare_id_allowed_for_channel,
    parse_caller_identity,
)
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402
from adapters.erp._erp_cli import (  # noqa: E402
    ALLOWED_DATABASES,
    extract_wecom_map_bh,
    powershell_bin,
    resolve_erp_bh,
)

DEFAULT_CONFIG = r"D:\work\sksoft-erp\prompt\erp-agent-config.json"
DEFAULT_ROOT = r"D:\work\sksoft-erp"
DEFAULT_PIPE_PATH = r"\\.\pipe\erp-exec"
DEFAULT_QMS_ROOT = r"D:\work\kustom-qms"
DEFAULT_QMS_DB = "NUVOSQL"
_QMS_DB_RE = re.compile(r"^[A-Za-z0-9_]+$")
WIN_PS51_MODULE_PATH = r"C:\Windows\system32\WindowsPowerShell\v1.0\Modules"
PIPE_TIMEOUT_S = 20.0
QMS_TIMEOUT_S = 35.0
MAX_ORDERS = 20
MAX_PRODUCTS = 50
MAX_PREFIXES = 10
DEFAULT_MAX_PLAN_ROWS = 2000
HARD_MAX_PLAN_ROWS = 5000
QUERY_CHUNK_SIZE = 80
REQUIRED_SHORTAGE_MENU = "010610"
REQUIRED_STOCK_MENUS: tuple[str, ...] = ("011030", "020903")
QMS_ELIGIBLE_DBS = frozenset({"newnuvo", "nuvo"})
INBOUND_DEDUP_EVENT_NOS: tuple[str, ...] = ("1001", "1004", "1005", "1006", "1012")
OTHER_INBOUND_DEDUP_EVENT_NOS: tuple[str, ...] = ("1004", "1005", "1006", "1012")
QMS_IQC_LOOKBACK_DAYS = 30
ERP_POSTED_LOOKBACK_DAYS = 120
ERP_DRAFT_LOOKBACK_DAYS = 90
_DJ_SPLIT_SUFFIX_RE = re.compile(r"^(\d+)\*?[-_/]\d{1,2}$")
_DJ_TRAILING_MARK_RE = re.compile(r"[\*\s]+$")
ACTIVE_PLAN_STATUSES: tuple[str, ...] = ("发料", "已排定", "已编制")
WORKSHOP_REMARK_MARKERS: tuple[str, ...] = ("车间贴", "K车间", "k车间")
CLOSED_PO_STATUSES: frozenset[str] = frozenset(
    {"关闭", "已关闭", "取消", "已取消", "作废", "已作废", "中止", "完成", "已完", "已完成"}
)
CLOSED_PLAN_STATUSES: frozenset[str] = frozenset({"已完成", "完成", "已关闭", "关闭"})
AUX_CAP_DDJH_FINISHED = 2000
AUX_CAP_INBOUND_FINISHED = 2000
AUX_CAP_STOCK = 2000
AUX_CAP_1001 = 5000
AUX_CAP_DDJH_SUPPLY = 3000
AUX_CAP_PO = 5000

DB_LABELS: dict[str, str] = {
    "newnuvo": "新罗孚（newnuvo）",
    "nuvo": "老罗孚（nuvo）",
    "maixu": "迈旭（maixu）",
    "hangka": "杭咖（hangka）",
}

_ALLOWED_ARGS = frozenset(
    {
        "db",
        "orders",
        "products",
        "exact_order",
        "exclude_prefixes",
        "exclude_finished_orders",
        "include_unposted_iqc",
        "include_outsourcing",
        "include_po_open",
        "max_plan_rows",
        "fail_on_truncate",
    }
)
_SQL_BAD_RE = re.compile(r"[\r\n\0'\"`;]")
_BH_RE = re.compile(r"^[A-Za-z0-9_.-]{1,30}$")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9._-]{1,12}$")
_DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`]+")
_TABLE_NAME_RE = re.compile(
    r"\b(?:kc_mrp|kc_kczz|kc_ddjh|kc_account_master|kc_account_detail|cg_stock_master|"
    r"cg_stock_detail|jc_itemdata|xt_yhqx|dbo\.检验单)\b",
    re.IGNORECASE,
)

PipeQueryFn = Callable[[str, str, int], dict[str, Any]]
QmsQueryFn = Callable[[list[str]], dict[str, Any]]


@dataclass(frozen=True)
class KitConfig:
    root_dir: Path
    admin_ids: frozenset[str]
    admin_bh: str


def _sql_lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _sql_in(values: list[str]) -> str:
    return ", ".join(_sql_lit(v) for v in values)


def _sql_like_lit(value: str) -> str:
    escaped = value.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
    return _sql_lit("%" + escaped + "%")


def _md_cell(val: Any) -> str:
    return str("" if val is None else val).replace("\r", " ").replace("\n", " ").replace("|", "/").strip()


def _chunked(seq: list[str], size: int = QUERY_CHUNK_SIZE) -> list[list[str]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def _sanitize(text: str) -> str:
    s = (text or "").replace("\r\n", "\n")
    s = _DRIVE_PATH_RE.sub("[internal-path]", s)
    s = _TABLE_NAME_RE.sub("ERP业务表", s)
    return s.strip()


def _to_dec(raw: Any) -> Decimal:
    if raw is None:
        return Decimal("0")
    s = str(raw).strip()
    if not s:
        return Decimal("0")
    try:
        return Decimal(s)
    except Exception:
        return Decimal("0")


def _fmt_qty(val: Decimal | float | int) -> str:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    q = d.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _to_num(val: Decimal) -> int | float:
    if val == val.to_integral_value():
        return int(val)
    return float(val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _norm_key(raw: Any) -> str:
    return str(raw or "").strip().upper()


def _dj_dedup_keys(raw: Any) -> tuple[str, ...]:
    """Expand delivery-note number variants so QMS int `送货单号` matches ERP `dj_no`.

    Handles leading zeros (`0001758` <-> `1758`), split suffixes on numeric base numbers
    with >=4 significant digits (`0001773-1`), trailing marker asterisks (`2100418*`),
    and combined forms (`0001761*-1`, `0001761-1*`).
    Non-numeric prefixes (`FIX-001`), multi-segment/date numbers (`A-12-3`, `2026-12-01`),
    and 3-digit year-seq forms (`2026-001`) are kept literal to avoid false collisions.
    All-zero placeholders (`"0"`, `"0000"`, `"0000*"`) return `()` so they fall back to
    `kc_kczz.update_date` (note: an un-audited `1001` draft with placeholder `"0000"` cannot
    dedup against QMS `"0000"` when `arrive_dt > update_date`).
    Trade-off: if ERP has only `0001761-1` audited while another split `0001761-2` is still
    unposted and QMS collapses both to `1761`, stripping `-1` conservatively treats `1761`
    as posted rather than double-counting supply in material kitting.
    """
    s = _norm_key(raw)
    if not s:
        return ()
    cur = _DJ_TRAILING_MARK_RE.sub("", s)
    if not cur or (cur.isdigit() and not cur.lstrip("0")):
        return ()
    keys: set[str] = set()

    def _add(val: str) -> None:
        v = val.strip()
        if not v:
            return
        if v.isdigit():
            stripped = v.lstrip("0")
            if not stripped:
                return
            keys.add(v)
            keys.add(stripped)
        else:
            keys.add(v)

    _add(s)
    _add(cur)
    m = _DJ_SPLIT_SUFFIX_RE.match(cur)
    if m:
        base_digits = m.group(1)
        if len(base_digits.lstrip("0")) >= 4:
            _add(base_digits)
    return tuple(sorted(keys))


def _parse_dt(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    s = s.replace("T", " ").replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[: len(fmt) + 2 if fmt == "%Y-%m-%d" else 19].strip()[:19], fmt)
        except ValueError:
            continue
    if len(s) >= 10:
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return None


def _load_config() -> KitConfig:
    cfg_path = Path((os.environ.get("DWS_AGENT_CONFIG") or DEFAULT_CONFIG).strip())
    admin_ids: set[str] = set()
    admin_bh = ""
    root_dir = Path(DEFAULT_ROOT)
    if cfg_path.is_file():
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            admin = parsed.get("admin") if isinstance(parsed.get("admin"), dict) else {}
            for field in ("dingtalk_ids", "wecom_ids"):
                arr = admin.get(field)
                if isinstance(arr, list):
                    for val in arr:
                        s = str(val or "").strip()
                        if s:
                            admin_ids.add(s)
            admin_bh = str(admin.get("bh") or "").strip().lower()
            paths = parsed.get("paths") if isinstance(parsed.get("paths"), dict) else {}
            if paths.get("root"):
                root_dir = Path(str(paths["root"]))
    return KitConfig(root_dir=root_dir, admin_ids=frozenset(admin_ids), admin_bh=admin_bh)


def _caller_identity(caller: dict[str, Any]) -> tuple[str, str, str]:
    raw = str(caller.get("contact_id") or "").strip()
    if not raw:
        raw = str(caller.get("principal") or "").strip()
    if not raw:
        ch = str(caller.get("channel") or "dws").strip().lower() or "dws"
        return ("dws" if ch == "dingtalk" else ch), "", ""
    try:
        channel, bare = parse_caller_identity({**caller, "contact_id": raw})
    except ValueError as exc:
        raise AdapterError("CHANNEL_MISMATCH", str(exc)) from exc
    return channel, raw, bare


def _map_candidates(channel: str, raw_cid: str, bare_cid: str) -> list[str]:
    candidates: list[str] = []
    if bare_cid:
        candidates.append(f"{channel}:{bare_cid}")
    if raw_cid and raw_cid != bare_cid and ":" in raw_cid:
        pref = raw_cid.split(":", 1)[0].strip().lower()
        norm_pref = "dws" if pref == "dingtalk" else pref
        if norm_pref == channel:
            candidates.append(raw_cid)
    if is_bare_id_allowed_for_channel(channel, bare_cid):
        candidates.append(bare_cid)
    return list(dict.fromkeys(c for c in candidates if c))


def _resolve_operator_bh(caller: dict[str, Any], cfg: KitConfig, db: str) -> tuple[str, bool]:
    channel, raw_cid, bare_cid = _caller_identity(caller)
    if not bare_cid:
        raise AdapterError("UNBOUND_ERP_ACCOUNT", "无法识别当前发件人身份，请先绑定 ERP 操作员账号。")
    is_admin = (
        f"{channel}:{bare_cid}" in cfg.admin_ids
        or (raw_cid != bare_cid and ":" in raw_cid and raw_cid in cfg.admin_ids)
        or (is_bare_id_allowed_for_channel(channel, bare_cid) and bare_cid in cfg.admin_ids)
    )
    explicit = (os.environ.get("DWS_ERP_WECOM_MAP") or "").strip()
    map_path = Path(explicit) if explicit else (cfg.root_dir / "erp-wecom-map.json")
    candidates = _map_candidates(channel, raw_cid, bare_cid)

    if map_path.is_file() and candidates:
        try:
            parsed = json.loads(map_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            parsed = None
        by_wecom = parsed.get("by_wecom_id") if isinstance(parsed, dict) else None
        if isinstance(by_wecom, dict):
            for key in candidates:
                if key not in by_wecom:
                    continue
                ent = by_wecom[key]
                bh = extract_wecom_map_bh(ent, db)
                if not bh or bh.lower() == "ask":
                    raise AdapterError("UNBOUND_ERP_ACCOUNT", "当前账号尚未完成 ERP 操作员绑定或待管理员审批。")
                raw_dbs = ent.get("dbs") if isinstance(ent, dict) else None
                if isinstance(raw_dbs, list):
                    norm_dbs = {str(d).strip().lower() for d in raw_dbs if str(d).strip()}
                    if norm_dbs and db not in norm_dbs:
                        raise AdapterError("UNBOUND_ERP_ACCOUNT", f"当前账号未授权访问账套 {db!r}。")
                if not _BH_RE.match(bh) or ".." in bh or bh.startswith("-"):
                    raise AdapterError("INVALID_ERP_ACCOUNT", "绑定的 ERP 操作员编号格式异常，已拒绝。")
                return bh, (is_admin or (bool(cfg.admin_bh) and bh.lower() == cfg.admin_bh))

    if "account" in caller or "accounts" in caller:
        bh = resolve_erp_bh(caller, db)
        if not _BH_RE.match(bh) or ".." in bh or bh.startswith("-"):
            raise AdapterError("INVALID_ERP_ACCOUNT", "绑定的 ERP 操作员编号格式异常，已拒绝。")
        return bh, (is_admin or (bool(cfg.admin_bh) and bh.lower() == cfg.admin_bh))

    raise AdapterError("UNBOUND_ERP_ACCOUNT", "当前账号尚未绑定 ERP 操作员，请先联系管理员完成绑定。")


def _pipe_exchange_loop(pipe_path: str, payload: bytes, box: dict[str, Any]) -> None:
    last_err: BaseException | None = None
    for _ in range(12):
        try:
            with open(pipe_path, "r+b", buffering=0) as fh:
                fh.write(payload)
                fh.flush()
                chunks: list[bytes] = []
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break
            raw = b"".join(chunks).decode("utf-8-sig", errors="replace")
            line = raw.split("\n", 1)[0].strip()
            if not line:
                raise RuntimeError("ERP 查询通道提前断开")
            resp = json.loads(line)
            results = resp.get("results") if isinstance(resp, dict) else None
            first = results[0] if isinstance(results, list) and results else None
            if not isinstance(first, dict):
                box["result"] = {
                    "ok": False,
                    "cols": [],
                    "rows": [],
                    "error": (resp.get("error") if isinstance(resp, dict) else None) or "空响应",
                }
                return
            box["result"] = {
                "ok": first.get("ok") is True,
                "cols": list(first.get("cols")) if isinstance(first.get("cols"), list) else [],
                "rows": list(first.get("rows")) if isinstance(first.get("rows"), list) else [],
                "error": first.get("error"),
            }
            return
        except (OSError, ValueError, RuntimeError) as exc:
            last_err = exc
            time.sleep(0.08)
    box["result"] = {
        "ok": False,
        "cols": [],
        "rows": [],
        "error": _sanitize(str(last_err or "ERP 查询通道暂不可用")),
    }


def _default_pipe_query(db: str, sql: str, max_rows: int) -> dict[str, Any]:
    pipe_path = (os.environ.get("DWS_ERP_PIPE_PATH") or DEFAULT_PIPE_PATH).strip()
    payload = (
        json.dumps(
            {
                "id": f"kit-{int(time.time() * 1000)}-{secrets.token_hex(3)}",
                "jobs": [{"id": "j1", "db": db, "sql": sql, "max_rows": max_rows}],
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")
    box: dict[str, Any] = {}
    worker = threading.Thread(target=_pipe_exchange_loop, args=(pipe_path, payload, box), daemon=True)
    worker.start()
    worker.join(PIPE_TIMEOUT_S)
    if worker.is_alive():
        return {"ok": False, "cols": [], "rows": [], "error": "ERP 查询通道超时"}
    return box.get("result") or {"ok": False, "cols": [], "rows": [], "error": "ERP 查询通道暂不可用"}


def _must_query(
    pipe_query: PipeQueryFn,
    db: str,
    sql: str,
    max_rows: int,
    label: str,
    *,
    cap: int | None = None,
    fail_on_truncate: bool = True,
    warnings: list[str] | None = None,
) -> tuple[list[list[Any]], bool]:
    fetch_limit = (cap + 1) if cap is not None else max_rows
    res = pipe_query(db, sql, fetch_limit)
    if not isinstance(res, dict) or res.get("ok") is not True:
        err = _sanitize(str((res or {}).get("error") or "未知错误"))
        raise AdapterError("ERP_QUERY_ERROR", f"{label}失败（{DB_LABELS[db]}）：{err}")
    raw_rows = res.get("rows")
    rows = raw_rows if isinstance(raw_rows, list) else []
    truncated = False
    if cap is not None and len(rows) > cap:
        truncated = True
        if fail_on_truncate:
            raise AdapterError(
                "RESULT_TRUNCATED",
                f"{label}行数超过上限 {cap} 行，已按 Fail-Closed 策略中止核算，绝不返回失真/半截结果。"
                "请缩小 orders / products 范围后重查；严禁私自改用 bom_tree 估算。",
            )
        rows = rows[:cap]
        if warnings is not None:
            warnings.append(f"{label}行数超过上限 {cap}，因 fail_on_truncate=false 返回了截断结果，数字可能不完整。")
    return rows, truncated


def _check_erp_permissions(pipe_query: PipeQueryFn, db: str, bh: str, is_admin: bool) -> None:
    if is_admin:
        return
    all_codes = [REQUIRED_SHORTAGE_MENU, *REQUIRED_STOCK_MENUS]
    sql = (
        "SELECT RTRIM(cdbh) AS cdbh FROM xt_yhqx "
        f"WHERE RTRIM(bh) = {_sql_lit(bh)} AND RTRIM(cdbh) IN ({_sql_in(all_codes)}) "
        "AND qx = 1 AND ks = 1"
    )
    rows, _ = _must_query(pipe_query, db, sql, 20, "实时权限校验")
    granted = {str(r[0]).strip() for r in rows if r and r[0] is not None}
    missing: list[str] = []
    if REQUIRED_SHORTAGE_MENU not in granted:
        missing.append(f"{REQUIRED_SHORTAGE_MENU}（期间计划缺料查询）")
    if not any(code in granted for code in REQUIRED_STOCK_MENUS):
        missing.append("011030/020903（库存汇总查询）")
    if missing:
        raise AdapterError(
            "ERP_PERM_DENIED",
            f"当前 ERP 操作员 {bh} 在{DB_LABELS[db]}缺少齐套核算所需菜单权限：{'、'.join(missing)}。"
            "如需开通，请确认后通过 erp_perm 提交申请。",
        )


def _resolve_qms_db() -> str:
    qms_db = (os.environ.get("NUVO_QMS_SQL_DB") or DEFAULT_QMS_DB).strip() or DEFAULT_QMS_DB
    if not _QMS_DB_RE.fullmatch(qms_db):
        raise ValueError("NUVO_QMS_SQL_DB 包含非法字符")
    return qms_db


def _default_qms_query(item_nos: list[str]) -> dict[str, Any]:
    try:
        qms_db = _resolve_qms_db()
    except ValueError as exc:
        return {"ok": False, "rows": [], "error": str(exc)}
    qms_cfg = (os.environ.get("NUVO_QMS_RO_DB_CONFIG") or "").strip()
    qms_root = (os.environ.get("NUVO_QMS_ROOT") or DEFAULT_QMS_ROOT).strip()
    if not qms_cfg:
        return {"ok": False, "rows": [], "error": "未配置只读 QMS 数据库凭证（NUVO_QMS_RO_DB_CONFIG）"}
    cfg_path = Path(qms_cfg)
    exec_script = Path(qms_root) / "qmsquery" / "qms_exec.ps1"
    if not cfg_path.is_file() or not exec_script.is_file():
        return {"ok": False, "rows": [], "error": "QMS 只读查询通道文件未就绪"}

    unsafe_items = [it for it in item_nos if it and _SQL_BAD_RE.search(it)]
    if unsafe_items:
        return {"ok": False, "rows": [], "error": f"存在 {len(unsafe_items)} 个含非法字符的料号，无法安全查询 QMS"}
    clean_items = sorted({it for it in item_nos if it})
    if not clean_items:
        return {"ok": True, "rows": [], "db": qms_db}

    jobs: list[dict[str, str]] = []
    for idx, chunk in enumerate(_chunked(clean_items, QUERY_CHUNK_SIZE)):
        clean_sku = "LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(物料编码,N''),CHAR(13),N''),CHAR(10),N'')))"
        clean_res = "LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(检验结果,N''),CHAR(13),N''),CHAR(10),N'')))"
        sql = (
            f"SELECT {clean_sku} AS item_no, "
            "RTRIM(CAST(ISNULL(送货单号,'') AS varchar(64))) AS dj_no, "
            "CONVERT(varchar(10), 送货日期, 120) AS arrive_date, "
            "ISNULL(数量, 0) AS qty_total, "
            "ISNULL(合格数, 0) AS qty_ok, "
            f"{clean_res} AS result, "
            "RTRIM(ISNULL(不合格处理,'')) AS disposition "
            f"FROM [{qms_db}].dbo.检验单 "
            f"WHERE {clean_sku} IN ({_sql_in(chunk)}) "
            f"AND 送货日期 >= DATEADD(day, -{QMS_IQC_LOOKBACK_DAYS}, CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120), 120)) "
            f"AND ({clean_res} = N'合格' "
            "OR ISNULL(不合格处理,'') LIKE N'%回用%' "
            "OR ISNULL(不合格处理,'') LIKE N'%特采%' "
            "OR ISNULL(不合格处理,'') LIKE N'%让步%')"
        )
        jobs.append({"id": f"q{idx}", "sql": sql})

    # Pin PSModulePath to Windows PowerShell 5.1 modules so PS 7.7 module dirs
    # on SSH/system environments cannot break ConvertTo-SecureString loading.
    env = build_safe_subprocess_env(
        allowed_keys=("NUVO_QMS_ROOT", "NUVO_QMS_RO_DB_CONFIG"),
        extra={
            "PSModulePath": WIN_PS51_MODULE_PATH,
            "NUVO_QMS_ROOT": str(qms_root),
            "NUVO_QMS_RO_DB_CONFIG": str(cfg_path),
        },
    )
    all_rows: list[list[Any]] = []
    try:
        with tempfile.TemporaryDirectory(prefix="nuvo_kit_qms_") as td:
            job_path = Path(td) / "job.json"
            out_path = Path(td) / "out.json"
            job_path.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
            proc = subprocess.run(
                [
                    powershell_bin(),
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(exec_script),
                    "-Job",
                    str(job_path),
                    "-Out",
                    str(out_path),
                    "-Config",
                    str(cfg_path),
                    "-Timeout",
                    str(int(QMS_TIMEOUT_S - 5)),
                ],
                capture_output=True,
                timeout=QMS_TIMEOUT_S,
                env=env,
                cwd=str(exec_script.parent),
                shell=False,
                check=False,
            )
            if proc.returncode != 0:
                err_txt = _sanitize(decode_ps_bytes(proc.stderr) or decode_ps_bytes(proc.stdout))
                return {"ok": False, "rows": [], "error": err_txt[:200] or f"qms_exec 退出码 {proc.returncode}"}
            if not out_path.is_file():
                return {"ok": False, "rows": [], "error": "qms_exec 未生成结果文件"}
            parsed = json.loads(out_path.read_text(encoding="utf-8-sig"))
    except subprocess.TimeoutExpired:
        return {"ok": False, "rows": [], "error": f"QMS 查询超时（{QMS_TIMEOUT_S:g}s）"}
    except (OSError, ValueError) as exc:
        return {"ok": False, "rows": [], "error": _sanitize(str(exc))[:200]}

    entries = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("ok") is not True:
            err = _sanitize(str((entry or {}).get("error") or "QMS 查询失败"))
            return {"ok": False, "rows": [], "error": err[:200]}
        if entry.get("truncated") is True:
            return {"ok": False, "rows": [], "error": "QMS 查询结果触达上限被截断，无法完整核对未过账到料"}
        rows = entry.get("rows")
        if isinstance(rows, list):
            all_rows.extend(rows)
    return {"ok": True, "rows": all_rows, "db": qms_db}


def _parse_str_list(
    raw: Any,
    *,
    name: str,
    required: bool,
    max_items: int,
    max_len: int,
    pattern: re.Pattern[str] | None = None,
) -> list[str]:
    if raw is None:
        if required:
            raise AdapterError("INVALID_ARG", f"参数错误：{name} 必填，须为非空字符串数组。")
        return []
    if not isinstance(raw, list):
        raise AdapterError("INVALID_ARG", f"参数错误：{name} 必须为字符串数组。")
    out: list[str] = []
    seen: set[str] = set()
    for idx, val in enumerate(raw, start=1):
        if not isinstance(val, str):
            raise AdapterError("INVALID_ARG", f"参数错误：{name}[{idx}] 必须为字符串。")
        s = val.strip()
        if not s or len(s) > max_len or s.startswith("-") or _SQL_BAD_RE.search(s):
            raise AdapterError("INVALID_ARG", f"参数错误：{name}[{idx}] 格式无效（{s or '空'}）。")
        if pattern is not None and not pattern.match(s):
            raise AdapterError("INVALID_ARG", f"参数错误：{name}[{idx}] 格式无效（{s}）。")
        key = s.upper()
        if key not in seen:
            seen.add(key)
            out.append(s)
    if required and not out:
        raise AdapterError("INVALID_ARG", f"参数错误：{name} 至少提供 1 项。")
    if len(out) > max_items:
        raise AdapterError("INVALID_ARG", f"参数错误：{name} 最多支持 {max_items} 项。")
    return out


def _parse_bool(raw: Any, default: bool, name: str) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    raise AdapterError("INVALID_ARG", f"参数错误：{name} 必须为布尔值。")


def _parse_max_plan_rows(raw: Any) -> int:
    if raw is None:
        return DEFAULT_MAX_PLAN_ROWS
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise AdapterError("INVALID_ARG", "参数错误：max_plan_rows 必须为整数。")
    if raw < 1 or raw > HARD_MAX_PLAN_ROWS:
        raise AdapterError("INVALID_ARG", f"参数错误：max_plan_rows 须在 1~{HARD_MAX_PLAN_ROWS} 之间。")
    return raw


def _excluded_by_prefix(item_no: str, prefixes: list[str]) -> bool:
    upper = item_no.upper()
    return any(upper.startswith(p.upper()) for p in prefixes)


def _query_mrp_rows(
    pipe_query: PipeQueryFn,
    db: str,
    *,
    orders: list[str],
    products: list[str],
    exact_order: bool,
    max_plan_rows: int,
    fail_on_truncate: bool,
) -> tuple[list[list[Any]], bool]:
    if exact_order:
        order_cond = f"RTRIM(ISNULL(m.order_no,'')) IN ({_sql_in(orders)})"
    else:
        likes = " OR ".join(f"RTRIM(ISNULL(m.order_no,'')) LIKE {_sql_like_lit(o)}" for o in orders)
        order_cond = f"({likes})"
    conds = [order_cond]
    if products:
        conds.append(f"RTRIM(ISNULL(m.m_item_no,'')) IN ({_sql_in(products)})")
    # SQL Server 2000 compatible TOP N (no parentheses).
    sql = (
        f"SELECT TOP {max_plan_rows + 1} "
        "RTRIM(ISNULL(m.order_no,'')) AS order_no, "
        "RTRIM(ISNULL(m.m_item_no,'')) AS product_no, "
        "RTRIM(ISNULL(m.f_item_no,'')) AS parent_no, "
        "RTRIM(ISNULL(m.item_no,'')) AS item_no, "
        "RTRIM(ISNULL(i.item_name,'')) AS item_name, "
        "ISNULL(m.xqsl, 0) AS xqsl, "
        "ISNULL(m.sfsl, 0) AS sfsl, "
        "RTRIM(ISNULL(m.status,'')) AS status "
        "FROM kc_mrp m "
        "LEFT JOIN jc_itemdata i ON i.item_no = m.item_no "
        f"WHERE {' AND '.join(conds)} "
        "ORDER BY RTRIM(ISNULL(m.order_no,'')), RTRIM(ISNULL(m.m_item_no,'')), m.id ASC"
    )
    rows, truncated = _must_query(
        pipe_query,
        db,
        sql,
        max_plan_rows + 1,
        "查询生产领料计划（kc_mrp）",
        cap=max_plan_rows,
        fail_on_truncate=fail_on_truncate,
    )
    return rows, truncated


def _query_finished_state(
    pipe_query: PipeQueryFn,
    db: str,
    pair_orders: list[str],
    pair_keys: set[tuple[str, str]],
    *,
    fail_on_truncate: bool,
    warnings: list[str],
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], Decimal], bool]:
    plan_info: dict[tuple[str, str], dict[str, Any]] = {}
    inbound_qty: dict[tuple[str, str], Decimal] = {}
    any_trunc = False
    if not pair_orders:
        return plan_info, inbound_qty, any_trunc

    for ord_chunk in _chunked(sorted(set(pair_orders)), QUERY_CHUNK_SIZE):
        sql_ddjh = (
            f"SELECT TOP {AUX_CAP_DDJH_FINISHED + 1} "
            "RTRIM(ISNULL(order_no,'')) AS ord, RTRIM(ISNULL(item_no,'')) AS prod, "
            "ISNULL(scsl, 0) AS scsl, ISNULL(wcsl, 0) AS wcsl, RTRIM(ISNULL(status,'')) AS st "
            f"FROM kc_ddjh WHERE RTRIM(ISNULL(order_no,'')) IN ({_sql_in(ord_chunk)})"
        )
        ddjh_rows, t1 = _must_query(
            pipe_query,
            db,
            sql_ddjh,
            AUX_CAP_DDJH_FINISHED + 1,
            "查询订单生产计划（kc_ddjh）",
            cap=AUX_CAP_DDJH_FINISHED,
            fail_on_truncate=fail_on_truncate,
            warnings=warnings,
        )
        any_trunc = any_trunc or t1
        for r in ddjh_rows:
            key = (_norm_key(r[0]), _norm_key(r[1]))
            if key not in pair_keys:
                continue
            rec = plan_info.setdefault(key, {"scsl": Decimal("0"), "wcsl": Decimal("0"), "statuses": set()})
            rec["scsl"] += _to_dec(r[2])
            rec["wcsl"] += _to_dec(r[3])
            st = str(r[4] or "").strip()
            if st:
                rec["statuses"].add(st)

        sql_inb = (
            f"SELECT TOP {AUX_CAP_INBOUND_FINISHED + 1} "
            "RTRIM(ISNULL(d.order_no,'')) AS ord, RTRIM(ISNULL(d.item_no,'')) AS prod, "
            "SUM(ISNULL(d.amount, 0)) AS qty "
            "FROM kc_account_master m JOIN kc_account_detail d ON d.id = m.id "
            "WHERE m.event_no IN ('1002', '1005') AND RTRIM(ISNULL(m.status,'')) = '审核' "
            f"AND RTRIM(ISNULL(d.order_no,'')) IN ({_sql_in(ord_chunk)}) "
            "GROUP BY RTRIM(ISNULL(d.order_no,'')), RTRIM(ISNULL(d.item_no,''))"
        )
        inb_rows, t2 = _must_query(
            pipe_query,
            db,
            sql_inb,
            AUX_CAP_INBOUND_FINISHED + 1,
            "查询成品入库单（1002/1005）",
            cap=AUX_CAP_INBOUND_FINISHED,
            fail_on_truncate=fail_on_truncate,
            warnings=warnings,
        )
        any_trunc = any_trunc or t2
        for r in inb_rows:
            key = (_norm_key(r[0]), _norm_key(r[1]))
            if key not in pair_keys:
                continue
            inbound_qty[key] = inbound_qty.get(key, Decimal("0")) + _to_dec(r[2])

    return plan_info, inbound_qty, any_trunc


def _query_stock(
    pipe_query: PipeQueryFn,
    db: str,
    item_nos: list[str],
    *,
    fail_on_truncate: bool,
    warnings: list[str],
) -> tuple[dict[str, dict[str, Any]], bool]:
    stock_map: dict[str, dict[str, Any]] = {}
    any_trunc = False
    for chunk in _chunked(item_nos, QUERY_CHUNK_SIZE):
        sql = (
            "SELECT TOP "
            f"{AUX_CAP_STOCK + 1} "
            "RTRIM(item_no) AS item_no, "
            "SUM(CASE WHEN ISNULL(amount_now, 0) > 0 THEN amount_now ELSE 0 END) AS amount_now, "
            "SUM(CASE WHEN ISNULL(amount_ava, 0) > 0 THEN amount_ava ELSE 0 END) AS amount_ava, "
            "SUM(CASE WHEN ISNULL(amount_now, 0) < 0 THEN amount_now ELSE 0 END) AS neg_now, "
            "CONVERT(varchar(19), MAX(update_date), 120) AS update_date "
            f"FROM kc_kczz WHERE RTRIM(item_no) IN ({_sql_in(chunk)}) "
            "GROUP BY RTRIM(item_no)"
        )
        rows, tr = _must_query(
            pipe_query,
            db,
            sql,
            AUX_CAP_STOCK + 1,
            "查询库存汇总（kc_kczz）",
            cap=AUX_CAP_STOCK,
            fail_on_truncate=fail_on_truncate,
            warnings=warnings,
        )
        any_trunc = any_trunc or tr
        neg_items: list[str] = []
        for r in rows:
            k = _norm_key(r[0])
            neg_qty = _to_dec(r[3])
            if neg_qty < 0:
                neg_items.append(f"{k}({neg_qty.normalize()})")
            stock_map[k] = {
                "stock_now": _to_dec(r[1]),
                "stock_ava": _to_dec(r[2]),
                "neg_stock_qty": neg_qty,
                "update_dt": _parse_dt(r[4]),
                "update_str": str(r[4] or "").strip(),
            }
        if neg_items:
            sample = "、".join(neg_items[:5])
            warnings.append(f"kc_kczz 存在负库存分仓已按 0 参与汇总（未跨仓抵扣）：{sample}")
    return stock_map, any_trunc


def _query_erp_1001(
    pipe_query: PipeQueryFn,
    db: str,
    item_nos: list[str],
    *,
    fail_on_truncate: bool,
    warnings: list[str],
) -> tuple[set[tuple[str, str]], dict[str, Decimal], set[tuple[str, str]], dict[str, list[dict[str, Any]]], bool]:
    posted_dj: set[tuple[str, str]] = set()
    draft_qty: dict[str, Decimal] = {}
    draft_dj: set[tuple[str, str]] = set()
    draft_details: dict[str, list[dict[str, Any]]] = {}
    any_trunc = False
    for chunk in _chunked(item_nos, QUERY_CHUNK_SIZE):
        # Include cg_accept_account.custom2 because po-inbound-new truncates kc_account_master.dj_no to 10 GBK bytes.
        sql = (
            f"SELECT TOP {AUX_CAP_1001 + 1} "
            "RTRIM(d.item_no) AS item_no, RTRIM(ISNULL(m.status,'')) AS st, "
            "RTRIM(ISNULL(m.dj_no,'')) AS dj_no, ISNULL(d.amount, 0) AS qty, "
            "CONVERT(varchar(10), m.i_date, 120) AS idate, RTRIM(m.id) AS doc_id, "
            "RTRIM(ISNULL(a.custom2,'')) AS full_dj_no "
            "FROM kc_account_master m "
            "JOIN kc_account_detail d ON d.id = m.id "
            "LEFT JOIN cg_accept_account a ON RTRIM(ISNULL(d.plan_no,'')) = RTRIM(ISNULL(a.accept_no,'')) "
            "AND d.plan_xh = a.record "
            f"WHERE m.event_no = '1001' AND RTRIM(d.item_no) IN ({_sql_in(chunk)}) "
            f"AND m.i_date >= DATEADD(day, -{ERP_POSTED_LOOKBACK_DAYS}, CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120), 120)) "
            "AND (RTRIM(ISNULL(m.status,'')) = '审核' OR (RTRIM(ISNULL(m.status,'')) = '新单' "
            f"AND m.i_date >= DATEADD(day, -{ERP_DRAFT_LOOKBACK_DAYS}, CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120), 120))))"
        )
        rows, tr = _must_query(
            pipe_query,
            db,
            sql,
            AUX_CAP_1001 + 1,
            "查询采购入库单（1001）",
            cap=AUX_CAP_1001,
            fail_on_truncate=fail_on_truncate,
            warnings=warnings,
        )
        any_trunc = any_trunc or tr
        for r in rows:
            item_k = _norm_key(r[0])
            status = str(r[1] or "").strip()
            dj_keys = _dj_dedup_keys(r[2])
            qty = _to_dec(r[3])
            idate = str(r[4] or "").strip()
            doc_id = str(r[5] or "").strip()
            full_dj_raw = str(r[6] or "").strip() if len(r) > 6 else ""
            full_dj_keys = _dj_dedup_keys(full_dj_raw)
            if status == "审核":
                for k in dj_keys:
                    posted_dj.add((item_k, k))
                for k in full_dj_keys:
                    posted_dj.add((item_k, k))
            elif status == "新单":
                if qty <= 0:
                    continue
                for k in dj_keys:
                    draft_dj.add((item_k, k))
                for k in full_dj_keys:
                    draft_dj.add((item_k, k))
                draft_qty[item_k] = draft_qty.get(item_k, Decimal("0")) + qty
                draft_details.setdefault(item_k, []).append(
                    {
                        "source": "erp_1001_draft",
                        "doc_id": doc_id,
                        "dj_no": full_dj_raw or str(r[2] or "").strip(),
                        "date": idate,
                        "qty": _to_num(qty),
                    }
                )
    return posted_dj, draft_qty, draft_dj, draft_details, any_trunc


def _query_erp_other_posted_dj(
    pipe_query: PipeQueryFn,
    db: str,
    item_nos: list[str],
    *,
    fail_on_truncate: bool,
    warnings: list[str],
) -> tuple[set[tuple[str, str]], bool]:
    """Fetch distinct (item_no, dj_no) from audited non-1001 inbound types (1004/1005/1006/1012).

    Kept separate from `_query_erp_1001` so:
      - `cg_accept_account` join never collides with non-1001 `plan_no` IDs;
      - non-1001 `新单` rows are never counted as `erp_1001_draft` (avoids double-counting outsourcing WIP);
      - `SELECT DISTINCT` + `dj_no <> ''` keeps row volume tiny and avoids `AUX_CAP_1001` truncation;
      - `m.event_no IN (...)` stays SARGable on SQL Server 2000 (ANSI PAD SPACE ignores trailing spaces).
    """
    posted_dj: set[tuple[str, str]] = set()
    any_trunc = False
    event_in = _sql_in(list(OTHER_INBOUND_DEDUP_EVENT_NOS))
    event_label = "/".join(OTHER_INBOUND_DEDUP_EVENT_NOS)
    for chunk in _chunked(item_nos, QUERY_CHUNK_SIZE):
        sql = (
            f"SELECT DISTINCT TOP {AUX_CAP_1001 + 1} "
            "RTRIM(d.item_no) AS item_no, RTRIM(m.dj_no) AS dj_no "
            "FROM kc_account_master m "
            "JOIN kc_account_detail d ON d.id = m.id "
            f"WHERE m.event_no IN ({event_in}) "
            "AND RTRIM(ISNULL(m.status,'')) = '审核' "
            "AND RTRIM(ISNULL(m.dj_no,'')) <> '' "
            f"AND RTRIM(d.item_no) IN ({_sql_in(chunk)}) "
            f"AND m.i_date >= DATEADD(day, -{ERP_POSTED_LOOKBACK_DAYS}, CONVERT(datetime, CONVERT(varchar(10), GETDATE(), 120), 120))"
        )
        rows, tr = _must_query(
            pipe_query,
            db,
            sql,
            AUX_CAP_1001 + 1,
            f"查询已审其他入库去重单号（{event_label}）",
            cap=AUX_CAP_1001,
            fail_on_truncate=fail_on_truncate,
            warnings=warnings,
        )
        any_trunc = any_trunc or tr
        for r in rows:
            if not isinstance(r, (list, tuple)) or len(r) < 2:
                continue
            item_k = _norm_key(r[0])
            if not item_k:
                continue
            for k in _dj_dedup_keys(r[1]):
                posted_dj.add((item_k, k))
    return posted_dj, any_trunc


def _query_ddjh_supply(
    pipe_query: PipeQueryFn,
    db: str,
    item_nos: list[str],
    *,
    fail_on_truncate: bool,
    warnings: list[str],
) -> tuple[dict[str, Decimal], dict[str, Decimal], dict[str, list[dict[str, Any]]], bool]:
    outsourcing_qty: dict[str, Decimal] = {}
    workshop_qty: dict[str, Decimal] = {}
    details: dict[str, list[dict[str, Any]]] = {}
    any_trunc = False
    st_in = _sql_in(list(ACTIVE_PLAN_STATUSES))
    for chunk in _chunked(item_nos, QUERY_CHUNK_SIZE):
        sql = (
            f"SELECT TOP {AUX_CAP_DDJH_SUPPLY + 1} "
            "RTRIM(ISNULL(order_no,'')) AS ord, RTRIM(item_no) AS item_no, "
            "RTRIM(ISNULL(item_source,'')) AS src, ISNULL(scsl, 0) - ISNULL(wcsl, 0) AS open_qty, "
            "RTRIM(ISNULL(status,'')) AS st, RTRIM(ISNULL(remark,'')) AS rmk "
            "FROM kc_ddjh "
            f"WHERE RTRIM(item_no) IN ({_sql_in(chunk)}) "
            f"AND ISNULL(scsl, 0) > ISNULL(wcsl, 0) AND RTRIM(ISNULL(status,'')) IN ({st_in}) "
            "AND RTRIM(ISNULL(order_no,'')) NOT LIKE '统计用%' "
            "AND RTRIM(ISNULL(order_no,'')) <> '安全库存' "
            "AND RTRIM(ISNULL(order_no,'')) NOT LIKE '%-测试' "
            "AND RTRIM(ISNULL(order_no,'')) NOT LIKE '测试%'"
        )
        rows, tr = _must_query(
            pipe_query,
            db,
            sql,
            AUX_CAP_DDJH_SUPPLY + 1,
            "查询外协/车间在途计划（kc_ddjh）",
            cap=AUX_CAP_DDJH_SUPPLY,
            fail_on_truncate=fail_on_truncate,
            warnings=warnings,
        )
        any_trunc = any_trunc or tr
        for r in rows:
            ord_no = str(r[0] or "").strip()
            item_k = _norm_key(r[1])
            src = str(r[2] or "").strip().upper()
            open_qty = _to_dec(r[3])
            st = str(r[4] or "").strip()
            rmk = str(r[5] or "").strip()
            if open_qty <= 0:
                continue
            is_workshop_remark = any(mark in rmk for mark in WORKSHOP_REMARK_MARKERS)
            if src == "X" and not is_workshop_remark:
                outsourcing_qty[item_k] = outsourcing_qty.get(item_k, Decimal("0")) + open_qty
                kind = "outsourcing"
            else:
                workshop_qty[item_k] = workshop_qty.get(item_k, Decimal("0")) + open_qty
                kind = "workshop_wip_ref"
            details.setdefault(item_k, []).append(
                {"kind": kind, "order_no": ord_no, "item_source": src, "status": st, "open_qty": _to_num(open_qty), "remark": rmk}
            )
    return outsourcing_qty, workshop_qty, details, any_trunc


def _query_po_open_and_buyer(
    pipe_query: PipeQueryFn,
    db: str,
    item_nos: list[str],
    *,
    fail_on_truncate: bool,
    warnings: list[str],
) -> tuple[dict[str, Decimal], dict[str, str], dict[str, list[dict[str, Any]]], bool]:
    po_open_qty: dict[str, Decimal] = {}
    buyer_open: dict[str, tuple[datetime | None, str]] = {}
    buyer_any: dict[str, tuple[datetime | None, str]] = {}
    po_details: dict[str, list[dict[str, Any]]] = {}
    any_trunc = False

    for chunk in _chunked(item_nos, QUERY_CHUNK_SIZE):
        sql = (
            f"SELECT TOP {AUX_CAP_PO + 1} "
            "RTRIM(d.item_no) AS item_no, RTRIM(m.stock_no) AS stock_no, "
            "RTRIM(ISNULL(m.stock_man,'')) AS buyer, RTRIM(ISNULL(m.status,'')) AS st, "
            "ISNULL(d.amount, 0) - ISNULL(d.delivery_amount, 0) AS open_qty, "
            "CONVERT(varchar(10), m.stock_date, 120) AS stock_date, "
            "CONVERT(varchar(10), d.delivery_date, 120) AS delivery_date, "
            "RTRIM(ISNULL(d.status,'')) AS d_st "
            "FROM cg_stock_master m JOIN cg_stock_detail d ON d.stock_no = m.stock_no "
            f"WHERE RTRIM(d.item_no) IN ({_sql_in(chunk)}) "
            "AND m.stock_date >= DATEADD(day, -730, GETDATE()) "
            "ORDER BY m.stock_date DESC"
        )
        rows, tr = _must_query(
            pipe_query,
            db,
            sql,
            AUX_CAP_PO + 1,
            "查询采购订单在途与采购员",
            cap=AUX_CAP_PO,
            fail_on_truncate=fail_on_truncate,
            warnings=warnings,
        )
        any_trunc = any_trunc or tr
        for r in rows:
            item_k = _norm_key(r[0])
            stock_no = str(r[1] or "").strip()
            buyer = str(r[2] or "").strip()
            st = str(r[3] or "").strip()
            open_q = _to_dec(r[4])
            sdate_str = str(r[5] or "").strip()
            ddate_str = str(r[6] or "").strip()
            d_st = str(r[7] or "").strip() if len(r) > 7 else ""
            sdate = _parse_dt(sdate_str)
            if buyer:
                prev_any = buyer_any.get(item_k)
                if prev_any is None or ((sdate or datetime.min) > (prev_any[0] or datetime.min)):
                    buyer_any[item_k] = (sdate, buyer)
            is_open = open_q > 0 and st not in CLOSED_PO_STATUSES and d_st not in CLOSED_PO_STATUSES
            if is_open:
                po_open_qty[item_k] = po_open_qty.get(item_k, Decimal("0")) + open_q
                po_details.setdefault(item_k, []).append(
                    {
                        "stock_no": stock_no,
                        "open_qty": _to_num(open_q),
                        "delivery_date": ddate_str,
                        "buyer": buyer,
                        "status": st,
                        "line_status": d_st,
                    }
                )
                if buyer:
                    prev_open = buyer_open.get(item_k)
                    if prev_open is None or ((sdate or datetime.min) > (prev_open[0] or datetime.min)):
                        buyer_open[item_k] = (sdate, buyer)

    buyers: dict[str, str] = {}
    for k in set(buyer_open.keys()) | set(buyer_any.keys()):
        if k in buyer_open:
            buyers[k] = buyer_open[k][1]
        else:
            buyers[k] = buyer_any[k][1]
    return po_open_qty, buyers, po_details, any_trunc


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "erp_kit_check",
                "action": "erp_kit_check",
                "lock": "erp",
                "description": (
                    "确定性订单齐套/缺料核算工具（只读）：按生产领料计划待发（kc_mrp xqsl - sfsl）精准核算，"
                    "自动剔除顶层成品与 01* 自制件、排除已成品入库单（1002/1005）、合并 ERP 未审 1001 与 QMS 检验合格/回用未过账到料"
                    "（仅 newnuvo/nuvo，已审入库去重含 1001/1004/1005/1006/1012；非罗孚账套诚实标注未查 QMS）、"
                    "合并外协在途（kc_ddjh item_source='X' 且不含车间贴/K车间），"
                    "采购在途仅展示参考绝不抵扣并带出采购员。超出 max_plan_rows 默认硬拦截（RESULT_TRUNCATED）。"
                    "回复时口径说明必须严格照实复述工具返回的 applied_rules 与 warnings。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["orders"],
                    "properties": {
                        "db": {
                            "type": "string",
                            "enum": list(ALLOWED_DATABASES),
                            "description": "账套库：newnuvo=新罗孚（默认）、nuvo=老罗孚、maixu=迈旭、hangka=杭咖",
                        },
                        "orders": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": MAX_ORDERS,
                            "items": {"type": "string"},
                            "description": "必填：1~20 个生产订单号（如 [\"PO.211490\", \"PO.211488-4\"]）",
                        },
                        "products": {
                            "type": "array",
                            "maxItems": MAX_PRODUCTS,
                            "items": {"type": "string"},
                            "description": "可选：主成品料号白名单（精确匹配 m.m_item_no，防止同订单混入其他成品）",
                        },
                        "exact_order": {
                            "type": "boolean",
                            "description": "是否按订单号精确匹配（默认 true，防止 PO.211488-4 混入子单）",
                        },
                        "exclude_prefixes": {
                            "type": "array",
                            "maxItems": MAX_PREFIXES,
                            "items": {"type": "string"},
                            "description": "剔除的料号前缀列表，默认 [\"01\"]（车间自制半成品）",
                        },
                        "exclude_finished_orders": {
                            "type": "boolean",
                            "description": "是否排除已成品入库（1002/1005 审核）或已完成的订单成品（默认 true）",
                        },
                        "include_unposted_iqc": {
                            "type": "boolean",
                            "description": "是否计入未过账合格到料（ERP 未审 1001 + newnuvo/nuvo 下 QMS 合格/回用按已审 1001/1004/1005/1006/1012 去重，默认 true）",
                        },
                        "include_outsourcing": {
                            "type": "boolean",
                            "description": "是否将外协在途（kc_ddjh item_source='X' 且不含车间贴/K车间）计入可用抵扣（默认 true）",
                        },
                        "include_po_open": {
                            "type": "boolean",
                            "description": "是否查询未交采购订单作为参考（仅展示不抵扣，同时带出采购员，默认 true）",
                        },
                        "max_plan_rows": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": HARD_MAX_PLAN_ROWS,
                            "description": "kc_mrp 读取行数上限（默认 2000，最大 5000）",
                        },
                        "fail_on_truncate": {
                            "type": "boolean",
                            "description": "超过 max_plan_rows 时是否硬报错中止（默认 true，拒绝返回半截缺料表）",
                        },
                    },
                },
            }
        ]
    }


def _render_markdown(
    *,
    db: str,
    operator: str,
    orders_summary: list[dict[str, Any]],
    shortage_items: list[dict[str, Any]],
    covered_items: list[dict[str, Any]],
    applied_rules: dict[str, Any],
    warnings: list[str],
    summary: dict[str, Any],
) -> str:
    lines = [
        f"[确定性齐套/缺料核算 | {DB_LABELS[db]} | 操作员 {operator}]",
        f"结论：净缺料 **{summary['shortage_sku_count']}** 种 / 合计 **{summary['shortage_total_qty']}**；已覆盖待发 **{summary['covered_sku_count']}** 种（有效待发计划行 {summary['total_pending_rows']} 行）。",
    ]
    if orders_summary:
        lines.append("\n### 订单范围核对")
        lines.append("| 订单号 | 主成品 | MRP总行 | 待发行 | 计划量/完成 | 成品入库 | 排除 |")
        lines.append("|---|---|---:|---:|---|---:|---|")
        for o in orders_summary:
            lines.append(
                f"| {_md_cell(o['order_no'])} | {_md_cell(o['product_no'])} | {o['total_mrp_rows']} | {o['pending_mrp_rows']} "
                f"| {o['scsl']}/{o['wcsl']} | {o['finished_inbound_qty']} | {'是（已完工/已入库）' if o['excluded_as_finished'] else '否'} |"
            )

    if shortage_items:
        lines.append("\n### 净缺料明细")
        lines.append("| 料号 | 名称 | 用途（成品/父件） | 待发 | 有效库存 | 未过账到料 | 外协在途 | 净缺口 | 采购在途(参考) | 采购员 |")
        lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---|")
        for it in shortage_items:
            lines.append(
                f"| {_md_cell(it['item_no'])} | {_md_cell(it['item_name'])} | {_md_cell(it['parent_usage'])} | {it['pending_demand']} "
                f"| {it['available_stock']} | {it['unposted_iqc']} | {it['outsourcing_in_transit']} "
                f"| **{it['net_shortage']}** | {it['po_open_ref']} | {_md_cell(it['buyer'])} |"
            )
    else:
        lines.append("\n### 净缺料明细\n无净缺料（按 `待发 = 需求 - 已发` 核算，所有非排除待发行均已覆盖）。")

    if covered_items:
        lines.append("\n### 已覆盖待发核对")
        lines.append("| 料号 | 名称 | 用途 | 待发 | 有效库存 | 未过账 | 外协在途 | 覆盖来源 |")
        lines.append("|---|---|---|---:|---:|---:|---:|---|")
        for it in covered_items[:40]:
            lines.append(
                f"| {_md_cell(it['item_no'])} | {_md_cell(it['item_name'])} | {_md_cell(it['parent_usage'])} | {it['pending_demand']} "
                f"| {it['available_stock']} | {it['unposted_iqc']} | {it['outsourcing_in_transit']} | {_md_cell(it['coverage_note'])} |"
            )
        if len(covered_items) > 40:
            lines.append(f"（已省略其余 {len(covered_items) - 40} 行，完整明细见 JSON `covered_items`）")

    lines.append("\n### 实际执行口径（applied_rules，照实复述）")
    lines.append(
        f"- 需求口径：{applied_rules['demand_source']}（exact_order={applied_rules['exact_order']}，"
        f"剔除顶层成品={applied_rules['exclude_top_level_product']}，"
        f"剔除前缀={applied_rules['exclude_prefixes']}）"
    )
    lines.append(f"- 已成品入库排除：{'已执行' if applied_rules['exclude_finished_orders'] else '未开启'}")
    if applied_rules["unposted_iqc_qms_checked"]:
        posted_events_label = "/".join(applied_rules["unposted_iqc_posted_event_nos"]) or "无"
        qms_desc = (
            f"已查（近 {applied_rules['qms_iqc_lookback_days']}d）并按已审入库类型 {posted_events_label} "
            f"归一化单号（去前导零/去-N与*后缀）去重（ERP 已审 {ERP_POSTED_LOOKBACK_DAYS}d / 草稿 {ERP_DRAFT_LOOKBACK_DAYS}d）"
        )
    else:
        qms_desc = "未查（未执行 QMS 去重）"
    lines.append(
        f"- 未过账合格到料：ERP 未审 1001={'已查' if applied_rules['unposted_iqc_erp_checked'] else '未开启'}；"
        f"QMS 检验单={qms_desc}"
    )
    lines.append(f"- 外协在途：{'已计入抵扣' if applied_rules['include_outsourcing'] else '未计入'}（{applied_rules['outsourcing_rule']}）")
    lines.append(
        f"- 采购在途：{'已查询仅参考（po_open_deducted=false）' if applied_rules['po_open_checked'] else '未查询'}；"
        f"截断状态：truncated={applied_rules['truncated']}（上限 {applied_rules['max_plan_rows']} 行）"
    )
    if warnings:
        lines.append("\n### 告警（warnings）")
        for w in warnings:
            lines.append(f"- {w}")
    return "\n".join(lines)


def handle_request(
    req: dict[str, Any],
    *,
    pipe_query: PipeQueryFn | None = None,
    qms_query: QmsQueryFn | None = None,
) -> dict[str, Any]:
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    raw_args = req.get("arguments")
    if raw_args is None:
        args: dict[str, Any] = {}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        raise AdapterError("INVALID_ARG", "arguments must be an object.")
    raw_caller = req.get("caller")
    caller: dict[str, Any] = raw_caller if isinstance(raw_caller, dict) else {}

    unknown = sorted(set(args.keys()) - _ALLOWED_ARGS)
    if unknown:
        raise AdapterError("UNKNOWN_ARG", f"不支持的参数：{', '.join(unknown)}")

    raw_db = args.get("db")
    if raw_db is None or (isinstance(raw_db, str) and not raw_db.strip()):
        db = "newnuvo"
    elif isinstance(raw_db, str):
        db = raw_db.strip().lower()
    else:
        raise AdapterError("INVALID_DATABASE", f"不支持的账套：{raw_db!r}")
    if db not in ALLOWED_DATABASES:
        raise AdapterError("INVALID_DATABASE", f"不支持的账套：{db}（仅支持 newnuvo / nuvo / maixu / hangka）。")

    orders = _parse_str_list(args.get("orders"), name="orders", required=True, max_items=MAX_ORDERS, max_len=40)
    products = _parse_str_list(args.get("products"), name="products", required=False, max_items=MAX_PRODUCTS, max_len=40)
    exact_order = _parse_bool(args.get("exact_order"), True, "exact_order")
    if args.get("exclude_prefixes") is None:
        exclude_prefixes = ["01"]
    else:
        exclude_prefixes = _parse_str_list(
            args.get("exclude_prefixes"),
            name="exclude_prefixes",
            required=False,
            max_items=MAX_PREFIXES,
            max_len=12,
            pattern=_PREFIX_RE,
        )
    exclude_finished = _parse_bool(args.get("exclude_finished_orders"), True, "exclude_finished_orders")
    include_unposted = _parse_bool(args.get("include_unposted_iqc"), True, "include_unposted_iqc")
    include_outsourcing = _parse_bool(args.get("include_outsourcing"), True, "include_outsourcing")
    include_po_open = _parse_bool(args.get("include_po_open"), True, "include_po_open")
    max_plan_rows = _parse_max_plan_rows(args.get("max_plan_rows"))
    fail_on_truncate = _parse_bool(args.get("fail_on_truncate"), True, "fail_on_truncate")

    cfg = _load_config()
    bh, is_admin = _resolve_operator_bh(caller, cfg, db)

    pq = pipe_query or _default_pipe_query
    qq = qms_query or _default_qms_query
    _check_erp_permissions(pq, db, bh, is_admin)

    warnings: list[str] = []
    mrp_rows, truncated = _query_mrp_rows(
        pq,
        db,
        orders=orders,
        products=products,
        exact_order=exact_order,
        max_plan_rows=max_plan_rows,
        fail_on_truncate=fail_on_truncate,
    )
    if truncated:
        warnings.append(f"kc_mrp 行数超出 max_plan_rows={max_plan_rows}，因 fail_on_truncate=false 返回了截断结果，数字可能不完整。")

    # Aggregate order/product stats
    pair_stats: dict[tuple[str, str], dict[str, Any]] = {}
    for r in mrp_rows:
        ord_s = str(r[0] or "").strip()
        prod_s = str(r[1] or "").strip()
        item_s = str(r[3] or "").strip()
        xqsl = _to_dec(r[5])
        sfsl = _to_dec(r[6])
        key = (_norm_key(ord_s), _norm_key(prod_s))
        st = pair_stats.setdefault(
            key,
            {"order_no": ord_s, "product_no": prod_s, "total_mrp_rows": 0, "pending_mrp_rows": 0},
        )
        st["total_mrp_rows"] += 1
        if xqsl > sfsl and _norm_key(item_s) != _norm_key(prod_s) and not _excluded_by_prefix(item_s, exclude_prefixes):
            st["pending_mrp_rows"] += 1

    pair_orders = sorted({v["order_no"] for v in pair_stats.values() if v["order_no"]})
    if not pair_stats:
        warnings.append("kc_mrp 中未查到匹配订单/主成品的计划行，请核对订单号与账套。")

    finished_keys: set[tuple[str, str]] = set()
    plan_info: dict[tuple[str, str], dict[str, Any]] = {}
    inbound_qty: dict[tuple[str, str], Decimal] = {}
    if exclude_finished and pair_orders:
        plan_info, inbound_qty, tr_fin = _query_finished_state(
            pq,
            db,
            pair_orders,
            set(pair_stats.keys()),
            fail_on_truncate=fail_on_truncate,
            warnings=warnings,
        )
        truncated = truncated or tr_fin
        for key in pair_stats:
            pinfo = plan_info.get(key) or {"scsl": Decimal("0"), "wcsl": Decimal("0"), "statuses": set()}
            inb = inbound_qty.get(key, Decimal("0"))
            scsl: Decimal = pinfo["scsl"]
            statuses: set[str] = pinfo["statuses"]
            if inb > 0 and scsl <= 0:
                warnings.append(
                    f"订单成品 {pair_stats[key]['order_no']}/{pair_stats[key]['product_no']} 存在成品入库 {inb}，但 kc_ddjh 缺失计划量，未自动整单排除，请人工核对。"
                )
            is_done = (inb > 0 and scsl > 0 and inb >= scsl) or (bool(statuses) and statuses <= CLOSED_PLAN_STATUSES)
            if is_done:
                finished_keys.add(key)

    orders_summary: list[dict[str, Any]] = []
    for key in sorted(pair_stats.keys()):
        st = pair_stats[key]
        pinfo = plan_info.get(key) or {"scsl": Decimal("0"), "wcsl": Decimal("0"), "statuses": set()}
        orders_summary.append(
            {
                "order_no": st["order_no"],
                "product_no": st["product_no"],
                "total_mrp_rows": st["total_mrp_rows"],
                "pending_mrp_rows": st["pending_mrp_rows"],
                "scsl": _to_num(pinfo["scsl"]),
                "wcsl": _to_num(pinfo["wcsl"]),
                "finished_inbound_qty": _to_num(inbound_qty.get(key, Decimal("0"))),
                "excluded_as_finished": key in finished_keys,
            }
        )

    # Aggregate pending demand by item_no
    demand_by_item: dict[str, dict[str, Any]] = {}
    total_pending_rows = 0
    for r in mrp_rows:
        ord_s = str(r[0] or "").strip()
        prod_s = str(r[1] or "").strip()
        parent_s = str(r[2] or "").strip()
        item_s = str(r[3] or "").strip()
        item_name = str(r[4] or "").strip()
        xqsl = _to_dec(r[5])
        sfsl = _to_dec(r[6])
        pend = xqsl - sfsl
        if pend <= 0 or not item_s:
            continue
        pair_k = (_norm_key(ord_s), _norm_key(prod_s))
        if pair_k in finished_keys:
            continue
        if _norm_key(item_s) == _norm_key(prod_s):
            continue
        if _excluded_by_prefix(item_s, exclude_prefixes):
            continue
        total_pending_rows += 1
        ik = _norm_key(item_s)
        rec = demand_by_item.setdefault(
            ik,
            {
                "item_no": item_s,
                "item_name": item_name,
                "pending_demand": Decimal("0"),
                "usages": set(),
            },
        )
        if not rec["item_name"] and item_name:
            rec["item_name"] = item_name
        rec["pending_demand"] += pend
        usage = f"{ord_s}/{prod_s}" + (f"→{parent_s}" if parent_s and _norm_key(parent_s) != _norm_key(prod_s) else "")
        rec["usages"].add(usage)

    active_items = sorted(demand_by_item[k]["item_no"] for k in demand_by_item)
    stock_map: dict[str, dict[str, Any]] = {}
    if active_items:
        stock_map, tr_stk = _query_stock(pq, db, active_items, fail_on_truncate=fail_on_truncate, warnings=warnings)
        truncated = truncated or tr_stk

    posted_dj: set[tuple[str, str]] = set()
    erp_draft_qty: dict[str, Decimal] = {}
    erp_draft_dj: set[tuple[str, str]] = set()
    erp_draft_details: dict[str, list[dict[str, Any]]] = {}
    erp_iqc_checked = False
    qms_checked = False
    qms_db_used: str | None = None
    qms_qty: dict[str, Decimal] = {}
    qms_details: dict[str, list[dict[str, Any]]] = {}

    if include_unposted and active_items:
        posted_dj, erp_draft_qty, erp_draft_dj, erp_draft_details, tr_1001 = _query_erp_1001(
            pq, db, active_items, fail_on_truncate=fail_on_truncate, warnings=warnings
        )
        truncated = truncated or tr_1001
        erp_iqc_checked = True
        if db in QMS_ELIGIBLE_DBS:
            other_posted_dj, tr_other = _query_erp_other_posted_dj(
                pq, db, active_items, fail_on_truncate=fail_on_truncate, warnings=warnings
            )
            truncated = truncated or tr_other
            posted_dj.update(other_posted_dj)
            q_res = qq(active_items)
            if isinstance(q_res, dict) and q_res.get("ok") is True:
                qms_checked = True
                raw_qdb = q_res.get("db")
                if isinstance(raw_qdb, str) and raw_qdb.strip():
                    qms_db_used = raw_qdb.strip()
                else:
                    try:
                        qms_db_used = _resolve_qms_db()
                    except ValueError:
                        qms_db_used = None
                seen_qms_dj: set[tuple[str, str]] = set()
                for qr in q_res.get("rows") or []:
                    if not isinstance(qr, (list, tuple)) or len(qr) < 7:
                        continue
                    item_k = _norm_key(qr[0])
                    dj_raw = str(qr[1] or "").strip()
                    arrive_dt = _parse_dt(qr[2])
                    qty_total = _to_dec(qr[3])
                    qty_ok = _to_dec(qr[4])
                    result_txt = str(qr[5] or "").strip()
                    disp_txt = str(qr[6] or "").strip()
                    if qty_ok > 0:
                        usable = qty_ok
                    elif result_txt == "合格":
                        usable = qty_total
                    else:
                        warnings.append(
                            f"QMS 物料 {qr[0]}（送货单 {dj_raw or '空'}，{result_txt}/{disp_txt}，总数 {_fmt_qty(qty_total)}）"
                            "合格数为 0，未自动计入未过账可用量，请人工核定。"
                        )
                        continue
                    if usable <= 0:
                        continue
                    dj_keys = _dj_dedup_keys(dj_raw)
                    if dj_keys:
                        if any(
                            (item_k, k) in posted_dj or (item_k, k) in erp_draft_dj or (item_k, k) in seen_qms_dj
                            for k in dj_keys
                        ):
                            continue
                        for k in dj_keys:
                            seen_qms_dj.add((item_k, k))
                    else:
                        stk_upd = (stock_map.get(item_k) or {}).get("update_dt")
                        if stk_upd is not None and (arrive_dt is None or arrive_dt <= stk_upd):
                            continue
                    qms_qty[item_k] = qms_qty.get(item_k, Decimal("0")) + usable
                    qms_details.setdefault(item_k, []).append(
                        {
                            "source": "qms_iqc",
                            "dj_no": dj_raw,
                            "date": str(qr[2] or "").strip(),
                            "qty": _to_num(usable),
                            "result": result_txt,
                            "disposition": disp_txt,
                        }
                    )
            else:
                q_err = _sanitize(str((q_res or {}).get("error") or "QMS 不可用"))
                warnings.append(f"QMS 未过账合格到料未核查成功（{q_err}），本次仅计入 ERP 未审 1001 草稿。")
        else:
            warnings.append(f"QMS 检验库仅对应罗孚账套（newnuvo/nuvo），当前账套 {DB_LABELS[db]} 未跨库查询 QMS，仅计入 ERP 未审 1001 草稿。")

    outsourcing_qty: dict[str, Decimal] = {}
    workshop_qty: dict[str, Decimal] = {}
    ddjh_details: dict[str, list[dict[str, Any]]] = {}
    if include_outsourcing and active_items:
        outsourcing_qty, workshop_qty, ddjh_details, tr_sup = _query_ddjh_supply(
            pq, db, active_items, fail_on_truncate=fail_on_truncate, warnings=warnings
        )
        truncated = truncated or tr_sup

    po_open_qty: dict[str, Decimal] = {}
    buyers: dict[str, str] = {}
    po_details: dict[str, list[dict[str, Any]]] = {}
    po_open_checked = False
    if include_po_open and active_items:
        po_open_qty, buyers, po_details, tr_po = _query_po_open_and_buyer(
            pq, db, active_items, fail_on_truncate=fail_on_truncate, warnings=warnings
        )
        truncated = truncated or tr_po
        po_open_checked = True

    shortage_items: list[dict[str, Any]] = []
    covered_items: list[dict[str, Any]] = []
    shortage_total = Decimal("0")

    for ik in sorted(demand_by_item.keys()):
        d = demand_by_item[ik]
        pend_q: Decimal = d["pending_demand"]
        stk_rec = stock_map.get(ik) or {}
        stk_ava = max(Decimal("0"), stk_rec.get("stock_ava", Decimal("0")))
        unposted_q = erp_draft_qty.get(ik, Decimal("0")) + qms_qty.get(ik, Decimal("0"))
        out_q = outsourcing_qty.get(ik, Decimal("0"))
        wip_q = workshop_qty.get(ik, Decimal("0"))
        eff_supply = stk_ava + unposted_q + out_q
        gap = max(Decimal("0"), pend_q - eff_supply)
        buyer = buyers.get(ik) or "无采购记录"
        po_ref_q = po_open_qty.get(ik, Decimal("0"))
        usage_str = "；".join(sorted(d["usages"]))
        entry: dict[str, Any] = {
            "item_no": d["item_no"],
            "item_name": d["item_name"],
            "parent_usage": usage_str,
            "pending_demand": _to_num(pend_q),
            "available_stock": _to_num(stk_ava),
            "stock_now": _to_num(stk_rec.get("stock_now", Decimal("0"))),
            "unposted_iqc": _to_num(unposted_q),
            "unposted_iqc_details": erp_draft_details.get(ik, []) + qms_details.get(ik, []),
            "outsourcing_in_transit": _to_num(out_q),
            "workshop_wip_ref": _to_num(wip_q),
            "ddjh_details": ddjh_details.get(ik, []),
            "effective_supply": _to_num(eff_supply),
            "net_shortage": _to_num(gap),
            "po_open_ref": _to_num(po_ref_q),
            "po_open_details": po_details.get(ik, []),
            "buyer": buyer,
        }
        if gap > 0:
            shortage_total += gap
            shortage_items.append(entry)
        else:
            sources: list[str] = []
            if stk_ava >= pend_q:
                sources.append(f"库存覆盖({_fmt_qty(stk_ava)})")
            else:
                if stk_ava > 0:
                    sources.append(f"库存({_fmt_qty(stk_ava)})")
                if unposted_q > 0:
                    sources.append(f"未过账到料({_fmt_qty(unposted_q)})")
                if out_q > 0:
                    sources.append(f"外协在途({_fmt_qty(out_q)})")
            entry["coverage_note"] = " + ".join(sources) or "已覆盖"
            covered_items.append(entry)

    shortage_items.sort(key=lambda x: (-float(x["net_shortage"]), x["item_no"]))
    applied_rules: dict[str, Any] = {
        "db": db,
        "orders": orders,
        "products": products,
        "exact_order": exact_order,
        "demand_source": "kc_mrp pending (xqsl - sfsl)",
        "exclude_top_level_product": True,
        "exclude_prefixes": exclude_prefixes,
        "exclude_finished_orders": exclude_finished,
        "include_unposted_iqc": include_unposted,
        "unposted_iqc_erp_checked": erp_iqc_checked,
        "unposted_iqc_posted_event_nos": list(INBOUND_DEDUP_EVENT_NOS) if qms_checked else [],
        "unposted_iqc_qms_checked": qms_checked,
        "qms_iqc_lookback_days": QMS_IQC_LOOKBACK_DAYS if qms_checked else None,
        "dj_no_canonical_dedup": bool(qms_checked),
        "qms_db": qms_db_used if qms_checked else None,
        "include_outsourcing": include_outsourcing,
        "outsourcing_rule": "kc_ddjh item_source='X' 且 remark 不含「车间贴/K车间」，状态属于 发料/已排定/已编制",
        "po_open_checked": po_open_checked,
        "po_open_deducted": False,
        "max_plan_rows": max_plan_rows,
        "fail_on_truncate": fail_on_truncate,
        "truncated": truncated,
    }
    summary: dict[str, Any] = {
        "shortage_sku_count": len(shortage_items),
        "shortage_total_qty": _to_num(shortage_total),
        "covered_sku_count": len(covered_items),
        "total_pending_rows": total_pending_rows,
        "excluded_order_count": len(finished_keys),
    }
    text = _render_markdown(
        db=db,
        operator=bh,
        orders_summary=orders_summary,
        shortage_items=shortage_items,
        covered_items=covered_items,
        applied_rules=applied_rules,
        warnings=warnings,
        summary=summary,
    )
    return {
        "ok": True,
        "tool": "erp_kit_check",
        "db": db,
        "operator": bh,
        "truncated": truncated,
        "applied_rules": applied_rules,
        "warnings": warnings,
        "orders_summary": orders_summary,
        "shortage_items": shortage_items,
        "covered_items": covered_items,
        "summary": summary,
        "text": text,
    }


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
