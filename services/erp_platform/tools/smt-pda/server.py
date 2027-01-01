"""Thin, stateless H5 PDA barcode server for Nuvo SMT warehouse.

Strict architecture boundary:
  - ZERO background polling threads, ZERO second scheduler/lock control plane.
  - Handles ONLY synchronous (<300ms) barcode scan UI requests.
  - Delegates all ERP reads/writes to `integration.sksoft.smt_ops.SmtErpOps`.
  - Delegates barcode learning / 4 exception ledgers / offline tx idempotency to `integration.smt_store.SmtStore`.
  - Defaults to safe DRY-RUN mode; live ERP writes require explicit `--commit --session-file ...`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

_REPO_ROOT = str(Path(__file__).resolve().parents[4])
_ERP_PLATFORM_ROOT = str(Path(__file__).resolve().parents[2])
# Append rather than insert(0) so `services/erp_platform/workflows` never shadows Pulsar's `workflows`.
if _REPO_ROOT not in sys.path:
    sys.path.append(_REPO_ROOT)
if _ERP_PLATFORM_ROOT not in sys.path:
    sys.path.append(_ERP_PLATFORM_ROOT)
from integration.sksoft.smt_ops import SmtErpOps, SmtOpsError  # noqa: E402
from integration.smt_store import EXCEPTION_TYPES, SmtStore  # noqa: E402

from adapters import _dingtalk  # noqa: E402
from adapters._pilot_env import load_pilot_env  # noqa: E402

STATIC_DIR = os.path.dirname(os.path.abspath(__file__))


_DI_EXPLICIT_RE = re.compile(
    r"^(?:\((?:1P|30P|31P|P)\)|(?:P/N|PN|MPN|PART(?:\s*NO\.?)?|ITEM|1P|30P|31P|P)\s*[:=#])\s*([A-Za-z0-9][A-Za-z0-9._/\-+#]{3,})$",
    re.IGNORECASE,
)
_DI_COMPACT_MULTI_RE = re.compile(
    r"^(?:1P|30P|31P)([A-Za-z0-9][A-Za-z0-9._/\-+#]{3,})$",
    re.IGNORECASE,
)
# Single-letter 'P' Data Identifier (TDK/Murata/Nichicon 1D reels) stays uppercase-only
# to avoid stripping normal English words like 'Power'/'Plate'.
_DI_COMPACT_P_RE = re.compile(r"^P([A-Z0-9][A-Za-z0-9._/\-+#]{4,})$")


def _safe_load_result_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {"ok": False, "code": "corrupt_idempotent_cache", "error": "幂等缓存记录已损坏，请核实单据状态"}
    return parsed if isinstance(parsed, dict) else {"ok": False, "code": "corrupt_idempotent_cache", "error": "幂等缓存记录格式异常，请核实单据状态"}


def _replay_or_corrupt(raw: Any) -> dict[str, Any]:
    cached = _safe_load_result_json(raw)
    if cached.get("code") == "corrupt_idempotent_cache":
        return cached
    return {"ok": True, "idempotent_replay": True, "result": cached}


def _dedupe_tokens(tokens: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        v = (tok or "").strip()
        if not v:
            continue
        key = v.upper()
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def _strip_di_fallbacks(tokens: list[str], *, allow_single_p: bool = True) -> list[str]:
    """Derive single-pass ANSI MH10.8.2/EIAJ/JEDEC DI-stripped fallback candidates
    (excluding anything already present in `tokens`). Never called recursively."""
    primary_seen = {(t or "").strip().upper() for t in tokens if (t or "").strip()}
    out: list[str] = []
    seen = set(primary_seen)

    def _add(val: str) -> None:
        v = (val or "").strip()
        if not v:
            return
        key = v.upper()
        if key not in seen:
            seen.add(key)
            out.append(v)

    for tok in tokens:
        t = (tok or "").strip()
        if not t:
            continue
        m = _DI_EXPLICIT_RE.match(t)
        if m:
            _add(m.group(1))
            continue
        m = _DI_COMPACT_MULTI_RE.match(t)
        if m:
            _add(m.group(1))
            continue
        if allow_single_p:
            m = _DI_COMPACT_P_RE.match(t)
            if m:
                _add(m.group(1))
    return out


def _matches_word_boundary(cand: str, hit: dict[str, Any]) -> bool:
    """Require word-boundary match for DI-stripped fuzzy ERP hits so e.g. stripped
    'MBT2222A' cannot silently match 'ON MMBT2222A' while 'MMZ2012R150AT000' matches
    'TDK MMZ2012R150AT000'."""
    if hit.get("match_source") in ("erp_item_no", "erp_bar_code", "erp_supplier_part", "item_no"):
        return True
    pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(cand)}(?![A-Za-z0-9])", re.IGNORECASE)
    for field in ("item_spec", "xhgg", "item_no", "bar_code"):
        val = str(hit.get(field) or "")
        if val and pat.search(val):
            return True
    return False


def parse_barcode_tokens(raw: str) -> dict[str, Any]:
    """Extract structured hints from common SMT reel barcodes (LCSC/ICKey/MPN|QTY|LOT/JSON/1D)."""
    text = (raw or "").strip()
    hints: dict[str, Any] = {
        "raw": text,
        "candidates": [],
        "fallback_candidates": [],
        "qty": None,
        "lot": "",
        "supplier_part": "",
    }
    if not text:
        return hints

    # 1) JSON QR (some modern distributors)
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for k in ("item_no", "pn", "PN", "mpn", "MPN", "part", "code", "material", "C", "pc"):
                    if obj.get(k):
                        hints["candidates"].append(str(obj[k]).strip())
                for k in ("qty", "QTY", "Q", "quantity"):
                    if obj.get(k) is not None:
                        try:
                            hints["qty"] = float(obj[k])
                        except ValueError:
                            pass
                for k in ("lot", "LOT", "dc", "DC", "batch"):
                    if obj.get(k):
                        hints["lot"] = str(obj[k]).strip()
                hints["candidates"] = _dedupe_tokens(hints["candidates"])
                # Key already identified the field; avoid stripping single-letter 'P' from real MPNs.
                hints["fallback_candidates"] = _strip_di_fallbacks(hints["candidates"], allow_single_p=False)
                if hints["candidates"]:
                    hints["supplier_part"] = hints["candidates"][0]
                return hints
        except Exception:
            pass

    # 2) Key-value QR (e.g. "P:GRM188R71H104K;Q:4000;D:2612" or "pc=C12345&pm=XXX&qty=3000")
    kv_pairs = re.findall(r"(?:^|[;,\|&\s])([A-Za-z_]{1,12})\s*[:=]\s*([^;,\|&\s]+)", text)
    if len(kv_pairs) >= 2:
        kv = {k.upper(): v.strip() for k, v in kv_pairs}
        for k in ("ITEM", "ITEM_NO", "P", "PN", "MPN", "PM", "PC", "PART", "MODEL", "CODE", "SKU"):
            if kv.get(k):
                hints["candidates"].append(kv[k])
        for k in ("Q", "QTY", "QUANTITY"):
            if kv.get(k):
                try:
                    hints["qty"] = float(re.sub(r"[^0-9.]", "", kv[k]))
                except ValueError:
                    pass
        for k in ("LOT", "DC", "D", "BATCH", "DATE"):
            if kv.get(k):
                hints["lot"] = kv[k]
        hints["candidates"] = _dedupe_tokens(hints["candidates"])
        hints["fallback_candidates"] = _strip_di_fallbacks(hints["candidates"], allow_single_p=False)
        if hints["candidates"]:
            hints["supplier_part"] = hints["candidates"][0]
        return hints

    # 3) Delimited QR (e.g. "N1S2FR10700BQ|3000|261209" or "GRM188R71H104K,4000,LOT1")
    for sep in ("|", ",", ";", "\t"):
        if sep in text:
            parts = [p.strip() for p in text.split(sep) if p.strip()]
            if len(parts) >= 2:
                hints["candidates"] = _dedupe_tokens([parts[0]])
                hints["fallback_candidates"] = _strip_di_fallbacks(hints["candidates"], allow_single_p=True)
                hints["supplier_part"] = parts[0]
                for p in parts[1:]:
                    if hints["qty"] is None and re.fullmatch(r"\d+(?:\.\d+)?", p) and len(p) <= 7:
                        hints["qty"] = float(p)
                    elif not hints["lot"]:
                        hints["lot"] = p
                return hints

    # 4) Plain 1D barcode / internal code / MPN (with single-pass ANSI MH10.8.2/EIAJ DI fallbacks)
    hints["candidates"] = _dedupe_tokens([text])
    hints["fallback_candidates"] = _strip_di_fallbacks(hints["candidates"], allow_single_p=True)
    hints["supplier_part"] = text
    return hints



DEFAULT_LABEL_SHARE = r"\\CANGKU-CAIGOU\Godex_G530"
DEFAULT_LABEL_PRINTER_NAME = "Warehouse Godex G530"
_UNC_HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_UNC_AUTH_RETRY_WINERRORS = frozenset({5, 53, 86, 1219, 1326})


def _extract_unc_host(share: str) -> str:
    """Return host name from \\\\HOST\\Share, or empty string for non-UNC / device paths."""
    if not share.startswith("\\\\") or share.startswith(("\\\\.\\", "\\\\?\\")):
        return ""
    parts = share[2:].split("\\")
    if len(parts) < 2 or not parts[1]:
        return ""
    host = parts[0].strip()
    if not host or not _UNC_HOST_RE.match(host):
        return ""
    return host


def _ensure_unc_guest_session(host: str) -> tuple[bool, str]:
    """Ensure a Guest IPC$ SMB session exists for a Windows XP / workgroup shared printer."""
    if sys.platform != "win32":
        return False, "not_windows"
    if not host or not _UNC_HOST_RE.match(host):
        return False, "invalid_host"
    ipc = f"\\\\{host}\\IPC$"
    try:
        res = subprocess.run(
            ["net", "use", ipc, "", "/user:Guest"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=6,
            check=False,
        )
        if res.returncode == 0:
            return True, "guest_connected"
        msg = f"{res.stdout or ''} {res.stderr or ''}".strip()
        if "1219" in msg:
            subprocess.run(
                ["net", "use", ipc, "/delete", "/y"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=6,
                check=False,
            )
            retry = subprocess.run(
                ["net", "use", ipc, "", "/user:Guest"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=6,
                check=False,
            )
            if retry.returncode == 0:
                return True, "guest_reconnected"
            retry_msg = f"{retry.stdout or ''} {retry.stderr or ''}".strip()
            return False, f"net_use_rc={retry.returncode}: {retry_msg[:200]}"
        return False, f"net_use_rc={res.returncode}: {msg[:200]}"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def _send_raw_via_unc_share(share: str, data: bytes) -> tuple[bool, str]:
    """Write raw EZPL bytes directly to a UNC printer share, establishing Guest IPC$ auth on error 5/etc."""
    if any(ch in share for ch in ("\x00", "\r", "\n")):
        return False, "非法打印机路径"
    try:
        with open(share, "wb") as pf:
            pf.write(data)
            pf.flush()
        return True, "direct_unc_write"
    except OSError as exc:
        host = _extract_unc_host(share)
        winerr = getattr(exc, "winerror", None)
        if host and (isinstance(exc, PermissionError) or winerr in _UNC_AUTH_RETRY_WINERRORS):
            auth_ok, auth_msg = _ensure_unc_guest_session(host)
            if not auth_ok:
                return False, f"{exc} (guest_auth_failed: {auth_msg})"
            try:
                with open(share, "wb") as pf:
                    pf.write(data)
                    pf.flush()
                return True, "direct_unc_write_after_guest_auth"
            except OSError as retry_exc:
                return False, f"{retry_exc} (guest_auth: {auth_msg})"
        return False, str(exc)


def _send_raw_via_winspool(printer_name: str, data: bytes, doc_name: str = "NuVo SMT Label") -> tuple[bool, str]:
    """Send raw EZPL bytes directly through the local Windows Print Spooler (RAW datatype).
    Avoids per-logon-session SMB UNC credential mismatches (e.g., UAC elevated vs limited tokens)."""
    if sys.platform != "win32" or not printer_name:
        return False, "not_windows_or_empty_printer"
    import ctypes
    from ctypes import wintypes

    class DOC_INFO_1W(ctypes.Structure):
        _fields_ = [
            ("pDocName", wintypes.LPWSTR),
            ("pOutputFile", wintypes.LPWSTR),
            ("pDatatype", wintypes.LPWSTR),
        ]

    winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)
    winspool.OpenPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p]
    winspool.OpenPrinterW.restype = wintypes.BOOL
    winspool.StartDocPrinterW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(DOC_INFO_1W)]
    winspool.StartDocPrinterW.restype = wintypes.DWORD
    winspool.StartPagePrinter.argtypes = [wintypes.HANDLE]
    winspool.StartPagePrinter.restype = wintypes.BOOL
    winspool.WritePrinter.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    winspool.WritePrinter.restype = wintypes.BOOL
    winspool.EndPagePrinter.argtypes = [wintypes.HANDLE]
    winspool.EndPagePrinter.restype = wintypes.BOOL
    winspool.EndDocPrinter.argtypes = [wintypes.HANDLE]
    winspool.EndDocPrinter.restype = wintypes.BOOL
    winspool.ClosePrinter.argtypes = [wintypes.HANDLE]
    winspool.ClosePrinter.restype = wintypes.BOOL

    hprinter = wintypes.HANDLE()
    if not winspool.OpenPrinterW(printer_name, ctypes.byref(hprinter), None):
        return False, f"OpenPrinterW failed err={ctypes.get_last_error()}"
    doc_started = False
    page_started = False
    try:
        doc_info = DOC_INFO_1W(doc_name, None, "RAW")
        job_id = winspool.StartDocPrinterW(hprinter, 1, ctypes.byref(doc_info))
        if not job_id:
            return False, f"StartDocPrinterW failed err={ctypes.get_last_error()}"
        doc_started = True
        if not winspool.StartPagePrinter(hprinter):
            return False, f"StartPagePrinter failed err={ctypes.get_last_error()}"
        page_started = True
        written = wintypes.DWORD(0)
        buf = ctypes.create_string_buffer(data, len(data))
        if not winspool.WritePrinter(hprinter, buf, len(data), ctypes.byref(written)):
            return False, f"WritePrinter failed err={ctypes.get_last_error()}"
        if written.value != len(data):
            return False, f"WritePrinter short write {written.value}/{len(data)}"
        return True, f"spooler_job={job_id}"
    finally:
        if page_started:
            winspool.EndPagePrinter(hprinter)
        if doc_started:
            winspool.EndDocPrinter(hprinter)
        winspool.ClosePrinter(hprinter)


def _ezpl_clean(value: Any, max_len: int = 32) -> str:
    s = re.sub(r"[^A-Za-z0-9._:/\- ]", "", str(value or "").strip())
    return s[:max_len]


DEFAULT_LABEL_SIZE_MM = "70x50"
DEFAULT_THERMAL_MODE = "AT"  # AT=Thermal Transfer (铜版纸+碳带), AD=Direct Thermal (热敏纸)


def _ezpl_text_clean(value: Any, max_len: int = 40) -> str:
    """Clean Unicode text (Chinese/symbols/ASCII) for bitmap rendering."""
    s = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:max_len]


def _render_text_bitmap_win32(
    text: str,
    width_px: int = 512,
    height_px: int = 40,
    font_px: int = 30,
    font_name: str = "Microsoft YaHei",
) -> bytes | None:
    """Render Unicode/Chinese text to a top-down 1-bit monochrome bitmap (1=black, 0=white)
    via Windows GDI32 (zero third-party dependencies). Returns None on non-Windows.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    if width_px % 32 != 0:
        raise ValueError("width_px must be a multiple of 32 for 1-bit DIB alignment")
    w_bytes = width_px // 8
    size = w_bytes * height_px

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class RGBQUAD(ctypes.Structure):
        _fields_ = [
            ("rgbBlue", wintypes.BYTE),
            ("rgbGreen", wintypes.BYTE),
            ("rgbRed", wintypes.BYTE),
            ("rgbReserved", wintypes.BYTE),
        ]

    class BITMAPINFO1(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", BITMAPINFOHEADER),
            ("bmiColors", RGBQUAD * 2),
        ]

    gdi32 = ctypes.windll.gdi32
    user32 = ctypes.windll.user32
    bmi = BITMAPINFO1()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width_px
    bmi.bmiHeader.biHeight = -height_px  # top-down
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 1
    bmi.bmiHeader.biCompression = 0  # BI_RGB
    bmi.bmiHeader.biSizeImage = size
    bmi.bmiColors[0] = RGBQUAD(255, 255, 255, 0)  # bit 0 = white
    bmi.bmiColors[1] = RGBQUAD(0, 0, 0, 0)        # bit 1 = black

    hdc = gdi32.CreateCompatibleDC(0)
    if not hdc:
        return None
    hbmp = 0
    hfont = 0
    old_bmp = 0
    old_font = 0
    try:
        bits = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), 0, 0)
        if not hbmp or not bits.value:
            return None
        old_bmp = gdi32.SelectObject(hdc, hbmp)
        ctypes.memset(bits, 0, size)
        hfont = gdi32.CreateFontW(-font_px, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 3, 0, font_name)
        if hfont:
            old_font = gdi32.SelectObject(hdc, hfont)
        gdi32.SetBkMode(hdc, 1)          # TRANSPARENT
        gdi32.SetTextColor(hdc, 0x00000000)  # black -> bit 1
        rect = wintypes.RECT(0, 0, width_px, height_px)
        # DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS
        user32.DrawTextW(hdc, text, -1, ctypes.byref(rect), 0x8824)
        gdi32.GdiFlush()
        return ctypes.string_at(bits, size)
    finally:
        if old_font:
            gdi32.SelectObject(hdc, old_font)
        if old_bmp:
            gdi32.SelectObject(hdc, old_bmp)
        if hfont:
            gdi32.DeleteObject(hfont)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc)


def build_ezpl_label(
    item_no: str,
    *,
    item_name: str = "",
    item_spec: str = "",
    lot: str = "",
    qty: Any = "",
    location: str = "",
    is_test: bool = False,
    copies: int = 1,
    thermal_mode: str = "",
) -> tuple[bytes, str]:
    """Build 300-DPI 70x50mm EZPL commands for Godex G530.

    Includes item_name (物料名称) and item_spec (规格型号) rendered via 1-bit GDI
    bitmap (GoDEX EZPL `Qx,y,w,h`) so Chinese & symbols print crisply without
    requiring built-in printer Chinese ROM fonts.
    Returns (ezpl_bytes, qr_payload) where qr_payload uses native PN/LOT/QTY
    key-value syntax so parse_barcode() round-trips cleanly on PDA rescan.
    """
    pn = _ezpl_clean(item_no, 28) or "01KQM650G1BQ"
    name_c = _ezpl_text_clean(item_name, 32)
    spec_c = _ezpl_text_clean(item_spec, 36)
    lot_c = _ezpl_clean(lot, 24) or time.strftime("%Y%m%d")
    qty_raw = "" if qty in (None, "") else str(qty).strip()
    if qty_raw.endswith(".0"):
        qty_raw = qty_raw[:-2]
    qty_c = _ezpl_clean(qty_raw, 16)
    loc_c = _ezpl_clean(location, 20) or "--"
    copies_i = max(1, min(int(copies or 1), 5))

    mode_raw = (thermal_mode or os.environ.get("SMT_PDA_THERMAL_MODE", DEFAULT_THERMAL_MODE)).strip().upper()
    mode_cmd = "^AD" if mode_raw in ("AD", "DIRECT", "DT") else "^AT"

    qr_parts = [f"PN:{pn}", f"LOT:{lot_c}"]
    if qty_c:
        qr_parts.append(f"QTY:{qty_c}")
    qr_payload = ";".join(qr_parts)

    header = "NUVO SMT TEST" if is_test else "NUVO SMT LABEL"
    bc_narrow, bc_wide = (3, 7) if len(pn) <= 18 else (2, 5)

    # 70x50mm @ 300 DPI => 827x590 dots; safe printable box x=20..804, y=14..530
    chunks: list[bytes] = []

    def add_line(cmd: str) -> None:
        chunks.append((cmd + "\r\n").encode("ascii"))

    def add_unicode_row(
        x: int,
        y: int,
        text_cn: str,
        ascii_fallback: str,
        *,
        width_px: int = 512,
        height_px: int = 40,
        font_px: int = 30,
        ascii_font: str = "AB",
    ) -> None:
        bmp = _render_text_bitmap_win32(text_cn, width_px=width_px, height_px=height_px, font_px=font_px)
        if bmp is not None:
            w_bytes = width_px // 8
            chunks.append(f"Q{x},{y},{w_bytes},{height_px}\r\n".encode("ascii"))
            chunks.append(bmp)
            chunks.append(b"\r\n")
        else:
            add_line(f"{ascii_font},{x},{y + 4},1,1,0,0,{_ezpl_clean(ascii_fallback, 32)}")

    for cmd in (
        "^Q50,3",
        "^W70",
        "^H13",
        f"^P{copies_i}",
        "^S2",
        mode_cmd,
        "^C1",
        "^R0",
        "~Q+0",
        "^O0",
        "^D0",
        "^E12",
        "~R255",
        "^L",
        "Dy2-me-dd",
        "Th:m:s",
    ):
        add_line(cmd)

    # Unified Microsoft YaHei Bold shifted left for balanced 70x50mm margins & solid ribbon ink
    add_unicode_row(4, 14, header, header, width_px=768, height_px=38, font_px=28, ascii_font="AC")
    add_line("Lo,4,56,776,59")
    add_unicode_row(4, 66, f"料号: {pn}", f"PN: {pn}", width_px=512, height_px=44, font_px=34, ascii_font="AD")
    add_unicode_row(4, 114, f"名称: {name_c or '--'}", f"NAME: {name_c or '--'}", width_px=512, height_px=40, font_px=30)
    add_unicode_row(4, 158, f"型号: {spec_c or '--'}", f"SPEC: {spec_c or '--'}", width_px=512, height_px=40, font_px=30)
    add_unicode_row(4, 202, f"货位: {loc_c}", f"LOC: {loc_c}", width_px=512, height_px=40, font_px=30)
    add_unicode_row(4, 246, f"批次: {lot_c}", f"LOT: {lot_c}", width_px=512, height_px=40, font_px=30)
    add_unicode_row(4, 290, f"数量: {qty_c or '--'}", f"QTY: {qty_c or '--'}", width_px=512, height_px=40, font_px=30)

    for cmd in (
        f"W544,86,5,2,M,8,7,{len(qr_payload)},0",
        qr_payload,
        "Lo,4,344,776,347",
        f"BQ,8,366,{bc_narrow},{bc_wide},120,0,1,{pn}",
        "E",
    ):
        add_line(cmd)

    return b"".join(chunks), qr_payload


