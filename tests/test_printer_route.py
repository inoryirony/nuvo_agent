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

    # 1c. Unlisted explicit printer passes through verbatim
    r_unlisted = mod.resolve_printer(cfg, requested_printer="AD_HOC_PRN", available_printers=["HPC01803AAD1FF"])
    assert r_unlisted["printer"] == "AD_HOC_PRN"
    assert r_unlisted["route_source"] == "explicit"
    assert r_unlisted["is_available"] is False
    assert "未检测到该打印机" in r_unlisted["receipt_notice"]

    # 2. by_contact_id accepts BOTH raw and prefixed ("dws:...") forms in either config or caller
    r_cid_prefixed_in = mod.resolve_printer(cfg, contact_id="dws:076151525524150210", roles=("iqc",))
    assert r_cid_prefixed_in["printer"] == "EPSON_QA_L3250"
    assert r_cid_prefixed_in["route_source"] == "contact_default"

    r_cid_raw_in = mod.resolve_printer(cfg, contact_id="998877665544332211", roles=("qa",))
    assert r_cid_raw_in["printer"] == "ZEBRA_IQC_LABEL"
    assert r_cid_raw_in["route_source"] == "contact_default"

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

    # 6. Unresolved when nothing matches
    r_none = mod.resolve_printer(cfg_no_fb, available_printers=["HPC01803AAD1FF"])
    assert r_none["printer"] == ""
    assert r_none["route_source"] == "unresolved"
    assert r_none["is_available"] is False


def test_format_print_receipt_enriches_without_mutating_input() -> None:
    cfg = _sample_config()
    route_info = mod.resolve_printer(
        cfg,
        contact_id="dws:076151525524150210",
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

    # Failure receipt clearly indicates failure reason + physical printer
    failed = mod.format_print_receipt(
        {"ok": False, "error": "Spooler offline", "file": "label.pdf"},
        route_info,
    )
    assert "打印失败" in failed["human_summary"]
    assert "Spooler offline" in failed["human_summary"]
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

    # Allowed caller (exact prefixed match & raw suffix match)
    ok_exact = mod.resolve_printer(
        cfg,
        requested_printer="HPC01803AAD1FF",
        contact_id="dws:176625000629264569",
    )
    assert ok_exact["ok"] is True
    assert ok_exact["access_denied"] is False
    assert ok_exact["printer"] == "HPC01803AAD1FF"

    ok_raw = mod.resolve_printer(
        cfg,
        requested_printer="办公室HP",
        contact_id="1635134918788739",
    )
    assert ok_raw["ok"] is True
    assert ok_raw["access_denied"] is False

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

    # CLI --resolve returns ok:false + PRINTER_ACCESS_DENIED with rc=0
    cfg_file = tmp_path / "routing.json"
    cfg_file.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve()), "--resolve", "--config", str(cfg_file)],
        input=json.dumps({"requested_printer": "HPC01803AAD1FF", "contact_id": "dws:0451084512747444"}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["ok"] is False
    assert out["error"] == "PRINTER_ACCESS_DENIED"

