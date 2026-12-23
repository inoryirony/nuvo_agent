#!/usr/bin/env python3
"""8891 exec adapter for read-only LAN shared-folder access (`lan_share`).

Ports the legacy `lan_share_tool.ts` extension into a stateless Pulsar `kind: "exec"`
adapter with zero third-party runtime dependencies:
  - Caller identity (`contact_id`, `is_group`) comes strictly from the gateway `caller`
    dict — never from model-supplied arguments.
  - Reuses `lan-shares.json` (`DWS_LAN_SHARE_CONFIG`) for fail-closed per-folder ACL
    enforcement before spawning `lan_share.py`.
  - Invokes `lan_share.py` (prefer `DWS_LAN_SHARE_SCRIPT`, default
    `<repo>/services/lan_share/lan_share.py`) with `--flag=value` args and `shell=False`.
  - Enforces path traversal, UNC, absolute path, NTFS ADS, Windows reserved name, and
    symlink/reparse checks, writes JSONL audit entries to `LAN_SHARE_AUDIT_LOG`, and
    supports optional DM export delivery via `adapters._export_deliver.deliver_export_file`.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._export_deliver import (  # noqa: E402
    build_safe_subprocess_env,
    deliver_export_file,
    is_bare_id_allowed_for_channel,
    normalize_chat_type,
    parse_caller_identity,
)
from adapters._tool_compat import is_reparse_or_symlink  # noqa: E402
from adapters._two_phase import AdapterError, append_audit_jsonl, run_exec_cli  # noqa: E402

_LAN_SHARE_ALLOWED_ENV_KEYS = (
    "HOME",
    "DWS_LAN_SHARE_CONFIG",
    "DWS_LAN_SHARE_SCRIPT",
    "DWS_LAN_SHARE_PYTHON",
    "LAN_SHARE_AUDIT_LOG",
    "DWS_EXPORT_SHARE_DIR",
    "DWS_ERP_EXPORT_DIR",
)
_DELIVER_HINT_TEXT = "（请调用 deliver_file 仅私发给当前对话人）"
_DELIVER_SUCCESS_MODES = frozenset({"pushed", "sent", "delivered", "share"})

SERVICE_NAME = "lan_share"
TOOL_NAME = "lan_share"
LOCK_NAME = "files"

DEFAULT_SCRIPT = Path(_REPO_ROOT) / "services" / "lan_share" / "lan_share.py"
DEFAULT_CONFIG = r"D:\work\lan-share\lan-shares.json"
TIMEOUT_SECONDS = 35.0

VALID_ACTIONS = frozenset(
    {
        "shares",
        "list",
        "search",
        "grep",
        "export",
        "read",
        "admin_list",
        "grant",
        "revoke",
    }
)
ADMIN_ACTIONS = frozenset({"admin_list", "grant", "revoke"})
SHARE_ACTIONS = frozenset({"list", "search", "grep", "read", "export"})
WIN_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_EXPORT_PATH_RE = re.compile(r"^EXPORT_PATH:\s*(.+)$", re.MULTILINE)
_DRIVE_LETTER_RE = re.compile(r"^[A-Za-z]:")

ScriptRunner = Callable[[list[str], dict[str, str], float], tuple[int, str, str]]


def _python_bin() -> str:
    explicit = (os.environ.get("DWS_LAN_SHARE_PYTHON") or "").strip()
    if explicit:
        return explicit
    return sys.executable or "python"


def _script_path() -> Path:
    explicit = (os.environ.get("DWS_LAN_SHARE_SCRIPT") or "").strip()
    return Path(explicit) if explicit else DEFAULT_SCRIPT


def _config_path() -> Path:
    explicit = (os.environ.get("DWS_LAN_SHARE_CONFIG") or "").strip()
    return Path(explicit) if explicit else Path(DEFAULT_CONFIG)


def _audit_log_path() -> Path | None:
    raw = (os.environ.get("LAN_SHARE_AUDIT_LOG") or "").strip()
    return Path(raw) if raw else None


def _normalize_entry_key(raw: Any) -> str:
    """Preserve explicit channel prefixes (never strip `user:` or cross-channel tags)."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if ":" in s:
        prefix, rest = s.split(":", 1)
        pref_low = prefix.strip().lower()
        rest_clean = rest.strip()
        if pref_low == "dingtalk":
            return f"dws:{rest_clean}" if rest_clean else ""
        if pref_low in ("dws", "wecom"):
            return f"{pref_low}:{rest_clean}" if rest_clean else ""
    return s


