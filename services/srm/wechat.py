"""Pure-stdlib WeChat Service Account backend adapter for SRM collaboration.

Preserves all `services/srm` invariants:
- Zero third-party runtime dependencies (Python 3.11+ stdlib only).
- Strictly zero additional SQLite tables (reuses `partners.notify_channels_json`
  and append-only `collab_events` audit stream with `idempotency_key`).
- Safe secret handling (never leaks `app_secret`, `token`, `session_secret`,
  `access_token`, or proxy credentials in `repr`, status responses, or errors).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import secrets
import sqlite3
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from xml.sax.saxutils import escape as xml_escape

from .store import SrmStore, canonical_json
from .types import (
    Clock,
    NotificationMessage,
    Notifier,
    PartnerRecord,
    PartnerStatus,
    SrmError,
    UtcClock,
    ValidationError,
    require_non_empty,
)

WECHAT_SERVICE_CHANNEL = "wechat_service"
WECHAT_OPENID_PREFIX = "wechat_openid:"
PHONE_PREFIX = "phone:"

SPA_MENU_PATHS: frozenset[str] = frozenset({"/orders", "/applications", "/notes", "/history"})
DEFAULT_PUBLIC_BASE_URL = "https://srm.hzsamko.com"
DEFAULT_API_BASE = "https://api.weixin.qq.com"
DEFAULT_OPEN_BASE = "https://open.weixin.qq.com"
DEFAULT_TEMPLATE_FIELDS: tuple[str, str, str, str] = (
    "thing1",
    "character_string2",
    "thing3",
    "time4",
)
DEFAULT_WELCOME_REPLY = (
    "欢迎关注罗孚供应链协同。请点击下方「供应商协同」菜单，"
    "使用采购部预留手机号完成绑定后即可查看订单、提交送货申请与下载电子送货单。"
)

_VERIFY_FILE_RE = re.compile(r"^MP_verify_[A-Za-z0-9]{1,64}\.txt$")
_OPENID_RE = re.compile(r"^[A-Za-z0-9_-]{6,128}$")
_PHONE_DIGITS_RE = re.compile(r"^\d{7,20}$")
_ASCII_CODE_RE = re.compile(r"[^A-Za-z0-9._-]")
_MAX_XML_BYTES = 65_536
_MAX_VERIFY_FILE_BYTES = 4_096
_MAX_HTTP_RESP_BYTES = 1_048_576
_MAX_BIND_FAILURES = 5
_CALLBACK_TIMESTAMP_WINDOW_SEC = 300
_OAUTH_STATE_COOKIE = "srm_wc_state"
_TOKEN_EXPIRED_ERRCODES = frozenset({40001, 40014, 42001})
_TOKEN_REFRESH_MARGIN_SEC = 300
_LOCAL_HTTP_HOSTS = frozenset({"127.0.0.1", "localhost"})
_EVENT_TO_ROUTE: dict[str, str] = {
    "po_pushed": "/orders",
    "po_ack_pending_buyer": "/orders",
    "pending_approval": "/applications",
    "doc_approved": "/applications",
    "doc_rejected": "/applications",
    "delivery_note_ready": "/notes",
    "scanned": "/notes",
    "iqc_result": "/notes",
    "reconcile_notice": "/history",
}


class WeChatApiError(SrmError):
    """Error raised when a WeChat Official Account API call fails."""

    code = "WECHAT_API_ERROR"

    def __init__(self, message: str, *, errcode: int | None = None) -> None:
        super().__init__(message, code="WECHAT_API_ERROR")
        self.errcode = errcode


class HttpTransport(Protocol):
    """Injectable HTTP transport for deterministic offline testing."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_sec: float,
        proxy_url: str,
    ) -> tuple[int, bytes]: ...


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise WeChatApiError(f"wechat unexpected HTTP redirect ({code})")


def _read_bounded(stream: Any, limit: int = _MAX_HTTP_RESP_BYTES) -> bytes:
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise WeChatApiError("wechat HTTP response exceeds size limit")
    return bytes(data)


class UrllibHttpTransport:
    """Default stdlib HTTPS transport with disabled redirects and explicit proxy policy."""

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
        ctx = ssl.create_default_context()
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else {}
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(proxies),
            urllib.request.HTTPSHandler(context=ctx),
            _NoRedirectHandler(),
        )
        req = urllib.request.Request(url=url, data=body, headers=dict(headers), method=method)
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                return int(getattr(resp, "status", 200)), _read_bounded(resp)
        except urllib.error.HTTPError as exc:
            return int(exc.code), _read_bounded(exc)
        except WeChatApiError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            raise WeChatApiError(f"wechat network error: {exc}") from exc


def _clean_base_url(
    raw: str, *, default: str, field_name: str, allow_http: bool = False
) -> str:
    val = (raw or default).strip().rstrip("/")
    if not val or "\r" in val or "\n" in val:
        raise ValidationError(f"invalid {field_name}")
    parsed = urllib.parse.urlparse(val)
    if not parsed.netloc or parsed.query or parsed.fragment:
        raise ValidationError(f"invalid {field_name}: must not contain query or fragment")
    if parsed.scheme == "https":
        return val
    if parsed.scheme == "http" and (allow_http or parsed.hostname in _LOCAL_HTTP_HOSTS):
        return val
    raise ValidationError(f"invalid {field_name}: https is required")


def _parse_template_map(raw: str) -> tuple[tuple[str, str], ...]:
    cleaned = raw.strip()
    if not cleaned:
        return ()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValidationError("SRM_WECHAT_TEMPLATE_MAP must be valid JSON object") from exc
    if not isinstance(parsed, dict):
        raise ValidationError("SRM_WECHAT_TEMPLATE_MAP must be a JSON object")
    items: list[tuple[str, str]] = []
    for key, val in sorted(parsed.items()):
        if not isinstance(key, str) or not isinstance(val, str):
            raise ValidationError("SRM_WECHAT_TEMPLATE_MAP keys and values must be strings")
        k = require_non_empty(key, field_name="template_map key")
        v = require_non_empty(val, field_name="template_map value")
        items.append((k, v))
    return tuple(items)


def _validate_timeout_value(val: Any) -> float:
    if isinstance(val, bool) or not isinstance(val, int | float):
        raise ValidationError("timeout_sec must be a finite number in (0, 60]")
    num = float(val)
    if not math.isfinite(num) or num <= 0 or num > 60:
        raise ValidationError("timeout_sec must be a finite number in (0, 60]")
    return num


def _parse_timeout(raw: str, default: float = 10.0) -> float:
    text = raw.strip()
    if not text:
        return default
    try:
        val = float(text)
    except ValueError as exc:
        raise ValidationError("SRM_WECHAT_TIMEOUT_SEC must be a positive number") from exc
    return _validate_timeout_value(val)


