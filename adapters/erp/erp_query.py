#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter wrapping legacy `erp_query_tool.ts`.

Exposes `erp_query` (lock=`erp`, read-only + optional local file export / delivery)
under `adapters/erp/erp_service.py`, delegating SQL execution and `xt_yhqx` menu
checks to `DWS_ERP_QUERY_SCRIPT` (`erp_query.py`) with zero shell interpolation.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._common import decode_ps_bytes  # noqa: E402
from adapters._export_deliver import (  # noqa: E402
    build_safe_subprocess_env,
    deliver_export_file,
    is_bare_id_allowed_for_channel,
    normalize_chat_type,
    parse_caller_identity,
)
from adapters._tool_compat import is_reparse_or_symlink  # noqa: E402
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402
from adapters.erp._erp_cli import (  # noqa: E402
    ALLOWED_DATABASES,
    extract_wecom_map_bh,
    resolve_erp_bh,
)

DEFAULT_CONFIG = r"D:\work\sksoft-erp\prompt\erp-agent-config.json"
QUERY_TIMEOUT_S = 30.0
EXPORT_TIMEOUT_S = 180.0

QUERY_KEYS: tuple[str, ...] = (
    "stock",
    "stock_sum",
    "stock_flow",
    "stock_doc",
    "item",
    "bom",
    "bom_where",
    "bom_tree",
    "price",
    "price_receipts",
    "price_orders",
    "price_supply",
    "supplier",
    "po_plan",
    "po",
    "po_open",
    "po_track",
    "iqc",
    "iqc_defect",
    "oqc",
    "ipqc",
    "plan",
    "shortage",
    "so",
    "payable",
    "payable_sum",
    "emp_roster",
    "emp",
)

_ALLOWED_ARGS = frozenset(
    {
        "query",
        "item",
        "kw",
        "no",
        "client",
        "since",
        "until",
        "days",
        "limit",
        "warehouse",
        "type",
        "dept",
        "event",
        "state",
        "planner",
        "levels",
        "include_closed",
        "uninvoiced",
        "db",
        "export",
        "deliver",
    }
)
_STR_FLAG_MAP: tuple[tuple[str, str], ...] = (
    ("item", "--item"),
    ("kw", "--kw"),
    ("no", "--no"),
    ("client", "--client"),
    ("since", "--since"),
    ("until", "--until"),
    ("warehouse", "--warehouse"),
    ("type", "--type"),
    ("dept", "--dept"),
    ("event", "--event"),
    ("state", "--state"),
    ("planner", "--planner"),
    ("db", "--db"),
)
_INT_FLAG_MAP: tuple[tuple[str, str], ...] = (
    ("days", "--days"),
    ("limit", "--limit"),
    ("levels", "--levels"),
)
_ALLOWED_EXPORT_EXTS = frozenset({".xlsx", ".csv", ".json"})
_WIN_RESERVED_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_SAFE_QUERY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_SAFE_BH_RE = re.compile(r"^[A-Za-z0-9_.-]{1,30}$")
_LABEL_UNSAFE_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")
_ROWS_POS_RE = re.compile(r"行数：[1-9]\d*")
_EXPORT_ROWS_POS_RE = re.compile(r"(?:^|[\s（；])[1-9]\d*\s*行")
_EXPORT_ROWS_ZERO_RE = re.compile(r"(?:^|[\s（；])0\s*行")


def _is_empty_so_output(text: str, *, exported: bool) -> bool:
    if exported:
        return bool(_EXPORT_ROWS_ZERO_RE.search(text)) and not _EXPORT_ROWS_POS_RE.search(text)
    return not _ROWS_POS_RE.search(text) and ("行数：0" in text or "（无数据）" in text)

_FEATURE_CACHE: dict[str, tuple[int, int, dict[str, bool]]] = {}


def _read_features() -> dict[str, bool]:
    cfg_path = Path((os.environ.get("DWS_AGENT_CONFIG") or DEFAULT_CONFIG).strip())
    try:
        st = cfg_path.stat()
    except OSError:
        return {}
    key = str(cfg_path)
    cached = _FEATURE_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    try:
        raw = cfg_path.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    feats_raw = parsed.get("features")
    feats: dict[str, bool] = {}
    if isinstance(feats_raw, dict):
        for k, v in feats_raw.items():
            if isinstance(k, str) and isinstance(v, bool):
                feats[k] = v
    _FEATURE_CACHE[key] = (st.st_mtime_ns, st.st_size, feats)
    return feats


