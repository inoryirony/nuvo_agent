#!/usr/bin/env python3
"""Stateless Pulsar `kind: exec` adapter wrapping legacy `erp_perm_tool.ts`.

Exposes `erp_perm` (lock=`erp`) under `adapters/erp/erp_service.py`, delegating
apply/decide/list/whois/bind/unbind to `DWS_PERM_FLOW_SCRIPT` (`perm_flow.py`)
with identity strictly derived from gateway `caller` and zero shell interpolation.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._common import decode_ps_bytes  # noqa: E402
from adapters._export_deliver import (  # noqa: E402
    build_safe_subprocess_env,
    is_bare_id_allowed_for_channel,
    normalize_chat_type,
    parse_caller_identity,
)
from adapters._two_phase import AdapterError, require_dm_only, run_exec_cli  # noqa: E402

DEFAULT_CONFIG = r"D:\work\sksoft-erp\prompt\erp-agent-config.json"
PERM_TIMEOUT_S = 150.0
ALLOWED_ACTIONS = ("apply", "decide", "list", "whois", "bind", "unbind")
ALLOWED_DECISIONS = ("approve", "reject")

_ALLOWED_ARGS = frozenset(
    {
        "action",
        "menus",
        "applicant",
        "reason",
        "request_id",
        "decision",
        "note",
        "name",
        "target",
        "bh",
        "force",
    }
)
_SAFE_BH_RE = re.compile(r"^[A-Za-z0-9_.-]{1,30}$")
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
        parsed = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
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
    val = _read_features().get(name)
    return True if val is None else val


_PERM_ENV_KEYS: tuple[str, ...] = (
    "NUVO_PERMISSIONS_FILE",
    "DWS_ERP_WECOM_MAP",
    "DWS_AGENT_CONFIG",
    "DWS_SERVICE_CONFIG",
    "PERM_FLOW_STORE",
    "ERP_QUERY_LOG",
    "DWS_CLIENT_ID",
    "DWS_CLIENT_SECRET",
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


def _wecom_map_path(script_path: Path) -> Path:
    explicit = (os.environ.get("DWS_ERP_WECOM_MAP") or "").strip()
    if explicit:
        return Path(explicit)
    return script_path.resolve().parent.parent / "erp-wecom-map.json"


def _resolve_effective_wecom_id(caller: dict[str, Any], script_path: Path) -> tuple[str, str]:
    """Return `(bare_contact_id, bound_bh)` strictly from gateway `caller` and optional map."""
    channel, raw_cid, bare_cid = _caller_identity(caller)
    if bare_cid and not is_bare_id_allowed_for_channel(channel, bare_cid):
        return "", ""
    candidates = _map_candidates(channel, raw_cid, bare_cid)
    map_path = _wecom_map_path(script_path)
    if map_path.is_file() and candidates:
        try:
            data = json.loads(map_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = {}
        by_wecom = data.get("by_wecom_id") if isinstance(data, dict) else None
        if isinstance(by_wecom, dict):
            for key in candidates:
                if key in by_wecom:
                    ent = by_wecom[key]
                    bh = str(ent.get("bh") or "").strip() if isinstance(ent, dict) else ""
                    if bh and bh.lower() != "ask" and _SAFE_BH_RE.match(bh) and ".." not in bh:
                        return bare_cid, bh
                    return bare_cid, ""
    return bare_cid, ""


def _validate_opt_str(name: str, raw: Any) -> str | None:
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


def _validate_bool(name: str, raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise AdapterError("INVALID_ARG", f"{name} 必须为布尔值。")
    return raw


def _resolve_python_bin() -> str:
    explicit = (os.environ.get("DWS_TASK_PYTHON") or "").strip()
    if explicit:
        return explicit
    return sys.executable or "python"


def _write_temp_task_context(caller: dict[str, Any], effective_id: str) -> tuple[str, str]:
    channel, _, _ = _caller_identity(caller)
    payload = json.dumps(
        {
            "channel": channel,
            "chat_type": normalize_chat_type(caller.get("chat_type")),
            "conversation_id": str(caller.get("conversation_id") or "").strip(),
            "contact_id": effective_id,
            "principal": str(caller.get("principal") or "").strip(),
        },
        ensure_ascii=False,
    )
    fd, tmp_path = tempfile.mkstemp(prefix="nuvo_perm_ctx_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return tmp_path, payload


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "erp_perm",
                "action": "erp_perm",
                "lock": "erp",
                "description": (
                    "ERP 账号绑定、菜单权限的申请、审批、查询（申请人 = 当前联系人，审批/绑定 = 管理员账号）。"
                    "action=list：看当前联系人的 ERP 账号已开通/可申请哪些查询功能，管理员还能看到待审批列表。"
                    "action=apply：替当前联系人提交申请（menus 给 ERP 功能名或菜单编码，可多个；reason 写用途）。"
                    "action=decide：仅管理员账号可用，按申请号 approve/reject；系统管理类菜单不能经此申请。"
                    "action=whois：钉钉通讯录按姓名找 userId。"
                    "action=bind：仅管理员，把钉钉 userId（target）绑定到 ERP 操作员编号（bh）。"
                    "action=unbind：仅管理员，解除某 userId 的绑定。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(ALLOWED_ACTIONS),
                            "description": "apply=提交申请；decide=审批（仅管理员）；list=查看已开通/可申请/待审批；whois=按姓名找钉钉 userId；bind/unbind=绑定/解绑 ERP 账号（仅管理员）",
                        },
                        "menus": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "apply 时要申请的 ERP 功能名或 6 位菜单编码",
                        },
                        "applicant": {"type": "string", "description": "apply 时申请人的姓名"},
                        "reason": {"type": "string", "description": "apply 时的申请理由/用途"},
                        "request_id": {"type": "string", "description": "decide 时的申请号，如 QX-20261125-01"},
                        "decision": {
                            "type": "string",
                            "enum": list(ALLOWED_DECISIONS),
                            "description": "decide 时的决定",
                        },
                        "note": {"type": "string", "description": "decide 拒绝原因 / bind 备注"},
                        "name": {"type": "string", "description": "whois 时要查的姓名（精确匹配）"},
                        "target": {"type": "string", "description": "bind/unbind 时的钉钉 userId"},
                        "bh": {"type": "string", "description": "bind 时的 ERP 操作员编号"},
                        "force": {"type": "boolean", "description": "bind 时该账号已绑定到别的操作员，是否改绑"},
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

    raw_action = args.get("action")
    if not isinstance(raw_action, str) or raw_action.strip() not in ALLOWED_ACTIONS:
        raise AdapterError("INVALID_ARG", f"不支持的 action：{raw_action!r}")
    perm_action = raw_action.strip()

    gated = "perm_apply" if perm_action == "apply" else "perm_decide" if perm_action == "decide" else ""
    if gated and not _feature_enabled(gated):
        label = "申请" if perm_action == "apply" else "审批"
        raise AdapterError(
            "FEATURE_DISABLED",
            f"权限{label}功能暂时关闭（管理员配置 features.{gated}=false），请转告对方稍后再试。",
        )

    script_raw = (os.environ.get("DWS_PERM_FLOW_SCRIPT") or "").strip()
    if not script_raw:
        raise AdapterError("SCRIPT_MISSING", "未配置 DWS_PERM_FLOW_SCRIPT。")
    script_path = Path(script_raw)
    if not script_path.is_file():
        raise AdapterError("SCRIPT_MISSING", f"未找到 ERP 权限脚本：{script_path.name}")

    effective_id, bound_bh = _resolve_effective_wecom_id(caller, script_path)
    if perm_action != "list":
        if not effective_id:
            raise AdapterError("UNBOUND_ERP_ACCOUNT", "缺少发起人身份（caller.contact_id），已拒绝执行。")
        require_dm_only(
            caller,
            message="ERP 权限申请、审批、绑定与通讯录查询仅限私聊执行，群聊或合成会话禁止操作。",
        )

    cli_args: list[str] = [str(script_path), perm_action]
    if perm_action == "apply":
        menus = args.get("menus")
        if not isinstance(menus, list) or not menus:
            raise AdapterError("INVALID_ARG", "申请需要至少给一个 ERP 功能名或菜单编码（menus）。")
        for menu in menus:
            menu_val = _validate_opt_str("menus", menu)
            if not menu_val:
                raise AdapterError("INVALID_ARG", "menus 不能包含空项。")
            cli_args.extend(["--menu", menu_val])
        applicant = _validate_opt_str("applicant", args.get("applicant"))
        reason = _validate_opt_str("reason", args.get("reason"))
        if applicant is not None:
            cli_args.extend(["--applicant", applicant])
        if reason is not None:
            cli_args.extend(["--reason", reason])
    elif perm_action == "decide":
        request_id = _validate_opt_str("request_id", args.get("request_id"))
        decision = _validate_opt_str("decision", args.get("decision"))
        if not request_id or decision not in ALLOWED_DECISIONS:
            raise AdapterError("INVALID_ARG", "审批需要申请号（request_id）和决定（decision：approve 或 reject）。")
        cli_args.extend(["--id", request_id, "--decision", decision])
        note = _validate_opt_str("note", args.get("note"))
        if note is not None:
            cli_args.extend(["--note", note])
    elif perm_action == "bind":
        target = _validate_opt_str("target", args.get("target"))
        bh = _validate_opt_str("bh", args.get("bh"))
        if not target:
            raise AdapterError("INVALID_ARG", "bind 需要钉钉 userId（target，先用 whois 查）。")
        if not bh:
            raise AdapterError("INVALID_ARG", "bind 需要 ERP 操作员编号（bh）。")
        cli_args.extend(["--target", target, "--bh", bh])
        note = _validate_opt_str("note", args.get("note"))
        if note is not None:
            cli_args.extend(["--note", note])
        if _validate_bool("force", args.get("force"), default=False):
            cli_args.append("--force")
    elif perm_action == "unbind":
        target = _validate_opt_str("target", args.get("target"))
        if not target:
            raise AdapterError("INVALID_ARG", "unbind 需要钉钉 userId（target，先用 whois 查）。")
        cli_args.extend(["--target", target])
    elif perm_action == "whois":
        name = _validate_opt_str("name", args.get("name"))
        if not name:
            raise AdapterError("INVALID_ARG", "whois 需要姓名（name）。")
        cli_args.extend(["--name", name])

    cli_args.extend(["--wecom-id", effective_id])
    cmd = [_resolve_python_bin(), *cli_args]
    exec_fn = runner or _default_runner

    ctx_file: str | None = None
    try:
        extra: dict[str, str] = {}
        if effective_id:
            ctx_file, ctx_json = _write_temp_task_context(caller, effective_id)
            extra["DWS_TASK_CONTEXT_FILE"] = ctx_file
            extra["DWS_TASK_CONTEXT"] = ctx_json
        child_env = build_safe_subprocess_env(allowed_keys=_PERM_ENV_KEYS, extra=extra)
        try:
            rc, out, err = exec_fn(cmd, child_env, PERM_TIMEOUT_S)
        except subprocess.TimeoutExpired as exc:
            raise AdapterError("EXEC_TIMEOUT", f"erp_perm {perm_action} timed out") from exc
        except OSError as exc:
            raise AdapterError("ERP_PERM_ERROR", f"启动 erp_perm 失败：{type(exc).__name__}") from exc
    finally:
        if ctx_file:
            try:
                os.unlink(ctx_file)
            except OSError:
                pass

    text = out.strip()
    if not text:
        raise AdapterError("ERP_PERM_ERROR", f"erp_perm {perm_action} exited {rc}: {err.strip()[-300:]}")

    return {
        "ok": rc == 0,
        "tool": "erp_perm",
        "action": perm_action,
        "exit_code": rc,
        "accepted": rc == 0,
        "operator": bound_bh or None,
        "text": text,
    }


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
