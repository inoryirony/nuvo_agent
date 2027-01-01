#!/usr/bin/env python3
"""Pulsar `kind: exec` adapter for read-only KUSTOM QMS queries (`qms_query`).

Parity migration of legacy `qms_query_tool.ts`:
  - Service name: `qms_query`, tool name: `qms_query`, lock: `qms`.
  - Wraps `services/kustom_qms/qmsquery/qms_query.py` (`DWS_QMS_QUERY_SCRIPT` overrides default).
  - Always derives caller identity strictly from gateway-verified `caller` (`dws:<uid>` -> bare uid);
    never trusts model-supplied identity arguments.
  - Explicitly forwards `NUVO_QMS_RO_DB_CONFIG` to force the read-only DB account and strips
    `NUVO_QMS_DB_CONFIG` so read-only queries never fall back to read-write credentials.
  - Validates `export` strictly as a pure filename (rejecting path traversal, separators, drive
    letters, and unsupported extensions) and verifies the produced file resides strictly inside the
    configured export root (no symlinks/reparse points) before optional delivery via
    `adapters._export_deliver.deliver_export_file`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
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
from adapters._identity import resolve_qms_operator_label  # noqa: E402
from adapters._tool_compat import is_reparse_or_symlink  # noqa: E402
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

SERVICE_NAME = "qms_query"
TOOL_NAME = "qms_query"
LOCK_NAME = "qms"
QMS_QUERY_TIMEOUT_SEC = 30.0
QMS_EXPORT_TIMEOUT_SEC = 180.0
ALLOWED_EXPORT_EXTS: tuple[str, ...] = (".xlsx", ".csv", ".json")
DEFAULT_QMS_QUERY_SCRIPT = _REPO_ROOT / "services" / "kustom_qms" / "qmsquery" / "qms_query.py"

QUERY_KEYS: tuple[str, ...] = (
    "qc_daily", "qc_month", "qc_defect", "qc_schedule", "qc_inspectors",
    "goal_progress", "goal_annual",
    "iqc_records", "iqc_reject", "iqc_sheet", "iqc_templates", "iqc_template",
    "iqc_supplier", "iqc_buyer", "iqc_month", "iqc_rohs", "iqc_list",
    "item_iqc", "item_track", "reuse_records",
    "qa_records", "qa_month", "qa_sheet",
    "pf_records", "pf_month", "pf_cause", "repair_records",
    "patrol_records", "patrol_summary",
    "quality_trend", "routine_tests",
    "supplier", "item", "supplier_eval", "supplier_eval_annual", "supplier_rating",
    "doc_list", "instrument",
    "scrap_records", "scrap_supplier", "scrap_month", "feedback_records",
    "feedback_stats", "kpi",
    "customer_inspection", "nc_records", "monthly_report",
)

_ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "SystemRoot",
    "SYSTEMROOT",
    "PSModulePath",
    "PSMODULEPATH",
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
    "NUVO_QMS_ROOT",
    "NUVO_PERMISSIONS_FILE",
    "DWS_PERMISSIONS_FILE",
    "DWS_QMS_WECOM_MAP",
    "QMS_WECOM_MAP",
    "NUVO_ADMIN_CONTACT",
    "PYTHONPATH",
    "NUVO_QMS_SQL_BACKEND",
)

_ALLOWED_ARGS = frozenset({
    "query", "kw", "since", "until", "days", "month", "year",
    "line", "dept", "supplier", "model", "item", "type", "status",
    "limit", "detail", "export", "deliver",
})

_FILE_LINE_RE = re.compile(r"^文件[：:]\s*(.+?)\s*$")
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


def _resolve_query_script() -> Path:
    explicit = (os.environ.get("DWS_QMS_QUERY_SCRIPT") or "").strip()
    if explicit:
        return Path(explicit)
    return DEFAULT_QMS_QUERY_SCRIPT


def _resolve_python_bin() -> str:
    explicit = (os.environ.get("DWS_TASK_PYTHON") or "").strip()
    if explicit:
        return explicit
    return sys.executable


def _resolve_map_file(script: Path) -> Path:
    for key in ("DWS_QMS_WECOM_MAP", "QMS_WECOM_MAP"):
        explicit = (os.environ.get(key) or "").strip()
        if explicit:
            return Path(explicit)
    qms_root = (os.environ.get("NUVO_QMS_ROOT") or "").strip()
    if qms_root:
        return Path(qms_root) / "qms-wecom-map.json"
    return script.resolve().parent.parent / "qms-wecom-map.json"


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
    explicit = (os.environ.get("DWS_QMS_EXPORT_DIR") or "").strip()
    if explicit:
        return Path(explicit)
    qms_root = (os.environ.get("NUVO_QMS_ROOT") or "").strip()
    if qms_root:
        return Path(qms_root) / "exports"
    return script.resolve().parent.parent / "exports"


def _operator_label(channel: str, bare_uid: str, script: Path) -> str:
    map_file = _resolve_map_file(script)
    return resolve_qms_operator_label(
        channel,
        bare_uid,
        wecom_map_path=map_file,
        default_perm_candidates=(script.resolve().parent.parent.parent / "erp-pilot" / "permissions.json",),
    )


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
        raise AdapterError(
            "INVALID_EXPORT_NAME",
            "导出文件名只允许填纯文件名（不能带路径、盘符或 ..），例如 2026年11月来料检验.xlsx。",
        )
    stem, ext = os.path.splitext(name)
    if not stem or stem in (".", "..") or stem.endswith((".", " ")):
        raise AdapterError("INVALID_EXPORT_NAME", "导出文件名不合法。")
    win_base = name.split(".", 1)[0].rstrip(" ").upper()
    if win_base in _WIN_RESERVED_NAMES:
        raise AdapterError("INVALID_EXPORT_NAME", f"导出文件名不能使用 Windows 保留设备名：{win_base}。")
    if not ext:
        return f"{name}.xlsx"
    if ext.lower() not in ALLOWED_EXPORT_EXTS:
        raise AdapterError(
            "INVALID_EXPORT_NAME",
            f"导出后缀仅允许 {', '.join(ALLOWED_EXPORT_EXTS)}。",
        )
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
    # Check intermediate directories inside export_root against symlinks/junctions.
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


def _prepend_pythonpath(existing: str, repo_root: str) -> str:
    def _key(p: str) -> str:
        norm = os.path.normpath(p)
        return norm.lower() if os.name == "nt" else norm

    root_key = _key(repo_root)
    parts = [repo_root]
    seen = {root_key}
    for raw in (existing or "").split(os.pathsep):
        item = raw.strip()
        if not item:
            continue
        item_key = _key(item)
        if item_key in seen:
            continue
        seen.add(item_key)
        parts.append(item)
    return os.pathsep.join(parts)


def _build_child_env(caller: dict[str, Any], export_root: Path | None) -> dict[str, str]:
    task_ctx = build_task_context(caller)
    task_ctx["chat_type"] = normalize_chat_type(caller.get("chat_type"))
    extra: dict[str, str] = {
        "PYTHONIOENCODING": "utf-8",
        "DWS_TASK_CONTEXT": json.dumps(task_ctx, ensure_ascii=False),
    }
    if export_root is not None:
        extra["DWS_QMS_EXPORT_DIR"] = str(export_root)
    # Explicitly forward read-only DB config and drop read-write DB config.
    ro_cfg = (os.environ.get("NUVO_QMS_RO_DB_CONFIG") or "").strip()
    if ro_cfg:
        extra["NUVO_QMS_RO_DB_CONFIG"] = ro_cfg
    env = build_safe_subprocess_env(_ALLOWED_ENV_KEYS, extra=extra)
    existing_pp = ""
    for k in [k for k in env if k.lower() == "pythonpath"]:
        val = env.pop(k, "")
        if val:
            existing_pp = f"{existing_pp}{os.pathsep}{val}" if existing_pp else val
    env["PYTHONPATH"] = _prepend_pythonpath(existing_pp, str(_REPO_ROOT))
    if not ro_cfg:
        env.pop("NUVO_QMS_RO_DB_CONFIG", None)
    env.pop("NUVO_QMS_DB_CONFIG", None)
    env.pop("DWS_TASK_CONTEXT_FILE", None)
    return env


def _append_arg(args: list[str], flag: str, value: Any) -> None:
    if value is None or value == "":
        return
    if isinstance(value, bool):
        args.append(f"{flag}={'true' if value else 'false'}")
        return
    args.append(f"{flag}={value}")


def _build_cli_args(
    script: Path,
    query: str,
    arguments: dict[str, Any],
    bare_uid: str,
    export_name: str,
) -> list[str]:
    args: list[str] = [str(script), query]
    if query != "list":
        for arg_key, flag in (
            ("kw", "--kw"),
            ("since", "--since"),
            ("until", "--until"),
            ("days", "--days"),
            ("month", "--month"),
            ("year", "--year"),
            ("line", "--line"),
            ("dept", "--dept"),
            ("supplier", "--supplier"),
            ("model", "--model"),
            ("item", "--item"),
            ("type", "--type"),
            ("status", "--status"),
            ("limit", "--limit"),
        ):
            _append_arg(args, flag, arguments.get(arg_key))
        if export_name:
            args.append(f"--out={export_name}")
        if arguments.get("detail") is True:
            args.append("--detail")
        args.append(f"--wecom-id={bare_uid}")
    return args


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "action": TOOL_NAME,
                "lock": LOCK_NAME,
                "description": (
                    "查 KUSTOM 质量管理系统（只读）。它有两个库：质量系统（全公司的质量记录，每天在记）和车间检验"
                    "（各产线插件过程检验、排产看板、质量目标）。"
                    "质量系统按业务名词查：来料检验 IQC（记录/不合格/供应商到货质量/采购员统计/月度汇总/ROHS/"
                    "IQC 记录清单/回用记录/物料检验历史/批次跟踪）、QA 最终检验（记录/月度汇总）、过程失效/修理、"
                    "生产现场巡检、质量月度趋势、例行试验、供应商资料/月度评价/年度评价、物料清单、体系文件、仪器台账；"
                    "车间检验查：过程检验日报/月报/工序不良、排产看板、QC 检验员、质量目标完成情况、年度目标。"
                    "来料检验单和 QA 检验单原文用 iqc_sheet / qa_sheet；来料检验模板用 iqc_templates / iqc_template。"
                    "权限按你代表的那位使用人的质量系统登录账号实时校验，无权限时会直接说明缺哪一项，照原话转告。"
                    "明细类结果默认最多 200 行，超过会注明只列了最新的一部分，这时应主动导出 Excel。"
                    "先用 query=list 看全部 key 与参数。"
                    "用户要 Excel/表格/导出/清单文件时，用 export 参数一步生成（数据不经过对话、不受 limit 限制）："
                    "默认 deliver=false 仅落盘不外发，确认最终成品文件时传 deliver=true 自动推送给发起人。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["query"],
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": f"查询 key：{' | '.join(QUERY_KEYS)}；或 list",
                        },
                        "kw": {
                            "type": "string",
                            "description": "关键词（物料/供应商/型号/单号等）；iqc_sheet/qa_sheet 填记录编号或物料名；iqc_template 填类别名",
                        },
                        "since": {"type": "string", "description": "起始日期 YYYY-MM-DD"},
                        "until": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
                        "days": {"type": "integer", "description": "未给 since/until/month/year 时的回看天数"},
                        "month": {"type": "string", "description": "月份 yyyy-MM"},
                        "year": {"type": "string", "description": "年份 yyyy"},
                        "line": {"type": "string", "description": "生产线关键词"},
                        "dept": {"type": "string", "description": "部门关键词"},
                        "supplier": {"type": "string", "description": "供应商名称关键词"},
                        "model": {"type": "string", "description": "型号/整机名称关键词"},
                        "item": {"type": "string", "description": "物料编码（从开头匹配）"},
                        "type": {"type": "string", "description": "类型（物料大类/分类/不合格处理等）"},
                        "status": {"type": "string", "description": "状态（检验结果/看板状态/仪器状态等）"},
                        "limit": {"type": "integer", "description": "最多返回行数（默认 200，上限 2000）；导出时忽略"},
                        "detail": {"type": "boolean", "description": "目标完成情况带未达成原因/改进措施（仅 goal_progress）"},
                        "export": {
                            "type": "string",
                            "description": "导出文件名（.xlsx/.csv/.json，纯文件名不带路径），默认 deliver=false 仅落盘不外发",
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
    if raw_action not in (TOOL_NAME, "query", ""):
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

    deliver_val = arguments.get("deliver", False)
    if not isinstance(deliver_val, bool):
        raise AdapterError("INVALID_ARGUMENT", "deliver must be a boolean.")
    detail_val = arguments.get("detail")
    if detail_val is not None and not isinstance(detail_val, bool):
        raise AdapterError("INVALID_ARGUMENT", "detail must be a boolean.")

    caller = req.get("caller")
    if not isinstance(caller, dict):
        caller = {}
    channel, bare_uid = _resolve_caller_identity(caller)
    if query != "list" and not bare_uid:
        raise AdapterError(
            "MISSING_IDENTITY",
            "缺少当前会话的聊天账号身份（caller.contact_id），无法执行 QMS 查询。",
        )

    export_name = ""
    raw_export = arguments.get("export")
    if query != "list" and raw_export is not None and raw_export != "":
        export_name = _validate_export_filename(raw_export)

    if query != "list":
        ro_cfg = (os.environ.get("NUVO_QMS_RO_DB_CONFIG") or "").strip()
        if not ro_cfg or "\x00" in ro_cfg or not Path(ro_cfg).is_file():
            raise AdapterError(
                "RO_DB_CONFIG_MISSING",
                "缺少有效的只读数据库配置（NUVO_QMS_RO_DB_CONFIG 未设置或文件不存在），已拒绝查询以防回退到读写账号。",
            )

    script = _resolve_query_script()
    if not script.is_file():
        raise AdapterError("SCRIPT_MISSING", f"qms_query script not found: {script}")

    export_root: Path | None = None
    if query != "list" or export_name or caller.get("lane_dir"):
        export_root = _resolve_export_root(script, caller=caller)
    cmd = [_resolve_python_bin(), "-X", "utf8", *_build_cli_args(script, query, arguments, bare_uid, export_name)]
    env = _build_child_env(caller, export_root)
    timeout_s = QMS_EXPORT_TIMEOUT_SEC if export_name else QMS_QUERY_TIMEOUT_SEC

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
        msg = "qms_query export timed out" if export_name else "qms_query timed out"
        raise AdapterError("TIMEOUT", msg) from exc
    except OSError as exc:
        raise AdapterError("EXEC_ERROR", f"Failed to execute qms_query: {type(exc).__name__}") from exc

    text = (out or "").strip()
    if not text:
        err_tail = (err or "").strip()[-300:]
        raise AdapterError("QMS_QUERY_FAILED", f"qms_query exited {rc}: {err_tail}")

    exported = bool(export_name and text.startswith("已导出"))
    if exported:
        exported_raw = _parse_exported_path(text)
        exported_path = _validate_exported_file(exported_raw, export_root)
        if not deliver_val:
            return {
                "ok": rc == 0,
                "rc": rc,
                "exported": True,
                "delivered": False,
                "export_path": str(exported_path),
                "text": (
                    f"{text}\n已按默认 deliver=false 仅落盘未推送（文件路径：{exported_path}）；"
                    "确认要发送给对方时请调用 deliver_file 或显式传 deliver=true。"
                ),
            }
        # Always DM the initiator even when invoked inside a group chat.
        deliver = deliver_fn or deliver_export_file
        delivery = deliver(
            exported_path,
            caller,
            label=_operator_label(channel, bare_uid, script),
            target="dm",
        )
        body = text.replace(exported_raw, exported_path.name)
        msg = str(delivery.get("message") or "").strip() if isinstance(delivery, dict) else ""
        final_text = f"{body}\n{msg}" if msg else body
        return {
            "ok": rc == 0,
            "rc": rc,
            "exported": True,
            "delivered": isinstance(delivery, dict) and delivery.get("mode") != "failed",
            "delivery": delivery,
            "text": final_text,
        }

    result: dict[str, Any] = {
        "ok": rc == 0,
        "rc": rc,
        "exported": False,
        "delivered": False,
        "text": text,
    }
    if rc != 0:
        result["error"] = text
    return result


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
