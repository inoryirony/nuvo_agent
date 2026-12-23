from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters.printer import printer_route as mod

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "printer-routing.example.json"


def _sample_config() -> dict:
    return {
        "printers": {
            "HPC01803AAD1FF": {
                "label": "办公室 HP 黑白机",
                "location": "二楼办公区",
                "department": "综合办公",
                "aliases": ["二楼黑白机", "办公室HP", "office-hp"],
            },
            "EPSON_QA_L3250": {
                "label": "品管部爱普生彩喷",
                "location": "三楼品管办公室",
                "department": "品管部",
                "aliases": ["QA彩喷", "品管打印机"],
            },
            "ZEBRA_IQC_LABEL": {
                "label": "IQC 来料标签机",
                "location": "一楼来料检验区",
                "department": "IQC",
                "aliases": ["IQC标签机", "iqc-zebra"],
            },
        },
        "by_contact_id": {
            "076151525524150210": "EPSON_QA_L3250",
            "dws:998877665544332211": "ZEBRA_IQC_LABEL",
        },
        "by_role": {
            "iqc": "ZEBRA_IQC_LABEL",
            "qa": "EPSON_QA_L3250",
        },
        "fallback_printer": "HPC01803AAD1FF",
    }


def test_example_config_file_loads_cleanly() -> None:
    cfg = mod.load_routing_config(EXAMPLE_CONFIG_PATH)
    assert "HPC01803AAD1FF" in cfg["printers"]
    assert cfg["printers"]["HPC01803AAD1FF"]["label"] == "办公室 HP 黑白机"
    assert cfg["printers"]["HPC01803AAD1FF"]["location"] == "二楼办公区"
    assert isinstance(cfg["by_contact_id"], dict)
    assert isinstance(cfg["by_role"], dict)
    assert cfg["fallback_printer"] == "HPC01803AAD1FF"


