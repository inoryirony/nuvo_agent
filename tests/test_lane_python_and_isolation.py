from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from adapters._two_phase import AdapterError
from adapters.docs import oa_voucher, printer_service
from adapters.erp import erp_query
from adapters.files import deliver_file_service
from adapters.hardware import ickey_adapter
from adapters.office import doc_translate, office_service
from adapters.qms import qms_query_adapter, qms_tracking_write
from adapters.sandbox import lane_python_service


def _non_owner_caller(lane_dir: Path) -> dict[str, Any]:
    return {
        "channel": "dws",
        "contact_id": "dws:u_alice",
        "principal": "staff",
        "speaker_role": "staff",
        "chat_type": "dm",
        "lane_dir": str(lane_dir),
    }


def _owner_caller(lane_dir: Path | None = None) -> dict[str, Any]:
    caller: dict[str, Any] = {
        "channel": "dws",
        "contact_id": "dws:u_owner",
        "principal": "owner",
        "speaker_role": "owner",
        "chat_type": "dm",
    }
    if lane_dir is not None:
        caller["lane_dir"] = str(lane_dir)
    return caller


# ---------------------------------------------------------------------------
# 1. lane_python sandbox execution & isolation
# ---------------------------------------------------------------------------


def test_lane_python_writes_export_and_reports_created_files(tmp_path: Path) -> None:
    lane = tmp_path / "lane_a"
    lane.mkdir()
    res = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": _non_owner_caller(lane),
            "arguments": {
                "code": (
                    "import os\n"
                    "out = os.path.join(os.environ['LANE_EXPORTS'], 'out.txt')\n"
                    "with open(out, 'w', encoding='utf-8') as f:\n"
                    "    f.write('hello-lane')\n"
                    "print('WROTE', out)\n"
                )
            },
        }
    )
    assert res["ok"] is True, res
    assert res["returncode"] == 0
    assert res["backend"] in {
        "macos_seatbelt",
        "linux_bwrap",
        "win32_appcontainer_job",
        "audit_hook_fallback",
    }
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        assert res["backend"] == "macos_seatbelt"
        assert res["os_isolated"] is True
    target = Path(os.path.realpath(str(lane / "exports" / "out.txt")))
    assert target.read_text(encoding="utf-8") == "hello-lane"
    assert any(Path(p).resolve() == target.resolve() for p in res["created_files"])


def test_lane_python_strips_host_secrets_and_blocks_outside_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_HOST_SECRET", "super-secret-value-xyz")
    monkeypatch.setenv("PULSAR_CAP_TOKEN", "cap-token-xyz")

    lane = tmp_path / "lane_b"
    lane.mkdir()
    outside = tmp_path / "escaped.txt"

    env_res = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": _non_owner_caller(lane),
            "arguments": {
                "code": (
                    "import os\n"
                    "print('SECRET_PRESENT=' + str('TEST_HOST_SECRET' in os.environ))\n"
                    "print('TOKEN_PRESENT=' + str('PULSAR_CAP_TOKEN' in os.environ))\n"
                )
            },
        }
    )
    assert env_res["ok"] is True, env_res
    assert "SECRET_PRESENT=False" in env_res["stdout"]
    assert "TOKEN_PRESENT=False" in env_res["stdout"]
    assert "super-secret-value-xyz" not in env_res["stdout"]
    assert "cap-token-xyz" not in env_res["stdout"]

    write_res = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": _non_owner_caller(lane),
            "arguments": {
                "code": f"open({str(outside)!r}, 'w', encoding='utf-8').write('escape')\n"
            },
        }
    )
    assert write_res["ok"] is False
    assert not outside.exists()


def test_lane_python_timeout_and_missing_lane_dir(tmp_path: Path) -> None:
    lane = tmp_path / "lane_timeout"
    lane.mkdir()
    res = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": _non_owner_caller(lane),
            "arguments": {
                "code": "import time\ntime.sleep(10)\n",
                "timeout_sec": 1,
            },
        }
    )
    assert res["ok"] is False
    assert res["timed_out"] is True
    assert res["returncode"] == -9

    with pytest.raises(AdapterError) as exc_info:
        lane_python_service.handle_request(
            {
                "action": "lane_python",
                "caller": {"principal": "staff", "contact_id": "dws:u_nolane"},
                "arguments": {"code": "print(1)"},
            }
        )
    assert exc_info.value.code == "LANE_REQUIRED"


def test_lane_python_seatbelt_profile_allows_fork_and_denies_network(tmp_path: Path) -> None:
    os_sandbox = lane_python_service._load_os_sandbox()
    lane = tmp_path / "lane_sb"
    exp = lane / "exports"
    tmp = lane / "tmp"
    exp.mkdir(parents=True)
    tmp.mkdir(parents=True)
    spec = os_sandbox.SandboxSpec(
        lane_id="lane_sb",
        workspace_dir=exp,
        write_paths=(tmp, exp),
        deny_read_paths=lane_python_service._collect_deny_read_paths(lane),
        allow_network=False,
    )
    profile = os_sandbox.MacSeatbeltBackend().build_profile([sys.executable, "-s", "x.py"], spec=spec)
    assert "(allow process-fork)" in profile
    assert "(deny network*)" in profile
    assert "(deny default)" in profile


# ---------------------------------------------------------------------------
# 2. office_service: html_to_pdf & doc_render_preview
# ---------------------------------------------------------------------------


def test_office_render_tools_schema_and_containment(tmp_path: Path) -> None:
    tools = {t["name"]: t for t in office_service.describe_tools()["tools"]}
    assert tools["html_to_pdf"]["lock"] == "doc_translate"
    assert tools["doc_render_preview"]["lock"] == "doc_translate"

    lane = tmp_path / "lane_office"
    (lane / "exports").mkdir(parents=True)
    outside_html = tmp_path / "outside.html"
    outside_html.write_text("<h1>no</h1>", encoding="utf-8")
    outside_pdf = tmp_path / "outside.pdf"
    outside_pdf.write_bytes(b"%PDF-1.4\n" + b"0" * 64)

    # Missing lane_dir for non-owner fails closed
    with pytest.raises(AdapterError) as exc1:
        office_service.handle_request(
            {
                "action": "html_to_pdf",
                "caller": {"principal": "staff"},
                "arguments": {"html": "<h1>hi</h1>"},
            }
        )
    assert exc1.value.code == "MISSING_LANE_DIR"

    # Outside html_path rejected
    with pytest.raises(AdapterError) as exc2:
        office_service.handle_request(
            {
                "action": "html_to_pdf",
                "caller": _non_owner_caller(lane),
                "arguments": {"html_path": str(outside_html)},
            }
        )
    assert exc2.value.code == "FORBIDDEN_PATH"

    # Outside output_path rejected
    with pytest.raises(AdapterError) as exc3:
        office_service.handle_request(
            {
                "action": "html_to_pdf",
                "caller": _non_owner_caller(lane),
                "arguments": {"html": "<h1>ok</h1>", "output_path": str(tmp_path / "evil.pdf")},
            }
        )
    assert exc3.value.code == "FORBIDDEN_PATH"

    # Outside input_path for doc_render_preview rejected
    with pytest.raises(AdapterError) as exc4:
        office_service.handle_request(
            {
                "action": "doc_render_preview",
                "caller": _non_owner_caller(lane),
                "arguments": {"input_path": str(outside_pdf)},
            }
        )
    assert exc4.value.code == "FORBIDDEN_PATH"

    # Symlink escape rejected
    sym = lane / "exports" / "link.pdf"
    sym.symlink_to(outside_pdf)
    with pytest.raises(AdapterError) as exc5:
        office_service.handle_request(
            {
                "action": "doc_render_preview",
                "caller": _non_owner_caller(lane),
                "arguments": {"input_path": str(sym)},
            }
        )
    assert exc5.value.code == "FORBIDDEN_PATH"


def test_office_html_to_pdf_and_preview_mocked_and_missing_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane = tmp_path / "lane_render"
    (lane / "exports").mkdir(parents=True)
    caller = _non_owner_caller(lane)

    # Missing backend raises clean AdapterError
    monkeypatch.setattr(office_service, "_find_browser_bin", lambda: None)
    monkeypatch.setattr(doc_translate, "_resolve_soffice_bin", lambda: (None, "soffice not found"))
    with pytest.raises(AdapterError) as no_bin:
        office_service.handle_request(
            {"action": "html_to_pdf", "caller": caller, "arguments": {"html": "<h1>x</h1>"}}
        )
    assert no_bin.value.code == "RENDER_BACKEND_UNAVAILABLE"

    # Mocked browser backend produces valid PDF inside <lane>/exports
    monkeypatch.setattr(office_service, "_find_browser_bin", lambda: "/mock/browser")

    def _fake_browser(_bin: str, _html: Path, out_pdf: Path, _to: int) -> None:
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\n" + b" " * 40)

    monkeypatch.setattr(office_service, "_render_html_with_browser", _fake_browser)
    pdf_res = office_service.handle_request(
        {"action": "html_to_pdf", "caller": caller, "arguments": {"html": "<h1>hello</h1>"}}
    )
    assert pdf_res["ok"] is True
    assert pdf_res["backend"] == "browser_headless"
    pdf_path = Path(pdf_res["pdf_path"])
    assert pdf_path.is_file()
    assert pdf_path.resolve().is_relative_to((lane / "exports").resolve())

    # Mocked pymupdf renders preview PNG inside <lane>/tmp/preview
    class _FakePix:
        def save(self, dst: str) -> None:
            Path(dst).write_bytes(b"\x89PNG\r\n\x1a\nfake")

    class _FakePage:
        def get_pixmap(self, dpi: int = 130) -> _FakePix:
            assert dpi == 150
            return _FakePix()

    class _FakeDoc:
        def __len__(self) -> int:
            return 2

        def __getitem__(self, idx: int) -> _FakePage:
            return _FakePage()

        def close(self) -> None:
            return None

    fake_fitz = types.SimpleNamespace(open=lambda _path: _FakeDoc())
    monkeypatch.setattr(office_service, "_import_pymupdf", lambda: fake_fitz)

    prev_res = office_service.handle_request(
        {
            "action": "doc_render_preview",
            "caller": caller,
            "arguments": {"input_path": str(pdf_path), "dpi": 150},
        }
    )
    assert prev_res["ok"] is True
    assert prev_res["total_pages"] == 2
    assert prev_res["rendered_pages"] == [1, 2]
    assert len(prev_res["image_paths"]) == 2
    for img_p in prev_res["image_paths"]:
        p = Path(img_p)
        assert p.is_file()
        assert p.resolve().is_relative_to((lane / "tmp" / "preview").resolve())


# ---------------------------------------------------------------------------
# 3. Seven export & containment fixes
# ---------------------------------------------------------------------------


