"""Tests for adapters.office.image_ops (unit, security, regression, CLI, and ToolGatewayServer integration)."""

from __future__ import annotations

import builtins
import io
import json
import math
import os
import stat
import subprocess
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

Image = pytest.importorskip("PIL.Image")
ImageDraw = pytest.importorskip("PIL.ImageDraw")

from adapters.office import image_ops  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _http_json(
    url: str,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _make_shadowed_document(path: Path, *, width: int = 320, height: int = 200) -> Path:
    """Create a synthetic document photo with a strong shadow on the left half and dark text strokes."""
    img = Image.new("RGB", (width, height))
    px = img.load()
    assert px is not None
    for y in range(height):
        for x in range(width):
            paper = int(100 + 140 * (x / float(width - 1)))
            px[x, y] = (paper, paper, max(0, paper - 6))

    draw = ImageDraw.Draw(img)
    for row_y in (40, 80, 120, 160):
        draw.rectangle([20, row_y, 120, row_y + 4], fill=(18, 18, 22))
        draw.rectangle([180, row_y, 290, row_y + 4], fill=(20, 20, 24))
    draw.rectangle([240, 20, 275, 55], outline=(200, 30, 30), width=3)

    img.save(path, format="PNG")
    return path


def _make_quadrant_image(path: Path, *, width: int = 160, height: int = 120) -> Path:
    """Create a 4-color quadrant test image for crop & grid verification."""
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    hw, hh = width // 2, height // 2
    draw.rectangle([0, 0, hw - 1, hh - 1], fill=(220, 40, 40))  # top-left: red
    draw.rectangle([hw, 0, width - 1, hh - 1], fill=(40, 180, 60))  # top-right: green
    draw.rectangle([0, hh, hw - 1, height - 1], fill=(40, 90, 220))  # bottom-left: blue
    draw.rectangle([hw, hh, width - 1, height - 1], fill=(230, 200, 30))  # bottom-right: yellow
    img.save(path, format="PNG")
    return path


def _avg_luma(img: Image.Image, box: tuple[int, int, int, int]) -> float:
    crop = img.crop(box).convert("L")
    data = list(crop.getdata())
    return sum(data) / float(len(data))


# ---------------------------------------------------------------------------
# 1. CLI --describe / --invoke / exit codes / CJK paths / stdout isolation
# ---------------------------------------------------------------------------


def test_cli_describe_invoke_cjk_and_exit_codes(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-m", "adapters.office.image_ops", "--describe"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    manifest = json.loads(proc.stdout)
    names = [t["name"] for t in manifest["tools"]]
    assert names == ["image_cutout", "image_clean_scan", "image_grid_crop", "image_diff"]
    for tool in manifest["tools"]:
        assert tool["action"] == tool["name"]
        assert tool["inputSchema"]["type"] == "object"

    # Non-ASCII / CJK directory & filenames over --invoke stdio
    cjk_dir = tmp_path / "测试目录"
    cjk_dir.mkdir()
    img_a = _make_quadrant_image(cjk_dir / "原图_甲.png")
    img_b = _make_quadrant_image(cjk_dir / "原图_乙.png")
    env = dict(os.environ)
    env["PULSAR_IMAGE_ALLOWED_DIRS"] = str(cjk_dir)
    invoke_payload = {
        "tool": "image_diff",
        "action": "image_diff",
        "arguments": {"image_a": str(img_a), "image_b": str(img_b)},
    }
    proc2 = subprocess.run(
        [sys.executable, "-m", "adapters.office.image_ops", "--invoke"],
        cwd=str(repo_root),
        input=json.dumps(invoke_payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    out = json.loads(proc2.stdout)
    assert out["ok"] is True
    assert out["identical"] is True
    assert out["changed_pixel_pct"] == 0.0

    # Invalid stdin JSON returns exit code 2 + structured JSON error (P1-8)
    proc_bad = subprocess.run(
        [sys.executable, "-m", "adapters.office.image_ops", "--invoke"],
        cwd=str(repo_root),
        input="{not-json",
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc_bad.returncode == 2
    bad_out = json.loads(proc_bad.stdout)
    assert bad_out["ok"] is False
    assert bad_out["code"] == "INVALID_JSON"

    # Unknown CLI flag rejects cleanly with exit code 2 without hanging on stdin (P2-6)
    proc_flag = subprocess.run(
        [sys.executable, "-m", "adapters.office.image_ops", "--unknown-flag"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc_flag.returncode == 2


def test_cli_stdout_isolation_under_noisy_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Noisy prints inside rembg / third-party libs must redirect to stderr, keeping stdout pure JSON (P1-8)."""
    src = _make_quadrant_image(tmp_path / "noisy.png")
    out_file = tmp_path / "noisy_cut.png"

    fake_mod = types.ModuleType("rembg")

    def noisy_remove(img: Image.Image, **_kwargs: Any) -> Image.Image:
        print("NOISY LIBRARY BANNER ON STDOUT!")
        return img.convert("RGBA")

    fake_mod.remove = noisy_remove  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rembg", fake_mod)
    monkeypatch.setenv("PULSAR_IMAGE_ALLOWED_DIRS", str(tmp_path))

    stdin_buf = io.StringIO(
        json.dumps(
            {
                "action": "image_cutout",
                "arguments": {"input_path": str(src), "output_path": str(out_file)},
            }
        )
    )
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin_buf)
    monkeypatch.setattr(sys, "stdout", stdout_buf)
    monkeypatch.setattr(sys, "stderr", stderr_buf)

    rc = image_ops.main(["--invoke"])
    assert rc == 0
    # stdout must parse cleanly as one JSON payload without banner corruption
    parsed = json.loads(stdout_buf.getvalue())
    assert parsed["ok"] is True
    assert "NOISY LIBRARY BANNER ON STDOUT!" in stderr_buf.getvalue()
    assert "NOISY LIBRARY BANNER ON STDOUT!" not in stdout_buf.getvalue()


def test_tool_gateway_from_dict_discovery_and_invocation(tmp_path: Path) -> None:
    PolicyEngine = pytest.importorskip("workflows.aide.policy").PolicyEngine
    ToolGatewayServer = pytest.importorskip("workflows.aide.tool_gateway").ToolGatewayServer
    repo_root = Path(__file__).resolve().parents[1]
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    src = _make_quadrant_image(work_dir / "quad.png")
    grid_out = work_dir / "quad_grid.png"

    signing_key = "image-ops-gw-secret-test"
    gw_cfg = {
        "host": "127.0.0.1",
        "port": 0,
        "signing_key": signing_key,
        "services": {
            "image_ops": {
                "kind": "exec",
                "lock": "image_ops",
                "command": [sys.executable, "-X", "utf8", str(repo_root / "adapters" / "office" / "image_ops.py")],
                "cwd": str(repo_root),
                "discover": True,
                "timeout_sec": 30,
                "env": {
                    "PULSAR_IMAGE_ALLOWED_DIRS": str(work_dir),
                },
            }
        },
    }
    policy = PolicyEngine.from_dict(
        {
            "gateway": {"url": "http://127.0.0.1:0", "signing_key": signing_key},
            "identities": {"alice": {"ids": ["dws:uid_alice"], "roles": ["img_user"]}},
            "locks": {
                "image_ops": {
                    "tools": ["mcp__image_ops__*"],
                    "allow": ["role:img_user"],
                }
            },
        }
    )

    gw = ToolGatewayServer.from_dict(gw_cfg, base_dir=repo_root)
    gw.start()
    try:
        tok = policy.evaluate(
            channel="dws",
            conversation_id="uid_alice",
            chat_type="dm",
            speaker_id="uid_alice",
            run_id="run-img-1",
        ).cap_token

        st, body = _http_json(
            f"{gw.url}/mcp",
            headers={"Authorization": f"Bearer {tok}"},
            body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert st == 200
        discovered = sorted(t["name"] for t in body["result"]["tools"])
        assert discovered == [
            "mcp__image_ops__image_clean_scan",
            "mcp__image_ops__image_cutout",
            "mcp__image_ops__image_diff",
            "mcp__image_ops__image_grid_crop",
        ]

        st2, body2 = _http_json(
            f"{gw.url}/mcp",
            headers={"Authorization": f"Bearer {tok}"},
            body={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "mcp__image_ops__image_grid_crop",
                    "arguments": {
                        "action": "grid",
                        "input_path": str(src),
                        "output_path": str(grid_out),
                        "cols": 4,
                        "rows": 3,
                    },
                },
            },
        )
        assert st2 == 200
        assert body2["result"].get("isError") is not True
        payload = json.loads(body2["result"]["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["cols"] == 4
        assert payload["rows"] == 3
        assert grid_out.exists()
        with Image.open(grid_out) as im:
            assert im.size == (160, 120)

        outside = tmp_path / "outside.png"
        _make_quadrant_image(outside)
        st3, body3 = _http_json(
            f"{gw.url}/mcp",
            headers={"Authorization": f"Bearer {tok}"},
            body={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "mcp__image_ops__image_grid_crop",
                    "arguments": {"action": "grid", "input_path": str(outside)},
                },
            },
        )
        assert st3 == 200
        assert body3["result"]["isError"] is True
        err_payload = json.loads(body3["result"]["content"][0]["text"])
        assert err_payload["ok"] is False
        assert err_payload["code"] == "PATH_NOT_ALLOWED"
    finally:
        gw.stop()


# ---------------------------------------------------------------------------
# 2. image_cutout (mocked rembg, model allowlist, offline mode, empty mask, env restore)
# ---------------------------------------------------------------------------


def _install_fake_rembg(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[dict[str, Any]],
    *,
    empty_alpha: bool = False,
    new_session_error: Exception | None = None,
    has_new_session: bool = True,
) -> None:
    fake_mod = types.ModuleType("rembg")

    def fake_new_session(model_name: str) -> dict[str, str]:
        if new_session_error is not None:
            raise new_session_error
        return {"model": model_name}

    def fake_remove(img: Image.Image, **kwargs: Any) -> Image.Image:
        calls.append({"size": img.size, "u2net_home": os.environ.get("U2NET_HOME"), "kwargs": dict(kwargs)})
        w, h = img.size
        rgba = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        if not empty_alpha:
            draw = ImageDraw.Draw(rgba)
            draw.rectangle([25, 20, 74, 59], fill=(30, 120, 220, 255))
        return rgba

    if has_new_session:
        fake_mod.new_session = fake_new_session  # type: ignore[attr-defined]
    fake_mod.remove = fake_remove  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rembg", fake_mod)


def test_image_cutout_variants_model_dir_and_env_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    _install_fake_rembg(monkeypatch, calls)

    monkeypatch.setenv("U2NET_HOME", "/original/u2net_home")
    src = tmp_path / "product.png"
    Image.new("RGB", (100, 80), (180, 180, 180)).save(src)
    model_dir = tmp_path / "models_cache"
    env = {
        "PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path),
        "PULSAR_REMBG_MODEL_DIR": str(model_dir),
    }

    # Transparent PNG + U2NET_HOME passed inside call & restored afterward (P1-7)
    out_trans = tmp_path / "cut_trans.png"
    res_t = image_ops.invoke_action(
        action="image_cutout",
        arguments={"input_path": str(src), "output_path": str(out_trans), "background": "transparent"},
        env=env,
    )
    assert res_t["ok"] is True
    assert res_t["empty_subject"] is False
    assert res_t["cropped"] is False
    assert res_t["model_cache_dir"] == str(model_dir)
    assert calls[-1]["u2net_home"] == str(model_dir)
    assert os.environ.get("U2NET_HOME") == "/original/u2net_home"
    with Image.open(out_trans) as im:
        assert im.mode == "RGBA"
        assert im.size == (100, 80)
        assert im.getpixel((0, 0))[3] == 0
        assert im.getpixel((50, 40)) == (30, 120, 220, 255)

    # White background + crop_to_subject + padding_pct
    out_white = tmp_path / "cut_white.png"
    res_w = image_ops.invoke_action(
        action="image_cutout",
        arguments={
            "input_path": str(src),
            "output_path": str(out_white),
            "background": "white",
            "crop_to_subject": True,
            "padding_pct": 0.1,
        },
        env=env,
    )
    assert res_w["ok"] is True
    assert res_w["cropped"] is True
    assert res_w["empty_subject"] is False
    assert res_w["subject_bbox"] == [25, 20, 75, 60]
    assert res_w["output_size"] == [60, 50]
    with Image.open(out_white) as im:
        assert im.mode == "RGB"
        assert im.getpixel((0, 0)) == (255, 255, 255)
        assert im.getpixel((30, 25)) == (30, 120, 220)

    # Custom hex background #123456 + non-default allowlisted model + alpha_matting
    out_hex = tmp_path / "cut_hex.png"
    res_h = image_ops.invoke_action(
        action="image_cutout",
        arguments={
            "input_path": str(src),
            "output_path": str(out_hex),
            "background": "#123456",
            "model": "isnet-general-use",
            "alpha_matting": True,
        },
        env=env,
    )
    assert res_h["ok"] is True
    assert calls[-1]["kwargs"]["alpha_matting"] is True
    assert calls[-1]["kwargs"]["session"] == {"model": "isnet-general-use"}
    with Image.open(out_hex) as im:
        assert im.mode == "RGB"
        assert im.getpixel((0, 0)) == (0x12, 0x34, 0x56)
        assert im.getpixel((50, 40)) == (30, 120, 220)

    # Default output_path pre-validation prevents expensive rembg call when default output exists (P2-4)
    default_out = tmp_path / "product_cutout.png"
    Image.new("RGB", (10, 10), (0, 0, 0)).save(default_out)
    before_calls = len(calls)
    res_pre = image_ops.invoke_action(
        action="image_cutout",
        arguments={"input_path": str(src)},
        env=env,
    )
    assert res_pre["ok"] is False
    assert res_pre["code"] == "OUTPUT_EXISTS"
    assert len(calls) == before_calls

    # Transparent background to .jpg must be rejected
    res_jpg = image_ops.invoke_action(
        action="image_cutout",
        arguments={
            "input_path": str(src),
            "output_path": str(tmp_path / "bad.jpg"),
            "background": "transparent",
        },
        env=env,
    )
    assert res_jpg["ok"] is False
    assert res_jpg["code"] == "INVALID_ARGUMENT"


def test_image_cutout_empty_mask_model_hardening_and_offline_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "item.png"
    Image.new("RGB", (80, 60), (200, 200, 200)).save(src)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    base_env = {"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path), "PULSAR_REMBG_MODEL_DIR": str(cache_dir)}

    # Empty alpha mask -> empty_subject=True, cropped=False (P2-2)
    calls: list[dict[str, Any]] = []
    _install_fake_rembg(monkeypatch, calls, empty_alpha=True)
    out_empty = tmp_path / "empty_mask.png"
    res_empty = image_ops.invoke_action(
        action="image_cutout",
        arguments={"input_path": str(src), "output_path": str(out_empty), "crop_to_subject": True},
        env=base_env,
    )
    assert res_empty["ok"] is True
    assert res_empty["empty_subject"] is True
    assert res_empty["cropped"] is False
    assert res_empty["subject_bbox"] is None

    # Unsafe / unknown models rejected before calling rembg (P0-4)
    for bad_model in ("..", ".", "../evil", ".hidden", "foo/bar", "not-an-allowlisted-model"):
        res_m = image_ops.invoke_action(
            action="image_cutout",
            arguments={"input_path": str(src), "output_path": str(tmp_path / "m.png"), "model": bad_model},
            env=base_env,
        )
        assert res_m["ok"] is False
        assert res_m["code"] == "INVALID_ARGUMENT"

    # rembg.new_session raising exception handled cleanly inside try/except (P0-4)
    _install_fake_rembg(monkeypatch, calls, new_session_error=RuntimeError("onnx load boom"))
    res_err = image_ops.invoke_action(
        action="image_cutout",
        arguments={"input_path": str(src), "output_path": str(tmp_path / "err.png"), "model": "u2netp"},
        env=base_env,
    )
    assert res_err["ok"] is False
    assert res_err["code"] == "CUTOUT_FAILED"
    assert "onnx load boom" in res_err["error"]

    # Missing rembg.new_session fails loudly for non-default model (P0-4)
    _install_fake_rembg(monkeypatch, calls, has_new_session=False)
    res_no_sess = image_ops.invoke_action(
        action="image_cutout",
        arguments={"input_path": str(src), "output_path": str(tmp_path / "nosess.png"), "model": "u2netp"},
        env=base_env,
    )
    assert res_no_sess["ok"] is False
    assert res_no_sess["code"] == "CUTOUT_FAILED"

    # PULSAR_REMBG_OFFLINE=1 fails with MODEL_NOT_CACHED when <model>.onnx missing, passes when present (P0-4)
    _install_fake_rembg(monkeypatch, calls)
    offline_env = dict(base_env)
    offline_env["PULSAR_REMBG_OFFLINE"] = "1"
    res_off_miss = image_ops.invoke_action(
        action="image_cutout",
        arguments={"input_path": str(src), "output_path": str(tmp_path / "off1.png"), "model": "u2net"},
        env=offline_env,
    )
    assert res_off_miss["ok"] is False
    assert res_off_miss["code"] == "MODEL_NOT_CACHED"

    (cache_dir / "u2net.onnx").write_bytes(b"fake-onnx")
    res_off_ok = image_ops.invoke_action(
        action="image_cutout",
        arguments={"input_path": str(src), "output_path": str(tmp_path / "off2.png"), "model": "u2net"},
        env=offline_env,
    )
    assert res_off_ok["ok"] is True


def test_image_cutout_missing_rembg_returns_dependency_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "item.png"
    Image.new("RGB", (64, 64), (200, 200, 200)).save(src)

    monkeypatch.delitem(sys.modules, "rembg", raising=False)
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "rembg" or name.startswith("rembg."):
            raise ImportError("No module named 'rembg'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    res = image_ops.invoke_action(
        action="image_cutout",
        arguments={"input_path": str(src)},
        env={"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)},
    )
    assert res["ok"] is False
    assert res["code"] == "DEPENDENCY_MISSING"
    assert 'pip install "rembg[cpu]" pillow' in res["error"]
    assert res["install_hint"] == 'pip install "rembg[cpu]" pillow'


# ---------------------------------------------------------------------------
# 3. image_clean_scan (Otsu plateau P0-1, shadow removal, deskew, transparent input, 1x5000)
# ---------------------------------------------------------------------------


def test_otsu_threshold_plateau_midpoint_and_clean_two_tone_bw_deskew(tmp_path: Path) -> None:
    """P0-1: Bimodal 0/255 yields 127, 20/240 yields 129, and clean 2-tone bw + deskew preserve ink."""
    img_0_255 = Image.new("L", (100, 100), 255)
    ImageDraw.Draw(img_0_255).rectangle([20, 20, 80, 40], fill=0)
    assert image_ops._otsu_threshold(img_0_255) == 127

    img_20_240 = Image.new("L", (100, 100), 240)
    ImageDraw.Draw(img_20_240).rectangle([20, 20, 80, 40], fill=20)
    assert image_ops._otsu_threshold(img_20_240) == 129

    env = {"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)}
    for label, bg_v, ink_v in (("0_255", 255, 0), ("20_240", 240, 20)):
        doc = Image.new("L", (240, 160), bg_v)
        draw = ImageDraw.Draw(doc)
        for y in (30, 60, 90, 120):
            draw.rectangle([25, y, 215, y + 5], fill=ink_v)
        src = tmp_path / f"twotone_{label}.png"
        doc.save(src)

        out_bw = tmp_path / f"twotone_{label}_bw.png"
        res = image_ops.invoke_action(
            action="image_clean_scan",
            arguments={
                "input_path": str(src),
                "output_path": str(out_bw),
                "mode": "bw",
                "shadow_strength": 0.0,
                "auto_contrast": False,
            },
            env=env,
        )
        assert res["ok"] is True
        assert res["backend"] == "none"  # P2-5
        with Image.open(out_bw) as bw_im:
            # Ink bar stays black (0), background stays white (255)
            assert bw_im.getpixel((50, 32)) == 0
            assert bw_im.getpixel((10, 10)) == 255

    # Tilted clean 0/255 2-tone document deskew detection (P0-1)
    two_tone_base = Image.new("L", (260, 180), 255)
    d = ImageDraw.Draw(two_tone_base)
    for y in (35, 65, 95, 125, 150):
        d.rectangle([30, y, 230, y + 5], fill=0)
    tilted_2t = two_tone_base.rotate(4.0, resample=Image.Resampling.NEAREST, fillcolor=255)
    src_2t = tmp_path / "tilted_2t.png"
    tilted_2t.save(src_2t)
    out_2t = tmp_path / "tilted_2t_clean.png"
    res_d = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={
            "input_path": str(src_2t),
            "output_path": str(out_2t),
            "mode": "bw",
            "shadow_strength": 0.0,
            "auto_contrast": False,
            "deskew": True,
        },
        env=env,
    )
    assert res_d["ok"] is True
    assert -7.0 <= res_d["deskew_angle_deg"] <= -1.5


@pytest.mark.parametrize("force_pillow", [False, True])
def test_image_clean_scan_shadow_removal_color_grayscale_and_extreme_aspect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_pillow: bool
) -> None:
    if force_pillow:
        monkeypatch.delitem(sys.modules, "cv2", raising=False)
        real_import = builtins.__import__

        def block_cv2(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "cv2" or name.startswith("cv2."):
                raise ImportError("No module named 'cv2'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_cv2)

    src = _make_shadowed_document(tmp_path / "doc.png")
    with Image.open(src) as orig:
        orig_shadow_paper = _avg_luma(orig, (10, 10, 80, 32))
        assert orig_shadow_paper < 140.0

    env = {"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)}

    # Color mode
    out_color = tmp_path / f"doc_color_{force_pillow}.png"
    res_c = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(src), "output_path": str(out_color), "mode": "color"},
        env=env,
    )
    assert res_c["ok"] is True
    if force_pillow:
        assert res_c["backend"] == "pillow"
    with Image.open(out_color) as cleaned:
        assert cleaned.mode == "RGB"
        shadow_paper = _avg_luma(cleaned, (10, 10, 80, 32))
        lit_paper = _avg_luma(cleaned, (180, 10, 230, 32))
        shadow_text = _avg_luma(cleaned, (30, 41, 110, 44))
        lit_text = _avg_luma(cleaned, (190, 41, 280, 44))
        assert shadow_paper > orig_shadow_paper + 60.0
        assert shadow_paper > 210.0
        assert lit_paper > 220.0
        assert shadow_text < 90.0
        assert lit_text < 70.0

    # Grayscale mode
    out_gray = tmp_path / f"doc_gray_{force_pillow}.png"
    res_g = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(src), "output_path": str(out_gray), "mode": "grayscale"},
        env=env,
    )
    assert res_g["ok"] is True
    with Image.open(out_gray) as cleaned_g:
        assert cleaned_g.mode == "L"
        assert _avg_luma(cleaned_g, (10, 10, 80, 32)) > 210.0
        assert _avg_luma(cleaned_g, (30, 41, 110, 44)) < 90.0

    # B&W mode
    out_bw = tmp_path / f"doc_bw_{force_pillow}.png"
    res_bw = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(src), "output_path": str(out_bw), "mode": "bw"},
        env=env,
    )
    assert res_bw["ok"] is True
    assert isinstance(res_bw["bw_threshold"], int)
    with Image.open(out_bw) as cleaned_bw:
        uniq = set(cleaned_bw.getdata())
        assert uniq.issubset({0, 255})
        assert 0 in uniq and 255 in uniq

    # Extreme aspect ratio 1x5000 must succeed safely without upscaling short axis (P1-5)
    tall = tmp_path / f"tall_{force_pillow}.png"
    Image.new("RGB", (1, 5000), (140, 140, 140)).save(tall)
    tall_out = tmp_path / f"tall_clean_{force_pillow}.png"
    res_tall = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(tall), "output_path": str(tall_out), "mode": "color"},
        env=env,
    )
    assert res_tall["ok"] is True
    assert res_tall["output_size"] == [1, 5000]


def test_image_clean_scan_transparent_input_composites_onto_white(tmp_path: Path) -> None:
    """P2-6: RGBA input with transparent background must composite onto white, not black."""
    rgba = Image.new("RGBA", (120, 80), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).rectangle([30, 30, 90, 40], fill=(20, 20, 20, 255))
    src = tmp_path / "trans_doc.png"
    rgba.save(src)
    out = tmp_path / "trans_doc_clean.png"
    res = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={
            "input_path": str(src),
            "output_path": str(out),
            "mode": "grayscale",
            "shadow_strength": 0.0,
            "auto_contrast": False,
        },
        env={"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)},
    )
    assert res["ok"] is True
    with Image.open(out) as im:
        assert im.getpixel((5, 5)) == 255
        assert im.getpixel((60, 35)) < 40


# ---------------------------------------------------------------------------
# 4. image_grid_crop (grid, crops, OOB rejection P1-1, strict ranges P2-3, I;16 & CMYK P1-6)
# ---------------------------------------------------------------------------


def test_image_grid_crop_grid_crops_and_special_modes(tmp_path: Path) -> None:
    src = _make_quadrant_image(tmp_path / "quad.png", width=160, height=120)
    env = {"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)}

    # Grid overlay
    grid_out = tmp_path / "grid.png"
    res_g = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={
            "action": "grid",
            "input_path": str(src),
            "output_path": str(grid_out),
            "cols": 4,
            "rows": 4,
            "label_style": "both",
        },
        env=env,
    )
    assert res_g["ok"] is True
    assert res_g["col_labels"] == ["A", "B", "C", "D"]
    assert res_g["row_labels"] == [1, 2, 3, 4]
    with Image.open(grid_out) as im_g, Image.open(src) as im_s:
        assert im_g.size == im_s.size
        assert im_g.convert("RGB").tobytes() != im_s.convert("RGB").tobytes()

    # Normalized crop + 2x upscale
    crop_norm = tmp_path / "crop_norm.png"
    res_n = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={
            "action": "crop",
            "input_path": str(src),
            "output_path": str(crop_norm),
            "norm_box": [0.5, 0.0, 1.0, 0.5],
            "upscale": 2.0,
        },
        env=env,
    )
    assert res_n["ok"] is True
    assert res_n["crop_box_px"] == [80, 0, 160, 60]
    assert res_n["output_size"] == [160, 120]
    with Image.open(crop_norm) as im_n:
        r, g, b = im_n.convert("RGB").getpixel((80, 60))
        assert g > 150 and r < 80 and b < 90

    # Pixel crop via x/y/w/h + max valid upscale=4.0
    crop_px = tmp_path / "crop_px.png"
    res_p = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={
            "action": "crop",
            "input_path": str(src),
            "output_path": str(crop_px),
            "x": 10,
            "y": 70,
            "w": 40,
            "h": 30,
            "upscale": 4.0,
        },
        env=env,
    )
    assert res_p["ok"] is True
    assert res_p["output_size"] == [160, 120]
    with Image.open(crop_px) as im_p:
        r, g, b = im_p.convert("RGB").getpixel((80, 60))
        assert b > 180 and r < 80

    # Cell crop + pixel_box array
    crop_cell = tmp_path / "crop_cell.png"
    res_cell = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "crop", "input_path": str(src), "output_path": str(crop_cell), "cell": "D4", "cols": 4, "rows": 4},
        env=env,
    )
    assert res_cell["ok"] is True
    assert res_cell["crop_box_px"] == [120, 90, 160, 120]

    crop_arr = tmp_path / "crop_arr.png"
    res_arr = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "crop", "input_path": str(src), "output_path": str(crop_arr), "pixel_box": [5, 5, 30, 20]},
        env=env,
    )
    assert res_arr["ok"] is True
    assert res_arr["output_size"] == [30, 20]

    # P1-6: I;16 PNG and CMYK JPEG inputs must crop, upscale (LANCZOS), and save to PNG cleanly
    i16_path = tmp_path / "depth16.png"
    Image.new("I;16", (60, 40), 32768).save(i16_path, format="PNG")
    i16_out = tmp_path / "depth16_crop.png"
    res_i16 = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "crop", "input_path": str(i16_path), "output_path": str(i16_out), "pixel_box": [10, 10, 20, 20], "upscale": 2.0},
        env=env,
    )
    assert res_i16["ok"] is True
    assert res_i16["output_size"] == [40, 40]
    with Image.open(i16_out) as im16:
        assert im16.size == (40, 40)
        assert 120 <= im16.convert("L").getpixel((20, 20)) <= 135

    cmyk_path = tmp_path / "print.jpg"
    Image.new("CMYK", (60, 40), (0, 255, 255, 0)).save(cmyk_path, format="JPEG")
    cmyk_out = tmp_path / "print_crop.png"
    res_cmyk = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "crop", "input_path": str(cmyk_path), "output_path": str(cmyk_out), "pixel_box": [5, 5, 30, 20], "upscale": 2.0},
        env=env,
    )
    assert res_cmyk["ok"] is True
    assert res_cmyk["output_size"] == [60, 40]
    with Image.open(cmyk_out) as im_cmyk:
        assert im_cmyk.mode == "RGB"


def test_image_grid_crop_oob_boxes_and_strict_range_rejection(tmp_path: Path) -> None:
    """P1-1 & P2-3: OOB boxes, inverted boxes, invalid cells, and out-of-range params reject explicitly."""
    src = _make_quadrant_image(tmp_path / "bounds.png", width=100, height=80)
    env = {"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)}

    bad_cases: list[dict[str, Any]] = [
        # Completely out-of-bounds pixel_box -> must NOT collapse to 1x1 corner
        {"action": "crop", "input_path": str(src), "pixel_box": [500, 500, 50, 50]},
        {"action": "crop", "input_path": str(src), "x": 100, "y": 0, "w": 20, "h": 20},
        {"action": "crop", "input_path": str(src), "x": 0, "y": 80, "w": 20, "h": 20},
        # Inverted norm_box
        {"action": "crop", "input_path": str(src), "norm_box": [0.8, 0.2, 0.2, 0.8]},
        {"action": "crop", "input_path": str(src), "norm_box": [0.2, 0.7, 0.6, 0.3]},
        # Invalid cells
        {"action": "crop", "input_path": str(src), "cell": "Z9", "cols": 4, "rows": 4},
        {"action": "crop", "input_path": str(src), "cell": "A0", "cols": 4, "rows": 4},
        {"action": "crop", "input_path": str(src), "cell": "not_a_cell"},
        # Out-of-range grid divisions / upscale / line_opacity (P2-3: no silent clamping)
        {"action": "grid", "input_path": str(src), "cols": 30},
        {"action": "grid", "input_path": str(src), "rows": 27},
        {"action": "grid", "input_path": str(src), "cols": 0},
        {"action": "grid", "input_path": str(src), "line_opacity": 1.5},
        {"action": "grid", "input_path": str(src), "line_opacity": 0.01},
        {"action": "crop", "input_path": str(src), "norm_box": [0.0, 0.0, 0.5, 0.5], "upscale": 10.0},
        {"action": "crop", "input_path": str(src), "norm_box": [0.0, 0.0, 0.5, 0.5], "upscale": 0.5},
    ]
    for args in bad_cases:
        res = image_ops.invoke_action(action="image_grid_crop", arguments=args, env=env)
        assert res["ok"] is False, f"expected failure for {args}"
        assert res["code"] == "INVALID_ARGUMENT", f"unexpected code for {args}: {res}"

    # Also verify padding_pct > 0.5 is rejected in image_cutout (P2-3)
    res_pad = image_ops.invoke_action(
        action="image_cutout",
        arguments={"input_path": str(src), "padding_pct": 0.8},
        env=env,
    )
    assert res_pad["ok"] is False
    assert res_pad["code"] == "INVALID_ARGUMENT"


# ---------------------------------------------------------------------------
# 5. image_diff (alpha-aware P0-2, wide-vs-tall pad P1-2, extreme aspect P1-5)
# ---------------------------------------------------------------------------


def test_image_diff_identical_modified_alpha_and_wide_vs_tall(tmp_path: Path) -> None:
    env = {"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)}
    a_path = tmp_path / "a.png"
    b_same = tmp_path / "b_same.png"
    b_mod = tmp_path / "b_mod.png"

    base = Image.new("RGB", (100, 80), (240, 240, 240))
    base.save(a_path)
    base.save(b_same)

    mod = base.copy()
    ImageDraw.Draw(mod).rectangle([20, 20, 39, 39], fill=(20, 20, 20))  # 20x20 = 400 / 8000 = 5.0%
    mod.save(b_mod)

    # Identical
    res_eq = image_ops.invoke_action(
        action="image_diff",
        arguments={"image_a": str(a_path), "image_b": str(b_same)},
        env=env,
    )
    assert res_eq["ok"] is True
    assert res_eq["identical"] is True
    assert res_eq["alpha_compared"] is False
    assert res_eq["changed_pixel_pct"] == 0.0
    assert res_eq["mean_abs_diff"] == 0.0
    assert res_eq["max_diff"] == 0
    assert res_eq["diff_bbox"] is None

    # Modified region + side-by-side red diff overlay
    diff_png = tmp_path / "diff_strip.png"
    res_mod = image_ops.invoke_action(
        action="image_diff",
        arguments={"image_a": str(a_path), "image_b": str(b_mod), "output_path": str(diff_png)},
        env=env,
    )
    assert res_mod["ok"] is True
    assert res_mod["identical"] is False
    assert abs(res_mod["changed_pixel_pct"] - 5.0) < 0.01
    assert res_mod["max_diff"] == 220
    assert res_mod["diff_bbox"] == [20, 20, 40, 40]
    with Image.open(diff_png) as strip:
        assert strip.size == (100 * 3 + 12, 80 + 22)
        assert strip.getpixel((2 * (100 + 6) + 25, 22 + 25)) == (255, 45, 45)

    # P0-2: Alpha-aware diff — black logo on transparent vs blank transparent (same RGB=0, different A!)
    alpha_blank = tmp_path / "alpha_blank.png"
    alpha_logo = tmp_path / "alpha_logo.png"
    Image.new("RGBA", (60, 60), (0, 0, 0, 0)).save(alpha_blank)
    logo_im = Image.new("RGBA", (60, 60), (0, 0, 0, 0))
    ImageDraw.Draw(logo_im).rectangle([10, 10, 29, 29], fill=(0, 0, 0, 255))  # 400 / 3600 px
    logo_im.save(alpha_logo)

    alpha_strip = tmp_path / "alpha_diff.png"
    res_alpha = image_ops.invoke_action(
        action="image_diff",
        arguments={"image_a": str(alpha_blank), "image_b": str(alpha_logo), "output_path": str(alpha_strip)},
        env=env,
    )
    assert res_alpha["ok"] is True
    assert res_alpha["alpha_compared"] is True
    assert res_alpha["identical"] is False
    assert res_alpha["max_diff"] == 255
    assert res_alpha["changed_pixels"] == 400
    assert res_alpha["diff_bbox"] == [10, 10, 30, 30]
    assert alpha_strip.exists()

    # P0-2: Palette PNG with transparency info
    pal_a = tmp_path / "pal_a.png"
    pal_b = tmp_path / "pal_b.png"
    pa = Image.new("P", (40, 40), 0)
    pa.putpalette([0, 0, 0, 0, 0, 0] + [0] * (254 * 3))
    pa.save(pal_a, transparency=0)
    pb = Image.new("P", (40, 40), 0)
    pb.putpalette([0, 0, 0, 0, 0, 0] + [0] * (254 * 3))
    ImageDraw.Draw(pb).rectangle([5, 5, 14, 14], fill=1)  # index 1 opaque black vs index 0 transparent black
    pb.save(pal_b, transparency=0)

    res_pal = image_ops.invoke_action(
        action="image_diff",
        arguments={"image_a": str(pal_a), "image_b": str(pal_b)},
        env=env,
    )
    assert res_pal["ok"] is True
    assert res_pal["alpha_compared"] is True
    assert res_pal["identical"] is False
    assert res_pal["changed_pixels"] == 100

    # P1-2: Wide (100x50) vs Tall (50x100) pad diff — empty bottom-right quadrant must NOT be marked changed!
    wide_p = tmp_path / "wide.png"
    tall_p = tmp_path / "tall.png"
    Image.new("RGB", (100, 50), (200, 200, 200)).save(wide_p)
    Image.new("RGB", (50, 100), (200, 200, 200)).save(tall_p)
    wt_strip = tmp_path / "wt_diff.png"
    res_wt = image_ops.invoke_action(
        action="image_diff",
        arguments={
            "image_a": str(wide_p),
            "image_b": str(tall_p),
            "align": "pad",
            "pixel_threshold": 0,
            "output_path": str(wt_strip),
        },
        env=env,
    )
    assert res_wt["ok"] is True
    assert res_wt["dimensions_match"] is False
    assert res_wt["identical"] is False
    assert res_wt["union_pixels"] == 7500
    assert res_wt["canvas_pixels"] == 10000
    assert res_wt["changed_pixels"] == 5000
    assert abs(res_wt["changed_pixel_pct"] - 66.6667) < 0.01
    with Image.open(wt_strip) as st_im:
        # Bottom-right empty quadrant (75, 75) in DIFF panel must NOT be red
        br_px = st_im.getpixel((2 * (100 + 6) + 75, 22 + 75))
        assert br_px != (255, 45, 45)
        # Top-right A-only region (75, 25) IS red
        tr_px = st_im.getpixel((2 * (100 + 6) + 75, 22 + 25))
        assert tr_px == (255, 45, 45)

    # P1-5: Extreme aspect ratio 1x5000 diff with visual strip
    s1 = tmp_path / "strip_a.png"
    s2 = tmp_path / "strip_b.png"
    Image.new("RGB", (1, 5000), (100, 100, 100)).save(s1)
    Image.new("RGB", (1, 5000), (100, 100, 100)).save(s2)
    s_out = tmp_path / "strip_out.png"
    res_ext = image_ops.invoke_action(
        action="image_diff",
        arguments={"image_a": str(s1), "image_b": str(s2), "output_path": str(s_out)},
        env=env,
    )
    assert res_ext["ok"] is True
    assert res_ext["identical"] is True
    assert s_out.exists()


# ---------------------------------------------------------------------------
# 6. Security: fail-closed allowlist (P0-3), caller roots, symlink ancestors (P1-9),
#    reparse tags (P1-4), extensions, atomic no-overwrite (P1-3), numeric checks
# ---------------------------------------------------------------------------


def test_security_fail_closed_allowlist_caller_roots_and_unrestricted_opt_out(tmp_path: Path) -> None:
    lane_dir = tmp_path / "lane"
    inbox_dir = tmp_path / "inbox"
    outside = tmp_path / "outside"
    lane_dir.mkdir()
    inbox_dir.mkdir()
    outside.mkdir()
    lane_img = _make_quadrant_image(lane_dir / "a.png")
    outside_img = _make_quadrant_image(outside / "b.png")

    # P0-3: Omitted PULSAR_IMAGE_ALLOWED_DIRS + empty caller -> fail closed (CONFIG_ERROR)
    res_unconf = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(lane_img)},
        env={},
        caller={},
    )
    assert res_unconf["ok"] is False
    assert res_unconf["code"] == "CONFIG_ERROR"

    # Caller lane_dir / inbox_dir allowlist works end-to-end and blocks outside paths
    caller = {"lane_dir": str(lane_dir), "inbox_dir": str(inbox_dir)}
    res_lane_ok = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(lane_img), "output_path": str(inbox_dir / "out.png")},
        env={},
        caller=caller,
    )
    assert res_lane_ok["ok"] is True

    res_caller_esc = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(outside_img)},
        env={},
        caller=caller,
    )
    assert res_caller_esc["ok"] is False
    assert res_caller_esc["code"] == "PATH_NOT_ALLOWED"

    # Explicit PULSAR_IMAGE_ALLOW_UNRESTRICTED=1 opts out cleanly for local CLI use
    res_optout = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(outside_img), "output_path": str(outside / "unr.png")},
        env={"PULSAR_IMAGE_ALLOW_UNRESTRICTED": "1"},
        caller={},
    )
    assert res_optout["ok"] is True


def test_security_lane_dir_overrides_static_allowed_dirs_and_protects_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    robot_inbox = tmp_path / "robot-inbox"
    lanes_root = tmp_path / "lanes"
    own_lane = lanes_root / "group" / "dws__own"
    sibling_lane = lanes_root / "group" / "dws__other"
    (own_lane / "inbox" / "m1").mkdir(parents=True)
    (own_lane / "artifacts").mkdir(parents=True)
    (own_lane / "sessions").mkdir(parents=True)
    sibling_lane.mkdir(parents=True)
    robot_inbox.mkdir(parents=True)

    own_img = _make_quadrant_image(own_lane / "inbox" / "m1" / "a.png")
    sess_img = _make_quadrant_image(own_lane / "sessions" / "s.png")
    sib_img = _make_quadrant_image(sibling_lane / "b.png")
    raw_img = _make_quadrant_image(robot_inbox / "raw.png")

    static_env = f"{robot_inbox};{lanes_root}"
    monkeypatch.setenv("PULSAR_IMAGE_ALLOWED_DIRS", static_env)
    caller = {"lane_dir": str(own_lane), "inbox_dir": ""}

    # Non-owner blocked from robot-inbox, sibling lane, sessions/, and writing into inbox/
    for bad_in in (raw_img, sib_img, sess_img):
        res_bad = image_ops.invoke_action(
            action="image_clean_scan",
            arguments={"input_path": str(bad_in), "output_path": str(own_lane / "artifacts" / "x.png")},
            caller=caller,
        )
        assert res_bad["ok"] is False
        assert res_bad["code"] == "PATH_NOT_ALLOWED"

    res_write_inbox = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(own_img), "output_path": str(own_lane / "inbox" / "m1" / "bad.png")},
        caller=caller,
    )
    assert res_write_inbox["ok"] is False
    assert res_write_inbox["code"] == "PATH_NOT_ALLOWED"

    # Non-owner allowed reading own inbox -> writing own artifacts (and default output redirects to artifacts/)
    res_ok = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(own_img), "output_path": str(own_lane / "artifacts" / "clean.png")},
        caller=caller,
    )
    assert res_ok["ok"] is True
    assert (own_lane / "artifacts" / "clean.png").is_file()

    res_default_ok = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(own_img)},
        caller=caller,
    )
    assert res_default_ok["ok"] is True
    assert Path(res_default_ok["output_path"]).parent == own_lane / "artifacts"

    # Invalid / unsafe lane_dir fails closed even with static env set
    for bad_lane in ("relative/lane", "/", r"D:/a/../b", r"\\?\D:\lane", r"\\server\share\lane"):
        res_bad_lane = image_ops.invoke_action(
            action="image_clean_scan",
            arguments={"input_path": str(raw_img)},
            caller={"lane_dir": bad_lane},
        )
        assert res_bad_lane["ok"] is False
        assert res_bad_lane["code"] == "PATH_NOT_ALLOWED"

    # Empty PULSAR_IMAGE_ALLOWED_DIRS still fails closed even with caller.lane_dir
    monkeypatch.setenv("PULSAR_IMAGE_ALLOWED_DIRS", "   ")
    res_empty_env = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(own_img)},
        caller=caller,
    )
    assert res_empty_env["ok"] is False
    assert res_empty_env["code"] == "CONFIG_ERROR"

    # Owner (empty lane_dir) retains access to static PULSAR_IMAGE_ALLOWED_DIRS
    monkeypatch.setenv("PULSAR_IMAGE_ALLOWED_DIRS", static_env)
    res_owner = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(raw_img), "output_path": str(robot_inbox / "owner_clean.png")},
        caller={},
    )
    assert res_owner["ok"] is True


def test_security_path_traversal_empty_env_and_symlink_ancestor(tmp_path: Path) -> None:
    real_base = tmp_path / "real_base"
    work_dir = real_base / "work"
    outside = tmp_path / "outside"
    work_dir.mkdir(parents=True)
    outside.mkdir()
    img = _make_quadrant_image(work_dir / "ok.png")
    _make_quadrant_image(outside / "secret.png")

    # Traversal via ../
    res_trav = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(work_dir / ".." / ".." / "outside" / "secret.png")},
        env={"PULSAR_IMAGE_ALLOWED_DIRS": str(work_dir)},
    )
    assert res_trav["ok"] is False
    assert res_trav["code"] == "PATH_NOT_ALLOWED"

    # Empty / whitespace / delimiter-only PULSAR_IMAGE_ALLOWED_DIRS always fails closed
    bad_vals = ("", "   ", ";;;") if os.name == "nt" else ("", "   ", ";;:", ":")
    for bad_env_val in bad_vals:
        res_empty = image_ops.invoke_action(
            action="image_grid_crop",
            arguments={"action": "grid", "input_path": str(img)},
            env={"PULSAR_IMAGE_ALLOWED_DIRS": bad_env_val},
        )
        assert res_empty["ok"] is False
        assert res_empty["code"] == "CONFIG_ERROR"

    # P1-9: Symlink strictly ABOVE allowed root works via both symlinked & resolved paths,
    # while a symlink INSIDE allowed root is still blocked!
    parent_link = tmp_path / "parent_link"
    try:
        parent_link.symlink_to(real_base, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable on this platform: {exc}")
    linked_work = parent_link / "work"
    env_linked = {"PULSAR_IMAGE_ALLOWED_DIRS": str(linked_work)}

    res_via_link = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(linked_work / "ok.png"), "output_path": str(linked_work / "g1.png")},
        env=env_linked,
    )
    assert res_via_link["ok"] is True

    res_via_real = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(work_dir / "ok.png"), "output_path": str(work_dir / "g2.png")},
        env=env_linked,
    )
    assert res_via_real["ok"] is True

    # Symlink INSIDE allowed root still rejected
    inner_sym = work_dir / "inner_sym.png"
    inner_sym.symlink_to(outside / "secret.png")
    res_inner = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(linked_work / "inner_sym.png")},
        env=env_linked,
    )
    assert res_inner["ok"] is False
    assert res_inner["code"] == "PATH_NOT_ALLOWED"


def test_security_symlinks_and_windows_reparse_tags_fail_closed(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    real_outside = _make_quadrant_image(outside / "target.png")
    link_file = allowed / "sym.png"
    link_file.symlink_to(real_outside)

    res_sym = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(link_file)},
        env={"PULSAR_IMAGE_ALLOWED_DIRS": str(allowed)},
    )
    assert res_sym["ok"] is False
    assert res_sym["code"] == "PATH_NOT_ALLOWED"

    link_dir = allowed / "linked_sub"
    link_dir.symlink_to(outside, target_is_directory=True)
    res_sym_dir = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(link_dir / "target.png")},
        env={"PULSAR_IMAGE_ALLOWED_DIRS": str(allowed)},
    )
    assert res_sym_dir["ok"] is False
    assert res_sym_dir["code"] == "PATH_NOT_ALLOWED"

    # Windows delimiter parsing preserves drive colons
    win_roots = image_ops._parse_allowed_dirs(
        {"PULSAR_IMAGE_ALLOWED_DIRS": r"C:\work\lanes;D:\inbox"},
        is_windows=True,
    )
    assert win_roots is not None and len(win_roots) == 2

    # P1-4: Fail-closed Windows reparse-point checks
    class _FakeStat:
        def __init__(self, *, mode: int, reparse_tag: int, file_attrs: int = 0x0400) -> None:
            self.st_mode = mode
            self.st_reparse_tag = reparse_tag
            self.st_file_attributes = file_attrs

    dummy = Path("C:/allowed/doc.png")
    # Block symlink, mount-point, WSL LX symlink (0xA000001D), APPEXECLINK (0x8000001B), PROJFS (0x9000001C), unknown
    for blocked_tag in (0xA000000C, 0xA0000003, 0xA000001D, 0x8000001B, 0x80000018, 0x9000001C, 0x00000000):
        blocked, _, _ = image_ops.inspect_reparse_or_symlink(
            dummy,
            lstat_fn=lambda _p, t=blocked_tag: _FakeStat(mode=stat.S_IFREG | 0o644, reparse_tag=t, file_attrs=0x0400),
            is_windows=True,
        )
        assert blocked is True, f"tag 0x{blocked_tag:08X} should be blocked"

    # Allow ONLY explicit OneDrive Cloud Files placeholder tags (0x9000x01A)
    for cloud_tag in (0x9000001A, 0x9000101A, 0x9000601A):
        blocked_cloud, _, reason = image_ops.inspect_reparse_or_symlink(
            dummy,
            lstat_fn=lambda _p, t=cloud_tag: _FakeStat(mode=stat.S_IFREG | 0o644, reparse_tag=t, file_attrs=0x0400),
            is_windows=True,
        )
        assert blocked_cloud is False, f"unexpected block on cloud tag 0x{cloud_tag:08X}: {reason}"


def test_security_unsupported_extension_size_cap_and_overwrite_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)}

    bad_txt = tmp_path / "note.txt"
    bad_txt.write_text("hello", encoding="utf-8")
    res_ext = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(bad_txt)},
        env=env,
    )
    assert res_ext["ok"] is False
    assert res_ext["code"] == "UNSUPPORTED_EXTENSION"

    src = _make_quadrant_image(tmp_path / "src.png")
    res_out_ext = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(src), "output_path": str(tmp_path / "out.svg")},
        env=env,
    )
    assert res_out_ext["ok"] is False
    assert res_out_ext["code"] == "UNSUPPORTED_EXTENSION"

    # Overwrite protection
    res_ow_in = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(src), "output_path": str(src)},
        env=env,
    )
    assert res_ow_in["ok"] is False
    assert res_ow_in["code"] == "OUTPUT_EXISTS"

    out_existing = tmp_path / "existing.png"
    _make_quadrant_image(out_existing)
    res_ow_out = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(src), "output_path": str(out_existing)},
        env=env,
    )
    assert res_ow_out["ok"] is False
    assert res_ow_out["code"] == "OUTPUT_EXISTS"

    res_ow_ok = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(src), "output_path": str(out_existing), "overwrite": True},
        env=env,
    )
    assert res_ow_ok["ok"] is True
    assert res_ow_ok["bytes_written"] == out_existing.stat().st_size

    # P1-3: Atomic no-overwrite inside _atomic_save_image itself
    with pytest.raises(image_ops.ImageOpsError) as exc_info:
        image_ops._atomic_save_image(
            Image.new("RGB", (8, 8), (0, 0, 0)),
            out_existing,
            allowed_dirs=image_ops._parse_allowed_dirs(env),
            overwrite=False,
        )
    assert exc_info.value.code == "OUTPUT_EXISTS"

    # Decompression bomb pixel limit & byte limit
    monkeypatch.setattr(image_ops, "MAX_IMAGE_PIXELS", 1000)
    res_bomb = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(src), "output_path": str(tmp_path / "bomb.png")},
        env=env,
    )
    assert res_bomb["ok"] is False
    assert res_bomb["code"] == "IMAGE_TOO_LARGE"

    monkeypatch.setattr(image_ops, "MAX_IMAGE_PIXELS", 50_000_000)
    monkeypatch.setattr(image_ops, "MAX_INPUT_BYTES", 10)
    res_big = image_ops.invoke_action(
        action="image_grid_crop",
        arguments={"action": "grid", "input_path": str(src), "output_path": str(tmp_path / "big.png")},
        env=env,
    )
    assert res_big["ok"] is False
    assert res_big["code"] == "FILE_TOO_LARGE"


def test_security_strict_numeric_validation_rejects_nan_inf_and_bool(tmp_path: Path) -> None:
    src = _make_quadrant_image(tmp_path / "num.png")
    env = {"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)}

    bad_cases: list[tuple[str, dict[str, Any]]] = [
        ("image_grid_crop", {"action": "grid", "input_path": str(src), "cols": True}),
        ("image_grid_crop", {"action": "grid", "input_path": str(src), "rows": False}),
        ("image_grid_crop", {"action": "grid", "input_path": str(src), "line_opacity": math.nan}),
        ("image_grid_crop", {"action": "grid", "input_path": str(src), "line_opacity": math.inf}),
        ("image_grid_crop", {"action": "crop", "input_path": str(src), "norm_box": [0.0, 0.0, 0.5, 0.5], "upscale": math.nan}),
        ("image_grid_crop", {"action": "crop", "input_path": str(src), "norm_box": [0.0, 0.0, 0.5, 0.5], "upscale": -math.inf}),
        ("image_grid_crop", {"action": "crop", "input_path": str(src), "norm_box": [0.0, 0.0, 0.5, 0.5], "upscale": True}),
        ("image_grid_crop", {"action": "crop", "input_path": str(src), "x": False, "y": 0, "w": 10, "h": 10}),
        ("image_clean_scan", {"input_path": str(src), "shadow_strength": math.nan}),
        ("image_clean_scan", {"input_path": str(src), "shadow_strength": True}),
        ("image_diff", {"image_a": str(src), "image_b": str(src), "pixel_threshold": True}),
        ("image_cutout", {"input_path": str(src), "padding_pct": math.inf}),
        ("image_cutout", {"input_path": str(src), "padding_pct": True}),
    ]

    for action, args in bad_cases:
        res = image_ops.invoke_action(action=action, arguments=args, env=env)
        assert res["ok"] is False, f"expected failure for {action} {args}"
        assert res["code"] == "INVALID_ARGUMENT", f"unexpected code for {action} {args}: {res}"


def test_image_cutout_explicitly_passes_u2net_session_when_available(tmp_path, monkeypatch):
    """rembg >=2.0.94 changed remove()'s default model away from u2net; always bind session."""
    src_img = tmp_path / "in.png"
    out_img = tmp_path / "out.png"
    from PIL import Image
    Image.new("RGB", (40, 40), (240, 240, 240)).save(src_img)

    seen: dict[str, object] = {}

    class _FakeRembg:
        @staticmethod
        def new_session(name: str):
            seen["model"] = name
            return f"session:{name}"

        @staticmethod
        def remove(img, **kwargs):
            seen["session"] = kwargs.get("session")
            rgba = img.convert("RGBA")
            return rgba

    monkeypatch.setattr(image_ops, "_import_rembg", lambda: _FakeRembg)
    res = image_ops.run_image_cutout(
        {"input_path": str(src_img), "output_path": str(out_img), "model": "u2net"},
        env={"PULSAR_IMAGE_ALLOWED_DIRS": str(tmp_path)},
    )
    assert res["ok"] is True
    assert seen["model"] == "u2net"
    assert seen["session"] == "session:u2net"


def test_image_ops_shared_reparse_and_fail_closed_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify image_ops fails closed when PULSAR_IMAGE_ALLOWED_DIRS is unset or empty."""
    src_img = tmp_path / "sample.png"
    Image.new("RGB", (16, 16), (255, 255, 255)).save(src_img)
    monkeypatch.delenv("PULSAR_IMAGE_ALLOWED_DIRS", raising=False)
    res_unset = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(src_img)},
        env={},
    )
    assert res_unset["ok"] is False
    assert res_unset["code"] == "CONFIG_ERROR"

    res_empty = image_ops.invoke_action(
        action="image_clean_scan",
        arguments={"input_path": str(src_img)},
        env={"PULSAR_IMAGE_ALLOWED_DIRS": "   "},
    )
    assert res_empty["ok"] is False
    assert res_empty["code"] == "CONFIG_ERROR"
