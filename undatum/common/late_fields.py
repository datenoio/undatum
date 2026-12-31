"""Writers that keep fields and types which only later records have.

iterabledata's writers for typed files take the columns from the first record (or the first
batch) and drop, without an error, every field that appears later. Its Parquet and Arrow
writers also convert later values to the first batch's types, which cuts ``2.5`` to ``2`` in
a column that began with whole numbers. Its CSV writer fails on a field the header lacks.

:func:`keep_late_fields` wraps such a writer:

- Parquet and Arrow/Feather files get every field, with a type that holds all its values
  (:class:`GrowingArrowWriter`);
- CSV, TSV, PSV and SSV files get every field in the order in which the fields first appear
  (:class:`GrowingCsvWriter`);
- ORC, Avro and other formats with columns fixed at the start get the fields of the first
  batch, and a later new field is an error (:class:`FixedFieldsWriter`).
"""

from __future__ import annotations

import csv
import itertools
import logging
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from .errors import ConversionError
from .path_utils import is_uri

logger = logging.getLogger(__name__)

# iterabledata format ids whose writers accept Arrow batches and fix the schema on the first.
ARROW_FORMATS = ("parquet", "arrow")
# ... and whose files begin with the field names (TSV writers report "csv").
CSV_FORMATS = ("csv", "tsv", "psv", "ssv")
# Formats that take their columns from the first record and drop other fields silently.
FIRST_RECORD_FORMATS = (
    "orc",
    "avro",
    "sqlite",
    "duckdb",
    "pgcopy",
    "geoparquet",
    "lance",
    "vortex",
)

PART_PREFIX = ".undatum-part-"
READ_BACK_ROWS = 10_000


#: Columns of the output in their order, as far as the input read so far tells them.
Columns = Callable[[], "list[str] | None"]


def track_fields(records: Iterable[Any], fields: dict[str, None]) -> Iterator[Any]:
    """Yield ``records``; ``fields`` gets their field names in the order they first appear."""
    for record in records:
        if isinstance(record, dict) and not record.keys() <= fields.keys():
            fields.update(dict.fromkeys(record))
        yield record


def header_fields(columns: Columns | None, names: Iterable[str]) -> list[str]:
    """The ``columns`` known so far, then the other ``names`` of the records written."""
    known = columns() if columns is not None else None
    return list(dict.fromkeys([*(known or ()), *names]))


def keep_late_fields(
    open_writer: Callable[..., Any], target: str, columns: Columns | None = None
) -> Any:
    """Open a writer for ``target`` that never drops a field silently.

    Args:
        open_writer: Opens an iterabledata writer for a path. Called again for ``target``
            when the columns of the file grow, for CSV with the header as second argument.
        target: Output path or URI.
        columns: Columns that CSV output has first, whether the records written have them or not.

    Returns:
        A writer with ``write_bulk`` and ``close``: a wrapper, or iterabledata's own writer
        for formats that keep late fields or fail on them.
    """
    writer = open_writer(target)
    format_id = _format_id(writer)
    if format_id in ARROW_FORMATS:
        return GrowingArrowWriter(open_writer, target, writer, format_id)
    if format_id in CSV_FORMATS:
        return GrowingCsvWriter(open_writer, target, writer, format_id, columns)
    if format_id in FIRST_RECORD_FORMATS:
        return FixedFieldsWriter(writer, format_id)
    return writer


def _format_id(writer: Any) -> str:
    get_id = getattr(writer, "id", None)
    return str(get_id()) if callable(get_id) else ""


def _all_fields(records: list[dict[str, Any]]) -> list[str]:
    """Field names of ``records`` in first-seen order."""
    first = records[0]
    if len(set().union(*records)) == len(first):  # the usual case, checked at C speed
        return list(first)
    return list(dict.fromkeys(name for record in records for name in record))


