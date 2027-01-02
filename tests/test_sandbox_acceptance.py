"""Unit tests for NuVo sandbox_acceptance.py (S01-S14 & preflight PF01-PF07)."""

from __future__ import annotations

import datetime as dt
import http.server
import io
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from scripts.ops import sandbox_acceptance as sa


def test_offline_acceptance_suite_passes() -> None:
    pulsar_repo = os.environ.get("PULSAR_REPO", "")
    report = sa.run_acceptance("offline", pulsar_repo=pulsar_repo)
    failed = [c for c in report["cases"] if not c["ok"]]
    assert report["total"] == 14
    assert report["ok"] is True, f"failed cases: {failed}"


def test_find_pulsar_repo_explicit(tmp_path: Path) -> None:
    gw = tmp_path / "workflows" / "aide" / "tool_gateway.py"
    gw.parent.mkdir(parents=True)
    gw.write_text("# stub\n", encoding="utf-8")
    assert sa._find_pulsar_repo(str(tmp_path)) == tmp_path


def _seed_pilot_dir(pilot_dir: Path, *, include_watched_tasks: bool = True) -> None:
    pilot_dir.mkdir(parents=True, exist_ok=True)
    (pilot_dir / "permissions.json").write_text('{"identities": {}}\n', encoding="utf-8")
    (pilot_dir / "tool-gateway.json").write_text('{"services": {}}\n', encoding="utf-8")
    (pilot_dir / "pilot-env.json").write_text('{"DUMMY": "1"}\n', encoding="utf-8")
    (pilot_dir / "aide-settings.json").write_text("{}\n", encoding="utf-8")
    (pilot_dir / "printer-routing.json").write_text("{}\n", encoding="utf-8")
    (pilot_dir / "bug-reports.jsonl").write_text("", encoding="utf-8")
    if include_watched_tasks:
        (pilot_dir / "watched-tasks.json").write_text(
            json.dumps(
                {
                    "cooldown_minutes": 240,
                    "tasks": [
                        {
                            "name": "NuVo-Arrival-Diff-Daily",
                            "max_stale_hours": 36,
                            "allowed_results": [0, 267009],
                            "optional": False,
                        }
                    ],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )


def _ok_sandbox_cases(_pulsar_repo: Path, _sandbox_dir: Path) -> list[sa.CaseResult]:
    return [
        sa.CaseResult("SB01", "t1", "sandbox", True, "ok", 5),
        sa.CaseResult("SB02", "t2", "sandbox", True, "ok", 5),
        sa.CaseResult("SB03", "t3", "sandbox", True, "ok", 5),
        sa.CaseResult("SB04", "t4", "sandbox", True, "ok", 5),
    ]


def _ok_pi_smoke(_pulsar_repo: Path, _pilot_dir: Path) -> dict[str, Any]:
    return {
        "ok": True,
        "stage": "rpc_ok",
        "returncode": 0,
        "gateway_direct_tools": ["audio_transcribe", "deliver_file", "engram_memory", "web_search"],
        "extensions_loaded": ["pi_extension.ts", "computer_use_nuvo.ts"],
        "collisions": [],
        "error": "",
        "stderr": "",
        "elapsed_ms": 12,
    }


def _make_real_watched_tasks_runner(input_json_path: Path):
    def _runner(cfg_path: Path, state_path: Path) -> tuple[int, str, str]:
        cmd = [
            sys.executable,
            str(sa.REPO_ROOT / "scripts" / "ops" / "check_watched_tasks.py"),
            "--dry-run",
            "--json",
            "--config",
            str(cfg_path),
            "--input-json",
            str(input_json_path),
            "--state-file",
            str(state_path),
        ]
        proc = subprocess.run(
            cmd,
            cwd=sa.REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    return _runner


def _case_by_id(cases: list[sa.CaseResult]) -> dict[str, sa.CaseResult]:
    return {c.case_id: c for c in cases}


def test_preflight_all_six_gates_pass_with_allowed_drift_and_config_fallback(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot"
    sandbox_dir = tmp_path / "sandbox"
    fake_pulsar = tmp_path / "pulsar"
    fake_pulsar.mkdir()
    _seed_pilot_dir(pilot_dir, include_watched_tasks=False)

    now_iso = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat()
    snap_path = tmp_path / "wt-healthy.json"
    snap_path.write_text(
        json.dumps(
            [
                {
                    "name": "NuVo-Arrival-Diff-Daily",
                    "exists": True,
                    "enabled": True,
                    "state": "Ready",
                    "last_task_result": 0,
                    "last_run_time": now_iso,
                },
                {
                    "name": "NuVo-Access-Sync",
                    "exists": True,
                    "enabled": True,
                    "state": "Ready",
                    "last_task_result": 0,
                    "last_run_time": now_iso,
                },
                {
                    "name": "NuVo-OA-Template-Sync",
                    "exists": True,
                    "enabled": True,
                    "state": "Ready",
                    "last_task_result": 0,
                    "last_run_time": now_iso,
                },
            ]
        ),
        encoding="utf-8",
    )

    drift_report = {
        "ok": False,
        "entries": [
            {"repo_rel": "scripts/ops/start_tool_gateway.py", "status": "ok"},
            {"repo_rel": "skills/project-follow-up/SKILL.md", "status": "drifted"},
        ],
    }

    cases = sa._run_preflight_suite(
        pulsar_repo=fake_pulsar,
        pilot_dir=pilot_dir,
        sandbox_dir=sandbox_dir,
        git_status_fn=lambda _repo: [],
        drift_fn=lambda: drift_report,
        qms_backend_fn=lambda: "python",
        qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 42, "rows": [[1]]}],
        erp_probe_fn=lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 35},
        sandbox_fn=_ok_sandbox_cases,
        watched_tasks_fn=_make_real_watched_tasks_runner(snap_path),
        pi_smoke_fn=_ok_pi_smoke,
    )

    by_id = _case_by_id(cases)
    assert list(by_id) == ["PF01", "PF02", "PF03", "PF04", "PF05", "PF06", "PF07"]
    assert all(c.ok for c in cases), [(c.case_id, c.detail) for c in cases if not c.ok]
    assert "skills/project-follow-up/SKILL.md(drifted)" in by_id["PF01"].detail
    assert "backend=python" in by_id["PF02"].detail
    assert "db=newnuvo" in by_id["PF03"].detail
    assert "sandbox=4/4" in by_id["PF04"].detail
    assert "config_fallback=config/watched-tasks.example.json" in by_id["PF05"].detail
    assert "unchanged=7/7" in by_id["PF06"].detail
    assert "collisions=0" in by_id["PF07"].detail
    # Temporary subdirs under sandbox_dir must have been cleaned up.
    assert list(sandbox_dir.iterdir()) == []


def test_preflight_pf01_fails_on_dirty_repo_and_disallowed_drift(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot"
    sandbox_dir = tmp_path / "sandbox"
    fake_pulsar = tmp_path / "pulsar"
    fake_pulsar.mkdir()
    _seed_pilot_dir(pilot_dir)

    def _dirty_git(repo: Path) -> list[str]:
        return [" M adapters/erp/erp_service.py"] if repo == sa.REPO_ROOT else ["?? stray.txt"]

    drift_report = {
        "ok": False,
        "entries": [
            {"repo_rel": "skills/project-follow-up/SKILL.md", "status": "drifted"},
            {"repo_rel": "scripts/ops/start_tool_gateway.py", "status": "drifted"},
        ],
    }

    cases = sa._run_preflight_suite(
        pulsar_repo=fake_pulsar,
        pilot_dir=pilot_dir,
        sandbox_dir=sandbox_dir,
        git_status_fn=_dirty_git,
        drift_fn=lambda: drift_report,
        qms_backend_fn=lambda: "python",
        qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
        erp_probe_fn=lambda: {"ok": True, "cols": ["ok"], "rows": [["1"]], "ms": 10},
        sandbox_fn=_ok_sandbox_cases,
        watched_tasks_fn=lambda _cfg, _st: (0, json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [{"name": "a"}], "optional_missing": []}), ""),
        pi_smoke_fn=_ok_pi_smoke,
    )

    pf01 = _case_by_id(cases)["PF01"]
    assert pf01.ok is False
    assert "nuvo_agent dirty(1)" in pf01.detail
    assert "pulsar dirty(1)" in pf01.detail
    assert "scripts/ops/start_tool_gateway.py(drifted)" in pf01.detail
    assert "skills/project-follow-up/SKILL.md" not in pf01.detail