def _feature_enabled(name: str) -> bool:
    """Match legacy `agent_features.ts`: missing config or omitted flag defaults to True."""
    val = _read_features().get(name)
    return True if val is None else val


def _caller_identity(caller: dict[str, Any]) -> tuple[str, str, str]:
    """Return `(channel, raw_contact_id, bare_contact_id)` strictly from gateway `caller`."""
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


def _wecom_map_path(script_path: Path) -> Path:
    explicit = (os.environ.get("DWS_ERP_WECOM_MAP") or "").strip()
    if explicit:
        return Path(explicit)
    return script_path.resolve().parent.parent / "erp-wecom-map.json"


def _resolve_query_identity(
    caller: dict[str, Any],
    script_path: Path,
    db: str | None,
) -> tuple[str, str]:
    """Resolve `(wecom_id_for_script, operator_bh)` from wecom-map or gateway `caller.accounts.erp`.

    Returns `("", bh)` when no wecom-map entry exists and the caller is bound via gateway
    `caller.account` / `caller.accounts.erp`. Fails closed with `UNBOUND_ERP_ACCOUNT` otherwise.
    """
    channel, raw_cid, bare_cid = _caller_identity(caller)
    map_path = _wecom_map_path(script_path)
    candidates = _map_candidates(channel, raw_cid, bare_cid)

    if map_path.is_file() and candidates:
        try:
            data = json.loads(map_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise AdapterError("CONFIG_UNAVAILABLE", f"绑定表不可读：{exc}") from exc
        by_wecom = data.get("by_wecom_id") if isinstance(data, dict) else None
        if isinstance(by_wecom, dict):
            for key in candidates:
                if key not in by_wecom:
                    continue
                ent = by_wecom[key]
                bh = extract_wecom_map_bh(ent, db)
                if not bh or bh.lower() == "ask":
                    raise AdapterError(
                        "UNBOUND_ERP_ACCOUNT",
                        "该用户的 ERP 绑定待管理员审批或未完成绑定。",
                        details={"contact_id": bare_cid},
                    )
                if not _SAFE_BH_RE.match(bh) or ".." in bh or bh.startswith("-"):
                    raise AdapterError("INVALID_ERP_ACCOUNT", f"绑定的 ERP 操作员编号格式无效：{bh!r}")
                return key, bh

    if "account" in caller or "accounts" in caller:
        bh = resolve_erp_bh(caller, db or "newnuvo")
        return "", bh

    raise AdapterError(
        "UNBOUND_ERP_ACCOUNT",
        "当前账号尚未绑定 ERP 操作员，无法执行 ERP 查询。",
        details={"contact_id": bare_cid or None},
    )


def _validate_export_filename(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AdapterError("INVALID_EXPORT_PATH", "export 必须为纯文件名字符串（.xlsx/.csv/.json）。")
    name = raw.strip()
    if not name or name in {".", ".."} or ".." in name:
        raise AdapterError("INVALID_EXPORT_PATH", f"非法的导出文件名：{raw!r}")
    if any(ch in name for ch in ("/", "\\", ":", "\x00", "\r", "\n")) or any(ord(ch) < 32 for ch in name):
        raise AdapterError("INVALID_EXPORT_PATH", f"export 禁止包含路径分隔符或控制字符：{raw!r}")
    if name.startswith(("-", ".")) or name.endswith((".", " ")):
        raise AdapterError("INVALID_EXPORT_PATH", f"非法的导出文件名：{raw!r}")
    p = Path(name)
    if p.name != name or p.suffix.lower() not in _ALLOWED_EXPORT_EXTS:
        raise AdapterError(
            "INVALID_EXPORT_PATH",
            f"export 仅支持 {', '.join(sorted(_ALLOWED_EXPORT_EXTS))} 纯文件名：{raw!r}",
        )
    if p.stem.upper() in _WIN_RESERVED_STEMS:
        raise AdapterError("INVALID_EXPORT_PATH", f"export 不能使用系统保留名：{raw!r}")
    return name


def _export_target(export_name: str, label: str, script_path: Path) -> tuple[Path, str]:
    safe_name = _validate_export_filename(export_name)
    base_raw = (os.environ.get("DWS_ERP_EXPORT_DIR") or "").strip()
    base_dir = Path(base_raw) if base_raw else (script_path.resolve().parent.parent / "exports")
    safe_label = _LABEL_UNSAFE_RE.sub("_", str(label or "")).strip("._")
    if not safe_label or safe_label in {".", ".."}:
        safe_label = "anon"
    user_dir = base_dir / safe_label
    target = user_dir / safe_name

    for check_path in (base_dir, user_dir, target):
        if is_reparse_or_symlink(check_path):
            raise AdapterError("INVALID_EXPORT_PATH", f"symlink/reparse blocked: {check_path}")

    base_resolved = base_dir.resolve()
    target_resolved = target.resolve()
    if not target_resolved.is_relative_to(base_resolved):
        raise AdapterError("INVALID_EXPORT_PATH", f"导出路径越界：{export_name!r}")
    return target_resolved, safe_label


def _validate_flag_text(name: str, raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"{name} 必须为字符串。")
    val = raw.strip()
    if not val:
        return None
    if "\x00" in val or "\r" in val or "\n" in val:
        raise AdapterError("INVALID_ARG", f"{name} 含非法控制字符。")
    if val.startswith("-"):
        raise AdapterError("INVALID_ARG", f"{name} 不能以 '-' 开头。")
    return val


def _validate_flag_int(name: str, raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise AdapterError("INVALID_ARG", f"{name} 必须为整数。")
    if raw < 0:
        raise AdapterError("INVALID_ARG", f"{name} 不能为负数。")
    return str(raw)


def _validate_bool(name: str, raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise AdapterError("INVALID_ARG", f"{name} 必须为布尔值。")
    return raw


_QUERY_ENV_KEYS: tuple[str, ...] = (
    "NUVO_PERMISSIONS_FILE",
    "DWS_ERP_WECOM_MAP",
    "DWS_AGENT_CONFIG",
    "DWS_ERP_PIPE_PATH",
    "ERP_QUERY_LOG",
)


def _build_child_env(caller: dict[str, Any], wecom_id: str) -> dict[str, str]:
    extra: dict[str, str] = {}
    if wecom_id:
        channel, _, _ = _caller_identity(caller)
        extra["DWS_TASK_CONTEXT"] = json.dumps(
            {
                "channel": channel,
                "chat_type": normalize_chat_type(caller.get("chat_type")),
                "conversation_id": str(caller.get("conversation_id") or "").strip(),
                "contact_id": wecom_id,
                "principal": str(caller.get("principal") or "").strip(),
            },
            ensure_ascii=False,
        )
    return build_safe_subprocess_env(allowed_keys=_QUERY_ENV_KEYS, extra=extra)


def _resolve_python_bin() -> str:
    explicit = (os.environ.get("DWS_TASK_PYTHON") or "").strip()
    if explicit:
        return explicit
    return sys.executable or "python"


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "erp_query",
                "action": "erp_query",
                "lock": "erp",
                "description": (
                    "查 sksoft ERP（只读）。按业务名词查：库存、物料、BOM、价格、供应商、采购计划(生成/下达)/采购订单/在途/跟踪、"
                    "检验记录、生产计划、缺料、应付余额、员工名册。查客户订单/生产订单/交期请用 plan（010603，kc_ddjh）；"
                    "罗孚四库未启用销售模块，so（070605）恒为 0 行。权限按你代表的那位 ERP 操作员的菜单权限校验，"
                    "返回 Markdown 表（含库名/行数/耗时），无权限会直接说明缺哪个菜单。先用 query=list 看全部 key 与参数。"
                    "多数查询默认四库同时查（newnuvo/nuvo/maixu/hangka），历史类查询默认回看 365 天。"
                    "用户要 Excel/表格/导出/清单文件时，用 export 参数一步生成（数据不经过对话、不受 limit 限制）："
                    "文件存到 exports/<操作员>/ 备份，默认仅落盘不外发，传 deliver=true 自动交付给发起人。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["query"],
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": (
                                f"查询 key：{' | '.join(QUERY_KEYS)}；或 list。"
                                "查客户订单/生产订单/交期请用 plan（010603，kc_ddjh）；"
                                "罗孚四库未启用销售模块，so（070605）恒为 0 行"
                            ),
                        },
                        "item": {"type": "string", "description": "物料编号精确匹配，如 11C1K17815AQ"},
                        "kw": {"type": "string", "description": "名称/规格关键词（忽略连字符与空格）"},
                        "no": {"type": "string", "description": "单据号（采购单号/订单号/收货号/库存单据号）"},
                        "client": {"type": "string", "description": "供应商或客户名称关键词"},
                        "since": {"type": "string", "description": "起始日期 YYYY-MM-DD"},
                        "until": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
                        "days": {"type": "integer", "description": "未给 since 时的回看天数（默认 365）"},
                        "limit": {"type": "integer", "description": "最多返回行数（默认 200，上限 2000）；导出时忽略"},
                        "warehouse": {"type": "string", "description": "仓库编号或名称关键词（仅 stock）"},
                        "type": {"type": "string", "description": "物料类别（仅 item）"},
                        "dept": {"type": "string", "description": "部门名称关键词（emp_roster/emp）"},
                        "event": {"type": "string", "description": "库存事务类别（仅 stock_doc）"},
                        "state": {"type": "string", "description": "采购计划单据状态（新计划/已接收/已下达，仅 po_plan）"},
                        "planner": {"type": "string", "description": "计划员或采购员姓名关键词（仅 po_plan）"},
                        "levels": {"type": "integer", "description": "BOM 层数 1–6（仅 bom_tree，默认 3）"},
                        "include_closed": {"type": "boolean", "description": "含已完成采购行（仅 po_open）"},
                        "uninvoiced": {"type": "boolean", "description": "只看未开票（仅 payable_sum）"},
                        "db": {"type": "string", "description": "限定单库：newnuvo/nuvo/maixu/hangka"},
                        "export": {
                            "type": "string",
                            "description": "导出文件名（.xlsx/.csv/.json），如 库存汇总.xlsx：每库最多 5 万行；文件存到 exports/<操作员>/",
                        },
                        "deliver": {
                            "type": "boolean",
                            "description": "配合 export 使用：是否立即推送给发起人（默认 false，仅落盘不外发）",
                        },
                    },
                },
            }
        ]
    }