class FixedFieldsWriter:
    """Keep the fields of the first batch; raise when a later batch has others."""

    def __init__(self, writer: Any, format_id: str):
        self._writer = writer
        self._format_id = format_id
        self._fields: dict[str, None] | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._writer, name)

    def write_bulk(self, records: list[dict[str, Any]]) -> None:
        """Write a batch of records.

        Raises:
            ConversionError: If a record has a field the first batch did not have.
        """
        if not records:
            return
        names = _all_fields(records)
        if self._fields is None:
            self._fields = dict.fromkeys(names)
        extra = [name for name in names if name not in self._fields]
        if extra:
            raise ConversionError(
                f"Fields {', '.join(map(str, extra))} first appear after the first batch of "
                f"records, and the columns of {self._format_id} output are fixed by then. Write "
                "Parquet or JSON Lines, which keep every field.",
                context={"fields": extra, "format": self._format_id},
            )
        blank = self._fields
        self._writer.write_bulk([r if len(r) == len(blank) else {**blank, **r} for r in records])

    def write_batch(self, records: list[dict[str, Any]]) -> None:
        """Batch hook of iterabledata's converter."""
        self.write_bulk(records)

    def close(self) -> None:
        """Finish the file."""
        self._writer.close()


class _GrowingWriter:
    """Base of the writers that write the output file again when its columns have grown.

    Records go straight to the output file while they fit its columns. Then that file becomes
    the first part, later records go to further parts, and :meth:`close` joins the parts under
    the columns of all of them. Records are written at most twice, and memory stays bounded by
    a batch.
    """

    def __init__(self, open_writer: Callable[..., Any], target: str, writer: Any, format_id: str):
        self._open_writer = open_writer
        self._target = target
        self._format_id = format_id
        self._writer: Any = writer  # writes the output file, until a second part is needed
        self._part: Any = None  # the current later part, open for writing
        self._parts: list[str] = []
        self._failed = False

    @property
    def filename(self) -> str:
        """The output path."""
        return self._target

    def close(self) -> None:
        """Finish the output file, joining the parts when there are several."""
        if self._failed:
            self.discard()
            return
        try:
            if self._parts:
                self._join_parts()
            elif self._writer is not None:
                writer, self._writer = self._writer, None
                writer.close()
        finally:
            self._remove_parts()

    def discard(self) -> None:
        """Close the files without joining the parts (the output is incomplete)."""
        try:
            for attribute in ("_writer", "_part"):
                writer = getattr(self, attribute)
                setattr(self, attribute, None)
                if writer is not None:
                    writer.close()
        finally:
            self._remove_parts()

    def _join_parts(self) -> None:
        """Write the records of all parts to the output file."""
        raise NotImplementedError

    def _read_back(self) -> None:
        """Copy a remote output file into a local part."""
        raise NotImplementedError

    def _take_output(self) -> str | None:
        """Make the output file the first part; its path, or ``None`` for a remote file."""
        writer, self._writer = self._writer, None
        writer.close()
        logger.debug("%s: the columns grew; writing the output in parts", self._target)
        if is_uri(self._target):
            self._read_back()
            return None
        path = self._part_path(self._format_id)
        self._parts.append(path)
        codec = self._codec()
        if codec is None:
            os.replace(self._target, path)
        else:
            _decompress(codec, self._target, path)
        return path

    def _codec(self) -> Any:
        """The codec class that compresses the output file as a whole (``.gz``, ...), if any."""
        from iterable.helpers.detect import detect_file_type

        return detect_file_type(self._target).get("codec")

    def _part_path(self, extension: str) -> str:
        directory = None if is_uri(self._target) else os.path.dirname(os.path.abspath(self._target))
        fd, path = tempfile.mkstemp(prefix=PART_PREFIX, suffix=f".{extension}", dir=directory)
        os.close(fd)
        return path

    def _remove_parts(self) -> None:
        for path in self._parts:
            if os.path.exists(path):
                os.remove(path)
        self._parts = []


