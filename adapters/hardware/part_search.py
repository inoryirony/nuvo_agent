"""Generic multi-distributor electronic component search & BOM cross-check service.

Pulsar ``ToolGatewayServer`` ``kind: exec`` adapter built strictly on Python stdlib
(zero third-party pip dependencies). Supports official APIs for:
- Mouser (``MOUSER_API_KEY``)
- DigiKey OAuth2 + Product Information v4 (``DIGIKEY_CLIENT_ID``, ``DIGIKEY_CLIENT_SECRET``)
- LCSC / 立创 Open API (``JLC_APP_ID``/``JLC_ACCESS_KEY``/``JLC_SECRET_KEY`` for domestic JOP, ``LCSC_API_KEY``/``LCSC_API_SECRET``, or ``LCSC_PUBLIC_ENDPOINT``)

CLI / ToolGatewayServer protocol:
    python -m adapters.hardware.part_search --describe
    python -m adapters.hardware.part_search [--invoke]   # JSON on stdin -> JSON on stdout
    python -m adapters.hardware.part_search status       # human/operator diagnostics
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._tool_compat import NoRedirectHandler, reconfigure_utf8_stdio  # noqa: E402

SUPPORTED_PROVIDERS: tuple[str, ...] = ("mouser", "digikey", "lcsc")
DEFAULT_TIMEOUT_SEC: float = 15.0
MIN_TIMEOUT_SEC: float = 1.0
MAX_TIMEOUT_SEC: float = 120.0
DEFAULT_SEARCH_LIMIT: int = 10
MAX_SEARCH_LIMIT: int = 25
DEFAULT_BOM_LIMIT_PER_ITEM: int = 5
MAX_BOM_ITEMS: int = 30
MAX_QUERY_LEN: int = 200
MAX_BOM_CONCURRENCY: int = 4
MAX_RESPONSE_BYTES: int = 5 * 1024 * 1024  # 5 MiB cap on 2xx responses
MAX_ERROR_BODY_BYTES: int = 8192

_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "apikey",
        "api_key",
        "key",
        "secret",
        "client_secret",
        "token",
        "access_token",
        "signature",
        "sign",
        "password",
        "auth",
    }
)
_KNOWN_SECRET_ENV_KEYS: tuple[str, ...] = (
    "MOUSER_API_KEY",
    "DIGIKEY_CLIENT_ID",
    "DIGIKEY_CLIENT_SECRET",
    "LCSC_API_KEY",
    "LCSC_API_SECRET",
    "JLC_APP_ID",
    "JLC_ACCESS_KEY",
    "JLC_SECRET_KEY",
)

_QUERY_SECRET_RE = re.compile(
    r"([?&](?:apiKey|api_key|apikey|key|secret|client_secret|token|access_token|signature|sign|password|auth)=)([^&\s'\"<>]+)",
    re.IGNORECASE,
)
_AUTH_HEADER_RE = re.compile(r"(Bearer|Basic)\s+[A-Za-z0-9._\-+/=]{6,}", re.IGNORECASE)
_JOP_AUTH_RE = re.compile(
    r"\bJOP\s+(?:appid|accesskey|nonce|timestamp|signature)\s*=[^\r\n]*",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(r"(https?://)([^@\s/]+)@", re.IGNORECASE)
_NUM_WITH_COMMAS_RE = re.compile(r"(\d[\d,]*)")
_NEGATIVE_PRICE_RE = re.compile(r"(?:^|[\s$€£¥￥A-Za-z])-\s*(?:[A-Za-z]{0,3}\$|[€£¥￥$])?\s*(?:\d|\.\d)")
_PRICE_TOKEN_RE = re.compile(r"(?:\d[\d.,]*|\.\d+)")
_MPN_NORM_RE = re.compile(r"[\s\-_/]+")

_PREFIXED_DOLLAR_CURRENCIES: tuple[tuple[str, str], ...] = (
    ("ca$", "CAD"),
    ("au$", "AUD"),
    ("hk$", "HKD"),
    ("sg$", "SGD"),
    ("nt$", "TWD"),
    ("us$", "USD"),
)
_ISO_CURRENCY_CODES: tuple[str, ...] = (
    "USD",
    "CNY",
    "RMB",
    "EUR",
    "GBP",
    "JPY",
    "HKD",
    "CAD",
    "AUD",
    "SGD",
    "TWD",
)

_LIFECYCLE_OBSOLETE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bobsolete\b", re.I), "Obsolete"),
    (re.compile(r"\bobsolescence\b", re.I), "Scheduled for Obsolescence"),
    (re.compile(r"\bend[\s\-]+of[\s\-]+life\b", re.I), "End of Life"),
    (re.compile(r"\beol\b", re.I), "EOL"),
    (re.compile(r"\bdiscontinued\b", re.I), "Discontinued"),
    (re.compile(r"已停产|停产|退市"), "Obsolete"),
)
_LIFECYCLE_NRND_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bnrnd\b", re.I), "NRND"),
    (re.compile(r"\bnot\s+recommended\b", re.I), "Not Recommended"),
    (re.compile(r"\bnot\s+for\s+new\s+designs?\b", re.I), "Not Recommended"),
    (re.compile(r"\blast[\s\-]+time[\s\-]+buy\b", re.I), "Last Time Buy"),
    (re.compile(r"\bltb\b", re.I), "LTB"),
    (re.compile(r"不推荐|不建议新设计"), "NRND"),
)
_LIFECYCLE_NON_ACTIVE_RE = re.compile(
    r"\b(?:inactive|not\s+active|abnormal|pre[\s\-]?production|preliminary|prototype|unknown|unavailable|not\s+available)\b",
    re.I,
)
_LIFECYCLE_ACTIVE_RE = re.compile(
    r"\b(?:active|new\s+product|new\s+at\s+mouser|in\s+production|production|normal)\b",
    re.I,
)

_ROHS_NON_COMPLIANT_RE = re.compile(
    r"(?:\bnon[\s\-_]?compliant\b|\bnot\s+compliant\b|\bnon[\s\-_]?rohs\b|\bnot\s+rohs\b|^(?:no|false|n)$)",
    re.I,
)
_ROHS_UNKNOWN_RE = re.compile(
    r"(?:\bnot\s+applicable\b|\bn/a\b|\bunknown\b|\bexempt(?:ion)?\b|\bunder\s+review\b|\bpending\b|\btbd\b|\bnot\s+specified\b)",
    re.I,
)
_ROHS_COMPLIANT_RE = re.compile(
    r"(?:\bcompliant\b|\brohs3?\b|^(?:yes|true|y)$)",
    re.I,
)

_STOCK_NEGATIVE_RE = re.compile(
    r"\b(?:not\s+in\s+stock|out\s+of\s+stock|no\s+stock|non[\s\-]?stocked)\b",
    re.I,
)
_STOCK_BEFORE_IN_STOCK_RE = re.compile(r"(\d[\d,]*)\s+in\s+stock\b", re.I)
_STOCK_AFTER_IN_STOCK_RE = re.compile(r"\bin\s+stock\s*[:\-]?\s*(\d[\d,]*)", re.I)
_STOCK_UNAVAILABLE_HINT_RE = re.compile(
    r"\b(?:none|on\s+order|backorder(?:ed)?|factory|weeks?|days?|months?|lead\s*time|call|n/a)\b",
    re.I,
)
_STOCK_PURE_QTY_RE = re.compile(r"^(\d[\d,]*)(?:\s*(?:pcs?|pieces?|units?|ea))?$", re.I)


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response returned by stdlib or injected test transport."""

    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)


HttpTransport = Callable[
    [str, str, dict[str, str], bytes | None, float],
    HttpResponse,
]


class ProviderError(RuntimeError):
    """Sanitized upstream distributor error (never carries raw API secrets)."""


def _get_timeout_sec(env: Mapping[str, str]) -> float:
    raw = str(env.get("PULSAR_PART_TIMEOUT_SEC") or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_SEC
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SEC
    if not math.isfinite(val):
        return DEFAULT_TIMEOUT_SEC
    return max(MIN_TIMEOUT_SEC, min(MAX_TIMEOUT_SEC, val))


def _collect_env_secrets(env: Mapping[str, str]) -> list[str]:
    found: list[str] = []
    for k in _KNOWN_SECRET_ENV_KEYS:
        v = str(env.get(k) or "").strip()
        if v:
            found.append(v)
    return found


def sanitize_url(url: str) -> str:
    """Strip userinfo and redact sensitive query parameters from a URL."""
    raw = str(url or "")
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port_part = ""
        try:
            if parsed.port is not None:
                port_part = f":{parsed.port}"
        except ValueError:
            port_part = ""
        clean_netloc = f"{host}{port_part}" if host else ""
        if parsed.query:
            pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            redacted_pairs: list[tuple[str, str]] = [
                (k, "REDACTED") if k.lower() in _SENSITIVE_QUERY_KEYS else (k, v)
                for k, v in pairs
            ]
            new_query = urllib.parse.urlencode(redacted_pairs)
        else:
            new_query = ""
        return urllib.parse.urlunsplit(
            (parsed.scheme, clean_netloc, parsed.path, new_query, parsed.fragment)
        )
    except Exception:
        cleaned = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", raw)
        return _QUERY_SECRET_RE.sub(r"\1REDACTED", cleaned)


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact API keys, tokens, userinfo, and sensitive query parameters from text."""
    out = str(text or "")
    if not out:
        return ""
    out = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", out)
    out = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", out)
    out = _AUTH_HEADER_RE.sub(r"\1 [REDACTED]", out)
    out = _JOP_AUTH_RE.sub("JOP [REDACTED]", out)
    secret_values = sorted(
        {str(s).strip() for s in extra_secrets if s and str(s).strip()},
        key=len,
        reverse=True,
    )
    for sec in secret_values:
        if len(sec) >= 4:
            for variant in {
                sec,
                sec.replace("/", r"\/"),
                urllib.parse.quote(sec, safe=""),
                urllib.parse.quote_plus(sec),
            }:
                if variant:
                    out = out.replace(variant, "[REDACTED]")
    return out


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_unspecified:
        return True
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        mapped = ip_obj.ipv4_mapped
        if mapped.is_loopback or mapped.is_link_local or mapped.is_unspecified:
            return True
    return False


def validate_upstream_url(url: str, *, label: str = "upstream URL") -> str:
    """Validate that an upstream API/proxy URL uses HTTPS and is not loopback/link-local."""
    raw = str(url or "").strip()
    if not raw:
        raise ProviderError(f"{label} is empty")
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise ProviderError(
            f"{label} must use https:// scheme (got {scheme or 'missing'}): {sanitize_url(raw)}"
        )
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ProviderError(f"{label} is missing host: {sanitize_url(raw)}")
    if host == "localhost" or host.endswith(".localhost"):
        raise ProviderError(f"{label} targets blocked loopback host: {sanitize_url(raw)}")
    host_bare = host.split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(host_bare)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and _is_blocked_ip(ip_obj):
        raise ProviderError(f"{label} targets blocked loopback/link-local address: {sanitize_url(raw)}")
    return raw


class _NoRedirectHandler(NoRedirectHandler):
    """Block all HTTP redirects so API credentials and requests never leave the target origin."""

    def __init__(self) -> None:
        super().__init__(
            error_factory=lambda req, _fp, code, _msg, _headers, _newurl: ProviderError(
                f"UPSTREAM_ERROR: redirect blocked (HTTP {code}) for {sanitize_url(req.full_url)}"
            )
        )


def _build_https_opener(ctx: ssl.SSLContext) -> urllib.request.OpenerDirector:
    """Build a restricted opener supporting HTTPS only (no file://, ftp://, http://, or redirects)."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=ctx))
    opener.add_handler(_NoRedirectHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    return opener


def _default_http_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout_sec: float,
) -> HttpResponse:
    validate_upstream_url(url, label="request URL")
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    ctx = ssl.create_default_context()
    opener = _build_https_opener(ctx)
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()} if resp.headers else {}
            data = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise ProviderError(
                    f"UPSTREAM_ERROR: response exceeded max size ({MAX_RESPONSE_BYTES} bytes) from {sanitize_url(url)}"
                )
            return HttpResponse(
                status=int(getattr(resp, "status", resp.getcode() or 200)),
                body=data,
                headers=resp_headers,
            )
    except ProviderError:
        raise
    except urllib.error.HTTPError as exc:
        err_body = b""
        try:
            err_body = exc.read(MAX_ERROR_BODY_BYTES) or b""
        except Exception:
            err_body = b""
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return HttpResponse(
            status=int(exc.code or 500),
            body=err_body,
            headers=resp_headers,
        )
    except urllib.error.URLError as exc:
        reason = redact_secrets(str(exc.reason))
        raise ProviderError(f"network error calling {sanitize_url(url)}: {reason}") from None
    except TimeoutError:
        raise ProviderError(
            f"request timed out after {timeout_sec:.1f}s calling {sanitize_url(url)}"
        ) from None


def _parse_int_stock(raw: Any) -> int:
    """Parse stock count from integer or distributor text like '1,234 In Stock'."""
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)):
            return 0
        return max(0, int(raw))
    text = str(raw).strip()
    if not text:
        return 0
    if _STOCK_NEGATIVE_RE.search(text):
        return 0
    m_before = _STOCK_BEFORE_IN_STOCK_RE.search(text)
    if m_before:
        return max(0, int(m_before.group(1).replace(",", "")))
    m_after = _STOCK_AFTER_IN_STOCK_RE.search(text)
    if m_after:
        return max(0, int(m_after.group(1).replace(",", "")))
    if _STOCK_UNAVAILABLE_HINT_RE.search(text):
        return 0
    m_pure = _STOCK_PURE_QTY_RE.match(text)
    if m_pure:
        return max(0, int(m_pure.group(1).replace(",", "")))
    return 0


