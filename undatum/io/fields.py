"""Check that the fields a command names exist in its input, before anything is written.

A misspelled field name used to change nothing or everything without an error: ``mask`` left
the values readable, ``dedup`` took every record for a duplicate. :func:`require_fields` stops
such a run with a :class:`~undatum.common.errors.ValidationError`.

A field exists when at least one record has it, so optional JSON fields may be missing from
some records. Reading stops as soon as every field is found, usually at the first record; CSV,
Parquet, ORC, Arrow and spreadsheet files are checked by their columns. Only a JSON file (or
another format without columns) that lacks a field is read to its end.
"""

from __future__ import annotations

from collections.abc import Iterable
from difflib import get_close_matches
from typing import Any

from ..common.errors import ValidationError
from ..common.stdio import is_stdin_spool
from .source import RowSource


def _find(value: Any, keys: list[str]) -> bool | None:
    """Whether the path ``keys`` exists in ``value``; ``None`` when null or ``[]`` hides it."""
    if not keys:
        return True
    if value is None or value == []:
        return None
    if isinstance(value, dict):
        return _find(value[keys[0]], keys[1:]) if keys[0] in value else False
    if isinstance(value, list):
        found = [_find(item, keys) for item in value]
        return True if True in found else None if None in found else False
    return False


def _columns(source: RowSource) -> tuple[list[str], bool] | None:
    """Top-level fields known without reading records, and whether there can be no others.

    ``None`` when the format has no columns to look at, or only the Python reader reads it.
    """
    header = source.csv_header()
    if header:
        # The reader drops the byte-order mark that csv_header() leaves in the first name.
        return [header[0].removeprefix("\ufeff"), *header[1:]], True
    reader = source.arrow_reader()
    if reader is not None:
        return list(reader.schema.names), True
    if source.format_id not in ("parquet", "json", "jsonl"):
        return None
    relation = source.duckdb_from(rows=1)
    if relation is None:
        return None
    import duckdb

    from ..common.duckdb_config import duckdb_connection

    conn = duckdb_connection(source.options, "row")
    try:
        described = conn.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()
    except duckdb.Error:
        return None  # the reader of the command reports what is wrong with the file
    finally:
        conn.close()
    return [str(row[0]) for row in described], source.format_id == "parquet"


def _unknown(source: Any, fields: list[str], paths: bool) -> tuple[list[str], list[str]]:
    """The ``fields`` that ``source`` lacks, and the fields it has."""
    records: Any = source
    if isinstance(source, RowSource):
        columns = _columns(source)
        if columns is not None:
            names, complete = columns
            missing = [field for field in fields if field not in names]
            # DuckDB renames Parquet columns that differ only by case: the records tell then.
            fold = str.lower if source.format_id == "parquet" else str
            folded = {fold(name) for name in names}
            absent = [
                field
                for field in missing
                if fold(field) not in folded
                and not (paths and fold(field.split(".", 1)[0]) in folded)
            ]
            if not missing or complete and absent:
                return absent, names
        # A new source: this one keeps the fields its own records have, in their order.
        records = RowSource(source.path, {**source.options, "error_log": None})
    missing = list(fields)
    hidden: set[str] = set()
    known: dict[str, None] = {}
    empty = True
    for record in records:
        empty = False
        if not isinstance(record, dict):
            continue
        left = []
        for field in missing:
            found = field in record or (_find(record, field.split(".")) if paths else False)
            if found is None:
                hidden.add(field)
            if not found:
                left.append(field)
        missing = left
        if not missing:
            break
        known.update(dict.fromkeys(map(str, record)))
    return ([] if empty else [name for name in missing if name not in hidden]), list(known)


def require_fields(
    source: Any, fields: Iterable[str], *, paths: bool = True, note: str = ""
) -> None:
    """Raise unless every one of ``fields`` is in at least one record of ``source``.

    An input without records passes, except a file whose columns are known.

    Args:
        source: Records that can be read again: a :class:`RowSource` or a list.
        fields: Field names the command was given.
        paths: Whether the command follows dotted paths into nested values; without it
            ``address.city`` must be a key of the record (as ``--flatten-nested`` makes it).
        note: What else the user can do, added to the message.

    Raises:
        ValidationError: Names the unknown fields, with the closest or all known ones.
    """
    wanted = list(dict.fromkeys(field for field in fields if field))
    if not wanted:
        return
    missing, known = _unknown(source, wanted, paths)
    if not missing:
        return
    path = getattr(source, "path", None)
    place = "" if not path else " in standard input" if is_stdin_spool(path) else f" in '{path}'"
    if not paths:
        dotted = [field for field in missing if "." in field]
        nested = [field for field in dotted if not _unknown(source, [field], True)[0]]
        if nested:
            # Without the second option the object stays as it was (mask changes it there too).
            note += (
                f" ({', '.join(nested)} is inside an object: "
                "add --flatten-nested --no-keep-nested-parents to use this name)"
            )
    raise unknown_fields_error(missing, known, place, note)


def unknown_fields_error(
    missing: list[str], known: Iterable[str], place: str = "", note: str = ""
) -> ValidationError:
    """The error for fields that do not exist, with the closest or all ``known`` ones."""
    names = list(known)
    lowered = {name.lower(): name for name in names}
    close = [
        lowered[match]
        for field in missing
        for match in get_close_matches(field.lower(), list(lowered), n=1)
    ]
    error = ValidationError(
        f"{'Field' if len(missing) == 1 else 'Fields'} not found{place}: "
        f"{', '.join(missing)}{note}",
        suggestions=list(dict.fromkeys(close)) or names or None,
    )
    error.context = {"fields": missing}
    return error
