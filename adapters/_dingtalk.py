"""Thin pure-stdlib DingTalk OpenAPI helper shared by nuvo_agent adapters & ops scripts.

Zero third-party runtime dependencies and redirect-blocked by default so
credentials in headers or query strings never leave the DingTalk origin.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any

from adapters._tool_compat import NoRedirectHandler

DINGTALK_API_BASE = "https://api.dingtalk.com"
DINGTALK_OAPI_BASE = "https://oapi.dingtalk.com"
DINGTALK_TOKEN_URL = f"{DINGTALK_API_BASE}/v1.0/oauth2/accessToken"
DINGTALK_MEDIA_UPLOAD_URL = f"{DINGTALK_OAPI_BASE}/media/upload"
DINGTALK_ROBOT_DM_URL = f"{DINGTALK_API_BASE}/v1.0/robot/oToMessages/batchSend"
DINGTALK_ROBOT_GROUP_URL = f"{DINGTALK_API_BASE}/v1.0/robot/groupMessages/send"

_TOKEN_QS_RE = re.compile(
    r"(?<![A-Za-z0-9_])((?:access_token|appsecret|corpsecret|secret)=)[^&\s\"']+",
    re.IGNORECASE,
)
_SECRET_JSON_RE = re.compile(
    r"""(['"](?:access_?token|refresh_?token|app_?secret|client_?secret|corp_?secret|x-acs-dingtalk-access-token|token|secret)['"]\s*:\s*)(['"])(?:\\.|(?!\2)[^\\])*\2""",
    re.IGNORECASE,
)

_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}


class DingTalkError(RuntimeError):
    """Structured error raised by DingTalk OpenAPI calls."""

    def __init__(self, code: str, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def redact_dingtalk_text(text: Any, *, limit: int | None = None) -> str:
    """Redact query secrets and single/double-quoted JSON/dict secret fields."""
    cleaned = _TOKEN_QS_RE.sub(r"\1***", str(text or ""))
    cleaned = _SECRET_JSON_RE.sub(r"\1\2<REDACTED>\2", cleaned)
    return cleaned[:limit] if limit is not None else cleaned


def clear_token_cache() -> None:
    """Drop all cached in-process DingTalk access tokens."""
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE.clear()


def _is_nonzero_errcode(value: Any) -> bool:
    if value is None or value == "":
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, float):
        return value != 0.0
    try:
        return int(value) != 0
    except (TypeError, ValueError):
        try:
            return float(value) != 0.0
        except (TypeError, ValueError):
            return True


def http_json(
    method: str,
    url: str,
    *,
    body: Mapping[str, Any] | None = None,
    raw_body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout_s: float = 20.0,
    check_errcode: bool = False,
    error_body_limit: int = 240,
) -> dict[str, Any]:
    """Perform a redirect-blocked HTTP request and return the decoded JSON object."""
    if body is not None and raw_body is not None:
        raise ValueError("pass either body or raw_body, not both")
    req_headers: dict[str, str] = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data_bytes: bytes | None = raw_body
    if body is not None:
        data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    opener = urllib.request.build_opener(NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = redact_dingtalk_text(
                exc.read().decode("utf-8", errors="replace"),
                limit=error_body_limit,
            )
        except OSError:
            pass
        raise DingTalkError(
            "DINGTALK_API_FAILED",
            f"钉钉 OpenAPI 请求失败（HTTP {exc.code}）：{err_body or exc.reason}",
            status=exc.code,
        ) from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise DingTalkError(
            "DINGTALK_API_FAILED",
            redact_dingtalk_text(f"钉钉 OpenAPI 连接失败：{exc}"),
        ) from exc
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise DingTalkError(
            "DINGTALK_API_BAD_JSON",
            redact_dingtalk_text(f"钉钉 OpenAPI 返回异常 JSON：{exc}"),
        ) from exc
    if not isinstance(parsed, dict):
        raise DingTalkError("DINGTALK_API_BAD_JSON", "钉钉 OpenAPI 返回非对象结构。")
    if check_errcode and _is_nonzero_errcode(parsed.get("errcode")):
        errmsg = redact_dingtalk_text(
            parsed.get("errmsg") or parsed.get("message") or "",
            limit=error_body_limit,
        )
        raise DingTalkError(
            "DINGTALK_API_ERRCODE",
            f"钉钉 OpenAPI 返回错误（errcode={parsed.get('errcode')}）：{errmsg}",
        )
    return parsed


def get_access_token(
    client_id: str,
    client_secret: str,
    *,
    use_cache: bool = True,
    timeout_s: float = 15.0,
    error_body_limit: int = 240,
) -> str:
    """Fetch a DingTalk v1.0 enterprise app accessToken (with optional in-memory cache)."""
    cid = (client_id or "").strip()
    csec = (client_secret or "").strip()
    if not cid or not csec:
        raise DingTalkError(
            "DINGTALK_CREDENTIALS_MISSING",
            "缺少 DWS_CLIENT_ID / DWS_CLIENT_SECRET，无法调用钉钉接口。",
        )
    cache_key = (cid, hashlib.sha256(csec.encode("utf-8")).hexdigest())
    now = time.monotonic()
    if use_cache:
        with _TOKEN_CACHE_LOCK:
            cached = _TOKEN_CACHE.get(cache_key)
            if cached is not None and cached[1] > now:
                return cached[0]
    payload = http_json(
        "POST",
        DINGTALK_TOKEN_URL,
        body={"appKey": cid, "appSecret": csec},
        timeout_s=timeout_s,
        error_body_limit=error_body_limit,
    )
    tok = str(payload.get("accessToken") or "").strip()
    if not tok:
        raise DingTalkError(
            "DINGTALK_API_FAILED",
            redact_dingtalk_text(f"钉钉未返回有效的 accessToken：{payload}", limit=error_body_limit),
        )
    raw_expire = payload.get("expireIn")
    cache_ttl: float | None
    if raw_expire is None or raw_expire == "":
        cache_ttl = float(max(60, 7200 - 120))
    elif isinstance(raw_expire, bool):
        cache_ttl = None
    else:
        try:
            expire_in = int(raw_expire)
        except (TypeError, ValueError):
            cache_ttl = None
        else:
            cache_ttl = float(max(60, expire_in - 120)) if expire_in > 0 else None
    if use_cache and cache_ttl is not None:
        with _TOKEN_CACHE_LOCK:
            _TOKEN_CACHE[cache_key] = (tok, now + cache_ttl)
    return tok


def send_robot_dm(
    token: str,
    robot_code: str,
    user_ids: Sequence[str],
    msg_key: str,
    msg_param: Mapping[str, Any],
    *,
    timeout_s: float = 15.0,
    error_body_limit: int = 240,
) -> dict[str, Any]:
    """Send a DingTalk robot DM via `/v1.0/robot/oToMessages/batchSend`."""
    return http_json(
        "POST",
        DINGTALK_ROBOT_DM_URL,
        headers={"x-acs-dingtalk-access-token": token},
        body={
            "robotCode": robot_code,
            "userIds": list(user_ids),
            "msgKey": msg_key,
            "msgParam": json.dumps(dict(msg_param), ensure_ascii=False),
        },
        timeout_s=timeout_s,
        error_body_limit=error_body_limit,
    )


def send_robot_group(
    token: str,
    robot_code: str,
    open_conversation_id: str,
    msg_key: str,
    msg_param: Mapping[str, Any],
    *,
    timeout_s: float = 15.0,
    error_body_limit: int = 240,
) -> dict[str, Any]:
    """Send a DingTalk robot group message via `/v1.0/robot/groupMessages/send`."""
    return http_json(
        "POST",
        DINGTALK_ROBOT_GROUP_URL,
        headers={"x-acs-dingtalk-access-token": token},
        body={
            "robotCode": robot_code,
            "openConversationId": open_conversation_id,
            "msgKey": msg_key,
            "msgParam": json.dumps(dict(msg_param), ensure_ascii=False),
        },
        timeout_s=timeout_s,
        error_body_limit=error_body_limit,
    )


__all__ = [
    "DINGTALK_API_BASE",
    "DINGTALK_MEDIA_UPLOAD_URL",
    "DINGTALK_OAPI_BASE",
    "DINGTALK_ROBOT_DM_URL",
    "DINGTALK_ROBOT_GROUP_URL",
    "DINGTALK_TOKEN_URL",
    "DingTalkError",
    "clear_token_cache",
    "get_access_token",
    "http_json",
    "redact_dingtalk_text",
    "send_robot_dm",
    "send_robot_group",
]
