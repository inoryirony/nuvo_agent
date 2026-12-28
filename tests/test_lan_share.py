#!/usr/bin/env python3
"""Comprehensive unit & real-file / real-UNC tests for lan_share.py."""
from __future__ import annotations

import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from services.lan_share import lan_share


def _try_import(mod_name: str) -> Any:
    try:
        return importlib.import_module(mod_name)
    except ImportError:  # pragma: no cover - optional in non-Office dev envs
        return None


_openpyxl = _try_import("openpyxl")
_docx = _try_import("docx")
_fitz = _try_import("fitz")
_HAS_OFFICE_DEPS = all(m is not None for m in (_openpyxl, _docx, _fitz))


def run_cli(*argv: str) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = lan_share.main(list(argv))
    return code, buf.getvalue().strip()


@unittest.skipUnless(_HAS_OFFICE_DEPS, "openpyxl/python-docx/pymupdf are required for full LanShareTest")
class LanShareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lan_share_test_"))
        self.bom_dir = self.tmp / "syq_bom"
        self.proc_dir = self.tmp / "process_docs"
        self.secret_dir = self.tmp / "dm_only"
        self.outside_dir = self.tmp / "outside"
        for d in (self.bom_dir, self.proc_dir, self.secret_dir, self.outside_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Create realistic factory BOM structure inside syq_bom
        fender_dir = self.bom_dir / "Fender产品明细"
        ashly_dir = self.bom_dir / "ASHLY产品明细"
        fender_dir.mkdir()
        ashly_dir.mkdir()

        # Real .xlsx BOM with 2 sheets
        openpyxl = _openpyxl
        assert openpyxl is not None

        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "主BOM"
        ws1.append(["位号", "物料编码", "物料名称", "规格型号", "用量", "备注"])
        ws1.append(["C12", "EC-100U25V-01", "电解电容", "100uF 25V 105℃ 尼吉康", 2, "功放前级滤波"])
        ws1.append(["R45", "RS-10K025W-03", "金属膜电阻", "10KΩ 1/4W 1%", 4, "主通道偏置"])
        ws1.append(["U3", "IC-NE5532P-01", "双运放芯片", "NE5532P DIP-8 TI", 1, "可代换料号 NJM5532D"])
        ws2 = wb.create_sheet("变更记录")
        ws2.append(["日期", "变更内容", "变更人"])
        ws2.append(["2026-11-18", "C12 电容耐压由 16V 升级为 25V，改善维修返修率", "寿燕琴"])
        wb.save(fender_dir / "Fender_F100_功放材料明细表.xlsx")
        wb.close()

        # Temp Office lock file that must be ignored
        (fender_dir / "~$Fender_F100_功放材料明细表.xlsx").write_text("lock", encoding="utf-8")

        # CSV in GBK inside ashly_dir
        (ashly_dir / "ASHLY_PEMA_备件清单.csv").write_bytes(
            "料号,名称,规格,维修注意事项\nSP-8801,散热风扇,24V 8025 双滚珠,更换时注意风向朝外\n".encode("gb18030")
        )

        # Process doc (.docx + .txt) inside process_docs
        docx = _docx
        assert docx is not None

        d = docx.Document()
        d.add_paragraph("CSD1X2 喇叭装配工艺指导书")
        tbl = d.add_table(rows=2, cols=3)
        tbl.rows[0].cells[0].text = "工序"
        tbl.rows[0].cells[1].text = "胶水型号"
        tbl.rows[0].cells[2].text = "固化时间"
        tbl.rows[1].cells[0].text = "磁路粘接"
        tbl.rows[1].cells[1].text = "乐泰326+7649促进剂"
        tbl.rows[1].cells[2].text = "室温24小时"
        d.save(self.proc_dir / "CSD1X2工艺指导书.docx")

        # Real PDF inside process_docs using PyMuPDF
        fitz = _fitz
        assert fitz is not None

        pdf = fitz.open()
        page = pdf.new_page()
        page.insert_text((72, 72), "TEST_PDF_TOKEN_9941 Process Spec Rev 2.1")
        pdf.save(self.proc_dir / "焊接参数标准.pdf")
        pdf.close()

        # Secret file in dm_only and outside secret
        (self.secret_dir / "price_note.txt").write_text("CONFIDENTIAL_DM_ONLY_TOKEN_7788\n", encoding="utf-8")
        (self.outside_dir / "escape_secret.txt").write_text("SHOULD_NEVER_BE_READ_9999\n", encoding="utf-8")

        self.cfg_path = self.tmp / "lan-shares.json"
        self.audit_path = self.tmp / "audit.jsonl"
        os.environ["LAN_SHARE_AUDIT_LOG"] = str(self.audit_path)

        cfg = {
            "version": 1,
            "admins": ["admin_mll", "admin_mtz"],
            "shares": {
                "syq_bom": {
                    "name": "小寿产品明细表（材料明细表）",
                    "description": "寿燕琴共享的材料明细表",
                    "path": str(self.bom_dir),
                    "aliases": ["产品明细表", "材料明细表", "BOM"],
                    "enabled": True,
                    "allow_in_group": True,
                    "allow_users": {
                        "yaohu": "姚虎",
                        "caiweiming": "蔡谓明",
                        "admin_mll": "马凌良",
                    },
                },
                "process_docs": {
                    "name": "工艺文件库",
                    "description": "装配与焊接工艺指导书",
                    "path": str(self.proc_dir),
                    "aliases": ["工艺文件"],
                    "enabled": True,
                    "allow_in_group": True,
                    "allow_users": {
                        "shenshuguang": "沈曙光",
                        "admin_mll": "马凌良",
                    },
                },
                "dm_only_dir": {
                    "name": "私聊专享机密目录",
                    "description": "仅允许私聊访问",
                    "path": str(self.secret_dir),
                    "enabled": True,
                    "allow_in_group": False,
                    "allow_users": {
                        "yaohu": "姚虎",
                    },
                },
                "offline_syq": {
                    "name": "离线主机测试",
                    "description": "测试关机主机快速失败",
                    "path": r"\\SYQ-OFFLINE-NOEXIST-999\7. 产品明细表",
                    "enabled": True,
                    "allow_in_group": True,
                    "allow_users": {
                        "yaohu": "姚虎",
                    },
                },
            },
        }
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def tearDown(self) -> None:
        os.environ.pop("LAN_SHARE_AUDIT_LOG", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_per_folder_user_isolation(self) -> None:
        # Unauthorized user sees 0 shares and gets denied everywhere
        code, out = run_cli("shares", "--config", str(self.cfg_path), "--caller", "wangxiaolian")
        self.assertEqual(code, 0)
        self.assertIn("没有已开通", out)
        self.assertNotIn("syq_bom", out)
        self.assertNotIn("process_docs", out)

        code, out = run_cli("list", "--config", str(self.cfg_path), "--caller", "wangxiaolian", "--share", "syq_bom")
        self.assertNotEqual(code, 0)
        self.assertIn("无权访问", out)
        self.assertNotIn(str(self.bom_dir), out)

        # caiweiming sees ONLY syq_bom, denied on process_docs
        code, out = run_cli("shares", "--config", str(self.cfg_path), "--caller", "caiweiming")
        self.assertEqual(code, 0)
        self.assertIn("syq_bom", out)
        self.assertNotIn("process_docs", out)

        code, out = run_cli("list", "--config", str(self.cfg_path), "--caller", "caiweiming", "--share", "process_docs")
        self.assertNotEqual(code, 0)
        self.assertIn("无权访问", out)

        # shenshuguang sees ONLY process_docs, denied on syq_bom
        code, out = run_cli("shares", "--config", str(self.cfg_path), "--caller", "shenshuguang")
        self.assertEqual(code, 0)
        self.assertIn("process_docs", out)
        self.assertNotIn("syq_bom", out)

        code, out = run_cli("list", "--config", str(self.cfg_path), "--caller", "shenshuguang", "--share", "syq_bom")
        self.assertNotEqual(code, 0)

    def test_list_search_read_grep_xlsx_and_csv(self) -> None:
        # list ignores ~$ temp lock files
        code, out = run_cli("list", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "syq_bom", "--path", "Fender产品明细")
        self.assertEqual(code, 0)
        self.assertIn("Fender_F100_功放材料明细表.xlsx", out)
        self.assertNotIn("~$Fender", out)

        # search by filename
        code, out = run_cli("search", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "syq_bom", "--query", "F100 功放")
        self.assertEqual(code, 0)
        self.assertIn("Fender产品明细/Fender_F100_功放材料明细表.xlsx", out)

        # grep across files (multi-token AND)
        code, out = run_cli("grep", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "syq_bom", "--query", "100uF 尼吉康")
        self.assertEqual(code, 0)
        self.assertIn("EC-100U25V-01", out)
        self.assertIn("主BOM", out)

        # read second sheet of xlsx
        code, out = run_cli(
            "read", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "syq_bom",
            "--path", "Fender产品明细/Fender_F100_功放材料明细表.xlsx", "--sheet", "变更记录",
        )
        self.assertEqual(code, 0)
        self.assertIn("16V 升级为 25V", out)

        # read GBK CSV
        code, out = run_cli(
            "read", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "syq_bom",
            "--path", "ASHLY产品明细/ASHLY_PEMA_备件清单.csv",
        )
        self.assertEqual(code, 0)
        self.assertIn("散热风扇", out)
        self.assertIn("风向朝外", out)

    def test_docx_and_pdf_and_legacy_xls(self) -> None:
        code, out = run_cli(
            "read", "--config", str(self.cfg_path), "--caller", "shenshuguang", "--share", "process_docs",
            "--path", "CSD1X2工艺指导书.docx",
        )
        self.assertEqual(code, 0)
        self.assertIn("乐泰326+7649促进剂", out)

        code, out = run_cli(
            "read", "--config", str(self.cfg_path), "--caller", "shenshuguang", "--share", "process_docs",
            "--path", "焊接参数标准.pdf",
        )
        self.assertEqual(code, 0)
        self.assertIn("TEST_PDF_TOKEN_9941", out)

        # If real legacy .xls exists on Rover host (E:\工艺文件\辅料用量26.11.9.xls), verify xlrd reads it cleanly via BytesIO!
        real_xls = Path(r"E:\工艺文件\辅料用量26.11.9.xls")
        if os.name == "nt" and real_xls.is_file():
            content = lan_share.read_excel_bytes(real_xls.read_bytes(), ".xls", sheet="", row_start=1, row_limit=10)
            self.assertIn("工作表列表", content)

    def test_group_chat_policy(self) -> None:
        # Allowed in DM
        code, out = run_cli(
            "read", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "dm_only_dir",
            "--path", "price_note.txt",
        )
        self.assertEqual(code, 0)
        self.assertIn("CONFIDENTIAL_DM_ONLY_TOKEN_7788", out)

        # Blocked in group chat
        code, out = run_cli(
            "read", "--config", str(self.cfg_path), "--caller", "yaohu", "--is-group",
            "--share", "dm_only_dir", "--path", "price_note.txt",
        )
        self.assertNotEqual(code, 0)
        self.assertIn("仅限私聊", out)
        self.assertNotIn("CONFIDENTIAL_DM_ONLY_TOKEN_7788", out)

        # Admin actions blocked in group chat too (P1-2)
        for act in ("admin_list", "grant", "revoke"):
            code, out = run_cli(
                act, "--config", str(self.cfg_path), "--caller", "admin_mll", "--is-group",
                "--share", "process_docs", "--user-id", "wangxiaolian",
            )
            self.assertNotEqual(code, 0)
            self.assertIn("仅限私聊", out)

    def test_path_traversal_ads_and_reserved_names_blocked(self) -> None:
        bad_paths = (
            "../outside/escape_secret.txt",
            r"..\outside\escape_secret.txt",
            str(self.outside_dir / "escape_secret.txt"),
            r"\\127.0.0.1\C$\Windows",
            "Fender产品明细/Fender_F100_功放材料明细表.xlsx::$DATA",
            "NUL",
            "Fender产品明细/CON.txt",
        )
        for bad in bad_paths:
            code, out = run_cli(
                "read", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "syq_bom", f"--path={bad}",
            )
            self.assertNotEqual(code, 0, f"Expected deny for {bad}, got: {out}")
            self.assertNotIn("SHOULD_NEVER_BE_READ_9999", out)

    def test_dash_prefixed_query_and_pagination_no_skip(self) -> None:
        # P0-5: --query=-12V must not crash argparse
        neg_file = self.bom_dir / "power_spec.txt"
        neg_file.write_text("Rail A: -12V 500mA\nRail B: +12V 500mA\n", encoding="utf-8")
        code, out = run_cli(
            "grep", f"--config={self.cfg_path}", "--caller=yaohu", "--share=syq_bom", "--query=-12V",
        )
        self.assertEqual(code, 0, out)
        self.assertIn("-12V 500mA", out)

        # P1-4: Large CSV triggering MAX_OUTPUT_CHARS truncation computes exact next_row without skipping!
        big_csv = self.bom_dir / "big_bom.csv"
        lines = ["序号,料号,长说明"]
        for i in range(1, 120):
            lines.append(f"{i},MAT-{i:04d}," + ("X" * 220))
        big_csv.write_text("\n".join(lines), encoding="utf-8")
        code, out = run_cli(
            "read", f"--config={self.cfg_path}", "--caller=yaohu", "--share=syq_bom",
            "--path=big_bom.csv", "--row-start=1", "--row-limit=100",
        )
        self.assertEqual(code, 0)
        import re
        m_last = re.search(r"第 1–(\d+) 行", out)
        m_next = re.search(r"row_start=(\d+)", out)
        self.assertIsNotNone(m_last, out[:300])
        self.assertIsNotNone(m_next, out[-300:])
        assert m_last is not None and m_next is not None
        self.assertEqual(int(m_next.group(1)), int(m_last.group(1)) + 1)

        # Out-of-range row_start gives clean message instead of "第 999–998 行"
        code, out = run_cli(
            "read", f"--config={self.cfg_path}", "--caller=yaohu", "--share=syq_bom",
            "--path=big_bom.csv", "--row-start=999", "--row-limit=20",
        )
        self.assertEqual(code, 0)
        self.assertIn("无更多内容", out)

    def test_concurrent_grant_and_legacy_list_revoke(self) -> None:
        # P0-4: Legacy list allow_users can be revoked cleanly
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["shares"]["legacy_list_share"] = {
            "name": "旧列表格式目录",
            "path": str(self.proc_dir),
            "enabled": True,
            "allow_users": ["u_old_1", "u_old_2"],
        }
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        code, out = run_cli(
            "revoke", f"--config={self.cfg_path}", "--caller=admin_mll",
            "--share=legacy_list_share", "--user-id=u_old_1",
        )
        self.assertEqual(code, 0, out)
        self.assertIn("已收回", out)
        after = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("u_old_1", after["shares"]["legacy_list_share"]["allow_users"])
        self.assertIn("u_old_2", after["shares"]["legacy_list_share"]["allow_users"])

        # P0-4: Concurrent grant threads never lose updates
        import concurrent.futures
        new_users = [(f"conc_u_{i}", f"测试员{i}") for i in range(6)]
        def _do_grant(pair: tuple[str, str]) -> int:
            uid, uname = pair
            c, _ = lan_share.action_grant(str(self.cfg_path), "admin_mll", "process_docs", uid, uname, False)
            return c
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            codes = list(ex.map(_do_grant, new_users))
        self.assertTrue(all(c == 0 for c in codes))
        final_allow = json.loads(self.cfg_path.read_text(encoding="utf-8"))["shares"]["process_docs"]["allow_users"]
        for uid, _ in new_users:
            self.assertIn(uid, final_allow, f"Lost concurrent grant for {uid}!")

    def test_offline_unc_fast_fail(self) -> None:
        if os.name != "nt":
            self.skipTest("UNC SMB probe runs on Windows")
        t0 = time.monotonic()
        code, out = run_cli("list", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "offline_syq")
        elapsed = time.monotonic() - t0
        self.assertNotEqual(code, 0)
        self.assertLess(elapsed, 6.0, f"Offline UNC took too long: {elapsed:.2f}s")
        self.assertIn("关机", out)

    def test_real_windows_unc_access(self) -> None:
        if os.name != "nt":
            self.skipTest("Real Windows UNC test runs on Windows")
        unc_path = r"\\127.0.0.1\erp-exports"
        if not os.path.isdir(unc_path):
            self.skipTest("Local UNC share \\\\127.0.0.1\\erp-exports not available")
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["shares"]["local_unc"] = {
            "name": "本机UNC实测共享",
            "path": unc_path,
            "enabled": True,
            "allow_users": {"yaohu": "姚虎"},
        }
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        code, out = run_cli("list", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "local_unc")
        self.assertEqual(code, 0, f"Real UNC list failed: {out}")
        self.assertIn("本机UNC实测共享", out)

    def test_admin_grant_revoke_and_audit(self) -> None:
        # Non-admin denied
        code, out = run_cli("admin_list", "--config", str(self.cfg_path), "--caller", "yaohu")
        self.assertNotEqual(code, 0)
        self.assertIn("仅管理员", out)

        code, out = run_cli("grant", "--config", str(self.cfg_path), "--caller", "yaohu", "--share", "process_docs", "--user-id", "yaohu", "--user-name", "姚虎")
        self.assertNotEqual(code, 0)

        # Admin lists all
        code, out = run_cli("admin_list", "--config", str(self.cfg_path), "--caller", "admin_mll")
        self.assertEqual(code, 0)
        self.assertIn("syq_bom", out)
        self.assertIn("process_docs", out)

        # Admin grants wangxiaolian on process_docs -> immediately works
        code, out = run_cli(
            "grant", "--config", str(self.cfg_path), "--caller", "admin_mll",
            "--share", "process_docs", "--user-id", "wangxiaolian", "--user-name", "王晓连",
        )
        self.assertEqual(code, 0)
        code, out = run_cli("list", "--config", str(self.cfg_path), "--caller", "wangxiaolian", "--share", "process_docs")
        self.assertEqual(code, 0)
        self.assertIn("CSD1X2工艺指导书.docx", out)

        # Admin revokes wangxiaolian -> immediately blocked
        code, out = run_cli(
            "revoke", "--config", str(self.cfg_path), "--caller", "admin_mll",
            "--share", "process_docs", "--user-id", "wangxiaolian",
        )
        self.assertEqual(code, 0)
        code, out = run_cli("list", "--config", str(self.cfg_path), "--caller", "wangxiaolian", "--share", "process_docs")
        self.assertNotEqual(code, 0)

        # Audit log recorded allow, deny, and target_user_id
        records = [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(any(r["ok"] is True and r["action"] == "grant" and r["target_user_id"] == "wangxiaolian" for r in records))
        self.assertTrue(any(r["ok"] is False and r["action"] == "admin_list" for r in records))


    @unittest.skipUnless(sys.platform == "win32", "Windows UNC path semantics")
    def test_unc_share_root_boundary(self):
        r"""Regression: Windows UNC share root `\\host\share` must allow child paths
        while rejecting sibling shares, prefix-spoofed shares, and traversal."""
        root = r"\\SYQ\7. 产品明细表"
        self.assertTrue(lan_share._is_within_root(root, root))
        self.assertTrue(lan_share._is_within_root(root, root + "\\"))
        self.assertTrue(lan_share._is_within_root(root, r"\\SYQ\7. 产品明细表\SK20BT明细表20241218.xls"))
        self.assertTrue(lan_share._is_within_root(root, r"\\SYQ\7. 产品明细表\泰国\FR-212前置板组件清单-泰国.xlsx"))
        self.assertTrue(lan_share._is_within_root(root, r"\\?\UNC\SYQ\7. 产品明细表\a.xlsx"))
        self.assertTrue(lan_share._is_within_root(r"\\?\unc\syq\7. 产品明细表", r"\\SYQ\7. 产品明细表\a.xlsx"))
        # Escape cases MUST remain blocked
        self.assertFalse(lan_share._is_within_root(root, r"\\SYQ\7. 产品明细表2\a.xlsx"))
        self.assertFalse(lan_share._is_within_root(root, r"\\SYQ\other\a.xlsx"))
        self.assertFalse(lan_share._is_within_root(root, r"\\OTHER\7. 产品明细表\a.xlsx"))
        self.assertFalse(lan_share._is_within_root(root, r"C:\Windows\System32"))
        # resolve_safe_subpath lexical check on UNC root
        p, err = lan_share.resolve_safe_subpath(root, "泰国/FR-212前置板组件清单-泰国.xlsx")
        self.assertIsNone(err)
        self.assertEqual(p, r"\\SYQ\7. 产品明细表\泰国\FR-212前置板组件清单-泰国.xlsx")
        p2, err2 = lan_share.resolve_safe_subpath(root, "../other/secret.xlsx")
        self.assertIsNone(p2)
        self.assertIsNotNone(err2)

    def test_pdf_scanned_image_ocr_fallback(self):
        if sys.platform != "win32":
            self.skipTest("Windows WinRT / host OCR fallback only runs on Windows")
        import pymupdf

        # Build a genuine image-only PDF (zero text layer, like EPSON Scan output)
        tmp_doc = pymupdf.open()
        p = tmp_doc.new_page(width=460, height=140)
        p.insert_text((30, 80), "TRA-4075 ECN 2026", fontsize=30)
        png_bytes = p.get_pixmap(dpi=150).tobytes("png")
        tmp_doc.close()

        scan_doc = pymupdf.open()
        sp = scan_doc.new_page(width=460, height=140)
        sp.insert_image(sp.rect, stream=png_bytes)
        self.assertEqual(sp.get_text("text").strip(), "")
        pdf_bytes = scan_doc.tobytes()
        scan_doc.close()

        out = lan_share.read_pdf_bytes(pdf_bytes, page=1, max_pages=1)
        self.assertIn("OCR", out)
        self.assertIn("4075", out)
        self.assertIn("2026", out)



    def test_grep_does_not_silently_swallow_boundary_skip(self):
        from unittest import mock

        # First call inside resolve_safe_subpath succeeds, subsequent per-file check fails
        def flaky(root_real: str, target_real: str) -> bool:
            return os.path.normcase(os.path.normpath(root_real)) == os.path.normcase(os.path.normpath(target_real))

        with mock.patch.object(lan_share, "_is_within_root", side_effect=flaky):
            code, out = lan_share.action_grep(
                lan_share.load_config(str(self.cfg_path)), "yaohu", "syq_bom", ".", "C12", 3, 20, "", False
            )
        self.assertEqual(code, 1, out)
        self.assertIn("边界跳过", out)
        self.assertNotIn("未匹配到内容关键词", out)

    def test_legacy_doc_cleanup_lock_does_not_fail_read(self) -> None:
        from unittest import mock

        class _FakeProc:
            pid = 99999
            returncode = 0

            def __init__(self, outdir: str) -> None:
                self._outdir = outdir

            def communicate(self, timeout: int = 25):
                Path(self._outdir, "sample.txt").write_text("更改单号 NK261125-01 文本内容", encoding="utf-8")
                return b"", b""

        def _fake_popen(cmd, **kwargs):
            outdir = cmd[cmd.index("--outdir") + 1]
            return _FakeProc(outdir)

        def _fake_rmtree(path, ignore_errors=False, **kwargs):
            if ignore_errors:
                return None
            raise OSError(145, "目录不是空的")

        with mock.patch.dict(os.environ, {"LAN_SHARE_SOFFICE": "fake-soffice"}):
            with mock.patch.object(lan_share.subprocess, "Popen", side_effect=_fake_popen):
                with mock.patch.object(lan_share.shutil, "rmtree", side_effect=_fake_rmtree):
                    with mock.patch.object(lan_share.time, "sleep", return_value=None):
                        out = lan_share.read_legacy_doc_bytes(b"fake-doc-bytes", "技术文件更改通知单NK261125-01.doc")
        self.assertIn("NK261125-01", out)


    def test_export_dm_only_and_copies_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "share")
            out_dir = os.path.join(td, "exports")
            os.makedirs(root, exist_ok=True)
            sample = os.path.join(root, "变更通知单_test.pdf")
            with open(sample, "wb") as fh:
                fh.write(b"%PDF-1.4\nhello\n")
            cfg = {
                "admins": {"admin1": "Admin"},
                "export_root": out_dir,
                "shares": {
                    "syq_ecn": {
                        "path": root,
                        "allow_users": {"u1": "ZHY"},
                        "allow_in_group": False,
                    }
                },
            }
            # Blocked in group chat
            rc_grp, msg_grp = lan_share.action_export(cfg, "u1", "syq_ecn", "变更通知单_test.pdf", export_dir=out_dir, is_group=True)
            self.assertEqual(rc_grp, 1)
            self.assertIn("群聊禁止", msg_grp)
            # Blocked for unauthorized user
            rc_no, _ = lan_share.action_export(cfg, "u_other", "syq_ecn", "变更通知单_test.pdf", export_dir=out_dir, is_group=False)
            self.assertEqual(rc_no, 1)
            # Allowed in DM for authorized user
            rc_ok, msg_ok = lan_share.action_export(cfg, "u1", "syq_ecn", "变更通知单_test.pdf", export_dir=out_dir, is_group=False)
            self.assertEqual(rc_ok, 0, msg_ok)
            self.assertIn("EXPORT_PATH:", msg_ok)
            exported = [line.split("EXPORT_PATH:", 1)[1].strip() for line in msg_ok.splitlines() if line.startswith("EXPORT_PATH:")][0]
            self.assertTrue(os.path.isfile(exported))
            with open(exported, "rb") as fh:
                self.assertEqual(fh.read(), b"%PDF-1.4\nhello\n")


class LanShareSecurityTest(unittest.TestCase):
    """Dependency-free security regression tests for lan_share.py, sync_depts.py, and sync_mirrors.ps1."""

    def test_export_dir_allowlist_traversal_and_caller_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            share_root = Path(td) / "share"
            export_root = Path(td) / "exports"
            outside = Path(td) / "outside"
            share_root.mkdir()
            export_root.mkdir()
            outside.mkdir()
            sample = share_root / "notice.txt"
            sample.write_text("hello", encoding="utf-8")

            cfg = {
                "admins": {"admin1": "Admin"},
                "export_root": str(export_root),
                "shares": {
                    "s1": {
                        "path": str(share_root),
                        "allow_users": {"u1": "Alice", "..": "DotDot", ".": "Dot"},
                        "allow_in_group": False,
                    }
                },
            }

            rc_out, msg_out = lan_share.action_export(
                cfg, "u1", "s1", "notice.txt", export_dir=str(outside), is_group=False
            )
            self.assertEqual(rc_out, 1)
            self.assertIn("EXPORT_DIR_DENIED", msg_out)

            rc_trav, msg_trav = lan_share.action_export(
                cfg, "u1", "s1", "notice.txt", export_dir=str(export_root / ".." / "outside"), is_group=False
            )
            self.assertEqual(rc_trav, 1)
            self.assertIn("EXPORT_DIR_DENIED", msg_trav)

            for bad_caller in (".", ".."):
                rc_c, msg_c = lan_share.action_export(cfg, bad_caller, "s1", "notice.txt", is_group=False)
                self.assertEqual(rc_c, 1)
                self.assertIn("EXPORT_DIR_DENIED", msg_c)

            if hasattr(os, "symlink"):
                link_dir = export_root / "link_out"
                link_dir.symlink_to(outside)
                rc_sym, msg_sym = lan_share.action_export(
                    cfg, "u1", "s1", "notice.txt", export_dir=str(link_dir), is_group=False
                )
                self.assertEqual(rc_sym, 1)
                self.assertIn("EXPORT_DIR_DENIED", msg_sym)

            # Default caller directory inside configured export_root works cleanly
            rc_ok, msg_ok = lan_share.action_export(cfg, "u1", "s1", "notice.txt", is_group=False)
            self.assertEqual(rc_ok, 0, msg_ok)
            exported = Path(
                [ln.split("EXPORT_PATH:", 1)[1].strip() for ln in msg_ok.splitlines() if ln.startswith("EXPORT_PATH:")][0]
            ).resolve()
            self.assertTrue(exported.is_relative_to(export_root.resolve()))
            self.assertEqual(exported.parent, (export_root / "u1").resolve())

    def test_wnet_connect_accepts_error_1219(self) -> None:
        import types
        from unittest import mock

        class _FakeMpr:
            def __init__(self, rc: int) -> None:
                self._rc = rc

            def WNetAddConnection2W(self, *_args: Any) -> int:
                return self._rc

        fake_ctypes = types.SimpleNamespace(
            Structure=lan_share.ctypes.Structure,
            c_uint32=lan_share.ctypes.c_uint32,
            c_wchar_p=lan_share.ctypes.c_wchar_p,
            byref=lan_share.ctypes.byref,
            WinDLL=lambda _name: _FakeMpr(1219),
        )
        share_cfg = {"path": r"\\host\share", "username": "user", "password_env": "TEST_SMB_PW"}
        with mock.patch.dict(os.environ, {"TEST_SMB_PW": "pw"}):
            with mock.patch.object(lan_share.os, "name", "nt"):
                with mock.patch.object(lan_share, "ctypes", fake_ctypes):
                    ok, err = lan_share._try_wnet_connect(share_cfg)
                    self.assertTrue(ok, err)
                    self.assertEqual(err, "")

                    fake_ctypes.WinDLL = lambda _name: _FakeMpr(5)
                    ok2, err2 = lan_share._try_wnet_connect(share_cfg)
                    self.assertFalse(ok2)
                    self.assertIn("error=5", err2)

    def test_ocr_png_windows_surfaces_error_markers(self) -> None:
        import subprocess
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            png = Path(td) / "page.png"
            png.write_bytes(b"fake")
            with mock.patch.object(lan_share.os, "name", "nt"):
                with mock.patch.object(
                    lan_share.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(["powershell"], 1, "", "WinRT unavailable"),
                ):
                    out_rc = lan_share._ocr_png_windows(str(png))
                    self.assertTrue(out_rc.startswith("[OCR_ERROR: rc=1"))
                    self.assertIn("WinRT unavailable", out_rc)

                with mock.patch.object(
                    lan_share.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(["powershell"], 18),
                ):
                    out_to = lan_share._ocr_png_windows(str(png), timeout=18)
                    self.assertEqual(out_to, "[OCR_ERROR: timeout after 18s]")

                with mock.patch.object(
                    lan_share.subprocess,
                    "run",
                    side_effect=OSError("powershell missing"),
                ):
                    out_exc = lan_share._ocr_png_windows(str(png))
                    self.assertIn("[OCR_ERROR: OSError:", out_exc)

    def test_effective_allow_users_merges_dept_and_manual_and_revoke_warns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "lan-shares.json"
            cfg_data = {
                "admins": {"adm1": "Admin"},
                "shares": {
                    "s1": {
                        "path": td,
                        "allow_users": {"u_manual": "ManualUser", "u_both": "ManualName"},
                        "dept_users": {"u_dept": "DeptUser", "u_both": "DeptName"},
                        "allow_in_group": False,
                    }
                },
            }
            cfg_path.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding="utf-8")
            loaded = lan_share.load_config(str(cfg_path))
            sc = loaded["shares"]["s1"]

            # load_config keeps allow_users and dept_users distinct in memory
            self.assertEqual(set(sc["allow_users"].keys()), {"u_manual", "u_both"})
            self.assertEqual(set(sc["dept_users"].keys()), {"u_dept", "u_both"})
            self.assertTrue(lan_share.share_allows_caller(sc, "u_dept"))
            self.assertTrue(lan_share.share_allows_caller(sc, "u_manual"))
            self.assertEqual(lan_share.caller_name_from_cfg(loaded, "u_dept"), "DeptUser")
            self.assertEqual(lan_share.caller_name_from_cfg(loaded, "u_both"), "ManualName")

            # Revoking u_both removes manual entry, preserves dept_users, and warns clearly
            rc, msg = lan_share.action_revoke(str(cfg_path), "adm1", "s1", "u_both", False)
            self.assertEqual(rc, 0)
            self.assertIn("dept_users", msg)
            reloaded = lan_share.load_config(str(cfg_path))
            self.assertNotIn("u_both", reloaded["shares"]["s1"]["allow_users"])
            self.assertIn("u_both", reloaded["shares"]["s1"]["dept_users"])
            self.assertIn("u_manual", reloaded["shares"]["s1"]["allow_users"])

    def test_sync_depts_uses_lock_atomic_save_and_preserves_allow_users(self) -> None:
        from unittest import mock

        from services.lan_share import sync_depts

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "lan-shares.json"
            env_path = Path(td) / "dummy.env"
            env_path.write_text("", encoding="utf-8")
            cfg_path.write_text(
                json.dumps(
                    {
                        "admins": ["adm1"],
                        "shares": {
                            "s1": {
                                "path": td,
                                "allow_depts": [100],
                                "extra_users": {"u_extra": "Extra"},
                                "allow_users": {"u_temp": "TempGrant"},
                                "dept_users": {"u_old": "OldDept"},
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            lock_entered = False
            orig_lock = sync_depts._ConfigFileLock

            class _SpyLock(orig_lock):
                def __enter__(self):
                    nonlocal lock_entered
                    lock_entered = True
                    return super().__enter__()

            with mock.patch.object(sync_depts, "_build_office_client", return_value=object()):
                with mock.patch.object(sync_depts, "fetch_dept_users", return_value={100: {"u_new": "NewDept"}}):
                    with mock.patch.object(sync_depts, "_ConfigFileLock", _SpyLock):
                        res = sync_depts.sync_shares(cfg_path, env_path, dry_run=False)

            self.assertTrue(res["ok"])
            self.assertTrue(lock_entered)
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            sh = saved["shares"]["s1"]
            # Manual allow_users untouched!
            self.assertEqual(sh["allow_users"], {"u_temp": "TempGrant"})
            # dept_users updated cleanly
            self.assertEqual(sh["dept_users"], {"u_new": "NewDept", "u_extra": "Extra", "adm1": "管理员"})
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

    def test_sync_mirrors_ps1_hardening_contract(self) -> None:
        ps_text = (Path(__file__).resolve().parents[1] / "services" / "lan_share" / "sync_mirrors.ps1").read_text(
            encoding="utf-8"
        )
        self.assertIn(r"Global\NuVoLanShareMirrorSync", ps_text)
        self.assertIn("AbandonedMutexException", ps_text)
        self.assertIn("ReleaseMutex()", ps_text)
        self.assertIn("fail-closed to protect circuit breaker", ps_text)
        # Ensure the mirror-status.json block has no silent catch {}
        status_block = ps_text.split("if (Test-Path -LiteralPath $StatusPath)", 1)[1].split("if ($exitCode -eq 0)", 1)[0]
        self.assertNotIn("catch {}", status_block)
        self.assertIn("throw \"mirror-status.json missing 'shares' object\"", status_block)
        self.assertIn("$exitCode = 1", status_block)
        self.assertIn("[System.IO.File]::Replace", ps_text)
        self.assertIn("[guid]::NewGuid().ToString('N')", ps_text)
        self.assertIn("$hasFailure = $true", ps_text)
        self.assertIn("exit $exitCode", ps_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
