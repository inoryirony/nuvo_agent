#!/usr/bin/env python3
"""Self-service OA voucher template lifecycle workflow (`oa_template_*`).

Lets staff propose a declarative OA voucher template from a real approved
sample instance, inspect a rendered PDF/PNG preview, submit it into NuVo's
existing DingTalk approval template (`AI助手权限与操作审批`, with the preview
image attached to `DDPhotoField` `预览图`), and auto-promote it into
`<NUVO_OA_STATE_TEMPLATES_DIR>/active/` once approved — zero restart needed.

Pure stdlib implementation (zero third-party runtime dependencies).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._tool_compat import (  # noqa: E402
    NoRedirectHandler,
    is_reparse_or_symlink,
    replace_file_atomic,
)
from adapters._two_phase import (  # noqa: E402
    AdapterError,
    atomic_write_json,
    file_lock,
    require_dm_only,
)
from adapters.docs import oa_voucher  # noqa: E402

PROPOSE_TOOL = "oa_template_propose"
SUBMIT_TOOL = "oa_template_submit"
STATUS_TOOL = "oa_template_status"

DEFAULT_APPROVAL_PROCESS_CODE = "PROC-D18FF26E-DF47-4116-B652-7CBABB747227"
DEFAULT_ADMIN_UIDS = frozenset({"021928301638672783"})
APPROVAL_TYPE_NEW = "AI打印模板上线"
APPROVAL_TYPE_UPDATE = "AI打印模板变更"
REQUEST_TYPE_LABEL = "申请类型"
SUMMARY_LABEL = "申请摘要"
DETAIL_LABEL = "详细说明"
PREVIEW_IMG_LABEL = "预览图"

_TEMPLATE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_WIN_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PROC_INST_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{7,127}$")
_SECRET_REDACT_RE = re.compile(
    r'("(?:access_?token|appSecret|client_?secret|token|secret)"\s*:\s*")[^"]*(")',
    re.IGNORECASE,
)
_DINGTALK_API_BASE = "https://api.dingtalk.com"

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


@dataclass
class WorkflowDeps:
    """Injectable external dependencies for deterministic unit testing."""

    dws_runner: oa_voucher.DwsRunner | None = None
    get_access_token: Callable[[], str] | None = None
    create_oa_instance: Callable[[str, int, str, list[dict[str, str]]], str] | None = None
    get_oa_instance_detail: Callable[[str], dict[str, Any]] | None = None
    upload_approval_image: Callable[[Path], str] | None = None
    lookup_user_dept_id: Callable[[str], int] | None = None
    send_dm_notification: Callable[[str, str], bool] | None = None
    pdf_renderer: Callable[[str, Path, Path], int] | None = None
    now_iso: Callable[[], str] | None = None


def _now_iso(deps: WorkflowDeps | None = None) -> str:
    if deps is not None and deps.now_iso is not None:
        return deps.now_iso()
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _approval_process_code() -> str:
    raw = (os.environ.get("NUVO_OA_APPROVAL_PROCESS_CODE") or "").strip()
    return raw or DEFAULT_APPROVAL_PROCESS_CODE


def _admin_uids() -> frozenset[str]:
    raw = os.environ.get("NUVO_OA_APPROVAL_ADMIN_UIDS")
    if raw is None or not raw.strip():
        return DEFAULT_ADMIN_UIDS
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def state_templates_root() -> Path | None:
    """Return configured self-service template state root, or None if unset."""
    raw = (os.environ.get("NUVO_OA_STATE_TEMPLATES_DIR") or "").strip()
    return Path(raw) if raw else None


def require_state_dir(explicit: Path | None = None) -> Path:
    root = explicit if explicit is not None else state_templates_root()
    if root is None:
        raise AdapterError(
            "STATE_DIR_NOT_CONFIGURED",
            "未配置 NUVO_OA_STATE_TEMPLATES_DIR，暂不支持自助模板审批操作。",
        )
    return root


def drafts_dir(root: Path) -> Path:
    return root / "drafts"


def previews_dir(root: Path) -> Path:
    return root / "previews"


def active_dir(root: Path) -> Path:
    return root / "active"


def history_dir(root: Path) -> Path:
    return active_dir(root) / ".history"


def _lock_file(root: Path) -> Path:
    # Share the exact same lock file as `scripts/ops/verify_template.py`.
    return history_dir(root) / ".template-ops.lock"


def _draft_path(root: Path, template_id: str) -> Path:
    return drafts_dir(root) / f"{template_id}.json"


def _submission_path(root: Path, template_id: str) -> Path:
    return drafts_dir(root) / f"{template_id}.submission.json"


def _state_preview_png_path(root: Path, template_id: str) -> Path:
    return previews_dir(root) / f"{template_id}.png"


def _active_path(root: Path, template_id: str) -> Path:
    return active_dir(root) / f"{template_id}.json"


def _validate_template_id(raw: Any) -> str:
    tid = str(raw or "").strip()
    if not _TEMPLATE_ID_RE.fullmatch(tid) or tid in _WIN_RESERVED_NAMES:
        raise AdapterError(
            "INVALID_TEMPLATE_ID",
            f"template_id 格式非法或为保留名称：{tid!r}",
        )
    return tid


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_template_bytes(tpl: dict[str, Any]) -> bytes:
    return (json.dumps(tpl, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _redact_text(text: str) -> str:
    return _SECRET_REDACT_RE.sub(r"\1<REDACTED>\2", str(text or ""))[:240]


def _assert_not_symlink(path: Path, label: str = "文件") -> None:
    if is_reparse_or_symlink(path):
        raise AdapterError("SYMLINK_NOT_ALLOWED", f"{label}不允许是符号链接或重解析点：{path.name}")


def _read_json_file(path: Path) -> dict[str, Any]:
    _assert_not_symlink(path, "状态文件")
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError("STATE_CORRUPT", f"读取文件失败（{path.name}）：{exc}") from exc
    if not isinstance(raw, dict):
        raise AdapterError("STATE_CORRUPT", f"文件内容不是 JSON 对象：{path.name}")
    return raw


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        replace_file_atomic(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _is_caller_admin(caller_uid: str, caller_principal: str) -> bool:
    return (caller_uid in _admin_uids()) or (caller_principal in oa_voucher._admin_principals())


# ---------------------------------------------------------------------------
# DingTalk OpenAPI v1.0 & dws CLI helpers (pure stdlib, no redirects)
# ---------------------------------------------------------------------------


def _http_json(
    method: str,
    url: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data_bytes: bytes | None = None
    if body is not None:
        data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    opener = urllib.request.build_opener(NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = _redact_text(exc.read().decode("utf-8", errors="replace"))
        except OSError:
            pass
        raise AdapterError(
            "DINGTALK_API_FAILED",
            f"钉钉 OpenAPI 请求失败（HTTP {exc.code}）：{err_body or exc.reason}",
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AdapterError("DINGTALK_API_FAILED", f"钉钉 OpenAPI 连接失败：{exc}") from exc
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise AdapterError("DINGTALK_API_BAD_JSON", f"钉钉 OpenAPI 返回异常 JSON：{exc}") from exc
    if not isinstance(parsed, dict):
        raise AdapterError("DINGTALK_API_BAD_JSON", "钉钉 OpenAPI 返回非对象结构。")
    return parsed


def _default_get_access_token() -> str:
    client_id = (os.environ.get("DWS_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("DWS_CLIENT_SECRET") or "").strip()
    if not client_id or not client_secret:
        raise AdapterError(
            "DINGTALK_CREDENTIALS_MISSING",
            "缺少 DWS_CLIENT_ID / DWS_CLIENT_SECRET，无法调用钉钉审批接口。",
        )
    now = time.time()
    cached = _TOKEN_CACHE.get(client_id)
    if cached is not None and cached[1] > now:
        return cached[0]
    payload = _http_json(
        "POST",
        f"{_DINGTALK_API_BASE}/v1.0/oauth2/accessToken",
        body={"appKey": client_id, "appSecret": client_secret},
        timeout_s=15.0,
    )
    tok = str(payload.get("accessToken") or "").strip()
    if not tok:
        raise AdapterError("DINGTALK_API_FAILED", "钉钉未返回有效的 accessToken。")
    try:
        expire_in = int(payload.get("expireIn") or 7200)
    except (TypeError, ValueError):
        expire_in = 7200
    _TOKEN_CACHE[client_id] = (tok, now + max(60, expire_in - 120))
    return tok


def _get_token(deps: WorkflowDeps | None) -> str:
    if deps is not None and deps.get_access_token is not None:
        return deps.get_access_token()
    return _default_get_access_token()


def _default_create_oa_instance(
    originator_uid: str,
    dept_id: int,
    process_code: str,
    form_values: list[dict[str, str]],
    *,
    deps: WorkflowDeps | None = None,
) -> str:
    tok = _get_token(deps)
    payload = _http_json(
        "POST",
        f"{_DINGTALK_API_BASE}/v1.0/workflow/processInstances",
        headers={"x-acs-dingtalk-access-token": tok},
        body={
            "originatorUserId": originator_uid,
            "processCode": process_code,
            "deptId": int(dept_id),
            "formComponentValues": form_values,
        },
        timeout_s=20.0,
    )
    inst_id = str(
        payload.get("instanceId")
        or payload.get("processInstanceId")
        or (payload.get("result") or {}).get("processInstanceId")
        or ""
    ).strip()
    if not _PROC_INST_ID_RE.fullmatch(inst_id):
        err_code = str(payload.get("code") or payload.get("errcode") or "")
        err_msg = _redact_text(str(payload.get("message") or payload.get("errmsg") or "missing instanceId"))
        raise AdapterError("OA_CREATE_FAILED", f"发起钉钉审批单失败（{err_code or 'no-id'}）：{err_msg}")
    return inst_id


def _default_get_oa_instance_detail(
    oa_proc_inst_id: str,
    *,
    deps: WorkflowDeps | None = None,
) -> dict[str, Any]:
    tok = _get_token(deps)
    url = (
        f"{_DINGTALK_API_BASE}/v1.0/workflow/processInstances?processInstanceId="
        + urllib.parse.quote(oa_proc_inst_id, safe="")
    )
    payload = _http_json(
        "GET",
        url,
        headers={"x-acs-dingtalk-access-token": tok},
        timeout_s=20.0,
    )
    result = payload.get("result")
    if isinstance(result, dict):
        return result
    pi = payload.get("processInstance")
    if isinstance(pi, dict):
        return pi
    raise AdapterError("OA_DETAIL_NOT_FOUND", f"未查询到审批单：{oa_proc_inst_id}")


def _extract_media_id_v2(obj: Any) -> str:
    if isinstance(obj, dict):
        for k in ("mediaIdV2", "media_id_v2", "mediaId"):
            val = obj.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for val in obj.values():
            found = _extract_media_id_v2(val)
            if found:
                return found
    return ""


def _default_upload_approval_image(png_path: Path, *, runner: oa_voucher.DwsRunner) -> str:
    _assert_not_symlink(png_path, "预览图")
    if not png_path.is_file():
        raise AdapterError("PREVIEW_IMAGE_MISSING", f"预览图不存在：{png_path.name}")
    cmd = [oa_voucher._dws_bin(), "oa", "approval", "image", "upload", "--file", str(png_path), "--format", "json"]
    try:
        rc, out, err = runner(cmd, 60.0)
    except OSError as exc:
        raise AdapterError("IMAGE_UPLOAD_FAILED", f"调用 dws 上传预览图失败：{exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AdapterError("IMAGE_UPLOAD_TIMEOUT", "上传预览图至钉钉超时。") from exc
    if rc != 0:
        detail = _redact_text(err or out or f"exit {rc}")
        raise AdapterError("IMAGE_UPLOAD_FAILED", f"上传预览图至钉钉失败：{detail}")
    try:
        parsed = json.loads(out or "{}")
    except json.JSONDecodeError as exc:
        raise AdapterError("IMAGE_UPLOAD_FAILED", f"预览图上传返回异常 JSON：{exc}") from exc
    media_id = _extract_media_id_v2(parsed)
    if not media_id:
        raise AdapterError("IMAGE_UPLOAD_FAILED", "预览图上传成功但未返回 mediaIdV2。")
    return media_id


def _default_lookup_user_dept_id(user_id: str, *, runner: oa_voucher.DwsRunner) -> int:
    payload = oa_voucher._run_dws_json(
        ["contact", "user", "get", "--user-id", user_id],
        runner=runner,
        timeout_s=12.0,
    )
    res = payload.get("result")
    if isinstance(res, list) and res and isinstance(res[0], dict):
        emp = res[0].get("orgEmployeeModel")
        if isinstance(emp, dict):
            depts = emp.get("depts")
            if isinstance(depts, list):
                for dept in depts:
                    if isinstance(dept, dict) and dept.get("deptId") is not None:
                        try:
                            return int(dept["deptId"])
                        except (TypeError, ValueError):
                            continue
    return -1


def _default_send_dm_notification(
    user_id: str,
    text: str,
    *,
    deps: WorkflowDeps | None = None,
) -> bool:
    client_id = (os.environ.get("DWS_CLIENT_ID") or "").strip()
    if not client_id:
        raise AdapterError("DINGTALK_CREDENTIALS_MISSING", "缺少 DWS_CLIENT_ID，无法发送结果通知。")
    tok = _get_token(deps)
    _http_json(
        "POST",
        f"{_DINGTALK_API_BASE}/v1.0/robot/oToMessages/batchSend",
        headers={"x-acs-dingtalk-access-token": tok},
        body={
            "robotCode": client_id,
            "userIds": [user_id],
            "msgKey": "sampleText",
            "msgParam": json.dumps({"content": text}, ensure_ascii=False),
        },
        timeout_s=15.0,
    )
    return True


# ---------------------------------------------------------------------------
# Template conflict & registry helpers
# ---------------------------------------------------------------------------


def _scan_active_entries(tpl_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Shared active template scanner rejecting symlinks and malformed JSON."""
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    if not tpl_dir.is_dir():
        return items, errors
    for p in sorted(tpl_dir.iterdir(), key=lambda x: x.name):
        if p.name.startswith(".") or p.suffix.lower() != ".json":
            continue
        if is_reparse_or_symlink(p):
            errors.append(f"{p.name}: symlink/reparse point rejected")
            continue
        if not p.is_file():
            continue
        try:
            obj = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"{p.name}: invalid JSON ({exc})")
            continue
        if not isinstance(obj, dict):
            errors.append(f"{p.name}: root must be JSON object")
            continue
        if str(obj.get("status") or "").strip() != "active":
            continue
        tid = str(obj.get("template_id") or "").strip()
        pcode = str(obj.get("process_code") or "").strip()
        if not tid or not pcode:
            errors.append(f"{p.name}: active template missing template_id or process_code")
            continue
        items.append(obj)
    return items, errors


