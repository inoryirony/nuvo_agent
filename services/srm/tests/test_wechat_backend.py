"""Unit, adversarial security, and live HTTP tests for pure-stdlib SRM WeChat backend."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from services.srm import (
    BUSINESS_TABLES,
    NotificationMessage,
    PartnerType,
    PoLineSnapshot,
    QmsSupplierHistory,
    RoleLock,
    SrmEngine,
    SrmStore,
    ValidationError,
)
from services.srm.demo.server import create_server
from services.srm.wechat import (
    PHONE_PREFIX,
    SPA_MENU_PATHS,
    WECHAT_OPENID_PREFIX,
    WECHAT_SERVICE_CHANNEL,
    UrllibHttpTransport,
    WeChatApiClient,
    WeChatApiError,
    WeChatConfig,
    WeChatHttpBridge,
    WeChatServiceNotifier,
    bind_partner_openid,
    build_menu_payload,
    build_oauth_authorize_url,
    build_text_reply_xml,
    extract_partner_openids,
    extract_partner_phones,
    find_partner_by_openid,
    format_category_template_data,
    issue_bind_challenge,
    parse_wechat_event_xml,
    resolve_verify_file,
    sign_session_token,
    unbind_partner_openid,
    verify_bind_challenge,
    verify_server_signature,
    verify_session_token,
)


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now

    def advance(self, *, seconds: int) -> None:
        self._now += timedelta(seconds=seconds)


class _FakeTransport:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_sec: float,
        proxy_url: str,
    ) -> tuple[int, bytes]:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout_sec": timeout_sec,
                "proxy_url": proxy_url,
            }
        )
        return self._handler(method, url, body)


class _RecordingNotifier:
    def __init__(self) -> None:
        self.messages: list[NotificationMessage] = []

    def notify(self, msg: NotificationMessage) -> None:
        self.messages.append(msg)


class _MinimalErp:
    def fetch_po_line(self, db: str, po_no: str, po_line_no: int) -> PoLineSnapshot | None:
        if po_no == "PO202701001" and po_line_no == 1:
            return PoLineSnapshot(
                db=db,
                po_no=po_no,
                po_line_no=1,
                supplier_erp_code="S001",
                item_no="ITEM-01",
                item_name="电容",
                spec="10uF",
                unit="PCS",
                order_qty=Decimal("100"),
                received_qty=Decimal("0"),
                unit_price=Decimal("0.50"),
                due_date=date(2027, 1, 15),
                status="open",
                buyer_code="buyer1",
            )
        return None

    def write_inbound(self, doc: Any, scanned_lines: Any, *, idempotency_key: str) -> Any:
        raise AssertionError("not used")


class _MinimalQms:
    def get_supplier_history(self, db: str, supplier_erp_code: str) -> QmsSupplierHistory:
        return QmsSupplierHistory()


def _sign_wechat(token: str, timestamp: str, nonce: str) -> str:
    raw = "".join(sorted((token, timestamp, nonce))).encode("utf-8")
    return hashlib.sha1(raw, usedforsecurity=False).hexdigest()


def _start_test_server(tmp_path: Path) -> tuple[Any, Any, threading.Thread, str]:
    server, session = create_server(host="127.0.0.1", port=0, db_path=tmp_path / "demo.sqlite3")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, session, thread, f"http://127.0.0.1:{port}"


def test_signature_window_and_xml_security() -> None:
    sig = _sign_wechat("tok_secret", "1700000000", "nonce123")
    assert verify_server_signature("tok_secret", sig, "1700000000", "nonce123")
    assert verify_server_signature(
        "tok_secret", sig, "1700000000", "nonce123", now_ts=1700000100, max_skew_sec=300
    )
    assert not verify_server_signature(
        "tok_secret", sig, "1700000000", "nonce123", now_ts=1700000400, max_skew_sec=300
    )
    assert not verify_server_signature("tok_secret", sig + "0", "1700000000", "nonce123")
    assert not verify_server_signature("", sig, "1700000000", "nonce123")

    xml_in = (
        b"<xml><ToUserName><![CDATA[gh_nuvo]]></ToUserName>"
        b"<FromUserName><![CDATA[oSupplier001]]></FromUserName>"
        b"<CreateTime>1700000001</CreateTime>"
        b"<MsgType><![CDATA[event]]></MsgType>"
        b"<Event><![CDATA[subscribe]]></Event></xml>"
    )
    parsed = parse_wechat_event_xml(xml_in)
    assert parsed["FromUserName"] == "oSupplier001"
    assert parsed["Event"] == "subscribe"

    with pytest.raises(ValidationError, match="entity"):
        parse_wechat_event_xml(
            b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><xml><A>&xxe;</A></xml>'
        )
    with pytest.raises(ValidationError, match="size limit"):
        parse_wechat_event_xml(b"<xml>" + b"a" * 70_000 + b"</xml>")

    reply = build_text_reply_xml("oUser<1>", "gh_nuvo", "欢迎 & <SRM>", now_ts=1700000002)
    assert "&lt;SRM&gt;" in reply and "&amp;" in reply


def test_config_validation_secret_hiding_and_menu_alignment() -> None:
    cfg = WeChatConfig.from_env(
        {
            "SRM_WECHAT_APP_ID": "wx1234567890",
            "SRM_WECHAT_APP_SECRET": "super_secret_xyz",
            "SRM_WECHAT_TOKEN": "cb_token_abc",
            "SRM_WECHAT_SESSION_SECRET": "hmac_secret_999",
            "SRM_WECHAT_PUBLIC_BASE_URL": "https://srm.hzsamko.com/",
            "SRM_WECHAT_TEMPLATE_MAP": '{"po_pushed":"TPL_PO","default":"TPL_DEF"}',
            "SRM_WECHAT_PROXY_URL": "http://user1:proxy_pass@127.0.0.1:18118",
        }
    )
    assert cfg.is_api_configured
    assert cfg.template_id_for("po_pushed") == "TPL_PO"
    assert cfg.template_id_for("scanned") == "TPL_DEF"
    dumped = repr(cfg) + json.dumps(cfg.to_public_status())
    for secret in ("super_secret_xyz", "cb_token_abc", "hmac_secret_999", "proxy_pass"):
        assert secret not in dumped

    with pytest.raises(ValidationError):
        WeChatConfig.from_env({"SRM_WECHAT_TIMEOUT_SEC": "nan"})
    with pytest.raises(ValidationError):
        WeChatConfig.from_env({"SRM_WECHAT_TEMPLATE_MAP": '{"po_pushed": null}'})
    with pytest.raises(ValidationError):
        WeChatConfig(api_base="http://evil.example.com")
    with pytest.raises(ValidationError):
        WeChatConfig(public_base_url="https://srm.hzsamko.com?x=1")

    menu = build_menu_payload(cfg.public_base_url)
    urls = [b["url"] for b in menu["button"][0]["sub_button"]]
    assert urls == [
        "https://srm.hzsamko.com/orders",
        "https://srm.hzsamko.com/applications",
        "https://srm.hzsamko.com/notes",
        "https://srm.hzsamko.com/history",
    ]
    auth_url = build_oauth_authorize_url(cfg, redirect_path="/notes", state="st1")
    assert "scope=snsapi_base" in auth_url
    assert urllib.parse.quote("https://srm.hzsamko.com/api/wechat/oauth/callback?next=/notes", safe="") in auth_url


def test_api_client_cas_concurrent_refresh_short_ttl_and_scrubbing() -> None:
    clock = _FakeClock()
    lock = threading.Lock()
    token_calls = 0
    send_calls = 0

    def handler(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        nonlocal token_calls, send_calls
        if "/cgi-bin/token" in url:
            with lock:
                token_calls += 1
                num = token_calls
            return 200, json.dumps({"access_token": f"AT_{num}", "expires_in": 120}).encode()
        if "/cgi-bin/message/template/send" in url:
            with lock:
                send_calls += 1
            if "access_token=AT_1" in url:
                return 200, json.dumps({"errcode": 40001, "errmsg": "expired AT_1"}).encode()
            return 200, json.dumps({"errcode": 0, "msgid": 98765}).encode()
        return 404, b"{}"

    cfg = WeChatConfig(
        app_id="wx_app",
        app_secret="sec_do_not_leak",
        token="tok_do_not_leak",
        proxy_url="http://puser:ppass_99@127.0.0.1:18118",
    )
    client = WeChatApiClient(cfg, transport=_FakeTransport(handler), clock=clock)
    # Short TTL (120s) still caches properly (margin = min(300, 120//4) = 30s).
    assert client.get_access_token() == "AT_1"
    assert client.get_access_token() == "AT_1"
    assert token_calls == 1

    # 8 concurrent threads hitting 40001 on AT_1 trigger ONLY ONE token refresh (CAS).
    results: list[str] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        res = client.send_template_message(
            openid="oBoundUser_01", template_id="TPL_1", data={"thing1": {"value": "ok"}}
        )
        with lock:
            results.append(res)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert results == ["98765"] * 8
    assert token_calls == 2

    # Error scrubbing hides app_secret, proxy password, and active access_token.
    def fail_handler(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        return 200, json.dumps(
            {"errcode": 40164, "errmsg": "bad sec_do_not_leak ppass_99 AT_2"}
        ).encode()

    bad_client = WeChatApiClient(cfg, transport=_FakeTransport(fail_handler), clock=clock)
    with pytest.raises(WeChatApiError) as exc_info:
        bad_client.get_access_token()
    msg = str(exc_info.value)
    assert "sec_do_not_leak" not in msg and "ppass_99" not in msg


def test_urllib_transport_blocks_3xx_redirects() -> None:
    class _RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/steal")
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        with pytest.raises(WeChatApiError, match="redirect"):
            UrllibHttpTransport().request(
                "GET", f"http://127.0.0.1:{port}/x", headers={}, body=None, timeout_sec=3.0, proxy_url=""
            )
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_partner_binding_audit_partial_fail_and_four_table_invariant(tmp_path: Path) -> None:
    store = SrmStore(tmp_path / "srm.sqlite3")
    clock = _FakeClock()
    fallback = _RecordingNotifier()
    sent_to: list[str] = []

    def handler(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        if "/cgi-bin/token" in url:
            return 200, json.dumps({"access_token": "AT_LIVE", "expires_in": 7200}).encode()
        if "/cgi-bin/message/template/send" in url:
            req_obj = json.loads((body or b"{}").decode("utf-8"))
            if req_obj["touser"] == "oSupA_FAIL":
                return 200, json.dumps({"errcode": 43004, "errmsg": "require subscribe"}).encode()
            sent_to.append(req_obj["touser"])
            return 200, json.dumps({"errcode": 0, "msgid": 111}).encode()
        return 404, b"{}"

    cfg = WeChatConfig(
        app_id="wx_live",
        app_secret="sec_live",
        template_map=(("po_pushed", "TPL_PO"), ("default", "TPL_DEFAULT")),
        session_secret="session_hmac_key_01",
    )
    client = WeChatApiClient(cfg, transport=_FakeTransport(handler), clock=clock)
    notifier = WeChatServiceNotifier(store, client, fallback=fallback, clock=clock)
    engine = SrmEngine(store, erp=_MinimalErp(), qms=_MinimalQms(), notifier=notifier, clock=clock)

    engine.register_partner(
        RoleLock.COLLAB_BUYER,
        partner_id="sup_a",
        partner_type=PartnerType.SUPPLIER,
        db="newnuvo",
        erp_code="S001",
        name="华立电子",
        allowed_emails=["a@sup.com"],
        notify_channels=(WECHAT_SERVICE_CHANNEL, f"{PHONE_PREFIX}13800138000"),
    )
    engine.register_partner(
        RoleLock.COLLAB_BUYER,
        partner_id="sup_b",
        partner_type=PartnerType.SUPPLIER,
        db="newnuvo",
        erp_code="S002",
        name="二厂",
        allowed_emails=["b@sup.com"],
        notify_channels=(WECHAT_SERVICE_CHANNEL,),
    )

    # Unbound openid -> audited fallback
    doc1 = engine.push_po(
        RoleLock.COLLAB_BUYER,
        db="newnuvo",
        partner_id="sup_a",
        po_no="PO202701001",
        actor="buyer1",
        idempotency_key="push-po-wc-1",
        require_ack=True,
    )
    assert len(fallback.messages) == 1

    # Without fallback, unbound/unconfigured raises loudly so SrmEngine records notify_failed.
    strict_notifier = WeChatServiceNotifier(store, client, fallback=None, clock=clock)
    with pytest.raises(WeChatApiError, match="no_bound_openid"):
        strict_notifier.notify(
            NotificationMessage(WECHAT_SERVICE_CHANNEL, "sup_a", "s", "b", doc1.doc_no, "po_pushed")
        )

    # Bind two openids (one succeeds, one fails -> partial failure audited).
    bound = bind_partner_openid(
        store, partner_id="sup_a", openid="oSupA_OK001", actor="wechat", phone="13800138000", clock=clock
    )
    bind_partner_openid(store, partner_id="sup_a", openid="oSupA_FAIL", actor="wechat", clock=clock)
    assert "oSupA_OK001" in extract_partner_openids(bound)
    assert extract_partner_phones(bound) == ("13800138000",)
    assert find_partner_by_openid(store, "oSupA_OK001") is not None

    # Cross-partner openid conflict is rejected even if target partner is disabled later.
    with pytest.raises(ValidationError, match="already bound"):
        bind_partner_openid(store, partner_id="sup_b", openid="oSupA_OK001", actor="x", clock=clock)

    notifier.notify(
        NotificationMessage(WECHAT_SERVICE_CHANNEL, "sup_a", "新订单", "请确认", doc1.doc_no, "po_pushed")
    )
    assert sent_to == ["oSupA_OK001"]

    unbound = unbind_partner_openid(store, partner_id="sup_a", openid="oSupA_OK001", actor="b", clock=clock)
    assert f"{WECHAT_OPENID_PREFIX}oSupA_OK001" not in unbound.notify_channels

    with store.read_conn() as conn:
        assert store.list_business_tables(conn) == BUSINESS_TABLES
        doc_events = [e.event_type for e in store.list_events(conn, doc1.doc_no)]
        assert "wechat_notify_fallback" in doc_events
        assert "wechat_notify_partial_failed" in doc_events


def test_keyed_otp_challenge_session_token_tz8_and_verify_file(tmp_path: Path) -> None:
    now_ts = 1_800_000_000
    tok = sign_session_token("s_key", openid="oUser_99", partner_id="sup_a", ttl_sec=300, now_ts=now_ts)
    assert verify_session_token("s_key", tok, now_ts=now_ts + 100)["partner_id"] == "sup_a"
    with pytest.raises(ValidationError, match="expired"):
        verify_session_token("s_key", tok, now_ts=now_ts + 400)
    with pytest.raises(ValidationError):
        verify_session_token("s_key", "v1.中文非ASCII.sig", now_ts=now_ts)

    chal = issue_bind_challenge(
        "s_key", openid="oUser_99", phone="13800138000", otp_code="482910", nonce="n1", now_ts=now_ts
    )
    # Keyed HMAC prevents offline SHA-256 brute-force even after base64-decoding payload.
    payload_b64 = chal.split(".")[1]
    decoded = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
    unkeyed = hashlib.sha256(b"oUser_99|13800138000|482910").hexdigest()
    assert decoded["code_mac"] != unkeyed
    assert verify_bind_challenge(
        "s_key", chal, openid="oUser_99", phone="13800138000", otp_code="482910", now_ts=now_ts + 10
    )["nonce"] == "n1"

    vdir = tmp_path / "verify"
    vdir.mkdir()
    (vdir / "MP_verify_AbC123.txt").write_text("verify-token-ok", encoding="utf-8")
    (vdir / "MP_verify_TooBig.txt").write_bytes(b"x" * 5000)
    assert resolve_verify_file(vdir, "MP_verify_AbC123.txt") == b"verify-token-ok"
    assert resolve_verify_file(vdir, "MP_verify_TooBig.txt") is None
    assert resolve_verify_file(vdir, "../secret.txt") is None

    fields, url = format_category_template_data(
        NotificationMessage(WECHAT_SERVICE_CHANNEL, "sup_a", "送货单已生成", "请打印", "SN20270102-001", "scanned"),
        public_base_url="https://srm.hzsamko.com",
        now_utc=datetime(2027, 1, 2, 1, 30, 0, tzinfo=UTC),
    )
    assert fields["time4"]["value"] == "2027-01-02 09:30"
    assert url == "https://srm.hzsamko.com/notes?doc=SN20270102-001"


def test_live_http_routes_callback_aes_and_unknown_post_no_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vdir = tmp_path / "verify"
    vdir.mkdir()
    (vdir / "MP_verify_NuVo2027.txt").write_text("nuvo-wechat-verify", encoding="utf-8")
    monkeypatch.setenv("SRM_WECHAT_TOKEN", "live_cb_tok")
    monkeypatch.setenv("SRM_WECHAT_VERIFY_DIR", str(vdir))
    monkeypatch.setenv("SRM_WECHAT_SESSION_SECRET", "live_sess_secret")
    monkeypatch.delenv("SRM_WECHAT_APP_ID", raising=False)
    monkeypatch.delenv("SRM_WECHAT_APP_SECRET", raising=False)

    server, _session, thread, base = _start_test_server(tmp_path)
    try:
        with urllib.request.urlopen(f"{base}/api/health", timeout=5) as resp:
            assert json.loads(resp.read().decode("utf-8"))["ok"] is True
        for spa_path in sorted(SPA_MENU_PATHS):
            with urllib.request.urlopen(f"{base}{spa_path}", timeout=5) as resp:
                assert resp.status == 200
        with urllib.request.urlopen(f"{base}/MP_verify_NuVo2027.txt", timeout=5) as resp:
            assert resp.read() == b"nuvo-wechat-verify"

        ts_now = str(int(time.time()))
        sig = _sign_wechat("live_cb_tok", ts_now, "abc")
        with urllib.request.urlopen(
            f"{base}/api/wechat/callback?signature={sig}&timestamp={ts_now}&nonce=abc&echostr=ECHO_OK",
            timeout=5,
        ) as resp:
            assert resp.read().decode("utf-8") == "ECHO_OK"

        # AES mode explicitly returns 501 instead of silently swallowing.
        aes_req = urllib.request.Request(
            f"{base}/api/wechat/callback?signature={sig}&timestamp={ts_now}&nonce=abc&encrypt_type=aes",
            data=b"<xml><Encrypt>abc</Encrypt></xml>",
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as aes_err:
            urllib.request.urlopen(aes_req, timeout=5)
        assert aes_err.value.code == 501

        # Unknown POST /api/wechat/* returns 404 immediately (no double-read hang).
        unk_req = urllib.request.Request(f"{base}/api/wechat/unknown", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as unk_err:
            urllib.request.urlopen(unk_req, timeout=3)
        assert unk_err.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_bind_lockout_and_restart_proof_replay_guard(tmp_path: Path) -> None:
    db_file = tmp_path / "bind_guard.sqlite3"
    store = SrmStore(db_file)
    clock = _FakeClock()
    engine = SrmEngine(store, erp=_MinimalErp(), qms=_MinimalQms(), notifier=_RecordingNotifier(), clock=clock)
    engine.register_partner(
        RoleLock.COLLAB_BUYER,
        partner_id="sup_b1",
        partner_type=PartnerType.SUPPLIER,
        db="newnuvo",
        erp_code="SB1",
        name="防重放厂",
        allowed_emails=["b1@example.com"],
        notify_channels=(WECHAT_SERVICE_CHANNEL, f"{PHONE_PREFIX}13900139000"),
    )
    cfg = WeChatConfig(session_secret="sec_bind_guard")
    bridge = WeChatHttpBridge(store=store, config=cfg, clock=clock)
    now_ts = int(clock.now_utc().timestamp())

    # 5 wrong OTP attempts permanently lock out the challenge nonce.
    chal_lock = issue_bind_challenge(
        "sec_bind_guard", openid="oLock_1", phone="13900139000", otp_code="111111", nonce="n_lock", now_ts=now_ts
    )
    for _ in range(5):
        r = bridge.handle_post(
            "/api/wechat/bind",
            {},
            json.dumps({"openid": "oLock_1", "phone": "13900139000", "otp_code": "000000", "challenge_token": chal_lock}).encode(),
        )
        assert r is not None and r.status == 400
    r_after = bridge.handle_post(
        "/api/wechat/bind",
        {},
        json.dumps({"openid": "oLock_1", "phone": "13900139000", "otp_code": "111111", "challenge_token": chal_lock}).encode(),
    )
    assert r_after is not None and r_after.status == 400
    assert "locked" in r_after.body.decode("utf-8")

    # Successful bind persists nonce in collab_events.idempotency_key -> new bridge instance rejects replay!
    chal_ok = issue_bind_challenge(
        "sec_bind_guard", openid="oBind_2", phone="13900139000", otp_code="654321", nonce="n_once", now_ts=now_ts
    )
    payload = json.dumps(
        {"openid": "oBind_2", "phone": "13900139000", "otp_code": "654321", "challenge_token": chal_ok}
    ).encode()
    r_ok = bridge.handle_post("/api/wechat/bind", {}, payload)
    assert r_ok is not None and r_ok.status == 200

    restarted_bridge = WeChatHttpBridge(store=SrmStore(db_file), config=cfg, clock=clock)
    r_replay = restarted_bridge.handle_post("/api/wechat/bind", {}, payload)
    assert r_replay is not None and r_replay.status == 400
    assert "already been used" in r_replay.body.decode("utf-8")


def test_oauth_state_csrf_and_open_redirect_protection(tmp_path: Path) -> None:
    store = SrmStore(tmp_path / "oauth_sec.sqlite3")
    clock = _FakeClock()

    def handler(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        if "/sns/oauth2/access_token" in url:
            return 200, json.dumps({"openid": "oOAuthUser_1", "scope": "snsapi_base"}).encode()
        return 404, b"{}"

    cfg = WeChatConfig(app_id="wx_o", app_secret="sec_o", session_secret="sess_o")
    client = WeChatApiClient(cfg, transport=_FakeTransport(handler), clock=clock)
    bridge = WeChatHttpBridge(store=store, config=cfg, client=client, clock=clock)

    start_resp = bridge.handle_get("/api/wechat/oauth/start", {"redirect": ["/notes"]})
    assert start_resp is not None and start_resp.status == 200
    state = json.loads(start_resp.body.decode("utf-8"))["state"]
    cookie_pair = dict(start_resp.extra_headers)["Set-Cookie"].split(";", 1)[0]

    # Missing or mismatched state cookie is rejected with 403.
    r_csrf = bridge.handle_get("/api/wechat/oauth/callback", {"code": ["c1"], "state": [state]}, {})
    assert r_csrf is not None and r_csrf.status == 403

    # Valid state cookie succeeds and strips malicious external `next` to `/orders`.
    r_ok = bridge.handle_get(
        "/api/wechat/oauth/callback",
        {"code": ["c1"], "state": [state], "next": ["https://evil.example/phish"]},
        {"Cookie": cookie_pair},
    )
    assert r_ok is not None and r_ok.status == 200
    body = json.loads(r_ok.body.decode("utf-8"))
    assert body["bound"] is False and body["next"] == "/orders"

    # Missing session_secret fails closed with 503 instead of empty token.
    no_sec_bridge = WeChatHttpBridge(
        store=store, config=WeChatConfig(app_id="wx_o", app_secret="sec_o"), client=client, clock=clock
    )
    r_503 = no_sec_bridge.handle_get("/api/wechat/oauth/callback", {"code": ["c1"]}, {})
    assert r_503 is not None and r_503.status == 503
