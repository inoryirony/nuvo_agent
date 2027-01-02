#!/usr/bin/env python3
"""Pure-stdlib Pulsar `kind: exec` adapter for local `audio_transcribe`.

Migrated from `extensions/audio_transcribe_tool.ts`:
- Posts audio path and options to local Qwen3-ASR endpoint (default
  `http://127.0.0.1:8826/api/local/transcribe`, overridable via `PULSAR_LOCAL_ASR_URL`).
- Fail-closed authorization using gateway-trusted `caller`:
  - Owner (`caller["principal"] == "owner"` / `speaker_role == "owner"` / `is_owner is True`)
    attaches `X-Local-Transcribe-Key` from env/caller.
  - Non-owner callers must present identity/scope token and are strictly confined to
    `caller["lane_dir"]` using `os.path.realpath` to prevent traversal and symlink escape.
- Never leaks ASR tokens or keys in logs, errors, or returned payloads.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

try:
    from adapters._two_phase import AdapterError, run_exec_cli
except ImportError:  # pragma: no cover - standalone `--no-pulsar` fallback

    class AdapterError(Exception):  # type: ignore[no-redef]
        """Minimal standalone AdapterError when Pulsar preview_token helper is absent."""

        def __init__(self, code: str, message: str, *, details: Any = None) -> None:
            super().__init__(message)
            self.code = code
            self.message = message
            self.details = details

    def run_exec_cli(  # type: ignore[no-redef]
        describe_fn: Any,
        handle_fn: Any,
        *,
        error_cls: tuple[type[BaseException], ...] = (AdapterError,),
    ) -> int:
        if len(sys.argv) >= 2 and sys.argv[1] == "--describe":
            print(json.dumps(describe_fn(), ensure_ascii=False))
            return 0
        raw = sys.stdin.read()
        try:
            req = json.loads(raw) if raw.strip() else {}
            res = handle_fn(req)
        except error_cls as exc:
            code = getattr(exc, "code", "ADAPTER_ERROR")
            print(json.dumps({"ok": False, "error": code, "message": str(exc)}, ensure_ascii=False))
            return 0
        print(json.dumps(res, ensure_ascii=False))
        return 0


SERVICE_NAME = "audio_transcribe"
LOCK_NAME = "audio_transcribe"
DEFAULT_ASR_URL = "http://127.0.0.1:8826/api/local/transcribe"
DEFAULT_SCOPE_TTL_SEC = 120
SIGNING_KEY_FILENAME = ".meeting_signing_key"
TIMEOUT_SEC = 125.0
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_FILE_TOO_LARGE_HINT = (
    "该音频超过单聊快速转写上限（25MB），请引导同事打开会议助手网页端上传（支持最大 500MB 长录音并自动生成会议纪要），不要反复重试 audio_transcribe。"
)
_STRIP_PREFIXES: tuple[str, ...] = ("mcp__audio_transcribe__",)


def _try_import_web_ingest() -> Any | None:
    try:
        from packages.meeting import web_ingest  # type: ignore[import-not-found]
    except ImportError:
        return None
    return web_ingest


def _load_meeting_signing_key() -> str:
    """Read-only load of the shared `:8826` meeting signing key.

    Order:
    1. `PULSAR_MEETING_SIGNING_KEY` environment variable (non-empty).
    2. `<PULSAR_MEETING_STATE_DIR>/.meeting_signing_key` read-only.

    Never creates or mutates `.meeting_signing_key`; fails closed with
    `CONFIG_ERROR` when absent or empty so we can never silently mint an
    unmatched key that `:8826` would reject.
    """
    explicit = str(os.environ.get("PULSAR_MEETING_SIGNING_KEY") or "").strip()
    if explicit:
        return explicit

    state_dir_raw = str(os.environ.get("PULSAR_MEETING_STATE_DIR") or "").strip()
    if not state_dir_raw:
        raise AdapterError(
            "CONFIG_ERROR",
            "Missing PULSAR_MEETING_SIGNING_KEY and PULSAR_MEETING_STATE_DIR for local ASR authentication.",
        )

    key_path = Path(state_dir_raw) / SIGNING_KEY_FILENAME
    if not key_path.is_file():
        raise AdapterError(
            "CONFIG_ERROR",
            f"Meeting signing key file not found at {key_path}; "
            "ensure meeting ingest (:8826) is initialized or set PULSAR_MEETING_SIGNING_KEY.",
        )
    try:
        key = key_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise AdapterError(
            "CONFIG_ERROR",
            f"Failed to read meeting signing key file {key_path}: {exc}",
        ) from exc
    if not key:
        raise AdapterError(
            "CONFIG_ERROR",
            f"Meeting signing key file is empty: {key_path}",
        )
    return key


def _derive_local_transcribe_key_stdlib(signing_key: str) -> str:
    key = str(signing_key or "").strip()
    if not key:
        raise AdapterError("CONFIG_ERROR", "Meeting signing key must be non-empty.")
    return hmac.new(key.encode("utf-8"), b"local-transcribe", hashlib.sha256).hexdigest()


def _derive_local_transcribe_key(signing_key: str) -> str:
    web_ingest = _try_import_web_ingest()
    if web_ingest is not None and hasattr(web_ingest, "local_transcribe_key_for"):
        return str(web_ingest.local_transcribe_key_for(signing_key))
    return _derive_local_transcribe_key_stdlib(signing_key)


def _mint_scope_token_stdlib(
    signing_key: str,
    *,
    lane_dir: str,
    caller_id: str,
    ttl_sec: int = DEFAULT_SCOPE_TTL_SEC,
) -> str:
    key = str(signing_key or "").strip()
    lane_s = str(lane_dir or "").strip()
    caller_s = str(caller_id or "").strip()
    if not key or not lane_s or not caller_s:
        raise AdapterError("CONFIG_ERROR", "Invalid inputs for local ASR scope token.")
    exp_ms = int(time.time() * 1000) + max(60, int(ttl_sec)) * 1000
    payload = json.dumps(
        {"lane_dir": lane_s, "caller_id": caller_s, "exp_ms": exp_ms},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    sig = hmac.new(
        key.encode("utf-8"),
        f"local-asr-scope:{payload_b64}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload_b64}.{sig}"


def _mint_scope_token(
    signing_key: str,
    *,
    lane_dir: str,
    caller_id: str,
    ttl_sec: int = DEFAULT_SCOPE_TTL_SEC,
) -> str:
    web_ingest = _try_import_web_ingest()
    if web_ingest is not None and hasattr(web_ingest, "mint_local_asr_scope_token"):
        return str(
            web_ingest.mint_local_asr_scope_token(
                signing_key,
                lane_dir=lane_dir,
                caller_id=caller_id,
                ttl_sec=ttl_sec,
            )
        )
    return _mint_scope_token_stdlib(
        signing_key,
        lane_dir=lane_dir,
        caller_id=caller_id,
        ttl_sec=ttl_sec,
    )


def _strip_service_prefix(raw: Any) -> str:
    name = str(raw or "").strip()
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _is_owner(caller: Mapping[str, Any]) -> bool:
    principal = str(caller.get("principal") or "").strip().lower()
    role = str(caller.get("speaker_role") or "").strip().lower()
    raw_roles = caller.get("roles")
    roles = (
        {str(r).strip().lower() for r in raw_roles}
        if isinstance(raw_roles, (list, tuple, set, frozenset))
        else set()
    )
    return (
        principal == "owner"
        or role == "owner"
        or "owner" in roles
        or caller.get("is_owner") is True
    )


def _resolve_asr_url() -> str:
    url = str(os.environ.get("PULSAR_LOCAL_ASR_URL") or DEFAULT_ASR_URL).strip() or DEFAULT_ASR_URL
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise AdapterError("CONFIG_ERROR", f"Invalid PULSAR_LOCAL_ASR_URL: {parsed.scheme or '(empty)'}")
    return url


def _resolve_asr_key(caller: Mapping[str, Any]) -> str:
    for env_key in ("PULSAR_LOCAL_ASR_KEY", "LOCAL_ASR_KEY"):
        val = str(os.environ.get(env_key) or "").strip()
        if val:
            return val
    return str(caller.get("local_asr_key") or "").strip()


def _resolve_asr_token(caller: Mapping[str, Any]) -> str:
    for env_key in ("PULSAR_LOCAL_ASR_TOKEN", "LOCAL_ASR_TOKEN"):
        val = str(os.environ.get(env_key) or "").strip()
        if val:
            return val
    return str(caller.get("local_asr_token") or "").strip()


def _redact_secrets(text: str, secrets: tuple[str, ...]) -> str:
    out = str(text or "")
    for sec in secrets:
        if sec:
            out = out.replace(sec, "<redacted>")
    return out


def _assert_inside_lane_dir(audio_path: str, lane_dir: str) -> str:
    if not lane_dir:
        raise AdapterError("MISSING_LANE_DIR", "非 owner 调用缺少 lane_dir，拒绝读取音频文件。")
    lane_root = Path(os.path.realpath(lane_dir))
    real_audio = Path(os.path.realpath(audio_path))
    try:
        inside = real_audio.is_relative_to(lane_root) and real_audio != lane_root
    except ValueError:
        inside = False
    if not inside:
        raise AdapterError("FORBIDDEN_PATH", "非 owner 仅允许转写本人会话目录（lane_dir）内的音频文件。")
    return str(real_audio)


def _read_bounded_text(resp: Any) -> str:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_RESPONSE_BYTES:
            raise AdapterError("RESPONSE_TOO_LARGE", "ASR service response exceeded size limit.")
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def describe_tools() -> dict[str, Any]:
    """Return tool schema matching `extensions/audio_transcribe_tool.ts`."""
    return {
        "tools": [
            {
                "name": "audio_transcribe",
                "lock": LOCK_NAME,
                "description": (
                    "把钉钉语音原音频（ogg/opus/amr/wav/mp3/m4a）交给本机 Qwen3-ASR 0.6B（含厂内热词）重新转写成准确文字。"
                    "当钉钉自带语音识别结果有错词、为空、或包含英文/泰语等非普通话时调用。"
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["path"],
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "消息附件里 [audio] 后面的原音频本地绝对路径",
                        },
                        "language": {
                            "type": "string",
                            "description": (
                                "可选语言提示：留空默认中文（带厂内热词）；非普通话传 'auto' 或具体语言如 'en'、'th'、'ja'、'ko'（不加中文热词）。"
                            ),
                        },
                        "hotwords": {
                            "type": ["string", "boolean"],
                            "description": "可选额外热词（逗号或换行分隔）；传 false 可关闭厂内热词表。",
                        },
                    },
                },
            }
        ]
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    """Dispatch `audio_transcribe` with strict non-owner `lane_dir` enforcement."""
    if not isinstance(req, dict):
        raise AdapterError("INVALID_REQUEST", "Request payload must be a JSON object.")
    tool_name = _strip_service_prefix(req.get("action") or req.get("tool"))
    if tool_name and tool_name != "audio_transcribe":
        raise AdapterError("UNKNOWN_ACTION", f"Unsupported audio_transcribe tool {tool_name!r}")

    raw_caller = req.get("caller")
    caller: Mapping[str, Any] = raw_caller if isinstance(raw_caller, Mapping) else {}
    args = req.get("arguments")
    params = dict(args) if isinstance(args, dict) else {}

    audio_path = str(params.get("path") or "").strip()
    if not audio_path:
        return {"ok": False, "error": "missing_path"}

    url = _resolve_asr_url()
    owner = _is_owner(caller)
    asr_key = _resolve_asr_key(caller)
    asr_token = _resolve_asr_token(caller)
    secrets = (asr_key, asr_token)

    body: dict[str, Any] = {"path": audio_path}
    language = params.get("language")
    if isinstance(language, str) and language.strip():
        body["language"] = language.strip()
    hotwords = params.get("hotwords")
    if hotwords is False:
        body["hotwords"] = False
    elif isinstance(hotwords, str):
        body["hotwords"] = hotwords

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if owner:
        if asr_key:
            headers["X-Local-Transcribe-Key"] = asr_key
        else:
            signing_key = _load_meeting_signing_key()
            derived_key = _derive_local_transcribe_key(signing_key)
            headers["X-Local-Transcribe-Key"] = derived_key
            secrets = (*secrets, signing_key, derived_key)
    else:
        contact_id = str(caller.get("conversation_id") or caller.get("contact_id") or caller.get("speaker_id") or "").strip()
        channel = str(caller.get("channel") or "").strip()
        principal = str(caller.get("principal") or "").strip()
        lane_dir = str(caller.get("lane_dir") or "").strip()
        if not contact_id and not asr_token and not lane_dir:
            return {"ok": False, "error": "missing_caller_context"}
        safe_path = _assert_inside_lane_dir(audio_path, lane_dir)
        real_lane_dir = os.path.realpath(lane_dir)
        body["path"] = safe_path
        body["lane_dir"] = real_lane_dir
        caller_id = (
            (f"{channel}:{contact_id}" if (channel and ":" not in contact_id) else contact_id)
            if contact_id
            else principal
        )
        if caller_id:
            body["caller_id"] = caller_id
        if asr_token:
            headers["X-Local-Transcribe-Scope"] = asr_token
        else:
            if not caller_id:
                return {"ok": False, "error": "missing_caller_context"}
            signing_key = _load_meeting_signing_key()
            scope_token = _mint_scope_token(
                signing_key,
                lane_dir=real_lane_dir,
                caller_id=caller_id,
                ttl_sec=DEFAULT_SCOPE_TTL_SEC,
            )
            headers["X-Local-Transcribe-Scope"] = scope_token
            secrets = (*secrets, signing_key, scope_token)

    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    http_req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    status = 200
    raw_text = ""
    try:
        with opener.open(http_req, timeout=TIMEOUT_SEC) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            raw_text = _read_bounded_text(resp)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            raw_text = exc.read(4096).decode("utf-8", errors="replace")
        except (OSError, ValueError):
            raw_text = ""
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        safe_err = _redact_secrets(f"{type(exc).__name__}: {exc}", secrets)[:300]
        return {
            "ok": False,
            "error": f"local_asr_unreachable: {safe_err}",
            "hint": "本机 8826 语音服务可能正在重启，请稍后重试或暂以钉钉识别文字为准。",
        }

    safe_raw = _redact_secrets(raw_text, secrets)
    try:
        parsed = json.loads(safe_raw)
        if not isinstance(parsed, dict):
            parsed = {"ok": False, "status": status, "error": safe_raw[:300]}
    except ValueError:
        parsed = {"ok": False, "status": status, "error": safe_raw[:300]}

    if status == 413 or parsed.get("error") == "file_too_large":
        parsed["hint"] = _FILE_TOO_LARGE_HINT
    return parsed


def main() -> int:
    return run_exec_cli(describe_tools, handle_request, error_cls=(AdapterError,))


if __name__ == "__main__":
    raise SystemExit(main())
