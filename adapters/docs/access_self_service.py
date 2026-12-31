#!/usr/bin/env python3
"""Self-service Green/Yellow access management (`access_catalog`, `access_self_grant`, `access_oa_request`).

Pure stdlib implementation (zero third-party runtime dependencies) in the canonical
`docs` domain. Purely incremental: never alters existing locks, admin rights, or
already-granted permissions.

Tiers:
- Green (instant self-grant via `access_self_grant`, DM-only, audited):
  - `printer_default`: switch own default printer to any unrestricted registered printer
  - `ickey`: add self to ICKey query whitelist (refuses if manually disabled)
  - `role`: grant read-only roles (`erp_reader`, `qms_reader`)
- Yellow (DingTalk OA approval via `access_oa_request`, auto-applied within 5 min by
  `scripts/ops/sync_access_approvals.py`):
  - `role`: business write/scheduled roles (`YELLOW_ROLES`)
  - `lan_share`: manual per-user allow entry in `lan-shares.json`
  - `chat_group`: per-group allow entry in `chat-groups.json`
  - `workspace`: `READER` or `EDITOR` member on a WikiSpace (`workspaces.json` + `dws wiki`)
  - `printer_access`: whitelist entry on a restricted printer + set as own default
  - `qms_iqc_pilot`: IQC write pilot inspector entry in `qms-iqc-pilot.json`
- Redline (blocked from self-service / OA self-request; does not affect existing rights):
  - `desktop_control`, `dws_cli_admin`, `cross_lane_read`, `workflow_manage`, `mail`,
    `MANAGER`, `owner`, `admin`, and privileged principal names.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import (  # noqa: E402
    AdapterError,
    append_audit_jsonl,
    atomic_write_json,
    file_lock,
    require_dm_only,
    run_exec_cli,
)
from adapters.docs import (  # noqa: E402  # noqa: E402
    oa_template_workflow as oatwf,
    oa_voucher,
)

SERVICE_NAME = "access_self_service"
LOCK_NAME = "access_self_service"

CATALOG_TOOL = "access_catalog"
SELF_GRANT_TOOL = "access_self_grant"
OA_REQUEST_TOOL = "access_oa_request"

APPROVAL_TYPE_ACCESS = "AI权限自助申请"
REQUEST_TYPE_LABEL = oatwf.REQUEST_TYPE_LABEL
SUMMARY_LABEL = oatwf.SUMMARY_LABEL
DETAIL_LABEL = oatwf.DETAIL_LABEL

DEFAULT_STATE_DIR = r"D:\work\erp-state\access-self-service"
DEFAULT_PERMISSIONS_FILE = r"D:\work\erp-pilot\permissions.json"
DEFAULT_PRINTER_ROUTING_CONFIG = r"D:\work\erp-pilot\printer-routing.json"
DEFAULT_ICKEY_WECOM_MAP = r"D:\work\ickey\ickey-wecom-map.json"
DEFAULT_CHAT_GROUPS_CONFIG = r"D:\work\erp-pilot\chat-groups.json"
DEFAULT_LAN_SHARES_CONFIG = r"D:\work\lan-share\lan-shares.json"
DEFAULT_WORKSPACES_CONFIG = r"D:\work\lan-share\workspaces.json"
DEFAULT_QMS_IQC_PILOT_FILE = r"D:\work\kustom-qms\qms-iqc-pilot.json"
DEFAULT_ERP_WECOM_MAP = r"D:\work\sksoft-erp\erp-wecom-map.json"
DEFAULT_QMS_WECOM_MAP = r"D:\work\kustom-qms\qms-wecom-map.json"

GREEN_ROLES: dict[str, str] = {
    "erp_reader": "ERP 只读库存与待确认采购单查询（仍按本人 ERP 账号鉴权）",
    "qms_reader": "QMS 质量检验单、跟踪表与过程检验只读查询（仍需绑定本人 QMS 操作员账号）",
}

_BACKEND_ROLE_LABELS: dict[str, str] = {
    "erp_reader": "ERP",
    "qms_reader": "QMS",
}

YELLOW_ROLES: dict[str, str] = {
    "erp_stock_draft": "ERP 单边出入库草稿录入（仅开新单草稿，禁代审）",
    "erp_stock_out": "ERP 2001 销售/成品出库新单草稿（含库存硬校验，禁代审）",
    "erp_plan_draft": "ERP 010601 生产计划草稿录入（双阶段确认）",
    "erp_po_confirm": "ERP 采购订单两阶段批量确认（010707/010708）",
    "erp_mrp_compile": "ERP 010604 物料需求计划编制（hangka/newnuvo 账套受控写入）",
    "erp_cg_plan_draft": "ERP 010611/010701 采购计划草稿（hangka/newnuvo 账套）",
    "qms_qa_write": "QMS QA 最终检验单草稿与生产巡检记录录入",
    "qms_tracking_write": "QMS 原材料跟踪表下半部录入",
    "qms_process_write": "QMS 过程检验创建与维修回写",
    "mail_read_scheduled": "个人只读邮箱后台定时巡检提醒权限",
}

REDLINE_TARGETS: frozenset[str] = frozenset(
    {
        "desktop_control",
        "dws_cli_admin",
        "cross_lane_read",
        "workflow_manage",
        "owner",
        "admin",
        "MALL",
        "MATZ",
        "MAXU",
        "MAXU_AI",
        "mail",
        "MANAGER",
    }
)
REDLINE_TARGETS_LOWER: frozenset[str] = frozenset(x.casefold() for x in REDLINE_TARGETS)

GREEN_KINDS = ("printer_default", "ickey", "role")
YELLOW_KINDS = ("role", "lan_share", "chat_group", "workspace", "printer_access", "qms_iqc_pilot")
YELLOW_WORKSPACE_ROLES = ("READER", "EDITOR")
WORKSPACE_ROLE_ORDER: dict[str, int] = {
    "NONE": 0,
    "READER": 1,
    "DOWNLOADER": 2,
    "EDITOR": 3,
    "MANAGER": 4,
}

_REQUEST_ID_RE = re.compile(r"^acc_\d{8}T\d{6}(?:\d{6})?Z_[0-9a-f]{12}$")
_QMS_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_UID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SHANGHAI_TZ = timezone(timedelta(hours=8))


@dataclass
class AccessConfigPaths:
    state_dir: Path
    permissions_file: Path
    printer_routing_file: Path
    ickey_map_file: Path
    chat_groups_file: Path
    lan_shares_file: Path
    workspaces_file: Path
    qms_iqc_pilot_file: Path
    erp_map_file: Path = Path(DEFAULT_ERP_WECOM_MAP)
    qms_map_file: Path = Path(DEFAULT_QMS_WECOM_MAP)


@dataclass
class AccessDeps:
    """Injectable external dependencies for deterministic unit testing."""

    paths: AccessConfigPaths | None = None
    dws_runner: oa_voucher.DwsRunner | None = None
    get_access_token: Callable[[], str] | None = None
    create_oa_instance: Callable[[str, int, str, list[dict[str, str]]], str] | None = None
    get_oa_instance_detail: Callable[[str], dict[str, Any]] | None = None
    lookup_user_dept_id: Callable[[str], int] | None = None
    send_dm_notification: Callable[[str, str], bool] | None = None
    now_utc: Callable[[], datetime] | None = None


def _env_path(key: str, default: str) -> Path:
    val = (os.environ.get(key) or "").strip()
    return Path(val) if val else Path(default)


def _first_env_path(keys: tuple[str, ...], default: Path) -> Path:
    for key in keys:
        val = (os.environ.get(key) or "").strip()
        if val:
            return Path(val)
    return default


def resolve_paths(deps: AccessDeps | None = None) -> AccessConfigPaths:
    if deps is not None and deps.paths is not None:
        return deps.paths
    printer_file = _first_env_path(
        ("PULSAR_PRINTER_ROUTING_CONFIG", "NUVO_PRINTER_ROUTING_CONFIG", "NUVO_PRINTER_ROUTE_CONFIG"),
        Path(DEFAULT_PRINTER_ROUTING_CONFIG),
    )
    ickey_file = _first_env_path(
        ("NUVO_ICKEY_WECOM_MAP", "DWS_ICKEY_WECOM_MAP"),
        Path(DEFAULT_ICKEY_WECOM_MAP),
    )
    erp_root = (os.environ.get("NUVO_ERP_ROOT") or "").strip()
    erp_default = Path(erp_root) / "erp-wecom-map.json" if erp_root else Path(DEFAULT_ERP_WECOM_MAP)
    erp_map_file = _first_env_path(("NUVO_ERP_WECOM_MAP", "DWS_ERP_WECOM_MAP"), erp_default)
    qms_root = (os.environ.get("NUVO_QMS_ROOT") or "").strip()
    qms_default = Path(qms_root) / "qms-wecom-map.json" if qms_root else Path(DEFAULT_QMS_WECOM_MAP)
    qms_map_file = _first_env_path(("NUVO_QMS_WECOM_MAP", "DWS_QMS_WECOM_MAP", "QMS_WECOM_MAP"), qms_default)
    return AccessConfigPaths(
        state_dir=_env_path("NUVO_ACCESS_STATE_DIR", DEFAULT_STATE_DIR),
        permissions_file=_env_path("NUVO_PERMISSIONS_FILE", DEFAULT_PERMISSIONS_FILE),
        printer_routing_file=printer_file,
        ickey_map_file=ickey_file,
        chat_groups_file=_env_path("NUVO_CHAT_GROUPS_CONFIG", DEFAULT_CHAT_GROUPS_CONFIG),
        lan_shares_file=_env_path("NUVO_LAN_SHARES_CONFIG", DEFAULT_LAN_SHARES_CONFIG),
        workspaces_file=_env_path("NUVO_WORKSPACES_CONFIG", DEFAULT_WORKSPACES_CONFIG),
        qms_iqc_pilot_file=_env_path("NUVO_QMS_IQC_PILOT_FILE", DEFAULT_QMS_IQC_PILOT_FILE),
        erp_map_file=erp_map_file,
        qms_map_file=qms_map_file,
    )


def _extract_perm_erp_accounts(perms: dict[str, Any] | None, pkey: str) -> Any:
    if not isinstance(perms, dict) or not pkey:
        return None
    identities = perms.get("identities")
    if not isinstance(identities, dict):
        return None
    entry = identities.get(pkey)
    if not isinstance(entry, dict):
        return None
    accounts = entry.get("accounts")
    if not isinstance(accounts, dict):
        return None
    return accounts.get("erp")


def _has_valid_perm_erp_account(erp_acc: Any) -> bool:
    if isinstance(erp_acc, str):
        s = erp_acc.strip()
        return bool(s) and s.lower() != "ask"
    if isinstance(erp_acc, dict):
        for val in erp_acc.values():
            if isinstance(val, str):
                s = val.strip()
                if s and s.lower() != "ask":
                    return True
    return False


def _check_backend_account_binding(
    role: str,
    uid: str,
    paths: AccessConfigPaths,
    *,
    perm_erp_accounts: Any = None,
) -> dict[str, Any]:
    """Read-only check whether `uid` has an active backend operator binding for `erp_reader`/`qms_reader`.

    Aligns key precedence and validity rules with `adapters/erp/erp_query.py` and
    `services/kustom_qms/qmsquery/qms_query.py`, while conservatively treating
    `pending`/`disabled` entries as unbound.
    """
    if role == "erp_reader":
        map_path = paths.erp_map_file
    elif role == "qms_reader":
        map_path = paths.qms_map_file
    else:
        return {"checked": False, "bound": None}

    try:
        cfg = _read_json_optional(map_path)
    except AdapterError as exc:
        return {"checked": False, "bound": None, "error": str(exc)}

    by_id = cfg.get("by_wecom_id") if isinstance(cfg, dict) else None

    if role == "erp_reader":
        found_in_map = False
        ent: Any = None
        if isinstance(by_id, dict):
            # Align with adapters/erp/erp_query.py: `dws:{uid}` takes precedence over bare `{uid}`, stop on first key hit.
            for key in (f"dws:{uid}", uid):
                if key in by_id:
                    found_in_map = True
                    ent = by_id[key]
                    break
        if not found_in_map:
            if _has_valid_perm_erp_account(perm_erp_accounts):
                return {"checked": True, "bound": True}
            if not isinstance(by_id, dict):
                return {"checked": False, "bound": None}
            return {"checked": True, "bound": False}
        if not isinstance(ent, dict) or ent.get("pending") or ent.get("disabled"):
            return {"checked": True, "bound": False}
        raw_bh = ent.get("bh")
        if isinstance(raw_bh, str) and raw_bh.strip() and raw_bh.strip().lower() != "ask":
            return {"checked": True, "bound": True}
        return {"checked": True, "bound": False}

    # role == "qms_reader"
    if not isinstance(by_id, dict):
        return {"checked": False, "bound": None}
    # Align with adapters/qms/qms_query_adapter.py & qms_query.py: QMS looks up bare `{uid}` only.
    ent = by_id.get(uid)
    if not isinstance(ent, dict) or ent.get("pending") or ent.get("disabled") or ent.get("yxq") == "ask":
        return {"checked": True, "bound": False}
    acc = ent.get("accounts")
    if isinstance(acc, dict):
        bound_dbs = [db for db in ("nuvo", "kustom") if isinstance(acc.get(db), str) and acc[db].strip()]
        return {"checked": True, "bound": bool(bound_dbs), "bound_dbs": bound_dbs}
    if isinstance(acc, str):
        return {"checked": True, "bound": bool(acc.strip())}
    raw_name = ent.get("name")
    legacy_ok = isinstance(raw_name, str) and bool(raw_name.strip())
    return {"checked": True, "bound": legacy_ok, "bound_dbs": ["kustom"] if legacy_ok else []}


def _unbound_role_message(role: str, *, changed: bool) -> str:
    sys_label = _BACKEND_ROLE_LABELS.get(role, role)
    prefix = f"已为你开通网关侧「{role}」角色" if changed else f"你已拥有网关侧「{role}」角色"
    return (
        f"{prefix}，但你尚未绑定本人 {sys_label} 操作员账号，暂时不能直接查询。"
        f"这不是权限同步故障，请勿上报故障单；请向管理员提供本人在 {sys_label} 的登录账号，核实绑定后再查。"
    )


def _to_workflow_deps(deps: AccessDeps | None) -> oatwf.WorkflowDeps:
    if deps is None:
        return oatwf.WorkflowDeps()
    return oatwf.WorkflowDeps(
        dws_runner=deps.dws_runner,
        get_access_token=deps.get_access_token,
        create_oa_instance=deps.create_oa_instance,
        get_oa_instance_detail=deps.get_oa_instance_detail,
        lookup_user_dept_id=deps.lookup_user_dept_id,
        send_dm_notification=deps.send_dm_notification,
    )


def _now_dt(deps: AccessDeps | None = None) -> datetime:
    if deps is not None and deps.now_utc is not None:
        dt = deps.now_utc()
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return datetime.now(UTC)


def _now_iso(deps: AccessDeps | None = None) -> str:
    return _now_dt(deps).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_shanghai(deps: AccessDeps | None = None) -> str:
    return _now_dt(deps).astimezone(_SHANGHAI_TZ).strftime("%Y-%m-%d")


def _approval_process_code() -> str:
    return oatwf._approval_process_code()


def _admin_uids() -> frozenset[str]:
    return oatwf._admin_uids()


def requests_dir(state_dir: Path) -> Path:
    return state_dir / "requests"


def audit_log_path(state_dir: Path) -> Path:
    return state_dir / "audit.jsonl"


def ops_lock_path(state_dir: Path) -> Path:
    return state_dir / ".access-ops.lock"


def request_file_path(state_dir: Path, request_id: str) -> Path:
    if not _REQUEST_ID_RE.fullmatch(request_id):
        raise AdapterError("INVALID_REQUEST_ID", f"非法申请编号：{request_id!r}")
    return requests_dir(state_dir) / f"{request_id}.json"


def _config_lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


def _read_json_optional(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return oatwf._read_json_file(path)


def _read_json_required(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise AdapterError("CONFIG_MISSING", f"{label}配置文件不存在：{path.name}")
    return oatwf._read_json_file(path)


def _write_json_under_lock(path: Path, data: dict[str, Any]) -> None:
    oatwf._assert_not_symlink(path, path.name)
    atomic_write_json(path, data)


def _clean_single_line(raw: Any, *, max_len: int = 200) -> str:
    s = str(raw or "").replace("\r", " ").replace("\n", " ").strip()
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s)
    return s[:max_len]


def _extract_caller(caller: dict[str, Any]) -> tuple[str, str, str]:
    """Return `(bare_uid, display_name, principal)` strictly scoped to DingTalk (`dws`)."""
    raw_cid = str(caller.get("contact_id") or caller.get("sender_id") or "").strip()
    if ":" in raw_cid:
        prefix, bare_uid = raw_cid.split(":", 1)
        if prefix.strip().lower() != "dws":
            raise AdapterError(
                "CHANNEL_MISMATCH",
                f"仅支持钉钉（dws）渠道身份操作权限自助服务，拒绝跨渠道前缀：{prefix!r}。",
            )
        bare_uid = bare_uid.strip()
    else:
        raw_ch = str(caller.get("channel") or "").strip().lower()
        if raw_ch and raw_ch not in ("dws", "dingtalk"):
            raise AdapterError(
                "CHANNEL_MISMATCH",
                f"仅支持钉钉（dws）渠道身份操作权限自助服务，拒绝渠道：{raw_ch!r}。",
            )
        bare_uid = raw_cid
    if not bare_uid or not _UID_RE.fullmatch(bare_uid):
        raise AdapterError("CALLER_ID_MISSING", "无法识别当前发件人钉钉 userId，拒绝操作。")
    principal = str(caller.get("principal") or "").strip()
    display_name = _clean_single_line(
        caller.get("contact_name") or caller.get("display_name") or caller.get("name") or "",
        max_len=64,
    )
    return bare_uid, display_name, principal


def _is_redline_token(value: str) -> bool:
    s = str(value or "").strip()
    if not s:
        return False
    low = s.casefold()
    return low in REDLINE_TARGETS_LOWER or (
        low.startswith("role:") and low[5:].strip() in REDLINE_TARGETS_LOWER
    )


def _ensure_not_redline(target: str, extra_tokens: tuple[str, ...] = ()) -> None:
    for tok in (target, *extra_tokens):
        if _is_redline_token(tok):
            raise AdapterError(
                "REDLINE_FORBIDDEN",
                f"目标「{tok}」属于系统高危/管理员红线权限，禁止通过自助或 OA 自助申请开通（不影响已有权限）。",
            )


def _lookup_user_profile_from_workspaces(ws_cfg: dict[str, Any] | None, uid: str) -> tuple[str, str]:
    """Best-effort `(name, dept_name)` lookup from `workspaces.json['departments']`."""
    if not isinstance(ws_cfg, dict):
        return "", ""
    depts = ws_cfg.get("departments")
    if not isinstance(depts, dict):
        return "", ""
    found_name = ""
    dept_names: list[str] = []
    for dinfo in depts.values():
        if not isinstance(dinfo, dict):
            continue
        members = dinfo.get("members")
        if isinstance(members, dict) and uid in members:
            dname = _clean_single_line(dinfo.get("name") or "", max_len=40)
            if dname and dname not in dept_names:
                dept_names.append(dname)
            mname = _clean_single_line(members.get(uid) or "", max_len=40)
            if mname and not found_name:
                found_name = mname
    return found_name, "/".join(dept_names[:2])


def _canonical_spec_bytes(spec: dict[str, Any]) -> bytes:
    return json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _compute_payload_sha256(spec: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_spec_bytes(spec)).hexdigest()


def _append_audit(state_dir: Path, entry: dict[str, Any]) -> None:
    append_audit_jsonl(audit_log_path(state_dir), entry)


# ---------------------------------------------------------------------------
# Identity / ACL inspection helpers (pure, side-effect free)
# ---------------------------------------------------------------------------


def _identity_ids(entry: Any) -> list[str]:
    """Return all identity strings matching `PolicyEngine._parse_identities_section` (`ids` + `identities`)."""
    if isinstance(entry, dict):
        out: list[str] = []
        for field in ("ids", "identities"):
            raw = entry.get(field)
            if isinstance(raw, list):
                out.extend(str(x).strip() for x in raw if str(x).strip())
        return out
    if isinstance(entry, list):
        return [str(x).strip() for x in entry if str(x).strip()]
    return []


def _find_identity_for_uid(perms: dict[str, Any], uid: str) -> tuple[str | None, list[str]]:
    """Find the unique identity matching `dws:<uid>`; fail closed on duplicate mappings."""
    target_id = f"dws:{uid}"
    identities = perms.get("identities")
    if not isinstance(identities, dict):
        return None, []
    matches: list[tuple[str, list[str]]] = []
    for pkey, entry in identities.items():
        if target_id in _identity_ids(entry):
            if isinstance(entry, dict):
                raw_roles = entry.get("roles")
                roles = [str(r).strip() for r in raw_roles if str(r).strip()] if isinstance(raw_roles, list) else []
                matches.append((str(pkey), roles))
            else:
                matches.append((str(pkey), []))
    if len(matches) > 1:
        keys = ", ".join(k for k, _ in matches)
        raise AdapterError(
            "STATE_CORRUPT",
            f"permissions.json 中 {target_id} 同时绑定了多个身份（{keys}），拒绝修改以免覆盖现有权限。",
        )
    return matches[0] if matches else (None, [])


def _resolve_printer_entry(pr_cfg: dict[str, Any], query: str) -> tuple[str, dict[str, Any]]:
    """Resolve canonical printer key & meta dict strictly against registered `printers`."""
    raw_q = str(query or "").strip()
    if not raw_q:
        raise AdapterError("INVALID_TARGET", "请提供目标打印机名称或别名。")
    printers = pr_cfg.get("printers")
    if not isinstance(printers, dict) or not printers:
        raise AdapterError("CONFIG_MISSING", "打印机路由配置中未登记任何打印机。")
    if raw_q in printers and isinstance(printers[raw_q], dict):
        return raw_q, printers[raw_q]
    low = raw_q.casefold()
    for name, meta in printers.items():
        if not isinstance(meta, dict):
            continue
        if str(name).casefold() == low:
            return str(name), meta
    for name, meta in printers.items():
        if not isinstance(meta, dict):
            continue
        label = str(meta.get("label") or "").strip()
        if label and label.casefold() == low:
            return str(name), meta
        aliases = meta.get("aliases")
        if isinstance(aliases, list):
            for alias in aliases:
                if str(alias or "").strip().casefold() == low:
                    return str(name), meta
    known = [
        f"{meta.get('label') or name}（{name}）"
        for name, meta in printers.items()
        if isinstance(meta, dict)
    ]
    raise AdapterError(
        "INVALID_TARGET",
        f"未登记的打印机：{raw_q!r}。可选打印机：{'；'.join(known[:8])}",
    )


def _printer_caller_allowed(meta: dict[str, Any], uid: str) -> bool:
    allowed = meta.get("allowed_contact_ids")
    if allowed is None:
        return True
    if not isinstance(allowed, list):
        return False
    return f"dws:{uid}" in {str(x).strip() for x in allowed if str(x).strip()}


def _user_dept_ids(ws_cfg: dict[str, Any] | None, uid: str) -> set[str]:
    out: set[str] = set()
    if not isinstance(ws_cfg, dict):
        return out
    depts = ws_cfg.get("departments")
    if not isinstance(depts, dict):
        return out
    for did, dinfo in depts.items():
        if not isinstance(dinfo, dict):
            continue
        members = dinfo.get("members")
        if isinstance(members, dict) and uid in members:
            out.add(str(did).strip())
    return out


def _workspace_user_role(ws_cfg: dict[str, Any], space_cfg: dict[str, Any], uid: str) -> str:
    dept_ids = _user_dept_ids(ws_cfg, uid)
    best = "NONE"
    for m in space_cfg.get("members") or ():
        if not isinstance(m, dict):
            continue
        mtype = str(m.get("type") or "").strip().upper()
        mid = str(m.get("id") or "").strip()
        role = str(m.get("role") or m.get("roleId") or "").strip().upper()
        if role not in WORKSPACE_ROLE_ORDER:
            continue
        matched = (mtype == "USER" and mid == uid) or (mtype == "DEPT" and mid in dept_ids)
        if matched and WORKSPACE_ROLE_ORDER[role] > WORKSPACE_ROLE_ORDER[best]:
            best = role
    return best


def _lookup_ickey_entry(by_id: dict[str, Any], uid: str) -> tuple[str | None, dict[str, Any] | None]:
    """Match `ickey_adapter._lookup_map_entry`: check `dws:<uid>` first, then bare `<uid>`."""
    for key in (f"dws:{uid}", uid):
        val = by_id.get(key)
        if isinstance(val, dict):
            return key, val
    return None, None


def _share_user_allowed(share_cfg: dict[str, Any], uid: str) -> bool:
    candidates = (uid, f"dws:{uid}", f"dingtalk:{uid}")
    for field in ("allow_users", "dept_users"):
        raw = share_cfg.get(field)
        if isinstance(raw, dict) and any(c in raw for c in candidates):
            return True
        if isinstance(raw, list) and any(c in raw for c in candidates):
            return True
    return False


def _load_departments_cfg(cg_cfg: dict[str, Any], ws_cfg: dict[str, Any] | None) -> dict[str, Any] | None:
    dept_file = str(cg_cfg.get("departments_file") or "").strip()
    if dept_file:
        dp = Path(dept_file)
        if dp.is_file():
            loaded = _read_json_optional(dp)
            if isinstance(loaded, dict):
                return loaded
    return ws_cfg


def _group_user_allowed(grp_cfg: dict[str, Any], cg_cfg: dict[str, Any], ws_cfg: dict[str, Any] | None, uid: str) -> bool:
    if grp_cfg.get("allow_all") is True:
        return True
    allow_users = grp_cfg.get("allow_users")
    if isinstance(allow_users, list) and (uid in allow_users or f"dws:{uid}" in allow_users):
        return True
    allow_depts = grp_cfg.get("allow_depts")
    if isinstance(allow_depts, list) and allow_depts:
        udepts = _user_dept_ids(_load_departments_cfg(cg_cfg, ws_cfg), uid)
        for d in allow_depts:
            did = str(d.get("id") if isinstance(d, dict) else d).strip()
            if did and did in udepts:
                return True
    return False


def _iter_requests(state_dir: Path) -> list[dict[str, Any]]:
    rdir = requests_dir(state_dir)
    if not rdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(rdir.iterdir(), key=lambda x: x.name, reverse=True):
        if p.name.startswith(".") or p.suffix.lower() != ".json":
            continue
        if not p.is_file():
            continue
        try:
            obj = oatwf._read_json_file(p)
        except AdapterError:
            continue
        if isinstance(obj.get("spec"), dict):
            out.append(obj)
    return out


# ---------------------------------------------------------------------------
# Atomic config mutation helpers (purely incremental, never shrink existing ACLs)
# ---------------------------------------------------------------------------


def apply_role_grant(perms_path: Path, uid: str, role: str) -> dict[str, Any]:
    """Append `role` to caller's identity in `permissions.json` without altering other entries."""
    with file_lock(_config_lock_path(perms_path)):
        perms = _read_json_required(perms_path, "permissions.json")
        identities = perms.get("identities")
        if not isinstance(identities, dict):
            raise AdapterError("STATE_CORRUPT", "permissions.json 缺少有效的 identities 对象。")
        pkey, existing_roles = _find_identity_for_uid(perms, uid)
        if pkey is None:
            new_key = f"DWS_{re.sub(r'[^A-Za-z0-9_]', '_', uid)}"
            if new_key in identities:
                new_key = f"{new_key}_{hashlib.sha256(uid.encode('utf-8')).hexdigest()[:6]}"
            identities[new_key] = {
                "ids": [f"dws:{uid}"],
                "accounts": {},
                "roles": [role],
            }
            _write_json_under_lock(perms_path, perms)
            return {"changed": True, "principal": new_key, "roles": [role]}
        if role in existing_roles:
            return {"changed": False, "already_granted": True, "principal": pkey, "roles": existing_roles}
        entry = identities[pkey]
        if isinstance(entry, dict):
            new_roles = [*existing_roles, role]
            updated = dict(entry)
            updated["roles"] = new_roles
            identities[pkey] = updated
        elif isinstance(entry, list):
            new_roles = [role]
            identities[pkey] = {
                "ids": list(entry),
                "accounts": {},
                "roles": new_roles,
            }
        else:
            raise AdapterError("STATE_CORRUPT", f"permissions.json identities[{pkey}] 格式异常。")
        _write_json_under_lock(perms_path, perms)
        return {"changed": True, "principal": pkey, "roles": new_roles}