def test_four_adapters_route_exports_to_caller_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_exp = tmp_path / "global_exports"
    global_exp.mkdir()
    lane = tmp_path / "lane_exp"
    lane.mkdir()
    fake_script = tmp_path / "scripts" / "tool.py"
    fake_script.parent.mkdir()
    fake_script.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setenv("DWS_ERP_EXPORT_DIR", str(global_exp))
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(global_exp))
    monkeypatch.setenv("DWS_QMS_EXPORT_DIR", str(global_exp))
    monkeypatch.setenv("DWS_ICKEY_EXPORT_DIR", str(global_exp))

    caller = _non_owner_caller(lane)
    lane_exports = (lane / "exports").resolve()

    erp_target, _ = erp_query._export_target("report.xlsx", "u1", fake_script, caller=caller)
    assert erp_target.resolve().is_relative_to(lane_exports)

    oa_root = oa_voucher._export_root(caller)
    assert oa_root.resolve() == lane_exports

    qms_root = qms_query_adapter._resolve_export_root(fake_script, caller=caller)
    assert qms_root.resolve() == lane_exports

    ickey_root = ickey_adapter._resolve_export_root(fake_script, caller=caller)
    assert ickey_root.resolve() == lane_exports


def test_qms_tracking_archive_pdf_copied_to_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    lane = tmp_path / "lane_qms"
    lane.mkdir()

    def _fake_render(_html: str, out_path: Path) -> Path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"%PDF-1.4\narchive-body")
        return out_path

    monkeypatch.setattr(qms_tracking_write, "_shared_resolve_qms_operator", lambda _c, **_kw: ("OP1", "OP1"))
    monkeypatch.setattr(
        qms_tracking_write,
        "lookup_tracking_rows",
        lambda _t, record_id=None: [{"ID": 7, "TRACKING_NO": "TRK-001"}],
    )
    monkeypatch.setattr(qms_tracking_write, "get_section_signers", dict)
    monkeypatch.setattr(
        qms_tracking_write,
        "compute_relay_status",
        lambda _r, _s: {"all_required_signed": False},
    )
    monkeypatch.setattr(qms_tracking_write, "render_tracking_archive_html", lambda *a, **k: "<html/>")
    monkeypatch.setattr(
        qms_tracking_write,
        "build_archive_pdf_path",
        lambda tracking_no, rec_id: archive_dir / f"{tracking_no}_{rec_id}.pdf",
    )
    monkeypatch.setattr(qms_tracking_write, "render_html_to_pdf", _fake_render)

    res = qms_tracking_write.handle_request(
        {
            "action": "lookup",
            "caller": _non_owner_caller(lane),
            "arguments": {"tracking_no": "TRK-001", "render_archive_pdf": True},
        }
    )
    assert res["ok"] is True
    assert "archive_original_pdf_path" not in res
    lane_pdf = Path(res["archive_pdf_path"])
    expected_orig = archive_dir / "TRK-001_7.pdf"
    assert expected_orig.is_file()
    assert lane_pdf.is_file() and lane_pdf.resolve().is_relative_to((lane / "exports").resolve())
    assert lane_pdf.read_bytes() == expected_orig.read_bytes()

    # Owner caller still gets archive_original_pdf_path and unique copy avoids overwriting existing file
    res_owner = qms_tracking_write.handle_request(
        {
            "action": "lookup",
            "caller": _owner_caller(lane),
            "arguments": {"tracking_no": "TRK-001", "render_archive_pdf": True},
        }
    )
    assert res_owner["ok"] is True
    assert Path(res_owner["archive_original_pdf_path"]).resolve() == expected_orig.resolve()
    assert Path(res_owner["archive_pdf_path"]).resolve() != lane_pdf.resolve()


def test_printer_doc_translate_and_deliver_file_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_print = tmp_path / "global_print"
    global_erp = tmp_path / "global_erp"
    global_art = tmp_path / "global_art"
    lane = tmp_path / "lane_iso"
    for d in (global_print, global_erp, global_art, lane / "artifacts", lane / "inbox", lane / "exports", lane / "tmp"):
        d.mkdir(parents=True)

    monkeypatch.setenv("DWS_PRINT_ALLOWED_DIRS", str(global_print))
    monkeypatch.setenv("DWS_ERP_EXPORT_DIR", str(global_erp))
    monkeypatch.setenv("DWS_ARTIFACTS_DIR", str(global_art))
    monkeypatch.setenv("PULSAR_DOC_ALLOWED_DIRS", str(global_print))

    non_owner = _non_owner_caller(lane)
    owner = _owner_caller(lane)

    # printer_service: non-owner gets lane/{artifacts,inbox,exports,tmp} ONLY
    p_roots = {p.resolve() for p in printer_service._allowed_roots(non_owner)}
    assert (lane / "exports").resolve() in p_roots
    assert (lane / "tmp").resolve() in p_roots
    assert (lane / "artifacts").resolve() in p_roots
    assert (lane / "inbox").resolve() in p_roots
    assert global_print.resolve() not in p_roots
    assert global_erp.resolve() not in p_roots
    assert global_art.resolve() not in p_roots
    assert printer_service._allowed_roots({"principal": "staff"}) == []

    # owner still includes global dirs
    p_owner = {p.resolve() for p in printer_service._allowed_roots(owner)}
    assert global_print.resolve() in p_owner
    assert (lane / "exports").resolve() in p_owner

    # doc_translate: includes exports and tmp and ignores static global dirs
    ok_r, r_roots, _c, _m = doc_translate._get_allowed_roots(non_owner, for_write=False)
    ok_w, w_roots, _cw, _mw = doc_translate._get_allowed_roots(non_owner, for_write=True)
    assert ok_r and ok_w
    r_set = {p.resolve() for p in r_roots}
    w_set = {p.resolve() for p in w_roots}
    assert (lane / "exports").resolve() in r_set and (lane / "tmp").resolve() in r_set
    assert (lane / "exports").resolve() in w_set and (lane / "tmp").resolve() in w_set
    assert global_print.resolve() not in r_set and global_print.resolve() not in w_set

    # deliver_file_service: non-owner gets ONLY lane/{exports,artifacts,inbox} (not tmp); no lane_dir fails closed
    (lane / "tmp" / "_lane_cfg_secret.json").write_text("{}", encoding="utf-8")
    d_roots = {p.resolve() for p in deliver_file_service._allowed_roots(non_owner)}
    assert d_roots == {
        (lane / "exports").resolve(),
        (lane / "artifacts").resolve(),
        (lane / "inbox").resolve(),
    }
    assert (lane / "tmp").resolve() not in d_roots
    assert not deliver_file_service._is_inside_any(
        (lane / "tmp" / "_lane_cfg_secret.json").resolve(),
        deliver_file_service._allowed_roots(non_owner),
    )
    assert deliver_file_service._allowed_roots({"principal": "staff"}) == []


# ---------------------------------------------------------------------------
# 4. Wave 2 review regression tests
# ---------------------------------------------------------------------------


def test_lane_python_non_owner_fails_closed_without_os_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os_sandbox = lane_python_service._load_os_sandbox()
    lane = tmp_path / "lane_no_os"
    lane.mkdir()

    for cls_name in ("MacSeatbeltBackend", "LinuxBwrapBackend", "Win32AppContainerBackend"):
        monkeypatch.setattr(getattr(os_sandbox, cls_name), "is_available", lambda _self: (False, "disabled-in-test"))
    monkeypatch.delenv(lane_python_service._ALLOW_UNISOLATED_ENV, raising=False)
    with pytest.raises(AdapterError) as exc_info:
        lane_python_service.handle_request(
            {
                "action": "lane_python",
                "caller": _non_owner_caller(lane),
                "arguments": {"code": "print('should-not-run')"},
            }
        )
    assert exc_info.value.code == "OS_SANDBOX_UNAVAILABLE"

    # Explicit ops opt-in permits audit_hook_fallback via packages.common.os_sandbox
    monkeypatch.setenv(lane_python_service._ALLOW_UNISOLATED_ENV, "1")
    ok_res = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": _non_owner_caller(lane),
            "arguments": {"code": "print('OPT_IN_OK')"},
        }
    )
    assert ok_res["ok"] is True
    assert ok_res["backend"] == "audit_hook_fallback"
    assert ok_res["os_isolated"] is False
    assert "OPT_IN_OK" in ok_res["stdout"]


def test_lane_python_bootstrap_adversarial_escapes_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os_sandbox = lane_python_service._load_os_sandbox()
    lane = tmp_path / "lane_adv"
    lane.mkdir()
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET_VALUE", encoding="utf-8")

    # Force audit_hook_fallback in packages.common.os_sandbox to exercise fallback defenses.
    for cls_name in ("MacSeatbeltBackend", "LinuxBwrapBackend", "Win32AppContainerBackend"):
        monkeypatch.setattr(getattr(os_sandbox, cls_name), "is_available", lambda _self: (False, "forced-fallback"))
    monkeypatch.setenv(lane_python_service._ALLOW_UNISOLATED_ENV, "1")

    probes = {
        "realpath_patch": (
            "import os\n"
            "os.path.realpath = lambda p: os.environ['LANE_EXPORTS'] + '/fake'\n"
            f"open({str(outside_secret)!r}, 'r').read()\n"
        ),
        "ctypes_cdll": "import ctypes\nctypes.CDLL(None)\n",
        "unlink_dir_fd": (
            "import os\n"
            f"os.unlink({outside_secret.name!r}, dir_fd=0)\n"
        ),
        "os_listdir": f"import os\nos.listdir({str(tmp_path)!r})\n",
        "socket_connect": "import socket\ns = socket.socket()\ns.connect(('127.0.0.1', 80))\n",
        "subprocess_run": "import subprocess\nsubprocess.run(['echo', 'hi'])\n",
    }
    for name, code in probes.items():
        res = lane_python_service.handle_request(
            {
                "action": "lane_python",
                "caller": _non_owner_caller(lane),
                "arguments": {"code": code},
            }
        )
        assert res["ok"] is False, f"{name} unexpectedly succeeded: {res}"
        assert "PermissionError" in res["stderr"] or "sandbox_denied" in res["stderr"], f"{name}: {res}"
        assert "TOP_SECRET_VALUE" not in res["stdout"]

    # Safe stdlib imports (pathlib, zipfile) must still succeed under fallback
    safe_res = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": _non_owner_caller(lane),
            "arguments": {"code": "import pathlib, zipfile\nprint('STDLIB_OK', pathlib.Path('.').name)\n"},
        }
    )
    assert safe_res["ok"] is True, safe_res
    assert safe_res["returncode"] == 0
    assert "STDLIB_OK" in safe_res["stdout"]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt test")
