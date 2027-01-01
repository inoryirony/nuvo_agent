#!/usr/bin/env python3
"""Unified Pulsar `kind: exec` gateway service for NuVo office adapters.

Aggregates `doc_translate` (3 tools, lock: `doc_translate`), `image_ops` (4 tools,
lock: `image_ops`), and built-in safe rendering tools `html_to_pdf` and
`doc_render_preview` (lock: `doc_translate`), preserving every tool's exact `lock`
and schema.
"""

from __future__ import annotations

import contextlib
import html
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._tool_compat import (  # noqa: E402
    is_owner_caller,
    is_reparse_or_symlink,
    validate_lane_dir,
)
from adapters._two_phase import AdapterError, run_exec_cli  # noqa: E402
from adapters.office import doc_translate, image_ops  # noqa: E402

SERVICE_NAME = "office"
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__office__", "mcp__doc_translate__", "mcp__image_ops__")
_RENDER_LOCK = "doc_translate"
_MAX_INLINE_HTML_BYTES = 2 * 1024 * 1024
_MAX_PREVIEW_PAGES = 12
_OFFICE_EXTS = frozenset({".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt"})
_HTML_EXTS = frozenset({".html", ".htm"})
_MIN_PDF_BYTES = 32
_DEFAULT_RENDER_TIMEOUT_SEC = 45
_MAX_RENDER_TIMEOUT_SEC = 120

_DROP_CONTENT_TAGS = frozenset(
    {
        "script",
        "iframe",
        "frame",
        "frameset",
        "object",
        "embed",
        "applet",
        "noscript",
        "foreignobject",
        "animate",
        "set",
        "animatetransform",
        "animatemotion",
        "use",
        "image",
        "feimage",
    }
)
_DROP_ALWAYS_TAGS = frozenset({"base", "link", "embed"})
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_URL_ATTRS = frozenset(
    {"src", "href", "data", "poster", "xlink:href", "action", "formaction", "background"}
)
_SVG_PRESENTATION_ATTRS = frozenset(
    {
        "fill",
        "stroke",
        "filter",
        "clip-path",
        "mask",
        "marker-start",
        "marker-mid",
        "marker-end",
        "cursor",
        "to",
        "from",
        "values",
    }
)
_DROP_ATTRS = frozenset({"srcset", "ping", "srcdoc", "dynsrc", "lowsrc"})
_SAFE_DATA_IMAGE_RE = re.compile(
    r"^data:image/(?:png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=]+$",
    re.IGNORECASE,
)
_SAFE_ANCHOR_RE = re.compile(r"^#[A-Za-z0-9_.\-:]+$")
_CTRL_WS_RE = re.compile(r"[\x00-\x20\x7f]+")
_CSS_COMMENT_RE = re.compile(r"/\*.*?(?:\*/|$)", re.DOTALL)
_CSS_HEX_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})\s?")
_CSS_CHAR_ESCAPE_RE = re.compile(r"\\([^\n\r\f0-9a-fA-F])")
_CSS_IMPORT_RE = re.compile(r"@\s*import\b[^;]*(?:;|$)", re.IGNORECASE)
_CSS_DANGEROUS_FN_RE = re.compile(r"\b(?:expression|behavior|-moz-binding)\s*[:(]", re.IGNORECASE)
_CSS_URL_FUNC_RE = re.compile(r"(?i)(?<![A-Za-z0-9_-])(url|image-set|-webkit-image-set|src)\s*\(")
_CSS_RESIDUAL_SCHEME_RE = re.compile(r"(?i)(?:https?://|file://|javascript:|//[^\s'\"<>)]*|//)")


def _decode_css_escapes(text: str) -> str:
    def _hex_sub(m: re.Match[str]) -> str:
        try:
            cp = int(m.group(1), 16)
        except ValueError:
            return ""
        if cp == 0 or cp > 0x10FFFF:
            return ""
        return chr(cp)

    out = _CSS_HEX_ESCAPE_RE.sub(_hex_sub, text)
    return _CSS_CHAR_ESCAPE_RE.sub(r"\1", out)


def _is_safe_data_image_uri(raw: str) -> bool:
    compact = _CTRL_WS_RE.sub("", raw)
    return bool(_SAFE_DATA_IMAGE_RE.match(compact))


