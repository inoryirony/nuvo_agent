"""Global pytest path isolation for NuVo adapter tests.

Prevents any test from reading or writing production Windows paths (`D:\\work\\...`,
`\\\\ZLGL\\...`) or creating literal backslash-named folders in the repo root on POSIX.
"""

from __future__ import annotations

import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def _isolate_nuvo_runtime_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    erp_root = tmp_path / "erp-root"
    erp_state = tmp_path / "erp-state"
    qms_root = tmp_path / "qms-root"
    qms_txt = qms_root / "txt"
    qms_tpl = qms_root / "qa-templates"
    qms_official_tpl = qms_root / "official-qa-templates"
    qms_imports = qms_root / "imports"
    for directory in (erp_root, erp_state, qms_root, qms_txt, qms_tpl, qms_official_tpl, qms_imports):
        directory.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("NUVO_ERP_ROOT", str(erp_root))
    monkeypatch.setenv("ERP_STATE_DIR", str(erp_state))
    monkeypatch.setenv("SMT_IQC_NOTIFY_TARGETS", str(erp_state / "iqc-notify-targets.json"))
    monkeypatch.setenv("SMT_PILOT_ENV_FILE", str(tmp_path / "pilot-env.json"))
    monkeypatch.setenv("NUVO_ERP_STOCK_DRAFT_PREVIEW_STORE", str(tmp_path / ".stock_draft_used.json"))
    monkeypatch.setenv("NUVO_QMS_ROOT", str(qms_root))
    monkeypatch.setenv("NUVO_QMS_QA_PREVIEW_STORE", str(tmp_path / ".qms_qa_draft_used.json"))
    monkeypatch.setenv("NUVO_QMS_PROCESS_PREVIEW_STORE", str(tmp_path / ".qms_process_write_used.json"))
    monkeypatch.setenv("NUVO_QMS_TRACKING_PREVIEW_STORE", str(tmp_path / ".qms_tracking_write_used.json"))
    monkeypatch.setenv("NUVO_QMS_QA_TXT_DIR", str(qms_txt))
    monkeypatch.setenv("NUVO_QMS_QA_TEMPLATE_DIR", str(qms_tpl))
    monkeypatch.setenv("NUVO_QMS_OFFICIAL_TEMPLATE_DIR", str(qms_official_tpl))
    monkeypatch.setenv("NUVO_QMS_QA_AUDIT_LOG", str(qms_root / "logs" / "qa-write-audit.jsonl"))
    monkeypatch.setenv("NUVO_QMS_ALLOWED_IMPORT_DIRS", str(qms_imports))

    smt_ops_mod = sys.modules.get("services.erp_platform.integration.sksoft.smt_ops")
    if smt_ops_mod is not None:
        monkeypatch.setattr(smt_ops_mod, "STATE_DIR", str(erp_state))
        monkeypatch.setattr(smt_ops_mod, "WRITE_LOG_PATH", str(erp_state / "smt-write-log.jsonl"))

    orig_urlopen = urllib.request.urlopen

    def _guarded_urlopen(url: Any, *args: Any, **kwargs: Any) -> Any:
        raw_url = url.full_url if hasattr(url, "full_url") else str(url)
        host = (urllib.parse.urlparse(raw_url).hostname or "").lower()
        if host == "dingtalk.com" or host.endswith(".dingtalk.com"):
            raise RuntimeError(f"Blocked unmocked DingTalk HTTP request during pytest: {raw_url}")
        return orig_urlopen(url, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", _guarded_urlopen)
