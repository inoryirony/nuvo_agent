"""Theorem 1: Architectural isolation proof (zero third-party/host deps, standalone runnable)."""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from pathlib import Path

SRM_DIR = Path(__file__).resolve().parents[1]
STDLIB_MODULES = sys.stdlib_module_names


def _iter_source_files() -> list[Path]:
    return sorted(
        p for p in SRM_DIR.rglob("*.py") if "tests" not in p.parts and "__pycache__" not in p.parts
    )


def _imported_roots(py_file: Path) -> set[tuple[str, int]]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: set[tuple[str, int]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add((alias.name, 0))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            found.add((mod, node.level))
    return found


def test_theorem1_ast_imports_are_stdlib_or_local_only() -> None:
    files = _iter_source_files()
    assert files, "expected Python source files under services/srm/"
    forbidden: list[str] = []
    for path in files:
        for mod, level in _imported_roots(path):
            if level > 0:
                continue
            top = mod.split(".", 1)[0]
            if top in STDLIB_MODULES:
                continue
            if mod == "services.srm" or mod.startswith("services.srm."):
                continue
            forbidden.append(f"{path.name}: forbidden import {mod!r}")
    assert not forbidden, "isolation violation:\n" + "\n".join(forbidden)


def test_theorem1_standalone_copy_runs_outside_repo(tmp_path: Path) -> None:
    isolated_pkg = tmp_path / "standalone_services" / "srm"
    shutil.copytree(
        SRM_DIR,
        isolated_pkg,
        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"),
    )
    (tmp_path / "standalone_services" / "__init__.py").write_text("", encoding="utf-8")

    db_file = tmp_path / "isolated.sqlite3"
    probe = f"""
import sys
from datetime import date
from decimal import Decimal
sys.path = [p for p in sys.path if "nuvo_agent" not in p]
sys.path.insert(0, {str(tmp_path)!r})
from standalone_services.srm import (
    BUSINESS_TABLES, DocType, DraftLineInput, EmailAuthStatus, PartnerType,
    PoLineSnapshot, QmsSupplierHistory, RoleLock, SrmEngine, SrmStore, SubmitDraftRequest,
)
class Erp:
    def fetch_po_line(self, db, po_no, po_line_no):
        return PoLineSnapshot(db, po_no, po_line_no, "S1", "IT1", "N", "S", "PCS",
                              Decimal("10"), Decimal("0"), Decimal("1.5"), date(2027, 1, 10), "open")
    def write_inbound(self, doc, scanned_lines, *, idempotency_key):
        raise AssertionError("not called")
class Qms:
    def get_supplier_history(self, db, supplier_erp_code):
        return QmsSupplierHistory()
class Notif:
    def notify(self, msg):
        pass
store = SrmStore({str(db_file)!r})
eng = SrmEngine(store, erp=Erp(), qms=Qms(), notifier=Notif())
eng.register_partner(RoleLock.COLLAB_BUYER, partner_id="p1", partner_type=PartnerType.SUPPLIER,
                     db="newnuvo", erp_code="S1", name="Sup1", allowed_emails=["a@b.com"])
doc = eng.submit_draft(
    RoleLock.COLLAB_INTAKE_AI,
    SubmitDraftRequest(
        db="newnuvo", partner_id="p1", doc_type=DocType.DELIVERY_NOTE,
        source_channel="email", source_ref="m1", actor="ai", sender_email="a@b.com",
        email_auth_status=EmailAuthStatus.PASS,
        structured_template_verified=True,
        lines=(DraftLineInput("newnuvo", "PO1", 1, "IT1", Decimal("4")),),
    ),
)
assert doc.doc_no.endswith("-001"), doc.doc_no
assert doc.qr_token is not None
with store.read_conn() as c:
    assert store.list_business_tables(c) == BUSINESS_TABLES
print("STANDALONE_OK")
"""
    res = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"stderr={res.stderr}\nstdout={res.stdout}"
    assert res.stdout.strip() == "STANDALONE_OK"