def _sanitize_css(css_text: str) -> str:
    cleaned = _CSS_COMMENT_RE.sub("", css_text)
    cleaned = _decode_css_escapes(cleaned)
    cleaned = _CSS_IMPORT_RE.sub("", cleaned)

    # Single-pass scan for url/image-set/-webkit-image-set/src(...) with quote/paren tracking
    # so spaces before `(` and nested calls cannot bypass sanitization.
    out: list[str] = []
    i = 0
    n = len(cleaned)
    while i < n:
        match = _CSS_URL_FUNC_RE.search(cleaned, i)
        if match is None:
            out.append(cleaned[i:])
            break
        fn_name = match.group(1).lower()
        out.append(cleaned[i : match.start()])
        j = match.end()
        depth = 1
        quote_ch = ""
        while j < n and depth > 0:
            ch = cleaned[j]
            if quote_ch:
                if ch == quote_ch:
                    quote_ch = ""
            else:
                if ch in ("'", '"'):
                    quote_ch = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        inner = cleaned[match.end() : j].strip()
        if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ("'", '"'):
            inner = inner[1:-1].strip()
        if fn_name == "url" and _SAFE_DATA_IMAGE_RE.match(inner):
            out.append(f'url("{inner}")')
        else:
            out.append("none")
        i = j + 1 if j < n else n

    result = "".join(out)
    result = _CSS_DANGEROUS_FN_RE.sub("blocked(", result)
    result = _CSS_RESIDUAL_SCHEME_RE.sub("", result)
    while True:
        stripped = re.sub(r"</\s*style", "", result, flags=re.IGNORECASE)
        if stripped == result:
            break
        result = stripped
    return result.replace("<", r"\3c ")


def _sanitize_url_attr(attr_name: str, raw_val: str) -> str | None:
    decoded = html.unescape(raw_val).strip()
    if not decoded:
        return None
    if attr_name in ("href", "xlink:href") and _SAFE_ANCHOR_RE.match(decoded):
        return decoded
    if _is_safe_data_image_uri(decoded):
        return _CTRL_WS_RE.sub("", decoded)
    return None


