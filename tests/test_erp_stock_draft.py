from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters.erp import erp_stock_draft as mod

CALLER = {
    "principal": "wh_op",
    "contact_id": "dws:uid_wh",
    "chat_type": "dm",
    "run_id": "turn-1",
    "account": {"newnuvo": "zly"},
}


def _caller_turn(base: dict[str, Any], run_id: str) -> dict[str, Any]:
    return {**base, "chat_type": "dm", "run_id": run_id}


def _setup_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    fake_session = tmp_path / "erp-zly-newnuvo.json"
    fake_session.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("NUVO_PREVIEW_SECRET", "test-draft-secret-456")
    monkeypatch.setenv("NUVO_ERP_STOCK_DRAFT_PREVIEW_STORE", str(tmp_path / "used.json"))
    monkeypatch.delenv("NUVO_ERP_ALLOWED_EVENTS", raising=False)
    monkeypatch.setattr(mod, "ensure_session", lambda bh, db: fake_session)
    # duplicate-draft guard queries the ledger; default to "no earlier draft" unless a test overrides
    monkeypatch.setattr(mod, "query_recent_docs", lambda *args, **kwargs: {})
    return fake_session


def test_describe_protocol_exposes_three_tools() -> None:
    proc = subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve()), "--describe"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    data = json.loads(proc.stdout)
    names = {t["name"]: t for t in data["tools"]}
    assert set(names.keys()) == {"check_stock", "stock_out_2001", "stock_draft"}

    assert names["check_stock"]["action"] == "check_stock"
    assert names["check_stock"]["lock"] == "erp_read"

    assert names["stock_out_2001"]["action"] == "stock_out_2001"
    assert names["stock_out_2001"]["lock"] == "erp_stock_draft"
    assert names["stock_out_2001"]["dry_run_when"] == {"commit": False}

    draft = names["stock_draft"]
    assert draft["action"] == "stock_draft"
    assert draft["lock"] == "erp_stock_draft"
    assert draft["dry_run_when"] == {"commit": False}
    schema = draft["inputSchema"]
    assert set(schema["required"]) == {"event_no", "warehouse", "items"}
    assert schema["properties"]["event_no"]["enum"] == [
        "1002",
        "1003",
        "1005",
        "1013",
        "2001",
        "2002",
        "2003",
        "2005",
        "2007",
        "2009",
        "2013",
    ]
    assert "po_no" in schema["properties"]
    assert "dept_no" in schema["properties"]
    assert schema["properties"]["allow_shortage"]["type"] == "boolean"
    assert schema["properties"]["allow_shortage"]["default"] is False
    assert "allow_shortage" not in names["stock_out_2001"]["inputSchema"]["properties"]


@pytest.mark.parametrize("bad_event", ["1008", "2008", "1009", "9999", "0000", "", None, True])
def test_forbidden_and_unknown_events_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_event: Any
) -> None:
    _setup_env(monkeypatch, tmp_path)
    with pytest.raises(mod.AdapterError) as exc:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": bad_event,
                    "warehouse": "10",
                    "items": [{"item_no": "ITEM01", "qty": 1}],
                },
            }
        )
    assert exc.value.code == "EVENT_NOT_ALLOWED"


def test_runtime_event_allowlist_subset_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)

    # Subset allowlist permits configured safe events and blocks others
    monkeypatch.setenv("NUVO_ERP_ALLOWED_EVENTS", "1005, 2001")
    assert mod.get_allowed_events() == frozenset({"1005", "2001"})
    assert mod.resolve_event("1005").menu_no == "011005"
    assert mod.resolve_event("2001").menu_no == "011012"
    with pytest.raises(mod.AdapterError) as exc_disabled:
        mod.resolve_event("2007")
    assert exc_disabled.value.code == "EVENT_NOT_ALLOWED"

    # Attempting to enable forbidden transfer events alongside safe event never allows forbidden
    monkeypatch.setenv("NUVO_ERP_ALLOWED_EVENTS", "2001,1008,2008,1009")
    assert mod.get_allowed_events() == frozenset({"2001"})
    for forbidden in ("1008", "2008", "1009"):
        with pytest.raises(mod.AdapterError) as exc_forb:
            mod.resolve_event(forbidden)
        assert exc_forb.value.code == "EVENT_NOT_ALLOWED"

    # Only forbidden/unknown events configured -> MUST fail closed (empty allowlist, never default to all 8)
    monkeypatch.setenv("NUVO_ERP_ALLOWED_EVENTS", "1008,2008,9999")
    assert mod.get_allowed_events() == frozenset()
    for ev in ("1008", "2001", "1005"):
        with pytest.raises(mod.AdapterError) as exc_closed:
            mod.resolve_event(ev)
        assert exc_closed.value.code == "EVENT_NOT_ALLOWED"


def test_inbound_receipt_skips_shortage_block_but_verifies_item_and_supports_po_no(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    # Stock is 0 (and pending_out=2 -> available=-2); inbound 1002 MUST NOT be blocked.
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "02ACM5PR01AQ": mod.StockSnapshot("02ACM5PR01AQ", Decimal("0"), Decimal("2")),
        },
    )
    captured: list[dict[str, Any]] = []

    def _fake_write(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {"account_no": "s2026000123" if kwargs["commit"] else "", "raw_output": "OK s2026000123"}

    monkeypatch.setattr(mod, "run_stock_new", _fake_write)

    base_args = {
        "database": "newnuvo",
        "event_no": "1002",
        "warehouse": "10",
        "po_no": "MO20261211",
        "items": [{"item_no": "02ACM5PR01AQ", "qty": 50}],
    }

    dry_res = mod.handle_request({"action": "stock_draft", "caller": CALLER, "arguments": {**base_args, "commit": False}})
    assert dry_res["ok"] is True
    assert dry_res["mode"] == "dry_run"
    assert dry_res["event_no"] == "1002"
    assert dry_res["direction"] == "in"
    assert dry_res["menu_no"] == "011002"
    assert dry_res["stock_check"] == "snapshot_only"
    assert dry_res["po_no"] == "MO20261211"
    assert dry_res["dept_no"] == ""
    assert dry_res["inventory_check"][0]["available"] == "-2"
    token = dry_res["preview_token"]
    assert token.startswith("pstock.")

    commit_res = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": _caller_turn(CALLER, "turn-2"),
            "arguments": {**base_args, "commit": True, "preview_token": token, "note": "车间确认产成品入库"},
        }
    )
    assert commit_res["ok"] is True
    assert commit_res["mode"] == "commit"
    assert commit_res["account_no"] == "s2026000123"
    assert captured[-1]["event_no"] == "1002"
    assert captured[-1]["po_no"] == "MO20261211"
    assert captured[-1]["dept_no"] == ""


