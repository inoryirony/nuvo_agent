#!/usr/bin/env python3
"""Static architecture & repository contract gate for `nuvo_agent`.

Verifies:
1. `adapters/` contains only the 10 canonical business domains
   (`erp`, `qms`, `docs`, `hardware`, `office`, `browser`, `web`, `memory`, `media`,
   `files`) plus shared `_*.py` / `__init__.py`; legacy `tools/`, `adapters/dws/`,
   `adapters/printer/`, and `vendor/kustom-qms/` must not exist.
2. Every service in `config/tool-gateway.example.json` declares a non-empty `lock`,
   critical services satisfy `MIN_SERVICE_TIMEOUTS`, and every local `nuvo_agent` exec
   entry script exists on disk.
3. All canonical Python adapters return valid `describe_tools()` schemas with unique
   tool names within each service and dict `inputSchema` (plus non-empty `lock` if
   explicitly overridden at tool level).
4. All declarative OA templates under `templates/oa/*.json` pass `verify_template`
   Gate 1 and Gate 3 (no duplicate `template_id` or `process_code`).
5. `evals/cases/contract_guardrails.json` covers all 10 canonical domains.
6. Every `.ps1` file in the repo has strict single UTF-8 BOM + CRLF newlines.
7. Every `mcp__<svc>__<tool>` reference in `prompts/host/dws/*.md`, `prompts/groups/*.md`,
   and `skills/*/SKILL.md` matches a real service and tool declared by
   `config/tool-gateway.example.json`.
8. Every `prompts/host/dws/*.md` file is registered in `scripts/ops/check_prod_drift.py`.
9. Every `group_instructions_file` in `config/tool-gateway.example.json` (and every file
   under `prompts/groups/*.md`) exists, is valid UTF-8, `< 64KB`, declares only tools
   present in that group's gateway manifest, and is covered by `check_prod_drift.py`.
10. No duplicate re-implementations of frozen canonical primitives:
    - ERP named pipe (`adapters/erp/_erp_pipe.py`)
    - DingTalk OpenAPI HTTP calls (`adapters/_dingtalk.py`)
    - `pilot-env.json` loader (`adapters/_pilot_env.py`)
    - Pi extension `DWS_TASK_CONTEXT_FILE` reader (`extensions/_task_context.ts`)
    - QMS SQL Server `.ps1` executors frozen at 8 legacy files (`adapters/qms/_qms_sql.py`)
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import importlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

CANONICAL_DOMAINS = frozenset({"erp", "qms", "docs", "hardware", "office", "sandbox", "browser", "web", "memory", "media", "files"})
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
    "adapters.sandbox.lane_python_service",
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


_PRIMITIVE_SKIP_DIRS = frozenset({
    ".git",
    ".venv",
    "__pycache__",
    "node_modules",
    "_archive",
    "shadow-output",
})
_PRIMITIVE_SKIP_PREFIXES = ("tests/", "services/srm/")
_PRIMITIVE_SELF_REL = "scripts/ops/check_repo_contracts.py"

ERP_PIPE_ALLOWED_FILES = frozenset({
    "adapters/erp/_erp_pipe.py",
    "services/erp_platform/integration/sksoft/smt_ops.py",
    "services/sksoft_erp/erpquery/erp_query.py",
    "services/sksoft_erp/erpquery/erp_exec.ps1",
    "scripts/ops/start-pulsar-stack.ps1",
})

DINGTALK_HTTP_ALLOWED_FILES = frozenset({
    "adapters/_dingtalk.py",
    "services/sksoft_erp/erpquery/perm_flow.py",
    "services/sksoft_erp/erpquery/export_deliver.mjs",
})

PILOT_ENV_ALLOWED_FILES = frozenset({
    "adapters/_pilot_env.py",
    "scripts/ops/start_dws_robot_receiver.py",
    "scripts/ops/start_tool_gateway.py",
    "services/lan_share/sync_depts.py",
    "services/sksoft_erp/erpquery/perm_flow.py",
})

TASK_CONTEXT_TS_ALLOWED_FILES = frozenset({
    "extensions/_task_context.ts",
})

FROZEN_QMS_PS1_FILES = frozenset({
    "adapters/qms/_qms_exec_common.ps1",
    "adapters/qms/qms_patrol_exec.ps1",
    "adapters/qms/qms_process_exec.ps1",
    "adapters/qms/qms_qa_exec.ps1",
    "adapters/qms/qms_tracking_exec.ps1",
    "services/kustom_qms/qms-bridge.ps1",
    "services/kustom_qms/qms_iqc_write_exec.ps1",
    "services/kustom_qms/qmsquery/qms_exec.ps1",
})

_ERP_PIPE_RE = re.compile(
    r"(?:\\\\\.\\pipe\\erp-exec|//\./pipe/erp-exec|NamedPipeClientStream[\s\S]{0,120}?erp-exec)",
    re.IGNORECASE,
)
_DINGTALK_HOST_RE = re.compile(r"\b(?:oapi|api)\.dingtalk\.com\b", re.IGNORECASE)
_TS_TASK_CTX_RE = re.compile(r"\bDWS_TASK_CONTEXT_FILE\b")
_JS_TOKEN_RE = re.compile(
    r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`|/\*[\s\S]*?\*/|//[^\r\n]*"""
)
_PS1_TOKEN_RE = re.compile(
    r"""'(?:''|[^'])*'|"(?:`.|""|[^"\\`])*"|<#[\s\S]*?#>|#[^\r\n]*"""
)


