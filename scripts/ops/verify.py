#!/usr/bin/env python3
"""Unified hardening verification gate for `nuvo_agent`.

Modes:
  - ``--mode fast`` (default, used by `.githooks/pre-push` and CI):
      1. ``ruff_ratchet``   : Ruff 37-rule lint check against `scripts/ops/ruff_baseline.json`
                              (strictly monotonic shrink-only; any file×rule count increase or
                              new file violation fails with exit code 1).
      2. ``ps1_encoding``   : `scripts/ops/check_ps1_ast.py` (single UTF-8 BOM + CRLF).
      3. ``repo_contracts`` : `scripts/ops/check_repo_contracts.py` (10 static & primitive gates).
      4. ``eval_bench``     : `scripts/eval_bench.py --tier all-offline` (runs whenever Pulsar is
                              available; explicitly reported as skipped in standalone CI without
                              `../pulsar`, never silently swallowing errors).
  - ``--mode full``:
      Runs all ``fast`` steps plus ``pytest -q --ignore=services/srm tests/`` (full suite when
      Pulsar is available; standalone non-Pulsar test suite when running without `../pulsar`).

Baseline management:
  - ``--update-baseline``: strictly monotonic shrink-only update of `scripts/ops/ruff_baseline.json`.
    Refuses with exit code 1 if ANY `(file, code)` count increased or appeared newly.
  - ``--init-baseline``: creates `scripts/ops/ruff_baseline.json` only when it does not exist yet.
"""

from __future__ import annotations

import argparse
import collections
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE_PATH = REPO_ROOT / "scripts" / "ops" / "ruff_baseline.json"
DEFAULT_RUFF_TARGETS: tuple[str, ...] = ("adapters", "extensions", "scripts", "services", "tests")
EXCLUDED_PREFIXES: tuple[str, ...] = ("services/srm/",)

# Existing test modules that import Pulsar (`workflows.aide.*` / `adapters._common`) and
# therefore require `../pulsar` on PYTHONPATH. Used ONLY in standalone mode (when Pulsar is
# unavailable); whenever Pulsar is present, ALL tests under `tests/` run unconditionally.
PULSAR_DEPENDENT_TESTS: tuple[str, ...] = (
    "tests/test_access_self_service.py",
    "tests/test_delivery_note_ledger.py",
    "tests/test_docs_legacy_adapters.py",
    "tests/test_domain_services.py",
    "tests/test_erp_cg_plan_draft.py",
    "tests/test_erp_kit_check.py",
    "tests/test_erp_legacy_adapters.py",
    "tests/test_erp_mrp_compile.py",
    "tests/test_erp_pipe.py",
    "tests/test_erp_plan_draft.py",
    "tests/test_erp_po_confirm.py",
    "tests/test_erp_sql.py",
    "tests/test_erp_stock_draft.py",
    "tests/test_eval_bench.py",
    "tests/test_gateway_migrated_tools.py",
    "tests/test_group_instructions.py",
    "tests/test_ickey_adapter.py",
    "tests/test_identity_ssot_and_onboard.py",
    "tests/test_image_ops.py",
    "tests/test_lan_share_sync_depts.py",
    "tests/test_lane_python_and_isolation.py",
    "tests/test_oa_template_engine.py",
    "tests/test_oa_template_workflow.py",
    "tests/test_oa_voucher.py",
    "tests/test_pilot_env_and_oa_sync.py",
    "tests/test_qms_legacy_adapters.py",
    "tests/test_qms_patrol_write.py",
    "tests/test_qms_process_write.py",
    "tests/test_qms_qa_draft.py",
    "tests/test_qms_sql_backend.py",
    "tests/test_qms_tracking_write.py",
    "tests/test_sandbox_acceptance.py",
    "tests/test_template_validator.py",
    "tests/test_two_phase.py",
)


