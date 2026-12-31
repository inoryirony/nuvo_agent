#!/usr/bin/env python3
"""Pulsar `kind: exec` adapter for controlled QMS IQC draft entry (`qms_iqc_create`).

Parity migration of legacy `qms_iqc_tool.ts`:
  - Service name: `qms_iqc`, tool name: `qms_iqc_create`, lock: `qms_write`.
  - Hard safety guardrails:
      1. DM-only non-synthetic session (`adapters._two_phase.require_dm_only`).
      2. Pilot inspector allowlist loaded from `qms-iqc-pilot.json` matched exclusively
         against gateway-verified `caller` identity (`dws:<uid>` -> bare uid).
      3. Only two actions: `lookup` (item master + template + AQL) and `create`
         (default `commit=false` rolled-back dry-run; `commit=true` requires non-empty `note`).
      4. Never sets `审核=1` and never accepts audit/identity override arguments.
  - Wraps `services/kustom_qms/qms_iqc_write.py`.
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
    is_bare_id_allowed_for_channel,
    normalize_chat_type,
    parse_caller_identity,
)
from adapters._two_phase import AdapterError, require_dm_only, run_exec_cli  # noqa: E402

SERVICE_NAME = "qms_iqc"
TOOL_NAME = "qms_iqc_create"
LOCK_NAME = "qms_write"
QMS_WRITE_TIMEOUT_SEC = 35.0
DEFAULT_QMS_DIR = _REPO_ROOT / "services" / "kustom_qms"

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
    "NUVO_QMS_DB_CONFIG",
    "NUVO_QMS_RO_DB_CONFIG",
    "DWS_QMS_QUERY_SCRIPT",
    "NUVO_ADMIN_CONTACT",
    "PYTHONPATH",
    "NUVO_QMS_SQL_BACKEND",
)

_ALLOWED_ARGS = frozenset({
    "action", "sku", "supplier", "item_id", "delivery_no", "po_no",
    "ship_date", "qty", "sample_qty", "result", "rohs", "defect_qty",
    "defect_desc", "remark", "level", "item_notes", "commit", "note",
})

_VALID_RESULTS = ("合格", "不合格")
_VALID_ROHS = ("不测", "合格", "不合格", "免检")
_VALID_LEVELS = ("普通", "加严", "放宽")
_VALID_ITEM_NOTE_KEYS: frozenset[str] = frozenset({
    "外观1_maj", "外观1_min", "外观2_maj", "外观2_min",
    "外观3_maj", "外观3_min", "外观4_maj", "外观4_min",
    "尺寸1_maj", "尺寸1_min", "尺寸2_maj", "尺寸2_min",
    "尺寸3_maj", "尺寸3_min", "尺寸4_maj", "尺寸4_min",
    "电性能1_maj", "电性能1_min", "电性能2_maj", "电性能2_min",
    "电性能3_maj", "电性能3_min", "电性能4_maj", "电性能4_min",
    "抗电1_cri", "抗电2_cri", "抗电3_cri", "抗电4_cri",
    "材质1_maj", "材质1_min", "材质2_maj", "材质2_min",
    "可焊1_maj", "可焊1_min", "可焊2_maj", "可焊2_min",
    "镀层1_maj", "镀层1_min", "镀层2_maj", "镀层2_min",
    "环保1_maj", "环保2_maj", "环保2_min",
    "备用1_1_maj", "备用1_1_min", "备用1_2_maj", "备用1_2_min",
    "备用2_1_maj", "备用2_1_min", "备用2_2_maj", "备用2_2_min",
})
_ITEM_NOTE_KEY_PATTERNS = (
    "外观1..4_{maj,min}、尺寸1..4_{maj,min}、电性能1..4_{maj,min}、"
    "抗电1..4_cri、材质1..2_{maj,min}、可焊1..2_{maj,min}、"
    "镀层1..2_{maj,min}、环保1_maj/环保2_{maj,min}、"
    "备用1_1..2_{maj,min}、备用2_1..2_{maj,min}"
)
_DELIVERY_NO_RE = re.compile(r"^\d{1,10}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STRIP_PREFIX = f"mcp__{SERVICE_NAME}__"

RunnerFn = Callable[[list[str], dict[str, str], float], tuple[int, str, str]]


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


def _resolve_qms_dir() -> Path:
    explicit_write = (os.environ.get("DWS_QMS_IQC_WRITE_SCRIPT") or "").strip()
    if explicit_write:
        return Path(explicit_write).resolve().parent
    qs = (os.environ.get("DWS_QMS_QUERY_SCRIPT") or "").strip()
    if qs:
        candidate = Path(qs).resolve().parent.parent
        if (candidate / "qms_iqc_write.py").is_file():
            return candidate
    qms_root = (os.environ.get("NUVO_QMS_ROOT") or "").strip()
    if qms_root:
        candidate = Path(qms_root).resolve()
        if (candidate / "qms_iqc_write.py").is_file():
            return candidate
    return DEFAULT_QMS_DIR


def _resolve_write_script(qms_dir: Path) -> Path:
    explicit_write = (os.environ.get("DWS_QMS_IQC_WRITE_SCRIPT") or "").strip()
    if explicit_write:
        return Path(explicit_write)
    return qms_dir / "qms_iqc_write.py"


def _resolve_pilot_path(qms_dir: Path) -> Path:
    explicit = (os.environ.get("NUVO_QMS_IQC_PILOT_FILE") or "").strip()
    if explicit:
        return Path(explicit)
    qms_root = (os.environ.get("NUVO_QMS_ROOT") or "").strip()
    if qms_root:
        return Path(qms_root) / "qms-iqc-pilot.json"
    return qms_dir / "qms-iqc-pilot.json"


def _resolve_python_bin() -> str:
    explicit = (os.environ.get("DWS_TASK_PYTHON") or "").strip()
    if explicit:
        return explicit
    return sys.executable


def _load_pilot_inspectors(pilot_path: Path) -> dict[str, dict[str, Any]]:
    if not pilot_path.is_file():
        raise AdapterError(
            "PILOT_CONFIG_MISSING",
            f"未找到 QMS 来料检验试点白名单配置（{pilot_path}）。",
        )
    try:
        raw = pilot_path.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise AdapterError(
            "PILOT_CONFIG_MISSING",
            f"QMS 来料检验试点白名单配置无效（{pilot_path}）：{exc}",
        ) from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("pilot_inspectors"), dict):
        raise AdapterError(
            "PILOT_CONFIG_MISSING",
            f"QMS 来料检验试点白名单配置缺少 pilot_inspectors（{pilot_path}）。",
        )
    return {
        str(k).strip(): v
        for k, v in parsed["pilot_inspectors"].items()
        if isinstance(v, dict)
    }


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


def _build_child_env(caller: dict[str, Any], pilot_path: Path) -> dict[str, str]:
    task_ctx = build_task_context(caller)
    task_ctx["chat_type"] = normalize_chat_type(caller.get("chat_type"))
    env = build_safe_subprocess_env(
        _ALLOWED_ENV_KEYS,
        extra={
            "PYTHONIOENCODING": "utf-8",
            "NUVO_QMS_IQC_PILOT_FILE": str(pilot_path),
            "DWS_TASK_CONTEXT": json.dumps(task_ctx, ensure_ascii=False),
        },
    )
    existing_pp = ""
    for k in [k for k in env if k.lower() == "pythonpath"]:
        val = env.pop(k, "")
        if val:
            existing_pp = f"{existing_pp}{os.pathsep}{val}" if existing_pp else val
    env["PYTHONPATH"] = _prepend_pythonpath(existing_pp, str(_REPO_ROOT))
    env.pop("DWS_TASK_CONTEXT_FILE", None)
    return env


def _require_pos_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise AdapterError("INVALID_ARGUMENT", f"{name} 必须为正整数。")
    return val


def _require_number(val: Any, name: str, *, allow_zero: bool = True) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise AdapterError("INVALID_ARGUMENT", f"{name} 必须为数字。")
    fval = float(val)
    if fval < 0 or (not allow_zero and fval == 0):
        cmp = ">= 0" if allow_zero else "> 0"
        raise AdapterError("INVALID_ARGUMENT", f"{name} 必须 {cmp}。")
    return fval


def _parse_json_output(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if candidate.startswith("{") and candidate.endswith("}"):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return None


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "action": TOOL_NAME,
                "lock": LOCK_NAME,
                "dry_run_when": {"commit": False},
                "description": (
                    "QMS 来料检验单录入（未审核草稿，审核=0；仅限试点检验员个人私聊）。\n"
                    "严格工作流（方案A：先检后录）：\n"
                    "1. 先调 action='lookup'，传入 sku（及可选 supplier、qty），查 NUVOSQL.dbo.商品表 的 供应商ID、"
                    "真实检验模板与 GB/T 2828.1 AQL 抽样方案。若 template_found=false 必须告知检验员先在质量客户端维护模板，不得强录。\n"
                    "2. 严禁代替检验员猜测或默认填写『合格』！收到检验员明确给出的检验结论（合格/不合格）后，"
                    "若判定『不合格』或存在实测偏差，必须对照 lookup 返回的 template_summary.sections[].slots[].cells"
                    "（看清原『ok』在 _maj / _min / _cri 哪一格），通过 item_notes 同步改写对应不合格子项格"
                    "（如改为 'NG' 或缺陷简述），不能只写底部 defect_desc 而留正文子项仍为 'ok'。"
                    "先调 action='create' 且 commit=false（默认）做真实数据库事务回滚预演。\n"
                    "3. 把预演返回的全部明细及变更后的检验子项结果列给检验员核对。\n"
                    "4. 仅在检验员明确确认后，再调 action='create' 且 commit=true、note='<检验员姓名>确认：<核对摘要>' "
                    "正式落库为未审核草稿（绝不写 审核=1，绝不代审）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["lookup", "create"],
                            "description": "lookup=查商品表档案与真实检验模板/AQL；create=预演或正式写入未审核检验单草稿",
                        },
                        "sku": {"type": "string", "description": "lookup 必填：物料编码"},
                        "supplier": {
                            "type": "string",
                            "description": (
                                "lookup 可选：供应商名称关键词；create 可选：仅在商品表该 item_id 供应商为空且简拼无法唯一解析时"
                                "按 NUVOSQL.dbo.供应商表 唯一解析（不得与已有供应商冲突）"
                            ),
                        },
                        "item_id": {"type": "integer", "description": "create 必填：NUVOSQL.dbo.商品表 供应商ID"},
                        "delivery_no": {"type": "string", "description": "create 必填：送货单号（纯数字整数）"},
                        "po_no": {"type": "string", "description": "create 可选：订单号/采购单号（默认 0000）"},
                        "ship_date": {"type": "string", "description": "create 可选：送货/检验日期 YYYY-MM-DD"},
                        "qty": {"type": "integer", "description": "来料数量（lookup 用于算 AQL；create 必填且 > 0）"},
                        "sample_qty": {"type": "number", "description": "create 可选：实际抽检数"},
                        "result": {
                            "type": "string",
                            "enum": list(_VALID_RESULTS),
                            "description": "create 必填：必须由检验员明确给出（合格/不合格）",
                        },
                        "rohs": {
                            "type": "string",
                            "enum": list(_VALID_ROHS),
                            "description": "create 可选：RoHS 结论，默认 不测",
                        },
                        "defect_qty": {"type": "number", "description": "create 可选：缺陷数（合格须为 0；不合格须 > 0）"},
                        "defect_desc": {"type": "string", "description": "create 不合格时必填：不合格内容描述"},
                        "remark": {"type": "string", "description": "create 可选：检验单底部备注栏文字（写入第 136 行）"},
                        "level": {
                            "type": "string",
                            "enum": list(_VALID_LEVELS),
                            "description": "create 可选：检验级别，默认 普通",
                        },
                        "item_notes": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                            "description": (
                                "create 可选：覆写模板中单个检验子项的结果格。key 必须严格来自 lookup 返回的 "
                                "template_summary.sections[].slots[].cells[].key（不要猜 _maj/_min/_cri，合法范围："
                                f"{_ITEM_NOTE_KEY_PATTERNS}）。判『不合格』或有实测偏差时，必须同步把对应不合格子项"
                                "原『ok』格改写（如 'NG' 或缺陷简述），并在预演核对单中把变更后的子项结果列给检验员确认。"
                            ),
                        },
                        "commit": {
                            "type": "boolean",
                            "description": "默认 false（SQL 事务回滚预演）；仅在检验员明确确认预演明细后传 true",
                        },
                        "note": {"type": "string", "description": "commit=true 时必填：检验员明确确认的审计备注"},
                    },
                },
            }
        ]
    }


def _build_lookup_args(arguments: dict[str, Any]) -> list[str]:
    sku = arguments.get("sku")
    if not isinstance(sku, str) or not sku.strip():
        raise AdapterError("INVALID_ARGUMENT", "错误：lookup 必须提供 sku（物料编码）。")
    cli_args = ["lookup", f"--sku={sku.strip()}"]
    supplier = arguments.get("supplier")
    if isinstance(supplier, str) and supplier.strip():
        cli_args.append(f"--supplier={supplier.strip()}")
    qty = arguments.get("qty")
    if qty is not None:
        cli_args.append(f"--qty={_require_pos_int(qty, 'qty')}")
    return cli_args


def _build_create_args(arguments: dict[str, Any], bare_uid: str) -> tuple[list[str], bool]:
    raw_item_id = arguments.get("item_id")
    raw_delivery_no = arguments.get("delivery_no")
    raw_qty = arguments.get("qty")
    raw_result = arguments.get("result")

    if raw_item_id is None or raw_delivery_no is None or raw_qty is None or not raw_result:
        raise AdapterError(
            "INVALID_ARGUMENT",
            "错误：create 必须提供 item_id、delivery_no、qty 和检验员明确给出的 result（合格/不合格）。",
        )
    item_id = _require_pos_int(raw_item_id, "item_id")
    delivery_no = str(raw_delivery_no).strip()
    if not _DELIVERY_NO_RE.fullmatch(delivery_no) or int(delivery_no) <= 0 or int(delivery_no) > 2147483647:
        raise AdapterError("INVALID_ARGUMENT", f"错误：delivery_no 必须为正整数（当前：{delivery_no}）。")
    qty = _require_pos_int(raw_qty, "qty")
    result = str(raw_result).strip()
    if result not in _VALID_RESULTS:
        raise AdapterError("INVALID_ARGUMENT", f"错误：result 仅允许 合格 或 不合格（当前：{result}）。")

    commit = arguments.get("commit", False)
    if not isinstance(commit, bool):
        raise AdapterError("INVALID_ARGUMENT", "commit 必须为布尔值。")
    note = str(arguments.get("note") or "").strip()
    if commit and not note:
        raise AdapterError(
            "CONFIRMATION_NOTE_REQUIRED",
            "错误：commit=true 正式落库必须提供非空 note（写明检验员核对确认依据）。"
            "请先执行 commit=false 预演并经检验员明确确认。",
        )

    # Always inject verified bare_uid from gateway caller (never from model args).
    cli_args = [
        "create",
        f"--inspector-ding-id={bare_uid}",
        f"--item-id={item_id}",
        f"--delivery-no={delivery_no}",
        f"--qty={qty}",
        f"--result={result}",
    ]

    po_no = arguments.get("po_no")
    if isinstance(po_no, str) and po_no.strip():
        cli_args.append(f"--po-no={po_no.strip()}")

    supplier = arguments.get("supplier")
    if isinstance(supplier, str) and supplier.strip():
        cli_args.append(f"--supplier={supplier.strip()}")

    ship_date = arguments.get("ship_date")
    if ship_date is not None and ship_date != "":
        sd = str(ship_date).strip()
        if not _DATE_RE.fullmatch(sd):
            raise AdapterError("INVALID_ARGUMENT", f"错误：ship_date 格式须为 YYYY-MM-DD（当前：{sd}）。")
        cli_args.append(f"--ship-date={sd}")

    sample_qty = arguments.get("sample_qty")
    if sample_qty is not None:
        cli_args.append(f"--sample-qty={_require_number(sample_qty, 'sample_qty', allow_zero=False)}")

    rohs = arguments.get("rohs")
    if rohs is not None and rohs != "":
        rohs_s = str(rohs).strip()
        if rohs_s not in _VALID_ROHS:
            raise AdapterError("INVALID_ARGUMENT", f"错误：rohs 无效（当前：{rohs_s}）。")
        cli_args.append(f"--rohs={rohs_s}")

    defect_qty = arguments.get("defect_qty")
    if defect_qty is not None:
        cli_args.append(f"--defect-qty={_require_number(defect_qty, 'defect_qty', allow_zero=True)}")

    defect_desc = arguments.get("defect_desc")
    if isinstance(defect_desc, str) and defect_desc.strip():
        cli_args.append(f"--defect-desc={defect_desc.strip()}")

    remark = arguments.get("remark")
    if isinstance(remark, str) and remark != "":
        cli_args.append(f"--remark={remark}")

    level = arguments.get("level")
    if level is not None and level != "":
        lvl = str(level).strip()
        if lvl not in _VALID_LEVELS:
            raise AdapterError("INVALID_ARGUMENT", f"错误：level 无效（当前：{lvl}）。")
        cli_args.append(f"--level={lvl}")

    item_notes = arguments.get("item_notes")
    if item_notes is not None:
        if not isinstance(item_notes, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in item_notes.items()
        ):
            raise AdapterError("INVALID_ARGUMENT", "item_notes 必须为字符串键值对象。")
        invalid_keys = sorted(k for k in item_notes if k not in _VALID_ITEM_NOTE_KEYS)
        if invalid_keys:
            raise AdapterError(
                "INVALID_ARGUMENT",
                f"item_notes 包含未知子项 key：{', '.join(invalid_keys)}；"
                "请严格使用 lookup 返回的 template_summary.sections[].slots[].cells[].key"
                f"（合法模式：{_ITEM_NOTE_KEY_PATTERNS}）。",
            )
        cli_args.append(f"--item-notes-json={json.dumps(item_notes, ensure_ascii=False)}")

    # Hard invariant: never pass any audit approval flag; always unaudited draft (审核=0).
    if commit:
        cli_args.extend(["--commit", f"--note={note}"])
    return cli_args, commit


def handle_request(
    req: dict[str, Any],
    *,
    runner: RunnerFn | None = None,
) -> dict[str, Any]:
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")

    raw_action = str(req.get("action") or req.get("tool") or TOOL_NAME).strip()
    if raw_action.startswith(_STRIP_PREFIX):
        raw_action = raw_action[len(_STRIP_PREFIX) :]
    if raw_action not in (TOOL_NAME, ""):
        raise AdapterError("UNKNOWN_ACTION", f"Unsupported action {raw_action!r}")

    caller = req.get("caller")
    if not isinstance(caller, dict):
        caller = {}

    require_dm_only(
        caller,
        message="QMS 来料检验单录入仅开放试点检验员个人私聊（群聊或合成会话禁止调用）。",
    )

    channel, bare_uid = _resolve_caller_identity(caller)
    if not bare_uid:
        raise AdapterError(
            "MISSING_IDENTITY",
            "缺少当前会话调用者身份（caller.contact_id），无法校验 QMS 来料检验试点白名单。",
        )

    qms_dir = _resolve_qms_dir()
    pilot_path = _resolve_pilot_path(qms_dir)
    pilots = _load_pilot_inspectors(pilot_path)
    inspector = _lookup_map_entry(pilots, channel, bare_uid)
    if not isinstance(inspector, dict) or not inspector:
        raise AdapterError(
            "UNAUTHORIZED_INSPECTOR",
            "当前用户不在 QMS 来料检验录入试点名单内（仅开放试点检验员个人私聊）。",
        )

    write_script = _resolve_write_script(qms_dir)
    if not write_script.is_file():
        raise AdapterError("SCRIPT_MISSING", f"qms_iqc_write script not found: {write_script}")

    arguments = req.get("arguments")
    if not isinstance(arguments, dict):
        raise AdapterError("INVALID_ARGUMENT", "arguments must be a JSON object.")
    extra_keys = sorted(set(arguments.keys()) - _ALLOWED_ARGS)
    if extra_keys:
        raise AdapterError("INVALID_ARGUMENT", f"Unsupported arguments: {', '.join(extra_keys)}")
    _reject_nul_chars(arguments)

    action = str(arguments.get("action") or "").strip()
    commit: bool | None = None
    if action == "lookup":
        cli_args = _build_lookup_args(arguments)
    elif action == "create":
        cli_args, commit = _build_create_args(arguments, bare_uid)
    else:
        raise AdapterError("INVALID_ARGUMENT", f"错误：未知 action={action}（仅支持 lookup / create）。")

    cmd = [_resolve_python_bin(), "-X", "utf8", str(write_script), *cli_args]
    env = _build_child_env(caller, pilot_path)

    try:
        if runner is not None:
            rc, out, err = runner(cmd, env, QMS_WRITE_TIMEOUT_SEC)
        else:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=QMS_WRITE_TIMEOUT_SEC,
                shell=False,
                check=False,
            )
            rc, out, err = proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        raise AdapterError("TIMEOUT", "qms_iqc_create timed out") from exc
    except OSError as exc:
        raise AdapterError("EXEC_ERROR", f"Failed to execute qms_iqc_write: {type(exc).__name__}") from exc

    body = (out or err or "无返回").strip()
    data = _parse_json_output(out or "")
    if data is not None:
        audit_flag = data.get("audit_flag")
        if isinstance(audit_flag, bool) or audit_flag not in (None, 0):
            raise AdapterError("UNAUDITED_GUARD_VIOLATION", "拒绝：检测到非未审核状态（审核!=0）。")
    if commit is True and data is None:
        raise AdapterError(
            "INVALID_COMMIT_RESPONSE",
            f"正式落库未返回可解析的 JSON 回执（rc={rc}）：{body[:300]}",
        )

    ok = rc == 0 and (data.get("ok") is not False if data is not None else True)
    resp: dict[str, Any] = {
        "ok": ok,
        "rc": rc,
        "action": action,
        "inspector": {
            "ding_name": inspector.get("ding_name", ""),
            "qms_name": inspector.get("qms_name", ""),
            "qms_code": inspector.get("qms_code", ""),
            "inspector_num": inspector.get("inspector_num"),
        },
        "text": body,
    }
    if commit is not None:
        resp["commit"] = commit
    if data is not None:
        resp["data"] = data
    if not ok:
        resp["error"] = (str(data.get("error") or body) if data is not None else body)
    return resp


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