def _entry_matches_caller(entry: Any, channel: str, bare_id: str) -> bool:
    key = _normalize_entry_key(entry)
    if not key or not channel or not bare_id:
        return False
    if ":" in key:
        prefix, rest = key.split(":", 1)
        return prefix.strip().lower() == channel and rest.strip() == bare_id
    return key == bare_id and is_bare_id_allowed_for_channel(channel, bare_id)


def _normalize_id_entries(raw: Any) -> list[str]:
    out: list[str] = []
    if isinstance(raw, dict):
        for k in raw:
            key = _normalize_entry_key(k)
            if key:
                out.append(key)
    elif isinstance(raw, list):
        for item in raw:
            key = _normalize_entry_key(item)
            if key:
                out.append(key)
    return out


def _effective_allow_users(share_cfg: dict[str, Any]) -> list[str]:
    return [*_normalize_id_entries(share_cfg.get("dept_users")), *_normalize_id_entries(share_cfg.get("allow_users"))]


def _caller_in_entries(entries: list[str], channel: str, bare_id: str) -> bool:
    return any(_entry_matches_caller(entry, channel, bare_id) for entry in entries)


def _read_caller_ctx(caller: dict[str, Any]) -> tuple[str, str, bool, bool]:
    effective = dict(caller)
    if not effective.get("contact_id"):
        for alt in ("sender_id", "speaker_id", "user_id"):
            if effective.get(alt):
                effective["contact_id"] = effective[alt]
                break
    channel, bare_id = parse_caller_identity(effective)
    chat_type = normalize_chat_type(caller.get("chat_type"))
    is_group = bool(caller.get("is_group")) or chat_type == "group"
    is_dm = (chat_type == "dm") and not bool(caller.get("is_group"))
    return channel, bare_id, is_group, is_dm


def _load_config(cfg_path: Path) -> dict[str, Any]:
    if not cfg_path.is_file():
        raise FileNotFoundError(f"配置文件不存在: {cfg_path.name}")
    data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("lan-shares.json 顶层必须为 JSON 对象")
    return data


def _is_admin(cfg: dict[str, Any], channel: str, bare_id: str) -> bool:
    admins = _normalize_id_entries(cfg.get("admins") or [])
    return _caller_in_entries(admins, channel, bare_id)


def _authorized_shares(cfg: dict[str, Any], channel: str, bare_id: str) -> dict[str, dict[str, Any]]:
    shares = cfg.get("shares") if isinstance(cfg.get("shares"), dict) else {}
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(shares, dict) or not bare_id:
        return out
    for sid, sc in shares.items():
        if not isinstance(sc, dict):
            continue
        if sc.get("enabled", True) is False:
            continue
        if _caller_in_entries(_effective_allow_users(sc), channel, bare_id):
            out[str(sid)] = sc
    return out


