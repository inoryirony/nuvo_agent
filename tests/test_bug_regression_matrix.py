"""Machine-verified integrity, zero-PII, and real-test-existence gates for bug_regression_matrix.json."""

from __future__ import annotations

import ast
import collections
import json
import os
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
MATRIX_PATH = REPO_ROOT / "tests" / "bug_regression_matrix.json"

VALID_STATUSES = frozenset({"covered", "gap", "backlog"})
VALID_REPOS = frozenset({"nuvo_agent", "pulsar"})
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

PII_AND_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cn_mobile", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    (
        "cn_id_card",
        re.compile(
            r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
        ),
    ),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9]{16,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("gh_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}")),
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----")),
    ("dingtalk_cid", re.compile(r"\bcid[A-Za-z0-9+/=]{16,}")),
    ("long_numeric_uid", re.compile(r"(?<!\d)\d{15,}(?!\d)")),
)


def _load_matrix() -> dict[str, Any]:
    raw = json.loads(MATRIX_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def _find_pulsar_root() -> Path | None:
    env_p = os.environ.get("PULSAR_REPO", "").strip()
    candidates = [Path(env_p)] if env_p else []
    candidates.append(REPO_ROOT.parent / "pulsar")
    for cand in candidates:
        if (cand / "workflows" / "aide").is_dir():
            return cand
    return None


def _collect_defined_symbols(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8-sig"), filename=str(py_path))
    symbols: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.add(node.name)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.add(f"{node.name}.{item.name}")
    return symbols


def test_matrix_schema_completeness_and_summary_consistency() -> None:
    doc = _load_matrix()
    assert doc.get("schema_version") == 1
    assert isinstance(doc.get("source"), str) and doc["source"].strip()

    entries = doc.get("entries")
    assert isinstance(entries, list)
    assert len(entries) == 54

    line_nos: list[int] = []
    real_indices: list[int] = []
    smoke_count = 0
    real_status_counts: collections.Counter[str] = collections.Counter()
    all_status_counts: collections.Counter[str] = collections.Counter()

    for idx, entry in enumerate(entries, start=1):
        assert isinstance(entry, dict), f"entry #{idx} must be object"
        line_no = entry.get("line_no")
        real_index = entry.get("real_index")
        is_smoke = entry.get("is_smoke_probe")
        date_str = entry.get("date")
        category = entry.get("category")
        summary = entry.get("summary")
        status = entry.get("status")
        covered_by = entry.get("covered_by")

        assert line_no == idx, f"expected contiguous line_no={idx}, got {line_no!r}"
        line_nos.append(line_no)
        assert isinstance(is_smoke, bool)
        assert isinstance(date_str, str) and DATE_RE.fullmatch(date_str), f"bad date at #{idx}: {date_str!r}"
        assert isinstance(category, str) and category.strip()
        assert isinstance(summary, str) and summary.strip()
        assert status in VALID_STATUSES, f"invalid status at #{idx}: {status!r}"
        assert isinstance(covered_by, list)

        if idx <= 3:
            assert is_smoke is True, f"line #{idx} must be smoke probe"
            assert real_index is None, f"smoke probe #{idx} must have real_index=null"
            smoke_count += 1
        else:
            assert is_smoke is False, f"line #{idx} must be real incident"
            assert real_index == idx - 3, f"expected real_index={idx - 3}, got {real_index!r}"
            real_indices.append(real_index)
            real_status_counts[status] += 1

        all_status_counts[status] += 1

        if status == "covered":
            assert covered_by, f"covered entry #{idx} must declare at least one covered_by item"
            for ref in covered_by:
                assert isinstance(ref, dict), f"covered_by item at #{idx} must be object"
                assert ref.get("repo") in VALID_REPOS, f"bad repo at #{idx}: {ref!r}"
                assert isinstance(ref.get("path"), str) and ref["path"].strip()
                assert isinstance(ref.get("test"), str) and ref["test"].strip()
        else:
            assert covered_by == [], f"non-covered entry #{idx} ({status}) must have empty covered_by"

    assert line_nos == list(range(1, 55))
    assert real_indices == list(range(1, 52))
    assert smoke_count == 3

    summary_block = doc.get("summary")
    assert isinstance(summary_block, dict)
    assert summary_block["total_entries"] == 54
    assert summary_block["smoke_probes"] == 3
    assert summary_block["real_incidents"] == 51
    assert summary_block["real_by_status"] == {
        "covered": 37,
        "gap": 10,
        "backlog": 4,
    }
    assert dict(real_status_counts) == summary_block["real_by_status"]
    assert summary_block["all_by_status"] == {
        "covered": all_status_counts["covered"],
        "gap": all_status_counts["gap"],
        "backlog": all_status_counts["backlog"],
    }
    expected_pct = round((real_status_counts["covered"] / 51.0) * 100.0, 1)
    assert summary_block["coverage_rate_pct"] == expected_pct


def test_matrix_contains_zero_pii_or_secrets() -> None:
    raw_text = MATRIX_PATH.read_text(encoding="utf-8")
    hits: list[str] = []
    for label, pattern in PII_AND_SECRET_PATTERNS:
        for match in pattern.finditer(raw_text):
            hits.append(f"{label}:{match.group(0)[:24]}")
    assert not hits, f"PII/secret patterns detected in bug_regression_matrix.json: {hits}"


def test_matrix_covered_references_exist_on_disk_and_in_ast() -> None:
    doc = _load_matrix()
    pulsar_root = _find_pulsar_root()
    symbol_cache: dict[Path, set[str]] = {}
    checked_nuvo = 0
    checked_pulsar = 0
    missing: list[str] = []

    for entry in doc["entries"]:
        if entry["status"] != "covered":
            continue
        line_no = entry["line_no"]
        for ref in entry["covered_by"]:
            repo = ref["repo"]
            rel_path = ref["path"]
            test_name = ref["test"]
            if repo == "nuvo_agent":
                base_root = REPO_ROOT.resolve()
                target = (base_root / rel_path).resolve()
                checked_nuvo += 1
            elif repo == "pulsar":
                if pulsar_root is None:
                    continue
                base_root = pulsar_root.resolve()
                target = (base_root / rel_path).resolve()
                checked_pulsar += 1
            else:
                missing.append(f"#{line_no}: unknown repo {repo!r}")
                continue

            if not target.is_relative_to(base_root):
                missing.append(f"#{line_no}: path escapes {repo} root: {rel_path!r}")
                continue

            if not target.is_file():
                missing.append(f"#{line_no}: missing file {repo}/{rel_path}")
                continue
            symbols = symbol_cache.get(target)
            if symbols is None:
                symbols = _collect_defined_symbols(target)
                symbol_cache[target] = symbols
            if test_name not in symbols:
                missing.append(f"#{line_no}: symbol {test_name!r} not found in {repo}/{rel_path}")

    assert checked_nuvo > 0, "expected nuvo_agent covered_by references to be verified"
    if pulsar_root is not None:
        assert checked_pulsar > 0, "expected pulsar covered_by references to be verified when ../pulsar exists"
    assert not missing, "stale or fabricated coverage references:\n" + "\n".join(missing)
