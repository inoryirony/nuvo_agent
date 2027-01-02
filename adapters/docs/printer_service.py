#!/usr/bin/env python3
"""8891 exec adapter for Windows PDF printing (`printers`, `print_file`, `print_status`).

Ports the legacy `printer_tool.ts` extension into a stateless Pulsar `kind: "exec"`
adapter with zero third-party runtime dependencies:
  - Reuses sibling `adapters.docs.printer_route` for department/contact/role routing,
    whitelist ACLs (fail-closed), and clear Chinese receipts.
  - Invokes `print_job.ps1` (prefer `DWS_PRINT_SCRIPT`, default
    `<repo>/services/printing/print_job.ps1`) with `shell=False` and passes
    `DWS_PRINT_SUMATRA_EXE` through untouched.
  - Enforces strict path containment (rejects `..`, NUL, symlinks/reparse points,
    and anything outside configured allowed roots).
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._export_deliver import build_safe_subprocess_env, parse_caller_identity  # noqa: E402
from adapters._tool_compat import (  # noqa: E402
    is_owner_caller,
    is_reparse_or_symlink,
    validate_lane_dir,
)
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402
from adapters.docs import printer_route  # noqa: E402

_PS_ALLOWED_ENV_KEYS = (
    "HOME",
    "DWS_PRINT_SUMATRA_EXE",
    "DWS_PRINT_SCRIPT",
    "PULSAR_PRINTER_ROUTING_CONFIG",
    "NUVO_PRINTER_ROUTING_CONFIG",
    "NUVO_PRINTER_ROUTE_CONFIG",
)

SERVICE_NAME = "printer"
LOCK_NAME = "print"
TOOL_PRINTERS = "printers"
TOOL_PRINT_FILE = "print_file"
TOOL_PRINT_STATUS = "print_status"

DEFAULT_PRINT_SCRIPT = Path(_REPO_ROOT) / "services" / "printing" / "print_job.ps1"
DEFAULT_ROUTE_CONFIG = r"D:\work\erp-pilot\printer-routing.json"

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:[\\/]")
_PT_PER_MM = 72.0 / 25.4
_A4_PORTRAIT_W_PT = 210.0 * _PT_PER_MM
_A4_PORTRAIT_H_PT = 297.0 * _PT_PER_MM
_HALF_A4_MARGIN_MM = 6.0
_HALF_A4_MAX_W_MM = 210.0 - 2.0 * _HALF_A4_MARGIN_MM
_HALF_A4_MAX_H_MM = 148.5 - 2.0 * _HALF_A4_MARGIN_MM
PsRunner = Callable[[list[str], dict[str, str], float], tuple[int, str, str]]


def _is_half_a4_landscape_mm(w_mm: float, h_mm: float) -> bool:
    return 185.0 <= w_mm <= 230.0 and 115.0 <= h_mm <= 158.0 and w_mm > h_mm


def _is_full_a4_landscape_mm(w_mm: float, h_mm: float) -> bool:
    return 250.0 <= w_mm <= 320.0 and 175.0 <= h_mm <= 235.0 and w_mm > h_mm


def _rewrite_print_settings_for_a4_portrait(print_settings: str | None) -> str:
    tokens = [tok.strip() for tok in (print_settings or "").split(",") if tok.strip()]
    kept = [tok for tok in tokens if tok.casefold() not in {"landscape", "fit", "shrink"}]
    lower_kept = {tok.casefold() for tok in kept}
    if "portrait" not in lower_kept:
        kept.append("portrait")
    if "noscale" not in lower_kept:
        kept.append("noscale")
    return ",".join(kept)


def _rewrite_print_settings_for_half_a4(print_settings: str | None) -> str:
    return _rewrite_print_settings_for_a4_portrait(print_settings)


def _maybe_normalize_half_a4_pdf(
    pdf_path: Path,
    print_settings: str | None,
) -> tuple[Path, str | None, dict[str, Any] | None, tempfile.TemporaryDirectory[str] | None]:
    tokens = {tok.strip().casefold() for tok in (print_settings or "").split(",") if tok.strip()}
    allow_half_a4 = "landscape" not in tokens
    allow_full_landscape = "portrait" not in tokens
    if not allow_half_a4 and not allow_full_landscape:
        return pdf_path, print_settings, None, None
    try:
        pymupdf = importlib.import_module("pymupdf")
    except Exception:
        return pdf_path, print_settings, None, None

    tmpdir: tempfile.TemporaryDirectory[str] | None = None
    try:
        with pymupdf.open(str(pdf_path)) as src_doc:
            page_count = len(src_doc)
            if page_count <= 0:
                return pdf_path, print_settings, None, None
            half_pages: list[int] = []
            full_land_pages: list[int] = []
            first_half_mm: list[float] | None = None
            first_full_mm: list[float] | None = None
            page_sizes_mm: list[tuple[float, float]] = []
            for idx in range(page_count):
                rect = src_doc[idx].rect
                w_mm = float(rect.width) / _PT_PER_MM
                h_mm = float(rect.height) / _PT_PER_MM
                page_sizes_mm.append((w_mm, h_mm))
                if allow_half_a4 and _is_half_a4_landscape_mm(w_mm, h_mm):
                    half_pages.append(idx)
                    if first_half_mm is None:
                        first_half_mm = [round(w_mm, 1), round(h_mm, 1)]
                elif allow_full_landscape and _is_full_a4_landscape_mm(w_mm, h_mm):
                    full_land_pages.append(idx)
                    if first_full_mm is None:
                        first_full_mm = [round(w_mm, 1), round(h_mm, 1)]
            if not half_pages and not full_land_pages:
                return pdf_path, print_settings, None, None

            # Flatten PDF annotations (e.g. e-invoice SWStamp tax seal) in memory
            # because show_pdf_page drops unbaked Stamp annotations and widgets.
            src_doc.bake(annots=True, widgets=True)

            half_set = set(half_pages)
            full_land_set = set(full_land_pages)
            is_full_rotate = bool(full_land_pages)
            suffix = "_A4横向转竖排.pdf" if is_full_rotate else "_A4上半页.pdf"
            tmpdir = tempfile.TemporaryDirectory(prefix="nuvo_print_norm_")
            out_path = Path(tmpdir.name) / f"{pdf_path.stem}{suffix}"
            with pymupdf.open() as dst_doc:
                for idx in range(page_count):
                    w_mm, h_mm = page_sizes_mm[idx]
                    if idx in half_set:
                        dst_page = dst_doc.new_page(
                            width=_A4_PORTRAIT_W_PT,
                            height=_A4_PORTRAIT_H_PT,
                        )
                        scale = min(1.0, _HALF_A4_MAX_W_MM / w_mm, _HALF_A4_MAX_H_MM / h_mm)
                        draw_w_mm = w_mm * scale
                        draw_h_mm = h_mm * scale
                        x0_pt = ((210.0 - draw_w_mm) / 2.0) * _PT_PER_MM
                        y0_pt = _HALF_A4_MARGIN_MM * _PT_PER_MM
                        x1_pt = x0_pt + draw_w_mm * _PT_PER_MM
                        y1_pt = y0_pt + draw_h_mm * _PT_PER_MM
                        target_rect = pymupdf.Rect(x0_pt, y0_pt, x1_pt, y1_pt)
                        dst_page.show_pdf_page(target_rect, src_doc, idx, keep_proportion=True)
                    elif idx in full_land_set:
                        # Rotate 90 deg clockwise (-90 in PyMuPDF) so Windows IPP drivers
                        # print full A4 landscape sheets at 1:1 scale on A4 portrait trays.
                        dst_page = dst_doc.new_page(
                            width=_A4_PORTRAIT_W_PT,
                            height=_A4_PORTRAIT_H_PT,
                        )
                        dst_page.show_pdf_page(
                            dst_page.rect,
                            src_doc,
                            idx,
                            keep_proportion=True,
                            rotate=-90,
                        )
                    else:
                        orig_rect = src_doc[idx].rect
                        dst_page = dst_doc.new_page(
                            width=float(orig_rect.width),
                            height=float(orig_rect.height),
                        )
                        dst_page.show_pdf_page(dst_page.rect, src_doc, idx, keep_proportion=True)
                dst_doc.save(str(out_path))

        rewritten = _rewrite_print_settings_for_a4_portrait(print_settings)
        if is_full_rotate:
            meta: dict[str, Any] = {
                "layout_normalized": "a4_landscape_rotated_to_a4_portrait",
                "original_size_mm": first_full_mm,
                "normalized_pages": [idx + 1 for idx in sorted(half_set | full_land_set)],
            }
        else:
            meta = {
                "layout_normalized": "half_a4_top_of_a4_portrait",
                "original_size_mm": first_half_mm,
                "normalized_pages": [idx + 1 for idx in half_pages],
            }
        return out_path, rewritten, meta, tmpdir
    except Exception:
        if tmpdir is not None:
            try:
                tmpdir.cleanup()
            except OSError:
                pass
        return pdf_path, print_settings, None, None


def _powershell_bin() -> str:
    if os.name == "nt":
        sys_root = os.environ.get("SYSTEMROOT") or r"C:\Windows"
        cand = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if cand.exists():
            return str(cand)
        return "powershell.exe"
    return shutil.which("pwsh") or shutil.which("powershell.exe") or "powershell.exe"


def _script_path() -> Path:
    explicit = (os.environ.get("DWS_PRINT_SCRIPT") or "").strip()
    return Path(explicit) if explicit else DEFAULT_PRINT_SCRIPT


def _route_config_info() -> tuple[Path, bool]:
    """Return `(config_path, explicitly_configured)` preferring Pulsar env vars."""
    for env_key in (
        "PULSAR_PRINTER_ROUTING_CONFIG",
        "NUVO_PRINTER_ROUTING_CONFIG",
        "NUVO_PRINTER_ROUTE_CONFIG",
    ):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return Path(val), True
    return Path(DEFAULT_ROUTE_CONFIG), False


def _split_dir_list(raw: str) -> list[str]:
    if not raw.strip():
        return []
    out: list[str] = []
    for chunk in raw.split(";"):
        piece = chunk.strip()
        if not piece:
            continue
        if os.name != "nt" and ":" in piece and not _DRIVE_PREFIX_RE.match(piece):
            out.extend(sub.strip() for sub in piece.split(":") if sub.strip())
        else:
            out.append(piece)
    return out


def _allowed_roots(caller: dict[str, Any]) -> list[Path]:
    owner = is_owner_caller(caller)
    raw_roots: list[str] = []
    lane_path, lane_err = validate_lane_dir(caller.get("lane_dir"))
    if lane_err:
        return []

    if owner:
        raw_roots.extend(_split_dir_list(os.environ.get("DWS_PRINT_ALLOWED_DIRS") or ""))

        erp_dir = (os.environ.get("DWS_ERP_EXPORT_DIR") or "").strip()
        if erp_dir:
            raw_roots.append(erp_dir)
            erp_path = Path(erp_dir).resolve(strict=False)
            if erp_path.name.lower() == "exports":
                raw_roots.append(str(erp_path.parent / "artifacts"))

        inbox_dir = str(caller.get("inbox_dir") or "").strip()
        if inbox_dir:
            raw_roots.append(inbox_dir)

        artifacts_dir = (os.environ.get("DWS_ARTIFACTS_DIR") or "").strip()
        if artifacts_dir:
            raw_roots.append(artifacts_dir)

    if lane_path is not None:
        for sub_name in ("artifacts", "inbox", "exports", "tmp"):
            sub = lane_path / sub_name
            if not is_reparse_or_symlink(sub):
                raw_roots.append(str(sub))

    if not owner and lane_path is None:
        return []

    resolved_roots: list[Path] = []
    seen: set[str] = set()
    for entry in raw_roots:
        try:
            real = Path(entry).expanduser().resolve(strict=True)
        except OSError:
            continue
        if not real.is_dir():
            continue
        key = str(real).casefold() if os.name == "nt" else str(real)
        if key not in seen:
            seen.add(key)
            resolved_roots.append(real)
    return resolved_roots


def _check_allowed_path(
    raw_path: str,
    caller: dict[str, Any],
) -> tuple[bool, Path | None, list[str], str, str]:
    """Validate `raw_path` stays strictly inside allowed print roots without traversal or symlinks.

    Returns `(ok, resolved_path, root_strings, error_code, detail)`.
    """
    roots = _allowed_roots(caller)
    root_strs = [str(r) for r in roots]
    if not raw_path or not raw_path.strip():
        return False, None, root_strs, "path_not_allowed", "path is required"
    if "\x00" in raw_path:
        return False, None, root_strs, "path_not_allowed", "path contains NUL byte"

    segments = re.split(r"[\\/]+", raw_path.strip())
    if ".." in segments:
        return False, None, root_strs, "path_not_allowed", "path traversal ('..') is forbidden"

    candidate = Path(raw_path.strip())
    if not candidate.is_absolute():
        return False, None, root_strs, "path_not_allowed", "absolute path is required"

    if is_reparse_or_symlink(candidate):
        return (
            False,
            None,
            root_strs,
            "path_not_allowed",
            "symlinks and reparse points are not allowed for printing",
        )

    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        return False, None, root_strs, "path_resolve_failed", str(exc)

    if not resolved.is_file():
        return False, None, root_strs, "path_not_allowed", "target path is not a regular file"

    # Walk upward from raw path inspecting every existing segment until matching `root`.
    # Never ignore ValueError: any symlink/reparse point strictly below (or aliasing) `root` is rejected.
    raw_abs = Path(os.path.abspath(raw_path.strip()))
    for root in roots:
        if not resolved.is_relative_to(root):
            continue
        cur = raw_abs
        matched_root = False
        while True:
            if is_reparse_or_symlink(cur):
                return (
                    False,
                    resolved,
                    root_strs,
                    "path_not_allowed",
                    f"symlink or reparse component rejected: {cur}",
                )
            try:
                cur_resolved = cur.resolve(strict=True)
            except OSError as exc:
                return (
                    False,
                    resolved,
                    root_strs,
                    "path_not_allowed",
                    f"failed to validate path component {cur}: {exc}",
                )
            if cur_resolved == root:
                matched_root = True
                break
            if not cur_resolved.is_relative_to(root):
                return (
                    False,
                    resolved,
                    root_strs,
                    "path_not_allowed",
                    f"path ancestor escapes allowed root: {cur}",
                )
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        if matched_root:
            return True, resolved, root_strs, "", ""
        return (
            False,
            resolved,
            root_strs,
            "path_not_allowed",
            "unable to verify path ancestry within allowed root without symlink traversal",
        )

    return False, resolved, root_strs, "path_not_allowed", "file is outside allowed print roots"


def _extract_contact_id(caller: dict[str, Any]) -> str:
    effective = dict(caller)
    if not effective.get("contact_id"):
        for alt in ("sender_id", "user_id"):
            if effective.get(alt):
                effective["contact_id"] = effective[alt]
                break
    try:
        channel, bare_uid = parse_caller_identity(effective)
    except ValueError as exc:
        raise AdapterError("CHANNEL_MISMATCH", str(exc)) from exc
    if not bare_uid:
        return ""
    return f"{channel}:{bare_uid}"


def _extract_roles(caller: dict[str, Any]) -> tuple[str, ...]:
    raw_roles = caller.get("roles")
    if isinstance(raw_roles, (list, tuple)):
        return tuple(str(r).strip() for r in raw_roles if str(r).strip())
    if isinstance(raw_roles, str) and raw_roles.strip():
        return tuple(r.strip() for r in raw_roles.split(",") if r.strip())
    return ()


def _default_ps_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "env": env,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout_s,
        "shell": False,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(cmd, **kwargs)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _run_ps(
    action: str,
    ps_args: list[str],
    *,
    timeout_s: float = 90.0,
    ps_runner: PsRunner | None = None,
) -> dict[str, Any]:
    script = _script_path()
    if not script.is_file():
        return {
            "ok": False,
            "error": "script_missing",
            "DWS_PRINT_SCRIPT": str(script) if str(script) else "(unset)",
        }

    cmd = [
        _powershell_bin(),
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "-Action",
        action,
        *ps_args,
    ]
    env = build_safe_subprocess_env(_PS_ALLOWED_ENV_KEYS)

    runner = ps_runner or _default_ps_runner
    try:
        rc, stdout_raw, stderr_raw = runner(cmd, env, timeout_s)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": "timeout",
            "action": action,
            "timeout_s": timeout_s,
        }
    except OSError as exc:
        return {
            "ok": False,
            "error": "no_output",
            "ps_exit_code": None,
            "ps_signal": None,
            "spawn_error": str(exc),
            "stderr": "",
        }

    stdout = (stdout_raw or "").strip()
    stderr = (stderr_raw or "").strip()
    if not stdout:
        return {
            "ok": False,
            "error": "no_output",
            "ps_exit_code": rc,
            "ps_signal": None,
            "spawn_error": None,
            "stderr": stderr,
        }

    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    last_line = lines[-1] if lines else stdout
    try:
        parsed = json.loads(last_line)
        if not isinstance(parsed, dict):
            raise ValueError("JSON output is not an object")
    except (json.JSONDecodeError, ValueError) as exc:
        return {
            "ok": False,
            "error": "bad_json",
            "parse_error": str(exc),
            "ps_exit_code": rc,
            "stdout": stdout,
            "stderr": stderr,
        }

    if rc != 0:
        parsed["ps_exit_code"] = rc
    if stderr:
        parsed["ps_stderr"] = stderr
    return parsed


def _parse_optional_int(value: Any, *, field_name: str, minimum: int = 1, maximum: int | None = None) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise AdapterError("INVALID_REQUEST", f"{field_name} 必须是整数：{value!r}")
    if value < minimum or (maximum is not None and value > maximum):
        hi = f"..{maximum}" if maximum is not None else "+"
        raise AdapterError("INVALID_REQUEST", f"{field_name} 超出允许范围（{minimum}{hi}）：{value}")
    return value


_NON_OWNER_REDACTED_KEYS = frozenset(
    {"sumatra_exe", "hkcu_connections", "DWS_PRINT_SCRIPT", "command", "searched"}
)


def _sanitize_host_paths(payload: dict[str, Any], caller: dict[str, Any]) -> dict[str, Any]:
    """Strip host-local binary/registry/script paths for non-owner callers."""
    if is_owner_caller(caller):
        return payload
    cleaned: dict[str, Any] = {}
    for k, v in payload.items():
        if k in _NON_OWNER_REDACTED_KEYS:
            continue
        if k == "printers" and isinstance(v, list):
            cleaned[k] = [
                {ik: iv for ik, iv in item.items() if ik not in _NON_OWNER_REDACTED_KEYS}
                if isinstance(item, dict)
                else item
                for item in v
            ]
        else:
            cleaned[k] = v
    return cleaned


def handle_printers(
    _args: dict[str, Any],
    caller: dict[str, Any],
    *,
    ps_runner: PsRunner | None = None,
) -> dict[str, Any]:
    res = _run_ps("list", [], timeout_s=90.0, ps_runner=ps_runner)
    return _sanitize_host_paths(res, caller)


def _validate_safe_arg(raw_value: Any, *, field_name: str) -> str:
    """Reject control characters (incl. NUL) and leading '-' option injection."""
    if raw_value is None:
        return ""
    raw_str = str(raw_value)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_str):
        raise AdapterError("INVALID_REQUEST", f"{field_name} 包含非法控制字符：{raw_str!r}")
    cleaned = raw_str.strip()
    if cleaned.startswith("-"):
        raise AdapterError("INVALID_REQUEST", f"{field_name} 不允许以 '-' 开头：{cleaned!r}")
    return cleaned


def _check_routing_acl(
    caller: dict[str, Any],
    *,
    requested_printer: str,
    action: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Enforce fail-closed printer routing config & ACL for print and status actions."""
    route_cfg_path, route_cfg_explicit = _route_config_info()
    if not route_cfg_path.is_file() and not route_cfg_explicit:
        if os.environ.get("NUVO_PRINTER_ROUTING_DISABLE") == "1":
            return None, None, None
        return (
            None,
            None,
            {
                "ok": False,
                "action": action,
                "error": "ROUTING_CONFIG_MISSING",
                "detail": (
                    f"默认打印机路由配置缺失（已 fail-closed 拒绝）：{route_cfg_path}。"
                    "仅在明确无需路由 ACL 时设置 NUVO_PRINTER_ROUTING_DISABLE=1。"
                ),
            },
        )

    contact_id = _extract_contact_id(caller)
    roles = _extract_roles(caller)
    try:
        route_cfg = printer_route.load_routing_config(route_cfg_path)
        pre_route = printer_route.resolve_printer(
            route_cfg,
            requested_printer=requested_printer,
            contact_id=contact_id,
            roles=roles,
        )
    except Exception as exc:
        return (
            None,
            None,
            {
                "ok": False,
                "action": action,
                "error": "PRINTER_ROUTE_CHECK_FAILED",
                "detail": f"Printer routing/ACL check failed; refusing to bypass printer whitelist: {exc}",
            },
        )
    if not pre_route.get("ok"):
        denied = dict(pre_route)
        denied["ok"] = False
        denied["action"] = action
        return route_cfg, pre_route, denied
    return route_cfg, pre_route, None