def _default_runner(
    cmd: list[str],
    env: dict[str, str],
    timeout_s: float,
) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        timeout=timeout_s,
        shell=False,
        check=False,
    )
    return proc.returncode, decode_ps_bytes(proc.stdout), decode_ps_bytes(proc.stderr)


def handle_request(
    req: dict[str, Any],
    *,
    runner: Callable[[list[str], dict[str, str], float], tuple[int, str, str]] | None = None,
    deliver_fn: Callable[..., dict[str, Any]] | None = None,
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

    if not _feature_enabled("query"):
        raise AdapterError(
            "FEATURE_DISABLED",
            "ERP 查询功能暂时关闭（管理员配置 features.query=false），请转告对方稍后再试。",
        )

    script_raw = (os.environ.get("DWS_ERP_QUERY_SCRIPT") or "").strip()
    if not script_raw:
        raise AdapterError("SCRIPT_MISSING", "未配置 DWS_ERP_QUERY_SCRIPT。")
    script_path = Path(script_raw)
    if not script_path.is_file():
        raise AdapterError("SCRIPT_MISSING", f"未找到 ERP 查询脚本：{script_path.name}")

    raw_query = args.get("query")
    if not isinstance(raw_query, str) or not _SAFE_QUERY_RE.match(raw_query.strip()):
        raise AdapterError("INVALID_ARG", f"非法的 query 参数：{raw_query!r}")
    query = raw_query.strip()

    db_val = _validate_flag_text("db", args.get("db"))
    if db_val is not None:
        db_val = db_val.lower()
        if db_val not in ALLOWED_DATABASES:
            raise AdapterError("INVALID_DATABASE", f"不支持的账套：{db_val!r}")

    should_deliver = _validate_bool("deliver", args.get("deliver"), default=False)
    include_closed = _validate_bool("include_closed", args.get("include_closed"), default=False)
    uninvoiced = _validate_bool("uninvoiced", args.get("uninvoiced"), default=False)

    wecom_id = ""
    operator_bh = ""
    if query != "list":
        wecom_id, operator_bh = _resolve_query_identity(caller, script_path, db_val)

    raw_export = args.get("export")
    export_off = False
    export_name = ""
    if raw_export is not None and str(raw_export).strip() != "":
        if not _feature_enabled("export"):
            export_off = True
        else:
            export_name = _validate_export_filename(raw_export)

    _, _, bare_cid = _caller_identity(caller)
    label_seed = operator_bh or bare_cid or "anon"
    export_file: Path | None = None
    safe_label = label_seed
    cli_args: list[str] = [str(script_path), query]

    if query != "list":
        if export_name:
            export_file, safe_label = _export_target(export_name, label_seed, script_path)
        for arg_name, flag in _STR_FLAG_MAP:
            val = db_val if arg_name == "db" else _validate_flag_text(arg_name, args.get(arg_name))
            if val is not None:
                cli_args.extend([flag, val])
        for arg_name, flag in _INT_FLAG_MAP:
            val = _validate_flag_int(arg_name, args.get(arg_name))
            if val is not None:
                cli_args.extend([flag, val])
        if export_file is not None:
            cli_args.extend(["--out", str(export_file)])
        if include_closed:
            cli_args.append("--include-closed")
        if uninvoiced:
            cli_args.append("--uninvoiced")
        if wecom_id:
            cli_args.extend(["--wecom-id", wecom_id])
        else:
            cli_args.extend(["--bh", operator_bh])

    cmd = [_resolve_python_bin(), *cli_args]
    child_env = _build_child_env(caller, wecom_id)
    timeout_s = EXPORT_TIMEOUT_S if export_file is not None else QUERY_TIMEOUT_S
    exec_fn = runner or _default_runner
    try:
        rc, out, err = exec_fn(cmd, child_env, timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise AdapterError(
            "EXEC_TIMEOUT",
            "erp_query export timed out" if export_file is not None else "erp_query timed out",
        ) from exc
    except OSError as exc:
        raise AdapterError("ERP_QUERY_ERROR", f"启动 erp_query 失败：{type(exc).__name__}") from exc

    text = out.strip()
    if not text:
        raise AdapterError("ERP_QUERY_ERROR", f"erp_query exited {rc}: {err.strip()[-300:]}")

    exported = False
    if export_file is not None and text.startswith("已导出"):
        try:
            exported = export_file.is_file() and export_file.stat().st_size > 0
        except OSError:
            exported = False

    note = "\n（导出功能暂时关闭，只返回表格内容）" if export_off else ""
    result: dict[str, Any] = {
        "ok": rc == 0,
        "tool": "erp_query",
        "query": query,
        "exit_code": rc,
        "exported": exported,
        "delivered": False,
        "operator": operator_bh or None,
    }
    if rc == 2:
        result["denied"] = True

    so_hint = ""
    if query == "so" and rc == 0:
        so_check_text = text
        if exported and export_file is not None:
            so_check_text = so_check_text.replace(str(export_file), "", 1)
            if "：" in so_check_text:
                so_check_text = so_check_text.split("：", 1)[-1]
        if _is_empty_so_output(so_check_text, exported=exported):
            so_hint = (
                "\n提示：罗孚四库均未启用独立销售订单模块（xs_order_master/detail 恒为 0 行），"
                "查客户/生产订单请改用 erp_query(query=\"plan\")（010603 订单产品计划 kc_ddjh）；"
                "若提示缺 010603 菜单权限可联系管理员开通。"
            )

    if exported and export_file is not None and not should_deliver:
        result["file"] = str(export_file)
        result["label"] = safe_label
        result["text"] = (
            f"{text}\n已按 deliver=false 仅落盘未推送（文件路径：{export_file}）；"
            f"加工完成后可用 deliver_file 发送最终成品。{so_hint}{note}"
        )
        return result

    delivery_msg = ""
    if exported and export_file is not None and should_deliver:
        deliver = deliver_fn or deliver_export_file
        delivery_res = deliver(export_file, caller, label=safe_label)
        result["delivery"] = delivery_res
        result["label"] = safe_label
        result["delivered"] = delivery_res.get("mode") in {"pushed", "share"}
        delivery_msg = str(delivery_res.get("message") or "").strip()

    body = text.replace(str(export_file), export_file.name) if export_file is not None else text
    result["text"] = (f"{body}\n{delivery_msg}" if delivery_msg else body) + so_hint + note
    return result


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
