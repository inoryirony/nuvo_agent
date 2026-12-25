#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter wrapping legacy `erp_purchase_inbound_tool.ts`.

Exposes `erp_purchase_inbound` (lock=`erp_write`, `dry_run_when={"commit": False}`) for:
  - `action="po_lines"`: read-only PO lines, remaining receivable qty, and warehouse location risk check
  - `action="create"`: atomic purchase receiving (`010718`) + 1001 purchase inbound draft (`011001`, `新单`)
Follows Draft-Only policy: never audits or posts inventory.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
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
from adapters._two_phase import (  # noqa: E402
    AdapterError,
    TwoPhaseGuard,
    require_dm_only,
    run_exec_cli,
)
from adapters.erp._erp_cli import (  # noqa: E402
    ALLOWED_DATABASES,
    extract_wecom_map_bh,
    powershell_bin,
    resolve_erp_bh,
    run_tx_plan_via_ps,
)
from services.sksoft_erp.erp_sql import (  # noqa: E402
    build_po_inbound_new_plan,
    validate_tx_plan_size,
)

DEFAULT_CONFIG = r"D:\work\sksoft-erp\prompt\erp-agent-config.json"
DEFAULT_ROOT = r"D:\work\sksoft-erp"
DEFAULT_PIPE_PATH = r"\\.\pipe\erp-exec"
DB_LABELS: dict[str, str] = {
    "newnuvo": "新罗孚（newnuvo）",
    "nuvo": "老罗孚（nuvo）",
    "maixu": "迈旭（maixu）",
    "hangka": "杭咖（hangka）",
}
ENSURE_TIMEOUT_S = 30.0
EXEC_TIMEOUT_S = 60.0
PIPE_TIMEOUT_S = 12.0
ALLOWED_ACTIONS = ("po_lines", "create")
PREVIEW_PREFIX = "ppinb"
PREVIEW_TTL_SEC = 300
_KNOWN_PREVIEW_PREFIXES: tuple[str, ...] = (
    "ppo",
    "pspick",
    "ppinb",
    "pplan",
    "pstock",
    "p2001",
    "ppoc",
    "pmrp",
    "pcgp",
    "pproc",
    "ppat",
    "ptrk",
    "pqa",
)