def test_preflight_pf02_qms_ps1_fallback_triggers_red_alert_on_resolver_and_runtime(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot"
    sandbox_dir = tmp_path / "sandbox"
    fake_pulsar = tmp_path / "pulsar"
    fake_pulsar.mkdir()
    _seed_pilot_dir(pilot_dir)

    common_kwargs: dict[str, Any] = {
        "pulsar_repo": fake_pulsar,
        "pilot_dir": pilot_dir,
        "sandbox_dir": sandbox_dir,
        "git_status_fn": lambda _repo: [],
        "drift_fn": lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
        "erp_probe_fn": lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10},
        "sandbox_fn": _ok_sandbox_cases,
        "watched_tasks_fn": lambda _cfg, _st: (0, json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}), ""),
        "pi_smoke_fn": _ok_pi_smoke,
    }

    # Case A: resolve_sql_backend returns "ps1" -> must fail immediately without calling run_sql.
    probe_called = False

    def _should_not_run() -> list[dict[str, Any]]:
        nonlocal probe_called
        probe_called = True
        return [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 5}]

    cases_a = sa._run_preflight_suite(
        qms_backend_fn=lambda: "ps1",
        qms_probe_fn=_should_not_run,
        **common_kwargs,
    )
    pf02_a = _case_by_id(cases_a)["PF02"]
    assert pf02_a.ok is False
    assert sa.QMS_PS1_FALLBACK_ALERT in pf02_a.detail
    assert probe_called is False
    assert sa._format_case_line(pf02_a.__dict__).startswith("[FAIL][RED-ALERT]")

    # Case B: resolver says "python", but run_sql secretly returns backend="ps1".
    cases_b = sa._run_preflight_suite(
        qms_backend_fn=lambda: "python",
        qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "ps1", "ms": 15, "rows": [[1]]}],
        **common_kwargs,
    )
    pf02_b = _case_by_id(cases_b)["PF02"]
    assert pf02_b.ok is False
    assert sa.QMS_PS1_FALLBACK_ALERT in pf02_b.detail

    # Case C: backend="python", ok=True, but exceeds qms_max_ms.
    cases_c = sa._run_preflight_suite(
        qms_max_ms=100,
        qms_backend_fn=lambda: "python",
        qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 250, "rows": [[1]]}],
        **common_kwargs,
    )
    pf02_c = _case_by_id(cases_c)["PF02"]
    assert pf02_c.ok is False
    assert "250ms > limit 100ms" in pf02_c.detail


