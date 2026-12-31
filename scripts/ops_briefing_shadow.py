#!/usr/bin/env python3
"""Shadow-mode executive anomaly & pending-decision briefing for NuVo (Rover) Pulsar.

Strictly read-only and shadow-only:
- Never calls any ERP/QMS write tool.
- Never sends any IM message (ignores SEND_DAILY_REPORT=1; records shadow_only=true).
- When minting a capability token from ``config/permissions.json``, restricts ``locks``
  strictly to ``("erp_read", "qms_read")`` regardless of broader principal grants.
- Compatible with ``workflows.aide.ops.daily_report --dry-run`` (honors ``REPORT_DATE``,
  ``OUTPUT_ROOT``, ``REPORT_VARIANT`` and writes ``summary.json``, ``summary.txt``,
  and ``briefing.html``).
- Boss-facing outputs (``summary.txt`` and ``briefing.html``) contain pure factory
  business & quality language only — zero backend/architecture telemetry.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from adapters._pilot_env import load_pilot_env  # noqa: E402

DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "ops-briefing.example.json"
DEFAULT_TZ = "Asia/Shanghai"
DEFAULT_REPORT_VARIANT = "ops-briefing-shadow"
READONLY_ALLOWED_LOCKS: frozenset[str] = frozenset({"erp_read", "qms_read"})

DEFAULT_THRESHOLDS: dict[str, Any] = {
    "po_overdue_days": 5,
    "po_pending_amount_warn": 100000.0,
    "erp_excluded_dbs": ["nuvo"],
    "erp_db_display_names": {
        "newnuvo": "新罗孚",
        "hangka": "杭咖",
        "maixu": "麦序",
        "nuvo": "老罗孚(历史)",
    },
    "process_lookback_days": 14,
    "process_unrepaired_warn": 3,
    "patrol_lookback_days": 3,
    "expected_patrol_departments": ["二工段装配一", "二工段装配二", "三工段"],
    "qa_limit": 20,
}

SOURCE_DISPLAY_NAMES: dict[str, str] = {
    "erp_po": "采购系统",
    "qms_process": "产线质量系统",
    "qms_patrol": "现场巡检记录",
    "qms_qa": "成品检验系统",
}

FINDING_CATEGORY_LABELS: dict[str, str] = {
    "erp_po": "采购",
    "qms_process": "产线质量",
    "qms_patrol": "现场巡检",
    "qms_qa": "成品检验",
}


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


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


def _parse_report_date(raw: str | None, tz_name: str = DEFAULT_TZ) -> date:
    if raw and str(raw).strip():
        s = str(raw).strip()
        if len(s) == 8 and s.isdigit():
            return datetime.strptime(s, "%Y%m%d").replace(tzinfo=ZoneInfo(tz_name)).date()
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=ZoneInfo(tz_name)).date()
    return (datetime.now(ZoneInfo(tz_name)) - timedelta(days=1)).date()


def _parse_ymd(raw: Any) -> date | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    if len(s) == 8 and s.isdigit():
        try:
            return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        except ValueError:
            return None
    return None


def _to_float(raw: Any) -> float:
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    try:
        return float(str(raw).replace(",", "").strip())
    except ValueError:
        return 0.0


def _to_int(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    try:
        return int(float(str(raw).strip()))
    except ValueError:
        return 0


def _is_truthy(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    return str(raw or "").strip().lower() in {"1", "true", "yes", "是", "已审核"}


def load_config(config_path: Path | None) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    if config_path is not None and config_path.is_file():
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            cfg = loaded
    merged_thresholds = dict(DEFAULT_THRESHOLDS)
    if isinstance(cfg.get("thresholds"), dict):
        merged_thresholds.update(cfg["thresholds"])
    cfg["thresholds"] = merged_thresholds
    cfg.setdefault("report_variant", DEFAULT_REPORT_VARIANT)
    cfg.setdefault("timezone", DEFAULT_TZ)
    cfg.setdefault("gateway_url", "http://127.0.0.1:8891")
    cfg.setdefault("caller_identity", "admin_primary")
    cfg.setdefault("signing_key_env", "PULSAR_GATEWAY_SIGNING_KEY")
    cfg.setdefault("token_ttl_sec", 300)
    return cfg


def _principal_allowed_readonly_locks(perms: Mapping[str, Any], principal: str) -> list[str]:
    """Compute strictly read-only locks intersected with what ``principal`` may hold."""
    identities = perms.get("identities") if isinstance(perms.get("identities"), Mapping) else {}
    entry = identities.get(principal) if isinstance(identities, Mapping) else None
    roles: set[str] = set()
    if isinstance(entry, Mapping):
        raw_roles = entry.get("roles")
        if isinstance(raw_roles, list):
            roles = {str(r).strip() for r in raw_roles if str(r).strip()}
    locks_cfg = perms.get("locks") if isinstance(perms.get("locks"), Mapping) else {}
    if not isinstance(locks_cfg, Mapping) or not locks_cfg:
        return []
    granted: list[str] = []
    for lock_name in sorted(READONLY_ALLOWED_LOCKS):
        spec = locks_cfg.get(lock_name)
        if not isinstance(spec, Mapping):
            continue
        allow = spec.get("allow")
        if not isinstance(allow, list):
            continue
        allow_set = {str(x).strip() for x in allow if str(x).strip()}
        if (
            principal in allow_set
            or (principal == "admin_primary" and "owner" in allow_set)
            or any(f"role:{r}" in allow_set for r in roles)
        ):
            granted.append(lock_name)
    return granted


def mint_readonly_cap_token(
    permissions_path: Path,
    signing_key: str,
    principal: str = "admin_primary",
    *,
    ttl_sec: int = 300,
    now_sec: int | None = None,
) -> str:
    """Mint a short-lived HMAC-SHA256 cap token compatible with ``workflows.aide.policy.verify_cap_token``.

    SECURITY INVARIANT: ``locks`` is strictly capped to ``{"erp_read", "qms_read"}``
    intersected with what ``principal`` actually holds in ``permissions.json``.
    Write locks are NEVER minted by this helper.
    """
    if not signing_key:
        raise ValueError("signing_key must not be empty")
    perms: dict[str, Any] = {}
    if permissions_path.is_file():
        loaded = json.loads(permissions_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            perms = loaded

    identities = perms.get("identities") if isinstance(perms.get("identities"), Mapping) else {}
    entry = identities.get(principal) if isinstance(identities, Mapping) else {}
    if not isinstance(entry, Mapping):
        entry = {}

    readonly_locks = _principal_allowed_readonly_locks(perms, principal)
    # Double-check invariant: never emit any lock outside READONLY_ALLOWED_LOCKS
    readonly_locks = sorted(set(readonly_locks) & READONLY_ALLOWED_LOCKS)

    now = int(now_sec if now_sec is not None else time.time())
    payload: dict[str, Any] = {
        "run_id": f"shadow-briefing-{now}",
        "principal": str(principal or "anonymous"),
        "locks": readonly_locks,
        "confirm_tools": [],
        "iat": now,
        "exp": now + max(1, min(int(ttl_sec), 3600)),
        "synthetic": True,
        "chat_type": "dm",
    }
    raw_accounts = entry.get("accounts")
    if isinstance(raw_accounts, Mapping) and raw_accounts:
        payload["accounts"] = dict(raw_accounts)
    raw_roles = entry.get("roles")
    if isinstance(raw_roles, list):
        clean_roles = sorted({str(r).strip() for r in raw_roles if str(r).strip()})
        if clean_roles:
            payload["roles"] = clean_roles
    raw_ids = entry.get("ids")
    if isinstance(raw_ids, list) and raw_ids:
        cid = str(raw_ids[0]).strip()
        if cid:
            payload["contact_id"] = cid

    body_b64 = _b64u_encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    sig = hmac.new(signing_key.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b64}.{_b64u_encode(sig)}"


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def call_gateway_mcp(
    gateway_url: str,
    cap_token: str,
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Call a single read-only tool on Pulsar ToolGatewayServer via JSON-RPC /mcp."""
    base_url = gateway_url.strip().rstrip("/")
    req_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": dict(arguments or {})},
    }
    req = urllib.request.Request(
        f"{base_url}/mcp",
        data=json.dumps(req_body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {cap_token}",
        },
        method="POST",
    )
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if _is_loopback_url(req.full_url)
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            raw_text = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"gateway call {tool_name} failed: {exc}") from exc

    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise RuntimeError(f"gateway returned non-object for {tool_name}")
    if data.get("error") is not None:
        err = data["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise RuntimeError(f"gateway RPC error for {tool_name}: {msg}")

    result = data.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"gateway result missing for {tool_name}")
    is_error = bool(result.get("isError", False))
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and not is_error:
        return structured

    content = result.get("content")
    text = ""
    if isinstance(content, list):
        text = "\n".join(str(item["text"]) for item in content if isinstance(item, dict) and "text" in item)
    if is_error:
        raise RuntimeError(f"tool {tool_name} error: {text[:300]}")
    if text.strip():
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    return {}


