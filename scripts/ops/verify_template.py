#!/usr/bin/env python3
"""4-gate automatic verifier, promoter, and rollback tool for OA voucher templates.

Pure stdlib implementation (zero third-party runtime dependencies).

Gates:
  1. Static schema + security check (required keys, enums, patterns, allowed org_name,
     blocks `<script`, `javascript:`, `../`, and AI disclaimer footnotes).
  2. Golden Replay render check (with `--fixture` or `--instance-id`): renders using
     `adapters.docs.oa_voucher`, verifies business_id/applicant/approver Chinese names,
     zero leaked bare numeric UIDs (>= 8 digits), and verifies PDF page count when
     Edge + (pymupdf|pypdf) are available (otherwise reports
     `pdf_check="skipped_no_renderer"`, failing if `--require-pdf` is set).
  3. Existing active template regression (no duplicate `process_code` or `template_id`,
     all `status == "active"` templates in the same directory pass Gate 1).
  4. Promote (`--promote`) backs up original JSON to `.history/` and atomically writes
     `status: "active"` + `confirmed_by` + `approved_by_msg_id`; rollback (`--rollback`)
     atomically restores the latest backup from `.history/`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._tool_compat import replace_file_atomic  # noqa: E402
from adapters._two_phase import AdapterError, file_lock  # noqa: E402
from adapters.docs import oa_voucher  # noqa: E402

DEFAULT_ALLOWED_ORG_NAMES = (
    "杭州罗孚音响有限公司",
    "杭州杭咖科技有限公司",
    "迈旭",
)
REQUIRED_TOP_KEYS = (
    "template_id",
    "version",
    "status",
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
    "confirmed_by",
    "approved_by_msg_id",
)
OPTIONAL_TOP_KEYS = frozenset({"require_business_id_in_pdf"})
VALID_STATUSES = frozenset({"draft", "verified", "active", "deprecated"})
VALID_ORIENTATIONS = frozenset({"portrait", "landscape"})
VALID_LAYOUT_KINDS = frozenset(oa_voucher.SUPPORTED_LAYOUT_KINDS)
VALID_FIELD_KINDS = frozenset(
    {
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
    }
)
VALID_COL_KINDS = frozenset({"text", "money", "user"})
VALID_COL_ALIGNS = frozenset({"left", "center", "right"})

_TEMPLATE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_WIN_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)
_BAD_TITLE_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_FIELD_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_PROCESS_CODE_RE = re.compile(r"^PROC-[A-Za-z0-9-]+$")
_NUMERIC_UID_RE = re.compile(r"^\d{8,}$")
_NUMERIC_UID_TOKEN_RE = re.compile(r"(?<!\d)\d{8,}(?!\d)")

_FORBIDDEN_SUBSTRINGS = (
    "<script",
    "<img",
    "<iframe",
    "onerror=",
    "data:text/html",
    "javascript:",
    "../",
    "..\\",
    "按钉钉审批要素生成",
    "以原件手填为准",
    "免责声明",
    "本单由ai生成",
    "本单由系统自动生成",
    "ai生成仅供参考",
)
_HTML_FORBIDDEN_SUBSTRINGS = (
    "<script",
    "<img",
    "<iframe",
    "onerror=",
    "data:text/html",
    "javascript:",
    "按钉钉审批要素生成",
    "以原件手填为准",
    "免责声明",
    "本单由ai生成",
    "本单由系统自动生成",
    "ai生成仅供参考",
)


def _allowed_org_names() -> frozenset[str]:
    raw = os.environ.get("NUVO_ALLOWED_ORG_NAMES")
    if raw is None or not raw.strip():
        return frozenset(DEFAULT_ALLOWED_ORG_NAMES)
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _default_templates_dir() -> Path:
    return oa_voucher._templates_dir()


def _iter_strings(obj: Any, path: str = "$") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(obj, str):
        found.append((path, obj))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(_iter_strings(item, f"{path}[{idx}]"))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            found.extend(_iter_strings(v, f"{path}.{k}"))
    return found


def gate1_static_check(
    template: Any,
    *,
    allowed_orgs: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Validate template structure, enums, org_name whitelist, and forbidden strings."""
    errors: list[str] = []
    if not isinstance(template, dict):
        return {"ok": False, "errors": ["template root must be a JSON object"]}

    required_set = set(REQUIRED_TOP_KEYS)
    missing = [k for k in REQUIRED_TOP_KEYS if k not in template]
    if missing:
        errors.append(f"missing required keys: {missing}")
    unknown = sorted(set(template.keys()) - (required_set | OPTIONAL_TOP_KEYS))
    if unknown:
        errors.append(f"unknown top-level keys: {unknown}")

    tid = template.get("template_id")
    if not isinstance(tid, str) or not _TEMPLATE_ID_RE.fullmatch(tid) or tid in _WIN_RESERVED_NAMES:
        errors.append(f"invalid template_id: {tid!r}")

    ver = template.get("version")
    if not isinstance(ver, str) or not _VERSION_RE.fullmatch(ver):
        errors.append(f"invalid version (expected X.Y.Z): {ver!r}")

    status = template.get("status")
    if not isinstance(status, str) or status not in VALID_STATUSES:
        errors.append(f"invalid status: {status!r} (allowed: {sorted(VALID_STATUSES)})")

    pcode = template.get("process_code")
    if not isinstance(pcode, str) or not _PROCESS_CODE_RE.fullmatch(pcode):
        errors.append(f"invalid process_code: {pcode!r}")

    vtype = template.get("voucher_type")
    if not isinstance(vtype, str) or not _TEMPLATE_ID_RE.fullmatch(vtype):
        errors.append(f"invalid voucher_type: {vtype!r}")

    title = template.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > 64:
        errors.append(f"invalid title: {title!r}")
    elif _BAD_TITLE_CHARS_RE.search(title):
        errors.append(f"title contains forbidden path/control characters: {title!r}")

    org = template.get("org_name")
    orgs = allowed_orgs if allowed_orgs is not None else _allowed_org_names()
    if not isinstance(org, str) or not org.strip():
        errors.append(f"invalid org_name: {org!r}")
    elif org.strip() not in orgs:
        errors.append(f"org_name {org!r} is not in allowed whitelist: {sorted(orgs)}")

    orient = template.get("page_orientation")
    if not isinstance(orient, str) or orient not in VALID_ORIENTATIONS:
        errors.append(f"invalid page_orientation: {orient!r} (allowed: {sorted(VALID_ORIENTATIONS)})")

    exp_pages = template.get("expected_pages")
    if isinstance(exp_pages, bool) or not isinstance(exp_pages, int) or not (1 <= exp_pages <= 20):
        errors.append(f"invalid expected_pages (expected int 1..20): {exp_pages!r}")

    if "require_business_id_in_pdf" in template and not isinstance(
        template["require_business_id_in_pdf"], bool
    ):
        errors.append(
            f"require_business_id_in_pdf must be boolean: {template['require_business_id_in_pdf']!r}"
        )

    layout = template.get("layout_kind")
    if not isinstance(layout, str) or layout not in VALID_LAYOUT_KINDS:
        errors.append(f"invalid layout_kind: {layout!r} (allowed: {sorted(VALID_LAYOUT_KINDS)})")

    if status == "active":
        if not isinstance(template.get("confirmed_by"), str) or not str(template.get("confirmed_by")).strip():
            errors.append("active template must have non-empty confirmed_by")
        if (
            not isinstance(template.get("approved_by_msg_id"), str)
            or not str(template.get("approved_by_msg_id")).strip()
        ):
            errors.append("active template must have non-empty approved_by_msg_id")

    fields = template.get("fields")
    if not isinstance(fields, list) or not fields:
        errors.append("fields must be a non-empty list")
    else:
        seen_field_keys: set[str] = set()
        field_kinds_by_key: dict[str, str] = {}
        ext_upper_refs: list[tuple[int, Any]] = []
        for idx, fld in enumerate(fields):
            if not isinstance(fld, dict):
                errors.append(f"fields[{idx}] must be an object")
                continue
            fkey = fld.get("key")
            fkind = fld.get("kind")
            if not isinstance(fkey, str) or not _FIELD_KEY_RE.fullmatch(fkey):
                errors.append(f"fields[{idx}].key invalid: {fkey!r}")
            elif fkey in seen_field_keys:
                errors.append(f"duplicate field key: {fkey!r}")
            else:
                seen_field_keys.add(fkey)
                if isinstance(fkind, str):
                    field_kinds_by_key[fkey] = fkind
            flbl = fld.get("label")
            if not isinstance(flbl, str) or not flbl.strip():
                errors.append(f"fields[{idx}].label must be non-empty string")
            if not isinstance(fkind, str) or fkind not in VALID_FIELD_KINDS:
                errors.append(f"fields[{idx}].kind invalid: {fkind!r} (allowed: {sorted(VALID_FIELD_KINDS)})")
            if not isinstance(fld.get("required"), bool):
                errors.append(f"fields[{idx}].required must be boolean")
            if "span" in fld and (
                isinstance(fld["span"], bool)
                or not isinstance(fld["span"], int)
                or fld["span"] not in (1, 2)
            ):
                errors.append(f"fields[{idx}].span must be int 1 or 2")
            if "form_names" in fld and (
                not isinstance(fld["form_names"], list)
                or not all(isinstance(x, str) and x.strip() for x in fld["form_names"])
            ):
                errors.append(f"fields[{idx}].form_names must be list of non-empty strings")
            if "ext_upper_from" in fld:
                ext_upper_refs.append((idx, fld["ext_upper_from"]))
        for idx, ref in ext_upper_refs:
            if not isinstance(ref, str) or not ref.strip():
                errors.append(f"fields[{idx}].ext_upper_from must be non-empty string")
            elif ref.strip() not in field_kinds_by_key:
                errors.append(f"fields[{idx}].ext_upper_from references unknown field: {ref!r}")
            elif field_kinds_by_key[ref.strip()] != "money":
                errors.append(
                    f"fields[{idx}].ext_upper_from must reference a 'money' field: {ref!r}"
                )

    table = template.get("detail_table")
    if table is not None:
        if not isinstance(table, dict):
            errors.append("detail_table must be an object or null")
        else:
            fnames = table.get("form_names")
            if not isinstance(fnames, list) or not fnames or not all(
                isinstance(x, str) and x.strip() for x in fnames
            ):
                errors.append("detail_table.form_names must be non-empty list of strings")
            if "min_rows" in table:
                mr = table["min_rows"]
                if isinstance(mr, bool) or not isinstance(mr, int) or not (0 <= mr <= 30):
                    errors.append(f"detail_table.min_rows must be int 0..30: {mr!r}")
            if "show_total" in table and not isinstance(table["show_total"], bool):
                errors.append(f"detail_table.show_total must be boolean: {table['show_total']!r}")
            cols = table.get("columns")
            seen_ckeys: set[str] = set()
            if not isinstance(cols, list) or not cols:
                errors.append("detail_table.columns must be non-empty list")
            else:
                for idx, col in enumerate(cols):
                    if not isinstance(col, dict):
                        errors.append(f"detail_table.columns[{idx}] must be an object")
                        continue
                    ck = col.get("key")
                    if not isinstance(ck, str) or not _FIELD_KEY_RE.fullmatch(ck):
                        errors.append(f"detail_table.columns[{idx}].key invalid: {ck!r}")
                    elif ck in seen_ckeys:
                        errors.append(f"duplicate detail_table column key: {ck!r}")
                    else:
                        seen_ckeys.add(ck)
                    if not isinstance(col.get("label"), str) or not str(col.get("label")).strip():
                        errors.append(f"detail_table.columns[{idx}].label must be non-empty string")
                    if "kind" in col and col["kind"] not in VALID_COL_KINDS:
                        errors.append(f"detail_table.columns[{idx}].kind invalid: {col['kind']!r} (allowed: {sorted(VALID_COL_KINDS)})")
                    if "align" in col and col["align"] not in VALID_COL_ALIGNS:
                        errors.append(f"detail_table.columns[{idx}].align invalid: {col['align']!r} (allowed: {sorted(VALID_COL_ALIGNS)})")
                    if "width_pct" in col:
                        w = col["width_pct"]
                        if (
                            isinstance(w, bool)
                            or not isinstance(w, (int, float))
                            or not math.isfinite(w)
                            or not (0.0 < float(w) <= 100.0)
                        ):
                            errors.append(
                                f"detail_table.columns[{idx}].width_pct must be finite number in (0, 100]: {w!r}"
                            )
                    for list_key in ("match_labels", "match_keys"):
                        if list_key in col:
                            lv = col[list_key]
                            if not isinstance(lv, list) or not all(
                                isinstance(x, str) and x.strip() for x in lv
                            ):
                                errors.append(
                                    f"detail_table.columns[{idx}].{list_key} must be list of non-empty strings"
                                )
            if "total_column_key" in table:
                tck = table["total_column_key"]
                if not isinstance(tck, str) or not tck.strip():
                    errors.append(f"detail_table.total_column_key must be non-empty string: {tck!r}")
                elif seen_ckeys and tck.strip() not in seen_ckeys:
                    errors.append(
                        f"detail_table.total_column_key references unknown column: {tck!r}"
                    )

    slots = template.get("approval_slots")
    if not isinstance(slots, list):
        errors.append("approval_slots must be a list")
    else:
        for idx, slot in enumerate(slots):
            if not isinstance(slot, dict):
                errors.append(f"approval_slots[{idx}] must be an object")
                continue
            if not isinstance(slot.get("label"), str) or not str(slot.get("label")).strip():
                errors.append(f"approval_slots[{idx}].label must be non-empty string")
            mk = slot.get("match_keywords")
            if not isinstance(mk, list) or not mk or not all(
                isinstance(x, str) and x.strip() for x in mk
            ):
                errors.append(f"approval_slots[{idx}].match_keywords must be non-empty list of strings")

    for jpath, text in _iter_strings(template):
        low = text.casefold()
        for bad in _FORBIDDEN_SUBSTRINGS:
            if bad in low:
                errors.append(f"forbidden pattern {bad!r} found at {jpath}")

    return {"ok": not errors, "errors": errors}


