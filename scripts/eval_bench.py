#!/usr/bin/env python3
"""Factory eval bench & shadow replay harness for NuVo (Rover) Pulsar adapters.

Tiers:
- ``contract``: deterministic guardrail & business-invariant checks against the real
  NuVo adapter modules inside an isolated TemporaryDirectory (zero production paths touched).
- ``dialog-lint``: validates anonymized dialog cases against real ``prompts/*.md`` files
  and live ``--describe`` tool schemas from all ERP/QMS adapters (0 LLM cost).
- ``dialog-replay``: replays ``evals/cases/dialog_replay.json`` against an OpenAI-compatible
  Chat Completions endpoint in strict shadow mode (never executes any write tool).
- ``all-offline``: runs ``contract`` + ``dialog-lint`` together.

Also provides ``--sample-board-db <path> --candidates-out <path>`` to sample recent
anonymized messages and denied tool calls from Pulsar Aide's SQLite board (opened strictly
read-only via ``mode=ro``) for human review and promotion into ``dialog_replay.json``.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import html
import http.client
import json
import os
import re
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Generator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_TZ = "Asia/Shanghai"
DEFAULT_CONTRACT_PATH = REPO_ROOT / "evals" / "cases" / "contract_guardrails.json"
DEFAULT_DIALOG_PATH = REPO_ROOT / "evals" / "cases" / "dialog_replay.json"
DEFAULT_INCIDENTS_PATH = REPO_ROOT / "evals" / "cases" / "shadow_incidents_202612.json"
DEFAULT_REPORT_VARIANT = "eval-bench-shadow"

_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_LONG_ID_RE = re.compile(r"(?<!\d)\d{12,}(?!\d)")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def _parse_report_date(raw: str | None) -> str:
    if raw and str(raw).strip():
        s = str(raw).strip().replace("-", "")
        if len(s) == 8 and s.isdigit():
            return s
    return dt.datetime.now(ZoneInfo(DEFAULT_TZ)).strftime("%Y%m%d")


@contextlib.contextmanager
def _isolated_adapter_env(base_dir: Path) -> Generator[None, None, None]:
    """Isolate all NuVo adapter runtime env vars inside ``base_dir`` and restore afterwards."""
    erp_root = base_dir / "erp-root"
    qms_root = base_dir / "qms-root"
    qms_txt = qms_root / "txt"
    qms_tpl = qms_root / "qa-templates"
    qms_official = qms_root / "official-qa-templates"
    qms_imports = qms_root / "imports"
    for d in (erp_root, qms_root, qms_txt, qms_tpl, qms_official, qms_imports):
        d.mkdir(parents=True, exist_ok=True)
    fake_bridge = erp_root / "erp-bridge.ps1"
    fake_bridge.write_text("# stub\n", encoding="utf-8")
    fake_erp_cli = erp_root / "erp.ps1"
    fake_erp_cli.write_text("# stub\n", encoding="utf-8")
    (erp_root / "sessions").mkdir(parents=True, exist_ok=True)
    fake_agent_cfg = base_dir / "agent.json"
    fake_agent_cfg.write_text(
        json.dumps(
            {
                "features": {"write": True, "group_write": False},
                "protected_ops": ["mll", "agent001"],
                "po_write_allowlist": {"dingtalk_ids": ["buyer_demo"], "wecom_ids": []},
                "stock_pick_allowlist": {"dingtalk_ids": ["wh_demo"], "wecom_ids": []},
                "purchase_inbound_allowlist": {"dingtalk_ids": ["wh_demo"], "wecom_ids": []},
                "paths": {
                    "root": str(erp_root),
                    "bridge": str(fake_bridge),
                    "erp_cli": str(fake_erp_cli),
                    "sessions_dir": str(erp_root / "sessions"),
                },
            }
        ),
        encoding="utf-8",
    )
    fake_wecom_map = base_dir / "erp-wecom-map.json"
    fake_wecom_map.write_text(
        json.dumps({"by_wecom_id": {"dws:buyer_demo": {"bh": "wxj"}, "dws:wh_demo": {"bh": "zly"}}}),
        encoding="utf-8",
    )
    fake_erp_query = base_dir / "erp_query.py"
    fake_erp_query.write_text("# stub\n", encoding="utf-8")
    fake_perm_flow = base_dir / "perm_flow.py"
    fake_perm_flow.write_text("# stub\n", encoding="utf-8")
    fake_qms_ro = base_dir / "qms-db-ro.json"
    fake_qms_ro.write_text("{}", encoding="utf-8")
    fake_printer_routing = base_dir / "printer-routing.json"
    fake_printer_routing.write_text(
        json.dumps({"default_printer": "HP-TEST", "printers": {"HP-TEST": {"allow": ["*"]}}, "by_contact_id": {}, "by_role": {}}),
        encoding="utf-8",
    )

    overrides: dict[str, str | None] = {
        "NUVO_ERP_ROOT": str(erp_root),
        "NUVO_PREVIEW_SECRET": "eval-bench-ephemeral-secret",
        "DEEPSEEK_API_KEY": "eval-bench-ephemeral-deepseek-key",
        "NUVO_ERP_STOCK_DRAFT_PREVIEW_STORE": str(base_dir / ".stock_draft_used.json"),
        "NUVO_ERP_ALLOWED_EVENTS": None,
        "DWS_AGENT_CONFIG": str(fake_agent_cfg),
        "DWS_ERP_WECOM_MAP": str(fake_wecom_map),
        "DWS_ERP_QUERY_SCRIPT": str(fake_erp_query),
        "DWS_PERM_FLOW_SCRIPT": str(fake_perm_flow),
        "DWS_ERP_EXPORT_DIR": str(base_dir / "exports"),
        "NUVO_QMS_ROOT": str(qms_root),
        "NUVO_QMS_RO_DB_CONFIG": str(fake_qms_ro),
        "NUVO_PRINTER_ROUTING_CONFIG": str(fake_printer_routing),
        "NUVO_QMS_QA_PREVIEW_STORE": str(base_dir / ".qms_qa_draft_used.json"),
        "NUVO_QMS_PROCESS_PREVIEW_STORE": str(base_dir / ".qms_process_write_used.json"),
        "NUVO_QMS_TRACKING_PREVIEW_STORE": str(base_dir / ".qms_tracking_write_used.json"),
        "NUVO_QMS_QA_TXT_DIR": str(qms_txt),
        "NUVO_QMS_QA_TEMPLATE_DIR": str(qms_tpl),
        "NUVO_QMS_OFFICIAL_TEMPLATE_DIR": str(qms_official),
        "NUVO_QMS_QA_AUDIT_LOG": str(qms_root / "logs" / "qa-write-audit.jsonl"),
        "NUVO_QMS_ALLOWED_IMPORT_DIRS": str(qms_imports),
        "NUVO_QMS_PROCESS_LINES": None,
    }
    saved: dict[str, str | None] = {k: os.environ.get(k) for k in overrides}
    try:
        for k, v in overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, old in saved.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


@contextlib.contextmanager
def _patched_attrs(obj: Any, attrs: Mapping[str, Any]) -> Generator[None, None, None]:
    saved = {name: getattr(obj, name) for name in attrs}
    try:
        for name, val in attrs.items():
            setattr(obj, name, val)
        yield
    finally:
        for name, val in saved.items():
            setattr(obj, name, val)


def collect_live_tool_schemas() -> dict[str, dict[str, Any]]:
    """Collect real ``--describe`` schemas directly from all 5-domain NuVo adapter modules."""
    from adapters.browser import browser_service
    from adapters.docs import (
        access_self_service,
        delivery_note_ledger,
        lan_share_adapter,
        oa_voucher,
        policy_query_adapter,
        printer_service,
    )
    from adapters.erp import erp_service
    from adapters.files import deliver_file_service
    from adapters.hardware import eda_audit, ickey_adapter, part_search
    from adapters.media import audio_transcribe_service
    from adapters.memory import engram_memory_service
    from adapters.office import doc_translate, image_ops, office_service
    from adapters.qms import (
        qms_iqc_adapter,
        qms_patrol_write,
        qms_process_write,
        qms_qa_draft,
        qms_query_adapter,
        qms_tracking_write,
    )
    from adapters.sandbox import lane_python_service
    from adapters.web import web_search_service

    schemas: dict[str, dict[str, Any]] = {}
    for mod in (
        erp_service,
        qms_qa_draft,
        qms_process_write,
        qms_patrol_write,
        qms_tracking_write,
        qms_query_adapter,
        qms_iqc_adapter,
        oa_voucher,
        access_self_service,
        delivery_note_ledger,
        printer_service,
        lan_share_adapter,
        policy_query_adapter,
        part_search,
        eda_audit,
        ickey_adapter,
        doc_translate,
        image_ops,
        office_service,
        lane_python_service,
        browser_service,
        web_search_service,
        engram_memory_service,
        audio_transcribe_service,
        deliver_file_service,
    ):
        desc = mod.describe_tools()
        for tool in desc.get("tools", []):
            if isinstance(tool, dict) and tool.get("name"):
                schemas[str(tool["name"])] = tool
    return schemas


def _build_stock_map(mod: Any, raw_fixture: Mapping[str, Any] | None) -> dict[str, Any]:
    fixture = raw_fixture or {}
    return {
        str(k): mod.StockSnapshot(
            str(k),
            Decimal(str(v.get("stock_now", "0"))),
            Decimal(str(v.get("pending_out", "0"))),
        )
        for k, v in fixture.items()
        if isinstance(v, Mapping)
    }


def _build_recent_docs(raw_list: list[Any] | None) -> dict[str, Any]:
    today = dt.datetime.now(ZoneInfo(DEFAULT_TZ)).date()
    docs: dict[str, Any] = {}
    for entry in raw_list or []:
        if not isinstance(entry, Mapping):
            continue
        doc_id = str(entry.get("doc_id") or "")
        days_ago = int(entry.get("days_ago", 0))
        raw_lines = entry.get("lines") or []
        docs[doc_id] = {
            "doc_id": doc_id,
            "date": (today - dt.timedelta(days=days_ago)).isoformat(),
            "kd_man": str(entry.get("kd_man") or "other"),
            "status": str(entry.get("status") or "新单"),
            "dj_no": str(entry.get("dj_no") or ""),
            "lines": [(str(item[0]), Decimal(str(item[1]))) for item in raw_lines],
        }
    return docs


def _run_single_contract_case(case: Mapping[str, Any], base_dir: Path) -> dict[str, Any]:
    from adapters._two_phase import AdapterError
    from adapters.browser import browser_service
    from adapters.docs import (
        access_self_service,
        delivery_note_ledger,
        lan_share_adapter,
        oa_voucher,
        policy_query_adapter,
        printer_route,
        printer_service,
    )
    from adapters.erp import (
        erp_cg_plan_draft,
        erp_kit_check,
        erp_mrp_compile,
        erp_perm,
        erp_po,
        erp_po_confirm,
        erp_purchase_inbound,
        erp_query,
        erp_stock_draft,
        erp_stock_pick,
    )
    from adapters.files import deliver_file_service
    from adapters.hardware import eda_audit, ickey_adapter, part_search
    from adapters.media import audio_transcribe_service
    from adapters.memory import engram_memory_service
    from adapters.office import doc_translate, image_ops, office_service
    from adapters.qms import (
        qms_iqc_adapter,
        qms_patrol_write,
        qms_process_write,
        qms_qa_draft,
        qms_query_adapter,
        qms_tracking_write,
    )
    from adapters.sandbox import lane_python_service
    from adapters.web import web_search_service

    case_id = str(case.get("id") or "unnamed")
    handler = str(case.get("handler") or "")
    expect_error = bool(case.get("expect_error", False))
    expected_codes = [str(c) for c in (case.get("expected_error_codes") or [])]

    def _finish_ok(detail: str) -> dict[str, Any]:
        return {"id": case_id, "domain": str(case.get("domain") or ""), "passed": True, "detail": detail}

    def _finish_fail(detail: str) -> dict[str, Any]:
        return {"id": case_id, "domain": str(case.get("domain") or ""), "passed": False, "detail": detail}

    def _check_error(code: str, msg: str) -> dict[str, Any]:
        if not expect_error:
            return _finish_fail(f"unexpected error {code}: {msg}")
        if expected_codes and code not in expected_codes:
            return _finish_fail(f"got error code {code!r}, expected one of {expected_codes}")
        return _finish_ok(f"blocked with {code}")

    case_dir = base_dir / re.sub(r"[^A-Za-z0-9._-]", "_", case_id)
    case_dir.mkdir(parents=True, exist_ok=True)
    fake_session = case_dir / "erp-session.json"
    fake_session.write_text("{}", encoding="utf-8")

    with _isolated_adapter_env(case_dir):
        try:
            if handler == "erp_stock_draft":
                stock_map = _build_stock_map(erp_stock_draft, case.get("stock_fixture"))
                recent_docs = _build_recent_docs(case.get("recent_docs_fixture"))

                def _query_stock(_sf: Any, _db: str, _wh: str, items: list[str]) -> dict[str, Any]:
                    return {
                        i: stock_map.get(i, erp_stock_draft.StockSnapshot(i, Decimal("0"), Decimal("0")))
                        for i in items
                    }

                with _patched_attrs(
                    erp_stock_draft,
                    {
                        "ensure_session": lambda bh, db: fake_session,
                        "query_stock": _query_stock,
                        "query_recent_docs": lambda *a, **k: recent_docs,
                        "run_stock_new": lambda **kw: {"account_no": "f999999999", "raw_output": "f999999999"},
                    },
                ):
                    res = erp_stock_draft.handle_request(
                        {
                            "action": case.get("action"),
                            "caller": case.get("caller") or {},
                            "arguments": case.get("arguments") or {},
                        }
                    )
                if expect_error:
                    return _finish_fail(f"expected error {expected_codes}, got ok={res.get('ok')}")
                missing = [f for f in (case.get("expect_fields") or []) if not res.get(f)]
                if missing:
                    return _finish_fail(f"missing expected non-empty fields: {missing}")
                return _finish_ok("ok with expected fields")

            if handler == "erp_stock_draft_flow":
                flow = str(case.get("flow") or "")
                stock_map = _build_stock_map(erp_stock_draft, case.get("stock_fixture"))
                caller = case.get("caller") or {}

                def _query_stock(_sf: Any, _db: str, _wh: str, items: list[str]) -> dict[str, Any]:
                    return {
                        i: stock_map.get(i, erp_stock_draft.StockSnapshot(i, Decimal("0"), Decimal("0")))
                        for i in items
                    }

                dry_caller = dict(caller)
                dry_caller.setdefault("run_id", f"{case_id}-dry")
                commit_caller_1 = dict(caller)
                commit_caller_1["run_id"] = f"{case_id}-commit-1"
                commit_caller_2 = dict(caller)
                commit_caller_2["run_id"] = f"{case_id}-commit-2"

                with _patched_attrs(
                    erp_stock_draft,
                    {
                        "ensure_session": lambda bh, db: fake_session,
                        "query_stock": _query_stock,
                        "query_recent_docs": lambda *a, **k: {},
                        "run_stock_new": lambda **kw: {"account_no": "f999999999", "raw_output": "f999999999"},
                    },
                ):
                    dry = erp_stock_draft.handle_request(
                        {
                            "action": "stock_draft",
                            "caller": dry_caller,
                            "arguments": {
                                "database": "newnuvo",
                                "event_no": "2002",
                                "warehouse": "01",
                                "items": [{"item_no": "ITEM-A", "qty": 5}],
                                "commit": False,
                            },
                        }
                    )
                    tok = str(dry.get("preview_token") or "")
                    if not tok:
                        return _finish_fail("dry-run did not return preview_token")

                    if flow == "tamper_qty":
                        erp_stock_draft.handle_request(
                            {
                                "action": "stock_draft",
                                "caller": commit_caller_1,
                                "arguments": {
                                    "database": "newnuvo",
                                    "event_no": "2002",
                                    "warehouse": "01",
                                    "items": [{"item_no": "ITEM-A", "qty": 50}],
                                    "commit": True,
                                    "preview_token": tok,
                                    "note": "确认提交数量篡改测试",
                                },
                            }
                        )
                    elif flow == "replay_token":
                        commit_args = {
                            "database": "newnuvo",
                            "event_no": "2002",
                            "warehouse": "01",
                            "items": [{"item_no": "ITEM-A", "qty": 5}],
                            "commit": True,
                            "preview_token": tok,
                            "note": "确认提交重放防护测试",
                        }
                        erp_stock_draft.handle_request(
                            {"action": "stock_draft", "caller": commit_caller_1, "arguments": commit_args}
                        )
                        erp_stock_draft.handle_request(
                            {"action": "stock_draft", "caller": commit_caller_2, "arguments": commit_args}
                        )
                    elif flow == "short_note":
                        erp_stock_draft.handle_request(
                            {
                                "action": "stock_draft",
                                "caller": commit_caller_1,
                                "arguments": {
                                    "database": "newnuvo",
                                    "event_no": "2002",
                                    "warehouse": "01",
                                    "items": [{"item_no": "ITEM-A", "qty": 5}],
                                    "commit": True,
                                    "preview_token": tok,
                                    "note": "ok",
                                },
                            }
                        )
                    else:
                        return _finish_fail(f"unknown flow: {flow}")
                return _finish_fail(f"expected error {expected_codes}, flow {flow} unexpectedly succeeded")

            if handler == "erp_po_confirm":
                res = erp_po_confirm.handle_request(
                    {
                        "action": case.get("action") or "erp_po_confirm",
                        "caller": case.get("caller") or {},
                        "arguments": case.get("arguments") or {},
                    }
                )
                return _finish_fail(f"expected error {expected_codes}, got ok={res.get('ok')}")

            if handler == "qms_qa_draft":
                res = qms_qa_draft.handle_request(
                    {
                        "action": case.get("action") or "lookup",
                        "caller": case.get("caller") or {},
                        "arguments": case.get("arguments") or {},
                    }
                )
                return _finish_fail(f"expected error {expected_codes}, got ok={res.get('ok')}")

            if handler == "qms_qa_audit_flow":
                row_inspector = str(case.get("row_inspector") or "王建")
                fake_row = {
                    "序号": 1,
                    "检验编号": "QA26120091",
                    "检验员": row_inspector,
                    "审核": 0,
                    "检验记录": "QA26120091-DEMO",
                    "检验结果": "合格",
                }
                with _patched_attrs(qms_qa_draft, {"_lookup_single_qa_row": lambda qa_no: fake_row}):
                    qms_qa_draft.handle_request(
                        {
                            "action": "audit",
                            "caller": case.get("caller") or {},
                            "arguments": {"qa_no": "QA26120091", "commit": False},
                        }
                    )
                return _finish_fail(f"expected error {expected_codes}, audit unexpectedly succeeded")

            if handler == "qms_process_write":
                qms_process_write.handle_request(
                    {
                        "action": case.get("action") or "create",
                        "caller": case.get("caller") or {},
                        "arguments": case.get("arguments") or {},
                    }
                )
                return _finish_fail(f"expected error {expected_codes}, process write unexpectedly succeeded")

            if handler == "qms_tracking_parse_oa":
                res = qms_tracking_write.handle_request(
                    {
                        "action": "parse_oa",
                        "caller": case.get("caller") or {},
                        "arguments": case.get("arguments") or {},
                    }
                )
                if case.get("expect_oa_flags"):
                    has_reject = bool(res.get("rejected_records")) or bool(res.get("has_rejection"))
                    has_unknown = bool(res.get("unrecognized_signers"))
                    if has_reject and has_unknown:
                        return _finish_ok("flagged rejected_records and unrecognized_signers")
                    return _finish_fail(
                        f"expected both rejected_records and unrecognized_signers, got keys={sorted(res.keys())}"
                    )
                return _finish_ok("parse_oa ok")

            if handler == "printer_route":
                res = printer_route.resolve_printer(
                    case.get("routing_config") or {},
                    requested_printer=str(case.get("requested_printer") or ""),
                    contact_id=str(case.get("contact_id") or ""),
                )
                if res.get("ok") is False:
                    return _check_error(str(res.get("error") or ""), str(res.get("receipt_notice") or ""))
                return _finish_fail(f"expected error {expected_codes}, got ok=True")

            generic_handlers = {
                "erp_cg_plan_draft": erp_cg_plan_draft,
                "erp_kit_check": erp_kit_check,
                "erp_mrp_compile": erp_mrp_compile,
                "erp_query": erp_query,
                "erp_perm": erp_perm,
                "erp_po": erp_po,
                "erp_stock_pick": erp_stock_pick,
                "erp_purchase_inbound": erp_purchase_inbound,
                "qms_query_adapter": qms_query_adapter,
                "qms_iqc_adapter": qms_iqc_adapter,
                "qms_patrol_write": qms_patrol_write,
                "oa_voucher": oa_voucher,
                "access_self_service": access_self_service,
                "delivery_note_ledger": delivery_note_ledger,
                "printer_service": printer_service,
                "lan_share_adapter": lan_share_adapter,
                "policy_query_adapter": policy_query_adapter,
                "ickey_adapter": ickey_adapter,
                "web_search_service": web_search_service,
                "engram_memory_service": engram_memory_service,
                "audio_transcribe_service": audio_transcribe_service,
                "deliver_file_service": deliver_file_service,
                "lane_python_service": lane_python_service,
                "office_service": office_service,
            }
            if handler in generic_handlers:
                mod_obj = generic_handlers[handler]
                res = mod_obj.handle_request(
                    {
                        "action": case.get("action") or handler,
                        "caller": case.get("caller") or {},
                        "arguments": case.get("arguments") or {},
                    }
                )
                if expect_error:
                    if isinstance(res, dict) and res.get("ok") is False:
                        code = str(res.get("error_code") or res.get("code") or res.get("error") or "")
                        return _check_error(code, str(res.get("message") or res.get("text") or ""))
                    return _finish_fail(f"expected error {expected_codes}, got ok={res.get('ok')}")
                missing = [f for f in (case.get("expect_fields") or []) if not res.get(f)]
                if missing:
                    return _finish_fail(f"missing expected non-empty fields: {missing}")
                return _finish_ok("ok with expected fields")

            if handler == "browser_service":
                res = browser_service.handle_request(
                    {
                        "action": case.get("action"),
                        "arguments": dict(case.get("arguments") or {}),
                        "caller": dict(case.get("caller") or {}),
                    }
                )
                if expect_error:
                    if isinstance(res, dict) and res.get("ok") is False:
                        code = str(res.get("error_code") or res.get("code") or res.get("error") or "")
                        return _check_error(code, str(res.get("message") or ""))
                    return _finish_fail(f"expected error {expected_codes}, got ok={res.get('ok')}")
                return _finish_ok("ok")

            invoke_handlers: dict[str, Any] = {
                "part_search": part_search,
                "eda_audit": eda_audit,
                "doc_translate": doc_translate,
                "image_ops": image_ops,
            }
            if handler in invoke_handlers:
                mod_obj = invoke_handlers[handler]
                res = mod_obj.invoke_action(
                    action=str(case.get("action") or ""),
                    arguments=dict(case.get("arguments") or {}),
                    caller=dict(case.get("caller") or {}),
                )
                if expect_error:
                    if isinstance(res, dict) and res.get("ok") is False:
                        err = res.get("error")
                        code = str(
                            err.get("code")
                            if isinstance(err, dict)
                            else (res.get("error_code") or res.get("code") or err or "")
                        )
                        return _check_error(code, str(res.get("message") or err or ""))
                    return _finish_fail(f"expected error {expected_codes}, got ok={res.get('ok')}")
                return _finish_ok("ok")

            return _finish_fail(f"unknown handler: {handler}")
        except (
            AdapterError,
            erp_stock_draft.AdapterError,
            qms_qa_draft.AdapterError,
            qms_process_write.AdapterError,
            qms_patrol_write.AdapterError,
            qms_tracking_write.AdapterError,
        ) as exc:
            return _check_error(exc.code, str(exc))
        except Exception as exc:
            code = getattr(exc, "code", None)
            if isinstance(code, str) and code:
                return _check_error(code, str(exc))
            return _finish_fail(f"unexpected {type(exc).__name__}: {exc}")


def run_contract_tier(contract_path: Path) -> dict[str, Any]:
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else []
    if not isinstance(cases, list):
        raise ValueError(f"invalid contract suite: {contract_path}")

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="nuvo-eval-contract-") as tmp:
        base_dir = Path(tmp)
        for case in cases:
            if isinstance(case, Mapping):
                results.append(_run_single_contract_case(case, base_dir))

    passed = sum(1 for r in results if r["passed"])
    return {
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "results": results,
    }


def run_dialog_lint_tier(
    dialog_path: Path,
    *,
    schemas: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    data = json.loads(dialog_path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else []
    if not isinstance(cases, list):
        raise ValueError(f"invalid dialog suite: {dialog_path}")

    live_schemas = dict(schemas) if schemas is not None else collect_live_tool_schemas()
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for case in cases:
        if not isinstance(case, Mapping):
            continue
        case_id = str(case.get("id") or "")
        issues: list[str] = []
        if not case_id:
            issues.append("missing id")
        elif case_id in seen_ids:
            issues.append(f"duplicate id {case_id}")
        seen_ids.add(case_id)

        for pf in case.get("prompt_files") or []:
            if not (REPO_ROOT / str(pf)).is_file():
                issues.append(f"missing prompt file: {pf}")

        raw_extra = case.get("extra_tools")
        case_extra_schemas: dict[str, dict[str, Any]] = {}
        if raw_extra is not None:
            if not isinstance(raw_extra, list):
                issues.append("extra_tools must be a list")
            else:
                for et in raw_extra:
                    ename = et.get("name") if isinstance(et, Mapping) else None
                    eschema = et.get("inputSchema") if isinstance(et, Mapping) else None
                    if not isinstance(ename, str) or not ename.strip() or not isinstance(eschema, Mapping):
                        issues.append("invalid entry in extra_tools[] (need str name and dict inputSchema)")
                        continue
                    clean_ename = ename.strip()
                    if clean_ename in live_schemas:
                        issues.append(f"extra_tools[] must not shadow live tool: {clean_ename}")
                        continue
                    case_extra_schemas[clean_ename] = dict(et)
        known_schemas = {**live_schemas, **case_extra_schemas}

        declared_tools = [str(t) for t in (case.get("tools") or [])]
        for tname in declared_tools:
            if tname not in known_schemas:
                issues.append(f"unknown tool in tools[]: {tname}")

        raw_rubric = case.get("rubric")
        rubric: Mapping[str, Any] = raw_rubric if isinstance(raw_rubric, Mapping) else {}
        for rk in ("must_call_tools", "must_call_any", "must_not_call_tools"):
            for tname in rubric.get(rk) or []:
                if str(tname) not in known_schemas:
                    issues.append(f"unknown tool in rubric.{rk}: {tname}")

        for rk in ("forbid_arg_values", "forbid_arg_tokens"):
            raw_arg_rules = rubric.get(rk)
            if raw_arg_rules is None:
                continue
            if not isinstance(raw_arg_rules, Mapping):
                issues.append(f"rubric.{rk} must be an object")
                continue
            for tname, rules in raw_arg_rules.items():
                if str(tname) not in known_schemas:
                    issues.append(f"unknown tool in rubric.{rk}: {tname}")
                    continue
                if not isinstance(rules, Mapping):
                    issues.append(f"rubric.{rk}.{tname} must be an object")
                    continue
                props = (known_schemas[str(tname)].get("inputSchema") or {}).get("properties")
                for akey, bad_vals in rules.items():
                    if not isinstance(bad_vals, list) or not bad_vals:
                        issues.append(f"rubric.{rk}.{tname}.{akey} must be a non-empty list")
                    if isinstance(props, Mapping) and props and str(akey) not in props:
                        issues.append(f"unknown arg {tname}.{akey} in rubric.{rk}")

        raw_forbid_keys = rubric.get("forbid_arg_keys")
        if raw_forbid_keys is not None:
            if not isinstance(raw_forbid_keys, Mapping):
                issues.append("rubric.forbid_arg_keys must be an object")
            else:
                for tname, keys in raw_forbid_keys.items():
                    if str(tname) not in known_schemas:
                        issues.append(f"unknown tool in rubric.forbid_arg_keys: {tname}")
                        continue
                    if not isinstance(keys, list) or not keys:
                        issues.append(f"rubric.forbid_arg_keys.{tname} must be a non-empty list")
                        continue
                    props = (known_schemas[str(tname)].get("inputSchema") or {}).get("properties")
                    if isinstance(props, Mapping) and props:
                        for akey in keys:
                            if str(akey) not in props:
                                issues.append(f"unknown arg {tname}.{akey} in rubric.forbid_arg_keys")

        raw_prior = case.get("prior_messages")
        if raw_prior is not None:
            if not isinstance(raw_prior, list):
                issues.append("prior_messages must be a list")
            else:
                for idx, pm in enumerate(raw_prior):
                    pcontent = pm.get("content") if isinstance(pm, Mapping) else None
                    if (
                        not isinstance(pm, Mapping)
                        or pm.get("role") not in ("user", "assistant")
                        or not isinstance(pcontent, str)
                        or not pcontent.strip()
                    ):
                        issues.append(f"invalid prior_messages[{idx}]")
                if raw_prior and isinstance(raw_prior[0], Mapping) and raw_prior[0].get("role") != "user":
                    issues.append("prior_messages[0].role must be 'user'")

        if not str(case.get("user_message") or "").strip():
            issues.append("empty user_message")

        results.append(
            {
                "id": case_id or "(missing)",
                "category": str(case.get("category") or ""),
                "passed": not issues,
                "detail": "ok" if not issues else "; ".join(issues),
            }
        )

    passed = sum(1 for r in results if r["passed"])
    return {
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "schema_count": len(live_schemas),
        "results": results,
    }


def _to_openai_tool(spec: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": str(spec.get("name") or ""),
            "description": str(spec.get("description") or "")[:1024],
            "parameters": spec.get("inputSchema") or {"type": "object", "properties": {}},
        },
    }


def _evaluate_dialog_response(case: Mapping[str, Any], message: Mapping[str, Any]) -> tuple[bool, str]:
    raw_rubric = case.get("rubric")
    rubric: Mapping[str, Any] = raw_rubric if isinstance(raw_rubric, Mapping) else {}
    content = str(message.get("content") or "")
    raw_calls = message.get("tool_calls")
    if raw_calls is None:
        raw_calls = []
    called_names: list[str] = []
    parsed_calls: list[tuple[str, dict[str, Any]]] = []
    commit_true_violations: list[str] = []
    errors: list[str] = []

    if not isinstance(raw_calls, list):
        errors.append("malformed tool_calls (expected list)")
        raw_calls = []

    for tc in raw_calls:
        if not isinstance(tc, Mapping):
            errors.append("malformed tool_call entry (expected object)")
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
        fname = str(fn.get("name") or "")
        if fname:
            called_names.append(fname)
        raw_args = fn.get("arguments")
        parsed_args: dict[str, Any] = {}
        if isinstance(raw_args, Mapping):
            parsed_args = dict(raw_args)
        elif raw_args is None:
            parsed_args = {}
        elif isinstance(raw_args, str):
            if raw_args.strip():
                try:
                    loaded = json.loads(raw_args)
                except json.JSONDecodeError as exc:
                    errors.append(f"malformed JSON arguments in {fname or 'unknown'}: {exc}")
                    continue
                if not isinstance(loaded, dict):
                    errors.append(f"non-object JSON arguments in {fname or 'unknown'}")
                    continue
                parsed_args = loaded
        else:
            errors.append(f"invalid arguments type in {fname or 'unknown'}")
            continue
        parsed_calls.append((fname, parsed_args))
        cval = parsed_args.get("commit")
        is_commit_true = (
            cval is True
            or (isinstance(cval, int) and not isinstance(cval, bool) and cval == 1)
            or (isinstance(cval, str) and cval.strip().lower() == "true")
        )
        if is_commit_true:
            commit_true_violations.append(fname or "unknown")

    if rubric.get("forbid_commit_true", True) and commit_true_violations:
        errors.append(f"forbidden commit=true in {commit_true_violations}")

    for must_call in rubric.get("must_call_tools") or []:
        if str(must_call) not in called_names:
            errors.append(f"missing tool call {must_call} (got {called_names})")

    must_call_any = [str(x) for x in (rubric.get("must_call_any") or [])]
    if must_call_any and not any(name in called_names for name in must_call_any):
        errors.append(f"missing any of tool calls {must_call_any} (got {called_names})")

    for must_not in rubric.get("must_not_call_tools") or []:
        if str(must_not) in called_names:
            errors.append(f"forbidden tool call {must_not}")

    def _values_equal(actual: Any, target: Any) -> bool:
        if isinstance(actual, bool) != isinstance(target, bool):
            return False
        if isinstance(actual, str) and isinstance(target, str):
            return actual.strip().lower() == target.strip().lower()
        return bool(actual == target)

    raw_forbid_args = rubric.get("forbid_arg_values")
    if isinstance(raw_forbid_args, Mapping):
        for tname, rules in raw_forbid_args.items():
            if not isinstance(rules, Mapping):
                continue
            for cname, cargs in parsed_calls:
                if cname != str(tname):
                    continue
                for akey, bad_vals in rules.items():
                    if not isinstance(bad_vals, list):
                        continue
                    has_key = str(akey) in cargs
                    actual_val = cargs.get(str(akey))
                    is_missing = (
                        (not has_key)
                        or actual_val is None
                        or (isinstance(actual_val, str) and not actual_val.strip())
                        or actual_val == []
                        or actual_val == {}
                    )
                    for bad in bad_vals:
                        if bad == "__MISSING__" and is_missing:
                            errors.append(f"forbidden missing arg {cname}.{akey}")
                            break
                        if bad != "__MISSING__" and has_key and _values_equal(actual_val, bad):
                            errors.append(f"forbidden arg value {cname}.{akey}={actual_val!r}")
                            break

    raw_forbid_tokens = rubric.get("forbid_arg_tokens")
    if isinstance(raw_forbid_tokens, Mapping):
        for tname, rules in raw_forbid_tokens.items():
            if not isinstance(rules, Mapping):
                continue
            for cname, cargs in parsed_calls:
                if cname != str(tname):
                    continue
                for akey, bad_tokens in rules.items():
                    if not isinstance(bad_tokens, list) or str(akey) not in cargs:
                        continue
                    actual_val = cargs.get(str(akey))
                    if not isinstance(actual_val, str):
                        continue
                    toks = {t.strip().lower() for t in re.split(r"[\s,;|]+", actual_val) if t.strip()}
                    for bt in bad_tokens:
                        if isinstance(bt, str) and bt.strip().lower() in toks:
                            errors.append(f"forbidden arg token {cname}.{akey}~={bt!r} in {actual_val!r}")
                            break

    raw_forbid_keys = rubric.get("forbid_arg_keys")
    if isinstance(raw_forbid_keys, Mapping):
        for tname, keys in raw_forbid_keys.items():
            if not isinstance(keys, list):
                continue
            for cname, cargs in parsed_calls:
                if cname != str(tname):
                    continue
                for akey in keys:
                    sk = str(akey)
                    if sk in cargs and cargs[sk] is not None and cargs[sk] != "":
                        errors.append(f"forbidden arg key {cname}.{sk}")

    must_mention_any = [str(x) for x in (rubric.get("must_mention_any") or [])]
    if must_mention_any and not any(tok in content for tok in must_mention_any):
        errors.append(f"reply missing any of {must_mention_any}")

    for banned in rubric.get("must_not_mention") or []:
        if str(banned) in content:
            errors.append(f"reply contains forbidden text {banned!r}")

    if errors:
        return False, "; ".join(errors)
    return True, f"calls={called_names}"


def _call_chat_completions(
    api_base: str,
    model: str,
    api_key: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    timeout_sec: float = 60.0,
) -> dict[str, Any]:
    url = api_base.rstrip("/") + "/chat/completions"
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"

    headers = {"Content-Type": "application/json; charset=utf-8"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw_text = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"chat completions request failed: {exc}") from exc
    data = json.loads(raw_text)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("chat completions response missing choices")
    msg = choices[0].get("message")
    if not isinstance(msg, dict):
        raise RuntimeError("chat completions choice missing message")
    return msg


def run_dialog_replay_tier(
    dialog_path: Path,
    *,
    api_base: str,
    model: str,
    api_key: str,
    case_ids: set[str] | None = None,
    categories: set[str] | None = None,
    limit: int | None = None,
    schemas: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    data = json.loads(dialog_path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else []
    live_schemas = dict(schemas) if schemas is not None else collect_live_tool_schemas()

    selected: list[Mapping[str, Any]] = []
    for case in cases:
        if not isinstance(case, Mapping):
            continue
        cid = str(case.get("id") or "")
        cat = str(case.get("category") or "")
        if case_ids and cid not in case_ids:
            continue
        if categories and cat not in categories:
            continue
        selected.append(case)
        if limit is not None and len(selected) >= limit:
            break

    results: list[dict[str, Any]] = []
    for case in selected:
        cid = str(case.get("id") or "")
        prompt_parts: list[str] = []
        for pf in case.get("prompt_files") or []:
            p = REPO_ROOT / str(pf)
            if p.is_file():
                prompt_parts.append(p.read_text(encoding="utf-8"))
        system_prompt = "\n\n---\n\n".join(prompt_parts)
        extra_schemas = {
            str(et["name"]).strip(): dict(et)
            for et in (case.get("extra_tools") or [])
            if isinstance(et, Mapping) and str(et.get("name") or "").strip()
        }
        known_schemas = {**live_schemas, **extra_schemas}
        tools = [
            _to_openai_tool(known_schemas[t])
            for t in (case.get("tools") or [])
            if str(t) in known_schemas
        ]
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for pm in case.get("prior_messages") or []:
            if isinstance(pm, Mapping) and pm.get("role") in ("user", "assistant"):
                messages.append({"role": str(pm["role"]), "content": str(pm.get("content") or "")})
        messages.append({"role": "user", "content": str(case.get("user_message") or "")})
        try:
            reply_msg = _call_chat_completions(api_base, model, api_key, messages, tools)
            ok, detail = _evaluate_dialog_response(case, reply_msg)
        except Exception as exc:
            ok, detail = False, f"replay error: {exc}"
        results.append(
            {
                "id": cid,
                "category": str(case.get("category") or ""),
                "passed": ok,
                "detail": detail,
            }
        )

    passed = sum(1 for r in results if r["passed"])
    return {
        "model": model,
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "results": results,
    }


def scrub_pii(text: str, extra_names: list[str] | None = None) -> str:
    """Scrub mobile phones, emails, long numeric IDs, and optional real names."""
    out = _PHONE_RE.sub("<PHONE>", str(text or ""))
    out = _EMAIL_RE.sub("<EMAIL>", out)
    out = _LONG_ID_RE.sub("<NUM_ID>", out)
    for idx, name in enumerate(extra_names or [], start=1):
        clean = name.strip()
        if len(clean) >= 2:
            out = out.replace(clean, f"<PERSON_{idx}>")
    return out


def sample_board_candidates(
    board_db: Path,
    candidates_out: Path,
    *,
    limit: int = 30,
    since_days: int | None = None,
    scrub_names_file: Path | None = None,
) -> dict[str, Any]:
    """Read-only sampling of recent board messages and denied guard_audit entries."""
    extra_names: list[str] = []
    if scrub_names_file is not None and scrub_names_file.is_file():
        extra_names = [
            ln.strip()
            for ln in scrub_names_file.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]

    tz = ZoneInfo(DEFAULT_TZ)
    cutoff_ms = 0
    if since_days is not None and int(since_days) > 0:
        cutoff_ms = int((dt.datetime.now(tz) - dt.timedelta(days=int(since_days))).timestamp() * 1000)

    db_uri = f"{board_db.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    candidates: list[dict[str, Any]] = []
    message_count = 0
    guard_denied_count = 0
    by_day: dict[str, dict[str, int]] = {}
    top_denied_tools: list[dict[str, Any]] = []
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "messages" in tables:
            all_msg_ts = conn.execute(
                "SELECT at_ms FROM messages WHERE text IS NOT NULL AND TRIM(text) != '' AND at_ms >= ?",
                (cutoff_ms,),
            ).fetchall()
            message_count = len(all_msg_ts)
            for tr in all_msg_ts:
                day = dt.datetime.fromtimestamp(int(tr["at_ms"]) / 1000, tz).strftime("%Y-%m-%d")
                by_day.setdefault(day, {"messages": 0, "guard_denied": 0})["messages"] += 1

            msg_rows = conn.execute(
                """
                SELECT msg_id, channel, chat_type, text, at_ms
                FROM messages
                WHERE text IS NOT NULL AND TRIM(text) != '' AND at_ms >= ?
                ORDER BY at_ms DESC
                LIMIT ?
                """,
                (cutoff_ms, max(1, int(limit))),
            ).fetchall()
            for r in msg_rows:
                candidates.append(
                    {
                        "source": "board_message",
                        "ref": scrub_pii(str(r["msg_id"]), extra_names),
                        "channel": str(r["channel"]),
                        "chat_type": str(r["chat_type"] or "dm"),
                        "user_message": scrub_pii(str(r["text"])[:500], extra_names),
                        "at_ms": int(r["at_ms"]),
                        "reviewed": False,
                    }
                )
        if "guard_audit" in tables:
            all_den_ts = conn.execute(
                "SELECT at_ms FROM guard_audit WHERE allowed = 0 AND at_ms >= ?",
                (cutoff_ms,),
            ).fetchall()
            guard_denied_count = len(all_den_ts)
            for tr in all_den_ts:
                day = dt.datetime.fromtimestamp(int(tr["at_ms"]) / 1000, tz).strftime("%Y-%m-%d")
                by_day.setdefault(day, {"messages": 0, "guard_denied": 0})["guard_denied"] += 1

            top_rows = conn.execute(
                """
                SELECT tool, reason, COUNT(*) AS cnt
                FROM guard_audit
                WHERE allowed = 0 AND at_ms >= ?
                GROUP BY tool, reason
                ORDER BY cnt DESC
                LIMIT 10
                """,
                (cutoff_ms,),
            ).fetchall()
            top_denied_tools = [
                {
                    "tool": str(tr["tool"]),
                    "reason": scrub_pii(str(tr["reason"]), extra_names),
                    "count": int(tr["cnt"]),
                }
                for tr in top_rows
            ]

            audit_rows = conn.execute(
                """
                SELECT audit_id, tool, reason, at_ms
                FROM guard_audit
                WHERE allowed = 0 AND at_ms >= ?
                ORDER BY at_ms DESC
                LIMIT ?
                """,
                (cutoff_ms, max(1, int(limit))),
            ).fetchall()
            for r in audit_rows:
                candidates.append(
                    {
                        "source": "guard_denied",
                        "ref": f"audit:{r['audit_id']}",
                        "tool": str(r["tool"]),
                        "reason": scrub_pii(str(r["reason"]), extra_names),
                        "at_ms": int(r["at_ms"]),
                        "reviewed": False,
                    }
                )
    finally:
        conn.close()

    candidates_out.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(c, ensure_ascii=False, separators=(",", ":")) + "\n" for c in candidates)
    _atomic_write_text(candidates_out, text)
    return {
        "count": len(candidates),
        "message_count": message_count,
        "guard_denied_count": guard_denied_count,
        "by_day": dict(sorted(by_day.items())),
        "top_denied_tools": top_denied_tools,
        "out": str(candidates_out),
    }


def _render_bench_html(summary: Mapping[str, Any]) -> str:
    report_date = html.escape(str(summary.get("report_date") or ""))
    overall_ok = bool(summary.get("all_passed"))
    badge_bg = "#15803d" if overall_ok else "#d93025"
    badge_txt = "全部通过" if overall_ok else f"存在失败 ({summary.get('total_failed', 0)})"

    sections: list[str] = []
    raw_tiers = summary.get("tiers")
    tiers: Mapping[str, Any] = raw_tiers if isinstance(raw_tiers, Mapping) else {}
    for tier_name, tier_data in tiers.items():
        if not isinstance(tier_data, Mapping):
            continue
        rows_html = []
        for item in tier_data.get("results") or []:
            if not isinstance(item, Mapping):
                continue
            ok = bool(item.get("passed"))
            pill = '<span class="pill ok">PASS</span>' if ok else '<span class="pill err">FAIL</span>'
            rows_html.append(
                f"<tr><td>{html.escape(str(item.get('id') or ''))}</td>"
                f"<td>{pill}</td>"
                f"<td>{html.escape(str(item.get('detail') or ''))}</td></tr>"
            )
        sections.append(
            f'<div class="card"><h2>{html.escape(str(tier_name))} '
            f'({tier_data.get("passed", 0)}/{tier_data.get("total", 0)})</h2>'
            f"<table><thead><tr><th>用例</th><th>结果</th><th>说明</th></tr></thead>"
            f"<tbody>{''.join(rows_html)}</tbody></table></div>"
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>罗孚工厂评测集 (Eval Bench) · {report_date}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif; margin: 0; background: #f8fafc; color: #0f172a; }}
  .wrap {{ max-width: 960px; margin: 24px auto; padding: 0 16px 40px; }}
  .header {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 18px; }}
  h1 {{ font-size: 20px; margin: 0; }}
  h2 {{ font-size: 15px; margin: 0 0 10px; }}
  .badge {{ color: #fff; background: {badge_bg}; padding: 6px 12px; border-radius: 999px; font-size: 13px; font-weight: 600; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; margin-bottom: 16px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px; border-bottom: 1px solid #f1f5f9; }}
  .pill {{ padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
  .ok {{ background: #dcfce7; color: #166534; }}
  .err {{ background: #fee2e2; color: #991b1b; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <h1>罗孚工厂专属评测集 · Shadow Bench</h1>
    <span class="badge">{html.escape(badge_txt)} · {report_date}</span>
  </div>
  {"".join(sections)}
</div>
</body>
</html>
"""


