import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from services.kustom_qms import qms_iqc_write as q


class QmsIqcWriteTest(unittest.TestCase):
    def test_aql_matches_live_mbr10200ct(self):
        self.assertEqual(q.compute_aql_sampling(300, "S-3", "2.5"), ("5", "0", "1"))
        self.assertEqual(q.compute_aql_sampling(300, "S-3", "1.5"), ("8", "0", "1"))
        self.assertEqual(q.compute_aql_sampling(100, "一般Ⅱ级", "4"), ("20", "2", "3"))
        self.assertEqual(q.compute_aql_sampling(2, "一般Ⅱ级", "1.5"), ("2", "0", "1"))

    def test_label16_star_replacement(self):
        self.assertEqual(q.label16_of("M3*8*10"), "M3×8×10")

    def test_render_155_lines_exact_positions(self):
        tpl = [""] * 128
        tpl[0] = "外观"
        tpl[1] = "一般Ⅱ级"
        tpl[2] = "4"
        tpl[3] = "包装标识齐全，包装良好。"
        tpl[5] = "ok"
        tpl[6] = "表面为黑色，正反面平整，光滑。"
        tpl[8] = "ok"
        tpl[15] = "尺寸"
        tpl[16] = "一般Ⅱ级"
        tpl[17] = "4"
        tpl[18] = "外形尺寸mm："
        tpl[19] = "ok"
        tpl[56] = "材质"
        tpl[57] = "S-3"
        tpl[58] = "1.5"
        tpl[59] = "泡沫"
        tpl[60] = "ok"
        tpl[111] = "W15"
        tpl[113] = "游标卡尺"

        lines, max_n = q.render_155_txt_lines(
            tpl,
            level="普通",
            delivery_no=2400817,
            po_no="PO2026003089",
            seq_no_placeholder="261210021.3",
            item_name="EVA垫",
            spec="10*10*2",
            supplier="测试供应商",
            qty=100,
            sku="N510EVA001AQ",
            inspector="汪艳玲",
            ship_date="2026-12-10",
            result="合格",
            rohs_result="不测",
            defect_desc="",
        )
        self.assertEqual(len(lines), 155)
        self.assertEqual(max_n, 20)
        self.assertEqual(lines[0], "普通")
        self.assertEqual(lines[1], "2400817")
        self.assertEqual(lines[2], "PO2026003089")
        self.assertEqual(lines[3], "261210021.3")
        self.assertEqual(lines[7], "NK-QJ-16-W15")
        self.assertEqual(lines[8], "100")
        self.assertEqual(lines[9], "见抽样方案")
        self.assertEqual(lines[10], "N510EVA001AQ")
        self.assertEqual(lines[11], "游标卡尺")
        self.assertEqual(lines[12], "一般Ⅱ级")
        self.assertEqual(lines[13], "20")
        self.assertEqual(lines[14], "4.0")
        self.assertEqual(lines[15], "包装标识齐全，包装良好。")
        self.assertEqual(lines[17], "ok")
        self.assertEqual(lines[18], "Ac:2")
        self.assertEqual(lines[25], "Re:3")
        self.assertEqual(lines[29], "一般Ⅱ级")
        self.assertEqual(lines[30], "20")
        self.assertEqual(lines[35], "Ac:2")
        self.assertEqual(lines[45], "Re:3")
        self.assertEqual(lines[76], "S-3")
        self.assertEqual(lines[77], "8")
        self.assertEqual(lines[82], "Ac:0")
        self.assertEqual(lines[86], "Re:1")
        self.assertEqual(lines[110], "不测")
        self.assertEqual(lines[143], "")
        self.assertEqual(lines[144], "汪艳玲")
        self.assertEqual(lines[145], "2026-12-10")
        self.assertEqual(lines[146], "     √合格   不合格")
        self.assertEqual(lines[147], "")
        self.assertEqual(lines[148], "")

    def test_gbk_encoding_clean_and_alias(self):
        tpl = [""] * 128
        tpl[1], tpl[2], tpl[3], tpl[5] = "S-3", "2.5", "外包装标识齐全", "ok"
        lines, _ = q.render_147_txt_lines(
            tpl, level="普通", delivery_no=12345, po_no="0000", seq_no_placeholder="261210001.2",
            item_name="螺钉", spec="M3×8", supplier="测试厂", qty=500, sku="N123*45",
            inspector="沈曙光", ship_date="2026-12-10", result="不合格", rohs_result="不测",
            defect_desc="2颗滑牙",
        )
        raw = q.validate_155_txt_roundtrip(lines, {144: "2颗滑牙", 147: "     合格   √不合格"})
        decoded = raw.decode("gbk").split("\r\n")
        self.assertEqual(decoded[-1], "")
        self.assertEqual(len(decoded) - 1, 155)
        self.assertEqual(decoded[143], "2颗滑牙")
        self.assertEqual(decoded[146], "     合格   √不合格")

    def test_invariants_reject_contradictory_126_0(self):
        with self.assertRaises(ValueError):
            q.validate_iqc_invariants(qty=126, sample_qty=20, defect_qty=0, result="不合格", defect_desc="变形")
        with self.assertRaises(ValueError):
            q.validate_iqc_invariants(qty=126, sample_qty=20, defect_qty=20, result="不合格", defect_desc="  ")
        with self.assertRaises(ValueError):
            q.validate_iqc_invariants(qty=126, sample_qty=20, defect_qty=1, result="合格", defect_desc="")

    def test_invariants_reject_out_of_bounds_quantities(self):
        with self.assertRaises(ValueError):
            q.validate_iqc_invariants(qty=126, sample_qty=20, defect_qty=127, result="不合格", defect_desc="超量")
        with self.assertRaises(ValueError):
            q.validate_iqc_invariants(qty=126, sample_qty=-5, defect_qty=0, result="合格", defect_desc="")
        with self.assertRaises(ValueError):
            q.validate_iqc_invariants(qty=126, sample_qty=200, defect_qty=0, result="合格", defect_desc="")
        # Valid pass & reject pass cleanly
        q.validate_iqc_invariants(qty=126, sample_qty=20, defect_qty=0, result="合格", defect_desc="")
        q.validate_iqc_invariants(qty=126, sample_qty=20, defect_qty=20, result="不合格", defect_desc="20只不良")

    def test_roundtrip_rejects_wrong_line_count_and_embedded_newline_and_bad_gbk(self):
        good = [""] * 155
        q.validate_155_txt_roundtrip(good)
        with self.assertRaises(ValueError):
            q.validate_155_txt_roundtrip([""] * 147)
        bad_nl = list(good)
        bad_nl[10] = "SKU\nINJECT"
        with self.assertRaises(ValueError):
            q.validate_155_txt_roundtrip(bad_nl)
        bad_gbk = list(good)
        bad_gbk[143] = "emoji🔥不可编码"
        with self.assertRaises(ValueError):
            q.validate_155_txt_roundtrip(bad_gbk)

    def test_load_pilot_inspectors_and_sample_qty_default_none(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "pilot.json"
            cfg.write_text(
                json.dumps({"pilot_inspectors": {"uid-1": {"qms_name": "汪艳玲", "seq_suffix": ".3"}}}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"NUVO_QMS_IQC_PILOT_FILE": str(cfg)}):
                loaded = q.load_pilot_inspectors()
                self.assertIn("uid-1", loaded)
                self.assertEqual(loaded["uid-1"]["qms_name"], "汪艳玲")

            # Missing config reports explicit missing-config message instead of generic unlisted
            missing = Path(td) / "missing.json"
            with mock.patch.dict(os.environ, {"NUVO_QMS_IQC_PILOT_FILE": str(missing)}):
                with mock.patch.object(q, "PILOT_INSPECTORS", {}):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = q.cmd_create(argparse.Namespace(inspector_ding_id="uid-1"))
                    self.assertEqual(rc, 1)
                    self.assertIn("未找到 QMS 来料检验试点白名单配置", buf.getvalue())

        # Verify CLI default for --sample-qty is None (falls back to auto_sample instead of 0)
        with mock.patch.object(
            q.sys,
            "argv",
            [
                "qms_iqc_write.py",
                "create",
                "--inspector-ding-id",
                "uid-1",
                "--item-id",
                "1",
                "--delivery-no",
                "123",
                "--qty",
                "100",
                "--result",
                "合格",
            ],
        ):
            captured = {}
            with mock.patch.object(q, "cmd_create", side_effect=lambda a: (captured.setdefault("args", a), 0)[1]):
                rc = q.main()
            self.assertEqual(rc, 0)
            self.assertIsNone(captured["args"].sample_qty)

    def test_run_qms_readonly_sql_delegates_to_shared_runner(self):
        captured = {}

        def fake_run_sql(jobs, max_rows=201, timeout=90, exec_script=None):
            captured.update(jobs=jobs, max_rows=max_rows, timeout=timeout, exec_script=exec_script)
            return [{"id": "q1", "ok": True, "cols": ["sku", "qty"], "rows": [["N123", 10]]}]

        with mock.patch.object(q._qms_query, "run_sql", side_effect=fake_run_sql):
            rows = q.run_qms_readonly_sql("SELECT 1")
        self.assertEqual(rows, [{"sku": "N123", "qty": 10}])
        self.assertEqual(captured["jobs"], [("q1", "SELECT 1")])
        self.assertEqual(captured["max_rows"], 50)
        self.assertEqual(captured["timeout"], 20)
        self.assertEqual(captured["exec_script"], q.QMS_EXEC_PS1)

        with mock.patch.object(q._qms_query, "run_sql", return_value=[{"id": "q1", "ok": False, "error": "boom"}]):
            with self.assertRaisesRegex(RuntimeError, "qms_exec.ps1 SQL error: boom"):
                q.run_qms_readonly_sql("SELECT 1")

        with mock.patch.object(q._qms_query, "run_sql", return_value=[]):
            self.assertEqual(q.run_qms_readonly_sql("SELECT 1"), [])

    def test_pilot_config_path_honors_nuvo_qms_root_and_standalone_cli(self):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as td:
            root_cfg = Path(td) / "qms-iqc-pilot.json"
            root_cfg.write_text(
                json.dumps({"pilot_inspectors": {"uid-root": {"qms_name": "沈曙光", "inspector_num": "2"}}}),
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if k != "NUVO_QMS_IQC_PILOT_FILE"}
            env["NUVO_QMS_ROOT"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(q._pilot_config_path(), root_cfg)
                loaded = q.load_pilot_inspectors()
                self.assertIn("uid-root", loaded)

        script = Path(__file__).resolve().parents[1] / "services" / "kustom_qms" / "qms_iqc_write.py"
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [sys.executable, str(script), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=clean_env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("lookup", proc.stdout)

    def test_pilot_inspectors_fail_closed_when_env_configured_or_malformed(self):
        # Module-level PILOT_INSPECTORS is empty by default (no import-time disk read)
        self.assertEqual(q.PILOT_INSPECTORS, {})

        with tempfile.TemporaryDirectory() as td:
            bad_json = Path(td) / "qms-iqc-pilot.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            with mock.patch.dict(os.environ, {"NUVO_QMS_IQC_PILOT_FILE": str(bad_json)}):
                self.assertEqual(q.load_pilot_inspectors(), {})

            bad_root = Path(td) / "arr.json"
            bad_root.write_text("[1, 2]", encoding="utf-8")
            with mock.patch.dict(os.environ, {"NUVO_QMS_IQC_PILOT_FILE": str(bad_root)}):
                self.assertEqual(q.load_pilot_inspectors(), {})

            # Even if legacy PILOT_INSPECTORS dict is populated, explicit NUVO_QMS_ROOT /
            # NUVO_QMS_IQC_PILOT_FILE fails closed instead of falling back to stale cache.
            missing_dir = Path(td) / "empty-root"
            missing_dir.mkdir()
            env = {k: v for k, v in os.environ.items() if k != "NUVO_QMS_IQC_PILOT_FILE"}
            env["NUVO_QMS_ROOT"] = str(missing_dir)
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(q, "PILOT_INSPECTORS", {"uid-stale": {"qms_name": "旧缓存"}}),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = q.cmd_create(argparse.Namespace(inspector_ding_id="uid-stale"))
                self.assertEqual(rc, 1)
                self.assertIn("未找到 QMS 来料检验试点白名单配置", buf.getvalue())

    def test_single_source_of_truth_and_ps1_security(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        # Duplicate vendor/kustom-qms must be removed
        self.assertFalse((repo_root / "vendor" / "kustom-qms").exists())

        ps1_text = (repo_root / "services" / "kustom_qms" / "qms_iqc_write_exec.ps1").read_text(encoding="utf-8-sig")
        self.assertNotIn("@('汪艳玲'", ps1_text)
        self.assertNotIn("@('汪燕玲'", ps1_text)
        self.assertNotIn("@(2,3)", ps1_text)
        self.assertIn("qms-iqc-pilot.json", ps1_text)
        self.assertIn("audit_warning", ps1_text)
        audit_idx = ps1_text.index("write-audit.jsonl")
        self.assertIn("audit_log_written", ps1_text[audit_idx:])
        audit_block = ps1_text.split("AppendAllText($AuditLog", 1)[-1].split("} else {", 1)[0]
        self.assertIn("$auditWarning", audit_block)
        self.assertNotIn("catch {}", audit_block)

    def test_supplier_code_map_and_share_probe_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            map_file = Path(td) / "map.json"
            map_file.write_text(
                json.dumps({"erp_to_qms": {"SUP01": {"qms_code": "Q01", "qms_name": "测试厂"}}}, ensure_ascii=False),
                encoding="utf-8",
            )
            loaded = q._load_supplier_code_map(str(map_file))
            self.assertEqual(loaded["SUP01"]["qms_code"], "Q01")
            self.assertEqual(q._load_supplier_code_map(str(Path(td) / "missing.json")), {})

        # Strict lookup returns missing_supplier_code / ambiguous_supplier_code fail-closed
        with (
            mock.patch.object(q, "run_qms_readonly_sql", return_value=[]),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="ABC", qty=10, supplier_code="BAD", supplier_code_map=""))
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["resolution_status"], "missing_supplier_code")

        with (
            mock.patch.object(
                q,
                "run_qms_readonly_sql",
                return_value=[{"id": 1, "code": "X", "name": "A"}, {"id": 2, "code": "X", "name": "B"}],
            ),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="ABC", qty=10, supplier_code="X", supplier_code_map=""))
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["resolution_status"], "ambiguous_supplier_code")

        with mock.patch.object(Path, "is_dir", side_effect=OSError("SMB down")):
            self.assertEqual(q._probe_template_shares(), (False, False))

    def test_lookup_strips_crlf_and_deduplicates_supplier_names(self) -> None:
        calls: list[str] = []

        def fake_sql(sql: str) -> list[dict[str, object]]:
            calls.append(sql)
            if "FROM NUVOSQL.dbo.供应商表 WHERE" in sql and "简拼,N'')))) =" not in sql:
                return [
                    {"id": 1, "code": "00146", "name": "杭州昊能纸塑包装有限公司", "jp": "hzhn"},
                    {"id": 2, "code": "00146", "name": "杭州昊能纸塑包装有限公司\r\n", "jp": "hzhn"},
                ]
            if "SELECT DISTINCT" in sql:
                return [{"name": "杭州昊能纸塑包装有限公司\r\n"}]
            return []

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_sql),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="SKU1", qty=10, supplier_code="00146", supplier_code_map=""))
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["resolution_status"], "missing_item_record")
            self.assertEqual(out["qms_supplier_names"], ["杭州昊能纸塑包装有限公司"])
            self.assertIn("CHAR(13)", calls[0])
            self.assertIn("CHAR(10)", calls[0])

    def test_lookup_jianpin_fallback_unique_vs_ambiguous(self) -> None:
        # Case 1: unique jianpin resolves blank supplier row in 商品表 and backfills supplier name
        def fake_unique(sql: str) -> list[dict[str, object]]:
            if "SELECT id," in sql and "FROM NUVOSQL.dbo.供应商表" in sql:
                return [{"id": 370, "code": "00028", "name": "现金购买*", "jp": "xjgmz"}]
            if "SELECT DISTINCT" in sql:
                return [{"name": "现金购买*"}]
            self.assertIn("LOWER(LTRIM(RTRIM(ISNULL(简拼,N'')))) = N'xjgmz'", sql)
            return [
                {
                    "item_id": 50586,
                    "sku": "N710A98M000AQ",
                    "item_name": "A98M模块",
                    "spec": "",
                    "supplier_code": "",
                    "supplier": "",
                    "category": "外协件类",
                    "disabled": 0,
                }
            ]

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_unique),
            mock.patch.object(q, "_load_supplier_code_map", return_value={"00028": {"qms_code": "00028", "qms_name": "现金购买*"}}),
            mock.patch.object(q, "_probe_template_shares", return_value=(True, True)),
            mock.patch.object(q, "find_template", return_value=("tech", Path("N710.txt"), ["line"] * 10)),
            mock.patch.object(q, "inspect_template_summary", return_value={"ok": True}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="N710A98M000AQ", qty=1000, supplier_code="00028", supplier_code_map=""))
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["resolution_status"], "ok")
            self.assertEqual(out["items"][0]["item_id"], 50586)
            self.assertEqual(out["items"][0]["supplier"], "现金购买*")

        # Case 2: ambiguous jianpin must NOT add jp fallback clause
        item_sql_seen: list[str] = []

        def fake_ambiguous(sql: str) -> list[dict[str, object]]:
            if "SELECT id," in sql and "FROM NUVOSQL.dbo.供应商表" in sql:
                return [{"id": 10, "code": "00999", "name": "甲厂", "jp": "dupjp"}]
            if "SELECT DISTINCT" in sql:
                return [{"name": "甲厂"}, {"name": "乙厂"}]
            item_sql_seen.append(sql)
            return []

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_ambiguous),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="SKU2", qty=10, supplier_code="00999", supplier_code_map=""))
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["resolution_status"], "missing_item_record")
            self.assertEqual(len(item_sql_seen), 1)
            self.assertNotIn("dupjp", item_sql_seen[0])

    def test_cmd_create_jianpin_backfill_and_fail_closed(self) -> None:
        base_args = argparse.Namespace(
            inspector_ding_id="u1",
            delivery_no="2600010",
            qty=100,
            result="合格",
            rohs="不测",
            defect_qty=0,
            defect_desc="",
            ship_date="2026-12-23",
            po_no="0000",
            level="普通",
            commit=False,
            note="",
            item_id=50586,
            item_notes_json="",
            sample_qty=None,
            remark="",
            allow_dup=False,
            txt_dir="",
        )
        pilots = {"u1": {"qms_name": "汪燕玲", "inspector_num": 3}}
        blank_item = [
            {
                "item_id": 50586,
                "sku": "N710A98M000AQ",
                "item_name": "A98M模块",
                "spec": "spec",
                "supplier": "",
                "category": "外协件类",
                "jp": "xjgmz",
                "disabled": 0,
            }
        ]

        # Unique jianpin backfills supplier into rendered TXT payload
        captured_payload: dict[str, object] = {}

        def fake_render(*args: object, **kwargs: object) -> tuple[list[str], int]:
            captured_payload["supplier"] = kwargs.get("supplier")
            return (["x"] * 155, 8)

        def fake_unique_create(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(blank_item[0])]
            return [{"name": "现金购买*"}]

        def fake_ps1(cmd: list[str], **kwargs: object) -> object:
            out_idx = cmd.index("-OutJson") + 1
            Path(cmd[out_idx]).write_text(json.dumps({"ok": True}), encoding="utf-8")
            return argparse.Namespace(returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_unique_create),
            mock.patch.object(q, "find_template", return_value=("tech", Path("N710.txt"), ["line"] * 10)),
            mock.patch.object(q, "inspect_template_summary", return_value={"ok": True}),
            mock.patch.object(q, "render_147_txt_lines", side_effect=fake_render),
            mock.patch.object(q.subprocess, "run", side_effect=fake_ps1),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(base_args)
            self.assertEqual(rc, 0)
            self.assertEqual(captured_payload["supplier"], "现金购买*")

        # Ambiguous jianpin fails closed instead of writing empty supplier
        def fake_ambiguous_create(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return blank_item
            return [{"name": "现金购买*"}, {"name": "他厂"}]

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_ambiguous_create),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(base_args)
            self.assertEqual(rc, 1)
            self.assertIn("无法通过简拼唯一解析", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
