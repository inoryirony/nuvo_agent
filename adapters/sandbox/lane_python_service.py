#!/usr/bin/env python3
"""Sandboxed per-lane Python execution adapter (`kind: exec` tool `lane_python`).

Provides an isolated Python execution environment scoped strictly to ``caller["lane_dir"]``:
- Minimal whitelist environment (zero host secrets, zero ``PULSAR_CAP_TOKEN``).
- Cross-platform containment:
  - macOS: thin ``sandbox-exec -p`` Seatbelt profile with explicit ``(allow process-fork)``,
    ``(deny network*)``, writes restricted to ``<lane_dir>/{exports,tmp}`` and ``/dev/null``,
    and reads restricted away from ``~/.ssh`` and sibling lanes; falls back to audit hook if
    ``sandbox-exec`` is unavailable.
  - Linux: ``bwrap --unshare-net`` when installed and runnable; otherwise audit hook.
  - Windows: Win32 JobObject (``KILL_ON_JOB_CLOSE``) + ``sys.addaudithook`` blocking network,
    process spawning, registry access, and writes outside ``<lane_dir>/{exports,tmp}``.
- Defense-in-depth ``sys.addaudithook`` runs inside the child bootstrap on all platforms.
- Snapshots ``<lane_dir>/exports/`` before and after execution to report ``created_files``.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes
import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._tool_compat import (  # noqa: E402
    is_owner_caller,
    is_reparse_or_symlink,
    validate_lane_dir,
)
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

_logger = logging.getLogger(__name__)

SERVICE_NAME = "sandbox"
LOCK_NAME = "lane_python"
DEFAULT_TIMEOUT_SEC = 30
MAX_TIMEOUT_SEC = 120
MAX_OUTPUT_BYTES = 16 * 1024
MAX_CODE_BYTES = 256 * 1024
_ALLOW_UNISOLATED_ENV = "NUVO_LANE_PYTHON_ALLOW_UNISOLATED_NON_OWNER"
_AUDIT_ONLY_BACKENDS = frozenset({"audit_hook", "win32_job_audit_hook"})
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__sandbox__", "mcp__lane_python__")

_PASSTHROUGH_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "PATHEXT",
    "LANG",
    "LC_ALL",
)

# Bootstrap template executed inside the sandboxed child Python process.
# Uses JSON-encoded config passed via argv[1] so no user data is interpolated into code.
_RUNNER_BOOTSTRAP = r"""
import builtins
import json
import os
import sys


