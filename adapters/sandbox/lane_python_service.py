#!/usr/bin/env python3
"""Thin MCP adapter for per-lane sandboxed Python execution & read-only file listing.

Exposes two `kind: exec` tools under service ``sandbox`` (lock ``lane_python``):
  - ``lane_python``: delegates OS-level isolation to ``packages.common.os_sandbox.run_sandboxed_python``.
  - ``lane_list_files``: pure read-only, symlink-safe listing of ``<lane_dir>/{inbox,exports,artifacts,tmp}``.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._pilot_env import DEFAULT_PILOT_ENV_PATH  # noqa: E402
from adapters._tool_compat import (  # noqa: E402
    is_owner_caller,
    is_reparse_or_symlink,
    validate_lane_dir,
)
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

SERVICE_NAME = "sandbox"
LOCK_NAME = "lane_python"
TOOLS: tuple[str, ...] = ("lane_python", "lane_list_files")
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__sandbox__", "mcp__lane_python__")
_ALLOW_UNISOLATED_ENV = "NUVO_LANE_PYTHON_ALLOW_UNISOLATED_NON_OWNER"

_DEFAULT_TIMEOUT_SEC = 30
_MIN_TIMEOUT_SEC = 1
_MAX_TIMEOUT_SEC = 120
_DEFAULT_MAX_OUTPUT_BYTES = 16_384
_MIN_MAX_OUTPUT_BYTES = 1024
_MAX_MAX_OUTPUT_BYTES = 65_536
_MAX_CODE_BYTES = 256 * 1024

_LIST_AREAS: tuple[str, ...] = ("inbox", "exports", "artifacts", "tmp")
_VALID_SUBDIRS: frozenset[str] = frozenset(("all", *_LIST_AREAS))
_DEFAULT_MAX_ENTRIES = 100
_MAX_ENTRIES_CAP = 300
_DEFAULT_MAX_DEPTH = 3
_MAX_DEPTH_CAP = 5
_MAX_SIBLING_DENY_ENTRIES = 64

_PILOT_ENV_BASENAME = str(DEFAULT_PILOT_ENV_PATH).replace("\\", "/").rsplit("/", 1)[-1]
_SENSITIVE_PILOT_FILES: tuple[str, ...] = (
    "permissions.json",
    _PILOT_ENV_BASENAME,
    "tool-gateway.json",
    "aide-board.db",
    "ledger.sqlite3",
    "aide-settings.json",
)


def _strip_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _load_os_sandbox() -> Any:
    try:
        from packages.common import os_sandbox

        return os_sandbox
    except ImportError:
        candidates: list[Path] = []
        for env_key in ("PULSAR_REPO_DIR", "PULSAR_REPO"):
            env_dir = os.environ.get(env_key, "").strip()
            if env_dir:
                candidates.append(Path(env_dir).expanduser())
        candidates.append(Path(__file__).resolve().parents[3] / "pulsar")
        for cand in candidates:
            if (cand / "packages" / "common" / "os_sandbox.py").is_file():
                cand_str = str(cand)
                if cand_str not in sys.path:
                    sys.path.insert(0, cand_str)
                try:
                    from packages.common import os_sandbox

                    return os_sandbox
                except ImportError:
                    continue
        raise AdapterError(
            "OS_SANDBOX_UNAVAILABLE",
            "无法导入 packages.common.os_sandbox（请确认 PULSAR_REPO_DIR 或同级 ../pulsar 存在），已按 fail-closed 拒绝执行。",
        ) from None


def _clamp_int(raw: Any, *, default: int, minimum: int, maximum: int, name: str) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise AdapterError("INVALID_ARGUMENT", f"{name} 必须是整数。")
    return max(minimum, min(maximum, raw))


def _is_overlapping(candidate: Path, protected: Path) -> bool:
    return (
        candidate == protected
        or candidate.is_relative_to(protected)
        or protected.is_relative_to(candidate)
    )


def _is_broad_temp_or_home(path: Path) -> bool:
    if path == path.parent:
        return True
    for special in (Path(tempfile.gettempdir()), Path.home()):
        try:
            sp = special.resolve()
        except OSError:
            continue
        if path == sp or sp.is_relative_to(path):
            return True
    return False


def _collect_runtime_protected_roots(os_sandbox_mod: Any | None = None) -> tuple[Path, ...]:
    """Collect active Python runtime paths that must never appear in ``deny_read_paths``."""
    roots: list[Path] = []
    seen: set[Path] = set()

    def _push(raw: str | Path | None) -> None:
        if not raw:
            return
        try:
            p = Path(raw)
        except TypeError:
            return
        for cand in (p,):
            if cand not in seen:
                seen.add(cand)
                roots.append(cand)
            try:
                rp = cand.resolve()
            except OSError:
                continue
            if rp not in seen:
                seen.add(rp)
                roots.append(rp)

    for raw in (sys.executable, sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix):
        _push(raw)

    mod = os_sandbox_mod
    if mod is None:
        with contextlib.suppress(AdapterError):
            mod = _load_os_sandbox()
    runtime_fn = getattr(mod, "_runtime_read_roots", None) if mod is not None else None
    if callable(runtime_fn):
        with contextlib.suppress(OSError, TypeError, ValueError):
            for rt in runtime_fn([sys.executable]):
                _push(rt)
    return tuple(roots)


def _collect_deny_read_paths(
    lane_dir: Path,
    *,
    runtime_roots: Sequence[Path] = (),
    os_sandbox_mod: Any | None = None,
) -> tuple[Path, ...]:
    """Collect sibling lanes and concrete pilot sensitive files without overlapping ``lane_dir`` or Python runtime."""
    resolved_lane = lane_dir.resolve()
    protected_roots: list[Path] = [resolved_lane, *_collect_runtime_protected_roots(os_sandbox_mod)]
    for rt in runtime_roots:
        protected_roots.append(rt)
        with contextlib.suppress(OSError):
            protected_roots.append(rt.resolve())
    deny: list[Path] = []
    seen: set[Path] = set()

    def _overlaps_protected(path: Path) -> bool:
        return any(_is_overlapping(path, pr) for pr in protected_roots)

    def _add(path: Path) -> None:
        try:
            rp = path.resolve()
        except OSError:
            return
        if rp in seen or _overlaps_protected(path) or _overlaps_protected(rp):
            return
        seen.add(rp)
        deny.append(rp)

    parent = resolved_lane.parent
    grandparent = parent.parent
    scan_roots: list[tuple[Path, bool]] = []
    if not _is_broad_temp_or_home(parent) and parent.is_dir():
        scan_roots.append((parent, True))
    if (
        not _is_broad_temp_or_home(grandparent)
        and grandparent.is_dir()
        and (
            grandparent.name.lower() == "lanes"
            or any((grandparent / fn).exists() or (grandparent.parent / fn).exists() for fn in _SENSITIVE_PILOT_FILES)
        )
    ):
        scan_roots.append((grandparent, False))

    for root, include_all_children in scan_roots:
        count = 0
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in entries:
            if count >= _MAX_SIBLING_DENY_ENTRIES:
                break
            try:
                rc = child.resolve()
            except OSError:
                continue
            if _overlaps_protected(child) or _overlaps_protected(rc):
                continue
            if include_all_children or child.is_dir() or child.name in _SENSITIVE_PILOT_FILES:
                _add(rc)
                count += 1

    cur = parent
    for _ in range(4):
        if cur == cur.parent:
            break
        for fname in _SENSITIVE_PILOT_FILES:
            cand = cur / fname
            if cand.exists():
                _add(cand)
        cur = cur.parent

    return tuple(deny)


def _snapshot_files(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if not root.is_dir():
        return snap
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d for d in dirnames if d != ".sandbox_tmp" and not is_reparse_or_symlink(Path(dirpath) / d)
        ]
        for fname in filenames:
            fp = Path(dirpath) / fname
            if is_reparse_or_symlink(fp):
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            snap[str(fp.resolve())] = (st.st_mtime_ns, st.st_size)
    return snap


def _resolve_lane_dir(caller: dict[str, Any], *, allow_owner_temp: bool) -> tuple[Path, bool]:
    is_owner = is_owner_caller(caller)
    lane_dir, lane_err = validate_lane_dir(caller.get("lane_dir"))
    if lane_err:
        raise AdapterError("FORBIDDEN_PATH", f"非法的 lane_dir：{lane_err}")
    if lane_dir is None:
        if allow_owner_temp and is_owner:
            owner_dir = Path(tempfile.gettempdir()) / "nuvo_lane_owner" / uuid.uuid4().hex[:12]
            owner_dir.mkdir(parents=True, exist_ok=True)
            return owner_dir.resolve(), True
        raise AdapterError("LANE_REQUIRED", "调用缺少合法 lane_dir，拒绝执行沙箱操作。")
    return lane_dir.resolve(), is_owner


def _handle_lane_python(params: dict[str, Any], caller: dict[str, Any]) -> dict[str, Any]:
    code = params.get("code")
    if not isinstance(code, str) or not code.strip():
        raise AdapterError("INVALID_ARGUMENT", "code 必须是非空 Python 源码字符串。")
    if len(code.encode("utf-8")) > _MAX_CODE_BYTES:
        raise AdapterError("INVALID_ARGUMENT", f"code 超过最大允许长度（{_MAX_CODE_BYTES} 字节）。")

    cwd_choice = str(params.get("cwd") or "exports").strip().lower()
    if cwd_choice not in ("exports", "tmp", "inbox"):
        raise AdapterError("INVALID_ARGUMENT", f"不支持的 cwd={cwd_choice!r}（仅支持 exports/tmp/inbox）。")

    timeout_sec = _clamp_int(
        params.get("timeout_sec"),
        default=_DEFAULT_TIMEOUT_SEC,
        minimum=_MIN_TIMEOUT_SEC,
        maximum=_MAX_TIMEOUT_SEC,
        name="timeout_sec",
    )
    max_output_bytes = _clamp_int(
        params.get("max_output_bytes"),
        default=_DEFAULT_MAX_OUTPUT_BYTES,
        minimum=_MIN_MAX_OUTPUT_BYTES,
        maximum=_MAX_MAX_OUTPUT_BYTES,
        name="max_output_bytes",
    )

    lane_dir, is_owner = _resolve_lane_dir(caller, allow_owner_temp=True)
    exports_dir = lane_dir / "exports"
    tmp_dir = lane_dir / "tmp"
    inbox_dir = lane_dir / "inbox"
    artifacts_dir = lane_dir / "artifacts"
    for d in (exports_dir, tmp_dir):
        if is_reparse_or_symlink(d):
            raise AdapterError("FORBIDDEN_PATH", f"lane 子目录不能是符号链接或重解析点：{d.name}")
        d.mkdir(parents=True, exist_ok=True)
    for d in (inbox_dir, artifacts_dir):
        if is_reparse_or_symlink(d):
            raise AdapterError("FORBIDDEN_PATH", f"lane 子目录不能是符号链接或重解析点：{d.name}")

    os_sandbox = _load_os_sandbox()
    cwd_dir = tmp_dir if cwd_choice == "tmp" else (inbox_dir if cwd_choice == "inbox" and inbox_dir.is_dir() else exports_dir)
    read_paths = tuple(p.resolve() for p in (inbox_dir, artifacts_dir) if p.is_dir())
    write_paths = (tmp_dir.resolve(), exports_dir.resolve())
    deny_read_paths = _collect_deny_read_paths(lane_dir, os_sandbox_mod=os_sandbox)
    allow_unisolated = os.environ.get(_ALLOW_UNISOLATED_ENV, "").strip().lower() in ("1", "true", "yes")
    allow_fallback = is_owner or allow_unisolated
    spec = os_sandbox.SandboxSpec(
        lane_id=str(caller.get("lane_id") or lane_dir),
        workspace_dir=cwd_dir.resolve(),
        read_paths=read_paths,
        write_paths=write_paths,
        deny_read_paths=deny_read_paths,
        allow_network=False,
        timeout_sec=float(timeout_sec),
        max_output_bytes=max_output_bytes,
        require_os_isolation=not is_owner,
    )
    extra_env = {
        "LANE_DIR": str(lane_dir),
        "LANE_EXPORTS": str(exports_dir.resolve()),
        "LANE_INBOX": str(inbox_dir.resolve()) if inbox_dir.exists() else str(inbox_dir),
        "LANE_TMP": str(tmp_dir.resolve()),
        "LANE_ARTIFACTS": str(artifacts_dir.resolve()) if artifacts_dir.exists() else str(artifacts_dir),
    }

    before = _snapshot_files(exports_dir)
    try:
        res = os_sandbox.run_sandboxed_python(
            code,
            python_exe=sys.executable,
            spec=spec,
            extra_env=extra_env,
            allow_fallback=allow_fallback,
        )
    except os_sandbox.SandboxUnavailableError as exc:
        raise AdapterError(exc.code, str(exc)) from None
    after = _snapshot_files(exports_dir)
    created_files = sorted(p for p, meta in after.items() if before.get(p) != meta)

    return {
        "ok": (res.returncode == 0) and (not res.timed_out),
        "returncode": res.returncode,
        "stdout": res.stdout,
        "stderr": res.stderr,
        "backend": res.backend,
        "os_isolated": res.os_isolated,
        "job_attached": res.job_attached,
        "timed_out": res.timed_out,
        "truncated": res.truncated,
        "created_files": created_files,
        "lane_dir": str(lane_dir),
    }


def _handle_lane_list_files(params: dict[str, Any], caller: dict[str, Any]) -> dict[str, Any]:
    subdir = str(params.get("subdir") or "all").strip().lower()
    if subdir not in _VALID_SUBDIRS:
        raise AdapterError("INVALID_ARGUMENT", f"不支持的 subdir={subdir!r}（仅支持 all/inbox/exports/artifacts/tmp）。")
    max_entries = _clamp_int(
        params.get("max_entries"),
        default=_DEFAULT_MAX_ENTRIES,
        minimum=1,
        maximum=_MAX_ENTRIES_CAP,
        name="max_entries",
    )
    max_depth = _clamp_int(
        params.get("max_depth"),
        default=_DEFAULT_MAX_DEPTH,
        minimum=1,
        maximum=_MAX_DEPTH_CAP,
        name="max_depth",
    )

    lane_dir, _ = _resolve_lane_dir(caller, allow_owner_temp=False)
    areas = _LIST_AREAS if subdir == "all" else (subdir,)
    files: list[dict[str, Any]] = []
    truncated = False
    skipped_symlinks = 0

    for area in areas:
        area_root = lane_dir / area
        if is_reparse_or_symlink(area_root):
            raise AdapterError("FORBIDDEN_PATH", f"lane 子目录存在符号链接或越界逃逸：{area}")
        if not area_root.exists():
            continue
        if not area_root.resolve().is_relative_to(lane_dir):
            raise AdapterError("FORBIDDEN_PATH", f"lane 子目录存在符号链接或越界逃逸：{area}")
        if not area_root.is_dir():
            continue

        stack: list[tuple[Path, int]] = [(area_root.resolve(), 1)]
        while stack and not truncated:
            cur_dir, depth = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                continue
            subdirs_next: list[tuple[Path, int]] = []
            for entry in entries:
                if entry.name == ".sandbox_tmp":
                    continue
                ep = Path(entry.path)
                if is_reparse_or_symlink(ep):
                    skipped_symlinks += 1
                    continue
                try:
                    rp = ep.resolve()
                except OSError:
                    skipped_symlinks += 1
                    continue
                if not rp.is_relative_to(lane_dir):
                    skipped_symlinks += 1
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if depth < max_depth:
                        subdirs_next.append((rp, depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    if len(files) >= max_entries:
                        truncated = True
                        break
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    files.append(
                        {
                            "rel_path": rp.relative_to(lane_dir).as_posix(),
                            "area": area,
                            "size_bytes": int(st.st_size),
                            "mtime": int(st.st_mtime),
                        }
                    )
            for nxt in reversed(subdirs_next):
                stack.append(nxt)

    return {
        "ok": True,
        "lane_dir": str(lane_dir),
        "subdir": subdir,
        "count": len(files),
        "truncated": truncated,
        "skipped_symlinks": skipped_symlinks,
        "files": files,
    }


def describe_tools() -> dict[str, Any]:
    """Return tool schemas for ``lane_python`` and ``lane_list_files``."""
    return {
        "service": SERVICE_NAME,
        "tools": [
            {
                "name": "lane_python",
                "lock": LOCK_NAME,
                "description": (
                    "在当前会话隔离目录（lane_dir）内以受限 OS 沙箱执行 Python 脚本（无网络、最小环境变量、"
                    "仅允许写入 exports/tmp，可读 inbox/artifacts）；返回 stdout/stderr/returncode 与新生成导出文件。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["code"],
                    "properties": {
                        "code": {"type": "string", "description": "要执行的 Python 源码字符串。"},
                        "cwd": {
                            "type": "string",
                            "enum": ["exports", "tmp", "inbox"],
                            "default": "exports",
                            "description": "工作目录（默认 exports）。",
                        },
                        "timeout_sec": {
                            "type": "integer",
                            "minimum": _MIN_TIMEOUT_SEC,
                            "maximum": _MAX_TIMEOUT_SEC,
                            "default": _DEFAULT_TIMEOUT_SEC,
                        },
                        "max_output_bytes": {
                            "type": "integer",
                            "minimum": _MIN_MAX_OUTPUT_BYTES,
                            "maximum": _MAX_MAX_OUTPUT_BYTES,
                            "default": _DEFAULT_MAX_OUTPUT_BYTES,
                        },
                    },
                },
            },
            {
                "name": "lane_list_files",
                "lock": LOCK_NAME,
                "description": (
                    "纯只读列举当前会话隔离目录（lane_dir）内 inbox/exports/artifacts/tmp 下的文件清单"
                    "（零 shell、拒绝符号链接逃逸，返回 rel_path/area/size_bytes/mtime）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "subdir": {
                            "type": "string",
                            "enum": ["all", "inbox", "exports", "artifacts", "tmp"],
                            "default": "all",
                            "description": "要列举的子目录（默认 all）。",
                        },
                        "max_entries": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_ENTRIES_CAP,
                            "default": _DEFAULT_MAX_ENTRIES,
                        },
                        "max_depth": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_DEPTH_CAP,
                            "default": _DEFAULT_MAX_DEPTH,
                        },
                    },
                },
            },
        ],
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Dispatch ``lane_python`` / ``lane_list_files`` inside the caller's ``lane_dir``."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    action = _strip_prefix(req.get("tool")) or _strip_prefix(req.get("action")) or "lane_python"
    params = req.get("arguments")
    caller = req.get("caller")
    params_dict = params if isinstance(params, dict) else {}
    caller_dict = caller if isinstance(caller, dict) else {}
    if action == "lane_python":
        return _handle_lane_python(params_dict, caller_dict)
    if action == "lane_list_files":
        return _handle_lane_list_files(params_dict, caller_dict)
    raise AdapterError("UNKNOWN_ACTION", f"Unsupported sandbox action {action!r}")


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=(AdapterError,))


if __name__ == "__main__":
    raise SystemExit(main())