def _iter_primitive_scan_files(root: Path, suffixes: frozenset[str]) -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    if not root.is_dir():
        return found
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in _PRIMITIVE_SKIP_DIRS for part in rel_parts):
            continue
        rel = Path(*rel_parts).as_posix()
        if rel == _PRIMITIVE_SELF_REL or rel.startswith(_PRIMITIVE_SKIP_PREFIXES):
            continue
        found.append((path, rel))
    return found


def _collect_docstring_node_ids(tree: ast.AST) -> set[int]:
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                doc_ids.add(id(node.body[0].value))
    return doc_ids


def _py_non_docstring_strings(source: str) -> tuple[list[tuple[int, str]], ast.AST | None]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [(idx, line) for idx, line in enumerate(source.splitlines(), 1)], None
    doc_ids = _collect_docstring_node_ids(tree)
    strings: list[tuple[int, str]] = []
    joined_child_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            for v in node.values:
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    joined_child_ids.add(id(v))
                    parts.append(v.value)
            if parts:
                strings.append((getattr(node, "lineno", 1), "".join(parts)))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in doc_ids
            and id(node) not in joined_child_ids
        ):
            strings.append((getattr(node, "lineno", 1), node.value))
    return strings, tree


def _py_imports_pilot_env(tree: ast.AST | None, rel: str = "") -> bool:
    if tree is None:
        return False

    # Compute package parts for relative import resolution (e.g. "adapters/erp/x.py" -> ["adapters", "erp"]).
    rel_parts = Path(rel).parts if rel else ()
    pkg_parts = rel_parts[:-1] if len(rel_parts) >= 2 else ()

    # Track legitimate importlib.import_module aliases so only real dynamic imports match.
    importlib_aliases: set[str] = set()
    import_module_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    importlib_aliases.add(alias.asname or "importlib")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "importlib":
            for alias in node.names:
                if alias.name == "import_module":
                    import_module_aliases.add(alias.asname or "import_module")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "adapters._pilot_env":
                    return True
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if node.module == "adapters._pilot_env":
                    return True
                if node.module == "adapters" and any(a.name == "_pilot_env" for a in node.names):
                    return True
            elif pkg_parts and node.level <= len(pkg_parts):
                base_pkg = pkg_parts[: len(pkg_parts) - node.level + 1]
                resolved_mod = ".".join((*base_pkg, *(node.module.split(".") if node.module else ())))
                if resolved_mod == "adapters._pilot_env":
                    return True
                if resolved_mod == "adapters" and any(a.name == "_pilot_env" for a in node.names):
                    return True
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            is_import_module_call = (
                isinstance(func, ast.Attribute)
                and func.attr == "import_module"
                and isinstance(func.value, ast.Name)
                and func.value.id in importlib_aliases
            ) or (isinstance(func, ast.Name) and func.id in import_module_aliases)
            if is_import_module_call:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and arg0.value == "adapters._pilot_env":
                    return True
    return False


