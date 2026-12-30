from __future__ import annotations

import importlib.util
import io
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DAEMON_PATH = REPO_ROOT / "extensions" / "track_a_daemon.py"


def _load_daemon_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Import extensions/track_a_daemon.py cleanly on macOS/Linux without patchright installed."""
    monkeypatch.setenv("NUVO_BROWSER_DIR", str(tmp_path / "browser"))
    monkeypatch.setenv("NUVO_SECRETS_DIR", str(tmp_path / "secrets"))

    fake_patchright = types.ModuleType("patchright")
    fake_sync_api = types.ModuleType("patchright.sync_api")
    fake_sync_api.BrowserContext = object  # type: ignore[attr-defined]
    fake_sync_api.Download = object  # type: ignore[attr-defined]
    fake_sync_api.Page = object  # type: ignore[attr-defined]
    fake_sync_api.Response = object  # type: ignore[attr-defined]
    fake_sync_api.sync_playwright = lambda: None  # type: ignore[attr-defined]

    fake_pil = types.ModuleType("PIL")
    fake_pil_image = types.ModuleType("PIL.Image")
    fake_pil.Image = fake_pil_image  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "patchright", fake_patchright)
    monkeypatch.setitem(sys.modules, "patchright.sync_api", fake_sync_api)
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_pil_image)

    spec = importlib.util.spec_from_file_location("track_a_daemon_under_test", DAEMON_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_fake_secret(
    mod: Any,
    secrets_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    payload: dict[str, Any],
    *,
    meta: dict[str, Any] | None = None,
) -> None:
    secrets_dir.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    (secrets_dir / f"web-{name}.dpapi").write_bytes(b"FAKE:" + blob)
    if meta is not None:
        (secrets_dir / f"web-{name}.meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(
        mod,
        "_dpapi_unprotect",
        lambda raw: raw[len(b"FAKE:") :] if raw.startswith(b"FAKE:") else (_ for _ in ()).throw(RuntimeError("bad blob")),
    )


def test_validate_secret_name_and_normalize_origin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mod = _load_daemon_module(monkeypatch, tmp_path)

    assert mod._validate_secret_name("arena") == "arena"
    assert mod._validate_secret_name("bogen_portal-1") == "bogen_portal-1"
    for bad in ("", "../arena", "a/b", "a\\b", "Arena", "-bad", "a" * 41, "arena.json"):
        with pytest.raises(ValueError, match="INVALID_SECRET_NAME"):
            mod._validate_secret_name(bad)

    assert mod._normalize_origin("https://APP.BOM.COM/login?x=1") == "https://app.bom.com"
    assert mod._normalize_origin("https://app.bom.com:443/home") == "https://app.bom.com"
    assert mod._normalize_origin("https://app.bom.com:8443/home") == "https://app.bom.com:8443"
    assert mod._normalize_origin("http://127.0.0.1:8123/login") == "http://127.0.0.1:8123"
    assert mod._normalize_origin("http://localhost:80/test") == "http://localhost"
    assert mod._normalize_origin("http://[0:0:0:0:0:0:0:1]:9000/x") == "http://[::1]:9000"

    for bad_url in (
        "",
        "http://app.bom.com/login",
        "http://192.168.1.10/login",
        "https://user:pass@app.bom.com/login",
        "https://@app.bom.com/login",
        "https://app.bom.com:0/login",
        "https://app.bom.com\r\n/login",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
    ):
        assert mod._normalize_origin(bad_url) is None


def test_load_and_list_web_secrets_and_symlinks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mod = _load_daemon_module(monkeypatch, tmp_path)
    secrets_dir = tmp_path / "secrets"

    with pytest.raises(ValueError, match="WEB_CREDENTIAL_NOT_ENROLLED"):
        mod._load_web_secret("arena", "https://app.bom.com/login", "password")

    _write_fake_secret(
        mod,
        secrets_dir,
        monkeypatch,
        "arena",
        {
            "origin": "https://app.bom.com",
            "allowed_origins": ["https://app.bom.com", "https://sso.bom.com:8443"],
            "username": "yanghong@hzsamko.com",
            "password": "Sup3rSecret!Password",
        },
        meta={
            "name": "arena",
            "origin": "https://app.bom.com",
            "allowed_origins": ["https://app.bom.com", "https://sso.bom.com:8443"],
            "username_hint": "ya***@hzsamko.com",
            "updated_at": "2026-12-28T16:00:00+08:00",
        },
    )

    assert mod._load_web_secret("arena", "https://APP.BOM.COM:443/login", "password") == (
        "Sup3rSecret!Password",
        "https://app.bom.com",
    )
    assert mod._load_web_secret("arena", "https://sso.bom.com:8443/auth", "username") == (
        "yanghong@hzsamko.com",
        "https://sso.bom.com:8443",
    )

    for bad_origin in (
        "https://evil.example.com/login",
        "https://app.bom.com.evil.com/login",
        "http://app.bom.com/login",
    ):
        with pytest.raises(ValueError, match="ORIGIN_MISMATCH"):
            mod._load_web_secret("arena", bad_origin, "password")

    _write_fake_secret(
        mod,
        secrets_dir,
        monkeypatch,
        "emptyfield",
        {"origin": "https://app.bom.com", "username": "u", "password": ""},
    )
    with pytest.raises(ValueError, match="WEB_CREDENTIAL_FIELD_EMPTY"):
        mod._load_web_secret("emptyfield", "https://app.bom.com/login", "password")

    # Symlink rejection
    outside = tmp_path / "outside.dpapi"
    outside.write_bytes(b"FAKE:{}")
    sym = secrets_dir / "web-symlink.dpapi"
    sym.symlink_to(outside)
    with pytest.raises(ValueError, match="WEB_CREDENTIAL_UNSAFE_PATH"):
        mod._load_web_secret("symlink", "https://app.bom.com/login", "password")

    # _list_web_secrets MUST NOT call _dpapi_unprotect
    called = False

    def _boom(_blob: bytes) -> bytes:
        nonlocal called
        called = True
        raise AssertionError("_dpapi_unprotect should not be called by _list_web_secrets")

    monkeypatch.setattr(mod, "_dpapi_unprotect", _boom)
    listed = mod._list_web_secrets()
    assert not called
    assert listed == [
        {
            "name": "arena",
            "origin": "https://app.bom.com",
            "allowed_origins": ["https://app.bom.com", "https://sso.bom.com:8443"],
            "username_hint": "ya***@hzsamko.com",
            "updated_at": "2026-12-28T16:00:00+08:00",
            "has_dpapi": True,
        }
    ]


class _FakeLocator:
    def __init__(
        self,
        tag: str,
        inp_type: str,
        log: list[tuple[str, Any]],
        *,
        attr_type: str | None = None,
        is_top: bool = True,
        doc_url: str = "https://app.bom.com/login",
        fail_atomic_with: str = "",
    ) -> None:
        self._tag = tag
        self._type = inp_type
        self._attr_type = inp_type if attr_type is None else attr_type
        self._is_top = is_top
        self._doc_url = doc_url
        self._log = log
        self._fail_atomic_with = fail_atomic_with

    def scroll_into_view_if_needed(self, timeout: int = 5000) -> None:
        self._log.append(("scroll", timeout))

    def evaluate(self, expr: str, arg: Any = None) -> Any:
        if arg is None:
            return {
                "tag": self._tag,
                "type": self._type,
                "attr_type": self._attr_type,
                "is_top": self._is_top,
                "doc_url": self._doc_url,
            }
        # Atomic fill path
        assert "expected_origin" in arg
        if self._fail_atomic_with:
            raise RuntimeError(f"{self._fail_atomic_with}: {arg['val']}")
        self._log.append(("atomic_fill", arg["field"], arg["expected_origin"], arg["val"]))
        return {"ok": True}

    def fill(self, value: str, timeout: int = 10000) -> None:
        raise AssertionError("fill_secret must use atomic evaluate, not loc.fill")

    def press(self, key: str, timeout: int = 10000) -> None:
        self._log.append(("press", key))

    def click(self, timeout: int = 10000) -> None:
        self._log.append(("click", timeout))


class _FakePage:
    def __init__(self, url: str, locators: dict[str, _FakeLocator]) -> None:
        self.url = url
        self._locators = locators

    def is_closed(self) -> bool:
        return False

    def bring_to_front(self) -> None:
        pass

    def wait_for_load_state(self, _state: str, timeout: int = 500) -> None:
        pass

    def locator(self, sel: str):
        loc = self._locators[sel]

        class _Wrap:
            first = loc

        return _Wrap()


def test_handle_act_list_secrets_and_fill_secret(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mod = _load_daemon_module(monkeypatch, tmp_path)
    secrets_dir = tmp_path / "secrets"
    secret_pw = 'My"Ultra\\Secret!2026'
    _write_fake_secret(
        mod,
        secrets_dir,
        monkeypatch,
        "arena",
        {"origin": "https://app.bom.com", "username": "yh@hzsamko.com", "password": secret_pw},
        meta={"name": "arena", "origin": "https://app.bom.com", "username_hint": "yh***@hzsamko.com"},
    )

    # SNAPSHOT_JS must prefer runtime el.type over static getAttribute('type')
    assert "el.type || el.getAttribute('type') || 'text'" in mod.SNAPSHOT_JS

    mgr = mod.TrackABrowserManager()

    # list_secrets must NOT call ensure_context
    monkeypatch.setattr(mgr, "ensure_context", lambda **_kw: (_ for _ in ()).throw(AssertionError("should not launch browser")))
    list_res = mgr.handle_act({"action": "list_secrets"})
    assert list_res["ok"] is True
    assert list_res["secrets"][0]["name"] == "arena"
    assert secret_pw not in json.dumps(list_res)

    log: list[tuple[str, Any]] = []
    locs = {
        '[data-nuvo-ref="e1"]': _FakeLocator("input", "password", log),
        '[data-nuvo-ref="e2"]': _FakeLocator("input", "text", log),
        '[data-nuvo-ref="e3"]': _FakeLocator("button", "submit", log),
        '[data-nuvo-ref="e4"]': _FakeLocator("input", "password", log, fail_atomic_with="boom"),
        '[data-nuvo-ref="e5"]': _FakeLocator("input", "text", log, attr_type="password"),  # show-password toggle
        '[data-nuvo-ref="e6"]': _FakeLocator("input", "password", log, is_top=False),  # iframe
        '[data-nuvo-ref="e7"]': _FakeLocator("input", "password", log, doc_url="https://evil.example.com/login"),
    }
    page = _FakePage("https://app.bom.com/login", locs)

    class _FakeCtx:
        def __init__(self) -> None:
            self.pages = [page]

    monkeypatch.setattr(mgr, "ensure_context", lambda **_kw: _FakeCtx())
    monkeypatch.setattr(mgr, "get_page", lambda **_kw: page)
    snap_flags: list[bool] = []
    monkeypatch.setattr(
        mgr,
        "snapshot",
        lambda _p, include_screenshot=True: (snap_flags.append(include_screenshot), {"ok": True, "url": _p.url, "elements": []})[1],
    )
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    # show-password toggle (runtime type=text even if attr type=password) MUST be rejected
    with pytest.raises(ValueError, match="PASSWORD_INPUT_VISIBLE"):
        mgr.handle_act({"action": "fill_secret", "ref": "@e5", "secret_name": "arena"})

    # iframe & mismatched ownerDocument origin MUST be rejected
    with pytest.raises(ValueError, match="IFRAME_SECRET_FILL_FORBIDDEN"):
        mgr.handle_act({"action": "fill_secret", "ref": "@e6", "secret_name": "arena"})
    with pytest.raises(ValueError, match="ORIGIN_MISMATCH"):
        mgr.handle_act({"action": "fill_secret", "ref": "@e7", "secret_name": "arena"})

    # password refused on <input type="text">
    with pytest.raises(ValueError, match="PASSWORD_INPUT_REQUIRED"):
        mgr.handle_act({"action": "fill_secret", "ref": "@e2", "secret_name": "arena", "secret_field": "password"})

    # username refused on <input type="password">
    with pytest.raises(ValueError, match="USERNAME_INPUT_REQUIRED"):
        mgr.handle_act({"action": "fill_secret", "ref": "@e1", "secret_name": "arena", "secret_field": "username"})

    # password fill defaults to auto_submit=True + Enter, zero plaintext in response
    res = mgr.handle_act({"action": "fill_secret", "ref": "@e1", "secret_name": "arena"})
    assert res["ok"] is True
    assert res["action"] == "fill_secret"
    assert ("atomic_fill", "password", "https://app.bom.com", secret_pw) in log
    assert ("press", "Enter") in log
    assert secret_pw not in json.dumps(res)

    # string "false" disables auto_submit and defaults include_screenshot=False
    log.clear()
    snap_flags.clear()
    res_nosub = mgr.handle_act({"action": "fill_secret", "ref": "@e1", "secret_name": "arena", "auto_submit": "false"})
    assert res_nosub["ok"] is True
    assert ("press", "Enter") not in log
    assert snap_flags == [False]

    # explicit submit button overrides Enter
    log.clear()
    res2 = mgr.handle_act({"action": "fill_secret", "ref": "@e1", "secret_name": "arena", "submit_ref": "@e3"})
    assert res2["ok"] is True
    assert ("click", 10000) in log
    assert ("press", "Enter") not in log

    # username fill defaults to auto_submit=False
    log.clear()
    res3 = mgr.handle_act({"action": "fill_secret", "ref": "@e2", "secret_name": "arena", "secret_field": "username"})
    assert res3["ok"] is True
    assert ("atomic_fill", "username", "https://app.bom.com", "yh@hzsamko.com") in log
    assert ("press", "Enter") not in log

    # atomic error omits raw exception text so escaped password cannot leak
    with pytest.raises(RuntimeError) as exc_info:
        mgr.handle_act({"action": "fill_secret", "ref": "@e4", "secret_name": "arena"})
    assert str(exc_info.value) == "FILL_SECRET_FAILED: RuntimeError"
    assert secret_pw not in str(exc_info.value)


def test_http_handler_csrf_host_origin_and_ctype_guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mod = _load_daemon_module(monkeypatch, tmp_path)

    def _run_check(headers: dict[str, str], *, require_json: bool) -> tuple[int, dict[str, Any]]:
        h = mod.Handler.__new__(mod.Handler)
        h.headers = headers  # type: ignore[assignment]
        sent: list[tuple[int, dict[str, Any]]] = []
        h._send_json = lambda code, obj: sent.append((code, obj))  # type: ignore[method-assign]
        ok = h._validate_local_request(require_json=require_json)
        if ok:
            return 200, {"ok": True}
        return sent[0]

    assert _run_check({"Host": f"127.0.0.1:{mod.PORT}"}, require_json=False)[0] == 200
    assert _run_check({"Host": "evil.example.com"}, require_json=False) == (403, {"ok": False, "error": "FORBIDDEN_HOST"})
    assert _run_check({"Host": f"127.0.0.1:{mod.PORT}", "Origin": "https://evil.example.com"}, require_json=False) == (
        403,
        {"ok": False, "error": "FORBIDDEN_ORIGIN"},
    )
    assert _run_check(
        {"Host": f"127.0.0.1:{mod.PORT}", "Content-Type": "text/plain"},
        require_json=True,
    ) == (415, {"ok": False, "error": "UNSUPPORTED_MEDIA_TYPE"})
    assert _run_check(
        {"Host": f"127.0.0.1:{mod.PORT}", "Content-Type": "application/json; charset=utf-8"},
        require_json=True,
    )[0] == 200

    # Oversized Content-Length rejected
    h2 = mod.Handler.__new__(mod.Handler)
    h2.headers = {"Content-Length": str(mod._MAX_REQUEST_BODY_BYTES + 1)}  # type: ignore[assignment]
    h2.rfile = io.BytesIO(b"")  # type: ignore[assignment]
    with pytest.raises(OverflowError, match="PAYLOAD_TOO_LARGE"):
        h2._read_json()

    # Auth path regex omits response body from network log
    assert mod._AUTH_PATH_RE.search("/api/login")
    assert mod._AUTH_PATH_RE.search("/oauth/token")
    assert not mod._AUTH_PATH_RE.search("/api/items/list")
    assert mod._strip_url_query("https://app.bom.com/login?token=secret") == "https://app.bom.com/login"


def test_ops_scripts_prompt_and_drift_contracts() -> None:
    # start-pulsar-stack.ps1: UTF-8 BOM + pure CRLF + port 18924 / track_a_daemon.py + try/catch + env passthrough
    stack_raw = (REPO_ROOT / "scripts" / "ops" / "start-pulsar-stack.ps1").read_bytes()
    assert stack_raw.startswith(b"\xef\xbb\xbf")
    assert b"\n" not in stack_raw.replace(b"\r\n", b"")
    assert b"\r" not in stack_raw.replace(b"\r\n", b"")
    stack_txt = stack_raw[3:].decode("utf-8")
    assert "18924" in stack_txt
    assert "track_a_daemon.py" in stack_txt
    assert "track-a-browser=" in stack_txt
    assert "NUVO_SECRETS_DIR" in stack_txt
    assert "'-u'" in stack_txt

    # enroll-web-cred.ps1 + .cmd wrapper
    enroll_raw = (REPO_ROOT / "scripts" / "enroll-web-cred.ps1").read_bytes()
    assert enroll_raw.startswith(b"\xef\xbb\xbf")
    assert b"\n" not in enroll_raw.replace(b"\r\n", b"")
    assert b"\r" not in enroll_raw.replace(b"\r\n", b"")
    enroll_txt = enroll_raw[3:].decode("utf-8")
    assert "[System.IO.File]::Replace($tmpPath, $TargetPath, [NullString]::Value, $true)" in enroll_txt
    assert "ZeroFreeBSTR" in enroll_txt
    assert "Marshal]::Copy" in enroll_txt
    assert "File]::Replace(" in enroll_txt and ", $null)" not in enroll_txt
    assert (REPO_ROOT / "scripts" / "enroll-web-cred.cmd").is_file()

    # prompts/host/dws/00-shared.md: pure CRLF + fill_secret + enroll-web-cred.cmd
    prompt_raw = (REPO_ROOT / "prompts" / "host" / "dws" / "00-shared.md").read_bytes()
    assert b"\n" not in prompt_raw.replace(b"\r\n", b"")
    assert b"\r" not in prompt_raw.replace(b"\r\n", b"")
    prompt_txt = prompt_raw.decode("utf-8")
    assert "fill_secret" in prompt_txt
    assert "enroll-web-cred.cmd" in prompt_txt
    assert "origin（协议+域名+端口）" in prompt_txt

    # check_prod_drift.py maps track_a_daemon.py
    drift_txt = (REPO_ROOT / "scripts" / "ops" / "check_prod_drift.py").read_text(encoding="utf-8")
    assert 'DriftMapping("extensions", "extensions/track_a_daemon.py", r"D:\\work\\erp-pilot\\browser\\track_a_daemon.py")' in drift_txt


def test_anti_hang_server_watchdog_dialog_sse_and_screenshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mod = _load_daemon_module(monkeypatch, tmp_path)

    # HTTPServer backlog bounded (fast self-heal on wedged server) + Windows exclusive bind
    assert mod._TrackAHTTPServer.request_queue_size == 8
    assert mod._TrackAHTTPServer.allow_reuse_address is (mod.os.name != "nt")
    assert mod.Handler.timeout == 10

    # _parse_watchdog_sec rejects NaN/inf/negative/garbage, allows explicit 0
    assert mod._parse_watchdog_sec(None) == 210.0
    assert mod._parse_watchdog_sec("0") == 0.0
    assert mod._parse_watchdog_sec("240") == 240.0
    for bad in ("nan", "inf", "-inf", "-5", "abc"):
        assert mod._parse_watchdog_sec(bad) == 210.0

    # Watchdog expiry helper with generation & dynamic per-request timeout
    mod._set_inflight(None)
    assert mod._check_watchdog_expired(1000.0, 210.0) is None
    g1 = mod._set_inflight("/act", timeout_sec=260.0)
    started = float(mod._INFLIGHT["started"])
    assert mod._check_watchdog_expired(started + 220.0, 210.0) is None
    expired = mod._check_watchdog_expired(started + 261.0, 210.0)
    assert expired is not None and expired[0] == "/act" and expired[2] == g1 and expired[3] == 260.0
    assert mod._check_watchdog_expired(started + 500.0, 0.0) is None
    g2 = mod._set_inflight(None)
    assert g2 > g1
    assert mod._check_watchdog_expired(started + 500.0, 210.0) is None

    # do_POST tracks/clears _INFLIGHT (incl. non-dict JSON) and do_GET(/health) tracks _INFLIGHT
    h = mod.Handler.__new__(mod.Handler)
    h.path = "/unknown"
    h.headers = {"Host": f"127.0.0.1:{mod.PORT}", "Content-Type": "application/json", "Content-Length": "2"}  # type: ignore[assignment]
    h.rfile = io.BytesIO(b"[]")  # type: ignore[assignment]
    sent: list[tuple[int, dict[str, Any]]] = []
    h._send_json = lambda code, obj: sent.append((code, obj))  # type: ignore[method-assign]
    h.do_POST()
    assert sent[-1][0] == 500 and "INVALID_JSON_OBJECT" in sent[-1][1]["error"]
    assert mod._INFLIGHT["path"] is None

    # Page listeners: skip streaming/binary/redirect/204/HEAD/attachment/oversized body() and handle JS dialogs safely
    mgr = mod.TrackABrowserManager()
    handlers: dict[str, Any] = {}
    seen_screenshot_kwargs: dict[str, Any] = {}

    class _FakePage:
        url = "https://passport.ickey.cn/passport/login/bindpage/"

        def on(self, event: str, cb: Any) -> None:
            handlers[event] = cb

        def evaluate(self, js: str, arg: Any = None) -> dict[str, Any]:
            return {"url": self.url, "title": "bind", "elements": [], "tables": [], "text_excerpt": ""}

        def screenshot(self, **kwargs: Any) -> bytes:
            seen_screenshot_kwargs.update(kwargs)
            return b"FAKEPNG"

    page = _FakePage()
    mgr._attach_page_listeners(page)
    assert "response" in handlers and "dialog" in handlers

    body_called: list[str] = []

    class _FakeReq:
        def __init__(self, method: str = "GET", resource_type: str = "fetch") -> None:
            self.method = method
            self.resource_type = resource_type

    class _FakeResp:
        def __init__(self, *, status: int = 200, headers: dict[str, str], method: str = "GET") -> None:
            self.status = status
            self.url = "https://passport.ickey.cn/api/stream"
            self.headers = headers
            self.request = _FakeReq(method=method)

        def body(self) -> bytes:
            body_called.append(self.url)
            return b"data: hi\n\n"

    for resp_case in (
        _FakeResp(headers={"content-type": "text/event-stream; charset=utf-8"}),
        _FakeResp(headers={"content-type": "application/octet-stream"}),
        _FakeResp(headers={"content-type": "application/x-ndjson"}),
        _FakeResp(headers={"content-type": "application/stream+json"}),
        _FakeResp(headers={"content-type": "multipart/x-mixed-replace"}),
        _FakeResp(headers={"content-type": "video/mp4"}),
        _FakeResp(headers={"content-type": "audio/mpeg"}),
        _FakeResp(headers={"content-type": "application/pdf"}),
        _FakeResp(headers={"content-type": "application/json", "content-disposition": "attachment; filename=a.json"}),
        _FakeResp(headers={"content-type": "application/json", "content-length": str(mod.MAX_NET_BODY_BYTES + 1)}),
        _FakeResp(status=204, headers={"content-type": "application/json"}),
        _FakeResp(status=304, headers={"content-type": "application/json"}),
        _FakeResp(headers={"content-type": "application/json"}, method="HEAD"),
        _FakeResp(headers={"content-type": "application/json"}, method="OPTIONS"),
    ):
        handlers["response"](resp_case)
    assert body_called == []

    events: list[tuple[str, str]] = []

    class _FakeDialog:
        def __init__(self, dtype: str, message: str, *, fail: bool = False) -> None:
            self.type = dtype
            self.message = message
            self._fail = fail

        def accept(self) -> None:
            if self._fail:
                raise RuntimeError("boom")
            events.append(("accept", self.type))

        def dismiss(self) -> None:
            if self._fail:
                raise RuntimeError("boom")
            events.append(("dismiss", self.type))

    handlers["dialog"](_FakeDialog("beforeunload", "Leave site?"))
    handlers["dialog"](_FakeDialog("alert", "Notice"))
    handlers["dialog"](_FakeDialog("confirm", "Sure?", fail=True))
    assert events == [("accept", "beforeunload"), ("dismiss", "alert")]
    assert [d["action"] for d in mgr._dialogs] == ["accept", "dismiss", "dismiss"]

    # Snapshot passes bounded screenshot timeout, animations disabled, and exposes recent_dialogs
    monkeypatch.setattr(mod, "compress_screenshot", lambda _png: ("YWJj", 10, 10))
    snap = mgr.snapshot(page, include_screenshot=True, annotate=False)
    assert snap["screenshot_jpeg_b64"] == "YWJj"
    assert len(snap["recent_dialogs"]) == 3
    assert seen_screenshot_kwargs.get("timeout") == 15000
    assert seen_screenshot_kwargs.get("animations") == "disabled"
    assert seen_screenshot_kwargs.get("full_page") is False
