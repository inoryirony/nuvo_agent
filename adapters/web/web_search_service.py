#!/usr/bin/env python3
"""Pure-stdlib Pulsar `kind: exec` adapter for public web search and direct URL fetch.

Tools:
- `web_search`: POST `https://api.deepseek.com/v1/tools/search` (requires `DEEPSEEK_API_KEY`).
- `web_fetch`:  Direct public HTTP/HTTPS GET with stdlib HTMLParser extraction
  (NO `DEEPSEEK_API_KEY` required; completely decoupled from `web_search`).

Security:
- `DEEPSEEK_API_KEY` is used only by `web_search` and redacted from all errors/logs.
- Enforces fail-closed SSRF protection on target URLs and every redirect hop (max 5 hops):
  blocks private/loopback/link-local/CGNAT/reserved/multicast/unspecified IPv4 & IPv6,
  IPv4-mapped IPv6, 6to4 (`2002::/16`), Teredo (`2001::/32`), `localhost`, `.local`,
  `.internal`, `.localhost`, and fails closed on DNS resolution errors (`socket.gaierror`).
- Sends zero authentication headers on `web_fetch` and strips auth/cookie headers on redirect.
- Bounds both raw wire bytes and decompressed gzip/deflate bytes to 4 MiB.
"""

from __future__ import annotations

import codecs
import contextvars
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

SERVICE_NAME = "web_search"
LOCK_NAME = "web_search"

DEFAULT_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
_SEARCH_TIMEOUT_SEC = 20.0
_FETCH_TIMEOUT_SEC = 25.0
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_REDIRECTS = 5
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__web_search__",)

_BLOCKED_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fec0::/10"),
)
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost")
_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_CHARSET_HEADER_RE = re.compile(r"charset\s*=\s*['\"]?([A-Za-z0-9._\-]+)", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    rb"<meta[^>]+charset\s*=\s*['\"]?\s*([A-Za-z0-9._\-]+)",
    re.IGNORECASE,
)
_UNSAFE_TEXT_CODECS = frozenset(
    {
        "idna",
        "punycode",
        "rot-13",
        "base64",
        "base64-codec",
        "hex",
        "hex-codec",
        "bz2",
        "bz2-codec",
        "zlib",
        "zlib-codec",
        "uu",
        "uu-codec",
        "quopri",
        "quopri-codec",
        "raw-unicode-escape",
        "unicode-escape",
    }
)
_DIRECT_FETCH_HEADERS: dict[str, str] = {
    "User-Agent": "NuVo-WebFetch/1.0 (+public-read-only)",
    "Accept": "text/html, application/xhtml+xml, text/plain, application/json, text/markdown;q=0.9, */*;q=0.5",
    "Accept-Encoding": "gzip, deflate",
}
_LAST_VALIDATED_IPS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "_LAST_VALIDATED_IPS", default=None
)
_PASSTHROUGH_MIME_TYPES = frozenset(
    {
        "text/plain",
        "application/json",
        "text/markdown",
        "text/x-markdown",
        "text/csv",
        "application/xml",
        "text/xml",
    }
)
_HTML_MIME_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_SKIP_HTML_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
_BLOCK_HTML_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
)


def _get_api_key() -> str:
    return str(os.environ.get("DEEPSEEK_API_KEY") or "").strip()


def _redact_secret(text: str, secret: str) -> str:
    out = str(text or "")
    if secret:
        out = out.replace(secret, "<redacted>")
    return re.sub(r"Bearer\s+[A-Za-z0-9._\-]+", "Bearer <redacted>", out, flags=re.IGNORECASE)


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_blocked_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and _is_blocked_ip(ip.sixtofour):
            return True
        if ip.teredo is not None:
            server_ip, client_ip = ip.teredo
            if _is_blocked_ip(server_ip) or _is_blocked_ip(client_ip):
                return True
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return True
    return any(ip in net for net in _BLOCKED_NETWORKS if ip.version == net.version)


