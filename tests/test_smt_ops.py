import datetime as _dt
import os
import tempfile
import unittest
from typing import Any, cast
from unittest.mock import patch

from services.erp_platform.integration.sksoft import smt_ops as _smt_ops
from services.erp_platform.integration.sksoft.smt_ops import (
    SmtErpOps,
    SmtOpsError,
    is_standard_location,
    natural_loc_key,
    sql_lit,
)

_ORIG_DATE = _dt.date


class _FixedDate(_ORIG_DATE):
    @classmethod
    def today(cls) -> _dt.date:
        return _ORIG_DATE(2026, 12, 9)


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
        self._date_patcher = patch.object(_smt_ops._dt, "date", _FixedDate)
        self._date_patcher.start()

    def tearDown(self):
        self._date_patcher.stop()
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

    def test_accept_to_1001_local_iqc_pass_promotes_new_row_and_blocks_bad_states(self):
        def _make_fake(status: str, check_result: str):
            return FakePipeClient([
                {
                    "perm": {"allowed": True, "noacct": False},
                    "op": {"ok": True, "cols": ["yhbh", "yhmc"], "rows": [["wly", "吴丽英"]]},
                    "acc": {
                        "ok": True,
                        "cols": ["accept_no", "record", "client_no", "stock_no", "stock_xh", "item_no", "price", "amount", "money",
                                 "status", "check_result", "delivery_no", "dept_no"],
                        "rows": [["2026005455", 1, "22373", "2026003100", 1, "1S3MBFJ112AQ", "0.46", "3000", "1380", status, check_result, "2111892*", "0111"]],
                    },
                    "dup1001": {"ok": True, "cols": [], "rows": []},
                    "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5902"]]},
                },
                [{"item_no": "1S3MBFJ112AQ", "location": "1-56-A2-1-05", "amount_now": "500"}],
            ])

        # Default (allow_local_iqc_pass=False) MUST reject status='新单'
        with self.assertRaises(SmtOpsError) as ctx_strict:
            _ops(_make_fake("新单", "n")).accept_to_1001("2026005455", [1], {1: "1-56-A2-1-05"}, "wly")
        self.assertEqual(ctx_strict.exception.code, "iqc_not_passed")

        # Option A (allow_local_iqc_pass=True): atomically promotes 新单 -> 可入库/y + inserts 1001
        r = _ops(_make_fake("新单", "n")).accept_to_1001(
            "2026005455",
            [1],
            {1: "1-56-A2-1-05"},
            "wly",
            allow_local_iqc_pass=True,
            iqc_inspector="汪燕玲",
            iqc_note="QMS抽检合格;抽检5pcs",
        )
        self.assertTrue(r["ok"])
        self.assertEqual(r["rkd_id"], "s202605902")
        self.assertIn("UPDATE cg_accept_account SET status = '可入库', check_result = 'y'", r["sql_preview"])
        self.assertIn("fact_amount = 3000", r["sql_preview"])
        self.assertIn("check_man = '汪燕玲'", r["sql_preview"])
        self.assertIn("QMS抽检合格；抽检5pcs", r["sql_preview"])
        self.assertIn("IF @@ROWCOUNT <> 1 BEGIN RAISERROR('cg_accept_account_state_changed', 16, 1) ROLLBACK TRAN RETURN END", r["sql_preview"])
        self.assertIn("duplicate_1001_blocked", r["sql_preview"])
        self.assertIn("rkd_id_collision", r["sql_preview"])
        self.assertIn("INSERT INTO kc_account_master", r["sql_preview"])
        self.assertEqual(r["smt_command"], "smt-accept-to-1001")
        self.assertTrue(r["smt_payload"]["lines"][0]["promote"])

        # Multi-record with allow_local_iqc_pass=True MUST reject
        with self.assertRaises(SmtOpsError) as ctx_multi:
            _ops(_make_fake("新单", "n")).accept_to_1001("2026005455", [1, 2], {1: "1-56-A2-1-05", 2: "1-56-A2-1-05"}, "wly", allow_local_iqc_pass=True)
        self.assertEqual(ctx_multi.exception.code, "single_record_required")

        # Rejected ('检验') and finalized ('已入库') MUST still hard-block even with allow_local_iqc_pass=True
        with self.assertRaises(SmtOpsError) as ctx_rej:
            _ops(_make_fake("检验", "n")).accept_to_1001("2026005455", [1], {1: "1-56-A2-1-05"}, "wly", allow_local_iqc_pass=True)
        self.assertEqual(ctx_rej.exception.code, "iqc_rejected")

        with self.assertRaises(SmtOpsError) as ctx_fin:
            _ops(_make_fake("已入库", "y")).accept_to_1001("2026005455", [1], {1: "1-56-A2-1-05"}, "wly", allow_local_iqc_pass=True)
        self.assertEqual(ctx_fin.exception.code, "already_finalized")

    def test_commit_extracts_actual_created_ids_strictly_and_fails_loud(self):
        captured: list[str] = []

        def fake_commit(sql_batch, db, note, session_file):
            captured.append(sql_batch)
            if "created_accept_no" in sql_batch:
                # Real erp.ps1 Show-Result / sentinel format with decoy PO number before sentinel
                return {"returncode": 0, "stdout": "po=2026003100\nNUVO_SMT_ACCEPT~2026005999~END\n[committed]\n", "stderr": ""}
            return {"returncode": 0, "stdout": "NUVO_SMT_1001~s202609999~END\n[committed]\n", "stderr": ""}

        fake_acc = FakePipeClient([{
            "perm": {"allowed": True, "noacct": False},
            "po": {
                "ok": True,
                "cols": ["stock_no", "stock_xh", "po_status", "line_status", "client_no", "supplier_name",
                         "stock_man", "money_code", "item_no", "item_name", "unit", "price", "po_qty", "delivered_qty"],
                "rows": [["2026003100", 1, "已确认", "", "22373", "长晶", "kss", "RMB", "1S3MBFJ112AQ", "贴片整流桥", "PCS", "0.46", "5000", "0"]],
            },
            "pend": {"ok": True, "cols": ["pend_qty"], "rows": [["0"]]},
            "dup": {"ok": True, "cols": ["accept_no", "record", "status"], "rows": []},
            "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5455"]]},
        }])
        ops = SmtErpOps(client=fake_acc, commit_runner=fake_commit)
        r_acc = ops.accept_new("2026003100", 1, 1000, "DLV-999", "wly", commit=True, note="测试实写收货", session_file="fake.json")
        self.assertEqual(r_acc["preview_accept_no"], "2026005455")
        self.assertEqual(r_acc["accept_no"], "2026005999")

        # Noise stdout without sentinel or exact header MUST fail-loud (never grab decoy PO number or stale preview)
        fake_acc2 = FakePipeClient([{
            "perm": {"allowed": True, "noacct": False},
            "po": {
                "ok": True,
                "cols": ["stock_no", "stock_xh", "po_status", "line_status", "client_no", "supplier_name",
                         "stock_man", "money_code", "item_no", "item_name", "unit", "price", "po_qty", "delivered_qty"],
                "rows": [["2026003100", 1, "已确认", "", "22373", "长晶", "kss", "RMB", "1S3MBFJ112AQ", "贴片整流桥", "PCS", "0.46", "5000", "0"]],
            },
            "pend": {"ok": True, "cols": ["pend_qty"], "rows": [["0"]]},
            "dup": {"ok": True, "cols": ["accept_no", "record", "status"], "rows": []},
            "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5455"]]},
        }])
        ops_bad = SmtErpOps(client=fake_acc2, commit_runner=lambda *a: {"returncode": 0, "stdout": "po 2026003100 ok\n[committed]\n", "stderr": ""})
        with self.assertRaises(SmtOpsError) as ctx_parse:
            ops_bad.accept_new("2026003100", 1, 1000, "DLV-999", "wly", commit=True, note="测试实写解析失败", session_file="fake.json")
        self.assertEqual(ctx_parse.exception.code, "created_id_parse_failed")

        # Desktop 010718 row with amount=0, should_amount=1000 promotes cleanly using should_amount
        fake_1001 = FakePipeClient([
            {
                "perm": {"allowed": True, "noacct": False},
                "op": {"ok": True, "cols": ["yhbh", "yhmc"], "rows": [["wly", "吴丽英"]]},
                "acc": {
                    "ok": True,
                    "cols": ["accept_no", "record", "client_no", "stock_no", "stock_xh", "item_no", "price",
                             "should_amount", "amount", "money", "status", "check_result", "delivery_no", "dept_no"],
                    "rows": [["2026005999", 1, "22373", "2026003100", 1, "1S3MBFJ112AQ", "0.46", "1000", "0", "0", "新单", "n", "DLV-999", "0111"]],
                },
                "dup1001": {"ok": True, "cols": [], "rows": []},
                "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5901"]]},
            },
            [{"item_no": "1S3MBFJ112AQ", "location": "1-56-A2-1-05", "amount_now": "500"}],
        ])
        ops2 = SmtErpOps(client=fake_1001, commit_runner=fake_commit)
        r_1001 = ops2.accept_to_1001(
            "2026005999", [1], {1: "1-56-A2-1-05"}, "wly",
            allow_local_iqc_pass=True, iqc_inspector="汪燕玲",
            commit=True, note="测试实写上架", session_file="fake.json",
        )
        self.assertEqual(r_1001["preview_1001_id"], "s202605901")
        self.assertEqual(r_1001["created_1001_id"], "s202609999")
        self.assertEqual(r_1001["rkd_id"], "s202609999")
        self.assertEqual(r_1001["lines"][0]["amount"], 1000.0)

    def test_production_smt_runner_path_and_check_accept_editable_fail_closed(self):
        calls = []

        def fake_smt_runner(verb, payload, db, note, session_file):
            calls.append((verb, payload, db, note, session_file))
            if verb == "smt-accept-new":
                return {"returncode": 0, "stdout": "NUVO_SMT_ACCEPT~2026006123~END\n[committed]\n", "stderr": ""}
            return {"returncode": 0, "stdout": "NUVO_SMT_1001~s202606123~END\n[committed]\n", "stderr": ""}

        fake_acc = FakePipeClient([{
            "perm": {"allowed": True, "noacct": False},
            "po": {
                "ok": True,
                "cols": ["stock_no", "stock_xh", "po_status", "line_status", "client_no", "supplier_name",
                         "stock_man", "money_code", "item_no", "item_name", "unit", "price", "po_qty", "delivered_qty"],
                "rows": [["2026003100", 1, "已确认", "", "22373", "长晶", "kss", "RMB", "1S3MBFJ112AQ", "贴片整流桥", "PCS", "0.46", "5000", "0"]],
            },
            "pend": {"ok": True, "cols": ["pend_qty"], "rows": [["0"]]},
            "dup": {"ok": True, "cols": ["accept_no", "record", "status"], "rows": []},
            "seq": {"ok": True, "cols": ["next_seq"], "rows": [["5455"]]},
        }])
        ops = SmtErpOps(client=fake_acc, smt_runner=fake_smt_runner)
        r_acc = ops.accept_new("2026003100", 1, 1000, "DLV-PROD-1", "wly", commit=True, note="生产路径实写", session_file="erp-wly-newnuvo.json")
        self.assertEqual(r_acc["accept_no"], "2026006123")
        self.assertEqual(calls[0][0], "smt-accept-new")
        self.assertEqual(calls[0][1]["allow_over"], False)

        # check_accept_line_editable MUST fail-closed when dup1001 query fails
        fake_fail_dup = FakePipeClient([{
            "acc": {"ok": True, "cols": ["status", "check_result"], "rows": [["新单", "n"]]},
            "dup1001": {"ok": False, "error": "pipe_timeout"},
        }])
        chk = SmtErpOps(client=fake_fail_dup).check_accept_line_editable("2026006123", 1)
        self.assertFalse(chk["editable"])
        self.assertEqual(chk["code"], "erp_query_failed")

    def test_scope_queries_omit_smt_filter_by_default_and_honor_smt_only(self):
        captured: list[str] = []

        class _RecClient:
            def query_dicts(self, sql, max_rows=200):
                captured.append(sql)
                return []

            def query_batch(self, jobs):
                for j in jobs:
                    if j["id"] == "q":
                        captured.append(j["sql"])
                return {j["id"]: {"ok": True, "cols": [], "rows": []} for j in jobs}

        ops = SmtErpOps(client=cast(Any, _RecClient()))
        ops.lookup_item_by_code("523KPA50011Q")
        ops.list_open_smt_pos(days=30)
        ops.list_smt_queue(days=14)
        ops.list_unaudited_1001_smt(days=14)
        ops.list_smt_pick_slips(days=14)
        for sql in captured:
            self.assertNotIn("LIKE 'N1S%'", sql)
        self.assertTrue(any("a.store_no" in s for s in captured))

        captured.clear()
        ops.lookup_item_by_code("N1S2FR10700BQ", smt_only=True)
        ops.list_open_smt_pos(days=30, smt_only=True)
        ops.list_smt_queue(days=14, smt_only=True)
        ops.list_unaudited_1001_smt(days=14, smt_only=True)
        ops.list_smt_pick_slips(days=14, smt_only=True)
        for sql in captured:
            self.assertIn("LIKE 'N1S%'", sql)

    def test_list_smt_queue_error_key_and_links_failure_not_silent(self):
        fake_q_err = FakePipeClient([
            {"q": {"ok": False, "error": "sql_syntax_boom"}, "links": {"ok": True, "cols": [], "rows": []}}
        ])
        with self.assertRaises(SmtOpsError) as ctx_q:
            _ops(fake_q_err).list_smt_queue(days=7)
        self.assertEqual(ctx_q.exception.code, "erp_query_failed")
        self.assertIn("sql_syntax_boom", ctx_q.exception.message)

        fake_links_err = FakePipeClient([
            {"q": {"ok": True, "cols": ["accept_no"], "rows": [["2026000001"]]}},
            {"links": {"ok": False, "error": "links_timeout"}},
        ])
        with self.assertRaises(SmtOpsError) as ctx_l:
            _ops(fake_links_err).list_smt_queue(days=7)
        self.assertEqual(ctx_l.exception.code, "erp_query_failed")
        self.assertIn("links_timeout", ctx_l.exception.message)

        fake_links_trunc = FakePipeClient([
            {"q": {"ok": True, "cols": ["accept_no"], "rows": [["2026000001"]]}},
            {"links": {"ok": True, "cols": ["plan_no", "plan_xh", "linked_1001_id", "linked_1001_status"], "rows": [], "truncated": True}},
        ])
        with self.assertRaises(SmtOpsError) as ctx_t:
            _ops(fake_links_trunc).list_smt_queue(days=7)
        self.assertEqual(ctx_t.exception.code, "erp_query_truncated")

    def test_default_erp_ps1_runner_refreshes_session_and_posix_state_dir(self):
        from unittest.mock import MagicMock, patch

        sess_file = os.path.join(self._td.name, "erp-wly-newnuvo.json")
        with (
            patch.object(_smt_ops, "_ensure_fresh_session") as mock_refresh,
            patch("os.path.isfile", return_value=True),
            patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="[committed]", stderr="")),
        ):
            res = _smt_ops.default_erp_ps1_runner("SELECT 1", "newnuvo", "审批通过测试", sess_file)
        self.assertEqual(res["returncode"], 0)
        mock_refresh.assert_called_once()

        # Verify default state dir on POSIX never produces literal D:\work\erp-state
        with patch("sys.platform", "darwin"), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ERP_STATE_DIR", None)
            self.assertNotIn("D:\\", _smt_ops._default_state_dir())

        # Verify resolve_* log warnings on exception instead of silently swallowing
        class _BoomClient:
            def query_batch(self, jobs):
                raise RuntimeError("pipe-down")

            def query_dicts(self, sql, max_rows=200):
                raise RuntimeError("pipe-down")

        boom_ops = SmtErpOps(client=cast(Any, _BoomClient()))
        with self.assertLogs(_smt_ops._log, level="WARNING") as cm:
            self.assertEqual(boom_ops.resolve_buyer(stock_no="PO1"), "")
            self.assertEqual(boom_ops.resolve_item_type("ITEM1"), "")
            self.assertEqual(boom_ops.resolve_accept_client_no("2026000001", 1), "")
        self.assertEqual(len(cm.output), 3)

    def test_default_erp_smt_runner_uses_tx_plan_file_and_cleans_up(self):
        import json
        from unittest.mock import MagicMock, patch

        sess_file = os.path.join(self._td.name, "erp-wly-newnuvo.json")
        captured: dict[str, Any] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            pf_idx = cmd.index("-PlanFile") + 1
            pf = cmd[pf_idx]
            captured["plan_path"] = pf
            with open(pf, encoding="utf-8") as fh:
                captured["plan_data"] = json.loads(fh.read())
            return MagicMock(returncode=0, stdout="NUVO_SMT_ACCEPT~2026009999~END\n[committed]", stderr="")

        with (
            patch.object(_smt_ops, "_ensure_fresh_session"),
            patch("os.path.isfile", return_value=True),
            patch("subprocess.run", side_effect=_fake_run),
        ):
            res = _smt_ops.default_erp_smt_runner(
                "smt-accept-new",
                {
                    "po_no": "2026003466",
                    "po_xh": 1,
                    "qty": "5",
                    "delivery_no": "DN-TEST",
                    "client_no": "20061",
                    "item_no": "IT1",
                },
                "newnuvo",
                "PDA收货测试",
                sess_file,
            )
        self.assertEqual(res["returncode"], 0)
        cmd = captured["cmd"]
        self.assertIn("tx-plan", cmd)
        self.assertIn("-TimeoutSec", cmd)
        self.assertEqual(cmd[cmd.index("-TimeoutSec") + 1], "35")
        self.assertIn("-Commit", cmd)
        self.assertNotIn("-SmtJsonB64", cmd)
        self.assertNotIn("-Note", cmd)
        self.assertEqual(captured["plan_data"]["op"], "smt-accept-new")
        self.assertEqual(captured["plan_data"]["note"], "PDA收货测试")
        self.assertFalse(os.path.exists(captured["plan_path"]))

        with (
            patch.object(_smt_ops, "_ensure_fresh_session"),
            patch("os.path.isfile", return_value=True),
        ):
            with self.assertRaises(SmtOpsError) as ctx_bad:
                _smt_ops.default_erp_smt_runner(
                    "smt-accept-new",
                    {"po_no": "BAD;SQL", "po_xh": 1, "qty": "1", "delivery_no": "D", "client_no": "C", "item_no": "I"},
                    "newnuvo",
                    "PDA收货测试",
                    sess_file,
                )
            self.assertEqual(ctx_bad.exception.code, "invalid_smt_payload")

    def test_pipe_client_timeout_parameter(self):
        client = _smt_ops.ErpPipeClient(pipe_path=os.path.join(self._td.name, "nonexistent.pipe"), timeout_s=0.15, retries=50)
        with self.assertRaises(SmtOpsError) as ctx:
            client.ping()
        self.assertEqual(ctx.exception.code, "erp_pipe_unavailable")


if __name__ == "__main__":
    unittest.main(verbosity=2)
