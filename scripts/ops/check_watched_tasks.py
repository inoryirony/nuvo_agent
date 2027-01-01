#!/usr/bin/env python3
"""Watched Windows Scheduled Tasks inspector and cooldown-guarded DingTalk alerter.

Evaluates a watched-tasks JSON configuration against either a supplied task
snapshot (`--input-json <path|->`) or live Windows Task Scheduler queries
(`Get-ScheduledTask` / `Get-ScheduledTaskInfo`), then sends deduplicated
DingTalk robot alerts via `adapters._dingtalk` with persistent cooldown state
and automatic recovery clearing.

Pure Python 3.11+ stdlib + shared repo helpers (`adapters._dingtalk`,
`adapters._pilot_env`).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from adapters import _dingtalk  # noqa: E402
from adapters._pilot_env import DEFAULT_PILOT_ENV_PATH, load_pilot_env  # noqa: E402

CST = dt.timezone(dt.timedelta(hours=8))
SCHED_S_TASK_RUNNING = 267009  # 0x41301
DEFAULT_ALLOWED_RESULTS: tuple[int, ...] = (0, SCHED_S_TASK_RUNNING)
DEFAULT_COOLDOWN_MINUTES = 240.0
DEFAULT_CONFIG_FILE = Path(r"D:\work\erp-pilot\watched-tasks.json")
DEFAULT_STATE_FILE = Path(r"D:\work\erp-state\watched-tasks-alert-state.json")

_MS_DATE_RE = re.compile(r"^/Date\((-?\d+)(?:[+-]\d{4})?\)/$")
_PLACEHOLDER_RE = re.compile(r"^<[^<>]+>$")
_DM_BATCH_SIZE = 20

_WIN_QUERY_PS1 = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch { }
$raw = [Console]::In.ReadToEnd().TrimStart([char]0xFEFF)
$names = @()
if (-not [string]::IsNullOrWhiteSpace($raw)) {
    $parsed = $raw | ConvertFrom-Json
    $names = @($parsed)
}
$out = New-Object System.Collections.Generic.List[object]
foreach ($taskName in $names) {
    $nameStr = ([string]$taskName).Trim()
    if ([string]::IsNullOrWhiteSpace($nameStr)) { continue }
    $entry = [pscustomobject]@{
        name = $nameStr
        exists = $false
        enabled = $null
        state = $null
        last_task_result = $null
        last_run_time = $null
        next_run_time = $null
        query_error = $null
    }
    try {
        $task = Get-ScheduledTask -TaskName $nameStr -ErrorAction SilentlyContinue | Select-Object -First 1
        $info = Get-ScheduledTaskInfo -TaskName $nameStr -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($null -ne $task -or $null -ne $info) {
            $entry.exists = $true
        }
        if ($null -ne $task) {
            $entry.state = [string]$task.State
            if ($null -ne $task.Settings -and $null -ne $task.Settings.Enabled) {
                $entry.enabled = [bool]$task.Settings.Enabled
            } else {
                $entry.enabled = ([string]$task.State -ne 'Disabled')
            }
        }
        if ($null -ne $info) {
            $entry.last_task_result = [int64]$info.LastTaskResult
            if ($null -ne $info.LastRunTime -and $info.LastRunTime -ne [DateTime]::MinValue -and $info.LastRunTime.Year -ge 2000) {
                $entry.last_run_time = $info.LastRunTime.ToString('o')
            }
            if ($null -ne $info.NextRunTime -and $info.NextRunTime -ne [DateTime]::MinValue -and $info.NextRunTime.Year -ge 2000) {
                $entry.next_run_time = $info.NextRunTime.ToString('o')
            }
        }
    } catch {
        $entry.query_error = $_.Exception.Message
    }
    $out.Add($entry)
}
if ($out.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject @($out.ToArray()) -Compress -Depth 4 }
"""


def _now_cst() -> dt.datetime:
    return dt.datetime.now(CST)


