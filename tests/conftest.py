"""Global pytest path isolation for NuVo adapter tests.

Prevents any test from reading or writing production Windows paths (`D:\\work\\...`,
`\\\\ZLGL\\...`) or creating literal backslash-named folders in the repo root on POSIX.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_nuvo_runtime_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    erp_root = tmp_path / "erp-root"
    qms_root = tmp_path / "qms-root"
    qms_txt = qms_root / "txt"
    qms_tpl = qms_root / "qa-templates"
    qms_official_tpl = qms_root / "official-qa-templates"
    qms_imports = qms_root / "imports"
    for directory in (erp_root, qms_root, qms_txt, qms_tpl, qms_official_tpl, qms_imports):
        directory.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("NUVO_ERP_ROOT", str(erp_root))
    monkeypatch.setenv("NUVO_PREVIEW_STORE", str(tmp_path / ".stock_draft_used.json"))
    monkeypatch.setenv("NUVO_QMS_ROOT", str(qms_root))
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / ".qms_qa_draft_used.json"))
    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(qms_txt))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(qms_tpl))
    monkeypatch.setenv("NUVO_QMS_OFFICIAL_TEMPLATE_DIR", str(qms_official_tpl))
    monkeypatch.setenv("NUVO_QMS_QA_AUDIT_LOG", str(qms_root / "logs" / "qa-write-audit.jsonl"))
    monkeypatch.setenv("NUVO_QMS_ALLOWED_IMPORT_DIRS", str(qms_imports))
