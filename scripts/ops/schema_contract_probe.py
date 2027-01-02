#!/usr/bin/env python3
"""1-second read-only INFORMATION_SCHEMA contract probe for ERP & QMS.

Reuses the existing read-only transport primitives without adding any SQL driver:
- ERP (`newnuvo`): `adapters.erp._erp_pipe.default_pipe_query` (resident named pipe)
- QMS (`NUVOSQL`): `adapters.qms._qms_sql.load_qms_db_config(prefer_readonly=True)` +
  `connect_qms_sql(..., readonly=True)`

Modes:
- `--mode check`: compares live `INFORMATION_SCHEMA.COLUMNS` metadata against
  `config/schema_contract.json` and reports `missing_tables`, `missing_columns`,
  `unexpected_required_columns` (unlisted NOT NULL columns with no default), and
  `type_mismatches`. Exits 0 only when all requested targets pass.
- `--mode snapshot`: emits pure metadata JSON (zero business row data).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from adapters.erp._erp_pipe import default_pipe_query  # noqa: E402
from adapters.qms._qms_sql import (  # noqa: E402
    QmsDbConfig,
    connect_qms_sql,
    cursor_columns,
    load_qms_db_config,
    row_to_dict,
    validate_readonly_sql,
)

DEFAULT_CONTRACT_PATH = REPO_ROOT / "config" / "schema_contract.json"
DEFAULT_QMS_RO_DB_CONFIG = r"D:\work\kustom-qms\qms-db-ro.json"
PROBE_MAX_ROWS = 5000

_MAX_IDENT_LEN = 128
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_\u3400-\u4dbf\u4e00-\u9fff]+$")
_AUTO_GENERATED_TYPES = frozenset({"timestamp", "rowversion"})

_TYPE_FAMILIES: dict[str, str] = {
    # String family
    "char": "string",
    "nchar": "string",
    "varchar": "string",
    "nvarchar": "string",
    "text": "string",
    "ntext": "string",
    "sysname": "string",
    # Integer / boolean flag family
    "bit": "integer",
    "tinyint": "integer",
    "smallint": "integer",
    "int": "integer",
    "bigint": "integer",
    # Decimal / floating numeric family
    "decimal": "decimal",
    "numeric": "decimal",
    "float": "decimal",
    "real": "decimal",
    "money": "decimal",
    "smallmoney": "decimal",
    # Datetime family
    "date": "datetime",
    "datetime": "datetime",
    "datetime2": "datetime",
    "smalldatetime": "datetime",
    "datetimeoffset": "datetime",
}


def _configure_utf8_stdio(stdout: Any = None, stderr: Any = None) -> None:
    """Reconfigure stdio streams to UTF-8 on Windows GBK/cp1252 consoles."""
    for stream in (
        sys.stdout if stdout is None else stdout,
        sys.stderr if stderr is None else stderr,
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _validate_identifier(name: str, *, label: str) -> str:
    clean = str(name or "").strip()
    if not clean or len(clean) > _MAX_IDENT_LEN or not _SAFE_IDENT_RE.match(clean):
        raise ValueError(f"unsafe {label}: {name!r}")
    return clean


def _parse_int_flag(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return int(bool(raw))
    text = str(raw).strip()
    if not text:
        return 0
    try:
        return 1 if int(text) == 1 else 0
    except ValueError:
        return 0


def _resolve_readonly_qms_config_path(
    config_path: str = "",
    *,
    env: Mapping[str, str] | None = None,
    default_ro_path: str = DEFAULT_QMS_RO_DB_CONFIG,
) -> str:
    """Resolve strictly read-only QMS DB config path (never falls back to write credentials)."""
    e = os.environ if env is None else env
    explicit = (config_path or "").strip()
    env_ro = (e.get("NUVO_QMS_RO_DB_CONFIG") or "").strip()
    if explicit:
        candidate = explicit
    elif env_ro:
        candidate = env_ro
    elif default_ro_path and os.path.isfile(default_ro_path):
        candidate = default_ro_path
    else:
        raise RuntimeError(
            "RO_DB_CONFIG_MISSING: read-only QMS DB config is required; "
            "pass --qms-config or set NUVO_QMS_RO_DB_CONFIG "
            "(fallback to write credentials NUVO_QMS_DB_CONFIG / qms-db.json / NUVO_QMS_SQL_* is forbidden)."
        )

    basename = os.path.basename(candidate.replace("\\", "/")).lower()
    if basename == "qms-db.json":
        raise RuntimeError(
            f"RO_DB_CONFIG_MISSING: refusing read-write QMS config file {candidate!r}; "
            "provide a dedicated read-only config (e.g. qms-db-ro.json)."
        )
    if not os.path.isfile(candidate):
        raise RuntimeError(
            f"RO_DB_CONFIG_MISSING: read-only QMS DB config file not found: {candidate!r}"
        )
    return candidate


def build_probe_sql(table_names: Sequence[str], *, schema: str = "dbo") -> str:
    """Build a single-statement, strictly read-only INFORMATION_SCHEMA.COLUMNS query."""
    clean_tables: list[str] = []
    seen: set[str] = set()
    for raw in table_names:
        name = _validate_identifier(raw, label="table_name")
        key = name.lower()
        if key not in seen:
            seen.add(key)
            clean_tables.append(name)
    if not clean_tables:
        raise ValueError("table_names must not be empty")
    clean_schema = _validate_identifier(schema, label="schema") if schema else ""
    in_list = ", ".join(f"N'{t}'" for t in clean_tables)
    where_clause = f"TABLE_NAME IN ({in_list})"
    if clean_schema:
        where_clause = f"TABLE_SCHEMA = N'{clean_schema}' AND {where_clause}"
    sql = (
        "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE, "
        "CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE, COLUMN_DEFAULT, "
        "COLUMNPROPERTY(OBJECT_ID(QUOTENAME(TABLE_SCHEMA) + N'.' + QUOTENAME(TABLE_NAME)), "
        "COLUMN_NAME, 'IsIdentity') AS IS_IDENTITY, "
        "COLUMNPROPERTY(OBJECT_ID(QUOTENAME(TABLE_SCHEMA) + N'.' + QUOTENAME(TABLE_NAME)), "
        "COLUMN_NAME, 'IsComputed') AS IS_COMPUTED "
        "FROM INFORMATION_SCHEMA.COLUMNS "
        f"WHERE {where_clause} "
        "ORDER BY TABLE_NAME, COLUMN_NAME"
    )
    validate_readonly_sql(sql)
    return sql


def load_schema_contract(path: Path | str = DEFAULT_CONTRACT_PATH) -> dict[str, Any]:
    contract_path = Path(path)
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("targets"), dict):
        raise TypeError(f"invalid schema contract structure in {contract_path}")
    return data


def _normalize_column_rows(rows: Sequence[Any], cols: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """Normalize pipe (cols+list rows) or DB-API (dict/tuple rows) into uniform metadata dicts."""
    normalized: list[dict[str, Any]] = []
    col_names = [str(c).strip().upper() for c in (cols or ())]
    for raw in rows:
        if isinstance(raw, Mapping):
            upper_map = {str(k).strip().upper(): v for k, v in raw.items()}
        elif isinstance(raw, (list, tuple)) and col_names:
            upper_map = {col_names[i]: raw[i] if i < len(raw) else None for i in range(len(col_names))}
        else:
            continue
        table_name = str(upper_map.get("TABLE_NAME") or "").strip()
        column_name = str(upper_map.get("COLUMN_NAME") or "").strip()
        if not table_name or not column_name:
            continue
        raw_max_len = upper_map.get("CHARACTER_MAXIMUM_LENGTH")
        max_len: int | None
        if raw_max_len is None or str(raw_max_len).strip() == "":
            max_len = None
        else:
            try:
                max_len = int(raw_max_len)
            except (TypeError, ValueError):
                max_len = None
        raw_default = upper_map.get("COLUMN_DEFAULT")
        default_str = None if raw_default is None else str(raw_default).strip()
        if default_str == "":
            default_str = None
        normalized.append(
            {
                "table_schema": str(upper_map.get("TABLE_SCHEMA") or "dbo").strip(),
                "table_name": table_name,
                "column_name": column_name,
                "data_type": str(upper_map.get("DATA_TYPE") or "").strip().lower(),
                "character_maximum_length": max_len,
                "is_nullable": str(upper_map.get("IS_NULLABLE") or "YES").strip().upper(),
                "column_default": default_str,
                "is_identity": _parse_int_flag(upper_map.get("IS_IDENTITY")),
                "is_computed": _parse_int_flag(upper_map.get("IS_COMPUTED")),
            }
        )
    return normalized


def fetch_erp_columns(
    database: str,
    table_names: Sequence[str],
    *,
    schema: str = "dbo",
    timeout_sec: float = 10.0,
    query_fn: Callable[..., dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    sql = build_probe_sql(table_names, schema=schema)
    runner = query_fn or default_pipe_query
    res = runner(
        database,
        sql,
        max_rows=PROBE_MAX_ROWS,
        req_id_prefix="schema-probe",
        timeout_s=float(timeout_sec),
    )
    if not isinstance(res, Mapping) or not res.get("ok"):
        err = res.get("error") if isinstance(res, Mapping) else "invalid pipe response"
        raise RuntimeError(f"ERP schema probe query failed ({database}): {err}")
    raw_rows = res.get("rows") or []
    if res.get("truncated") or len(raw_rows) >= PROBE_MAX_ROWS:
        raise RuntimeError(
            f"ERP schema probe result truncated ({database}): "
            f"truncated={bool(res.get('truncated'))}, rows={len(raw_rows)}, PROBE_MAX_ROWS={PROBE_MAX_ROWS}"
        )
    return _normalize_column_rows(raw_rows, res.get("cols") or [])


def fetch_qms_columns(
    database: str,
    table_names: Sequence[str],
    *,
    schema: str = "dbo",
    timeout_sec: float = 10.0,
    config_path: str = "",
    connector: Callable[..., Any] | None = None,
    cfg: QmsDbConfig | None = None,
) -> list[dict[str, Any]]:
    sql = build_probe_sql(table_names, schema=schema)
    if cfg is not None:
        db_cfg = cfg
    else:
        ro_config_path = _resolve_readonly_qms_config_path(config_path)
        db_cfg = load_qms_db_config(
            config_path=ro_config_path,
            default_database=database,
            allowed_databases=(database,),
            prefer_readonly=True,
            allow_env_fallback=False,
            allow_env_db_override=False,
        )
    conn = connect_qms_sql(
        db_cfg,
        readonly=True,
        timeout=max(1, int(timeout_sec)),
        login_timeout=min(10, max(1, int(timeout_sec))),
        app_name="nuvo-schema-probe",
        as_dict=True,
        connector=connector,
    )
    with contextlib.closing(conn):
        with contextlib.closing(conn.cursor()) as cur:
            cur.execute(sql)
            cols = cursor_columns(cur)
            raw_rows = cur.fetchall()
            dict_rows = [row_to_dict(r, cols) for r in raw_rows]
            return _normalize_column_rows(dict_rows, cols)


def types_compatible(expected_type: str, actual_type: str) -> bool:
    exp = str(expected_type or "").strip().lower()
    act = str(actual_type or "").strip().lower()
    if not exp:
        return True
    if exp == act:
        return True
    exp_family = _TYPE_FAMILIES.get(exp)
    act_family = _TYPE_FAMILIES.get(act)
    return bool(exp_family and act_family and exp_family == act_family)


def evaluate_target_contract(
    target_spec: Mapping[str, Any],
    observed_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare observed INFORMATION_SCHEMA rows against a single target contract."""
    database = str(target_spec.get("database") or "")
    schema = str(target_spec.get("schema") or "dbo")
    tables_spec = target_spec.get("tables") or {}

    observed_by_table: dict[str, dict[str, dict[str, Any]]] = {}
    for row in observed_rows:
        tkey = str(row.get("table_name") or "").strip().lower()
        ckey = str(row.get("column_name") or "").strip().lower()
        if not tkey or not ckey:
            continue
        observed_by_table.setdefault(tkey, {})[ckey] = dict(row)

    missing_tables: list[str] = []
    missing_columns: dict[str, list[str]] = {}
    unexpected_required_columns: dict[str, list[dict[str, Any]]] = {}
    type_mismatches: dict[str, list[dict[str, Any]]] = {}

    for table_name, tspec in tables_spec.items():
        tkey = str(table_name).strip().lower()
        actual_cols = observed_by_table.get(tkey)
        if not actual_cols:
            missing_tables.append(table_name)
            continue

        req_cols_spec = tspec.get("required_columns") or {}
        req_norm_keys: set[str] = set()
        t_missing: list[str] = []
        t_type_bad: list[dict[str, Any]] = []

        for col_name, col_spec in req_cols_spec.items():
            ckey = str(col_name).strip().lower()
            req_norm_keys.add(ckey)
            actual = actual_cols.get(ckey)
            if actual is None:
                t_missing.append(col_name)
                continue

            exp_type = str((col_spec or {}).get("type") or "").strip().lower()
            act_type = str(actual.get("data_type") or "").strip().lower()
            if exp_type and not types_compatible(exp_type, act_type):
                t_type_bad.append(
                    {
                        "column": col_name,
                        "expected_type": exp_type,
                        "actual_type": act_type,
                        "reason": "type_incompatible",
                    }
                )
            exp_max_len = (col_spec or {}).get("max_len")
            act_max_len = actual.get("character_maximum_length")
            if (
                isinstance(exp_max_len, int)
                and exp_max_len > 0
                and isinstance(act_max_len, int)
                and act_max_len > 0
                and act_max_len < exp_max_len
            ):
                t_type_bad.append(
                    {
                        "column": col_name,
                        "expected_type": exp_type,
                        "actual_type": act_type,
                        "expected_max_len": exp_max_len,
                        "actual_max_len": act_max_len,
                        "reason": "max_len_too_small",
                    }
                )

        if t_missing:
            missing_columns[table_name] = t_missing
        if t_type_bad:
            type_mismatches[table_name] = t_type_bad

        if bool(tspec.get("strict_not_null_check", True)):
            t_unexpected: list[dict[str, Any]] = []
            for ckey, actual in sorted(actual_cols.items()):
                if ckey in req_norm_keys:
                    continue
                is_identity = _parse_int_flag(actual.get("is_identity")) == 1
                is_computed = _parse_int_flag(actual.get("is_computed")) == 1
                act_type = str(actual.get("data_type") or "").strip().lower()
                if is_identity or is_computed or act_type in _AUTO_GENERATED_TYPES:
                    continue
                is_nullable = str(actual.get("is_nullable") or "YES").strip().upper()
                has_default = actual.get("column_default") is not None
                if is_nullable == "NO" and not has_default:
                    t_unexpected.append(
                        {
                            "column": actual.get("column_name") or ckey,
                            "data_type": act_type,
                            "is_nullable": is_nullable,
                            "column_default": None,
                        }
                    )
            if t_unexpected:
                unexpected_required_columns[table_name] = t_unexpected

    ok = not (
        missing_tables
        or missing_columns
        or unexpected_required_columns
        or type_mismatches
    )
    return {
        "ok": ok,
        "database": database,
        "schema": schema,
        "checked_tables": len(tables_spec),
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
        "unexpected_required_columns": unexpected_required_columns,
        "type_mismatches": type_mismatches,
        "error": None,
    }