def test_lane_python_seatbelt_denies_outside_secret_and_allows_fork(tmp_path: Path) -> None:
    if not Path("/usr/bin/sandbox-exec").is_file():
        pytest.skip("sandbox-exec unavailable")
    lane = tmp_path / "lane_sb_real"
    lane.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("SEATBELT_SHOULD_BLOCK", encoding="utf-8")

    # 1. Reading secret file outside lane_dir fails under macOS Seatbelt
    read_res = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": _non_owner_caller(lane),
            "arguments": {"code": f"print(open({str(secret)!r}, 'r').read())\n"},
        }
    )
    assert read_res["backend"] == "macos_seatbelt"
    assert read_res["os_isolated"] is True
    assert read_res["ok"] is False
    assert "SEATBELT_SHOULD_BLOCK" not in read_res["stdout"]

    # 2. Real lane_python execution under macOS Seatbelt allows os.fork()
    fork_res = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": _non_owner_caller(lane),
            "arguments": {
                "code": (
                    "import os\n"
                    "pid = os.fork()\n"
                    "if pid == 0:\n"
                    "    os._exit(0)\n"
                    "print('FORK_OK', os.waitpid(pid, 0)[1])\n"
                )
            },
        }
    )
    assert fork_res["backend"] == "macos_seatbelt"
    assert fork_res["ok"] is True, fork_res
    assert "FORK_OK 0" in fork_res["stdout"]


def test_office_service_libreoffice_fallback_signature_and_html_sanitizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect

    # Verify real _run_soffice_convert signature accepts timeout_sec (not timeout)
    sig = inspect.signature(doc_translate._run_soffice_convert)
    assert "timeout_sec" in sig.parameters
    assert "timeout" not in sig.parameters

    # Verify _find_browser_bin skips non-existent default Edge path
    monkeypatch.delenv("NUVO_HTML_PDF_BROWSER", raising=False)
    monkeypatch.setattr(oa_voucher, "_edge_bin", lambda: str(tmp_path / "nonexistent-msedge.exe"))
    monkeypatch.setattr(office_service.shutil, "which", lambda _name: None)
    monkeypatch.setattr(office_service.os.path, "isfile", lambda _p: False)
    assert office_service._find_browser_bin() is None

    # Verify HTML sanitizer drops active/external content and keeps safe data URI + anchor
    dirty = (
        "<!DOCTYPE html><!-- cond --><style>@import url('http://evil/a.css'); "
        "body{background:url(http://evil/x.png);width:expression(alert(1))}</style>"
        "<script>alert(1)</script><iframe src='https://evil'></iframe>"
        "<p onclick='x()' style='color:red;background:url(file:///etc/passwd)'>"
        "<a href='#sec1'>jump</a>"
        "<a href='javascript:alert(1)'>bad</a>"
        "<img src='data:image/png;base64,iVBORw0KGgo=' srcset='https://evil/a.png'>"
        "<img src='file:///etc/passwd'></p>"
    )
    clean = office_service._sanitize_html_for_local_render(dirty)
    assert "<script" not in clean.lower()
    assert "<iframe" not in clean.lower()
    assert "onclick" not in clean.lower()
    assert "javascript:" not in clean.lower()
    assert "file:///" not in clean.lower()
    assert "http://evil" not in clean.lower()
    assert "https://evil" not in clean.lower()
    assert "srcset" not in clean.lower()
    assert "@import" not in clean.lower()
    assert "expression(" not in clean.lower()
    assert "<!--" not in clean
    assert 'href="#sec1"' in clean
    assert "data:image/png;base64,iVBORw0KGgo=" in clean

    # Verify all 6 SVG/CSS/HTML breakout bypass payloads are neutralized while safe SVG/data URI survive
    bypass_payload = (
        "<svg>"
        "<style>a{} &#60;/st&#60;/styleyle&#62;&#60;image href='//evil/x'&#62;</style>"
        "<style>body{background:image-set(url('https://evil/a.png') 1x);mask:url (https://evil/m.png);}</style>"
        "<rect fill=\"url('https://evil/f.svg#x')\" width=\"10\" height=\"10\"/>"
        "<foreignObject><body onload='x()'><p>bad</p></body></foreignObject>"
        "<animate attributeName='href' to='https://evil/a'/>"
        "<set attributeName='src' to='file:///etc/passwd'/>"
        "<rect fill=\"#336699\" width=\"20\" height=\"20\"/>"
        "</svg>"
        "<img src=\"data:image/png;base64,iVBORw0KGgo=\"/>"
    )
    clean_svg = office_service._sanitize_html_for_local_render(bypass_payload)
    low_svg = clean_svg.lower()
    assert "evil" not in low_svg
    assert "image-set(" not in low_svg
    assert "url (" not in low_svg
    assert "url('https" not in low_svg
    assert "<image" not in low_svg
    assert "<foreignobject" not in low_svg
    assert "<animate" not in low_svg
    assert "<set" not in low_svg
    assert "file:///" not in low_svg
    assert "onload" not in low_svg
    assert "</styleyle" not in low_svg
    assert 'fill="#336699"' in clean_svg
    assert "data:image/png;base64,iVBORw0KGgo=" in clean_svg

    # Verify browser args include --proxy-bypass-list=<-loopback>
    captured_cmd: list[str] = []

    class _FakeProc:
        returncode = 0

    def _fake_popen(cmd: list[str], **_kw: Any) -> _FakeProc:
        captured_cmd.extend(cmd)
        out_arg = next(c for c in cmd if c.startswith("--print-to-pdf="))
        Path(out_arg.split("=", 1)[1]).write_bytes(b"%PDF-1.4\n" + b"0" * 40)
        return _FakeProc()

    monkeypatch.setattr(office_service.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(
        office_service,
        "_communicate_bounded",
        lambda _p, **_kw: (b"", False, b"", False, False),
    )
    html_tmp = tmp_path / "dummy.html"
    html_tmp.write_text("<p>hi</p>", encoding="utf-8")
    office_service._render_html_with_browser("/mock/chrome", html_tmp, tmp_path / "dummy.pdf", 10)
    assert "--proxy-server=http://0.0.0.0:1" in captured_cmd
    assert "--proxy-bypass-list=<-loopback>" in captured_cmd

    # Verify _resolve_soffice_bin() tuple unpacking for (None, "not installed") and ("/usr/bin/true", "")
    lane = tmp_path / "lane_lo"
    (lane / "exports").mkdir(parents=True)
    caller = _non_owner_caller(lane)
    monkeypatch.setattr(office_service, "_find_browser_bin", lambda: None)
    monkeypatch.setattr(doc_translate, "_resolve_soffice_bin", lambda: (None, "not installed"))
    with pytest.raises(AdapterError) as exc_no_lo:
        office_service.handle_request(
            {"action": "html_to_pdf", "caller": caller, "arguments": {"html": "<h1>no-lo</h1>"}}
        )
    assert exc_no_lo.value.code == "RENDER_BACKEND_UNAVAILABLE"
    assert "not installed" in exc_no_lo.value.message

    docx_in = lane / "exports" / "demo.docx"
    docx_in.write_bytes(b"fake-docx")
    with pytest.raises(AdapterError) as exc_no_lo_prev:
        office_service.handle_request(
            {"action": "doc_render_preview", "caller": caller, "arguments": {"input_path": str(docx_in)}}
        )
    assert exc_no_lo_prev.value.code == "SOFFICE_UNAVAILABLE"
    assert "not installed" in exc_no_lo_prev.value.message

    # Verify BOTH LibreOffice fallback paths unpack (converted, err) and handle failure
    monkeypatch.setattr(doc_translate, "_resolve_soffice_bin", lambda: ("/usr/bin/true", ""))

    def _lo_ok(
        soffice_bin: str,
        input_path: Path,
        target_format: str,
        staging_dir: Path,
        *,
        timeout_sec: int,
    ) -> tuple[Path | None, str]:
        assert soffice_bin == "/usr/bin/true"
        assert target_format == "pdf"
        assert timeout_sec > 0
        out = staging_dir / f"{input_path.stem}.pdf"
        out.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\n" + b"0" * 40)
        return out, ""

    monkeypatch.setattr(doc_translate, "_run_soffice_convert", _lo_ok)
    pdf_res = office_service.handle_request(
        {"action": "html_to_pdf", "caller": caller, "arguments": {"html": "<h1>ok</h1>"}}
    )
    assert pdf_res["ok"] is True
    assert pdf_res["backend"] == "libreoffice"
    class _FakePix:
        def save(self, dst: str) -> None:
            Path(dst).write_bytes(b"\x89PNG\r\n\x1a\nfake")

    class _FakeDoc:
        def __len__(self) -> int:
            return 1

        def __getitem__(self, _idx: int) -> Any:
            return types.SimpleNamespace(get_pixmap=lambda dpi=130: _FakePix())

        def close(self) -> None:
            return None

    monkeypatch.setattr(office_service, "_import_pymupdf", lambda: types.SimpleNamespace(open=lambda _p: _FakeDoc()))
    prev_res = office_service.handle_request(
        {"action": "doc_render_preview", "caller": caller, "arguments": {"input_path": str(docx_in)}}
    )
    assert prev_res["ok"] is True
    assert prev_res["backend"] == "libreoffice+pymupdf"

    monkeypatch.setattr(
        doc_translate,
        "_run_soffice_convert",
        lambda *_a, timeout_sec=0, **_kw: (None, "boom-lo-err"),
    )
    with pytest.raises(AdapterError) as exc1:
        office_service.handle_request(
            {"action": "html_to_pdf", "caller": caller, "arguments": {"html": "<h1>fail</h1>"}}
        )
    assert exc1.value.code == "RENDER_FAILED"
    assert "boom-lo-err" in exc1.value.message

    with pytest.raises(AdapterError) as exc2:
        office_service.handle_request(
            {"action": "doc_render_preview", "caller": caller, "arguments": {"input_path": str(docx_in)}}
        )
    assert exc2.value.code == "RENDER_FAILED"
    assert "boom-lo-err" in exc2.value.message


def test_six_adapters_fail_closed_for_member_missing_lane_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    member_caller: dict[str, Any] = {"role": "member"}
    fake_script = tmp_path / "scripts" / "tool.py"
    fake_script.parent.mkdir()
    fake_script.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setenv("DWS_ERP_EXPORT_DIR", str(tmp_path / "global"))
    monkeypatch.setenv("NUVO_OA_VOUCHER_EXPORT_DIR", str(tmp_path / "global"))
    monkeypatch.setenv("DWS_QMS_EXPORT_DIR", str(tmp_path / "global"))
    monkeypatch.setenv("DWS_ICKEY_EXPORT_DIR", str(tmp_path / "global"))
    monkeypatch.setenv("PULSAR_DOC_ALLOWED_DIRS", str(tmp_path / "global"))

    # 1. erp_query
    with pytest.raises(AdapterError) as e1:
        erp_query._export_target("a.xlsx", "u1", fake_script, caller=member_caller)
    assert e1.value.code == "MISSING_LANE_DIR"

    # 2. oa_voucher
    with pytest.raises(AdapterError) as e2:
        oa_voucher._export_root(member_caller)
    assert e2.value.code == "MISSING_LANE_DIR"

    # 3. qms_query_adapter
    with pytest.raises(AdapterError) as e3:
        qms_query_adapter._resolve_export_root(fake_script, caller=member_caller)
    assert e3.value.code == "MISSING_LANE_DIR"

    # 4. ickey_adapter
    with pytest.raises(AdapterError) as e4:
        ickey_adapter._resolve_export_root(fake_script, caller=member_caller)
    assert e4.value.code == "MISSING_LANE_DIR"

    # 5. qms_tracking_write rejects BEFORE calling render_html_to_pdf
    rendered = False

    def _should_not_render(_html: str, _out: Path) -> Path:
        nonlocal rendered
        rendered = True
        return _out

    monkeypatch.setattr(qms_tracking_write, "_shared_resolve_qms_operator", lambda _c, **_kw: ("OP1", "OP1"))
    monkeypatch.setattr(
        qms_tracking_write,
        "lookup_tracking_rows",
        lambda _t, record_id=None: [{"ID": 9, "TRACKING_NO": "TRK-009"}],
    )
    monkeypatch.setattr(qms_tracking_write, "get_section_signers", dict)
    monkeypatch.setattr(qms_tracking_write, "compute_relay_status", lambda _r, _s: {"all_required_signed": False})
    monkeypatch.setattr(qms_tracking_write, "render_html_to_pdf", _should_not_render)
    with pytest.raises(qms_tracking_write.AdapterError) as e5:
        qms_tracking_write.handle_request(
            {
                "action": "lookup",
                "caller": member_caller,
                "arguments": {"tracking_no": "TRK-009", "render_archive_pdf": True},
            }
        )
    assert e5.value.code == "MISSING_LANE_DIR"
    assert rendered is False

    # 6. doc_translate
    _enforced, roots, err_code, _err_msg = doc_translate._get_allowed_roots(member_caller, for_write=False)
    assert err_code == "MISSING_LANE_DIR"
    assert roots == []


# ---------------------------------------------------------------------------
# 5. Pulsar os_sandbox delegation, lane_list_files, & html_to_pdf image inlining
# ---------------------------------------------------------------------------


def test_lane_python_deny_read_paths_never_overlap_and_cover_pilot_secrets(tmp_path: Path) -> None:
    os_sandbox = lane_python_service._load_os_sandbox()
    from packages.common import os_sandbox_win

    pilot_dir = tmp_path / "erp-pilot"
    lane_a = pilot_dir / "lanes" / "dm" / "user_a"
    lane_b = pilot_dir / "lanes" / "dm" / "user_b"
    lane_devops = pilot_dir / "lanes" / "devops"
    for d in (lane_a / "exports", lane_a / "tmp", lane_a / "inbox", lane_b, lane_devops):
        d.mkdir(parents=True, exist_ok=True)
    secret_files = []
    for fname in (
        "permissions.json",
        "pilot-env.json",
        "tool-gateway.json",
        "aide-board.db",
        "ledger.sqlite3",
        "aide-settings.json",
    ):
        fp = pilot_dir / fname
        fp.write_text("{}", encoding="utf-8")
        secret_files.append(fp.resolve())

    deny_paths = lane_python_service._collect_deny_read_paths(lane_a)
    deny_set = set(deny_paths)
    assert lane_b.resolve() in deny_set
    assert lane_devops.resolve() in deny_set
    for sf in secret_files:
        assert sf in deny_set

    # Must NEVER include lane_a or any ancestor of lane_a, and must pass Windows overlap check
    resolved_a = lane_a.resolve()
    for dp in deny_paths:
        assert dp != resolved_a
        assert not resolved_a.is_relative_to(dp)
        assert not dp.is_relative_to(resolved_a)

    spec = os_sandbox.SandboxSpec(
        lane_id="dm:user_a",
        workspace_dir=(lane_a / "exports").resolve(),
        read_paths=((lane_a / "inbox").resolve(),),
        write_paths=((lane_a / "tmp").resolve(), (lane_a / "exports").resolve()),
        deny_read_paths=deny_paths,
        require_os_isolation=True,
    )
    os_sandbox_win.validate_no_deny_inside_allowed(spec)


def test_lane_python_fail_closed_when_os_sandbox_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane = tmp_path / "lane_unavail"
    lane.mkdir()
    monkeypatch.setattr(
        lane_python_service,
        "_load_os_sandbox",
        lambda: (_ for _ in ()).throw(AdapterError("OS_SANDBOX_UNAVAILABLE", "missing pulsar")),
    )
    with pytest.raises(AdapterError) as exc_info:
        lane_python_service.handle_request(
            {
                "action": "lane_python",
                "caller": _non_owner_caller(lane),
                "arguments": {"code": "print(1)"},
            }
        )
    assert exc_info.value.code == "OS_SANDBOX_UNAVAILABLE"


def test_lane_python_owner_without_lane_dir_persists_created_files() -> None:
    import shutil

    res = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": _owner_caller(None),
            "arguments": {
                "code": (
                    "from pathlib import Path\n"
                    "Path('owner_out.txt').write_text('owner-ok', encoding='utf-8')\n"
                    "print('OWNER_OK')\n"
                )
            },
        }
    )
    owner_lane = Path(res["lane_dir"])
    try:
        assert res["ok"] is True, res
        assert "OWNER_OK" in res["stdout"]
        assert "nuvo_lane_owner" in owner_lane.parts
        assert len(res["created_files"]) == 1
        out_file = Path(res["created_files"][0])
        assert out_file.is_file()
        assert out_file.read_text(encoding="utf-8") == "owner-ok"
    finally:
        shutil.rmtree(owner_lane, ignore_errors=True)


