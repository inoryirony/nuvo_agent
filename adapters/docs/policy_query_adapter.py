#!/usr/bin/env python3
"""8891 exec adapter for read-only company policy queries (`policy_query`).

Ports the legacy `policy_query_tool.ts` extension into a stateless Pulsar `kind: "exec"`
adapter with zero third-party runtime dependencies. Calls `policy_query.py`
(prefer `DWS_POLICY_SCRIPT`, default `<repo>/services/policy/policy_query.py`) with
`shell=False` and UTF-8 stdio.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._export_deliver import build_safe_subprocess_env  # noqa: E402
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

_POLICY_ALLOWED_ENV_KEYS = (
    "HOME",
    "DWS_POLICY_SCRIPT",
    "DWS_POLICY_DATA",
    "DWS_POLICY_DB",
    "DWS_POLICY_DIR",
    "DWS_TASK_PYTHON",
)

SERVICE_NAME = "policy_query"
TOOL_NAME = "policy_query"
LOCK_NAME = "knowledge"

DEFAULT_POLICY_SCRIPT = Path(_REPO_ROOT) / "services" / "policy" / "policy_query.py"
VALID_ACTIONS = frozenset({"list", "search", "clause", "doc"})
TIMEOUT_SECONDS = 20.0

ScriptRunner = Callable[[list[str], dict[str, str], float], tuple[int, str, str]]


def _policy_script() -> Path:
    explicit = (os.environ.get("DWS_POLICY_SCRIPT") or "").strip()
    return Path(explicit) if explicit else DEFAULT_POLICY_SCRIPT


def _python_bin() -> str:
    explicit = (os.environ.get("DWS_TASK_PYTHON") or "").strip()
    if explicit:
        return explicit
    return sys.executable or "python"


def _default_script_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "env": env,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout_s,
        "shell": False,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(cmd, **kwargs)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def handle_policy_query(
    args: dict[str, Any],
    _caller: dict[str, Any],
    *,
    script_runner: ScriptRunner | None = None,
) -> dict[str, Any]:
    script = _policy_script()
    if not script.is_file():
        return {
            "ok": False,
            "action": str(args.get("action") or "search").strip() or "search",
            "error_code": "SCRIPT_MISSING",
            "text": f"制度库未配置（DWS_POLICY_SCRIPT={script if str(script) else 'unset'}），先别回答制度问题。",
        }

    raw_action = str(args.get("action") if args.get("action") is not None else "search")
    if "\x00" in raw_action:
        return {
            "ok": False,
            "action": "",
            "error_code": "INVALID_ACTION",
            "text": "action 包含非法 NUL 字符，已拒绝。",
        }
    action = raw_action.strip()
    if action not in VALID_ACTIONS:
        return {
            "ok": False,
            "action": action,
            "error_code": "INVALID_ACTION",
            "text": f"未知动作：{action}。可用：list / search / clause / doc",
        }

    cmd = [_python_bin(), str(script), action]
    q = args.get("q")
    if q is not None:
        q_raw = str(q)
        if "\x00" in q_raw:
            return {
                "ok": False,
                "action": action,
                "error_code": "INVALID_QUERY",
                "text": "查询关键词包含非法 NUL 字符，已拒绝。",
            }
        q_clean = q_raw.strip()
        if q_clean.startswith("-"):
            return {
                "ok": False,
                "action": action,
                "error_code": "INVALID_QUERY",
                "text": "查询关键词不允许以 '-' 开头，已拒绝。",
            }
        if q_clean != "":
            cmd.append(q_clean)
    raw_limit = args.get("limit")
    if raw_limit is not None and raw_limit != "":
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise AdapterError("INVALID_REQUEST", f"limit 必须是整数：{raw_limit!r}")
        clamped = min(20, max(1, raw_limit))
        cmd.extend(["--limit", str(clamped)])

    env = build_safe_subprocess_env(_POLICY_ALLOWED_ENV_KEYS, extra={"PYTHONIOENCODING": "utf-8"})

    runner = script_runner or _default_script_runner
    try:
        rc, stdout_raw, stderr_raw = runner(cmd, env, TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "action": action,
            "error_code": "TIMEOUT",
            "text": "制度库查询超时（20秒），请稍后重试。",
        }
    except OSError as exc:
        return {
            "ok": False,
            "action": action,
            "error_code": "SPAWN_ERROR",
            "text": f"制度库查询失败：{exc}",
        }

    text = (stdout_raw or "").strip()
    if not text:
        err_tail = (stderr_raw or "").strip()[-300:]
        return {
            "ok": False,
            "action": action,
            "error_code": "BACKEND_ERROR",
            "text": f"制度库查询失败：{err_tail}",
        }
    return {
        "ok": rc == 0,
        "action": action,
        "text": text,
    }


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "action": TOOL_NAME,
                "lock": LOCK_NAME,
                "description": (
                    "查公司规章制度（只读）：NK-QG-04 人事、NK-QG-07 消防、NK-QG-08 行政三份，共 304 条。"
                    "action=search 用关键词（空格分隔）；action=clause 用条款编号看全文；"
                    "action=doc 看某份制度章节目录；action=list 看覆盖范围。"
                    "回答必须带「制度名 + 页码 + 条款号」，未收录内容如实说明。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": sorted(VALID_ACTIONS),
                            "description": "list | search | clause | doc",
                        },
                        "q": {
                            "type": "string",
                            "description": "search 的关键词、clause 的条款编号、doc 的制度名关键词。",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 20,
                            "description": "search 返回条数，默认 8，最大 20。",
                        },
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
    return handle_policy_query(args, caller)


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
