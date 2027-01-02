"""Offline unit tests for shared ERP named-pipe query client (`adapters.erp._erp_pipe`)."""

from __future__ import annotations

import builtins
import json
import threading
from typing import Any

import pytest

from adapters.erp import _erp_pipe, erp_kit_check, erp_purchase_inbound, erp_stock_pick


class _FakePipeHandle:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        written: list[bytes] | None = None,
        block_event: threading.Event | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._written = written if written is not None else []
        self._block_event = block_event
        self.flushed = False
        self.closed = False

    def __enter__(self) -> _FakePipeHandle:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.closed = True

    def write(self, data: bytes) -> int:
        self._written.append(data)
        return len(data)

    def flush(self) -> None:
        self.flushed = True

    def read(self, _size: int = 65536) -> bytes:
        if self._block_event is not None:
            self._block_event.wait(timeout=2.0)
            return b""
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


def test_default_pipe_query_success_with_utf8_bom_and_chunked_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[bytes] = []
    opened: list[tuple[str, str, int]] = []
    resp_body = json.dumps(
        {
            "results": [
                {
                    "ok": True,
                    "cols": ["item_no", "name"],
                    "rows": [["01A", "垫片"]],
                    "error": None,
                }
            ]
        },
        ensure_ascii=False,
    ).encode("utf-8")
    framed = b"\xef\xbb\xbf" + resp_body + b"\ntrailing-ignored"
    chunks = [framed[:12], framed[12:40], framed[40:]]

    def fake_open(path: str, mode: str = "r", buffering: int = -1) -> _FakePipeHandle:
        opened.append((path, mode, buffering))
        return _FakePipeHandle(chunks, written=written)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setenv("DWS_ERP_PIPE_PATH", r"  \\.\pipe\custom-erp  ")

    res = _erp_pipe.default_pipe_query(
        "newnuvo",
        "SELECT item_no, name FROM jc_itemdata",
        50,
        req_id_prefix="kit",
        timeout_s=2.0,
    )

    assert res == {
        "ok": True,
        "cols": ["item_no", "name"],
        "rows": [["01A", "垫片"]],
        "truncated": False,
        "error": None,
    }
    assert opened == [(r"\\.\pipe\custom-erp", "r+b", 0)]
    assert len(written) == 1
    assert written[0].endswith(b"\n")
    req = json.loads(written[0].decode("utf-8"))
    assert req["id"].startswith("kit-")
    assert req["jobs"] == [
        {
            "id": "j1",
            "db": "newnuvo",
            "sql": "SELECT item_no, name FROM jc_itemdata",
            "max_rows": 50,
        }
    ]


def test_default_pipe_query_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0
    sleeps: list[float] = []
    ok_line = (
        json.dumps({"results": [{"ok": True, "cols": ["c1"], "rows": [[1]], "error": None}]}) + "\n"
    ).encode("utf-8")

    def fake_open(_path: str, _mode: str = "r", buffering: int = -1) -> _FakePipeHandle:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError("pipe busy")
        return _FakePipeHandle([ok_line])

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(_erp_pipe.time, "sleep", sleeps.append)

    res = _erp_pipe.default_pipe_query("nuvo", "SELECT 1", 10, pipe_path="fake-pipe")

    assert res == {"ok": True, "cols": ["c1"], "rows": [[1]], "truncated": False, "error": None}
    assert attempts == 3
    assert sleeps == [0.08, 0.08]


def test_default_pipe_query_open_failure_exhausts_retries_and_sanitizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleeps: list[float] = []
    seen_errors: list[str] = []

    def fake_open(_path: str, _mode: str = "r", buffering: int = -1) -> _FakePipeHandle:
        nonlocal attempts
        attempts += 1
        raise OSError(r"cannot open D:\secret\erp-bridge.ps1 for jc_itemdata")

    def sanitizer(msg: str) -> str:
        seen_errors.append(msg)
        return "REDACTED:" + msg.replace(r"D:\secret\erp-bridge.ps1", "[path]")

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(_erp_pipe.time, "sleep", sleeps.append)

    res = _erp_pipe.default_pipe_query(
        "newnuvo",
        "SELECT 1",
        5,
        timeout_s=2.0,
        sanitize_error=sanitizer,
        pipe_path="fake-pipe",
    )

    assert attempts == 12
    assert sleeps == [0.08] * 12
    assert len(seen_errors) == 1
    assert res == {
        "ok": False,
        "cols": [],
        "rows": [],
        "error": "REDACTED:cannot open [path] for jc_itemdata",
    }


def test_default_pipe_query_read_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    unblock = threading.Event()

    def fake_open(_path: str, _mode: str = "r", buffering: int = -1) -> _FakePipeHandle:
        return _FakePipeHandle([], block_event=unblock)

    monkeypatch.setattr(builtins, "open", fake_open)

    try:
        res = _erp_pipe.default_pipe_query(
            "newnuvo",
            "WAITFOR DELAY '00:00:05'",
            1,
            timeout_s=0.05,
            pipe_path="fake-pipe",
        )
    finally:
        unblock.set()

    assert res == {"ok": False, "cols": [], "rows": [], "error": "ERP 查询通道超时"}