def _collect_raw_numeric_uids(detail: dict[str, Any]) -> set[str]:
    uids: set[str] = set()
    for k in ("originatorUserid", "originatorUserId"):
        v = str(detail.get(k) or "").strip()
        if _NUMERIC_UID_RE.fullmatch(v):
            uids.add(v)
    for k in ("ccUserIds", "ccUserids"):
        cc_list = detail.get(k)
        if isinstance(cc_list, (list, tuple)):
            for cc in cc_list:
                if cc is None:
                    continue
                v = str(cc).strip()
                if _NUMERIC_UID_RE.fullmatch(v):
                    uids.add(v)
    for rec in detail.get("operationRecords") or ():
        if isinstance(rec, dict):
            v = str(rec.get("userId") or "").strip()
            if _NUMERIC_UID_RE.fullmatch(v):
                uids.add(v)
            for k in ("ccUserIds", "ccUserids"):
                cc_list = rec.get(k)
                if isinstance(cc_list, (list, tuple)):
                    for cc in cc_list:
                        if cc is None:
                            continue
                        cv = str(cc).strip()
                        if _NUMERIC_UID_RE.fullmatch(cv):
                            uids.add(cv)
    for task in detail.get("tasks") or ():
        if isinstance(task, dict):
            v = str(task.get("userId") or "").strip()
            if _NUMERIC_UID_RE.fullmatch(v):
                uids.add(v)
    return uids