def _parse_tz_offset(raw: str, default: int = 8) -> int:
    text = raw.strip()
    if not text:
        return default
    try:
        val = int(text)
    except ValueError as exc:
        raise ValidationError("SRM_WECHAT_TZ_OFFSET_HOURS must be an integer") from exc
    if val < -12 or val > 14:
        raise ValidationError("SRM_WECHAT_TZ_OFFSET_HOURS must be in [-12, 14]")
    return val


def _parse_template_fields(raw: str) -> tuple[str, str, str, str]:
    text = raw.strip()
    if not text:
        return DEFAULT_TEMPLATE_FIELDS
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if len(parts) != 4:
        raise ValidationError("SRM_WECHAT_TEMPLATE_FIELDS must contain 4 comma-separated keys")
    return (parts[0], parts[1], parts[2], parts[3])


@dataclass(frozen=True)
class WeChatConfig:
    """Configuration for WeChat Service Account integration."""

    app_id: str = ""
    app_secret: str = ""
    token: str = ""
    public_base_url: str = DEFAULT_PUBLIC_BASE_URL
    verify_dir: str = ""
    api_base: str = DEFAULT_API_BASE
    open_base: str = DEFAULT_OPEN_BASE
    template_map: tuple[tuple[str, str], ...] = ()
    template_fields: tuple[str, str, str, str] = DEFAULT_TEMPLATE_FIELDS
    session_secret: str = ""
    timeout_sec: float = 10.0
    tz_offset_hours: int = 8
    proxy_url: str = ""
    welcome_reply: str = DEFAULT_WELCOME_REPLY

    def __post_init__(self) -> None:
        object.__setattr__(self, "app_id", self.app_id.strip())
        object.__setattr__(self, "app_secret", self.app_secret.strip())
        object.__setattr__(self, "token", self.token.strip())
        object.__setattr__(
            self,
            "public_base_url",
            _clean_base_url(
                self.public_base_url,
                default=DEFAULT_PUBLIC_BASE_URL,
                field_name="public_base_url",
            ),
        )
        object.__setattr__(
            self,
            "api_base",
            _clean_base_url(self.api_base, default=DEFAULT_API_BASE, field_name="api_base"),
        )
        object.__setattr__(
            self,
            "open_base",
            _clean_base_url(self.open_base, default=DEFAULT_OPEN_BASE, field_name="open_base"),
        )
        object.__setattr__(self, "verify_dir", self.verify_dir.strip())
        object.__setattr__(self, "session_secret", self.session_secret.strip())
        object.__setattr__(self, "proxy_url", self.proxy_url.strip())
        if self.proxy_url:
            _clean_base_url(
                self.proxy_url, default=self.proxy_url, field_name="proxy_url", allow_http=True
            )
        object.__setattr__(self, "timeout_sec", _validate_timeout_value(self.timeout_sec))
        if isinstance(self.tz_offset_hours, bool) or self.tz_offset_hours < -12 or self.tz_offset_hours > 14:
            raise ValidationError("tz_offset_hours must be in [-12, 14]")

    def __repr__(self) -> str:
        return (
            f"WeChatConfig(app_id_set={bool(self.app_id)}, "
            f"app_secret_set={bool(self.app_secret)}, "
            f"token_set={bool(self.token)}, "
            f"public_base_url={self.public_base_url!r}, "
            f"templates={len(self.template_map)})"
        )

    @property
    def is_api_configured(self) -> bool:
        return bool(self.app_id and self.app_secret)

    @property
    def is_callback_configured(self) -> bool:
        return bool(self.token)

    def template_id_for(self, event_type: str) -> str | None:
        lookup = dict(self.template_map)
        return lookup.get(event_type) or lookup.get("default")

    def to_public_status(self) -> dict[str, Any]:
        return {
            "configured": self.is_api_configured,
            "callback_configured": self.is_callback_configured,
            "has_app_id": bool(self.app_id),
            "has_app_secret": bool(self.app_secret),
            "has_token": bool(self.token),
            "has_session_secret": bool(self.session_secret),
            "has_verify_dir": bool(self.verify_dir),
            "has_proxy": bool(self.proxy_url),
            "public_base_url": self.public_base_url,
            "template_events": [k for k, _ in self.template_map],
        }

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> WeChatConfig:
        env = os.environ if environ is None else environ
        return cls(
            app_id=env.get("SRM_WECHAT_APP_ID", ""),
            app_secret=env.get("SRM_WECHAT_APP_SECRET", ""),
            token=env.get("SRM_WECHAT_TOKEN", ""),
            public_base_url=env.get("SRM_WECHAT_PUBLIC_BASE_URL", DEFAULT_PUBLIC_BASE_URL),
            verify_dir=env.get("SRM_WECHAT_VERIFY_DIR", ""),
            api_base=env.get("SRM_WECHAT_API_BASE", DEFAULT_API_BASE),
            open_base=env.get("SRM_WECHAT_OPEN_BASE", DEFAULT_OPEN_BASE),
            template_map=_parse_template_map(env.get("SRM_WECHAT_TEMPLATE_MAP", "")),
            template_fields=_parse_template_fields(env.get("SRM_WECHAT_TEMPLATE_FIELDS", "")),
            session_secret=env.get("SRM_WECHAT_SESSION_SECRET", ""),
            timeout_sec=_parse_timeout(env.get("SRM_WECHAT_TIMEOUT_SEC", "")),
            tz_offset_hours=_parse_tz_offset(env.get("SRM_WECHAT_TZ_OFFSET_HOURS", "")),
            proxy_url=env.get("SRM_WECHAT_PROXY_URL", ""),
            welcome_reply=env.get("SRM_WECHAT_WELCOME_REPLY", "") or DEFAULT_WELCOME_REPLY,
        )


@dataclass(frozen=True)
class WeChatOAuthResult:
    openid: str
    scope: str = ""
    unionid: str = ""


@dataclass(frozen=True)
class WeChatHttpResponse:
    status: int
    body: bytes
    content_type: str
    extra_headers: tuple[tuple[str, str], ...] = ()


def verify_server_signature(
    token: str,
    signature: str,
    timestamp: str,
    nonce: str,
    *,
    now_ts: int | None = None,
    max_skew_sec: int | None = None,
) -> bool:
    """Verify WeChat Official Account callback SHA-1 signature and optional timestamp window."""
    parts = (token.strip(), timestamp.strip(), nonce.strip())
    sig = signature.strip().lower()
    if not sig or any(not p for p in parts):
        return False
    if max_skew_sec is not None:
        try:
            ts_int = int(parts[1])
        except ValueError:
            return False
        ref_ts = int(datetime.now(tz=UTC).timestamp()) if now_ts is None else int(now_ts)
        if abs(ref_ts - ts_int) > max_skew_sec:
            return False
    raw = "".join(sorted(parts)).encode("utf-8")
    # SHA-1 is mandated by the official WeChat Official Account server verification spec.
    expected = hashlib.sha1(raw, usedforsecurity=False).hexdigest()
    return hmac.compare_digest(expected, sig)