class _LocalRenderHTMLSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._parts: list[str] = []
        self._skip_stack: list[str] = []
        self._in_style = False
        self._style_buf: list[str] = []

    def _flush_style(self) -> None:
        if self._style_buf:
            raw_css = html.unescape("".join(self._style_buf))
            self._style_buf.clear()
            self._parts.append(_sanitize_css(raw_css))

    def _emit_start(self, tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool) -> None:
        t = tag.lower()
        if self._skip_stack:
            if t in _DROP_CONTENT_TAGS and t not in _VOID_TAGS and not self_closing:
                self._skip_stack.append(t)
            return
        if t in _DROP_CONTENT_TAGS:
            if t not in _VOID_TAGS and not self_closing:
                self._skip_stack.append(t)
            return
        if t in _DROP_ALWAYS_TAGS:
            return
        if t == "meta":
            for k, _ in attrs:
                if (k or "").strip().lower() == "http-equiv":
                    return

        clean_attrs: list[str] = []
        for raw_k, raw_v in attrs:
            k = (raw_k or "").strip().lower()
            if not k or k.startswith("on") or k in _DROP_ATTRS:
                continue
            v = raw_v if raw_v is not None else ""
            if k in _URL_ATTRS:
                safe_u = _sanitize_url_attr(k, v)
                if safe_u is None:
                    continue
                clean_attrs.append(f' {k}="{html.escape(safe_u, quote=True)}"')
            elif k == "style":
                safe_css = _sanitize_css(html.unescape(v))
                clean_attrs.append(f' style="{html.escape(safe_css, quote=True)}"')
            elif k in _SVG_PRESENTATION_ATTRS:
                safe_val = _sanitize_css(html.unescape(v))
                clean_attrs.append(f' {k}="{html.escape(safe_val, quote=True)}"')
            else:
                decoded_v = html.unescape(v)
                clean_attrs.append(
                    f' {k}="{html.escape(decoded_v, quote=True)}"' if raw_v is not None else f" {k}"
                )

        if t == "style" and not self_closing:
            self._in_style = True
            self._style_buf.clear()
        close = " />" if self_closing else ">"
        self._parts.append(f"<{t}{''.join(clean_attrs)}{close}")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._emit_start(tag, attrs, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._emit_start(tag, attrs, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._skip_stack:
            if t in self._skip_stack:
                while self._skip_stack:
                    popped = self._skip_stack.pop()
                    if popped == t:
                        break
            return
        if t in _DROP_CONTENT_TAGS or t in _DROP_ALWAYS_TAGS or t in _VOID_TAGS:
            return
        if t == "style":
            self._flush_style()
            self._in_style = False
        self._parts.append(f"</{t}>")

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if self._in_style:
            self._style_buf.append(data)
        else:
            self._parts.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._skip_stack:
            return
        if self._in_style:
            self._style_buf.append(f"&{name};")
        else:
            self._parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._skip_stack:
            return
        if self._in_style:
            self._style_buf.append(f"&#{name};")
        else:
            self._parts.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        return

    def handle_decl(self, decl: str) -> None:
        if self._skip_stack:
            return
        if decl.strip().lower() == "doctype html":
            self._parts.append("<!DOCTYPE html>")

    def handle_pi(self, data: str) -> None:
        return

    def get_html(self) -> str:
        self._flush_style()
        return "".join(self._parts)


def _sanitize_html_for_local_render(html_text: str) -> str:
    """Strictly sanitize HTML via stdlib `html.parser` before local browser/soffice rendering."""
    sanitizer = _LocalRenderHTMLSanitizer()
    sanitizer.feed(html_text)
    sanitizer.close()
    return sanitizer.get_html()


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _wrap_doc_translate(req: dict[str, Any]) -> dict[str, Any]:
    args = req.get("arguments")
    caller = req.get("caller")
    return doc_translate.invoke_action(
        action=str(req.get("action") or ""),
        arguments=args if isinstance(args, dict) else {},
        caller=caller if isinstance(caller, dict) else {},
    )


def _wrap_image_ops(req: dict[str, Any]) -> dict[str, Any]:
    args = req.get("arguments")
    caller = req.get("caller")
    return image_ops.invoke_action(
        action=str(req.get("action") or ""),
        arguments=args if isinstance(args, dict) else {},
        caller=caller if isinstance(caller, dict) else {},
    )


def _with_default_lock(spec: dict[str, Any], default_lock: str) -> dict[str, Any]:
    out = dict(spec)
    if not str(out.get("lock") or "").strip():
        out["lock"] = default_lock
    return out


# ---------------------------------------------------------------------------
# Lane-scoped rendering helpers (`html_to_pdf`, `doc_render_preview`)
# ---------------------------------------------------------------------------


def _resolve_render_lane(caller: dict[str, Any]) -> tuple[Path | None, bool]:
    owner = is_owner_caller(caller)
    lane_dir, lane_err = validate_lane_dir(caller.get("lane_dir"))
    if lane_err:
        raise AdapterError("FORBIDDEN_PATH", f"非法的 lane_dir：{lane_err}")
    if lane_dir is None and not owner:
        raise AdapterError("MISSING_LANE_DIR", "非 owner 调用缺少合法 lane_dir，拒绝执行渲染操作。")
    return lane_dir, owner


def _check_no_symlink_inside(path: Path, root: Path) -> None:
    """Ensure neither ``path`` nor any ancestor up to ``root`` is a symlink/reparse point."""
    cur = path
    root_real = os.path.normcase(os.path.realpath(str(root)))
    while True:
        cur_real = os.path.normcase(os.path.realpath(str(cur))) if cur.exists() else ""
        if cur.exists() or cur.is_symlink():
            if is_reparse_or_symlink(cur):
                raise AdapterError("FORBIDDEN_PATH", f"路径不允许包含符号链接或重解析点：{cur}")
        if cur_real == root_real or cur == root or cur.parent == cur:
            break
        cur = cur.parent


def _resolve_contained_path(
    raw_path: Any,
    lane_dir: Path | None,
    owner: bool,
    *,
    must_exist: bool,
    label: str,
) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise AdapterError("INVALID_ARGUMENT", f"{label} 必须是非空路径字符串。")
    raw_s = raw_path.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in {"\r", "\n"} for ch in raw_s):
        raise AdapterError("FORBIDDEN_PATH", f"{label} 包含非法控制字符。")
    candidate = Path(raw_s).expanduser()
    if not candidate.is_absolute():
        if lane_dir is not None:
            candidate = lane_dir / candidate
        else:
            raise AdapterError("INVALID_ARGUMENT", f"{label} 必须是绝对路径。")
    if is_reparse_or_symlink(candidate):
        raise AdapterError("FORBIDDEN_PATH", f"{label} 不能是符号链接或重解析点。")
    if must_exist and not candidate.exists():
        raise AdapterError("FILE_NOT_FOUND", f"找不到 {label}：{raw_s}")
    real = Path(os.path.realpath(str(candidate)))
    if lane_dir is not None:
        if not real.is_relative_to(lane_dir):
            raise AdapterError("FORBIDDEN_PATH", f"{label} 超出当前会话隔离目录 lane_dir。")
        _check_no_symlink_inside(candidate, lane_dir)
    elif not owner:
        raise AdapterError("FORBIDDEN_PATH", f"{label} 缺少 lane_dir 边界约束。")
    return real


def _find_browser_bin() -> str | None:
    env_bin = (os.environ.get("NUVO_HTML_PDF_BROWSER") or "").strip()
    if env_bin and os.path.isfile(env_bin) and (os.name == "nt" or os.access(env_bin, os.X_OK)):
        return env_bin
    try:
        from adapters.docs import oa_voucher

        edge = oa_voucher._edge_bin()
        if edge and os.path.isfile(edge) and (os.name == "nt" or os.access(edge, os.X_OK)):
            return str(edge)
    except (ImportError, OSError, RuntimeError, AdapterError):
        pass
    for name in ("msedge", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    for fixed in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ):
        if os.path.isfile(fixed) and os.access(fixed, os.X_OK):
            return fixed
    return None


def _safe_render_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "SYSTEMROOT", "COMSPEC", "WINDIR", "PATHEXT", "LANG", "LC_ALL", "HOME", "TMPDIR", "TEMP", "TMP"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def _parse_timeout(raw: Any) -> int:
    if raw is None:
        return _DEFAULT_RENDER_TIMEOUT_SEC
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise AdapterError("INVALID_ARGUMENT", "timeout_sec 必须是整数。")
    if raw < 5 or raw > _MAX_RENDER_TIMEOUT_SEC:
        raise AdapterError("INVALID_ARGUMENT", f"timeout_sec 必须在 5..{_MAX_RENDER_TIMEOUT_SEC} 之间。")
    return raw


def _validate_pdf_file(pdf_path: Path) -> int:
    if not pdf_path.is_file():
        raise AdapterError("RENDER_FAILED", f"渲染未生成 PDF 文件：{pdf_path}")
    size = pdf_path.stat().st_size
    if size < _MIN_PDF_BYTES:
        raise AdapterError("RENDER_FAILED", f"生成的 PDF 文件过小（{size} 字节）。")
    with pdf_path.open("rb") as fh:
        head = fh.read(5)
    if head != b"%PDF-":
        raise AdapterError("RENDER_FAILED", "生成文件不是有效的 PDF（缺少 %PDF- 文件头）。")
    return int(size)


def _render_html_with_browser(browser_bin: str, html_file: Path, out_pdf: Path, timeout_sec: int) -> None:
    from adapters.sandbox import lane_python_service

    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nuvo_html_pdf_") as profile_dir:
        cmd = [
            browser_bin,
            "--headless=new",
            "--disable-gpu",
            "--disable-background-networking",
            "--disable-extensions",
            "--disable-file-system",
            "--blink-settings=scriptEnabled=false",
            "--proxy-server=http://0.0.0.0:1",
            "--proxy-bypass-list=<-loopback>",
            "--host-resolver-rules=MAP * ~NOTFOUND",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-pdf-header-footer",
            f"--user-data-dir={profile_dir}",
            f"--print-to-pdf={out_pdf}",
            html_file.as_uri(),
        ]
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": _safe_render_env(),
            "shell": False,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            raise AdapterError("RENDER_FAILED", f"启动浏览器渲染失败：{exc}") from exc
        stdout_b, _, stderr_b, _, timed_out = lane_python_service._communicate_bounded(
            proc,
            timeout_sec=timeout_sec,
        )
        if timed_out:
            raise AdapterError("RENDER_TIMEOUT", f"HTML 转 PDF 超时（>{timeout_sec}s）。")
    if proc.returncode != 0 and not out_pdf.is_file():
        err_msg = (stderr_b or stdout_b or b"").decode("utf-8", errors="replace").strip()[:400]
        raise AdapterError("RENDER_FAILED", f"浏览器渲染 PDF 失败（exit={proc.returncode}）：{err_msg}")


def _handle_html_to_pdf(req: dict[str, Any]) -> dict[str, Any]:
    args = req.get("arguments")
    params = args if isinstance(args, dict) else {}
    caller = req.get("caller")
    caller_dict = caller if isinstance(caller, dict) else {}
    lane_dir, owner = _resolve_render_lane(caller_dict)

    has_path = params.get("html_path") is not None and str(params.get("html_path") or "").strip() != ""
    has_inline = params.get("html") is not None and str(params.get("html") or "") != ""
    if has_path == has_inline:
        raise AdapterError("INVALID_ARGUMENT", "html_path 与 html 必须且只能提供其中一个。")
    timeout_sec = _parse_timeout(params.get("timeout_sec"))

    temp_html: Path | None = None
    try:
        if has_path:
            src_html = _resolve_contained_path(
                params.get("html_path"),
                lane_dir,
                owner,
                must_exist=True,
                label="html_path",
            )
            if src_html.suffix.lower() not in _HTML_EXTS:
                raise AdapterError("INVALID_ARGUMENT", f"html_path 必须是 .html/.htm 文件：{src_html.name}")
            if not src_html.is_file():
                raise AdapterError("INVALID_ARGUMENT", f"html_path 不是普通文件：{src_html}")
            if src_html.stat().st_size > _MAX_INLINE_HTML_BYTES:
                raise AdapterError("INVALID_ARGUMENT", f"html 文件超过上限（{_MAX_INLINE_HTML_BYTES} 字节）。")
            raw_html = src_html.read_text(encoding="utf-8", errors="replace")
            stem = src_html.stem
        else:
            raw_html = params.get("html")
            if not isinstance(raw_html, str) or not raw_html.strip():
                raise AdapterError("INVALID_ARGUMENT", "html 必须是非空字符串。")
            if len(raw_html.encode("utf-8")) > _MAX_INLINE_HTML_BYTES:
                raise AdapterError("INVALID_ARGUMENT", f"html 内容超过上限（{_MAX_INLINE_HTML_BYTES} 字节）。")
            stem = f"html_{secrets.token_hex(6)}"

        sanitized_html = _sanitize_html_for_local_render(raw_html)
        if lane_dir is not None:
            tmp_base = lane_dir / "tmp"
            if is_reparse_or_symlink(tmp_base):
                raise AdapterError("FORBIDDEN_PATH", "lane tmp 目录不能是符号链接或重解析点。")
            tmp_base.mkdir(parents=True, exist_ok=True)
        else:
            tmp_base = Path(tempfile.gettempdir())
        token = secrets.token_hex(6)
        temp_html = tmp_base / f"_html_to_pdf_{token}.html"
        temp_html.write_text(sanitized_html, encoding="utf-8")
        html_file = Path(os.path.realpath(str(temp_html)))

        raw_out = params.get("output_path")
        if raw_out is not None and str(raw_out).strip():
            out_pdf = _resolve_contained_path(
                raw_out,
                lane_dir,
                owner,
                must_exist=False,
                label="output_path",
            )
            if out_pdf.suffix.lower() != ".pdf":
                raise AdapterError("INVALID_ARGUMENT", "output_path 必须以 .pdf 结尾。")
        else:
            if lane_dir is not None:
                exp_dir = lane_dir / "exports"
                if is_reparse_or_symlink(exp_dir):
                    raise AdapterError("FORBIDDEN_PATH", "lane exports 目录不能是符号链接或重解析点。")
                exp_dir.mkdir(parents=True, exist_ok=True)
                out_pdf = Path(os.path.realpath(str(exp_dir))) / f"{stem}.pdf"
            else:
                raise AdapterError("INVALID_ARGUMENT", "未提供 lane_dir 时必须显式指定 output_path。")

        browser_bin = _find_browser_bin()
        if browser_bin:
            backend = "browser_headless"
            _render_html_with_browser(browser_bin, html_file, out_pdf, timeout_sec)
        else:
            soffice_bin, soffice_err = doc_translate._resolve_soffice_bin()
            if not soffice_bin:
                raise AdapterError(
                    "RENDER_BACKEND_UNAVAILABLE",
                    soffice_err or "未找到可用的 HTML→PDF 渲染后端（msedge/chromium/soffice）。",
                )
            backend = "libreoffice"
            out_pdf.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="nuvo_lo_pdf_") as lo_out:
                lo_out_path = Path(lo_out)
                converted, lo_err = doc_translate._run_soffice_convert(
                    soffice_bin,
                    html_file,
                    "pdf",
                    lo_out_path,
                    timeout_sec=timeout_sec,
                )
                if converted is None:
                    raise AdapterError("RENDER_FAILED", lo_err or "LibreOffice HTML 转 PDF 失败。")
                shutil.copy2(converted, out_pdf)

        pdf_bytes = _validate_pdf_file(out_pdf)
        return {
            "ok": True,
            "pdf_path": str(out_pdf),
            "backend": backend,
            "bytes": pdf_bytes,
        }
    finally:
        if temp_html is not None:
            with contextlib.suppress(OSError):
                temp_html.unlink(missing_ok=True)