def handle_print_file(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    ps_runner: PsRunner | None = None,
) -> dict[str, Any]:
    raw_path = str(args.get("path") or "")
    ok, resolved, roots, err_code, detail = _check_allowed_path(raw_path, caller)
    if not ok or resolved is None:
        return {
            "ok": False,
            "action": "print",
            "error": err_code,
            "path": raw_path,
            "resolved": str(resolved) if resolved is not None else None,
            "detail": detail,
            "allowed_roots": roots,
        }

    explicit_printer = _validate_safe_arg(args.get("printer"), field_name="printer")
    copies = _parse_optional_int(args.get("copies"), field_name="copies", minimum=1, maximum=99)
    wait_seconds = _parse_optional_int(args.get("wait_seconds"), field_name="wait_seconds", minimum=1, maximum=60)
    print_settings = _validate_safe_arg(args.get("print_settings"), field_name="print_settings")
    allow_offline = args.get("allow_offline") is True

    route_cfg, pre_route, route_err = _check_routing_acl(
        caller,
        requested_printer=explicit_printer,
        action="print",
    )
    if route_err is not None:
        return _sanitize_host_paths(route_err, caller)

    contact_id = _extract_contact_id(caller)
    roles = _extract_roles(caller)
    target_printer = (
        str(pre_route["printer"])
        if (pre_route and pre_route.get("ok") and pre_route.get("printer"))
        else explicit_printer
    )

    effective_path, effective_settings, norm_meta, norm_tmpdir = _maybe_normalize_half_a4_pdf(
        resolved, print_settings
    )
    ps_args = ["-Path", str(effective_path)]
    if target_printer:
        ps_args.extend(["-Printer", target_printer])
    if copies is not None:
        ps_args.extend(["-Copies", str(copies)])
    if effective_settings:
        ps_args.extend(["-PrintSettings", effective_settings])
    if wait_seconds is not None:
        ps_args.extend(["-WaitSeconds", str(wait_seconds)])
    if allow_offline:
        ps_args.append("-AllowOffline")

    try:
        receipt = _run_ps("print", ps_args, timeout_s=120.0, ps_runner=ps_runner)
    finally:
        if norm_tmpdir is not None:
            try:
                norm_tmpdir.cleanup()
            except OSError:
                pass

    route_warnings: list[str] = []
    printer_mismatch = False
    if route_cfg is not None:
        if pre_route and pre_route.get("ok") and pre_route.get("printer"):
            active_route = pre_route
        else:
            post_target = str(receipt.get("printer") or "").strip()
            try:
                post_route = printer_route.resolve_printer(
                    route_cfg,
                    requested_printer=post_target,
                    contact_id=contact_id,
                    roles=roles,
                )
            except Exception as exc:
                route_warnings.append(f"post_route 校验异常：{exc}")
                post_route = pre_route
            if post_route and not post_route.get("ok"):
                route_warnings.append(
                    f"post_route 校验未通过：{post_route.get('error') or 'unknown'}"
                )
            active_route = post_route if (post_route and post_route.get("ok")) else pre_route

        if active_route and active_route.get("ok"):
            expected_p = str(active_route.get("printer") or "").strip()
            actual_p = str(receipt.get("printer") or "").strip()
            if expected_p and actual_p and actual_p.casefold() != expected_p.casefold():
                printer_mismatch = True
                route_warnings.append(
                    f"回执打印机（{actual_p}）与目标路由打印机（{expected_p}）不一致"
                )
            formatted = printer_route.format_print_receipt(receipt, active_route)
            if route_warnings:
                formatted["route_warning"] = "；".join(route_warnings)
            if printer_mismatch:
                formatted["printer_mismatch"] = True
            if norm_meta is not None:
                formatted.update(norm_meta)
            return _sanitize_host_paths(formatted, caller)
    elif pre_route and pre_route.get("ok"):
        formatted = printer_route.format_print_receipt(receipt, pre_route)
        if norm_meta is not None:
            formatted.update(norm_meta)
        return _sanitize_host_paths(formatted, caller)

    if route_warnings:
        receipt["route_warning"] = "；".join(route_warnings)
    if norm_meta is not None:
        receipt.update(norm_meta)
    return _sanitize_host_paths(receipt, caller)