DEFAULT_IQC_INSPECTORS: list[dict[str, str]] = [
    {"id": "wyl", "name": "汪燕玲", "erp_bh": "n-iqc"},
    {"id": "ssg", "name": "沈曙光", "erp_bh": "ssg"},
]
IQC_INSPECTORS: list[dict[str, str]] = list(DEFAULT_IQC_INSPECTORS)
IQC_INSPECTOR_BY_KEY: dict[str, dict[str, str]] = {}
for _ins in IQC_INSPECTORS:
    IQC_INSPECTOR_BY_KEY[_ins["id"].lower()] = _ins
    IQC_INSPECTOR_BY_KEY[_ins["name"]] = _ins

DEFAULT_FALLBACK_BUYER = os.environ.get("SMT_FALLBACK_BUYER", "柯尚水")
QMS_SYNC_LEASE_SEC = float(os.environ.get("SMT_QMS_SYNC_LEASE_SEC", "120"))


def _default_notify_targets_file() -> str:
    env = os.environ.get("SMT_IQC_NOTIFY_TARGETS", "").strip()
    if env:
        return env
    if sys.platform == "win32":
        return r"D:\work\erp-state\iqc-notify-targets.json"
    return os.path.join(os.path.expanduser("~"), ".nuvo-erp-state", "iqc-notify-targets.json")


def _default_pilot_env_file() -> str:
    env = os.environ.get("SMT_PILOT_ENV_FILE", "").strip()
    if env:
        return env
    if sys.platform == "win32":
        return r"D:\work\erp-pilot\pilot-env.json"
    return os.path.join(os.path.expanduser("~"), ".nuvo-erp-pilot", "pilot-env.json")


DEFAULT_NOTIFY_TARGETS_FILE = _default_notify_targets_file()
DEFAULT_PILOT_ENV_FILE = _default_pilot_env_file()

DEFAULT_MATERIAL_GROUP_RULES: dict[str, list[str]] = {
    "board_item_types": ["1", "11"],
    "board_item_prefixes": ["N713", "713"],
    "board_name_keywords": ["PCB", "线路板", "印制板", "基板"],
    "board_untyped_prefixes": ["N1", "11", "1S", "1R", "1C", "1J", "1D", "1P", "1K"],
    "board_untyped_keywords": ["贴片", "集成电路", "元器件"],
}


def load_iqc_inspectors(
    *,
    targets_cfg: dict[str, Any] | None = None,
    pilot_file: str | None = None,
) -> tuple[list[dict[str, str]], dict[str, dict[str, str]]]:
    """Load inspector allowlist from iqc-notify-targets.json or qms-iqc-pilot.json, falling back to defaults."""
    loaded: list[dict[str, str]] = []
    if isinstance(targets_cfg, dict) and isinstance(targets_cfg.get("iqc_inspectors"), list):
        for entry in targets_cfg["iqc_inspectors"]:
            if not isinstance(entry, dict):
                continue
            ins_id = str(entry.get("id") or entry.get("qms_code") or "").strip()
            ins_name = str(entry.get("name") or entry.get("qms_name") or entry.get("ding_name") or "").strip()
            erp_bh = str(entry.get("erp_bh") or ins_id).strip()
            if ins_id and ins_name:
                loaded.append({"id": ins_id, "name": ins_name, "erp_bh": erp_bh})
    if not loaded:
        pf = (pilot_file or os.environ.get("QMS_IQC_PILOT_FILE", "") or (r"D:\work\kustom-qms\qms-iqc-pilot.json" if sys.platform == "win32" else "")).strip()
        if pf and os.path.isfile(pf):
            try:
                with open(pf, encoding="utf-8-sig") as fh:
                    pcfg = json.load(fh)
                raw_map = pcfg.get("pilot_inspectors") if isinstance(pcfg, dict) else None
                if isinstance(raw_map, dict):
                    seen_ids: set[str] = set()
                    for info in raw_map.values():
                        if not isinstance(info, dict):
                            continue
                        ins_id = str(info.get("qms_code") or info.get("id") or "").strip()
                        ding_name = str(info.get("ding_name") or "").strip()
                        qms_name = str(info.get("qms_name") or "").strip()
                        ins_name = ding_name or qms_name or str(info.get("name") or "").strip()
                        erp_bh = str(info.get("erp_bh") or ("n-iqc" if ins_id.lower() == "wyl" else ins_id)).strip()
                        if ins_id and ins_name and ins_id.lower() not in seen_ids:
                            seen_ids.add(ins_id.lower())
                            rec: dict[str, str] = {"id": ins_id, "name": ins_name, "erp_bh": erp_bh}
                            if qms_name and qms_name != ins_name:
                                rec["qms_name"] = qms_name
                            loaded.append(rec)
            except Exception as exc:
                _log.warning("Failed to load iqc inspectors from %s: %s", pf, exc)
    inspectors = loaded or list(DEFAULT_IQC_INSPECTORS)
    by_key: dict[str, dict[str, str]] = {}
    for ins in inspectors:
        by_key[ins["id"].lower()] = ins
        by_key[ins["name"]] = ins
        if ins.get("qms_name"):
            by_key[ins["qms_name"]] = ins
        if ins.get("erp_bh"):
            by_key.setdefault(ins["erp_bh"].lower(), ins)
    return inspectors, by_key


def classify_material_group(
    item_no: str = "",
    item_name: str = "",
    item_type: str = "",
    rules: dict[str, Any] | None = None,
) -> str:
    """Classify an incoming material into 'board' (基板料) or 'assembly' (装配料).

    Rules can be customized via `material_group_rules` in `iqc-notify-targets.json`;
    falls back to verified factory defaults when omitted.
    """
    eff = dict(DEFAULT_MATERIAL_GROUP_RULES)
    if isinstance(rules, dict):
        for k in eff:
            if isinstance(rules.get(k), list):
                eff[k] = [str(x).strip() for x in rules[k] if str(x).strip()]

    it = (item_type or "").strip().upper()
    ino = (item_no or "").strip().upper()
    nm = (item_name or "").strip()
    nm_u = nm.upper()

    board_types = {x.upper() for x in eff["board_item_types"]}
    board_prefixes = tuple(x.upper() for x in eff["board_item_prefixes"])
    board_kw = tuple(x.upper() for x in eff["board_name_keywords"])
    untyped_prefixes = tuple(x.upper() for x in eff["board_untyped_prefixes"])
    untyped_kw = tuple(eff["board_untyped_keywords"])

    if it in board_types:
        return "board"
    if (board_prefixes and ino.startswith(board_prefixes)) or any(k in nm_u for k in board_kw):
        return "board"
    if not it:
        if (untyped_prefixes and ino.startswith(untyped_prefixes)) or any(k in nm for k in untyped_kw):
            return "board"
    return "assembly"


def _lookup_buyer(cfg: dict[str, Any], buyer: str) -> dict[str, Any] | None:
    buyer = str(buyer or "").strip()
    if not buyer or not isinstance(cfg, dict):
        return None
    directory = cfg.get("buyer_directory")
    if not isinstance(directory, dict):
        return None
    entry = directory.get(buyer)
    if not isinstance(entry, dict):
        entry = None
        for k, v in directory.items():
            if isinstance(v, dict) and (
                str(k).strip() == buyer or str(v.get("name") or "").strip() == buyer
            ):
                entry = v
                break
    if entry and str(entry.get("userId") or "").strip():
        return {**entry, "name": str(entry.get("name") or buyer).strip()}
    return None


def _normalize_match_scalar(val: Any) -> str | None:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (str, int, float)):
        return str(val).strip().lower()
    return None


def _match_rule_event(rule_event: Any, event: str) -> bool:
    evt = str(event or "").strip().lower()
    if not evt:
        return False
    if isinstance(rule_event, str):
        vals: list[Any] = [rule_event]
    elif isinstance(rule_event, (list, tuple, set)):
        vals = list(rule_event)
    else:
        return False
    norm = {v.strip().lower() for v in vals if isinstance(v, str) and v.strip()}
    return "*" in norm or evt in norm


def _match_rule_context(match_spec: Any, ctx: dict[str, Any]) -> bool:
    if match_spec is None:
        return True
    if not isinstance(match_spec, dict):
        return False
    if not match_spec:
        return True  # explicit {} means no context filter
    for key, expected in match_spec.items():
        if not isinstance(key, str) or key not in ctx or ctx[key] is None:
            return False
        actual = _normalize_match_scalar(ctx[key])
        if actual is None:
            return False
        if isinstance(expected, (list, tuple, set)):
            allowed = {n for v in expected if (n := _normalize_match_scalar(v)) is not None}
            if not allowed or actual not in allowed:
                return False
        else:
            exp_norm = _normalize_match_scalar(expected)
            if exp_norm is None or actual != exp_norm:
                return False
    return True