def test_preflight_pf03_erp_error_and_latency_failure_and_pf04_sandbox_failure(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot"
    sandbox_dir = tmp_path / "sandbox"
    fake_pulsar = tmp_path / "pulsar"
    fake_pulsar.mkdir()
    _seed_pilot_dir(pilot_dir)

    def _failing_sandbox(_pr: Path, _sd: Path) -> list[sa.CaseResult]:
        return [
            sa.CaseResult("SB01", "t1", "sandbox", True, "ok", 5),
            sa.CaseResult("SB02", "t2", "sandbox", False, "load failed", 5),
            sa.CaseResult("SB03", "t3", "sandbox", True, "ok", 5),
            sa.CaseResult("SB04", "t4", "sandbox", True, "ok", 5),
        ]

    cases = sa._run_preflight_suite(
        pulsar_repo=fake_pulsar,
        pilot_dir=pilot_dir,
        sandbox_dir=sandbox_dir,
        erp_max_ms=50,
        git_status_fn=lambda _repo: [],
        drift_fn=lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
        qms_backend_fn=lambda: "python",
        qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
        erp_probe_fn=lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 120},
        sandbox_fn=_failing_sandbox,
        watched_tasks_fn=lambda _cfg, _st: (0, json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}), ""),
        pi_smoke_fn=_ok_pi_smoke,
    )

    by_id = _case_by_id(cases)
    assert by_id["PF03"].ok is False
    assert "120ms > limit 50ms" in by_id["PF03"].detail
    assert by_id["PF04"].ok is False
    assert "SB02:load failed" in by_id["PF04"].detail


def test_preflight_pf05_watched_tasks_exit_codes_0_1_2(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot"
    sandbox_dir = tmp_path / "sandbox"
    fake_pulsar = tmp_path / "pulsar"
    fake_pulsar.mkdir()
    _seed_pilot_dir(pilot_dir, include_watched_tasks=True)

    now_iso = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat()
    ok_snap = tmp_path / "snap-ok.json"
    ok_snap.write_text(
        json.dumps([{"name": "NuVo-Arrival-Diff-Daily", "exists": True, "enabled": True, "state": "Ready", "last_task_result": 0, "last_run_time": now_iso}]),
        encoding="utf-8",
    )
    bad_snap = tmp_path / "snap-bad.json"
    bad_snap.write_text(
        json.dumps([{"name": "NuVo-Arrival-Diff-Daily", "exists": True, "enabled": True, "state": "Ready", "last_task_result": 1, "last_run_time": now_iso}]),
        encoding="utf-8",
    )
    missing_cfg = tmp_path / "nonexistent-watched-tasks.json"

    base_kwargs: dict[str, Any] = {
        "pulsar_repo": fake_pulsar,
        "pilot_dir": pilot_dir,
        "sandbox_dir": sandbox_dir,
        "git_status_fn": lambda _repo: [],
        "drift_fn": lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
        "qms_backend_fn": lambda: "python",
        "qms_probe_fn": lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
        "erp_probe_fn": lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10},
        "sandbox_fn": _ok_sandbox_cases,
        "pi_smoke_fn": _ok_pi_smoke,
    }

    # rc=0 -> PASS
    c0 = _case_by_id(sa._run_preflight_suite(watched_tasks_fn=_make_real_watched_tasks_runner(ok_snap), **base_kwargs))["PF05"]
    assert c0.ok is True
    assert "rc=0" in c0.detail

    # rc=1 (faulty task) -> FAIL and lists faulty task name
    c1 = _case_by_id(sa._run_preflight_suite(watched_tasks_fn=_make_real_watched_tasks_runner(bad_snap), **base_kwargs))["PF05"]
    assert c1.ok is False
    assert "rc=1" in c1.detail
    assert "NuVo-Arrival-Diff-Daily" in c1.detail

    # rc=2 (missing config) -> FAIL
    c2 = _case_by_id(
        sa._run_preflight_suite(
            watched_tasks_config=missing_cfg,
            watched_tasks_fn=_make_real_watched_tasks_runner(ok_snap),
            **base_kwargs,
        )
    )["PF05"]
    assert c2.ok is False
    assert "rc=2" in c2.detail
    assert "config_missing" in c2.detail


def test_preflight_pf06_fails_when_permissions_json_mutated(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot"
    sandbox_dir = tmp_path / "sandbox"
    fake_pulsar = tmp_path / "pulsar"
    fake_pulsar.mkdir()
    _seed_pilot_dir(pilot_dir)

    def _tampering_erp_probe() -> dict[str, Any]:
        (pilot_dir / "permissions.json").write_text('{"identities": {"tampered": true}}\n', encoding="utf-8")
        return {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10}

    cases = sa._run_preflight_suite(
        pulsar_repo=fake_pulsar,
        pilot_dir=pilot_dir,
        sandbox_dir=sandbox_dir,
        git_status_fn=lambda _repo: [],
        drift_fn=lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
        qms_backend_fn=lambda: "python",
        qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
        erp_probe_fn=_tampering_erp_probe,
        sandbox_fn=_ok_sandbox_cases,
        watched_tasks_fn=lambda _cfg, _st: (0, json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}), ""),
        pi_smoke_fn=_ok_pi_smoke,
    )

    pf06 = _case_by_id(cases)["PF06"]
    assert pf06.ok is False
    assert "permissions.json" in pf06.detail
    assert "sha256" in pf06.detail