def _extract_list(payload: Mapping[str, Any], *keys: str) -> list[dict[str, Any]]:
    for key in keys:
        val = payload.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    return []


def _format_po_brief(item: Mapping[str, Any], *, include_days: bool = False, include_stage: bool = False) -> str:
    parts: list[str] = []
    if item.get("supplier"):
        parts.append(str(item["supplier"]))
    if item.get("by_man"):
        parts.append(str(item["by_man"]))
    parts.append(f"¥{float(item.get('amount') or 0.0):,.2f}")
    if include_stage and item.get("stage_label"):
        parts.append(str(item["stage_label"]))
    if include_days:
        parts.append(f"已挂 {int(item.get('days_old') or 0)} 天")
    inner = "，".join(parts)
    return f"{item.get('po_no', '')}（{inner}）"


def collect_erp_po(data: Mapping[str, Any], ref_date: date, thresholds: Mapping[str, Any]) -> dict[str, Any]:
    overdue_days = _to_int(thresholds.get("po_overdue_days", 5))
    amount_warn = _to_float(thresholds.get("po_pending_amount_warn", 100000.0))
    raw_excluded = thresholds.get("erp_excluded_dbs")
    excluded_dbs = {
        str(x).strip().lower() for x in (raw_excluded if isinstance(raw_excluded, list) else []) if str(x).strip()
    }
    raw_display_names = thresholds.get("erp_db_display_names")
    db_display_names: dict[str, str] = {}
    if isinstance(raw_display_names, Mapping):
        for k, v in raw_display_names.items():
            kk = str(k).strip().lower()
            vv = str(v).strip()
            if kk and vv:
                db_display_names[kk] = vv

    raw_orders: list[dict[str, Any]] = []
    if isinstance(data.get("orders"), list):
        raw_orders = [o for o in data["orders"] if isinstance(o, dict)]
    elif isinstance(data.get("databases"), list):
        for db_entry in data["databases"]:
            if not isinstance(db_entry, Mapping):
                continue
            db_name = str(db_entry.get("db") or db_entry.get("database") or "")
            for key in ("orders", "rows", "items"):
                sub = db_entry.get(key)
                if isinstance(sub, list):
                    for row in sub:
                        if isinstance(row, dict):
                            enriched = dict(row)
                            enriched.setdefault("db", db_name)
                            raw_orders.append(enriched)
                    break
    else:
        raw_orders = _extract_list(data, "rows", "items")

    excluded_legacy_count = 0
    buyer_count = 0
    audit_count = 0
    total_amount = 0.0
    active_count = 0
    overdue_items: list[dict[str, Any]] = []
    large_recent_items: list[dict[str, Any]] = []
    remaining_items: list[dict[str, Any]] = []

    for row in raw_orders:
        db_raw = str(row.get("db") or row.get("database") or "").strip()
        if db_raw.lower() in excluded_dbs:
            excluded_legacy_count += 1
            continue
        active_count += 1
        status = str(row.get("status") or row.get("状态") or "").strip()
        if status == "采购员确认":
            audit_count += 1
            stage_label = "待主管审核"
        else:
            buyer_count += 1
            stage_label = "待采购员确认"
        amount = _to_float(
            row.get("total_amount")
            or row.get("amount_tax")
            or row.get("tax_amount")
            or row.get("含税金额")
            or row.get("金额")
        )
        total_amount += amount
        po_date = _parse_ymd(
            row.get("stock_date")
            or row.get("po_date")
            or row.get("make_date")
            or row.get("date")
            or row.get("采购日期")
        )
        days_old = (ref_date - po_date).days if po_date is not None else 0
        if days_old < 0:
            days_old = 0
        company = db_display_names.get(db_raw.lower(), db_raw or "未标注")
        summary_item = {
            "db": db_raw,
            "company": company,
            "po_no": str(row.get("po_no") or row.get("单号") or ""),
            "status": status or "新单",
            "stage_label": stage_label,
            "po_date": po_date.isoformat() if po_date else "",
            "days_old": days_old,
            "by_man": str(row.get("stock_man") or row.get("make_man") or row.get("by_man") or row.get("采购员") or "").strip(),
            "supplier": str(row.get("supplier_name") or row.get("supplier") or row.get("供应商") or "").strip(),
            "amount": round(amount, 2),
        }
        if days_old >= overdue_days:
            overdue_items.append(summary_item)
        else:
            remaining_items.append(summary_item)
            if amount >= amount_warn:
                large_recent_items.append(summary_item)

    overdue_items.sort(key=lambda x: (-x["days_old"], -x["amount"]))
    large_recent_items.sort(key=lambda x: (-x["amount"], -x["days_old"]))
    remaining_items.sort(key=lambda x: (-x["amount"], -x["days_old"]))
    top_items = (overdue_items + remaining_items)[:10]

    amount_wan_label = f"{amount_warn / 10000:g}"
    findings: list[dict[str, Any]] = []
    if overdue_items:
        sample = "；".join(_format_po_brief(x, include_days=True) for x in overdue_items[:3])
        findings.append(
            {
                "level": "red",
                "source": "erp_po",
                "category": FINDING_CATEGORY_LABELS["erp_po"],
                "title": f"采购单超期未确认 {len(overdue_items)} 张（已超 {overdue_days} 天）",
                "detail": (
                    f"现网待确认共 {active_count} 张（待采购员确认 {buyer_count} 张、"
                    f"待主管审核 {audit_count} 张，合计 ¥{total_amount:,.2f}）；超期最久：{sample}"
                ),
                "action_hint": "建议由采购主管督促核对价格与交期，尽快完成确认。",
            }
        )
    if large_recent_items:
        sample_large = "；".join(_format_po_brief(x, include_stage=True) for x in large_recent_items[:3])
        findings.append(
            {
                "level": "yellow",
                "source": "erp_po",
                "category": FINDING_CATEGORY_LABELS["erp_po"],
                "title": f"大额采购单待确认 {len(large_recent_items)} 张（单笔 ≥ ¥{amount_wan_label} 万）",
                "detail": sample_large,
                "action_hint": "请留意大额采购审批进度，避免影响交期。",
            }
        )
    elif not overdue_items and active_count > 0 and total_amount >= amount_warn:
        findings.append(
            {
                "level": "yellow",
                "source": "erp_po",
                "category": FINDING_CATEGORY_LABELS["erp_po"],
                "title": f"待确认采购合计 ¥{total_amount:,.2f}（均在正常流转期内）",
                "detail": f"共 {active_count} 张（待采购员确认 {buyer_count} 张、待主管审核 {audit_count} 张）",
                "action_hint": "常规跟进审批节奏即可。",
            }
        )

    return {
        "metrics": {
            "pending_total": active_count,
            "buyer_confirm_pending": buyer_count,
            "audit_confirm_pending": audit_count,
            "overdue_count": len(overdue_items),
            "large_recent_count": len(large_recent_items),
            "pending_amount": round(total_amount, 2),
            "excluded_legacy_count": excluded_legacy_count,
        },
        "overdue": overdue_items[:10],
        "top_pending": top_items,
        "findings": findings,
    }


