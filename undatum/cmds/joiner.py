"""Join command module - relational joins between two files."""

import logging

from ..common.command_utils import (
    ITERABLE_OPTIONS_KEYS,  # noqa: F401
    duckdb_read_expr,
    force_iterable_if_table,
    get_side_iterable_options,
    iter_command_rows,
)
from ..common.duckdb_config import create_duckdb_connection, get_duckdb_config_from_options
from ..common.engine_selector import detect_engine
from ..common.errors import (
    FileNotFoundError,
    PermissionError,
    ValidationError,
    find_similar_files,
)
from ..common.field_types import quote
from ..common.path_utils import validate_file_path
from ..common.progress import wrap_iterable
from ..common.s3_iterable import open_path as open_iterable
from ..io import open_source, require_fields, side_options
from ..ops import write_query, write_rows
from ..utils import field_values, get_option

logger = logging.getLogger(__name__)


def _get_key_value(item, key_fields):
    """Get key value for joining."""
    if not key_fields:
        # Use first field if no key specified
        if isinstance(item, dict) and item:
            return list(item.values())[0]
        return None
    if isinstance(item, dict):
        values = []
        for field in key_fields:
            found = field_values(item, field)
            values.append(found[0] if found else None)
        if len(values) == 1:
            return values[0]
        return tuple(values)
    return None


def _join_fields(left, right, key_fields):
    """Fields of a join: left fields, new right fields, ``<field>_2`` for overlaps."""
    keys = set(key_fields or [])
    return (
        list(left)
        + [f for f in right if f not in left]
        + [f"{f}_2" for f in right if f in left and f not in keys]
    )


def _join_fieldnames(file1, file2, key_fields, options):
    """CSV header of a join (see :func:`_join_fields`), from the first record of each file."""
    from ..io import open_source, side_options

    def first_fields(path, side):
        row = next(iter(open_source(path, side_options(options, side))), None)
        return list(row) if isinstance(row, dict) else []

    return _join_fields(first_fields(file1, 1), first_fields(file2, 2), key_fields)


def _join_query(conn, left_expr, right_expr, join_type, key_fields):
    """SQL for a join that returns the fields and values of the Python engine.

    Key fields appear once, with the right value when the left file has no match. A field of
    both files keeps the left value; a right value that differs goes to ``<field>_2``.

    Args:
        conn: DuckDB connection.
        left_expr: Table function that reads the left file.
        right_expr: Table function that reads the right file.
        join_type: ``INNER``, ``LEFT``, ``RIGHT`` or ``FULL OUTER``.
        key_fields: Names of the key fields.

    Raises:
        ValueError: When a file has no such key field, or when field names of the result
            differ only by case, which DuckDB does not keep apart. The Python engine does.
    """

    def schema(expr):
        described = conn.execute(f"DESCRIBE SELECT * FROM {expr}").fetchall()
        return {str(row[0]): str(row[1]).upper() for row in described}

    left, right = schema(left_expr), schema(right_expr)
    missing = [key for key in key_fields if key not in left or key not in right]
    if missing:
        raise ValueError(f"key fields are not columns of both files: {', '.join(missing)}")
    fields = _join_fields(left, right, key_fields)
    if len({field.lower() for field in fields}) < len(fields):
        raise ValueError(f"field names are not unique in DuckDB: {', '.join(fields)}")

    matched = " AND ".join(f"t1.{quote(key)} = t2.{quote(key)}" for key in key_fields)
    right_rows = join_type in ("RIGHT", "FULL OUTER")
    columns = {field: f"t2.{quote(field)}" for field in right}
    for field, left_type in left.items():
        value, other = f"t1.{quote(field)}", f"t2.{quote(field)}"
        columns[field] = value
        if field not in right:
            continue
        # Text on one side only: DuckDB would cast the text, or fail on text that is no number.
        mixed = (left_type == "VARCHAR") != (right[field] == "VARCHAR")
        left_text, right_text = (f"CAST({side} AS VARCHAR)" for side in (value, other))
        if field not in key_fields:
            differs = f"{value} IS DISTINCT FROM {other}"
            if mixed and (left_type + right[field]).replace("VARCHAR", "").startswith(
                ("DATE", "TIME", "UUID")
            ):
                # DuckDB reads such JSON strings as dates; they are text in the Python engine.
                differs = f"{left_text} IS DISTINCT FROM {right_text}"
            elif mixed:
                differs = f"({value} IS NOT NULL OR {other} IS NOT NULL)"
            columns[f"{field}_2"] = f"CASE WHEN {matched} AND {differs} THEN {other} END"
        if right_rows:
            if mixed:
                value, other = left_text, right_text
            either = f"COALESCE({value}, {other})"
            if field not in key_fields:
                # Without a match the other side is NULL; with one, a NULL on the left stays.
                either = f"CASE WHEN {matched} THEN {value} ELSE {either} END"
            columns[field] = either
    selected = ", ".join(f"{columns[field]} AS {quote(field)}" for field in fields)
    # Table functions stay without parentheses: DuckDB 2.0.1 rejects "FROM (read_csv(...)) t1".
    return f"SELECT {selected} FROM {left_expr} t1 {join_type} JOIN {right_expr} t2 ON {matched}"