def test_resolution_priority_order_all_tiers() -> None:
    cfg = _sample_config()

    # 1a. Explicit exact Windows printer name overrides contact/role/fallback
    r1 = mod.resolve_printer(
        cfg,
        requested_printer="HPC01803AAD1FF",
        contact_id="dws:076151525524150210",
        roles=("iqc",),
        system_default="SYS_DEFAULT_PRN",
        available_printers=["HPC01803AAD1FF", "EPSON_QA_L3250"],
    )
    assert r1["printer"] == "HPC01803AAD1FF"
    assert r1["route_source"] == "explicit"
    assert r1["is_available"] is True
    assert r1["receipt_notice"] == "已路由至：【办公室 HP 黑白机】（二楼办公区，系统名：HPC01803AAD1FF）"

    # 1b. Explicit case-insensitive alias & label match
    r_alias = mod.resolve_printer(cfg, requested_printer="OFFICE-HP")
    assert r_alias["printer"] == "HPC01803AAD1FF"
    assert r_alias["route_source"] == "explicit_alias"
    assert r_alias["label"] == "办公室 HP 黑白机"

    r_label = mod.resolve_printer(cfg, requested_printer="iqc 来料标签机")
    assert r_label["printer"] == "ZEBRA_IQC_LABEL"
    assert r_label["route_source"] == "explicit_alias"
    assert r_label["location"] == "一楼来料检验区"

    # 1c. Unlisted explicit printer fails closed by default; allowed only with allow_unlisted=True
    r_unlisted = mod.resolve_printer(cfg, requested_printer="AD_HOC_PRN", available_printers=["HPC01803AAD1FF"])
    assert r_unlisted["ok"] is False
    assert r_unlisted["error"] == "PRINTER_NOT_REGISTERED"
    assert r_unlisted["printer"] == ""
    assert r_unlisted["route_source"] == "unresolved"

    cfg_allow_unlisted = {**cfg, "allow_unlisted": True}
    r_unlisted_ok = mod.resolve_printer(
        cfg_allow_unlisted,
        requested_printer="AD_HOC_PRN",
        available_printers=["HPC01803AAD1FF"],
    )
    assert r_unlisted_ok["ok"] is True
    assert r_unlisted_ok["printer"] == "AD_HOC_PRN"
    assert r_unlisted_ok["route_source"] == "explicit"
    assert r_unlisted_ok["is_available"] is False
    assert "未检测到该打印机" in r_unlisted_ok["receipt_notice"]

    # UNC backslash paths are ALWAYS rejected even when allow_unlisted=True
    try:
        mod.resolve_printer(cfg_allow_unlisted, requested_printer=r"\\evil-server\share")
        raise AssertionError("expected ValueError for UNC path")
    except ValueError:
        pass
    cfg_unc_fallback = {**cfg_allow_unlisted, "fallback_printer": r"\\evil-server\share"}
    r_unc_fb = mod.resolve_printer(cfg_unc_fallback)
    assert r_unc_fb["ok"] is False
    assert r_unc_fb["error"] == "INVALID_PRINTER_NAME"

    # Admin-registered Windows shared UNC printer in config["printers"] IS allowed
    cfg_reg_unc = {
        **cfg,
        "printers": {
            **cfg["printers"],
            r"\\YJF\HP LaserJet Professional P1108": {
                "label": "采购部 HP P1108 黑白机",
                "location": "采购部杨建芳工位",
                "aliases": ["采购部打印机", "P1108"],
            },
        },
        "fallback_printer": r"\\YJF\HP LaserJet Professional P1108",
    }
    r_reg_unc = mod.resolve_printer(cfg_reg_unc, requested_printer=r"\\YJF\HP LaserJet Professional P1108")
    assert r_reg_unc["ok"] is True
    assert r_reg_unc["printer"] == r"\\YJF\HP LaserJet Professional P1108"
    assert r_reg_unc["route_source"] == "explicit"
    r_reg_unc_fb = mod.resolve_printer(cfg_reg_unc)
    assert r_reg_unc_fb["ok"] is True
    assert r_reg_unc_fb["printer"] == r"\\YJF\HP LaserJet Professional P1108"
    assert r_reg_unc_fb["route_source"] == "config_fallback"

    # 2. by_contact_id requires EXACT channel-prefixed match (no stripping / cross-channel collision)
    r_cid_exact_raw = mod.resolve_printer(cfg, contact_id="076151525524150210", roles=("iqc",))
    assert r_cid_exact_raw["printer"] == "EPSON_QA_L3250"
    assert r_cid_exact_raw["route_source"] == "contact_default"

    r_cid_exact_prefixed = mod.resolve_printer(cfg, contact_id="dws:998877665544332211", roles=("qa",))
    assert r_cid_exact_prefixed["printer"] == "ZEBRA_IQC_LABEL"
    assert r_cid_exact_prefixed["route_source"] == "contact_default"

    r_cid_prefix_mismatch = mod.resolve_printer(cfg, contact_id="dws:076151525524150210", roles=("iqc",))
    assert r_cid_prefix_mismatch["route_source"] == "role_default"  # did NOT match unprefixed key

    r_cid_bare_no_match = mod.resolve_printer(cfg, contact_id="998877665544332211", roles=("qa",))
    assert r_cid_bare_no_match["route_source"] == "role_default"  # did NOT strip dws: prefix

    # 3. by_role picks first matching role in order
    r_role = mod.resolve_printer(cfg, contact_id="dws:unknown_user", roles=("sales", "IQC", "qa"))
    assert r_role["printer"] == "ZEBRA_IQC_LABEL"
    assert r_role["route_source"] == "role_default"
    assert r_role["matched_rule"] == "by_role:iqc"

    # 4. fallback_printer when neither contact nor role matches
    r_fb = mod.resolve_printer(cfg, contact_id="dws:unknown", roles=("finance",), system_default="SYS_PRN")
    assert r_fb["printer"] == "HPC01803AAD1FF"
    assert r_fb["route_source"] == "config_fallback"

    # 5. system_default when config has no fallback_printer
    cfg_no_fb = {**cfg, "fallback_printer": ""}
    r_sys = mod.resolve_printer(cfg_no_fb, contact_id="dws:unknown", roles=(), system_default="EPSON_QA_L3250")
    assert r_sys["printer"] == "EPSON_QA_L3250"
    assert r_sys["route_source"] == "system_default"
    assert r_sys["label"] == "品管部爱普生彩喷"

    # 6. Unresolved when nothing matches -> ok: False
    r_none = mod.resolve_printer(cfg_no_fb, available_printers=["HPC01803AAD1FF"])
    assert r_none["ok"] is False
    assert r_none["error"] == "PRINTER_UNRESOLVED"
    assert r_none["printer"] == ""
    assert r_none["route_source"] == "unresolved"
    assert r_none["is_available"] is False


