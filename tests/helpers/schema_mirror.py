"""Local SQLite empty-shell mirror for ERP & QMS schema probe and write-readback tests.

Builds empty SQLite tables + `INFORMATION_SCHEMA_COLUMNS` directly from
`config/schema_contract.json`, provides a thin T-SQL -> SQLite DB-API adapter for
`adapters.qms._qms_sql.connect_qms_sql(..., connector=...)`, and provides an ERP
`TxPlan` local executor for real Read-Your-Own-Writes verification with zero
test-only branches in production code.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from services.sksoft_erp.erp_sql import (
    SESSION_BH_LIT,
    SESSION_YHMC_LIT,
    TxPlan,
    sql_lit,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONTRACT_PATH = REPO_ROOT / "config" / "schema_contract.json"

_TABLE_HINT_RE = re.compile(
    r"\bWITH\s*\(\s*(?:(?:UPDLOCK|HOLDLOCK|NOLOCK|ROWLOCK|TABLOCKX?|PAGLOCK|"
    r"READUNCOMMITTED|READCOMMITTED|REPEATABLEREAD|SERIALIZABLE|NOWAIT)"
    r"(?:\s*,\s*)?)+\)",
    re.IGNORECASE,
)
_COLUMNPROPERTY_IDENTITY_RE = re.compile(
    r"COLUMNPROPERTY\s*\(\s*OBJECT_ID\s*\(\s*QUOTENAME\s*\(\s*TABLE_SCHEMA\s*\)\s*\+\s*"
    r"N?'\.'\s*\+\s*QUOTENAME\s*\(\s*TABLE_NAME\s*\)\s*\)\s*,\s*COLUMN_NAME\s*,\s*N?'IsIdentity'\s*\)",
    re.IGNORECASE,
)
_COLUMNPROPERTY_COMPUTED_RE = re.compile(
    r"COLUMNPROPERTY\s*\(\s*OBJECT_ID\s*\(\s*QUOTENAME\s*\(\s*TABLE_SCHEMA\s*\)\s*\+\s*"
    r"N?'\.'\s*\+\s*QUOTENAME\s*\(\s*TABLE_NAME\s*\)\s*\)\s*,\s*COLUMN_NAME\s*,\s*N?'IsComputed'\s*\)",
    re.IGNORECASE,
)
_IF_RAISERROR_RE = re.compile(
    r"^\s*IF\s+(?P<cond>.+?)\s+BEGIN\s+RAISERROR\s*\(\s*(?:N)?'(?P<msg>(?:[^']|'')*)'"
    r"[^)]*\)\s*;\s*ROLLBACK\s+TRAN\s*;\s*RETURN\s+END\s*$",
    re.IGNORECASE | re.DOTALL,
)
_DECLARE_VAR_RE = re.compile(
    r"^\s*DECLARE\s+(?P<var>@[A-Za-z_][A-Za-z0-9_]*)\b",
    re.IGNORECASE,
)
_SELECT_ASSIGN_RE = re.compile(
    r"^\s*SELECT\s+(?P<var>@[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<rest>.+)$",
    re.IGNORECASE | re.DOTALL,
)
_SET_ISOLATION_RE = re.compile(
    r"^\s*SET\s+TRANSACTION\s+ISOLATION\s+LEVEL\b",
    re.IGNORECASE,
)
_ROWCOUNT_COND_RE = re.compile(
    r"^\s*@@ROWCOUNT\s*(?P<op><>|!=|=|<=|>=|<|>)\s*(?P<val>-?\d+)\s*$",
    re.IGNORECASE,
)
_SCALAR_COND_RE = re.compile(
    r"^\s*\((?P<subquery>SELECT\b.+)\)\s*(?P<op><>|!=|=|<=|>=|<|>)\s*(?P<val>-?\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_EXISTS_COND_RE = re.compile(
    r"^\s*(?P<neg>NOT\s+)?EXISTS\s*\((?P<subquery>.+)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_STRING_FUNCS = frozenset(
    {
        "CHAR",
        "RTRIM",
        "LTRIM",
        "UPPER",
        "LOWER",
        "REPLACE",
        "SUBSTRING",
        "SUBSTR",
        "RIGHT",
        "LEFT",
    }
)


def _sqlite_affinity(sql_type: str) -> str:
    t = str(sql_type or "").strip().lower()
    if t in {"int", "integer", "smallint", "tinyint", "bigint", "bit"}:
        return "INTEGER"
    if t in {"decimal", "numeric", "float", "real", "money", "smallmoney"}:
        return "REAL"
    return "TEXT"


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _register_tsql_functions(conn: sqlite3.Connection) -> None:
    """Register thin T-SQL scalar helpers needed by production ERP/QMS SQL on SQLite."""

    def _charindex(needle: Any, haystack: Any) -> int:
        if needle is None or haystack is None:
            return 0
        idx = str(haystack).find(str(needle))
        return idx + 1 if idx >= 0 else 0

    def _year(val: Any) -> int | None:
        if val is None:
            return None
        s = str(val).strip()
        if len(s) >= 4 and s[:4].isdigit():
            return int(s[:4])
        return None

    def _right(val: Any, count: Any) -> str | None:
        if val is None or count is None:
            return None
        n = max(0, int(count))
        s = str(val)
        return s[-n:] if n > 0 else ""

    def _len(val: Any) -> int | None:
        if val is None:
            return None
        return len(str(val).rstrip(" "))

    def _substring(val: Any, start: Any, length: Any) -> str | None:
        if val is None or start is None or length is None:
            return None
        s = str(val)
        st = max(0, int(start) - 1)
        ln = max(0, int(length))
        return s[st : st + ln]

    conn.create_function("CHARINDEX", 2, _charindex)
    conn.create_function("YEAR", 1, _year)
    conn.create_function("RIGHT", 2, _right)
    conn.create_function("LEN", 1, _len)
    conn.create_function("SUBSTRING", 3, _substring)


def _coerce_sqlite_param(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, Decimal):
        return float(value)
    return value


def _coerce_sqlite_params(params: Any) -> Any:
    if params is None:
        return None
    if isinstance(params, Mapping):
        return {k: _coerce_sqlite_param(v) for k, v in params.items()}
    if isinstance(params, (list, tuple)):
        return tuple(_coerce_sqlite_param(v) for v in params)
    return _coerce_sqlite_param(params)


def _ensure_metadata_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS INFORMATION_SCHEMA_COLUMNS (
            TABLE_SCHEMA TEXT NOT NULL,
            TABLE_NAME TEXT NOT NULL,
            COLUMN_NAME TEXT NOT NULL,
            DATA_TYPE TEXT NOT NULL,
            CHARACTER_MAXIMUM_LENGTH INTEGER,
            IS_NULLABLE TEXT NOT NULL,
            COLUMN_DEFAULT TEXT,
            IS_IDENTITY INTEGER NOT NULL DEFAULT 0,
            IS_COMPUTED INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    existing_cols = {
        str(row[1]).upper()
        for row in conn.execute("PRAGMA table_info(INFORMATION_SCHEMA_COLUMNS)").fetchall()
    }
    if "IS_IDENTITY" not in existing_cols:
        conn.execute(
            "ALTER TABLE INFORMATION_SCHEMA_COLUMNS ADD COLUMN IS_IDENTITY INTEGER NOT NULL DEFAULT 0"
        )
    if "IS_COMPUTED" not in existing_cols:
        conn.execute(
            "ALTER TABLE INFORMATION_SCHEMA_COLUMNS ADD COLUMN IS_COMPUTED INTEGER NOT NULL DEFAULT 0"
        )


def build_mirror_db(
    sqlite_path: Path | str,
    contract_path: Path | str = DEFAULT_CONTRACT_PATH,
    *,
    target: str = "both",
) -> dict[str, Any]:
    """Create empty SQLite shell tables + INFORMATION_SCHEMA_COLUMNS idempotently."""
    cpath = Path(contract_path)
    contract = json.loads(cpath.read_text(encoding="utf-8"))
    targets_map = contract.get("targets") or {}
    selected = ["erp", "qms"] if target == "both" else [target]

    db_path = Path(sqlite_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    created_tables: list[str] = []
    try:
        _ensure_metadata_table(conn)
        for tname in selected:
            tspec = targets_map.get(tname)
            if tspec is None:
                raise ValueError(f"target {tname!r} not found in {cpath}")
            if not isinstance(tspec, Mapping):
                raise TypeError(f"target {tname!r} spec must be a mapping in {cpath}")
            schema = str(tspec.get("schema") or "dbo")
            tables = tspec.get("tables") or {}
            for table_name, table_spec in tables.items():
                req_cols = table_spec.get("required_columns") or {}
                col_defs: list[str] = []
                # Idempotent metadata overwrite per (schema, table_name)
                conn.execute(
                    "DELETE FROM INFORMATION_SCHEMA_COLUMNS "
                    "WHERE LOWER(TABLE_SCHEMA) = LOWER(?) AND LOWER(TABLE_NAME) = LOWER(?)",
                    (schema, table_name),
                )
                for col_name, col_spec in req_cols.items():
                    ctype = str((col_spec or {}).get("type") or "varchar").strip().lower()
                    nullable = bool((col_spec or {}).get("nullable", True))
                    max_len = (col_spec or {}).get("max_len")
                    default_val = (col_spec or {}).get("default")
                    is_identity = 1 if bool((col_spec or {}).get("identity", False)) else 0
                    is_computed = 1 if bool((col_spec or {}).get("computed", False)) else 0
                    affinity = _sqlite_affinity(ctype)
                    col_sql = f"{_quote_ident(col_name)} {affinity}"
                    if not nullable:
                        col_sql += " NOT NULL"
                    col_defs.append(col_sql)

                    conn.execute(
                        """
                        INSERT INTO INFORMATION_SCHEMA_COLUMNS (
                            TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE,
                            CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE, COLUMN_DEFAULT,
                            IS_IDENTITY, IS_COMPUTED
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            schema,
                            table_name,
                            col_name,
                            ctype,
                            int(max_len) if isinstance(max_len, int) else None,
                            "YES" if nullable else "NO",
                            None if default_val is None else str(default_val),
                            is_identity,
                            is_computed,
                        ),
                    )
                ddl = f"CREATE TABLE IF NOT EXISTS {_quote_ident(table_name)} ({', '.join(col_defs)})"
                conn.execute(ddl)
                created_tables.append(table_name)
        conn.commit()
    finally:
        conn.close()
    return {"sqlite_path": str(db_path), "tables": created_tables}