def _parse_positive_int(raw: Any, default: int = 1) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)):
            return default
        val = int(raw)
        return val if val >= 1 else default
    text = str(raw).strip()
    m = _NUM_WITH_COMMAS_RE.search(text)
    if not m:
        return default
    val = int(m.group(1).replace(",", ""))
    return val if val >= 1 else default


def _parse_localized_number(token: str) -> float | None:
    """Parse US or EU formatted positive decimal numbers (e.g. '1,234.56', '1.234,56', '0,45', '.05')."""
    s = token.strip()
    if not s:
        return None
    has_dot = "." in s
    has_comma = "," in s
    if has_dot and has_comma:
        if s.rfind(",") > s.rfind("."):
            # EU format: 1.234,56
            normalized = s.replace(".", "").replace(",", ".")
        else:
            # US format: 1,234.56
            normalized = s.replace(",", "")
    elif has_comma:
        if s.count(",") > 1:
            # Multiple commas: thousands separators (1,234,567)
            normalized = s.replace(",", "")
        else:
            left, right = s.split(",", 1)
            if len(right) == 3 and left and left != "0" and left.isdigit() and right.isdigit():
                # US thousands (e.g. 1,234 or 12,500)
                normalized = left + right
            else:
                # EU decimal (e.g. 0,45 / 12,5 / 0,125 / 1,2345)
                normalized = f"{left}.{right}"
    elif has_dot:
        if s.count(".") > 1:
            # Multiple dots: EU thousands (1.234.567)
            normalized = s.replace(".", "")
        else:
            normalized = s
    else:
        normalized = s
    try:
        val = float(normalized)
    except ValueError:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def _parse_price(raw: Any, default_currency: str = "USD") -> tuple[float | None, str]:
    """Parse positive finite unit price and infer currency code when embedded as a symbol."""
    currency = (default_currency or "USD").strip().upper() or "USD"
    if currency == "RMB":
        currency = "CNY"
    if raw is None or isinstance(raw, bool):
        return None, currency
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return None, currency
        return val, currency
    text = str(raw).strip()
    if not text:
        return None, currency
    if _NEGATIVE_PRICE_RE.search(text):
        return None, currency

    low = text.lower()
    detected_currency: str | None = None
    for prefix, iso_code in _PREFIXED_DOLLAR_CURRENCIES:
        if prefix in low:
            detected_currency = iso_code
            break
    if detected_currency is None:
        if "€" in text:
            detected_currency = "EUR"
        elif "£" in text:
            detected_currency = "GBP"
        elif "¥" in text or "￥" in text:
            detected_currency = "JPY" if currency == "JPY" else "CNY"
        elif "$" in text:
            detected_currency = "USD"
        else:
            for code in _ISO_CURRENCY_CODES:
                if re.search(rf"\b{code}\b", text, re.IGNORECASE):
                    detected_currency = "CNY" if code == "RMB" else code
                    break
    if detected_currency is not None:
        currency = detected_currency

    m = _PRICE_TOKEN_RE.search(text)
    if not m:
        return None, currency
    val = _parse_localized_number(m.group(0))
    return val, currency


def normalize_lifecycle(raw: Any) -> str:
    """Normalize distributor lifecycle status into Active | NRND | Obsolete | Unknown."""
    if raw is None:
        return "Unknown"
    text = str(raw).strip()
    if not text:
        return "Unknown"
    for pat, _ in _LIFECYCLE_OBSOLETE_PATTERNS:
        if pat.search(text):
            return "Obsolete"
    for pat, _ in _LIFECYCLE_NRND_PATTERNS:
        if pat.search(text):
            return "NRND"
    if _LIFECYCLE_NON_ACTIVE_RE.search(text):
        return "Unknown"
    if _LIFECYCLE_ACTIVE_RE.search(text):
        return "Active"
    return "Unknown"


def normalize_rohs(raw: Any) -> str:
    """Normalize distributor RoHS status into Compliant | Non-Compliant | Unknown."""
    if raw is None:
        return "Unknown"
    if isinstance(raw, bool):
        return "Compliant" if raw else "Non-Compliant"
    text = str(raw).strip()
    if not text:
        return "Unknown"
    if _ROHS_NON_COMPLIANT_RE.search(text):
        return "Non-Compliant"
    if _ROHS_UNKNOWN_RE.search(text):
        return "Unknown"
    if _ROHS_COMPLIANT_RE.search(text):
        return "Compliant"
    return "Unknown"


def assess_lifecycle_risk(lifecycle: str) -> tuple[bool, str]:
    """Return ``(is_risk, reason)`` for obsolete / EOL / NRND / discontinued / LTB parts."""
    text = str(lifecycle or "").strip()
    if not text:
        return False, ""
    for pat, label in _LIFECYCLE_OBSOLETE_PATTERNS:
        if pat.search(text):
            return True, label
    for pat, label in _LIFECYCLE_NRND_PATTERNS:
        if pat.search(text):
            return True, label
    return False, ""


def _normalize_price_breaks(raw_breaks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    seen_qty: set[tuple[int, str]] = set()
    for item in raw_breaks:
        qty = item.get("qty")
        unit_price = item.get("unit_price")
        currency = str(item.get("currency") or "USD").strip().upper() or "USD"
        if currency == "RMB":
            currency = "CNY"
        if not isinstance(qty, int) or isinstance(qty, bool) or qty < 1:
            continue
        if (
            not isinstance(unit_price, (int, float))
            or isinstance(unit_price, bool)
            or not math.isfinite(float(unit_price))
            or float(unit_price) <= 0
        ):
            continue
        key = (qty, currency)
        if key in seen_qty:
            continue
        seen_qty.add(key)
        cleaned.append(
            {
                "qty": qty,
                "unit_price": round(float(unit_price), 6),
                "currency": currency,
            }
        )
    cleaned.sort(key=lambda x: x["qty"])
    return cleaned


def _canonical_part(
    *,
    provider: str,
    mpn: str,
    manufacturer: str,
    distributor_sku: str,
    description: str,
    category: str,
    package: str,
    stock: int,
    moq: int,
    lifecycle: str,
    rohs: Any,
    datasheet_url: str,
    product_url: str,
    price_breaks: list[dict[str, Any]],
) -> dict[str, Any]:
    norm_breaks = _normalize_price_breaks(price_breaks)
    eff_moq = moq if isinstance(moq, int) and moq >= 1 else (norm_breaks[0]["qty"] if norm_breaks else 1)
    return {
        "provider": provider,
        "mpn": str(mpn or "").strip(),
        "manufacturer": str(manufacturer or "").strip(),
        "distributor_sku": str(distributor_sku or "").strip(),
        "description": str(description or "").strip(),
        "category": str(category or "").strip(),
        "package": str(package or "").strip(),
        "stock": max(0, int(stock)),
        "moq": eff_moq,
        "lifecycle": normalize_lifecycle(lifecycle),
        "rohs": normalize_rohs(rohs),
        "datasheet_url": str(datasheet_url or "").strip(),
        "product_url": str(product_url or "").strip(),
        "price_breaks": norm_breaks,
    }


def _decode_json_body(
    resp: HttpResponse,
    *,
    provider: str,
    url: str,
    env_secrets: Iterable[str],
) -> dict[str, Any]:
    raw_text = resp.body.decode("utf-8", errors="replace")
    safe_url = sanitize_url(url)
    if resp.status >= 400:
        snippet = redact_secrets(raw_text, env_secrets)[:240].strip()
        detail = f": {snippet}" if snippet else ""
        raise ProviderError(f"{provider} HTTP {resp.status} ({safe_url}){detail}")
    if not raw_text.strip():
        raise ProviderError(f"{provider} returned empty response body ({safe_url})")
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"{provider} returned invalid JSON ({safe_url}): {exc}") from None
    if not isinstance(parsed, dict):
        raise ProviderError(f"{provider} returned unexpected JSON payload type ({safe_url})")
    return parsed