def test_format_print_receipt_enriches_without_mutating_input() -> None:
    cfg = _sample_config()
    route_info = mod.resolve_printer(
        cfg,
        contact_id="076151525524150210",
        available_printers=["EPSON_QA_L3250"],
    )
    raw = {
        "ok": True,
        "job_id": "JOB-20261211-01",
        "file": r"D:\work\reports\NG20260904.pdf",
        "copies": 2,
        "printer": "EPSON_QA_L3250",
    }
    raw_snapshot = dict(raw)

    enriched = mod.format_print_receipt(raw, route_info)
    assert raw == raw_snapshot  # original dict untouched
    assert enriched["resolved_printer"] == "EPSON_QA_L3250"
    assert enriched["printer_label"] == "品管部爱普生彩喷"
    assert enriched["printer_location"] == "三楼品管办公室"
    assert enriched["route_source"] == "contact_default"
    assert "品管部爱普生彩喷" in enriched["human_summary"]
    assert "三楼品管办公室" in enriched["human_summary"]
    assert "EPSON_QA_L3250" in enriched["human_summary"]
    assert "JOB-20261211-01" in enriched["human_summary"]
    # POSIX must strip Windows backslash prefix so host path never leaks
    assert "NG20260904.pdf" in enriched["human_summary"]
    assert "D:\\work" not in enriched["human_summary"]

    # Positive check: anything other than ok is True renders as failure
    for bad_receipt in (
        {"ok": False, "error": "Spooler offline", "file": "label.pdf"},
        {},
        {"ok": None, "file": "label.pdf"},
        {"ok": "true", "file": "label.pdf"},
        {"ok": 1, "file": "label.pdf"},
    ):
        failed = mod.format_print_receipt(bad_receipt, route_info)
        assert "打印失败" in failed["human_summary"]
        assert "品管部爱普生彩喷" in failed["human_summary"]


