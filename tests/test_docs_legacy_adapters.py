"""Unit tests for migrated docs legacy exec adapters (printer, lan_share, policy_query)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from adapters._two_phase import AdapterError
from adapters.docs import lan_share_adapter, policy_query_adapter, printer_service

# ---------------------------------------------------------------------------
# printer_service
# ---------------------------------------------------------------------------


def _write_printer_routing(path: Path, *, allow_ids: list[str] | None = None) -> Path:
    meta: dict[str, Any] = {
        "label": "品管部爱普生彩喷",
        "location": "三楼品管办公室",
        "department": "品管部",
        "aliases": ["QA彩喷"],
    }
    if allow_ids is not None:
        meta["allowed_contact_ids"] = allow_ids
    cfg = {
        "printers": {
            "EPSON_QA_L3250": meta,
            "HPC01803AAD1FF": {
                "label": "办公室 HP 黑白机",
                "location": "二楼办公区",
                "department": "综合办公",
                "aliases": ["二楼黑白机"],
            },
        },
        "by_contact_id": {
            "dws:qa_user_1": "EPSON_QA_L3250",
        },
        "by_role": {
            "qa": "EPSON_QA_L3250",
            "office": "HPC01803AAD1FF",
        },
        "fallback_printer": "HPC01803AAD1FF",
    }
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


def test_printer_describe_contract() -> None:
    desc = printer_service.describe_tools()
    tools = desc["tools"]
    assert [(t["name"], t["lock"]) for t in tools] == [
        ("printers", "print"),
        ("print_file", "print"),
        ("print_status", "print"),
    ]


def test_printer_path_containment_and_symlink_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    erp_exports = tmp_path / "erp" / "exports"
    erp_exports.mkdir(parents=True)
    erp_artifacts = tmp_path / "erp" / "artifacts"
    erp_artifacts.mkdir(parents=True)
    lane_dir = tmp_path / "lane"
    lane_artifacts = lane_dir / "artifacts"
    lane_artifacts.mkdir(parents=True)
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    global_artifacts = tmp_path / "global_artifacts"
    global_artifacts.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    fake_script = tmp_path / "print_job.ps1"
    fake_script.write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("DWS_PRINT_SCRIPT", str(fake_script))
    monkeypatch.setenv("DWS_PRINT_ALLOWED_DIRS", str(allowed))
    monkeypatch.setenv("DWS_ERP_EXPORT_DIR", str(erp_exports))
    monkeypatch.setenv("DWS_ARTIFACTS_DIR", str(global_artifacts))
    monkeypatch.delenv("PULSAR_PRINTER_ROUTING_CONFIG", raising=False)
    monkeypatch.delenv("NUVO_PRINTER_ROUTING_CONFIG", raising=False)
    monkeypatch.delenv("NUVO_PRINTER_ROUTE_CONFIG", raising=False)
    monkeypatch.setattr(printer_service, "DEFAULT_ROUTE_CONFIG", str(tmp_path / "absent-routing.json"))
    monkeypatch.setenv("NUVO_PRINTER_ROUTING_DISABLE", "1")

    caller = {"lane_dir": str(lane_dir), "inbox_dir": str(inbox_dir)}

    outside_pdf = outside / "secret.pdf"
    outside_pdf.write_bytes(b"%PDF-1.4")
    traversal_pdf = f"{allowed}/../outside/secret.pdf"

    symlink_pdf = allowed / "link.pdf"
    symlink_pdf.symlink_to(outside_pdf)

    inside_target = allowed / "real.pdf"
    inside_target.write_bytes(b"%PDF-1.4")
    symlink_inside = allowed / "link_inside.pdf"
    symlink_inside.symlink_to(inside_target)

    called = False

    def _never_run(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        nonlocal called
        called = True
        return 0, "{}", ""

    for bad_path in (
        str(outside_pdf),
        traversal_pdf,
        str(symlink_pdf),
        str(symlink_inside),
        "relative.pdf",
        f"{allowed}/bad\x00.pdf",
    ):
        res = printer_service.handle_print_file({"path": bad_path}, caller, ps_runner=_never_run)
        assert res["ok"] is False, f"Expected block for {bad_path!r}"
        assert res["error"] == "path_not_allowed"
    assert called is False

    # Non-owner caller is strictly isolated to lane_dir/{artifacts,inbox,exports,tmp}
    ok_runner = lambda cmd, env, timeout_s: (  # noqa: E731
        0,
        json.dumps({"ok": True, "action": "print", "job_id": 7, "copies": 1, "file": "ok.pdf"}),
        "",
    )
    lane_pdf = lane_artifacts / "doc.pdf"
    lane_pdf.write_bytes(b"%PDF-1.4")
    res_lane = printer_service.handle_print_file({"path": str(lane_pdf)}, caller, ps_runner=ok_runner)
    assert res_lane["ok"] is True, f"Expected allow under lane_artifacts: {res_lane}"
    for global_root in (allowed, erp_exports, erp_artifacts, inbox_dir, global_artifacts):
        pdf = global_root / "doc.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        res_block = printer_service.handle_print_file({"path": str(pdf)}, caller, ps_runner=_never_run)
        assert res_block["ok"] is False and res_block["error"] == "path_not_allowed", (
            f"Expected non-owner block under {global_root}: {res_block}"
        )

    # Owner caller accepts every declared allowed root
    owner_caller = {**caller, "principal": "owner"}
    for root in (allowed, erp_exports, erp_artifacts, lane_artifacts, inbox_dir, global_artifacts):
        pdf = root / "doc.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        res = printer_service.handle_print_file({"path": str(pdf)}, owner_caller, ps_runner=ok_runner)
        assert res["ok"] is True, f"Expected allow under {root}: {res}"

    # Symlinked intermediate dir beneath an alias to allowed root MUST still be blocked
    real_sub = allowed / "real_sub"
    real_sub.mkdir()
    real_sub_pdf = real_sub / "inner.pdf"
    real_sub_pdf.write_bytes(b"%PDF-1.4")
    sub_link = allowed / "sub_link"
    sub_link.symlink_to(real_sub)
    alias_root = tmp_path / "alias_root"
    alias_root.symlink_to(allowed)
    for bad_dir_link in (sub_link / "inner.pdf", alias_root / "sub_link" / "inner.pdf", alias_root / "real_sub" / "inner.pdf"):
        res_sym = printer_service.handle_print_file({"path": str(bad_dir_link)}, caller, ps_runner=_never_run)
        assert res_sym["ok"] is False, f"Expected symlink dir block for {bad_dir_link}"
        assert res_sym["error"] == "path_not_allowed"

    # Missing default routing config fails closed unless NUVO_PRINTER_ROUTING_DISABLE=1
    monkeypatch.delenv("NUVO_PRINTER_ROUTING_DISABLE", raising=False)
    res_no_cfg = printer_service.handle_print_file({"path": str(lane_pdf)}, caller, ps_runner=_never_run)
    assert res_no_cfg["ok"] is False
    assert res_no_cfg["error"] == "ROUTING_CONFIG_MISSING"


def test_printer_routing_acl_sumatra_env_and_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "pdfs"
    allowed.mkdir()
    lane_exports = tmp_path / "lane" / "exports"
    lane_exports.mkdir(parents=True)
    pdf = lane_exports / "voucher.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    script = tmp_path / "print_job.ps1"
    script.write_text("# stub", encoding="utf-8")
    route_cfg = _write_printer_routing(
        tmp_path / "printer-routing.json",
        allow_ids=["dws:qa_user_1"],
    )

    monkeypatch.setenv("DWS_PRINT_SCRIPT", str(script))
    monkeypatch.setenv("DWS_PRINT_ALLOWED_DIRS", str(allowed))
    monkeypatch.setenv("NUVO_PRINTER_ROUTE_CONFIG", str(route_cfg))
    monkeypatch.setenv("DWS_PRINT_SUMATRA_EXE", r"D:\bin\SumatraPDF.exe")

    seen: dict[str, Any] = {}

    def _runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        seen["cmd"] = cmd
        seen["sumatra"] = env.get("DWS_PRINT_SUMATRA_EXE")
        return (
            0,
            json.dumps(
                {
                    "ok": True,
                    "action": "print",
                    "job_id": 12,
                    "copies": 2,
                    "printer": "EPSON_QA_L3250",
                    "file": str(pdf),
                }
            ),
            "",
        )

    # Role-based auto-route for allowed caller
    res = printer_service.handle_print_file(
        {"path": str(pdf), "copies": 2, "print_settings": "duplex"},
        {"contact_id": "qa_user_1", "channel": "dws", "roles": ["qa"], "lane_dir": str(tmp_path / "lane")},
        ps_runner=_runner,
    )
    assert res["ok"] is True
    assert res["resolved_printer"] == "EPSON_QA_L3250"
    assert res["printer_label"] == "品管部爱普生彩喷"
    assert res["route_source"] == "contact_default"
    assert "三楼品管办公室" in res["human_summary"]
    assert seen["sumatra"] == r"D:\bin\SumatraPDF.exe"
    assert "-Printer" in seen["cmd"] and "EPSON_QA_L3250" in seen["cmd"]
    assert "-Copies" in seen["cmd"] and "2" in seen["cmd"]
    assert "-PrintSettings" in seen["cmd"] and "duplex" in seen["cmd"]

    # Unauthorized caller blocked fail-closed by printer ACL
    denied = printer_service.handle_print_file(
        {"path": str(pdf), "printer": "QA彩喷"},
        {"contact_id": "dws:other_user", "lane_dir": str(tmp_path / "lane")},
        ps_runner=_runner,
    )
    assert denied["ok"] is False
    assert denied["error"] == "PRINTER_ACCESS_DENIED"

    # Explicit route config missing -> fail closed (no bypass)
    monkeypatch.setenv("PULSAR_PRINTER_ROUTING_CONFIG", str(tmp_path / "missing.json"))
    fail_closed = printer_service.handle_print_file(
        {"path": str(pdf), "printer": "HPC01803AAD1FF"},
        {"contact_id": "dws:qa_user_1", "lane_dir": str(tmp_path / "lane")},
        ps_runner=_runner,
    )
    assert fail_closed["ok"] is False
    assert fail_closed["error"] == "PRINTER_ROUTE_CHECK_FAILED"

    # Restore valid route config and check arg validation, safe env, post_route warnings, and print_status ACL
    monkeypatch.delenv("PULSAR_PRINTER_ROUTING_CONFIG", raising=False)
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-pass")
    for bad_arg_pair in (
        {"printer": "-evil"},
        {"printer": "ok\x00bad"},
        {"printer": "ok\nbad"},
        {"print_settings": "-fit"},
        {"print_settings": "duplex\x07"},
    ):
        with pytest.raises(AdapterError) as exc_arg:
            printer_service.handle_print_file(
                {"path": str(pdf), **bad_arg_pair},
                {"contact_id": "dws:qa_user_1", "lane_dir": str(tmp_path / "lane")},
                ps_runner=_runner,
            )
        assert exc_arg.value.code == "INVALID_REQUEST"

    env_seen: dict[str, str] = {}

    def _mismatch_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        env_seen.update(env)
        return (
            0,
            json.dumps({"ok": True, "action": "print", "job_id": 99, "printer": "OTHER_PRINTER"}),
            "",
        )

    res_mismatch = printer_service.handle_print_file(
        {"path": str(pdf)},
        {"contact_id": "dws:qa_user_1", "lane_dir": str(tmp_path / "lane")},
        ps_runner=_mismatch_runner,
    )
    assert "UNRELATED_SECRET" not in env_seen
    assert env_seen.get("DWS_PRINT_SUMATRA_EXE") == r"D:\bin\SumatraPDF.exe"
    assert res_mismatch["printer_mismatch"] is True
    assert "不一致" in res_mismatch["route_warning"]

    # handle_print_status enforces printer ACL and rejects bad printer args
    status_denied = printer_service.handle_print_status(
        {"printer": "QA彩喷"},
        {"contact_id": "dws:other_user"},
        ps_runner=_runner,
    )
    assert status_denied["ok"] is False
    assert status_denied["error"] == "PRINTER_ACCESS_DENIED"
    status_ok = printer_service.handle_print_status(
        {"job_id": 12},
        {"contact_id": "dws:qa_user_1"},
        ps_runner=_runner,
    )
    assert status_ok["ok"] is True
    assert seen["cmd"][seen["cmd"].index("-Printer") + 1] == "EPSON_QA_L3250"
    with pytest.raises(AdapterError):
        printer_service.handle_print_status({"printer": "-bad"}, {"contact_id": "dws:qa_user_1"})

    # post_route exception emits route_warning instead of silent swallow
    cfg_no_default = tmp_path / "no_default_routing.json"
    cfg_no_default.write_text(json.dumps({"printers": {}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("NUVO_PRINTER_ROUTE_CONFIG", str(cfg_no_default))
    orig_resolve = printer_service.printer_route.resolve_printer
    calls = {"n": 0}

    def _flaky_resolve(*a: Any, **kw: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": True, "printer": "", "label": "", "location": "", "route_source": "system_default"}
        raise RuntimeError("boom-post-route")

    monkeypatch.setattr(printer_service.printer_route, "resolve_printer", _flaky_resolve)
    res_warn = printer_service.handle_print_file(
        {"path": str(pdf)},
        {"contact_id": "dws:qa_user_1", "lane_dir": str(tmp_path / "lane")},
        ps_runner=_mismatch_runner,
    )
    monkeypatch.setattr(printer_service.printer_route, "resolve_printer", orig_resolve)
    assert "post_route" in res_warn["route_warning"]


def test_printer_list_status_and_bad_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "print_job.ps1"
    script.write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("DWS_PRINT_SCRIPT", str(script))
    monkeypatch.delenv("PULSAR_PRINTER_ROUTING_CONFIG", raising=False)
    monkeypatch.delenv("NUVO_PRINTER_ROUTING_CONFIG", raising=False)
    monkeypatch.delenv("NUVO_PRINTER_ROUTE_CONFIG", raising=False)
    monkeypatch.setattr(printer_service, "DEFAULT_ROUTE_CONFIG", str(tmp_path / "absent-routing.json"))
    monkeypatch.setenv("NUVO_PRINTER_ROUTING_DISABLE", "1")

    def _list_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        assert cmd[cmd.index("-Action") + 1] == "list"
        return 0, "warning line\n" + json.dumps({"ok": True, "printers": []}), "stderr note"

    r_list = printer_service.handle_printers({}, {}, ps_runner=_list_runner)
    assert r_list["ok"] is True
    assert r_list["ps_stderr"] == "stderr note"

    def _status_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        assert cmd[cmd.index("-Action") + 1] == "status"
        assert cmd[cmd.index("-JobId") + 1] == "42"
        return 0, "not-json", ""

    r_status = printer_service.handle_print_status({"job_id": 42}, {}, ps_runner=_status_runner)
    assert r_status["ok"] is False
    assert r_status["error"] == "bad_json"

    def _empty_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        return 1, "", "boom"

    r_empty = printer_service.handle_printers({}, {}, ps_runner=_empty_runner)
    assert r_empty["ok"] is False
    assert r_empty["error"] == "no_output"


def test_half_a4_helpers_and_boundaries() -> None:
    assert printer_service._is_half_a4_landscape_mm(210.0, 140.0) is True
    assert printer_service._is_half_a4_landscape_mm(210.0, 148.0) is True
    assert printer_service._is_half_a4_landscape_mm(210.0, 297.0) is False
    assert printer_service._is_half_a4_landscape_mm(297.0, 210.0) is False
    assert printer_service._is_half_a4_landscape_mm(100.0, 70.0) is False
    assert printer_service._is_half_a4_landscape_mm(140.0, 210.0) is False

    assert printer_service._is_full_a4_landscape_mm(297.0, 210.0) is True
    assert printer_service._is_full_a4_landscape_mm(279.4, 215.9) is True  # Letter landscape
    assert printer_service._is_full_a4_landscape_mm(210.0, 140.0) is False
    assert printer_service._is_full_a4_landscape_mm(210.0, 297.0) is False
    assert printer_service._is_full_a4_landscape_mm(420.0, 297.0) is False  # A3 landscape

    assert printer_service._rewrite_print_settings_for_half_a4(None) == "portrait,noscale"
    assert printer_service._rewrite_print_settings_for_half_a4("fit") == "portrait,noscale"
    assert (
        printer_service._rewrite_print_settings_for_half_a4("monochrome,FIT,shrink,1-2")
        == "monochrome,1-2,portrait,noscale"
    )
    assert (
        printer_service._rewrite_print_settings_for_half_a4("noscale,portrait,duplex")
        == "noscale,portrait,duplex"
    )
    assert printer_service._rewrite_print_settings_for_a4_portrait("landscape,fit") == "portrait,noscale"
    assert (
        printer_service._rewrite_print_settings_for_a4_portrait("LANDSCAPE,monochrome,shrink,1-3")
        == "monochrome,1-3,portrait,noscale"
    )


def test_printer_normalizes_half_a4_with_fake_pymupdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    allowed = tmp_path / "pdfs"
    allowed.mkdir()
    pdf = allowed / "dzfp_invoice.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    script = tmp_path / "print_job.ps1"
    script.write_text("# stub", encoding="utf-8")
    route_cfg = _write_printer_routing(
        tmp_path / "printer-routing.json",
        allow_ids=["dws:qa_user_1"],
    )
    monkeypatch.setenv("DWS_PRINT_SCRIPT", str(script))
    monkeypatch.setenv("DWS_PRINT_ALLOWED_DIRS", str(allowed))
    monkeypatch.setenv("NUVO_PRINTER_ROUTE_CONFIG", str(route_cfg))

    pt_per_mm = 72.0 / 25.4
    state: dict[str, Any] = {"size_mm": (210.0, 140.0), "saved": [], "placements": [], "baked": []}

    class _FakeRect:
        def __init__(self, x0: float, y0: float, x1: float, y1: float) -> None:
            self.x0 = x0
            self.y0 = y0
            self.x1 = x1
            self.y1 = y1
            self.width = x1 - x0
            self.height = y1 - y0

    class _FakeDstPage:
        def __init__(self, width: float, height: float) -> None:
            self.rect = _FakeRect(0.0, 0.0, width, height)

        def show_pdf_page(
            self,
            rect: _FakeRect,
            src_doc: object,
            pno: int,
            *,
            keep_proportion: bool = True,
            rotate: int = 0,
        ) -> None:
            state["placements"].append(
                {
                    "pno": pno,
                    "dst_w_mm": self.rect.width / pt_per_mm,
                    "dst_h_mm": self.rect.height / pt_per_mm,
                    "x0_mm": rect.x0 / pt_per_mm,
                    "y0_mm": rect.y0 / pt_per_mm,
                    "x1_mm": rect.x1 / pt_per_mm,
                    "y1_mm": rect.y1 / pt_per_mm,
                    "keep_proportion": keep_proportion,
                    "rotate": rotate,
                }
            )

    class _FakeDoc:
        def __init__(self, path: str | None = None) -> None:
            self.path = path
            self.pages: list[Any] = []
            if path is not None:
                w_mm, h_mm = state["size_mm"]
                self.pages.append(types.SimpleNamespace(rect=_FakeRect(0.0, 0.0, w_mm * pt_per_mm, h_mm * pt_per_mm)))

        def __len__(self) -> int:
            return len(self.pages)

        def __getitem__(self, idx: int) -> Any:
            return self.pages[idx]

        def __enter__(self) -> _FakeDoc:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def new_page(self, *, width: float, height: float) -> _FakeDstPage:
            page = _FakeDstPage(width, height)
            self.pages.append(page)
            return page

        def bake(self, *, annots: bool = True, widgets: bool = True) -> None:
            state["baked"].append((annots, widgets))

        def save(self, out_path: str) -> None:
            Path(out_path).write_bytes(b"%PDF-1.4-norm")
            state["saved"].append(out_path)

    fake_pymupdf = types.SimpleNamespace(open=_FakeDoc, Rect=_FakeRect)
    monkeypatch.setattr(printer_service.importlib, "import_module", lambda name: fake_pymupdf)

    seen_calls: list[list[str]] = []

    def _capture_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        seen_calls.append(list(cmd))
        out_p = Path(cmd[cmd.index("-Path") + 1])
        assert out_p.exists()
        return 0, json.dumps({"ok": True, "action": "print", "job_id": 9, "copies": 1}), ""

    caller = {"contact_id": "dws:qa_user_1", "principal": "owner", "roles": ["erp_reader"]}
    res = printer_service.handle_print_file(
        {"path": str(pdf), "print_settings": "fit"},
        caller,
        ps_runner=_capture_runner,
    )
    assert res["ok"] is True
    assert res["layout_normalized"] == "half_a4_top_of_a4_portrait"
    assert res["original_size_mm"] == [210.0, 140.0]
    assert res["normalized_pages"] == [1]
    assert state["baked"] == [(True, True)]

    cmd = seen_calls[-1]
    norm_path = Path(cmd[cmd.index("-Path") + 1])
    assert norm_path.name == "dzfp_invoice_A4上半页.pdf"
    assert not norm_path.exists()  # cleaned up after runner returns
    assert cmd[cmd.index("-PrintSettings") + 1] == "portrait,noscale"
    place = state["placements"][0]
    assert abs(place["dst_w_mm"] - 210.0) < 0.2
    assert abs(place["dst_h_mm"] - 297.0) < 0.2
    assert abs(place["x0_mm"] - 6.0) < 0.2
    assert abs(place["y0_mm"] - 6.0) < 0.2
    assert place["y1_mm"] < 148.5

    # Full A4 landscape PDF pre-rotates 90 deg clockwise (-90) onto A4 portrait for 1:1 driver-safe output
    state["size_mm"] = (297.0, 210.0)
    state["baked"].clear()
    state["placements"].clear()
    res_rot = printer_service.handle_print_file(
        {"path": str(pdf), "print_settings": "landscape,fit"},
        caller,
        ps_runner=_capture_runner,
    )
    assert res_rot["ok"] is True
    assert res_rot["layout_normalized"] == "a4_landscape_rotated_to_a4_portrait"
    assert res_rot["original_size_mm"] == [297.0, 210.0]
    assert res_rot["normalized_pages"] == [1]
    assert state["baked"] == [(True, True)]
    cmd_rot = seen_calls[-1]
    rot_path = Path(cmd_rot[cmd_rot.index("-Path") + 1])
    assert rot_path.name == "dzfp_invoice_A4横向转竖排.pdf"
    assert not rot_path.exists()
    assert cmd_rot[cmd_rot.index("-PrintSettings") + 1] == "portrait,noscale"
    place_rot = state["placements"][0]
    assert abs(place_rot["dst_w_mm"] - 210.0) < 0.2
    assert abs(place_rot["dst_h_mm"] - 297.0) < 0.2
    assert place_rot["rotate"] == -90
    assert place_rot["keep_proportion"] is True

    # A4 portrait, explicit portrait on A4 landscape, and explicit landscape on half-A4 pass through unchanged
    for size_mm, settings in (
        ((210.0, 297.0), "fit"),
        ((297.0, 210.0), "portrait"),
        ((210.0, 140.0), "landscape,fit"),
    ):
        state["size_mm"] = size_mm
        res_pass = printer_service.handle_print_file(
            {"path": str(pdf), "print_settings": settings},
            caller,
            ps_runner=_capture_runner,
        )
        assert res_pass["ok"] is True
        assert "layout_normalized" not in res_pass
        cmd_pass = seen_calls[-1]
        assert Path(cmd_pass[cmd_pass.index("-Path") + 1]) == pdf
        assert cmd_pass[cmd_pass.index("-PrintSettings") + 1] == settings


def test_printer_normalizes_half_a4_real_pymupdf_roundtrip(tmp_path: Path) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    src = tmp_path / "dzfp_sample.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=595.28, height=396.85)
        page.draw_rect(pymupdf.Rect(10, 10, 585, 386), color=(0, 0, 0), width=2)
        page.insert_text((40, 80), "TEST INVOICE 2370.00", fontsize=24)
        # Simulate Chinese e-invoice SWStamp annotation (must survive bake + show_pdf_page)
        annot = page.add_circle_annot(pymupdf.Rect(255, 22, 340, 79))
        annot.set_colors(stroke=(0.8, 0.1, 0.1))
        annot.set_border(width=3)
        annot.update()
        doc.save(str(src))

    out_path, rewritten, meta, tmpdir = printer_service._maybe_normalize_half_a4_pdf(src, "fit")
    assert tmpdir is not None
    try:
        assert meta is not None
        assert meta["layout_normalized"] == "half_a4_top_of_a4_portrait"
        assert rewritten == "portrait,noscale"
        with pymupdf.open(str(out_path)) as out_doc:
            assert len(out_doc) == 1
            r = out_doc[0].rect
            assert abs(r.width - 595.28) < 0.5
            assert abs(r.height - 841.89) < 0.5
            pix = out_doc[0].get_pixmap(dpi=72)
            # Top half has drawn ink; bottom half (y >= 440 px) stays pure white
            samples = pix.samples
            stride = pix.stride
            n = pix.n
            top_dark = sum(
                1
                for y in range(20, 390, 4)
                for x in range(20, pix.width - 20, 4)
                if samples[y * stride + x * n] < 240
            )
            bot_dark = sum(
                1
                for y in range(440, pix.height - 10, 4)
                for x in range(20, pix.width - 20, 4)
                if samples[y * stride + x * n] < 240
            )
            assert top_dark > 0
            assert bot_dark == 0
            # Verify red annotation pixels survived baking inside the upper-center stamp zone
            red_stamp_px = sum(
                1
                for y in range(25, 110, 2)
                for x in range(245, 355, 2)
                if samples[y * stride + x * n] > 150 and samples[y * stride + x * n + 1] < 100
            )
            assert red_stamp_px > 0
    finally:
        tmpdir.cleanup()


def test_printer_rotates_full_a4_landscape_real_pymupdf_roundtrip(tmp_path: Path) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    src = tmp_path / "po_landscape.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=841.89, height=595.28)
        # Draw a solid black block near the top-left of the landscape page (x=40..120, y=30..90).
        # After 90 deg clockwise rotation onto 595.28 x 841.89 portrait, it must land near top-right.
        page.draw_rect(pymupdf.Rect(40, 30, 120, 90), color=(0, 0, 0), fill=(0, 0, 0))
        annot = page.add_circle_annot(pymupdf.Rect(680, 40, 740, 100))
        annot.set_colors(stroke=(0.8, 0.1, 0.1))
        annot.set_border(width=4)
        annot.update()
        doc.save(str(src))

    out_path, rewritten, meta, tmpdir = printer_service._maybe_normalize_half_a4_pdf(src, "landscape,fit")
    assert tmpdir is not None
    try:
        assert meta is not None
        assert meta["layout_normalized"] == "a4_landscape_rotated_to_a4_portrait"
        assert meta["normalized_pages"] == [1]
        assert rewritten == "portrait,noscale"
        assert out_path.name == "po_landscape_A4横向转竖排.pdf"
        with pymupdf.open(str(out_path)) as out_doc:
            assert len(out_doc) == 1
            r = out_doc[0].rect
            assert abs(r.width - 595.28) < 0.5
            assert abs(r.height - 841.89) < 0.5
            pix = out_doc[0].get_pixmap(dpi=72)
            samples = pix.samples
            stride = pix.stride
            n = pix.n
            # Top-right must contain the rotated black block (x=505..565, y=40..120)
            tr_dark = sum(
                1
                for y in range(40, 120, 4)
                for x in range(505, 565, 4)
                if samples[y * stride + x * n] < 100
            )
            # Top-left must remain blank white (proving clockwise, not CCW or unrotated)
            tl_dark = sum(
                1
                for y in range(40, 120, 4)
                for x in range(20, 120, 4)
                if samples[y * stride + x * n] < 200
            )
            # Red annotation at landscape top-right (680..740, 40..100) lands at portrait bottom-right (495..555, 680..740)
            br_red = sum(
                1
                for y in range(675, 745, 2)
                for x in range(490, 560, 2)
                if samples[y * stride + x * n] > 150 and samples[y * stride + x * n + 1] < 100
            )
            assert tr_dark > 50
            assert tl_dark == 0
            assert br_red > 0
    finally:
        tmpdir.cleanup()


# ---------------------------------------------------------------------------
# lan_share_adapter
# ---------------------------------------------------------------------------


def _write_lan_cfg(tmp_path: Path) -> tuple[Path, Path]:
    share_dir = tmp_path / "share_root"
    share_dir.mkdir()
    (share_dir / "bom.xlsx").write_bytes(b"xlsx")
    cfg = {
        "admins": ["admin_1"],
        "shares": {
            "finance": {
                "name": "财务共享",
                "path": str(share_dir),
                "enabled": True,
                "allow_in_group": False,
                "allow_users": {"u_alice": "Alice"},
                "dept_users": {"u_ro": "ReadOnly"},
                "no_export_users": {"u_ro": "ReadOnly"},
                "aliases": ["cw"],
            },
            "public_docs": {
                "name": "公共资料",
                "path": str(share_dir),
                "enabled": True,
                "allow_in_group": True,
                "allow_users": {"u_alice": "Alice"},
            },
        },
    }
    cfg_path = tmp_path / "lan-shares.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return cfg_path, share_dir


def test_lan_share_describe_acl_traversal_audit_and_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desc = lan_share_adapter.describe_tools()
    assert [(t["name"], t["lock"]) for t in desc["tools"]] == [("lan_share", "files")]

    cfg_path, share_dir = _write_lan_cfg(tmp_path)
    script = tmp_path / "lan_share.py"
    script.write_text("# stub", encoding="utf-8")
    audit_log = tmp_path / "audit.jsonl"

    monkeypatch.setenv("DWS_LAN_SHARE_CONFIG", str(cfg_path))
    monkeypatch.setenv("DWS_LAN_SHARE_SCRIPT", str(script))
    monkeypatch.setenv("LAN_SHARE_AUDIT_LOG", str(audit_log))

    # Missing caller identity -> refused
    r_nocaller = lan_share_adapter.handle_lan_share({"action": "shares"}, {})
    assert r_nocaller["ok"] is False
    assert r_nocaller["error_code"] == "CALLER_REQUIRED"

    # Unauthorized share -> denied
    r_denied = lan_share_adapter.handle_lan_share(
        {"action": "list", "share": "finance"},
        {"contact_id": "dws:u_stranger", "chat_type": "dm"},
    )
    assert r_denied["ok"] is False
    assert r_denied["error_code"] == "SHARE_ACCESS_DENIED"

    # Group chat blocked for allow_in_group=False share
    r_grp = lan_share_adapter.handle_lan_share(
        {"action": "list", "share": "finance"},
        {"contact_id": "dws:u_alice", "chat_type": "group"},
    )
    assert r_grp["ok"] is False
    assert r_grp["error_code"] == "SHARE_ACCESS_DENIED"

    # no_export_users blocked on export (dept_users user can still list)
    r_noexp = lan_share_adapter.handle_lan_share(
        {"action": "export", "share": "finance", "path": "bom.xlsx"},
        {"contact_id": "dws:u_ro", "chat_type": "dm"},
    )
    assert r_noexp["ok"] is False
    assert r_noexp["error_code"] == "SHARE_ACCESS_DENIED"

    # Admin action blocked in group chat and for non-admins
    assert (
        lan_share_adapter.handle_lan_share(
            {"action": "admin_list"},
            {"contact_id": "dws:admin_1", "chat_type": "group"},
        )["error_code"]
        == "SHARE_ACCESS_DENIED"
    )
    assert (
        lan_share_adapter.handle_lan_share(
            {"action": "grant", "share": "finance", "user_id": "u_new"},
            {"contact_id": "dws:u_alice", "chat_type": "dm"},
        )["error_code"]
        == "SHARE_ACCESS_DENIED"
    )

    # Path traversal, UNC, ADS, absolute, reserved name, and symlink escape all blocked
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")
    evil_link = share_dir / "evil_link.txt"
    evil_link.symlink_to(outside_file)

    for bad_rel in (
        "../outside.txt",
        r"\\server\share\a.txt",
        "/etc/passwd",
        r"C:\Windows\win.ini",
        "bom.xlsx:secret",
        "CON.txt",
        "evil_link.txt",
    ):
        r_bad = lan_share_adapter.handle_lan_share(
            {"action": "read", "share": "finance", "path": bad_rel},
            {"contact_id": "dws:u_alice", "chat_type": "dm"},
        )
        assert r_bad["ok"] is False, f"Expected path block for {bad_rel!r}"
        assert r_bad["error_code"] == "PATH_NOT_ALLOWED"

    # Valid grep passes --flag=value (safe for leading '-') and isolates subprocess env
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-leak")
    captured_cmds: list[list[str]] = []
    captured_envs: list[dict[str, str]] = []

    def _grep_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        captured_cmds.append(cmd)
        captured_envs.append(env)
        return 0, "hit -12V", ""

    r_grep = lan_share_adapter.handle_lan_share(
        {"action": "grep", "share": "cw", "query": "-12V"},
        {"contact_id": "dws:u_alice", "chat_type": "dm"},
        script_runner=_grep_runner,
    )
    assert r_grep["ok"] is True
    assert "--query=-12V" in captured_cmds[0]
    assert "UNRELATED_SECRET" not in captured_envs[0]

    # No bare user: prefix stripping, no cross-channel spoofing, channel mismatch, and NUL byte rejection
    assert (
        lan_share_adapter.handle_lan_share(
            {"action": "admin_list"},
            {"contact_id": "user:admin_1", "chat_type": "dm"},
            script_runner=_grep_runner,
        )["error_code"]
        == "SHARE_ACCESS_DENIED"
    )
    assert (
        lan_share_adapter.handle_lan_share(
            {"action": "list", "share": "finance"},
            {"contact_id": "wecom:u_alice", "chat_type": "dm"},
            script_runner=_grep_runner,
        )["error_code"]
        == "SHARE_ACCESS_DENIED"
    )
    assert (
        lan_share_adapter.handle_lan_share(
            {"action": "list", "share": "finance"},
            {"channel": "wecom", "contact_id": "dws:u_alice", "chat_type": "dm"},
            script_runner=_grep_runner,
        )["error_code"]
        == "CHANNEL_MISMATCH"
    )
    assert (
        lan_share_adapter.handle_lan_share(
            {"action": "grep", "share": "finance", "query": "abc\x00def"},
            {"contact_id": "dws:u_alice", "chat_type": "dm"},
            script_runner=_grep_runner,
        )["error_code"]
        == "INVALID_REQUEST"
    )

    # Export with deliver=True calls deliver_fn in DM and strips duplicate deliver_file hint on success
    exported_file = tmp_path / "exported_bom.xlsx"
    exported_file.write_bytes(b"xlsx")
    delivered_calls: list[tuple[str, dict[str, Any]]] = []

    def _export_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        return (
            0,
            f"已导出私聊原件（4 字节）（请调用 deliver_file 仅私发给当前对话人）：\nEXPORT_PATH: {exported_file}\n",
            "",
        )

    def _fake_deliver(fpath: str, caller: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        delivered_calls.append((fpath, kwargs))
        return {"mode": "pushed", "message": "已推送至私聊。"}

    r_exp = lan_share_adapter.handle_lan_share(
        {"action": "export", "share": "finance", "path": "bom.xlsx", "deliver": True},
        {"contact_id": "dws:u_alice", "chat_type": "dm"},
        script_runner=_export_runner,
        deliver_fn=_fake_deliver,
    )
    assert r_exp["ok"] is True
    assert r_exp["export_path"] == str(exported_file)
    assert r_exp["delivery"]["mode"] == "pushed"
    assert "请调用 deliver_file 仅私发给当前对话人" not in r_exp["text"]
    assert delivered_calls == [(str(exported_file), {"label": "exported_bom.xlsx", "target": "dm"})]

    # When delivery fails, keep hint intact
    r_exp_fail = lan_share_adapter.handle_lan_share(
        {"action": "export", "share": "finance", "path": "bom.xlsx", "deliver": True},
        {"contact_id": "dws:u_alice", "chat_type": "dm"},
        script_runner=_export_runner,
        deliver_fn=lambda f, c, **kw: {"mode": "failed", "message": "推送失败。"},
    )
    assert "请调用 deliver_file 仅私发给当前对话人" in r_exp_fail["text"]

    # Audit log contains both denied and successful entries
    lines = [json.loads(line) for line in audit_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(entry["error_code"] == "SHARE_ACCESS_DENIED" for entry in lines)
    assert any(entry["error_code"] == "PATH_NOT_ALLOWED" for entry in lines)
    assert any(entry["action"] == "export" and entry.get("deliver_mode") == "pushed" for entry in lines)


def test_lan_share_missing_config_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DWS_LAN_SHARE_CONFIG", str(tmp_path / "absent.json"))
    res = lan_share_adapter.handle_lan_share(
        {"action": "shares"},
        {"contact_id": "dws:u_alice", "chat_type": "dm"},
    )
    assert res["ok"] is False
    assert res["error_code"] == "CONFIG_LOAD_FAILED"


# ---------------------------------------------------------------------------
# policy_query_adapter
# ---------------------------------------------------------------------------


def test_policy_query_adapter_contract_and_clamping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desc = policy_query_adapter.describe_tools()
    assert [(t["name"], t["lock"]) for t in desc["tools"]] == [("policy_query", "knowledge")]

    # Missing script fails closed
    monkeypatch.setenv("DWS_POLICY_SCRIPT", str(tmp_path / "missing_policy.py"))
    missing = policy_query_adapter.handle_policy_query({"action": "list"}, {})
    assert missing["ok"] is False
    assert missing["error_code"] == "SCRIPT_MISSING"
    assert "制度库未配置" in missing["text"]

    # Valid script invocation + limit clamping + invalid action + timeout
    fake_script = tmp_path / "policy_query.py"
    fake_script.write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("DWS_POLICY_SCRIPT", str(fake_script))

    bad_act = policy_query_adapter.handle_policy_query({"action": "drop_db"}, {})
    assert bad_act["ok"] is False
    assert bad_act["error_code"] == "INVALID_ACTION"

    monkeypatch.setenv("UNRELATED_SECRET", "must-not-leak")
    seen: list[tuple[list[str], dict[str, str]]] = []

    def _runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        seen.append((cmd, env))
        return 0, "命中 1 条", ""

    r_hi = policy_query_adapter.handle_policy_query(
        {"action": "search", "q": "宿舍 罚款", "limit": 99},
        {},
        script_runner=_runner,
    )
    assert r_hi["ok"] is True
    assert r_hi["text"] == "命中 1 条"
    assert seen[0][0][-3:] == ["宿舍 罚款", "--limit", "20"]
    assert seen[0][1].get("PYTHONIOENCODING") == "utf-8"
    assert "UNRELATED_SECRET" not in seen[0][1]

    for bad_q in ("-h", "--limit", "foo\x00bar"):
        r_bad_q = policy_query_adapter.handle_policy_query({"action": "search", "q": bad_q}, {}, script_runner=_runner)
        assert r_bad_q["ok"] is False
        assert r_bad_q["error_code"] == "INVALID_QUERY"
    assert policy_query_adapter.handle_policy_query({"action": "search\x00x"}, {}, script_runner=_runner)["error_code"] == "INVALID_ACTION"

    r_lo = policy_query_adapter.handle_policy_query(
        {"action": "search", "q": "公章", "limit": 0},
        {},
        script_runner=_runner,
    )
    assert r_lo["ok"] is True
    assert seen[1][0][-2:] == ["--limit", "1"]

    with pytest.raises(AdapterError) as exc_lim:
        policy_query_adapter.handle_policy_query({"action": "search", "limit": True}, {})
    assert exc_lim.value.code == "INVALID_REQUEST"

    def _timeout_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        raise subprocess.TimeoutExpired(cmd, timeout_s)

    r_to = policy_query_adapter.handle_policy_query({"action": "list"}, {}, script_runner=_timeout_runner)
    assert r_to["ok"] is False
    assert r_to["error_code"] == "TIMEOUT"

    assert os.path.basename(str(policy_query_adapter.DEFAULT_POLICY_SCRIPT)) == "policy_query.py"


def test_p1_round2_policy_data_lan_share_unknown_chat_and_printer_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P1-A: DWS_POLICY_DATA passes through safe subprocess env
    fake_policy = tmp_path / "policy_query.py"
    fake_policy.write_text("# stub", encoding="utf-8")
    policy_data_dir = tmp_path / "policy_data"
    monkeypatch.setenv("DWS_POLICY_SCRIPT", str(fake_policy))
    monkeypatch.setenv("DWS_POLICY_DATA", str(policy_data_dir))
    monkeypatch.setenv("ICKEY_APPKEY", "must-not-leak")
    captured_policy_env: dict[str, str] = {}

    def _policy_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        captured_policy_env.update(env)
        return 0, "ok", ""

    r_pol = policy_query_adapter.handle_policy_query({"action": "list"}, {}, script_runner=_policy_runner)
    assert r_pol["ok"] is True
    assert captured_policy_env.get("DWS_POLICY_DATA") == str(policy_data_dir)
    assert "ICKEY_APPKEY" not in captured_policy_env

    # P1-B: lan_share treats unknown/missing chat_type as non-DM (fail-closed)
    ls_cfg = tmp_path / "lan-shares.json"
    ls_cfg.write_text(
        json.dumps(
            {
                "admins": ["dws:adm_1"],
                "shares": {
                    "fin": {
                        "name": "财务",
                        "path": r"\\srv\fin",
                        "allow_users": ["dws:adm_1"],
                        "allow_in_group": False,
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ls_script = tmp_path / "lan_share.py"
    ls_script.write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("DWS_LAN_SHARE_CONFIG", str(ls_cfg))
    monkeypatch.setenv("DWS_LAN_SHARE_SCRIPT", str(ls_script))

    for bad_chat_type in (None, "", "topic", "channel"):
        for act in ("admin_list", "export", "list"):
            r_ls = lan_share_adapter.handle_lan_share(
                {"action": act, "share": "fin"},
                {"channel": "dws", "contact_id": "adm_1", "chat_type": bad_chat_type},
            )
            assert r_ls["ok"] is False, f"expected non-DM block for act={act} chat_type={bad_chat_type!r}: {r_ls}"
            assert r_ls["error_code"] == "SHARE_ACCESS_DENIED"

    # P2-2: share fallback delivery strips duplicate deliver_file hint too
    r_share = lan_share_adapter.handle_lan_share(
        {"action": "export", "share": "fin", "path": "a.xlsx", "deliver": True},
        {"channel": "dws", "contact_id": "adm_1", "chat_type": "dm"},
        script_runner=lambda cmd, env, t: (
            0,
            f"EXPORT_PATH: {tmp_path}/a.xlsx\n（请调用 deliver_file 仅私发给当前对话人）",
            "",
        ),
        deliver_fn=lambda p, c, label, target: {"mode": "share", "message": "已转存共享盘"},
    )
    assert r_share["ok"] is True
    assert "deliver_file" not in r_share["text"]
    assert "已转存共享盘" in r_share["text"]

    # P1-C: printer_service rejects conflicting channel prefix and normalizes dingtalk -> dws
    route_cfg = _write_printer_routing(tmp_path / "printer-routing-p1c.json", allow_ids=["dws:qa_user_1"])
    monkeypatch.setenv("NUVO_PRINTER_ROUTE_CONFIG", str(route_cfg))
    assert (
        printer_service._extract_contact_id({"channel": "dingtalk", "contact_id": "qa_user_1"})
        == "dws:qa_user_1"
    )
    with pytest.raises(AdapterError) as exc_ch:
        printer_service._extract_contact_id({"channel": "wecom", "contact_id": "dws:qa_user_1"})
    assert exc_ch.value.code == "CHANNEL_MISMATCH"


def test_printer_caller_lane_inbox_containment_and_symlink_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane_dir = tmp_path / "lanes" / "dm" / "user_a"
    lane_inbox_msg = lane_dir / "inbox" / "msg1"
    lane_artifacts = lane_dir / "artifacts"
    lane_sessions = lane_dir / "sessions"
    other_inbox = tmp_path / "lanes" / "dm" / "user_b" / "inbox" / "msg1"
    outside = tmp_path / "outside"
    for d in (lane_inbox_msg, lane_artifacts, lane_sessions, other_inbox, outside):
        d.mkdir(parents=True)

    fake_script = tmp_path / "print_job.ps1"
    fake_script.write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("DWS_PRINT_SCRIPT", str(fake_script))
    monkeypatch.delenv("DWS_PRINT_ALLOWED_DIRS", raising=False)
    monkeypatch.delenv("DWS_ERP_EXPORT_DIR", raising=False)
    monkeypatch.delenv("DWS_ARTIFACTS_DIR", raising=False)
    monkeypatch.setenv("NUVO_PRINTER_ROUTING_DISABLE", "1")

    inbox_pdf = lane_inbox_msg / "staged.pdf"
    inbox_pdf.write_bytes(b"%PDF-1.4")
    artifact_pdf = lane_artifacts / "out.pdf"
    artifact_pdf.write_bytes(b"%PDF-1.4")
    session_pdf = lane_sessions / "secret.pdf"
    session_pdf.write_bytes(b"%PDF-1.4")
    sibling_pdf = other_inbox / "other.pdf"
    sibling_pdf.write_bytes(b"%PDF-1.4")
    outside_pdf = outside / "outside.pdf"
    outside_pdf.write_bytes(b"%PDF-1.4")

    escape_link = lane_inbox_msg / "escape.pdf"
    escape_link.symlink_to(outside_pdf)

    caller = {"lane_dir": str(lane_dir), "inbox_dir": ""}
    ok_runner = lambda cmd, env, timeout_s: (  # noqa: E731
        0,
        json.dumps({"ok": True, "action": "print", "job_id": 11, "copies": 1, "file": "ok.pdf"}),
        "",
    )
    never_run = lambda cmd, env, timeout_s: pytest.fail("ps_runner must not execute")  # noqa: E731

    assert printer_service.handle_print_file({"path": str(inbox_pdf)}, caller, ps_runner=ok_runner)["ok"] is True
    assert printer_service.handle_print_file({"path": str(artifact_pdf)}, caller, ps_runner=ok_runner)["ok"] is True

    for bad in (
        str(session_pdf),
        str(sibling_pdf),
        str(outside_pdf),
        f"{lane_inbox_msg}/../../sessions/secret.pdf",
        f"{lane_inbox_msg}/../../../user_b/inbox/msg1/other.pdf",
        str(escape_link),
    ):
        res = printer_service.handle_print_file({"path": bad}, caller, ps_runner=never_run)
        assert res["ok"] is False, f"Expected block for {bad!r}"
        assert res["error"] == "path_not_allowed"

    # Symlinked <lane_dir>/inbox MUST NOT expose target dir directly or via the symlink
    sym_lane = tmp_path / "lanes" / "dm" / "user_sym"
    sym_lane.mkdir(parents=True)
    (sym_lane / "inbox").symlink_to(outside)
    sym_caller = {"lane_dir": str(sym_lane), "inbox_dir": ""}
    for bad in (str(sym_lane / "inbox" / "outside.pdf"), str(outside_pdf)):
        res = printer_service.handle_print_file({"path": bad}, sym_caller, ps_runner=never_run)
        assert res["ok"] is False
        assert res["error"] == "path_not_allowed"


def test_printers_redacts_host_paths_for_non_owner() -> None:
    raw_list_payload = {
        "ok": True,
        "action": "list",
        "sumatra_exe": r"C:\Users\admin\AppData\Local\SumatraPDF\SumatraPDF.exe",
        "hkcu_connections": [r"\\192.168.1.99\HP-LaserJet"],
        "printers": [
            {
                "name": "前台打印机",
                "default": True,
                "sumatra_exe": r"C:\Tools\SumatraPDF.exe",
                "hkcu_connections": [r"\\host\share"],
            }
        ],
    }
    fake_runner = lambda cmd, env, timeout_s: (0, json.dumps(raw_list_payload), "")  # noqa: E731

    non_owner_res = printer_service.handle_printers(
        {},
        {"principal": "dws:100001", "speaker_role": "employee"},
        ps_runner=fake_runner,
    )
    assert non_owner_res["ok"] is True
    assert "sumatra_exe" not in non_owner_res
    assert "hkcu_connections" not in non_owner_res
    assert non_owner_res["printers"] == [{"name": "前台打印机", "default": True}]

    owner_res = printer_service.handle_printers(
        {},
        {"principal": "owner", "speaker_role": "owner"},
        ps_runner=fake_runner,
    )
    assert owner_res["ok"] is True
    assert owner_res["sumatra_exe"] == raw_list_payload["sumatra_exe"]
    assert owner_res["hkcu_connections"] == raw_list_payload["hkcu_connections"]


def test_print_file_and_status_redact_host_paths_for_non_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane = tmp_path / "lane_u"
    artifacts = lane / "artifacts"
    artifacts.mkdir(parents=True)
    pdf = artifacts / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

    fake_script = tmp_path / "print_job.ps1"
    fake_script.write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("DWS_PRINT_SCRIPT", str(fake_script))
    route_cfg = _write_printer_routing(tmp_path / "printer-routing.json")
    monkeypatch.setenv("NUVO_PRINTER_ROUTING_CONFIG", str(route_cfg))
    monkeypatch.delenv("NUVO_PRINTER_ROUTING_DISABLE", raising=False)

    sensitive_payload = {
        "ok": True,
        "printer": "HPC01803AAD1FF",
        "job_id": 42,
        "command": r"C:\Tools\SumatraPDF.exe -print-to HPC01803AAD1FF D:\secret\doc.pdf",
        "searched": [r"C:\Tools\SumatraPDF.exe"],
        "DWS_PRINT_SCRIPT": r"D:\work\nuvo_agent\services\printing\print_job.ps1",
        "hkcu_connections": [r"\\192.168.1.99\HPC01803AAD1FF"],
        "sumatra_exe": r"C:\Tools\SumatraPDF.exe",
    }
    fake_runner = lambda cmd, env, timeout_s: (0, json.dumps(sensitive_payload), "")  # noqa: E731

    non_owner = {
        "principal": "dws:100001",
        "channel": "dws",
        "contact_id": "dws:100001",
        "speaker_role": "employee",
        "lane_dir": str(lane),
    }
    owner = {
        "principal": "owner",
        "channel": "dws",
        "contact_id": "dws:owner_1",
        "speaker_role": "owner",
        "lane_dir": str(lane),
    }

    pf_non_owner = printer_service.handle_print_file({"path": str(pdf)}, non_owner, ps_runner=fake_runner)
    ps_non_owner = printer_service.handle_print_status({"job_id": 42}, non_owner, ps_runner=fake_runner)
    for res in (pf_non_owner, ps_non_owner):
        assert res["ok"] is True
        for forbidden_key in ("command", "searched", "DWS_PRINT_SCRIPT", "hkcu_connections", "sumatra_exe"):
            assert forbidden_key not in res, f"{forbidden_key} leaked to non-owner"

    pf_owner = printer_service.handle_print_file({"path": str(pdf)}, owner, ps_runner=fake_runner)
    ps_owner = printer_service.handle_print_status({"job_id": 42}, owner, ps_runner=fake_runner)
    for res in (pf_owner, ps_owner):
        assert res["ok"] is True
        assert res["command"] == sensitive_payload["command"]
        assert res["searched"] == sensitive_payload["searched"]
        assert res["sumatra_exe"] == sensitive_payload["sumatra_exe"]