_ALLOWED_ARGS = frozenset(
    {
        "action",
        "db",
        "po_no",
        "warehouse",
        "item_filter",
        "delivery_no",
        "dept_no",
        "remark",
        "items",
        "allow_over",
        "allow_loc_mismatch",
        "commit",
        "preview_token",
        "note",
    }
)
_ITEM_ALLOWED_ARGS = frozenset({"po_xh", "qty", "location"})
_PO_NO_RE = re.compile(r"^[A-Za-z0-9._-]{1,20}$")
_WH_RE = re.compile(r"^[A-Za-z0-9_-]{1,20}$")
_DEPT_RE = re.compile(r"^[A-Za-z0-9_-]{1,20}$")
_BH_RE = re.compile(r"^[A-Za-z0-9_-]{1,20}$")
_FILTER_BAD_RE = re.compile(r"[\r\n\0'\"]")
_DELIV_BAD_RE = re.compile(r"[;\r\n\0'\"`$]")
_LOC_BAD_RE = re.compile(r"[;,:\r\n\0'\"`$]")
_CTRL_LINE_RE = re.compile(r"[\r\n\0]")
_RKD_RE = re.compile(r"^s\d{9}$", re.IGNORECASE)
_DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`]+")
_CHANNEL_FILE_RE = re.compile(
    r"\b(?:erp-bridge\.ps1|erp\.ps1|write-log\.jsonl|erp-wecom-map\.json|tx-plan)\b|(?:^|(?<=\s))-PlanFile\b",
    re.IGNORECASE,
)
_TABLE_NAME_RE = re.compile(
    r"\b(?:jc_itemdata|kc_account_master|kc_account_detail|kc_kczz|cg_accept_account|"
    r"cg_stock_master|cg_stock_detail|kc_warehouse|rs_dept|xt_yhqx|xt_rz|"
    r"sc_gd_master|sc_gd_detail|sc_gd_bom)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PurchaseInboundConfig:
    write_enabled: bool
    group_write_enabled: bool
    allow_ids: frozenset[str]
    protected_ops: frozenset[str]
    bridge_path: Path
    erp_cli_path: Path
    sessions_dir: Path
    root_dir: Path


_CFG_CACHE: dict[str, tuple[int, int, PurchaseInboundConfig]] = {}


def _load_config() -> PurchaseInboundConfig | None:
    cfg_path = Path((os.environ.get("DWS_AGENT_CONFIG") or DEFAULT_CONFIG).strip())
    try:
        st = cfg_path.stat()
    except OSError:
        return None
    key = str(cfg_path)
    cached = _CFG_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    try:
        parsed = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None

    features = parsed.get("features") if isinstance(parsed.get("features"), dict) else {}
    allow_ids: set[str] = set()
    for section in (parsed.get("admin"), parsed.get("purchase_inbound_allowlist")):
        if not isinstance(section, dict):
            continue
        for field in ("dingtalk_ids", "wecom_ids"):
            arr = section.get(field)
            if isinstance(arr, list):
                for val in arr:
                    s = str(val or "").strip()
                    if s:
                        allow_ids.add(s)

    protected_ops: set[str] = {"mll", "agent001"}
    raw_prot = parsed.get("protected_ops")
    if isinstance(raw_prot, list):
        for val in raw_prot:
            s = str(val or "").strip().lower()
            if s:
                protected_ops.add(s)

    paths = parsed.get("paths") if isinstance(parsed.get("paths"), dict) else {}
    root_dir = Path(str(paths.get("root") or DEFAULT_ROOT))
    cfg = PurchaseInboundConfig(
        write_enabled=features.get("write") is True,
        group_write_enabled=features.get("group_write") is True,
        allow_ids=frozenset(allow_ids),
        protected_ops=frozenset(protected_ops),
        bridge_path=Path(str(paths.get("bridge") or (root_dir / "erp-bridge.ps1"))),
        erp_cli_path=Path(str(paths.get("erp_cli") or (root_dir / "erp.ps1"))),
        sessions_dir=Path(str(paths.get("sessions_dir") or (root_dir / "sessions"))),
        root_dir=root_dir,
    )
    _CFG_CACHE[key] = (st.st_mtime_ns, st.st_size, cfg)
    return cfg


_PS_ENV_KEYS: tuple[str, ...] = (
    "DWS_AGENT_CONFIG",
    "DWS_ERP_WECOM_MAP",
    "NUVO_ERP_ROOT",
    "NUVO_ERP_WECOM_MAP",
    "NUVO_POWERSHELL_BIN",
)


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


def _resolve_operator_bh(caller: dict[str, Any], cfg: PurchaseInboundConfig, db: str) -> str:
    channel, raw_cid, bare_cid = _caller_identity(caller)
    explicit = (os.environ.get("DWS_ERP_WECOM_MAP") or "").strip()
    script_raw = (os.environ.get("DWS_ERP_QUERY_SCRIPT") or "").strip()
    if explicit:
        map_path = Path(explicit)
    elif script_raw:
        map_path = Path(script_raw).resolve().parent.parent / "erp-wecom-map.json"
    else:
        map_path = cfg.root_dir / "erp-wecom-map.json"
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
                    raise AdapterError("UNBOUND_ERP_ACCOUNT", "当前账号尚未绑定个人 ERP 操作员，无法开具采购入库单。")
                raw_dbs = ent.get("dbs") if isinstance(ent, dict) else None
                if isinstance(raw_dbs, list):
                    norm_dbs = {str(d).strip().lower() for d in raw_dbs if str(d).strip()}
                    if norm_dbs and db not in norm_dbs:
                        raise AdapterError("UNBOUND_ERP_ACCOUNT", f"当前账号未授权访问账套 {db!r}。")
                if not _BH_RE.match(bh) or bh.startswith("-"):
                    raise AdapterError("INVALID_ERP_ACCOUNT", "绑定的 ERP 操作员编号格式异常，已拒绝。")
                return bh

    if "account" in caller or "accounts" in caller:
        bh = resolve_erp_bh(caller, db)
        if not _BH_RE.match(bh) or bh.startswith("-"):
            raise AdapterError("INVALID_ERP_ACCOUNT", "绑定的 ERP 操作员编号格式异常，已拒绝。")
        return bh

    raise AdapterError("UNBOUND_ERP_ACCOUNT", "当前账号尚未绑定个人 ERP 操作员，无法开具采购入库单。")


def _check_access(caller: dict[str, Any], db: str) -> tuple[PurchaseInboundConfig, str]:
    cfg = _load_config()
    if cfg is None:
        raise AdapterError("CONFIG_UNAVAILABLE", "采购入库配置缺失或无法解析，已拒绝执行。")
    if not cfg.write_enabled:
        raise AdapterError("WRITE_DISABLED", "ERP 写入总开关已关闭，暂不可办理采购收货入库。")
    if caller.get("synthetic") is True:
        raise AdapterError("DM_ONLY", "合成会话不允许写入 ERP。")

    channel, raw_cid, bare_cid = _caller_identity(caller)
    if not bare_cid:
        raise AdapterError("MISSING_CALLER", "未识别当前会话发件人身份，无法执行。")
    if not cfg.group_write_enabled:
        require_dm_only(caller, message="采购收货入库仅限私聊办理，群聊禁止写入。")
    allow_match = (
        f"{channel}:{bare_cid}" in cfg.allow_ids
        or (raw_cid != bare_cid and ":" in raw_cid and raw_cid in cfg.allow_ids)
        or (is_bare_id_allowed_for_channel(channel, bare_cid) and bare_cid in cfg.allow_ids)
    )
    if not allow_match:
        raise AdapterError("NOT_ALLOWLISTED", "当前账号不在采购收货入库试点名单中，按现有岗位口径未开放。")

    bh = _resolve_operator_bh(caller, cfg, db)
    if bh.lower() in cfg.protected_ops:
        raise AdapterError("PROTECTED_OPERATOR", "受保护的管理/服务账号不可用于自动化开具入库单，请使用个人业务账号。")
    if not cfg.bridge_path.is_file() or not cfg.erp_cli_path.is_file():
        raise AdapterError("ERP_CHANNEL_MISSING", "宿主机 ERP 执行通道文件缺失，请联系管理员检查部署。")
    return cfg, bh


def _clean_child_env() -> dict[str, str]:
    return build_safe_subprocess_env(allowed_keys=_PS_ENV_KEYS)


def _format_decimal(value: float | int) -> str:
    d = Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _sql_lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _sanitize_output(raw: str) -> str:
    s = raw.replace("\r\n", "\n")
    s = _DRIVE_PATH_RE.sub("[internal-path]", s)
    s = _CHANNEL_FILE_RE.sub("[erp-channel]", s)
    s = _TABLE_NAME_RE.sub("ERP业务表", s)
    return s.strip()


def _default_ps_runner(script_path: Path, args: list[str], timeout_s: float) -> tuple[int, str]:
    cmd = [
        powershell_bin(),
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
        *args,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_s,
            env=_clean_child_env(),
            cwd=str(script_path.parent),
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return -1, f"执行异常：命令超时（{timeout_s:g}s）：{exc}"
    except OSError as exc:
        return -1, f"执行异常：{exc}"
    combined = "\n".join(p for p in (decode_ps_bytes(proc.stdout).strip(), decode_ps_bytes(proc.stderr).strip()) if p)
    return int(proc.returncode), combined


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
        "error": _sanitize_output(str(last_err or "ERP 查询通道暂不可用")),
    }


def _default_pipe_query(db: str, sql: str, max_rows: int) -> dict[str, Any]:
    pipe_path = (os.environ.get("DWS_ERP_PIPE_PATH") or DEFAULT_PIPE_PATH).strip()
    payload = (
        json.dumps(
            {
                "id": f"pi-{int(time.time() * 1000)}-{secrets.token_hex(3)}",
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


def _make_guard(cfg: PurchaseInboundConfig) -> TwoPhaseGuard:
    raw = (os.environ.get("NUVO_ERP_PURCHASE_INBOUND_PREVIEW_STORE") or "").strip()
    store_path = Path(raw) if raw else (cfg.root_dir / "state" / "erp_purchase_inbound_preview_used.json")
    return TwoPhaseGuard(
        prefix=PREVIEW_PREFIX,
        used_store_path=store_path,
        ttl_sec=PREVIEW_TTL_SEC,
        retention_sec=3600,
        known_prefixes=_KNOWN_PREVIEW_PREFIXES,
    )


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _to_float(raw: str) -> float:
    try:
        v = float(raw)
    except ValueError:
        return 0.0
    return v if math.isfinite(v) else 0.0


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "erp_purchase_inbound",
                "action": "erp_purchase_inbound",
                "lock": "erp_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "以当前私聊发件人绑定的个人 ERP 操作员身份办理『采购收货 + 1001 采购入库新单草稿』（010718 + 011001）：\n"
                    "A) action='po_lines'：只读查询某采购订单（PO）的明细行、待收余量、单价与目标仓现存货位。\n"
                    "B) action='create'：在同一事务内同步生成采购收货记录与『新单』状态的 1001 采购入库单。\n"
                    "Draft-Only 红线：默认 commit=false（DRY-RUN 回滚）；commit=true 必须于下一轮传入预演签发的 preview_token 及 4~200 字单行确认说明 note（严禁同轮自批），绝不自动审核扣账。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action", "po_no"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(ALLOWED_ACTIONS),
                            "description": "po_lines=只读查询采购单明细及待收余量/货位；create=生成采购收货与1001采购入库新单草稿",
                        },
                        "db": {
                            "type": "string",
                            "enum": list(ALLOWED_DATABASES),
                            "description": "账套库：newnuvo=新罗孚（默认）、nuvo=老罗孚、maixu=迈旭、hangka=杭咖",
                        },
                        "po_no": {"type": "string", "description": "采购订单号（如 2026003089）"},
                        "warehouse": {"type": "string", "description": "入库仓库编码（默认 01 元器件仓库）"},
                        "item_filter": {"type": "string", "description": "action=po_lines 可选：按料号或品名关键字筛选"},
                        "delivery_no": {"type": "string", "description": "action=create 必填：供应商送货单号"},
                        "dept_no": {"type": "string", "description": "action=create 可选：部门编码（默认 0111 采购部）"},
                        "remark": {"type": "string", "description": "action=create 可选：单据备注"},
                        "items": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 100,
                            "description": "action=create 必填：入库明细行数组（1~100 行）",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["po_xh", "qty"],
                                "properties": {
                                    "po_xh": {"type": "integer", "description": "采购订单行号（来自 po_lines）"},
                                    "qty": {"type": "number", "description": "本次实收/实入数量（必须大于 0）"},
                                    "location": {"type": "string", "description": "可选：目标货位"},
                                },
                            },
                        },
                        "allow_over": {"type": "boolean", "description": "action=create 可选：是否允许超额收货（默认 false）"},
                        "allow_loc_mismatch": {"type": "boolean", "description": "action=create 可选：是否允许覆盖现有货位（默认 false）"},
                        "commit": {"type": "boolean", "description": "action=create 可选：false=DRY-RUN 预演（默认）；true=正式生成新单草稿"},
                        "preview_token": {
                            "type": "string",
                            "description": "action=create 且 commit=true 时必填：由 commit=false 预演签发的单次令牌（不可同轮自批）",
                        },
                        "note": {"type": "string", "description": "commit=true 必填：4~200 字单行审批/确认说明"},
                    },
                },
            }
        ]
    }


def _handle_po_lines(
    args: dict[str, Any],
    db: str,
    po_no: str,
    warehouse: str,
    bh: str,
    pipe_query: Callable[[str, str, int], dict[str, Any]],
) -> dict[str, Any]:
    raw_filter = args.get("item_filter")
    item_filter = ""
    if raw_filter is not None:
        if not isinstance(raw_filter, str):
            raise AdapterError("INVALID_ARG", "参数错误：item_filter 必须为字符串。")
        item_filter = raw_filter.strip()
        if len(item_filter) > 40 or item_filter.startswith("-") or _FILTER_BAD_RE.search(item_filter):
            raise AdapterError("INVALID_ARG", "参数错误：item_filter 格式无效。")

    extra_where = (
        f" AND (RTRIM(d.item_no) LIKE {_sql_lit('%' + item_filter + '%')} "
        f"OR RTRIM(ISNULL(i.item_name,'')) LIKE {_sql_lit('%' + item_filter + '%')})"
        if item_filter
        else ""
    )
    sql = (
        "SELECT TOP 201\n"
        "  RTRIM(m.stock_no) AS po_no,\n"
        "  RTRIM(ISNULL(m.status,'')) AS po_status,\n"
        "  RTRIM(ISNULL(m.client_no,'')) AS client_no,\n"
        "  RTRIM(ISNULL(s.client_name,'')) AS supplier_name,\n"
        "  RTRIM(ISNULL(m.money_code,'')) AS money_code,\n"
        "  RTRIM(ISNULL(m.stock_man,'')) AS stock_man,\n"
        "  d.record AS po_xh,\n"
        "  RTRIM(d.item_no) AS item_no,\n"
        "  RTRIM(ISNULL(i.item_name,'')) AS item_name,\n"
        "  COALESCE(NULLIF(RTRIM(ISNULL(d.unit,'')), ''), RTRIM(ISNULL(i.unit,'')), '') AS unit,\n"
        "  ISNULL(d.amount, 0) AS po_qty,\n"
        "  ISNULL(d.delivery_amount, 0) AS delivered_qty,\n"
        "  ISNULL((SELECT SUM(ISNULL(a.should_amount,0)) FROM cg_accept_account a WHERE RTRIM(a.stock_no)=RTRIM(d.stock_no) AND a.stock_xh=d.record AND RTRIM(ISNULL(a.status,'')) IN ('新单','可入库','检验') AND ISNULL(a.should_amount,0) > 0), 0) AS pend_qty,\n"
        "  COALESCE(NULLIF(d.price_tax, 0), NULLIF(d.price, 0), 0) AS price,\n"
        "  RTRIM(ISNULL(d.status,'')) AS line_status,\n"
        f"  ISNULL((SELECT COUNT(*) FROM kc_kczz k WHERE k.warehouse={_sql_lit(warehouse)} AND k.item_no=d.item_no), 0) AS loc_rows,\n"
        f"  ISNULL((SELECT MIN(RTRIM(ISNULL(k.location,''))) FROM kc_kczz k WHERE k.warehouse={_sql_lit(warehouse)} AND k.item_no=d.item_no), '') AS erp_loc,\n"
        "  RTRIM(ISNULL(i.whlocation,'')) AS default_loc\n"
        "FROM cg_stock_master m\n"
        "JOIN cg_stock_detail d ON m.stock_no = d.stock_no\n"
        "JOIN jc_itemdata i ON d.item_no = i.item_no\n"
        "LEFT JOIN cg_supply_info s ON m.client_no = s.client_no\n"
        f"WHERE RTRIM(m.stock_no) = {_sql_lit(po_no)}{extra_where}\n"
        "ORDER BY d.record"
    )

    res = pipe_query(db, sql, 201)
    if not res.get("ok"):
        raise AdapterError(
            "ERP_QUERY_ERROR",
            f"查询采购单明细失败：{_sanitize_output(str(res.get('error') or '未知错误'))}",
        )
    raw_rows = res.get("rows")
    rows: list[Any] = raw_rows if isinstance(raw_rows, list) else []
    if len(rows) > 200 or res.get("truncated"):
        raise AdapterError(
            "RESULT_TRUNCATED",
            f"采购单「{po_no}」明细超过 200 行上限，已中止以防遗漏行项目。",
        )
    raw_cols = res.get("cols")
    cols: list[Any] = raw_cols if isinstance(raw_cols, list) else []
    if not rows:
        text = f"未在 {DB_LABELS[db]} 查到采购单「{po_no}」的明细行。"
        return {
            "ok": True,
            "tool": "erp_purchase_inbound",
            "action": "po_lines",
            "db": db,
            "po_no": po_no,
            "warehouse": warehouse,
            "operator": bh,
            "rows": [],
            "cols": cols,
            "text": text,
        }

    idx = {str(c).lower(): i for i, c in enumerate(cols)}

    def _get(row: list[Any], key: str) -> str:
        pos = idx.get(key)
        if pos is None or pos >= len(row) or row[pos] is None:
            return ""
        return str(row[pos]).strip()

    first = rows[0]
    lines = [
        f"【采购单明细核对 | {DB_LABELS[db]} | 仓库 {warehouse} | 操作员 {bh}】",
        f"PO号：{_get(first, 'po_no')} | 状态：{_get(first, 'po_status')} | 供应商：{_get(first, 'supplier_name')}（{_get(first, 'client_no')}）| 币种：{_get(first, 'money_code')} | 采购员：{_get(first, 'stock_man')}",
        "",
        "| 行号(po_xh) | 料号 | 品名 | 单位 | 订购数 | 已入库 | 在检/待审 | 剩余可收 | 单价 | 现存货位 | 行状态 | 风险 |",
        "|---:|---|---|---|---:|---:|---:|---:|---:|---|---|---|",
    ]
    for r in rows:
        po_qty = _to_float(_get(r, "po_qty"))
        deliv = _to_float(_get(r, "delivered_qty"))
        pend = _to_float(_get(r, "pend_qty"))
        rem = max(0.0, round((po_qty - deliv - pend) * 10000) / 10000)
        loc_rows = int(_to_float(_get(r, "loc_rows")))
        erp_loc = _get(r, "erp_loc") or _get(r, "default_loc") or "(空)"
        risk = f"⚠️多货位({loc_rows})禁自动入库" if loc_rows > 1 else "首次入该仓" if loc_rows == 0 else "OK"
        lines.append(
            f"| {_get(r, 'po_xh')} | {_get(r, 'item_no')} | {_get(r, 'item_name')} | {_get(r, 'unit')} "
            f"| {_format_decimal(po_qty)} | {_format_decimal(deliv)} | {_format_decimal(pend)} | {_format_decimal(rem)} "
            f"| {_get(r, 'price')} | {erp_loc} | {_get(r, 'line_status')} | {risk} |"
        )
    return {
        "ok": True,
        "tool": "erp_purchase_inbound",
        "action": "po_lines",
        "db": db,
        "po_no": po_no,
        "warehouse": warehouse,
        "operator": bh,
        "rows": rows,
        "cols": cols,
        "text": "\n".join(lines),
    }


def handle_request(
    req: dict[str, Any],
    *,
    ps_runner: Callable[[Path, list[str], float], tuple[int, str]] | None = None,
    pipe_query: Callable[[str, str, int], dict[str, Any]] | None = None,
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
        raise AdapterError("INVALID_DATABASE", f"参数错误：不支持的账套「{raw_db}」。")
    if db not in ALLOWED_DATABASES:
        raise AdapterError("INVALID_DATABASE", f"参数错误：不支持的账套「{db}」。")

    cfg, bh = _check_access(caller, db)

    raw_action = args.get("action")
    if not isinstance(raw_action, str) or raw_action.strip() not in ALLOWED_ACTIONS:
        raise AdapterError("INVALID_ARG", f"参数错误：不支持的操作类型「{raw_action}」。")
    action = raw_action.strip()

    po_no = str(args.get("po_no") or "").strip() if isinstance(args.get("po_no"), str) else ""
    if not _PO_NO_RE.match(po_no) or ".." in po_no or po_no.startswith("-"):
        raise AdapterError("INVALID_ARG", "参数错误：采购订单号 po_no 格式无效。")

    raw_wh = args.get("warehouse")
    if raw_wh is None or (isinstance(raw_wh, str) and not raw_wh.strip()):
        warehouse = "01"
    elif isinstance(raw_wh, str):
        warehouse = raw_wh.strip()
    else:
        raise AdapterError("INVALID_ARG", "参数错误：仓库编码 warehouse 格式无效。")
    if not _WH_RE.match(warehouse) or ".." in warehouse or warehouse.startswith("-"):
        raise AdapterError("INVALID_ARG", "参数错误：仓库编码 warehouse 格式无效。")

    if action == "po_lines":
        return _handle_po_lines(args, db, po_no, warehouse, bh, pipe_query or _default_pipe_query)

    # action == "create"
    delivery_no = str(args.get("delivery_no") or "").strip() if isinstance(args.get("delivery_no"), str) else ""
    if not delivery_no or len(delivery_no) > 30 or delivery_no.startswith("-") or _DELIV_BAD_RE.search(delivery_no):
        raise AdapterError("INVALID_ARG", "参数错误：delivery_no（供应商送货单号）必填且不得含特殊字符。")

    raw_dept = args.get("dept_no")
    if raw_dept is None or (isinstance(raw_dept, str) and not raw_dept.strip()):
        dept_no = "0111"
    elif isinstance(raw_dept, str):
        dept_no = raw_dept.strip()
    else:
        raise AdapterError("INVALID_ARG", "参数错误：部门编码 dept_no 格式无效。")
    if not _DEPT_RE.match(dept_no) or ".." in dept_no or dept_no.startswith("-"):
        raise AdapterError("INVALID_ARG", "参数错误：部门编码 dept_no 格式无效。")

    remark = ""
    raw_remark = args.get("remark")
    if raw_remark is not None:
        if not isinstance(raw_remark, str):
            raise AdapterError("INVALID_ARG", "参数错误：remark 必须为字符串。")
        remark = raw_remark.strip()
        if len(remark) > 100 or remark.startswith("-") or _CTRL_LINE_RE.search(remark):
            raise AdapterError("INVALID_ARG", "参数错误：remark 长度不超过 100 字且须为单行。")

    raw_commit = args.get("commit")
    if raw_commit is None:
        commit = False
    elif isinstance(raw_commit, bool):
        commit = raw_commit
    else:
        raise AdapterError("INVALID_ARG", "commit 必须为布尔值。")

    note = str(args.get("note") or "").strip() if args.get("note") is not None else ""
    if args.get("note") is not None and not isinstance(args.get("note"), str):
        raise AdapterError("INVALID_ARG", "note 必须为字符串。")
    if note and (_CTRL_LINE_RE.search(note) or note.startswith("-")):
        raise AdapterError("INVALID_ARG", "note 不能包含换行/空字符或以 '-' 开头。")
    if commit and (len(note) < 4 or len(note) > 200):
        raise AdapterError("INVALID_ARG", "参数错误：正式落库（commit=true）必须提供 4~200 字单行确认说明 note。")

    raw_allow_over = args.get("allow_over")
    if raw_allow_over is None:
        allow_over = False
    elif isinstance(raw_allow_over, bool):
        allow_over = raw_allow_over
    else:
        raise AdapterError("INVALID_ARG", "allow_over 必须为布尔值。")

    raw_allow_loc = args.get("allow_loc_mismatch")
    if raw_allow_loc is None:
        allow_loc_mismatch = False
    elif isinstance(raw_allow_loc, bool):
        allow_loc_mismatch = raw_allow_loc
    else:
        raise AdapterError("INVALID_ARG", "allow_loc_mismatch 必须为布尔值。")

    items = args.get("items")
    if not isinstance(items, list) or not items or len(items) > 100:
        raise AdapterError("INVALID_ARG", "参数错误：items 必须包含 1~100 行明细。")

    seen_xh: set[int] = set()
    serialized: list[str] = []
    inbound_items: list[dict[str, Any]] = []
    for idx, row in enumerate(items, start=1):
        if not isinstance(row, dict):
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行明细必须为对象。")
        bad_keys = sorted(set(row.keys()) - _ITEM_ALLOWED_ARGS)
        if bad_keys:
            raise AdapterError("UNKNOWN_ARG", f"第 {idx} 行含不支持字段：{', '.join(bad_keys)}")
        xh_raw = row.get("po_xh")
        if isinstance(xh_raw, bool) or not isinstance(xh_raw, int) or xh_raw <= 0:
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行 po_xh 必须为正整数（收到：{xh_raw}）。")
        if xh_raw in seen_xh:
            raise AdapterError("INVALID_ARG", f"参数错误：PO 行号 {xh_raw} 重复出现，请合并后再提交。")
        seen_xh.add(xh_raw)

        qty_raw = row.get("qty")
        if not _is_finite_number(qty_raw) or float(qty_raw) <= 0 or float(qty_raw) >= 1e9:
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行数量必须大于 0（收到：{qty_raw}）。")

        loc = ""
        raw_loc = row.get("location")
        if raw_loc is not None:
            if not isinstance(raw_loc, str):
                raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行货位必须为字符串。")
            loc = raw_loc.strip()
            if loc and (len(loc) > 40 or loc.startswith("-") or _LOC_BAD_RE.search(loc)):
                raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行货位格式无效（{loc}）。")
        qty_str = _format_decimal(float(qty_raw))
        serialized.append(f"{xh_raw}:{qty_str}:{loc}" if loc else f"{xh_raw}:{qty_str}")
        inbound_items.append({"po_xh": xh_raw, "qty": qty_str, "location": loc})

    caller_ch, _caller_raw, caller_bare = _caller_identity(caller)
    digest_payload: dict[str, Any] = {
        "tool": "erp_purchase_inbound",
        "action": "create",
        "db": db,
        "operator": bh,
        "caller_contact": f"{caller_ch}:{caller_bare}",
        "po_no": po_no,
        "warehouse": warehouse,
        "delivery_no": delivery_no,
        "dept_no": dept_no,
        "remark": remark,
        "allow_over": allow_over,
        "allow_loc_mismatch": allow_loc_mismatch,
        "items": serialized,
    }
    raw_token = args.get("preview_token")
    if raw_token is not None and not isinstance(raw_token, str):
        raise AdapterError("INVALID_ARG", "preview_token 必须为字符串。")
    preview_token = raw_token.strip() if isinstance(raw_token, str) else ""
    guard = _make_guard(cfg)
    if commit:
        if not preview_token:
            raise AdapterError(
                "PREVIEW_REQUIRED",
                "正式落库（commit=true）必须先执行 commit=false 预演并传入返回的 preview_token（不可同轮提交）。",
            )
        guard.preflight_commit_guard(preview_token, caller)

    try:
        tx_plan = build_po_inbound_new_plan(
            po_no=po_no,
            warehouse=warehouse,
            delivery_no=delivery_no,
            items=inbound_items,
            dept_no=dept_no,
            remark=remark,
            allow_over=allow_over,
            allow_loc_mismatch=allow_loc_mismatch,
            note=note if commit else "",
        )
        validate_tx_plan_size(tx_plan)
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", str(exc)) from exc

    run_ps = ps_runner or _default_ps_runner
    ensure_rc, ensure_out = run_ps(
        cfg.bridge_path,
        ["ensure", "-Bh", bh, "-Database", db],
        ENSURE_TIMEOUT_S,
    )
    if ensure_rc != 0:
        raise AdapterError(
            "ERP_SESSION_ERROR",
            f"ERP 操作员会话准备失败（{DB_LABELS[db]}）：{_sanitize_output(ensure_out) or '会话初始化失败'}",
        )

    session_file = cfg.sessions_dir / f"erp-{bh}-{db}.json"
    if not session_file.is_file():
        raise AdapterError("ERP_SESSION_MISSING", "ERP 操作员会话文件未生成，无法继续执行。")

    if commit:
        guard.consume(preview_token, digest_payload, caller)

    try:
        exec_rc, exec_out = run_tx_plan_via_ps(
            tx_plan,
            erp_cli_path=cfg.erp_cli_path,
            database=db,
            session_file=session_file,
            commit=commit,
            timeout_s=EXEC_TIMEOUT_S,
            ps_runner=run_ps,
        )
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", str(exc)) from exc
    clean_out = _sanitize_output(exec_out)
    mode_label = "正式落库（COMMIT，新单未审核）" if commit else "预演模式（DRY-RUN，未落库）"
    header = (
        f"[采购收货+1001采购入库草稿 | {DB_LABELS[db]} | PO {po_no} | 送货单 {delivery_no} "
        f"| 仓库 {warehouse} | 操作员 {bh} | {mode_label}]"
    )
    if exec_rc != 0:
        raise AdapterError("ERP_WRITE_FAILED", f"{header}\n执行未通过：\n{clean_out or '未知错误'}")

    parsed_summary = ""
    for line in clean_out.splitlines():
        parts = line.strip().split("~")
        if len(parts) == 7 and _RKD_RE.match(parts[1]):
            parsed_summary = (
                f"\n• 采购收货单号：{parts[0]}（已关联 1001 入库明细，待审核后自动更新 PO 进度与财务应付）"
                f"\n• 1001 入库单号：{parts[1]}（状态：{parts[2]}）"
                f"\n• 供应商编号：{parts[4]} | 行数：{parts[3]} | 总数量：{parts[5]} | 总金额：{parts[6]}"
            )
            break

    res: dict[str, Any] = {
        "ok": True,
        "tool": "erp_purchase_inbound",
        "action": "create",
        "db": db,
        "po_no": po_no,
        "delivery_no": delivery_no,
        "warehouse": warehouse,
        "operator": bh,
        "commit": commit,
        "text": "",
    }
    if commit:
        footer = "\n下一步：单据已生成为「新单」草稿（未入库存总账），请到桌面 ERP「011006 采购入库审核」核对后点审核生效。"
        res["text"] = f"{header}{parsed_summary}\n\n原始回执：\n{clean_out}{footer}"
    else:
        minted = guard.mint(digest_payload, caller)
        res["preview_token"] = minted
        footer = (
            f"\npreview_token={minted}"
            "\n提示：以上为 DRY-RUN 事务预演（已自动回滚，未写入 ERP）；请将明细展示给对方核对，经下一轮明确同意后传入 commit=true、上述 preview_token 及 note 落库（严禁同轮自批）。"
        )
        res["text"] = f"{header}{parsed_summary}\n\n原始回执：\n{clean_out}{footer}"
    return res


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