class GrowingArrowWriter(_GrowingWriter):
    """Write Parquet or Arrow files whose columns and types grow with the records.

    A batch with a new field, or with a value the column's type cannot hold, starts another
    part with the merged schema.
    """

    # iterabledata's converter asks the writer for these before it uses batches.
    supports_native_batch = True
    supports_arrow_batches = True

    def __init__(self, open_writer: Callable[..., Any], target: str, writer: Any, format_id: str):
        super().__init__(open_writer, target, writer, format_id)
        self._schema: Any = None

    def write_bulk(self, records: list[dict[str, Any]]) -> None:
        """Write a batch of records.

        Raises:
            ConversionError: If the values of a field have no common Arrow type.
        """
        if records:
            self._write(self._infer(records))

    def write_batch(self, records: list[dict[str, Any]]) -> None:
        """Batch hook of iterabledata's converter."""
        self.write_bulk(records)

    def write_arrow_batch(self, batch: Any) -> None:
        """Arrow hook of iterabledata's converter: a ``RecordBatch`` or ``Table``."""
        import pyarrow as pa

        self._write(batch if isinstance(batch, pa.Table) else pa.Table.from_batches([batch]))

    def _infer(self, records: list[dict[str, Any]]) -> Any:
        """``records`` as a table with a column for every field of the batch."""
        import pyarrow as pa

        names = _all_fields(records)
        if len(names) != len(records[0]):
            # Table.from_pylist takes the columns from the first record.
            records = [{**dict.fromkeys(names), **records[0]}, *records[1:]]
        try:
            table = None
            try:
                table = pa.Table.from_pylist(records)
            except (pa.ArrowException, TypeError, ValueError):
                if self._format_id != "parquet":
                    raise
            if self._format_id == "parquet" and (
                table is None or any(pa.types.is_nested(field.type) for field in table.schema)
            ):
                # As iterabledata's Parquet writer: {"$oid": ...} and the like become values.
                from iterable.helpers.utils import normalize_extended_json

                table = pa.Table.from_pylist([normalize_extended_json(r) for r in records])
            return table
        except (pa.ArrowException, TypeError, ValueError) as exc:
            self._failed = True
            raise ConversionError(
                f"Records cannot be written as {self._format_id}: {exc}. A column holds values "
                "of one type; write JSON Lines to keep mixed values.",
                context={"format": self._format_id},
            ) from exc

    def _write(self, table: Any) -> None:
        try:
            if self._schema is None:
                self._schema = table.schema
            elif not table.schema.equals(self._schema):
                merged = _merge_schemas(self._schema, table.schema, self._format_id)
                if not merged.equals(self._schema):
                    self._finish_part()
                    self._schema = merged
                table = _align(table, self._schema)
            if self._writer is not None:
                self._writer.write_arrow_batch(table)
                return
            if self._part is None:
                self._part = self._new_part()
            self._part.write_table(table)
        except BaseException:
            self._failed = True
            raise

    def _finish_part(self) -> None:
        """Close the current part; the first one is the output file itself."""
        if self._writer is not None:
            self._take_output()
        elif self._part is not None:
            part, self._part = self._part, None
            part.close()

    def _read_back(self) -> None:
        import pyarrow as pa

        from .s3_iterable import open_path

        reader = open_path(self._target, mode="r")
        part = self._new_part()
        try:
            while rows := reader.read_bulk(READ_BACK_ROWS):
                part.write_table(pa.Table.from_pylist(rows, schema=self._schema))
        finally:
            part.close()
            reader.close()

    def _new_part(self) -> Any:
        """An Arrow IPC writer for the current schema."""
        import pyarrow as pa

        path = self._part_path("arrow")
        self._parts.append(path)
        return pa.ipc.new_file(
            path, self._schema, options=pa.ipc.IpcWriteOptions(compression="lz4")
        )

    def _join_parts(self) -> None:
        self._finish_part()
        writer = self._open_writer(self._target)
        try:
            for path in self._parts:
                for batch in _part_batches(path):
                    writer.write_arrow_batch(_align(batch, self._schema))
                os.remove(path)
        finally:
            writer.close()


