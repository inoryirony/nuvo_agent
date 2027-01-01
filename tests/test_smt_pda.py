import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from services.erp_platform.integration.smt_store import SmtStore


def _load_smt_pda_server() -> Any:
    srv_path = Path(__file__).resolve().parents[1] / "services" / "erp_platform" / "tools" / "smt-pda" / "server.py"
    spec = importlib.util.spec_from_file_location("smt_pda_server", srv_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_pda_server = _load_smt_pda_server()
SmtPdaApp = _pda_server.SmtPdaApp
make_handler = _pda_server.make_handler
parse_barcode_tokens = _pda_server.parse_barcode_tokens


@pytest.fixture(autouse=True)
def _isolate_smt_pda_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any test in this module from touching live DingTalk configs or smt-write-log.jsonl."""
    from services.erp_platform.integration.sksoft import smt_ops as _smt_ops

    erp_state = tmp_path / "erp-state"
    erp_state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_smt_ops, "STATE_DIR", str(erp_state))
    monkeypatch.setattr(_smt_ops, "WRITE_LOG_PATH", str(erp_state / "smt-write-log.jsonl"))

    no_targets = str(erp_state / "iqc-notify-targets.json")
    no_env = str(tmp_path / "pilot-env.json")
    monkeypatch.setattr(_pda_server, "DEFAULT_NOTIFY_TARGETS_FILE", no_targets)
    monkeypatch.setattr(_pda_server, "DEFAULT_PILOT_ENV_FILE", no_env)

    orig_init = _pda_server.DingTalkIqcNotifier.__init__

    def _isolated_init(
        self: Any,
        targets_file: str | None = None,
        pilot_env_file: str | None = None,
        timeout_s: float = 8.0,
    ) -> None:
        orig_init(
            self,
            targets_file=no_targets if targets_file is None else targets_file,
            pilot_env_file=no_env if pilot_env_file is None else pilot_env_file,
            timeout_s=timeout_s,
        )

    monkeypatch.setattr(_pda_server.DingTalkIqcNotifier, "__init__", _isolated_init)


class StubOps:
    def ping(self):
        return {"ok": True, "ms": 2}

    def list_smt_operators(self):
        return [{"yhbh": "wly", "yhmc": "吴丽英", "perms": {"010718": True, "011001": True}}]

    def lookup_item_by_code(self, code):
        if code == "N1S2FR10700BQ":
            return [{"item_no": "N1S2FR10700BQ", "item_name": "贴片二极管", "item_spec": "FR107", "unit": "PCS", "location": "1-55-A1-1-05", "match_source": "item_no"}]
        return []

    def list_open_smt_pos(self, item_no="", keyword="", limit=50):
        row = {
            "stock_no": "2026003198", "stock_xh": 1, "item_no": "N1S2FR10700BQ", "item_name": "贴片二极管",
            "item_spec": "FR107", "client_no": "001", "supplier_name": "云汉芯城",
            "po_qty": 3000.0, "delivered_amount": 0.0, "remaining_qty": 3000.0,
            "delivery_date": "2026-12-12", "location": "1-55-A1-1-05",
        }
        return [row] if (not item_no or item_no == row["item_no"]) else []

    def accept_new(self, **kw):
        return {"ok": True, "mode": "dry_run", "accept_no": "2026005260", "record": 1, "item_no": "N1S2FR10700BQ", "item_name": "贴片二极管", "supplier_name": "云汉芯城", "remaining_after": 0.0, "operator_name": "吴丽英"}

    def accept_qc_pass(self, **kw):
        self.last_qc_call = dict(kw)
        return {
            "ok": True,
            "mode": "commit" if kw.get("commit") else "dry_run",
            "accept_no": kw["accept_no"],
            "record": kw["record"],
            "item_no": "N1S2FR10700BQ",
            "target_status": "可入库" if kw["result"] == "pass" else "检验",
            "check_result": "y" if kw["result"] == "pass" else "n",
        }

    def accept_to_1001(self, accept_no, records, location_map, operator_bh, dj_no="", **kw):
        rec = list(records)[0]
        return {
            "ok": True,
            "mode": "dry_run",
            "rkd_id": "s202605901",
            "plan_no": accept_no,
            "plan_xh": rec,
            "location": location_map[rec],
            "dj_no": dj_no,
        }

    def list_smt_queue(self, days=14, limit=200):
        return []

    def list_unaudited_1001_smt(self, days=14, limit=100):
        return []

    def list_smt_pick_slips(self, days=14, limit=50):
        return [{"slip_id": "f202605723", "event_name": "生产领料出库", "dept_no": "SMT", "smt_line_count": 2, "status": "新单"}]

    def get_pick_slip_by_location(self, slip_id):
        return {"master": {"id": slip_id, "dept_name": "SMT"}, "lines": [{"location": "1-06-2-3-10", "item_no": "N1S2FR10700BQ", "item_name": "贴片二极管", "item_spec": "FR107", "amount": 240.0, "stock_now": 6000.0}]}


class TestSmtPda(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.store = SmtStore(os.path.join(self.td.name, "pda.sqlite3"))
        self.stub_ops = StubOps()
        self.notify_calls = []

        class _StubNotifier:
            def __init__(_self, sink):
                _self.sink = sink
            def load_targets(_self):
                return {
                    "enabled": True,
                    "notify_on_dry_run": True,
                    "recipients": [
                        {"dept": "仓库", "name": "赵利燕", "userId": "u1"},
                        {"dept": "采购部", "name": "柯尚水", "userId": "u2"},
                    ],
                }
            def notify_reject(_self, info):
                _self.sink.append(info)
                return {"sent": True, "recipient_count": 2, "recipient_names": ["赵利燕", "柯尚水"]}

        self.notifier = _StubNotifier(self.notify_calls)
        self.app = SmtPdaApp(ops=self.stub_ops, store=self.store, commit=False, notifier=self.notifier)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.srv.server_address[1]
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.td.cleanup()

    def _req(self, path, data=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(url, data=json.dumps(data).encode("utf-8") if data is not None else None, headers={"Content-Type": "application/json"} if data is not None else {})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def test_barcode_token_parsers(self):
        h1 = parse_barcode_tokens("P:GRM188R71H104K;Q:4000;D:2612")
        self.assertEqual(h1["supplier_part"], "GRM188R71H104K")
        self.assertEqual(h1["qty"], 4000.0)
        h2 = parse_barcode_tokens('{"pc":"C12345","qty":3000,"lot":"L9"}')
        self.assertEqual(h2["supplier_part"], "C12345")
        self.assertEqual(h2["qty"], 3000.0)
        h3 = parse_barcode_tokens("N1S2FR10700BQ|2500|DC2612")
        self.assertEqual(h3["supplier_part"], "N1S2FR10700BQ")
        self.assertEqual(h3["qty"], 2500.0)

    def test_scan_to_learn_receive_idempotency_and_exceptions(self):
        # 1. HTML loads
        st, html = self._req("/")
        self.assertEqual(st, 200)
        self.assertIn("罗孚 SMT 扫码", html)

        # 2. Unknown supplier barcode -> returns recent_open_pos
        st, raw = self._req("/api/scan/parse", {"code": "P:ICKEY-FR107-X;Q:3000"})
        d = json.loads(raw)
        self.assertEqual(d["status"], "unknown")
        self.assertEqual(len(d["recent_open_pos"]), 1)

        # 3. Learn barcode -> 2nd scan immediately matches!
        self._req("/api/barcode/learn", {
            "raw_code": "P:ICKEY-FR107-X;Q:3000", "item_no": "N1S2FR10700BQ",
            "item_name": "贴片二极管", "supplier_part_no": "ICKEY-FR107-X",
            "default_qty": 3000, "operator_bh": "wly",
        })
        st, raw2 = self._req("/api/scan/parse", {"code": "P:ICKEY-FR107-X;Q:3000"})
        d2 = json.loads(raw2)
        self.assertEqual(d2["status"], "matched")
        self.assertEqual(d2["matched_source"], "barcode_map")
        self.assertEqual(d2["default_qty"], 3000.0)

        # 4. Offline flush idempotency via client_tx_id
        tx_item = {"client_tx_id": "offline-tx-001", "action": "receive", "payload": {"operator_bh": "wly", "stock_no": "2026003198", "stock_xh": 1, "qty": 3000, "delivery_no": "2111999"}}
        r1 = json.loads(self._req("/api/offline/flush", {"items": [tx_item]})[1])
        self.assertTrue(r1["results"][0]["result"]["ok"])
        r2 = json.loads(self._req("/api/offline/flush", {"items": [tx_item]})[1])
        self.assertTrue(r2["results"][0]["result"].get("idempotent_replay"))

        # 5. Exception + CSV export
        ex_res = json.loads(self._req("/api/exceptions", {"ex_type": "no_po", "item_no": "XYZ", "detail": "无单送货", "operator_bh": "wly"})[1])
        ex_id = ex_res["exception"]["id"]
        self._req(f"/api/exceptions/{ex_id}/resolve", {"resolved_by": "kss", "resolve_note": "已补PO"})
        st_csv, csv_txt = self._req("/api/exceptions/export.csv")
        self.assertEqual(st_csv, 200)
        self.assertIn("无单到货", csv_txt)
        self.assertIn("已补PO", csv_txt)


    def test_iqc_page_and_two_pda_pass_reject_and_notify(self):
        # 1. Dedicated /iqc page serves HTML without print controls
        st, html = self._req("/iqc")
        self.assertEqual(st, 200)
        self.assertIn("罗孚 IQC 扫码检验", html)
        self.assertIn("汪燕玲", html)
        self.assertIn("沈曙光", html)
        self.assertNotIn("printLabel", html)
        self.assertNotIn("打印标签", html)

        # 2. /api/iqc/meta exposes fixed inspectors + notify summary
        meta = json.loads(self._req("/api/iqc/meta")[1])
        self.assertTrue(meta["ok"])
        self.assertEqual([x["name"] for x in meta["inspectors"]], ["汪燕玲", "沈曙光"])
        self.assertTrue(meta["reject_notify"]["enabled"])

        # 3. Warehouse receives item #1 (pass flow) -> Quality scans Godex QR -> Pass -> Warehouse putaway
        recv1 = json.loads(self._req("/api/receive", {
            "client_tx_id": "wh-recv-1",
            "operator_bh": "wly",
            "stock_no": "2026003198",
            "stock_xh": 1,
            "qty": 3000,
            "delivery_no": "DN-PASS-01",
            "location": "1-55-A1-1-05",
        })[1])
        self.assertTrue(recv1["ok"])
        drill_acc1 = recv1["result"]["drill_accept_no"]
        self.assertTrue(drill_acc1.startswith("DRILL-"))

        scan1 = json.loads(self._req("/api/iqc/scan", {"code": "PN:N1S2FR10700BQ;LOT:DN-PASS-01;QTY:3000"})[1])
        self.assertTrue(scan1["ok"])
        self.assertEqual(scan1["matched_item"]["item_no"], "N1S2FR10700BQ")
        self.assertEqual(len(scan1["pending_matches"]), 1)
        self.assertEqual(scan1["pending_matches"][0]["accept_no"], drill_acc1)

        dec_pass = json.loads(self._req("/api/iqc/decide", {
            "client_tx_id": "iqc-pass-1",
            "inspector": "汪燕玲",
            "result": "pass",
            "accept_no": drill_acc1,
            "record": 1,
            "item_no": "N1S2FR10700BQ",
            "item_name": "贴片二极管",
            "delivery_no": "DN-PASS-01",
            "qty": 3000,
            "location": "1-55-A1-1-05",
        })[1])
        self.assertTrue(dec_pass["ok"])
        self.assertIsNone(dec_pass["result"]["dingtalk_notify"])
        self.assertEqual(len(self.notify_calls), 0)

        # Idempotent replay
        dec_pass_replay = json.loads(self._req("/api/iqc/decide", {
            "client_tx_id": "iqc-pass-1",
            "inspector": "汪燕玲",
            "result": "pass",
            "accept_no": drill_acc1,
            "record": 1,
            "item_no": "N1S2FR10700BQ",
        })[1])
        self.assertTrue(dec_pass_replay.get("idempotent_replay"))

        q_after_pass = json.loads(self._req("/api/queue")[1])
        self.assertEqual(len(q_after_pass["pending_iqc"]), 0)
        self.assertEqual(len(q_after_pass["ready_putaway"]), 1)
        self.assertEqual(q_after_pass["ready_putaway"][0]["check_man"], "汪燕玲")

        # Warehouse putaway completes the drill item
        put_res = json.loads(self._req("/api/putaway", {
            "client_tx_id": "wh-put-1",
            "operator_bh": "wly",
            "accept_no": drill_acc1,
            "record": 1,
            "location": "1-55-A1-1-05",
            "qty": 3000,
        })[1])
        self.assertTrue(put_res["ok"])
        q_after_put = json.loads(self._req("/api/queue")[1])
        self.assertEqual(len(q_after_put["ready_putaway"]), 0)

        # 4. Reject flow -> pushed to Warehouse qc_rejected + open qc_reject exception + DingTalk notify
        recv2 = json.loads(self._req("/api/receive", {
            "client_tx_id": "wh-recv-2",
            "operator_bh": "wly",
            "stock_no": "2026003198",
            "stock_xh": 1,
            "qty": 1500,
            "delivery_no": "DN-REJ-02",
        })[1])
        drill_acc2 = recv2["result"]["drill_accept_no"]

        dec_rej = json.loads(self._req("/api/iqc/decide", {
            "client_tx_id": "iqc-rej-1",
            "inspector": "沈曙光",
            "result": "reject",
            "accept_no": drill_acc2,
            "record": 1,
            "item_no": "N1S2FR10700BQ",
            "item_name": "贴片二极管",
            "supplier_name": "云汉芯城",
            "delivery_no": "DN-REJ-02",
            "qty": 1500,
            "note": "引脚氧化",
        })[1])
        self.assertTrue(dec_rej["ok"])
        self.assertTrue(dec_rej["result"]["dingtalk_notify"]["sent"])
        self.assertEqual(len(self.notify_calls), 1)
        self.assertEqual(self.notify_calls[0]["inspector"], "沈曙光")
        self.assertEqual(self.notify_calls[0]["note"], "引脚氧化")

        q_after_rej = json.loads(self._req("/api/queue")[1])
        self.assertEqual(len(q_after_rej["qc_rejected"]), 1)
        self.assertEqual(q_after_rej["qc_rejected"][0]["check_man"], "沈曙光")
        self.assertIn("回用/退货", q_after_rej["qc_rejected"][0]["check_info"])

        exs = json.loads(self._req("/api/exceptions?ex_type=qc_reject")[1])["rows"]
        self.assertEqual(len(exs), 1)
        self.assertIn("回用或退货", exs[0]["detail"])
        self.assertIn("引脚氧化", exs[0]["detail"])

        # 5. Unauthorized inspector rejected
        bad = self.app.iqc_decide({"inspector": "路人甲", "result": "pass", "item_no": "N1S2FR10700BQ"})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "invalid_inspector")

        # 6. Commit mode with opt-in erp_iqc_sync=True delegates directly to ops.accept_qc_pass
        commit_app = SmtPdaApp(ops=self.stub_ops, store=self.store, commit=True, notifier=self.notifier, erp_iqc_sync=True)
        c_res = commit_app.iqc_decide({
            "client_tx_id": "iqc-commit-1",
            "inspector": "沈曙光",
            "result": "pass",
            "accept_no": "2026005399",
            "record": 1,
            "item_no": "N1S2FR10700BQ",
            "qty": 2000,
        })
        self.assertTrue(c_res["ok"])
        self.assertEqual(self.stub_ops.last_qc_call["operator_bh"], "ssg")
        self.assertEqual(self.stub_ops.last_qc_call["check_man"], "沈曙光")
        self.assertEqual(self.stub_ops.last_qc_call["pass_qty"], 2000.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)


def test_ezpl_label_roundtrip():
    build_ezpl_label = _pda_server.build_ezpl_label
    parse_barcode = _pda_server.parse_barcode_tokens
    data, qr = build_ezpl_label(
        "N1S2BAS16LTAQ",
        item_name="贴片开关二极管",
        item_spec="BAS16 SOT-23",
        lot="20261214",
        qty=3000,
        location="1-55-B1-3-04",
        is_test=True,
        copies=99,
    )
    assert b"^Q50,3\r\n" in data
    assert b"^W70\r\n" in data
    assert b"^AT\r\n" in data
    assert b"^P5\r\n" in data  # clamped to max 5
    if sys.platform == "win32":
        assert b"Q4,14,96,38\r\n" in data
        assert b"Q4,114,64,40\r\n" in data
        assert b"Q4,158,64,40\r\n" in data
        assert b"Q4,290,64,40\r\n" in data
        assert len(data) > 19000  # includes Windows GDI monochrome bitmaps
    dt_bytes, _ = build_ezpl_label("N1S2BAS16LTAQ", thermal_mode="AD")
    assert b"^AD\r\n" in dt_bytes
    assert qr == "PN:N1S2BAS16LTAQ;LOT:20261214;QTY:3000"
    parsed = parse_barcode(qr)
    assert "N1S2BAS16LTAQ" in parsed["candidates"]
    assert parsed["lot"] == "20261214"
    assert parsed["qty"] == 3000.0

def test_ezpl_default_lot():
    build_ezpl_label = _pda_server.build_ezpl_label
    b, qr = build_ezpl_label("N1S2BAS16LTAQ", lot="", qty="3000")
    assert b and "PN:N1S2BAS16LTAQ;LOT:" in qr


def test_dingtalk_notifier_dynamic_buyer_routing():
    import tempfile
    from unittest.mock import patch

    DingTalkIqcNotifier = _pda_server.DingTalkIqcNotifier
    classify_material_group = _pda_server.classify_material_group

    cfg = {
        "enabled": True,
        "notify_on_dry_run": True,
        "recipients": [
            {"dept": "仓库", "name": "赵利燕", "userId": "u-zly"},
            {"dept": "仓库", "name": "吴丽英", "userId": "u-wly"},
            {"dept": "仓库", "name": "何建军", "userId": "u-hjj"},
            {"dept": "仓库", "name": "库管甲", "userId": "u-wh4"},
            {"dept": "仓库", "name": "库管乙", "userId": "u-wh5"},
            {"dept": "采购部", "name": "柯尚水", "userId": "u-kss"},
            {"dept": "质量部-IQC", "name": "汪燕玲", "userId": "u-wyl"},
            {"dept": "质量部-IQC", "name": "沈曙光", "userId": "u-ssg"},
            {"dept": "质量部", "name": "姚虎", "userId": "u-yh"},
            {"dept": "质量部", "name": "质检甲", "userId": "u-q4"},
            {"dept": "质量部", "name": "质检乙", "userId": "u-q5"},
            {"dept": "制造办", "name": "韩建波", "userId": "u-hjb"},
            {"dept": "数智办", "name": "张春风", "userId": "u-zcf"},
            {"dept": "总经理", "name": "马凌良", "userId": "u-mll"},
        ],
        "receive_recipients": [
            {"dept": "质量部-IQC", "name": "汪燕玲", "userId": "u-wyl"},
            {"dept": "质量部-IQC", "name": "沈曙光", "userId": "u-ssg"},
            {"dept": "质量部", "name": "姚虎", "userId": "u-yh"},
            {"dept": "仓库", "name": "赵利燕", "userId": "u-zly"},
            {"dept": "仓库", "name": "何建军", "userId": "u-hjj"},
            {"dept": "仓库", "name": "吴丽英", "userId": "u-wly"},
        ],
        "pass_recipients": {
            "board": [{"dept": "三工段", "name": "于小敏", "userId": "u-yxm"}],
            "assembly": [{"dept": "二工段", "name": "杨金武", "userId": "u-yjw"}],
        },
        "buyer_directory": {
            "柯尚水": {"dept": "采购部", "name": "柯尚水", "userId": "u-kss"},
            "杨建芳": {"dept": "采购部", "name": "杨建芳", "userId": "u-yjf"},
            "叶贵桃": {"dept": "采购部", "name": "叶贵桃", "userId": "u-ygt"},
            "翁杏娟": {"dept": "采购部", "name": "翁杏娟", "userId": "u-wxj"},
        },
    }
    sent_payloads = []

    class _FakeResp:
        def __init__(self, body_dict):
            self._raw = json.dumps(body_dict).encode("utf-8")
        def read(self):
            return self._raw
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=8.0):
        data = json.loads(req.data.decode("utf-8"))
        if "accessToken" in req.full_url:
            return _FakeResp({"accessToken": "tok-1", "expireIn": 7200})
        sent_payloads.append(data)
        return _FakeResp({"processQueryKey": "pqk-1", "invalidStaffIdList": []})

    with tempfile.TemporaryDirectory() as td:
        tf = os.path.join(td, "targets.json")
        ef = os.path.join(td, "env.json")
        Path(tf).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        Path(ef).write_text(json.dumps({"DWS_CLIENT_ID": "cid", "DWS_CLIENT_SECRET": "sec"}), encoding="utf-8")
        notifier = DingTalkIqcNotifier(targets_file=tf, pilot_env_file=ef)

        class _FakeOpener:
            def open(self, req, timeout=8.0):
                return _fake_urlopen(req, timeout=timeout)

        from adapters import _dingtalk as _dt

        _dt.clear_token_cache()
        with patch("urllib.request.build_opener", return_value=_FakeOpener()):
            # 1. Warehouse receive -> fixed 6 + responsible buyer 杨建芳 = 7
            r1 = notifier.notify_receive({
                "mode": "dry_run",
                "operator": "吴丽英",
                "accept_no": "DRILL-1",
                "record": 1,
                "stock_no": "2026003198",
                "stock_xh": 1,
                "buyer": "杨建芳",
                "item_no": "N1S2FR10700BQ",
                "qty": 3000,
            })
            assert r1["sent"] is True
            assert r1["buyer"] == "杨建芳" and r1["buyer_matched"] is True
            assert r1["recipient_names"] == ["汪燕玲", "沈曙光", "姚虎", "赵利燕", "何建军", "吴丽英", "杨建芳"]
            assert len(set(sent_payloads[-1]["userIds"])) == 7

            # 2. IQC reject with buyer 叶贵桃 -> fixed 14 (incl. 韩建波 & 柯尚水) + 叶贵桃 = 15 (no other buyers)
            r2 = notifier.notify_reject({
                "mode": "dry_run",
                "inspector": "沈曙光",
                "accept_no": "DRILL-2",
                "record": 1,
                "stock_no": "2026003199",
                "buyer": "叶贵桃",
                "item_no": "N1S2FR10700BQ",
                "qty": 1500,
                "note": "氧化",
            })
            assert r2["sent"] is True
            assert r2["recipient_count"] == 15
            assert "韩建波" in r2["recipient_names"]
            assert "柯尚水" in r2["recipient_names"]
            assert "叶贵桃" in r2["recipient_names"]
            assert "杨建芳" not in r2["recipient_names"]
            assert "翁杏娟" not in r2["recipient_names"]

            # 3. IQC reject when buyer is 柯尚水 (already in fixed 14) -> deduplicated to 14
            r3 = notifier.notify_reject({
                "mode": "dry_run",
                "inspector": "汪燕玲",
                "accept_no": "DRILL-3",
                "record": 1,
                "buyer": "柯尚水",
                "item_no": "N1S2FR10700BQ",
                "qty": 500,
                "note": "破损",
            })
            assert r3["sent"] is True
            assert r3["buyer_matched"] is True
            assert r3["recipient_count"] == 14
            assert r3["recipient_names"].count("柯尚水") == 1

            # 4. Unknown buyer -> graceful fallback to fixed 14
            r4 = notifier.notify_reject({
                "mode": "dry_run",
                "inspector": "汪燕玲",
                "accept_no": "DRILL-4",
                "record": 1,
                "buyer": "未知采购",
                "item_no": "N1S2FR10700BQ",
                "qty": 100,
            })
            assert r4["sent"] is True
            assert r4["buyer_matched"] is False
            assert r4["recipient_count"] == 14

            # 5. IQC pass -> board (元器件/IC/PCB) goes to 于小敏; assembly (包装/木箱/结构件) goes to 杨金武
            assert classify_material_group("N1S2BAS16LTAQ", "贴片开关二极管", "1") == "board"
            assert classify_material_group("N11CMLD7575AQ", "集成电路", "11") == "board"
            assert classify_material_group("N713WPENDA2AQ", "▲PCB(主板)", "7") == "board"
            assert classify_material_group("N5210001Q", "包装纸箱", "5") == "assembly"
            assert classify_material_group("N6110001Q", "木箱", "6") == "assembly"
            assert classify_material_group("N7410001Q", "充电线", "7") == "assembly"

            rp_board = notifier.notify_pass({
                "mode": "dry_run",
                "inspector": "汪燕玲",
                "accept_no": "DRILL-5",
                "record": 1,
                "item_no": "N713WPENDA2AQ",
                "item_name": "▲PCB(主板)",
                "item_type": "7",
                "qty": 200,
            })
            assert rp_board["sent"] is True
            assert rp_board["material_group"] == "board"
            assert rp_board["recipient_names"] == ["于小敏"]

            rp_asm = notifier.notify_pass({
                "mode": "dry_run",
                "inspector": "沈曙光",
                "accept_no": "DRILL-6",
                "record": 1,
                "item_no": "N5210001Q",
                "item_name": "包装纸箱",
                "item_type": "5",
                "qty": 500,
            })
            assert rp_asm["sent"] is True
            assert rp_asm["material_group"] == "assembly"
            assert rp_asm["recipient_names"] == ["杨金武"]


def test_app_receive_and_reject_buyer_flow():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        store = SmtStore(os.path.join(td, "pda.sqlite3"))
        recv_calls = []
        rej_calls = []

        class _Ops(StubOps):
            def accept_new(self, po_no="", po_xh=1, qty=0, delivery_no="", operator_bh="", **kw):
                return {
                    "ok": True, "mode": "dry_run", "accept_no": "2026005999", "record": 1,
                    "po_no": po_no, "po_xh": po_xh, "stock_no": po_no, "stock_xh": po_xh,
                    "stock_man": "翁杏娟", "item_no": "N1S2FR10700BQ", "item_name": "贴片二极管",
                    "supplier_name": "云汉芯城", "remaining_after": 0.0, "operator_name": "吴丽英",
                }
            def resolve_buyer(self, stock_no="", accept_no="", record=1, item_no=""):
                return "翁杏娟" if stock_no == "2026003198" else ""

        class _Notifier:
            def load_targets(self):
                return {"enabled": True, "notify_on_dry_run": True, "recipients": [], "buyer_directory": {"翁杏娟": {"userId": "u-wxj"}}}
            def notify_receive(self, info):
                recv_calls.append(info)
                return {"sent": True, "recipient_count": 7, "recipient_names": ["汪燕玲", "沈曙光", "姚虎", "赵利燕", "何建军", "吴丽英", "翁杏娟"], "buyer": info.get("buyer", ""), "buyer_matched": True}
            def notify_reject(self, info):
                rej_calls.append(info)
                return {"sent": True, "recipient_count": 15, "buyer": info.get("buyer", ""), "buyer_matched": True}

        app = SmtPdaApp(ops=_Ops(), store=store, commit=False, notifier=_Notifier())
        r = app.receive({
            "client_tx_id": "tx-recv-buyer-1",
            "operator_bh": "wly",
            "stock_no": "2026003198",
            "stock_xh": 1,
            "qty": 1000,
            "delivery_no": "DN-BUYER-01",
        })
        assert r["ok"] is True
        assert r["result"]["stock_man"] == "翁杏娟"
        assert r["result"]["dingtalk_notify"]["sent"] is True
        assert len(recv_calls) == 1 and recv_calls[0]["buyer"] == "翁杏娟"

        acc_no = r["result"]["drill_accept_no"]
        d = app.iqc_decide({
            "client_tx_id": "tx-rej-buyer-1",
            "inspector": "沈曙光",
            "result": "reject",
            "accept_no": acc_no,
            "record": 1,
            "item_no": "N1S2FR10700BQ",
            "qty": 1000,
            "note": "尺寸超差",
        })
        assert d["ok"] is True
        assert len(rej_calls) == 1
        assert rej_calls[0]["buyer"] == "翁杏娟"
        assert rej_calls[0]["stock_no"] == "2026003198"
        # Fallback from flow_rec populates item_name & supplier_name even when omitted in body
        assert rej_calls[0]["item_name"] == "贴片二极管"
        assert rej_calls[0]["supplier_name"] == "云汉芯城"


def test_putaway_matches_smt_ops_signature_and_print_label_unpacks_list():
    import inspect

    from services.erp_platform.integration.sksoft.smt_ops import SmtErpOps

    with tempfile.TemporaryDirectory() as td:
        store = SmtStore(os.path.join(td, "smt.sqlite3"))
        ops = StubOps()
        app = SmtPdaApp(ops=ops, store=store, commit=False)
        # Putaway on non-DRILL accept_no exercises real accept_to_1001 signature
        put_res = app.putaway({
            "operator_bh": "wly",
            "accept_no": "2026005250",
            "record": 1,
            "location": "1-56-A2-1-05",
            "qty": 500,
            "delivery_no": "DN-01",
        })
        assert put_res["ok"] is True
        assert put_res["result"]["plan_no"] == "2026005250"
        assert put_res["result"]["plan_xh"] == 1
        assert put_res["result"]["location"] == "1-56-A2-1-05"
        # Verify StubOps signature matches SmtErpOps.accept_to_1001 required params
        real_params = list(inspect.signature(SmtErpOps.accept_to_1001).parameters.keys())[1:5]
        stub_params = list(inspect.signature(StubOps.accept_to_1001).parameters.keys())[1:5]
        assert real_params == stub_params == ["accept_no", "records", "location_map", "operator_bh"]

        # print_label unpacks list[dict] from lookup_item_by_code cleanly
        from unittest.mock import patch

        with patch.object(_pda_server, "build_ezpl_label", wraps=_pda_server.build_ezpl_label) as mock_lbl:
            lbl = app.print_label({"item_no": "N1S2FR10700BQ", "qty": 100, "dry_run": True})
        assert lbl["ok"] is True
        assert mock_lbl.call_args.kwargs["item_name"] == "贴片二极管"


def test_resolve_notify_targets_groups_rules_custom_match_and_dedup():
    resolve_notify_targets = _pda_server.resolve_notify_targets

    cfg = {
        "enabled": True,
        "groups": {
            "iqc": [
                {"dept": "质量部-IQC", "name": "汪燕玲", "userId": "u-wyl"},
                {"dept": "质量部-IQC", "name": "沈曙光", "userId": "u-ssg"},
            ],
            "wh_recv": [
                {"dept": "仓库", "name": "赵利燕", "userId": "u-zly"},
            ],
            "wh_reject": [
                {"dept": "仓库", "name": "赵利燕", "userId": "u-zly"},
                {"dept": "采购部", "name": "柯尚水", "userId": "u-kss"},
            ],
            "line_board": [
                {"dept": "三工段", "name": "于小敏", "userId": "u-yxm"},
            ],
            "line_assembly": [
                {"dept": "二工段", "name": "杨金武", "userId": "u-yjw"},
            ],
        },
        "rules": [
            {"event": "receive", "groups": ["iqc", "wh_recv"], "include_buyer": True},
            {"event": "reject", "groups": ["wh_reject", "iqc"], "include_buyer": True},
            {"event": "pass", "match": {"material_group": "board"}, "groups": ["line_board"]},
            {"event": "pass", "match": {"material_group": "assembly"}, "groups": ["line_assembly"]},
            {
                "event": ["receive", "reject"],
                "match": {"supplier_name": [" 云汉芯城 ", "立创商城"]},
                "users": [
                    {"dept": "质量部-IQC", "name": "汪燕玲(重复)", "userId": "u-wyl"},
                    {"dept": "SQE", "name": "供应商质量", "userId": "u-sqe"},
                ],
            },
            {
                "event": "*",
                "match": {"priority": "URGENT"},
                "users": [{"dept": "制造办", "name": "值班主管", "userId": "u-duty"}],
            },
        ],
        "buyer_directory": {
            "柯尚水": {"dept": "采购部", "userId": "u-kss"},
            "杨建芳": {"dept": "采购部", "userId": "u-yjf"},
        },
    }

    # 1. receive + matching list-valued supplier_name + buyer + deduplication preserving order
    recs, meta = resolve_notify_targets(
        cfg,
        "receive",
        {"buyer": "杨建芳", "supplier_name": "云汉芯城"},
    )
    assert [r["userId"] for r in recs] == ["u-wyl", "u-ssg", "u-zly", "u-yjf", "u-sqe"]
    assert [r["name"] for r in recs] == ["汪燕玲", "沈曙光", "赵利燕", "杨建芳", "供应商质量"]
    assert meta == {"buyer": "杨建芳", "buyer_matched": True, "matched_rules": 2}

    # 2. reject + overlapping buyer (柯尚水 already in wh_reject) + wildcard rule case-insensitive match
    recs_rej, meta_rej = resolve_notify_targets(
        cfg,
        "reject",
        {"buyer": "柯尚水", "supplier_name": "其他厂", "priority": " urgent "},
    )
    assert [r["userId"] for r in recs_rej] == ["u-zly", "u-kss", "u-wyl", "u-ssg", "u-duty"]
    assert meta_rej == {"buyer": "柯尚水", "buyer_matched": True, "matched_rules": 2}

    # 3. pass board & assembly
    recs_b, meta_b = resolve_notify_targets(cfg, "pass", {"material_group": "BOARD"})
    assert [r["userId"] for r in recs_b] == ["u-yxm"]
    assert meta_b == {"buyer": "", "buyer_matched": False, "matched_rules": 1}

    recs_a, meta_a = resolve_notify_targets(cfg, "pass", {"material_group": "assembly"})
    assert [r["userId"] for r in recs_a] == ["u-yjw"]
    assert meta_a == {"buyer": "", "buyer_matched": False, "matched_rules": 1}

    # 4. Legacy config without 'rules' remains 100% compatible
    legacy_cfg = {
        "receive_recipients": [{"name": "收料员", "userId": "u-r1"}],
        "recipients": [{"name": "仓库主管", "userId": "u-w1"}],
        "pass_recipients": {"board": [{"name": "于小敏", "userId": "u-yxm"}]},
        "buyer_directory": {"杨建芳": {"dept": "采购部", "userId": "u-yjf"}},
    }
    l_recv, l_recv_meta = resolve_notify_targets(legacy_cfg, "receive", {"buyer": "杨建芳"})
    assert [r["userId"] for r in l_recv] == ["u-r1", "u-yjf"]
    assert l_recv_meta["buyer_matched"] is True
    l_pass, l_pass_meta = resolve_notify_targets(legacy_cfg, "pass", {"material_group": "assembly", "buyer": "杨建芳"})
    assert l_pass == []
    assert l_pass_meta["buyer_matched"] is False


def test_notifier_declarative_rules_dispatch_and_example_config():
    from unittest.mock import patch

    DingTalkIqcNotifier = _pda_server.DingTalkIqcNotifier
    resolve_notify_targets = _pda_server.resolve_notify_targets

    # Example config ships with valid groups+rules schema
    example_path = Path(__file__).resolve().parents[1] / "config" / "iqc-notify-targets.example.json"
    example_cfg = json.loads(example_path.read_text(encoding="utf-8"))
    assert "groups" in example_cfg and "rules" in example_cfg
    assert resolve_notify_targets(example_cfg, "receive", {"buyer": "采购员甲"})[0]
    assert resolve_notify_targets(example_cfg, "reject", {"buyer": "采购员乙"})[0]
    assert len(resolve_notify_targets(example_cfg, "pass", {"material_group": "board"})[0]) == 1
    assert len(resolve_notify_targets(example_cfg, "pass", {"material_group": "assembly"})[0]) == 1

    cfg = {
        "enabled": True,
        "notify_on_dry_run": True,
        "groups": {
            "iqc": [{"dept": "质量部-IQC", "name": "汪燕玲", "userId": "u-wyl"}],
            "wh": [{"dept": "仓库", "name": "赵利燕", "userId": "u-zly"}],
            "board_line": [{"dept": "三工段", "name": "于小敏", "userId": "u-yxm"}],
        },
        "rules": [
            {"event": "receive", "groups": ["iqc", "wh"], "include_buyer": True},
            {"event": "reject", "groups": ["wh", "iqc"], "include_buyer": True},
            {"event": "pass", "match": {"material_group": "board"}, "groups": ["board_line"]},
            {
                "event": "reject",
                "match": {"supplier_name": "云汉芯城"},
                "users": [{"dept": "SQE", "name": "专职SQE", "userId": "u-sqe"}],
            },
        ],
        "buyer_directory": {"翁杏娟": {"dept": "采购部", "userId": "u-wxj"}},
    }

    class _FakeResp:
        def __init__(self, body_dict):
            self._raw = json.dumps(body_dict).encode("utf-8")
        def read(self):
            return self._raw
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    sent_payloads = []

    def _fake_urlopen(req, timeout=8.0):
        data = json.loads(req.data.decode("utf-8"))
        if "accessToken" in req.full_url:
            return _FakeResp({"accessToken": "tok-2", "expireIn": 7200})
        sent_payloads.append(data)
        return _FakeResp({"processQueryKey": "pqk-2", "invalidStaffIdList": []})

    with tempfile.TemporaryDirectory() as td:
        tf = os.path.join(td, "targets.json")
        ef = os.path.join(td, "env.json")
        Path(tf).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        Path(ef).write_text(json.dumps({"DWS_CLIENT_ID": "cid", "DWS_CLIENT_SECRET": "sec"}), encoding="utf-8")
        notifier = DingTalkIqcNotifier(targets_file=tf, pilot_env_file=ef)

        class _FakeOpener:
            def open(self, req, timeout=8.0):
                return _fake_urlopen(req, timeout=timeout)

        from adapters import _dingtalk as _dt

        _dt.clear_token_cache()
        with patch("urllib.request.build_opener", return_value=_FakeOpener()):
            r_recv = notifier.notify_receive({"mode": "dry_run", "item_no": "N1S2FR10700BQ", "buyer": "翁杏娟"})
            assert r_recv["sent"] is True
            assert r_recv["recipient_names"] == ["汪燕玲", "赵利燕", "翁杏娟"]

            r_rej = notifier.notify_reject({
                "mode": "commit",
                "item_no": "N1S2FR10700BQ",
                "supplier_name": "云汉芯城",
                "buyer": "翁杏娟",
                "inspector": "沈曙光",
            })
            assert r_rej["sent"] is True
            assert r_rej["recipient_names"] == ["赵利燕", "汪燕玲", "翁杏娟", "专职SQE"]

            r_pass_board = notifier.notify_pass({"mode": "commit", "item_no": "N713WPENDA2AQ", "item_name": "PCB", "item_type": "7"})
            assert r_pass_board["sent"] is True
            assert r_pass_board["material_group"] == "board"
            assert r_pass_board["material_label"] == "基板料"
            assert r_pass_board["recipient_names"] == ["于小敏"]

            # Unmatched assembly pass preserves reason='no_pass_recipients' + material_group/label
            r_pass_asm = notifier.notify_pass({"mode": "commit", "item_no": "N5210001Q", "item_name": "纸箱", "item_type": "5"})
            assert r_pass_asm["sent"] is False
            assert r_pass_asm["reason"] == "no_pass_recipients"
            assert r_pass_asm["material_group"] == "assembly"
            assert r_pass_asm["material_label"] == "装配料"

        # iqc_meta resolves reject recipients under declarative rules config
        app = SmtPdaApp(ops=StubOps(), store=SmtStore(os.path.join(td, "pda.sqlite3")), commit=False, notifier=notifier)
        meta = app.iqc_meta()
        assert meta["reject_notify"]["enabled"] is True
        assert [r["name"] for r in meta["reject_notify"]["recipients"]] == ["赵利燕", "汪燕玲"]

        # dry_run_muted and missing targets file load_error preserved
        cfg["notify_on_dry_run"] = False
        Path(tf).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        assert notifier.notify_receive({"mode": "dry_run", "item_no": "X"}) == {"sent": False, "reason": "dry_run_muted"}

        missing_notifier = DingTalkIqcNotifier(targets_file=os.path.join(td, "missing.json"), pilot_env_file=ef)
        assert missing_notifier.notify_reject({"mode": "commit", "item_no": "X"}) == {
            "sent": False,
            "reason": "disabled",
            "load_error": "file_not_found",
        }


def test_notify_fail_closed_malformed_configs_match_and_post_erp_safety():
    resolve_notify_targets = _pda_server.resolve_notify_targets
    DingTalkIqcNotifier = _pda_server.DingTalkIqcNotifier

    # 1. _match_rule_event rejects empty event and ignores non-string entries
    assert _pda_server._match_rule_event("*", "") is False
    assert _pda_server._match_rule_event(["", None, 123], "   ") is False
    assert _pda_server._match_rule_event([None, 123, "reject"], "reject") is True

    # 2. _match_rule_context fail-closed on non-dict truthy/falsy values, missing keys, 0/False/None
    assert _pda_server._match_rule_context(None, {}) is True
    assert _pda_server._match_rule_context({}, {}) is True
    for bad_spec in ([], "", False, 0, 123):
        assert _pda_server._match_rule_context(bad_spec, {"a": "b"}) is False
    assert _pda_server._match_rule_context({"supplier_name": ""}, {}) is False
    assert _pda_server._match_rule_context({"supplier_name": ""}, {"supplier_name": ""}) is True
    assert _pda_server._match_rule_context({"qty": 0}, {"qty": 0}) is True
    assert _pda_server._match_rule_context({"qty": 0}, {"qty": ""}) is False
    assert _pda_server._match_rule_context({"flag": False}, {"flag": False}) is True
    assert _pda_server._match_rule_context({"flag": False}, {"flag": ""}) is False
    assert _pda_server._match_rule_context({"k": None}, {"k": "x"}) is False
    assert _pda_server._match_rule_context({"k": {}}, {"k": "x"}) is False
    assert _pda_server._match_rule_context({"k": []}, {"k": "x"}) is False

    # 3. _lookup_buyer strips buyer and does not let blank entry['name'] clobber buyer name
    b_cfg = {"buyer_directory": {"  杨建芳  ": {"dept": "采购部", "name": "", "userId": "u-yjf"}}}
    found = _pda_server._lookup_buyer(b_cfg, "  杨建芳 ")
    assert found is not None and found["name"] == "杨建芳" and found["userId"] == "u-yjf"

    # 4. Malformed configs fail closed with observable warnings and never crash
    recs, meta = resolve_notify_targets({"rules": [], "recipients": [{"userId": "u1"}]}, "reject")
    assert recs == [] and meta["matched_rules"] == 0

    recs, meta = resolve_notify_targets({"rules": "bad", "recipients": [{"userId": "u1"}]}, "reject")
    assert recs == [] and "invalid_rules_type" in meta["warnings"]

    recs, meta = resolve_notify_targets(
        {
            "groups": {"ok_g": [{"name": "A", "userId": "u-a"}], "bad_g": "not-a-list"},
            "rules": [
                "not-a-dict",
                {"event": "reject", "groups": [{"unhashable": 1}, "ghost_g", "bad_g", "ok_g"], "users": "bad-users"},
            ],
        },
        "reject",
    )
    assert [r["userId"] for r in recs] == ["u-a"]
    assert "invalid_rule:0" in meta["warnings"]
    assert "invalid_group_name:1" in meta["warnings"]
    assert "unknown_group:ghost_g" in meta["warnings"]
    assert "invalid_list:groups.bad_g" in meta["warnings"]
    assert "invalid_list:rule.1.users" in meta["warnings"]

    # Legacy malformed lists fail closed cleanly
    recs, meta = resolve_notify_targets({"recipients": "bad-str"}, "reject")
    assert recs == [] and "invalid_list:recipients" in meta["warnings"]

    # 5. load_targets handles UTF-8 BOM and non-dict root JSON
    with tempfile.TemporaryDirectory() as td:
        bom_file = Path(td) / "bom.json"
        bom_file.write_bytes(b"\xef\xbb\xbf" + json.dumps({"enabled": True, "rules": []}).encode("utf-8"))
        assert DingTalkIqcNotifier(targets_file=str(bom_file)).load_targets()["enabled"] is True

        arr_file = Path(td) / "arr.json"
        arr_file.write_text("[1, 2, 3]", encoding="utf-8")
        arr_notifier = DingTalkIqcNotifier(targets_file=str(arr_file))
        assert arr_notifier.notify_reject({"mode": "commit", "item_no": "X"}) == {
            "sent": False,
            "reason": "disabled",
            "load_error": "invalid_root_type",
        }

        # 6. iqc_meta dynamic_buyer is accurate for rules with vs without include_buyer
        no_buyer_cfg = {
            "enabled": True,
            "groups": {"wh": [{"dept": "仓库", "name": "赵利燕", "userId": "u-zly"}]},
            "rules": [{"event": "reject", "groups": ["wh"], "include_buyer": False}],
            "buyer_directory": {"翁杏娟": {"dept": "采购部", "userId": "u-wxj"}},
        }
        tf = Path(td) / "no_buyer.json"
        tf.write_text(json.dumps(no_buyer_cfg, ensure_ascii=False), encoding="utf-8")
        app_nb = SmtPdaApp(
            ops=StubOps(),
            store=SmtStore(os.path.join(td, "pda1.sqlite3")),
            commit=False,
            notifier=DingTalkIqcNotifier(targets_file=str(tf)),
        )
        assert app_nb.iqc_meta()["reject_notify"]["dynamic_buyer"] is False

        # 7. iqc_decide pass passes buyer so include_buyer works on pass/* rules
        seen_pass_info = {}

        class _CaptureNotifier:
            def notify_pass(self, info):
                seen_pass_info.update(info)
                return {"sent": True, "buyer": info.get("buyer", ""), "buyer_matched": bool(info.get("buyer"))}

        app_pass = SmtPdaApp(
            ops=StubOps(),
            store=SmtStore(os.path.join(td, "pda2.sqlite3")),
            commit=False,
            notifier=_CaptureNotifier(),
        )
        dec_res = app_pass.iqc_decide({
            "inspector": "汪燕玲",
            "result": "pass",
            "item_no": "N713WPENDA2AQ",
            "stock_no": "PO2026000999",
            "buyer": "翁杏娟",
            "qty": 50,
            "client_tx_id": "tx-pass-buyer",
        })
        assert dec_res["ok"] is True
        assert seen_pass_info["buyer"] == "翁杏娟"

        # 8. Post-ERP crash protection: exploding notifier never aborts receive/iqc_decide or client_tx_id audit
        class _BoomNotifier:
            def notify_receive(self, info):
                raise RuntimeError("boom-recv")
            def notify_reject(self, info):
                raise RuntimeError("boom-rej")
            def notify_pass(self, info):
                raise RuntimeError("boom-pass")

        store = SmtStore(os.path.join(td, "pda3.sqlite3"))
        app_boom = SmtPdaApp(ops=StubOps(), store=store, commit=False, notifier=_BoomNotifier())
        r1 = app_boom.receive({
            "operator_bh": "26",
            "stock_no": "PO2026000001",
            "stock_xh": 1,
            "qty": 100,
            "delivery_no": "DLV-SAFE-1",
            "client_tx_id": "tx-boom-recv",
        })
        assert r1["ok"] is True
        assert r1["result"]["dingtalk_notify"] == {"sent": False, "error": "boom-recv"}
        assert store.get_tx("tx-boom-recv") is not None

        d1 = app_boom.iqc_decide({
            "inspector": "沈曙光",
            "result": "reject",
            "item_no": "N1S2FR10700BQ",
            "qty": 10,
            "note": "bad",
            "client_tx_id": "tx-boom-rej",
        })
        assert d1["ok"] is True
        assert d1["result"]["dingtalk_notify"] == {"sent": False, "error": "boom-rej"}
        assert store.get_tx("tx-boom-rej") is not None


def test_commit_mode_local_iqc_flow_skips_010719_and_enforces_gate():
    import tempfile

    class _CommitStubOps(StubOps):
        def __init__(self):
            self.qc_pass_calls = []
            self.putaway_calls = []
            self.queue_rows = [
                {
                    "accept_no": "2026005455",
                    "record": 1,
                    "item_no": "N1S2BAS16LTAQ",
                    "item_name": "贴片开关二极管",
                    "delivery_no": "DLV-LIVE-1",
                    "status": "新单",
                    "check_result": "n",
                    "linked_1001_id": "",
                    "stage": "pending_iqc",
                },
                {
                    "accept_no": "2026005456",
                    "record": 1,
                    "item_no": "N1S2FR10700BQ",
                    "item_name": "贴片二极管",
                    "delivery_no": "DLV-LIVE-2",
                    "status": "新单",
                    "check_result": "n",
                    "linked_1001_id": "",
                    "stage": "pending_iqc",
                },
            ]

        def accept_new(self, po_no, po_xh, qty, delivery_no, operator_bh, **kw):
            return {
                "ok": True,
                "mode": "commit" if kw.get("commit") else "dry_run",
                "accept_no": "2026005455",
                "record": 1,
                "item_no": "N1S2BAS16LTAQ",
                "item_name": "贴片开关二极管",
                "supplier_name": "长晶",
                "stock_man": "翁杏娟",
                "operator_name": "吴丽英",
            }

        def list_smt_queue(self, days=14, limit=200):
            return [dict(r) for r in self.queue_rows]

        def list_unaudited_1001_smt(self, days=14, limit=100):
            return []

        def accept_qc_pass(self, **kw):
            self.qc_pass_calls.append(kw)
            raise AssertionError("accept_qc_pass (010719) must NOT be called when erp_iqc_sync=False")

        def accept_to_1001(self, **kw):
            self.putaway_calls.append(kw)
            if not kw.get("allow_local_iqc_pass"):
                raise _pda_server.SmtOpsError("iqc_not_passed", "未经 IQC 放行禁止入库")
            return {
                "ok": True,
                "mode": "commit" if kw.get("commit") else "dry_run",
                "rkd_id": "s202605901",
                "created_1001_id": "s202605901",
            }

    class _NoopNotifier:
        def notify_receive(self, info):
            return {"sent": True}
        def notify_pass(self, info):
            return {"sent": True}
        def notify_reject(self, info):
            return {"sent": True}

    with tempfile.TemporaryDirectory() as td:
        ops = _CommitStubOps()
        store = SmtStore(os.path.join(td, "live.sqlite3"))
        app = SmtPdaApp(ops=ops, store=store, commit=True, session_file="wly.json", notifier=_NoopNotifier())

        # 1. Live receive writes commit flow row
        r_recv = app.receive({
            "operator_bh": "wly",
            "stock_no": "2026003100",
            "stock_xh": 1,
            "qty": 1000,
            "delivery_no": "DLV-LIVE-1",
            "client_tx_id": "tx-live-recv-1",
        })
        assert r_recv["ok"] is True

        # 2. Putaway BEFORE IQC pass MUST fail with iqc_not_passed
        r_early = app.putaway({
            "operator_bh": "wly",
            "accept_no": "2026005455",
            "record": 1,
            "location": "1-56-A2-1-05",
        })
        assert r_early["ok"] is False
        assert r_early["code"] == "iqc_not_passed"

        # 3. IQC pass skips ERP 010719, updates local commit flow, overlays queue -> ready_putaway
        r_pass = app.iqc_decide({
            "inspector": "汪燕玲",
            "result": "pass",
            "accept_no": "2026005455",
            "record": 1,
            "item_no": "N1S2BAS16LTAQ",
            "qty": 1000,
            "note": "外观电性合格",
        })
        assert r_pass["ok"] is True
        assert ops.qc_pass_calls == []
        q1 = app.queue()
        assert [r["accept_no"] for r in q1["ready_putaway"]] == ["2026005455"]
        assert q1["ready_putaway"][0]["check_man"] == "汪燕玲"
        assert [r["accept_no"] for r in q1["pending_iqc"]] == ["2026005456"]

        # 4. Putaway AFTER IQC pass succeeds with allow_local_iqc_pass=True
        r_put = app.putaway({
            "operator_bh": "wly",
            "accept_no": "2026005455",
            "record": 1,
            "location": "1-56-A2-1-05",
            "delivery_no": "DLV-LIVE-1",
        })
        assert r_put["ok"] is True
        assert ops.putaway_calls[-1]["allow_local_iqc_pass"] is True
        assert ops.putaway_calls[-1]["iqc_inspector"] == "汪燕玲"

        # 5. Re-deciding IQC after putaway MUST be blocked
        r_redecide = app.iqc_decide({
            "inspector": "汪燕玲",
            "result": "reject",
            "accept_no": "2026005455",
            "record": 1,
            "item_no": "N1S2BAS16LTAQ",
            "qty": 1000,
        })
        assert r_redecide["ok"] is False
        assert r_redecide["code"] == "already_putaway"

        # 6. IQC reject overlays queue -> qc_rejected and HARD-BLOCKS putaway
        r_rej = app.iqc_decide({
            "inspector": "沈曙光",
            "result": "reject",
            "accept_no": "2026005456",
            "record": 1,
            "item_no": "N1S2FR10700BQ",
            "qty": 500,
            "note": "氧化",
        })
        assert r_rej["ok"] is True
        q2 = app.queue()
        assert [r["accept_no"] for r in q2["qc_rejected"]] == ["2026005456"]
        r_put_rej = app.putaway({
            "operator_bh": "wly",
            "accept_no": "2026005456",
            "record": 1,
            "location": "1-56-A2-1-05",
        })
        assert r_put_rej["ok"] is False
        assert r_put_rej["code"] == "iqc_rejected"

        # 7. Re-deciding rejected row to pass MUST require explicit override_reject=True
        r_flip_blocked = app.iqc_decide({
            "inspector": "汪燕玲",
            "result": "pass",
            "accept_no": "2026005456",
            "record": 1,
            "item_no": "N1S2FR10700BQ",
            "qty": 500,
        })
        assert r_flip_blocked["ok"] is False
        assert r_flip_blocked["code"] == "reject_override_required"

        # 8. P0-2: >350 newer completed commit flows must NEVER evict an older qc_rejected row from queue()
        for i in range(350):
            acc_old = f"202609{i:04d}"
            store.record_iqc_decision(
                accept_no=acc_old, record=1, result="pass", inspector="汪燕玲",
                item_no="N1S2BAS16LTAQ", erp_mode="commit",
            )
            store.mark_iqc_flow_completed(acc_old, record=1, erp_mode="commit", require_pass=True)
        q3 = app.queue()
        assert [r["accept_no"] for r in q3["qc_rejected"]] == ["2026005456"]
        assert "2026005456" not in [r["accept_no"] for r in q3["pending_iqc"]]

        # 9. P1-4: DRILL- putaway MUST NOT bypass IQC reject / unpassed gate
        store.record_iqc_decision(
            accept_no="DRILL-999", record=1, result="reject", inspector="汪燕玲",
            item_no="N1S2FR10700BQ", erp_mode="dry_run",
        )
        r_drill_rej = app.putaway({
            "operator_bh": "wly",
            "accept_no": "DRILL-999",
            "record": 1,
            "location": "1-56-A2-1-05",
            "commit": False,
        })
        assert r_drill_rej["ok"] is False
        assert r_drill_rej["code"] == "iqc_rejected"

        # 10. P1-5: Live iqc_decide checks ERP state when ops provides check_accept_line_editable
        ops.check_accept_line_editable = lambda acc, rec: {"editable": False, "code": "already_finalized", "message": "ERP已入库"}
        r_erp_final = app.iqc_decide({
            "inspector": "汪燕玲",
            "result": "pass",
            "accept_no": "2026005456",
            "record": 1,
            "item_no": "N1S2FR10700BQ",
            "qty": 500,
            "override_reject": True,
        })
        assert r_erp_final["ok"] is False
        assert r_erp_final["code"] == "already_finalized"

        # 11. Per-operator session resolution routes sibling sessions cleanly and protects admin ops
        app_sess = SmtPdaApp(
            ops=ops,
            store=store,
            commit=True,
            session_file=os.path.join(td, "erp-wly-newnuvo.json"),
            notifier=_NoopNotifier(),
        )
        assert app_sess._resolve_session_file("wly").endswith("erp-wly-newnuvo.json")
        assert app_sess._resolve_session_file("zly").endswith("erp-zly-newnuvo.json")
        assert app_sess._resolve_session_file("mll").endswith("erp-wly-newnuvo.json")


def test_parse_barcode_di_prefix_fallbacks_and_scan_parse():
    # 1. TDK single-P Data Identifier (real warehouse scan: PMMZ2012R150AT000 -> MMZ2012R150AT000)
    p_tdk = parse_barcode_tokens("PMMZ2012R150AT000")
    assert p_tdk["candidates"] == ["PMMZ2012R150AT000"]
    assert p_tdk["fallback_candidates"] == ["MMZ2012R150AT000"]
    assert p_tdk["supplier_part"] == "PMMZ2012R150AT000"

    # 2. ANSI MH10.8.2 multi-char prefixes, semiconductor +/# suffixes, case-insensitive multi-char DI
    assert parse_barcode_tokens("1PGRM188R71H104KA93D")["fallback_candidates"] == ["GRM188R71H104KA93D"]
    assert parse_barcode_tokens("1pmmz2012r150at000")["fallback_candidates"] == ["mmz2012r150at000"]
    assert parse_barcode_tokens("30P0805B104K500CT")["fallback_candidates"] == ["0805B104K500CT"]
    assert parse_barcode_tokens("(1P)MMZ2012R150AT000")["fallback_candidates"] == ["MMZ2012R150AT000"]
    assert parse_barcode_tokens("P/N:MMZ2012R150AT000")["fallback_candidates"] == ["MMZ2012R150AT000"]
    assert parse_barcode_tokens("P:MMZ2012R150AT000")["fallback_candidates"] == ["MMZ2012R150AT000"]
    assert parse_barcode_tokens("1PMAX232ESE+T")["fallback_candidates"] == ["MAX232ESE+T"]
    assert parse_barcode_tokens("1PLT1763CS8-3.3#PBF")["fallback_candidates"] == ["LT1763CS8-3.3#PBF"]

    # 3. Single-pass stripping only: 1PPMBT2222A strips 1P -> PMBT2222A (NEVER double-strips to MBT2222A);
    #    KV/JSON QR values do NOT strip single-letter P; short/lowercase-word tokens do NOT strip P.
    assert parse_barcode_tokens("1PPMBT2222A")["fallback_candidates"] == ["PMBT2222A"]
    assert parse_barcode_tokens("P:PMBT2222A;Q:3000")["fallback_candidates"] == []
    assert parse_barcode_tokens("P123")["fallback_candidates"] == []
    assert parse_barcode_tokens("PowerSupply")["fallback_candidates"] == []

    # 4. Realistic substring-matching (%LIKE%) stub verifying P0 word-boundary guard,
    #    P1 barcode_map priority & no double-strip, and P1 multi-field JSON QR preservation.
    catalog = [
        {"item_no": "N1SQ2012150AQ", "item_name": "贴片磁珠", "item_spec": "TDK MMZ2012R150AT000", "unit": "PCS", "location": "1-55-A1-1-07"},
        {"item_no": "N1SQ2012221AQ", "item_name": "贴片磁珠", "item_spec": "TDK MMZ2012R221AT000", "unit": "PCS", "location": "1-55-A1-1-08"},
        {"item_no": "N1ST2222ONAQ", "item_name": "三极管", "item_spec": "ON MMBT2222A", "unit": "PCS", "location": "1-55-A2-1-01"},
        {"item_no": "N1ST2907NXPAQ", "item_name": "三极管", "item_spec": "NXP PMBT2907A", "unit": "PCS", "location": "1-55-A2-1-02"},
    ]

    class _SubstringOps(StubOps):
        def lookup_item_by_code(self, code):
            c = (code or "").strip().upper()
            if not c:
                return []
            exact = [dict(r, match_source="erp_item_no") for r in catalog if r["item_no"].upper() == c]
            if exact:
                return exact
            if len(c) >= 4:
                return [
                    dict(r, match_source="erp_spec_fuzzy")
                    for r in catalog
                    if c in r["item_spec"].upper() or c in r["item_no"].upper()
                ]
            return []

        def list_open_smt_pos(self, item_no="", keyword="", limit=50):
            row = {
                "stock_no": "2026002587", "stock_xh": 1, "item_no": "N1SQ2012150AQ",
                "item_name": "贴片磁珠", "item_spec": "TDK MMZ2012R150AT000",
                "client_no": "22612", "supplier_name": "测试供应商",
                "po_qty": 1000.0, "delivered_amount": 0.0, "remaining_qty": 1000.0,
                "delivery_date": "2026-12-30", "location": "1-55-A1-1-07",
            }
            if item_no == "N1SQ2012150AQ":
                return [row]
            if keyword and keyword.upper() in row["item_spec"].upper():
                return [row]
            return []

    with tempfile.TemporaryDirectory() as td:
        store = SmtStore(os.path.join(td, "pda.sqlite3"))
        ops = _SubstringOps()
        app = SmtPdaApp(ops=ops, store=store, commit=False)

        # (a) TDK PMMZ2012R150AT000 strips P -> matches TDK MMZ2012R150AT000 cleanly and tags _di_stripped
        res = app.scan_parse("PMMZ2012R150AT000")
        assert res["ok"] is True
        assert res["status"] == "matched"
        assert res["matched_source"] == "erp_spec_fuzzy_di_stripped"
        assert res["item"]["item_no"] == "N1SQ2012150AQ"
        assert len(res["open_pos"]) == 1 and res["open_pos"][0]["stock_no"] == "2026002587"

        # (b) P0 guard: PMBT2222A (absent from ERP) MUST NOT silently match 'ON MMBT2222A' via stripped 'MBT2222A'
        res_p0 = app.scan_parse("PMBT2222A")
        assert res_p0["ok"] is True
        assert res_p0["status"] == "unknown"
        assert res_p0["erp_candidates"] == []

        # (c) P1 guard: learned barcode 'MBT2907A' MUST NOT hijack 'PMBT2907A' or '1PPMBT2907A' (ERP has NXP PMBT2907A)
        store.learn_barcode(raw_code="MBT2907A", item_no="WRONG_ITEM", item_name="错料")
        res_p1_raw = app.scan_parse("PMBT2907A")
        assert res_p1_raw["status"] == "matched"
        assert res_p1_raw["matched_source"] == "erp_spec_fuzzy"
        assert res_p1_raw["item"]["item_no"] == "N1ST2907NXPAQ"

        res_p1_1p = app.scan_parse("1PPMBT2907A")
        assert res_p1_1p["status"] == "matched"
        assert res_p1_1p["matched_source"] == "erp_spec_fuzzy_di_stripped"
        assert res_p1_1p["item"]["item_no"] == "N1ST2907NXPAQ"

        # (d) P1 guard: multi-field JSON QR continues past ambiguous first field to exact second field
        res_qr = app.scan_parse('{"pn":"MMZ2012","mpn":"MMZ2012R150AT000"}')
        assert res_qr["status"] == "matched"
        assert res_qr["item"]["item_no"] == "N1SQ2012150AQ"

        # (e) HTTP /api/pos/open and /api/items/search resolve DI-prefixed queries with word-boundary safety
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/pos/open?q=PMMZ2012R150AT000") as r:
                d_po = json.loads(r.read().decode())
            assert len(d_po["rows"]) == 1 and d_po["rows"][0]["item_no"] == "N1SQ2012150AQ"
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/items/search?q=1PMMZ2012R150AT000") as r:
                d_it = json.loads(r.read().decode())
            assert len(d_it["rows"]) == 1 and d_it["rows"][0]["item_no"] == "N1SQ2012150AQ"
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/items/search?q=PMBT2222A") as r:
                d_bad = json.loads(r.read().decode())
            assert d_bad["rows"] == []
        finally:
            srv.shutdown()
            srv.server_close()


def test_default_label_share_uses_cangku_caigou() -> None:
    assert _pda_server.DEFAULT_LABEL_SHARE == r"\\CANGKU-CAIGOU\Godex_G530"


def test_notify_exception_dual_group_and_fallback_owner() -> None:
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp:
        targets = Path(tmp) / "iqc-notify-targets.json"
        targets.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "exception_groups": [
                        "cidnI+PWmcmrkDMsNu7K+vp+g==",
                        "cid5J6+gtpPLkKAUX8JnvkxGg==",
                    ],
                    "exception_fallback_buyer": "柯尚水",
                    "buyer_directory": {
                        "翁杏娟": {"name": "翁杏娟", "userId": "076151555432272433"},
                        "柯尚水": {"name": "柯尚水", "userId": "014816034226327945"},
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        notifier = _pda_server.DingTalkIqcNotifier(targets_file=str(targets))
        sent_calls: list[tuple[list[str], str, str]] = []

        def _fake_send(cids: list[str], title: str, text: str, *, extra=None):
            sent_calls.append((list(cids), title, text))
            out = {"sent": True, "group_count": len(cids)}
            if extra:
                out.update(extra)
            return out

        with patch.object(notifier, "_send_group_markdown", side_effect=_fake_send):
            # dry_run muted by default
            r_dry = notifier.notify_exception({"mode": "dry_run", "ex_type": "no_po", "item_no": "X1"})
            assert r_dry["sent"] is False and r_dry["reason"] == "dry_run_muted"
            assert sent_calls == []

            # matched buyer
            r_ok = notifier.notify_exception(
                {"mode": "commit", "ex_type": "short_over", "item_no": "N1A", "buyer": "翁杏娟"}
            )
            assert r_ok["sent"] is True and r_ok["used_fallback"] is False and r_ok["at_name"] == "翁杏娟"
            assert sent_calls[-1][0] == [
                "cidnI+PWmcmrkDMsNu7K+vp+g==",
                "cid5J6+gtpPLkKAUX8JnvkxGg==",
            ]
            assert "@翁杏娟" in sent_calls[-1][2]

            # missing/unknown buyer falls back to 柯尚水
            r_fb = notifier.notify_exception(
                {"mode": "commit", "ex_type": "no_po", "item_no": "N1B", "buyer": ""}
            )
            assert r_fb["sent"] is True and r_fb["used_fallback"] is True and r_fb["at_name"] == "柯尚水"
            assert "@柯尚水" in sent_calls[-1][2]


def test_notify_shortage_arrival_only_fires_when_short_in_commit() -> None:
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp:
        targets = Path(tmp) / "iqc-notify-targets.json"
        targets.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "shortage_arrival_groups": ["cid5J6+gtpPLkKAUX8JnvkxGg=="],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        notifier = _pda_server.DingTalkIqcNotifier(targets_file=str(targets))
        sent_calls: list[tuple[list[str], str, str]] = []

        def _fake_send(cids: list[str], title: str, text: str, *, extra=None):
            sent_calls.append((list(cids), title, text))
            out = {"sent": True, "group_count": len(cids)}
            if extra:
                out.update(extra)
            return out

        with patch.object(notifier, "_send_group_markdown", side_effect=_fake_send):
            assert notifier.notify_shortage_arrival(
                {"mode": "dry_run", "item_no": "N1A", "shortage_gap": 100}
            )["reason"] == "dry_run_muted"
            assert notifier.notify_shortage_arrival(
                {"mode": "commit", "item_no": "N1A", "shortage_gap": 0}
            )["reason"] == "not_shortage"
            assert sent_calls == []

            r = notifier.notify_shortage_arrival(
                {
                    "mode": "commit",
                    "item_no": "N1A",
                    "qty": 50,
                    "shortage_gap": 120,
                    "shortage_rows": 3,
                    "sample_order": "DD202612",
                }
            )
            assert r["sent"] is True and r["group_count"] == 1
            assert sent_calls[0][0] == ["cid5J6+gtpPLkKAUX8JnvkxGg=="]
            assert "120" in sent_calls[0][2]


def test_check_item_shortage_and_qms_sync_guardrails() -> None:
    from unittest.mock import MagicMock, patch

    with tempfile.TemporaryDirectory() as tmp:
        store = SmtStore(str(Path(tmp) / "smt.db"))
        ops = MagicMock()
        ops.client.query_dicts.return_value = [
            {"row_cnt": 2, "total_gap": 350.0, "sample_order": "PO-SHORT-1"}
        ]
        app = SmtPdaApp(ops=ops, store=store, commit=False)

        sh = app.check_item_shortage("N1S3DTC114EAQ")
        assert sh["shortage"] is True
        assert sh["row_cnt"] == 2
        assert sh["total_gap"] == 350.0
        assert sh["sample_order"] == "PO-SHORT-1"
        assert "N1S3DTC114EAQ" in ops.client.query_dicts.call_args[0][0]

        # SQL-injection-like input rejected before hitting ERP
        bad = app.check_item_shortage("A' OR 1=1 --")
        assert bad["shortage"] is False and bad["reason"] == "invalid_item_no"

        # QMS sync guardrails: fake pilot file & script
        qms_script = Path(tmp) / "qms_iqc_write.py"
        qms_script.write_text("# stub", encoding="utf-8")
        pilot_file = Path(tmp) / "qms-iqc-pilot.json"
        pilot_file.write_text(
            json.dumps(
                {
                    "pilot_inspectors": {
                        "123127182627604583": {"qms_code": "wyl", "ding_name": "汪燕玲"}
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        env = {
            "QMS_IQC_WRITE_SCRIPT": str(qms_script),
            "QMS_IQC_PILOT_FILE": str(pilot_file),
        }
        with patch.dict(os.environ, env, clear=False):
            # Non-pilot inspector skipped
            r_np = app.sync_iqc_to_qms(
                inspector_id="zly",
                item_no="N1A",
                supplier_name="SUP",
                delivery_no="DN1",
                po_no="PO1",
                qty=100,
                result="pass",
                note="",
            )
            assert r_np["synced"] is False and r_np["reason"] == "inspector_not_in_pilot"

            # Unique valid template triggers create with --commit and NEVER sets 审核=1
            fake_lookup = MagicMock(
                returncode=0,
                stdout=json.dumps({"ok": True, "items": [{"item_id": 42, "disabled": False, "template_found": True}]}),
                stderr="",
            )
            fake_create = MagicMock(
                returncode=0,
                stdout=json.dumps({"ok": True, "check_id": "261222999.1"}),
                stderr="",
            )
            with patch("subprocess.run", side_effect=[fake_lookup, fake_create]) as mock_run:
                r_ok = app.sync_iqc_to_qms(
                    inspector_id="wyl",
                    item_no="N1A",
                    supplier_name="SUP",
                    delivery_no="DN1",
                    po_no="PO1",
                    qty=100,
                    result="reject",
                    note="外观划伤",
                    accept_no="2026000001",
                    record=2,
                )
                assert r_ok["synced"] is True and r_ok["status"] == "synced" and r_ok["item_id"] == 42 and r_ok["result"] == "不合格"
                cr_cmd = mock_run.call_args_list[1][0][0]
                assert "create" in cr_cmd and "--commit" in cr_cmd
                assert "123127182627604583" in cr_cmd
                dn_idx = cr_cmd.index("--delivery-no") + 1
                assert cr_cmd[dn_idx] == "2026000001"
                nt_idx = cr_cmd.index("--note") + 1
                assert "原送货单:DN1 · ERP:2026000001#2" in cr_cmd[nt_idx]
                assert "外观划伤" in cr_cmd[nt_idx]

            # Multiple templates blocked cleanly (fail-open)
            fake_multi = MagicMock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "items": [
                            {"item_id": 1, "disabled": False, "template_found": True},
                            {"item_id": 2, "disabled": False, "template_found": True},
                        ],
                    }
                ),
                stderr="",
            )
            with patch("subprocess.run", return_value=fake_multi):
                r_multi = app.sync_iqc_to_qms(
                    inspector_id="wyl",
                    item_no="N1A",
                    supplier_name="SUP",
                    delivery_no="12345",
                    po_no="PO1",
                    qty=100,
                    result="pass",
                    note="",
                )
                assert r_multi["synced"] is False and r_multi["reason"] == "multiple_templates"


def test_sync_iqc_to_qms_primary_key_and_fail_closed_messages(tmp_path: Path) -> None:
    from unittest.mock import MagicMock, patch
    store = SmtStore(tmp_path / "pda.db")
    qms_script = tmp_path / "qms_iqc_write.py"
    qms_script.write_text("# stub\n", encoding="utf-8")
    pilot_file = tmp_path / "qms-iqc-pilot.json"
    pilot_file.write_text(
        json.dumps({"pilot_inspectors": {"123127182627604583": {"qms_code": "wyl", "qms_name": "汪燕玲"}}}),
        encoding="utf-8",
    )
    app = _pda_server.SmtPdaApp(
        ops=MagicMock(),
        store=store,
        notifier=MagicMock(),
        commit=True,
    )
    env = {"QMS_IQC_WRITE_SCRIPT": str(qms_script), "QMS_IQC_PILOT_FILE": str(pilot_file)}
    with patch.dict(os.environ, env, clear=False):
        # Primary key lookup passes --supplier-code and omits fuzzy --supplier
        lk_ok = MagicMock(
            returncode=0,
            stdout=json.dumps({
                "ok": True,
                "resolution_status": "ok",
                "items": [{"item_id": 66727, "disabled": False, "template_found": True}],
            }),
            stderr="",
        )
        cr_ok = MagicMock(
            returncode=0,
            stdout=json.dumps({"ok": True, "record_key": "261222001_N11"}),
            stderr="",
        )
        with patch("subprocess.run", side_effect=[lk_ok, cr_ok]) as mock_run:
            res = app.sync_iqc_to_qms(
                inspector_id="wyl",
                item_no="N11CM78M15CAQ",
                supplier_name="云汉芯城（上海）电子科技有限公司*",
                client_no="22373",
                delivery_no="DN-PK",
                po_no="PO-PK",
                qty=200,
                result="pass",
                note="",
                accept_no="2026000101",
                record=1,
            )
            assert res["synced"] is True
            assert "261222001_N11" in res["message"]
            lk_cmd = mock_run.call_args_list[0][0][0]
            assert "--supplier-code" in lk_cmd and "22373" in lk_cmd
            assert "--allow-sku-fallback" in lk_cmd
            assert "--supplier" not in lk_cmd
            cr_cmd = mock_run.call_args_list[1][0][0]
            assert "--allow-supplier-override" not in cr_cmd
            assert cr_cmd[cr_cmd.index("--delivery-no") + 1] == "2026000101"
            assert "原送货单:DN-PK · ERP:2026000101#1" in cr_cmd[cr_cmd.index("--note") + 1]

        # Cross-supplier SKU fallback forwards exact --supplier= and --allow-supplier-override
        lk_fb = MagicMock(
            returncode=0,
            stdout=json.dumps({
                "ok": True,
                "resolution_status": "resolved_sku_fallback",
                "resolved_qms_supplier": "深圳市立创电子商务有限公司",
                "supplier_fallback_used": True,
                "items": [{"item_id": 60040, "sku": "N1SQ1005601AQ", "disabled": False, "template_found": True}],
            }),
            stderr="",
        )
        cr_fb = MagicMock(
            returncode=0,
            stdout=json.dumps({"ok": True, "record_key": "261225001_N1SQ", "supplier_source": "supplier_override_cross_sku"}),
            stderr="",
        )
        with patch("subprocess.run", side_effect=[lk_fb, cr_fb]) as mock_fb:
            res_fb = app.sync_iqc_to_qms(
                inspector_id="wyl",
                item_no="N1SQ1005601AQ",
                supplier_name="深圳市立创电子商务有限公司*",
                client_no="22613",
                delivery_no="2600018",
                po_no="2026003456",
                qty=100,
                result="pass",
                note="",
                accept_no="2026005566",
                record=1,
            )
            assert res_fb["synced"] is True
            assert res_fb["supplier_fallback_used"] is True
            assert res_fb["qms_supplier"] == "深圳市立创电子商务有限公司"
            assert "跨供应商模板复用" in res_fb["message"]
            fb_cr_cmd = mock_fb.call_args_list[1][0][0]
            assert "--allow-supplier-override" in fb_cr_cmd
            assert "--supplier=深圳市立创电子商务有限公司" in fb_cr_cmd
            assert "跨供应商模板复用" in fb_cr_cmd[fb_cr_cmd.index("--note") + 1]

        # Fail-closed on ok=False, unknown status, item_disabled, empty/whitespace supplier, and mismatched SKU
        for bad_payload, exp_reason in (
            ({"ok": False, "resolution_status": "ok", "items": [{"item_id": 60040, "sku": "N1SQ1005601AQ", "disabled": False, "template_found": True}]}, "lookup_rejected"),
            ({"ok": True, "resolution_status": "unexpected_state", "items": [{"item_id": 60040, "sku": "N1SQ1005601AQ", "disabled": False, "template_found": True}]}, "unexpected_state"),
            ({"ok": True, "resolution_status": "item_disabled", "items": []}, "item_disabled"),
            ({"ok": True, "resolution_status": "resolved_sku_fallback", "resolved_qms_supplier": "  ", "items": [{"item_id": 60040, "sku": "N1SQ1005601AQ", "disabled": False, "template_found": True}]}, "missing_item_record"),
            ({"ok": True, "resolution_status": "resolved_sku_fallback", "resolved_qms_supplier": "深圳市立创电子商务有限公司", "items": [{"item_id": 60040, "sku": "OTHER_SKU", "disabled": False, "template_found": True}]}, "multiple_templates"),
            ({"ok": True, "resolution_status": "resolved_sku_fallback", "resolved_qms_supplier": "深圳市立创电子商务有限公司", "items": [{"item_id": 60040, "sku": "N1SQ1005601AQ", "disabled": False, "template_found": True}, {"item_id": 60041, "sku": "N1SQ1005601AQ", "disabled": False, "template_found": True}]}, "multiple_templates"),
        ):
            fake_bad = MagicMock(returncode=0, stdout=json.dumps(bad_payload), stderr="")
            with patch("subprocess.run", return_value=fake_bad) as mock_bad:
                r_bad = app.sync_iqc_to_qms(
                    inspector_id="wyl",
                    item_no="N1SQ1005601AQ",
                    supplier_name="立创",
                    client_no="22613",
                    delivery_no="2600018",
                    po_no="PO",
                    qty=100,
                    result="pass",
                    note="",
                    accept_no="2026005566",
                )
                assert r_bad["synced"] is False and r_bad["reason"] == exp_reason
                assert mock_bad.call_count == 1

        # Fail-closed status mapping
        for status, exp_reason in (
            ("missing_supplier_code", "missing_supplier_code"),
            ("ambiguous_supplier_code", "ambiguous_supplier_code"),
            ("missing_item_record", "missing_item_record"),
            ("share_unreachable", "share_unreachable"),
            ("missing_template", "no_template"),
            ("ambiguous_item_record", "multiple_templates"),
        ):
            fake = MagicMock(
                returncode=0,
                stdout=json.dumps({"ok": True, "resolution_status": status, "candidates": ["甲公司", "乙公司"], "items": []}),
                stderr="",
            )
            with patch("subprocess.run", return_value=fake):
                r = app.sync_iqc_to_qms(
                    inspector_id="wyl",
                    item_no="X1",
                    supplier_name="S1",
                    client_no="99999",
                    delivery_no="DN",
                    po_no="PO",
                    qty=10,
                    result="pass",
                    note="",
                    accept_no="2026000101",
                )
                assert r["synced"] is False and r["reason"] == exp_reason and r.get("message")

    # Store persistence for client_no & qms_sync_json
    store.upsert_iqc_flow_receive(
        accept_no="2026000101",
        record=1,
        item_no="N11CM78M15CAQ",
        client_no="22373",
        supplier_name="云汉芯城（上海）电子科技有限公司*",
        stock_no="PO1",
        stock_xh=1,
        delivery_no="DN1",
        qty=200,
        erp_mode="commit",
        received_by="zly",
    )
    store.update_iqc_flow_qms_sync("2026000101", 1, "commit", {"synced": True, "message": "ok"})
    got = store.get_iqc_flow("2026000101", record=1, erp_mode="commit")
    assert got is not None and got["client_no"] == "22373"
    assert json.loads(got["qms_sync_json"])["synced"] is True


def test_accept_batch_and_receive_batch_under_one_accept_no(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    import pytest

    from services.erp_platform.integration.sksoft import smt_ops as _smt_ops

    def fake_query_batch(jobs: list[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for j in jobs:
            jid = j["id"]
            if jid == "perm":
                out[jid] = {"allowed": True, "noacct": False}
            elif jid == "seq":
                out[jid] = {"cols": ["next_seq"], "rows": [[55]]}
            elif jid.startswith("po_"):
                idx = int(jid.split("_")[1])
                cno = "22373" if idx <= 2 else "99999"
                out[jid] = {
                    "cols": [
                        "stock_no", "stock_xh", "po_status", "line_status",
                        "client_no", "supplier_name", "stock_man", "money_code",
                        "item_no", "item_name", "item_spec", "unit", "price",
                        "po_qty", "delivered_qty",
                    ],
                    "rows": [[
                        f"PO{idx}", idx, "已确认", "进行中",
                        cno, "云汉芯城", "柯尚水", "RMB",
                        f"ITEM-{idx}", f"物料{idx}", "0603", "PCS", 1.5,
                        500, 0,
                    ]],
                }
            elif jid.startswith("pend_"):
                out[jid] = {"cols": ["pend_qty"], "rows": [[0]]}
            elif jid.startswith("dup_"):
                out[jid] = {"cols": ["accept_no", "record", "status"], "rows": []}
        return out

    fake_client = MagicMock()
    fake_client.query_batch.side_effect = fake_query_batch
    captured_sql: list[str] = []

    def fake_commit(sql: str, db: str, note: str, sf: str) -> dict[str, Any]:
        captured_sql.append(sql)
        return {"stdout": "NUVO_SMT_ACCEPT~2026000055~END"}

    ops = _smt_ops.SmtErpOps(client=fake_client, db="newnuvo", warehouse="01", commit_runner=fake_commit)

    # Reject mixed suppliers
    with pytest.raises(_smt_ops.SmtOpsError) as ei_mix:
        ops.accept_batch(
            items=[
                {"stock_no": "PO1", "stock_xh": 1, "qty": 10},
                {"stock_no": "PO2", "stock_xh": 2, "qty": 20},
                {"stock_no": "PO3", "stock_xh": 3, "qty": 30},
            ],
            delivery_no="DN-MIX",
            operator_bh="zly",
            commit=False,
        )
    assert ei_mix.value.code == "mixed_suppliers_blocked"

    # Multi-reel same PO line merges quantities before remaining check & ERP SQL build (#2C)
    merged_dry = ops.accept_batch(
        items=[
            {"stock_no": "PO1", "stock_xh": 1, "qty": 10},
            {"stock_no": "PO1", "stock_xh": 1, "qty": 20},
        ],
        delivery_no="DN-DUP",
        operator_bh="zly",
        commit=False,
    )
    assert merged_dry["line_count"] == 1
    assert merged_dry["reel_count"] == 2
    assert merged_dry["input_count"] == 2
    assert merged_dry["records"][0]["qty"] == 30.0
    assert merged_dry["records"][0]["reel_count"] == 2
    assert merged_dry["sql_preview"].count("INSERT INTO cg_accept_account") == 1

    # Merged quantity exceeding remaining PO qty is blocked
    with pytest.raises(_smt_ops.SmtOpsError) as ei_over:
        ops.accept_batch(
            items=[
                {"stock_no": "PO1", "stock_xh": 1, "qty": 300},
                {"stock_no": "PO1", "stock_xh": 1, "qty": 250},
            ],
            delivery_no="DN-OVER",
            operator_bh="zly",
            commit=False,
        )
    assert ei_over.value.code == "over_delivery_blocked"

    # Valid batch commits 2 merged lines (PO1 has 2 reels) under ONE accept_no with record=1 and record=2
    store = SmtStore(tmp_path / "batch.db")
    notify_done = threading.Event()
    notify_calls: list[dict[str, Any]] = []
    shortage_calls: list[dict[str, Any]] = []

    class _SlowNotifier:
        def notify_receive(self, payload: dict[str, Any]) -> dict[str, Any]:
            notify_calls.append(payload)
            return {"sent": True}

        def notify_shortage_arrival(self, payload: dict[str, Any]) -> dict[str, Any]:
            shortage_calls.append(payload)
            if len(notify_calls) >= 2 and len(shortage_calls) >= 2:
                notify_done.set()
            return {"sent": True}

    fake_client.query_dicts.return_value = [{"row_cnt": 1, "total_gap": 100.0, "sample_order": "MO-1"}]
    app = _pda_server.SmtPdaApp(
        ops=ops,
        store=store,
        notifier=_SlowNotifier(),
        commit=True,
    )
    resp = app.receive_batch({
        "client_tx_id": "tx-batch-merge-1",
        "operator_bh": "zly",
        "delivery_no": "DN-BATCH-1",
        "items": [
            {"stock_no": "PO1", "stock_xh": 1, "qty": 40},
            {"stock_no": "PO1", "stock_xh": 1, "qty": 60},
            {"stock_no": "PO2", "stock_xh": 2, "qty": 200},
        ],
        "notify_dingtalk": True,
    })
    assert resp["ok"] is True
    r = resp["result"]
    assert r["accept_no"] == "2026000055"
    assert r["line_count"] == 2
    assert r["reel_count"] == 3
    assert r["client_no"] == "22373"
    assert r["notify_queued"] is True
    assert r["line_results"][0]["qty"] == 100.0 and r["line_results"][0]["reel_count"] == 2
    assert r["line_results"][0]["dingtalk_notify"] == {"queued": True}
    assert captured_sql and captured_sql[0].count("INSERT INTO cg_accept_account") == 2
    assert notify_done.wait(timeout=3.0)
    assert len(notify_calls) == 2 and len(shortage_calls) == 2
    f1 = store.get_iqc_flow("2026000055", record=1, erp_mode="commit")
    f2 = store.get_iqc_flow("2026000055", record=2, erp_mode="commit")
    assert f1 is not None and f2 is not None
    assert f1["client_no"] == "22373" and f2["client_no"] == "22373"
    assert f1["item_no"] == "ITEM-1" and f2["item_no"] == "ITEM-2"

    # Idempotent replay returns cached result without calling ERP commit or notify again
    captured_sql.clear()
    replay = app.receive_batch({
        "client_tx_id": "tx-batch-merge-1",
        "operator_bh": "zly",
        "delivery_no": "DN-BATCH-1",
        "items": [{"stock_no": "PO1", "stock_xh": 1, "qty": 100}],
    })
    assert replay["ok"] is True and replay.get("idempotent_replay") is True
    assert replay["result"]["accept_no"] == "2026000055"
    assert captured_sql == []
    assert len(notify_calls) == 2


def test_qms_iqc_write_primary_key_lookup_and_disambiguation(tmp_path: Path) -> None:
    import importlib.util
    from unittest.mock import patch

    import pytest
    qms_path = Path(__file__).resolve().parent / "qms_iqc_write.py"
    if not qms_path.exists():
        qms_path = Path(r"D:\work\kustom-qms\qms_iqc_write.py")
    if not qms_path.exists():
        pytest.skip("qms_iqc_write.py not co-located")
    spec = importlib.util.spec_from_file_location("qms_iqc_write_mod", qms_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    map_file = tmp_path / "map.json"
    map_file.write_text(json.dumps({
        "erp_to_qms": {
            "22617": "8001",
            "00300": {"qms_code": "11177", "qms_name": "浙江纳睿科技有限公司"},
        }
    }), encoding="utf-8")

    # 1. Code mapping + disambiguated dict entry (using real SQL column aliases `code`/`name`)
    import argparse
    import contextlib
    import io
    with patch.object(mod, "run_qms_readonly_sql", side_effect=[
        [{"id": 1, "code": "11177", "name": "浙江纳睿科技有限公司"}],
        [{"item_id": 777, "sku": "SKU-X", "item_name": "X", "spec": "", "supplier": "浙江纳睿科技有限公司", "supplier_code": "11177", "category": "集成电路", "disabled": 0}],
    ]), patch.object(mod, "_probe_template_shares", return_value=(True, True)), \
       patch.object(mod, "find_template", return_value=("sku", tmp_path / "SKU-X.txt", ["1"] * 155)):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.cmd_lookup(argparse.Namespace(
                sku="SKU-X", qty=100, supplier="", supplier_code="00300", supplier_code_map=str(map_file)
            ))
        assert rc == 0
        out = json.loads(buf.getvalue())
        assert out["resolution_status"] == "ok" and out["map_used"] is True and out["items"][0]["item_id"] == 777

    # 1b. Unpinned ambiguous supplier code (e.g. 11177 matching >1 distinct names) MUST fail-closed (#1B)
    with patch.object(mod, "run_qms_readonly_sql", side_effect=[
        [{"id": 1, "code": "11177", "name": "浙江纳睿科技有限公司"}, {"id": 2, "code": "11177", "name": "浙江科技有限公司（RoSH）"}],
    ]) as mock_sql:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.cmd_lookup(argparse.Namespace(
                sku="SKU-X", qty=100, supplier="", supplier_code="11177", supplier_code_map=str(map_file)
            ))
        assert rc == 0
        out = json.loads(buf.getvalue())
        assert out["resolution_status"] == "ambiguous_supplier_code"
        assert out["candidates"] == ["浙江纳睿科技有限公司", "浙江科技有限公司（RoSH）"]
        assert out["count"] == 0 and out["items"] == []
        assert mock_sql.call_count == 1  # Never queries 商品表 with OR IN (...)

    # 2. Share unreachable fails explicitly
    with patch.object(mod, "run_qms_readonly_sql", side_effect=[
        [{"id": 3, "code": "22373", "name": "云汉芯城电子科技有限公司"}],
        [{"item_id": 66727, "sku": "N11CM78M15CAQ", "item_name": "IC", "spec": "", "supplier": "云汉芯城电子科技有限公司", "supplier_code": "22373", "category": "集成电路", "disabled": 0}],
    ]), patch.object(mod, "_probe_template_shares", return_value=(False, False)):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.cmd_lookup(argparse.Namespace(
                sku="N11CM78M15CAQ", qty=200, supplier="", supplier_code="22373", supplier_code_map=str(map_file)
            ))
        assert rc == 0
        out = json.loads(buf.getvalue())
        assert out["resolution_status"] == "share_unreachable"

    # 3. Missing supplier code returns missing_supplier_code without fuzzy fallback
    with patch.object(mod, "run_qms_readonly_sql", return_value=[]):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.cmd_lookup(argparse.Namespace(
                sku="N11CM78M15CAQ", qty=200, supplier="", supplier_code="22612", supplier_code_map=str(map_file)
            ))
        assert rc == 0
        out = json.loads(buf.getvalue())
        assert out["resolution_status"] == "missing_supplier_code" and out["count"] == 0


def test_sync_iqc_delivery_no_fallback_and_int32_guard(tmp_path: Path) -> None:
    from unittest.mock import MagicMock, patch
    store = SmtStore(tmp_path / "dn.db")
    qms_script = tmp_path / "qms_iqc_write.py"
    qms_script.write_text("# stub\n", encoding="utf-8")
    pilot_file = tmp_path / "qms-iqc-pilot.json"
    pilot_file.write_text(
        json.dumps({"pilot_inspectors": {"123127182627604583": {"qms_code": "wyl", "qms_name": "汪燕玲"}}}),
        encoding="utf-8",
    )
    app = _pda_server.SmtPdaApp(ops=MagicMock(), store=store, notifier=MagicMock(), commit=True)
    env = {"QMS_IQC_WRITE_SCRIPT": str(qms_script), "QMS_IQC_PILOT_FILE": str(pilot_file)}
    lk_ok = MagicMock(
        returncode=0,
        stdout=json.dumps({"ok": True, "resolution_status": "ok", "items": [{"item_id": 55, "disabled": False, "template_found": True}]}),
        stderr="",
    )
    cr_ok = MagicMock(returncode=0, stdout=json.dumps({"ok": True, "record_key": "261222055_X"}), stderr="")
    with patch.dict(os.environ, env, clear=False):
        # 1. Valid int32 delivery_no is preserved verbatim and note records raw + ERP accept_no#record
        with patch("subprocess.run", side_effect=[lk_ok, cr_ok]) as mock_run:
            r1 = app.sync_iqc_to_qms(
                inspector_id="wyl", item_no="X1", supplier_name="S", client_no="22373",
                delivery_no="90876", po_no="PO1", qty=10, result="pass", note="ok",
                accept_no="2026000099", record=3,
            )
            assert r1["synced"] is True and r1["qms_delivery_no"] == "90876"
            cr_cmd = mock_run.call_args_list[1][0][0]
            assert cr_cmd[cr_cmd.index("--delivery-no") + 1] == "90876"
            assert "原送货单:90876 · ERP:2026000099#3" in cr_cmd[cr_cmd.index("--note") + 1]

        # 2. Overflow (>int32) delivery_no falls back to valid int32 accept_no
        with patch("subprocess.run", side_effect=[lk_ok, cr_ok]) as mock_run:
            r2 = app.sync_iqc_to_qms(
                inspector_id="wyl", item_no="X1", supplier_name="S", client_no="22373",
                delivery_no="9999999999999", po_no="PO1", qty=10, result="pass", note="",
                accept_no="2026000100", record=1,
            )
            assert r2["synced"] is True and r2["qms_delivery_no"] == "2026000100"
            cr_cmd = mock_run.call_args_list[1][0][0]
            assert cr_cmd[cr_cmd.index("--delivery-no") + 1] == "2026000100"
            assert "原送货单:9999999999999 · ERP:2026000100#1" in cr_cmd[cr_cmd.index("--note") + 1]

        # 3. Both non-int32 / empty fail cleanly with invalid_delivery_no (never PDA-SYNC)
        with patch("subprocess.run") as mock_run:
            r3 = app.sync_iqc_to_qms(
                inspector_id="wyl", item_no="X1", supplier_name="S", client_no="22373",
                delivery_no="DN-ABC", po_no="PO1", qty=10, result="pass", note="",
                accept_no="NOT-A-NUM", record=1,
            )
            assert r3["synced"] is False and r3["status"] == "failed" and r3["reason"] == "invalid_delivery_no"
            assert mock_run.call_count == 0


def test_async_iqc_qms_sync_retry_endpoint_and_health(tmp_path: Path) -> None:
    import time
    import urllib.error
    import urllib.request
    from unittest.mock import MagicMock, patch
    store = SmtStore(tmp_path / "async.db")
    ops = MagicMock()
    ops.ping.return_value = {"ok": True, "ms": 1}
    ops.check_accept_line_editable.return_value = {"exists": True, "editable": True, "status": "新单"}
    ops.list_accept_queue.return_value = []
    ops.list_unaudited_1001.return_value = []
    notifier = MagicMock()
    notifier.notify_pass.return_value = {"sent": True}
    notifier.notify_reject.return_value = {"sent": True}
    app = _pda_server.SmtPdaApp(ops=ops, store=store, notifier=notifier, commit=True)

    store.upsert_iqc_flow_receive(
        accept_no="2026000777",
        record=1,
        item_no="ITEM-QMS",
        client_no="22373",
        supplier_name="云汉芯城",
        stock_no="PO777",
        stock_xh=1,
        delivery_no="DN-777",
        qty=50,
        erp_mode="commit",
        received_by="zly",
    )

    gate = threading.Event()
    calls: list[int] = []

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        calls.append(1)
        gate.wait(timeout=3.0)
        if len(calls) == 1:
            return {"synced": False, "status": "failed", "reason": "share_unreachable", "message": "共享不可达"}
        return {"synced": True, "status": "synced", "reason": "", "message": "已生成草稿 261222777_X", "qms_response": {"record_key": "261222777_X"}}

    with patch.object(app, "sync_iqc_to_qms", side_effect=fake_sync):
        t0 = time.monotonic()
        dec = app.iqc_decide({
            "inspector": "wyl",
            "result": "pass",
            "accept_no": "2026000777",
            "record": 1,
            "item_no": "ITEM-QMS",
            "qty": 50,
        })
        elapsed = time.monotonic() - t0
        assert dec["ok"] is True
        assert elapsed < 1.0
        assert dec["result"]["qms_sync"]["status"] == "pending"

        # While pending, /api/health reports pending count == 1 and retry-qms refuses with 409
        tech_dir = tmp_path / "tech"
        cat_dir = tmp_path / "cat"
        tech_dir.mkdir()
        cat_dir.mkdir()
        with patch.dict(os.environ, {"QMS_TECH_TPL_DIR": str(tech_dir), "QMS_CAT_TPL_DIR": str(cat_dir)}, clear=False):
            app._qms_share_cache = None
            h1 = app.health()
            assert h1["qms_shares_ok"] is True
            assert h1["qms_sync_pending_count"] == 1

        code_p, body_p = app.retry_iqc_qms({"accept_no": "2026000777", "record": 1})
        assert code_p == 409 and body_p["code"] == "sync_pending"

        # Release first sync -> transitions to failed
        gate.set()
        for _ in range(50):
            row = store.get_iqc_flow("2026000777", 1, "commit")
            if row and json.loads(row["qms_sync_json"] or "{}").get("status") == "failed":
                break
            time.sleep(0.05)
        q = app.queue()
        assert any(r["accept_no"] == "2026000777" and r["qms_sync"]["status"] == "failed" for r in q["iqc_recent"])

        # HTTP POST /api/iqc/retry-qms succeeds, transitions to synced, second retry returns 409 already_synced
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/iqc/retry-qms",
                data=json.dumps({"accept_no": "2026000777", "record": 1}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                d_ret = json.loads(r.read().decode("utf-8"))
            assert d_ret["ok"] is True and d_ret["qms_sync"]["status"] == "pending"

            for _ in range(50):
                row = store.get_iqc_flow("2026000777", 1, "commit")
                if row and json.loads(row["qms_sync_json"] or "{}").get("status") == "synced":
                    break
                time.sleep(0.05)
            row = store.get_iqc_flow("2026000777", 1, "commit")
            assert row is not None and json.loads(row["qms_sync_json"])["synced"] is True

            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/iqc/retry-qms",
                data=json.dumps({"id": row["id"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req2)
                raise AssertionError("expected HTTP 409")
            except urllib.error.HTTPError as he:
                assert he.code == 409
                err_body = json.loads(he.read().decode("utf-8"))
                assert err_body["code"] == "already_synced"

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health") as hr:
                hd = json.loads(hr.read().decode("utf-8"))
            assert hd["qms_shares_ok"] is True and hd["qms_sync_pending_count"] == 0
        finally:
            srv.shutdown()
            srv.server_close()


def test_list_smt_queue_and_1001_scope_all_vs_smt() -> None:
    from services.erp_platform.integration.sksoft.smt_ops import SmtErpOps

    captured_sqls: list[str] = []

    class _RecordingClient:
        def query_dicts(self, sql: str, max_rows: int = 200) -> list[dict[str, Any]]:
            captured_sqls.append(sql)
            return []

        def query_batch(self, jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
            for j in jobs:
                if j["id"] == "q":
                    captured_sqls.append(j["sql"])
            return {j["id"]: {"ok": True, "columns": [], "rows": []} for j in jobs}

    ops = SmtErpOps(client=_RecordingClient())  # type: ignore[arg-type]
    ops.list_smt_queue(days=14)
    ops.list_unaudited_1001_smt(days=14)
    assert len(captured_sqls) == 2
    assert "LIKE 'N1S%'" not in captured_sqls[0]
    assert "LIKE 'N1S%'" not in captured_sqls[1]
    assert "a.store_no" in captured_sqls[0]

    captured_sqls.clear()
    ops.list_smt_queue(days=14, smt_only=True)
    ops.list_unaudited_1001_smt(days=14, smt_only=True)
    assert "LIKE 'N1S%'" in captured_sqls[0]
    assert "LIKE 'N1S%'" in captured_sqls[1]


def test_commit_iqc_decide_never_silently_creates_drill_rows(tmp_path: Path) -> None:
    store = SmtStore(str(tmp_path / "pda.sqlite3"))
    store.upsert_iqc_flow_receive(
        accept_no="2026005492",
        record=1,
        item_no="N1J204M1620AQ",
        client_no="22373",
        supplier_name="云汉芯城（上海）电子科技有限公司*",
        stock_no="2026003446",
        stock_xh=5,
        delivery_no="2600003",
        qty=2000,
        erp_mode="commit",
        received_by="wly",
    )

    class _NonSmtQueueOps(StubOps):
        def __init__(self) -> None:
            super().__init__()
            self.last_smt_only: bool | None = None

        def list_smt_queue(
            self,
            status_filter: Any = None,
            days: int = 30,
            limit: int = 200,
            smt_only: bool = False,
        ) -> list[dict[str, Any]]:
            self.last_smt_only = smt_only
            if smt_only:
                return []
            return [
                {
                    "accept_no": "2026005492",
                    "record": 1,
                    "item_no": "N1J204M1620AQ",
                    "item_name": "二极管(内置双二极管)",
                    "item_spec": "MUR1620CTRG",
                    "client_no": "22373",
                    "supplier_name": "云汉芯城（上海）电子科技有限公司*",
                    "stock_no": "2026003446",
                    "stock_xh": 5,
                    "delivery_no": "2600003",
                    "amount": 2000,
                    "should_amount": 2000,
                    "status": "新单",
                    "stage": "pending_iqc",
                }
            ]

        def list_unaudited_1001_smt(
            self,
            days: int = 30,
            limit: int = 100,
            smt_only: bool = False,
        ) -> list[dict[str, Any]]:
            return []

    ops = _NonSmtQueueOps()
    isolated_notifier = _pda_server.DingTalkIqcNotifier(
        targets_file=str(tmp_path / "no-iqc-notify-targets.json"),
        pilot_env_file=str(tmp_path / "no-pilot-env.json"),
    )
    app = SmtPdaApp(ops=ops, store=store, commit=True, notifier=isolated_notifier, erp_iqc_sync=False)

    # 1. queue() defaults to scope='all' (smt_only=False) so non-SMT item appears natively without extra_accept_nos patch
    q = app.queue(days=14)
    assert q["scope"] == "all"
    assert ops.last_smt_only is False
    assert any(r["accept_no"] == "2026005492" and r["item_no"] == "N1J204M1620AQ" for r in q["pending_iqc"])

    q_smt = app.queue(days=14, scope="smt")
    assert q_smt["scope"] == "smt"
    assert ops.last_smt_only is True
    assert q_smt["pending_iqc"] == []

    # 2. Missing accept_no with 0 pending matches fails closed (no DRILL- row created)
    miss = app.iqc_decide({"inspector": "wyl", "result": "pass", "accept_no": "", "item_no": "UNKNOWN-NONSMT", "qty": 10})
    assert miss["ok"] is False and miss["code"] == "missing_accept_no"
    assert store.list_iqc_flow(erp_mode="dry_run", limit=20) == []

    # 3. Missing accept_no with unique pending match auto-binds real accept_no and commits
    from unittest.mock import patch

    with patch.object(app, "sync_iqc_to_qms", return_value={"synced": False, "status": "skipped", "reason": "missing_item_record", "message": "缺少档案"}):
        ok_res = app.iqc_decide({"inspector": "wyl", "result": "pass", "accept_no": "", "item_no": "N1J204M1620AQ", "qty": 0})
    assert ok_res["ok"] is True
    assert ok_res["result"]["accept_no"] == "2026005492"
    assert ok_res["result"]["dingtalk_notify"]["sent"] is False
    committed = store.get_iqc_flow("2026005492", 1, "commit")
    assert committed is not None and committed["qc_result"] == "pass"
    assert store.list_iqc_flow(erp_mode="dry_run", limit=20) == []


def test_putaway_qty_exact_adjust_split_and_po_cap(tmp_path: Path) -> None:
    import time

    from services.erp_platform.integration.sksoft.smt_ops import SmtErpOps, SmtOpsError

    def _make_ops(
        *,
        status: str = "新单",
        check_result: str = "n",
        amount: float = 0.0,
        should_amount: float = 100.0,
        po_qty: float = 120.0,
        po_delivered: float = 0.0,
        other_open: float = 0.0,
        split_stdout: str = "",
    ) -> SmtErpOps:
        class _FakeClient:
            def query_batch(self, jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
                out: dict[str, dict[str, Any]] = {}
                for j in jobs:
                    jid = j["id"]
                    if jid == "perm":
                        out[jid] = {"ok": True, "allowed": True, "noacct": False}
                    elif jid == "op":
                        out[jid] = {"ok": True, "cols": ["yhbh", "yhmc"], "rows": [["zly", "赵利燕"]]}
                    elif jid == "acc":
                        out[jid] = {
                            "ok": True,
                            "cols": [
                                "accept_no", "record", "client_no", "stock_no", "stock_xh",
                                "item_no", "price", "should_amount", "fact_amount", "refuse_amount",
                                "amount", "money", "status", "check_result", "check_man",
                                "check_date", "check_info", "acc_remark", "delivery_no",
                                "supplier_name", "dept_no", "stock_man", "po_qty", "po_delivered_qty",
                            ],
                            "rows": [[
                                "2026005500", 1, "22373", "2026003999", 2,
                                "N1S2FR10700BQ", 1.5, should_amount, should_amount, 0.0,
                                amount, round(1.5 * (amount or should_amount), 2), status, check_result,
                                "汪燕玲", "2026-12-23 09:00:00", "IQC合格", "", "DN5500",
                                "云汉芯城", "0111", "柯尚水", po_qty, po_delivered,
                            ]],
                        }
                    elif jid == "dup1001":
                        out[jid] = {"ok": True, "cols": ["id", "plan_xh", "status"], "rows": []}
                    elif jid == "seq":
                        out[jid] = {"ok": True, "cols": ["next_seq"], "rows": [[6200]]}
                return out

            def query_dicts(self, sql: str, max_rows: int = 200) -> list[dict[str, Any]]:
                if "kc_kczz" in sql:
                    return [{"item_no": "N1S2FR10700BQ", "location": "1-12-1-3-05", "amount_now": 10.0}]
                if "other_open" in sql:
                    return [{"other_open": other_open}]
                return []

        def _fake_smt_runner(cmd: str, payload: dict[str, Any], db: str, note: str, sf: str) -> dict[str, Any]:
            stdout = "NUVO_SMT_1001~s202606200~END\n" + split_stdout
            return {"ok": True, "stdout": stdout, "stderr": "", "rc": 0}

        return SmtErpOps(client=_FakeClient(), smt_runner=_fake_smt_runner)  # type: ignore[arg-type]

    # 1. Exact putaway works unchanged with zero extra reason
    ops1 = _make_ops(status="可入库", check_result="y", amount=100.0, should_amount=100.0, po_qty=100.0)
    r1 = ops1.accept_to_1001("2026005500", [1], {1: "1-12-1-3-05"}, "zly", qty_map={1: 100.0})
    assert r1["ok"] is True and r1["qty_mode"] == "exact" and r1["qty_changed"] is False and r1["qty"] == 100.0

    # 2. 新单 (A) increase within PO cap succeeds and carries reason
    ops2 = _make_ops(status="新单", check_result="n", amount=0.0, should_amount=100.0, po_qty=120.0)
    r2 = ops2.accept_to_1001(
        "2026005500", [1], {1: "1-12-1-3-05"}, "zly",
        allow_local_iqc_pass=True, iqc_inspector="汪燕玲",
        qty_map={1: 115.0}, qty_mode="adjust", qty_reason="实点多15颗",
    )
    assert r2["ok"] is True and r2["qty_mode"] == "adjust" and r2["qty"] == 115.0 and r2["qty_changed"] is True
    assert r2["smt_payload"]["lines"][0]["amount"] == 115.0

    # 3. 新单 (A) increase above PO cap blocked (including other_open)
    ops3 = _make_ops(status="新单", check_result="n", amount=0.0, should_amount=100.0, po_qty=120.0, po_delivered=10.0, other_open=5.0)
    try:
        ops3.accept_to_1001(
            "2026005500", [1], {1: "1-12-1-3-05"}, "zly",
            allow_local_iqc_pass=True, qty_map={1: 106.0}, qty_mode="adjust", qty_reason="超单测试",
        )
        raise AssertionError("expected over_po_qty_blocked")
    except SmtOpsError as exc:
        assert exc.code == "over_po_qty_blocked"

    # 4. 可入库 (B) increase blocked with exceeds_iqc_pass_qty
    ops4 = _make_ops(status="可入库", check_result="y", amount=100.0, should_amount=100.0, po_qty=200.0)
    try:
        ops4.accept_to_1001(
            "2026005500", [1], {1: "1-12-1-3-05"}, "zly",
            qty_map={1: 105.0}, qty_mode="adjust", qty_reason="试图超检",
        )
        raise AssertionError("expected exceeds_iqc_pass_qty")
    except SmtOpsError as exc:
        assert exc.code == "exceeds_iqc_pass_qty"

    # 5. 可入库 (B) reduce requires reason; with reason commits & notifies IQC/buyer asynchronously
    ops5 = _make_ops(status="可入库", check_result="y", amount=100.0, should_amount=100.0, po_qty=100.0)
    try:
        ops5.accept_to_1001("2026005500", [1], {1: "1-12-1-3-05"}, "zly", qty_map={1: 80.0}, qty_mode="adjust", qty_reason="")
        raise AssertionError("expected qty_reason_required")
    except SmtOpsError as exc:
        assert exc.code == "qty_reason_required"

    notify_ev = threading.Event()
    notify_seen: list[dict[str, Any]] = []

    class _AdjNotifier:
        def notify_putaway_qty_change(self, info: dict[str, Any]) -> dict[str, Any]:
            notify_seen.append(info)
            notify_ev.set()
            return {"sent": True}

    store5 = SmtStore(tmp_path / "adj.db")
    store5.upsert_iqc_flow_receive(
        accept_no="2026005500", record=1, item_no="N1S2FR10700BQ",
        client_no="22373", supplier_name="云汉芯城", stock_no="2026003999",
        stock_xh=2, delivery_no="DN5500", qty=100.0, erp_mode="commit", received_by="zly",
    )
    store5.record_iqc_decision(accept_no="2026005500", record=1, result="pass", inspector="汪燕玲", item_no="N1S2FR10700BQ", qty=100.0, erp_mode="commit")
    app5 = SmtPdaApp(ops=ops5, store=store5, commit=True, notifier=_AdjNotifier())
    p5 = app5.putaway({
        "operator_bh": "zly", "accept_no": "2026005500", "record": 1,
        "location": "1-12-1-3-05", "qty": 80.0, "qty_mode": "adjust", "qty_reason": "抽检少20",
    })
    assert p5["ok"] is True and p5["result"]["qty"] == 80.0
    assert "refuse_amount = ISNULL(refuse_amount, 0) + 20" in p5["result"]["sql_preview"]
    assert notify_ev.wait(timeout=2.0)
    assert notify_seen[0]["orig_amount"] == 100.0 and notify_seen[0]["qty"] == 80.0 and notify_seen[0]["buyer"] == "柯尚水"

    # 6. Scenario 3 split creates child row in SQL & inserts ready_putaway remainder into local store
    ops6 = _make_ops(
        status="可入库", check_result="y", amount=100.0, should_amount=100.0, po_qty=100.0,
        split_stdout="NUVO_SMT_SPLIT~2~END\n",
    )
    store6 = SmtStore(tmp_path / "split.db")
    store6.upsert_iqc_flow_receive(
        accept_no="2026005500", record=1, item_no="N1S2FR10700BQ",
        client_no="22373", supplier_name="云汉芯城", stock_no="2026003999",
        stock_xh=2, delivery_no="DN5500", qty=100.0, erp_mode="commit", received_by="zly",
    )
    store6.record_iqc_decision(accept_no="2026005500", record=1, result="pass", inspector="汪燕玲", item_no="N1S2FR10700BQ", qty=100.0, erp_mode="commit")
    app6 = SmtPdaApp(ops=ops6, store=store6, commit=True, notifier=_AdjNotifier())
    p6 = app6.putaway({
        "operator_bh": "zly", "accept_no": "2026005500", "record": 1,
        "location": "1-12-1-3-05", "qty": 60.0, "qty_mode": "split",
    })
    assert p6["ok"] is True
    assert p6["result"]["split_record"] == 2 and p6["result"]["split_remainder"] == 40.0
    assert "INSERT INTO cg_accept_account" in p6["result"]["sql_preview"]
    child = store6.get_iqc_flow("2026005500", 2, "commit")
    assert child is not None and child["stage"] == "ready_putaway" and child["qty"] == 40.0 and child["qc_result"] == "pass"
    # Verify split notifies NOT sent (split is normal staged putaway, not discrepancy)
    time.sleep(0.05)
    assert len(notify_seen) == 1


def test_over_po_block_auto_logs_exception_and_notifies_buyer(tmp_path: Path) -> None:
    from unittest.mock import patch
    SmtOpsError = _pda_server.SmtOpsError

    buyer_ev = threading.Event()
    buyer_calls: list[dict[str, Any]] = []
    group_calls: list[dict[str, Any]] = []

    class _OverPoNotifier:
        def notify_over_po_buyer(self, info: dict[str, Any]) -> dict[str, Any]:
            buyer_calls.append(info)
            buyer_ev.set()
            return {"sent": True, "at_name": info.get("buyer") or "柯尚水"}

        def notify_exception(self, info: dict[str, Any]) -> dict[str, Any]:
            group_calls.append(info)
            return {"sent": True}

    class _OverPoOps(StubOps):
        def accept_to_1001(self, accept_no, records, location_map, operator_bh, dj_no="", **kw):
            raise SmtOpsError(
                "over_po_qty_blocked",
                "超出采购订单数量上限！最多允许 100（当前 120）",
                {
                    "po_no": "2026003999",
                    "po_xh": 2,
                    "item_no": "N1S2FR10700BQ",
                    "supplier_name": "云汉芯城",
                    "buyer": "杨建芳",
                    "accept_no": accept_no,
                    "delivery_no": "DN5500",
                    "max_allowed": 100.0,
                    "requested_qty": 120.0,
                },
            )

    store = SmtStore(tmp_path / "over_po.db")
    app = SmtPdaApp(ops=_OverPoOps(), store=store, commit=True, notifier=_OverPoNotifier())

    r1 = app.putaway({
        "operator_bh": "zly", "accept_no": "2026005500", "record": 1,
        "location": "1-12-1-3-05", "qty": 120.0, "qty_mode": "adjust", "qty_reason": "超单测试",
    })
    assert r1["ok"] is False and r1["code"] == "over_po_qty_blocked"
    assert r1["exception_id"] and r1["notified_buyer"] == "杨建芳"
    assert buyer_ev.wait(timeout=2.0)
    assert buyer_calls[0]["buyer"] == "杨建芳" and buyer_calls[0]["max_allowed"] == 100.0 and buyer_calls[0]["requested_qty"] == 120.0
    # Dedup on repeated submission -> still 1 exception row
    r2 = app.putaway({
        "operator_bh": "zly", "accept_no": "2026005500", "record": 1,
        "location": "1-12-1-3-05", "qty": 120.0, "qty_mode": "adjust", "qty_reason": "超单测试",
    })
    assert r2["exception_id"] == r1["exception_id"]
    exs = store.list_exceptions(ex_type="short_over")
    assert len(exs) == 1
    assert exs[0]["expected_qty"] == 100.0 and exs[0]["actual_qty"] == 120.0 and exs[0]["po_no"] == "2026003999#2"

    # Unit check DingTalkIqcNotifier.notify_over_po_buyer fallback to 柯尚水
    cfg_path = tmp_path / "targets.json"
    env_path = tmp_path / "env.json"
    cfg_path.write_text(json.dumps({
        "enabled": True,
        "notify_on_dry_run": True,
        "exception_fallback_buyer": "柯尚水",
        "buyer_directory": {"柯尚水": {"dept": "采购部", "userId": "u-kss"}},
    }, ensure_ascii=False), encoding="utf-8")
    env_path.write_text(json.dumps({"DWS_CLIENT_ID": "cid", "DWS_CLIENT_SECRET": "sec"}), encoding="utf-8")
    ntf = _pda_server.DingTalkIqcNotifier(targets_file=str(cfg_path), pilot_env_file=str(env_path))
    with patch.object(ntf, "_send_markdown", return_value={"sent": True, "recipient_names": ["柯尚水"]}) as mock_send:
        fb = ntf.notify_over_po_buyer({"mode": "commit", "buyer": "不存在采购员", "item_no": "X1", "max_allowed": 10, "requested_qty": 12})
    assert fb["sent"] is True and fb["at_name"] == "柯尚水" and fb["used_fallback"] is True
    assert mock_send.call_args.args[0][0]["userId"] == "u-kss"


def test_arrival_diff_xlsx_and_csv_match_zly_template(tmp_path: Path) -> None:
    import io

    openpyxl = pytest.importorskip("openpyxl")

    store = SmtStore(tmp_path / "diff.db")
    ex1 = store.create_exception(
        ex_type="short_over",
        item_no="N1RX2110332AQ",
        item_name="线绕电阻",
        po_no="2026003285#3",
        accept_no="2026005501",
        delivery_no="2407127",
        supplier_name="供应商A",
        buyer="杨建芳",
        expected_qty=500.0,
        actual_qty=600.0,
        detail="超订单余量拦截",
        operator_bh="zly",
    )
    store.resolve_exception(ex1["id"], "杨建芳", "退厂家")
    store.create_exception(
        ex_type="no_po",
        item_no="N1R9SL325R0AQ",
        item_name="热敏电阻",
        po_no="",
        delivery_no="2407111",
        buyer="叶贵桃",
        expected_qty=0.0,
        actual_qty=300.0,
        detail="无单到货",
        operator_bh="zly",
    )
    # Non-arrival exception (qc_reject) excluded from 到货差异表
    store.create_exception(ex_type="qc_reject", item_no="SKIP", detail="不合格")

    # XLSX export verification
    raw_xlsx = store.export_arrival_diff_xlsx()
    wb = openpyxl.load_workbook(io.BytesIO(raw_xlsx))
    assert len(wb.sheetnames) == 1
    ws = wb[wb.sheetnames[0]]
    assert "A1:J1" in [str(r) for r in ws.merged_cells.ranges]
    assert str(ws.cell(1, 1).value).endswith("月份订单到货差异明细表")
    headers = [ws.cell(2, c).value for c in range(1, 11)]
    assert headers == ["日期", "单据号", "订单号", "物料编号", "物料名称", "采购员", "到货数量", "订单差异数", "后续订单", "采购员处理意见"]
    assert ws.max_row == 4
    r3 = [ws.cell(3, c).value for c in range(1, 11)]
    assert r3[1] == "2407127" and r3[2] == "2026003285" and r3[3] == "N1RX2110332AQ" and r3[4] == "线绕电阻"
    assert r3[5] == "杨建芳" and r3[6] == 600 and r3[7] == 100 and r3[9] == "退厂家"
    r4 = [ws.cell(4, c).value for c in range(1, 11)]
    assert r4[1] == "2407111" and r4[2] in (None, "") and r4[5] == "叶贵桃" and r4[6] == 300 and r4[7] == 300

    # CSV BOM + exact 10 columns
    csv_txt = store.export_arrival_diff_csv()
    assert csv_txt.startswith("\ufeff日期,单据号,订单号,物料编号,物料名称,采购员,到货数量,订单差异数,后续订单,采购员处理意见")
    assert "2026003285,N1RX2110332AQ,线绕电阻,杨建芳,600,100,,退厂家" in csv_txt


def test_qms_pending_lease_recovery_and_attempt_guard(tmp_path: Path) -> None:
    import time
    from unittest.mock import MagicMock, patch

    store = SmtStore(tmp_path / "lease.db")
    store.upsert_iqc_flow_receive(
        accept_no="2026009100", record=1, item_no="N1S2FR10700BQ",
        client_no="22373", supplier_name="云汉芯城", stock_no="PO9100",
        stock_xh=1, delivery_no="DN9100", qty=50, erp_mode="commit", received_by="zly",
    )
    store.record_iqc_decision(
        accept_no="2026009100", record=1, result="pass", inspector="汪燕玲",
        item_no="N1S2FR10700BQ", qty=50, erp_mode="commit",
    )
    # Simulate deadlocked pending record whose lease already expired
    store.update_iqc_flow_qms_sync("2026009100", 1, "commit", {
        "status": "pending",
        "synced": False,
        "attempt_id": "old-attempt",
        "started_at": "2026-01-01T00:00:00",
        "lease_expires_at": time.time() - 10,
    })
    assert store.count_pending_qms_sync("commit") == 1

    # Stale attempt MUST NOT overwrite newer attempt
    store.update_iqc_flow_qms_sync("2026009100", 1, "commit", {
        "status": "pending",
        "synced": False,
        "attempt_id": "new-attempt",
        "lease_expires_at": time.time() - 5,
    })
    wrote = store.update_iqc_flow_qms_sync_if_attempt(
        "2026009100", 1, "commit", "old-attempt", {"status": "synced", "synced": True}
    )
    assert wrote is False

    # Startup automatically recovers expired pending row (breaks restart deadlock)
    ops = MagicMock()
    ops.ping.return_value = {"ok": True, "ms": 1}
    app = SmtPdaApp(ops=ops, store=store, commit=True)
    try:
        assert store.count_pending_qms_sync("commit") == 0
        row = store.get_iqc_flow("2026009100", 1, "commit")
        assert row is not None and json.loads(row["qms_sync_json"])["reason"] == "lease_expired_recovered"

        # retry_iqc_qms also recovers expired lease directly on demand
        store.update_iqc_flow_qms_sync("2026009100", 1, "commit", {
            "status": "pending",
            "synced": False,
            "attempt_id": "expired-2",
            "lease_expires_at": time.time() - 1,
        })
        with patch.object(app, "sync_iqc_to_qms", return_value={"synced": True, "status": "synced", "message": "ok"}):
            code, body = app.retry_iqc_qms({"accept_no": "2026009100", "record": 1})
            assert code == 200 and body["ok"] is True
            assert body["qms_sync"]["attempt_id"] != "expired-2"
            assert body["qms_sync"]["lease_expires_at"] > time.time()
            for _ in range(40):
                r2 = store.get_iqc_flow("2026009100", 1, "commit")
                if r2 and r2["qms_sync_status"] == "synced":
                    break
                time.sleep(0.05)
            r2 = store.get_iqc_flow("2026009100", 1, "commit")
            assert r2 is not None and r2["qms_sync_status"] == "synced"
    finally:
        app.close()


def test_store_concurrency_wal_once_readonly_barcode_prefix_and_csv(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    db_path = tmp_path / "conc.db"
    store = SmtStore(str(db_path))

    # 1. find_barcode is pure read-only (no hit_count increment)
    store.learn_barcode("RAW-ABC", "ITEM-1", item_name="Test")
    b1 = store.find_barcode("RAW-ABC")
    b2 = store.find_barcode("RAW-ABC")
    assert b1 is not None and b2 is not None
    assert b1["hit_count"] == 1 and b2["hit_count"] == 1

    # 2. create_exception concurrent dedup raises zero IntegrityError
    def _mk_ex(_: int) -> int:
        return int(store.create_exception(ex_type="no_po", detail="dup", dedup_key="dk-race-1")["id"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = list(pool.map(_mk_ex, range(12)))
    assert len(set(ids)) == 1

    # 3. next_drill_accept_no concurrent generation produces strictly unique sequence numbers
    with ThreadPoolExecutor(max_workers=6) as pool:
        drill_nos = list(pool.map(lambda _: store.next_drill_accept_no(), range(12)))
    assert len(set(drill_nos)) == 12

    # 4. resolve_exceptions_by_dedup_prefix does true escaped prefix match
    store.create_exception(ex_type="qc_reject", detail="a", dedup_key="pref_x:1")
    store.create_exception(ex_type="qc_reject", detail="b", dedup_key="pref_x:2")
    store.create_exception(ex_type="qc_reject", detail="c", dedup_key="prefAx:3")  # '_' must NOT act as wildcard!
    n_res = store.resolve_exceptions_by_dedup_prefix("pref_x:", "汪燕玲", "批量复判")
    assert n_res == 2
    open_keys = [e["dedup_key"] for e in store.list_exceptions(status="open")]
    assert "prefAx:3" in open_keys and "pref_x:1" not in open_keys

    # 5. export_exceptions_csv paginates cleanly with zero silent truncation
    for i in range(6):
        store.create_exception(ex_type="loc_or_label", detail=f"row-{i}")
    csv_txt = store.export_exceptions_csv(batch_size=2)
    lines = [ln for ln in csv_txt.splitlines() if ln.strip()]
    # 1 header + 1 (dedup race) + 3 (prefix) + 6 = 11 rows
    assert len(lines) == 11
    assert "采购员" in lines[0] and "后续订单" in lines[0]

    # 6. _conn() does not re-run PRAGMA journal_mode=WAL
    import inspect

    assert "journal_mode" not in inspect.getsource(SmtStore._conn)
    assert "journal_mode=WAL" in inspect.getsource(SmtStore._init_schema)


def test_outbox_backoff_retry_and_dead_letter(tmp_path: Path) -> None:
    import time

    store = SmtStore(str(tmp_path / "ob.db"))
    attempts = {"n": 0}

    class _FlakyNotifier:
        def notify_putaway_qty_change(self, payload: dict[str, Any]) -> dict[str, Any]:
            attempts["n"] += 1
            if attempts["n"] < 2:
                return {"sent": False, "error": "temporary_503"}
            return {"sent": True}

    app = SmtPdaApp(ops=StubOps(), store=store, commit=False, notifier=_FlakyNotifier())
    try:
        ev = store.enqueue_outbox_event("putaway_qty_change_notify", {"item_no": "X1"}, max_attempts=3)
        assert ev["queued"] is True and ev["id"] is not None
        assert app.process_outbox_once() == 1
        st1 = store.list_outbox_events()[0]
        assert st1["status"] == "pending" and st1["attempts"] == 1 and "temporary_503" in st1["last_error"]
        # Force retry due immediately
        with store.transaction() as conn:
            conn.execute("UPDATE outbox_events SET next_retry_at = ? WHERE id = ?", (time.time() - 1, ev["id"]))
        assert app.process_outbox_once() == 1
        st2 = store.list_outbox_events()[0]
        assert st2["status"] == "sent" and st2["attempts"] == 2

        # Exhausted max_attempts moves event to dead
        ev2 = store.enqueue_outbox_event("receive_notify", {"item_no": "DEAD"}, max_attempts=1)
        class _AlwaysFail:
            def notify_receive(self, payload: dict[str, Any]) -> dict[str, Any]:
                raise RuntimeError("boom-perm")
        app2 = SmtPdaApp(ops=StubOps(), store=store, commit=False, notifier=_AlwaysFail())
        try:
            assert app2.process_outbox_once() == 1
            dead = [e for e in store.list_outbox_events() if e["id"] == ev2["id"]][0]
            assert dead["status"] == "dead" and "boom-perm" in dead["last_error"]
        finally:
            app2.close()
    finally:
        app.close()


def test_arrival_diff_closed_loop_buyer_followup_summary_and_daily_push(tmp_path: Path) -> None:
    import io
    import subprocess
    import sys

    openpyxl = pytest.importorskip("openpyxl")

    store = SmtStore(str(tmp_path / "loop.db"))

    class _BuyerOps(StubOps):
        def resolve_buyer(self, stock_no="", accept_no="", record=1, item_no=""):
            return "叶贵桃"

    app = SmtPdaApp(ops=_BuyerOps(), store=store, commit=False)
    try:
        # 1. receive() with log_short_over=True resolves and persists buyer
        r_recv = app.receive({
            "client_tx_id": "tx-so-buyer",
            "operator_bh": "zly",
            "stock_no": "2026003198",
            "stock_xh": 1,
            "qty": 900,
            "expected_qty": 1000,
            "log_short_over": True,
            "delivery_no": "DN-SO-1",
            "notify_dingtalk": False,
        })
        assert r_recv["ok"] is True
        exs = store.list_exceptions(ex_type="short_over")
        assert len(exs) == 1 and exs[0]["buyer"] == "叶贵桃"
        ex_id = exs[0]["id"]

        # 2. HTTP /api/exceptions/update + /summary + followup_po in XLSX/CSV
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/exceptions/update",
                data=json.dumps({
                    "id": ex_id,
                    "buyer": "杨建芳",
                    "followup_po": "PO20269999",
                    "resolve_note": "已下补单",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                upd = json.loads(resp.read().decode("utf-8"))
            assert upd["ok"] is True and upd["exception"]["followup_po"] == "PO20269999"

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/exceptions/arrival-diff/summary") as resp:
                summ = json.loads(resp.read().decode("utf-8"))
            assert summ["ok"] is True and summ["today_count"] == 1 and summ["month_count"] == 1
            assert summ["today_rows"][0]["followup_po"] == "PO20269999"
            assert summ["month_by_buyer"]["杨建芳"] == 1

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/exceptions/arrival-diff.xlsx") as resp:
                wb = openpyxl.load_workbook(io.BytesIO(resp.read()))
            ws = wb[wb.sheetnames[0]]
            assert ws.cell(3, 9).value == "PO20269999"
            assert ws.cell(3, 10).value == "已下补单"
        finally:
            srv.shutdown()
            srv.server_close()

        # 3. scripts/ops/push_arrival_diff_daily.py --dry-run (default robot transport, hermetic fallback)
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "push_arrival_diff_daily.py"
        out_dir = tmp_path / "reports"
        missing_targets = tmp_path / "no-targets.json"
        proc = subprocess.run(
            [
                sys.executable, str(script_path),
                "--db", str(tmp_path / "loop.db"),
                "--targets-file", str(missing_targets),
                "--output-dir", str(out_dir),
                "--dry-run",
            ],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        payload = json.loads(proc.stdout)
        assert payload["ok"] is True and payload["dry_run"] is True
        assert payload["transport"] == "robot"
        assert payload["target"] == "015362621635481857"
        assert len(payload["recipients"]) == 1
        assert Path(payload["xlsx_path"]).is_file() and payload["xlsx_bytes"] > 0
        assert "PO20269999" in payload["markdown"]

        # 3b. --targets-file resolves Zhao Liyan + purchasing dept only (deduped)
        targets_file = tmp_path / "iqc-notify-targets.json"
        targets_file.write_text(json.dumps({
            "recipients": [
                {"dept": "仓库", "name": "赵利燕", "userId": "015362621635481857"},
                {"dept": "采购部", "name": "柯尚水", "userId": "014816034226327945"},
                {"dept": "总经理", "name": "马凌良", "userId": "021928301638672783"},
            ],
            "buyer_directory": {
                "杨建芳": {"dept": "采购部", "name": "杨建芳", "userId": "032061211026226785"},
                "柯尚水": {"dept": "采购部", "name": "柯尚水", "userId": "014816034226327945"},
                "叶贵桃": {"dept": "采购部", "name": "叶贵桃", "userId": "123545315221803044"},
                "翁杏娟": {"dept": "采购部", "name": "翁杏娟", "userId": "076151555432272433"},
                "蔡丽娟": {"dept": "外贸助理", "name": "蔡丽娟", "userId": "130626685533395811"},
                "徐理杰": {"dept": "业务副总", "name": "徐理杰", "userId": "183464445124457146"},
            },
        }, ensure_ascii=False), encoding="utf-8")
        proc_t = subprocess.run(
            [
                sys.executable, str(script_path),
                "--db", str(tmp_path / "loop.db"),
                "--targets-file", str(targets_file),
                "--output-dir", str(out_dir),
                "--dry-run",
            ],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        assert proc_t.returncode == 0, proc_t.stderr or proc_t.stdout
        pt = json.loads(proc_t.stdout)
        rec_names = [r["name"] for r in pt["recipients"]]
        assert rec_names == ["赵利燕", "杨建芳", "柯尚水", "叶贵桃", "翁杏娟"]
        assert "请仓库与采购部相关同事查收" in pt["markdown"]

        # 3c. Explicit --target isolates to single user even when --targets-file is provided
        proc_iso = subprocess.run(
            [
                sys.executable, str(script_path),
                "--db", str(tmp_path / "loop.db"),
                "--targets-file", str(targets_file),
                "--target", "286629500638725728",
                "--target-name", "马天泽",
                "--output-dir", str(out_dir),
                "--dry-run",
            ],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        assert proc_iso.returncode == 0, proc_iso.stderr or proc_iso.stdout
        p_iso = json.loads(proc_iso.stdout)
        assert [r["userId"] for r in p_iso["recipients"]] == ["286629500638725728"]

        # 3d. Legacy --transport dws preserves dws_commands contract
        proc_dws = subprocess.run(
            [
                sys.executable, str(script_path),
                "--transport", "dws",
                "--db", str(tmp_path / "loop.db"),
                "--targets-file", str(missing_targets),
                "--output-dir", str(out_dir),
                "--dry-run",
            ],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        assert proc_dws.returncode == 0, proc_dws.stderr or proc_dws.stdout
        p_dws = json.loads(proc_dws.stdout)
        assert p_dws["transport"] == "dws"
        assert p_dws["target_flag"] == "--user"
        dws_exe = p_dws["dws_bin"] or "dws"
        assert p_dws["dws_commands"][0][:8] == [
            dws_exe, "chat", "+messages-send", "--identity", "user",
            "--user", "015362621635481857", "--title",
        ]
        cmd_file = p_dws["dws_commands"][1]
        assert cmd_file[:6] == [
            dws_exe, "chat", "+messages-send", "--identity", "user", "--user",
        ]
        file_arg = cmd_file[cmd_file.index("--file") + 1]
        assert file_arg.startswith("./arrival_diff_") and file_arg.endswith(".xlsx")
        assert "--wait-delivery" not in cmd_file
        assert "--yes" in cmd_file

        # 3e. Verify robot OpenAPI chain (accessToken -> media/upload -> sampleMarkdown + sampleFile),
        #     token redaction, arrival_diff_recipients override, and legacy dws helpers
        import importlib.util
        from unittest.mock import patch as _patch
        spec = importlib.util.spec_from_file_location("push_arrival_diff_daily", str(script_path))
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod._detect_target_flag("cidABC123==") == "--group"
        assert mod._detect_target_flag("015362621635481857") == "--user"

        targets_ovr = tmp_path / "iqc-notify-ovr.json"
        targets_ovr.write_text(json.dumps({
            "arrival_diff_recipients": [{"userId": "u-custom", "name": "定制接收人", "dept": "采购部"}],
            "buyer_directory": {"杨建芳": {"dept": "采购部", "name": "杨建芳", "userId": "032061211026226785"}},
        }, ensure_ascii=False), encoding="utf-8")
        ns_empty = mod._build_parser().parse_args([])
        assert [r["userId"] for r in mod._resolve_recipients(ns_empty, {}, str(targets_ovr))] == ["u-custom"]

        class _FakeResp:
            def __init__(self, body: dict):
                self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            def read(self) -> bytes:
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        seen_calls: list[tuple[str, bytes, dict]] = []
        xlsx_bytes = Path(payload["xlsx_path"]).read_bytes()

        def _fake_urlopen(req, timeout=15.0):
            url = req.full_url
            data = req.data or b""
            seen_calls.append((url, data, dict(req.header_items())))
            if "oauth2/accessToken" in url:
                return _FakeResp({"accessToken": "SECRET_TOK_123", "expireIn": 7200})
            if "media/upload" in url:
                assert b'name="media"' in data and xlsx_bytes[:4] in data
                return _FakeResp({"errcode": 0, "media_id": "@media_xlsx_001"})
            if "oToMessages/batchSend" in url:
                return _FakeResp({"processQueryKey": f"pqk-{len(seen_calls)}", "invalidStaffIdList": []})
            raise AssertionError(f"unexpected URL: {url}")

        class _FakeOpener:
            def open(self, req, timeout=15.0):
                return _fake_urlopen(req, timeout=timeout)

        with _patch.object(mod.urllib.request, "build_opener", return_value=_FakeOpener()):
            r_res = mod._send_via_robot(
                "cid_app", "sec_app", pt["recipients"], "日报标题", "日报正文", payload["xlsx_path"],
            )
        assert r_res["ok"] is True and r_res["media_id"] == "@media_xlsx_001"
        assert r_res["valid_dm_count"] == 5 and r_res["invalid_staff_ids"] == []
        md_body = json.loads(seen_calls[2][1].decode("utf-8"))
        file_body = json.loads(seen_calls[3][1].decode("utf-8"))
        assert md_body["msgKey"] == "sampleMarkdown" and len(md_body["userIds"]) == 5
        assert file_body["msgKey"] == "sampleFile"
        assert json.loads(file_body["msgParam"])["fileType"] == "xlsx"
        assert json.loads(file_body["msgParam"])["mediaId"] == "@media_xlsx_001"
        assert "SECRET_TOK_123" not in mod._redact_secret_url(
            "HTTP 400 https://oapi.dingtalk.com/media/upload?access_token=SECRET_TOK_123&type=file"
        )

        fake_proc = subprocess.CompletedProcess(
            args=["dws"], returncode=0, stdout=json.dumps({"failedCount": 1}), stderr="",
        )
        with _patch.object(mod.subprocess, "run", return_value=fake_proc):
            with pytest.raises(RuntimeError, match="dws 发送返回失败"):
                mod._send_via_dws(["dws"], cwd=str(out_dir))
        dup_proc = subprocess.CompletedProcess(
            args=["dws"],
            returncode=1,
            stdout="sendPersonalMessageByServerPush error: Request is repeated with uuid 'k'.",
            stderr="",
        )
        with _patch.object(mod.subprocess, "run", return_value=dup_proc):
            dup_res = mod._send_via_dws(["dws"], cwd=str(out_dir))
        assert dup_res["ok"] is True and dup_res["deduplicated"] is True
    finally:
        app.close()


def test_print_label_direct_binary_write_and_flow_lock_cleanup(tmp_path: Path) -> None:
    from unittest.mock import patch

    store = SmtStore(tmp_path / "sec.db")
    app = SmtPdaApp(ops=StubOps(), store=store, commit=False)
    try:
        # Flow lock dict returns to empty after context exit (no unbounded growth)
        with app._flow_lock("2026000001", 1):
            assert len(app._flow_locks) == 1
        assert len(app._flow_locks) == 0

        # Dynamic inspectors loaded from config with safe fallback
        pilot = tmp_path / "pilot.json"
        pilot.write_text(json.dumps({
            "pilot_inspectors": {"u1": {"qms_code": "qa1", "qms_name": "测试检验员", "erp_bh": "qa1"}}
        }, ensure_ascii=False), encoding="utf-8")
        ins_list, _ = _pda_server.load_iqc_inspectors(pilot_file=str(pilot))
        assert ins_list == [{"id": "qa1", "name": "测试检验员", "erp_bh": "qa1"}]

        # Custom material group rules override defaults
        assert _pda_server.classify_material_group("X999", "外壳", "9", rules={"board_item_types": ["9"]}) == "board"

        # print_label writes raw bytes directly (ZERO cmd /c copy invocation)
        out_bin = tmp_path / "printer_out.ezpl"
        with (
            patch.dict(os.environ, {"SMT_PDA_LABEL_SHARE": str(out_bin)}, clear=False),
            patch.object(_pda_server, "_send_raw_via_winspool", return_value=(False, "disabled in test")),
            patch("subprocess.run") as mock_sub,
        ):
            res = app.print_label({"item_no": "N1S2BAS16LTAQ", "qty": 100})
        assert res["ok"] is True and res["transport"] == "direct_binary_write"
        assert mock_sub.call_count == 0
        assert out_bin.is_file() and b"N1S2BAS16LTAQ" in out_bin.read_bytes()

        # Control chars in printer share rejected immediately
        with (
            patch.dict(os.environ, {"SMT_PDA_LABEL_SHARE": "bad\npath"}, clear=False),
            patch.object(_pda_server, "_send_raw_via_winspool", return_value=(False, "disabled in test")),
        ):
            bad_res = app.print_label({"item_no": "N1S2BAS16LTAQ", "qty": 100})
        assert bad_res["ok"] is False
    finally:
        app.close()


def test_print_label_unc_direct_guest_auth_and_no_spooler_fallback(tmp_path: Path) -> None:
    import io
    from unittest.mock import patch

    class _FakeWriter(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    store = SmtStore(tmp_path / "unc.db")
    app = SmtPdaApp(ops=StubOps(), store=store, commit=False)
    try:
        unc = r"\\CANGKU-CAIGOU\Godex_G530"
        base_env = {"SMT_PDA_LABEL_SHARE": unc, "SMT_PDA_PRINT_MODE": "", "SMT_PDA_PRINTER_NAME": ""}

        # 1. UNC direct write succeeds on first try without Guest auth or winspool
        buf1 = _FakeWriter()
        with (
            patch.dict(os.environ, base_env, clear=False),
            patch("builtins.open", return_value=buf1),
            patch.object(_pda_server, "_ensure_unc_guest_session") as mock_auth,
            patch.object(_pda_server, "_send_raw_via_winspool") as mock_spool,
        ):
            res1 = app.print_label({"item_no": "N710A98M000AQ", "copies": 1})
        assert res1["ok"] is True and res1["printer"] == unc
        assert res1["transport"] == "direct_unc_write"
        assert b"N710A98M000AQ" in buf1.getvalue()
        assert mock_auth.call_count == 0
        assert mock_spool.call_count == 0

        # 2. First open raises PermissionError (winerror=5) -> auto Guest IPC$ auth -> retry succeeds
        buf2 = _FakeWriter()
        err5 = PermissionError(13, "Access is denied")
        err5.winerror = 5  # type: ignore[attr-defined]
        with (
            patch.dict(os.environ, base_env, clear=False),
            patch("builtins.open", side_effect=[err5, buf2]),
            patch.object(_pda_server, "_ensure_unc_guest_session", return_value=(True, "guest_connected")) as mock_auth,
            patch.object(_pda_server, "_send_raw_via_winspool") as mock_spool,
        ):
            res2 = app.print_label({"item_no": "N710A98M000AQ", "copies": 1})
        assert res2["ok"] is True and res2["transport"] == "direct_unc_write_after_guest_auth"
        assert mock_auth.call_args.args == ("CANGKU-CAIGOU",)
        assert mock_spool.call_count == 0

        # 3. UNC unreachable even after auth -> honest ok=False, NEVER silently falls back to winspool
        err53 = OSError(53, "Network path not found")
        err53.winerror = 53  # type: ignore[attr-defined]
        with (
            patch.dict(os.environ, base_env, clear=False),
            patch("builtins.open", side_effect=[err53, err53]),
            patch.object(_pda_server, "_ensure_unc_guest_session", return_value=(False, "net_use_rc=2: unreachable")),
            patch.object(_pda_server, "_send_raw_via_winspool") as mock_spool,
        ):
            res3 = app.print_label({"item_no": "N710A98M000AQ", "copies": 1})
        assert res3["ok"] is False and res3["printer"] == unc
        assert "guest_auth_failed" in res3["error"]
        assert mock_spool.call_count == 0

        # 4. Explicit SMT_PDA_PRINT_MODE=winspool routes through winspool
        with (
            patch.dict(os.environ, {**base_env, "SMT_PDA_PRINT_MODE": "winspool"}, clear=False),
            patch.object(_pda_server, "_send_raw_via_winspool", return_value=(True, "spooler_job=42")) as mock_spool,
        ):
            res4 = app.print_label({"item_no": "N710A98M000AQ", "copies": 1})
        assert res4["ok"] is True and res4["transport"] == "winspool_raw"
        assert mock_spool.call_count == 1
    finally:
        app.close()


def test_export_arrival_diff_xlsx_style_and_red_highlight(tmp_path: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    store = SmtStore(tmp_path / "arr_style.db")
    r1 = store.create_exception(
        ex_type="short_over",
        detail="超收20",
        item_no="N11C1EL817CAQ",
        item_name="集成电路",
        po_no="2026001001",
        delivery_no="2600017",
        expected_qty=100,
        actual_qty=120,
        buyer="叶贵桃",
        followup_po="2026002002",
    )
    store.resolve_exception(r1["id"], resolved_by="ygt", resolve_note="补开差异单")
    r2 = store.create_exception(
        ex_type="no_po",
        detail="无单来料",
        item_no="1SR0800621AQ",
        item_name="电阻",
        delivery_no="2401584",
        expected_qty=0,
        actual_qty=100,
        buyer="柯尚水",
    )
    assert r1["id"] and r2["id"]
    raw = store.export_arrival_diff_xlsx()
    import io
    wb = openpyxl.load_workbook(io.BytesIO(raw))
    ws = wb.active
    assert ws.cell(1, 1).font.name == "宋体" and ws.cell(1, 1).font.size == 14 and ws.cell(1, 1).font.bold is True
    assert ws.cell(2, 1).font.name == "宋体" and ws.cell(2, 1).font.size == 14 and ws.cell(2, 1).font.bold is True
    # Row 3 has followup_po -> all 10 cols red 宋体 12
    rows_by_item = {ws.cell(r, 4).value: r for r in range(3, ws.max_row + 1)}
    red_row = rows_by_item["N11C1EL817CAQ"]
    norm_row = rows_by_item["1SR0800621AQ"]
    for col in range(1, 11):
        c_red = ws.cell(red_row, col)
        assert c_red.font.name == "宋体" and c_red.font.size == 12
        assert str(getattr(c_red.font.color, "rgb", "")).endswith("FF0000")
        c_norm = ws.cell(norm_row, col)
        assert c_norm.font.name == "宋体" and c_norm.font.size == 12
        assert not str(getattr(c_norm.font.color, "rgb", "")).endswith("FF0000")
    assert ws.cell(red_row, 1).number_format == 'm"月"d"日"'
    assert ws.cell(norm_row, 1).number_format == 'm"月"d"日"'


def test_shortage_arrival_includes_components_and_month_section(tmp_path: Path) -> None:
    from unittest.mock import patch

    class _TwoStepClient:
        def __init__(self, detail_rows=None, detail_err: Exception | None = None):
            self._detail_rows = detail_rows if detail_rows is not None else []
            self._detail_err = detail_err

        def query_dicts(self, sql: str, max_rows: int = 50):
            if "COUNT(*) AS row_cnt" in sql:
                return [{"row_cnt": 2, "total_gap": 3410.0, "sample_order": "PO.PO26A09009"}]
            if self._detail_err is not None:
                raise self._detail_err
            return list(self._detail_rows)

    class _OpsWithClient(StubOps):
        def __init__(self, client):
            super().__init__()
            self.client = client

    detail_sample = [
        {
            "order_no": "PO.PO26A09009",
            "main_item_no": "02WB12V161AQ",
            "main_item_name": "WBXPSUC12V16A16",
            "comp_item_no": "01SF16AN50AQ",
            "comp_item_name": "SF16A-N5组件",
            "one_sl": 1,
            "gap_qty": 1400,
            "xqrq": "2027-01-11",
        },
        {
            "order_no": "PO.PO26C04010",
            "main_item_no": "02H12V3AB1AQ",
            "main_item_name": "HAY-PSU12V3ABB",
            "comp_item_no": "02H12V3AB1AQ",
            "comp_item_name": "HAY-PSU12V3ABB",
            "one_sl": 2,
            "gap_qty": 2010,
            "xqrq": "2027-02-05",
        },
    ]

    store = SmtStore(tmp_path / "sh.db")
    try:
        app = SmtPdaApp(ops=_OpsWithClient(_TwoStepClient(detail_sample)), store=store, commit=False)
        info = app.check_item_shortage("N11C1EL817CAQ")
        assert info["shortage"] is True and info["total_gap"] == 3410.0
        assert info["use_months"] == ["2027年1月", "2027年2月"]
        assert "三工段（基板）" in info["workshop_sections"]
        assert "二工段装配二（成品）" in info["workshop_sections"]
        assert info["shortage_orders"][0] == {"order_no": "PO.PO26C04010", "gap_qty": 2010.0}
        assert len(info["shortage_components"]) == 2

        # Fail-open if detail query raises
        app_fail = SmtPdaApp(ops=_OpsWithClient(_TwoStepClient(detail_err=RuntimeError("boom"))), store=store, commit=False)
        info_fallback = app_fail.check_item_shortage("N11C1EL817CAQ")
        assert info_fallback["shortage"] is True and info_fallback["sample_order"] == "PO.PO26A09009"
        assert "shortage_components" not in info_fallback

        # Markdown rendering + legacy compat + >10 truncation
        targets = tmp_path / "targets.json"
        targets.write_text(json.dumps({
            "enabled": True,
            "shortage_arrival_groups": ["cid_shortage"],
        }), encoding="utf-8")
        notifier = _pda_server.DingTalkIqcNotifier(targets_file=str(targets))
        captured: list[tuple[list[str], str, str]] = []
        with patch.object(notifier, "_send_group_markdown", side_effect=lambda g, t, md, extra=None: (captured.append((g, t, md)) or {"sent": True})):
            res = notifier.notify_shortage_arrival({
                "mode": "commit",
                "item_no": "N11C1EL817CAQ",
                "item_name": "集成电路",
                "item_spec": "EL817C",
                "qty": 1500,
                "shortage_gap": 3410.0,
                "shortage_rows": 2,
                "sample_order": "PO.PO26A09009",
                "delivery_no": "2600017",
                "accept_no": "2026005565",
                "record": 1,
                "supplier_name": "云汉芯城",
                "buyer": "叶贵桃",
                "shortage_orders": info["shortage_orders"],
                "use_months": info["use_months"],
                "need_dates": info["need_dates"],
                "workshop_sections": info["workshop_sections"],
                "shortage_components": info["shortage_components"],
            })
            assert res["sent"] is True
            md = captured[-1][2]
            assert "使用月份 / 工段" in md and "2027年1月" in md and "三工段（基板）" in md
            assert "使用产品组件" in md and "SF16A-N5组件（01SF16AN50AQ）" in md
            assert "WBXPSUC12V16A16（02WB12V161AQ）" in md and "单台用量 1" in md
            assert "直装整机 HAY-PSU12V3ABB（02H12V3AB1AQ）" in md and "单台用量 2" in md
            assert "`PO.PO26C04010`（缺 2010）" in md and "`PO.PO26A09009`（缺 1400）" in md

            # Legacy payload without new keys still works
            res_old = notifier.notify_shortage_arrival({
                "mode": "commit", "item_no": "X1", "qty": 10, "shortage_gap": 20.0, "shortage_rows": 1, "sample_order": "PO.1",
            })
            assert res_old["sent"] is True and "`PO.1`" in captured[-1][2]

            # >10 components truncation
            many_comps = [
                {
                    "comp_item_no": f"01C{i:02d}", "comp_item_name": f"组件{i}",
                    "main_item_no": f"02M{i:02d}", "main_item_name": f"整机{i}",
                    "one_sl": 1, "gap_qty": 100 - i, "direct": False,
                }
                for i in range(12)
            ]
            notifier.notify_shortage_arrival({
                "mode": "commit", "item_no": "X2", "qty": 10, "shortage_gap": 500.0, "shortage_rows": 12,
                "shortage_components": many_comps,
            })
            assert "……其余 2 项略" in captured[-1][2]
    finally:
        app.close()


def test_iqc_decide_dedups_repeated_same_result_notification(tmp_path: Path) -> None:
    pass_calls: list[dict] = []
    reject_calls: list[dict] = []

    class _SpyNotifier:
        def notify_pass(self, info: dict) -> dict:
            pass_calls.append(dict(info))
            return {"sent": True, "recipients": ["u-yxm"]}

        def notify_reject(self, info: dict) -> dict:
            reject_calls.append(dict(info))
            return {"sent": True, "recipients": ["u-kss"]}

    store = SmtStore(tmp_path / "iqc_dedup.db")
    app = SmtPdaApp(ops=StubOps(), store=store, commit=True, notifier=_SpyNotifier(), erp_iqc_sync=False)
    try:
        base_body = {
            "inspector": "汪燕玲",
            "accept_no": "2026005492",
            "record": 1,
            "item_no": "N1J204M1620AQ",
            "item_name": "二极管",
            "qty": 2000,
            "result": "pass",
            "sync_qms": False,
        }
        # First pass sends once
        r1 = app.iqc_decide({**base_body, "client_tx_id": "iqc-tx-1"})
        assert r1["ok"] is True
        assert r1["result"]["dingtalk_notify"]["sent"] is True
        assert len(pass_calls) == 1

        # Second pass with different client_tx_id (retry after QMS failure) skips duplicate notification
        r2 = app.iqc_decide({**base_body, "client_tx_id": "iqc-tx-2"})
        assert r2["ok"] is True
        assert r2["result"]["dingtalk_notify"] == {
            "sent": False,
            "skipped": True,
            "reason": "duplicate_iqc_decision",
        }
        assert len(pass_calls) == 1

        # Explicit force_notify=True allows manual resend
        r3 = app.iqc_decide({**base_body, "client_tx_id": "iqc-tx-3", "force_notify": True})
        assert r3["ok"] is True
        assert r3["result"]["dingtalk_notify"]["sent"] is True
        assert len(pass_calls) == 2

        # Decision change (pass -> reject) still notifies normally
        r4 = app.iqc_decide({**base_body, "client_tx_id": "iqc-tx-4", "result": "reject"})
        assert r4["ok"] is True
        assert r4["result"]["dingtalk_notify"]["sent"] is True
        assert len(reject_calls) == 1

        # Repeating reject skips duplicate
        r5 = app.iqc_decide({**base_body, "client_tx_id": "iqc-tx-5", "result": "reject"})
        assert r5["ok"] is True
        assert r5["result"]["dingtalk_notify"]["skipped"] is True
        assert r5["result"]["dingtalk_notify"]["reason"] == "duplicate_iqc_decision"
        assert len(reject_calls) == 1
    finally:
        app.close()


def test_notify_pass_includes_board_components_and_month_section(tmp_path: Path) -> None:
    from unittest.mock import patch

    class _UsageClient:
        def __init__(self, open_rows=None, recent_rows=None, err: Exception | None = None):
            self._open = open_rows if open_rows is not None else []
            self._recent = recent_rows if recent_rows is not None else []
            self._err = err
            self.calls: list[str] = []

        def query_dicts(self, sql: str, max_rows: int = 50):
            self.calls.append(sql)
            if self._err is not None:
                raise self._err
            if "DATEADD(day, -30, GETDATE())" in sql:
                return list(self._recent)
            return list(self._open)

    class _OpsWithClient(StubOps):
        def __init__(self, client):
            super().__init__()
            self.client = client

    targets = tmp_path / "targets.json"
    targets.write_text(json.dumps({
        "enabled": True,
        "pass_recipients": {
            "board": [{"name": "于小敏", "userId": "u-yxm"}],
            "assembly": [{"name": "杨金武", "userId": "u-yjw"}],
        },
    }), encoding="utf-8")

    # 1. Active open gap rows -> iqc_decide enriches notify_pass markdown
    open_rows = [
        {
            "order_no": "PO.PO26C04010",
            "main_item_no": "02WB12V161AQ",
            "main_item_name": "WBXPSUC12V16A16",
            "comp_item_no": "01SF16AN50AQ",
            "comp_item_name": "SF16A-N5组件",
            "one_sl": 2,
            "gap_qty": 1500,
            "xqrq": "2027-01-11",
        },
    ]
    captured: list[tuple[list[dict], str, str]] = []
    notifier = _pda_server.DingTalkIqcNotifier(targets_file=str(targets))
    store1 = SmtStore(tmp_path / "pass_usage1.db")
    app1 = SmtPdaApp(ops=_OpsWithClient(_UsageClient(open_rows=open_rows)), store=store1, commit=True, notifier=notifier, erp_iqc_sync=False)
    try:
        with patch.object(notifier, "_send_markdown", side_effect=lambda recs, t, md, **kw: (captured.append((recs, t, md)) or {"sent": True})):
            r1 = app1.iqc_decide({
                "inspector": "汪燕玲",
                "accept_no": "2026005565",
                "record": 1,
                "item_no": "N11C1EL817CAQ",
                "item_name": "集成电路",
                "item_spec": "EL817C",
                "qty": 1500,
                "result": "pass",
                "sync_qms": False,
                "client_tx_id": "tx-u-1",
            })
        assert r1["ok"] is True and r1["result"]["dingtalk_notify"]["sent"] is True
        md1 = captured[-1][2]
        assert "使用月份 / 工段" in md1 and "2027年1月" in md1 and "三工段（基板）" in md1
        assert "使用产品组件" in md1 and "SF16A-N5组件（01SF16AN50AQ）" in md1
        assert "单台用量 2" in md1 and "WBXPSUC12V16A16（02WB12V161AQ）" in md1
    finally:
        app1.close()

    # 2. Both open gap and 30d fallback empty -> prints routine stock hint
    empty_client = _UsageClient(open_rows=[], recent_rows=[])
    store2 = SmtStore(tmp_path / "pass_usage2.db")
    app2 = SmtPdaApp(ops=_OpsWithClient(empty_client), store=store2, commit=True, notifier=notifier, erp_iqc_sync=False)
    try:
        with patch.object(notifier, "_send_markdown", side_effect=lambda recs, t, md, **kw: (captured.append((recs, t, md)) or {"sent": True})):
            r2 = app2.iqc_decide({
                "inspector": "汪燕玲",
                "accept_no": "2026005599",
                "record": 1,
                "item_no": "N11C1EL817CAQ",
                "item_name": "集成电路",
                "qty": 100,
                "result": "pass",
                "sync_qms": False,
                "client_tx_id": "tx-u-2",
            })
        assert r2["ok"] is True and r2["result"]["dingtalk_notify"]["sent"] is True
        assert len(empty_client.calls) == 2
        assert "当前无在制月度计划占用（常规备库）" in captured[-1][2]
    finally:
        app2.close()

    # 3. SQL error -> fail-open, still notifies cleanly without crashing
    store3 = SmtStore(tmp_path / "pass_usage3.db")
    app3 = SmtPdaApp(ops=_OpsWithClient(_UsageClient(err=RuntimeError("db down"))), store=store3, commit=True, notifier=notifier, erp_iqc_sync=False)
    try:
        with patch.object(notifier, "_send_markdown", side_effect=lambda recs, t, md, **kw: (captured.append((recs, t, md)) or {"sent": True})):
            r3 = app3.iqc_decide({
                "inspector": "汪燕玲",
                "accept_no": "2026005600",
                "record": 1,
                "item_no": "N11C1EL817CAQ",
                "item_name": "集成电路",
                "qty": 50,
                "result": "pass",
                "sync_qms": False,
                "client_tx_id": "tx-u-3",
            })
        assert r3["ok"] is True and r3["result"]["dingtalk_notify"]["sent"] is True
        assert "使用产品组件" not in captured[-1][2]
    finally:
        app3.close()


def test_api_exceptions_autofills_item_name_buyer_and_saves_delivery_no(tmp_path: Path) -> None:
    import threading
    import urllib.request

    class _ItemClient:
        def __init__(self, fail: bool = False):
            self.fail = fail

        def query_dicts(self, sql: str, max_rows: int = 1):
            if self.fail:
                raise RuntimeError("erp offline")
            if "N11CMAP2171AQ" in sql:
                return [{"item_name": "集成电路   "}]
            return []

    class _OpsWithLookup(StubOps):
        def __init__(self, client):
            super().__init__()
            self.client = client
            self.buyer_calls: list[str] = []

        def resolve_buyer(self, *, stock_no: str = "", accept_no: str = "", record: int = 1, item_no: str = "") -> str:
            self.buyer_calls.append(stock_no)
            return "叶贵桃" if stock_no == "2026003456" else ""

    ops = _OpsWithLookup(_ItemClient())
    store = SmtStore(tmp_path / "exc_autofill.db")
    app = SmtPdaApp(ops=ops, store=store, commit=True, erp_iqc_sync=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/exceptions",
            data=json.dumps({
                "ex_type": "no_po",
                "item_no": "N11CMAP2171AQ",
                "delivery_no": "2600017",
                "supplier_name": "云汉芯城",
                "followup_po": "2026003456",
                "actual_qty": 6000,
                "detail": "无订单",
                "operator_bh": "wly",
                "notify_dingtalk": False,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True
        ex = body["exception"]
        assert ex["item_name"] == "集成电路"
        assert ex["buyer"] == "叶贵桃"
        assert ex["delivery_no"] == "2600017"
        assert ex["followup_po"] == "2026003456"
        assert ops.buyer_calls == ["2026003456"]

        # Fail-open when ERP lookup raises
        ops.client = _ItemClient(fail=True)
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/exceptions",
            data=json.dumps({
                "ex_type": "no_po",
                "item_no": "N1S3DTC114EAQ",
                "delivery_no": "2600004",
                "actual_qty": 100,
                "detail": "离线测试",
                "operator_bh": "zly",
                "notify_dingtalk": False,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=5) as resp2:
            body2 = json.loads(resp2.read().decode("utf-8"))
        assert body2["ok"] is True and body2["exception"]["item_name"] == ""
        assert body2["exception"]["delivery_no"] == "2600004"
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()


def test_corrupt_idempotent_cache_and_qms_sync_fail_closed(tmp_path: Path) -> None:
    store = SmtStore(tmp_path / "corrupt.db")
    store.record_audit("receive", "zly", "dry_run", {}, True, {"ok": True}, client_tx_id="tx-bad-json")
    with store._conn() as conn:
        conn.execute("UPDATE scan_audit_log SET result_json = '{not-valid-json' WHERE client_tx_id = 'tx-bad-json'")
    app = SmtPdaApp(ops=StubOps(), store=store, commit=False, erp_iqc_sync=False)
    try:
        res = app.receive({"client_tx_id": "tx-bad-json", "operator_bh": "zly", "stock_no": "PO1", "stock_xh": 1, "qty": 1})
        assert res["ok"] is False
        assert res["code"] == "corrupt_idempotent_cache"
        assert "idempotent_replay" not in res
    finally:
        app.close()

    store2 = SmtStore(tmp_path / "corrupt_flow.db")
    store2.upsert_iqc_flow_receive(
        accept_no="2026009999",
        record=1,
        item_no="N1",
        qty=10,
        erp_mode="commit",
    )
    with store2._conn() as conn:
        conn.execute(
            "UPDATE smt_pda_iqc_flow SET qms_sync_json = '{broken' WHERE accept_no = '2026009999' AND record = 1 AND erp_mode = 'commit'"
        )
    updated = store2.update_iqc_flow_qms_sync_if_attempt(
        accept_no="2026009999",
        record=1,
        erp_mode="commit",
        attempt_id="att-1",
        qms_sync={"status": "synced"},
    )
    assert updated is False


def test_push_arrival_diff_daily_skip_no_new(tmp_path: Path, monkeypatch, capsys) -> None:
    import importlib.util
    from unittest.mock import patch as _patch

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "push_arrival_diff_daily.py"
    spec = importlib.util.spec_from_file_location("push_arrival_diff_daily_skip", str(script_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    out_dir = tmp_path / "out"
    monkeypatch.setenv("DWS_CLIENT_ID", "cid-test")
    monkeypatch.setenv("DWS_CLIENT_SECRET", "csec-test")

    summary_no_new = {
        "ok": True,
        "date": "2026-12-30",
        "month": "2026-12",
        "today_count": 0,
        "month_count": 2,
        "month_open": 0,
        "month_resolved": 2,
    }
    with (
        _patch.object(mod, "_fetch_from_store", return_value=(summary_no_new, b"PK\x03\x04fake")),
        _patch.object(mod, "_send_via_robot", side_effect=AssertionError("should not push")),
    ):
        rc_skip = mod.main([
            "--db", str(tmp_path / "unused.db"),
            "--date", "2026-12-30",
            "--month", "2026-12",
            "--output-dir", str(out_dir),
            "--skip-no-new",
        ])
    assert rc_skip == 0
    payload_skip = json.loads(capsys.readouterr().out)
    assert payload_skip["skipped"] is True
    assert payload_skip["reason"] == "no_new_discrepancies"
    assert payload_skip["summary"]["today_count"] == 0
    assert payload_skip["summary"]["month_count"] == 2

    # When today HAS a new discrepancy, --skip-no-new does NOT skip.
    summary_has_new = {**summary_no_new, "today_count": 1, "today_no_po": 1, "today_open": 1}
    with _patch.object(mod, "_fetch_from_store", return_value=(summary_has_new, b"PK\x03\x04fake")):
        rc_send = mod.main([
            "--db", str(tmp_path / "unused.db"),
            "--date", "2026-12-30",
            "--month", "2026-12",
            "--output-dir", str(out_dir),
            "--skip-no-new",
            "--dry-run",
        ])
    assert rc_send == 0
    payload_send = json.loads(capsys.readouterr().out)
    assert not payload_send.get("skipped")
    assert payload_send["summary"]["today_count"] == 1


def test_dingtalk_notifier_group_send_and_pilot_env_bom(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from typing import Any
    from unittest.mock import patch

    from adapters import _dingtalk as _dt

    _dt.clear_token_cache()
    env_file = tmp_path / "pilot-env.json"
    env_file.write_bytes(
        json.dumps({"DWS_CLIENT_ID": "bom-cid", "DWS_CLIENT_SECRET": "bom-sec"}).encode("utf-8-sig")
    )
    monkeypatch.delenv("DWS_CLIENT_ID", raising=False)
    monkeypatch.delenv("DWS_CLIENT_SECRET", raising=False)

    notifier = _pda_server.DingTalkIqcNotifier(
        targets_file=str(tmp_path / "missing-targets.json"),
        pilot_env_file=str(env_file),
    )
    assert notifier._load_creds() == ("bom-cid", "bom-sec")

    bad_env = tmp_path / "bad-env.json"
    bad_env.write_text("{bad", encoding="utf-8")
    bad_notifier = _pda_server.DingTalkIqcNotifier(
        targets_file=str(tmp_path / "missing-targets.json"),
        pilot_env_file=str(bad_env),
    )
    assert bad_notifier._load_creds() == ("", "")

    calls: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *a: object) -> bool:
            return False

    class _FakeOpener:
        def open(self, req: Any, timeout: float = 8.0) -> _FakeResp:
            body = json.loads((req.data or b"{}").decode("utf-8"))
            calls.append({"url": req.full_url, "body": body, "timeout": timeout})
            if "accessToken" in req.full_url:
                return _FakeResp({"accessToken": "tok-grp", "expireIn": 7200})
            if body.get("openConversationId") == "cid-fail":
                raise RuntimeError("boom secret=RAW_SEC")
            return _FakeResp({"processQueryKey": f"pqk-{body.get('openConversationId')}"})

    with patch("urllib.request.build_opener", return_value=_FakeOpener()):
        res = notifier._send_group_markdown(
            ["cid-1", "cid-1", "cid-fail"],
            "群标题",
            "群正文",
            extra={"tag": "ok"},
        )
    assert res["sent"] is True
    assert res["group_count"] == 1
    assert res["groups"] == [{"openConversationId": "cid-1", "processQueryKey": "pqk-cid-1"}]
    assert len(res["errors"]) == 1 and res["errors"][0]["openConversationId"] == "cid-fail"
    assert "RAW_SEC" not in res["errors"][0]["error"]
    assert "RAW_SEC" not in json.dumps(res)
    assert res["tag"] == "ok"
    assert [c["url"] for c in calls] == [
        _dt.DINGTALK_TOKEN_URL,
        _dt.DINGTALK_ROBOT_GROUP_URL,
        _dt.DINGTALK_ROBOT_GROUP_URL,
    ]
    # Also verify env vars take precedence when both are set
    monkeypatch.setenv("DWS_CLIENT_ID", "env-cid")
    monkeypatch.setenv("DWS_CLIENT_SECRET", "env-sec")
    assert bad_notifier._load_creds() == ("env-cid", "env-sec")


def test_iqc_notify_persistent_sqlite_dedup_across_restart_oscillation_and_failure(tmp_path: Path) -> None:
    """Real SQLite regression for #21/#22/#29: dedup across retries, restarts, pass->reject->pass, inflight, and failure."""
    db_path = tmp_path / "iqc_persistent_dedup.db"
    pass_calls: list[dict[str, Any]] = []
    reject_calls: list[dict[str, Any]] = []

    class _ConfigurableNotifier:
        def __init__(self, *, targets: dict[str, Any] | None = None, fail_mode: str = "") -> None:
            self.targets = targets
            self.fail_mode = fail_mode

        def load_targets(self) -> dict[str, Any]:
            if self.targets is None:
                return {"enabled": False}
            return dict(self.targets)

        def notify_pass(self, info: dict[str, Any]) -> dict[str, Any]:
            pass_calls.append(dict(info))
            if self.fail_mode == "raise":
                raise RuntimeError("transient_pass_boom")
            if self.fail_mode == "error_dict":
                return {"sent": False, "error": "dingtalk_500"}
            return {"sent": True, "recipients": ["u-board-1"]}

        def notify_reject(self, info: dict[str, Any]) -> dict[str, Any]:
            reject_calls.append(dict(info))
            if self.fail_mode == "raise":
                raise RuntimeError("transient_reject_boom")
            if self.fail_mode == "error_dict":
                return {"sent": False, "error": "dingtalk_502"}
            return {"sent": True, "recipients": ["u-rej-1"]}

    targets_v1 = {
        "enabled": True,
        "pass_recipients": {"board": [{"name": "仓管A", "userId": "u-board-1"}]},
        "recipients": [{"name": "采购A", "userId": "u-rej-1"}],
    }
    base_body = {
        "inspector": "汪燕玲",
        "accept_no": "2026009901",
        "record": 1,
        "item_no": "N1J204M1620AQ",
        "item_name": "二极管",
        "qty": 2000,
        "sync_qms": False,
    }

    # 1. First pass sends once; immediate repeat skips; restart replay skips; outbox consumer never re-sends
    store1 = SmtStore(db_path)
    app1 = SmtPdaApp(
        ops=StubOps(),
        store=store1,
        commit=True,
        notifier=_ConfigurableNotifier(targets=targets_v1),
        erp_iqc_sync=False,
    )
    try:
        r1 = app1.iqc_decide({**base_body, "result": "pass", "client_tx_id": "tx-p1"})
        assert r1["ok"] is True
        assert r1["result"]["dingtalk_notify"]["sent"] is True
        assert len(pass_calls) == 1

        r2 = app1.iqc_decide({**base_body, "result": "pass", "client_tx_id": "tx-p2"})
        assert r2["ok"] is True
        assert r2["result"]["dingtalk_notify"] == {
            "sent": False,
            "skipped": True,
            "reason": "duplicate_iqc_decision",
        }
        assert len(pass_calls) == 1
    finally:
        app1.close()

    # 2. Reconstruct SmtStore + SmtPdaApp (simulates service restart)
    store2 = SmtStore(db_path)
    app2 = SmtPdaApp(
        ops=StubOps(),
        store=store2,
        commit=True,
        notifier=_ConfigurableNotifier(targets=targets_v1),
        erp_iqc_sync=False,
    )
    try:
        assert store2.reclaim_stale_outbox_events() == 0
        assert app2.process_outbox_once() == 0

        r_restart = app2.iqc_decide({**base_body, "result": "pass", "client_tx_id": "tx-restart-pass"})
        assert r_restart["ok"] is True
        assert r_restart["result"]["dingtalk_notify"]["skipped"] is True
        assert len(pass_calls) == 1

        # 3. State oscillation: pass -> reject -> pass (override_reject=True) MUST NOT re-send pass
        r_rej = app2.iqc_decide({**base_body, "result": "reject", "client_tx_id": "tx-osc-rej"})
        assert r_rej["ok"] is True
        assert r_rej["result"]["dingtalk_notify"]["sent"] is True
        assert len(reject_calls) == 1

        r_osc_pass = app2.iqc_decide(
            {**base_body, "result": "pass", "override_reject": True, "client_tx_id": "tx-osc-pass-again"}
        )
        assert r_osc_pass["ok"] is True
        assert r_osc_pass["result"]["dingtalk_notify"] == {
            "sent": False,
            "skipped": True,
            "reason": "duplicate_iqc_notification",
        }
        assert len(pass_calls) == 1

        # 4. Different recipient set produces a distinct fingerprint and can still deliver
        targets_v2 = {
            "enabled": True,
            "pass_recipients": {
                "board": [
                    {"name": "仓管A", "userId": "u-board-1"},
                    {"name": "仓管B", "userId": "u-board-2"},
                ]
            },
            "recipients": [{"name": "采购A", "userId": "u-rej-1"}],
        }
        app2.notifier = _ConfigurableNotifier(targets=targets_v2)
        r_new_rcpt = app2.iqc_decide({**base_body, "result": "pass", "client_tx_id": "tx-new-rcpt"})
        assert r_new_rcpt["ok"] is True
        assert r_new_rcpt["result"]["dingtalk_notify"]["sent"] is True
        assert len(pass_calls) == 2

        # 5. Notifier failure (exception & error dict) releases lock so subsequent retry succeeds once
        fail_body = {**base_body, "accept_no": "2026009902", "result": "pass"}
        app2.notifier = _ConfigurableNotifier(targets=targets_v1, fail_mode="raise")
        r_fail_exc = app2.iqc_decide({**fail_body, "client_tx_id": "tx-fail-1"})
        assert r_fail_exc["ok"] is True
        assert r_fail_exc["result"]["dingtalk_notify"] == {"sent": False, "error": "transient_pass_boom"}

        app2.notifier = _ConfigurableNotifier(targets=targets_v1, fail_mode="error_dict")
        r_fail_dict = app2.iqc_decide({**fail_body, "client_tx_id": "tx-fail-2"})
        assert r_fail_dict["ok"] is True
        assert r_fail_dict["result"]["dingtalk_notify"] == {"sent": False, "error": "dingtalk_500"}

        app2.notifier = _ConfigurableNotifier(targets=targets_v1, fail_mode="")
        r_recover = app2.iqc_decide({**fail_body, "client_tx_id": "tx-fail-recover"})
        assert r_recover["ok"] is True
        assert r_recover["result"]["dingtalk_notify"]["sent"] is True

        # Once recovered and sent, next duplicate is strictly blocked
        r_after_recover = app2.iqc_decide({**fail_body, "client_tx_id": "tx-fail-dup"})
        assert r_after_recover["ok"] is True
        assert r_after_recover["result"]["dingtalk_notify"] == {
            "sent": False,
            "skipped": True,
            "reason": "duplicate_iqc_decision",
        }

        # 6. Lease-token race guard: A times out -> B steals lease -> late A release (sent=False)
        #    MUST NOT delete B's active lock -> C blocked -> B marks sent=True -> C blocked as already_sent
        race_key = "iqc_notify:commit:2026009903:1:pass:fp1"
        c_a = store2.claim_sync_notify_dedup(
            race_key,
            "iqc_pass_notify",
            {"accept_no": "2026009903"},
            lease_sec=60.0,
            owner="worker-a",
            now_epoch=1000.0,
        )
        assert c_a["acquired"] is True
        assert c_a["lease_token"].startswith("worker-a:")
        c_early = store2.claim_sync_notify_dedup(
            race_key,
            "iqc_pass_notify",
            {"accept_no": "2026009903"},
            lease_sec=60.0,
            owner="worker-b",
            now_epoch=1010.0,
        )
        assert c_early["acquired"] is False
        assert c_early["reason"] == "inflight"

        # After A's lease expires, B legitimately takes over with a distinct lease_token
        c_b = store2.claim_sync_notify_dedup(
            race_key,
            "iqc_pass_notify",
            {"accept_no": "2026009903"},
            lease_sec=60.0,
            owner="worker-b",
            now_epoch=1065.0,
        )
        assert c_b["acquired"] is True
        assert c_b["recovered"] is True
        assert c_b["lease_token"].startswith("worker-b:")
        assert c_b["lease_token"] != c_a["lease_token"]

        # Late worker-A failure release (or empty lease_token) MUST NOT delete worker-B's active lock
        store2.finalize_sync_notify_dedup(race_key, sent=False, lease_token=c_a["lease_token"])
        store2.finalize_sync_notify_dedup(race_key, sent=False, lease_token="")
        c_c_during_b = store2.claim_sync_notify_dedup(
            race_key,
            "iqc_pass_notify",
            {"accept_no": "2026009903"},
            lease_sec=60.0,
            owner="worker-c",
            now_epoch=1070.0,
        )
        assert c_c_during_b["acquired"] is False
        assert c_c_during_b["reason"] == "inflight"

        # B marks sent=True -> permanent tombstone blocks C permanently
        store2.finalize_sync_notify_dedup(
            race_key,
            sent=True,
            lease_token=c_b["lease_token"],
            event_type="iqc_pass_notify",
            payload={"accept_no": "2026009903"},
        )
        c_c_after_b = store2.claim_sync_notify_dedup(
            race_key,
            "iqc_pass_notify",
            {"accept_no": "2026009903"},
            owner="worker-c",
            now_epoch=2000.0,
        )
        assert c_c_after_b["acquired"] is False
        assert c_c_after_b["reason"] == "already_sent"

        # Direct sent=True tombstone upsert when row does not yet exist never silently drops sent status
        tomb_key = "iqc_notify:commit:2026009904:1:pass:fp-tomb"
        store2.finalize_sync_notify_dedup(
            tomb_key,
            sent=True,
            event_type="iqc_pass_notify",
            payload={"accept_no": "2026009904"},
        )
        c_tomb = store2.claim_sync_notify_dedup(tomb_key, "iqc_pass_notify", {"accept_no": "2026009904"})
        assert c_tomb["acquired"] is False
        assert c_tomb["reason"] == "already_sent"

        # 7. Real DingTalkIqcNotifier(targets_file=missing) stably falls back to "default" fingerprint
        real_missing_notifier = _pda_server.DingTalkIqcNotifier(
            targets_file=str(tmp_path / "missing-notify-targets.json")
        )
        app_missing = SmtPdaApp(
            ops=StubOps(),
            store=store2,
            commit=True,
            notifier=real_missing_notifier,
            erp_iqc_sync=False,
        )
        try:
            fp_missing = app_missing._iqc_notify_recipients_fingerprint(
                "pass",
                {"item_no": "N1J204M1620AQ", "item_name": "二极管", "mode": "commit"},
            )
            assert fp_missing == "default"
        finally:
            app_missing.close()

        # 8. Multi-item same-batch & concurrent isolation: distinct items/records never collide, repeats blocked
        app2.notifier = _ConfigurableNotifier(targets=targets_v1)
        pass_before_batch = len(pass_calls)
        batch_items = [
            {**base_body, "accept_no": "2026009910", "record": 1, "item_no": "N1J204M1620AQ", "result": "pass"},
            {**base_body, "accept_no": "2026009910", "record": 2, "item_no": "N1S2FR10700BQ", "result": "pass"},
            {**base_body, "accept_no": "2026009911", "record": 1, "item_no": "N713WPENDA2AQ", "result": "pass"},
        ]
        results_batch: list[dict[str, Any]] = []
        batch_lock = threading.Lock()

        def _worker(idx: int, item_body: dict[str, Any]) -> None:
            res_first = app2.iqc_decide({**item_body, "client_tx_id": f"tx-batch-{idx}-1"})
            res_dup = app2.iqc_decide({**item_body, "client_tx_id": f"tx-batch-{idx}-2"})
            with batch_lock:
                results_batch.append({"first": res_first, "dup": res_dup})

        threads = [threading.Thread(target=_worker, args=(i, it)) for i, it in enumerate(batch_items)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10.0)
            assert not th.is_alive()

        assert len(results_batch) == 3
        for pair in results_batch:
            assert pair["first"]["ok"] is True
            assert pair["first"]["result"]["dingtalk_notify"]["sent"] is True
            assert pair["dup"]["ok"] is True
            assert pair["dup"]["result"]["dingtalk_notify"]["skipped"] is True
        assert len(pass_calls) == pass_before_batch + 3
    finally:
        app2.close()