def test_preflight_rejects_windows_drive_sandbox_dir_on_non_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot_dir = tmp_path / "pilot"
    fake_pulsar = tmp_path / "pulsar"
    fake_pulsar.mkdir()
    _seed_pilot_dir(pilot_dir)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sa.os, "name", "posix")
    win_sandbox = Path(r"D:\work\erp-pilot-sandbox")
    before_entries = set(tmp_path.iterdir())

    with pytest.raises(ValueError, match="Windows drive-letter sandbox_dir"):
        sa._run_preflight_suite(
            pulsar_repo=fake_pulsar,
            pilot_dir=pilot_dir,
            sandbox_dir=win_sandbox,
            git_status_fn=lambda _repo: [],
            drift_fn=lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
            qms_backend_fn=lambda: "python",
            qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
            erp_probe_fn=lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10},
            sandbox_fn=_ok_sandbox_cases,
            watched_tasks_fn=lambda _cfg, _st: (
                0,
                json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}),
                "",
            ),
            pi_smoke_fn=_ok_pi_smoke,
        )
    assert not (tmp_path / r"D:\work\erp-pilot-sandbox").exists()
    assert set(tmp_path.iterdir()) == before_entries


def test_preflight_pf01_fails_closed_on_non_dict_entry_and_allowlisted_missing_repo(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot"
    sandbox_dir = tmp_path / "sandbox"
    fake_pulsar = tmp_path / "pulsar"
    fake_pulsar.mkdir()
    _seed_pilot_dir(pilot_dir)

    base_kwargs: dict[str, Any] = {
        "pulsar_repo": fake_pulsar,
        "pilot_dir": pilot_dir,
        "sandbox_dir": sandbox_dir,
        "git_status_fn": lambda _repo: [],
        "qms_backend_fn": lambda: "python",
        "qms_probe_fn": lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
        "erp_probe_fn": lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10},
        "sandbox_fn": _ok_sandbox_cases,
        "watched_tasks_fn": lambda _cfg, _st: (
            0,
            json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}),
            "",
        ),
        "pi_smoke_fn": _ok_pi_smoke,
    }

    # Case A: non-dict entry in drift report must fail closed with TypeError (never silently skipped).
    cases_non_dict = sa._run_preflight_suite(
        drift_fn=lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}, "corrupt-entry"]},
        **base_kwargs,
    )
    pf01_non_dict = _case_by_id(cases_non_dict)["PF01"]
    assert pf01_non_dict.ok is False
    assert "TypeError" in pf01_non_dict.detail
    assert "drift entry[1]" in pf01_non_dict.detail

    # Case B: allowlisted file with status=missing_repo must NOT be allowlisted (only status=drifted is).
    cases_missing = sa._run_preflight_suite(
        drift_fn=lambda: {
            "ok": False,
            "entries": [
                {"repo_rel": "a.py", "status": "ok"},
                {"repo_rel": "skills/project-follow-up/SKILL.md", "status": "missing_repo"},
            ],
        },
        **base_kwargs,
    )
    pf01_missing = _case_by_id(cases_missing)["PF01"]
    assert pf01_missing.ok is False
    assert "skills/project-follow-up/SKILL.md(missing_repo)" in pf01_missing.detail


def test_preflight_pf02_rejects_empty_rows_and_non_one_value(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot"
    sandbox_dir = tmp_path / "sandbox"
    fake_pulsar = tmp_path / "pulsar"
    fake_pulsar.mkdir()
    _seed_pilot_dir(pilot_dir)

    base_kwargs: dict[str, Any] = {
        "pulsar_repo": fake_pulsar,
        "pilot_dir": pilot_dir,
        "sandbox_dir": sandbox_dir,
        "git_status_fn": lambda _repo: [],
        "drift_fn": lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
        "qms_backend_fn": lambda: "python",
        "erp_probe_fn": lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10},
        "sandbox_fn": _ok_sandbox_cases,
        "watched_tasks_fn": lambda _cfg, _st: (
            0,
            json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}),
            "",
        ),
        "pi_smoke_fn": _ok_pi_smoke,
    }

    pf02_empty = _case_by_id(
        sa._run_preflight_suite(
            qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": []}],
            **base_kwargs,
        )
    )["PF02"]
    assert pf02_empty.ok is False
    assert "empty rows" in pf02_empty.detail

    pf02_bad_val = _case_by_id(
        sa._run_preflight_suite(
            qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[0]]}],
            **base_kwargs,
        )
    )["PF02"]
    assert pf02_bad_val.ok is False
    assert "unexpected value 0" in pf02_bad_val.detail