def _strip_comments_preserving_lines(text: str, token_re: re.Pattern[str]) -> str:
    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith(("/*", "//", "<#", "#")):
            return "\n" * tok.count("\n")
        return tok

    return token_re.sub(_repl, text)


def check_no_duplicate_primitives(root: Path) -> list[str]:
    """Enforce single-source-of-truth canonical primitives across `nuvo_agent`."""
    errors: list[str] = []
    code_files = _iter_primitive_scan_files(
        root, frozenset({".py", ".ps1", ".ts", ".js", ".mjs", ".cjs", ".sh"})
    )

    for path, rel in code_files:
        suffix = path.suffix.lower()
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            errors.append(f"{rel}: failed to read file: {exc}")
            continue

        if suffix == ".py":
            py_strings, py_tree = _py_non_docstring_strings(text)

            # 1. ERP named pipe (\\.\pipe\erp-exec / NamedPipeClientStream.*erp-exec)
            if rel not in ERP_PIPE_ALLOWED_FILES:
                for lineno, val in py_strings:
                    if _ERP_PIPE_RE.search(val):
                        errors.append(
                            f"{rel}:{lineno}: raw ERP named-pipe (erp-exec) access is forbidden; "
                            "reuse canonical primitive adapters/erp/_erp_pipe.py"
                        )
                        break

            # 2. DingTalk OpenAPI HTTP (api.dingtalk.com / oapi.dingtalk.com)
            if rel not in DINGTALK_HTTP_ALLOWED_FILES:
                for lineno, val in py_strings:
                    if _DINGTALK_HOST_RE.search(val):
                        errors.append(
                            f"{rel}:{lineno}: raw DingTalk OpenAPI HTTP call is forbidden; "
                            "reuse canonical primitive adapters/_dingtalk.py"
                        )
                        break

            # 3. Manual pilot-env.json reading without importing adapters._pilot_env
            if rel not in PILOT_ENV_ALLOWED_FILES:
                pilot_hit_line: int | None = None
                for lineno, val in py_strings:
                    if "pilot-env.json" in val.lower():
                        pilot_hit_line = lineno
                        break
                if pilot_hit_line is not None and not _py_imports_pilot_env(py_tree, rel):
                    errors.append(
                        f"{rel}:{pilot_hit_line}: manual pilot-env.json reading without importing "
                        "adapters._pilot_env is forbidden; reuse canonical primitive adapters/_pilot_env.py"
                    )
        else:
            if suffix in {".ts", ".js", ".mjs", ".cjs"}:
                cleaned = _strip_comments_preserving_lines(text, _JS_TOKEN_RE)
            elif suffix == ".ps1":
                cleaned = _strip_comments_preserving_lines(text, _PS1_TOKEN_RE)
            else:
                cleaned = "\n".join(
                    "" if line.lstrip().startswith("#") else line for line in text.splitlines()
                )

            # 1. ERP named pipe in non-Python code (whole-file match catches multi-line calls)
            if rel not in ERP_PIPE_ALLOWED_FILES:
                m_pipe = _ERP_PIPE_RE.search(cleaned)
                if m_pipe is not None:
                    lineno = cleaned.count("\n", 0, m_pipe.start()) + 1
                    errors.append(
                        f"{rel}:{lineno}: raw ERP named-pipe (erp-exec) access is forbidden; "
                        "reuse canonical primitive adapters/erp/_erp_pipe.py"
                    )

            # 2. DingTalk OpenAPI HTTP in non-Python code
            if rel not in DINGTALK_HTTP_ALLOWED_FILES:
                m_dt = _DINGTALK_HOST_RE.search(cleaned)
                if m_dt is not None:
                    lineno = cleaned.count("\n", 0, m_dt.start()) + 1
                    errors.append(
                        f"{rel}:{lineno}: raw DingTalk OpenAPI HTTP call is forbidden; "
                        "reuse canonical primitive adapters/_dingtalk.py"
                    )

            # 4. Any DWS_TASK_CONTEXT_FILE reference in extensions/*.{ts,js,mjs,cjs} or repo-wide *.ts (zero legacy allowlist)
            is_task_ctx_scope = suffix == ".ts" or (
                rel.startswith("extensions/") and suffix in {".js", ".mjs", ".cjs"}
            )
            if is_task_ctx_scope and rel not in TASK_CONTEXT_TS_ALLOWED_FILES:
                m_ctx = _TS_TASK_CTX_RE.search(cleaned)
                if m_ctx is not None:
                    lineno = cleaned.count("\n", 0, m_ctx.start()) + 1
                    errors.append(
                        f"{rel}:{lineno}: raw DWS_TASK_CONTEXT_FILE access is forbidden; "
                        "reuse canonical primitive extensions/_task_context.ts"
                    )

    # 5. QMS SQL Server .ps1 executors frozen at existing 8 legacy files (case-insensitive suffix)
    for qms_dir in (root / "services" / "kustom_qms", root / "adapters" / "qms"):
        if not qms_dir.is_dir():
            continue
        for ps1 in sorted(qms_dir.rglob("*")):
            if not ps1.is_file() or ps1.suffix.lower() != ".ps1":
                continue
            rel_parts = ps1.relative_to(root).parts
            if any(part in _PRIMITIVE_SKIP_DIRS for part in rel_parts):
                continue
            rel = Path(*rel_parts).as_posix()
            if rel not in FROZEN_QMS_PS1_FILES:
                errors.append(
                    f"{rel}: adding new QMS SQL Server .ps1 executor is forbidden "
                    f"(frozen at {len(FROZEN_QMS_PS1_FILES)} legacy files); "
                    "reuse canonical Python TDS primitive adapters/qms/_qms_sql.py"
                )

    return errors


