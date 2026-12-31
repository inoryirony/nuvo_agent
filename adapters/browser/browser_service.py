#!/usr/bin/env python3
"""Pure-stdlib Pulsar `kind: exec` thin HTTP proxy for the Track A browser daemon.

Connects to `track_a_daemon.py` (default `http://127.0.0.1:18924`, configurable via
`NUVO_BROWSER_HOST` / `NUVO_BROWSER_PORT`), exposes all 8 `browser_*` tools under
lock `browser`, and persists base64 screenshots/captcha images to disk instead of
dumping large base64 blobs into gateway text responses.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402

SERVICE_NAME = "browser"
LOCK_NAME = "browser"
_MAX_TEXT_CHARS = 28_000
_MAX_SAVED_SNAPS = 20
_MAX_IMAGE_BYTES = 16 * 1024 * 1024
_MAX_MCP_IMAGE_BYTES = 8 * 1024 * 1024
_MAX_MCP_IMAGES = 8
_ALLOWED_MCP_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_MAX_TIMEOUT_MS = 165_000
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__browser__",)
_FN_JS_RE = re.compile(r"^\(?[\w$,\s]*\)?\s*(?:=>|\{)")
_URL_QUERY_RE = re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']*")


def _redact_err_text(text: str) -> str:
    cleaned = _URL_QUERY_RE.sub(r"\1?<redacted>", str(text or ""))
    return cleaned[:300]


def _base_url() -> str:
    host = str(os.environ.get("NUVO_BROWSER_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    norm_host = host.strip("[]").lower()
    if norm_host not in _ALLOWED_LOOPBACK_HOSTS:
        raise AdapterError("CONFIG_ERROR", f"NUVO_BROWSER_HOST must be loopback, got {host!r}")
    raw_port = str(os.environ.get("NUVO_BROWSER_PORT") or "18924").strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise AdapterError("CONFIG_ERROR", f"Invalid NUVO_BROWSER_PORT: {raw_port!r}") from exc
    if not (1 <= port <= 65535):
        raise AdapterError("CONFIG_ERROR", f"NUVO_BROWSER_PORT out of range (1..65535): {port}")
    fmt_host = "[::1]" if norm_host == "::1" else norm_host
    return f"http://{fmt_host}:{port}"


def _parse_timeout_ms(raw: Any, *, default_ms: int = 90_000) -> int:
    if raw is None or raw == "":
        return default_ms
    if isinstance(raw, bool):
        raise AdapterError("INVALID_REQUEST", "timeout_ms must be an integer")
    try:
        val = int(raw)
    except (ValueError, TypeError) as exc:
        raise AdapterError("INVALID_REQUEST", f"Invalid timeout_ms: {raw!r}") from exc
    return max(5_000, min(val, _MAX_TIMEOUT_MS))


def _downloads_dir() -> Path:
    explicit = str(os.environ.get("NUVO_BROWSER_DOWNLOADS_DIR") or "").strip()
    if explicit:
        return Path(explicit)
    bdir = str(os.environ.get("NUVO_BROWSER_DIR") or "").strip()
    if bdir:
        return Path(bdir) / "downloads"
    return Path(tempfile.gettempdir()) / "nuvo-browser-downloads"


def _save_b64_image(raw_b64: str, *, prefix: str, ext: str) -> str | None:
    if not raw_b64 or not isinstance(raw_b64, str):
        return None
    payload = raw_b64.split(",", 1)[1] if raw_b64.startswith("data:") and "," in raw_b64 else raw_b64
    if len(payload) > (_MAX_IMAGE_BYTES * 4) // 3 + 16:
        return None
    try:
        img_bytes = base64.b64decode(payload, validate=True)
    except Exception:
        return None
    if not img_bytes or len(img_bytes) > _MAX_IMAGE_BYTES:
        return None
    dl_dir = _downloads_dir()
    if dl_dir.is_symlink():
        return None
    dl_dir.mkdir(parents=True, exist_ok=True)
    dl_root = dl_dir.resolve()
    ts = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S_%f")
    safe_prefix = re.sub(r"[^A-Za-z0-9_-]", "_", prefix)[:24] or "img"
    safe_ext = re.sub(r"[^a-z0-9]", "", ext.lower())[:8] or "png"
    dest = dl_dir / f"{safe_prefix}_{ts}.{safe_ext}"
    if dest.is_symlink() or not dest.resolve().is_relative_to(dl_root):
        return None
    dest.write_bytes(img_bytes)
    try:
        snaps = sorted(
            dl_dir.glob(f"{safe_prefix}_*.{safe_ext}"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in snaps[_MAX_SAVED_SNAPS:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass
    return str(dest)


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _read_bounded_json(resp: Any, *, max_bytes: int = _MAX_RESPONSE_BYTES) -> dict[str, Any]:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise AdapterError(
                "RESPONSE_TOO_LARGE",
                f"Track A daemon response exceeded {max_bytes} bytes; use save_to_file.",
            )
        chunks.append(chunk)
    parsed = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
    if not isinstance(parsed, dict):
        raise AdapterError("INVALID_RESPONSE", "Track A daemon returned non-object JSON.")
    return parsed


def _daemon_request(
    path: str,
    body: dict[str, Any] | None = None,
    *,
    method: str = "POST",
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    url = f"{_base_url()}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=max(3.0, min(float(timeout_sec), 175.0))) as resp:
            parsed = _read_bounded_json(resp)
    except urllib.error.HTTPError as exc:
        raw = exc.read(4096).decode("utf-8", errors="replace")
        try:
            err_obj = json.loads(raw)
        except ValueError:
            err_obj = {}
        msg = _redact_err_text(str(err_obj.get("error") or raw or f"HTTP {exc.code}"))
        raise AdapterError("DAEMON_HTTP_ERROR", msg) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AdapterError(
            "DAEMON_UNREACHABLE",
            f"Track A browser daemon unreachable ({type(exc).__name__})",
        ) from exc
    if parsed.get("ok") is False:
        raise AdapterError("DAEMON_ERROR", _redact_err_text(str(parsed.get("error") or "browser action failed")))
    return parsed


def _daemon_post(path: str, body: dict[str, Any], *, timeout_sec: float = 45.0) -> dict[str, Any]:
    return _daemon_request(path, body, method="POST", timeout_sec=timeout_sec)


def _ensure_daemon_capability(*, need_web_secrets: bool = False, need_eval_args: bool = False) -> None:
    if not need_web_secrets and not need_eval_args:
        return
    health = _daemon_request("/health", None, method="GET", timeout_sec=5.0)
    if need_web_secrets and int(health.get("web_secrets_supported") or 0) < 1:
        raise AdapterError(
            "DAEMON_CAPABILITY_MISSING",
            "Track A daemon does not support DPAPI web secrets (upgrade/restart track_a_daemon.py).",
        )
    if need_eval_args and int(health.get("eval_args") or 0) < 2:
        raise AdapterError(
            "DAEMON_CAPABILITY_MISSING",
            "Track A daemon does not support eval args>=2 (upgrade/restart track_a_daemon.py).",
        )


def _mcp_content_enabled(params: dict[str, Any] | None = None) -> bool:
    if isinstance(params, dict) and "include_mcp_content" in params and params["include_mcp_content"] is not None:
        return bool(params["include_mcp_content"])
    raw = str(os.environ.get("NUVO_BROWSER_MCP_CONTENT") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _sniff_image_mime(img_bytes: bytes) -> str:
    if img_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if img_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if img_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(img_bytes) >= 12 and img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _build_mcp_image_block(raw_b64: str, *, default_mime: str = "") -> dict[str, str] | None:
    _ = default_mime
    if not raw_b64 or not isinstance(raw_b64, str):
        return None
    payload = raw_b64.strip()
    if payload.startswith("data:") and "," in payload:
        _header, payload = payload.split(",", 1)
    compact = "".join(payload.split())
    if not compact or len(compact) > ((_MAX_MCP_IMAGE_BYTES + 2) // 3) * 4:
        return None
    try:
        img_bytes = base64.b64decode(compact, validate=True)
    except Exception:
        return None
    if not img_bytes or len(img_bytes) > _MAX_MCP_IMAGE_BYTES:
        return None
    final_mime = _sniff_image_mime(img_bytes)
    if final_mime not in _ALLOWED_MCP_IMAGE_MIMES:
        return None
    return {"type": "image", "data": compact, "mimeType": final_mime}


def _attach_mcp_content(out: dict[str, Any], image_blocks: list[dict[str, str]]) -> dict[str, Any]:
    if not image_blocks:
        return out
    summary_text = json.dumps(out, ensure_ascii=False)
    out["_mcp_content"] = [{"type": "text", "text": summary_text}, *image_blocks[:_MAX_MCP_IMAGES]]
    return out


def _compact_snapshot_result(
    data: dict[str, Any],
    heading: str = "",
    *,
    include_mcp_content: bool = True,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": True,
        "heading": heading or None,
        "url": data.get("url"),
        "title": data.get("title"),
        "profile": data.get("profile"),
        "viewport": data.get("viewport"),
        "tabs": data.get("tabs") or [],
        "tables": (data.get("tables") or [])[:10],
        "new_api_responses": (data.get("new_api_responses") or [])[-8:],
        "recent_api_count": data.get("recent_api_count") or 0,
        "new_downloads": data.get("new_downloads") or [],
        "elements": data.get("elements") or [],
        "text_excerpt": str(data.get("text_excerpt") or "").strip()[:2500],
    }
    image_blocks: list[dict[str, str]] = []
    b64 = data.get("screenshot_jpeg_b64")
    if isinstance(b64, str) and b64:
        snap_path = _save_b64_image(b64, prefix="gw_snap", ext="jpg")
        if snap_path:
            out["screenshot_path"] = snap_path
            out["screenshot_hint"] = "如需查看标注截图（红标数字与 @eN 对应），请用 read 工具读取 screenshot_path。"
        if include_mcp_content:
            block = _build_mcp_image_block(b64, default_mime="image/jpeg")
            if block is not None:
                image_blocks.append(block)
    result = {k: v for k, v in out.items() if v is not None}
    if include_mcp_content and image_blocks:
        return _attach_mcp_content(result, image_blocks)
    return result


def _compact_captcha_result(
    data: dict[str, Any],
    *,
    include_mcp_content: bool = True,
) -> dict[str, Any]:
    out = dict(data)
    image_blocks: list[dict[str, str]] = []

    def _collect_mcp_image(raw: Any, default_mime: str) -> None:
        if not include_mcp_content or len(image_blocks) >= _MAX_MCP_IMAGES:
            return
        if isinstance(raw, str) and raw:
            block = _build_mcp_image_block(raw, default_mime=default_mime)
            if block is not None:
                image_blocks.append(block)

    raw_b64 = out.pop("image_png_b64", None)
    if not out.get("saved_path") and isinstance(raw_b64, str) and raw_b64:
        saved = _save_b64_image(raw_b64, prefix="gw_captcha", ext="png")
        if saved:
            out["saved_path"] = saved
    _collect_mcp_image(raw_b64, "image/png")

    raw_orig_b64 = out.pop("raw_png_b64", None)
    if not out.get("raw_saved_path") and isinstance(raw_orig_b64, str) and raw_orig_b64:
        raw_saved = _save_b64_image(raw_orig_b64, prefix="gw_captcha_raw", ext="png")
        if raw_saved:
            out["raw_saved_path"] = raw_saved
    _collect_mcp_image(raw_orig_b64, "image/png")

    raw_chars = out.get("chars")
    if isinstance(raw_chars, list):
        compact_chars: list[dict[str, Any]] = []
        for idx, ch in enumerate(raw_chars):
            if not isinstance(ch, dict):
                continue
            item = dict(ch)
            cb64 = item.pop("png_b64", None) or item.pop("image_png_b64", None)
            item.pop("image_png_b64", None)
            if not item.get("saved_path") and isinstance(cb64, str) and cb64:
                cpath = _save_b64_image(cb64, prefix=f"gw_ocr_{idx}", ext="png")
                if cpath:
                    item["saved_path"] = cpath
            _collect_mcp_image(cb64, "image/png")
            compact_chars.append(item)
        out["chars"] = compact_chars

    snap_b64 = out.pop("screenshot_jpeg_b64", None)
    if isinstance(snap_b64, str) and snap_b64:
        snap = _save_b64_image(snap_b64, prefix="gw_captcha_snap", ext="jpg")
        if snap:
            out["screenshot_path"] = snap
        _collect_mcp_image(snap_b64, "image/jpeg")

    if include_mcp_content and image_blocks:
        return _attach_mcp_content(out, image_blocks)
    return out


def _truncate_payload(data: dict[str, Any], *, key: str | None = None) -> dict[str, Any]:
    raw = json.dumps(data if key is None else data.get(key), ensure_ascii=False)
    if len(raw) <= _MAX_TEXT_CHARS:
        return data
    return {
        "ok": True,
        "truncated": True,
        "total_chars": len(raw),
        "saved_path": data.get("saved_path"),
        "preview": raw[:_MAX_TEXT_CHARS],
        "hint": "返回值过长已截断；请传 save_to_file 落盘到 downloads/ 后用 Python 读取。",
    }


def describe_tools() -> dict[str, Any]:
    """Return all 8 Track A browser tools matching `extensions/browser_tool.ts`."""
    return {
        "tools": [
            {
                "name": "browser_open",
                "lock": LOCK_NAME,
                "description": (
                    "轨道 A（持久化有头 Patchright 浏览器 127.0.0.1:18924）：打开 URL 或激活窗口并返回简化 DOM（@eN）与截图路径。"
                    "遇登录页先用 browser_act(action='list_secrets') 查本机 DPAPI 凭证并用 fill_secret 回填（严禁索要明文密码）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "url": {"type": "string", "description": "要打开的网址（可省略，仅激活当前窗口并截图）"},
                        "profile": {"type": "string", "description": "持久化 Profile 名称，默认 'default'"},
                        "new_tab": {"type": "boolean", "description": "是否新建标签页打开，默认 false"},
                        "include_screenshot": {"type": "boolean", "description": "是否保存标注截图供 read 查看，默认 true"},
                        "include_mcp_content": {"type": "boolean", "description": "是否在返回值中附带 _mcp_content base64 图片块，默认随 NUVO_BROWSER_MCP_CONTENT 开启"},
                        "close_browser": {"type": "boolean", "description": "设为 true 时安全关闭浏览器并保存 Cookie"},
                    },
                },
            },
            {
                "name": "browser_snapshot",
                "lock": LOCK_NAME,
                "description": "读取当前轨道 A 页面的简化可交互 DOM（@e1..@eN）、表格概览、文本摘要与可选截图路径。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "tab_index": {"type": "integer"},
                        "include_screenshot": {"type": "boolean"},
                        "include_mcp_content": {"type": "boolean"},
                        "annotate": {"type": "boolean"},
                        "max_elements": {"type": "integer"},
                    },
                },
            },
            {
                "name": "browser_act",
                "lock": LOCK_NAME,
                "description": (
                    "执行网页单步动作（click/dblclick/hover/fill/type/press/select/scroll/wait/back/reload/"
                    "new_tab/switch_tab/close_tab/eval/list_secrets/fill_secret）。优先用 @eN；登录优先用 list_secrets/fill_secret。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "click",
                                "dblclick",
                                "hover",
                                "fill",
                                "type",
                                "press",
                                "select",
                                "scroll",
                                "wait",
                                "back",
                                "reload",
                                "new_tab",
                                "switch_tab",
                                "close_tab",
                                "eval",
                                "list_secrets",
                                "fill_secret",
                            ],
                        },
                        "ref": {"type": "string"},
                        "selector": {"type": "string"},
                        "text": {"type": "string"},
                        "value": {"type": "string"},
                        "key": {"type": "string"},
                        "secret_name": {"type": "string"},
                        "secret_field": {"type": "string", "enum": ["password", "username"]},
                        "auto_submit": {"type": "boolean"},
                        "submit_ref": {"type": "string"},
                        "submit_selector": {"type": "string"},
                        "submit_text": {"type": "string"},
                        "delta_y": {"type": "integer"},
                        "wait_ms": {"type": "integer"},
                        "tab_index": {"type": "integer"},
                        "include_screenshot": {"type": "boolean"},
                        "include_mcp_content": {"type": "boolean"},
                    },
                },
            },
            {
                "name": "browser_extract",
                "lock": LOCK_NAME,
                "description": "从页面 DOM 结构化提取表格/正文/链接或执行只读 JS（mode='tables'|'text'|'links'|'eval'）；大数据传 save_to_file 落盘。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "mode": {"type": "string", "enum": ["tables", "text", "links", "eval"]},
                        "selector": {"type": "string"},
                        "js": {"type": "string"},
                        "max_rows": {"type": "integer"},
                        "save_to_file": {"type": "string"},
                        "tab_index": {"type": "integer"},
                    },
                },
            },
            {
                "name": "browser_network",
                "lock": LOCK_NAME,
                "description": "读取自动拦截的 XHR/Fetch 接口响应或已下载文件列表（action='list'|'get'|'clear'|'downloads'）。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {"type": "string", "enum": ["list", "get", "clear", "downloads"]},
                        "id": {"type": "integer"},
                        "url_contains": {"type": "string"},
                        "save_to_file": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                },
            },
            {
                "name": "browser_captcha",
                "lock": LOCK_NAME,
                "description": "图形/短信验证码处理（probe/image/ocr/fill/submit/sms/click）；图片落盘后返回 saved_path 供 read 查看识别。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {"type": "string", "enum": ["probe", "image", "ocr", "fill", "submit", "sms", "click"]},
                        "code": {"type": "string"},
                        "selector": {"type": "string"},
                        "image_selector": {"type": "string"},
                        "submit_selector": {"type": "string"},
                        "auto_submit": {"type": "boolean"},
                        "scale": {"type": "integer"},
                        "threshold": {"type": "integer"},
                        "grayscale": {"type": "boolean"},
                        "timeout_ms": {"type": "integer"},
                        "pattern": {"type": "string"},
                        "interval_ms": {"type": "integer"},
                        "profile": {"type": "string"},
                        "tab_index": {"type": "integer"},
                        "include_screenshot": {"type": "boolean"},
                        "include_mcp_content": {"type": "boolean"},
                    },
                },
            },
            {
                "name": "browser_ocr",
                "lock": LOCK_NAME,
                "description": "将页面验证码图或给定 base64 PNG 按列投影切成单字并保存 PNG 路径返回。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "selector": {"type": "string"},
                        "image_b64": {"type": "string"},
                        "profile": {"type": "string"},
                        "tab_index": {"type": "integer"},
                        "include_mcp_content": {"type": "boolean"},
                    },
                },
            },
            {
                "name": "browser_script",
                "lock": LOCK_NAME,
                "description": "在当前页面主世界执行 JS 函数源码（如 'async (args) => { ... }'）完成查询/翻页/取数；大结果传 save_to_file 落盘。",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["js"],
                    "properties": {
                        "js": {"type": "string"},
                        "args": {"type": "object"},
                        "save_to_file": {"type": "string"},
                        "timeout_ms": {"type": "integer"},
                        "tab_index": {"type": "integer"},
                        "profile": {"type": "string"},
                    },
                },
            },
        ]
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Dispatch `browser_*` actions to the persistent Track A HTTP daemon."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    action = _strip_service_prefix(req.get("action") or req.get("tool"))
    args = req.get("arguments")
    params = dict(args) if isinstance(args, dict) else {}

    if action == "browser_open":
        want_mcp = _mcp_content_enabled(params)
        params.pop("include_mcp_content", None)
        if params.get("close_browser"):
            _daemon_post("/close", {"shutdown": False})
            return {"ok": True, "closed": True, "message": "已关闭轨道 A 浏览器并保存持久化 Profile 状态。"}
        return _compact_snapshot_result(
            _daemon_post("/open", params),
            "【轨道 A 持久化有头浏览器已就绪】",
            include_mcp_content=want_mcp,
        )

    if action == "browser_snapshot":
        want_mcp = _mcp_content_enabled(params)
        params.pop("include_mcp_content", None)
        return _compact_snapshot_result(_daemon_post("/snapshot", params), include_mcp_content=want_mcp)

    if action == "browser_act":
        want_mcp = _mcp_content_enabled(params)
        params.pop("include_mcp_content", None)
        act_name = str(params.get("action") or "").strip()
        if not act_name:
            raise AdapterError("INVALID_REQUEST", "browser_act requires 'action'.")
        if act_name in ("list_secrets", "fill_secret"):
            _ensure_daemon_capability(need_web_secrets=True)
        data = _daemon_post("/act", params)
        if act_name == "list_secrets":
            if not isinstance(data.get("secrets"), list):
                raise AdapterError("INVALID_RESPONSE", "missing secrets array from /act list_secrets")
            return {"ok": True, "count": len(data["secrets"]), "secrets": data["secrets"]}
        heading = "【安全凭证填充完成】" if act_name == "fill_secret" else f"【动作完成: {act_name}】"
        return _compact_snapshot_result(data, heading, include_mcp_content=want_mcp)

    if action == "browser_extract":
        return _truncate_payload(_daemon_post("/extract", params))

    if action == "browser_network":
        return _truncate_payload(_daemon_post("/network", params))

    if action == "browser_captcha":
        want_mcp = _mcp_content_enabled(params)
        params.pop("include_mcp_content", None)
        body = dict(params)
        if body.get("tab_index") is None:
            body["tab_index"] = 0
        raw_to = _parse_timeout_ms(params.get("timeout_ms"), default_ms=0) if params.get("timeout_ms") else 0
        to_s = min(170.0, raw_to / 1000.0 + 20.0) if raw_to > 0 else 90.0
        return _compact_captcha_result(
            _daemon_post("/captcha", body, timeout_sec=to_s),
            include_mcp_content=want_mcp,
        )

    if action == "browser_ocr":
        want_mcp = _mcp_content_enabled(params)
        params.pop("include_mcp_content", None)
        return _compact_captcha_result(
            _daemon_post("/ocr", params, timeout_sec=60.0),
            include_mcp_content=want_mcp,
        )

    if action == "browser_script":
        src = str(params.get("js") or "").strip()
        if not src:
            raise AdapterError("INVALID_REQUEST", "js 不能为空")
        is_fn = src.startswith(("async", "function")) or bool(_FN_JS_RE.match(src))
        if is_fn:
            _ensure_daemon_capability(need_eval_args=True)
        raw_to = _parse_timeout_ms(params.get("timeout_ms"), default_ms=90_000)
        data = _daemon_post(
            "/extract",
            {
                "mode": "eval",
                "js": src,
                "args": params.get("args") if is_fn else None,
                "save_to_file": params.get("save_to_file"),
                "tab_index": params.get("tab_index"),
                "profile": params.get("profile"),
            },
            timeout_sec=max(10.0, raw_to / 1000.0),
        )
        result = data.get("result", data)
        if isinstance(result, dict) and result.get("__page_navigated__"):
            return {
                "ok": True,
                "navigated": True,
                "url": result.get("url"),
                "title": result.get("title"),
                "hint": "页面已跳转导致脚本中止，可重新运行 browser_script 或 browser_extract(mode='tables')。",
            }
        wrapped = {"ok": True, "saved_path": data.get("saved_path"), "result": result}
        return _truncate_payload(wrapped, key="result")

    raise AdapterError("UNKNOWN_ACTION", f"Unsupported browser tool/action {action!r}")


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=(AdapterError,))


if __name__ == "__main__":
    raise SystemExit(main())