def _with_all_fields(rows, fieldnames):
    """Records with every field of the join; None where a record has no value."""
    empty = dict.fromkeys(fieldnames)
    for row in rows:
        yield {**empty, **row}


def _write_joined(rows, output, fieldnames):
    """Write joined records; formats with fixed columns get every field of the join.

    A joined record has only the fields of its files. Columns taken from the records would be
    in another order than the DuckDB engine writes, without a ``<field>_2`` that no record has,
    and SQLite or ORC output would stop at a field that first appears after the first batch.
    JSON Lines and other record formats leave out the fields a record does not have.
    """
    from ..common.stdio import format_out_override
    from ..common.writer import _is_flat_only, resolve_output_format
    from ..io.sink import stdout_format

    fixed_columns = ("parquet", "orc", "arrow")
    format_id = (
        resolve_output_format(output, format_out_override.get()) if output else stdout_format()
    )
    if format_id in fixed_columns or _is_flat_only(format_id):
        rows = _with_all_fields(rows, fieldnames)
    return write_rows(rows, output, fieldnames=fieldnames)


class Joiner:
    """Joiner command handler - relational joins."""

    def __init__(self):
        pass

    def join(self, file1, file2, options=None):
        """Perform relational join between two files."""
        if options is None:
            options = {}

        # Validate both input files exist and are readable
        try:
            validate_file_path(file1, check_read=True)
        except FileNotFoundError as e:
            suggestions = find_similar_files(file1)
            raise FileNotFoundError(file1, suggestions) from e
        except PermissionError as e:
            raise PermissionError(file1, operation="read") from e

        try:
            validate_file_path(file2, check_read=True)
        except FileNotFoundError as e:
            suggestions = find_similar_files(file2)
            raise FileNotFoundError(file2, suggestions) from e
        except PermissionError as e:
            raise PermissionError(file2, operation="read") from e

        logger.debug("Joining %s and %s", file1, file2)

        on_fields = get_option(options, "on")
        join_type = get_option(options, "type") or "inner"
        filetype1 = get_option(options, "filetype1")
        get_option(options, "filetype2")
        engine = get_option(options, "engine") or "auto"

        if not on_fields:
            raise ValidationError("Join key fields (--on) are required", field="on")

        key_field_list = [f.strip() for f in on_fields.split(",")]
        filetype2 = get_option(options, "filetype2")
        require_fields(open_source(file1, side_options(options, 1)), key_field_list)
        require_fields(open_source(file2, side_options(options, 2)), key_field_list)

        # Check if both files support DuckDB
        detected_engine1 = detect_engine(file1, engine, filetype1, operation="join")
        detected_engine2 = detect_engine(file2, engine, filetype2, operation="join")
        detected_engine = (
            "duckdb"
            if (detected_engine1 == "duckdb" and detected_engine2 == "duckdb")
            else "iterable"
        )
        detected_engine = force_iterable_if_table(options, detected_engine)

        if detected_engine == "duckdb":
            try:
                read_expr1 = duckdb_read_expr(
                    file1, filetype1, get_side_iterable_options(options, 1), all_varchar=True
                )
                read_expr2 = duckdb_read_expr(
                    file2, filetype2, get_side_iterable_options(options, 2), all_varchar=True
                )
                duckdb_config = get_duckdb_config_from_options(options)
                conn = create_duckdb_connection(**duckdb_config)

                # Map join type
                join_type_sql = {
                    "inner": "INNER",
                    "left": "LEFT",
                    "right": "RIGHT",
                    "full": "FULL OUTER",
                    "outer": "FULL OUTER",
                }.get(join_type.lower(), "INNER")

                to_file = get_option(options, "output")
                try:
                    query = _join_query(conn, read_expr1, read_expr2, join_type_sql, key_field_list)
                    write_query(conn, query, to_file)
                finally:
                    conn.close()
                logger.info("join: completed using DuckDB")
                return
            except Exception as e:
                logger.warning(f"DuckDB join failed, falling back to iterable: {e}")
                detected_engine = "iterable"

        # Hash-based join implementation
        iterableargs1 = get_side_iterable_options(options, 1)
        iterableargs2 = get_side_iterable_options(options, 2)

        show_progress = get_option(options, "progress") or False

        # Build hash index from file2 (right side)
        iterable2 = open_iterable(file2, mode="r", iterableargs=iterableargs2)
        file2_index = {}
        null_key_rows2 = []

        try:
            count2 = 0
            for item in wrap_iterable(
                iter_command_rows(iterable2, options),
                desc="Indexing right side",
                unit="rows",
                show_progress=show_progress,
            ):
                count2 += 1
                if isinstance(item, dict):
                    key = _get_key_value(item, key_field_list)
                    if key is not None:
                        if key not in file2_index:
                            file2_index[key] = []
                        file2_index[key].append(item)
                    elif join_type in ("right", "full", "outer"):
                        # Null keys never match, but outer joins still return these rows.
                        null_key_rows2.append(item)
        finally:
            iterable2.close()

        logger.debug("join: indexed %d records from %s", len(file2_index), file2)

        # Process file1 and join; records go to the writer as they are produced.
        counts = {"left": 0}

        def joined():
            matched_keys = set()
            iterable1 = open_iterable(file1, mode="r", iterableargs=iterableargs1)
            try:
                for item1 in wrap_iterable(
                    iter_command_rows(iterable1, options),
                    desc="Joining",
                    unit="rows",
                    show_progress=show_progress,
                ):
                    counts["left"] += 1
                    if not isinstance(item1, dict):
                        continue
                    key = _get_key_value(item1, key_field_list)
                    if key in file2_index:
                        matched_keys.add(key)
                        for item2 in file2_index[key]:
                            # Merge items; a differing value from file2 goes to "<field>_2".
                            joined_item = item1.copy()
                            for field, value in item2.items():
                                if field in item1 and item1[field] != value:
                                    joined_item[f"{field}_2"] = value
                                elif field not in item1:
                                    joined_item[field] = value
                            yield joined_item
                    elif join_type in ("left", "full", "outer"):
                        yield item1
            finally:
                iterable1.close()
            # Right and full outer joins add the unmatched records of file2.
            if join_type in ("right", "full", "outer"):
                for key, items2 in file2_index.items():
                    if key not in matched_keys:
                        yield from items2
                yield from null_key_rows2

        to_file = get_option(options, "output")
        count = _write_joined(
            joined(),
            to_file,
            _join_fieldnames(file1, file2, key_field_list, options),
        )
        logger.debug(
            "join: %s join completed, %d rows from file1, %d indexed from file2, %d joined rows",
            join_type,
            counts["left"],
            len(file2_index),
            count,
        )
