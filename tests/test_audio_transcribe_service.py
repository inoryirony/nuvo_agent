"""Unit tests for `adapters/media/audio_transcribe_service.py` (:8826 auto-auth & isolation)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import http.server
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from adapters.media import audio_transcribe_service as svc

try:
    from packages.meeting import web_ingest as _web_ingest
except ImportError:  # pragma: no cover - `--no-pulsar` standalone mode
    _web_ingest = None


def _start_mock_asr_server(handler_cls: type[http.server.BaseHTTPRequestHandler]) -> tuple[http.server.ThreadingHTTPServer, threading.Thread, str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, thread, f"http://127.0.0.1:{port}"


def _verify_scope_token_stdlib(signing_key: str, token: str) -> dict[str, Any]:
    parts = token.split(".")
    assert len(parts) == 2
    payload_b64, sig = parts
    expected_sig = hmac.new(
        signing_key.encode("utf-8"),
        f"local-asr-scope:{payload_b64}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    assert hmac.compare_digest(sig, expected_sig)
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))


def _clear_asr_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "PULSAR_LOCAL_ASR_URL",
        "PULSAR_LOCAL_ASR_KEY",
        "LOCAL_ASR_KEY",
        "PULSAR_LOCAL_ASR_TOKEN",
        "LOCAL_ASR_TOKEN",
        "PULSAR_MEETING_SIGNING_KEY",
        "PULSAR_MEETING_STATE_DIR",
    ):
        monkeypatch.delenv(key, raising=False)


def test_owner_auto_auth_from_state_dir_key_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_asr_env(monkeypatch)
    state_dir = tmp_path / "erp-pilot"
    state_dir.mkdir()
    signing_key = "test-meeting-signing-key-owner-001"
    (state_dir / ".meeting_signing_key").write_text(f"{signing_key}\n", encoding="utf-8")

    audio = tmp_path / "sample.ogg"
    audio.write_bytes(b"OggS")
    seen_headers: list[dict[str, str]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            raw = json.dumps({"ok": True, "text": "转写成功"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, thread, base_url = _start_mock_asr_server(_Handler)
    try:
        monkeypatch.setenv("PULSAR_LOCAL_ASR_URL", f"{base_url}/api/local/transcribe")
        monkeypatch.setenv("PULSAR_MEETING_STATE_DIR", str(state_dir))

        res = svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner", "contact_id": "boss"},
                "arguments": {"path": str(audio)},
            }
        )
        assert res == {"ok": True, "text": "转写成功"}
        sent_key = seen_headers[-1]["x-local-transcribe-key"]
        expected_stdlib = hmac.new(
            signing_key.encode("utf-8"), b"local-transcribe", hashlib.sha256
        ).hexdigest()
        assert sent_key == expected_stdlib
        if _web_ingest is not None:
            assert sent_key == _web_ingest.local_transcribe_key_for(signing_key)

        # PULSAR_MEETING_SIGNING_KEY overrides state_dir key file.
        env_key = "test-meeting-signing-key-env-override-002"
        monkeypatch.setenv("PULSAR_MEETING_SIGNING_KEY", env_key)
        res2 = svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner"},
                "arguments": {"path": str(audio)},
            }
        )
        assert res2["ok"] is True
        expected_env = hmac.new(
            env_key.encode("utf-8"), b"local-transcribe", hashlib.sha256
        ).hexdigest()
        assert seen_headers[-1]["x-local-transcribe-key"] == expected_env
        if _web_ingest is not None:
            assert seen_headers[-1]["x-local-transcribe-key"] == _web_ingest.local_transcribe_key_for(env_key)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_non_owner_auto_mints_120s_scope_token_verified_by_web_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_asr_env(monkeypatch)
    signing_key = "test-meeting-signing-key-scope-003"
    lane_dir = tmp_path / "lanes" / "colleague_1"
    inbox = lane_dir / "inbox"
    inbox.mkdir(parents=True)
    audio = inbox / "voice.ogg"
    audio.write_bytes(b"OggS")

    seen_headers: list[dict[str, str]] = []
    seen_bodies: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            seen_bodies.append(body)
            raw = json.dumps({"ok": True, "text": "同事语音"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, thread, base_url = _start_mock_asr_server(_Handler)
    try:
        monkeypatch.setenv("PULSAR_LOCAL_ASR_URL", f"{base_url}/api/local/transcribe")
        monkeypatch.setenv("PULSAR_MEETING_SIGNING_KEY", signing_key)

        before_ms = int(time.time() * 1000)
        res = svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {
                    "principal": "colleague",
                    "channel": "dws",
                    "contact_id": "staff_42",
                    "lane_dir": str(lane_dir),
                },
                "arguments": {"path": str(audio)},
            }
        )
        after_ms = int(time.time() * 1000)

        assert res == {"ok": True, "text": "同事语音"}
        token = seen_headers[-1]["x-local-transcribe-scope"]
        assert "x-local-transcribe-key" not in seen_headers[-1]
        assert seen_bodies[-1]["caller_id"] == "dws:staff_42"
        assert seen_bodies[-1]["lane_dir"] == str(lane_dir.resolve())

        claims = _verify_scope_token_stdlib(signing_key, token)
        assert claims["caller_id"] == "dws:staff_42"
        assert claims["lane_dir"] == str(lane_dir.resolve())
        assert before_ms + 115_000 <= int(claims["exp_ms"]) <= after_ms + 125_000

        if _web_ingest is not None:
            verified = _web_ingest.verify_local_asr_scope_token(signing_key, token)
            assert verified is not None
            assert verified["caller_id"] == "dws:staff_42"
            assert verified["lane_dir"] == str(lane_dir.resolve())
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


@pytest.mark.skipif(_web_ingest is None, reason="requires pulsar packages.meeting.web_ingest")
def test_stdlib_fallback_crypto_byte_identical_with_web_ingest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _web_ingest is not None
    signing_key = "parity-signing-key-2027"
    monkeypatch.setattr(svc, "_try_import_web_ingest", lambda: None)

    derived = svc._derive_local_transcribe_key(signing_key)
    assert derived == _web_ingest.local_transcribe_key_for(signing_key)

    token = svc._mint_scope_token(
        signing_key,
        lane_dir="/tmp/nuvo/lane_parity",
        caller_id="dws:u_parity",
        ttl_sec=120,
    )
    verified = _web_ingest.verify_local_asr_scope_token(signing_key, token)
    assert verified is not None
    assert verified["lane_dir"] == "/tmp/nuvo/lane_parity"
    assert verified["caller_id"] == "dws:u_parity"


def test_explicit_key_and_token_take_precedence_over_auto_signing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_asr_env(monkeypatch)
    lane_dir = tmp_path / "lane_compat"
    lane_dir.mkdir()
    audio = lane_dir / "voice.ogg"
    audio.write_bytes(b"OggS")

    seen_headers: list[dict[str, str]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            raw = json.dumps({"ok": True, "text": "compat"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, thread, base_url = _start_mock_asr_server(_Handler)
    try:
        monkeypatch.setenv("PULSAR_LOCAL_ASR_URL", f"{base_url}/api/local/transcribe")
        monkeypatch.setenv("PULSAR_MEETING_SIGNING_KEY", "unused-signing-key")

        # Owner explicit caller key overrides signing key.
        res_owner = svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner", "local_asr_key": "explicit-owner-key"},
                "arguments": {"path": str(audio)},
            }
        )
        assert res_owner["ok"] is True
        assert seen_headers[-1]["x-local-transcribe-key"] == "explicit-owner-key"

        # Non-owner explicit caller token overrides signing key.
        res_staff = svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {
                    "principal": "colleague",
                    "contact_id": "u9",
                    "lane_dir": str(lane_dir),
                    "local_asr_token": "explicit-scope-token",
                },
                "arguments": {"path": str(audio)},
            }
        )
        assert res_staff["ok"] is True
        assert seen_headers[-1]["x-local-transcribe-scope"] == "explicit-scope-token"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_fail_closed_on_missing_lane_dir_and_missing_key_file_never_creates_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_asr_env(monkeypatch)
    empty_state = tmp_path / "empty-pilot-state"
    empty_state.mkdir()
    lane_dir = tmp_path / "lane_ok"
    lane_dir.mkdir()
    audio = lane_dir / "voice.ogg"
    audio.write_bytes(b"OggS")

    # 1. Non-owner missing lane_dir fails closed even when signing key is configured.
    monkeypatch.setenv("PULSAR_MEETING_SIGNING_KEY", "some-signing-key")
    with pytest.raises(svc.AdapterError) as exc_lane:
        svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "colleague", "contact_id": "u2", "channel": "dws"},
                "arguments": {"path": str(audio)},
            }
        )
    assert exc_lane.value.code == "MISSING_LANE_DIR"

    # 2. Missing .meeting_signing_key file fails closed with CONFIG_ERROR and NEVER creates the file.
    monkeypatch.delenv("PULSAR_MEETING_SIGNING_KEY", raising=False)
    monkeypatch.setenv("PULSAR_MEETING_STATE_DIR", str(empty_state))
    with pytest.raises(svc.AdapterError) as exc_owner:
        svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner"},
                "arguments": {"path": str(audio)},
            }
        )
    assert exc_owner.value.code == "CONFIG_ERROR"
    assert not (empty_state / ".meeting_signing_key").exists()

    with pytest.raises(svc.AdapterError) as exc_staff:
        svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "colleague", "contact_id": "u2", "lane_dir": str(lane_dir)},
                "arguments": {"path": str(audio)},
            }
        )
    assert exc_staff.value.code == "CONFIG_ERROR"
    assert not (empty_state / ".meeting_signing_key").exists()

    # 3. Empty .meeting_signing_key file also fails closed with CONFIG_ERROR.
    (empty_state / ".meeting_signing_key").write_text("   \n", encoding="utf-8")
    with pytest.raises(svc.AdapterError) as exc_empty:
        svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner"},
                "arguments": {"path": str(audio)},
            }
        )
    assert exc_empty.value.code == "CONFIG_ERROR"

    # 4. Neither env var set -> CONFIG_ERROR.
    monkeypatch.delenv("PULSAR_MEETING_STATE_DIR", raising=False)
    with pytest.raises(svc.AdapterError) as exc_unconf:
        svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner"},
                "arguments": {"path": str(audio)},
            }
        )
    assert exc_unconf.value.code == "CONFIG_ERROR"


def test_auto_derived_secrets_never_leak_in_error_responses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_asr_env(monkeypatch)
    signing_key = "ultra-secret-signing-key-do-not-leak"
    lane_dir = tmp_path / "lane_sec"
    lane_dir.mkdir()
    audio = lane_dir / "voice.ogg"
    audio.write_bytes(b"OggS")

    seen_scopes: list[str] = []

    class _EchoLeakHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            hdr_key = self.headers.get("X-Local-Transcribe-Key") or ""
            hdr_scope = self.headers.get("X-Local-Transcribe-Scope") or ""
            if hdr_scope:
                seen_scopes.append(hdr_scope)
            raw = f"unauthorized key={hdr_key} scope={hdr_scope} raw={signing_key}".encode()
            self.send_response(401)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, thread, base_url = _start_mock_asr_server(_EchoLeakHandler)
    try:
        monkeypatch.setenv("PULSAR_LOCAL_ASR_URL", f"{base_url}/api/local/transcribe")
        monkeypatch.setenv("PULSAR_MEETING_SIGNING_KEY", signing_key)

        derived_owner_key = svc._derive_local_transcribe_key(signing_key)
        res_owner = svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "owner"},
                "arguments": {"path": str(audio)},
            }
        )
        dumped_owner = json.dumps(res_owner, ensure_ascii=False)
        assert signing_key not in dumped_owner
        assert derived_owner_key not in dumped_owner
        assert "<redacted>" in dumped_owner

        res_staff = svc.handle_request(
            {
                "action": "audio_transcribe",
                "caller": {"principal": "colleague", "contact_id": "u5", "lane_dir": str(lane_dir)},
                "arguments": {"path": str(audio)},
            }
        )
        dumped_staff = json.dumps(res_staff, ensure_ascii=False)
        assert signing_key not in dumped_staff
        assert seen_scopes and seen_scopes[-1]
        assert seen_scopes[-1] not in dumped_staff
        assert "<redacted>" in dumped_staff
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_is_owner_accepts_roles_owner_and_http_exception_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_asr_env(monkeypatch)
    assert svc._is_owner({"principal": "colleague", "roles": ["Owner", "admin"]}) is True
    assert svc._is_owner({"principal": "colleague", "roles": ["staff"]}) is False

    signing_key = "http-exc-signing-secret-007"
    derived_key = svc._derive_local_transcribe_key(signing_key)
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"OggS")

    class _BoomOpener:
        def open(self, *_args: Any, **_kwargs: Any) -> Any:
            raise http.client.RemoteDisconnected(
                f"remote closed key={derived_key} raw={signing_key}"
            )

    monkeypatch.setenv("PULSAR_LOCAL_ASR_URL", "http://127.0.0.1:8826/api/local/transcribe")
    monkeypatch.setenv("PULSAR_MEETING_SIGNING_KEY", signing_key)
    monkeypatch.setattr(svc.urllib.request, "build_opener", lambda *_a, **_kw: _BoomOpener())

    res = svc.handle_request(
        {
            "action": "audio_transcribe",
            "caller": {"principal": "colleague", "roles": ["owner"]},
            "arguments": {"path": str(audio)},
        }
    )
    assert res["ok"] is False
    assert "local_asr_unreachable" in res["error"]
    assert signing_key not in res["error"]
    assert derived_key not in res["error"]
    assert "<redacted>" in res["error"]
