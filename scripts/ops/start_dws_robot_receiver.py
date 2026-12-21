"""Start the DingTalk robot Stream receiver with the pilot environment.

Loads pilot-env.json into os.environ (same ``${VAR}`` expansion as start-pilot.ps1) so the
receiver gets ``DWS_CLIENT_ID`` / ``DWS_CLIENT_SECRET``, acquires an OS-level singleton
lock across all Windows sessions (Session 0 / Session 1) so duplicate receivers cannot run
concurrently, then runs ``workflows.aide.channels.dws.robot_receiver``.
"""

from __future__ import annotations

import json
import msvcrt
import os
import re
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = Path(r"D:\work\pulsar")
LOCK_PATH = ROOT / "logs" / "dws-robot-receiver.lock"
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_LOCK_FH = None


def acquire_singleton_lock(path: Path) -> bool:
    global _LOCK_FH
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")  # noqa: SIM115  # held open for process-lifetime file lock
    try:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        return False
    fh.seek(0)
    fh.truncate(0)
    fh.write(f"{os.getpid()}\n".encode("ascii"))
    fh.flush()
    _LOCK_FH = fh
    return True


def load_env(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    for key, value in data.items():
        os.environ[str(key)] = _VAR.sub(lambda m: os.environ.get(m.group(1), ""), str(value))


def main() -> int:
    if not acquire_singleton_lock(LOCK_PATH):
        print(f"start_dws_robot_receiver: already running (lock held: {LOCK_PATH})", file=sys.stderr)
        return 0
    load_env(ROOT / "pilot-env.json")
    os.environ.setdefault("PYTHONUTF8", "1")
    sys.path.insert(0, str(REPO))
    os.chdir(REPO)
    sys.argv = [
        "robot_receiver",
        "--events-file",
        str(ROOT / "events.jsonl"),
        "--board-db",
        str(ROOT / "aide-board.db"),
        "--settings-file",
        str(ROOT / "aide-settings.json"),
        "--raw-log",
        str(ROOT / "logs" / "dws-robot-raw.jsonl"),
        *sys.argv[1:],
    ]
    runpy.run_module("workflows.aide.channels.dws.robot_receiver", run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
