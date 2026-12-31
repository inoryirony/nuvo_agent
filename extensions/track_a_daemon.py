"""Nuvo Track A persistent headed browser daemon (Patchright).

Provides a single-threaded local HTTP JSON API on 127.0.0.1:18924 for Nuvo Pi agents:
- Always runs Patchright Chromium (or msedge channel) in headed mode (headless=False)
  with a persistent user_data_dir so agent-completed logins / SMS / cookies survive.
- 验证码：/captcha 提供 probe（定位图形码/短信码输入框与图片）、image（图形码放大+二值化交出 PNG，由多模态模型自己识别）、fill（把识别出的字符写进输入框，可自动回车提交）、sms（等短信码出现并读出）、click（换一张）。/ocr 提供离线列投影切分，逐字识别用。识别与填写全部由 Agent 自己完成。
- Captures simplified interactive DOM (@eN refs) + optional annotated JPEG screenshot
  for multimodal decision-making (dsv4f).
- Extracts tables (HTML <table> + ARIA grid + ElementUI/AntD) and intercepted XHR/Fetch
  API responses directly with zero OCR hallucination.
- Saves triggered downloads and exported CSV/JSON files to a dedicated downloads dir.
"""

from __future__ import annotations

import base64
import csv
import ctypes
import faulthandler
import io
import ipaddress
import json
import math
import os
import random
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from ctypes import wintypes
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlparse, urlsplit

from PIL import Image

try:
    import captcha_solver
except Exception:  # pragma: no cover
    captcha_solver = None
from patchright.sync_api import BrowserContext, Download, Page, Response, sync_playwright