class GrowingCsvWriter(_GrowingWriter):
    """Write CSV, TSV, PSV or SSV files whose header grows with the records.

    The header holds the fields in the order in which they first appear, as DuckDB names the
    columns of JSON, and earlier records have empty cells for later fields. All records from the
    first late field on go to one further part, whose rows have as many cells as there were
    fields when they were written. ``columns`` come first in the header (see
    :func:`header_fields`).
    """

    def __init__(
        self,
        open_writer: Callable[..., Any],
        target: str,
        writer: Any,
        format_id: str,
        columns: Columns | None = None,
    ):
        super().__init__(open_writer, target, writer, format_id)
        self._columns = columns
        # A writer opened without a header takes it from the first record it gets.
        self._has_header = writer.keys is not None
        self._fields: dict[str, None] = dict.fromkeys(writer.keys or ())
        self._encoding = writer.encoding
        self._dialect: dict[str, Any] = {
            "delimiter": writer.delimiter,
            "quotechar": writer.quotechar,
            "escapechar": getattr(writer, "escapechar", None),
            "doublequote": getattr(writer, "doublequote", True),
        }
        self._first_part: str | None = None
        self._rows: Any = None  # csv.writer of the later part

    def write_bulk(self, records: list[dict[str, Any]]) -> None:
        """Write a batch of records."""
        if not records:
            return
        try:
            new = set().union(*records) - self._fields.keys()
            if new:
                if self._has_header and self._writer is not None:
                    self._first_part = self._take_output()
                self._fields.update(dict.fromkeys(n for n in _all_fields(records) if n in new))
            if self._writer is None:
                self._write_rows(records)
                return
            if not self._has_header:
                records = [{**self._fields, **records[0]}, *records[1:]]
                self._has_header = True
            self._writer.write_bulk(records)
        except BaseException:
            self._failed = True
            raise

    def close(self) -> None:
        """Finish the output file, writing it again when its header is not the final one."""
        if not self._failed and self._has_header and self._writer is not None:
            if header_fields(self._columns, self._fields) != list(self._fields):
                try:
                    self._first_part = self._take_output()
                except BaseException:
                    self.discard()
                    raise
        super().close()

    def _write_rows(self, records: list[dict[str, Any]]) -> None:
        """Add ``records`` to the later part."""
        if self._rows is None:
            path = self._part_path("rows")
            self._parts.append(path)
            self._part = open(path, "w", encoding="utf8", newline="")
            self._rows = csv.writer(self._part)
        fields = tuple(self._fields)
        self._rows.writerows([record.get(name) for name in fields] for record in records)

    def _read_back(self) -> None:
        from .s3_iterable import open_path

        dialect = {k: self._dialect[k] for k in ("delimiter", "quotechar")}
        iterableargs = {**dialect, "encoding": self._encoding, "format": self._format_id}
        reader = open_path(self._target, mode="r", iterableargs=iterableargs)
        try:
            with _long_cells():
                while records := reader.read_bulk(READ_BACK_ROWS):
                    self._write_rows(records)
        finally:
            reader.close()

    def _join_parts(self) -> None:
        if self._part is not None:
            part, self._part = self._part, None
            part.close()
        fields = list(self._fields)
        writer = self._open_writer(self._target, header_fields(self._columns, fields))
        try:
            with _long_cells():
                for path in self._parts:
                    for rows in self._part_rows(path):
                        writer.write_bulk(
                            [dict(itertools.zip_longest(fields, row, fillvalue="")) for row in rows]
                        )
                    os.remove(path)
        finally:
            writer.close()

    def _part_rows(self, path: str) -> Iterator[list[list[str]]]:
        """The rows of a part, in batches."""
        first = path == self._first_part
        with open(path, encoding=self._encoding if first else "utf8", newline="") as handle:
            rows = csv.reader(handle, **(self._dialect if first else {}))
            if first:
                next(rows, None)  # the header
            while batch := list(itertools.islice(rows, READ_BACK_ROWS)):
                yield batch


