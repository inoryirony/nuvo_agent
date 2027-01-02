"""NuVo sandbox & production acceptance suite (S01-S14, SB01-SB04, LR01-LR06, PF01-PF07).

Modes:
- ``offline``: pure local unit/contract/static regressions using temp dirs (zero network, zero secrets, zero prod writes).
- ``sandbox``: spins up an isolated temp ``tool-gateway`` on a free localhost port with a strict minimal env allowlist and temp empty dirs for all prod paths, verifying real HTTP MCP deferral, RO denial reason, and zero sentinel secret leaks.
- ``live-ro``: read-only checks against running NuVo production services (``8700/8824/8826/8860/8891/18924``), live ``tool-gateway.json`` topology & ``tools/list`` budget, strict ``GROUP_NOT_FOUND_OR_LOCKED`` RO isolation, representative read-only calls, and ``check_prod_drift.py``.
- ``preflight``: non-intrusive pre-release isolated verification gate (``PF01``-``PF07``) checking dual-repo cleanliness + drift allowlist, QMS Python ``pytds`` read-only smoke (with ``[ALERT:QMS_PS1_FALLBACK]`` redline), ERP ``newnuvo`` read-only smoke via canonical ``_erp_pipe``, isolated 4/4 sandbox gateway, ``check_watched_tasks.py --dry-run``, zero-pollution snapshot of ``pilot_dir``, and ``pi_extension_smoke`` (live ``:8891`` tool-collision + ``pi --mode rpc --no-session --offline`` load smoke).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PILOT_DIR = Path(r"D:\work\erp-pilot")
DEFAULT_SANDBOX_DIR = (
    Path(r"D:\work\erp-pilot-sandbox")
    if os.name == "nt"
    else Path(tempfile.gettempdir()) / "nuvo-erp-pilot-sandbox"
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
DEFAULT_QMS_MAX_MS = 2000
DEFAULT_ERP_MAX_MS = 3000
DEFAULT_ALLOWED_DRIFT_RELS: tuple[str, ...] = ("skills/project-follow-up/SKILL.md",)
PREFLIGHT_SNAPSHOT_FILES: tuple[str, ...] = (
    "permissions.json",
    "tool-gateway.json",
    "pilot-env.json",
    "aide-settings.json",
    "printer-routing.json",
    "watched-tasks.json",
    "bug-reports.jsonl",
)
QMS_PS1_FALLBACK_ALERT = "[ALERT:QMS_PS1_FALLBACK]"
NUVO_HEALTH_PORTS = (8700, 8824, 8860, 8891, 18924)
NUVO_OTHER_PORTS = (8826,)
_SANDBOX_ENV_ALLOWLIST = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "LANG",
    "LC_ALL",
)


@dataclass
class CaseResult:
    case_id: str
    title: str
    mode: str
    ok: bool
    detail: str
    ms: int = 0


def _ensure_repo_imports() -> None:
    root_str = str(REPO_ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


def _find_pulsar_repo(explicit: str = "") -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_p = os.environ.get("PULSAR_REPO", "").strip()
    if env_p:
        candidates.append(Path(env_p))
    candidates.extend([REPO_ROOT.parent / "pulsar", Path(r"D:\work\pulsar")])
    for c in candidates:
        if (c / "workflows" / "aide" / "tool_gateway.py").is_file():
            return c
    return None


def _resolve_pulsar_python(pulsar_repo: Path) -> str:
    """Prefer Pulsar repo's own .venv interpreter so gateway deps match production."""
    parts = (".venv", "Scripts", "python.exe") if os.name == "nt" else (".venv", "bin", "python")
    candidate = pulsar_repo.joinpath(*parts)
    if candidate.is_file():
        return str(candidate)
    return sys.executable


def _attach_pulsar_paths(pulsar_repo: Path) -> None:
    pr_s = str(pulsar_repo)
    if pr_s not in sys.path:
        sys.path.insert(0, pr_s)
    if importlib.util.find_spec("websockets") is None:
        for base in (pulsar_repo, REPO_ROOT.parent / "pulsar"):
            venv_dir = base / ".venv"
            for sp in list(venv_dir.glob("lib/python*/site-packages")) + [venv_dir / "Lib" / "site-packages"]:
                if sp.is_dir() and str(sp) not in sys.path:
                    sys.path.insert(0, str(sp))


