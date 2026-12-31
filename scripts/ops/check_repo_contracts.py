#!/usr/bin/env python3
"""Static architecture & repository contract gate for `nuvo_agent`.

Verifies:
1. `adapters/` contains only the 5 canonical business domains
   (`erp`, `qms`, `docs`, `hardware`, `office`) plus shared `_*.py` / `__init__.py`;
   legacy `tools/`, `adapters/dws/`, and `adapters/printer/` must not exist.
2. Every service in `config/tool-gateway.example.json` declares a non-empty `lock`,
   critical services satisfy `MIN_SERVICE_TIMEOUTS`, and every local `nuvo_agent` exec
   entry script exists on disk.
3. All 5-domain Python adapters return valid `describe_tools()` schemas with unique
   tool names within each service and dict `inputSchema` (plus non-empty `lock` if
   explicitly overridden at tool level).
4. All declarative OA templates under `templates/oa/*.json` pass `verify_template`
   Gate 1 and Gate 3 (no duplicate `template_id` or `process_code`).
5. `evals/cases/contract_guardrails.json` covers all 5 domains (`erp`, `qms`, `docs`,
   `hardware`, `office`).
6. Every `.ps1` file in the repo has strict single UTF-8 BOM + CRLF newlines.
7. Every `mcp__<svc>__<tool>` reference in `prompts/host/dws/*.md`, `prompts/groups/*.md`,
   and `skills/*/SKILL.md` matches a real service and tool declared by
   `config/tool-gateway.example.json`.
8. Every `prompts/host/dws/*.md` file is registered in `scripts/ops/check_prod_drift.py`.
9. Every `group_instructions_file` in `config/tool-gateway.example.json` (and every file
   under `prompts/groups/*.md`) exists, is valid UTF-8, `< 64KB`, declares only tools
   present in that group's gateway manifest, and is covered by `check_prod_drift.py`.
"""

from __future__ import annotations

import ast
import fnmatch
import importlib
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

CANONICAL_DOMAINS = frozenset({"erp", "qms", "docs", "hardware", "office", "browser", "web", "memory", "media", "files"})
FORBIDDEN_LEGACY_DIRS = ("tools", "adapters/dws", "adapters/printer", "vendor/kustom-qms")

ADAPTER_MODULES: tuple[str, ...] = (
    "adapters.erp.erp_service",
    "adapters.qms.qms_qa_draft",
    "adapters.qms.qms_process_write",
    "adapters.qms.qms_patrol_write",
    "adapters.qms.qms_tracking_write",
    "adapters.qms.qms_query_adapter",
    "adapters.qms.qms_iqc_adapter",
    "adapters.docs.oa_voucher",
    "adapters.docs.access_self_service",
    "adapters.docs.delivery_note_ledger",
    "adapters.docs.printer_service",
    "adapters.docs.lan_share_adapter",
    "adapters.docs.policy_query_adapter",
    "adapters.hardware.part_search",
    "adapters.hardware.eda_audit",
    "adapters.hardware.ickey_adapter",
    "adapters.office.doc_translate",
    "adapters.office.image_ops",
    "adapters.browser.browser_service",
    "adapters.web.web_search_service",
    "adapters.memory.engram_memory_service",
    "adapters.media.audio_transcribe_service",
    "adapters.files.deliver_file_service",
)

SERVICE_MODULES: tuple[str, ...] = (
    "adapters.qms.qms_service",
    "adapters.hardware.hardware_service",
    "adapters.office.office_service",
)


def check_directory_layout(root: Path) -> list[str]:
    errors: list[str] = []
    for rel in FORBIDDEN_LEGACY_DIRS:
        if (root / rel).exists():
            errors.append(f"forbidden legacy directory exists: {rel}")

    adapters_dir = root / "adapters"
    if not adapters_dir.is_dir():
        return [*errors, "missing adapters/ directory"]

    for entry in sorted(adapters_dir.iterdir()):
        if entry.name == "__pycache__" or entry.name.startswith("."):
            continue
        if entry.is_dir():
            if entry.name not in CANONICAL_DOMAINS:
                errors.append(f"non-canonical domain directory under adapters/: {entry.name}")
        elif entry.is_file():
            if entry.name != "__init__.py" and not (entry.name.startswith("_") and entry.name.endswith(".py")):
                errors.append(f"loose non-shared file under adapters/: {entry.name}")

    for dom in sorted(CANONICAL_DOMAINS):
        if not (adapters_dir / dom).is_dir():
            errors.append(f"missing canonical domain directory: adapters/{dom}")
    return errors


