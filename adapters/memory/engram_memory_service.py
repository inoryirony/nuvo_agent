#!/usr/bin/env python3
"""Pure-stdlib Pulsar `kind: exec` adapter for `engram_memory`.

Migrated from `extensions/engram_memory_tool.ts`:
- Injects caller identity strictly from gateway-trusted `caller` via
  `ENGRAM_ERP_WECOM_ID` (preferring `caller["contact_id"]`, then `caller["conversation_id"]`,
  preserving original `rawContactId` semantics; ignores any model-supplied `wecom_id`).
- Blocks writes of transient permission/403/unopened-directory assertions to long-term
  memory (unless `type == "policy"`).
- Respects `features.memory` in `DWS_AGENT_CONFIG` (missing/corrupt config defaults open).
- Invokes `node <engram-erp-mcp.mjs> --call <action> <json>` with `shell=False`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from adapters._export_deliver import build_safe_subprocess_env  # noqa: E402
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

SERVICE_NAME = "engram_memory"
LOCK_NAME = "engram_memory"
MEMORY_TIMEOUT_SEC = 30.0
VALID_ACTIONS = ("search", "follow", "remember")
DEFAULT_MCP_SCRIPT = _REPO_ROOT / "services" / "sksoft_erp" / "engram-erp-mcp.mjs"
DEFAULT_AGENT_CONFIG = Path(r"D:\work\sksoft-erp\prompt\erp-agent-config.json")
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__engram_memory__",)

_ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "HOME",
    "COMPUTERNAME",
    "HOSTNAME",
    "NODE_OPTIONS",
    "DWS_AGENT_CONFIG",
    "NUVO_PERMISSIONS_FILE",
    "DWS_PERMISSIONS_FILE",
    "DWS_ERP_WECOM_MAP",
    "DWS_ERP_QUERY_SCRIPT",
    "DWS_ENGRAM_ERP_MCP",
    "ENGRAM_CORE_URL",
    "ENGRAM_URL",
    "ENGRAM_API_URL",
    "ENGRAM_TOKEN",
    "ENG_PERM_ADMIN_TOKEN",
    "ENGRAM_ERP_HOME",
    "ENGRAM_ERP_STATE_DIR",
    "ENGRAM_ERP_CACHE_FILE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)

TRANSIENT_PERM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:账号|操作员|用户|本人|对方|部门|yaohu|wxl|yh|制造部|质量部|技术部|仓库)[^\n。；，（）()]{0,18}(?:未开通|无权限|没有权限|未授权|未关联[^\n。；，]{0,8}权限|无[^\n。；，]{0,14}(?:查询|读取|写入|访问)权限)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:只开通了|仅开通了|只能读[^\n。；，]{0,12}(?:目录|共享|syq_)|不在[^\n。；，]{0,10}授权[^\n。；，]{0,6}里|目录未授权|目录未开通|共享目录[^\n。；，]{0,10}(?:未开通|被拒|无权限))"
    ),
    re.compile(r"(?:接口|目录|共享|菜单\s*\d{6}|工具|权限项)[^\n。；，]{0,10}(?:未开通|无权限|没有权限|未授权)"),
    re.compile(
        r"(?:HTTP\s*403|403\s*(?:Forbidden|无权限)|Drive\.File\.Read|Drive\.DownloadInfo\.Read|Drive\.File\.Write)",
        re.IGNORECASE,
    ),
)


def _redact_memory_secrets(text: str) -> str:
    out = str(text or "")
    for key in ("ENG_PERM_ADMIN_TOKEN", "ENGRAM_TOKEN"):
        secret = str(os.environ.get(key) or "").strip()
        if secret:
            out = out.replace(secret, "<redacted>")
    return out


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def resolve_wecom_id(caller: Mapping[str, Any]) -> str:
    """Resolve raw contact identifier strictly from gateway `caller`."""
    contact_id = str(caller.get("contact_id") or "").strip()
    if contact_id:
        return contact_id
    return str(caller.get("conversation_id") or "").strip()


def resolve_mcp_script() -> Path:
    for env_key in ("ENGRAM_ERP_MCP_SCRIPT", "DWS_ENGRAM_ERP_MCP"):
        val = str(os.environ.get(env_key) or "").strip()
        if val:
            return Path(val)
    return DEFAULT_MCP_SCRIPT


def resolve_node_bin() -> str:
    explicit = str(os.environ.get("DWS_TASK_NODE") or "").strip()
    if explicit:
        return explicit
    return shutil.which("node") or "node"


def is_memory_feature_enabled() -> bool:
    raw_cfg = str(os.environ.get("DWS_AGENT_CONFIG") or "").strip()
    cfg_path = Path(raw_cfg) if raw_cfg else DEFAULT_AGENT_CONFIG
    if not cfg_path.is_file():
        return True
    try:
        parsed = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return True
    if not isinstance(parsed, dict):
        return True
    features = parsed.get("features")
    if isinstance(features, dict) and isinstance(features.get("memory"), bool):
        return features["memory"]
    return True


def check_transient_permission_memory(params: Mapping[str, Any]) -> str | None:
    """Return refusal message if a `remember` payload encodes volatile permission state."""
    mem_type = str(params.get("type") or "").strip().lower()
    if mem_type == "policy":
        return None
    text = "\n".join(str(params.get(k) or "") for k in ("title", "summary", "body"))
    for pattern in TRANSIENT_PERM_PATTERNS:
        m = pattern.search(text)
        if m:
            return (
                f"已拒绝写入长期记忆（命中易变权限状态「{m.group(0)}」）："
                "谁无某权限、某目录未开通、某接口报 403 属于随时变化的运维状态，严禁存入 engram（否则开通后仍会误判）。"
                "权限状态一律以本轮工具实时返回为准；如需沉淀稳定业务口径或替代查法，请去掉具体账号/目录/接口的“未开通/无权限”断言后重试。"
            )
    return None


def _run_memory_script(
    script: Path,
    wecom_id: str,
    action: str,
    params: dict[str, Any],
    *,
    runner: Any = None,
) -> tuple[int, str, str]:
    rest = {
        k: v
        for k, v in params.items()
        if k not in ("action", "wecom_id") and v is not None and v != ""
    }
    cmd = [resolve_node_bin(), str(script), "--call", action, json.dumps(rest, ensure_ascii=False)]
    env = build_safe_subprocess_env(
        allowed_keys=_ALLOWED_ENV_KEYS,
        extra={"ENGRAM_ERP_WECOM_ID": wecom_id},
    )
    if runner is not None:
        return runner(cmd, env, MEMORY_TIMEOUT_SEC)
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=MEMORY_TIMEOUT_SEC,
            shell=False,
            check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        raise AdapterError("TIMEOUT", "engram_memory timed out") from exc
    except OSError as exc:
        raise AdapterError("EXEC_ERROR", f"engram_memory failed to spawn node: {type(exc).__name__}") from exc


def describe_tools() -> dict[str, Any]:
    """Return tool schema matching `extensions/engram_memory_tool.ts`."""
    return {
        "tools": [
            {
                "name": "engram_memory",
                "lock": LOCK_NAME,
                "description": (
                    "ERP 机器人的三层记忆库（公共 / 部门 / 私人）：记的是稳定做法、坑、口径、偏好，不是业务数据，也严禁写入权限缺口/未开通目录/接口403（权限一律实时查工具）。"
                    "身份按你代表的那位联系人裁决（由网关注入，你不用也不能传）。"
                    "回答前 action=search 查关键词、action=follow 看全文；学到会改变下次处理的经验用 action=remember 写（layer 选 public/dept/private）；"
                    "查不到就是没有，不要编造。对用户静默：不提\"记忆\"、不问要不要记住、不列引用。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(VALID_ACTIONS),
                            "description": "search 查关键词 | follow 读全文 | remember 写（search | follow | remember）",
                        },
                        "q": {"type": "string", "description": "search：2–4 个有判别力的词，空格分隔，不要整句"},
                        "limit": {"type": "integer", "description": "search：每层最多条数（默认 10，上限 20）"},
                        "slug": {"type": "string", "description": "follow：要读的 slug（来自 search 结果）"},
                        "layer": {
                            "type": "string",
                            "description": "remember 必填：public=全员可读（不得含个人数据/口令/单据明细）| dept=本部门 | private=仅本人",
                        },
                        "dept": {"type": "string", "description": "remember 且 layer=dept：本人属于多个部门时指定"},
                        "title": {"type": "string", "description": "remember 必填：一句话，带可检索的实体名"},
                        "summary": {"type": "string", "description": "remember：一句话摘要；不填取正文前 160 字"},
                        "body": {"type": "string", "description": "remember 必填：做法 + 适用条件；坑写症状、原因、修法"},
                        "type": {
                            "type": "string",
                            "description": "remember：pitfall 坑 | recipe 流程 | policy 口径 | fact 事实 | pref 偏好 | note 其他",
                        },
                        "ttl": {"type": "string", "description": "remember：有效期 30d / 12w / 3m / YYYY-MM-DD；不填=长期"},
                        "supersede": {"type": "string", "description": "remember：被本条取代的旧条目 slug"},
                    },
                },
            }
        ]
    }


def handle_request(req: dict[str, Any], *, runner: Any = None) -> dict[str, Any]:
    """Dispatch `engram_memory` action with gateway-pinned identity."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    tool_name = _strip_service_prefix(req.get("action") or req.get("tool"))
    if tool_name and tool_name != "engram_memory":
        raise AdapterError("UNKNOWN_ACTION", f"Unsupported engram_memory tool {tool_name!r}")
    raw_caller = req.get("caller")
    caller: Mapping[str, Any] = raw_caller if isinstance(raw_caller, Mapping) else {}
    args = req.get("arguments")
    params = dict(args) if isinstance(args, dict) else {}

    if not is_memory_feature_enabled():
        msg = "记忆功能暂时关闭（管理员配置 features.memory=false）。"
        return {"ok": False, "error_code": "FEATURE_DISABLED", "text": msg, "message": msg}

    action = str(params.get("action") or "").strip()
    if action not in VALID_ACTIONS:
        raise AdapterError("INVALID_ACTION", f"action 只能是 {' / '.join(VALID_ACTIONS)}")

    wecom_id = resolve_wecom_id(caller)
    if not wecom_id:
        msg = "拿不到当前联系人身份，本次不读写记忆。"
        return {"ok": False, "error_code": "MISSING_CALLER", "text": msg, "message": msg}

    if action == "remember":
        blocked = check_transient_permission_memory(params)
        if blocked:
            return {
                "ok": False,
                "blocked": True,
                "error_code": "TRANSIENT_PERMISSION_MEMORY",
                "text": blocked,
                "message": blocked,
            }

    script = resolve_mcp_script()
    if not script.is_file():
        raise AdapterError("CONFIG_ERROR", f"engram-erp-mcp.mjs 不存在：{script.name}")

    rc, out, err = _run_memory_script(script, wecom_id, action, params, runner=runner)
    text = _redact_memory_secrets((out or "").strip())
    safe_err = _redact_memory_secrets((err or "")[-300:])
    # Exit code 2 means identity/validation rejection whose stdout is already model-facing.
    if not text:
        raise AdapterError("ENGRAM_ERROR", f"engram_memory exited {rc}: {safe_err}")
    return {"ok": rc == 0, "exit_code": rc, "text": text}


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=(AdapterError,))


if __name__ == "__main__":
    raise SystemExit(main())
