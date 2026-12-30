"""Pure-stdlib read-only EDA / BOM / audio-test inspection tool.

Pulsar ``ToolGatewayServer`` ``kind: exec`` adapter with zero third-party pip
dependencies. Inspects:
- Altium Designer binary OLE2 ``.SchDoc`` / ``.PcbDoc`` (or ``.zip`` bundles)
- BOM tables in ``.xls`` (BIFF8), ``.xlsx``, or ``.csv`` / ``.tsv``
- Audio Precision ``.approjx`` project archives

CLI / ToolGatewayServer protocol:
    python -m adapters.hardware.eda_audit --describe
    python -m adapters.hardware.eda_audit [--invoke]   # JSON on stdin -> JSON on stdout
    python -m adapters.hardware.eda_audit inspect-altium <sch_or_zip> [--pcb <pcb>]
    python -m adapters.hardware.eda_audit check-bom <sch_or_zip> <bom> [--pcb <pcb>]
    python -m adapters.hardware.eda_audit inspect-apx <approjx>
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import struct
import sys
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import defaultdict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._tool_compat import inspect_reparse_or_symlink, reconfigure_utf8_stdio  # noqa: E402

MAX_INPUT_BYTES: int = 50 * 1024 * 1024
MAX_STREAM_BYTES: int = 50 * 1024 * 1024
MAX_XML_BYTES: int = 32 * 1024 * 1024
MAX_APX_TOTAL_BYTES: int = 50 * 1024 * 1024
MAX_APX_BLOBS: int = 4096
MAX_BOM_ROWS: int = 20_000
MAX_BOM_COLS: int = 1024
MAX_FAT_CHAIN_STEPS: int = 200_000
MAX_DIR_ENTRIES: int = 16_384
MAX_RANGE_EXPAND: int = 500

_OLE_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
_END_OF_CHAIN = 0xFFFFFFFE
_DIFAT_SECT = 0xFFFFFFFC
_FREE_SECT = 0xFFFFFFFF
_NO_STREAM = 0xFFFFFFFF

_DESIGNATOR_RE = re.compile(r"^[A-Z]+\d+$")
_DESIGNATOR_RANGE_RE = re.compile(r"^([A-Z]+)(\d+)\s*[-~～]\s*([A-Z]+)?(\d+)$")
_DES_PREFIX_RE = re.compile(r"^([A-Z]+)\d+")
_INT_RE = re.compile(r"-?\d+")
_SMD_PKG_RE = re.compile(r"(?<![A-Z0-9])(0201|0402|0603|0805|1206|1210|2010|2512)(?![0-9])")
_CODE_PKG_RE = re.compile(r"(?<![A-Z0-9])N?1S[RC](02|04|06|08|12)(?=\d)")
_PKG_SHORT_MAP = {"02": "0201", "04": "0402", "06": "0603", "08": "0805", "12": "1206"}
_PKG_TOKEN_RE = re.compile(r"^(?:0201|0402|0603|0805|1206|1210|2010|2512)$")
_PWR_TOKEN_RE = re.compile(r"^\d+(?:/\d+|\.\d+)?W$")
_VOLT_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)?V$")
_RES_R_NOTATION_RE = re.compile(r"^(\d+)([RKMrkm])(\d+)$")
_RES_UNIT_RE = re.compile(r"^(\d+(?:\.\d+)?)(OHM|MΩ|ΜΩ|KOHM|MOHM|K|R|m|M)?$")
_ELEC_CAP_RE = re.compile(r"^(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)V$")
_BARE_DEC_RE = re.compile(r"^\.?\d+(?:\.\d+)?$")
_CAP_EMBED_RE = re.compile(r"^(\d+)([UNP])(\d+)$")
_CAP_UNIT_RE = re.compile(r"^(\d*\.?\d+)([UNPµΜ])(?:F)?$")
_CAP_EIA_RE = re.compile(r"^(\d{2})(\d)$")
_TOL_RE = re.compile(r"(?:^|[^0-9.])(0\.1|0\.25|0\.5|1|2|5|10|20)\s*%")
_WIN1252_MICRO_RE = re.compile(rb"(\d)\xb5(?=[FfHhOoVv\s\-]|$)")
_UNSAFE_XML_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_UNSAFE_XML_BYTES_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_BOM_TOKEN_SPLIT_RE = re.compile(r"[\s\-,;()（）±]+")


class EdaAuditError(ValueError):
    """Domain error for invalid paths, disallowed roots, corrupt containers, or unsupported formats."""


_LANE_INTERNAL_BLOCKED = frozenset(
    {
        "sessions",
        "history",
        "worktrees",
        ".git",
        ".pulsar",
        "agents.md",
        "claude.md",
        "soul.md",
        "memory.md",
        "identity.md",
        "user.md",
    }
)


class _LaneScopedRoots(list[Path]):
    """Allowed roots strictly scoped to a non-owner caller's lane_dir."""


def _check_lane_internal_blocked(
    norm_path: Path,
    lane_root: Path,
    *,
    enforce_lane_rules: bool = False,
) -> None:
    if not enforce_lane_rules and "PULSAR_EDA_ALLOWED_DIRS" in os.environ:
        return
    try:
        rel = Path(os.path.relpath(str(norm_path), str(lane_root)))
    except ValueError:
        return
    if rel.parts and rel.parts[0] != ".." and rel.parts[0].lower() in _LANE_INTERNAL_BLOCKED:
        raise EdaAuditError(
            f"access denied: internal lane entry '{rel.parts[0]}' is forbidden"
        )


def _validate_caller_lane_dir(raw_dir: str) -> Path:
    win = os.name == "nt"
    lane_s = raw_dir.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in {"\r", "\n"} for ch in lane_s):
        raise EdaAuditError("access denied: invalid control character in caller lane_dir")
    slash_norm = lane_s.replace("/", "\\")
    if slash_norm.startswith(("\\\\?\\", "\\\\.\\")) or lane_s.startswith(("\\\\", "//")):
        raise EdaAuditError("access denied: extended or UNC caller lane_dir is forbidden")
    if ".." in [p for p in re.split(r"[\\/]+", lane_s) if p]:
        raise EdaAuditError("access denied: path traversal in caller lane_dir is forbidden")
    if win and re.match(r"^[A-Za-z]:[\\/]", lane_s):
        import ntpath

        norm = ntpath.normpath(slash_norm)
        _, tail = ntpath.splitdrive(norm)
        if not tail.strip("\\"):
            raise EdaAuditError("access denied: drive root is forbidden as caller lane_dir")
        lane_path = Path(norm)
    elif not win and lane_s.startswith("/"):
        norm = os.path.normpath(lane_s)
        if norm == "/":
            raise EdaAuditError("access denied: filesystem root is forbidden as caller lane_dir")
        lane_path = Path(norm)
    else:
        raise EdaAuditError("access denied: caller lane_dir must be an absolute local path")
    if not lane_path.is_absolute() or lane_path.parent == lane_path:
        raise EdaAuditError("access denied: invalid caller lane_dir")
    blocked, _, reason = inspect_reparse_or_symlink(lane_path, is_windows=win)
    if blocked:
        raise EdaAuditError(f"access denied: unsafe caller lane_dir: {reason}")
    return lane_path.resolve()


def _resolve_allowed_roots(
    caller: Mapping[str, Any] | None = None,
    *,
    allow_unrestricted: bool = False,
    env: Mapping[str, str] | None = None,
) -> list[Path] | None:
    """Resolve allowed root directories (fail-closed unless explicitly opted out)."""
    env_map = os.environ if env is None else env
    env_present = "PULSAR_EDA_ALLOWED_DIRS" in env_map
    raw_env = str(env_map.get("PULSAR_EDA_ALLOWED_DIRS") or "")
    cleaned_env: list[Path] = []
    if env_present:
        parts = raw_env.split(";") if os.name == "nt" else re.split(r"[;:]", raw_env)
        cleaned_env = [Path(p.strip()).expanduser().resolve() for p in parts if p.strip()]
        if not cleaned_env:
            raise EdaAuditError("CONFIG_ERROR: PULSAR_EDA_ALLOWED_DIRS is set but empty (fail-closed)")

    raw_lane = caller.get("lane_dir") if caller else None
    if isinstance(raw_lane, str) and raw_lane.strip():
        return _LaneScopedRoots([_validate_caller_lane_dir(raw_lane)])

    if env_present:
        return cleaned_env

    if caller:
        raw_inbox = caller.get("inbox_dir")
        if isinstance(raw_inbox, str) and raw_inbox.strip():
            return [Path(raw_inbox.strip()).expanduser().resolve()]

    if allow_unrestricted or str(env_map.get("PULSAR_EDA_ALLOW_UNRESTRICTED") or "").strip() == "1":
        return None

    raise EdaAuditError(
        "CONFIG_ERROR: no allowed directories configured (fail-closed): set PULSAR_EDA_ALLOWED_DIRS, "
        "provide caller lane_dir/inbox_dir, or use CLI / PULSAR_EDA_ALLOW_UNRESTRICTED=1"
    )


def _normalize_platform_path(path: Path) -> Path:
    """Normalize macOS /tmp, /var, /etc mount symlinks without following user symlinks."""
    abs_p = Path(os.path.abspath(str(path.expanduser())))
    if sys.platform == "darwin":
        s = str(abs_p)
        for prefix in ("/tmp", "/var", "/etc"):  # noqa: S108 - macOS /private mount symlink
            if s == prefix or s.startswith(prefix + "/"):
                return Path("/private" + s)
    return abs_p