def _effective_active_map(root: Path) -> tuple[dict[str, str], dict[str, str], dict[str, str], list[str]]:
    """Return `(id_to_code, code_to_id, id_to_source, errors)` across repo + state/active."""
    base_items, base_errs = _scan_active_entries(oa_voucher._templates_dir())
    st_items, st_errs = _scan_active_entries(active_dir(root))
    errors = [*base_errs, *st_errs]

    base_id_code: dict[str, str] = {}
    base_code_id: dict[str, str] = {}
    for obj in base_items:
        tid, pcode = str(obj["template_id"]).strip(), str(obj["process_code"]).strip()
        if tid in base_id_code:
            errors.append(f"duplicate active template_id {tid!r} in repo")
        if pcode in base_code_id:
            errors.append(f"duplicate active process_code {pcode!r} in repo")
        base_id_code[tid] = pcode
        base_code_id[pcode] = tid

    merged_id_code = dict(base_id_code)
    merged_code_id = dict(base_code_id)
    id_source: dict[str, str] = {tid: "repo" for tid in base_id_code}

    st_seen_ids: set[str] = set()
    st_seen_codes: set[str] = set()
    for obj in st_items:
        tid, pcode = str(obj["template_id"]).strip(), str(obj["process_code"]).strip()
        if tid in st_seen_ids:
            errors.append(f"duplicate active template_id {tid!r} in self_service")
        if pcode in st_seen_codes:
            errors.append(f"duplicate active process_code {pcode!r} in self_service")
        st_seen_ids.add(tid)
        st_seen_codes.add(pcode)
        if tid in base_id_code and base_id_code[tid] != pcode:
            errors.append(
                f"template_id {tid!r} cannot change process_code from {base_id_code[tid]!r} to {pcode!r}"
            )
            continue
        owner = merged_code_id.get(pcode)
        if owner is not None and owner != tid:
            errors.append(f"process_code {pcode!r} already bound to template_id {owner!r}")
            continue
        merged_id_code[tid] = pcode
        merged_code_id[pcode] = tid
        id_source[tid] = "self_service"
    return merged_id_code, merged_code_id, id_source, errors