def _import_pymupdf() -> Any:
    try:
        import pymupdf  # type: ignore[import-not-found]

        return pymupdf
    except ImportError:
        try:
            import fitz  # type: ignore[import-not-found]

            return fitz
        except ImportError as exc:
            raise AdapterError(
                "PYMUPDF_UNAVAILABLE",
                "当前环境未安装 pymupdf (fitz)，无法将 PDF 渲染为预览 PNG。",
            ) from exc


def _select_preview_pages(raw_pages: Any, total_pages: int) -> list[int]:
    if total_pages <= 0:
        raise AdapterError("RENDER_FAILED", "PDF 总页数为 0。")
    if raw_pages is None:
        if total_pages <= 4:
            return list(range(1, total_pages + 1))
        return [1, 2, total_pages]
    if not isinstance(raw_pages, list) or not raw_pages:
        raise AdapterError("INVALID_ARGUMENT", "pages 必须是非空整数数组（1-based）。")
    if len(raw_pages) > _MAX_PREVIEW_PAGES:
        raise AdapterError("INVALID_ARGUMENT", f"单次最多预览 {_MAX_PREVIEW_PAGES} 页。")
    chosen: list[int] = []
    seen: set[int] = set()
    for item in raw_pages:
        if isinstance(item, bool) or not isinstance(item, int):
            raise AdapterError("INVALID_ARGUMENT", "pages 中的每一项必须是整数。")
        if item < 1 or item > total_pages:
            raise AdapterError("INVALID_ARGUMENT", f"页码 {item} 超出范围（1..{total_pages}）。")
        if item not in seen:
            seen.add(item)
            chosen.append(item)
    return chosen