def _check_relative_subpath(raw_path: str, share_root: str = "") -> str | None:
    """Return error message if `raw_path` attempts traversal, ADS, UNC, absolute, or symlink escape."""
    if not raw_path:
        return None
    if "\x00" in raw_path:
        return "路径包含非法 NUL 字符，已拒绝。"
    cleaned = raw_path.strip()
    if cleaned.startswith(("\\\\", "//")):
        return "禁止传入 UNC 路径，仅允许共享目录内相对路径。"
    if cleaned.startswith(("/", "\\")) or _DRIVE_LETTER_RE.match(cleaned):
        return "禁止传入绝对路径或盘符路径，仅允许共享目录内相对路径。"
    if ":" in cleaned:
        return "路径包含非法冒号（疑似 NTFS ADS），已拒绝。"
    parts = [p for p in re.split(r"[\\/]+", cleaned) if p]
    for part in parts:
        if part == "..":
            return "路径禁止包含 '..' 上级目录穿越。"
        stem = part.split(".", 1)[0].strip().upper()
        if stem in WIN_RESERVED_NAMES:
            return f"路径包含 Windows 保留设备名（{part}），已拒绝。"

    # When the share root is locally reachable, fail closed on symlink/reparse escapes.
    if share_root and not share_root.strip().startswith(("\\\\", "//")):
        try:
            root_path = Path(share_root).resolve(strict=True)
        except OSError:
            return None
        cur = root_path
        for part in parts:
            cur = cur / part
            if is_reparse_or_symlink(cur):
                return f"检测到符号链接或目录联接点（{part}），已拒绝。"
        try:
            resolved = cur.resolve(strict=False)
            if not resolved.is_relative_to(root_path):
                return "解析后的目标路径越出共享根目录，已拒绝。"
        except OSError:
            return "无法校验目标路径边界，已拒绝。"
    return None


def _check_export_dir(raw_export_dir: str) -> str | None:
    if not raw_export_dir:
        return None
    if "\x00" in raw_export_dir:
        return "EXPORT_DIR_DENIED: --export-dir 包含非法 NUL 字符。"
    parts = re.split(r"[\\/]+", raw_export_dir.strip())
    if ".." in parts:
        return "EXPORT_DIR_DENIED: --export-dir 不允许包含 '..'。"
    cand = Path(raw_export_dir.strip())
    if os.path.lexists(str(cand)) and is_reparse_or_symlink(cand):
        return "EXPORT_DIR_DENIED: --export-dir 禁止指向符号链接或目录联接点。"
    return None