def _check_template_conflict(root: Path, template_id: str, process_code: str) -> bool:
    """Validate against active registry; return True if updating an existing (id, process_code)."""
    merged_id_code, merged_code_id, _, errs = _effective_active_map(root)
    if errs:
        raise AdapterError("ACTIVE_REGISTRY_ERROR", f"现有生效模板存在冲突：{'；'.join(errs)}")
    existing_code = merged_id_code.get(template_id)
    if existing_code is not None and existing_code != process_code:
        raise AdapterError(
            "PROCESS_CODE_CONFLICT",
            f"template_id {template_id!r} 已绑定审批模板 {existing_code}，禁止切换至 {process_code}。",
        )
    existing_owner = merged_code_id.get(process_code)
    if existing_owner is not None and existing_owner != template_id:
        raise AdapterError(
            "PROCESS_CODE_CONFLICT",
            f"审批模板 {process_code} 已被 {existing_owner!r} 占用，不能重复注册为 {template_id!r}。",
        )
    return existing_code == process_code


def _iter_submissions(root: Path) -> list[dict[str, Any]]:
    ddir = drafts_dir(root)
    if not ddir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for p in sorted(ddir.glob("*.submission.json"), key=lambda x: x.name):
        obj = _read_json_file(p)
        if not obj.get("template_id"):
            raise AdapterError("STATE_CORRUPT", f"提交记录缺少 template_id：{p.name}")
        items.append(obj)
    return items


def _check_propose_allowed(
    root: Path,
    *,
    template_id: str,
    process_code: str,
    caller_uid: str,
    is_admin: bool,
) -> None:
    # Block overwriting any pending_approval submission (even by owner or admin)
    for sub in _iter_submissions(root):
        st = str(sub.get("status") or "").strip()
        sub_tid = str(sub.get("template_id") or "").strip()
        sub_pcode = str(sub.get("process_code") or "").strip()
        owner_uid = str(sub.get("proposed_by_uid") or "").strip()
        matches_target = (sub_tid == template_id) or (sub_pcode == process_code)
        if not matches_target:
            continue
        if st == "pending_approval":
            raise AdapterError(
                "TEMPLATE_PENDING_APPROVAL",
                f"该模板已有待审单（{sub.get('oa_proc_inst_id') or sub_tid}），请等待审批结果或先撤销后再修改。",
            )
        if not is_admin:
            if not owner_uid or owner_uid != caller_uid:
                code = "DRAFT_OWNED_BY_OTHER" if sub_tid == template_id else "PROCESS_CODE_IN_PROGRESS"
                raise AdapterError(code, f"模板 {sub_tid!r} 归属其他成员或已锁定，非管理员无权覆盖。")

    # Non-admins may not propose overrides for repo baseline templates
    if not is_admin:
        base_items, _ = _scan_active_entries(oa_voucher._templates_dir())
        for obj in base_items:
            if obj.get("template_id") == template_id or obj.get("process_code") == process_code:
                raise AdapterError(
                    "ADMIN_REQUIRED_TO_OVERRIDE_ACTIVE",
                    "仅管理员可以提议修改系统预置的基础打印模板。",
                )


def _render_and_verify_gate2(
    template: dict[str, Any],
    *,
    sample_detail: dict[str, Any],
    out_dir: Path,
    pdf_path: Path,
    png_path: Path,
    resolve_name: Callable[[str], str],
    deps: WorkflowDeps | None,
) -> dict[str, Any]:
    """Run Gate 2 semantic + HTML + PDF/PNG render checks on a real sample instance."""
    from scripts.ops import verify_template

    spec = oa_voucher.build_voucher_spec(template)
    data = spec.extractor(sample_detail, resolve_name)
    warnings = list(data.get("warnings") or ())
    if warnings:
        raise AdapterError(
            "TEMPLATE_SAMPLE_INCOMPLETE",
            f"样本单据缺少必填字段：{'；'.join(warnings)}",
        )
    business_id = str(data.get("business_id") or "").strip()
    applicant = str(data.get("applicant") or "").strip()
    if not business_id:
        raise AdapterError("TEMPLATE_SAMPLE_INCOMPLETE", "样本单据缺少审批单号 business_id。")
    if not applicant or verify_template._NUMERIC_UID_TOKEN_RE.search(applicant):
        raise AdapterError("USER_NAME_UNRESOLVED", "申请人姓名未解析为中文名，拒绝生成模板预览。")
    for slot in data.get("slots") or ():
        if isinstance(slot, dict):
            sname = str(slot.get("name") or "").strip()
            if sname and verify_template._NUMERIC_UID_TOKEN_RE.search(sname):
                raise AdapterError("USER_NAME_UNRESOLVED", f"审批节点姓名未解析：{sname!r}")
    for extra in data.get("extra_approvals") or ():
        if isinstance(extra, dict):
            ename = str(extra.get("name") or "").strip()
            if ename and verify_template._NUMERIC_UID_TOKEN_RE.search(ename):
                raise AdapterError("USER_NAME_UNRESOLVED", f"审批节点姓名未解析：{ename!r}")

    html_doc = spec.renderer(data)
    if spec.require_business_id_in_pdf and business_id not in html_doc:
        raise AdapterError("GATE2_FAILED", f"渲染 HTML 缺少审批单号 {business_id}。")
    for uid in sorted(verify_template._collect_raw_numeric_uids(sample_detail)):
        if uid in html_doc:
            raise AdapterError("GATE2_FAILED", f"渲染 HTML 泄露裸数字 UID {uid}，拒绝继续。")
    html_low = html_doc.casefold()
    for bad in verify_template._HTML_FORBIDDEN_SUBSTRINGS:
        if bad in html_low:
            raise AdapterError("GATE2_FAILED", f"渲染 HTML 含违禁片段 {bad!r}。")

    out_dir.mkdir(parents=True, exist_ok=True)
    if deps is not None and deps.pdf_renderer is not None:
        pages = deps.pdf_renderer(html_doc, pdf_path, png_path)
    else:
        pages = oa_voucher._default_render_pdf_and_png(
            html_doc,
            pdf_path,
            png_path,
            expected_business_id=business_id if spec.require_business_id_in_pdf else None,
            expected_pages=int(template["expected_pages"]),
        )
    expected_pages = int(template["expected_pages"])
    if pages != expected_pages:
        raise AdapterError(
            "GATE2_FAILED",
            f"生成 PDF 页数 {pages} 与 template.expected_pages ({expected_pages}) 不一致。",
        )
    if not png_path.is_file():
        raise AdapterError("PREVIEW_IMAGE_MISSING", f"渲染完成但未生成预览图：{png_path.name}")
    return {
        "business_id": business_id,
        "applicant": applicant,
        "pages": pages,
        "pdf_path": str(pdf_path),
        "preview_png_path": str(png_path),
    }


def _find_final_approver(detail: dict[str, Any]) -> tuple[str, str]:
    """Return `(user_id, decided_at)` of the chronological final `EXECUTE_TASK_NORMAL + AGREE`."""
    ops = [r for r in (detail.get("operationRecords") or ()) if isinstance(r, dict)]
    agree_ops: list[dict[str, Any]] = []
    for rec in ops:
        rtype = str(rec.get("type") or rec.get("operationType") or "").strip().upper()
        rres = str(rec.get("result") or rec.get("operationResult") or "").strip().upper()
        if rtype == "EXECUTE_TASK_NORMAL" and rres == "AGREE" and str(rec.get("userId") or "").strip():
            agree_ops.append(rec)
    if not agree_ops:
        return "", ""
    agree_ops.sort(
        key=lambda r: (0, oa_voucher._op_date_ms(r.get("date")))
        if oa_voucher._op_date_ms(r.get("date")) is not None
        else (1, 0)
    )
    admins = _admin_uids()
    for rec in reversed(agree_ops):
        aid = str(rec.get("activityId") or "").strip()
        show = str(rec.get("showName") or "").strip()
        uid = str(rec.get("userId") or "").strip()
        if aid == "approver_gm_2" or "终审" in show or uid in admins:
            return uid, str(rec.get("date") or "").strip()
    return "", ""


