"""Verify NuVo permissions example integrates cleanly with Pulsar PolicyEngine contact profiles."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_permissions_example_contact_profiles_are_non_sensitive_and_populated() -> None:
    policy_mod = pytest.importorskip("workflows.aide.policy")
    raw = json.loads((REPO_ROOT / "config" / "permissions.example.json").read_text(encoding="utf-8"))
    engine = policy_mod.PolicyEngine.from_dict(raw)

    identities = raw.get("identities") or {}
    assert identities, "permissions.example.json must declare example identities"

    for name, spec in identities.items():
        ids = spec.get("ids") or []
        assert ids, f"{name} must declare at least one id"
        channel, _, raw_sid = str(ids[0]).partition(":")
        desc = engine.describe_principal(channel, raw_sid)
        assert desc, f"{name} should produce a non-empty contact profile description"
        assert spec["note"] in desc
        # Account credentials/operator shortcodes must never leak into prompt profile descriptions
        for acc_val in (spec.get("accounts") or {}).values():
            if isinstance(acc_val, str) and acc_val and not acc_val.startswith("<"):
                assert acc_val not in desc
            elif isinstance(acc_val, dict):
                for op in acc_val.values():
                    if isinstance(op, str) and op and not op.startswith("<"):
                        assert op not in desc


def test_permissions_example_gateway_token_ttl_within_safe_bounds() -> None:
    raw = json.loads((REPO_ROOT / "config" / "permissions.example.json").read_text(encoding="utf-8"))
    ttl = int((raw.get("gateway") or {}).get("token_ttl_sec", 0))
    # Covers long multi-step turns (>5m) while bounding stateless HMAC replay/revocation exposure
    assert 900 <= ttl <= 1800, f"unexpected gateway.token_ttl_sec: {ttl}"


def test_dingtalk_office_locks_match_pulsar_descriptor() -> None:
    office_mod = pytest.importorskip("workflows.aide.channels.dws.office")
    described = office_mod.describe_office_tools()
    tools = described["tools"]
    assert len(tools) == 11

    expected_by_lock: dict[str, set[str]] = {}
    for spec in tools:
        lock = str(spec["lock"])
        expected_by_lock.setdefault(lock, set()).add(f"mcp__dingtalk_office__{spec['name']}")

    perms = json.loads((REPO_ROOT / "config" / "permissions.example.json").read_text(encoding="utf-8"))
    locks = perms["locks"]
    for lock_name, expected_tools in expected_by_lock.items():
        assert lock_name in locks, f"missing lock {lock_name} in permissions.example.json"
        lock_cfg = locks[lock_name]
        assert set(lock_cfg["tools"]) == expected_tools
        assert lock_cfg["allow_groups"] == []
        assert lock_cfg["allow_synthetic"] is False
        if lock_name == "dingtalk_self":
            assert "*" in lock_cfg["allow"] or "owner" in lock_cfg["allow"]
        else:
            assert lock_cfg["allow"] == ["owner"]

    gw = json.loads((REPO_ROOT / "config" / "tool-gateway.example.json").read_text(encoding="utf-8"))
    svc = gw["services"]["dingtalk_office"]
    assert svc["kind"] == "exec"
    assert svc["discover"] is True
    assert svc["lock"] == "dingtalk_self"
    assert "workflows.aide.channels.dws.office" in svc["command"]
    assert svc["cwd"] == "../../pulsar"
    assert svc["env"].get("DINGTALK_CLIENT_ID") == "env:DWS_CLIENT_ID"
    assert svc["env"].get("DINGTALK_CLIENT_SECRET") == "env:DWS_CLIENT_SECRET"
    assert svc["env"].get("DINGTALK_BOT_CLIENT_ID") == "env:DINGTALK_BOT_CLIENT_ID"
    assert svc["env"].get("DINGTALK_BOT_CLIENT_SECRET") == "env:DINGTALK_BOT_CLIENT_SECRET"

