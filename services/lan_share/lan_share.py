#!/usr/bin/env python3
"""Read-only LAN (UNC / SMB) shared-folder access backend with per-folder ACLs.

Design principles (Occam's razor + security-first):
1. Config-driven per-folder ACL: each share_id maps to a folder path (UNC or local)
   and an explicit allow_users dict {user_id: display_name}. Deny by default.
2. Zero existence leakage: unauthorized callers only see shares they are allowed to
   access; querying any unauthorized or non-existent share returns the same refusal.
3. Strict boundary enforcement: fail-closed realpath + UNC normalization + no symlink /
   junction escape + no NTFS ADS (:) + no Windows reserved device names.
4. Fast-fail on offline SMB hosts: IPv4 TCP-445 probe before touching Windows UNC APIs
   so offline workstations (e.g. turned-off PC) fail in ~2.5s instead of hanging 45s.
5. Zero SMB handle linger: files (<= max_bytes) are read into memory once and parsed
   via io.BytesIO so colleagues editing files on the share are never locked out.
6. Safe concurrent admin mutations: lock-file protected reload -> mutate -> fsync ->
   retry-backed os.replace, with group-chat admin lockout and full audit trail.
"""
from __future__ import annotations

import argparse
import csv
import ctypes
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_CONFIG_PATH = r"D:\work\lan-share\lan-shares.json"
DEFAULT_AUDIT_PATH = r"D:\work\lan-share\audit.jsonl"
DEFAULT_EXPORT_ROOT = r"D:\work\erp-exports"
DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB per file read/grep
MAX_OUTPUT_CHARS = 12000
MAX_GREP_FILES = 250
MAX_GREP_SECONDS = 25.0
SMB_PROBE_TIMEOUT_SEC = 2.5

SUPPORTED_TEXT_EXTS = {
    ".txt", ".md", ".log", ".json", ".yaml", ".yml", ".ini", ".cfg", ".xml", ".html", ".htm",
}
SUPPORTED_EXCEL_EXTS = {".xlsx", ".xlsm", ".xls"}
SUPPORTED_READ_EXTS = SUPPORTED_TEXT_EXTS | SUPPORTED_EXCEL_EXTS | {".csv", ".tsv", ".pdf", ".docx", ".doc"}

WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _normalize_id(val: Any) -> str:
    s = str(val or "").strip()
    if ":" in s:
        prefix, rest = s.split(":", 1)
        if prefix.lower() in {"dws", "dingtalk", "wecom", "user"}:
            s = rest.strip()
    return s


def _normalize_allow_users(raw: Any) -> dict[str, str]:
    """Normalize allow_users into a single canonical dict[user_id, display_name]."""
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            uid = _normalize_id(k)
            if uid:
                out[uid] = str(v or "").strip()
    elif isinstance(raw, list):
        for item in raw:
            uid = _normalize_id(item)
            if uid:
                out[uid] = ""
    return out


def _audit_path(cfg_path: str) -> Path:
    env_p = os.environ.get("LAN_SHARE_AUDIT_LOG", "").strip()
    if env_p:
        return Path(env_p)
    try:
        return Path(cfg_path).resolve().parent / "audit.jsonl"
    except OSError:
        return Path(DEFAULT_AUDIT_PATH)


def append_audit(cfg_path: str, record: dict[str, Any]) -> None:
    try:
        ap = _audit_path(cfg_path)
        ap.parent.mkdir(parents=True, exist_ok=True)
        record.setdefault("ts", _now_iso())
        with ap.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def load_config(cfg_path: str) -> dict[str, Any]:
    p = Path(cfg_path)
    if not p.exists():
        raise FileNotFoundError(f"配置文件不存在: {p.name}")
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("lan-shares.json 顶层必须为 JSON 对象")
    data.setdefault("version", 1)
    data.setdefault("admins", [])
    data.setdefault("shares", {})
    # Normalize allow_users (and dept_users when present) in memory without merging them,
    # so admin grant/revoke mutations on allow_users never clobber or bake in dept_users.
    for sc in data["shares"].values():
        if isinstance(sc, dict):
            sc["allow_users"] = _normalize_allow_users(sc.get("allow_users"))
            if "dept_users" in sc:
                sc["dept_users"] = _normalize_allow_users(sc.get("dept_users"))
    return data


def effective_allow_users(share_cfg: dict[str, Any]) -> dict[str, str]:
    """Return merged read-time ACL combining synced dept_users and manual allow_users."""
    merged = _normalize_allow_users(share_cfg.get("dept_users"))
    for uid, name in _normalize_allow_users(share_cfg.get("allow_users")).items():
        if uid not in merged or name:
            merged[uid] = name
    return merged


class _ConfigFileLock:
    """Cross-platform exclusive lock file for atomic config Read-Modify-Write."""

    def __init__(self, cfg_path: str, timeout_sec: float = 5.0) -> None:
        self.lock_path = Path(cfg_path).with_suffix(Path(cfg_path).suffix + ".lock")
        self.timeout_sec = timeout_sec
        self._fh = None

    def __enter__(self) -> _ConfigFileLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+b")
        deadline = time.monotonic() + self.timeout_sec
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError as exc:
                if time.monotonic() >= deadline:
                    self._fh.close()
                    self._fh = None
                    raise TimeoutError("配置锁争用超时，请稍后重试") from exc
                time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


