import datetime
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
        self.assertEqual(classify_qms_result("不合格", ""), "reject")
        self.assertEqual(classify_qms_result("合格后判不良", ""), "reject")
        self.assertEqual(classify_qms_result("判退", ""), "reject")
        self.assertEqual(classify_qms_result("", ""), "reject")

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

        # Ambiguous: 2 identical pending rows -> dry-run MUST NOT write exception, commit=True writes exception
        pending2 = [pending[0], dict(pending[0], accept_no="2026005261")]
        ops2 = StubOps(pending=pending2)
        res2_dry = process_iqc_event({"kind": "erp_sync", "qms": qms}, ops2, self.store, commit=False)
        self.assertEqual(res2_dry["action"], "ambiguous_blocked")
        self.assertEqual(len(ops2.qc_calls), 0)
        self.assertEqual(len(self.store.list_exceptions(status="open")), 0)
        res2 = process_iqc_event({"kind": "erp_sync", "qms": qms}, ops2, self.store, commit=True)
        self.assertEqual(res2["action"], "ambiguous_blocked")
        self.assertEqual(len(ops2.qc_calls), 0)
        self.assertEqual(len(self.store.list_exceptions(status="open")), 1)

    def test_precheck_cache_and_reject_exception(self):
        qms_rej = {
            "qms_record_no": "JY20261209009", "item_no": "1S3MBFJ112AQ", "item_name": "贴片三极管",
            "supplier_name": "立创", "delivery_no": "887766", "inspect_date": datetime.date.today().isoformat(),
            "qty": 1000, "pass_qty": 0, "reject_qty": 1000, "qc_result": "不合格", "handle_note": "退货",
            "inspector": "于小敏",
        }
        ops = StubOps(pending=[])
        # Dry-run MUST NOT write formal DB tables
        res_dry = process_iqc_event({"kind": "precheck_cache", "qms": qms_rej}, ops, self.store, commit=False)
        self.assertEqual(res_dry["action"], "dry_run_would_cache")
        self.assertTrue(res_dry["dry_run"])
        self.assertIsNone(res_dry["exception_id"])
        self.assertEqual(self.store.find_qms_precheck("1S3MBFJ112AQ"), [])
        self.assertEqual(self.store.list_exceptions(status="open"), [])

        # Commit writes cache & reject exception
        res = process_iqc_event({"kind": "precheck_cache", "qms": qms_rej}, ops, self.store, commit=True)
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

    def test_supplier_exact_normalized_matching_blocks_prefix_collision(self):
        from services.erp_platform.workflows.smt.worker_smt_iqc import match_erp_accept_row

        erp_pending = [
            {
                "accept_no": "2026009001", "record": 1, "accept_date": "2026-12-20",
                "item_no": "N1S2FR10700BQ", "client_no": "1001",
                "supplier_name": "深圳市甲电子科技有限公司", "delivery_no": "ERP-D1",
                "should_amount": 500.0, "stage": "pending_iqc",
            }
        ]
        # Same 4-char prefix "深圳市甲" vs "深圳市乙" MUST NOT collide (previously matched [:4]!)
        qms_diff_sup = {
            "item_no": "N1S2FR10700BQ", "inspect_date": "2026-12-20",
            "supplier_name": "深圳市乙电子科技有限公司", "delivery_no": "QMS-D2", "qty": 500.0,
        }
        kind, cands = match_erp_accept_row(qms_diff_sup, erp_pending)
        self.assertEqual((kind, cands), ("none", []))

        # Exact normalized name (stripping region/suffix/parens) matches cleanly
        qms_same_sup = {
            "item_no": "N1S2FR10700BQ", "inspect_date": "2026-12-20",
            "supplier_name": "甲电子（RoSH）*", "delivery_no": "QMS-D3", "qty": 500.0,
        }
        kind2, cands2 = match_erp_accept_row(qms_same_sup, erp_pending)
        self.assertEqual(kind2, "exact")
        self.assertEqual(cands2[0]["accept_no"], "2026009001")

        # Supplier code mismatch blocks even with same normalized name
        qms_bad_code = {
            "item_no": "N1S2FR10700BQ", "inspect_date": "2026-12-20",
            "supplier_code": "9999", "supplier_name": "深圳市甲电子科技有限公司",
            "delivery_no": "QMS-D4", "qty": 500.0,
        }
        self.assertEqual(match_erp_accept_row(qms_bad_code, erp_pending), ("none", []))

    def test_probe_fails_nonzero_and_dedups_by_pk_beyond_10(self):
        from unittest.mock import MagicMock, patch

        from services.erp_platform.workflows.smt import probe_smt_iqc as probe

        # Upstream error MUST raise / exit non-zero
        with patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="", stderr="boom")):
            with self.assertRaises(RuntimeError):
                probe.fetch_qms_smt_records(days=3)
            self.assertEqual(probe.main(), 1)

        # Missing required columns MUST raise
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=json.dumps({"cols": ["物料编码"], "rows": []}), stderr="")):
            with self.assertRaises(RuntimeError):
                probe.fetch_qms_smt_records(days=3)

        # Exact PK dedup works beyond LIMIT 10
        recs = []
        for i in range(15):
            r = {
                "qms_record_no": f"JY-PK-{i:03d}", "item_no": "N1S2FR10700BQ",
                "item_name": "贴片二极管", "supplier_name": "云汉芯城",
                "delivery_no": f"D-{i}", "inspect_date": "2026-12-20",
                "qty": 100, "pass_qty": 100, "reject_qty": 0,
                "qc_result": "合格", "handle_note": "", "inspector": "汪燕玲",
            }
            self.store.upsert_qms_precheck(r)
            recs.append(r)
        evs = probe.build_events(recs, [], self.store)
        self.assertEqual(evs, [])

    def test_pulsar_json_schemas_valid_and_paths_updated(self):
        base = str(Path(__file__).resolve().parents[1] / "services" / "erp_platform" / "workflows" / "smt")
        for fn in ["endpoint-smt_iqc_sync.json", "workflow-smt-iqc-sync.json", "workflow-smt-daily-digest.json"]:
            raw = Path(os.path.join(base, fn)).read_text(encoding="utf-8")
            self.assertNotIn(r"D:\work\erp-platform", raw)
            self.assertNotIn(r"D:\\work\\erp-platform", raw)
            self.assertIn(r"nuvo_agent\\services\\erp_platform", raw)
            doc = json.loads(raw)
            self.assertIsInstance(doc, dict)


if __name__ == "__main__":
    unittest.main(verbosity=2)
