"""Unit and subprocess tests for ICKey read-only adapter (`adapters.hardware.ickey_adapter`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from adapters._two_phase import AdapterError
from adapters.hardware import ickey_adapter

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_json(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _write_stub(path: Path, code: str) -> Path:
    path.write_text(code, encoding="utf-8")
    return path


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_code: str) -> tuple[Path, Path, Path]:
    base = tmp_path / "ickey"
    base.mkdir(exist_ok=True)
    script = _write_stub(base / "ickey_query.py", stub_code)
    map_file = _write_json(
        base / "ickey-wecom-map.json",
        {
            "by_wecom_id": {
                "uid_ok": {"name": "张三", "dept": "采购"},
                "uid_off": {"name": "李四", "disabled": True},
            }
        },
    )
    export_dir = base / "exports"
    export_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("DWS_ICKEY_QUERY_SCRIPT", str(script))
    monkeypatch.setenv("DWS_ICKEY_WECOM_MAP", str(map_file))
    monkeypatch.setenv("DWS_ICKEY_EXPORT_DIR", str(export_dir))
    return script, map_file, export_dir


def test_ickey_describe_and_direct_script() -> None:
    desc = ickey_adapter.describe_tools()
    assert len(desc["tools"]) == 1
    tool = desc["tools"][0]
    assert tool["name"] == "ickey_query"
    assert tool["action"] == "ickey_query"
    assert tool["lock"] == "ickey"
    assert tool["inputSchema"]["additionalProperties"] is False
    assert tool["inputSchema"]["required"] == ["query"]

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT.parent / "pulsar")
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(REPO_ROOT / "adapters" / "hardware" / "ickey_adapter.py"), "--describe"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["tools"][0]["name"] == "ickey_query"


def test_ickey_identity_and_allowlist_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch, "print('LIST_OK')\n")

    # Missing contact_id rejected even for list (parity with ickey_query_tool.ts)
    with pytest.raises(AdapterError) as exc_missing:
        ickey_adapter.handle_request({"arguments": {"query": "list"}})
    assert exc_missing.value.code == "MISSING_IDENTITY"

    # list allowed for authenticated caller even if not in whitelist
    res_list = ickey_adapter.handle_request(
        {"caller": {"contact_id": "dws:uid_unlisted", "lane_dir": str(tmp_path / "lane")}, "arguments": {"query": "list"}}
    )
    assert res_list["ok"] is True
    assert res_list["text"] == "LIST_OK"

    # Unlisted caller rejected on search
    with pytest.raises(AdapterError) as exc_unauth:
        ickey_adapter.handle_request(
            {"caller": {"contact_id": "dws:uid_unlisted"}, "arguments": {"query": "search", "kw": "BAV99"}}
        )
    assert exc_unauth.value.code == "NOT_AUTHORIZED"
    assert "还没有开通云汉芯城查询" in exc_unauth.value.message

    # Disabled caller rejected
    with pytest.raises(AdapterError) as exc_dis:
        ickey_adapter.handle_request(
            {"caller": {"contact_id": "dws:uid_off"}, "arguments": {"query": "search", "kw": "BAV99"}}
        )
    assert exc_dis.value.code == "ACCOUNT_DISABLED"

    # Missing whitelist file fails closed
    monkeypatch.setenv("DWS_ICKEY_WECOM_MAP", str(tmp_path / "missing.json"))
    with pytest.raises(AdapterError) as exc_cfg:
        ickey_adapter.handle_request(
            {"caller": {"contact_id": "dws:uid_ok"}, "arguments": {"query": "search", "kw": "BAV99"}}
        )
    assert exc_cfg.value.code == "CONFIG_MISSING"


def test_ickey_forwards_env_redacts_appkey_and_preserves_sandbox_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_key = "TOP_SECRET_ICKEY_KEY_987654"
    _setup_env(
        tmp_path,
        monkeypatch,
        "import json, os, sys\n"
        "print(json.dumps({\n"
        "  'argv': sys.argv[1:],\n"
        "  'appid': os.environ.get('ICKEY_APPID'),\n"
        "  'has_key': bool(os.environ.get('ICKEY_APPKEY')),\n"
        "  'base': os.environ.get('ICKEY_BASE'),\n"
        "  'cli_bypass': os.environ.get('ICKEY_ALLOW_CLI_OPERATOR'),\n"
        "  'ctx_file': os.environ.get('DWS_TASK_CONTEXT_FILE'),\n"
        "  'leak': os.environ.get('UNRELATED_SECRET'),\n"
        "  'ctx': json.loads(os.environ.get('DWS_TASK_CONTEXT') or '{}'),\n"
        "  'echo_secret': os.environ.get('ICKEY_APPKEY'),\n"
        "}, ensure_ascii=False))\n",
    )
    monkeypatch.setenv("ICKEY_APPID", "app-123")
    monkeypatch.setenv("ICKEY_APPKEY", secret_key)
    monkeypatch.setenv("ICKEY_BASE", "http://sandbox-api.ickey.cn")
    monkeypatch.setenv("ICKEY_ALLOW_CLI_OPERATOR", "1")
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-leak")
    monkeypatch.setenv("DWS_TASK_CONTEXT_FILE", str(tmp_path / "stale.json"))

    res = ickey_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_ok", "chat_type": "dm", "lane_dir": str(tmp_path / "lane")},
            "arguments": {
                "query": "quote",
                "bom": "# header\nBAV99||100\n1N4148W|VISHAY|50;LM358||10",
                "instead": True,
                "replaceMaf": True,
                "hk": True,
            },
        }
    )
    assert res["ok"] is True
    assert res["sandbox"] is True
    assert secret_key not in res["text"]
    assert "***REDACTED***" in res["text"]
    assert ickey_adapter.SANDBOX_NOTICE in res["text"]

    first_line = res["text"].splitlines()[0]
    payload = json.loads(first_line)
    assert payload["appid"] == "app-123"
    assert payload["has_key"] is True
    assert payload["base"] == "http://sandbox-api.ickey.cn"
    assert payload["cli_bypass"] is None
    assert payload["ctx_file"] is None
    assert payload["leak"] is None
    assert payload["ctx"]["contact_id"] == "uid_ok"
    assert payload["argv"] == [
        "quote",
        "--bom=BAV99||100",
        "--bom=1N4148W|VISHAY|50",
        "--bom=LM358||10",
        "--instead",
        "--replace-maf",
        "--hk",
        "--wecom-id=uid_ok",
    ]

    # Also verify secret redaction in stderr failure path
    with pytest.raises(AdapterError) as exc_err:
        ickey_adapter.handle_request(
            {"caller": {"contact_id": "dws:uid_ok", "lane_dir": str(tmp_path / "lane")}, "arguments": {"query": "search", "kw": "BAV99"}},
            runner=lambda _c, _e, _t: (1, "", f"boom key={secret_key}"),
        )
    assert exc_err.value.code == "ICKEY_QUERY_FAILED"
    assert secret_key not in exc_err.value.message
    assert "***REDACTED***" in exc_err.value.message


def test_ickey_export_validation_delivery_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, export_dir = _setup_env(tmp_path, monkeypatch, "print('noop')\n")
    monkeypatch.setenv("ICKEY_APPKEY", "secret-export-key")

    for bad in (
        "../escape.xlsx",
        "/tmp/escape.xlsx",
        "a/b.xlsx",
        "bad.csv",
        "NUL.xlsx",
        "nul.xlsx",
        "NUL",
        "CON.",
        "CON.xlsx",
        "PRN.xlsx",
        "AUX.xlsx",
        "COM1.xlsx",
        "LPT9.xlsx",
        "CON.foo.xlsx",
        "parts.xlsx ",
        "parts.xlsx.",
        "parts.",
    ):
        with pytest.raises(AdapterError) as exc_bad:
            ickey_adapter.handle_request(
                {"caller": {"contact_id": "dws:uid_ok"}, "arguments": {"query": "search", "kw": "R1", "export": bad}}
            )
        assert exc_bad.value.code == "INVALID_EXPORT_NAME"

    lane_dir = tmp_path / "lane"
    out_file = lane_dir / "exports" / "张三" / "parts.xlsx"
    out_file.parent.mkdir(parents=True)
    out_file.write_bytes(b"PK\x03\x04xlsx")

    seen: dict[str, Any] = {}

    def _runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        seen["cmd"] = cmd
        seen["timeout_s"] = timeout_s
        return 0, f"已导出 云汉芯城查「R1」：parts.xlsx，共 2 行、11 列。\n文件：{out_file}", ""

    deliver_calls: list[tuple[Path, str, str]] = []

    def _deliver(fpath: Path, caller: dict[str, Any], *, label: str = "", target: str = "dm") -> dict[str, Any]:
        deliver_calls.append((fpath, label, target))
        return {"mode": "sent", "message": "已发送给张三。"}

    res = ickey_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_ok", "chat_type": "dm", "lane_dir": str(tmp_path / "lane")},
            "arguments": {"query": "search", "kw": "R1", "export": "parts.xlsx"},
        },
        runner=_runner,
        deliver_fn=_deliver,
    )
    assert seen["timeout_s"] == ickey_adapter.EXPORT_TIMEOUT_SEC
    assert seen["cmd"][-2:] == ["--export=parts.xlsx", "--wecom-id=uid_ok"]
    assert res["exported"] is True
    assert res["delivered"] is True
    assert str(out_file) not in res["text"]
    assert "已发送给张三。" in res["text"]
    assert deliver_calls == [(out_file.resolve(), "张三", "dm")]

    # Group chat export MUST still force target="dm"
    ickey_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_ok", "chat_type": "group", "lane_dir": str(tmp_path / "lane")},
            "arguments": {"query": "search", "kw": "R1", "export": "parts.xlsx"},
        },
        runner=_runner,
        deliver_fn=_deliver,
    )
    assert deliver_calls[1] == (out_file.resolve(), "张三", "dm")

    # quote timeout is 90s even when exporting
    def _quote_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        seen["quote_timeout"] = timeout_s
        return 0, "BOM OK", ""

    ickey_adapter.handle_request(
        {"caller": {"contact_id": "dws:uid_ok", "lane_dir": str(tmp_path / "lane")}, "arguments": {"query": "quote", "bom": "R1||10"}},
        runner=_quote_runner,
    )
    assert seen["quote_timeout"] == ickey_adapter.QUOTE_TIMEOUT_SEC


def test_ickey_channel_mismatch_cross_channel_and_recursive_scrub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, map_file, export_dir = _setup_env(
        tmp_path,
        monkeypatch,
        "import argparse, json\n"
        "ap = argparse.ArgumentParser()\n"
        "sub = ap.add_subparsers(dest='cmd', required=True)\n"
        "s = sub.add_parser('search')\n"
        "s.add_argument('--kw', required=True)\n"
        "s.add_argument('--wecom-id')\n"
        "a = ap.parse_args()\n"
        "print(json.dumps({'kw': a.kw}, ensure_ascii=False))\n",
    )
    _write_json(
        map_file,
        {
            "by_wecom_id": {
                "wob_1": {"name": "企微裸键"},
                "wecom:wob_1": {"name": "企微前缀"},
                "uid_ok": {"name": "钉钉裸键"},
                "dws:uid_ok": {"name": "钉钉前缀"},
            }
        },
    )
    secret_key = "a+b/c=1&x 2"
    quoted = urllib.parse.quote(secret_key, safe="")
    quoted_plus = urllib.parse.quote_plus(secret_key)
    assert len({secret_key, quoted, quoted_plus}) == 3
    monkeypatch.setenv("ICKEY_APPKEY", secret_key)

    # Channel conflict fails closed
    with pytest.raises(AdapterError) as exc_ch:
        ickey_adapter.handle_request(
            {
                "caller": {"channel": "dws", "contact_id": "wecom:wob_1"},
                "arguments": {"query": "search", "kw": "R1"},
            }
        )
    assert exc_ch.value.code == "CHANNEL_MISMATCH"

    # Cross-channel bare IDs must be rejected
    for bad_caller in ({"contact_id": "dws:wob_1"}, {"contact_id": "wecom:uid_ok"}):
        with pytest.raises(AdapterError) as exc_unauth:
            ickey_adapter.handle_request(
                {"caller": bad_caller, "arguments": {"query": "search", "kw": "R1"}}
            )
        assert exc_unauth.value.code == "NOT_AUTHORIZED"

    # Leading-dash arg parses cleanly via --flag=value
    res_dash = ickey_adapter.handle_request(
        {"caller": {"contact_id": "dws:uid_ok", "lane_dir": str(tmp_path / "lane")}, "arguments": {"query": "search", "kw": "-12V"}}
    )
    assert json.loads(res_dash["text"]) == {"kw": "-12V"}

    # NUL byte rejected
    with pytest.raises(AdapterError) as exc_nul:
        ickey_adapter.handle_request(
            {"caller": {"contact_id": "dws:uid_ok"}, "arguments": {"query": "search", "kw": "R1\x00x"}}
        )
    assert exc_nul.value.code == "INVALID_ARGUMENT"

    # Recursive secret scrubbing across delivery["detail"], delivery["message"], list, tuple, and dict keys
    lane_dir = tmp_path / "lane"
    lane_exports = lane_dir / "exports"
    lane_exports.mkdir(parents=True, exist_ok=True)
    out_file = lane_exports / "parts.xlsx"
    out_file.write_bytes(b"PK\x03\x04xlsx")

    def _leaky_deliver(fpath: Path, caller: dict[str, Any], *, label: str = "", target: str = "dm") -> dict[str, Any]:
        assert label == "钉钉前缀"
        assert target == "dm"
        return {
            "mode": "failed",
            "message": f"push failed url=?k={quoted}&p={quoted_plus}",
            "detail": f"raw={secret_key} quoted={quoted} plus={quoted_plus}",
            "nested": [{"items": (secret_key, quoted, quoted_plus)}],
        }

    res_scrub = ickey_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_ok", "chat_type": "group", "lane_dir": str(lane_dir)},
            "arguments": {"query": "search", "kw": "R1", "export": "parts.xlsx"},
        },
        runner=lambda _c, _e, _t: (0, f"已导出 parts.xlsx\n文件：{out_file}", ""),
        deliver_fn=_leaky_deliver,
    )
    serialized = json.dumps(res_scrub, ensure_ascii=False)
    for leaked in (secret_key, quoted, quoted_plus):
        assert leaked not in serialized
    assert "***REDACTED***" in res_scrub["delivery"]["detail"]
    assert "***REDACTED***" in res_scrub["delivery"]["message"]
    assert "***REDACTED***" in res_scrub["text"]

    # Stderr error path also scrubs URL-encoded secret forms
    with pytest.raises(AdapterError) as exc_err:
        ickey_adapter.handle_request(
            {"caller": {"contact_id": "dws:uid_ok", "lane_dir": str(lane_dir)}, "arguments": {"query": "search", "kw": "R1"}},
            runner=lambda _c, _e, _t: (1, "", f"boom {quoted} {quoted_plus}"),
        )
    assert quoted not in exc_err.value.message
    assert quoted_plus not in exc_err.value.message
    assert "***REDACTED***" in exc_err.value.message