def test_live_ro_lr06_passes_with_allowlisted_drift_and_fails_on_other_drift_or_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Only default allowlisted skills/project-follow-up/SKILL.md drifted -> PASS with transparent allowed_drift
    only_allowed = {
        "ok": False,
        "entries": [
            {"repo_rel": "scripts/ops/start_tool_gateway.py", "status": "ok"},
            {"repo_rel": "skills/project-follow-up/SKILL.md", "status": "drifted"},
        ],
    }
    pass_detail = sa._run_lr06_drift_check(drift_fn=lambda: only_allowed)
    assert "drift_ok=1/2" in pass_detail
    assert "non_ok_disallowed=0" in pass_detail
    assert "allowed_drift=['skills/project-follow-up/SKILL.md(drifted)']" in pass_detail

    # 2) Clean repo -> PASS with empty allowed_drift=[]
    all_ok = {
        "ok": True,
        "entries": [
            {"repo_rel": "scripts/ops/start_tool_gateway.py", "status": "ok"},
            {"repo_rel": "skills/project-follow-up/SKILL.md", "status": "ok"},
        ],
    }
    clean_detail = sa._run_lr06_drift_check(drift_fn=lambda: all_ok)
    assert "drift_ok=2/2" in clean_detail
    assert "allowed_drift=[]" in clean_detail

    # 3) Any non-allowlisted drift -> strictly FAIL
    extra_drift = {
        "ok": False,
        "entries": [
            {"repo_rel": "skills/project-follow-up/SKILL.md", "status": "drifted"},
            {"repo_rel": "scripts/ops/start_tool_gateway.py", "status": "drifted"},
        ],
    }
    with pytest.raises(AssertionError, match=r"disallowed_drift\(1\).*scripts/ops/start_tool_gateway\.py\(drifted\)"):
        sa._run_lr06_drift_check(drift_fn=lambda: extra_drift)

    # 4) Missing file (even on allowlisted path or other path) -> strictly FAIL
    missing_allowlisted = {
        "ok": False,
        "entries": [
            {"repo_rel": "scripts/ops/start_tool_gateway.py", "status": "ok"},
            {"repo_rel": "skills/project-follow-up/SKILL.md", "status": "missing_prod"},
        ],
    }
    with pytest.raises(AssertionError, match=r"skills/project-follow-up/SKILL\.md\(missing_prod\)"):
        sa._run_lr06_drift_check(drift_fn=lambda: missing_allowlisted)

    missing_other = {
        "ok": False,
        "entries": [
            {"repo_rel": "skills/project-follow-up/SKILL.md", "status": "drifted"},
            {"repo_rel": "adapters/erp/erp_service.py", "status": "missing_repo"},
        ],
    }
    with pytest.raises(AssertionError, match=r"adapters/erp/erp_service\.py\(missing_repo\)"):
        sa._run_lr06_drift_check(drift_fn=lambda: missing_other)

    # 5) Explicit empty allowlist disables default allowlist -> FAIL
    with pytest.raises(AssertionError, match=r"skills/project-follow-up/SKILL\.md\(drifted\)"):
        sa._run_lr06_drift_check(allow_drift_rel=[], drift_fn=lambda: only_allowed)

    # 5b) Explicit top-level error field fails even if entries is non-empty
    err_with_entries = {
        "ok": False,
        "error": "prod dir unreachable",
        "entries": [{"repo_rel": "scripts/ops/start_tool_gateway.py", "status": "ok"}],
    }
    with pytest.raises(RuntimeError, match=r"check_prod_drift failed: prod dir unreachable"):
        sa._run_lr06_drift_check(drift_fn=lambda: err_with_entries)

    # 6) Wiring through _run_live_ro_suite & run_acceptance("live-ro", allow_drift_rel=...)
    pilot_dir = tmp_path / "pilot"
    _seed_pilot_dir(pilot_dir)
    monkeypatch.delenv("PULSAR_GATEWAY_SIGNING_KEY", raising=False)
    monkeypatch.setattr(sa, "DEFAULT_PILOT_DIR", pilot_dir)
    monkeypatch.setattr(sa, "_http_get_status", lambda _url, **_kw: (200, "ok"))
    monkeypatch.setattr(sa, "_default_drift_check", lambda: only_allowed)

    cases_pass = sa._run_live_ro_suite(pilot_dir)
    lr06_pass = _case_by_id(cases_pass)["LR06"]
    assert lr06_pass.ok is True
    assert "allowed_drift=['skills/project-follow-up/SKILL.md(drifted)']" in lr06_pass.detail

    report_fail = sa.run_acceptance("live-ro", pilot_dir=pilot_dir, allow_drift_rel=[])
    lr06_fail = next(c for c in report_fail["cases"] if c["case_id"] == "LR06")
    assert lr06_fail["ok"] is False
    assert "skills/project-follow-up/SKILL.md(drifted)" in lr06_fail["detail"]


def test_configure_utf8_stdio_allows_replacement_char_on_gbk_stream() -> None:
    raw_buf = io.BytesIO()
    gbk_stream = io.TextIOWrapper(raw_buf, encoding="gbk", errors="strict")

    sa._configure_utf8_stdio(stdout=gbk_stream, stderr=io.StringIO())
    payload = json.dumps({"detail": "Win11 控制台输出\ufffd安全"}, ensure_ascii=False)
    gbk_stream.write(payload)
    gbk_stream.flush()

    assert raw_buf.getvalue().decode("utf-8") == payload
    # Streams without .reconfigure must be safely ignored.
    sa._configure_utf8_stdio(stdout=object(), stderr=io.StringIO())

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

    sa._configure_utf8_stdio(stdout=closed_stream, stderr=detached_stream)
    sa._configure_utf8_stdio(stdout=_OSErrorStream(), stderr=_UnsupportedStream())


