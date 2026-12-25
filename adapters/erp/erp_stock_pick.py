#!/usr/bin/env python3
r"""Stateless Pulsar `kind: exec` adapter wrapping legacy `erp_stock_pick_tool.ts`.

Exposes `erp_stock_pick` (lock=`erp_write`, `dry_run_when={"commit": False}`) for:
  - `action="plan_lines"`: read-only MRP pending picking lines via `\\.\pipe\erp-exec`
  - `action="create"`: workshop production picking draft (`011008`, `event_no=2002`, `新单`)
Never exposes `stock-audit` or any event other than `2002`.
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
from adapters._tool_compat import is_reparse_or_symlink  # noqa: E402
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
    build_stock_new_plan,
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
LARGE_EXEC_TIMEOUT_S = 180.0
MAX_CREATE_ITEMS = 2000
MAX_ITEMS_FILE_BYTES = 2 * 1024 * 1024
PIPE_TIMEOUT_S = 12.0
ALLOWED_ACTIONS = ("plan_lines", "create")
PREVIEW_PREFIX = "pspick"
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
        "order_no",
        "product_no",
        "component_no",
        "exact_order",
        "only_pending",
        "limit",
        "warehouse",
        "dept_no",
        "by_man",
        "dj_no",
        "location",
        "items",
        "items_file",
        "commit",
        "preview_token",
        "note",
    }
)
_ITEM_ALLOWED_ARGS = frozenset({"item_no", "qty", "price", "location", "order_no", "plan_xh"})
_SQL_BAD_RE = re.compile(r"[\r\n\0'\"`;]")
_WH_RE = re.compile(r"^[A-Za-z0-9_-]{1,10}$")
_DEPT_RE = re.compile(r"^[A-Za-z0-9._-]{1,20}$")
_ITEM_BAD_RE = re.compile(r"[;,:\r\n\0\s'\"`$]")
_LOC_ORD_BAD_RE = re.compile(r"[;,:\r\n\0'\"`$]")
_PLAN_XH_RE = re.compile(r"^\d{1,12}$")
_CTRL_LINE_RE = re.compile(r"[\r\n\0]")
_BH_RE = re.compile(r"^[A-Za-z0-9_.-]{1,30}$")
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
class StockPickConfig:
    write_enabled: bool
    group_write_enabled: bool
    allow_ids: frozenset[str]
    protected_ops: frozenset[str]
    bridge_path: Path
    erp_cli_path: Path
    sessions_dir: Path
    root_dir: Path


_CFG_CACHE: dict[str, tuple[int, int, StockPickConfig]] = {}


def _load_config() -> StockPickConfig | None:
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
    for section in (parsed.get("stock_pick_allowlist"), parsed.get("admin")):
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
    cfg = StockPickConfig(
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


def _resolve_operator_bh(caller: dict[str, Any], cfg: StockPickConfig, db: str) -> str:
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


def _check_access(caller: dict[str, Any], db: str) -> tuple[StockPickConfig, str]:
    cfg = _load_config()
    if cfg is None:
        raise AdapterError("CONFIG_UNAVAILABLE", "生产领料单写入配置不可用，已拒绝执行。")
    if not cfg.write_enabled:
        raise AdapterError("WRITE_DISABLED", "ERP 写操作总开关当前已关闭，暂不能开具生产领料单。")
    if caller.get("synthetic") is True:
        raise AdapterError("DM_ONLY", "合成会话不允许写入 ERP。")

    channel, raw_cid, bare_cid = _caller_identity(caller)
    if not bare_cid:
        raise AdapterError("MISSING_CALLER", "无法识别当前发件人身份，已拒绝执行写操作。")
    if not cfg.group_write_enabled:
        require_dm_only(caller, message="群聊或非私聊会话不允许写入 ERP，请通过私聊办理生产领料单。")
    allow_match = (
        f"{channel}:{bare_cid}" in cfg.allow_ids
        or (raw_cid != bare_cid and ":" in raw_cid and raw_cid in cfg.allow_ids)
        or (is_bare_id_allowed_for_channel(channel, bare_cid) and bare_cid in cfg.allow_ids)
    )
    if not allow_match:
        raise AdapterError("NOT_ALLOWLISTED", "当前账号未开通机器人侧生产领料单录入通道，请联系管理员开通。")

    bh = _resolve_operator_bh(caller, cfg, db)
    if bh.lower() in cfg.protected_ops:
        raise AdapterError("PROTECTED_OPERATOR", "受保护的管理员 ERP 账号不能通过本工具执行生产领料单写入。")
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


def _make_guard(cfg: StockPickConfig) -> TwoPhaseGuard:
    raw = (os.environ.get("NUVO_ERP_STOCK_PICK_PREVIEW_STORE") or "").strip()
    store_path = Path(raw) if raw else (cfg.root_dir / "state" / "erp_stock_pick_preview_used.json")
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
                "name": "erp_stock_pick",
                "action": "erp_stock_pick",
                "lock": "erp_write",
                "dry_run_when": {"commit": False},
                "description": (
                    "以当前私聊发件人绑定的 ERP 操作员身份办理『车间生产领料出库』（菜单 011008，事务类型 2002）：\n"
                    "A) action='plan_lines'：只读查询某生产订单的待领料计划行。\n"
                    "B) action='create'：开具『新单』状态的生产领料出库单（不扣库存、不触发审核）。\n"
                    "单张领料单上限 2000 行；明细超过 200 行时请先写成会话目录内 JSON 文件再用 items_file 传入。\n"
                    "默认 commit=false（DRY-RUN 事务预演并回滚）；commit=true 必须于下一轮传入预演签发的 preview_token 及 4~200 字单行 note（严禁同轮自批）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(ALLOWED_ACTIONS),
                            "description": "plan_lines=查询生产订单待领料计划行（只读）；create=开具车间生产领料出库单（新单）",
                        },
                        "db": {
                            "type": "string",
                            "enum": list(ALLOWED_DATABASES),
                            "description": "账套库：newnuvo=新罗孚（默认）、nuvo=老罗孚、maixu=迈旭、hangka=杭咖",
                        },
                        "order_no": {"type": "string", "description": "action=plan_lines 必填：生产订单号或其关键字"},
                        "product_no": {"type": "string", "description": "action=plan_lines 可选：按主成品料号精确筛选（m.m_item_no = product_no，如 02X6000001AQ）"},
                        "component_no": {"type": "string", "description": "action=plan_lines 可选：按组件/父件料号筛选"},
                        "exact_order": {"type": "boolean", "description": "action=plan_lines 可选：是否按订单号精确匹配（避免 PO.211488-4 混入 PO.211488-4-中），默认 false"},
                        "only_pending": {"type": "boolean", "description": "action=plan_lines 可选：是否仅显示尚未领完的行，默认 true"},
                        "limit": {"type": "number", "description": "action=plan_lines 可选：返回行数上限，默认 100，最大 2000"},
                        "warehouse": {"type": "string", "description": "仓库编码（action=create 必填，action=plan_lines 可选筛选）"},
                        "dept_no": {"type": "string", "description": "action=create 可选：领料部门编码，默认 010501"},
                        "by_man": {"type": "string", "description": "action=create 可选：领料人/经办人姓名"},
                        "dj_no": {"type": "string", "description": "action=create 可选：外部单据号/车间料单编号"},
                        "location": {"type": "string", "description": "action=create 可选：单据默认库位"},
                        "items": {
                            "type": "array",
                            "description": "action=create 领料明细数组（1~2000 行；与 items_file 二选一；超过 200 行时优先将明细写为会话目录内 JSON 文件后改用 items_file 传入）",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["item_no", "qty"],
                                "properties": {
                                    "item_no": {"type": "string", "description": "ERP 料号"},
                                    "qty": {"type": "number", "description": "领料数量（必须大于 0）"},
                                    "price": {"type": "number", "description": "可选：单价"},
                                    "location": {"type": "string", "description": "可选：货位/库位"},
                                    "order_no": {"type": "string", "description": "可选：生产订单号"},
                                    "plan_xh": {"type": "string", "description": "可选：MRP 计划行号（纯数字）"},
                                },
                            },
                        },
                        "items_file": {
                            "type": "string",
                            "description": "action=create 可选：会话工作目录内（如 tmp/items.json）的领料明细 JSON 数组文件路径（1~2000 行，≤2MB，与 items 二选一，大批量领料单优先使用以节省输出 token）",
                        },
                        "commit": {"type": "boolean", "description": "action=create 有效：默认 false（DRY-RUN 预演不落库）"},
                        "preview_token": {
                            "type": "string",
                            "description": "action=create 且 commit=true 时必填：由 commit=false 预演签发的单次令牌（不可同轮自批）",
                        },
                        "note": {"type": "string", "description": "commit=true 时必填：4~200 字单行审批说明"},
                    },
                },
            }
        ]
    }


def _load_items_from_file(raw_path: str, caller: dict[str, Any]) -> list[Any]:
    lane_raw = str(caller.get("lane_dir") or "").strip()
    if not lane_raw:
        raise AdapterError("PATH_NOT_ALLOWED", "items_file 仅允许读取当前会话工作目录内的 JSON 文件（缺少 lane_dir）。")
    try:
        lane_root = Path(lane_raw).expanduser().resolve(strict=True)
    except OSError as exc:
        raise AdapterError("PATH_NOT_ALLOWED", f"会话工作目录不可访问：{exc}") from exc
    if not lane_root.is_dir():
        raise AdapterError("PATH_NOT_ALLOWED", "会话工作目录不是有效目录。")

    cleaned = raw_path.strip()
    if not cleaned or "\x00" in cleaned:
        raise AdapterError("INVALID_ARG", "参数错误：items_file 路径无效。")
    segments = re.split(r"[\\/]+", cleaned)
    if ".." in segments:
        raise AdapterError("PATH_NOT_ALLOWED", "items_file 不允许包含路径穿越（'..'）。")
    if not cleaned.lower().endswith(".json"):
        raise AdapterError("INVALID_ARG", "参数错误：items_file 必须为 .json 文件。")

    candidate = Path(cleaned)
    raw_abs = Path(os.path.abspath(str(candidate if candidate.is_absolute() else (lane_root / candidate))))
    if is_reparse_or_symlink(raw_abs):
        raise AdapterError("PATH_NOT_ALLOWED", "items_file 不允许使用符号链接或重解析点。")

    try:
        resolved = raw_abs.resolve(strict=True)
    except OSError as exc:
        raise AdapterError("INVALID_ARG", f"items_file 不存在或无法读取：{exc}") from exc
    if not resolved.is_file():
        raise AdapterError("INVALID_ARG", "items_file 必须是普通文件。")
    if not resolved.is_relative_to(lane_root):
        raise AdapterError("PATH_NOT_ALLOWED", "items_file 必须位于当前会话工作目录内。")

    cur = raw_abs
    matched_root = False
    while True:
        if is_reparse_or_symlink(cur):
            raise AdapterError("PATH_NOT_ALLOWED", "items_file 路径中不允许包含符号链接或重解析点。")
        try:
            cur_resolved = cur.resolve(strict=True)
        except OSError as exc:
            raise AdapterError("PATH_NOT_ALLOWED", "items_file 路径校验失败。") from exc
        if cur_resolved == lane_root:
            matched_root = True
            break
        if not cur_resolved.is_relative_to(lane_root):
            raise AdapterError("PATH_NOT_ALLOWED", "items_file 必须位于当前会话工作目录内。")
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if not matched_root:
        raise AdapterError("PATH_NOT_ALLOWED", "items_file 必须位于当前会话工作目录内。")

    try:
        st = resolved.stat()
    except OSError as exc:
        raise AdapterError("INVALID_ARG", f"items_file 读取文件信息失败：{exc}") from exc
    if st.st_size > MAX_ITEMS_FILE_BYTES:
        raise AdapterError("INVALID_ARG", f"items_file 超过大小上限（最大 {MAX_ITEMS_FILE_BYTES // (1024 * 1024)}MB）。")
    try:
        raw_text = resolved.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError("INVALID_ARG", "items_file 格式错误：需为 UTF-8 编码的领料明细 JSON 数组。") from exc
    if not isinstance(data, list) or not data:
        raise AdapterError("INVALID_ARG", "items_file 格式错误：需为非空领料明细 JSON 数组。")
    return data


def _handle_plan_lines(
    args: dict[str, Any],
    db: str,
    pipe_query: Callable[[str, str, int], dict[str, Any]],
) -> dict[str, Any]:
    order_no = str(args.get("order_no") or "").strip() if isinstance(args.get("order_no"), str) else ""
    if not order_no or len(order_no) > 40 or order_no.startswith("-") or _SQL_BAD_RE.search(order_no):
        raise AdapterError("INVALID_ARG", "参数错误：plan_lines 必须提供有效的 order_no（如 PO.PO26B05005）。")

    prod = ""
    raw_prod = args.get("product_no")
    if raw_prod is not None:
        if not isinstance(raw_prod, str):
            raise AdapterError("INVALID_ARG", "参数错误：product_no 必须为字符串。")
        prod = raw_prod.strip()
        if prod and (len(prod) > 40 or prod.startswith("-") or _SQL_BAD_RE.search(prod)):
            raise AdapterError("INVALID_ARG", "参数错误：product_no 格式无效。")

    comp = ""
    raw_comp = args.get("component_no")
    if raw_comp is not None:
        if not isinstance(raw_comp, str):
            raise AdapterError("INVALID_ARG", "参数错误：component_no 必须为字符串。")
        comp = raw_comp.strip()
        if comp and (len(comp) > 40 or comp.startswith("-") or _SQL_BAD_RE.search(comp)):
            raise AdapterError("INVALID_ARG", "参数错误：component_no 格式无效。")

    raw_exact = args.get("exact_order")
    if raw_exact is None:
        exact_order = False
    elif isinstance(raw_exact, bool):
        exact_order = raw_exact
    else:
        raise AdapterError("INVALID_ARG", "参数错误：exact_order 必须为布尔值。")

    wh = ""
    raw_wh = args.get("warehouse")
    if raw_wh is not None:
        if not isinstance(raw_wh, str):
            raise AdapterError("INVALID_ARG", "参数错误：warehouse 必须为字符串。")
        wh = raw_wh.strip()
        if wh and (not _WH_RE.match(wh) or ".." in wh or wh.startswith("-")):
            raise AdapterError("INVALID_ARG", f"参数错误：warehouse 格式无效（收到：{wh}）。")

    raw_pending = args.get("only_pending")
    if raw_pending is None:
        only_pending = True
    elif isinstance(raw_pending, bool):
        only_pending = raw_pending
    else:
        raise AdapterError("INVALID_ARG", "参数错误：only_pending 必须为布尔值。")

    raw_limit = args.get("limit")
    if raw_limit is None:
        lim = 100
    elif _is_finite_number(raw_limit):
        floored = int(math.floor(float(raw_limit)))
        if floored < 1:
            raise AdapterError("INVALID_ARG", f"参数错误：limit 必须大于等于 1（收到：{raw_limit}）。")
        lim = min(2000, floored)
    else:
        raise AdapterError("INVALID_ARG", "参数错误：limit 必须为数字。")

    if exact_order:
        conds = [f"RTRIM(ISNULL(m.order_no,'')) = {_sql_lit(order_no)}"]
    else:
        conds = [f"RTRIM(ISNULL(m.order_no,'')) LIKE {_sql_lit('%' + order_no + '%')}"]
    if prod:
        conds.append(f"RTRIM(ISNULL(m.m_item_no,'')) = {_sql_lit(prod)}")
    if comp:
        conds.append(f"RTRIM(ISNULL(m.f_item_no,'')) LIKE {_sql_lit('%' + comp + '%')}")
    if wh:
        conds.append(f"RTRIM(ISNULL(m.warehouse,'')) = {_sql_lit(wh)}")
    if only_pending:
        conds.append("ISNULL(m.xqsl, 0) > ISNULL(m.sfsl, 0)")

    sql = (
        f"SELECT TOP {lim}\n"
        "  CAST(m.id AS varchar(20)) AS plan_xh,\n"
        "  RTRIM(ISNULL(m.order_no,'')) AS order_no,\n"
        "  RTRIM(ISNULL(m.m_item_no,'')) AS product_no,\n"
        "  RTRIM(ISNULL(m.f_item_no,'')) AS comp_no,\n"
        "  RTRIM(ISNULL(m.item_no,'')) AS item_no,\n"
        "  RTRIM(ISNULL(i.item_name,'')) AS item_name,\n"
        "  RTRIM(ISNULL(m.warehouse,'')) AS wh,\n"
        "  ISNULL((SELECT TOP 1 RTRIM(k.location) FROM kc_kczz k WHERE k.item_no=m.item_no AND k.warehouse=ISNULL(NULLIF(RTRIM(m.warehouse),''),'01')),'') AS loc,\n"
        "  CAST(ISNULL(m.xqsl,0) AS varchar(20)) AS xqsl,\n"
        "  CAST(ISNULL(m.sfsl,0) AS varchar(20)) AS sfsl,\n"
        "  CAST(ISNULL(m.xqsl,0) - ISNULL(m.sfsl,0) AS varchar(20)) AS pending_qty,\n"
        "  CAST(ISNULL((SELECT SUM(k.amount_now) FROM kc_kczz k WHERE k.item_no=m.item_no AND k.warehouse=ISNULL(NULLIF(RTRIM(m.warehouse),''),'01')),0) AS varchar(20)) AS stock_now,\n"
        "  CAST(ISNULL(i.price_plan,0) AS varchar(20)) AS price_plan,\n"
        "  RTRIM(ISNULL(m.status,'')) AS status\n"
        "FROM kc_mrp m\n"
        "LEFT JOIN jc_itemdata i ON i.item_no = m.item_no\n"
        f"WHERE {' AND '.join(conds)}\n"
        "ORDER BY RTRIM(ISNULL(m.warehouse,'')), RTRIM(ISNULL(m.f_item_no,'')), m.id ASC"
    )

    q = pipe_query(db, sql, lim)
    if not q.get("ok"):
        raise AdapterError(
            "ERP_QUERY_ERROR",
            f"查询生产计划行失败（{DB_LABELS[db]}）：{_sanitize_output(str(q.get('error') or '未知错误'))}",
        )
    rows = q.get("rows") if isinstance(q.get("rows"), list) else []
    if not rows:
        extra = (
            (f", product_no={prod}" if prod else "")
            + (f", component={comp}" if comp else "")
            + (f", wh={wh}" if wh else "")
        )
        text = f"[生产领料计划查询 | {DB_LABELS[db]}] 未查到匹配的待领料计划行（order_no={order_no}{extra}）。"
        return {
            "ok": True,
            "tool": "erp_stock_pick",
            "action": "plan_lines",
            "db": db,
            "rows": [],
            "cols": q.get("cols", []),
            "truncated": False,
            "text": text,
        }

    truncated = len(rows) >= lim
    header = "| plan_xh | 订单号 | 成品 | 组件 | 料号 | 名称 | 仓 | 库位 | 需求 | 已发 | 待发 | 现存 | 计划价 | 状态 |"
    sep = "|---|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|---|"
    lines = ["| " + " | ".join(str("" if c is None else c).replace("|", "/").strip() for c in r) + " |" for r in rows]
    cap_hint = f"（已达上限 {lim}，结果可能不完整，请按 product_no/warehouse/component_no 细化）" if truncated else ""
    text = "\n".join(
        [
            f"[生产领料计划查询 | {DB_LABELS[db]} | 共 {len(rows)} 行{cap_hint}]",
            header,
            sep,
            *lines,
        ]
    )
    return {
        "ok": True,
        "tool": "erp_stock_pick",
        "action": "plan_lines",
        "db": db,
        "rows": rows,
        "cols": q.get("cols", []),
        "truncated": truncated,
        "text": text,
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
        raise AdapterError("INVALID_DATABASE", f"不支持的账套：{raw_db!r}")
    if db not in ALLOWED_DATABASES:
        raise AdapterError("INVALID_DATABASE", f"不支持的账套：{db}（仅支持 newnuvo / nuvo / maixu / hangka）。")

    cfg, bh = _check_access(caller, db)

    raw_action = args.get("action")
    if not isinstance(raw_action, str) or raw_action.strip() not in ALLOWED_ACTIONS:
        raise AdapterError("INVALID_ARG", f"不支持的操作类型：{raw_action!r}。")
    action = raw_action.strip()

    if action == "plan_lines":
        return _handle_plan_lines(args, db, pipe_query or _default_pipe_query)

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
            "正式落库（commit=true）必须提供 4~200 字的单行审批说明 note（例如「王晓莲同意：开 PO.PO26B05005 01仓生产领料单 10行」）。",
        )

    warehouse = str(args.get("warehouse") or "").strip() if isinstance(args.get("warehouse"), str) else ""
    if not _WH_RE.match(warehouse) or ".." in warehouse or warehouse.startswith("-"):
        raise AdapterError("INVALID_ARG", "参数错误：请提供有效的仓库编码 warehouse（如 01 元器件仓库、12 车间库）。")

    raw_dept = args.get("dept_no")
    if raw_dept is None or (isinstance(raw_dept, str) and not raw_dept.strip()):
        dept_no = "010501"
    elif isinstance(raw_dept, str):
        dept_no = raw_dept.strip()
    else:
        raise AdapterError("INVALID_ARG", "参数错误：dept_no 必须为字符串。")
    if not _DEPT_RE.match(dept_no) or ".." in dept_no or dept_no.startswith("-"):
        raise AdapterError("INVALID_ARG", f"参数错误：dept_no 格式无效（收到：{dept_no}；常用 010501 制造部）。")

    raw_items = args.get("items")
    raw_items_file = args.get("items_file")
    if raw_items_file is not None and not isinstance(raw_items_file, str):
        raise AdapterError("INVALID_ARG", "参数错误：items_file 必须为字符串路径。")
    items_file = raw_items_file.strip() if isinstance(raw_items_file, str) else ""
    if raw_items is not None and items_file:
        raise AdapterError("INVALID_ARG", "参数错误：items 与 items_file 不能同时传入，请二选一。")
    if items_file:
        items = _load_items_from_file(items_file, caller)
    else:
        items = raw_items
    if not isinstance(items, list) or not items or len(items) > MAX_CREATE_ITEMS:
        raise AdapterError("INVALID_ARG", f"参数错误：items 必须包含 1~{MAX_CREATE_ITEMS} 条领料明细。")

    serialized: list[str] = []
    pick_items: list[dict[str, Any]] = []
    for idx, row in enumerate(items, start=1):
        if not isinstance(row, dict):
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行明细必须为对象。")
        bad_keys = sorted(set(row.keys()) - _ITEM_ALLOWED_ARGS)
        if bad_keys:
            raise AdapterError("UNKNOWN_ARG", f"第 {idx} 行含不支持字段：{', '.join(bad_keys)}")
        item_no = str(row.get("item_no") or "").strip() if isinstance(row.get("item_no"), str) else ""
        if not item_no or len(item_no) > 60 or item_no.startswith("-") or _ITEM_BAD_RE.search(item_no):
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行料号格式无效（{item_no or '空'}）。")
        qty_raw = row.get("qty")
        if not _is_finite_number(qty_raw) or float(qty_raw) <= 0 or float(qty_raw) >= 1e9:
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行领料数量必须大于 0（{qty_raw}）。")
        qty_str = _format_decimal(float(qty_raw))

        price_str = ""
        price_raw = row.get("price")
        if price_raw is not None:
            if not _is_finite_number(price_raw) or float(price_raw) < 0 or float(price_raw) >= 1e9:
                raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行单价无效（{price_raw}）。")
            if float(price_raw) > 0:
                price_str = _format_decimal(float(price_raw))

        loc = str(row.get("location") or "").strip() if row.get("location") is not None else ""
        if row.get("location") is not None and not isinstance(row.get("location"), str):
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行库位必须为字符串。")
        if loc and (len(loc) > 40 or loc.startswith("-") or _LOC_ORD_BAD_RE.search(loc)):
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行库位格式无效（{loc}）。")

        ord_no = str(row.get("order_no") or "").strip() if row.get("order_no") is not None else ""
        if row.get("order_no") is not None and not isinstance(row.get("order_no"), str):
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行订单号必须为字符串。")
        if ord_no and (len(ord_no) > 40 or ord_no.startswith("-") or _LOC_ORD_BAD_RE.search(ord_no)):
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行订单号格式无效（{ord_no}）。")

        plan_xh = str(row.get("plan_xh") or "").strip() if row.get("plan_xh") is not None else ""
        if row.get("plan_xh") is not None and not isinstance(row.get("plan_xh"), str):
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行 plan_xh 必须为数字字符串。")
        if plan_xh and not _PLAN_XH_RE.match(plan_xh):
            raise AdapterError("INVALID_ARG", f"参数错误：第 {idx} 行 plan_xh 必须为纯数字计划行号（收到：{plan_xh}）。")

        fields = [item_no, qty_str, price_str, loc, ord_no, plan_xh]
        while len(fields) > 2 and fields[-1] == "":
            fields.pop()
        serialized.append(":".join(fields))
        pick_items.append(
            {
                "item_no": item_no,
                "qty": qty_str,
                "price": price_str if price_str else None,
                "has_price": bool(price_str),
                "location": loc,
                "order_no": ord_no,
                "plan_xh": plan_xh,
            }
        )

    bm = ""
    raw_bm = args.get("by_man")
    if raw_bm is not None and str(raw_bm).strip() != "":
        if not isinstance(raw_bm, str):
            raise AdapterError("INVALID_ARG", "参数错误：by_man 必须为字符串。")
        bm = raw_bm.strip()
        if len(bm) > 30 or bm.startswith("-") or _CTRL_LINE_RE.search(bm):
            raise AdapterError("INVALID_ARG", "参数错误：by_man 格式无效。")

    dj = ""
    raw_dj = args.get("dj_no")
    if raw_dj is not None and str(raw_dj).strip() != "":
        if not isinstance(raw_dj, str):
            raise AdapterError("INVALID_ARG", "参数错误：dj_no 必须为字符串。")
        dj = raw_dj.strip()
        if len(dj) > 30 or dj.startswith("-") or _SQL_BAD_RE.search(dj):
            raise AdapterError("INVALID_ARG", "参数错误：dj_no 格式无效。")

    def_loc = ""
    raw_loc = args.get("location")
    if raw_loc is not None and str(raw_loc).strip() != "":
        if not isinstance(raw_loc, str):
            raise AdapterError("INVALID_ARG", "参数错误：location 必须为字符串。")
        def_loc = raw_loc.strip()
        if len(def_loc) > 40 or def_loc.startswith("-") or _LOC_ORD_BAD_RE.search(def_loc):
            raise AdapterError("INVALID_ARG", "参数错误：location 格式无效。")

    caller_ch, _caller_raw, caller_bare = _caller_identity(caller)
    digest_payload: dict[str, Any] = {
        "tool": "erp_stock_pick",
        "action": "create",
        "db": db,
        "operator": bh,
        "caller_contact": f"{caller_ch}:{caller_bare}",
        "warehouse": warehouse,
        "dept_no": dept_no,
        "by_man": bm,
        "dj_no": dj,
        "location": def_loc,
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

    # Hard-lock event_no=2002 (011008 workshop production picking draft; never stock-audit).
    try:
        tx_plan = build_stock_new_plan(
            event_no="2002",
            warehouse=warehouse,
            items=pick_items,
            dept_no=dept_no,
            dj_no=dj,
            by_man=bm,
            default_location=def_loc,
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

    exec_timeout = LARGE_EXEC_TIMEOUT_S if len(items) > 200 else EXEC_TIMEOUT_S
    try:
        exec_rc, exec_out = run_tx_plan_via_ps(
            tx_plan,
            erp_cli_path=cfg.erp_cli_path,
            database=db,
            session_file=session_file,
            commit=commit,
            timeout_s=exec_timeout,
            ps_runner=run_ps,
        )
    except ValueError as exc:
        raise AdapterError("INVALID_ARG", str(exc)) from exc
    clean_out = _sanitize_output(exec_out)
    mode_label = "正式落库（COMMIT，新单未扣账）" if commit else "预演模式（DRY-RUN，未落库）"
    header = f"[车间生产领料出库 2002 | {DB_LABELS[db]} | 仓库 {warehouse} | 部门 {dept_no} | 操作员 {bh} | {mode_label}]"

    if exec_rc != 0:
        raise AdapterError("ERP_WRITE_FAILED", f"{header}\n执行未通过：\n{clean_out or '未知错误'}")

    res: dict[str, Any] = {
        "ok": True,
        "tool": "erp_stock_pick",
        "action": "create",
        "db": db,
        "warehouse": warehouse,
        "dept_no": dept_no,
        "operator": bh,
        "commit": commit,
        "text": "",
    }
    if commit:
        footer = (
            "\n提示：单据已生成为『新单』，未扣减库存；请在桌面 ERP『车间生产领料出库』核对后交仓库审核（如为模拟练习，核对完可直接删除该新单）。"
        )
        res["text"] = f"{header}\n{clean_out}{footer}"
    else:
        minted = guard.mint(digest_payload, caller)
        res["preview_token"] = minted
        footer = (
            f"\npreview_token={minted}"
            "\n提示：以上为 DRY-RUN 事务预演结果，尚未写入 ERP；经对方下一轮明确确认后，传入 commit=true、上述 preview_token 及 note 落库（严禁同轮自批）。"
        )
        res["text"] = f"{header}\n{clean_out}{footer}"
    return res


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