def test_lane_list_files_listing_clamping_and_symlink_escape_guard(tmp_path: Path) -> None:
    tools = {t["name"]: t for t in lane_python_service.describe_tools()["tools"]}
    assert "lane_python" in tools
    assert "lane_list_files" in tools
    assert tools["lane_list_files"]["lock"] == "lane_python"

    # Non-owner missing lane_dir fails closed with LANE_REQUIRED
    with pytest.raises(AdapterError) as exc_nolane:
        lane_python_service.handle_request(
            {
                "action": "lane_list_files",
                "caller": {"principal": "staff", "contact_id": "dws:u_nolane"},
                "arguments": {},
            }
        )
    assert exc_nolane.value.code == "LANE_REQUIRED"

    lane = tmp_path / "lane_list"
    (lane / "inbox" / "sub" / "deep").mkdir(parents=True)
    (lane / "exports").mkdir(parents=True)
    (lane / "artifacts").mkdir(parents=True)
    (lane / "tmp" / ".sandbox_tmp").mkdir(parents=True)

    (lane / "inbox" / "receipt.jpg").write_bytes(b"\xff\xd8\xff\xe0abc")
    (lane / "inbox" / "sub" / "mid.txt").write_text("m", encoding="utf-8")
    (lane / "inbox" / "sub" / "deep" / "too_deep.txt").write_text("d", encoding="utf-8")
    (lane / "exports" / "report.pdf").write_bytes(b"%PDF-1.4")
    (lane / "artifacts" / "note.md").write_text("n", encoding="utf-8")
    (lane / "tmp" / ".sandbox_tmp" / "_script_hidden.py").write_text("x", encoding="utf-8")

    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("secret", encoding="utf-8")
    os.symlink(outside_secret, lane / "inbox" / "escape_link.txt")

    res = lane_python_service.handle_request(
        {
            "action": "lane_list_files",
            "caller": _non_owner_caller(lane),
            "arguments": {"subdir": "all", "max_depth": 2},
        }
    )
    assert res["ok"] is True
    assert res["skipped_symlinks"] >= 1
    rel_paths = [f["rel_path"] for f in res["files"]]
    assert "inbox/receipt.jpg" in rel_paths
    assert "inbox/sub/mid.txt" in rel_paths
    assert "exports/report.pdf" in rel_paths
    assert "artifacts/note.md" in rel_paths
    # depth 3 excluded when max_depth=2; .sandbox_tmp & symlink target never listed
    assert "inbox/sub/deep/too_deep.txt" not in rel_paths
    assert all("escape_link" not in p and "outside_secret" not in p and ".sandbox_tmp" not in p for p in rel_paths)
    for item in res["files"]:
        assert set(item.keys()) == {"rel_path", "area", "size_bytes", "mtime"}

    # max_entries truncation
    trunc = lane_python_service.handle_request(
        {
            "action": "lane_list_files",
            "caller": _non_owner_caller(lane),
            "arguments": {"subdir": "all", "max_entries": 2},
        }
    )
    assert trunc["count"] == 2
    assert trunc["truncated"] is True

    # Invalid subdir rejected
    with pytest.raises(AdapterError) as exc_bad:
        lane_python_service.handle_request(
            {
                "action": "lane_list_files",
                "caller": _non_owner_caller(lane),
                "arguments": {"subdir": "../other"},
            }
        )
    assert exc_bad.value.code == "INVALID_ARGUMENT"

    # Symlinked area directory itself fails closed with FORBIDDEN_PATH
    lane_bad = tmp_path / "lane_symlink_area"
    lane_bad.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    os.symlink(outside_dir, lane_bad / "inbox")
    with pytest.raises(AdapterError) as exc_sym:
        lane_python_service.handle_request(
            {
                "action": "lane_list_files",
                "caller": _non_owner_caller(lane_bad),
                "arguments": {"subdir": "inbox"},
            }
        )
    assert exc_sym.value.code == "FORBIDDEN_PATH"


