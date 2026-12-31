"""Column types with which DuckDB reads JSON and JSON Lines as the Python reader does.

``read_json_auto`` types columns from the first 20,480 records and from the look of the values.
Later values that do not fit are lost without an error (a column that was null so far stays
null, ``2.5`` becomes ``2`` in a column of whole numbers), date-like strings become dates
(``"31-12-2020"`` is written back as ``"2020-12-31"``), and missing keys become null.

:func:`json_relation` scans the whole file once, with every value read as raw JSON, and names
the types that keep every value. :func:`json_typed_expr` keeps DuckDB's own types, dates
included, for profiles, and only makes sure that no value is lost.
"""

from __future__ import annotations

import functools
import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

logger = logging.getLogger(__name__)

# Records DuckDB samples to detect the columns of a JSON file (its default sample_size).
SAMPLE_ROWS = 20_480
# DuckDB reads records in vectors of this size, so a LIMIT reads up to the next multiple.
_VECTOR_ROWS = 2048

#: What the records are used for, which decides the differences that do not matter:
#: ``records`` (none: formats that keep each record's own fields and values), ``table`` (a
#: missing key is an empty cell, as null is) or ``typed`` (one type per column: also whole
#: numbers among decimals are doubles, and mixed values are JSON text).
Shape = Literal["records", "table", "typed"]

_RECORD_FORMATS = frozenset(
    "json jsonl ndjson json5 geojson yaml xml bson msgpack cbor ubjson smile ion pickle".split()
)
_TABLE_FORMATS = frozenset("csv tsv tab psv ssv xlsx xls ods".split())

# Kinds of JSON values, combined with bit_or().
_STRING, _OBJECT, _ARRAY, _BOOLEAN, _FLOAT, _INTEGER, _OTHER = (1 << bit for bit in range(7))
_NUMBER = _FLOAT | _INTEGER | _OTHER
_SCALAR_TYPES = {
    0: "VARCHAR",  # no values
    _STRING: "VARCHAR",
    _BOOLEAN: "BOOLEAN",
    _FLOAT: "DOUBLE",
    _INTEGER: "BIGINT",
}
# Types of read_json_auto() that hold every value of these kinds.
_KEPT_KINDS = {
    '"NULL"': 0,
    "BOOLEAN": _BOOLEAN,
    "BIGINT": _INTEGER,
    "HUGEINT": _INTEGER,
    "UBIGINT": _INTEGER,
    "DOUBLE": _NUMBER,
    # A later string that is no date, time or UUID is an error, not a loss.
    **dict.fromkeys(("VARCHAR", "DATE", "TIME", "TIMESTAMP", "UUID"), _STRING),
    "TIMESTAMP WITH TIME ZONE": _STRING,
}
_EXACT_LEAVES = frozenset(("BOOLEAN", "BIGINT", "HUGEINT", "UBIGINT", "DOUBLE"))
# Types DuckDB gives strings from the look of the sampled ones.
_TEXT_TYPES = frozenset(("DATE", "TIME", "TIMESTAMP", "TIMESTAMP WITH TIME ZONE", "UUID"))
# DuckDB reads the records as one MAP column named "json" when they have more fields than this,
# or when a field is in less than this share of them on average (defaults of read_json_auto).
_MAP_FIELDS = 200
_MAP_SHARE = 0.1


@dataclass(frozen=True)
class _Scan:
    """What the records of a file hold: per column the kinds of its values and their count."""

    rows: int
    kinds: dict[str, int]
    values: dict[str, int]
    sampled: bool  # DuckDB finds every column in its sample


def output_shape(format_id: str | None) -> Shape:
    """The :data:`Shape` of records written as ``format_id``."""
    if format_id in _RECORD_FORMATS:
        return "records"
    return "table" if format_id in _TABLE_FORMATS else "typed"


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _raw(path: str, *, full: bool, rows: int | None) -> str:
    """The records of ``path`` with every value as JSON text.

    Unlike a reader with explicit ``columns``, this one fails on a field it does not know.
    """
    sample = ", sample_size=-1" if full else ""
    relation = (
        f"read_json_auto({_literal(path)}, maximum_depth=1, map_inference_threshold=-1{sample})"
    )
    return _first(relation, rows)


