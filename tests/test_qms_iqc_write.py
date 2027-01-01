import argparse
import io
import json
import os
import re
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
        self.assertIsNone(captured["exec_script"])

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

    def test_inspect_template_summary_slots_and_overrides(self) -> None:
        tpl = [""] * 128
        tpl[1], tpl[2] = "一般Ⅱ级", "4"
        tpl[3], tpl[5] = "表面无刮伤", "ok"
        tpl[16], tpl[17] = "一般Ⅱ级", "4"
        tpl[18], tpl[19] = "外形尺寸", "ok"
        tpl[46], tpl[47] = "S-3", "0"
        tpl[48], tpl[49] = "耐压测试", "ok"
        tpl[84], tpl[85] = "S-3", "0"
        tpl[86], tpl[87] = "RoHS标签", "ok"
        tpl[88], tpl[89], tpl[90] = "有害物质", "ok", ""
        tpl[91], tpl[92], tpl[93] = "包装附项", "S-3", "2.5"
        tpl[94], tpl[95], tpl[96] = "纸箱标识", "ok", ""
        tpl[100], tpl[101], tpl[102] = "特殊附项", "S-3", "1.5"
        tpl[103], tpl[104] = "封样比对", "ok"
        tpl[107], tpl[109] = "标签核对", "ok"

        self.assertEqual(len(q.VALID_ITEM_OVERRIDE_KEYS), 51)
        self.assertIn("备用2_2_min", q.VALID_ITEM_OVERRIDE_KEYS)

        base = q.inspect_template_summary(tpl, 100)
        by_sec = {s["section"]: s for s in base["sections"]}
        self.assertEqual(by_sec["外观"]["items"], ["表面无刮伤"])
        self.assertEqual(
            by_sec["外观"]["slots"],
            [{"item": "表面无刮伤", "cells": [{"key": "外观1_maj", "value": ""}, {"key": "外观1_min", "value": "ok"}]}],
        )
        self.assertEqual(
            by_sec["抗电强度"]["slots"],
            [{"item": "耐压测试", "cells": [{"key": "抗电1_cri", "value": "ok"}]}],
        )
        self.assertEqual(
            by_sec["环保特性"]["slots"][0],
            {"item": "RoHS标签", "cells": [{"key": "环保1_maj", "value": "ok"}]},
        )
        self.assertEqual(by_sec["备用1"]["title"], "包装附项")
        self.assertEqual(
            by_sec["备用1"]["slots"][0]["cells"],
            [{"key": "备用1_1_maj", "value": "ok"}, {"key": "备用1_1_min", "value": ""}],
        )
        self.assertEqual(by_sec["备用2"]["title"], "特殊附项")
        self.assertEqual(
            by_sec["备用2"]["slots"][1],
            {"item": "标签核对", "cells": [{"key": "备用2_2_maj", "value": ""}, {"key": "备用2_2_min", "value": "ok"}]},
        )

        # Override renders updated cell value and marks overridden=True
        overridden = q.inspect_template_summary(tpl, 100, item_overrides={"外观1_min": "NG(颜色偏黄)", "备用2_2_min": "NG"})
        o_by_sec = {s["section"]: s for s in overridden["sections"]}
        self.assertEqual(
            o_by_sec["外观"]["slots"][0]["cells"],
            [
                {"key": "外观1_maj", "value": ""},
                {"key": "外观1_min", "value": "NG(颜色偏黄)", "overridden": True},
            ],
        )
        self.assertEqual(
            o_by_sec["备用2"]["slots"][1]["cells"][1],
            {"key": "备用2_2_min", "value": "NG", "overridden": True},
        )

    def test_validate_item_overrides_and_cmd_create_reject_warnings(self) -> None:
        self.assertEqual(
            q.validate_item_overrides({"外观1_min": " NG\n偏黄 "}),
            {"外观1_min": "NG 偏黄"},
        )
        with self.assertRaisesRegex(ValueError, "不存在_key"):
            q.validate_item_overrides({"不存在_key": "NG"})
        with self.assertRaisesRegex(ValueError, "非法控制字符"):
            q.validate_item_overrides({"外观1_min": "NG\x00bad"})
        with self.assertRaisesRegex(ValueError, "必须全部为字符串"):
            q.validate_item_overrides({"外观1_min": 123})

        tpl = [""] * 128
        tpl[1], tpl[2], tpl[3], tpl[5] = "一般Ⅱ级", "4", "外观色差检查", "ok"
        pilots = {"u1": {"qms_name": "沈曙光", "inspector_num": 2}}
        item_row = [{
            "item_id": 123,
            "sku": "N500TEST",
            "item_name": "网罩",
            "spec": "CSD2X2",
            "supplier": "星圣",
            "category": "五金",
            "jp": "xs",
            "disabled": 0,
        }]

        def fake_ps1(cmd: list[str], **kwargs: object) -> object:
            in_idx = cmd.index("-InputJson") + 1
            out_idx = cmd.index("-OutJson") + 1
            payload = json.loads(Path(cmd[in_idx]).read_text(encoding="utf-8"))
            Path(cmd[out_idx]).write_text(
                json.dumps({"ok": True, "mode": "dry-run", "audit_flag": 0, "line_17": payload["txt_lines"][17]}),
                encoding="utf-8",
            )
            return argparse.Namespace(returncode=0, stdout="", stderr="")

        def make_args(item_notes_json: str) -> argparse.Namespace:
            return argparse.Namespace(
                inspector_ding_id="u1",
                delivery_no="2409313",
                qty=640,
                result="不合格",
                rohs="不测",
                defect_qty=640,
                defect_desc="颜色偏黄",
                ship_date="2026-12-22",
                po_no="20262313",
                level="普通",
                commit=False,
                note="",
                item_id=123,
                item_notes_json=item_notes_json,
                sample_qty=None,
                remark="",
                allow_dup=False,
                txt_dir="",
            )

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", return_value=item_row),
            mock.patch.object(q, "find_template", return_value=("sku", Path("N500TEST.txt"), tpl)),
            mock.patch.object(q.subprocess, "run", side_effect=fake_ps1),
        ):
            # 1. Unknown key fails closed before calling PS1
            buf_bad = io.StringIO()
            with redirect_stdout(buf_bad):
                rc_bad = q.cmd_create(make_args(json.dumps({"外观_错": "NG"}, ensure_ascii=False)))
            self.assertEqual(rc_bad, 1)
            self.assertIn("外观_错", buf_bad.getvalue())

            # 2. Reject without item_notes succeeds in dry-run but emits explicit warning
            buf_warn = io.StringIO()
            with redirect_stdout(buf_warn):
                rc_warn = q.cmd_create(make_args(""))
            self.assertEqual(rc_warn, 0)
            out_warn = json.loads(buf_warn.getvalue())
            self.assertEqual(out_warn["item_notes_applied"], {})
            self.assertEqual(out_warn["line_17"], "ok")
            self.assertTrue(any("item_notes" in w for w in out_warn.get("warnings", [])))

            # 3. Reject with valid item_notes updates both TXT line 17 and template_summary without warning
            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                rc_ok = q.cmd_create(make_args(json.dumps({"外观1_min": "NG(颜色偏黄)"}, ensure_ascii=False)))
            self.assertEqual(rc_ok, 0)
            out_ok = json.loads(buf_ok.getvalue())
            self.assertEqual(out_ok["item_notes_applied"], {"外观1_min": "NG(颜色偏黄)"})
            self.assertEqual(out_ok["line_17"], "NG(颜色偏黄)")
            self.assertEqual(
                out_ok["template_summary"]["sections"][0]["slots"][0]["cells"][1],
                {"key": "外观1_min", "value": "NG(颜色偏黄)", "overridden": True},
            )
            self.assertFalse(any("item_notes" in w for w in out_ok.get("warnings", [])))

    def test_cmd_create_supplier_override_and_conflict_guards(self) -> None:
        tpl = [""] * 128
        tpl[1], tpl[2], tpl[3], tpl[5] = "一般Ⅱ级", "4", "外观检查", "ok"
        pilots = {"u1": {"qms_name": "汪艳玲", "inspector_num": 3}}

        def make_args(item_id: int, supplier: str = "") -> argparse.Namespace:
            return argparse.Namespace(
                inspector_ding_id="u1",
                delivery_no="2106260",
                qty=10000,
                result="合格",
                rohs="不测",
                defect_qty=0,
                defect_desc="",
                ship_date="2026-12-25",
                po_no="2026003179",
                level="普通",
                commit=False,
                note="",
                item_id=item_id,
                item_notes_json="",
                sample_qty=32,
                remark="",
                allow_dup=False,
                supplier=supplier,
                txt_dir="",
            )

        captured_payloads: list[dict[str, object]] = []

        def fake_ps1(cmd: list[str], **kwargs: object) -> object:
            in_idx = cmd.index("-InputJson") + 1
            out_idx = cmd.index("-OutJson") + 1
            payload = json.loads(Path(cmd[in_idx]).read_text(encoding="utf-8"))
            captured_payloads.append(payload)
            Path(cmd[out_idx]).write_text(json.dumps({"ok": True, "mode": "dry-run", "audit_flag": 0}), encoding="utf-8")
            return argparse.Namespace(returncode=0, stdout="", stderr="")

        blank_row = [{
            "item_id": 48699, "sku": "N1RJ1401501AQ", "item_name": "金属膜电阻", "spec": "1.5K",
            "supplier_code": "", "supplier": "", "category": "电阻", "jp": "", "disabled": 0,
        }]
        filled_row = [{
            "item_id": 70563, "sku": "1RT1400911AQ", "item_name": "碳膜电阻", "spec": "910R",
            "supplier_code": "22280", "supplier": "杭州亚发泰电子有限公司", "category": "电阻", "jp": "hzyftdzyxgs", "disabled": 0,
        }]
        jp_blank_row = [{
            "item_id": 47387, "sku": "1RT1400911AQ", "item_name": "碳膜电阻", "spec": "910R",
            "supplier_code": "", "supplier": "", "category": "电阻", "jp": "hzyftdzyxgs", "disabled": 0,
        }]

        # 1. Empty supplier + empty jp + supplier="亚发泰" -> LIKE unique hit -> supplier_override + TXT line 7
        def sql_yft_unique(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(blank_row[0])]
            if "LIKE N'%亚发泰%'" in sql:
                return [{"name": "杭州亚发泰电子有限公司"}]
            return []

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_yft_unique),
            mock.patch.object(q, "find_template", return_value=("category", Path("电阻.txt"), tpl)),
            mock.patch.object(q.subprocess, "run", side_effect=fake_ps1),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(make_args(48699, supplier="亚发泰"))
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertEqual(captured_payloads[-1]["supplier_override"], "杭州亚发泰电子有限公司")
            self.assertEqual(captured_payloads[-1]["txt_lines"][6], "杭州亚发泰电子有限公司")

        # 2. Ambiguous fuzzy supplier -> fail-closed with candidate list
        def sql_multi(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(blank_row[0])]
            if "LIKE N'%杭州%'" in sql:
                return [{"name": "杭州亚发泰电子有限公司"}, {"name": "杭州东昊电子有限公司"}]
            return []

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_multi),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(make_args(48699, supplier="杭州"))
            self.assertEqual(rc, 1)
            self.assertIn("杭州亚发泰电子有限公司", buf.getvalue())
            self.assertIn("杭州东昊电子有限公司", buf.getvalue())

        # 3. Unknown supplier -> fail-closed
        def sql_none(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(blank_row[0])]
            return []

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_none),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(make_args(48699, supplier="不存在的假厂家XYZ"))
            self.assertEqual(rc, 1)
            self.assertIn("未在供应商表中找到", buf.getvalue())

        # 4. Existing supplier + compatible supplier (unique abbrev / code / full name) -> ok, empty override
        def sql_filled_compat(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(filled_row[0])]
            if "LIKE N'%亚发泰%'" in sql:
                return [{"name": "杭州亚发泰电子有限公司"}]
            return []

        for compat in ("亚发泰", "22280", "杭州亚发泰电子有限公司"):
            with (
                mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
                mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_filled_compat),
                mock.patch.object(q, "find_template", return_value=("category", Path("电阻.txt"), tpl)),
                mock.patch.object(q.subprocess, "run", side_effect=fake_ps1),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = q.cmd_create(make_args(70563, supplier=compat))
                self.assertEqual(rc, 0, f"{compat}: {buf.getvalue()}")
                self.assertEqual(captured_payloads[-1]["supplier_override"], "")

        # 4b. Existing supplier + overly broad substring/single-char must fail-closed (no substring bypass)
        def sql_filled_broad(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(filled_row[0])]
            if "LIKE N'%电子%'" in sql or "LIKE N'%杭州%'" in sql:
                return [{"name": "杭州亚发泰电子有限公司"}, {"name": "杭州东昊电子有限公司"}]
            return []

        for broad in ("电子", "杭州", "a"):
            with (
                mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
                mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_filled_broad),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = q.cmd_create(make_args(70563, supplier=broad))
                self.assertEqual(rc, 1, f"{broad} should fail-closed")
                self.assertIn("不一致", buf.getvalue())

        # 5. Existing supplier + conflicting supplier -> fail-closed
        def sql_filled_conflict(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(filled_row[0])]
            return [{"name": "杭州东昊电子有限公司"}]

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_filled_conflict),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(make_args(70563, supplier="杭州东昊电子有限公司"))
            self.assertEqual(rc, 1)
            self.assertIn("不一致", buf.getvalue())

        # 5b. Empty name/jp but non-empty supplier_code conflicts with resolved supplier -> fail-closed
        code_only_row = [{
            "item_id": 99999, "sku": "TESTSKU", "item_name": "电阻", "spec": "1K",
            "supplier_code": "22280", "supplier": "", "category": "电阻", "jp": "", "disabled": 0,
        }]

        def sql_code_conflict(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(code_only_row[0])]
            if "AS code" in sql:
                return [{"code": "99999"}]
            if "杭州东昊电子有限公司" in sql:
                return [{"name": "杭州东昊电子有限公司"}]
            return []

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_code_conflict),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(make_args(99999, supplier="杭州东昊电子有限公司"))
            self.assertEqual(rc, 1)
            self.assertIn("供应商编号", buf.getvalue())

        # 5c. len(q)==1 on empty supplier hints >=2 chars; >=10 LIKE candidates hint truncation
        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_none),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(make_args(48699, supplier="亚"))
            self.assertEqual(rc, 1)
            self.assertIn("至少需 2 个字符", buf.getvalue())

        def sql_many(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(blank_row[0])]
            if "LIKE" in sql:
                return [{"name": f"杭州测试供应商{i}"} for i in range(10)]
            return []

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_many),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(make_args(48699, supplier="杭州"))
            self.assertEqual(rc, 1)
            self.assertIn("结果已截断", buf.getvalue())

        # 6. Unique jianpin + conflicting supplier -> fail-closed
        def sql_jp_conflict(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(jp_blank_row[0])]
            if "hzyftdzyxgs" in sql:
                return [{"name": "杭州亚发泰电子有限公司"}]
            return [{"name": "杭州东昊电子有限公司"}]

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=sql_jp_conflict),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(make_args(47387, supplier="杭州东昊电子有限公司"))
            self.assertEqual(rc, 1)
            self.assertIn("不一致", buf.getvalue())

        # 7. LIKE wildcard escaping prevents %/_/[ injection
        self.assertEqual(q._escape_sql_like("A[B]%C_D'E"), "A[[]B][%]C[_]D''E")

        # 8. PS1 contract: parameterized @supOv, conflict check, supplier_source in both audit & outObj, UTF-8 BOM + pure CRLF
        ps1_path = Path(__file__).resolve().parents[1] / "services" / "kustom_qms" / "qms_iqc_write_exec.ps1"
        raw_ps1 = ps1_path.read_bytes()
        self.assertTrue(raw_ps1.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(raw_ps1.replace(b"\r\n", b"").count(b"\n"), 0)
        ps1_text = raw_ps1.decode("utf-8-sig")
        for needle in (
            "@supOv",
            "conflicts with",
            "供应商编号",
            "exceeds max length 200",
            "ambiguous in NUVOSQL.dbo.供应商表",
            "'supplier_override'",
            "'item_jp'",
        ):
            self.assertIn(needle, ps1_text)
        self.assertEqual(ps1_text.count("supplier_source = $supplierSource"), 2)

    def test_lookup_allow_sku_fallback_and_create_allow_supplier_override(self) -> None:
        # 1. Default (no --allow-sku-fallback) still returns missing_item_record
        def fake_missing_no_fb(sql: str) -> list[dict[str, object]]:
            if "SELECT id," in sql and "FROM NUVOSQL.dbo.供应商表" in sql:
                return [{"id": 2499, "code": "22613", "name": "深圳市立创电子商务有限公司", "jp": "szslcdzswyxgs"}]
            if "SELECT DISTINCT" in sql:
                return [{"name": "深圳市立创电子商务有限公司"}]
            if "AND (" in sql:
                return []
            raise AssertionError(f"Unexpected fallback SQL without flag: {sql}")

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_missing_no_fb),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="N1SQ1005601AQ", qty=100, supplier_code="22613", supplier_code_map=""))
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["resolution_status"], "missing_item_record")

        # 2. --allow-sku-fallback succeeds when all matched rows share the exact same template
        def fake_fb_ok(sql: str) -> list[dict[str, object]]:
            if "SELECT id," in sql and "FROM NUVOSQL.dbo.供应商表" in sql:
                return [{"id": 2499, "code": "22613", "name": "深圳市立创电子商务有限公司", "jp": "szslcdzswyxgs"}]
            if "SELECT DISTINCT" in sql:
                return [{"name": "深圳市立创电子商务有限公司"}]
            if "AND (" in sql:
                return []
            return [
                {"item_id": 60040, "sku": "N1SQ1005601AQ", "item_name": "贴片磁珠", "spec": "", "supplier_code": "", "supplier": "深圳市博信源科技有限公司\r\n", "category": "磁珠", "disabled": 0},
                {"item_id": 58443, "sku": "N1SQ1005601AQ", "item_name": "贴片磁珠", "spec": "", "supplier_code": "", "supplier": "深圳兴中扬电子科技有限公司", "category": "磁珠", "disabled": 0},
            ]

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_fb_ok),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
            mock.patch.object(q, "_probe_template_shares", return_value=(True, True)),
            mock.patch.object(q, "find_template", return_value=("tech", Path("N1SQ1005601AQ.txt"), ["x"] * 10)),
            mock.patch.object(q, "inspect_template_summary", return_value={"ok": True}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="N1SQ1005601AQ", qty=100, supplier_code="22613", supplier_code_map="", allow_sku_fallback=True))
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["resolution_status"], "resolved_sku_fallback")
            self.assertTrue(out["supplier_fallback_used"])
            self.assertEqual(out["resolved_qms_supplier"], "深圳市立创电子商务有限公司")
            self.assertEqual(out["count"], 1)
            self.assertEqual(out["items"][0]["item_id"], 60040)
            self.assertEqual(out["items"][0]["supplier"], "深圳市立创电子商务有限公司")
            self.assertEqual(out["items"][0]["supplier_code"], "22613")
            self.assertEqual(out["items"][0]["original_item_supplier"], "深圳市博信源科技有限公司")
            self.assertEqual(out["items"][0]["original_item_supplier_code"], "")
            self.assertEqual(out["items"][0]["supplier_source"], "erp_supplier_cross_sku")

        # 2b. Disabled (SKU, supplier) row blocks fallback (item_disabled)
        def fake_disabled_pair(sql: str) -> list[dict[str, object]]:
            if "SELECT id," in sql and "FROM NUVOSQL.dbo.供应商表" in sql:
                return [{"id": 2499, "code": "22613", "name": "深圳市立创电子商务有限公司", "jp": "szslcdzswyxgs"}]
            if "SELECT DISTINCT" in sql:
                return [{"name": "深圳市立创电子商务有限公司"}]
            if "ISNULL(停用, 0) <> 0" in sql:
                return [{"item_id": 61234}]
            if "AND (" in sql:
                return []
            raise AssertionError(f"Should not run fallback SQL after item_disabled: {sql}")

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_disabled_pair),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="N1SQ1005601AQ", qty=100, supplier_code="22613", supplier_code_map="", allow_sku_fallback=True))
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["resolution_status"], "item_disabled")

        # 2c. >20 active rows triggers truncated fail-closed (ambiguous_item_record)
        def fake_fb_truncated(sql: str) -> list[dict[str, object]]:
            if "SELECT id," in sql and "FROM NUVOSQL.dbo.供应商表" in sql:
                return [{"id": 2499, "code": "22613", "name": "深圳市立创电子商务有限公司", "jp": "szslcdzswyxgs"}]
            if "SELECT DISTINCT" in sql:
                return [{"name": "深圳市立创电子商务有限公司"}]
            if "ISNULL(停用, 0) <> 0" in sql or "AND (" in sql:
                return []
            self.assertIn("TOP 21", sql)
            return [{"item_id": i, "sku": "N1SQ1005601AQ", "item_name": "磁珠", "spec": "", "supplier_code": "", "supplier": f"S{i}", "category": "磁珠", "disabled": 0} for i in range(21)]

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_fb_truncated),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="N1SQ1005601AQ", qty=100, supplier_code="22613", supplier_code_map="", allow_sku_fallback=True))
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["resolution_status"], "ambiguous_item_record")
            self.assertTrue(out.get("truncated"))

        # 2d. Mixed template_found=True/False fails closed; category template with different item_name/spec fails closed
        def fake_mixed_tpl(sku: str, cat: str) -> tuple[str | None, Path | None, list[str]]:
            return ("cat", Path("磁珠.txt"), ["x"] * 10) if cat == "磁珠" else (None, None, [])

        def fake_fb_mixed(sql: str) -> list[dict[str, object]]:
            if "SELECT id," in sql and "FROM NUVOSQL.dbo.供应商表" in sql:
                return [{"id": 2499, "code": "22613", "name": "深圳市立创电子商务有限公司", "jp": "szslcdzswyxgs"}]
            if "SELECT DISTINCT" in sql:
                return [{"name": "深圳市立创电子商务有限公司"}]
            if "ISNULL(停用, 0) <> 0" in sql or "AND (" in sql:
                return []
            return [
                {"item_id": 60040, "sku": "N1SQ1005601AQ", "item_name": "贴片磁珠", "spec": "A", "supplier_code": "", "supplier": "甲", "category": "磁珠", "disabled": 0},
                {"item_id": 58443, "sku": "N1SQ1005601AQ", "item_name": "贴片磁珠", "spec": "A", "supplier_code": "", "supplier": "乙", "category": "", "disabled": 0},
            ]

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_fb_mixed),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
            mock.patch.object(q, "_probe_template_shares", return_value=(True, True)),
            mock.patch.object(q, "find_template", side_effect=fake_mixed_tpl),
            mock.patch.object(q, "inspect_template_summary", return_value={"ok": True}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="N1SQ1005601AQ", qty=100, supplier_code="22613", supplier_code_map="", allow_sku_fallback=True))
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["resolution_status"], "ambiguous_item_record")

        # 3. --allow-sku-fallback fails closed (ambiguous_item_record) when templates differ or category specs differ
        def fake_diff_tpl(sku: str, cat: str) -> tuple[str, Path, list[str]]:
            return ("cat", Path(f"{cat}.txt"), ["x"] * 10)

        def fake_fb_diff(sql: str) -> list[dict[str, object]]:
            if "SELECT id," in sql and "FROM NUVOSQL.dbo.供应商表" in sql:
                return [{"id": 2499, "code": "22613", "name": "深圳市立创电子商务有限公司", "jp": "szslcdzswyxgs"}]
            if "SELECT DISTINCT" in sql:
                return [{"name": "深圳市立创电子商务有限公司"}]
            if "ISNULL(停用, 0) <> 0" in sql or "AND (" in sql:
                return []
            return [
                {"item_id": 60040, "sku": "N1SQ1005601AQ", "item_name": "贴片磁珠", "spec": "", "supplier_code": "", "supplier": "甲厂", "category": "分类A", "disabled": 0},
                {"item_id": 58443, "sku": "N1SQ1005601AQ", "item_name": "贴片磁珠", "spec": "", "supplier_code": "", "supplier": "乙厂", "category": "分类B", "disabled": 0},
            ]

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_fb_diff),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
            mock.patch.object(q, "_probe_template_shares", return_value=(True, True)),
            mock.patch.object(q, "find_template", side_effect=fake_diff_tpl),
            mock.patch.object(q, "inspect_template_summary", return_value={"ok": True}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="N1SQ1005601AQ", qty=100, supplier_code="22613", supplier_code_map="", allow_sku_fallback=True))
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["resolution_status"], "ambiguous_item_record")

        def fake_fb_diff_spec(sql: str) -> list[dict[str, object]]:
            if "SELECT id," in sql and "FROM NUVOSQL.dbo.供应商表" in sql:
                return [{"id": 2499, "code": "22613", "name": "深圳市立创电子商务有限公司", "jp": "szslcdzswyxgs"}]
            if "SELECT DISTINCT" in sql:
                return [{"name": "深圳市立创电子商务有限公司"}]
            if "ISNULL(停用, 0) <> 0" in sql or "AND (" in sql:
                return []
            return [
                {"item_id": 60040, "sku": "N1SQ1005601AQ", "item_name": "贴片磁珠", "spec": "0603", "supplier_code": "", "supplier": "甲", "category": "磁珠", "disabled": 0},
                {"item_id": 58443, "sku": "N1SQ1005601AQ", "item_name": "贴片磁珠", "spec": "0805", "supplier_code": "", "supplier": "乙", "category": "磁珠", "disabled": 0},
            ]

        with (
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_fb_diff_spec),
            mock.patch.object(q, "_load_supplier_code_map", return_value={}),
            mock.patch.object(q, "_probe_template_shares", return_value=(True, True)),
            mock.patch.object(q, "find_template", return_value=("category", Path("磁珠.txt"), ["x"] * 10)),
            mock.patch.object(q, "inspect_template_summary", return_value={"ok": True}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_lookup(argparse.Namespace(sku="N1SQ1005601AQ", qty=100, supplier_code="22613", supplier_code_map="", allow_sku_fallback=True))
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["resolution_status"], "ambiguous_item_record")

        # 4. --allow-sku-fallback reports share_unreachable when tech share down OR cat share needed & down
        for shares in ((False, False), (False, True), (True, False)):
            with (
                mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_fb_ok),
                mock.patch.object(q, "_load_supplier_code_map", return_value={}),
                mock.patch.object(q, "_probe_template_shares", return_value=shares),
                mock.patch.object(q, "find_template", return_value=(None, None, [])),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = q.cmd_lookup(argparse.Namespace(sku="N1SQ1005601AQ", qty=100, supplier_code="22613", supplier_code_map="", allow_sku_fallback=True))
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf.getvalue())["resolution_status"], "share_unreachable", f"shares={shares}")

        # 5. cmd_create --allow-supplier-override: exact match succeeds, fuzzy/missing/empty/over50/disabled/dup-code fail
        pilots = {"u1": {"qms_name": "汪燕玲", "inspector_num": 3}}
        existing_item = [
            {
                "item_id": 60040,
                "sku": "N1SQ1005601AQ",
                "item_name": "贴片磁珠",
                "spec": "spec",
                "supplier_code": "22586",
                "supplier": "深圳市博信源科技有限公司",
                "category": "磁珠",
                "jp": "szsbxykjyxgs",
                "disabled": 0,
            }
        ]

        def make_create_args(supplier: str, allow_override: bool) -> argparse.Namespace:
            return argparse.Namespace(
                inspector_ding_id="u1",
                delivery_no="2600018",
                qty=100,
                result="合格",
                rohs="不测",
                defect_qty=0,
                defect_desc="",
                ship_date="2026-12-25",
                po_no="2026003456",
                level="普通",
                commit=False,
                note="",
                item_id=60040,
                item_notes_json="",
                sample_qty=None,
                remark="",
                allow_dup=False,
                supplier=supplier,
                allow_supplier_override=allow_override,
                txt_dir="",
            )

        captured: dict[str, object] = {}

        def fake_ps1(cmd: list[str], **kwargs: object) -> object:
            in_idx = cmd.index("-InputJson") + 1
            out_idx = cmd.index("-OutJson") + 1
            captured.clear()
            captured.update(json.loads(Path(cmd[in_idx]).read_text(encoding="utf-8")))
            Path(cmd[out_idx]).write_text(json.dumps({"ok": True, "mode": "dry-run", "supplier_source": "supplier_override_cross_sku"}), encoding="utf-8")
            return argparse.Namespace(returncode=0, stdout="", stderr="")

        def fake_ov_exact(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(existing_item[0])]
            self.assertNotIn("LIKE", sql)
            if "N'深圳市立创电子商务有限公司'" in sql:
                return [{"name": "深圳市立创电子商务有限公司\r\n", "code": "22613", "disabled": 0}]
            if "N'已停用厂商'" in sql:
                return [{"name": "已停用厂商", "code": "99999", "disabled": 1}]
            if "N'重名异码厂商'" in sql:
                return [
                    {"name": "重名异码厂商", "code": "10001", "disabled": 0},
                    {"name": "重名异码厂商", "code": "10002", "disabled": 0},
                ]
            return []

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_ov_exact),
            mock.patch.object(q, "find_template", return_value=("tech", Path("N1SQ1005601AQ.txt"), ["x"] * 10)),
            mock.patch.object(q, "inspect_template_summary", return_value={"ok": True}),
            mock.patch.object(q, "render_147_txt_lines", return_value=(["x"] * 155, 8)),
            mock.patch.object(q.subprocess, "run", side_effect=fake_ps1),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = q.cmd_create(make_create_args("深圳市立创电子商务有限公司", True))
            self.assertEqual(rc, 0)
            self.assertTrue(captured["allow_supplier_override"])
            self.assertEqual(captured["supplier_override"], "深圳市立创电子商务有限公司")

            for bad_sup, expected in (
                ("立创电子", "禁止模糊匹配"),
                ("", "非空 --supplier"),
                ("甲" * 51, "最大长度 50"),
                ("已停用厂商", "已停用"),
                ("重名异码厂商", "不同编码或名称"),
            ):
                b = io.StringIO()
                with redirect_stdout(b):
                    rc_bad = q.cmd_create(make_create_args(bad_sup, True))
                self.assertEqual(rc_bad, 1, f"{bad_sup!r} should fail")
                self.assertIn(expected, b.getvalue())

        # Without --allow-supplier-override, conflicting supplier is still blocked
        def fake_no_ov_conflict(sql: str) -> list[dict[str, object]]:
            if "FROM NUVOSQL.dbo.商品表" in sql:
                return [dict(existing_item[0])]
            return [{"name": "深圳市立创电子商务有限公司"}]

        with (
            mock.patch.object(q, "load_pilot_inspectors", return_value=pilots),
            mock.patch.object(q, "run_qms_readonly_sql", side_effect=fake_no_ov_conflict),
        ):
            buf4 = io.StringIO()
            with redirect_stdout(buf4):
                rc4 = q.cmd_create(make_create_args("深圳市立创电子商务有限公司", False))
            self.assertEqual(rc4, 1)
            self.assertIn("不一致", buf4.getvalue())

        # 6. PS1 contract for allow_supplier_override, strict bool, length 50, txt sync, audit fields & UTF-8 BOM + pure CRLF
        ps1_path = Path(__file__).resolve().parents[1] / "services" / "kustom_qms" / "qms_iqc_write_exec.ps1"
        raw_ps1 = ps1_path.read_bytes()
        self.assertTrue(raw_ps1.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(raw_ps1.replace(b"\r\n", b"").count(b"\n"), 0)
        ps1_text = raw_ps1.decode("utf-8-sig")
        for needle in (
            "-is [bool]",
            "exceeds max length 50",
            "$txtLines[6] = $supplier",
            "original_item_supplier = $origSupplier",
            "'supplier_override_cross_sku'",
            "allow_supplier_override requires non-empty supplier_override",
        ):
            self.assertIn(needle, ps1_text)
        self.assertNotIn("LIKE", ps1_text.split("if ($allowSupplierOverride)", 1)[1].split("} elseif", 1)[0])

        # 7. Adapter schema MUST NOT expose allow_supplier_override to AI agent
        adapter_text = (Path(__file__).resolve().parents[1] / "adapters" / "qms" / "qms_iqc_adapter.py").read_text(encoding="utf-8")
        self.assertNotIn("allow_supplier_override", adapter_text)
        self.assertNotIn("allow-supplier-override", adapter_text)

    def test_qms_iqc_seq_global_prefix_lock_and_cross_date_dedup(self) -> None:
        ps1_path = Path(__file__).resolve().parents[1] / "services" / "kustom_qms" / "qms_iqc_write_exec.ps1"
        raw_ps1 = ps1_path.read_bytes()
        # UTF-8 BOM + strict CRLF
        self.assertTrue(raw_ps1.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(raw_ps1.replace(b"\r\n", b"").count(b"\n"), 0)

        ps1_text = raw_ps1.decode("utf-8-sig")
        seq_section = ps1_text.split("# 3. Compute daily seq 送货序号", 1)[1].split("# 4. Compute 厂家批次", 1)[0]

        # Must lock globally by daily YYMMDD prefix with UPDLOCK/HOLDLOCK
        self.assertIn("WITH (UPDLOCK, HOLDLOCK)", seq_section)
        self.assertIn("WHERE 送货序号 LIKE @seqPrefix", seq_section)
        self.assertIn('$seqPrefix = "$yymmdd%"', seq_section)
        self.assertIn("Add-Param $cmdSeq '@seqPrefix'", seq_section)

        # Must NOT regress to narrow per-inspector or exact-midnight datetime equality filter
        self.assertNotIn("送货日期 = CAST(@dt AS datetime)", seq_section)
        self.assertNotIn("WHERE 检验人员 = @ins", seq_section)

        # Extract the real `-match "..."` regex from PS1 source and compile it directly
        match_expr = re.search(r'-match\s+"([^"]+)"', seq_section)
        self.assertIsNotNone(match_expr, "Step 3 must contain -match regex on 送货序号")
        assert match_expr is not None
        ps1_regex_template = match_expr.group(1)
        self.assertIn(r"(\d{3,})", ps1_regex_template)

        # Simulate allocation against cross-date, non-midnight timestamp, multi-inspector, and >=1000 rows
        def allocate_next_seq(ship_date: str, inspector_num: int, existing_rows: list[dict[str, str]]) -> str:
            yymmdd = ship_date[2:4] + ship_date[5:7] + ship_date[8:10]
            pat_str = ps1_regex_template.replace("$([regex]::Escape($yymmdd))", re.escape(yymmdd))
            pat = re.compile(pat_str)
            # SQL `WHERE 送货序号 LIKE @seqPrefix` matches every row starting with YYMMDD
            # regardless of 检验人员 or whether 送货日期 carries HH:MM:SS / differs from midnight.
            matched = [r["送货序号"].strip() for r in existing_rows if r["送货序号"].strip().startswith(yymmdd)]
            max_seq = 0
            for s in matched:
                m = pat.match(s)
                if m:
                    max_seq = max(max_seq, int(m.group(1)))
            next_seq = max_seq + 1
            if next_seq > 999:
                raise RuntimeError("daily sequence overflow (>999)")
            return f"{yymmdd}{next_seq:03d}.{inspector_num}"

        existing_db_rows = [
            # Same-day draft with non-midnight timestamp from another inspector
            {"检验人员": "检验员B", "送货日期": "2026-04-16 14:35:22", "送货序号": "260416002.2"},
            # Cross-date draft whose 送货日期 differs but carries the 260416 prefix
            {"检验人员": "检验员C", "送货日期": "2026-04-15 23:59:10", "送货序号": "260416004.3"},
            # Legacy row without .inspectorNum suffix
            {"检验人员": "检验员A", "送货日期": "2026-04-16 09:00:01", "送货序号": "260416005"},
            # Previous-day high sequence must be ignored by prefix filter
            {"检验人员": "检验员A", "送货日期": "2026-04-15 00:00:00", "送货序号": "260415099.1"},
        ]
        # Inspector 1 must allocate 260416006.1 (no collision with 002/004/005)
        self.assertEqual(allocate_next_seq("2026-04-16", 1, existing_db_rows), "260416006.1")
        # Next day starts cleanly at 001
        self.assertEqual(allocate_next_seq("2026-04-17", 1, existing_db_rows), "260417001.1")
        # Historical >=1000 row must NOT be silently skipped; must trigger >999 overflow guard
        overflow_rows = [
            *existing_db_rows,
            {"检验人员": "检验员D", "送货日期": "2026-04-16 18:00:00", "送货序号": "2604161000.4"},
        ]
        with self.assertRaisesRegex(RuntimeError, "overflow"):
            allocate_next_seq("2026-04-16", 1, overflow_rows)


if __name__ == "__main__":
    unittest.main()