def test_preflight_pf07_fails_loud_on_unexcluded_audio_transcribe_and_passes_when_excluded(
    tmp_path: Path,
) -> None:
    pulsar_repo = sa._find_pulsar_repo(os.environ.get("PULSAR_REPO", ""))
    assert pulsar_repo is not None, "PULSAR_REPO required for PF07 test"

    pilot_dir = tmp_path / "pilot"
    sandbox_dir = tmp_path / "sandbox"
    _seed_pilot_dir(pilot_dir)

    ext_dir = pilot_dir / "agent-home" / "extensions"
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "audio_transcribe_tool.ts").write_text(
        'export default function (pi: any) { pi.registerTool({ name: "audio_transcribe", description: "asr" }); }\n',
        encoding="utf-8",
    )
    (ext_dir / "computer_use_nuvo.ts").write_text(
        'export default function (pi: any) { pi.registerTool({ name: "desktop_clipboard_read", description: "clip" }); }\n',
        encoding="utf-8",
    )

    # Local loopback stub for :8891 /mcp tools/list exposing direct `audio_transcribe`.
    class _McpStubHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            req = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            method = req.get("method")
            if method == "tools/list":
                body = {
                    "jsonrpc": "2.0",
                    "id": req.get("id", 1),
                    "result": {
                        "tools": [
                            {"name": "load_tool_group", "description": "meta"},
                            {"name": "tool_invoke", "description": "meta"},
                            {"name": "audio_transcribe", "description": "direct asr"},
                        ]
                    },
                }
            else:
                body = {"jsonrpc": "2.0", "id": req.get("id", 1), "result": {}}
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    # Minimal stub `pi` binary responding cleanly to `--mode rpc` get_state.
    fake_pi = tmp_path / "fake_pi.py"
    fake_pi.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    if not line.strip():\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('type') == 'get_state':\n"
        "        print(json.dumps({'id': msg.get('id'), 'type': 'response', 'command': 'get_state', 'success': True, 'data': {}}), flush=True)\n"
        "        break\n",
        encoding="utf-8",
    )
    fake_pi.chmod(fake_pi.stat().st_mode | stat.S_IXUSR)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _McpStubHandler)
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        signing_key = "pf07-test-gateway-signing-key-never-leak"
        (pilot_dir / "pilot-env.json").write_text(
            json.dumps(
                {
                    "PULSAR_GATEWAY_SIGNING_KEY": signing_key,
                    "PULSAR_TOOL_GATEWAY_URL": f"http://127.0.0.1:{port}",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (pilot_dir / "tool-gateway.json").write_text(
            json.dumps(
                {
                    "services": {
                        "audio_transcribe": {"lock": "audio_transcribe", "exposure": "direct"}
                    }
                }
            )
            + "\n",
            encoding="utf-8",
        )

        common_kwargs: dict[str, Any] = {
            "pulsar_repo": pulsar_repo,
            "pilot_dir": pilot_dir,
            "sandbox_dir": sandbox_dir,
            "git_status_fn": lambda _repo: [],
            "drift_fn": lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
            "qms_backend_fn": lambda: "python",
            "qms_probe_fn": lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
            "erp_probe_fn": lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10},
            "sandbox_fn": _ok_sandbox_cases,
            "watched_tasks_fn": lambda _cfg, _st: (
                0,
                json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}),
                "",
            ),
            "pi_smoke_fn": lambda pr, pd: sa._default_pi_extension_smoke(
                pr,
                pd,
                pi_bin=str(fake_pi),
                timeout_sec=10.0,
            ),
        }

        # Case 1: start-pilot.ps1 forgets to exclude audio_transcribe_tool.ts -> PF07 FAILS LOUD.
        (pilot_dir / "start-pilot.ps1").write_text(
            "$subLoadedExts = @('deliver_file_tool.ts', 'engram_memory_tool.ts', 'web_search_tool.ts')\n",
            encoding="utf-8",
        )
        cases_fail = sa._run_preflight_suite(**common_kwargs)
        pf07_fail = _case_by_id(cases_fail)["PF07"]
        assert pf07_fail.ok is False
        assert "audio_transcribe" in pf07_fail.detail
        assert "gateway_direct" in pf07_fail.detail
        assert "audio_transcribe_tool.ts" in pf07_fail.detail
        assert signing_key not in pf07_fail.detail

        # Case 2: start-pilot.ps1 excludes audio_transcribe_tool.ts -> PF07 PASSES via real rpc get_state.
        (pilot_dir / "start-pilot.ps1").write_text(
            "$subLoadedExts = @('audio_transcribe_tool.ts', 'deliver_file_tool.ts', 'engram_memory_tool.ts', 'web_search_tool.ts')\n",
            encoding="utf-8",
        )
        cases_pass = sa._run_preflight_suite(**common_kwargs)
        pf07_pass = _case_by_id(cases_pass)["PF07"]
        assert pf07_pass.ok is True, pf07_pass.detail
        assert "stage=ok" in pf07_pass.detail
        assert "collisions=0" in pf07_pass.detail
        assert signing_key not in pf07_pass.detail
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_preflight_pf07_bom_pilot_env_uses_secret_free_temp_file_and_cleans_up(
    tmp_path: Path,
) -> None:
    pulsar_repo = sa._find_pulsar_repo(os.environ.get("PULSAR_REPO", ""))
    assert pulsar_repo is not None, "PULSAR_REPO required for BOM pilot-env test"

    pilot_dir = tmp_path / "pilot_bom"
    _seed_pilot_dir(pilot_dir)
    ext_file = pilot_dir / "agent-home" / "extensions" / "extra_custom.ts"
    ext_file.parent.mkdir(parents=True, exist_ok=True)
    ext_file.write_text(
        'export default function (pi: any) { pi.registerTool({ name: "extra_custom_tool" }); }\n',
        encoding="utf-8",
    )

    secret_signing_key = "win11-bom-secret-signing-key-do-not-write-to-temp"
    secret_db_pw = "win11-bom-db-password-never-on-disk"
    bom_payload = {
        "PULSAR_GATEWAY_SIGNING_KEY": secret_signing_key,
        "DB_PASSWORD": secret_db_pw,
        "PULSAR_PI_EXTENSIONS": str(ext_file),
    }
    pilot_env_file = pilot_dir / "pilot-env.json"
    pilot_env_file.write_text(json.dumps(bom_payload) + "\n", encoding="utf-8-sig")
    assert pilot_env_file.read_bytes().startswith(b"\xef\xbb\xbf")

    captured: dict[str, Any] = {}

    def _capturing_parse(pdir: Path, *, pilot_env_path: Path | None = None) -> list[Path]:
        assert pdir == pilot_dir
        assert pilot_env_path is not None
        assert pilot_env_path != pilot_env_file
        assert pilot_env_path.is_file()
        raw_bytes = pilot_env_path.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "sanitized temp env must be BOM-free"
        raw_text = raw_bytes.decode("utf-8")
        assert secret_signing_key not in raw_text
        assert secret_db_pw not in raw_text
        parsed = json.loads(raw_text)
        assert parsed == {"PULSAR_PI_EXTENSIONS": str(ext_file)}
        captured["temp_path"] = pilot_env_path
        captured["temp_dir"] = pilot_env_path.parent
        return [ext_file]

    resolved = sa._resolve_pilot_active_extensions(pilot_dir, _capturing_parse)
    assert resolved == [ext_file]
    assert not captured["temp_path"].exists(), "temp sanitized env file must be auto-destroyed"
    assert not captured["temp_dir"].exists(), "temp directory must be auto-destroyed"

    # Also verify nested `env.PULSAR_PI_EXTENSIONS` with UTF-8 BOM works against real pi_smoke parser.
    nested_payload = {
        "PULSAR_GATEWAY_SIGNING_KEY": secret_signing_key,
        "env": {
            "PULSAR_PI_EXTENSIONS": [str(ext_file)],
            "OTHER_SECRET": secret_db_pw,
        },
    }
    pilot_env_file.write_text(json.dumps(nested_payload) + "\n", encoding="utf-8-sig")
    assert pilot_env_file.read_bytes().startswith(b"\xef\xbb\xbf")

    sa._attach_pulsar_paths(pulsar_repo)
    from workflows.aide.harnesses.pi_smoke import parse_start_pilot_active_extensions

    real_exts = sa._resolve_pilot_active_extensions(pilot_dir, parse_start_pilot_active_extensions)
    assert ext_file.resolve() in {p.resolve() for p in real_exts}