def _try_parse_literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    # Catch alternate IPv4 notations (e.g. 2130706433, 0x7f000001, 0177.0.0.1, 127.1).
    try:
        packed = socket.inet_aton(host)
        return ipaddress.IPv4Address(packed)
    except OSError:
        return None


def _resolve_host_ips(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve hostname to IPs, failing closed on any DNS/socket error or empty result."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        raise AdapterError(
            "DNS_RESOLUTION_FAILED",
            f"安全限制：无法解析主机名（{host}），已按 fail-closed 拒绝请求（{type(exc).__name__}）。",
        ) from exc
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ips.append(ipaddress.ip_address(raw_ip))
        except ValueError:
            continue
    if not ips:
        raise AdapterError(
            "DNS_RESOLUTION_FAILED",
            f"安全限制：主机名（{host}）未解析出有效 IP 地址，已按 fail-closed 拒绝请求。",
        )
    return ips


def _validate_public_url_with_ips(raw_url: str, *, resolve_dns: bool = True) -> tuple[str, list[str]]:
    """Validate URL syntax, control chars, credentials, scheme, hostname, literal IP, and DNS targets."""
    raw = str(raw_url or "")
    if _CTRL_CHAR_RE.search(raw):
        raise AdapterError("INVALID_URL", "无效 URL：包含非法控制字符。")
    url = raw.strip()
    if not url:
        raise AdapterError("INVALID_URL", "无效 URL：不能为空。")
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        raw_host = parsed.hostname or ""
        explicit_port = parsed.port
        has_userinfo = parsed.username is not None or parsed.password is not None
    except ValueError as exc:
        raise AdapterError("INVALID_URL", f"无效 URL 语法或端口：{exc}") from exc

    if scheme not in ("http", "https"):
        raise AdapterError("INVALID_SCHEME", f"仅支持 http/https 协议，已拒绝：{scheme or '(empty)'}")
    if has_userinfo:
        raise AdapterError("INVALID_URL", "无效 URL：禁止包含用户名或密码。")
    if explicit_port is not None and not (1 <= explicit_port <= 65535):
        raise AdapterError("INVALID_URL", f"无效 URL 端口：{explicit_port}")

    host = raw_host.strip().lower().strip("[]").rstrip(".")
    if not host:
        raise AdapterError("INVALID_URL", f"无效 URL（缺少主机名）：{url}")
    # Strip IPv6 zone identifier (e.g. fe80::1%eth0)
    host_no_zone = host.split("%", 1)[0]
    if host_no_zone in _BLOCKED_HOSTNAMES or host_no_zone.endswith(_BLOCKED_SUFFIXES):
        raise AdapterError("SSRF_BLOCKED", f"安全限制：禁止抓取本机或内网地址（{raw_host}）。")

    literal_ip = _try_parse_literal_ip(host_no_zone)
    if literal_ip is not None:
        if _is_blocked_ip(literal_ip):
            raise AdapterError("SSRF_BLOCKED", f"安全限制：禁止抓取本机或内网地址（{raw_host}）。")
        return url, [str(literal_ip)]

    if resolve_dns:
        port = explicit_port or (443 if scheme == "https" else 80)
        resolved_ips = _resolve_host_ips(host_no_zone, port)
        for resolved in resolved_ips:
            if _is_blocked_ip(resolved):
                raise AdapterError("SSRF_BLOCKED", f"安全限制：禁止抓取本机或内网地址（{raw_host}）。")
        return url, [str(ip) for ip in resolved_ips]
    return url, []


def validate_public_url(raw_url: str, *, resolve_dns: bool = True) -> str:
    """Validate URL scheme, hostname, literal IP, and DNS targets against SSRF rules."""
    url, ips = _validate_public_url_with_ips(raw_url, resolve_dns=resolve_dns)
    _LAST_VALIDATED_IPS.set(ips)
    return url


