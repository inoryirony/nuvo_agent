"""Unit, security-boundary, and erp_service wiring tests for the 5 legacy ERP adapters."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from adapters import _export_deliver
from adapters._two_phase import AdapterError
from adapters.erp import (
    erp_perm,
    erp_po,
    erp_purchase_inbound,
    erp_query,
    erp_service,
    erp_stock_pick,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clear_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    erp_query._FEATURE_CACHE.clear()
    erp_perm._FEATURE_CACHE.clear()
    erp_po._CFG_CACHE.clear()
    erp_stock_pick._CFG_CACHE.clear()
    erp_purchase_inbound._CFG_CACHE.clear()
    for key in (
        "DWS_AGENT_CONFIG",
        "DWS_ERP_WECOM_MAP",
        "DWS_ERP_QUERY_SCRIPT",
        "DWS_PERM_FLOW_SCRIPT",
        "DWS_ERP_EXPORT_DIR",
        "DWS_ERP_PIPE_PATH",
        "DWS_TASK_CONTEXT",
        "DWS_TASK_CONTEXT_FILE",
        "NUVO_PREVIEW_SECRET",
        "NUVO_ERP_PO_PREVIEW_STORE",
        "NUVO_ERP_STOCK_PICK_PREVIEW_STORE",
        "NUVO_ERP_PURCHASE_INBOUND_PREVIEW_STORE",
    ):
        monkeypatch.delenv(key, raising=False)


def _setup_erp_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    features: dict[str, bool] | None = None,
    po_allow: list[str] | None = None,
    pick_allow: list[str] | None = None,
    inbound_allow: list[str] | None = None,
    admin_ids: list[str] | None = None,
    protected_ops: list[str] | None = None,
    wecom_map: dict[str, Any] | None = None,
    create_wecom_map: bool = True,
) -> dict[str, Path]:
    root = tmp_path / "sksoft-erp"
    sessions = root / "sessions"
    exports = root / "exports"
    erpquery = root / "erpquery"
    prompt_dir = root / "prompt"
    for d in (sessions, exports, erpquery, prompt_dir):
        d.mkdir(parents=True, exist_ok=True)

    bridge = root / "erp-bridge.ps1"
    erp_cli = root / "erp.ps1"
    q_script = erpquery / "erp_query.py"
    p_script = erpquery / "perm_flow.py"
    for f in (bridge, erp_cli, q_script, p_script):
        f.write_text("# stub\n", encoding="utf-8")

    cfg = {
        "features": {
            "query": True,
            "export": True,
            "perm_apply": True,
            "perm_decide": True,
            "write": True,
            "group_write": False,
            **(features or {}),
        },
        "po_write_allowlist": {"dingtalk_ids": po_allow or [], "wecom_ids": []},
        "stock_pick_allowlist": {"dingtalk_ids": pick_allow or [], "wecom_ids": []},
        "purchase_inbound_allowlist": {"dingtalk_ids": inbound_allow or [], "wecom_ids": []},
        "admin": {"dingtalk_ids": admin_ids or [], "wecom_ids": []},
        "paths": {
            "root": str(root),
            "bridge": str(bridge),
            "erp_cli": str(erp_cli),
            "sessions_dir": str(sessions),
        },
    }
    if protected_ops is not None:
        cfg["protected_ops"] = protected_ops

    cfg_path = prompt_dir / "erp-agent-config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("DWS_AGENT_CONFIG", str(cfg_path))
    monkeypatch.setenv("DWS_ERP_QUERY_SCRIPT", str(q_script))
    monkeypatch.setenv("DWS_PERM_FLOW_SCRIPT", str(p_script))
    monkeypatch.setenv("DWS_ERP_EXPORT_DIR", str(exports))
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-secret-key-erp-legacy")
    state_dir = root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NUVO_ERP_PO_PREVIEW_STORE", str(state_dir / "erp_po_preview_used.json"))
    monkeypatch.setenv("NUVO_ERP_STOCK_PICK_PREVIEW_STORE", str(state_dir / "erp_stock_pick_preview_used.json"))
    monkeypatch.setenv("NUVO_ERP_PURCHASE_INBOUND_PREVIEW_STORE", str(state_dir / "erp_purchase_inbound_preview_used.json"))

    map_path = root / "erp-wecom-map.json"
    if create_wecom_map:
        payload = wecom_map if wecom_map is not None else {"by_wecom_id": {}}
        map_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(map_path))
    else:
        monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(tmp_path / "missing-map.json"))

    return {
        "root": root,
        "sessions": sessions,
        "exports": exports,
        "bridge": bridge,
        "erp_cli": erp_cli,
        "q_script": q_script,
        "p_script": p_script,
        "cfg": cfg_path,
        "map": map_path,
    }


def _make_session(paths: dict[str, Path], bh: str, db: str = "newnuvo") -> Path:
    sf = paths["sessions"] / f"erp-{bh}-{db}.json"
    sf.write_text("{}", encoding="utf-8")
    return sf


def test_erp_service_registers_all_five_legacy_tools_and_locks() -> None:
    tools = {t["name"]: t for t in erp_service.describe_tools()["tools"]}
    assert tools["erp_query"]["lock"] == "erp"
    assert tools["erp_perm"]["lock"] == "erp"
    assert tools["erp_po"]["lock"] == "erp_write"
    assert tools["erp_po"]["dry_run_when"] == {"commit": False}
    assert tools["erp_stock_pick"]["lock"] == "erp_write"
    assert tools["erp_stock_pick"]["dry_run_when"] == {"commit": False}
    assert tools["erp_purchase_inbound"]["lock"] == "erp_write"
    assert tools["erp_purchase_inbound"]["dry_run_when"] == {"commit": False}
    # Existing tools and legacy alias remain intact.
    for existing in (
        "check_stock",
        "stock_out_2001",
        "stock_draft",
        "erp_plan_draft",
        "erp_po_confirm_list",
        "erp_po_confirm",
        "erp_mrp_compile_list",
        "erp_mrp_compile",
        "erp_cg_plan_draft",
    ):
        assert existing in tools
    assert "draft" in erp_service.TOOL_ROUTER


def test_erp_service_cli_describe_smoke() -> None:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "adapters" / "erp" / "erp_service.py"), "--describe"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    data = json.loads(proc.stdout)
    names = {t["name"] for t in data["tools"]}
    assert {"erp_query", "erp_perm", "erp_po", "erp_stock_pick", "erp_purchase_inbound"}.issubset(names)


# --------------------------------------------------------------------------- erp_query


def test_erp_query_list_and_prefixed_service_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_erp_env(tmp_path, monkeypatch)
    seen: list[tuple[list[str], dict[str, str], float]] = []

    def fake_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        seen.append((cmd, env, timeout_s))
        return 0, "| key | 名称 |\n|---|---|\n| stock | 库存 |", ""

    monkeypatch.setenv("DWS_TASK_CONTEXT_FILE", "/should/be/stripped.json")
    res = erp_query.handle_request({"arguments": {"query": "list"}, "caller": {}}, runner=fake_runner)
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert seen[0][0][-1] == "list"
    assert "--wecom-id" not in seen[0][0]
    assert "DWS_TASK_CONTEXT_FILE" not in seen[0][1]
    assert "DWS_TASK_CONTEXT" not in seen[0][1]

    # Service prefix routing hits erp_query handler (fails cleanly on missing script when env unset).
    monkeypatch.delenv("DWS_ERP_QUERY_SCRIPT")
    with pytest.raises(AdapterError) as exc:
        erp_service.handle_request({"tool": "mcp__erp__erp_query", "arguments": {"query": "list"}})
    assert exc.value.code == "SCRIPT_MISSING"


def test_erp_query_identity_wecom_map_and_gateway_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_erp_env(
        tmp_path,
        monkeypatch,
        wecom_map={"by_wecom_id": {"u1": {"bh": "zly"}, "u_ask": {"bh": "ask"}, "dws:u2": {"bh": "wxj"}}},
    )
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_runner(cmd: list[str], env: dict[str, str], _t: float) -> tuple[int, str, str]:
        calls.append((cmd, env))
        return 0, "查询：库存　行数：1", ""

    # Bare id matched from dws:<id> caller
    erp_query.handle_request(
        {"arguments": {"query": "stock", "item": "A1"}, "caller": {"contact_id": "dws:u1", "chat_type": "dm"}},
        runner=fake_runner,
    )
    assert "--wecom-id" in calls[-1][0] and "u1" in calls[-1][0]
    ctx = json.loads(calls[-1][1]["DWS_TASK_CONTEXT"])
    assert ctx["contact_id"] == "u1"

    # Prefixed dws:<id> matched exactly
    erp_query.handle_request(
        {"arguments": {"query": "stock", "item": "A1"}, "caller": {"contact_id": "dws:u2", "chat_type": "dm"}},
        runner=fake_runner,
    )
    assert calls[-1][0][calls[-1][0].index("--wecom-id") + 1] == "dws:u2"

    # Pending bh=ask fails closed even when gateway accounts exist
    with pytest.raises(AdapterError) as exc_ask:
        erp_query.handle_request(
            {
                "arguments": {"query": "stock"},
                "caller": {"contact_id": "dws:u_ask", "accounts": {"erp": {"newnuvo": "op1"}}},
            },
            runner=fake_runner,
        )
    assert exc_ask.value.code == "UNBOUND_ERP_ACCOUNT"

    # Missing wecom-map falls back to caller.accounts.erp using --bh (no DWS_TASK_CONTEXT)
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", str(tmp_path / "does-not-exist.json"))
    erp_query.handle_request(
        {
            "arguments": {"query": "stock", "db": "hangka"},
            "caller": {"contact_id": "dws:u_gw", "accounts": {"erp": {"hangka": "gwop"}}},
        },
        runner=fake_runner,
    )
    assert calls[-1][0][calls[-1][0].index("--bh") + 1] == "gwop"
    assert "--wecom-id" not in calls[-1][0]
    assert "DWS_TASK_CONTEXT" not in calls[-1][1]

    # Neither map nor gateway account -> UNBOUND_ERP_ACCOUNT
    with pytest.raises(AdapterError) as exc_none:
        erp_query.handle_request({"arguments": {"query": "stock"}, "caller": {"contact_id": "dws:ghost"}}, runner=fake_runner)
    assert exc_none.value.code == "UNBOUND_ERP_ACCOUNT"

    # Cross-channel collision check: wecom:u2 must not match dws:u2
    _setup_erp_env(tmp_path, monkeypatch, wecom_map={"by_wecom_id": {"dws:u2": {"bh": "wxj"}}})
    with pytest.raises(AdapterError) as exc_ch:
        erp_query.handle_request(
            {"arguments": {"query": "stock"}, "caller": {"contact_id": "wecom:u2"}},
            runner=fake_runner,
        )
    assert exc_ch.value.code == "UNBOUND_ERP_ACCOUNT"


def test_erp_query_export_traversal_deliver_and_feature_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_erp_env(tmp_path, monkeypatch, wecom_map={"by_wecom_id": {"u1": {"bh": "zly"}}})
    lane_dir = tmp_path / "lane_erp"
    caller = {"contact_id": "dws:u1", "chat_type": "dm", "conversation_id": "cid-1", "lane_dir": str(lane_dir)}

    # Disallow identity spoofing & flag injection
    with pytest.raises(AdapterError) as exc_unk:
        erp_query.handle_request({"arguments": {"query": "stock", "wecom_id": "admin"}, "caller": caller})
    assert exc_unk.value.code == "UNKNOWN_ARG"
    with pytest.raises(AdapterError) as exc_flag:
        erp_query.handle_request({"arguments": {"query": "stock", "item": "--db"}, "caller": caller})
    assert exc_flag.value.code == "INVALID_ARG"

    # Path traversal defenses
    for bad_name in ("../escape.xlsx", "/etc/passwd.xlsx", r"C:evil.xlsx", "sub/a.xlsx", "CON.xlsx", "x.exe", "bad..a.csv"):
        with pytest.raises(AdapterError) as exc_path:
            erp_query.handle_request({"arguments": {"query": "stock_sum", "export": bad_name}, "caller": caller})
        assert exc_path.value.code == "INVALID_EXPORT_PATH"

    # Symlink escape blocked
    sym_dir = lane_dir / "exports"
    sym_dir.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.xlsx"
    outside.write_bytes(b"secret")
    link = sym_dir / "link.xlsx"
    link.symlink_to(outside)
    with pytest.raises(AdapterError) as exc_sym:
        erp_query.handle_request({"arguments": {"query": "stock_sum", "export": "link.xlsx"}, "caller": caller})
    assert exc_sym.value.code == "INVALID_EXPORT_PATH"

    # deliver=False saves file without calling deliver_fn
    deliver_calls: list[tuple[Path, dict[str, Any], str]] = []

    def fake_deliver(file_path: Path, c: dict[str, Any], *, label: str = "") -> dict[str, Any]:
        deliver_calls.append((file_path, c, label))
        return {"mode": "pushed", "message": "已私信推送文件。"}

    def write_export_runner(cmd: list[str], _env: dict[str, str], _t: float) -> tuple[int, str, str]:
        out_file = Path(cmd[cmd.index("--out") + 1])
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(b"xlsx-data")
        return 0, f"已导出 12 行到 {out_file}", ""

    r_hold = erp_query.handle_request(
        {"arguments": {"query": "stock_sum", "export": "库存.xlsx", "deliver": False}, "caller": caller},
        runner=write_export_runner,
        deliver_fn=fake_deliver,
    )
    assert r_hold["exported"] is True and r_hold["delivered"] is False
    assert not deliver_calls
    assert "deliver=false" in r_hold["text"]

    # deliver=True invokes deliver_fn and hides full local path
    r_push = erp_query.handle_request(
        {"arguments": {"query": "stock_sum", "export": "库存2.xlsx", "deliver": True}, "caller": caller},
        runner=write_export_runner,
        deliver_fn=fake_deliver,
    )
    assert r_push["exported"] is True and r_push["delivered"] is True
    assert len(deliver_calls) == 1 and deliver_calls[0][2] == "zly"
    assert str(paths["exports"]) not in r_push["text"]
    assert "库存2.xlsx" in r_push["text"] and "已私信推送文件。" in r_push["text"]

    # Non-exported stdout skips delivery even with deliver=True
    r_empty = erp_query.handle_request(
        {"arguments": {"query": "stock_sum", "export": "empty.xlsx", "deliver": True}, "caller": caller},
        runner=lambda _c, _e, _t: (0, "（无数据）", ""),
        deliver_fn=fake_deliver,
    )
    assert r_empty["exported"] is False and len(deliver_calls) == 1

    # Exit code 2 returns readable Chinese text with ok=False and denied=True
    r_deny = erp_query.handle_request(
        {"arguments": {"query": "price"}, "caller": caller},
        runner=lambda _c, _e, _t: (2, "无权限访问菜单 010799", ""),
    )
    assert r_deny["ok"] is False and r_deny["denied"] is True and r_deny["exit_code"] == 2
    assert "无权限访问菜单 010799" in r_deny["text"]

    # Empty stdout fails hard
    with pytest.raises(AdapterError) as exc_empty:
        erp_query.handle_request(
            {"arguments": {"query": "stock"}, "caller": caller},
            runner=lambda _c, _e, _t: (1, "", "boom"),
        )
    assert exc_empty.value.code == "ERP_QUERY_ERROR"

    # Feature gates: export=False strips --out and adds note; query=False raises FEATURE_DISABLED
    _setup_erp_env(tmp_path, monkeypatch, features={"export": False}, wecom_map={"by_wecom_id": {"u1": {"bh": "zly"}}})
    seen_cmd: list[str] = []

    def cap_runner(cmd: list[str], _e: dict[str, str], _t: float) -> tuple[int, str, str]:
        seen_cmd[:] = cmd
        return 0, "表格正文", ""

    r_exp_off = erp_query.handle_request(
        {"arguments": {"query": "stock_sum", "export": "a.xlsx"}, "caller": caller},
        runner=cap_runner,
    )
    assert "--out" not in seen_cmd
    assert "导出功能暂时关闭" in r_exp_off["text"]

    _setup_erp_env(tmp_path, monkeypatch, features={"query": False}, wecom_map={"by_wecom_id": {"u1": {"bh": "zly"}}})
    with pytest.raises(AdapterError) as exc_qoff:
        erp_query.handle_request({"arguments": {"query": "stock"}, "caller": caller}, runner=cap_runner)
    assert exc_qoff.value.code == "FEATURE_DISABLED"


# --------------------------------------------------------------------------- erp_perm


def test_erp_perm_actions_gates_and_temp_context_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_erp_env(tmp_path, monkeypatch, wecom_map={"by_wecom_id": {"u_admin": {"bh": "mll"}}})
    caller = {"contact_id": "dws:u_admin", "chat_type": "dm"}
    recorded: list[tuple[list[str], dict[str, str], str]] = []

    def fake_runner(cmd: list[str], env: dict[str, str], _t: float) -> tuple[int, str, str]:
        ctx_file = env.get("DWS_TASK_CONTEXT_FILE", "")
        ctx_raw = Path(ctx_file).read_text(encoding="utf-8") if ctx_file and Path(ctx_file).is_file() else ""
        recorded.append((cmd, env, ctx_raw))
        return 0, "操作完成", ""

    r_apply = erp_perm.handle_request(
        {"arguments": {"action": "apply", "menus": ["库存总帐查询", "010707"], "applicant": "张三", "reason": "对账"}, "caller": caller},
        runner=fake_runner,
    )
    assert r_apply["ok"] is True and r_apply["accepted"] is True
    assert recorded[-1][0][2:] == [
        "apply",
        "--menu",
        "库存总帐查询",
        "--menu",
        "010707",
        "--applicant",
        "张三",
        "--reason",
        "对账",
        "--wecom-id",
        "u_admin",
    ]
    ctx_path = Path(recorded[-1][1]["DWS_TASK_CONTEXT_FILE"])
    assert not ctx_path.exists()  # cleaned up after call
    assert json.loads(recorded[-1][2])["contact_id"] == "u_admin"

    erp_perm.handle_request(
        {"arguments": {"action": "decide", "request_id": "QX-20261223-01", "decision": "reject", "note": "不需要"}, "caller": caller},
        runner=fake_runner,
    )
    assert recorded[-1][0][2:7] == ["decide", "--id", "QX-20261223-01", "--decision", "reject"]

    erp_perm.handle_request(
        {"arguments": {"action": "bind", "target": "dt_9", "bh": "zly", "note": "转正", "force": True}, "caller": caller},
        runner=fake_runner,
    )
    assert "--force" in recorded[-1][0] and "--target" in recorded[-1][0] and "--bh" in recorded[-1][0]

    # list allowed with empty caller
    r_list = erp_perm.handle_request({"arguments": {"action": "list"}, "caller": {}}, runner=fake_runner)
    assert r_list["ok"] is True
    assert recorded[-1][0][-2:] == ["--wecom-id", ""]

    # non-list requires caller identity
    with pytest.raises(AdapterError) as exc_nocid:
        erp_perm.handle_request({"arguments": {"action": "whois", "name": "张三"}, "caller": {}}, runner=fake_runner)
    assert exc_nocid.value.code == "UNBOUND_ERP_ACCOUNT"

    # Validation checks
    for bad_args in (
        {"action": "apply", "menus": []},
        {"action": "decide", "request_id": "QX-1"},
        {"action": "whois"},
        {"action": "bind", "target": "u"},
        {"action": "unbind"},
        {"action": "apply", "menus": ["--flag"]},
    ):
        with pytest.raises(AdapterError):
            erp_perm.handle_request({"arguments": bad_args, "caller": caller}, runner=fake_runner)

    # Exit code 2 returned as readable response with ok=False
    r_denied = erp_perm.handle_request(
        {"arguments": {"action": "decide", "request_id": "QX-1", "decision": "approve"}, "caller": caller},
        runner=lambda _c, _e, _t: (2, "只有管理员可以审批权限申请。", ""),
    )
    assert r_denied["ok"] is False and r_denied["accepted"] is False and r_denied["exit_code"] == 2
    assert "只有管理员可以审批权限申请。" in r_denied["text"]

    # Feature gates
    _setup_erp_env(tmp_path, monkeypatch, features={"perm_apply": False, "perm_decide": False})
    with pytest.raises(AdapterError) as exc_pa:
        erp_perm.handle_request({"arguments": {"action": "apply", "menus": ["010707"]}, "caller": caller}, runner=fake_runner)
    assert exc_pa.value.code == "FEATURE_DISABLED"
    with pytest.raises(AdapterError) as exc_pd:
        erp_perm.handle_request(
            {"arguments": {"action": "decide", "request_id": "QX-1", "decision": "approve"}, "caller": caller},
            runner=fake_runner,
        )
    assert exc_pd.value.code == "FEATURE_DISABLED"


# --------------------------------------------------------------------------- erp_po


def test_erp_po_gates_validation_and_ps_invocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_erp_env(
        tmp_path,
        monkeypatch,
        po_allow=["u_po", "u_prot"],
        wecom_map={"by_wecom_id": {"u_po": {"bh": "kss", "dbs": ["newnuvo"]}, "u_prot": {"bh": "mll"}}},
    )
    _make_session(paths, "kss", "newnuvo")
    caller = {"contact_id": "dws:u_po", "chat_type": "dm"}

    # DM-only & synthetic & allowlist & protected op & dbs checks
    with pytest.raises(AdapterError) as exc_grp:
        erp_po.handle_request({"arguments": {"action": "cancel", "stock_no": "PO1234"}, "caller": {**caller, "chat_type": "group"}})
    assert exc_grp.value.code == "DM_ONLY"
    with pytest.raises(AdapterError) as exc_syn:
        erp_po.handle_request({"arguments": {"action": "cancel", "stock_no": "PO1234"}, "caller": {**caller, "synthetic": True}})
    assert exc_syn.value.code == "DM_ONLY"
    with pytest.raises(AdapterError) as exc_allow:
        erp_po.handle_request({"arguments": {"action": "cancel", "stock_no": "PO1234"}, "caller": {"contact_id": "dws:stranger", "chat_type": "dm"}})
    assert exc_allow.value.code == "NOT_ALLOWLISTED"
    with pytest.raises(AdapterError) as exc_prot:
        erp_po.handle_request({"arguments": {"action": "cancel", "stock_no": "PO1234"}, "caller": {"contact_id": "dws:u_prot", "chat_type": "dm"}})
    assert exc_prot.value.code == "PROTECTED_OPERATOR"
    with pytest.raises(AdapterError) as exc_db:
        erp_po.handle_request({"arguments": {"action": "cancel", "db": "maixu", "stock_no": "PO1234"}, "caller": caller})
    assert exc_db.value.code == "UNBOUND_ERP_ACCOUNT"

    # Dry-run create + validation + output sanitization
    ps_calls: list[tuple[Path, list[str]]] = []
    plan_docs: list[dict[str, Any]] = []

    def fake_ps(script: Path, args: list[str], _t: float) -> tuple[int, str]:
        ps_calls.append((script, args))
        if args and args[0] == "tx-plan" and "-PlanFile" in args:
            fp = Path(args[args.index("-PlanFile") + 1])
            plan_docs.append(json.loads(fp.read_text(encoding="utf-8")))
        return 0, r"ok D:\work\sksoft-erp\erp.ps1 cg_stock_master"

    r_dry = erp_po.handle_request(
        {
            "arguments": {
                "action": "create",
                "client": "00123",
                "items": [
                    {"item_no": "712KB3", "qty": 200.5, "price": 1.25},
                    {"item_no": "A002", "qty": 10, "price": 0},
                ],
                "delivery_date": "2026-12-30",
                "money_code": "usd",
                "tax_rate": 13,
            },
            "caller": caller,
        },
        ps_runner=fake_ps,
    )
    assert r_dry["ok"] is True and r_dry["commit"] is False
    assert r_dry["preview_token"].startswith("ppo.")
    assert f"preview_token={r_dry['preview_token']}" in r_dry["text"]
    assert "[internal-path]" in r_dry["text"] and "ERP基础表" in r_dry["text"] and "erp.ps1" not in r_dry["text"]
    assert ps_calls[0][1] == ["ensure", "-Bh", "kss", "-Database", "newnuvo"]
    exec_args = ps_calls[1][1]
    assert exec_args[0] == "tx-plan" and "-PlanFile" in exec_args
    assert "-Commit" not in exec_args and "-Note" not in exec_args
    po_plan = plan_docs[-1]
    assert po_plan["op"] == "po-new" and po_plan["menu_cdbhs"] == ["010707"]
    po_sql = "\n".join(po_plan["stmts"])
    assert "'712KB3'" in po_sql and "'A002'" in po_sql and "'USD'" in po_sql

    # Commit requires 4..200 single-line note
    with pytest.raises(AdapterError) as exc_note:
        erp_po.handle_request(
            {"arguments": {"action": "cancel", "stock_no": "PO1234", "commit": True, "note": "好"}, "caller": caller},
            ps_runner=fake_ps,
        )
    assert exc_note.value.code == "INVALID_ARG"

    r_cancel_dry = erp_po.handle_request(
        {"arguments": {"action": "cancel", "stock_no": "PO1234", "commit": False}, "caller": {**caller, "run_id": "po-run-1"}},
        ps_runner=fake_ps,
    )
    assert r_cancel_dry["preview_token"].startswith("ppo.")
    r_cancel = erp_po.handle_request(
        {
            "arguments": {
                "action": "cancel",
                "stock_no": "PO1234",
                "commit": True,
                "preview_token": r_cancel_dry["preview_token"],
                "note": "柯尚水同意取消",
            },
            "caller": {**caller, "run_id": "po-run-2"},
        },
        ps_runner=fake_ps,
    )
    assert r_cancel["commit"] is True
    assert ps_calls[-1][1][0] == "tx-plan" and "-Commit" in ps_calls[-1][1] and "-Note" not in ps_calls[-1][1]
    cancel_plan = plan_docs[-1]
    assert cancel_plan["op"] == "po-status-cancel" and cancel_plan["menu_cdbhs"] == ["010711"]
    assert cancel_plan["target"] == "PO1234" and cancel_plan["note"] == "柯尚水同意取消"

    # Invalid calendar date rejected
    with pytest.raises(AdapterError):
        erp_po.handle_request(
            {
                "arguments": {
                    "action": "create",
                    "client": "001",
                    "items": [{"item_no": "X1", "qty": 1}],
                    "delivery_date": "2026-02-30",
                },
                "caller": caller,
            },
            ps_runner=fake_ps,
        )

    # Verify default subprocess runner uses shell=False and strips ERP_* env vars
    monkeypatch.setenv("ERP_SECRET_LEAK", "should-strip")
    seen_sub: dict[str, Any] = {}

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> Any:
        seen_sub["cmd"] = cmd
        seen_sub["kwargs"] = kwargs
        return type("P", (), {"returncode": 0, "stdout": b"ok", "stderr": b""})()

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    rc, out = erp_po._default_ps_runner(paths["erp_cli"], ["po-status", "PO1234"], 10.0)
    assert rc == 0 and out == "ok"
    assert seen_sub["kwargs"]["shell"] is False
    assert "ERP_SECRET_LEAK" not in seen_sub["kwargs"]["env"]

    # Missing config fails closed
    monkeypatch.setenv("DWS_AGENT_CONFIG", str(tmp_path / "missing-cfg.json"))
    with pytest.raises(AdapterError) as exc_cfg:
        erp_po.handle_request({"arguments": {"action": "cancel", "stock_no": "PO1234"}, "caller": caller})
    assert exc_cfg.value.code == "CONFIG_UNAVAILABLE"

    # Fallback to caller.accounts.erp when map file absent
    _setup_erp_env(tmp_path, monkeypatch, po_allow=["u_gw"], create_wecom_map=False)
    _make_session(paths, "gwop", "newnuvo")
    ps_calls.clear()
    r_fb = erp_po.handle_request(
        {
            "arguments": {"action": "cancel", "stock_no": "PO5678"},
            "caller": {"contact_id": "dws:u_gw", "chat_type": "dm", "accounts": {"erp": {"newnuvo": "gwop"}}},
        },
        ps_runner=fake_ps,
    )
    assert r_fb["operator"] == "gwop"


# --------------------------------------------------------------------------- erp_stock_pick


def test_erp_stock_pick_plan_lines_and_create(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_erp_env(
        tmp_path,
        monkeypatch,
        pick_allow=["u_pick"],
        wecom_map={"by_wecom_id": {"u_pick": {"bh": "wxl"}}},
    )
    _make_session(paths, "wxl", "newnuvo")
    caller = {"contact_id": "dws:u_pick", "chat_type": "dm"}

    sql_seen: list[str] = []

    def fake_pipe(db: str, sql: str, max_rows: int) -> dict[str, Any]:
        sql_seen.append(sql)
        assert db == "newnuvo" and max_rows == 50
        return {
            "ok": True,
            "cols": ["plan_xh"],
            "rows": [["101", "PO.26", "P1", "C1", "I1", "电阻|贴片", "01", "A1", "10", "2", "8", "50", "0.5", "未完"]],
        }

    r_plan = erp_stock_pick.handle_request(
        {"arguments": {"action": "plan_lines", "order_no": "PO.26", "warehouse": "01", "limit": 50}, "caller": caller},
        pipe_query=fake_pipe,
    )
    assert r_plan["ok"] is True
    assert r_plan["truncated"] is False
    assert "电阻/贴片" in r_plan["text"]
    assert "ISNULL(m.xqsl, 0) > ISNULL(m.sfsl, 0)" in sql_seen[0]

    # exact_order + product_no + limit=2000 + truncated flag
    sql_exact: list[str] = []

    def fake_pipe_exact(db: str, sql: str, max_rows: int) -> dict[str, Any]:
        sql_exact.append(sql)
        assert db == "newnuvo" and max_rows == 2000
        return {
            "ok": True,
            "cols": ["plan_xh"],
            "rows": [["1", "PO.211490", "02X6000001AQ", "01X600DYZJAQ", "N0SX300DYZJAQ", "板", "01", "", "100", "0", "100", "50", "1", "发料"]],
        }

    r_exact = erp_stock_pick.handle_request(
        {
            "arguments": {
                "action": "plan_lines",
                "order_no": "PO.211490",
                "product_no": "02X6000001AQ",
                "exact_order": True,
                "limit": 2500,
            },
            "caller": caller,
        },
        pipe_query=fake_pipe_exact,
    )
    assert r_exact["ok"] is True
    assert r_exact["truncated"] is False
    assert "RTRIM(ISNULL(m.order_no,'')) = 'PO.211490'" in sql_exact[0]
    assert "RTRIM(ISNULL(m.m_item_no,'')) = '02X6000001AQ'" in sql_exact[0]

    r_trunc = erp_stock_pick.handle_request(
        {"arguments": {"action": "plan_lines", "order_no": "PO.26", "limit": 1}, "caller": caller},
        pipe_query=lambda _d, _s, m: {
            "ok": True,
            "cols": ["plan_xh"],
            "rows": [["1", "PO.26", "P1", "C1", "I1", "N", "01", "", "10", "0", "10", "0", "0", "发料"]] if m == 1 else [],
        },
    )
    assert r_trunc["truncated"] is True
    assert "结果可能不完整" in r_trunc["text"]

    for bad_filter in (
        {"action": "plan_lines", "order_no": "PO.26", "product_no": "-flag"},
        {"action": "plan_lines", "order_no": "PO.26", "product_no": "P';DROP TABLE x"},
        {"action": "plan_lines", "order_no": "PO.26", "exact_order": "yes"},
    ):
        with pytest.raises(AdapterError) as exc_bad:
            erp_stock_pick.handle_request({"arguments": bad_filter, "caller": caller}, pipe_query=fake_pipe)
        assert exc_bad.value.code == "INVALID_ARG"

    with pytest.raises(AdapterError):
        erp_stock_pick.handle_request(
            {"arguments": {"action": "plan_lines", "order_no": "PO';DROP TABLE x"}, "caller": caller},
            pipe_query=fake_pipe,
        )

    ps_calls: list[list[str]] = []

    def fake_ps(_script: Path, args: list[str], _t: float) -> tuple[int, str]:
        ps_calls.append(args)
        return 0, "ok f2026122301 kc_kczz"

    create_items = [
        {"item_no": "IT1", "qty": 5},
        {"item_no": "IT2", "qty": 3, "price": 1.5, "location": "A-01", "order_no": "PO1", "plan_xh": "123"},
    ]
    r_create_dry = erp_stock_pick.handle_request(
        {
            "arguments": {"action": "create", "warehouse": "01", "items": create_items, "commit": False},
            "caller": {**caller, "run_id": "sp-run-1"},
        },
        ps_runner=fake_ps,
    )
    assert r_create_dry["preview_token"].startswith("pspick.")
    ps_calls.clear()
    r_create = erp_stock_pick.handle_request(
        {
            "arguments": {
                "action": "create",
                "warehouse": "01",
                "items": create_items,
                "commit": True,
                "preview_token": r_create_dry["preview_token"],
                "note": "王晓莲同意开立领料单",
            },
            "caller": {**caller, "run_id": "sp-run-2"},
        },
        ps_runner=fake_ps,
    )
    assert r_create["ok"] is True and r_create["commit"] is True
    assert "ERP业务表" in r_create["text"]
    exec_args = ps_calls[1]
    assert exec_args[0] == "tx-plan" and "-PlanFile" in exec_args
    assert "-Commit" in exec_args and "-Note" not in exec_args

    # Reject non-numeric plan_xh and extra fields
    with pytest.raises(AdapterError):
        erp_stock_pick.handle_request(
            {"arguments": {"action": "create", "warehouse": "01", "items": [{"item_no": "IT1", "qty": 1, "plan_xh": "abc"}]}, "caller": caller},
            ps_runner=fake_ps,
        )
    with pytest.raises(AdapterError) as exc_ev:
        erp_stock_pick.handle_request(
            {"arguments": {"action": "create", "warehouse": "01", "event_no": "2001", "items": [{"item_no": "IT1", "qty": 1}]}, "caller": caller},
            ps_runner=fake_ps,
        )
    assert exc_ev.value.code == "UNKNOWN_ARG"


def test_erp_stock_pick_large_batch_uses_items_file_and_caps_at_2000(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _setup_erp_env(
        tmp_path,
        monkeypatch,
        pick_allow=["u_wxl"],
        wecom_map={"by_wecom_id": {"u_wxl": {"bh": "wxl"}}},
    )
    _make_session(paths, "wxl", "newnuvo")
    caller = {"contact_id": "dws:u_wxl", "chat_type": "dm"}

    big_items = [
        {
            "item_no": f"1J201N{idx:04d}AQ",
            "qty": idx + 1,
            "location": "1-12-3-4-02",
            "order_no": "PO.513915-美-4",
            "plan_xh": str(930000 + idx),
        }
        for idx in range(250)
    ]
    captured: dict[str, Any] = {}

    def fake_ps(_script: Path, args: list[str], timeout_s: float) -> tuple[int, str]:
        if args[0] == "tx-plan":
            captured["args"] = list(args)
            captured["timeout_s"] = timeout_s
            fp = Path(args[args.index("-PlanFile") + 1])
            captured["file_path"] = fp
            captured["file_existed"] = fp.is_file()
            captured["plan_doc"] = json.loads(fp.read_text(encoding="utf-8"))
        return 0, "f202605963~2002~f~新单~250~-~250~250~250~31375.0000"

    res = erp_stock_pick.handle_request(
        {"arguments": {"action": "create", "warehouse": "01", "items": big_items, "commit": False}, "caller": caller},
        ps_runner=fake_ps,
    )
    assert res["ok"] is True
    assert "-PlanFile" in captured["args"]
    assert "-Items" not in captured["args"]
    assert captured["timeout_s"] == 180.0
    assert captured["file_existed"] is True
    plan_doc = captured["plan_doc"]
    assert plan_doc["op"] == "stock-new" and plan_doc["menu_cdbhs"] == ["011008"]
    insert_lines = [s for s in plan_doc["stmts"] if s.startswith("INSERT kc_account_detail(")]
    assert len(insert_lines) == 250
    assert "'1J201N0000AQ'" in insert_lines[0] and "'PO.513915-美-4'" in insert_lines[0] and "'930000'" in insert_lines[0]
    assert not captured["file_path"].exists()
    assert not captured["file_path"].parent.exists()

    # Over 2000 lines must be rejected
    with pytest.raises(AdapterError) as exc_max:
        erp_stock_pick.handle_request(
            {
                "arguments": {
                    "action": "create",
                    "warehouse": "01",
                    "items": [{"item_no": "IT1", "qty": 1} for _ in range(2001)],
                },
                "caller": caller,
            },
            ps_runner=fake_ps,
        )
    assert exc_max.value.code == "INVALID_ARG"

    # erp.ps1 must stay pure CRLF and advertise -PlanFile / -TimeoutSec (Wave 3)
    ps1_raw = (Path(__file__).resolve().parents[1] / "services" / "sksoft_erp" / "erp.ps1").read_bytes()
    assert b"\r\n" in ps1_raw and b"\n" not in ps1_raw.replace(b"\r\n", b"")
    assert b"$PlanFile" in ps1_raw and b"-PlanFile" in ps1_raw
    assert b"$TimeoutSec" in ps1_raw and b"-TimeoutSec" in ps1_raw


# --------------------------------------------------------------------------- erp_purchase_inbound


def test_erp_purchase_inbound_po_lines_create_and_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_erp_env(
        tmp_path,
        monkeypatch,
        inbound_allow=["u_in"],
        wecom_map={"by_wecom_id": {"u_in": {"bh": "zly"}}},
    )
    _make_session(paths, "zly", "newnuvo")
    caller = {"contact_id": "dws:u_in", "chat_type": "dm"}

    # Unknown action must NOT fall through to create
    with pytest.raises(AdapterError) as exc_act:
        erp_purchase_inbound.handle_request({"arguments": {"action": "delete", "po_no": "2026003089"}, "caller": caller})
    assert exc_act.value.code == "INVALID_ARG"

    def fake_pipe(_db: str, _sql: str, _max_rows: int) -> dict[str, Any]:
        return {
            "ok": True,
            "cols": [
                "po_no", "po_status", "client_no", "supplier_name", "money_code", "stock_man",
                "po_xh", "item_no", "item_name", "unit", "po_qty", "delivered_qty", "pend_qty",
                "price", "line_status", "loc_rows", "erp_loc", "default_loc",
            ],
            "rows": [
                ["2026003089", "已确认", "S001", "测试供应商", "RMB", "柯尚水", "1", "M1", "电阻", "只", "100", "20", "10", "1.2", "未完", "2", "A1", ""],
                ["2026003089", "已确认", "S001", "测试供应商", "RMB", "柯尚水", "2", "M2", "电容", "只", "50", "0", "0", "0.5", "未完", "0", "", "B2"],
            ],
        }

    r_po = erp_purchase_inbound.handle_request(
        {"arguments": {"action": "po_lines", "po_no": "2026003089", "warehouse": "01"}, "caller": caller},
        pipe_query=fake_pipe,
    )
    assert r_po["ok"] is True
    assert "⚠️多货位(2)禁自动入库" in r_po["text"]
    assert "首次入该仓" in r_po["text"]
    assert "| 70 |" in r_po["text"]

    # Reject duplicate po_xh and bool po_xh
    with pytest.raises(AdapterError):
        erp_purchase_inbound.handle_request(
            {
                "arguments": {
                    "action": "create",
                    "po_no": "2026003089",
                    "delivery_no": "2103238",
                    "items": [{"po_xh": 1, "qty": 10}, {"po_xh": 1, "qty": 5}],
                },
                "caller": caller,
            }
        )
    with pytest.raises(AdapterError):
        erp_purchase_inbound.handle_request(
            {
                "arguments": {
                    "action": "create",
                    "po_no": "2026003089",
                    "delivery_no": "2103238",
                    "items": [{"po_xh": True, "qty": 10}],
                },
                "caller": caller,
            }
        )

    ps_calls: list[list[str]] = []
    plan_docs: list[dict[str, Any]] = []

    def fake_ps(_script: Path, args: list[str], _t: float) -> tuple[int, str]:
        ps_calls.append(args)
        if args and args[0] == "tx-plan" and "-PlanFile" in args:
            plan_docs.append(json.loads(Path(args[args.index("-PlanFile") + 1]).read_text(encoding="utf-8")))
        return 0, "AC202612001~s202612345~新单~2~S001~30~36.00"

    in_args = {
        "action": "create",
        "po_no": "2026003089",
        "delivery_no": "2103238",
        "items": [{"po_xh": 1, "qty": 10, "location": "A1"}, {"po_xh": 2, "qty": 20}],
        "allow_over": True,
        "allow_loc_mismatch": True,
        "remark": "加急",
    }
    r_in_dry = erp_purchase_inbound.handle_request(
        {"arguments": {**in_args, "commit": False}, "caller": {**caller, "run_id": "pi-run-1"}},
        ps_runner=fake_ps,
    )
    assert r_in_dry["preview_token"].startswith("ppinb.")
    ps_calls.clear()
    r_in = erp_purchase_inbound.handle_request(
        {
            "arguments": {
                **in_args,
                "commit": True,
                "preview_token": r_in_dry["preview_token"],
                "note": "赵利燕确认：PO 2026003089 入库",
            },
            "caller": {**caller, "run_id": "pi-run-2"},
        },
        ps_runner=fake_ps,
    )
    assert r_in["ok"] is True and r_in["commit"] is True
    assert "采购收货单号：AC202612001" in r_in["text"]
    assert "1001 入库单号：s202612345" in r_in["text"]
    exec_args = ps_calls[1]
    assert exec_args[0] == "tx-plan" and "-PlanFile" in exec_args
    assert "-Commit" in exec_args and "-Note" not in exec_args
    ib_plan = plan_docs[-1]
    assert ib_plan["op"] == "po-inbound-new" and ib_plan["menu_cdbhs"] == ["010718", "011001"]
    assert ib_plan["note"] == "赵利燕确认：PO 2026003089 入库"
    ib_sql = "\n".join(ib_plan["stmts"])
    assert "'加急'" in ib_sql and "over-delivery blocked" not in ib_sql and "location mismatch" not in ib_sql


# --------------------------------------------------------------------------- security regressions


def test_export_deliver_identity_chat_type_and_safe_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # parse_caller_identity: dingtalk alias matches dws, mismatches raise CHANNEL_MISMATCH
    assert _export_deliver.parse_caller_identity({"channel": "dingtalk", "contact_id": "dws:123"}) == ("dws", "123")
    assert _export_deliver.parse_caller_identity({"channel": "dws", "contact_id": "dingtalk:123"}) == ("dws", "123")
    assert _export_deliver.parse_caller_identity({"channel": "wecom", "contact_id": "wecom:wob_1"}) == ("wecom", "wob_1")
    with pytest.raises(ValueError, match="CHANNEL_MISMATCH"):
        _export_deliver.parse_caller_identity({"channel": "wecom", "contact_id": "dws:123"})
    with pytest.raises(ValueError, match="CHANNEL_MISMATCH"):
        _export_deliver.parse_caller_identity({"channel": "dws", "contact_id": "wecom:wob_1"})

    # normalize_chat_type: strict mapping, never defaults unknown or "2" to "dm"
    for dm_val in ("dm", "Direct", "PRIVATE", "p2p", "single", "1", 1):
        assert _export_deliver.normalize_chat_type(dm_val) == "dm"
    for grp_val in ("group", "GROUP", "2", 2):
        assert _export_deliver.normalize_chat_type(grp_val) == "group"
    for unk_val in ("", None, "channel", "3", "unknown", True, False):
        assert _export_deliver.normalize_chat_type(unk_val) == "unknown"

    # build_task_context reuses normalize_chat_type
    assert _export_deliver.build_task_context({"contact_id": "dws:123", "chat_type": "2"})["chat_type"] == "group"
    assert _export_deliver.build_task_context({"contact_id": "dws:123"})["chat_type"] == "unknown"
    assert _export_deliver.build_task_context({"contact_id": "dws:123", "chat_type": "weird"})["chat_type"] == "unknown"

    # is_bare_id_allowed_for_channel
    assert _export_deliver.is_bare_id_allowed_for_channel("dws", "") is False
    assert _export_deliver.is_bare_id_allowed_for_channel("dws", "123456") is True
    assert _export_deliver.is_bare_id_allowed_for_channel("dingtalk", "123456") is True
    assert _export_deliver.is_bare_id_allowed_for_channel("dws", "wob_abc") is False
    assert _export_deliver.is_bare_id_allowed_for_channel("wecom", "wob_abc") is True
    assert _export_deliver.is_bare_id_allowed_for_channel("wecom", "123456") is False
    assert _export_deliver.is_bare_id_allowed_for_channel("feishu", "123456") is False

    # build_safe_subprocess_env strips secrets and keeps only base + allowed + extra
    for secret_key in (
        "ICKEY_APPKEY",
        "PULSAR_GATEWAY_SIGNING_KEY",
        "NUVO_PREVIEW_SECRET",
        "DEEPSEEK_API_KEY",
    ):
        monkeypatch.setenv(secret_key, "top-secret")
    monkeypatch.setenv("CUSTOM_ALLOWED", "ok-val")
    env = _export_deliver.build_safe_subprocess_env(
        allowed_keys=("CUSTOM_ALLOWED",),
        extra={"EXTRA_NUM": "42", "SKIP_NONE": None},  # type: ignore[dict-item]
    )
    assert env.get("CUSTOM_ALLOWED") == "ok-val"
    assert env.get("EXTRA_NUM") == "42"
    assert "SKIP_NONE" not in env
    for secret_key in (
        "ICKEY_APPKEY",
        "PULSAR_GATEWAY_SIGNING_KEY",
        "NUVO_PREVIEW_SECRET",
        "DEEPSEEK_API_KEY",
    ):
        assert secret_key not in env


def test_cross_channel_mismatch_and_bare_key_interception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_erp_env(
        tmp_path,
        monkeypatch,
        po_allow=["u_same"],
        pick_allow=["u_same"],
        inbound_allow=["u_same"],
        wecom_map={
            "by_wecom_id": {
                "u_same": {"bh": "zly"},
                "dws:u_pref": {"bh": "wxj"},
                "u_pref": {"bh": "wrong"},
                "wob_only": {"bh": "mll"},
            }
        },
    )
    _make_session(paths, "zly", "newnuvo")

    mismatch_caller = {"channel": "wecom", "contact_id": "dws:u_same", "chat_type": "dm"}
    for mod, args in (
        (erp_query, {"query": "stock"}),
        (erp_perm, {"action": "whois", "name": "张三"}),
        (erp_po, {"action": "cancel", "stock_no": "PO1234"}),
        (erp_stock_pick, {"action": "plan_lines", "order_no": "PO1"}),
        (erp_purchase_inbound, {"action": "po_lines", "po_no": "PO1"}),
    ):
        with pytest.raises(AdapterError) as exc:
            mod.handle_request({"arguments": args, "caller": mismatch_caller})
        assert exc.value.code == "CHANNEL_MISMATCH"

    # Prefixed entry dws:u_pref takes precedence over bare u_pref
    seen_ids: list[str] = []
    erp_query.handle_request(
        {"arguments": {"query": "stock"}, "caller": {"contact_id": "dws:u_pref", "chat_type": "dm"}},
        runner=lambda cmd, _e, _t: (seen_ids.append(cmd[cmd.index("--wecom-id") + 1]) or (0, "ok", "")),
    )
    assert seen_ids == ["dws:u_pref"]

    # Cross-channel bare key interception: wecom:u_same must not match bare u_same; dws:wob_only must not match bare wob_only
    for bad_caller in (
        {"contact_id": "wecom:u_same", "chat_type": "dm"},
        {"contact_id": "dws:wob_only", "chat_type": "dm"},
    ):
        with pytest.raises(AdapterError) as exc_q:
            erp_query.handle_request(
                {"arguments": {"query": "stock"}, "caller": bad_caller},
                runner=lambda _c, _e, _t: (0, "ok", ""),
            )
        assert exc_q.value.code == "UNBOUND_ERP_ACCOUNT"

    # Allowlist also rejects wecom:u_same against bare u_same entry
    for write_mod, write_args in (
        (erp_po, {"action": "cancel", "stock_no": "PO1234"}),
        (erp_stock_pick, {"action": "plan_lines", "order_no": "PO1"}),
        (erp_purchase_inbound, {"action": "po_lines", "po_no": "PO1"}),
    ):
        with pytest.raises(AdapterError) as exc_w:
            write_mod.handle_request({"arguments": write_args, "caller": {"contact_id": "wecom:u_same", "chat_type": "dm"}})
        assert exc_w.value.code == "NOT_ALLOWLISTED"

    # dws:wob_only must not match bare wob_only in write adapters either
    _setup_erp_env(
        tmp_path,
        monkeypatch,
        po_allow=["dws:wob_only"],
        pick_allow=["dws:wob_only"],
        inbound_allow=["dws:wob_only"],
        wecom_map={"by_wecom_id": {"wob_only": {"bh": "zly"}}},
    )
    for write_mod, write_args in (
        (erp_po, {"action": "cancel", "stock_no": "PO1234"}),
        (erp_stock_pick, {"action": "plan_lines", "order_no": "PO1"}),
        (erp_purchase_inbound, {"action": "po_lines", "po_no": "PO1"}),
    ):
        with pytest.raises(AdapterError) as exc_wob:
            write_mod.handle_request({"arguments": write_args, "caller": {"contact_id": "dws:wob_only", "chat_type": "dm"}})
        assert exc_wob.value.code == "UNBOUND_ERP_ACCOUNT"


def test_erp_perm_dm_only_bare_cid_and_env_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_erp_env(
        tmp_path,
        monkeypatch,
        wecom_map={"by_wecom_id": {"dws:0219283016": {"bh": "mll"}}},
    )
    for secret_key in ("ICKEY_APPKEY", "PULSAR_GATEWAY_SIGNING_KEY", "NUVO_PREVIEW_SECRET", "DEEPSEEK_API_KEY"):
        monkeypatch.setenv(secret_key, "secret-value")

    dm_caller = {"contact_id": "dws:0219283016", "chat_type": "dm"}
    action_cases = [
        {"action": "apply", "menus": ["010707"]},
        {"action": "decide", "request_id": "QX-1", "decision": "approve"},
        {"action": "bind", "target": "123456", "bh": "zly"},
        {"action": "unbind", "target": "123456"},
        {"action": "whois", "name": "张三"},
    ]
    for args in action_cases:
        for bad_extra in ({"chat_type": "group"}, {"chat_type": "2"}, {"chat_type": "unknown"}, {"synthetic": True}):
            with pytest.raises(AdapterError) as exc:
                erp_perm.handle_request(
                    {"arguments": args, "caller": {**dm_caller, **bad_extra}},
                    runner=lambda _c, _e, _t: (0, "ok", ""),
                )
            assert exc.value.code == "DM_ONLY"

    # Cross-channel wecom non-wob id fails closed instead of leaking bare digits to perm_flow.py
    with pytest.raises(AdapterError) as exc_wecom:
        erp_perm.handle_request(
            {"arguments": {"action": "whois", "name": "张三"}, "caller": {"contact_id": "wecom:0219283016", "chat_type": "dm"}},
            runner=lambda _c, _e, _t: (0, "ok", ""),
        )
    assert exc_wecom.value.code == "UNBOUND_ERP_ACCOUNT"

    # Prefixed map entry still passes bare_cid to --wecom-id and temp DWS_TASK_CONTEXT_FILE, and isolates secrets
    captured: list[tuple[list[str], dict[str, str], str]] = []

    def cap_runner(cmd: list[str], env: dict[str, str], _t: float) -> tuple[int, str, str]:
        ctx_raw = Path(env["DWS_TASK_CONTEXT_FILE"]).read_text(encoding="utf-8")
        captured.append((cmd, env, ctx_raw))
        return 0, "done", ""

    r_ok = erp_perm.handle_request({"arguments": {"action": "whois", "name": "张三"}, "caller": dm_caller}, runner=cap_runner)
    assert r_ok["ok"] is True
    cmd, env, ctx_raw = captured[0]
    assert cmd[cmd.index("--wecom-id") + 1] == "0219283016"
    assert json.loads(ctx_raw)["contact_id"] == "0219283016"
    assert "DWS_ERP_WECOM_MAP" in env and "DWS_AGENT_CONFIG" in env
    for secret_key in ("ICKEY_APPKEY", "PULSAR_GATEWAY_SIGNING_KEY", "NUVO_PREVIEW_SECRET", "DEEPSEEK_API_KEY"):
        assert secret_key not in env

    # _write_temp_task_context never defaults "2" or missing chat_type to "dm"
    for raw_ct, expected_ct in (("2", "group"), (None, "unknown"), ("weird", "unknown")):
        c = {"contact_id": "dws:0219283016"} if raw_ct is None else {"contact_id": "dws:0219283016", "chat_type": raw_ct}
        ctx_path, ctx_json = erp_perm._write_temp_task_context(c, "0219283016")
        try:
            assert json.loads(ctx_json)["chat_type"] == expected_ct
        finally:
            Path(ctx_path).unlink(missing_ok=True)


def test_erp_query_chat_type_env_isolation_and_rc_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_erp_env(tmp_path, monkeypatch, wecom_map={"by_wecom_id": {"u1": {"bh": "zly"}}})
    for secret_key in ("ICKEY_APPKEY", "PULSAR_GATEWAY_SIGNING_KEY", "NUVO_PREVIEW_SECRET", "DEEPSEEK_API_KEY"):
        monkeypatch.setenv(secret_key, "secret-value")

    seen_envs: list[dict[str, str]] = []

    def cap_runner(_cmd: list[str], env: dict[str, str], _t: float) -> tuple[int, str, str]:
        seen_envs.append(env)
        return 1, "查询异常：数据库超时", ""

    for raw_ct, expected_ct in (("2", "group"), (None, "unknown"), ("mystery", "unknown")):
        caller: dict[str, Any] = {"contact_id": "dws:u1"} if raw_ct is None else {"contact_id": "dws:u1", "chat_type": raw_ct}
        res = erp_query.handle_request({"arguments": {"query": "stock"}, "caller": caller}, runner=cap_runner)
        assert res["ok"] is False and res["exit_code"] == 1
        assert "查询异常：数据库超时" in res["text"]
        env = seen_envs[-1]
        assert json.loads(env["DWS_TASK_CONTEXT"])["chat_type"] == expected_ct
        assert "DWS_ERP_WECOM_MAP" in env and "DWS_AGENT_CONFIG" in env
        for secret_key in ("ICKEY_APPKEY", "PULSAR_GATEWAY_SIGNING_KEY", "NUVO_PREVIEW_SECRET", "DEEPSEEK_API_KEY"):
            assert secret_key not in env


def test_write_adapters_protected_ops_env_isolation_and_p1_9_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _setup_erp_env(
        tmp_path,
        monkeypatch,
        po_allow=["u_po"],
        pick_allow=["u_pick"],
        inbound_allow=["u_mll", "u_agent", "u_ok"],
        wecom_map={
            "by_wecom_id": {
                "u_po": {"bh": "kss"},
                "u_pick": {"bh": "wxl"},
                "u_mll": {"bh": "mll"},
                "u_agent": {"bh": "agent001"},
                "u_ok": {"bh": "zly"},
            }
        },
        protected_ops=None,  # omitted -> defaults must still protect mll & agent001
    )
    _make_session(paths, "kss", "newnuvo")
    _make_session(paths, "wxl", "newnuvo")
    _make_session(paths, "zly", "newnuvo")

    # P1-3: default protected_ops blocks both mll and agent001 on erp_purchase_inbound
    for prot_uid in ("dws:u_mll", "dws:u_agent"):
        with pytest.raises(AdapterError) as exc_prot:
            erp_purchase_inbound.handle_request(
                {"arguments": {"action": "po_lines", "po_no": "2026003089"}, "caller": {"contact_id": prot_uid, "chat_type": "dm"}}
            )
        assert exc_prot.value.code == "PROTECTED_OPERATOR"

    # P1-8: subprocess env isolation on all three write adapters
    for secret_key in ("ICKEY_APPKEY", "PULSAR_GATEWAY_SIGNING_KEY", "NUVO_PREVIEW_SECRET", "DEEPSEEK_API_KEY", "ERP_SECRET"):
        monkeypatch.setenv(secret_key, "secret-value")
    captured_envs: list[dict[str, str]] = []

    def fake_sub(_cmd: list[str], **kwargs: Any) -> Any:
        captured_envs.append(kwargs["env"])
        return type("P", (), {"returncode": 0, "stdout": b"ok", "stderr": b""})()

    monkeypatch.setattr(subprocess, "run", fake_sub)
    for mod in (erp_po, erp_stock_pick, erp_purchase_inbound):
        rc, out = mod._default_ps_runner(paths["erp_cli"], ["ping"], 5.0)
        assert rc == 0 and out == "ok"
        env = captured_envs[-1]
        for secret_key in ("ICKEY_APPKEY", "PULSAR_GATEWAY_SIGNING_KEY", "NUVO_PREVIEW_SECRET", "DEEPSEEK_API_KEY", "ERP_SECRET"):
            assert secret_key not in env

    # P1-9: erp_stock_pick limit=0 / negative / fractional < 1 rejected
    pick_caller = {"contact_id": "dws:u_pick", "chat_type": "dm"}
    for bad_lim in (0, -5, 0.5):
        with pytest.raises(AdapterError) as exc_lim:
            erp_stock_pick.handle_request(
                {"arguments": {"action": "plan_lines", "order_no": "PO.1", "limit": bad_lim}, "caller": pick_caller},
                pipe_query=lambda _d, _s, _m: {"ok": True, "cols": [], "rows": []},
            )
        assert exc_lim.value.code == "INVALID_ARG"

    # P1-9: leading '-' and NUL rejected across erp_po / erp_stock_pick / erp_purchase_inbound
    po_caller = {"contact_id": "dws:u_po", "chat_type": "dm"}
    for bad_args in (
        {"action": "create", "client": "001", "items": [{"item_no": "-evil", "qty": 1}]},
        {"action": "create", "client": "001", "items": [{"item_no": "X1", "qty": 1}], "stock_man": "-flag"},
        {"action": "create", "client": "001", "items": [{"item_no": "X1", "qty": 1}], "stock_man": "a\x00b"},
        {"action": "cancel", "stock_no": "PO1234", "note": "-flag"},
        {"action": "cancel", "stock_no": "PO1234", "note": "bad\x00note"},
    ):
        with pytest.raises(AdapterError) as exc_po:
            erp_po.handle_request({"arguments": bad_args, "caller": po_caller})
        assert exc_po.value.code == "INVALID_ARG"

    for bad_args in (
        {"action": "plan_lines", "order_no": "-flag"},
        {"action": "plan_lines", "order_no": "PO1", "component_no": "-flag"},
        {"action": "create", "warehouse": "01", "items": [{"item_no": "IT1", "qty": 1}], "by_man": "-flag"},
        {"action": "create", "warehouse": "01", "items": [{"item_no": "IT1", "qty": 1}], "by_man": "a\x00b"},
        {"action": "create", "warehouse": "01", "items": [{"item_no": "IT1", "qty": 1}], "dj_no": "-flag"},
        {"action": "create", "warehouse": "01", "items": [{"item_no": "IT1", "qty": 1}], "location": "-flag"},
        {"action": "create", "warehouse": "01", "items": [{"item_no": "IT1", "qty": 1, "location": "-flag"}]},
        {"action": "create", "warehouse": "01", "items": [{"item_no": "IT1", "qty": 1, "order_no": "-flag"}]},
        {"action": "create", "warehouse": "01", "items": [{"item_no": "-IT1", "qty": 1}]},
        {"action": "create", "warehouse": "01", "items": [{"item_no": "IT1", "qty": 1}], "note": "-flag"},
    ):
        with pytest.raises(AdapterError) as exc_sp:
            erp_stock_pick.handle_request({"arguments": bad_args, "caller": pick_caller})
        assert exc_sp.value.code == "INVALID_ARG"

    in_caller = {"contact_id": "dws:u_ok", "chat_type": "dm"}
    for bad_args in (
        {"action": "po_lines", "po_no": "2026003089", "item_filter": "-flag"},
        {"action": "po_lines", "po_no": "2026003089", "item_filter": "a\x00b"},
        {"action": "create", "po_no": "2026003089", "delivery_no": "-flag", "items": [{"po_xh": 1, "qty": 1}]},
        {"action": "create", "po_no": "2026003089", "delivery_no": "D1", "remark": "-flag", "items": [{"po_xh": 1, "qty": 1}]},
        {"action": "create", "po_no": "2026003089", "delivery_no": "D1", "remark": "a\x00b", "items": [{"po_xh": 1, "qty": 1}]},
        {"action": "create", "po_no": "2026003089", "delivery_no": "D1", "items": [{"po_xh": 1, "qty": 1, "location": "-flag"}]},
        {"action": "create", "po_no": "2026003089", "delivery_no": "D1", "note": "-flag", "items": [{"po_xh": 1, "qty": 1}]},
    ):
        with pytest.raises(AdapterError) as exc_in:
            erp_purchase_inbound.handle_request({"arguments": bad_args, "caller": in_caller})
        assert exc_in.value.code == "INVALID_ARG"


def test_legacy_erpquery_scripts_honor_env_overrides(tmp_path: Path) -> None:
    map_path = tmp_path / "custom-map.json"
    cfg_path = tmp_path / "custom-agent-config.json"
    svc_path = tmp_path / "custom-service-config.json"
    map_path.write_text(json.dumps({"by_wecom_id": {"1001": {"bh": "envop"}}}), encoding="utf-8")
    cfg_path.write_text(
        json.dumps({"admin": {"bh": "envadm", "name": "EnvAdmin", "dingtalk_ids": ["1001"]}}),
        encoding="utf-8",
    )
    svc_path.write_text(json.dumps({"wecom": {"node": "custom-node"}}), encoding="utf-8")

    env = dict(os.environ)
    env["DWS_ERP_WECOM_MAP"] = str(map_path)
    env["DWS_AGENT_CONFIG"] = str(cfg_path)
    env["DWS_SERVICE_CONFIG"] = str(svc_path)
    script = (
        "import json, sys, types\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'services' / 'sksoft_erp' / 'erpquery')!r})\n"
        "sys.modules['queries_v1'] = types.SimpleNamespace(QUERIES=[], BY_KEY={})\n"
        "sys.modules['build'] = types.SimpleNamespace(render=lambda *a, **k: '', MAX_LIMIT=100)\n"
        "import erp_query, perm_flow\n"
        "bh, why = erp_query.bh_for_wecom('1001')\n"
        "perm_flow._write_map_entry('2002', {'bh': 'newop'})\n"
        "node, _ = perm_flow._wecom_cli()\n"
        "print(json.dumps({\n"
        "  'bh': bh, 'why': why,\n"
        "  'q_map': erp_query._wecom_map_path(),\n"
        "  'q_cfg': erp_query._agent_config_path(),\n"
        "  'approver_bh': perm_flow.APPROVER_BH,\n"
        "  'entries': perm_flow._map_entries(),\n"
        "  'node': node,\n"
        "}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    assert data["bh"] == "envop" and data["why"] == ""
    assert data["q_map"] == str(map_path)
    assert data["q_cfg"] == str(cfg_path)
    assert data["approver_bh"] == "envadm"
    assert data["entries"]["2002"]["bh"] == "newop"
    assert data["node"] == "custom-node"


def test_bh_by_db_override_across_adapters_and_query_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_erp_env(
        tmp_path,
        monkeypatch,
        wecom_map={
            "by_wecom_id": {
                "dws:u_zly": {
                    "bh": "zly",
                    "bh_by_db": {"hangka": "CKZW"},
                    "approved_by": "mll",
                },
                "dws:u_plain": {"bh": "wxj"},
            }
        },
    )
    caller_zly = {"contact_id": "dws:u_zly", "chat_type": "dm"}
    caller_plain = {"contact_id": "dws:u_plain", "chat_type": "dm"}

    # Adapter helper resolution: hangka -> CKZW, newnuvo -> zly, omitted bh_by_db unchanged.
    in_cfg = erp_purchase_inbound._load_config()
    po_cfg = erp_po._load_config()
    sp_cfg = erp_stock_pick._load_config()
    assert in_cfg is not None and po_cfg is not None and sp_cfg is not None
    assert erp_purchase_inbound._resolve_operator_bh(caller_zly, in_cfg, "hangka") == "CKZW"
    assert erp_purchase_inbound._resolve_operator_bh(caller_zly, in_cfg, "newnuvo") == "zly"
    assert erp_purchase_inbound._resolve_operator_bh(caller_plain, in_cfg, "hangka") == "wxj"
    assert erp_po._resolve_operator_bh(caller_zly, po_cfg, "hangka") == "CKZW"
    assert erp_po._resolve_operator_bh(caller_zly, po_cfg, "newnuvo") == "zly"
    assert erp_stock_pick._resolve_operator_bh(caller_zly, sp_cfg, "hangka") == "CKZW"
    assert erp_stock_pick._resolve_operator_bh(caller_zly, sp_cfg, "newnuvo") == "zly"
    assert erp_query._resolve_query_identity(caller_zly, paths["q_script"], "hangka") == ("dws:u_zly", "CKZW")
    assert erp_query._resolve_query_identity(caller_zly, paths["q_script"], "newnuvo") == ("dws:u_zly", "zly")
    assert erp_query._resolve_query_identity(caller_zly, paths["q_script"], None) == ("dws:u_zly", "zly")

    # _erp_cli._extract_wecom_map_entry_bh also honors bh_by_db.
    from adapters.erp._erp_cli import _extract_wecom_map_entry_bh

    ent = {"bh": "zly", "bh_by_db": {"HANGKA": "CKZW"}}
    assert _extract_wecom_map_entry_bh(ent, "hangka", caller_zly, key="dws:u_zly", is_bridge_schema=True) == "CKZW"
    assert _extract_wecom_map_entry_bh(ent, "newnuvo", caller_zly, key="dws:u_zly", is_bridge_schema=True) == "zly"

    # Legacy services/sksoft_erp/erpquery/erp_query.py strict per-db checks + fanout perm_job.
    map_path = paths["map"]
    cfg_path = tmp_path / "agent-config.json"
    ctx_path = tmp_path / "ctx.json"
    cfg_path.write_text(json.dumps({"admin": {"bh": "mll", "dingtalk_ids": ["admin_id"]}}), encoding="utf-8")
    ctx_path.write_text(json.dumps({"contact_id": "dws:u_zly"}), encoding="utf-8")
    env = dict(os.environ)
    env["DWS_ERP_WECOM_MAP"] = str(map_path)
    env["DWS_AGENT_CONFIG"] = str(cfg_path)
    env["DWS_TASK_CONTEXT_FILE"] = str(ctx_path)
    script = (
        "import json, sys, types\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'services' / 'sksoft_erp' / 'erpquery')!r})\n"
        "sys.modules['queries_v1'] = types.SimpleNamespace(\n"
        "    QUERIES=[{'key':'po','cdbh':'010714','name':'PO','params':[],'intent':''}],\n"
        "    BY_KEY={'po':{'key':'po','cdbh':'010714','name':'PO','params':[],'intent':''}},\n"
        ")\n"
        "sys.modules['build'] = types.SimpleNamespace(render=lambda *a, **k: 'SELECT 1', MAX_LIMIT=100)\n"
        "import erp_query\n"
        "seen = []\n"
        "erp_query.perm_job = lambda k, b, d: seen.append((d, b)) or {'id': f'perm:{d}', 'db': d, 'sql': 'SELECT 1'}\n"
        "erp_query.exec_jobs = lambda jobs: ({j['id']: ({'ok': True, 'allowed': True} if j['id'].startswith('perm:') else {'ok': True, 'n': 0, 'cols': [], 'rows': [], 'ms': 1, 'error': ''}) for j in jobs}, 'pipe', 1)\n"
        "erp_query.run('po', {}, bh='zly', all_dbs=True, fmt='json', bh_by_db={'hangka': 'CKZW'})\n"
        "print(json.dumps({\n"
        "  'hangka': erp_query.bh_for_wecom('dws:u_zly', 'hangka')[0],\n"
        "  'newnuvo': erp_query.bh_for_wecom('dws:u_zly', 'newnuvo')[0],\n"
        "  'default': erp_query.bh_for_wecom('dws:u_zly')[0],\n"
        "  'err_newnuvo_ckzw': erp_query.session_identity_error('dws:u_zly', 'CKZW', db='newnuvo'),\n"
        "  'err_hangka_ckzw': erp_query.session_identity_error('dws:u_zly', 'CKZW', db='hangka'),\n"
        "  'err_nodb_ckzw': erp_query.session_identity_error('dws:u_zly', 'CKZW'),\n"
        "  'fanout': seen,\n"
        "}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    assert data["hangka"] == "CKZW"
    assert data["newnuvo"] == "zly"
    assert data["default"] == "zly"
    assert data["err_newnuvo_ckzw"] and "拒绝" in data["err_newnuvo_ckzw"]
    assert data["err_hangka_ckzw"] is None
    assert data["err_nodb_ckzw"] and "拒绝" in data["err_nodb_ckzw"]
    fanout_map = dict(data["fanout"])
    assert fanout_map["hangka"] == "CKZW"
    assert fanout_map["newnuvo"] == "zly"
    assert fanout_map["nuvo"] == "zly"
    assert fanout_map["maixu"] == "zly"


def test_erp_stock_pick_items_file_containment_and_large_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_erp_env(
        tmp_path,
        monkeypatch,
        pick_allow=["dws:u_wxl"],
        wecom_map={"by_wecom_id": {"dws:u_wxl": {"bh": "wxl"}}},
    )
    _make_session(paths, "wxl", "newnuvo")

    lane_dir = tmp_path / "lane_wxl"
    tmp_dir = lane_dir / "tmp"
    tmp_dir.mkdir(parents=True)
    caller = {"contact_id": "dws:u_wxl", "chat_type": "dm", "lane_dir": str(lane_dir)}

    items_350 = [
        {"item_no": f"1R{i:04d}AQ", "qty": 2, "location": "1-01-1", "plan_xh": str(900000 + i)}
        for i in range(350)
    ]
    rel_file = tmp_dir / "items_350.json"
    rel_file.write_text(json.dumps(items_350, ensure_ascii=False), encoding="utf-8")

    seen_counts: list[int] = []

    def fake_ps(_script: Path, args: list[str], timeout: float) -> tuple[int, str]:
        if args and args[0] == "ensure":
            return 0, "ok"
        assert args[0] == "tx-plan" and "-PlanFile" in args
        idx = args.index("-PlanFile")
        plan_doc = json.loads(Path(args[idx + 1]).read_text(encoding="utf-8"))
        assert plan_doc["op"] == "stock-new" and plan_doc["menu_cdbhs"] == ["011008"]
        inserts = [s for s in plan_doc["stmts"] if s.startswith("INSERT kc_account_detail(")]
        seen_counts.append(len(inserts))
        assert timeout >= erp_stock_pick.LARGE_EXEC_TIMEOUT_S
        return 0, "c0\nf202609999~2002~f~新单~350~-~350~350~350~700.0000\n[dry-run] rolled back"

    # Relative path inside lane_dir
    r1 = erp_stock_pick.handle_request(
        {"arguments": {"action": "create", "warehouse": "01", "items_file": "tmp/items_350.json", "commit": False}, "caller": caller},
        ps_runner=fake_ps,
    )
    assert r1["ok"] is True and seen_counts[-1] == 350

    # Absolute path inside lane_dir
    r2 = erp_stock_pick.handle_request(
        {"arguments": {"action": "create", "warehouse": "01", "items_file": str(rel_file), "commit": False}, "caller": caller},
        ps_runner=fake_ps,
    )
    assert r2["ok"] is True and seen_counts[-1] == 350

    # Reject items + items_file together
    with pytest.raises(AdapterError) as exc:
        erp_stock_pick.handle_request(
            {"arguments": {"action": "create", "warehouse": "01", "items": items_350[:1], "items_file": "tmp/items_350.json"}, "caller": caller},
            ps_runner=fake_ps,
        )
    assert exc.value.code == "INVALID_ARG"

    # Reject traversal and outside lane_dir
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(items_350[:1]), encoding="utf-8")
    for bad in ("../outside.json", str(outside)):
        with pytest.raises(AdapterError) as exc:
            erp_stock_pick.handle_request(
                {"arguments": {"action": "create", "warehouse": "01", "items_file": bad}, "caller": caller},
                ps_runner=fake_ps,
            )
        assert exc.value.code == "PATH_NOT_ALLOWED"

    # Reject symlink pointing outside or inside
    sym = tmp_dir / "sym.json"
    sym.symlink_to(outside)
    with pytest.raises(AdapterError) as exc:
        erp_stock_pick.handle_request(
            {"arguments": {"action": "create", "warehouse": "01", "items_file": "tmp/sym.json"}, "caller": caller},
            ps_runner=fake_ps,
        )
    assert exc.value.code == "PATH_NOT_ALLOWED"

    # Reject non-.json extension
    txt_file = tmp_dir / "items.txt"
    txt_file.write_text(json.dumps(items_350[:1]), encoding="utf-8")
    with pytest.raises(AdapterError) as exc:
        erp_stock_pick.handle_request(
            {"arguments": {"action": "create", "warehouse": "01", "items_file": "tmp/items.txt"}, "caller": caller},
            ps_runner=fake_ps,
        )
    assert exc.value.code == "INVALID_ARG"

    # Reject oversized file (>2MB)
    big_file = tmp_dir / "big.json"
    big_file.write_bytes(b" " * (erp_stock_pick.MAX_ITEMS_FILE_BYTES + 1))
    with pytest.raises(AdapterError) as exc:
        erp_stock_pick.handle_request(
            {"arguments": {"action": "create", "warehouse": "01", "items_file": "tmp/big.json"}, "caller": caller},
            ps_runner=fake_ps,
        )
    assert exc.value.code == "INVALID_ARG"

    # Reject invalid JSON / non-list without echoing secret file contents
    secret_file = tmp_dir / "bad.json"
    secret_file.write_text('{"secret": "SUPER_SECRET_TOKEN_123"}', encoding="utf-8")
    with pytest.raises(AdapterError) as exc:
        erp_stock_pick.handle_request(
            {"arguments": {"action": "create", "warehouse": "01", "items_file": "tmp/bad.json"}, "caller": caller},
            ps_runner=fake_ps,
        )
    assert exc.value.code == "INVALID_ARG"
    assert "SUPER_SECRET_TOKEN_123" not in str(exc.value)

    # Describe schema includes items_file and 1~2000 行
    tool_spec = erp_stock_pick.describe_tools()["tools"][0]
    props = tool_spec["inputSchema"]["properties"]
    assert "items_file" in props
    assert "1~2000" in props["items"]["description"]
    assert "preview_token" in props


def test_legacy_write_adapters_two_phase_guard_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _setup_erp_env(
        tmp_path,
        monkeypatch,
        po_allow=["u_po"],
        pick_allow=["u_pick"],
        inbound_allow=["u_in"],
        wecom_map={
            "by_wecom_id": {
                "u_po": {"bh": "kss"},
                "u_pick": {"bh": "wxl"},
                "u_in": {"bh": "zly"},
            }
        },
    )
    for bh in ("kss", "wxl", "zly"):
        _make_session(paths, bh, "newnuvo")

    lane_dir = tmp_path / "lane_sp"
    (lane_dir / "tmp").mkdir(parents=True)
    sp_items_file = lane_dir / "tmp" / "pick.json"
    sp_items_file.write_text(json.dumps([{"item_no": "IT1", "qty": 2}]), encoding="utf-8")

    cases = [
        (
            erp_po,
            "ppo",
            {"contact_id": "dws:u_po", "chat_type": "dm"},
            {"action": "cancel", "stock_no": "PO20261201"},
            {"action": "cancel", "stock_no": "PO20261202"},
        ),
        (
            erp_stock_pick,
            "pspick",
            {"contact_id": "dws:u_pick", "chat_type": "dm", "lane_dir": str(lane_dir)},
            {"action": "create", "warehouse": "01", "items_file": "tmp/pick.json"},
            {"action": "create", "warehouse": "01", "items": [{"item_no": "IT1", "qty": 9}]},
        ),
        (
            erp_purchase_inbound,
            "ppinb",
            {"contact_id": "dws:u_in", "chat_type": "dm"},
            {"action": "create", "po_no": "2026003089", "delivery_no": "D1", "items": [{"po_xh": 1, "qty": 10}]},
            {"action": "create", "po_no": "2026003089", "delivery_no": "D1", "items": [{"po_xh": 1, "qty": 11}]},
        ),
    ]

    ps_calls: list[tuple[str, list[str]]] = []

    def fake_ps(_script: Path, args: list[str], _t: float) -> tuple[int, str]:
        ps_calls.append((str(args[0]), list(args)))
        return 0, "ok"

    minted_tokens: dict[str, str] = {}
    for mod, prefix, base_caller, base_args, tampered_args in cases:
        ps_calls.clear()
        # 1) Missing preview_token -> PREVIEW_REQUIRED before any ps call
        with pytest.raises(AdapterError) as exc_miss:
            mod.handle_request(
                {"arguments": {**base_args, "commit": True, "note": "确认正式提交测试单"}, "caller": {**base_caller, "run_id": "r-miss"}},
                ps_runner=fake_ps,
            )
        assert exc_miss.value.code == "PREVIEW_REQUIRED"
        assert ps_calls == []

        # 2) Dry-run mints token with expected prefix
        dry = mod.handle_request(
            {"arguments": {**base_args, "commit": False}, "caller": {**base_caller, "run_id": "r-dry"}},
            ps_runner=fake_ps,
        )
        tok = dry["preview_token"]
        assert tok.startswith(f"{prefix}.")
        assert f"preview_token={tok}" in dry["text"]
        minted_tokens[prefix] = tok

        # 3) Same-turn commit -> SAME_TURN_COMMIT_FORBIDDEN before any ps call
        ps_calls.clear()
        with pytest.raises(AdapterError) as exc_same:
            mod.handle_request(
                {"arguments": {**base_args, "commit": True, "preview_token": tok, "note": "确认正式提交测试单"}, "caller": {**base_caller, "run_id": "r-dry"}},
                ps_runner=fake_ps,
            )
        assert exc_same.value.code == "SAME_TURN_COMMIT_FORBIDDEN"
        assert ps_calls == []

        # 4) Tampered payload (e.g. qty/stock_no) -> PREVIEW_MISMATCH before -Commit
        ps_calls.clear()
        with pytest.raises(AdapterError) as exc_tamper:
            mod.handle_request(
                {"arguments": {**tampered_args, "commit": True, "preview_token": tok, "note": "确认正式提交测试单"}, "caller": {**base_caller, "run_id": "r-next"}},
                ps_runner=fake_ps,
            )
        assert exc_tamper.value.code == "PREVIEW_MISMATCH"
        assert not any("-Commit" in a for _, a in ps_calls)

        # 5) Legitimate next-turn commit succeeds
        ps_calls.clear()
        ok_res = mod.handle_request(
            {"arguments": {**base_args, "commit": True, "preview_token": tok, "note": "确认正式提交测试单"}, "caller": {**base_caller, "run_id": "r-next"}},
            ps_runner=fake_ps,
        )
        assert ok_res["ok"] is True and ok_res["commit"] is True
        assert any("-Commit" in a for _, a in ps_calls)

        # 6) Replay -> PREVIEW_ALREADY_USED before any ps call
        ps_calls.clear()
        with pytest.raises(AdapterError) as exc_replay:
            mod.handle_request(
                {"arguments": {**base_args, "commit": True, "preview_token": tok, "note": "确认正式提交测试单"}, "caller": {**base_caller, "run_id": "r-next-2"}},
                ps_runner=fake_ps,
            )
        assert exc_replay.value.code == "PREVIEW_ALREADY_USED"
        assert ps_calls == []

    # 7) Cross-tool token prefix mix rejected with PREVIEW_MISMATCH
    for mod, wrong_prefix, base_caller, base_args, _ in (
        (erp_po, "pspick", cases[0][2], cases[0][3], cases[0][4]),
        (erp_stock_pick, "ppinb", cases[1][2], cases[1][3], cases[1][4]),
        (erp_purchase_inbound, "ppo", cases[2][2], cases[2][3], cases[2][4]),
    ):
        ps_calls.clear()
        with pytest.raises(AdapterError) as exc_cross:
            mod.handle_request(
                {
                    "arguments": {**base_args, "commit": True, "preview_token": minted_tokens[wrong_prefix], "note": "跨工具令牌测试"},
                    "caller": {**base_caller, "run_id": "r-cross"},
                },
                ps_runner=fake_ps,
            )
        assert exc_cross.value.code == "PREVIEW_MISMATCH"
        assert ps_calls == []

    # 8) Read-only actions stay unaffected (no preview_token needed or minted)
    r_pl = erp_stock_pick.handle_request(
        {"arguments": {"action": "plan_lines", "order_no": "PO.1"}, "caller": cases[1][2]},
        pipe_query=lambda _d, _s, _m: {"ok": True, "cols": ["plan_xh"], "rows": []},
    )
    assert r_pl["ok"] is True and "preview_token" not in r_pl
    r_po_l = erp_purchase_inbound.handle_request(
        {"arguments": {"action": "po_lines", "po_no": "2026003089"}, "caller": cases[2][2]},
        pipe_query=lambda _d, _s, _m: {"ok": True, "cols": [], "rows": []},
    )
    assert r_po_l["ok"] is True and "preview_token" not in r_po_l

    # 9) Mutating items_file between dry-run and commit is blocked by digest check
    sp_items_file.write_text(json.dumps([{"item_no": "IT1", "qty": 3}]), encoding="utf-8")
    dry_file = erp_stock_pick.handle_request(
        {"arguments": {**cases[1][3], "commit": False}, "caller": {**cases[1][2], "run_id": "rf-1"}},
        ps_runner=fake_ps,
    )
    sp_items_file.write_text(json.dumps([{"item_no": "IT1", "qty": 99}]), encoding="utf-8")
    ps_calls.clear()
    with pytest.raises(AdapterError) as exc_file:
        erp_stock_pick.handle_request(
            {
                "arguments": {**cases[1][3], "commit": True, "preview_token": dry_file["preview_token"], "note": "文件篡改测试"},
                "caller": {**cases[1][2], "run_id": "rf-2"},
            },
            ps_runner=fake_ps,
        )
    assert exc_file.value.code == "PREVIEW_MISMATCH"
    assert not any("-Commit" in a for _, a in ps_calls)


def _find_ps1_unparenthesized_plus_before_comma(text: str) -> list[str]:
    """Scan PowerShell source for '@(...)' elements with top-level '+' before ','."""
    # Strip comments and string literals (incl. here-strings & backtick escapes) while keeping newlines/offsets.
    chars: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # Here-strings: @' ... '@ or @" ... "@ at line boundary
        if ch == "@" and i + 1 < n and text[i + 1] in ("'", '"') and (i + 2 < n and text[i + 2] in ("\r", "\n")):
            q = text[i + 1]
            i += 2
            while i < n:
                if text[i] in ("\r", "\n"):
                    j = i + (2 if text[i : i + 2] == "\r\n" else 1)
                    if j + 1 < n and text[j : j + 2] == f"{q}@":
                        i = j + 2
                        break
                    chars.append("\n")
                    i = j
                    continue
                i += 1
            chars.append("''")
            continue
        # Block comment <# ... #>
        if ch == "<" and i + 1 < n and text[i + 1] == "#":
            end = text.find("#>", i + 2)
            if end < 0:
                break
            chars.extend("\n" * text[i : end + 2].count("\n"))
            i = end + 2
            continue
        # Single-line comment
        if ch == "#":
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
            continue
        # String literals
        if ch in ("'", '"'):
            q = ch
            i += 1
            while i < n:
                c = text[i]
                if q == '"' and c == "`" and i + 1 < n:
                    if text[i + 1] == "\n":
                        chars.append("\n")
                    i += 2
                    continue
                if c == q:
                    if i + 1 < n and text[i + 1] == q:
                        i += 2
                        continue
                    i += 1
                    break
                if c == "\n":
                    chars.append("\n")
                i += 1
            chars.append("''")
            continue
        chars.append(ch)
        i += 1
    clean = "".join(chars)

    offenders: list[str] = []
    # Find every '@(' and inspect its matching top-level elements split by ','.
    pos = 0
    while True:
        start = clean.find("@(", pos)
        if start < 0:
            break
        depth = 1
        j = start + 2
        comma_positions: list[int] = []
        while j < len(clean) and depth > 0:
            c = clean[j]
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            elif c == "," and depth == 1:
                comma_positions.append(j)
            j += 1
        if depth == 0 and comma_positions:
            # Split the array body on depth-1 commas and check each element for depth-0 '+' outside parens.
            bounds = [start + 2, *comma_positions, j - 1]
            for a, b in zip(bounds[:-1], bounds[1:], strict=True):
                elem = clean[a + 1 if a in comma_positions else a : b]
                d = 0
                has_top_plus = False
                for ch_idx, c in enumerate(elem):
                    if c == "(":
                        d += 1
                    elif c == ")":
                        d -= 1
                    elif c == "+" and d == 0:
                        # Ignore '++' / '+='
                        nxt = elem[ch_idx + 1 : ch_idx + 2]
                        prv = elem[ch_idx - 1 : ch_idx]
                        if nxt not in ("+", "=") and prv != "+":
                            has_top_plus = True
                            break
                if has_top_plus:
                    lineno = clean.count("\n", 0, a) + 1
                    snippet = " ".join(elem.split())[:80]
                    offenders.append(f"L{lineno}: {snippet}")
        pos = start + 2
    return offenders


def test_ps1_array_literals_have_no_unparenthesized_comma_after_plus() -> None:
    """Guard against PowerShell's comma operator binding tighter than '+' inside @(...)."""
    # Negative self-tests (single-line, multiline, leading-elem).
    assert _find_ps1_unparenthesized_plus_before_comma("$a = @('x' + $y, 'z' + $w)")
    assert _find_ps1_unparenthesized_plus_before_comma("$a = @(\n  'x' +\n  $y,\n  'z'\n)")
    assert _find_ps1_unparenthesized_plus_before_comma("$a = @('x' + $y,\n  'z'\n)")
    assert _find_ps1_unparenthesized_plus_before_comma("$a = @(\n  ('x' + $y),\n  ('z' + $w)\n)") == []
    assert _find_ps1_unparenthesized_plus_before_comma("$a = @(\n  ('x' + $y)\n  ('z' + $w)\n)") == []

    skip_dirs = {".venv", ".git", "node_modules", "__pycache__"}
    offenders: list[str] = []
    for ps1 in sorted(REPO_ROOT.rglob("*.ps1")):
        if any(part in skip_dirs for part in ps1.parts):
            continue
        for hit in _find_ps1_unparenthesized_plus_before_comma(ps1.read_text(encoding="utf-8-sig")):
            offenders.append(f"{ps1.relative_to(REPO_ROOT)}:{hit}")

    assert offenders == [], "Unparenthesized '+' before ',' in PowerShell @(...):\n" + "\n".join(offenders)


