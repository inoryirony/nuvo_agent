import os
import tempfile
import unittest
from typing import Any, cast

from services.erp_platform.integration.sksoft import smt_ops as _smt_ops
from services.erp_platform.integration.sksoft.smt_ops import (
    SmtErpOps,
    SmtOpsError,
    is_standard_location,
    natural_loc_key,
    sql_lit,
)


def _ops(fake: "FakePipeClient") -> SmtErpOps:
    return SmtErpOps(client=cast(Any, fake))


class FakePipeClient:
    """In-memory stub for ErpPipeClient to verify every guardrail deterministically."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def query_batch(self, jobs):
        self.calls.append(("batch", jobs))
        return self.responses.pop(0)

    def query_dicts(self, sql, max_rows=200):
        self.calls.append(("dicts", sql))
        return self.responses.pop(0)


class TestSmtOps(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._orig_write_log = _smt_ops.WRITE_LOG_PATH
        _smt_ops.WRITE_LOG_PATH = os.path.join(self._td.name, "smt-write-log.jsonl")

    def tearDown(self):
        _smt_ops.WRITE_LOG_PATH = self._orig_write_log
        self._td.cleanup()

    def test_sql_lit_and_gbk_truncation(self):
        self.assertEqual(sql_lit("a'b\x00\n"), "'a''b'")
        # 5 Chinese chars = 10 GBK bytes; max 6 bytes -> 3 chars
        self.assertEqual(sql_lit("测试中文字符", max_gbk_bytes=6), "'测试中'")

    def test_natural_loc_sorting(self):
        locs = ["3号箱子", "1-56-A2-1-10", "", "1-9-A1-1-02", "1-56-A2-1-05"]
        ordered = sorted(locs, key=natural_loc_key)
        self.assertEqual(ordered, ["1-9-A1-1-02", "1-56-A2-1-05", "1-56-A2-1-10", "3号箱子", ""])
        self.assertTrue(is_standard_location("1-56-A2-1-05"))
        self.assertFalse(is_standard_location("3号箱子"))

    def test_accept_new_dry_run_and_guards(self):
        # Happy dry-run
        fake = FakePipeClient([
            {
                "perm": {"allowed": True, "noacct": False},
                "po": {
                    "ok": True,
                    "cols": ["stock_no", "stock_xh", "po_status", "line_status", "client_no", "supplier_name",
                             "stock_man", "money_code", "item_no", "item_name", "unit", "price", "po_qty", "delivered_qty"],
                    "rows": [["2026003100", 1, "已确认", "已确认", "22373", "云汉芯城", "叶贵桃", "", "N1S2FR10700BQ", "贴片二极管", "PCS", "0.12", "3000", "1000"]],
                },
                "pend": {"ok": True, "cols": ["pend_qty"], "rows": [["0"]]},
                "dup": {"ok": True, "cols": ["accept_no", "record", "status"], "rows": []},
                "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5250"]]},
            }
        ])
        ops = _ops(fake)
        r = ops.accept_new("2026003100", 1, 1500, "SH20261209", "wly", accept_date="2026-12-09")
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "dry_run")
        self.assertEqual(r["preview_accept_no"], "2026005250")
        self.assertEqual(r["remaining_after"], 500.0)
        self.assertIn("INSERT INTO cg_accept_account", r["sql_preview"])
        self.assertIn("'新单'", r["sql_preview"])

        # Over-delivery blocked
        fake2 = FakePipeClient([
            {
                "perm": {"allowed": True, "noacct": False},
                "po": {
                    "ok": True,
                    "cols": ["stock_no", "stock_xh", "po_status", "line_status", "client_no", "supplier_name",
                             "stock_man", "money_code", "item_no", "item_name", "unit", "price", "po_qty", "delivered_qty"],
                    "rows": [["2026003100", 1, "已确认", "已确认", "22373", "云汉芯城", "叶贵桃", "", "N1S2FR10700BQ", "贴片二极管", "PCS", "0.12", "3000", "2500"]],
                },
                "pend": {"ok": True, "cols": ["pend_qty"], "rows": [["0"]]},
                "dup": {"ok": True, "cols": [], "rows": []},
                "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5251"]]},
            }
        ])
        with self.assertRaises(SmtOpsError) as ctx:
            _ops(fake2).accept_new("2026003100", 1, 800, "SH2", "wly")
        self.assertEqual(ctx.exception.code, "over_delivery_blocked")

    def test_accept_qc_pass_idempotency(self):
        # Already synced -> noop
        fake = FakePipeClient([
            {
                "perm": {"allowed": True, "noacct": False},
                "acc": {
                    "ok": True,
                    "cols": ["accept_no", "record", "item_no", "price", "should_amount", "status", "check_result", "check_info", "stock_no"],
                    "rows": [["2026005250", 1, "N1S2FR10700BQ", "0.12", "1500", "可入库", "y", "QMS:JY2026120901 合格", "2026003100"]],
                },
            }
        ])
        r = _ops(fake).accept_qc_pass("2026005250", 1, "pass", 1500, 0, "于小敏", qms_record_no="JY2026120901")
        self.assertEqual(r["mode"], "noop")
        self.assertEqual(r["noop_reason"], "already_synced")

        # Already finalized -> noop
        fake2 = FakePipeClient([
            {
                "perm": {"allowed": True, "noacct": False},
                "acc": {
                    "ok": True,
                    "cols": ["accept_no", "record", "item_no", "price", "should_amount", "status", "check_result", "check_info", "stock_no"],
                    "rows": [["2026005244", 2, "1S3MBFJ112AQ", "0.46", "3000", "已入库", "y", "", "2026002732"]],
                },
            }
        ])
        r2 = _ops(fake2).accept_qc_pass("2026005244", 2, "pass", 3000, 0, "于小敏")
        self.assertEqual(r2["mode"], "noop")
        self.assertIn("already_finalized", r2["noop_reason"])

    def test_accept_to_1001_links_plan_no_and_guards_single_bin(self):
        # Happy path: links plan_no & plan_xh, single matching location
        fake = FakePipeClient([
            {
                "perm": {"allowed": True, "noacct": False},
                "op": {"ok": True, "cols": ["yhbh", "yhmc"], "rows": [["wly", "吴丽英"]]},
                "acc": {
                    "ok": True,
                    "cols": ["accept_no", "record", "client_no", "stock_no", "stock_xh", "item_no", "price", "amount", "money",
                             "status", "check_result", "delivery_no", "dept_no"],
                    "rows": [["2026005250", 1, "22373", "2026003100", 1, "1S3MBFJ112AQ", "0.46", "3000", "1380", "可入库", "y", "2111892*", "0111"]],
                },
                "dup1001": {"ok": True, "cols": [], "rows": []},
                "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5901"]]},
            },
            [{"item_no": "1S3MBFJ112AQ", "location": "1-56-A2-1-05", "amount_now": "500"}],
        ])
        r = _ops(fake).accept_to_1001("2026005250", [1], {1: "1-56-A2-1-05"}, "wly")
        self.assertTrue(r["ok"])
        self.assertEqual(r["preview_1001_id"], "s202605901")
        self.assertIn("plan_no, plan_xh", r["sql_preview"])
        self.assertIn("'2026005250', 1", r["sql_preview"])

        # Multi-location row in kc_kczz MUST hard-block
        fake_multi = FakePipeClient([
            {
                "perm": {"allowed": True, "noacct": False},
                "op": {"ok": True, "cols": ["yhbh", "yhmc"], "rows": [["wly", "吴丽英"]]},
                "acc": {
                    "ok": True,
                    "cols": ["accept_no", "record", "client_no", "stock_no", "stock_xh", "item_no", "price", "amount", "money",
                             "status", "check_result", "delivery_no", "dept_no"],
                    "rows": [["2026005250", 1, "22373", "2026003100", 1, "1S3MBFJ112AQ", "0.46", "3000", "1380", "可入库", "y", "2111892*", "0111"]],
                },
                "dup1001": {"ok": True, "cols": [], "rows": []},
                "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5901"]]},
            },
            [
                {"item_no": "1S3MBFJ112AQ", "location": "1-56-A2-1-05", "amount_now": "500"},
                {"item_no": "1S3MBFJ112AQ", "location": "1-56-A2-1-06", "amount_now": "100"},
            ],
        ])
        with self.assertRaises(SmtOpsError) as ctx:
            _ops(fake_multi).accept_to_1001("2026005250", [1], {1: "1-56-A2-1-05"}, "wly")
        self.assertEqual(ctx.exception.code, "multi_location_blocked")

        # Mismatched location blocked by default
        fake_mis = FakePipeClient([
            {
                "perm": {"allowed": True, "noacct": False},
                "op": {"ok": True, "cols": ["yhbh", "yhmc"], "rows": [["wly", "吴丽英"]]},
                "acc": {
                    "ok": True,
                    "cols": ["accept_no", "record", "client_no", "stock_no", "stock_xh", "item_no", "price", "amount", "money",
                             "status", "check_result", "delivery_no", "dept_no"],
                    "rows": [["2026005250", 1, "22373", "2026003100", 1, "1S3MBFJ112AQ", "0.46", "3000", "1380", "可入库", "y", "2111892*", "0111"]],
                },
                "dup1001": {"ok": True, "cols": [], "rows": []},
                "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5901"]]},
            },
            [{"item_no": "1S3MBFJ112AQ", "location": "1-56-A2-1-05", "amount_now": "500"}],
        ])
        with self.assertRaises(SmtOpsError) as ctx2:
            _ops(fake_mis).accept_to_1001("2026005250", [1], {1: "1-99-WRONG"}, "wly")
        self.assertEqual(ctx2.exception.code, "location_mismatch_blocked")


if __name__ == "__main__":
    unittest.main(verbosity=2)