class PartProviderAdapter:
    """Base interface for pluggable electronic component distributor adapters."""

    name: str = ""
    display_name: str = ""
    required_env_vars: tuple[str, ...] = ()
    optional_env_vars: tuple[str, ...] = ()

    def is_configured(self, env: Mapping[str, str]) -> bool:
        return all(bool(str(env.get(k) or "").strip()) for k in self.required_env_vars)

    def missing_env_vars(self, env: Mapping[str, str]) -> list[str]:
        return [k for k in self.required_env_vars if not str(env.get(k) or "").strip()]

    def mode(self, env: Mapping[str, str]) -> str:
        return "official_api" if self.is_configured(env) else "unconfigured"

    def config_error(self, env: Mapping[str, str]) -> str:
        return ""

    def status(self, env: Mapping[str, str]) -> dict[str, Any]:
        configured = self.is_configured(env)
        cfg_err = self.config_error(env)
        out: dict[str, Any] = {
            "configured": configured and not cfg_err,
            "mode": self.mode(env) if not cfg_err else "unconfigured",
            "env_vars": list(self.required_env_vars),
            "missing_env_vars": [] if configured else self.missing_env_vars(env),
        }
        if self.optional_env_vars:
            out["optional_env_vars"] = list(self.optional_env_vars)
        if cfg_err:
            out["config_error"] = cfg_err
        return out

    def search(
        self,
        *,
        query: str,
        limit: int,
        in_stock_only: bool,
        search_type: str,
        env: Mapping[str, str],
        transport: HttpTransport,
        timeout_sec: float,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError


class MouserAdapter(PartProviderAdapter):
    """Mouser Electronics official Search API v1 adapter."""

    name = "mouser"
    display_name = "Mouser"
    required_env_vars = ("MOUSER_API_KEY",)
    optional_env_vars = ()

    def _resolve_base_url(self, env: Mapping[str, str]) -> str:
        base = str(env.get("MOUSER_API_BASE") or "https://api.mouser.com").strip().rstrip("/")
        return validate_upstream_url(base, label="MOUSER_API_BASE")

    def config_error(self, env: Mapping[str, str]) -> str:
        if not self.is_configured(env):
            return ""
        raw_base = str(env.get("MOUSER_API_BASE") or "").strip()
        if not raw_base:
            return ""
        try:
            validate_upstream_url(raw_base, label="MOUSER_API_BASE")
        except ProviderError as exc:
            return str(exc)
        return ""

    def _build_search_request(
        self, query: str, limit: int, in_stock_only: bool, search_type: str
    ) -> tuple[str, dict[str, Any]]:
        if search_type == "partnumber":
            return (
                "/api/v1/search/partnumber",
                {
                    "SearchByPartRequest": {
                        "mouserPartNumber": query,
                        "partSearchOptions": "None",
                    }
                },
            )
        return (
            "/api/v1/search/keyword",
            {
                "SearchByKeywordRequest": {
                    "keyword": query,
                    "records": limit,
                    "startingRecord": 0,
                    "searchOptions": "InStock" if in_stock_only else "None",
                    "searchWithYourSignUpLanguage": "false",
                }
            },
        )

    @staticmethod
    def _extract_api_errors(errors: Any) -> list[str]:
        if not isinstance(errors, list):
            return []
        msgs: list[str] = []
        for err_item in errors:
            if isinstance(err_item, dict):
                msg = str(err_item.get("Message") or err_item.get("Code") or "").strip()
                if msg:
                    msgs.append(msg)
            elif err_item:
                msgs.append(str(err_item))
        return msgs

    @staticmethod
    def _extract_package(part: dict[str, Any]) -> str:
        attrs = part.get("ProductAttributes")
        if not isinstance(attrs, list):
            return ""
        package = ""
        for attr in attrs:
            if not isinstance(attr, dict):
                continue
            aname = str(attr.get("AttributeName") or "").strip().lower()
            if aname in ("package / case", "case/package", "package", "packaging"):
                aval = str(attr.get("AttributeValue") or "").strip()
                if aval:
                    package = aval
                    if "package / case" in aname or aname == "package":
                        break
        return package

    def _parse_part(self, part: Any, *, in_stock_only: bool) -> dict[str, Any] | None:
        if not isinstance(part, dict):
            return None
        stock_raw = part.get("AvailabilityInStock")
        stock = (
            _parse_int_stock(stock_raw)
            if stock_raw is not None and str(stock_raw).strip() != ""
            else _parse_int_stock(part.get("Availability"))
        )
        if in_stock_only and stock <= 0:
            return None

        price_breaks: list[dict[str, Any]] = []
        raw_breaks = part.get("PriceBreaks")
        if isinstance(raw_breaks, list):
            for pb in raw_breaks:
                if not isinstance(pb, dict):
                    continue
                qty = _parse_positive_int(pb.get("Quantity"), default=0)
                default_cur = str(pb.get("Currency") or "USD").strip().upper() or "USD"
                unit_price, cur = _parse_price(pb.get("Price"), default_currency=default_cur)
                if qty >= 1 and unit_price is not None:
                    price_breaks.append({"qty": qty, "unit_price": unit_price, "currency": cur})

        moq = _parse_positive_int(part.get("Min"), default=0)
        if moq <= 0:
            moq = min((b["qty"] for b in price_breaks), default=1)

        return _canonical_part(
            provider=self.name,
            mpn=str(part.get("ManufacturerPartNumber") or ""),
            manufacturer=str(part.get("Manufacturer") or ""),
            distributor_sku=str(part.get("MouserPartNumber") or ""),
            description=str(part.get("Description") or ""),
            category=str(part.get("Category") or ""),
            package=self._extract_package(part),
            stock=stock,
            moq=moq,
            lifecycle=str(part.get("LifecycleStatus") or ""),
            rohs=str(part.get("ROHSStatus") or ""),
            datasheet_url=str(part.get("DataSheetUrl") or ""),
            product_url=str(part.get("ProductDetailUrl") or ""),
            price_breaks=price_breaks,
        )

    def search(
        self,
        *,
        query: str,
        limit: int,
        in_stock_only: bool,
        search_type: str,
        env: Mapping[str, str],
        transport: HttpTransport,
        timeout_sec: float,
    ) -> list[dict[str, Any]]:
        api_key = str(env.get("MOUSER_API_KEY") or "").strip()
        if not api_key:
            raise ProviderError("MOUSER_API_KEY is not configured")
        env_secrets = [api_key, *_collect_env_secrets(env)]
        base = self._resolve_base_url(env)
        path, req_body = self._build_search_request(query, limit, in_stock_only, search_type)
        url = f"{base}{path}?{urllib.parse.urlencode({'apiKey': api_key})}"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        try:
            resp = transport(
                "POST",
                url,
                headers,
                json.dumps(req_body, ensure_ascii=False).encode("utf-8"),
                timeout_sec,
            )
        except ProviderError as exc:
            raise ProviderError(redact_secrets(str(exc), env_secrets)) from None
        except Exception as exc:
            raise ProviderError(redact_secrets(f"mouser request failed: {exc}", env_secrets)) from None

        data = _decode_json_body(resp, provider=self.name, url=url, env_secrets=env_secrets)
        raw_sr = data.get("SearchResults")
        results_obj: dict[str, Any] = raw_sr if isinstance(raw_sr, dict) else {}
        raw_p = results_obj.get("Parts")
        raw_parts = raw_p if isinstance(raw_p, list) else []
        if not raw_parts:
            msgs = self._extract_api_errors(data.get("Errors"))
            if msgs:
                raise ProviderError(redact_secrets(f"mouser API error: {'; '.join(msgs)}", env_secrets))

        hits: list[dict[str, Any]] = []
        for part in raw_parts:
            parsed = self._parse_part(part, in_stock_only=in_stock_only)
            if parsed is not None:
                hits.append(parsed)
                if len(hits) >= limit:
                    break
        return hits


class DigiKeyAdapter(PartProviderAdapter):
    """DigiKey OAuth2 client_credentials + Product Information v4 adapter."""

    name = "digikey"
    display_name = "DigiKey"
    required_env_vars = ("DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_SECRET")
    optional_env_vars = (
        "DIGIKEY_SANDBOX",
        "DIGIKEY_LOCALE_CURRENCY",
        "DIGIKEY_LOCALE_SITE",
    )

    def __init__(self) -> None:
        self._token_lock = threading.Lock()
        self._token_cache: dict[tuple[str, str, str], tuple[str, float]] = {}
        self._key_locks: dict[tuple[str, str, str], threading.Lock] = {}

    def clear_token_cache(self) -> None:
        with self._token_lock:
            self._token_cache.clear()
            self._key_locks.clear()

    def _get_key_lock(self, cache_key: tuple[str, str, str]) -> threading.Lock:
        with self._token_lock:
            lock = self._key_locks.get(cache_key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[cache_key] = lock
            return lock

    @staticmethod
    def _base_url(env: Mapping[str, str]) -> str:
        sandbox = str(env.get("DIGIKEY_SANDBOX") or "").strip().lower() in ("1", "true", "yes", "on")
        default_base = "https://sandbox-api.digikey.com" if sandbox else "https://api.digikey.com"
        raw_base = str(env.get("DIGIKEY_API_BASE") or default_base).strip().rstrip("/")
        return validate_upstream_url(raw_base, label="DIGIKEY_API_BASE")

    def config_error(self, env: Mapping[str, str]) -> str:
        if not self.is_configured(env):
            return ""
        raw_base = str(env.get("DIGIKEY_API_BASE") or "").strip()
        if not raw_base:
            return ""
        try:
            validate_upstream_url(raw_base, label="DIGIKEY_API_BASE")
        except ProviderError as exc:
            return str(exc)
        return ""

    def _get_access_token(
        self,
        *,
        base_url: str,
        client_id: str,
        client_secret: str,
        transport: HttpTransport,
        timeout_sec: float,
        env_secrets: list[str],
        failed_token: str = "",
    ) -> str:
        secret_digest = hashlib.sha256(client_secret.encode("utf-8")).hexdigest()[:16]
        cache_key = (base_url, client_id, secret_digest)

        # Fast path: reuse valid cached token if it was not the token that just got 401
        now = time.monotonic()
        with self._token_lock:
            cached = self._token_cache.get(cache_key)
            if cached is not None and now < cached[1] and (not failed_token or cached[0] != failed_token):
                return cached[0]

        # Serialize refresh per credential key to prevent thundering-herd token POSTs
        key_lock = self._get_key_lock(cache_key)
        with key_lock:
            now = time.monotonic()
            with self._token_lock:
                cached = self._token_cache.get(cache_key)
                if cached is not None and now < cached[1] and (not failed_token or cached[0] != failed_token):
                    return cached[0]

            token_url = f"{base_url}/v1/oauth2/token"
            form_bytes = urllib.parse.urlencode(
                {
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "client_credentials",
                }
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            }
            try:
                resp = transport("POST", token_url, headers, form_bytes, timeout_sec)
            except ProviderError as exc:
                raise ProviderError(redact_secrets(str(exc), env_secrets)) from None
            except Exception as exc:
                raise ProviderError(redact_secrets(f"digikey oauth request failed: {exc}", env_secrets)) from None

            data = _decode_json_body(resp, provider=self.name, url=token_url, env_secrets=env_secrets)
            token = str(data.get("access_token") or "").strip()
            if not token:
                raise ProviderError("digikey oauth response missing access_token")

            raw_exp = data.get("expires_in")
            if raw_exp is None or isinstance(raw_exp, bool):
                expires_in = 599.0
            else:
                try:
                    expires_in = float(raw_exp)
                    if not math.isfinite(expires_in) or expires_in < 0:
                        expires_in = 599.0
                except (TypeError, ValueError):
                    expires_in = 599.0
            ttl = max(0.0, expires_in - 30.0) if expires_in > 30.0 else 0.0
            with self._token_lock:
                if ttl > 0.0:
                    self._token_cache[cache_key] = (token, time.monotonic() + ttl)
                else:
                    self._token_cache.pop(cache_key, None)
            return token

    @staticmethod
    def _pick_variation(variations: Any) -> dict[str, Any]:
        if not isinstance(variations, list):
            return {}
        dict_vars = [v for v in variations if isinstance(v, dict)]
        if not dict_vars:
            return {}

        def _score(v: dict[str, Any]) -> tuple[int, int, int]:
            has_pricing = 0 if (isinstance(v.get("StandardPricing"), list) and v["StandardPricing"]) else 1
            qty_avail = _parse_int_stock(v.get("QuantityAvailableforPackageType"))
            in_stock = 0 if qty_avail > 0 else 1
            moq = _parse_positive_int(v.get("MinimumOrderQuantity"), default=10**9)
            return (has_pricing, in_stock, moq)

        return min(dict_vars, key=_score)

    def _request_with_token_retry(
        self,
        *,
        method: str,
        url: str,
        body_bytes: bytes | None,
        base_url: str,
        client_id: str,
        client_secret: str,
        locale_site: str,
        locale_currency: str,
        locale_lang: str,
        transport: HttpTransport,
        timeout_sec: float,
        env_secrets: list[str],
        allow_404: bool = False,
    ) -> dict[str, Any] | None:
        failed_token = ""
        for attempt in range(2):
            token = self._get_access_token(
                base_url=base_url,
                client_id=client_id,
                client_secret=client_secret,
                transport=transport,
                timeout_sec=timeout_sec,
                env_secrets=env_secrets,
                failed_token=failed_token,
            )
            req_secrets = [*env_secrets, token]
            headers = {
                "Authorization": f"Bearer {token}",
                "X-DIGIKEY-Client-Id": client_id,
                "X-DIGIKEY-Locale-Site": locale_site,
                "X-DIGIKEY-Locale-Currency": locale_currency,
                "X-DIGIKEY-Locale-Language": locale_lang,
                "Accept": "application/json",
            }
            if body_bytes is not None:
                headers["Content-Type"] = "application/json"
            try:
                resp = transport(method, url, headers, body_bytes, timeout_sec)
            except ProviderError as exc:
                raise ProviderError(redact_secrets(str(exc), req_secrets)) from None
            except Exception as exc:
                raise ProviderError(redact_secrets(f"digikey search failed: {exc}", req_secrets)) from None
            if resp.status == 401 and attempt == 0:
                failed_token = token
                continue
            if allow_404 and resp.status == 404:
                return None
            return _decode_json_body(resp, provider=self.name, url=url, env_secrets=req_secrets)
        raise ProviderError("digikey search failed after token refresh")

    def _collect_products(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        raw_products: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        single_prod = data.get("Product")
        if isinstance(single_prod, dict):
            raw_products.append(single_prod)
        for field_name in ("ExactMatches", "Products"):
            items = data.get(field_name)
            if not isinstance(items, list):
                continue
            for prod in items:
                if not isinstance(prod, dict):
                    continue
                mpn_key = str(prod.get("ManufacturerProductNumber") or prod.get("ManufacturerPartNumber") or "").strip()
                var = self._pick_variation(prod.get("ProductVariations"))
                sku_key = str(var.get("DigiKeyProductNumber") or prod.get("DigiKeyPartNumber") or "").strip()
                dedup = (mpn_key, sku_key)
                if dedup in seen_keys:
                    continue
                seen_keys.add(dedup)
                raw_products.append(prod)
        return raw_products

    @staticmethod
    def _extract_package(prod: dict[str, Any], var: dict[str, Any]) -> str:
        package = ""
        params = prod.get("Parameters")
        if isinstance(params, list):
            for p in params:
                if not isinstance(p, dict):
                    continue
                ptext = str(p.get("ParameterText") or p.get("Parameter") or "").strip().lower()
                if ptext in ("package / case", "supplier device package", "package"):
                    pval = str(p.get("ValueText") or p.get("Value") or "").strip()
                    if pval:
                        package = pval
                        if ptext == "package / case":
                            break
        if not package and isinstance(var.get("PackageType"), dict):
            package = str(var["PackageType"].get("Name") or "")
        return package

    @staticmethod
    def _extract_price_breaks(
        prod: dict[str, Any], var: dict[str, Any], resp_currency: str
    ) -> list[dict[str, Any]]:
        raw_pricing = var.get("StandardPricing")
        if not isinstance(raw_pricing, list) or not raw_pricing:
            raw_pricing = prod.get("StandardPricing")
        price_breaks: list[dict[str, Any]] = []
        if isinstance(raw_pricing, list):
            for pb in raw_pricing:
                if not isinstance(pb, dict):
                    continue
                qty = _parse_positive_int(pb.get("BreakQuantity"), default=0)
                unit_price, cur = _parse_price(pb.get("UnitPrice"), default_currency=resp_currency)
                if qty >= 1 and unit_price is not None:
                    price_breaks.append({"qty": qty, "unit_price": unit_price, "currency": cur})
        return price_breaks

    def _parse_product(
        self, prod: dict[str, Any], *, resp_currency: str, in_stock_only: bool
    ) -> dict[str, Any] | None:
        var = self._pick_variation(prod.get("ProductVariations"))
        var_stock_raw = var.get("QuantityAvailableforPackageType") if var else None
        stock = (
            _parse_int_stock(var_stock_raw)
            if var_stock_raw is not None and str(var_stock_raw).strip() != ""
            else _parse_int_stock(prod.get("QuantityAvailable"))
        )
        if in_stock_only and stock <= 0:
            return None

        raw_mfr = prod.get("Manufacturer")
        manufacturer = str(raw_mfr.get("Name") or "") if isinstance(raw_mfr, dict) else str(raw_mfr or "")
        raw_desc = prod.get("Description")
        description = (
            str(raw_desc.get("ProductDescription") or raw_desc.get("DetailedDescription") or "")
            if isinstance(raw_desc, dict)
            else str(raw_desc or "")
        )
        raw_cat = prod.get("Category")
        category = str(raw_cat.get("Name") or "") if isinstance(raw_cat, dict) else str(raw_cat or "")
        raw_status = prod.get("ProductStatus")
        status_str = str(raw_status.get("Status") or "") if isinstance(raw_status, dict) else str(raw_status or "")
        if prod.get("Discontinued") is True or prod.get("EndOfLife") is True:
            status_str = "Obsolete"
        elif prod.get("NormallyStocking") is False and not status_str:
            status_str = "Unknown"

        raw_cls = prod.get("Classifications")
        rohs_raw = (
            raw_cls.get("RohsStatus")
            if isinstance(raw_cls, dict) and raw_cls.get("RohsStatus") is not None
            else prod.get("RohsStatus")
        )
        price_breaks = self._extract_price_breaks(prod, var, resp_currency)
        moq = _parse_positive_int(
            var.get("MinimumOrderQuantity") or prod.get("MinimumOrderQuantity"),
            default=0,
        )
        if moq <= 0:
            moq = min((b["qty"] for b in price_breaks), default=1)

        return _canonical_part(
            provider=self.name,
            mpn=str(prod.get("ManufacturerProductNumber") or prod.get("ManufacturerPartNumber") or ""),
            manufacturer=manufacturer,
            distributor_sku=str(var.get("DigiKeyProductNumber") or prod.get("DigiKeyPartNumber") or ""),
            description=description,
            category=category,
            package=self._extract_package(prod, var),
            stock=stock,
            moq=moq,
            lifecycle=status_str,
            rohs=rohs_raw,
            datasheet_url=str(prod.get("DatasheetUrl") or ""),
            product_url=str(prod.get("ProductUrl") or ""),
            price_breaks=price_breaks,
        )

    def search(
        self,
        *,
        query: str,
        limit: int,
        in_stock_only: bool,
        search_type: str,
        env: Mapping[str, str],
        transport: HttpTransport,
        timeout_sec: float,
    ) -> list[dict[str, Any]]:
        client_id = str(env.get("DIGIKEY_CLIENT_ID") or "").strip()
        client_secret = str(env.get("DIGIKEY_CLIENT_SECRET") or "").strip()
        if not client_id or not client_secret:
            raise ProviderError("DIGIKEY_CLIENT_ID and DIGIKEY_CLIENT_SECRET are not configured")

        env_secrets = [client_id, client_secret, *_collect_env_secrets(env)]
        base_url = self._base_url(env)
        locale_currency = str(env.get("DIGIKEY_LOCALE_CURRENCY") or "USD").strip().upper() or "USD"
        locale_site = str(env.get("DIGIKEY_LOCALE_SITE") or "US").strip().upper() or "US"
        locale_lang = str(env.get("DIGIKEY_LOCALE_LANGUAGE") or "en").strip() or "en"

        data: dict[str, Any] | None = None
        if search_type == "partnumber":
            encoded_pn = urllib.parse.quote(query, safe="")
            data = self._request_with_token_retry(
                method="GET",
                url=f"{base_url}/products/v4/search/{encoded_pn}/productdetails",
                body_bytes=None,
                base_url=base_url,
                client_id=client_id,
                client_secret=client_secret,
                locale_site=locale_site,
                locale_currency=locale_currency,
                locale_lang=locale_lang,
                transport=transport,
                timeout_sec=timeout_sec,
                env_secrets=env_secrets,
                allow_404=True,
            )

        if data is None:
            body_obj: dict[str, Any] = {"Keywords": query, "Limit": limit, "Offset": 0}
            if in_stock_only:
                body_obj["FilterOptionsRequest"] = {"MinimumQuantityAvailable": 1}
            data = self._request_with_token_retry(
                method="POST",
                url=f"{base_url}/products/v4/search/keyword",
                body_bytes=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
                base_url=base_url,
                client_id=client_id,
                client_secret=client_secret,
                locale_site=locale_site,
                locale_currency=locale_currency,
                locale_lang=locale_lang,
                transport=transport,
                timeout_sec=timeout_sec,
                env_secrets=env_secrets,
            )
            assert data is not None

        raw_lu = data.get("SearchLocaleUsed")
        locale_used: dict[str, Any] = raw_lu if isinstance(raw_lu, dict) else {}
        resp_currency = str(locale_used.get("Currency") or locale_currency).strip().upper() or locale_currency

        hits: list[dict[str, Any]] = []
        for prod in self._collect_products(data):
            parsed = self._parse_product(prod, resp_currency=resp_currency, in_stock_only=in_stock_only)
            if parsed is not None:
                hits.append(parsed)
                if len(hits) >= limit:
                    break
        return hits


class LcscAdapter(PartProviderAdapter):
    """LCSC / 立创 Open API adapter (domestic JLC JOP, international ips.lcsc.com, or HTTPS proxy)."""

    name = "lcsc"
    display_name = "LCSC"
    required_env_vars = ("LCSC_API_KEY", "LCSC_API_SECRET")
    jop_env_vars: tuple[str, ...] = ("JLC_APP_ID", "JLC_ACCESS_KEY", "JLC_SECRET_KEY")
    optional_env_vars = (
        "JLC_APP_ID",
        "JLC_ACCESS_KEY",
        "JLC_SECRET_KEY",
        "JLC_API_BASE",
        "LCSC_PUBLIC_ENDPOINT",
    )

    def _has_jop_keys(self, env: Mapping[str, str]) -> bool:
        return all(bool(str(env.get(k) or "").strip()) for k in self.jop_env_vars)

    def _has_partial_jop_keys(self, env: Mapping[str, str]) -> bool:
        present = sum(1 for k in self.jop_env_vars if str(env.get(k) or "").strip())
        return 0 < present < len(self.jop_env_vars)

    def _has_official_keys(self, env: Mapping[str, str]) -> bool:
        return bool(str(env.get("LCSC_API_KEY") or "").strip()) and bool(
            str(env.get("LCSC_API_SECRET") or "").strip()
        )

    def _raw_public_endpoint(self, env: Mapping[str, str]) -> str:
        return str(env.get("LCSC_PUBLIC_ENDPOINT") or "").strip()

    @staticmethod
    def _validate_jop_header_fields(app_id: str, access_key: str) -> str:
        for label, val in (("JLC_APP_ID", app_id), ("JLC_ACCESS_KEY", access_key)):
            if any(
                ord(ch) <= 0x20 or ord(ch) >= 0x7F or ch in ('"', "\\", ",", "=")
                for ch in val
            ):
                return f"{label} contains forbidden header characters"
        return ""

    def config_error(self, env: Mapping[str, str]) -> str:
        if self._has_jop_keys(env):
            app_id = str(env.get("JLC_APP_ID") or "").strip()
            access_key = str(env.get("JLC_ACCESS_KEY") or "").strip()
            hdr_err = self._validate_jop_header_fields(app_id, access_key)
            if hdr_err:
                return hdr_err
            raw_base = str(env.get("JLC_API_BASE") or "").strip()
            if raw_base:
                try:
                    validate_upstream_url(raw_base, label="JLC_API_BASE")
                except ProviderError as exc:
                    return str(exc)
            return ""
        if self._has_official_keys(env):
            raw_base = str(env.get("LCSC_API_BASE") or "").strip()
            if raw_base:
                try:
                    validate_upstream_url(raw_base, label="LCSC_API_BASE")
                except ProviderError as exc:
                    return str(exc)
            return ""
        raw_ep = self._raw_public_endpoint(env)
        if raw_ep:
            try:
                validate_upstream_url(raw_ep, label="LCSC_PUBLIC_ENDPOINT")
            except ProviderError as exc:
                return str(exc)
            return ""
        if self._has_partial_jop_keys(env):
            missing = [k for k in self.jop_env_vars if not str(env.get(k) or "").strip()]
            return f"incomplete JLC JOP credentials; missing: {', '.join(missing)}"
        return ""

    def is_configured(self, env: Mapping[str, str]) -> bool:
        return (
            self._has_jop_keys(env)
            or self._has_official_keys(env)
            or bool(self._raw_public_endpoint(env))
        )

    def mode(self, env: Mapping[str, str]) -> str:
        if self.config_error(env):
            return "unconfigured"
        if self._has_jop_keys(env):
            return "jop_api"
        if self._has_official_keys(env):
            return "official_api"
        if self._raw_public_endpoint(env):
            return "proxy_endpoint"
        return "unconfigured"

    def status(self, env: Mapping[str, str]) -> dict[str, Any]:
        has_jop = self._has_jop_keys(env)
        has_keys = self._has_official_keys(env)
        has_endpoint = bool(self._raw_public_endpoint(env))
        cfg_err = self.config_error(env)
        configured = (has_jop or has_keys or has_endpoint) and not cfg_err
        if has_jop:
            env_vars = list(self.jop_env_vars)
            missing_vars: list[str] = []
        elif has_keys:
            env_vars = list(self.required_env_vars)
            missing_vars = []
        elif has_endpoint:
            env_vars = ["LCSC_PUBLIC_ENDPOINT"]
            missing_vars = []
        elif self._has_partial_jop_keys(env):
            env_vars = list(self.jop_env_vars)
            missing_vars = [k for k in self.jop_env_vars if not str(env.get(k) or "").strip()]
        else:
            env_vars = list(self.required_env_vars)
            missing_vars = self.missing_env_vars(env)
        out: dict[str, Any] = {
            "configured": configured,
            "mode": self.mode(env),
            "env_vars": env_vars,
            "optional_env_vars": list(self.optional_env_vars),
            "missing_env_vars": missing_vars,
        }
        if cfg_err:
            out["config_error"] = cfg_err
        return out

    def _build_jop_request(
        self,
        env: Mapping[str, str],
        *,
        query: str,
        env_secrets: list[str],
    ) -> tuple[str, dict[str, str], bytes]:
        app_id = str(env.get("JLC_APP_ID") or "").strip()
        access_key = str(env.get("JLC_ACCESS_KEY") or "").strip()
        secret_key = str(env.get("JLC_SECRET_KEY") or "").strip()
        if not (app_id and access_key and secret_key):
            raise ProviderError("JLC_APP_ID/JLC_ACCESS_KEY/JLC_SECRET_KEY are not fully configured")
        hdr_err = self._validate_jop_header_fields(app_id, access_key)
        if hdr_err:
            raise ProviderError(hdr_err)
        base = str(env.get("JLC_API_BASE") or "https://open-api.jlc.com").strip().rstrip("/")
        base = validate_upstream_url(base, label="JLC_API_BASE")
        path = "/lcsc/openapi/product/search/global"
        body_str = json.dumps({"keyword": query}, ensure_ascii=False, separators=(",", ":"))
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        s2s = f"POST\n{path}\n{timestamp}\n{nonce}\n{body_str}\n"
        signature = base64.b64encode(
            hmac.new(secret_key.encode("utf-8"), s2s.encode("utf-8"), hashlib.sha256).digest()
        ).decode("ascii")
        env_secrets.append(signature)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": (
                f'JOP appid="{app_id}",accesskey="{access_key}",'
                f'nonce="{nonce}",timestamp="{timestamp}",signature="{signature}"'
            ),
        }
        return f"{base}{path}", headers, body_str.encode("utf-8")

    def _build_search_url(
        self,
        env: Mapping[str, str],
        *,
        query: str,
        limit: int,
        search_type: str,
        env_secrets: list[str],
    ) -> str:
        api_key = str(env.get("LCSC_API_KEY") or "").strip()
        api_secret = str(env.get("LCSC_API_SECRET") or "").strip()
        raw_ep = self._raw_public_endpoint(env)
        if api_key and api_secret:
            base = str(env.get("LCSC_API_BASE") or "https://ips.lcsc.com").strip().rstrip("/")
            base = validate_upstream_url(base, label="LCSC_API_BASE")
            timestamp = str(int(time.time()))
            nonce = secrets.token_hex(8)
            sign_raw = f"key={api_key}&nonce={nonce}&secret={api_secret}&timestamp={timestamp}"
            signature = hashlib.sha1(sign_raw.encode("utf-8"), usedforsecurity=False).hexdigest()  # LCSC API requires SHA-1 signing
            qs = urllib.parse.urlencode(
                {
                    "key": api_key,
                    "nonce": nonce,
                    "timestamp": timestamp,
                    "signature": signature,
                    "keyword": query,
                    "current_page": 1,
                    "page_size": limit,
                }
            )
            env_secrets.append(signature)
            return f"{base}/rest/wmsc2agent/search/product?{qs}"
        if raw_ep:
            public_ep = validate_upstream_url(raw_ep, label="LCSC_PUBLIC_ENDPOINT")
            parsed = urllib.parse.urlsplit(public_ep)
            existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            existing.extend([("keyword", query), ("limit", str(limit)), ("search_type", search_type)])
            return urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(existing), parsed.fragment)
            )
        raise ProviderError("LCSC_API_KEY/LCSC_API_SECRET or LCSC_PUBLIC_ENDPOINT is not configured")

    @staticmethod
    def _extract_price_breaks(
        item: dict[str, Any], explicit_lcsc_cur: str, default_currency: str
    ) -> list[dict[str, Any]]:
        raw_prices = (
            item.get("productPriceList")
            or item.get("priceList")
            or item.get("price_breaks")
            or []
        )
        if not isinstance(raw_prices, list):
            return []
        price_breaks: list[dict[str, Any]] = []
        for pb in raw_prices:
            if not isinstance(pb, dict):
                continue
            qty_raw = (
                pb.get("ladder")
                if pb.get("ladder") is not None
                else (
                    pb.get("startNumber")
                    if pb.get("startNumber") is not None
                    else (
                        pb.get("startStep")
                        if pb.get("startStep") is not None
                        else pb.get("qty", 0)
                    )
                )
            )
            qty = _parse_positive_int(qty_raw, default=0)
            usd_raw = pb.get("usdPrice")
            cny_raw = pb.get("cnyPrice")
            has_usd = usd_raw is not None and str(usd_raw).strip() != ""
            has_cny = cny_raw is not None and str(cny_raw).strip() != ""
            if explicit_lcsc_cur == "CNY" and has_cny:
                unit_price, cur = _parse_price(cny_raw, default_currency="CNY")
            elif has_usd and explicit_lcsc_cur != "CNY":
                unit_price, cur = _parse_price(usd_raw, default_currency="USD")
            elif has_cny:
                unit_price, cur = _parse_price(cny_raw, default_currency="CNY")
            elif has_usd:
                unit_price, cur = _parse_price(usd_raw, default_currency="USD")
            else:
                explicit_cur = str(pb.get("currency") or default_currency).strip().upper()
                disc_raw = pb.get("discountedPrice")
                orig_raw = pb.get("originPrice")
                if disc_raw is not None or orig_raw is not None:
                    unit_price, cur = _parse_price(disc_raw, default_currency=explicit_cur)
                    if unit_price is None:
                        unit_price, cur = _parse_price(orig_raw, default_currency=explicit_cur)
                else:
                    raw_p = (
                        pb.get("productPrice")
                        if pb.get("productPrice") is not None
                        else pb.get("unit_price", pb.get("price"))
                    )
                    unit_price, cur = _parse_price(raw_p, default_currency=explicit_cur)
            if qty >= 1 and unit_price is not None:
                price_breaks.append({"qty": qty, "unit_price": unit_price, "currency": cur})
        return price_breaks

    def _parse_item(
        self,
        item: Any,
        *,
        in_stock_only: bool,
        explicit_lcsc_cur: str,
        default_currency: str,
        is_jop: bool = False,
    ) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        raw_stock = item.get("stockNumber")
        if raw_stock is None:
            raw_stock = item.get("stock", item.get("availableStock"))
        if raw_stock is None and (
            item.get("gdStockNum") is not None or item.get("jsStockNum") is not None
        ):
            stock = _parse_int_stock(item.get("gdStockNum")) + _parse_int_stock(
                item.get("jsStockNum")
            )
        else:
            stock = _parse_int_stock(raw_stock)
        if in_stock_only and stock <= 0:
            return None
        sku = str(item.get("productCode") or item.get("lcscPart") or item.get("sku") or "").strip()
        raw_status = item.get("lifecycleStatus") or item.get("productStatus") or item.get("lifecycle")
        if not raw_status:
            if item.get("isDiscontinued") is True:
                raw_status = "Obsolete"
            elif item.get("isOnSale") is True:
                raw_status = "Active"
            else:
                raw_status = "Unknown"
        product_url = str(item.get("productUrl") or item.get("product_url") or item.get("url") or "").strip()
        if not product_url:
            raw_pid = item.get("productId")
            pid_str = ""
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
                pid_str = str(raw_pid)
            elif isinstance(raw_pid, str):
                pid_cand = raw_pid.strip()
                if pid_cand.isascii() and pid_cand.isdigit() and int(pid_cand) > 0:
                    pid_str = str(int(pid_cand))
            if is_jop and pid_str:
                product_url = f"https://item.szlcsc.com/{pid_str}.html"
            elif is_jop and sku:
                product_url = f"https://so.szlcsc.com/global.html?k={urllib.parse.quote(sku)}"
            elif sku:
                product_url = f"https://www.lcsc.com/product-detail/{urllib.parse.quote(sku)}.html"
        price_breaks = self._extract_price_breaks(item, explicit_lcsc_cur, default_currency)
        moq = _parse_positive_int(
            item.get("minBuyNumber") or item.get("minPacketNumber") or item.get("moq"),
            default=0,
        )
        if moq <= 0:
            moq = min((b["qty"] for b in price_breaks), default=1)
        return _canonical_part(
            provider=self.name,
            mpn=str(item.get("productModel") or item.get("mpn") or item.get("manufacturerPartNumber") or "").strip(),
            manufacturer=str(item.get("brandNameEn") or item.get("brandName") or item.get("manufacturer") or "").strip(),
            distributor_sku=sku,
            description=str(item.get("productIntroEn") or item.get("productDescEn") or item.get("description") or item.get("productName") or "").strip(),
            category=str(item.get("catalogName") or item.get("parentCatalogName") or item.get("category") or "").strip(),
            package=str(item.get("encapStandard") or item.get("standard") or item.get("package") or "").strip(),
            stock=stock,
            moq=moq,
            lifecycle=str(raw_status),
            rohs=item.get("rohs") if item.get("rohs") is not None else item.get("rohsStatus", item.get("isRohs")),
            datasheet_url=str(item.get("pdfUrl") or item.get("datasheetUrl") or item.get("datasheet_url") or "").strip(),
            product_url=product_url,
            price_breaks=price_breaks,
        )

    def search(
        self,
        *,
        query: str,
        limit: int,
        in_stock_only: bool,
        search_type: str,
        env: Mapping[str, str],
        transport: HttpTransport,
        timeout_sec: float,
    ) -> list[dict[str, Any]]:
        api_key = str(env.get("LCSC_API_KEY") or "").strip()
        api_secret = str(env.get("LCSC_API_SECRET") or "").strip()
        jlc_app_id = str(env.get("JLC_APP_ID") or "").strip()
        jlc_access_key = str(env.get("JLC_ACCESS_KEY") or "").strip()
        jlc_secret_key = str(env.get("JLC_SECRET_KEY") or "").strip()
        env_secrets = [
            api_key,
            api_secret,
            jlc_app_id,
            jlc_access_key,
            jlc_secret_key,
            *_collect_env_secrets(env),
        ]
        is_jop = self._has_jop_keys(env)
        if is_jop:
            url, headers, body_bytes = self._build_jop_request(
                env, query=query, env_secrets=env_secrets
            )
            method = "POST"
        else:
            url = self._build_search_url(
                env, query=query, limit=limit, search_type=search_type, env_secrets=env_secrets
            )
            headers = {"Accept": "application/json"}
            body_bytes = None
            method = "GET"
        try:
            resp = transport(method, url, headers, body_bytes, timeout_sec)
        except ProviderError as exc:
            raise ProviderError(redact_secrets(str(exc), env_secrets)) from None
        except Exception as exc:
            raise ProviderError(redact_secrets(f"lcsc request failed: {exc}", env_secrets)) from None

        data = _decode_json_body(resp, provider=self.name, url=url, env_secrets=env_secrets)
        code = data.get("code")
        code_str = "" if code is None else str(code).strip()
        if data.get("success") is False or (code_str not in ("", "0", "200")):
            msg = str(data.get("msg") or data.get("message") or f"code={code_str or 'error'}")
            raise ProviderError(redact_secrets(f"lcsc API error: {msg}", env_secrets))

        explicit_lcsc_cur = str(env.get("LCSC_CURRENCY") or "").strip().upper()
        if explicit_lcsc_cur == "RMB":
            explicit_lcsc_cur = "CNY"
        if is_jop:
            # Domestic JLC JOP priceList has no currency field and is always CNY.
            explicit_lcsc_cur = "CNY"
            default_currency = "CNY"
        else:
            default_currency = explicit_lcsc_cur or "USD"

        hits: list[dict[str, Any]] = []
        for item in self._extract_product_list(data):
            parsed = self._parse_item(
                item,
                in_stock_only=in_stock_only,
                explicit_lcsc_cur=explicit_lcsc_cur,
                default_currency=default_currency,
                is_jop=is_jop,
            )
            if parsed is not None:
                hits.append(parsed)
                if len(hits) >= limit:
                    break
        return hits

    @staticmethod
    def _extract_product_list(data: dict[str, Any]) -> list[Any]:
        result = data.get("result")
        if isinstance(result, dict):
            if isinstance(result.get("productList"), list):
                return result["productList"]
            vo = result.get("productSearchResultVO")
            if isinstance(vo, dict) and isinstance(vo.get("productList"), list):
                return vo["productList"]
            if isinstance(result.get("dataList"), list):
                return result["dataList"]
        if isinstance(result, list):
            return result
        for key in ("productList", "products", "results", "data"):
            val = data.get(key)
            if isinstance(val, list):
                return val
        return []


