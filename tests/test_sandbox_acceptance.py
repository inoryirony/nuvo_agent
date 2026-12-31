"""Unit tests for NuVo sandbox_acceptance.py (S01-S14 & preflight PF01-PF06)."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import subprocess
import sys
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
    )

    by_id = _case_by_id(cases)
    assert list(by_id) == ["PF01", "PF02", "PF03", "PF04", "PF05", "PF06"]
    assert all(c.ok for c in cases), [(c.case_id, c.detail) for c in cases if not c.ok]
    assert "skills/project-follow-up/SKILL.md(drifted)" in by_id["PF01"].detail
    assert "backend=python" in by_id["PF02"].detail
    assert "db=newnuvo" in by_id["PF03"].detail
    assert "sandbox=4/4" in by_id["PF04"].detail
    assert "config_fallback=config/watched-tasks.example.json" in by_id["PF05"].detail
    assert "unchanged=7/7" in by_id["PF06"].detail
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

