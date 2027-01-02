"""Shared named-pipe SQL query client for SKSoft ERP exec adapters."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

DEFAULT_ERP_PIPE_PATH = r"\\.\pipe\erp-exec"


def pipe_exchange_loop(
    pipe_path: str,
    payload: bytes,
    box: dict[str, Any],
    *,
    sanitize_error: Callable[[str], str] | None = None,
) -> None:
    """Send one newline-delimited JSON request over a named pipe with bounded retries."""
    last_err: BaseException | None = None
    for _ in range(12):
        try:
            with open(pipe_path, "r+b", buffering=0) as fh:
                fh.write(payload)
                fh.flush()
                chunks: list[bytes] = []
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break
            raw = b"".join(chunks).decode("utf-8-sig", errors="replace")
            line = raw.split("\n", 1)[0].strip()
            if not line:
                raise RuntimeError("ERP 查询通道提前断开")
            resp = json.loads(line)
            results = resp.get("results") if isinstance(resp, dict) else None
            first = results[0] if isinstance(results, list) and results else None
            if not isinstance(first, dict):
                box["result"] = {
                    "ok": False,
                    "cols": [],
                    "rows": [],
                    "error": (resp.get("error") if isinstance(resp, dict) else None) or "空响应",
                }
                return
            box["result"] = {
                "ok": first.get("ok") is True,
                "cols": list(first.get("cols")) if isinstance(first.get("cols"), list) else [],
                "rows": list(first.get("rows")) if isinstance(first.get("rows"), list) else [],
                "truncated": bool(first.get("truncated")),
                "error": first.get("error"),
            }
            return
        except (OSError, ValueError, RuntimeError) as exc:
            last_err = exc
            time.sleep(0.08)
    err_msg = str(last_err or "ERP 查询通道暂不可用")
    box["result"] = {
        "ok": False,
        "cols": [],
        "rows": [],
        "error": sanitize_error(err_msg) if sanitize_error is not None else err_msg,
    }


def default_pipe_query(
    db: str,
    sql: str,
    max_rows: int,
    *,
    req_id_prefix: str = "pi",
    timeout_s: float = 12.0,
    sanitize_error: Callable[[str], str] | None = None,
    pipe_path: str | None = None,
) -> dict[str, Any]:
    """Execute one SQL query via the ERP named pipe inside a daemon thread with timeout."""
    resolved_path = (
        pipe_path
        if pipe_path is not None
        else (os.environ.get("DWS_ERP_PIPE_PATH") or DEFAULT_ERP_PIPE_PATH)
    ).strip()
    payload = (
        json.dumps(
            {
                "id": f"{req_id_prefix}-{int(time.time() * 1000)}-{secrets.token_hex(3)}",
                "jobs": [{"id": "j1", "db": db, "sql": sql, "max_rows": max_rows}],
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")
    box: dict[str, Any] = {}
    worker = threading.Thread(
        target=pipe_exchange_loop,
        args=(resolved_path, payload, box),
        kwargs={"sanitize_error": sanitize_error},
        daemon=True,
    )
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        return {"ok": False, "cols": [], "rows": [], "error": "ERP 查询通道超时"}
    return box.get("result") or {"ok": False, "cols": [], "rows": [], "error": "ERP 查询通道暂不可用"}