def apply_printer_default(pr_path: Path, uid: str, printer_key: str) -> dict[str, Any]:
    with file_lock(_config_lock_path(pr_path)):
        pr_cfg = _read_json_required(pr_path, "printer-routing.json")
        resolved, meta = _resolve_printer_entry(pr_cfg, printer_key)
        if not _printer_caller_allowed(meta, uid):
            raise AdapterError(
                "APPROVAL_REQUIRED",
                f"打印机「{meta.get('label') or resolved}」属于受限白名单打印机，请改用 access_oa_request(kind=\"printer_access\") 发起 OA 审批。",
            )
        by_cid = pr_cfg.setdefault("by_contact_id", {})
        if not isinstance(by_cid, dict):
            raise AdapterError("STATE_CORRUPT", "printer-routing.json by_contact_id 不是对象。")
        cid = f"dws:{uid}"
        prev = str(by_cid.get(cid) or "")
        if prev == resolved:
            return {"changed": False, "already_granted": True, "printer": resolved, "label": meta.get("label") or resolved}
        by_cid[cid] = resolved
        _write_json_under_lock(pr_path, pr_cfg)
        return {
            "changed": True,
            "previous_printer": prev,
            "printer": resolved,
            "label": str(meta.get("label") or resolved),
        }


def apply_printer_access(pr_path: Path, uid: str, printer_key: str) -> dict[str, Any]:
    with file_lock(_config_lock_path(pr_path)):
        pr_cfg = _read_json_required(pr_path, "printer-routing.json")
        resolved, meta = _resolve_printer_entry(pr_cfg, printer_key)
        cid = f"dws:{uid}"
        changed = False
        allowed = meta.get("allowed_contact_ids")
        if allowed is not None and not isinstance(allowed, list):
            raise AdapterError("STATE_CORRUPT", f"printer-routing.json printers[{resolved}].allowed_contact_ids 格式异常。")
        if isinstance(allowed, list):
            if cid not in {str(x).strip() for x in allowed if str(x).strip()}:
                allowed.append(cid)
                changed = True
        by_cid = pr_cfg.setdefault("by_contact_id", {})
        if not isinstance(by_cid, dict):
            raise AdapterError("STATE_CORRUPT", "printer-routing.json by_contact_id 不是对象。")
        if by_cid.get(cid) != resolved:
            by_cid[cid] = resolved
            changed = True
        if changed:
            _write_json_under_lock(pr_path, pr_cfg)
        return {"changed": changed, "printer": resolved, "label": str(meta.get("label") or resolved)}