BASE_DIR = Path(os.environ.get("NUVO_BROWSER_DIR", r"D:\work\erp-pilot\browser"))
PROFILES_DIR = Path(os.environ.get("NUVO_BROWSER_PROFILES_DIR", str(BASE_DIR / "profiles")))
DOWNLOADS_DIR = Path(os.environ.get("NUVO_BROWSER_DOWNLOADS_DIR", str(BASE_DIR / "downloads")))
SECRETS_DIR = Path(os.environ.get("NUVO_SECRETS_DIR", str(BASE_DIR.parent / "secrets")))
STATE_FILE = BASE_DIR / "daemon.json"
# 能力位：/extract mode=eval 是否支持 args 实参透传（老版本忽略 args，会静默传 null）
EVAL_ARGS_SUPPORTED = 2
# 能力位：是否支持本机 DPAPI 网站凭证清单与 origin 强绑定自动填充
WEB_SECRETS_SUPPORTED = 1
_SECRET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_USERNAME_INPUT_TYPES = frozenset({"", "text", "email", "search", "tel", "url"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_AUTH_PATH_RE = re.compile(r"(?:/|^)(?:login|signin|sign-in|auth|oauth|token|password|passwd|session)(?:/|$)", re.I)
_MAX_SECRET_DPAPI_BYTES = 65536
_MAX_SECRET_META_BYTES = 16384
_MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
HOST = os.environ.get("NUVO_BROWSER_HOST", "127.0.0.1")
PORT = int(os.environ.get("NUVO_BROWSER_PORT", "18924"))
DEFAULT_CHANNEL = os.environ.get("NUVO_BROWSER_CHANNEL", "msedge").strip()  # "msedge" (real signed Edge Chromium), "chrome", or "" (bundled Chromium)

MAX_NET_ENTRIES = 100
MAX_NET_BODY_BYTES = 4 * 1024 * 1024  # 4 MB per captured API response
MAX_SCREENSHOT_WIDTH = 1280
JPEG_QUALITY = 75

_CAPTURE_MIME_HINTS = (
    "application/json",
    "+json",
    "text/csv",
    "application/csv",
    "text/tab-separated-values",
    "application/xml",
    "text/xml",
    "text/plain",
)
_STREAM_MIME_HINTS = (
    "text/event-stream",
    "application/octet-stream",
    "application/x-ndjson",
    "application/stream+json",
    "application/grpc-web",
    "multipart/",
    "video/",
    "audio/",
    "application/pdf",
    "application/zip",
    "application/wasm",
)
_SKIP_EXTS = (
    ".js", ".mjs", ".css", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
    ".ico", ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".mp3", ".map",
)
_MAX_REQUEST_TIMEOUT_MS = 165_000
_DEFAULT_WATCHDOG_SEC = 210.0
WATCHDOG_POLL_SEC = 5.0


def _write_stderr_raw(msg: str) -> None:
    try:
        os.write(2, msg.encode("utf-8", errors="replace"))
    except Exception:
        pass


def _parse_watchdog_sec(raw: str | None, *, default: float = _DEFAULT_WATCHDOG_SEC) -> float:
    text = (raw or "").strip()
    if not text:
        return default
    try:
        val = float(text)
    except ValueError:
        _write_stderr_raw(f"[track-a] invalid NUVO_TRACK_A_WATCHDOG_SEC={text!r}; using {default}s\n")
        return default
    if not math.isfinite(val) or val < 0:
        _write_stderr_raw(f"[track-a] non-finite/negative NUVO_TRACK_A_WATCHDOG_SEC={text!r}; using {default}s\n")
        return default
    return val


WATCHDOG_SEC = _parse_watchdog_sec(os.environ.get("NUVO_TRACK_A_WATCHDOG_SEC"))
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: dict[str, Any] = {"path": None, "started": 0.0, "timeout_sec": 0.0, "gen": 0}


def _set_inflight(path: str | None, *, timeout_sec: float | None = None) -> int:
    with _INFLIGHT_LOCK:
        _INFLIGHT["gen"] = int(_INFLIGHT.get("gen") or 0) + 1
        gen = int(_INFLIGHT["gen"])
        if path:
            _INFLIGHT["path"] = path
            _INFLIGHT["started"] = time.monotonic()
            _INFLIGHT["timeout_sec"] = float(timeout_sec) if timeout_sec is not None else 0.0
        else:
            _INFLIGHT["path"] = None
            _INFLIGHT["started"] = 0.0
            _INFLIGHT["timeout_sec"] = 0.0
        return gen


def _check_watchdog_expired(now: float | None, threshold_sec: float) -> tuple[str, float, int, float] | None:
    if not math.isfinite(threshold_sec) or threshold_sec <= 0:
        return None
    with _INFLIGHT_LOCK:
        path = _INFLIGHT.get("path")
        started = float(_INFLIGHT.get("started") or 0.0)
        req_timeout = float(_INFLIGHT.get("timeout_sec") or 0.0)
        gen = int(_INFLIGHT.get("gen") or 0)
        cur = time.monotonic() if now is None else now
    if not path or started <= 0.0:
        return None
    eff_threshold = max(threshold_sec, req_timeout)
    elapsed = cur - started
    if elapsed >= eff_threshold:
        return str(path), elapsed, gen, eff_threshold
    return None


def _kill_own_tree_best_effort() -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
        except Exception:
            pass


def _start_watchdog(threshold_sec: float, *, poll_sec: float = WATCHDOG_POLL_SEC) -> threading.Thread | None:
    if not math.isfinite(threshold_sec) or threshold_sec <= 0:
        return None

    def _loop() -> None:
        while True:
            time.sleep(max(0.2, poll_sec))
            expired = _check_watchdog_expired(None, threshold_sec)
            if expired is None:
                continue
            path, elapsed, gen, eff_threshold = expired
            with _INFLIGHT_LOCK:
                if int(_INFLIGHT.get("gen") or 0) != gen or not _INFLIGHT.get("path"):
                    continue
            ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            _write_stderr_raw(
                f"[{ts}] WATCHDOG_TIMEOUT path={path} elapsed={elapsed:.1f}s threshold={eff_threshold:.1f}s; dumping threads and exiting\n"
            )
            try:
                faulthandler.dump_traceback(file=2, all_threads=True)
            except Exception:
                pass
            _kill_own_tree_best_effort()
            os._exit(2)

    t = threading.Thread(target=_loop, name="track-a-watchdog", daemon=True)
    t.start()
    return t


class _TrackAHTTPServer(HTTPServer):
    request_queue_size = 8
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

# JS injected to collect simplified interactive DOM (@eN) + optional visual badges
SNAPSHOT_JS = r"""
(opts) => {
  const maxElements = opts.maxElements || 120;
  const maxTextChars = opts.maxTextChars || 4000;
  const annotate = Boolean(opts.annotate);

  // Clean old refs and overlay
  document.querySelectorAll('[data-nuvo-ref]').forEach(el => el.removeAttribute('data-nuvo-ref'));
  const oldOverlay = document.getElementById('__nuvo_ref_overlay__');
  if (oldOverlay) oldOverlay.remove();

  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 800;

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) return false;
    return true;
  }

  function cleanText(s, limit) {
    return String(s || '').replace(/\s+/g, ' ').trim().slice(0, limit || 90);
  }

  const selector = [
    'a[href]',
    'button',
    'input',
    'select',
    'textarea',
    '[role="button"]',
    '[role="link"]',
    '[role="tab"]',
    '[role="menuitem"]',
    '[role="option"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="combobox"]',
    '[role="textbox"]',
    '[onclick]',
    '[tabindex]:not([tabindex="-1"])',
    '.el-pagination button',
    '.el-pagination li.number',
    '.ant-pagination-item',
    '.ant-pagination-next',
    '.ant-pagination-prev'
  ].join(',');

  const raw = Array.from(document.querySelectorAll(selector));
  const seen = new Set();
  const elements = [];

  let overlay = null;
  if (annotate) {
    overlay = document.createElement('div');
    overlay.id = '__nuvo_ref_overlay__';
    overlay.style.cssText = 'position:fixed;left:0;top:0;width:100vw;height:100vh;pointer-events:none;z-index:2147483647;';
    document.documentElement.appendChild(overlay);
  }

  for (const el of raw) {
    if (elements.length >= maxElements) break;
    if (seen.has(el)) continue;
    seen.add(el);
    if (!isVisible(el)) continue;
    if (el.disabled) continue;

    const r = el.getBoundingClientRect();
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const type = (tag === 'input' ? (el.type || el.getAttribute('type') || 'text') : '');
    if (tag === 'input' && type.toLowerCase() === 'hidden') continue;

    const text = cleanText(
      el.innerText || el.textContent || el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('alt') || ''
    , 80);
    const placeholder = cleanText(el.getAttribute('placeholder') || '', 50);
    let val = '';
    if (tag === 'input' || tag === 'textarea') {
      val = type.toLowerCase() === 'password' ? (el.value ? '***' : '') : cleanText(el.value || '', 50);
    } else if (tag === 'select') {
      const opt = el.options && el.options[el.selectedIndex];
      val = opt ? cleanText(opt.text, 50) : '';
    }
    const href = tag === 'a' ? cleanText(el.getAttribute('href') || '', 80) : '';

    // Skip empty non-input clickable wrappers that have no label
    if (!text && !placeholder && !val && tag !== 'input' && tag !== 'select' && tag !== 'textarea') {
      continue;
    }

    const idx = elements.length + 1;
    const ref = `e${idx}`;
    el.setAttribute('data-nuvo-ref', ref);

    elements.push({
      ref: '@' + ref,
      tag: type ? `${tag}:${type}` : (role ? `${tag}[${role}]` : tag),
      text,
      placeholder,
      value: val,
      href,
      box: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)]
    });

    if (overlay) {
      const badge = document.createElement('div');
      badge.textContent = String(idx);
      badge.style.cssText = [
        'position:fixed',
        `left:${Math.max(0, Math.round(r.left))}px`,
        `top:${Math.max(0, Math.round(r.top))}px`,
        'background:#d92626',
        'color:#ffffff',
        'font:bold 11px/1.2 monospace',
        'padding:1px 4px',
        'border-radius:3px',
        'box-shadow:0 0 0 1px #ffffff',
        'pointer-events:none'
      ].join(';');
      overlay.appendChild(badge);
    }
  }

  // Summarize tables / grids on page
  const tableSummaries = [];
  const htmlTables = Array.from(document.querySelectorAll('table'));
  htmlTables.forEach((t, i) => {
    const rows = t.querySelectorAll('tr').length;
    if (rows === 0) return;
    const firstRow = t.querySelector('tr');
    const cols = firstRow ? firstRow.querySelectorAll('th,td').length : 0;
    const sample = cleanText(firstRow ? firstRow.innerText : '', 100);
    tableSummaries.push({ kind: 'table', index: i, rows, cols, preview: sample });
  });
  const ariaGrids = Array.from(document.querySelectorAll('[role="table"],[role="grid"]'));
  ariaGrids.forEach((g, i) => {
    const rows = g.querySelectorAll('[role="row"]').length;
    if (rows === 0) return;
    const firstRow = g.querySelector('[role="row"]');
    const sample = cleanText(firstRow ? firstRow.innerText : '', 100);
    tableSummaries.push({ kind: 'aria-grid', index: i, rows, preview: sample });
  });

  // Compact visible text outline
  const bodyText = String((document.body && document.body.innerText) || '')
    .replace(/\r/g, '')
    .replace(/[ \t]+/g, ' ')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
    .slice(0, maxTextChars);

  return {
    url: location.href,
    title: document.title || '',
    viewport: { width: vw, height: vh, scrollY: Math.round(window.scrollY), scrollHeight: document.documentElement.scrollHeight },
    elements,
    tables: tableSummaries,
    text_excerpt: bodyText
  };
}
"""

CLEAR_OVERLAY_JS = r"""
() => {
  const el = document.getElementById('__nuvo_ref_overlay__');
  if (el) el.remove();
}
"""
# ---------------- captcha helpers (agent fills captcha itself) ----------------
CAPTCHA_PROBE_JS = r"""
(opts) => {
  const clean = (s) => String(s || "").replace(/\s+/g, " ").trim();
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return false;
    const st = getComputedStyle(el);
    if (st.visibility === "hidden" || st.display === "none" || Number(st.opacity) === 0) return false;
    return r.bottom > -200 && r.top < (window.innerHeight + 400);
  };
  const attrOf = (el) => [
    el.id || "", el.name || "", el.className || "", el.getAttribute("placeholder") || "",
    el.getAttribute("aria-label") || "", el.getAttribute("title") || "", el.getAttribute("type") || ""
  ].join(" ").toLowerCase();
  const CODE_HINT = /(captcha|verify|verif|vcode|validate|checkcode|check_code|authcode|auth_code|imgcode|img_code|smscode|sms_code|otp|security|randomcode|random_code|yzm|yanzheng|validatecode)/;
  const CODE_LABEL = /(验证码|校验码|图形码|短信码|动态码|安全码)/;
  const inputs = [], imgs = [], sends = [];
  const all = Array.from(document.querySelectorAll("input,textarea,img,canvas,button,a,span,label"));
  for (const el of all) {
    if (!vis(el)) continue;
    const tag = el.tagName.toLowerCase();
    const a = attrOf(el);
    const txt = clean(el.innerText || el.textContent || "").slice(0, 60);
    if (tag === "input" || tag === "textarea") {
      const r = el.getBoundingClientRect();
      inputs.push({
        tag: tag, id: el.id || "", name: el.name || "", type: el.getAttribute("type") || "",
        placeholder: el.getAttribute("placeholder") || "", maxlength: el.getAttribute("maxlength") || "",
        value: (el.value || "").slice(0, 40),
        hint: CODE_HINT.test(a), label: CODE_LABEL.test(txt),
        rect: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)}
      });
    } else if (tag === "img" || tag === "canvas") {
      const r = el.getBoundingClientRect();
      imgs.push({
        tag: tag, id: el.id || "", cls: (el.getAttribute && el.getAttribute("class")) || "",
        src: el.getAttribute && el.getAttribute("src") ? String(el.getAttribute("src")).slice(0, 160) : "",
        alt: (el.getAttribute && el.getAttribute("alt")) || "",
        w: Math.round(r.width), h: Math.round(r.height),
        rect: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)},
        hint: CODE_HINT.test(a)
      });
    } else if (tag === "button" || tag === "a" || tag === "span") {
      if (CODE_LABEL.test(txt) && /(发送|获取|重新|换|刷新|send|get|resend|refresh)/i.test(txt)) {
        sends.push({tag: tag, text: txt, id: el.id || "", cls: (el.getAttribute && el.getAttribute("class")) || ""});
      }
    }
  }
  const scored = imgs.map(it => {
    let s = 0;
    if (it.hint) s += 100;
    if (it.w >= 50 && it.w <= 320 && it.h >= 18 && it.h <= 110) s += 30;
    if (Math.abs((it.w / Math.max(it.h, 1)) - 3.2) < 1.6) s += 10;
    return Object.assign({}, it, {score: s});
  }).sort((a, b) => b.score - a.score);
  const codeInputs = inputs.filter(i => i.hint || i.label || (i.maxlength && Number(i.maxlength) >= 4 && Number(i.maxlength) <= 8));
  return {
    url: location.href, title: document.title,
    candidate_inputs: codeInputs.length ? codeInputs : inputs.slice(0, 12),
    all_input_count: inputs.length,
    candidate_images: scored.slice(0, 6),
    send_buttons: sends.slice(0, 6),
    page_hint: clean(document.body ? (document.body.innerText || "") : "").slice(0, 240)
  };
}
"""

CAPTCHA_SOLVE_JS = r"""
(opts) => {
  return new Promise((resolve) => {
    const sel = opts.selector;
    const el = sel ? document.querySelector(sel) : null;
    if (!el) { resolve({error: "captcha image element not found: " + sel}); return; }
    const pad = Number(opts.padding || 8);
    const scale = Number(opts.scale || 3);
    const gray = opts.grayscale !== false;
    const thr = Number(opts.threshold || 0);
    const drawCanvas = (cw, ch, painter) => {
      const c = document.createElement("canvas");
      c.width = cw; c.height = ch;
      painter(c.getContext("2d"), cw, ch);
      return c;
    };
    const enhance = (c) => {
      const ctx = c.getContext("2d");
      const im = ctx.getImageData(0, 0, c.width, c.height);
      const d = im.data;
      for (let i = 0; i < d.length; i += 4) {
        if (gray) {
          const y = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
          d[i] = d[i + 1] = d[i + 2] = y;
        }
        if (thr > 0) {
          const v = d[i] >= thr ? 255 : 0;
          d[i] = d[i + 1] = d[i + 2] = v;
        }
      }
      ctx.putImageData(im, 0, 0);
      return c;
    };
    const finish = (c, source) => {
      const big = drawCanvas((c.width + pad * 2) * scale, (c.height + pad * 2) * scale, (ctx) => {
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, (c.width + pad * 2) * scale, (c.height + pad * 2) * scale);
        ctx.imageSmoothingEnabled = false;
        ctx.drawImage(c, pad * scale, pad * scale, c.width * scale, c.height * scale);
      });
      let url = "";
      try { url = enhance(big).toDataURL("image/png"); } catch (e) { resolve({error: "toDataURL failed: " + String(e)}); return; }
      resolve({data_url: url, width: big.width, height: big.height, source: source});
    };
    const tag = el.tagName.toLowerCase();
    if (tag === "canvas") {
      try { finish(el, "canvas"); } catch (e) { resolve({error: String(e)}); }
      return;
    }
    const src = el.currentSrc || el.src || "";
    const box = (c, source) => {
      try { finish(c, source); } catch (e) { resolve({fallback_url: src, error: "draw failed: " + String(e)}); }
    };
    const viaNewImage = (reason) => {
      const img = new Image();
      img.crossOrigin = "anonymous";
      img.onload = () => {
        const c = drawCanvas(img.naturalWidth || 120, img.naturalHeight || 40, (ctx) => ctx.drawImage(img, 0, 0));
        box(c, "img-reload");
      };
      img.onerror = () => resolve({fallback_url: src, error: "image load failed: " + reason});
      img.src = src;
    };
    if (el.complete !== false && (el.naturalWidth || 0) > 0) {
      try {
        const c = drawCanvas(el.naturalWidth, el.naturalHeight, (ctx) => ctx.drawImage(el, 0, 0));
        finish(c, "img-decoded");
        return;
      } catch (e) {
        viaNewImage("decoded draw failed: " + String(e));
        return;
      }
    }
    viaNewImage("not decoded");
    setTimeout(() => resolve({fallback_url: src, error: "captcha image extraction timeout"}), 8000);
  });
}
"""
CAPTCHA_RAW_JS = r"""
(opts) => {
  return new Promise((resolve) => {
    const el = opts.selector ? document.querySelector(opts.selector) : null;
    if (!el) { resolve({error: "captcha image element not found: " + opts.selector}); return; }
    if (el.tagName.toLowerCase() === "canvas") {
      try { resolve({data_url: el.toDataURL("image/png"),
                      width: el.width, height: el.height, source: "canvas"}); }
      catch (e) { resolve({error: "canvas toDataURL failed: " + String(e)}); }
      return;
    }
    const grab = (img, source) => {
      const w = img.naturalWidth || img.width, h = img.naturalHeight || img.height;
      const c = document.createElement("canvas");
      c.width = w; c.height = h;
      c.getContext("2d").drawImage(img, 0, 0);
      try {
        resolve({data_url: c.toDataURL("image/png"), width: w, height: h, source: source});
      } catch (e) { resolve({error: "canvas tainted: " + String(e)}); }
    };
    if (el.complete !== false && (el.naturalWidth || 0) > 0) {
      try { grab(el, "img-decoded"); return; }
      catch (e) { /* fall through to a reload */ }
    }
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => { try { grab(img, "img-reload"); }
                         catch (e) { resolve({error: "reload draw failed: " + String(e)}); } };
    img.onerror = () => {
      const c = document.createElement("canvas");
      c.width = el.naturalWidth || 100; c.height = el.naturalHeight || 35;
      c.getContext("2d").drawImage(el, 0, 0);
      try { resolve({data_url: c.toDataURL("image/png"), width: c.width, height: c.height,
                      source: "img-cached"}); }
      catch (e) { resolve({error: "no pixel path for " + (el.src || "")}); }
    };
    img.src = (el.currentSrc || el.src || "") + (el.src.indexOf("?") >= 0 ? "&" : "?") + "__t=" + Date.now();
    setTimeout(() => resolve({error: "raw captcha timeout"}), 8000);
  });
}
"""

# ---------------- end captcha helpers ----------------

EXTRACT_TABLES_JS = r"""
(opts) => {
  const sel = opts.selector || '';
  const maxRows = opts.maxRows || 500;
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const root = sel ? document.querySelector(sel) : document;
  if (!root) return { error: `Selector not found: ${sel}`, tables: [] };

  const results = [];

  // 1. Element-UI / AntD split header+body tables
  const splitContainers = root.matches && (root.matches('.el-table,.ant-table,.vxe-table'))
    ? [root]
    : Array.from(root.querySelectorAll('.el-table, .ant-table, .vxe-table'));
  const handledTables = new Set();

  for (const box of splitContainers) {
    const headerTable = box.querySelector('.el-table__header, .ant-table-thead, .vxe-table--header');
    const bodyTable = box.querySelector('.el-table__body, .ant-table-tbody, .vxe-table--body');
    if (!bodyTable) continue;
    box.querySelectorAll('table').forEach(t => handledTables.add(t));

    let headers = [];
    if (headerTable) {
      const hRow = headerTable.querySelector('tr') || headerTable;
      headers = Array.from(hRow.querySelectorAll('th,td')).map(c => clean(c.innerText));
    }
    const trs = Array.from(bodyTable.querySelectorAll('tr')).slice(0, maxRows);
    const rows = [];
    for (const tr of trs) {
      const cells = Array.from(tr.querySelectorAll('td,th')).map(c => clean(c.innerText));
      if (cells.length && cells.some(c => c !== '')) rows.push(cells);
    }
    if (rows.length || headers.length) {
      results.push({
        table_index: results.length,
        kind: box.className.split(/\s+/)[0] || 'framework-table',
        headers,
        row_count: rows.length,
        rows
      });
    }
  }

  // 2. Standard HTML <table>
  const htmlTables = root.tagName === 'TABLE' ? [root] : Array.from(root.querySelectorAll('table'));
  for (const tbl of htmlTables) {
    if (handledTables.has(tbl)) continue;
    const allTrs = Array.from(tbl.querySelectorAll('tr'));
    if (!allTrs.length) continue;

    let headers = [];
    const theadTrs = Array.from(tbl.querySelectorAll('thead tr'));
    let startIdx = 0;
    if (theadTrs.length) {
      headers = Array.from(theadTrs[theadTrs.length - 1].querySelectorAll('th,td')).map(c => clean(c.innerText));
      startIdx = theadTrs.length;
    } else {
      const firstThs = Array.from(allTrs[0].querySelectorAll('th'));
      if (firstThs.length) {
        headers = firstThs.map(c => clean(c.innerText));
        startIdx = 1;
      }
    }

    const rows = [];
    for (let i = startIdx; i < allTrs.length && rows.length < maxRows; i++) {
      const cells = Array.from(allTrs[i].querySelectorAll('td,th')).map(c => clean(c.innerText));
      if (cells.length && cells.some(c => c !== '')) rows.push(cells);
    }
    if (rows.length || headers.length) {
      results.push({
        table_index: results.length,
        kind: 'html-table',
        headers,
        row_count: rows.length,
        rows
      });
    }
  }

  // 3. ARIA role="table" / role="grid"
  const grids = Array.from(root.querySelectorAll('[role="table"],[role="grid"]'));
  for (const g of grids) {
    if (g.querySelector('table')) continue;
    const rowEls = Array.from(g.querySelectorAll('[role="row"]'));
    if (!rowEls.length) continue;
    let headers = [];
    const rows = [];
    for (const r of rowEls) {
      const ch = Array.from(r.querySelectorAll('[role="columnheader"]')).map(c => clean(c.innerText));
      if (ch.length && !headers.length) {
        headers = ch;
        continue;
      }
      const cells = Array.from(r.querySelectorAll('[role="gridcell"],[role="cell"]')).map(c => clean(c.innerText));
      if (cells.length && cells.some(c => c !== '') && rows.length < maxRows) rows.push(cells);
    }
    if (rows.length || headers.length) {
      results.push({
        table_index: results.length,
        kind: 'aria-grid',
        headers,
        row_count: rows.length,
        rows
      });
    }
  }

  return { tables: results };
}
"""


def sanitize_name(raw: str, fallback: str = "default") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip()).strip("._-")
    return cleaned[:48] or fallback


def compress_screenshot(png_bytes: bytes) -> tuple[str, int, int]:
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    w, h = img.size
    if w > MAX_SCREENSHOT_WIDTH:
        ratio = MAX_SCREENSHOT_WIDTH / float(w)
        img = img.resize((MAX_SCREENSHOT_WIDTH, max(1, int(h * ratio))), Image.Resampling.LANCZOS)
        w, h = img.size
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return base64.b64encode(out.getvalue()).decode("ascii"), w, h


class _DataBlob(ctypes.Structure):
    _fields_: ClassVar[list[tuple[str, Any]]] = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_unprotect(blob: bytes) -> bytes:
    """Decrypt CurrentUser Windows DPAPI bytes via crypt32 (no third-party deps)."""
    if sys.platform != "win32":
        raise RuntimeError("DPAPI decryption is only supported on Windows")
    if not blob:
        raise ValueError("DPAPI_EMPTY_BLOB")
    buf = ctypes.create_string_buffer(blob, len(blob))
    in_blob = _DataBlob(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise RuntimeError(f"DPAPI_DECRYPT_FAILED: winerr={ctypes.get_last_error()}")
    try:
        if not out_blob.pbData or out_blob.cbData == 0:
            return b""
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            if out_blob.cbData:
                ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
            kernel32.LocalFree(out_blob.pbData)


def _validate_secret_name(name: str) -> str:
    clean = str(name or "").strip()
    if not _SECRET_NAME_RE.fullmatch(clean):
        raise ValueError("INVALID_SECRET_NAME: name must match ^[a-z0-9][a-z0-9_-]{0,39}$")
    return clean


def _normalize_origin(url: str) -> str | None:
    raw = str(url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\t", "\x00")):
        return None
    try:
        parsed = urlparse(raw)
    except Exception:
        return None
    scheme = (parsed.scheme or "").lower()
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return None
    # Canonicalize IP literals (especially non-canonical IPv6 like [0:0:0:0:0:0:0:1])
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if scheme == "https":
        default_port = 443
    elif scheme == "http" and host in _LOOPBACK_HOSTS:
        default_port = 80
    else:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and (port < 1 or port > 65535):
        return None
    host_fmt = f"[{host}]" if ":" in host else host
    if port is None or port == default_port:
        return f"{scheme}://{host_fmt}"
    return f"{scheme}://{host_fmt}:{port}"


def _safe_secret_file(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return path.resolve().is_relative_to(SECRETS_DIR.resolve())
    except Exception:
        return False


def _load_web_secret(name: str, current_url: str, field: str = "password") -> tuple[str, str]:
    """Return (secret_value, matched_normalized_origin)."""
    clean_name = _validate_secret_name(name)
    clean_field = str(field or "password").strip().lower()
    if clean_field not in ("password", "username"):
        raise ValueError("INVALID_SECRET_FIELD: field must be 'password' or 'username'")
    dpapi_path = SECRETS_DIR / f"web-{clean_name}.dpapi"
    if dpapi_path.is_symlink():
        raise ValueError(f"WEB_CREDENTIAL_UNSAFE_PATH: {clean_name}")
    if not _safe_secret_file(dpapi_path):
        raise ValueError(f"WEB_CREDENTIAL_NOT_ENROLLED: {clean_name}")
    if dpapi_path.stat().st_size > _MAX_SECRET_DPAPI_BYTES:
        raise ValueError(f"WEB_CREDENTIAL_TOO_LARGE: {clean_name}")
    raw_bytes = dpapi_path.read_bytes()
    plain_bytes = _dpapi_unprotect(raw_bytes)
    try:
        data = json.loads(plain_bytes.decode("utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"WEB_CREDENTIAL_CORRUPT: {clean_name}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"WEB_CREDENTIAL_CORRUPT: {clean_name}")

    allowed: set[str] = set()
    primary = _normalize_origin(str(data.get("origin") or ""))
    if primary:
        allowed.add(primary)
    extra = data.get("allowed_origins")
    if isinstance(extra, list):
        for item in extra:
            norm = _normalize_origin(str(item or ""))
            if norm:
                allowed.add(norm)
    if not allowed:
        data.clear()
        raise ValueError(f"WEB_CREDENTIAL_INVALID_ORIGIN: {clean_name}")

    cur_origin = _normalize_origin(current_url)
    if not cur_origin or cur_origin not in allowed:
        data.clear()
        raise ValueError(f"ORIGIN_MISMATCH: current_origin={cur_origin or 'invalid'} not allowed for {clean_name}")

    val = data.get(clean_field)
    data.clear()
    if not isinstance(val, str) or val == "":
        raise ValueError(f"WEB_CREDENTIAL_FIELD_EMPTY: {clean_name}.{clean_field}")
    return val, cur_origin


def _list_web_secrets() -> list[dict[str, Any]]:
    if not SECRETS_DIR.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for meta_path in sorted(SECRETS_DIR.glob("web-*.meta.json")):
        if not _safe_secret_file(meta_path):
            continue
        if meta_path.stat().st_size > _MAX_SECRET_META_BYTES:
            continue
        stem = meta_path.name
        if not stem.startswith("web-") or not stem.endswith(".meta.json"):
            continue
        name = stem[len("web-") : -len(".meta.json")]
        if not _SECRET_NAME_RE.fullmatch(name):
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(meta, dict):
            continue
        dpapi_path = SECRETS_DIR / f"web-{name}.dpapi"
        out.append({
            "name": name,
            "origin": str(meta.get("origin") or ""),
            "allowed_origins": list(meta.get("allowed_origins") or []) if isinstance(meta.get("allowed_origins"), list) else [],
            "username_hint": str(meta.get("username_hint") or ""),
            "updated_at": str(meta.get("updated_at") or ""),
            "has_dpapi": _safe_secret_file(dpapi_path),
        })
    return out


def _strip_url_query(url: str) -> str:
    try:
        sp = urlsplit(str(url or ""))
        return f"{sp.scheme}://{sp.netloc}{sp.path}" if sp.scheme else sp.path
    except Exception:
        return ""


class TrackABrowserManager:
    def __init__(self) -> None:
        self._pw = None
        self._context: BrowserContext | None = None
        self._profile: str = "default"
        self._channel: str = DEFAULT_CHANNEL
        self._active_page: Page | None = None
        self._attached_pages: set[int] = set()
        self._net_seq: int = 0
        self._net_log: deque[dict[str, Any]] = deque(maxlen=MAX_NET_ENTRIES)
        self._downloads: deque[dict[str, Any]] = deque(maxlen=50)
        self._dialogs: deque[dict[str, Any]] = deque(maxlen=20)
        self._should_shutdown = False

    def _is_context_alive(self) -> bool:
        if self._context is None:
            return False
        try:
            _ = self._context.pages
            return True
        except Exception:
            self._context = None
            self._active_page = None
            self._attached_pages.clear()
            return False

    def _attach_page_listeners(self, page: Page) -> None:
        pid = id(page)
        if pid in self._attached_pages:
            return
        self._attached_pages.add(pid)

        def on_response(resp: Response) -> None:
            try:
                status = resp.status
                if status < 200 or status >= 400:
                    return
                url = resp.url
                if not url.startswith(("http://", "https://")):
                    return
                parsed_path = urlparse(url).path.lower()
                if any(parsed_path.endswith(ext) for ext in _SKIP_EXTS):
                    return
                ct = (resp.headers.get("content-type") or "").lower()
                if any(s in ct for s in _STREAM_MIME_HINTS):
                    return
                cd = (resp.headers.get("content-disposition") or "").lower()
                if "attachment" in cd:
                    return
                if status in (204, 205, 304) or (300 <= status < 400):
                    return
                cl_raw = (resp.headers.get("content-length") or "").strip()
                if cl_raw.isascii() and cl_raw.isdigit() and int(cl_raw) > MAX_NET_BODY_BYTES:
                    return
                req = resp.request
                if getattr(req, "method", "").upper() in ("HEAD", "OPTIONS"):
                    return
                rtype = getattr(req, "resource_type", "")
                interesting = (
                    any(h in ct for h in _CAPTURE_MIME_HINTS)
                    or rtype in ("xhr", "fetch")
                )
                if not interesting:
                    return
                if "text/html" in ct and rtype not in ("xhr", "fetch"):
                    return
                is_auth = bool(_AUTH_PATH_RE.search(parsed_path))
                if is_auth:
                    self._net_seq += 1
                    self._net_log.append({
                        "id": self._net_seq,
                        "ts": datetime.now().strftime("%H:%M:%S"),
                        "method": req.method,
                        "url": _strip_url_query(url),
                        "status": status,
                        "resource_type": rtype,
                        "content_type": ct,
                        "size": 0,
                        "preview": "[auth response body omitted]",
                        "body": "",
                    })
                    return
                raw_bytes = resp.body()
                if not raw_bytes or len(raw_bytes) > MAX_NET_BODY_BYTES:
                    return
                body_text = raw_bytes.decode("utf-8", errors="replace")
                self._net_seq += 1
                self._net_log.append({
                    "id": self._net_seq,
                    "ts": datetime.now().strftime("%H:%M:%S"),
                    "method": req.method,
                    "url": url,
                    "status": status,
                    "resource_type": rtype,
                    "content_type": ct,
                    "size": len(raw_bytes),
                    "preview": body_text[:300],
                    "body": body_text,
                })
            except Exception:
                # Response body may be unavailable on redirects/cancelled requests
                pass

        def on_download(dl: Download) -> None:
            try:
                suggested = sanitize_name(dl.suggested_filename or "download.bin", "download.bin")
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                dest = DOWNLOADS_DIR / f"{ts}_{suggested}"
                dl.save_as(str(dest))
                size = dest.stat().st_size if dest.exists() else 0
                self._downloads.append({
                    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "filename": suggested,
                    "path": str(dest),
                    "size": size,
                    "url": dl.url,
                })
            except Exception as exc:
                self._downloads.append({
                    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "filename": dl.suggested_filename or "",
                    "error": str(exc),
                })

        def on_dialog(dialog: Any) -> None:
            dtype = str(getattr(dialog, "type", "") or "").lower()
            action_taken = "accept" if dtype == "beforeunload" else "dismiss"
            try:
                self._dialogs.append({
                    "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "type": dtype,
                    "message": str(getattr(dialog, "message", "") or "")[:200],
                    "url": page.url,
                    "action": action_taken,
                })
            except Exception:
                pass
            try:
                if dtype == "beforeunload":
                    dialog.accept()
                else:
                    dialog.dismiss()
            except Exception as exc:
                _write_stderr_raw(f"[track-a] dialog {action_taken} failed ({dtype}): {exc}\n")

        def on_close(_p: Page) -> None:
            self._attached_pages.discard(pid)
            if self._active_page is page:
                self._active_page = None

        page.on("response", on_response)
        page.on("download", on_download)
        page.on("dialog", on_dialog)
        page.on("close", on_close)

    def ensure_context(self, profile: str | None = None, channel: str | None = None) -> BrowserContext:
        target_profile = sanitize_name(profile, "default") if profile else self._profile
        target_channel = (channel if channel is not None else self._channel).strip()

        if self._is_context_alive():
            if target_profile == self._profile and target_channel == self._channel:
                assert self._context is not None
                return self._context
            # Switching profile or channel: close existing context cleanly to flush cookies
            self.close_context()

        if self._pw is None:
            self._pw = sync_playwright().start()

        user_data_dir = PROFILES_DIR / target_profile
        user_data_dir.mkdir(parents=True, exist_ok=True)
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(user_data_dir),
            "headless": False,
            "no_viewport": True,
            "accept_downloads": True,
            "downloads_path": str(DOWNLOADS_DIR),
        }
        if target_channel:
            launch_kwargs["channel"] = target_channel

        def _find_local_browser_exe() -> str | None:
            for cand in (
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            ):
                if Path(cand).is_file():
                    return cand
            return None

        try:
            ctx = self._pw.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as first_err:
            ctx = None
            last_err: Exception = first_err
            # Fallback 1: try msedge channel if no channel was forced
            if not target_channel:
                try:
                    launch_kwargs["channel"] = "msedge"
                    target_channel = "msedge"
                    ctx = self._pw.chromium.launch_persistent_context(**launch_kwargs)
                except Exception as second_err:
                    last_err = second_err
            # Fallback 2: explicit installed Edge/Chrome executable_path (Playwright channel lookup can miss Program Files (x86))
            if ctx is None:
                local_exe = _find_local_browser_exe()
                if local_exe:
                    exe_kwargs = dict(launch_kwargs)
                    exe_kwargs.pop("channel", None)
                    exe_kwargs["executable_path"] = local_exe
                    ctx = self._pw.chromium.launch_persistent_context(**exe_kwargs)
                else:
                    raise last_err

        ctx.set_default_timeout(30000)
        ctx.set_default_navigation_timeout(30000)
        self._context = ctx
        self._profile = target_profile
        self._channel = target_channel
        self._attached_pages.clear()
        ctx.on("page", self._attach_page_listeners)
        for p in ctx.pages:
            self._attach_page_listeners(p)
        self._active_page = ctx.pages[0] if ctx.pages else ctx.new_page()
        self._attach_page_listeners(self._active_page)
        return ctx

    def get_page(self, tab_index: int | None = None, profile: str | None = None, channel: str | None = None) -> Page:
        ctx = self.ensure_context(profile=profile, channel=channel)
        pages = [p for p in ctx.pages if not p.is_closed()]
        if not pages:
            p = ctx.new_page()
            self._attach_page_listeners(p)
            self._active_page = p
            return p
        if tab_index is not None:
            if 0 <= tab_index < len(pages):
                self._active_page = pages[tab_index]
                try:
                    self._active_page.bring_to_front()
                except Exception:
                    pass
                return self._active_page
            raise ValueError(f"tab_index {tab_index} out of range (0..{len(pages) - 1})")
        if self._active_page is None or self._active_page.is_closed() or self._active_page not in pages:
            self._active_page = pages[-1]
        self._attach_page_listeners(self._active_page)
        return self._active_page

    def close_context(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
            self._context = None
            self._active_page = None
            self._attached_pages.clear()

    def list_tabs(self) -> list[dict[str, Any]]:
        if not self._is_context_alive() or self._context is None:
            return []
        tabs = []
        for idx, p in enumerate(self._context.pages):
            if p.is_closed():
                continue
            try:
                title = p.title()
            except Exception:
                title = ""
            tabs.append({
                "index": idx,
                "active": p is self._active_page,
                "url": p.url,
                "title": title,
            })
        return tabs

    def snapshot(
        self,
        page: Page,
        include_screenshot: bool = True,
        annotate: bool = True,
        max_elements: int = 120,
        max_text_chars: int = 4000,
    ) -> dict[str, Any]:
        snap = page.evaluate(
            SNAPSHOT_JS,
            {
                "maxElements": max_elements,
                "maxTextChars": max_text_chars,
                "annotate": bool(include_screenshot and annotate),
            },
        )
        image_b64 = None
        img_w = img_h = 0
        try:
            if include_screenshot:
                png = page.screenshot(type="png", full_page=False, timeout=15000, animations="disabled")
                image_b64, img_w, img_h = compress_screenshot(png)
        finally:
            if include_screenshot and annotate:
                try:
                    page.evaluate(CLEAR_OVERLAY_JS)
                except Exception:
                    pass

        return {
            "ok": True,
            "profile": self._profile,
            "profile_dir": str(PROFILES_DIR / self._profile),
            "channel": self._channel or "patchright-chromium",
            "tabs": self.list_tabs(),
            "url": snap.get("url", page.url),
            "title": snap.get("title", ""),
            "viewport": snap.get("viewport"),
            "elements": snap.get("elements", []),
            "tables": snap.get("tables", []),
            "text_excerpt": snap.get("text_excerpt", ""),
            "recent_api_count": len(self._net_log),
            "recent_downloads": list(self._downloads)[-5:],
            "recent_dialogs": list(self._dialogs)[-5:],
            "screenshot_jpeg_b64": image_b64,
            "screenshot_size": [img_w, img_h] if image_b64 else None,
        }

    # ---------------- captcha pipeline (agent fills captcha itself) ----------------
    def _captcha_png(self, page: Page, selector: str | None = None, padding: int = 8, scale: int = 3,
                     grayscale: bool = True, threshold: int = 0) -> dict[str, Any]:
        """Locate the captcha image and return an upscaled/thresholded PNG (base64) for the multimodal model."""
        target = selector
        probe: dict[str, Any] = {}
        if not target:
            probe = page.evaluate(CAPTCHA_PROBE_JS, {})
            cands = [c for c in (probe.get("candidate_images") or []) if c.get("score", 0) > 0]
            if cands:
                best = cands[0]
                if best.get("id"):
                    target = "#" + str(best["id"])
                elif best.get("cls") and str(best["cls"]).strip():
                    target = "." + str(best["cls"]).strip().split()[0]
        if not target:
            return {"ok": False, "error": "captcha image not located, pass selector", "probe": probe}

        # Grab the untouched colour image: the solver needs the palette, and every
        # earlier grayscale/upscale step destroys the exact colours it keys on.
        out = page.evaluate(CAPTCHA_RAW_JS, {"selector": target})
        if (out or {}).get("data_url"):
            raw64 = str(out["data_url"]).split(",", 1)[-1]
            out = {"data_url": out["data_url"], "width": out.get("width"),
                   "height": out.get("height"), "source": "raw:" + str(out.get("source"))}
        else:
            out = page.evaluate(CAPTCHA_SOLVE_JS, {
                "selector": target, "padding": padding, "scale": scale,
                "grayscale": bool(grayscale), "threshold": int(threshold),
            })
        if out.get("data_url"):
            data_url = str(out["data_url"])
            b64 = data_url.split(",", 1)[1] if "," in data_url else ""
            saved = None
            try:
                dest = DOWNLOADS_DIR / ("captcha_" + datetime.now().strftime("%H%M%S%f") + ".png")
                dest.write_bytes(base64.b64decode(b64))
                saved = str(dest)
            except Exception:
                saved = None
            clean = None
            if captcha_solver is not None:
                try:
                    clean = captcha_solver.run(base64.b64decode(b64))
                except Exception as exc:
                    clean = {"ok": False, "notes": ["solver failed: %s" % exc]}
            if clean and clean.get("ok"):
                mask_dest = None
                try:
                    mask_dest = DOWNLOADS_DIR / ("captcha_mask_" + datetime.now().strftime("%H%M%S%f") + ".png")
                    mask_dest.write_bytes(base64.b64decode(clean["mask_png_b64"]))
                except Exception:
                    mask_dest = None
                return {
                    "ok": True, "selector": target,
                    "width": clean.get("width"), "height": clean.get("height"),
                    "image_png_b64": clean["mask_png_b64"],
                    "raw_png_b64": b64,
                    "mask_width": clean.get("mask_width"), "mask_height": clean.get("mask_height"),
                    "mask_style": "cleaned glyph mask, black on white",
                    "background": clean.get("background"),
                    "glyph_colours": clean.get("glyph_colours"),
                    "ink_pixels": clean.get("ink_pixels"),
                    "ocr_vote": clean.get("ocr_vote"),
                    "extraction": clean.get("extraction"),
                    "polarity": clean.get("polarity"),
                    "glyph_counts": clean.get("glyph_counts"),
                    "ink_ratio": clean.get("ink_ratio"),
                    "notes": clean.get("notes") or [],
                    "saved_path": str(mask_dest or saved), "raw_saved_path": saved,
                    "probe": probe, "source": out.get("source"),
                }
            return {
                "ok": True, "selector": target, "width": out.get("width"), "height": out.get("height"),
                "image_png_b64": b64, "saved_path": saved, "probe": probe, "source": out.get("source"),
                "notes": ["raw image returned; glyph mask unavailable (%s)" % ((clean or {}).get("notes"))],
            }
        if out.get("fallback_url"):
            try:
                resp = page.request.get(str(out["fallback_url"]), timeout=15000)
                img = Image.open(io.BytesIO(resp.body()))
                img = img.convert("L" if grayscale else "RGB")
                if scale > 1:
                    img = img.resize((img.width * scale, img.height * scale), Image.NEAREST)
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                dest = DOWNLOADS_DIR / ("captcha_" + datetime.now().strftime("%H%M%S%f") + ".png")
                dest.write_bytes(buf.getvalue())
                raw = buf.getvalue()
                clean = None
                if captcha_solver is not None:
                    try:
                        clean = captcha_solver.run(raw)
                    except Exception as exc:
                        clean = {"ok": False, "notes": ["solver failed: %s" % exc]}
                if clean and clean.get("ok"):
                    mask_dest = DOWNLOADS_DIR / ("captcha_mask_" + datetime.now().strftime("%H%M%S%f") + ".png")
                    mask_dest.write_bytes(base64.b64decode(clean["mask_png_b64"]))
                    return {
                        "ok": True, "selector": target,
                        "width": clean.get("width"), "height": clean.get("height"),
                        "image_png_b64": clean["mask_png_b64"],
                        "raw_png_b64": base64.b64encode(raw).decode("ascii"),
                        "mask_width": clean.get("mask_width"), "mask_height": clean.get("mask_height"),
                        "mask_style": "cleaned glyph mask, black on white",
                        "background": clean.get("background"),
                        "glyph_colours": clean.get("glyph_colours"),
                        "ink_pixels": clean.get("ink_pixels"),
                        "ocr_vote": clean.get("ocr_vote"),
                        "extraction": clean.get("extraction"),
                        "polarity": clean.get("polarity"),
                        "glyph_counts": clean.get("glyph_counts"),
                        "ink_ratio": clean.get("ink_ratio"),
                        "notes": clean.get("notes") or [],
                        "saved_path": str(mask_dest), "raw_saved_path": str(dest),
                        "probe": probe, "source": "fetched",
                    }
                return {
                    "ok": True, "selector": target, "width": img.width, "height": img.height,
                    "image_png_b64": base64.b64encode(raw).decode("ascii"),
                    "saved_path": str(dest), "probe": probe, "source": "fetched",
                    "notes": ["raw image returned; glyph mask unavailable"],
                }
            except Exception as exc:
                return {"ok": False, "error": "fetch captcha image failed: %s" % exc,
                        "fallback_url": out.get("fallback_url"), "probe": probe}
        return {"ok": False, "error": out.get("error") or "captcha image unavailable", "probe": probe}

    def _captcha_pick_input(self, page: Page) -> tuple[str | None, dict[str, Any]]:
        probe = page.evaluate(CAPTCHA_PROBE_JS, {})
        cands = probe.get("candidate_inputs") or []
        cand = None
        for c in cands:
            ml = str(c.get("maxlength") or "")
            if c.get("hint") or c.get("label") or (ml.isdigit() and 4 <= int(ml) <= 8):
                cand = c
                break
        if cand is None and cands:
            cand = cands[0]
        if not cand:
            return None, probe
        if cand.get("id"):
            return "#" + str(cand["id"]), probe
        if cand.get("name"):
            return 'input[name="%s"]' % cand["name"], probe
        return None, probe
    def _handle_captcha_inner(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "probe").strip().lower()
        page = self.get_page(tab_index=payload.get("tab_index"), profile=payload.get("profile"))

        if action in ("probe", "detect"):
            probe = page.evaluate(CAPTCHA_PROBE_JS, {})
            probe["ok"] = True
            return probe

        if action in ("image", "solve", "ocr", "grab", "read"):
            return self._captcha_png(
                page,
                selector=payload.get("selector"),
                padding=int(payload.get("padding") or 8),
                scale=int(payload.get("scale") or 3),
                grayscale=bool(payload.get("grayscale", True)),
                threshold=int(payload.get("threshold") or 0),
            )

        if action in ("fill", "submit", "type"):
            code = str(payload.get("code") or payload.get("value") or "").strip()
            if not code:
                return {"ok": False, "error": "fill requires code"}
            selector = payload.get("selector")
            probe: dict[str, Any] = {}
            if not selector and not payload.get("ref"):
                selector, probe = self._captcha_pick_input(page)
                if not selector:
                    return {"ok": False, "error": "captcha input not located, pass selector or ref", "probe": probe}
            loc = self._resolve_locator(page, payload.get("ref"), selector, None)
            loc.scroll_into_view_if_needed(timeout=5000)
            try:
                loc.fill("", timeout=8000)
            except Exception:
                pass
            loc.click(timeout=8000)
            loc.fill(code, timeout=8000)
            submitted = False
            submit_err = None
            if action in ("submit", "type") or payload.get("auto_submit"):
                try:
                    if payload.get("submit_ref") or payload.get("submit_selector"):
                        sloc = self._resolve_locator(page, payload.get("submit_ref"), payload.get("submit_selector"), None)
                    else:
                        sloc = loc
                    sloc.click(timeout=8000)
                    submitted = True
                except Exception as exc:
                    try:
                        loc.press("Enter", timeout=8000)
                        submitted = True
                    except Exception:
                        submit_err = str(exc)
            res = self.snapshot(page, include_screenshot=bool(payload.get("include_screenshot", True)))
            res["ok"] = True
            res["captcha_action"] = action
            res["filled"] = code
            res["selector"] = selector
            res["submitted"] = submitted
            if submit_err:
                res["submit_error"] = submit_err
            return res

        if action in ("sms", "wait_sms", "wait"):
            timeout_ms = max(1000, min(int(payload.get("timeout_ms") or 30000), _MAX_REQUEST_TIMEOUT_MS))
            pattern = payload.get("pattern") or r"\d{4,8}"
            iv = max(200, min(int(payload.get("interval_ms") or 1000), 3000))
            started = time.time()
            deadline = started + max(1.0, timeout_ms / 1000.0)
            last = ""
            sel = payload.get("selector") or ""
            read_js = "(sel) => { const el = sel ? document.querySelector(sel) : document.body; return el ? (el.innerText || \"\") : \"\"; }"
            while time.time() < deadline:
                try:
                    last = str(page.evaluate(read_js, sel))
                except Exception:
                    last = ""
                m = re.search(pattern, last)
                if m:
                    probe = page.evaluate(CAPTCHA_PROBE_JS, {})
                    return {"ok": True, "captcha_action": "sms", "code": m.group(0),
                            "elapsed_ms": int((time.time() - started) * 1000),
                            "candidate_inputs": probe.get("candidate_inputs"),
                            "send_buttons": probe.get("send_buttons")}
                time.sleep(iv / 1000.0)
            probe = page.evaluate(CAPTCHA_PROBE_JS, {})
            return {"ok": False, "captcha_action": "sms",
                    "error": "no SMS code matching %s within %dms" % (pattern, timeout_ms),
                    "text_excerpt": last[:1200], "candidate_inputs": probe.get("candidate_inputs")}

        if action in ("click", "refresh"):
            try:
                if payload.get("selector") or payload.get("ref"):
                    loc = self._resolve_locator(page, payload.get("ref"), payload.get("selector"), None)
                else:
                    loc = page.get_by_text(payload.get("text") or "\u6362\u4e00\u5f20", exact=False).first
                loc.click(timeout=8000)
                time.sleep(float(payload.get("wait_s") or 0.8))
                probe = page.evaluate(CAPTCHA_PROBE_JS, {})
                img = self._captcha_png(page, payload.get("image_selector"))
                return {"ok": True, "captcha_action": "click", "probe": probe, "image": img}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        raise ValueError("Unsupported captcha action: %s" % action)
    # @PROBE_ALWAYS@
    def handle_captcha(self, payload: dict[str, Any]) -> dict[str, Any]:
        probe_only = str(payload.get("action") or "").strip().lower() == "probe"
        if probe_only:
            page = self.get_page(tab_index=payload.get("tab_index"), profile=payload.get("profile"))
            pb = page.evaluate(CAPTCHA_PROBE_JS, {})
            return {
                "ok": True,
                "action": "probe",
                "url": page.url,
                "title": page.title(),
                "probe": {
                    "candidate_inputs": pb.get("candidate_inputs") or [],
                    "candidate_images": pb.get("candidate_images") or [],
                    "send_buttons": pb.get("send_buttons") or [],
                    "page_hint": pb.get("page_hint"),
                    "all_input_count": pb.get("all_input_count"),
                },
            }
        result = self._handle_captcha_inner(payload)
        if isinstance(result, dict) and not result.get("probe") and not result.get("candidate_inputs") and not result.get("candidate_images"):
            try:
                page = self.get_page(tab_index=payload.get("tab_index"), profile=payload.get("profile"))
                pb = page.evaluate(CAPTCHA_PROBE_JS, {})
                pb["ok"] = True
                result["probe"] = {
                    "candidate_inputs": pb.get("candidate_inputs") or [],
                    "candidate_images": pb.get("candidate_images") or [],
                    "send_buttons": pb.get("send_buttons") or [],
                    "page_hint": pb.get("page_hint"),
                    "all_input_count": pb.get("all_input_count"),
                }
            except Exception as exc:
                result["probe_error"] = str(exc)
        return result

    def handle_ocr(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Offline column-projection segmentation: split captcha pixels into per-char PNGs."""
        image_b64 = payload.get("image_b64")
        img = None
        if image_b64:
            img = Image.open(io.BytesIO(base64.b64decode(str(image_b64).split(",")[-1])))
        else:
            page = self.get_page(tab_index=payload.get("tab_index"), profile=payload.get("profile"))
            got = self._captcha_png(page, selector=payload.get("selector"), scale=1)
            if not got.get("ok"):
                return got
            img = Image.open(io.BytesIO(base64.b64decode(got.get("image_png_b64") or "")))
        gray = img.convert("L")
        w, h = gray.size
        px = gray.load()
        ink = []
        for x in range(w):
            c = 0
            for y in range(h):
                if px[x, y] < 160:
                    c += 1
            ink.append(c)
        thr = max(1, int(h * 0.04))
        spans = []
        start = None
        for x in range(w):
            if ink[x] > thr:
                if start is None:
                    start = x
            else:
                if start is not None and x - start >= 3:
                    spans.append((start, x))
                start = None
        if start is not None and w - start >= 3:
            spans.append((start, w))
        spans = spans[:8]
        chars = []
        for idx, (x0, x1) in enumerate(spans):
            box = gray.crop((max(0, x0 - 6), 0, min(w, x1 + 6), h))
            box = box.resize((box.width * 3, box.height * 3), Image.NEAREST)
            buf = io.BytesIO()
            box.save(buf, format="PNG")
            chars.append({"index": idx, "x0": x0, "x1": x1,
                          "png_b64": base64.b64encode(buf.getvalue()).decode("ascii")})
        saved = None
        try:
            buf2 = io.BytesIO()
            gray.resize((w * 3, h * 3), Image.NEAREST).save(buf2, format="PNG")
            dest = DOWNLOADS_DIR / ("ocr_" + datetime.now().strftime("%H%M%S%f") + ".png")
            dest.write_bytes(buf2.getvalue())
            saved = str(dest)
        except Exception:
            saved = None
        return {"ok": True, "action": "segment", "width": w, "height": h, "char_count": len(chars),
                "chars": chars, "saved_path": saved}

    def handle_open(self, payload: dict[str, Any]) -> dict[str, Any]:
        profile = payload.get("profile")
        channel = payload.get("channel")
        url = (payload.get("url") or "").strip()
        new_tab = bool(payload.get("new_tab", False))
        wait_until = payload.get("wait_until") or "domcontentloaded"
        timeout_ms = max(1000, min(int(payload.get("timeout_ms") or 30000), _MAX_REQUEST_TIMEOUT_MS))
        include_screenshot = bool(payload.get("include_screenshot", True))

        ctx = self.ensure_context(profile=profile, channel=channel)
        if new_tab:
            page = ctx.new_page()
            self._attach_page_listeners(page)
            self._active_page = page
        else:
            page = self.get_page(tab_index=payload.get("tab_index"), profile=profile, channel=channel)

        try:
            page.bring_to_front()
        except Exception:
            pass
        if url:
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
                url = "https://" + url
            page.goto(url, wait_until=wait_until, timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=3000)
            except Exception:
                pass
            time.sleep(0.3)

        return self.snapshot(page, include_screenshot=include_screenshot)

    def _resolve_locator(self, page: Page, ref: str | None, selector: str | None, text: str | None):
        if ref:
            clean_ref = ref.strip().lstrip("@")
            return page.locator(f'[data-nuvo-ref="{clean_ref}"]').first
        if selector:
            return page.locator(selector).first
        if text:
            return page.get_by_text(text, exact=False).first
        raise ValueError("Need one of ref (@eN), selector, or text")

    def handle_act(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = (payload.get("action") or "").strip().lower()
        tab_index = payload.get("tab_index")
        ref = payload.get("ref")
        selector = payload.get("selector")
        text = payload.get("text")
        value = payload.get("value")
        key = payload.get("key")
        wait_ms = int(payload.get("wait_ms") or 800)
        include_screenshot = bool(payload.get("include_screenshot", True))

        if action == "list_secrets":
            return {"ok": True, "action": "list_secrets", "secrets": _list_web_secrets()}

        dl_before = len(self._downloads)
        net_before = self._net_seq

        ctx = self.ensure_context(profile=payload.get("profile"))
        if action == "new_tab":
            page = ctx.new_page()
            self._attach_page_listeners(page)
            self._active_page = page
            if value:
                page.goto(str(value), wait_until="domcontentloaded", timeout=30000)
        elif action == "switch_tab":
            page = self.get_page(tab_index=int(tab_index if tab_index is not None else 0))
        elif action == "close_tab":
            page = self.get_page(tab_index=tab_index)
            page.close()
            page = self.get_page()
        else:
            page = self.get_page(tab_index=tab_index)
            try:
                page.bring_to_front()
            except Exception:
                pass
            # Small human-like jitter before action
            time.sleep(random.uniform(0.05, 0.14))

            if action == "click":
                loc = self._resolve_locator(page, ref, selector, text)
                loc.scroll_into_view_if_needed(timeout=5000)
                loc.click(timeout=10000)
            elif action == "dblclick":
                loc = self._resolve_locator(page, ref, selector, text)
                loc.scroll_into_view_if_needed(timeout=5000)
                loc.dblclick(timeout=10000)
            elif action == "hover":
                loc = self._resolve_locator(page, ref, selector, text)
                loc.scroll_into_view_if_needed(timeout=5000)
                loc.hover(timeout=10000)
            elif action == "fill":
                loc = self._resolve_locator(page, ref, selector, text)
                loc.scroll_into_view_if_needed(timeout=5000)
                loc.fill(str(value or ""), timeout=10000)
            elif action == "type":
                loc = self._resolve_locator(page, ref, selector, text)
                loc.scroll_into_view_if_needed(timeout=5000)
                loc.click(timeout=10000)
                loc.press_sequentially(str(value or ""), delay=random.randint(35, 75), timeout=15000)
            elif action == "press":
                k = str(key or value or "Enter")
                if ref or selector or text:
                    loc = self._resolve_locator(page, ref, selector, text)
                    loc.press(k, timeout=10000)
                else:
                    page.keyboard.press(k)
            elif action == "select":
                loc = self._resolve_locator(page, ref, selector, text)
                val = str(value or "")
                try:
                    loc.select_option(label=val, timeout=5000)
                except Exception:
                    loc.select_option(value=val, timeout=5000)
            elif action == "scroll":
                dy = int(payload.get("delta_y") if payload.get("delta_y") is not None else 600)
                dx = int(payload.get("delta_x") or 0)
                page.mouse.wheel(dx, dy)
            elif action == "back":
                page.go_back(wait_until="domcontentloaded", timeout=15000)
            elif action == "reload":
                page.reload(wait_until="domcontentloaded", timeout=20000)
            elif action == "eval":
                expr = payload.get("expression") or value or ""
                if not expr:
                    raise ValueError("eval requires expression")
                result = page.evaluate(expr)
                return {"ok": True, "action": "eval", "result": result, "url": page.url, "title": page.title()}
            elif action == "fill_secret":
                secret_name = _validate_secret_name(str(payload.get("secret_name") or ""))
                secret_field = str(payload.get("secret_field") or "password").strip().lower()
                if secret_field not in ("password", "username"):
                    raise ValueError("INVALID_SECRET_FIELD: field must be 'password' or 'username'")
                raw_auto = payload.get("auto_submit")
                if raw_auto is None:
                    auto_submit = secret_field == "password"
                elif isinstance(raw_auto, str):
                    auto_submit = raw_auto.strip().lower() in ("1", "true", "yes")
                else:
                    auto_submit = bool(raw_auto)
                if secret_field == "password" and not auto_submit and "include_screenshot" not in payload:
                    include_screenshot = False
                loc = self._resolve_locator(page, ref, selector, text)
                loc.scroll_into_view_if_needed(timeout=5000)
                dom_info = loc.evaluate(
                    "el => ({tag: (el.tagName || '').toLowerCase(), "
                    "type: (el.type || '').toLowerCase(), "
                    "attr_type: (el.getAttribute('type') || '').toLowerCase(), "
                    "is_top: window === window.top, "
                    "doc_url: (el.ownerDocument && el.ownerDocument.location ? el.ownerDocument.location.href : '')})"
                )
                if not isinstance(dom_info, dict):
                    raise ValueError("INVALID_TARGET_ELEMENT")
                if not dom_info.get("is_top", False):
                    raise ValueError("IFRAME_SECRET_FILL_FORBIDDEN: target element is not in top-level frame")
                el_tag = str(dom_info.get("tag") or "").lower()
                el_type = str(dom_info.get("type") or "").lower()
                el_attr_type = str(dom_info.get("attr_type") or "").lower()
                if secret_field == "password":
                    if el_tag != "input" or el_type != "password":
                        if el_tag == "input" and el_attr_type == "password":
                            raise ValueError("PASSWORD_INPUT_VISIBLE: target password input is currently visible (type != 'password')")
                        raise ValueError("PASSWORD_INPUT_REQUIRED: target element must be <input type='password'>")
                else:
                    if el_tag != "input" or el_type not in _USERNAME_INPUT_TYPES:
                        raise ValueError("USERNAME_INPUT_REQUIRED: target element must be a text-like <input>")
                doc_url = str(dom_info.get("doc_url") or "")
                secret_val, matched_origin = _load_web_secret(secret_name, page.url, secret_field)
                if doc_url and _normalize_origin(doc_url) != matched_origin:
                    secret_val = ""
                    raise ValueError("ORIGIN_MISMATCH: document origin does not match page origin")
                try:
                    try:
                        atomic_res = loc.evaluate(
                            """(el, args) => {
                                if (window !== window.top) return {ok: false, err: 'IFRAME_SECRET_FILL_FORBIDDEN'};
                                let curOrigin = '';
                                let docOrigin = '';
                                try { curOrigin = new URL(window.location.href).origin; } catch (e) {}
                                try {
                                  const dh = el.ownerDocument && el.ownerDocument.location ? el.ownerDocument.location.href : '';
                                  docOrigin = dh ? new URL(dh).origin : curOrigin;
                                } catch (e) {}
                                if (curOrigin !== args.expected_origin || docOrigin !== args.expected_origin) {
                                  return {ok: false, err: 'ORIGIN_MISMATCH'};
                                }
                                const tag = (el.tagName || '').toLowerCase();
                                const rtype = (el.type || '').toLowerCase();
                                if (tag !== 'input') {
                                  return {ok: false, err: args.field === 'password' ? 'PASSWORD_INPUT_REQUIRED' : 'USERNAME_INPUT_REQUIRED'};
                                }
                                if (args.field === 'password') {
                                  if (rtype !== 'password') {
                                    const at = (el.getAttribute('type') || '').toLowerCase();
                                    return {ok: false, err: at === 'password' ? 'PASSWORD_INPUT_VISIBLE' : 'PASSWORD_INPUT_REQUIRED'};
                                  }
                                } else if (!args.username_types.includes(rtype)) {
                                  return {ok: false, err: 'USERNAME_INPUT_REQUIRED'};
                                }
                                const proto = window.HTMLInputElement && window.HTMLInputElement.prototype;
                                const setter = proto ? Object.getOwnPropertyDescriptor(proto, 'value')?.set : null;
                                el.focus();
                                if (setter) setter.call(el, args.val); else el.value = args.val;
                                el.dispatchEvent(new Event('input', {bubbles: true}));
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                                return {ok: true};
                            }""",
                            {
                                "expected_origin": matched_origin,
                                "field": secret_field,
                                "username_types": sorted(_USERNAME_INPUT_TYPES),
                                "val": secret_val,
                            },
                        )
                    except Exception as exc:
                        raise RuntimeError(f"FILL_SECRET_FAILED: {type(exc).__name__}") from None
                finally:
                    secret_val = ""
                if not isinstance(atomic_res, dict) or not atomic_res.get("ok"):
                    err_code = str((atomic_res or {}).get("err") or "FILL_SECRET_REJECTED")
                    raise ValueError(err_code)
                if auto_submit:
                    sub_ref = payload.get("submit_ref")
                    sub_sel = payload.get("submit_selector")
                    sub_txt = payload.get("submit_text")
                    if sub_ref or sub_sel or sub_txt:
                        sub_loc = self._resolve_locator(page, sub_ref, sub_sel, sub_txt)
                        sub_loc.scroll_into_view_if_needed(timeout=5000)
                        sub_loc.click(timeout=10000)
                    else:
                        loc.press("Enter", timeout=10000)
            elif action == "wait":
                time.sleep(max(0.1, min(wait_ms / 1000.0, 30.0)))
            else:
                raise ValueError(f"Unsupported action: {action}")

        if action != "wait":
            try:
                page.wait_for_load_state("networkidle", timeout=min(max(wait_ms, 500), 5000))
            except Exception:
                pass
            time.sleep(min(max(wait_ms, 200), 3000) / 1000.0)

        # If a click opened a new popup tab, switch active page to newest open tab
        pages = [p for p in ctx.pages if not p.is_closed()]
        if pages and pages[-1] is not page and action in ("click", "press", "fill_secret"):
            self._attach_page_listeners(pages[-1])
            self._active_page = pages[-1]
            page = pages[-1]

        res = self.snapshot(page, include_screenshot=include_screenshot)
        res["action"] = action
        if action == "fill_secret":
            res["secret_name"] = secret_name
            res["secret_field"] = secret_field
        res["new_api_responses"] = [
            {
                "id": e["id"],
                "method": e["method"],
                "url": _strip_url_query(e["url"]) if action == "fill_secret" else e["url"],
                "status": e["status"],
                "size": e["size"],
            }
            for e in self._net_log
            if e["id"] > net_before
        ]
        res["new_downloads"] = list(self._downloads)[dl_before:]
        return res

    def handle_extract(self, payload: dict[str, Any]) -> dict[str, Any]:
        mode = (payload.get("mode") or "tables").strip().lower()
        selector = payload.get("selector") or ""
        max_rows = int(payload.get("max_rows") or 500)
        save_to_file = (payload.get("save_to_file") or "").strip()
        page = self.get_page(tab_index=payload.get("tab_index"), profile=payload.get("profile"))

        if mode == "tables":
            out = page.evaluate(EXTRACT_TABLES_JS, {"selector": selector, "maxRows": max_rows})
            tables = out.get("tables", [])
            saved_path = None
            if save_to_file and tables:
                fname = sanitize_name(save_to_file, "extracted_table.csv")
                if not fname.lower().endswith((".csv", ".json")):
                    fname += ".csv"
                dest = DOWNLOADS_DIR / fname
                if fname.lower().endswith(".json"):
                    dest.write_text(json.dumps(tables, ensure_ascii=False, indent=2), encoding="utf-8")
                else:
                    # Write first (or largest) table to UTF-8-SIG CSV for Windows Excel compatibility
                    best = max(tables, key=lambda t: len(t.get("rows", [])))
                    with dest.open("w", encoding="utf-8-sig", newline="") as f:
                        w = csv.writer(f)
                        if best.get("headers"):
                            w.writerow(best["headers"])
                        for row in best.get("rows", []):
                            w.writerow(row)
                saved_path = str(dest)
            return {
                "ok": True,
                "mode": "tables",
                "url": page.url,
                "title": page.title(),
                "table_count": len(tables),
                "tables": tables,
                "saved_path": saved_path,
                "error": out.get("error"),
            }

        if mode == "text":
            txt = page.evaluate(
                "(sel) => { const el = sel ? document.querySelector(sel) : document.body; return el ? (el.innerText || '') : ''; }",
                selector,
            )
            saved_path = None
            if save_to_file:
                fname = sanitize_name(save_to_file, "page_text.txt")
                dest = DOWNLOADS_DIR / fname
                dest.write_text(str(txt), encoding="utf-8")
                saved_path = str(dest)
            return {
                "ok": True,
                "mode": "text",
                "url": page.url,
                "length": len(str(txt)),
                "text": str(txt)[:30000],
                "saved_path": saved_path,
            }

        if mode == "links":
            links = page.evaluate(
                """(sel) => {
                  const root = sel ? document.querySelector(sel) : document;
                  if (!root) return [];
                  return Array.from(root.querySelectorAll('a[href]')).slice(0, 200).map(a => ({
                    text: (a.innerText || a.getAttribute('title') || '').replace(/\\s+/g, ' ').trim().slice(0, 100),
                    href: a.href
                  })).filter(x => x.text || x.href);
                }""",
                selector,
            )
            return {"ok": True, "mode": "links", "url": page.url, "count": len(links), "links": links}

        if mode == "eval":
            js = (payload.get("js") or "").strip()
            if not js:
                raise ValueError("mode='eval' requires js expression")
            js_args = payload.get("args")
            if js_args is not None and not isinstance(js_args, (dict, list, str, int, float, bool)):
                raise ValueError("args must be JSON-serializable (object/array/string/number/bool)")
            # page.evaluate 只接受「一个表达式并接收一个实参」：
            # 传函数源码时 Playwright 会把它当表达式求值再以 args 调用，
            # 裸写 (async(A)=>{...})(args) 会 ReferenceError: args is not defined。
            # 页面内自己触发导航（点翻页 / form submit）会销毁执行上下文，
            # 这是脚本正常行为，不应当当成 500。改成等待新页面安静后返回可继续的信号。
            try:
                result = page.evaluate(js, js_args)
            except Exception as exc:
                if "Execution context was destroyed" not in str(exc) and "navigation" not in str(exc).lower():
                    raise
                try:
                    page.wait_for_load_state("load", timeout=20000)
                except Exception:
                    pass
                try:
                    page.wait_for_function("() => document.readyState === 'complete'", timeout=20000)
                except Exception:
                    pass
                result = {
                    "__page_navigated__": True,
                    "reason": "execution context destroyed by in-page navigation",
                    "url": page.url,
                    "title": page.title(),
                }
            saved_path = None
            if save_to_file:
                fname = sanitize_name(save_to_file, "eval_result.json")
                if not fname.lower().endswith((".json", ".txt")):
                    fname += ".json"
                dest = DOWNLOADS_DIR / fname
                dest.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                saved_path = str(dest)
            return {"ok": True, "mode": "eval", "url": page.url, "result": result, "saved_path": saved_path}

        raise ValueError(f"Unsupported extract mode: {mode}")

    def handle_network(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = (payload.get("action") or "list").strip().lower()
        url_contains = (payload.get("url_contains") or "").strip().lower()
        limit = int(payload.get("limit") or 30)

        if action == "clear":
            self._net_log.clear()
            return {"ok": True, "cleared": True}

        if action == "downloads":
            files = []
            if DOWNLOADS_DIR.exists():
                for p in sorted(DOWNLOADS_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)[:30]:
                    if p.is_file():
                        files.append({
                            "name": p.name,
                            "path": str(p),
                            "size": p.stat().st_size,
                            "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                        })
            return {
                "ok": True,
                "downloads_dir": str(DOWNLOADS_DIR),
                "session_downloads": list(self._downloads),
                "recent_files": files,
            }

        if action == "list":
            items = list(self._net_log)
            if url_contains:
                items = [e for e in items if url_contains in e["url"].lower()]
            items = items[-limit:]
            return {
                "ok": True,
                "count": len(items),
                "responses": [
                    {
                        "id": e["id"],
                        "ts": e["ts"],
                        "method": e["method"],
                        "url": e["url"],
                        "status": e["status"],
                        "content_type": e["content_type"],
                        "size": e["size"],
                        "preview": e["preview"],
                    }
                    for e in items
                ],
            }

        if action == "get":
            target_id = payload.get("id")
            match = None
            if target_id is not None:
                for e in self._net_log:
                    if e["id"] == int(target_id):
                        match = e
                        break
            elif url_contains:
                for e in reversed(self._net_log):
                    if url_contains in e["url"].lower():
                        match = e
                        break
            if not match:
                return {"ok": False, "error": f"No captured response matched id={target_id} url_contains={url_contains!r}"}

            saved_path = None
            save_to_file = (payload.get("save_to_file") or "").strip()
            if save_to_file:
                fname = sanitize_name(save_to_file, f"api_{match['id']}.json")
                dest = DOWNLOADS_DIR / fname
                dest.write_text(match["body"], encoding="utf-8")
                saved_path = str(dest)

            return {
                "ok": True,
                "id": match["id"],
                "ts": match["ts"],
                "method": match["method"],
                "url": match["url"],
                "status": match["status"],
                "content_type": match["content_type"],
                "size": match["size"],
                "body": match["body"][:30000],
                "truncated": len(match["body"]) > 30000,
                "saved_path": saved_path,
            }

        raise ValueError(f"Unsupported network action: {action}")

    def handle_close(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.close_context()
        if payload.get("shutdown"):
            self._should_shutdown = True
        return {"ok": True, "closed": True, "shutdown": self._should_shutdown}


MANAGER = TrackABrowserManager()


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, format: str, *args: Any) -> None:
        # Keep daemon quiet unless errors occur
        pass

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _allowed_hosts(self) -> set[str]:
        return {
            "127.0.0.1",
            "localhost",
            "::1",
            f"127.0.0.1:{PORT}",
            f"localhost:{PORT}",
            f"[::1]:{PORT}",
        }

    def _validate_local_request(self, *, require_json: bool) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host or host not in self._allowed_hosts():
            self._send_json(403, {"ok": False, "error": "FORBIDDEN_HOST"})
            return False
        if self.headers.get("Origin"):
            self._send_json(403, {"ok": False, "error": "FORBIDDEN_ORIGIN"})
            return False
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("none", "same-origin"):
            self._send_json(403, {"ok": False, "error": "FORBIDDEN_FETCH_SITE"})
            return False
        if require_json:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(415, {"ok": False, "error": "UNSUPPORTED_MEDIA_TYPE"})
                return False
        return True

    def _read_json(self) -> dict[str, Any]:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("INVALID_CONTENT_LENGTH") from exc
        if length < 0:
            raise ValueError("INVALID_CONTENT_LENGTH")
        if length > _MAX_REQUEST_BODY_BYTES:
            raise OverflowError("PAYLOAD_TOO_LARGE")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("INVALID_JSON_OBJECT")
        return parsed

    def do_GET(self) -> None:
        if not self._validate_local_request(require_json=False):
            return
        if self.path == "/health":
            _set_inflight("/health", timeout_sec=30.0)
            try:
                self._send_json(200, {
                    "ok": True,
                    "pid": os.getpid(),
                    "profile": MANAGER._profile,
                    "channel": MANAGER._channel or "patchright-chromium",
                    "browser_alive": MANAGER._is_context_alive(),
                    "tabs": MANAGER.list_tabs(),
                    "downloads_dir": str(DOWNLOADS_DIR),
                    "profiles_dir": str(PROFILES_DIR),
                    "eval_args": EVAL_ARGS_SUPPORTED,
                    "web_secrets_supported": WEB_SECRETS_SUPPORTED,
                })
            finally:
                _set_inflight(None)
            return
        if self.path == "/secrets":
            try:
                self._send_json(200, {"ok": True, "secrets": _list_web_secrets()})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"LIST_SECRETS_FAILED: {type(exc).__name__}"})
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if not self._validate_local_request(require_json=True):
            return
        _set_inflight(self.path)
        payload: dict[str, Any] = {}
        try:
            payload = self._read_json()
            if self.path == "/open":
                res = MANAGER.handle_open(payload)
            elif self.path == "/snapshot":
                page = MANAGER.get_page(tab_index=payload.get("tab_index"), profile=payload.get("profile"))
                res = MANAGER.snapshot(
                    page,
                    include_screenshot=bool(payload.get("include_screenshot", True)),
                    annotate=bool(payload.get("annotate", True)),
                    max_elements=int(payload.get("max_elements") or 120),
                    max_text_chars=int(payload.get("max_text_chars") or 4000),
                )
            elif self.path == "/act":
                res = MANAGER.handle_act(payload)
            elif self.path == "/extract":
                res = MANAGER.handle_extract(payload)
            elif self.path == "/network":
                res = MANAGER.handle_network(payload)
            elif self.path == "/captcha":
                res = MANAGER.handle_captcha(payload)
            elif self.path == "/ocr":
                res = MANAGER.handle_ocr(payload)
            elif self.path == "/close":
                res = MANAGER.handle_close(payload)
            else:
                self._send_json(404, {"ok": False, "error": f"unknown path: {self.path}"})
                return
            self._send_json(200, res)
        except OverflowError as exc:
            self._send_json(413, {"ok": False, "error": str(exc)})
        except Exception as exc:
            act_name = str(payload.get("action") or "").strip().lower() if isinstance(payload, dict) else ""
            is_fill_secret = self.path == "/act" and act_name == "fill_secret"
            if is_fill_secret:
                self._send_json(500, {"ok": False, "error": str(exc) if re.match(r"^[A-Z0-9_]+(?::|$)", str(exc)) else f"FILL_SECRET_FAILED: {type(exc).__name__}"})
            else:
                self._send_json(500, {
                    "ok": False,
                    "error": str(exc),
                    "traceback": traceback.format_exc(limit=4),
                })
        finally:
            _set_inflight(None)


def main() -> None:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    server = _TrackAHTTPServer((HOST, PORT), Handler)
    STATE_FILE.write_text(
        json.dumps({"pid": os.getpid(), "host": HOST, "port": PORT, "started_at": datetime.now().isoformat()}, indent=2),
        encoding="utf-8",
    )
    _start_watchdog(WATCHDOG_SEC)

    def _sig(_signum, _frame):
        MANAGER._should_shutdown = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    try:
        while not MANAGER._should_shutdown:
            server.handle_request()
    finally:
        MANAGER.close_context()
        if MANAGER._pw is not None:
            try:
                MANAGER._pw.stop()
            except Exception:
                pass
        server.server_close()


if __name__ == "__main__":
    main()
