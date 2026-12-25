#!/usr/bin/env python3
"""Shared SKSoft ERP CLI, validation, SQL sentinel, and two-phase transition primitives."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters._common import decode_ps_bytes
from adapters._two_phase import (
    AdapterError,
    TwoPhaseGuard,
    append_audit_jsonl,
    load_json_dict,
    require_dm_only,
)

ALLOWED_DATABASES: tuple[str, ...] = ("newnuvo", "nuvo", "maixu", "hangka")
DEFAULT_DATABASE = "newnuvo"
MAX_B64_CHARS = 24000
MAX_BYTES_NOTE = 200

_SAFE_BH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,23}$")
_FORBIDDEN_CHARS = frozenset({"'", '"', "`", "$", "\\", ";", "~"})
_FORBIDDEN_SUBSTRINGS = ("--", "/*", "*/")
_ERROR_LINE_PREFIXES = ("[err", "[fail", "[reject", "[deny", "[denied")


def erp_root() -> Path:
    """Return the SKSoft ERP root directory (`NUVO_ERP_ROOT` or Windows default)."""
    return Path(os.environ.get("NUVO_ERP_ROOT") or r"D:\work\sksoft-erp")


def powershell_bin() -> str:
    """Return the PowerShell executable path (`NUVO_POWERSHELL_BIN` or `powershell.exe`)."""
    return str(os.environ.get("NUVO_POWERSHELL_BIN") or "powershell.exe").strip() or "powershell.exe"


def resolve_database(raw: Any) -> str:
    """Strictly validate and normalize target ERP database name."""
    if raw is None:
        return DEFAULT_DATABASE
    if not isinstance(raw, str):
        raise AdapterError(
            "INVALID_DATABASE",
            f"Database must be a string, got {type(raw).__name__}: {raw!r}",
        )
    db = raw.strip().lower()
    if not db:
        return DEFAULT_DATABASE
    if db not in ALLOWED_DATABASES:
        raise AdapterError(
            "INVALID_DATABASE",
            f"Unsupported database {db!r}; allowed: {', '.join(sorted(ALLOWED_DATABASES))}",
        )
    return db


def _extract_db_bh_from_mapping(mapping: dict[str, Any], database: str) -> str:
    lowered: dict[str, str] = {}
    for k, v in mapping.items():
        if not isinstance(k, str) or not k.strip():
            continue
        if v is None:
            continue
        if not isinstance(v, str):
            raise AdapterError(
                "INVALID_ERP_ACCOUNT",
                f"ERP account mapping for {k!r} must be a string, got {type(v).__name__}.",
            )
        val = v.strip()
        if val:
            lowered[k.strip().lower()] = val
    return lowered.get(database) or lowered.get("*") or ""


def extract_wecom_map_bh(entry: Any, database: str | None) -> str:
    """Extract ERP operator code from a wecom-map entry, honoring optional `bh_by_db`."""
    if not isinstance(entry, dict):
        return ""
    if database:
        norm_db = database.strip().lower()
        raw_by_db = entry.get("bh_by_db")
        if norm_db and isinstance(raw_by_db, dict):
            for k, v in raw_by_db.items():
                if isinstance(k, str) and k.strip().lower() == norm_db and isinstance(v, str):
                    override = v.strip()
                    if override:
                        return override
    raw_bh = entry.get("bh")
    return raw_bh.strip() if isinstance(raw_bh, str) else ""


def _extract_wecom_map_entry_bh(
    entry: Any,
    database: str,
    caller: dict[str, Any],
    *,
    key: str,
    is_bridge_schema: bool = False,
) -> str:
    if entry is None:
        return ""
    if isinstance(entry, dict):
        if isinstance(entry.get("erp"), dict):
            return _extract_db_bh_from_mapping(entry["erp"], database)
        if is_bridge_schema and ("bh" in entry or "bh_by_db" in entry):
            raw_by_db = entry.get("bh_by_db")
            bh_val = ""
            if isinstance(raw_by_db, dict):
                norm_db = database.strip().lower()
                for k, v in raw_by_db.items():
                    if isinstance(k, str) and k.strip().lower() == norm_db and v is not None:
                        if not isinstance(v, str):
                            raise AdapterError(
                                "INVALID_ERP_ACCOUNT",
                                f"ERP wecom map bh_by_db[{k!r}] for {key!r} must be a string, got {type(v).__name__}.",
                            )
                        bh_val = v.strip()
                        break
            if not bh_val:
                raw_bh = entry.get("bh")
                if raw_bh is None:
                    return ""
                if not isinstance(raw_bh, str):
                    raise AdapterError(
                        "INVALID_ERP_ACCOUNT",
                        f"ERP wecom map bh for {key!r} must be a string, got {type(raw_bh).__name__}.",
                    )
                bh_val = raw_bh.strip()
            if not bh_val or bh_val.lower() == "ask":
                raise AdapterError(
                    "UNBOUND_ERP_ACCOUNT",
                    f"ERP wecom binding for {key!r} requires manual admin approval.",
                    details={"database": database, "principal": caller.get("principal")},
                )
            raw_dbs = entry.get("dbs")
            if raw_dbs is None:
                return bh_val if database in ALLOWED_DATABASES else ""
            if not isinstance(raw_dbs, list) or not all(isinstance(d, str) for d in raw_dbs):
                raise AdapterError(
                    "INVALID_ERP_ACCOUNT",
                    f"ERP wecom map dbs for {key!r} must be a list of strings.",
                )
            norm_dbs = {d.strip().lower() for d in raw_dbs if d.strip()}
            if not norm_dbs:
                return bh_val if database in ALLOWED_DATABASES else ""
            return bh_val if database in norm_dbs else ""
        return _extract_db_bh_from_mapping(entry, database)
    if isinstance(entry, str):
        stripped = entry.strip()
        if not stripped:
            return ""
        if is_bridge_schema and stripped.lower() == "ask":
            raise AdapterError(
                "UNBOUND_ERP_ACCOUNT",
                f"ERP wecom binding for {key!r} requires manual admin approval.",
                details={"database": database, "principal": caller.get("principal")},
            )
        raise AdapterError(
            "AMBIGUOUS_ACCOUNT_BINDING",
            'ERP wecom map entry must be an explicit per-database object (e.g. {"newnuvo": "op"}).',
            details={"database": database, "principal": caller.get("principal")},
        )
    raise AdapterError(
        "INVALID_ERP_ACCOUNT",
        f"ERP wecom map entry for {key!r} must be a database mapping object, got {type(entry).__name__}.",
    )


def _lookup_wecom_map_bh(
    caller: dict[str, Any],
    database: str,
    *,
    wecom_map_path: Path | None = None,
) -> str:
    if wecom_map_path is not None:
        map_path = Path(wecom_map_path)
    else:
        env_path = str(os.environ.get("NUVO_ERP_WECOM_MAP") or "").strip()
        map_path = Path(env_path) if env_path else (erp_root() / "erp-wecom-map.json")
    if not map_path.is_file():
        return ""
    mapping = load_json_dict(map_path)
    if not mapping:
        return ""

    # Exact channel-qualified identifiers only — NEVER strip arbitrary channel prefixes (avoids cross-channel collisions).
    exact_candidates: list[str] = []
    wecom_candidates: list[str] = []
    for field in ("wecom_id", "principal", "contact_id"):
        raw_val = caller.get(field)
        if isinstance(raw_val, str) and raw_val.strip():
            s = raw_val.strip()
            exact_candidates.append(s)
            if field == "wecom_id":
                wecom_candidates.append(s)
            elif s.lower().startswith("wecom:"):
                wecom_candidates.append(s)
                suffix = s.split(":", 1)[1].strip()
                if suffix:
                    wecom_candidates.append(suffix)

    # 1) erp-bridge.ps1 schema: {"by_wecom_id": {"wob_...": {"bh": "...", "dbs": [...]}}}
    by_wecom_id = mapping.get("by_wecom_id")
    if isinstance(by_wecom_id, dict):
        for key in dict.fromkeys(wecom_candidates):
            if key not in by_wecom_id:
                continue
            bh = _extract_wecom_map_entry_bh(
                by_wecom_id[key],
                database,
                caller,
                key=key,
                is_bridge_schema=True,
            )
            if bh:
                return bh

    # 2) Legacy flat schema: {"dws:uid": {"newnuvo": "op"}} (skipping bridge metadata keys)
    meta_keys = {"_doc", "by_wecom_id", "by_wecom_name"}
    for key in dict.fromkeys(exact_candidates):
        if key in meta_keys or key not in mapping:
            continue
        bh = _extract_wecom_map_entry_bh(
            mapping[key],
            database,
            caller,
            key=key,
            is_bridge_schema=False,
        )
        if bh:
            return bh
    return ""


def resolve_erp_bh(
    caller: dict[str, Any],
    database: str,
    *,
    wecom_map_path: Path | None = None,
) -> str:
    """Resolve the caller's ERP operator code for `database` strictly without `None -> "None"` bugs."""
    has_gateway_accounts = "account" in caller or "accounts" in caller
    account = caller.get("account")
    if account is None and "accounts" in caller:
        raw_accounts = caller.get("accounts")
        if raw_accounts is not None and not isinstance(raw_accounts, dict):
            raise AdapterError(
                "INVALID_ERP_ACCOUNT",
                f"Caller accounts claim must be an object, got {type(raw_accounts).__name__}.",
            )
        if isinstance(raw_accounts, dict):
            account = raw_accounts.get("erp")

    bh = ""
    if isinstance(account, dict):
        bh = _extract_db_bh_from_mapping(account, database)
    elif isinstance(account, str):
        if account.strip():
            raise AdapterError(
                "AMBIGUOUS_ACCOUNT_BINDING",
                'ERP account binding must be an explicit per-database object (e.g. {"newnuvo": "op"}).',
                details={"database": database, "principal": caller.get("principal")},
            )
    elif account is not None:
        raise AdapterError(
            "INVALID_ERP_ACCOUNT",
            f"ERP account binding must be a database mapping object, got {type(account).__name__}.",
        )

    if not bh and not has_gateway_accounts:
        bh = _lookup_wecom_map_bh(caller, database, wecom_map_path=wecom_map_path)

    if not bh:
        raise AdapterError(
            "UNBOUND_ERP_ACCOUNT",
            f"Current user ({caller.get('principal') or 'unknown'}) has no ERP operator bound for database {database!r}.",
            details={"database": database, "principal": caller.get("principal")},
        )
    if not _SAFE_BH_RE.match(bh) or ".." in bh:
        raise AdapterError("INVALID_ERP_ACCOUNT", f"Invalid bound ERP operator code {bh!r}")
    return bh


