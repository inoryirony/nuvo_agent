"""Verify NuVo permissions example integrates cleanly with Pulsar PolicyEngine contact profiles."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

_policy_mod = importlib.import_module("workflows.aide.policy")
PolicyEngine = _policy_mod.PolicyEngine

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_permissions_example_contact_profiles_are_non_sensitive_and_populated() -> None:
    raw = json.loads((REPO_ROOT / "config" / "permissions.example.json").read_text(encoding="utf-8"))
    engine = PolicyEngine.from_dict(raw)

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