MIN_SERVICE_TIMEOUTS: dict[str, float] = {
    "erp": 300.0,
    "qms": 300.0,
    "hardware": 300.0,
    "lan_share": 155.0,
    "printer": 120.0,
}


def check_gateway_example(root: Path) -> list[str]:
    errors: list[str] = []
    cfg_path = root / "config" / "tool-gateway.example.json"
    if not cfg_path.is_file():
        return [f"missing {cfg_path}"]
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    services = data.get("services")
    if not isinstance(services, dict) or not services:
        return ["tool-gateway.example.json has empty or invalid services map"]

    for svc_name, svc in sorted(services.items()):
        if not isinstance(svc, dict):
            errors.append(f"service {svc_name!r} is not an object")
            continue
        lock = svc.get("lock")
        if not isinstance(lock, str) or not lock.strip():
            errors.append(f"service {svc_name!r} missing non-empty lock")
        if svc_name in MIN_SERVICE_TIMEOUTS:
            tval = svc.get("timeout_sec")
            if not isinstance(tval, (int, float)) or isinstance(tval, bool) or float(tval) < MIN_SERVICE_TIMEOUTS[svc_name]:
                errors.append(
                    f"service {svc_name!r} timeout_sec={tval!r} < required floor {MIN_SERVICE_TIMEOUTS[svc_name]}"
                )
        cmd = svc.get("command")
        if svc.get("kind") == "exec":
            if not isinstance(cmd, list) or not cmd:
                errors.append(f"exec service {svc_name!r} missing command list")
                continue
            for token in cmd:
                if not isinstance(token, str):
                    continue
                norm = token.replace("\\", "/")
                if _NUVO_AGENT_DIR_RE.search(norm):
                    rel = _NUVO_AGENT_DIR_RE.split(norm)[-1]
                    if not (root / rel).is_file():
                        errors.append(f"service {svc_name!r} entry script missing: {rel}")
    return errors


def check_adapter_schemas() -> tuple[list[str], int]:
    errors: list[str] = []
    total_tools = 0
    for mod_name in ADAPTER_MODULES:
        try:
            mod = importlib.import_module(mod_name)
        except Exception as exc:
            errors.append(f"failed to import {mod_name}: {type(exc).__name__}: {exc}")
            continue
        desc_fn = getattr(mod, "describe_tools", None)
        if not callable(desc_fn):
            errors.append(f"{mod_name} missing describe_tools()")
            continue
        try:
            desc = desc_fn()
        except Exception as exc:
            errors.append(f"{mod_name}.describe_tools() raised: {type(exc).__name__}: {exc}")
            continue
        tools = desc.get("tools") if isinstance(desc, dict) else None
        if not isinstance(tools, list) or not tools:
            errors.append(f"{mod_name}.describe_tools() returned empty tools list")
            continue
        seen: set[str] = set()
        for t in tools:
            if not isinstance(t, dict):
                errors.append(f"{mod_name} returned non-dict tool spec")
                continue
            tname = str(t.get("name") or "").strip()
            if not tname:
                errors.append(f"{mod_name} returned tool without name")
                continue
            if tname in seen:
                errors.append(f"{mod_name} duplicate tool name: {tname}")
            seen.add(tname)
            if not isinstance(t.get("inputSchema"), dict):
                errors.append(f"{mod_name}:{tname} missing dict inputSchema")
            if "lock" in t and t["lock"] is not None:
                if not isinstance(t["lock"], str) or not t["lock"].strip():
                    errors.append(f"{mod_name}:{tname} declared empty/invalid tool-level lock")
            total_tools += 1
    for svc_mod_name in SERVICE_MODULES:
        try:
            svc_mod = importlib.import_module(svc_mod_name)
        except Exception as exc:
            errors.append(f"failed to import {svc_mod_name}: {type(exc).__name__}: {exc}")
            continue
        desc_fn = getattr(svc_mod, "describe_tools", None)
        if not callable(desc_fn):
            errors.append(f"{svc_mod_name} missing describe_tools()")
            continue
        svc_tools = (desc_fn() or {}).get("tools") or []
        if not isinstance(svc_tools, list) or not svc_tools:
            errors.append(f"{svc_mod_name}.describe_tools() returned empty tools list")
            continue
        seen_svc: set[str] = set()
        for t in svc_tools:
            tname = str(t.get("name") or "").strip() if isinstance(t, dict) else ""
            if not tname or tname in seen_svc:
                errors.append(f"{svc_mod_name} invalid/duplicate tool name {tname!r}")
                continue
            seen_svc.add(tname)
            tlock = t.get("lock")
            if not isinstance(tlock, str) or not tlock.strip():
                errors.append(f"{svc_mod_name}:{tname} missing non-empty lock")
    return errors, total_tools


