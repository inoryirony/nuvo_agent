import json
import os
import tempfile
import unittest
from pathlib import Path

from services.erp_platform.integration.smt_store import SmtStore
from services.erp_platform.workflows.smt.probe_smt_iqc import build_events, is_smt_item
from services.erp_platform.workflows.smt.worker_smt_digest import build_daily_digest
from services.erp_platform.workflows.smt.worker_smt_iqc import (
    classify_qms_result,
    process_iqc_event,
)


class StubOps:
    def __init__(self, pending=None, unaudited=None):
        self.pending = pending or []
        self.unaudited = unaudited or []
        self.qc_calls = []

    def list_smt_queue(self, status_filter=None, days=30, limit=200):
        return list(self.pending)

    def list_unaudited_1001_smt(self, days=30, limit=100):
        return list(self.unaudited)

    def accept_qc_pass(self, **kwargs):
        self.qc_calls.append(kwargs)
        return {"ok": True, "mode": "dry_run", "accept_no": kwargs["accept_no"], "record": kwargs["record"]}


class TestSmtWorkflows(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.store = SmtStore(os.path.join(self.td.name, "test.sqlite3"))

    def tearDown(self):
        self.td.cleanup()

    def test_smt_filter_and_classify(self):
        self.assertTrue(is_smt_item("N1S2FR10700BQ", "二极管"))
        self.assertTrue(is_smt_item("N11CMLD7575AQ", "贴片集成电路"))
        self.assertFalse(is_smt_item("523KPA50011Q", "PA50大包"))
        self.assertEqual(classify_qms_result("合格", ""), "pass")
        self.assertEqual(classify_qms_result("免检", ""), "pass")
        self.assertEqual(classify_qms_result("不合格", "特采"), "pass")
        self.assertEqual(classify_qms_result("不合格", "退货"), "reject")

    def test_exact_sync_and_ambiguous_block(self):
        pending = [
            {
                "accept_no": "2026005260", "record": 1, "accept_date": "2026-12-09",
                "item_no": "N1S2FR10700BQ", "item_name": "贴片二极管",
                "supplier_name": "云汉芯城", "delivery_no": "2111999*",
                "should_amount": 3000.0, "stage": "pending_iqc", "location": "1-55-A1-1-05",
                "stock_no": "2026003198",
            }
        ]
        qms = {
            "qms_record_no": "JY20261209001", "item_no": "N1S2FR10700BQ", "item_name": "贴片二极管",
            "supplier_name": "云汉芯城", "delivery_no": "2111999", "inspect_date": "2026-12-09",
            "qty": 3000, "pass_qty": 3000, "reject_qty": 0, "qc_result": "合格", "handle_note": "",
            "inspector": "于小敏",
        }
        ops = StubOps(pending=pending)
        res = process_iqc_event({"kind": "erp_sync", "qms": qms}, ops, self.store, commit=False)
        self.assertEqual(res["action"], "synced_to_erp")
        self.assertEqual(len(ops.qc_calls), 1)
        self.assertIn("1-55-A1-1-05", res["notify_text"])

        # Ambiguous: 2 identical pending rows -> MUST block & log exception
        pending2 = [pending[0], dict(pending[0], accept_no="2026005261")]
        ops2 = StubOps(pending=pending2)
        res2 = process_iqc_event({"kind": "erp_sync", "qms": qms}, ops2, self.store, commit=False)
        self.assertEqual(res2["action"], "ambiguous_blocked")
        self.assertEqual(len(ops2.qc_calls), 0)
        self.assertEqual(len(self.store.list_exceptions(status="open")), 1)

    def test_precheck_cache_and_reject_exception(self):
        qms_rej = {
            "qms_record_no": "JY20261209009", "item_no": "1S3MBFJ112AQ", "item_name": "贴片三极管",
            "supplier_name": "立创", "delivery_no": "887766", "inspect_date": "2026-12-09",
            "qty": 1000, "pass_qty": 0, "reject_qty": 1000, "qc_result": "不合格", "handle_note": "退货",
            "inspector": "于小敏",
        }
        ops = StubOps(pending=[])
        res = process_iqc_event({"kind": "precheck_cache", "qms": qms_rej}, ops, self.store)
        self.assertEqual(res["action"], "cached_precheck")
        self.assertIsNotNone(res["exception_id"])
        cached = self.store.find_qms_precheck("1S3MBFJ112AQ")
        self.assertEqual(len(cached), 1)

        # Probe should NOT re-emit precheck_cache once cached
        evs = build_events([qms_rej], [], self.store)
        self.assertEqual(evs, [])

        # Digest summarizes open exceptions & unaudited slips
        ops_d = StubOps(pending=[], unaudited=[{"id": "s202605901", "bill_date": "2026-12-09", "supplier_name": "立创", "line_count": 2, "maker": "吴丽英"}])
        dig = build_daily_digest(ops_d, self.store)
        self.assertEqual(dig["summary"]["unaudited_1001"], 1)
        self.assertEqual(dig["summary"]["open_exceptions"], 1)
        self.assertIn("s202605901", dig["markdown"])

    def test_pulsar_json_schemas_valid(self):
        base = str(Path(__file__).resolve().parents[1] / "services" / "erp_platform" / "workflows" / "smt")
        for fn in ["endpoint-smt_iqc_sync.json", "workflow-smt-iqc-sync.json", "workflow-smt-daily-digest.json"]:
            with open(os.path.join(base, fn), encoding="utf-8") as fh:
                doc = json.load(fh)
            self.assertIsInstance(doc, dict)


if __name__ == "__main__":
    unittest.main(verbosity=2)