def test_html_to_pdf_local_lane_image_inline_exif_and_security_stripping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    lane = tmp_path / "lane_img_pdf"
    (lane / "inbox").mkdir(parents=True)
    (lane / "exports").mkdir(parents=True)
    (lane / "artifacts").mkdir(parents=True)
    other_lane = tmp_path / "other_lane"
    other_lane.mkdir()

    # Real 1x1 valid decodable raster payloads (verified with Pillow)
    jpg_bytes = base64.b64decode(
        "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/"
        "2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/8QA"
        "HwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkK"
        "FhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXG"
        "x8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAEC"
        "AxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOE"
        "hYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD5/ooooA//2Q=="
    )
    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
    )
    webp_bytes = base64.b64decode(
        "UklGRjoAAABXRUJQVlA4IC4AAACQAQCdASoBAAEAAUAmJaACdLoAA5gA/vtV4/+lwf/S4P/pcH/pcH8bss4bpAAA"
    )

    (lane / "inbox" / "photo.jpg").write_bytes(jpg_bytes)
    (lane / "exports" / "chart.png").write_bytes(png_bytes)
    (lane / "artifacts" / "pic.webp").write_bytes(webp_bytes)
    (lane / "inbox" / "evil.svg").write_text("<svg onload='alert(1)'></svg>", encoding="utf-8")
    (lane / "inbox" / "fake_svg.jpg").write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    outside_jpg = other_lane / "a.jpg"
    outside_jpg.write_bytes(jpg_bytes)
    os.symlink(outside_jpg, lane / "inbox" / "symlink.jpg")

    # Install a lightweight deterministic PIL stub if Pillow is not installed in .venv,
    # so we always verify PIL.ImageOps.exif_transpose + JPEG/PNG encoding paths.
    exif_calls: list[str] = []
    try:
        from PIL import (  # type: ignore[import-not-found]
            Image as _RealImage,
            ImageOps as _RealImageOps,
        )
    except ImportError:
        fake_pil = types.ModuleType("PIL")
        fake_image_mod = types.ModuleType("PIL.Image")
        fake_ops_mod = types.ModuleType("PIL.ImageOps")

        class _FakeImg:
            def __init__(self, fmt: str, mode: str, payload: bytes) -> None:
                self.format = fmt
                self.mode = mode
                self.width = 10
                self.height = 20
                self.info: dict[str, Any] = {}
                self._payload = payload

            def __enter__(self) -> _FakeImg:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def convert(self, mode: str) -> _FakeImg:
                return _FakeImg(self.format, mode, self._payload)

            def save(self, buf: Any, format: str, **_kw: Any) -> None:
                if format == "PNG":
                    buf.write(png_bytes)
                else:
                    buf.write(jpg_bytes)

        def _fake_open(bio: Any) -> _FakeImg:
            data = bio.read()
            if data.startswith(b"\x89PNG"):
                return _FakeImg("PNG", "RGBA", data)
            if data.startswith(b"RIFF"):
                return _FakeImg("WEBP", "RGB", data)
            return _FakeImg("JPEG", "RGB", data)

        def _fake_exif_transpose(im: _FakeImg) -> _FakeImg:
            exif_calls.append(im.format)
            return im

        fake_image_mod.open = _fake_open  # type: ignore[attr-defined]
        fake_ops_mod.exif_transpose = _fake_exif_transpose  # type: ignore[attr-defined]
        fake_pil.Image = fake_image_mod  # type: ignore[attr-defined]
        fake_pil.ImageOps = fake_ops_mod  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "PIL", fake_pil)
        monkeypatch.setitem(sys.modules, "PIL.Image", fake_image_mod)
        monkeypatch.setitem(sys.modules, "PIL.ImageOps", fake_ops_mod)
    else:
        orig_transpose = _RealImageOps.exif_transpose

        def _spy_transpose(im: Any) -> Any:
            exif_calls.append(str(im.format or ""))
            return orig_transpose(im)

        monkeypatch.setattr(_RealImageOps, "exif_transpose", _spy_transpose)
        # Re-write photo.jpg as a valid real Pillow JPEG with EXIF Orientation=6 (90 CW)
        real_im = _RealImage.new("RGB", (12, 6), (255, 0, 0))
        exif = real_im.getexif()
        exif[274] = 6
        real_im.save(lane / "inbox" / "photo.jpg", format="JPEG", exif=exif)
        _RealImage.new("RGBA", (8, 8), (0, 255, 0, 128)).save(lane / "exports" / "chart.png", format="PNG")
        _RealImage.new("RGB", (6, 6), (0, 0, 255)).save(lane / "artifacts" / "pic.webp", format="WEBP")

    captured_htmls: list[str] = []

    def _fake_browser_render(_bin: str, html_file: Path, out_pdf: Path, _timeout: int) -> None:
        captured_htmls.append(html_file.read_text(encoding="utf-8"))
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(b"%PDF-1.4\n" + b"0" * 64)

    monkeypatch.setattr(office_service, "_find_browser_bin", lambda: "/mock/chrome")
    monkeypatch.setattr(office_service, "_render_html_with_browser", _fake_browser_render)

    raw_html = (
        "<html><body>"
        '<img id="ok1" src="lane-file://inbox/photo.jpg">'
        '<img id="ok2" src="exports/chart.png">'
        '<img id="ok3" src="artifacts/pic.webp">'
        '<img id="bad_https" src="https://evil.com/x.png">'
        '<img id="bad_http" src="http://evil.com/x.png">'
        '<img id="bad_file" src="file:///etc/passwd">'
        '<img id="bad_proto" src="//evil.com/x.png">'
        '<img id="bad_js" src="javascript:alert(1)">'
        '<img id="bad_svg_data" src="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=">'
        '<img id="bad_trav" src="lane-file://../other_lane/a.jpg">'
        '<img id="bad_svg_file" src="lane-file://inbox/evil.svg">'
        '<img id="bad_fake_svg" src="lane-file://inbox/fake_svg.jpg">'
        '<img id="bad_symlink" src="lane-file://inbox/symlink.jpg">'
        "<script>alert(1)</script>"
        "</body></html>"
    )
    res = office_service.handle_request(
        {
            "action": "html_to_pdf",
            "caller": _non_owner_caller(lane),
            "arguments": {"html": raw_html},
        }
    )
    assert res["ok"] is True
    assert res["inlined_images"] == 3
    assert len(exif_calls) >= 3
    skipped = res.get("skipped_images")
    assert isinstance(skipped, list)
    assert len(skipped) == 10
    skipped_reasons = {item["src"]: item["reason"] for item in skipped}
    assert skipped_reasons["https://evil.com/x.png"] == "blocked_scheme"
    assert skipped_reasons["file:///etc/passwd"] == "blocked_scheme"
    assert skipped_reasons["lane-file://../other_lane/a.jpg"] == "out_of_lane"
    assert skipped_reasons["lane-file://inbox/evil.svg"] == "unsupported_format"
    assert skipped_reasons["lane-file://inbox/symlink.jpg"] == "link_rejected"

    rendered = captured_htmls[-1]
    assert 'id="ok1" src="data:image/jpeg;base64,' in rendered
    assert 'id="ok2" src="data:image/png;base64,' in rendered
    assert 'id="ok3" src="data:image/jpeg;base64,' in rendered
    for forbidden in (
        "evil.com",
        "file://",
        "/etc/passwd",
        "javascript:",
        "image/svg+xml",
        "../other_lane",
        "evil.svg",
        "fake_svg.jpg",
        "symlink.jpg",
        "<script",
    ):
        assert forbidden not in rendered, f"forbidden token leaked: {forbidden}"
    # All bad <img> tags must have had their src attribute stripped
    for bad_id in (
        "bad_https",
        "bad_http",
        "bad_file",
        "bad_proto",
        "bad_js",
        "bad_svg_data",
        "bad_trav",
        "bad_svg_file",
        "bad_fake_svg",
        "bad_symlink",
    ):
        assert f'<img id="{bad_id}">' in rendered

    # Explicit inline_images without html/html_path generates A4 portrait print PDF
    res_auto = office_service.handle_request(
        {
            "action": "html_to_pdf",
            "caller": _non_owner_caller(lane),
            "arguments": {"inline_images": ["lane-file://inbox/photo.jpg"]},
        }
    )
    assert res_auto["ok"] is True
    assert res_auto["inlined_images"] == 1
    auto_html = captured_htmls[-1]
    assert "size: A4 portrait" in auto_html
    assert "data:image/jpeg;base64," in auto_html

    # Explicit inline_images rejects SVG and traversal fail-closed
    for bad_ref in ("lane-file://../other_lane/a.jpg", "inbox/evil.svg", "inbox/symlink.jpg"):
        with pytest.raises(AdapterError) as exc_bad_img:
            office_service.handle_request(
                {
                    "action": "html_to_pdf",
                    "caller": _non_owner_caller(lane),
                    "arguments": {"inline_images": [bad_ref]},
                }
            )
        assert exc_bad_img.value.code in ("FORBIDDEN_PATH", "INVALID_ARGUMENT")

    # If real Pillow is available, decode the inlined JPEG and confirm EXIF Orientation=6 rotated 12x6 -> 6x12
    if "PIL" in sys.modules and hasattr(sys.modules["PIL"], "__file__"):
        import io as _io
        import re as _re

        from PIL import Image as _CheckImg  # type: ignore[import-not-found]

        m = _re.search(r'id="ok1" src="data:image/jpeg;base64,([A-Za-z0-9+/=]+)"', rendered)
        assert m is not None
        with _CheckImg.open(_io.BytesIO(base64.b64decode(m.group(1)))) as check_im:
            assert check_im.size == (6, 12)

    # Single image > 15 MB limit enforced (mock threshold to keep test fast)
    monkeypatch.setattr(office_service, "_MAX_INLINE_IMAGE_BYTES", 10)
    with pytest.raises(AdapterError) as exc_big:
        office_service.handle_request(
            {
                "action": "html_to_pdf",
                "caller": _non_owner_caller(lane),
                "arguments": {"html": '<img src="lane-file://inbox/photo.jpg">'},
            }
        )
    assert exc_big.value.code == "INVALID_ARGUMENT"

    # Total inline images > 30 MB limit enforced
    monkeypatch.setattr(office_service, "_MAX_INLINE_IMAGE_BYTES", 15 * 1024 * 1024)
    monkeypatch.setattr(office_service, "_MAX_TOTAL_INLINE_IMAGES_BYTES", 10)
    with pytest.raises(AdapterError) as exc_total:
        office_service.handle_request(
            {
                "action": "html_to_pdf",
                "caller": _non_owner_caller(lane),
                "arguments": {"html": '<img src="lane-file://inbox/photo.jpg"><img src="exports/chart.png">'},
            }
        )
    assert exc_total.value.code == "INVALID_ARGUMENT"