# ---------------------------------------------------------------------------
# 11. Extension vs Tool-Gateway direct tool name collision gate
# ---------------------------------------------------------------------------

# Legacy extensions migrated to Tool Gateway `exposure: "direct"` services.
# They MUST NOT be loaded alongside active pi extensions (otherwise pi fails
# with duplicate tool name registration at startup).
RETIRED_GATEWAY_EXTENSIONS: frozenset[str] = frozenset(
    {
        "audio_transcribe_tool.ts",
        "deliver_file_tool.ts",
        "engram_memory_tool.ts",
        "web_search_tool.ts",
    }
)

_PI_EXTENSION_BUILTIN_TOOLS_FALLBACK: frozenset[str] = frozenset(
    {
        "report",
        "chat_history",
        "send_message",
        "task_read",
        "task_write",
        "workflow_manage",
        "approval_manage",
        "meeting_link",
        "report_bug",
    }
)

_GATEWAY_META_TOOLS_FALLBACK: frozenset[str] = frozenset({"load_tool_group", "tool_invoke"})

_TS_COMMENT_OR_STRING_RE_FALLBACK = re.compile(
    r"""(?P<str>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|/\*[\s\S]*?\*/|//[^\r\n]*"""
)
_TS_TOOL_CALL_RE_FALLBACK = re.compile(r"\b(?:defineTool|registerTool)\s*\(")
_TS_NAME_PROP_RE_FALLBACK = re.compile(
    r"""(?:name|["']name["'])\s*:\s*["']([A-Za-z_][A-Za-z0-9_-]*)["']"""
)
_TS_TOOL_SEARCH_RE_FALLBACK = re.compile(r"\bcreateToolSearchToolDefinition\b")
_TS_RELATIVE_IMPORT_RE_FALLBACK = re.compile(
    r"""\b(?:import|export)\s+(?:type\s+)?[\w$,*\s{}]+?\bfrom\s*["'](\.[^"']+)["']"""
)


