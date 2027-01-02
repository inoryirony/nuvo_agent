"""Tests for Wave 2B-5 migrated gateway tools, browser `_mcp_content`, skills hook, and example config."""

from __future__ import annotations

import base64
import http.server
import json
import os
import tempfile
import threading
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from adapters._two_phase import AdapterError
from adapters.browser import browser_service
from adapters.files import deliver_file_service
from adapters.media import audio_transcribe_service
from adapters.memory import engram_memory_service
from adapters.web import web_search_service

REPO_ROOT = Path(__file__).resolve().parents[1]
_SAMPLE_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake"
_SAMPLE_JPEG = b"\xff\xd8\xff\xe0fakejpeg"
_SAMPLE_GIF = b"GIF89a\x01\x00\x01\x00"
_SAMPLE_WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 "


def _start_mock_server(handler_cls: type[http.server.BaseHTTPRequestHandler]):
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, thread, f"http://127.0.0.1:{srv.server_address[1]}"


def _stop_mock_server(srv: http.server.HTTPServer, thread: threading.Thread) -> None:
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 1. web_search_service
# ---------------------------------------------------------------------------


def test_web_search_describe_tools() -> None:
    tools = web_search_service.describe_tools()["tools"]
    assert [t["name"] for t in tools] == ["web_search", "web_fetch"]
    assert all(t["lock"] == "web_search" for t in tools)
    assert all(isinstance(t["inputSchema"], dict) for t in tools)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://localhost/admin",
        "http://sub.localhost/secret",
        "http://printer.local/status",
        "http://db.internal/metrics",
        "http://127.0.0.1/health",
        "http://127.9.8.7:8080/x",
        "http://10.0.0.5/",
        "http://172.16.0.1/",
        "http://172.31.255.254/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[fc00::1]/",
        "http://[fd12:3456::1]/",
        "http://[fe80::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[2002:7f00:0001::1]/",
        "http://[2001:0000:4136:e378:8000:63bf:f5ff:fffe]/",
        "http://2130706433/",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "javascript:alert(1)",
    ],
)
def test_web_fetch_ssrf_blocks_private_and_local_urls(
    monkeypatch: pytest.MonkeyPatch, bad_url: str
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(AdapterError) as exc_info:
        web_search_service.handle_request({"action": "web_fetch", "arguments": {"url": bad_url}})
    assert exc_info.value.code in ("SSRF_BLOCKED", "INVALID_SCHEME")


def test_web_fetch_dns_fail_closed_and_multihop_redirect_ssrf(monkeypatch: pytest.MonkeyPatch) -> None:
    import ipaddress
    import socket

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    # DNS failure (socket.gaierror) MUST fail closed instead of returning [] and allowing fetch
    def _dns_fail(*_args: Any, **_kw: Any) -> Any:
        raise socket.gaierror("NXDOMAIN")

    with monkeypatch.context() as mp:
        mp.setattr(web_search_service.socket, "getaddrinfo", _dns_fail)
        with pytest.raises(AdapterError) as exc_dns:
            web_search_service.validate_public_url("https://nonexistent.invalid/page", resolve_dns=True)
        assert exc_dns.value.code == "DNS_RESOLUTION_FAILED"

    # DNS resolves public-looking domain to loopback -> SSRF_BLOCKED
    monkeypatch.setattr(
        web_search_service,
        "_resolve_host_ips",
        lambda host, _port: [ipaddress.ip_address("127.0.0.1")]
        if host == "rebind.example.com"
        else [ipaddress.ip_address("93.184.216.34")],
    )
    with pytest.raises(AdapterError, match="SSRF_BLOCKED"):
        web_search_service.handle_request(
            {"action": "web_fetch", "arguments": {"url": "https://rebind.example.com/data"}}
        )

    # Multi-hop redirect: hop 1 (public) -> hop 2 (metadata IP) MUST be blocked on hop 2
    seen_headers: list[dict[str, str]] = []

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_headers.append(dict(self.headers.items()))
            if self.path == "/hop1":
                self.send_response(302)
                self.send_header("Location", "/hop2")
                self.end_headers()
            elif self.path == "/hop2":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
            elif self.path.startswith("/loop/"):
                n = int(self.path.rsplit("/", 1)[-1])
                self.send_response(302)
                self.send_header("Location", f"/loop/{n + 1}")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, thread, base_url = _start_mock_server(_RedirectHandler)
    try:
        # Allow local mock server origin on hop1/loop while still rejecting metadata IP 169.254.169.254
        orig_validate = web_search_service.validate_public_url

        def _allow_mock_only(raw_url: str, *, resolve_dns: bool = True) -> str:
            if raw_url.startswith(base_url):
                return raw_url
            return orig_validate(raw_url, resolve_dns=resolve_dns)

        monkeypatch.setattr(web_search_service, "validate_public_url", _allow_mock_only)
        with pytest.raises(AdapterError) as exc_hop:
            web_search_service.handle_request({"action": "web_fetch", "arguments": {"url": f"{base_url}/hop1"}})
        assert exc_hop.value.code == "SSRF_BLOCKED"
        assert all("Authorization" not in h and "Cookie" not in h for h in seen_headers)

        # >5 redirect hops MUST fail with TOO_MANY_REDIRECTS
        with pytest.raises(AdapterError) as exc_loop:
            web_search_service.handle_request({"action": "web_fetch", "arguments": {"url": f"{base_url}/loop/0"}})
        assert exc_loop.value.code == "TOO_MANY_REDIRECTS"
    finally:
        _stop_mock_server(srv, thread)


def test_web_fetch_keyless_direct_html_gzip_and_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    import gzip

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    # web_search MUST fail independently when DEEPSEEK_API_KEY is absent
    with pytest.raises(AdapterError) as exc_ws:
        web_search_service.handle_request({"action": "web_search", "arguments": {"query": "test"}})
    assert exc_ws.value.code == "CONFIG_ERROR"

    class _DirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/html":
                html = (
                    "<html><head><title>NuVo Docs</title><style>body{color:red}</style>"
                    "<script>alert('x')</script></head>"
                    "<body><h1>Hello</h1><noscript>nojs</noscript><p>World &amp; Friends</p></body></html>"
                )
                raw = gzip.compress(html.encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path == "/json":
                raw = json.dumps({"status": "ok", "items": [1, 2]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path == "/plain":
                raw = ("A" * 800).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path == "/bin":
                raw = b"\x89PNG\r\n\x1a\n"
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, thread, base_url = _start_mock_server(_DirectHandler)
    try:
        monkeypatch.setattr(web_search_service, "validate_public_url", lambda raw_url, **_kw: raw_url)

        res_html = web_search_service.handle_request({"action": "web_fetch", "arguments": {"url": f"{base_url}/html"}})
        assert res_html["ok"] is True
        assert res_html["title"] == "NuVo Docs"
        assert "Hello" in res_html["text"] and "World & Friends" in res_html["text"]
        assert "alert(" not in res_html["text"] and "color:red" not in res_html["text"] and "nojs" not in res_html["text"]

        res_json = web_search_service.handle_request({"action": "web_fetch", "arguments": {"url": f"{base_url}/json"}})
        assert res_json["ok"] is True and '"status": "ok"' in res_json["text"]

        res_plain = web_search_service.handle_request(
            {"action": "web_fetch", "arguments": {"url": f"{base_url}/plain", "max_chars": 500}}
        )
        assert res_plain["ok"] is True and res_plain["truncated"] is True and "正文已截断" in res_plain["text"]

        with pytest.raises(AdapterError) as exc_bin:
            web_search_service.handle_request({"action": "web_fetch", "arguments": {"url": f"{base_url}/bin"}})
        assert exc_bin.value.code == "UNSUPPORTED_CONTENT_TYPE"
    finally:
        _stop_mock_server(srv, thread)


def test_web_search_redacts_api_key_and_formats_results(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "sk-ultra-secret-key-999"
    monkeypatch.setenv("DEEPSEEK_API_KEY", secret)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if self.path == "/search-ok":
                resp = {
                    "results": [
                        {
                            "title": "Example Docs",
                            "site_name": "Example",
                            "date": "2026-12-30T10:00:00Z",
                            "url": "https://93.184.216.34/doc",
                            "summary": f"Matched {body['query']}",
                        }
                    ]
                }
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
            else:
                raw = f"upstream leaked Bearer {secret} and {secret}".encode()
                self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, thread, base_url = _start_mock_server(_Handler)
    try:
        monkeypatch.setenv("DEEPSEEK_SEARCH_URL", f"{base_url}/search-ok")
        res = web_search_service.handle_request(
            {"action": "web_search", "arguments": {"query": "RoHS 3", "count": 5}}
        )
        assert res["ok"] is True and res["count"] == 1
        assert "2026-12-30" in res["text"]
        assert secret not in json.dumps(res)

        monkeypatch.setenv("DEEPSEEK_SEARCH_URL", f"{base_url}/search-err")
        with pytest.raises(AdapterError) as exc_info:
            web_search_service.handle_request({"action": "web_search", "arguments": {"query": "test"}})
        assert secret not in str(exc_info.value)
        assert "<redacted>" in str(exc_info.value)

        # Exception message redaction
        def _boom(*_a: Any, **_kw: Any):
            raise urllib.error.URLError(f"bad header Bearer {secret}")

        monkeypatch.setattr(web_search_service.urllib.request, "build_opener", lambda *_h: type("_O", (), {"open": _boom})())
        with pytest.raises(AdapterError) as exc2:
            web_search_service.handle_request({"action": "web_search", "arguments": {"query": "test"}})
        assert secret not in str(exc2.value)
    finally:
        _stop_mock_server(srv, thread)


# ---------------------------------------------------------------------------
# 2. engram_memory_service
# ---------------------------------------------------------------------------


def test_engram_memory_identity_injection_and_transient_perm_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = engram_memory_service.describe_tools()["tools"]
    assert [t["name"] for t in tools] == ["engram_memory"]
    assert tools[0]["lock"] == "engram_memory"

    fake_script = tmp_path / "engram-erp-mcp.mjs"
    fake_script.write_text("// fake\n", encoding="utf-8")
    monkeypatch.setenv("ENGRAM_ERP_MCP_SCRIPT", str(fake_script))
    cfg = tmp_path / "erp-agent-config.json"
    cfg.write_text(json.dumps({"features": {"memory": True}}), encoding="utf-8")
    monkeypatch.setenv("DWS_AGENT_CONFIG", str(cfg))

    captured: list[tuple[list[str], dict[str, str]]] = []

    def _runner(cmd: list[str], env: dict[str, str], _timeout: float) -> tuple[int, str, str]:
        captured.append((cmd, env))
        return 0, "ok result", ""

    # contact_id takes precedence; spoofed model wecom_id is dropped
    res = engram_memory_service.handle_request(
        {
            "action": "engram_memory",
            "caller": {"contact_id": "dws:u_real", "conversation_id": "conv_1"},
            "arguments": {"action": "search", "q": "bom", "wecom_id": "wob_spoof"},
        },
        runner=_runner,
    )
    assert res == {"ok": True, "exit_code": 0, "text": "ok result"}
    cmd, env = captured[-1]
    assert env["ENGRAM_ERP_WECOM_ID"] == "dws:u_real"
    assert cmd[2:4] == ["--call", "search"]
    assert "wecom_id" not in json.loads(cmd[4])

    # Falls back to conversation_id when contact_id missing; passes through Engram env allowlist
    monkeypatch.setenv("ENGRAM_CORE_URL", "http://127.0.0.1:8700")
    monkeypatch.setenv("ENG_PERM_ADMIN_TOKEN", "admin-tok-test")
    monkeypatch.setenv("ENGRAM_ERP_HOME", str(tmp_path))
    monkeypatch.setenv("DWS_ENGRAM_ERP_MCP", str(fake_script))
    engram_memory_service.handle_request(
        {
            "action": "engram_memory",
            "caller": {"conversation_id": "conv_fallback"},
            "arguments": {"action": "follow", "slug": "some-slug"},
        },
        runner=_runner,
    )
    _, env2 = captured[-1]
    assert env2["ENGRAM_CORE_URL"] == "http://127.0.0.1:8700"
    assert env2["ENG_PERM_ADMIN_TOKEN"] == "admin-tok-test"
    assert env2["ENGRAM_ERP_HOME"] == str(tmp_path)
    assert env2["DWS_ENGRAM_ERP_MCP"] == str(fake_script)
    assert captured[-1][1]["ENGRAM_ERP_WECOM_ID"] == "conv_fallback"

    # Transient permission assertions blocked for non-policy writes
    for bad_body in (
        "账号 yaohu 未开通采购查询权限",
        "共享目录 syq_sales 被拒，目录未开通",
        "调用菜单 100201 接口无权限",
        "下载失败返回 HTTP 403 Forbidden Drive.File.Read",
    ):
        blocked = engram_memory_service.handle_request(
            {
                "action": "engram_memory",
                "caller": {"contact_id": "dws:u_real"},
                "arguments": {"action": "remember", "layer": "dept", "title": "note", "body": bad_body},
            },
            runner=_runner,
        )
        assert blocked["ok"] is False and blocked["blocked"] is True
        assert blocked["error_code"] == "TRANSIENT_PERMISSION_MEMORY"

    # type=policy bypasses transient regex
    ok_policy = engram_memory_service.handle_request(
        {
            "action": "engram_memory",
            "caller": {"contact_id": "dws:u_real"},
            "arguments": {
                "action": "remember",
                "layer": "public",
                "type": "policy",
                "title": "403 policy",
                "body": "HTTP 403 Forbidden 须实时复核",
            },
        },
        runner=_runner,
    )
    assert ok_policy["ok"] is True

    # Exit code 2 preserves model-facing stdout
    res2 = engram_memory_service.handle_request(
        {
            "action": "engram_memory",
            "caller": {"contact_id": "dws:u_real"},
            "arguments": {"action": "search", "q": "x"},
        },
        runner=lambda _c, _e, _t: (2, "身份未核实", ""),
    )
    assert res2 == {"ok": False, "exit_code": 2, "text": "身份未核实"}

    # Feature disabled blocks cleanly
    cfg.write_text(json.dumps({"features": {"memory": False}}), encoding="utf-8")
    disabled = engram_memory_service.handle_request(
        {
            "action": "engram_memory",
            "caller": {"contact_id": "dws:u_real"},
            "arguments": {"action": "search", "q": "x"},
        },
        runner=_runner,
    )
    assert disabled["ok"] is False and disabled["error_code"] == "FEATURE_DISABLED"


def test_web_fetch_hardening_proxy_ip_pinning_exceptions_codecs_and_html(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client
    import ipaddress
    import urllib.request

    # 1. Minimal opener disables proxies (no active ProxyHandler) and omits FTP/File/Data handlers
    pinned: dict[tuple[str, int], str] = {}
    opener = web_search_service._build_minimal_fetch_opener(
        pinned,
        web_search_service._SafeRedirectHandler(pinned_map=pinned),
    )
    handler_types = [type(h) for h in opener.handlers]
    assert not any(
        isinstance(h, urllib.request.ProxyHandler) and getattr(h, "proxies", {})
        for h in opener.handlers
    )
    assert urllib.request.FTPHandler not in handler_types
    assert urllib.request.FileHandler not in handler_types
    assert urllib.request.DataHandler not in handler_types
    assert web_search_service._PinnedHTTPHandler in handler_types
    assert web_search_service._PinnedHTTPSHandler in handler_types
    assert web_search_service._SafeRedirectHandler in handler_types

    # 2. Control chars, userinfo (username/password), and invalid/out-of-range ports -> INVALID_URL
    for bad_url in (
        "http://example.com/\r\nX-Injected: 1",
        "http://example.com/\x00test",
        "http://user:pass@93.184.216.34/doc",
        "http://user@93.184.216.34/doc",
        "http://93.184.216.34:99999/doc",
        "http://93.184.216.34:0/doc",
        "http://93.184.216.34:notaport/doc",
        "http://[invalid-ipv6/doc",
    ):
        with pytest.raises(AdapterError) as exc_bad:
            web_search_service.validate_public_url(bad_url, resolve_dns=False)
        assert exc_bad.value.code == "INVALID_URL", f"Expected INVALID_URL for {bad_url!r}, got {exc_bad.value.code}"

    # 3. IP pinning: DNS rebinding TOCTOU prevented by connecting directly to the validated IP
    #    while preserving the original Host header (and ignoring any proxy env vars).
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    observed_hosts: list[str] = []

    class _PinHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            observed_hosts.append(str(self.headers.get("Host") or ""))
            body = b"<html><head><title>Pinned</title></head><body><p>OK</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, thread, base_url = _start_mock_server(_PinHandler)
    port = srv.server_address[1]
    try:
        dns_calls = 0

        def _rebind_dns(host: str, _port: int):
            nonlocal dns_calls
            dns_calls += 1
            # First call resolves to a fake public IP; if a second lookup occurred it would return private 10.0.0.1
            return [ipaddress.ip_address("93.184.216.34" if dns_calls == 1 else "10.0.0.1")]

        connected_targets: list[tuple[str, int]] = []
        orig_create_conn = web_search_service.socket.create_connection

        def _spy_create_conn(address: tuple[str, int], *a: Any, **kw: Any):
            connected_targets.append((str(address[0]), int(address[1])))
            # Redirect the validated public IP to our local mock server solely inside this test spy
            assert address[0] == "93.184.216.34"
            return orig_create_conn(("127.0.0.1", port), *a, **kw)

        monkeypatch.setattr(web_search_service, "_resolve_host_ips", _rebind_dns)
        monkeypatch.setattr(web_search_service.socket, "create_connection", _spy_create_conn)

        res = web_search_service.handle_request(
            {"action": "web_fetch", "arguments": {"url": f"http://pinned.example.test:{port}/page"}}
        )
        assert res["ok"] is True
        assert dns_calls == 1
        assert connected_targets == [("93.184.216.34", port)]
        assert observed_hosts == [f"pinned.example.test:{port}"]
    finally:
        _stop_mock_server(srv, thread)

    # 4. http.client.HTTPException -> FETCH_FAILED in both _fetch_public_url and _post_deepseek_json
    class _BoomOpener:
        def open(self, *_a: Any, **_kw: Any) -> Any:
            raise http.client.BadStatusLine("corrupt status line sk-secret-http-err")

    monkeypatch.setattr(web_search_service, "_build_minimal_fetch_opener", lambda *_a: _BoomOpener())
    with pytest.raises(AdapterError) as exc_fetch_http:
        web_search_service._fetch_public_url("http://93.184.216.34/bad", pinned_map={("93.184.216.34", 80): "93.184.216.34"})
    assert exc_fetch_http.value.code == "FETCH_FAILED"

    monkeypatch.setattr(web_search_service.urllib.request, "build_opener", lambda *_a: _BoomOpener())
    with pytest.raises(AdapterError) as exc_post_http:
        web_search_service._post_deepseek_json(
            "https://api.deepseek.com/v1/tools/search",
            {"query": "test"},
            api_key="sk-secret-http-err",
            timeout_sec=5.0,
        )
    assert exc_post_http.value.code == "FETCH_FAILED"
    assert "sk-secret-http-err" not in str(exc_post_http.value)

    # 5. Unsafe/non-text codecs rejected in _decode_bytes without raising TypeError/UnicodeError
    for unsafe_codec in ("idna", "punycode", "rot_13", "base64", "hex", "bz2", "zlib", "uu", "quopri", "raw_unicode_escape"):
        decoded = web_search_service._decode_bytes(b"Hello World", f"text/plain; charset={unsafe_codec}")
        assert decoded == "Hello World"

    # 6. Malformed HTML: <script> or <svg> inside <title> must NOT swallow <body>
    title1, body1 = web_search_service._extract_html_text(
        "<title>Hello <script>x</title><body>Real Body</body>"
    )
    assert body1 == "Real Body"
    assert "Hello" in title1

    title2, body2 = web_search_service._extract_html_text(
        "<title>Hello <svg>x</title><body>Real Body</body>"
    )
    assert body2 == "Real Body"
    assert "Hello" in title2


def test_engram_memory_redacts_tokens_on_stdout_and_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_script = tmp_path / "engram-erp-mcp.mjs"
    fake_script.write_text("// fake\n", encoding="utf-8")
    monkeypatch.setenv("ENGRAM_ERP_MCP_SCRIPT", str(fake_script))
    cfg = tmp_path / "erp-agent-config.json"
    cfg.write_text(json.dumps({"features": {"memory": True}}), encoding="utf-8")
    monkeypatch.setenv("DWS_AGENT_CONFIG", str(cfg))

    admin_tok = "eng-admin-secret-xyz-123"
    eng_tok = "eng-bearer-secret-abc-456"
    monkeypatch.setenv("ENG_PERM_ADMIN_TOKEN", admin_tok)
    monkeypatch.setenv("ENGRAM_TOKEN", eng_tok)

    res = engram_memory_service.handle_request(
        {
            "action": "engram_memory",
            "caller": {"contact_id": "dws:u_real"},
            "arguments": {"action": "search", "q": "bom"},
        },
        runner=lambda _c, _e, _t: (0, f"leaked {admin_tok} and {eng_tok}", ""),
    )
    assert res["ok"] is True
    assert admin_tok not in res["text"]
    assert eng_tok not in res["text"]
    assert "<redacted>" in res["text"]

    with pytest.raises(AdapterError) as exc_err:
        engram_memory_service.handle_request(
            {
                "action": "engram_memory",
                "caller": {"contact_id": "dws:u_real"},
                "arguments": {"action": "search", "q": "bom"},
            },
            runner=lambda _c, _e, _t: (1, "", f"stderr boom {admin_tok} / {eng_tok}"),
        )
    assert admin_tok not in str(exc_err.value)
    assert eng_tok not in str(exc_err.value)
    assert "<redacted>" in str(exc_err.value)


# ---------------------------------------------------------------------------
# 3. audio_transcribe_service
# ---------------------------------------------------------------------------


def test_audio_transcribe_lane_isolation_and_secret_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = audio_transcribe_service.describe_tools()["tools"]
    assert [t["name"] for t in tools] == ["audio_transcribe"]
    assert tools[0]["lock"] == "audio_transcribe"

    lane = tmp_path / "lane_a"
    lane.mkdir()
    inside = lane / "voice.ogg"
    inside.write_bytes(b"OggS")
    outside = tmp_path / "secret.ogg"
    outside.write_bytes(b"secret")
    escape_link = lane / "escape.ogg"
    escape_link.symlink_to(outside)

    seen_headers: list[dict[str, str]] = []
    seen_bodies: list[dict[str, Any]] = []
    asr_key = "owner-asr-key-secret-777"
    asr_token = "scope-asr-token-secret-888"
    monkeypatch.setenv("PULSAR_LOCAL_ASR_KEY", asr_key)
    monkeypatch.setenv("PULSAR_LOCAL_ASR_TOKEN", asr_token)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            seen_bodies.append(body)
            if self.path == "/too-large":
                raw = json.dumps({"ok": False, "error": "file_too_large"}).encode("utf-8")
                self.send_response(413)
            elif self.path == "/leak":
                raw = f"bad key {asr_key} token {asr_token}".encode()
                self.send_response(401)
            else:
                raw = json.dumps({"ok": True, "text": "你好"}).encode("utf-8")
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, thread, base_url = _start_mock_server(_Handler)
    try:
        monkeypatch.setenv("PULSAR_LOCAL_ASR_URL", f"{base_url}/transcribe")

        # Non-owner inside lane_dir allowed
        ok_res = audio_transcribe_service.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "staff_1", "channel": "dws", "contact_id": "u1", "lane_dir": str(lane)},
                "arguments": {"path": str(inside), "language": "auto", "hotwords": False},
            }
        )
        assert ok_res == {"ok": True, "text": "你好"}
        assert seen_headers[-1]["x-local-transcribe-scope"] == asr_token
        assert seen_bodies[-1]["caller_id"] == "dws:u1"
        assert seen_bodies[-1]["hotwords"] is False

        # Non-owner outside lane_dir & symlink escape MUST be rejected
        for bad_path in (str(outside), str(escape_link), str(lane / ".." / "secret.ogg")):
            with pytest.raises(AdapterError) as exc_info:
                audio_transcribe_service.handle_request(
                    {
                        "action": "audio_transcribe",
                        "caller": {"principal": "staff_1", "contact_id": "u1", "lane_dir": str(lane)},
                        "arguments": {"path": bad_path},
                    }
                )
            assert exc_info.value.code == "FORBIDDEN_PATH"

        # Non-owner missing caller["lane_dir"] fails closed even when PULSAR_AIDE_OWN_WORKSPACE is set
        monkeypatch.setenv("PULSAR_AIDE_OWN_WORKSPACE", str(lane))
        with pytest.raises(AdapterError) as exc_lane:
            audio_transcribe_service.handle_request(
                {
                    "action": "audio_transcribe",
                    "caller": {"principal": "staff_1", "channel": "dws", "contact_id": "u1"},
                    "arguments": {"path": str(inside)},
                }
            )
        assert exc_lane.value.code == "MISSING_LANE_DIR"
        monkeypatch.delenv("PULSAR_AIDE_OWN_WORKSPACE", raising=False)

        # Non-owner missing caller context fails closed
        monkeypatch.delenv("PULSAR_LOCAL_ASR_TOKEN", raising=False)
        no_ctx = audio_transcribe_service.handle_request(
            {"action": "audio_transcribe", "caller": {"principal": "staff_1"}, "arguments": {"path": str(inside)}}
        )
        assert no_ctx == {"ok": False, "error": "missing_caller_context"}

        # Owner can read outside lane_dir and sends X-Local-Transcribe-Key
        monkeypatch.setenv("PULSAR_LOCAL_ASR_TOKEN", asr_token)
        owner_res = audio_transcribe_service.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner", "contact_id": "admin"},
                "arguments": {"path": str(outside)},
            }
        )
        assert owner_res["ok"] is True
        assert seen_headers[-1]["x-local-transcribe-key"] == asr_key

        # Token/key never leak on error response
        monkeypatch.setenv("PULSAR_LOCAL_ASR_URL", f"{base_url}/leak")
        leak_res = audio_transcribe_service.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner"},
                "arguments": {"path": str(outside)},
            }
        )
        dumped = json.dumps(leak_res)
        assert asr_key not in dumped and asr_token not in dumped

        # 413 adds 25MB hint
        monkeypatch.setenv("PULSAR_LOCAL_ASR_URL", f"{base_url}/too-large")
        large_res = audio_transcribe_service.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner"},
                "arguments": {"path": str(outside)},
            }
        )
        assert "25MB" in large_res["hint"]
    finally:
        _stop_mock_server(srv, thread)