def parse_wechat_event_xml(raw_bytes: bytes) -> dict[str, str]:
    """Safely parse a flat WeChat callback XML payload while rejecting XXE and oversized bodies."""
    if not raw_bytes:
        raise ValidationError("empty wechat xml body")
    if len(raw_bytes) > _MAX_XML_BYTES:
        raise ValidationError("wechat xml body exceeds size limit")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("wechat xml must be valid UTF-8") from exc
    lowered = text.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        raise ValidationError("xml entity declarations are forbidden")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValidationError("malformed wechat xml") from exc
    if root.tag != "xml":
        raise ValidationError("wechat xml root must be <xml>")
    return {child.tag: (child.text or "").strip() for child in root}


def build_text_reply_xml(
    to_user: str, from_user: str, content: str, *, now_ts: int | None = None
) -> str:
    """Build an XML-escaped passive text reply for WeChat callback."""
    ts = int(datetime.now(tz=UTC).timestamp()) if now_ts is None else int(now_ts)
    return (
        "<xml>"
        f"<ToUserName>{xml_escape(to_user)}</ToUserName>"
        f"<FromUserName>{xml_escape(from_user)}</FromUserName>"
        f"<CreateTime>{ts}</CreateTime>"
        "<MsgType>text</MsgType>"
        f"<Content>{xml_escape(content)}</Content>"
        "</xml>"
    )


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode((text + pad).encode("ascii"))
    except Exception as exc:
        raise ValidationError("invalid token encoding") from exc


def _sign_payload(secret: str, payload: dict[str, Any]) -> str:
    clean_secret = require_non_empty(secret, field_name="session_secret")
    encoded = _b64url_encode(canonical_json(payload).encode("utf-8"))
    sig = hmac.new(
        clean_secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256
    ).digest()
    return f"v1.{encoded}.{_b64url_encode(sig)}"


def _verify_payload(
    secret: str, token: str, *, expected_kind: str, now_ts: int | None = None
) -> dict[str, Any]:
    clean_secret = require_non_empty(secret, field_name="session_secret")
    parts = token.strip().split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise ValidationError("malformed signed token")
    try:
        encoded_bytes = parts[1].encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValidationError("invalid token encoding") from exc
    expected_sig = _b64url_encode(
        hmac.new(clean_secret.encode("utf-8"), encoded_bytes, hashlib.sha256).digest()
    )
    if not hmac.compare_digest(expected_sig, parts[2]):
        raise ValidationError("invalid token signature")
    try:
        data = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError("corrupted token payload") from exc
    if not isinstance(data, dict) or data.get("kind") != expected_kind:
        raise ValidationError("unexpected token kind")
    ts = int(datetime.now(tz=UTC).timestamp()) if now_ts is None else int(now_ts)
    exp = data.get("exp")
    if type(exp) is not int or exp < ts:
        raise ValidationError("token has expired")
    return data


def normalize_openid(openid: str) -> str:
    cleaned = require_non_empty(openid, field_name="openid")
    if not _OPENID_RE.fullmatch(cleaned):
        raise ValidationError("invalid wechat openid format")
    return cleaned


def normalize_phone(phone: str) -> str:
    cleaned = re.sub(r"[\s\-()]+", "", require_non_empty(phone, field_name="phone"))
    if cleaned.startswith("+86"):
        cleaned = cleaned[3:]
    elif cleaned.startswith("0086"):
        cleaned = cleaned[4:]
    if not _PHONE_DIGITS_RE.fullmatch(cleaned):
        raise ValidationError("invalid phone number")
    return cleaned


def sign_session_token(
    secret: str,
    *,
    openid: str,
    partner_id: str,
    ttl_sec: int = 86_400,
    now_ts: int | None = None,
) -> str:
    if isinstance(ttl_sec, bool) or ttl_sec < 60 or ttl_sec > 7 * 86_400:
        raise ValidationError("ttl_sec must be between 60 and 604800")
    ts = int(datetime.now(tz=UTC).timestamp()) if now_ts is None else int(now_ts)
    return _sign_payload(
        secret,
        {
            "kind": "session",
            "openid": normalize_openid(openid),
            "partner_id": require_non_empty(partner_id, field_name="partner_id"),
            "iat": ts,
            "exp": ts + ttl_sec,
        },
    )


def verify_session_token(
    secret: str, token: str, *, now_ts: int | None = None
) -> dict[str, Any]:
    return _verify_payload(secret, token, expected_kind="session", now_ts=now_ts)


