#!/usr/bin/env python3
"""Single-source-of-truth drift checker and atomic sync tool (repo <-> prod qm7lrnb-ts).

Authoritative mapping covers real files under:
- sksoft-erp (services/sksoft_erp/* + scripts/ops/{erp,engram}-backup.ps1)
- kustom-qms (services/kustom_qms/* — never vendor/kustom-qms/)
- lan-share (services/lan_share/*)
- erp-pilot (scripts/ops/start-*, engram_dream_helper.py)
- skills (skills/*/SKILL.md)

Usage:
  python scripts/ops/check_prod_drift.py --check
  python scripts/ops/check_prod_drift.py --check --json
  python scripts/ops/check_prod_drift.py --sync --backup-tag 20261223-w1
  python scripts/ops/check_prod_drift.py --check --prod-root /tmp/sim_prod
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path, PureWindowsPath

DEFAULT_SSH_HOST = "qm7lrnb-ts"
DEFAULT_PROD_PREFIX = "D:\\work\\"
BACKUP_TAG_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class DriftMapping:
    group: str
    repo_rel: str
    prod_path: str


DEFAULT_MAPPINGS: tuple[DriftMapping, ...] = (
    # sksoft-erp
    DriftMapping("sksoft-erp", "services/sksoft_erp/erp.ps1", r"D:\work\sksoft-erp\erp.ps1"),
    DriftMapping("sksoft-erp", "services/sksoft_erp/erp_sql.py", r"D:\work\sksoft-erp\erp_sql.py"),
    DriftMapping("sksoft-erp", "services/sksoft_erp/erp-bridge.ps1", r"D:\work\sksoft-erp\erp-bridge.ps1"),
    DriftMapping("sksoft-erp", "services/sksoft_erp/erpquery/erp_exec.ps1", r"D:\work\sksoft-erp\erpquery\erp_exec.ps1"),
    DriftMapping("sksoft-erp", "services/sksoft_erp/erpquery/erp_query.py", r"D:\work\sksoft-erp\erpquery\erp_query.py"),
    DriftMapping("sksoft-erp", "services/sksoft_erp/erpquery/perm_flow.py", r"D:\work\sksoft-erp\erpquery\perm_flow.py"),
    DriftMapping("sksoft-erp", "services/sksoft_erp/erpquery/export_deliver.mjs", r"D:\work\sksoft-erp\erpquery\export_deliver.mjs"),
    DriftMapping("sksoft-erp", "services/sksoft_erp/prompt/guard-command.mjs", r"D:\work\sksoft-erp\prompt\guard-command.mjs"),
    DriftMapping("sksoft-erp", "services/sksoft_erp/engram-erp-mcp.mjs", r"D:\work\sksoft-erp\engram-erp-mcp.mjs"),
    DriftMapping("sksoft-erp", "services/sksoft_erp/engram-erp-lib.mjs", r"D:\work\sksoft-erp\engram-erp-lib.mjs"),
    DriftMapping("sksoft-erp", "scripts/ops/erp-backup.ps1", r"D:\work\sksoft-erp\erp-backup.ps1"),
    DriftMapping("sksoft-erp", "scripts/ops/engram-backup.ps1", r"D:\work\sksoft-erp\engram-backup.ps1"),
    # policy, printing & ickey
    DriftMapping("policy", "services/policy/policy_query.py", r"D:\work\sksoft-erp\policy\policy_query.py"),
    DriftMapping("printing", "services/printing/print_job.ps1", r"D:\work\dws-chat-agent\scripts\print_job.ps1"),
    DriftMapping("ickey", "services/ickey/ickey_query.py", r"D:\work\ickey\ickeyquery\ickey_query.py"),
    # kustom-qms (authoritative source: services/kustom_qms/, NOT vendor/kustom-qms/)
    DriftMapping("kustom-qms", "services/kustom_qms/qms_iqc_write.py", r"D:\work\kustom-qms\qms_iqc_write.py"),
    DriftMapping("kustom-qms", "services/kustom_qms/qms_iqc_write_exec.ps1", r"D:\work\kustom-qms\qms_iqc_write_exec.ps1"),
    DriftMapping("kustom-qms", "services/kustom_qms/qms-bridge.ps1", r"D:\work\kustom-qms\qms-bridge.ps1"),
    DriftMapping("kustom-qms", "services/kustom_qms/qmsquery/qms_query.py", r"D:\work\kustom-qms\qmsquery\qms_query.py"),
    DriftMapping("kustom-qms", "services/kustom_qms/qmsquery/qms_queries.py", r"D:\work\kustom-qms\qmsquery\qms_queries.py"),
    DriftMapping("kustom-qms", "services/kustom_qms/qmsquery/qms_exec.ps1", r"D:\work\kustom-qms\qmsquery\qms_exec.ps1"),
    DriftMapping("kustom-qms", "services/kustom_qms/qmsquery/qms_sheets.py", r"D:\work\kustom-qms\qmsquery\qms_sheets.py"),
    # lan-share
    DriftMapping("lan-share", "services/lan_share/lan_share.py", r"D:\work\lan-share\lan_share.py"),
    DriftMapping("lan-share", "services/lan_share/sync_depts.py", r"D:\work\lan-share\sync_depts.py"),
    DriftMapping("lan-share", "services/lan_share/sync_mirrors.ps1", r"D:\work\lan-share\sync_mirrors.ps1"),
    DriftMapping("lan-share", "services/lan_share/sync_drive_backup.ps1", r"D:\work\lan-share\sync_drive_backup.ps1"),
    # erp-pilot ops scripts
    DriftMapping("erp-pilot", "scripts/ops/start-pulsar-stack.ps1", r"D:\work\erp-pilot\start-pulsar-stack.ps1"),
    DriftMapping("erp-pilot", "scripts/ops/start-meeting-tunnel.ps1", r"D:\work\erp-pilot\scripts\start-meeting-tunnel.ps1"),
    DriftMapping("erp-pilot", "scripts/ops/start_dws_robot_receiver.py", r"D:\work\erp-pilot\scripts\start_dws_robot_receiver.py"),
    DriftMapping("erp-pilot", "scripts/ops/start_tool_gateway.py", r"D:\work\erp-pilot\scripts\start_tool_gateway.py"),
    DriftMapping("erp-pilot", "scripts/ops/engram_dream_helper.py", r"D:\work\erp-pilot\scripts\engram_dream_helper.py"),
    # kept Pi runtime extensions + Track A daemon (12 files incl. _task_context.ts, lan_share_guard.ts, skills_discover.ts & track_a_daemon.py; 11 legacy business .ts migrated to 8891 Python adapters)
    DriftMapping("extensions", "extensions/_task_context.ts", r"D:\work\erp-pilot\agent-home\extensions\_task_context.ts"),
    DriftMapping("extensions", "extensions/agent_features.ts", r"D:\work\erp-pilot\agent-home\extensions\agent_features.ts"),
    DriftMapping("extensions", "extensions/audio_transcribe_tool.ts", r"D:\work\erp-pilot\agent-home\extensions\audio_transcribe_tool.ts"),
    DriftMapping("extensions", "extensions/browser_tool.ts", r"D:\work\erp-pilot\agent-home\extensions\browser_tool.ts"),
    DriftMapping("extensions", "extensions/computer_use_nuvo.ts", r"D:\work\erp-pilot\agent-home\extensions\computer_use_nuvo.ts"),
    DriftMapping("extensions", "extensions/deliver_file_tool.ts", r"D:\work\erp-pilot\agent-home\extensions\deliver_file_tool.ts"),
    DriftMapping("extensions", "extensions/engram_memory_tool.ts", r"D:\work\erp-pilot\agent-home\extensions\engram_memory_tool.ts"),
    DriftMapping("extensions", "extensions/lan_share_guard.ts", r"D:\work\erp-pilot\agent-home\extensions\lan_share_guard.ts"),
    DriftMapping("extensions", "extensions/shell_guard.ts", r"D:\work\erp-pilot\agent-home\extensions\shell_guard.ts"),
    DriftMapping("extensions", "extensions/skills_discover.ts", r"D:\work\erp-pilot\agent-home\extensions\skills_discover.ts"),
    DriftMapping("extensions", "extensions/track_a_daemon.py", r"D:\work\erp-pilot\browser\track_a_daemon.py"),
    DriftMapping("extensions", "extensions/web_search_tool.ts", r"D:\work\erp-pilot\agent-home\extensions\web_search_tool.ts"),
    # active host DWS prompts (17 files)
    DriftMapping("prompts-dws", "prompts/host/dws/00-shared.md", r"D:\work\erp-pilot\prompts\dws\00-shared.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/01-default.md", r"D:\work\erp-pilot\prompts\dws\01-default.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/02-nuvo-erp-stock-draft.md", r"D:\work\erp-pilot\prompts\dws\02-nuvo-erp-stock-draft.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/03-nuvo-qms-qa-draft.md", r"D:\work\erp-pilot\prompts\dws\03-nuvo-qms-qa-draft.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/04-nuvo-qms-tracking-oa.md", r"D:\work\erp-pilot\prompts\dws\04-nuvo-qms-tracking-oa.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/05-nuvo-printer-receipt.md", r"D:\work\erp-pilot\prompts\dws\05-nuvo-printer-receipt.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/06-nuvo-qms-process-write.md", r"D:\work\erp-pilot\prompts\dws\06-nuvo-qms-process-write.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/07-nuvo-voice-transcribe.md", r"D:\work\erp-pilot\prompts\dws\07-nuvo-voice-transcribe.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/08-nuvo-dws-workspace.md", r"D:\work\erp-pilot\prompts\dws\08-nuvo-dws-workspace.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/09-nuvo-dws-chat-reader.md", r"D:\work\erp-pilot\prompts\dws\09-nuvo-dws-chat-reader.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/10-nuvo-lan-mail.md", r"D:\work\erp-pilot\prompts\dws\10-nuvo-lan-mail.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/11-nuvo-qms-patrol-write.md", r"D:\work\erp-pilot\prompts\dws\11-nuvo-qms-patrol-write.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/12-nuvo-erp-plan-draft.md", r"D:\work\erp-pilot\prompts\dws\12-nuvo-erp-plan-draft.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/13-nuvo-erp-po-confirm.md", r"D:\work\erp-pilot\prompts\dws\13-nuvo-erp-po-confirm.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/14-nuvo-erp-cg-plan-draft.md", r"D:\work\erp-pilot\prompts\dws\14-nuvo-erp-cg-plan-draft.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/15-nuvo-dingtalk-office.md", r"D:\work\erp-pilot\prompts\dws\15-nuvo-dingtalk-office.md"),
    DriftMapping("prompts-dws", "prompts/host/dws/16-nuvo-erp-mrp-compile.md", r"D:\work\erp-pilot\prompts\dws\16-nuvo-erp-mrp-compile.md"),
    # other active host prompts (6 files)
    DriftMapping("prompts-host-other", "prompts/host/aide_system.md", r"D:\work\erp-pilot\prompts\aide_system.md"),
    DriftMapping("prompts-host-other", "prompts/host/daily_report_system.md", r"D:\work\erp-pilot\prompts\daily_report_system.md"),
    DriftMapping("prompts-host-other", "prompts/host/engram-dreamer.md", r"D:\work\erp-pilot\prompts\engram-dreamer.md"),
    DriftMapping("prompts-host-other", "prompts/host/meeting_system.md", r"D:\work\erp-pilot\prompts\meeting_system.md"),
    DriftMapping("prompts-host-other", "prompts/host/jira/01-default.md", r"D:\work\erp-pilot\prompts\jira\01-default.md"),
    DriftMapping("prompts-host-other", "prompts/host/ops/01-default.md", r"D:\work\erp-pilot\prompts\ops\01-default.md"),
    # deferred tool-group instructions (10 files)
    DriftMapping("prompts-groups", "prompts/groups/admin_access.md", r"D:\work\erp-pilot\prompts\groups\admin_access.md"),
    DriftMapping("prompts-groups", "prompts/groups/browser.md", r"D:\work\erp-pilot\prompts\groups\browser.md"),
    DriftMapping("prompts-groups", "prompts/groups/dingtalk_office.md", r"D:\work\erp-pilot\prompts\groups\dingtalk_office.md"),
    DriftMapping("prompts-groups", "prompts/groups/erp.md", r"D:\work\erp-pilot\prompts\groups\erp.md"),
    DriftMapping("prompts-groups", "prompts/groups/hardware.md", r"D:\work\erp-pilot\prompts\groups\hardware.md"),
    DriftMapping("prompts-groups", "prompts/groups/lan_share.md", r"D:\work\erp-pilot\prompts\groups\lan_share.md"),
    DriftMapping("prompts-groups", "prompts/groups/mail.md", r"D:\work\erp-pilot\prompts\groups\mail.md"),
    DriftMapping("prompts-groups", "prompts/groups/oa_print.md", r"D:\work\erp-pilot\prompts\groups\oa_print.md"),
    DriftMapping("prompts-groups", "prompts/groups/office.md", r"D:\work\erp-pilot\prompts\groups\office.md"),
    DriftMapping("prompts-groups", "prompts/groups/qms.md", r"D:\work\erp-pilot\prompts\groups\qms.md"),
    # Pi on-demand skills (11 SKILL.md playbooks)
    DriftMapping("skills", "skills/blocked-query-fallback/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\blocked-query-fallback\SKILL.md"),
    DriftMapping("skills", "skills/computer-use-fallback/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\computer-use-fallback\SKILL.md"),
    DriftMapping("skills", "skills/doc-translate/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\doc-translate\SKILL.md"),
    DriftMapping("skills", "skills/ickey-query/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\ickey-query\SKILL.md"),
    DriftMapping("skills", "skills/image-ops/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\image-ops\SKILL.md"),
    DriftMapping("skills", "skills/office-polish/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\office-polish\SKILL.md"),
    DriftMapping("skills", "skills/page-query/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\page-query\SKILL.md"),
    DriftMapping("skills", "skills/part-search/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\part-search\SKILL.md"),
    DriftMapping("skills", "skills/print-layout/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\print-layout\SKILL.md"),
    DriftMapping("skills", "skills/project-follow-up/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\project-follow-up\SKILL.md"),
    DriftMapping("skills", "skills/visual-qc-sop/SKILL.md", r"D:\work\erp-pilot\agent-home\skills\visual-qc-sop\SKILL.md"),
    # sandboxed lane Python, office rendering, web, printer & memory adapters
    DriftMapping("adapters", "adapters/sandbox/lane_python_service.py", r"D:\work\nuvo_agent\adapters\sandbox\lane_python_service.py"),
    DriftMapping("adapters", "adapters/office/office_service.py", r"D:\work\nuvo_agent\adapters\office\office_service.py"),
    DriftMapping("adapters", "adapters/web/web_search_service.py", r"D:\work\nuvo_agent\adapters\web\web_search_service.py"),
    DriftMapping("adapters", "adapters/docs/printer_service.py", r"D:\work\nuvo_agent\adapters\docs\printer_service.py"),
    DriftMapping("adapters", "adapters/memory/engram_memory_service.py", r"D:\work\nuvo_agent\adapters\memory\engram_memory_service.py"),
    # read-only production schema contract & probe
    DriftMapping("ops", "config/schema_contract.json", r"D:\work\nuvo_agent\config\schema_contract.json"),
    DriftMapping("ops", "scripts/ops/schema_contract_probe.py", r"D:\work\nuvo_agent\scripts\ops\schema_contract_probe.py"),
)


@dataclass
class FileMeta:
    exists: bool
    size: int = 0
    sha256: str = ""


@dataclass
class DriftEntry:
    group: str
    repo_rel: str
    prod_path: str
    status: str  # ok | drifted | missing_prod | missing_repo | missing_both
    repo_size: int
    repo_sha256: str
    prod_size: int
    prod_sha256: str
    backup_path: str = ""


def _sha256_file(path: Path) -> FileMeta:
    if not path.is_file():
        return FileMeta(exists=False)
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return FileMeta(exists=True, size=size, sha256=h.hexdigest().upper())


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _encode_ps(script: str) -> str:
    return base64.b64encode(script.encode("utf-16le")).decode("ascii")


def _prod_rel_from_win_path(prod_path: str) -> Path:
    if prod_path.lower().startswith(DEFAULT_PROD_PREFIX.lower()):
        tail = prod_path[len(DEFAULT_PROD_PREFIX) :]
    else:
        tail = PureWindowsPath(prod_path).name
    parts = [p for p in tail.replace("\\", "/").split("/") if p and p not in (".", "..")]
    if not parts:
        raise ValueError(f"invalid prod_path: {prod_path}")
    return Path(*parts)


class LocalTarget:
    def __init__(self, prod_root: Path | None) -> None:
        self.prod_root = prod_root.resolve() if prod_root is not None else None
        self.label = str(self.prod_root) if self.prod_root is not None else "local"

    def _resolve(self, prod_path: str) -> Path:
        if self.prod_root is None:
            return Path(prod_path)
        rel = _prod_rel_from_win_path(prod_path)
        target = (self.prod_root / rel).resolve()
        if not target.is_relative_to(self.prod_root):
            raise ValueError(f"prod path escapes prod_root: {prod_path}")
        return target

    def stat_many(self, mappings: list[DriftMapping]) -> dict[str, FileMeta]:
        return {m.prod_path: _sha256_file(self._resolve(m.prod_path)) for m in mappings}

    def sync_file(self, src: Path, prod_path: str, backup_tag: str, expected_sha256: str) -> str:
        dst = self._resolve(prod_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        backup_path = ""
        if dst.is_file():
            bak = dst.with_name(f"{dst.name}.bak-{backup_tag}")
            shutil.copy2(dst, bak)
            backup_path = str(bak)
        tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
        try:
            data = src.read_bytes()
            actual_sha = hashlib.sha256(data).hexdigest().upper()
            if actual_sha != expected_sha256:
                raise RuntimeError(f"source hash changed during sync for {src}")
            with tmp.open("wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            written = _sha256_file(tmp)
            if not written.exists or written.sha256 != expected_sha256:
                raise RuntimeError(f"temp file checksum mismatch for {tmp}")
            os.replace(tmp, dst)
        except Exception:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise
        return backup_path


class SshWindowsTarget:
    def __init__(self, host: str, timeout: int = 60) -> None:
        self.host = host
        self.timeout = timeout
        self.label = f"ssh:{host}"

    def _run_ps(self, script: str, stdin_bytes: bytes | None = None) -> str:
        cmd = [
            "ssh",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "BatchMode=yes",
            self.host,
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            _encode_ps(script),
        ]
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=self.timeout,
            check=False,
        )
        stdout = proc.stdout.decode("utf-8", errors="replace")
        stderr = proc.stderr.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(f"ssh powershell failed (rc={proc.returncode}): {stderr.strip() or stdout.strip()}")
        return stdout

    def stat_many(self, mappings: list[DriftMapping]) -> dict[str, FileMeta]:
        paths_ps = ",\n".join(_ps_quote(m.prod_path) for m in mappings)
        script = (
            "$ErrorActionPreference = 'Stop'\n"
            f"$paths = @(\n{paths_ps}\n)\n"
            "$rows = @()\n"
            "foreach ($p in $paths) {\n"
            "  if (Test-Path -LiteralPath $p -PathType Leaf) {\n"
            "    $it = Get-Item -LiteralPath $p\n"
            "    $h = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToUpperInvariant()\n"
            "    $rows += [ordered]@{ path = $p; exists = $true; size = [int64]$it.Length; sha256 = $h }\n"
            "  } else {\n"
            "    $rows += [ordered]@{ path = $p; exists = $false; size = 0; sha256 = '' }\n"
            "  }\n"
            "}\n"
            "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)\n"
            "ConvertTo-Json -InputObject $rows -Compress\n"
        )
        raw = self._run_ps(script).strip()
        if not raw:
            raise RuntimeError("empty response from remote stat_many")
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        out: dict[str, FileMeta] = {}
        for row in data:
            out[str(row["path"])] = FileMeta(
                exists=bool(row["exists"]),
                size=int(row.get("size", 0)),
                sha256=str(row.get("sha256", "")).upper(),
            )
        return out

    def sync_file(self, src: Path, prod_path: str, backup_tag: str, expected_sha256: str) -> str:
        tmp_path = f"{prod_path}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
        scp_rel = "/" + tmp_path.replace("\\", "/").lstrip("/")
        mkdir_ps = (
            "$ErrorActionPreference = 'Stop'\n"
            f"$dir = Split-Path -Path {_ps_quote(prod_path)} -Parent\n"
            "if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }\n"
        )
        self._run_ps(mkdir_ps)
        scp_cmd = [
            "scp",
            "-q",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "BatchMode=yes",
            str(src),
            f"{self.host}:{scp_rel}",
        ]
        scp_proc = subprocess.run(scp_cmd, capture_output=True, timeout=self.timeout, check=False)
        if scp_proc.returncode != 0:
            err = scp_proc.stderr.decode("utf-8", errors="replace").strip()
            with contextlib.suppress(RuntimeError, subprocess.SubprocessError, OSError):
                self._run_ps(
                    f"if (Test-Path -LiteralPath {_ps_quote(tmp_path)}) "
                    f"{{ Remove-Item -LiteralPath {_ps_quote(tmp_path)} -Force -ErrorAction SilentlyContinue }}"
                )
            raise RuntimeError(f"scp failed (rc={scp_proc.returncode}): {err}")
        swap_ps = (
            "$ErrorActionPreference = 'Stop'\n"
            f"$dst = {_ps_quote(prod_path)}\n"
            f"$tmp = {_ps_quote(tmp_path)}\n"
            f"$tag = {_ps_quote(backup_tag)}\n"
            f"$expected = {_ps_quote(expected_sha256)}\n"
            "$bak = ''\n"
            "try {\n"
            "  $actual = (Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash.ToUpperInvariant()\n"
            "  if ($actual -ne $expected) { throw ('checksum mismatch expected=' + $expected + ' actual=' + $actual) }\n"
            "  if (Test-Path -LiteralPath $dst -PathType Leaf) {\n"
            "    $bak = $dst + '.bak-' + $tag\n"
            "    Copy-Item -LiteralPath $dst -Destination $bak -Force\n"
            "    [System.IO.File]::Replace($tmp, $dst, [NullString]::Value, $true)\n"
            "  } else {\n"
            "    [System.IO.File]::Move($tmp, $dst)\n"
            "  }\n"
            "  [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)\n"
            "  Write-Output $bak\n"
            "} catch {\n"
            "  if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }\n"
            "  throw\n"
            "}\n"
        )
        return self._run_ps(swap_ps).strip()


def validate_backup_tag(tag: str) -> str:
    if not tag or not BACKUP_TAG_RE.fullmatch(tag):
        raise ValueError(f"invalid --backup-tag {tag!r}; allowed pattern: {BACKUP_TAG_RE.pattern}")
    return tag


def compute_drift(
    repo_root: Path,
    mappings: list[DriftMapping],
    target: LocalTarget | SshWindowsTarget,
) -> list[DriftEntry]:
    prod_stats = target.stat_many(mappings)
    entries: list[DriftEntry] = []
    for m in mappings:
        repo_meta = _sha256_file(repo_root / m.repo_rel)
        prod_meta = prod_stats.get(m.prod_path, FileMeta(exists=False))
        if not repo_meta.exists and not prod_meta.exists:
            status = "missing_both"
        elif not repo_meta.exists:
            status = "missing_repo"
        elif not prod_meta.exists:
            status = "missing_prod"
        elif repo_meta.sha256 == prod_meta.sha256:
            status = "ok"
        else:
            status = "drifted"
        entries.append(
            DriftEntry(
                group=m.group,
                repo_rel=m.repo_rel,
                prod_path=m.prod_path,
                status=status,
                repo_size=repo_meta.size,
                repo_sha256=repo_meta.sha256,
                prod_size=prod_meta.size,
                prod_sha256=prod_meta.sha256,
            )
        )
    return entries


def summarize(entries: list[DriftEntry]) -> dict[str, int]:
    counts = {
        "total": len(entries),
        "ok": 0,
        "drifted": 0,
        "missing_prod": 0,
        "missing_repo": 0,
        "missing_both": 0,
    }
    for e in entries:
        counts[e.status] = counts.get(e.status, 0) + 1
    counts["non_ok"] = counts["total"] - counts["ok"]
    return counts


def format_table(entries: list[DriftEntry], target_label: str) -> str:
    rows = [("STATUS", "GROUP", "REPO_REL", "PROD_PATH", "REPO_SHA", "PROD_SHA")]
    for e in entries:
        rows.append(
            (
                e.status.upper(),
                e.group,
                e.repo_rel,
                e.prod_path,
                e.repo_sha256[:12] or "-",
                e.prod_sha256[:12] or "-",
            )
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = [f"Target: {target_label}"]
    for idx, r in enumerate(rows):
        lines.append("  ".join(r[i].ljust(widths[i]) for i in range(len(r))))
        if idx == 0:
            lines.append("  ".join("-" * w for w in widths))
    s = summarize(entries)
    lines.append(
        f"\nSummary: total={s['total']} ok={s['ok']} drifted={s['drifted']} "
        f"missing_prod={s['missing_prod']} missing_repo={s['missing_repo']} missing_both={s['missing_both']}"
    )
    return "\n".join(lines)


def _select_mappings(groups: list[str] | None) -> list[DriftMapping]:
    if not groups:
        return list(DEFAULT_MAPPINGS)
    wanted = set(groups)
    selected = [m for m in DEFAULT_MAPPINGS if m.group in wanted]
    if not selected:
        raise ValueError(f"no mappings match --group {groups!r}")
    return selected


def run_check(
    repo_root: Path,
    mappings: list[DriftMapping],
    target: LocalTarget | SshWindowsTarget,
) -> tuple[int, dict[str, object]]:
    entries = compute_drift(repo_root, mappings, target)
    s = summarize(entries)
    ok = s["non_ok"] == 0
    report: dict[str, object] = {
        "ok": ok,
        "mode": "check",
        "repo_root": str(repo_root),
        "target": target.label,
        "summary": s,
        "entries": [asdict(e) for e in entries],
    }
    return (0 if ok else 1), report


def run_sync(
    repo_root: Path,
    mappings: list[DriftMapping],
    target: LocalTarget | SshWindowsTarget,
    backup_tag: str,
) -> tuple[int, dict[str, object]]:
    tag = validate_backup_tag(backup_tag)
    pre_entries = compute_drift(repo_root, mappings, target)
    missing_repo = [e.repo_rel for e in pre_entries if e.status in ("missing_repo", "missing_both")]
    if missing_repo:
        report: dict[str, object] = {
            "ok": False,
            "mode": "sync",
            "repo_root": str(repo_root),
            "target": target.label,
            "error": f"aborting sync: missing repo source files: {', '.join(missing_repo)}",
            "summary": summarize(pre_entries),
            "entries": [asdict(e) for e in pre_entries],
        }
        return 1, report

    synced: list[dict[str, str]] = []
    for e in pre_entries:
        if e.status in ("drifted", "missing_prod"):
            src = repo_root / e.repo_rel
            bak = target.sync_file(src, e.prod_path, tag, e.repo_sha256)
            synced.append({"repo_rel": e.repo_rel, "prod_path": e.prod_path, "backup_path": bak})

    post_entries = compute_drift(repo_root, mappings, target)
    post_summary = summarize(post_entries)
    ok = post_summary["non_ok"] == 0
    report = {
        "ok": ok,
        "mode": "sync",
        "backup_tag": tag,
        "repo_root": str(repo_root),
        "target": target.label,
        "synced_count": len(synced),
        "synced": synced,
        "summary": post_summary,
        "entries": [asdict(e) for e in post_entries],
    }
    return (0 if ok else 1), report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check or atomically sync NuVo prod scripts against repo.")
    default_repo = Path(__file__).resolve().parents[2]
    parser.add_argument("--repo-root", type=Path, default=default_repo, help="Repository root path.")
    parser.add_argument("--host", default=None, help=f"SSH target host (default on non-Windows: {DEFAULT_SSH_HOST}).")
    parser.add_argument("--prod-root", type=Path, default=None, help="Local directory root simulating D:\\work\\ for tests.")
    parser.add_argument("--group", action="append", default=None, help="Filter to mapping group (repeatable).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Read-only byte/SHA-256 drift check (default).")
    mode.add_argument("--sync", action="store_true", help="Backup existing prod files and atomically sync repo -> prod.")
    parser.add_argument("--backup-tag", default="", help="Required for --sync; backups named <dst>.bak-<tag>.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    try:
        mappings = _select_mappings(args.group)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    target: LocalTarget | SshWindowsTarget
    if args.prod_root is not None:
        target = LocalTarget(args.prod_root)
    elif args.host:
        target = SshWindowsTarget(args.host)
    elif os.name == "nt":
        target = LocalTarget(None)
    else:
        target = SshWindowsTarget(DEFAULT_SSH_HOST)

    try:
        if args.sync:
            if not args.backup_tag:
                print("ERROR: --sync requires --backup-tag <tag>", file=sys.stderr)
                return 2
            rc, report = run_sync(repo_root, mappings, target, args.backup_tag)
        else:
            rc, report = run_check(repo_root, mappings, target)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if "error" in report:
            print(f"ERROR: {report['error']}", file=sys.stderr)
        raw_entries = report.get("entries")
        entries = [DriftEntry(**row) for row in (raw_entries if isinstance(raw_entries, list) else [])]
        print(format_table(entries, str(report["target"])))
        if args.sync and "synced" in report:
            print(f"Synced: {report['synced_count']} file(s) (backup_tag={report.get('backup_tag')})")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