def _load_fixture(fixture_path: Path) -> tuple[dict[str, Any], dict[str, str]]:
    raw = json.loads(fixture_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("fixture JSON must be an object")
    if isinstance(raw.get("detail"), dict):
        detail = raw["detail"]
        umap_raw = raw.get("user_names") or raw.get("users") or {}
    else:
        detail = raw
        umap_raw = raw.get("_user_names") or raw.get("user_names") or {}
    user_map: dict[str, str] = {}
    if isinstance(umap_raw, dict):
        for k, v in umap_raw.items():
            uid = str(k).strip()
            name = str(v).strip()
            if uid and name:
                user_map[uid] = name
    return detail, user_map


def _has_pdf_renderer() -> bool:
    edge = Path(oa_voucher._edge_bin())
    if not edge.exists():
        return False
    has_mu = importlib.util.find_spec("pymupdf") is not None
    has_pypdf = importlib.util.find_spec("pypdf") is not None
    return has_mu or has_pypdf


def gate2_golden_replay(
    template: dict[str, Any],
    *,
    fixture_path: Path | None = None,
    instance_id: str | None = None,
    out_dir: Path | None = None,
    skip_pdf: bool = False,
    require_pdf: bool = False,
    dws_runner: oa_voucher.DwsRunner | None = None,
) -> dict[str, Any]:
    """Run extractor + HTML renderer against fixture or live instance and validate output."""
    errors: list[str] = []
    if fixture_path is None and not instance_id:
        return {"ok": True, "status": "skipped_no_fixture", "pdf_check": "skipped_no_fixture", "errors": []}

    user_map: dict[str, str] = {}
    if fixture_path is not None:
        detail, user_map = _load_fixture(fixture_path)

        def _fixture_resolve(uid: str) -> str:
            key = str(uid or "").strip()
            if not key:
                return ""
            name = user_map.get(key, "")
            if not name or (name == key and key.isdigit()):
                raise AdapterError(
                    "USER_NAME_UNRESOLVED",
                    f"fixture missing resolved Chinese name for uid={key}",
                )
            return name

        resolve_name: Callable[[str], str] = _fixture_resolve
    else:
        runner = dws_runner or oa_voucher._default_dws_runner
        detail = oa_voucher._fetch_oa_detail(str(instance_id), runner=runner)
        resolve_name = oa_voucher._make_name_resolver(runner)

    spec = oa_voucher.build_voucher_spec(template)
    try:
        data = spec.extractor(detail, resolve_name)
    except AdapterError as exc:
        return {
            "ok": False,
            "status": "failed",
            "pdf_check": "not_run",
            "errors": [f"{exc.code}: {exc.message}"],
        }

    warnings = list(data.get("warnings") or ())
    if warnings:
        errors.append(f"extractor warnings (missing required fields): {warnings}")

    business_id = str(data.get("business_id") or "").strip()
    if not business_id:
        errors.append("missing business_id")

    applicant = str(data.get("applicant") or "").strip()
    if not applicant:
        errors.append("missing applicant name")
    elif _NUMERIC_UID_TOKEN_RE.search(applicant):
        errors.append(f"bare numeric UID leaked in applicant: {applicant!r}")

    for slot in data.get("slots") or ():
        if isinstance(slot, dict):
            sname = str(slot.get("name") or "").strip()
            if sname and _NUMERIC_UID_TOKEN_RE.search(sname):
                errors.append(f"bare numeric UID leaked in approval slot: {sname!r}")

    for extra in data.get("extra_approvals") or ():
        if isinstance(extra, dict):
            ename = str(extra.get("name") or "").strip()
            if ename and _NUMERIC_UID_TOKEN_RE.search(ename):
                errors.append(f"bare numeric UID leaked in extra approval: {ename!r}")

    html_doc = spec.renderer(data)
    if (
        business_id
        and spec.require_business_id_in_pdf
        and business_id not in html_doc
    ):
        errors.append(f"business_id {business_id!r} missing from rendered HTML")

    raw_uids = _collect_raw_numeric_uids(detail)
    for uid in sorted(raw_uids):
        if uid in html_doc:
            errors.append(f"raw numeric UID {uid} leaked into rendered HTML")

    html_low = html_doc.casefold()
    for bad in _HTML_FORBIDDEN_SUBSTRINGS:
        if bad in html_low:
            errors.append(f"forbidden HTML content detected: {bad!r}")

    html_path_str = ""
    pdf_path_str = ""
    png_path_str = ""
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        html_out = out_dir / f"{template['template_id']}_preview.html"
        html_out.write_text(html_doc, encoding="utf-8")
        html_path_str = str(html_out)

    pdf_check = "skipped_by_flag"
    pages: int | None = None
    if skip_pdf:
        if require_pdf:
            errors.append("require_pdf cannot succeed when --skip-pdf is set")
    elif not _has_pdf_renderer():
        pdf_check = "skipped_no_renderer"
        if require_pdf:
            errors.append("PDF renderer unavailable (missing Edge or pymupdf/pypdf)")
    else:
        work_dir = out_dir if out_dir is not None else Path(tempfile.mkdtemp(prefix="nuvo_verify_"))
        work_dir.mkdir(parents=True, exist_ok=True)
        pdf_out = work_dir / f"{template['template_id']}_preview.pdf"
        png_out = work_dir / f"{template['template_id']}_preview.png"
        try:
            pages = oa_voucher._default_render_pdf_and_png(
                html_doc,
                pdf_out,
                png_out,
                expected_business_id=business_id if spec.require_business_id_in_pdf else None,
                expected_pages=None,
            )
            pdf_path_str = str(pdf_out)
            png_path_str = str(png_out)
            expected_pages = int(template["expected_pages"])
            if pages != expected_pages:
                pdf_check = "failed_page_count"
                errors.append(f"PDF page count {pages} != expected_pages {expected_pages}")
            else:
                pdf_check = "passed"
        except AdapterError as exc:
            pdf_check = "failed"
            errors.append(f"{exc.code}: {exc.message}")

    return {
        "ok": not errors,
        "status": "passed" if not errors else "failed",
        "business_id": business_id,
        "applicant": applicant,
        "pdf_check": pdf_check,
        "pages": pages,
        "html_path": html_path_str,
        "pdf_path": pdf_path_str,
        "png_path": png_path_str,
        "errors": errors,
    }


def gate3_regression_check(
    tpl_dir: Path,
    *,
    candidate_template: dict[str, Any] | None = None,
    candidate_path: Path | None = None,
    allowed_orgs: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Ensure all active templates in `tpl_dir` pass Gate 1 with unique IDs and process codes."""
    errors: list[str] = []
    active_items: list[tuple[str, dict[str, Any]]] = []
    cand_resolved = candidate_path.resolve() if candidate_path is not None else None

    if tpl_dir.is_dir():
        for p in sorted(tpl_dir.iterdir(), key=lambda x: x.name):
            if p.name.startswith(".") or not p.is_file() or p.suffix.lower() != ".json":
                continue
            if cand_resolved is not None and p.resolve() == cand_resolved and candidate_template is not None:
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                errors.append(f"{p.name}: invalid JSON ({exc})")
                continue
            if isinstance(data, dict) and str(data.get("status") or "").strip() == "active":
                active_items.append((p.name, data))

    if candidate_template is not None and str(candidate_template.get("status") or "").strip() == "active":
        cname = candidate_path.name if candidate_path is not None else "<candidate>"
        active_items.append((cname, candidate_template))

    seen_ids: dict[str, str] = {}
    seen_codes: dict[str, str] = {}
    for fname, tpl in active_items:
        g1 = gate1_static_check(tpl, allowed_orgs=allowed_orgs)
        if not g1["ok"]:
            for err in g1["errors"]:
                errors.append(f"{fname}: {err}")
        tid = str(tpl.get("template_id") or "").strip()
        pcode = str(tpl.get("process_code") or "").strip()
        if tid:
            if tid in seen_ids:
                errors.append(f"duplicate active template_id {tid!r}: {seen_ids[tid]} and {fname}")
            else:
                seen_ids[tid] = fname
        if pcode:
            if pcode in seen_codes:
                errors.append(f"duplicate active process_code {pcode!r}: {seen_codes[pcode]} and {fname}")
            else:
                seen_codes[pcode] = fname

    return {
        "ok": not errors,
        "active_count": len(active_items),
        "errors": errors,
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        replace_file_atomic(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def promote_template(
    template_path: Path,
    *,
    confirm_msg_id: str,
    confirmed_by: str,
    fixture_path: Path | None = None,
    instance_id: str | None = None,
    out_dir: Path | None = None,
    skip_pdf: bool = False,
    require_pdf: bool = False,
    allow_unverified: bool = False,
) -> dict[str, Any]:
    msg_id = confirm_msg_id.strip()
    confirmer = confirmed_by.strip()
    if not msg_id or not confirmer:
        return {"ok": False, "error": "confirm_msg_id and confirmed_by must be non-empty"}
    if not allow_unverified and fixture_path is None and not instance_id:
        return {
            "ok": False,
            "action": "promote",
            "error": "promote requires --fixture or --instance-id (pass --allow-unverified only for tests)",
        }

    history_dir = template_path.parent / ".history"
    lock_path = history_dir / ".template-ops.lock"
    with file_lock(lock_path):
        raw_text = template_path.read_text(encoding="utf-8-sig")
        orig = json.loads(raw_text)
        if not isinstance(orig, dict):
            return {"ok": False, "error": "template must be a JSON object"}

        promoted = dict(orig)
        promoted["status"] = "active"
        promoted["confirmed_by"] = confirmer
        promoted["approved_by_msg_id"] = msg_id

        g1 = gate1_static_check(promoted)
        g2 = gate2_golden_replay(
            promoted,
            fixture_path=fixture_path,
            instance_id=instance_id,
            out_dir=out_dir,
            skip_pdf=skip_pdf,
            require_pdf=require_pdf,
        )
        if not allow_unverified and g2.get("status") == "skipped_no_fixture":
            g2 = {
                **g2,
                "ok": False,
                "errors": [*list(g2.get("errors") or ()), "Gate 2 golden replay cannot be skipped without --allow-unverified"],
            }
        g3 = gate3_regression_check(
            template_path.parent,
            candidate_template=promoted,
            candidate_path=template_path,
        )
        ok = g1["ok"] and g2["ok"] and g3["ok"]
        if not ok:
            return {
                "ok": False,
                "action": "promote",
                "gate1": g1,
                "gate2": g2,
                "gate3": g3,
            }

        tid = str(orig["template_id"])
        old_ver = str(orig["version"])
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        backup_path = history_dir / f"{tid}-v{old_ver}-{ts}.json"
        _atomic_write_text(backup_path, raw_text)
        _atomic_write_text(
            template_path,
            json.dumps(promoted, ensure_ascii=False, indent=2) + "\n",
        )
        return {
            "ok": True,
            "action": "promote",
            "template_path": str(template_path),
            "backup_path": str(backup_path),
            "template_id": tid,
            "version": promoted["version"],
            "status": "active",
            "confirmed_by": confirmer,
            "approved_by_msg_id": msg_id,
            "gate1": g1,
            "gate2": g2,
            "gate3": g3,
        }


def _find_target_template_file(tpl_dir: Path, template_id: str) -> Path:
    if tpl_dir.is_dir():
        for p in sorted(tpl_dir.iterdir(), key=lambda x: x.name):
            if p.name.startswith(".") or not p.is_file() or p.suffix.lower() != ".json":
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(data, dict) and data.get("template_id") == template_id:
                return p
    return tpl_dir / f"{template_id}.json"


def rollback_template(template_id: str, *, tpl_dir: Path) -> dict[str, Any]:
    tid = template_id.strip()
    if not _TEMPLATE_ID_RE.fullmatch(tid):
        return {"ok": False, "action": "rollback", "error": f"invalid template_id: {tid!r}"}

    history_dir = tpl_dir / ".history"
    if not history_dir.is_dir():
        return {"ok": False, "action": "rollback", "error": f"history dir not found: {history_dir}"}

    lock_path = history_dir / ".template-ops.lock"
    with file_lock(lock_path):
        backup_re = re.compile(rf"^{re.escape(tid)}-v\d+\.\d+\.\d+-(\d{{8}}T\d{{12}}Z)\.json$")
        candidates: list[tuple[str, Path]] = []
        for p in history_dir.iterdir():
            if not p.is_file():
                continue
            m = backup_re.fullmatch(p.name)
            if m:
                candidates.append((m.group(1), p))
        if not candidates:
            return {"ok": False, "action": "rollback", "error": f"no backup found for template_id={tid!r}"}

        candidates.sort(key=lambda item: (item[0], item[1].name))
        latest_backup = candidates[-1][1]
        try:
            backup_text = latest_backup.read_text(encoding="utf-8-sig")
            restored_obj = json.loads(backup_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "action": "rollback",
                "error": f"failed to read backup {latest_backup.name}: {exc}",
            }

        target_path = _find_target_template_file(tpl_dir, tid)
        g1 = gate1_static_check(restored_obj)
        g3 = gate3_regression_check(
            tpl_dir,
            candidate_template=restored_obj if isinstance(restored_obj, dict) else None,
            candidate_path=target_path,
        )
        if not g1["ok"] or not g3["ok"]:
            return {
                "ok": False,
                "action": "rollback",
                "error": f"backup {latest_backup.name} failed Gate 1/3 validation",
                "gate1": g1,
                "gate3": g3,
            }

        _atomic_write_text(target_path, backup_text)
        archived_backup = latest_backup.with_name(f"{latest_backup.name}.rolledback")
        if archived_backup.exists():
            ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            archived_backup = latest_backup.with_name(f"{latest_backup.name}.{ts}.rolledback")
        replace_file_atomic(latest_backup, archived_backup)
        return {
            "ok": True,
            "action": "rollback",
            "template_id": tid,
            "target_path": str(target_path),
            "restored_from": str(latest_backup),
            "archived_backup": str(archived_backup),
            "restored_status": restored_obj.get("status") if isinstance(restored_obj, dict) else None,
            "restored_version": restored_obj.get("version") if isinstance(restored_obj, dict) else None,
        }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Verify, promote, or rollback declarative OA voucher templates.")
    p.add_argument("--template", help="Path to template JSON file.")
    p.add_argument("--fixture", help="Path to golden replay fixture JSON.")
    p.add_argument("--instance-id", help="DingTalk OA procInstId for live golden replay.")
    p.add_argument("--out-dir", help="Optional output directory for preview HTML/PDF/PNG/report.")
    p.add_argument("--dir", help="Templates directory (defaults to NUVO_OA_TEMPLATES_DIR or templates/oa).")
    p.add_argument("--skip-pdf", action="store_true", help="Skip PDF/PNG rendering check.")
    p.add_argument("--require-pdf", action="store_true", help="Fail if PDF renderer is unavailable.")
    p.add_argument("--all-active", action="store_true", help="Verify all active templates in directory.")
    p.add_argument("--promote", action="store_true", help="Promote template to active after passing gates.")
    p.add_argument("--allow-unverified", action="store_true", help="Allow --promote without --fixture/--instance-id (tests only).")
    p.add_argument("--confirm-msg-id", default="", help="Message ID confirming promotion.")
    p.add_argument("--confirmed-by", default="", help="Human approver confirming promotion.")
    p.add_argument("--rollback", action="store_true", help="Restore latest backup from .history/.")
    p.add_argument("--template-id", default="", help="Template ID to roll back.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    tpl_dir = Path(args.dir) if args.dir else _default_templates_dir()
    out_dir = Path(args.out_dir) if args.out_dir else None
    fixture_path = Path(args.fixture) if args.fixture else None

    if args.rollback:
        res = rollback_template(args.template_id, tpl_dir=tpl_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.promote:
        if not args.template:
            print(json.dumps({"ok": False, "error": "--promote requires --template"}, ensure_ascii=False))
            return 2
        res = promote_template(
            Path(args.template),
            confirm_msg_id=args.confirm_msg_id,
            confirmed_by=args.confirmed_by,
            fixture_path=fixture_path,
            instance_id=args.instance_id,
            out_dir=out_dir,
            skip_pdf=bool(args.skip_pdf),
            require_pdf=bool(args.require_pdf),
            allow_unverified=bool(args.allow_unverified),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.all_active:
        g3 = gate3_regression_check(tpl_dir)
        report = {"ok": g3["ok"], "action": "all_active", "dir": str(tpl_dir), "gate3": g3}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    if not args.template:
        print(
            json.dumps(
                {"ok": False, "error": "Provide --template, --all-active, or --rollback"},
                ensure_ascii=False,
            )
        )
        return 2

    tpl_path = Path(args.template)
    try:
        tpl_obj = json.loads(tpl_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": f"failed to load template: {exc}"}, ensure_ascii=False))
        return 1

    g1 = gate1_static_check(tpl_obj)
    g2 = (
        gate2_golden_replay(
            tpl_obj,
            fixture_path=fixture_path,
            instance_id=args.instance_id,
            out_dir=out_dir,
            skip_pdf=bool(args.skip_pdf),
            require_pdf=bool(args.require_pdf),
        )
        if g1["ok"]
        else {"ok": False, "status": "skipped_gate1_failed", "pdf_check": "not_run", "errors": []}
    )
    g3 = gate3_regression_check(tpl_path.parent)
    report = {
        "ok": g1["ok"] and g2["ok"] and g3["ok"],
        "template": str(tpl_path),
        "gate1": g1,
        "gate2": g2,
        "gate3": g3,
    }
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "verify_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