def _handle_doc_render_preview(req: dict[str, Any]) -> dict[str, Any]:
    args = req.get("arguments")
    params = args if isinstance(args, dict) else {}
    caller = req.get("caller")
    caller_dict = caller if isinstance(caller, dict) else {}
    lane_dir, owner = _resolve_render_lane(caller_dict)

    input_path = _resolve_contained_path(
        params.get("input_path"),
        lane_dir,
        owner,
        must_exist=True,
        label="input_path",
    )
    if not input_path.is_file():
        raise AdapterError("INVALID_ARGUMENT", f"input_path 不是普通文件：{input_path}")
    ext = input_path.suffix.lower()
    if ext != ".pdf" and ext not in _OFFICE_EXTS:
        raise AdapterError(
            "INVALID_ARGUMENT",
            f"不支持的文件类型：{ext}（仅支持 .pdf / .docx / .doc / .xlsx / .xls / .pptx / .ppt）。",
        )

    dpi = params.get("dpi", 130)
    if isinstance(dpi, bool) or not isinstance(dpi, int) or dpi < 72 or dpi > 240:
        raise AdapterError("INVALID_ARGUMENT", "dpi 必须是 72..240 之间的整数。")
    timeout_sec = _parse_timeout(params.get("timeout_sec"))

    raw_out_dir = params.get("output_dir")
    if raw_out_dir is not None and str(raw_out_dir).strip():
        out_dir = _resolve_contained_path(
            raw_out_dir,
            lane_dir,
            owner,
            must_exist=False,
            label="output_dir",
        )
    elif lane_dir is not None:
        preview_root = lane_dir / "tmp" / "preview"
        if is_reparse_or_symlink(lane_dir / "tmp") or is_reparse_or_symlink(preview_root):
            raise AdapterError("FORBIDDEN_PATH", "lane preview 目录不能是符号链接或重解析点。")
        out_dir = Path(os.path.realpath(str(preview_root))) if preview_root.exists() else preview_root
        out_dir = out_dir / f"{input_path.stem}_{secrets.token_hex(4)}"
    else:
        raise AdapterError("INVALID_ARGUMENT", "未提供 lane_dir 时必须显式指定 output_dir。")

    out_dir.mkdir(parents=True, exist_ok=True)
    if lane_dir is not None and not Path(os.path.realpath(str(out_dir))).is_relative_to(lane_dir):
        raise AdapterError("FORBIDDEN_PATH", "output_dir 超出当前会话隔离目录 lane_dir。")

    if ext == ".pdf":
        pdf_path = input_path
        backend = "pymupdf"
    else:
        soffice_bin, soffice_err = doc_translate._resolve_soffice_bin()
        if not soffice_bin:
            raise AdapterError(
                "SOFFICE_UNAVAILABLE",
                soffice_err or "未找到 LibreOffice (soffice)，无法将 Office 文档转换为预览 PDF。",
            )
        pdf_path, lo_err = doc_translate._run_soffice_convert(
            soffice_bin,
            input_path,
            "pdf",
            out_dir,
            timeout_sec=timeout_sec,
        )
        if pdf_path is None:
            raise AdapterError("RENDER_FAILED", lo_err or "LibreOffice 文档转预览 PDF 失败。")
        backend = "libreoffice+pymupdf"

    pymupdf = _import_pymupdf()
    try:
        doc = pymupdf.open(str(pdf_path))
    except (OSError, RuntimeError, ValueError) as exc:
        raise AdapterError("RENDER_FAILED", f"无法打开 PDF 进行渲染：{exc}") from exc

    try:
        total_pages = int(len(doc))
        selected_pages = _select_preview_pages(params.get("pages"), total_pages)
        image_paths: list[str] = []
        for page_num in selected_pages:
            page = doc[page_num - 1]
            pix = page.get_pixmap(dpi=dpi)
            img_path = out_dir / f"page_{page_num}.png"
            if is_reparse_or_symlink(img_path):
                raise AdapterError("FORBIDDEN_PATH", f"预览输出文件不能是符号链接或重解析点：{img_path.name}")
            pix.save(str(img_path))
            image_paths.append(str(img_path))
    finally:
        with contextlib.suppress(Exception):
            doc.close()

    return {
        "ok": True,
        "input_path": str(input_path),
        "pdf_path": str(pdf_path),
        "total_pages": total_pages,
        "rendered_pages": selected_pages,
        "image_paths": image_paths,
        "backend": backend,
    }