def collect_qms_process(data: Mapping[str, Any], thresholds: Mapping[str, Any]) -> dict[str, Any]:
    _warn_threshold = _to_int(thresholds.get("process_unrepaired_warn", 3))
    rows = _extract_list(data, "rows", "items")
    by_line: Counter[str] = Counter()
    by_cat: Counter[str] = Counter()
    by_model: Counter[str] = Counter()
    defect_qty_total = 0

    for row in rows:
        line = str(row.get("班组") or row.get("line") or "未标注班组").strip()
        cat = str(row.get("失效类别") or row.get("category") or "未分类").strip()
        model = str(row.get("产品型号") or row.get("model") or "").strip()
        qty = _to_int(row.get("交检缺陷数") or row.get("defect_qty"))
        by_line[line] += 1
        by_cat[cat] += 1
        if model:
            by_model[model] += 1
        defect_qty_total += qty

    findings: list[dict[str, Any]] = []
    if len(rows) > 0:
        line_str = "、".join(f"{k}({v}条)" for k, v in by_line.most_common(4))
        cat_str = "、".join(f"{k}({v}条)" for k, v in by_cat.most_common(4))
        detail = f"集中班组：{line_str}；主要问题：{cat_str}"
        if by_model:
            model_str = "、".join(f"{k}({v}条)" for k, v in by_model.most_common(4))
            detail += f"；涉及型号：{model_str}"
        level = "yellow" if len(rows) >= _warn_threshold else "yellow"
        findings.append(
            {
                "level": level,
                "source": "qms_process",
                "category": FINDING_CATEGORY_LABELS["qms_process"],
                "title": f"产线不良待返修 {len(rows)} 条（涉及 {defect_qty_total} 件）",
                "detail": detail,
                "action_hint": "请对应工段长跟进返修并及时补录复检结果。",
            }
        )

    return {
        "metrics": {
            "unrepaired_count": len(rows),
            "defect_qty_total": defect_qty_total,
            "by_line": dict(by_line.most_common()),
            "by_category": dict(by_cat.most_common()),
            "by_model": dict(by_model.most_common()),
        },
        "findings": findings,
    }


def collect_qms_patrol(data: Mapping[str, Any], thresholds: Mapping[str, Any]) -> dict[str, Any]:
    patrol_days = max(1, _to_int(thresholds.get("patrol_lookback_days", 3)))
    expected_raw = thresholds.get("expected_patrol_departments") or []
    expected_depts = [str(d).strip() for d in expected_raw if str(d).strip()]
    if not expected_depts and isinstance(data.get("supported_departments"), list):
        expected_depts = [str(d).strip() for d in data["supported_departments"] if str(d).strip()]
    rows = _extract_list(data, "rows", "items")

    seen_depts: set[str] = set()
    ng_records: list[dict[str, Any]] = []
    empty_anomaly_tokens = {"", "/", "-", "无", "正常", "None", "none"}

    for row in rows:
        dept = str(row.get("department") or row.get("受检部门") or "").strip()
        if dept:
            seen_depts.add(dept)
        ng_count = _to_int(row.get("不合格项数") or row.get("ng_count"))
        anomaly_txt = str(row.get("anomaly") or "").strip()
        if anomaly_txt in empty_anomaly_tokens:
            anomaly_txt = ""
        note = str(row.get("备注") or row.get("note") or "").strip()
        has_note_ng = ("不合格" in note) or ("异常" in note) or ("NG" in note.upper())
        if anomaly_txt or ng_count > 0 or has_note_ng:
            ng_records.append(
                {
                    "patrol_no": str(row.get("patrol_no") or row.get("单号名") or ""),
                    "date": str(row.get("patrol_date") or row.get("巡检日期") or row.get("date") or ""),
                    "department": dept,
                    "ng_count": ng_count,
                    "note": anomaly_txt or note,
                }
            )

    missing_depts = [d for d in expected_depts if d not in seen_depts]
    findings: list[dict[str, Any]] = []
    if missing_depts:
        findings.append(
            {
                "level": "yellow",
                "source": "qms_patrol",
                "category": FINDING_CATEGORY_LABELS["qms_patrol"],
                "title": f"近 {patrol_days} 日有 {len(missing_depts)} 个工段未见现场巡检记录",
                "detail": f"未见记录：{'、'.join(missing_depts)}；已覆盖：{'、'.join(sorted(seen_depts)) or '无'}",
                "action_hint": "请确认该工段是否停线或调休，否则安排品管补齐现场巡检。",
            }
        )
    if ng_records:
        sample = "；".join(
            f"{r['patrol_no']}（{r['department']}：{r['note'] or '不合格 ' + str(r['ng_count']) + ' 项'}）"
            for r in ng_records[:3]
        )
        findings.append(
            {
                "level": "yellow",
                "source": "qms_patrol",
                "category": FINDING_CATEGORY_LABELS["qms_patrol"],
                "title": f"现场巡检发现异常 {len(ng_records)} 项",
                "detail": sample,
                "action_hint": "请现场主管核实整改闭环情况。",
            }
        )

    return {
        "metrics": {
            "patrol_lookback_days": patrol_days,
            "record_count": len(rows),
            "expected_dept_count": len(expected_depts),
            "covered_departments": sorted(seen_depts),
            "missing_departments": missing_depts,
            "ng_record_count": len(ng_records),
        },
        "ng_records": ng_records[:10],
        "findings": findings,
    }


