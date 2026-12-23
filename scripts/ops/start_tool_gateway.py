"""Start Pulsar ToolGatewayServer in Interactive Session 1 with pilot-env.json loaded."""
from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import sys
import time
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

DEFAULT_STATE_DIR = Path(r"D:\work\erp-pilot")
DEFAULT_REPO_DIR = Path(r"D:\work\pulsar")
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_LOCK_FH = None


def _state_dir() -> Path:
    override = os.environ.get("NUVO_ERP_PILOT_ROOT", "").strip()
    if override:
        return Path(override)
    return DEFAULT_STATE_DIR


def _repo_dir() -> Path:
    override = os.environ.get("PULSAR_ROOT", "").strip()
    if override:
        return Path(override)
    return DEFAULT_REPO_DIR


STATE_DIR = _state_dir()
REPO_DIR = _repo_dir()
ENV_FILE = STATE_DIR / "pilot-env.json"
GW_CFG = STATE_DIR / "tool-gateway.json"
LOCK_PATH = STATE_DIR / "logs" / "tool-gateway.lock"


def acquire_singleton_lock(path: Path) -> bool:
    global _LOCK_FH
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")  # noqa: SIM115  # held open for process-lifetime file lock
    try:
        fh.seek(0)
        if os.name == "nt":
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False
    fh.seek(0)
    fh.truncate(0)
    fh.write(f"{os.getpid()}\n".encode("ascii"))
    fh.flush()
    _LOCK_FH = fh
    return True


def _get_session_id() -> int:
    if os.name != "nt":
        raise RuntimeError(f"cannot determine Windows session id on platform {os.name}")
    sid = ctypes.c_uint(0)
    pid = os.getpid()
    kernel32 = getattr(ctypes, "windll", None)
    if kernel32 is None or not kernel32.kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid)):
        raise RuntimeError(f"ProcessIdToSessionId failed for pid={pid}")
    return int(sid.value)


def expand_env_vars(data: dict[object, object], source: Path | str = "<env>") -> dict[str, str]:
    staged = dict(os.environ)
    resolved: dict[str, str] = {}
    missing: set[str] = set()
    for k, raw in data.items():
        v = str(raw)

        def _repl(match: re.Match[str]) -> str:
            var_name = match.group(1)
            if var_name not in staged:
                missing.add(var_name)
                return match.group(0)
            return staged[var_name]

        expanded = _VAR.sub(_repl, v)
        key_str = str(k)
        resolved[key_str] = expanded
        if "${" not in expanded:
            staged[key_str] = expanded
    if missing:
        names = ", ".join(sorted(missing))
        raise RuntimeError(f"missing required environment variable(s) in {source}: {names}")
    return resolved


def _load_pilot_env(path: Path | None = None) -> None:
    env_file = path if path is not None else (_state_dir() / "pilot-env.json")
    data = json.loads(env_file.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise RuntimeError(f"pilot env file must be a JSON object: {env_file}")
    resolved = expand_env_vars(data, source=env_file)
    for k, v in resolved.items():
        os.environ[k] = v


def main() -> int:
    allow_session0 = os.environ.get("ALLOW_SESSION0") == "1"
    try:
        sid = _get_session_id()
    except RuntimeError as exc:
        if not allow_session0:
            sys.stderr.write(
                f"[tool-gateway] REFUSED to start: unable to verify Windows session ({exc}).\n"
            )
            return 2
        sid = -1
    if sid == 0 and not allow_session0:
        sys.stderr.write(
            "[tool-gateway] REFUSED to start in Windows Session 0 (ERP pipes & SMB shares require Session 1).\n"
        )
        return 2

    state_dir = _state_dir()
    repo_dir = _repo_dir()
    lock_path = state_dir / "logs" / "tool-gateway.lock"
    if not acquire_singleton_lock(lock_path):
        sys.stderr.write(f"[tool-gateway] already running (lock held: {lock_path})\n")
        return 0

    try:
        _load_pilot_env(state_dir / "pilot-env.json")
    except Exception as exc:
        sys.stderr.write(f"[tool-gateway] failed to load pilot env: {exc}\n")
        return 1
    sys.path.insert(0, str(repo_dir))

    from workflows.aide.tool_gateway import ToolGatewayServer  # ty: ignore[import-not-found]

    srv = ToolGatewayServer.from_file(state_dir / "tool-gateway.json")
    srv.start()
    print(f"[tool-gateway] listening on {srv.url} (pid={os.getpid()} session={sid})", flush=True)

    stop = False
    def _on_sig(signum, frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)
    try:
        while not stop:
            time.sleep(1.0)
    finally:
        srv.stop()
        print("[tool-gateway] stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