_BUILTIN_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "html_to_pdf",
        "lock": _RENDER_LOCK,
        "description": (
            "将受限目录（lane_dir）内的 HTML 文件或内联 HTML 内容安全渲染为 PDF（输出到 <lane_dir>/exports/），"
            "优先使用 headless Chromium/Edge，其次回退 LibreOffice。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "html_path": {"type": "string", "description": "lane_dir 内的 .html/.htm 文件路径（与 html 二选一）。"},
                "html": {"type": "string", "description": "内联 HTML 内容（与 html_path 二选一）。"},
                "output_path": {"type": "string", "description": "可选：输出 .pdf 路径（默认写入 <lane_dir>/exports/）。"},
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 5,
                    "maximum": _MAX_RENDER_TIMEOUT_SEC,
                    "default": _DEFAULT_RENDER_TIMEOUT_SEC,
                },
            },
        },
    },
    {
        "name": "doc_render_preview",
        "lock": _RENDER_LOCK,
        "description": (
            "将受限目录（lane_dir）内的 PDF/DOCX/DOC/XLSX/XLS/PPTX/PPT 渲染为预览 PNG 图片"
            "（默认写入 <lane_dir>/tmp/preview/），返回图片路径列表供模型直接调用 read 视觉自检。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["input_path"],
            "properties": {
                "input_path": {"type": "string", "description": "待预览的文档路径（必须在 lane_dir 内）。"},
                "pages": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "description": f"可选：1-based 页码列表（最多 {_MAX_PREVIEW_PAGES} 页；<=4 页默认全部，>4 页默认 [1, 2, 最后页]）。",
                },
                "dpi": {"type": "integer", "minimum": 72, "maximum": 240, "default": 130},
                "output_dir": {"type": "string", "description": "可选：预览 PNG 输出目录（必须在 lane_dir 内）。"},
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 5,
                    "maximum": _MAX_RENDER_TIMEOUT_SEC,
                    "default": _DEFAULT_RENDER_TIMEOUT_SEC,
                },
            },
        },
    },
)