def collect_qms_qa(data: Mapping[str, Any], *, ref_date: date | None = None) -> dict[str, Any]:
    rows = _extract_list(data, "rows", "items")
    unaudited: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    sampled_rows = 0

    for row in rows:
        inspect_date = _parse_ymd(row.get("检验日期") or row.get("inspect_date"))
        if ref_date is not None and inspect_date is not None and inspect_date > ref_date:
            continue
        sampled_rows += 1
        qa_no = str(row.get("检验编号") or row.get("qa_no") or "").strip()
        result = str(row.get("检验结果") or row.get("result") or "").strip()
        model = str(row.get("型号规格") or row.get("model_spec") or "").strip()
        inspector = str(row.get("检验员") or row.get("inspector") or "").strip()
        audited = _is_truthy(row.get("审核") if "审核" in row else row.get("audited"))
        if not audited:
            unaudited.append({"qa_no": qa_no, "model_spec": model, "result": result, "inspector": inspector})
        if result in {"不合格", "批退"} or ("批退" in result) or ("不合格" in result):
            rejected.append(
                {
                    "qa_no": qa_no,
                    "model_spec": model,
                    "result": result,
                    "inspector": inspector,
                    "reason": str(row.get("不合格原因") or row.get("defect_reason") or "").strip(),
                }
            )

    findings: list[dict[str, Any]] = []
    if rejected:
        sample = "、".join(
            f"{r['qa_no']}（{r['model_spec']}：{r['result']}）" if r["model_spec"] else f"{r['qa_no']}（{r['result']}）"
            for r in rejected[:4]
        )
        findings.append(
            {
                "level": "red",
                "source": "qms_qa",
                "category": FINDING_CATEGORY_LABELS["qms_qa"],
                "title": f"成品检验不合格/批退 {len(rejected)} 批",
                "detail": sample,
                "action_hint": "请品管主管复核批退原因，尽快拍板返工或特采处置。",
            }
        )
    if unaudited:
        ua_parts: list[str] = []
        for r in unaudited[:5]:
            meta = "，".join(x for x in (r["model_spec"], r["inspector"]) if x)
            ua_parts.append(f"{r['qa_no']}（{meta}）" if meta else r["qa_no"])
        sample = "、".join(ua_parts)
        findings.append(
            {
                "level": "yellow",
                "source": "qms_qa",
                "category": FINDING_CATEGORY_LABELS["qms_qa"],
                "title": f"成品检验单待审核 {len(unaudited)} 份",
                "detail": sample,
                "action_hint": "请品管审核人及时复核签批。",
            }
        )

    return {
        "metrics": {
            "sampled_rows": sampled_rows,
            "unaudited_count": len(unaudited),
            "rejected_count": len(rejected),
        },
        "unaudited": unaudited[:10],
        "rejected": rejected[:10],
        "findings": findings,
    }