def check_templates(root: Path) -> list[str]:
    from scripts.ops import verify_template

    tpl_dir = root / "templates" / "oa"
    if not tpl_dir.is_dir():
        return ["missing templates/oa directory"]
    res = verify_template.gate3_regression_check(tpl_dir)
    if not res.get("ok"):
        return [f"template Gate 3 failed: {res.get('errors')}"]
    return []


def check_guardrail_coverage(root: Path) -> list[str]:
    errors: list[str] = []
    path = root / "evals" / "cases" / "contract_guardrails.json"
    if not path.is_file():
        return ["missing evals/cases/contract_guardrails.json"]
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list) or not cases:
        return ["contract_guardrails.json has no cases"]
    domains: set[str] = set()
    ids: set[str] = set()
    for c in cases:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "")
        if cid in ids:
            errors.append(f"duplicate guardrail case id: {cid}")
        ids.add(cid)
        dom = str(c.get("domain") or "").strip()
        if dom == "printer":
            dom = "docs"
        if dom:
            domains.add(dom)
    missing_domains = sorted(CANONICAL_DOMAINS - domains)
    if missing_domains:
        errors.append(f"contract_guardrails.json missing domains: {missing_domains}")
    return errors


def check_ps1_encoding(root: Path) -> list[str]:
    from scripts.ops import check_ps1_ast

    errors: list[str] = []
    for p in check_ps1_ast.discover_ps1_files(root):
        issues = check_ps1_ast.check_encoding(p, fix=False)
        if issues:
            rel = p.relative_to(root).as_posix()
            errors.append(f".ps1 encoding violation {rel}: {', '.join(issues)}")
    return errors


_NUVO_AGENT_DIR_RE = re.compile(r"nuvo_agent/", re.IGNORECASE)
_MCP_REF_RE = re.compile(r"\bmcp__([A-Za-z0-9_-]+)__([A-Za-z0-9_*.-]+)")


def _find_module_source(module_name: str, search_roots: list[Path]) -> Path | None:
    rel = Path(*module_name.split("."))
    for base in search_roots:
        for cand in (base / rel.with_suffix(".py"), base / rel / "__init__.py"):
            if cand.is_file():
                return cand
    return None