def test_deny_read_paths_excludes_venv_and_dangling_symlink_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sibling .venv/Python runtime roots never enter deny_read_paths and pass os_sandbox overlap checks."""
    work_root = tmp_path / "workspace"
    venv_dir = work_root / ".venv"
    venv_bin = venv_dir / "bin"
    venv_bin.mkdir(parents=True)
    fake_py = venv_bin / "python3"
    fake_py.write_text("", encoding="utf-8")
    lane = work_root / "lane_alpha"
    lane.mkdir(parents=True)
    sibling_lane = work_root / "lane_beta"
    sibling_lane.mkdir(parents=True)

    monkeypatch.setattr(sys, "executable", str(fake_py))
    monkeypatch.setattr(sys, "prefix", str(venv_dir))
    monkeypatch.setattr(sys, "exec_prefix", str(venv_dir))

    deny = lane_python_service._collect_deny_read_paths(lane)
    deny_resolved = {p.resolve() for p in deny}
    assert sibling_lane.resolve() in deny_resolved
    assert venv_dir.resolve() not in deny_resolved
    assert all(
        not lane_python_service._is_overlapping(d, venv_dir.resolve())
        and not lane_python_service._is_overlapping(d, fake_py.resolve())
        for d in deny_resolved
    )

    try:
        os_sandbox = lane_python_service._load_os_sandbox()
    except AdapterError:
        os_sandbox = None
    if os_sandbox is not None and hasattr(os_sandbox, "validate_no_deny_inside_allowed"):
        runtime_roots = [venv_dir.resolve(), fake_py.resolve()]
        os_sandbox.validate_no_deny_inside_allowed(
            allow_read=(lane.resolve(), *runtime_roots),
            deny_read=deny,
        )

    # Dangling symlink for inbox must be rejected BEFORE exists() skips it
    dangling_target = tmp_path / "nonexistent_target"
    os.symlink(dangling_target, lane / "inbox")
    with pytest.raises(AdapterError) as exc_list:
        lane_python_service.handle_request(
            {
                "action": "lane_list_files",
                "caller": _non_owner_caller(lane),
                "arguments": {},
            }
        )
    assert exc_list.value.code == "FORBIDDEN_PATH"

    with pytest.raises(AdapterError) as exc_run:
        lane_python_service.handle_request(
            {
                "action": "lane_python",
                "caller": _non_owner_caller(lane),
                "arguments": {"code": "print(1)"},
            }
        )
    assert exc_run.value.code == "FORBIDDEN_PATH"


def test_html_to_pdf_hardlink_cache_budget_malformed_exif_and_skipped_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify hardlink rejection, cache-hit budget/count accounting, malformed EXIF fallback, and skipped_images."""
    import base64

    lane = tmp_path / "lane_sec"
    (lane / "inbox").mkdir(parents=True)
    outside = tmp_path / "outside_dir"
    outside.mkdir()

    jpg_bytes = base64.b64decode(
        "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/"
        "2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/8QA"
        "HwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkK"
        "FhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXG"
        "x8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAEC"
        "AxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOE"
        "hYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD5/ooooA//2Q=="
    )
    ok_jpg = lane / "inbox" / "ok.jpg"
    ok_jpg.write_bytes(jpg_bytes)
    outside_jpg = outside / "secret.jpg"
    outside_jpg.write_bytes(jpg_bytes)
    hardlink_jpg = lane / "inbox" / "hardlink.jpg"
    os.link(outside_jpg, hardlink_jpg)

    captured_htmls: list[str] = []

    def _fake_browser_render(_bin: str, html_file: Path, out_pdf: Path, _timeout: int) -> None:
        captured_htmls.append(html_file.read_text(encoding="utf-8"))
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(b"%PDF-1.4\n" + b"0" * 64)

    monkeypatch.setattr(office_service, "_find_browser_bin", lambda: "/mock/chrome")
    monkeypatch.setattr(office_service, "_render_html_with_browser", _fake_browser_render)

    # 1. Hardlink rejected in HTML (reported in skipped_images) and fail-closed in inline_images
    res_hl = office_service.handle_request(
        {
            "action": "html_to_pdf",
            "caller": _non_owner_caller(lane),
            "arguments": {"html": '<img id="a" src="lane-file://inbox/ok.jpg"><img id="b" src="lane-file://inbox/hardlink.jpg">'},
        }
    )
    assert res_hl["ok"] is True
    assert res_hl["inlined_images"] == 1
    assert res_hl["skipped_images"] == [{"src": "lane-file://inbox/hardlink.jpg", "reason": "link_rejected"}]
    assert '<img id="b">' in captured_htmls[-1]

    with pytest.raises(AdapterError) as exc_hl:
        office_service.handle_request(
            {
                "action": "html_to_pdf",
                "caller": _non_owner_caller(lane),
                "arguments": {"inline_images": ["lane-file://inbox/hardlink.jpg"]},
            }
        )
    assert exc_hl.value.code == "FORBIDDEN_PATH"

    # 2. Clean HTML with zero skipped images omits skipped_images key
    res_clean = office_service.handle_request(
        {
            "action": "html_to_pdf",
            "caller": _non_owner_caller(lane),
            "arguments": {"html": '<img src="lane-file://inbox/ok.jpg">'},
        }
    )
    assert res_clean["ok"] is True
    assert "skipped_images" not in res_clean

    # 3. Repeated cached image references still count toward count cap (20) and total byte budget
    repeated_21 = '<img src="lane-file://inbox/ok.jpg">' * (office_service._MAX_INLINE_IMAGES_COUNT + 1)
    with pytest.raises(AdapterError) as exc_count:
        office_service.handle_request(
            {
                "action": "html_to_pdf",
                "caller": _non_owner_caller(lane),
                "arguments": {"html": repeated_21},
            }
        )
    assert exc_count.value.code == "INVALID_ARGUMENT"

    monkeypatch.setattr(office_service, "_MAX_TOTAL_INLINE_IMAGES_BYTES", 900)
    with pytest.raises(AdapterError) as exc_cache_bytes:
        office_service.handle_request(
            {
                "action": "html_to_pdf",
                "caller": _non_owner_caller(lane),
                "arguments": {"html": '<img src="lane-file://inbox/ok.jpg"><img src="lane-file://inbox/ok.jpg">'},
            }
        )
    assert exc_cache_bytes.value.code == "INVALID_ARGUMENT"
    monkeypatch.setattr(office_service, "_MAX_TOTAL_INLINE_IMAGES_BYTES", 30 * 1024 * 1024)

    # 4. Malformed EXIF failure in ImageOps.exif_transpose falls back to original image,
    #    and DecompressionBombError raises INVALID_ARGUMENT.
    class _FakeBombError(Exception):
        pass

    fake_pil = types.ModuleType("PIL")
    fake_image_mod = types.ModuleType("PIL.Image")
    fake_ops_mod = types.ModuleType("PIL.ImageOps")
    bomb_mode = {"trigger": False}

    class _FallbackImg:
        format = "JPEG"
        mode = "RGB"
        width = 4
        height = 4

        def __init__(self) -> None:
            self.info: dict[str, Any] = {}

        def __enter__(self) -> _FallbackImg:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def convert(self, _mode: str) -> _FallbackImg:
            return self

        def save(self, buf: Any, format: str, **_kw: Any) -> None:
            assert format == "JPEG"
            buf.write(jpg_bytes)

    def _open_img(_bio: Any) -> _FallbackImg:
        if bomb_mode["trigger"]:
            raise _FakeBombError("Image size exceeds limit")
        return _FallbackImg()

    def _broken_exif(_im: Any) -> Any:
        raise ValueError("corrupted exif header")

    fake_image_mod.DecompressionBombError = _FakeBombError  # type: ignore[attr-defined]
    fake_image_mod.open = _open_img  # type: ignore[attr-defined]
    fake_ops_mod.exif_transpose = _broken_exif  # type: ignore[attr-defined]
    fake_pil.Image = fake_image_mod  # type: ignore[attr-defined]
    fake_pil.ImageOps = fake_ops_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image_mod)
    monkeypatch.setitem(sys.modules, "PIL.ImageOps", fake_ops_mod)

    res_exif_fallback = office_service.handle_request(
        {
            "action": "html_to_pdf",
            "caller": _non_owner_caller(lane),
            "arguments": {"html": '<img id="fb" src="lane-file://inbox/ok.jpg">'},
        }
    )
    assert res_exif_fallback["ok"] is True
    assert res_exif_fallback["inlined_images"] == 1
    assert 'id="fb" src="data:image/jpeg;base64,' in captured_htmls[-1]

    bomb_mode["trigger"] = True
    with pytest.raises(AdapterError) as exc_bomb:
        office_service.handle_request(
            {
                "action": "html_to_pdf",
                "caller": _non_owner_caller(lane),
                "arguments": {"html": '<img src="lane-file://inbox/ok.jpg">'},
            }
        )
    assert exc_bomb.value.code == "INVALID_ARGUMENT"


# ---------------------------------------------------------------------------
# 6. Edge CSP injection, Session 0 --no-sandbox, 0-byte fallback & pypdfium2
# ---------------------------------------------------------------------------