_ADAPTERS: dict[str, PartProviderAdapter] = {
    "mouser": MouserAdapter(),
    "digikey": DigiKeyAdapter(),
    "lcsc": LcscAdapter(),
}


def clear_token_cache() -> None:
    """Clear any cached OAuth tokens (primarily for test isolation)."""
    dk = _ADAPTERS.get("digikey")
    if isinstance(dk, DigiKeyAdapter):
        dk.clear_token_cache()


def _validate_providers(raw_providers: Any) -> tuple[list[str], dict[str, Any] | None]:
    if raw_providers is None:
        return list(SUPPORTED_PROVIDERS), None
    if not isinstance(raw_providers, list):
        return [], {
            "ok": False,
            "code": "INVALID_ARG",
            "error": "providers must be a list of distributor names",
        }
    if len(raw_providers) == 0:
        return list(SUPPORTED_PROVIDERS), None
    selected: list[str] = []
    seen: set[str] = set()
    for item in raw_providers:
        if not isinstance(item, str) or not item.strip():
            return [], {
                "ok": False,
                "code": "INVALID_ARG",
                "error": f"invalid provider name: {item!r} (supported: {', '.join(SUPPORTED_PROVIDERS)})",
            }
        norm = item.strip().lower()
        if norm not in _ADAPTERS:
            return [], {
                "ok": False,
                "code": "INVALID_ARG",
                "error": f"unsupported provider {item!r} (supported: {', '.join(SUPPORTED_PROVIDERS)})",
            }
        if norm not in seen:
            seen.add(norm)
            selected.append(norm)
    return selected, None


