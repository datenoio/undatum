"""Run an operation on a source with the best engine and write the result."""

from __future__ import annotations

import itertools
import logging
from collections.abc import Iterable, Iterator, Sequence
from typing import Any

from ..common.engine_selector import validate_engine
from ..common.json_columns import Shape, output_shape
from ..common.late_fields import Columns
from ..io import RowSource, open_sink, require_fields, sink_format
from ..io.fields import unknown_fields_error
from .base import REGISTRY, Operation

logger = logging.getLogger(__name__)

BATCH_ROWS = 10_000


def get_operation(name: str) -> Operation[Any]:
    """Return the registered operation called ``name``."""
    from . import expr, query, rows, structure  # noqa: F401 - registers the built-in operations

    try:
        return REGISTRY[name]
    except KeyError:
        raise KeyError(
            f"Unknown operation '{name}'. Known: {', '.join(sorted(REGISTRY))}"
        ) from None


def check_fields(
    steps: Sequence[tuple[Operation[Any], Any]],
    source: Any,
    then: Iterable[str] = (),
    *,
    paths: bool = False,
) -> None:
    """Stop when a step names a field that its input does not have.

    Fields that earlier steps add are known; the steps after one whose fields only the records
    tell (``join``, ``cat``, a rename by pattern) are not checked. Iterators are not looked at:
    their records can be read only once.

    Args:
        steps: Operations with their configurations, in order.
        source: Input of the first step.
        then: Fields that are used after the steps.
        paths: Whether ``then`` may have dotted paths into nested values.

    Raises:
        ValidationError: Names the unknown fields.
    """
    if not _rereadable(source):
        return
    added: set[str] = set()
    removed: set[str] = set()

    def require(used: Iterable[str], paths: bool) -> None:
        used = list(used)
        gone = [field for field in used if field in removed]
        if gone:
            raise unknown_fields_error(gone, sorted(added), " after an earlier step renamed it")
        fields = [field for field in used if not {field, field.split(".", 1)[0]} & added]
        require_fields(source, fields, paths=paths)

    for op, cfg in steps:
        used = op.fields_used(cfg)
        require(used, op.follows_paths)
        for other in op.other_inputs(cfg):
            if _rereadable(other):
                require_fields(other, used, paths=op.follows_paths)
        new = op.fields_added(cfg)
        if new is None:
            return
        removed = (removed | {*op.fields_removed(cfg)}) - {*new}
        added = (added - removed) | {*new}
    require(then, paths)


def _rereadable(source: Any) -> bool:
    return isinstance(source, (list, tuple)) or getattr(source, "rereadable", False)


def run(
    operation: str | Operation[Any],
    cfg: Any,
    source: RowSource,
    output: str | None = None,
    *,
    engine: str | None = "auto",
    format_out: str | None = None,
    fieldnames: list[str] | None = None,
) -> int:
    """Apply ``operation`` to ``source`` and write the records to ``output`` (or stdout).

    With ``engine`` ``auto`` the operation runs as one DuckDB query when the source is
    DuckDB-readable and the operation has a SQL form; otherwise rows stream through the
    Python implementation. ``duckdb`` and ``python`` force a choice (``duckdb`` still falls
    back to Python, with a warning, when there is no SQL form or DuckDB fails).

    Args:
        operation: Operation instance or registered name.
        cfg: The operation's configuration dataclass.
        source: Input rows.
        output: Output path or URI; stdout when empty.
        engine: ``auto``, ``duckdb`` or ``python``.
        format_out: Explicit output format.
        fieldnames: Column order for flat formats (Python engine).

    Returns:
        Number of records written (``-1`` when DuckDB wrote a file and did not report it).
    """
    return run_steps(
        [(operation, cfg)],
        source,
        output,
        engine=engine,
        format_out=format_out,
        fieldnames=fieldnames,
    )