def _strip_ts_comments_fallback(source: str) -> str:
    """Remove `/* ... */` and `// ...` comments while keeping string/template literals intact (matches pi_smoke.py)."""
    return _TS_COMMENT_OR_STRING_RE_FALLBACK.sub(lambda m: m.group("str") or " ", source)


def _find_matching_brace_fallback(text: str, open_idx: int) -> int:
    """Return index of `}` matching `{` at `open_idx`, or -1 if unmatched."""
    depth = 0
    in_quote = ""
    escaped = False
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = ""
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _skip_quoted_literal_fallback(text: str, start: int) -> int:
    """Return index right after the quoted literal starting at `start`."""
    quote = text[start]
    idx = start + 1
    escaped = False
    while idx < len(text):
        ch = text[idx]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == quote:
            return idx + 1
        idx += 1
    return idx


def _extract_top_level_name_values_fallback(obj_text: str) -> set[str]:
    """Extract depth-1 `name: "..."` property values from an object literal, outside strings."""
    names: set[str] = set()
    depth = 0
    at_prop_start = False
    idx = 0
    n = len(obj_text)
    while idx < n:
        ch = obj_text[idx]
        if depth == 1 and at_prop_start and not ch.isspace():
            matched = _TS_NAME_PROP_RE_FALLBACK.match(obj_text, idx)
            at_prop_start = False
            if matched:
                names.add(matched.group(1))
                idx = matched.end()
                continue
        if ch in ("'", '"', "`"):
            idx = _skip_quoted_literal_fallback(obj_text, idx)
        elif ch in ("{", "[", "("):
            depth += 1
            at_prop_start = depth == 1
            idx += 1
        elif ch in ("}", "]", ")"):
            depth = max(0, depth - 1)
            idx += 1
        else:
            if depth == 1 and ch == ",":
                at_prop_start = True
            idx += 1
    return names


def _extract_names_from_tool_calls_fallback(stripped: str) -> set[str]:
    names: set[str] = set()
    for match in _TS_TOOL_CALL_RE_FALLBACK.finditer(stripped):
        pos = match.end()
        paren_depth = 1
        in_quote = ""
        escaped = False
        while pos < len(stripped) and paren_depth > 0:
            ch = stripped[pos]
            if in_quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_quote:
                    in_quote = ""
                pos += 1
                continue
            if ch in ("'", '"', "`"):
                in_quote = ch
            elif ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth -= 1
            elif ch == "{" and paren_depth == 1:
                end_brace = _find_matching_brace_fallback(stripped, pos)
                if end_brace == -1:
                    break
                names.update(_extract_top_level_name_values_fallback(stripped[pos : end_brace + 1]))
                pos = end_brace
            pos += 1
    return names


def _resolve_relative_ts_import_fallback(base_file: Path, specifier: str) -> Path | None:
    normalized = specifier.replace("\\", "/")
    raw = (base_file.parent / normalized).resolve()
    candidates = [raw]
    if raw.suffix == ".js":
        candidates.append(raw.with_suffix(".ts"))
    elif not raw.suffix:
        candidates.append(raw.with_suffix(".ts"))
        candidates.append(raw / "index.ts")
    for cand in candidates:
        if cand.is_file() and cand.suffix == ".ts":
            return cand
    return None