def test_inbound_receipt_fails_loud_on_ghost_sku(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)

    def _query_missing(sf: Path, db: str, wh: str, items: list[str]) -> dict[str, mod.StockSnapshot]:
        return mod.parse_stock_query_output("NUVO_STK~EXISTING01~5~0~END\n", items)

    monkeypatch.setattr(mod, "query_stock", _query_missing)
    called_write = False

    def _boom(**_kwargs: Any) -> dict[str, Any]:
        nonlocal called_write
        called_write = True
        return {}

    monkeypatch.setattr(mod, "run_stock_new", _boom)

    with pytest.raises(mod.AdapterError) as exc:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": "1005",
                    "warehouse": "10",
                    "items": [{"item_no": "GHOST999", "qty": 3}],
                    "commit": False,
                },
            }
        )
    assert exc.value.code == "ITEM_NOT_FOUND"
    assert called_write is False


@pytest.mark.parametrize("out_event", ["2001", "2005", "2007", "2009"])
def test_all_outbound_events_enforce_stock_sufficiency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, out_event: str
) -> None:
    _setup_env(monkeypatch, tmp_path)
    # stock_now=10, pending_out=6 -> available=4; requesting 5 MUST block
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "ITEM01": mod.StockSnapshot("ITEM01", Decimal("10"), Decimal("6")),
        },
    )
    called_write = False

    def _boom(**_kwargs: Any) -> dict[str, Any]:
        nonlocal called_write
        called_write = True
        return {}

    monkeypatch.setattr(mod, "run_stock_new", _boom)

    with pytest.raises(mod.AdapterError) as exc:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": out_event,
                    "warehouse": "20",
                    "items": [{"item_no": "ITEM01", "qty": 5}],
                    "commit": False,
                },
            }
        )
    assert exc.value.code == "INSUFFICIENT_STOCK"
    assert exc.value.details["event_no"] == out_event
    assert exc.value.details["shortages"][0]["shortage"] == "1"
    assert called_write is False


def test_preview_token_binds_event_no_and_po_no_and_blocks_cross_event_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "ITEM01": mod.StockSnapshot("ITEM01", Decimal("100"), Decimal("0")),
        },
    )
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kwargs: {
            "account_no": ("s2026000001" if kwargs["event_no"].startswith("1") else "f2026000001")
            if kwargs["commit"]
            else "",
            "raw_output": "OK",
        },
    )

    base = {
        "database": "newnuvo",
        "warehouse": "10",
        "po_no": "PO-100",
        "items": [{"item_no": "ITEM01", "qty": 2}],
    }
    dry_1005 = mod.handle_request(
        {"action": "stock_draft", "caller": CALLER, "arguments": {**base, "event_no": "1005", "commit": False}}
    )
    tok_1005 = dry_1005["preview_token"]

    # Replaying 1005 preview token as 2001 or 2007 MUST fail with PREVIEW_MISMATCH
    for target_event in ("2001", "2007"):
        with pytest.raises(mod.AdapterError) as exc_ev:
            mod.handle_request(
                {
                    "action": "stock_draft",
                    "caller": _caller_turn(CALLER, "turn-2"),
                    "arguments": {
                        **base,
                        "event_no": target_event,
                        "commit": True,
                        "preview_token": tok_1005,
                        "note": "尝试跨事件重放",
                    },
                }
            )
        assert exc_ev.value.code == "PREVIEW_MISMATCH"

    # Tampering po_no MUST fail with PREVIEW_MISMATCH
    with pytest.raises(mod.AdapterError) as exc_po:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(CALLER, "turn-2"),
                "arguments": {
                    **base,
                    "event_no": "1005",
                    "po_no": "PO-999",
                    "commit": True,
                    "preview_token": tok_1005,
                    "note": "尝试篡改订单号",
                },
            }
        )
    assert exc_po.value.code == "PREVIEW_MISMATCH"

    # Replaying pstock token into stock_out_2001 MUST fail with PREVIEW_MISMATCH
    with pytest.raises(mod.AdapterError) as exc_tool:
        mod.handle_request(
            {
                "action": "stock_out_2001",
                "caller": _caller_turn(CALLER, "turn-2"),
                "arguments": {
                    "database": "newnuvo",
                    "warehouse": "10",
                    "dept_no": "0113",
                    "po_no": "PO-100",
                    "items": [{"item_no": "ITEM01", "qty": 2}],
                    "commit": True,
                    "preview_token": tok_1005,
                    "note": "尝试跨工具重放",
                },
            }
        )
    assert exc_tool.value.code == "PREVIEW_MISMATCH"

    # Original 1005 commit still works once, and second replay is blocked
    ok = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": _caller_turn(CALLER, "turn-2"),
            "arguments": {
                **base,
                "event_no": "1005",
                "commit": True,
                "preview_token": tok_1005,
                "note": "仓库确认其他入库",
            },
        }
    )
    assert ok["ok"] is True
    assert ok["account_no"] == "s2026000001"
    # Atomic update should leave no orphaned .tmp files
    assert list(tmp_path.glob("*.tmp")) == []

    with pytest.raises(mod.AdapterError) as exc_dup:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(CALLER, "turn-3"),
                "arguments": {
                    **base,
                    "event_no": "1005",
                    "commit": True,
                    "preview_token": tok_1005,
                    "note": "仓库确认其他入库",
                },
            }
        )
    assert exc_dup.value.code == "PREVIEW_ALREADY_USED"


def test_stock_draft_requires_warehouse_and_validates_po_no_injection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    with pytest.raises(mod.AdapterError) as exc_wh:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": "1005",
                    "items": [{"item_no": "ITEM01", "qty": 1}],
                },
            }
        )
    assert exc_wh.value.code == "INVALID_ARG"

    for bad_po in ("-Commit", "PO..123", "PO'1", "PO;1", "PO:1"):
        with pytest.raises(mod.AdapterError) as exc_po:
            mod.handle_request(
                {
                    "action": "stock_draft",
                    "caller": CALLER,
                    "arguments": {
                        "event_no": "2009",
                        "warehouse": "01",
                        "po_no": bad_po,
                        "items": [{"item_no": "ITEM01", "qty": 1}],
                    },
                }
            )
        assert exc_po.value.code == "INVALID_ARG"


