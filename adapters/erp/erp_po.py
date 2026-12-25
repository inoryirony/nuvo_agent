#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter wrapping legacy `erp_po_tool.ts`.

Exposes `erp_po` (lock=`erp_write`, `dry_run_when={"commit": False}`) for controlled
ERP purchase order creation (`010707`, `po-new`) and new-order cancellation (`010711`,
`po-status cancelled`). Preserves all allowlist, DM-only, protected-operator, validation,
DRY-RUN default, commit `note`, and output sanitization gates.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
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
    build_po_new_plan,
    build_po_status_plan,
    validate_tx_plan_size,
)

DEFAULT_CONFIG = r"D:\work\sksoft-erp\prompt\erp-agent-config.json"
DEFAULT_ROOT = r"D:\work\sksoft-erp"
DB_LABELS: dict[str, str] = {
    "newnuvo": "新罗孚（newnuvo）",
    "nuvo": "老罗孚（nuvo）",
    "maixu": "迈旭（maixu）",
    "hangka": "杭咖（hangka）",
}
ENSURE_TIMEOUT_S = 30.0
EXEC_TIMEOUT_S = 60.0
ALLOWED_ACTIONS = ("create", "cancel")
PREVIEW_PREFIX = "ppo"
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
        "client",
        "items",
        "delivery_date",
        "money_code",
        "tax_rate",
        "dept_no",
        "stock_man",
        "stock_no",
        "commit",
        "preview_token",
        "note",
    }
)
_ITEM_ALLOWED_ARGS = frozenset({"item_no", "qty", "price"})
_CLIENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,30}$")
_ITEM_BAD_RE = re.compile(r"[;,:\r\n\0\s'\"`$]")
_MONEY_CODE_RE = re.compile(r"^[A-Z]{2,8}$")
_DEPT_RE = re.compile(r"^[A-Za-z0-9._-]{1,20}$")
_STOCK_NO_RE = re.compile(r"^[A-Za-z0-9_-]{4,20}$")
_BH_RE = re.compile(r"^[A-Za-z0-9_.-]{1,30}$")
_CTRL_LINE_RE = re.compile(r"[\r\n\0]")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`]+")
_CHANNEL_FILE_RE = re.compile(
    r"\b(?:erp-bridge\.ps1|erp\.ps1|write-log\.jsonl|erp-wecom-map\.json|tx-plan)\b|(?:^|(?<=\s))-PlanFile\b",
    re.IGNORECASE,
)
_TABLE_NAME_RE = re.compile(
    r"\b(?:jc_itemdata|cg_supply_info|cg_stock_master|cg_stock_detail|xt_yhqx|xt_rz)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PoConfig:
    write_enabled: bool
    group_write_enabled: bool
    allow_ids: frozenset[str]
    protected_ops: frozenset[str]
    bridge_path: Path
    erp_cli_path: Path
    sessions_dir: Path
    root_dir: Path


_CFG_CACHE: dict[str, tuple[int, int, PoConfig]] = {}


def _load_config() -> PoConfig | None:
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
    for section in (parsed.get("po_write_allowlist"), parsed.get("admin")):
        if not isinstance(section, dict):
            continue
        for field in ("dingtalk_ids", "wecom_ids"):
            arr = section.get(field)
            if isinstance(arr, list):
                for val in arr:
                    s = str(val or "").strip()
                    if s:
                        allow_ids.add(s)

    protected_ops = {"mll", "agent001"}
    raw_prot = parsed.get("protected_ops")
    if isinstance(raw_prot, list):
        for val in raw_prot:
            s = str(val or "").strip().lower()
            if s:
                protected_ops.add(s)

    paths = parsed.get("paths") if isinstance(parsed.get("paths"), dict) else {}
    root_dir = Path(str(paths.get("root") or DEFAULT_ROOT))
    cfg = PoConfig(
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


def _resolve_operator_bh(caller: dict[str, Any], cfg: PoConfig, db: str) -> str:
    channel, raw_cid, bare_cid = _caller_identity(caller)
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
                return bh

    if "account" in caller or "accounts" in caller:
        bh = resolve_erp_bh(caller, db)
        if not _BH_RE.match(bh) or ".." in bh or bh.startswith("-"):
            raise AdapterError("INVALID_ERP_ACCOUNT", "绑定的 ERP 操作员编号格式异常，已拒绝。")
        return bh

    raise AdapterError("UNBOUND_ERP_ACCOUNT", "当前账号尚未绑定 ERP 操作员，请先联系管理员完成绑定。")


def _check_access(caller: dict[str, Any], db: str) -> tuple[PoConfig, str]:
    cfg = _load_config()
    if cfg is None:
        raise AdapterError("CONFIG_UNAVAILABLE", "采购订单写入配置不可用，已拒绝执行。")
    if not cfg.write_enabled:
        raise AdapterError("WRITE_DISABLED", "ERP 写操作总开关当前已关闭，暂不能录入或取消采购订单。")
    if caller.get("synthetic") is True:
        raise AdapterError("DM_ONLY", "合成会话不允许写入 ERP。")

    channel, raw_cid, bare_cid = _caller_identity(caller)
    if not bare_cid:
        raise AdapterError("MISSING_CALLER", "无法识别当前发件人身份，已拒绝执行写操作。")
    if not cfg.group_write_enabled:
        require_dm_only(caller, message="群聊或非私聊会话不允许写入 ERP，请通过私聊办理采购订单。")
    allow_match = (
        f"{channel}:{bare_cid}" in cfg.allow_ids
        or (raw_cid != bare_cid and ":" in raw_cid and raw_cid in cfg.allow_ids)
        or (is_bare_id_allowed_for_channel(channel, bare_cid) and bare_cid in cfg.allow_ids)
    )
    if not allow_match:
        raise AdapterError("NOT_ALLOWLISTED", "当前账号未开通机器人侧采购订单录入通道，请联系管理员开通。")

    bh = _resolve_operator_bh(caller, cfg, db)
    if bh.lower() in cfg.protected_ops:
        raise AdapterError("PROTECTED_OPERATOR", "受保护的管理员 ERP 账号不能通过本工具执行采购订单写入。")
    if not cfg.bridge_path.is_file() or not cfg.erp_cli_path.is_file():
        raise AdapterError("ERP_CHANNEL_MISSING", "ERP 执行通道未就绪，请联系管理员检查部署。")
    return cfg, bh


def _clean_child_env() -> dict[str, str]:
    return build_safe_subprocess_env(allowed_keys=_PS_ENV_KEYS)


def _format_decimal(value: float | int) -> str:
    d = Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _is_valid_ymd(text: str) -> bool:
    if not _DATE_RE.match(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _sanitize_output(raw: str) -> str:
    s = raw.replace("\r\n", "\n")
    s = _DRIVE_PATH_RE.sub("[internal-path]", s)
    s = _CHANNEL_FILE_RE.sub("[erp-channel]", s)
    s = _TABLE_NAME_RE.sub("ERP基础表", s)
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


def _make_guard(cfg: PoConfig) -> TwoPhaseGuard:
    raw = (os.environ.get("NUVO_ERP_PO_PREVIEW_STORE") or "").strip()
    store_path = Path(raw) if raw else (cfg.root_dir / "state" / "erp_po_preview_used.json")
    return TwoPhaseGuard(
        prefix=PREVIEW_PREFIX,
        used_store_path=store_path,
        ttl_sec=PREVIEW_TTL_SEC,
        retention_sec=3600,
        known_prefixes=_KNOWN_PREVIEW_PREFIXES,
    )


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "erp_po",
                "action": "erp_po",
                "lock": "erp_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "以当前私聊发件人绑定的 ERP 操作员身份执行采购订单录入（create，菜单 010707）或取消未确认的『新单』采购订单（cancel，菜单 010711）。\n"
                    "安全铁律：\n"
                    "1) 默认 commit=false（DRY-RUN 事务预演，不会落库）。任何录入/取消都必须先跑一次 commit=false 拿到 preview_token，展示给对方核对同意后，于下一轮传 commit=true + preview_token + note 落库（严禁同轮自批）。\n"
                    "2) commit=true 时必须填写 4~200 字单行审批说明 note 及预演签发的 preview_token。\n"
                    "3) 录单前先用 erp_query 核实供应商编号（client）、料号（item_no）和现行含税价。\n"
                    "4) 默认账套 newnuvo（新罗孚），税率默认 13%，币别默认 RMB。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(ALLOWED_ACTIONS),
                            "description": "create=录入采购订单（新单）；cancel=取消未确认的新单采购订单",
                        },
                        "db": {
                            "type": "string",
                            "enum": list(ALLOWED_DATABASES),
                            "description": "账套库：newnuvo=新罗孚（默认）、nuvo=老罗孚、maixu=迈旭、hangka=杭咖",
                        },
                        "client": {"type": "string", "description": "action=create 必填：供应商编号"},
                        "items": {
                            "type": "array",
                            "description": "action=create 必填：采购明细数组（1~100 条）",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["item_no", "qty"],
                                "properties": {
                                    "item_no": {"type": "string", "description": "ERP 料号"},
                                    "qty": {"type": "number", "description": "采购数量（必须大于 0）"},
                                    "price": {"type": "number", "description": "含税单价（可选）"},
                                },
                            },
                        },
                        "delivery_date": {"type": "string", "description": "要求交货日期 YYYY-MM-DD"},
                        "money_code": {"type": "string", "description": "币别代码，默认 RMB"},
                        "tax_rate": {"type": "number", "description": "税率百分比 0~100，默认 13"},
                        "dept_no": {"type": "string", "description": "可选：采购部门编码"},
                        "stock_man": {"type": "string", "description": "可选：采购员姓名"},
                        "stock_no": {"type": "string", "description": "action=cancel 必填：要取消的新单采购单号"},
                        "commit": {
                            "type": "boolean",
                            "description": "是否真正落库。默认 false（DRY-RUN 预演不落库）",
                        },
                        "preview_token": {
                            "type": "string",
                            "description": "commit=true 时必填：由 commit=false 预演签发的单次令牌（不可同轮自批）",
                        },
                        "note": {"type": "string", "description": "commit=true 时必填：4~200 字单行审批说明"},
                    },
                },
            }
        ]
    }


def handle_request(
    req: dict[str, Any],
    *,
    ps_runner: Callable[[Path, list[str], float], tuple[int, str]] | None = None,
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

    cfg, bh = _check_access(caller, db)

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
        raise AdapterError(
            "INVALID_ARG",
            "正式落库（commit=true）必须提供 4~200 字的单行审批说明 note（例如「柯尚水同意：录采购订单…」）。",
        )

    raw_action = args.get("action")
    if not isinstance(raw_action, str) or raw_action.strip() not in ALLOWED_ACTIONS:
        raise AdapterError("INVALID_ARG", f"不支持的操作类型：{raw_action!r}。")
    action = raw_action.strip()

    caller_ch, _caller_raw, caller_bare = _caller_identity(caller)
    digest_payload: dict[str, Any] = {
        "tool": "erp_po",
        "action": action,
        "db": db,
        "operator": bh,
        "caller_contact": f"{caller_ch}:{caller_bare}",
    }
    serialized: list[str] = []
    po_items: list[dict[str, Any]] = []
    dd = ""
    mc = ""
    tr_norm = ""
    dept = ""
    sm = ""
    stock_no = ""
    if action == "create":
        client = str(args.get("client") or "").strip() if isinstance(args.get("client"), str) else ""
        if not _CLIENT_RE.match(client) or ".." in client or client.startswith("-"):
            raise AdapterError("INVALID_ARG", "参数错误：请提供有效的供应商编号 client（请先通过 erp_query supplier 核实）。")

        items = args.get("items")
        if not isinstance(items, list) or not items or len(items) > 100:
            raise AdapterError("INVALID_ARG", "参数错误：items 必须包含 1~100 条采购明细。")
        for idx, row in enumerate(items, start=1):
            if not isinstance(row, dict):
                raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行明细必须为对象。")
            bad_item_keys = sorted(set(row.keys()) - _ITEM_ALLOWED_ARGS)
            if bad_item_keys:
                raise AdapterError("UNKNOWN_ARG", f"第 {idx} 行含不支持字段：{', '.join(bad_item_keys)}")
            item_no = str(row.get("item_no") or "").strip() if isinstance(row.get("item_no"), str) else ""
            if not item_no or len(item_no) > 60 or item_no.startswith("-") or _ITEM_BAD_RE.search(item_no):
                raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行料号格式无效（{item_no or '空'}）。")
            qty_raw = row.get("qty")
            if not _is_finite_number(qty_raw) or float(qty_raw) <= 0 or float(qty_raw) >= 1e9:
                raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行数量必须大于 0（{qty_raw}）。")
            qty_str = _format_decimal(float(qty_raw))
            price_raw = row.get("price")
            po_price: str | None = None
            if price_raw is not None:
                if not _is_finite_number(price_raw) or float(price_raw) < 0 or float(price_raw) >= 1e9:
                    raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行含税单价无效（{price_raw}）。")
                if float(price_raw) > 0:
                    po_price = _format_decimal(float(price_raw))
                    serialized.append(f"{item_no}:{qty_str}:{po_price}")
                else:
                    serialized.append(f"{item_no}:{qty_str}")
            else:
                serialized.append(f"{item_no}:{qty_str}")
            po_items.append({"item_no": item_no, "qty": qty_str, "price": po_price})

        raw_dd = args.get("delivery_date")
        if raw_dd is not None and str(raw_dd).strip() != "":
            if not isinstance(raw_dd, str):
                raise AdapterError("INVALID_ARG", "参数错误：delivery_date 必须为字符串 YYYY-MM-DD。")
            dd = raw_dd.strip()
            if not _is_valid_ymd(dd):
                raise AdapterError("INVALID_ARG", f"参数错误：delivery_date 必须为有效日期 YYYY-MM-DD（收到：{dd}）。")

        raw_mc = args.get("money_code")
        if raw_mc is not None and str(raw_mc).strip() != "":
            if not isinstance(raw_mc, str):
                raise AdapterError("INVALID_ARG", "参数错误：money_code 必须为字符串。")
            mc = raw_mc.strip().upper()
            if not _MONEY_CODE_RE.match(mc):
                raise AdapterError("INVALID_ARG", f"参数错误：money_code 格式无效（收到：{mc}）。")

        raw_tr = args.get("tax_rate")
        if raw_tr is not None:
            if not _is_finite_number(raw_tr) or float(raw_tr) < 0 or float(raw_tr) > 100:
                raise AdapterError("INVALID_ARG", f"参数错误：tax_rate 须在 0~100 之间（收到：{raw_tr}）。")
            tr_norm = _format_decimal(float(raw_tr))

        raw_dept = args.get("dept_no")
        if raw_dept is not None and str(raw_dept).strip() != "":
            if not isinstance(raw_dept, str):
                raise AdapterError("INVALID_ARG", "参数错误：dept_no 必须为字符串。")
            dept = raw_dept.strip()
            if not _DEPT_RE.match(dept) or ".." in dept or dept.startswith("-"):
                raise AdapterError("INVALID_ARG", f"参数错误：dept_no 格式无效（收到：{dept}）。")

        raw_sm = args.get("stock_man")
        if raw_sm is not None and str(raw_sm).strip() != "":
            if not isinstance(raw_sm, str):
                raise AdapterError("INVALID_ARG", "参数错误：stock_man 必须为字符串。")
            sm = raw_sm.strip()
            if len(sm) > 30 or sm.startswith("-") or _CTRL_LINE_RE.search(sm):
                raise AdapterError("INVALID_ARG", "参数错误：stock_man 格式无效。")
        digest_payload.update(
            {
                "client": client,
                "items": serialized,
                "delivery_date": dd,
                "money_code": mc,
                "tax_rate": tr_norm,
                "dept_no": dept,
                "stock_man": sm,
            }
        )
    else:
        stock_no = str(args.get("stock_no") or "").strip() if isinstance(args.get("stock_no"), str) else ""
        if not _STOCK_NO_RE.match(stock_no) or ".." in stock_no or stock_no.startswith("-"):
            raise AdapterError("INVALID_ARG", "参数错误：请提供有效的采购单号 stock_no。")
        digest_payload["stock_no"] = stock_no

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
        if action == "create":
            tx_plan = build_po_new_plan(
                client_no=client,
                items=po_items,
                delivery_date=dd,
                money_code=mc or "RMB",
                tax_rate=tr_norm if tr_norm else 13,
                dept_no=dept,
                stock_man=sm,
                note=note if commit else "",
            )
        else:
            tx_plan = build_po_status_plan(
                stock_no=stock_no,
                status="cancelled",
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
        clean_err = _sanitize_output(ensure_out) or "会话初始化失败"
        raise AdapterError("ERP_SESSION_ERROR", f"ERP 操作员会话准备失败（{DB_LABELS[db]}）：{clean_err}")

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
    mode_label = "正式落库（COMMIT）" if commit else "预演模式（DRY-RUN，未落库）"
    action_label = "采购订单录入" if action == "create" else "采购订单取消"
    header = f"[{action_label} | {DB_LABELS[db]} | 操作员 {bh} | {mode_label}]"

    if exec_rc != 0:
        raise AdapterError("ERP_WRITE_FAILED", f"{header}\n执行未通过：\n{clean_out or '未知错误'}")

    res: dict[str, Any] = {
        "ok": True,
        "tool": "erp_po",
        "action": action,
        "db": db,
        "operator": bh,
        "commit": commit,
        "text": f"{header}\n{clean_out}",
    }
    if not commit:
        minted = guard.mint(digest_payload, caller)
        res["preview_token"] = minted
        res["text"] = (
            f"{header}\n{clean_out}\n"
            f"preview_token={minted}\n"
            "提示：请将明细展示给对方核对；仅在对方下一轮明确确认后，传入 commit=true、上述 preview_token 及 note 正式落库（严禁同轮自批）。"
        )
    return res


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