def _install_sandbox_and_run():
    _cfg = json.loads(open(sys.argv[1], "r", encoding="utf-8").read())
    _code_path = _cfg["code_path"]

    # Snapshot critical helpers into immutable closure locals before installing the hook.
    _realpath = os.path.realpath
    _normcase = os.path.normcase
    _abspath = os.path.abspath
    _fsdecode = os.fsdecode
    _sep = os.sep
    _isinstance = isinstance
    _type = type
    _int = int
    _str = str
    _len = len
    _any = any
    _getattr = getattr
    _PermissionError = PermissionError
    _TypeError = TypeError
    _OSError = OSError
    _dev_null_paths = (
        _normcase("/dev/null"),
        _normcase("nul"),
        _normcase(os.devnull),
    )

    _lane_dir = _realpath(_cfg["lane_dir"])
    _write_roots = tuple(_normcase(_realpath(p)) for p in _cfg["write_roots"])
    _deny_read_roots = tuple(_normcase(_realpath(p)) for p in _cfg.get("deny_read_roots", ()))
    _lane_parent = _normcase(_realpath(os.path.dirname(_lane_dir)))
    _sys_read_roots = tuple(_normcase(_realpath(p)) for p in _cfg.get("sys_read_roots", ()))
    _lane_dir_norm = _normcase(_lane_dir)
    _enforce_read = bool(_cfg.get("enforce_read", False))
    _allow_fork = bool(_cfg.get("allow_fork", False))

    _write_flag_mask = (
        _getattr(os, "O_WRONLY", 0)
        | _getattr(os, "O_RDWR", 0)
        | _getattr(os, "O_CREAT", 0)
        | _getattr(os, "O_TRUNC", 0)
        | _getattr(os, "O_APPEND", 0)
    )

    def _is_within_norm(norm_real: str, norm_roots: tuple[str, ...]) -> bool:
        for norm_root in norm_roots:
            if norm_real == norm_root:
                return True
            prefix = norm_root if norm_root.endswith(_sep) else norm_root + _sep
            if norm_real.startswith(prefix):
                return True
        return False

    def _resolve_norm(path_str: str) -> str | None:
        try:
            real = _realpath(path_str)
        except _OSError:
            return None
        return _normcase(real)

    def _is_dev_null(path_str: str) -> bool:
        try:
            low = _normcase(_abspath(path_str))
        except _OSError:
            return False
        return low in _dev_null_paths

    def _check_write_target(target: object, event: str) -> None:
        if _isinstance(target, _int) or target is None:
            return
        try:
            p = _fsdecode(target)
        except _TypeError:
            return
        if not p or _is_dev_null(p):
            return
        norm_real = _resolve_norm(p)
        if norm_real is None or not _is_within_norm(norm_real, _write_roots):
            raise _PermissionError(f"lane_python blocked {event} outside allowed lane dirs: {p}")

    def _check_read_target(target: object, event: str) -> None:
        if _isinstance(target, _int) or target is None:
            return
        try:
            p = _fsdecode(target)
        except _TypeError:
            return
        if not p or _is_dev_null(p):
            return
        norm_real = _resolve_norm(p)
        if norm_real is None:
            return
        if _is_within_norm(norm_real, (_lane_dir_norm,)):
            return
        if _deny_read_roots and _is_within_norm(norm_real, _deny_read_roots):
            raise _PermissionError(f"lane_python blocked {event} on denied path: {p}")
        if _enforce_read:
            if _is_within_norm(norm_real, _sys_read_roots):
                return
            if _lane_parent and _is_within_norm(norm_real, (_lane_parent,)):
                raise _PermissionError(f"lane_python blocked {event} on sibling lane path: {p}")
            # Fail-closed on reads outside lane_dir and explicit system read roots.
            raise _PermissionError(f"lane_python blocked {event} outside allowed read roots: {p}")

    def _is_valid_dir_fd(val: object) -> bool:
        return val is None or (_type(val) is _int and val == -1)

    def _has_dir_fd(args: tuple[object, ...], indices: tuple[int, ...]) -> bool:
        for idx in indices:
            if idx < _len(args) and not _is_valid_dir_fd(args[idx]):
                return True
        return False

    # Note: _RUNNER_BOOTSTRAP is defense-in-depth for owner / explicit opt-in runs only.
    # For non-owner callers, the real isolation boundary is macOS Seatbelt / Linux bwrap /
    # default fail-closed (OS_SANDBOX_UNAVAILABLE) on Windows or hosts without an OS sandbox.
    # Wrap os.open (and posix/nt.open if present) because CPython's `open` audit event
    # does not always expose the `dir_fd` argument reliably.
    _orig_os_open = os.open

    def _safe_os_open(path, flags, mode=0o777, *, dir_fd=None):
        if not _is_valid_dir_fd(dir_fd):
            raise _PermissionError("lane_python blocked os.open with dir_fd")
        return _orig_os_open(path, flags, mode)

    os.open = _safe_os_open
    for _mod_name in ("posix", "nt"):
        _mod = sys.modules.get(_mod_name)
        if _mod is not None and hasattr(_mod, "open"):
            setattr(_mod, "open", _safe_os_open)

    _BLOCKED_IMPORT_ROOTS = frozenset(
        {
            "_posixsubprocess",
            "ctypes",
            "_ctypes",
            "subprocess",
            "socket",
            "_socket",
            "ssl",
            "_ssl",
            "winreg",
            "gc",
        }
        | ({"_winapi"} if os.name == "nt" else set())
    )

    _BLOCKED_PREFIXES = (
        "socket.",
        "urllib.",
        "http.client.",
        "subprocess.",
        "winreg.",
        "ctypes.",
        "_winapi.",
    )
    _BLOCKED_EVENTS = frozenset({
        "subprocess.Popen",
        "os.system",
        "os.startfile",
        "os.posix_spawn",
        "os.spawn",
        "os.exec",
        "os.fork",
        "os.forkpty",
        "os.fchdir",
        "sqlite3.connect",
        "ctypes.dlopen",
        "ctypes.dlsym",
        "ctypes.call_function",
        "gc.get_objects",
        "gc.get_referrers",
    })

    _WRITE_DIR_FD_INDEX = {
        "os.remove": (1,),
        "os.unlink": (1,),
        "os.rmdir": (1,),
        "os.mkdir": (2,),
        "os.makedirs": (),
        "os.chmod": (2,),
        "os.chown": (3,),
        "os.truncate": (),
        "os.utime": (3,),
        "shutil.rmtree": (1,),
    }
    _TWO_PATH_DIR_FD_INDEX = {
        "os.rename": (2, 3),
        "os.replace": (2, 3),
        "os.link": (2, 3),
        "os.symlink": (2,),
    }

    def _audit_hook(event: str, args: tuple[object, ...]) -> None:
        if event == "import":
            if args and _isinstance(args[0], _str):
                root = args[0].split(".", 1)[0]
                if root in _BLOCKED_IMPORT_ROOTS:
                    raise _PermissionError(f"lane_python blocked import: {args[0]}")
            return
        if event in _BLOCKED_EVENTS or event.startswith(_BLOCKED_PREFIXES) or event == "_winapi":
            if event == "os.fork" and _allow_fork:
                return
            raise _PermissionError(f"lane_python blocked event: {event}")
        if event == "open":
            if _len(args) > 3 and not _is_valid_dir_fd(args[3]):
                raise _PermissionError("lane_python blocked open with dir_fd")
            path_arg = args[0] if _len(args) > 0 else None
            mode_arg = args[1] if _len(args) > 1 else ""
            flags_arg = args[2] if _len(args) > 2 and _isinstance(args[2], _int) else 0
            is_write = False
            if _isinstance(mode_arg, _str) and _any(ch in mode_arg for ch in ("w", "a", "x", "+")):
                is_write = True
            if flags_arg & _write_flag_mask:
                is_write = True
            if is_write:
                _check_write_target(path_arg, "open(write)")
            else:
                _check_read_target(path_arg, "open(read)")
            return
        if event in ("os.scandir", "os.listdir"):
            if args:
                _check_read_target(args[0], event)
            return
        if event in _TWO_PATH_DIR_FD_INDEX:
            if _has_dir_fd(args, _TWO_PATH_DIR_FD_INDEX[event]):
                raise _PermissionError(f"lane_python blocked {event} with dir_fd")
            if args:
                _check_write_target(args[0], event)
            if _len(args) >= 2:
                _check_write_target(args[1], event)
            return
        if event in _WRITE_DIR_FD_INDEX:
            if _has_dir_fd(args, _WRITE_DIR_FD_INDEX[event]):
                raise _PermissionError(f"lane_python blocked {event} with dir_fd")
            if args:
                _check_write_target(args[0], event)

    # Read user code BEFORE activating audit hook so cleanup/bootstrap files stay internal.
    with open(_code_path, "r", encoding="utf-8") as _fh:
        _user_source = _fh.read()

    sys.modules.pop("_posixsubprocess", None)
    os.chdir(_lane_dir)
    sys.addaudithook(_audit_hook)

    _globals = {
        "__name__": "__main__",
        "__file__": "<lane_python>",
        "__package__": None,
    }
    builtins.exec(builtins.compile(_user_source, "<lane_python>", "exec"), _globals)


