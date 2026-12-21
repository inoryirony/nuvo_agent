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

        # 6. Commit mode delegates directly to ops.accept_qc_pass
        commit_app = SmtPdaApp(ops=self.stub_ops, store=self.store, commit=True, notifier=self.notifier)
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

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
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