def test_perm_flow_perm_status_and_bind_check_xt_yh(tmp_path: Path) -> None:
    map_path = tmp_path / "erp-wecom-map.json"
    cfg_path = tmp_path / "agent-config.json"
    map_path.write_text(json.dumps({"by_wecom_id": {"admin1": {"bh": "mll"}}}), encoding="utf-8")
    cfg_path.write_text(
        json.dumps({"admin": {"bh": "mll", "name": "Mark", "dingtalk_ids": ["admin1"]}}),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["DWS_ERP_WECOM_MAP"] = str(map_path)
    env["DWS_AGENT_CONFIG"] = str(cfg_path)
    script = (
        "import json, sys, types\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'services' / 'sksoft_erp' / 'erpquery')!r})\n"
        "sys.modules['queries_v1'] = types.SimpleNamespace(QUERIES=[], BY_KEY={})\n"
        "sys.modules['build'] = types.SimpleNamespace(render=lambda *a, **k: '', MAX_LIMIT=100)\n"
        "import perm_flow\n"
        "seen = []\n"
        "mode = {'fail_n': False, 'fail_p': False, 'exists': {'zhangqin': ('newnuvo',), 'ly': ('newnuvo',), 'jya': ('newnuvo', 'hangka')}}\n"
        "def fake_exec(jobs):\n"
        "    seen.append(jobs)\n"
        "    res = {}\n"
        "    for j in jobs:\n"
        "        db, kind = j['id'].split(':')\n"
        "        if kind == 'n':\n"
        "            sql = j['sql']\n"
        "            bh = sql.split(\"'\")[-2]\n"
        "            exists = db in mode['exists'].get(bh, ())\n"
        "            if mode['fail_n']:\n"
        "                res[j['id']] = {'ok': False, 'rows': [['1']], 'error': 'pipe_timeout'}\n"
        "            else:\n"
        "                res[j['id']] = {'ok': True, 'rows': [['1' if exists else '0']]}\n"
        "        else:\n"
        "            if mode['fail_p']:\n"
        "                res[j['id']] = {'ok': False, 'rows': [], 'error': 'perm_sql_err'}\n"
        "            else:\n"
        "                res[j['id']] = {'ok': True, 'rows': [['010705', '0', '1']]}\n"
        "    return res, 'pipe', 1\n"
        "perm_flow.exec_jobs = fake_exec\n"
        "perm_flow.operator_name = lambda bh, db='newnuvo': {'zhangqin': '张琴', 'ly': '刘云', 'jya': '蒋宇安'}.get(bh, '')\n"
        "perm_flow._perm_count = lambda bh: 0\n"
        "st_zq = perm_flow.perm_status('zhangqin', [])\n"
        "jobs_empty = list(seen[-1])\n"
        "ok_zq, msg_zq = perm_flow.bind('admin1', '100001', 'zhangqin', '新员工')\n"
        "ok_ly, msg_ly = perm_flow.bind('admin1', '100002', 'ly', '新员工')\n"
        "st_jya = perm_flow.perm_status('jya', ['010705'])\n"
        "jobs_jya = list(seen[-1])\n"
        "ok_missing, msg_missing = perm_flow.bind('admin1', '100003', 'nobody')\n"
        "mode['fail_n'] = True\n"
        "st_err = perm_flow.perm_status('zhangqin', [])\n"
        "ok_err, msg_err = perm_flow.bind('admin1', '100004', 'zhangqin')\n"
        "ga_ok, ga_err = perm_flow._grant_all('jya', [{'cdbh': '010705', 'name': '采购计划查询'}], lambda m, d: 'n', commit=False)\n"
        "mode['fail_n'] = False\n"
        "mode['fail_p'] = True\n"
        "st_perr = perm_flow.perm_status('jya', ['010705'])\n"
        "print(json.dumps({\n"
        "  'st_zq': st_zq, 'jobs_empty': jobs_empty, 'ok_zq': ok_zq, 'msg_zq': msg_zq,\n"
        "  'ok_ly': ok_ly, 'msg_ly': msg_ly,\n"
        "  'st_jya': st_jya, 'jobs_jya': jobs_jya,\n"
        "  'ok_missing': ok_missing, 'msg_missing': msg_missing,\n"
        "  'st_err': st_err, 'ok_err': ok_err, 'msg_err': msg_err,\n"
        "  'ga_ok': ga_ok, 'ga_err': ga_err, 'st_perr': st_perr,\n"
        "  'entries': perm_flow._map_entries(),\n"
        "}, ensure_ascii=False))\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    assert data["st_zq"]["newnuvo"]["acct"] is True and data["st_zq"]["newnuvo"]["error"] == ""
    assert data["st_zq"]["hangka"]["acct"] is False and data["st_zq"]["hangka"]["error"] == ""
    assert all(j["id"].endswith(":n") for j in data["jobs_empty"])
    assert all("xt_yh WHERE LTRIM(RTRIM(yhbh))" in j["sql"] for j in data["jobs_empty"])
    assert all("IN ()" not in j["sql"] for j in data["jobs_empty"])
    assert data["ok_zq"] is True and "newnuvo 权限 0 项" in data["msg_zq"]
    assert data["ok_ly"] is True and "newnuvo 权限 0 项" in data["msg_ly"]
    assert data["st_jya"]["newnuvo"]["granted"] == []
    assert data["st_jya"]["newnuvo"]["visible"] == ["010705"]
    assert any("xt_yhqx WHERE LTRIM(RTRIM(bh))" in j["sql"] for j in data["jobs_jya"])
    assert data["ok_missing"] is False and "没有操作员账号" in data["msg_missing"]
    assert data["st_err"]["newnuvo"]["acct"] is False and "pipe_timeout" in data["st_err"]["newnuvo"]["error"]
    assert data["ok_err"] is False and "pipe_timeout" in data["msg_err"] and "查询 ERP 操作员账号" in data["msg_err"]
    assert data["ga_ok"] == [] and len(data["ga_err"]) >= 1 and "pipe_timeout" in data["ga_err"][0]["detail"]
    assert "perm_sql_err" in data["st_perr"]["newnuvo"]["error"]
    assert "100001" in data["entries"] and "100002" in data["entries"]
    assert "100003" not in data["entries"] and "100004" not in data["entries"]


def test_dws_prompts_static_placeholders_eol_and_require_locks() -> None:
    import re
    from pathlib import Path

    dws_dir = Path(__file__).resolve().parents[1] / "prompts" / "host" / "dws"
    files = sorted(dws_dir.glob("*.md"))
    assert len(files) == 17
    req_re = re.compile(r"^<!--\s*require_locks\s*:([^\r\n]*?)-->\r?\n", re.IGNORECASE)
    lock_name_re = re.compile(r"^[A-Za-z0-9_.:-]+$")
    expected_gated = {
        "02-nuvo-erp-stock-draft.md",
        "03-nuvo-qms-qa-draft.md",
        "04-nuvo-qms-tracking-oa.md",
        "06-nuvo-qms-process-write.md",
        "09-nuvo-dws-chat-reader.md",
        "10-nuvo-lan-mail.md",
        "11-nuvo-qms-patrol-write.md",
        "12-nuvo-erp-plan-draft.md",
        "13-nuvo-erp-po-confirm.md",
        "14-nuvo-erp-cg-plan-draft.md",
        "15-nuvo-dingtalk-office.md",
        "16-nuvo-erp-mrp-compile.md",
    }
    found_gated: set[str] = set()
    for p in files:
        raw = p.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"unexpected BOM in {p.name}"
        if p.name == "15-nuvo-dingtalk-office.md":
            # Git stores 15 as LF; Windows checkout (core.autocrlf=true) turns it into CRLF.
            # Require uniform line endings (pure LF or pure CRLF) with no bare CR or mixing.
            has_crlf = b"\r\n" in raw
            stripped = raw.replace(b"\r\n", b"")
            if has_crlf:
                assert b"\n" not in stripped and b"\r" not in stripped and b"\r\n" in raw, (
                    f"{p.name} must not mix CRLF/LF or contain bare CR"
                )
            else:
                assert b"\r" not in raw and b"\n" in raw, (
                    f"{p.name} must remain uniform LF or CRLF"
                )
        else:
            assert raw.replace(b"\r\n", b"").count(b"\n") == 0 and raw.replace(b"\r\n", b"").count(b"\r") == 0 and b"\r\n" in raw, (
                f"{p.name} must remain pure CRLF"
            )
        txt = raw.decode("utf-8")
        assert "{{now}}" not in txt and "{{session_id}}" not in txt, p.name
        m = req_re.match(txt)
        if m is not None:
            found_gated.add(p.name)
            tokens = [tok.strip() for tok in m.group(1).split(",") if tok.strip()]
            assert tokens and all(lock_name_re.match(tok) for tok in tokens), (p.name, tokens)
    assert found_gated == expected_gated
    shared_txt = (dws_dir / "00-shared.md").read_text(encoding="utf-8")
    assert 'query="plan"' in shared_txt and 'query="so"' in shared_txt


def test_erp_query_so_schema_and_empty_hint(tmp_path: Path, monkeypatch) -> None:
    from adapters.erp import erp_query

    tool = erp_query.describe_tools()["tools"][0]
    assert 'plan' in tool["description"] and 'so' in tool["description"]
    q_desc = tool["inputSchema"]["properties"]["query"]["description"]
    assert "plan" in q_desc and "so" in q_desc

    script = tmp_path / "erp_query.py"
    script.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setenv("DWS_ERP_QUERY_SCRIPT", str(script))
    lane_dir = tmp_path / "lane_so"
    caller = {
        "channel": "dws",
        "principal": "LJM",
        "contact_id": "dws:u1",
        "accounts": {"erp": {"newnuvo": "ljm"}},
        "lane_dir": str(lane_dir),
    }

    empty_res = erp_query.handle_request(
        {
            "action": "erp_query",
            "arguments": {"query": "so", "limit": 5},
            "caller": caller,
        },
        runner=lambda cmd, env, timeout: (0, "查询：订单查询(070605)\u3000库：newnuvo\u3000行数：0\u3000耗时：32ms\n（无数据）\n", ""),
    )
    assert empty_res["ok"] is True
    assert 'erp_query(query="plan")' in empty_res["text"]

    nonempty_res = erp_query.handle_request(
        {
            "action": "erp_query",
            "arguments": {"query": "so", "limit": 5},
            "caller": caller,
        },
        runner=lambda cmd, env, timeout: (0, "查询：订单查询(070605)\u3000库：newnuvo\u3000行数：1\u3000耗时：32ms\n| 订单号 |\n| SO1 |\n", ""),
    )
    assert nonempty_res["ok"] is True
    assert "未启用独立销售订单模块" not in nonempty_res["text"]
    assert erp_query._is_empty_so_output("已导出：out.xlsx（newnuvo 0 行）", exported=True) is True
    assert erp_query._is_empty_so_output("已导出：out.xlsx（newnuvo 12 行）", exported=True) is False

    # Early return (export + deliver=false) with filename containing "12 行" still attaches hint
    fake_export, _ = erp_query._export_target("订单 12 行.xlsx", "ljm", script, caller=caller)
    fake_export.parent.mkdir(parents=True, exist_ok=True)
    fake_export.write_bytes(b"xlsx")
    export_res = erp_query.handle_request(
        {
            "action": "erp_query",
            "arguments": {"query": "so", "export": "订单 12 行.xlsx", "deliver": False},
            "caller": caller,
        },
        runner=lambda cmd, env, timeout: (
            0,
            f"已导出 {fake_export}：newnuvo 0 行，共 0 行 × 5 列",
            "",
        ),
    )
    assert export_res["ok"] is True
    assert export_res["exported"] is True
    assert 'erp_query(query="plan")' in export_res["text"]

    # rc=2 (all DBs denied) must NOT attach so_hint
    denied_res = erp_query.handle_request(
        {
            "action": "erp_query",
            "arguments": {"query": "so", "limit": 5},
            "caller": caller,
        },
        runner=lambda cmd, env, timeout: (2, "库 newnuvo 无权限 070605", ""),
    )
    assert denied_res["ok"] is False
    assert denied_res.get("denied") is True
    assert 'erp_query(query="plan")' not in denied_res["text"]

    # Non-so query ("plan") with 0 rows must NOT attach so_hint
    plan_res = erp_query.handle_request(
        {
            "action": "erp_query",
            "arguments": {"query": "plan", "limit": 5},
            "caller": caller,
        },
        runner=lambda cmd, env, timeout: (
            0,
            "查询：订单产品计划(010603)\u3000库：newnuvo\u3000行数：0\u3000耗时：32ms\n（无数据）\n",
            "",
        ),
    )
    assert plan_res["ok"] is True
    assert 'erp_query(query="plan")' not in plan_res["text"]