def _first(relation: str, rows: int | None) -> str:
    if rows is None:
        return relation
    limit = -(-max(rows, 0) // _VECTOR_ROWS) * _VECTOR_ROWS
    return f"(SELECT * FROM {relation} LIMIT {limit})"


def _kind_sql(column: str) -> str:
    """SQL for the kind of a JSON value, from its text (DuckDB normalizes numbers)."""
    text = f"CAST({column} AS VARCHAR)"
    not_whole = " OR ".join(f"contains({text}, '{mark}')" for mark in ".eENI")
    return (
        f"CASE WHEN {column} IS NULL THEN 0 WHEN starts_with({text}, '\"') THEN {_STRING} "
        f"WHEN starts_with({text}, '{{') THEN {_OBJECT} WHEN starts_with({text}, '[') "
        f"THEN {_ARRAY} WHEN {text} IN ('true', 'false') THEN {_BOOLEAN} "
        # NaN, Infinity and numbers beyond a double: Python's JSON decoders disagree on them
        f"WHEN {not_whole} "
        f"THEN CASE WHEN regexp_matches({text}, '[nN]|[eE][+]?[0-9]{{3}}') THEN {_OTHER} "
        f"ELSE {_FLOAT} END "
        f"WHEN length({text}) < 19 OR TRY_CAST({text} AS BIGINT) IS NOT NULL THEN {_INTEGER} "
        f"ELSE {_OTHER} END"
    )


def _made_up_names(conn: Any, path: str, names: list[str], *, rows: int | None) -> bool:
    """Whether DuckDB renamed a field: of ``a`` and ``A`` it calls the second one ``A_1``."""
    lowered = {name.lower() for name in names}
    suspects = [
        name
        for name in names
        if (match := re.fullmatch(r"(.+)_\d+", name, re.S)) and match[1].lower() in lowered
    ]
    objects = _first(f"read_json_objects({_literal(path)})", rows)
    return any(
        not conn.execute(
            f"SELECT 1 FROM {objects} WHERE json_exists(json, {_literal(_pointer(name))}) LIMIT 1"
        ).fetchall()
        for name in suspects
    )


def _pointer(name: str) -> str:
    """JSON pointer of a top-level field."""
    return "/" + name.replace("~", "~0").replace("/", "~1")


def _scan(
    conn: Any,
    path: str,
    columns: list[str] | None,
    rows: int | None,
    *,
    late_fields: bool = True,
) -> _Scan | None:
    """Read the file once; ``None`` when DuckDB does not see its records as fields.

    Fields that first appear after DuckDB's sample stop the first attempt; the second one
    looks for fields in the whole file, unless ``late_fields`` is false. ``rows`` limits both
    to the first records.
    """
    import duckdb

    for full in (False, True) if rows is None and late_fields else (False,):
        relation = _raw(path, full=full, rows=rows)
        try:
            described = conn.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()
            found = [str(row[0]) for row in described]
            if found in ([], ["json"]) or "" in found or any(row[1] != "JSON" for row in described):
                return None  # not records ("json" holds whole values), or no usable names
            names = found if columns is None else list(dict.fromkeys(columns))
            if not set(names) <= set(found):
                continue
            parts = ", ".join(
                f"count({column}), bit_or({_kind_sql(column)})" for column in map(_quote, names)
            )
            total, *found_kinds = conn.execute(
                f"SELECT count(*), {parts} FROM {relation}"
            ).fetchall()[0]
            if _made_up_names(conn, path, found, rows=rows):
                return None
        except duckdb.Error as exc:
            logger.debug("%s: %s", path, str(exc).splitlines()[0])
            continue
        return _Scan(
            rows=int(total),
            kinds={n: int(k or 0) for n, k in zip(names, found_kinds[1::2], strict=True)},
            values={n: int(count) for n, count in zip(names, found_kinds[::2], strict=True)},
            sampled=not full,
        )
    return None


def _nested_type(kind: Any, *, exact: bool) -> str:
    """SQL for a nested type found by DuckDB, with its strings as text.

    With ``exact`` also values without one type (DuckDB's ``JSON``) are text; the comparison in
    :func:`_nested_types` rejects them unless there are none.
    """
    if kind.id == "struct":
        fields = (f"{_quote(name)} {_nested_type(k, exact=exact)}" for name, k in kind.children)
        return f"STRUCT({', '.join(fields)})"
    if kind.id == "list":
        return f"{_nested_type(kind.children[0][1], exact=exact)}[]"
    if kind.id == "map":
        key, value = (_nested_type(child, exact=exact) for _, child in kind.children)
        return f"MAP({key}, {value})"
    name = str(kind)
    return name if name in _EXACT_LEAVES or (name == "JSON" and not exact) else "VARCHAR"


def _nested_types(
    conn: Any, path: str, names: list[str], scan: _Scan, shape: Shape, rows: int | None
) -> dict[str, str] | None:
    """Types of the columns of objects or arrays; ``None`` when they change a value."""
    import duckdb

    exact = shape != "typed"
    selected = ", ".join(map(_quote, names))
    # A type from the sample is enough where every value is compared below.
    full = ", sample_size=-1" if not exact and scan.rows > SAMPLE_ROWS else ""
    for maps in ("", ", map_inference_threshold=-1"):
        relation = f"read_json_auto({_literal(path)}{full}{maps})"
        try:
            kinds = conn.sql(f"SELECT {selected} FROM {relation}").types
            break
        except duckdb.BinderException:  # DuckDB took the records themselves for a map
            continue
    else:
        return None
    types = {name: _nested_type(kind, exact=exact) for name, kind in zip(names, kinds, strict=True)}
    if not exact:
        return types
    # Missing keys, whole numbers among decimals and mixed values change the text.
    changed = " OR ".join(
        f"CAST({column} AS VARCHAR) IS DISTINCT FROM "
        f"CAST(to_json(TRY_CAST({column} AS {types[name]})) AS VARCHAR)"
        for name, column in ((name, _quote(name)) for name in names)
    )
    raw = _raw(path, full=not scan.sampled, rows=rows)
    if conn.execute(f"SELECT 1 FROM {raw} WHERE {changed} LIMIT 1").fetchall():
        return None
    return types


def _has_missing_keys(conn: Any, path: str, names: Iterable[str], rows: int | None) -> bool:
    pointers = ", ".join(_literal(_pointer(name)) for name in names)
    objects = _first(f"read_json_objects({_literal(path)})", rows)
    found = conn.execute(
        f"SELECT 1 FROM {objects} "
        f"WHERE list_contains(json_exists(json, [{pointers}]), false) LIMIT 1"
    ).fetchall()
    return bool(found)


def json_relation(
    conn: Any,
    path: str,
    shape: Shape = "records",
    *,
    columns: list[str] | None = None,
    rows: int | None = None,
) -> str | None:
    """A DuckDB ``FROM`` expression with the records the Python reader gives, or ``None``.

    Strings stay strings (dates, times and UUIDs keep their text). ``None`` where no column
    type gives the same values, for ``shape``: records with missing keys, whole numbers among
    decimals, values of several types in one field, integers beyond 64 bits; then the Python
    engine reads the file.

    Args:
        conn: DuckDB connection for the scan (about 0.3 s per million records on one thread).
        path: Local JSON or JSON Lines file, plain or compressed.
        shape: What the records are used for (see :data:`Shape`).
        columns: Read only these top-level fields.
        rows: Only the first ``rows`` records are used, so only they are checked.
    """
    import duckdb

    scan = _scan(conn, path, columns, rows)
    if scan is None:
        return None
    types: dict[str, str] = {}
    nested: list[str] = []
    for name, kinds in scan.kinds.items():
        if kinds in _SCALAR_TYPES:
            types[name] = _SCALAR_TYPES[kinds]
        elif kinds in (_OBJECT, _ARRAY):
            nested.append(name)
            types[name] = ""  # keeps the column order
        elif shape == "typed":
            types[name] = "DOUBLE" if not kinds & ~_NUMBER else "JSON"
        else:
            logger.debug("%s: %r has values of several types", path, name)
            return None
    try:
        gaps = [name for name, count in scan.values.items() if count < scan.rows]
        if shape == "records" and gaps and _has_missing_keys(conn, path, gaps, rows):
            logger.debug("%s: some records lack a field", path)
            return None
        if nested:
            found = _nested_types(conn, path, nested, scan, shape, rows)
            if found is None:
                logger.debug("%s: nested values have no common type", path)
                return None
            types.update(found)
    except duckdb.Error as exc:
        logger.debug("%s: %s", path, str(exc).splitlines()[0])
        return None
    spec = ", ".join(f"{_literal(name)}: {_literal(kind)}" for name, kind in types.items())
    return f"read_json({_literal(path)}, columns={{{spec}}}, records=true)"


def is_json_array(conn: Any, path: str) -> bool:
    """Whether a ``.json`` file is one array of records, which both readers read alike."""
    import duckdb

    try:
        conn.execute(f"SELECT 1 FROM read_json_objects({_literal(path)}, format='array') LIMIT 1")
        return True
    except duckdb.Error:
        return False


def json_typed_expr(
    path: str,
    rows: int | None = None,
    *,
    ignore_errors: bool = False,
    check_text: bool = False,
) -> str:
    """``read_json_auto`` for ``path`` with types that lose no value.

    The types are DuckDB's own (dates in strings, doubles for mixed numbers). They come from its
    sample when the rest of the file fits them, and from the whole file otherwise.

    Args:
        path: Local JSON or JSON Lines file, plain or compressed.
        rows: The query reads at most this many records (0: it only counts them).
        ignore_errors: Skip lines that are not JSON instead of failing.
        check_text: Also check that a column typed as dates, times or UUIDs holds nothing else.
            For queries that report types without reading every record; the others stop with an
            error at such a value.
    """
    options = ", ignore_errors=true" if ignore_errors else ""
    if rows is None or rows > SAMPLE_ROWS:
        try:
            stat = os.stat(path)
        except OSError:
            pass
        else:
            options += _detection(path, stat.st_size, stat.st_mtime_ns, ignore_errors, check_text)
    return f"read_json_auto({_literal(path)}{options})"


@functools.lru_cache(maxsize=32)
def _detection(path: str, size: int, mtime_ns: int, ignore_errors: bool, check_text: bool) -> str:
    """Options with which ``read_json_auto`` finds types that hold every value of the file.

    Empty when the types it takes from its sample do.
    """
    import duckdb

    from .duckdb_config import duckdb_connection

    source = _literal(path) + (", ignore_errors=true" if ignore_errors else "")
    whole = ", sample_size=-1"
    conn = duckdb_connection(workload="row")

    def types(options: str = "") -> dict[str, str]:
        described = conn.execute(f"DESCRIBE SELECT * FROM read_json_auto({source}{options})")
        return {str(row[0]): str(row[1]) for row in described.fetchall()}

    try:
        first = f"(SELECT 1 FROM read_json_objects({source}) LIMIT {SAMPLE_ROWS + 1})"
        if conn.execute(f"SELECT count(*) FROM {first}").fetchall()[0][0] <= SAMPLE_ROWS:
            return ""
        sampled = types()
        # Fails on fields the sample lacks and, also with ignore_errors, on lines that are not JSON
        scan = _scan(conn, path, None, None, late_fields=False)
        if scan is not None and _sample_is_enough(conn, path, sampled, scan, check_text):
            return ""
        fields = 0 if scan is None else len(scan.kinds)
        if (
            scan is None
            or fields > _MAP_FIELDS
            or sum(scan.values.values()) < _MAP_SHARE * fields * scan.rows
        ) and list(sampled) != ["json"]:
            if list(types(whole)) == ["json"]:  # the records themselves became a map
                whole += ", map_inference_threshold=-1"
        return whole
    except duckdb.Error:
        return ""  # unreadable either way: the query reports it
    finally:
        conn.close()


def _sample_is_enough(
    conn: Any, path: str, types: dict[str, str], scan: _Scan, check_text: bool
) -> bool:
    """Whether the types DuckDB takes from its sample hold every value of the file."""
    import duckdb

    # Nested types are not compared: their sample may lack keys or number types.
    if not all(
        types.get(name) == "JSON" or not kinds & ~_KEPT_KINDS.get(types.get(name, ""), 0)
        for name, kinds in scan.kinds.items()
    ):
        return False
    text = [_quote(name) for name, kind in types.items() if kind in _TEXT_TYPES]
    if check_text and text:
        counts = ", ".join(f"count({column})" for column in text)
        try:
            conn.execute(f"SELECT {counts} FROM read_json_auto({_literal(path)})").fetchall()
        except duckdb.Error:  # a value that is no date, time or UUID
            return False
    return True
