"""Tests for domain-aggregated NuVo services (`qms_service`, `hardware_service`, `office_service`, `browser_service`)."""

from __future__ import annotations

import base64
import http.server
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from adapters.browser import browser_service
from adapters.hardware import hardware_service
from adapters.office import office_service
from adapters.qms import qms_service


def test_qms_service_aggregates_all_six_adapters_preserving_locks() -> None:
    desc = qms_service.describe_tools()
    tools = desc["tools"]
    by_name = {t["name"]: t for t in tools}
    assert len(tools) == 16
    assert by_name["qms_query"]["lock"] == "qms"
    assert by_name["qms_iqc_create"]["lock"] == "qms_write"
    assert by_name["qms_process_repair"]["lock"] == "qms_process_write"
    assert by_name["qms_qa_draft"]["lock"] == "qms_qa_write"
    assert by_name["qms_patrol_update_models"]["lock"] == "qms_patrol_write"
    assert by_name["qms_tracking_write"]["lock"] == "qms_tracking_write"
    assert "qms_query" in qms_service.TOOL_ROUTER
    assert "qms_iqc_create" in qms_service.TOOL_ROUTER
    assert "lookup" not in qms_service.TOOL_ROUTER
    assert "create" not in qms_service.TOOL_ROUTER
    # Verify colliding action="lookup" routes to qms_qa_lookup when tool specifies qms_qa_lookup
    assert qms_service._strip_service_prefix("mcp__qms__qms_qa_lookup") == "qms_qa_lookup"
    assert qms_service.TOOL_ROUTER["qms_qa_lookup"][0] == "lookup"
    assert qms_service.TOOL_ROUTER["qms_patrol_create"][0] == "create"
    assert qms_service.TOOL_ROUTER["qms_process_create"][1] is not qms_service.TOOL_ROUTER["qms_patrol_create"][1]


def test_hardware_service_aggregates_part_search_and_ickey_preserving_locks() -> None:
    tools = hardware_service.describe_tools()["tools"]
    by_name = {t["name"]: t for t in tools}
    assert len(tools) == 4
    assert by_name["part_search"]["lock"] == "part_search"
    assert by_name["part_provider_status"]["lock"] == "part_search"
    assert by_name["part_compare_bom"]["lock"] == "part_search"
    assert by_name["ickey_query"]["lock"] == "ickey"
    res = hardware_service.handle_request({"action": "part_provider_status", "arguments": {}})
    assert isinstance(res, dict) and res.get("ok") is True


def test_office_service_aggregates_doc_translate_and_image_ops_preserving_locks() -> None:
    tools = office_service.describe_tools()["tools"]
    by_name = {t["name"]: t for t in tools}
    assert len(tools) == 9
    assert by_name["doc_normalize"]["lock"] == "doc_translate"
    assert by_name["doc_translate_ooxml"]["lock"] == "doc_translate"
    assert by_name["doc_translate_pdf"]["lock"] == "doc_translate"
    assert by_name["html_to_pdf"]["lock"] == "doc_translate"
    assert by_name["doc_render_preview"]["lock"] == "doc_translate"
    for name, spec in by_name.items():
        if name.startswith("image_"):
            assert spec["lock"] == "image_ops"


def test_browser_service_describe_and_mock_daemon_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = browser_service.describe_tools()["tools"]
    names = [t["name"] for t in tools]
    assert names == [
        "browser_open",
        "browser_snapshot",
        "browser_act",
        "browser_extract",
        "browser_network",
        "browser_captcha",
        "browser_ocr",
        "browser_script",
    ]
    assert all(t["lock"] == "browser" for t in tools)

    received: list[tuple[str, dict[str, Any]]] = []
    fake_jpg = base64.b64encode(b"\xff\xd8\xff\xe0fakejpeg").decode("ascii")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            ln = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(ln).decode("utf-8") or "{}")
            received.append((self.path, body))
            if self.path == "/snapshot":
                resp = {
                    "ok": True,
                    "url": "https://example.test",
                    "title": "Demo",
                    "elements": [{"ref": "@e1", "tag": "button", "text": "Go"}],
                    "screenshot_jpeg_b64": fake_jpg,
                }
            elif self.path == "/ocr":
                resp = {
                    "ok": True,
                    "char_count": 1,
                    "chars": [{"index": 0, "x0": 0, "x1": 10, "png_b64": fake_jpg}],
                }
            elif self.path == "/captcha":
                resp = {
                    "ok": True,
                    "action": "image",
                    "image_png_b64": fake_jpg,
                    "raw_png_b64": fake_jpg,
                }
            elif self.path == "/act" and body.get("action") == "list_secrets":
                resp = {"ok": True, "secrets": [{"name": "arena", "origin": "https://app.arenasolutions.com"}]}
            elif self.path == "/extract":
                resp = {"ok": True, "result": {"rows": [1, 2, 3]}}
            else:
                resp = {"ok": True}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            raw = json.dumps({"ok": True, "web_secrets_supported": 1, "eval_args": 2}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("NUVO_BROWSER_HOST", "127.0.0.1")
        monkeypatch.setenv("NUVO_BROWSER_PORT", str(srv.server_address[1]))
        monkeypatch.setenv("NUVO_BROWSER_DOWNLOADS_DIR", str(tmp_path / "dl"))

        snap = browser_service.handle_request({"action": "browser_snapshot", "arguments": {}})
        assert snap["ok"] is True
        assert "screenshot_jpeg_b64" not in snap
        assert Path(snap["screenshot_path"]).is_file()

        sec = browser_service.handle_request(
            {"action": "browser_act", "arguments": {"action": "list_secrets"}}
        )
        assert sec["count"] == 1 and sec["secrets"][0]["name"] == "arena"

        scr = browser_service.handle_request(
            {"action": "browser_script", "arguments": {"js": "async (args) => args", "args": {"k": 1}}}
        )
        assert scr["ok"] is True
        assert received[-1][0] == "/extract"
        assert received[-1][1]["args"] == {"k": 1}

        ocr = browser_service.handle_request({"action": "browser_ocr", "arguments": {}})
        assert "png_b64" not in ocr["chars"][0]
        assert Path(ocr["chars"][0]["saved_path"]).is_file()

        cap = browser_service.handle_request({"action": "browser_captcha", "arguments": {"action": "image"}})
        assert "raw_png_b64" not in cap and "image_png_b64" not in cap
        assert Path(cap["saved_path"]).is_file()
        assert Path(cap["raw_saved_path"]).is_file()

        # Non-loopback host rejected
        monkeypatch.setenv("NUVO_BROWSER_HOST", "evil.example")
        with pytest.raises(browser_service.AdapterError, match="loopback"):
            browser_service.handle_request({"action": "browser_snapshot", "arguments": {}})
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2.0)
