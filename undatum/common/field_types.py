"""One set of rules for the type of a field, shared by schema, stats, quality and schema-drift.

Types use one vocabulary: ``integer``, ``number``, ``boolean``, ``date``, ``datetime``, ``time``,
``string``, ``object``, ``array``, ``binary`` and ``null`` (no values seen).

Values read as text (CSV, TSV, XML and other formats not listed below) get the first of integer,
number, boolean, date and datetime that at least ``MIN_TYPED_SHARE`` of their non-empty values
convert to, in a sample of ``SAMPLE_ROWS`` records. Placeholders such as ``n/a`` count as empty,
a value with a leading zero (``007``) makes the field a string, and dates are ISO dates or
day-first dates (``31.12.2020``, ``31/12/2020``, ``31-12-2020``, ``2020/12/31``). Typed inputs
keep their own types: a string of digits stays a string. In formats without a type for dates
(``JSON_LIKE_FORMATS``) a string field is a date when DuckDB's JSON reader takes all its values for
dates; in formats that have one (``TYPED_FORMATS`` and spreadsheets) it is a string.
"""

from __future__ import annotations

import datetime
import decimal
import os
import tempfile
from collections.abc import Iterable
from typing import Any, Literal

MIN_TYPED_SHARE = 0.95
SAMPLE_ROWS = 10_000
# Placeholders that mean "no value" in text data.
NULL_TOKENS = ("", "na", "n/a", "null", "none", "nan", "-")
# Day-first dates, as in Russian and most European data (DuckDB reads ISO dates itself).
DATE_FORMATS = ("%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d")
# Text types in the order they are tried.
TEXT_TYPES = ("integer", "number", "boolean", "date", "datetime")
# Formats whose values have JSON types.
JSON_FORMATS = ("json", "jsonl", "ndjson")
# Other formats whose values have types but no type for dates, which are strings in them: they are
# typed as JSON. SQLite stores dates as ISO text, and MessagePack is mostly JSON data in another
# encoding (its extension type for timestamps is rarely written).
JSON_LIKE_FORMATS = (*JSON_FORMATS, "msgpack", "sqlite")
# Formats with a type for dates as well: a string is a string there, whatever its text.
TYPED_FORMATS = ("parquet", "orc", "arrow", "avro", "bson")
# DuckDB types for the text types (TRY_CAST targets and schema output).
DUCKDB_TYPES = {
    "integer": "BIGINT",
    "number": "DOUBLE",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "datetime": "TIMESTAMP",
    "time": "TIME",
    "string": "VARCHAR",
    "null": "VARCHAR",
}


def normalize_type(kind: str | None) -> str:
    """A DuckDB, JSON Schema or Frictionless type name as one of the normalized types."""
    text = (kind or "").strip().upper()
    if not text or text == "NULL":
        return "null"
    if text.endswith("[]") or text.startswith(("LIST", "ARRAY")):
        return "array"
    if text.startswith(("STRUCT", "MAP", "OBJECT", "JSON", "UNION")):
        return "object"
    integer = ("BIGINT", "INTEGER", "INT", "SMALLINT", "TINYINT", "HUGEINT", "UBIGINT", "UINTEGER")
    if text in integer or text in ("USMALLINT", "UTINYINT", "UHUGEINT", "INT64", "INT32", "YEAR"):
        return "integer"
    if text.startswith(("DOUBLE", "FLOAT", "REAL", "DECIMAL", "NUMERIC", "NUMBER")):
        return "number"
    if text.startswith(("BOOL",)):
        return "boolean"
    if text == "DATE":
        return "date"
    if text.startswith(("TIMESTAMP", "DATETIME", "DATE-TIME")):
        return "datetime"
    if text.startswith("TIME"):
        return "time"
    if text in ("BLOB", "BYTEA", "BINARY", "VARBINARY"):
        return "binary"
    return "string"


def value_rules(
    format_id: str | None, typed_values: bool = False
) -> Literal["typed", "json", "text"]:
    """How the fields of an input are typed.

    Args:
        format_id: Input format.
        typed_values: The reader gives typed values whatever the format (spreadsheets).

    Returns:
        ``typed``: values keep their types; ``json``: they do, but strings may be dates;
        ``text``: values are typed from their text.
    """
    if typed_values or format_id in TYPED_FORMATS:
        return "typed"
    return "json" if format_id in JSON_LIKE_FORMATS else "text"


def quote(name: str) -> str:
    """A DuckDB identifier."""
    return '"' + name.replace('"', '""') + '"'


def literal(text: str) -> str:
    """A DuckDB string literal."""
    return "'" + text.replace("'", "''") + "'"


def value_sql(column: str) -> str:
    """The value of a text column for typing: trimmed, NULL for placeholders."""
    tokens = ", ".join(literal(token) for token in NULL_TOKENS)
    return f"CASE WHEN lower(trim({column})) IN ({tokens}) THEN NULL ELSE trim({column}) END"


