"""Offline unit tests for scripts/ops/check_watched_tasks.py, config/watched-tasks.example.json,
and scripts/ops/start-pulsar-stack.ps1 watched-tasks integration.

Strictly offline: all DingTalk calls are mocked against adapters._dingtalk.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from adapters import _dingtalk
from scripts.ops import check_ps1_ast, check_watched_tasks as cwt

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CFG = REPO_ROOT / "config" / "watched-tasks.example.json"
STACK_PS1 = REPO_ROOT / "scripts" / "ops" / "start-pulsar-stack.ps1"

CST = cwt.CST
BASE_NOW = dt.datetime(2026, 12, 31, 10, 0, 0, tzinfo=CST)


def _write_cfg(tmp_path: Path, data: dict[str, Any]) -> Path:
    cfg_path = tmp_path / "watched-tasks.json"
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg_path


def _install_dingtalk_mocks(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    calls: dict[str, list[dict[str, Any]]] = {"tokens": [], "dm": [], "group": []}

    def fake_token(client_id: str, client_secret: str, **_kwargs: Any) -> str:
        calls["tokens"].append({"client_id": client_id, "client_secret": client_secret})
        return "mock-token-123"

    def fake_dm(
        token: str,
        robot_code: str,
        user_ids: list[str],
        msg_key: str,
        msg_param: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        calls["dm"].append(
            {
                "token": token,
                "robot_code": robot_code,
                "user_ids": list(user_ids),
                "msg_key": msg_key,
                "msg_param": dict(msg_param),
            }
        )
        return {"processQueryKey": f"dm-pqk-{len(calls['dm'])}", "invalidStaffIdList": []}

    def fake_group(
        token: str,
        robot_code: str,
        open_conversation_id: str,
        msg_key: str,
        msg_param: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        calls["group"].append(
            {
                "token": token,
                "robot_code": robot_code,
                "open_conversation_id": open_conversation_id,
                "msg_key": msg_key,
                "msg_param": dict(msg_param),
            }
        )
        return {"processQueryKey": f"grp-pqk-{len(calls['group'])}"}

    monkeypatch.setattr(_dingtalk, "get_access_token", fake_token)
    monkeypatch.setattr(_dingtalk, "send_robot_dm", fake_dm)
    monkeypatch.setattr(_dingtalk, "send_robot_group", fake_group)
    return calls


def test_healthy_and_running_267009_tasks_pass(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        {
            "tasks": [
                {"name": "NuVo-Arrival-Diff-Daily", "max_age_hours": 36},
                {"name": "NuVo-Access-Sync", "max_stale_hours": 24},
                {"name": "NuVo-OA-Template-Sync", "max_age_hours": 24},
            ]
        },
    )
    snapshots = {
        "NuVo-Arrival-Diff-Daily": {
            "exists": True,
            "enabled": True,
            "state": "Ready",
            "last_task_result": 0,
            "last_run_time": (BASE_NOW - dt.timedelta(hours=1)).isoformat(),
        },
        "NuVo-Access-Sync": {
            "exists": True,
            "enabled": True,
            "state": "Running",
            "last_task_result": 267009,
            "last_run_time": (BASE_NOW - dt.timedelta(minutes=5)).isoformat(),
        },
        "NuVo-OA-Template-Sync": {
            "exists": True,
            "enabled": True,
            "state": "Running",
            "last_task_result": "0x41301",
            "last_run_time": f"/Date({int((BASE_NOW - dt.timedelta(minutes=2)).timestamp() * 1000)})/",
        },
    }
    report = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=snapshots,
        state_path=tmp_path / "state.json",
        now=BASE_NOW,
        dry_run=True,
        environ={},
    )
    assert report["ok"] is True
    assert report["status"] == "ok"
    assert report["checked"] == 3
    assert len(report["healthy"]) == 3
    assert report["anomalies"] == []
    assert report["payload"] is None
    by_name = {item["name"]: item for item in report["healthy"]}
    assert by_name["NuVo-Access-Sync"]["running"] is True
    assert by_name["NuVo-OA-Template-Sync"]["running"] is True


def test_detects_missing_disabled_failed_stale_and_never_run(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        {
            "tasks": [
                {"name": "Task-Missing", "max_age_hours": 24},
                {"name": "Task-Disabled", "max_age_hours": 24},
                {"name": "NuVo-Arrival-Diff-Daily", "max_age_hours": 36},
                {"name": "Task-Stale", "max_age_hours": 12},
                {"name": "Task-NeverRun", "max_age_hours": 24},
            ]
        },
    )
    snapshots = {
        "Task-Disabled": {
            "exists": True,
            "enabled": False,
            "state": "Disabled",
            "last_task_result": 0,
            "last_run_time": (BASE_NOW - dt.timedelta(hours=1)).isoformat(),
        },
        "NuVo-Arrival-Diff-Daily": {
            "exists": True,
            "enabled": True,
            "state": "Ready",
            "last_task_result": 1,
            "last_run_time": (BASE_NOW - dt.timedelta(hours=1)).isoformat(),
        },
        "Task-Stale": {
            "exists": True,
            "enabled": True,
            "state": "Ready",
            "last_task_result": 0,
            "last_run_time": (BASE_NOW - dt.timedelta(hours=20)).isoformat(),
        },
        "Task-NeverRun": {
            "exists": True,
            "enabled": True,
            "state": "Ready",
            "last_task_result": 0,
            "last_run_time": "1899-12-30T00:00:00+08:00",
        },
    }
    report = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=snapshots,
        state_path=tmp_path / "state.json",
        now=BASE_NOW,
        dry_run=True,
        environ={},
    )
    assert report["ok"] is False
    assert report["status"] == "alert"
    by_name = {item["name"]: item for item in report["anomalies"]}
    assert set(by_name) == {
        "Task-Missing",
        "Task-Disabled",
        "NuVo-Arrival-Diff-Daily",
        "Task-Stale",
        "Task-NeverRun",
    }
    assert by_name["Task-Missing"]["signature"] == "missing"
    assert by_name["Task-Disabled"]["signature"] == "disabled"
    assert by_name["NuVo-Arrival-Diff-Daily"]["signature"] == "failed_result:1"
    assert by_name["Task-Stale"]["signature"] == "stale"
    assert by_name["Task-NeverRun"]["signature"] == "never_run"


def test_optional_missing_task_does_not_false_alarm_but_optional_failure_alerts(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        {
            "tasks": [
                {"name": "NuVo-Arrival-Diff-Daily", "max_age_hours": 36, "optional": False},
                {"name": "NuVo-ERP-Backup-Daily", "max_age_hours": 36, "optional": True},
                {"name": "NuVo-Ops-Briefing-Daily", "max_age_hours": 56, "optional": True},
            ]
        },
    )
    # Both optional tasks absent -> healthy
    report_ok = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots={
            "NuVo-Arrival-Diff-Daily": {
                "exists": True,
                "enabled": True,
                "last_task_result": 0,
                "last_run_time": (BASE_NOW - dt.timedelta(hours=1)).isoformat(),
            },
            "NuVo-ERP-Backup-Daily": {"exists": False},
        },
        state_path=tmp_path / "state.json",
        now=BASE_NOW,
        dry_run=True,
        environ={},
    )
    assert report_ok["ok"] is True
    assert report_ok["status"] == "ok"
    assert report_ok["anomalies"] == []
    assert {t["name"] for t in report_ok["optional_missing"]} == {
        "NuVo-ERP-Backup-Daily",
        "NuVo-Ops-Briefing-Daily",
    }

    # Optional task IS installed and fails -> must alert
    report_fail = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots={
            "NuVo-Arrival-Diff-Daily": {
                "exists": True,
                "enabled": True,
                "last_task_result": 0,
                "last_run_time": (BASE_NOW - dt.timedelta(hours=1)).isoformat(),
            },
            "NuVo-ERP-Backup-Daily": {
                "exists": True,
                "enabled": True,
                "last_task_result": 1,
                "last_run_time": (BASE_NOW - dt.timedelta(hours=2)).isoformat(),
            },
        },
        state_path=tmp_path / "state.json",
        now=BASE_NOW,
        dry_run=True,
        environ={},
    )
    assert report_fail["ok"] is False
    assert [a["name"] for a in report_fail["anomalies"]] == ["NuVo-ERP-Backup-Daily"]


def test_config_missing_is_never_silently_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing_cfg = tmp_path / "does-not-exist.json"
    rc = cwt.main(["--config", str(missing_cfg), "--json"])
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["status"] == "config_missing"
    assert "does-not-exist.json" in out["warning"]

    invalid_cfg = tmp_path / "bad.json"
    invalid_cfg.write_text('{"foo": 1}', encoding="utf-8")
    rc2 = cwt.main(["--config", str(invalid_cfg), "--json"])
    assert rc2 == 2
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is False
    assert out2["status"] == "config_invalid"


def test_cooldown_dedup_recovery_clear_and_retrigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_dingtalk_mocks(monkeypatch)
    cfg_path = _write_cfg(
        tmp_path,
        {
            "cooldown_minutes": 240,
            "notify_on_recovery": True,
            "alert_targets": ["<ADMIN_DINGTALK_UID>", "uid-admin-1", "cidGroupOps01"],
            "tasks": [{"name": "NuVo-Arrival-Diff-Daily", "max_age_hours": 36}],
        },
    )
    state_path = tmp_path / "alert-state.json"
    env = {"DWS_CLIENT_ID": "cid-app", "DWS_CLIENT_SECRET": "csec-app"}

    failing_snap = {
        "NuVo-Arrival-Diff-Daily": {
            "exists": True,
            "enabled": True,
            "state": "Ready",
            "last_task_result": 1,
            "last_run_time": (BASE_NOW - dt.timedelta(hours=1)).isoformat(),
        }
    }

    # 1) First failure -> sends DM + group alert and writes state
    r1 = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=failing_snap,
        state_path=state_path,
        now=BASE_NOW,
        environ=env,
    )
    assert r1["status"] == "alert"
    assert r1["sent"] is True
    assert r1["state_saved"] is True
    assert len(r1["alerts_to_send"]) == 1
    assert r1["suppressed"] == []
    assert len(calls["dm"]) == 1
    assert calls["dm"][0]["user_ids"] == ["uid-admin-1"]  # placeholder stripped
    assert len(calls["group"]) == 1
    assert calls["group"][0]["open_conversation_id"] == "cidGroupOps01"
    assert state_path.is_file()

    # 2) Same failure 30 minutes later (< 240m cooldown) -> suppressed, zero DingTalk sends
    r2 = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=failing_snap,
        state_path=state_path,
        now=BASE_NOW + dt.timedelta(minutes=30),
        environ=env,
    )
    assert r2["status"] == "alert"
    assert r2["sent"] is False
    assert r2["alerts_to_send"] == []
    assert len(r2["suppressed"]) == 1
    assert r2["suppressed"][0]["remaining_cooldown_minutes"] == pytest.approx(210.0, abs=0.5)
    assert len(calls["dm"]) == 1
    assert len(calls["group"]) == 1

    # 2b) Different anomaly class within cooldown (Result=2 instead of 1) -> alerts immediately
    failing_snap_v2 = {
        "NuVo-Arrival-Diff-Daily": {
            "exists": True,
            "enabled": True,
            "state": "Ready",
            "last_task_result": 2,
            "last_run_time": (BASE_NOW - dt.timedelta(hours=1)).isoformat(),
        }
    }
    r2b = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=failing_snap_v2,
        state_path=state_path,
        now=BASE_NOW + dt.timedelta(minutes=40),
        environ=env,
    )
    assert r2b["sent"] is True
    assert r2b["alerts_to_send"][0]["signature"] == "failed_result:2"
    assert len(calls["dm"]) == 2
    assert len(calls["group"]) == 2

    # 3) Same failure (Result=2) after cooldown expires (+290 min, >240m after +40m) -> re-alerts
    r3 = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=failing_snap_v2,
        state_path=state_path,
        now=BASE_NOW + dt.timedelta(minutes=290),
        environ=env,
    )
    assert r3["sent"] is True
    assert len(r3["alerts_to_send"]) == 1
    assert len(calls["dm"]) == 3
    assert len(calls["group"]) == 3
    saved_after_r3 = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved_after_r3["active_alerts"]["NuVo-Arrival-Diff-Daily"]["alert_count"] == 2

    # 4) Recovery (+300 min) -> clears cooldown record and sends 1 recovery notification
    ok_snap = {
        "NuVo-Arrival-Diff-Daily": {
            "exists": True,
            "enabled": True,
            "state": "Ready",
            "last_task_result": 0,
            "last_run_time": (BASE_NOW + dt.timedelta(minutes=299)).isoformat(),
        }
    }
    r4 = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=ok_snap,
        state_path=state_path,
        now=BASE_NOW + dt.timedelta(minutes=300),
        environ=env,
    )
    assert r4["ok"] is True
    assert r4["status"] == "ok"
    assert r4["cleared_cooldowns"] == ["NuVo-Arrival-Diff-Daily"]
    assert len(r4["recoveries"]) == 1
    assert r4["sent"] is True
    assert len(calls["dm"]) == 4
    assert "恢复" in calls["dm"][-1]["msg_param"]["title"]
    saved_after_r4 = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved_after_r4["active_alerts"] == {}

    # 5) Fails again 5 minutes after recovery -> immediately alerts (cooldown was cleared!)
    r5 = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=failing_snap,
        state_path=state_path,
        now=BASE_NOW + dt.timedelta(minutes=305),
        environ=env,
    )
    assert r5["sent"] is True
    assert len(r5["alerts_to_send"]) == 1
    assert len(calls["dm"]) == 5


def test_recovery_without_notification_still_clears_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_dingtalk_mocks(monkeypatch)
    cfg_path = _write_cfg(
        tmp_path,
        {
            "cooldown_minutes": 240,
            "notify_on_recovery": False,
            "alert_targets": ["uid-ops-1"],
            "tasks": [{"name": "NuVo-Access-Sync", "max_age_hours": 12}],
        },
    )
    state_path = tmp_path / "state.json"
    env = {"DWS_CLIENT_ID": "cid", "DWS_CLIENT_SECRET": "sec"}

    cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots={},
        state_path=state_path,
        now=BASE_NOW,
        environ=env,
    )
    assert len(calls["dm"]) == 1

    r_ok = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots={
            "NuVo-Access-Sync": {
                "exists": True,
                "enabled": True,
                "last_task_result": 0,
                "last_run_time": (BASE_NOW + dt.timedelta(minutes=10)).isoformat(),
            }
        },
        state_path=state_path,
        now=BASE_NOW + dt.timedelta(minutes=15),
        environ=env,
    )
    assert r_ok["ok"] is True
    assert r_ok["cleared_cooldowns"] == ["NuVo-Access-Sync"]
    assert r_ok["recoveries"] == []
    assert r_ok["sent"] is False
    assert len(calls["dm"]) == 1
    assert json.loads(state_path.read_text(encoding="utf-8"))["active_alerts"] == {}


def test_send_failure_does_not_suppress_next_retry_and_uses_pilot_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot_env_path = tmp_path / "pilot-env.json"
    pilot_env_path.write_text(
        json.dumps(
            {
                "DWS_CLIENT_ID": "pilot-cid",
                "DWS_CLIENT_SECRET": "pilot-secret-xyz",
                "NUVO_OA_APPROVAL_ADMIN_UIDS": "uid-from-pilot",
            }
        ),
        encoding="utf-8-sig",
    )
    cfg_path = _write_cfg(
        tmp_path,
        {
            "cooldown_minutes": 240,
            "tasks": [{"name": "NuVo-Arrival-Diff-Daily", "max_age_hours": 36}],
        },
    )
    state_path = tmp_path / "state.json"

    def boom_token(*_args: Any, **_kwargs: Any) -> str:
        raise _dingtalk.DingTalkError(
            "DINGTALK_API_FAILED",
            "network down access_token=supersecret123",
        )

    monkeypatch.setattr(_dingtalk, "get_access_token", boom_token)
    r_fail = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots={},
        state_path=state_path,
        pilot_env_file=pilot_env_path,
        now=BASE_NOW,
        environ={},
    )
    assert r_fail["sent"] is False
    assert r_fail["send_error"] is not None
    assert "supersecret123" not in r_fail["send_error"]
    assert "access_token=***" in r_fail["send_error"]
    assert r_fail["payload"]["dm_user_ids"] == ["uid-from-pilot"]
    # Unsent alert must NOT be persisted into active_alerts (so next run retries immediately)
    assert not state_path.exists()

    calls = _install_dingtalk_mocks(monkeypatch)
    r_retry = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots={},
        state_path=state_path,
        pilot_env_file=pilot_env_path,
        now=BASE_NOW + dt.timedelta(minutes=5),
        environ={},
    )
    assert r_retry["sent"] is True
    assert calls["tokens"][0]["client_id"] == "pilot-cid"
    assert calls["dm"][0]["user_ids"] == ["uid-from-pilot"]


def test_dry_run_and_stdin_cli_never_touch_network_or_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def forbid_call(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("dry-run must never call DingTalk")

    monkeypatch.setattr(_dingtalk, "get_access_token", forbid_call)
    monkeypatch.setattr(_dingtalk, "send_robot_dm", forbid_call)
    monkeypatch.setattr(_dingtalk, "send_robot_group", forbid_call)

    cfg_path = _write_cfg(
        tmp_path,
        {
            "alert_targets": ["uid-dry-1"],
            "tasks": [{"name": "NuVo-Arrival-Diff-Daily", "max_age_hours": 36}],
        },
    )
    state_path = tmp_path / "dry-state.json"
    snap_json = json.dumps(
        {
            "tasks": [
                {
                    "TaskName": "NuVo-Arrival-Diff-Daily",
                    "LastTaskResult": 1,
                    "LastRunTime": (BASE_NOW - dt.timedelta(hours=2)).isoformat(),
                    "State": "Ready",
                }
            ]
        }
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(snap_json))

    rc = cwt.main(
        [
            "--config",
            str(cfg_path),
            "--input-json",
            "-",
            "--state-file",
            str(state_path),
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert out["sent"] is False
    assert out["state_saved"] is False
    assert not state_path.exists()
    assert out["payload"] is not None
    assert out["payload"]["msg_key"] == "sampleMarkdown"
    assert out["payload"]["dm_user_ids"] == ["uid-dry-1"]
    assert "NuVo-Arrival-Diff-Daily" in out["payload"]["msg_param"]["text"]


def test_example_config_and_start_pulsar_stack_contracts() -> None:
    # 1) watched-tasks.example.json distinguishes required vs optional tasks and cites real scripts
    example = json.loads(EXAMPLE_CFG.read_text(encoding="utf-8"))
    assert example["cooldown_minutes"] == 240
    assert example["notify_on_recovery"] is True
    tasks = example["tasks"]
    required = {t["name"] for t in tasks if t.get("optional") is False}
    optional = {t["name"] for t in tasks if t.get("optional") is True}
    assert required == {"NuVo-Arrival-Diff-Daily", "NuVo-Access-Sync", "NuVo-OA-Template-Sync"}
    assert len(optional) >= 4
    for item in tasks:
        script_rel = item.get("script")
        assert isinstance(script_rel, str) and (REPO_ROOT / script_rel).is_file(), (
            f"example task {item['name']} references non-existent script: {script_rel}"
        )

    # 2) start-pulsar-stack.ps1 keeps single UTF-8 BOM + CRLF and upgrades Test-WatchedScheduledTasks
    assert check_ps1_ast.check_encoding(STACK_PS1, fix=False) == []
    text = STACK_PS1.read_bytes()[3:].decode("utf-8")
    assert "[switch]$CheckTasksOnly" in text
    assert "config_missing" in text
    assert "check_watched_tasks.py" in text
    assert "return 'skipped'" not in text
    assert "--pilot-env" in text
    assert "[Console]::OutputEncoding" in text
    assert "unexpected inspection error:" in text
    assert "active_alerts" in text


def test_query_windows_scheduled_tasks_tolerates_utf8_bom_and_uses_nobom_ps1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "$ProgressPreference = 'SilentlyContinue'" in cwt._WIN_QUERY_PS1
    assert "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)" in cwt._WIN_QUERY_PS1
    assert "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)" in cwt._WIN_QUERY_PS1
    assert "[System.Text.Encoding]::UTF8" not in cwt._WIN_QUERY_PS1

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        payload = json.dumps(
            [
                {
                    "name": "NuVo-Arrival-Diff-Daily",
                    "exists": True,
                    "enabled": True,
                    "state": "Ready",
                    "last_task_result": 0,
                    "last_run_time": BASE_NOW.isoformat(),
                }
            ]
        )
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout="\ufeff" + payload,
            stderr="",
        )

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "run", fake_run)

    snaps = cwt.query_windows_scheduled_tasks(["NuVo-Arrival-Diff-Daily"])
    enc = captured["kwargs"]["encoding"]
    assert enc == "utf-8"
    stdin_bytes = captured["kwargs"]["input"].encode(enc)
    assert stdin_bytes.isascii()
    assert not stdin_bytes.startswith(b"\xef\xbb\xbf")
    assert "NuVo-Arrival-Diff-Daily" in snaps
    assert snaps["NuVo-Arrival-Diff-Daily"]["exists"] is True
    assert snaps["NuVo-Arrival-Diff-Daily"]["last_task_result"] == 0


def test_partial_delivery_dm_ok_group_fail_writes_cooldown_and_prevents_spam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dm_calls: list[list[str]] = []
    group_calls: list[str] = []

    monkeypatch.setattr(_dingtalk, "get_access_token", lambda *_a, **_kw: "tok-partial")

    def ok_dm(
        _token: str,
        _robot_code: str,
        user_ids: list[str],
        _msg_key: str,
        _msg_param: dict[str, Any],
        **_kw: Any,
    ) -> dict[str, Any]:
        dm_calls.append(list(user_ids))
        return {"processQueryKey": "dm-ok-1", "invalidStaffIdList": []}

    def fail_group(
        _token: str,
        _robot_code: str,
        gid: str,
        _msg_key: str,
        _msg_param: dict[str, Any],
        **_kw: Any,
    ) -> dict[str, Any]:
        group_calls.append(gid)
        raise _dingtalk.DingTalkError(
            "GROUP_SEND_FAILED",
            f"robot not in group {gid} access_token=leakme999",
        )

    monkeypatch.setattr(_dingtalk, "send_robot_dm", ok_dm)
    monkeypatch.setattr(_dingtalk, "send_robot_group", fail_group)

    cfg_path = _write_cfg(
        tmp_path,
        {
            "cooldown_minutes": 240,
            "alert_targets": ["uid-ops-1", "cidBrokenGroup"],
            "tasks": [{"name": "NuVo-Arrival-Diff-Daily", "max_age_hours": 36}],
        },
    )
    state_path = tmp_path / "partial-state.json"
    failing_snap = {
        "NuVo-Arrival-Diff-Daily": {
            "exists": True,
            "enabled": True,
            "state": "Ready",
            "last_task_result": 1,
            "last_run_time": (BASE_NOW - dt.timedelta(hours=1)).isoformat(),
        }
    }
    env = {"DWS_CLIENT_ID": "cid-app", "DWS_CLIENT_SECRET": "csec-app"}

    # First run: DM succeeds, group fails -> sent=True, cooldown persisted, send_error recorded (redacted)
    r1 = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=failing_snap,
        state_path=state_path,
        now=BASE_NOW,
        environ=env,
    )
    assert r1["sent"] is True
    assert r1["state_saved"] is True
    assert r1["send_result"] is not None
    assert r1["send_result"]["dm_sent"] == 1
    assert r1["send_result"]["group_sent"] == 0
    assert len(r1["send_result"]["errors"]) == 1
    assert r1["send_error"] is not None
    assert "cidBrokenGroup" in r1["send_error"]
    assert "leakme999" not in r1["send_error"]
    assert state_path.is_file()
    assert len(dm_calls) == 1
    assert len(group_calls) == 1

    # 5 minutes later: same anomaly is suppressed by cooldown -> NO repeat DM spam
    r2 = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots=failing_snap,
        state_path=state_path,
        now=BASE_NOW + dt.timedelta(minutes=5),
        environ=env,
    )
    assert r2["sent"] is False
    assert r2["alerts_to_send"] == []
    assert len(r2["suppressed"]) == 1
    assert len(dm_calls) == 1
    assert len(group_calls) == 1


def test_all_channels_fail_skips_cooldown_and_pilot_env_expands_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NUVO_TEST_EXPANDED_SECRET", "expanded-secret-val")
    pilot_env_path = tmp_path / "pilot-env.json"
    pilot_env_path.write_text(
        json.dumps(
            {
                "DWS_CLIENT_ID": "cid-expanded",
                "DWS_CLIENT_SECRET": "$NUVO_TEST_EXPANDED_SECRET",
                "NUVO_OA_APPROVAL_ADMIN_UIDS": "uid-a,cidGroupB",
            }
        ),
        encoding="utf-8",
    )
    cfg_path = _write_cfg(
        tmp_path,
        {
            "cooldown_minutes": 240,
            "tasks": [{"name": "NuVo-Arrival-Diff-Daily", "max_age_hours": 36}],
        },
    )
    state_path = tmp_path / "all-fail-state.json"

    seen_secrets: list[str] = []

    def fake_token(_cid: str, csec: str, **_kw: Any) -> str:
        seen_secrets.append(csec)
        return "tok-all-fail"

    def fail_dm(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise _dingtalk.DingTalkError("DM_FAIL", "dm error")

    def fail_group(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise _dingtalk.DingTalkError("GRP_FAIL", "group error")

    monkeypatch.setattr(_dingtalk, "get_access_token", fake_token)
    monkeypatch.setattr(_dingtalk, "send_robot_dm", fail_dm)
    monkeypatch.setattr(_dingtalk, "send_robot_group", fail_group)

    r = cwt.check_watched_tasks(
        config_path=cfg_path,
        snapshots={},
        state_path=state_path,
        pilot_env_file=pilot_env_path,
        now=BASE_NOW,
        environ={},
    )
    assert seen_secrets == ["expanded-secret-val"]
    assert r["sent"] is False
    assert r["state_saved"] is False
    assert not state_path.exists()
    assert r["send_error"] is not None
    assert "dm(" in r["send_error"] and "group(" in r["send_error"]


def test_query_windows_scheduled_tasks_sends_pure_ascii_json_and_ps51_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    task_names = ["诺沃-到货差异巡检", "NuVo-Arrival-Diff-Daily"]

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        payload = json.dumps(
            [
                {
                    "name": "诺沃-到货差异巡检",
                    "exists": True,
                    "enabled": True,
                    "state": "Ready",
                    "last_task_result": 0,
                    "last_run_time": BASE_NOW.isoformat(),
                },
                {
                    "name": "NuVo-Arrival-Diff-Daily",
                    "exists": True,
                    "enabled": True,
                    "state": "Ready",
                    "last_task_result": 0,
                    "last_run_time": BASE_NOW.isoformat(),
                },
            ],
            ensure_ascii=False,
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "run", fake_run)

    snaps = cwt.query_windows_scheduled_tasks(task_names)
    stdin_raw = captured["kwargs"]["input"]
    enc = captured["kwargs"]["encoding"]
    assert isinstance(stdin_raw, str)
    assert enc == "utf-8"
    stdin_bytes = stdin_raw.encode(enc)
    assert stdin_bytes.isascii(), f"encoded stdin bytes must be pure ASCII for PS 5.1 GBK safety: {stdin_bytes!r}"
    assert not stdin_bytes.startswith(b"\xef\xbb\xbf"), f"encoded stdin must not carry UTF-8 BOM: {stdin_bytes!r}"
    assert r"\u" in stdin_raw
    assert json.loads(stdin_bytes.decode("ascii")) == task_names

    cmd = captured["cmd"]
    enc_idx = cmd.index("-EncodedCommand") + 1
    ps_script = base64.b64decode(cmd[enc_idx]).decode("utf-16-le")
    assert "$ProgressPreference = 'SilentlyContinue'" in ps_script
    assert "try { [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch { }" in ps_script
    assert ".TrimStart([char]0xFEFF)" in ps_script
    assert "[pscustomobject]@{" in ps_script
    assert "$out.ToArray()" in ps_script
    assert "if ($out.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject @($out.ToArray()) -Compress -Depth 4 }" in ps_script
    assert "ConvertTo-Json -InputObject @($out)" not in ps_script
    assert "[ordered]@{" not in ps_script
    assert set(snaps) == set(task_names)


def test_configure_utf8_stdio_handles_gbk_replacement_char_and_non_reconfigurable_streams() -> None:
    raw_buf = io.BytesIO()
    gbk_stream = io.TextIOWrapper(raw_buf, encoding="gbk", errors="strict")
    cwt._configure_utf8_stdio(stdout=gbk_stream, stderr=io.StringIO())

    text = json.dumps({"msg": "中文状态\ufffd无异常"}, ensure_ascii=False)
    gbk_stream.write(text)
    gbk_stream.flush()
    assert raw_buf.getvalue().decode("utf-8") == text

    # Streams without .reconfigure must be safely ignored.
    cwt._configure_utf8_stdio(stdout=object(), stderr=io.StringIO())

    # Closed / detached TextIOWrapper and streams whose reconfigure() raises OSError/UnsupportedOperation must not crash.
    closed_stream = io.TextIOWrapper(io.BytesIO(), encoding="gbk")
    closed_stream.close()
    detached_stream = io.TextIOWrapper(io.BytesIO(), encoding="gbk")
    detached_stream.detach()

    class _OSErrorStream:
        def reconfigure(self, **_kwargs: Any) -> None:
            raise OSError("invalid console handle")

    class _UnsupportedStream:
        def reconfigure(self, **_kwargs: Any) -> None:
            raise io.UnsupportedOperation("reconfigure unsupported")

    cwt._configure_utf8_stdio(stdout=closed_stream, stderr=detached_stream)
    cwt._configure_utf8_stdio(stdout=_OSErrorStream(), stderr=_UnsupportedStream())