def _otp_hmac(secret: str, nonce: str, openid: str, phone: str, otp_code: str) -> str:
    clean_secret = require_non_empty(secret, field_name="session_secret")
    msg = f"otp|{nonce}|{openid}|{phone}|{otp_code}".encode()
    return hmac.new(clean_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def issue_bind_challenge(
    secret: str,
    *,
    openid: str,
    phone: str,
    otp_code: str,
    nonce: str,
    ttl_sec: int = 600,
    now_ts: int | None = None,
) -> str:
    if isinstance(ttl_sec, bool) or ttl_sec < 30 or ttl_sec > 1800:
        raise ValidationError("bind challenge ttl_sec must be between 30 and 1800")
    clean_oid = normalize_openid(openid)
    clean_phone = normalize_phone(phone)
    clean_code = require_non_empty(otp_code, field_name="otp_code")
    clean_nonce = require_non_empty(nonce, field_name="nonce")
    ts = int(datetime.now(tz=UTC).timestamp()) if now_ts is None else int(now_ts)
    return _sign_payload(
        secret,
        {
            "kind": "bind_otp",
            "openid": clean_oid,
            "phone": clean_phone,
            "code_mac": _otp_hmac(secret, clean_nonce, clean_oid, clean_phone, clean_code),
            "nonce": clean_nonce,
            "exp": ts + ttl_sec,
        },
    )


def verify_bind_challenge(
    secret: str,
    challenge_token: str,
    *,
    openid: str,
    phone: str,
    otp_code: str,
    now_ts: int | None = None,
) -> dict[str, Any]:
    data = _verify_payload(secret, challenge_token, expected_kind="bind_otp", now_ts=now_ts)
    clean_oid = normalize_openid(openid)
    clean_phone = normalize_phone(phone)
    clean_code = require_non_empty(otp_code, field_name="otp_code")
    nonce = require_non_empty(str(data.get("nonce") or ""), field_name="nonce")
    if data.get("openid") != clean_oid or data.get("phone") != clean_phone:
        raise ValidationError("bind challenge does not match openid or phone")
    expected_mac = _otp_hmac(secret, nonce, clean_oid, clean_phone, clean_code)
    if not hmac.compare_digest(str(data.get("code_mac") or ""), expected_mac):
        raise ValidationError("invalid verification code")
    return data


def _sanitize_spa_path(raw: str) -> str:
    return raw if raw in SPA_MENU_PATHS else "/orders"


def build_oauth_authorize_url(
    config: WeChatConfig,
    *,
    redirect_path: str = "/orders",
    state: str = "srm",
    scope: str = "snsapi_base",
) -> str:
    if not config.app_id:
        raise WeChatApiError("SRM_WECHAT_APP_ID is not configured")
    clean_path = _sanitize_spa_path(redirect_path)
    cb_url = (
        f"{config.public_base_url}/api/wechat/oauth/callback"
        f"?next={urllib.parse.quote(clean_path, safe='/')}"
    )
    query = urllib.parse.urlencode(
        {
            "appid": config.app_id,
            "redirect_uri": cb_url,
            "response_type": "code",
            "scope": scope,
            "state": state[:128],
        }
    )
    return f"{config.open_base}/connect/oauth2/authorize?{query}#wechat_redirect"


def build_menu_payload(public_base_url: str = DEFAULT_PUBLIC_BASE_URL) -> dict[str, Any]:
    """Build custom menu JSON aligned with PDF Section 5.3."""
    base = _clean_base_url(
        public_base_url, default=DEFAULT_PUBLIC_BASE_URL, field_name="public_base_url"
    )
    return {
        "button": [
            {
                "name": "供应商协同",
                "sub_button": [
                    {"type": "view", "name": "我的订单", "url": f"{base}/orders"},
                    {"type": "view", "name": "送货申请", "url": f"{base}/applications"},
                    {"type": "view", "name": "我的送货单", "url": f"{base}/notes"},
                    {"type": "view", "name": "送货记录", "url": f"{base}/history"},
                ],
            }
        ]
    }


def resolve_verify_file(verify_dir: str | Path, filename: str) -> bytes | None:
    """Safely read a WeChat MP_verify_*.txt file without path traversal or symlink escape."""
    if not verify_dir or not _VERIFY_FILE_RE.fullmatch(filename):
        return None
    try:
        base = Path(verify_dir).resolve()
        if not base.is_dir():
            return None
        raw_target = base / filename
        if raw_target.is_symlink():
            return None
        resolved = raw_target.resolve()
        if not resolved.is_relative_to(base) or not resolved.is_file():
            return None
        if resolved.stat().st_size > _MAX_VERIFY_FILE_BYTES:
            return None
        return resolved.read_bytes()
    except OSError:
        return None


def extract_partner_openids(partner: PartnerRecord) -> tuple[str, ...]:
    return tuple(
        ch[len(WECHAT_OPENID_PREFIX) :]
        for ch in partner.notify_channels
        if ch.startswith(WECHAT_OPENID_PREFIX) and len(ch) > len(WECHAT_OPENID_PREFIX)
    )


def extract_partner_phones(partner: PartnerRecord) -> tuple[str, ...]:
    return tuple(
        ch[len(PHONE_PREFIX) :]
        for ch in partner.notify_channels
        if ch.startswith(PHONE_PREFIX) and len(ch) > len(PHONE_PREFIX)
    )


def find_partner_by_openid(store: SrmStore, openid: str) -> PartnerRecord | None:
    token = f"{WECHAT_OPENID_PREFIX}{normalize_openid(openid)}"
    with store.read_conn() as conn:
        for partner in store.list_partners(conn):
            if partner.status == PartnerStatus.ACTIVE and token in partner.notify_channels:
                return partner
    return None


def find_partners_by_phone(store: SrmStore, phone: str) -> tuple[PartnerRecord, ...]:
    token = f"{PHONE_PREFIX}{normalize_phone(phone)}"
    with store.read_conn() as conn:
        return tuple(
            p
            for p in store.list_partners(conn)
            if p.status == PartnerStatus.ACTIVE and token in p.notify_channels
        )


def _utc_iso(clock: Clock | None) -> str:
    now = (clock or UtcClock()).now_utc().astimezone(UTC).replace(microsecond=0)
    return now.strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _assert_unique_binding_tokens(
    partners: tuple[PartnerRecord, ...], *, target_id: str, oid_token: str, phone_token: str
) -> None:
    for other in partners:
        if other.id == target_id:
            continue
        if oid_token in other.notify_channels:
            raise ValidationError("openid is already bound to another partner")
        if phone_token and phone_token in other.notify_channels:
            raise ValidationError("phone is already registered to another partner")


def _write_openid_binding(
    store: SrmStore,
    conn: sqlite3.Connection,
    *,
    partner: PartnerRecord,
    clean_oid: str,
    clean_phone: str,
    clean_actor: str,
    nonce: str | None,
    now_iso: str,
) -> PartnerRecord:
    oid_token = f"{WECHAT_OPENID_PREFIX}{clean_oid}"
    phone_token = f"{PHONE_PREFIX}{clean_phone}" if clean_phone else ""
    _assert_unique_binding_tokens(
        store.list_partners(conn), target_id=partner.id, oid_token=oid_token, phone_token=phone_token
    )
    idem_key = f"wechat_bind_nonce:{nonce}" if nonce else None
    if idem_key and store.get_event_by_idempotency_key(conn, idem_key) is not None:
        raise ValidationError("bind challenge has already been used")
    channels = set(partner.notify_channels)
    channels.add(WECHAT_SERVICE_CHANNEL)
    channels.add(oid_token)
    if phone_token:
        channels.add(phone_token)
    conn.execute(
        "UPDATE partners SET notify_channels_json = ? WHERE id = ?;",
        (canonical_json(sorted(channels)), partner.id),
    )
    try:
        store.append_event(
            conn,
            doc_no=f"PARTNER:{partner.id}",
            event_type="wechat_openid_bound",
            actor=clean_actor,
            channel=WECHAT_SERVICE_CHANNEL,
            payload={
                "partner_id": partner.id,
                "openid_tail": clean_oid[-6:],
                "phone_tail": clean_phone[-4:] if clean_phone else "",
            },
            idempotency_key=idem_key,
            created_at=now_iso,
        )
    except sqlite3.IntegrityError as exc:
        raise ValidationError("bind challenge has already been used") from exc
    updated = store.get_partner(conn, partner.id)
    assert updated is not None
    return updated


def bind_partner_openid(
    store: SrmStore,
    *,
    partner_id: str,
    openid: str,
    actor: str,
    phone: str = "",
    nonce: str | None = None,
    clock: Clock | None = None,
) -> PartnerRecord:
    """Atomically bind a WeChat openid to an active partner without adding any DB table."""
    clean_pid = require_non_empty(partner_id, field_name="partner_id")
    clean_oid = normalize_openid(openid)
    clean_actor = require_non_empty(actor, field_name="actor")
    clean_phone = normalize_phone(phone) if phone.strip() else ""
    now_iso = _utc_iso(clock)

    with store.write_tx() as conn:
        partner = store.get_partner(conn, clean_pid)
        if partner is None or partner.status != PartnerStatus.ACTIVE:
            raise ValidationError(f"active partner not found: {clean_pid}")
        return _write_openid_binding(
            store,
            conn,
            partner=partner,
            clean_oid=clean_oid,
            clean_phone=clean_phone,
            clean_actor=clean_actor,
            nonce=nonce,
            now_iso=now_iso,
        )


def bind_partner_openid_by_phone(
    store: SrmStore,
    *,
    phone: str,
    openid: str,
    actor: str,
    nonce: str,
    clock: Clock | None = None,
) -> PartnerRecord:
    """Atomically locate the unique active supplier for phone and bind openid in one write_tx."""
    clean_phone = normalize_phone(phone)
    clean_oid = normalize_openid(openid)
    clean_actor = require_non_empty(actor, field_name="actor")
    clean_nonce = require_non_empty(nonce, field_name="nonce")
    phone_token = f"{PHONE_PREFIX}{clean_phone}"
    now_iso = _utc_iso(clock)

    with store.write_tx() as conn:
        matches = [
            p
            for p in store.list_partners(conn)
            if p.status == PartnerStatus.ACTIVE and phone_token in p.notify_channels
        ]
        if len(matches) != 1:
            raise ValidationError("phone is not uniquely registered to an active supplier")
        return _write_openid_binding(
            store,
            conn,
            partner=matches[0],
            clean_oid=clean_oid,
            clean_phone=clean_phone,
            clean_actor=clean_actor,
            nonce=clean_nonce,
            now_iso=now_iso,
        )


def unbind_partner_openid(
    store: SrmStore,
    *,
    partner_id: str,
    openid: str,
    actor: str,
    clock: Clock | None = None,
) -> PartnerRecord:
    """Atomically remove a WeChat openid binding from a partner."""
    clean_pid = require_non_empty(partner_id, field_name="partner_id")
    clean_oid = normalize_openid(openid)
    clean_actor = require_non_empty(actor, field_name="actor")
    oid_token = f"{WECHAT_OPENID_PREFIX}{clean_oid}"
    now_iso = _utc_iso(clock)

    with store.write_tx() as conn:
        partner = store.get_partner(conn, clean_pid)
        if partner is None:
            raise ValidationError(f"partner not found: {clean_pid}")
        channels = sorted(ch for ch in partner.notify_channels if ch != oid_token)
        conn.execute(
            "UPDATE partners SET notify_channels_json = ? WHERE id = ?;",
            (canonical_json(channels), clean_pid),
        )
        store.append_event(
            conn,
            doc_no=f"PARTNER:{clean_pid}",
            event_type="wechat_openid_unbound",
            actor=clean_actor,
            channel=WECHAT_SERVICE_CHANNEL,
            payload={"partner_id": clean_pid, "openid_tail": clean_oid[-6:]},
            created_at=now_iso,
        )
        updated = store.get_partner(conn, clean_pid)
        assert updated is not None
        return updated


def _safe_api_int(raw: Any, field_name: str, default: int = 0) -> int:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise WeChatApiError(f"wechat response field {field_name} has invalid type")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise WeChatApiError(f"wechat response field {field_name} is not an integer") from exc


def _proxy_secrets(proxy_url: str) -> tuple[str, ...]:
    if not proxy_url:
        return ()
    parsed = urllib.parse.urlparse(proxy_url)
    items = [proxy_url]
    if parsed.password:
        items.append(parsed.password)
    if parsed.username:
        items.append(parsed.username)
    return tuple(items)


class WeChatApiClient:
    """Thread-safe WeChat Official Account HTTP client with CAS access_token caching."""

    def __init__(
        self,
        config: WeChatConfig,
        *,
        transport: HttpTransport | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.config = config
        self._transport: HttpTransport = transport or UrllibHttpTransport()
        self._clock: Clock = clock or UtcClock()
        self._lock = threading.Lock()
        self._cached_token = ""
        self._token_expires_ts = 0.0
        self._token_margin_sec = _TOKEN_REFRESH_MARGIN_SEC

    def _now_ts(self) -> float:
        return self._clock.now_utc().astimezone(UTC).timestamp()

    def _scrub_secret(self, text: str, extra: tuple[str, ...] = ()) -> str:
        out = text
        secrets_list = (
            self.config.app_secret,
            self.config.token,
            self.config.session_secret,
            *_proxy_secrets(self.config.proxy_url),
            *extra,
        )
        for secret in secrets_list:
            if secret:
                out = out.replace(secret, "***")
        return out

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        payload: Mapping[str, Any] | None = None,
        extra_secrets: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        try:
            status, raw = self._transport.request(
                method,
                url,
                headers=headers,
                body=body,
                timeout_sec=self.config.timeout_sec,
                proxy_url=self.config.proxy_url,
            )
        except WeChatApiError as exc:
            raise WeChatApiError(
                self._scrub_secret(str(exc), extra=extra_secrets), errcode=exc.errcode
            ) from None
        if status < 200 or status >= 300:
            raise WeChatApiError(f"wechat HTTP {status}")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WeChatApiError("wechat returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise WeChatApiError("wechat JSON response must be an object")
        return data

    def _raise_if_errcode(
        self, data: Mapping[str, Any], action: str, *, extra_secrets: tuple[str, ...] = ()
    ) -> None:
        code = _safe_api_int(data.get("errcode"), "errcode", default=0)
        if code != 0:
            errmsg = self._scrub_secret(str(data.get("errmsg") or "unknown"), extra=extra_secrets)
            raise WeChatApiError(f"wechat {action} failed ({code}): {errmsg}", errcode=code)

    def get_access_token(
        self, *, force_refresh: bool = False, stale_token: str | None = None
    ) -> str:
        if not self.config.is_api_configured:
            raise WeChatApiError("wechat app_id/app_secret not configured")
        with self._lock:
            now = self._now_ts()
            fresh = bool(
                self._cached_token and now < self._token_expires_ts - self._token_margin_sec
            )
            if fresh and not force_refresh and (stale_token is None or self._cached_token != stale_token):
                return self._cached_token
            qs = urllib.parse.urlencode(
                {
                    "grant_type": "client_credential",
                    "appid": self.config.app_id,
                    "secret": self.config.app_secret,
                }
            )
            data = self._request_json("GET", f"{self.config.api_base}/cgi-bin/token?{qs}")
            self._raise_if_errcode(data, "token")
            token = str(data.get("access_token") or "").strip()
            expires_in = max(60, _safe_api_int(data.get("expires_in"), "expires_in", default=7200))
            if not token:
                raise WeChatApiError("wechat token response missing access_token")
            self._cached_token = token
            self._token_margin_sec = min(_TOKEN_REFRESH_MARGIN_SEC, max(5, expires_in // 4))
            self._token_expires_ts = now + expires_in
            return token

    def exchange_oauth_code(self, code: str) -> WeChatOAuthResult:
        if not self.config.is_api_configured:
            raise WeChatApiError("wechat app_id/app_secret not configured")
        clean_code = require_non_empty(code, field_name="code")
        qs = urllib.parse.urlencode(
            {
                "appid": self.config.app_id,
                "secret": self.config.app_secret,
                "code": clean_code,
                "grant_type": "authorization_code",
            }
        )
        data = self._request_json("GET", f"{self.config.api_base}/sns/oauth2/access_token?{qs}")
        self._raise_if_errcode(data, "oauth")
        oid = normalize_openid(str(data.get("openid") or ""))
        return WeChatOAuthResult(
            openid=oid,
            scope=str(data.get("scope") or ""),
            unionid=str(data.get("unionid") or ""),
        )

    def _post_with_token_retry(
        self, api_path: str, payload: Mapping[str, Any], action: str
    ) -> dict[str, Any]:
        stale: str | None = None
        for attempt in range(2):
            token = self.get_access_token(stale_token=stale)
            qs = urllib.parse.urlencode({"access_token": token})
            data = self._request_json(
                "POST",
                f"{self.config.api_base}{api_path}?{qs}",
                payload=payload,
                extra_secrets=(token,),
            )
            code = _safe_api_int(data.get("errcode"), "errcode", default=0)
            if code == 0:
                return data
            if attempt == 0 and code in _TOKEN_EXPIRED_ERRCODES:
                stale = token
                continue
            self._raise_if_errcode(data, action, extra_secrets=(token,))
        raise WeChatApiError(f"wechat {action} retry exhausted")

    def send_template_message(
        self,
        *,
        openid: str,
        template_id: str,
        data: Mapping[str, Mapping[str, str]],
        url: str = "",
    ) -> str:
        body: dict[str, Any] = {
            "touser": normalize_openid(openid),
            "template_id": require_non_empty(template_id, field_name="template_id"),
            "data": dict(data),
        }
        if url:
            body["url"] = url
        resp = self._post_with_token_retry("/cgi-bin/message/template/send", body, "template_send")
        return str(resp.get("msgid") or "")

    def sync_custom_menu(self) -> None:
        menu = build_menu_payload(self.config.public_base_url)
        self._post_with_token_retry("/cgi-bin/menu/create", menu, "menu_create")


def _clip_thing(text: str, limit: int = 20) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)] + "…"


def _clip_char_string(text: str, limit: int = 32) -> str:
    safe = _ASCII_CODE_RE.sub("", text)
    return (safe or "SRM")[:limit]


def format_category_template_data(
    msg: NotificationMessage,
    *,
    public_base_url: str = DEFAULT_PUBLIC_BASE_URL,
    now_utc: datetime | None = None,
    tz_offset_hours: int = 8,
    field_keys: tuple[str, str, str, str] = DEFAULT_TEMPLATE_FIELDS,
) -> tuple[dict[str, dict[str, str]], str]:
    """Format short WeChat category template fields (default UTC+8) and H5 deep-link URL."""
    tz = timezone(timedelta(hours=tz_offset_hours))
    ts = (now_utc or datetime.now(tz=UTC)).astimezone(tz).strftime("%Y-%m-%d %H:%M")
    route = _EVENT_TO_ROUTE.get(msg.event_type, "/orders")
    base = _clean_base_url(
        public_base_url, default=DEFAULT_PUBLIC_BASE_URL, field_name="public_base_url"
    )
    deep_link = f"{base}{route}?doc={urllib.parse.quote(msg.doc_no, safe='')}"
    k_subj, k_doc, k_body, k_time = field_keys
    fields = {
        k_subj: {"value": _clip_thing(msg.subject or msg.event_type, 20)},
        k_doc: {"value": _clip_char_string(msg.doc_no, 32)},
        k_body: {"value": _clip_thing(msg.body or "请点击查看明细", 20)},
        k_time: {"value": ts},
    }
    return fields, deep_link


class WeChatServiceNotifier:
    """Notifier protocol adapter: sends WeChat template alerts with audited fallback."""

    def __init__(
        self,
        store: SrmStore,
        client: WeChatApiClient,
        *,
        fallback: Notifier | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.store = store
        self.client = client
        self.fallback = fallback
        self.clock = clock or UtcClock()

    def _resolve_openids(self, recipient: str) -> tuple[str, ...]:
        if recipient.startswith(WECHAT_OPENID_PREFIX):
            return (recipient[len(WECHAT_OPENID_PREFIX) :],)
        with self.store.read_conn() as conn:
            partner = self.store.get_partner(conn, recipient)
        if partner is None or partner.status != PartnerStatus.ACTIVE:
            return ()
        return extract_partner_openids(partner)

    def _record_audit(self, doc_no: str, event_type: str, payload: dict[str, Any]) -> None:
        with self.store.write_tx() as conn:
            self.store.append_event(
                conn,
                doc_no=doc_no,
                event_type=event_type,
                actor="system",
                channel=WECHAT_SERVICE_CHANNEL,
                payload=payload,
                created_at=_utc_iso(self.clock),
            )

    def _fallback_or_raise(self, msg: NotificationMessage, reason: str, err: Exception | None = None) -> None:
        self._record_audit(
            msg.doc_no,
            "wechat_notify_fallback" if self.fallback is not None else "wechat_notify_failed",
            {"recipient": msg.recipient, "reason": reason, "error": str(err) if err else ""},
        )
        if self.fallback is not None:
            self.fallback.notify(msg)
            return
        if err is not None:
            raise err
        raise WeChatApiError(f"wechat notify skipped: {reason}")

    def notify(self, msg: NotificationMessage) -> None:
        if msg.channel != WECHAT_SERVICE_CHANNEL:
            if self.fallback is not None:
                self.fallback.notify(msg)
            return
        tpl_id = self.client.config.template_id_for(msg.event_type)
        openids = self._resolve_openids(msg.recipient)
        if not self.client.config.is_api_configured or not tpl_id or not openids:
            reason = "unconfigured" if not self.client.config.is_api_configured else ("no_template" if not tpl_id else "no_bound_openid")
            self._fallback_or_raise(msg, reason)
            return
        fields, url = format_category_template_data(
            msg,
            public_base_url=self.client.config.public_base_url,
            now_utc=self.clock.now_utc(),
            tz_offset_hours=self.client.config.tz_offset_hours,
            field_keys=self.client.config.template_fields,
        )
        sent = 0
        failures: list[dict[str, str]] = []
        last_exc: Exception | None = None
        for oid in openids:
            try:
                self.client.send_template_message(
                    openid=oid, template_id=tpl_id, data=fields, url=url
                )
                sent += 1
            except Exception as exc:
                last_exc = exc
                failures.append({"openid_tail": oid[-6:], "error": str(exc)})
        if sent == 0:
            self._fallback_or_raise(msg, "send_failed", err=last_exc)
            return
        if failures:
            self._record_audit(
                msg.doc_no,
                "wechat_notify_partial_failed",
                {"recipient": msg.recipient, "sent": sent, "failures": failures},
            )


def _json_response(
    status: int,
    payload: Mapping[str, Any],
    *,
    extra_headers: tuple[tuple[str, str], ...] = (),
) -> WeChatHttpResponse:
    return WeChatHttpResponse(
        status=status,
        body=json.dumps(dict(payload), ensure_ascii=False).encode("utf-8"),
        content_type="application/json; charset=utf-8",
        extra_headers=extra_headers,
    )


def _text_response(
    status: int, text: str, *, content_type: str = "text/plain; charset=utf-8"
) -> WeChatHttpResponse:
    return WeChatHttpResponse(status=status, body=text.encode("utf-8"), content_type=content_type)


def _extract_cookie(headers: Mapping[str, str] | None, name: str) -> str:
    if not headers:
        return ""
    raw = ""
    for k, v in headers.items():
        if k.lower() == "cookie":
            raw = v
            break
    for part in raw.split(";"):
        k, sep, v = part.strip().partition("=")
        if sep and k.strip() == name:
            return v.strip()
    return ""


class WeChatHttpBridge:
    """Reusable HTTP route handler for WeChat verify file, callbacks, OAuth, and binding."""

    def __init__(
        self,
        *,
        store: SrmStore,
        config: WeChatConfig | None = None,
        client: WeChatApiClient | None = None,
        clock: Clock | None = None,
        callback_max_skew_sec: int = _CALLBACK_TIMESTAMP_WINDOW_SEC,
    ) -> None:
        self.store = store
        self.config = config or WeChatConfig.from_env()
        self.clock = clock or UtcClock()
        self.client = client or WeChatApiClient(self.config, clock=self.clock)
        self.callback_max_skew_sec = callback_max_skew_sec
        self._fail_lock = threading.Lock()
        self._nonce_failures: dict[str, tuple[int, int]] = {}

    @staticmethod
    def is_spa_route(path: str) -> bool:
        return path in SPA_MENU_PATHS

    def _now_ts(self) -> int:
        return int(self.clock.now_utc().astimezone(UTC).timestamp())

    def _state_cookie_header(self, value: str, *, max_age: int) -> tuple[str, str]:
        secure = "; Secure" if self.config.public_base_url.startswith("https://") else ""
        val = (
            f"{_OAUTH_STATE_COOKIE}={value}; Path=/api/wechat/oauth; "
            f"HttpOnly; SameSite=Lax; Max-Age={max_age}{secure}"
        )
        return ("Set-Cookie", val)

    def _check_and_bump_fail(self, nonce: str, exp: int, *, bump: bool) -> None:
        now = self._now_ts()
        with self._fail_lock:
            expired = [k for k, (_, ts) in self._nonce_failures.items() if ts < now]
            for k in expired:
                del self._nonce_failures[k]
            count, _ = self._nonce_failures.get(nonce, (0, exp))
            if count >= _MAX_BIND_FAILURES:
                raise ValidationError("bind challenge locked after too many failed attempts")
            if bump:
                self._nonce_failures[nonce] = (count + 1, exp)

    def handle_get(
        self,
        path: str,
        query: Mapping[str, list[str]],
        headers: Mapping[str, str] | None = None,
    ) -> WeChatHttpResponse | None:
        if path == "/api/health":
            return _json_response(200, {"ok": True, "wechat": self.config.to_public_status()})
        if path.startswith("/MP_verify_") and path.endswith(".txt"):
            return self._handle_verify_file(path.lstrip("/"))
        if path == "/api/wechat/callback":
            return self._handle_callback_verify(query)
        if path == "/api/wechat/oauth/start":
            return self._handle_oauth_start(query)
        if path == "/api/wechat/oauth/callback":
            return self._handle_oauth_callback(query, headers)
        return None

    def handle_post(
        self, path: str, query: Mapping[str, list[str]], body_bytes: bytes
    ) -> WeChatHttpResponse | None:
        if path == "/api/wechat/callback":
            return self._handle_callback_event(query, body_bytes)
        if path == "/api/wechat/bind":
            return self._handle_bind_post(body_bytes)
        return None

    def _q(self, query: Mapping[str, list[str]], key: str) -> str:
        vals = query.get(key)
        return vals[0] if vals else ""

    def _handle_verify_file(self, filename: str) -> WeChatHttpResponse:
        data = resolve_verify_file(self.config.verify_dir, filename)
        if data is None:
            return _json_response(404, {"ok": False, "error": "verify_file_not_found"})
        return WeChatHttpResponse(status=200, body=data, content_type="text/plain; charset=utf-8")

    def _verify_cb_query(self, query: Mapping[str, list[str]]) -> bool:
        return verify_server_signature(
            self.config.token,
            self._q(query, "signature"),
            self._q(query, "timestamp"),
            self._q(query, "nonce"),
            now_ts=self._now_ts(),
            max_skew_sec=self.callback_max_skew_sec,
        )

    def _handle_callback_verify(self, query: Mapping[str, list[str]]) -> WeChatHttpResponse:
        if not self._verify_cb_query(query):
            return _json_response(403, {"ok": False, "error": "invalid_signature"})
        return _text_response(200, self._q(query, "echostr"))

    def _handle_callback_event(
        self, query: Mapping[str, list[str]], body_bytes: bytes
    ) -> WeChatHttpResponse:
        if not self._verify_cb_query(query):
            return _json_response(403, {"ok": False, "error": "invalid_signature"})
        if self._q(query, "encrypt_type").lower() == "aes":
            return _json_response(501, {"ok": False, "error": "aes_encrypt_mode_not_supported"})
        try:
            event = parse_wechat_event_xml(body_bytes)
        except ValidationError as exc:
            return _json_response(400, {"ok": False, "error": str(exc)})
        if event.get("MsgType") == "event" and event.get("Event") == "subscribe":
            reply = build_text_reply_xml(
                to_user=event.get("FromUserName", ""),
                from_user=event.get("ToUserName", ""),
                content=self.config.welcome_reply,
                now_ts=self._now_ts(),
            )
            return _text_response(200, reply, content_type="application/xml; charset=utf-8")
        return _text_response(200, "success")

    def _handle_oauth_start(self, query: Mapping[str, list[str]]) -> WeChatHttpResponse:
        if not self.config.is_api_configured or not self.config.session_secret:
            return _json_response(503, {"ok": False, "error": "wechat_not_configured"})
        redirect_path = _sanitize_spa_path(self._q(query, "redirect"))
        state = secrets.token_urlsafe(16)
        state_tok = _sign_payload(
            self.config.session_secret,
            {"kind": "oauth_state", "state": state, "exp": self._now_ts() + 600},
        )
        auth_url = build_oauth_authorize_url(self.config, redirect_path=redirect_path, state=state)
        cookie_hdr = self._state_cookie_header(state_tok, max_age=600)
        if self._q(query, "mode") == "redirect":
            return WeChatHttpResponse(
                status=302,
                body=b"",
                content_type="text/plain; charset=utf-8",
                extra_headers=(("Location", auth_url), cookie_hdr),
            )
        return _json_response(
            200, {"ok": True, "authorize_url": auth_url, "state": state}, extra_headers=(cookie_hdr,)
        )

    def _verify_oauth_state(
        self, query: Mapping[str, list[str]], headers: Mapping[str, str] | None
    ) -> bool:
        q_state = self._q(query, "state")
        c_tok = _extract_cookie(headers, _OAUTH_STATE_COOKIE)
        if not q_state or not c_tok:
            return False
        try:
            claims = _verify_payload(
                self.config.session_secret, c_tok, expected_kind="oauth_state", now_ts=self._now_ts()
            )
        except ValidationError:
            return False
        return hmac.compare_digest(str(claims.get("state") or ""), q_state)

    def _handle_oauth_callback(
        self, query: Mapping[str, list[str]], headers: Mapping[str, str] | None
    ) -> WeChatHttpResponse:
        if not self.config.is_api_configured or not self.config.session_secret:
            return _json_response(503, {"ok": False, "error": "wechat_not_configured"})
        clear_cookie = (self._state_cookie_header("", max_age=0),)
        if not self._verify_oauth_state(query, headers):
            return _json_response(
                403, {"ok": False, "error": "invalid_oauth_state"}, extra_headers=clear_cookie
            )
        code = self._q(query, "code")
        if not code:
            return _json_response(400, {"ok": False, "error": "missing_code"}, extra_headers=clear_cookie)
        try:
            oauth = self.client.exchange_oauth_code(code)
        except SrmError as exc:
            return _json_response(502, {"ok": False, "error": str(exc)}, extra_headers=clear_cookie)
        safe_next = _sanitize_spa_path(self._q(query, "next"))
        partner = find_partner_by_openid(self.store, oauth.openid)
        if partner is None:
            return _json_response(
                200,
                {"ok": True, "bound": False, "openid": oauth.openid, "next": safe_next},
                extra_headers=clear_cookie,
            )
        session_token = sign_session_token(
            self.config.session_secret,
            openid=oauth.openid,
            partner_id=partner.id,
            now_ts=self._now_ts(),
        )
        return _json_response(
            200,
            {
                "ok": True,
                "bound": True,
                "partner_id": partner.id,
                "partner_name": partner.name,
                "session_token": session_token,
                "next": safe_next,
            },
            extra_headers=clear_cookie,
        )

    def _verify_bind_input(self, body: dict[str, Any]) -> tuple[str, str, str]:
        openid = normalize_openid(str(body.get("openid") or ""))
        phone = normalize_phone(str(body.get("phone") or ""))
        otp_code = require_non_empty(str(body.get("otp_code") or ""), field_name="otp_code")
        challenge = require_non_empty(
            str(body.get("challenge_token") or ""), field_name="challenge_token"
        )
        claims = _verify_payload(
            self.config.session_secret, challenge, expected_kind="bind_otp", now_ts=self._now_ts()
        )
        nonce = require_non_empty(str(claims.get("nonce") or ""), field_name="nonce")
        exp = int(claims["exp"])
        self._check_and_bump_fail(nonce, exp, bump=False)
        try:
            verify_bind_challenge(
                self.config.session_secret,
                challenge,
                openid=openid,
                phone=phone,
                otp_code=otp_code,
                now_ts=self._now_ts(),
            )
        except ValidationError:
            self._check_and_bump_fail(nonce, exp, bump=True)
            raise
        return openid, phone, nonce

    def _handle_bind_post(self, body_bytes: bytes) -> WeChatHttpResponse:
        if not self.config.session_secret:
            return _json_response(503, {"ok": False, "error": "session_secret_not_configured"})
        try:
            body = json.loads(body_bytes.decode("utf-8") if body_bytes else "{}")
            if not isinstance(body, dict):
                raise ValidationError("JSON body must be an object")
            openid, phone, nonce = self._verify_bind_input(body)
            partner = bind_partner_openid_by_phone(
                self.store,
                phone=phone,
                openid=openid,
                actor=f"wechat:{phone[-4:]}",
                nonce=nonce,
                clock=self.clock,
            )
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _json_response(400, {"ok": False, "error": "invalid_json"})
        except SrmError as exc:
            return _json_response(400, {"ok": False, "error": str(exc)})
        token = sign_session_token(
            self.config.session_secret,
            openid=openid,
            partner_id=partner.id,
            now_ts=self._now_ts(),
        )
        return _json_response(
            200,
            {
                "ok": True,
                "bound": True,
                "partner_id": partner.id,
                "partner_name": partner.name,
                "session_token": token,
            },
        )


__all__ = [
    "DEFAULT_API_BASE",
    "DEFAULT_OPEN_BASE",
    "DEFAULT_PUBLIC_BASE_URL",
    "DEFAULT_TEMPLATE_FIELDS",
    "DEFAULT_WELCOME_REPLY",
    "PHONE_PREFIX",
    "SPA_MENU_PATHS",
    "WECHAT_OPENID_PREFIX",
    "WECHAT_SERVICE_CHANNEL",
    "HttpTransport",
    "UrllibHttpTransport",
    "WeChatApiClient",
    "WeChatApiError",
    "WeChatConfig",
    "WeChatHttpBridge",
    "WeChatHttpResponse",
    "WeChatOAuthResult",
    "WeChatServiceNotifier",
    "bind_partner_openid",
    "bind_partner_openid_by_phone",
    "build_menu_payload",
    "build_oauth_authorize_url",
    "build_text_reply_xml",
    "extract_partner_openids",
    "extract_partner_phones",
    "find_partner_by_openid",
    "find_partners_by_phone",
    "format_category_template_data",
    "issue_bind_challenge",
    "normalize_openid",
    "normalize_phone",
    "parse_wechat_event_xml",
    "resolve_verify_file",
    "sign_session_token",
    "unbind_partner_openid",
    "verify_bind_challenge",
    "verify_server_signature",
    "verify_session_token",
]