def _validate_limit(raw_limit: Any, *, default: int, field_name: str = "limit") -> tuple[int, dict[str, Any] | None]:
    if raw_limit is None:
        return default, None
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
        return 0, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": f"{field_name} must be a positive integer",
        }
    return min(raw_limit, MAX_SEARCH_LIMIT), None


def handle_provider_status(
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    eff_env = os.environ if env is None else env
    providers_info: dict[str, dict[str, Any]] = {}
    configured: list[str] = []
    unconfigured: list[str] = []
    for name in SUPPORTED_PROVIDERS:
        info = _ADAPTERS[name].status(eff_env)
        providers_info[name] = info
        if info["configured"]:
            configured.append(name)
        else:
            unconfigured.append(name)
    return {
        "ok": True,
        "configured_providers": configured,
        "unconfigured_providers": unconfigured,
        "timeout_sec": _get_timeout_sec(eff_env),
        "providers": providers_info,
    }


@dataclass(frozen=True)
class _SearchParams:
    query: str
    providers: tuple[str, ...]
    limit: int
    in_stock_only: bool
    search_type: str


@dataclass
class _ProviderPartition:
    provider_status: dict[str, dict[str, Any]]
    configured: list[str]
    unconfigured: list[str]
    config_errors: list[str]
    warnings: list[str]


def _parse_part_search_params(
    arguments: Mapping[str, Any],
) -> tuple[_SearchParams | None, dict[str, Any] | None]:
    raw_query = arguments.get("query")
    if not isinstance(raw_query, str) or not raw_query.strip():
        return None, {"ok": False, "code": "INVALID_ARG", "error": "query must be a non-empty string"}
    query = raw_query.strip()
    if len(query) > MAX_QUERY_LEN:
        return None, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": f"query length exceeds maximum {MAX_QUERY_LEN} characters",
        }
    providers, prov_err = _validate_providers(arguments.get("providers"))
    if prov_err is not None:
        return None, prov_err
    limit, lim_err = _validate_limit(
        arguments.get("limit"), default=DEFAULT_SEARCH_LIMIT, field_name="limit"
    )
    if lim_err is not None:
        return None, lim_err
    raw_in_stock = arguments.get("in_stock_only", False)
    if not isinstance(raw_in_stock, bool):
        return None, {"ok": False, "code": "INVALID_ARG", "error": "in_stock_only must be a boolean"}
    raw_search_type = arguments.get("search_type", "keyword")
    if not isinstance(raw_search_type, str) or raw_search_type.strip().lower() not in (
        "keyword",
        "partnumber",
    ):
        return None, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": "search_type must be 'keyword' or 'partnumber'",
        }
    return _SearchParams(
        query=query,
        providers=tuple(providers),
        limit=limit,
        in_stock_only=raw_in_stock,
        search_type=raw_search_type.strip().lower(),
    ), None


