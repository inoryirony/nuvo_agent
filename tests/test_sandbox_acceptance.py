"""Unit tests for NuVo sandbox_acceptance.py (S01-S14)."""

from __future__ import annotations

import os
from pathlib import Path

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