def test_pipe_exchange_invalid_json_and_empty_line_retry_then_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(_erp_pipe.time, "sleep", sleeps.append)

    monkeypatch.setattr(builtins, "open", lambda *_a, **_kw: _FakePipeHandle([b"not-json\n"]))
    box_json: dict[str, Any] = {}
    _erp_pipe.pipe_exchange_loop("fake-pipe", b"{}\n", box_json)
    assert box_json["result"]["ok"] is False
    assert box_json["result"]["cols"] == []
    assert box_json["result"]["rows"] == []
    assert "Expecting value" in str(box_json["result"]["error"])
    assert len(sleeps) == 12

    sleeps.clear()
    monkeypatch.setattr(builtins, "open", lambda *_a, **_kw: _FakePipeHandle([b"   \n"]))
    box_empty: dict[str, Any] = {}
    _erp_pipe.pipe_exchange_loop("fake-pipe", b"{}\n", box_empty)
    assert box_empty["result"] == {
        "ok": False,
        "cols": [],
        "rows": [],
        "error": "ERP 查询通道提前断开",
    }
    assert len(sleeps) == 12


@pytest.mark.parametrize(
    ("raw_resp", "expected"),
    [
        (
            {"results": [{"ok": False, "cols": "bad", "rows": None, "error": "SQL syntax error"}]},
            {"ok": False, "cols": [], "rows": [], "truncated": False, "error": "SQL syntax error"},
        ),
        (
            {"results": [{"ok": 1, "cols": ["a"], "rows": [[1]], "error": None}]},
            {"ok": False, "cols": ["a"], "rows": [[1]], "truncated": False, "error": None},
        ),
        (
            {"results": []},
            {"ok": False, "cols": [], "rows": [], "error": "空响应"},
        ),
        (
            {"error": "bridge rejected"},
            {"ok": False, "cols": [], "rows": [], "error": "bridge rejected"},
        ),
        (
            ["unexpected"],
            {"ok": False, "cols": [], "rows": [], "error": "空响应"},
        ),
    ],
)
def test_pipe_exchange_server_error_and_malformed_envelopes(
    monkeypatch: pytest.MonkeyPatch,
    raw_resp: Any,
    expected: dict[str, Any],
) -> None:
    payload = (json.dumps(raw_resp, ensure_ascii=False) + "\n").encode("utf-8")
    monkeypatch.setattr(builtins, "open", lambda *_a, **_kw: _FakePipeHandle([payload]))
    monkeypatch.setattr(_erp_pipe.time, "sleep", lambda _s: pytest.fail("should not retry"))

    box: dict[str, Any] = {}
    _erp_pipe.pipe_exchange_loop("fake-pipe", b"{}\n", box)
    assert box["result"] == expected


def test_adapters_delegate_with_expected_prefix_timeout_and_sanitizer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_default_pipe_query(
        db: str,
        sql: str,
        max_rows: int,
        *,
        req_id_prefix: str = "pi",
        timeout_s: float = 12.0,
        sanitize_error: Any = None,
        pipe_path: str | None = None,
    ) -> dict[str, Any]:
        calls.append(
            {
                "db": db,
                "sql": sql,
                "max_rows": max_rows,
                "req_id_prefix": req_id_prefix,
                "timeout_s": timeout_s,
                "sanitize_error": sanitize_error,
                "pipe_path": pipe_path,
            }
        )
        return {"ok": True, "cols": [], "rows": [], "error": None}

    monkeypatch.setattr(erp_stock_pick, "default_pipe_query", fake_default_pipe_query)
    monkeypatch.setattr(erp_purchase_inbound, "default_pipe_query", fake_default_pipe_query)
    monkeypatch.setattr(erp_kit_check, "default_pipe_query", fake_default_pipe_query)

    erp_stock_pick._default_pipe_query("newnuvo", "SELECT 1", 10)
    erp_purchase_inbound._default_pipe_query("nuvo", "SELECT 2", 20)
    erp_kit_check._default_pipe_query("maixu", "SELECT 3", 30)

    assert len(calls) == 3
    assert calls[0]["req_id_prefix"] == "pi"
    assert calls[0]["timeout_s"] == 12.0
    assert calls[0]["sanitize_error"] is erp_stock_pick._sanitize_output
    assert calls[1]["req_id_prefix"] == "pi"
    assert calls[1]["timeout_s"] == 12.0
    assert calls[1]["sanitize_error"] is erp_purchase_inbound._sanitize_output
    assert calls[2]["req_id_prefix"] == "kit"
    assert calls[2]["timeout_s"] == 20.0
    assert calls[2]["sanitize_error"] is erp_kit_check._sanitize
    assert erp_stock_pick.DEFAULT_PIPE_PATH == _erp_pipe.DEFAULT_ERP_PIPE_PATH
    assert erp_purchase_inbound.DEFAULT_PIPE_PATH == _erp_pipe.DEFAULT_ERP_PIPE_PATH
    assert erp_kit_check.DEFAULT_PIPE_PATH == _erp_pipe.DEFAULT_ERP_PIPE_PATH