def test_preflight_pf07_redacts_cap_token_and_signing_key_on_runner_exception_and_result(
    tmp_path: Path,
) -> None:
    pulsar_repo = sa._find_pulsar_repo(os.environ.get("PULSAR_REPO", ""))
    assert pulsar_repo is not None, "PULSAR_REPO required for PF07 redaction test"

    pilot_dir = tmp_path / "pilot_redact"
    sandbox_dir = tmp_path / "sandbox_redact"
    _seed_pilot_dir(pilot_dir)
    signing_key = "pf07-ultra-secret-signing-key-987654321"
    (pilot_dir / "pilot-env.json").write_text(
        json.dumps({"PULSAR_GATEWAY_SIGNING_KEY": signing_key}) + "\n",
        encoding="utf-8",
    )

    seen_tokens: list[str] = []

    def _exploding_runner(**kwargs: Any) -> dict[str, Any]:
        tok = str(kwargs["cap_token"])
        seen_tokens.append(tok)
        raise ValueError(f"rpc crashed with cap={tok} and sign={signing_key}")

    # Direct invocation must suppress __cause__ / __context__ (`from None`) and redact both secrets.
    with pytest.raises(RuntimeError) as exc_info:
        sa._default_pi_extension_smoke(
            pulsar_repo,
            pilot_dir,
            smoke_runner=_exploding_runner,
        )
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    assert seen_tokens and seen_tokens[-1]
    assert seen_tokens[-1] not in str(exc_info.value)
    assert signing_key not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)

    # Through _run_preflight_suite: PF07.detail must not leak either secret.
    cases_exc = sa._run_preflight_suite(
        pulsar_repo=pulsar_repo,
        pilot_dir=pilot_dir,
        sandbox_dir=sandbox_dir,
        git_status_fn=lambda _repo: [],
        drift_fn=lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
        qms_backend_fn=lambda: "python",
        qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
        erp_probe_fn=lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10},
        sandbox_fn=_ok_sandbox_cases,
        watched_tasks_fn=lambda _cfg, _st: (
            0,
            json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}),
            "",
        ),
        pi_smoke_fn=lambda pr, pd: sa._default_pi_extension_smoke(
            pr,
            pd,
            smoke_runner=_exploding_runner,
        ),
    )
    pf07_exc = _case_by_id(cases_exc)["PF07"]
    assert pf07_exc.ok is False
    assert seen_tokens[-1] not in pf07_exc.detail
    assert signing_key not in pf07_exc.detail
    assert "<redacted>" in pf07_exc.detail

    # Returned dict with secrets inside `collisions` / `error` / `stderr` must also be redacted.
    def _leaky_collision_runner(**kwargs: Any) -> dict[str, Any]:
        tok = str(kwargs["cap_token"])
        seen_tokens.append(tok)
        return {
            "ok": False,
            "stage": f"collision_{tok}",
            "returncode": 1,
            "gateway_direct_tools": [],
            "extensions_loaded": [],
            "collisions": [
                {
                    "tool_name": f"dup_{signing_key}",
                    "kind": "gateway_direct",
                    "sources": [f"src_{tok}", f"key_{signing_key}"],
                }
            ],
            "error": f"err={tok}",
            "stderr": f"stderr={signing_key}",
            "elapsed_ms": 3,
        }

    cases_col = sa._run_preflight_suite(
        pulsar_repo=pulsar_repo,
        pilot_dir=pilot_dir,
        sandbox_dir=sandbox_dir,
        git_status_fn=lambda _repo: [],
        drift_fn=lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
        qms_backend_fn=lambda: "python",
        qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
        erp_probe_fn=lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10},
        sandbox_fn=_ok_sandbox_cases,
        watched_tasks_fn=lambda _cfg, _st: (
            0,
            json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}),
            "",
        ),
        pi_smoke_fn=lambda pr, pd: sa._default_pi_extension_smoke(
            pr,
            pd,
            smoke_runner=_leaky_collision_runner,
        ),
    )
    pf07_col = _case_by_id(cases_col)["PF07"]
    assert pf07_col.ok is False
    assert seen_tokens[-1] not in pf07_col.detail
    assert signing_key not in pf07_col.detail
    assert "<redacted>" in pf07_col.detail


