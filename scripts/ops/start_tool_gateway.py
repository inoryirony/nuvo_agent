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

STATE_DIR = Path(r"D:\work\erp-pilot")
REPO_DIR = Path(r"D:\work\pulsar")
ENV_FILE = STATE_DIR / "pilot-env.json"
GW_CFG = STATE_DIR / "tool-gateway.json"


def _get_session_id() -> int:
    try:
        sid = ctypes.c_uint(0)
        pid = os.getpid()
        if ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return -1


def _load_pilot_env() -> None:
    data = json.loads(ENV_FILE.read_text(encoding="utf-8-sig"))
    pat = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
    for k, raw in data.items():
        v = str(raw)
        if "${" in v:
            v = pat.sub(lambda m: os.environ.get(m.group(1), ""), v)
        os.environ[str(k)] = v


def main() -> int:
    sid = _get_session_id()
    if sid == 0 and os.environ.get("ALLOW_SESSION0") != "1":
        sys.stderr.write(
            "[tool-gateway] REFUSED to start in Windows Session 0 (ERP pipes & SMB shares require Session 1).\n"
        )
        return 2

    _load_pilot_env()
    sys.path.insert(0, str(REPO_DIR))

    from workflows.aide.tool_gateway import ToolGatewayServer

    srv = ToolGatewayServer.from_file(GW_CFG)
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