def _collect_ts_tool_names_fallback(path: Path, visited: set[Path]) -> set[str]:
    resolved = path.resolve()
    if resolved in visited or not resolved.is_file():
        return set()
    visited.add(resolved)
    try:
        src = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    stripped = _strip_ts_comments_fallback(src)
    found = _extract_names_from_tool_calls_fallback(stripped)
    if _TS_TOOL_SEARCH_RE_FALLBACK.search(stripped):
        found.add("tool_search")
    for imp_match in _TS_RELATIVE_IMPORT_RE_FALLBACK.finditer(stripped):
        dep = _resolve_relative_ts_import_fallback(resolved, imp_match.group(1))
        if dep is not None:
            found.update(_collect_ts_tool_names_fallback(dep, visited))
    return found


def _extract_ts_registered_tool_names_fallback(path: Path) -> set[str]:
    return _collect_ts_tool_names_fallback(Path(path), set())


def _detect_extension_gateway_tool_collisions_fallback(
    extension_paths: list[Path],
    gateway_direct_tools: set[str],
) -> list[dict[str, Any]]:
    direct_set = {str(t).strip() for t in gateway_direct_tools if str(t).strip()}
    gateway_all = direct_set | _GATEWAY_META_TOOLS_FALLBACK
    by_tool_ext: dict[str, list[str]] = {}
    for ext_path in extension_paths:
        p = Path(ext_path)
        source_label = str(p)
        for tool_name in sorted(_extract_ts_registered_tool_names_fallback(p)):
            bucket = by_tool_ext.setdefault(tool_name, [])
            if source_label not in bucket:
                bucket.append(source_label)

    collisions: list[dict[str, Any]] = []
    for tool_name in sorted(by_tool_ext):
        ext_sources = by_tool_ext[tool_name]
        if tool_name in gateway_all:
            origin = "gateway_direct" if tool_name in direct_set else "gateway_meta"
            collisions.append(
                {
                    "tool_name": tool_name,
                    "kind": "gateway_direct",
                    "sources": [origin, *ext_sources],
                }
            )
        if tool_name in _PI_EXTENSION_BUILTIN_TOOLS_FALLBACK:
            collisions.append(
                {
                    "tool_name": tool_name,
                    "kind": "pi_builtin",
                    "sources": ["pi_extension", *ext_sources],
                }
            )
        if len(ext_sources) > 1:
            collisions.append(
                {
                    "tool_name": tool_name,
                    "kind": "duplicate_extension",
                    "sources": list(ext_sources),
                }
            )
    return collisions


def _load_pi_smoke_collision_helpers() -> tuple[Any, Any]:
    """Use Pulsar's canonical `pi_smoke` helpers when importable; pure-stdlib fallback otherwise."""
    try:
        from workflows.aide.harnesses.pi_smoke import (  # type: ignore[import-not-found]
            detect_extension_gateway_tool_collisions,
            extract_ts_registered_tool_names,
        )
    except ImportError:
        return (
            _extract_ts_registered_tool_names_fallback,
            _detect_extension_gateway_tool_collisions_fallback,
        )
    return extract_ts_registered_tool_names, detect_extension_gateway_tool_collisions


def _resolve_adapter_script_from_command(root: Path, command: Any) -> Path | None:
    if not isinstance(command, list):
        return None
    for item in command:
        raw = str(item or "").strip().replace("\\", "/")
        if not raw.endswith(".py"):
            continue
        direct = root / raw
        if direct.is_file():
            return direct
        marker = "/adapters/"
        idx = raw.find(marker)
        if idx >= 0:
            candidate = root / raw[idx + 1 :]
            if candidate.is_file():
                return candidate
        if raw.startswith("adapters/"):
            candidate = root / raw
            if candidate.is_file():
                return candidate
    return None