def test_run_stock_new_args_doc_prefix_and_fail_loud_error_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    erp_root = tmp_path / "sksoft-erp"
    erp_root.mkdir()
    (erp_root / "erp.ps1").write_text("# stub", encoding="utf-8")
    session_file = tmp_path / "erp-zly-newnuvo.json"
    session_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("NUVO_ERP_ROOT", str(erp_root))
    monkeypatch.delenv("NUVO_ERP_ALLOWED_EVENTS", raising=False)

    recorded_args: list[list[str]] = []
    recorded_plans: list[dict[str, Any]] = []

    def _fake_ps(script: Path, args: list[str], *, timeout_sec: float = 25.0) -> tuple[int, str, str]:
        recorded_args.append(args)
        if "-PlanFile" in args:
            fp = Path(args[args.index("-PlanFile") + 1])
            recorded_plans.append(__import__("json").loads(fp.read_text(encoding="utf-8")))
        marker = "[committed]" if "-Commit" in args else "[dry-run] rolled back"
        return 0, f"s2026000456~1013~s~新单~1~-~0~0~0~10\n{marker}\n", ""

    monkeypatch.setattr(mod, "run_powershell", _fake_ps)

    res = mod.run_stock_new(
        event_no="1013",
        session_file=session_file,
        database="newnuvo",
        warehouse="05",
        dept_no="",
        items_arg="ITEM01:10",
        dj_no="REF-01",
        by_man="OpB",
        po_no="WW-2026-01",
        commit=True,
        note="外协退料确认",
    )
    assert res["account_no"] == "s2026000456"
    ps_args = recorded_args[-1]
    assert ps_args[0] == "tx-plan" and "-PlanFile" in ps_args
    assert "-Commit" in ps_args and "-Note" not in ps_args
    plan_doc = recorded_plans[-1]
    assert plan_doc["op"] == "stock-new" and plan_doc["menu_cdbhs"] == ["011004"]
    assert plan_doc["note"] == "外协退料确认"
    plan_sql = "\n".join(plan_doc["stmts"])
    assert "e.event_no='1013'" in plan_sql
    assert "'WW-2026-01'" in plan_sql and "dept_no" not in plan_sql

    # Missing [committed] or mixed [dry-run] marker fails closed (ERP_WRITE_UNCONFIRMED)
    for bad_out in ("Created draft s2026000456\n", "s2026000456~1013\n[dry-run] rolled back\n", "s2026000456\n[committed]\n[dry-run]\n"):
        monkeypatch.setattr(mod, "run_powershell", lambda _s, _a, _o=bad_out, **_k: (0, _o, ""))
        with pytest.raises(mod.AdapterError) as exc_unconf:
            mod.run_stock_new(
                event_no="1013",
                session_file=session_file,
                database="newnuvo",
                warehouse="05",
                dept_no="",
                items_arg="ITEM01:10",
                dj_no="",
                by_man="",
                po_no="",
                commit=True,
                note="外协退料确认",
            )
        assert exc_unconf.value.code == "ERP_WRITE_UNCONFIRMED"

    # Embedded doc-like token in arbitrary text line must NOT be guessed as account_no
    monkeypatch.setattr(
        mod,
        "run_powershell",
        lambda _s, _a, **_k: (0, "note mentioned s2026999999 earlier\n[committed]\n", ""),
    )
    res_no_guess = mod.run_stock_new(
        event_no="1013",
        session_file=session_file,
        database="newnuvo",
        warehouse="05",
        dept_no="",
        items_arg="ITEM01:10",
        dj_no="",
        by_man="",
        po_no="",
        commit=True,
        note="外协退料确认",
    )
    assert res_no_guess["account_no"] == ""
    assert "account_no_warning" in res_no_guess

    # Fail-loud even if rc == 0 when output contains [deny / [reject / [err
    for err_line in ("[deny] xt_yhqx missing 011004", "[reject] bad warehouse", "[err] db failed"):
        monkeypatch.setattr(mod, "run_powershell", lambda _s, _a, _err=err_line, **_k: (0, _err, ""))
        with pytest.raises(mod.AdapterError) as exc_err:
            mod.run_stock_new(
                event_no="1013",
                session_file=session_file,
                database="newnuvo",
                warehouse="05",
                dept_no="",
                items_arg="ITEM01:10",
                dj_no="",
                by_man="",
                po_no="",
                commit=False,
                note="",
            )
        assert exc_err.value.code == "ERP_STOCK_NEW_FAILED"


def test_stock_out_2001_action_in_stock_draft_adapter_preserves_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "02ACM5PR01AQ": mod.StockSnapshot("02ACM5PR01AQ", Decimal("10"), Decimal("0")),
        },
    )
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kwargs: (captured.append(kwargs), {"account_no": "f2026000777" if kwargs["commit"] else "", "raw_output": "OK"})[1],
    )

    dry = mod.handle_request(
        {
            "action": "stock_out_2001",
            "caller": CALLER,
            "arguments": {"items": [{"item_no": "02ACM5PR01AQ", "qty": 3}], "commit": False},
        }
    )
    assert dry["warehouse"] == "10"
    assert dry["dept_no"] == "0113"
    assert dry["event_no"] == "2001"
    assert dry["preview_token"].startswith("p2001.")
    assert captured[-1]["event_no"] == "2001"
    assert captured[-1]["warehouse"] == "10"
    assert captured[-1]["dept_no"] == "0113"


@pytest.mark.parametrize(
    ("event_no", "expected_menu"),
    [("1002", "011002"), ("1003", "011002"), ("1005", "011005"), ("1013", "011004")],
)
def test_all_four_inbound_events_succeed_with_expected_menu_and_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event_no: str, expected_menu: str
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {"ITEM01": mod.StockSnapshot("ITEM01", Decimal("0"), Decimal("0"))},
    )
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kwargs: {
            "account_no": "s2026000888" if kwargs["commit"] else "",
            "raw_output": "OK s2026000888",
        },
    )
    args = {"event_no": event_no, "warehouse": "02", "items": [{"item_no": "ITEM01", "qty": 5}]}
    dry = mod.handle_request({"action": "stock_draft", "caller": CALLER, "arguments": {**args, "commit": False}})
    assert dry["menu_no"] == expected_menu
    assert dry["direction"] == "in"
    assert dry["stock_check"] == "snapshot_only"
    commit = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": _caller_turn(CALLER, "turn-2"),
            "arguments": {
                **args,
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "确认入库草稿",
            },
        }
    )
    assert commit["account_no"] == "s2026000888"


