"""Start the DingTalk robot Stream receiver with the pilot environment.

Loads pilot-env.json into os.environ (same ``${VAR}`` expansion as start-pilot.ps1) so the
receiver gets ``DWS_CLIENT_ID`` / ``DWS_CLIENT_SECRET``, acquires an OS-level singleton
lock across all Windows sessions (Session 0 / Session 1) so duplicate receivers cannot run
concurrently, then runs ``workflows.aide.channels.dws.robot_receiver``.
"""

from __future__ import annotations

import json
import os
import re
import runpy
import sys
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

DEFAULT_REPO = Path(r"D:\work\pulsar")
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_LOCK_FH = None


def _pilot_root() -> Path:
    override = os.environ.get("NUVO_ERP_PILOT_ROOT", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[1]


def _repo_root() -> Path:
    override = os.environ.get("PULSAR_ROOT", "").strip()
    if override:
        return Path(override)
    return DEFAULT_REPO


ROOT = _pilot_root()
REPO = _repo_root()
LOCK_PATH = ROOT / "logs" / "dws-robot-receiver.lock"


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


def expand_env_vars(data: dict[object, object], source: Path | str = "<env>") -> dict[str, str]:
    staged = dict(os.environ)
    resolved: dict[str, str] = {}
    missing: set[str] = set()
    for key, value in data.items():
        raw = str(value)

        def _repl(match: re.Match[str]) -> str:
            var_name = match.group(1)
            if var_name not in staged:
                missing.add(var_name)
                return match.group(0)
            return staged[var_name]

        expanded = _VAR.sub(_repl, raw)
        key_str = str(key)
        resolved[key_str] = expanded
        if "${" not in expanded:
            staged[key_str] = expanded
    if missing:
        names = ", ".join(sorted(missing))
        raise RuntimeError(f"missing required environment variable(s) in {source}: {names}")
    return resolved


def load_env(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise RuntimeError(f"pilot env file must be a JSON object: {path}")
    resolved = expand_env_vars(data, source=path)
    for key, value in resolved.items():
        os.environ[key] = value


def main() -> int:
    root = _pilot_root()
    repo = _repo_root()
    lock_path = root / "logs" / "dws-robot-receiver.lock"
    if not acquire_singleton_lock(lock_path):
        print(f"start_dws_robot_receiver: already running (lock held: {lock_path})", file=sys.stderr)
        return 0
    try:
        load_env(root / "pilot-env.json")
    except Exception as exc:
        print(f"start_dws_robot_receiver: failed to load env: {exc}", file=sys.stderr)
        return 1
    os.environ.setdefault("PYTHONUTF8", "1")
    sys.path.insert(0, str(repo))
    os.chdir(repo)
    sys.argv = [
        "robot_receiver",
        "--events-file",
        str(root / "events.jsonl"),
        "--board-db",
        str(root / "aide-board.db"),
        "--settings-file",
        str(root / "aide-settings.json"),
        "--raw-log",
        str(root / "logs" / "dws-robot-raw.jsonl"),
        *sys.argv[1:],
    ]
    runpy.run_module("workflows.aide.channels.dws.robot_receiver", run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
