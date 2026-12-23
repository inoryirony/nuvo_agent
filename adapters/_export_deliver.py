#!/usr/bin/env python3
"""Shared safe wrapper for `services/sksoft_erp/erpquery/export_deliver.mjs`.

Builds a minimal `DWS_TASK_CONTEXT` JSON exclusively from the gateway-verified
`caller` dict (never from model-supplied arguments) and invokes Node with
`shell=False`. Does not leak secrets in logs or error messages.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DELIVER_SCRIPT = _REPO_ROOT / "services" / "sksoft_erp" / "erpquery" / "export_deliver.mjs"

_BASE_SAFE_ENV_KEYS: frozenset[str] = frozenset(
    k.upper()
    for k in (
        "PATH",
        "SYSTEMROOT",
        "COMSPEC",
        "TEMP",
        "TMP",
        "PATHEXT",
        "WINDIR",
        "NODE_PATH",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "LANG",
        "LC_ALL",
        "HOMEDRIVE",
        "HOMEPATH",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TZ",
    )
)

_ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "HOME",
    "COMPUTERNAME",
    "HOSTNAME",
    "NODE_OPTIONS",
    "DWS_CLIENT_ID",
    "DWS_CLIENT_SECRET",
    "DWS_WECOM_CLI_BIN",
    "DWS_EXPORT_SHARE_DIR",
    "DWS_EXPORT_SHARE_NAME",
    "DWS_EXPORT_SHARE_HOST",
    "DWS_EXPORT_SHARE_UNC",
    "DWS_EXPORT_FILE_LIMIT",
    "DWS_EXPORT_IMAGE_LIMIT",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)

_DM_CHAT_TYPES = frozenset({"dm", "direct", "private", "p2p", "single", "1"})
_GROUP_CHAT_TYPES = frozenset({"group", "2"})


def normalize_chat_type(raw: Any) -> str:
    """Normalize raw `chat_type` strictly into `'dm'`, `'group'`, or `'unknown'`."""
    if raw is None or isinstance(raw, bool):
        return "unknown"
    val = str(raw).strip().lower()
    if val in _DM_CHAT_TYPES:
        return "dm"
    if val in _GROUP_CHAT_TYPES:
        return "group"
    return "unknown"


def is_bare_id_allowed_for_channel(channel: str, bare_id: str) -> bool:
    """Return whether a bare contact id is allowed to match unprefixed map entries for `channel`."""
    bid = str(bare_id or "").strip()
    if not bid:
        return False
    ch = str(channel or "").strip().lower()
    if ch == "dingtalk":
        ch = "dws"
    if ch == "dws":
        return not bid.startswith("wob_")
    if ch == "wecom":
        return bid.startswith("wob_")
    return False


def build_safe_subprocess_env(
    allowed_keys: Iterable[str] = (),
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct a minimal subprocess env with only base system vars, `allowed_keys`, and `extra`."""
    allow_upper = set(_BASE_SAFE_ENV_KEYS)
    for key in allowed_keys:
        if isinstance(key, str) and key.strip():
            allow_upper.add(key.strip().upper())
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k.upper() in allow_upper and v is not None:
            env[k] = str(v)
    if extra:
        for k, v in extra.items():
            if v is None:
                continue
            env[str(k)] = str(v)
    return env


def parse_caller_identity(caller: Mapping[str, Any]) -> tuple[str, str]:
    """Return `(channel, bare_contact_id)` derived strictly from gateway `caller`."""
    raw = str(caller.get("contact_id") or "").strip()
    ch = str(caller.get("channel") or "").strip().lower()
    norm_ch = "dws" if ch == "dingtalk" else ch
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        pref_low = prefix.strip().lower()
        if pref_low in ("dws", "wecom", "dingtalk"):
            norm_prefix = "dws" if pref_low == "dingtalk" else pref_low
            if norm_ch and norm_ch != norm_prefix:
                raise ValueError(f"CHANNEL_MISMATCH: caller channel={ch!r} conflicts with contact_id prefix={pref_low!r}")
            norm_ch = norm_prefix
            raw = rest.strip()
    if not norm_ch:
        norm_ch = "dws"
    return norm_ch, raw