def _host_port_key(url: str) -> tuple[str, int]:
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").strip().lower().strip("[]").rstrip(".").split("%", 1)[0]
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise AdapterError("INVALID_URL", f"无效 URL 语法或端口：{exc}") from exc
    return host, port


def _validate_and_pin_url(
    raw_url: str,
    pinned_map: dict[tuple[str, int], str],
    *,
    resolve_dns: bool = True,
) -> str:
    """Validate URL via `validate_public_url` and pin its resolved IP into *pinned_map* (anti-DNS-rebinding)."""
    token = _LAST_VALIDATED_IPS.set(None)
    try:
        safe_url = validate_public_url(raw_url, resolve_dns=resolve_dns)
        resolved = _LAST_VALIDATED_IPS.get()
    finally:
        _LAST_VALIDATED_IPS.reset(token)

    host, port = _host_port_key(safe_url)
    if resolved:
        pinned_map[(host, port)] = resolved[0]
    else:
        literal = _try_parse_literal_ip(host)
        if literal is not None:
            pinned_map[(host, port)] = str(literal)
        elif resolve_dns:
            ips = _resolve_host_ips(host, port)
            for ip in ips:
                if _is_blocked_ip(ip):
                    raise AdapterError("SSRF_BLOCKED", f"安全限制：禁止抓取本机或内网地址（{host}）。")
            pinned_map[(host, port)] = str(ips[0])
    return safe_url


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection connecting directly to a pre-validated IP while preserving original Host header."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        pinned_ip: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        target_host = self._pinned_ip or self.host
        self.sock = socket.create_connection(
            (target_host, self.port),
            self.timeout,
            getattr(self, "source_address", None),
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection connecting to a pre-validated IP while keeping original server_hostname for SNI & cert check."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        pinned_ip: str | None = None,
        context: ssl.SSLContext | None = None,
        **kwargs: Any,
    ) -> None:
        ssl_ctx = context or ssl.create_default_context()
        super().__init__(host, port=port, context=ssl_ctx, **kwargs)
        self._pinned_ip = pinned_ip
        self._ssl_ctx = ssl_ctx

    def connect(self) -> None:
        target_host = self._pinned_ip or self.host
        raw_sock = socket.create_connection(
            (target_host, self.port),
            self.timeout,
            getattr(self, "source_address", None),
        )
        self.sock = self._ssl_ctx.wrap_socket(raw_sock, server_hostname=self.host)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, pinned_map: dict[tuple[str, int], str]) -> None:
        super().__init__()
        self._pinned_map = pinned_map

    def http_open(self, req: urllib.request.Request) -> Any:
        host_key = _host_port_key(req.full_url)
        pinned_ip = self._pinned_map.get(host_key)
        if not pinned_ip:
            raise AdapterError("SSRF_BLOCKED", f"安全限制：拒绝未通过公网 IP 校验的连接（{host_key[0]}）。")

        def _factory(host: str, **kwargs: Any) -> _PinnedHTTPConnection:
            return _PinnedHTTPConnection(host, pinned_ip=pinned_ip, **kwargs)

        return self.do_open(_factory, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_map: dict[tuple[str, int], str]) -> None:
        ssl_ctx = ssl.create_default_context()
        super().__init__(context=ssl_ctx)
        self._pinned_map = pinned_map
        self._ssl_ctx = ssl_ctx

    def https_open(self, req: urllib.request.Request) -> Any:
        host_key = _host_port_key(req.full_url)
        pinned_ip = self._pinned_map.get(host_key)
        if not pinned_ip:
            raise AdapterError("SSRF_BLOCKED", f"安全限制：拒绝未通过公网 IP 校验的连接（{host_key[0]}）。")

        def _factory(host: str, **kwargs: Any) -> _PinnedHTTPSConnection:
            return _PinnedHTTPSConnection(host, pinned_ip=pinned_ip, **kwargs)

        return self.do_open(_factory, req, context=self._ssl_ctx)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop against SSRF rules, pin hop IP, and never forward auth headers."""

    def __init__(
        self,
        *,
        resolve_dns: bool = True,
        max_redirects: int = _MAX_REDIRECTS,
        pinned_map: dict[tuple[str, int], str] | None = None,
    ) -> None:
        super().__init__()
        self._resolve_dns = resolve_dns
        self._max_redirects = max_redirects
        self._pinned_map = pinned_map
        self._count = 0
        self.final_url = ""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        self._count += 1
        if self._count > self._max_redirects:
            raise AdapterError("TOO_MANY_REDIRECTS", f"重定向次数超过上限（{self._max_redirects}）。")
        target = urllib.parse.urljoin(req.full_url, str(newurl or "").strip())
        if self._pinned_map is not None:
            safe_target = _validate_and_pin_url(target, self._pinned_map, resolve_dns=self._resolve_dns)
        else:
            safe_target = validate_public_url(target, resolve_dns=self._resolve_dns)
        self.final_url = safe_target
        new_req = super().redirect_request(req, fp, code, msg, headers, safe_target)
        if new_req is None:
            return None
        for hdr in ("Authorization", "Proxy-Authorization", "Cookie"):
            new_req.remove_header(hdr)
        return new_req


def _build_minimal_fetch_opener(
    pinned_map: dict[tuple[str, int], str],
    redirect_handler: _SafeRedirectHandler,
) -> urllib.request.OpenerDirector:
    """Construct a minimal OpenerDirector without FTP/File/Data handlers and with proxies disabled."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler({}),
        urllib.request.UnknownHandler(),
        _PinnedHTTPHandler(pinned_map),
        _PinnedHTTPSHandler(pinned_map),
        urllib.request.HTTPDefaultErrorHandler(),
        redirect_handler,
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