def test_preview_token_expiry_signature_and_store_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    store = tmp_path / "used.json"
    store.write_text(json.dumps({"stale_hash": 100}), encoding="utf-8")

    tok, exp = mod.mint_preview_token(
        caller=CALLER,
        database="newnuvo",
        bh="zly",
        event_no="2005",
        warehouse="10",
        dept_no="",
        dj_no="",
        by_man="",
        po_no="PO-1",
        items_arg="ITEM01:2",
        now_ts=10000,
    )
    assert exp == 10000 + mod.PREVIEW_TTL_SEC

    # Expired token rejected
    with pytest.raises(mod.AdapterError) as exc_exp:
        mod.verify_and_consume_preview_token(
            tok,
            caller=CALLER,
            database="newnuvo",
            bh="zly",
            event_no="2005",
            warehouse="10",
            dept_no="",
            dj_no="",
            by_man="",
            po_no="PO-1",
            items_arg="ITEM01:2",
            now_ts=exp + 1,
        )
    assert exc_exp.value.code == "PREVIEW_EXPIRED"

    # Bad signature rejected
    bad_sig_tok = tok[:-4] + "0000"
    with pytest.raises(mod.AdapterError) as exc_sig:
        mod.verify_and_consume_preview_token(
            bad_sig_tok,
            caller=CALLER,
            database="newnuvo",
            bh="zly",
            event_no="2005",
            warehouse="10",
            dept_no="",
            dj_no="",
            by_man="",
            po_no="PO-1",
            items_arg="ITEM01:2",
            now_ts=10005,
        )
    assert exc_sig.value.code == "PREVIEW_INVALID"

    # Valid consume prunes stale entries from store
    mod.verify_and_consume_preview_token(
        tok,
        caller=CALLER,
        database="newnuvo",
        bh="zly",
        event_no="2005",
        warehouse="10",
        dept_no="",
        dj_no="",
        by_man="",
        po_no="PO-1",
        items_arg="ITEM01:2",
        now_ts=10005,
    )
    persisted = json.loads(store.read_text(encoding="utf-8"))
    assert "stale_hash" not in persisted
    assert len(persisted) == 1


def test_check_stock_action_and_max_items_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "ITEM01": mod.StockSnapshot("ITEM01", Decimal("12"), Decimal("2")),
        },
    )
    res = mod.handle_request(
        {
            "action": "check_stock",
            "caller": CALLER,
            "arguments": {"warehouse": "10", "items": ["item01", "ITEM01"]},
        }
    )
    assert res["ok"] is True
    assert res["items"] == [{"item_no": "ITEM01", "stock_now": "12", "pending_out": "2", "available": "10"}]

    with pytest.raises(mod.AdapterError) as exc_max:
        mod.handle_request(
            {
                "action": "check_stock",
                "caller": CALLER,
                "arguments": {"warehouse": "10", "items": [f"ITEM{i:02d}" for i in range(51)]},
            }
        )
    assert exc_max.value.code == "INVALID_ARG"


@pytest.mark.parametrize(
    ("event_no", "expected_menu"),
    [("2002", "011008"), ("2003", "011009"), ("2013", "011011")],
)
def test_material_issue_events_support_dry_run_and_enforce_shortage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event_no: str, expected_menu: str
) -> None:
    _setup_env(monkeypatch, tmp_path)
    spec = mod.resolve_event(event_no)
    assert spec.direction == "out"
    assert spec.menu_no == expected_menu
    assert spec.doc_prefix == "f"

    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "MAT01": mod.StockSnapshot("MAT01", Decimal("10"), Decimal("2")),
        },
    )
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kw: {"raw_output": f"dry-run {kw['event_no']}", "account_no": None},
    )

    caller_wxl = {
        "principal": "WXL",
        "contact_id": "dws:uid_wxl",
        "chat_type": "dm",
        "run_id": "wxl-turn-1",
        "account": {"newnuvo": "wxl"},
    }
    # Shortage blocked
    with pytest.raises(mod.AdapterError) as exc_short:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": caller_wxl,
                "arguments": {
                    "event_no": event_no,
                    "warehouse": "01",
                    "items": [{"item_no": "MAT01", "qty": 9}],
                    "commit": False,
                },
            }
        )
    assert exc_short.value.code == "INSUFFICIENT_STOCK"

    # Sufficient stock succeeds dry-run with preview_token
    res = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": caller_wxl,
            "arguments": {
                "event_no": event_no,
                "warehouse": "01",
                "items": [{"item_no": "MAT01", "qty": 5}],
                "commit": False,
            },
        }
    )
    assert res["ok"] is True
    assert res["operator"] == "wxl"
    assert res["event_no"] == event_no
    assert res["preview_token"].startswith("pstock.")

    # Commit succeeds once with f... account_no and workshop review status_hint
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kw: {
            "raw_output": f"created f20261212001 for {kw['event_no']}",
            "account_no": "f20261212001",
        },
    )
    commit_res = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": _caller_turn(caller_wxl, "wxl-turn-2"),
            "arguments": {
                "event_no": event_no,
                "warehouse": "01",
                "items": [{"item_no": "MAT01", "qty": 5}],
                "commit": True,
                "preview_token": res["preview_token"],
                "note": f"王晓连私聊确认提交{event_no}领料单",
            },
        }
    )
    assert commit_res["ok"] is True
    assert commit_res["mode"] == "commit"
    assert commit_res["account_no"] == "f20261212001"
    assert "业务审批负责人" in commit_res["status_hint"]

    # Replay with same token blocked
    with pytest.raises(mod.AdapterError) as exc_replay:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(caller_wxl, "wxl-turn-3"),
                "arguments": {
                    "event_no": event_no,
                    "warehouse": "01",
                    "items": [{"item_no": "MAT01", "qty": 5}],
                    "commit": True,
                    "preview_token": res["preview_token"],
                    "note": "重复提交测试",
                },
            }
        )
    assert exc_replay.value.code == "PREVIEW_ALREADY_USED"


def test_stock_draft_propagates_account_no_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "MAT01": mod.StockSnapshot("MAT01", Decimal("10"), Decimal("0")),
        },
    )
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kw: {"raw_output": "committed without doc no", "account_no": None, "account_no_warning": "doc no missing"},
    )
    caller_wxl = {
        "principal": "WXL",
        "contact_id": "dws:uid_wxl",
        "chat_type": "dm",
        "run_id": "wxl-turn-1",
        "account": {"newnuvo": "wxl"},
    }
    dry = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": caller_wxl,
            "arguments": {"event_no": "2003", "warehouse": "01", "items": [{"item_no": "MAT01", "qty": 2}], "commit": False},
        }
    )
    res = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": _caller_turn(caller_wxl, "wxl-turn-2"),
            "arguments": {
                "event_no": "2003",
                "warehouse": "01",
                "items": [{"item_no": "MAT01", "qty": 2}],
                "commit": True,
                "preview_token": dry["preview_token"],
                "note": "确认测试单号告警透传",
            },
        }
    )
    assert res["account_no_warning"] == "doc no missing"