def run_steps(
    steps: Sequence[tuple[str | Operation[Any], Any]],
    source: RowSource,
    output: str | None = None,
    *,
    engine: str | None = "auto",
    format_out: str | None = None,
    fieldnames: list[str] | None = None,
) -> int:
    """Apply several operations in order (one DuckDB query when every step has a SQL form).

    Args:
        steps: ``(operation, config)`` pairs, applied first to last.
        source: Input rows.
        output: Output path or URI; stdout when empty.
        engine: ``auto``, ``duckdb`` or ``python``.
        format_out: Explicit output format.
        fieldnames: Column order for flat formats (Python engine).

    Returns:
        Number of records written (``-1`` when DuckDB wrote a file and did not report it).

    Raises:
        ValidationError: A step names a field the input does not have (:func:`check_fields`).
    """
    resolved = [(get_operation(op) if isinstance(op, str) else op, cfg) for op, cfg in steps]
    engine = validate_engine(engine)
    check_fields(resolved, source)
    if engine != "python":
        written = _run_sql(resolved, source, output, format_out, required=engine == "duckdb")
        if written is not None:
            return written
    names = " | ".join(op.name for op, _ in resolved)
    logger.debug("%s: Python engine", names)
    # The source itself (not an iterator) so two-pass operations can read it again.
    rows: Any = source
    for op, cfg in resolved:
        rows = op.apply(rows, cfg)

    def columns() -> list[str] | None:
        names: list[str] | None = list(source.fields)
        for op, cfg in resolved:
            names = op.columns(names, cfg) if names is not None else None
        return names

    return write_rows(
        iter(rows), output, format_out=format_out, fieldnames=fieldnames, columns=columns
    )


def compose_sql(
    conn: Any,
    relation: str,
    steps: list[tuple[Operation[Any], Any]],
    *,
    bounded: bool = False,
) -> str | None:
    """One DuckDB query applying ``steps`` to ``relation``, or ``None`` without a SQL form.

    With ``bounded`` a step whose SQL form holds every record is used only when
    :meth:`~undatum.ops.base.Operation.sql_fits` says so for its input (``None`` otherwise).
    """
    query = f"SELECT * FROM {relation}"
    source = relation
    for op, cfg in steps:
        described = conn.sql(f"DESCRIBE SELECT * FROM {source}").fetchall()
        schema = {row[0]: str(row[1]).upper() for row in described}
        sql = op.to_sql(source, schema, cfg)
        if sql is None:
            return None
        if bounded and op.sql_holds_all_rows and not op.sql_fits(conn, source, schema, cfg):
            logger.debug("%s: bounded-memory Python engine (--engine duckdb uses DuckDB)", op.name)
            return None
        query = sql
        source = f"({query})"
    return query


def may_fit(steps: Sequence[tuple[Operation[Any], Any]]) -> bool:
    """Whether every step that holds all records can decide by its input to run in DuckDB."""
    return all(
        not op.sql_holds_all_rows or type(op).sql_fits is not Operation.sql_fits for op, _ in steps
    )


def json_shape(
    steps: Sequence[tuple[Operation[Any], Any]], format_id: str | None
) -> tuple[Shape, int | None]:
    """``shape`` and ``rows`` of :meth:`RowSource.duckdb_relation` for ``steps``.

    Args:
        steps: Operations applied to the records.
        format_id: Format the result is written in.
    """
    rows = steps[0][0].rows_read(steps[0][1]) if steps else None
    shape = output_shape(format_id)
    if not all(op.missing_is_null(cfg) for op, cfg in steps):
        return "records", rows
    if shape == "table" and rows is not None:
        # The Python writer takes the header from the records read; DuckDB knows more fields.
        return "records", rows
    return shape, rows


def write_rows(
    rows: Iterator[Any],
    output: str | None,
    *,
    format_out: str | None = None,
    fieldnames: list[str] | None = None,
    columns: Columns | None = None,
) -> int:
    """Write ``rows`` in batches to ``output`` (or stdout); remove a partial file on error.

    The sinks convert values for JSON (``normalize_for_json``). ``columns`` are the columns of
    CSV files without ``fieldnames`` (see :meth:`~undatum.ops.base.Operation.columns`).
    """
    sink = open_sink(output, format_out=format_out, fieldnames=fieldnames, columns=columns)
    count = 0
    try:
        while True:
            batch = list(itertools.islice(rows, BATCH_ROWS))
            if not batch:
                break
            sink.write_batch(batch)
            count += len(batch)
        sink.close()  # may still write: late fields are joined here
    except BaseException:
        sink.abort()
        raise
    return count


