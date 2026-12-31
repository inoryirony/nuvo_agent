"""Unit tests for the shared pure-stdlib `adapters._dingtalk` helper."""

from __future__ import annotations

import http.client
import io
import json
import urllib.error
import urllib.request
from typing import Any

import pytest

from adapters import _dingtalk as dt
from adapters._tool_compat import NoRedirectHandler


class _FakeResp:
    def __init__(self, body: str | bytes) -> None:
        self._raw = body.encode("utf-8") if isinstance(body, str) else body

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _install_fake_opener(
    monkeypatch: pytest.MonkeyPatch,
    handler,
) -> list[tuple[Any, ...]]:
    seen_handlers: list[tuple[Any, ...]] = []

    def _fake_build_opener(*handlers: Any) -> Any:
        seen_handlers.append(handlers)

        class _Opener:
            def open(self, req: urllib.request.Request, timeout: float = 20.0) -> _FakeResp:
                return handler(req, timeout=timeout)

        return _Opener()

    monkeypatch.setattr(urllib.request, "build_opener", _fake_build_opener)
    return seen_handlers


@pytest.fixture(autouse=True)
def _clean_cache() -> None:
    dt.clear_token_cache()


def test_redact_dingtalk_text_masks_query_and_json_secrets() -> None:
    raw = (
        'HTTP 400 https://oapi.dingtalk.com/media/upload?access_token=TOK_SECRET&appsecret=QS_AS&corpsecret=QS_CS&secret=QS_S&type=file '
        '{"accessToken":"AT_1","refreshToken":"RT_1","appSecret":"SEC_2","client_secret":"CS_3","corpSecret":"CORP_4",'
        '"x-acs-dingtalk-access-token":"HDR_5","note":"keep_me"} '
        "{'accessToken': 'DICT_AT', 'appSecret': 'DICT_SEC', 'plain': 'hello'}"
    )
    redacted = dt.redact_dingtalk_text(raw)
    for leaked in ("TOK_SECRET", "QS_AS", "QS_CS", "QS_S", "AT_1", "RT_1", "SEC_2", "CS_3", "CORP_4", "HDR_5", "DICT_AT", "DICT_SEC"):
        assert leaked not in redacted
    assert "access_token=***" in redacted
    assert "appsecret=***" in redacted
    assert "corpsecret=***" in redacted
    assert "secret=***" in redacted
    assert '"accessToken":"<REDACTED>"' in redacted
    assert '"refreshToken":"<REDACTED>"' in redacted
    assert '"corpSecret":"<REDACTED>"' in redacted
    assert '"x-acs-dingtalk-access-token":"<REDACTED>"' in redacted
    assert "'accessToken': '<REDACTED>'" in redacted
    assert "'appSecret': '<REDACTED>'" in redacted
    assert '"note":"keep_me"' in redacted
    assert "'plain': 'hello'" in redacted
    assert len(dt.redact_dingtalk_text("a" * 300, limit=50)) == 50


def test_token_cache_hit_expiry_and_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    calls = [0]
    monkeypatch.setattr(dt.time, "monotonic", lambda: now[0])

    def _handler(req: urllib.request.Request, timeout: float) -> _FakeResp:
        calls[0] += 1
        assert req.full_url == dt.DINGTALK_TOKEN_URL
        assert timeout == 12.0
        body = json.loads((req.data or b"{}").decode("utf-8"))
        assert body["appKey"] == "cid-1"
        return _FakeResp(json.dumps({"accessToken": f"tok-{calls[0]}", "expireIn": 300}))

    seen = _install_fake_opener(monkeypatch, _handler)
    assert dt.get_access_token("cid-1", "sec-1", timeout_s=12.0) == "tok-1"
    assert isinstance(seen[0][0], NoRedirectHandler)

    # Cached before expiry margin (300 - 120 = 180s)
    now[0] = 1179.0
    assert dt.get_access_token("cid-1", "sec-1", timeout_s=12.0) == "tok-1"
    assert calls[0] == 1

    # Different client_secret for same client_id does not collide in cache
    assert dt.get_access_token("cid-1", "sec-2", timeout_s=12.0) == "tok-2"
    assert calls[0] == 2
    assert dt.get_access_token("cid-1", "sec-1", timeout_s=12.0) == "tok-1"
    assert calls[0] == 2

    # Bypass cache forces live fetch
    assert dt.get_access_token("cid-1", "sec-1", use_cache=False, timeout_s=12.0) == "tok-3"
    assert calls[0] == 3

    # Expired after margin refreshes cached entry
    now[0] = 1180.0
    assert dt.get_access_token("cid-1", "sec-1", timeout_s=12.0) == "tok-4"
    assert calls[0] == 4