@pytest.mark.parametrize("event_no", ["2002", "2003", "2013"])
def test_picking_events_allow_shortage_two_phase_and_token_binding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event_no: str
) -> None:
    _setup_env(monkeypatch, tmp_path)
    caller_wxl = {
        "principal": "WXL",
        "contact_id": "dws:uid_wxl",
        "chat_type": "dm",
        "run_id": "wxl-turn-1",
        "account": {"newnuvo": "wxl"},
    }
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "MAT01": mod.StockSnapshot("MAT01", Decimal("10"), Decimal("2")),  # available=8
            "MAT02": mod.StockSnapshot("MAT02", Decimal("0"), Decimal("4")),   # available=-4
        },
    )
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kw: {
            "raw_output": f"created f20261214001 for {kw['event_no']}" if kw["commit"] else "dry-run ok",
            "account_no": "f20261214001" if kw["commit"] else "",
        },
    )

    items = [
        {"item_no": "MAT01", "qty": 5},   # sufficient
        {"item_no": "MAT02", "qty": 10},  # short by 14
    ]

    # Default allow_shortage=False still blocks and advertises allow_shortage_supported=True
    with pytest.raises(mod.AdapterError) as exc_def:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": caller_wxl,
                "arguments": {"event_no": event_no, "warehouse": "01", "items": items, "commit": False},
            }
        )
    assert exc_def.value.code == "INSUFFICIENT_STOCK"
    assert exc_def.value.details["allow_shortage_supported"] is True
    assert exc_def.value.details["shortages"][0]["item_no"] == "MAT02"
    assert exc_def.value.details["shortages"][0]["shortage"] == "14"

    # Explicit allow_shortage=True succeeds dry-run and surfaces exact shortages
    dry = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": caller_wxl,
            "arguments": {
                "event_no": event_no,
                "warehouse": "01",
                "items": items,
                "allow_shortage": True,
                "commit": False,
            },
        }
    )
    assert dry["ok"] is True
    assert dry["allow_shortage"] is True
    assert dry["stock_check"] == "warning_only_allow_shortage"
    assert len(dry["shortages"]) == 1
    assert dry["shortages"][0]["item_no"] == "MAT02"
    assert dry["shortages"][0]["shortage"] == "14"
    assert "含欠料项" in dry["status_hint"]
    token = dry["preview_token"]
    assert token.startswith("pstock.")

    # Token is bound to allow_shortage: flipping allow_shortage to False at commit fails
    with pytest.raises(mod.AdapterError) as exc_swap:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(caller_wxl, "wxl-turn-2"),
                "arguments": {
                    "event_no": event_no,
                    "warehouse": "01",
                    "items": items,
                    "allow_shortage": False,
                    "commit": True,
                    "preview_token": token,
                    "note": "尝试篡改allow_shortage标记",
                },
            }
        )
    assert exc_swap.value.code == "PREVIEW_MISMATCH"

    # Commit with matching allow_shortage=True succeeds once and keeps shortage warning
    commit = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": _caller_turn(caller_wxl, "wxl-turn-2"),
            "arguments": {
                "event_no": event_no,
                "warehouse": "01",
                "items": items,
                "allow_shortage": True,
                "commit": True,
                "preview_token": token,
                "note": "王晓连确认带欠料项先打完整新单草稿",
            },
        }
    )
    assert commit["ok"] is True
    assert commit["account_no"] == "f20261214001"
    assert commit["allow_shortage"] is True
    assert commit["stock_check"] == "warning_only_allow_shortage"
    assert len(commit["shortages"]) == 1
    assert "业务审批负责人" in commit["status_hint"]
    assert "含欠料项" in commit["status_hint"]


@pytest.mark.parametrize("disallowed_event", ["1002", "1003", "1005", "1013", "2001", "2005", "2007", "2009"])
def test_allow_shortage_rejected_for_non_picking_events(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, disallowed_event: str
) -> None:
    _setup_env(monkeypatch, tmp_path)
    with pytest.raises(mod.AdapterError) as exc:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": disallowed_event,
                    "warehouse": "10",
                    "items": [{"item_no": "ITEM01", "qty": 1}],
                    "allow_shortage": True,
                    "commit": False,
                },
            }
        )
    assert exc.value.code == "ALLOW_SHORTAGE_NOT_PERMITTED"


@pytest.mark.parametrize("bad_flag", ["true", 1, 0, None])
def test_allow_shortage_rejected_for_legacy_2001_and_non_bool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_flag: Any
) -> None:
    _setup_env(monkeypatch, tmp_path)
    with pytest.raises(mod.AdapterError) as exc_2001:
        mod.handle_request(
            {
                "action": "stock_out_2001",
                "caller": CALLER,
                "arguments": {
                    "items": [{"item_no": "ITEM01", "qty": 1}],
                    "allow_shortage": True,
                    "commit": False,
                },
            }
        )
    assert exc_2001.value.code == "ALLOW_SHORTAGE_NOT_PERMITTED"

    with pytest.raises(mod.AdapterError) as exc_type:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": "2002",
                    "warehouse": "01",
                    "items": [{"item_no": "ITEM01", "qty": 1}],
                    "allow_shortage": bad_flag,
                    "commit": False,
                },
            }
        )
    assert exc_type.value.code == "INVALID_ARG"