def _run_sql(
    steps: list[tuple[Operation[Any], Any]],
    source: RowSource,
    output: str | None,
    format_out: str | None,
    *,
    required: bool,
) -> int | None:
    """Run ``steps`` in DuckDB; return the record count, or ``None`` to use Python."""
    names = " | ".join(op.name for op, _ in steps)
    if not source.duckdb_readable():
        if required:
            logger.info("%s: input is not DuckDB-readable; using the Python engine", names)
        return None
    if any(type(op).to_sql is Operation.to_sql for op, _ in steps):
        if required:
            logger.info("%s has no DuckDB form; using the Python engine", names)
        return None
    holds_all_rows = any(op.sql_holds_all_rows for op, _ in steps)
    if holds_all_rows and not required and not may_fit(steps):
        logger.debug("%s: bounded-memory Python engine (--engine duckdb uses DuckDB)", names)
        return None
    try:
        import duckdb

        from ..common.duckdb_config import duckdb_connection

        # Queries that hold every record (--engine duckdb, or an input sql_fits() accepts)
        # rely on the input order; row transforms are bounded (see WORKLOAD_DEFAULTS).
        conn = duckdb_connection(source.options, "ordered" if holds_all_rows else "row")
        try:
            shape, rows = json_shape(steps, sink_format(output, format_out))
            relation = source.duckdb_relation(conn, shape=shape, rows=rows)
            if relation is None:
                if required:
                    logger.info(
                        "%s: DuckDB cannot keep every value of the input; using the Python engine",
                        names,
                    )
                return None
            query = compose_sql(conn, relation, steps, bounded=not required)
            if query is None:
                if required:
                    logger.info("%s has no DuckDB form; using the Python engine", names)
                return None
            logger.debug("%s: DuckDB engine: %s", names, query)
            return write_query(conn, query, output, format_out)
        finally:
            conn.close()
    except (duckdb.Error, ValueError) as exc:
        logger.warning("DuckDB %s failed, falling back to the Python engine: %s", names, exc)
        return None


_COPY_FORMATS = ("csv", "jsonl", "parquet")


def write_query(conn: Any, query: str, output: str | None, format_out: str | None = None) -> int:
    """Write the result of a DuckDB ``query`` to ``output`` (or stdout) in batches.

    CSV, JSON Lines and Parquet files are written with ``COPY`` (returns ``-1``: count not
    reported) when DuckDB writes the same values as the Python writer (see
    :func:`~undatum.common.writer.duckdb_copy_keeps_values`), for JSON Lines the same text
    (:func:`~undatum.common.writer.json_lines_copy_query`); other outputs are fetched in
    batches and written by the Python writer.
    """
    from ..common.writer import (
        duckdb_copy_keeps_values,
        duckdb_copy_to_file,
        resolve_output_format,
    )

    if output and "://" not in output:
        fmt = resolve_output_format(output, format_out)
        native = resolve_output_format(output) if format_out else fmt
        # JSON arrays go through the Python writer: COPY puts each record on its own line,
        # iterabledata writes one line. The input format does not matter here, since both
        # writers get the values DuckDB read.
        if fmt == native and fmt in _COPY_FORMATS:
            described = conn.sql(f"DESCRIBE {query}").fetchall()
            if duckdb_copy_keeps_values((row[1] for row in described), fmt) and (
                duckdb_copy_to_file(conn, query, output)
            ):
                return -1
    import duckdb

    # execute() streams its result; relations lost fetchmany() in DuckDB 2.0.
    result = conn.execute(query)
    names = [column[0] for column in result.description]
    fetched = 0

    def rows() -> Iterator[dict[str, Any]]:
        nonlocal fetched
        while True:
            chunk = result.fetchmany(BATCH_ROWS)
            if not chunk:
                return
            fetched += len(chunk)
            for values in chunk:
                yield dict(zip(names, values, strict=False))

    try:
        return write_rows(rows(), output, format_out=format_out, fieldnames=list(names))
    except duckdb.Error as exc:
        if output or not fetched:
            raise  # nothing reached the reader: the caller falls back to Python
        from ..common.errors import UndatumError

        # Records already went to stdout; reading again with Python would repeat them.
        raise UndatumError(
            f"DuckDB could not read the input after {fetched} records: {exc}\n"
            "Run the command again with --engine python."
        ) from exc
