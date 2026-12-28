#!/usr/bin/env python3
"""Unit tests for `access_self_service` and `sync_access_approvals`."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._two_phase import AdapterError  # noqa: E402
from adapters.docs import access_self_service as svc  # noqa: E402
from scripts.ops import sync_access_approvals as sync_mod  # noqa: E402

ADMIN_UID = "021928301638672783"
EMP_UID = "100001"
EMP2_UID = "100002"
PROCESS_CODE = "PROC-D18FF26E-DF47-4116-B652-7CBABB747227"


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class _FakeEnv:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.paths = svc.AccessConfigPaths(
            state_dir=tmp_path / "state",
            permissions_file=tmp_path / "permissions.json",
            printer_routing_file=tmp_path / "printer-routing.json",
            ickey_map_file=tmp_path / "ickey-wecom-map.json",
            chat_groups_file=tmp_path / "chat-groups.json",
            lan_shares_file=tmp_path / "lan-shares.json",
            workspaces_file=tmp_path / "workspaces.json",
            qms_iqc_pilot_file=tmp_path / "qms-iqc-pilot.json",
            erp_map_file=tmp_path / "erp-wecom-map.json",
            qms_map_file=tmp_path / "qms-wecom-map.json",
        )
        self.paths.state_dir.mkdir(parents=True, exist_ok=True)
        self.created_oa: list[dict[str, Any]] = []
        self.oa_details: dict[str, dict[str, Any]] = {}
        self.notifications: list[tuple[str, str]] = []
        self.dws_calls: list[list[str]] = []
        self.wiki_fail_once = False
        self._seq = 0

        _write_json(
            self.paths.permissions_file,
            {
                "identities": {
                    "MALL": {"ids": [f"dws:{ADMIN_UID}"], "accounts": {"erp": {"newnuvo": "mll"}}, "roles": ["owner"]},
                    "EMP1": {"ids": [f"dws:{EMP_UID}"], "accounts": {"erp": {"newnuvo": "emp1"}}, "roles": []},
                    "LEGACY": [f"dws:{EMP2_UID}"],
                },
                "locks": {
                    "desktop_control": {"allow": ["MALL"], "tools": ["mcp__desk__run"]},
                    "erp_read": {"allow": ["role:erp_reader", "MALL"], "tools": ["mcp__erp__query"]},
                },
            },
        )
        _write_json(
            self.paths.printer_routing_file,
            {
                "default_printer": "COLOR_M180N",
                "by_contact_id": {f"dws:{ADMIN_UID}": "FIN_HP_135"},
                "printers": {
                    "COLOR_M180N": {"label": "办公室彩机", "location": "2F", "aliases": ["彩机"], "allowed_contact_ids": None},
                    "QA_P1007": {"label": "品管黑白机", "location": "1F", "aliases": ["QA打印机"], "allowed_contact_ids": None},
                    "FIN_HP_135": {
                        "label": "财务HP黑白机",
                        "location": "财务室",
                        "aliases": ["财务打印机"],
                        "allowed_contact_ids": [f"dws:{ADMIN_UID}"],
                    },
                },
            },
        )
        _write_json(
            self.paths.ickey_map_file,
            {
                "by_wecom_id": {
                    "disabled_uid": {"name": "停用同事", "dept": "测试", "disabled": True},
                    "existing_uid": {"name": "已开通同事", "dept": "采购"},
                }
            },
        )
        _write_json(
            self.paths.chat_groups_file,
            {
                "groups": {
                    "procurement": {"name": "采购群", "cid": "cid_proc", "enabled": True, "allow_users": ["other"]},
                    "all_staff": {"name": "全员群", "cid": "cid_all", "enabled": True, "allow_all": True, "allow_users": []},
                    "disabled_grp": {"name": "停用群", "cid": "cid_dis", "enabled": False, "allow_users": []},
                }
            },
        )
        _write_json(
            self.paths.lan_shares_file,
            {
                "shares": {
                    "syq_bom": {
                        "name": "BOM共享目录",
                        "enabled": True,
                        "allow_users": {"other": "他人"},
                        "dept_users": {"dept_uid": "部门同事"},
                    },
                    "syq_ecn": {"name": "ECN共享目录", "enabled": True, "allow_users": {}},
                }
            },
        )
        _write_json(
            self.paths.workspaces_file,
            {
                "corp_id": "ding_corp_1",
                "profile": f"ding_corp_1:{ADMIN_UID}",
                "departments": {
                    "10": {"name": "采购部", "members": {EMP_UID: "张三", EMP2_UID: "李四"}},
                    "20": {"name": "财务部", "members": {ADMIN_UID: "马总"}},
                },
                "spaces": {
                    "finance": {
                        "name": "财务知识库",
                        "workspace_id": "ws_fin_1",
                        "members": [
                            {"id": ADMIN_UID, "name": "马总", "role": "MANAGER", "type": "USER"},
                            {"id": EMP2_UID, "name": "李四", "role": "EDITOR", "type": "USER"},
                        ],
                    },
                    "procurement": {
                        "name": "采购知识库",
                        "workspace_id": "ws_proc_1",
                        "members": [{"id": "10", "name": "采购部", "role": "READER", "type": "DEPT"}],
                    },
                },
            },
        )
        _write_json(
            self.paths.qms_iqc_pilot_file,
            {
                "pilot_inspectors": {
                    "existing_iqc": {"ding_name": "老检验", "qms_name": "老检验", "qms_code": "IQC01", "inspector_num": 1}
                }
            },
        )

    def make_deps(self) -> svc.AccessDeps:
        def create_oa(uid: str, dept_id: int, pcode: str, fvs: list[dict[str, str]]) -> str:
            self._seq += 1
            inst_id = f"inst_{self._seq:06d}"
            self.created_oa.append({"uid": uid, "dept_id": dept_id, "process_code": pcode, "form_values": fvs, "inst_id": inst_id})
            self.oa_details[inst_id] = {
                "processCode": pcode,
                "originatorUserId": uid,
                "status": "RUNNING",
                "formComponentValues": fvs,
                "operationRecords": [],
            }
            return inst_id

        def dws_runner(cmd: list[str], timeout: float) -> tuple[int, str, str]:
            self.dws_calls.append(list(cmd))
            if "wiki" in cmd and "member" in cmd and "add" in cmd:
                if self.wiki_fail_once:
                    self.wiki_fail_once = False
                    return 1, "", "network timeout"
                return 0, json.dumps({"ok": True}), ""
            return 0, json.dumps({"processCode": PROCESS_CODE}), ""

        return svc.AccessDeps(
            paths=self.paths,
            dws_runner=dws_runner,
            create_oa_instance=create_oa,
            get_oa_instance_detail=lambda iid: dict(self.oa_details[iid]),
            lookup_user_dept_id=lambda uid: 10,
            send_dm_notification=lambda uid, msg: (self.notifications.append((uid, msg)) or True),
            now_utc=lambda: datetime(2026, 12, 24, 4, 0, 0, tzinfo=UTC),
        )

    def approve_oa(self, inst_id: str, approver_uid: str = ADMIN_UID) -> None:
        d = self.oa_details[inst_id]
        d["status"] = "COMPLETED"
        d["result"] = "agree"
        d["operationRecords"] = [
            {
                "userId": approver_uid,
                "type": "EXECUTE_TASK_NORMAL",
                "result": "AGREE",
                "activityId": "approver_gm_2",
                "showName": "马总终审",
                "date": "2026-12-24T04:05:00Z",
            }
        ]


def _dm(uid: str = EMP_UID, name: str = "张三", principal: str = "EMP1") -> dict[str, Any]:
    return {"contact_id": f"dws:{uid}", "contact_name": name, "principal": principal, "chat_type": "dm"}


def test_dm_only_blocks_all_tools(tmp_path: Path) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()
    grp = {"contact_id": f"dws:{EMP_UID}", "chat_type": "group"}
    for tool, args in (
        ("access_catalog", {}),
        ("access_self_grant", {"kind": "ickey", "target": "ickey"}),
        ("access_oa_request", {"kind": "lan_share", "target": "syq_bom", "reason": "查看BOM表"}),
    ):
        with pytest.raises(AdapterError) as exc:
            svc.handle_request({"tool": tool, "arguments": args, "caller": grp}, deps=deps)
        assert exc.value.code == "DM_ONLY"


def test_catalog_and_admin_all_users(tmp_path: Path) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()
    cat = svc.handle_catalog({}, _dm(), deps=deps)
    assert cat["ok"] is True
    assert len(cat["green_self_grant"]["printers"]) == 2
    assert [p["target"] for p in cat["yellow_oa_request"]["restricted_printers"]] == ["FIN_HP_135"]
    assert len(cat["yellow_oa_request"]["lan_shares"]) == 2
    assert len(cat["yellow_oa_request"]["chat_groups"]) == 2  # disabled_grp filtered
    assert len(cat["yellow_oa_request"]["workspaces"]) == 2
    assert cat["me"]["ickey_status"] == "not_enabled"

    with pytest.raises(AdapterError) as exc:
        svc.handle_catalog({"all_users": True}, _dm(), deps=deps)
    assert exc.value.code == "ADMIN_REQUIRED"
    adm_cat = svc.handle_catalog({"all_users": True}, _dm(ADMIN_UID, "马总", "MALL"), deps=deps)
    assert adm_cat["ok"] is True


def test_green_printer_default_and_restricted_redirect(tmp_path: Path) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()
    r1 = svc.handle_self_grant({"kind": "printer_default", "target": "QA打印机"}, _dm(), deps=deps)
    assert r1["ok"] is True and r1["changed"] is True and r1["target"] == "QA_P1007"
    r2 = svc.handle_self_grant({"kind": "printer_default", "target": "QA_P1007"}, _dm(), deps=deps)
    assert r2["ok"] is True and r2["changed"] is False and r2["already_granted"] is True
    assert _read_json(env.paths.printer_routing_file)["by_contact_id"][f"dws:{EMP_UID}"] == "QA_P1007"

    with pytest.raises(AdapterError) as exc:
        svc.handle_self_grant({"kind": "printer_default", "target": "财务打印机"}, _dm(), deps=deps)
    assert exc.value.code == "APPROVAL_REQUIRED"

    with pytest.raises(AdapterError) as exc2:
        svc.handle_self_grant({"kind": "printer_default", "target": "不存在的打印机"}, _dm(), deps=deps)
    assert exc2.value.code == "INVALID_TARGET"


def test_green_ickey_and_disabled_protection(tmp_path: Path) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()
    r = svc.handle_self_grant({"kind": "ickey", "target": "ickey", "reason": "查IC现货"}, _dm(), deps=deps)
    assert r["ok"] is True and r["changed"] is True
    entry = _read_json(env.paths.ickey_map_file)["by_wecom_id"][EMP_UID]
    assert entry["name"] == "张三" and entry["dept"] == "采购部" and entry["added_by"] == "self_service"

    with pytest.raises(AdapterError) as exc:
        svc.handle_self_grant({"kind": "ickey", "target": "ickey"}, _dm("disabled_uid", "停用同事", "DIS"), deps=deps)
    assert exc.value.code == "MANUALLY_DISABLED"


def test_green_role_preserves_existing_permissions_and_upgrades_legacy(tmp_path: Path) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()
    before = _read_json(env.paths.permissions_file)

    r1 = svc.handle_self_grant({"kind": "role", "target": "erp_reader"}, _dm(), deps=deps)
    assert r1["changed"] is True
    r2 = svc.handle_self_grant({"kind": "role", "target": "qms_reader"}, _dm(EMP2_UID, "李四", "LEGACY"), deps=deps)
    assert r2["changed"] is True
    r3 = svc.handle_self_grant({"kind": "role", "target": "erp_reader"}, _dm("999001", "新员工", "DWS_NEW"), deps=deps)
    assert r3["changed"] is True and r3["detail"]["principal"] == "DWS_999001"

    after = _read_json(env.paths.permissions_file)
    assert after["locks"] == before["locks"]
    assert after["identities"]["MALL"] == before["identities"]["MALL"]
    assert after["identities"]["EMP1"]["accounts"] == {"erp": {"newnuvo": "emp1"}}
    assert after["identities"]["EMP1"]["roles"] == ["erp_reader"]
    assert after["identities"]["LEGACY"] == {"ids": [f"dws:{EMP2_UID}"], "accounts": {}, "roles": ["qms_reader"]}
    assert after["identities"]["DWS_999001"]["ids"] == ["dws:999001"]

    with pytest.raises(AdapterError) as exc_y:
        svc.handle_self_grant({"kind": "role", "target": "erp_plan_draft"}, _dm(), deps=deps)
    assert exc_y.value.code == "APPROVAL_REQUIRED"
    with pytest.raises(AdapterError) as exc_r:
        svc.handle_self_grant({"kind": "role", "target": "desktop_control"}, _dm(), deps=deps)
    assert exc_r.value.code == "REDLINE_FORBIDDEN"


def test_green_role_checks_backend_account_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()

    # Missing map files gracefully fall back to account_bound=None (no unconditional immediate-effect claim).
    cat_missing = svc.handle_catalog({}, _dm(), deps=deps)
    roles_missing = {r["target"]: r for r in cat_missing["green_self_grant"]["roles"]}
    assert roles_missing["erp_reader"]["account_bound"] is True  # EMP1 has permissions.json accounts.erp.newnuvo
    assert roles_missing["qms_reader"]["account_bound"] is None
    assert "account_binding_note" not in roles_missing["qms_reader"]
    r_missing = svc.handle_self_grant({"kind": "role", "target": "qms_reader"}, _dm(), deps=deps)
    assert r_missing["account_bound"] is None
    assert "requires_account_binding" not in r_missing
    assert "未能校验后端账号绑定表" in r_missing["message"]
    assert "下一条消息即刻生效" not in r_missing["message"]

    # Populate ERP & QMS maps covering backend precedence, ask/pending/disabled, single-DB, and corrupt cases.
    _write_json(
        env.paths.erp_map_file,
        {
            "by_wecom_id": {
                "erp_ok": {"bh": "u1"},
                "dws:erp_prefixed": {"bh": "u_pref"},
                "erp_prefixed": {"bh": "ask"},  # dws: key wins over bare key
                "dws:erp_win_block": None,  # first hit stops even when non-dict
                "erp_win_block": {"bh": "should_not_reach"},
                "erp_by_db_only": {"bh_by_db": {"hangka": "CKZW"}},
                "erp_ask": {"bh": "ask"},
                "erp_ask_upper": {"bh": "ASK"},
                "erp_empty_db": {"bh_by_db": {"hangka": "  "}},
                "erp_pending": {"bh": "u2", "pending": True},
                "erp_disabled": {"bh": "u3", "disabled": True},
            }
        },
    )
    _write_json(
        env.paths.qms_map_file,
        {
            "by_wecom_id": {
                "qms_dict": {"accounts": {"nuvo": "zhy", "kustom": "zhy"}},
                "qms_single": {"accounts": {"nuvo": "jya"}},
                "dws:qms_prefixed_only": {"accounts": {"nuvo": "bad"}},  # QMS only accepts bare uid
                "qms_other_db": {"accounts": {"other_db": "foo"}},
                "qms_non_str": {"accounts": {"nuvo": 123}},
                "qms_empty_dict": {"accounts": {"nuvo": "  "}, "name": "stale"},
                "qms_str": {"accounts": "mq"},
                "qms_legacy": {"name": "wyl"},
                "qms_ask": {"yxq": "ask", "accounts": {"nuvo": "tmp"}},
                "qms_pending": {"pending": True, "name": "tmp"},
                "qms_disabled": {"disabled": True, "name": "tmp"},
                "qms_empty_obj": {},
            }
        },
    )

    # Unbound user: catalog marks account_bound=False with note; self_grant warns & forbids false bug report.
    unbound_uid = "022124466126944299"
    cat_u = svc.handle_catalog({}, _dm(unbound_uid, "闫嘉奕", "DWS_YJY"), deps=deps)
    roles_u = {r["target"]: r for r in cat_u["green_self_grant"]["roles"]}
    for role_name, sys_label in (("qms_reader", "QMS"), ("erp_reader", "ERP")):
        assert roles_u[role_name]["account_bound"] is False
        assert sys_label in roles_u[role_name]["account_binding_note"]
        r_new = svc.handle_self_grant({"kind": "role", "target": role_name}, _dm(unbound_uid, "闫嘉奕", "DWS_YJY"), deps=deps)
        assert r_new["changed"] is True
        assert r_new["account_bound"] is False
        assert r_new["requires_account_binding"] is True
        assert "下一条消息即刻生效" not in r_new["message"]
        assert "不是权限同步故障" in r_new["message"] and "请勿上报故障单" in r_new["message"]
        assert "马总" not in r_new["message"] and sys_label in r_new["message"]
        r_again = svc.handle_self_grant({"kind": "role", "target": role_name}, _dm(unbound_uid, "闫嘉奕", "DWS_YJY"), deps=deps)
        assert r_again["changed"] is False and r_again["already_granted"] is True
        assert r_again["account_bound"] is False and r_again["requires_account_binding"] is True
        assert "你已拥有网关侧" in r_again["message"] and "请勿上报故障单" in r_again["message"]

    # EMP1 has no erp-wecom-map entry, but has permissions.json accounts.erp.newnuvo -> bound=True.
    r_emp1 = svc.handle_self_grant({"kind": "role", "target": "erp_reader"}, _dm(), deps=deps)
    assert r_emp1["account_bound"] is True and r_emp1["requires_account_binding"] is False
    assert "下一条消息即刻生效" in r_emp1["message"]

    # ERP bound vs unbound/precedence cases.
    for uid in ("erp_ok", "erp_prefixed"):
        r_b = svc.handle_self_grant({"kind": "role", "target": "erp_reader"}, _dm(uid, uid, uid), deps=deps)
        assert r_b["account_bound"] is True and r_b["requires_account_binding"] is False
        assert "下一条消息即刻生效" in r_b["message"]
    for uid in ("erp_win_block", "erp_by_db_only", "erp_ask", "erp_ask_upper", "erp_empty_db", "erp_pending", "erp_disabled"):
        r_bad = svc.handle_self_grant({"kind": "role", "target": "erp_reader"}, _dm(uid, uid, uid), deps=deps)
        assert r_bad["account_bound"] is False and r_bad["requires_account_binding"] is True, uid

    # QMS bound (full / single-db / str / legacy) vs unbound cases.
    for uid in ("qms_dict", "qms_str"):
        r_b = svc.handle_self_grant({"kind": "role", "target": "qms_reader"}, _dm(uid, uid, uid), deps=deps)
        assert r_b["account_bound"] is True and r_b["requires_account_binding"] is False
        assert "下一条消息即刻生效" in r_b["message"]
    r_single = svc.handle_self_grant({"kind": "role", "target": "qms_reader"}, _dm("qms_single", "单库", "QS"), deps=deps)
    assert r_single["account_bound"] is True and r_single["bound_dbs"] == ["nuvo"]
    assert "仅关联 QMS nuvo 库" in r_single["message"]
    r_leg = svc.handle_self_grant({"kind": "role", "target": "qms_reader"}, _dm("qms_legacy", "旧", "QL"), deps=deps)
    assert r_leg["account_bound"] is True and r_leg["bound_dbs"] == ["kustom"]
    assert "仅关联 QMS kustom 库" in r_leg["message"]
    for uid in (
        "qms_prefixed_only",
        "qms_other_db",
        "qms_non_str",
        "qms_empty_dict",
        "qms_ask",
        "qms_pending",
        "qms_disabled",
        "qms_empty_obj",
    ):
        r_bad = svc.handle_self_grant({"kind": "role", "target": "qms_reader"}, _dm(uid, uid, uid), deps=deps)
        assert r_bad["account_bound"] is False and r_bad["requires_account_binding"] is True, uid

    # Corrupt map file: handle_catalog must not crash, handle_self_grant must still write audit and warn.
    env.paths.qms_map_file.write_text("{broken json", encoding="utf-8")
    cat_corrupt = svc.handle_catalog({}, _dm("corrupt_u", "C", "CU"), deps=deps)
    qms_role_c = next(r for r in cat_corrupt["green_self_grant"]["roles"] if r["target"] == "qms_reader")
    assert qms_role_c["account_bound"] is None and "暂无法读取" in qms_role_c["account_binding_note"]
    r_corrupt = svc.handle_self_grant({"kind": "role", "target": "qms_reader"}, _dm("corrupt_u", "C", "CU"), deps=deps)
    assert r_corrupt["ok"] is True and r_corrupt["changed"] is True and r_corrupt["account_bound"] is None
    assert "binding_check_error" in r_corrupt and "暂无法读取" in r_corrupt["message"]
    audit_lines = svc.audit_log_path(env.paths.state_dir).read_text(encoding="utf-8").splitlines()
    assert any('"corrupt_u"' in line for line in audit_lines)

    # resolve_paths respects QMS_WECOM_MAP, NUVO_QMS_ROOT, NUVO_ERP_ROOT, and ignores blank env vars.
    monkeypatch.setenv("NUVO_QMS_WECOM_MAP", "   ")
    monkeypatch.setenv("DWS_QMS_WECOM_MAP", "")
    monkeypatch.setenv("QMS_WECOM_MAP", "/tmp/qms-override.json")
    monkeypatch.setenv("NUVO_ERP_WECOM_MAP", "  ")
    monkeypatch.setenv("DWS_ERP_WECOM_MAP", "")
    monkeypatch.setenv("NUVO_ERP_ROOT", "/tmp/erp-root")
    rp = svc.resolve_paths()
    assert rp.qms_map_file == Path("/tmp/qms-override.json")
    assert rp.erp_map_file == Path("/tmp/erp-root/erp-wecom-map.json")
    monkeypatch.delenv("QMS_WECOM_MAP")
    monkeypatch.setenv("NUVO_QMS_ROOT", "/tmp/qms-root")
    assert svc.resolve_paths().qms_map_file == Path("/tmp/qms-root/qms-wecom-map.json")


def test_yellow_validations_redline_green_redirect_already_and_idempotency(tmp_path: Path) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()

    for args, expected in (
        ({"kind": "role", "target": "desktop_control", "reason": "我要控制桌面"}, "REDLINE_FORBIDDEN"),
        ({"kind": "workspace", "target": "finance", "workspace_role": "MANAGER", "reason": "我要管理员"}, "REDLINE_FORBIDDEN"),
        ({"kind": "role", "target": "erp_reader", "reason": "只读库存"}, "USE_SELF_GRANT"),
        ({"kind": "printer_default", "target": "COLOR_M180N", "reason": "换打印机"}, "USE_SELF_GRANT"),
        ({"kind": "ickey", "target": "ickey", "reason": "查IC"}, "USE_SELF_GRANT"),
        ({"kind": "qms_iqc_pilot", "target": "qms_iqc_pilot", "qms_name": "张三", "qms_code": "bad code!", "inspector_num": 1, "reason": "检验试点"}, "INVALID_ARGUMENT"),
        ({"kind": "qms_iqc_pilot", "target": "qms_iqc_pilot", "qms_name": "张三", "qms_code": "IQC09", "inspector_num": True, "reason": "检验试点"}, "INVALID_ARGUMENT"),
    ):
        with pytest.raises(AdapterError) as exc:
            svc.handle_oa_request(args, _dm(), deps=deps)
        assert exc.value.code == expected

    # Already granted short-circuits
    assert svc.handle_oa_request({"kind": "chat_group", "target": "all_staff", "reason": "读全员群"}, _dm(), deps=deps)["already_granted"] is True
    assert svc.handle_oa_request({"kind": "lan_share", "target": "syq_bom", "reason": "查BOM"}, _dm("dept_uid", "部", "D"), deps=deps)["already_granted"] is True
    assert svc.handle_oa_request({"kind": "workspace", "target": "procurement", "workspace_role": "READER", "reason": "查看采购文档"}, _dm(), deps=deps)["already_granted"] is True
    assert svc.handle_oa_request({"kind": "workspace", "target": "finance", "workspace_role": "READER", "reason": "查看财务报表"}, _dm(ADMIN_UID, "马总", "MALL"), deps=deps)["already_granted"] is True

    # Idempotency for pending_approval
    r1 = svc.handle_oa_request({"kind": "lan_share", "target": "syq_bom", "reason": "核对BOM版本"}, _dm(), deps=deps)
    r2 = svc.handle_oa_request({"kind": "lan_share", "target": "syq_bom", "reason": "重复提交"}, _dm(), deps=deps)
    assert r1["ok"] is True and r2["idempotent"] is True and r2["oa_proc_inst_id"] == r1["oa_proc_inst_id"]
    assert len(env.created_oa) == 1


def test_sync_all_six_yellow_kinds_and_wiki_retry(tmp_path: Path) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()

    # Empty queue -> zero API calls
    idle = sync_mod.run_sync(deps=deps)
    assert idle["ok"] is True and idle["checked"] == 0

    reqs = [
        svc.handle_oa_request({"kind": "role", "target": "erp_plan_draft", "reason": "录入周计划"}, _dm(), deps=deps),
        svc.handle_oa_request({"kind": "lan_share", "target": "syq_bom", "reason": "看BOM目录"}, _dm(), deps=deps),
        svc.handle_oa_request({"kind": "chat_group", "target": "procurement", "reason": "看采购群"}, _dm(), deps=deps),
        svc.handle_oa_request({"kind": "workspace", "target": "finance", "workspace_role": "EDITOR", "reason": "协作编辑"}, _dm(), deps=deps),
        svc.handle_oa_request({"kind": "printer_access", "target": "FIN_HP_135", "reason": "打印凭证"}, _dm(), deps=deps),
        svc.handle_oa_request(
            {"kind": "qms_iqc_pilot", "target": "qms_iqc_pilot", "qms_name": "张三", "qms_code": "IQC02", "inspector_num": 2, "reason": "IQC写单试点"},
            _dm(),
            deps=deps,
        ),
    ]
    for r in reqs:
        env.approve_oa(r["oa_proc_inst_id"])

    # Simulate transient failure on first dws wiki member add call
    env.wiki_fail_once = True
    rep1 = sync_mod.run_sync(deps=deps)
    assert rep1["ok"] is False
    assert len(rep1["applied"]) == 5
    assert len(rep1["errors"]) == 1 and "WIKI_SYNC_FAILED" in rep1["errors"][0]["error"]

    # Local configs for all 6 are already applied
    assert "erp_plan_draft" in _read_json(env.paths.permissions_file)["identities"]["EMP1"]["roles"]
    assert _read_json(env.paths.lan_shares_file)["shares"]["syq_bom"]["allow_users"][EMP_UID] == "张三"
    assert EMP_UID in _read_json(env.paths.chat_groups_file)["groups"]["procurement"]["allow_users"]
    pr = _read_json(env.paths.printer_routing_file)
    assert f"dws:{EMP_UID}" in pr["printers"]["FIN_HP_135"]["allowed_contact_ids"]
    assert pr["by_contact_id"][f"dws:{EMP_UID}"] == "FIN_HP_135"
    assert _read_json(env.paths.qms_iqc_pilot_file)["pilot_inspectors"][EMP_UID]["qms_code"] == "IQC02"

    # Never downgrade existing workspace member; here EMP_UID added as EDITOR while ADMIN stays MANAGER
    fin_members = _read_json(env.paths.workspaces_file)["spaces"]["finance"]["members"]
    roles_by_id = {m["id"]: m["role"] for m in fin_members if m["type"] == "USER"}
    assert roles_by_id[ADMIN_UID] == "MANAGER" and roles_by_id[EMP_UID] == "EDITOR"

    # Retry completes wiki sync and notifies caller
    rep2 = sync_mod.run_sync(deps=deps)
    assert rep2["ok"] is True and len(rep2["applied"]) == 1 and len(rep2["notified"]) == 1
    assert any("wiki" in c and "member" in c and "add" in c for c in env.dws_calls)

    # Confirm no downgrade helper check
    res_no_down = svc.apply_workspace_config_grant(
        env.paths.workspaces_file, EMP2_UID, "finance", name="李四", role="READER"
    )
    assert res_no_down["changed"] is False and res_no_down["role"] == "EDITOR"

    # Third run is idle
    assert sync_mod.run_sync(deps=deps)["checked"] == 0
    audit_lines = svc.audit_log_path(env.paths.state_dir).read_text(encoding="utf-8").strip().splitlines()
    assert len(audit_lines) == 13  # 6 submitted + 6 applied + 1 wiki_synced retry


def test_sync_anti_tamper_reject_cancel_and_dry_run(tmp_path: Path) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()

    r_tamper = svc.handle_oa_request({"kind": "lan_share", "target": "syq_ecn", "reason": "查ECN图纸"}, _dm(), deps=deps)
    env.approve_oa(r_tamper["oa_proc_inst_id"])
    # Tamper originator
    env.oa_details[r_tamper["oa_proc_inst_id"]]["originatorUserId"] = "999999"
    rep_t = sync_mod.run_sync(deps=deps)
    assert rep_t["ok"] is False and "ORIGINATOR_MISMATCH" in rep_t["errors"][0]["error"]
    assert EMP_UID not in _read_json(env.paths.lan_shares_file)["shares"]["syq_ecn"]["allow_users"]

    # Non-admin final approver
    env.oa_details[r_tamper["oa_proc_inst_id"]]["originatorUserId"] = EMP_UID
    env.approve_oa(r_tamper["oa_proc_inst_id"], approver_uid="777777")
    rep_na = sync_mod.run_sync(deps=deps)
    assert rep_na["ok"] is False and "FINAL_APPROVER_NOT_ADMIN" in rep_na["errors"][0]["error"]

    # Valid approver but dry_run makes zero changes
    env.approve_oa(r_tamper["oa_proc_inst_id"], approver_uid=ADMIN_UID)
    rep_dry = sync_mod.run_sync(deps=deps, dry_run=True)
    assert rep_dry["ok"] is True and rep_dry["applied"] == []
    assert EMP_UID not in _read_json(env.paths.lan_shares_file)["shares"]["syq_ecn"]["allow_users"]

    # Local spec tamper (before r_tamper is applied)
    rp = svc.request_file_path(env.paths.state_dir, r_tamper["request_id"])
    rec = _read_json(rp)
    orig_target = rec["spec"]["target"]
    rec["spec"]["target"] = "syq_bom"
    _write_json(rp, rec)
    rep_sp = sync_mod.run_sync(deps=deps)
    assert "SPEC_TAMPERED" in rep_sp["errors"][0]["error"]
    assert EMP_UID not in _read_json(env.paths.lan_shares_file)["shares"]["syq_bom"]["allow_users"]

    # Restore spec and verify cancel flow
    rec["spec"]["target"] = orig_target
    _write_json(rp, rec)
    env.oa_details[r_tamper["oa_proc_inst_id"]]["status"] = "TERMINATED"

    # Reject flow + cancel flow
    r_rej = svc.handle_oa_request({"kind": "chat_group", "target": "procurement", "reason": "测试拒绝"}, _dm(), deps=deps)
    env.oa_details[r_rej["oa_proc_inst_id"]].update({
        "status": "COMPLETED",
        "result": "refuse",
        "operationRecords": [{"type": "EXECUTE_TASK_NORMAL", "result": "REFUSE", "remark": "非业务需要"}],
    })
    rep_rej = sync_mod.run_sync(deps=deps)
    assert rep_rej["rejected"] == [r_rej["request_id"]]
    assert rep_rej["canceled"] == [r_tamper["request_id"]]
    assert EMP_UID not in _read_json(env.paths.chat_groups_file)["groups"]["procurement"]["allow_users"]
    assert EMP_UID not in _read_json(env.paths.lan_shares_file)["shares"]["syq_ecn"]["allow_users"]
    assert any("审批未通过" in m and "非业务需要" in m for _, m in env.notifications)
    assert any("已撤销" in m for _, m in env.notifications)


def test_p0_p1_security_and_edge_regressions(tmp_path: Path) -> None:
    env = _FakeEnv(tmp_path)
    deps = env.make_deps()

    # P0-2: cross-channel spoofing (even with admin UID) must fail closed
    with pytest.raises(AdapterError) as exc_ch:
        svc.handle_catalog({"all_users": True}, {"contact_id": f"wecom:{ADMIN_UID}", "principal": "MALL", "chat_type": "dm"}, deps=deps)
    assert exc_ch.value.code == "CHANNEL_MISMATCH"

    # P2-4: "role: desktop_control" with whitespace blocked as REDLINE_FORBIDDEN
    with pytest.raises(AdapterError) as exc_rp:
        svc.handle_self_grant({"kind": "role", "target": "role: desktop_control"}, _dm(), deps=deps)
    assert exc_rp.value.code == "REDLINE_FORBIDDEN"

    # P2-5: string "false" for all_users must NOT grant admin view
    cat_str = svc.handle_catalog({"all_users": "false"}, _dm(), deps=deps)
    assert cat_str["ok"] is True

    # P0-1: identities key recognized and duplicate dws:<uid> fails closed
    perms = _read_json(env.paths.permissions_file)
    perms["identities"]["IDENT_KEY"] = {"identities": ["dws:555001"], "accounts": {"erp": {"newnuvo": "u555"}}, "roles": ["qms_reader"]}
    _write_json(env.paths.permissions_file, perms)
    r_id = svc.handle_self_grant({"kind": "role", "target": "erp_reader"}, _dm("555001", "王五", "IDENT_KEY"), deps=deps)
    assert r_id["detail"]["principal"] == "IDENT_KEY"
    perms2 = _read_json(env.paths.permissions_file)
    assert perms2["identities"]["IDENT_KEY"]["roles"] == ["qms_reader", "erp_reader"]
    assert perms2["identities"]["IDENT_KEY"]["identities"] == ["dws:555001"]
    assert "DWS_555001" not in perms2["identities"]

    perms2["identities"]["DUP_KEY"] = {"ids": ["dws:555001"], "roles": []}
    _write_json(env.paths.permissions_file, perms2)
    with pytest.raises(AdapterError) as exc_dup:
        svc.handle_self_grant({"kind": "role", "target": "erp_reader"}, _dm("555001", "王五", "IDENT_KEY"), deps=deps)
    assert exc_dup.value.code == "STATE_CORRUPT"

    # P0-3: ickey disabled under dws:<uid> or truthy string blocks self-grant
    ickey = _read_json(env.paths.ickey_map_file)
    ickey["by_wecom_id"]["dws:666001"] = {"name": "停用A", "dept": "采购", "disabled": "true"}
    _write_json(env.paths.ickey_map_file, ickey)
    with pytest.raises(AdapterError) as exc_dis:
        svc.handle_self_grant({"kind": "ickey", "target": "ickey"}, _dm("666001", "停用A", "P666"), deps=deps)
    assert exc_dis.value.code == "MANUALLY_DISABLED"
    assert svc.handle_catalog({}, _dm("666001", "停用A", "P666"), deps=deps)["me"]["ickey_status"] == "disabled"

    # P1-2: dws wiki member add rc=0 with partial failure/success=false/errcode is caught
    assert svc._dws_wiki_response_error({"success": False}) is not None
    assert svc._dws_wiki_response_error({"errcode": 40001, "errmsg": "denied"}) is not None
    assert svc._dws_wiki_response_error({"ok": True, "result": {"failedMembers": [{"id": "1"}]}}) is not None
    assert svc._dws_wiki_response_error({"ok": True, "result": {}}) is None
    assert svc._dws_wiki_response_error([]) is not None

    # P1-6: non-list allowed_contact_ids fails loud in apply_printer_access
    pr = _read_json(env.paths.printer_routing_file)
    pr["printers"]["BAD_ACL"] = {"label": "异常打印机", "allowed_contact_ids": "not-a-list"}
    _write_json(env.paths.printer_routing_file, pr)
    with pytest.raises(AdapterError) as exc_acl:
        svc.apply_printer_access(env.paths.printer_routing_file, EMP_UID, "BAD_ACL")
    assert exc_acl.value.code == "STATE_CORRUPT"

    # P1-7: qms_iqc_pilot conflict detection & preserving extra fields
    with pytest.raises(AdapterError) as exc_qc:
        svc.handle_oa_request(
            {"kind": "qms_iqc_pilot", "target": "qms_iqc_pilot", "qms_name": "冒用", "qms_code": "IQC01", "inspector_num": 9, "reason": "申请重复编码"},
            _dm(),
            deps=deps,
        )
    assert exc_qc.value.code == "CONFLICT_QMS_CODE"
    iqc = _read_json(env.paths.qms_iqc_pilot_file)
    iqc["pilot_inspectors"]["existing_iqc"]["custom_note"] = "keep-me"
    _write_json(env.paths.qms_iqc_pilot_file, iqc)
    svc.apply_qms_iqc_pilot_grant(env.paths.qms_iqc_pilot_file, "existing_iqc", ding_name="老检验", qms_name="老检验2", qms_code="IQC01", inspector_num=1)
    assert _read_json(env.paths.qms_iqc_pilot_file)["pilot_inspectors"]["existing_iqc"]["custom_note"] == "keep-me"

    # P1-3: wiki retry recomputes highest effective role (never downgrades EDITOR to READER)
    r_ws = svc.handle_oa_request({"kind": "workspace", "target": "finance", "workspace_role": "READER", "reason": "阅读财务文档"}, _dm(), deps=deps)
    env.approve_oa(r_ws["oa_proc_inst_id"])
    env.wiki_fail_once = True
    rep_w1 = sync_mod.run_sync(deps=deps)
    assert rep_w1["ok"] is False and "WIKI_SYNC_FAILED" in rep_w1["errors"][0]["error"]
    ws_data = _read_json(env.paths.workspaces_file)
    for m in ws_data["spaces"]["finance"]["members"]:
        if m.get("id") == EMP_UID and m.get("type") == "USER":
            m["role"] = "EDITOR"
    _write_json(env.paths.workspaces_file, ws_data)
    env.dws_calls.clear()
    rep_w2 = sync_mod.run_sync(deps=deps)
    assert rep_w2["ok"] is True
    wiki_cmd = next(c for c in env.dws_calls if "wiki" in c and "add" in c)
    assert '"roleId":"EDITOR"' in " ".join(wiki_cmd)

    # P1-5: race double-submit returns idempotent + orphaned_oa_proc_inst_id
    orig_create = env.make_deps().create_oa_instance
    raced = {"done": False}
    def racing_create(uid: str, dept_id: int, pcode: str, fvs: list[dict[str, str]]) -> str:
        first_id = orig_create(uid, dept_id, pcode, fvs)
        if not raced["done"]:
            raced["done"] = True
            # Write a competing pending record before outer lock re-acquired
            spec2 = {"caller_uid": uid, "caller_name": "张三", "caller_dept": "采购部", "kind": "lan_share", "target": "syq_ecn", "target_label": "ECN共享目录", "extra": {}, "reason": "竞争写入测试"}
            sha2 = svc._compute_payload_sha256(spec2)
            rid2 = f"acc_20261224T040000000001Z_{sha2[:12]}"
            _write_json(svc.request_file_path(env.paths.state_dir, rid2), {"request_id": rid2, "payload_sha256": sha2, "status": "pending_approval", "oa_proc_inst_id": "inst_winner", "oa_process_code": PROCESS_CODE, "spec": spec2})
        return first_id
    race_deps = env.make_deps()
    race_deps.create_oa_instance = racing_create
    r_race = svc.handle_oa_request({"kind": "lan_share", "target": "syq_ecn", "reason": "竞争写入测试"}, _dm(), deps=race_deps)
    assert r_race["idempotent"] is True and r_race["oa_proc_inst_id"] == "inst_winner"
    assert r_race.get("orphaned_oa_proc_inst_id")

    # P2: sync_access_approvals CLI --allow-missing
    miss_rep = sync_mod.run_sync(state_dir=tmp_path / "does_not_exist", allow_missing=True)
    assert miss_rep["ok"] is True and miss_rep["checked"] == 0