def test_allow_shortage_blocks_blank_check_toctou_escalation_and_ghost_sku(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    caller_wxl = {
        "principal": "WXL",
        "contact_id": "dws:uid_wxl",
        "chat_type": "dm",
        "run_id": "wxl-turn-1",
        "account": {"newnuvo": "wxl"},
    }
    captured_notes: list[str] = []

    def _fake_write(**kw: Any) -> dict[str, Any]:
        if kw["commit"]:
            captured_notes.append(kw["note"])
        return {
            "raw_output": f"created f20261214002 for {kw['event_no']}" if kw["commit"] else "dry-run ok",
            "account_no": "f20261214002" if kw["commit"] else "",
        }

    monkeypatch.setattr(mod, "run_stock_new", _fake_write)

    # 1. Blank-check prevention: dry-run with allow_shortage=True when stock is sufficient MUST fail
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {"MAT01": mod.StockSnapshot("MAT01", Decimal("20"), Decimal("0"))},
    )
    with pytest.raises(mod.AdapterError) as exc_blank:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": caller_wxl,
                "arguments": {
                    "event_no": "2002",
                    "warehouse": "01",
                    "items": [{"item_no": "MAT01", "qty": 5}],
                    "allow_shortage": True,
                    "commit": False,
                },
            }
        )
    assert exc_blank.value.code == "ALLOW_SHORTAGE_NOT_NEEDED"

    # 2. Privilege escalation (False -> True): normal dry-run token cannot be escalated to allow_shortage=True
    normal_dry = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": caller_wxl,
            "arguments": {
                "event_no": "2002",
                "warehouse": "01",
                "items": [{"item_no": "MAT01", "qty": 5}],
                "allow_shortage": False,
                "commit": False,
            },
        }
    )
    # Even if stock becomes short before commit, escalating token to allow_shortage=True fails PREVIEW_MISMATCH
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {"MAT01": mod.StockSnapshot("MAT01", Decimal("1"), Decimal("0"))},
    )
    with pytest.raises(mod.AdapterError) as exc_esc:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(caller_wxl, "wxl-turn-2"),
                "arguments": {
                    "event_no": "2002",
                    "warehouse": "01",
                    "items": [{"item_no": "MAT01", "qty": 5}],
                    "allow_shortage": True,
                    "commit": True,
                    "preview_token": normal_dry["preview_token"],
                    "note": "尝试提权跳过库存检查",
                },
            }
        )
    assert exc_esc.value.code == "PREVIEW_MISMATCH"

    # 3. TOCTOU on normal flow: normal dry-run token committed with allow_shortage=False when stock dropped -> INSUFFICIENT_STOCK
    with pytest.raises(mod.AdapterError) as exc_toctou_norm:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(caller_wxl, "wxl-turn-2"),
                "arguments": {
                    "event_no": "2002",
                    "warehouse": "01",
                    "items": [{"item_no": "MAT01", "qty": 5}],
                    "allow_shortage": False,
                    "commit": True,
                    "preview_token": normal_dry["preview_token"],
                    "note": "正常确认提交",
                },
            }
        )
    assert exc_toctou_norm.value.code == "INSUFFICIENT_STOCK"

    # 4. TOCTOU shortage drift: dry-run saw shortage=4, commit sees shortage=5 -> PREVIEW_MISMATCH
    short_dry = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": caller_wxl,
            "arguments": {
                "event_no": "2002",
                "warehouse": "01",
                "items": [{"item_no": "MAT01", "qty": 5}],
                "allow_shortage": True,
                "commit": False,
            },
        }
    )
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {"MAT01": mod.StockSnapshot("MAT01", Decimal("0"), Decimal("0"))},
    )
    with pytest.raises(mod.AdapterError) as exc_drift:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(caller_wxl, "wxl-turn-2"),
                "arguments": {
                    "event_no": "2002",
                    "warehouse": "01",
                    "items": [{"item_no": "MAT01", "qty": 5}],
                    "allow_shortage": True,
                    "commit": True,
                    "preview_token": short_dry["preview_token"],
                    "note": "用户确认提交",
                },
            }
        )
    assert exc_drift.value.code == "PREVIEW_MISMATCH"

    # When shortage matches snapshot, commit succeeds and auto-tags ERP note with [含欠料]
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {"MAT01": mod.StockSnapshot("MAT01", Decimal("1"), Decimal("0"))},
    )
    ok_commit = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": _caller_turn(caller_wxl, "wxl-turn-2"),
            "arguments": {
                "event_no": "2002",
                "warehouse": "01",
                "items": [{"item_no": "MAT01", "qty": 5}],
                "allow_shortage": True,
                "commit": True,
                "preview_token": short_dry["preview_token"],
                "note": "王晓连确认落单",
            },
        }
    )
    assert ok_commit["ok"] is True
    assert captured_notes[-1].endswith("[含欠料]")

    # 5. Ghost SKU still fails loud with ITEM_NOT_FOUND even when allow_shortage=True
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: mod.parse_stock_query_output("NUVO_STK~MAT01~1~0~END\n", items),
    )
    with pytest.raises(mod.AdapterError) as exc_ghost:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": caller_wxl,
                "arguments": {
                    "event_no": "2002",
                    "warehouse": "01",
                    "items": [{"item_no": "GHOST999", "qty": 5}],
                    "allow_shortage": True,
                    "commit": False,
                },
            }
        )
    assert exc_ghost.value.code == "ITEM_NOT_FOUND"






def _dup_doc(doc_id: str, *, days_ago: int = 0, kd_man: str = "王晓连", status: str = "新单",
             dj_no: str = "", lines: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    import datetime

    return {
        "doc_id": doc_id,
        "date": (datetime.date.today() - datetime.timedelta(days=days_ago)).isoformat(),
        "kd_man": kd_man,
        "status": status,
        "dj_no": dj_no,
        "lines": [(item, Decimal(qty)) for item, qty in (lines or [])],
    }


def test_duplicate_outbound_draft_is_blocked_across_accounts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {i: mod.StockSnapshot(i, Decimal("9999"), Decimal("0")) for i in items},
    )
    called_write = False

    def _boom(**_kwargs: Any) -> dict[str, Any]:
        nonlocal called_write
        called_write = True
        return {"account_no": "f999999999", "raw_output": ""}

    monkeypatch.setattr(mod, "run_stock_new", _boom)
    monkeypatch.setattr(
        mod,
        "query_recent_docs",
        lambda *a, **k: {"f202605791": _dup_doc("f202605791", lines=[("ITEM01", "1368"), ("ITEM02", "1368")])},
    )

    with pytest.raises(mod.AdapterError) as exc:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": "2002",
                    "warehouse": "01",
                    "items": [{"item_no": "ITEM01", "qty": 1368}, {"item_no": "ITEM02", "qty": 1368}],
                    "commit": False,
                },
            }
        )
    assert exc.value.code == "DUPLICATE_STOCK_DOC"
    assert exc.value.details["existing_docs"][0]["doc_id"] == "f202605791"
    assert "业务审批负责人" in exc.value.details["next_action"]
    assert called_write is False


def test_duplicate_guard_ignores_older_or_resized_drafts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {i: mod.StockSnapshot(i, Decimal("9999"), Decimal("0")) for i in items},
    )
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kw: {"account_no": "f999999999", "raw_output": "f999999999"},
    )
    lines = [("ITEM01", "1368"), ("ITEM02", "1368")]
    for docs in (
        {"old": _dup_doc("old", days_ago=18, lines=lines)},
        {"old": _dup_doc("old", days_ago=3, lines=lines)},
    ):
        monkeypatch.setattr(mod, "query_recent_docs", lambda *a, _docs=docs, **k: _docs)
        res = mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": "2002",
                    "warehouse": "01",
                    "items": [{"item_no": "ITEM01", "qty": 1368}, {"item_no": "ITEM02", "qty": 1368}],
                    "commit": False,
                },
            }
        )
        assert res["duplicate_check"] == "clear"
    # same day but different quantity is a different draft
    monkeypatch.setattr(mod, "query_recent_docs", lambda *a, **k: {"d": _dup_doc("d", lines=lines)})
    res = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": CALLER,
            "arguments": {
                "event_no": "2002",
                "warehouse": "01",
                "items": [{"item_no": "ITEM01", "qty": 1000}, {"item_no": "ITEM02", "qty": 1368}],
                "commit": False,
            },
        }
    )
    assert res["duplicate_check"] == "clear"