def _extract_tool_names_ast(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    names: set[str] = set()
    for node in tree.body:
        target_name = ""
        value: ast.AST | None = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name, value = node.target.id, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name, value = node.targets[0].id, node.value
        if not target_name.endswith("_TOOLS") or not isinstance(value, (ast.Tuple, ast.List)):
            continue
        for elt in value.elts:
            if not isinstance(elt, ast.Dict):
                continue
            for k, v in zip(elt.keys, elt.values, strict=False):
                if isinstance(k, ast.Constant) and k.value == "name" and isinstance(v, ast.Constant) and isinstance(v.value, str):
                    names.add(v.value.strip())
    return names


def _collect_gateway_service_tools(root: Path) -> tuple[dict[str, set[str]], list[str]]:
    errors: list[str] = []
    cfg_path = root / "config" / "tool-gateway.example.json"
    if not cfg_path.is_file():
        return {}, [f"missing {cfg_path}"]
    services = json.loads(cfg_path.read_text(encoding="utf-8")).get("services")
    if not isinstance(services, dict) or not services:
        return {}, ["tool-gateway.example.json has empty or invalid services map"]

    search_roots = [root, *(Path(p) for p in sys.path if p)]
    service_tools: dict[str, set[str]] = {}
    for svc_name, svc in sorted(services.items()):
        if not isinstance(svc, dict):
            continue
        kind = svc.get("kind")
        if kind == "mail":
            enabled = svc.get("enabled_tools")
            if isinstance(enabled, list):
                service_tools[svc_name] = {str(t).strip() for t in enabled if str(t).strip()}
            else:
                errors.append(f"mail service {svc_name!r} missing enabled_tools list")
            continue
        if kind != "exec":
            continue
        cmd = svc.get("command") or []
        mod_name = ""
        for token in cmd:
            if not isinstance(token, str):
                continue
            norm = token.replace("\\", "/")
            if _NUVO_AGENT_DIR_RE.search(norm) and norm.endswith(".py"):
                mod_name = _NUVO_AGENT_DIR_RE.split(norm)[-1][:-3].replace("/", ".")
                break
        if not mod_name and "-m" in cmd:
            idx = cmd.index("-m")
            if idx + 1 < len(cmd) and isinstance(cmd[idx + 1], str):
                mod_name = cmd[idx + 1].strip()
        if not mod_name:
            errors.append(f"exec service {svc_name!r} has unresolvable command: {cmd!r}")
            continue
        names: set[str] = set()
        try:
            mod = importlib.import_module(mod_name)
        except ImportError as exc:
            src = _find_module_source(mod_name, search_roots)
            if src is not None:
                names = _extract_tool_names_ast(src)
            if not names:
                errors.append(
                    f"failed to resolve tools for service {svc_name!r} ({mod_name}): {type(exc).__name__}: {exc}"
                )
                continue
        except Exception as exc:
            errors.append(
                f"failed to import service {svc_name!r} ({mod_name}): {type(exc).__name__}: {exc}"
            )
            continue
        else:
            desc_fn = getattr(mod, "describe_tools", None) or getattr(mod, "describe_office_tools", None)
            if callable(desc_fn):
                try:
                    desc = desc_fn() or {}
                except Exception as exc:
                    errors.append(
                        f"service {svc_name!r} ({mod_name}) describe failed: {type(exc).__name__}: {exc}"
                    )
                    continue
                for t in desc.get("tools") or []:
                    if isinstance(t, dict) and str(t.get("name") or "").strip():
                        names.add(str(t["name"]).strip())
        if not names:
            errors.append(f"service {svc_name!r} ({mod_name}) exposed zero tools")
            continue
        service_tools[svc_name] = names
    return service_tools, errors


def check_mcp_tool_references(root: Path) -> list[str]:
    service_tools, errors = _collect_gateway_service_tools(root)
    if not service_tools:
        return errors
    doc_paths = sorted(
        list((root / "prompts" / "host" / "dws").glob("*.md"))
        + list((root / "prompts" / "groups").glob("*.md"))
        + list((root / "skills").glob("*/SKILL.md"))
    )
    for path in doc_paths:
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in _MCP_REF_RE.finditer(line):
                svc, tool = match.group(1), match.group(2)
                full = match.group(0)
                if svc not in service_tools:
                    errors.append(f"{rel}:{lineno}: unknown gateway service {svc!r} in {full}")
                elif tool == "*":
                    continue
                elif "*" in tool:
                    if not any(fnmatch.fnmatchcase(t, tool) for t in service_tools[svc]):
                        errors.append(f"{rel}:{lineno}: wildcard tool {tool!r} matches nothing on service {svc!r} ({full})")
                elif tool not in service_tools[svc]:
                    errors.append(f"{rel}:{lineno}: unknown tool {tool!r} on service {svc!r} in {full}")
    return errors


def check_dws_prompts_drift_registered(root: Path) -> list[str]:
    from scripts.ops import check_prod_drift

    registered = {m.repo_rel for m in check_prod_drift.DEFAULT_MAPPINGS}
    dws_dir = root / "prompts" / "host" / "dws"
    if not dws_dir.is_dir():
        return ["missing prompts/host/dws directory"]
    errors: list[str] = []
    for path in sorted(dws_dir.glob("*.md")):
        rel = path.relative_to(root).as_posix()
        if rel not in registered:
            errors.append(f"prompt not registered in check_prod_drift.py: {rel}")
    for m in check_prod_drift.DEFAULT_MAPPINGS:
        if m.group == "prompts-dws" and not (root / m.repo_rel).is_file():
            errors.append(f"orphan prompts-dws mapping in check_prod_drift.py: {m.repo_rel}")
    return errors


_MAX_GROUP_INSTRUCTIONS_BYTES = 64 * 1024
_APPLICABLE_TOOLS_LINE_RE = re.compile(r"^>\s*适用工具[:：]\s*(.+)$")
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\s]+)`")


def _service_public_tools(svc_name: str, svc_cfg: dict[str, Any], raw_tools: set[str]) -> set[str]:
    kind = str(svc_cfg.get("kind") or "http").strip().lower()
    if kind == "mail":
        prefix = f"{svc_name}_"
        return {t if t.startswith(prefix) else f"{prefix}{t}" for t in raw_tools}
    return set(raw_tools)


def check_group_instructions_contract(root: Path) -> list[str]:
    from scripts.ops import check_prod_drift

    cfg_path = root / "config" / "tool-gateway.example.json"
    if not cfg_path.is_file():
        return [f"missing {cfg_path}"]
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    services = data.get("services")
    if not isinstance(services, dict) or not services:
        return ["tool-gateway.example.json has empty or invalid services map"]

    service_tools, errors = _collect_gateway_service_tools(root)
    if not service_tools:
        return errors

    root_resolved = root.resolve()
    drift_by_rel = {m.repo_rel: m for m in check_prod_drift.DEFAULT_MAPPINGS}
    group_deferred_manifest: dict[str, set[str]] = {}
    referenced_rels: dict[str, set[str]] = {}

    for svc_name, svc in sorted(services.items()):
        if not isinstance(svc, dict):
            continue
        raw_tools = service_tools.get(svc_name, set())
        pub_tools = _service_public_tools(svc_name, svc, raw_tools)
        raw_direct = svc.get("direct_tools")
        direct_set: set[str] = set()
        if raw_direct is not None:
            if not isinstance(raw_direct, list) or not all(isinstance(x, str) and x.strip() for x in raw_direct):
                errors.append(f"service {svc_name!r} direct_tools must be a list of non-empty strings")
            else:
                for dt in raw_direct:
                    dt_s = dt.strip()
                    direct_set.add(dt_s)
                    if dt_s not in raw_tools and dt_s not in pub_tools:
                        errors.append(f"service {svc_name!r} direct_tool {dt_s!r} not in manifest")

        raw_inline = svc.get("group_instructions")
        raw_file = svc.get("group_instructions_file")
        if raw_inline is not None and not isinstance(raw_inline, str):
            errors.append(f"service {svc_name!r} group_instructions must be a string")
        if raw_file is not None and not isinstance(raw_file, str):
            errors.append(f"service {svc_name!r} group_instructions_file must be a string")
        if raw_inline is not None and raw_file is not None:
            errors.append(f"service {svc_name!r} cannot specify both group_instructions and group_instructions_file")

        exposure = str(svc.get("exposure") or "direct").strip().lower()
        group_name = str(svc.get("group") or "").strip() or svc_name
        if exposure == "deferred":
            deferred_pub = {t for t in pub_tools if t not in direct_set}
            group_deferred_manifest.setdefault(group_name, set()).update(deferred_pub)
            has_inline = isinstance(raw_inline, str) and bool(raw_inline.strip())
            has_file = isinstance(raw_file, str) and bool(raw_file.strip())
            if not has_inline and not has_file:
                errors.append(
                    f"deferred service {svc_name!r} (group={group_name!r}) missing group_instructions_file"
                )

        if isinstance(raw_file, str) and raw_file.strip():
            spec = raw_file.strip()
            p = Path(spec)
            if p.is_absolute() or (len(spec) >= 2 and spec[1] == ":"):
                errors.append(f"service {svc_name!r} group_instructions_file must be relative: {spec!r}")
                continue
            resolved = (root_resolved / p).resolve()
            if not resolved.is_relative_to(root_resolved):
                errors.append(f"service {svc_name!r} group_instructions_file escapes repo root: {spec!r}")
                continue
            rel = resolved.relative_to(root_resolved).as_posix()
            referenced_rels.setdefault(rel, set()).add(group_name)
            if not resolved.is_file():
                errors.append(f"service {svc_name!r} group_instructions_file not found: {rel}")

    for rel, grp_names in sorted(referenced_rels.items()):
        path = root_resolved / rel
        if not path.is_file():
            continue
        raw_bytes = path.read_bytes()
        if not raw_bytes:
            errors.append(f"group instructions file is empty: {rel}")
            continue
        if len(raw_bytes) >= _MAX_GROUP_INSTRUCTIONS_BYTES:
            errors.append(
                f"group instructions file size {len(raw_bytes)} >= {_MAX_GROUP_INSTRUCTIONS_BYTES} bytes: {rel}"
            )
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            errors.append(f"group instructions file is not valid UTF-8 ({rel}): {exc}")
            continue
        if not text.strip():
            errors.append(f"group instructions file contains only whitespace: {rel}")

        declared_tools: list[str] = []
        for line in text.splitlines():
            m = _APPLICABLE_TOOLS_LINE_RE.match(line.strip())
            if m:
                declared_tools.extend(_BACKTICK_TOKEN_RE.findall(m.group(1)))
        if not declared_tools:
            errors.append(f"group instructions file missing '> 适用工具：...' declaration: {rel}")
        else:
            allowed_tools: set[str] = set()
            for g in grp_names:
                allowed_tools.update(group_deferred_manifest.get(g, set()))
            for tname in declared_tools:
                if tname not in allowed_tools:
                    errors.append(
                        f"group instructions file {rel} references tool {tname!r} not in manifest for group(s) {sorted(grp_names)}"
                    )

        mapping = drift_by_rel.get(rel)
        if mapping is None:
            errors.append(f"group instructions file not registered in check_prod_drift.py: {rel}")
        elif mapping.group != "prompts-groups":
            errors.append(
                f"group instructions file {rel} registered under unexpected drift group {mapping.group!r}"
            )

    groups_dir = root_resolved / "prompts" / "groups"
    if groups_dir.is_dir():
        for path in sorted(groups_dir.glob("*.md")):
            rel = path.relative_to(root_resolved).as_posix()
            if rel not in referenced_rels:
                errors.append(f"unreferenced prompts/groups file not linked in tool-gateway.example.json: {rel}")
            if rel not in drift_by_rel:
                errors.append(f"prompts/groups file not registered in check_prod_drift.py: {rel}")
    for m in check_prod_drift.DEFAULT_MAPPINGS:
        if m.group == "prompts-groups" and not (root_resolved / m.repo_rel).is_file():
            errors.append(f"orphan prompts-groups mapping in check_prod_drift.py: {m.repo_rel}")

    return errors


def run_all_checks(root: Path = REPO_ROOT) -> dict[str, Any]:
    results: dict[str, list[str]] = {
        "directory_layout": check_directory_layout(root),
        "gateway_example": check_gateway_example(root),
        "guardrail_coverage": check_guardrail_coverage(root),
        "templates": check_templates(root),
        "ps1_encoding": check_ps1_encoding(root),
        "mcp_tool_references": check_mcp_tool_references(root),
        "dws_prompts_drift_registered": check_dws_prompts_drift_registered(root),
        "group_instructions_contract": check_group_instructions_contract(root),
    }
    schema_errors, tool_count = check_adapter_schemas()
    results["adapter_schemas"] = schema_errors
    all_errors = [f"[{k}] {msg}" for k, errs in results.items() for msg in errs]
    return {
        "ok": not all_errors,
        "adapter_modules": len(ADAPTER_MODULES),
        "tool_count": tool_count,
        "error_count": len(all_errors),
        "errors": all_errors,
    }


def main() -> int:
    report = run_all_checks(REPO_ROOT)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
