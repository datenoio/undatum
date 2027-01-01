"""SQL expressions evaluated by DuckDB: row filters (``--where``) and computed columns (``--add``).

Expressions see typed values. Text columns (all CSV columns, text in other formats) are given
the first type of BIGINT, DOUBLE, DATE, TIMESTAMP, BOOLEAN that at least 95% of their non-empty
sampled values convert to; values that do not convert are NULL in the expression. Codes with
leading zeros (``007``) stay text. Output keeps the original text of existing columns, so
``--where`` never changes values it does not compute. Members of JSON objects (``event.day``)
are typed as they are, and their text as DATE or TIMESTAMP by the same rule.

DuckDB-readable sources run as one query. JSON whose records DuckDB cannot reproduce (missing
keys, values of several types) is evaluated by DuckDB too, while the Python reader supplies the
records; other sources are evaluated in batches of records registered as Arrow tables, with the
same typing, so both engines agree.

Expressions may use any scalar SQL function except ``getenv`` / ``current_setting``; subqueries
and table functions are rejected (an expression cannot read other files).
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from difflib import get_close_matches
from typing import Any

from ..common.errors import UndatumError, ValidationError
from ..common.field_types import (
    DUCKDB_TYPES,
    MIN_TYPED_SHARE,
    TEXT_TYPES,
    infer_text_types,
    value_sql,
)
from .base import Operation, Streaming, quote, register

BATCH_ROWS = 10_000
RAW = "__undatum_raw"
INDEX = "__undatum_i"
DENIED_FUNCTIONS = {"getenv", "current_setting", "query", "query_table"}

_ADD = re.compile(r'^\s*("(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)\s*(.+?)\s*$', re.S)
_MISSING_COLUMN = re.compile(r'Referenced column "?([^"\s]+)"? not found')


@dataclass(frozen=True)
class WhereConfig:
    """Keep the records matching a SQL condition and add computed columns.

    Args:
        where: SQL boolean expression evaluated by DuckDB, e.g.
            ``amount > 100 AND city = 'Berlin'``.
        add: Computed columns as ``name = SQL expression``, e.g. ``total = price * qty``;
            a name that exists replaces that column in place.
    """

    where: str | None = None
    add: tuple[str, ...] = field(default=())


def parse_add(spec: str) -> tuple[str, str]:
    """``"total = price * qty"`` -> ``("total", "price * qty")``.

    Raises:
        ValidationError: If ``spec`` is not ``name = expression``.
    """
    match = _ADD.match(spec)
    if not match:
        raise ValidationError(f"--add expects 'name = expression', got {spec!r}", field="add")
    name = match.group(1)
    if name.startswith('"'):
        name = name[1:-1].replace('""', '"')
    return name, match.group(2)


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def check_expression(conn: Any, expression: str, option: str) -> None:
    """Reject anything but one scalar expression (no subqueries, table functions, getenv).

    Raises:
        ValidationError: If the expression does not parse or is not allowed.
    """
    raw = conn.execute("SELECT json_serialize_sql(?)", [f"SELECT {expression}"]).fetchall()[0][0]
    tree = json.loads(raw)
    if tree.get("error") or len(tree.get("statements") or []) != 1:
        message = tree.get("error_message") or "not a single expression"
        raise ValidationError(
            f"Invalid {option} expression {expression!r}: {message}", field=option
        )
    problems: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("class") == "SUBQUERY" or node.get("type") == "SUBQUERY":
                problems.add("subqueries")
            name = str(node.get("function_name") or "").lower()
            if name in DENIED_FUNCTIONS or name.startswith("read_"):
                problems.add(f"{name}()")
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(tree["statements"][0].get("node", {}).get("select_list"))
    if problems:
        raise ValidationError(
            f"{option} expression {expression!r} may not use {', '.join(sorted(problems))}",
            field=option,
        )


def infer_types(
    conn: Any, relation: str, schema: dict[str, str], min_share: float = MIN_TYPED_SHARE
) -> dict[str, str]:
    """DuckDB types for text columns, by the shared rules (:mod:`undatum.common.field_types`).

    Only types ``TRY_CAST`` reads are used (ISO dates), since expressions cast to them.

    Args:
        conn: DuckDB connection.
        relation: Relation (table function or subquery) with the columns.
        schema: Column -> DuckDB type; only ``VARCHAR`` columns are inferred.
        min_share: Share of non-empty sampled values that must convert (1.0: all).
    """
    text = [name for name, kind in schema.items() if kind in ("VARCHAR", "JSON")]
    types = {name: "VARCHAR" if kind == "JSON" else kind for name, kind in schema.items()}
    mixed = [name for name in text if schema[name] == "JSON"]
    if mixed:
        plain = ", ".join(f"{_plain_sql(name)} AS {quote(name)}" for name in mixed)
        relation = f"(SELECT * REPLACE ({plain}) FROM {relation})"
    inferred = infer_text_types(conn, relation, text, min_share=min_share, day_first_dates=False)
    for name, kind in inferred.items():
        if kind in TEXT_TYPES:
            types[name] = DUCKDB_TYPES[kind]
    for name, kind in schema.items():
        # Only in JSON, whose dates have no type of their own; Parquet members keep theirs.
        if kind.startswith("STRUCT") and "read_json(" in relation:
            types[name] = _member_types(conn, relation, name, min_share) or kind
    return types


def _member_types(conn: Any, relation: str, column: str, min_share: float) -> str | None:
    """The type of an object column with its date-like texts as DATE or TIMESTAMP, or ``None``."""
    paths: list[tuple[str, ...]] = []

    def find(kind: Any, path: tuple[str, ...]) -> None:
        if kind.id == "struct":
            for name, child in kind.children:
                find(child, (*path, name))
        elif str(kind) == "VARCHAR":
            paths.append(path)

    kind = conn.sql(f"SELECT {quote(column)} FROM {relation}").types[0]
    find(kind, (column,))
    if not paths:
        return None
    names = {path: f"m{i}" for i, path in enumerate(paths)}
    members = ", ".join(f"{'.'.join(map(quote, path))} AS {name}" for path, name in names.items())
    # The alias keeps "a.b" a member of column a, whatever the relation is called.
    texts = f"(SELECT {members} FROM (SELECT {quote(column)} FROM {relation}) AS __undatum_t)"
    inferred = infer_text_types(
        conn, texts, list(names.values()), min_share=min_share, day_first_dates=False
    )
    dates = {
        path: DUCKDB_TYPES[inferred[name]]
        for path, name in names.items()
        if inferred.get(name) in ("date", "datetime")
    }
    if not dates:
        return None

    def build(kind: Any, path: tuple[str, ...]) -> str:
        if kind.id == "struct":
            members = (
                f"{quote(name)} {build(child, (*path, name))}" for name, child in kind.children
            )
            return f"STRUCT({', '.join(members)})"
        return dates.get(path, str(kind))

    return build(kind, (column,))


def _plain_sql(name: str) -> str:
    """The text of a JSON value: strings without quotes, as :func:`_text` gives it."""
    return f"json_extract_string({quote(name)}, '$')"


def _value_sql(name: str, kind: str) -> str:
    """The value of column ``name`` for typing: text is trimmed, placeholders are NULL."""
    if kind == "JSON":
        return value_sql(_plain_sql(name))
    return value_sql(quote(name)) if kind == "VARCHAR" else quote(name)


def build_query(
    relation: str,
    schema: dict[str, str],
    types: dict[str, str],
    cfg: WhereConfig,
    *,
    index_only: bool = False,
    ordered: bool = False,
) -> str:
    """The DuckDB query of ``cfg`` over ``relation``.

    With ``index_only`` the query returns the ``__undatum_i`` column of ``relation`` and the
    computed columns (the Python engine merges them into the original records), sorted unless
    ``relation`` is ``ordered`` by it.
    """
    retyped = [name for name in schema if types[name] != schema[name]]
    raw_key = {name: f"c{i}" for i, name in enumerate(retyped)}
    inner_columns = [INDEX] if index_only else []
    for name, kind in schema.items():
        if name in raw_key:
            value = _value_sql(name, kind)
            inner_columns.append(f"TRY_CAST({value} AS {types[name]}) AS {quote(name)}")
        else:
            inner_columns.append(quote(name))
    if raw_key and not index_only:
        struct = ", ".join(f"{_literal(key)}: {quote(name)}" for name, key in raw_key.items())
        inner_columns.append(f"{{{struct}}} AS {RAW}")
    inner = f"SELECT {', '.join(inner_columns)} FROM {relation}"

    added = dict(parse_add(spec) for spec in cfg.add)
    if index_only:
        outputs = [INDEX] + [f"({expr}) AS {quote(name)}" for name, expr in added.items()]
    else:
        outputs = []
        for name in schema:
            if name in added:
                outputs.append(f"({added[name]}) AS {quote(name)}")
            elif name in raw_key:
                outputs.append(f"{RAW}.{raw_key[name]} AS {quote(name)}")
            else:
                outputs.append(quote(name))
        outputs += [
            f"({expr}) AS {quote(name)}" for name, expr in added.items() if name not in schema
        ]
    query = f"SELECT {', '.join(outputs)} FROM ({inner}) AS __undatum_typed"
    if cfg.where:
        query += f" WHERE ({cfg.where})"
    if index_only and not ordered:
        query += f" ORDER BY {INDEX}"
    return query


def validate(conn: Any, types: dict[str, str], cfg: WhereConfig) -> None:
    """Check the expressions against the columns (unknown names, type errors) up front.

    Raises:
        ValidationError: With the closest column names as suggestions.
    """
    import duckdb

    for spec in cfg.add:
        check_expression(conn, parse_add(spec)[1], "--add")
    if cfg.where:
        check_expression(conn, cfg.where, "--where")
    columns = ", ".join(f"NULL::{kind} AS {quote(name)}" for name, kind in types.items())
    empty = f"(SELECT {columns or 'NULL AS __undatum_none'} LIMIT 0)"
    try:
        conn.sql(build_query(empty, types, types, cfg)).fetchall()
    except duckdb.Error as exc:
        message = str(exc).splitlines()[0]
        missing = _MISSING_COLUMN.search(str(exc))
        suggestions = get_close_matches(missing.group(1), list(types), n=3) if missing else None
        text_columns = [name for name, kind in types.items() if kind == "VARCHAR"]
        if "VARCHAR" in message and text_columns:
            message += (
                f". Text columns (not every value is a number or date): {', '.join(text_columns)};"
                " cast them, e.g. TRY_CAST(column AS DOUBLE)"
            )
        raise ValidationError(
            f"Invalid expression: {message}",
            field="where" if cfg.where else "add",
            suggestions=suggestions or None,
        ) from exc


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _json_matches(rows: Any, cfg: WhereConfig) -> Iterator[dict[str, Any]] | None:
    """The result for a JSON file: DuckDB finds the records, the Python reader supplies them.

    DuckDB sees every field and nested value of the file with one type; the records keep their
    own fields and values. ``None`` when ``rows`` is no JSON file, or DuckDB does not see the
    records the Python reader does (a ``.json`` file that holds one object).
    """
    from ..common.duckdb_config import duckdb_connection
    from ..io import RowSource

    if not isinstance(rows, RowSource) or rows.format_id not in ("json", "jsonl"):
        return None
    if not rows.duckdb_readable():
        return None
    conn = duckdb_connection(rows.options, "row")
    try:
        conn.execute("SET threads = 1")  # results come in input order
        relation = rows.duckdb_relation(conn, shape="typed")
        if relation is None:
            conn.close()
            return None
        described = conn.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()
        schema = {str(row[0]): str(row[1]) for row in described}
        rows.fields.update(dict.fromkeys(schema))  # reading stops at the last match
        types = infer_types(conn, relation, schema)
        validate(conn, types, cfg)
        numbered = f"(SELECT *, row_number() OVER () - 1 AS {INDEX} FROM {relation})"
        query = build_query(numbered, schema, types, cfg, index_only=True, ordered=True)
        result = conn.execute(query)
    except BaseException:
        conn.close()
        raise
    return _merge(conn, result, rows)


def _merge(conn: Any, result: Any, rows: Iterable[Any]) -> Iterator[dict[str, Any]]:
    """The records of ``rows`` at the positions in ``result``, with its computed columns."""
    names = [column[0] for column in result.description][1:]
    records = enumerate(rows)
    try:
        while batch := result.fetchmany(BATCH_ROWS):
            for index, *values in batch:
                record = next((dict(row) for i, row in records if i == index), None)
                if record is None:
                    raise UndatumError(
                        "The input changed while it was read. Run the command again."
                    )
                record.update(zip(names, values, strict=True))
                yield record
    finally:
        conn.close()


@register
class Where(Operation[WhereConfig]):
    """SQL row filter and computed columns (DuckDB expressions)."""

    name = "where"
    streaming = Streaming.ROW

    def fields_added(self, cfg: WhereConfig) -> tuple[str, ...]:
        return tuple(parse_add(spec)[0] for spec in cfg.add)

    def columns(self, names: list[str], cfg: WhereConfig) -> list[str]:
        return list(dict.fromkeys([*names, *(parse_add(spec)[0] for spec in cfg.add)]))

    def apply(self, rows: Iterable[Any], cfg: WhereConfig) -> Iterator[Any]:
        import pyarrow as pa

        from ..common.duckdb_config import duckdb_connection

        matches = _json_matches(rows, cfg)
        if matches is not None:
            yield from matches
            return
        conn = duckdb_connection(workload="row")
        try:
            columns: list[str] = []
            types: dict[str, str] | None = None
            iterator = iter(rows)
            while True:
                batch = list(itertools.islice(iterator, BATCH_ROWS))
                if not batch:
                    return
                records = [row for row in batch if isinstance(row, dict)]
                for row in records:
                    for key in row:
                        if key not in columns:
                            columns.append(key)
                arrays: dict[str, list[Any]] = {INDEX: list(range(len(records)))}
                arrays.update(
                    {
                        f"c{i}": [_text(r.get(name)) for r in records]
                        for i, name in enumerate(columns)
                    }
                )
                table = pa.table(
                    {
                        k: pa.array(v, type=pa.string()) if k != INDEX else v
                        for k, v in arrays.items()
                    }
                )
                conn.register("__undatum_batch", table)
                renamed = ", ".join(
                    [INDEX] + [f"c{i} AS {quote(n)}" for i, n in enumerate(columns)]
                )
                relation = f"(SELECT {renamed} FROM __undatum_batch)"
                schema = dict.fromkeys(columns, "VARCHAR")
                if types is None:
                    types = infer_types(conn, relation, schema)
                    validate(conn, types, cfg)
                current = {name: types.get(name, "VARCHAR") for name in columns}
                result = conn.sql(build_query(relation, schema, current, cfg, index_only=True))
                names = result.columns[1:]
                for index, *values in result.fetchall():
                    record = dict(records[index])
                    record.update(zip(names, values, strict=True))
                    yield record
                conn.unregister("__undatum_batch")
        finally:
            conn.close()

    def to_sql(self, source: str, schema: dict[str, str], cfg: WhereConfig) -> str | None:
        from ..common.duckdb_config import duckdb_connection

        conn = duckdb_connection(workload="row")
        try:
            types = infer_types(conn, source, schema)
            validate(conn, types, cfg)
        finally:
            conn.close()
        return build_query(source, schema, types, cfg)


def where_steps(options: dict[str, Any] | None) -> list[tuple[str, Any]]:
    """The ``where`` step for command ``options`` (``where`` / ``add``), or ``[]``."""
    options = options or {}
    where = options.get("where") or None
    add = tuple(options.get("add") or ())
    if not where and not add:
        return []
    return [("where", WhereConfig(where=where, add=add))]