def test_duplicate_guard_fails_closed_and_skips_inbound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {i: mod.StockSnapshot(i, Decimal("9999"), Decimal("0")) for i in items},
    )
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kw: {"account_no": "s999999999", "raw_output": "s999999999"},
    )

    def _err(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise mod.AdapterError("ERP_QUERY_ERROR", "ledger busy")

    monkeypatch.setattr(mod, "query_recent_docs", _err)
    with pytest.raises(mod.AdapterError) as exc_dup_err:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": "2005",
                    "warehouse": "01",
                    "items": [{"item_no": "ITEM01", "qty": 2}],
                    "commit": False,
                },
            }
        )
    assert exc_dup_err.value.code == "ERP_QUERY_ERROR"

    # Truncated duplicate-check output also fails closed
    with pytest.raises(mod.AdapterError) as exc_trunc:
        mod.parse_recent_doc_rows("...[truncated]\n")
    assert exc_trunc.value.code == "ERP_QUERY_INCOMPLETE"

    def _never(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AssertionError("inbound receipts must not run the repeat-draft check")

    monkeypatch.setattr(mod, "query_recent_docs", _never)
    res = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": CALLER,
            "arguments": {
                "event_no": "1005",
                "warehouse": "10",
                "items": [{"item_no": "ITEM01", "qty": 2}],
                "commit": False,
            },
        }
    )
    assert res["duplicate_check"] == "not_checked"


def test_insufficient_stock_uses_configurable_approver_label_without_hardcoded_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.delenv("NUVO_STOCK_APPROVER_LABEL", raising=False)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {i: mod.StockSnapshot(i, Decimal("1"), Decimal("0")) for i in items},
    )
    for event_no in ("2005", "2002"):
        with pytest.raises(mod.AdapterError) as exc:
            mod.handle_request(
                {
                    "action": "stock_draft",
                    "caller": CALLER,
                    "arguments": {
                        "event_no": event_no,
                        "warehouse": "01",
                        "items": [{"item_no": "ITEM01", "qty": 9}],
                        "commit": False,
                    },
                }
            )
        assert exc.value.code == "INSUFFICIENT_STOCK"
        assert "业务审批负责人" in exc.value.details["next_action"]

    monkeypatch.setenv("NUVO_STOCK_APPROVER_LABEL", "仓储主管")
    with pytest.raises(mod.AdapterError) as exc_custom:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": "2005",
                    "warehouse": "01",
                    "items": [{"item_no": "ITEM01", "qty": 9}],
                    "commit": False,
                },
            }
        )
    assert "仓储主管" in exc_custom.value.details["next_action"]
    src = Path(mod.__file__).read_text(encoding="utf-8")
    assert "姚虎" not in src


def test_stock_draft_dm_only_same_turn_and_delimiter_cp936_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {i: mod.StockSnapshot(i, Decimal("100"), Decimal("0")) for i in items},
    )
    monkeypatch.setattr(
        mod,
        "run_stock_new",
        lambda **kw: {"account_no": "s2026000010" if kw["commit"] else "", "raw_output": "[dry-run]"},
    )
    dry = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": CALLER,
            "arguments": {"event_no": "1005", "warehouse": "10", "items": [{"item_no": "ITEM01", "qty": 2}], "commit": False},
        }
    )

    # Same-turn commit rejected before touching ERP
    with pytest.raises(mod.AdapterError) as exc_same:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": CALLER,
                "arguments": {
                    "event_no": "1005",
                    "warehouse": "10",
                    "items": [{"item_no": "ITEM01", "qty": 2}],
                    "commit": True,
                    "preview_token": dry["preview_token"],
                    "note": "同回合试图直接提交",
                },
            }
        )
    assert exc_same.value.code == "SAME_TURN_COMMIT_FORBIDDEN"

    # Group/synthetic commit rejected before touching ERP
    for bad_caller in (
        {**CALLER, "chat_type": "group", "run_id": "turn-2"},
        {**CALLER, "synthetic": True, "run_id": "turn-2"},
    ):
        with pytest.raises(mod.AdapterError) as exc_dm:
            mod.handle_request(
                {
                    "action": "stock_draft",
                    "caller": bad_caller,
                    "arguments": {
                        "event_no": "1005",
                        "warehouse": "10",
                        "items": [{"item_no": "ITEM01", "qty": 2}],
                        "commit": True,
                        "preview_token": dry["preview_token"],
                        "note": "群聊或合成尝试提交",
                    },
                }
            )
        assert exc_dm.value.code == "DM_ONLY"

    # Comma, semicolon, and non-CP936 emoji rejected
    for bad_val in ("A,B", "A;B", "A~B", "A--B"):
        with pytest.raises(mod.AdapterError):
            mod._validate_optional_text("dj_no", bad_val)
    with pytest.raises(mod.AdapterError) as exc_enc:
        mod._validate_optional_text("by_man", "测试✅")
    assert exc_enc.value.code == "INVALID_ENCODING"

    # None in account dict rejected strictly (no None -> "None")
    with pytest.raises(mod.AdapterError) as exc_none:
        mod.resolve_erp_bh({"principal": "dws:u1", "account": {"newnuvo": None}}, "newnuvo")
    assert exc_none.value.code == "UNBOUND_ERP_ACCOUNT"


def test_check_stock_skips_ensure_session_while_writes_keep_guardrail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    erp_dir = tmp_path / "erp-root"
    erp_dir.mkdir(parents=True, exist_ok=True)
    (erp_dir / "erp.ps1").write_text("# stub", encoding="utf-8")

    mll_caller = {
        "principal": "MALL",
        "contact_id": "dws:021928301638672783",
        "chat_type": "dm",
        "account": {"newnuvo": "mll"},
    }

    def _reject_mll(bh: str, db: str) -> Path:
        raise mod.AdapterError(
            "ERP_SESSION_ERROR",
            f"Failed to ensure ERP session for {bh}@{db}: [reject] refusing to log in as protected operator {bh}",
        )

    ps_calls: list[list[str]] = []

    def _fake_ps(_script: Path, args: list[str], **_kwargs) -> tuple[int, str, str]:
        ps_calls.append(list(args))
        return 0, "NUVO_STK~ITEM01~12~2~END\n", ""

    monkeypatch.setattr(mod, "ensure_session", _reject_mll)
    monkeypatch.setattr(mod, "run_powershell", _fake_ps)

    res = mod.handle_request(
        {
            "action": "check_stock",
            "caller": mll_caller,
            "arguments": {"warehouse": "10", "items": ["ITEM01"]},
        }
    )
    assert res["ok"] is True
    assert res["operator"] == "mll"
    assert res["items"] == [{"item_no": "ITEM01", "stock_now": "12", "pending_out": "2", "available": "10"}]
    assert len(ps_calls) == 1
    assert ps_calls[0][:1] == ["query"]
    assert "-SessionFile" not in ps_calls[0]

    for write_action, extra_args in (
        ("stock_out_2001", {"warehouse": "10", "items": [{"item_no": "ITEM01", "qty": 1}], "commit": False}),
        (
            "stock_draft",
            {"event_no": "2005", "warehouse": "01", "items": [{"item_no": "ITEM01", "qty": 1}], "commit": False},
        ),
    ):
        with pytest.raises(mod.AdapterError) as exc:
            mod.handle_request({"action": write_action, "caller": mll_caller, "arguments": extra_args})
        assert exc.value.code == "ERP_SESSION_ERROR"
        assert "protected operator mll" in exc.value.message