def test_token_nonpositive_or_bool_expire_in_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = [0]
    responses = iter([
        {"accessToken": "tok-zero", "expireIn": 0},
        {"accessToken": "tok-bool", "expireIn": False},
        {"accessToken": "tok-after", "expireIn": 300},
    ])

    def _handler(req: urllib.request.Request, timeout: float) -> _FakeResp:
        calls[0] += 1
        return _FakeResp(json.dumps(next(responses)))

    _install_fake_opener(monkeypatch, _handler)
    assert dt.get_access_token("cid-e", "sec-e") == "tok-zero"
    assert dt.get_access_token("cid-e", "sec-e") == "tok-bool"
    assert dt.get_access_token("cid-e", "sec-e") == "tok-after"
    assert dt.get_access_token("cid-e", "sec-e") == "tok-after"
    assert calls[0] == 3


def test_token_missing_credentials_and_missing_field(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(dt.DingTalkError) as exc_cred:
        dt.get_access_token("", "sec")
    assert exc_cred.value.code == "DINGTALK_CREDENTIALS_MISSING"

    _install_fake_opener(monkeypatch, lambda req, timeout: _FakeResp(json.dumps({"expireIn": "bad"})))
    with pytest.raises(dt.DingTalkError) as exc_tok:
        dt.get_access_token("cid", "sec")
    assert exc_tok.value.code == "DINGTALK_API_FAILED"


def test_http_json_errors_bad_json_timeout_and_errcode(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="either body or raw_body"):
        dt.http_json("POST", dt.DINGTALK_TOKEN_URL, body={}, raw_body=b"{}")

    # HTTP error preserves status and redacts secrets in error body
    def _http_err(req: urllib.request.Request, timeout: float) -> _FakeResp:
        raise urllib.error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"accessToken":"LEAKED","message":"bad token"}'),
        )

    _install_fake_opener(monkeypatch, _http_err)
    with pytest.raises(dt.DingTalkError) as exc_http:
        dt.http_json("GET", dt.DINGTALK_API_BASE + "/test")
    assert exc_http.value.code == "DINGTALK_API_FAILED"
    assert exc_http.value.status == 401
    assert "LEAKED" not in exc_http.value.message
    assert "<REDACTED>" in exc_http.value.message

    # Timeout error
    def _timeout_err(req: urllib.request.Request, timeout: float) -> _FakeResp:
        raise TimeoutError("timed out")

    _install_fake_opener(monkeypatch, _timeout_err)
    with pytest.raises(dt.DingTalkError) as exc_timeout:
        dt.http_json("GET", dt.DINGTALK_API_BASE + "/test", timeout_s=1.0)
    assert exc_timeout.value.code == "DINGTALK_API_FAILED"
    assert "timed out" in exc_timeout.value.message

    # Bad JSON and non-dict root
    _install_fake_opener(monkeypatch, lambda req, timeout: _FakeResp("{not-json"))
    with pytest.raises(dt.DingTalkError) as exc_bad:
        dt.http_json("GET", dt.DINGTALK_API_BASE + "/test")
    assert exc_bad.value.code == "DINGTALK_API_BAD_JSON"

    _install_fake_opener(monkeypatch, lambda req, timeout: _FakeResp("[1, 2, 3]"))
    with pytest.raises(dt.DingTalkError) as exc_list:
        dt.http_json("GET", dt.DINGTALK_API_BASE + "/test")
    assert exc_list.value.code == "DINGTALK_API_BAD_JSON"

    # errcode checking behavior
    _install_fake_opener(
        monkeypatch,
        lambda req, timeout: _FakeResp(json.dumps({"errcode": 40014, "errmsg": "invalid access_token=RAW_TOK"})),
    )
    assert dt.http_json("GET", dt.DINGTALK_API_BASE + "/test")["errcode"] == 40014
    with pytest.raises(dt.DingTalkError) as exc_ec:
        dt.http_json("GET", dt.DINGTALK_API_BASE + "/test", check_errcode=True)
    assert exc_ec.value.code == "DINGTALK_API_ERRCODE"
    assert "RAW_TOK" not in exc_ec.value.message

    _install_fake_opener(
        monkeypatch,
        lambda req, timeout: _FakeResp(json.dumps({"errcode": 0, "media_id": "@m1"})),
    )
    assert dt.http_json("GET", dt.DINGTALK_API_BASE + "/test", check_errcode=True)["media_id"] == "@m1"

    _install_fake_opener(
        monkeypatch,
        lambda req, timeout: _FakeResp(json.dumps({"errcode": True, "errmsg": "bad bool"})),
    )
    with pytest.raises(dt.DingTalkError) as exc_bool:
        dt.http_json("GET", dt.DINGTALK_API_BASE + "/test", check_errcode=True)
    assert exc_bool.value.code == "DINGTALK_API_ERRCODE"

    assert dt._is_nonzero_errcode(0.5) is True
    assert dt._is_nonzero_errcode(0.0) is False

    # http.client transport errors are wrapped as DingTalkError
    for exc_obj in (http.client.IncompleteRead(b"partial"), http.client.BadStatusLine("BAD")):
        def _hc_err(req: urllib.request.Request, timeout: float, _e: Exception = exc_obj) -> _FakeResp:
            raise _e

        _install_fake_opener(monkeypatch, _hc_err)
        with pytest.raises(dt.DingTalkError) as exc_hc:
            dt.http_json("GET", dt.DINGTALK_API_BASE + "/test")
        assert exc_hc.value.code == "DINGTALK_API_FAILED"