def _find_refuse_remark(detail: dict[str, Any]) -> str:
    ops = [r for r in (detail.get("operationRecords") or ()) if isinstance(r, dict)]
    ops.sort(
        key=lambda r: (0, oa_voucher._op_date_ms(r.get("date")))
        if oa_voucher._op_date_ms(r.get("date")) is not None
        else (1, 0)
    )
    for rec in reversed(ops):
        rres = str(rec.get("result") or rec.get("operationResult") or "").strip().upper()
        if rres in ("REFUSE", "REJECT"):
            return str(rec.get("remark") or "").strip()
    return ""


def _form_values_map(detail: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in detail.get("formComponentValues") or detail.get("formValueVOS") or ():
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            val = item.get("value")
            if name and val is not None:
                out[name] = str(val)
    return out


def _verify_approval_form_binding(oa_detail: dict[str, Any], sub: dict[str, Any]) -> str | None:
    """Strictly bind an approval instance back to `sub`; return error string or None."""
    tid = str(sub.get("template_id") or "").strip()
    version = str(sub.get("version") or "").strip()
    target_pcode = str(sub.get("process_code") or "").strip()
    expected_sha = str(sub.get("draft_sha256") or "").strip()
    expected_owner = str(sub.get("proposed_by_uid") or "").strip()

    originator_uid = str(
        oa_detail.get("originatorUserId") or oa_detail.get("originatorUserid") or ""
    ).strip()
    if not expected_owner or not originator_uid or originator_uid != expected_owner:
        return f"ORIGINATOR_MISMATCH: expected {expected_owner!r}, got {originator_uid!r}"

    fmap = _form_values_map(oa_detail)
    req_type = fmap.get(REQUEST_TYPE_LABEL, "").strip()
    if req_type not in (APPROVAL_TYPE_NEW, APPROVAL_TYPE_UPDATE):
        return f"OA_REQUEST_TYPE_INVALID: got {req_type!r}"
    detail_text = fmap.get(DETAIL_LABEL, "")
    if not detail_text:
        return "OA_FORM_DETAIL_MISSING: approval instance missing 详细说明 field"
    lines = {line.strip() for line in detail_text.splitlines() if line.strip()}
    if f"模板标识：{tid} (v{version})" not in lines:
        return f"OA_FORM_TEMPLATE_MISMATCH: missing template line for {tid} v{version}"
    if f"目标审批模板：{target_pcode}" not in lines:
        return f"OA_FORM_TARGET_MISMATCH: missing target process_code {target_pcode}"
    if not expected_sha or f"草稿校验SHA-256：{expected_sha}" not in lines:
        return "OA_FORM_SHA_MISMATCH: approval form detail does not bind draft_sha256"
    return None


def _validate_sample_approved(sample_detail: dict[str, Any], expected_process_code: str) -> None:
    sample_pcode = str(sample_detail.get("processCode") or "").strip()
    if sample_pcode != expected_process_code:
        raise AdapterError(
            "SAMPLE_PROCESS_CODE_MISMATCH",
            f"样本审批单模板（{sample_pcode or 'UNKNOWN'}）与 template.process_code（{expected_process_code}）不一致。",
        )
    status = str(sample_detail.get("status") or "").strip().upper()
    proc_result = str(
        sample_detail.get("processInstanceResult") or sample_detail.get("result") or ""
    ).strip().lower()
    if status != "COMPLETED" or proc_result != "agree":
        raise AdapterError(
            "OA_INSTANCE_NOT_APPROVED",
            f"样本单据须为已审批通过（COMPLETED + agree），当前为 {status or 'UNKNOWN'} / {proc_result or 'UNKNOWN'}。",
        )


def _validate_state_preview_png(root: Path, sub: dict[str, Any], tid: str) -> Path:
    expected_sha = str(sub.get("preview_png_sha256") or "").strip().lower()
    if not _SHA256_RE.fullmatch(expected_sha):
        raise AdapterError("PREVIEW_IMAGE_MISSING", "草稿缺少预览图哈希绑定，请重新生成草稿预览。")
    allowed_dir = previews_dir(root).resolve()
    raw_path = Path(str(sub.get("preview_png_state_path") or _state_preview_png_path(root, tid)))
    _assert_not_symlink(raw_path, "预览图")
    resolved = raw_path.resolve()
    if not resolved.is_relative_to(allowed_dir):
        raise AdapterError("PREVIEW_PATH_NOT_ALLOWED", "预览图路径超出受控目录。")
    if not resolved.is_file():
        raise AdapterError("PREVIEW_IMAGE_MISSING", "未找到已验收的预览 PNG，请重新生成草稿预览。")
    if _sha256_bytes(resolved.read_bytes()) != expected_sha:
        raise AdapterError("PREVIEW_IMAGE_TAMPERED", "预览图内容哈希与生成时不一致，请重新调用 oa_template_propose。")
    return resolved


# ---------------------------------------------------------------------------
# Tool 1: oa_template_propose
# ---------------------------------------------------------------------------


def handle_propose(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    deps: WorkflowDeps | None = None,
) -> dict[str, Any]:
    from scripts.ops import verify_template

    require_dm_only(caller, message="自助创建打印模板仅支持在私聊中使用。")
    root = require_state_dir()
    caller_uid = oa_voucher._extract_caller_uid(caller)
    caller_principal = str(caller.get("principal") or "").strip()
    is_admin = _is_caller_admin(caller_uid, caller_principal)
    run_id = str(caller.get("run_id") or "").strip()

    raw_tpl = args.get("template")
    if not isinstance(raw_tpl, dict):
        raise AdapterError("INVALID_TEMPLATE", "template 参数必须为 JSON 对象。")
    sample_id = str(args.get("sample_proc_inst_id") or "").strip()
    if not _PROC_INST_ID_RE.fullmatch(sample_id):
        raise AdapterError("INVALID_PROC_INST_ID", f"无效的样本审批实例 ID：{sample_id!r}")

    tid = _validate_template_id(raw_tpl.get("template_id"))
    sanitized: dict[str, Any] = json.loads(json.dumps(raw_tpl, ensure_ascii=False))
    sanitized["status"] = "draft"
    sanitized["confirmed_by"] = ""
    sanitized["approved_by_msg_id"] = ""

    g1 = verify_template.gate1_static_check(sanitized)
    if not g1["ok"]:
        raise AdapterError("GATE1_FAILED", f"模板静态安全校验未通过：{'；'.join(g1['errors'])}")

    process_code = str(sanitized["process_code"]).strip()
    with file_lock(_lock_file(root)):
        _check_propose_allowed(root, template_id=tid, process_code=process_code, caller_uid=caller_uid, is_admin=is_admin)
        is_update = _check_template_conflict(root, tid, process_code)

    # All slow external I/O & Edge rendering run outside the file lock.
    runner = (deps.dws_runner if deps is not None else None) or oa_voucher._default_dws_runner
    detail = oa_voucher._fetch_oa_detail(sample_id, runner=runner)
    _validate_sample_approved(detail, process_code)
    participants = oa_voucher._collect_participants(detail)
    if caller_uid not in participants and not is_admin:
        raise AdapterError("ACCESS_DENIED", "你不是该样本审批单的发起人、审批人或抄送人，无权用它生成模板预览。")

    resolve_name = oa_voucher._make_name_resolver(runner)
    proposer_name = resolve_name(caller_uid)

    export_root = oa_voucher._export_root().resolve()
    out_dir = export_root / oa_voucher._safe_segment(caller_uid, "user")
    pdf_path = (out_dir / f"draft_{tid}.pdf").resolve()
    png_path = (out_dir / f"draft_{tid}.png").resolve()
    if not pdf_path.is_relative_to(export_root) or not png_path.is_relative_to(export_root):
        raise AdapterError("INVALID_OUTPUT_PATH", "输出文件路径超出允许导出目录。")

    render_info = _render_and_verify_gate2(
        sanitized,
        sample_detail=detail,
        out_dir=out_dir,
        pdf_path=pdf_path,
        png_path=png_path,
        resolve_name=resolve_name,
        deps=deps,
    )
    png_bytes = png_path.read_bytes()
    png_sha256 = _sha256_bytes(png_bytes)
    state_png = _state_preview_png_path(root, tid)
    canon_bytes = _canonical_template_bytes(sanitized)
    draft_sha256 = _sha256_bytes(canon_bytes)
    now_s = _now_iso(deps)

    with file_lock(_lock_file(root)):
        _check_propose_allowed(root, template_id=tid, process_code=process_code, caller_uid=caller_uid, is_admin=is_admin)
        is_update = _check_template_conflict(root, tid, process_code)
        submission = {
            "template_id": tid,
            "process_code": process_code,
            "title": str(sanitized["title"]),
            "version": str(sanitized["version"]),
            "is_update": is_update,
            "status": "draft",
            "draft_sha256": draft_sha256,
            "pdf_path": str(pdf_path),
            "preview_png_path": str(png_path),
            "preview_png_state_path": str(state_png),
            "preview_png_sha256": png_sha256,
            "sample_proc_inst_id": sample_id,
            "sample_business_id": render_info["business_id"],
            "proposed_by_uid": caller_uid,
            "proposed_by_name": proposer_name,
            "proposed_run_id": run_id,
            "proposed_at": now_s,
            "updated_at": now_s,
            "oa_proc_inst_id": "",
            "oa_process_code": "",
            "oa_media_id_v2": "",
            "submitted_at": "",
            "submit_note": "",
            "decided_by_uid": "",
            "decided_by_name": "",
            "decided_at": "",
            "reject_reason": "",
            "notified": False,
        }
        _atomic_write_bytes(state_png, png_bytes)
        _atomic_write_bytes(_draft_path(root, tid), canon_bytes)
        atomic_write_json(_submission_path(root, tid), submission)

    return {
        "ok": True,
        "template_id": tid,
        "process_code": process_code,
        "title": str(sanitized["title"]),
        "is_update": is_update,
        "status": "draft",
        "draft_sha256": draft_sha256,
        "pdf_path": str(pdf_path),
        "preview_png_path": str(png_path),
        "pages": render_info["pages"],
        "next_step": (
            "请先用 read 查看 preview_png_path 肉眼自检，再用 deliver_file 把预览发给对方确认；"
            "对方在下一条私聊消息中明确确认后，再调用 oa_template_submit 提交钉钉审批。"
        ),
    }


# ---------------------------------------------------------------------------
# Tool 2: oa_template_submit
# ---------------------------------------------------------------------------


def handle_submit(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    deps: WorkflowDeps | None = None,
) -> dict[str, Any]:
    from scripts.ops import verify_template

    require_dm_only(caller, message="提交打印模板审批仅支持在私聊中使用。")
    root = require_state_dir()
    caller_uid = oa_voucher._extract_caller_uid(caller)
    caller_principal = str(caller.get("principal") or "").strip()
    is_admin = _is_caller_admin(caller_uid, caller_principal)
    run_id = str(caller.get("run_id") or "").strip()

    tid = _validate_template_id(args.get("template_id"))
    draft_sha_arg = str(args.get("draft_sha256") or "").strip().lower()
    if not _SHA256_RE.fullmatch(draft_sha_arg):
        raise AdapterError("INVALID_DRAFT_SHA256", "draft_sha256 必须是 64 位小写十六进制 SHA-256。")
    note = str(args.get("note") or "").strip()
    if "\n" in note or "\r" in note or len("".join(note.split())) < 4:
        raise AdapterError("INVALID_NOTE", "确认说明 note 必须为单行且不少于 4 个有效字符。")

    runner = (deps.dws_runner if deps is not None else None) or oa_voucher._default_dws_runner
    approval_pcode = _approval_process_code()

    with file_lock(_lock_file(root)):
        sub_file = _submission_path(root, tid)
        draft_file = _draft_path(root, tid)
        if not sub_file.is_file() or not draft_file.is_file():
            raise AdapterError("DRAFT_NOT_FOUND", f"未找到模板草稿：{tid!r}，请先调用 oa_template_propose。")
        sub = _read_json_file(sub_file)

        owner_uid = str(sub.get("proposed_by_uid") or "").strip()
        if not owner_uid or (caller_uid != owner_uid and not is_admin):
            raise AdapterError("ACCESS_DENIED", "只有该草稿的发起人或管理员可以提交审批。")

        proposed_run_id = str(sub.get("proposed_run_id") or "").strip()
        if not proposed_run_id or not run_id or run_id == proposed_run_id:
            raise AdapterError(
                "SAME_TURN_SUBMIT_BLOCKED",
                "禁止在缺少会话轮次标识或同一轮对话中生成草稿后立刻自提交审批，请先让对方确认并在下一条消息中再提交。",
            )

        if (
            sub.get("status") == "pending_approval"
            and sub.get("draft_sha256") == draft_sha_arg
            and str(sub.get("oa_proc_inst_id") or "").strip()
        ):
            return {
                "ok": True,
                "idempotent": True,
                "template_id": tid,
                "status": "pending_approval",
                "oa_proc_inst_id": sub["oa_proc_inst_id"],
                "oa_process_code": sub.get("oa_process_code") or approval_pcode,
                "draft_sha256": draft_sha_arg,
            }

        if str(sub.get("status") or "") not in ("draft", "rejected", "canceled"):
            raise AdapterError("INVALID_SUBMISSION_STATUS", f"当前草稿状态为 {sub.get('status')!r}，不可重复提交。")

        _assert_not_symlink(draft_file, "草稿文件")
        disk_bytes = draft_file.read_bytes()
        if _sha256_bytes(disk_bytes) != draft_sha_arg or sub.get("draft_sha256") != draft_sha_arg:
            raise AdapterError(
                "DRAFT_TAMPERED",
                "模板草稿内容哈希与预览确认版本不一致，请重新调用 oa_template_propose 生成预览。",
            )
        tpl_obj = json.loads(disk_bytes.decode("utf-8-sig"))
        g1 = verify_template.gate1_static_check(tpl_obj)
        if not g1["ok"]:
            raise AdapterError("GATE1_FAILED", f"模板静态校验未通过：{'；'.join(g1['errors'])}")
        is_update = _check_template_conflict(root, tid, str(tpl_obj["process_code"]).strip())
        png_path = _validate_state_preview_png(root, sub, tid)

    # External upload + dept lookup + OA creation run outside the file lock.
    upload_fn = (
        deps.upload_approval_image
        if deps is not None and deps.upload_approval_image is not None
        else (lambda p: _default_upload_approval_image(p, runner=runner))
    )
    media_id_v2 = upload_fn(png_path)
    if not isinstance(media_id_v2, str) or not media_id_v2.strip():
        raise AdapterError("IMAGE_UPLOAD_FAILED", "预览图上传未返回有效的 mediaIdV2。")
    media_id_v2 = media_id_v2.strip()

    dept_fn = (
        deps.lookup_user_dept_id
        if deps is not None and deps.lookup_user_dept_id is not None
        else (lambda uid: _default_lookup_user_dept_id(uid, runner=runner))
    )
    dept_id = int(dept_fn(owner_uid))

    req_type = APPROVAL_TYPE_UPDATE if is_update else APPROVAL_TYPE_NEW
    summary = f"{req_type}：{tpl_obj['title']}（{tid} v{tpl_obj['version']}）"[:80]
    detail_lines = [
        f"模板标识：{tid} (v{tpl_obj['version']})",
        f"目标审批模板：{tpl_obj['process_code']}",
        f"凭证抬头：{tpl_obj['org_name']} / {tpl_obj['title']}",
        f"样本单号：{sub.get('sample_business_id') or sub.get('sample_proc_inst_id')}",
        f"草稿校验SHA-256：{draft_sha_arg}",
        f"申请人：{sub.get('proposed_by_name') or owner_uid}",
    ]
    if caller_uid != owner_uid:
        detail_lines.append(f"代提操作人：{caller_uid}")
    detail_lines.extend(
        [
            f"确认说明：{note}",
            "自动门禁：Gate1 静态安全校验已通过；Gate2 样本单真机预览已生成。",
            "审批通过后系统将自动校验并热生效，无需重启服务。",
        ]
    )
    form_values = [
        {"name": REQUEST_TYPE_LABEL, "value": req_type},
        {"name": SUMMARY_LABEL, "value": summary},
        {"name": DETAIL_LABEL, "value": "\n".join(detail_lines)},
        {"name": PREVIEW_IMG_LABEL, "value": json.dumps([media_id_v2])},
    ]

    create_fn = (
        deps.create_oa_instance
        if deps is not None and deps.create_oa_instance is not None
        else (lambda u, d, pc, fv: _default_create_oa_instance(u, d, pc, fv, deps=deps))
    )
    oa_inst_id = create_fn(owner_uid, dept_id, approval_pcode, form_values)
    now_s = _now_iso(deps)

    with file_lock(_lock_file(root)):
        cur_sub = _read_json_file(sub_file)
        if (
            cur_sub.get("status") == "pending_approval"
            and cur_sub.get("draft_sha256") == draft_sha_arg
            and str(cur_sub.get("oa_proc_inst_id") or "").strip()
        ):
            existing_id = str(cur_sub["oa_proc_inst_id"])
            res_dup: dict[str, Any] = {
                "ok": True,
                "idempotent": True,
                "template_id": tid,
                "status": "pending_approval",
                "oa_proc_inst_id": existing_id,
                "oa_process_code": cur_sub.get("oa_process_code") or approval_pcode,
                "draft_sha256": cur_sub.get("draft_sha256"),
            }
            if existing_id != oa_inst_id:
                res_dup["orphaned_oa_proc_inst_id"] = oa_inst_id
            return res_dup
        if cur_sub.get("draft_sha256") != draft_sha_arg or str(cur_sub.get("status") or "") not in (
            "draft",
            "rejected",
            "canceled",
        ):
            raise AdapterError("STATE_CHANGED_CONCURRENTLY", f"提交期间草稿状态已变更，请重新检查（审批单号：{oa_inst_id}）。")
        cur_sub.update(
            {
                "is_update": is_update,
                "status": "pending_approval",
                "oa_proc_inst_id": oa_inst_id,
                "oa_process_code": approval_pcode,
                "oa_media_id_v2": media_id_v2,
                "submitted_at": now_s,
                "updated_at": now_s,
                "submit_note": note,
                "decided_by_uid": "",
                "decided_by_name": "",
                "decided_at": "",
                "reject_reason": "",
                "notified": False,
            }
        )
        atomic_write_json(sub_file, cur_sub)

    return {
        "ok": True,
        "idempotent": False,
        "template_id": tid,
        "status": "pending_approval",
        "oa_proc_inst_id": oa_inst_id,
        "oa_process_code": approval_pcode,
        "approval_chain": "直属主管审批 → 马总终审",
        "draft_sha256": draft_sha_arg,
        "message": f"已发起钉钉审批（单号：{oa_inst_id}，含预览图）。审批通过后系统会自动热生效并通知你。",
    }


# ---------------------------------------------------------------------------
# Sync / Auto-promotion & Tool 3: oa_template_status
# ---------------------------------------------------------------------------


def sync_submission(
    root: Path,
    template_id: str,
    *,
    deps: WorkflowDeps | None = None,
    notify: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Poll DingTalk for one submission; auto-promote on verified admin `COMPLETED + agree`."""
    from scripts.ops import verify_template

    tid = _validate_template_id(template_id)
    runner = (deps.dws_runner if deps is not None else None) or oa_voucher._default_dws_runner
    detail_fn = (
        deps.get_oa_instance_detail
        if deps is not None and deps.get_oa_instance_detail is not None
        else (lambda iid: _default_get_oa_instance_detail(iid, deps=deps))
    )

    with file_lock(_lock_file(root)):
        sub_file = _submission_path(root, tid)
        if not sub_file.is_file():
            return {"template_id": tid, "action": "missing"}
        sub = _read_json_file(sub_file)

    cur_status = str(sub.get("status") or "").strip()
    outcome: dict[str, Any] = {"template_id": tid, "previous_status": cur_status, "action": "unchanged"}
    pending_notify_sub: dict[str, Any] | None = None

    if cur_status == "pending_approval":
        oa_inst_id = str(sub.get("oa_proc_inst_id") or "").strip()
        expected_oa_pcode = str(sub.get("oa_process_code") or "").strip() or _approval_process_code()
        if not _PROC_INST_ID_RE.fullmatch(oa_inst_id):
            return {"template_id": tid, "action": "error", "error": "invalid oa_proc_inst_id in submission"}

        # External HTTP/dws calls run outside the file lock.
        oa_detail = detail_fn(oa_inst_id)
        returned_pcode = str(oa_detail.get("processCode") or "").strip()
        if not returned_pcode:
            # v1.0 OpenAPI omits processCode; cross-check via dws oa approval detail (fail-closed).
            try:
                cli_detail = oa_voucher._fetch_oa_detail(oa_inst_id, runner=runner)
                returned_pcode = str(cli_detail.get("processCode") or "").strip()
            except AdapterError as exc:
                return {"template_id": tid, "action": "error", "error": f"PROCESS_CODE_UNVERIFIABLE: {exc.message}"}
        if not returned_pcode or returned_pcode != expected_oa_pcode:
            return {
                "template_id": tid,
                "action": "error",
                "error": f"PROCESS_CODE_MISMATCH: expected {expected_oa_pcode}, got {returned_pcode or 'EMPTY'}",
            }

        bind_err = _verify_approval_form_binding(oa_detail, sub)
        if bind_err:
            return {"template_id": tid, "action": "error", "error": bind_err}

        inst_status = str(oa_detail.get("status") or "").strip().upper()
        inst_result = str(
            oa_detail.get("processInstanceResult") or oa_detail.get("result") or ""
        ).strip().lower()
        now_s = _now_iso(deps)

        if inst_status == "COMPLETED" and inst_result == "agree":
            approver_uid, decided_at = _find_final_approver(oa_detail)
            if not approver_uid:
                return {
                    "template_id": tid,
                    "action": "error",
                    "error": "FINAL_APPROVER_MISSING: no verified EXECUTE_TASK_NORMAL + AGREE final approver",
                }
            if approver_uid not in _admin_uids():
                return {
                    "template_id": tid,
                    "action": "error",
                    "error": f"FINAL_APPROVER_NOT_ADMIN: approver {approver_uid!r} is not an authorized final approver",
                }

            draft_file = _draft_path(root, tid)
            _assert_not_symlink(draft_file, "草稿文件")
            if not draft_file.is_file():
                return {"template_id": tid, "action": "error", "error": "DRAFT_MISSING"}
            expected_sha = str(sub.get("draft_sha256") or "").strip()
            disk_bytes = draft_file.read_bytes()
            if _sha256_bytes(disk_bytes) != expected_sha:
                return {
                    "template_id": tid,
                    "action": "error",
                    "error": "DRAFT_TAMPERED: draft file sha256 changed after approval submission",
                }
            if dry_run:
                return {"template_id": tid, "action": "would_promote", "oa_proc_inst_id": oa_inst_id}

            sample_id = str(sub.get("sample_proc_inst_id") or "").strip()
            if not _PROC_INST_ID_RE.fullmatch(sample_id):
                return {"template_id": tid, "action": "error", "error": "SAMPLE_ID_INVALID: missing sample_proc_inst_id"}

            resolve_name = oa_voucher._make_name_resolver(runner)
            approver_name = resolve_name(approver_uid)

            tpl_obj = json.loads(disk_bytes.decode("utf-8-sig"))
            promoted = dict(tpl_obj)
            promoted["status"] = "active"
            promoted["confirmed_by"] = approver_name
            promoted["approved_by_msg_id"] = f"oa:{oa_inst_id}"

            g1 = verify_template.gate1_static_check(promoted)
            if not g1["ok"]:
                return {"template_id": tid, "action": "error", "error": f"GATE1_FAILED: {g1['errors']}"}

            sample_detail = oa_voucher._fetch_oa_detail(sample_id, runner=runner)
            _validate_sample_approved(sample_detail, str(promoted["process_code"]).strip())
            work_dir = oa_voucher._export_root().resolve() / oa_voucher._safe_segment(
                str(sub.get("proposed_by_uid") or "system")
            )
            _render_and_verify_gate2(
                promoted,
                sample_detail=sample_detail,
                out_dir=work_dir,
                pdf_path=work_dir / f"active_{tid}.pdf",
                png_path=work_dir / f"active_{tid}.png",
                resolve_name=resolve_name,
                deps=deps,
            )

            with file_lock(_lock_file(root)):
                cur_sub = _read_json_file(sub_file)
                if cur_sub.get("status") != "pending_approval" or cur_sub.get("draft_sha256") != expected_sha:
                    return {"template_id": tid, "action": "unchanged", "status": cur_sub.get("status")}
                draft_file_locked = _draft_path(root, tid)
                _assert_not_symlink(draft_file_locked, "草稿文件")
                if not draft_file_locked.is_file():
                    return {"template_id": tid, "action": "error", "error": "DRAFT_MISSING"}
                if _sha256_bytes(draft_file_locked.read_bytes()) != expected_sha:
                    return {"template_id": tid, "action": "error", "error": "DRAFT_TAMPERED"}
                _check_template_conflict(root, tid, str(promoted["process_code"]).strip())
                target_active = _active_path(root, tid)
                g3 = verify_template.gate3_regression_check(
                    active_dir(root),
                    candidate_template=promoted,
                    candidate_path=target_active,
                )
                if not g3["ok"]:
                    return {"template_id": tid, "action": "error", "error": f"GATE3_FAILED: {g3['errors']}"}
                if target_active.is_file():
                    old_obj = _read_json_file(target_active)
                    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
                    bak_path = history_dir(root) / f"{tid}-v{old_obj.get('version', '0.0.0')}-{ts}.json"
                    _atomic_write_bytes(bak_path, target_active.read_bytes())
                _atomic_write_bytes(target_active, _canonical_template_bytes(promoted))
                cur_sub.update(
                    {
                        "status": "approved",
                        "decided_by_uid": approver_uid,
                        "decided_by_name": approver_name,
                        "decided_at": decided_at or now_s,
                        "updated_at": now_s,
                        "reject_reason": "",
                        "notified": False,
                    }
                )
                atomic_write_json(sub_file, cur_sub)
                pending_notify_sub = dict(cur_sub)
            outcome = {
                "template_id": tid,
                "action": "promoted",
                "status": "approved",
                "confirmed_by": approver_name,
                "oa_proc_inst_id": oa_inst_id,
            }
        elif inst_status == "COMPLETED" and inst_result in ("refuse", "reject"):
            if dry_run:
                return {"template_id": tid, "action": "would_reject", "oa_proc_inst_id": oa_inst_id}
            reason = _find_refuse_remark(oa_detail)
            with file_lock(_lock_file(root)):
                cur_sub = _read_json_file(sub_file)
                if cur_sub.get("status") == "pending_approval":
                    cur_sub.update(
                        {
                            "status": "rejected",
                            "decided_at": now_s,
                            "updated_at": now_s,
                            "reject_reason": reason,
                            "notified": False,
                        }
                    )
                    atomic_write_json(sub_file, cur_sub)
                    pending_notify_sub = dict(cur_sub)
            outcome = {"template_id": tid, "action": "rejected", "status": "rejected", "reject_reason": reason}
        elif inst_status in ("TERMINATED", "CANCELED"):
            if dry_run:
                return {"template_id": tid, "action": "would_cancel", "oa_proc_inst_id": oa_inst_id}
            with file_lock(_lock_file(root)):
                cur_sub = _read_json_file(sub_file)
                if cur_sub.get("status") == "pending_approval":
                    cur_sub.update(
                        {
                            "status": "canceled",
                            "decided_at": now_s,
                            "updated_at": now_s,
                            "notified": False,
                        }
                    )
                    atomic_write_json(sub_file, cur_sub)
                    pending_notify_sub = dict(cur_sub)
            outcome = {"template_id": tid, "action": "canceled", "status": "canceled"}
        else:
            outcome = {
                "template_id": tid,
                "action": "still_pending",
                "status": "pending_approval",
                "oa_status": inst_status,
                "oa_proc_inst_id": oa_inst_id,
            }
    elif cur_status in ("approved", "rejected", "canceled") and not sub.get("notified"):
        pending_notify_sub = dict(sub)

    if notify and not dry_run and pending_notify_sub is not None and not pending_notify_sub.get("notified"):
        proposer_uid = str(pending_notify_sub.get("proposed_by_uid") or "").strip()
        if proposer_uid:
            st = str(pending_notify_sub.get("status") or "")
            if st == "approved":
                msg = (
                    f"你提交的打印模板「{pending_notify_sub.get('title') or tid}」（{tid}）已审批通过"
                    f"（审批人：{pending_notify_sub.get('decided_by_name') or '管理员'}，单号：{pending_notify_sub.get('oa_proc_inst_id')}），"
                    "现已自动生效，以后直接转发该类审批卡片即可套打。"
                )
            elif st == "rejected":
                reason = str(pending_notify_sub.get("reject_reason") or "").strip()
                msg = (
                    f"你提交的打印模板「{pending_notify_sub.get('title') or tid}」（{tid}）审批未通过"
                    f"（单号：{pending_notify_sub.get('oa_proc_inst_id')}）"
                    + (f"，原因：{reason}。" if reason else "。")
                    + "原草稿已保留，调整后可重新预览并提交。"
                )
            else:
                msg = (
                    f"你提交的打印模板「{pending_notify_sub.get('title') or tid}」（{tid}）审批单已撤销"
                    f"（单号：{pending_notify_sub.get('oa_proc_inst_id')}），草稿已保留。"
                )
            send_fn = (
                deps.send_dm_notification
                if deps is not None and deps.send_dm_notification is not None
                else (lambda u, m: _default_send_dm_notification(u, m, deps=deps))
            )
            try:
                sent = bool(send_fn(proposer_uid, msg))
            except AdapterError as exc:
                outcome["notified"] = False
                outcome["notify_error"] = str(exc)
            else:
                if sent:
                    with file_lock(_lock_file(root)):
                        latest = _read_json_file(sub_file)
                        if latest.get("oa_proc_inst_id") == pending_notify_sub.get("oa_proc_inst_id"):
                            latest["notified"] = True
                            latest["updated_at"] = _now_iso(deps)
                            atomic_write_json(sub_file, latest)
                    outcome["notified"] = True
                else:
                    outcome["notified"] = False
                    outcome["notify_error"] = "send_dm_notification returned False"

    return outcome


def try_sync_pending_for_process_code(
    process_code: str,
    *,
    deps: WorkflowDeps | None = None,
) -> dict[str, Any] | None:
    """Sync matching `pending_approval` submissions when `handle_render` hits an unknown code."""
    root = state_templates_root()
    if root is None or not root.is_dir():
        return None
    try:
        subs = _iter_submissions(root)
    except AdapterError as exc:
        return {"template_id": "", "action": "error", "error": str(exc)}

    last_res: dict[str, Any] | None = None
    for sub in subs:
        if str(sub.get("process_code") or "").strip() != process_code:
            continue
        if str(sub.get("status") or "").strip() != "pending_approval":
            continue
        try:
            res = sync_submission(root, str(sub["template_id"]), deps=deps, notify=False)
        except AdapterError as exc:
            last_res = {"template_id": str(sub["template_id"]), "action": "error", "error": str(exc)}
            continue
        if res.get("action") in ("promoted", "still_pending"):
            return res
        last_res = res
    return last_res


def _list_active_templates_summary(root: Path | None) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    sources: list[tuple[str, Path]] = [("repo", oa_voucher._templates_dir())]
    if root is not None:
        sources.append(("self_service", active_dir(root)))
    for source_name, d in sources:
        items, _ = _scan_active_entries(d)
        for obj in items:
            tid = str(obj["template_id"]).strip()
            by_id[tid] = {
                "template_id": tid,
                "process_code": str(obj.get("process_code") or ""),
                "title": str(obj.get("title") or ""),
                "version": str(obj.get("version") or ""),
                "org_name": str(obj.get("org_name") or ""),
                "source": source_name,
                "confirmed_by": str(obj.get("confirmed_by") or ""),
                "approved_by_msg_id": str(obj.get("approved_by_msg_id") or ""),
            }
    return sorted(by_id.values(), key=lambda x: x["template_id"])


def _load_active_template_by_id(root: Path | None, template_id: str) -> dict[str, Any] | None:
    found: dict[str, Any] | None = None
    sources: list[Path] = [oa_voucher._templates_dir()]
    if root is not None:
        sources.append(active_dir(root))
    for d in sources:
        items, _ = _scan_active_entries(d)
        for obj in items:
            if str(obj["template_id"]).strip() == template_id:
                found = json.loads(json.dumps(obj, ensure_ascii=False))
    return found


def handle_status(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    deps: WorkflowDeps | None = None,
) -> dict[str, Any]:
    require_dm_only(caller, message="查询打印模板审批状态仅支持在私聊中使用。")
    caller_uid = oa_voucher._extract_caller_uid(caller)
    caller_principal = str(caller.get("principal") or "").strip()
    is_admin = _is_caller_admin(caller_uid, caller_principal)
    root = state_templates_root()
    filter_tid = str(args.get("template_id") or "").strip()
    if filter_tid:
        filter_tid = _validate_template_id(filter_tid)
    do_sync = bool(args.get("sync", True))

    sync_results: list[dict[str, Any]] = []
    visible_submissions: list[dict[str, Any]] = []
    if root is not None and root.is_dir():
        for sub in _iter_submissions(root):
            tid = str(sub.get("template_id") or "")
            if filter_tid and tid != filter_tid:
                continue
            if not is_admin and str(sub.get("proposed_by_uid") or "").strip() != caller_uid:
                continue
            cur_sub = sub
            if do_sync and str(sub.get("status") or "").strip() == "pending_approval":
                try:
                    sync_results.append(sync_submission(root, tid, deps=deps, notify=False))
                except AdapterError as exc:
                    sync_results.append({"template_id": tid, "action": "error", "error": str(exc)})
                with file_lock(_lock_file(root)):
                    cur_sub = _read_json_file(_submission_path(root, tid))
            visible_submissions.append(
                {
                    "template_id": tid,
                    "process_code": cur_sub.get("process_code"),
                    "title": cur_sub.get("title"),
                    "version": cur_sub.get("version"),
                    "status": cur_sub.get("status"),
                    "draft_sha256": cur_sub.get("draft_sha256"),
                    "oa_proc_inst_id": cur_sub.get("oa_proc_inst_id"),
                    "proposed_by_name": cur_sub.get("proposed_by_name"),
                    "decided_by_name": cur_sub.get("decided_by_name"),
                    "reject_reason": cur_sub.get("reject_reason"),
                    "updated_at": cur_sub.get("updated_at"),
                }
            )

    result: dict[str, Any] = {
        "ok": True,
        "state_dir_configured": root is not None,
        "active_templates": _list_active_templates_summary(root),
        "submissions": visible_submissions,
        "sync_results": sync_results,
    }
    if filter_tid:
        result["active_template"] = _load_active_template_by_id(root, filter_tid)
    return result


def workflow_tool_specs(lock_name: str) -> list[dict[str, Any]]:
    return [
        {
            "name": PROPOSE_TOOL,
            "action": PROPOSE_TOOL,
            "lock": lock_name,
            "description": (
                "自助创建或升级声明式 OA 打印模板草稿（DM-only）：校验 Gate 1 安全规则与样本审批单"
                "（须 COMPLETED + agree 且调用者为参与者/管理员），调用无头 Edge + PyMuPDF 生成真实预览 PDF/PNG。"
                "严禁在会话目录自造脚本；生成后请先用 read 验收预览图并 deliver_file 发给对方确认。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["template", "sample_proc_inst_id"],
                "properties": {
                    "template": {
                        "type": "object",
                        "description": (
                            "符合 templates/schema/oa_voucher.schema.json 的声明式模板 JSON。"
                            "修改现有模板时请先调 oa_template_status(template_id=...) 获取 active_template 完整底稿再微调；"
                            "新建 OA 单模板优先用 layout_kind='generic_kv_table'。"
                            "status/confirmed_by/approved_by_msg_id 由服务端自动清零为草稿。"
                        ),
                        "required": [
                            "template_id",
                            "version",
                            "process_code",
                            "voucher_type",
                            "title",
                            "org_name",
                            "page_orientation",
                            "expected_pages",
                            "layout_kind",
                            "fields",
                            "detail_table",
                            "approval_slots",
                        ],
                        "properties": {
                            "template_id": {"type": "string", "description": "小写字母开头、仅含 [a-z0-9_]（2..64 字符）。"},
                            "version": {"type": "string", "description": "语义化版本号 X.Y.Z（如 1.0.1）。"},
                            "process_code": {"type": "string", "description": "钉钉 OA 审批流 processCode（PROC-...）。"},
                            "voucher_type": {"type": "string", "description": "逻辑单据类型标识（[a-z][a-z0-9_]{1,63}）。"},
                            "title": {"type": "string", "description": "凭证中文标题（不含斜杠或控制字符，1..64 字）。"},
                            "org_name": {"type": "string", "description": "公司抬头名称（须在允许的法人白名单内）。"},
                            "page_orientation": {"type": "string", "enum": ["portrait", "landscape"]},
                            "expected_pages": {"type": "integer", "minimum": 1, "maximum": 20},
                            "require_business_id_in_pdf": {"type": "boolean"},
                            "layout_kind": {
                                "type": "string",
                                "enum": [
                                    "payment_grid",
                                    "reimbursement_grid",
                                    "material_issue_grid",
                                    "generic_kv_table",
                                ],
                                "description": "渲染器绑定类型；新建审批单模板优先使用 generic_kv_table。",
                            },
                            "fields": {
                                "type": "array",
                                "description": "主表字段列表（至少 1 项）。",
                                "items": {
                                    "type": "object",
                                    "required": ["key", "label", "kind", "required"],
                                    "properties": {
                                        "key": {"type": "string"},
                                        "label": {"type": "string"},
                                        "kind": {
                                            "type": "string",
                                            "enum": [
                                                "text",
                                                "multiline",
                                                "date",
                                                "money",
                                                "amount_upper",
                                                "user",
                                                "dept",
                                                "business_id",
                                                "status",
                                                "count",
                                            ],
                                        },
                                        "required": {"type": "boolean"},
                                        "form_names": {"type": "array", "items": {"type": "string"}},
                                        "span": {"type": "integer", "enum": [1, 2]},
                                        "ext_upper_from": {"type": "string"},
                                        "fallback": {"type": "string"},
                                    },
                                },
                            },
                            "detail_table": {
                                "description": (
                                    "无明细表传 null；有明细表传对象："
                                    "{form_names: [...], columns: [{key, label, match_labels?, match_keys?, "
                                    "kind?: text|money|user, align?: left|center|right, width_pct?}], "
                                    "title?, min_rows?, show_total?, total_label?, total_column_key?}。"
                                ),
                            },
                            "approval_slots": {
                                "type": "array",
                                "description": "底部审批签字栏列表；可为空数组。",
                                "items": {
                                    "type": "object",
                                    "required": ["label", "match_keywords"],
                                    "properties": {
                                        "label": {"type": "string"},
                                        "match_keywords": {"type": "array", "items": {"type": "string"}},
                                        "exclude_keywords": {"type": "array", "items": {"type": "string"}},
                                    },
                                },
                            },
                        },
                    },
                    "sample_proc_inst_id": {
                        "type": "string",
                        "description": "同流程已审批通过的真实钉钉审批实例 ID，用于真机渲染预览。",
                    },
                },
            },
        },
        {
            "name": SUBMIT_TOOL,
            "action": SUBMIT_TOOL,
            "lock": lock_name,
            "description": (
                "将对方已肉眼确认的打印模板草稿（须在下一轮消息中）上传预览图并发起钉钉"
                "「AI助手权限与操作审批」（直属主管审批 → 马总终审）。"
                "严格校验 draft_sha256、预览图哈希与防同轮自提交。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["template_id", "draft_sha256", "note"],
                "properties": {
                    "template_id": {"type": "string", "description": "草稿 template_id。"},
                    "draft_sha256": {"type": "string", "description": "oa_template_propose 返回的 64 位 SHA-256。"},
                    "note": {"type": "string", "description": "单行确认说明（不少于 4 个有效字符）。"},
                },
            },
        },
        {
            "name": STATUS_TOOL,
            "action": STATUS_TOOL,
            "lock": lock_name,
            "description": (
                "查询当前生效的 OA 打印模板清单（含基线与自助审批生效模板）及本人提交的草稿/待审单状态；"
                "传入 template_id 时额外返回该生效模板的完整声明式 JSON（active_template），修改现有模板时直接取出底稿微调后再调 oa_template_propose。"
                "默认即时向钉钉拉取待审单进度，审批通过则自动过门禁热生效。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "template_id": {
                        "type": "string",
                        "description": "可选：仅查看指定 template_id；传入时额外返回完整 active_template JSON 底稿。",
                    },
                    "sync": {"type": "boolean", "description": "可选：是否即时向钉钉同步待审状态（默认 true）。"},
                },
            },
        },
    ]