def parse_result_code(value: Any) -> int | None:
    """Parse an integer or hex/decimal string Windows Task Scheduler result code."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text, 0)
    except ValueError:
        return None


def parse_task_time(value: Any, *, default_tz: dt.tzinfo = CST) -> dt.datetime | None:
    """Parse ISO-8601 or WinPS `/Date(ms)/` timestamps into timezone-aware datetimes.

    Timestamps with year < 2000 (e.g. Task Scheduler sentinel `1899-12-30` /
    `0001-01-01`) are treated as never-run (`None`).
    """
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        parsed = value if value.tzinfo is not None else value.replace(tzinfo=default_tz)
        return None if parsed.year < 2000 else parsed
    text = str(value).strip()
    if not text:
        return None
    ms_match = _MS_DATE_RE.match(text)
    if ms_match:
        epoch_ms = int(ms_match.group(1))
        parsed = dt.datetime.fromtimestamp(epoch_ms / 1000.0, tz=dt.UTC).astimezone(default_tz)
        return None if parsed.year < 2000 else parsed
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_tz)
    return None if parsed.year < 2000 else parsed


def _parse_positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def resolve_config_path(
    explicit: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    env = os.environ if environ is None else environ
    if explicit is not None and str(explicit).strip():
        return Path(str(explicit).strip())
    env_val = (env.get("NUVO_WATCHED_TASKS_FILE") or "").strip()
    if env_val:
        return Path(env_val)
    return DEFAULT_CONFIG_FILE


def resolve_state_path(
    explicit: str | Path | None = None,
    config: Mapping[str, Any] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    env = os.environ if environ is None else environ
    if explicit is not None and str(explicit).strip():
        return Path(str(explicit).strip())
    env_val = (env.get("NUVO_WATCHED_TASKS_STATE_FILE") or "").strip()
    if env_val:
        return Path(env_val)
    if config:
        for key in ("state_path", "state_file"):
            cfg_val = str(config.get(key) or "").strip()
            if cfg_val:
                return Path(cfg_val)
    return DEFAULT_STATE_FILE


def _normalize_snapshot_item(item: Mapping[str, Any], fallback_name: str = "") -> dict[str, Any]:
    name = str(item.get("name") or item.get("TaskName") or fallback_name or "").strip()
    raw_exists = item.get("exists")
    exists = True if raw_exists is None else bool(raw_exists)
    raw_state = item.get("state") if "state" in item else item.get("State")
    raw_enabled = item.get("enabled") if "enabled" in item else item.get("Enabled")
    if raw_enabled is None and isinstance(item.get("Settings"), Mapping):
        raw_enabled = item["Settings"].get("Enabled")
    raw_result = (
        item["last_task_result"]
        if "last_task_result" in item
        else item.get("LastTaskResult")
    )
    raw_last_run = (
        item["last_run_time"]
        if "last_run_time" in item
        else item.get("LastRunTime")
    )
    raw_next_run = (
        item["next_run_time"]
        if "next_run_time" in item
        else item.get("NextRunTime")
    )
    query_error = str(item.get("query_error") or item.get("error") or "").strip()
    return {
        "name": name,
        "exists": exists,
        "enabled": raw_enabled if isinstance(raw_enabled, bool) else None,
        "state": raw_state,
        "last_task_result": parse_result_code(raw_result),
        "last_run_time": raw_last_run,
        "next_run_time": raw_next_run,
        "query_error": query_error or None,
    }


def normalize_snapshots(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize supported JSON snapshot shapes into a `{task_name: snapshot}` map."""
    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for elem in raw:
            if isinstance(elem, Mapping):
                items.append(_normalize_snapshot_item(elem))
    elif isinstance(raw, Mapping):
        seq = None
        for key in ("tasks", "snapshots", "items"):
            val = raw.get(key)
            if isinstance(val, list):
                seq = val
                break
            if isinstance(val, Mapping) and ("name" in val or "TaskName" in val):
                seq = [val]
                break
        if seq is not None:
            for elem in seq:
                if isinstance(elem, Mapping):
                    items.append(_normalize_snapshot_item(elem))
        elif "name" in raw or "TaskName" in raw:
            items.append(_normalize_snapshot_item(raw))
        else:
            for key, val in raw.items():
                if isinstance(val, Mapping):
                    items.append(_normalize_snapshot_item(val, fallback_name=str(key)))
    else:
        raise TypeError("snapshot JSON must be a list or object")

    by_name: dict[str, dict[str, Any]] = {}
    for snap in items:
        if snap["name"]:
            by_name[snap["name"]] = snap
    return by_name


def load_snapshots_from_json(source: str | Path) -> dict[str, dict[str, Any]]:
    """Load task snapshots from a JSON file path or `'-'` (stdin)."""
    if str(source).strip() == "-":
        raw_text = sys.stdin.read()
    else:
        path = Path(source)
        raw_text = path.read_text(encoding="utf-8-sig")
    if not raw_text.strip():
        return {}
    parsed = json.loads(raw_text)
    return normalize_snapshots(parsed)


def query_windows_scheduled_tasks(
    task_names: Sequence[str],
    *,
    timeout_s: float = 30.0,
) -> dict[str, dict[str, Any]]:
    """Query Windows Task Scheduler for `task_names` via PowerShell (`-EncodedCommand`)."""
    if sys.platform != "win32":
        raise RuntimeError(
            "live Task Scheduler query is only supported on Windows; pass --input-json on non-Windows hosts"
        )
    encoded = base64.b64encode(_WIN_QUERY_PS1.encode("utf-16-le")).decode("ascii")
    stdin_payload = json.dumps(list(task_names), ensure_ascii=True)
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[:400]
        raise RuntimeError(f"PowerShell Get-ScheduledTaskInfo failed (rc={proc.returncode}): {err}")
    raw_out = (proc.stdout or "").lstrip("\ufeff").strip()
    if not raw_out:
        return {}
    return normalize_snapshots(json.loads(raw_out))