def resolve_notify_targets(
    cfg: dict[str, Any],
    event: str,
    context: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Resolve deduplicated DingTalk recipients from declarative groups+rules (or legacy keys)."""
    ctx = context if isinstance(context, dict) else {}
    evt = str(event or "").strip().lower()
    buyer = str(ctx.get("buyer") or "").strip()

    recipients: list[dict[str, Any]] = []
    seen_uids: set[str] = set()
    buyer_matched = False
    matched_rules = 0
    warnings: list[str] = []

    if not isinstance(cfg, dict):
        warnings.append("invalid_cfg_type")
        return recipients, {"buyer": buyer, "buyer_matched": False, "matched_rules": 0, "warnings": warnings}

    def _add(entry: Any) -> None:
        if not isinstance(entry, dict):
            return
        uid = str(entry.get("userId") or "").strip()
        if uid and uid not in seen_uids:
            seen_uids.add(uid)
            recipients.append({**entry, "userId": uid})

    def _add_list(entries: Any, label: str) -> None:
        if entries is None:
            return
        if not isinstance(entries, list):
            warnings.append(f"invalid_list:{label}")
            return
        for entry in entries:
            _add(entry)

    def _add_buyer() -> None:
        nonlocal buyer_matched
        b_entry = _lookup_buyer(cfg, buyer)
        if b_entry:
            buyer_matched = True
            _add(b_entry)

    if "rules" not in cfg:
        if evt == "receive":
            matched_rules = 1
            _add_list(cfg.get("receive_recipients"), "receive_recipients")
            _add_buyer()
        elif evt == "reject":
            matched_rules = 1
            _add_list(cfg.get("recipients"), "recipients")
            _add_buyer()
        elif evt == "pass":
            mg = str(ctx.get("material_group") or "").strip().lower()
            pass_map = cfg.get("pass_recipients")
            if pass_map is not None and not isinstance(pass_map, dict):
                warnings.append("invalid_pass_recipients")
            elif isinstance(pass_map, dict) and mg in pass_map:
                matched_rules = 1
                _add_list(pass_map.get(mg), f"pass_recipients.{mg}")
        meta: dict[str, Any] = {"buyer": buyer, "buyer_matched": buyer_matched, "matched_rules": matched_rules}
        if warnings:
            meta["warnings"] = warnings
        return recipients, meta

    raw_rules = cfg.get("rules")
    if not isinstance(raw_rules, list):
        warnings.append("invalid_rules_type")
        return recipients, {"buyer": buyer, "buyer_matched": False, "matched_rules": 0, "warnings": warnings}

    raw_groups = cfg.get("groups")
    if raw_groups is not None and not isinstance(raw_groups, dict):
        warnings.append("invalid_groups_type")
        groups_map: dict[str, Any] = {}
    else:
        groups_map = raw_groups or {}

    for idx, rule in enumerate(raw_rules):
        if not isinstance(rule, dict):
            warnings.append(f"invalid_rule:{idx}")
            continue
        if not _match_rule_event(rule.get("event"), evt):
            continue
        if not _match_rule_context(rule.get("match"), ctx):
            continue
        matched_rules += 1
        raw_rule_groups = rule.get("groups")
        if isinstance(raw_rule_groups, str):
            rule_groups: list[Any] = [raw_rule_groups]
        elif raw_rule_groups is None:
            rule_groups = []
        elif isinstance(raw_rule_groups, list):
            rule_groups = raw_rule_groups
        else:
            warnings.append(f"invalid_rule_groups:{idx}")
            rule_groups = []
        for gname in rule_groups:
            if not isinstance(gname, str):
                warnings.append(f"invalid_group_name:{idx}")
                continue
            if gname not in groups_map:
                warnings.append(f"unknown_group:{gname}")
                continue
            _add_list(groups_map.get(gname), f"groups.{gname}")
        _add_list(rule.get("users"), f"rule.{idx}.users")
        if rule.get("include_buyer"):
            _add_buyer()

    meta = {"buyer": buyer, "buyer_matched": buyer_matched, "matched_rules": matched_rules}
    if warnings:
        meta["warnings"] = warnings
    return recipients, meta


class DingTalkIqcNotifier:
    """Pushes IQC/receive DingTalk notifications via NuVo robot (oToMessages/batchSend)."""

    TOKEN_URL = _dingtalk.DINGTALK_TOKEN_URL
    BATCH_DM_URL = _dingtalk.DINGTALK_ROBOT_DM_URL
    GROUP_SEND_URL = _dingtalk.DINGTALK_ROBOT_GROUP_URL

    def __init__(
        self,
        targets_file: str = DEFAULT_NOTIFY_TARGETS_FILE,
        pilot_env_file: str = DEFAULT_PILOT_ENV_FILE,
        timeout_s: float = 8.0,
    ):
        self.targets_file = targets_file
        self.pilot_env_file = pilot_env_file
        self.timeout_s = timeout_s

    def load_targets(self) -> dict[str, Any]:
        if not os.path.isfile(self.targets_file):
            return {"enabled": False, "notify_on_dry_run": False, "recipients": [], "load_error": "file_not_found"}
        try:
            with open(self.targets_file, encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except Exception as exc:
            return {"enabled": False, "notify_on_dry_run": False, "recipients": [], "load_error": f"parse_error: {exc}"}
        if not isinstance(data, dict):
            return {"enabled": False, "notify_on_dry_run": False, "recipients": [], "load_error": "invalid_root_type"}
        return data

    def _load_creds(self) -> tuple[str, str]:
        cid = os.environ.get("DWS_CLIENT_ID", "").strip()
        csec = os.environ.get("DWS_CLIENT_SECRET", "").strip()
        if cid and csec:
            return cid, csec
        env = load_pilot_env(self.pilot_env_file, default={}, ignore_errors=True)
        return str(env.get("DWS_CLIENT_ID") or "").strip(), str(env.get("DWS_CLIENT_SECRET") or "").strip()

    def _get_token(self, cid: str, csec: str) -> str:
        return _dingtalk.get_access_token(cid, csec, use_cache=True, timeout_s=self.timeout_s)

    def _send_markdown(
        self,
        recipients: list[dict[str, Any]],
        title: str,
        text: str,
        buyer_name: str = "",
        buyer_matched: bool = False,
    ) -> dict[str, Any]:
        if not recipients:
            return {"sent": False, "reason": "no_recipients", "buyer": buyer_name, "buyer_matched": buyer_matched}
        cid, csec = self._load_creds()
        if not cid or not csec:
            return {"sent": False, "reason": "missing_robot_creds", "buyer": buyer_name, "buyer_matched": buyer_matched}

        user_ids = [str(r["userId"]).strip() for r in recipients]
        try:
            tok = self._get_token(cid, csec)
            sent_chunks = []
            for i in range(0, len(user_ids), 20):
                chunk = user_ids[i:i + 20]
                resp_data = _dingtalk.send_robot_dm(
                    tok,
                    cid,
                    chunk,
                    "sampleMarkdown",
                    {"title": title, "text": text},
                    timeout_s=self.timeout_s,
                )
                sent_chunks.append({
                    "count": len(chunk),
                    "processQueryKey": resp_data.get("processQueryKey", ""),
                    "invalid": resp_data.get("invalidStaffIdList") or [],
                })
            return {
                "sent": True,
                "recipient_count": len(user_ids),
                "recipient_names": [r.get("name", "") for r in recipients],
                "buyer": buyer_name,
                "buyer_matched": buyer_matched,
                "chunks": sent_chunks,
            }
        except Exception as exc:
            return {
                "sent": False,
                "error": _dingtalk.redact_dingtalk_text(exc),
                "recipient_count": len(user_ids),
                "buyer": buyer_name,
                "buyer_matched": buyer_matched,
            }

    def _dispatch_event(
        self,
        event: str,
        info: dict[str, Any],
        build_message: Callable[[bool], tuple[str, str]],
        *,
        context: dict[str, Any] | None = None,
        empty_reason: str = "no_recipients",
        extra_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            cfg = self.load_targets()
            if not cfg.get("enabled"):
                out: dict[str, Any] = {"sent": False, "reason": "disabled"}
                if cfg.get("load_error"):
                    out["load_error"] = cfg["load_error"]
                return out
            is_dry = info.get("mode") != "commit"
            if is_dry and not cfg.get("notify_on_dry_run", True):
                return {"sent": False, "reason": "dry_run_muted"}

            ctx = dict(info)
            if context:
                ctx.update(context)
            recipients, meta = resolve_notify_targets(cfg, event, ctx)
            buyer = meta["buyer"]
            buyer_matched = meta["buyer_matched"]
            if not recipients:
                out = {"sent": False, "reason": empty_reason, "buyer": buyer, "buyer_matched": buyer_matched}
                if meta.get("warnings"):
                    out["warnings"] = meta["warnings"]
                if extra_fields:
                    out.update(extra_fields)
                return out

            title, text = build_message(is_dry)
            res = self._send_markdown(recipients, title, text, buyer_name=buyer, buyer_matched=buyer_matched)
            if meta.get("warnings"):
                res["warnings"] = meta["warnings"]
            if extra_fields:
                res.update(extra_fields)
            return res
        except Exception as exc:
            out = {"sent": False, "error": str(exc)}
            if extra_fields:
                out.update(extra_fields)
            return out

    def notify_receive(self, info: dict[str, Any]) -> dict[str, Any]:
        buyer = str(info.get("buyer") or "").strip()

        def _build(is_dry: bool) -> tuple[str, str]:
            tag = "【演练测试】" if is_dry else ""
            title = f"{tag}仓库确认收料提醒：{info.get('item_no') or ''}"
            lines = [
                f"### 📦 {tag}仓库 SMT 确认收料提醒（待 IQC 检验）",
                f"- **物料编码**：`{info.get('item_no') or '-'}`",
            ]
            if info.get("item_name"):
                spec = f"（{info.get('item_spec')}）" if info.get("item_spec") else ""
                lines.append(f"- **品名规格**：{info.get('item_name')}{spec}")
            if info.get("supplier_name"):
                lines.append(f"- **供应商**：{info.get('supplier_name')}")
            if info.get("stock_no"):
                xh = f"#{info.get('stock_xh')}" if info.get("stock_xh") else ""
                lines.append(f"- **采购单号**：`{info.get('stock_no')}{xh}`")
            if buyer:
                lines.append(f"- **负责采购**：{buyer}")
            if info.get("delivery_no"):
                lines.append(f"- **送货单/批号**：`{info.get('delivery_no')}`")
            if info.get("accept_no"):
                lines.append(f"- **收货单号**：`{info.get('accept_no')}#{info.get('record') or 1}`")
            lines.append(f"- **实收数量**：{info.get('qty') or 0}")
            lines.append(f"- **收料操作员**：{info.get('operator') or '-'}")
            lines.append("- **下一步**：已进入质量部 IQC 待检队列，请检验员扫码检验。")
            if is_dry:
                lines.append("\n> 本条为 PDA 演练模式联调通知，未写入正式 ERP。")
            return title, "\n".join(lines)

        return self._dispatch_event("receive", info, _build)

    def notify_reject(self, info: dict[str, Any]) -> dict[str, Any]:
        buyer = str(info.get("buyer") or "").strip()

        def _build(is_dry: bool) -> tuple[str, str]:
            tag = "【演练测试】" if is_dry else ""
            title = f"{tag}IQC来料不合格提醒：{info.get('item_no') or ''}"
            lines = [
                f"### ⚠️ {tag}质量部 IQC 来料检验不合格",
                f"- **物料编码**：`{info.get('item_no') or '-'}`",
            ]
            if info.get("item_name"):
                spec = f"（{info.get('item_spec')}）" if info.get("item_spec") else ""
                lines.append(f"- **品名规格**：{info.get('item_name')}{spec}")
            if info.get("supplier_name"):
                lines.append(f"- **供应商**：{info.get('supplier_name')}")
            if info.get("stock_no"):
                lines.append(f"- **采购单号**：`{info.get('stock_no')}`")
            if buyer:
                lines.append(f"- **负责采购**：{buyer}")
            if info.get("delivery_no"):
                lines.append(f"- **送货单/批号**：`{info.get('delivery_no')}`")
            if info.get("accept_no"):
                lines.append(f"- **收货单号**：`{info.get('accept_no')}#{info.get('record') or 1}`")
            lines.append(f"- **数量**：{info.get('qty') or 0}")
            lines.append(f"- **检验员**：{info.get('inspector') or '-'}")
            lines.append(f"- **不良说明**：{info.get('note') or '未填写，请联系检验员确认'}")
            lines.append("- **后续处置**：已推送至仓库 PDA「不合格」队列，**请仓库与采购部人工确认回用或退货**。")
            if is_dry:
                lines.append("\n> 本条为 PDA 演练模式联调通知，未写入正式 ERP。")
            return title, "\n".join(lines)

        return self._dispatch_event("reject", info, _build)

    def notify_pass(self, info: dict[str, Any]) -> dict[str, Any]:
        group = str(info.get("material_group") or "").strip().lower()
        if group not in ("board", "assembly"):
            cfg_rules = None
            try:
                cfg_rules = self.load_targets().get("material_group_rules")
            except Exception:
                cfg_rules = None
            group = classify_material_group(
                item_no=str(info.get("item_no") or ""),
                item_name=str(info.get("item_name") or ""),
                item_type=str(info.get("item_type") or ""),
                rules=cfg_rules if isinstance(cfg_rules, dict) else None,
            )
        label = "基板料" if group == "board" else "装配料"

        def _build(is_dry: bool) -> tuple[str, str]:
            tag = "【演练测试】" if is_dry else ""
            title = f"{tag}IQC来料检验合格（{label}）：{info.get('item_no') or ''}"
            lines = [
                f"### ✅ {tag}质量部 IQC 来料检验合格（{label}）",
                f"- **物料编码**：`{info.get('item_no') or '-'}`",
            ]
            if info.get("item_name"):
                spec = f"（{info.get('item_spec')}）" if info.get("item_spec") else ""
                lines.append(f"- **品名规格**：{info.get('item_name')}{spec}")
            lines.append(f"- **物料归类**：{label}")
            if info.get("supplier_name"):
                lines.append(f"- **供应商**：{info.get('supplier_name')}")
            if info.get("stock_no"):
                lines.append(f"- **采购单号**：`{info.get('stock_no')}`")
            if info.get("delivery_no"):
                lines.append(f"- **送货单/批号**：`{info.get('delivery_no')}`")
            if info.get("accept_no"):
                lines.append(f"- **收货单号**：`{info.get('accept_no')}#{info.get('record') or 1}`")
            lines.append(f"- **合格数量**：{info.get('qty') or 0}")
            lines.append(f"- **检验员**：{info.get('inspector') or '-'}")
            if info.get("note"):
                lines.append(f"- **检验备注**：{info.get('note')}")
            self._append_usage_lines(
                lines,
                info,
                max_components=6,
                empty_hint="当前无在制月度计划占用（常规备库）",
            )
            lines.append("- **下一步**：已进入待上架队列，请知悉并安排后续领料/生产。")
            if is_dry:
                lines.append("\n> 本条为 PDA 演练模式联调通知，未写入正式 ERP。")
            return title, "\n".join(lines)

        return self._dispatch_event(
            "pass",
            info,
            _build,
            context={"material_group": group},
            empty_reason="no_pass_recipients",
            extra_fields={"material_group": group, "material_label": label},
        )

    def _send_group_markdown(
        self,
        group_cids: list[str],
        title: str,
        text: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cids = [str(c).strip() for c in group_cids if str(c).strip()]
        seen: set[str] = set()
        deduped: list[str] = []
        for c in cids:
            if c not in seen:
                seen.add(c)
                deduped.append(c)
        if not deduped:
            out: dict[str, Any] = {"sent": False, "reason": "no_groups"}
            if extra:
                out.update(extra)
            return out
        cid, csec = self._load_creds()
        if not cid or not csec:
            out = {"sent": False, "reason": "missing_credentials", "group_count": len(deduped)}
            if extra:
                out.update(extra)
            return out
        try:
            tok = self._get_token(cid, csec)
            sent_groups: list[dict[str, Any]] = []
            errors: list[dict[str, str]] = []
            for open_cid in deduped:
                try:
                    resp_data = _dingtalk.send_robot_group(
                        tok,
                        cid,
                        open_cid,
                        "sampleMarkdown",
                        {"title": title, "text": text},
                        timeout_s=self.timeout_s,
                    )
                    sent_groups.append({
                        "openConversationId": open_cid,
                        "processQueryKey": resp_data.get("processQueryKey", ""),
                    })
                except Exception as exc:
                    errors.append({"openConversationId": open_cid, "error": _dingtalk.redact_dingtalk_text(exc)})
            out = {
                "sent": bool(sent_groups),
                "group_count": len(sent_groups),
                "groups": sent_groups,
            }
            if errors:
                out["errors"] = errors
            if extra:
                out.update(extra)
            return out
        except Exception as exc:
            out = {"sent": False, "error": _dingtalk.redact_dingtalk_text(exc), "group_count": len(deduped)}
            if extra:
                out.update(extra)
            return out

    def notify_exception(self, info: dict[str, Any]) -> dict[str, Any]:
        """Push warehouse exception to configured groups (dual-group rule) with fallback @owner."""
        try:
            cfg = self.load_targets()
            if not cfg.get("enabled"):
                out: dict[str, Any] = {"sent": False, "reason": "disabled"}
                if cfg.get("load_error"):
                    out["load_error"] = cfg["load_error"]
                return out
            mode = str(info.get("mode") or "commit").strip().lower()
            if mode != "commit" and not bool(cfg.get("notify_exception_on_dry_run", False)):
                return {"sent": False, "reason": "dry_run_muted"}
            groups = cfg.get("exception_groups") or []
            if not isinstance(groups, list) or not groups:
                return {"sent": False, "reason": "no_exception_groups"}
            raw_buyer = str(info.get("buyer") or "").strip()
            fallback_name = str(cfg.get("exception_fallback_buyer") or DEFAULT_FALLBACK_BUYER).strip()
            buyer_entry = _lookup_buyer(cfg, raw_buyer) if raw_buyer else None
            if buyer_entry:
                at_name = str(buyer_entry.get("name") or raw_buyer).strip()
                used_fallback = False
            else:
                fb_entry = _lookup_buyer(cfg, fallback_name)
                at_name = str((fb_entry or {}).get("name") or fallback_name).strip()
                used_fallback = True
            ex_type = str(info.get("ex_type") or "exception").strip()
            ex_label = {
                "no_po": "无单到货",
                "short_over": "短装/超交",
                "damage": "破损/外观异常",
                "barcode_err": "条码异常",
                "qc_reject": "IQC不合格",
            }.get(ex_type, ex_type)
            item_no = str(info.get("item_no") or "").strip()
            title = f"仓库异常登记（{ex_label}）：{item_no or ex_type}"
            lines = [
                f"### ⚠️ 仓库异常登记（{ex_label}）",
                f"- **提醒跟进**：@{at_name}" + ("（未匹配到采购员，按规则兜底）" if used_fallback else ""),
            ]
            if item_no:
                lines.append(f"- **物料编码**：`{item_no}`")
            if info.get("item_name"):
                lines.append(f"- **品名**：{info.get('item_name')}")
            if info.get("po_no"):
                lines.append(f"- **采购单号**：`{info.get('po_no')}`")
            if info.get("delivery_no"):
                lines.append(f"- **送货单号**：`{info.get('delivery_no')}`")
            if info.get("supplier_name"):
                lines.append(f"- **供应商**：{info.get('supplier_name')}")
            exp_q = info.get("expected_qty")
            act_q = info.get("actual_qty")
            if exp_q or act_q:
                lines.append(f"- **数量对比**：应收 {exp_q or 0} / 实收 {act_q or 0}")
            if info.get("detail"):
                lines.append(f"- **异常说明**：{info.get('detail')}")
            if info.get("operator_bh"):
                lines.append(f"- **登记人**：{info.get('operator_bh')}")
            return self._send_group_markdown(
                [str(g) for g in groups],
                title,
                "\n".join(lines),
                extra={"at_name": at_name, "used_fallback": used_fallback},
            )
        except Exception as exc:
            return {"sent": False, "error": str(exc)}

    def notify_putaway_qty_change(self, info: dict[str, Any]) -> dict[str, Any]:
        """Notify IQC + purchasing + warehouse when putaway adjusts quantity without splitting."""
        try:
            cfg = self.load_targets()
            if not cfg.get("enabled"):
                out: dict[str, Any] = {"sent": False, "reason": "disabled"}
                if cfg.get("load_error"):
                    out["load_error"] = cfg["load_error"]
                return out
            is_dry = info.get("mode") != "commit"
            if is_dry and not cfg.get("notify_on_dry_run", True):
                return {"sent": False, "reason": "dry_run_muted"}
            recipients, meta = resolve_notify_targets(cfg, "reject", info)
            buyer = meta["buyer"]
            buyer_matched = meta["buyer_matched"]
            if not recipients:
                return {"sent": False, "reason": "no_recipients", "buyer": buyer, "buyer_matched": buyer_matched}
            tag = "【演练测试】" if is_dry else ""
            orig_q = info.get("orig_amount")
            new_q = info.get("qty")
            direction = "改大" if float(new_q or 0) > float(orig_q or 0) else "少入"
            title = f"{tag}上架数量{direction}提醒：{info.get('item_no') or ''}"
            lines = [
                f"### ⚖️ {tag}PDA 上架数量差异调整（{direction}）",
                f"- **收货单号**：`{info.get('accept_no') or '-'}#{info.get('record') or 1}`",
            ]
            if info.get("rkd_id"):
                lines.append(f"- **1001 入库单**：`{info.get('rkd_id')}`")
            if info.get("item_no"):
                lines.append(f"- **物料编码**：`{info.get('item_no')}`")
            if info.get("supplier_name"):
                lines.append(f"- **供应商**：{info.get('supplier_name')}")
            if info.get("stock_no"):
                xh = f"#{info.get('stock_xh')}" if info.get("stock_xh") else ""
                lines.append(f"- **采购单号**：`{info.get('stock_no')}{xh}`")
            if buyer:
                lines.append(f"- **负责采购**：{buyer}")
            lines.append(f"- **原状态**：{info.get('orig_status') or '-'}")
            lines.append(f"- **数量变化**：{orig_q} → **{new_q}**（不留余量）")
            lines.append(f"- **原因说明**：{info.get('qty_reason') or '-'}")
            lines.append(f"- **操作员**：{info.get('operator_bh') or '-'}")
            if is_dry:
                lines.append("\n> 本条为 PDA 演练模式联调通知，未写入正式 ERP。")
            return self._send_markdown(recipients, title, "\n".join(lines), buyer_name=buyer, buyer_matched=buyer_matched)
        except Exception as exc:
            return {"sent": False, "error": str(exc)}

    def notify_over_po_buyer(self, info: dict[str, Any]) -> dict[str, Any]:
        """Direct DingTalk alert to the PO buyer (fallback exception_fallback_buyer) on over-PO block."""
        try:
            cfg = self.load_targets()
            if not cfg.get("enabled"):
                out: dict[str, Any] = {"sent": False, "reason": "disabled"}
                if cfg.get("load_error"):
                    out["load_error"] = cfg["load_error"]
                return out
            is_dry = info.get("mode") != "commit"
            if is_dry and not cfg.get("notify_on_dry_run", True):
                return {"sent": False, "reason": "dry_run_muted"}
            raw_buyer = str(info.get("buyer") or "").strip()
            fallback_name = str(cfg.get("exception_fallback_buyer") or DEFAULT_FALLBACK_BUYER).strip()
            buyer_entry = _lookup_buyer(cfg, raw_buyer) if raw_buyer else None
            if buyer_entry:
                target = buyer_entry
                used_fallback = False
            else:
                fb_entry = _lookup_buyer(cfg, fallback_name)
                if not fb_entry:
                    return {"sent": False, "reason": "buyer_not_found", "buyer": raw_buyer}
                target = fb_entry
                used_fallback = True
            target_name = str(target.get("name") or raw_buyer or fallback_name).strip()
            tag = "【演练测试】" if is_dry else ""
            item_no = str(info.get("item_no") or "").strip()
            title = f"{tag}超订单余量拦截提醒：{item_no or info.get('po_no') or ''}"
            lines = [
                f"### ⛔ {tag}超订单余量拦截（已自动记入到货差异表）",
                f"- **拦截环节**：{info.get('stage') or '-'}",
                f"- **差异编号**：`#{info.get('exception_id') or '-'}`",
                f"- **负责采购**：{target_name}" + ("（未匹配到原采购员，按规则兜底）" if used_fallback else ""),
            ]
            if info.get("po_no"):
                xh = f"#{info.get('po_xh')}" if info.get("po_xh") else ""
                lines.append(f"- **采购单号**：`{info.get('po_no')}{xh}`")
            if item_no:
                lines.append(f"- **物料编码**：`{item_no}`")
            if info.get("item_name"):
                lines.append(f"- **品名**：{info.get('item_name')}")
            if info.get("supplier_name"):
                lines.append(f"- **供应商**：{info.get('supplier_name')}")
            if info.get("accept_no"):
                lines.append(f"- **收货单号**：`{info.get('accept_no')}`")
            if info.get("delivery_no"):
                lines.append(f"- **送货单号**：`{info.get('delivery_no')}`")
            lines.append(f"- **数量对比**：订单最多允许 **{info.get('max_allowed', 0)}** / 本次实报 **{info.get('requested_qty', 0)}**")
            if info.get("detail"):
                lines.append(f"- **说明**：{info.get('detail')}")
            if info.get("operator_bh"):
                lines.append(f"- **操作员**：{info.get('operator_bh')}")
            if is_dry:
                lines.append("\n> 本条为 PDA 演练模式联调通知，未写入正式 ERP。")
            res = self._send_markdown(
                [target],
                title,
                "\n".join(lines),
                buyer_name=target_name,
                buyer_matched=not used_fallback,
            )
            res["at_name"] = target_name
            res["used_fallback"] = used_fallback
            return res
        except Exception as exc:
            return {"sent": False, "error": str(exc)}

    @staticmethod
    def _infer_workshop_section(comp_item_no: str, comp_item_name: str, main_item_no: str) -> str:
        cno = str(comp_item_no or "").strip()
        cname = str(comp_item_name or "").strip()
        mno = str(main_item_no or "").strip()
        if not cno or cno == mno:
            return "二工段装配二（成品）"
        cname_upper = cname.upper()
        if any(tok in cname_upper for tok in ("PCB", "板", "基板", "贴片", "SMT", "组件")) or cno.startswith("01"):
            return "三工段（基板）"
        return "二工段装配一（半成品）"

    @classmethod
    def _summarize_shortage_details(cls, detail_rows: list[dict[str, Any]]) -> dict[str, Any]:
        order_gaps: dict[str, float] = {}
        need_dates_set: set[str] = set()
        sections: list[str] = []
        seen_sections: set[str] = set()
        comp_agg: dict[tuple[str, str, str, str, float], float] = {}
        for r in detail_rows:
            if not isinstance(r, dict):
                continue
            gap = float(r.get("gap_qty") or 0.0)
            if gap <= 0:
                continue
            ord_no = str(r.get("order_no") or "").strip()
            if ord_no:
                order_gaps[ord_no] = order_gaps.get(ord_no, 0.0) + gap
            xqrq = str(r.get("xqrq") or "").strip()[:10]
            if len(xqrq) == 10 and xqrq[4] == "-" and xqrq[7] == "-":
                need_dates_set.add(xqrq)
            cno = str(r.get("comp_item_no") or "").strip()
            cname = str(r.get("comp_item_name") or "").strip()
            mno = str(r.get("main_item_no") or "").strip()
            mname = str(r.get("main_item_name") or "").strip()
            one_sl = float(r.get("one_sl") or 0.0)
            sec = cls._infer_workshop_section(cno, cname, mno)
            if sec not in seen_sections:
                seen_sections.add(sec)
                sections.append(sec)
            key = (cno, cname, mno, mname, one_sl)
            comp_agg[key] = comp_agg.get(key, 0.0) + gap

        orders = [
            {"order_no": k, "gap_qty": v}
            for k, v in sorted(order_gaps.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        need_dates = sorted(need_dates_set)
        use_months: list[str] = []
        seen_months: set[str] = set()
        for d in need_dates:
            y, m = d[:4], d[5:7]
            if y.isdigit() and m.isdigit():
                lbl = f"{y}年{int(m)}月"
                if lbl not in seen_months:
                    seen_months.add(lbl)
                    use_months.append(lbl)
        components = [
            {
                "comp_item_no": k[0],
                "comp_item_name": k[1],
                "main_item_no": k[2],
                "main_item_name": k[3],
                "one_sl": k[4],
                "gap_qty": v,
                "direct": (not k[0] or k[0] == k[2]),
            }
            for k, v in sorted(comp_agg.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][2]))
        ]
        return {
            "shortage_orders": orders,
            "need_dates": need_dates,
            "use_months": use_months,
            "workshop_sections": sections,
            "shortage_components": components,
        }

    @staticmethod
    def _append_usage_lines(
        lines: list[str],
        info: dict[str, Any],
        *,
        max_components: int = 10,
        empty_hint: str = "",
        after_schedule_line: str = "",
    ) -> None:
        use_months = [str(x).strip() for x in (info.get("use_months") or []) if str(x).strip()]
        need_dates = [str(x).strip() for x in (info.get("need_dates") or []) if str(x).strip()]
        sections = [str(x).strip() for x in (info.get("workshop_sections") or []) if str(x).strip()]
        if use_months or sections:
            month_part = "、".join(use_months[:3])
            if len(use_months) > 3:
                month_part += "等"
            if need_dates:
                date_txt = need_dates[0] if len(need_dates) == 1 else (
                    f"{need_dates[0]}~{need_dates[-1]}" if len(need_dates) > 3 else "、".join(need_dates)
                )
                month_part = f"{month_part}（需求日期 {date_txt}）" if month_part else f"需求日期 {date_txt}"
            sec_part = " / ".join(sections)
            if month_part and sec_part:
                lines.append(f"- **使用月份 / 工段**：{month_part} / {sec_part}")
            else:
                lines.append(f"- **使用月份 / 工段**：{month_part or sec_part}")
        if after_schedule_line:
            lines.append(after_schedule_line)
        comps = [c for c in (info.get("shortage_components") or []) if isinstance(c, dict)]
        if comps:
            if len(comps) <= 3:
                lines.append("- **使用产品组件**：")
                for c in comps:
                    cno = str(c.get("comp_item_no") or "").strip()
                    cname = str(c.get("comp_item_name") or "").strip()
                    mno = str(c.get("main_item_no") or "").strip()
                    mname = str(c.get("main_item_name") or "").strip()
                    one_sl = float(c.get("one_sl") or 0.0)
                    cgap = float(c.get("gap_qty") or 0.0)
                    main_lbl = f"{mname}（{mno}）" if (mname and mno) else (mname or mno or "-")
                    if c.get("direct"):
                        lines.append(f"  - 直装整机 {main_lbl}，单台用量 {one_sl:g}，缺料 {cgap:g}")
                    else:
                        comp_lbl = f"{cname}（{cno}）" if (cname and cno) else (cname or cno or "-")
                        lines.append(f"  - {comp_lbl}，单台用量 {one_sl:g} → 整机 {main_lbl}，缺料 {cgap:g}")
            else:
                uniq_comps = {str(c.get("comp_item_no") or "").strip() for c in comps if str(c.get("comp_item_no") or "").strip()}
                uniq_mains = {str(c.get("main_item_no") or "").strip() for c in comps if str(c.get("main_item_no") or "").strip()}
                lines.append(
                    f"- **使用产品组件**（共 {len(uniq_comps)} 个组件 / {len(uniq_mains)} 个整机，按缺料量前 {max_components} 项）："
                )
                for c in comps[:max_components]:
                    cno = str(c.get("comp_item_no") or "").strip()
                    cname = str(c.get("comp_item_name") or "").strip()
                    mno = str(c.get("main_item_no") or "").strip()
                    mname = str(c.get("main_item_name") or "").strip()
                    one_sl = float(c.get("one_sl") or 0.0)
                    cgap = float(c.get("gap_qty") or 0.0)
                    main_lbl = f"{mname}（{mno}）" if (mname and mno) else (mname or mno or "-")
                    if c.get("direct"):
                        lines.append(f"  - 直装整机 {main_lbl}（单台 {one_sl:g}，缺 {cgap:g}）")
                    else:
                        comp_lbl = f"{cname}（{cno}）" if (cname and cno) else (cname or cno or "-")
                        lines.append(f"  - {comp_lbl}，单台用量 {one_sl:g} → 整机 {main_lbl}（缺 {cgap:g}）")
                if len(comps) > max_components:
                    lines.append(f"  - ……其余 {len(comps) - max_components} 项略")
        elif empty_hint and info.get("usage_checked"):
            lines.append(f"- **使用产品组件**：{empty_hint}")

    def notify_shortage_arrival(self, info: dict[str, Any]) -> dict[str, Any]:
        """Push arrival notice ONLY when ERP shortage still has open gap (shortage group only, never DM)."""
        try:
            cfg = self.load_targets()
            if not cfg.get("enabled"):
                return {"sent": False, "reason": "disabled"}
            if str(info.get("mode") or "") != "commit":
                return {"sent": False, "reason": "dry_run_muted"}
            gap = float(info.get("shortage_gap") or 0.0)
            if gap <= 0:
                return {"sent": False, "reason": "not_shortage"}
            groups = cfg.get("shortage_arrival_groups") or []
            if not isinstance(groups, list) or not groups:
                return {"sent": False, "reason": "no_shortage_arrival_groups"}
            item_no = str(info.get("item_no") or "").strip()
            title = f"缺料到货提醒：{item_no}"
            lines = [
                "### 📦 缺料物料到货提醒",
                f"- **物料编码**：`{item_no}`",
            ]
            if info.get("item_name"):
                spec = f"（{info.get('item_spec')}）" if info.get("item_spec") else ""
                lines.append(f"- **品名规格**：{info.get('item_name')}{spec}")
            lines.append(f"- **本次到货**：{info.get('qty') or 0}")
            self._append_usage_lines(
                lines,
                info,
                max_components=10,
                after_schedule_line=f"- **ERP 当前缺料量**：{gap:g}（共 {int(info.get('shortage_rows') or 0)} 行未齐套）",
            )
            orders = [o for o in (info.get("shortage_orders") or []) if isinstance(o, dict) and str(o.get("order_no") or "").strip()]
            if orders:
                ord_parts = [f"`{str(o['order_no']).strip()}`（缺 {float(o.get('gap_qty') or 0.0):g}）" for o in orders[:6]]
                ord_txt = "、".join(ord_parts) + (f" 等共 {len(orders)} 张" if len(orders) > 6 else "")
                lines.append(f"- **关联计划单**：{ord_txt}")
            elif info.get("sample_order"):
                lines.append(f"- **关联计划单**：`{info.get('sample_order')}`")
            if info.get("delivery_no"):
                lines.append(f"- **送货单号**：`{info.get('delivery_no')}`")
            if info.get("accept_no"):
                lines.append(f"- **收货单号**：`{info.get('accept_no')}#{info.get('record') or 1}`")
            if info.get("supplier_name"):
                lines.append(f"- **供应商**：{info.get('supplier_name')}")
            if info.get("buyer"):
                lines.append(f"- **采购员**：{info.get('buyer')}")
            return self._send_group_markdown(
                [str(g) for g in groups],
                title,
                "\n".join(lines),
                extra={"shortage_gap": gap},
            )
        except Exception as exc:
            return {"sent": False, "error": str(exc)}


class SmtPdaApp:
    """Testable application logic decoupled from HTTP transport."""

    _OUTBOX_PERMANENT_SKIPS = frozenset({
        "disabled",
        "dry_run_muted",
        "no_recipients",
        "no_pass_recipients",
        "no_exception_groups",
        "no_shortage_arrival_groups",
        "not_shortage",
        "buyer_not_found",
    })

    def __init__(
        self,
        ops: SmtErpOps | None = None,
        store: SmtStore | None = None,
        commit: bool = False,
        session_file: str = "",
        notifier: Any = None,
        erp_iqc_sync: bool = False,
    ):
        self.ops = ops or SmtErpOps()
        self.store = store or SmtStore()
        self.commit = bool(commit)
        self.session_file = session_file or ""
        self.notifier = notifier if notifier is not None else DingTalkIqcNotifier()
        self.erp_iqc_sync = bool(erp_iqc_sync)
        self._flow_locks_guard = threading.Lock()
        self._flow_locks: dict[tuple[str, int], list[Any]] = {}
        self._qms_share_lock = threading.Lock()
        self._qms_share_cache: tuple[float, dict[str, Any]] | None = None
        self._outbox_guard = threading.Lock()
        self._outbox_wake = threading.Event()
        self._outbox_stop = threading.Event()
        self._outbox_thread: threading.Thread | None = None
        self._outbox_owner = f"pda-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self._recover_startup_state()

    def _recover_startup_state(self) -> None:
        if hasattr(self.store, "reclaim_stale_qms_pending"):
            try:
                rec = self.store.reclaim_stale_qms_pending(default_lease_sec=QMS_SYNC_LEASE_SEC)
                if rec:
                    _log.warning("Recovered %d stale QMS pending sync record(s) on startup", rec)
            except Exception as exc:
                _log.warning("Failed to reclaim stale QMS pending rows on startup: %s", exc)
        if hasattr(self.store, "reclaim_stale_outbox_events"):
            try:
                rec_ob = self.store.reclaim_stale_outbox_events()
                if rec_ob:
                    _log.warning("Recovered %d stale outbox event(s) on startup", rec_ob)
            except Exception as exc:
                _log.warning("Failed to reclaim stale outbox events on startup: %s", exc)

    def _load_targets_safe(self) -> dict[str, Any]:
        loader = getattr(self.notifier, "load_targets", None)
        if not callable(loader):
            return {}
        try:
            cfg = loader()
            return cfg if isinstance(cfg, dict) else {}
        except Exception as exc:
            _log.warning("Failed to load notifier targets config: %s", exc)
            return {}

    def _get_inspectors(self) -> tuple[list[dict[str, str]], dict[str, dict[str, str]]]:
        return load_iqc_inspectors(targets_cfg=self._load_targets_safe())

    def _fallback_buyer(self) -> str:
        cfg = self._load_targets_safe()
        return str(cfg.get("exception_fallback_buyer") or DEFAULT_FALLBACK_BUYER).strip()

    def _start_outbox_worker_if_needed(self) -> None:
        if self._outbox_stop.is_set() or not hasattr(self.store, "claim_due_outbox_events"):
            return
        with self._outbox_guard:
            if self._outbox_thread is not None and self._outbox_thread.is_alive():
                self._outbox_wake.set()
                return
            th = threading.Thread(
                target=self._run_outbox_loop,
                daemon=True,
                name="smt-pda-outbox",
            )
            self._outbox_thread = th
            th.start()
        self._outbox_wake.set()

    def start_outbox_worker(self) -> None:
        """Start the single persistent outbox consumer loop (idempotent)."""
        self._outbox_stop.clear()
        self._start_outbox_worker_if_needed()

    def close(self, timeout_s: float = 2.0) -> None:
        """Signal the outbox consumer thread to stop cleanly."""
        self._outbox_stop.set()
        self._outbox_wake.set()
        with self._outbox_guard:
            th = self._outbox_thread
            self._outbox_thread = None
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=timeout_s)

    def _enqueue_outbox(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        dedup_key: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any]:
        if not hasattr(self.store, "enqueue_outbox_event"):
            return {"queued": False, "error": "outbox_unsupported"}
        try:
            res = self.store.enqueue_outbox_event(
                event_type,
                payload,
                dedup_key=dedup_key,
                conn=conn,
            )
            return res
        except Exception as exc:
            _log.exception("Failed to enqueue outbox event %s", event_type)
            return {"queued": False, "error": str(exc)}

    def _dispatch_outbox_event(self, event_type: str, payload: dict[str, Any]) -> tuple[bool, str]:
        """Deliver one outbox event; returns (done, error_message)."""
        try:
            if event_type == "receive_notify":
                fn = getattr(self.notifier, "notify_receive", None)
                if not callable(fn):
                    return True, ""
                res = fn(payload)
            elif event_type == "shortage_check_notify":
                fn = getattr(self.notifier, "notify_shortage_arrival", None)
                if not callable(fn):
                    return True, ""
                sh_info = self.check_item_shortage(str(payload.get("item_no") or ""))
                if not sh_info.get("shortage"):
                    return True, ""
                send_payload = dict(payload)
                send_payload["shortage_gap"] = sh_info.get("total_gap", 0.0)
                send_payload["shortage_rows"] = sh_info.get("row_cnt", 0)
                send_payload["sample_order"] = sh_info.get("sample_order", "")
                for k in ("shortage_orders", "need_dates", "use_months", "workshop_sections", "shortage_components"):
                    if sh_info.get(k):
                        send_payload[k] = sh_info[k]
                res = fn(send_payload)
            elif event_type == "over_po_buyer_notify":
                fn = getattr(self.notifier, "notify_over_po_buyer", None)
                if not callable(fn):
                    return True, ""
                res = fn(payload)
            elif event_type == "exception_notify":
                fn = getattr(self.notifier, "notify_exception", None)
                if not callable(fn):
                    return True, ""
                res = fn(payload)
            elif event_type == "putaway_qty_change_notify":
                fn = getattr(self.notifier, "notify_putaway_qty_change", None)
                if not callable(fn):
                    return True, ""
                res = fn(payload)
            else:
                return True, f"unknown_event_type:{event_type}"
            if isinstance(res, dict):
                if res.get("sent") is True:
                    return True, ""
                if str(res.get("reason") or "") in self._OUTBOX_PERMANENT_SKIPS:
                    return True, ""
                err = str(res.get("error") or res.get("reason") or "send_failed")
                return False, err
            return True, ""
        except Exception as exc:
            return False, str(exc)

    def process_outbox_once(self, limit: int = 10) -> int:
        if not hasattr(self.store, "claim_due_outbox_events"):
            return 0
        claimed = self.store.claim_due_outbox_events(limit=limit, lease_sec=60.0, owner=self._outbox_owner)
        for ev in claimed:
            eid = int(ev["id"])
            ok, err = self._dispatch_outbox_event(str(ev.get("event_type") or ""), ev.get("payload") or {})
            if ok:
                self.store.complete_outbox_event(eid)
            else:
                _log.warning("Outbox event #%d (%s) failed (attempt=%s): %s", eid, ev.get("event_type"), ev.get("attempts"), err)
                self.store.fail_outbox_event(eid, err)
        return len(claimed)

    def _run_outbox_loop(self) -> None:
        while not self._outbox_stop.is_set():
            try:
                processed = self.process_outbox_once(limit=10)
            except Exception:
                _log.exception("Outbox consumer loop error")
                processed = 0
            if processed > 0:
                continue
            self._outbox_wake.wait(timeout=2.0)
            self._outbox_wake.clear()

    @staticmethod
    def _parse_pos_int32(raw: Any) -> int | None:
        s = str(raw if raw is not None else "").strip()
        if not s or not re.fullmatch(r"\d+", s):
            return None
        val = int(s)
        if 1 <= val <= 2147483647:
            return val
        return None

    @staticmethod
    def _parse_qms_sync(raw: Any) -> dict[str, Any] | None:
        if isinstance(raw, dict):
            return dict(raw)
        s = str(raw or "").strip()
        if not s:
            return None
        try:
            data = json.loads(s)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        if "status" not in data:
            if data.get("synced") is True:
                data["status"] = "synced"
            elif data.get("reason") == "inspector_not_in_pilot":
                data["status"] = "skipped"
            elif data:
                data["status"] = "failed"
        return data

    @classmethod
    def _attach_qms_sync(cls, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for r in rows:
            if isinstance(r, dict) and "qms_sync_json" in r and "qms_sync" not in r:
                r["qms_sync"] = cls._parse_qms_sync(r.get("qms_sync_json"))
        return rows

    @staticmethod
    def _probe_dir_with_timeout(path: str, timeout_s: float = 3.0) -> bool:
        out = [False]
        done = threading.Event()

        def _probe() -> None:
            try:
                out[0] = bool(os.path.isdir(path))
            except OSError:
                out[0] = False
            finally:
                done.set()

        th = threading.Thread(target=_probe, daemon=True, name="qms-share-probe")
        th.start()
        done.wait(timeout=timeout_s)
        return out[0]

    def _check_qms_shares_cached(self, ttl_s: float = 60.0) -> dict[str, Any]:
        now_m = time.monotonic()
        with self._qms_share_lock:
            if self._qms_share_cache is not None and (now_m - self._qms_share_cache[0]) < ttl_s:
                return dict(self._qms_share_cache[1])
        tech_dir = os.environ.get("QMS_TECH_TPL_DIR", r"\\Zlgl\技术资料\检验模板")
        cat_dir = os.environ.get("QMS_CAT_TPL_DIR", r"\\ZLGL\N-质量管理\数据列表")
        tech_ok = self._probe_dir_with_timeout(tech_dir, timeout_s=3.0)
        cat_ok = self._probe_dir_with_timeout(cat_dir, timeout_s=3.0)
        info = {
            "ok": bool(tech_ok and cat_ok),
            "tech": bool(tech_ok),
            "category": bool(cat_ok),
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        with self._qms_share_lock:
            self._qms_share_cache = (time.monotonic(), info)
        return dict(info)

    def _resolve_session_file(self, operator_bh: str) -> str:
        """Resolve per-operator ERP session file so xt_rz records the actual PDA operator."""
        bh = re.sub(r"[^A-Za-z0-9_-]", "", (operator_bh or "").strip()).lower()
        db = getattr(self.ops, "db", "newnuvo") or "newnuvo"
        base = (self.session_file or "").strip()
        if not base:
            if not bh or bh in ("mll", "agent001"):
                return ""
            return os.path.join(r"D:\work\sksoft-erp\sessions", f"erp-{bh}-{db}.json")
        if os.path.isdir(base):
            if not bh or bh in ("mll", "agent001"):
                return ""
            return os.path.join(base, f"erp-{bh}-{db}.json")
        m = re.match(r"^erp-([A-Za-z0-9_-]+)-([A-Za-z0-9_-]+)\.json$", os.path.basename(base), re.IGNORECASE)
        if m and bh and bh not in ("mll", "agent001") and m.group(1).lower() != bh:
            return os.path.join(os.path.dirname(base), f"erp-{bh}-{m.group(2)}.json")
        return base

    @contextmanager
    def _flow_lock(self, accept_no: str, record: int):
        """Reference-counted per-flow lock so self._flow_locks never grows unbounded."""
        key = ((accept_no or "").strip(), int(record or 1))
        with self._flow_locks_guard:
            entry = self._flow_locks.get(key)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._flow_locks[key] = entry
            entry[1] += 1
            lk = entry[0]
        lk.acquire()
        try:
            yield lk
        finally:
            lk.release()
            with self._flow_locks_guard:
                cur = self._flow_locks.get(key)
                if cur is entry:
                    cur[1] -= 1
                    if cur[1] <= 0:
                        del self._flow_locks[key]

    def _lock_for(self, accept_no: str, record: int) -> threading.Lock:
        """Legacy helper returning a lock instance (prefer `_flow_lock` context manager)."""
        key = ((accept_no or "").strip(), int(record or 1))
        with self._flow_locks_guard:
            entry = self._flow_locks.get(key)
            if entry is None:
                entry = [threading.Lock(), 1]
                self._flow_locks[key] = entry
            return entry[0]

    def health(self) -> dict[str, Any]:
        ping = self.ops.ping()
        shares = self._check_qms_shares_cached(ttl_s=60.0)
        pending_cnt = 0
        if hasattr(self.store, "count_pending_qms_sync"):
            try:
                pending_cnt = int(self.store.count_pending_qms_sync(erp_mode="commit" if self.commit else "dry_run"))
            except Exception as exc:
                _log.warning("Failed to count pending QMS syncs: %s", exc)
                pending_cnt = 0
        outbox_counts: dict[str, int] = {}
        if hasattr(self.store, "count_outbox_events"):
            try:
                outbox_counts = dict(self.store.count_outbox_events())
            except Exception as exc:
                _log.warning("Failed to count outbox events: %s", exc)
        return {
            "ok": True,
            "mode": "commit" if self.commit else "dry_run",
            "erp_ping": ping,
            "exception_types": EXCEPTION_TYPES,
            "qms_shares_ok": bool(shares.get("ok")),
            "qms_shares": shares,
            "qms_sync_pending_count": pending_cnt,
            "outbox_counts": outbox_counts,
        }

    def operators(self) -> dict[str, Any]:
        return {"ok": True, "operators": self.ops.list_smt_operators()}

    def scan_parse(self, raw_code: str) -> dict[str, Any]:
        parsed = parse_barcode_tokens(raw_code)
        raw = parsed["raw"]
        if not raw:
            return {"ok": False, "error": "条码为空"}

        matched_source = ""
        item: dict[str, Any] | None = None
        learned: dict[str, Any] | None = None

        primary_cands = _dedupe_tokens(list(parsed["candidates"]) or [raw])
        primary_bm_cands = _dedupe_tokens([raw] + primary_cands)
        fallback_cands = list(parsed.get("fallback_candidates") or [])

        # Step 1: exact primary candidates in scan-to-learn barcode_map
        for cand in primary_bm_cands:
            bm = self.store.find_barcode(cand)
            if bm:
                learned = bm
                matched_source = "barcode_map"
                hits = self.ops.lookup_item_by_code(bm["item_no"])
                if hits:
                    item = hits[0]
                else:
                    item = {"item_no": bm["item_no"], "item_name": bm["item_name"], "xhgg": "", "unit": "", "location": ""}
                break

        # Step 2: exact primary candidates in ERP (allow trying all primary fields in multi-field QR)
        erp_candidates: list[dict[str, Any]] = []
        seen_item_nos: set[str] = set()
        if not item:
            for cand in primary_cands:
                hits = self.ops.lookup_item_by_code(cand)
                if len(hits) == 1:
                    item = hits[0]
                    matched_source = hits[0].get("match_source", "erp")
                    break
                if hits:
                    for h in hits:
                        ino = str(h.get("item_no") or "")
                        if ino and ino not in seen_item_nos:
                            seen_item_nos.add(ino)
                            erp_candidates.append(h)

        # Step 3: single-pass DI-stripped fallbacks ONLY when primary candidates found nothing
        if not item and not erp_candidates and fallback_cands:
            for cand in fallback_cands:
                bm = self.store.find_barcode(cand)
                if bm:
                    learned = bm
                    matched_source = "barcode_map_di_stripped"
                    hits = self.ops.lookup_item_by_code(bm["item_no"])
                    if hits:
                        item = hits[0]
                    else:
                        item = {"item_no": bm["item_no"], "item_name": bm["item_name"], "xhgg": "", "unit": "", "location": ""}
                    break

        if not item and not erp_candidates and fallback_cands:
            for cand in fallback_cands:
                raw_hits = self.ops.lookup_item_by_code(cand)
                hits = [h for h in raw_hits if _matches_word_boundary(cand, h)]
                if len(hits) == 1:
                    item = hits[0]
                    base_src = hits[0].get("match_source", "erp")
                    matched_source = f"{base_src}_di_stripped"
                    break
                if hits:
                    for h in hits:
                        ino = str(h.get("item_no") or "")
                        if ino and ino not in seen_item_nos:
                            seen_item_nos.add(ino)
                            erp_candidates.append(h)
                    break

        if item:
            open_pos = self.ops.list_open_smt_pos(item_no=item["item_no"], limit=30)
            prechecks = self.store.find_qms_precheck(item["item_no"], days=14)
            default_qty = parsed["qty"] or (learned["default_qty"] if learned and learned.get("default_qty") else None)
            return {
                "ok": True,
                "status": "matched",
                "matched_source": matched_source,
                "parsed": parsed,
                "item": item,
                "default_qty": default_qty,
                "open_pos": open_pos,
                "qms_precheck": prechecks[:3],
                "learned": learned,
            }

        # Unknown barcode -> return candidate ERP items + recent open POs for 1-tap scan-to-learn
        # Probe at most first primary + first fallback keyword to keep sync latency tight.
        po_probe_cands = _dedupe_tokens(
            ([primary_cands[0]] if primary_cands else [])
            + ([fallback_cands[0]] if fallback_cands else [])
        )
        recent_pos: list[dict[str, Any]] = []
        for cand in po_probe_cands:
            recent_pos = self.ops.list_open_smt_pos(keyword=cand[:12], limit=20)
            if recent_pos:
                break
        if not recent_pos:
            recent_pos = self.ops.list_open_smt_pos(limit=30)
        return {
            "ok": True,
            "status": "unknown",
            "parsed": parsed,
            "erp_candidates": erp_candidates[:10],
            "recent_open_pos": recent_pos,
        }

    def learn_barcode(self, body: dict[str, Any]) -> dict[str, Any]:
        rec = self.store.learn_barcode(
            raw_code=str(body.get("raw_code", "")),
            item_no=str(body.get("item_no", "")),
            item_name=str(body.get("item_name", "")),
            supplier_no=str(body.get("supplier_no", "")),
            supplier_name=str(body.get("supplier_name", "")),
            supplier_part_no=str(body.get("supplier_part_no", "")),
            default_qty=float(body.get("default_qty") or 0),
            code_type=str(body.get("code_type", "supplier_barcode")),
            operator_bh=str(body.get("operator_bh", "")),
        )
        return {"ok": True, "learned": rec}

    def unbind_barcode(self, body: dict[str, Any]) -> dict[str, Any]:
        raw_id = body.get("id")
        barcode_id = int(raw_id) if raw_id not in (None, "") else None
        raw_code = str(body.get("raw_code", "") or body.get("code", "")).strip()
        if barcode_id is None and not raw_code:
            return {"ok": False, "error": "MISSING_BARCODE_ID_OR_CODE"}
        deleted = self.store.delete_barcode(barcode_id=barcode_id, raw_code=raw_code)
        if not deleted:
            return {"ok": False, "error": "BARCODE_NOT_FOUND"}
        self.store.record_audit(
            action="barcode_unbind",
            operator_bh=str(body.get("operator_bh", "") or ""),
            erp_mode="local",
            payload={"id": barcode_id, "raw_code": raw_code},
            result_ok=True,
            result={"deleted": deleted},
        )
        return {"ok": True, "deleted": deleted}

    def _resolve_buyer(
        self,
        body: dict[str, Any],
        res: dict[str, Any] | None = None,
        flow_rec: dict[str, Any] | None = None,
    ) -> str:
        for src in (body or {}, res or {}, flow_rec or {}):
            for k in ("buyer", "stock_man"):
                val = str(src.get(k) or "").strip()
                if val:
                    return val
        resolver = getattr(self.ops, "resolve_buyer", None)
        if not callable(resolver):
            return ""
        stock_no = str(
            (body or {}).get("stock_no")
            or (body or {}).get("po_no")
            or (body or {}).get("followup_po")
            or (res or {}).get("stock_no")
            or (res or {}).get("po_no")
            or (flow_rec or {}).get("stock_no")
            or ""
        ).strip()
        accept_no = str((body or {}).get("accept_no") or (res or {}).get("accept_no") or (flow_rec or {}).get("accept_no") or "").strip()
        record = int((body or {}).get("record") or (res or {}).get("record") or (flow_rec or {}).get("record") or 1)
        item_no = str((body or {}).get("item_no") or (res or {}).get("item_no") or (flow_rec or {}).get("item_no") or "").strip()
        try:
            return str(resolver(stock_no=stock_no, accept_no=accept_no, record=record, item_no=item_no) or "").strip()
        except Exception:
            return ""

    def _lookup_item_name(self, item_no: str) -> str:
        """Read-only fail-open lookup of item_name from jc_itemdata."""
        code = str(item_no or "").strip()
        if not code or not re.fullmatch(r"[A-Za-z0-9._-]+", code):
            return ""
        client = getattr(self.ops, "client", None)
        query_fn = getattr(client, "query_dicts", None)
        if not callable(query_fn):
            return ""
        try:
            lit = "'" + code.replace("'", "''") + "'"
            rows = query_fn(f"SELECT TOP 1 item_name FROM jc_itemdata WHERE item_no = {lit}", max_rows=1)
            if rows and isinstance(rows[0], dict):
                return str(rows[0].get("item_name") or "").strip()
        except Exception:
            return ""
        return ""

    @staticmethod
    def _mrp_usage_detail_sql(lit: str, *, recent_fallback: bool = False) -> str:
        if recent_fallback:
            where = f"m.item_no = {lit} AND m.xqrq >= DATEADD(day, -30, GETDATE())"
            order = "ORDER BY m.xqrq DESC, m.order_no, m.m_item_no, m.id"
        else:
            where = f"ISNULL(m.xqsl, 0) > ISNULL(m.sfsl, 0) AND m.item_no = {lit}"
            order = "ORDER BY m.xqrq, m.order_no, m.m_item_no, m.id"
        return (
            "SELECT TOP 50 "
            "LTRIM(RTRIM(ISNULL(m.order_no, ''))) AS order_no, "
            "LTRIM(RTRIM(ISNULL(m.m_item_no, ''))) AS main_item_no, "
            "LTRIM(RTRIM(ISNULL(mp.item_name, ''))) AS main_item_name, "
            "LTRIM(RTRIM(ISNULL(m.f_item_no, ''))) AS comp_item_no, "
            "LTRIM(RTRIM(ISNULL(p.item_name, ''))) AS comp_item_name, "
            "ISNULL(m.one_sl, 0) AS one_sl, "
            "ISNULL(m.xqsl, 0) - ISNULL(m.sfsl, 0) AS gap_qty, "
            "CONVERT(varchar(10), m.xqrq, 120) AS xqrq "
            "FROM kc_mrp m "
            "LEFT JOIN jc_itemdata p ON p.item_no = m.f_item_no "
            "LEFT JOIN jc_itemdata mp ON mp.item_no = m.m_item_no "
            f"WHERE {where} "
            f"{order}"
        )

    def lookup_item_usage_context(self, item_no: str) -> dict[str, Any]:
        """Read-only fail-open lookup of board components and schedule month/section from kc_mrp."""
        code = str(item_no or "").strip()
        if not code or not re.fullmatch(r"[A-Za-z0-9._-]+", code):
            return {}
        client = getattr(self.ops, "client", None)
        query_fn = getattr(client, "query_dicts", None)
        if not callable(query_fn):
            return {}
        lit = "'" + code.replace("'", "''") + "'"
        try:
            detail_rows = list(query_fn(self._mrp_usage_detail_sql(lit, recent_fallback=False), max_rows=50) or [])
            if not detail_rows:
                detail_rows = list(query_fn(self._mrp_usage_detail_sql(lit, recent_fallback=True), max_rows=50) or [])
            if detail_rows and not any(
                isinstance(dr, dict)
                and ("comp_item_no" in dr or "main_item_no" in dr or "xqrq" in dr)
                for dr in detail_rows
            ):
                return {}
            summary = DingTalkIqcNotifier._summarize_shortage_details(detail_rows)
            summary["usage_checked"] = True
            return summary
        except Exception:
            return {}

    def check_item_shortage(self, item_no: str) -> dict[str, Any]:
        """Read-only ERP shortage check via kc_mrp (010610 canonical formula). Fail-open."""
        code = str(item_no or "").strip()
        if not code or not re.fullmatch(r"[A-Za-z0-9._-]+", code):
            return {"shortage": False, "reason": "invalid_item_no"}
        client = getattr(self.ops, "client", None)
        query_fn = getattr(client, "query_dicts", None)
        if not callable(query_fn):
            return {"shortage": False, "reason": "no_erp_client"}
        lit = "'" + code.replace("'", "''") + "'"
        sql = (
            "SELECT COUNT(*) AS row_cnt, "
            "ISNULL(SUM(ISNULL(m.xqsl,0) - ISNULL(m.sfsl,0)), 0) AS total_gap, "
            "MIN(m.order_no) AS sample_order "
            "FROM kc_mrp m "
            f"WHERE ISNULL(m.xqsl,0) > ISNULL(m.sfsl,0) AND m.item_no = {lit}"
        )
        try:
            rows = query_fn(sql, max_rows=5)
            row = rows[0] if rows else {}
            row_cnt = int(float(row.get("row_cnt") or 0))
            total_gap = float(row.get("total_gap") or 0.0)
            result: dict[str, Any] = {
                "shortage": row_cnt > 0 and total_gap > 0,
                "row_cnt": row_cnt,
                "total_gap": total_gap,
                "sample_order": str(row.get("sample_order") or "").strip(),
            }
            if result["shortage"]:
                detail_sql = self._mrp_usage_detail_sql(lit, recent_fallback=False)
                try:
                    detail_rows = query_fn(detail_sql, max_rows=50)
                    has_detail_keys = any(
                        isinstance(dr, dict)
                        and ("comp_item_no" in dr or "main_item_no" in dr or "xqrq" in dr)
                        for dr in (detail_rows or [])
                    )
                    if has_detail_keys:
                        result.update(DingTalkIqcNotifier._summarize_shortage_details(list(detail_rows)))
                except Exception:
                    pass
            return result
        except Exception as exc:
            return {"shortage": False, "reason": f"query_error: {exc}"}

    def sync_iqc_to_qms(
        self,
        *,
        inspector_id: str,
        item_no: str,
        supplier_name: str,
        client_no: str = "",
        delivery_no: str,
        po_no: str,
        qty: float,
        result: str,
        note: str,
        accept_no: str = "",
        record: int = 1,
    ) -> dict[str, Any]:
        """Fail-open sync of committed PDA IQC decision to legacy QMS draft (审核=0) + TXT."""
        qms_script = os.environ.get("QMS_IQC_WRITE_SCRIPT", r"D:\work\kustom-qms\qms_iqc_write.py")
        pilot_file = os.environ.get("QMS_IQC_PILOT_FILE", r"D:\work\kustom-qms\qms-iqc-pilot.json")
        if not os.path.exists(qms_script) or not os.path.exists(pilot_file):
            return {"synced": False, "status": "failed", "reason": "qms_script_missing", "message": "宿主机缺少 QMS 同步脚本或试点名单"}
        try:
            with open(pilot_file, encoding="utf-8-sig") as fh:
                pilot_cfg = json.load(fh)
            inspectors = pilot_cfg.get("pilot_inspectors") or {}
        except Exception as exc:
            return {"synced": False, "status": "failed", "reason": f"pilot_config_error: {exc}", "message": f"试点名单配置读取失败：{exc}"}
        ins_code_low = str(inspector_id or "").strip().lower()
        ding_uid = ""
        for uid, info in inspectors.items():
            if isinstance(info, dict) and str(info.get("qms_code") or "").strip().lower() == ins_code_low:
                ding_uid = str(uid).strip()
                break
        if not ding_uid:
            return {"synced": False, "status": "skipped", "reason": "inspector_not_in_pilot", "message": "当前检验员未在 QMS 试点名单内"}
        int_qty = max(1, int(round(float(qty or 0))))
        sku = str(item_no or "").strip()
        if not sku:
            return {"synced": False, "status": "failed", "reason": "missing_item_no", "message": "缺少物料编码"}
        raw_delivery = str(delivery_no or "").strip()
        raw_accept = str(accept_no or "").strip()
        rec_no = int(record or 1)
        deliv_int = self._parse_pos_int32(raw_delivery)
        if deliv_int is None:
            deliv_int = self._parse_pos_int32(raw_accept)
        if deliv_int is None:
            return {
                "synced": False,
                "status": "failed",
                "reason": "invalid_delivery_no",
                "raw_delivery_no": raw_delivery,
                "accept_no": raw_accept,
                "message": f"送货单号（{raw_delivery or '空'}）及 ERP 收货单号（{raw_accept or '空'}）均非有效正整数(int32)，已拒绝写入 QMS",
            }
        qms_delivery_no = str(deliv_int)
        audit_note = f"原送货单:{raw_delivery or '-'} · ERP:{raw_accept or '-'}#{rec_no}"
        if str(note or "").strip():
            audit_note = f"{audit_note} · {str(note).strip()}"
        sup_code = str(client_no or "").strip()
        py_exe = sys.executable or "python"
        try:
            lk_cmd = [py_exe, qms_script, "lookup", "--sku", sku, "--qty", str(int_qty)]
            if sup_code:
                lk_cmd.extend(["--supplier-code", sup_code, "--allow-sku-fallback"])
            elif supplier_name:
                lk_cmd.extend(["--supplier", str(supplier_name).strip()])
            lk = subprocess.run(lk_cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=20, check=False)
            if lk.returncode != 0:
                return {"synced": False, "status": "failed", "reason": f"lookup_failed_rc_{lk.returncode}", "message": f"QMS 查询异常 (rc={lk.returncode})"}
            lk_data = json.loads(lk.stdout or "{}")
            if lk_data.get("ok") is not True:
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": "lookup_rejected",
                    "message": str(lk_data.get("error") or "QMS 查询未通过校验"),
                }
            res_status = str(lk_data.get("resolution_status") or "").strip()
            if res_status == "missing_supplier_code":
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": "missing_supplier_code",
                    "erp_supplier_code": sup_code,
                    "message": f"QMS 供应商表未维护 ERP 编码 {sup_code}（{supplier_name or '未知'}），请先补档或加入编码映射表",
                }
            if res_status == "ambiguous_supplier_code":
                cands = [str(x) for x in (lk_data.get("candidates") or lk_data.get("qms_supplier_names") or []) if str(x).strip()]
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": "ambiguous_supplier_code",
                    "erp_supplier_code": sup_code,
                    "candidates": cands,
                    "message": f"QMS 供应商编码 {sup_code} 对应多个名称（{'、'.join(cands) or '未知'}），请先在映射表中指定 qms_name",
                }
            if res_status == "missing_item_record":
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": "missing_item_record",
                    "erp_supplier_code": sup_code,
                    "message": f"QMS 商品表未建档案：{sku}（供应商编码 {sup_code}）",
                }
            if res_status == "share_unreachable":
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": "share_unreachable",
                    "message": r"\\Zlgl 检验模板共享目录暂时不可达，请检查网络或共享凭据",
                }
            if res_status == "missing_template":
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": "no_template",
                    "message": f"物料 {sku} 在 QMS 中无对应检验模板（且分类为空或无分类模板），请先在质量客户端维护模板",
                }
            if res_status == "item_disabled":
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": "item_disabled",
                    "erp_supplier_code": sup_code,
                    "message": f"QMS 商品档案已停用：{sku}（供应商编码 {sup_code}），已拒绝自动写入",
                }
            if res_status == "ambiguous_item_record":
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": "multiple_templates",
                    "message": f"物料 {sku}（编码 {sup_code}）命中多条 QMS 商品档案，为防写错已拒绝自动写入",
                }
            if sup_code and res_status not in ("ok", "resolved_sku_fallback"):
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": res_status or "invalid_lookup_status",
                    "erp_supplier_code": sup_code,
                    "message": f"QMS 查询返回未允许状态：{res_status or '空'}，已拒绝自动写入",
                }
            fallback_used = res_status == "resolved_sku_fallback"
            resolved_sup = ""
            if fallback_used:
                resolved_sup = str(lk_data.get("resolved_qms_supplier") or "").replace("\r", "").replace("\n", "").strip()
                if not resolved_sup:
                    return {
                        "synced": False,
                        "status": "failed",
                        "reason": "missing_item_record",
                        "erp_supplier_code": sup_code,
                        "message": f"QMS 商品表未建档案：{sku}（供应商编码 {sup_code}，且未返回规范供应商名）",
                    }
                raw_items = lk_data.get("items") or []
                if len(raw_items) != 1:
                    return {
                        "synced": False,
                        "status": "failed",
                        "reason": "multiple_templates",
                        "message": f"物料 {sku} 跨供应商回退未返回唯一候选档案，已拒绝自动写入",
                    }

            candidates = [
                it for it in (lk_data.get("items") or [])
                if isinstance(it, dict) and not it.get("disabled") and it.get("template_found") is True
            ]
            if len(candidates) != 1:
                reason = "no_template" if not candidates else "multiple_templates"
                msg = (
                    f"物料 {sku} 未找到唯一可用的 QMS 检验模板"
                    if not candidates
                    else f"物料 {sku} 命中多条 QMS 模板，为防写错已拒绝自动写入"
                )
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": reason,
                    "message": msg,
                    "candidate_count": len(candidates),
                }
            if fallback_used and str(candidates[0].get("sku") or "").strip().lower() != sku.lower():
                return {
                    "synced": False,
                    "status": "failed",
                    "reason": "multiple_templates",
                    "message": f"物料 {sku} 跨供应商回退返回 SKU 不一致（{candidates[0].get('sku') or '空'}），已拒绝自动写入",
                }
            item_id = int(candidates[0]["item_id"])
            res_cn = "合格" if result == "pass" else "不合格"
            eff_note = f"{audit_note} · 跨供应商模板复用({resolved_sup})" if (fallback_used and resolved_sup) else audit_note
            cr_cmd = [
                py_exe, qms_script, "create",
                "--inspector-ding-id", ding_uid,
                "--item-id", str(item_id),
                "--delivery-no", qms_delivery_no,
                "--po-no", str(po_no or "0000").strip() or "0000",
                "--qty", str(int_qty),
                "--result", res_cn,
                "--defect-desc", str(note or "").strip() if result != "pass" else "",
                "--commit",
                "--note", eff_note,
            ]
            if fallback_used and resolved_sup:
                cr_cmd.extend([f"--supplier={resolved_sup}", "--allow-supplier-override"])
            cr = subprocess.run(cr_cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=False)
            if cr.returncode != 0:
                err_txt = (cr.stderr or cr.stdout)[:240]
                return {"synced": False, "status": "failed", "reason": f"create_failed_rc_{cr.returncode}", "message": f"QMS 草稿写入失败：{err_txt}", "stderr": err_txt}
            cr_data = json.loads(cr.stdout or "{}")
            ok_flag = bool(cr_data.get("ok"))
            base_msg = f"已生成 QMS 未审核草稿 {cr_data.get('record_key') or cr_data.get('seq_no') or item_id}"
            if ok_flag and fallback_used and resolved_sup:
                base_msg = f"{base_msg}（跨供应商模板复用，供应商已写 {resolved_sup}）"
            ret: dict[str, Any] = {
                "synced": ok_flag,
                "status": "synced" if ok_flag else "failed",
                "reason": "" if ok_flag else str(cr_data.get("error") or "create_rejected"),
                "message": base_msg if ok_flag else str(cr_data.get("error") or "QMS 拒绝写入"),
                "item_id": item_id,
                "result": res_cn,
                "qms_delivery_no": qms_delivery_no,
                "supplier_fallback_used": fallback_used,
                "qms_response": cr_data,
            }
            if fallback_used and resolved_sup:
                ret["qms_supplier"] = resolved_sup
            return ret
        except Exception as exc:
            return {"synced": False, "status": "failed", "reason": f"sync_exception: {exc}", "message": f"QMS 同步异常：{exc}"}

    def _start_qms_sync_async(
        self,
        *,
        accept_no: str,
        record: int,
        erp_mode: str,
        inspector_id: str,
        item_no: str,
        supplier_name: str,
        client_no: str,
        delivery_no: str,
        po_no: str,
        qty: float,
        result: str,
        note: str,
    ) -> dict[str, Any]:
        """Persist leased `pending` state and run QMS draft sync in a background daemon thread.
        Caller must hold `self._flow_lock(accept_no, record)`.
        """
        started_epoch = time.time()
        started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        attempt_id = uuid.uuid4().hex[:12]
        lease_expires_at = started_epoch + QMS_SYNC_LEASE_SEC
        pending_state: dict[str, Any] = {
            "status": "pending",
            "synced": False,
            "reason": "pending",
            "message": "正在后台同步 QMS 草稿…",
            "inspector_id": str(inspector_id or "").strip(),
            "attempt_id": attempt_id,
            "started_at": started_at,
            "started_at_epoch": started_epoch,
            "lease_expires_at": lease_expires_at,
        }
        if hasattr(self.store, "update_iqc_flow_qms_sync"):
            self.store.update_iqc_flow_qms_sync(accept_no, record, erp_mode, pending_state)

        def _worker() -> None:
            try:
                res = self.sync_iqc_to_qms(
                    inspector_id=inspector_id,
                    item_no=item_no,
                    supplier_name=supplier_name,
                    client_no=client_no,
                    delivery_no=delivery_no,
                    po_no=po_no,
                    qty=qty,
                    result=result,
                    note=note,
                    accept_no=accept_no,
                    record=record,
                )
                out = dict(res or {})
                if out.get("synced") is True:
                    out["status"] = "synced"
                elif out.get("status") not in ("skipped", "failed"):
                    out["status"] = "skipped" if out.get("reason") == "inspector_not_in_pilot" else "failed"
            except Exception as exc:
                _log.exception("Background QMS sync failed for %s#%s (attempt=%s)", accept_no, record, attempt_id)
                out = {
                    "synced": False,
                    "status": "failed",
                    "reason": f"sync_exception: {exc}",
                    "message": f"QMS 后台同步异常：{exc}",
                }
            out.setdefault("inspector_id", str(inspector_id or "").strip())
            out["attempt_id"] = attempt_id
            out["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            if hasattr(self.store, "update_iqc_flow_qms_sync_if_attempt"):
                try:
                    wrote = self.store.update_iqc_flow_qms_sync_if_attempt(accept_no, record, erp_mode, attempt_id, out)
                    if not wrote:
                        _log.warning("QMS sync result dropped for %s#%s (attempt=%s superseded)", accept_no, record, attempt_id)
                except Exception:
                    _log.exception("CRITICAL: Failed to persist QMS sync result for %s#%s (attempt=%s)", accept_no, record, attempt_id)
            elif hasattr(self.store, "update_iqc_flow_qms_sync"):
                try:
                    self.store.update_iqc_flow_qms_sync(accept_no, record, erp_mode, out)
                except Exception:
                    _log.exception("CRITICAL: Failed to persist QMS sync result for %s#%s (attempt=%s)", accept_no, record, attempt_id)

        th = threading.Thread(
            target=_worker,
            daemon=True,
            name=f"qms-sync-{accept_no}-{record}-{attempt_id[:6]}",
        )
        th.start()
        return pending_state

    def retry_iqc_qms(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Idempotently retry QMS draft sync for an already-judged commit IQC row."""
        flow_id = body.get("id")
        if flow_id is not None and str(flow_id).strip() != "":
            try:
                row = self.store.get_iqc_flow_by_id(int(flow_id)) if hasattr(self.store, "get_iqc_flow_by_id") else None
            except (TypeError, ValueError):
                return 400, {"ok": False, "code": "invalid_id", "message": "无效的记录 id"}
            if not row:
                return 404, {"ok": False, "code": "not_found", "message": "未找到对应的检验记录"}
            accept_no = str(row.get("accept_no") or "").strip()
            record = int(row.get("record") or 1)
            erp_mode = str(row.get("erp_mode") or "commit").strip()
        else:
            accept_no = str(body.get("accept_no") or "").strip()
            try:
                record = int(body.get("record") or 1)
            except (TypeError, ValueError):
                return 400, {"ok": False, "code": "invalid_record", "message": "无效的行号 record"}
            if not accept_no:
                return 400, {"ok": False, "code": "missing_target", "message": "请提供 accept_no/record 或 id"}
            erp_mode = str(body.get("erp_mode") or ("commit" if self.commit else "dry_run")).strip()

        with self._flow_lock(accept_no, record):
            if hasattr(self.store, "reclaim_stale_qms_pending"):
                try:
                    self.store.reclaim_stale_qms_pending(default_lease_sec=QMS_SYNC_LEASE_SEC, erp_mode=erp_mode)
                except Exception as exc:
                    _log.warning("Failed to reclaim stale QMS pending before retry: %s", exc)
            row = self.store.get_iqc_flow(accept_no, record=record, erp_mode=erp_mode)
            if not row:
                return 404, {"ok": False, "code": "not_found", "message": f"未找到检验记录 {accept_no}#{record}"}
            if row.get("erp_mode") != "commit":
                return 400, {"ok": False, "code": "dry_run_row", "message": "演练记录不写入 QMS"}
            qc_res = str(row.get("qc_result") or "").strip().lower()
            if qc_res not in ("pass", "reject"):
                return 400, {"ok": False, "code": "not_judged", "message": "该记录尚未完成 IQC 判定"}
            cur = self._parse_qms_sync(row.get("qms_sync_json"))
            if cur and (cur.get("synced") is True or cur.get("status") == "synced"):
                return 409, {
                    "ok": False,
                    "code": "already_synced",
                    "message": "该记录已生成 QMS 草稿，已拒绝重复写入",
                    "qms_sync": cur,
                }
            if cur and cur.get("status") == "pending":
                return 409, {
                    "ok": False,
                    "code": "sync_pending",
                    "message": "该记录正在后台同步 QMS，请稍候刷新",
                    "qms_sync": cur,
                }
            raw_ins = str(
                body.get("inspector_id")
                or body.get("inspector")
                or (cur.get("inspector_id") if cur else "")
                or row.get("qc_inspector")
                or ""
            ).strip()
            _, ins_by_key = self._get_inspectors()
            ins = ins_by_key.get(raw_ins) or ins_by_key.get(raw_ins.lower())
            inspector_id = ins["id"] if ins else raw_ins
            pending = self._start_qms_sync_async(
                accept_no=accept_no,
                record=record,
                erp_mode=erp_mode,
                inspector_id=inspector_id,
                item_no=str(row.get("item_no") or ""),
                supplier_name=str(row.get("supplier_name") or ""),
                client_no=str(row.get("client_no") or ""),
                delivery_no=str(row.get("delivery_no") or ""),
                po_no=str(row.get("stock_no") or ""),
                qty=float(row.get("qty") or 0),
                result=qc_res,
                note=str(row.get("qc_note") or ""),
            )
            return 200, {
                "ok": True,
                "accept_no": accept_no,
                "record": record,
                "qms_sync": pending,
            }

    def _handle_over_po_block(
        self,
        exc: SmtOpsError,
        *,
        stage: str,
        operator_bh: str,
        delivery_no: str = "",
        accept_no: str = "",
        flow_rec: dict[str, Any] | None = None,
        mode: str = "commit",
    ) -> dict[str, Any]:
        """Auto-log over-PO block into smt_exceptions and persist alerts in outbox_events atomically."""
        err = exc.to_dict()
        d = exc.detail or {}
        src = flow_rec or {}
        po_no = str(d.get("po_no") or src.get("stock_no") or "").strip()
        po_xh = int(d.get("po_xh") or src.get("stock_xh") or 0)
        item_no = str(d.get("item_no") or src.get("item_no") or "").strip()
        item_name = str(d.get("item_name") or src.get("item_name") or "").strip()
        supplier_name = str(d.get("supplier_name") or src.get("supplier_name") or "").strip()
        acc = str(d.get("accept_no") or accept_no or src.get("accept_no") or "").strip()
        deliv = str(d.get("delivery_no") or delivery_no or src.get("delivery_no") or "").strip()
        buyer = str(d.get("buyer") or "").strip()
        try:
            max_allowed = float(d.get("max_allowed") if d.get("max_allowed") is not None else d.get("remaining_qty") or 0.0)
        except (TypeError, ValueError):
            max_allowed = 0.0
        try:
            requested_qty = float(d.get("requested_qty") if d.get("requested_qty") is not None else d.get("qty") or 0.0)
        except (TypeError, ValueError):
            requested_qty = 0.0
        detail_txt = f"[超订单余量拦截·{stage}] {exc.message}"
        dedup_key = f"over_po:{stage}:{po_no}:{po_xh}:{acc or deliv}:{requested_qty:g}"
        fb_buyer = self._fallback_buyer()
        outbox_ids: list[int] = []
        enqueue_errors: list[str] = []
        with self.store.transaction() as conn:
            ex_rec = self.store.create_exception(
                ex_type="short_over",
                detail=detail_txt,
                operator_bh=operator_bh,
                item_no=item_no,
                item_name=item_name,
                po_no=f"{po_no}#{po_xh}" if po_no and po_xh else po_no,
                accept_no=acc,
                delivery_no=deliv,
                supplier_name=supplier_name,
                buyer=buyer,
                expected_qty=max_allowed,
                actual_qty=requested_qty,
                dedup_key=dedup_key,
                conn=conn,
            )
            ex_id = ex_rec.get("id")
            payload = {
                "mode": mode,
                "stage": stage,
                "exception_id": ex_id,
                "ex_type": "short_over",
                "po_no": po_no,
                "po_xh": po_xh,
                "item_no": item_no,
                "item_name": item_name,
                "supplier_name": supplier_name,
                "accept_no": acc,
                "delivery_no": deliv,
                "buyer": buyer,
                "expected_qty": max_allowed,
                "actual_qty": requested_qty,
                "max_allowed": max_allowed,
                "requested_qty": requested_qty,
                "detail": detail_txt,
                "operator_bh": operator_bh,
            }
            if callable(getattr(self.notifier, "notify_over_po_buyer", None)):
                ob1 = self._enqueue_outbox("over_po_buyer_notify", payload, dedup_key=f"ob:over_po_buyer:{dedup_key}", conn=conn)
                if ob1.get("queued") and ob1.get("id") is not None:
                    outbox_ids.append(int(ob1["id"]))
                elif ob1.get("error"):
                    enqueue_errors.append(str(ob1["error"]))
            if callable(getattr(self.notifier, "notify_exception", None)):
                ob2 = self._enqueue_outbox("exception_notify", payload, dedup_key=f"ob:over_po_ex:{dedup_key}", conn=conn)
                if ob2.get("queued") and ob2.get("id") is not None:
                    outbox_ids.append(int(ob2["id"]))
                elif ob2.get("error"):
                    enqueue_errors.append(str(ob2["error"]))
        if outbox_ids:
            self._start_outbox_worker_if_needed()
        err["exception_id"] = ex_id
        err["notified_buyer"] = buyer or fb_buyer
        err["notify_queued"] = bool(outbox_ids) and not enqueue_errors
        err["outbox_ids"] = outbox_ids
        if enqueue_errors:
            err["notify_enqueue_errors"] = enqueue_errors
        return err

    def receive(self, body: dict[str, Any]) -> dict[str, Any]:
        tx_id = str(body.get("client_tx_id", "")).strip()
        if tx_id:
            prev = self.store.get_tx(tx_id)
            if prev:
                return _replay_or_corrupt(prev["result_json"])

        operator_bh = str(body.get("operator_bh", "")).strip()
        stock_no = str(body.get("stock_no", "")).strip()
        stock_xh = int(body.get("stock_xh") or 0)
        qty = float(body.get("qty") or 0)
        delivery_no = str(body.get("delivery_no", "")).strip()
        note = str(body.get("note", "")).strip()
        # Only allow server-side commit when server started with --commit
        do_commit = self.commit and bool(body.get("commit", True))

        try:
            res = self.ops.accept_new(
                po_no=stock_no,
                po_xh=stock_xh,
                qty=qty,
                delivery_no=delivery_no,
                operator_bh=operator_bh,
                note=note or f"PDA扫码收货:{delivery_no}",
                commit=do_commit,
                session_file=self._resolve_session_file(operator_bh),
            )
            mode = res.get("mode", "dry_run")
            item_no_val = str(res.get("item_no") or body.get("item_no") or "")
            item_name_val = str(res.get("item_name") or body.get("item_name") or "")
            item_spec_val = str(res.get("item_spec") or body.get("item_spec") or "")
            supplier_val = str(res.get("supplier_name") or body.get("supplier_name") or "")
            client_no_val = str(res.get("client_no") or (res.get("smt_payload") or {}).get("client_no") or body.get("client_no") or "").strip()
            buyer = self._resolve_buyer(body, res=res)
            if buyer:
                res["stock_man"] = buyer
            auto_ex_rec = None
            shortage_notify: dict[str, Any] | None = None
            outbox_ids: list[int] = []
            with self.store.transaction() as conn:
                flow_acc = res.get("accept_no", "")
                if mode != "commit":
                    flow_acc = self.store.next_drill_accept_no(conn=conn)
                    res["drill_accept_no"] = flow_acc
                if body.get("log_short_over") and body.get("expected_qty"):
                    auto_ex_rec = self.store.create_exception(
                        ex_type="short_over",
                        item_no=item_no_val,
                        item_name=item_name_val,
                        po_no=stock_no,
                        accept_no=res.get("accept_no", ""),
                        delivery_no=delivery_no,
                        supplier_name=supplier_val,
                        buyer=buyer,
                        expected_qty=float(body.get("expected_qty") or 0),
                        actual_qty=qty,
                        detail=f"收货差异: 应到{body.get('expected_qty')}, 实收{qty}",
                        operator_bh=operator_bh,
                        conn=conn,
                    )
                flow_rec = self.store.upsert_iqc_flow_receive(
                    accept_no=flow_acc,
                    record=int(res.get("record") or 1),
                    item_no=item_no_val,
                    item_name=item_name_val,
                    item_spec=item_spec_val,
                    supplier_name=supplier_val,
                    client_no=client_no_val,
                    stock_no=stock_no,
                    stock_xh=stock_xh,
                    delivery_no=delivery_no,
                    qty=qty,
                    location=str(res.get("location") or body.get("location") or ""),
                    erp_mode=mode,
                    received_by=operator_bh,
                    conn=conn,
                )
                if not buyer and flow_rec:
                    buyer = str(flow_rec.get("stock_man") or "").strip()
                sh_notify_fn = getattr(self.notifier, "notify_shortage_arrival", None)
                if mode == "commit" and item_no_val and callable(sh_notify_fn) and bool(body.get("notify_dingtalk", True)):
                    ob_sh = self._enqueue_outbox(
                        "shortage_check_notify",
                        {
                            "mode": mode,
                            "item_no": item_no_val,
                            "item_name": item_name_val,
                            "item_spec": item_spec_val,
                            "qty": qty,
                            "delivery_no": delivery_no,
                            "accept_no": flow_acc,
                            "record": int(res.get("record") or 1),
                            "supplier_name": supplier_val,
                            "buyer": buyer,
                        },
                        dedup_key=f"ob:recv_sh:{flow_acc}:{int(res.get('record') or 1)}",
                        conn=conn,
                    )
                    shortage_notify = ob_sh
                    if ob_sh.get("queued") and ob_sh.get("id") is not None:
                        outbox_ids.append(int(ob_sh["id"]))
                res["shortage_notify"] = shortage_notify
                if auto_ex_rec is not None:
                    res["auto_exception_id"] = auto_ex_rec.get("id")
                self.store.record_audit("receive", operator_bh, mode, body, True, res, client_tx_id=tx_id, conn=conn)
            if outbox_ids:
                self._start_outbox_worker_if_needed()

            recv_notify: dict[str, Any] | None = None
            notify_fn = getattr(self.notifier, "notify_receive", None)
            if callable(notify_fn) and bool(body.get("notify_dingtalk", True)):
                try:
                    recv_notify = notify_fn({
                        "mode": mode,
                        "operator": str(res.get("operator_name") or operator_bh),
                        "accept_no": flow_acc,
                        "record": int(res.get("record") or 1),
                        "stock_no": stock_no,
                        "stock_xh": stock_xh,
                        "buyer": buyer,
                        "item_no": item_no_val,
                        "item_name": item_name_val,
                        "item_spec": item_spec_val,
                        "supplier_name": supplier_val,
                        "delivery_no": delivery_no,
                        "qty": qty,
                    })
                except Exception as exc:
                    recv_notify = {"sent": False, "error": str(exc)}
            res["dingtalk_notify"] = recv_notify
            if auto_ex_rec and mode == "commit":
                ex_notify_fn = getattr(self.notifier, "notify_exception", None)
                if callable(ex_notify_fn) and bool(body.get("notify_dingtalk", True)):
                    try:
                        res["exception_notify"] = ex_notify_fn({
                            "mode": mode,
                            "ex_type": "short_over",
                            "item_no": item_no_val,
                            "item_name": item_name_val,
                            "po_no": stock_no,
                            "delivery_no": delivery_no,
                            "supplier_name": supplier_val,
                            "buyer": buyer,
                            "expected_qty": float(body.get("expected_qty") or 0),
                            "actual_qty": qty,
                            "detail": auto_ex_rec.get("detail", ""),
                            "operator_bh": operator_bh,
                        })
                    except Exception as exc:
                        res["exception_notify"] = {"sent": False, "error": str(exc)}
            if tx_id and hasattr(self.store, "update_audit_result"):
                try:
                    self.store.update_audit_result(tx_id, res)
                except Exception as exc:
                    _log.warning("Failed to update receive audit result for %s: %s", tx_id, exc)
            return {"ok": True, "result": res}
        except SmtOpsError as exc:
            if exc.code in ("over_delivery_blocked", "over_po_qty_blocked"):
                err = self._handle_over_po_block(
                    exc,
                    stage="收货",
                    operator_bh=operator_bh,
                    delivery_no=delivery_no,
                    mode="commit" if do_commit else "dry_run",
                )
            else:
                err = exc.to_dict()
            self.store.record_audit(
                "receive",
                operator_bh,
                "error",
                body,
                False,
                err,
                client_tx_id=tx_id if exc.code in ("DUPLICATE", "duplicate_delivery_scan") else None,
            )
            return err

    def receive_batch(self, body: dict[str, Any]) -> dict[str, Any]:
        """Receive multiple PO lines of the same supplier & delivery note under ONE accept_no."""
        tx_id = str(body.get("client_tx_id", "")).strip()
        if tx_id:
            prev = self.store.get_tx(tx_id)
            if prev:
                return _replay_or_corrupt(prev["result_json"])

        operator_bh = str(body.get("operator_bh", "")).strip()
        delivery_no = str(body.get("delivery_no", "")).strip()
        items = body.get("items") or []
        note = str(body.get("note", "")).strip()
        allow_over = bool(body.get("allow_over", False))
        do_commit = self.commit and bool(body.get("commit", True))

        try:
            res = self.ops.accept_batch(
                items=items,
                delivery_no=delivery_no,
                operator_bh=operator_bh,
                remark=str(body.get("remark") or ""),
                allow_over=allow_over,
                note=note or f"PDA批量收货:{delivery_no}",
                commit=do_commit,
                session_file=self._resolve_session_file(operator_bh),
            )
            mode = res.get("mode", "dry_run")
            client_no_val = str(res.get("client_no") or "").strip()
            line_results: list[dict[str, Any]] = []
            notify_enabled = bool(body.get("notify_dingtalk", True))
            notify_fn = getattr(self.notifier, "notify_receive", None)
            sh_notify_fn = getattr(self.notifier, "notify_shortage_arrival", None)
            outbox_ids: list[int] = []
            enqueue_errors: list[str] = []
            # Resolve buyer names before opening SQLite write transaction so ERP pipe reads never hold a DB lock.
            buyers_by_rec: dict[int, str] = {}
            for rec in (res.get("records") or []):
                rec_no = int(rec.get("record") or 1)
                buyers_by_rec[rec_no] = self._resolve_buyer({}, res=rec)
            with self.store.transaction() as conn:
                flow_acc = res.get("accept_no", "")
                if mode != "commit":
                    flow_acc = self.store.next_drill_accept_no(conn=conn)
                    res["drill_accept_no"] = flow_acc
                for rec in (res.get("records") or []):
                    rec_no = int(rec.get("record") or 1)
                    item_no_val = str(rec.get("item_no") or "")
                    item_name_val = str(rec.get("item_name") or "")
                    item_spec_val = str(rec.get("item_spec") or "")
                    supplier_val = str(rec.get("supplier_name") or res.get("supplier_name") or "")
                    qty_val = float(rec.get("qty") or 0)
                    reel_cnt_val = int(rec.get("reel_count") or 1)
                    stock_no = str(rec.get("stock_no") or "")
                    stock_xh = int(rec.get("stock_xh") or 0)
                    self.store.upsert_iqc_flow_receive(
                        accept_no=flow_acc,
                        record=rec_no,
                        item_no=item_no_val,
                        item_name=item_name_val,
                        item_spec=item_spec_val,
                        client_no=client_no_val,
                        supplier_name=supplier_val,
                        stock_no=stock_no,
                        stock_xh=stock_xh,
                        delivery_no=delivery_no,
                        qty=qty_val,
                        location="",
                        erp_mode=mode,
                        received_by=operator_bh,
                        conn=conn,
                    )
                    buyer = buyers_by_rec.get(rec_no, "")
                    base_payload = {
                        "mode": mode,
                        "operator": operator_bh,
                        "accept_no": flow_acc,
                        "record": rec_no,
                        "stock_no": stock_no,
                        "stock_xh": stock_xh,
                        "buyer": buyer,
                        "item_no": item_no_val,
                        "item_name": item_name_val,
                        "item_spec": item_spec_val,
                        "supplier_name": supplier_val,
                        "delivery_no": delivery_no,
                        "qty": qty_val,
                    }
                    recv_ob: dict[str, Any] | None = None
                    if callable(notify_fn) and notify_enabled:
                        recv_ob = self._enqueue_outbox(
                            "receive_notify",
                            base_payload,
                            dedup_key=f"ob:batch_recv:{flow_acc}:{rec_no}",
                            conn=conn,
                        )
                        if recv_ob.get("queued") and recv_ob.get("id") is not None:
                            outbox_ids.append(int(recv_ob["id"]))
                        elif recv_ob.get("error"):
                            enqueue_errors.append(str(recv_ob["error"]))
                    sh_ob: dict[str, Any] | None = None
                    if mode == "commit" and item_no_val and callable(sh_notify_fn) and notify_enabled:
                        sh_ob = self._enqueue_outbox(
                            "shortage_check_notify",
                            base_payload,
                            dedup_key=f"ob:batch_sh:{flow_acc}:{rec_no}",
                            conn=conn,
                        )
                        if sh_ob.get("queued") and sh_ob.get("id") is not None:
                            outbox_ids.append(int(sh_ob["id"]))
                        elif sh_ob.get("error"):
                            enqueue_errors.append(str(sh_ob["error"]))
                    line_results.append({
                        "record": rec_no,
                        "stock_no": stock_no,
                        "stock_xh": stock_xh,
                        "item_no": item_no_val,
                        "qty": qty_val,
                        "reel_count": reel_cnt_val,
                        "remaining_after": rec.get("remaining_after"),
                        "dingtalk_notify": ({"queued": True} if recv_ob.get("queued") else recv_ob) if recv_ob else None,
                        "shortage_check": ({"queued": True} if sh_ob.get("queued") else sh_ob) if sh_ob else None,
                        "shortage_notify": ({"queued": True} if sh_ob.get("queued") else sh_ob) if sh_ob else None,
                    })
                res["line_results"] = line_results
                res["notify_queued"] = bool(outbox_ids) and not enqueue_errors
                res["outbox_ids"] = outbox_ids
                if enqueue_errors:
                    res["notify_enqueue_errors"] = enqueue_errors
                self.store.record_audit("receive_batch", operator_bh, mode, body, True, res, client_tx_id=tx_id, conn=conn)
            if outbox_ids:
                self._start_outbox_worker_if_needed()
            return {"ok": True, "result": res}
        except SmtOpsError as exc:
            if exc.code in ("over_delivery_blocked", "over_po_qty_blocked"):
                err = self._handle_over_po_block(
                    exc,
                    stage="批量收货",
                    operator_bh=operator_bh,
                    delivery_no=delivery_no,
                    mode="commit" if do_commit else "dry_run",
                )
            else:
                err = exc.to_dict()
            self.store.record_audit(
                "receive_batch",
                operator_bh,
                "error",
                body,
                False,
                err,
                client_tx_id=tx_id if exc.code in ("DUPLICATE", "duplicate_delivery_scan") else None,
            )
            return err

    def putaway(self, body: dict[str, Any]) -> dict[str, Any]:
        tx_id = str(body.get("client_tx_id", "")).strip()
        if tx_id:
            prev = self.store.get_tx(tx_id)
            if prev:
                return _replay_or_corrupt(prev["result_json"])

        operator_bh = str(body.get("operator_bh", "")).strip()
        accept_no = str(body.get("accept_no", "")).strip()
        record = int(body.get("record") or 0)
        rec_key = record or 1
        location = str(body.get("location", "")).strip()
        qty = float(body["qty"]) if body.get("qty") not in (None, "") else None
        qty_mode = str(body.get("qty_mode") or "exact").strip().lower() or "exact"
        qty_reason = str(body.get("qty_reason") or "").strip()
        delivery_no = str(body.get("delivery_no", "")).strip()
        do_commit = self.commit and bool(body.get("commit", True))

        with self._flow_lock(accept_no, rec_key):
            if tx_id:
                prev = self.store.get_tx(tx_id)
                if prev:
                    return _replay_or_corrupt(prev["result_json"])

            is_drill = not do_commit and accept_no.startswith("DRILL-")
            flow_rec = self.store.get_iqc_flow(accept_no, record=rec_key, erp_mode="dry_run" if is_drill else "commit")
            if flow_rec is None and not do_commit and not is_drill:
                flow_rec = self.store.get_iqc_flow(accept_no, record=rec_key, erp_mode="dry_run")
            if flow_rec and flow_rec.get("qc_result") == "reject":
                err = {
                    "ok": False,
                    "code": "iqc_rejected",
                    "error": f"收货行 {accept_no}#{rec_key} IQC 判定不合格，禁止上架入库！请由仓库与采购人工确认回用或退货",
                }
                self.store.record_audit("putaway", operator_bh, "error", body, False, err)
                return err

            if is_drill:
                if not flow_rec or flow_rec.get("qc_result") != "pass":
                    err = {
                        "ok": False,
                        "code": "iqc_not_passed",
                        "error": f"演练收货行 {accept_no}#{rec_key} 尚未经 IQC 合格放行，禁止上架入库",
                    }
                    self.store.record_audit("putaway", operator_bh, "error", body, False, err)
                    return err
                orig_drill_qty = float(flow_rec.get("qty") or 0.0)
                split_rem = round(max(0.0, orig_drill_qty - float(qty or orig_drill_qty)), 4) if qty_mode == "split" and qty is not None else 0.0
                res = {
                    "ok": True,
                    "mode": "dry_run",
                    "rkd_id": f"DRILL-1001-{accept_no.split('-')[-1]}",
                    "plan_no": accept_no,
                    "plan_xh": rec_key,
                    "location": location,
                    "qty": qty if qty is not None else orig_drill_qty,
                    "orig_amount": orig_drill_qty,
                    "qty_mode": qty_mode,
                    "qty_reason": qty_reason,
                    "split_remainder": split_rem,
                    "split_record": None,
                }
                with self.store.transaction() as conn:
                    self.store.mark_iqc_flow_completed(accept_no, record=rec_key, erp_mode="dry_run", require_pass=True, conn=conn)
                    self.store.record_audit("putaway", operator_bh, "dry_run", body, True, res, client_tx_id=tx_id, conn=conn)
                return {"ok": True, "result": res}

            local_iqc_pass = bool(flow_rec and flow_rec.get("qc_result") == "pass")
            putaway_kwargs: dict[str, Any] = {
                "accept_no": accept_no,
                "records": [record],
                "location_map": {record: location},
                "operator_bh": operator_bh,
                "dj_no": delivery_no,
                "commit": do_commit,
                "note": f"PDA扫码上架:{accept_no}#{record}@{location}",
                "session_file": self._resolve_session_file(operator_bh),
            }
            if qty is not None or qty_mode != "exact" or qty_reason:
                putaway_kwargs["qty_mode"] = qty_mode
                putaway_kwargs["qty_reason"] = qty_reason
                if qty is not None:
                    putaway_kwargs["qty_map"] = {record: qty}
            if local_iqc_pass and flow_rec:
                putaway_kwargs["allow_local_iqc_pass"] = True
                putaway_kwargs["iqc_inspector"] = str(flow_rec.get("qc_inspector") or "")
                putaway_kwargs["iqc_note"] = str(flow_rec.get("qc_note") or "")

            try:
                res = self.ops.accept_to_1001(**putaway_kwargs)
                erp_mode = res.get("mode", "dry_run")
                split_rec = res.get("split_record")
                split_rem = float(res.get("split_remainder") or 0.0)
                qty_ob_id: int | None = None
                with self.store.transaction() as conn:
                    self.store.mark_iqc_flow_completed(
                        accept_no,
                        record=rec_key,
                        erp_mode=erp_mode,
                        require_pass=local_iqc_pass,
                        conn=conn,
                    )
                    if erp_mode == "commit" and split_rec and split_rem > 0:
                        src = flow_rec or {}
                        self.store.upsert_iqc_flow_receive(
                            accept_no=accept_no,
                            record=int(split_rec),
                            stock_no=str(res.get("stock_no") or src.get("stock_no") or ""),
                            stock_xh=int(res.get("stock_xh") or src.get("stock_xh") or 0),
                            item_no=str(res.get("item_no") or src.get("item_no") or ""),
                            item_name=str(src.get("item_name") or ""),
                            item_spec=str(src.get("item_spec") or ""),
                            client_no=str(res.get("client_no") or src.get("client_no") or ""),
                            supplier_name=str(res.get("supplier_name") or src.get("supplier_name") or ""),
                            delivery_no=str(res.get("delivery_no") or src.get("delivery_no") or delivery_no),
                            qty=split_rem,
                            location=location or str(src.get("location") or ""),
                            erp_mode="commit",
                            received_by=str(src.get("received_by") or operator_bh),
                            conn=conn,
                        )
                        self.store.record_iqc_decision(
                            accept_no=accept_no,
                            record=int(split_rec),
                            result="pass",
                            inspector=str(src.get("qc_inspector") or putaway_kwargs.get("iqc_inspector") or "IQC"),
                            item_no=str(res.get("item_no") or src.get("item_no") or ""),
                            item_name=str(src.get("item_name") or ""),
                            item_spec=str(src.get("item_spec") or ""),
                            supplier_name=str(res.get("supplier_name") or src.get("supplier_name") or ""),
                            client_no=str(res.get("client_no") or src.get("client_no") or ""),
                            stock_no=str(res.get("stock_no") or src.get("stock_no") or ""),
                            stock_xh=int(res.get("stock_xh") or src.get("stock_xh") or 0),
                            delivery_no=str(res.get("delivery_no") or src.get("delivery_no") or delivery_no),
                            qty=split_rem,
                            location=location or str(src.get("location") or ""),
                            note=f"分批上架拆自#{rec_key}(原{res.get('orig_amount')}余{split_rem})",
                            erp_mode="commit",
                            conn=conn,
                        )
                    if res.get("qty_mode") == "adjust" and res.get("qty_changed"):
                        notify_fn = getattr(self.notifier, "notify_putaway_qty_change", None)
                        if callable(notify_fn):
                            notify_payload = {
                                "mode": erp_mode,
                                "accept_no": accept_no,
                                "record": rec_key,
                                "rkd_id": res.get("rkd_id") or "",
                                "item_no": res.get("item_no") or (flow_rec or {}).get("item_no") or "",
                                "supplier_name": res.get("supplier_name") or (flow_rec or {}).get("supplier_name") or "",
                                "stock_no": res.get("stock_no") or (flow_rec or {}).get("stock_no") or "",
                                "stock_xh": res.get("stock_xh") or (flow_rec or {}).get("stock_xh") or 0,
                                "buyer": res.get("stock_man") or "",
                                "orig_status": res.get("orig_status") or "",
                                "orig_amount": res.get("orig_amount"),
                                "qty": res.get("qty"),
                                "qty_reason": res.get("qty_reason") or qty_reason,
                                "operator_bh": operator_bh,
                            }
                            ob = self._enqueue_outbox(
                                "putaway_qty_change_notify",
                                notify_payload,
                                dedup_key=f"ob:putaway_qty:{accept_no}:{rec_key}:{res.get('rkd_id') or ''}:{res.get('qty')}",
                                conn=conn,
                            )
                            res["qty_change_notify"] = ob
                            if ob.get("queued") and ob.get("id") is not None:
                                qty_ob_id = int(ob["id"])
                    self.store.record_audit("putaway", operator_bh, erp_mode, body, True, res, client_tx_id=tx_id, conn=conn)
                if qty_ob_id is not None:
                    self._start_outbox_worker_if_needed()
                return {"ok": True, "result": res}
            except SmtOpsError as exc:
                if exc.code in ("over_po_qty_blocked", "over_delivery_blocked"):
                    err = self._handle_over_po_block(
                        exc,
                        stage="上架",
                        operator_bh=operator_bh,
                        delivery_no=delivery_no,
                        accept_no=accept_no,
                        flow_rec=flow_rec,
                        mode="commit" if do_commit else "dry_run",
                    )
                else:
                    err = exc.to_dict()
                self.store.record_audit("putaway", operator_bh, "error", body, False, err)
                return err

    @staticmethod
    def _flow_row_to_queue_item(fr: dict[str, Any]) -> dict[str, Any]:
        qc_res = fr.get("qc_result") or ""
        qc_note = fr.get("qc_note") or ""
        info = qc_note
        if qc_res == "reject":
            prefix = "不合格(待仓库人工确认：回用/退货)"
            info = f"{prefix} {qc_note}".strip()
        elif qc_res == "pass" and not info:
            info = "IQC合格放行"
        return {
            "accept_no": fr["accept_no"],
            "record": fr["record"],
            "accept_date": (fr.get("received_at") or fr.get("updated_at") or "")[:10],
            "supplier_name": fr.get("supplier_name") or "",
            "stock_no": fr.get("stock_no") or "",
            "stock_xh": fr.get("stock_xh") or 0,
            "item_no": fr["item_no"],
            "item_name": fr.get("item_name") or "",
            "item_spec": fr.get("item_spec") or "",
            "should_amount": fr.get("qty") or 0.0,
            "amount": fr.get("qty") or 0.0,
            "delivery_no": fr.get("delivery_no") or "",
            "location": fr.get("location") or "",
            "check_result": "y" if qc_res == "pass" else ("n" if qc_res == "reject" else ""),
            "check_man": fr.get("qc_inspector") or "",
            "check_date": fr.get("qc_at") or "",
            "check_info": info,
            "disposition": fr.get("disposition") or "",
            "stage": fr["stage"],
            "is_drill": fr.get("erp_mode") != "commit",
            "qms_precheck": [],
        }

    def queue(self, days: int = 14, scope: str = "all") -> dict[str, Any]:
        scope_norm = "smt" if (scope or "all").strip().lower() == "smt" else "all"
        smt_only = scope_norm == "smt"
        try:
            rows = self.ops.list_smt_queue(days=days, limit=200, smt_only=smt_only)
        except TypeError:
            rows = self.ops.list_smt_queue(days=days, limit=200)
        try:
            unaudited = self.ops.list_unaudited_1001_smt(days=days, limit=100, smt_only=smt_only)
        except TypeError:
            unaudited = self.ops.list_unaudited_1001_smt(days=days, limit=100)
        if self.commit and rows:
            pending_keys = [
                (r["accept_no"], int(r["record"]))
                for r in rows
                if r["stage"] == "pending_iqc" and not r.get("linked_1001_id")
            ]
            commit_flows = self.store.get_iqc_flows_by_keys(pending_keys, erp_mode="commit")
            for r in rows:
                if r["stage"] == "pending_iqc" and not r.get("linked_1001_id"):
                    fr = commit_flows.get((r["accept_no"], int(r["record"])))
                    if fr and fr.get("qc_result") == "pass" and fr.get("stage") == "ready_putaway":
                        r["stage"] = "ready_putaway"
                        r["check_result"] = "y"
                        r["check_man"] = fr.get("qc_inspector") or ""
                        r["check_date"] = fr.get("qc_at") or ""
                        r["check_info"] = fr.get("qc_note") or "IQC合格放行"
                    elif fr and fr.get("qc_result") == "reject" and fr.get("stage") == "qc_rejected":
                        r["stage"] = "qc_rejected"
                        r["check_result"] = "n"
                        r["check_man"] = fr.get("qc_inspector") or ""
                        r["check_date"] = fr.get("qc_at") or ""
                        qnote = fr.get("qc_note") or ""
                        r["check_info"] = f"不合格(待仓库人工确认：回用/退货) {qnote}".strip()
                        r["disposition"] = fr.get("disposition") or "pending_warehouse"
        for r in rows:
            if r["stage"] == "pending_iqc":
                pc = self.store.find_qms_precheck(r["item_no"], r.get("delivery_no", ""), days=14)
                r["qms_precheck"] = pc[:1]
        pending_iqc = [r for r in rows if r["stage"] == "pending_iqc"]
        ready_putaway = [r for r in rows if r["stage"] == "ready_putaway"]
        qc_rejected = [r for r in rows if r["stage"] == "qc_rejected"]
        completed_recent = [r for r in rows if r["stage"] == "completed"][:30]

        if not self.commit:
            drill_rows = [self._flow_row_to_queue_item(fr) for fr in self.store.list_iqc_flow(erp_mode="dry_run", limit=100)]
            drill_keys = {(r["accept_no"], int(r["record"])) for r in drill_rows}
            pending_iqc = [r for r in drill_rows if r["stage"] == "pending_iqc"] + [
                r for r in pending_iqc if (r["accept_no"], int(r["record"])) not in drill_keys
            ]
            ready_putaway = [r for r in drill_rows if r["stage"] == "ready_putaway"] + [
                r for r in ready_putaway if (r["accept_no"], int(r["record"])) not in drill_keys
            ]
            qc_rejected = [r for r in drill_rows if r["stage"] == "qc_rejected"] + [
                r for r in qc_rejected if (r["accept_no"], int(r["record"])) not in drill_keys
            ]

        iqc_recent = self.store.list_iqc_flow(
            erp_mode="commit" if self.commit else "dry_run",
            judged_only=True,
            limit=80,
        )
        self._attach_qms_sync(iqc_recent)
        self._attach_qms_sync(completed_recent)
        self._attach_qms_sync(ready_putaway)
        self._attach_qms_sync(qc_rejected)
        self._attach_qms_sync(pending_iqc)
        return {
            "ok": True,
            "mode": "commit" if self.commit else "dry_run",
            "scope": scope_norm,
            "pending_iqc": pending_iqc,
            "ready_putaway": ready_putaway,
            "qc_rejected": qc_rejected,
            "completed_recent": completed_recent,
            "unaudited_1001": unaudited,
            "iqc_recent": iqc_recent,
        }

    def iqc_meta(self) -> dict[str, Any]:
        notify_summary = {"enabled": False, "recipients": []}
        inspectors, _ = self._get_inspectors()
        if hasattr(self.notifier, "load_targets"):
            cfg = self.notifier.load_targets()
            reject_recs, _ = resolve_notify_targets(cfg, "reject")
            has_buyer_dir = isinstance(cfg.get("buyer_directory"), dict) and bool(cfg.get("buyer_directory"))
            if "rules" not in cfg:
                uses_buyer = True
            else:
                raw_rules = cfg.get("rules")
                uses_buyer = isinstance(raw_rules, list) and any(
                    isinstance(r, dict) and _match_rule_event(r.get("event"), "reject") and bool(r.get("include_buyer"))
                    for r in raw_rules
                )
            notify_summary = {
                "enabled": bool(cfg.get("enabled")),
                "dynamic_buyer": bool(has_buyer_dir and uses_buyer),
                "recipients": [{"dept": r.get("dept", ""), "name": r.get("name", "")} for r in reject_recs],
            }
        return {
            "ok": True,
            "mode": "commit" if self.commit else "dry_run",
            "inspectors": inspectors,
            "reject_notify": notify_summary,
            "erp": self.ops.ping(),
        }

    def iqc_scan(self, raw_code: str) -> dict[str, Any]:
        raw = (raw_code or "").strip()
        if not raw:
            return {"ok": False, "error": "条码为空"}
        scan_res = self.scan_parse(raw)
        parsed = scan_res.get("parsed") or {}
        matched_item = scan_res.get("item") or scan_res.get("matched_item")
        item_no = (matched_item.get("item_no") if matched_item else "") or ""
        lot = str(parsed.get("lot") or "").strip()
        q = self.queue(days=14, scope="all")
        pending = q.get("pending_iqc") or []

        raw_u = raw.upper()
        item_u = item_no.upper()
        lot_u = lot.upper()
        exact_acc = []
        exact_item_lot = []
        exact_item = []
        lot_hits = []
        for row in pending:
            r_acc = str(row.get("accept_no") or "").upper()
            r_item = str(row.get("item_no") or "").upper()
            r_deliv = str(row.get("delivery_no") or "").upper()
            if r_acc and r_acc == raw_u:
                exact_acc.append(row)
            elif item_u and r_item == item_u and lot_u and (r_deliv == lot_u or lot_u in r_deliv or r_deliv in lot_u):
                exact_item_lot.append(row)
            elif item_u and r_item == item_u:
                exact_item.append(row)
            elif (lot_u and r_deliv and lot_u in r_deliv) or (r_deliv and raw_u == r_deliv):
                lot_hits.append(row)

        matches = exact_acc or exact_item_lot or exact_item or lot_hits
        return {
            "ok": True,
            "raw": raw,
            "parsed": parsed,
            "matched_source": scan_res.get("matched_source") or "",
            "matched_item": matched_item,
            "pending_matches": matches,
            "all_pending_count": len(pending),
        }

    def _iqc_notify_recipients_fingerprint(self, result: str, payload: dict[str, Any]) -> str:
        """Compute deterministic recipient fingerprint for persistent IQC notification dedup."""
        notifier = self.notifier
        load_targets = getattr(notifier, "load_targets", None)
        if not callable(load_targets):
            return "default"
        try:
            cfg = load_targets()
        except (OSError, ValueError, RuntimeError):
            return "default"
        if not isinstance(cfg, dict) or not cfg.get("enabled"):
            return "default"
        ctx = dict(payload)
        if result == "pass":
            group = str(ctx.get("material_group") or "").strip().lower()
            if group not in ("board", "assembly"):
                cfg_rules = cfg.get("material_group_rules")
                group = classify_material_group(
                    item_no=str(ctx.get("item_no") or ""),
                    item_name=str(ctx.get("item_name") or ""),
                    item_type=str(ctx.get("item_type") or ""),
                    rules=cfg_rules if isinstance(cfg_rules, dict) else None,
                )
            ctx["material_group"] = group
        recipients, _meta = resolve_notify_targets(cfg, result, ctx)
        uids = sorted({str(r.get("userId") or "").strip() for r in recipients if str(r.get("userId") or "").strip()})
        if not uids:
            return "default"
        return hashlib.sha256(",".join(uids).encode("utf-8")).hexdigest()[:16]

    def _dispatch_iqc_notification(
        self,
        *,
        result: str,
        eff_mode: str,
        eff_accept_no: str,
        record: int,
        payload: dict[str, Any],
        prev_same_decision: bool,
        force_notify: bool,
    ) -> dict[str, Any] | None:
        if not self.notifier or result not in ("pass", "reject"):
            return None
        send_fn = (
            getattr(self.notifier, "notify_pass", None)
            if result == "pass"
            else getattr(self.notifier, "notify_reject", None)
        )
        if not callable(send_fn):
            return None

        recipients_fp = self._iqc_notify_recipients_fingerprint(result, payload)
        dedup_key = f"iqc_notify:{eff_mode}:{eff_accept_no}:{int(record)}:{result}:{recipients_fp}"
        dedup_meta = {
            "mode": eff_mode,
            "accept_no": eff_accept_no,
            "record": int(record),
            "result": result,
            "recipients_fp": recipients_fp,
            "item_no": str(payload.get("item_no") or ""),
        }
        has_durable_dedup = hasattr(self.store, "claim_sync_notify_dedup") and hasattr(
            self.store, "finalize_sync_notify_dedup"
        )

        claimed = False
        lease_token = ""
        event_type = f"iqc_{result}_notify"
        if not force_notify:
            if has_durable_dedup:
                claim = self.store.claim_sync_notify_dedup(
                    dedup_key=dedup_key,
                    event_type=event_type,
                    payload=dedup_meta,
                    owner=self._outbox_owner,
                )
                if not claim.get("acquired"):
                    reason = "duplicate_iqc_decision" if prev_same_decision else "duplicate_iqc_notification"
                    return {
                        "sent": False,
                        "skipped": True,
                        "reason": reason,
                    }
                claimed = True
                lease_token = str(claim.get("lease_token") or "")
            elif prev_same_decision:
                return {
                    "sent": False,
                    "skipped": True,
                    "reason": "duplicate_iqc_decision",
                }

        try:
            res = send_fn(payload)
        except Exception as exc:
            if claimed:
                self.store.finalize_sync_notify_dedup(
                    dedup_key,
                    sent=False,
                    lease_token=lease_token,
                )
            return {"sent": False, "error": str(exc)}

        sent_ok = isinstance(res, dict) and res.get("sent") is True
        if claimed:
            self.store.finalize_sync_notify_dedup(
                dedup_key,
                sent=sent_ok,
                lease_token=lease_token,
                event_type=event_type,
                payload=dedup_meta,
            )
        elif force_notify and sent_ok and has_durable_dedup:
            self.store.finalize_sync_notify_dedup(
                dedup_key,
                sent=True,
                event_type=event_type,
                payload=dedup_meta,
            )
        return res

    def iqc_decide(self, body: dict[str, Any]) -> dict[str, Any]:
        tx_id = str(body.get("client_tx_id", "")).strip()
        if tx_id:
            prev = self.store.get_tx(tx_id)
            if prev:
                return _replay_or_corrupt(prev["result_json"])

        raw_ins = str(body.get("inspector") or body.get("operator_bh") or "").strip()
        inspectors, ins_by_key = self._get_inspectors()
        ins = ins_by_key.get(raw_ins) or ins_by_key.get(raw_ins.lower())
        if not ins:
            allowed_names = " / ".join(x["name"] for x in inspectors)
            return {"ok": False, "code": "invalid_inspector", "message": f"仅限质量部检验员（{allowed_names}）操作"}

        result = str(body.get("result") or "").strip().lower()
        if result not in ("pass", "reject"):
            return {"ok": False, "code": "invalid_qc_result", "message": "检验判定仅支持 pass(合格) 或 reject(不合格)"}

        accept_no = str(body.get("accept_no") or "").strip()
        record = int(body.get("record") or 1)
        item_no = str(body.get("item_no") or "").strip()
        item_name = str(body.get("item_name") or "").strip()
        item_spec = str(body.get("item_spec") or "").strip()
        supplier_name = str(body.get("supplier_name") or "").strip()
        stock_no = str(body.get("stock_no") or "").strip()
        stock_xh = int(body.get("stock_xh") or 0)
        delivery_no = str(body.get("delivery_no") or "").strip()
        location = str(body.get("location") or "").strip()
        note = str(body.get("note") or "").strip()
        qty = float(body.get("qty") or 0.0)
        if not item_no and not accept_no:
            return {"ok": False, "code": "missing_target", "message": "请先扫码或从待检列表选择物料"}

        req_commit = bool(body.get("commit", True))
        if self.commit and req_commit and not accept_no:
            item_u = item_no.upper()
            pending_hits = [
                r
                for r in (self.queue(days=14).get("pending_iqc") or [])
                if item_u and str(r.get("item_no") or "").strip().upper() == item_u
                and str(r.get("accept_no") or "").strip()
                and not str(r.get("accept_no") or "").strip().startswith("DRILL-")
            ]
            if len(pending_hits) == 1:
                hit = pending_hits[0]
                accept_no = str(hit.get("accept_no") or "").strip()
                record = int(hit.get("record") or 1)
                if not item_name:
                    item_name = str(hit.get("item_name") or "").strip()
                if not item_spec:
                    item_spec = str(hit.get("item_spec") or "").strip()
                if not supplier_name:
                    supplier_name = str(hit.get("supplier_name") or "").strip()
                if not stock_no:
                    stock_no = str(hit.get("stock_no") or "").strip()
                if not stock_xh:
                    stock_xh = int(hit.get("stock_xh") or 0)
                if not delivery_no:
                    delivery_no = str(hit.get("delivery_no") or "").strip()
                if not location:
                    location = str(hit.get("location") or "").strip()
                if qty <= 0:
                    qty = float(hit.get("amount") or hit.get("should_amount") or hit.get("qty") or 0.0)
                if not body.get("client_no") and hit.get("client_no"):
                    body = {**body, "client_no": hit.get("client_no")}
            else:
                return {
                    "ok": False,
                    "code": "missing_accept_no",
                    "message": (
                        f"未关联到 ERP 待检收货单号（当前找到 {len(pending_hits)} 笔待检批次），"
                        "请从下方「待检清单」点选对应批次后再判定"
                    ),
                }

        is_live = self.commit and req_commit and bool(accept_no) and not accept_no.startswith("DRILL-")
        eff_mode = "commit" if is_live else "dry_run"
        override_reject = bool(body.get("override_reject", False))
        with self._flow_lock(accept_no, record):
            if tx_id:
                prev = self.store.get_tx(tx_id)
                if prev:
                    return _replay_or_corrupt(prev["result_json"])
            if accept_no:
                existing_flow = self.store.get_iqc_flow(accept_no, record=record, erp_mode=eff_mode)
                if existing_flow and existing_flow.get("stage") == "completed":
                    return {"ok": False, "code": "already_putaway", "message": "该收货行已完成上架入库，不可修改 IQC 判定"}
                if existing_flow and existing_flow.get("qc_result") == "reject" and result == "pass" and not override_reject:
                    return {
                        "ok": False,
                        "code": "reject_override_required",
                        "message": "该收货行已判为 IQC 不合格，如需特采/回用放行请显式确认覆盖（override_reject=true）",
                    }
            erp_res: dict[str, Any] | None = None
            if is_live and self.erp_iqc_sync:
                pass_qty = qty if result == "pass" else 0.0
                reject_qty = 0.0 if result == "pass" else (qty if qty > 0 else 1.0)
                info = (f"合格 {note}".strip() if result == "pass" else f"不合格(待仓库确认回用/退货) {note}".strip())
                try:
                    erp_res = self.ops.accept_qc_pass(
                        accept_no=accept_no,
                        record=record,
                        result=result,
                        pass_qty=pass_qty,
                        reject_qty=reject_qty,
                        check_man=ins["name"],
                        check_info=info,
                        operator_bh=ins["erp_bh"],
                        commit=True,
                        note=f"PDA-IQC:{ins['name']}:{result}",
                        session_file=self.session_file,
                    )
                except SmtOpsError as exc:
                    err = exc.to_dict()
                    self.store.record_audit("iqc_decide", ins["name"], "error", body, False, err)
                    return err
            elif is_live:
                checker = getattr(self.ops, "check_accept_line_editable", None)
                if callable(checker):
                    try:
                        chk = checker(accept_no, record)
                    except SmtOpsError as exc:
                        err = exc.to_dict()
                        self.store.record_audit("iqc_decide", ins["name"], "error", body, False, err)
                        return err
                    if not chk.get("editable"):
                        err = {"ok": False, "code": chk.get("code", "erp_not_editable"), "message": chk.get("message", "ERP 行不可修改")}
                        self.store.record_audit("iqc_decide", ins["name"], "error", body, False, err)
                        return err

            eff_client_no = str(body.get("client_no") or (erp_res.get("client_no") if erp_res else "") or "").strip()
            if not eff_client_no and accept_no and not accept_no.startswith("DRILL-"):
                prev_fl = self.store.get_iqc_flow(accept_no, record=record, erp_mode=eff_mode)
                eff_client_no = str((prev_fl or {}).get("client_no") or "").strip()
                if not eff_client_no and hasattr(self.ops, "resolve_accept_client_no"):
                    eff_client_no = str(self.ops.resolve_accept_client_no(accept_no, record=record) or "").strip()

            with self.store.transaction() as conn:
                eff_accept_no = accept_no or self.store.next_drill_accept_no(conn=conn)
                prev_flow_row = conn.execute(
                    "SELECT qc_result, erp_mode FROM smt_pda_iqc_flow "
                    "WHERE accept_no = ? AND record = ? AND erp_mode = ?",
                    (eff_accept_no, record, eff_mode),
                ).fetchone()
                prev_same_decision = bool(
                    prev_flow_row
                    and str(prev_flow_row["qc_result"] or "").strip().lower() == result
                    and str(prev_flow_row["erp_mode"] or "").strip().lower() == eff_mode
                )
                if result == "pass" and override_reject and eff_accept_no:
                    self.store.resolve_exceptions_by_dedup_prefix(
                        f"iqc_reject:{eff_mode}:{eff_accept_no}:{record}",
                        resolved_by=ins["name"],
                        resolve_note=note or "IQC复判放行",
                        conn=conn,
                    )
                flow_rec = self.store.record_iqc_decision(
                    accept_no=eff_accept_no,
                    record=record,
                    result=result,
                    inspector=ins["name"],
                    item_no=item_no or (erp_res.get("item_no", "") if erp_res else ""),
                    item_name=item_name,
                    item_spec=item_spec,
                    client_no=eff_client_no,
                    supplier_name=supplier_name,
                    stock_no=stock_no,
                    stock_xh=stock_xh,
                    delivery_no=delivery_no,
                    qty=qty,
                    location=location,
                    note=note,
                    erp_mode=eff_mode,
                    conn=conn,
                )

                ex_rec = None
                if result == "reject":
                    detail = f"IQC不合格({ins['name']}) 待仓库人工确认：回用或退货"
                    if note:
                        detail += f" | 原因：{note}"
                    ex_rec = self.store.create_exception(
                        ex_type="qc_reject",
                        item_no=flow_rec["item_no"],
                        item_name=item_name,
                        po_no=stock_no,
                        accept_no=eff_accept_no,
                        delivery_no=delivery_no,
                        supplier_name=supplier_name,
                        expected_qty=qty,
                        actual_qty=0.0,
                        detail=detail,
                        operator_bh=ins["name"],
                        dedup_key=f"iqc_reject:{eff_mode}:{eff_accept_no}:{record}",
                        conn=conn,
                    )

                out: dict[str, Any] = {
                    "ok": True,
                    "mode": eff_mode,
                    "result": result,
                    "inspector": ins["name"],
                    "accept_no": eff_accept_no,
                    "record": record,
                    "item_no": flow_rec["item_no"],
                    "delivery_no": delivery_no,
                    "qty": qty,
                    "note": note,
                    "warehouse_queue": "可上架" if result == "pass" else "不合格（待仓库人工确认：回用或退货）",
                    "flow": flow_rec,
                    "exception": ex_rec,
                    "erp_result": erp_res,
                    "dingtalk_notify": None,
                    "qms_sync": None,
                }
                self.store.record_audit("iqc_decide", ins["name"], eff_mode, body, True, out, client_tx_id=tx_id, conn=conn)

            eff_item_name = item_name or str(flow_rec.get("item_name") or "")
            eff_item_spec = item_spec or str(flow_rec.get("item_spec") or "")
            eff_supplier = supplier_name or str(flow_rec.get("supplier_name") or "")
            eff_delivery_no = delivery_no or str(flow_rec.get("delivery_no") or "")
            eff_qty = qty or float(flow_rec.get("qty") or 0)

            dingtalk_notify: dict[str, Any] | None = None
            force_notify = bool(body.get("force_notify", False))
            if result == "reject" and self.notifier and bool(body.get("notify_dingtalk", True)):
                buyer = self._resolve_buyer(body, res=erp_res, flow_rec=flow_rec)
                reject_payload = {
                    "mode": eff_mode,
                    "inspector": ins["name"],
                    "accept_no": eff_accept_no,
                    "record": record,
                    "stock_no": str(flow_rec.get("stock_no") or stock_no),
                    "buyer": buyer,
                    "item_no": flow_rec["item_no"],
                    "item_name": eff_item_name,
                    "item_spec": eff_item_spec,
                    "supplier_name": eff_supplier,
                    "delivery_no": eff_delivery_no,
                    "qty": eff_qty,
                    "note": note,
                }
                dingtalk_notify = self._dispatch_iqc_notification(
                    result="reject",
                    eff_mode=eff_mode,
                    eff_accept_no=eff_accept_no,
                    record=record,
                    payload=reject_payload,
                    prev_same_decision=prev_same_decision,
                    force_notify=force_notify,
                )
            elif result == "pass" and self.notifier and hasattr(self.notifier, "notify_pass") and bool(body.get("notify_dingtalk", True)):
                buyer = self._resolve_buyer(body, res=erp_res, flow_rec=flow_rec)
                item_type = str(body.get("item_type") or "").strip()
                if not item_type and hasattr(self.ops, "resolve_item_type"):
                    try:
                        item_type = self.ops.resolve_item_type(flow_rec["item_no"])
                    except Exception:
                        item_type = ""
                pass_payload: dict[str, Any] = {
                    "mode": eff_mode,
                    "inspector": ins["name"],
                    "accept_no": eff_accept_no,
                    "record": record,
                    "stock_no": str(flow_rec.get("stock_no") or stock_no),
                    "buyer": buyer,
                    "item_no": flow_rec["item_no"],
                    "item_name": eff_item_name,
                    "item_spec": eff_item_spec,
                    "item_type": item_type,
                    "supplier_name": eff_supplier,
                    "delivery_no": eff_delivery_no,
                    "qty": eff_qty,
                    "note": note,
                }
                try:
                    usage_ctx = self.lookup_item_usage_context(flow_rec["item_no"])
                    for k, v in (usage_ctx or {}).items():
                        if v:
                            pass_payload[k] = v
                except Exception:
                    pass
                dingtalk_notify = self._dispatch_iqc_notification(
                    result="pass",
                    eff_mode=eff_mode,
                    eff_accept_no=eff_accept_no,
                    record=record,
                    payload=pass_payload,
                    prev_same_decision=prev_same_decision,
                    force_notify=force_notify,
                )

            qms_sync: dict[str, Any] | None = None
            if eff_mode == "commit" and bool(body.get("sync_qms", True)):
                qms_sync = self._start_qms_sync_async(
                    accept_no=eff_accept_no,
                    record=record,
                    erp_mode=eff_mode,
                    inspector_id=ins["id"],
                    item_no=flow_rec["item_no"],
                    supplier_name=eff_supplier,
                    client_no=str(flow_rec.get("client_no") or eff_client_no or "").strip(),
                    delivery_no=eff_delivery_no,
                    po_no=str(flow_rec.get("stock_no") or stock_no),
                    qty=eff_qty,
                    result=result,
                    note=note,
                )
                if isinstance(flow_rec, dict):
                    flow_rec["qms_sync_json"] = json.dumps(qms_sync, ensure_ascii=False)
                    flow_rec["qms_sync"] = qms_sync

            out["dingtalk_notify"] = dingtalk_notify
            out["qms_sync"] = qms_sync
            if tx_id and hasattr(self.store, "update_audit_result"):
                try:
                    self.store.update_audit_result(tx_id, out)
                except Exception as exc:
                    _log.warning("Failed to update iqc_decide audit result for %s: %s", tx_id, exc)
            return {"ok": True, "result": out}

    def offline_flush(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        results = []
        for entry in items[:500]:
            action = entry.get("action")
            body = entry.get("payload") or {}
            if entry.get("client_tx_id"):
                body["client_tx_id"] = entry["client_tx_id"]
            if action == "receive":
                r = self.receive(body)
            elif action == "putaway":
                r = self.putaway(body)
            elif action == "iqc_decide":
                r = self.iqc_decide(body)
            elif action == "exception":
                ex = self.store.create_exception(**{k: v for k, v in body.items() if k in (
                    "ex_type", "detail", "operator_bh", "item_no", "item_name", "po_no",
                    "accept_no", "delivery_no", "supplier_name", "buyer", "expected_qty", "actual_qty", "dedup_key",
                )})
                r = {"ok": True, "exception": ex}
            else:
                r = {"ok": False, "error": f"unknown action: {action}"}
            results.append({"client_tx_id": entry.get("client_tx_id"), "action": action, "result": r})
        return {"ok": True, "count": len(results), "results": results}


    def print_label(self, payload: dict[str, Any]) -> dict[str, Any]:
        is_test = bool(payload.get("is_test"))
        item_no = str(payload.get("item_no") or "").strip()
        if is_test and not item_no:
            item_no = "01KQM650G1BQ"
        if not item_no:
            return {"ok": False, "error": "缺少料号 item_no"}
        item_name = str(payload.get("item_name") or "").strip()
        item_spec = str(payload.get("item_spec") or "").strip()
        lot = str(payload.get("lot") or "").strip()
        qty = payload.get("qty", "")
        location = str(payload.get("location") or "").strip()
        if (not item_name or not item_spec) and self.ops is not None:
            try:
                raw_hit = self.ops.lookup_item_by_code(item_no)
                hit = raw_hit[0] if isinstance(raw_hit, list) and raw_hit else (raw_hit if isinstance(raw_hit, dict) else None)
                if hit:
                    item_name = item_name or str(hit.get("item_name") or "").strip()
                    item_spec = item_spec or str(hit.get("item_spec") or "").strip()
                    location = location or str(hit.get("location") or "").strip()
            except Exception as exc:
                sys.stderr.write(f"[print_label] lookup_item_by_code({item_no}) failed: {exc}\n")
        try:
            copies = int(payload.get("copies") or 1)
        except (TypeError, ValueError):
            copies = 1
        copies = max(1, min(copies, 5))
        dry_run = bool(payload.get("dry_run"))
        share = os.environ.get("SMT_PDA_LABEL_SHARE", DEFAULT_LABEL_SHARE).strip() or DEFAULT_LABEL_SHARE

        ezpl_bytes, qr_payload = build_ezpl_label(
            item_no,
            item_name=item_name,
            item_spec=item_spec,
            lot=lot,
            qty=qty,
            location=location,
            is_test=is_test,
            copies=copies,
        )
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "printer": share,
                "qr_payload": qr_payload,
                "copies": copies,
                "label_size_mm": DEFAULT_LABEL_SIZE_MM,
                "bytes": len(ezpl_bytes),
            }

        print_mode = os.environ.get("SMT_PDA_PRINT_MODE", "").strip().lower()
        printer_name_env = os.environ.get("SMT_PDA_PRINTER_NAME")
        printer_name = (printer_name_env if printer_name_env is not None else DEFAULT_LABEL_PRINTER_NAME).strip()
        has_custom_printer_name = bool(
            printer_name_env and printer_name_env.strip() and printer_name_env.strip() != DEFAULT_LABEL_PRINTER_NAME
        )
        use_unc_first = print_mode == "unc" or (
            print_mode != "winspool" and share.startswith("\\\\") and not has_custom_printer_name
        )

        if use_unc_first:
            unc_ok, unc_detail = _send_raw_via_unc_share(share, ezpl_bytes)
            if unc_ok:
                return {
                    "ok": True,
                    "dry_run": False,
                    "printer": share,
                    "transport": unc_detail,
                    "qr_payload": qr_payload,
                    "copies": copies,
                    "label_size_mm": DEFAULT_LABEL_SIZE_MM,
                    "bytes": len(ezpl_bytes),
                }
            return {"ok": False, "printer": share, "error": f"打印失败: {unc_detail}"}

        spool_ok, spool_msg = _send_raw_via_winspool(printer_name, ezpl_bytes, doc_name=f"SMT-{item_no}")
        if spool_ok:
            return {
                "ok": True,
                "dry_run": False,
                "printer": printer_name,
                "transport": "winspool_raw",
                "spool_detail": spool_msg,
                "qr_payload": qr_payload,
                "copies": copies,
                "label_size_mm": DEFAULT_LABEL_SIZE_MM,
                "bytes": len(ezpl_bytes),
            }

        if any(ch in share for ch in ("\x00", "\r", "\n")):
            return {"ok": False, "printer": share, "error": "非法打印机路径"}
        if share.startswith("\\\\"):
            unc_ok, unc_detail = _send_raw_via_unc_share(share, ezpl_bytes)
            if unc_ok:
                return {
                    "ok": True,
                    "dry_run": False,
                    "printer": share,
                    "transport": unc_detail,
                    "qr_payload": qr_payload,
                    "copies": copies,
                    "label_size_mm": DEFAULT_LABEL_SIZE_MM,
                    "bytes": len(ezpl_bytes),
                }
            return {"ok": False, "printer": share, "error": f"打印失败: {unc_detail} (spooler: {spool_msg})"}
        try:
            with open(share, "wb") as pf:
                pf.write(ezpl_bytes)
                pf.flush()
            return {
                "ok": True,
                "dry_run": False,
                "printer": share,
                "transport": "direct_binary_write",
                "qr_payload": qr_payload,
                "copies": copies,
                "label_size_mm": DEFAULT_LABEL_SIZE_MM,
                "bytes": len(ezpl_bytes),
            }
        except OSError as exc:
            return {"ok": False, "printer": share, "error": f"打印失败: {exc} (spooler: {spool_msg})"}


def make_handler(app: SmtPdaApp):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write(f"[smt-pda] {self.address_string()} - {fmt % args}\n")

        def _send_json(self, obj: Any, status: int = 200):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 5_000_000:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            try:
                if u.path in ("/", "/index.html"):
                    with open(os.path.join(STATIC_DIR, "index.html"), "rb") as _fh:
                        html = _fh.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                    return
                if u.path in ("/iqc", "/iqc/", "/iqc.html"):
                    with open(os.path.join(STATIC_DIR, "iqc.html"), "rb") as _fh:
                        html = _fh.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                    return
                if u.path in ("/dl", "/dl/"):
                    apk_path = os.path.join(STATIC_DIR, "downloads", "sogou-ime.apk")
                    sz_mb = (os.path.getsize(apk_path) / (1024 * 1024)) if os.path.exists(apk_path) else 0.0
                    dl_html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>PDA 内网软件下载</title><style>body{{font-family:system-ui,-apple-system,sans-serif;background:#f4f7f6;margin:0;padding:16px;color:#0f172a}}.card{{background:#fff;border-radius:16px;padding:18px;box-shadow:0 2px 10px rgba(0,0,0,.06);max-width:460px;margin:0 auto}}h1{{font-size:20px;margin:0 0 8px;color:#0f766e}}p,li{{font-size:14px;line-height:1.6;color:#334155}}.btn{{display:block;text-align:center;background:#0f766e;color:#fff;text-decoration:none;font-size:17px;font-weight:800;padding:15px;border-radius:12px;margin:14px 0}}.sub{{display:flex;gap:10px;margin-top:16px}}.sub a{{flex:1;text-align:center;background:#f1f5f9;color:#0f172a;text-decoration:none;padding:11px;border-radius:10px;font-weight:700;font-size:14px}}</style></head><body><div class="card"><h1>PDA 中文输入法（内网直装）</h1><p>来源：搜狗输入法官网安卓正版 v20.22.1（约 {sz_mb:.1f} MB，支持拼音/手写）</p><a class="btn" href="/dl/sogou-ime.apk">⬇️ 点击下载搜狗输入法 APK</a><ol style="padding-left:18px;margin:8px 0"><li>点击上方绿色按钮下载，完成后点状态栏或弹窗里的「打开/安装」；</li><li>如提示“未知来源”，点「设置」允许 Chrome 安装应用后继续；</li><li>装好后打开系统 <b>设置 → 系统 → 语言和输入法 → 虚拟键盘</b>，勾选启用并切换为「搜狗输入法」。</li></ol><div class="sub"><a href="/iqc">返回质量部 IQC</a><a href="/">返回仓库 PDA</a></div></div></body></html>""".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(dl_html)))
                    self.end_headers()
                    self.wfile.write(dl_html)
                    return
                if u.path == "/dl/sogou-ime.apk":
                    apk_path = os.path.join(STATIC_DIR, "downloads", "sogou-ime.apk")
                    if not os.path.isfile(apk_path):
                        self.send_error(404, "APK not found")
                        return
                    size = os.path.getsize(apk_path)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.android.package-archive")
                    self.send_header("Content-Disposition", 'attachment; filename="SogouInput_20.22.1.apk"')
                    self.send_header("Content-Length", str(size))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    with open(apk_path, "rb") as _fh:
                        while True:
                            chunk = _fh.read(262144)
                            if not chunk:
                                break
                            try:
                                self.wfile.write(chunk)
                            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                                break
                    return
                if u.path == "/api/iqc/meta":
                    return self._send_json(app.iqc_meta())
                if u.path == "/api/health":
                    return self._send_json(app.health())
                if u.path == "/api/operators":
                    return self._send_json(app.operators())
                if u.path == "/api/pos/open":
                    kw = (qs.get("q") or [""])[0].strip()
                    item_no = (qs.get("item_no") or [""])[0].strip()
                    scope = (qs.get("scope") or ["all"])[0].strip().lower()
                    smt_only = scope == "smt"
                    try:
                        rows = app.ops.list_open_smt_pos(item_no=item_no, keyword=kw, limit=80, smt_only=smt_only)
                    except TypeError:
                        rows = app.ops.list_open_smt_pos(item_no=item_no, keyword=kw, limit=80)
                    if not rows and kw and not item_no:
                        for cand in _strip_di_fallbacks([kw], allow_single_p=True):
                            try:
                                raw_rows = app.ops.list_open_smt_pos(item_no="", keyword=cand, limit=80, smt_only=smt_only)
                            except TypeError:
                                raw_rows = app.ops.list_open_smt_pos(item_no="", keyword=cand, limit=80)
                            rows = [r for r in raw_rows if _matches_word_boundary(cand, r)]
                            if rows:
                                break
                    return self._send_json({"ok": True, "scope": "smt" if smt_only else "all", "rows": rows})
                if u.path == "/api/items/search":
                    kw = (qs.get("q") or [""])[0].strip()
                    rows: list[dict[str, Any]] = []
                    if kw:
                        rows = app.ops.lookup_item_by_code(kw)
                        if not rows:
                            for cand in _strip_di_fallbacks([kw], allow_single_p=True):
                                raw_rows = app.ops.lookup_item_by_code(cand)
                                rows = [r for r in raw_rows if _matches_word_boundary(cand, r)]
                                if rows:
                                    break
                    return self._send_json({"ok": True, "rows": rows})
                if u.path == "/api/queue":
                    days = int((qs.get("days") or ["14"])[0])
                    scope = (qs.get("scope") or ["all"])[0].strip().lower()
                    return self._send_json(app.queue(days=days, scope=scope))
                if u.path == "/api/picks":
                    days = int((qs.get("days") or ["14"])[0])
                    scope = (qs.get("scope") or ["all"])[0].strip().lower()
                    smt_only = scope == "smt"
                    try:
                        rows = app.ops.list_smt_pick_slips(days=days, limit=50, smt_only=smt_only)
                    except TypeError:
                        rows = app.ops.list_smt_pick_slips(days=days, limit=50)
                    return self._send_json({"ok": True, "scope": "smt" if smt_only else "all", "rows": rows})
                if u.path.startswith("/api/picks/"):
                    slip_id = urllib.parse.unquote(u.path[len("/api/picks/"):]).strip()
                    return self._send_json(app.ops.get_pick_slip_by_location(slip_id))
                if u.path == "/api/barcodes":
                    return self._send_json({"ok": True, "rows": app.store.list_barcodes(limit=200)})
                if u.path == "/api/exceptions":
                    st = (qs.get("status") or [None])[0]
                    et = (qs.get("ex_type") or [None])[0]
                    return self._send_json({"ok": True, "rows": app.store.list_exceptions(status=st, ex_type=et, limit=300)})
                if u.path == "/api/exceptions/export.csv":
                    csv_data = app.store.export_exceptions_csv().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="smt_exceptions.csv"')
                    self.send_header("Content-Length", str(len(csv_data)))
                    self.end_headers()
                    self.wfile.write(csv_data)
                    return
                if u.path == "/api/exceptions/arrival-diff/summary":
                    date_str = (qs.get("date") or [None])[0]
                    month = (qs.get("month") or [None])[0]
                    summary = app.store.summarize_arrival_diff(date_str=date_str, month=month)
                    return self._send_json({"ok": True, **summary})
                if u.path == "/api/exceptions/arrival-diff.xlsx":
                    month = (qs.get("month") or [None])[0]
                    xlsx_bytes = app.store.export_arrival_diff_xlsx(month=month)
                    safe_m = re.sub(r"[^0-9A-Za-z_-]", "", (month or "all").strip()) or "all"
                    fname = f"arrival_diff_{safe_m}.xlsx"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                    self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                    self.send_header("Content-Length", str(len(xlsx_bytes)))
                    self.end_headers()
                    self.wfile.write(xlsx_bytes)
                    return
                if u.path == "/api/exceptions/arrival-diff.csv":
                    month = (qs.get("month") or [None])[0]
                    csv_data = app.store.export_arrival_diff_csv(month=month).encode("utf-8")
                    safe_m = re.sub(r"[^0-9A-Za-z_-]", "", (month or "all").strip()) or "all"
                    fname = f"arrival_diff_{safe_m}.csv"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                    self.send_header("Content-Length", str(len(csv_data)))
                    self.end_headers()
                    self.wfile.write(csv_data)
                    return
                self._send_json({"ok": False, "error": "not_found"}, status=404)
            except SmtOpsError as exc:
                self._send_json(exc.to_dict(), status=400)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            try:
                body = self._read_json()
                if u.path == "/api/scan/parse":
                    return self._send_json(app.scan_parse(str(body.get("code", ""))))
                if u.path == "/api/barcode/learn":
                    return self._send_json(app.learn_barcode(body))
                if u.path == "/api/barcode/unbind":
                    res = app.unbind_barcode(body)
                    return self._send_json(res, status=200 if res.get("ok") else 404)
                if u.path == "/api/receive":
                    res = app.receive(body)
                    return self._send_json(res, status=200 if res.get("ok") else 400)
                if u.path == "/api/receive-batch":
                    res = app.receive_batch(body)
                    return self._send_json(res, status=200 if res.get("ok") else 400)
                if u.path == "/api/putaway":
                    res = app.putaway(body)
                    return self._send_json(res, status=200 if res.get("ok") else 400)
                if u.path == "/api/exceptions":
                    buyer = app._resolve_buyer(body)
                    item_no_val = str(body.get("item_no", "")).strip()
                    item_name_val = str(body.get("item_name", "")).strip()
                    if item_no_val and not item_name_val:
                        item_name_val = app._lookup_item_name(item_no_val)
                    ex = app.store.create_exception(
                        ex_type=str(body.get("ex_type", "")),
                        detail=str(body.get("detail", "")),
                        operator_bh=str(body.get("operator_bh", "")),
                        item_no=item_no_val,
                        item_name=item_name_val,
                        po_no=str(body.get("po_no", "")),
                        accept_no=str(body.get("accept_no", "")),
                        delivery_no=str(body.get("delivery_no", "")),
                        supplier_name=str(body.get("supplier_name", "")),
                        buyer=buyer,
                        followup_po=str(body.get("followup_po", "")),
                        expected_qty=float(body.get("expected_qty") or 0),
                        actual_qty=float(body.get("actual_qty") or 0),
                    )
                    ex_notify: dict[str, Any] | None = None
                    ex_notify_fn = getattr(app.notifier, "notify_exception", None)
                    if callable(ex_notify_fn) and bool(body.get("notify_dingtalk", True)):
                        try:
                            ex_notify = ex_notify_fn({
                                "mode": "commit" if app.commit else "dry_run",
                                "ex_type": str(body.get("ex_type", "")),
                                "detail": str(body.get("detail", "")),
                                "operator_bh": str(body.get("operator_bh", "")),
                                "item_no": item_no_val,
                                "item_name": item_name_val,
                                "po_no": str(body.get("po_no", "")),
                                "delivery_no": str(body.get("delivery_no", "")),
                                "supplier_name": str(body.get("supplier_name", "")),
                                "buyer": buyer,
                                "expected_qty": float(body.get("expected_qty") or 0),
                                "actual_qty": float(body.get("actual_qty") or 0),
                            })
                        except Exception as exc:
                            ex_notify = {"sent": False, "error": str(exc)}
                    return self._send_json({"ok": True, "exception": ex, "exception_notify": ex_notify})
                if u.path == "/api/exceptions/update" or (
                    u.path.startswith("/api/exceptions/") and u.path.endswith("/update")
                ):
                    raw_id = body.get("id") if u.path == "/api/exceptions/update" else u.path.split("/")[3]
                    ex_id = int(raw_id)
                    ex = app.store.update_exception(
                        ex_id,
                        buyer=str(body["buyer"]) if "buyer" in body and body["buyer"] is not None else None,
                        followup_po=str(body["followup_po"]) if "followup_po" in body and body["followup_po"] is not None else None,
                        resolve_note=str(body["resolve_note"]) if "resolve_note" in body and body["resolve_note"] is not None else None,
                        resolved_by=str(body["resolved_by"]) if "resolved_by" in body and body["resolved_by"] is not None else None,
                        status=str(body["status"]) if body.get("status") else None,
                    )
                    return self._send_json({"ok": bool(ex), "exception": ex}, status=200 if ex else 404)
                if u.path.startswith("/api/exceptions/") and u.path.endswith("/resolve"):
                    ex_id = int(u.path.split("/")[3])
                    ex = app.store.resolve_exception(
                        ex_id,
                        resolved_by=str(body.get("resolved_by", "")),
                        resolve_note=str(body.get("resolve_note", "")),
                        followup_po=str(body["followup_po"]) if "followup_po" in body and body["followup_po"] is not None else None,
                        buyer=str(body["buyer"]) if "buyer" in body and body["buyer"] is not None else None,
                    )
                    return self._send_json({"ok": bool(ex), "exception": ex})
                if u.path == "/api/offline/flush":
                    return self._send_json(app.offline_flush(body.get("items") or []))
                if u.path == "/api/iqc/scan":
                    return self._send_json(app.iqc_scan(str(body.get("code", ""))))
                if u.path == "/api/iqc/decide":
                    res = app.iqc_decide(body)
                    return self._send_json(res, status=200 if res.get("ok") else 400)
                if u.path == "/api/iqc/retry-qms":
                    status_code, res = app.retry_iqc_qms(body)
                    return self._send_json(res, status=status_code)
                if u.path == "/api/label/print":
                    res = app.print_label(body)
                    return self._send_json(res, status=200 if res.get("ok") else 400)
                self._send_json({"ok": False, "error": "not_found"}, status=404)
            except SmtOpsError as exc:
                self._send_json(exc.to_dict(), status=400)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)

    return Handler


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Nuvo SMT Thin H5 Barcode PDA Server")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8860)
    ap.add_argument("--commit", action="store_true", help="Enable live ERP writes (default: safe DRY-RUN)")
    ap.add_argument("--session-file", default=os.environ.get("SMT_ERP_SESSION_FILE", ""))
    ap.add_argument("--erp-iqc-sync", action="store_true", help="Also write ERP 010719 during IQC decision (default: off, IQC stays in QMS/PDA)")
    args = ap.parse_args(argv)

    app = SmtPdaApp(commit=args.commit, session_file=args.session_file, erp_iqc_sync=args.erp_iqc_sync)
    app.start_outbox_worker()
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    mode = "COMMIT (LIVE ERP WRITE)" if args.commit else "DRY-RUN (SAFE PREVIEW)"
    print(f"[smt-pda] Listening on http://{args.host}:{args.port} | mode={mode}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.close()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