_install_sandbox_and_run()
"""


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _truncate_bytes(raw: bytes, limit: int = MAX_OUTPUT_BYTES) -> str:
    if len(raw) <= limit:
        return raw.decode("utf-8", errors="replace")
    head = raw[:limit].decode("utf-8", errors="replace")
    return f"{head}\n...[truncated {len(raw) - limit} bytes]"


def _seatbelt_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _build_minimal_env(lane_dir: Path, tmp_dir: Path, exports_dir: Path, inbox_dir: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _PASSTHROUGH_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    mpl_dir = tmp_dir / "mpl"
    mpl_dir.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "MPLBACKEND": "Agg",
            "MPLCONFIGDIR": str(mpl_dir),
            "TEMP": str(tmp_dir),
            "TMP": str(tmp_dir),
            "TMPDIR": str(tmp_dir),
            "LANE_DIR": str(lane_dir),
            "LANE_INBOX": str(inbox_dir),
            "LANE_EXPORTS": str(exports_dir),
            "LANE_TMP": str(tmp_dir),
        }
    )
    return env


def _snapshot_exports(exports_dir: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if not exports_dir.is_dir():
        return snap
    for root, dirs, files in os.walk(exports_dir, followlinks=False):
        dirs[:] = [d for d in dirs if not is_reparse_or_symlink(Path(root) / d)]
        for fname in files:
            fpath = Path(root) / fname
            if is_reparse_or_symlink(fpath):
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            rel = fpath.relative_to(exports_dir).as_posix()
            snap[rel] = (int(st.st_size), int(st.st_mtime_ns))
    return snap


def _diff_exports(exports_dir: Path, before: dict[str, tuple[int, int]]) -> list[str]:
    after = _snapshot_exports(exports_dir)
    changed: list[str] = []
    for rel, meta in sorted(after.items()):
        if before.get(rel) != meta:
            changed.append(str(exports_dir / rel))
    return changed


def _ensure_lane_subdirs(lane_dir: Path) -> tuple[Path, Path, Path]:
    lane_dir.mkdir(parents=True, exist_ok=True)
    if is_reparse_or_symlink(lane_dir):
        raise AdapterError("FORBIDDEN_PATH", "lane_dir 不能是符号链接或重解析点。")
    inbox_dir = lane_dir / "inbox"
    exports_dir = lane_dir / "exports"
    tmp_dir = lane_dir / "tmp"
    for sub in (inbox_dir, exports_dir, tmp_dir):
        if is_reparse_or_symlink(sub):
            raise AdapterError("FORBIDDEN_PATH", f"lane 子目录不能是符号链接或重解析点：{sub.name}")
        sub.mkdir(parents=True, exist_ok=True)
    (tmp_dir / "mpl").mkdir(parents=True, exist_ok=True)
    return (
        Path(os.path.realpath(str(inbox_dir))),
        Path(os.path.realpath(str(exports_dir))),
        Path(os.path.realpath(str(tmp_dir))),
    )


def _sys_read_roots() -> list[str]:
    candidates: list[str] = [
        sys.executable,
        sys.prefix,
        sys.base_prefix,
        sys.exec_prefix,
        sys.base_exec_prefix,
        os.path.dirname(sys.executable),
    ]
    prefix_real = os.path.normcase(os.path.realpath(sys.prefix))
    base_real = os.path.normcase(os.path.realpath(sys.base_prefix))
    for path_item in sys.path:
        if not path_item or not os.path.isabs(path_item):
            continue
        item_real = os.path.normcase(os.path.realpath(path_item))
        # Only include Python installation / stdlib / site-packages roots, never repo roots.
        if item_real in (prefix_real, base_real) or item_real.startswith(
            (prefix_real + os.sep, base_real + os.sep)
        ):
            candidates.append(path_item)
    if sys.platform == "darwin":
        candidates.extend(
            [
                "/Library/Frameworks",
                "/System/Library",
                "/usr/lib",
                "/usr/share",
                "/opt/homebrew",
                "/usr/local",
                "/private/var/db/dyld",
                "/private/var/db/timezone",
                "/private/var/select",
                "/private/etc/localtime",
            ]
        )
    elif os.name == "posix":
        candidates.extend(
            [
                "/usr/lib",
                "/usr/lib64",
                "/usr/share",
                "/lib",
                "/lib64",
                "/bin",
                "/sbin",
                "/etc/alternatives",
                "/etc/ld.so.cache",
                "/etc/ld.so.conf",
                "/etc/ld.so.conf.d",
                "/etc/localtime",
                "/etc/fonts",
            ]
        )
    elif os.name == "nt":
        win_dir = os.environ.get("WINDIR") or os.environ.get("SYSTEMROOT") or r"C:\Windows"
        candidates.extend([win_dir, str(Path(win_dir) / "Fonts")])
    out: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        if not raw or not os.path.exists(raw):
            continue
        real = os.path.realpath(raw)
        key = os.path.normcase(real)
        if key not in seen:
            seen.add(key)
            out.append(real)
    return out


def _deny_read_roots(lane_dir: Path | None = None) -> list[str]:
    roots: list[str] = []
    seen: set[str] = set()

    def _add(cand: str) -> None:
        if not cand or not os.path.exists(cand):
            return
        real = os.path.realpath(cand)
        key = os.path.normcase(real)
        if key not in seen:
            seen.add(key)
            roots.append(real)

    home = os.path.expanduser("~")
    if home and os.path.isdir(home):
        for rel in (".ssh", ".gnupg", ".aws", ".kube"):
            _add(os.path.join(home, rel))
    if lane_dir is not None:
        lane_real = os.path.realpath(str(lane_dir))
        lane_parent = Path(lane_real).parent
        for sibling_name in ("config", "state"):
            cand = lane_parent / sibling_name
            if cand.exists() and os.path.realpath(str(cand)) != lane_real:
                _add(str(cand))
    return roots


def _python_runtime_read_roots() -> list[str]:
    """Return minimal resolved filesystem roots required for the Python runtime."""
    candidates = [
        sys.prefix,
        sys.base_prefix,
        sys.exec_prefix,
        sys.base_exec_prefix,
        str(Path(sys.executable).parent.parent),
    ]
    roots: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        if not raw or not os.path.exists(raw):
            continue
        real = os.path.realpath(raw)
        if not real or real in ("/", "\\"):
            continue
        key = os.path.normcase(real)
        if key not in seen:
            seen.add(key)
            roots.append(real)
    return roots


def _build_seatbelt_profile(
    *,
    python_exe: str,
    lane_dir: Path,
    exports_dir: Path,
    tmp_dir: Path,
    read_roots: list[str],
    deny_reads: list[str],
) -> str:
    py_real = os.path.realpath(python_exe)
    py_prefix = os.path.realpath(sys.prefix)
    py_base = os.path.realpath(sys.base_prefix)
    lane_real = os.path.realpath(str(lane_dir))
    lane_parent = os.path.realpath(str(lane_dir.parent))
    exp_real = os.path.realpath(str(exports_dir))
    tmp_real = os.path.realpath(str(tmp_dir))

    allow_read_clauses = [f"  (subpath {_seatbelt_quote(r)})" for r in read_roots]
    allow_read_clauses.extend(
        [
            '  (literal "/")',
            '  (literal "/dev/null")',
            '  (literal "/dev/urandom")',
            '  (literal "/dev/random")',
            '  (literal "/dev/zero")',
            '  (literal "/private/etc/localtime")',
        ]
    )

    lines: list[str] = [
        "(version 1)",
        "(deny default)",
        "(allow process-fork)",
        f"(allow process-exec (literal {_seatbelt_quote(py_real)}))",
        f"(allow process-exec (subpath {_seatbelt_quote(py_prefix)}))",
        f"(allow process-exec (subpath {_seatbelt_quote(py_base)}))",
        "(allow process-info*)",
        "(allow signal (target self))",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow file-read-metadata)",
        "(allow file-map-executable)",
        "(allow file-read*",
        *allow_read_clauses,
        ")",
    ]
    if lane_parent and lane_parent != "/" and lane_parent != lane_real:
        lines.append(f"(deny file-read* (subpath {_seatbelt_quote(lane_parent)}))")
    # Re-allow current lane and Python installation after denying sibling lane parent.
    lines.append(f"(allow file-read* (subpath {_seatbelt_quote(lane_real)}))")
    lines.append(f"(allow file-read* (subpath {_seatbelt_quote(py_prefix)}))")
    lines.append(f"(allow file-read* (subpath {_seatbelt_quote(py_base)}))")
    for dr in deny_reads:
        if os.path.normcase(dr) != os.path.normcase(lane_real):
            lines.append(f"(deny file-read* (subpath {_seatbelt_quote(dr)}))")
    lines.extend(
        [
            "(deny file-write*)",
            "(allow file-write*",
            f"  (subpath {_seatbelt_quote(exp_real)})",
            f"  (subpath {_seatbelt_quote(tmp_real)})",
            '  (literal "/dev/null")',
            ")",
            "(deny network*)",
        ]
    )
    return "\n".join(lines)


def _sandbox_exec_usable() -> str | None:
    if sys.platform != "darwin":
        return None
    bin_path = "/usr/bin/sandbox-exec"
    if os.path.isfile(bin_path) and os.access(bin_path, os.X_OK):
        return bin_path
    return shutil.which("sandbox-exec")


def _bwrap_usable() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    bin_path = shutil.which("bwrap")
    if not bin_path:
        return None
    try:
        probe = subprocess.run(
            [
                bin_path,
                "--unshare-net",
                "--unshare-pid",
                "--unshare-ipc",
                "--unshare-uts",
                "--new-session",
                "--ro-bind-try",
                "/usr",
                "/usr",
                "--ro-bind-try",
                "/lib",
                "/lib",
                "--ro-bind-try",
                "/lib64",
                "/lib64",
                "--ro-bind-try",
                "/bin",
                "/bin",
                "/bin/true",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return bin_path if probe.returncode == 0 else None


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


def _create_win32_kill_on_close_job() -> int | None:
    """Create a Win32 JobObject configured with KILL_ON_JOB_CLOSE (Windows only)."""
    if os.name != "nt":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JobBasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.wintypes.DWORD),
                ("SchedulingClass", ctypes.wintypes.DWORD),
            ]

        class _JobExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JobBasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = _JobExtendedLimit()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        info.BasicLimitInformation.LimitFlags = 0x00002000
        # JobObjectExtendedLimitInformation = 9
        ok = kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except (AttributeError, OSError, ValueError):
        return None


def _assign_pid_to_win32_job(job_handle: int | None, proc: subprocess.Popen[bytes]) -> bool:
    if os.name != "nt" or job_handle is None:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        proc_handle = int(getattr(proc, "_handle", 0) or 0)
        if not proc_handle:
            return False
        return bool(kernel32.AssignProcessToJobObject(ctypes.wintypes.HANDLE(job_handle), ctypes.wintypes.HANDLE(proc_handle)))
    except (AttributeError, OSError, ValueError):
        return False


def _close_win32_job(job_handle: int | None) -> None:
    if os.name != "nt" or job_handle is None:
        return
    with contextlib.suppress(AttributeError, OSError, ValueError):
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(ctypes.wintypes.HANDLE(job_handle))


def _read_pipe_bounded(pipe: Any, max_bytes: int) -> tuple[bytes, bool]:
    """Read *pipe* up to *max_bytes* while draining any remainder to prevent child deadlock."""
    chunks: list[bytes] = []
    kept = 0
    truncated = False
    try:
        while True:
            chunk = pipe.read(8192)
            if not chunk:
                break
            if kept < max_bytes:
                take = max_bytes - kept
                chunks.append(chunk[:take])
                kept += min(len(chunk), take)
                if len(chunk) > take:
                    truncated = True
            else:
                truncated = True
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(OSError):
            pipe.close()
    return b"".join(chunks), truncated


def _communicate_bounded(
    proc: subprocess.Popen[bytes],
    *,
    timeout_sec: int,
    max_bytes: int = MAX_OUTPUT_BYTES,
    on_timeout: Any = None,
) -> tuple[bytes, bool, bytes, bool, bool]:
    """Wait for *proc* with bounded pipe reads and process-tree kill on timeout."""
    out_box: list[tuple[bytes, bool]] = [(b"", False)]
    err_box: list[tuple[bytes, bool]] = [(b"", False)]

    def _drain(pipe: Any, box: list[tuple[bytes, bool]]) -> None:
        box[0] = _read_pipe_bounded(pipe, max_bytes)

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_box), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_box), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        if callable(on_timeout):
            on_timeout()
        _kill_process_tree(proc.pid)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _logger.warning("lane_python child pid=%s did not exit within 5s after kill", proc.pid)
            with contextlib.suppress(OSError):
                proc.kill()

    t_out.join(timeout=2)
    t_err.join(timeout=2)
    return out_box[0][0], out_box[0][1], err_box[0][0], err_box[0][1], timed_out


def _allow_unisolated_non_owner() -> bool:
    return os.environ.get(_ALLOW_UNISOLATED_ENV, "").strip() == "1"


def _build_bwrap_command(
    *,
    bw_bin: str,
    lane_dir: Path,
    exports_dir: Path,
    tmp_dir: Path,
    base_cmd: list[str],
) -> list[str]:
    cmd: list[str] = [
        bw_bin,
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--new-session",
        "--die-with-parent",
    ]
    ro_roots: list[str] = [
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        "/sbin",
        "/etc/alternatives",
        "/etc/ld.so.cache",
        "/etc/ld.so.conf",
        "/etc/ld.so.conf.d",
        "/etc/fonts",
        "/etc/localtime",
        *_python_runtime_read_roots(),
    ]
    seen: set[str] = set()
    for root in ro_roots:
        if not root or root == "/" or root in seen:
            continue
        seen.add(root)
        cmd.extend(["--ro-bind-try", root, root])
    cmd.extend(
        [
            "--ro-bind",
            str(lane_dir),
            str(lane_dir),
            "--bind",
            str(exports_dir),
            str(exports_dir),
            "--bind",
            str(tmp_dir),
            str(tmp_dir),
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--chdir",
            str(lane_dir),
            "--",
            *base_cmd,
        ]
    )
    return cmd


def _resolve_command(
    *,
    python_exe: str,
    bootstrap_path: Path,
    cfg_path: Path,
    lane_dir: Path,
    exports_dir: Path,
    tmp_dir: Path,
    read_roots: list[str],
    deny_reads: list[str],
) -> tuple[list[str], str]:
    base_cmd = [python_exe, "-I", "-B", "-s", str(bootstrap_path), str(cfg_path)]
    # Prefer OS sandbox when available; audit hook always stays active inside bootstrap.
    if sys.platform == "darwin":
        sb_bin = _sandbox_exec_usable()
        if sb_bin:
            profile = _build_seatbelt_profile(
                python_exe=python_exe,
                lane_dir=lane_dir,
                exports_dir=exports_dir,
                tmp_dir=tmp_dir,
                read_roots=read_roots,
                deny_reads=deny_reads,
            )
            return [sb_bin, "-p", profile, *base_cmd], "sandbox_exec"
        return base_cmd, "audit_hook"
    if sys.platform.startswith("linux"):
        bw_bin = _bwrap_usable()
        if bw_bin:
            cmd = _build_bwrap_command(
                bw_bin=bw_bin,
                lane_dir=lane_dir,
                exports_dir=exports_dir,
                tmp_dir=tmp_dir,
                base_cmd=base_cmd,
            )
            return cmd, "bwrap"
        return base_cmd, "audit_hook"
    return base_cmd, "win32_job_audit_hook" if os.name == "nt" else "audit_hook"


def describe_tools() -> dict[str, Any]:
    """Return tool schema for `lane_python`."""
    return {
        "tools": [
            {
                "name": "lane_python",
                "lock": LOCK_NAME,
                "description": (
                    "在当前会话隔离目录（lane_dir）的沙箱 Python 中执行一段脚本（无网络、最小环境变量、"
                    "仅允许写入 <lane_dir>/exports 与 <lane_dir>/tmp）。"
                    "适合用 openpyxl/python-docx/python-pptx/PIL/pymupdf 处理附件并把成品输出到 $LANE_EXPORTS，"
                    "随后配合 html_to_pdf / doc_render_preview 与 read 做视觉验收，再用 deliver_file 交付。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["code"],
                    "properties": {
                        "code": {
                            "type": "string",
                            "description": "要执行的 Python 3 脚本源码（可使用环境变量 LANE_DIR / LANE_INBOX / LANE_EXPORTS / LANE_TMP）。",
                        },
                        "timeout_sec": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_TIMEOUT_SEC,
                            "default": DEFAULT_TIMEOUT_SEC,
                            "description": f"执行超时秒数（默认 {DEFAULT_TIMEOUT_SEC}，最大 {MAX_TIMEOUT_SEC}）。",
                        },
                    },
                },
            }
        ]
    }


def _parse_timeout(raw: Any) -> int:
    if raw is None:
        return DEFAULT_TIMEOUT_SEC
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise AdapterError("INVALID_ARGUMENT", "timeout_sec 必须是整数。")
    if raw < 1 or raw > MAX_TIMEOUT_SEC:
        raise AdapterError("INVALID_ARGUMENT", f"timeout_sec 必须在 1..{MAX_TIMEOUT_SEC} 之间。")
    return raw


def _run_in_lane(
    *,
    code: str,
    lane_dir: Path,
    timeout_sec: int,
    is_owner: bool = False,
) -> dict[str, Any]:
    inbox_dir, exports_dir, tmp_dir = _ensure_lane_subdirs(lane_dir)
    before_snap = _snapshot_exports(exports_dir)
    run_id = secrets.token_hex(8)
    bootstrap_path = tmp_dir / f"_lane_boot_{run_id}.py"
    code_path = tmp_dir / f"_lane_code_{run_id}.py"
    cfg_path = tmp_dir / f"_lane_cfg_{run_id}.json"

    read_roots = _sys_read_roots()
    deny_reads = _deny_read_roots(lane_dir)
    # Add current lane to read roots for Seatbelt readability checks.
    lane_real_str = os.path.realpath(str(lane_dir))
    env = _build_minimal_env(lane_dir, tmp_dir, exports_dir, inbox_dir)

    cmd, backend = _resolve_command(
        python_exe=sys.executable,
        bootstrap_path=bootstrap_path,
        cfg_path=cfg_path,
        lane_dir=lane_dir,
        exports_dir=exports_dir,
        tmp_dir=tmp_dir,
        read_roots=read_roots,
        deny_reads=deny_reads,
    )

    if not is_owner and backend in _AUDIT_ONLY_BACKENDS and not _allow_unisolated_non_owner():
        raise AdapterError(
            "OS_SANDBOX_UNAVAILABLE",
            f"非 owner 执行 lane_python 需要强 OS 沙箱（sandbox_exec/bwrap）；"
            f"当前后端 {backend!r} 仅依赖 sys.addaudithook，默认拒绝执行。"
            f"如确需放行请由运维显式设置 {_ALLOW_UNISOLATED_ENV}=1。",
        )

    cfg_payload = {
        "code_path": str(code_path),
        "lane_dir": lane_real_str,
        "write_roots": [str(exports_dir), str(tmp_dir)],
        "deny_read_roots": deny_reads,
        "sys_read_roots": read_roots,
        "enforce_read": backend in _AUDIT_ONLY_BACKENDS,
        "allow_fork": False,
    }

    job_handle: int | None = None
    job_attached: bool | None = None
    try:
        bootstrap_path.write_text(_RUNNER_BOOTSTRAP, encoding="utf-8")
        code_path.write_text(code, encoding="utf-8")
        cfg_path.write_text(json.dumps(cfg_payload, ensure_ascii=False), encoding="utf-8")

        popen_kwargs: dict[str, Any] = {
            "cwd": lane_real_str,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "shell": False,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        else:
            job_handle = _create_win32_kill_on_close_job()
            if job_handle is None and backend == "win32_job_audit_hook":
                _logger.warning("Failed to create Win32 JobObject; downgrading backend to audit_hook")
                backend = "audit_hook"
                job_attached = False

        proc = subprocess.Popen(cmd, **popen_kwargs)
        if os.name == "nt" and job_handle is not None:
            attached = _assign_pid_to_win32_job(job_handle, proc)
            job_attached = attached
            if not attached:
                _logger.warning("Failed to assign pid=%s to Win32 JobObject; killing child", proc.pid)
                _close_win32_job(job_handle)
                job_handle = None
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=5)
                backend = "audit_hook"
                return {
                    "ok": False,
                    "error": "win32_job_attach_failed",
                    "stdout": "",
                    "stderr": "Failed to attach child process to Win32 JobObject",
                    "returncode": -1,
                    "backend": backend,
                    "job_attached": False,
                    "created_files": [],
                }

        def _on_timeout() -> None:
            nonlocal job_handle
            if os.name == "nt" and job_handle is not None:
                _close_win32_job(job_handle)
                job_handle = None

        stdout_b, out_trunc, stderr_b, err_trunc, timed_out = _communicate_bounded(
            proc,
            timeout_sec=timeout_sec,
            on_timeout=_on_timeout,
        )

        created_files = _diff_exports(exports_dir, before_snap)
        stdout_txt = _truncate_bytes(stdout_b or b"")
        stderr_txt = _truncate_bytes(stderr_b or b"")
        if out_trunc and "truncated" not in stdout_txt:
            stdout_txt = f"{stdout_txt}\n...[truncated beyond {MAX_OUTPUT_BYTES} bytes]"
        if err_trunc and "truncated" not in stderr_txt:
            stderr_txt = f"{stderr_txt}\n...[truncated beyond {MAX_OUTPUT_BYTES} bytes]"
        rc = proc.returncode if proc.returncode is not None else -1

        result: dict[str, Any] = {
            "ok": (rc == 0) and not timed_out,
            "stdout": stdout_txt,
            "stderr": stderr_txt,
            "returncode": rc,
            "backend": backend,
            "created_files": created_files,
        }
        if job_attached is not None:
            result["job_attached"] = job_attached
        if timed_out:
            result["error"] = "timeout"
        return result
    finally:
        _close_win32_job(job_handle)
        for p in (bootstrap_path, code_path, cfg_path):
            with contextlib.suppress(OSError):
                p.unlink(missing_ok=True)


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Execute ``lane_python`` inside the caller's isolated ``lane_dir``."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    tool_name = _strip_service_prefix(req.get("action") or req.get("tool"))
    if tool_name and tool_name != "lane_python":
        raise AdapterError("UNKNOWN_ACTION", f"Unsupported sandbox tool {tool_name!r}")

    raw_caller = req.get("caller")
    caller: Mapping[str, Any] = raw_caller if isinstance(raw_caller, Mapping) else {}
    raw_args = req.get("arguments")
    args = dict(raw_args) if isinstance(raw_args, dict) else {}

    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        raise AdapterError("INVALID_ARGUMENT", "code 必须是非空字符串。")
    if len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise AdapterError("INVALID_ARGUMENT", f"code 超过最大长度限制（{MAX_CODE_BYTES} 字节）。")
    timeout_sec = _parse_timeout(args.get("timeout_sec"))

    owner = is_owner_caller(caller)
    lane_dir, lane_err = validate_lane_dir(caller.get("lane_dir"))
    if lane_err:
        raise AdapterError("FORBIDDEN_PATH", f"非法的 lane_dir：{lane_err}")
    if lane_dir is None:
        if not owner:
            raise AdapterError("MISSING_LANE_DIR", "非 owner 调用缺少合法 lane_dir，拒绝执行 lane_python。")
        owner_tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="nuvo_lane_owner_")))
        res = _run_in_lane(code=code, lane_dir=owner_tmp, timeout_sec=timeout_sec, is_owner=True)
        if res.get("created_files"):
            res["temp_dir"] = str(owner_tmp)
        else:
            shutil.rmtree(owner_tmp, ignore_errors=True)
        return res
    return _run_in_lane(code=code, lane_dir=lane_dir, timeout_sec=timeout_sec, is_owner=owner)


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=(AdapterError,))


if __name__ == "__main__":
    raise SystemExit(main())