_BUILTIN_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "html_to_pdf": _handle_html_to_pdf,
    "doc_render_preview": _handle_doc_render_preview,
}

_CHILDREN: tuple[tuple[Any, str, Callable[[dict[str, Any]], dict[str, Any]]], ...] = (
    (doc_translate, "doc_translate", _wrap_doc_translate),
    (image_ops, "image_ops", _wrap_image_ops),
)


def _build_router() -> dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    router: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {}
    for mod, _default_lock, handler in _CHILDREN:
        for spec in mod.describe_tools().get("tools", []):
            name = str(spec.get("name") or "").strip()
            action = str(spec.get("action") or name).strip()
            if not name:
                raise ValueError(f"Office tool spec in {mod.__name__} missing 'name'.")
            if name in router:
                raise ValueError(f"Duplicate office tool name: {name!r}")
            router[name] = (action, handler)
            if action and action != name:
                if action in router:
                    raise ValueError(f"Duplicate office action name: {action!r}")
                router[action] = (action, handler)
    for spec in _BUILTIN_SPECS:
        name = str(spec["name"])
        if name in router:
            raise ValueError(f"Duplicate office tool name: {name!r}")
        router[name] = (name, _BUILTIN_HANDLERS[name])
    return router


TOOL_ROUTER: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = _build_router()


