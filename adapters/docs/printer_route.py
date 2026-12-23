#!/usr/bin/env python3
r"""Pure, zero-dependency Cloud Printer routing & clear-receipt resolver.

Resolves a target Windows printer from routing config in strict priority order:
  1. Explicit `requested_printer` (exact Windows name OR case-insensitive match against `label` / `aliases`;
     unlisted printers are rejected fail-closed unless `allow_unlisted=true`, and UNC `\` paths are always refused)
  2. `by_contact_id` (exact channel-prefixed match)
  3. `by_role` (first matching role in `roles`)
  4. `fallback_printer`
  5. `system_default`

CLI usage:
  - `--resolve [--config path/to/printer-routing.json]`:
      read JSON from stdin -> resolve printer (and optionally enrich `raw_receipt`) -> print JSON to stdout.
  - `--format-receipt`:
      read `{"raw_receipt": {...}, "route_info": {...}}` from stdin -> print enriched receipt JSON to stdout.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable
from pathlib import Path, PureWindowsPath
from typing import Any

ROUTE_SOURCE_LABELS: dict[str, str] = {
    "explicit": "用户显式指定打印机",
    "explicit_alias": "用户指定别名/名称匹配",
    "contact_default": "个人默认绑定打印机",
    "role_default": "部门/角色默认打印机",
    "config_fallback": "全局兜底默认打印机",
    "system_default": "Windows 系统默认打印机",
    "unresolved": "未解析到可用打印机",
}


def load_routing_config(path: str | Path) -> dict[str, Any]:
    file_path = Path(path)
    data = json.loads(file_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Printer routing config must be a JSON object: {file_path}")
    return data


def _printer_meta(printers_map: dict[str, Any], printer_name: str) -> dict[str, Any]:
    if not printer_name:
        return {"label": "", "location": "", "department": "", "aliases": [], "allowed_contact_ids": None}
    raw = printers_map.get(printer_name)
    if not isinstance(raw, dict):
        low = printer_name.lower()
        for k, v in printers_map.items():
            if str(k).lower() == low and isinstance(v, dict):
                raw = v
                break
    if not isinstance(raw, dict):
        return {"label": "", "location": "", "department": "", "aliases": [], "allowed_contact_ids": None}
    aliases_raw = raw.get("aliases")
    aliases = [str(a).strip() for a in aliases_raw if str(a).strip()] if isinstance(aliases_raw, list) else []
    allowed_contact_ids: list[str] | None
    if "allowed_contact_ids" not in raw or raw.get("allowed_contact_ids") is None:
        allowed_contact_ids = None
    elif isinstance(raw.get("allowed_contact_ids"), list):
        allowed_contact_ids = [str(x).strip() for x in raw["allowed_contact_ids"] if str(x).strip()]
    else:
        allowed_contact_ids = []
    return {
        "label": str(raw.get("label") or "").strip(),
        "location": str(raw.get("location") or "").strip(),
        "department": str(raw.get("department") or "").strip(),
        "aliases": aliases,
        "allowed_contact_ids": allowed_contact_ids,
    }


def _is_registered_printer(printers_map: dict[str, Any], printer_name: str) -> bool:
    if not printer_name:
        return False
    if printer_name in printers_map:
        return True
    low = printer_name.casefold()
    return any(str(k).casefold() == low for k in printers_map)


def _contact_id_allowed(allowed_contact_ids: list[str] | None, contact_id: str) -> bool:
    """Return True if caller contact_id exactly matches the printer's optional whitelist (preserving channel prefix)."""
    if allowed_contact_ids is None:
        return True
    cid = str(contact_id or "").strip()
    if not cid:
        return False
    return any(str(raw_entry or "").strip() == cid for raw_entry in allowed_contact_ids)