def apply_ickey_grant(
    ickey_path: Path,
    uid: str,
    *,
    name: str,
    dept: str,
    added_at: str,
    note: str = "钉钉自助开通云汉芯城查询",
) -> dict[str, Any]:
    with file_lock(_config_lock_path(ickey_path)):
        data = _read_json_required(ickey_path, "ickey-wecom-map.json")
        by_id = data.get("by_wecom_id")
        if not isinstance(by_id, dict):
            raise AdapterError("STATE_CORRUPT", "ickey-wecom-map.json 缺少 by_wecom_id 对象。")
        _, existing = _lookup_ickey_entry(by_id, uid)
        if existing is not None:
            if bool(existing.get("disabled")):
                raise AdapterError(
                    "MANUALLY_DISABLED",
                    "你的云汉芯城查询权限已被管理员手动停用，不能自助解禁，请联系管理员。",
                )
            return {"changed": False, "already_granted": True, "entry": existing}
        entry = {
            "name": name or uid,
            "dept": dept or "待补充",
            "added_by": "self_service",
            "added_at": added_at,
            "note": _clean_single_line(note, max_len=160),
        }
        by_id[uid] = entry
        _write_json_under_lock(ickey_path, data)
        return {"changed": True, "entry": entry}


def apply_lan_share_grant(shares_path: Path, uid: str, share_key: str, *, name: str) -> dict[str, Any]:
    with file_lock(_config_lock_path(shares_path)):
        cfg = _read_json_required(shares_path, "lan-shares.json")
        shares = cfg.get("shares")
        if not isinstance(shares, dict) or share_key not in shares or not isinstance(shares[share_key], dict):
            raise AdapterError("INVALID_TARGET", f"网上邻居共享目录不存在：{share_key!r}")
        sc = shares[share_key]
        if sc.get("enabled") is False:
            raise AdapterError("INVALID_TARGET", f"共享目录「{share_key}」已停用。")
        allow_users = sc.get("allow_users")
        if allow_users is None:
            allow_users = {}
            sc["allow_users"] = allow_users
        if isinstance(allow_users, dict):
            if uid in allow_users or f"dws:{uid}" in allow_users:
                return {"changed": False, "already_granted": True, "share": share_key}
            allow_users[uid] = name or uid
        elif isinstance(allow_users, list):
            if uid in allow_users or f"dws:{uid}" in allow_users:
                return {"changed": False, "already_granted": True, "share": share_key}
            allow_users.append(uid)
        else:
            raise AdapterError("STATE_CORRUPT", f"lan-shares.json shares[{share_key}].allow_users 格式异常。")
        _write_json_under_lock(shares_path, cfg)
        return {"changed": True, "share": share_key, "name": str(sc.get("name") or share_key)}