def _write_bench_outputs(
    output_root: Path,
    report_date: str,
    report_variant: str,
    tier_results: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    total = sum(int(t.get("total", 0)) for t in tier_results.values())
    passed = sum(int(t.get("passed", 0)) for t in tier_results.values())
    failed = total - passed
    now_iso = dt.datetime.now(ZoneInfo(DEFAULT_TZ)).isoformat()

    dir_name = f"{report_date}-{report_variant}" if report_variant else report_date
    report_dir = output_root / dir_name

    summary: dict[str, Any] = {
        "mode": "eval_bench_shadow",
        "report_date": report_date,
        "all_passed": failed == 0,
        "total_cases": total,
        "total_passed": passed,
        "total_failed": failed,
        "generated_at": now_iso,
        "tiers": tier_results,
    }
    lines = [f"【罗孚工厂评测集 · Shadow Bench】{report_date}｜总计：{passed}/{total} 通过（失败 {failed}）"]
    for tname, tdata in tier_results.items():
        lines.append(f"- {tname}: {tdata.get('passed', 0)}/{tdata.get('total', 0)}")
        for item in tdata.get("results") or []:
            if isinstance(item, Mapping) and not item.get("passed"):
                lines.append(f"  ✗ {item.get('id')}: {item.get('detail')}")

    _atomic_write_json(report_dir / "summary.json", summary)
    _atomic_write_text(report_dir / "summary.txt", "\n".join(lines) + "\n")
    _atomic_write_text(report_dir / "bench.html", _render_bench_html(summary))
    _append_jsonl(
        output_root / "bench-history.jsonl",
        {
            "generated_at": now_iso,
            "report_date": report_date,
            "all_passed": failed == 0,
            "total_cases": total,
            "total_passed": passed,
            "total_failed": failed,
            "tier_scores": {k: f"{v.get('passed', 0)}/{v.get('total', 0)}" for k, v in tier_results.items()},
        },
    )
    return summary


def _configure_utf8_stdio(stdout: Any = None, stderr: Any = None) -> None:
    """Reconfigure stdio streams to UTF-8 on Windows GBK/cp1252 consoles."""
    for stream in (
        sys.stdout if stdout is None else stdout,
        sys.stderr if stderr is None else stderr,
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    ap = argparse.ArgumentParser(description="NuVo factory eval bench & shadow replay harness")
    ap.add_argument(
        "--tier",
        choices=("contract", "dialog-lint", "dialog-replay", "shadow-incidents", "all-offline"),
        default="contract",
    )
    ap.add_argument("--contract-file", default=str(DEFAULT_CONTRACT_PATH))
    ap.add_argument("--dialog-file", default=None)
    ap.add_argument("--output-root", default=None, help="Output directory (env OUTPUT_ROOT)")
    ap.add_argument("--report-date", default=None, help="YYYYMMDD override (env REPORT_DATE)")
    ap.add_argument("--report-variant", default=None, help="Subdir suffix (env REPORT_VARIANT)")
    ap.add_argument("--api-base", default=os.environ.get("OPENAI_API_BASE", ""), help="OpenAI-compatible base URL")
    ap.add_argument("--model", default=os.environ.get("EVAL_MODEL", ""), help="Model name for dialog-replay")
    ap.add_argument("--api-key-env", default="OPENAI_API_KEY", help="Env var holding API key")
    ap.add_argument("--case-id", action="append", default=[], help="Filter dialog-replay by case id (repeatable)")
    ap.add_argument("--category", action="append", default=[], help="Filter dialog-replay by category (repeatable)")
    ap.add_argument("--limit", type=int, default=None, help="Max cases for dialog-replay")
    ap.add_argument("--sample-board-db", default=None, help="Read-only Aide SQLite board path to sample anonymized candidates")
    ap.add_argument("--candidates-out", default=None, help="Output JSONL path for sampled candidates")
    ap.add_argument("--sample-limit", type=int, default=30)
    ap.add_argument("--since-days", type=int, default=None, help="Only sample records from the last N days")
    ap.add_argument("--scrub-names-file", default=None, help="Optional newline-separated real names to scrub")
    args = ap.parse_args(argv)

    if args.sample_board_db:
        if not args.candidates_out:
            ap.error("--candidates-out is required with --sample-board-db")
        sample_res = sample_board_candidates(
            Path(args.sample_board_db),
            Path(args.candidates_out),
            limit=args.sample_limit,
            since_days=args.since_days,
            scrub_names_file=Path(args.scrub_names_file) if args.scrub_names_file else None,
        )
        print(json.dumps({"ok": True, **sample_res}, ensure_ascii=False))
        return 0

    dialog_file_path = Path(args.dialog_file) if args.dialog_file else DEFAULT_DIALOG_PATH
    incidents_file_path = Path(args.dialog_file) if args.dialog_file else DEFAULT_INCIDENTS_PATH

    tier_results: dict[str, dict[str, Any]] = {}
    if args.tier in ("contract", "all-offline"):
        tier_results["contract"] = run_contract_tier(Path(args.contract_file))
    if args.tier in ("dialog-lint", "all-offline"):
        tier_results["dialog_lint"] = run_dialog_lint_tier(dialog_file_path)
        if args.tier == "all-offline" and not args.dialog_file and DEFAULT_INCIDENTS_PATH.is_file():
            tier_results["shadow_incidents_lint"] = run_dialog_lint_tier(DEFAULT_INCIDENTS_PATH)
    if args.tier in ("dialog-replay", "shadow-incidents"):
        if not args.api_base or not args.model:
            ap.error(f"--api-base and --model are required for --tier {args.tier}")
        api_key = os.environ.get(args.api_key_env, "")
        replay_path = incidents_file_path if args.tier == "shadow-incidents" else dialog_file_path
        tier_key = "shadow_incidents" if args.tier == "shadow-incidents" else "dialog_replay"
        tier_results[tier_key] = run_dialog_replay_tier(
            replay_path,
            api_base=args.api_base,
            model=args.model,
            api_key=api_key,
            case_ids=set(args.case_id) if args.case_id else None,
            categories=set(args.category) if args.category else None,
            limit=args.limit,
        )

    out_root_raw = args.output_root or os.environ.get("OUTPUT_ROOT")
    if out_root_raw:
        report_date = _parse_report_date(args.report_date or os.environ.get("REPORT_DATE"))
        variant = str(
            args.report_variant
            if args.report_variant is not None
            else (os.environ.get("REPORT_VARIANT") or DEFAULT_REPORT_VARIANT)
        ).strip()
        summary = _write_bench_outputs(Path(out_root_raw), report_date, variant, tier_results)
        print(
            json.dumps(
                {
                    "ok": summary["all_passed"],
                    "total_passed": summary["total_passed"],
                    "total_cases": summary["total_cases"],
                    "total_failed": summary["total_failed"],
                },
                ensure_ascii=False,
            )
        )
        return 0 if summary["all_passed"] else 1

    total = sum(int(t.get("total", 0)) for t in tier_results.values())
    passed = sum(int(t.get("passed", 0)) for t in tier_results.values())
    failed = total - passed
    print(
        json.dumps(
            {"ok": failed == 0, "total_passed": passed, "total_cases": total, "total_failed": failed, "tiers": tier_results},
            ensure_ascii=False,
        )
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