def _resolve_code_pkg_regex(
    raw_pattern: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> re.Pattern[str]:
    """Return compiled item-number-to-package regex (configurable via param or EDA_AUDIT_CODE_PKG_REGEX)."""
    env_map = os.environ if env is None else env
    pat_text = str(raw_pattern or "").strip() or str(env_map.get("EDA_AUDIT_CODE_PKG_REGEX") or "").strip()
    if not pat_text:
        return _CODE_PKG_RE
    try:
        compiled = re.compile(pat_text)
    except re.error as exc:
        raise EdaAuditError(f"CONFIG_ERROR: invalid EDA_AUDIT_CODE_PKG_REGEX: {exc}") from exc
    if compiled.groups < 1:
        raise EdaAuditError("CONFIG_ERROR: EDA_AUDIT_CODE_PKG_REGEX must contain at least one capturing group")
    return compiled


def _check_components_no_blocked_links(
    target: Path,
    *,
    anchor_root: Path | None = None,
    lstat_fn: Callable[[Path], Any] | None = None,
    is_windows: bool | None = None,
) -> None:
    if anchor_root is not None:
        rel = Path(os.path.relpath(str(target), str(anchor_root)))
        if rel.parts and rel.parts[0] == "..":
            raise EdaAuditError(f"access denied: path escapes allowed root: {target}")
        nodes: list[Path] = [anchor_root]
        cur = anchor_root
        if str(rel) != ".":
            for part in rel.parts:
                cur = cur / part
                nodes.append(cur)
    else:
        chain = [target, *target.parents]
        nodes = [node for node in reversed(chain) if node != node.parent]

    for node in nodes:
        blocked, st, reason = inspect_reparse_or_symlink(
            node, lstat_fn=lstat_fn, is_windows=is_windows
        )
        if blocked:
            raise EdaAuditError(f"access denied: {reason}")
        if st is None:
            break


def _validate_input_path(
    raw_path: str,
    allowed_roots: list[Path] | None,
    *,
    lstat_fn: Callable[[Path], Any] | None = None,
    is_windows: bool | None = None,
) -> Path:
    text = str(raw_path or "").strip()
    if not text or "\x00" in text:
        raise EdaAuditError("invalid or empty file path")
    if ".." in re.split(r"[\\/]+", text):
        raise EdaAuditError("path traversal ('..') is not permitted")

    norm_path = _normalize_platform_path(Path(text))
    # Intercept symlinks / Windows junctions / reparse points BEFORE calling resolve().
    anchor_root: Path | None = None
    if allowed_roots is not None:
        for root in allowed_roots:
            root_norm = _normalize_platform_path(root)
            if norm_path.is_relative_to(root_norm):
                anchor_root = root_norm
                break
        if anchor_root is None:
            blocked, _, reason = inspect_reparse_or_symlink(
                norm_path, lstat_fn=lstat_fn, is_windows=is_windows
            )
            if blocked:
                raise EdaAuditError(f"access denied: {reason}")
            raise EdaAuditError("access denied: path is outside allowed directories")
        _check_lane_internal_blocked(
            norm_path,
            anchor_root,
            enforce_lane_rules=isinstance(allowed_roots, _LaneScopedRoots),
        )

    _check_components_no_blocked_links(
        norm_path,
        anchor_root=anchor_root,
        lstat_fn=lstat_fn,
        is_windows=is_windows,
    )

    path = norm_path.resolve()
    if allowed_roots is not None:
        if not any(path.is_relative_to(root) for root in allowed_roots):
            raise EdaAuditError("access denied: path is outside allowed directories")
    if not path.is_file():
        raise EdaAuditError(f"file not found: {path.name}")
    return path


def _read_bounded_file(path: Path, limit: int = MAX_INPUT_BYTES) -> bytes:
    with path.open("rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise EdaAuditError(f"file exceeds {limit // (1024 * 1024)} MiB limit")
    return data


def _read_zip_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    if info.file_size > limit:
        raise EdaAuditError(f"archive member exceeds {max(1, limit // (1024 * 1024))} MiB limit")
    with zf.open(info, "r") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise EdaAuditError(f"archive member exceeds {max(1, limit // (1024 * 1024))} MiB limit")
    return data


def _detect_xml_encoding(xml_bytes: bytes) -> str:
    if xml_bytes.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return "utf-32"
    if xml_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    if xml_bytes.startswith(b"\x00<"):
        return "utf-16-be"
    if xml_bytes.startswith(b"<\x00"):
        return "utf-16-le"
    return "utf-8"


def _safe_xml_fromstring(xml_bytes: bytes) -> ET.Element:
    if len(xml_bytes) > MAX_XML_BYTES:
        raise EdaAuditError(f"XML exceeds {MAX_XML_BYTES // (1024 * 1024)} MiB limit")
    text = xml_bytes.decode(_detect_xml_encoding(xml_bytes), errors="ignore")
    if _UNSAFE_XML_DECL_RE.search(text) or _UNSAFE_XML_BYTES_RE.search(xml_bytes.replace(b"\x00", b"")):
        raise EdaAuditError("XML DOCTYPE/ENTITY declarations are forbidden")
    return ET.fromstring(xml_bytes)


def _read_chain(
    start: int,
    table: list[int],
    sector_size: int,
    get_sector: Callable[[int], bytes | None],
    max_bytes: int,
    *,
    exact_size: int | None = None,
) -> bytes:
    out = bytearray()
    cur = start
    visited: set[int] = set()
    steps = 0
    cap = max_bytes + sector_size
    while cur < _DIFAT_SECT:
        if cur in visited or steps >= MAX_FAT_CHAIN_STEPS:
            raise EdaAuditError("corrupt OLE2 allocation chain (cycle or excessive length)")
        visited.add(cur)
        chunk = get_sector(cur)
        if chunk is None:
            raise EdaAuditError(f"corrupt OLE2 chain: missing sector {cur}")
        out.extend(chunk)
        if len(out) > cap:
            raise EdaAuditError(f"OLE2 stream exceeds {max(1, max_bytes // (1024 * 1024))} MiB limit")
        if cur >= len(table):
            raise EdaAuditError(f"corrupt OLE2 chain: sector {cur} beyond allocation table")
        cur = table[cur]
        steps += 1
    if cur not in (_END_OF_CHAIN, _FREE_SECT):
        raise EdaAuditError(f"corrupt OLE2 chain terminator: 0x{cur:08X}")
    if exact_size is not None and len(out) < exact_size:
        raise EdaAuditError("truncated OLE2 stream payload")
    return bytes(out[:exact_size]) if exact_size is not None else bytes(out[:max_bytes])


class _Ole2Reader:
    """Minimal pure-stdlib MS-CFB (OLE2) reader for Altium and BIFF8 files."""

    def __init__(self, data: bytes) -> None:
        if len(data) < 512 or data[:8] != _OLE_MAGIC:
            raise EdaAuditError("not a valid OLE2 compound file")
        self._data = data
        self._major = struct.unpack_from("<H", data, 0x1A)[0]
        byte_order = struct.unpack_from("<H", data, 0x1C)[0]
        sector_shift = struct.unpack_from("<H", data, 0x1E)[0]
        mini_shift = struct.unpack_from("<H", data, 0x20)[0]
        if byte_order != 0xFFFE:
            raise EdaAuditError("unsupported OLE2 byte order")
        if (self._major == 3 and sector_shift != 9) or (self._major == 4 and sector_shift != 12) or self._major not in (3, 4):
            raise EdaAuditError("unsupported OLE2 version or sector geometry")
        if mini_shift != 6:
            raise EdaAuditError("unsupported OLE2 mini-sector shift")
        self._sector_size = 1 << sector_shift
        self._mini_size = 1 << mini_shift
        self._total_sectors = max(0, (len(data) - self._sector_size) // self._sector_size)
        self._num_fat = struct.unpack_from("<I", data, 0x2C)[0]
        self._first_dir = struct.unpack_from("<I", data, 0x30)[0]
        self._mini_cutoff = struct.unpack_from("<I", data, 0x38)[0]
        self._first_minifat = struct.unpack_from("<I", data, 0x3C)[0]
        self._num_minifat = struct.unpack_from("<I", data, 0x40)[0]
        self._first_difat = struct.unpack_from("<I", data, 0x44)[0]
        self._num_difat = struct.unpack_from("<I", data, 0x48)[0]
        if self._num_fat > self._total_sectors or self._num_difat > self._total_sectors:
            raise EdaAuditError("corrupt OLE2 header: FAT/DIFAT count exceeds file size")

        self._fat = self._load_fat()
        self._entries = self._load_directory()
        self._paths: dict[tuple[str, ...], int] = {}
        self._build_tree()
        self._minifat = self._load_minifat()
        self._ministream: bytes | None = None

    def _get_sector(self, sid: int) -> bytes | None:
        if sid < 0 or sid >= self._total_sectors:
            return None
        off = (sid + 1) * self._sector_size
        return self._data[off : off + self._sector_size]

    def _load_fat(self) -> list[int]:
        difat = list(struct.unpack_from("<109I", self._data, 0x4C))
        cur = self._first_difat
        per_sector = (self._sector_size // 4) - 1
        seen_difat: set[int] = set()
        for _ in range(self._num_difat):
            if cur in (_END_OF_CHAIN, _FREE_SECT):
                break
            if cur in seen_difat or cur >= self._total_sectors:
                raise EdaAuditError("corrupt OLE2 DIFAT chain")
            seen_difat.add(cur)
            sec = self._get_sector(cur)
            if sec is None or len(sec) < self._sector_size:
                raise EdaAuditError("truncated OLE2 DIFAT sector")
            vals = struct.unpack_from(f"<{per_sector + 1}I", sec, 0)
            difat.extend(vals[:-1])
            cur = vals[-1]

        fat: list[int] = []
        seen_fat: set[int] = set()
        for sid in difat[: self._num_fat]:
            if sid == _FREE_SECT:
                continue
            if sid >= self._total_sectors or sid in seen_fat:
                raise EdaAuditError("corrupt OLE2 FAT sector reference (duplicate or out of range)")
            seen_fat.add(sid)
            sec = self._get_sector(sid)
            if sec is None:
                raise EdaAuditError("truncated OLE2 FAT sector")
            fat.extend(struct.unpack_from(f"<{len(sec) // 4}I", sec, 0))
        return fat

    def _load_directory(self) -> list[dict[str, Any]]:
        raw = _read_chain(
            self._first_dir, self._fat, self._sector_size, self._get_sector, MAX_STREAM_BYTES
        )
        entries: list[dict[str, Any]] = []
        total = min(len(raw) // 128, MAX_DIR_ENTRIES)
        for idx in range(total):
            off = idx * 128
            name_len = struct.unpack_from("<H", raw, off + 64)[0]
            obj_type = raw[off + 66]
            left, right, child = struct.unpack_from("<III", raw, off + 68)
            start_sec = struct.unpack_from("<I", raw, off + 116)[0]
            size = struct.unpack_from("<Q", raw, off + 120)[0]
            if self._major == 3:
                size &= 0xFFFFFFFF
            name = ""
            if 2 <= name_len <= 64 and name_len % 2 == 0:
                name = raw[off : off + name_len - 2].decode("utf-16le", errors="replace")
            entries.append(
                {
                    "name": name,
                    "type": obj_type,
                    "left": left,
                    "right": right,
                    "child": child,
                    "start": start_sec,
                    "size": size,
                }
            )
        return entries

    def _build_tree(self) -> None:
        if not self._entries:
            return
        root = self._entries[0]
        if root["type"] != 5:
            raise EdaAuditError("corrupt OLE2 directory: entry 0 is not Root Entry")
        if root["child"] == _NO_STREAM:
            return
        stack: list[tuple[int, tuple[str, ...]]] = [(root["child"], ())]
        seen: set[int] = set()
        while stack:
            idx, prefix = stack.pop()
            if idx == _NO_STREAM or idx >= len(self._entries) or idx in seen:
                continue
            seen.add(idx)
            ent = self._entries[idx]
            if ent["right"] != _NO_STREAM:
                stack.append((ent["right"], prefix))
            if ent["type"] in (1, 2) and ent["name"]:
                path = (*prefix, ent["name"].lower())
                if path in self._paths:
                    raise EdaAuditError(f"ambiguous duplicate OLE2 entry: {'/'.join(path)}")
                self._paths[path] = idx
                if ent["type"] == 1 and ent["child"] != _NO_STREAM:
                    stack.append((ent["child"], path))
            if ent["left"] != _NO_STREAM:
                stack.append((ent["left"], prefix))

    def _load_minifat(self) -> list[int]:
        if self._num_minifat == 0 or self._first_minifat >= _DIFAT_SECT:
            return []
        if self._num_minifat > self._total_sectors:
            raise EdaAuditError("corrupt OLE2 header: MiniFAT count exceeds file size")
        raw = _read_chain(
            self._first_minifat, self._fat, self._sector_size, self._get_sector, MAX_STREAM_BYTES
        )
        return list(struct.unpack_from(f"<{len(raw) // 4}I", raw, 0))

    def _get_ministream(self) -> bytes:
        if self._ministream is None:
            root = self._entries[0]
            limit = int(root["size"])
            if limit > MAX_STREAM_BYTES:
                raise EdaAuditError("OLE2 MiniStream exceeds limit")
            if limit == 0 or root["start"] >= _DIFAT_SECT:
                self._ministream = b""
            else:
                self._ministream = _read_chain(
                    root["start"], self._fat, self._sector_size, self._get_sector, limit, exact_size=limit
                )
        return self._ministream

    def exists(self, *parts: str) -> bool:
        return tuple(p.lower() for p in parts) in self._paths

    def read_stream(self, *parts: str, max_bytes: int = MAX_STREAM_BYTES) -> bytes:
        idx = self._paths.get(tuple(p.lower() for p in parts))
        if idx is None:
            raise EdaAuditError(f"OLE2 stream not found: {'/'.join(parts)}")
        ent = self._entries[idx]
        if ent["type"] != 2:
            raise EdaAuditError(f"OLE2 path is not a stream: {'/'.join(parts)}")
        size = int(ent["size"])
        if size > max_bytes:
            raise EdaAuditError(f"OLE2 stream exceeds {max(1, max_bytes // (1024 * 1024))} MiB limit")
        if size == 0:
            return b""
        if size < self._mini_cutoff:
            ms = self._get_ministream()

            def _get_mini(sid: int) -> bytes | None:
                off = sid * self._mini_size
                return ms[off : off + self._mini_size] if off >= 0 and off + self._mini_size <= len(ms) else None

            return _read_chain(
                ent["start"], self._minifat, self._mini_size, _get_mini, size, exact_size=size
            )
        return _read_chain(
            ent["start"], self._fat, self._sector_size, self._get_sector, size, exact_size=size
        )


class _BiffCursor:
    """Cursor across a BIFF8 record and its immediately following CONTINUE records."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self._ci = 0
        self._pos = 0

    def _ensure_chunk(self) -> bool:
        while self._ci < len(self._chunks) and self._pos >= len(self._chunks[self._ci]):
            self._ci += 1
            self._pos = 0
        return self._ci < len(self._chunks)

    def read_bytes(self, count: int) -> bytes:
        out = bytearray()
        need = count
        while need > 0 and self._ensure_chunk():
            chunk = self._chunks[self._ci]
            take = min(need, len(chunk) - self._pos)
            out.extend(chunk[self._pos : self._pos + take])
            self._pos += take
            need -= take
        return bytes(out)

    def skip_bytes(self, count: int) -> None:
        need = count
        while need > 0 and self._ensure_chunk():
            chunk = self._chunks[self._ci]
            take = min(need, len(chunk) - self._pos)
            self._pos += take
            need -= take

    def read_string(self, char_count: int, is_utf16: bool) -> str:
        parts: list[str] = []
        remaining = char_count
        high = is_utf16
        while remaining > 0 and self._ensure_chunk():
            chunk = self._chunks[self._ci]
            if self._pos == 0 and self._ci > 0:
                high = bool(chunk[0] & 0x01)
                self._pos = 1
            bpc = 2 if high else 1
            avail_chars = (len(chunk) - self._pos) // bpc
            if avail_chars <= 0:
                self._ci += 1
                self._pos = 0
                continue
            take = min(remaining, avail_chars)
            raw = chunk[self._pos : self._pos + take * bpc]
            self._pos += take * bpc
            remaining -= take
            parts.append(raw.decode("utf-16le" if high else "latin1", errors="replace"))
        return "".join(parts)


def _decode_rk(rk: int) -> int | float:
    if rk & 0x02:
        val = rk >> 2
        if rk & 0x80000000:
            val -= 1 << 30
        out: int | float = val
    else:
        out = struct.unpack("<d", struct.pack("<II", 0, rk & 0xFFFFFFFC))[0]
    if rk & 0x01:
        out = out / 100.0
    return out


def _iter_biff_records(stream: bytes) -> list[tuple[int, bytes]]:
    recs: list[tuple[int, bytes]] = []
    pos = 0
    total = len(stream)
    while pos < total:
        if pos + 4 > total:
            raise EdaAuditError("truncated BIFF8 record header")
        rec_id, rec_len = struct.unpack_from("<HH", stream, pos)
        pos += 4
        if pos + rec_len > total:
            raise EdaAuditError(f"truncated BIFF8 record 0x{rec_id:04X}")
        recs.append((rec_id, stream[pos : pos + rec_len]))
        pos += rec_len
    return recs


def _parse_biff8_sst(records: list[tuple[int, bytes]], start_idx: int) -> list[str]:
    chunks = [records[start_idx][1]]
    idx = start_idx + 1
    while idx < len(records) and records[idx][0] == 0x003C:
        chunks.append(records[idx][1])
        idx += 1
    cur = _BiffCursor(chunks)
    hdr = cur.read_bytes(8)
    if len(hdr) < 8:
        raise EdaAuditError("truncated BIFF8 SST header")
    _, unique_count = struct.unpack("<II", hdr)
    out: list[str] = []
    for _ in range(min(unique_count, 500_000)):
        shdr = cur.read_bytes(3)
        if len(shdr) < 3:
            raise EdaAuditError("truncated BIFF8 SST string entry")
        cch, flags = struct.unpack("<HB", shdr)
        rich_runs = 0
        if flags & 0x08:
            rb = cur.read_bytes(2)
            rich_runs = struct.unpack("<H", rb)[0] if len(rb) == 2 else 0
        ext_len = 0
        if flags & 0x04:
            eb = cur.read_bytes(4)
            ext_len = struct.unpack("<I", eb)[0] if len(eb) == 4 else 0
        out.append(cur.read_string(cch, bool(flags & 0x01)))
        if rich_runs:
            cur.skip_bytes(rich_runs * 4)
        if ext_len:
            cur.skip_bytes(ext_len)
    return out


def _decode_biff8_str_chunks(chunks: list[bytes]) -> str:
    cur = _BiffCursor(chunks)
    hdr = cur.read_bytes(3)
    if len(hdr) < 3:
        return ""
    cch, flags = struct.unpack("<HB", hdr)
    return cur.read_string(cch, bool(flags & 0x01))


def _decode_boundsheet_name(payload: bytes) -> str:
    if len(payload) < 8:
        return ""
    cch = payload[6]
    high = bool(payload[7] & 0x01)
    raw = payload[8 : 8 + cch * (2 if high else 1)]
    return raw.decode("utf-16le" if high else "latin1", errors="replace")


def _decode_biff8_cell(
    rec_id: int,
    payload: bytes,
    sst: list[str],
    cells: dict[tuple[int, int], Any],
) -> tuple[int, int] | None:
    def _chk_col(col: int) -> None:
        if col >= MAX_BOM_COLS:
            raise EdaAuditError(f"BOM column count exceeds {MAX_BOM_COLS} limit")

    if rec_id == 0x00FD and len(payload) >= 10:  # LABELSST
        row, col, _, sst_idx = struct.unpack_from("<HHHI", payload, 0)
        _chk_col(col)
        if sst_idx >= len(sst):
            raise EdaAuditError(f"BIFF8 SST index {sst_idx} out of range")
        cells[(row, col)] = sst[sst_idx]
    elif rec_id == 0x0204 and len(payload) >= 9:  # LABEL
        row, col, _ = struct.unpack_from("<HHH", payload, 0)
        _chk_col(col)
        cells[(row, col)] = _decode_biff8_str_chunks([payload[6:]])
    elif rec_id == 0x0203 and len(payload) >= 14:  # NUMBER
        row, col, _, val = struct.unpack_from("<HHHd", payload, 0)
        _chk_col(col)
        cells[(row, col)] = val
    elif rec_id == 0x027E and len(payload) >= 10:  # RK
        row, col, _, rk = struct.unpack_from("<HHHI", payload, 0)
        _chk_col(col)
        cells[(row, col)] = _decode_rk(rk)
    elif rec_id == 0x00BD and len(payload) >= 6:  # MULRK
        row, col_first = struct.unpack_from("<HH", payload, 0)
        col_last = struct.unpack_from("<H", payload, len(payload) - 2)[0]
        _chk_col(col_last)
        off = 4
        for col in range(col_first, col_last + 1):
            if off + 6 > len(payload) - 2:
                break
            _, rk = struct.unpack_from("<HI", payload, off)
            cells[(row, col)] = _decode_rk(rk)
            off += 6
    elif rec_id == 0x0205 and len(payload) >= 8:  # BOOLERR
        row, col, _, val, is_err = struct.unpack_from("<HHHBB", payload, 0)
        _chk_col(col)
        cells[(row, col)] = "" if is_err else bool(val)
    elif rec_id == 0x0006 and len(payload) >= 14:  # FORMULA
        row, col, _ = struct.unpack_from("<HHH", payload, 0)
        _chk_col(col)
        res = payload[6:14]
        if res[6:8] == b"\xff\xff":
            if res[0] == 0:
                return (row, col)
            cells[(row, col)] = bool(res[2]) if res[0] == 1 else ""
        else:
            cells[(row, col)] = struct.unpack("<d", res)[0]
    return None


def _read_biff8_rows(data: bytes) -> tuple[list[list[Any]], dict[str, Any]]:
    ole = _Ole2Reader(data)
    if not ole.exists("Workbook"):
        if ole.exists("Book"):
            raise EdaAuditError("unsupported legacy BIFF5 .xls ('Book' stream); save as BIFF8 .xls or .xlsx")
        raise EdaAuditError("no Workbook stream found in .xls file")

    stream = ole.read_stream("Workbook")
    recs = _iter_biff_records(stream)
    sst: list[str] = []
    worksheets: list[tuple[int, str, bool]] = []
    for idx, (rec_id, payload) in enumerate(recs):
        if rec_id == 0x000A:  # EOF of workbook globals
            break
        if rec_id == 0x00FC and not sst:
            sst = _parse_biff8_sst(recs, idx)
        elif rec_id == 0x0085 and len(payload) >= 8:  # BOUNDSHEET
            bof_off, grbit, dt = struct.unpack_from("<I", payload, 0)[0], payload[4], payload[5]
            if dt == 0x00:  # worksheet
                hidden = bool(grbit & 0x03)
                worksheets.append((bof_off, _decode_boundsheet_name(payload), hidden))

    if not worksheets:
        raise EdaAuditError("no worksheet found in .xls file")
    visible = [ws for ws in worksheets if not ws[2]]
    sheet_bof_pos, sheet_name, _ = visible[0] if visible else worksheets[0]
    if sheet_bof_pos >= len(stream):
        raise EdaAuditError("invalid BOUNDSHEET offset in .xls file")

    sheet_recs = _iter_biff_records(stream[sheet_bof_pos:])
    if not sheet_recs or sheet_recs[0][0] != 0x0809 or len(sheet_recs[0][1]) < 4:
        raise EdaAuditError("missing worksheet BOF record in .xls file")
    _, dt = struct.unpack_from("<HH", sheet_recs[0][1], 0)
    if dt != 0x0010:
        raise EdaAuditError("BOUNDSHEET offset does not point to a worksheet")

    cells: dict[tuple[int, int], Any] = {}
    pending_formula: tuple[int, int] | None = None
    truncated = False
    i = 0
    while i < len(sheet_recs):
        rec_id, payload = sheet_recs[i]
        if rec_id == 0x000A:
            break
        if rec_id in (0x04BC, 0x0221, 0x0236):  # SHRFMLA / ARRAY / TABLE
            i += 1
            continue
        if rec_id == 0x0207 and pending_formula is not None:  # STRING (+ CONTINUE)
            chunks = [payload]
            while i + 1 < len(sheet_recs) and sheet_recs[i + 1][0] == 0x003C:
                i += 1
                chunks.append(sheet_recs[i][1])
            cells[pending_formula] = _decode_biff8_str_chunks(chunks)
            pending_formula = None
            i += 1
            continue
        pending_formula = _decode_biff8_cell(rec_id, payload, sst, cells)
        i += 1

    if not cells:
        return [], {"sheet_name": sheet_name, "sheet_count": len(worksheets), "truncated": False}
    raw_max_row = max(r for r, _ in cells) + 1
    if raw_max_row > MAX_BOM_ROWS:
        truncated = True
    max_row = min(raw_max_row, MAX_BOM_ROWS)
    max_col = max(c for _, c in cells) + 1
    if max_col > MAX_BOM_COLS:
        raise EdaAuditError(f"BOM column count exceeds {MAX_BOM_COLS} limit")
    rows = [[cells.get((r, c), "") for c in range(max_col)] for r in range(max_row)]
    return rows, {"sheet_name": sheet_name, "sheet_count": len(worksheets), "truncated": truncated}


def _col_letters_to_idx(ref: str) -> int:
    col = 0
    for ch in ref:
        if "A" <= ch <= "Z":
            col = col * 26 + (ord(ch) - ord("A") + 1)
        elif "a" <= ch <= "z":
            col = col * 26 + (ord(ch) - ord("a") + 1)
        else:
            break
    return max(0, col - 1)


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _extract_xlsx_text_skip_phonetic(elem: ET.Element) -> str:
    parts: list[str] = []
    for child in elem:
        name = _strip_ns(child.tag)
        if name == "rPh":  # phonetic ruby guide
            continue
        if name == "t" and child.text:
            parts.append(child.text)
        elif name == "r":
            for sub in child:
                if _strip_ns(sub.tag) == "t" and sub.text:
                    parts.append(sub.text)
    return "".join(parts)


def _first_xlsx_sheet_path(zf: zipfile.ZipFile, names: dict[str, str]) -> tuple[str, str, int]:
    sheet_keys = [k for k in names if k.startswith("xl/worksheets/sheet") and k.endswith(".xml")]
    if not sheet_keys:
        raise EdaAuditError("no worksheet XML found in .xlsx file")

    def _nat_key(k: str) -> tuple[int, str]:
        m = re.search(r"sheet(\d+)\.xml$", k)
        return (int(m.group(1)) if m else 10**9, k)

    sheet_keys.sort(key=_nat_key)
    sheet_name = ""
    if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
        try:
            wb_root = _safe_xml_fromstring(_read_zip_member(zf, zf.getinfo(names["xl/workbook.xml"]), MAX_XML_BYTES))
            rel_root = _safe_xml_fromstring(
                _read_zip_member(zf, zf.getinfo(names["xl/_rels/workbook.xml.rels"]), MAX_XML_BYTES)
            )
            rel_map = {
                el.attrib.get("Id", ""): el.attrib.get("Target", "")
                for el in rel_root
                if _strip_ns(el.tag) == "Relationship"
            }
            for el in wb_root.iter():
                if _strip_ns(el.tag) == "sheet" and el.attrib.get("state", "visible") == "visible":
                    rid = next((v for k, v in el.attrib.items() if k.endswith("}id") or k == "id"), "")
                    tgt = rel_map.get(rid, "").lstrip("/").lower()
                    if tgt and not tgt.startswith("xl/"):
                        tgt = f"xl/{tgt}"
                    if tgt in names:
                        return names[tgt], el.attrib.get("name", ""), len(sheet_keys)
        except EdaAuditError:
            pass
    return names[sheet_keys[0]], sheet_name, len(sheet_keys)


def _read_xlsx_rows(data: bytes) -> tuple[list[list[Any]], dict[str, Any]]:
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        names = {n.lower(): n for n in zf.namelist()}
        sst: list[str] = []
        if "xl/sharedstrings.xml" in names:
            sroot = _safe_xml_fromstring(
                _read_zip_member(zf, zf.getinfo(names["xl/sharedstrings.xml"]), MAX_XML_BYTES)
            )
            for si in sroot:
                sst.append(_extract_xlsx_text_skip_phonetic(si))
        sheet_path, sheet_name, sheet_count = _first_xlsx_sheet_path(zf, names)
        root = _safe_xml_fromstring(_read_zip_member(zf, zf.getinfo(sheet_path), MAX_XML_BYTES))

    rows: list[list[Any]] = []
    truncated = False
    for row_el in root.iter():
        if _strip_ns(row_el.tag) != "row":
            continue
        row_map: dict[int, Any] = {}
        last_col = -1
        for c_el in row_el:
            if _strip_ns(c_el.tag) != "c":
                continue
            ref = c_el.attrib.get("r", "")
            col = _col_letters_to_idx(ref) if ref else (last_col + 1)
            if col >= MAX_BOM_COLS:
                raise EdaAuditError(f"BOM column count exceeds {MAX_BOM_COLS} limit")
            last_col = max(last_col, col)
            ctype = c_el.attrib.get("t", "")
            val: Any = ""
            if ctype == "inlineStr":
                is_el = next((ch for ch in c_el if _strip_ns(ch.tag) == "is"), None)
                val = _extract_xlsx_text_skip_phonetic(is_el) if is_el is not None else ""
            else:
                v_el = next((ch for ch in c_el if _strip_ns(ch.tag) == "v"), None)
                if v_el is not None and v_el.text is not None:
                    if ctype == "s":
                        try:
                            idx = int(v_el.text)
                        except ValueError as exc:
                            raise EdaAuditError(f"invalid XLSX sharedStrings index: {v_el.text!r}") from exc
                        if not (0 <= idx < len(sst)):
                            raise EdaAuditError(f"XLSX sharedStrings index out of range: {idx}")
                        val = sst[idx]
                    elif ctype == "str":
                        val = v_el.text
                    else:
                        try:
                            val = float(v_el.text)
                        except ValueError:
                            val = v_el.text
            row_map[col] = val
        rows.append([row_map.get(c, "") for c in range(max(row_map) + 1)] if row_map else [])
        if len(rows) >= MAX_BOM_ROWS:
            truncated = True
            break
    return rows, {"sheet_name": sheet_name, "sheet_count": sheet_count, "truncated": truncated}


def _read_delimited_rows(data: bytes, suffix: str) -> tuple[list[list[Any]], dict[str, Any]]:
    text: str | None = None
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    else:
        for enc in ("utf-8-sig", "gb18030"):
            try:
                text = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
    if text is None:
        text = data.decode("utf-8", errors="replace")
    delim = "\t" if suffix == ".tsv" else ","
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    rows: list[list[Any]] = []
    truncated = False
    for row in reader:
        if len(row) > MAX_BOM_COLS:
            raise EdaAuditError(f"BOM column count exceeds {MAX_BOM_COLS} limit")
        rows.append(row)
        if len(rows) >= MAX_BOM_ROWS:
            truncated = True
            break
    return rows, {"sheet_name": "", "sheet_count": 1, "truncated": truncated}


def _load_bom_rows(bom_path: Path) -> tuple[list[list[Any]], dict[str, Any]]:
    data = _read_bounded_file(bom_path)
    suffix = bom_path.suffix.lower()
    if suffix == ".xls":
        return _read_biff8_rows(data)
    if suffix == ".xlsx":
        return _read_xlsx_rows(data)
    if suffix in (".csv", ".tsv"):
        return _read_delimited_rows(data, suffix)
    raise EdaAuditError(f"unsupported BOM file extension: {suffix}")


def _decode_altium_text(chunk: bytes) -> str:
    try:
        return chunk.decode("utf-8")
    except UnicodeDecodeError:
        patched = _WIN1252_MICRO_RE.sub(lambda m: m.group(1) + b"\xc2\xb5", chunk)
        try:
            return patched.decode("utf-8")
        except UnicodeDecodeError:
            return patched.decode("gb18030", errors="replace")


def _decode_altium_records(data: bytes) -> list[dict[str, str]]:
    pos = 0
    total = len(data)
    out: list[dict[str, str]] = []
    while pos + 4 <= total:
        raw_hdr = int.from_bytes(data[pos : pos + 4], "little")
        ln = raw_hdr & 0x00FFFFFF
        flags = (raw_hdr >> 24) & 0xFF
        pos += 4
        if ln == 0 or pos + ln > total:
            break
        raw_chunk = data[pos : pos + ln]
        pos += ln
        if flags & 0x01:
            continue  # binary payload record
        text = _decode_altium_text(raw_chunk.rstrip(b"\x00"))
        rec: dict[str, str] = {}
        for part in text.split("|"):
            if "=" in part:
                k, v = part.split("=", 1)
                rec[k] = v
        # Prefer Altium 18+ %UTF8% shadow keys when present.
        for key in ("TEXT", "NAME", "COMMENT", "SOURCEDESIGNATOR", "PATTERN", "COMPONENTDESCRIPTION"):
            if val := rec.get(f"%UTF8%{key}"):
                rec[key] = val
        out.append(rec)
    return out


def _is_macos_junk(member_name: str) -> bool:
    norm = member_name.replace("\\", "/")
    parts = norm.split("/")
    return "__MACOSX" in parts or parts[-1].startswith("._")


def _extract_sch_and_pcb_bytes(
    sch_path: Path,
    pcb_path: Path | None,
) -> tuple[bytes, str, bytes | None, str | None]:
    pcb_bytes: bytes | None = None
    pcb_name: str | None = None
    if sch_path.suffix.lower() == ".zip":
        zip_data = _read_bounded_file(sch_path)
        with zipfile.ZipFile(io.BytesIO(zip_data), "r") as zf:
            infos = [i for i in zf.infolist() if not i.is_dir() and not _is_macos_junk(i.filename)]
            sch_infos = [i for i in infos if i.filename.lower().endswith(".schdoc")]
            pcb_infos = [i for i in infos if i.filename.lower().endswith(".pcbdoc")]
            if not sch_infos:
                raise EdaAuditError("no .SchDoc found inside archive")
            sch_bytes = _read_zip_member(zf, sch_infos[0], MAX_STREAM_BYTES)
            sch_name = Path(sch_infos[0].filename).name
            if pcb_path is None and pcb_infos:
                pcb_bytes = _read_zip_member(zf, pcb_infos[0], MAX_STREAM_BYTES)
                pcb_name = Path(pcb_infos[0].filename).name
    else:
        sch_bytes = _read_bounded_file(sch_path)
        sch_name = sch_path.name

    if pcb_path is not None:
        pcb_bytes = _read_bounded_file(pcb_path)
        pcb_name = pcb_path.name
    return sch_bytes, sch_name, pcb_bytes, pcb_name


def _parse_schdoc(sch_bytes: bytes) -> dict[str, Any]:
    ole = _Ole2Reader(sch_bytes)
    records = _decode_altium_records(ole.read_stream("FileHeader"))
    if not records:
        raise EdaAuditError("empty Altium FileHeader stream")

    body = records[1:]
    comps: dict[int, dict[str, Any]] = {}
    for idx, rec in enumerate(body):
        if rec.get("RECORD") == "1":
            comps[idx] = {
                "libref": rec.get("LIBREFERENCE", "").strip(),
                "part_id": rec.get("CURRENTPARTID", "1").strip(),
                "raw_designator": "",
                "comment": "",
            }

    for rec in body:
        oi = rec.get("OWNERINDEX", "").strip()
        if not _INT_RE.fullmatch(oi):
            continue
        owner = int(oi)
        if owner not in comps:
            continue
        comp = comps[owner]
        rtype = rec.get("RECORD")
        if rtype == "34":
            comp["raw_designator"] = rec.get("TEXT", "").strip()
        elif rtype == "41" and rec.get("NAME", "").strip() == "Comment":
            comp["comment"] = rec.get("TEXT", "").strip()

    by_norm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for comp in comps.values():
        raw_d = comp["raw_designator"].upper()
        if not raw_d:
            continue
        norm_d = raw_d.strip("*")
        comp["norm_designator"] = norm_d
        comp["starred"] = raw_d.startswith("*") or raw_d.endswith("*")
        by_norm[norm_d].append(comp)

    conflicts: list[dict[str, Any]] = []
    multi_parts: list[dict[str, Any]] = []
    for norm_d, items in sorted(by_norm.items()):
        if len(items) < 2:
            continue
        raw_set = sorted({i["raw_designator"].upper() for i in items})
        comment_set = sorted({i["comment"] for i in items})
        part_ids = {i["part_id"] for i in items}
        librefs = {i["libref"] for i in items}
        if len(raw_set) > 1:
            conflicts.append(
                {"designator": norm_d, "raw_designators": raw_set, "comments": comment_set, "kind": "variant_or_option"}
            )
        elif len(part_ids) > 1 and len(librefs) == 1:
            multi_parts.append({"designator": norm_d, "part_ids": sorted(part_ids), "comments": comment_set})
        elif len(comment_set) > 1:
            conflicts.append(
                {"designator": norm_d, "raw_designators": raw_set, "comments": comment_set, "kind": "comment_mismatch"}
            )
        else:
            conflicts.append(
                {"designator": norm_d, "raw_designators": raw_set, "comments": comment_set, "kind": "exact_duplicate"}
            )

    net_labels = sorted({r.get("TEXT", "").strip() for r in body if r.get("RECORD") == "25" and r.get("TEXT", "").strip()})
    power_ports = sorted({r.get("TEXT", "").strip() for r in body if r.get("RECORD") == "17" and r.get("TEXT", "").strip()})
    return {
        "record_count": len(records),
        "symbol_instance_count": len(comps),
        "unique_designator_count": len(by_norm),
        "by_designator": dict(by_norm),
        "designator_conflicts": conflicts,
        "multi_part_components": multi_parts,
        "net_labels": net_labels,
        "power_ports": power_ports,
    }


def _parse_pcbdoc(pcb_bytes: bytes) -> tuple[dict[str, dict[str, str]], list[str]]:
    ole = _Ole2Reader(pcb_bytes)
    if not ole.exists("Components6", "Data"):
        raise EdaAuditError("Components6/Data stream not found in .PcbDoc")
    records = _decode_altium_records(ole.read_stream("Components6", "Data"))
    out: dict[str, dict[str, str]] = {}
    dups: list[str] = []
    for rec in records:
        raw_d = rec.get("SOURCEDESIGNATOR", "").strip().upper()
        if not raw_d:
            continue
        norm_d = raw_d.strip("*")
        if norm_d in out:
            dups.append(norm_d)
        out[norm_d] = {
            "raw_designator": raw_d,
            "pattern": rec.get("PATTERN", "").strip(),
            "comment": rec.get("COMMENT", "").strip(),
        }
    return out, sorted(set(dups))


def _inspect_altium_payload(
    sch_raw: str,
    pcb_raw: str | None = None,
    *,
    allowed_roots: list[Path] | None = None,
) -> dict[str, Any]:
    sch_path = _validate_input_path(sch_raw, allowed_roots)
    pcb_path = _validate_input_path(pcb_raw, allowed_roots) if pcb_raw else None
    sch_bytes, sch_name, pcb_bytes, pcb_name = _extract_sch_and_pcb_bytes(sch_path, pcb_path)
    sch = _parse_schdoc(sch_bytes)

    result: dict[str, Any] = {
        "ok": True,
        "sch_file": sch_name,
        "pcb_file": pcb_name,
        "record_count": sch["record_count"],
        "symbol_instance_count": sch["symbol_instance_count"],
        "unique_designator_count": sch["unique_designator_count"],
        "net_label_count": len(sch["net_labels"]),
        "net_labels": sch["net_labels"],
        "power_ports": sch["power_ports"],
        "designator_conflicts": sch["designator_conflicts"],
        "multi_part_components": sch["multi_part_components"],
    }
    if pcb_bytes is not None:
        pcb_map, pcb_dups = _parse_pcbdoc(pcb_bytes)
        sch_keys = set(sch["by_designator"])
        pcb_keys = set(pcb_map)
        result["pcb_designator_count"] = len(pcb_keys)
        result["pcb_duplicate_designators"] = pcb_dups
        result["only_in_sch_vs_pcb"] = sorted(sch_keys - pcb_keys)
        result["only_in_pcb_vs_sch"] = sorted(pcb_keys - sch_keys)
    return result


def _norm_header(cell: Any) -> str:
    return re.sub(r"\s+", "", str(cell or "")).lower()


def _detect_bom_columns(rows: list[list[Any]]) -> tuple[int, dict[str, int]]:
    patterns = {
        "designator": ("装入位置", "位号", "designator", "refdes", "ref", "位置"),
        "item_no": ("物料编码", "料号", "编码", "partnumber", "mpn", "pn"),
        "name": ("物料名称", "名称", "name"),
        "spec": ("型号规格", "规格型号", "规格", "型号", "spec", "value", "comment", "description"),
        "qty": ("数量", "用量", "qty", "quantity"),
    }
    for r_idx, row in enumerate(rows[:15]):
        normed = [_norm_header(c) for c in row]
        found: dict[str, int] = {}
        for field, keys in patterns.items():
            for c_idx, cell in enumerate(normed):
                if cell and any(k in cell for k in keys) and c_idx not in found.values():
                    found[field] = c_idx
                    break
        if len(found) >= 2 and "designator" in found:
            return r_idx, found
    raise EdaAuditError("could not auto-detect BOM header row with designator column")


def _parse_qty(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if math.isfinite(fval) else None
    text = str(val or "").strip()
    if not text:
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def _cell_text(val: Any) -> str:
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val if val is not None else "").strip()


def _expand_designator_tokens(pos_str: str) -> tuple[list[tuple[str, bool]], list[str]]:
    parsed: list[tuple[str, bool]] = []
    unparsed: list[str] = []
    for raw_tok in re.split(r"[,，;；\s]+", pos_str):
        tok = raw_tok.strip()
        if not tok:
            continue
        starred = tok.startswith("*") or tok.endswith("*")
        clean = tok.strip("*").upper()
        if _DESIGNATOR_RE.fullmatch(clean):
            parsed.append((clean, starred))
            continue
        m_rng = _DESIGNATOR_RANGE_RE.fullmatch(clean)
        if m_rng:
            p1, n1_s, p2, n2_s = m_rng.groups()
            n1, n2 = int(n1_s), int(n2_s)
            if (p2 is None or p2 == p1) and n1 <= n2 and (n2 - n1) < MAX_RANGE_EXPAND:
                parsed.extend((f"{p1}{n}", starred) for n in range(n1, n2 + 1))
                continue
        unparsed.append(tok)
    return parsed, unparsed


def _parse_bom_table(
    rows: list[list[Any]],
    *,
    code_pkg_regex: str | None = None,
) -> dict[str, Any]:
    active_code_pkg_re = _resolve_code_pkg_regex(code_pkg_regex)
    hdr_idx, cols = _detect_bom_columns(rows)
    des_col = cols["designator"]
    item_col = cols.get("item_no")
    name_col = cols.get("name")
    spec_col = cols.get("spec")
    qty_col = cols.get("qty")
    has_meta_cols = item_col is not None or name_col is not None

    hdr_row = rows[hdr_idx]
    hdr_item_norm = _norm_header(hdr_row[item_col]) if item_col is not None and item_col < len(hdr_row) else ""
    hdr_des_norm = _norm_header(hdr_row[des_col]) if des_col < len(hdr_row) else ""

    item_rows = 0
    by_des: dict[str, list[dict[str, Any]]] = defaultdict(list)
    zero_qty_rows: list[dict[str, Any]] = []
    qty_mismatches: list[dict[str, Any]] = []
    code_pkg_hints: list[dict[str, Any]] = []
    unparsed_tokens: list[dict[str, Any]] = []

    for r_idx in range(hdr_idx + 1, len(rows)):
        row = rows[r_idx]

        def _get(c: int | None, _row: list[Any] = row) -> Any:
            return _row[c] if c is not None and c < len(_row) else ""

        item_no = _cell_text(_get(item_col))
        name = _cell_text(_get(name_col))
        spec = _cell_text(_get(spec_col))
        pos_str = _cell_text(_get(des_col))
        qty = _parse_qty(_get(qty_col))
        if not item_no and not name and not pos_str:
            continue
        # Skip repeated multi-page table headers (e.g. printed Excel page-break headers).
        if (
            hdr_des_norm
            and _norm_header(pos_str) == hdr_des_norm
            and (not hdr_item_norm or _norm_header(item_no) == hdr_item_norm)
        ):
            continue
        parsed, bad_toks = _expand_designator_tokens(pos_str)
        if has_meta_cols and not item_no and not name and not parsed:
            continue

        item_rows += 1
        if qty is not None and qty == 0:
            zero_qty_rows.append(
                {
                    "row": r_idx + 1,
                    "item_no": item_no,
                    "name": name,
                    "spec": spec,
                    "designators": pos_str,
                }
            )
        if bad_toks:
            unparsed_tokens.append({"row": r_idx + 1, "item_no": item_no, "tokens": bad_toks})
        for clean, starred in parsed:
            by_des[clean].append(
                {
                    "row": r_idx + 1,
                    "item_no": item_no,
                    "name": name,
                    "spec": spec,
                    "qty": qty,
                    "starred": starred,
                }
            )
        if parsed and qty is not None and qty > 0 and abs(qty - len(parsed)) > 1e-6:
            qty_mismatches.append(
                {
                    "row": r_idx + 1,
                    "item_no": item_no,
                    "qty": qty,
                    "designator_count": len(parsed),
                    "designators": pos_str,
                }
            )
        m_code = active_code_pkg_re.search(item_no.upper())
        m_spec = _SMD_PKG_RE.search(spec.upper())
        if m_code and m_spec:
            tok = (m_code.group(1) or "").upper()
            code_pkg = _PKG_SHORT_MAP.get(tok, tok if _PKG_TOKEN_RE.match(tok) else "")
            if code_pkg and code_pkg != m_spec.group(1):
                code_pkg_hints.append(
                    {
                        "row": r_idx + 1,
                        "item_no": item_no,
                        "code_prefix_pkg": code_pkg,
                        "spec_pkg": m_spec.group(1),
                        "spec": spec,
                        "designators": pos_str,
                        "note": "informational numbering prefix difference; verify against master data",
                    }
                )

    # Exclude qty==0 (DNP/deprecated alternative) rows from active duplicate conflicts.
    duplicates: list[dict[str, Any]] = []
    for des, entries in sorted(by_des.items()):
        active_entries = [e for e in entries if e["qty"] is None or e["qty"] > 0]
        if len(active_entries) > 1:
            duplicates.append(
                {
                    "designator": des,
                    "has_zero_qty_row": len(active_entries) < len(entries),
                    "rows": entries,
                }
            )
    return {
        "header_row": hdr_idx + 1,
        "item_row_count": item_rows,
        "unique_designator_count": len(by_des),
        "by_designator": dict(by_des),
        "zero_qty_bom_rows": zero_qty_rows,
        "bom_qty_mismatches": qty_mismatches,
        "bom_duplicate_designators": duplicates,
        "bom_code_package_hints": code_pkg_hints,
        "unparsed_designator_tokens": unparsed_tokens,
    }


def _designator_prefix(des: str) -> str:
    m = _DES_PREFIX_RE.match(des.upper())
    return m.group(1) if m else ""


def _parse_resistor_ohms(text: str, is_bom: bool) -> float | None:
    tokens = [t for t in _BOM_TOKEN_SPLIT_RE.split(text.strip()) if t]
    for tok in tokens:
        if is_bom and (_PKG_TOKEN_RE.fullmatch(tok.upper()) or _PWR_TOKEN_RE.fullmatch(tok.upper())):
            continue
        if "%" in tok:
            continue
        m_r = _RES_R_NOTATION_RE.fullmatch(tok)
        if m_r:
            a, ch, b = m_r.groups()
            val = float(f"{a}.{b}")
            if ch == "m":
                return val * 1e-3
            if ch.upper() == "K":
                return val * 1e3
            if ch == "M":
                return val * 1e6
            return val
        raw = tok.replace("Ω", "OHM")
        # Distinguish lowercase milliohm 'mOHM' before uppercasing.
        m_milli = re.fullmatch(r"(\d+(?:\.\d+)?)m(?:OHM)?", raw)
        if m_milli:
            return float(m_milli.group(1)) * 1e-3
        up = raw.upper()
        if up.endswith(("W", "V")):
            continue
        m = _RES_UNIT_RE.fullmatch(up)
        if not m:
            continue
        num = float(m.group(1))
        unit = m.group(2) or ""
        if unit in ("K", "KOHM"):
            return num * 1e3
        if unit in ("M", "MOHM"):
            return num * 1e6
        if unit in ("", "R", "OHM"):
            return num
    return None


def _parse_capacitor_pf(text: str, is_bom: bool) -> float | None:
    stripped = text.strip()
    if not is_bom:
        me = _ELEC_CAP_RE.fullmatch(stripped.replace(" ", "").upper())
        if me:
            return float(me.group(1)) * 1e6
        if _BARE_DEC_RE.fullmatch(stripped):
            val = float(stripped)
            return val * 1e6 if val < 10 else val

    tokens = [t for t in _BOM_TOKEN_SPLIT_RE.split(stripped) if t]
    for tok in tokens:
        up = tok.upper().replace("UF", "U").replace("NF", "N").replace("PF", "P").replace("ΜF", "U").replace("μF", "U")
        if is_bom and (_PKG_TOKEN_RE.fullmatch(up) or _VOLT_TOKEN_RE.fullmatch(up)):
            continue
        me2 = _CAP_EMBED_RE.fullmatch(up)
        if me2:
            a, u, b = me2.groups()
            val = float(f"{a}.{b}")
            return val * (1e6 if u == "U" else 1e3 if u == "N" else 1.0)
        mu = _CAP_UNIT_RE.fullmatch(up)
        if mu:
            val, u = float(mu.group(1)), mu.group(2)
            return val * (1e6 if u in ("U", "µ", "Μ") else 1e3 if u == "N" else 1.0)
        # Allow EIA 3-digit codes (with optional tolerance suffix letter like 104K / 102J).
        eia_core = re.sub(r"[JKLMZ]$", "", up)
        m3 = _CAP_EIA_RE.fullmatch(eia_core)
        if m3 and is_bom:
            return float(int(m3.group(1)) * (10 ** int(m3.group(2))))
    return None


def _parse_tolerance_pct(text: str) -> float | None:
    m = _TOL_RE.search(str(text or "").replace(" ", ""))
    return float(m.group(1)) if m else None


def _compare_rc_pair(
    des: str,
    sch_comment: str,
    bom_entry: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    prefix = _designator_prefix(des)
    spec = bom_entry["spec"]
    val_diff: dict[str, Any] | None = None
    tol_diff: dict[str, Any] | None = None
    if prefix == "R":
        vr = _parse_resistor_ohms(sch_comment, False)
        vb = _parse_resistor_ohms(spec, True)
        if vr is None or vb is None or abs(vr - vb) > max(1e-6, 0.01 * max(vr, vb)):
            val_diff = {
                "designator": des,
                "sch_comment": sch_comment,
                "sch_value": vr,
                "bom_spec": spec,
                "bom_value": vb,
                "item_no": bom_entry["item_no"],
            }
    elif prefix == "C":
        vc = _parse_capacitor_pf(sch_comment, False)
        vb = _parse_capacitor_pf(spec, True)
        if vc is None or vb is None or abs(vc - vb) > max(1e-6, 0.02 * max(vc, vb)):
            val_diff = {
                "designator": des,
                "sch_comment": sch_comment,
                "sch_value_pf": vc,
                "bom_spec": spec,
                "bom_value_pf": vb,
                "item_no": bom_entry["item_no"],
            }
    if prefix in ("R", "C"):
        ts = _parse_tolerance_pct(sch_comment)
        tb = _parse_tolerance_pct(spec)
        if ts is not None and tb is not None and ts < tb:
            tol_diff = {
                "designator": des,
                "sch_comment": sch_comment,
                "sch_tol_pct": ts,
                "bom_spec": spec,
                "bom_tol_pct": tb,
                "item_no": bom_entry["item_no"],
            }
    return val_diff, tol_diff


def _check_bom_payload(
    sch_raw: str,
    bom_raw: str,
    pcb_raw: str | None = None,
    *,
    allowed_roots: list[Path] | None = None,
    code_pkg_regex: str | None = None,
) -> dict[str, Any]:
    sch_path = _validate_input_path(sch_raw, allowed_roots)
    bom_path = _validate_input_path(bom_raw, allowed_roots)
    pcb_path = _validate_input_path(pcb_raw, allowed_roots) if pcb_raw else None

    sch_bytes, sch_name, pcb_bytes, pcb_name = _extract_sch_and_pcb_bytes(sch_path, pcb_path)
    sch = _parse_schdoc(sch_bytes)
    bom_rows, bom_meta = _load_bom_rows(bom_path)
    bom = _parse_bom_table(bom_rows, code_pkg_regex=code_pkg_regex)
    pcb_map, pcb_dups = _parse_pcbdoc(pcb_bytes) if pcb_bytes is not None else ({}, [])

    sch_map: dict[str, list[dict[str, Any]]] = sch["by_designator"]
    bom_map: dict[str, list[dict[str, Any]]] = bom["by_designator"]
    sch_keys = set(sch_map)
    bom_keys = set(bom_map)

    only_in_bom = sorted(bom_keys - sch_keys)
    only_in_sch = sorted(sch_keys - bom_keys)
    only_sch_dnp = [d for d in only_in_sch if all(c["comment"].upper() == "DNP" for c in sch_map[d])]
    only_sch_non_dnp = [
        {"designator": d, "comment": sch_map[d][0]["comment"], "libref": sch_map[d][0]["libref"]}
        for d in only_in_sch
        if d not in only_sch_dnp
    ]

    rc_value_mismatches: list[dict[str, Any]] = []
    rc_tol_mismatches: list[dict[str, Any]] = []
    pcb_bom_pkg_mismatches: list[dict[str, Any]] = []

    for des in sorted(sch_keys & bom_keys):
        comments = [c["comment"] for c in sch_map[des] if c["comment"].upper() != "DNP"]
        sch_comment = comments[0] if comments else sch_map[des][0]["comment"]
        active = [e for e in bom_map[des] if e["qty"] is None or e["qty"] > 0]
        if not active:
            rc_value_mismatches.append(
                {"designator": des, "sch_comment": sch_comment, "bom_spec": "", "reason": "bom_qty_zero_only"}
            )
            continue
        for entry in active:
            vd, td = _compare_rc_pair(des, sch_comment, entry)
            if vd is not None:
                rc_value_mismatches.append(vd)
            if td is not None:
                rc_tol_mismatches.append(td)
            if pcb_bytes is not None and des in pcb_map:
                m_pcb = _SMD_PKG_RE.search(pcb_map[des]["pattern"].upper())
                m_bom = _SMD_PKG_RE.search(entry["spec"].upper())
                if m_pcb and m_bom and m_pcb.group(1) != m_bom.group(1):
                    pcb_bom_pkg_mismatches.append(
                        {
                            "designator": des,
                            "pcb_pattern": pcb_map[des]["pattern"],
                            "pcb_pkg": m_pcb.group(1),
                            "bom_spec": entry["spec"],
                            "bom_pkg": m_bom.group(1),
                            "item_no": entry["item_no"],
                        }
                    )

    result: dict[str, Any] = {
        "ok": True,
        "sch_file": sch_name,
        "pcb_file": pcb_name,
        "bom_file": bom_path.name,
        "bom_sheet_name": bom_meta["sheet_name"],
        "bom_sheet_count": bom_meta["sheet_count"],
        "bom_truncated": bom_meta["truncated"],
        "sch_unique_designators": sch["unique_designator_count"],
        "bom_item_rows": bom["item_row_count"],
        "bom_unique_designators": bom["unique_designator_count"],
        "bom_qty_mismatches": bom["bom_qty_mismatches"],
        "bom_duplicate_designators": bom["bom_duplicate_designators"],
        "zero_qty_bom_rows": bom["zero_qty_bom_rows"],
        "unparsed_designator_tokens": bom["unparsed_designator_tokens"],
        "only_in_bom": only_in_bom,
        "only_in_sch_non_dnp": only_sch_non_dnp,
        "only_in_sch_dnp": only_sch_dnp,
        "rc_value_mismatches": rc_value_mismatches,
        "rc_tolerance_mismatches": rc_tol_mismatches,
        "pcb_bom_package_mismatches": pcb_bom_pkg_mismatches,
        "bom_code_package_hints": bom["bom_code_package_hints"],
    }
    if pcb_bytes is not None:
        result["pcb_unique_designators"] = len(pcb_map)
        result["pcb_duplicate_designators"] = pcb_dups
        result["only_in_sch_vs_pcb"] = sorted(sch_keys - set(pcb_map))
        result["only_in_pcb_vs_sch"] = sorted(set(pcb_map) - sch_keys)
    return result


def _inspect_apx_payload(apx_raw: str, *, allowed_roots: list[Path] | None = None) -> dict[str, Any]:
    path = _validate_input_path(apx_raw, allowed_roots)
    data = _read_bounded_file(path)
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        infos = {i.filename: i for i in zf.infolist() if not i.is_dir()}
        if "project.xml" not in infos:
            raise EdaAuditError("project.xml not found in .approjx archive")
        root = _safe_xml_fromstring(_read_zip_member(zf, infos["project.xml"], MAX_XML_BYTES))

        signal_paths: list[dict[str, Any]] = []
        for sp in root.findall(".//SignalPath"):
            nm_el = sp.find("Name")
            name = nm_el.text.strip() if (nm_el is not None and nm_el.text) else sp.attrib.get("Name", "")
            signal_paths.append({"name": name, "is_bench_mode": sp.attrib.get("IsBenchMode", "").lower() == "true"})

        parent_map = {child: parent for parent in root.iter() for child in parent}
        blobs: list[dict[str, Any]] = []
        header_cache: dict[str, dict[str, Any]] = {}
        total_read = 0
        limit_count = 0
        data_count = 0
        for bh in root.findall(".//BlobHandle"):
            if len(blobs) >= MAX_APX_BLOBS:
                raise EdaAuditError(f"APx BlobHandle count exceeds {MAX_APX_BLOBS} limit")
            blob_id = bh.attrib.get("Name", "").strip()
            if not blob_id:
                continue
            y_unit = ""
            is_limit = False
            cur: ET.Element | None = bh
            seen_nodes: set[int] = set()
            while cur is not None and id(cur) not in seen_nodes:
                seen_nodes.add(id(cur))
                parent = parent_map.get(cur)
                if parent is None:
                    break
                if parent.tag == "GraphLimits":
                    is_limit = True
                if not y_unit:
                    yu = parent.find("YUnit")
                    if yu is not None and yu.text:
                        y_unit = yu.text.strip()
                cur = parent
            role = "limit" if is_limit else "measurement_data"
            if role == "limit":
                limit_count += 1
            else:
                data_count += 1
            meta: dict[str, Any] = {"id": blob_id, "role": role, "y_unit": y_unit}
            if blob_id not in header_cache:
                member = infos.get(f"Datas/{blob_id}")
                hmeta: dict[str, Any] = {}
                if member is not None:
                    if member.file_size > MAX_STREAM_BYTES or total_read + member.file_size > MAX_APX_TOTAL_BYTES:
                        raise EdaAuditError("APx data blobs exceed total size budget")
                    total_read += member.file_size
                    hmeta["size_bytes"] = member.file_size
                    with zf.open(member, "r") as fh:
                        hdr = fh.read(12)
                    if len(hdr) >= 12:
                        magic, cols, rows = struct.unpack_from("<iii", hdr, 0)
                        hmeta["header_magic"] = magic
                        hmeta["cols"] = cols
                        hmeta["rows"] = rows
                header_cache[blob_id] = hmeta
            meta.update(header_cache[blob_id])
            blobs.append(meta)

    note = (
        "contains project configuration, limit curves, and binary waveform blobs; "
        "export CSV/Excel/PDF from APx software for human-readable pass/fail report parsing"
        if data_count > 0
        else "contains project configuration and limits only (no measurement data blobs found)"
    )
    return {
        "ok": True,
        "file": path.name,
        "hw_model": root.attrib.get("HwModel", ""),
        "project_version": root.attrib.get("Version", ""),
        "signal_path_count": len(signal_paths),
        "signal_paths": signal_paths,
        "blob_count": len(blobs),
        "limit_blob_count": limit_count,
        "data_blob_count": data_count,
        "has_measurement_curves": data_count > 0,
        "blobs": blobs,
        "summary_note": note,
    }


def describe_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": "eda_inspect_altium",
                "action": "eda_inspect_altium",
                "description": (
                    "Read-only inspection of Altium Designer binary .SchDoc / .PcbDoc (or .zip archive). "
                    "Extracts component designators, option/variant/duplicate conflicts, net labels, "
                    "power ports, and SchDoc-vs-PcbDoc designator diffs."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "sch_path": {"type": "string", "description": "Path to .SchDoc or .zip containing .SchDoc"},
                        "pcb_path": {"type": "string", "description": "Optional path to .PcbDoc"},
                        "code_pkg_regex": {
                            "type": "string",
                            "description": "Optional regex with one capturing group matching item-number package code (overrides EDA_AUDIT_CODE_PKG_REGEX).",
                        },
                    },
                    "required": ["sch_path"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "eda_check_bom",
                "action": "eda_check_bom",
                "description": (
                    "Read-only cross-check between Altium .SchDoc/.PcbDoc (or .zip) and a BOM table "
                    "(.xls BIFF8, .xlsx, .csv, .tsv). Checks qty mismatches, duplicate designators, "
                    "missing/extra designators, R/C values and tolerances, and PCB-vs-BOM SMD package mismatches."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "sch_path": {"type": "string", "description": "Path to .SchDoc or .zip"},
                        "bom_path": {"type": "string", "description": "Path to .xls/.xlsx/.csv/.tsv BOM"},
                        "pcb_path": {"type": "string", "description": "Optional path to .PcbDoc"},
                        "code_pkg_regex": {
                            "type": "string",
                            "description": "Optional regex with one capturing group matching item-number package code (overrides EDA_AUDIT_CODE_PKG_REGEX).",
                        },
                    },
                    "required": ["sch_path", "bom_path"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "eda_inspect_apx",
                "action": "eda_inspect_apx",
                "description": (
                    "Read-only inspection of Audio Precision .approjx project archives: hardware model, "
                    "signal paths, limit vs measurement data blob counts, and Y units."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "approjx_path": {"type": "string", "description": "Path to .approjx archive"},
                    },
                    "required": ["approjx_path"],
                    "additionalProperties": False,
                },
            },
        ]
    }


def _normalize_action(raw_action: str, raw_tool: str = "") -> str:
    cand = str(raw_action or "").strip()
    if not cand and raw_tool:
        t = str(raw_tool).strip()
        cand = t.rsplit("__", 1)[-1] if t.startswith("mcp__") else t
    aliases = {
        "eda_inspect_altium": "eda_inspect_altium",
        "inspect_altium": "eda_inspect_altium",
        "eda_check_bom": "eda_check_bom",
        "check_bom": "eda_check_bom",
        "eda_inspect_apx": "eda_inspect_apx",
        "inspect_apx": "eda_inspect_apx",
    }
    return aliases.get(cand, cand)


def invoke_action(
    *,
    action: str,
    arguments: Mapping[str, Any] | None = None,
    caller: Mapping[str, Any] | None = None,
    tool: str = "",
    allow_unrestricted: bool = False,
) -> dict[str, Any]:
    args = arguments if isinstance(arguments, Mapping) else {}
    norm = _normalize_action(action, tool)
    try:
        roots = _resolve_allowed_roots(caller, allow_unrestricted=allow_unrestricted)
        if norm == "eda_inspect_altium":
            return _inspect_altium_payload(
                str(args.get("sch_path") or ""),
                str(args.get("pcb_path") or "") or None,
                allowed_roots=roots,
            )
        if norm == "eda_check_bom":
            raw_code_pkg = args.get("code_pkg_regex")
            code_pkg_val = str(raw_code_pkg) if raw_code_pkg is not None else None
            return _check_bom_payload(
                str(args.get("sch_path") or ""),
                str(args.get("bom_path") or ""),
                str(args.get("pcb_path") or "") or None,
                allowed_roots=roots,
                code_pkg_regex=code_pkg_val,
            )
        if norm == "eda_inspect_apx":
            return _inspect_apx_payload(str(args.get("approjx_path") or ""), allowed_roots=roots)
    except (
        EdaAuditError,
        zipfile.BadZipFile,
        ET.ParseError,
        OSError,
        struct.error,
        zlib.error,
        EOFError,
        csv.Error,
        RuntimeError,
        NotImplementedError,
    ) as exc:
        return {"ok": False, "code": "EDA_AUDIT_ERROR", "error": str(exc)}
    return {"ok": False, "code": "UNKNOWN_ACTION", "error": f"unknown action: {action or tool}"}


def _handle_stdin_invoke() -> int:
    try:
        raw_in = sys.stdin.read()
        payload = json.loads(raw_in or "{}")
        if not isinstance(payload, dict):
            print(json.dumps({"ok": False, "code": "INVALID_PAYLOAD", "error": "stdin payload must be a JSON object"}))
            return 0
        res = invoke_action(
            action=str(payload.get("action") or ""),
            arguments=payload.get("arguments") or {},
            caller=payload.get("caller") or {},
            tool=str(payload.get("tool") or ""),
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "code": "INTERNAL_ERROR", "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(res, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    reconfigure_utf8_stdio(include_stdin=True)
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv == ["--describe"]:
        print(json.dumps(describe_tools(), ensure_ascii=False))
        return 0
    if raw_argv in ([], ["--invoke"]):
        return _handle_stdin_invoke()

    parser = argparse.ArgumentParser(
        prog="pulsar-eda-audit",
        description="Pure-stdlib read-only Altium / BOM / APx project inspection tool",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_alt = sub.add_parser("inspect-altium", help="Inspect Altium .SchDoc / .PcbDoc or .zip")
    p_alt.add_argument("sch_path")
    p_alt.add_argument("--pcb", dest="pcb_path", default=None)

    p_bom = sub.add_parser("check-bom", help="Cross-check Altium design against BOM table")
    p_bom.add_argument("sch_path")
    p_bom.add_argument("bom_path")
    p_bom.add_argument("--pcb", dest="pcb_path", default=None)

    p_apx = sub.add_parser("inspect-apx", help="Inspect Audio Precision .approjx archive")
    p_apx.add_argument("approjx_path")

    ns = parser.parse_args(raw_argv)
    if ns.cmd == "inspect-altium":
        res = invoke_action(
            action="eda_inspect_altium",
            arguments={"sch_path": ns.sch_path, "pcb_path": ns.pcb_path},
            allow_unrestricted=True,
        )
    elif ns.cmd == "check-bom":
        res = invoke_action(
            action="eda_check_bom",
            arguments={"sch_path": ns.sch_path, "bom_path": ns.bom_path, "pcb_path": ns.pcb_path},
            allow_unrestricted=True,
        )
    else:
        res = invoke_action(
            action="eda_inspect_apx",
            arguments={"approjx_path": ns.approjx_path},
            allow_unrestricted=True,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