def _decompress_bounded(raw: bytes, encoding: str, max_bytes: int) -> bytes:
    enc = encoding.strip().lower()
    if not enc or enc == "identity":
        return raw
    if enc in ("gzip", "x-gzip"):
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = decomp.decompress(raw, max_bytes + 1)
        if len(out) > max_bytes or decomp.unconsumed_tail:
            raise AdapterError("RESPONSE_TOO_LARGE", f"解压后响应超过大小上限（{max_bytes} bytes）。")
        tail = decomp.flush(max_bytes - len(out) + 1)
        if len(out) + len(tail) > max_bytes:
            raise AdapterError("RESPONSE_TOO_LARGE", f"解压后响应超过大小上限（{max_bytes} bytes）。")
        return out + tail
    if enc == "deflate":
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                decomp = zlib.decompressobj(wbits)
                out = decomp.decompress(raw, max_bytes + 1)
                if len(out) > max_bytes or decomp.unconsumed_tail:
                    raise AdapterError("RESPONSE_TOO_LARGE", f"解压后响应超过大小上限（{max_bytes} bytes）。")
                tail = decomp.flush(max_bytes - len(out) + 1)
                if len(out) + len(tail) > max_bytes:
                    raise AdapterError("RESPONSE_TOO_LARGE", f"解压后响应超过大小上限（{max_bytes} bytes）。")
                return out + tail
            except zlib.error:
                continue
        raise AdapterError("INVALID_RESPONSE", "网页 deflate 内容解压失败。")
    return raw