def _is_snapshot_disabled(snapshot: Mapping[str, Any]) -> bool:
    if snapshot.get("enabled") is False:
        return True
    state = snapshot.get("state")
    if isinstance(state, str) and state.strip().lower() == "disabled":
        return True
    return isinstance(state, int) and not isinstance(state, bool) and state == 1


def _parse_allowed_results(task_cfg: Mapping[str, Any]) -> list[int]:
    raw = task_cfg.get("allowed_results")
    if isinstance(raw, list) and raw:
        parsed: list[int] = []
        for elem in raw:
            code = parse_result_code(elem)
            if code is not None and code not in parsed:
                parsed.append(code)
        if parsed:
            return parsed
    return list(DEFAULT_ALLOWED_RESULTS)


def evaluate_task(
    task_cfg: Mapping[str, Any],
    snapshot: Mapping[str, Any] | None,
    *,
    now: dt.datetime,
) -> dict[str, Any]:
    """Evaluate one configured task against its runtime snapshot."""
    name = str(task_cfg.get("name") or "").strip()
    optional = bool(task_cfg.get("optional", False))
    max_age_hours = _parse_positive_float(task_cfg.get("max_age_hours"))
    if max_age_hours is None:
        max_age_hours = _parse_positive_float(task_cfg.get("max_stale_hours"))
    allowed_results = _parse_allowed_results(task_cfg)

    base: dict[str, Any] = {
        "name": name,
        "optional": optional,
        "max_age_hours": max_age_hours,
        "allowed_results": allowed_results,
        "exists": False,
        "enabled": None,
        "state": None,
        "last_task_result": None,
        "last_run_time": None,
        "age_hours": None,
        "running": False,
        "reasons": [],
        "signature": "",
        "status": "ok",
    }

    if snapshot is None or not snapshot.get("exists", True):
        if optional:
            base["status"] = "optional_missing"
            return base
        base["status"] = "anomaly"
        base["reasons"] = [
            {"code": "missing", "detail": f"计划任务 {name} 缺失（未在任务计划程序中找到）"}
        ]
        base["signature"] = "missing"
        return base

    base["exists"] = True
    base["enabled"] = snapshot.get("enabled")
    base["state"] = snapshot.get("state")

    reasons: list[dict[str, Any]] = []
    query_error = str(snapshot.get("query_error") or "").strip()
    if query_error:
        reasons.append({"code": "query_error", "detail": f"查询失败: {query_error}"})

    if _is_snapshot_disabled(snapshot):
        state_label = snapshot.get("state") if snapshot.get("state") is not None else "Disabled"
        reasons.append({"code": "disabled", "detail": f"任务已禁用 (state={state_label})"})

    last_result = parse_result_code(snapshot.get("last_task_result"))
    base["last_task_result"] = last_result
    base["running"] = last_result == SCHED_S_TASK_RUNNING
    if last_result is not None and last_result not in allowed_results:
        reasons.append(
            {
                "code": "failed_result",
                "result_code": last_result,
                "detail": (
                    f"上次运行返回异常退出码 LastTaskResult={last_result} "
                    f"(允许: {allowed_results})"
                ),
            }
        )

    tz = now.tzinfo or CST
    last_run_dt = parse_task_time(snapshot.get("last_run_time"), default_tz=tz)
    if last_run_dt is not None:
        base["last_run_time"] = last_run_dt.isoformat()
        age_hours = max(
            0.0,
            (now.astimezone(dt.UTC) - last_run_dt.astimezone(dt.UTC)).total_seconds()
            / 3600.0,
        )
        base["age_hours"] = round(age_hours, 2)
    else:
        age_hours = None

    if max_age_hours is not None:
        if last_run_dt is None:
            reasons.append(
                {
                    "code": "never_run",
                    "max_age_hours": max_age_hours,
                    "detail": f"任务从未运行 (max_age_hours={max_age_hours:g})",
                }
            )
        elif age_hours is not None and age_hours > max_age_hours:
            reasons.append(
                {
                    "code": "stale",
                    "age_hours": round(age_hours, 2),
                    "max_age_hours": max_age_hours,
                    "detail": (
                        f"超期未运行: 距上次运行 {age_hours:.1f}h > 上限 {max_age_hours:g}h "
                        f"(last_run={last_run_dt.isoformat()})"
                    ),
                }
            )

    if reasons:
        sig_tokens: list[str] = []
        for r in reasons:
            if r["code"] == "failed_result":
                sig_tokens.append(f"failed_result:{r['result_code']}")
            else:
                sig_tokens.append(str(r["code"]))
        base["reasons"] = reasons
        base["signature"] = "+".join(sorted(set(sig_tokens)))
        base["status"] = "anomaly"
    return base