def test_stock_draft_2013_client_no_forwarded_and_tamper_protected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "ensure_session", lambda bh, db: tmp_path / f"{bh}.json")
    monkeypatch.setattr(mod, "query_recent_docs", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        mod,
        "query_stock",
        lambda sf, db, wh, items: {
            "N712WALPED2AQ": mod.StockSnapshot("N712WALPED2AQ", Decimal("234"), Decimal("0")),
        },
    )
    captured: list[dict[str, Any]] = []

    def _fake_write(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {"account_no": "f202605999" if kwargs["commit"] else "", "raw_output": "OK f202605999"}

    monkeypatch.setattr(mod, "run_stock_new", _fake_write)

    spec_props = mod.describe_tools()["tools"][2]["inputSchema"]["properties"]
    assert "client_no" in spec_props

    base_args = {
        "database": "newnuvo",
        "event_no": "2013",
        "warehouse": "01",
        "client_no": "20093",
        "items": [{"item_no": "N712WALPED2AQ", "qty": 108, "plan_xh": "973229"}],
    }
    dry = mod.handle_request(
        {"action": "stock_draft", "caller": _caller_turn(CALLER, "turn-1"), "arguments": {**base_args, "commit": False}},
        now_ts=1_700_000_000,
    )
    assert dry["ok"] is True
    assert dry["client_no"] == "20093"
    assert dry["dept_no"] == ""
    assert captured[-1]["client_no"] == "20093"
    assert captured[-1]["dept_no"] == ""

    token = dry["preview_token"]
    with pytest.raises(mod.AdapterError) as exc_tamper:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(CALLER, "turn-2"),
                "arguments": {
                    **base_args,
                    "client_no": "00300",
                    "commit": True,
                    "preview_token": token,
                    "note": "tamper test",
                },
            },
            now_ts=1_700_000_010,
        )
    assert exc_tamper.value.code == "PREVIEW_MISMATCH"

    with pytest.raises(mod.AdapterError) as exc_drop:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(CALLER, "turn-2"),
                "arguments": {
                    **{k: v for k, v in base_args.items() if k != "client_no"},
                    "commit": True,
                    "preview_token": token,
                    "note": "drop client_no test",
                },
            },
            now_ts=1_700_000_010,
        )
    assert exc_drop.value.code == "PREVIEW_MISMATCH"

    committed = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": _caller_turn(CALLER, "turn-2"),
            "arguments": {
                **base_args,
                "commit": True,
                "preview_token": token,
                "note": "王晓连确认 K车间 20093",
            },
        },
        now_ts=1_700_000_010,
    )
    assert committed["ok"] is True
    assert committed["mode"] == "commit"
    assert committed["client_no"] == "20093"
    assert captured[-1]["client_no"] == "20093"

    # Reverse tamper: dry-run without client_no cannot commit with client_no; empty/whitespace matches
    no_client_args = {k: v for k, v in base_args.items() if k != "client_no"}
    dry_empty = mod.handle_request(
        {"action": "stock_draft", "caller": _caller_turn(CALLER, "turn-3"), "arguments": {**no_client_args, "commit": False}},
        now_ts=1_700_000_020,
    )
    with pytest.raises(mod.AdapterError) as exc_add:
        mod.handle_request(
            {
                "action": "stock_draft",
                "caller": _caller_turn(CALLER, "turn-4"),
                "arguments": {**base_args, "commit": True, "preview_token": dry_empty["preview_token"], "note": "add client_no"},
            },
            now_ts=1_700_000_030,
        )
    assert exc_add.value.code == "PREVIEW_MISMATCH"
    commit_ws = mod.handle_request(
        {
            "action": "stock_draft",
            "caller": _caller_turn(CALLER, "turn-4"),
            "arguments": {**no_client_args, "client_no": "   ", "commit": True, "preview_token": dry_empty["preview_token"], "note": "blank equiv"},
        },
        now_ts=1_700_000_030,
    )
    assert commit_ws["ok"] is True and commit_ws["client_no"] == ""

    # Invalid client_no types/values rejected
    for bad in (20093, True, ["20093"], "-bad", "20093;DROP", "A" * 21):
        with pytest.raises(mod.AdapterError) as exc_bad:
            mod.handle_request(
                {"action": "stock_draft", "caller": _caller_turn(CALLER, "turn-5"), "arguments": {**no_client_args, "client_no": bad, "commit": False}},
                now_ts=1_700_000_040,
            )
        assert exc_bad.value.code == "INVALID_ARG", f"expected INVALID_ARG for {bad!r}"


def test_run_stock_new_forwards_client_no_into_tx_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_env(monkeypatch, tmp_path)
    erp_dir = tmp_path / "sksoft-erp"
    erp_dir.mkdir(exist_ok=True)
    (erp_dir / "erp.ps1").write_text("# stub\n", encoding="utf-8")
    monkeypatch.setenv("NUVO_ERP_ROOT", str(erp_dir))
    seen_sql: list[str] = []

    def _fake_ps(_ps1: Path, ps_args: list[str]) -> tuple[int, str, str]:
        plan_path = Path(ps_args[ps_args.index("-PlanFile") + 1])
        payload = json.loads(plan_path.read_text(encoding="utf-8"))
        seen_sql.extend(payload["stmts"])
        return 0, "[dry-run] rolled back\n", ""

    monkeypatch.setattr(mod, "run_powershell", _fake_ps)
    mod.run_stock_new(
        event_no="2013",
        session_file=tmp_path / "wxl.json",
        database="newnuvo",
        warehouse="01",
        dept_no="",
        client_no="20093",
        items_arg="N712WALPED2AQ:108:973229",
        dj_no="",
        by_man="",
        commit=False,
        note="",
    )
    joined = "\n".join(seen_sql)
    assert "cg_supply_info WHERE client_no='20093'" in joined
    assert ", client_no)" in joined