def test_cli_resolve_and_format_receipt_stdin_stdout() -> None:
    req = {
        "requested_printer": "二楼黑白机",
        "available_printers": ["HPC01803AAD1FF"],
        "raw_receipt": {"ok": True, "job_id": 42, "file": "test.pdf", "copies": 1},
    }
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(mod.__file__).resolve()),
            "--resolve",
            "--config",
            str(EXAMPLE_CONFIG_PATH),
        ],
        input=json.dumps(req, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["ok"] is True
    assert out["printer"] == "HPC01803AAD1FF"
    assert out["route_source"] == "explicit_alias"
    assert out["is_available"] is True
    assert out["receipt_notice"] == "已路由至：【办公室 HP 黑白机】（二楼办公区，系统名：HPC01803AAD1FF）"
    assert out["receipt"]["resolved_printer"] == "HPC01803AAD1FF"
    assert "办公室 HP 黑白机" in out["receipt"]["human_summary"]


def test_cli_env_var_pulsar_preferred_with_nuvo_fallback(tmp_path: Path) -> None:
    cfg_pulsar = tmp_path / "pulsar-routing.json"
    cfg_nuvo = tmp_path / "nuvo-routing.json"
    cfg_pulsar.write_text(
        json.dumps(
            {
                "printers": {"PULSAR_PRN": {"label": "Pulsar 默认机", "location": "A区"}},
                "fallback_printer": "PULSAR_PRN",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cfg_nuvo.write_text(
        json.dumps(
            {
                "printers": {"NUVO_PRN": {"label": "NuVo 兼容机", "location": "B区"}},
                "fallback_printer": "NUVO_PRN",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def _run_with_env(extra_env: dict[str, str]) -> dict[str, object]:
        import os

        env = dict(os.environ)
        env.pop("PULSAR_PRINTER_ROUTING_CONFIG", None)
        env.pop("NUVO_PRINTER_ROUTING_CONFIG", None)
        env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, str(Path(mod.__file__).resolve()), "--resolve"],
            input=json.dumps({}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=True,
        )
        return json.loads(proc.stdout)

    # 1. PULSAR_PRINTER_ROUTING_CONFIG works standalone
    out_pulsar = _run_with_env({"PULSAR_PRINTER_ROUTING_CONFIG": str(cfg_pulsar)})
    assert out_pulsar["ok"] is True
    assert out_pulsar["printer"] == "PULSAR_PRN"

    # 2. NUVO_PRINTER_ROUTING_CONFIG works as seamless fallback
    out_nuvo = _run_with_env({"NUVO_PRINTER_ROUTING_CONFIG": str(cfg_nuvo)})
    assert out_nuvo["ok"] is True
    assert out_nuvo["printer"] == "NUVO_PRN"

    # 3. PULSAR_PRINTER_ROUTING_CONFIG takes precedence when both are set
    out_both = _run_with_env(
        {
            "PULSAR_PRINTER_ROUTING_CONFIG": str(cfg_pulsar),
            "NUVO_PRINTER_ROUTING_CONFIG": str(cfg_nuvo),
        }
    )
    assert out_both["ok"] is True
    assert out_both["printer"] == "PULSAR_PRN"


def test_printer_allowed_contact_ids_whitelist_enforced_and_fail_closed(tmp_path: Path) -> None:
    cfg = _sample_config()
    cfg["printers"]["HPC01803AAD1FF"]["allowed_contact_ids"] = [
        "dws:176625000629264569",
        "dws:1635134918788739",
    ]

    # Allowed caller (exact channel-prefixed match ONLY)
    ok_exact = mod.resolve_printer(
        cfg,
        requested_printer="HPC01803AAD1FF",
        contact_id="dws:176625000629264569",
    )
    assert ok_exact["ok"] is True
    assert ok_exact["access_denied"] is False
    assert ok_exact["printer"] == "HPC01803AAD1FF"

    # Bare contact_id without channel prefix MUST be denied when whitelist uses channel prefix
    denied_bare = mod.resolve_printer(
        cfg,
        requested_printer="办公室HP",
        contact_id="1635134918788739",
    )
    assert denied_bare["ok"] is False
    assert denied_bare["error"] == "PRINTER_ACCESS_DENIED"

    # Disallowed caller via explicit name, alias, fallback, empty caller, and cross-channel collision
    for kwargs in (
        {"requested_printer": "HPC01803AAD1FF", "contact_id": "dws:0451084512747444"},
        {"requested_printer": "二楼黑白机", "contact_id": "dws:0451084512747444"},
        {"contact_id": "dws:0451084512747444"},  # hits fallback_printer -> HPC01803AAD1FF
        {"requested_printer": "HPC01803AAD1FF", "contact_id": ""},  # unknown caller denied
        {"requested_printer": "HPC01803AAD1FF", "contact_id": "wecom:176625000629264569"},  # cross-channel denied
    ):
        denied = mod.resolve_printer(cfg, **kwargs)
        assert denied["ok"] is False, f"Expected denial for {kwargs}"
        assert denied["error"] == "PRINTER_ACCESS_DENIED"
        assert denied["access_denied"] is True
        alt_names = [a["printer"] for a in denied["allowed_printers"]]
        assert "HPC01803AAD1FF" not in alt_names
        assert "EPSON_QA_L3250" in alt_names

    # Unrestricted printer remains usable by non-finance caller
    ok_other = mod.resolve_printer(
        cfg,
        requested_printer="EPSON_QA_L3250",
        contact_id="dws:0451084512747444",
    )
    assert ok_other["ok"] is True
    assert ok_other["access_denied"] is False

    # Empty list or malformed non-list ACL fails closed
    cfg_empty = _sample_config()
    cfg_empty["printers"]["HPC01803AAD1FF"]["allowed_contact_ids"] = []
    assert mod.resolve_printer(cfg_empty, requested_printer="HPC01803AAD1FF", contact_id="dws:176625000629264569")["ok"] is False

    cfg_bad = _sample_config()
    cfg_bad["printers"]["HPC01803AAD1FF"]["allowed_contact_ids"] = "dws:176625000629264569"
    assert mod.resolve_printer(cfg_bad, requested_printer="HPC01803AAD1FF", contact_id="dws:176625000629264569")["ok"] is False

    # CLI --resolve returns ok:false + PRINTER_ACCESS_DENIED with non-zero rc
    cfg_file = tmp_path / "routing.json"
    cfg_file.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve()), "--resolve", "--config", str(cfg_file)],
        input=json.dumps({"requested_printer": "HPC01803AAD1FF", "contact_id": "dws:0451084512747444"}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 1
    out = json.loads(proc.stdout)
    assert out["ok"] is False
    assert out["error"] == "PRINTER_ACCESS_DENIED"

    # CLI --resolve with missing config path errors explicitly (no silent {})
    import os

    clean_env = dict(os.environ)
    clean_env.pop("PULSAR_PRINTER_ROUTING_CONFIG", None)
    clean_env.pop("NUVO_PRINTER_ROUTING_CONFIG", None)
    proc_nocfg = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve()), "--resolve"],
        input=json.dumps({}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=clean_env,
        check=False,
    )
    assert proc_nocfg.returncode == 1
    nocfg_out = json.loads(proc_nocfg.stdout)
    assert nocfg_out["ok"] is False
    assert "config path is required" in nocfg_out["error"]

    # CLI --resolve with unresolved printer returns ok:false and rc=1
    empty_cfg_file = tmp_path / "empty-routing.json"
    empty_cfg_file.write_text(json.dumps({"printers": {}}, ensure_ascii=False), encoding="utf-8")
    proc_unres = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve()), "--resolve", "--config", str(empty_cfg_file)],
        input=json.dumps({}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc_unres.returncode == 1
    unres_out = json.loads(proc_unres.stdout)
    assert unres_out["ok"] is False
    assert unres_out["error"] == "PRINTER_UNRESOLVED"