def load_alert_state(state_path: Path) -> tuple[dict[str, Any], str]:
    """Load persisted alert cooldown state; tolerate missing or corrupt files gracefully."""
    empty: dict[str, Any] = {"version": 1, "updated_at": None, "active_alerts": {}}
    if not state_path.is_file():
        return empty, ""
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return empty, f"alert state unreadable ({state_path}): {exc}"
    if not isinstance(raw, dict):
        return empty, f"alert state root not object ({state_path})"
    active = raw.get("active_alerts")
    if not isinstance(active, dict):
        active = {}
    cleaned_active = {str(k): dict(v) for k, v in active.items() if isinstance(v, dict)}
    return {
        "version": 1,
        "updated_at": raw.get("updated_at"),
        "active_alerts": cleaned_active,
    }, ""


def save_alert_state_atomic(state_path: Path, state: Mapping[str, Any]) -> None:
    """Atomically write alert cooldown state JSON to disk."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{state_path.name}.",
        suffix=".tmp",
        dir=str(state_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp_path, state_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _parse_target_items(raw: Any) -> list[str]:
    out: list[str] = []
    if raw is None:
        return out
    if isinstance(raw, str):
        for part in re.split(r"[,;\s]+", raw.strip()):
            tok = part.strip()
            if tok and not _PLACEHOLDER_RE.match(tok):
                out.append(tok)
        return out
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        for elem in raw:
            if isinstance(elem, str):
                out.extend(_parse_target_items(elem))
            elif isinstance(elem, Mapping):
                for k in ("userId", "user_id", "openConversationId", "open_conversation_id", "id"):
                    val = str(elem.get(k) or "").strip()
                    if val and not _PLACEHOLDER_RE.match(val):
                        out.append(val)
                        break
    return out


def resolve_pilot_env_path(
    explicit: str | Path | None = None,
    config: Mapping[str, Any] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    env = os.environ if environ is None else environ
    if explicit is not None and str(explicit).strip():
        return Path(str(explicit).strip())
    env_val = (env.get("NUVO_PILOT_ENV_FILE") or "").strip()
    if env_val:
        return Path(env_val)
    if config:
        cfg_val = str(config.get("pilot_env_file") or "").strip()
        if cfg_val:
            return Path(cfg_val)
    if sys.platform == "win32" and DEFAULT_PILOT_ENV_PATH.is_file():
        return DEFAULT_PILOT_ENV_PATH
    return None


def resolve_credentials(
    pilot_env: Mapping[str, Any] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    env = os.environ if environ is None else environ
    cid = (env.get("DWS_CLIENT_ID") or "").strip()
    csec = (env.get("DWS_CLIENT_SECRET") or "").strip()
    if cid and csec:
        return cid, csec
    if pilot_env:
        cid = cid or str(pilot_env.get("DWS_CLIENT_ID") or "").strip()
        csec = csec or str(pilot_env.get("DWS_CLIENT_SECRET") or "").strip()
    return cid, csec


def resolve_alert_targets(
    explicit_targets: Sequence[str] | None = None,
    config: Mapping[str, Any] | None = None,
    pilot_env: Mapping[str, Any] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """Resolve DingTalk DM userIds and group openConversationIds (`cid...`)."""
    env = os.environ if environ is None else environ
    raw_targets: list[str] = []
    if explicit_targets:
        raw_targets = _parse_target_items(explicit_targets)
    if not raw_targets:
        for env_key in ("NUVO_WATCHED_TASKS_ALERT_TARGETS", "NUVO_OPS_ALERT_TARGETS"):
            raw_targets = _parse_target_items(env.get(env_key))
            if raw_targets:
                break
    if not raw_targets and config:
        for cfg_key in ("alert_targets", "recipients", "notify_users", "notify_groups"):
            raw_targets.extend(_parse_target_items(config.get(cfg_key)))
    if not raw_targets:
        raw_targets = _parse_target_items(env.get("NUVO_OA_APPROVAL_ADMIN_UIDS"))
    if not raw_targets and pilot_env:
        for key in (
            "NUVO_WATCHED_TASKS_ALERT_TARGETS",
            "NUVO_OPS_ALERT_TARGETS",
            "NUVO_OA_APPROVAL_ADMIN_UIDS",
        ):
            raw_targets = _parse_target_items(pilot_env.get(key))
            if raw_targets:
                break

    dm_ids: list[str] = []
    group_ids: list[str] = []
    seen: set[str] = set()
    for target in raw_targets:
        if target in seen:
            continue
        seen.add(target)
        if target.startswith("cid"):
            group_ids.append(target)
        else:
            dm_ids.append(target)
    return dm_ids, group_ids


def build_notification_payload(
    alerts: Sequence[Mapping[str, Any]],
    recoveries: Sequence[Mapping[str, Any]],
    *,
    host: str,
    checked_at: dt.datetime,
    config_path: str,
    cooldown_minutes: float,
    dm_user_ids: Sequence[str],
    group_conversation_ids: Sequence[str],
) -> dict[str, Any]:
    """Build the DingTalk `sampleMarkdown` notification payload (no Markdown tables)."""
    ts_str = checked_at.astimezone(CST).strftime("%Y-%m-%d %H:%M:%S CST")
    if alerts and recoveries:
        title = f"[NuVo定时任务巡检] {len(alerts)} 项异常 / {len(recoveries)} 项恢复"
    elif alerts:
        title = f"[NuVo定时任务告警] {len(alerts)} 项任务异常"
    else:
        title = f"[NuVo定时任务恢复] {len(recoveries)} 项任务已恢复"

    lines: list[str] = [
        f"### {title}",
        f"- 主机：{host}",
        f"- 巡检时间：{ts_str}",
        f"- 配置文件：{config_path}",
    ]
    if alerts:
        lines.append("")
        lines.append(f"**异常任务（同类异常冷却期 {cooldown_minutes:g} 分钟）**")
        for item in alerts:
            detail = "；".join(str(r.get("detail") or r.get("code")) for r in item.get("reasons") or [])
            lines.append(f"- **{item['name']}**：{detail}")
    if recoveries:
        lines.append("")
        lines.append("**已恢复正常（冷却记录已自动清除）**")
        for rec in recoveries:
            prev_sig = rec.get("previous_signature") or "-"
            last_run = rec.get("last_run_time") or "-"
            lines.append(
                f"- **{rec['name']}**：已恢复正常（原异常={prev_sig}，上次运行={last_run}）"
            )

    text = "\n".join(lines)
    return {
        "msg_key": "sampleMarkdown",
        "msg_param": {"title": title, "text": text},
        "dm_user_ids": list(dm_user_ids),
        "group_conversation_ids": list(group_conversation_ids),
        "alert_tasks": [str(a["name"]) for a in alerts],
        "recovery_tasks": [str(r["name"]) for r in recoveries],
    }


def send_dingtalk_notification(
    payload: Mapping[str, Any],
    *,
    client_id: str,
    client_secret: str,
) -> dict[str, Any]:
    """Send the built notification via shared `adapters._dingtalk` helpers."""
    dm_ids = list(payload.get("dm_user_ids") or [])
    group_ids = list(payload.get("group_conversation_ids") or [])
    if not dm_ids and not group_ids:
        raise ValueError("未配置钉钉告警接收人（alert_targets / NUVO_WATCHED_TASKS_ALERT_TARGETS / NUVO_OA_APPROVAL_ADMIN_UIDS）")

    msg_key = str(payload.get("msg_key") or "sampleMarkdown")
    msg_param = dict(payload.get("msg_param") or {})
    token = _dingtalk.get_access_token(client_id, client_secret)

    dm_sent = 0
    dm_responses: list[dict[str, Any]] = []
    invalid_staff_ids: list[str] = []
    errors: list[str] = []
    for idx in range(0, len(dm_ids), _DM_BATCH_SIZE):
        batch = dm_ids[idx : idx + _DM_BATCH_SIZE]
        try:
            resp = _dingtalk.send_robot_dm(token, client_id, batch, msg_key, msg_param)
        except _dingtalk.DingTalkError as exc:
            errors.append(f"dm({','.join(batch)}): {_dingtalk.redact_dingtalk_text(str(exc))}")
            continue
        dm_responses.append(resp)
        batch_invalid: list[str] = []
        for bad in resp.get("invalidStaffIdList") or []:
            bad_s = str(bad)
            batch_invalid.append(bad_s)
            if bad_s not in invalid_staff_ids:
                invalid_staff_ids.append(bad_s)
        batch_valid = len([u for u in batch if u not in batch_invalid])
        dm_sent += batch_valid
        if batch_valid == 0 and batch_invalid:
            errors.append(f"dm({','.join(batch)}): 接收人全部无效({batch_invalid})")

    group_responses: list[dict[str, Any]] = []
    for gid in group_ids:
        try:
            resp = _dingtalk.send_robot_group(token, client_id, gid, msg_key, msg_param)
        except _dingtalk.DingTalkError as exc:
            errors.append(f"group({gid}): {_dingtalk.redact_dingtalk_text(str(exc))}")
            continue
        group_responses.append(resp)

    return {
        "dm_sent": dm_sent,
        "group_sent": len(group_responses),
        "invalid_staff_ids": invalid_staff_ids,
        "errors": errors,
        "dm_responses": dm_responses,
        "group_responses": group_responses,
    }


def check_watched_tasks(
    *,
    config_path: str | Path | None = None,
    snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    input_json: str | Path | None = None,
    state_path: str | Path | None = None,
    pilot_env_file: str | Path | None = None,
    targets: Sequence[str] | None = None,
    cooldown_minutes: float | None = None,
    notify_on_recovery: bool | None = None,
    dry_run: bool = False,
    now: dt.datetime | None = None,
    host: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run one complete watched-tasks evaluation, cooldown/recovery check, and alert cycle."""
    env = os.environ if environ is None else environ
    check_now = (now if now is not None else _now_cst())
    if check_now.tzinfo is None:
        check_now = check_now.replace(tzinfo=CST)
    now_iso = check_now.isoformat()
    host_name = host or socket.gethostname()

    cfg_path = resolve_config_path(config_path, environ=env)
    if not cfg_path.is_file():
        return {
            "ok": False,
            "status": "config_missing",
            "checked_at": now_iso,
            "host": host_name,
            "config_path": str(cfg_path),
            "warning": (
                f"watched-tasks 配置文件不存在: {cfg_path}（已拒绝静默跳过；"
                "请复制 config/watched-tasks.example.json 或设置 NUVO_WATCHED_TASKS_FILE）"
            ),
            "dry_run": bool(dry_run),
            "checked": 0,
            "healthy": [],
            "optional_missing": [],
            "anomalies": [],
            "alerts_to_send": [],
            "suppressed": [],
            "recoveries": [],
            "cleared_cooldowns": [],
            "sent": False,
            "send_error": None,
            "payload": None,
        }

    try:
        cfg_raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "status": "config_invalid",
            "checked_at": now_iso,
            "host": host_name,
            "config_path": str(cfg_path),
            "warning": f"watched-tasks 配置文件解析失败 ({cfg_path}): {exc}",
            "dry_run": bool(dry_run),
            "checked": 0,
            "healthy": [],
            "optional_missing": [],
            "anomalies": [],
            "alerts_to_send": [],
            "suppressed": [],
            "recoveries": [],
            "cleared_cooldowns": [],
            "sent": False,
            "send_error": None,
            "payload": None,
        }

    if not isinstance(cfg_raw, dict) or not isinstance(cfg_raw.get("tasks"), list):
        return {
            "ok": False,
            "status": "config_invalid",
            "checked_at": now_iso,
            "host": host_name,
            "config_path": str(cfg_path),
            "warning": f"watched-tasks 配置文件缺少 tasks 数组: {cfg_path}",
            "dry_run": bool(dry_run),
            "checked": 0,
            "healthy": [],
            "optional_missing": [],
            "anomalies": [],
            "alerts_to_send": [],
            "suppressed": [],
            "recoveries": [],
            "cleared_cooldowns": [],
            "sent": False,
            "send_error": None,
            "payload": None,
        }

    task_defs = [t for t in cfg_raw["tasks"] if isinstance(t, Mapping) and str(t.get("name") or "").strip()]
    task_names = [str(t["name"]).strip() for t in task_defs]

    eff_cooldown = (
        _parse_positive_float(cooldown_minutes)
        or _parse_positive_float(cfg_raw.get("cooldown_minutes"))
        or DEFAULT_COOLDOWN_MINUTES
    )
    eff_notify_recovery = (
        bool(notify_on_recovery)
        if notify_on_recovery is not None
        else bool(cfg_raw.get("notify_on_recovery", True))
    )
    eff_state_path = resolve_state_path(state_path, cfg_raw, environ=env)

    snap_map: dict[str, dict[str, Any]]
    if snapshots is not None:
        snap_map = {str(k): _normalize_snapshot_item(v, fallback_name=str(k)) for k, v in snapshots.items()}
    elif input_json is not None and str(input_json).strip():
        try:
            snap_map = load_snapshots_from_json(input_json)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
            return {
                "ok": False,
                "status": "snapshot_error",
                "checked_at": now_iso,
                "host": host_name,
                "config_path": str(cfg_path),
                "state_path": str(eff_state_path),
                "warning": f"读取任务快照失败 ({input_json}): {exc}",
                "dry_run": bool(dry_run),
                "checked": 0,
                "healthy": [],
                "optional_missing": [],
                "anomalies": [],
                "alerts_to_send": [],
                "suppressed": [],
                "recoveries": [],
                "cleared_cooldowns": [],
                "sent": False,
                "send_error": None,
                "payload": None,
            }
    else:
        try:
            snap_map = query_windows_scheduled_tasks(task_names)
        except (
            OSError,
            RuntimeError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
            ValueError,
            TypeError,
        ) as exc:
            return {
                "ok": False,
                "status": "snapshot_error",
                "checked_at": now_iso,
                "host": host_name,
                "config_path": str(cfg_path),
                "state_path": str(eff_state_path),
                "warning": f"查询 Windows 计划任务失败: {exc}",
                "dry_run": bool(dry_run),
                "checked": 0,
                "healthy": [],
                "optional_missing": [],
                "anomalies": [],
                "alerts_to_send": [],
                "suppressed": [],
                "recoveries": [],
                "cleared_cooldowns": [],
                "sent": False,
                "send_error": None,
                "payload": None,
            }

    state, state_warning = load_alert_state(eff_state_path)
    prev_active: dict[str, dict[str, Any]] = dict(state.get("active_alerts") or {})
    next_active: dict[str, dict[str, Any]] = {k: dict(v) for k, v in prev_active.items()}

    healthy: list[dict[str, Any]] = []
    optional_missing: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []
    alerts_to_send: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    recoveries: list[dict[str, Any]] = []
    cleared_cooldowns: list[str] = []

    cooldown_sec = eff_cooldown * 60.0

    for tcfg in task_defs:
        tname = str(tcfg["name"]).strip()
        res = evaluate_task(tcfg, snap_map.get(tname), now=check_now)
        status = res["status"]

        if status == "optional_missing":
            optional_missing.append(res)
            if tname in next_active:
                next_active.pop(tname, None)
                cleared_cooldowns.append(tname)
            continue

        if status == "ok":
            healthy.append(res)
            if tname in prev_active:
                prev_rec = prev_active[tname]
                next_active.pop(tname, None)
                cleared_cooldowns.append(tname)
                if eff_notify_recovery:
                    recoveries.append(
                        {
                            "name": tname,
                            "previous_signature": prev_rec.get("signature") or "",
                            "first_seen_at": prev_rec.get("first_seen_at"),
                            "recovered_at": now_iso,
                            "last_run_time": res.get("last_run_time"),
                            "last_task_result": res.get("last_task_result"),
                        }
                    )
            continue

        anomalies.append(res)
        sig = res["signature"]
        prev_rec = prev_active.get(tname)
        is_same_class = prev_rec is not None and prev_rec.get("signature") == sig
        last_alert_dt = parse_task_time(prev_rec.get("last_alert_at")) if prev_rec else None
        elapsed_sec = (
            (check_now.astimezone(dt.UTC) - last_alert_dt.astimezone(dt.UTC)).total_seconds()
            if last_alert_dt is not None
            else None
        )

        if is_same_class and elapsed_sec is not None and elapsed_sec < cooldown_sec:
            remaining_min = round(max(0.0, (cooldown_sec - elapsed_sec) / 60.0), 1)
            suppressed.append(
                {
                    "name": tname,
                    "signature": sig,
                    "last_alert_at": prev_rec.get("last_alert_at"),
                    "remaining_cooldown_minutes": remaining_min,
                    "reasons": res["reasons"],
                }
            )
            updated = dict(prev_rec)
            updated["last_seen_at"] = now_iso
            updated["reasons"] = [r["detail"] for r in res["reasons"]]
            next_active[tname] = updated
        else:
            alerts_to_send.append(res)
            prev_count = int(prev_rec.get("alert_count") or 0) if is_same_class and prev_rec else 0
            first_seen = (
                prev_rec.get("first_seen_at") or now_iso
                if is_same_class and prev_rec
                else now_iso
            )
            next_active[tname] = {
                "signature": sig,
                "first_seen_at": first_seen,
                "last_alert_at": now_iso,
                "last_seen_at": now_iso,
                "alert_count": prev_count + 1,
                "reasons": [r["detail"] for r in res["reasons"]],
            }

    pilot_env_path = resolve_pilot_env_path(pilot_env_file, cfg_raw, environ=env)
    pilot_env_data = (
        load_pilot_env(
            pilot_env_path,
            default={},
            missing_ok=True,
            ignore_errors=True,
            expand_env=True,
        )
        if pilot_env_path is not None
        else {}
    )
    dm_ids, group_ids = resolve_alert_targets(targets, cfg_raw, pilot_env_data, environ=env)

    payload: dict[str, Any] | None = None
    if alerts_to_send or recoveries:
        payload = build_notification_payload(
            alerts_to_send,
            recoveries,
            host=host_name,
            checked_at=check_now,
            config_path=str(cfg_path),
            cooldown_minutes=eff_cooldown,
            dm_user_ids=dm_ids,
            group_conversation_ids=group_ids,
        )

    sent = False
    send_result: dict[str, Any] | None = None
    send_error: str | None = None

    if payload is not None and not dry_run:
        cid, csec = resolve_credentials(pilot_env_data, environ=env)
        if not cid or not csec:
            send_error = "缺少机器人凭据 DWS_CLIENT_ID / DWS_CLIENT_SECRET（环境变量与 pilot-env.json 均未配置）"
        else:
            try:
                send_result = send_dingtalk_notification(payload, client_id=cid, client_secret=csec)
                dm_sent_count = int(send_result.get("dm_sent") or 0)
                group_sent_count = int(send_result.get("group_sent") or 0)
                channel_errors = [
                    str(e) for e in (send_result.get("errors") or []) if str(e).strip()
                ]
                if dm_sent_count + group_sent_count > 0:
                    sent = True
                    if channel_errors:
                        send_error = _dingtalk.redact_dingtalk_text(
                            f"部分通道送达失败(dm_sent={dm_sent_count}, group_sent={group_sent_count}): "
                            + "; ".join(channel_errors)
                        )
                else:
                    sent = False
                    send_error = _dingtalk.redact_dingtalk_text(
                        "; ".join(channel_errors) if channel_errors else "所有钉钉告警通道均未送达"
                    )
            except (_dingtalk.DingTalkError, ValueError, RuntimeError) as exc:
                send_error = _dingtalk.redact_dingtalk_text(str(exc))

    # Persist cooldown state only when not dry_run.
    # Only skip recording last_alert_at when zero channels actually delivered (`not sent`),
    # so partial delivery still writes cooldown and prevents infinite repeat spam.
    state_saved = False
    if not dry_run:
        persisted_active = dict(next_active)
        if not sent and alerts_to_send:
            for item in alerts_to_send:
                tname = item["name"]
                if tname in prev_active:
                    persisted_active[tname] = dict(prev_active[tname])
                else:
                    persisted_active.pop(tname, None)
        should_write = (
            persisted_active != prev_active
            or bool(alerts_to_send and sent)
            or bool(cleared_cooldowns)
            or bool(suppressed and eff_state_path.is_file())
        )
        if should_write:
            save_alert_state_atomic(
                eff_state_path,
                {
                    "version": 1,
                    "updated_at": now_iso,
                    "active_alerts": persisted_active,
                },
            )
            state_saved = True

    overall_status = "alert" if anomalies else "ok"
    result: dict[str, Any] = {
        "ok": not anomalies and send_error is None,
        "status": overall_status,
        "checked_at": now_iso,
        "host": host_name,
        "config_path": str(cfg_path),
        "state_path": str(eff_state_path),
        "state_saved": state_saved,
        "cooldown_minutes": eff_cooldown,
        "notify_on_recovery": eff_notify_recovery,
        "dry_run": bool(dry_run),
        "checked": len(task_defs),
        "healthy": healthy,
        "optional_missing": optional_missing,
        "anomalies": anomalies,
        "alerts_to_send": alerts_to_send,
        "suppressed": suppressed,
        "recoveries": recoveries,
        "cleared_cooldowns": cleared_cooldowns,
        "sent": sent,
        "send_result": send_result,
        "send_error": send_error,
        "payload": payload,
    }
    if state_warning:
        result["state_warning"] = state_warning
    return result


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Inspect watched Windows Scheduled Tasks and send cooldown-guarded DingTalk alerts."
    )
    p.add_argument(
        "--config",
        default="",
        help="Path to watched-tasks.json (defaults to NUVO_WATCHED_TASKS_FILE or D:\\work\\erp-pilot\\watched-tasks.json).",
    )
    p.add_argument(
        "--input-json",
        default="",
        help="Path to task snapshot JSON file, or '-' for stdin. When omitted on Windows, queries Task Scheduler directly.",
    )
    p.add_argument(
        "--state-file",
        default="",
        help="Override cooldown state JSON path (defaults to NUVO_WATCHED_TASKS_STATE_FILE, config.state_path, or D:\\work\\erp-state\\watched-tasks-alert-state.json).",
    )
    p.add_argument(
        "--pilot-env",
        default="",
        help="Optional pilot-env.json path for DWS_CLIENT_ID / DWS_CLIENT_SECRET and fallback alert targets.",
    )
    p.add_argument(
        "--target",
        action="append",
        default=[],
        help="DingTalk alert recipient userId or group openConversationId (cid...); repeatable or comma-separated.",
    )
    p.add_argument(
        "--cooldown-minutes",
        type=float,
        default=None,
        help="Override per-task same-anomaly cooldown window in minutes (default: 240).",
    )
    p.add_argument(
        "--no-recovery-notify",
        action="store_true",
        help="Clear cooldown when tasks recover to ok without sending a DingTalk recovery message.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate and build full notification payload without sending DingTalk messages or mutating state file.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON output (default output format).",
    )
    return p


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

    args = build_parser().parse_args(argv)
    report = check_watched_tasks(
        config_path=args.config or None,
        input_json=args.input_json or None,
        state_path=args.state_file or None,
        pilot_env_file=args.pilot_env or None,
        targets=args.target or None,
        cooldown_minutes=args.cooldown_minutes,
        notify_on_recovery=False if args.no_recovery_notify else None,
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(report, ensure_ascii=bool(args.json), indent=2))
    status = report.get("status")
    if status in ("config_missing", "config_invalid", "snapshot_error"):
        return 2
    if status != "ok" or report.get("send_error"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