def describe_tools() -> dict[str, Any]:
    """Concatenate office tool specs with explicit per-tool locks."""
    tools: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for mod, default_lock, _handler in _CHILDREN:
        for spec in mod.describe_tools().get("tools", []):
            name = str(spec.get("name") or "").strip()
            if not name:
                raise ValueError(f"Office tool spec in {mod.__name__} missing 'name'.")
            if name in seen_names:
                raise ValueError(f"Duplicate office tool name in office_service: {name!r}")
            seen_names.add(name)
            tools.append(_with_default_lock(spec, default_lock))
    for spec in _BUILTIN_SPECS:
        name = str(spec["name"])
        if name in seen_names:
            raise ValueError(f"Duplicate office tool name in office_service: {name!r}")
        seen_names.add(name)
        tools.append(dict(spec))
    return {"tools": tools}


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Normalize tool/action name and dispatch to the owning office adapter."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    candidates = (
        _strip_service_prefix(req.get("tool")),
        _strip_service_prefix(req.get("action")),
    )
    for key in candidates:
        if key and key in TOOL_ROUTER:
            canonical_action, handler = TOOL_ROUTER[key]
            child_req = dict(req)
            child_req["action"] = canonical_action
            return handler(child_req)
    raw_label = candidates[0] or candidates[1]
    raise AdapterError("UNKNOWN_ACTION", f"Unsupported office tool/action {raw_label!r}")


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=(AdapterError,))


if __name__ == "__main__":
    raise SystemExit(main())