def _extract_adapter_tool_names_ast(script_path: Path, svc_name: str) -> list[str]:
    """Extract declared public tool names from an adapter's `describe_tools()` without importing Pulsar."""
    tree = ast.parse(script_path.read_text(encoding="utf-8-sig"), filename=str(script_path))
    prefix = f"mcp__{svc_name}__"
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "describe_tools":
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Dict):
                    continue
                kv = {
                    k.value: v
                    for k, v in zip(sub.keys, sub.values, strict=False)
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                }
                if "inputSchema" not in kv:
                    continue
                raw_name = ""
                for key_name in ("publicName", "public_name", "name"):
                    candidate_node = kv.get(key_name)
                    if isinstance(candidate_node, ast.Constant) and isinstance(candidate_node.value, str):
                        candidate = candidate_node.value.strip()
                        if candidate:
                            raw_name = candidate
                            break
                if raw_name:
                    if raw_name.startswith(prefix):
                        raw_name = raw_name[len(prefix) :]
                    if raw_name:
                        names.append(raw_name)
    return names


def _collect_gateway_direct_tools(root: Path) -> tuple[set[str], list[str]]:
    """Return `(direct_public_tool_names, errors)` from `config/tool-gateway.example.json`."""
    errors: list[str] = []
    cfg_path = root / "config" / "tool-gateway.example.json"
    if not cfg_path.is_file():
        return set(), ["config/tool-gateway.example.json missing"]
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return set(), [f"config/tool-gateway.example.json unreadable: {exc}"]
    services = cfg.get("services")
    if not isinstance(services, dict):
        return set(), ["config/tool-gateway.example.json missing services object"]

    direct_tools: set[str] = set()
    for svc_name, svc_cfg in sorted(services.items()):
        if not isinstance(svc_cfg, dict):
            continue
        exposure = str(svc_cfg.get("exposure") or "direct").strip().lower()
        prefix = f"mcp__{svc_name}__"
        if exposure != "direct":
            raw_direct = svc_cfg.get("direct_tools")
            if isinstance(raw_direct, list):
                for item in raw_direct:
                    if not isinstance(item, str):
                        continue
                    tname = item.strip()
                    if tname.startswith(prefix):
                        tname = tname[len(prefix) :]
                    if tname:
                        direct_tools.add(tname)
            continue
        script_path = _resolve_adapter_script_from_command(root, svc_cfg.get("command"))
        if script_path is None:
            errors.append(
                f"direct gateway service {svc_name!r} has no resolvable adapter script in command"
            )
            continue
        try:
            declared = _extract_adapter_tool_names_ast(script_path, str(svc_name))
        except (OSError, SyntaxError) as exc:
            errors.append(f"failed to parse direct adapter {script_path}: {exc}")
            continue
        if not declared:
            errors.append(
                f"direct gateway service {svc_name!r} ({script_path.relative_to(root).as_posix()}) "
                "declared 0 tools in describe_tools()"
            )
            continue
        direct_tools.update(declared)
    return direct_tools, errors