def _format_iso_date(report_date_str: str) -> str:
    s = str(report_date_str or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


def _status_label(overall_status: str) -> str:
    return {
        "red": "需重点关注",
        "yellow": "有待跟进",
        "green": "今日正常",
    }.get(overall_status, "今日正常")


def _render_summary_txt(
    *,
    report_date: str,
    overall_status: str,
    findings: list[dict[str, Any]],
    sources: Mapping[str, Mapping[str, Any]],
    metrics: Mapping[str, Any],
) -> str:
    display_date = _format_iso_date(report_date)
    status_txt = _status_label(overall_status)
    reds = [f for f in findings if f["level"] == "red"]
    yellows = [f for f in findings if f["level"] == "yellow"]
    failed_names = [
        SOURCE_DISPLAY_NAMES.get(name, name)
        for name, st in sources.items()
        if not st.get("ok") and not st.get("skipped")
    ]

    po_pending = int(metrics.get("erp_po_pending", 0))
    po_overdue = int(metrics.get("erp_po_overdue", 0))
    po_amount_wan = float(metrics.get("erp_po_pending_amount", 0.0)) / 10000.0
    proc_cnt = int(metrics.get("qms_process_unrepaired", 0))
    proc_qty = int(metrics.get("qms_process_defect_qty", 0))
    qa_unaudited = int(metrics.get("qms_qa_unaudited", 0))
    qa_rejected = int(metrics.get("qms_qa_rejected", 0))
    patrol_days = int(metrics.get("qms_patrol_lookback_days", 3))
    patrol_covered = int(metrics.get("qms_patrol_covered_depts", 0))
    patrol_expected = int(metrics.get("qms_patrol_expected_depts", 0))

    lines = [
        f"罗孚每日经营与质量简报｜{display_date}｜{status_txt}",
        (
            f"概况：待确认采购 {po_pending} 张（合计 ¥{po_amount_wan:,.2f} 万，超期 {po_overdue} 张）"
            f"｜产线待返修 {proc_cnt} 条（{proc_qty} 件）"
            f"｜成品待审核 {qa_unaudited} 份（批退 {qa_rejected} 批）"
            f"｜近 {patrol_days} 日巡检覆盖 {patrol_covered}/{patrol_expected} 个工段"
        ),
    ]

    if not reds and not yellows and not failed_names:
        lines.append("今日各项经营与质量指标正常，暂无需要关注的异常。")
        return "\n".join(lines)

    if reds:
        lines.append(f"\n【需重点关注】（{len(reds)} 项）")
        for idx, item in enumerate(reds, start=1):
            cat = str(item.get("category") or FINDING_CATEGORY_LABELS.get(str(item.get("source") or ""), "其他"))
            lines.append(f"  {idx}. [{cat}] {item['title']} — {item['detail']}")
    if yellows:
        lines.append(f"\n【待跟进事项】（{len(yellows)} 项）")
        for idx, item in enumerate(yellows, start=1):
            cat = str(item.get("category") or FINDING_CATEGORY_LABELS.get(str(item.get("source") or ""), "其他"))
            lines.append(f"  {idx}. [{cat}] {item['title']} — {item['detail']}")
    if failed_names:
        lines.append(f"\n【数据提醒】{' / '.join(failed_names)}今日暂时未能连通，对应数据稍后补齐。")

    return "\n".join(lines)


def _render_html(payload: Mapping[str, Any]) -> str:
    display_date = html.escape(_format_iso_date(str(payload.get("report_date") or "")))
    overall = str(payload.get("overall_status") or "green")
    badge_color = {"red": "#d93025", "yellow": "#d97706", "green": "#15803d"}.get(overall, "#475569")
    badge_label = _status_label(overall)

    raw_details = payload.get("details")
    details: Mapping[str, Any] = raw_details if isinstance(raw_details, Mapping) else {}
    raw_po = details.get("erp_po")
    po_details: Mapping[str, Any] = raw_po if isinstance(raw_po, Mapping) else {}
    raw_proc = details.get("qms_process")
    proc_details: Mapping[str, Any] = raw_proc if isinstance(raw_proc, Mapping) else {}
    raw_patrol = details.get("qms_patrol")
    patrol_details: Mapping[str, Any] = raw_patrol if isinstance(raw_patrol, Mapping) else {}
    raw_po_m = po_details.get("metrics")
    po_m: Mapping[str, Any] = raw_po_m if isinstance(raw_po_m, Mapping) else {}
    raw_proc_m = proc_details.get("metrics")
    proc_m: Mapping[str, Any] = raw_proc_m if isinstance(raw_proc_m, Mapping) else {}
    raw_patrol_m = patrol_details.get("metrics")
    patrol_m: Mapping[str, Any] = raw_patrol_m if isinstance(raw_patrol_m, Mapping) else {}
    raw_thresholds = payload.get("thresholds")
    thresholds: Mapping[str, Any] = raw_thresholds if isinstance(raw_thresholds, Mapping) else {}

    po_pending = _to_int(payload.get("erp_po_pending", 0))
    po_overdue = _to_int(payload.get("erp_po_overdue", 0))
    po_amount_wan = _to_float(payload.get("erp_po_pending_amount", po_m.get("pending_amount", 0.0))) / 10000.0
    po_overdue_days = _to_int(thresholds.get("po_overdue_days", 5))
    proc_unrepaired = _to_int(payload.get("qms_process_unrepaired", 0))
    proc_qty = _to_int(proc_m.get("defect_qty_total", 0))
    proc_days = _to_int(thresholds.get("process_lookback_days", 14))
    qa_unaudited = _to_int(payload.get("qms_qa_unaudited", 0))
    qa_rejected = _to_int(payload.get("qms_qa_rejected", 0))
    patrol_days = _to_int(patrol_m.get("patrol_lookback_days", thresholds.get("patrol_lookback_days", 3)))
    patrol_covered_list = patrol_m.get("covered_departments")
    patrol_covered = len(patrol_covered_list) if isinstance(patrol_covered_list, list) else 0
    patrol_expected = _to_int(patrol_m.get("expected_dept_count", 0))
    patrol_records = _to_int(patrol_m.get("record_count", 0))
    patrol_ng = _to_int(patrol_m.get("ng_record_count", 0))

    kpi_cards = [
        ("待确认采购", f"{po_pending} 张", f"超期 {po_overdue} 张 · 合计 ¥{po_amount_wan:,.2f} 万"),
        ("产线待返修", f"{proc_unrepaired} 条", f"共 {proc_qty} 件 · 近 {proc_days} 天"),
        ("成品检验待审核", f"{qa_unaudited} 份", f"批退 {qa_rejected} 批"),
        (f"近 {patrol_days} 日现场巡检", f"{patrol_covered}/{patrol_expected} 工段", f"巡检 {patrol_records} 次 · 异常 {patrol_ng} 项"),
    ]
    kpi_html = "".join(
        f'<div class="kpi"><div class="kpi-label">{html.escape(str(lbl))}</div>'
        f'<div class="kpi-val">{html.escape(str(val))}</div>'
        f'<div class="kpi-sub">{html.escape(str(sub))}</div></div>'
        for lbl, val, sub in kpi_cards
    )

    findings = payload.get("findings") if isinstance(payload.get("findings"), list) else []
    if findings:
        items_html = []
        for f in findings:
            lvl = str(f.get("level") or "yellow")
            cls = "dot-urgent" if lvl == "red" else "dot-watch"
            cat = str(f.get("category") or FINDING_CATEGORY_LABELS.get(str(f.get("source") or ""), "其他"))
            items_html.append(
                f'<li class="finding"><span class="dot {cls}"></span>'
                f'<div class="finding-body">'
                f'<div class="finding-title"><span class="cat-tag">{html.escape(cat)}</span>{html.escape(str(f.get("title") or ""))}</div>'
                f'<div class="finding-detail">{html.escape(str(f.get("detail") or ""))}</div>'
                f'<div class="finding-hint">建议：{html.escape(str(f.get("action_hint") or ""))}</div>'
                f"</div></li>"
            )
        findings_section = f'<ul class="findings">{"".join(items_html)}</ul>'
    else:
        findings_section = '<div class="empty">今日各项经营与质量指标正常，暂无需要关注的异常。</div>'

    raw_top_pending = po_details.get("top_pending")
    top_pending = [x for x in raw_top_pending if isinstance(x, Mapping)][:8] if isinstance(raw_top_pending, list) else []
    po_table_section = ""
    if top_pending:
        rows_html = []
        for item in top_pending:
            days = _to_int(item.get("days_old", 0))
            if days >= po_overdue_days:
                age_cls = "age-urgent"
            elif days >= max(2, po_overdue_days - 2):
                age_cls = "age-watch"
            else:
                age_cls = "age-normal"
            rows_html.append(
                "<tr>"
                f"<td>{html.escape(str(item.get('company') or ''))}</td>"
                f"<td>{html.escape(str(item.get('po_no') or ''))}</td>"
                f"<td>{html.escape(str(item.get('po_date') or ''))}</td>"
                f"<td>{html.escape(str(item.get('stage_label') or ''))}</td>"
                f"<td>{html.escape(str(item.get('by_man') or ''))}</td>"
                f"<td>{html.escape(str(item.get('supplier') or ''))}</td>"
                f'<td class="num">¥{_to_float(item.get("amount", 0.0)):,.2f}</td>'
                f'<td class="num"><span class="age {age_cls}">{days} 天</span></td>'
                "</tr>"
            )
        po_table_section = (
            '<div class="card">'
            '<h2 style="font-size:15px;margin:0 0 8px;">重点待确认采购明细（前 8 笔）</h2>'
            '<div class="table-wrap"><table>'
            "<thead><tr>"
            "<th>公司 / 账套</th><th>采购单号</th><th>采购日期</th><th>状态</th>"
            '<th>采购员</th><th>供应商</th><th class="num">金额</th><th class="num">已挂天数</th>'
            "</tr></thead>"
            f'<tbody>{"".join(rows_html)}</tbody>'
            "</table></div></div>"
        )

    raw_sources = payload.get("sources")
    sources: Mapping[str, Any] = raw_sources if isinstance(raw_sources, Mapping) else {}
    failed_names = [
        SOURCE_DISPLAY_NAMES.get(str(name), str(name))
        for name, st in sources.items()
        if isinstance(st, Mapping) and not st.get("ok") and not st.get("skipped")
    ]
    alert_banner = ""
    if failed_names:
        joined = "、".join(failed_names)
        alert_banner = (
            f'<div class="alert-banner">部分系统今日暂时未能连通：{html.escape(joined)}，'
            "相关数据将在恢复后补齐。</div>"
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>罗孚每日经营与质量简报 · {display_date}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif; margin: 0; background: #f8fafc; color: #0f172a; }}
  .wrap {{ max-width: 980px; margin: 24px auto; padding: 0 16px 40px; }}
  .header {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 18px; }}
  h1 {{ font-size: 20px; margin: 0; }}
  .header-meta {{ display: flex; align-items: center; gap: 10px; }}
  .date-text {{ font-size: 13px; color: #475569; font-weight: 500; }}
  .badge {{ color: #fff; background: {badge_color}; padding: 6px 12px; border-radius: 999px; font-size: 13px; font-weight: 600; }}
  .alert-banner {{ background: #fff7ed; border: 1px solid #fed7aa; color: #9a3412; border-radius: 10px; padding: 10px 14px; font-size: 13px; margin-bottom: 16px; }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin-bottom: 18px; }}
  .kpi {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px; }}
  .kpi-label {{ font-size: 12px; color: #64748b; }}
  .kpi-val {{ font-size: 24px; font-weight: 700; margin: 4px 0; }}
  .kpi-sub {{ font-size: 12px; color: #475569; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; margin-bottom: 16px; }}
  .findings {{ list-style: none; padding: 0; margin: 0; }}
  .finding {{ display: flex; gap: 10px; padding: 10px 0; border-bottom: 1px solid #f1f5f9; }}
  .finding:last-child {{ border-bottom: none; }}
  .dot {{ width: 10px; height: 10px; border-radius: 50%; margin-top: 6px; flex-shrink: 0; }}
  .dot-urgent {{ background: #d93025; }}
  .dot-watch {{ background: #d97706; }}
  .cat-tag {{ display: inline-block; font-size: 11px; font-weight: 600; color: #334155; background: #f1f5f9; padding: 1px 6px; border-radius: 4px; margin-right: 6px; vertical-align: middle; }}
  .finding-title {{ font-weight: 600; font-size: 14px; }}
  .finding-detail {{ font-size: 13px; color: #334155; margin-top: 3px; }}
  .finding-hint {{ font-size: 12px; color: #64748b; margin-top: 3px; }}
  .empty {{ color: #15803d; font-size: 14px; padding: 8px 0; }}
  .table-wrap {{ overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 6px; }}
  th, td {{ text-align: left; padding: 8px; border-bottom: 1px solid #e2e8f0; white-space: nowrap; }}
  th {{ color: #475569; font-weight: 600; background: #f8fafc; }}
  .num {{ text-align: right; }}
  .age {{ display: inline-block; padding: 1px 7px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
  .age-urgent {{ background: #fee2e2; color: #b91c1c; }}
  .age-watch {{ background: #fef3c7; color: #b45309; }}
  .age-normal {{ background: #f1f5f9; color: #475569; }}
  footer {{ font-size: 12px; color: #64748b; margin-top: 12px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <h1>罗孚每日经营与质量简报</h1>
    <div class="header-meta">
      <span class="date-text">{display_date}</span>
      <span class="badge">{html.escape(badge_label)}</span>
    </div>
  </div>
  {alert_banner}
  <div class="kpis">{kpi_html}</div>
  <div class="card">
    <h2 style="font-size:15px;margin:0 0 8px;">重点关注与待跟进事项</h2>
    {findings_section}
  </div>
  {po_table_section}
  <footer>
    数据口径：覆盖新罗孚、杭咖、麦序现网账套及质量系统当前记录，已自动过滤已停用历史账套。
  </footer>
</div>
</body>
</html>
"""


def _read_signing_key(signing_env: str, env_file: Path | None) -> str:
    direct = os.environ.get(signing_env, "").strip()
    if direct:
        return direct
    loaded = load_pilot_env(env_file, default={})
    if loaded:
        return str(loaded.get(signing_env) or "").strip()
    return ""


def run_shadow_briefing(
    *,
    output_root: Path,
    report_date: str | None = None,
    report_variant: str | None = None,
    config_path: Path | None = None,
    gateway_url: str | None = None,
    cap_token: str | None = None,
    permissions_file: Path | None = None,
    env_file: Path | None = None,
    principal: str | None = None,
    fixture_json: Path | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    cfg = load_config(config_path)
    tz_name = str(cfg.get("timezone") or DEFAULT_TZ)
    tz = ZoneInfo(tz_name)
    cur_dt = now_dt.astimezone(tz) if now_dt is not None else datetime.now(tz)
    ref_date = _parse_report_date(report_date or os.environ.get("REPORT_DATE"), tz_name)
    r_date_str = ref_date.strftime("%Y%m%d")
    variant = str(
        report_variant
        if report_variant is not None
        else (os.environ.get("REPORT_VARIANT") or cfg.get("report_variant") or DEFAULT_REPORT_VARIANT)
    ).strip()

    dir_name = f"{r_date_str}-{variant}" if variant else r_date_str
    report_dir = output_root / dir_name
    thresholds: dict[str, Any] = dict(cfg["thresholds"])
    shadow_ignored_send = str(os.environ.get("SEND_DAILY_REPORT") or "").strip() == "1"

    fixture_data: dict[str, Any] | None = None
    if fixture_json is not None:
        loaded = json.loads(fixture_json.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"fixture JSON must be an object: {fixture_json}")
        fixture_data = loaded

    resolved_gateway_url = str(gateway_url or os.environ.get("PULSAR_TOOL_GATEWAY_URL") or cfg.get("gateway_url") or "")
    resolved_token = str(cap_token or os.environ.get("PULSAR_CAP_TOKEN") or "").strip()
    if fixture_data is None and not resolved_token:
        signing_env = str(cfg.get("signing_key_env") or "PULSAR_GATEWAY_SIGNING_KEY")
        signing_key = _read_signing_key(signing_env, env_file)
        perms_path = permissions_file or (REPO_ROOT / str(cfg.get("permissions_file") or "config/permissions.json"))
        chosen_principal = str(principal or cfg.get("caller_identity") or "admin_primary")
        if signing_key:
            resolved_token = mint_readonly_cap_token(
                perms_path,
                signing_key,
                principal=chosen_principal,
                ttl_sec=_to_int(cfg.get("token_ttl_sec", 300)) or 300,
            )

    def _fetch(source_key: str, tool_name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        if fixture_data is not None:
            if source_key not in fixture_data:
                raise KeyError(f"missing {source_key!r} in fixture")
            item = fixture_data[source_key]
            if not isinstance(item, dict):
                raise ValueError(f"fixture[{source_key!r}] must be an object")
            if item.get("ok") is False:
                raise RuntimeError(str(item.get("error") or "fixture marked source failed"))
            return item
        if not resolved_token:
            raise RuntimeError("missing cap token (set PULSAR_CAP_TOKEN or PULSAR_GATEWAY_SIGNING_KEY)")
        return call_gateway_mcp(resolved_gateway_url, resolved_token, tool_name, args)

    sources: dict[str, dict[str, Any]] = {}
    findings: list[dict[str, Any]] = []
    details: dict[str, Any] = {}

    # 1. ERP pending POs
    try:
        raw_po = _fetch(
            "erp_po",
            "mcp__erp__erp_po_confirm_list",
            {"stage": "all", "until": ref_date.isoformat()},
        )
        po_res = collect_erp_po(raw_po, ref_date, thresholds)
        po_summary = f"待确认 {po_res['metrics']['pending_total']} 张"
        if ref_date < cur_dt.date():
            po_summary += "（status 为实时态，按 stock_date ≤ 当日筛）"
        sources["erp_po"] = {"ok": True, "summary": po_summary}
        findings.extend(po_res["findings"])
        details["erp_po"] = po_res
    except Exception as exc:
        sources["erp_po"] = {"ok": False, "error": str(exc)[:240]}

    # 2. QMS unrepaired process failures
    try:
        proc_days = max(1, _to_int(thresholds.get("process_lookback_days", 14)))
        raw_proc = _fetch(
            "qms_process",
            "mcp__qms__qms_process_lookup",
            {
                "unrepaired_only": True,
                "date_from": (ref_date - timedelta(days=proc_days)).isoformat(),
                "date_to": ref_date.isoformat(),
                "limit": 50,
            },
        )
        proc_res = collect_qms_process(raw_proc, thresholds)
        sources["qms_process"] = {"ok": True, "summary": f"未修理 {proc_res['metrics']['unrepaired_count']} 条"}
        findings.extend(proc_res["findings"])
        details["qms_process"] = proc_res
    except Exception as exc:
        sources["qms_process"] = {"ok": False, "error": str(exc)[:240]}

    # 3. QMS patrol coverage & NG records
    try:
        patrol_days = max(1, _to_int(thresholds.get("patrol_lookback_days", 3)))
        raw_patrol = _fetch(
            "qms_patrol",
            "mcp__qms__qms_patrol_lookup",
            {
                "date_from": (ref_date - timedelta(days=patrol_days)).isoformat(),
                "date_to": ref_date.isoformat(),
                "limit": 100,
            },
        )
        patrol_res = collect_qms_patrol(raw_patrol, thresholds)
        sources["qms_patrol"] = {"ok": True, "summary": f"巡检 {patrol_res['metrics']['record_count']} 条"}
        findings.extend(patrol_res["findings"])
        details["qms_patrol"] = patrol_res
    except Exception as exc:
        sources["qms_patrol"] = {"ok": False, "error": str(exc)[:240]}

    # 4. QMS QA drafts & rejections
    try:
        qa_limit = max(1, min(20, _to_int(thresholds.get("qa_limit", 20))))
        raw_qa = _fetch("qms_qa", "mcp__qms__qms_qa_lookup", {"limit": qa_limit})
        qa_res = collect_qms_qa(raw_qa, ref_date=ref_date)
        sources["qms_qa"] = {"ok": True, "summary": f"抽样 {qa_res['metrics']['sampled_rows']} 批"}
        findings.extend(qa_res["findings"])
        details["qms_qa"] = qa_res
    except Exception as exc:
        sources["qms_qa"] = {"ok": False, "error": str(exc)[:240]}

    # Sort findings: red first, then yellow
    level_rank = defaultdict(lambda: 9, {"red": 0, "yellow": 1})
    findings.sort(key=lambda item: (level_rank[str(item.get("level") or "")], str(item.get("source") or "")))

    red_count = sum(1 for f in findings if f["level"] == "red")
    yellow_count = sum(1 for f in findings if f["level"] == "yellow")
    overall_status = "red" if red_count > 0 else ("yellow" if yellow_count > 0 else "green")

    po_m = details.get("erp_po", {}).get("metrics", {})
    proc_m = details.get("qms_process", {}).get("metrics", {})
    patrol_m = details.get("qms_patrol", {}).get("metrics", {})
    qa_m = details.get("qms_qa", {}).get("metrics", {})

    summary_payload: dict[str, Any] = {
        # Flat scalar KPIs picked up directly by workflows.aide.ops.daily_report
        "mode": "fixture_shadow" if fixture_data is not None else "live_shadow",
        "shadow_only": True,
        "shadow_ignored_send": shadow_ignored_send,
        "report_date": r_date_str,
        "overall_status": overall_status,
        "red_count": red_count,
        "yellow_count": yellow_count,
        "erp_po_pending": int(po_m.get("pending_total", 0)),
        "erp_po_overdue": int(po_m.get("overdue_count", 0)),
        "erp_po_pending_amount": round(float(po_m.get("pending_amount", 0.0)), 2),
        "qms_process_unrepaired": int(proc_m.get("unrepaired_count", 0)),
        "qms_patrol_missing_depts": len(patrol_m.get("missing_departments", [])),
        "qms_qa_unaudited": int(qa_m.get("unaudited_count", 0)),
        "qms_qa_rejected": int(qa_m.get("rejected_count", 0)),
        # Detailed structured sections for internal audit & tuning
        "generated_at": cur_dt.isoformat(),
        "findings": findings,
        "sources": sources,
        "thresholds": thresholds,
        "details": details,
    }

    txt_metrics = {
        "erp_po_pending": summary_payload["erp_po_pending"],
        "erp_po_overdue": summary_payload["erp_po_overdue"],
        "erp_po_pending_amount": summary_payload["erp_po_pending_amount"],
        "qms_process_unrepaired": summary_payload["qms_process_unrepaired"],
        "qms_process_defect_qty": int(proc_m.get("defect_qty_total", 0)),
        "qms_qa_unaudited": summary_payload["qms_qa_unaudited"],
        "qms_qa_rejected": summary_payload["qms_qa_rejected"],
        "qms_patrol_lookback_days": int(patrol_m.get("patrol_lookback_days", thresholds.get("patrol_lookback_days", 3))),
        "qms_patrol_covered_depts": len(patrol_m.get("covered_departments", [])),
        "qms_patrol_expected_depts": int(patrol_m.get("expected_dept_count", 0)),
    }
    summary_txt = _render_summary_txt(
        report_date=r_date_str,
        overall_status=overall_status,
        findings=findings,
        sources=sources,
        metrics=txt_metrics,
    )
    html_text = _render_html(summary_payload)

    _atomic_write_json(report_dir / "summary.json", summary_payload)
    _atomic_write_text(report_dir / "summary.txt", summary_txt + "\n")
    _atomic_write_text(report_dir / "briefing.html", html_text)
    _append_jsonl(
        output_root / "shadow-history.jsonl",
        {
            "generated_at": cur_dt.isoformat(),
            "report_date": r_date_str,
            "mode": summary_payload["mode"],
            "overall_status": overall_status,
            "red_count": red_count,
            "yellow_count": yellow_count,
            "erp_po_pending": summary_payload["erp_po_pending"],
            "erp_po_overdue": summary_payload["erp_po_overdue"],
            "erp_po_pending_amount": summary_payload["erp_po_pending_amount"],
            "qms_process_unrepaired": summary_payload["qms_process_unrepaired"],
            "qms_patrol_missing_depts": summary_payload["qms_patrol_missing_depts"],
            "qms_qa_unaudited": summary_payload["qms_qa_unaudited"],
            "qms_qa_rejected": summary_payload["qms_qa_rejected"],
            "source_ok": {k: bool(v.get("ok")) for k, v in sources.items() if not v.get("skipped")},
        },
    )
    return summary_payload


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="NuVo shadow executive anomaly & pending-decision briefing")
    ap.add_argument("--config", default=None, help="Path to ops-briefing JSON config")
    ap.add_argument("--output-root", default=None, help="Output root directory (env OUTPUT_ROOT)")
    ap.add_argument("--report-date", default=None, help="YYYYMMDD or YYYY-MM-DD (env REPORT_DATE)")
    ap.add_argument("--report-variant", default=None, help="Subdir suffix (env REPORT_VARIANT)")
    ap.add_argument("--gateway-url", default=None, help="ToolGateway base URL (default: http://127.0.0.1:8891)")
    ap.add_argument("--cap-token", default=None, help="Pre-minted read-only PULSAR_CAP_TOKEN")
    ap.add_argument("--permissions-file", default=None, help="Path to config/permissions.json for read-only token mint")
    ap.add_argument("--env-file", default=None, help="Optional JSON env file (e.g. pilot-env.json) supplying signing key")
    ap.add_argument("--principal", default=None, help="Override caller_identity from config when minting read-only token")
    ap.add_argument("--dates", default=None, help="Comma-separated YYYYMMDD dates to run in batch")
    ap.add_argument("--backfill-days", type=int, default=0, help="Run N consecutive days ending on --report-date (or today)")
    ap.add_argument("--fixture-json", default=None, help="Offline fixture JSON for local shadow dry-runs")
    args = ap.parse_args(argv)

    out_root_raw = args.output_root or os.environ.get("OUTPUT_ROOT")
    if not out_root_raw:
        ap.error("--output-root or OUTPUT_ROOT env var is required")

    cfg_path = Path(args.config) if args.config else (DEFAULT_CONFIG_PATH if DEFAULT_CONFIG_PATH.is_file() else None)
    cfg = load_config(cfg_path)
    tz_name = str(cfg.get("timezone") or DEFAULT_TZ)

    target_dates: list[str | None]
    if args.dates:
        target_dates = [d.strip() for d in str(args.dates).split(",") if d.strip()]
    elif args.backfill_days and int(args.backfill_days) > 0:
        end_date = _parse_report_date(args.report_date or os.environ.get("REPORT_DATE"), tz_name)
        n = max(1, min(31, int(args.backfill_days)))
        target_dates = [(end_date - timedelta(days=offset)).strftime("%Y%m%d") for offset in range(n - 1, -1, -1)]
    else:
        target_dates = [args.report_date]

    summaries: list[dict[str, Any]] = []
    for d in target_dates:
        result = run_shadow_briefing(
            output_root=Path(out_root_raw),
            report_date=d,
            report_variant=args.report_variant,
            config_path=cfg_path,
            gateway_url=args.gateway_url,
            cap_token=args.cap_token,
            permissions_file=Path(args.permissions_file) if args.permissions_file else None,
            env_file=Path(args.env_file) if args.env_file else None,
            principal=args.principal,
            fixture_json=Path(args.fixture_json) if args.fixture_json else None,
        )
        summaries.append(
            {
                "report_date": result["report_date"],
                "overall_status": result["overall_status"],
                "red_count": result["red_count"],
                "yellow_count": result["yellow_count"],
                "erp_po_pending": result["erp_po_pending"],
                "erp_po_overdue": result["erp_po_overdue"],
                "erp_po_pending_amount": result["erp_po_pending_amount"],
                "qms_process_unrepaired": result["qms_process_unrepaired"],
                "qms_patrol_missing_depts": result["qms_patrol_missing_depts"],
                "qms_qa_unaudited": result["qms_qa_unaudited"],
                "qms_qa_rejected": result["qms_qa_rejected"],
            }
        )

    if len(summaries) == 1:
        print(json.dumps({"ok": True, **summaries[0]}, ensure_ascii=False))
    else:
        print(json.dumps({"ok": True, "days": len(summaries), "summaries": summaries}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
