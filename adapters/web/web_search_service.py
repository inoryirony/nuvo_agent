#!/usr/bin/env python3
"""Pure-stdlib Pulsar `kind: exec` adapter for DeepSeek web search and fetch.

Migrated from `extensions/web_search_tool.ts`:
- `web_search`: POST `https://api.deepseek.com/v1/tools/search`
- `web_fetch`:  POST `https://api.deepseek.com/v1/tools/fetch`

Security:
- Reads `DEEPSEEK_API_KEY` from environment and redacts it from all errors/logs.
- Enforces SSRF protection on target URLs and every redirect hop (`127.0.0.0/8`,
  `10/8`, `172.16/12`, `192.168/16`, `169.254/16`, `100.64/10`, `0/8`, `::1`,
  `fc00::/7`, `fe80::/10`, IPv4-mapped IPv6, `localhost`, `.local`, `.internal`,
  plus DNS-resolved private/local addresses).
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

SERVICE_NAME = "web_search"
LOCK_NAME = "web_search"

DEFAULT_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
DEFAULT_FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"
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
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost")
_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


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
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(ip.ipv4_mapped)
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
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
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return ips
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ips.append(ipaddress.ip_address(raw_ip))
        except ValueError:
            continue
    return ips


def validate_public_url(raw_url: str, *, resolve_dns: bool = True) -> str:
    """Validate URL scheme, hostname, literal IP, and DNS targets against SSRF rules."""
    url = str(raw_url or "").strip()
    if not url:
        raise AdapterError("INVALID_URL", "无效 URL：不能为空。")
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise AdapterError("INVALID_SCHEME", f"仅支持 http/https 协议，已拒绝：{scheme or '(empty)'}")
    raw_host = parsed.hostname or ""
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
        return url

    if resolve_dns:
        port = parsed.port or (443 if scheme == "https" else 80)
        for resolved in _resolve_host_ips(host_no_zone, port):
            if _is_blocked_ip(resolved):
                raise AdapterError("SSRF_BLOCKED", f"安全限制：禁止抓取本机或内网地址（{raw_host}）。")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect destination for SSRF and strip Authorization cross-origin."""

    def __init__(self, *, resolve_dns: bool = True, max_redirects: int = _MAX_REDIRECTS) -> None:
        self._resolve_dns = resolve_dns
        self._max_redirects = max_redirects
        self._count = 0

    def redirect_request(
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
        target = urllib.parse.urljoin(req.full_url, newurl)
        validate_public_url(target, resolve_dns=self._resolve_dns)
        new_req = super().redirect_request(req, fp, code, msg, headers, target)
        if new_req is None:
            return None
        orig_parts = urllib.parse.urlsplit(req.full_url)
        new_parts = urllib.parse.urlsplit(target)
        if (orig_parts.scheme.lower(), orig_parts.netloc.lower()) != (
            new_parts.scheme.lower(),
            new_parts.netloc.lower(),
        ):
            new_req.remove_header("Authorization")
        return new_req


def _read_bounded_text(resp: Any, max_bytes: int = _MAX_RESPONSE_BYTES) -> str:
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
    return b"".join(chunks).decode("utf-8", errors="replace")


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
        raw = ""
        try:
            raw = exc.read(4096).decode("utf-8", errors="replace")
        except Exception:
            pass
        safe_raw = _redact_secret(raw, api_key)[:300]
        return int(exc.code), safe_raw, endpoint
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        safe_msg = _redact_secret(f"{type(exc).__name__}: {exc}", api_key)[:300]
        raise AdapterError("UPSTREAM_ERROR", f"联网请求异常：{safe_msg}") from exc


def _format_date(raw: Any) -> str:
    if not raw:
        return ""
    s = str(raw)
    m = _DATE_RE.match(s)
    return m.group(1) if m else s[:10]


def _search_endpoint() -> str:
    return str(os.environ.get("DEEPSEEK_SEARCH_URL") or DEFAULT_SEARCH_URL).strip() or DEFAULT_SEARCH_URL


def _fetch_endpoint() -> str:
    return str(os.environ.get("DEEPSEEK_FETCH_URL") or DEFAULT_FETCH_URL).strip() or DEFAULT_FETCH_URL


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
    api_key = _get_api_key()
    if not api_key:
        raise AdapterError("CONFIG_ERROR", "web_fetch 不可用：未配置 DEEPSEEK_API_KEY。")
    safe_url = validate_public_url(str(params.get("url") or ""), resolve_dns=True)

    raw_max = params.get("max_chars", 12_000)
    if isinstance(raw_max, bool):
        max_chars = 12_000
    else:
        try:
            max_chars = int(raw_max)
        except (TypeError, ValueError):
            max_chars = 12_000
    max_chars = max(500, min(30_000, max_chars))

    status, text, _ = _post_deepseek_json(
        _fetch_endpoint(),
        {"url": safe_url},
        api_key=api_key,
        timeout_sec=_FETCH_TIMEOUT_SEC,
        validate_redirects=True,
    )
    if status >= 400:
        raise AdapterError("FETCH_HTTP_ERROR", f"网页抓取失败（HTTP {status}）：{_redact_secret(text, api_key)[:300]}")

    content = text
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            final_url = parsed.get("final_url") or parsed.get("url")
            if isinstance(final_url, str) and final_url.strip():
                validate_public_url(final_url.strip(), resolve_dns=True)
            if isinstance(parsed.get("content"), str):
                content = parsed["content"]
    except ValueError:
        pass
    content = content.strip()
    if not content:
        return {"ok": True, "url": safe_url, "truncated": False, "text": "网页返回内容为空。"}
    truncated = len(content) > max_chars
    if truncated:
        total_len = len(content)
        content = f"{content[:max_chars]}\n\n[正文已截断，总长 {total_len} 字符]"
    return {
        "ok": True,
        "url": safe_url,
        "truncated": truncated,
        "text": _redact_secret(content, api_key),
    }


def describe_tools() -> dict[str, Any]:
    """Return tool schemas matching `extensions/web_search_tool.ts`."""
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
                "description": "使用 DeepSeek Fetch 接口读取指定公开网页的正文内容（仅支持公网 http/https URL）。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["url"],
                    "properties": {
                        "url": {"type": "string", "description": "要读取正文的公开网页 URL（仅支持 http/https）"},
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
