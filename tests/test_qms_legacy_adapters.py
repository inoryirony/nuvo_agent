"""Unit and subprocess tests for QMS legacy parity adapters (`qms_query_adapter`, `qms_iqc_adapter`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from adapters._two_phase import AdapterError
from adapters.qms import qms_iqc_adapter, qms_query_adapter

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_json(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _write_stub(path: Path, code: str) -> Path:
    path.write_text(code, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# qms_query_adapter
# ---------------------------------------------------------------------------


def test_qms_query_describe_and_direct_script() -> None:
    desc = qms_query_adapter.describe_tools()
    assert len(desc["tools"]) == 1
    tool = desc["tools"][0]
    assert tool["name"] == "qms_query"
    assert tool["action"] == "qms_query"
    assert tool["lock"] == "qms"
    assert tool["inputSchema"]["additionalProperties"] is False
    assert tool["inputSchema"]["required"] == ["query"]

    # Verify standalone script execution with only pulsar on PYTHONPATH (repo convention)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT.parent / "pulsar")
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(REPO_ROOT / "adapters" / "qms" / "qms_query_adapter.py"), "--describe"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["tools"][0]["name"] == "qms_query"

    # Also ensure QUERY_KEYS stays aligned with qms_queries.QUERIES
    from services.kustom_qms.qmsquery import qms_queries

    assert set(qms_query_adapter.QUERY_KEYS) == set(qms_queries.QUERIES.keys())


def test_qms_query_forwards_ro_config_strips_rw_and_normalizes_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _write_stub(
        tmp_path / "qms_query.py",
        "import json, os, sys\n"
        "print(json.dumps({\n"
        "  'argv': sys.argv[1:],\n"
        "  'ro': os.environ.get('NUVO_QMS_RO_DB_CONFIG'),\n"
        "  'rw': os.environ.get('NUVO_QMS_DB_CONFIG'),\n"
        "  'ctx_file': os.environ.get('DWS_TASK_CONTEXT_FILE'),\n"
        "  'ctx': json.loads(os.environ.get('DWS_TASK_CONTEXT') or '{}'),\n"
        "}, ensure_ascii=False))\n",
    )
    ro_cfg = tmp_path / "qms-ro.json"
    ro_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DWS_QMS_QUERY_SCRIPT", str(stub))
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(ro_cfg))
    monkeypatch.setenv("NUVO_QMS_DB_CONFIG", str(tmp_path / "qms-rw.json"))
    monkeypatch.setenv("DWS_TASK_CONTEXT_FILE", str(tmp_path / "stale-ctx.json"))
    monkeypatch.setenv("DWS_QMS_EXPORT_DIR", str(tmp_path / "exports"))

    res = qms_query_adapter.handle_request(
        {
            "action": "qms_query",
            "caller": {"contact_id": "dws:uid_wyl", "chat_type": "dm", "channel": "dingtalk", "lane_dir": str(tmp_path / "lane")},
            "arguments": {"query": "iqc_records", "kw": "R01", "days": 7, "detail": True},
        }
    )
    assert res["ok"] is True
    payload = json.loads(res["text"])
    assert payload["ro"] == str(ro_cfg)
    assert payload["rw"] is None
    assert payload["ctx_file"] is None
    assert payload["ctx"]["contact_id"] == "uid_wyl"
    assert payload["ctx"]["channel"] == "dws"
    assert payload["argv"] == ["iqc_records", "--kw=R01", "--days=7", "--detail", "--wecom-id=uid_wyl"]


def test_qms_query_ro_db_config_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _write_stub(tmp_path / "qms_query.py", "print('CATALOG')\n")
    rw_cfg = tmp_path / "qms-rw.json"
    rw_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DWS_QMS_QUERY_SCRIPT", str(stub))
    monkeypatch.setenv("NUVO_QMS_DB_CONFIG", str(rw_cfg))
    monkeypatch.delenv("NUVO_QMS_RO_DB_CONFIG", raising=False)

    # list stays allowed without RO config
    assert qms_query_adapter.handle_request({"arguments": {"query": "list"}})["ok"] is True

    called = False

    def _runner(_c: list[str], _e: dict[str, str], _t: float) -> tuple[int, str, str]:
        nonlocal called
        called = True
        return 0, "should not run", ""

    for bad_val in (None, "", str(tmp_path / "missing-ro.json"), str(tmp_path)):
        if bad_val is None:
            monkeypatch.delenv("NUVO_QMS_RO_DB_CONFIG", raising=False)
        else:
            monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", bad_val)
        with pytest.raises(AdapterError) as exc_info:
            qms_query_adapter.handle_request(
                {"caller": {"contact_id": "dws:uid_a", "lane_dir": str(tmp_path / "lane")}, "arguments": {"query": "iqc_records"}},
                runner=_runner,
            )
        assert exc_info.value.code == "RO_DB_CONFIG_MISSING"
        assert called is False


def test_qms_query_identity_and_model_arg_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _write_stub(tmp_path / "qms_query.py", "print('CATALOG')\n")
    monkeypatch.setenv("DWS_QMS_QUERY_SCRIPT", str(stub))

    # list is allowed without caller identity
    res_list = qms_query_adapter.handle_request({"arguments": {"query": "list"}})
    assert res_list["ok"] is True
    assert res_list["text"] == "CATALOG"

    # non-list requires caller identity
    with pytest.raises(AdapterError) as exc_info:
        qms_query_adapter.handle_request({"arguments": {"query": "iqc_records"}})
    assert exc_info.value.code == "MISSING_IDENTITY"

    # model cannot inject identity args
    with pytest.raises(AdapterError) as exc_info2:
        qms_query_adapter.handle_request(
            {
                "caller": {"contact_id": "dws:uid_a"},
                "arguments": {"query": "iqc_records", "wecom_id": "uid_admin"},
            }
        )
    assert exc_info2.value.code == "INVALID_ARGUMENT"


def test_qms_query_exit_code_2_and_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _write_stub(
        tmp_path / "qms_query.py",
        "import sys\nprint('你还没有开通质量系统查询。')\nsys.exit(2)\n",
    )
    ro_cfg = tmp_path / "qms-ro.json"
    ro_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DWS_QMS_QUERY_SCRIPT", str(stub))
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(ro_cfg))
    res = qms_query_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_new", "lane_dir": str(tmp_path / "lane")},
            "arguments": {"query": "iqc_records"},
        }
    )
    assert res["ok"] is False
    assert res["rc"] == 2
    assert "还没有开通" in res["text"]
    assert res["error"] == res["text"]

    def _timeout_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        raise subprocess.TimeoutExpired(cmd, timeout_s)

    with pytest.raises(AdapterError) as exc_info:
        qms_query_adapter.handle_request(
            {"caller": {"contact_id": "dws:uid_a", "lane_dir": str(tmp_path / "lane")}, "arguments": {"query": "iqc_records"}},
            runner=_timeout_runner,
        )
    assert exc_info.value.code == "TIMEOUT"


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.xlsx",
        "/tmp/evil.xlsx",
        "sub/a.xlsx",
        "C:\\a.xlsx",
        "bad.exe",
        "..",
        "NUL.xlsx",
        "nul.xlsx",
        "NUL",
        "CON.",
        "CON.xlsx",
        "PRN.csv",
        "AUX.json",
        "COM1.xlsx",
        "LPT9.xlsx",
        "CON.foo.xlsx",
        "CON .xlsx",
        "report.xlsx ",
        "report.xlsx.",
        "report.",
        "report..xlsx",
    ],
)
def test_qms_query_rejects_traversal_and_bad_export_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    stub = _write_stub(tmp_path / "qms_query.py", "print('noop')\n")
    monkeypatch.setenv("DWS_QMS_QUERY_SCRIPT", str(stub))
    with pytest.raises(AdapterError) as exc_info:
        qms_query_adapter.handle_request(
            {
                "caller": {"contact_id": "dws:uid_a"},
                "arguments": {"query": "iqc_records", "export": bad_name},
            }
        )
    assert exc_info.value.code == "INVALID_EXPORT_NAME"


def test_qms_query_export_default_no_deliver_and_deliver_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane_dir = tmp_path / "lane"
    export_root = lane_dir / "exports"
    ro_cfg = tmp_path / "qms-ro.json"
    ro_cfg.write_text("{}", encoding="utf-8")
    map_file = _write_json(tmp_path / "qms-wecom-map.json", {"by_wecom_id": {"uid_wyl": {"name": "汪艳玲"}}})
    stub = _write_stub(tmp_path / "qms_query.py", "print('noop')\n")
    monkeypatch.setenv("DWS_QMS_QUERY_SCRIPT", str(stub))
    monkeypatch.setenv("DWS_QMS_EXPORT_DIR", str(export_root))
    monkeypatch.setenv("DWS_QMS_WECOM_MAP", str(map_file))
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(ro_cfg))

    out_file = export_root / "汪艳玲" / "report.xlsx"
    out_file.parent.mkdir(parents=True)
    out_file.write_bytes(b"PK\x03\x04fake")

    seen_cmd: list[str] = []

    def _runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        seen_cmd[:] = cmd
        assert timeout_s == qms_query_adapter.QMS_EXPORT_TIMEOUT_SEC
        assert env["DWS_QMS_EXPORT_DIR"] == str(export_root)
        return 0, f"已导出 report.xlsx：来料检验，共 3 行、2 列。\n文件：{out_file}", ""

    deliver_calls: list[tuple[Path, dict[str, Any], str, str]] = []

    def _deliver(fpath: Path, caller: dict[str, Any], *, label: str = "", target: str = "dm") -> dict[str, Any]:
        deliver_calls.append((fpath, caller, label, target))
        return {"mode": "sent", "message": "已推送文件给汪艳玲。"}

    # Default deliver=False does NOT push
    res_nodeliver = qms_query_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_wyl", "chat_type": "dm", "lane_dir": str(lane_dir)},
            "arguments": {"query": "iqc_records", "export": "report.xlsx"},
        },
        runner=_runner,
        deliver_fn=_deliver,
    )
    assert "--out=report.xlsx" in seen_cmd
    assert res_nodeliver["exported"] is True
    assert res_nodeliver["delivered"] is False
    assert deliver_calls == []
    assert "deliver=false" in res_nodeliver["text"]

    # Explicit deliver=True strips full local path and invokes deliver_export_file
    res_deliver = qms_query_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_wyl", "chat_type": "dm", "lane_dir": str(lane_dir)},
            "arguments": {"query": "iqc_records", "export": "report.xlsx", "deliver": True},
        },
        runner=_runner,
        deliver_fn=_deliver,
    )
    assert res_deliver["exported"] is True
    assert res_deliver["delivered"] is True
    assert str(out_file) not in res_deliver["text"]
    assert "已推送文件给汪艳玲。" in res_deliver["text"]
    assert deliver_calls[0][0] == out_file.resolve()
    assert deliver_calls[0][2] == "汪艳玲"
    assert deliver_calls[0][3] == "dm"

    # Group chat export MUST still force target="dm"
    qms_query_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_wyl", "chat_type": "group", "lane_dir": str(lane_dir)},
            "arguments": {"query": "iqc_records", "export": "report.xlsx", "deliver": True},
        },
        runner=_runner,
        deliver_fn=_deliver,
    )
    assert deliver_calls[1][3] == "dm"


def test_qms_query_export_blocks_escape_and_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lane_dir = tmp_path / "lane"
    export_root = lane_dir / "exports"
    export_root.mkdir(parents=True)
    outside = tmp_path / "secret.xlsx"
    outside.write_bytes(b"SECRET")
    ro_cfg = tmp_path / "qms-ro.json"
    ro_cfg.write_text("{}", encoding="utf-8")
    stub = _write_stub(tmp_path / "qms_query.py", "print('noop')\n")
    monkeypatch.setenv("DWS_QMS_QUERY_SCRIPT", str(stub))
    monkeypatch.setenv("DWS_QMS_EXPORT_DIR", str(export_root))
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(ro_cfg))

    with pytest.raises(AdapterError) as exc_info:
        qms_query_adapter.handle_request(
            {
                "caller": {"contact_id": "dws:uid_a", "lane_dir": str(lane_dir)},
                "arguments": {"query": "iqc_records", "export": "report.xlsx"},
            },
            runner=lambda _c, _e, _t: (0, f"已导出 report.xlsx\n文件：{outside}", ""),
        )
    assert exc_info.value.code == "INVALID_EXPORT_PATH"

    link_path = export_root / "link.xlsx"
    try:
        link_path.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    with pytest.raises(AdapterError) as exc_info2:
        qms_query_adapter.handle_request(
            {
                "caller": {"contact_id": "dws:uid_a", "lane_dir": str(lane_dir)},
                "arguments": {"query": "iqc_records", "export": "link.xlsx"},
            },
            runner=lambda _c, _e, _t: (0, f"已导出 link.xlsx\n文件：{link_path}", ""),
        )
    assert exc_info2.value.code == "INVALID_EXPORT_PATH"


def test_qms_query_channel_mismatch_cross_channel_label_and_args_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    map_file = _write_json(
        tmp_path / "qms-wecom-map.json",
        {
            "by_wecom_id": {
                "wob_1": {"name": "企微裸键"},
                "wecom:wob_1": {"name": "企微前缀"},
                "uid_dws": {"name": "钉钉裸键"},
                "dws:uid_dws": {"name": "钉钉前缀"},
            }
        },
    )
    stub = _write_stub(
        tmp_path / "qms_query.py",
        "import argparse, json, os\n"
        "ap = argparse.ArgumentParser()\n"
        "ap.add_argument('key')\n"
        "ap.add_argument('--kw')\n"
        "ap.add_argument('--supplier')\n"
        "ap.add_argument('--wecom-id')\n"
        "a = ap.parse_args()\n"
        "print(json.dumps({'kw': a.kw, 'supplier': a.supplier, 'leak': os.environ.get('UNRELATED_SECRET')}, ensure_ascii=False))\n",
    )
    ro_cfg = tmp_path / "qms-ro.json"
    ro_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DWS_QMS_QUERY_SCRIPT", str(stub))
    monkeypatch.setenv("DWS_QMS_WECOM_MAP", str(map_file))
    monkeypatch.setenv("NUVO_QMS_RO_DB_CONFIG", str(ro_cfg))
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-leak")

    # Channel conflict fails closed
    with pytest.raises(AdapterError) as exc_ch:
        qms_query_adapter.handle_request(
            {
                "caller": {"channel": "dws", "contact_id": "wecom:wob_1"},
                "arguments": {"query": "iqc_records"},
            }
        )
    assert exc_ch.value.code == "CHANNEL_MISMATCH"

    # Cross-channel bare IDs must not resolve
    assert qms_query_adapter._operator_label("dws", "wob_1", stub) == "wob_1"
    assert qms_query_adapter._operator_label("wecom", "uid_dws", stub) == "uid_dws"
    assert qms_query_adapter._operator_label("wecom", "wob_1", stub) == "企微前缀"
    assert qms_query_adapter._operator_label("dws", "uid_dws", stub) == "钉钉前缀"

    # Leading-dash values parse cleanly via --flag=value and unrelated env vars stay stripped
    res = qms_query_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_dws", "lane_dir": str(tmp_path / "lane")},
            "arguments": {"query": "iqc_records", "kw": "-12V", "supplier": "-10%"},
        }
    )
    assert json.loads(res["text"]) == {"kw": "-12V", "supplier": "-10%", "leak": None}

    # NUL byte rejected
    with pytest.raises(AdapterError) as exc_nul:
        qms_query_adapter.handle_request(
            {
                "caller": {"contact_id": "dws:uid_dws"},
                "arguments": {"query": "iqc_records", "kw": "bad\x00kw"},
            }
        )
    assert exc_nul.value.code == "INVALID_ARGUMENT"


# ---------------------------------------------------------------------------
# qms_iqc_adapter
# ---------------------------------------------------------------------------


def _setup_iqc_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_code: str) -> tuple[Path, Path]:
    qms_dir = tmp_path / "kustom_qms"
    qms_dir.mkdir(exist_ok=True)
    pilot = _write_json(
        qms_dir / "qms-iqc-pilot.json",
        {
            "pilot_inspectors": {
                "uid_wyl": {
                    "ding_name": "汪艳玲",
                    "qms_name": "汪艳玲",
                    "qms_code": "wyl",
                    "inspector_num": 3,
                }
            }
        },
    )
    write_script = _write_stub(qms_dir / "qms_iqc_write.py", stub_code)
    monkeypatch.setenv("DWS_QMS_IQC_WRITE_SCRIPT", str(write_script))
    monkeypatch.setenv("NUVO_QMS_IQC_PILOT_FILE", str(pilot))
    return write_script, pilot


def test_qms_iqc_describe_and_direct_script() -> None:
    desc = qms_iqc_adapter.describe_tools()
    assert len(desc["tools"]) == 1
    tool = desc["tools"][0]
    assert tool["name"] == "qms_iqc_create"
    assert tool["lock"] == "qms_write"
    assert tool["dry_run_when"] == {"commit": False}
    assert tool["inputSchema"]["additionalProperties"] is False

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT.parent / "pulsar")
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(REPO_ROOT / "adapters" / "qms" / "qms_iqc_adapter.py"), "--describe"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["tools"][0]["name"] == "qms_iqc_create"
    assert "slots" in tool["description"]
    assert "item_notes" in tool["description"]
    assert "slots" in tool["inputSchema"]["properties"]["item_notes"]["description"]


def test_qms_iqc_item_notes_key_parity_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.kustom_qms import qms_iqc_write

    assert qms_iqc_adapter._VALID_ITEM_NOTE_KEYS == frozenset(qms_iqc_write.VALID_ITEM_OVERRIDE_KEYS)
    assert len(qms_iqc_adapter._VALID_ITEM_NOTE_KEYS) == 51

    _setup_iqc_env(
        tmp_path,
        monkeypatch,
        "import json, sys\nprint(json.dumps({'ok': True, 'audit_flag': 0, 'argv': sys.argv[1:]}, ensure_ascii=False))\n",
    )
    caller = {"contact_id": "dws:uid_wyl", "chat_type": "dm"}

    # Invalid item_notes key must fail closed inside adapter without spawning subprocess
    with pytest.raises(AdapterError) as exc_bad:
        qms_iqc_adapter.handle_request(
            {
                "caller": caller,
                "arguments": {
                    "action": "create",
                    "item_id": 12,
                    "delivery_no": "2409313",
                    "qty": 640,
                    "result": "不合格",
                    "defect_qty": 640,
                    "defect_desc": "颜色偏黄",
                    "item_notes": {"外观_bad": "NG"},
                },
            },
            runner=lambda *_: (_ for _ in ()).throw(AssertionError("subprocess should not run")),
        )
    assert exc_bad.value.code == "INVALID_ARGUMENT"
    assert "外观_bad" in exc_bad.value.message

    # Valid key passes through cleanly
    res_ok = qms_iqc_adapter.handle_request(
        {
            "caller": caller,
            "arguments": {
                "action": "create",
                "item_id": 12,
                "delivery_no": "2409313",
                "qty": 640,
                "result": "不合格",
                "defect_qty": 640,
                "defect_desc": "颜色偏黄",
                "item_notes": {"外观1_min": "NG(颜色偏黄)"},
            },
        }
    )
    assert res_ok["ok"] is True
    notes_arg = next(a for a in res_ok["data"]["argv"] if a.startswith("--item-notes-json="))
    assert json.loads(notes_arg.split("=", 1)[1]) == {"外观1_min": "NG(颜色偏黄)"}


def test_qms_iqc_dm_only_and_pilot_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_iqc_env(tmp_path, monkeypatch, "print('{\"ok\": true}')\n")

    for bad_caller in (
        {"contact_id": "dws:uid_wyl", "chat_type": "group"},
        {"contact_id": "dws:uid_wyl"},
        {"contact_id": "dws:uid_wyl", "chat_type": "dm", "synthetic": True},
    ):
        with pytest.raises(AdapterError) as exc_info:
            qms_iqc_adapter.handle_request(
                {"caller": bad_caller, "arguments": {"action": "lookup", "sku": "R100"}}
            )
        assert exc_info.value.code == "DM_ONLY"

    with pytest.raises(AdapterError) as exc_unauth:
        qms_iqc_adapter.handle_request(
            {
                "caller": {"contact_id": "dws:uid_stranger", "chat_type": "dm"},
                "arguments": {"action": "lookup", "sku": "R100"},
            }
        )
    assert exc_unauth.value.code == "UNAUTHORIZED_INSPECTOR"

    monkeypatch.setenv("NUVO_QMS_IQC_PILOT_FILE", str(tmp_path / "missing-pilot.json"))
    with pytest.raises(AdapterError) as exc_cfg:
        qms_iqc_adapter.handle_request(
            {
                "caller": {"contact_id": "dws:uid_wyl", "chat_type": "dm"},
                "arguments": {"action": "lookup", "sku": "R100"},
            }
        )
    assert exc_cfg.value.code == "PILOT_CONFIG_MISSING"


def test_qms_iqc_lookup_create_dry_run_commit_and_audit_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, pilot = _setup_iqc_env(
        tmp_path,
        monkeypatch,
        "import json, os, sys\n"
        "print(json.dumps({'ok': True, 'audit_flag': 0, 'argv': sys.argv[1:], "
        "'pilot': os.environ.get('NUVO_QMS_IQC_PILOT_FILE')}, ensure_ascii=False))\n",
    )
    caller = {"contact_id": "dws:uid_wyl", "chat_type": "dm"}

    # lookup
    res_lk = qms_iqc_adapter.handle_request(
        {"caller": caller, "arguments": {"action": "lookup", "sku": "C0402", "supplier": "TDK", "qty": 500}}
    )
    assert res_lk["ok"] is True
    assert res_lk["data"]["argv"] == ["lookup", "--sku=C0402", "--supplier=TDK", "--qty=500"]
    assert res_lk["data"]["pilot"] == str(pilot)

    # commit=True requires non-empty note
    with pytest.raises(AdapterError) as exc_note:
        qms_iqc_adapter.handle_request(
            {
                "caller": caller,
                "arguments": {
                    "action": "create",
                    "item_id": 12,
                    "delivery_no": "2400817",
                    "qty": 100,
                    "result": "合格",
                    "commit": True,
                    "note": "   ",
                },
            }
        )
    assert exc_note.value.code == "CONFIRMATION_NOTE_REQUIRED"

    # Reject model-supplied identity or audit override args
    for bad_arg in ({"inspector_ding_id": "uid_other"}, {"audit": 1}):
        with pytest.raises(AdapterError) as exc_extra:
            qms_iqc_adapter.handle_request(
                {
                    "caller": caller,
                    "arguments": {"action": "lookup", "sku": "C0402", **bad_arg},
                }
            )
        assert exc_extra.value.code == "INVALID_ARGUMENT"

    # Default commit=False dry-run omits --commit and --note
    res_dry = qms_iqc_adapter.handle_request(
        {
            "caller": caller,
            "arguments": {
                "action": "create",
                "item_id": 12,
                "delivery_no": "2400817",
                "qty": 100,
                "result": "合格",
                "remark": "Rev B",
                "supplier": "亚发泰",
                "item_notes": {"外观1_min": "ok"},
            },
        }
    )
    assert res_dry["ok"] is True
    assert res_dry["commit"] is False
    argv_dry = res_dry["data"]["argv"]
    assert "--commit" not in argv_dry
    assert not any(a.startswith("--note=") for a in argv_dry)
    assert "--inspector-ding-id=uid_wyl" in argv_dry
    assert "--remark=Rev B" in argv_dry
    assert "--supplier=亚发泰" in argv_dry
    notes_arg = next(a for a in argv_dry if a.startswith("--item-notes-json="))
    assert json.loads(notes_arg.split("=", 1)[1]) == {"外观1_min": "ok"}

    # Explicit commit=True with non-empty note
    res_commit = qms_iqc_adapter.handle_request(
        {
            "caller": caller,
            "arguments": {
                "action": "create",
                "item_id": 12,
                "delivery_no": "2400817",
                "qty": 100,
                "result": "不合格",
                "defect_qty": 2,
                "defect_desc": "外观划伤",
                "commit": True,
                "note": "汪艳玲确认：已核对送货单 2400817",
            },
        }
    )
    assert res_commit["ok"] is True
    assert res_commit["commit"] is True
    argv_commit = res_commit["data"]["argv"]
    assert "--commit" in argv_commit
    assert "--note=汪艳玲确认：已核对送货单 2400817" in argv_commit

    # Hard fail if upstream ever reports audit_flag != 0
    with pytest.raises(AdapterError) as exc_audit:
        qms_iqc_adapter.handle_request(
            {
                "caller": caller,
                "arguments": {"action": "lookup", "sku": "C0402"},
            },
            runner=lambda _c, _e, _t: (0, json.dumps({"ok": True, "audit_flag": 1}), ""),
        )
    assert exc_audit.value.code == "UNAUDITED_GUARD_VIOLATION"


def test_qms_iqc_channel_mismatch_cross_channel_pilot_and_commit_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    qms_dir = tmp_path / "kustom_qms"
    qms_dir.mkdir(exist_ok=True)
    pilot = _write_json(
        qms_dir / "qms-iqc-pilot.json",
        {
            "pilot_inspectors": {
                "wob_wyl": {"ding_name": "企微裸键", "qms_name": "汪艳玲", "qms_code": "wyl", "inspector_num": 3},
                "wecom:wob_wyl": {"ding_name": "企微前缀", "qms_name": "汪艳玲", "qms_code": "wyl", "inspector_num": 3},
                "uid_wyl": {"ding_name": "钉钉裸键", "qms_name": "汪艳玲", "qms_code": "wyl", "inspector_num": 3},
                "dws:uid_wyl": {"ding_name": "钉钉前缀", "qms_name": "汪艳玲", "qms_code": "wyl", "inspector_num": 3},
            }
        },
    )
    write_script = _write_stub(
        qms_dir / "qms_iqc_write.py",
        "import argparse, json, os\n"
        "ap = argparse.ArgumentParser()\n"
        "sub = ap.add_subparsers(dest='cmd', required=True)\n"
        "lk = sub.add_parser('lookup')\n"
        "lk.add_argument('--sku', required=True)\n"
        "a = ap.parse_args()\n"
        "print(json.dumps({'ok': True, 'sku': a.sku, 'leak': os.environ.get('UNRELATED_SECRET')}, ensure_ascii=False))\n",
    )
    monkeypatch.setenv("DWS_QMS_IQC_WRITE_SCRIPT", str(write_script))
    monkeypatch.setenv("NUVO_QMS_IQC_PILOT_FILE", str(pilot))
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-leak")

    # Channel conflict fails closed
    with pytest.raises(AdapterError) as exc_ch:
        qms_iqc_adapter.handle_request(
            {
                "caller": {"channel": "dws", "contact_id": "wecom:wob_wyl", "chat_type": "dm"},
                "arguments": {"action": "lookup", "sku": "R1"},
            }
        )
    assert exc_ch.value.code == "CHANNEL_MISMATCH"

    # Cross-channel bare IDs must be denied
    for bad_caller in (
        {"contact_id": "dws:wob_wyl", "chat_type": "dm"},
        {"contact_id": "wecom:uid_wyl", "chat_type": "dm"},
    ):
        with pytest.raises(AdapterError) as exc_unauth:
            qms_iqc_adapter.handle_request(
                {"caller": bad_caller, "arguments": {"action": "lookup", "sku": "R1"}}
            )
        assert exc_unauth.value.code == "UNAUTHORIZED_INSPECTOR"

    # Channel-prefixed key wins over bare key, --flag=value parses -12V, unrelated env stripped
    res_pref = qms_iqc_adapter.handle_request(
        {
            "caller": {"contact_id": "dws:uid_wyl", "chat_type": "dm"},
            "arguments": {"action": "lookup", "sku": "-12V"},
        }
    )
    assert res_pref["inspector"]["ding_name"] == "钉钉前缀"
    assert res_pref["data"] == {"ok": True, "sku": "-12V", "leak": None}

    # NUL byte rejected
    with pytest.raises(AdapterError) as exc_nul:
        qms_iqc_adapter.handle_request(
            {
                "caller": {"contact_id": "dws:uid_wyl", "chat_type": "dm"},
                "arguments": {"action": "lookup", "sku": "R1\x00bad"},
            }
        )
    assert exc_nul.value.code == "INVALID_ARGUMENT"

    create_args = {
        "action": "create",
        "item_id": 12,
        "delivery_no": "2400817",
        "qty": 100,
        "result": "合格",
        "remark": "-12V",
        "commit": True,
        "note": "-10% 确认",
    }
    caller = {"contact_id": "dws:uid_wyl", "chat_type": "dm"}

    # commit=True with unparseable non-JSON stdout must fail closed even when rc==0
    with pytest.raises(AdapterError) as exc_bad_json:
        qms_iqc_adapter.handle_request(
            {"caller": caller, "arguments": create_args},
            runner=lambda _c, _e, _t: (0, "INFO: done without json", ""),
        )
    assert exc_bad_json.value.code == "INVALID_COMMIT_RESPONSE"

    # commit=True with leading logs + trailing JSON dict succeeds
    res_logs = qms_iqc_adapter.handle_request(
        {"caller": caller, "arguments": create_args},
        runner=lambda cmd, _e, _t: (
            assert_eq_flags(cmd),
            "INFO: connecting\nWARN: slow\n" + json.dumps({"ok": True, "audit_flag": 0}),
            "",
        ),
    )
    assert res_logs["ok"] is True
    assert res_logs["data"] == {"ok": True, "audit_flag": 0}

    # commit=True with leading logs + trailing JSON audit_flag=1 fails closed
    with pytest.raises(AdapterError) as exc_log_audit:
        qms_iqc_adapter.handle_request(
            {"caller": caller, "arguments": create_args},
            runner=lambda _c, _e, _t: (0, "INFO: connecting\n" + json.dumps({"ok": True, "audit_flag": 1}), ""),
        )
    assert exc_log_audit.value.code == "UNAUDITED_GUARD_VIOLATION"

    # commit=False still tolerates plain-text output when rc==0
    res_dry_plain = qms_iqc_adapter.handle_request(
        {"caller": caller, "arguments": {**create_args, "commit": False}},
        runner=lambda _c, _e, _t: (0, "DRY RUN OK", ""),
    )
    assert res_dry_plain["ok"] is True


def assert_eq_flags(cmd: list[str]) -> int:
    assert "--remark=-12V" in cmd
    assert "--note=-10% 确认" in cmd
    return 0