def _check_acl(
    cfg: dict[str, Any],
    *,
    action: str,
    channel: str,
    bare_id: str,
    is_group: bool,
    is_dm: bool,
    share_arg: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fail-closed ACL check mirroring `services/lan_share/lan_share.py`."""
    if action in ADMIN_ACTIONS:
        if not is_dm:
            return None, "权限管理操作仅限管理员在私聊中使用，禁止在群聊或未知会话类型中执行。"
        if not _is_admin(cfg, channel, bare_id):
            return None, "无权执行管理员操作（当前账号不在 admins 白名单中）。"
        return None, None

    if action == "shares":
        return None, None

    if action == "export" and not is_dm:
        return None, "为防内部文件外泄，仅限私聊导出共享盘原件；请在私聊中使用。"

    auth = _authorized_shares(cfg, channel, bare_id)
    req = share_arg.strip()
    if not req:
        if len(auth) == 1:
            matched_id = next(iter(auth.keys()))
        elif not auth:
            return None, "您当前没有已开通的网上邻居共享目录权限，如需访问请联系管理员开通。"
        else:
            return None, "请指定要访问的共享目录标识（share 参数）。"
    else:
        matched_id = ""
        req_low = req.lower()
        if req in auth:
            matched_id = req
        else:
            for sid, sc in auth.items():
                if sid.lower() == req_low:
                    matched_id = sid
                    break
                name = str(sc.get("name") or "").strip().lower()
                aliases = [str(a).strip().lower() for a in (sc.get("aliases") or []) if str(a).strip()]
                if req_low == name or req_low in aliases:
                    matched_id = sid
                    break
        if not matched_id:
            return (
                None,
                f"无权访问共享目录 `{req}`（该目录未对您开放，或标识有误）。"
                "可先调用 `action=shares` 查看您已开通的目录，如需新增权限请联系管理员。",
            )

    share_cfg = auth[matched_id]
    if not is_dm and not bool(share_cfg.get("allow_in_group", False)):
        return (
            None,
            f"共享目录 `{matched_id}`（{share_cfg.get('name') or matched_id}）按权限策略仅限私聊查询，"
            "不支持在群聊或未知会话类型中直接展示文件内容，请私聊我查询。",
        )

    if action == "export":
        no_exp = _normalize_id_entries(share_cfg.get("no_export_users"))
        if _caller_in_entries(no_exp, channel, bare_id) and not _is_admin(cfg, channel, bare_id):
            return (
                None,
                "EXPORT_FORBIDDEN: 当前账号对该目录仅开通只读查询权限（可搜索/查阅内容），不允许下载或导出原件。",
            )
    return share_cfg, None


def _kill_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                check=False,
                timeout=5.0,
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _default_script_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
    popen_kwargs: dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "shell": False,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        out, err = proc.communicate(timeout=timeout_s)
        return proc.returncode or 0, out or "", err or ""
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc.pid)
        try:
            proc.communicate(timeout=2.0)
        except Exception:
            pass
        raise


def _write_audit(
    *,
    contact_id: str,
    is_group: bool,
    action: str,
    share: str,
    rel_path: str,
    ok: bool,
    error_code: str,
    duration_ms: int,
    export_path: str = "",
    deliver_mode: str = "",
) -> None:
    audit_path = _audit_log_path()
    if audit_path is None:
        return
    rec: dict[str, Any] = {
        "source": "lan_share_adapter",
        "caller": contact_id,
        "is_group": is_group,
        "action": action,
        "share": share,
        "path": rel_path,
        "ok": ok,
        "error_code": error_code,
        "duration_ms": duration_ms,
    }
    if export_path:
        rec["export_path"] = export_path
    if deliver_mode:
        rec["deliver_mode"] = deliver_mode
    append_audit_jsonl(audit_path, rec)


def handle_lan_share(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    script_runner: ScriptRunner | None = None,
    deliver_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    action = str(args.get("action") or "shares").strip()
    share = str(args.get("share") or "").strip()
    rel_path = str(args.get("path") or "").strip()
    export_dir = str(args.get("export_dir") or "").strip()
    should_deliver = args.get("deliver") is True

    channel = ""
    bare_id = ""
    audit_caller = ""
    is_group = False

    def _finish(
        result: dict[str, Any],
        *,
        error_code: str = "",
        export_path: str = "",
        deliver_mode: str = "",
    ) -> dict[str, Any]:
        _write_audit(
            contact_id=audit_caller,
            is_group=is_group,
            action=action,
            share=share,
            rel_path=rel_path,
            ok=bool(result.get("ok")),
            error_code=error_code,
            duration_ms=int((time.monotonic() - t0) * 1000),
            export_path=export_path,
            deliver_mode=deliver_mode,
        )
        return result

    for arg_key, arg_val in args.items():
        if isinstance(arg_val, str) and "\x00" in arg_val:
            return _finish(
                {
                    "ok": False,
                    "action": action,
                    "share": share,
                    "error_code": "INVALID_REQUEST",
                    "text": f"参数 {arg_key} 包含非法 NUL 字符，已拒绝。",
                },
                error_code="INVALID_REQUEST",
            )

    try:
        channel, bare_id, is_group, is_dm = _read_caller_ctx(caller)
    except ValueError as exc:
        return _finish(
            {
                "ok": False,
                "action": action,
                "share": share,
                "error_code": "CHANNEL_MISMATCH",
                "text": str(exc),
            },
            error_code="CHANNEL_MISMATCH",
        )
    if "\x00" in bare_id or "\x00" in channel:
        return _finish(
            {
                "ok": False,
                "action": action,
                "share": share,
                "error_code": "INVALID_REQUEST",
                "text": "调用者身份包含非法 NUL 字符，已拒绝。",
            },
            error_code="INVALID_REQUEST",
        )
    audit_caller = f"{channel}:{bare_id}" if (channel and bare_id) else bare_id
    caller_cli_arg = bare_id if channel == "dws" else f"{channel}:{bare_id}"

    if action not in VALID_ACTIONS:
        return _finish(
            {"ok": False, "action": action, "error_code": "INVALID_ACTION", "text": f"未知动作：{action}"},
            error_code="INVALID_ACTION",
        )

    if not bare_id:
        return _finish(
            {
                "ok": False,
                "action": action,
                "error_code": "CALLER_REQUIRED",
                "text": "无法识别当前会话联系人身份（缺少任务上下文），已拒绝访问网上邻居。",
            },
            error_code="CALLER_REQUIRED",
        )

    cfg_path = _config_path()
    try:
        cfg = _load_config(cfg_path)
    except Exception as exc:
        return _finish(
            {
                "ok": False,
                "action": action,
                "error_code": "CONFIG_LOAD_FAILED",
                "text": f"网上邻居权限配置读取失败（已 fail-closed 拒绝）：{exc}",
            },
            error_code="CONFIG_LOAD_FAILED",
        )

    share_cfg, acl_err = _check_acl(
        cfg,
        action=action,
        channel=channel,
        bare_id=bare_id,
        is_group=is_group,
        is_dm=is_dm,
        share_arg=share,
    )
    if acl_err:
        return _finish(
            {"ok": False, "action": action, "share": share, "error_code": "SHARE_ACCESS_DENIED", "text": acl_err},
            error_code="SHARE_ACCESS_DENIED",
        )

    share_root = str((share_cfg or {}).get("path") or "").strip() if share_cfg else ""
    path_err = _check_relative_subpath(rel_path, share_root=share_root)
    if path_err:
        return _finish(
            {"ok": False, "action": action, "share": share, "error_code": "PATH_NOT_ALLOWED", "text": path_err},
            error_code="PATH_NOT_ALLOWED",
        )

    exp_dir_err = _check_export_dir(export_dir)
    if exp_dir_err:
        return _finish(
            {"ok": False, "action": action, "share": share, "error_code": "EXPORT_DIR_DENIED", "text": exp_dir_err},
            error_code="EXPORT_DIR_DENIED",
        )

    script = _script_path()
    if not script.is_file():
        return _finish(
            {
                "ok": False,
                "action": action,
                "error_code": "SCRIPT_MISSING",
                "text": "网上邻居访问后端脚本未部署，请联系管理员检查。",
            },
            error_code="SCRIPT_MISSING",
        )

    cmd = [
        _python_bin(),
        "-X",
        "utf8",
        str(script),
        action,
        f"--config={cfg_path}",
        f"--caller={caller_cli_arg}",
    ]
    if is_group:
        cmd.append("--is-group")

    def _push(flag: str, value: Any) -> None:
        if value is not None and str(value).strip() != "":
            cmd.append(f"{flag}={value}")

    # `--flag=value` ensures search strings beginning with '-' (e.g. "-12V") never break argparse.
    _push("--share", args.get("share"))
    _push("--path", args.get("path"))
    _push("--query", args.get("query"))
    _push("--sheet", args.get("sheet"))
    _push("--row-start", args.get("row_start"))
    _push("--row-limit", args.get("row_limit"))
    _push("--page", args.get("page"))
    _push("--max-pages", args.get("max_pages"))
    _push("--depth", args.get("depth"))
    _push("--limit", args.get("limit"))
    _push("--ext", args.get("ext"))
    _push("--user-id", args.get("user_id"))
    _push("--user-name", args.get("user_name"))
    _push("--export-dir", args.get("export_dir"))

    env = build_safe_subprocess_env(_LAN_SHARE_ALLOWED_ENV_KEYS, extra={"PYTHONIOENCODING": "utf-8"})

    runner = script_runner or _default_script_runner
    try:
        rc, stdout_raw, stderr_raw = runner(cmd, env, TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return _finish(
            {
                "ok": False,
                "action": action,
                "share": share,
                "error_code": "TIMEOUT",
                "text": "网上邻居访问超时（35秒），目标主机可能响应缓慢或文件过大，请缩小查询目录后重试。",
            },
            error_code="TIMEOUT",
        )
    except OSError:
        return _finish(
            {
                "ok": False,
                "action": action,
                "share": share,
                "error_code": "SPAWN_ERROR",
                "text": "网上邻居查询后端启动失败，请联系管理员检查运行环境。",
            },
            error_code="SPAWN_ERROR",
        )

    out = (stdout_raw or "").strip()
    if not out:
        stderr_hint = (stderr_raw or "").strip()[:300]
        text = f"网上邻居查询返回异常（exit={rc}），请检查参数或稍后重试。"
        if stderr_hint:
            text += f"\n{stderr_hint}"
        return _finish(
            {"ok": False, "action": action, "share": share, "error_code": "BACKEND_ERROR", "text": text},
            error_code="BACKEND_ERROR",
        )

    result: dict[str, Any] = {
        "ok": rc == 0,
        "action": action,
        "share": share,
        "text": out,
    }
    export_path = ""
    deliver_mode = ""
    if rc == 0 and action == "export":
        match = _EXPORT_PATH_RE.search(out)
        if match:
            export_path = match.group(1).strip()
            result["export_path"] = export_path
            if should_deliver and is_dm and export_path:
                deliverer = deliver_fn or deliver_export_file
                delivery = deliverer(
                    export_path,
                    caller,
                    label=Path(export_path).name,
                    target="dm",
                )
                result["delivery"] = delivery
                deliver_mode = str(delivery.get("mode") or "")
                base_out = out
                if deliver_mode in _DELIVER_SUCCESS_MODES:
                    base_out = base_out.replace(_DELIVER_HINT_TEXT, "").strip()
                msg = str(delivery.get("message") or "").strip()
                result["text"] = f"{base_out}\n{msg}" if (base_out and msg) else (base_out or msg)

    return _finish(
        result,
        error_code="" if rc == 0 else "BACKEND_EXIT_NONZERO",
        export_path=export_path,
        deliver_mode=deliver_mode,
    )


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "action": TOOL_NAME,
                "lock": LOCK_NAME,
                "description": (
                    "按人、按文件夹权限隔离地只读访问公司局域网（网上邻居）共享文件夹。"
                    "支持 shares（查已开通目录）、list（列目录）、search（按文件名搜）、"
                    "grep（内容搜关键词）、read（读 Excel/PDF/Word/文本）、export（私聊导出原件，可选 deliver=true 交付）、"
                    "以及管理员私聊 admin_list/grant/revoke。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": sorted(VALID_ACTIONS),
                            "description": "操作类型。",
                        },
                        "share": {"type": "string", "description": "共享目录功能标识或别名。"},
                        "path": {"type": "string", "description": "共享目录内的相对子目录或相对文件路径。"},
                        "query": {"type": "string", "description": "search/grep 关键词。"},
                        "sheet": {"type": "string", "description": "read Excel 时可选工作表名称。"},
                        "row_start": {"type": "integer", "minimum": 1, "description": "read 表格起始行号。"},
                        "row_limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "read 表格最大行数。"},
                        "page": {"type": "integer", "minimum": 1, "description": "read PDF 起始页码。"},
                        "max_pages": {"type": "integer", "minimum": 1, "maximum": 10, "description": "read PDF 最大页数。"},
                        "depth": {"type": "integer", "minimum": 1, "description": "search/grep 最大递归深度。"},
                        "limit": {"type": "integer", "minimum": 1, "description": "list/search/grep 返回最大条数。"},
                        "ext": {"type": "string", "description": "search/grep 后缀过滤（逗号分隔）。"},
                        "user_id": {"type": "string", "description": "管理员 grant/revoke 目标员工 userId。"},
                        "user_name": {"type": "string", "description": "管理员 grant 可选姓名备注。"},
                        "export_dir": {"type": "string", "description": "可选受控导出目录（需在白名单内）。"},
                        "deliver": {"type": "boolean", "description": "仅 action='export' 且私聊有效：是否立即调用导出交付。"},
                    },
                },
            }
        ]
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    tool = str(req.get("tool") or req.get("action") or "").strip()
    prefix = f"mcp__{SERVICE_NAME}__"
    if tool.startswith(prefix):
        tool = tool[len(prefix) :]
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
    return handle_lan_share(args, caller)


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