def _resolve_ruff_bin(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    # Do NOT `.resolve()` sys.executable: venv python is a symlink to the base interpreter,
    # whereas `ruff` lives in the venv's bin/Scripts directory alongside the symlink.
    search_dirs = [
        Path(sys.executable).parent,
        REPO_ROOT / ".venv" / "bin",
        REPO_ROOT / ".venv" / "Scripts",
    ]
    exe_names = ("ruff.exe", "ruff") if os.name == "nt" else ("ruff", "ruff.exe")
    for directory in search_dirs:
        for name in exe_names:
            cand = directory / name
            if cand.is_file():
                return str(cand)
    found = shutil.which("ruff")
    if found:
        return found
    raise RuntimeError("ruff executable not found in current venv or PATH")


def _normalize_rel_path(raw_filename: str, root: Path) -> str:
    root_resolved = root.resolve()
    p = Path(raw_filename)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            return p.as_posix()
    return p.as_posix().removeprefix("./")


def collect_ruff_violations(
    root: Path = REPO_ROOT,
    *,
    targets: Sequence[str] = DEFAULT_RUFF_TARGETS,
    ruff_bin: str | None = None,
) -> tuple[dict[str, dict[str, int]], list[dict[str, Any]]]:
    """Run `ruff check --output-format=json` and aggregate `(rel_path, code) -> count`."""
    binary = _resolve_ruff_bin(ruff_bin)
    existing_targets = [t for t in targets if (root / t).exists()]
    if not existing_targets:
        return {}, []

    cmd = [binary, "check", "--output-format=json", "--no-cache", *existing_targets]
    proc = subprocess.run(
        cmd,
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode not in (0, 1):
        raise RuntimeError(
            f"ruff check exited with unexpected rc={proc.returncode}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )

    raw_out = proc.stdout.strip()
    if not raw_out:
        raise RuntimeError(
            f"ruff check produced empty stdout (rc={proc.returncode}): "
            f"{proc.stderr.strip() or '<no stderr>'}"
        )
    diagnostics = json.loads(raw_out)
    if not isinstance(diagnostics, list):
        raise TypeError(f"unexpected ruff JSON output type: {type(diagnostics).__name__}")
    if proc.returncode == 1 and not diagnostics:
        raise RuntimeError(
            "ruff check exited with rc=1 but emitted 0 JSON diagnostics "
            f"(stderr: {proc.stderr.strip() or '<no stderr>'})"
        )

    counts: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    filtered_diags: list[dict[str, Any]] = []
    for item in diagnostics:
        if not isinstance(item, dict):
            continue
        rel = _normalize_rel_path(str(item.get("filename") or ""), root)
        if any(rel.startswith(prefix) for prefix in EXCLUDED_PREFIXES):
            continue
        code = str(item.get("code") or "").strip() or "UNKNOWN"
        counts[rel][code] += 1
        filtered_diags.append(
            {
                "file": rel,
                "row": (item.get("location") or {}).get("row"),
                "code": code,
                "message": str(item.get("message") or ""),
            }
        )

    normalized: dict[str, dict[str, int]] = {
        rel: {code: int(cnt) for code, cnt in sorted(code_map.items())}
        for rel, code_map in sorted(counts.items())
    }
    return normalized, filtered_diags


def compare_ruff_baseline(
    current: Mapping[str, Mapping[str, int]],
    baseline_entries: Mapping[str, Mapping[str, int]],
) -> dict[str, Any]:
    """Compare current `(file, code) -> count` against baseline (monotonic shrink-only)."""
    regressions: list[dict[str, Any]] = []
    improved: list[dict[str, Any]] = []
    by_code: collections.Counter[str] = collections.Counter()

    all_files = sorted(set(current.keys()) | set(baseline_entries.keys()))
    total_current = 0
    total_baseline = 0

    for rel in all_files:
        cur_codes = current.get(rel, {})
        base_codes = baseline_entries.get(rel, {})
        for code in sorted(set(cur_codes.keys()) | set(base_codes.keys())):
            cur_cnt = int(cur_codes.get(code, 0))
            base_cnt = int(base_codes.get(code, 0))
            total_current += cur_cnt
            total_baseline += base_cnt
            if cur_cnt > 0:
                by_code[code] += cur_cnt
            if cur_cnt > base_cnt:
                regressions.append(
                    {
                        "file": rel,
                        "code": code,
                        "baseline": base_cnt,
                        "current": cur_cnt,
                        "delta": cur_cnt - base_cnt,
                    }
                )
            elif cur_cnt < base_cnt:
                improved.append(
                    {
                        "file": rel,
                        "code": code,
                        "baseline": base_cnt,
                        "current": cur_cnt,
                        "delta": cur_cnt - base_cnt,
                    }
                )

    return {
        "ok": not regressions,
        "total_current": total_current,
        "total_baseline": total_baseline,
        "by_code": dict(sorted(by_code.items())),
        "regressions": regressions,
        "improved": improved,
    }


def _build_baseline_payload(
    entries: Mapping[str, Mapping[str, int]],
    *,
    targets: Sequence[str] = DEFAULT_RUFF_TARGETS,
) -> dict[str, Any]:
    cleaned_entries: dict[str, dict[str, int]] = {}
    by_code: collections.Counter[str] = collections.Counter()
    total = 0
    for rel in sorted(entries.keys()):
        codes = {c: int(n) for c, n in sorted(entries[rel].items()) if int(n) > 0}
        if not codes:
            continue
        cleaned_entries[rel] = codes
        for c, n in codes.items():
            by_code[c] += n
            total += n
    return {
        "version": 1,
        "targets": list(targets),
        "exclude": [p.rstrip("/") for p in EXCLUDED_PREFIXES],
        "total": total,
        "by_code": dict(sorted(by_code.items())),
        "entries": cleaned_entries,
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_ruff_ratchet(
    root: Path = REPO_ROOT,
    *,
    baseline_path: Path | None = None,
    targets: Sequence[str] = DEFAULT_RUFF_TARGETS,
    update_baseline: bool = False,
    init_baseline: bool = False,
    ruff_bin: str | None = None,
) -> dict[str, Any]:
    """Run Ruff check and enforce monotonic ratchet against `ruff_baseline.json`."""
    started = time.monotonic()
    bpath = baseline_path if baseline_path is not None else (root / "scripts" / "ops" / "ruff_baseline.json")

    if init_baseline and update_baseline:
        return {
            "name": "ruff_ratchet",
            "status": "fail",
            "ok": False,
            "duration_sec": round(time.monotonic() - started, 3),
            "error": "--init-baseline and --update-baseline are mutually exclusive",
        }

    try:
        current, diagnostics = collect_ruff_violations(root, targets=targets, ruff_bin=ruff_bin)
    except (RuntimeError, TypeError, OSError, json.JSONDecodeError) as exc:
        return {
            "name": "ruff_ratchet",
            "status": "fail",
            "ok": False,
            "duration_sec": round(time.monotonic() - started, 3),
            "error": str(exc),
        }

    if init_baseline:
        if bpath.exists():
            return {
                "name": "ruff_ratchet",
                "status": "fail",
                "ok": False,
                "duration_sec": round(time.monotonic() - started, 3),
                "error": f"Baseline already exists ({bpath}); use --update-baseline to shrink it monotonically.",
            }
        payload = _build_baseline_payload(current, targets=targets)
        _atomic_write_json(bpath, payload)
        return {
            "name": "ruff_ratchet",
            "status": "pass",
            "ok": True,
            "duration_sec": round(time.monotonic() - started, 3),
            "baseline_written": True,
            "total_current": payload["total"],
            "total_baseline": payload["total"],
            "by_code": payload["by_code"],
            "regressions": [],
            "improved": [],
        }

    if not bpath.is_file():
        return {
            "name": "ruff_ratchet",
            "status": "fail",
            "ok": False,
            "duration_sec": round(time.monotonic() - started, 3),
            "error": f"Missing Ruff baseline file: {bpath}",
        }

    try:
        baseline_doc = json.loads(bpath.read_text(encoding="utf-8"))
        baseline_entries = baseline_doc.get("entries")
        if not isinstance(baseline_entries, dict):
            raise TypeError("missing or invalid 'entries' object")
    except (OSError, TypeError, ValueError) as exc:
        return {
            "name": "ruff_ratchet",
            "status": "fail",
            "ok": False,
            "duration_sec": round(time.monotonic() - started, 3),
            "error": f"Invalid Ruff baseline file {bpath}: {exc}",
        }

    diff = compare_ruff_baseline(current, baseline_entries)
    if not diff["ok"]:
        err_prefix = (
            "Refusing to relax ruff_baseline.json (baseline is strictly monotonic / shrink-only): "
            if update_baseline
            else "Ruff ratchet regression detected: "
        )
        reg_summary = ", ".join(
            f"{r['file']}[{r['code']}] {r['baseline']}->{r['current']}"
            for r in diff["regressions"][:10]
        )
        reg_keys = {(r["file"], r["code"]) for r in diff["regressions"]}
        reg_details = [d for d in diagnostics if (d["file"], d["code"]) in reg_keys][:30]
        return {
            "name": "ruff_ratchet",
            "status": "fail",
            "ok": False,
            "duration_sec": round(time.monotonic() - started, 3),
            "error": f"{err_prefix}{len(diff['regressions'])} file×rule increase(s): {reg_summary}",
            "total_current": diff["total_current"],
            "total_baseline": diff["total_baseline"],
            "by_code": diff["by_code"],
            "regressions": diff["regressions"],
            "regression_diagnostics": reg_details,
            "improved": diff["improved"],
        }

    baseline_updated = False
    if update_baseline and diff["improved"]:
        payload = _build_baseline_payload(current, targets=targets)
        _atomic_write_json(bpath, payload)
        baseline_updated = True

    return {
        "name": "ruff_ratchet",
        "status": "pass",
        "ok": True,
        "duration_sec": round(time.monotonic() - started, 3),
        "baseline_updated": baseline_updated,
        "total_current": diff["total_current"],
        "total_baseline": diff["total_baseline"],
        "by_code": diff["by_code"],
        "regressions": [],
        "improved": diff["improved"],
    }


def detect_pulsar_availability(
    root: Path = REPO_ROOT,
    *,
    allow_pulsar: bool = True,
) -> tuple[bool, Path | None]:
    """Return `(pulsar_available, extra_pulsar_path_to_prepend)`."""
    if (
        not allow_pulsar
        or os.environ.get("NUVO_VERIFY_NO_PULSAR", "").strip().lower() in {"1", "true", "yes"}
    ):
        return False, None
    try:
        if importlib.util.find_spec("workflows.aide.helpers.preview_token") is not None:
            return True, None
    except (ImportError, ModuleNotFoundError, ValueError):
        pass
    sibling = root.parent / "pulsar"
    if (sibling / "workflows" / "aide" / "helpers" / "preview_token.py").is_file():
        return True, sibling
    return False, None


def _build_child_env(
    root: Path,
    *,
    pulsar_path: Path | None,
    strip_pulsar: bool,
) -> dict[str, str]:
    env = os.environ.copy()
    existing = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    if strip_pulsar:
        sibling_resolved = (root.parent / "pulsar").resolve()
        filtered: list[str] = []
        for entry in existing:
            try:
                if Path(entry).resolve() == sibling_resolved:
                    continue
            except OSError:
                pass
            if Path(entry).name.lower() == "pulsar":
                continue
            filtered.append(entry)
        existing = filtered

    prefix: list[str] = []
    if pulsar_path is not None:
        prefix.append(str(pulsar_path.resolve()))
    prefix.append(str(root.resolve()))

    deduped: list[str] = []
    for item in [*prefix, *existing]:
        if item and item not in deduped:
            deduped.append(item)
    env["PYTHONPATH"] = os.pathsep.join(deduped)
    return env


def _run_subprocess_step(
    name: str,
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
) -> dict[str, Any]:
    started = time.monotonic()
    proc = subprocess.run(
        list(cmd),
        cwd=cwd,
        env=dict(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    ok = proc.returncode == 0
    return {
        "name": name,
        "status": "pass" if ok else "fail",
        "ok": ok,
        "returncode": proc.returncode,
        "duration_sec": round(time.monotonic() - started, 3),
        "command": list(cmd),
        "stdout_tail": proc.stdout[-4000:],
        "stderr_tail": proc.stderr[-4000:],
    }


def run_verify(
    root: Path = REPO_ROOT,
    *,
    mode: str = "fast",
    skip_fast: bool = False,
    allow_pulsar: bool = True,
    baseline_path: Path | None = None,
    ruff_bin: str | None = None,
) -> dict[str, Any]:
    """Run the unified `nuvo_agent` verification pipeline."""
    started = time.monotonic()
    pulsar_available, pulsar_path = detect_pulsar_availability(root, allow_pulsar=allow_pulsar)
    child_env = _build_child_env(
        root,
        pulsar_path=pulsar_path,
        strip_pulsar=not pulsar_available,
    )
    py_bin = sys.executable
    steps: list[dict[str, Any]] = []

    if not skip_fast:
        # 1. Ruff 37-rule monotonic ratchet
        steps.append(
            run_ruff_ratchet(
                root,
                baseline_path=baseline_path,
                ruff_bin=ruff_bin,
            )
        )

        # 2. PowerShell UTF-8 BOM + CRLF encoding gate
        steps.append(
            _run_subprocess_step(
                "ps1_encoding",
                [py_bin, str(root / "scripts" / "ops" / "check_ps1_ast.py")],
                cwd=root,
                env=child_env,
            )
        )

        # 3. Repository contracts (all 10 checks, incl. check_no_duplicate_primitives)
        contracts_cmd = [py_bin, str(root / "scripts" / "ops" / "check_repo_contracts.py")]
        if not pulsar_available:
            contracts_cmd.append("--allow-standalone")
        contracts_step = _run_subprocess_step(
            "repo_contracts",
            contracts_cmd,
            cwd=root,
            env=child_env,
        )
        if not pulsar_available:
            skipped_checks: list[str] = []
            try:
                parsed_contracts = json.loads(contracts_step.get("stdout_tail") or "")
                raw_skipped = parsed_contracts.get("skipped_checks") if isinstance(parsed_contracts, dict) else None
                if isinstance(raw_skipped, list):
                    skipped_checks = [
                        str(item.get("check") or "")
                        for item in raw_skipped
                        if isinstance(item, dict) and str(item.get("check") or "").strip()
                    ]
            except json.JSONDecodeError:
                skipped_checks = []
            contracts_step["skipped_checks"] = skipped_checks
            skipped_label = ", ".join(skipped_checks) if skipped_checks else "pulsar-dependent checks"
            contracts_step["note"] = (
                f"standalone mode: explicitly skipped {len(skipped_checks)} check(s): {skipped_label}"
            )
        steps.append(contracts_step)

        # 4. Eval bench offline tier (runs whenever Pulsar is available)
        if pulsar_available:
            steps.append(
                _run_subprocess_step(
                    "eval_bench",
                    [py_bin, str(root / "scripts" / "eval_bench.py"), "--tier", "all-offline"],
                    cwd=root,
                    env=child_env,
                )
            )
        else:
            steps.append(
                {
                    "name": "eval_bench",
                    "status": "skipped",
                    "ok": True,
                    "duration_sec": 0.0,
                    "reason": "standalone mode: ../pulsar not present and workflows.aide.helpers.preview_token not importable",
                }
            )

    if mode == "full":
        pytest_cmd = [py_bin, "-m", "pytest", "-q", "--ignore=services/srm", "tests"]
        skipped_files: list[str] = []
        if not pulsar_available:
            for rel_test in PULSAR_DEPENDENT_TESTS:
                if (root / rel_test).is_file():
                    pytest_cmd.append(f"--ignore={rel_test}")
                    skipped_files.append(rel_test)
        pytest_step = _run_subprocess_step(
            "pytest",
            pytest_cmd,
            cwd=root,
            env=child_env,
        )
        if skipped_files:
            contracts_note = (
                f"standalone mode: skipped {len(skipped_files)} pulsar-dependent test files"
            )
            pytest_step["note"] = contracts_note
            pytest_step["skipped_pulsar_test_files"] = len(skipped_files)
            pytest_step["skipped_files"] = skipped_files
        steps.append(pytest_step)

    all_ok = all(step.get("ok", False) for step in steps)
    return {
        "ok": all_ok,
        "partial": not pulsar_available,
        "mode": mode,
        "pulsar_available": pulsar_available,
        "pulsar_path": str(pulsar_path) if pulsar_path else None,
        "duration_sec": round(time.monotonic() - started, 3),
        "steps": steps,
    }


def _print_human_report(report: Mapping[str, Any]) -> None:
    pulsar_label = "yes" if report.get("pulsar_available") else "no (standalone / partial)"
    print(f"[verify] mode={report['mode']} pulsar={pulsar_label}")
    for step in report.get("steps", []):
        name = step["name"]
        status = step["status"].upper()
        dur = step.get("duration_sec", 0.0)
        line = f"  [{status}] {name} ({dur:.2f}s)"
        if step.get("note"):
            line += f" — {step['note']}"
        if step.get("reason"):
            line += f" — {step['reason']}"
        print(line)
        if name == "repo_contracts" and step.get("skipped_checks"):
            print(f"         skipped_checks: {', '.join(step['skipped_checks'])}")
        elif name == "pytest" and step.get("skipped_files"):
            preview = ", ".join(step["skipped_files"][:6])
            more = len(step["skipped_files"]) - 6
            suffix = f", ... (+{more} more)" if more > 0 else ""
            print(f"         skipped_files ({len(step['skipped_files'])}): {preview}{suffix}")
        if name == "ruff_ratchet":
            print(
                f"         violations={step.get('total_current', 0)} "
                f"(baseline={step.get('total_baseline', 0)})"
            )
            improved = step.get("improved") or []
            if improved:
                saved = sum(-int(item["delta"]) for item in improved)
                print(
                    f"         improved: -{saved} across {len(improved)} file×rule entry(ies); "
                    "run `scripts/ops/verify.py --update-baseline` to ratchet baseline down."
                )
            if not step.get("ok"):
                print(f"         ERROR: {step.get('error')}")
                for diag in step.get("regression_diagnostics") or []:
                    print(
                        f"           - {diag['file']}:{diag.get('row') or '?'} "
                        f"{diag['code']} {diag['message']}"
                    )
        elif not step.get("ok"):
            tail = (step.get("stderr_tail") or step.get("stdout_tail") or "").strip()
            if tail:
                for err_line in tail.splitlines()[-25:]:
                    print(f"         | {err_line}")
    if not report.get("ok"):
        verdict = "FAIL"
    elif report.get("partial"):
        verdict = "PASS (standalone / partial)"
    else:
        verdict = "PASS"
    print(f"[verify] {verdict} in {report.get('duration_sec', 0.0):.2f}s")


def _configure_utf8_stdio(stdout: Any = None, stderr: Any = None) -> None:
    """Reconfigure stdio streams to UTF-8 on Windows GBK/cp1252 consoles."""
    for stream in (
        sys.stdout if stdout is None else stdout,
        sys.stderr if stderr is None else stderr,
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Unified verification gate for nuvo_agent.")
    parser.add_argument(
        "--mode",
        choices=("fast", "full"),
        default="fast",
        help="Verification depth: fast (pre-push) or full (fast + pytest).",
    )
    parser.add_argument(
        "--skip-fast",
        action="store_true",
        help="With --mode full, run only pytest (for separate CI step after fast).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON report to stdout.",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Monotonically shrink scripts/ops/ruff_baseline.json (refuses if any regression).",
    )
    parser.add_argument(
        "--init-baseline",
        action="store_true",
        help="Initialize scripts/ops/ruff_baseline.json when it does not yet exist.",
    )
    parser.add_argument(
        "--no-pulsar",
        action="store_true",
        help="Force standalone mode even if ../pulsar exists on disk.",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="Override path to ruff_baseline.json.",
    )
    args = parser.parse_args(argv)
    bpath = Path(args.baseline) if args.baseline else DEFAULT_BASELINE_PATH

    if args.update_baseline or args.init_baseline:
        res = run_ruff_ratchet(
            REPO_ROOT,
            baseline_path=bpath,
            update_baseline=args.update_baseline,
            init_baseline=args.init_baseline,
        )
        if args.json_output:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res["ok"]:
            action = "initialized" if res.get("baseline_written") else (
                "shrunk" if res.get("baseline_updated") else "unchanged (already minimal)"
            )
            print(
                f"[ruff-ratchet] baseline {action}: total={res['total_current']} "
                f"(previous={res['total_baseline']})"
            )
        else:
            print(f"[ruff-ratchet] ERROR: {res.get('error')}", file=sys.stderr)
        return 0 if res["ok"] else 1

    report = run_verify(
        REPO_ROOT,
        mode=args.mode,
        skip_fast=args.skip_fast,
        allow_pulsar=not args.no_pulsar,
        baseline_path=bpath,
    )
    if args.json_output:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human_report(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