def apply_chat_group_grant(groups_path: Path, uid: str, group_key: str) -> dict[str, Any]:
    with file_lock(_config_lock_path(groups_path)):
        cfg = _read_json_required(groups_path, "chat-groups.json")
        groups = cfg.get("groups")
        if not isinstance(groups, dict) or group_key not in groups or not isinstance(groups[group_key], dict):
            raise AdapterError("INVALID_TARGET", f"业务群配置不存在：{group_key!r}")
        gc = groups[group_key]
        if gc.get("enabled") is False:
            raise AdapterError("INVALID_TARGET", f"业务群「{group_key}」已停用。")
        allow_users = gc.get("allow_users")
        if allow_users is None:
            allow_users = []
            gc["allow_users"] = allow_users
        if isinstance(allow_users, list):
            if uid in allow_users or f"dws:{uid}" in allow_users:
                return {"changed": False, "already_granted": True, "group": group_key}
            allow_users.append(uid)
        else:
            raise AdapterError("STATE_CORRUPT", f"chat-groups.json groups[{group_key}].allow_users 格式异常。")
        _write_json_under_lock(groups_path, cfg)
        return {"changed": True, "group": group_key, "name": str(gc.get("name") or group_key)}


def apply_workspace_config_grant(
    ws_path: Path,
    uid: str,
    space_key: str,
    *,
    name: str,
    role: str,
) -> dict[str, Any]:
    """Add or upgrade USER membership in `workspaces.json`; never downgrades higher USER/DEPT role."""
    role_u = role.strip().upper()
    if role_u not in YELLOW_WORKSPACE_ROLES:
        raise AdapterError("REDLINE_FORBIDDEN", f"不允许自助申请知识库角色：{role!r}")
    with file_lock(_config_lock_path(ws_path)):
        cfg = _read_json_required(ws_path, "workspaces.json")
        spaces = cfg.get("spaces")
        if not isinstance(spaces, dict) or space_key not in spaces or not isinstance(spaces[space_key], dict):
            raise AdapterError("INVALID_TARGET", f"知识库空间不存在：{space_key!r}")
        sc = spaces[space_key]
        workspace_id = str(sc.get("workspace_id") or "").strip()
        if not workspace_id:
            raise AdapterError("WORKSPACE_ID_MISSING", f"知识库空间「{space_key}」缺少 workspace_id。")
        members = sc.get("members")
        if members is None:
            members = []
            sc["members"] = members
        if not isinstance(members, list):
            raise AdapterError("STATE_CORRUPT", f"workspaces.json spaces[{space_key}].members 格式异常。")
        effective_before = _workspace_user_role(cfg, sc, uid)
        target_role = (
            role_u
            if WORKSPACE_ROLE_ORDER.get(effective_before, 0) < WORKSPACE_ROLE_ORDER[role_u]
            else effective_before
        )
        changed = False
        existing_idx: int | None = None
        existing_user_role = "NONE"
        for idx, m in enumerate(members):
            if (
                isinstance(m, dict)
                and str(m.get("type") or "").strip().upper() == "USER"
                and str(m.get("id") or "").strip() == uid
            ):
                existing_idx = idx
                existing_user_role = str(m.get("role") or m.get("roleId") or "NONE").strip().upper()
                break
        if WORKSPACE_ROLE_ORDER.get(effective_before, 0) < WORKSPACE_ROLE_ORDER[role_u]:
            if existing_idx is not None:
                if WORKSPACE_ROLE_ORDER.get(existing_user_role, 0) < WORKSPACE_ROLE_ORDER[role_u]:
                    updated = dict(members[existing_idx])
                    updated["role"] = role_u
                    if name and not updated.get("name"):
                        updated["name"] = name
                    members[existing_idx] = updated
                    changed = True
            else:
                members.append({"id": uid, "name": name or uid, "role": role_u, "type": "USER"})
                changed = True
        if changed:
            _write_json_under_lock(ws_path, cfg)
        return {
            "changed": changed,
            "space": space_key,
            "name": str(sc.get("name") or space_key),
            "workspace_id": workspace_id,
            "corp_id": str(cfg.get("corp_id") or "").strip(),
            "profile": str(cfg.get("profile") or "").strip(),
            "role": target_role,
        }


def _dws_wiki_response_error(parsed: Any) -> str | None:
    if not isinstance(parsed, dict):
        return "WIKI_MEMBER_ADD_BAD_PAYLOAD"
    if parsed.get("ok") is False or parsed.get("success") is False:
        return str(parsed.get("error") or parsed.get("message") or "ok/success=false")
    err = parsed.get("error")
    if err:
        return str(err)
    errcode = parsed.get("errcode")
    if errcode not in (None, 0, "0"):
        return f"errcode={errcode} {parsed.get('errmsg') or parsed.get('message') or ''}".strip()
    for container in (parsed, parsed.get("result"), parsed.get("data")):
        if not isinstance(container, dict):
            continue
        for fkey in ("failedMembers", "failed", "failures"):
            failed = container.get(fkey)
            if isinstance(failed, list) and failed:
                return f"{fkey}: {json.dumps(failed[:3], ensure_ascii=False)}"
    return None