def handle_print_status(
    args: dict[str, Any],
    caller: dict[str, Any],
    *,
    ps_runner: PsRunner | None = None,
) -> dict[str, Any]:
    job_id = _parse_optional_int(args.get("job_id"), field_name="job_id", minimum=1)
    explicit_printer = _validate_safe_arg(args.get("printer"), field_name="printer")

    _route_cfg, pre_route, route_err = _check_routing_acl(
        caller,
        requested_printer=explicit_printer,
        action="status",
    )
    if route_err is not None:
        return _sanitize_host_paths(route_err, caller)

    target_printer = (
        str(pre_route["printer"])
        if (pre_route and pre_route.get("ok") and pre_route.get("printer"))
        else explicit_printer
    )
    ps_args: list[str] = []
    if job_id is not None:
        ps_args.extend(["-JobId", str(job_id)])
    if target_printer:
        ps_args.extend(["-Printer", target_printer])
    return _sanitize_host_paths(_run_ps("status", ps_args, timeout_s=60.0, ps_runner=ps_runner), caller)


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_PRINTERS,
                "action": TOOL_PRINTERS,
                "lock": LOCK_NAME,
                "description": (
                    "列出本机可用的 Windows 打印机（含原始 WMI 状态、端口、驱动、默认机、"
                    "队列深度、SumatraPDF 路径及 HKCU 共享连接），原样返回 JSON。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {},
                },
            },
            {
                "name": TOOL_PRINT_FILE,
                "action": TOOL_PRINT_FILE,
                "lock": LOCK_NAME,
                "description": (
                    "把已经排版好的 .pdf 文件通过 SumatraPDF 提交到指定或按部门/人员自动路由的"
                    " Windows 打印机，并原样返回 JSON 回执及中文路由摘要。只接受 .pdf。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["path"],
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "已排版好的 .pdf 绝对路径（须在允许目录内）。",
                        },
                        "printer": {
                            "type": "string",
                            "description": "打印机完整名称或别名；不传则按人员/部门自动路由。",
                        },
                        "copies": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 99,
                            "description": "份数，默认 1（1–99）。",
                        },
                        "print_settings": {
                            "type": "string",
                            "description": "可选 SumatraPDF -print-settings（如 'fit'、'noscale'、'duplex'、'monochrome'、'landscape'、'1-3'）。",
                        },
                        "wait_seconds": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 60,
                            "description": "等待队列回执的秒数，默认 15，最大 60。",
                        },
                        "allow_offline": {
                            "type": "boolean",
                            "description": "打印机离线标记时仍强制提交（默认 false）。",
                        },
                    },
                },
            },
            {
                "name": TOOL_PRINT_STATUS,
                "action": TOOL_PRINT_STATUS,
                "lock": LOCK_NAME,
                "description": "复查打印队列或单任务状态，原样返回 JSON。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "job_id": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "print_file 返回的任务号。",
                        },
                        "printer": {
                            "type": "string",
                            "description": "打印机名；不传用默认。",
                        },
                    },
                },
            },
        ]
    }


_HANDLERS = {
    TOOL_PRINTERS: handle_printers,
    TOOL_PRINT_FILE: handle_print_file,
    TOOL_PRINT_STATUS: handle_print_status,
}


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    tool = str(req.get("tool") or req.get("action") or "").strip()
    prefix = f"mcp__{SERVICE_NAME}__"
    if tool.startswith(prefix):
        tool = tool[len(prefix) :]
    handler = _HANDLERS.get(tool)
    if handler is None:
        raise AdapterError("UNKNOWN_TOOL", f"未知工具：{tool!r}")
    args = req.get("arguments")
    if args is None:
        args = req.get("args") or {}
    if not isinstance(args, dict):
        raise AdapterError("INVALID_REQUEST", "arguments 必须为 JSON 对象。")
    caller = req.get("caller") or {}
    if not isinstance(caller, dict):
        raise AdapterError("INVALID_REQUEST", "caller 必须为 JSON 对象。")
    return handler(args, caller)


def main() -> int:
    return run_exec_cli(describe_tools, handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