def _partition_provider_statuses(
    providers: tuple[str, ...] | list[str],
    eff_env: Mapping[str, str],
    env_secrets: list[str],
    *,
    bom_item_count: int | None = None,
) -> _ProviderPartition:
    provider_status: dict[str, dict[str, Any]] = {}
    configured: list[str] = []
    unconfigured: list[str] = []
    config_errors: list[str] = []
    warnings: list[str] = []
    for pname in providers:
        st = _ADAPTERS[pname].status(eff_env)
        cfg_err = str(st.get("config_error") or "")
        if cfg_err:
            config_errors.append(pname)
            safe_cfg_err = redact_secrets(cfg_err, env_secrets)
            entry: dict[str, Any] = {"status": "error", **st, "config_error": safe_cfg_err}
            if bom_item_count is not None:
                entry.update(
                    {"ok_queries": 0, "error_queries": bom_item_count, "last_error": safe_cfg_err}
                )
            else:
                entry["error"] = safe_cfg_err
            provider_status[pname] = entry
            warnings.append(f"{pname} configuration error: {safe_cfg_err}")
        elif st["configured"]:
            configured.append(pname)
            if bom_item_count is not None:
                provider_status[pname] = {"status": "ok", **st, "ok_queries": 0, "error_queries": 0}
        else:
            unconfigured.append(pname)
            provider_status[pname] = {"status": "unconfigured", **st}
    return _ProviderPartition(
        provider_status=provider_status,
        configured=configured,
        unconfigured=unconfigured,
        config_errors=config_errors,
        warnings=warnings,
    )


def _run_provider_search_one(
    pname: str,
    params: _SearchParams,
    eff_env: Mapping[str, str],
    eff_transport: HttpTransport,
    timeout_sec: float,
    env_secrets: list[str],
) -> tuple[str, list[dict[str, Any]], dict[str, Any], str]:
    adapter = _ADAPTERS[pname]
    started = time.monotonic()
    try:
        hits = adapter.search(
            query=params.query,
            limit=params.limit,
            in_stock_only=params.in_stock_only,
            search_type=params.search_type,
            env=eff_env,
            transport=eff_transport,
            timeout_sec=timeout_sec,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return (
            pname,
            hits,
            {
                "status": "ok",
                "configured": True,
                "mode": adapter.mode(eff_env),
                "count": len(hits),
                "elapsed_ms": elapsed_ms,
            },
            "",
        )
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        safe_err = redact_secrets(str(exc), env_secrets)
        return (
            pname,
            [],
            {
                "status": "error",
                "configured": True,
                "mode": adapter.mode(eff_env),
                "error": safe_err,
                "elapsed_ms": elapsed_ms,
            },
            f"{pname} query failed: {safe_err}",
        )


def handle_part_search(
    arguments: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    transport: HttpTransport | None = None,
    _serial_providers: bool = False,
) -> dict[str, Any]:
    eff_env = os.environ if env is None else env
    eff_transport = transport or _default_http_transport
    params, err = _parse_part_search_params(arguments)
    if err is not None or params is None:
        return err or {"ok": False, "code": "INVALID_ARG", "error": "invalid arguments"}

    timeout_sec = _get_timeout_sec(eff_env)
    env_secrets = _collect_env_secrets(eff_env)
    part = _partition_provider_statuses(params.providers, eff_env, env_secrets)
    provider_status = part.provider_status
    configured_providers = part.configured
    unconfigured_providers = part.unconfigured
    config_error_providers = part.config_errors
    warnings = part.warnings
    if not configured_providers and not config_error_providers:
        warnings.append(
            "No distributor API keys configured yet. Configure MOUSER_API_KEY, "
            "DIGIKEY_CLIENT_ID + DIGIKEY_CLIENT_SECRET, "
            "JLC_APP_ID + JLC_ACCESS_KEY + JLC_SECRET_KEY, or "
            "LCSC_API_KEY + LCSC_API_SECRET (or LCSC_PUBLIC_ENDPOINT) to query live stock and pricing."
        )
        return {
            "ok": True,
            "query": params.query,
            "search_type": params.search_type,
            "in_stock_only": params.in_stock_only,
            "configured_providers": [],
            "all_providers_failed": False,
            "results": [],
            "result_count": 0,
            "provider_status": provider_status,
            "warnings": warnings,
        }

    if unconfigured_providers:
        warnings.append(f"Skipped unconfigured providers: {', '.join(unconfigured_providers)}")

    hits_by_provider: dict[str, list[dict[str, Any]]] = {}
    if _serial_providers or len(configured_providers) <= 1:
        results = [
            _run_provider_search_one(
                pname, params, eff_env, eff_transport, timeout_sec, env_secrets
            )
            for pname in configured_providers
        ]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(configured_providers)) as pool:
            futs = [
                pool.submit(
                    _run_provider_search_one,
                    pname,
                    params,
                    eff_env,
                    eff_transport,
                    timeout_sec,
                    env_secrets,
                )
                for pname in configured_providers
            ]
            results = [fut.result() for fut in futs]

    for p, hits, pstat, warn in results:
        hits_by_provider[p] = hits
        provider_status[p] = pstat
        if warn:
            warnings.append(warn)

    merged_results: list[dict[str, Any]] = []
    ok_provider_count = 0
    for pname in configured_providers:
        if provider_status[pname].get("status") == "ok":
            ok_provider_count += 1
        merged_results.extend(hits_by_provider.get(pname, []))

    attempted_providers = [*configured_providers, *config_error_providers]
    if attempted_providers and ok_provider_count == 0:
        err_parts = [f"{p}: {provider_status[p].get('error', 'error')}" for p in attempted_providers]
        return {
            "ok": False,
            "code": "ALL_PROVIDERS_FAILED",
            "error": f"All configured providers failed: {'; '.join(err_parts)}",
            "all_providers_failed": True,
            "query": params.query,
            "search_type": params.search_type,
            "in_stock_only": params.in_stock_only,
            "configured_providers": configured_providers,
            "results": [],
            "result_count": 0,
            "provider_status": provider_status,
            "warnings": warnings,
        }
    return {
        "ok": True,
        "query": params.query,
        "search_type": params.search_type,
        "in_stock_only": params.in_stock_only,
        "configured_providers": configured_providers,
        "all_providers_failed": False,
        "results": merged_results,
        "result_count": len(merged_results),
        "provider_status": provider_status,
        "warnings": warnings,
    }


def _compute_price_at_qty(
    price_breaks: list[dict[str, Any]],
    qty: int,
    moq: int,
) -> tuple[float | None, float | None, str | None, bool, str]:
    """Compute (unit_price, extended_price, currency, moq_warning, warning_msg)."""
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        return None, None, None, True, "Requested qty must be a positive integer"

    valid_breaks = [
        b
        for b in price_breaks
        if isinstance(b, dict)
        and isinstance(b.get("qty"), int)
        and not isinstance(b.get("qty"), bool)
        and b["qty"] >= 1
        and isinstance(b.get("unit_price"), (int, float))
        and not isinstance(b.get("unit_price"), bool)
        and math.isfinite(float(b["unit_price"]))
        and float(b["unit_price"]) > 0
    ]
    sorted_breaks = sorted(valid_breaks, key=lambda b: b["qty"])
    eff_moq = max(1, moq) if (isinstance(moq, int) and not isinstance(moq, bool)) else 1
    if not sorted_breaks:
        if qty < eff_moq:
            return None, None, None, True, f"Requested qty {qty} is below MOQ {eff_moq}"
        return None, None, None, False, ""

    lowest_break_qty = sorted_breaks[0]["qty"]
    applicable = [b for b in sorted_breaks if b["qty"] <= qty]
    if applicable:
        chosen = applicable[-1]
        if qty < eff_moq:
            warn_msg = f"Requested qty {qty} is below MOQ {eff_moq}"
            moq_warn = True
        else:
            warn_msg = ""
            moq_warn = False
    else:
        chosen = sorted_breaks[0]
        req_min = max(eff_moq, lowest_break_qty)
        warn_msg = f"Requested qty {qty} is below minimum order/price-break qty {req_min}"
        moq_warn = True

    unit_price = round(float(chosen["unit_price"]), 6)
    extended_price = round(unit_price * qty, 4)
    currency = str(chosen.get("currency") or "USD").upper()
    return unit_price, extended_price, currency, moq_warn, warn_msg


def _normalize_mpn_token(text: str) -> str:
    return _MPN_NORM_RE.sub("", str(text or "").strip().upper())


def _mpn_match_tier(mpn: str, query: str) -> int:
    """Return 0 for exact normalized MPN match, 1 for prefix/substring match, 2 for general hit."""
    norm_mpn = _normalize_mpn_token(mpn)
    norm_q = _normalize_mpn_token(query)
    if not norm_mpn or not norm_q:
        return 2
    if norm_mpn == norm_q:
        return 0
    if len(norm_q) >= 3 and len(norm_mpn) >= 3:
        if norm_mpn.startswith(norm_q) or norm_q in norm_mpn or norm_mpn in norm_q:
            return 1
    return 2