def build_task_context(caller: Mapping[str, Any]) -> dict[str, str]:
    """Construct the minimal task context consumed by `export_deliver.mjs`."""
    channel, bare_uid = parse_caller_identity(caller)
    return {
        "channel": channel,
        "chat_type": normalize_chat_type(caller.get("chat_type")),
        "conversation_id": str(caller.get("conversation_id") or "").strip(),
        "contact_id": bare_uid,
        "principal": str(caller.get("principal") or "").strip(),
    }


def resolve_deliver_script() -> Path:
    explicit = (os.environ.get("DWS_EXPORT_DELIVER_SCRIPT") or "").strip()
    if explicit:
        return Path(explicit)
    return DEFAULT_DELIVER_SCRIPT


def resolve_node_bin() -> str:
    explicit = (os.environ.get("DWS_TASK_NODE") or "").strip()
    if explicit:
        return explicit
    return shutil.which("node") or "node"


def _build_deliver_env(task_ctx: dict[str, str]) -> dict[str, str]:
    return build_safe_subprocess_env(
        allowed_keys=_ALLOWED_ENV_KEYS,
        extra={"DWS_TASK_CONTEXT": json.dumps(task_ctx, ensure_ascii=False)},
    )


def deliver_export_file(
    file_path: str | Path,
    caller: dict[str, Any],
    *,
    label: str = "",
    target: str = "dm",
    dry_run: bool = False,
    timeout_s: float = 120.0,
    runner: Any = None,
) -> dict[str, Any]:
    """Invoke `export_deliver.mjs` safely and return its parsed result JSON dict."""
    fpath = Path(file_path)
    if not fpath.is_file():
        return {
            "mode": "failed",
            "message": "导出文件不存在，未推送。",
            "path": str(fpath),
            "size": 0,
            "detail": "missing file",
        }
    task_ctx = build_task_context(caller)
    bare_uid = task_ctx["contact_id"]
    script = resolve_deliver_script()
    if not script.is_file():
        return {
            "mode": "failed",
            "message": f"未找到导出交付脚本：{script.name}",
            "path": str(fpath),
            "size": fpath.stat().st_size,
            "detail": "missing deliver script",
        }

    norm_target = "group" if str(target or "").strip().lower() == "group" else "dm"
    cmd = [resolve_node_bin(), str(script), "--file", str(fpath)]
    if bare_uid:
        cmd.extend(["--user", bare_uid])
    if label:
        cmd.extend(["--label", str(label)])
    cmd.extend(["--target", norm_target])
    if dry_run:
        cmd.append("--dry-run")

    env = _build_deliver_env(task_ctx)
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
    except subprocess.TimeoutExpired:
        return {
            "mode": "failed",
            "message": "导出文件推送超时，文件已保留在服务器导出目录。",
            "path": str(fpath),
            "size": fpath.stat().st_size,
            "detail": "timeout",
        }
    except OSError as exc:
        return {
            "mode": "failed",
            "message": "导出文件推送启动失败，文件已保留在服务器导出目录。",
            "path": str(fpath),
            "size": fpath.stat().st_size,
            "detail": f"exec_error:{type(exc).__name__}",
        }

    raw_line = ""
    for line in reversed((out or "").splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            raw_line = s
            break
    if raw_line:
        try:
            parsed = json.loads(raw_line)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    detail = (err or out or f"exit {rc}").strip()[:240]
    return {
        "mode": "failed" if rc != 0 else "skipped",
        "message": "导出交付未返回标准回执，文件已保留在服务器导出目录。",
        "path": str(fpath),
        "size": fpath.stat().st_size,
        "detail": detail,
    }