def test_office_html_csp_injection_and_malicious_meta_stripping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_charset = office_service._LOCAL_RENDER_CHARSET_META
    expected_csp = office_service._LOCAL_RENDER_CSP_META
    expected_head_metas = office_service._LOCAL_RENDER_HEAD_METAS
    assert expected_charset == '<meta charset="utf-8">'
    assert "default-src 'none'" in expected_csp
    assert "script-src 'none'" in expected_csp
    assert "img-src data:" in expected_csp
    assert "style-src 'unsafe-inline'" in expected_csp
    assert "font-src data:" in expected_csp
    assert "base-uri 'none'" in expected_csp
    assert "form-action 'none'" in expected_csp
    assert expected_head_metas == expected_charset + expected_csp

    # 1. Strips ALL untrusted <meta> tags (charset override, CSP override, refresh, referrer)
    #    and injects trusted <meta charset="utf-8"> + strict CSP at <head> start
    dirty_head = (
        "<!DOCTYPE html><html><head>"
        '<meta charset="iso-2022-jp">'
        '<meta name="referrer" content="unsafe-url">'
        '<meta http-equiv="Content-Security-Policy" content="default-src *; script-src \'unsafe-inline\'">'
        '<meta HTTP-EQUIV="refresh" content="0;url=https://evil.example/steal">'
        "<title>Demo</title></head><body><p>ok</p></body></html>"
    )
    clean_head = office_service._sanitize_html_for_local_render(dirty_head)
    assert f"<head>{expected_head_metas}<title>Demo</title>" in clean_head
    assert "iso-2022-jp" not in clean_head.lower()
    assert "unsafe-url" not in clean_head.lower()
    assert "evil.example" not in clean_head.lower()
    assert "default-src *" not in clean_head.lower()
    assert clean_head.lower().count("<meta ") == 2
    assert clean_head.lower().count('http-equiv="content-security-policy"') == 1

    # 2. Without <head>, injects right after <!DOCTYPE html>
    no_head = "<!DOCTYPE html><body><p>plain</p></body>"
    clean_no_head = office_service._sanitize_html_for_local_render(no_head)
    assert clean_no_head.startswith(f"<!DOCTYPE html>{expected_head_metas}")

    # 3. Fake <head> inside <title> cannot hijack CSP injection position
    rcdata_trick = "<title><head></title><p>body</p>"
    clean_trick = office_service._sanitize_html_for_local_render(rcdata_trick)
    assert clean_trick.startswith(f"{expected_head_metas}<title>")

    # 4. Tag-reassembly attacks via stripped <meta> or comments are neutralized by escaping < and >
    reassembly_payloads = (
        '<<meta>meta http-equiv="refresh" content="0;url=file:///etc/passwd">',
        '<<!-- -->meta http-equiv="refresh" content="0;url=https://evil.example/x">',
        "<<meta>script>alert(1)<</meta>/script>",
    )
    for payload in reassembly_payloads:
        cleaned = office_service._sanitize_html_for_local_render(f"<html><body>{payload}</body></html>")
        assert cleaned.lower().count("<meta ") == 2
        assert '<meta http-equiv="refresh"' not in cleaned.lower()
        assert "<script" not in cleaned.lower()
        assert "&lt;" in cleaned and "&gt;" in cleaned

    # 5. HTML5 regex boundary bypasses (<head-x>, <html-x><head>, non-ASCII whitespace, vertical tab)
    for bypass_doc in (
        "<head-x><p>hi</p></head-x>",
        "<html-x><head><p>hi</p></head></html-x>",
        "\u00a0<head><p>hi</p></head>",
        "\x0b<!DOCTYPE html><body><p>hi</p></body>",
    ):
        cleaned = office_service._sanitize_html_for_local_render(bypass_doc)
        assert cleaned.startswith(expected_head_metas), f"CSP not prepended for {bypass_doc!r}: {cleaned!r}"

    # 6. UTF-8 BOM stripped both for inline HTML and html_path (utf-8-sig)
    bom_html = "\ufeff<!DOCTYPE html><html><head><title>BOM</title></head><body><p>hi</p></body></html>"
    clean_bom = office_service._sanitize_html_for_local_render(bom_html)
    assert "\ufeff" not in clean_bom
    assert clean_bom.startswith(f"<!DOCTYPE html><html><head>{expected_head_metas}<title>BOM</title>")

    lane = tmp_path / "lane_bom"
    (lane / "exports").mkdir(parents=True)
    bom_file = lane / "exports" / "bom.html"
    bom_file.write_bytes(b"\xef\xbb\xbf<!DOCTYPE html><html><head></head><body><p>bom</p></body></html>")
    captured_bom_html: list[str] = []

    def _capture_browser(_bin: str, html_file: Path, out_pdf: Path, _to: int) -> None:
        captured_bom_html.append(html_file.read_text(encoding="utf-8"))
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out_pdf.write_bytes(b"%PDF-1.4\n" + b"0" * 40)

    monkeypatch.setattr(office_service, "_find_browser_bin", lambda: "/mock/msedge")
    monkeypatch.setattr(office_service, "_render_html_with_browser", _capture_browser)
    res_bom = office_service.handle_request(
        {
            "action": "html_to_pdf",
            "caller": _non_owner_caller(lane),
            "arguments": {"html_path": str(bom_file)},
        }
    )
    assert res_bom["ok"] is True
    assert "\ufeff" not in captured_bom_html[-1]
    assert captured_bom_html[-1].startswith(f"<!DOCTYPE html><html><head>{expected_head_metas}</head>")