def _evaluate_bom_candidate(
    hit: dict[str, Any],
    *,
    query: str,
    qty: int,
    target_unit_price: float | None,
    target_currency: str,
) -> dict[str, Any]:
    unit_price, ext_price, currency, moq_warning, moq_warning_msg = _compute_price_at_qty(
        hit.get("price_breaks") or [],
        qty,
        int(hit.get("moq") or 1),
    )
    stock = int(hit.get("stock") or 0)
    stock_ok = stock >= qty
    lifecycle_risk, lifecycle_reason = assess_lifecycle_risk(str(hit.get("lifecycle") or ""))
    over_target: bool | None = None
    if target_unit_price is not None and unit_price is not None and currency == target_currency:
        over_target = unit_price > target_unit_price

    evaluated = dict(hit)
    evaluated.update(
        {
            "requested_qty": qty,
            "mpn_match_tier": _mpn_match_tier(str(hit.get("mpn") or ""), query),
            "unit_price_at_qty": unit_price,
            "extended_price": ext_price,
            "currency": currency,
            "moq_warning": moq_warning,
            "moq_warning_detail": moq_warning_msg,
            "stock_ok": stock_ok,
            "lifecycle_risk": lifecycle_risk,
            "lifecycle_risk_reason": lifecycle_reason,
            "over_target": over_target,
        }
    )
    return evaluated


def _candidate_has_valid_price(c: dict[str, Any]) -> bool:
    p = c.get("unit_price_at_qty")
    return isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(float(p)) and float(p) > 0


def _rank_within_single_currency(c: dict[str, Any]) -> tuple[int, int, int, int, int, float, int]:
    mpn_tier = int(c.get("mpn_match_tier", 2))
    is_in_stock_active = 0 if (c["stock_ok"] and not c["lifecycle_risk"]) else 1
    not_risky = 0 if not c["lifecycle_risk"] else 1
    in_stock = 0 if c["stock_ok"] else 1
    priced = _candidate_has_valid_price(c)
    has_price = 0 if priced else 1
    price_val = float(c["unit_price_at_qty"]) if priced else float("inf")
    neg_stock = -int(c.get("stock") or 0)
    return (mpn_tier, is_in_stock_active, not_risky, in_stock, has_price, price_val, neg_stock)


def _select_best_bom_candidate(
    candidates: list[dict[str, Any]],
    *,
    preferred_currency: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    """Select best BOM candidate without comparing raw prices across different currencies.

    Returns ``(selected, best_by_currency)``.
    """
    if not candidates:
        return None, {}

    by_currency_buckets: dict[str, list[dict[str, Any]]] = {}
    unpriced_candidates: list[dict[str, Any]] = []
    for cand in candidates:
        cur = str(cand.get("currency") or "").strip().upper()
        if _candidate_has_valid_price(cand) and cur:
            by_currency_buckets.setdefault(cur, []).append(cand)
        else:
            unpriced_candidates.append(cand)

    best_by_currency: dict[str, dict[str, Any]] = {
        cur: min(bucket, key=_rank_within_single_currency)
        for cur, bucket in sorted(by_currency_buckets.items())
    }

    if len(best_by_currency) == 0:
        return min(unpriced_candidates, key=_rank_within_single_currency), {}

    if len(best_by_currency) == 1:
        sole_winner = next(iter(best_by_currency.values()))
        pool = [sole_winner, *unpriced_candidates]
        return min(pool, key=_rank_within_single_currency), best_by_currency

    # Multiple currencies present: compare prices ONLY within each currency (already done in
    # best_by_currency). Across currencies, rank by relevance, availability, explicit target
    # currency match, and stock — NEVER raw numeric unit_price across USD vs CNY/JPY!
    pref = (preferred_currency or "").strip().upper()
    provider_order = {name: idx for idx, name in enumerate(SUPPORTED_PROVIDERS)}

    def _rank_cross_currency(c: dict[str, Any]) -> tuple[int, int, int, int, int, int, int, int]:
        mpn_tier = int(c.get("mpn_match_tier", 2))
        is_in_stock_active = 0 if (c["stock_ok"] and not c["lifecycle_risk"]) else 1
        not_risky = 0 if not c["lifecycle_risk"] else 1
        in_stock = 0 if c["stock_ok"] else 1
        has_price = 0 if _candidate_has_valid_price(c) else 1
        cur_pref_miss = 0 if (pref and str(c.get("currency") or "").upper() == pref) else (1 if pref else 0)
        neg_stock = -int(c.get("stock") or 0)
        prov_idx = provider_order.get(str(c.get("provider") or ""), 99)
        return (mpn_tier, is_in_stock_active, not_risky, in_stock, has_price, cur_pref_miss, neg_stock, prov_idx)

    pool = [*best_by_currency.values(), *unpriced_candidates]
    return min(pool, key=_rank_cross_currency), best_by_currency


def _validate_bom_item(idx: int, raw_item: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not isinstance(raw_item, dict):
        return None, {"ok": False, "code": "INVALID_ARG", "error": f"items[{idx}] must be an object"}
    q = raw_item.get("query")
    if not isinstance(q, str) or not q.strip():
        return None, {"ok": False, "code": "INVALID_ARG", "error": f"items[{idx}].query must be a non-empty string"}
    q_clean = q.strip()
    if len(q_clean) > MAX_QUERY_LEN:
        return None, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": f"items[{idx}].query exceeds maximum {MAX_QUERY_LEN} characters",
        }
    qty = raw_item.get("qty")
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        return None, {"ok": False, "code": "INVALID_ARG", "error": f"items[{idx}].qty must be a positive integer"}
    raw_target = raw_item.get("target_unit_price")
    target_price: float | None = None
    if raw_target is not None:
        if (
            isinstance(raw_target, bool)
            or not isinstance(raw_target, (int, float))
            or not math.isfinite(float(raw_target))
            or float(raw_target) < 0
        ):
            return None, {
                "ok": False,
                "code": "INVALID_ARG",
                "error": f"items[{idx}].target_unit_price must be a finite non-negative number",
            }
        target_price = float(raw_target)
    raw_target_cur = raw_item.get("target_currency")
    explicit_currency = bool(raw_target_cur and str(raw_target_cur).strip()) or (target_price is not None)
    target_currency = str(raw_target_cur or "USD").strip().upper() or "USD"
    if target_currency == "RMB":
        target_currency = "CNY"
    search_type = str(raw_item.get("search_type") or "keyword").strip().lower()
    if search_type not in ("keyword", "partnumber"):
        return None, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": f"items[{idx}].search_type must be 'keyword' or 'partnumber'",
        }
    return {
        "ref": str(raw_item.get("ref") or "").strip() or f"ITEM-{idx + 1}",
        "query": q_clean,
        "qty": qty,
        "target_unit_price": target_price,
        "target_currency": target_currency,
        "explicit_currency": explicit_currency,
        "search_type": search_type,
    }, None


def _parse_compare_bom_args(
    arguments: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[str], int, dict[str, Any] | None]:
    raw_items = arguments.get("items")
    if not isinstance(raw_items, list) or len(raw_items) == 0:
        return [], [], 0, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": "items must be a non-empty list of BOM items",
        }
    if len(raw_items) > MAX_BOM_ITEMS:
        return [], [], 0, {
            "ok": False,
            "code": "INVALID_ARG",
            "error": f"items exceeds maximum of {MAX_BOM_ITEMS} items per call (got {len(raw_items)})",
        }
    providers, prov_err = _validate_providers(arguments.get("providers"))
    if prov_err is not None:
        return [], [], 0, prov_err
    limit_per_item, lim_err = _validate_limit(
        arguments.get("limit_per_item"),
        default=DEFAULT_BOM_LIMIT_PER_ITEM,
        field_name="limit_per_item",
    )
    if lim_err is not None:
        return [], [], 0, lim_err
    validated_items: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(raw_items):
        item, err = _validate_bom_item(idx, raw_item)
        if err is not None or item is None:
            return [], [], 0, err or {"ok": False, "code": "INVALID_ARG", "error": "invalid BOM item"}
        validated_items.append(item)
    return validated_items, providers, limit_per_item, None