def text_condition(value: str, kind: str, *, day_first_dates: bool = True) -> str:
    """SQL condition that the text ``value`` (from :func:`value_sql`) is a ``kind`` value.

    Args:
        value: SQL expression of the trimmed text value.
        kind: One of ``TEXT_TYPES``.
        day_first_dates: Also accept the ``DATE_FORMATS`` dates (``TRY_CAST`` reads ISO only).
    """
    if kind == "integer":
        # TRY_CAST('1.5' AS BIGINT) rounds, so integers are matched by pattern.
        return f"regexp_matches({value}, '^[+-]?[0-9]{{1,18}}$')"
    if kind == "number":
        return f"TRY_CAST({value} AS DOUBLE) IS NOT NULL"
    if kind == "boolean":
        return f"lower({value}) IN ('true', 'false')"
    if kind == "date":
        iso = (
            f"TRY_CAST({value} AS DATE) IS NOT NULL AND NOT regexp_matches({value}, '[0-9]:[0-9]')"
        )
        if not day_first_dates:
            return iso
        formats = ", ".join(literal(fmt) for fmt in DATE_FORMATS)
        return f"(({iso}) OR try_strptime({value}, [{formats}]) IS NOT NULL)"
    if kind == "datetime":
        return f"TRY_CAST({value} AS TIMESTAMP) IS NOT NULL"
    raise ValueError(f"Not a text type: {kind}")


def _count_sql(value: str, weight: str | None, *, day_first_dates: bool) -> list[str]:
    """Aggregates: non-empty values, values of each text type, values with a leading zero."""

    def count(condition: str) -> str:
        if weight is None:
            return f"count_if({condition})"
        return f"coalesce(sum({weight}) FILTER (WHERE {condition}), 0)"

    conditions = [f"{value} IS NOT NULL"]
    conditions += [
        text_condition(value, kind, day_first_dates=day_first_dates) for kind in TEXT_TYPES
    ]
    conditions.append(f"regexp_matches({value}, '^[+-]?0[0-9]+$')")
    return [count(condition) for condition in conditions]


def _decide(counts: tuple[Any, ...], min_share: float) -> tuple[str, bool]:
    """The type for the aggregates of :func:`_count_sql`, and whether it is a digit code."""
    present, *typed, codes = (int(count or 0) for count in counts)
    if not present:
        return "null", False
    if codes:
        # Leading zeros are kept: identifiers such as postal codes or INN, not numbers.
        return "string", typed[0] == present
    for kind, converted in zip(TEXT_TYPES, typed, strict=True):
        if converted >= present * min_share:
            return kind, False
    return "string", False


def infer_text_types(
    conn: Any,
    relation: str,
    columns: list[str],
    *,
    min_share: float = MIN_TYPED_SHARE,
    day_first_dates: bool = True,
    codes: set[str] | None = None,
) -> dict[str, str]:
    """Types of the text ``columns`` of ``relation`` from a sample of its records.

    Args:
        conn: DuckDB connection.
        relation: Table expression (table function, subquery or table name).
        columns: Text (VARCHAR) columns to type.
        min_share: Share of non-empty values that must convert (1.0: all).
        day_first_dates: Accept ``DATE_FORMATS`` dates as well as ISO dates.
        codes: Filled with the columns of digit strings with leading zeros (``007``).

    Returns:
        Column -> normalized type.
    """
    if not columns:
        return {}
    parts: list[str] = []
    for name in columns:
        parts += _count_sql(value_sql(quote(name)), None, day_first_dates=day_first_dates)
    from .duckdb_config import one_thread

    sample = f"(SELECT * FROM {relation} LIMIT {SAMPLE_ROWS})"
    with one_thread(conn):
        row = conn.execute(f"SELECT {', '.join(parts)} FROM {sample}").fetchall()[0]
    width = len(TEXT_TYPES) + 2
    types = {}
    for index, name in enumerate(columns):
        kind, code = _decide(row[index * width : (index + 1) * width], min_share)
        types[name] = kind
        if code and codes is not None:
            codes.add(name)
    return types


