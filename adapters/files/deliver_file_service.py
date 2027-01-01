#!/usr/bin/env python3
"""Pure-stdlib Pulsar `kind: exec` adapter for `deliver_file`.

Migrated from `extensions/deliver_file_tool.ts`:
- Reuses `adapters._export_deliver.deliver_export_file` for safe `export_deliver.mjs`
  invocation (`shell=False`, minimal env, gateway-verified `DWS_TASK_CONTEXT`).
- Resolves operator label through `adapters._identity.resolve_erp_operator`
  (`caller` -> `permissions.json` SSOT -> legacy map -> fallback contact id).
- Strictly confines delivered files to `realpath`-resolved allowed roots
  (`ERP_EXPORT_DIR`/`DWS_ERP_EXPORT_DIR`, `QMS_EXPORT_DIR`/`DWS_QMS_EXPORT_DIR`,
  trusted `caller["lane_dir"]`, system temp dir, and `DWS_DELIVER_EXTRA_DIRS`),
  blocking path traversal and symlink escapes.
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._export_deliver import deliver_export_file  # noqa: E402
from adapters._identity import caller_identity, resolve_erp_operator  # noqa: E402
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

SERVICE_NAME = "deliver_file"
LOCK_NAME = "deliver_file"
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__deliver_file__",)


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _allowed_roots(caller: Mapping[str, Any]) -> list[Path]:
    from adapters._tool_compat import is_owner_caller, is_reparse_or_symlink, validate_lane_dir

    owner = is_owner_caller(caller)
    lane_path, lane_err = validate_lane_dir(caller.get("lane_dir"))
    if lane_err:
        return []
    if not owner:
        if lane_path is None or not lane_path.exists():
            return []
        non_owner_roots: list[Path] = []
        for sub_name in ("exports", "artifacts", "inbox"):
            sub = lane_path / sub_name
            if not sub.exists() or is_reparse_or_symlink(sub):
                continue
            try:
                non_owner_roots.append(Path(os.path.realpath(sub)))
            except OSError:
                continue
        return non_owner_roots

    erp_script = str(os.environ.get("DWS_ERP_QUERY_SCRIPT") or "").strip()
    erp_export = (
        str(os.environ.get("DWS_ERP_EXPORT_DIR") or "").strip()
        or str(os.environ.get("ERP_EXPORT_DIR") or "").strip()
        or (str(Path(erp_script).parent.parent / "exports") if erp_script else "")
    )
    qms_export = (
        str(os.environ.get("DWS_QMS_EXPORT_DIR") or "").strip()
        or str(os.environ.get("QMS_EXPORT_DIR") or "").strip()
    )
    lane_dir = str(lane_path) if lane_path is not None else ""
    extra_raw = str(os.environ.get("DWS_DELIVER_EXTRA_DIRS") or "")
    candidates: list[str] = [
        erp_export,
        qms_export,
        lane_dir,
        tempfile.gettempdir(),
        *(part.strip() for part in extra_raw.split(";") if part.strip()),
    ]
    roots: list[Path] = []
    seen: set[str] = set()
    for raw_dir in candidates:
        if not raw_dir:
            continue
        p = Path(raw_dir)
        if not p.exists():
            continue
        try:
            real = Path(os.path.realpath(p))
        except OSError:
            continue
        key = str(real)
        if key not in seen:
            seen.add(key)
            roots.append(real)
    return roots


def _is_inside_any(real_file: Path, roots: list[Path]) -> bool:
    for root in roots:
        try:
            if real_file.is_relative_to(root) and real_file != root:
                return True
        except ValueError:
            continue
    return False


def _resolve_operator_label(caller: Mapping[str, Any], raw_contact_id: str) -> str:
    try:
        return resolve_erp_operator(caller, "newnuvo")
    except AdapterError:
        return raw_contact_id


def describe_tools() -> dict[str, Any]:
    """Return tool schema matching `extensions/deliver_file_tool.ts`."""
    return {
        "tools": [
            {
                "name": "deliver_file",
                "lock": LOCK_NAME,
                "description": (
                    "把你生成的文件（图表 PNG/JPG、Excel、Word、HTML 等）以聊天文件消息发给当前联系人（企业微信或钉钉，按会话渠道自动选择）："
                    "企业微信里图片直接显示、钉钉里图片按文件发，其它文件都作为附件。文件须放在导出目录（exports/…）、当前会话目录或系统临时目录。"
                    "erp_query / qms_query 自己的导出会自动推送，不用再调本工具。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["path"],
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "文件的绝对路径（.png/.jpg/.xlsx/.docx/.html…）",
                        },
                        "target": {
                            "type": "string",
                            "enum": ["dm", "group"],
                            "description": (
                                "群聊中的发送目标：默认 dm（仅私聊发给发起人，防止敏感明细发到群里）；"
                                "仅当发起人明确要求发到群里且不涉敏感明细时传 group。单聊中忽略。"
                            ),
                        },
                    },
                },
            }
        ]
    }


def handle_request(req: dict[str, Any], *, runner: Any = None) -> dict[str, Any]:
    """Validate path containment and deliver file via shared `export_deliver.mjs` wrapper."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    tool_name = _strip_service_prefix(req.get("action") or req.get("tool"))
    if tool_name and tool_name != "deliver_file":
        raise AdapterError("UNKNOWN_ACTION", f"Unsupported deliver_file tool {tool_name!r}")

    caller = dict(req["caller"]) if isinstance(req.get("caller"), Mapping) else {}
    args = req.get("arguments")
    params = dict(args) if isinstance(args, dict) else {}

    _channel, raw_cid, bare_cid = caller_identity(caller)
    if not raw_cid and not bare_cid:
        msg = "没拿到当前联系人的会话信息，文件没有发送。"
        return {"ok": False, "mode": "failed", "message": msg, "text": msg}

    raw_path = str(params.get("path") or "").strip()
    if not raw_path:
        msg = "缺少文件路径，没有发送。"
        return {"ok": False, "mode": "failed", "message": msg, "text": msg}

    target_path = Path(raw_path).expanduser()
    if not target_path.exists() or not target_path.is_file():
        msg = f"文件不存在：{target_path.name}，没有发送。"
        return {"ok": False, "mode": "failed", "message": msg, "text": msg}

    try:
        real_file = Path(os.path.realpath(target_path))
    except OSError:
        msg = f"无法解析文件路径：{target_path.name}，没有发送。"
        return {"ok": False, "mode": "failed", "message": msg, "text": msg}

    if not real_file.is_file():
        msg = f"目标不是普通文件：{target_path.name}，没有发送。"
        return {"ok": False, "mode": "failed", "message": msg, "text": msg}

    if real_file.name.lower().startswith("nuvo_perm_ctx_") and real_file.suffix.lower() == ".json":
        msg = "禁止发送临时权限上下文文件，没有发送。"
        return {"ok": False, "mode": "failed", "error_code": "FORBIDDEN_PATH", "message": msg, "text": msg}

    if not _is_inside_any(real_file, _allowed_roots(caller)):
        msg = "只能发送导出目录（exports/…）、当前会话目录和系统临时目录里的文件，这个路径不在允许范围内，没有发送。"
        return {"ok": False, "mode": "failed", "error_code": "FORBIDDEN_PATH", "message": msg, "text": msg}

    if real_file.stat().st_size == 0:
        msg = f"文件是空的：{target_path.name}，没有发送。"
        return {"ok": False, "mode": "failed", "message": msg, "text": msg}

    target = "group" if str(params.get("target") or "").strip().lower() == "group" else "dm"
    dry_run = str(os.environ.get("DWS_EXPORT_DELIVER_DRY_RUN") or "").strip() == "1"
    label = _resolve_operator_label(caller, raw_cid or bare_cid)

    res = deliver_export_file(
        real_file,
        caller,
        label=label,
        target=target,
        dry_run=dry_run,
        timeout_s=300.0,
        runner=runner,
    )
    mode = str(res.get("mode") or "")
    raw_msg = str(res.get("message") or "")
    if raw_msg:
        clean_msg = raw_msg.replace(str(real_file), real_file.name).replace(str(target_path), target_path.name)
        text = f"[{mode}] {clean_msg}" if mode else clean_msg
    else:
        detail = str(res.get("detail") or "推送脚本没有返回结果")[:300]
        text = f"发送 {real_file.name} 没成功：{detail}。"
    return {
        "ok": mode in ("pushed", "share", "sent", "delivered", "dry_run"),
        "mode": mode or "failed",
        "path": str(real_file),
        "size": int(res.get("size") or real_file.stat().st_size),
        "message": text,
        "text": text,
    }


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=(AdapterError,))


if __name__ == "__main__":
    raise SystemExit(main())