def save_config_atomic(cfg_path: str, cfg: dict[str, Any]) -> None:
    p = Path(cfg_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".lan-shares-", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        last_err: OSError | None = None
        for attempt in range(10):
            try:
                os.replace(tmp_name, str(p))
                return
            except PermissionError as e:
                last_err = e
                time.sleep(0.05 * (attempt + 1))
        if last_err is not None:
            raise last_err
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def is_admin(cfg: dict[str, Any], caller: str) -> bool:
    cid = _normalize_id(caller)
    if not cid:
        return False
    admins = {_normalize_id(a) for a in (cfg.get("admins") or [])}
    return cid in admins


def caller_name_from_cfg(cfg: dict[str, Any], caller: str) -> str:
    cid = _normalize_id(caller)
    for sc in (cfg.get("shares") or {}).values():
        if not isinstance(sc, dict):
            continue
        allow = effective_allow_users(sc)
        if cid in allow and allow[cid]:
            return str(allow[cid])
    return ""


def share_allows_caller(share_cfg: dict[str, Any], caller: str) -> bool:
    if not isinstance(share_cfg, dict) or not share_cfg.get("enabled", True):
        return False
    cid = _normalize_id(caller)
    if not cid:
        return False
    return cid in effective_allow_users(share_cfg)


def authorized_shares_for_caller(cfg: dict[str, Any], caller: str) -> dict[str, dict[str, Any]]:
    cid = _normalize_id(caller)
    if not cid:
        return {}
    shares = cfg.get("shares") or {}
    out: dict[str, dict[str, Any]] = {}
    for sid, sc in shares.items():
        if share_allows_caller(sc, cid):
            out[sid] = sc
    return out


def resolve_authorized_share(
    cfg: dict[str, Any], caller: str, share_arg: str, *, is_group: bool
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Resolve share_id (or alias) strictly within caller's authorized shares."""
    auth = authorized_shares_for_caller(cfg, caller)
    req = (share_arg or "").strip()
    if not req:
        if len(auth) == 1:
            only_id = next(iter(auth.keys()))
            req = only_id
        elif not auth:
            return None, None, "您当前没有已开通的网上邻居共享目录权限，如需访问请联系管理员开通。"
        else:
            lines = ["请指定要访问的共享目录标识（share 参数），您当前有权限访问的目录如下："]
            for sid, sc in auth.items():
                lines.append(f"- `{sid}`：{sc.get('name') or sid}（{sc.get('description') or ''}）")
            return None, None, "\n".join(lines)

    matched_id: str | None = None
    req_low = req.lower()
    if req in auth:
        matched_id = req
    else:
        for sid, sc in auth.items():
            if sid.lower() == req_low:
                matched_id = sid
                break
            name = str(sc.get("name") or "").strip().lower()
            aliases = [str(a).strip().lower() for a in (sc.get("aliases") or []) if str(a).strip()]
            if req_low == name or req_low in aliases:
                matched_id = sid
                break

    if not matched_id:
        return None, None, (
            f"无权访问共享目录 `{req}`（该目录未对您开放，或标识有误）。"
            "可先调用 `action=shares` 查看您已开通的目录，如需新增权限请联系管理员。"
        )

    sc = auth[matched_id]
    if is_group and not bool(sc.get("allow_in_group", False)):
        return None, None, (
            f"共享目录 `{matched_id}`（{sc.get('name') or matched_id}）按权限策略仅限私聊查询，"
            "不支持在群聊中直接展示文件内容，请私聊我查询。"
        )
    return matched_id, sc, None


# ---------- UNC / SMB connectivity & strict path safety ----------

def parse_unc(path_str: str) -> tuple[str, str] | None:
    s = (path_str or "").strip().replace("/", "\\")
    if s.startswith("\\\\?\\UNC\\"):
        s = "\\\\" + s[8:]
    if not s.startswith("\\\\"):
        return None
    parts = [p for p in s[2:].split("\\") if p]
    if len(parts) < 2:
        return None
    return parts[0], parts[1]


def probe_smb_host(host: str, timeout: float = SMB_PROBE_TIMEOUT_SEC) -> tuple[bool, str]:
    """Fast TCP 445 probe preferring IPv4 so IPv6 doesn't waste the budget."""
    result: dict[str, Any] = {"ok": False, "err": "timeout"}

    def _worker() -> None:
        try:
            # Prefer IPv4 first; fall back to any family only if IPv4 lookup fails
            infos: list[Any] = []
            try:
                infos = socket.getaddrinfo(host, 445, socket.AF_INET, socket.SOCK_STREAM)
            except OSError:
                infos = socket.getaddrinfo(host, 445, socket.AF_UNSPEC, socket.SOCK_STREAM)
            last_exc: Exception | None = None
            for family, socktype, proto, _, sockaddr in infos[:3]:
                sock = socket.socket(family, socktype, proto)
                sock.settimeout(timeout)
                try:
                    sock.connect(sockaddr)
                    sock.close()
                    result["ok"] = True
                    result["err"] = ""
                    return
                except Exception as e:
                    last_exc = e
                    try:
                        sock.close()
                    except Exception:
                        pass
            result["err"] = f"{type(last_exc).__name__}: {last_exc}" if last_exc else "no_addr"
        except Exception as e:
            result["err"] = f"{type(e).__name__}: {e}"

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout + 0.8)
    if t.is_alive():
        return False, f"DNS/NetBIOS 解析或 SMB(445) 连接超过 {timeout:.1f}s 无响应"
    return bool(result["ok"]), str(result["err"])


def _try_wnet_connect(share_cfg: dict[str, Any]) -> tuple[bool, str]:
    """Optional authenticated UNC mount via Windows WNetAddConnection2W (no CLI password leak)."""
    if os.name != "nt":
        return True, ""
    username = str(share_cfg.get("username") or "").strip()
    pw_env = str(share_cfg.get("password_env") or "").strip()
    if not username or not pw_env:
        return True, ""
    password = os.environ.get(pw_env, "")
    if not password:
        return False, f"凭据环境变量 {pw_env} 未配置"
    unc = parse_unc(str(share_cfg.get("path") or ""))
    if not unc:
        return True, ""
    host, share_name = unc
    remote_name = f"\\\\{host}\\{share_name}"

    class NETRESOURCEW(ctypes.Structure):
        _fields_ = [
            ("dwScope", ctypes.c_uint32),
            ("dwType", ctypes.c_uint32),
            ("dwDisplayType", ctypes.c_uint32),
            ("dwUsage", ctypes.c_uint32),
            ("lpLocalName", ctypes.c_wchar_p),
            ("lpRemoteName", ctypes.c_wchar_p),
            ("lpComment", ctypes.c_wchar_p),
            ("lpProvider", ctypes.c_wchar_p),
        ]

    try:
        mpr = ctypes.WinDLL("mpr")
        nr = NETRESOURCEW()
        nr.dwType = 1  # RESOURCETYPE_DISK
        nr.lpLocalName = None
        nr.lpRemoteName = remote_name
        rc = mpr.WNetAddConnection2W(ctypes.byref(nr), password, username, 0)
        # 0 = NO_ERROR, 85 = ERROR_ALREADY_ASSIGNED, 1219 = ERROR_SESSION_CREDENTIAL_CONFLICT
        if rc in (0, 85, 1219):
            return True, ""
        return False, f"WNetAddConnection2W error={rc}"
    except Exception as e:
        return False, f"WNetAddConnection2W exception: {type(e).__name__}"


_LAST_MIRROR_BANNER: str = ""


def _try_mirror_fallback(share_id: str, share_cfg: dict[str, Any], host: str) -> tuple[str | None, str]:
    """If source UNC host is offline, fall back to a non-empty local read-only mirror."""
    global _LAST_MIRROR_BANNER
    mirror_path = str(share_cfg.get("mirror_path") or "").strip()
    if not mirror_path or not os.path.isdir(mirror_path):
        return None, ""
    has_entries = False
    try:
        with os.scandir(mirror_path) as it:
            for e in it:
                if not e.name.startswith(".") and not e.name.startswith("~$"):
                    has_entries = True
                    break
    except OSError:
        return None, ""
    if not has_entries:
        return None, "empty"

    sync_at = "未知"
    file_cnt = ""
    status_file = str(share_cfg.get("mirror_status_file") or r"D:\work\file-mirror\mirror-status.json").strip()
    try:
        if status_file and os.path.isfile(status_file):
            st_doc = json.loads(Path(status_file).read_text(encoding="utf-8-sig"))
            s_entry = (st_doc.get("shares") or {}).get(share_id) or {}
            if s_entry.get("last_sync_at"):
                sync_at = str(s_entry["last_sync_at"])
            if s_entry.get("mirror_file_count"):
                file_cnt = f"，共 {s_entry['mirror_file_count']} 个文件"
    except Exception:
        pass
    _LAST_MIRROR_BANNER = (
        f"[离线镜像兜底] 源主机 `{host}` 当前离线，以下内容来自本机只读镜像"
        f"（上次同步：{sync_at}{file_cnt}；单向只读镜像，绝不回写源机）。"
    )
    return mirror_path, "ok"


def ensure_share_accessible(share_id: str, share_cfg: dict[str, Any]) -> tuple[str | None, str | None]:
    """Verify the configured folder is reachable right now; fall back to local read-only mirror when offline."""
    global _LAST_MIRROR_BANNER
    _LAST_MIRROR_BANNER = ""
    raw_path = str(share_cfg.get("path") or "").strip()
    if not raw_path:
        return None, f"共享目录 `{share_id}` 未配置有效路径，请联系管理员检查配置。"

    unc = parse_unc(raw_path)
    if unc:
        host, _ = unc
        ok, err = probe_smb_host(host)
        if not ok:
            m_root, m_state = _try_mirror_fallback(share_id, share_cfg, host)
            if m_root:
                return m_root, None
            mirror_hint = (
                "（本机只读镜像已配置，但源机尚未上线完成首次同步；源机开机后 10 分钟内将自动完成镜像。）"
                if m_state == "empty"
                else ""
            )
            return None, (
                f"无法连接到网上邻居主机 `{host}`（SMB 445 端口不可达，可能对方电脑已关机、休眠或未开启局域网文件共享）。{mirror_hint}\n"
                f"诊断信息：{err}\n"
                "请确认对方电脑处于开机在线状态后重试。"
            )
        w_ok, w_err = _try_wnet_connect(share_cfg)
        if not w_ok:
            sys.stderr.write(f"[lan_share] connect warning for {share_id}: {w_err}\n")

    try:
        exists = os.path.isdir(raw_path)
    except OSError as e:
        return None, f"访问共享目录 `{share_id}` 失败：{e}"

    if not exists:
        if unc:
            return None, (
                f"主机 `{unc[0]}` 在线，但共享路径无法打开或无权访问（共享名可能变更或需要共享账号凭据）。"
                "请联系管理员核实共享权限或共享名。"
            )
        return None, f"共享目录 `{share_id}` 当前不存在或无法访问，请联系管理员核实。"

    return raw_path, None


def _strip_win_long_prefix(p: str) -> str:
    if len(p) >= 8 and p[:8].upper() == "\\\\?\\UNC\\":
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def _norm_compare_path(p: str) -> str:
    norm = os.path.normcase(os.path.normpath(_strip_win_long_prefix(p)))
    # Windows UNC share root `\\host\share` has empty path part after normpath,
    # whereas children `\\host\share\x` have absolute path part `\x`.
    # Python ntpath.commonpath() raises ValueError ("Can't mix absolute and relative paths")
    # unless the UNC share root carries its canonical trailing backslash.
    drive, rest = os.path.splitdrive(norm)
    if drive.startswith("\\\\") and rest == "":
        return drive + "\\"
    return norm


def _is_within_root(root_real: str, target_real: str) -> bool:
    r = _norm_compare_path(root_real)
    t = _norm_compare_path(target_real)
    try:
        return _norm_compare_path(os.path.commonpath([r, t])) == r
    except ValueError:
        return False


def _is_symlink_or_junction(path_str: str) -> bool:
    try:
        if os.path.islink(path_str):
            return True
    except OSError:
        return True
    isj = getattr(os.path, "isjunction", None)
    if callable(isj):
        try:
            if isj(path_str):
                return True
        except OSError:
            return True
    return False


def resolve_safe_subpath(root_path: str, rel_path: str) -> tuple[str | None, str | None]:
    """Fail-closed relative path resolver under root_path."""
    rel = (rel_path or "").strip()
    if not rel or rel in {".", "./", ".\\"}:
        try:
            return _strip_win_long_prefix(os.path.realpath(root_path)), None
        except OSError as e:
            return None, f"共享根目录解析失败（安全拦截）：{e}"

    rel_norm = rel.replace("\\", "/")
    if (
        rel_norm.startswith(("/", "//")) or ":" in rel_norm or "\x00" in rel_norm
    ):
        return None, "路径参数必须为共享目录内的相对路径，不允许绝对路径、盘符或 ADS 冒号。"

    parts = [p for p in rel_norm.split("/") if p not in {"", "."}]
    for seg in parts:
        if seg == "..":
            return None, "路径参数不允许包含 `..` 上级目录跳转。"
        base_seg = seg.split(".", 1)[0].upper()
        if base_seg in WIN_RESERVED_NAMES:
            return None, f"路径包含系统保留设备名 `{seg}`，已拒绝访问。"

    candidate = os.path.normpath(os.path.join(root_path, *parts))

    # Fail-closed boundary check (lexical against root_path; physical against root_real)
    if not _is_within_root(root_path, candidate):
        return None, "路径超出授权共享目录范围，已拒绝访问。"

    try:
        root_real = os.path.realpath(root_path)
    except OSError as e:
        return None, f"共享根目录安全校验失败：{e}"

    # Check every existing prefix component is not a symlink/junction escaping root
    if os.path.lexists(candidate):
        if _is_symlink_or_junction(candidate):
            return None, "禁止访问符号链接或目录联接点。"
        try:
            cand_real = os.path.realpath(candidate)
        except OSError as e:
            return None, f"目标路径安全校验失败：{e}"
        if not _is_within_root(root_real, cand_real):
            return None, "目标路径指向授权共享目录之外（符号链接/联接越界），已拒绝访问。"
        return _strip_win_long_prefix(cand_real), None

    return _strip_win_long_prefix(candidate), None


def _rel_display(root_path: str, full_path: str) -> str:
    try:
        r = os.path.relpath(_strip_win_long_prefix(full_path), _strip_win_long_prefix(root_path))
        return "." if r == "." else r.replace("\\", "/")
    except ValueError:
        return Path(full_path).name


def _human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def _fmt_mtime(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n\n...（已截断，总长 {len(text)} 字符，请缩小查询范围或分页读取）", True


def _read_file_bytes_safe(file_path: str, max_bytes: int) -> tuple[bytes | None, str | None]:
    """Read file into memory in one shot so SMB handles close immediately."""
    try:
        st = os.stat(file_path)
    except OSError as e:
        return None, f"读取文件属性失败：{e}"
    if st.st_size > max_bytes:
        return None, (
            f"文件过大（{_human_size(st.st_size)}），超过单次安全上限（{_human_size(max_bytes)}）。"
        )
    try:
        with open(file_path, "rb") as f:
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None, f"文件超过单次安全上限（{_human_size(max_bytes)}）。"
        return data, None
    except OSError as e:
        return None, f"读取文件失败：{e}"


def _decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "utf-16", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


# ---------- File readers (read-only, in-memory BytesIO) ----------

def _format_table_rows(
    rows: list[tuple[int, list[str]]],
    *,
    max_chars: int = MAX_OUTPUT_CHARS - 600,
) -> tuple[str, bool, int]:
    """Render (1-based row_no, cells) list; return (text, truncated, last_rendered_row_no)."""
    lines: list[str] = []
    used = 0
    truncated = False
    last_row_rendered = 0
    for row_no, cells in rows:
        cleaned = [str(c if c is not None else "").replace("\r", " ").replace("\n", " ").strip() for c in cells]
        while cleaned and cleaned[-1] == "":
            cleaned.pop()
        if not cleaned:
            continue
        line = f"R{row_no}: " + " | ".join(cleaned)
        if used + len(line) + 1 > max_chars:
            truncated = True
            break
        lines.append(line)
        used += len(line) + 1
        last_row_rendered = row_no
    return "\n".join(lines), truncated, last_row_rendered


def _pick_sheet_name(sheet_names: list[str], sheet: str) -> tuple[str | None, str | None]:
    if not sheet_names:
        return None, "工作簿不包含任何工作表。"
    if not sheet:
        return sheet_names[0], None
    if sheet in sheet_names:
        return sheet, None
    for s in sheet_names:
        if s.lower() == sheet.lower():
            return s, None
    for s in sheet_names:
        if sheet.lower() in s.lower():
            return s, None
    return None, f"未找到工作表 `{sheet}`。可用工作表：{', '.join(sheet_names)}"


def read_excel_bytes(
    data: bytes, ext: str, *, sheet: str, row_start: int, row_limit: int
) -> str:
    row_start = max(1, row_start)
    row_limit = max(1, min(row_limit, 200))

    if ext in {".xlsx", ".xlsm"}:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            sheet_names = list(wb.sheetnames)
            target_sheet, err = _pick_sheet_name(sheet_names, sheet)
            if err or not target_sheet:
                return err or "未找到工作表。"
            ws = wb[target_sheet]
            rows: list[tuple[int, list[str]]] = []
            total_nonempty = 0
            has_more = False
            for idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if any(v is not None and str(v).strip() != "" for v in row):
                    total_nonempty += 1
                if idx < row_start:
                    continue
                if len(rows) >= row_limit:
                    has_more = True
                    break
                rows.append((idx, [str(v) if v is not None else "" for v in row]))
        finally:
            wb.close()
    else:
        import xlrd  # type: ignore

        wb = xlrd.open_workbook(file_contents=data)
        sheet_names = list(wb.sheet_names())
        target_sheet, err = _pick_sheet_name(sheet_names, sheet)
        if err or not target_sheet:
            return err or "未找到工作表。"
        ws = wb.sheet_by_name(target_sheet)
        total_rows = ws.nrows
        if row_start > total_rows:
            return f"【工作表列表】{', '.join(sheet_names)}\n当前工作表 `{target_sheet}` 共 {total_rows} 行，请求的起始行 {row_start} 超出范围。"
        end_idx = min(total_rows, row_start - 1 + row_limit)
        has_more = end_idx < total_rows
        rows = []
        for r in range(row_start - 1, end_idx):
            vals = []
            for c in range(ws.ncols):
                v = ws.cell_value(r, c)
                if isinstance(v, float) and v.is_integer():
                    v = int(v)
                vals.append(str(v) if v is not None else "")
            rows.append((r + 1, vals))
        total_nonempty = total_rows

    if not rows:
        return f"【工作表列表】{', '.join(sheet_names)}\n工作表 `{target_sheet}` 在第 {row_start} 行起无更多内容。"

    body, char_trunc, last_rendered = _format_table_rows(rows)
    if not body:
        return f"【工作表列表】{', '.join(sheet_names)}\n工作表 `{target_sheet}` 第 {row_start}–{rows[-1][0]} 行全为空行。"

    header = [
        f"【工作表列表】{', '.join(sheet_names)}",
        f"【当前工作表】{target_sheet}（已展示第 {row_start}–{last_rendered} 行，总行数/非空约 {total_nonempty}）",
    ]
    footer = ""
    if has_more or char_trunc:
        next_row = last_rendered + 1 if last_rendered >= row_start else row_start + len(rows)
        footer = f"\n\n...（后续仍有数据，可传 row_start={next_row} 继续翻页，或用 action=grep 按关键词精确定位）"
    return "\n".join(header) + "\n" + body + footer


def read_csv_bytes(data: bytes, ext: str, *, row_start: int, row_limit: int) -> str:
    row_start = max(1, row_start)
    row_limit = max(1, min(row_limit, 200))
    text = _decode_bytes(data)
    delim = "\t" if ext == ".tsv" else ","
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    rows: list[tuple[int, list[str]]] = []
    has_more = False
    for idx, row in enumerate(reader, start=1):
        if idx < row_start:
            continue
        if len(rows) >= row_limit:
            has_more = True
            break
        rows.append((idx, row))
    if not rows:
        return f"第 {row_start} 行起无更多内容。"
    body, char_trunc, last_rendered = _format_table_rows(rows)
    footer = ""
    if has_more or char_trunc:
        next_row = last_rendered + 1 if last_rendered >= row_start else row_start + len(rows)
        footer = f"\n\n...（后续仍有数据，可传 row_start={next_row} 继续读取）"
    return f"【CSV/TSV 第 {row_start}–{last_rendered} 行】\n" + body + footer


_WIN_OCR_PS = r"""
param([string]$ImgPath)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $t) {
  $m = $asTaskGeneric.MakeGenericMethod($t)
  $task = $m.Invoke($null, @($op))
  $task.Wait() | Out-Null
  return $task.Result
}
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImgPath)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$lang = [Windows.Globalization.Language]::new('zh-Hans-CN')
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if (-not $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if (-not $engine) { exit 2 }
$res = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Write-Output $res.Text
"""


def _ocr_png_windows(png_path: str, timeout: int = 18) -> str:
    """Run built-in Windows WinRT zh-CN OCR on a rendered PDF page image.

    Returns ``""`` on non-Windows hosts; returns an explicit ``[OCR_ERROR: ...]``
    marker on Windows execution/timeout/nonzero-exit failures instead of swallowing them.
    """
    if os.name != "nt":
        return ""
    ps_path = os.path.join(os.path.dirname(png_path), "_win_ocr.ps1")
    try:
        if not os.path.exists(ps_path):
            with open(ps_path, "w", encoding="utf-8") as f:
                f.write(_WIN_OCR_PS)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps_path, png_path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode == 0:
            return (r.stdout or "").strip()
        err_detail = " ".join((r.stderr or r.stdout or "").split())[:200]
        return f"[OCR_ERROR: rc={r.returncode}{(' ' + err_detail) if err_detail else ''}]"
    except subprocess.TimeoutExpired:
        return f"[OCR_ERROR: timeout after {timeout}s]"
    except Exception as exc:
        return f"[OCR_ERROR: {type(exc).__name__}: {exc}]"


def _open_pymupdf(data: bytes):
    try:
        import pymupdf  # type: ignore

        return pymupdf.open(stream=data, filetype="pdf")
    except ImportError:
        import fitz  # type: ignore

        return fitz.open(stream=data, filetype="pdf")


def read_pdf_bytes(data: bytes, *, page: int, max_pages: int) -> str:
    page = max(1, page)
    max_pages = max(1, min(max_pages, 10))
    chunks: list[str] = []
    total_pages = 0
    try:
        doc = _open_pymupdf(data)
        try:
            total_pages = len(doc)
            if page > total_pages:
                return f"PDF 共 {total_pages} 页，请求的起始页 {page} 超出范围。"
            end_p = min(total_pages, page - 1 + max_pages)
            ocr_used = 0
            max_ocr_pages = 3
            with tempfile.TemporaryDirectory(prefix="lan_share_ocr_") as td:
                for pno in range(page - 1, end_p):
                    pg = doc[pno]
                    txt = pg.get_text("text").strip()
                    if len("".join(txt.split())) < 15:
                        if ocr_used < max_ocr_pages:
                            png_path = os.path.join(td, f"p{pno + 1}.png")
                            pg.get_pixmap(dpi=150).save(png_path)
                            ocr_txt = _ocr_png_windows(png_path)
                            ocr_used += 1
                            if ocr_txt.startswith("[OCR_ERROR:"):
                                txt = f"[扫描件自动 OCR 失败]\n{ocr_txt}"
                            elif ocr_txt:
                                txt = f"[扫描件自动 OCR 识别]\n{ocr_txt}"
                            elif not txt:
                                txt = "（本页为扫描件或纯图，未识别出有效文字）"
                        elif not txt:
                            txt = f"（本页为扫描件；单次最多自动 OCR {max_ocr_pages} 页，请传入 page={pno + 1} 分页读取）"
                    chunks.append(f"--- 第 {pno + 1}/{total_pages} 页 ---\n{txt}")
        finally:
            doc.close()
    except ImportError:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(io.BytesIO(data))
        total_pages = len(reader.pages)
        if page > total_pages:
            return f"PDF 共 {total_pages} 页，请求的起始页 {page} 超出范围。"
        end_p = min(total_pages, page - 1 + max_pages)
        for pno in range(page - 1, end_p):
            txt = (reader.pages[pno].extract_text() or "").strip()
            chunks.append(f"--- 第 {pno + 1}/{total_pages} 页 ---\n{txt}")
    out = f"【PDF 共 {total_pages} 页，当前展示第 {page}–{min(total_pages, page + max_pages - 1)} 页】\n" + "\n\n".join(chunks)
    out, _ = _truncate_output(out)
    return out


def read_docx_bytes(data: bytes) -> str:
    import docx  # type: ignore

    d = docx.Document(io.BytesIO(data))
    parts: list[str] = []
    for para in d.paragraphs:
        t = para.text.strip()
        if t:
            parts.append(t)
    for ti, tbl in enumerate(d.tables, start=1):
        parts.append(f"\n[表格 {ti}]")
        for row in tbl.rows:
            cells = [c.text.replace("\r", " ").replace("\n", " ").strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    out, _ = _truncate_output("\n".join(parts))
    return out or "（DOCX 文件未提取到可读文本）"


def _kill_proc_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _cleanup_temp_dir_safe(path: str) -> None:
    """Best-effort temp dir removal with brief retry for Windows LibreOffice profile locks."""
    for delay in (0.0, 0.15, 0.35):
        if delay:
            time.sleep(delay)
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            continue
    shutil.rmtree(path, ignore_errors=True)


def read_legacy_doc_bytes(data: bytes, filename: str) -> str:
    """Convert legacy .doc to text via isolated LibreOffice profile with tree-kill on timeout."""
    soffice = os.environ.get("LAN_SHARE_SOFFICE", "").strip()
    if not soffice:
        for cand in (
            r"D:\tools\LibreOffice\program\soffice.com",
            r"D:\tools\LibreOffice\program\soffice.exe",
            "soffice",
        ):
            if os.path.exists(cand) or (cand == "soffice" and shutil.which(cand)):
                soffice = cand
                break
    if not soffice:
        return "暂不支持直接读取旧版 .doc 格式（未配置 LibreOffice）。"
    td = tempfile.mkdtemp(prefix="lan-doc-")
    try:
        src_copy = Path(td) / (Path(filename).name or "input.doc")
        profile_dir = Path(td) / "lo_profile"
        src_copy.write_bytes(data)
        profile_uri = profile_dir.resolve().as_uri()
        proc = subprocess.Popen(
            [
                soffice,
                f"-env:UserInstallation={profile_uri}",
                "--headless",
                "--norestore",
                "--nofirststartwizard",
                "--convert-to", "txt:Text",
                "--outdir", td,
                str(src_copy),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            _, stderr_bytes = proc.communicate(timeout=25)
        except subprocess.TimeoutExpired:
            _kill_proc_tree(proc.pid)
            try:
                proc.communicate(timeout=3)
            except Exception:
                pass
            return "旧版 .doc 文件转换超时，已安全终止。"
        txt_files = list(Path(td).glob("*.txt"))
        if not txt_files:
            err_tail = _decode_bytes(stderr_bytes or b"").strip().replace("\r", " ").replace("\n", " ")[:300]
            if err_tail:
                return f"旧版 .doc 文件未能转换为纯文本（rc={proc.returncode}：{err_tail}）。"
            return f"旧版 .doc 文件未能转换为纯文本（rc={proc.returncode}）。"
        text = _decode_bytes(txt_files[0].read_bytes())
        out, _ = _truncate_output(text)
        return out
    finally:
        _cleanup_temp_dir_safe(td)


def read_file_content(
    file_path: str,
    *,
    max_bytes: int,
    sheet: str,
    row_start: int,
    row_limit: int,
    page: int,
    max_pages: int,
) -> str:
    data, err = _read_file_bytes_safe(file_path, max_bytes)
    if err or data is None:
        return err or "读取文件失败。"

    ext = Path(file_path).suffix.lower()
    if ext in SUPPORTED_EXCEL_EXTS:
        return read_excel_bytes(data, ext, sheet=sheet, row_start=row_start, row_limit=row_limit)
    if ext in {".csv", ".tsv"}:
        return read_csv_bytes(data, ext, row_start=row_start, row_limit=row_limit)
    if ext == ".pdf":
        return read_pdf_bytes(data, page=page, max_pages=max_pages)
    if ext == ".docx":
        return read_docx_bytes(data)
    if ext == ".doc":
        return read_legacy_doc_bytes(data, Path(file_path).name)
    if ext in SUPPORTED_TEXT_EXTS:
        out, _ = _truncate_output(_decode_bytes(data))
        return out
    return f"不支持直接解析该文件格式（{ext or '无后缀'}）。目前支持：.xlsx/.xlsm/.xls/.csv/.tsv/.pdf/.docx/.doc/.txt/.md/.json。"


# ---------- Content grep (in-memory BytesIO, deadline-aware, error-visible) ----------

def _matches_all_tokens(haystack_low: str, tokens: list[str]) -> bool:
    return all(tok in haystack_low for tok in tokens)


def _grep_one_file(
    file_path: str,
    rel_name: str,
    tokens: list[str],
    *,
    max_bytes: int,
    max_hits_per_file: int,
    deadline: float,
) -> tuple[list[str], str | None]:
    """Return (hits, error_tag_or_None)."""
    if time.monotonic() >= deadline:
        return [], None
    ext = Path(file_path).suffix.lower()
    if ext not in SUPPORTED_READ_EXTS or ext == ".doc":
        return [], None

    data, err = _read_file_bytes_safe(file_path, max_bytes)
    if err or data is None:
        return [], err

    hits: list[str] = []
    try:
        if ext in {".xlsx", ".xlsm"}:
            import openpyxl  # type: ignore

            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            try:
                for sname in wb.sheetnames:
                    ws = wb[sname]
                    for rno, row in enumerate(ws.iter_rows(values_only=True), start=1):
                        if rno % 200 == 0 and time.monotonic() >= deadline:
                            return hits, None
                        cells = [str(v).replace("\n", " ").strip() for v in row if v is not None and str(v).strip() != ""]
                        if not cells:
                            continue
                        joined = " | ".join(cells)
                        if _matches_all_tokens(joined.lower(), tokens):
                            hits.append(f"{rel_name} [{sname}!R{rno}]: {joined[:260]}")
                            if len(hits) >= max_hits_per_file:
                                return hits, None
            finally:
                wb.close()
        elif ext == ".xls":
            import xlrd  # type: ignore

            wb = xlrd.open_workbook(file_contents=data)
            for sname in wb.sheet_names():
                ws = wb.sheet_by_name(sname)
                for r in range(ws.nrows):
                    if r % 200 == 0 and time.monotonic() >= deadline:
                        return hits, None
                    cells = []
                    for c in range(ws.ncols):
                        v = ws.cell_value(r, c)
                        if isinstance(v, float) and v.is_integer():
                            v = int(v)
                        s = str(v).replace("\n", " ").strip()
                        if s:
                            cells.append(s)
                    if not cells:
                        continue
                    joined = " | ".join(cells)
                    if _matches_all_tokens(joined.lower(), tokens):
                        hits.append(f"{rel_name} [{sname}!R{r + 1}]: {joined[:260]}")
                        if len(hits) >= max_hits_per_file:
                            return hits, None
        elif ext in {".csv", ".tsv"} | SUPPORTED_TEXT_EXTS:
            for lno, line in enumerate(_decode_bytes(data).splitlines(), start=1):
                if lno % 500 == 0 and time.monotonic() >= deadline:
                    return hits, None
                if _matches_all_tokens(line.lower(), tokens):
                    hits.append(f"{rel_name}:L{lno}: {line.strip()[:260]}")
                    if len(hits) >= max_hits_per_file:
                        return hits, None
        elif ext == ".docx":
            import docx  # type: ignore

            d = docx.Document(io.BytesIO(data))
            for idx, para in enumerate(d.paragraphs, start=1):
                t = para.text.strip()
                if t and _matches_all_tokens(t.lower(), tokens):
                    hits.append(f"{rel_name} [P{idx}]: {t[:260]}")
                    if len(hits) >= max_hits_per_file:
                        return hits, None
            for ti, tbl in enumerate(d.tables, start=1):
                for ri, row in enumerate(tbl.rows, start=1):
                    joined = " | ".join(c.text.replace("\n", " ").strip() for c in row.cells if c.text.strip())
                    if joined and _matches_all_tokens(joined.lower(), tokens):
                        hits.append(f"{rel_name} [T{ti}!R{ri}]: {joined[:260]}")
                        if len(hits) >= max_hits_per_file:
                            return hits, None
        elif ext == ".pdf":
            try:
                import fitz  # type: ignore

                doc = fitz.open(stream=data, filetype="pdf")
                try:
                    for pno in range(len(doc)):
                        if time.monotonic() >= deadline:
                            return hits, None
                        for line in doc[pno].get_text("text").splitlines():
                            if _matches_all_tokens(line.lower(), tokens):
                                hits.append(f"{rel_name} [P{pno + 1}]: {line.strip()[:260]}")
                                if len(hits) >= max_hits_per_file:
                                    return hits, None
                finally:
                    doc.close()
            except ImportError:
                import pypdf  # type: ignore

                reader = pypdf.PdfReader(io.BytesIO(data))
                for pno, pg in enumerate(reader.pages):
                    if time.monotonic() >= deadline:
                        return hits, None
                    for line in (pg.extract_text() or "").splitlines():
                        if _matches_all_tokens(line.lower(), tokens):
                            hits.append(f"{rel_name} [P{pno + 1}]: {line.strip()[:260]}")
                            if len(hits) >= max_hits_per_file:
                                return hits, None
        return hits, None
    except Exception as e:
        return hits, f"{type(e).__name__}: {e}"


# ---------- Actions ----------

def action_shares(cfg: dict[str, Any], caller: str) -> tuple[int, str]:
    auth = authorized_shares_for_caller(cfg, caller)
    if not auth:
        return 0, "您当前没有已开通的网上邻居共享目录权限。如需访问特定共享目录，请联系管理员开通。"
    lines = [f"您当前有权限访问以下 {len(auth)} 个网上邻居共享目录（调用其他动作时请传入对应 `share` 标识）："]
    for sid, sc in auth.items():
        name = sc.get("name") or sid
        desc = sc.get("description") or ""
        aliases = sc.get("aliases") or []
        group_tag = "支持私聊与群聊" if sc.get("allow_in_group", False) else "仅限私聊"
        alias_s = f"，别名：{', '.join(aliases)}" if aliases else ""
        lines.append(f"- share=`{sid}` | 名称：{name}（{group_tag}{alias_s}）")
        if desc:
            lines.append(f"  说明：{desc}")
    return 0, "\n".join(lines)


def action_list(
    cfg: dict[str, Any], caller: str, share_arg: str, rel_path: str, limit: int, is_group: bool
) -> tuple[int, str]:
    sid, sc, err = resolve_authorized_share(cfg, caller, share_arg, is_group=is_group)
    if err or not sc or not sid:
        return 1, err or "无权访问"
    root, rerr = ensure_share_accessible(sid, sc)
    if rerr or not root:
        return 1, rerr or "目录不可达"
    target, perr = resolve_safe_subpath(root, rel_path)
    if perr or not target:
        return 1, perr or "路径非法"
    if not os.path.isdir(target):
        return 1, f"路径 `{rel_path or '.'}` 不是目录或不存在。"

    limit = max(1, min(limit, 200))
    dirs: list[tuple[str, float]] = []
    files: list[tuple[str, int, float]] = []
    try:
        with os.scandir(target) as it:
            for e in it:
                if e.name.startswith("~$") or e.name.startswith("."):
                    continue
                if _is_symlink_or_junction(e.path):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if e.is_dir(follow_symlinks=False):
                    dirs.append((e.name, st.st_mtime))
                elif e.is_file(follow_symlinks=False):
                    files.append((e.name, st.st_size, st.st_mtime))
    except OSError as e:
        return 1, f"列目录失败：{e}"

    dirs.sort(key=lambda x: x[0].lower())
    files.sort(key=lambda x: x[0].lower())
    rel_here = _rel_display(root, target)
    lines = [
        f"【共享目录】`{sid}`（{sc.get('name') or sid}） / 路径：`{rel_here}`",
        f"共 {len(dirs)} 个子目录、{len(files)} 个文件：",
    ]
    shown = 0
    for name, mtime in dirs:
        if shown >= limit:
            break
        lines.append(f"[DIR]  {name}/  （{_fmt_mtime(mtime)}）")
        shown += 1
    for name, size, mtime in files:
        if shown >= limit:
            break
        lines.append(f"[FILE] {name}  （{_human_size(size)}，{_fmt_mtime(mtime)}）")
        shown += 1
    total = len(dirs) + len(files)
    if total > shown:
        lines.append(f"...（仅展示前 {shown} 项，共 {total} 项；可用 `action=search` 按名称过滤）")
    return 0, "\n".join(lines)


def action_search(
    cfg: dict[str, Any],
    caller: str,
    share_arg: str,
    rel_path: str,
    query: str,
    depth: int,
    limit: int,
    ext_filter: str,
    is_group: bool,
) -> tuple[int, str]:
    sid, sc, err = resolve_authorized_share(cfg, caller, share_arg, is_group=is_group)
    if err or not sc or not sid:
        return 1, err or "无权访问"
    root, rerr = ensure_share_accessible(sid, sc)
    if rerr or not root:
        return 1, rerr or "目录不可达"
    target, perr = resolve_safe_subpath(root, rel_path)
    if perr or not target:
        return 1, perr or "路径非法"
    if not os.path.isdir(target):
        return 1, f"搜索起点 `{rel_path or '.'}` 不是目录或不存在。"

    tokens = [t.lower() for t in re.split(r"\s+", (query or "").strip()) if t]
    if not tokens and not ext_filter:
        return 1, "请提供 `query`（文件名/文件夹名关键词）或 `ext`（后缀过滤）。"

    exts = {("." + e.strip().lstrip(".").lower()) for e in ext_filter.split(",") if e.strip()} if ext_filter else set()
    max_depth = max(1, min(depth, 6))
    limit = max(1, min(limit, 100))

    matches: list[str] = []
    scanned_dirs = 0
    deadline = time.monotonic() + 20.0
    queue: deque[tuple[str, int]] = deque([(target, 0)])

    while queue and len(matches) < limit and time.monotonic() < deadline:
        cur_dir, d = queue.popleft()
        scanned_dirs += 1
        try:
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda x: x.name.lower())
        except OSError:
            continue
        for e in entries:
            if e.name.startswith("~$") or e.name.startswith("."):
                continue
            if _is_symlink_or_junction(e.path):
                continue
            is_d = e.is_dir(follow_symlinks=False)
            rel_item = _rel_display(root, e.path)
            name_low = rel_item.lower()
            if is_d:
                if (not exts) and (not tokens or _matches_all_tokens(name_low, tokens)):
                    matches.append(f"[DIR]  {rel_item}/")
                if d + 1 < max_depth:
                    queue.append((e.path, d + 1))
            else:
                e_ext = Path(e.name).suffix.lower()
                if exts and e_ext not in exts:
                    continue
                if not tokens or _matches_all_tokens(name_low, tokens):
                    try:
                        st = e.stat(follow_symlinks=False)
                        matches.append(f"[FILE] {rel_item}  （{_human_size(st.st_size)}，{_fmt_mtime(st.st_mtime)}）")
                    except OSError:
                        matches.append(f"[FILE] {rel_item}")
            if len(matches) >= limit:
                break

    if not matches:
        return 0, f"在 `{sid}`（路径 `{_rel_display(root, target)}`，已扫描 {scanned_dirs} 个目录）下未找到匹配 `{query}` 的文件或文件夹。"
    header = f"【文件名检索】`{sid}` | 关键词：`{query or '(全部)'}` | 命中 {len(matches)} 项："
    return 0, header + "\n" + "\n".join(matches)


def action_read(
    cfg: dict[str, Any],
    caller: str,
    share_arg: str,
    rel_path: str,
    *,
    sheet: str,
    row_start: int,
    row_limit: int,
    page: int,
    max_pages: int,
    is_group: bool,
) -> tuple[int, str]:
    sid, sc, err = resolve_authorized_share(cfg, caller, share_arg, is_group=is_group)
    if err or not sc or not sid:
        return 1, err or "无权访问"
    if not (rel_path or "").strip():
        return 1, "读取文件必须提供 `path`（共享目录内的相对文件路径）。"
    root, rerr = ensure_share_accessible(sid, sc)
    if rerr or not root:
        return 1, rerr or "目录不可达"
    target, perr = resolve_safe_subpath(root, rel_path)
    if perr or not target:
        return 1, perr or "路径非法"
    if not os.path.isfile(target):
        return 1, f"文件 `{rel_path}` 不存在或不是普通文件。"

    max_bytes = int(sc.get("max_file_bytes") or DEFAULT_MAX_FILE_BYTES)
    content = read_file_content(
        target,
        max_bytes=max_bytes,
        sheet=sheet,
        row_start=row_start,
        row_limit=row_limit,
        page=page,
        max_pages=max_pages,
    )
    rel_disp = _rel_display(root, target)
    return 0, f"【文件读取】`{sid}` / `{rel_disp}`\n{content}"


def action_grep(
    cfg: dict[str, Any],
    caller: str,
    share_arg: str,
    rel_path: str,
    query: str,
    depth: int,
    limit: int,
    ext_filter: str,
    is_group: bool,
) -> tuple[int, str]:
    sid, sc, err = resolve_authorized_share(cfg, caller, share_arg, is_group=is_group)
    if err or not sc or not sid:
        return 1, err or "无权访问"
    tokens = [t.lower() for t in re.split(r"\s+", (query or "").strip()) if t]
    if not tokens:
        return 1, "内容检索必须提供 `query` 关键词（支持空格分隔多词同时匹配）。"
    root, rerr = ensure_share_accessible(sid, sc)
    if rerr or not root:
        return 1, rerr or "目录不可达"
    target, perr = resolve_safe_subpath(root, rel_path)
    if perr or not target:
        return 1, perr or "路径非法"

    exts = {("." + e.strip().lstrip(".").lower()) for e in ext_filter.split(",") if e.strip()} if ext_filter else set()
    max_bytes = int(sc.get("max_file_bytes") or DEFAULT_MAX_FILE_BYTES)
    max_depth = max(1, min(depth, 5))
    limit = max(1, min(limit, 50))
    deadline = time.monotonic() + MAX_GREP_SECONDS

    root_real = os.path.realpath(root)
    files_to_scan: list[str] = []
    dir_errors = 0
    dir_sample_error = ""
    if os.path.isfile(target):
        files_to_scan.append(target)
    elif os.path.isdir(target):
        queue: deque[tuple[str, int]] = deque([(target, 0)])
        while queue and len(files_to_scan) < MAX_GREP_FILES and time.monotonic() < deadline:
            cur_dir, d = queue.popleft()
            try:
                with os.scandir(cur_dir) as it:
                    entries = sorted(it, key=lambda x: x.name.lower())
            except OSError as e:
                dir_errors += 1
                if not dir_sample_error:
                    dir_sample_error = f"{_rel_display(root, cur_dir)}: {e}"
                continue
            for e in entries:
                if e.name.startswith("~$") or e.name.startswith("."):
                    continue
                if _is_symlink_or_junction(e.path):
                    continue
                if e.is_dir(follow_symlinks=False):
                    if d + 1 < max_depth:
                        queue.append((e.path, d + 1))
                elif e.is_file(follow_symlinks=False):
                    e_ext = Path(e.name).suffix.lower()
                    if e_ext not in SUPPORTED_READ_EXTS or e_ext == ".doc":
                        continue
                    if exts and e_ext not in exts:
                        continue
                    files_to_scan.append(e.path)
                    if len(files_to_scan) >= MAX_GREP_FILES:
                        break
    else:
        return 1, f"检索路径 `{rel_path or '.'}` 不存在。"

    all_hits: list[str] = []
    scanned = 0
    failed_count = 0
    skipped_boundary = 0
    sample_error = ""
    timed_out = False

    for fp in files_to_scan:
        if time.monotonic() >= deadline:
            timed_out = True
            break
        try:
            fp_real = os.path.realpath(fp)
            if not _is_within_root(root_real, fp_real):
                skipped_boundary += 1
                if not sample_error:
                    sample_error = f"{fp}: 路径边界校验未通过（不在根目录范围内）"
                continue
        except OSError as e:
            failed_count += 1
            if not sample_error:
                sample_error = f"{fp}: {e}"
            continue
        scanned += 1
        rel_f = _rel_display(root, fp_real)
        file_hits, ferr = _grep_one_file(
            fp_real,
            rel_f,
            tokens,
            max_bytes=max_bytes,
            max_hits_per_file=min(10, limit - len(all_hits)),
            deadline=deadline,
        )
        if ferr:
            failed_count += 1
            if not sample_error:
                sample_error = f"{rel_f}: {ferr}"
        all_hits.extend(file_hits)
        if len(all_hits) >= limit:
            break

    notes: list[str] = []
    if dir_errors:
        notes.append(f"注意：有 {dir_errors} 个子目录无法遍历（示例：{dir_sample_error}）")
    if skipped_boundary:
        notes.append(f"注意：有 {skipped_boundary} 个文件因路径边界校验未通过被跳过（示例：{sample_error}）")
    if failed_count:
        notes.append(f"注意：有 {failed_count} 个文件读取/解析失败（示例：{sample_error}）")
    if timed_out:
        notes.append("已达单次检索时间上限，建议缩小 `path` 子目录后重查。")

    if not all_hits:
        tail = ("\n" + "\n".join(notes)) if notes else ""
        if scanned == 0 and (dir_errors or skipped_boundary or failed_count):
            return 1, f"检索 `{sid}` 失败：未能成功扫描任何文件（目录异常 {dir_errors}、边界跳过 {skipped_boundary}、文件失败 {failed_count}）。{tail}"
        return 0, f"在 `{sid}`（已扫描 {scanned} 个文件）中未匹配到内容关键词 `{query}`。建议先用 `action=list` 或 `action=search` 定位子目录再查。{tail}"
    header = f"【内容检索】`{sid}` | 关键词：`{query}` | 扫描 {scanned} 个文件，命中 {len(all_hits)} 条："
    out = header + "\n" + "\n".join(all_hits)
    if notes:
        out += "\n\n" + "\n".join(notes)
    out, _ = _truncate_output(out)
    return 0, out


def action_admin_list(cfg: dict[str, Any], caller: str, is_group: bool) -> tuple[int, str]:
    if not is_admin(cfg, caller):
        return 1, "仅管理员可查看全部网上邻居共享目录权限配置。"
    if is_group:
        return 1, "为防止权限名单与路径泄露，管理员查询/修改权限操作仅限私聊执行。"
    shares = cfg.get("shares") or {}
    admins = cfg.get("admins") or []
    lines = [
        f"【网上邻居权限总览】管理员：{', '.join(str(a) for a in admins)}",
        f"共配置 {len(shares)} 个共享目录：",
    ]
    for sid, sc in shares.items():
        allow = effective_allow_users(sc)
        user_list = [f"{name}({uid})" if name else uid for uid, name in allow.items()]
        status = "启用" if sc.get("enabled", True) else "停用"
        grp = "允许群聊" if sc.get("allow_in_group", False) else "仅限私聊"
        lines.append(f"\n- `{sid}` | {sc.get('name') or sid} [{status} / {grp}]")
        lines.append(f"  路径：{sc.get('path') or '(未配置)'}")
        lines.append(f"  授权人数（{len(user_list)}）：{', '.join(user_list) if user_list else '(无)'}")
    return 0, "\n".join(lines)


def action_grant(
    cfg_path: str, caller: str, share_arg: str, user_id: str, user_name: str, is_group: bool
) -> tuple[int, str]:
    if is_group:
        return 1, "为防止权限误操作，管理员授权操作仅限私聊执行。"
    sid = (share_arg or "").strip()
    uid = _normalize_id(user_id)
    if not sid or not uid:
        return 1, "授权必须同时提供 `share` 与 `user_id`。"
    with _ConfigFileLock(cfg_path):
        cfg = load_config(cfg_path)
        if not is_admin(cfg, caller):
            return 1, "仅管理员可调整网上邻居共享目录权限。"
        shares = cfg.get("shares") or {}
        if sid not in shares:
            return 1, f"未找到共享目录标识 `{sid}`。"
        allow = _normalize_allow_users(shares[sid].get("allow_users"))
        allow[uid] = (user_name or allow.get(uid) or "").strip()
        shares[sid]["allow_users"] = allow
        save_config_atomic(cfg_path, cfg)
    label = f"{allow[uid]}({uid})" if allow[uid] else uid
    return 0, f"已为 {label} 开通共享目录 `{sid}`（{shares[sid].get('name') or sid}）的只读访问权限，立即生效。"


def action_revoke(
    cfg_path: str, caller: str, share_arg: str, user_id: str, is_group: bool
) -> tuple[int, str]:
    if is_group:
        return 1, "为防止权限误操作，管理员收回权限操作仅限私聊执行。"
    sid = (share_arg or "").strip()
    uid = _normalize_id(user_id)
    if not sid or not uid:
        return 1, "收回权限必须同时提供 `share` 与 `user_id`。"
    with _ConfigFileLock(cfg_path):
        cfg = load_config(cfg_path)
        if not is_admin(cfg, caller):
            return 1, "仅管理员可调整网上邻居共享目录权限。"
        shares = cfg.get("shares") or {}
        if sid not in shares:
            return 1, f"未找到共享目录标识 `{sid}`。"
        allow = _normalize_allow_users(shares[sid].get("allow_users"))
        dept_users = _normalize_allow_users(shares[sid].get("dept_users"))
        if uid not in allow:
            if uid in dept_users:
                return 0, f"用户 `{uid}` 不在个人授权名单 `allow_users` 中，但仍通过部门同步名单 `dept_users` 继承访问权限；如需禁用请调整部门规则。"
            return 0, f"用户 `{uid}` 本就不在 `{sid}` 的授权名单中，无需重复移除。"
        removed_name = allow.pop(uid, "")
        shares[sid]["allow_users"] = allow
        save_config_atomic(cfg_path, cfg)
    label = f"{removed_name}({uid})" if removed_name else uid
    extra_note = "（注意：该用户仍在部门同步名单 dept_users 中，仍保有部门访问权限）" if uid in dept_users else ""
    return 0, f"已收回 {label} 对共享目录 `{sid}` 的个人临时访问权限，立即生效。{extra_note}"




def _allowed_export_roots(cfg: dict[str, Any]) -> list[Path]:
    """Return configured allowlist root directories for action_export (fail-closed)."""
    env_raw = (
        os.environ.get("LAN_SHARE_EXPORT_ROOTS", "").strip()
        or os.environ.get("LAN_SHARE_EXPORT_ROOT", "").strip()
    )
    if env_raw:
        parts = env_raw.split(";") if os.name == "nt" else re.split(r"[;:]", env_raw)
        roots = [Path(p.strip()).resolve() for p in parts if p.strip()]
        if roots:
            return roots
    cfg_roots = cfg.get("export_roots")
    if isinstance(cfg_roots, list):
        roots = [Path(str(p).strip()).resolve() for p in cfg_roots if str(p).strip()]
        if roots:
            return roots
    cfg_single = str(cfg.get("export_root") or "").strip()
    if cfg_single:
        return [Path(cfg_single).resolve()]
    return [Path(DEFAULT_EXPORT_ROOT).resolve()]


def action_export(
    cfg: dict,
    caller: str,
    share_ref: str,
    rel_path: str,
    export_dir: str = "",
    is_group: bool = False,
) -> tuple[int, str]:
    """DM-only: copy an authorized LAN share file into caller's private export directory for deliver_file."""
    if is_group:
        return 1, "为防内部文件外泄，群聊禁止导出共享盘原件；请在私聊中使用。"
    sid, share_cfg, err = resolve_authorized_share(cfg, caller, share_ref, is_group=False)
    if err:
        return 1, err
    no_exp_raw = share_cfg.get("no_export_users") or {}
    no_exp_ids = {_normalize_id(k) for k in (no_exp_raw.keys() if isinstance(no_exp_raw, dict) else no_exp_raw)}
    if _normalize_id(caller) in no_exp_ids and not is_admin(cfg, caller):
        return 1, "EXPORT_FORBIDDEN: 当前账号对该目录仅开通只读查询权限（可搜索/查阅内容），不允许下载或导出原件。"
    if not (rel_path or "").strip():
        return 1, "请指定要导出的文件路径（path）。"
    root, rerr = ensure_share_accessible(sid, share_cfg)
    if rerr or not root:
        return 1, rerr or "目录不可达"
    full_path, perr = resolve_safe_subpath(root, rel_path)
    if perr:
        return 1, perr
    if not os.path.isfile(full_path):
        return 1, f"文件不存在或不是普通文件：{rel_path}"
    try:
        size = os.path.getsize(full_path)
    except OSError as exc:
        return 1, f"无法读取文件大小：{exc}"
    max_export_bytes = 25 * 1024 * 1024
    if size <= 0 or size > max_export_bytes:
        return 1, f"文件大小超出私聊导出上限（{size} bytes，上限 25MB）。"

    raw_caller_id = _normalize_id(caller)
    if raw_caller_id in ("", ".", ".."):
        return 1, "EXPORT_DIR_DENIED: 非法的导出调用者标识。"
    safe_caller = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_caller_id).strip("._")
    if not safe_caller or safe_caller in (".", ".."):
        return 1, "EXPORT_DIR_DENIED: 非法的导出调用者标识。"

    allowed_roots = _allowed_export_roots(cfg)
    req_export = (export_dir or "").strip()
    if req_export:
        if "\x00" in req_export or ".." in re.split(r"[\\/]+", req_export):
            return 1, "EXPORT_DIR_DENIED: --export-dir 不允许包含 '..' 或非法字符。"
        if os.path.lexists(req_export) and _is_symlink_or_junction(req_export):
            return 1, "EXPORT_DIR_DENIED: --export-dir 禁止指向符号链接或目录联接点。"
        cand_dir = Path(req_export).resolve()
        if not any(cand_dir.is_relative_to(r) for r in allowed_roots):
            return 1, "EXPORT_DIR_DENIED: --export-dir 不在受控导出根目录白名单内。"
        base_export_path = cand_dir
    else:
        default_root = allowed_roots[0]
        cand_dir = (default_root / safe_caller).resolve()
        if not cand_dir.is_relative_to(default_root) or cand_dir == default_root:
            return 1, "EXPORT_DIR_DENIED: 默认导出路径越界。"
        base_export_path = cand_dir

    os.makedirs(base_export_path, exist_ok=True)
    orig_name = os.path.basename(full_path)
    safe_name = re.sub(r'[<>:"/\\|?*]+', "_", orig_name).strip() or "exported_file"
    ts = time.strftime("%Y%m%d_%H%M%S")
    dst_path = (base_export_path / f"lan_share_{ts}_{safe_name}").resolve()
    if not dst_path.is_relative_to(base_export_path):
        return 1, "EXPORT_DIR_DENIED: 导出目标文件越界。"
    shutil.copy2(full_path, str(dst_path))
    return 0, f"已导出私聊原件（{size} 字节）：\nEXPORT_PATH: {dst_path}\n（请调用 deliver_file 仅私发给当前对话人）"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Read-only LAN share access CLI with per-folder ACL.")
    p.add_argument("action", choices=["shares", "list", "search", "read", "grep", "export", "admin_list", "grant", "revoke"])
    p.add_argument("--config", default=os.environ.get("DWS_LAN_SHARE_CONFIG", DEFAULT_CONFIG_PATH))
    p.add_argument("--caller", required=True)
    p.add_argument("--is-group", action="store_true")
    p.add_argument("--share", default="")
    p.add_argument("--path", default="")
    p.add_argument("--query", default="")
    p.add_argument("--sheet", default="")
    p.add_argument("--row-start", type=int, default=1)
    p.add_argument("--row-limit", type=int, default=80)
    p.add_argument("--page", type=int, default=1)
    p.add_argument("--max-pages", type=int, default=5)
    p.add_argument("--depth", type=int, default=4)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--ext", default="")
    p.add_argument("--user-id", default="")
    p.add_argument("--user-name", default="")
    p.add_argument("--export-dir", default="")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    t0 = time.monotonic()
    caller = _normalize_id(args.caller)
    try:
        cfg = load_config(args.config)
    except Exception as e:
        print(f"加载网上邻居配置失败：{e}")
        return 1

    try:
        if args.action == "shares":
            code, out = action_shares(cfg, caller)
        elif args.action == "list":
            code, out = action_list(cfg, caller, args.share, args.path, args.limit, args.is_group)
        elif args.action == "search":
            code, out = action_search(cfg, caller, args.share, args.path, args.query, args.depth, args.limit, args.ext, args.is_group)
        elif args.action == "read":
            code, out = action_read(
                cfg, caller, args.share, args.path,
                sheet=args.sheet, row_start=args.row_start, row_limit=args.row_limit,
                page=args.page, max_pages=args.max_pages, is_group=args.is_group,
            )
        elif args.action == "grep":
            code, out = action_grep(cfg, caller, args.share, args.path, args.query, args.depth, args.limit, args.ext, args.is_group)
        elif args.action == "export":
            code, out = action_export(cfg, caller, args.share, args.path, export_dir=args.export_dir, is_group=args.is_group)
        elif args.action == "admin_list":
            code, out = action_admin_list(cfg, caller, args.is_group)
        elif args.action == "grant":
            code, out = action_grant(args.config, caller, args.share, args.user_id, args.user_name, args.is_group)
        elif args.action == "revoke":
            code, out = action_revoke(args.config, caller, args.share, args.user_id, args.is_group)
        else:
            code, out = 1, f"未知动作：{args.action}"
    except Exception as e:
        code, out = 1, f"执行异常（{type(e).__name__}）：{e}"

    append_audit(
        args.config,
        {
            "caller": caller,
            "caller_name": caller_name_from_cfg(cfg, caller),
            "is_group": bool(args.is_group),
            "action": args.action,
            "share": args.share,
            "path": args.path,
            "query": args.query,
            "target_user_id": _normalize_id(args.user_id) if args.user_id else "",
            "target_user_name": args.user_name or "",
            "ok": code == 0,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        },
    )
    if code == 0 and _LAST_MIRROR_BANNER:
        out = f"{_LAST_MIRROR_BANNER}\n{out}"
    print(out)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
