"""Writers that keep fields and types which only later records have.

iterabledata's writers for typed files take the columns from the first record (or the first
batch) and drop, without an error, every field that appears later. Its Parquet and Arrow
writers also convert later values to the first batch's types, which cuts ``2.5`` to ``2`` in
a column that began with whole numbers.

:func:`keep_late_fields` wraps such a writer:

- Parquet and Arrow/Feather files get every field, with a type that holds all its values
  (:class:`GrowingArrowWriter`);
- ORC, Avro and other formats with columns fixed at the start get the fields of the first
  batch, and a later new field is an error (:class:`FixedFieldsWriter`).
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from typing import Any

from .errors import ConversionError
from .path_utils import is_uri

logger = logging.getLogger(__name__)

# iterabledata format ids whose writers accept Arrow batches and fix the schema on the first.
ARROW_FORMATS = ("parquet", "arrow")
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


def keep_late_fields(open_writer: Callable[[str], Any], target: str) -> Any:
    """Open a writer for ``target`` that never drops a field silently.

    Args:
        open_writer: Opens an iterabledata writer for a path. Called again for ``target``
            when the schema of a Parquet or Arrow file grows.
        target: Output path or URI.

    Returns:
        A writer with ``write_bulk`` and ``close``: a wrapper, or iterabledata's own writer
        for formats that keep late fields or fail on them.
    """
    writer = open_writer(target)
    format_id = _format_id(writer)
    if format_id in ARROW_FORMATS:
        return GrowingArrowWriter(open_writer, target, writer, format_id)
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


class GrowingArrowWriter:
    """Write Parquet or Arrow files whose columns and types grow with the records.

    While the batches fit the schema, they go straight to the output file. A batch with a new
    field, or with a value the column's type cannot hold, starts another part with the merged
    schema; :meth:`close` then writes the parts to the output one record batch at a time.
    Records are written at most twice and memory stays bounded by a batch.
    """

    # iterabledata's converter asks the writer for these before it uses batches.
    supports_native_batch = True
    supports_arrow_batches = True

    def __init__(self, open_writer: Callable[[str], Any], target: str, writer: Any, format_id: str):
        self._open_writer = open_writer
        self._target = target
        self._format_id = format_id
        self._writer: Any = writer  # writes the output file, until a second part is needed
        self._part: Any = None  # Arrow IPC writer of the current later part
        self._parts: list[str] = []
        self._schema: Any = None
        self._failed = False

    @property
    def filename(self) -> str:
        """The output path."""
        return self._target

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
        if self._writer is None:
            if self._part is not None:
                part, self._part = self._part, None
                part.close()
            return
        writer, self._writer = self._writer, None
        writer.close()
        logger.debug("%s: the schema grew; writing the output in parts", self._target)
        if is_uri(self._target):
            self._read_back()
            return
        path = self._part_path(self._format_id)
        self._parts.append(path)
        codec = self._codec()
        if codec is None:
            os.replace(self._target, path)
        else:
            _decompress(codec, self._target, path)

    def _codec(self) -> Any:
        """The codec class that compresses the output file as a whole (``.gz``, ...), if any."""
        from iterable.helpers.detect import detect_file_type

        return detect_file_type(self._target).get("codec")

    def _read_back(self) -> None:
        """Copy a remote output file into a local part."""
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

    def _part_path(self, extension: str) -> str:
        directory = None if is_uri(self._target) else os.path.dirname(os.path.abspath(self._target))
        fd, path = tempfile.mkstemp(prefix=PART_PREFIX, suffix=f".{extension}", dir=directory)
        os.close(fd)
        return path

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

    def _remove_parts(self) -> None:
        for path in self._parts:
            if os.path.exists(path):
                os.remove(path)
        self._parts = []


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