def infer_value_types(
    values: dict[str, dict[Any, int]],
    *,
    min_share: float = MIN_TYPED_SHARE,
    codes: set[str] | None = None,
) -> dict[str, str]:
    """Types of fields from their distinct values and counts, with the text rules.

    For records undatum reads itself (formats DuckDB cannot read): values are typed as text.

    Args:
        values: Field -> {value: number of records}.
        min_share: Share of non-empty values that must convert.
        codes: Filled with the fields of digit strings with leading zeros.

    Returns:
        Field -> normalized type.
    """
    import duckdb
    import pyarrow as pa

    conn = duckdb.connect()
    try:
        types = {}
        for field, counts in values.items():
            items = [(str(value), int(n)) for value, n in counts.items() if value is not None]
            table = pa.table(
                {
                    "v": pa.array([item[0] for item in items], type=pa.string()),
                    "w": pa.array([item[1] for item in items], type=pa.int64()),
                }
            )
            conn.register("__values", table)
            parts = _count_sql(value_sql("v"), "w", day_first_dates=True)
            row = conn.execute(f"SELECT {', '.join(parts)} FROM __values").fetchall()[0]
            conn.unregister("__values")
            kind, code = _decide(row, min_share)
            types[field] = kind
            if code and codes is not None:
                codes.add(field)
        return types
    finally:
        conn.close()


# Values of the BSON and MessagePack readers, by class name: their modules are not imported here.
_KINDS_BY_NAME = {"Decimal128": "number", "Timestamp": "datetime"}


def value_kind(value: Any) -> str:
    """The normalized type of a Python value of a typed input (``null`` for ``None``)."""
    if value is None:
        return "null"
    if isinstance(value, str):
        return "string"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer" if -(2**63) <= value < 2**64 else "number"
    if isinstance(value, (float, decimal.Decimal)):
        return "number"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (list, tuple)):
        # pyarrow gives a map as a list of pairs
        return "object" if value and isinstance(value[0], tuple) else "array"
    if isinstance(value, datetime.datetime):  # a subclass of date
        return "datetime"
    if isinstance(value, datetime.date):
        return "date"
    if isinstance(value, datetime.time):
        return "time"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "binary"
    return _KINDS_BY_NAME.get(type(value).__name__, "string")


def merge_kinds(kinds: set[str]) -> str:
    """The type of a field from the :func:`value_kind` of its values.

    A field of several types is an ``object`` (raw JSON), as in DuckDB.
    """
    present = kinds - {"null"}
    if len(present) <= 1:
        return next(iter(present), "null")
    return "number" if present == {"integer", "number"} else "object"


def parquet_types(schema: Any) -> dict[str, str]:
    """Types of the fields of a Parquet file, as DuckDB types them.

    Args:
        schema: ``pyarrow.Schema`` of the file.

    Returns:
        Field path -> normalized type in column order; the members of a struct, or of the
        structs in a list, follow it as dotted paths.
    """
    import pyarrow as pa

    types: dict[str, str] = {}

    def add(field: Any, prefix: str) -> None:
        path = f"{prefix}{field.name}"
        kind = _stored_type(field.type)
        types[path] = _arrow_kind(kind)
        if types[path] == "array":
            kind = _stored_type(kind.value_type)
        if pa.types.is_struct(kind):
            for member in kind:
                add(member, f"{path}.")

    for field in schema:
        add(field, "")
    return types


def _stored_type(kind: Any) -> Any:
    """The Arrow type of the values of a dictionary or extension type."""
    import pyarrow as pa

    while True:
        if isinstance(kind, pa.BaseExtensionType):
            if kind.extension_name == "arrow.uuid":  # text in DuckDB and Python
                return pa.string()
            kind = kind.storage_type
        elif pa.types.is_dictionary(kind):
            kind = kind.value_type
        else:
            return kind


def _arrow_kind(kind: Any) -> str:
    """The normalized type of an Arrow type read from a Parquet file."""
    from pyarrow import types

    if types.is_null(kind):
        return "null"
    # Parquet has no type for durations: they are integers, which only Arrow reads differently
    if types.is_integer(kind) or types.is_duration(kind):
        return "integer"
    if types.is_floating(kind) or types.is_decimal(kind):
        return "number"
    if types.is_boolean(kind):
        return "boolean"
    if types.is_date(kind):
        return "date"
    if types.is_timestamp(kind):
        return "datetime"
    if types.is_time(kind):
        return "time"
    if types.is_struct(kind) or types.is_map(kind):
        return "object"
    if types.is_list(kind) or types.is_large_list(kind) or types.is_fixed_size_list(kind):
        return "array"
    if types.is_binary(kind) or types.is_large_binary(kind) or types.is_fixed_size_binary(kind):
        return "binary"
    return "string"


# Distinct strings of a field that are checked for dates before all of them are.
_DATE_PROBE = 1_000


def infer_json_types(
    values: dict[str, dict[Any, int]], kinds: dict[str, set[str]]
) -> dict[str, str]:
    """Types of fields of JSON records undatum reads itself, as DuckDB types them.

    Also for other formats whose values have types, but no type for dates. A field keeps the
    type of its values (:func:`merge_kinds`): numbers in strings (``"12"``) stay strings.
    Strings are dates when DuckDB's JSON reader takes all of them for dates.

    Args:
        values: Field -> {value: number of records}.
        kinds: Field -> :func:`value_kind` of its values.

    Returns:
        Field -> normalized type.
    """
    import duckdb

    types = {}
    with duckdb.connect() as conn, tempfile.TemporaryDirectory(prefix="undatum-") as folder:
        path = os.path.join(folder, "values.jsonl")
        for field, found in kinds.items():
            kind = merge_kinds(found)
            if kind == "string":
                texts = [str(value) for value in values[field] if value is not None]
                kind = _json_text_type(conn, path, texts[:_DATE_PROBE])
                if kind != "string" and len(texts) > _DATE_PROBE:
                    kind = _json_text_type(conn, path, texts)
            types[field] = kind
    return types