def check_cp936_bytes(name: str, text: str, max_bytes: int) -> str:
    """Verify `text` is CP936/GBK-encodable and within `max_bytes` bytes."""
    try:
        encoded = text.encode("gbk")
    except UnicodeEncodeError as exc:
        raise AdapterError(
            "INVALID_ENCODING",
            f"{name} contains characters not supported by ERP SQL Server CP936/GBK encoding: {text!r}",
        ) from exc
    if len(encoded) > max_bytes:
        raise AdapterError(
            "FIELD_TOO_LONG",
            f"{name} exceeds ERP column limit of {max_bytes} GBK bytes (got {len(encoded)} bytes): {text!r}",
            details={"field": name, "max_bytes": max_bytes, "actual_bytes": len(encoded)},
        )
    return text


def check_safe_text(name: str, text: str) -> None:
    """Reject control characters, shell/delimiter metacharacters, and SQL comment tokens."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise AdapterError("INVALID_ARG", f"{name} contains forbidden control characters.")
    if any(ch in _FORBIDDEN_CHARS for ch in text):
        raise AdapterError(
            "INVALID_ARG",
            f"{name} contains forbidden characters (quotes/semicolon/tilde/backslash/dollar).",
        )
    if any(sub in text for sub in _FORBIDDEN_SUBSTRINGS):
        raise AdapterError("INVALID_ARG", f"{name} contains forbidden SQL comment token (--, /*, or */).")


def validate_note(raw: Any, *, min_len: int = 4, max_bytes: int = MAX_BYTES_NOTE) -> str:
    """Strictly validate formal commit audit `note`."""
    if not isinstance(raw, str):
        raise AdapterError("INVALID_ARG", f"Formal commit requires a descriptive `note` (>= {min_len} characters).")
    s = raw.strip()
    if len(s) < min_len:
        raise AdapterError("INVALID_ARG", f"Formal commit requires a descriptive `note` (>= {min_len} characters).")
    if s.startswith("-"):
        raise AdapterError("INVALID_ARG", "note cannot start with '-'.")
    if ".." in s:
        raise AdapterError("INVALID_ARG", "note cannot contain '..'.")
    check_safe_text("note", s)
    return check_cp936_bytes("note", s, max_bytes)


def validate_bool(name: str, raw: Any, *, default: bool = False) -> bool:
    """Strictly validate a boolean argument (`isinstance(v, bool)` only, with `None` default)."""
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise AdapterError("INVALID_ARG", f"{name} must be a boolean (true or false).")
    return raw


def sql_ascii_expr(text: str) -> str:
    """Encode any Unicode string as a 7-bit ASCII T-SQL expression using `NCHAR(...)` for non-ASCII chars."""
    if not text:
        return "''"
    parts: list[str] = []
    buf: list[str] = []

    def _flush() -> None:
        if buf:
            escaped = "".join(buf).replace("'", "''")
            parts.append(f"'{escaped}'")
            buf.clear()

    for ch in text:
        code = ord(ch)
        if 32 <= code <= 126:
            buf.append(ch)
        else:
            _flush()
            parts.append(f"NCHAR({code})")
    _flush()
    return "+".join(parts)


def encode_json_b64(payload: Any, *, max_chars: int = MAX_B64_CHARS) -> str:
    """Serialize `payload` to UTF-8 compact JSON + ASCII Base64, enforcing the CLI length ceiling."""
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    b64 = base64.b64encode(raw_json).decode("ascii")
    if len(b64) > max_chars:
        raise AdapterError(
            "PAYLOAD_TOO_LARGE",
            f"Encoded payload ({len(b64)} chars) exceeds safe Windows command-line limit ({max_chars}).",
            details={"encoded_chars": len(b64), "limit": max_chars},
        )
    return b64


def run_powershell(
    script_path: Path,
    args: list[str],
    *,
    timeout_sec: float = 30.0,
) -> tuple[int, str, str]:
    """Execute a PowerShell script safely (`shell=False`) and decode stdout/stderr."""
    cmd = [
        powershell_bin(),
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
        *args,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_sec,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdapterError(
            "EXEC_TIMEOUT",
            f"ERP command timed out after {timeout_sec:g}s.",
        ) from exc
    except OSError as exc:
        raise AdapterError(
            "ERP_EXEC_ERROR",
            "Failed to launch ERP command subprocess.",
        ) from exc
    return proc.returncode, decode_ps_bytes(proc.stdout), decode_ps_bytes(proc.stderr)


def ensure_session(bh: str, database: str, *, timeout_sec: float = 30.0) -> Path:
    """Ensure an active SKSoft ERP operator session via `erp-bridge.ps1 ensure`."""
    root = erp_root()
    bridge = root / "erp-bridge.ps1"
    if not bridge.exists():
        raise AdapterError("ERP_BRIDGE_MISSING", f"erp-bridge.ps1 not found at {bridge}")
    rc, out, err = run_powershell(bridge, ["ensure", "-Bh", bh, "-Database", database], timeout_sec=timeout_sec)
    if rc != 0:
        raise AdapterError(
            "ERP_SESSION_ERROR",
            f"Failed to ensure ERP session for {bh}@{database}: {(err or out).strip()[:300]}",
        )
    safe_bh = re.sub(r"[^A-Za-z0-9._-]", "_", bh)
    session_file = root / "sessions" / f"erp-{safe_bh}-{database}.json"
    if not session_file.exists():
        raise AdapterError("ERP_SESSION_MISSING", f"Session file not created: {session_file.name}")
    return session_file


def _check_stream_errors(stdout: str, stderr: str, *, error_code: str) -> None:
    for raw_line in (*stdout.splitlines(), *stderr.splitlines()):
        text = raw_line.strip()
        if not text:
            continue
        low = text.lower()
        if low.startswith(("[denied", "[deny")):
            raise AdapterError("ERP_PERMISSION_DENIED", text[:300])
        if low.startswith(_ERROR_LINE_PREFIXES) or low.startswith("msg ") or "sqlexception" in low:
            raise AdapterError(error_code, text[:300])


def erp_query(
    session_file: Path | None,
    database: str,
    sql: str,
    timeout_sec: float = 30.0,
) -> str:
    """Run a read-only SQL query via `erp.ps1 query` and return decoded stdout.

    `session_file` is optional because `erp.ps1 query` enforces `Assert-ReadOnly`
    and executes directly against `-Database` without loading an operator session.
    """
    erp_ps1 = erp_root() / "erp.ps1"
    if not erp_ps1.exists():
        raise AdapterError("ERP_SCRIPT_MISSING", f"erp.ps1 not found at {erp_ps1}")
    cmd_args = ["query", "-Sql", sql, "-Database", database]
    if session_file is not None:
        cmd_args.extend(["-SessionFile", str(session_file)])
    rc, out, err = run_powershell(
        erp_ps1,
        cmd_args,
        timeout_sec=timeout_sec,
    )
    if rc != 0:
        combined = "\n".join(p for p in (out.strip(), err.strip()) if p)
        low = combined.lower()
        if "[denied" in low or "[deny" in low:
            raise AdapterError("ERP_PERMISSION_DENIED", combined[:400])
        raise AdapterError("ERP_QUERY_ERROR", f"ERP query failed (rc={rc}): {combined[:300]}")
    _check_stream_errors(out, err, error_code="ERP_QUERY_ERROR")
    return out


def erp_exec(
    subcmd: str,
    args: list[str],
    timeout_sec: float = 60.0,
) -> str:
    """Execute an `erp.ps1 <subcmd>` command and return decoded stdout."""
    erp_ps1 = erp_root() / "erp.ps1"
    if not erp_ps1.exists():
        raise AdapterError("ERP_SCRIPT_MISSING", f"erp.ps1 not found at {erp_ps1}")
    rc, out, err = run_powershell(erp_ps1, [subcmd, *args], timeout_sec=timeout_sec)
    if rc != 0:
        combined = "\n".join(p for p in (out.strip(), err.strip()) if p)
        low = combined.lower()
        if "[denied" in low or "[deny" in low:
            raise AdapterError("ERP_PERMISSION_DENIED", combined[:400])
        raise AdapterError("ERP_WRITE_FAILED", f"erp.ps1 {subcmd} failed (rc={rc}): {combined[:400]}")
    _check_stream_errors(out, err, error_code="ERP_WRITE_FAILED")
    return out


def erp_exec_tx_plan(
    plan: Any,
    *,
    database: str,
    session_file: Path,
    commit: bool = False,
    note: str = "",
    timeout_sec: float = 60.0,
    exec_fn: Callable[[str, list[str]], str] | None = None,
) -> str:
    """Execute a pure-Python `TxPlan` via `erp.ps1 tx-plan -PlanFile <temp>`.

    `note` travels inside the UTF-8 JSON plan file (never on the PowerShell CLI)
    to avoid Windows CP936/argument-quoting issues on Chinese text or quotes.
    """
    from dataclasses import replace

    from services.sksoft_erp.erp_sql import write_tx_plan_file

    eff_plan = replace(plan, note=note.strip()) if (commit and note and note.strip() and not plan.note) else plan
    with write_tx_plan_file(eff_plan) as plan_file:
        cli_args = [
            "-PlanFile",
            str(plan_file),
            "-Database",
            database,
            "-SessionFile",
            str(session_file),
        ]
        if timeout_sec > 35:
            cli_args.extend(["-TimeoutSec", str(min(240, max(20, int(timeout_sec) - 10)))])
        if commit:
            cli_args.append("-Commit")
        if exec_fn is None:
            return erp_exec("tx-plan", cli_args, timeout_sec=timeout_sec)
        return exec_fn("tx-plan", cli_args)


def run_tx_plan_via_ps(
    plan: Any,
    *,
    erp_cli_path: Path,
    database: str,
    session_file: Path,
    commit: bool = False,
    timeout_s: float = 60.0,
    ps_runner: Callable[[Path, list[str], float], tuple[int, str]],
) -> tuple[int, str]:
    """Write `plan` to a short-lived UTF-8 JSON `-PlanFile` and run `erp.ps1 tx-plan`.

    `note` travels inside the JSON payload (never on the PowerShell CLI) so Chinese
    text, quotes, and newlines bypass Windows CP936/argument-quoting edge cases.
    """
    from services.sksoft_erp.erp_sql import write_tx_plan_file

    with write_tx_plan_file(plan) as plan_file:
        cli_args = [
            "tx-plan",
            "-PlanFile",
            str(plan_file),
            "-Database",
            database,
            "-SessionFile",
            str(session_file),
        ]
        if timeout_s > 35:
            cli_args.extend(["-TimeoutSec", str(min(240, max(20, int(timeout_s) - 10)))])
        if commit:
            cli_args.append("-Commit")
        return ps_runner(erp_cli_path, cli_args, timeout_s)


def parse_sentinel_rows(
    stdout: str,
    *,
    row_prefix: str,
    row_suffix: str = "~END",
    done_marker: str | None = None,
    expected_cols: int | None = None,
) -> list[list[str]]:
    """Parse tilde-delimited sentinel rows from `erp.ps1 query` output with optional DONE verification."""
    _check_stream_errors(stdout, "", error_code="ERP_QUERY_ERROR")
    for raw_line in stdout.splitlines():
        t_line = raw_line.strip()
        if t_line == "...[truncated]" or t_line.endswith("...[truncated]"):
            raise AdapterError(
                "ERP_QUERY_INCOMPLETE",
                f"ERP query output was truncated before completion: {t_line[:140]!r}",
            )
    prefix_token = row_prefix if row_prefix.endswith("~") else f"{row_prefix}~"
    rows: list[list[str]] = []
    saw_done = False

    for raw_line in stdout.splitlines():
        text = raw_line.strip()
        if not text:
            continue
        if done_marker is not None and done_marker in text:
            saw_done = True
            continue
        if prefix_token not in text:
            continue
        payload = text[text.index(prefix_token) + len(prefix_token) :]
        if row_suffix:
            if not payload.endswith(row_suffix):
                raise AdapterError(
                    "ERP_PARSE_ERROR",
                    f"Malformed sentinel row (missing suffix {row_suffix!r}): {text[:140]!r}",
                )
            body = payload[: -len(row_suffix)]
        else:
            body = payload
        cols = [part.strip() for part in body.split("~")]
        if expected_cols is not None and len(cols) != expected_cols:
            raise AdapterError(
                "ERP_PARSE_ERROR",
                f"Malformed sentinel row (expected {expected_cols} cols, got {len(cols)}): {text[:140]!r}",
            )
        rows.append(cols)

    if done_marker is not None and not saw_done:
        raise AdapterError(
            "ERP_QUERY_INCOMPLETE",
            f"ERP query did not return completion sentinel {done_marker!r}: {stdout[:240]!r}",
        )
    return rows


@dataclass(frozen=True)
class TransitionSpec:
    """Declarative configuration for a two-phase ERP state-transition adapter."""

    prefix: str
    menu_cdbh: str
    guard: TwoPhaseGuard
    audit_log_path: Path | None = None
    dm_only_commit: bool = True
    dm_only_message: str = "正式提交仅允许在私聊中进行，群聊或合成会话不可提交。"


def run_two_phase_transition(
    spec: TransitionSpec,
    *,
    args: dict[str, Any],
    caller: dict[str, Any],
    validate_fn: Callable[[dict[str, Any], str, str], Any],
    fetch_state_fn: Callable[[Path, str, str, Any], Any],
    build_digest_payload_fn: Callable[[dict[str, Any], str, str, Any, Any], dict[str, Any]],
    exec_fn: Callable[..., Any],
    format_result_fn: Callable[..., dict[str, Any]],
    ensure_session_fn: Callable[[str, str], Path] | None = None,
    audit_record_fn: Callable[..., dict[str, Any]] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Execute the standard two-phase ERP transition lifecycle with fast-fail preflight guards."""
    if not isinstance(args, dict):
        raise AdapterError("INVALID_ARG", "arguments must be an object.")
    if not isinstance(caller, dict):
        raise AdapterError("MISSING_CALLER", "Gateway caller context is required.")

    database = resolve_database(args.get("database"))
    commit = validate_bool("commit", args.get("commit"), default=False)
    bh = resolve_erp_bh(caller, database)
    raw_token = args.get("preview_token")
    if raw_token is not None and not isinstance(raw_token, str):
        raise AdapterError("INVALID_ARG", "preview_token must be a string.")
    token = (raw_token or "").strip()
    note = ""

    if commit:
        if spec.dm_only_commit:
            require_dm_only(caller, message=spec.dm_only_message)
        note = validate_note(args.get("note"))
        if not token:
            raise AdapterError(
                "PREVIEW_REQUIRED",
                f"Formal commit requires preview_token ({spec.prefix}.*) from a commit=false dry-run.",
            )
        spec.guard.preflight_commit_guard(token, caller, now_ts=now_ts)

    validated = validate_fn(args, database, bh)
    session_file = (ensure_session_fn or ensure_session)(bh, database)
    state = fetch_state_fn(session_file, database, bh, validated)
    digest_payload = build_digest_payload_fn(caller, database, bh, validated, state)

    if not commit:
        exec_result = exec_fn(session_file, database, bh, validated, state, commit=False, note="")
        preview_token = spec.guard.mint(digest_payload, caller, now_ts=now_ts)
        return format_result_fn(
            database=database,
            bh=bh,
            validated=validated,
            state=state,
            exec_result=exec_result,
            commit=False,
            preview_token=preview_token,
            note="",
            audit_warning=None,
        )

    spec.guard.consume(token, digest_payload, caller, now_ts=now_ts)
    exec_result = exec_fn(session_file, database, bh, validated, state, commit=True, note=note)
    audit_warning: str | None = None
    if spec.audit_log_path is not None:
        record = (
            audit_record_fn(
                caller=caller,
                database=database,
                bh=bh,
                validated=validated,
                state=state,
                exec_result=exec_result,
                note=note,
            )
            if audit_record_fn is not None
            else {
                "prefix": spec.prefix,
                "menu_cdbh": spec.menu_cdbh,
                "database": database,
                "operator_bh": bh,
                "principal": str(caller.get("principal") or ""),
                "contact_id": str(caller.get("contact_id") or ""),
                "run_id": str(caller.get("run_id") or ""),
                "note": note,
            }
        )
        audit_warning = append_audit_jsonl(spec.audit_log_path, record)

    return format_result_fn(
        database=database,
        bh=bh,
        validated=validated,
        state=state,
        exec_result=exec_result,
        commit=True,
        preview_token=None,
        note=note,
        audit_warning=audit_warning,
    )


__all__ = [
    "ALLOWED_DATABASES",
    "DEFAULT_DATABASE",
    "MAX_B64_CHARS",
    "MAX_BYTES_NOTE",
    "AdapterError",
    "TransitionSpec",
    "check_cp936_bytes",
    "check_safe_text",
    "encode_json_b64",
    "ensure_session",
    "erp_exec",
    "erp_query",
    "erp_root",
    "parse_sentinel_rows",
    "powershell_bin",
    "resolve_database",
    "resolve_erp_bh",
    "run_powershell",
    "run_two_phase_transition",
    "sql_ascii_expr",
    "validate_bool",
    "validate_note",
]