def drop_mirror_column(sqlite_path: Path | str, table_name: str, column_name: str) -> None:
    """Simulate a dropped column in INFORMATION_SCHEMA_COLUMNS."""
    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.execute(
            "DELETE FROM INFORMATION_SCHEMA_COLUMNS WHERE LOWER(TABLE_NAME) = LOWER(?) AND LOWER(COLUMN_NAME) = LOWER(?)",
            (table_name, column_name),
        )
        conn.commit()
    finally:
        conn.close()


def rename_mirror_column(
    sqlite_path: Path | str,
    table_name: str,
    old_name: str,
    new_name: str,
) -> None:
    """Simulate a renamed column in INFORMATION_SCHEMA_COLUMNS."""
    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.execute(
            "UPDATE INFORMATION_SCHEMA_COLUMNS SET COLUMN_NAME = ? WHERE LOWER(TABLE_NAME) = LOWER(?) AND LOWER(COLUMN_NAME) = LOWER(?)",
            (new_name, table_name, old_name),
        )
        conn.commit()
    finally:
        conn.close()


def add_mirror_column(
    sqlite_path: Path | str,
    table_name: str,
    column_name: str,
    data_type: str = "nvarchar",
    *,
    nullable: bool = True,
    max_len: int | None = None,
    default: str | None = None,
    schema: str = "dbo",
    is_identity: bool = False,
    is_computed: bool = False,
) -> None:
    """Simulate a newly added column in INFORMATION_SCHEMA_COLUMNS."""
    conn = sqlite3.connect(str(sqlite_path))
    try:
        _ensure_metadata_table(conn)
        conn.execute(
            """
            INSERT INTO INFORMATION_SCHEMA_COLUMNS (
                TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE,
                CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE, COLUMN_DEFAULT,
                IS_IDENTITY, IS_COMPUTED
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                schema,
                table_name,
                column_name,
                data_type.strip().lower(),
                max_len,
                "YES" if nullable else "NO",
                default,
                1 if is_identity else 0,
                1 if is_computed else 0,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def alter_mirror_column_type(
    sqlite_path: Path | str,
    table_name: str,
    column_name: str,
    new_data_type: str,
    *,
    max_len: int | None = None,
) -> None:
    """Simulate a column data type or max_len change in INFORMATION_SCHEMA_COLUMNS."""
    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.execute(
            """
            UPDATE INFORMATION_SCHEMA_COLUMNS
            SET DATA_TYPE = ?, CHARACTER_MAXIMUM_LENGTH = ?
            WHERE LOWER(TABLE_NAME) = LOWER(?) AND LOWER(COLUMN_NAME) = LOWER(?)
            """,
            (new_data_type.strip().lower(), max_len, table_name, column_name),
        )
        conn.commit()
    finally:
        conn.close()


def drop_mirror_table(sqlite_path: Path | str, table_name: str) -> None:
    """Simulate a missing table in INFORMATION_SCHEMA_COLUMNS."""
    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.execute(
            "DELETE FROM INFORMATION_SCHEMA_COLUMNS WHERE LOWER(TABLE_NAME) = LOWER(?)",
            (table_name,),
        )
        conn.commit()
    finally:
        conn.close()


def _find_matching_close_paren(sql: str, open_idx: int) -> int:
    depth = 0
    i = open_idx
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _find_matching_open_paren(sql: str, close_idx: int) -> int:
    depth = 0
    i = close_idx
    while i >= 0:
        ch = sql[i]
        if ch == "'":
            i -= 1
            while i >= 0:
                if sql[i] == "'":
                    if i - 1 >= 0 and sql[i - 1] == "'":
                        i -= 2
                        continue
                    i -= 1
                    break
                i -= 1
            continue
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                return i
        i -= 1
    return -1


def _rewrite_cast_expressions(sql_chunk: str) -> str:
    """Rewrite T-SQL CAST(expr AS decimal(p,s)|varchar[(n)]|int) into SQLite equivalents."""
    out = sql_chunk
    cast_re = re.compile(r"\bCAST\s*\(", re.IGNORECASE)
    pos = 0
    while True:
        match = cast_re.search(out, pos)
        if not match:
            break
        open_idx = match.end() - 1
        close_idx = _find_matching_close_paren(out, open_idx)
        if close_idx == -1:
            break
        inner = out[open_idx + 1 : close_idx]
        dec_match = re.search(
            r"\s+AS\s+(?:decimal|numeric)\s*\(\s*\d+\s*,\s*(\d+)\s*\)\s*$",
            inner,
            re.IGNORECASE,
        )
        if dec_match:
            scale = int(dec_match.group(1))
            expr = _rewrite_cast_expressions(inner[: dec_match.start()])
            replacement = f"ROUND(CAST({expr} AS REAL), {scale})"
            out = out[: match.start()] + replacement + out[close_idx + 1 :]
            pos = match.start() + len(replacement)
            continue
        str_match = re.search(
            r"\s+AS\s+n?(?:var)?char(?:\s*\(\s*(?:\d+|max)\s*\))?\s*$",
            inner,
            re.IGNORECASE,
        )
        if str_match:
            expr = _rewrite_cast_expressions(inner[: str_match.start()])
            replacement = f"CAST({expr} AS TEXT)"
            out = out[: match.start()] + replacement + out[close_idx + 1 :]
            pos = match.start() + len(replacement)
            continue
        int_match = re.search(
            r"\s+AS\s+(?:big|small|tiny)?int\s*$",
            inner,
            re.IGNORECASE,
        )
        if int_match:
            expr = _rewrite_cast_expressions(inner[: int_match.start()])
            replacement = f"CAST({expr} AS INTEGER)"
            out = out[: match.start()] + replacement + out[close_idx + 1 :]
            pos = match.start() + len(replacement)
            continue
        pos = match.end()
    return out


def _is_string_expr_before_plus(sql: str, plus_idx: int) -> bool:
    j = plus_idx - 1
    while j >= 0 and sql[j].isspace():
        j -= 1
    if j < 0:
        return False
    if sql[j] == "'":
        return True
    if sql[j] == ")":
        open_idx = _find_matching_open_paren(sql, j)
        if open_idx < 0:
            return False
        k = open_idx - 1
        while k >= 0 and sql[k].isspace():
            k -= 1
        end_word = k + 1
        while k >= 0 and (sql[k].isalnum() or sql[k] == "_"):
            k -= 1
        func_name = sql[k + 1 : end_word].upper()
        if func_name in _STRING_FUNCS:
            return True
        if func_name == "CAST":
            inner = sql[open_idx + 1 : j]
            if re.search(r"\bAS\s+TEXT\s*$", inner, re.IGNORECASE):
                return True
    return False


def _is_string_expr_after_plus(sql: str, plus_idx: int) -> bool:
    n = len(sql)
    j = plus_idx + 1
    while j < n and sql[j].isspace():
        j += 1
    if j >= n:
        return False
    if sql[j] == "'":
        return True
    match = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", sql[j:])
    if match:
        func_name = match.group(1).upper()
        if func_name in _STRING_FUNCS:
            return True
        if func_name == "CAST":
            open_idx = j + match.end() - 1
            close_idx = _find_matching_close_paren(sql, open_idx)
            if close_idx != -1:
                inner = sql[open_idx + 1 : close_idx]
                if re.search(r"\bAS\s+TEXT\s*$", inner, re.IGNORECASE):
                    return True
    return False


def _replace_string_concat_plus(sql: str) -> str:
    """Replace T-SQL string-concatenation `+` with SQLite `||` without altering arithmetic `+`."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
            continue
        if ch == "+" and (i == 0 or sql[i - 1] != "+") and (i + 1 >= n or sql[i + 1] != "+"):
            if _is_string_expr_before_plus(sql, i) or _is_string_expr_after_plus(sql, i):
                out.append("||")
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _translate_code_segment(seg: str) -> str:
    """Translate non-string-literal T-SQL syntax fragments into SQLite SQL."""
    s = re.sub(r"\bINFORMATION_SCHEMA\s*\.\s*COLUMNS\b", "INFORMATION_SCHEMA_COLUMNS", seg, flags=re.IGNORECASE)
    s = re.sub(r"\bdbo\s*\.\s*\[([^\]]+)\]", r'"\1"', s, flags=re.IGNORECASE)
    s = re.sub(r"\bdbo\s*\.\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\[([^\]]+)\]", r'"\1"', s)
    s = _TABLE_HINT_RE.sub("", s)
    s = re.sub(r"\bCOLLATE\s+[A-Za-z0-9_]+\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bINSERT\s+(?!INTO\b)([A-Za-z_\"][A-Za-z0-9_\"$.]*)", r"INSERT INTO \1", s, flags=re.IGNORECASE)
    s = re.sub(r"\bISNULL\s*\(", "IFNULL(", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:GETDATE|SYSDATETIME)\s*\(\s*\)", "CURRENT_TIMESTAMP", s, flags=re.IGNORECASE)
    s = s.replace("%s", "?")
    return s


def translate_tsql_to_sqlite(sql: str, *, concat_plus_to_pipes: bool = False) -> str:
    """Translate a thin subset of T-SQL used by QMS/ERP into SQLite-compatible SQL."""
    pre = _COLUMNPROPERTY_IDENTITY_RE.sub("IS_IDENTITY", sql)
    pre = _COLUMNPROPERTY_COMPUTED_RE.sub("IS_COMPUTED", pre)
    pre = re.sub(
        r"CONVERT\s*\(\s*datetime\s*,\s*CONVERT\s*\(\s*varchar\s*\(\s*10\s*\)\s*,\s*GETDATE\s*\(\s*\)\s*,\s*120\s*\)\s*,\s*120\s*\)",
        "substr(CURRENT_TIMESTAMP, 1, 10)",
        pre,
        flags=re.IGNORECASE,
    )
    pre = re.sub(
        r"CONVERT\s*\(\s*varchar\s*\(\s*10\s*\)\s*,\s*([^,]+?)\s*,\s*120\s*\)",
        r"substr(\1, 1, 10)",
        pre,
        flags=re.IGNORECASE,
    )
    pre = re.sub(
        r"\bNOT\s+LIKE\s+'%\[\^0-9\]%'",
        "NOT GLOB '*[^0-9]*'",
        pre,
        flags=re.IGNORECASE,
    )

    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(pre)
    buf: list[str] = []

    def _flush() -> None:
        if buf:
            tokens.append(("code", "".join(buf)))
            buf.clear()

    while i < n:
        ch = pre[i]
        # Strip T-SQL N'...' Unicode prefix when not part of an identifier
        if ch in ("N", "n") and i + 1 < n and pre[i + 1] == "'":
            prev = pre[i - 1] if i > 0 else " "
            if not (prev.isalnum() or prev == "_"):
                i += 1
                ch = "'"
        if ch == "'":
            _flush()
            j = i + 1
            while j < n:
                if pre[j] == "'":
                    if j + 1 < n and pre[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            tokens.append(("str", pre[i:j]))
            i = j
            continue
        buf.append(ch)
        i += 1
    _flush()

    rebuilt_parts: list[str] = []
    for kind, text in tokens:
        if kind == "str":
            rebuilt_parts.append(text)
        else:
            rebuilt_parts.append(_translate_code_segment(text))

    result = "".join(rebuilt_parts)
    result = _rewrite_cast_expressions(result)
    if concat_plus_to_pipes:
        result = _replace_string_concat_plus(result)

    # SQLite requires GROUP BY before HAVING when no GROUP BY is present
    if re.search(r"\bHAVING\b", result, re.IGNORECASE) and not re.search(
        r"\bGROUP\s+BY\b", result, re.IGNORECASE
    ):
        result = re.sub(r"\bHAVING\b", "GROUP BY 1 HAVING", result, count=1, flags=re.IGNORECASE)

    # Handle simple `SELECT TOP N ...`
    top_match = re.match(r"^\s*SELECT\s+TOP\s+(\d+)\b", result, re.IGNORECASE)
    if top_match and not re.search(r"\bLIMIT\b", result, re.IGNORECASE):
        limit_n = top_match.group(1)
        result = re.sub(r"^\s*SELECT\s+TOP\s+\d+\b", "SELECT", result, count=1, flags=re.IGNORECASE)
        result = f"{result.rstrip()} LIMIT {limit_n}"

    return result


class _MirrorCursor:
    """Thin DB-API cursor wrapper emulating pytds cursor semantics on SQLite."""

    def __init__(self, inner: sqlite3.Cursor, *, as_dict: bool = True) -> None:
        self._inner = inner
        self._as_dict = as_dict

    @property
    def description(self) -> Any:
        return self._inner.description

    @property
    def rowcount(self) -> int:
        return self._inner.rowcount

    def execute(self, sql: str, params: Any = None) -> _MirrorCursor:
        if _SET_ISOLATION_RE.match(sql):
            return self
        translated = translate_tsql_to_sqlite(sql)
        if params is None:
            self._inner.execute(translated)
        else:
            self._inner.execute(translated, _coerce_sqlite_params(params))
        return self

    def executemany(self, sql: str, seq_of_params: Sequence[Any]) -> _MirrorCursor:
        translated = translate_tsql_to_sqlite(sql)
        coerced = [_coerce_sqlite_params(p) for p in seq_of_params]
        self._inner.executemany(translated, coerced)
        return self

    def _convert_row(self, row: tuple[Any, ...] | None) -> Any:
        if row is None or not self._as_dict:
            return row
        cols = [d[0] for d in (self._inner.description or ())]
        return {cols[i]: row[i] for i in range(len(cols))}

    def fetchone(self) -> Any:
        return self._convert_row(self._inner.fetchone())

    def fetchall(self) -> list[Any]:
        rows = self._inner.fetchall()
        if not self._as_dict:
            return list(rows)
        cols = [d[0] for d in (self._inner.description or ())]
        return [{cols[i]: r[i] for i in range(len(cols))} for r in rows]

    def fetchmany(self, size: int | None = None) -> list[Any]:
        rows = self._inner.fetchmany(size) if size is not None else self._inner.fetchmany()
        if not self._as_dict:
            return list(rows)
        cols = [d[0] for d in (self._inner.description or ())]
        return [{cols[i]: r[i] for i in range(len(cols))} for r in rows]

    def close(self) -> None:
        self._inner.close()

    def __enter__(self) -> _MirrorCursor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class _MirrorConnection:
    """Thin DB-API connection wrapper emulating pytds connection semantics on SQLite."""

    def __init__(self, sqlite_path: Path | str, *, as_dict: bool = True) -> None:
        self._conn = sqlite3.connect(str(sqlite_path))
        _register_tsql_functions(self._conn)
        self._as_dict = as_dict

    def cursor(self, as_dict: bool | None = None) -> _MirrorCursor:
        use_dict = self._as_dict if as_dict is None else bool(as_dict)
        return _MirrorCursor(self._conn.cursor(), as_dict=use_dict)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> _MirrorConnection:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def make_qms_mirror_connector(sqlite_path: Path | str) -> Callable[..., _MirrorConnection]:
    """Return a pytds-compatible `connector` callable backed by local SQLite mirror."""
    path = Path(sqlite_path)

    def _connect(**kwargs: Any) -> _MirrorConnection:
        return _MirrorConnection(path, as_dict=bool(kwargs.get("as_dict", True)))

    return _connect


def make_erp_mirror_query_fn(sqlite_path: Path | str) -> Callable[..., dict[str, Any]]:
    """Return a `default_pipe_query`-compatible callable backed by local SQLite mirror."""
    path = Path(sqlite_path)

    def _query(
        db: str,
        sql: str,
        max_rows: int = 5000,
        *,
        req_id_prefix: str = "mirror",
        timeout_s: float = 10.0,
        sanitize_error: Any = None,
        pipe_path: str | None = None,
    ) -> dict[str, Any]:
        _ = (db, req_id_prefix, timeout_s, sanitize_error, pipe_path)
        translated = translate_tsql_to_sqlite(sql)
        conn = sqlite3.connect(str(path))
        _register_tsql_functions(conn)
        try:
            cur = conn.cursor()
            cur.execute(translated)
            cols = [d[0] for d in (cur.description or ())]
            fetched = [list(r) for r in cur.fetchmany(max_rows + 1)]
            truncated = len(fetched) > max_rows
            rows = fetched[:max_rows]
            return {"ok": True, "cols": cols, "rows": rows, "truncated": truncated, "error": None}
        except (sqlite3.Error, ValueError) as exc:
            return {"ok": False, "cols": [], "rows": [], "truncated": False, "error": str(exc)}
        finally:
            conn.close()

    return _query


def _compare_values(lhs: float, op: str, rhs: float) -> bool:
    if op in ("<>", "!="):
        return lhs != rhs
    if op == "=":
        return lhs == rhs
    if op == "<":
        return lhs < rhs
    if op == ">":
        return lhs > rhs
    if op == "<=":
        return lhs <= rhs
    if op == ">=":
        return lhs >= rhs
    raise ValueError(f"unsupported comparison operator: {op!r}")


def _eval_guard_condition(cur: sqlite3.Cursor, cond: str, last_rowcount: int) -> bool:
    rc_match = _ROWCOUNT_COND_RE.match(cond)
    if rc_match:
        return _compare_values(float(last_rowcount), rc_match.group("op"), float(rc_match.group("val")))

    exists_match = _EXISTS_COND_RE.match(cond)
    if exists_match:
        sub_sql = translate_tsql_to_sqlite(exists_match.group("subquery"))
        cur.execute(sub_sql)
        found = cur.fetchone() is not None
        return (not found) if exists_match.group("neg") else found

    scalar_match = _SCALAR_COND_RE.match(cond)
    if scalar_match:
        sub_sql = translate_tsql_to_sqlite(scalar_match.group("subquery"))
        cur.execute(sub_sql)
        row = cur.fetchone()
        val = 0.0 if (row is None or row[0] is None) else float(row[0])
        return _compare_values(val, scalar_match.group("op"), float(scalar_match.group("val")))

    raise ValueError(f"unsupported T-SQL guard condition in mirror executor: {cond!r}")


def _substitute_tsql_vars(sql: str, vars_map: Mapping[str, Any]) -> str:
    if not vars_map:
        return sql
    out = sql
    for var_name, val in sorted(vars_map.items(), key=lambda kv: -len(kv[0])):
        if val is None:
            lit = "NULL"
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
            lit = str(val)
        else:
            lit = sql_lit(str(val))
        out = re.sub(rf"{re.escape(var_name)}\b", lambda _m, _lit=lit: _lit, out)
    return out


def execute_tx_plan_on_sqlite(
    sqlite_path: Path | str,
    tx_plan: TxPlan,
    *,
    session_yhmc: str = "tester",
    session_bh: str = "test01",
    commit: bool = True,
) -> dict[str, Any]:
    """Execute a real `erp_sql.TxPlan` on the local SQLite shell mirror with xt_rz audit."""
    yhmc_lit = sql_lit(session_yhmc)
    bh_lit = sql_lit(session_bh)
    conn = sqlite3.connect(str(sqlite_path))
    _register_tsql_functions(conn)
    conn.isolation_level = None  # explicit BEGIN / COMMIT / ROLLBACK
    cur = conn.cursor()
    last_rowcount = 0
    audit_xh: int | None = None
    verify_rows: list[tuple[Any, ...]] = []
    tsql_vars: dict[str, Any] = {}

    try:
        cur.execute("BEGIN")
        for raw_stmt in tx_plan.stmts:
            stmt = raw_stmt.replace(SESSION_YHMC_LIT, yhmc_lit).replace(SESSION_BH_LIT, bh_lit)
            decl = _DECLARE_VAR_RE.match(stmt)
            if decl:
                tsql_vars[decl.group("var")] = None
                continue
            assign = _SELECT_ASSIGN_RE.match(stmt)
            if assign:
                var_name = assign.group("var")
                eval_sql = _substitute_tsql_vars(f"SELECT {assign.group('rest')}", tsql_vars)
                translated_assign = translate_tsql_to_sqlite(eval_sql, concat_plus_to_pipes=True)
                cur.execute(translated_assign)
                row = cur.fetchone()
                tsql_vars[var_name] = row[0] if row is not None else None
                last_rowcount = 1 if row is not None else 0
                continue

            stmt = _substitute_tsql_vars(stmt, tsql_vars)
            guard = _IF_RAISERROR_RE.match(stmt)
            if guard:
                if _eval_guard_condition(cur, guard.group("cond"), last_rowcount):
                    cur.execute("ROLLBACK")
                    msg = guard.group("msg").replace("''", "'")
                    raise RuntimeError(f"RAISERROR: {msg}")
                continue
            translated = translate_tsql_to_sqlite(stmt)
            cur.execute(translated)
            last_rowcount = cur.rowcount

        if tx_plan.verify_sql:
            vsql = tx_plan.verify_sql.replace(SESSION_YHMC_LIT, yhmc_lit).replace(SESSION_BH_LIT, bh_lit)
            vsql = _substitute_tsql_vars(vsql, tsql_vars)
            translated_verify = translate_tsql_to_sqlite(vsql, concat_plus_to_pipes=True)
            cur.execute(translated_verify)
            verify_rows = [tuple(r) for r in cur.fetchall()]

        if commit:
            cur.execute("SELECT COALESCE(MAX(xh), 0) + 1 FROM xt_rz")
            audit_xh = int(cur.fetchone()[0])
            dlzmk = f"agent-write:{tx_plan.op}"[:50]
            dlmk = (tx_plan.target or tx_plan.op)[:120]
            cur.execute(
                """
                INSERT INTO xt_rz (xh, yhbh, dlzmk, dlmk, dlsj, tcsj)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """,
                (audit_xh, session_bh, dlzmk, dlmk),
            )
            cur.execute("COMMIT")
        else:
            cur.execute("ROLLBACK")
    except Exception:
        if conn.in_transaction:
            cur.execute("ROLLBACK")
        raise
    finally:
        cur.close()
        conn.close()

    return {
        "ok": True,
        "op": tx_plan.op,
        "committed": commit,
        "executed_stmts": len(tx_plan.stmts),
        "audit_xh": audit_xh,
        "verify_rows": verify_rows,
    }
