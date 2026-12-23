#!/usr/bin/env python3
"""Verify every `.ps1` file in `nuvo_agent` has strict single UTF-8 BOM, CRLF newlines,
and (optionally) zero syntax errors under remote Windows PowerShell 5.1 AST parser.

Usage:
  python scripts/ops/check_ps1_ast.py
  python scripts/ops/check_ps1_ast.py --ssh-host qm7lrnb-ts
  python scripts/ops/check_ps1_ast.py --fix-encoding
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import subprocess
import tempfile
import uuid
from pathlib import Path

UTF8_BOM = b"\xef\xbb\xbf"
DOUBLE_BOM = b"\xef\xbb\xbf\xef\xbb\xbf"
REPO_ROOT = Path(__file__).resolve().parents[2]
SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules", "_archive", "shadow-output"})


def discover_ps1_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for path in sorted(root.rglob("*.ps1")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.is_file():
            found.append(path)
    return found


def check_encoding(path: Path, *, fix: bool = False) -> list[str]:
    raw = path.read_bytes()
    issues: list[str] = []
    has_double_bom = raw.startswith(DOUBLE_BOM)
    has_single_bom = raw.startswith(UTF8_BOM) and not has_double_bom
    body = raw[len(UTF8_BOM) :] if raw.startswith(UTF8_BOM) else raw
    while body.startswith(UTF8_BOM):
        body = body[len(UTF8_BOM) :]

    # Reject invalid UTF-8
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"INVALID_UTF8: {exc}"]

    has_bare_lf = "\n" in text.replace("\r\n", "")
    has_bare_cr = "\r" in text.replace("\r\n", "")

    if has_double_bom:
        issues.append("DOUBLE_BOM")
    elif not has_single_bom:
        issues.append("MISSING_UTF8_BOM")
    if has_bare_lf:
        issues.append("BARE_LF")
    if has_bare_cr:
        issues.append("BARE_CR")

    if fix and issues:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
        path.write_bytes(UTF8_BOM + normalized.encode("utf-8"))
        return [f"FIXED({','.join(issues)})"]
    return issues


def check_remote_winps_ast(files: list[Path], root: Path, ssh_host: str) -> tuple[bool, list[dict]]:
    payload_items = []
    for p in files:
        rel = p.relative_to(root).as_posix()
        raw = p.read_bytes()
        payload_items.append({"rel": rel, "b64": base64.b64encode(raw).decode("ascii")})
    compressed = gzip.compress(json.dumps(payload_items, ensure_ascii=False).encode("utf-8"))
    remote_tmp = f"nuvo_ps1_ast_{uuid.uuid4().hex[:10]}.json.gz"

    with tempfile.NamedTemporaryFile(suffix=".json.gz", delete=False) as tf:
        tf.write(compressed)
        local_tmp = Path(tf.name)

    ps_script = r"""