def sync_dingtalk_wiki_member(
    *,
    workspace_id: str,
    corp_id: str,
    profile: str,
    uid: str,
    role: str,
    runner: oa_voucher.DwsRunner,
) -> dict[str, Any]:
    """Call `dws wiki member add` to mirror approved WikiSpace membership in DingTalk."""
    if not workspace_id:
        return {"ok": False, "error": "WORKSPACE_ID_MISSING"}
    self_uid = profile.split(":", 1)[1].strip() if ":" in profile else ""
    if self_uid and uid == self_uid:
        return {"ok": True, "skipped": "profile_self_uid"}
    entry: dict[str, str] = {"type": "USER", "id": uid, "roleId": role}
    if corp_id:
        entry["corpId"] = corp_id
    cmd = [
        oa_voucher._dws_bin(),
        "wiki",
        "member",
        "add",
        f"--workspace={workspace_id}",
        f"--members={json.dumps([entry], ensure_ascii=False, separators=(',', ':'))}",
        "--format",
        "json",
    ]
    if profile:
        cmd.append(f"--profile={profile}")
    try:
        rc, out, err = runner(cmd, 30.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": oatwf._redact_text(str(exc))}
    if rc != 0:
        return {"ok": False, "error": oatwf._redact_text(err or out or f"exit {rc}")}
    try:
        parsed = json.loads(out or "")
    except json.JSONDecodeError:
        return {"ok": False, "error": "WIKI_MEMBER_ADD_BAD_JSON"}
    resp_err = _dws_wiki_response_error(parsed)
    if resp_err:
        return {"ok": False, "error": oatwf._redact_text(resp_err)}
    return {"ok": True}


def _check_qms_iqc_conflicts(
    inspectors: dict[str, Any],
    uid: str,
    *,
    qms_code: str,
    inspector_num: int,
) -> None:
    for other_uid, entry in inspectors.items():
        if str(other_uid) == uid or not isinstance(entry, dict):
            continue
        if str(entry.get("qms_code") or "").strip() == qms_code:
            raise AdapterError(
                "CONFLICT_QMS_CODE",
                f"检验员编码「{qms_code}」已被其他同事绑定，禁止重复绑定。",
            )
        if entry.get("inspector_num") == int(inspector_num):
            raise AdapterError(
                "CONFLICT_INSPECTOR_NUM",
                f"检验员编号「{inspector_num}」已被其他同事绑定，禁止重复绑定。",
            )


def apply_qms_iqc_pilot_grant(
    pilot_path: Path,
    uid: str,
    *,
    ding_name: str,
    qms_name: str,
    qms_code: str,
    inspector_num: int,
) -> dict[str, Any]:
    with file_lock(_config_lock_path(pilot_path)):
        cfg = _read_json_required(pilot_path, "qms-iqc-pilot.json")
        inspectors = cfg.setdefault("pilot_inspectors", {})
        if not isinstance(inspectors, dict):
            raise AdapterError("STATE_CORRUPT", "qms-iqc-pilot.json pilot_inspectors 不是对象。")
        _check_qms_iqc_conflicts(inspectors, uid, qms_code=qms_code, inspector_num=int(inspector_num))
        existing = inspectors.get(uid)
        patch = {
            "ding_name": ding_name or qms_name,
            "qms_name": qms_name,
            "qms_code": qms_code,
            "inspector_num": int(inspector_num),
        }
        merged = {**existing, **patch} if isinstance(existing, dict) else patch
        if existing == merged:
            return {"changed": False, "already_granted": True, "entry": existing}
        inspectors[uid] = merged
        _write_json_under_lock(pilot_path, cfg)
        return {"changed": True, "entry": merged}


# ---------------------------------------------------------------------------
# Tool 1: access_catalog (read-only, DM-only)
# ---------------------------------------------------------------------------


def handle_catalog(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    deps: AccessDeps | None = None,
) -> dict[str, Any]:
    _require_dm(caller, CATALOG_TOOL)
    uid, display_name, principal = _extract_caller(caller)
    paths = resolve_paths(deps)
    status_filter = str(args.get("status") or "").strip().lower()
    all_users = args.get("all_users") is True
    is_admin = oatwf._is_caller_admin(uid, principal)
    if all_users and not is_admin:
        raise AdapterError("ADMIN_REQUIRED", "仅管理员可查看全员权限申请记录。")

    perms = _read_json_optional(paths.permissions_file) or {}
    pr_cfg = _read_json_optional(paths.printer_routing_file) or {}
    ickey_cfg = _read_json_optional(paths.ickey_map_file) or {}
    cg_cfg = _read_json_optional(paths.chat_groups_file) or {}
    ls_cfg = _read_json_optional(paths.lan_shares_file) or {}
    ws_cfg = _read_json_optional(paths.workspaces_file) or {}
    iqc_cfg = _read_json_optional(paths.qms_iqc_pilot_file) or {}

    pkey, my_roles = _find_identity_for_uid(perms, uid)
    ws_name, ws_dept = _lookup_user_profile_from_workspaces(ws_cfg, uid)

    printers_map = pr_cfg.get("printers") if isinstance(pr_cfg.get("printers"), dict) else {}
    by_cid = pr_cfg.get("by_contact_id") if isinstance(pr_cfg.get("by_contact_id"), dict) else {}
    green_printers: list[dict[str, Any]] = []
    yellow_printers: list[dict[str, Any]] = []
    for pname, pmeta in printers_map.items():
        if not isinstance(pmeta, dict):
            continue
        item = {
            "target": str(pname),
            "label": str(pmeta.get("label") or pname),
            "location": str(pmeta.get("location") or ""),
            "aliases": list(pmeta.get("aliases") or [])[:6],
            "allowed_for_me": _printer_caller_allowed(pmeta, uid),
        }
        if item["allowed_for_me"]:
            green_printers.append(item)
        else:
            yellow_printers.append(item)

    ickey_by_id = ickey_cfg.get("by_wecom_id") if isinstance(ickey_cfg.get("by_wecom_id"), dict) else {}
    _, ickey_entry = _lookup_ickey_entry(ickey_by_id, uid)
    ickey_status = (
        "disabled"
        if ickey_entry is not None and bool(ickey_entry.get("disabled"))
        else ("enabled" if ickey_entry is not None else "not_enabled")
    )

    shares_catalog: list[dict[str, Any]] = []
    for sk, sc in (ls_cfg.get("shares") or {}).items():
        if not isinstance(sc, dict) or sc.get("enabled") is False:
            continue
        shares_catalog.append(
            {
                "target": str(sk),
                "name": str(sc.get("name") or sk),
                "already_allowed": _share_user_allowed(sc, uid),
            }
        )

    groups_catalog: list[dict[str, Any]] = []
    for gk, gc in (cg_cfg.get("groups") or {}).items():
        if not isinstance(gc, dict) or gc.get("enabled") is False:
            continue
        groups_catalog.append(
            {
                "target": str(gk),
                "name": str(gc.get("name") or gk),
                "already_allowed": _group_user_allowed(gc, cg_cfg, ws_cfg, uid),
            }
        )

    spaces_catalog: list[dict[str, Any]] = []
    for spk, spc in (ws_cfg.get("spaces") or {}).items():
        if not isinstance(spc, dict):
            continue
        spaces_catalog.append(
            {
                "target": str(spk),
                "name": str(spc.get("name") or spk),
                "my_role": _workspace_user_role(ws_cfg, spc, uid),
                "allowed_request_roles": list(YELLOW_WORKSPACE_ROLES),
            }
        )

    reqs: list[dict[str, Any]] = []
    for rec in _iter_requests(paths.state_dir):
        spec = rec.get("spec") or {}
        if not all_users and str(spec.get("caller_uid") or "") != uid:
            continue
        st = str(rec.get("status") or "").strip().lower()
        if status_filter and st != status_filter:
            continue
        reqs.append(
            {
                "request_id": rec.get("request_id"),
                "status": rec.get("status"),
                "kind": spec.get("kind"),
                "target": spec.get("target"),
                "target_label": spec.get("target_label") or spec.get("target"),
                "caller_uid": spec.get("caller_uid"),
                "caller_name": spec.get("caller_name"),
                "reason": spec.get("reason"),
                "oa_proc_inst_id": rec.get("oa_proc_inst_id"),
                "created_at": rec.get("created_at"),
                "updated_at": rec.get("updated_at"),
                "wiki_synced": rec.get("wiki_synced"),
                "reject_reason": rec.get("reject_reason") or "",
            }
        )

    iqc_entry = (iqc_cfg.get("pilot_inspectors") or {}).get(uid) if isinstance(iqc_cfg.get("pilot_inspectors"), dict) else None
    perm_erp_accounts = _extract_perm_erp_accounts(perms, pkey)
    green_role_items: list[dict[str, Any]] = []
    for k, v in GREEN_ROLES.items():
        b = _check_backend_account_binding(k, uid, paths, perm_erp_accounts=perm_erp_accounts)
        role_item: dict[str, Any] = {
            "target": k,
            "description": v,
            "already_granted": k in my_roles,
            "account_bound": b["bound"],
        }
        bound_dbs = b.get("bound_dbs")
        if isinstance(bound_dbs, list):
            role_item["bound_dbs"] = bound_dbs
            if len(bound_dbs) == 1:
                role_item["account_binding_note"] = f"当前仅关联 QMS {bound_dbs[0]} 库。"
        if b.get("error"):
            role_item["account_binding_note"] = "后端账号绑定表暂无法读取，请待管理员核查。"
        elif b["checked"] and not b["bound"]:
            sys_label = _BACKEND_ROLE_LABELS.get(k, k)
            role_item["account_binding_note"] = (
                f"尚需绑定本人 {sys_label} 操作员账号，仅开通网关角色无法查询（非权限同步故障）。"
            )
        green_role_items.append(role_item)

    return {
        "ok": True,
        "me": {
            "uid": uid,
            "name": display_name or ws_name or uid,
            "dept": ws_dept,
            "principal": pkey or principal,
            "roles": my_roles,
            "default_printer": str(
                by_cid.get(f"dws:{uid}") or pr_cfg.get("fallback_printer") or pr_cfg.get("default_printer") or ""
            ),
            "ickey_status": ickey_status,
            "qms_iqc_pilot": iqc_entry if isinstance(iqc_entry, dict) else None,
        },
        "green_self_grant": {
            "roles": green_role_items,
            "printers": green_printers,
            "ickey": {"target": "ickey", "status": ickey_status},
        },
        "yellow_oa_request": {
            "process_code": _approval_process_code(),
            "roles": [{"target": k, "description": v, "already_granted": k in my_roles} for k, v in YELLOW_ROLES.items()],
            "lan_shares": shares_catalog,
            "chat_groups": groups_catalog,
            "workspaces": spaces_catalog,
            "restricted_printers": yellow_printers,
            "qms_iqc_pilot": {
                "enabled": isinstance(iqc_entry, dict),
                "required_fields": ["qms_name", "qms_code", "inspector_num"],
            },
        },
        "redline_note": (
            "以下权限禁止通过自助或 OA 自助申请（仅限制新增自助申请，不影响管理员及已有权限）："
            "desktop_control、dws_cli_admin、cross_lane_read、workflow_manage、mail、MANAGER、owner/admin。"
        ),
        "erp_menu_note": "ERP 具体业务菜单权限仍走 erp_perm；OA 凭证套打模板仍走 oa_template_*；新功能需求走 request_approval(kind=\"feature_request\")。",
        "requests": reqs[:30],
    }


def _require_dm(caller: dict[str, Any], tool_name: str) -> None:
    require_dm_only(
        caller,
        message=f"{tool_name} 仅允许在私聊中调用，请转到与罗孚ai助手的私聊窗口办理。",
    )


# ---------------------------------------------------------------------------
# Tool 2: access_self_grant (Green tier — instant, audited, zero OA)
# ---------------------------------------------------------------------------


def handle_self_grant(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    deps: AccessDeps | None = None,
) -> dict[str, Any]:
    _require_dm(caller, SELF_GRANT_TOOL)
    uid, display_name, _ = _extract_caller(caller)
    kind = str(args.get("kind") or "").strip().lower()
    target = str(args.get("target") or "").strip()
    reason = _clean_single_line(args.get("reason") or "", max_len=200)
    if kind not in GREEN_KINDS:
        if kind in YELLOW_KINDS:
            raise AdapterError(
                "APPROVAL_REQUIRED",
                f"「{kind}」属于黄灯审批项，请改用 access_oa_request 发起钉钉 OA 审批（过审后 5 分钟内自动生效）。",
            )
        raise AdapterError("INVALID_KIND", f"不支持的绿灯自助类型：{kind!r}（可选：{', '.join(GREEN_KINDS)}）")
    _ensure_not_redline(target)

    paths = resolve_paths(deps)
    ws_cfg = _read_json_optional(paths.workspaces_file)
    ws_name, ws_dept = _lookup_user_profile_from_workspaces(ws_cfg, uid)
    eff_name = display_name or ws_name or uid
    now_s = _now_iso(deps)

    extra_out: dict[str, Any] = {}
    if kind == "printer_default":
        res = apply_printer_default(paths.printer_routing_file, uid, target)
        eff_target = str(res["printer"])
        msg = (
            f"你的个人默认打印机已切换为「{res['label']}」（立即生效）。"
            if res["changed"]
            else f"你的个人默认打印机已经是「{res['label']}」。"
        )
    elif kind == "ickey":
        res = apply_ickey_grant(
            paths.ickey_map_file,
            uid,
            name=eff_name,
            dept=ws_dept,
            added_at=_today_shanghai(deps),
            note=f"钉钉自助开通云汉芯城查询（{reason}）" if reason else "钉钉自助开通云汉芯城查询",
        )
        eff_target = "ickey"
        msg = "已为你即时开通云汉芯城（ICKey）只读查询权限，现在即可直接查询。" if res["changed"] else "你已在云汉芯城查询白名单中，可直接使用。"
    else:  # kind == "role"
        if target in YELLOW_ROLES:
            raise AdapterError(
                "APPROVAL_REQUIRED",
                f"角色「{target}」属于业务写入/定时权限，需走钉钉 OA 审批；请改用 access_oa_request(kind=\"role\", target={target!r}, reason=...)。",
            )
        if target not in GREEN_ROLES:
            raise AdapterError(
                "INVALID_TARGET",
                f"不支持的绿灯角色：{target!r}（可选：{', '.join(GREEN_ROLES)}）",
            )
        res = apply_role_grant(paths.permissions_file, uid, target)
        eff_target = target
        try:
            perms_now = _read_json_optional(paths.permissions_file)
        except AdapterError:
            perms_now = None
        pkey_now, _ = _find_identity_for_uid(perms_now or {}, uid)
        binding = _check_backend_account_binding(
            target,
            uid,
            paths,
            perm_erp_accounts=_extract_perm_erp_accounts(perms_now, pkey_now),
        )
        sys_label = _BACKEND_ROLE_LABELS.get(target, target)
        if binding.get("error"):
            extra_out = {"account_bound": None, "binding_check_error": binding["error"]}
            prefix = f"已为你开通网关侧「{target}」角色" if res["changed"] else f"你已拥有网关侧「{target}」角色"
            msg = f"{prefix}，但后端绑定表暂无法读取（待管理员核查），确认已绑定本人 {sys_label} 操作员账号后方可查询。"
        elif binding["checked"] and not binding["bound"]:
            extra_out = {"account_bound": False, "requires_account_binding": True}
            msg = _unbound_role_message(target, changed=bool(res["changed"]))
        else:
            bound_val = True if binding["checked"] else None
            extra_out = {"account_bound": bound_val}
            if binding["checked"]:
                extra_out["requires_account_binding"] = False
            bound_dbs = binding.get("bound_dbs")
            if isinstance(bound_dbs, list):
                extra_out["bound_dbs"] = bound_dbs
            if res["changed"]:
                base_msg = f"已为你即时开通「{target}」权限（{GREEN_ROLES[target]}）"
                if bound_val is None:
                    msg = f"{base_msg}（未能校验后端账号绑定表，如未绑定本人 {sys_label} 操作员账号，还需先完成绑定）。"
                elif isinstance(bound_dbs, list) and len(bound_dbs) == 1:
                    msg = f"{base_msg}，当前仅关联 QMS {bound_dbs[0]} 库，下一条消息对已绑库生效。"
                else:
                    msg = f"{base_msg}，下一条消息即刻生效。"
            else:
                if bound_val is None:
                    msg = f"你已拥有「{target}」权限（未能校验后端账号绑定表，如未绑定本人 {sys_label} 操作员账号，还需先完成绑定）。"
                elif isinstance(bound_dbs, list) and len(bound_dbs) == 1:
                    msg = f"你已拥有「{target}」权限，无需重复开通（当前仅关联 QMS {bound_dbs[0]} 库）。"
                else:
                    msg = f"你已拥有「{target}」权限，无需重复开通。"

    if res.get("changed"):
        _append_audit(
            paths.state_dir,
            {
                "event": "self_grant",
                "ts": now_s,
                "caller_uid": uid,
                "caller_name": eff_name,
                "kind": kind,
                "target": eff_target,
                "reason": reason,
                "result": res,
            },
        )
    out: dict[str, Any] = {
        "ok": True,
        "tier": "green",
        "kind": kind,
        "target": eff_target,
        "changed": bool(res.get("changed")),
        "already_granted": bool(res.get("already_granted")),
        "detail": res,
        "message": msg,
    }
    out.update(extra_out)
    return out


# ---------------------------------------------------------------------------
# Tool 3: access_oa_request (Yellow tier — OA approval -> 5-min auto-apply)
# ---------------------------------------------------------------------------


def _validate_and_build_spec(
    args: dict[str, Any],
    *,
    uid: str,
    eff_name: str,
    ws_dept: str,
    paths: AccessConfigPaths,
) -> tuple[dict[str, Any], bool]:
    """Validate a yellow request and return `(spec, already_granted)`."""
    kind = str(args.get("kind") or "").strip().lower()
    target = str(args.get("target") or "").strip()
    reason = _clean_single_line(args.get("reason") or "", max_len=240)
    if kind not in YELLOW_KINDS:
        if kind in ("printer_default", "ickey"):
            raise AdapterError(
                "USE_SELF_GRANT",
                f"「{kind}」属于绿灯自助项，无需 OA 审批，请直接调用 access_self_grant(kind={kind!r}, target={target!r}) 即时开通。",
            )
        raise AdapterError("INVALID_KIND", f"不支持的黄灯申请类型：{kind!r}（可选：{', '.join(YELLOW_KINDS)}）")
    if len(reason) < 4:
        raise AdapterError("REASON_REQUIRED", "请填写不少于 4 个字的业务申请原因。")

    ws_role_raw = str(args.get("workspace_role") or "READER").strip().upper()
    extra_redline = (ws_role_raw,) if kind == "workspace" else ()
    _ensure_not_redline(target, extra_redline)

    extra: dict[str, Any] = {}
    target_label = target
    already = False

    if kind == "role":
        if target in GREEN_ROLES:
            raise AdapterError(
                "USE_SELF_GRANT",
                f"只读角色「{target}」属于绿灯自助项，无需 OA 审批，请直接调用 access_self_grant(kind=\"role\", target={target!r})。",
            )
        if target not in YELLOW_ROLES:
            raise AdapterError("INVALID_TARGET", f"不支持的业务角色：{target!r}（可选：{', '.join(YELLOW_ROLES)}）")
        perms = _read_json_required(paths.permissions_file, "permissions.json")
        _, my_roles = _find_identity_for_uid(perms, uid)
        already = target in my_roles
        target_label = f"{target}（{YELLOW_ROLES[target]}）"

    elif kind == "lan_share":
        ls_cfg = _read_json_required(paths.lan_shares_file, "lan-shares.json")
        shares = ls_cfg.get("shares") if isinstance(ls_cfg.get("shares"), dict) else {}
        sc = shares.get(target)
        if not isinstance(sc, dict) or sc.get("enabled") is False:
            raise AdapterError("INVALID_TARGET", f"网上邻居共享目录不存在或已停用：{target!r}")
        already = _share_user_allowed(sc, uid)
        target_label = str(sc.get("name") or target)

    elif kind == "chat_group":
        cg_cfg = _read_json_required(paths.chat_groups_file, "chat-groups.json")
        ws_cfg = _read_json_optional(paths.workspaces_file)
        groups = cg_cfg.get("groups") if isinstance(cg_cfg.get("groups"), dict) else {}
        gc = groups.get(target)
        if not isinstance(gc, dict) or gc.get("enabled") is False:
            raise AdapterError("INVALID_TARGET", f"业务群配置不存在或已停用：{target!r}")
        already = _group_user_allowed(gc, cg_cfg, ws_cfg, uid)
        target_label = str(gc.get("name") or target)

    elif kind == "workspace":
        if ws_role_raw not in YELLOW_WORKSPACE_ROLES:
            raise AdapterError(
                "INVALID_WORKSPACE_ROLE",
                f"知识库申请角色仅支持 {' / '.join(YELLOW_WORKSPACE_ROLES)}，不支持 {ws_role_raw!r}。",
            )
        ws_cfg = _read_json_required(paths.workspaces_file, "workspaces.json")
        spaces = ws_cfg.get("spaces") if isinstance(ws_cfg.get("spaces"), dict) else {}
        spc = spaces.get(target)
        if not isinstance(spc, dict):
            raise AdapterError("INVALID_TARGET", f"知识库空间不存在：{target!r}")
        cur_role = _workspace_user_role(ws_cfg, spc, uid)
        already = WORKSPACE_ROLE_ORDER.get(cur_role, 0) >= WORKSPACE_ROLE_ORDER[ws_role_raw]
        extra = {"workspace_role": ws_role_raw}
        target_label = f"{spc.get('name') or target}（{ws_role_raw}）"

    elif kind == "printer_access":
        pr_cfg = _read_json_required(paths.printer_routing_file, "printer-routing.json")
        resolved, meta = _resolve_printer_entry(pr_cfg, target)
        target = resolved
        already = _printer_caller_allowed(meta, uid)
        target_label = str(meta.get("label") or resolved)

    elif kind == "qms_iqc_pilot":
        qms_name = _clean_single_line(args.get("qms_name") or "", max_len=40)
        qms_code = str(args.get("qms_code") or "").strip()
        raw_num = args.get("inspector_num")
        if not qms_name:
            raise AdapterError("INVALID_ARGUMENT", "申请 QMS IQC 写单试点必须填写 qms_name（QMS 系统内检验员姓名）。")
        if not _QMS_CODE_RE.fullmatch(qms_code):
            raise AdapterError("INVALID_ARGUMENT", "qms_code 格式非法（仅限 1-32 位字母/数字/下划线/短横线）。")
        if isinstance(raw_num, bool) or not isinstance(raw_num, int) or raw_num < 1:
            raise AdapterError("INVALID_ARGUMENT", "inspector_num 必须为大于 0 的整数。")
        iqc_cfg = _read_json_required(paths.qms_iqc_pilot_file, "qms-iqc-pilot.json")
        inspectors = iqc_cfg.get("pilot_inspectors") if isinstance(iqc_cfg.get("pilot_inspectors"), dict) else {}
        _check_qms_iqc_conflicts(inspectors, uid, qms_code=qms_code, inspector_num=int(raw_num))
        target = "qms_iqc_pilot"
        extra = {"qms_name": qms_name, "qms_code": qms_code, "inspector_num": int(raw_num)}
        cur = inspectors.get(uid)
        already = (
            isinstance(cur, dict)
            and cur.get("qms_name") == qms_name
            and cur.get("qms_code") == qms_code
            and cur.get("inspector_num") == int(raw_num)
        )
        target_label = f"QMS IQC 写单试点（{qms_name}/{qms_code}#{raw_num}）"

    spec: dict[str, Any] = {
        "caller_uid": uid,
        "caller_name": eff_name,
        "caller_dept": ws_dept,
        "kind": kind,
        "target": target,
        "target_label": target_label,
        "extra": extra,
        "reason": reason,
    }
    return spec, already


def handle_oa_request(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    deps: AccessDeps | None = None,
) -> dict[str, Any]:
    _require_dm(caller, OA_REQUEST_TOOL)
    uid, display_name, _ = _extract_caller(caller)
    paths = resolve_paths(deps)
    ws_cfg = _read_json_optional(paths.workspaces_file)
    ws_name, ws_dept = _lookup_user_profile_from_workspaces(ws_cfg, uid)
    eff_name = display_name or ws_name or uid

    spec, already = _validate_and_build_spec(args, uid=uid, eff_name=eff_name, ws_dept=ws_dept, paths=paths)
    if already:
        return {
            "ok": True,
            "already_granted": True,
            "kind": spec["kind"],
            "target": spec["target"],
            "target_label": spec["target_label"],
            "message": f"你已拥有「{spec['target_label']}」权限，无需重复发起钉钉 OA 审批。",
        }

    # Check idempotency against existing pending_approval for same (uid, kind, target, extra).
    with file_lock(ops_lock_path(paths.state_dir)):
        for existing in _iter_requests(paths.state_dir):
            if str(existing.get("status") or "") != "pending_approval":
                continue
            es = existing.get("spec") or {}
            if (
                str(es.get("caller_uid") or "") == uid
                and str(es.get("kind") or "") == spec["kind"]
                and str(es.get("target") or "") == spec["target"]
                and (es.get("extra") or {}) == (spec.get("extra") or {})
            ):
                return {
                    "ok": True,
                    "idempotent": True,
                    "request_id": existing.get("request_id"),
                    "oa_proc_inst_id": existing.get("oa_proc_inst_id"),
                    "status": "pending_approval",
                    "message": (
                        f"已存在审批中的相同申请（单号：{existing.get('oa_proc_inst_id')}），"
                        "审批通过后 5 分钟内自动生效，无需重复提交。"
                    ),
                }

    payload_sha = _compute_payload_sha256(spec)
    ts_tag = _now_dt(deps).astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    request_id = f"acc_{ts_tag}_{payload_sha[:12]}"
    approval_pcode = _approval_process_code()
    wf_deps = _to_workflow_deps(deps)
    runner = (deps.dws_runner if deps is not None else None) or oa_voucher._default_dws_runner

    dept_fn = (
        deps.lookup_user_dept_id
        if deps is not None and deps.lookup_user_dept_id is not None
        else (lambda u: oatwf._default_lookup_user_dept_id(u, runner=runner))
    )
    dept_id = int(dept_fn(uid))

    summary = f"{APPROVAL_TYPE_ACCESS}：{eff_name} 申请「{spec['target_label']}」"[:80]
    detail_lines = [
        f"申请编号：{request_id}",
        f"校验指纹：{payload_sha}",
        f"申请人：{eff_name}（{uid}）",
        f"权限类别：{spec['kind']}",
        f"目标权限：{spec['target_label']} [{spec['target']}]",
    ]
    if spec.get("extra"):
        detail_lines.append(f"附加参数：{json.dumps(spec['extra'], ensure_ascii=False, sort_keys=True)}")
    detail_lines.extend(
        [
            f"申请原因：{spec['reason']}",
            "生效说明：审批通过后系统将在 5 分钟内自动增量开通并私聊通知（不影响任何现有权限）。",
        ]
    )
    form_values = [
        {"name": REQUEST_TYPE_LABEL, "value": APPROVAL_TYPE_ACCESS},
        {"name": SUMMARY_LABEL, "value": summary},
        {"name": DETAIL_LABEL, "value": "\n".join(detail_lines)},
    ]

    create_fn = (
        deps.create_oa_instance
        if deps is not None and deps.create_oa_instance is not None
        else (lambda u, d, pc, fv: oatwf._default_create_oa_instance(u, d, pc, fv, deps=wf_deps))
    )
    oa_inst_id = create_fn(uid, dept_id, approval_pcode, form_values)
    now_s = _now_iso(deps)

    record: dict[str, Any] = {
        "request_id": request_id,
        "payload_sha256": payload_sha,
        "status": "pending_approval",
        "oa_proc_inst_id": oa_inst_id,
        "oa_process_code": approval_pcode,
        "created_at": now_s,
        "updated_at": now_s,
        "notified": False,
        "spec": spec,
    }
    with file_lock(ops_lock_path(paths.state_dir)):
        for existing in _iter_requests(paths.state_dir):
            if str(existing.get("status") or "") != "pending_approval":
                continue
            es = existing.get("spec") or {}
            if (
                str(es.get("caller_uid") or "") == uid
                and str(es.get("kind") or "") == spec["kind"]
                and str(es.get("target") or "") == spec["target"]
                and (es.get("extra") or {}) == (spec.get("extra") or {})
            ):
                return {
                    "ok": True,
                    "idempotent": True,
                    "request_id": existing.get("request_id"),
                    "oa_proc_inst_id": existing.get("oa_proc_inst_id"),
                    "orphaned_oa_proc_inst_id": oa_inst_id,
                    "status": "pending_approval",
                    "message": (
                        f"已存在审批中的相同申请（单号：{existing.get('oa_proc_inst_id')}），"
                        "审批通过后 5 分钟内自动生效，无需重复提交。"
                    ),
                }
        atomic_write_json(request_file_path(paths.state_dir, request_id), record)
    _append_audit(
        paths.state_dir,
        {
            "event": "oa_request_submitted",
            "ts": now_s,
            "request_id": request_id,
            "oa_proc_inst_id": oa_inst_id,
            "caller_uid": uid,
            "caller_name": eff_name,
            "kind": spec["kind"],
            "target": spec["target"],
            "reason": spec["reason"],
        },
    )
    return {
        "ok": True,
        "tier": "yellow",
        "request_id": request_id,
        "oa_proc_inst_id": oa_inst_id,
        "oa_process_code": approval_pcode,
        "status": "pending_approval",
        "message": (
            f"已发起钉钉审批「{APPROVAL_TYPE_ACCESS}」（审批单号：{oa_inst_id}，申请编号：{request_id}）。"
            "审批通过后 5 分钟内自动生效并私聊通知你，无需再找人手动修改配置。"
        ),
    }


# ---------------------------------------------------------------------------
# Sync / auto-apply engine (called by scripts/ops/sync_access_approvals.py)
# ---------------------------------------------------------------------------


def _verify_access_oa_binding(oa_detail: dict[str, Any], rec: dict[str, Any]) -> str | None:
    req_id = str(rec.get("request_id") or "").strip()
    expected_sha = str(rec.get("payload_sha256") or "").strip()
    spec = rec.get("spec")
    if not isinstance(spec, dict):
        return "SPEC_MISSING"
    if _compute_payload_sha256(spec) != expected_sha:
        return "SPEC_TAMPERED: local spec sha256 mismatch"
    expected_owner = str(spec.get("caller_uid") or "").strip()
    originator_uid = str(
        oa_detail.get("originatorUserId") or oa_detail.get("originatorUserid") or ""
    ).strip()
    if not expected_owner or not originator_uid or originator_uid != expected_owner:
        return f"ORIGINATOR_MISMATCH: expected {expected_owner!r}, got {originator_uid!r}"

    fmap = oatwf._form_values_map(oa_detail)
    req_type = fmap.get(REQUEST_TYPE_LABEL, "").strip()
    if req_type != APPROVAL_TYPE_ACCESS:
        return f"OA_REQUEST_TYPE_INVALID: got {req_type!r}"
    detail_text = fmap.get(DETAIL_LABEL, "")
    if not detail_text:
        return "OA_FORM_DETAIL_MISSING: approval instance missing 详细说明 field"
    lines = {line.strip() for line in detail_text.splitlines() if line.strip()}
    if f"申请编号：{req_id}" not in lines:
        return f"OA_FORM_REQUEST_ID_MISMATCH: missing 申请编号：{req_id}"
    if f"校验指纹：{expected_sha}" not in lines:
        return "OA_FORM_SHA_MISMATCH: approval form detail does not bind payload_sha256"

    kind = str(spec.get("kind") or "").strip().lower()
    target = str(spec.get("target") or "").strip()
    if kind not in YELLOW_KINDS:
        return f"KIND_NOT_ALLOWED: {kind!r}"
    extra = spec.get("extra") if isinstance(spec.get("extra"), dict) else {}
    ws_role = str(extra.get("workspace_role") or "")
    if _is_redline_token(target) or (kind == "workspace" and _is_redline_token(ws_role)):
        return f"REDLINE_FORBIDDEN: {target!r}"
    if kind == "role" and target not in YELLOW_ROLES:
        return f"ROLE_NOT_ALLOWED: {target!r}"
    if kind == "workspace" and ws_role.upper() not in YELLOW_WORKSPACE_ROLES:
        return f"WORKSPACE_ROLE_NOT_ALLOWED: {ws_role!r}"
    return None


def _apply_verified_spec_local(
    spec: dict[str, Any],
    paths: AccessConfigPaths,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Apply an approved yellow spec to local config files under lock.

    Returns `(detail, wiki_sync_task)`. For `kind == "workspace"`, the caller MUST
    run `sync_dingtalk_wiki_member(**wiki_sync_task)` AFTER releasing `.access-ops.lock`.
    """
    uid = str(spec["caller_uid"]).strip()
    name = str(spec.get("caller_name") or uid).strip()
    kind = str(spec["kind"]).strip().lower()
    target = str(spec["target"]).strip()
    extra = spec.get("extra") if isinstance(spec.get("extra"), dict) else {}

    if kind == "role":
        return apply_role_grant(paths.permissions_file, uid, target), None
    if kind == "lan_share":
        return apply_lan_share_grant(paths.lan_shares_file, uid, target, name=name), None
    if kind == "chat_group":
        return apply_chat_group_grant(paths.chat_groups_file, uid, target), None
    if kind == "printer_access":
        return apply_printer_access(paths.printer_routing_file, uid, target), None
    if kind == "qms_iqc_pilot":
        res = apply_qms_iqc_pilot_grant(
            paths.qms_iqc_pilot_file,
            uid,
            ding_name=name,
            qms_name=str(extra.get("qms_name") or ""),
            qms_code=str(extra.get("qms_code") or ""),
            inspector_num=int(extra.get("inspector_num") or 0),
        )
        return res, None
    if kind == "workspace":
        role = str(extra.get("workspace_role") or "READER").strip().upper()
        res = apply_workspace_config_grant(paths.workspaces_file, uid, target, name=name, role=role)
        wiki_task = {
            "workspace_id": str(res.get("workspace_id") or ""),
            "corp_id": str(res.get("corp_id") or ""),
            "profile": str(res.get("profile") or ""),
            "uid": uid,
            "role": str(res.get("role") or role),
        }
        return res, wiki_task
    raise AdapterError("INVALID_KIND", f"不支持的权限类别：{kind!r}")


def sync_request(
    request_id: str,
    *,
    deps: AccessDeps | None = None,
    notify: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    paths = resolve_paths(deps)
    wf_deps = _to_workflow_deps(deps)
    runner = (deps.dws_runner if deps is not None else None) or oa_voucher._default_dws_runner
    detail_fn = (
        deps.get_oa_instance_detail
        if deps is not None and deps.get_oa_instance_detail is not None
        else (lambda iid: oatwf._default_get_oa_instance_detail(iid, deps=wf_deps))
    )
    req_path = request_file_path(paths.state_dir, request_id)
    with file_lock(ops_lock_path(paths.state_dir)):
        if not req_path.is_file():
            return {"request_id": request_id, "action": "missing"}
        rec = oatwf._read_json_file(req_path)

    cur_status = str(rec.get("status") or "").strip()
    spec = rec.get("spec") if isinstance(rec.get("spec"), dict) else {}
    outcome: dict[str, Any] = {"request_id": request_id, "previous_status": cur_status, "action": "unchanged"}
    pending_notify: dict[str, Any] | None = None

    # Retry DingTalk Wiki sync if local workspaces.json succeeded earlier but wiki add failed.
    if cur_status == "applied" and spec.get("kind") == "workspace" and rec.get("wiki_synced") is False:
        if dry_run:
            return {"request_id": request_id, "action": "would_retry_wiki_sync"}
        ws_cfg = _read_json_required(paths.workspaces_file, "workspaces.json")
        spc = (ws_cfg.get("spaces") or {}).get(str(spec.get("target") or "")) or {}
        uid_str = str(spec.get("caller_uid") or "").strip()
        req_role = str((spec.get("extra") or {}).get("workspace_role") or "READER").upper()
        eff_role_now = _workspace_user_role(ws_cfg, spc, uid_str) if isinstance(spc, dict) else "NONE"
        sync_role = (
            req_role
            if WORKSPACE_ROLE_ORDER.get(eff_role_now, 0) < WORKSPACE_ROLE_ORDER.get(req_role, 1)
            else eff_role_now
        )
        sync_res = sync_dingtalk_wiki_member(
            workspace_id=str(spc.get("workspace_id") or "").strip(),
            corp_id=str(ws_cfg.get("corp_id") or "").strip(),
            profile=str(ws_cfg.get("profile") or "").strip(),
            uid=uid_str,
            role=sync_role,
            runner=runner,
        )
        now_s = _now_iso(deps)
        with file_lock(ops_lock_path(paths.state_dir)):
            cur = oatwf._read_json_file(req_path)
            cur["wiki_synced"] = bool(sync_res.get("ok"))
            cur["wiki_sync_error"] = "" if sync_res.get("ok") else str(sync_res.get("error") or "")
            cur["updated_at"] = now_s
            atomic_write_json(req_path, cur)
            if sync_res.get("ok") and not cur.get("notified"):
                pending_notify = dict(cur)
        if not sync_res.get("ok"):
            return {"request_id": request_id, "action": "error", "error": f"WIKI_SYNC_FAILED: {sync_res.get('error')}"}
        _append_audit(
            paths.state_dir,
            {
                "event": "oa_request_wiki_synced",
                "ts": now_s,
                "request_id": request_id,
                "caller_uid": uid_str,
                "kind": "workspace",
                "target": spec.get("target"),
                "role": sync_role,
            },
        )
        outcome = {"request_id": request_id, "action": "wiki_synced", "status": "applied"}

    elif cur_status == "pending_approval":
        oa_inst_id = str(rec.get("oa_proc_inst_id") or "").strip()
        expected_pcode = _approval_process_code()
        if not oatwf._PROC_INST_ID_RE.fullmatch(oa_inst_id):
            return {"request_id": request_id, "action": "error", "error": "invalid oa_proc_inst_id"}

        oa_detail = detail_fn(oa_inst_id)
        returned_pcode = str(oa_detail.get("processCode") or "").strip()
        if not returned_pcode:
            try:
                cli_detail = oa_voucher._fetch_oa_detail(oa_inst_id, runner=runner)
                returned_pcode = str(cli_detail.get("processCode") or "").strip()
            except AdapterError as exc:
                return {"request_id": request_id, "action": "error", "error": f"PROCESS_CODE_UNVERIFIABLE: {exc.message}"}
        if returned_pcode != expected_pcode:
            return {
                "request_id": request_id,
                "action": "error",
                "error": f"PROCESS_CODE_MISMATCH: expected {expected_pcode}, got {returned_pcode or 'EMPTY'}",
            }

        bind_err = _verify_access_oa_binding(oa_detail, rec)
        if bind_err:
            return {"request_id": request_id, "action": "error", "error": bind_err}

        inst_status = str(oa_detail.get("status") or "").strip().upper()
        inst_result = str(
            oa_detail.get("processInstanceResult") or oa_detail.get("result") or ""
        ).strip().lower()
        now_s = _now_iso(deps)

        if inst_status == "COMPLETED" and inst_result == "agree":
            approver_uid, decided_at = oatwf._find_final_approver(oa_detail)
            if not approver_uid:
                return {"request_id": request_id, "action": "error", "error": "FINAL_APPROVER_MISSING"}
            if approver_uid not in _admin_uids():
                return {
                    "request_id": request_id,
                    "action": "error",
                    "error": f"FINAL_APPROVER_NOT_ADMIN: {approver_uid!r}",
                }
            if dry_run:
                return {"request_id": request_id, "action": "would_apply", "oa_proc_inst_id": oa_inst_id}

            ws_cfg_opt = _read_json_optional(paths.workspaces_file)
            approver_name, _ = _lookup_user_profile_from_workspaces(ws_cfg_opt, approver_uid)
            if not approver_name:
                try:
                    resolve_name = oa_voucher._make_name_resolver(runner)
                    approver_name = resolve_name(approver_uid)
                except AdapterError:
                    approver_name = approver_uid

            wiki_task: dict[str, Any] | None = None
            with file_lock(ops_lock_path(paths.state_dir)):
                cur = oatwf._read_json_file(req_path)
                if cur.get("status") != "pending_approval":
                    return {"request_id": request_id, "action": "unchanged", "status": cur.get("status")}
                cur_spec = cur.get("spec")
                if not isinstance(cur_spec, dict) or _compute_payload_sha256(cur_spec) != str(cur.get("payload_sha256") or ""):
                    return {"request_id": request_id, "action": "error", "error": "SPEC_TAMPERED"}
                apply_detail, wiki_task = _apply_verified_spec_local(cur_spec, paths)
                cur.update(
                    {
                        "status": "applied",
                        "decided_by_uid": approver_uid,
                        "decided_by_name": approver_name,
                        "decided_at": decided_at or now_s,
                        "updated_at": now_s,
                        "apply_detail": apply_detail,
                        "reject_reason": "",
                        "notified": False,
                    }
                )
                if wiki_task is not None:
                    # Mark pending until external `dws wiki member add` succeeds outside lock.
                    cur["wiki_synced"] = False
                    cur["wiki_sync_error"] = ""
                atomic_write_json(req_path, cur)
                if wiki_task is None:
                    pending_notify = dict(cur)

            # Run external `dws wiki member add` outside `.access-ops.lock` so other callers never block.
            wiki_synced: bool | None = None
            if wiki_task is not None:
                sync_res = sync_dingtalk_wiki_member(runner=runner, **wiki_task)
                wiki_synced = bool(sync_res.get("ok"))
                with file_lock(ops_lock_path(paths.state_dir)):
                    cur2 = oatwf._read_json_file(req_path)
                    ad = dict(cur2.get("apply_detail") or {})
                    ad["wiki_sync"] = sync_res
                    cur2["apply_detail"] = ad
                    cur2["wiki_synced"] = wiki_synced
                    cur2["wiki_sync_error"] = "" if wiki_synced else str(sync_res.get("error") or "")
                    cur2["updated_at"] = _now_iso(deps)
                    atomic_write_json(req_path, cur2)
                    if wiki_synced and not cur2.get("notified"):
                        pending_notify = dict(cur2)
                apply_detail["wiki_sync"] = sync_res

            _append_audit(
                paths.state_dir,
                {
                    "event": "oa_request_applied",
                    "ts": now_s,
                    "request_id": request_id,
                    "oa_proc_inst_id": oa_inst_id,
                    "caller_uid": spec.get("caller_uid"),
                    "kind": spec.get("kind"),
                    "target": spec.get("target"),
                    "approver_uid": approver_uid,
                    "wiki_synced": wiki_synced,
                },
            )
            if wiki_synced is False:
                return {
                    "request_id": request_id,
                    "action": "error",
                    "status": "applied",
                    "error": f"WIKI_SYNC_FAILED: {(apply_detail.get('wiki_sync') or {}).get('error')}",
                }
            outcome = {
                "request_id": request_id,
                "action": "applied",
                "status": "applied",
                "oa_proc_inst_id": oa_inst_id,
            }

        elif inst_status == "COMPLETED" and inst_result in ("refuse", "reject"):
            if dry_run:
                return {"request_id": request_id, "action": "would_reject"}
            reject_reason = oatwf._find_refuse_remark(oa_detail)
            with file_lock(ops_lock_path(paths.state_dir)):
                cur = oatwf._read_json_file(req_path)
                if cur.get("status") != "pending_approval":
                    return {"request_id": request_id, "action": "unchanged", "status": cur.get("status")}
                cur.update(
                    {
                        "status": "rejected",
                        "decided_at": now_s,
                        "updated_at": now_s,
                        "reject_reason": reject_reason,
                        "notified": False,
                    }
                )
                atomic_write_json(req_path, cur)
                pending_notify = dict(cur)
            _append_audit(
                paths.state_dir,
                {
                    "event": "oa_request_rejected",
                    "ts": now_s,
                    "request_id": request_id,
                    "oa_proc_inst_id": oa_inst_id,
                    "caller_uid": spec.get("caller_uid"),
                    "kind": spec.get("kind"),
                    "target": spec.get("target"),
                    "reject_reason": reject_reason,
                },
            )
            outcome = {"request_id": request_id, "action": "rejected", "status": "rejected"}

        elif inst_status in ("TERMINATED", "CANCELED", "CANCELLED"):
            if dry_run:
                return {"request_id": request_id, "action": "would_cancel"}
            with file_lock(ops_lock_path(paths.state_dir)):
                cur = oatwf._read_json_file(req_path)
                if cur.get("status") != "pending_approval":
                    return {"request_id": request_id, "action": "unchanged", "status": cur.get("status")}
                cur.update({"status": "canceled", "decided_at": now_s, "updated_at": now_s, "notified": False})
                atomic_write_json(req_path, cur)
                pending_notify = dict(cur)
            _append_audit(
                paths.state_dir,
                {
                    "event": "oa_request_canceled",
                    "ts": now_s,
                    "request_id": request_id,
                    "oa_proc_inst_id": oa_inst_id,
                    "caller_uid": spec.get("caller_uid"),
                    "kind": spec.get("kind"),
                    "target": spec.get("target"),
                },
            )
            outcome = {"request_id": request_id, "action": "canceled", "status": "canceled"}
        else:
            outcome = {"request_id": request_id, "action": "still_pending", "status": "pending_approval"}

    elif cur_status in ("applied", "rejected", "canceled") and not rec.get("notified") and rec.get("wiki_synced") is not False:
        pending_notify = dict(rec)

    if notify and pending_notify is not None and not dry_run:
        pspec = pending_notify.get("spec") if isinstance(pending_notify.get("spec"), dict) else {}
        uid = str(pspec.get("caller_uid") or "").strip()
        label = str(pspec.get("target_label") or pspec.get("target") or "")
        st = str(pending_notify.get("status") or "")
        if uid:
            if st == "applied":
                msg = (
                    f"你申请的权限「{label}」已审批通过并自动生效"
                    f"（审批单号：{pending_notify.get('oa_proc_inst_id')}），现在即可直接使用。"
                )
            elif st == "rejected":
                rr = str(pending_notify.get("reject_reason") or "").strip()
                msg = (
                    f"你申请的权限「{label}」审批未通过"
                    f"（审批单号：{pending_notify.get('oa_proc_inst_id')}）"
                    + (f"，原因：{rr}。" if rr else "。")
                )
            else:
                msg = (
                    f"你申请的权限「{label}」审批单已撤销"
                    f"（审批单号：{pending_notify.get('oa_proc_inst_id')}）。"
                )
            send_fn = (
                deps.send_dm_notification
                if deps is not None and deps.send_dm_notification is not None
                else (lambda u, m: oatwf._default_send_dm_notification(u, m, deps=wf_deps))
            )
            try:
                sent = bool(send_fn(uid, msg))
            except AdapterError as exc:
                outcome["notified"] = False
                outcome["notify_error"] = str(exc)
            else:
                if sent:
                    with file_lock(ops_lock_path(paths.state_dir)):
                        latest = oatwf._read_json_file(req_path)
                        latest["notified"] = True
                        latest["updated_at"] = _now_iso(deps)
                        atomic_write_json(req_path, latest)
                    outcome["notified"] = True
                else:
                    outcome["notified"] = False
                    outcome["notify_error"] = "send_dm_notification returned False"
    return outcome


# ---------------------------------------------------------------------------
# Tool schemas & gateway dispatcher
# ---------------------------------------------------------------------------


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": CATALOG_TOOL,
                "action": CATALOG_TOOL,
                "lock": LOCK_NAME,
                "description": (
                    "仅限私聊（只读）。查看当前发件人已拥有的 AI 助手权限、可免审批即时开通的绿灯项"
                    "（非受限默认打印机、云汉芯城查询、ERP/QMS 只读查询）、需走钉钉 OA 过审 5 分钟自动生效的黄灯项"
                    "（业务写入权限、网上邻居目录、业务群读取、部门知识库空间、受限打印机、IQC 写单试点），"
                    "以及本人的申请进度。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "status": {
                            "type": "string",
                            "description": "可选过滤申请单状态：pending_approval / applied / rejected / canceled。",
                        },
                        "all_users": {
                            "type": "boolean",
                            "description": "仅管理员可用：true 查看全员申请记录。",
                        },
                    },
                },
            },
            {
                "name": SELF_GRANT_TOOL,
                "action": SELF_GRANT_TOOL,
                "lock": LOCK_NAME,
                "description": (
                    "仅限私聊。绿灯权限自助即时开通（不走 OA，原子写入并留审计）："
                    "kind=\"printer_default\" 切换个人默认打印机（仅限非受限已登记打印机）；"
                    "kind=\"ickey\" 自助加入云汉芯城只读查询白名单（管理员手动停用不可自助解禁）；"
                    "kind=\"role\" 开通只读角色（仅限 erp_reader、qms_reader）。"
                    "黄灯项或红线项会被拒绝并提示正确路径。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["kind", "target"],
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": list(GREEN_KINDS),
                            "description": "绿灯自助类型：printer_default / ickey / role。",
                        },
                        "target": {
                            "type": "string",
                            "description": "打印机名称/别名（printer_default）、\"ickey\"（ickey）、或 erp_reader / qms_reader（role）。",
                        },
                        "reason": {
                            "type": "string",
                            "description": "可选说明。",
                        },
                    },
                },
            },
            {
                "name": OA_REQUEST_TOOL,
                "action": OA_REQUEST_TOOL,
                "lock": LOCK_NAME,
                "description": (
                    "仅限私聊。为黄灯权限发起钉钉 OA 审批（AI助手权限与操作审批，直属主管 → 马总终审），"
                    "审批通过后 5 分钟内系统自动增量开通并私聊通知（纯增量，不影响已有权限）。"
                    "支持 role / lan_share / chat_group / workspace(READER|EDITOR) / printer_access / qms_iqc_pilot。"
                    "严禁申请管理员/高危红线权限。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["kind", "target", "reason"],
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": list(YELLOW_KINDS),
                            "description": "黄灯申请类别。",
                        },
                        "target": {
                            "type": "string",
                            "description": "目标角色名、共享目录 key、业务群 key、知识库空间 key、打印机名称/别名，或 qms_iqc_pilot。",
                        },
                        "reason": {
                            "type": "string",
                            "description": "必填业务申请原因（至少 4 个字）。",
                        },
                        "workspace_role": {
                            "type": "string",
                            "enum": list(YELLOW_WORKSPACE_ROLES),
                            "description": "仅 kind=workspace 使用：READER（默认）或 EDITOR。",
                        },
                        "qms_name": {
                            "type": "string",
                            "description": "仅 kind=qms_iqc_pilot 必填：QMS 系统内检验员姓名。",
                        },
                        "qms_code": {
                            "type": "string",
                            "description": "仅 kind=qms_iqc_pilot 必填：QMS 检验员编码。",
                        },
                        "inspector_num": {
                            "type": "integer",
                            "description": "仅 kind=qms_iqc_pilot 必填：QMS 检验员编号（正整数）。",
                        },
                    },
                },
            },
        ]
    }


def handle_request(req: dict[str, Any], *, deps: AccessDeps | None = None) -> dict[str, Any]:
    tool = str(req.get("tool") or req.get("action") or "").strip()
    if tool.startswith(f"mcp__{SERVICE_NAME}__"):
        tool = tool[len(f"mcp__{SERVICE_NAME}__") :]
    args = req.get("arguments")
    if args is None:
        args = req.get("args") or {}
    if not isinstance(args, dict):
        raise AdapterError("INVALID_REQUEST", "arguments 必须为 JSON 对象。")
    caller = req.get("caller") or {}
    if not isinstance(caller, dict):
        raise AdapterError("INVALID_REQUEST", "caller 必须为 JSON 对象。")
    if tool == CATALOG_TOOL:
        return handle_catalog(args, caller, deps=deps)
    if tool == SELF_GRANT_TOOL:
        return handle_self_grant(args, caller, deps=deps)
    if tool == OA_REQUEST_TOOL:
        return handle_oa_request(args, caller, deps=deps)
    raise AdapterError("UNKNOWN_TOOL", f"未知工具：{tool!r}")


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