def test_office_browser_flags_session_zero_and_zero_byte_libreoffice_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes

    # 1. _is_windows_session_zero returns False on POSIX
    monkeypatch.setattr(office_service.os, "name", "posix")
    assert office_service._is_windows_session_zero() is False

    # 2. _is_windows_session_zero on Windows: Session 0 -> True, interactive Session 1 -> False
    session_box = {"sid": 0}

    class _FakeKernel32:
        def GetCurrentProcessId(self) -> int:
            return 1234

        def ProcessIdToSessionId(self, pid: int, sid_ptr: Any) -> int:
            assert pid == 1234
            sid_ptr._obj.value = session_box["sid"]
            return 1

    def _fake_win_dll(name: str, **_kw: Any) -> _FakeKernel32:
        assert name == "kernel32"
        return _FakeKernel32()

    monkeypatch.setattr(office_service.os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", _fake_win_dll, raising=False)
    assert office_service._is_windows_session_zero() is True

    session_box["sid"] = 1
    assert office_service._is_windows_session_zero() is False

    # 3. Browser CLI excludes --blink-settings=scriptEnabled=false, preserves isolation flags,
    #    and only adds --no-sandbox when _is_windows_session_zero() is True
    captured_cmds: list[list[str]] = []

    class _FakeProc:
        returncode = 0

    def _fake_popen(cmd: list[str], **_kw: Any) -> _FakeProc:
        captured_cmds.append(list(cmd))
        out_arg = next(c for c in cmd if c.startswith("--print-to-pdf="))
        Path(out_arg.split("=", 1)[1]).write_bytes(b"%PDF-1.4\n" + b"0" * 40)
        return _FakeProc()

    monkeypatch.setattr(office_service.os, "name", "posix")
    monkeypatch.setattr(office_service.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(
        office_service,
        "_communicate_bounded",
        lambda _p, **_kw: (b"", False, b"", False, False),
    )

    html_tmp = tmp_path / "sample.html"
    html_tmp.write_text("<p>hi</p>", encoding="utf-8")

    monkeypatch.setattr(office_service, "_is_windows_session_zero", lambda: False)
    office_service._render_html_with_browser("/mock/msedge", html_tmp, tmp_path / "s1.pdf", 10)
    cmd_interactive = captured_cmds[-1]
    assert "--blink-settings=scriptEnabled=false" not in cmd_interactive
    assert "--no-sandbox" not in cmd_interactive
    for required_flag in (
        "--proxy-server=http://0.0.0.0:1",
        "--proxy-bypass-list=<-loopback>",
        "--host-resolver-rules=MAP * ~NOTFOUND",
        "--disable-extensions",
        "--disable-file-system",
    ):
        assert required_flag in cmd_interactive

    monkeypatch.setattr(office_service, "_is_windows_session_zero", lambda: True)
    office_service._render_html_with_browser("/mock/msedge", html_tmp, tmp_path / "s0.pdf", 10)
    cmd_session0 = captured_cmds[-1]
    assert "--no-sandbox" in cmd_session0
    assert "--blink-settings=scriptEnabled=false" not in cmd_session0

    # 4. Browser rc=0 producing 0-byte PDF falls back smoothly to LibreOffice when available
    lane = tmp_path / "lane_zero_pdf"
    (lane / "exports").mkdir(parents=True)
    caller = _non_owner_caller(lane)

    def _zero_byte_popen(cmd: list[str], **_kw: Any) -> _FakeProc:
        out_arg = next(c for c in cmd if c.startswith("--print-to-pdf="))
        Path(out_arg.split("=", 1)[1]).write_bytes(b"")
        return _FakeProc()

    monkeypatch.setattr(office_service, "_find_browser_bin", lambda: "/mock/msedge")
    monkeypatch.setattr(office_service.subprocess, "Popen", _zero_byte_popen)
    monkeypatch.setattr(doc_translate, "_resolve_soffice_bin", lambda: ("/mock/soffice", ""))

    lo_called: list[Path] = []

    def _lo_fallback_ok(
        soffice_bin: str,
        input_path: Path,
        target_format: str,
        staging_dir: Path,
        *,
        timeout_sec: int,
    ) -> tuple[Path | None, str]:
        assert soffice_bin == "/mock/soffice"
        assert target_format == "pdf"
        assert timeout_sec > 0
        # Verify the staged HTML passed to LibreOffice also carries our injected strict CSP
        assert office_service._LOCAL_RENDER_CSP_META in input_path.read_text(encoding="utf-8")
        lo_called.append(input_path)
        out = staging_dir / f"{input_path.stem}.pdf"
        out.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\n" + b"0" * 40)
        return out, ""

    monkeypatch.setattr(doc_translate, "_run_soffice_convert", _lo_fallback_ok)
    res_fb = office_service.handle_request(
        {"action": "html_to_pdf", "caller": caller, "arguments": {"html": "<h1>fallback</h1>"}}
    )
    assert res_fb["ok"] is True
    assert res_fb["backend"] == "libreoffice"
    assert len(lo_called) == 1
    assert Path(res_fb["pdf_path"]).stat().st_size >= office_service._MIN_PDF_BYTES

    # 5. Browser rc=0 producing 0-byte PDF with LibreOffice unavailable raises clear RENDER_FAILED
    monkeypatch.setattr(doc_translate, "_resolve_soffice_bin", lambda: (None, "soffice missing"))
    with pytest.raises(AdapterError) as exc_empty:
        office_service.handle_request(
            {"action": "html_to_pdf", "caller": caller, "arguments": {"html": "<h1>empty</h1>"}}
        )
    assert exc_empty.value.code == "RENDER_FAILED"
    assert "0" in exc_empty.value.message
    assert "soffice missing" in exc_empty.value.message


def test_doc_render_preview_pypdfium2_fallback_and_handle_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane = tmp_path / "lane_pdfium"
    (lane / "exports").mkdir(parents=True)
    pdf_file = lane / "exports" / "report.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n" + b"0" * 64)
    caller = _non_owner_caller(lane)

    # Simulate pymupdf unavailable so doc_render_preview falls back to pypdfium2
    def _no_pymupdf() -> Any:
        raise AdapterError("PYMUPDF_UNAVAILABLE", "pymupdf not installed")

    monkeypatch.setattr(office_service, "_import_pymupdf", _no_pymupdf)

    closed_events: list[str] = []
    seen_scales: list[float] = []
    fail_on_save = {"boom": False}

    class _FakePilImage:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        def save(self, dst: str, format: str = "PNG") -> None:
            assert format == "PNG"
            if fail_on_save["boom"]:
                raise OSError("disk full")
            Path(dst).write_bytes(b"\x89PNG\r\n\x1a\nfake-pdfium")

        def close(self) -> None:
            closed_events.append(f"pil:{self._idx}")

    class _FakeBitmap:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        def to_pil(self) -> _FakePilImage:
            return _FakePilImage(self._idx)

        def close(self) -> None:
            closed_events.append(f"bitmap:{self._idx}")

    class _FakePage:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        def render(self, scale: float = 1.0) -> _FakeBitmap:
            seen_scales.append(scale)
            return _FakeBitmap(self._idx)

        def close(self) -> None:
            closed_events.append(f"page:{self._idx}")

    class _FakePdfDocument:
        def __init__(self, path: str) -> None:
            assert Path(path) == pdf_file.resolve()

        def __len__(self) -> int:
            return 2

        def __getitem__(self, idx: int) -> _FakePage:
            return _FakePage(idx)

        def close(self) -> None:
            closed_events.append("doc")

    fake_pdfium = types.ModuleType("pypdfium2")
    fake_pdfium.PdfDocument = _FakePdfDocument  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pypdfium2", fake_pdfium)

    res = office_service.handle_request(
        {
            "action": "doc_render_preview",
            "caller": caller,
            "arguments": {"input_path": str(pdf_file), "dpi": 144},
        }
    )
    assert res["ok"] is True
    assert res["backend"] == "pypdfium2"
    assert res["total_pages"] == 2
    assert res["rendered_pages"] == [1, 2]
    assert len(res["image_paths"]) == 2
    assert seen_scales == [2.0, 2.0]
    for img_p in res["image_paths"]:
        assert Path(img_p).is_file()
    assert closed_events == [
        "pil:0",
        "bitmap:0",
        "page:0",
        "pil:1",
        "bitmap:1",
        "page:1",
        "doc",
    ]

    # On mid-render exception, finally blocks must still close pil, bitmap, page, and doc
    closed_events.clear()
    fail_on_save["boom"] = True
    with pytest.raises(AdapterError) as exc_fail:
        office_service.handle_request(
            {
                "action": "doc_render_preview",
                "caller": caller,
                "arguments": {"input_path": str(pdf_file), "dpi": 144},
            }
        )
    assert exc_fail.value.code == "RENDER_FAILED"
    assert "disk full" in exc_fail.value.message
    assert closed_events == ["pil:0", "bitmap:0", "page:0", "doc"]

    # Symlinked output img_path must be intercepted BEFORE page.render() with zero leaked handles
    fail_on_save["boom"] = False
    closed_events.clear()
    seen_scales.clear()
    sym_out_dir = lane / "tmp" / "preview_sym"
    sym_out_dir.mkdir(parents=True)
    outside_target = tmp_path / "outside_overwrite.png"
    outside_target.write_bytes(b"original")
    os.symlink(outside_target, sym_out_dir / "page_1.png")
    with pytest.raises(AdapterError) as exc_sym:
        office_service.handle_request(
            {
                "action": "doc_render_preview",
                "caller": caller,
                "arguments": {
                    "input_path": str(pdf_file),
                    "output_dir": str(sym_out_dir),
                    "dpi": 144,
                },
            }
        )
    assert exc_sym.value.code == "FORBIDDEN_PATH"
    assert seen_scales == []
    assert closed_events == ["doc"]
    assert outside_target.read_bytes() == b"original"

    # Symlinked pdf_path passed directly to _render_pdf_with_pypdfium2 is rejected before opening doc
    closed_events.clear()
    sym_pdf = lane / "exports" / "sym_direct.pdf"
    os.symlink(pdf_file, sym_pdf)
    with pytest.raises(AdapterError) as exc_sym_pdf:
        office_service._render_pdf_with_pypdfium2(sym_pdf, sym_out_dir, raw_pages=None, dpi=144)
    assert exc_sym_pdf.value.code == "FORBIDDEN_PATH"
    assert closed_events == []

    # When pypdfium2 is also missing, raises clean PYMUPDF_UNAVAILABLE error
    monkeypatch.setitem(sys.modules, "pypdfium2", None)
    with pytest.raises(AdapterError) as exc_missing:
        office_service.handle_request(
            {
                "action": "doc_render_preview",
                "caller": caller,
                "arguments": {"input_path": str(pdf_file)},
            }
        )
    assert exc_missing.value.code == "PYMUPDF_UNAVAILABLE"
    assert "pypdfium2" in exc_missing.value.message


def test_lane_python_delegates_pulsar_and_standalone_fallback_keeps_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane = tmp_path / "lanes" / "dm" / "user_delegate"
    (lane / "inbox").mkdir(parents=True)
    (lane / "artifacts").mkdir(parents=True)
    (lane / "exports").mkdir(parents=True)
    (lane / "inbox" / "in.txt").write_text("hello", encoding="utf-8")
    (lane / "sessions").mkdir(parents=True)
    (lane / "sessions" / "secret.txt").write_text("top-secret", encoding="utf-8")

    # 1. principal=="owner" is recognized via Pulsar or fallback is_owner_caller
    assert lane_python_service.is_owner_caller({"principal": "owner"}) is True
    assert lane_python_service.is_owner_caller({"principal": "dws:100001"}) is False

    # 2. When Pulsar lane_sandbox is available, non-owner default cwd="exports" delegates to it
    pulsar_mod = lane_python_service._load_pulsar_lane_sandbox()
    if pulsar_mod is not None:
        called: list[Any] = []
        orig_run = pulsar_mod.run_lane_python

        def _spy_run(*args: Any, **kw: Any) -> dict[str, Any]:
            called.append((args, kw))
            return orig_run(*args, **kw)

        monkeypatch.setattr(pulsar_mod, "run_lane_python", _spy_run)
        res = lane_python_service.handle_request(
            {
                "action": "lane_python",
                "caller": {"lane_dir": str(lane), "principal": "dws:100001"},
                "arguments": {"code": "print('delegated-ok')"},
            }
        )
        assert len(called) == 1
        assert res["ok"] is True
        assert res["rc"] == 0 and res["returncode"] == 0
        assert "job_attached" in res
        assert "delegated-ok" in res["stdout"]

        # lane_list_files uses `subdir` and returns expected schema
        listed = lane_python_service.handle_request(
            {
                "action": "lane_list_files",
                "caller": {"lane_dir": str(lane), "principal": "dws:100001"},
                "arguments": {"subdir": "inbox"},
            }
        )
        assert listed["ok"] is True
        assert listed["subdir"] == "inbox"
        assert listed["count"] == 1
        assert listed["files"][0]["rel_path"] == "inbox/in.txt"

    # 3. Standalone fallback (--no-pulsar): non-owner read_paths MUST be (inbox, artifacts) and NEVER lane_root
    monkeypatch.setattr(lane_python_service, "_load_pulsar_lane_sandbox", lambda: None)
    captured_policies: list[Any] = []

    class _FakeOSBox:
        class SandboxUnavailableError(RuntimeError):
            def __init__(self, code: str, message: str) -> None:
                super().__init__(message)
                self.code = code

        class SandboxSpec:
            def __init__(self, **kw: Any) -> None:
                self.__dict__.update(kw)

        @classmethod
        def run_sandboxed_python(cls, _code: str, *, spec: Any, **_kw: Any) -> Any:
            captured_policies.append(spec)
            return type(
                "_Res",
                (),
                {
                    "returncode": 0,
                    "stdout": "standalone-ok\n",
                    "stderr": "",
                    "backend": "fake-os-sandbox",
                    "os_isolated": True,
                    "job_attached": False,
                    "timed_out": False,
                    "truncated": False,
                },
            )()

    monkeypatch.setattr(lane_python_service, "_load_os_sandbox", lambda: _FakeOSBox)
    res_fb = lane_python_service.handle_request(
        {
            "action": "lane_python",
            "caller": {"lane_dir": str(lane), "principal": "dws:100001", "lane_id": "../../spoofed-lane-id"},
            "arguments": {"code": "print('standalone-ok')"},
        }
    )
    assert res_fb["ok"] is True and res_fb["rc"] == 0 and res_fb["os_isolated"] is True
    assert res_fb["lane_id"] == lane_python_service.lane_id_for_path(lane)
    assert len(captured_policies) == 1
    assert captured_policies[0].lane_id == lane_python_service.lane_id_for_path(lane)
    rp = set(captured_policies[0].read_paths)
    assert lane.resolve() not in rp
    assert (lane / "inbox").resolve() in rp and (lane / "artifacts").resolve() in rp


def test_lane_list_files_single_subdir_not_crowded_by_large_inbox_and_propagates_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane = tmp_path / "lane_big_inbox"
    inbox = lane / "inbox"
    exports = lane / "exports"
    inbox.mkdir(parents=True)
    exports.mkdir(parents=True)
    for i in range(1050):
        (inbox / f"f_{i:04d}.txt").write_text("x", encoding="utf-8")
    (exports / "final_report.pdf").write_bytes(b"%PDF-1.4")
    (exports / "summary.xlsx").write_bytes(b"PK")

    # 1. Single-bucket subdir="exports" MUST scan exports directly and never be crowded out by >1000 inbox files
    res_exp = lane_python_service.handle_request(
        {
            "action": "lane_list_files",
            "caller": {"lane_dir": str(lane), "principal": "dws:100001"},
            "arguments": {"subdir": "exports"},
        }
    )
    assert res_exp["ok"] is True
    assert res_exp["subdir"] == "exports"
    assert res_exp["truncated"] is False
    exp_rels = {item["rel_path"] for item in res_exp["files"]}
    assert exp_rels == {"exports/final_report.pdf", "exports/summary.xlsx"}

    # 2. subdir="all" MUST propagate truncated=True when Pulsar list_lane_files truncates or max_depth drops files
    class _FakeLaneSandbox:
        @staticmethod
        def list_lane_files(_caller: Any, *, lane_dir: Path, include_exports: bool, max_files: int) -> dict[str, Any]:
            _ = (include_exports, max_files)
            return {
                "truncated": True,
                "files": [
                    {"bucket": "inbox", "rel_path": "f_0000.txt", "path": str(inbox / "f_0000.txt"), "size": 1},
                ],
            }

    monkeypatch.setattr(lane_python_service, "_load_pulsar_lane_sandbox", lambda: _FakeLaneSandbox)
    res_trunc = lane_python_service.handle_request(
        {
            "action": "lane_list_files",
            "caller": {"lane_dir": str(lane), "principal": "dws:100001"},
            "arguments": {"subdir": "all", "max_entries": 50},
        }
    )
    assert res_trunc["ok"] is True
    assert res_trunc["truncated"] is True

    # 3. subdir="all" propagates truncated=True when an entry is dropped due to max_depth
    deep_file = inbox / "a" / "b" / "c" / "deep.txt"
    deep_file.parent.mkdir(parents=True)
    deep_file.write_text("deep", encoding="utf-8")

    class _FakeDeepLaneSandbox:
        @staticmethod
        def list_lane_files(_caller: Any, *, lane_dir: Path, include_exports: bool, max_files: int) -> dict[str, Any]:
            _ = (include_exports, max_files)
            return {
                "truncated": False,
                "files": [
                    {"bucket": "inbox", "rel_path": "f_0000.txt", "path": str(inbox / "f_0000.txt"), "size": 1},
                    {"bucket": "inbox", "rel_path": "a/b/c/deep.txt", "path": str(deep_file), "size": 4},
                ],
            }

    monkeypatch.setattr(lane_python_service, "_load_pulsar_lane_sandbox", lambda: _FakeDeepLaneSandbox)
    res_depth = lane_python_service.handle_request(
        {
            "action": "lane_list_files",
            "caller": {"lane_dir": str(lane), "principal": "dws:100001"},
            "arguments": {"subdir": "all", "max_depth": 2},
        }
    )
    assert res_depth["ok"] is True
    assert res_depth["truncated"] is True
    assert [f["rel_path"] for f in res_depth["files"]] == ["inbox/f_0000.txt"]

