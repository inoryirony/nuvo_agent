"""Tests for permissions.json SSOT lookup/dual-write, sync_identity_maps.py, and check_onboard.py."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_mod(name: str, rel_path: str) -> Any:
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def erp_query_mod() -> Any:
    mod_dir = str(REPO_ROOT / "services" / "sksoft_erp" / "erpquery")
    if mod_dir not in sys.path:
        sys.path.insert(0, mod_dir)
    saved_q = sys.modules.get("queries_v1")
    saved_b = sys.modules.get("build")
    sys.modules["queries_v1"] = types.SimpleNamespace(QUERIES=[], BY_KEY={})
    sys.modules["build"] = types.SimpleNamespace(render=lambda *a, **k: "", MAX_LIMIT=100)
    try:
        mod = _load_mod("_ssot_erp_query", "services/sksoft_erp/erpquery/erp_query.py")
        sys.modules["erp_query"] = mod
        yield mod
    finally:
        if saved_q is None:
            sys.modules.pop("queries_v1", None)
        else:
            sys.modules["queries_v1"] = saved_q
        if saved_b is None:
            sys.modules.pop("build", None)
        else:
            sys.modules["build"] = saved_b


@pytest.fixture(scope="module")
def qms_query_mod() -> Any:
    mod_dir = str(REPO_ROOT / "services" / "kustom_qms" / "qmsquery")
    if mod_dir not in sys.path:
        sys.path.insert(0, mod_dir)
    return _load_mod("_ssot_qms_query", "services/kustom_qms/qmsquery/qms_query.py")


@pytest.fixture(scope="module")
def perm_flow_mod(erp_query_mod: Any) -> Any:
    _ = erp_query_mod
    mod_dir = str(REPO_ROOT / "services" / "sksoft_erp" / "erpquery")
    if mod_dir not in sys.path:
        sys.path.insert(0, mod_dir)
    return _load_mod("_ssot_perm_flow", "services/sksoft_erp/erpquery/perm_flow.py")


@pytest.fixture(scope="module")
def sync_mod() -> Any:
    return _load_mod("sync_identity_maps", "scripts/ops/sync_identity_maps.py")


@pytest.fixture(scope="module")
def onboard_mod() -> Any:
    ops_dir = str(REPO_ROOT / "scripts" / "ops")
    if ops_dir not in sys.path:
        sys.path.insert(0, ops_dir)
    return _load_mod("_ssot_check_onboard", "scripts/ops/check_onboard.py")


def _write_json(path: Path, data: dict[str, Any], *, bom: bool = False) -> None:
    enc = "utf-8-sig" if bom else "utf-8"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding=enc)


def test_erp_query_prefers_permissions_ssot_and_handles_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erp_query_mod: Any
) -> None:
    perm_file = tmp_path / "permissions.json"
    map_file = tmp_path / "erp-wecom-map.json"
    _write_json(
        perm_file,
        {
            "identities": {
                "LEGACY_LIST": ["dws:999"],
                "USER_SINGLE": {"ids": ["dws:1001"], "roles": ["erp_reader"], "accounts": {"erp": "u1"}},
                "USER_MULTI": {
                    "ids": ["dws:1002"],
                    "roles": ["erp_reader"],
                    "accounts": {"erp": {"newnuvo": "zly", "hangka": "CKZW"}},
                },
                "USER_FALLBACK": {"ids": ["dws:1003"], "roles": ["erp_reader"], "accounts": {}},
                "DUP_A": {"ids": ["dws:1004"], "roles": ["erp_reader"], "accounts": {"erp": "a"}},
                "DUP_B": {"ids": ["dws:1004"], "roles": ["erp_reader"], "accounts": {"erp": "b"}},
            }
        },
    )
    _write_json(
        map_file,
        {
            "by_wecom_id": {
                "1001": {"bh": "stale_map_bh"},
                "1003": {"bh": "fb_bh"},
            }
        },
    )
    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(map_file))

    assert erp_query_mod.bh_map_for_wecom("1001") == ("u1", {}, "")
    assert erp_query_mod.bh_map_for_wecom("dws:1001") == ("u1", {}, "")
    assert erp_query_mod.bh_map_for_wecom("1002") == ("zly", {"newnuvo": "zly", "hangka": "CKZW"}, "")
    # Matched dict identity without accounts.erp MUST fail closed (no legacy fallback).
    fb_bh, _, fb_reason = erp_query_mod.bh_map_for_wecom("1003")
    assert fb_bh is None and "尚未绑定" in fb_reason
    bh, _, reason = erp_query_mod.bh_map_for_wecom("1004")
    assert bh is None and "多个身份" in reason

    # Explicit empty NUVO_PERMISSIONS_FILE disables SSOT for isolated unit tests.
    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", "")
    assert erp_query_mod._permissions_path() == ""
    assert erp_query_mod.bh_map_for_wecom("1001") == ("stale_map_bh", {}, "")


def test_erp_query_rejects_partial_ask_missing_newnuvo_and_list_dup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erp_query_mod: Any
) -> None:
    perm_file = tmp_path / "permissions.json"
    map_file = tmp_path / "erp-wecom-map.json"
    _write_json(
        perm_file,
        {
            "identities": {
                "PARTIAL_ASK": {"ids": ["dws:11"], "accounts": {"erp": {"newnuvo": "ask", "hangka": "CKZW"}}},
                "NO_MAIN": {"ids": ["dws:12"], "accounts": {"erp": {"hangka": "CKZW"}}},
                "BAD_TYPE": {"ids": ["dws:13"], "accounts": {"erp": {"newnuvo": None, "hangka": "CKZW"}}},
                "LEGACY_WOB": ["wecom:wob_abc", "dws:wob_abc"],
                "DUP_DICT": {"ids": ["dws:wob_abc"], "accounts": {"erp": "x"}},
                "LIST_ONLY": ["wecom:wob_only"],
            }
        },
    )
    _write_json(map_file, {"by_wecom_id": {"wob_only": {"bh": "legacy_bh"}}})
    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(map_file))

    bh, _, reason = erp_query_mod.bh_map_for_wecom("11")
    assert bh is None and "待管理员审批" in reason
    bh, _, reason = erp_query_mod.bh_map_for_wecom("12")
    assert bh is None and "newnuvo" in reason
    bh, _, reason = erp_query_mod.bh_map_for_wecom("13")
    assert bh is None and "非字符串" in reason
    bh, _, reason = erp_query_mod.bh_map_for_wecom("wecom:wob_abc")
    assert bh is None and "多个身份" in reason
    # Single legacy list alias still resolves via legacy wob_ map.
    assert erp_query_mod.bh_map_for_wecom("wob_only") == ("legacy_bh", {}, "")


def test_qms_query_prefers_permissions_ssot_and_denies_missing_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qms_query_mod: Any
) -> None:
    perm_file = tmp_path / "permissions.json"
    map_file = tmp_path / "qms-wecom-map.json"
    _write_json(
        perm_file,
        {
            "identities": {
                "LEGACY_LIST": ["dws:999"],
                "SINGLE": {"ids": ["dws:2001"], "roles": ["qms_reader"], "accounts": {"qms": "s1"}},
                "MULTI": {
                    "ids": ["dws:2002"],
                    "roles": ["qms_reader"],
                    "accounts": {"qms": {"nuvo": "yaohu", "kustom": "yh"}},
                },
                "NUVO_ONLY": {
                    "ids": ["dws:2003"],
                    "roles": ["qms_reader"],
                    "accounts": {"qms": {"nuvo": "onlyn"}},
                },
                "DUP_1": {"ids": ["dws:2004"], "roles": ["qms_reader"], "accounts": {"qms": "x"}},
                "DUP_2": {"ids": ["dws:2004"], "roles": ["qms_reader"], "accounts": {"qms": "y"}},
                "UNBOUND_DICT": {"ids": ["dws:2006"], "roles": ["qms_reader"], "accounts": {}},
            }
        },
    )
    _write_json(
        map_file,
        {
            "by_wecom_id": {
                "2001": {"name": "stale", "accounts": {"nuvo": "stale"}},
                "2005": {"name": "fbq", "accounts": {"nuvo": "fbq"}},
                "2006": {"name": "revoked", "accounts": {"nuvo": "revoked"}},
            }
        },
    )
    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.setenv("DWS_QMS_WECOM_MAP", str(map_file))
    monkeypatch.setattr(qms_query_mod, "MAP_FILE", str(map_file))

    class _Args:
        def __init__(self, wecom_id: str) -> None:
            self.wecom_id = wecom_id
            self.account = ""

    assert qms_query_mod.resolve_identity(_Args("2001"), "nuvo") == ("s1", "wecom", "s1")
    assert qms_query_mod.resolve_identity(_Args("dws:2001"), "nuvo") == ("s1", "wecom", "s1")
    # String accounts.qms maps to nuvo ONLY (denies kustom).
    with pytest.raises(qms_query_mod.Deny):
        qms_query_mod.resolve_identity(_Args("2001"), "kustom")
    assert qms_query_mod.resolve_identity(_Args("2002"), "kustom") == ("yh", "wecom", "yaohu")
    with pytest.raises(qms_query_mod.Deny):
        qms_query_mod.resolve_identity(_Args("2003"), "kustom")
    with pytest.raises(qms_query_mod.Deny, match="多个身份"):
        qms_query_mod.resolve_identity(_Args("2004"), "nuvo")
    # Unknown identity falls back to legacy map; matched dict identity without qms fails closed.
    assert qms_query_mod.resolve_identity(_Args("2005"), "nuvo") == ("fbq", "wecom", "fbq")
    with pytest.raises(qms_query_mod.Deny):
        qms_query_mod.resolve_identity(_Args("2006"), "nuvo")

    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", "")
    assert qms_query_mod._permissions_path() == ""


def test_perm_flow_bind_and_unbind_sync_permissions_ssot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, perm_flow_mod: Any
) -> None:
    perm_file = tmp_path / "permissions.json"
    map_file = tmp_path / "erp-wecom-map.json"
    _write_json(
        perm_file,
        {
            "identities": {
                "MALL": {"ids": ["dws:999001"], "roles": ["erp_reader"], "accounts": {"erp": "mll"}},
                "ZLY": {
                    "ids": ["dws:100001"],
                    "roles": ["qms_reader"],
                    "accounts": {"erp": {"newnuvo": "old_zly", "hangka": "CKZW"}, "qms": "zly"},
                },
                "SSOT_ONLY": {
                    "ids": ["dws:300003"],
                    "roles": ["erp_reader"],
                    "accounts": {"erp": "ssot_bh"},
                },
            }
        },
    )
    _write_json(
        map_file,
        {
            "by_wecom_id": {
                "999001": {"bh": "mll"},
                "100001": {"bh": "old_zly", "bh_by_db": {"hangka": "CKZW"}},
            }
        },
        bom=True,
    )
    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(map_file))
    monkeypatch.setattr(perm_flow_mod, "WECOM_MAP", str(map_file))
    monkeypatch.setattr(perm_flow_mod, "bh_for_wecom", lambda c: ("mll", "") if c == "999001" else (None, "no"))
    monkeypatch.setattr(perm_flow_mod, "_is_admin", lambda c, b: c == "999001")
    monkeypatch.setattr(perm_flow_mod, "perm_status", lambda bh, cdbhs: {"newnuvo": {"acct": True, "perms": 2}})
    monkeypatch.setattr(perm_flow_mod, "_perm_count", lambda bh: 2)
    monkeypatch.setattr(perm_flow_mod, "operator_name", lambda bh: bh)

    # Existing multi-DB identity: force rebind updates newnuvo while preserving hangka override in BOTH files.
    ok, msg = perm_flow_mod.bind("999001", "100001", "zly2", force=True, note="test")
    assert ok is True, msg
    after = json.loads(perm_file.read_text(encoding="utf-8"))
    assert after["identities"]["ZLY"]["accounts"]["erp"] == {"hangka": "CKZW", "newnuvo": "zly2"}
    assert after["identities"]["ZLY"]["accounts"]["qms"] == "zly"
    assert "erp_reader" in after["identities"]["ZLY"]["roles"]
    map_after = json.loads(map_file.read_text(encoding="utf-8-sig"))
    assert map_after["by_wecom_id"]["100001"]["bh"] == "zly2"
    assert map_after["by_wecom_id"]["100001"]["bh_by_db"] == {"hangka": "CKZW"}

    # New user: creates DWS_<uid> with erp_reader and explicit per-db dict.
    ok, msg = perm_flow_mod.bind("999001", "200002", "newu", note="new")
    assert ok is True, msg
    after = json.loads(perm_file.read_text(encoding="utf-8"))
    assert after["identities"]["DWS_200002"] == {
        "ids": ["dws:200002"],
        "roles": ["erp_reader"],
        "accounts": {"erp": {"newnuvo": "newu"}},
    }

    # Rebinding an existing bare-string accounts.erp entry upgrades it to explicit per-db dict.
    ok, msg = perm_flow_mod.bind("999001", "300003", "ssot_bh2", force=True, note="upgrade")
    assert ok is True, msg
    after = json.loads(perm_file.read_text(encoding="utf-8"))
    assert after["identities"]["SSOT_ONLY"]["accounts"]["erp"] == {"newnuvo": "ssot_bh2"}

    # Unbind removes only accounts.erp, leaving qms and roles intact.
    ok, msg = perm_flow_mod.unbind("999001", "100001")
    assert ok is True, msg
    after = json.loads(perm_file.read_text(encoding="utf-8"))
    assert "erp" not in after["identities"]["ZLY"]["accounts"]
    assert after["identities"]["ZLY"]["accounts"]["qms"] == "zly"
    assert "100001" not in json.loads(map_file.read_text(encoding="utf-8-sig"))["by_wecom_id"]

    # SSOT-only unbind succeeds even when legacy map lacks entry.
    ok, msg = perm_flow_mod.unbind("999001", "300003")
    assert ok is True, msg
    after = json.loads(perm_file.read_text(encoding="utf-8"))
    assert "erp" not in after["identities"]["SSOT_ONLY"]["accounts"]

    # Invalid target format rejected by unbind.
    ok, msg = perm_flow_mod.unbind("999001", "bad id!")
    assert ok is False and "格式" in msg


def test_sync_identity_maps_import_conflict_sync_and_idempotency(tmp_path: Path, sync_mod: Any) -> None:
    perm_file = tmp_path / "permissions.json"
    erp_file = tmp_path / "erp-wecom-map.json"
    qms_file = tmp_path / "qms-wecom-map.json"

    _write_json(
        perm_file,
        {
            "identities": {
                "YAOHU": {"ids": ["dws:10"], "roles": ["erp_reader", "qms_reader"], "accounts": {"erp": "yh", "qms": "yaohu"}},
                "ZLY": {"ids": ["dws:20"], "roles": ["erp_reader"], "accounts": {"erp": {"newnuvo": "zly", "hangka": "CKZW"}, "qms": "zly"}},
                "CLJ": {"ids": ["dws:30"], "roles": ["erp_reader"], "accounts": {"erp": {"newnuvo": "clj", "hangka": "clj"}}},
            }
        },
    )
    _write_json(
        erp_file,
        {
            "_doc": "erp",
            "by_wecom_id": {
                "wob_legacy": {"bh": "oldw"},
                "10": {"bh": "yh", "note": "keep-me"},
                "20": {"bh": "zly", "bh_by_db": {"hangka": "CKZW"}},
                "30": {"bh": "clj"},
                "40": {"bh": "orphan_bh", "approved_by": "mll"},
            },
        },
        bom=True,
    )
    _write_json(
        qms_file,
        {
            "_doc": "qms",
            "by_wecom_id": {
                "wob_qms": {"name": "oldq", "accounts": {"nuvo": "oldq"}},
                "10": {"name": "yaohu", "yhxm": "姚虎", "accounts": {"nuvo": "yaohu", "kustom": "yh"}},
            },
        },
        bom=True,
    )

    # Check detects orphan ERP 40, QMS YAOHU missing kustom, QMS ZLY missing from map.
    assert sync_mod.main(["--check", "--permissions", str(perm_file), "--erp-map", str(erp_file), "--qms-map", str(qms_file)]) == 1

    # Import fills orphan 40 and upgrades YAOHU qms string -> dict.
    assert (
        sync_mod.main(
            [
                "--import-from-maps",
                "--permissions",
                str(perm_file),
                "--erp-map",
                str(erp_file),
                "--qms-map",
                str(qms_file),
                "--backup-tag",
                "t1",
            ]
        )
        == 0
    )
    assert (tmp_path / "permissions.json.bak-t1").is_file()
    p_after = json.loads(perm_file.read_text(encoding="utf-8"))
    assert p_after["identities"]["DWS_40"]["accounts"]["erp"] == {"newnuvo": "orphan_bh"}
    assert p_after["identities"]["YAOHU"]["accounts"]["erp"] == {"newnuvo": "yh"}
    assert p_after["identities"]["YAOHU"]["accounts"]["qms"] == {"kustom": "yh", "nuvo": "yaohu"}

    # Sync updates maps, preserves wob_*, preserves metadata, adds ZLY to QMS map, preserves BOM.
    assert (
        sync_mod.main(
            [
                "--sync",
                "--permissions",
                str(perm_file),
                "--erp-map",
                str(erp_file),
                "--qms-map",
                str(qms_file),
                "--backup-tag",
                "t1",
            ]
        )
        == 0
    )
    assert erp_file.read_bytes().startswith(b"\xef\xbb\xbf")
    assert qms_file.read_bytes().startswith(b"\xef\xbb\xbf")
    erp_after = json.loads(erp_file.read_text(encoding="utf-8-sig"))
    qms_after = json.loads(qms_file.read_text(encoding="utf-8-sig"))
    assert erp_after["by_wecom_id"]["wob_legacy"] == {"bh": "oldw"}
    assert erp_after["by_wecom_id"]["10"]["note"] == "keep-me"
    assert qms_after["by_wecom_id"]["wob_qms"]["name"] == "oldq"
    assert qms_after["by_wecom_id"]["10"]["yhxm"] == "姚虎"
    assert qms_after["by_wecom_id"]["20"]["accounts"] == {"nuvo": "zly"}

    # Re-check is now 0 drift and clean.
    assert sync_mod.main(["--check", "--permissions", str(perm_file), "--erp-map", str(erp_file), "--qms-map", str(qms_file)]) == 0

    # Remove DWS_40 from permissions.json -> --sync deletes stale non-wob_ entry from erp map.
    del p_after["identities"]["DWS_40"]
    _write_json(perm_file, p_after)
    assert sync_mod.main(["--sync", "--permissions", str(perm_file), "--erp-map", str(erp_file), "--qms-map", str(qms_file)]) == 0
    assert "40" not in json.loads(erp_file.read_text(encoding="utf-8-sig"))["by_wecom_id"]

    # Conflict refusal in --import-from-maps.
    erp_bad = json.loads(erp_file.read_text(encoding="utf-8-sig"))
    erp_bad["by_wecom_id"]["10"]["bh"] = "different_bh"
    _write_json(erp_file, erp_bad, bom=True)
    assert (
        sync_mod.main(["--import-from-maps", "--permissions", str(perm_file), "--erp-map", str(erp_file), "--qms-map", str(qms_file)])
        == 1
    )


def test_check_onboard_offline_checks_and_strict_mode(tmp_path: Path, onboard_mod: Any) -> None:
    pilot = tmp_path / "pilot"
    pilot.mkdir()
    erp_map = tmp_path / "erp-wecom-map.json"
    qms_map = tmp_path / "qms-wecom-map.json"
    _write_json(
        pilot / "permissions.json",
        {
            "identities": {
                "MALL": {"ids": ["dws:1"], "roles": ["erp_reader", "coremail_reader"], "accounts": {"erp": {"newnuvo": "mll"}, "coremail": "mark"}},
                "MATZ": {"ids": ["dws:2"], "roles": ["erp_reader"], "accounts": {"erp": {"newnuvo": "mll"}}},
            }
        },
    )
    _write_json(erp_map, {"by_wecom_id": {"1": {"bh": "mll"}, "2": {"bh": "mll"}}})
    _write_json(qms_map, {"by_wecom_id": {}})
    _write_json(pilot / "mailboxes.json", {"defaults": {"imap_host": "127.0.0.1", "imap_port": 143}, "accounts": {}})
    _write_json(
        pilot / "coremail-mailboxes.json",
        {
            "defaults": {"imap_host": "c1.icoremail.net", "imap_port": 993},
            "accounts": {"mark": {"password": "dpapi:secrets/coremail-mark.dpapi", "allow_send": False}},
        },
    )
    _write_json(
        pilot / "printer-routing.json",
        {"default_printer": "p1", "printers": {"p1": {"allowed_contact_ids": ["dws:1"]}}, "pending_shared_printers": {}},
    )

    rep = onboard_mod.run_preflight(pilot_dir=pilot, erp_map=erp_map, qms_map=qms_map, strict=False)
    assert rep["ok"] is True
    assert rep["summary"]["errors"] == 0
    assert any("pending_dpapi_enrollment" in f["message"] for f in rep["findings"] if f["severity"] == "WARN")
    assert any(f["check"] == "cross_person_account_collision" and f["severity"] == "INFO" for f in rep["findings"])

    # Strict fails on warning.
    assert onboard_mod.run_preflight(pilot_dir=pilot, erp_map=erp_map, qms_map=qms_map, strict=True)["ok"] is False

    # Broken printer ref + missing QMS account + duplicate ID produce ERROR/WARN accurately.
    _write_json(
        pilot / "permissions.json",
        {
            "identities": {
                "A": {"ids": ["dws:1"], "roles": ["qms_reader"], "accounts": {}},
                "B": {"ids": ["dws:1"], "roles": ["erp_reader"], "accounts": {"erp": {"newnuvo": "x"}}},
            }
        },
    )
    _write_json(pilot / "printer-routing.json", {"default_printer": "missing_p", "printers": {}})
    bad = onboard_mod.run_preflight(pilot_dir=pilot, erp_map=erp_map, qms_map=qms_map)
    assert bad["ok"] is False
    checks = {f["check"] for f in bad["findings"] if f["severity"] == "ERROR"}
    assert {"identity_duplicate_ids", "ssot_map_drift", "printer_routing_sanity"} <= checks
    assert any(f["check"] == "role_without_backend_account" and f["severity"] == "WARN" for f in bad["findings"])


def test_adapter_env_whitelists_pass_nuvo_permissions_file() -> None:
    erp_q = _load_mod("_chk_adp_erp_q", "adapters/erp/erp_query.py")
    erp_p = _load_mod("_chk_adp_erp_p", "adapters/erp/erp_perm.py")
    qms_q = _load_mod("_chk_adp_qms_q", "adapters/qms/qms_query_adapter.py")
    assert "NUVO_PERMISSIONS_FILE" in erp_q._QUERY_ENV_KEYS
    assert "NUVO_PERMISSIONS_FILE" in erp_p._PERM_ENV_KEYS
    assert "NUVO_PERMISSIONS_FILE" in qms_q._ALLOWED_ENV_KEYS


def test_sync_identity_maps_strict_guards_and_clears_stale_flags(tmp_path: Path, sync_mod: Any) -> None:
    perm_file = tmp_path / "permissions.json"
    erp_file = tmp_path / "erp-wecom-map.json"
    qms_file = tmp_path / "qms-wecom-map.json"

    # --sync clears stale pending/disabled/yxq='ask'/dbs and is immediately idempotent.
    _write_json(
        perm_file,
        {
            "identities": {
                "U1": {"ids": ["dws:100"], "roles": ["erp_reader", "qms_reader"], "accounts": {"erp": {"newnuvo": "u1"}, "qms": "q1"}},
            }
        },
    )
    _write_json(erp_file, {"by_wecom_id": {"100": {"bh": "old", "pending": True, "disabled": True, "dbs": ["hangka"]}}})
    _write_json(qms_file, {"by_wecom_id": {"100": {"name": "q1", "pending": True, "disabled": True, "yxq": "ask", "accounts": {"nuvo": "q1"}}}})
    assert sync_mod.main(["--sync", "--permissions", str(perm_file), "--erp-map", str(erp_file), "--qms-map", str(qms_file)]) == 0
    e_ent = json.loads(erp_file.read_text(encoding="utf-8-sig"))["by_wecom_id"]["100"]
    q_ent = json.loads(qms_file.read_text(encoding="utf-8-sig"))["by_wecom_id"]["100"]
    assert "pending" not in e_ent and "disabled" not in e_ent and "dbs" not in e_ent and e_ent["bh"] == "u1"
    assert "pending" not in q_ent and "disabled" not in q_ent and "yxq" not in q_ent
    assert sync_mod.main(["--check", "--permissions", str(perm_file), "--erp-map", str(erp_file), "--qms-map", str(qms_file)]) == 0

    # Strict parser rejects partial ask, missing newnuvo, legacy dbs, unknown qms db key, and duplicate map keys.
    assert sync_mod.parse_erp_strict({"newnuvo": "ask", "hangka": "CKZW"})[1].startswith("partial_ask")
    assert sync_mod.parse_erp_strict({"hangka": "CKZW"})[1] == "missing_newnuvo"
    assert sync_mod.parse_erp_strict({"bh": "zly", "dbs": ["hangka"]})[1] == "legacy_dbs_field_unsupported"
    assert sync_mod.parse_qms_strict({"name": "foo", "note": "bar"})[1].startswith("unknown_qms_db")

    _write_json(erp_file, {"by_wecom_id": {"100": {"bh": "u1"}, "dws:100": {"bh": "u1"}}})
    drift = sync_mod.compute_map_drift(
        json.loads(perm_file.read_text(encoding="utf-8")),
        json.loads(erp_file.read_text(encoding="utf-8")),
        json.loads(qms_file.read_text(encoding="utf-8")),
    )
    assert drift["ok"] is False and any(e["error"] == "duplicate_map_keys" for e in drift["schema_errors"])

    # List entry collision detected in compute_map_drift.
    _write_json(
        perm_file,
        {
            "identities": {
                "LIST_OLD": ["dws:100"],
                "U1": {"ids": ["dws:100"], "roles": ["erp_reader"], "accounts": {"erp": {"newnuvo": "u1"}}},
            }
        },
    )
    _write_json(erp_file, {"by_wecom_id": {"100": {"bh": "u1"}}})
    dup_rep = sync_mod.compute_map_drift(
        json.loads(perm_file.read_text(encoding="utf-8")),
        json.loads(erp_file.read_text(encoding="utf-8")),
        json.loads(qms_file.read_text(encoding="utf-8")),
    )
    assert dup_rep["ok"] is False and dup_rep["duplicate_ids"] == [{"uid": "100", "identities": ["LIST_OLD", "U1"]}]


def test_perm_flow_rollback_on_map_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, perm_flow_mod: Any
) -> None:
    perm_file = tmp_path / "permissions.json"
    map_file = tmp_path / "erp-wecom-map.json"
    _write_json(perm_file, {"identities": {"MALL": {"ids": ["dws:999001"], "roles": ["erp_reader"], "accounts": {"erp": "mll"}}}})
    _write_json(map_file, {"by_wecom_id": {"999001": {"bh": "mll"}}})
    before = perm_file.read_bytes()
    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(map_file))
    monkeypatch.setattr(perm_flow_mod, "WECOM_MAP", str(map_file))
    monkeypatch.setattr(perm_flow_mod, "bh_for_wecom", lambda c: ("mll", ""))
    monkeypatch.setattr(perm_flow_mod, "_is_admin", lambda c, b: True)
    monkeypatch.setattr(perm_flow_mod, "perm_status", lambda bh, cdbhs: {"newnuvo": {"acct": True, "perms": 1}})
    monkeypatch.setattr(perm_flow_mod, "_perm_count", lambda bh: 1)

    def _boom(*a: Any, **k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(perm_flow_mod, "_write_map_entry", _boom)
    ok, msg = perm_flow_mod.bind("999001", "555666", "newbh")
    assert ok is False and "已回滚" in msg
    assert perm_file.read_bytes() == before


def test_check_onboard_scrubs_secrets_and_handles_malformed_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, onboard_mod: Any
) -> None:
    pilot = tmp_path / "pilot"
    pilot.mkdir()
    erp_map = tmp_path / "erp-wecom-map.json"
    qms_map = tmp_path / "qms-wecom-map.json"
    _write_json(
        pilot / "permissions.json",
        {
            "identities": {
                "BAD_TYPES": {"ids": ["dws:1"], "roles": "not-a-list", "accounts": ["not-a-dict"]},
                "MAIL_USER": {"ids": ["dws:2"], "roles": ["coremail_reader"], "accounts": {"coremail": "u"}},
            }
        },
    )
    _write_json(erp_map, {"by_wecom_id": {}})
    _write_json(qms_map, {"by_wecom_id": {}})
    _write_json(
        pilot / "coremail-mailboxes.json",
        {
            "defaults": {"imap_host": "c1.icoremail.net", "imap_port": 993, "allow_send": "true"},
            "accounts": {"u": {"password": "dpapi: secrets/u.dpapi "}},
        },
    )
    (pilot / "secrets").mkdir()
    (pilot / "secrets" / "u.dpapi").write_bytes(b"fake")
    _write_json(pilot / "printer-routing.json", {"printers": {}})

    rep = onboard_mod.run_preflight(pilot_dir=pilot, erp_map=erp_map, qms_map=qms_map)
    assert rep["ok"] is False
    assert any("roles must be a list" in f["message"] for f in rep["findings"])
    assert any("accounts must be a dict" in f["message"] for f in rep["findings"])
    assert any("allow_send=true" in f["message"] for f in rep["findings"])
    assert not any("pending_dpapi_enrollment" in f["message"] for f in rep["findings"])

    # Secret scrubbing check in _scrub_secret.
    assert "S3cr3t!" not in onboard_mod._scrub_secret("AUTH failed password=S3cr3t! bye", ["S3cr3t!"])
    assert "***" in onboard_mod._scrub_secret("AUTH failed password=S3cr3t! bye", ["S3cr3t!"])

    # Timeout handling in _probe_printers_live on simulated win32.
    import subprocess as _sp

    monkeypatch.setattr(sys, "platform", "win32")

    def _timeout(*a: Any, **k: Any) -> Any:
        raise _sp.TimeoutExpired(cmd=a[0], timeout=10)

    monkeypatch.setattr(onboard_mod.subprocess, "run", _timeout)
    findings: list[dict[str, Any]] = []
    onboard_mod._probe_printers_live({"printers": {r"\\CLJPRINT\HP": {}}}, findings)
    assert any(f["check"] == "probe_printers" and f["severity"] == "WARN" for f in findings)
    assert any(f["check"] == "probe_printer_smb" and f["severity"] == "WARN" for f in findings)


def test_bare_string_erp_rejected_upgraded_and_matches_erp_cli_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, perm_flow_mod: Any, sync_mod: Any, onboard_mod: Any
) -> None:
    erp_cli = _load_mod("_chk_erp_cli", "adapters/erp/_erp_cli.py")
    pilot = tmp_path / "pilot"
    pilot.mkdir()
    perm_file = pilot / "permissions.json"
    erp_file = tmp_path / "erp-wecom-map.json"
    qms_file = tmp_path / "qms-wecom-map.json"
    _write_json(
        perm_file,
        {
            "identities": {
                "MALL": {"ids": ["dws:999001"], "roles": ["erp_reader"], "accounts": {"erp": {"newnuvo": "mll"}}},
                "ZQ": {"ids": ["dws:404"], "roles": ["erp_reader"], "accounts": {"erp": "zhangqin"}},
                "ORPHAN_STR": {"ids": ["dws:505"], "roles": ["erp_reader"], "accounts": {"erp": "only_perm"}},
            }
        },
    )
    _write_json(erp_file, {"by_wecom_id": {"999001": {"bh": "mll"}, "404": {"bh": "zhangqin"}}})
    _write_json(qms_file, {"by_wecom_id": {}})
    _write_json(pilot / "printer-routing.json", {"printers": {}})

    # --check, --sync, and check_onboard MUST fail closed on bare-string accounts.erp (incl. ids:[] / wob_only).
    assert sync_mod.parse_erp_strict("zhangqin", require_dict=True) == (None, "bare_string_erp_account")
    assert sync_mod.parse_erp_strict("ask", require_dict=True) == (None, "pending_ask_erp_account")
    assert sync_mod.parse_erp_strict("ASK", require_dict=True) == (None, "pending_ask_erp_account")
    assert sync_mod.parse_erp_strict("   ", require_dict=True) == (None, "empty_erp_account")
    assert sync_mod.main(["--check", "--permissions", str(perm_file), "--erp-map", str(erp_file), "--qms-map", str(qms_file)]) == 1
    assert sync_mod.main(["--sync", "--permissions", str(perm_file), "--erp-map", str(erp_file), "--qms-map", str(qms_file)]) == 1
    rep = onboard_mod.run_preflight(pilot_dir=pilot, erp_map=erp_file, qms_map=qms_file)
    assert rep["ok"] is False
    assert any(
        f["severity"] == "ERROR"
        and f["check"] == "permissions_schema"
        and f.get("details", {}).get("error") == "bare_string_erp_account"
        for f in rep["findings"]
    )
    assert any("schema=" in f["message"] for f in rep["findings"] if f["check"] == "ssot_map_drift")
    # ZQ has bare_string_erp_account schema error -> no spurious in_map_only drift for uid 404.
    drift_zq = sync_mod.compute_map_drift(
        json.loads(perm_file.read_text(encoding="utf-8")),
        json.loads(erp_file.read_text(encoding="utf-8")),
        json.loads(qms_file.read_text(encoding="utf-8")),
    )
    assert not any(d["uid"] == "404" for d in drift_zq["erp_drifts"])

    # No-UID and wob-only bare-string identities are caught by --check/--sync/check_onboard AND upgraded by --import-from-maps.
    no_uid_perm = {
        "identities": {
            "NO_IDS": {"ids": [], "roles": ["erp_reader"], "accounts": {"erp": "no_id_op"}},
            "WOB_ONLY": {"ids": ["wecom:wob_abc"], "roles": ["erp_reader"], "accounts": {"erp": "wob_op"}},
        }
    }
    no_uid_drift = sync_mod.compute_map_drift(no_uid_perm, {"by_wecom_id": {}}, {"by_wecom_id": {}})
    assert no_uid_drift["ok"] is False
    assert {e["identity"] for e in no_uid_drift["schema_errors"]} == {"NO_IDS", "WOB_ONLY"}
    no_uid_sync = sync_mod._sync_maps_in_memory(no_uid_perm, {"by_wecom_id": {}}, {"by_wecom_id": {}})
    assert no_uid_sync["ok"] is False and {e["identity"] for e in no_uid_sync["schema_errors"]} == {"NO_IDS", "WOB_ONLY"}
    no_uid_imp = sync_mod._import_from_maps_in_memory(no_uid_perm, {"by_wecom_id": {}}, {"by_wecom_id": {}})
    assert no_uid_imp["ok"] is True
    assert no_uid_perm["identities"]["NO_IDS"]["accounts"]["erp"] == {"newnuvo": "no_id_op"}
    assert no_uid_perm["identities"]["WOB_ONLY"]["accounts"]["erp"] == {"newnuvo": "wob_op"}

    # Conflict + bare-string coexistence leaves perm_data untouched and emits no fake upgrade_erp_to_dict.
    conflict_perm = json.loads(perm_file.read_text(encoding="utf-8"))
    conflict_erp = {"by_wecom_id": {"999001": {"bh": "mll"}, "404": {"bh": "other_bh"}}}
    conflict_res = sync_mod._import_from_maps_in_memory(conflict_perm, conflict_erp, {"by_wecom_id": {}})
    assert conflict_res["ok"] is False
    assert conflict_perm["identities"]["ZQ"]["accounts"]["erp"] == "zhangqin"
    assert conflict_perm["identities"]["ORPHAN_STR"]["accounts"]["erp"] == "only_perm"
    assert not any(c["action"] == "upgrade_erp_to_dict" for c in conflict_res["changes"])
    assert any(c.get("perm") == "zhangqin" for c in conflict_res["conflicts"])

    # Pending "ask" is NOT silently overwritten by --import-from-maps.
    ask_perm = {"identities": {"PENDING_ASK": {"ids": ["dws:707"], "roles": ["erp_reader"], "accounts": {"erp": "ask"}}}}
    ask_res = sync_mod._import_from_maps_in_memory(ask_perm, {"by_wecom_id": {"707": {"bh": "should_not_set"}}}, {"by_wecom_id": {}})
    assert ask_res["ok"] is False and ask_perm["identities"]["PENDING_ASK"]["accounts"]["erp"] == "ask"
    assert any(c.get("reason") == "pending_ask_erp_account" for c in ask_res["conflicts"])

    # --import-from-maps upgrades ALL bare-string accounts.erp (both in-map and perm-only) and is idempotent.
    res = sync_mod._import_from_maps_in_memory(
        json.loads(perm_file.read_text(encoding="utf-8")),
        json.loads(erp_file.read_text(encoding="utf-8")),
        json.loads(qms_file.read_text(encoding="utf-8")),
    )
    assert res["ok"] is True
    upgraded_ids = {c["identity"] for c in res["changes"] if c["action"] == "upgrade_erp_to_dict"}
    assert upgraded_ids == {"ZQ", "ORPHAN_STR"}

    assert (
        sync_mod.main(["--import-from-maps", "--permissions", str(perm_file), "--erp-map", str(erp_file), "--qms-map", str(qms_file)])
        == 0
    )
    p_after = json.loads(perm_file.read_text(encoding="utf-8"))
    assert p_after["identities"]["ZQ"]["accounts"]["erp"] == {"newnuvo": "zhangqin"}
    assert p_after["identities"]["ORPHAN_STR"]["accounts"]["erp"] == {"newnuvo": "only_perm"}
    # Idempotent second run produces zero changes.
    res2 = sync_mod._import_from_maps_in_memory(
        p_after,
        json.loads(erp_file.read_text(encoding="utf-8")),
        json.loads(qms_file.read_text(encoding="utf-8")),
    )
    assert res2 == {"ok": True, "changes": [], "conflicts": []}

    # Cross-module contract: output feeds directly into _erp_cli.resolve_erp_bh without AMBIGUOUS_ACCOUNT_BINDING,
    # and secondary databases stay strictly unbound.
    assert erp_cli.resolve_erp_bh({"principal": "ZQ", "accounts": p_after["identities"]["ZQ"]["accounts"]}, "newnuvo") == "zhangqin"
    assert (
        erp_cli.resolve_erp_bh({"principal": "ORPHAN_STR", "accounts": p_after["identities"]["ORPHAN_STR"]["accounts"]}, "newnuvo")
        == "only_perm"
    )
    with pytest.raises(Exception) as exc_hk:
        erp_cli.resolve_erp_bh({"principal": "ZQ", "accounts": p_after["identities"]["ZQ"]["accounts"]}, "hangka")
    assert getattr(exc_hk.value, "code", None) == "UNBOUND_ERP_ACCOUNT"

    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(erp_file))
    monkeypatch.setattr(perm_flow_mod, "WECOM_MAP", str(erp_file))
    monkeypatch.setattr(perm_flow_mod, "bh_for_wecom", lambda c: ("mll", "") if c == "999001" else (None, "no"))
    monkeypatch.setattr(perm_flow_mod, "_is_admin", lambda c, b: c == "999001")
    monkeypatch.setattr(perm_flow_mod, "perm_status", lambda bh, cdbhs: {"newnuvo": {"acct": True, "perms": 1}})
    monkeypatch.setattr(perm_flow_mod, "_perm_count", lambda bh: 1)
    monkeypatch.setattr(perm_flow_mod, "operator_name", lambda bh: bh)
    ok, msg = perm_flow_mod.bind("999001", "606001", "fresh_op", note="contract")
    assert ok is True, msg
    p_bound = json.loads(perm_file.read_text(encoding="utf-8"))
    assert p_bound["identities"]["DWS_606001"]["accounts"]["erp"] == {"newnuvo": "fresh_op"}
    assert (
        erp_cli.resolve_erp_bh({"principal": "DWS_606001", "accounts": p_bound["identities"]["DWS_606001"]["accounts"]}, "newnuvo")
        == "fresh_op"
    )

    # perm_flow cur_erp=None writes dict; malformed cur_erp fails closed instead of silently overwriting.
    p_bound["identities"]["NONE_ERP"] = {"ids": ["dws:808001"], "roles": ["erp_reader"], "accounts": {"erp": None}}
    p_bound["identities"]["BAD_ERP"] = {"ids": ["dws:909001"], "roles": ["erp_reader"], "accounts": {"erp": ["bad"]}}
    _write_json(perm_file, p_bound)
    ok, msg = perm_flow_mod.bind("999001", "808001", "none_op", note="fill")
    assert ok is True, msg
    assert json.loads(perm_file.read_text(encoding="utf-8"))["identities"]["NONE_ERP"]["accounts"]["erp"] == {"newnuvo": "none_op"}
    ok, msg = perm_flow_mod.bind("999001", "909001", "bad_op", note="deny")
    assert ok is False and "格式异常" in msg
    assert json.loads(perm_file.read_text(encoding="utf-8"))["identities"]["BAD_ERP"]["accounts"]["erp"] == ["bad"]


def test_shared_identity_ssot_python_and_engram_canonical_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate `adapters/_identity.py`, migrated adapters, and `engram-erp-lib.mjs` `canonicalId`."""
    import os
    import shutil
    import subprocess

    from adapters import _identity as id_mod
    from adapters._two_phase import AdapterError
    from adapters.erp import _erp_cli as erp_cli, erp_kit_check, erp_perm, erp_query
    from adapters.qms import qms_query_adapter

    perm_file = tmp_path / "permissions.json"
    erp_map = tmp_path / "erp-wecom-map.json"
    qms_map = tmp_path / "qms-wecom-map.json"
    cfg_file = tmp_path / "erp-agent-config.json"
    q_script = tmp_path / "erp_query.py"
    qms_script = tmp_path / "qms_query.py"
    q_script.write_text("# stub\n", encoding="utf-8")
    qms_script.write_text("# stub\n", encoding="utf-8")
    cfg_file.write_text(
        json.dumps({"admin": {"bh": "mll", "dingtalk_ids": [], "wecom_ids": []}, "paths": {"root": str(tmp_path)}}),
        encoding="utf-8",
    )

    _write_json(
        perm_file,
        {
            "identities": {
                "ALICE": {
                    "ids": ["dws:100001", "wecom:wob_alice001"],
                    "name": "AliceSSOT",
                    "accounts": {
                        "erp": {"newnuvo": "al_nv", "hangka": "al_hk"},
                        "qms": {"nuvo": "AliceQMS", "hangka": "AliceQmsHk"},
                    },
                },
                "STR_USER": {
                    "ids": ["dws:100002"],
                    "accounts": {"erp": "str_op", "qms": "StrQMS"},
                },
                "REVOKED": {
                    "ids": ["dws:100003"],
                    "accounts": {"erp": None, "qms": None},
                },
                "ASK_USER": {
                    "ids": ["dws:100004"],
                    "accounts": {"erp": {"newnuvo": "ask"}},
                },
                "ALIAS_ONLY": ["wecom:wob_alias001", "dws:100005"],
                "BH_ONLY_DT": {
                    "ids": ["dws:100006"],
                    "accounts": {"erp": {"newnuvo": "bh_shared"}},
                },
                "BH_ONLY_WECOM": {
                    "ids": ["wecom:wob_bh001"],
                    "accounts": {"erp": {"newnuvo": "bh_shared"}},
                },
                "DUP_A": {"ids": ["dws:100009"], "accounts": {"erp": "op_a"}},
                "DUP_B": {"ids": ["dws:100009"], "accounts": {"erp": "op_b"}},
                "LEGACY_NO_WOB": {"ids": ["dws:100010"], "accounts": {"erp": {"newnuvo": "leg_op"}}},
                "AMBIG_MAP_DT": {"ids": ["dws:100011"], "accounts": {"erp": {"newnuvo": "dup_bh"}}},
                "SEC_DB_ONLY": {"ids": ["dws:100012"], "accounts": {"erp": {"newnuvo": "own_nv", "hangka": "al_nv"}}},
                "WE_NON_WOB": {"ids": ["dws:abc123"], "accounts": {"erp": {"newnuvo": "dt_abc"}}},
            }
        },
    )
    _write_json(
        erp_map,
        {
            "by_wecom_id": {
                "dws:100001": {"bh": "stale_map_bh"},
                "dws:100003": {"bh": "revoked_map_bh"},
                "dws:100005": {"bh": "alias_map_bh"},
                "dws:200001": {"bh": "fallback_bridge_bh"},
                "200002": {"bh": "map_only_dt"},
                "200003": {"bh": "dup_bh"},
                "wob_maponly01": {"bh": "map_only_dt"},
                "wob_legacy01": {"bh": "leg_op"},
                "wob_dup_a": {"bh": "dup_bh"},
                "wob_dup_b": {"bh": "dup_bh"},
            }
        },
    )
    _write_json(
        qms_map,
        {
            "by_wecom_id": {
                "dws:100001": {"name": "StaleQmsMap"},
                "dws:200001": {"name": "FallbackQmsMap"},
            }
        },
    )

    monkeypatch.delenv("NUVO_PERMISSIONS_FILE", raising=False)
    monkeypatch.setenv("DWS_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.setenv("NUVO_ERP_WECOM_MAP", str(erp_map))
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(erp_map))
    monkeypatch.setenv("DWS_QMS_WECOM_MAP", str(qms_map))
    monkeypatch.setenv("DWS_AGENT_CONFIG", str(cfg_file))

    # 1) Priority: caller > permissions.json (via DWS_PERMISSIONS_FILE alias) > legacy map
    assert (
        id_mod.resolve_erp_operator(
            {"contact_id": "dws:100001", "accounts": {"erp": {"newnuvo": "caller_op"}}},
            "newnuvo",
        )
        == "caller_op"
    )
    assert id_mod.resolve_erp_operator({"contact_id": "dws:100001"}, "newnuvo") == "al_nv"
    assert id_mod.resolve_erp_operator({"contact_id": "dws:100001"}, "hangka") == "al_hk"
    assert id_mod.resolve_erp_operator({"contact_id": "dws:100005"}, "newnuvo") == "alias_map_bh"
    assert id_mod.resolve_erp_operator({"contact_id": "dws:200001"}, "newnuvo") == "fallback_bridge_bh"

    # Flat legacy map compatibility
    flat_map = tmp_path / "flat-map.json"
    _write_json(flat_map, {"dws:300001": {"newnuvo": "flat_op"}})
    assert (
        id_mod.resolve_erp_operator(
            {"contact_id": "dws:300001"},
            "newnuvo",
            permissions_path="",
            wecom_map_path=flat_map,
        )
        == "flat_op"
    )

    # Dict identity in SSOT fails closed (no resurrection from stale legacy map)
    for bad_id in ("dws:100003", "dws:100004"):
        with pytest.raises(AdapterError) as exc_erp:
            id_mod.resolve_erp_operator({"contact_id": bad_id}, "newnuvo")
        assert exc_erp.value.code == "UNBOUND_ERP_ACCOUNT"
    with pytest.raises(AdapterError) as exc_dup:
        id_mod.resolve_erp_operator({"contact_id": "dws:100009"}, "newnuvo")
    assert exc_dup.value.code == "IDENTITY_CONFLICT"

    # QMS priority + label resolution
    assert (
        id_mod.resolve_qms_operator(
            {"contact_id": "dws:100001", "accounts": {"qms": {"nuvo": "CallerQMS"}}},
            "nuvo",
        )
        == ("CallerQMS", "CallerQMS")
    )
    assert id_mod.resolve_qms_operator({"contact_id": "dws:100001"}, "hangka") == ("AliceQmsHk", "AliceQMS")
    assert id_mod.resolve_qms_operator({"contact_id": "dws:100002"}, "nuvo") == ("StrQMS", "StrQMS")
    with pytest.raises(AdapterError) as exc_qms_hk:
        id_mod.resolve_qms_operator({"contact_id": "dws:100002"}, "hangka")
    assert exc_qms_hk.value.code == "UNBOUND_QMS_ACCOUNT"
    assert id_mod.resolve_qms_operator({"contact_id": "dws:200001"}, "nuvo") == ("FallbackQmsMap", "FallbackQmsMap")
    assert qms_query_adapter._operator_label("dws", "100001", qms_script) == "AliceQMS"
    assert qms_query_adapter._operator_label("dws", "200001", qms_script) == "FallbackQmsMap"

    # 2) Migrated ERP read sites honor permissions.json over stale map and fail closed when revoked
    assert erp_cli.resolve_erp_bh({"principal": "dws:100001"}, "hangka") == "al_hk"
    assert erp_query._resolve_query_identity({"contact_id": "dws:100001"}, q_script, "hangka") == ("dws:100001", "al_hk")
    assert erp_query._resolve_query_identity({"contact_id": "dws:200001"}, q_script, "newnuvo") == ("dws:200001", "fallback_bridge_bh")
    with pytest.raises(AdapterError):
        erp_query._resolve_query_identity({"contact_id": "dws:100003"}, q_script, "newnuvo")
    assert erp_perm._resolve_effective_wecom_id({"contact_id": "dws:100001"}, q_script) == ("100001", "al_nv")
    assert erp_perm._resolve_effective_wecom_id({"contact_id": "dws:100003"}, q_script) == ("100003", "")
    assert erp_perm._resolve_effective_wecom_id({"contact_id": "dws:200001"}, q_script) == ("200001", "fallback_bridge_bh")
    kit_cfg = erp_kit_check._load_config()
    assert erp_kit_check._resolve_operator_bh({"contact_id": "dws:100001"}, kit_cfg, "hangka") == ("al_hk", False)
    assert erp_kit_check._resolve_operator_bh({"contact_id": "dws:200001"}, kit_cfg, "newnuvo") == ("fallback_bridge_bh", False)

    # P2-1: non-wob_ wecom: prefix must not match dws: candidates
    assert id_mod.perm_id_candidates("wecom:abc123") == {"abc123", "wecom:abc123"}
    assert "dws:abc123" not in id_mod.perm_id_candidates("wecom:abc123")
    assert id_mod.perm_id_candidates("wecom:wob_abc") == {"wob_abc", "wecom:wob_abc", "dws:wob_abc"}

    # NUVO_PERMISSIONS_FILE="" explicitly disables SSOT even when DWS_PERMISSIONS_FILE is set
    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", "")
    assert id_mod.resolve_erp_operator({"contact_id": "dws:100001"}, "newnuvo") == "stale_map_bh"

    # 3) engram-erp-lib.mjs canonicalId: preserves INDIVIDUAL:wob_* continuity via permissions.json + map fallback
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    engram_home = tmp_path / "engram-home"
    engram_home.mkdir()
    shutil.copy2(erp_map, engram_home / "erp-wecom-map.json")
    lib_uri = (REPO_ROOT / "services" / "sksoft_erp" / "engram-erp-lib.mjs").as_uri()
    js = (
        f"import {{ canonicalId }} from {json.dumps(lib_uri)};\n"
        "console.log(JSON.stringify({\n"
        "  aliceBare: canonicalId('100001'),\n"
        "  alicePrefixed: canonicalId('dws:100001'),\n"
        "  bhReverse: canonicalId('100006'),\n"
        "  permToMapBh: canonicalId('100010'),\n"
        "  ambigPermToMapBh: canonicalId('100011'),\n"
        "  ambigMapFallback: canonicalId('200003'),\n"
        "  secDbNoCross: canonicalId('100012'),\n"
        "  wecomUnlisted: canonicalId('wecom:wob_unlisted99'),\n"
        "  wecomNonWobNoCross: canonicalId('wecom:abc123'),\n"
        "  dupSafe: canonicalId('100009'),\n"
        "  mapFallback: canonicalId('200002'),\n"
        "  wobSelf: canonicalId('wob_alice001'),\n"
        "}));\n"
    )
    proc = subprocess.run(
        [node, "--input-type=module", "-e", js],
        env={
            "PATH": os.environ.get("PATH", ""),
            "ENGRAM_ERP_HOME": str(engram_home),
            "DWS_PERMISSIONS_FILE": str(perm_file),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["aliceBare"] == "wob_alice001"
    assert out["alicePrefixed"] == "wob_alice001"
    assert out["bhReverse"] == "wob_bh001"
    assert out["permToMapBh"] == "wob_legacy01"
    assert out["ambigPermToMapBh"] == "100011"
    assert out["ambigMapFallback"] == "200003"
    assert out["secDbNoCross"] == "100012"
    assert out["wecomUnlisted"] == "wob_unlisted99"
    assert out["wecomNonWobNoCross"] == "wecom:abc123"
    assert out["dupSafe"] == "100009"
    assert out["mapFallback"] == "wob_maponly01"
    assert out["wobSelf"] == "wob_alice001"

    # Without permissions file, canonicalId smoothly falls back to erp-wecom-map.json and strips wecom:wob_*
    proc_fb = subprocess.run(
        [
            node,
            "--input-type=module",
            "-e",
            f"import {{ canonicalId }} from {json.dumps(lib_uri)};"
            "console.log(JSON.stringify({ map: canonicalId('200002'), wob: canonicalId('wecom:wob_unlisted99') }));",
        ],
        env={"PATH": os.environ.get("PATH", ""), "ENGRAM_ERP_HOME": str(engram_home)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc_fb.stdout) == {"map": "wob_maponly01", "wob": "wob_unlisted99"}


def test_consolidated_erp_adapters_dbs_and_permissions_priority_consistency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify all 7 ERP adapters share canonical dbs checks and permissions.json > wecom-map priority."""
    from adapters import _identity as id_mod
    from adapters._two_phase import AdapterError
    from adapters.erp import (
        _erp_cli as erp_cli,
        erp_kit_check,
        erp_perm,
        erp_po,
        erp_purchase_inbound,
        erp_query,
        erp_stock_pick,
    )

    perm_file = tmp_path / "permissions.json"
    erp_map = tmp_path / "erp-wecom-map.json"
    cfg_file = tmp_path / "erp-agent-config.json"
    q_script = tmp_path / "erp_query.py"
    q_script.write_text("# stub\n", encoding="utf-8")
    cfg_file.write_text(
        json.dumps(
            {
                "features": {"write": True},
                "admin": {"bh": "mll", "dingtalk_ids": [], "wecom_ids": []},
                "paths": {"root": str(tmp_path)},
            }
        ),
        encoding="utf-8",
    )

    _write_json(
        perm_file,
        {
            "identities": {
                "SSOT_USER": {
                    "ids": ["dws:500001"],
                    "accounts": {"erp": {"newnuvo": "ssot_nv", "hangka": "ssot_hk"}},
                },
                "SSOT_REVOKED": {
                    "ids": ["dws:500002"],
                    "accounts": {"erp": None},
                },
            }
        },
    )
    _write_json(
        erp_map,
        {
            "by_wecom_id": {
                "dws:500001": {"bh": "stale_nv", "dbs": ["newnuvo"]},
                "dws:500002": {"bh": "revoked_stale"},
                "dws:500003": {"bh": "map_nv", "bh_by_db": {"hangka": "map_hk"}, "dbs": ["newnuvo", "hangka"]},
                "dws:500004": {"bh": "bad_dbs_op", "dbs": "newnuvo"},
            }
        },
    )

    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.setenv("NUVO_ERP_WECOM_MAP", str(erp_map))
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(erp_map))
    monkeypatch.setenv("DWS_AGENT_CONFIG", str(cfg_file))
    monkeypatch.delenv("DWS_ERP_QUERY_SCRIPT", raising=False)

    po_cfg = erp_po._load_config()
    in_cfg = erp_purchase_inbound._load_config()
    sp_cfg = erp_stock_pick._load_config()
    kit_cfg = erp_kit_check._load_config()
    assert po_cfg is not None and in_cfg is not None and sp_cfg is not None

    caller_ssot = {"contact_id": "dws:500001", "chat_type": "dm"}
    caller_revoked = {"contact_id": "dws:500002", "chat_type": "dm"}
    caller_map = {"contact_id": "dws:500003", "chat_type": "dm"}
    caller_bad_dbs = {"contact_id": "dws:500004", "chat_type": "dm"}

    # 1) permissions.json wins over stale wecom-map (even when stale map restricts dbs to newnuvo only).
    assert id_mod.resolve_erp_operator(caller_ssot, "hangka") == "ssot_hk"
    assert erp_cli.resolve_erp_bh(caller_ssot, "hangka") == "ssot_hk"
    assert erp_po._resolve_operator_bh(caller_ssot, po_cfg, "hangka") == "ssot_hk"
    assert erp_purchase_inbound._resolve_operator_bh(caller_ssot, in_cfg, "hangka") == "ssot_hk"
    assert erp_stock_pick._resolve_operator_bh(caller_ssot, sp_cfg, "hangka") == "ssot_hk"
    assert erp_kit_check._resolve_operator_bh(caller_ssot, kit_cfg, "hangka") == ("ssot_hk", False)
    assert erp_query._resolve_query_identity(caller_ssot, q_script, "hangka") == ("dws:500001", "ssot_hk")
    assert erp_perm._resolve_effective_wecom_id(caller_ssot, q_script) == ("500001", "ssot_nv")

    # 2) Revoked SSOT identity fails closed everywhere (never resurrects stale map entry).
    for fn in (
        lambda: id_mod.resolve_erp_operator(caller_revoked, "newnuvo"),
        lambda: erp_cli.resolve_erp_bh(caller_revoked, "newnuvo"),
        lambda: erp_po._resolve_operator_bh(caller_revoked, po_cfg, "newnuvo"),
        lambda: erp_purchase_inbound._resolve_operator_bh(caller_revoked, in_cfg, "newnuvo"),
        lambda: erp_stock_pick._resolve_operator_bh(caller_revoked, sp_cfg, "newnuvo"),
        lambda: erp_kit_check._resolve_operator_bh(caller_revoked, kit_cfg, "newnuvo"),
        lambda: erp_query._resolve_query_identity(caller_revoked, q_script, "newnuvo"),
    ):
        with pytest.raises(AdapterError) as exc:
            fn()
        assert exc.value.code == "UNBOUND_ERP_ACCOUNT"
    assert erp_perm._resolve_effective_wecom_id(caller_revoked, q_script) == ("500002", "")

    # 3) Unenrolled user falls back to erp-wecom-map.json with consistent bh_by_db and dbs enforcement.
    assert id_mod.resolve_erp_operator(caller_map, "newnuvo") == "map_nv"
    assert id_mod.resolve_erp_operator(caller_map, "hangka") == "map_hk"
    assert erp_cli.resolve_erp_bh(caller_map, "hangka") == "map_hk"
    assert erp_po._resolve_operator_bh(caller_map, po_cfg, "hangka") == "map_hk"
    assert erp_purchase_inbound._resolve_operator_bh(caller_map, in_cfg, "hangka") == "map_hk"
    assert erp_stock_pick._resolve_operator_bh(caller_map, sp_cfg, "hangka") == "map_hk"
    assert erp_kit_check._resolve_operator_bh(caller_map, kit_cfg, "hangka") == ("map_hk", False)
    assert erp_query._resolve_query_identity(caller_map, q_script, "hangka") == ("dws:500003", "map_hk")
    assert erp_query._resolve_query_identity(caller_map, q_script, None) == ("dws:500003", "map_nv")
    assert erp_perm._resolve_effective_wecom_id(caller_map, q_script) == ("500003", "map_nv")

    # Disallowed db ("maixu" not in dbs=["newnuvo", "hangka"]) fails closed with UNBOUND_ERP_ACCOUNT everywhere.
    for fn in (
        lambda: id_mod.resolve_erp_operator(caller_map, "maixu"),
        lambda: erp_cli.resolve_erp_bh(caller_map, "maixu"),
        lambda: erp_po._resolve_operator_bh(caller_map, po_cfg, "maixu"),
        lambda: erp_purchase_inbound._resolve_operator_bh(caller_map, in_cfg, "maixu"),
        lambda: erp_stock_pick._resolve_operator_bh(caller_map, sp_cfg, "maixu"),
        lambda: erp_kit_check._resolve_operator_bh(caller_map, kit_cfg, "maixu"),
        lambda: erp_query._resolve_query_identity(caller_map, q_script, "maixu"),
    ):
        with pytest.raises(AdapterError) as exc:
            fn()
        assert exc.value.code == "UNBOUND_ERP_ACCOUNT"

    # Malformed dbs field fails closed with INVALID_ERP_ACCOUNT.
    with pytest.raises(AdapterError) as exc_bad:
        erp_po._resolve_operator_bh(caller_bad_dbs, po_cfg, "newnuvo")
    assert exc_bad.value.code == "INVALID_ERP_ACCOUNT"

    # 4) Explicitly disabling SSOT via NUVO_PERMISSIONS_FILE="" falls back cleanly to wecom-map + dbs gate.
    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", "")
    assert erp_po._resolve_operator_bh(caller_ssot, po_cfg, "newnuvo") == "stale_nv"
    with pytest.raises(AdapterError) as exc_fb_db:
        erp_po._resolve_operator_bh(caller_ssot, po_cfg, "hangka")
    assert exc_fb_db.value.code == "UNBOUND_ERP_ACCOUNT"


def test_erp_identity_security_boundaries_empty_dbs_revoked_wecom_id_and_pending_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative regressions for P1/P2 findings:
    - explicit empty `dbs: []` / `[""]` fails closed (vs missing `dbs` key allowed)
    - revoked `wecom_id` fails closed in `resolve_erp_operator` and is ignored by the 6 adapters
    - bridge entry `{"pending": True}` fails with `UNBOUND_ERP_ACCOUNT` (not `INVALID_ERP_ACCOUNT`)
    """
    from adapters import _identity as id_mod
    from adapters._two_phase import AdapterError
    from adapters.erp import (
        _erp_cli as erp_cli,
        erp_kit_check,
        erp_perm,
        erp_po,
        erp_purchase_inbound,
        erp_query,
        erp_stock_pick,
    )

    perm_file = tmp_path / "permissions.json"
    erp_map = tmp_path / "erp-wecom-map.json"
    cfg_file = tmp_path / "erp-agent-config.json"
    q_script = tmp_path / "erp_query.py"
    q_script.write_text("# stub\n", encoding="utf-8")
    cfg_file.write_text(
        json.dumps(
            {
                "features": {"write": True},
                "admin": {"bh": "mll", "dingtalk_ids": [], "wecom_ids": []},
                "paths": {"root": str(tmp_path)},
            }
        ),
        encoding="utf-8",
    )

    _write_json(
        perm_file,
        {
            "identities": {
                "REVOKED_WECOM": {
                    "ids": ["wecom:wc_revoked_01"],
                    "accounts": {"erp": None},
                },
            }
        },
    )
    _write_json(
        erp_map,
        {
            "by_wecom_id": {
                "dws:600001": {"bh": "empty_dbs_op", "dbs": []},
                "dws:600002": {"bh": "blank_dbs_op", "dbs": ["", "   "]},
                "dws:600003": {"bh": "nodbs_op"},
                "dws:600004": {"pending": True},
                "wc_revoked_01": {"bh": "stale_revoked_op"},
                "wecom:wc_revoked_01": {"bh": "stale_revoked_op"},
                "wc_only_map": {"bh": "map_wecom_op"},
            }
        },
    )

    monkeypatch.setenv("NUVO_PERMISSIONS_FILE", str(perm_file))
    monkeypatch.setenv("NUVO_ERP_WECOM_MAP", str(erp_map))
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(erp_map))
    monkeypatch.setenv("DWS_AGENT_CONFIG", str(cfg_file))
    monkeypatch.delenv("DWS_ERP_QUERY_SCRIPT", raising=False)

    po_cfg = erp_po._load_config()
    in_cfg = erp_purchase_inbound._load_config()
    sp_cfg = erp_stock_pick._load_config()
    kit_cfg = erp_kit_check._load_config()
    assert po_cfg is not None and in_cfg is not None and sp_cfg is not None

    # 1) Explicit empty `dbs: []` and `[""]` MUST fail closed with UNBOUND_ERP_ACCOUNT,
    #    whereas omitting `"dbs"` remains allowed for any valid database.
    for cid in ("dws:600001", "dws:600002"):
        caller_empty = {"contact_id": cid, "chat_type": "dm"}
        for fn in (
            lambda c=caller_empty: id_mod.resolve_erp_operator(c, "newnuvo"),
            lambda c=caller_empty: erp_cli.resolve_erp_bh(c, "newnuvo"),
            lambda c=caller_empty: erp_po._resolve_operator_bh(c, po_cfg, "newnuvo"),
            lambda c=caller_empty: erp_purchase_inbound._resolve_operator_bh(c, in_cfg, "newnuvo"),
            lambda c=caller_empty: erp_stock_pick._resolve_operator_bh(c, sp_cfg, "newnuvo"),
            lambda c=caller_empty: erp_kit_check._resolve_operator_bh(c, kit_cfg, "newnuvo"),
            lambda c=caller_empty: erp_query._resolve_query_identity(c, q_script, "newnuvo"),
        ):
            with pytest.raises(AdapterError) as exc:
                fn()
            assert exc.value.code == "UNBOUND_ERP_ACCOUNT"

    caller_nodbs = {"contact_id": "dws:600003", "chat_type": "dm"}
    assert id_mod.resolve_erp_operator(caller_nodbs, "hangka") == "nodbs_op"
    assert erp_po._resolve_operator_bh(caller_nodbs, po_cfg, "hangka") == "nodbs_op"
    assert erp_query._resolve_query_identity(caller_nodbs, q_script, "hangka") == ("dws:600003", "nodbs_op")

    # 2) Revoked `wecom_id` MUST fail closed in resolve_erp_operator / _erp_cli (never leak to erp-wecom-map.json),
    #    and the 6 ERP adapters MUST NOT accept `caller["wecom_id"]` at all (neither revoked nor active).
    for caller_rev in (
        {"wecom_id": "wc_revoked_01", "chat_type": "dm"},
        {"wecom_id": "wecom:wc_revoked_01", "chat_type": "dm"},
        {"contact_id": "dws:unenrolled_777", "wecom_id": "wc_revoked_01", "chat_type": "dm"},
    ):
        for fn in (
            lambda c=caller_rev: id_mod.resolve_erp_operator(c, "newnuvo"),
            lambda c=caller_rev: erp_cli.resolve_erp_bh(c, "newnuvo"),
            lambda c=caller_rev: erp_po._resolve_operator_bh(c, po_cfg, "newnuvo"),
            lambda c=caller_rev: erp_purchase_inbound._resolve_operator_bh(c, in_cfg, "newnuvo"),
            lambda c=caller_rev: erp_stock_pick._resolve_operator_bh(c, sp_cfg, "newnuvo"),
            lambda c=caller_rev: erp_kit_check._resolve_operator_bh(c, kit_cfg, "newnuvo"),
            lambda c=caller_rev: erp_query._resolve_query_identity(c, q_script, "newnuvo"),
        ):
            with pytest.raises(AdapterError) as exc:
                fn()
            assert exc.value.code == "UNBOUND_ERP_ACCOUNT"
        assert erp_perm._resolve_effective_wecom_id(caller_rev, q_script)[1] == ""

    # Even an unenrolled active `wecom_id` in erp-wecom-map.json MUST NOT be picked up by the 6 adapters
    # via `caller["wecom_id"]` (only resolve_erp_operator / _erp_cli honors legacy `caller["wecom_id"]`).
    caller_wecom_only = {"contact_id": "dws:unenrolled_888", "wecom_id": "wc_only_map", "chat_type": "dm"}
    assert id_mod.resolve_erp_operator(caller_wecom_only, "newnuvo") == "map_wecom_op"
    for fn in (
        lambda: erp_po._resolve_operator_bh(caller_wecom_only, po_cfg, "newnuvo"),
        lambda: erp_purchase_inbound._resolve_operator_bh(caller_wecom_only, in_cfg, "newnuvo"),
        lambda: erp_stock_pick._resolve_operator_bh(caller_wecom_only, sp_cfg, "newnuvo"),
        lambda: erp_kit_check._resolve_operator_bh(caller_wecom_only, kit_cfg, "newnuvo"),
        lambda: erp_query._resolve_query_identity(caller_wecom_only, q_script, "newnuvo"),
    ):
        with pytest.raises(AdapterError) as exc:
            fn()
        assert exc.value.code == "UNBOUND_ERP_ACCOUNT"
    assert erp_perm._resolve_effective_wecom_id(caller_wecom_only, q_script) == ("unenrolled_888", "")

    # 3) Bridge entry `{"pending": True}` (no bh/bh_by_db) MUST report UNBOUND_ERP_ACCOUNT, NOT INVALID_ERP_ACCOUNT.
    caller_pending = {"contact_id": "dws:600004", "chat_type": "dm"}
    for fn in (
        lambda: id_mod.resolve_erp_operator(caller_pending, "newnuvo"),
        lambda: erp_cli.resolve_erp_bh(caller_pending, "newnuvo"),
        lambda: erp_po._resolve_operator_bh(caller_pending, po_cfg, "newnuvo"),
        lambda: erp_purchase_inbound._resolve_operator_bh(caller_pending, in_cfg, "newnuvo"),
        lambda: erp_stock_pick._resolve_operator_bh(caller_pending, sp_cfg, "newnuvo"),
        lambda: erp_kit_check._resolve_operator_bh(caller_pending, kit_cfg, "newnuvo"),
        lambda: erp_query._resolve_query_identity(caller_pending, q_script, "newnuvo"),
    ):
        with pytest.raises(AdapterError) as exc:
            fn()
        assert exc.value.code == "UNBOUND_ERP_ACCOUNT"
    assert erp_perm._resolve_effective_wecom_id(caller_pending, q_script) == ("600004", "")