def _run_case(case_id: str, title: str, mode: str, fn: Any) -> CaseResult:
    t0 = time.monotonic()
    try:
        detail = str(fn() or "ok")
        return CaseResult(case_id, title, mode, True, detail, int((time.monotonic() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001 — test harness intentionally captures any case failure
        return CaseResult(case_id, title, mode, False, f"{type(exc).__name__}: {exc}", int((time.monotonic() - t0) * 1000))


def _mint_cap_token(
    *,
    signing_key: str,
    run_id: str,
    principal: str,
    unlocked_locks: list[str],
    confirm_tools: list[str] | None = None,
    accounts: dict[str, Any] | None = None,
    roles: list[str] | None = None,
    contact_id: str = "",
    chat_type: str = "dm",
    channel: str = "dws",
    conversation_id: str = "",
    synthetic: bool = False,
    ttl_sec: int = 300,
) -> str:
    now = int(time.time())
    payload = {
        "run_id": run_id,
        "principal": principal,
        "locks": sorted(set(unlocked_locks)),
        "confirm_tools": sorted(set(confirm_tools or [])),
        "iat": now,
        "exp": now + ttl_sec,
        "synthetic": synthetic,
    }
    if accounts:
        payload["accounts"] = accounts
    if roles:
        payload["roles"] = sorted(set(roles))
    if contact_id:
        payload["contact_id"] = contact_id
    if chat_type:
        payload["chat_type"] = chat_type
    if channel:
        payload["channel"] = channel
    if conversation_id:
        payload["conversation_id"] = conversation_id
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(signing_key.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{base64.urlsafe_b64encode(sig).decode('ascii').rstrip('=')}"


def _http_post_json(
    url: str,
    body: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, Any]]:
    req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"raw": raw[:300]}
        return err.code, parsed


def _http_get_status(url: str, *, timeout: float = 5.0) -> tuple[int, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(2048).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read(512).decode("utf-8", errors="replace")


def _mcp_call(
    base_url: str,
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 20.0,
) -> tuple[int, dict[str, Any]]:
    return _http_post_json(
        f"{base_url.rstrip('/')}/mcp",
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {token}"},
        timeout=timeout,
    )


def _extract_tool_payload(resp: dict[str, Any]) -> dict[str, Any]:
    if resp.get("error") is not None:
        raise AssertionError(f"JSON-RPC error: {resp['error']!r}")
    result = resp.get("result") or {}
    content = result.get("content") or []
    if not content:
        raise AssertionError(f"empty MCP content: {resp!r}")
    parsed = json.loads(content[0].get("text", "{}"))
    if not isinstance(parsed, dict):
        raise TypeError(f"unexpected MCP payload type: {type(parsed).__name__}")
    return parsed


def _assert_group_denied(st: int, body: dict[str, Any], target_group: str) -> str:
    assert st == 200, f"expected HTTP 200 JSON-RPC denial, got {st}: {body}"
    result = body.get("result") or {}
    assert result.get("isError") is True, f"expected isError=True, got {body}"
    payload = _extract_tool_payload(body)
    assert payload.get("ok") is False, f"expected ok=False, got {payload}"
    assert payload.get("error") == "GROUP_NOT_FOUND_OR_LOCKED", f"unexpected error: {payload}"
    assert target_group in (payload.get("unavailable_groups") or []), f"{target_group} not in unavailable_groups: {payload}"
    return f"error=GROUP_NOT_FOUND_OR_LOCKED unavailable={target_group}"


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _resolve_live_principal(pilot_dir: Path) -> tuple[str, str]:
    p_env = os.environ.get("NUVO_ACCEPTANCE_PRINCIPAL", "").strip()
    c_env = os.environ.get("NUVO_ACCEPTANCE_CONTACT_ID", "").strip()
    if p_env and c_env:
        return p_env, c_env
    perm_path = pilot_dir / "permissions.json"
    if perm_path.is_file():
        data = json.loads(perm_path.read_text(encoding="utf-8-sig"))
        identities = data.get("identities") or {}
        for key, entry in identities.items():
            if not isinstance(entry, dict):
                continue
            roles = set(entry.get("roles") or [])
            ids = [str(x) for x in (entry.get("ids") or []) if str(x).startswith("dws:")]
            if ("owner" in roles or "admin" in roles) and ids:
                return str(key), ids[0].split(":", 1)[1]
    return "ACCEPTANCE_PROBE", ""


# ---------------------------------------------------------------------------
# Offline regressions (S01-S14)
# ---------------------------------------------------------------------------


def _s01_b64_group_staging(pulsar_repo: Path | None) -> str:
    if pulsar_repo is None:
        raise RuntimeError("PULSAR_REPO not found")
    _attach_pulsar_paths(pulsar_repo)
    from workflows.aide.runner_parts.lane_security import (  # ty: ignore[import-not-found]
        rewrite_staged_paths,
        stage_attachments_to_lane,
    )

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        inbox = root / "robot-inbox"
        conv_id = "dws:cidZhNsPP82/L67/9QwedgrkQ=="
        bare = "cidZhNsPP82/L67/9QwedgrkQ=="
        own_dir = inbox / "cidZhNsPP82_L67_9QwedgrkQ==" / "msg1=="
        other_dir = inbox / "other_conv" / "msg2=="
        own_dir.mkdir(parents=True)
        other_dir.mkdir(parents=True)
        src = own_dir / "photo.jpg"
        other = other_dir / "secret.jpg"
        src.write_bytes(b"img-own")
        other.write_bytes(b"img-other")
        lane_cwd = root / "lanes" / "group" / "grp-1"
        lane_cwd.mkdir(parents=True)
        mapping = stage_attachments_to_lane(
            lane_cwd=lane_cwd,
            inbox_roots=[inbox],
            channel="dws",
            conv_id=conv_id,
            bare_conv_id=bare,
            payload={
                "message_id": "msg1==",
                "attachments": [{"kind": "image", "name": "photo.jpg", "path": str(src)}],
                "text": f"see {src} and {other}",
            },
        )
        assert str(src) in mapping and str(other) not in mapping
        rewritten = rewrite_staged_paths(f"see {src} and {other}", mapping)
        assert str(lane_cwd / "inbox") in rewritten and str(src) not in rewritten
        return f"staged=1 cross_conv_blocked=1 dst={Path(mapping[str(src)]).name}"


def _s02_mid_turn_steer_staging(pulsar_repo: Path | None) -> str:
    if pulsar_repo is None:
        raise RuntimeError("PULSAR_REPO not found")
    _attach_pulsar_paths(pulsar_repo)
    from workflows.aide.harnesses.base import (  # ty: ignore[import-not-found]
        SteerDrainOptions,
        build_req_steer_preparer,
        drain_steer_batch,
    )
    from workflows.aide.runner_parts.lane_security import (  # ty: ignore[import-not-found]
        stage_history_rows_for_lane,
    )

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        inbox = root / "robot-inbox"
        bare = "022864433429274294"
        msg_dir = inbox / bare / "msg_steer=="
        msg_dir.mkdir(parents=True)
        src = msg_dir / "image-1.jpg"
        src.write_bytes(b"steer-jpg")
        lane_cwd = root / "lanes" / "dm" / "wxl"
        lane_cwd.mkdir(parents=True)
        fake_policy = types.SimpleNamespace(
            lane_dir=str(lane_cwd),
            inbox_roots=(str(inbox),),
            principal="WXL",
            chat_type="dm",
            channel="dws",
        )
        fake_req = types.SimpleNamespace(
            channel="dws",
            conversation_id=f"dws:{bare}",
            scope_id=f"dws:{bare}",
            chat_type="dm",
            policy=fake_policy,
            settings={"dws": {"robot": {"inbox_dir": str(inbox)}}},
            settings_path=root / "settings.json",
            board_db=None,
            trace_path=None,
        )
        preparer = build_req_steer_preparer(fake_req, policy=fake_policy)
        assert preparer is not None
        sq: queue.Queue[dict[str, Any]] = queue.Queue()
        sq.put({
            "type": "steer",
            "message_id": "msg_steer==",
            "speaker": "测试",
            "speaker_id": bare,
            "text": f"补充图片 {src}",
            "attachments": [{"kind": "image", "name": "image-1.jpg", "path": str(src)}],
        })
        opts = SteerDrainOptions(
            policy=fake_policy,
            policy_engine=None,
            allowed_speaker_ids={bare},
            owner_ids=set(),
            owner_display_name="Owner",
            is_settled=False,
            trace_fn=lambda _e: None,
            on_steer_cb=None,
            seq_start=1,
            prepare_steer_fn=preparer,
        )
        res = drain_steer_batch(sq, opts)
        assert res.prompts and str(src) not in "\n".join(res.prompts), f"raw path leaked: {res.prompts}"
        hist_map = stage_history_rows_for_lane(
            [{"message_id": "msg_steer==", "text": f"old {src}"}],
            lane_cwd=lane_cwd,
            settings=fake_req.settings,
            settings_path=fake_req.settings_path,
            board_db=None,
            channel="dws",
            conv_id=f"dws:{bare}",
            bare_conv_id=bare,
        )
        assert str(src) in hist_map
        return f"drained={len(res.prompts)} steer_staged=ok history_rewritten=ok"


def _s03_pi_session_rotation_and_recall(pulsar_repo: Path | None) -> str:
    if pulsar_repo is None:
        raise RuntimeError("PULSAR_REPO not found")
    _attach_pulsar_paths(pulsar_repo)
    from workflows.aide.harnesses.pi import inspect_pi_session_state  # ty: ignore[import-not-found]
    from workflows.aide.lanes import resolve_lane  # ty: ignore[import-not-found]
    from workflows.aide.policy import load_policy_engine  # ty: ignore[import-not-found]
    from workflows.aide.runner_parts.chat_channel import (  # ty: ignore[import-not-found]
        build_contact_turn_prompt,
    )

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        d = root / "sess"
        d.mkdir()
        sess = d / "2026-12-31T01-00-00-000Z_abc.jsonl"
        now = time.time()

        def _write(tokens: int, age_min: float) -> None:
            sess.write_text(
                json.dumps({"type": "message", "message": {"role": "assistant", "usage": {"totalTokens": tokens}}}) + "\n",
                encoding="utf-8",
            )
            ts = now - age_min * 60.0
            os.utime(sess, (ts, ts))
            _, _, pending = inspect_pi_session_state(d, resolved_extensions=[], now_t=now)
            if pending is not None:
                pending[0].write_text(pending[1], encoding="utf-8")

        _write(260_000, 10.0)
        assert inspect_pi_session_state(d, resolved_extensions=[], now_t=now)[0] is True
        _write(260_000, 35.0)
        assert inspect_pi_session_state(d, resolved_extensions=[], now_t=now)[0] is False
        _write(520_000, 2.0)
        assert inspect_pi_session_state(d, resolved_extensions=[], now_t=now)[0] is False
        _write(0, 40.0)
        assert inspect_pi_session_state(d, resolved_extensions=[], now_t=now)[0] is True

        state_dir = root / "state"
        ws_dir = root / "repo"
        state_dir.mkdir()
        ws_dir.mkdir()
        settings = {"lanes": {"root": str(root / "lanes")}}
        settings_path = state_dir / "settings.json"
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        lane = resolve_lane(
            settings,
            channel="dws",
            conv_id="u1",
            bare_conv_id="u1",
            default_workspace=ws_dir,
            state_dir=state_dir,
            chat_type="dm",
            settings_path=settings_path,
        )
        policy = load_policy_engine(settings, settings_path=settings_path).evaluate(
            channel="dws",
            conversation_id="u1",
            chat_type="dm",
            speaker_id="u1",
            speaker_role="contact",
        )
        prompt = build_contact_turn_prompt(
            channel_label="钉钉",
            channel_short="dws",
            cli_bin="dws",
            cli_header_line="cli",
            target_header_line="target",
            cli_rule_block="rule",
            extra_header_lines=[],
            payload={"channel": "dws", "conversation_id": "u1"},
            settings=settings,
            policy=policy,
            is_self_chat=False,
            is_robot_identity=True,
            ident={
                "conv_id": "u1",
                "chat_type": "dm",
                "contact_name": "测试",
                "lane": lane,
                "synthetic": False,
                "trigger_role": "contact",
                "owner_display_name": "Owner",
                "trigger_speaker": "测试",
                "current_block": "继续刚才的事",
                "now_str": "2026-12-31 10:30:00",
            },
            iso={
                "wt_id": "wt1",
                "profile_section": "",
                "agents_md_section": "",
                "board_section": "",
                "cross_group_section": "",
                "custom_wf_rule": "",
                "bug_report_rule": "",
                "participant_roster_block": "",
            },
            history_section="",
            workspace=ws_dir,
            meeting_link_rule="",
            trace_path=None,
        )
        assert "sessions/*.jsonl" in prompt and "切勿整文件 read" in prompt
        return "260K/10m=keep 260K/35m=rotate 520K/2m=hard 0/40m=keep prompt_hint=ok"


def _s04_context_budget_and_deferral(pulsar_repo: Path | None) -> str:
    if pulsar_repo is None:
        raise RuntimeError("PULSAR_REPO not found")
    _attach_pulsar_paths(pulsar_repo)
    from workflows.aide.runner_parts.lane_security import (  # ty: ignore[import-not-found]
        _render_prompts,
    )

    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        sub = p / "dws"
        sub.mkdir()
        (sub / "00-shared.md").write_text("SHARED\n", encoding="utf-8")
        (sub / "01-oa.md").write_text("<!-- require_locks: oa_voucher -->\nOA_SECRET\n", encoding="utf-8")
        assert "OA_SECRET" not in _render_prompts(p, "dws", {}, unlocked_locks={"erp"})
        assert "OA_SECRET" in _render_prompts(p, "dws", {}, unlocked_locks={"erp", "oa_voucher"})
    cfg = json.loads((REPO_ROOT / "config" / "tool-gateway.example.json").read_text(encoding="utf-8"))
    svcs = cfg.get("services") or {}
    direct_svcs = sorted(k for k, v in svcs.items() if v.get("exposure") == "direct")
    deferred_groups = sorted({v.get("group") for v in svcs.values() if v.get("exposure") == "deferred" and v.get("group")})
    assert direct_svcs == ["audio_transcribe", "deliver_file", "engram_memory", "sandbox", "web_search"], (
        f"unexpected direct foundation services: {direct_svcs}"
    )
    assert len(deferred_groups) == 10, f"expected 10 deferred domain groups, got: {deferred_groups}"
    assert not svcs["erp"].get("direct_tools") and svcs["erp"].get("group") == "erp"
    assert not svcs["qms"].get("direct_tools") and svcs["qms"].get("group") == "qms"
    return f"prompt_gating=ok services={len(svcs)} direct={len(direct_svcs)} deferred_groups={len(deferred_groups)}"


def _s05_half_a4_invoice_stamp_bake() -> str:
    _ensure_repo_imports()
    from adapters.docs import printer_service as ps

    assert ps._is_half_a4_landscape_mm(210.0, 140.0) is True
    assert ps._is_half_a4_landscape_mm(210.0, 297.0) is False
    rewritten = ps._rewrite_print_settings_for_half_a4("fit,duplex")
    assert "portrait" in rewritten and "noscale" in rewritten and "fit" not in rewritten
    if importlib.util.find_spec("pymupdf") is None:
        return f"settings={rewritten} render=skipped_no_pymupdf"
    pymupdf = importlib.import_module("pymupdf")
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "dzfp_test.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=595.3, height=396.9)
        page.insert_text((40, 60), "INVOICE TEST")
        annot = page.add_circle_annot(pymupdf.Rect(250, 20, 340, 80))
        annot.set_colors(stroke=(1, 0, 0), fill=(1, 0, 0))
        annot.update()
        doc.save(str(src))
        doc.close()
        out_path, rewritten_s, meta, norm_tmpdir = ps._maybe_normalize_half_a4_pdf(src, print_settings="fit")
        try:
            assert out_path != src and meta is not None and meta.get("layout_normalized") == "half_a4_top_of_a4_portrait"
            assert rewritten_s and "portrait" in rewritten_s and "noscale" in rewritten_s
            out_doc = pymupdf.open(str(out_path))
            try:
                assert out_doc[0].rect.width < out_doc[0].rect.height
                pix = out_doc[0].get_pixmap(dpi=72)
                samples, n = pix.samples, pix.n
                red_px = sum(1 for i in range(0, len(samples), n) if samples[i] > 180 and samples[i + 1] < 80 and samples[i + 2] < 80)
            finally:
                out_doc.close()
            assert red_px > 50, f"red tax stamp lost after bake: red_px={red_px}"
        finally:
            if norm_tmpdir is not None:
                norm_tmpdir.cleanup()
        return f"settings={rewritten} red_stamp_px={red_px}"


def _s06_erp_kit_check_dedup_and_guards() -> str:
    _ensure_repo_imports()
    from adapters.erp import erp_kit_check as kc

    assert kc.DEFAULT_QMS_DB == "NUVOSQL"
    assert set(kc.INBOUND_DEDUP_EVENT_NOS) == {"1001", "1004", "1005", "1006", "1012"}
    assert kc.QMS_IQC_LOOKBACK_DAYS == 30
    assert set(kc._dj_dedup_keys("0001761-1")) & set(kc._dj_dedup_keys("1761*"))
    assert kc._dj_dedup_keys("0000*") == ()
    assert kc._dj_dedup_keys("FIX-001") == ("FIX-001",)
    return f"qms_db={kc.DEFAULT_QMS_DB} events={kc.INBOUND_DEDUP_EVENT_NOS} lookback={kc.QMS_IQC_LOOKBACK_DAYS}d"


def _s07_erp_so_to_plan_hint() -> str:
    _ensure_repo_imports()
    from adapters.erp import erp_query as eq

    assert eq._is_empty_so_output("行数：0", exported=False) is True
    assert eq._is_empty_so_output("（无数据）", exported=False) is True
    assert eq._is_empty_so_output("导出 0 行（foo.xlsx）", exported=True) is True
    assert eq._is_empty_so_output("行数：12", exported=False) is False
    assert eq._is_empty_so_output("导出 12 行（foo.xlsx）", exported=True) is False
    return "empty_so_detector=ok"


def _s08_erp_tx_plan_sql_parity() -> str:
    _ensure_repo_imports()
    from services.sksoft_erp import erp_sql

    ps1 = (REPO_ROOT / "services" / "sksoft_erp" / "erp.ps1").read_text(encoding="utf-8-sig")
    sql_src = (REPO_ROOT / "services" / "sksoft_erp" / "erp_sql.py").read_text(encoding="utf-8")
    assert "$txOpPolicy" in ps1
    assert "COLLATE Chinese_PRC_BIN" in sql_src
    assert erp_sql.MAX_TX_PLAN_STMTS == 2500
    assert erp_sql.MAX_TX_PLAN_BYTES == 2097152
    return "tx_plan_limits=2500/2MB collate=Chinese_PRC_BIN"


def _s09_qms_qa_defect_and_update() -> str:
    _ensure_repo_imports()
    from adapters.qms import qms_qa_draft as qa

    lines = [""] * 162
    _, start_idx, stride = qa.QA_TXT_SLOTS[0]
    lines[start_idx + 1] = "1"
    if stride == 4:
        lines[start_idx + 2] = "4"
    expected_min = 4 if stride == 4 else 0
    assert qa._slot_defect_mismatch_warnings(lines, 1, expected_min) == []
    warns = qa._slot_defect_mismatch_warnings(lines, 0, expected_min)
    assert warns and "重缺陷" in warns[0], f"expected mismatch warning, got {warns}"
    return f"slots={len(qa.QA_TXT_SLOTS)} mismatch_warning=ok"


def _s10_qms_patrol_strictmode_array() -> str:
    ps1 = (REPO_ROOT / "adapters" / "qms" / "qms_patrol_exec.ps1").read_text(encoding="utf-8-sig")
    assert "@($rawItems)" in ps1 and "@($rows.ToArray())" in ps1
    return "ps51_strictmode_array_wraps=ok"


def _s11_qms_process_repair_segment() -> str:
    _ensure_repo_imports()
    from adapters.qms import qms_process_write as qpw

    assert "段落" in qpw.REPAIR_MUTABLE_COLUMNS
    updates, *_ = qpw.build_repair_plan(
        {"过程ID": 1, "班组": "二工段装配一", "段落": "", "修理记录": 0},
        {"segment": "前段"},
    )
    assert updates.get("段落") == "前段", f"unexpected updates: {updates}"
    assert "修理记录" not in updates, f"segment backfill must not set 修理记录: {updates}"
    return "segment_only_does_not_set_repair_flag=ok"


def _s12_identity_ssot_and_binding() -> str:
    _ensure_repo_imports()
    from adapters.docs import access_self_service as ass
    from scripts.ops import sync_identity_maps as sim

    val, err = sim.parse_erp_strict("wxj", require_dict=True)
    assert val is None and err == "bare_string_erp_account"
    val2, err2 = sim.parse_erp_strict({"newnuvo": "wxj"}, require_dict=True)
    assert err2 == "" and val2 is not None and sim.canonical_erp_for_perm(val2) == {"newnuvo": "wxj"}
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        erp_map = root / "erp-wecom-map.json"
        qms_map = root / "qms-wecom-map.json"
        erp_map.write_text('{"by_wecom_id": {}}', encoding="utf-8")
        qms_map.write_text('{"by_wecom_id": {}}', encoding="utf-8")
        paths = ass.AccessConfigPaths(
            state_dir=root,
            permissions_file=root / "permissions.json",
            printer_routing_file=root / "printer-routing.json",
            ickey_map_file=root / "ickey.json",
            chat_groups_file=root / "groups.json",
            lan_shares_file=root / "shares.json",
            workspaces_file=root / "ws.json",
            qms_iqc_pilot_file=root / "iqc.json",
            erp_map_file=erp_map,
            qms_map_file=qms_map,
        )
        res = ass._check_backend_account_binding("erp_reader", "999", paths)
        assert res.get("bound") is False, f"expected unbound: {res}"
    return "bare_string_rejected=ok dict_canonical=ok missing_binding_denied=ok"


def _s13_part_search_jop_redaction() -> str:
    _ensure_repo_imports()
    from adapters.hardware import part_search as ps

    secret_line = (
        "JOP appid=123456789012345678 accesskey=REALACCESSKEY nonce=12345 "
        "timestamp=1700000000 signature=REALSIGVALUE"
    )
    redacted = ps.redact_secrets(secret_line, extra_secrets=("REALACCESSKEY",))
    for leaked in ("123456789012345678", "REALACCESSKEY", "REALSIGVALUE"):
        assert leaked not in redacted, f"leaked {leaked}: {redacted}"
    assert "incomplete JLC JOP credentials" in ps.redact_secrets("incomplete JLC JOP credentials")
    return "redact_secrets=ok error_msg_preserved=ok"


def _s14_track_a_watchdog_parse() -> str:
    _ensure_repo_imports()
    injected_mods: list[str] = []

    def _stub_mod(mod_name: str) -> types.ModuleType:
        m = types.ModuleType(mod_name)
        sys.modules[mod_name] = m
        injected_mods.append(mod_name)
        return m

    if importlib.util.find_spec("PIL") is None:
        fake_pil = _stub_mod("PIL")
        fake_pil.Image = _stub_mod("PIL.Image")  # ty: ignore[missing-attribute]
    if importlib.util.find_spec("patchright") is None:
        _stub_mod("patchright")
        fake_sync = _stub_mod("patchright.sync_api")
        for attr in ("BrowserContext", "Download", "Page", "Response", "sync_playwright"):
            setattr(fake_sync, attr, object)
    try:
        mod = _load_module("nuvo_track_a_daemon", REPO_ROOT / "extensions" / "track_a_daemon.py")
        assert mod._parse_watchdog_sec(None) == mod._DEFAULT_WATCHDOG_SEC
        assert mod._parse_watchdog_sec("0") == 0.0
        for bad in ("NaN", "inf", "-5", "garbage"):
            assert mod._parse_watchdog_sec(bad) == mod._DEFAULT_WATCHDOG_SEC
        return f"default_watchdog={mod._DEFAULT_WATCHDOG_SEC}s bad_inputs_rejected=ok"
    finally:
        sys.modules.pop("nuvo_track_a_daemon", None)
        for mod_name in reversed(injected_mods):
            sys.modules.pop(mod_name, None)


# ---------------------------------------------------------------------------
# Sandbox mode (isolated temp tool-gateway with minimal env allowlist)
# ---------------------------------------------------------------------------


def _run_sandbox_suite(
    pulsar_repo: Path,
    *,
    sandbox_root: Path | None = None,
) -> list[CaseResult]:
    results: list[CaseResult] = []
    temp_dir_kwargs: dict[str, Any] = {"prefix": "nuvo-sandbox-"}
    if sandbox_root is not None:
        sandbox_root.mkdir(parents=True, exist_ok=True)
        temp_dir_kwargs["dir"] = str(sandbox_root)
    with tempfile.TemporaryDirectory(**temp_dir_kwargs) as td:
        sb = Path(td)
        empty_dir = sb / "empty"
        empty_dir.mkdir()
        signing_key = "sandbox-signing-key-" + secrets.token_hex(12)
        sentinel = "SENTINEL_SECRET_" + secrets.token_hex(10)
        port = _free_port()
        sb_env_common = {
            "PYTHONDONTWRITEBYTECODE": "1",
            "NUVO_ERP_ROOT": str(empty_dir),
            "NUVO_QMS_ROOT": str(empty_dir),
            "NUVO_QMS_DB_CONFIG": str(empty_dir / "missing-qms-db.json"),
            "NUVO_QMS_RO_DB_CONFIG": str(empty_dir / "missing-qms-ro.json"),
            "DWS_AGENT_CONFIG": str(empty_dir / "missing-agent.json"),
            "NUVO_PERMISSIONS_FILE": str(empty_dir / "missing-perms.json"),
            "NUVO_PLAN_TOKEN_STORE": str(empty_dir / "tokens"),
            "DWS_ICKEY_QUERY_SCRIPT": str(empty_dir / "missing-ickey.py"),
        }
        cfg = {
            "host": "127.0.0.1",
            "port": port,
            "signing_key_env": "PULSAR_GATEWAY_SIGNING_KEY",
            "services": {
                "erp": {
                    "kind": "exec",
                    "lock": "erp_read",
                    "exposure": "deferred",
                    "group": "erp",
                    "group_summary": "ERP 查询与写入草稿（沙箱）",
                    "command": [sys.executable, "-X", "utf8", str(REPO_ROOT / "adapters" / "erp" / "erp_service.py")],
                    "cwd": str(REPO_ROOT),
                    "discover": True,
                    "env": sb_env_common,
                },
                "qms": {
                    "kind": "exec",
                    "lock": "qms",
                    "exposure": "deferred",
                    "group": "qms",
                    "group_summary": "QMS 查询与检验草稿（沙箱）",
                    "command": [sys.executable, "-X", "utf8", str(REPO_ROOT / "adapters" / "qms" / "qms_service.py")],
                    "cwd": str(REPO_ROOT),
                    "discover": True,
                    "env": sb_env_common,
                },
                "hardware": {
                    "kind": "exec",
                    "lock": "part_search",
                    "exposure": "deferred",
                    "group": "hardware",
                    "group_summary": "元器件检索（沙箱）",
                    "command": [sys.executable, "-X", "utf8", str(REPO_ROOT / "adapters" / "hardware" / "hardware_service.py")],
                    "cwd": str(REPO_ROOT),
                    "discover": True,
                    "env": {**sb_env_common, "JLC_SECRET_KEY": "env:JLC_SECRET_KEY"},
                },
            },
        }
        cfg_path = sb / "tool-gateway.json"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        # Strict allowlist: never inherit live external secrets or prod DB/config env vars.
        env = {k: os.environ[k] for k in _SANDBOX_ENV_ALLOWLIST if k in os.environ}
        env["PYTHONPATH"] = str(pulsar_repo)
        env["PYTHONUTF8"] = "1"
        env["PULSAR_GATEWAY_SIGNING_KEY"] = signing_key
        env["JLC_SECRET_KEY"] = sentinel
        proc = subprocess.Popen(
            [_resolve_pulsar_python(pulsar_repo), "-m", "workflows.aide.tool_gateway", "--config", str(cfg_path)],
            cwd=str(pulsar_repo),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        base_url = f"http://127.0.0.1:{port}"
        try:
            ready = False
            for _ in range(50):
                try:
                    code, _ = _http_get_status(f"{base_url}/health", timeout=1.0)
                    if code == 200:
                        ready = True
                        break
                except OSError:
                    pass
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            if not ready:
                err_txt = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")[:500]
                return [CaseResult("SB01", "Sandbox gateway startup", "sandbox", False, f"failed: {err_txt}")]

            tok_full = _mint_cap_token(signing_key=signing_key, run_id="sb-full", principal="SB_ADMIN", unlocked_locks=["erp_read", "qms", "part_search"])
            tok_ro = _mint_cap_token(signing_key=signing_key, run_id="sb-ro", principal="SB_RO", unlocked_locks=["erp_read"])

            def _sb_list() -> str:
                st, body = _mcp_call(base_url, tok_full, "tools/list")
                assert st == 200, f"status={st} body={body}"
                tools = (body.get("result") or {}).get("tools") or []
                names = {t.get("name") for t in tools}
                assert {"load_tool_group", "tool_invoke"}.issubset(names), f"missing deferral tools: {names}"
                return f"tools={len(tools)} bytes={len(json.dumps(body, ensure_ascii=False).encode('utf-8'))}"

            def _sb_group_load() -> str:
                st, body = _mcp_call(base_url, tok_full, "tools/call", {"name": "load_tool_group", "arguments": {"group": "hardware"}})
                assert st == 200 and (body.get("result") or {}).get("isError") is False, f"bad resp: {st} {body}"
                payload = _extract_tool_payload(body)
                assert payload.get("ok") is True, f"load_tool_group failed: {payload}"
                groups = payload.get("groups") or []
                assert len(groups) == 1 and groups[0].get("group") == "hardware", f"unexpected groups: {payload}"
                tools = groups[0].get("tools") or []
                tool_names = {t.get("name") for t in tools}
                assert any("part_provider_status" in str(n) for n in tool_names), f"missing part_provider_status: {tool_names}"
                return f"loaded={len(tools)}"

            def _sb_ro_isolation() -> str:
                st, body = _mcp_call(base_url, tok_ro, "tools/call", {"name": "load_tool_group", "arguments": {"group": "hardware"}})
                return _assert_group_denied(st, body, "hardware")

            def _sb_part_status() -> str:
                st, body = _mcp_call(
                    base_url,
                    tok_full,
                    "tools/call",
                    {"name": "tool_invoke", "arguments": {"tool_name": "mcp__hardware__part_provider_status", "arguments": {}}},
                )
                assert st == 200 and (body.get("result") or {}).get("isError") is False, f"bad resp: {st} {body}"
                payload = _extract_tool_payload(body)
                assert payload.get("ok") is True and "configured_providers" in payload, f"unexpected payload: {payload}"
                assert sentinel not in json.dumps(body, ensure_ascii=False), "sentinel secret leaked!"
                return f"ok=True sentinel_absent=True providers={payload.get('configured_providers')}"

            results.append(_run_case("SB01", "Sandbox tools/list deferral contract", "sandbox", _sb_list))
            results.append(_run_case("SB02", "Sandbox load_tool_group hardware", "sandbox", _sb_group_load))
            results.append(_run_case("SB03", "Sandbox RO isolation strictly denied", "sandbox", _sb_ro_isolation))
            results.append(_run_case("SB04", "Sandbox zero-secret part_provider_status", "sandbox", _sb_part_status))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    return results


# ---------------------------------------------------------------------------
# Live read-only mode (NuVo production)
# ---------------------------------------------------------------------------


def _run_lr06_drift_check(
    *,
    allow_drift_rel: Sequence[str] | None = None,
    drift_fn: Callable[[], dict[str, Any]] | None = None,
) -> str:
    allowed_drifts = _normalize_allowed_drift_rels(allow_drift_rel)
    drift_check = drift_fn or _default_drift_check
    ok_count, total_count, allowed_hits, disallowed_hits = _evaluate_drift_report(
        drift_check(),
        allowed_drifts,
    )
    if disallowed_hits:
        raise AssertionError(
            f"disallowed_drift({len(disallowed_hits)}): {', '.join(disallowed_hits[:8])}"
            f" allowed_drift={allowed_hits}"
        )
    return (
        f"drift_ok={ok_count}/{total_count}"
        f" non_ok_disallowed=0 allowed_drift={allowed_hits}"
    )


def _run_live_ro_suite(
    pilot_dir: Path,
    *,
    allow_drift_rel: Sequence[str] | None = None,
    drift_fn: Callable[[], dict[str, Any]] | None = None,
) -> list[CaseResult]:
    _ensure_repo_imports()
    from adapters._pilot_env import load_pilot_env

    results: list[CaseResult] = []
    env_path = pilot_dir / "pilot-env.json"
    gw_path = pilot_dir / "tool-gateway.json"
    env_data = load_pilot_env(env_path, default={})
    signing_key = env_data.get("PULSAR_GATEWAY_SIGNING_KEY") or os.environ.get("PULSAR_GATEWAY_SIGNING_KEY", "")
    principal, contact_id = _resolve_live_principal(pilot_dir)
    base_url = "http://127.0.0.1:8891"

    def _ports() -> str:
        out: list[str] = []
        path_map = {8824: "/", 8826: "/", 8860: "/api/health"}
        for port in (*NUVO_HEALTH_PORTS, *NUVO_OTHER_PORTS):
            health_path = path_map.get(port, "/health")
            code, _ = _http_get_status(f"http://127.0.0.1:{port}{health_path}", timeout=4.0)
            assert code == 200, f"port {port} {health_path} returned HTTP {code}"
            out.append(f"{port}={code}")
        return " ".join(out)

    gw = json.loads(gw_path.read_text(encoding="utf-8-sig")) if gw_path.is_file() else {}
    svcs = gw.get("services") or {}
    groups = sorted({v.get("group") for v in svcs.values() if v.get("group")})
    all_locks = sorted({str(v.get("lock")) for v in svcs.values() if v.get("lock")} | {"erp_read", "qms_read", "coremail_read"})
    browser_lock = str((svcs.get("browser") or {}).get("lock") or "browser")
    browser_group = str((svcs.get("browser") or {}).get("group") or "browser")
    hw_lock = str((svcs.get("hardware") or {}).get("lock") or "part_search")

    def _gw_topology() -> str:
        assert len(svcs) >= 16, f"expected >=16 services, got {len(svcs)}: {sorted(svcs)}"
        assert len(groups) >= 9, f"expected >=9 deferred groups, got {len(groups)}: {groups}"
        tok = _mint_cap_token(signing_key=signing_key, run_id="live-ro-list", principal=principal, unlocked_locks=all_locks, contact_id=contact_id)
        st, body = _mcp_call(base_url, tok, "tools/list")
        assert st == 200, f"tools/list HTTP {st}: {body}"
        tools = (body.get("result") or {}).get("tools") or []
        names = {t.get("name") for t in tools}
        assert {"load_tool_group", "tool_invoke"}.issubset(names), f"missing deferral tools: {names}"
        raw_bytes = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
        assert raw_bytes < 70_000, f"tools/list bloated: {raw_bytes} bytes"
        return f"services={len(svcs)} groups={len(groups)} tools={len(tools)} bytes={raw_bytes}"

    def _ro_isolation() -> str:
        # Confirm group exists for authorized caller first, then verify RO denial reason.
        tok_ok = _mint_cap_token(signing_key=signing_key, run_id="live-ro-ok", principal=principal, unlocked_locks=[browser_lock], contact_id=contact_id)
        st_ok, body_ok = _mcp_call(base_url, tok_ok, "tools/call", {"name": "load_tool_group", "arguments": {"group": browser_group}})
        assert st_ok == 200 and _extract_tool_payload(body_ok).get("ok") is True, f"target group {browser_group} missing: {body_ok}"
        tok_ro = _mint_cap_token(signing_key=signing_key, run_id="live-ro-iso", principal="RO_PROBE", unlocked_locks=["erp_read"])
        st, body = _mcp_call(base_url, tok_ro, "tools/call", {"name": "load_tool_group", "arguments": {"group": browser_group}})
        return _assert_group_denied(st, body, browser_group)

    def _browser_secrets_ro() -> str:
        tok = _mint_cap_token(signing_key=signing_key, run_id="live-ro-browser", principal=principal, unlocked_locks=[browser_lock], contact_id=contact_id)
        st, body = _mcp_call(base_url, tok, "tools/call", {"name": "tool_invoke", "arguments": {"tool_name": "mcp__browser__browser_act", "arguments": {"action": "list_secrets"}}})
        assert st == 200 and (body.get("result") or {}).get("isError") is False, f"browser list_secrets failed: {st} {body}"
        payload = _extract_tool_payload(body)
        assert payload.get("ok") is True, f"browser list_secrets not ok: {payload}"
        return f"secrets_count={payload.get('count', len(payload.get('secrets') or []))}"

    def _part_provider_ro() -> str:
        tok = _mint_cap_token(signing_key=signing_key, run_id="live-ro-part", principal=principal, unlocked_locks=[hw_lock], contact_id=contact_id)
        st, body = _mcp_call(base_url, tok, "tools/call", {"name": "tool_invoke", "arguments": {"tool_name": "mcp__hardware__part_provider_status", "arguments": {}}})
        assert st == 200 and (body.get("result") or {}).get("isError") is False, f"part_provider_status failed: {st} {body}"
        payload = _extract_tool_payload(body)
        assert payload.get("ok") is True and "configured_providers" in payload, f"part_provider_status not ok: {payload}"
        return f"providers={payload.get('configured_providers')}"

    results.append(_run_case("LR01", "All 6 NuVo ports alive", "live-ro", _ports))
    if signing_key:
        results.append(_run_case("LR02", "Gateway >=16 services, >=9 groups, tools/list <70KB", "live-ro", _gw_topology))
        results.append(_run_case("LR03", "RO isolation strictly denies browser group", "live-ro", _ro_isolation))
        results.append(_run_case("LR04", "browser_act(list_secrets) read-only", "live-ro", _browser_secrets_ro))
        results.append(_run_case("LR05", "part_provider_status read-only", "live-ro", _part_provider_ro))
    else:
        results.append(CaseResult("LR02", "Gateway signing key present", "live-ro", False, f"missing signing key in {env_path}"))
    if pilot_dir.resolve() == DEFAULT_PILOT_DIR.resolve():
        results.append(
            _run_case(
                "LR06",
                "check_prod_drift.py --check --json",
                "live-ro",
                lambda: _run_lr06_drift_check(
                    allow_drift_rel=allow_drift_rel,
                    drift_fn=drift_fn,
                ),
            )
        )
    return results


# ---------------------------------------------------------------------------
# Preflight mode (non-intrusive pre-release isolated gate PF01-PF07)
# ---------------------------------------------------------------------------


def _snapshot_pilot_files(
    pilot_dir: Path,
    filenames: Sequence[str] = PREFLIGHT_SNAPSHOT_FILES,
) -> dict[str, dict[str, Any]]:
    """Capture `(exists, size, mtime_ns, sha256)` for key files under `pilot_dir`."""
    snap: dict[str, dict[str, Any]] = {}
    for name in filenames:
        path = pilot_dir / name
        if path.is_file():
            st = path.stat()
            h = hashlib.sha256()
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
            snap[name] = {
                "exists": True,
                "size": int(st.st_size),
                "mtime_ns": int(st.st_mtime_ns),
                "sha256": h.hexdigest().upper(),
            }
        else:
            snap[name] = {
                "exists": False,
                "size": 0,
                "mtime_ns": 0,
                "sha256": "",
            }
    return snap


def _diff_pilot_snapshots(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
) -> list[str]:
    """Return human-readable diff lines for any changed file between two snapshots."""
    diffs: list[str] = []
    for name in sorted(set(before) | set(after)):
        b = before.get(name) or {}
        a = after.get(name) or {}
        changed_fields = [
            key
            for key in ("exists", "size", "mtime_ns", "sha256")
            if b.get(key) != a.get(key)
        ]
        if changed_fields:
            diffs.append(f"{name}({','.join(changed_fields)})")
    return diffs


def _default_git_status_porcelain(repo_dir: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "status", "--porcelain"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[:300]
        raise RuntimeError(f"git status failed for {repo_dir} (rc={proc.returncode}): {err}")
    return [ln.rstrip("\r\n") for ln in proc.stdout.splitlines() if ln.strip()]


def _default_drift_check() -> dict[str, Any]:
    cmd = [
        sys.executable,
        str(REPO_ROOT / "scripts" / "ops" / "check_prod_drift.py"),
        "--check",
        "--json",
    ]
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    raw = (proc.stdout or "").strip()
    if not raw:
        err = (proc.stderr or "").strip()[:300]
        raise RuntimeError(f"check_prod_drift produced empty stdout (rc={proc.returncode}): {err}")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise TypeError(f"unexpected check_prod_drift JSON type: {type(parsed).__name__}")
    return parsed


def _default_qms_backend() -> str:
    _ensure_repo_imports()
    from adapters.qms import _qms_sql

    return str(_qms_sql.resolve_sql_backend(prefer_readonly=True))


def _default_qms_probe() -> list[dict[str, Any]]:
    _ensure_repo_imports()
    from services.kustom_qms.qmsquery import qms_query

    raw = qms_query.run_sql([("pf_qms", "SELECT TOP 1 1 AS ok")], max_rows=1, timeout=10)
    if not isinstance(raw, list):
        raise TypeError(f"unexpected qms_query.run_sql return type: {type(raw).__name__}")
    return raw


def _default_erp_probe() -> dict[str, Any]:
    _ensure_repo_imports()
    from adapters.erp._erp_pipe import default_pipe_query

    return default_pipe_query(
        "newnuvo",
        "SELECT TOP 1 1 AS ok",
        1,
        req_id_prefix="pf",
        timeout_s=10.0,
    )


def _default_watched_tasks_run(cfg_path: Path, state_path: Path) -> tuple[int, str, str]:
    cmd = [
        sys.executable,
        str(REPO_ROOT / "scripts" / "ops" / "check_watched_tasks.py"),
        "--dry-run",
        "--json",
        "--config",
        str(cfg_path),
        "--state-file",
        str(state_path),
    ]
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _evaluate_drift_report(
    drift_report: Any,
    allowed_drifts: frozenset[str],
) -> tuple[int, int, list[str], list[str]]:
    """Classify structured ``check_prod_drift.py --check --json`` entries against ``allowed_drifts``."""
    if not isinstance(drift_report, dict):
        raise TypeError(f"drift report must be dict, got {type(drift_report).__name__}")
    if drift_report.get("error"):
        raise RuntimeError(f"check_prod_drift failed: {drift_report['error']}")
    raw_entries = drift_report.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise RuntimeError("check_prod_drift failed: empty or missing drift entries")

    allowed_hits: list[str] = []
    disallowed_hits: list[str] = []
    ok_count = 0
    for idx, entry in enumerate(raw_entries):
        if not isinstance(entry, dict):
            raise TypeError(
                f"drift entry[{idx}] must be dict, got {type(entry).__name__}"
            )
        status = str(entry.get("status") or "").strip()
        rel = str(entry.get("repo_rel") or "").replace("\\", "/").strip().removeprefix("./")
        if status == "ok":
            ok_count += 1
        elif status == "drifted" and rel in allowed_drifts:
            allowed_hits.append(f"{rel}({status})")
        else:
            disallowed_hits.append(f"{rel or '<missing>'}({status or 'empty'})")
    return ok_count, len(raw_entries), allowed_hits, disallowed_hits


def _normalize_allowed_drift_rels(allow_drift_rel: Sequence[str] | None) -> frozenset[str]:
    source = DEFAULT_ALLOWED_DRIFT_RELS if allow_drift_rel is None else allow_drift_rel
    cleaned: set[str] = set()
    for item in source:
        norm = str(item).replace("\\", "/").strip().removeprefix("./")
        if norm:
            cleaned.add(norm)
    return frozenset(cleaned)


def _validate_sandbox_dir(sandbox_dir: Path | str) -> Path:
    raw = str(sandbox_dir)
    if os.name != "nt" and _WINDOWS_DRIVE_RE.match(raw):
        raise ValueError(
            f"refusing Windows drive-letter sandbox_dir on non-Windows host: {raw!r}"
        )
    return Path(raw)


def _redact_text_secrets(text: str, *secrets: str) -> str:
    out = str(text or "")
    for sec in secrets:
        if sec:
            out = out.replace(sec, "<redacted>")
    return out


def _redact_obj_secrets(obj: Any, *secrets: str) -> Any:
    if isinstance(obj, str):
        return _redact_text_secrets(obj, *secrets)
    if isinstance(obj, dict):
        return {
            _redact_obj_secrets(k, *secrets): _redact_obj_secrets(v, *secrets)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_obj_secrets(item, *secrets) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_obj_secrets(item, *secrets) for item in obj)
    return obj


def _sanitize_pi_smoke_result(
    raw_res: dict[str, Any],
    *secrets: str,
) -> dict[str, Any]:
    """Redact secrets from every field of a pi_smoke result dict that can reach output/assertions."""
    sanitized = _redact_obj_secrets(raw_res, *secrets)
    assert isinstance(sanitized, dict)
    for field in ("stage", "error", "stderr"):
        val = sanitized.get(field)
        if val is not None and not isinstance(val, str):
            sanitized[field] = _redact_text_secrets(str(val), *secrets)
    raw_collisions = sanitized.get("collisions")
    if isinstance(raw_collisions, list):
        clean_collisions: list[Any] = []
        for item in raw_collisions:
            if isinstance(item, dict):
                clean_item = dict(item)
                for key in ("tool_name", "kind"):
                    if key in clean_item and clean_item[key] is not None:
                        clean_item[key] = _redact_text_secrets(str(clean_item[key]), *secrets)
                if isinstance(clean_item.get("sources"), list):
                    clean_item["sources"] = [
                        _redact_text_secrets(str(s), *secrets)
                        for s in clean_item["sources"]
                    ]
                clean_collisions.append(clean_item)
            else:
                clean_collisions.append(_redact_text_secrets(str(item), *secrets))
        sanitized["collisions"] = clean_collisions
    elif raw_collisions is not None and not isinstance(raw_collisions, str):
        sanitized["collisions"] = _redact_text_secrets(str(raw_collisions), *secrets)
    return sanitized


def _resolve_pilot_active_extensions(
    pilot_dir: Path,
    parse_fn: Callable[..., list[Path]],
) -> list[Path]:
    """Resolve active Pi extensions via a BOM-free, secret-free temporary env JSON.

    Reads ``pilot-env.json`` in memory with ``utf-8-sig`` (Win11 BOM compatible),
    extracts ONLY ``PULSAR_PI_EXTENSIONS`` (or nested ``env.PULSAR_PI_EXTENSIONS``),
    and passes a minimal single-key (or ``{}``) UTF-8 JSON inside a TemporaryDirectory
    to ``parse_fn`` so no production signing key or credential is ever written to %TEMP%.
    """
    _ensure_repo_imports()
    from adapters._pilot_env import load_pilot_env

    env_path = pilot_dir / "pilot-env.json"
    if not env_path.is_file():
        candidates = sorted(p for p in pilot_dir.glob("*-env.json") if p.is_file())
        for cand in candidates:
            cand_data = load_pilot_env(cand, default={}, ignore_errors=True)
            if "PULSAR_PI_EXTENSIONS" in cand_data or (
                isinstance(cand_data.get("env"), dict)
                and "PULSAR_PI_EXTENSIONS" in cand_data["env"]
            ):
                env_path = cand
                break
        else:
            if candidates:
                env_path = candidates[0]

    minimal_payload: dict[str, Any] = {}
    if env_path.is_file():
        env_data = load_pilot_env(env_path, default={}, missing_ok=False, strict_root=True)
        raw_exts = env_data.get("PULSAR_PI_EXTENSIONS")
        if raw_exts is None and isinstance(env_data.get("env"), dict):
            raw_exts = env_data["env"].get("PULSAR_PI_EXTENSIONS")
        if raw_exts is not None:
            minimal_payload["PULSAR_PI_EXTENSIONS"] = raw_exts

    with tempfile.TemporaryDirectory(prefix="nuvo-pi-env-") as td:
        sanitized_env = Path(td) / "pilot-env.sanitized.json"
        sanitized_env.write_text(
            json.dumps(minimal_payload, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return parse_fn(pilot_dir, pilot_env_path=sanitized_env)


def _collect_preflight_smoke_locks(pilot_dir: Path) -> list[str]:
    gw_path = pilot_dir / "tool-gateway.json"
    locks: set[str] = {
        "erp_read",
        "qms_read",
        "coremail_read",
        "web_search",
        "engram_memory",
        "audio_transcribe",
        "deliver_file",
        "lane_python",
    }
    if gw_path.is_file():
        gw = json.loads(gw_path.read_text(encoding="utf-8-sig"))
        svcs = gw.get("services") if isinstance(gw, dict) else {}
        if isinstance(svcs, dict):
            for cfg in svcs.values():
                if isinstance(cfg, dict):
                    lock_name = str(cfg.get("lock") or "").strip()
                    if lock_name:
                        locks.add(lock_name)
    return sorted(locks)


def _default_pi_extension_smoke(
    pulsar_repo: Path,
    pilot_dir: Path,
    *,
    gateway_url: str = "",
    timeout_sec: float = 15.0,
    pi_bin: str = "",
    smoke_runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run Pulsar `pi_smoke` against the active extensions actually loaded by `pilot_dir`."""
    _ensure_repo_imports()
    from adapters._pilot_env import load_pilot_env

    _attach_pulsar_paths(pulsar_repo)
    from workflows.aide.harnesses.pi_smoke import (
        parse_start_pilot_active_extensions,
        smoke_check_pi_rpc_extensions,
    )

    signing_key = ""
    cap_token = ""
    try:
        env_path = pilot_dir / "pilot-env.json"
        env_data = load_pilot_env(env_path, default={})
        signing_key = str(
            env_data.get("PULSAR_GATEWAY_SIGNING_KEY")
            or os.environ.get("PULSAR_GATEWAY_SIGNING_KEY")
            or ""
        ).strip()
        if not signing_key:
            raise RuntimeError(f"missing PULSAR_GATEWAY_SIGNING_KEY in {env_path}")

        gw_url = (
            str(gateway_url or env_data.get("PULSAR_TOOL_GATEWAY_URL") or "http://127.0.0.1:8891").strip()
            or "http://127.0.0.1:8891"
        )
        all_locks = _collect_preflight_smoke_locks(pilot_dir)
        cap_token = _mint_cap_token(
            signing_key=signing_key,
            run_id="preflight-pi-smoke",
            principal="PREFLIGHT_PI_SMOKE",
            unlocked_locks=all_locks,
            roles=["preflight_ro"],
        )
        ext_paths = _resolve_pilot_active_extensions(pilot_dir, parse_start_pilot_active_extensions)
        runner = smoke_runner or smoke_check_pi_rpc_extensions
        raw_res = runner(
            gateway_url=gw_url,
            cap_token=cap_token,
            extension_paths=ext_paths,
            pi_agent_dir=pilot_dir / "agent-home",
            pi_bin=pi_bin,
            timeout_sec=timeout_sec,
        )
        if not isinstance(raw_res, dict):
            raise TypeError(f"pi_extension_smoke returned non-dict result: {type(raw_res).__name__}")
        return _sanitize_pi_smoke_result(raw_res, cap_token, signing_key)
    except Exception as exc:  # noqa: BLE001 — force-redact cap_token & signing_key on any failure path
        safe_msg = _redact_text_secrets(f"{type(exc).__name__}: {exc}", cap_token, signing_key)
        raise RuntimeError(safe_msg) from None


def _evaluate_pi_smoke_result(res: dict[str, Any]) -> str:
    if not isinstance(res, dict):
        raise TypeError(f"pi_extension_smoke returned invalid result: {type(res).__name__}")
    stage = str(res.get("stage") or "unknown")
    collisions = res.get("collisions") or []
    exts = res.get("extensions_loaded") or []
    direct_tools = res.get("gateway_direct_tools") or []
    error = str(res.get("error") or "").strip()
    stderr = str(res.get("stderr") or "").strip()

    if collisions:
        details: list[str] = []
        for item in collisions:
            if isinstance(item, dict):
                tname = str(item.get("tool_name") or "?")
                kind = str(item.get("kind") or "collision")
                sources = ", ".join(str(s) for s in (item.get("sources") or []))
                details.append(f"{tname}({kind}: {sources})")
            else:
                details.append(str(item))
        raise AssertionError(
            f"pi_extension_smoke tool collision(s) [stage={stage}]: {'; '.join(details)}"
        )

    if res.get("ok") is not True:
        reason = error or stderr or "unknown failure"
        raise AssertionError(f"pi_extension_smoke failed [stage={stage}]: {reason}")

    return (
        f"stage={stage} extensions={len(exts)} "
        f"gateway_direct_tools={len(direct_tools)} collisions=0"
    )


def _run_preflight_suite(
    *,
    pulsar_repo: Path | None,
    pilot_dir: Path = DEFAULT_PILOT_DIR,
    sandbox_dir: Path = DEFAULT_SANDBOX_DIR,
    qms_max_ms: int = DEFAULT_QMS_MAX_MS,
    erp_max_ms: int = DEFAULT_ERP_MAX_MS,
    watched_tasks_config: Path | None = None,
    allow_drift_rel: Sequence[str] | None = None,
    git_status_fn: Callable[[Path], list[str]] | None = None,
    drift_fn: Callable[[], dict[str, Any]] | None = None,
    qms_backend_fn: Callable[[], str] | None = None,
    qms_probe_fn: Callable[[], list[dict[str, Any]]] | None = None,
    erp_probe_fn: Callable[[], dict[str, Any]] | None = None,
    sandbox_fn: Callable[[Path, Path], list[CaseResult]] | None = None,
    watched_tasks_fn: Callable[[Path, Path], tuple[int, str, str]] | None = None,
    pi_smoke_fn: Callable[[Path, Path], dict[str, Any]] | None = None,
) -> list[CaseResult]:
    sandbox_dir = _validate_sandbox_dir(sandbox_dir)
    pre_snapshot = _snapshot_pilot_files(pilot_dir)
    allowed_drifts = _normalize_allowed_drift_rels(allow_drift_rel)
    git_check = git_status_fn or _default_git_status_porcelain
    drift_check = drift_fn or _default_drift_check
    qms_backend_check = qms_backend_fn or _default_qms_backend
    qms_probe = qms_probe_fn or _default_qms_probe
    erp_probe = erp_probe_fn or _default_erp_probe
    wt_runner = watched_tasks_fn or _default_watched_tasks_run

    def _pf01_repos_and_drift() -> str:
        if pulsar_repo is None:
            raise RuntimeError("PULSAR_REPO not found")
        nuvo_dirty = git_check(REPO_ROOT)
        pulsar_dirty = git_check(pulsar_repo)
        dirty_errs: list[str] = []
        if nuvo_dirty:
            dirty_errs.append(f"nuvo_agent dirty({len(nuvo_dirty)}): {', '.join(nuvo_dirty[:5])}")
        if pulsar_dirty:
            dirty_errs.append(f"pulsar dirty({len(pulsar_dirty)}): {', '.join(pulsar_dirty[:5])}")

        ok_count, total_count, allowed_hits, disallowed_hits = _evaluate_drift_report(
            drift_check(),
            allowed_drifts,
        )

        if disallowed_hits:
            dirty_errs.append(
                f"disallowed_drift({len(disallowed_hits)}): {', '.join(disallowed_hits[:8])}"
            )
        if dirty_errs:
            raise AssertionError("; ".join(dirty_errs))
        allowed_suffix = f" allowed_drift={allowed_hits}" if allowed_hits else " allowed_drift=[]"
        return (
            f"git_clean=2/2 drift_ok={ok_count}/{total_count}"
            f" non_ok_disallowed=0{allowed_suffix}"
        )

    def _pf02_qms_pytds_ro() -> str:
        resolved = str(qms_backend_check()).strip().lower()
        if resolved != "python":
            raise RuntimeError(
                f"{QMS_PS1_FALLBACK_ALERT} resolve_sql_backend(prefer_readonly=True)="
                f"{resolved!r} (must be 'python'; refusing .ps1 fallback)"
            )
        t0 = time.monotonic()
        rows = qms_probe()
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise RuntimeError(f"QMS read-only probe returned invalid payload: {rows!r}")
        first = rows[0]
        backend = str(first.get("backend") or "").strip().lower()
        if backend != "python":
            raise RuntimeError(
                f"{QMS_PS1_FALLBACK_ALERT} QMS run_sql executed with backend={backend!r} "
                "(must be 'python'; .ps1 fallback is forbidden)"
            )
        if first.get("ok") is not True:
            raise RuntimeError(f"QMS read-only smoke query failed: {first.get('error') or first}")
        qms_rows = first.get("rows")
        if (
            not isinstance(qms_rows, list)
            or not qms_rows
            or not isinstance(qms_rows[0], (list, tuple))
            or not qms_rows[0]
        ):
            raise RuntimeError(f"QMS read-only smoke returned empty rows: {first!r}")
        qms_val = qms_rows[0][0]
        if str(qms_val).strip() != "1":
            raise RuntimeError(f"QMS read-only smoke unexpected value {qms_val!r}, expected 1")
        reported_ms = first.get("ms")
        if isinstance(reported_ms, (int, float)) and not isinstance(reported_ms, bool):
            measured_ms = max(elapsed_ms, int(reported_ms))
        else:
            measured_ms = elapsed_ms
        if measured_ms > qms_max_ms:
            raise RuntimeError(f"QMS read-only latency {measured_ms}ms > limit {qms_max_ms}ms")
        return f"backend=python ok=True val={qms_val} ms={measured_ms} limit={qms_max_ms}ms"

    def _pf03_erp_ro_smoke() -> str:
        t0 = time.monotonic()
        res = erp_probe()
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if not isinstance(res, dict):
            raise TypeError(f"ERP probe returned non-dict: {type(res).__name__}")
        if res.get("ok") is not True:
            raise RuntimeError(f"ERP read-only smoke failed: {res.get('error') or res}")
        rows = res.get("rows")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], (list, tuple)) or not rows[0]:
            raise RuntimeError(f"ERP read-only smoke returned empty rows: {res!r}")
        val = rows[0][0]
        if str(val).strip() != "1":
            raise RuntimeError(f"ERP read-only smoke unexpected value {val!r}, expected 1")
        reported_ms = res.get("ms")
        if isinstance(reported_ms, (int, float)) and not isinstance(reported_ms, bool):
            measured_ms = max(elapsed_ms, int(reported_ms))
        else:
            measured_ms = elapsed_ms
        if measured_ms > erp_max_ms:
            raise RuntimeError(f"ERP read-only latency {measured_ms}ms > limit {erp_max_ms}ms")
        return f"db=newnuvo ok=True val={val} ms={measured_ms} limit={erp_max_ms}ms"

    def _pf04_isolated_sandbox() -> str:
        if pulsar_repo is None:
            raise RuntimeError("PULSAR_REPO not found")
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        if sandbox_fn is not None:
            sb_cases = sandbox_fn(pulsar_repo, sandbox_dir)
        else:
            sb_cases = _run_sandbox_suite(pulsar_repo, sandbox_root=sandbox_dir)
        passed_sb = sum(1 for c in sb_cases if c.ok)
        failed_sb = [f"{c.case_id}:{c.detail}" for c in sb_cases if not c.ok]
        if len(sb_cases) != 4 or failed_sb:
            raise AssertionError(
                f"sandbox gate {passed_sb}/{len(sb_cases)} failed: {'; '.join(failed_sb) or 'unexpected count'}"
            )
        return f"sandbox=4/4 sandbox_dir={sandbox_dir}"

    def _pf05_watched_tasks_dry_run() -> str:
        fallback_note = ""
        if watched_tasks_config is not None:
            cfg_path = watched_tasks_config
        else:
            prod_cfg = pilot_dir / "watched-tasks.json"
            if prod_cfg.is_file():
                cfg_path = prod_cfg
            else:
                cfg_path = REPO_ROOT / "config" / "watched-tasks.example.json"
                fallback_note = " config_fallback=config/watched-tasks.example.json"

        sandbox_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="preflight-wt-", dir=str(sandbox_dir)) as wt_tmp:
            state_path = Path(wt_tmp) / "wt-state.json"
            rc, stdout, stderr = wt_runner(cfg_path, state_path)
            raw_out = (stdout or "").strip()
            if not raw_out:
                raise RuntimeError(
                    f"check_watched_tasks produced empty stdout (rc={rc}): {(stderr or '').strip()[:250]}{fallback_note}"
                )
            try:
                data = json.loads(raw_out)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"check_watched_tasks emitted invalid JSON (rc={rc}): {exc}{fallback_note}"
                ) from exc
            if not isinstance(data, dict):
                raise TypeError(f"check_watched_tasks JSON root not object: {type(data).__name__}")
            if data.get("dry_run") is not True:
                raise AssertionError(f"expected dry_run=True, got {data.get('dry_run')!r}{fallback_note}")
            if data.get("sent") is True or data.get("state_saved") is True or state_path.exists():
                raise AssertionError(
                    f"dry-run side-effect violation: sent={data.get('sent')} "
                    f"state_saved={data.get('state_saved')} state_exists={state_path.exists()}{fallback_note}"
                )
            if rc == 2:
                raise AssertionError(
                    f"rc=2 status={data.get('status')} warning={data.get('warning')}{fallback_note}"
                )
            if rc == 1:
                anomalies = [
                    str(item.get("name") or "?")
                    for item in (data.get("anomalies") or [])
                    if isinstance(item, dict)
                ]
                send_err = data.get("send_error")
                extra = f" send_error={send_err}" if send_err else ""
                raise AssertionError(
                    f"rc=1 faulty_tasks={anomalies}{extra}{fallback_note}"
                )
            if rc != 0:
                raise AssertionError(f"unexpected rc={rc} status={data.get('status')}{fallback_note}")
            if data.get("ok") is not True:
                raise AssertionError(f"rc=0 but report.ok={data.get('ok')!r}{fallback_note}")
            healthy_cnt = len(data.get("healthy") or [])
            opt_cnt = len(data.get("optional_missing") or [])
            return (
                f"rc=0 dry_run=True checked={data.get('checked', 0)} "
                f"healthy={healthy_cnt} optional_missing={opt_cnt} config={cfg_path.name}{fallback_note}"
            )

    def _pf06_pilot_zero_pollution() -> str:
        post_snapshot = _snapshot_pilot_files(pilot_dir)
        diffs = _diff_pilot_snapshots(pre_snapshot, post_snapshot)
        if diffs:
            raise AssertionError(f"pilot_dir mutated during preflight: {', '.join(diffs)}")
        existing = sum(1 for meta in pre_snapshot.values() if meta["exists"])
        return f"unchanged={len(pre_snapshot)}/{len(pre_snapshot)} existing={existing}"

    def _pf07_pi_extension_smoke() -> str:
        if pulsar_repo is None:
            raise RuntimeError("PULSAR_REPO not found")
        if pi_smoke_fn is not None:
            res = pi_smoke_fn(pulsar_repo, pilot_dir)
        else:
            res = _default_pi_extension_smoke(pulsar_repo, pilot_dir)
        return _evaluate_pi_smoke_result(res)

    pf01_res = _run_case("PF01", "Dual-repo clean & prod drift allowlist", "preflight", _pf01_repos_and_drift)
    pf02_res = _run_case("PF02", "QMS Python pytds RO smoke (no .ps1 fallback)", "preflight", _pf02_qms_pytds_ro)
    pf03_res = _run_case("PF03", "ERP newnuvo RO smoke via canonical _erp_pipe", "preflight", _pf03_erp_ro_smoke)
    pf04_res = _run_case("PF04", "Isolated sandbox gateway 4/4 safety gate", "preflight", _pf04_isolated_sandbox)
    pf05_res = _run_case("PF05", "check_watched_tasks --dry-run smoke", "preflight", _pf05_watched_tasks_dry_run)
    # Run PF07 before PF06 post-snapshot so any pilot_dir mutation caused by real `pi --mode rpc`
    # loading is detected by PF06, while preserving PF01..PF07 display ordering.
    pf07_res = _run_case("PF07", "pi_extension_smoke (gateway collisions & pi rpc load)", "preflight", _pf07_pi_extension_smoke)
    pf06_res = _run_case("PF06", "Production pilot_dir zero-pollution snapshot", "preflight", _pf06_pilot_zero_pollution)
    return [pf01_res, pf02_res, pf03_res, pf04_res, pf05_res, pf06_res, pf07_res]


def run_acceptance(
    mode: str,
    *,
    pulsar_repo: str = "",
    pilot_dir: Path = DEFAULT_PILOT_DIR,
    sandbox_dir: Path = DEFAULT_SANDBOX_DIR,
    qms_max_ms: int = DEFAULT_QMS_MAX_MS,
    erp_max_ms: int = DEFAULT_ERP_MAX_MS,
    watched_tasks_config: Path | None = None,
    allow_drift_rel: Sequence[str] | None = None,
) -> dict[str, Any]:
    pr = _find_pulsar_repo(pulsar_repo)
    if mode == "offline":
        cases = [
            _run_case("S01", "Base64 group ID staging & cross-conv isolation", "offline", lambda: _s01_b64_group_staging(pr)),
            _run_case("S02", "Mid-turn steer drain & history attachment staging", "offline", lambda: _s02_mid_turn_steer_staging(pr)),
            _run_case("S03", "Pi session rotation (250K/30m/500K/0) & jsonl recall", "offline", lambda: _s03_pi_session_rotation_and_recall(pr)),
            _run_case("S04", "Prompt require_locks gating & gateway deferral example", "offline", lambda: _s04_context_budget_and_deferral(pr)),
            _run_case("S05", "Half-A4 e-invoice normalization & tax stamp bake", "offline", _s05_half_a4_invoice_stamp_bake),
            _run_case("S06", "erp_kit_check NUVOSQL/1004/30d/canonical dj_no", "offline", _s06_erp_kit_check_dedup_and_guards),
            _run_case("S07", "erp_query empty SO detection (exported & inline)", "offline", _s07_erp_so_to_plan_hint),
            _run_case("S08", "ERP tx-plan 2500/2MB & Chinese_PRC_BIN parity", "offline", _s08_erp_tx_plan_sql_parity),
            _run_case("S09", "QMS QA draft maj/min mismatch warning (162 lines)", "offline", _s09_qms_qa_defect_and_update),
            _run_case("S10", "QMS patrol PS 5.1 StrictMode array unwrapping", "offline", _s10_qms_patrol_strictmode_array),
            _run_case("S11", "QMS process repair segment-only plan guard", "offline", _s11_qms_process_repair_segment),
            _run_case("S12", "Identity SSOT rejects bare-string & missing binding", "offline", _s12_identity_ssot_and_binding),
            _run_case("S13", "part_search redact_secrets preserves safe errors", "offline", _s13_part_search_jop_redaction),
            _run_case("S14", "Track A daemon watchdog parsing rejects bad inputs", "offline", _s14_track_a_watchdog_parse),
        ]
    elif mode == "sandbox":
        cases = _run_sandbox_suite(pr) if pr is not None else [CaseResult("SB00", "Locate Pulsar repo", "sandbox", False, "PULSAR_REPO not found")]
    elif mode == "live-ro":
        cases = _run_live_ro_suite(pilot_dir, allow_drift_rel=allow_drift_rel)
    elif mode == "preflight":
        cases = _run_preflight_suite(
            pulsar_repo=pr,
            pilot_dir=pilot_dir,
            sandbox_dir=sandbox_dir,
            qms_max_ms=qms_max_ms,
            erp_max_ms=erp_max_ms,
            watched_tasks_config=watched_tasks_config,
            allow_drift_rel=allow_drift_rel,
        )
    else:
        raise ValueError(f"unsupported mode: {mode}")
    passed = sum(1 for c in cases if c.ok)
    failed = len(cases) - passed
    return {"ok": failed == 0, "mode": mode, "passed": passed, "failed": failed, "total": len(cases), "pulsar_repo": str(pr) if pr else None, "cases": [asdict(c) for c in cases]}


def _format_case_line(case: dict[str, Any]) -> str:
    detail = str(case.get("detail") or "")
    if case.get("ok"):
        prefix = "[PASS]"
    elif QMS_PS1_FALLBACK_ALERT in detail:
        prefix = "[FAIL][RED-ALERT]"
    else:
        prefix = "[FAIL]"
    return f"{prefix} {case['case_id']} {case['title']} ({case['ms']}ms) — {detail}"


def _configure_utf8_stdio(
    stdout: Any | None = None,
    stderr: Any | None = None,
) -> None:
    """Safely switch stdout/stderr to UTF-8 with replacement on Windows GBK consoles."""
    for stream in (
        sys.stdout if stdout is None else stdout,
        sys.stderr if stderr is None else stderr,
    ):
        try:
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf):
                reconf(encoding="utf-8", errors="replace")
        except (OSError, ValueError, AttributeError):
            continue


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    ap = argparse.ArgumentParser(description="NuVo sandbox, live-ro & preflight acceptance suite")
    ap.add_argument("--mode", choices=("offline", "sandbox", "live-ro", "preflight"), default="offline")
    ap.add_argument("--pulsar-repo", default="", help="Path to pulsar repository checkout")
    ap.add_argument("--pilot-dir", default=str(DEFAULT_PILOT_DIR), help="NuVo pilot dir (live-ro / preflight)")
    ap.add_argument("--sandbox-dir", default=str(DEFAULT_SANDBOX_DIR), help="Isolated sandbox dir (preflight)")
    ap.add_argument("--qms-max-ms", type=int, default=DEFAULT_QMS_MAX_MS, help="Max QMS RO smoke latency in ms (preflight)")
    ap.add_argument("--erp-max-ms", type=int, default=DEFAULT_ERP_MAX_MS, help="Max ERP RO smoke latency in ms (preflight)")
    ap.add_argument(
        "--watched-tasks-config",
        default="",
        help="Override watched-tasks.json path for PF05 (defaults to <pilot-dir>/watched-tasks.json then config/watched-tasks.example.json)",
    )
    ap.add_argument(
        "--allow-drift-rel",
        action="append",
        default=None,
        help="Repo-relative path allowed to drift in PF01 / LR06 (repeatable; defaults to skills/project-follow-up/SKILL.md)",
    )
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args(argv)
    report = run_acceptance(
        args.mode,
        pulsar_repo=args.pulsar_repo,
        pilot_dir=Path(args.pilot_dir),
        sandbox_dir=Path(args.sandbox_dir),
        qms_max_ms=args.qms_max_ms,
        erp_max_ms=args.erp_max_ms,
        watched_tasks_config=Path(args.watched_tasks_config) if args.watched_tasks_config else None,
        allow_drift_rel=args.allow_drift_rel,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for c in report["cases"]:
            print(_format_case_line(c))
        print(f"Summary: mode={report['mode']} passed={report['passed']}/{report['total']} failed={report['failed']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