def build_target_snapshot(
    target_spec: Mapping[str, Any],
    observed_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Build pure schema metadata snapshot (zero business rows)."""
    tables: dict[str, dict[str, Any]] = {}
    for row in observed_rows:
        tname = str(row.get("table_name") or "").strip()
        cname = str(row.get("column_name") or "").strip()
        if not tname or not cname:
            continue
        tentry = tables.setdefault(tname, {"columns": {}})
        tentry["columns"][cname] = {
            "data_type": str(row.get("data_type") or "").strip().lower(),
            "max_len": row.get("character_maximum_length"),
            "nullable": str(row.get("is_nullable") or "YES").strip().upper() != "NO",
            "has_default": row.get("column_default") is not None,
            "is_identity": _parse_int_flag(row.get("is_identity")) == 1,
            "is_computed": _parse_int_flag(row.get("is_computed")) == 1,
        }
    return {
        "ok": True,
        "database": str(target_spec.get("database") or ""),
        "schema": str(target_spec.get("schema") or "dbo"),
        "table_count": len(tables),
        "tables": tables,
        "error": None,
    }


def run_probe(
    *,
    mode: str = "check",
    target: str = "both",
    contract_path: Path | str = DEFAULT_CONTRACT_PATH,
    timeout_sec: float = 10.0,
    qms_config_path: str = "",
    erp_query_fn: Callable[..., dict[str, Any]] | None = None,
    qms_connector: Callable[..., Any] | None = None,
    qms_cfg: QmsDbConfig | None = None,
) -> dict[str, Any]:
    contract = load_schema_contract(contract_path)
    targets_map = contract["targets"]
    selected = ["erp", "qms"] if target == "both" else [target]

    results: dict[str, dict[str, Any]] = {}
    overall_ok = True

    for tname in selected:
        tspec = targets_map.get(tname)
        if not isinstance(tspec, Mapping):
            results[tname] = {"ok": False, "error": f"target {tname!r} missing from contract"}
            overall_ok = False
            continue
        database = str(tspec.get("database") or "")
        schema = str(tspec.get("schema") or "dbo")
        table_names = list((tspec.get("tables") or {}).keys())
        try:
            if tname == "erp":
                rows = fetch_erp_columns(
                    database,
                    table_names,
                    schema=schema,
                    timeout_sec=timeout_sec,
                    query_fn=erp_query_fn,
                )
            elif tname == "qms":
                rows = fetch_qms_columns(
                    database,
                    table_names,
                    schema=schema,
                    timeout_sec=timeout_sec,
                    config_path=qms_config_path,
                    connector=qms_connector,
                    cfg=qms_cfg,
                )
            else:
                raise ValueError(f"unsupported target: {tname!r}")
        except Exception as exc:  # noqa: BLE001 - DB drivers raise custom Exception subclasses
            results[tname] = {
                "ok": False,
                "database": database,
                "schema": schema,
                "checked_tables": len(table_names),
                "missing_tables": [],
                "missing_columns": {},
                "unexpected_required_columns": {},
                "type_mismatches": {},
                "error": str(exc),
            }
            overall_ok = False
            continue

        if mode == "snapshot":
            res = build_target_snapshot(tspec, rows)
        else:
            res = evaluate_target_contract(tspec, rows)
        results[tname] = res
        if not res.get("ok"):
            overall_ok = False

    report: dict[str, Any] = {
        "ok": overall_ok,
        "mode": mode,
        "contract_path": str(Path(contract_path)),
        "contract_version": contract.get("version"),
        "targets": results,
    }
    if mode == "snapshot":
        report["metadata_only"] = True
    return report


def _print_human_report(report: Mapping[str, Any]) -> None:
    mode = report.get("mode", "check")
    print(f"[schema-probe] mode={mode} ok={report.get('ok')}")
    for tname, tres in (report.get("targets") or {}).items():
        status = "PASS" if tres.get("ok") else "FAIL"
        print(f"  - {tname} ({tres.get('database')}): {status}")
        if tres.get("error"):
            print(f"    error: {tres['error']}")
        if mode == "snapshot":
            print(f"    tables: {tres.get('table_count', 0)} (metadata only)")
            continue
        if tres.get("missing_tables"):
            print(f"    missing_tables: {', '.join(tres['missing_tables'])}")
        for tbl, cols in (tres.get("missing_columns") or {}).items():
            print(f"    missing_columns[{tbl}]: {', '.join(cols)}")
        for tbl, cols in (tres.get("unexpected_required_columns") or {}).items():
            names = ", ".join(str(c.get("column")) for c in cols)
            print(f"    unexpected_required_columns[{tbl}]: {names}")
        for tbl, items in (tres.get("type_mismatches") or {}).items():
            desc = ", ".join(
                f"{m.get('column')}({m.get('expected_type')}!={m.get('actual_type')}:{m.get('reason')})"
                for m in items
            )
            print(f"    type_mismatches[{tbl}]: {desc}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only INFORMATION_SCHEMA contract probe for ERP and QMS."
    )
    parser.add_argument(
        "--mode",
        choices=("check", "snapshot"),
        default="check",
        help="Probe mode: check against contract (default) or snapshot metadata only.",
    )
    parser.add_argument(
        "--target",
        choices=("erp", "qms", "both"),
        default="both",
        help="Target database(s) to probe (default: both).",
    )
    parser.add_argument(
        "--contract",
        default=str(DEFAULT_CONTRACT_PATH),
        help="Path to schema_contract.json.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Per-target query timeout in seconds (default: 10.0).",
    )
    parser.add_argument(
        "--qms-config",
        default="",
        help="Optional QMS db config JSON path (readonly credentials preferred).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    report = run_probe(
        mode=args.mode,
        target=args.target,
        contract_path=args.contract,
        timeout_sec=args.timeout,
        qms_config_path=args.qms_config,
    )
    if args.json_output:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human_report(report)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