def infer_date_types(conn: Any, relation: str, columns: Iterable[str]) -> dict[str, str]:
    """Types of string columns of a format without a type for dates, as in DuckDB's JSON reader.

    Like :func:`infer_json_types`, for records that are in DuckDB already.

    Args:
        conn: DuckDB connection.
        relation: Table expression.
        columns: VARCHAR columns whose values are strings in the input.

    Returns:
        Column -> ``date``, ``datetime`` or ``time`` when all its values are, else ``string``.
    """
    types = {}
    with tempfile.TemporaryDirectory(prefix="undatum-") as folder:
        path = os.path.join(folder, "values.jsonl")
        for name in columns:
            values = f"{quote(name)} AS v FROM {relation} WHERE {quote(name)} IS NOT NULL"
            kind = _json_query_type(conn, path, f"SELECT {values} LIMIT {_DATE_PROBE}")
            if kind != "string":
                kind = _json_query_type(conn, path, f"SELECT DISTINCT {values}")
            types[name] = kind
    return types


def _json_text_type(conn: Any, path: str, texts: list[str]) -> str:
    """The type DuckDB's JSON reader gives a field with these strings; ``path`` is overwritten."""
    import pyarrow as pa

    try:
        conn.register("__texts", pa.table({"v": pa.array(texts, type=pa.string())}))
    except (pa.ArrowException, UnicodeError):  # not text DuckDB can hold
        return "string"
    kind = _json_query_type(conn, path, "SELECT v FROM __texts")
    conn.unregister("__texts")
    return kind


def _json_query_type(conn: Any, path: str, query: str) -> str:
    """The type DuckDB's JSON reader gives the strings ``v`` of ``query``, written to ``path``."""
    import duckdb

    try:
        conn.execute(f"COPY ({query}) TO {literal(path)} (FORMAT json)")
        row = conn.execute(
            f"DESCRIBE SELECT v FROM read_json({literal(path)}, "
            "format='newline_delimited', sample_size=-1)"
        ).fetchall()[0]
    except duckdb.Error:  # not text DuckDB can hold
        return "string"
    return normalize_type(str(row[1]))


def column_types(
    conn: Any,
    relation: str,
    *,
    text_values: bool,
    codes: set[str] | None = None,
    raw_json: dict[str, str] | None = None,
) -> dict[str, str]:
    """Normalized types of the fields of ``relation``, struct members as dotted paths.

    Args:
        conn: DuckDB connection.
        relation: Table expression.
        text_values: The text columns hold values read as text (CSV), which are typed with
            :func:`infer_text_types`; otherwise text columns are strings.
        codes: Filled with the columns of digit strings with leading zeros.
        raw_json: Filled with the DuckDB types of the fields that hold ``MAP`` or ``JSON``
            values, whose members are not listed.

    Returns:
        Field path -> normalized type, in column order.
    """
    types: dict[str, str] = {}
    text: list[str] = []

    def describe(parents: list[str]) -> None:
        select = ".".join(quote(part) for part in parents) + ".*" if parents else "*"
        for row in conn.execute(f"DESCRIBE SELECT {select} FROM {relation}").fetchall():
            name, kind = str(row[0]), str(row[1]).upper()
            path = ".".join([*parents, name])
            if kind == "VARCHAR" and text_values and not parents:
                text.append(name)
                types[path] = "string"  # replaced by the inferred type below
            else:
                types[path] = normalize_type(kind)
                if raw_json is not None and kind.startswith(("MAP", "JSON")):
                    raw_json[path] = kind
            if kind.startswith("STRUCT"):
                describe([*parents, name])

    describe([])
    types.update(infer_text_types(conn, relation, text, codes=codes))
    return types


def apply_text_types(conn: Any, relation: str, columns: list[list[Any]]) -> None:
    """Replace the DuckDB types of ``columns`` (``[name, type, ...]``) with the shared rules.

    For CSV, whose types the DuckDB sniffer guesses from its own sample; ``relation`` reads the
    file as text (``RowSource.duckdb_from()``).
    """
    types = column_types(conn, relation, text_values=True)
    for column in columns:
        kind = types.get(str(column[0]))
        if kind in DUCKDB_TYPES:
            column[1] = DUCKDB_TYPES[kind]