_MAX_CELL = 2**31 - 1  # a C long on every platform
_cell_limit_lock = threading.Lock()
_cell_limits: list[int] = []  # the limits to restore, one per active _long_cells()


@contextmanager
def _long_cells() -> Iterator[None]:
    """Let ``csv`` read cells of any length; it stops at 131,072 characters otherwise.

    The limit belongs to the whole process, so it is restored after the last concurrent user.
    """
    with _cell_limit_lock:
        _cell_limits.append(csv.field_size_limit(_MAX_CELL))
    try:
        yield
    finally:
        with _cell_limit_lock:
            limit = _cell_limits.pop()
            if not _cell_limits:
                csv.field_size_limit(limit)


def _decompress(codec: Any, source: str, target: str) -> None:
    """Copy ``source`` to ``target`` without the compression of ``codec``."""
    reader = codec(filename=source, mode="r")
    try:
        with open(target, "wb") as handle:
            shutil.copyfileobj(reader.open(), handle)
    finally:
        reader.close()


def _part_batches(path: str) -> Iterator[Any]:
    """Record batches of a part, as tables."""
    import pyarrow as pa

    if path.endswith(".parquet"):
        import pyarrow.parquet as pq

        with pq.ParquetFile(path) as parquet:
            for batch in parquet.iter_batches():
                yield pa.Table.from_batches([batch])
        return
    with pa.OSFile(path, "rb") as source:
        reader = pa.ipc.open_file(source)
        for index in range(reader.num_record_batches):
            yield pa.Table.from_batches([reader.get_batch(index)])


def _merge_schemas(current: Any, new: Any, format_id: str) -> Any:
    """The schema that holds the values of both, with the fields of ``current`` first."""
    import pyarrow as pa

    known = {field.name: field for field in current}
    fields = [_merge_field(field, new, format_id) for field in current]
    fields += [field for field in new if field.name not in known]
    return pa.schema(fields, metadata=current.metadata)


def _merge_field(field: Any, new: Any, format_id: str) -> Any:
    import pyarrow as pa

    index = new.get_field_index(field.name)
    if index < 0:
        return field if field.nullable else field.with_nullable(True)
    other = new.field(index)
    if other.type.equals(field.type) and other.nullable == field.nullable:
        return field
    types = (field.type, other.type)
    if any(map(pa.types.is_date, types)) and any(map(pa.types.is_timestamp, types)):
        return field.with_type(next(t for t in types if pa.types.is_timestamp(t)))
    try:
        merged = pa.unify_schemas(
            [pa.schema([field]), pa.schema([other])], promote_options="permissive"
        )
    except pa.ArrowException as exc:
        raise ConversionError(
            f"Field '{field.name}' has values of the types {field.type} and {other.type}, and "
            f"columns of {format_id} output hold one type. Write JSON Lines to keep mixed values.",
            context={"field": field.name, "types": [str(kind) for kind in types]},
        ) from exc
    return merged.field(0)


def _align(table: Any, schema: Any) -> Any:
    """``table`` with the columns and types of ``schema`` (missing columns are null)."""
    import pyarrow as pa

    columns: list[Any] = []
    for field in schema:
        index = table.schema.get_field_index(field.name)
        if index < 0:
            columns.append(pa.nulls(table.num_rows, field.type))
            continue
        column = table.column(index)
        columns.append(column if column.type.equals(field.type) else _cast(column, field))
    return pa.Table.from_arrays(columns, schema=schema)


def _cast(column: Any, field: Any) -> Any:
    """``column`` as ``field.type``, never changing a value."""
    import pyarrow as pa

    try:
        try:
            return column.cast(field.type)
        except (pa.ArrowNotImplementedError, pa.ArrowTypeError):
            # Older pyarrow versions cannot cast a struct to one with more fields.
            return pa.array(column.to_pylist(), type=field.type)
    except pa.ArrowInvalid as exc:
        raise ConversionError(
            f"Field '{field.name}' has values that {field.type} cannot hold exactly: {exc}",
            context={"field": field.name},
        ) from exc