def test_send_robot_dm_payload_and_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _handler(req: urllib.request.Request, timeout: float) -> _FakeResp:
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        captured["body"] = json.loads((req.data or b"{}").decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeResp(json.dumps({"processQueryKey": "pqk-1"}))

    _install_fake_opener(monkeypatch, _handler)
    resp = dt.send_robot_dm(
        "tok-abc",
        "robot-1",
        ["u1", "u2"],
        "sampleText",
        {"content": "你好"},
        timeout_s=9.0,
    )
    assert resp == {"processQueryKey": "pqk-1"}
    assert captured["url"] == dt.DINGTALK_ROBOT_DM_URL
    assert captured["headers"]["X-acs-dingtalk-access-token"] == "tok-abc"
    assert captured["headers"]["Content-type"] == "application/json; charset=utf-8"
    assert captured["body"]["robotCode"] == "robot-1"
    assert captured["body"]["userIds"] == ["u1", "u2"]
    assert captured["body"]["msgKey"] == "sampleText"
    assert json.loads(captured["body"]["msgParam"]) == {"content": "你好"}
    assert captured["timeout"] == 9.0


def test_send_robot_group_payload_headers_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _handler(req: urllib.request.Request, timeout: float) -> _FakeResp:
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        captured["body"] = json.loads((req.data or b"{}").decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeResp(json.dumps({"processQueryKey": "pqk-grp-1"}))

    seen = _install_fake_opener(monkeypatch, _handler)
    resp = dt.send_robot_group(
        "tok-grp",
        "robot-grp",
        "cidOpenGroup==",
        "sampleMarkdown",
        {"title": "标题", "text": "正文"},
        timeout_s=7.5,
    )
    assert resp == {"processQueryKey": "pqk-grp-1"}
    assert isinstance(seen[0][0], NoRedirectHandler)
    assert captured["url"] == dt.DINGTALK_ROBOT_GROUP_URL
    assert captured["headers"]["X-acs-dingtalk-access-token"] == "tok-grp"
    assert captured["headers"]["Content-type"] == "application/json; charset=utf-8"
    assert captured["body"]["robotCode"] == "robot-grp"
    assert captured["body"]["openConversationId"] == "cidOpenGroup=="
    assert "userIds" not in captured["body"]
    assert captured["body"]["msgKey"] == "sampleMarkdown"
    assert json.loads(captured["body"]["msgParam"]) == {"title": "标题", "text": "正文"}
    assert captured["timeout"] == 7.5

    def _err_handler(req: urllib.request.Request, timeout: float) -> _FakeResp:
        raise urllib.error.HTTPError(
            req.full_url,
            403,
            "Forbidden",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"accessToken":"GRP_SECRET","message":"denied"}'),
        )

    _install_fake_opener(monkeypatch, _err_handler)
    with pytest.raises(dt.DingTalkError) as exc_info:
        dt.send_robot_group("tok-grp", "robot-grp", "cidOpenGroup==", "sampleMarkdown", {"title": "t", "text": "x"})
    assert exc_info.value.status == 403
    assert "GRP_SECRET" not in exc_info.value.message
    assert "<REDACTED>" in exc_info.value.message