def _read_bounded_bytes(resp: Any, max_bytes: int = _MAX_RESPONSE_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise AdapterError("RESPONSE_TOO_LARGE", f"响应超过大小上限（{max_bytes} bytes）。")
        chunks.append(chunk)
    raw = b"".join(chunks)
    headers = getattr(resp, "headers", None)
    content_encoding = str(headers.get("Content-Encoding") or "") if headers is not None else ""
    if content_encoding:
        # Handle comma-separated encodings in reverse application order.
        for enc in reversed([part.strip() for part in content_encoding.split(",") if part.strip()]):
            try:
                raw = _decompress_bounded(raw, enc, max_bytes)
            except zlib.error as exc:
                raise AdapterError("INVALID_RESPONSE", f"网页压缩内容解压失败：{exc}") from exc
    return raw


def _read_bounded_text(resp: Any, max_bytes: int = _MAX_RESPONSE_BYTES) -> str:
    return _read_bounded_bytes(resp, max_bytes=max_bytes).decode("utf-8", errors="replace")


def _is_safe_text_codec(enc: str) -> str | None:
    norm_raw = enc.strip().lower().replace("_", "-")
    if not norm_raw or norm_raw in _UNSAFE_TEXT_CODECS:
        return None
    try:
        info = codecs.lookup(enc)
    except LookupError:
        return None
    if not getattr(info, "_is_text_encoding", True):
        return None
    norm_name = info.name.strip().lower().replace("_", "-")
    if norm_name in _UNSAFE_TEXT_CODECS:
        return None
    return info.name


def _decode_bytes(raw: bytes, content_type: str) -> str:
    candidates: list[str] = []
    m_hdr = _CHARSET_HEADER_RE.search(content_type or "")
    if m_hdr:
        candidates.append(m_hdr.group(1).strip())
    m_meta = _META_CHARSET_RE.search(raw[:4096])
    if m_meta:
        meta_enc = m_meta.group(1).decode("ascii", errors="ignore").strip()
        if meta_enc:
            candidates.append(meta_enc)
    for fallback in ("utf-8", "gb18030"):
        if fallback not in [c.lower() for c in candidates]:
            candidates.append(fallback)
    for enc in candidates:
        safe_enc = _is_safe_text_codec(enc)
        if not safe_enc:
            continue
        try:
            return raw.decode(safe_enc)
        except (LookupError, UnicodeError, TypeError):
            continue
    return raw.decode("utf-8", errors="replace")


class _HTMLTextExtractor(HTMLParser):
    """Stdlib HTML-to-text extractor: captures `<title>`, strips `<script>/<style>/<noscript>`."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._body_parts: list[str] = []

    def set_cdata_mode(self, elem: str, *, escapable: bool = False) -> None:
        if self._in_title:
            return
        if escapable:
            super().set_cdata_mode(elem, escapable=escapable)
        else:
            super().set_cdata_mode(elem)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        t = tag.lower()
        if t == "body":
            self._in_title = False
            self._skip_stack.clear()
            self._body_parts.append("\n")
            return
        if self._in_title:
            return
        if self._skip_stack:
            if t in _SKIP_HTML_TAGS:
                self._skip_stack.append(t)
            return
        if t in _SKIP_HTML_TAGS:
            self._skip_stack.append(t)
            return
        if t == "title":
            self._in_title = True
        elif t in _BLOCK_HTML_TAGS:
            self._body_parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        if not self._skip_stack and not self._in_title and tag.lower() in _BLOCK_HTML_TAGS:
            self._body_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("title", "head"):
            self._in_title = False
            self._skip_stack.clear()
            return
        if self._skip_stack:
            if t in self._skip_stack:
                while self._skip_stack:
                    if self._skip_stack.pop() == t:
                        break
            return
        if t in _BLOCK_HTML_TAGS:
            self._body_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if self._in_title:
            self._title_parts.append(data)
        else:
            self._body_parts.append(data)

    def extract(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", "".join(self._title_parts)).strip()
        raw_body = "".join(self._body_parts)
        lines: list[str] = []
        for ln in raw_body.splitlines():
            cleaned = re.sub(r"[ \t\r\f\v]+", " ", ln).strip()
            if cleaned:
                lines.append(cleaned)
        body = "\n".join(lines)
        return title, body


def _extract_html_text(html_text: str) -> tuple[str, str]:
    parser = _HTMLTextExtractor()
    parser.feed(html_text)
    parser.close()
    return parser.extract()


def _post_deepseek_json(
    endpoint: str,
    payload: dict[str, Any],
    *,
    api_key: str,
    timeout_sec: float,
    validate_redirects: bool = False,
) -> tuple[int, str, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    handlers: list[urllib.request.BaseHandler] = []
    if validate_redirects:
        handlers.append(_SafeRedirectHandler(resolve_dns=True))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            final_url = str(resp.geturl() or endpoint)
            if validate_redirects and final_url != endpoint:
                validate_public_url(final_url, resolve_dns=True)
            body = _read_bounded_text(resp)
            return int(getattr(resp, "status", 200) or 200), body, final_url
    except AdapterError:
        raise
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(4096).decode("utf-8", errors="replace")
        except (OSError, ValueError):
            raw = ""
        safe_raw = _redact_secret(raw, api_key)[:300]
        return int(exc.code), safe_raw, endpoint
    except http.client.HTTPException as exc:
        safe_msg = _redact_secret(f"{type(exc).__name__}: {exc}", api_key)[:300]
        raise AdapterError("FETCH_FAILED", f"联网请求 HTTP 协议异常：{safe_msg}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        safe_msg = _redact_secret(f"{type(exc).__name__}: {exc}", api_key)[:300]
        raise AdapterError("UPSTREAM_ERROR", f"联网请求异常：{safe_msg}") from exc


def _fetch_public_url(
    url: str,
    *,
    timeout_sec: float = _FETCH_TIMEOUT_SEC,
    pinned_map: dict[tuple[str, int], str] | None = None,
) -> tuple[int, bytes, str, str]:
    """Directly fetch a public HTTP/HTTPS URL with IP pinning, disabled proxies, and per-hop SSRF validation."""
    if pinned_map is None:
        pinned_map = {}
        safe_url = _validate_and_pin_url(url, pinned_map, resolve_dns=True)
    else:
        safe_url = url
    req = urllib.request.Request(
        safe_url,
        headers=dict(_DIRECT_FETCH_HEADERS),
        method="GET",
    )
    redirect_handler = _SafeRedirectHandler(
        resolve_dns=True,
        max_redirects=_MAX_REDIRECTS,
        pinned_map=pinned_map,
    )
    opener = _build_minimal_fetch_opener(pinned_map, redirect_handler)
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            final_url = str(resp.geturl() or redirect_handler.final_url or safe_url)
            if final_url != safe_url and final_url != redirect_handler.final_url:
                _validate_and_pin_url(final_url, pinned_map, resolve_dns=True)
            raw = _read_bounded_bytes(resp, max_bytes=_MAX_RESPONSE_BYTES)
            headers = getattr(resp, "headers", None)
            content_type = str(headers.get("Content-Type") or "") if headers is not None else ""
            status = int(getattr(resp, "status", 200) or 200)
            return status, raw, content_type, final_url
    except AdapterError:
        raise
    except urllib.error.HTTPError as exc:
        try:
            snippet = exc.read(1024).decode("utf-8", errors="replace")[:300]
        except (OSError, ValueError):
            snippet = ""
        raise AdapterError("FETCH_HTTP_ERROR", f"网页抓取失败（HTTP {exc.code}）：{snippet}") from exc
    except http.client.HTTPException as exc:
        raise AdapterError("FETCH_FAILED", f"网页抓取 HTTP 协议异常：{type(exc).__name__}: {exc}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, AdapterError):
            raise exc.reason from exc
        raise AdapterError("UPSTREAM_ERROR", f"网页抓取异常：{type(exc).__name__}: {exc}") from exc


def _format_date(raw: Any) -> str:
    if not raw:
        return ""
    s = str(raw)
    m = _DATE_RE.match(s)
    return m.group(1) if m else s[:10]


def _search_endpoint() -> str:
    return str(os.environ.get("DEEPSEEK_SEARCH_URL") or DEFAULT_SEARCH_URL).strip() or DEFAULT_SEARCH_URL


def _handle_web_search(params: dict[str, Any]) -> dict[str, Any]:
    api_key = _get_api_key()
    if not api_key:
        raise AdapterError("CONFIG_ERROR", "web_search 不可用：未配置 DEEPSEEK_API_KEY。")
    raw_query = str(params.get("query") or "").strip()
    if not raw_query:
        raise AdapterError("INVALID_REQUEST", "搜索关键词不能为空。")
    query = raw_query[:128]
    raw_count = params.get("count", 8)
    if isinstance(raw_count, bool):
        count = 8
    else:
        try:
            count = int(raw_count)
        except (TypeError, ValueError):
            count = 8
    count = max(1, min(20, count))
    need_content = bool(params.get("need_content"))

    body: dict[str, Any] = {
        "query": query,
        "count": count,
        "need_content": need_content,
    }
    ori_question = params.get("ori_question")
    if isinstance(ori_question, str) and ori_question.strip():
        body["ori_question"] = ori_question.strip()[:300]

    status, text, _ = _post_deepseek_json(
        _search_endpoint(),
        body,
        api_key=api_key,
        timeout_sec=_SEARCH_TIMEOUT_SEC,
        validate_redirects=False,
    )
    if status >= 400:
        raise AdapterError("SEARCH_HTTP_ERROR", f"联网搜索失败（HTTP {status}）：{_redact_secret(text, api_key)[:300]}")
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise AdapterError(
            "INVALID_RESPONSE",
            f"联网搜索返回解析失败：{_redact_secret(text, api_key)[:300]}",
        ) from exc
    results = parsed.get("results") if isinstance(parsed, dict) and isinstance(parsed.get("results"), list) else []
    if not results:
        return {"ok": True, "count": 0, "results": [], "text": "未搜索到相关公开网页结果。"}

    snippet_limit = 600 if need_content else 350
    lines: list[str] = []
    compact_results: list[dict[str, str]] = []
    for idx, item in enumerate(results, 1):
        if not isinstance(item, dict):
            continue
        title = re.sub(r"\s+", " ", str(item.get("title") or item.get("url") or "无标题")).strip()
        url = str(item.get("url") or "").strip()
        site = str(item.get("site_name") or "").strip()
        date = _format_date(item.get("date"))
        meta = " | ".join(part for part in (site, date) if part)
        snippet_src = item.get("content") if (need_content and item.get("content")) else (item.get("summary") or item.get("content") or "")
        snippet = re.sub(r"\s+", " ", str(snippet_src)).strip()[:snippet_limit]
        head = f"{idx}. [{title}]({url})" if url else f"{idx}. {title}"
        line = head
        if meta:
            line += f" — {meta}"
        if snippet:
            line += f"\n   {snippet}"
        lines.append(line)
        compact_results.append(
            {"title": title, "url": url, "site_name": site, "date": date, "snippet": snippet}
        )
    return {
        "ok": True,
        "count": len(compact_results),
        "results": compact_results,
        "text": "\n\n".join(lines),
    }


def _handle_web_fetch(params: dict[str, Any]) -> dict[str, Any]:
    pinned_map: dict[tuple[str, int], str] = {}
    safe_url = _validate_and_pin_url(str(params.get("url") or ""), pinned_map, resolve_dns=True)

    raw_max = params.get("max_chars", 12_000)
    if isinstance(raw_max, bool):
        max_chars = 12_000
    else:
        try:
            max_chars = int(raw_max)
        except (TypeError, ValueError):
            max_chars = 12_000
    max_chars = max(500, min(30_000, max_chars))

    status, raw_bytes, content_type, final_url = _fetch_public_url(
        safe_url,
        timeout_sec=_FETCH_TIMEOUT_SEC,
        pinned_map=pinned_map,
    )
    if status >= 400:
        raise AdapterError("FETCH_HTTP_ERROR", f"网页抓取失败（HTTP {status}）。")

    mime_type = content_type.split(";", 1)[0].strip().lower()
    if mime_type and mime_type not in _HTML_MIME_TYPES and mime_type not in _PASSTHROUGH_MIME_TYPES:
        if not mime_type.startswith("text/"):
            raise AdapterError(
                "UNSUPPORTED_CONTENT_TYPE",
                f"不支持直接提取正文的内容类型：{mime_type}（仅支持 HTML/纯文本/JSON/Markdown）。",
            )

    decoded = _decode_bytes(raw_bytes, content_type)
    title = ""
    if mime_type in _PASSTHROUGH_MIME_TYPES:
        content = decoded.strip()
    elif mime_type in _HTML_MIME_TYPES or (not mime_type and "<html" in decoded[:1024].lower()):
        title, body = _extract_html_text(decoded)
        content = f"# {title}\n\n{body}".strip() if title and body else (title or body)
    else:
        content = decoded.strip()

    if not content:
        return {
            "ok": True,
            "url": final_url,
            "title": title,
            "content_type": mime_type or "text/plain",
            "truncated": False,
            "text": "网页返回内容为空。",
        }
    truncated = len(content) > max_chars
    if truncated:
        total_len = len(content)
        content = f"{content[:max_chars]}\n\n[正文已截断，总长 {total_len} 字符]"
    return {
        "ok": True,
        "url": final_url,
        "title": title,
        "content_type": mime_type or "text/plain",
        "truncated": truncated,
        "text": content,
    }


def describe_tools() -> dict[str, Any]:
    """Return tool schemas for `web_search` and keyless direct `web_fetch`."""
    return {
        "tools": [
            {
                "name": "web_search",
                "lock": LOCK_NAME,
                "description": (
                    "使用 DeepSeek 官方搜索接口查询公开网页信息（法规政策、软件版本、厂商动态、行业行情等）。"
                    "搜索词只写外部公开事项，禁止包含客户名、采购价、供应商、BOM 等公司内部数据；内部业务数据一律走 erp_query/qms_query/policy_query/ickey_query。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["query"],
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "搜索关键词（1-128字），只写外部公开事项，禁止包含客户名/采购价/BOM等公司内部数据",
                        },
                        "count": {"type": "integer", "description": "返回条数，默认 8，范围 1-20"},
                        "need_content": {"type": "boolean", "description": "是否返回较长网页正文片段，默认 false"},
                        "ori_question": {"type": "string", "description": "可选原始问题，辅助搜索排序"},
                    },
                },
            },
            {
                "name": "web_fetch",
                "lock": LOCK_NAME,
                "description": (
                    "直接抓取指定公开网页并提取结构化正文（无需 API Key，仅支持公网 http/https URL，"
                    "逐跳防 SSRF，自动提取 HTML 标题/正文并透传 text/plain、application/json、text/markdown）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["url"],
                    "properties": {
                        "url": {"type": "string", "description": "要读取正文的公开网页 URL（仅支持公网 http/https）"},
                        "max_chars": {"type": "integer", "description": "最多返回字符数，默认 12000，最大 30000"},
                    },
                },
            },
        ]
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Dispatch `web_search` and `web_fetch` calls."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    action = _strip_service_prefix(req.get("action") or req.get("tool"))
    args = req.get("arguments")
    params = dict(args) if isinstance(args, dict) else {}
    if action == "web_search":
        return _handle_web_search(params)
    if action == "web_fetch":
        return _handle_web_fetch(params)
    raise AdapterError("UNKNOWN_ACTION", f"Unsupported web_search tool/action {action!r}")


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=(AdapterError,))


if __name__ == "__main__":
    raise SystemExit(main())