# ---------------------------------------------------------------------------
# 4. deliver_file_service
# ---------------------------------------------------------------------------


def test_deliver_file_roots_symlink_escape_and_identity_ssot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = deliver_file_service.describe_tools()["tools"]
    assert [t["name"] for t in tools] == ["deliver_file"]
    assert tools[0]["lock"] == "deliver_file"

    erp_exports = tmp_path / "erp_exports"
    qms_exports = tmp_path / "qms_exports"
    lane_dir = tmp_path / "lane_u1"
    sys_tmp = tmp_path / "sys_tmp"
    outside_dir = tmp_path / "forbidden"
    for d in (erp_exports, qms_exports, lane_dir, sys_tmp, outside_dir):
        d.mkdir()

    erp_file = erp_exports / "report.xlsx"
    erp_file.write_bytes(b"PK\x03\x04data")
    qms_file = qms_exports / "qa.pdf"
    qms_file.write_bytes(b"%PDF-1.4")
    lane_exports = lane_dir / "exports"
    lane_exports.mkdir()
    lane_file = lane_exports / "chart.png"
    lane_file.write_bytes(_SAMPLE_PNG)
    empty_file = lane_exports / "empty.txt"
    empty_file.write_bytes(b"")
    secret_file = outside_dir / "permissions.json"
    secret_file.write_text("{}", encoding="utf-8")
    escape_link = erp_exports / "escape.json"
    escape_link.symlink_to(secret_file)

    fake_deliver = tmp_path / "export_deliver.mjs"
    fake_deliver.write_text("// fake\n", encoding="utf-8")
    perm_file = tmp_path / "permissions.json"
    perm_file.write_text(
        json.dumps(
            {
                "identities": {
                    "alice": {
                        "ids": ["dws:u_alice"],
                        "accounts": {"erp": {"newnuvo": "ALICE_OP"}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("DWS_ERP_EXPORT_DIR", str(erp_exports))
    monkeypatch.setenv("DWS_QMS_EXPORT_DIR", str(qms_exports))
    monkeypatch.setenv("DWS_EXPORT_DELIVER_SCRIPT", str(fake_deliver))
    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.delenv("DWS_ERP_WECOM_MAP", raising=False)
    monkeypatch.delenv("NUVO_ERP_WECOM_MAP", raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))

    temp_file = sys_tmp / "temp_ok.txt"
    temp_file.write_bytes(b"temp-ok")

    calls: list[tuple[list[str], dict[str, str]]] = []

    def _runner(cmd: list[str], env: dict[str, str], _to: float) -> tuple[int, str, str]:
        calls.append((cmd, env))
        receipt = {"mode": "pushed", "message": f"已发送 {cmd[cmd.index('--file') + 1]}", "size": 10}
        return 0, json.dumps(receipt, ensure_ascii=False), ""

    perm_ctx_file = sys_tmp / "nuvo_perm_ctx_test123.json"
    perm_ctx_file.write_text('{"secret":true}', encoding="utf-8")
    try:
        caller = {"channel": "dws", "contact_id": "dws:u_alice", "lane_dir": str(lane_dir), "chat_type": "dm"}

        # Non-owner caller is strictly isolated to its own lane_dir
        res = deliver_file_service.handle_request(
            {"action": "deliver_file", "caller": caller, "arguments": {"path": str(lane_file)}},
            runner=_runner,
        )
        assert res["ok"] is True and res["mode"] == "pushed"
        cmd = calls[-1][0]
        assert cmd[cmd.index("--label") + 1] == "ALICE_OP"
        assert str(lane_file) not in res["message"]  # basename sanitized

        for cross_dir in (erp_file, qms_file, temp_file):
            iso_res = deliver_file_service.handle_request(
                {"action": "deliver_file", "caller": caller, "arguments": {"path": str(cross_dir)}},
                runner=_runner,
            )
            assert iso_res["ok"] is False and iso_res["error_code"] == "FORBIDDEN_PATH"

        # Owner caller retains fallback access to export/temp roots
        owner_caller = {"channel": "dws", "principal": "owner", "contact_id": "dws:u_alice", "lane_dir": str(lane_dir), "chat_type": "dm"}
        for allowed in (erp_file, qms_file, lane_file, temp_file):
            res = deliver_file_service.handle_request(
                {"action": "deliver_file", "caller": owner_caller, "arguments": {"path": str(allowed)}},
                runner=_runner,
            )
            assert res["ok"] is True and res["mode"] == "pushed"
            cmd = calls[-1][0]
            assert cmd[cmd.index("--label") + 1] == "ALICE_OP"
            assert str(allowed) not in res["message"]  # basename sanitized

        # Temp perm context file MUST be rejected even inside system temp dir for owner
        perm_ctx_res = deliver_file_service.handle_request(
            {"action": "deliver_file", "caller": owner_caller, "arguments": {"path": str(perm_ctx_file)}},
            runner=_runner,
        )
        assert perm_ctx_res["ok"] is False and perm_ctx_res["error_code"] == "FORBIDDEN_PATH"

        # Unbound caller falls back to contact id label instead of failing
        unbound_res = deliver_file_service.handle_request(
            {
                "action": "deliver_file",
                "caller": {"channel": "dws", "contact_id": "dws:u_nobody", "lane_dir": str(lane_dir)},
                "arguments": {"path": str(lane_file)},
            },
            runner=_runner,
        )
        assert unbound_res["ok"] is True
        assert calls[-1][0][calls[-1][0].index("--label") + 1] == "dws:u_nobody"

        # Outside root and symlink escape MUST be rejected
        for bad in (secret_file, escape_link):
            rej = deliver_file_service.handle_request(
                {"action": "deliver_file", "caller": caller, "arguments": {"path": str(bad)}},
                runner=_runner,
            )
            assert rej["ok"] is False and rej["error_code"] == "FORBIDDEN_PATH"

        # Empty file rejected
        empty_res = deliver_file_service.handle_request(
            {"action": "deliver_file", "caller": caller, "arguments": {"path": str(empty_file)}},
            runner=_runner,
        )
        assert empty_res["ok"] is False
    finally:
        temp_file.unlink(missing_ok=True)
        perm_ctx_file.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 5. browser_service `_mcp_content`
# ---------------------------------------------------------------------------


def test_browser_service_mcp_content_mime_limits_and_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_BROWSER_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.delenv("NUVO_BROWSER_MCP_CONTENT", raising=False)

    png_b64 = base64.b64encode(_SAMPLE_PNG).decode("ascii")
    jpg_b64 = base64.b64encode(_SAMPLE_JPEG).decode("ascii")
    gif_b64 = base64.b64encode(_SAMPLE_GIF).decode("ascii")
    webp_b64 = base64.b64encode(_SAMPLE_WEBP).decode("ascii")

    # Snapshot includes disk path AND _mcp_content with valid image/jpeg block
    snap = browser_service._compact_snapshot_result(
        {"url": "https://example.test", "screenshot_jpeg_b64": jpg_b64}
    )
    assert Path(snap["screenshot_path"]).is_file()
    blocks = snap["_mcp_content"]
    assert blocks[0]["type"] == "text"
    assert jpg_b64 not in blocks[0]["text"]
    assert blocks[1] == {"type": "image", "data": jpg_b64, "mimeType": "image/jpeg"}
    assert base64.b64decode(blocks[1]["data"], validate=True) == _SAMPLE_JPEG

    # Toggle off via env or param keeps screenshot_path and omits _mcp_content
    monkeypatch.setenv("NUVO_BROWSER_MCP_CONTENT", "0")
    assert browser_service._mcp_content_enabled({}) is False
    assert browser_service._mcp_content_enabled({"include_mcp_content": True}) is True
    monkeypatch.setenv("NUVO_BROWSER_MCP_CONTENT", "1")
    snap_no_mcp = browser_service._compact_snapshot_result(
        {"url": "https://example.test", "screenshot_jpeg_b64": png_b64},
        include_mcp_content=False,
    )
    assert "_mcp_content" not in snap_no_mcp
    assert Path(snap_no_mcp["screenshot_path"]).is_file()

    # Captcha/OCR preserves MIME sniffing across PNG/GIF/WebP and caps at 8 images
    chars = [
        {"index": 0, "png_b64": png_b64},
        {"index": 1, "png_b64": gif_b64},
        {"index": 2, "png_b64": webp_b64},
        *[{"index": i, "png_b64": png_b64} for i in range(3, 10)],
    ]
    ocr = browser_service._compact_captcha_result({"ok": True, "chars": chars})
    img_blocks = [b for b in ocr["_mcp_content"] if b["type"] == "image"]
    assert len(img_blocks) == 8
    assert [b["mimeType"] for b in img_blocks[:3]] == ["image/png", "image/gif", "image/webp"]

    # Non-image payload (e.g. SVG XSS) disguised as image/png MUST be rejected
    svg_bytes = b"<svg onload=alert(1)>"
    svg_b64 = base64.b64encode(svg_bytes).decode("ascii")
    assert browser_service._sniff_image_mime(svg_bytes) == ""
    assert browser_service._build_mcp_image_block(svg_b64, default_mime="image/png") is None
    assert browser_service._build_mcp_image_block(f"data:image/png;base64,{svg_b64}", default_mime="image/png") is None

    # Oversized image (> 8 MiB) is excluded from _mcp_content while still saved to disk (<= 16 MiB)
    big_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (8 * 1024 * 1024 + 64))
    big_b64 = base64.b64encode(big_png).decode("ascii")
    big_snap = browser_service._compact_snapshot_result({"screenshot_jpeg_b64": big_b64})
    assert Path(big_snap["screenshot_path"]).is_file()
    assert "_mcp_content" not in big_snap


# ---------------------------------------------------------------------------
# 6. skills_discover.ts & tool-gateway.example.json
# ---------------------------------------------------------------------------


def test_skills_discover_hook_and_gateway_example_json() -> None:
    hook = REPO_ROOT / "extensions" / "skills_discover.ts"
    raw = hook.read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert "resources_discover" in text
    assert "agent-home" in text
    assert '"skills"' in text
    assert "skillPaths" in text
    assert 10 <= len(text.splitlines()) <= 30

    cfg_path = REPO_ROOT / "config" / "tool-gateway.example.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    services = cfg["services"]
    for name in ("web_search", "engram_memory", "audio_transcribe", "deliver_file"):
        assert name in services
        assert services[name]["kind"] == "exec"
        assert isinstance(services[name]["lock"], str) and services[name]["lock"].strip()
    assert services["printer"]["env"]["DWS_PRINT_SCRIPT"] == "D:/work/nuvo_agent/services/printing/print_job.ps1"
    assert services["hardware"]["env"]["DWS_ICKEY_QUERY_SCRIPT"] == "D:/work/nuvo_agent/services/ickey/ickey_query.py"
    assert services["lan_share"]["env"]["DWS_LAN_SHARE_SCRIPT"] == "D:/work/nuvo_agent/services/lan_share/lan_share.py"
    assert os.path.isfile(REPO_ROOT / "services" / "printing" / "print_job.ps1")
    assert os.path.isfile(REPO_ROOT / "services" / "ickey" / "ickey_query.py")
    assert os.path.isfile(REPO_ROOT / "services" / "lan_share" / "lan_share.py")