def _allowed_alternative_printers(
    printers_map: dict[str, Any],
    contact_id: str,
    exclude_printer: str,
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    excl_low = exclude_printer.casefold()
    for win_name in printers_map:
        name_str = str(win_name).strip()
        if not name_str or name_str.casefold() == excl_low:
            continue
        meta = _printer_meta(printers_map, name_str)
        if _contact_id_allowed(meta["allowed_contact_ids"], contact_id):
            out.append(
                {
                    "printer": name_str,
                    "label": meta["label"],
                    "location": meta["location"],
                }
            )
    return out


def _validate_printer_name(name: str) -> None:
    if (
        len(name) > 128
        or name.startswith("-")
        or "\\" in name
        or any(ord(ch) < 32 or ord(ch) == 127 or ch in {"'", '"', "`", "$", ";", "|", "&", "\r", "\n"} for ch in name)
    ):
        raise ValueError(f"Invalid printer name: {name!r}")


def _match_requested_printer(
    printers_map: dict[str, Any],
    requested: str,
    *,
    allow_unlisted: bool = False,
) -> tuple[str, str, str]:
    """Match explicit requested_printer against exact name, case-insensitive name, label, or aliases."""
    req = requested.strip()
    if req in printers_map:
        return req, "explicit", f"requested:{req}"

    req_low = req.casefold()
    # Case-insensitive exact Windows printer name
    for win_name in printers_map:
        if str(win_name).casefold() == req_low:
            return str(win_name), "explicit", f"requested:{win_name}"

    # Case-insensitive match against label or aliases
    for win_name, meta in printers_map.items():
        if not isinstance(meta, dict):
            continue
        label = str(meta.get("label") or "").strip()
        if label and label.casefold() == req_low:
            return str(win_name), "explicit_alias", f"label:{req}->{win_name}"
        aliases = meta.get("aliases")
        if isinstance(aliases, list):
            for alias in aliases:
                alias_str = str(alias or "").strip()
                if alias_str and alias_str.casefold() == req_low:
                    return str(win_name), "explicit_alias", f"alias:{req}->{win_name}"

    # Unlisted explicit Windows printer name: UNC/backslash paths are always forbidden
    if "\\" in req:
        raise ValueError(f"Invalid printer name (UNC/backslash paths are forbidden): {req!r}")
    _validate_printer_name(req)
    if not allow_unlisted:
        return "", "unlisted", f"unlisted:{req}"
    return req, "explicit", f"requested:{req}"


def _match_contact_id(by_contact_id: dict[str, Any], contact_id: str) -> tuple[str, str]:
    """Exact channel-prefixed match against by_contact_id (no prefix stripping)."""
    cid = contact_id.strip()
    if not cid or not by_contact_id:
        return "", ""
    if cid in by_contact_id and str(by_contact_id[cid] or "").strip():
        return str(by_contact_id[cid]).strip(), cid
    return "", ""


def _match_role(by_role: dict[str, Any], roles: Iterable[str]) -> tuple[str, str]:
    if not by_role:
        return "", ""
    lowered_map: dict[str, tuple[str, str]] = {}
    for k, v in by_role.items():
        k_str = str(k or "").strip()
        v_str = str(v or "").strip()
        if k_str and v_str:
            lowered_map[k_str.casefold()] = (k_str, v_str)

    for raw_role in roles:
        role = str(raw_role or "").strip()
        if not role:
            continue
        if role in by_role and str(by_role[role] or "").strip():
            return str(by_role[role]).strip(), role
        hit = lowered_map.get(role.casefold())
        if hit is not None:
            return hit[1], hit[0]
    return "", ""


def _build_receipt_notice(
    *,
    printer: str,
    label: str,
    location: str,
    is_available: bool | None,
) -> str:
    if not printer:
        return "未解析到可用打印机，请指定目标打印机名称或配置默认路由。"

    if label and location:
        base = f"已路由至：【{label}】（{location}，系统名：{printer}）"
    elif label:
        base = f"已路由至：【{label}】（系统名：{printer}）"
    elif location:
        base = f"已路由至：【{printer}】（{location}）"
    else:
        base = f"已路由至：【{printer}】（未登记中文别名/位置）"

    if is_available is False:
        base += " [警告：当前主机未检测到该打印机]"
    return base


def resolve_printer(
    config: dict[str, Any] | None,
    *,
    requested_printer: str = "",
    contact_id: str = "",
    roles: Iterable[str] = (),
    system_default: str = "",
    available_printers: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Resolve target Windows printer and physical metadata with clear receipt notice."""
    cfg = config if isinstance(config, dict) else {}
    raw_printers = cfg.get("printers")
    printers_map: dict[str, Any] = raw_printers if isinstance(raw_printers, dict) else {}
    raw_by_contact = cfg.get("by_contact_id")
    by_contact_id: dict[str, Any] = raw_by_contact if isinstance(raw_by_contact, dict) else {}
    raw_by_role = cfg.get("by_role")
    by_role: dict[str, Any] = raw_by_role if isinstance(raw_by_role, dict) else {}
    fallback_printer = str(cfg.get("fallback_printer") or "").strip()
    allow_unlisted = cfg.get("allow_unlisted") is True

    printer = ""
    route_source = "unresolved"
    matched_rule = ""

    req_clean = str(requested_printer or "").strip()
    sys_clean = str(system_default or "").strip()
    role_list = list(roles) if roles is not None else []

    if req_clean:
        printer, route_source, matched_rule = _match_requested_printer(
            printers_map,
            req_clean,
            allow_unlisted=allow_unlisted,
        )
        if route_source == "unlisted":
            alt_printers = _allowed_alternative_printers(printers_map, str(contact_id or ""), "")
            return {
                "ok": False,
                "error": "PRINTER_NOT_REGISTERED",
                "access_denied": False,
                "printer": "",
                "label": "",
                "location": "",
                "department": "",
                "route_source": "unresolved",
                "matched_rule": matched_rule,
                "is_available": False,
                "allowed_printers": alt_printers,
                "receipt_notice": (
                    f"拒绝路由：打印机【{req_clean}】未在路由配置中登记（默认 fail-closed）。"
                    "请改选已登记打印机或在配置中显式设置 allow_unlisted=true。"
                ),
            }
    else:
        cid_printer, cid_key = _match_contact_id(by_contact_id, str(contact_id or ""))
        if cid_printer:
            printer = cid_printer
            route_source = "contact_default"
            matched_rule = f"by_contact_id:{cid_key}"
        else:
            role_printer, role_key = _match_role(by_role, role_list)
            if role_printer:
                printer = role_printer
                route_source = "role_default"
                matched_rule = f"by_role:{role_key}"
            elif fallback_printer:
                printer = fallback_printer
                route_source = "config_fallback"
                matched_rule = "fallback_printer"
            elif sys_clean:
                printer = sys_clean
                route_source = "system_default"
                matched_rule = "system_default"

    if printer:
        if "\\" in printer and not _is_registered_printer(printers_map, printer):
            return {
                "ok": False,
                "error": "INVALID_PRINTER_NAME",
                "access_denied": False,
                "printer": "",
                "label": "",
                "location": "",
                "department": "",
                "route_source": "unresolved",
                "matched_rule": matched_rule,
                "is_available": False,
                "receipt_notice": f"拒绝路由：打印机名称包含非法反斜杠/UNC 路径：{printer!r}。",
            }
        if not allow_unlisted and not _is_registered_printer(printers_map, printer):
            alt_printers = _allowed_alternative_printers(printers_map, str(contact_id or ""), "")
            return {
                "ok": False,
                "error": "PRINTER_NOT_REGISTERED",
                "access_denied": False,
                "printer": "",
                "label": "",
                "location": "",
                "department": "",
                "route_source": "unresolved",
                "matched_rule": matched_rule,
                "is_available": False,
                "allowed_printers": alt_printers,
                "receipt_notice": (
                    f"拒绝路由：目标打印机【{printer}】未在路由配置中登记（默认 fail-closed）。"
                ),
            }

    meta = _printer_meta(printers_map, printer)

    is_available: bool | None = None
    if available_printers is not None:
        avail_lower = {str(p or "").strip().casefold() for p in available_printers if str(p or "").strip()}
        is_available = bool(printer) and (printer.casefold() in avail_lower)

    if not printer or route_source == "unresolved":
        return {
            "ok": False,
            "error": "PRINTER_UNRESOLVED",
            "access_denied": False,
            "printer": "",
            "label": "",
            "location": "",
            "department": "",
            "route_source": "unresolved",
            "matched_rule": matched_rule,
            "is_available": False if is_available is not None else None,
            "receipt_notice": _build_receipt_notice(
                printer="",
                label="",
                location="",
                is_available=is_available,
            ),
        }

    if printer and not _contact_id_allowed(meta["allowed_contact_ids"], str(contact_id or "")):
        alt_printers = _allowed_alternative_printers(printers_map, str(contact_id or ""), printer)
        display_name = meta["label"] or printer
        notice = (
            f"打印被拒绝：【{display_name}】（系统名：{printer}）已设置人员白名单，"
            "当前用户无权使用该打印机。请改选其他可用打印机或直接交付 PDF 电子版。"
        )
        return {
            "ok": False,
            "error": "PRINTER_ACCESS_DENIED",
            "access_denied": True,
            "printer": printer,
            "label": meta["label"],
            "location": meta["location"],
            "department": meta["department"],
            "route_source": route_source,
            "matched_rule": matched_rule,
            "is_available": is_available,
            "allowed_printers": alt_printers,
            "receipt_notice": notice,
        }

    receipt_notice = _build_receipt_notice(
        printer=printer,
        label=meta["label"],
        location=meta["location"],
        is_available=is_available,
    )

    return {
        "ok": True,
        "access_denied": False,
        "printer": printer,
        "label": meta["label"],
        "location": meta["location"],
        "department": meta["department"],
        "route_source": route_source,
        "matched_rule": matched_rule,
        "is_available": is_available,
        "receipt_notice": receipt_notice,
    }


def format_print_receipt(
    raw_receipt: dict[str, Any],
    route_info: dict[str, Any],
) -> dict[str, Any]:
    """Enrich a print_job.ps1 receipt with physical printer metadata and prominent human_summary."""
    base = dict(raw_receipt) if isinstance(raw_receipt, dict) else {}
    info = route_info if isinstance(route_info, dict) else {}

    resolved_printer = str(info.get("printer") or base.get("printer") or "").strip()
    printer_label = str(info.get("label") or "").strip()
    printer_location = str(info.get("location") or "").strip()
    printer_department = str(info.get("department") or "").strip()
    route_source = str(info.get("route_source") or "").strip()
    matched_rule = str(info.get("matched_rule") or "").strip()
    is_available = info.get("is_available")
    receipt_notice = str(info.get("receipt_notice") or "").strip()

    if printer_label and printer_location:
        printer_desc = f"【{printer_label}】（{printer_location}，系统名：{resolved_printer}）"
    elif printer_label:
        printer_desc = f"【{printer_label}】（系统名：{resolved_printer}）"
    elif resolved_printer:
        printer_desc = f"【{resolved_printer}】"
    else:
        printer_desc = "【未知打印机】"

    source_cn = ROUTE_SOURCE_LABELS.get(route_source, route_source or "未知来源")
    ok_flag = base.get("ok")
    is_failed = ok_flag is not True

    details_parts: list[str] = []
    file_name = str(base.get("file") or base.get("filename") or base.get("document") or "").strip()
    if file_name:
        basename = PureWindowsPath(file_name).name if "\\" in file_name else Path(file_name).name
        details_parts.append(f"文件：{basename}")
    copies = base.get("copies")
    if copies is not None and str(copies).strip() != "":
        details_parts.append(f"份数：{copies}")
    job_id = base.get("job_id")
    if job_id is not None and str(job_id).strip() != "":
        details_parts.append(f"任务号：{job_id}")
    detail_suffix = f"（{'，'.join(details_parts)}）" if details_parts else ""

    if is_failed:
        err_msg = str(base.get("error") or base.get("message") or "未知错误").strip()
        human_summary = (
            f"打印失败 → 目标打印机：{printer_desc}，路由来源：{source_cn}{detail_suffix}；原因：{err_msg}"
        )
    else:
        human_summary = (
            f"已发送至物理打印机：{printer_desc}，路由来源：{source_cn}{detail_suffix}"
        )
        if is_available is False:
            human_summary += " [警告：路由预检未在主机检测到该打印机]"

    enriched = dict(base)
    enriched.update(
        {
            "resolved_printer": resolved_printer,
            "printer_label": printer_label,
            "printer_location": printer_location,
            "printer_department": printer_department,
            "route_source": route_source,
            "matched_rule": matched_rule,
            "is_available": is_available,
            "receipt_notice": receipt_notice,
            "human_summary": human_summary,
        }
    )
    return enriched


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    args = list(sys.argv[1:] if argv is None else argv)

    config_cli_path = ""
    if "--config" in args:
        idx = args.index("--config")
        if idx + 1 >= len(args):
            print(json.dumps({"ok": False, "error": "--config requires a file path"}, ensure_ascii=False))
            return 2
        config_cli_path = args[idx + 1]

    if "--format-receipt" in args:
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            if not isinstance(payload, dict):
                raise ValueError("Input must be a JSON object")
            res = format_print_receipt(
                payload.get("raw_receipt") or {},
                payload.get("route_info") or {},
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1

    if "--resolve" in args or not args or (config_cli_path and "--format-receipt" not in args):
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            if not isinstance(payload, dict):
                raise ValueError("Input must be a JSON object")

            config = payload.get("config")
            if config is None:
                cfg_path = (
                    config_cli_path
                    or str(payload.get("config_path") or "").strip()
                    or str(os.environ.get("PULSAR_PRINTER_ROUTING_CONFIG") or "").strip()
                    or str(os.environ.get("NUVO_PRINTER_ROUTING_CONFIG") or "").strip()
                )
                if not cfg_path:
                    raise ValueError(
                        "Printer routing config path is required (--config, config_path, "
                        "PULSAR_PRINTER_ROUTING_CONFIG, or NUVO_PRINTER_ROUTING_CONFIG)."
                    )
                config = load_routing_config(cfg_path)

            roles_raw = payload.get("roles")
            roles = roles_raw if isinstance(roles_raw, list) else ()
            avail_raw = payload.get("available_printers")
            avail = avail_raw if isinstance(avail_raw, list) else None

            route_info = resolve_printer(
                config,
                requested_printer=str(payload.get("requested_printer") or ""),
                contact_id=str(payload.get("contact_id") or ""),
                roles=roles,
                system_default=str(payload.get("system_default") or ""),
                available_printers=avail,
            )

            out: dict[str, Any] = {"ok": bool(route_info.get("ok", False)), **route_info}
            if out["ok"] and isinstance(payload.get("raw_receipt"), dict):
                out["receipt"] = format_print_receipt(payload["raw_receipt"], route_info)
            print(json.dumps(out, ensure_ascii=False))
            return 0 if out["ok"] else 1
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1

    print(
        json.dumps(
            {"ok": False, "error": "Unsupported arguments; use --resolve [--config PATH] or --format-receipt"},
            ensure_ascii=False,
        )
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
