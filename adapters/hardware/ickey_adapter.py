#!/usr/bin/env python3
"""Pulsar `kind: exec` adapter for read-only ICKey queries (`ickey_query`).

Parity migration of legacy `ickey_query_tool.ts`:
  - Service name: `ickey`, tool name: `ickey_query`, lock: `ickey`.
  - Wraps `services/ickey/ickey_query.py` (`DWS_ICKEY_QUERY_SCRIPT` overrides default).
  - Enforces whitelist via `DWS_ICKEY_WECOM_MAP` (or `ICKEY_WECOM_MAP` / default map path)
    against gateway-verified `caller` identity (`dws:<uid>` -> bare uid).
  - Forwards `ICKEY_APPID`, `ICKEY_APPKEY`, and `ICKEY_BASE` explicitly to the child process
    while redacting `ICKEY_APPKEY` from all stdout, stderr, and error messages.
  - Preserves sandbox environment warning whenever `ICKEY_BASE` points at a sandbox host.
  - Validates `export` as a pure `.xlsx` filename (no traversal/separators), verifies the output
    file stays strictly inside the export root (no symlinks/reparse points), and delivers via
    `adapters._export_deliver.deliver_export_file`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from adapters._export_deliver import (  # noqa: E402
    build_safe_subprocess_env,
    build_task_context,
    deliver_export_file,
    is_bare_id_allowed_for_channel,
    normalize_chat_type,
    parse_caller_identity,
)
from adapters._tool_compat import is_reparse_or_symlink  # noqa: E402
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

SERVICE_NAME = "ickey"
TOOL_NAME = "ickey_query"
LOCK_NAME = "ickey"
QUERY_TIMEOUT_SEC = 30.0
QUOTE_TIMEOUT_SEC = 90.0
EXPORT_TIMEOUT_SEC = 180.0
DEFAULT_ICKEY_SCRIPT = _REPO_ROOT / "services" / "ickey" / "ickey_query.py"
SANDBOX_NOTICE = "注意：当前连的是云汉芯城沙箱环境，商品和报价只是示例数据。"
VALID_QUERIES: tuple[str, ...] = ("list", "search", "sku", "quote", "orders", "order")

_ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "SystemRoot",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "HOME",
    "APPDATA",
    "LOCALAPPDATA",
    "COMPUTERNAME",
    "HOSTNAME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ICKEY_LOG_DIR",
    "NUVO_ADMIN_CONTACT",
)

_ALLOWED_ARGS = frozenset({
    "query", "kw", "qty", "maf", "exact", "supplier", "sku", "bom",
    "instead", "replaceMaf", "hk", "since", "until", "page", "pageSize",
    "order", "export", "deliver",
})

_FILE_LINE_RE = re.compile(r"^文件[：:]\s*(.+?)\s*$")
_BOM_SPLIT_RE = re.compile(r"\r?\n|;")
_STRIP_PREFIX = f"mcp__{SERVICE_NAME}__"
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

RunnerFn = Callable[[list[str], dict[str, str], float], tuple[int, str, str]]
DeliverFn = Callable[..., dict[str, Any]]


def _resolve_caller_identity(caller: dict[str, Any]) -> tuple[str, str]:
    try:
        channel, bare_uid = parse_caller_identity(caller)
    except ValueError as exc:
        msg = str(exc)
        if "CHANNEL_MISMATCH" in msg:
            raise AdapterError("CHANNEL_MISMATCH", msg) from exc
        raise AdapterError("INVALID_IDENTITY", msg) from exc
    if "\x00" in bare_uid:
        raise AdapterError("INVALID_IDENTITY", "caller.contact_id 不能包含空字节。")
    return channel, bare_uid


def _lookup_map_entry(mapping: Mapping[str, Any], channel: str, bare_uid: str) -> Any:
    prefixed_key = f"{channel}:{bare_uid}"
    if prefixed_key in mapping:
        return mapping[prefixed_key]
    if is_bare_id_allowed_for_channel(channel, bare_uid):
        return mapping.get(bare_uid)
    return None


def _reject_nul_chars(value: Any, field: str = "arguments") -> None:
    if isinstance(value, str):
        if "\x00" in value:
            raise AdapterError("INVALID_ARGUMENT", f"{field} 不能包含空字节。")
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and "\x00" in k:
                raise AdapterError("INVALID_ARGUMENT", f"{field} 键名不能包含空字节。")
            _reject_nul_chars(v, f"{field}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _reject_nul_chars(item, f"{field}[{idx}]")


def _admin_contact() -> str:
    return (os.environ.get("NUVO_ADMIN_CONTACT") or "").strip() or "系统管理员"


def _resolve_script() -> Path:
    explicit = (os.environ.get("DWS_ICKEY_QUERY_SCRIPT") or "").strip()
    if explicit:
        return Path(explicit)
    return DEFAULT_ICKEY_SCRIPT


def _resolve_python_bin() -> str:
    explicit = (os.environ.get("DWS_TASK_PYTHON") or "").strip()
    if explicit:
        return explicit
    return sys.executable


def _resolve_map_file(script: Path) -> Path:
    for key in ("DWS_ICKEY_WECOM_MAP", "ICKEY_WECOM_MAP"):
        explicit = (os.environ.get(key) or "").strip()
        if explicit:
            return Path(explicit)
    return script.resolve().parent.parent / "ickey-wecom-map.json"


def _resolve_export_root(script: Path, caller: dict[str, Any] | None = None) -> Path:
    from adapters._tool_compat import (
        is_owner_caller as _is_owner,
        validate_lane_dir as _validate_lane,
    )

    lane_dir, lane_err = _validate_lane(caller.get("lane_dir") if isinstance(caller, dict) else None)
    if lane_err:
        raise AdapterError("INVALID_EXPORT_PATH", f"非法的 lane_dir：{lane_err}")
    if lane_dir is not None:
        exp_dir = lane_dir / "exports"
        if is_reparse_or_symlink(exp_dir):
            raise AdapterError("INVALID_EXPORT_PATH", "lane exports 目录不能是符号链接或重解析点。")
        exp_dir.mkdir(parents=True, exist_ok=True)
        return exp_dir
    if isinstance(caller, dict) and not _is_owner(caller):
        raise AdapterError("MISSING_LANE_DIR", "非 owner 调用缺少合法 lane_dir，拒绝写入全局导出目录。")
    for key in ("DWS_ICKEY_EXPORT_DIR", "ICKEY_EXPORT_DIR"):
        explicit = (os.environ.get(key) or "").strip()
        if explicit:
            return Path(explicit)
    return script.resolve().parent.parent / "exports"


def _secret_variants(secret: str) -> tuple[str, ...]:
    if not secret:
        return ()
    variants: list[str] = []
    for candidate in (
        secret,
        urllib.parse.quote(secret, safe=""),
        urllib.parse.quote_plus(secret),
    ):
        if candidate and candidate not in variants:
            variants.append(candidate)
    variants.sort(key=len, reverse=True)
    return tuple(variants)


def _scrub_secret(obj: Any, secret: str) -> Any:
    variants = _secret_variants(secret)
    if not variants:
        return obj
    if isinstance(obj, str):
        out = obj
        for variant in variants:
            if variant in out:
                out = out.replace(variant, "***REDACTED***")
        return out
    if isinstance(obj, dict):
        return {_scrub_secret(k, secret): _scrub_secret(v, secret) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_secret(item, secret) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_scrub_secret(item, secret) for item in obj)
    return obj


def _redact_secret(text: str, appkey: str) -> str:
    return str(_scrub_secret(text, appkey))


def _check_allowlist(channel: str, bare_uid: str, map_file: Path) -> str:
    admin = _admin_contact()
    if not map_file.is_file():
        raise AdapterError(
            "CONFIG_MISSING",
            f"云汉芯城查询还没有配置好（白名单文件缺失），请联系{admin}。",
        )
    try:
        data = json.loads(map_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise AdapterError(
            "CONFIG_MISSING",
            f"云汉芯城查询还没有配置好（白名单文件无法解析），请联系{admin}。",
        ) from exc
    by_id = data.get("by_wecom_id") if isinstance(data, dict) else None
    if not isinstance(by_id, dict):
        raise AdapterError(
            "CONFIG_MISSING",
            f"云汉芯城查询还没有配置好（白名单格式异常），请联系{admin}。",
        )
    ent = _lookup_map_entry(by_id, channel, bare_uid)
    if not isinstance(ent, dict):
        if channel == "dws":
            msg = (
                '你还没有开通云汉芯城查询。可在私聊中调用 access_self_grant(kind="ickey", target="ickey") '
                "自助即时开通（群聊请转私聊办理）；若无法自助开通，请通过钉钉自助申请流程或由IT管理员在后台核查。"
            )
        else:
            msg = f"你还没有开通云汉芯城查询。请通过权限申请流程开通，或由{admin}在后台核查。"
        raise AdapterError("NOT_AUTHORIZED", msg)
    if ent.get("disabled"):
        raise AdapterError(
            "ACCOUNT_DISABLED",
            f"你的云汉芯城查询已经停用，有事请联系{admin}。",
        )
    return str(ent.get("name") or bare_uid).strip() or bare_uid


def _validate_export_filename(raw_name: Any) -> str:
    if not isinstance(raw_name, str):
        raise AdapterError("INVALID_EXPORT_NAME", "export 必须是字符串文件名。")
    if raw_name.endswith((".", " ")):
        raise AdapterError("INVALID_EXPORT_NAME", "导出文件名不能以点或空格结尾。")
    name = raw_name.strip()
    if (
        not name
        or "\x00" in name
        or os.path.isabs(name)
        or any(sep in name for sep in ("/", "\\", ":"))
        or name in (".", "..")
        or name.endswith((".", " "))
    ):
        raise AdapterError("INVALID_EXPORT_NAME", "导出文件名只允许纯文件名（不能带路径、盘符或 ..）。")
    stem, ext = os.path.splitext(name)
    if not stem or stem in (".", "..") or stem.endswith((".", " ")):
        raise AdapterError("INVALID_EXPORT_NAME", "导出文件名不合法。")
    win_base = name.split(".", 1)[0].rstrip(" ").upper()
    if win_base in _WIN_RESERVED_NAMES:
        raise AdapterError("INVALID_EXPORT_NAME", f"导出文件名不能使用 Windows 保留设备名：{win_base}。")
    if not ext:
        return f"{name}.xlsx"
    if ext.lower() != ".xlsx":
        raise AdapterError("INVALID_EXPORT_NAME", "导出后缀仅允许 .xlsx（拒绝 .csv/.json 等非 xlsx 后缀）。")
    return name


def _parse_exported_path(text: str) -> str:
    for line in reversed(text.splitlines()):
        m = _FILE_LINE_RE.match(line.strip())
        if m:
            return m.group(1).strip()
    return ""


def _validate_exported_file(raw_path: str, export_root: Path) -> Path:
    if not raw_path or "\x00" in raw_path:
        raise AdapterError("INVALID_EXPORT_PATH", "导出结果缺少有效文件路径。")
    candidate = Path(raw_path)
    root_resolved = export_root.resolve()
    if is_reparse_or_symlink(candidate):
        raise AdapterError("INVALID_EXPORT_PATH", "拒绝交付符号链接或重解析点导出文件。")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved) or resolved == root_resolved:
        raise AdapterError("INVALID_EXPORT_PATH", "导出文件路径越界：必须位于导出根目录内。")
    cur = candidate
    while cur != cur.parent:
        if cur.resolve() == root_resolved:
            break
        if is_reparse_or_symlink(cur):
            raise AdapterError("INVALID_EXPORT_PATH", "拒绝交付包含符号链接或重解析点目录的导出文件。")
        cur = cur.parent
    if not resolved.is_file() or resolved.stat().st_size <= 0:
        raise AdapterError("INVALID_EXPORT_PATH", "导出文件不存在或为空，未推送。")
    return resolved


def _split_bom(text: Any) -> list[str]:
    if text is None or text == "":
        return []
    if not isinstance(text, str):
        raise AdapterError("INVALID_ARGUMENT", "bom 必须是字符串。")
    return [
        line.strip()
        for line in _BOM_SPLIT_RE.split(text)
        if line.strip() and not line.strip().startswith("#")
    ]


def _append_arg(args: list[str], flag: str, value: Any) -> None:
    if value is None or value == "":
        return
    args.append(f"{flag}={value}")


def _build_child_env(
    caller: dict[str, Any],
    map_file: Path,
    export_root: Path,
) -> tuple[dict[str, str], str]:
    task_ctx = build_task_context(caller)
    task_ctx["chat_type"] = normalize_chat_type(caller.get("chat_type"))
    extra: dict[str, str] = {
        "PYTHONIOENCODING": "utf-8",
        "ICKEY_WECOM_MAP": str(map_file),
        "ICKEY_EXPORT_DIR": str(export_root),
        "DWS_TASK_CONTEXT": json.dumps(task_ctx, ensure_ascii=False),
    }
    for key in ("ICKEY_APPID", "ICKEY_APPKEY", "ICKEY_BASE"):
        val = os.environ.get(key)
        if val is not None:
            extra[key] = val
    appkey = os.environ.get("ICKEY_APPKEY") or ""
    env = build_safe_subprocess_env(_ALLOWED_ENV_KEYS, extra=extra)
    env.pop("DWS_TASK_CONTEXT_FILE", None)
    env.pop("ICKEY_ALLOW_CLI_OPERATOR", None)
    return env, appkey


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "action": TOOL_NAME,
                "lock": LOCK_NAME,
                "description": (
                    "查云汉芯城（元器件商城）的货、价、货期和订单，只读、不会下单。"
                    "query 可选：list（看可查项和参数说明，第一次用先调它）、"
                    "search（按型号查货：kw 型号、qty 需求数量、maf 厂牌、exact 型号精确匹配）、"
                    "sku（按云汉 SKU 查价：sku 是字符串数组）、"
                    "quote（BOM 配单询价：把用户贴的 BOM 整理成每行「型号|厂牌|数量」放进 bom，多行用换行分开，厂牌可留空）、"
                    "orders（云汉芯城订单列表：since/until 起止日期）、order（订单明细：order 订单号）。"
                    "谁能用由白名单决定：不在白名单会返回「你还没有开通…」，照原话转告，不要换个说法。"
                    "export 可给文件名把结果导出成 Excel 并自动推送给用户（不要带路径）。"
                    "返回的是 Markdown 表格加说明，用业务语言转述给用户，不要照搬内部字段名。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["query"],
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "list / search / sku / quote / orders / order",
                        },
                        "kw": {"type": "string", "description": "search：型号关键字，如 BAV99"},
                        "qty": {"type": "number", "description": "search：需求数量，默认 1"},
                        "maf": {"type": "string", "description": "search：厂牌（完全一致），如 VISHAY"},
                        "exact": {"type": "boolean", "description": "search：型号精确匹配"},
                        "supplier": {"type": "string", "description": "search/quote：供应商类型，如 云汉优选 / 国内现货"},
                        "sku": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "sku：云汉 SKU 列表（13 位数字）",
                        },
                        "bom": {
                            "type": "string",
                            "description": "quote：BOM 文本，每行「型号|厂牌|数量」，厂牌可空",
                        },
                        "instead": {"type": "boolean", "description": "quote：接受替代料"},
                        "replaceMaf": {"type": "boolean", "description": "quote：接受替代厂牌"},
                        "hk": {"type": "boolean", "description": "quote：香港交货"},
                        "since": {"type": "string", "description": "orders：起始日期 YYYY-MM-DD"},
                        "until": {"type": "string", "description": "orders：结束日期 YYYY-MM-DD"},
                        "page": {"type": "number", "description": "orders：页码，默认 1"},
                        "pageSize": {"type": "number", "description": "orders：每页条数，最大 20"},
                        "order": {"type": "string", "description": "order：云汉芯城订单号"},
                        "export": {"type": "string", "description": "导出 Excel 的文件名（不带路径，仅 .xlsx）"},
                        "deliver": {
                            "type": "boolean",
                            "description": "配合 export 使用：是否立即推送给发起人（默认 true，与原工具保持一致）",
                        },
                    },
                },
            }
        ]
    }


def _build_cli_args(
    script: Path,
    query: str,
    arguments: dict[str, Any],
    bare_uid: str,
    export_name: str,
) -> list[str]:
    args: list[str] = [str(script), query]
    _append_arg(args, "--kw", arguments.get("kw"))
    _append_arg(args, "--qty", arguments.get("qty"))
    _append_arg(args, "--maf", arguments.get("maf"))
    if arguments.get("exact") is True:
        args.append("--exact")
    _append_arg(args, "--supplier", arguments.get("supplier"))

    skus = arguments.get("sku")
    if skus is not None:
        if not isinstance(skus, list) or not all(isinstance(s, str) for s in skus):
            raise AdapterError("INVALID_ARGUMENT", "sku 必须是字符串数组。")
        for s in skus:
            _append_arg(args, "--sku", s)

    for line in _split_bom(arguments.get("bom")):
        args.append(f"--bom={line}")

    if arguments.get("instead") is True:
        args.append("--instead")
    if arguments.get("replaceMaf") is True:
        args.append("--replace-maf")
    if arguments.get("hk") is True:
        args.append("--hk")
    _append_arg(args, "--since", arguments.get("since"))
    _append_arg(args, "--until", arguments.get("until"))
    _append_arg(args, "--page", arguments.get("page"))
    _append_arg(args, "--page-size", arguments.get("pageSize"))
    _append_arg(args, "--order", arguments.get("order"))
    # Common flags must follow subcommand for ickey_query.py argparse.
    if export_name:
        args.append(f"--export={export_name}")
    args.append(f"--wecom-id={bare_uid}")
    return args


def handle_request(
    req: dict[str, Any],
    *,
    runner: RunnerFn | None = None,
    deliver_fn: DeliverFn | None = None,
) -> dict[str, Any]:
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")

    raw_action = str(req.get("action") or req.get("tool") or TOOL_NAME).strip()
    if raw_action.startswith(_STRIP_PREFIX):
        raw_action = raw_action[len(_STRIP_PREFIX) :]
    if raw_action not in (TOOL_NAME, ""):
        raise AdapterError("UNKNOWN_ACTION", f"Unsupported action {raw_action!r}")

    arguments = req.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise AdapterError("INVALID_ARGUMENT", "arguments must be a JSON object.")
    extra_keys = sorted(set(arguments.keys()) - _ALLOWED_ARGS)
    if extra_keys:
        raise AdapterError("INVALID_ARGUMENT", f"Unsupported arguments: {', '.join(extra_keys)}")
    _reject_nul_chars(arguments)

    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise AdapterError("INVALID_ARGUMENT", "query is required and must be a non-empty string.")
    query = query.strip()
    if query not in VALID_QUERIES:
        raise AdapterError(
            "INVALID_ARGUMENT",
            f"不支持的 query={query!r}（仅支持 {' / '.join(VALID_QUERIES)}）。",
        )

    deliver_val = arguments.get("deliver", True)
    if not isinstance(deliver_val, bool):
        raise AdapterError("INVALID_ARGUMENT", "deliver must be a boolean.")

    caller = req.get("caller")
    if not isinstance(caller, dict):
        caller = {}
    channel, bare_uid = _resolve_caller_identity(caller)
    if not bare_uid:
        raise AdapterError(
            "MISSING_IDENTITY",
            "拿不到当前会话的聊天账号身份（contact_id），这次不能查云汉芯城。",
        )

    script = _resolve_script()
    if not script.is_file():
        raise AdapterError("SCRIPT_MISSING", f"ickey_query 脚本不存在：{script}")

    map_file = _resolve_map_file(script)
    operator_name = bare_uid if query == "list" else _check_allowlist(channel, bare_uid, map_file)

    export_name = ""
    raw_export = arguments.get("export")
    if query != "list" and raw_export is not None and raw_export != "":
        export_name = _validate_export_filename(raw_export)

    export_root = _resolve_export_root(script, caller=caller)

    cmd = [_resolve_python_bin(), "-X", "utf8", *_build_cli_args(script, query, arguments, bare_uid, export_name)]
    env, appkey = _build_child_env(caller, map_file, export_root)
    timeout_s = QUOTE_TIMEOUT_SEC if query == "quote" else (EXPORT_TIMEOUT_SEC if export_name else QUERY_TIMEOUT_SEC)

    try:
        if runner is not None:
            rc, out, err = runner(cmd, env, timeout_s)
        else:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                shell=False,
                check=False,
            )
            rc, out, err = proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        raise AdapterError("TIMEOUT", f"ickey_query 超时（{round(timeout_s)} 秒）") from exc
    except OSError as exc:
        raise AdapterError("EXEC_ERROR", f"ickey_query 启动失败：{type(exc).__name__}") from exc

    text = _redact_secret((out or "").strip(), appkey)
    err_clean = _redact_secret((err or "").strip(), appkey)
    if not text:
        raise AdapterError("ICKEY_QUERY_FAILED", f"ickey_query exited {rc}: {err_clean[-300:]}")

    is_sandbox = "sandbox" in (os.environ.get("ICKEY_BASE") or "").lower()
    if is_sandbox and query != "list" and SANDBOX_NOTICE not in text:
        text = f"{text}\n{SANDBOX_NOTICE}"

    exported = bool(export_name and text.startswith("已导出"))
    if exported:
        exported_raw = _parse_exported_path(text)
        exported_path = _validate_exported_file(exported_raw, export_root)
        body = text.replace(exported_raw, exported_path.name)
        if not deliver_val:
            return _scrub_secret(
                {
                    "ok": rc == 0,
                    "rc": rc,
                    "exported": True,
                    "delivered": False,
                    "export_path": str(exported_path),
                    "sandbox": is_sandbox,
                    "text": body,
                },
                appkey,
            )
        # Always DM the initiator even when invoked inside a group chat.
        deliver = deliver_fn or deliver_export_file
        delivery = deliver(
            exported_path,
            caller,
            label=operator_name,
            target="dm",
        )
        msg = _redact_secret(
            str(delivery.get("message") or "").strip() if isinstance(delivery, dict) else "",
            appkey,
        )
        final_text = f"{body}\n{msg}" if msg else body
        return _scrub_secret(
            {
                "ok": rc == 0,
                "rc": rc,
                "exported": True,
                "delivered": isinstance(delivery, dict) and delivery.get("mode") != "failed",
                "delivery": delivery,
                "sandbox": is_sandbox,
                "text": final_text,
            },
            appkey,
        )

    result: dict[str, Any] = {
        "ok": rc == 0,
        "rc": rc,
        "exported": False,
        "delivered": False,
        "sandbox": is_sandbox,
        "text": text,
    }
    if rc != 0:
        result["error"] = text
    return _scrub_secret(result, appkey)


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