def check_extension_gateway_tool_collisions(
    root: Path = REPO_ROOT,
    *,
    retired_extensions: frozenset[str] = RETIRED_GATEWAY_EXTENSIONS,
) -> list[str]:
    """Static collision gate between active `extensions/*.ts` and Tool Gateway direct tools.

    Checks:
    1. Anti-drift: every existing retired extension in `RETIRED_GATEWAY_EXTENSIONS`
       must correspond to actual direct gateway tool(s) in `config/tool-gateway.example.json`.
    2. Collision check: active `extensions/*.ts` (excluding `_`-prefixed helpers and
       `RETIRED_GATEWAY_EXTENSIONS`) must not collide with gateway direct tool `publicName`s,
       gateway meta tools (`load_tool_group`/`tool_invoke`), `pi_extension.ts` built-ins,
       or each other.
    """
    extract_names, detect_collisions = _load_pi_smoke_collision_helpers()
    direct_tools, errors = _collect_gateway_direct_tools(root)

    ext_dir = root / "extensions"
    if not ext_dir.is_dir():
        return [*errors, "extensions/ directory missing"]

    all_ts = sorted(p for p in ext_dir.glob("*.ts") if p.is_file())
    active_exts: list[Path] = []
    seen_retired: set[str] = set()

    for ts_path in all_ts:
        name = ts_path.name
        if name.startswith("_"):
            continue
        if name in retired_extensions:
            seen_retired.add(name)
            retired_tools = extract_names(ts_path)
            if not retired_tools:
                errors.append(
                    f"retired extension extensions/{name} registers no tools; "
                    "remove it or update RETIRED_GATEWAY_EXTENSIONS"
                )
            else:
                missing_direct = sorted(t for t in retired_tools if t not in direct_tools)
                if missing_direct:
                    errors.append(
                        f"RETIRED_GATEWAY_EXTENSIONS drift: extensions/{name} registers "
                        f"{missing_direct} which are not direct tools in config/tool-gateway.example.json"
                    )
            continue
        active_exts.append(ts_path)

    missing_retired = sorted(retired_extensions - seen_retired)
    if missing_retired:
        errors.append(
            f"RETIRED_GATEWAY_EXTENSIONS zombie entries not found under extensions/: {missing_retired}"
        )

    collisions = detect_collisions(active_exts, direct_tools)
    for col in collisions:
        tool_name = str(col.get("tool_name") or "")
        kind = str(col.get("kind") or "collision")
        raw_sources = col.get("sources") or []
        formatted_sources: list[str] = []
        for src in raw_sources:
            src_str = str(src)
            try:
                rel = Path(src_str).resolve().relative_to(root.resolve()).as_posix()
                formatted_sources.append(rel)
            except ValueError:
                formatted_sources.append(src_str)
        errors.append(
            f"tool name collision {tool_name!r} ({kind}): {', '.join(formatted_sources)}"
        )

    return errors


def _pulsar_helpers_available() -> bool:
    try:
        return importlib.util.find_spec("workflows.aide.helpers.preview_token") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def run_all_checks(
    root: Path = REPO_ROOT,
    *,
    allow_standalone: bool = False,
) -> dict[str, Any]:
    pulsar_ok = _pulsar_helpers_available()
    skipped_checks: list[dict[str, str]] = []

    results: dict[str, list[str]] = {
        "directory_layout": check_directory_layout(root),
        "gateway_example": check_gateway_example(root),
        "guardrail_coverage": check_guardrail_coverage(root),
        "ps1_encoding": check_ps1_encoding(root),
        "dws_prompts_drift_registered": check_dws_prompts_drift_registered(root),
        "no_duplicate_primitives": check_no_duplicate_primitives(root),
        "extension_gateway_tool_collisions": check_extension_gateway_tool_collisions(root),
    }

    tool_count = 0
    if pulsar_ok or not allow_standalone:
        results["templates"] = check_templates(root)
        results["mcp_tool_references"] = check_mcp_tool_references(root)
        results["group_instructions_contract"] = check_group_instructions_contract(root)
        schema_errors, tool_count = check_adapter_schemas()
        results["adapter_schemas"] = schema_errors
    else:
        reason = "pulsar helper workflows.aide.helpers.preview_token unavailable in standalone mode"
        for name in (
            "templates",
            "mcp_tool_references",
            "group_instructions_contract",
            "adapter_schemas",
        ):
            skipped_checks.append({"check": name, "reason": reason})

    all_errors = [f"[{k}] {msg}" for k, errs in results.items() for msg in errs]
    return {
        "ok": not all_errors,
        "standalone": not pulsar_ok,
        "adapter_modules": len(ADAPTER_MODULES),
        "tool_count": tool_count,
        "checks_run": sorted(results.keys()),
        "skipped_checks": skipped_checks,
        "error_count": len(all_errors),
        "errors": all_errors,
    }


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


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Static architecture & repository contract gate.")
    parser.add_argument(
        "--allow-standalone",
        action="store_true",
        help="Skip pulsar-dependent runtime import checks explicitly when pulsar is not installed.",
    )
    args = parser.parse_args(argv)
    report = run_all_checks(REPO_ROOT, allow_standalone=args.allow_standalone)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
