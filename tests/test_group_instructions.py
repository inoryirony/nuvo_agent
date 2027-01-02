"""Regression tests for Nuvo G1.2 shared prompt group split & Pulsar group_instructions."""

from __future__ import annotations

import importlib
import importlib.machinery
import json
import re
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from scripts.ops import check_prod_drift, check_repo_contracts, sandbox_acceptance

_OPTIONAL_PULSAR_SDKS = ("websockets", "aibot", "lark_oapi", "imapclient", "cryptography")
_OPTIONAL_PULSAR_SUBMODULES = (
    "websockets",
    "websockets.client",
    "websockets.exceptions",
    "websockets.frames",
    "websockets.protocol",
    "websockets.uri",
    "aibot",
    "lark_oapi",
    "lark_oapi.api",
    "lark_oapi.api.im",
    "lark_oapi.api.im.v1",
    "lark_oapi.ws",
    "imapclient",
    "imapclient.exceptions",
    "cryptography",
    "cryptography.fernet",
    "cryptography.hazmat",
    "cryptography.hazmat.primitives",
    "cryptography.hazmat.primitives.ciphers",
    "cryptography.hazmat.primitives.ciphers.aead",
)


class _PlaceholderModule(types.ModuleType):
    """Minimal stand-in for optional Pulsar channel/mail SDKs absent from nuvo .venv."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.__spec__ = importlib.machinery.ModuleSpec(name, loader=None, is_package=True)
        self.__path__ = []

    def __getattr__(self, name: str) -> Any:
        if name == "parse_uri":
            return lambda uri: uri
        if name in {"InvalidURI", "ConnectionClosed", "IMAPClientError"}:
            return Exception
        return type(name, (), {})


@pytest.fixture(scope="module")
def pulsar_gateway() -> Iterator[tuple[Any, Any, Any]]:
    """Import real Pulsar tool_gateway modules without polluting sys.modules.

    Prefers attaching ``../pulsar/.venv`` site-packages via
    ``sandbox_acceptance._attach_pulsar_paths`` so real dependencies are used with
    zero stubs. Only when no Pulsar ``.venv`` is available, injects scoped placeholder
    modules (with valid ``ModuleSpec``) and completely restores ``sys.modules`` on
    module teardown.
    """
    pulsar_repo = sandbox_acceptance._find_pulsar_repo()
    if pulsar_repo is not None:
        sandbox_acceptance._attach_pulsar_paths(pulsar_repo)

    pre_modules = dict(sys.modules)
    injected_stubs = False
    stub_added_keys: list[str] = []
    stub_popped_modules: dict[str, Any] = {}

    try:
        tg = importlib.import_module("workflows.aide.tool_gateway")
        hh = importlib.import_module("workflows.aide.gateway_parts.http_handler")
        sp = importlib.import_module("workflows.aide.gateway_parts.specs")
    except ModuleNotFoundError as exc:
        root_pkg = (exc.name or "").split(".", 1)[0]
        if root_pkg not in _OPTIONAL_PULSAR_SDKS:
            raise

        injected_stubs = True
        for loaded in [
            k
            for k in list(sys.modules)
            if k not in pre_modules or k.startswith(("workflows.aide", "packages.common"))
        ]:
            mod = sys.modules.pop(loaded, None)
            if loaded in pre_modules and mod is not None:
                stub_popped_modules[loaded] = mod

        for modname in _OPTIONAL_PULSAR_SUBMODULES:
            if modname not in sys.modules:
                sys.modules[modname] = _PlaceholderModule(modname)

        try:
            tg = importlib.import_module("workflows.aide.tool_gateway")
            hh = importlib.import_module("workflows.aide.gateway_parts.http_handler")
            sp = importlib.import_module("workflows.aide.gateway_parts.specs")
        except BaseException:
            for k in list(sys.modules):
                if k not in pre_modules:
                    sys.modules.pop(k, None)
            sys.modules.update(stub_popped_modules)
            raise

        stub_added_keys = [k for k in sys.modules if k not in pre_modules]

    try:
        yield tg, hh, sp
    finally:
        if injected_stubs:
            for k in stub_added_keys:
                sys.modules.pop(k, None)
            for modname in _OPTIONAL_PULSAR_SUBMODULES:
                if modname in sys.modules and isinstance(sys.modules[modname], _PlaceholderModule):
                    sys.modules.pop(modname, None)
            sys.modules.update(stub_popped_modules)

REPO_ROOT = Path(__file__).resolve().parents[1]
SHARED_PROMPT = REPO_ROOT / "prompts" / "host" / "dws" / "00-shared.md"
GROUPS_DIR = REPO_ROOT / "prompts" / "groups"
GATEWAY_EXAMPLE = REPO_ROOT / "config" / "tool-gateway.example.json"

EXPECTED_DIRECT_SERVICES = {
    "audio_transcribe",
    "deliver_file",
    "engram_memory",
    "sandbox",
    "web_search",
}

EXPECTED_GROUPS = {
    "admin_access",
    "browser",
    "dingtalk_office",
    "erp",
    "hardware",
    "lan_share",
    "mail",
    "oa_print",
    "office",
    "qms",
}


def _load_gateway_example() -> dict[str, Any]:
    return json.loads(GATEWAY_EXAMPLE.read_text(encoding="utf-8"))


def _normalize_para(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def test_pulsar_tool_gateway_loads_all_group_instructions_from_example(
    pulsar_gateway: tuple[Any, Any, Any],
) -> None:
    tool_gateway, _http_handler, _specs = pulsar_gateway
    cfg = _load_gateway_example()
    services = cfg["services"]

    deferred_groups_seen: set[str] = set()
    for svc_name, svc_cfg in services.items():
        meta = tool_gateway._parse_service_exposure_meta(svc_name, svc_cfg, base_dir=REPO_ROOT)
        if meta.exposure == "deferred":
            grp = meta.group or svc_name
            deferred_groups_seen.add(grp)
            assert meta.group_instructions, f"deferred service {svc_name!r} loaded empty group_instructions"
            rel = svc_cfg["group_instructions_file"]
            disk_text = (REPO_ROOT / rel).read_text(encoding="utf-8-sig").strip()
            assert meta.group_instructions == disk_text
        else:
            assert not meta.group_instructions
            assert "group_instructions_file" not in svc_cfg

    assert deferred_groups_seen == EXPECTED_GROUPS

    tracked = tool_gateway.ToolGatewayServer._collect_instructions_files(cfg, base_dir=REPO_ROOT)
    expected_paths = tuple((GROUPS_DIR / f"{g}.md").resolve() for g in sorted(EXPECTED_GROUPS))
    assert set(tracked) == set(expected_paths)


def test_partition_visible_tools_deduplicates_multi_service_group_instructions(
    pulsar_gateway: tuple[Any, Any, Any],
) -> None:
    tool_gateway, _http_handler, _specs = pulsar_gateway
    _partition_visible_tools = _http_handler._partition_visible_tools
    GatewayServiceSpec = _specs.GatewayServiceSpec
    GatewayToolSpec = _specs.GatewayToolSpec
    cfg = _load_gateway_example()
    services = cfg["services"]

    active_entries: list[tuple[GatewayServiceSpec, GatewayToolSpec]] = []
    public_names: dict[str, str] = {}
    all_locks: set[str] = set()

    for svc_name, svc_cfg in services.items():
        lock = str(svc_cfg.get("lock") or svc_name)
        all_locks.add(lock)
        meta = tool_gateway._parse_service_exposure_meta(svc_name, svc_cfg, base_dir=REPO_ROOT)
        tname = f"{svc_name}_sample_tool"
        tool = GatewayToolSpec(
            name=tname,
            service=svc_name,
            public_name=tname,
            description="sample",
            lock=lock,
            input_schema={"type": "object", "properties": {}},
        )
        svc = GatewayServiceSpec(
            name=svc_name,
            lock=lock,
            timeout_sec=30.0,
            tools=(tool,),
            kind=str(svc_cfg.get("kind") or "exec"),
            exposure_meta=meta,
        )
        active_entries.append((svc, tool))
        public_names[tname] = tname

    direct_tools, deferred_groups = _partition_visible_tools(
        active_entries,
        public_names,
        all_locks,
    )
    assert len(direct_tools) == 5
    assert {t["name"].removesuffix("_sample_tool") for t in direct_tools} == EXPECTED_DIRECT_SERVICES
    assert set(deferred_groups.keys()) == EXPECTED_GROUPS

    for gname in EXPECTED_GROUPS:
        bucket = deferred_groups[gname]
        # Multi-service groups (oa_print, admin_access, hardware, dingtalk_office)
        # point to the same instructions file and must deduplicate to a single entry.
        assert len(bucket["instructions"]) == 1, f"group {gname!r} instructions not deduplicated"
        expected_text = (GROUPS_DIR / f"{gname}.md").read_text(encoding="utf-8-sig").strip()
        assert bucket["instructions"][0] == expected_text


def test_gateway_two_tier_topology_and_permissions_locks() -> None:
    cfg = _load_gateway_example()
    services = cfg["services"]
    direct_svcs = {k for k, v in services.items() if v.get("exposure") == "direct"}
    deferred_groups = {v.get("group") for v in services.values() if v.get("exposure") == "deferred"}
    assert direct_svcs == EXPECTED_DIRECT_SERVICES
    assert deferred_groups == EXPECTED_GROUPS
    for svc_name in ("erp", "qms", "lan_share", "dws_workspace"):
        assert services[svc_name]["exposure"] == "deferred"
        assert not services[svc_name].get("direct_tools")
    assert services["dws_workspace"]["group"] == "dingtalk_office"
    assert services["printer"]["group"] == "oa_print"

    perms = json.loads((REPO_ROOT / "config" / "permissions.example.json").read_text(encoding="utf-8"))
    locks = perms["locks"]
    for foundation_lock in ("web_search", "engram_memory", "deliver_file", "audio_transcribe", "lane_python"):
        assert foundation_lock in locks, f"missing foundation lock {foundation_lock}"
    for open_lock in ("web_search", "engram_memory"):
        assert locks[open_lock]["allow"] == ["*"]
        assert locks[open_lock]["allow_groups"] == ["*"]
        assert locks[open_lock]["allow_synthetic"] is True
    for write_lock in ("erp_write", "qms_write", "erp_cg_plan_draft"):
        assert write_lock in locks
        assert "*" not in (locks[write_lock].get("allow") or [])
        assert locks[write_lock]["allow_groups"] == []
        assert locks[write_lock]["allow_synthetic"] is False
    assert "mcp__erp__erp_cg_plan_draft" not in locks["erp_write"]["tools"]
    assert "mcp__erp__erp_perm" not in locks["erp_write"]["tools"]
    assert locks["erp_cg_plan_draft"]["tools"] == ["mcp__erp__erp_cg_plan_draft"]
    assert "mcp__erp__erp_perm" in locks["erp"]["tools"]
    assert "mcp__qms__qms_query" in locks["qms"]["tools"]


def test_group_instructions_preserve_domain_procedural_anchors() -> None:
    erp_txt = (GROUPS_DIR / "erp.md").read_text(encoding="utf-8")
    assert 'action="request"' not in erp_txt
    assert 'action="status"' not in erp_txt
    for anchor in (
        "apply",
        "list",
        "whois",
        "bind",
        "decide",
        "QX-",
        'task_write(status="waiting", waiting_on="@YYYY-MM-DD HH:MM")',
        "每天最多跟进 1 次",
        "po_lines",
        'erp_stock_pick(action="plan_lines", exact_order=true, limit=2000)',
    ):
        assert anchor in erp_txt, f"missing ERP anchor: {anchor!r}"

    qms_txt = (GROUPS_DIR / "qms.md").read_text(encoding="utf-8")
    for anchor in ("lookup", "item_notes", "ok"):
        assert anchor in qms_txt, f"missing QMS anchor: {anchor!r}"

    dt_txt = (GROUPS_DIR / "dingtalk_office.md").read_text(encoding="utf-8")
    assert "dws sheet/doc/todo/contact" in dt_txt
    assert "--params" in dt_txt
    assert "MSYS_NO_PATHCONV=1" in dt_txt
    assert "/v1.0/storage/" in dt_txt
    assert "/v1.0/drive/spaces/.../files" in dt_txt
    assert "topapi/chat/get" in dt_txt
    # Must NOT recommend `dws contact` as a valid command
    assert "查用户/部门详情：`dws contact`" not in dt_txt


def test_shared_prompt_size_pure_crlf_and_safety_redlines() -> None:
    raw = SHARED_PROMPT.read_bytes()
    assert 18_000 <= len(raw) <= 26_000, f"00-shared.md size {len(raw)} outside target 18KB–26KB"

    # Hard invariant (shared with test_track_a_browser.py & test_erp_legacy_adapters.py): pure CRLF.
    stripped = raw.replace(b"\r\n", b"")
    assert b"\n" not in stripped, "00-shared.md contains bare LF"
    assert b"\r" not in stripped, "00-shared.md contains bare CR"

    text = raw.decode("utf-8")
    required_anchors = [
        "load_tool_group",
        "tool_invoke",
        'query="plan"',
        'query="so"',
        "erp_kit_check",
        "Draft-Only",
        "严禁自批",
        "access_self_grant",
        "access_oa_request",
        "oa_template_propose",
        "oa_template_submit",
        "fill_secret",
        "enroll-web-cred.cmd",
        "origin（协议+域名+端口）",
        "021928301638672783",
        "04184622381838672783",
        "群聊敏感信息红线",
        "预祝您2027春节快乐，阖家欢乐！",
        "不得写成 BOE",
    ]
    for anchor in required_anchors:
        assert anchor in text, f"critical anchor missing from 00-shared.md: {anchor!r}"


def test_no_duplicate_paragraphs_between_shared_and_groups() -> None:
    def _extract_long_lines(path: Path) -> set[str]:
        out: set[str] = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            norm = _normalize_para(line)
            if len(norm) >= 40 and not norm.startswith("|") and not norm.startswith("> 适用工具"):
                out.add(norm)
        return out

    shared_lines = _extract_long_lines(SHARED_PROMPT)
    seen_group_lines: dict[str, str] = {}
    for gpath in sorted(GROUPS_DIR.glob("*.md")):
        glines = _extract_long_lines(gpath)
        overlap_shared = shared_lines & glines
        assert not overlap_shared, f"{gpath.name} duplicates paragraph(s) from 00-shared.md: {overlap_shared}"
        for ln in glines:
            assert ln not in seen_group_lines, (
                f"{gpath.name} duplicates paragraph from {seen_group_lines[ln]}: {ln!r}"
            )
            seen_group_lines[ln] = gpath.name


def test_group_instructions_repo_contract_and_drift_mappings() -> None:
    errors = check_repo_contracts.check_group_instructions_contract(REPO_ROOT)
    assert errors == [], f"group instructions contract failed: {errors}"

    drift_rels = {m.repo_rel for m in check_prod_drift.DEFAULT_MAPPINGS if m.group == "prompts-groups"}
    expected_rels = {f"prompts/groups/{g}.md" for g in EXPECTED_GROUPS}
    assert drift_rels == expected_rels


def test_pulsar_group_instructions_validation_guards(
    tmp_path: Path,
    pulsar_gateway: tuple[Any, Any, Any],
) -> None:
    tool_gateway, _http_handler, _specs = pulsar_gateway
    with pytest.raises(ValueError, match="cannot specify both"):
        tool_gateway._parse_group_instructions(
            "svc",
            {"group_instructions": "a", "group_instructions_file": "b.md"},
            base_dir=tmp_path,
        )

    with pytest.raises(ValueError, match="escapes config directory"):
        tool_gateway._parse_group_instructions(
            "svc",
            {"group_instructions_file": "../outside.md"},
            base_dir=tmp_path,
        )

    oversized = tmp_path / "huge.md"
    oversized.write_bytes(b"x" * (64 * 1024 + 1))
    with pytest.raises(ValueError, match="exceeds 65536 bytes"):
        tool_gateway._parse_group_instructions(
            "svc",
            {"group_instructions_file": "huge.md"},
            base_dir=tmp_path,
        )