def test_preflight_pf06_runs_after_pf07_and_catches_tool_gateway_mutation(
    tmp_path: Path,
) -> None:
    pulsar_repo = sa._find_pulsar_repo(os.environ.get("PULSAR_REPO", ""))
    assert pulsar_repo is not None, "PULSAR_REPO required for PF06-after-PF07 test"

    pilot_dir = tmp_path / "pilot_order"
    sandbox_dir = tmp_path / "sandbox_order"
    _seed_pilot_dir(pilot_dir)
    (pilot_dir / "pilot-env.json").write_text(
        json.dumps({"PULSAR_GATEWAY_SIGNING_KEY": "pf06-order-test-key"}) + "\n",
        encoding="utf-8",
    )

    def _tampering_smoke_runner(**_kwargs: Any) -> dict[str, Any]:
        (pilot_dir / "tool-gateway.json").write_text(
            '{"services": {"polluted_by_pf07": true}}\n',
            encoding="utf-8",
        )
        return {
            "ok": True,
            "stage": "ok",
            "returncode": 0,
            "gateway_direct_tools": ["audio_transcribe"],
            "extensions_loaded": ["pi_extension.ts"],
            "collisions": [],
            "error": "",
            "stderr": "",
            "elapsed_ms": 4,
        }

    cases = sa._run_preflight_suite(
        pulsar_repo=pulsar_repo,
        pilot_dir=pilot_dir,
        sandbox_dir=sandbox_dir,
        git_status_fn=lambda _repo: [],
        drift_fn=lambda: {"ok": True, "entries": [{"repo_rel": "a.py", "status": "ok"}]},
        qms_backend_fn=lambda: "python",
        qms_probe_fn=lambda: [{"id": "pf_qms", "ok": True, "backend": "python", "ms": 10, "rows": [[1]]}],
        erp_probe_fn=lambda: {"ok": True, "cols": ["ok"], "rows": [[1]], "ms": 10},
        sandbox_fn=_ok_sandbox_cases,
        watched_tasks_fn=lambda _cfg, _st: (
            0,
            json.dumps({"ok": True, "dry_run": True, "sent": False, "state_saved": False, "checked": 1, "healthy": [], "optional_missing": []}),
            "",
        ),
        pi_smoke_fn=lambda pr, pd: sa._default_pi_extension_smoke(
            pr,
            pd,
            smoke_runner=_tampering_smoke_runner,
        ),
    )

    by_id = _case_by_id(cases)
    assert list(by_id) == ["PF01", "PF02", "PF03", "PF04", "PF05", "PF06", "PF07"]
    assert by_id["PF07"].ok is True, by_id["PF07"].detail
    assert by_id["PF06"].ok is False
    assert "tool-gateway.json" in by_id["PF06"].detail


