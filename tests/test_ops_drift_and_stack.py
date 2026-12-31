from __future__ import annotations

import json
import re
from pathlib import Path

from scripts.ops import check_prod_drift, check_ps1_ast

REPO_ROOT = Path(__file__).resolve().parents[1]
STACK_PS1 = REPO_ROOT / "scripts" / "ops" / "start-pulsar-stack.ps1"
WATCHED_EXAMPLE = REPO_ROOT / "config" / "watched-tasks.example.json"


def _extract_ps1_function_body(script_text: str, func_name: str) -> str:
    match = re.search(rf"function\s+{re.escape(func_name)}\s*\{{", script_text)
    assert match is not None, f"function {func_name} not found"
    depth = 0
    start = match.end() - 1
    for idx in range(start, len(script_text)):
        ch = script_text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return script_text[start : idx + 1]
    raise AssertionError(f"unterminated function {func_name}")


def test_all_skills_registered_in_prod_drift() -> None:
    skill_files = sorted((REPO_ROOT / "skills").glob("*/SKILL.md"))
    assert len(skill_files) >= 11
    skill_mappings = [m for m in check_prod_drift.DEFAULT_MAPPINGS if m.group == "skills"]
    by_rel = {m.repo_rel: m for m in skill_mappings}

    expected_rels = {p.relative_to(REPO_ROOT).as_posix() for p in skill_files}
    assert set(by_rel) == expected_rels

    for skill_path in skill_files:
        name = skill_path.parent.name
        rel = skill_path.relative_to(REPO_ROOT).as_posix()
        mapping = by_rel[rel]
        assert (REPO_ROOT / mapping.repo_rel).is_file(), f"missing skill source: {mapping.repo_rel}"
        assert mapping.prod_path == rf"D:\work\erp-pilot\agent-home\skills\{name}\SKILL.md"


def test_all_host_prompts_groups_extensions_and_skills_registered_in_prod_drift() -> None:
    by_rel = {m.repo_rel: m for m in check_prod_drift.DEFAULT_MAPPINGS}
    assert len(by_rel) == len(check_prod_drift.DEFAULT_MAPPINGS), "duplicate repo_rel in DEFAULT_MAPPINGS"
    assert len(check_prod_drift.DEFAULT_MAPPINGS) >= 86

    skill_rels = {p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "skills").glob("*/SKILL.md")}
    ext_rels = {
        p.relative_to(REPO_ROOT).as_posix()
        for p in (REPO_ROOT / "extensions").iterdir()
        if p.is_file() and p.suffix in {".ts", ".py"}
    }
    group_rels = {p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "prompts" / "groups").glob("*.md")}
    host_prompt_rels = {p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "prompts" / "host").rglob("*.md")}

    expected_all = skill_rels | ext_rels | group_rels | host_prompt_rels
    missing = sorted(expected_all - set(by_rel))
    assert not missing, f"unregistered prod drift files: {missing}"

    # Verify the 6 non-dws host prompts map to D:\work\erp-pilot\prompts\<subpath>
    other_host_rels = {rel for rel in host_prompt_rels if not rel.startswith("prompts/host/dws/")}
    assert len(other_host_rels) >= 6
    for rel in sorted(other_host_rels):
        mapping = by_rel[rel]
        assert mapping.group == "prompts-host-other"
        win_tail = rel.removeprefix("prompts/host/").replace("/", "\\")
        assert mapping.prod_path == rf"D:\work\erp-pilot\prompts\{win_tail}"

    # Repo-only reference prompt must stay excluded from prod drift mappings.
    assert "prompts/erp-query-discipline.md" not in by_rel

    # Every registered mapping must target a unique prod_path (case-insensitive for Windows).
    prod_paths_lower = [m.prod_path.lower() for m in check_prod_drift.DEFAULT_MAPPINGS]
    assert len(prod_paths_lower) == len(set(prod_paths_lower)), (
        "duplicate prod_path targets in DEFAULT_MAPPINGS"
    )

    # Every registered mapping in covered groups must exist on disk.
    covered_groups = {"skills", "extensions", "prompts-groups", "prompts-dws", "prompts-host-other"}
    for m in check_prod_drift.DEFAULT_MAPPINGS:
        if m.group in covered_groups:
            assert (REPO_ROOT / m.repo_rel).is_file(), f"orphan prod drift mapping: {m.repo_rel}"


def test_watched_tasks_example_schema() -> None:
    assert WATCHED_EXAMPLE.is_file()
    data = json.loads(WATCHED_EXAMPLE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    tasks = data.get("tasks")
    assert isinstance(tasks, list) and tasks

    names: set[str] = set()
    for item in tasks:
        assert isinstance(item, dict)
        name = item.get("name")
        assert isinstance(name, str) and name.strip()
        assert name not in names, f"duplicate task name: {name}"
        names.add(name)

        max_stale = item.get("max_stale_hours")
        assert isinstance(max_stale, (int, float)) and not isinstance(max_stale, bool) and max_stale > 0

        allowed = item.get("allowed_results")
        assert isinstance(allowed, list) and allowed
        assert all(isinstance(code, int) and not isinstance(code, bool) for code in allowed)
        assert 0 in allowed and 267009 in allowed

    assert {"NuVo-Arrival-Diff-Daily", "NuVo-Access-Sync", "NuVo-OA-Template-Sync"} <= names


def test_start_pulsar_stack_watched_tasks_warn_only_and_encoding() -> None:
    assert check_ps1_ast.check_encoding(STACK_PS1, fix=False) == []
    raw = STACK_PS1.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw[3:].decode("utf-8")

    for token in (
        "NUVO_WATCHED_TASKS_FILE",
        "Join-Path $root 'watched-tasks.json'",
        "InvariantCulture",
        "Get-ScheduledTaskInfo",
        "Write-Alert",
        "Test-WatchedScheduledTasks",
    ):
        assert token in text, f"missing expected token: {token}"

    fn_body = _extract_ps1_function_body(text, "Test-WatchedScheduledTasks")
    assert "Write-Alert" in fn_body
    assert "-level 'warn'" in fn_body
    assert "Add-Failure" not in fn_body
    assert "$failures" not in fn_body
    assert re.search(r"\bexit\b", fn_body) is None
