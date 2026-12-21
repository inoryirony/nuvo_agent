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


if __name__ == "__main__":
    unittest.main()