param([string]$GzPath)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$gzBytes = [System.IO.File]::ReadAllBytes($GzPath)
$msIn = New-Object System.IO.MemoryStream(,$gzBytes)
$gz = New-Object System.IO.Compression.GZipStream($msIn, [System.IO.Compression.CompressionMode]::Decompress)
$sr = New-Object System.IO.StreamReader($gz, [System.Text.Encoding]::UTF8)
$jsonText = $sr.ReadToEnd()
$sr.Close(); $gz.Close(); $msIn.Close()
$items = ConvertFrom-Json $jsonText
$results = @()
foreach ($it in $items) {
  $bytes = [Convert]::FromBase64String($it.b64)
  $text = [System.Text.Encoding]::UTF8.GetString($bytes)
  if ($text.Length -gt 0 -and $text[0] -eq [char]0xFEFF) {
    $text = $text.Substring(1)
  }
  $tokens = $null
  $errors = $null
  [void][System.Management.Automation.Language.Parser]::ParseInput($text, [ref]$tokens, [ref]$errors)
  $errMsgs = @()
  foreach ($e in $errors) {
    $errMsgs += ("L{0}:{1} {2}" -f $e.Extent.StartLineNumber, $e.Extent.StartColumnNumber, $e.Message)
  }
  $results += [PSCustomObject]@{
    rel = $it.rel
    tokens = $tokens.Count
    errors = $errors.Count
    messages = $errMsgs
  }
}
$results | ConvertTo-Json -Compress -Depth 4
"""
    remote_ps1 = f"nuvo_ps1_ast_{uuid.uuid4().hex[:10]}.ps1"
    with tempfile.NamedTemporaryFile(suffix=".ps1", delete=False) as tf:
        tf.write(UTF8_BOM + ps_script.replace("\n", "\r\n").encode("utf-8"))
        local_ps1 = Path(tf.name)

    try:
        scp1 = subprocess.run(
            ["scp", "-q", str(local_tmp), f"{ssh_host}:{remote_tmp}"],
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
            check=False,
        )
        if scp1.returncode != 0:
            raise RuntimeError(f"scp payload failed (rc={scp1.returncode}): {scp1.stderr.strip()[:300]}")
        scp2 = subprocess.run(
            ["scp", "-q", str(local_ps1), f"{ssh_host}:{remote_ps1}"],
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
            check=False,
        )
        if scp2.returncode != 0:
            raise RuntimeError(f"scp checker failed (rc={scp2.returncode}): {scp2.stderr.strip()[:300]}")
        proc = subprocess.run(
            [
                "ssh",
                "-T",
                ssh_host,
                f"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {remote_ps1} -GzPath {remote_tmp}",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            shell=False,
            check=False,
        )
    finally:
        local_tmp.unlink(missing_ok=True)
        local_ps1.unlink(missing_ok=True)
        subprocess.run(
            [
                "ssh",
                "-T",
                ssh_host,
                f"Remove-Item -Force -ErrorAction SilentlyContinue '{remote_tmp}','{remote_ps1}'",
            ],
            capture_output=True,
            timeout=20,
            shell=False,
            check=False,
        )

    if proc.returncode != 0:
        raise RuntimeError(f"Remote PowerShell AST check failed (rc={proc.returncode}): {proc.stderr.strip()[:400]}")
    out_line = ""
    for line in reversed((proc.stdout or "").splitlines()):
        s = line.strip()
        if s.startswith(("[", "{")):
            out_line = s
            break
    if not out_line:
        raise RuntimeError(f"Remote PowerShell AST returned no JSON: {(proc.stdout or '')[:300]}")
    parsed = json.loads(out_line)
    if isinstance(parsed, dict):
        parsed = [parsed]
    all_ok = all(int(item.get("errors", 0)) == 0 for item in parsed)
    return all_ok, parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate `.ps1` BOM, CRLF, and WinPS 5.1 AST.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root to scan.")
    parser.add_argument("--ssh-host", default="", help="Optional SSH host for remote WinPS 5.1 AST check.")
    parser.add_argument("--fix-encoding", action="store_true", help="Normalize BOM/CRLF in place.")
    args = parser.parse_args(argv)

    files = discover_ps1_files(args.root.resolve())
    if not files:
        print("check_ps1_ast: no .ps1 files found.")
        return 0

    enc_failed = 0
    for p in files:
        rel = p.relative_to(args.root.resolve()).as_posix()
        issues = check_encoding(p, fix=args.fix_encoding)
        if issues:
            if not (args.fix_encoding and issues[0].startswith("FIXED(")):
                enc_failed += 1
            print(f"[ENC] {rel}: {', '.join(issues)}")
        else:
            print(f"[ENC] {rel}: ok")

    ast_failed = 0
    if args.ssh_host.strip():
        all_ok, ast_results = check_remote_winps_ast(files, args.root.resolve(), args.ssh_host.strip())
        for item in ast_results:
            rel = item.get("rel", "")
            errs = int(item.get("errors", 0))
            toks = int(item.get("tokens", 0))
            if errs:
                ast_failed += 1
                print(f"[AST] {rel}: FAIL tokens={toks} errors={errs} msgs={item.get('messages')}")
            else:
                print(f"[AST] {rel}: ok tokens={toks} errors=0")
        if not all_ok and ast_failed == 0:
            ast_failed = 1

    print(f"check_ps1_ast: total={len(files)} enc_failed={enc_failed} ast_failed={ast_failed}")
    return 1 if (enc_failed or ast_failed) else 0


if __name__ == "__main__":
    raise SystemExit(main())