def _build_unconfigured_bom_response(
    validated_items: list[dict[str, Any]],
    provider_status: dict[str, dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    warnings.append(
        "No distributor API keys configured yet. Configure MOUSER_API_KEY, "
        "DIGIKEY_CLIENT_ID + DIGIKEY_CLIENT_SECRET, "
        "JLC_APP_ID + JLC_ACCESS_KEY + JLC_SECRET_KEY, or "
        "LCSC_API_KEY + LCSC_API_SECRET (or LCSC_PUBLIC_ENDPOINT) to run live BOM pricing and stock checks."
    )
    return {
        "ok": True,
        "configured_providers": [],
        "all_providers_failed": False,
        "provider_status": provider_status,
        "warnings": warnings,
        "items": [
            {
                "ref": it["ref"],
                "query": it["query"],
                "qty": it["qty"],
                "target_unit_price": it["target_unit_price"],
                "target_currency": it["target_currency"],
                "status": "unconfigured",
                "selected": None,
                "best_by_currency": {},
                "candidates": [],
                "risk_reasons": [],
            }
            for it in validated_items
        ],
        "summary": {
            "total_items": len(validated_items),
            "matched_items": 0,
            "in_stock_active_items": 0,
            "unmatched_items": len(validated_items),
            "provider_error_items": 0,
            "risk_item_count": 0,
            "totals_by_currency": {},
            "risk_items": [],
        },
    }


def _fetch_bom_search_cache(
    unique_keys: list[tuple[str, str]],
    active_providers: list[str],
    limit_per_item: int,
    eff_env: Mapping[str, str],
    eff_transport: HttpTransport,
    env_secrets: list[str],
) -> dict[tuple[str, str], dict[str, Any]]:
    def _fetch_unique(key: tuple[str, str]) -> tuple[tuple[str, str], dict[str, Any]]:
        q_str, stype = key
        try:
            res = handle_part_search(
                {
                    "query": q_str,
                    "providers": active_providers,
                    "limit": limit_per_item,
                    "in_stock_only": False,
                    "search_type": stype,
                },
                env=eff_env,
                transport=eff_transport,
                _serial_providers=(len(unique_keys) > 1),
            )
            return key, res
        except Exception as exc:
            safe_err = redact_secrets(str(exc), env_secrets)
            return key, {
                "ok": False,
                "code": "ALL_PROVIDERS_FAILED",
                "all_providers_failed": True,
                "results": [],
                "provider_status": {p: {"status": "error", "error": safe_err} for p in active_providers},
                "warnings": [f"query {q_str!r} failed: {safe_err}"],
            }

    search_cache: dict[tuple[str, str], dict[str, Any]] = {}
    workers = min(MAX_BOM_CONCURRENCY, len(unique_keys))
    if workers <= 1:
        for uk in unique_keys:
            k, res = _fetch_unique(uk)
            search_cache[k] = res
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for fut in [pool.submit(_fetch_unique, uk) for uk in unique_keys]:
                k, res = fut.result()
                search_cache[k] = res
    return search_cache


def _aggregate_bom_provider_status(
    unique_keys: list[tuple[str, str]],
    search_cache: dict[tuple[str, str], dict[str, Any]],
    configured_providers: list[str],
    provider_status: dict[str, dict[str, Any]],
    warnings: list[str],
) -> None:
    seen_warnings: set[str] = set(warnings)
    for uk in unique_keys:
        sres = search_cache[uk]
        for w in sres.get("warnings") or []:
            if w not in seen_warnings:
                seen_warnings.add(w)
                warnings.append(w)
        s_pstat = sres.get("provider_status") or {}
        for pname in configured_providers:
            entry = s_pstat.get(pname)
            if not isinstance(entry, dict):
                continue
            if entry.get("status") == "ok":
                provider_status[pname]["ok_queries"] += 1
            elif entry.get("status") == "error":
                provider_status[pname]["error_queries"] += 1
                if entry.get("error"):
                    provider_status[pname]["last_error"] = entry["error"]

    for pname in configured_providers:
        ok_q = provider_status[pname]["ok_queries"]
        err_q = provider_status[pname]["error_queries"]
        if err_q > 0 and ok_q == 0:
            provider_status[pname]["status"] = "error"
        elif err_q > 0 and ok_q > 0:
            provider_status[pname]["status"] = "partial_error"
        else:
            provider_status[pname]["status"] = "ok"


def _evaluate_bom_item_entry(
    item: dict[str, Any],
    search_res: dict[str, Any],
    totals_by_currency: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    all_prov_failed_item = bool(search_res.get("all_providers_failed"))
    evaluated = [
        _evaluate_bom_candidate(
            hit,
            query=item["query"],
            qty=item["qty"],
            target_unit_price=item["target_unit_price"],
            target_currency=item["target_currency"],
        )
        for hit in (search_res.get("results") or [])
    ]
    pref_cur = item["target_currency"] if item["explicit_currency"] else None
    selected, best_by_currency = _select_best_bom_candidate(evaluated, preferred_currency=pref_cur)

    risk_reasons: list[str] = []
    if all_prov_failed_item and selected is None:
        status, outcome = "provider_error", "provider_error"
        risk_reasons.append("provider_error")
    elif selected is None:
        status, outcome = "unmatched", "unmatched"
        risk_reasons.append("no_match")
    else:
        outcome = "in_stock_active" if (selected["stock_ok"] and not selected["lifecycle_risk"]) else "matched"
        if not selected["stock_ok"]:
            risk_reasons.append("insufficient_stock")
        if selected["lifecycle_risk"]:
            risk_reasons.append(f"lifecycle_risk:{selected['lifecycle_risk_reason']}")
        if selected["moq_warning"]:
            risk_reasons.append("below_moq")
        if selected["over_target"] is True:
            risk_reasons.append("over_target")
        status = "risk" if risk_reasons else "ok"
        if selected["extended_price"] is not None and selected["currency"]:
            cur = selected["currency"]
            bucket = totals_by_currency.setdefault(cur, {"extended_price": 0.0, "item_count": 0})
            bucket["extended_price"] = round(bucket["extended_price"] + float(selected["extended_price"]), 4)
            bucket["item_count"] += 1

    entry_out: dict[str, Any] = {
        "ref": item["ref"],
        "query": item["query"],
        "qty": item["qty"],
        "target_unit_price": item["target_unit_price"],
        "target_currency": item["target_currency"],
        "status": status,
        "selected": selected,
        "best_by_currency": best_by_currency,
        "candidates": evaluated,
        "risk_reasons": risk_reasons,
    }
    if len(best_by_currency) > 1:
        entry_out["multi_currency_candidates"] = True
    risk_entry = (
        {
            "ref": item["ref"],
            "query": item["query"],
            "qty": item["qty"],
            "reasons": risk_reasons,
            "selected_provider": selected["provider"] if selected else "",
            "selected_mpn": selected["mpn"] if selected else "",
            "lifecycle": selected["lifecycle"] if selected else "",
            "stock": selected["stock"] if selected else 0,
            "unit_price_at_qty": selected["unit_price_at_qty"] if selected else None,
            "currency": selected["currency"] if selected else None,
        }
        if risk_reasons
        else None
    )
    return entry_out, outcome, risk_entry


def handle_compare_bom(
    arguments: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    transport: HttpTransport | None = None,
) -> dict[str, Any]:
    eff_env = os.environ if env is None else env
    eff_transport = transport or _default_http_transport
    validated_items, providers, limit_per_item, err = _parse_compare_bom_args(arguments)
    if err is not None:
        return err

    env_secrets = _collect_env_secrets(eff_env)
    part = _partition_provider_statuses(
        providers, eff_env, env_secrets, bom_item_count=len(validated_items)
    )
    provider_status = part.provider_status
    configured_providers = part.configured
    unconfigured_providers = part.unconfigured
    config_error_providers = part.config_errors
    warnings = part.warnings
    if not configured_providers and not config_error_providers:
        return _build_unconfigured_bom_response(validated_items, provider_status, warnings)

    if unconfigured_providers:
        warnings.append(f"Skipped unconfigured providers: {', '.join(unconfigured_providers)}")

    unique_keys = list(dict.fromkeys((it["query"], it["search_type"]) for it in validated_items))
    search_cache = _fetch_bom_search_cache(
        unique_keys,
        [*configured_providers, *config_error_providers],
        limit_per_item,
        eff_env,
        eff_transport,
        env_secrets,
    )
    _aggregate_bom_provider_status(
        unique_keys, search_cache, configured_providers, provider_status, warnings
    )

    item_results: list[dict[str, Any]] = []
    totals_by_currency: dict[str, dict[str, Any]] = {}
    risk_items: list[dict[str, Any]] = []
    counts = {"matched": 0, "in_stock_active": 0, "unmatched": 0, "provider_error": 0}
    for item in validated_items:
        entry_out, outcome, risk_entry = _evaluate_bom_item_entry(
            item, search_cache[(item["query"], item["search_type"])], totals_by_currency
        )
        item_results.append(entry_out)
        if outcome == "in_stock_active":
            counts["matched"] += 1
            counts["in_stock_active"] += 1
        else:
            counts[outcome] += 1
        if risk_entry is not None:
            risk_items.append(risk_entry)

    summary = {
        "total_items": len(item_results),
        "matched_items": counts["matched"],
        "in_stock_active_items": counts["in_stock_active"],
        "unmatched_items": counts["unmatched"],
        "provider_error_items": counts["provider_error"],
        "risk_item_count": len(risk_items),
        "totals_by_currency": totals_by_currency,
        "risk_items": risk_items,
    }
    if counts["provider_error"] == len(item_results) and len(item_results) > 0:
        return {
            "ok": False,
            "code": "ALL_PROVIDERS_FAILED",
            "error": "All configured distributor providers failed for every BOM item",
            "all_providers_failed": True,
            "configured_providers": configured_providers,
            "provider_status": provider_status,
            "warnings": warnings,
            "items": item_results,
            "summary": summary,
        }
    return {
        "ok": True,
        "configured_providers": configured_providers,
        "all_providers_failed": False,
        "provider_status": provider_status,
        "warnings": warnings,
        "items": item_results,
        "summary": summary,
    }


def describe_tools() -> dict[str, Any]:
    """ToolGatewayServer ``--describe`` manifest for multi-distributor part search & BOM check."""
    return {
        "tools": [
            {
                "name": "part_provider_status",
                "action": "part_provider_status",
                "description": (
                    "Check configuration diagnostics for supported electronic component distributors "
                    "(Mouser, DigiKey, LCSC) without revealing any API key values."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            {
                "name": "part_search",
                "action": "part_search",
                "description": (
                    "Search electronic components across configured distributors (Mouser, DigiKey, LCSC) "
                    "in parallel and return normalized stock, MOQ, lifecycle, RoHS, datasheet, and price breaks."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Keyword or manufacturer part number (MPN), e.g. 'TPA3255DDVR' or 'STM32F407'",
                        },
                        "providers": {
                            "type": "array",
                            "items": {"type": "string", "enum": list(SUPPORTED_PROVIDERS)},
                            "description": "Optional subset of distributors to query (default: all configured distributors)",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_SEARCH_LIMIT,
                            "description": f"Max hits per distributor (default {DEFAULT_SEARCH_LIMIT}, max {MAX_SEARCH_LIMIT})",
                        },
                        "in_stock_only": {
                            "type": "boolean",
                            "description": "When true, only return parts with stock > 0",
                        },
                        "search_type": {
                            "type": "string",
                            "enum": ["keyword", "partnumber"],
                            "description": "Search mode: 'keyword' (default) or 'partnumber'",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "part_compare_bom",
                "action": "part_compare_bom",
                "description": (
                    "Cross-check a BOM list (up to 30 items) across configured distributors to compute "
                    "quantity-break unit/extended pricing, stock sufficiency, MOQ warnings, target price deltas, "
                    "and lifecycle risks (Obsolete/EOL/NRND/Discontinued/Last Time Buy)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": MAX_BOM_ITEMS,
                            "description": "BOM lines to cross-check (max 30 items per call)",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "ref": {
                                        "type": "string",
                                        "description": "Board designator / line reference, e.g. 'U1'",
                                    },
                                    "query": {
                                        "type": "string",
                                        "description": "MPN or component search query",
                                    },
                                    "qty": {
                                        "type": "integer",
                                        "minimum": 1,
                                        "description": "Required build quantity",
                                    },
                                    "target_unit_price": {
                                        "type": "number",
                                        "minimum": 0,
                                        "description": "Optional target unit price for budget comparison",
                                    },
                                    "target_currency": {
                                        "type": "string",
                                        "description": "Optional target price currency code (default 'USD')",
                                    },
                                    "search_type": {
                                        "type": "string",
                                        "enum": ["keyword", "partnumber"],
                                        "description": "Optional per-item search mode (default 'keyword')",
                                    },
                                },
                                "required": ["query", "qty"],
                            },
                        },
                        "providers": {
                            "type": "array",
                            "items": {"type": "string", "enum": list(SUPPORTED_PROVIDERS)},
                            "description": "Optional subset of distributors to query",
                        },
                        "limit_per_item": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_SEARCH_LIMIT,
                            "description": f"Max candidate hits per distributor per BOM item (default {DEFAULT_BOM_LIMIT_PER_ITEM})",
                        },
                    },
                    "required": ["items"],
                    "additionalProperties": False,
                },
            },
        ]
    }


def _normalize_action_name(raw_action: str, raw_tool: str = "") -> str:
    cand = str(raw_action or "").strip()
    if not cand and raw_tool:
        t = str(raw_tool).strip()
        cand = t.rsplit("__", 1)[-1] if t.startswith("mcp__") else t
    aliases = {
        "part_provider_status": "part_provider_status",
        "provider_status": "part_provider_status",
        "status": "part_provider_status",
        "part_search": "part_search",
        "search": "part_search",
        "part_compare_bom": "part_compare_bom",
        "compare_bom": "part_compare_bom",
    }
    return aliases.get(cand, cand)


def invoke_action(
    *,
    action: str,
    arguments: Mapping[str, Any] | None = None,
    caller: Mapping[str, Any] | None = None,
    tool: str = "",
    env: Mapping[str, str] | None = None,
    transport: HttpTransport | None = None,
) -> dict[str, Any]:
    _ = caller  # Read-only generic catalog lookup; no tenant-specific ACLs required
    args = arguments if isinstance(arguments, Mapping) else {}
    norm_action = _normalize_action_name(action, tool)

    if norm_action == "part_provider_status":
        return handle_provider_status(env=env)
    if norm_action == "part_search":
        return handle_part_search(args, env=env, transport=transport)
    if norm_action == "part_compare_bom":
        return handle_compare_bom(args, env=env, transport=transport)
    return {
        "ok": False,
        "code": "UNKNOWN_ACTION",
        "error": f"unknown action: {action or tool}",
    }


def main(argv: list[str] | None = None) -> int:
    reconfigure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    if raw_argv == ["--describe"]:
        print(json.dumps(describe_tools(), ensure_ascii=False))
        return 0

    if raw_argv == [] or raw_argv == ["--invoke"]:
        try:
            raw_in = sys.stdin.read()
            payload = json.loads(raw_in or "{}")
            if not isinstance(payload, dict):
                print(
                    json.dumps(
                        {"ok": False, "code": "INVALID_PAYLOAD", "error": "stdin payload must be a JSON object"},
                        ensure_ascii=False,
                    )
                )
                return 0
            action = str(payload.get("action") or "").strip()
            tool = str(payload.get("tool") or "").strip()
            arguments = payload.get("arguments") or {}
            caller = payload.get("caller") or {}
            result = invoke_action(action=action, arguments=arguments, caller=caller, tool=tool)
        except Exception as exc:
            safe_err = redact_secrets(str(exc), _collect_env_secrets(os.environ))
            print(
                json.dumps(
                    {"ok": False, "code": "INTERNAL_ERROR", "error": safe_err},
                    ensure_ascii=False,
                )
            )
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0

    parser = argparse.ArgumentParser(
        prog="pulsar-part-search",
        description="Generic multi-distributor electronic component search & BOM cross-check exec service",
    )
    parser.add_argument(
        "--describe",
        action="store_true",
        help="Emit ToolGatewayServer exec tool manifest JSON and exit",
    )
    parser.add_argument(
        "--invoke",
        action="store_true",
        help="Read ToolGatewayServer JSON invocation payload from stdin and emit JSON to stdout",
    )
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="Show distributor API configuration diagnostics (never prints secrets)")
    ns = parser.parse_args(raw_argv)
    if ns.cmd == "status":
        print(json.dumps(handle_provider_status(), ensure_ascii=False, indent=2))
        return 0
    parser.error("expected --describe, --invoke (or empty argv for stdin JSON), or 'status'")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
