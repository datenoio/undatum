"""Record sources: one way to read rows from files, stdin spools, cloud URIs and databases."""

from __future__ import annotations

import itertools
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, ClassVar

from ..common.command_utils import (
    duckdb_read_expr,
    get_iterable_options,
    iter_command_rows,
)
from ..common.field_types import (
    infer_date_types,
    infer_text_types,
    merge_kinds,
    normalize_type,
    parquet_types,
    value_rules,
)
from ..common.format_names import format_from_name
from ..common.json_columns import Shape, json_relation
from ..common.json_layout import needs_python_reader
from ..common.late_fields import track_fields

logger = logging.getLogger(__name__)

# Reader options that DuckDB's native readers cannot honour; with any of them set the
# rows are read through iterabledata.
_PYTHON_ONLY_OPTIONS = ("table", "sheet", "flatten_nested", "tagname", "start_line", "trust")
# Formats DuckDB does not read but pyarrow does (``pyarrow.dataset`` is not used: it imports
# pandas, about 2 s).
_ARROW_FORMATS = ("orc", "arrow", "xlsx", "xls", "xlsb", "ods")
# Reader options that fastexcel applies to spreadsheets (sheet by name or index, header line).
_SPREADSHEET_OPTIONS = ("table", "sheet", "start_line")
# Names of the Arrow readers registered on DuckDB connections.
_arrow_names = itertools.count()


@dataclass
class RowSource:
    """Rows of one input, read lazily.

    Args:
        path: File path, ``-`` spool, cloud URI or database URI.
        options: Command options; reader options (``format_in``, ``delimiter``,
            ``encoding``, ``table``, ``flatten_nested``, ``on_error``, ...) are taken from it.
    """

    path: str
    options: dict[str, Any] = field(default_factory=dict)
    # Every iteration opens the input again, so that its fields can be checked first.
    rereadable: ClassVar[bool] = True
    # Fields of the records read so far, in the order in which they first appear.
    fields: dict[str, None] = field(default_factory=dict, init=False, repr=False, compare=False)
    # A spreadsheet's sheet, read once (fastexcel parses the whole sheet).
    _sheet: Any = field(default=None, init=False, repr=False, compare=False)
    # Known when the Python reader has opened the input: whether its values are typed whatever
    # the format (spreadsheets), and the pyarrow schema of a Parquet file.
    _typed_values: bool = field(default=False, init=False, repr=False, compare=False)
    _parquet_schema: Any = field(default=None, init=False, repr=False, compare=False)

    def __iter__(self) -> Iterator[Any]:
        from ..common.s3_iterable import open_path

        iterable = open_path(self.path, mode="r", iterableargs=get_iterable_options(self.options))
        self._typed_values = getattr(iterable, "typed_values", False)
        self._parquet_schema = getattr(getattr(iterable, "reader", None), "schema_arrow", None)
        try:
            yield from track_fields(iter_command_rows(iterable, self.options), self.fields)
        finally:
            iterable.close()

    @property
    def format_id(self) -> str | None:
        """Input format: ``--format-in`` or the format detected from the file."""
        explicit = self.options.get("format_in") or self.options.get("filetype")
        if explicit:
            return str(explicit).lower()
        return self._detected()[0]

    @property
    def value_rules(self) -> str:
        """How fields are typed (:func:`~undatum.common.field_types.value_rules`).

        For a spreadsheet read with the Python reader it is known once iteration has started.
        """
        return value_rules(self.format_id, self._typed_values)

    def field_types(
        self, conn: Any, relation: str, columns: dict[str, str], kinds: dict[str, set[str]]
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Types of the fields of this source, whose records are in ``relation`` on ``conn``.

        Args:
            conn: DuckDB connection.
            relation: Table expression: the records as DuckDB reads them, or the text of the
                values the Python reader gave.
            columns: Column of ``relation`` -> its DuckDB type.
            kinds: For a ``relation`` of text, field -> :func:`~undatum.common.field_types.value_kind`
                of its values, in the order of ``columns``; empty when DuckDB read the records or
                the source is typed from text (:attr:`value_rules`).

        Returns:
            Column -> normalized type of its values in the source, where dates in text or JSON are
            strings, and column -> normalized type of the field.
        """
        stored = {name: normalize_type(kind) for name, kind in columns.items()}
        if self.value_rules == "text":
            text = [name for name, kind in columns.items() if kind == "VARCHAR"]
            return stored, stored | infer_text_types(conn, relation, text)
        if not kinds:
            return stored, stored
        types = {name: merge_kinds(found) for name, found in kinds.items()}
        if self._parquet_schema is not None and self.format_id == "parquet":
            # Values do not show that a list of pairs is a map, or a duration a stored integer.
            in_file = parquet_types(self._parquet_schema)
            types = {name: in_file.get(name, kind) for name, kind in types.items()}
        # By position: DuckDB renames columns whose names differ only by case.
        stored = dict(zip(columns, types.values(), strict=True))
        if self.value_rules != "json":
            return stored, stored
        strings = [name for name, kind in stored.items() if kind == "string"]
        return stored, stored | infer_date_types(conn, relation, strings)

    def _detected(self) -> tuple[str | None, str | None]:
        # Common extensions are recognised without importing iterabledata (about 1 s).
        fast = format_from_name(self.path)
        if fast is not None:
            return fast
        from .excel import EXCEL_EXTENSIONS

        spreadsheet = EXCEL_EXTENSIONS.get(self.path.rsplit(".", 1)[-1].lower())
        if spreadsheet is not None:
            return spreadsheet, None
        from iterable.helpers.detect import detect_file_type

        try:
            result: Any = detect_file_type(self.path)
        except Exception:  # noqa: BLE001 - detection is best effort
            return None, None
        if not result.get("success") or result.get("datatype") is None:
            return None, None
        codec = result["codec"].id() if result.get("codec") is not None else None
        return result["datatype"].id(), codec

    def _python_only(self) -> bool:
        """Whether only the Python reader can read this source: not a local file, or options
        no other reader applies (a named sheet or table, nested flattening,
        ``--on-error skip|warn``, XML tags)."""
        if "://" in self.path or not os.path.isfile(self.path):
            return True
        options: tuple[str, ...] = _PYTHON_ONLY_OPTIONS
        if any(self.options.get(key) for key in _SPREADSHEET_OPTIONS) and self._spreadsheet():
            options = tuple(key for key in options if key not in _SPREADSHEET_OPTIONS)
        if any(self.options.get(key) for key in options):
            return True
        return self.options.get("on_error") in ("skip", "warn")

    def _spreadsheet(self) -> bool:
        """Whether this is an uncompressed Excel or OpenDocument spreadsheet (fastexcel)."""
        from .excel import EXCEL_FORMATS

        return self.format_id in EXCEL_FORMATS and self._detected()[1] in (None, "raw")

    def _duckdb_format(self) -> str | None:
        """``csv``, ``json``, ``jsonl`` or ``parquet`` when DuckDB's own readers can read this."""
        from ..constants import DUCKABLE_CODECS, DUCKABLE_FILE_TYPES

        if self._python_only():
            return None
        detected_format, codec = self._detected()
        fmt = self.format_id or detected_format
        if fmt not in (*DUCKABLE_FILE_TYPES, "tsv") or (codec or "raw") not in DUCKABLE_CODECS:
            return None
        if fmt == "json" and needs_python_reader(self.path):
            return None  # DuckDB does not look for the records inside the object
        return "csv" if fmt == "tsv" else fmt

    def duckdb_from(self, rows: int | None = None) -> str | None:
        """Return a DuckDB ``FROM`` expression for this source, or ``None``.

        DuckDB reads CSV, TSV, JSON, JSON Lines and Parquet (optionally gzip/zstd
        compressed) natively. Options it cannot apply — a named sheet or table, nested
        flattening, ``--on-error skip|warn``, XML tags — CSV text in an encoding DuckDB does
        not read (anything but UTF-8 without the ``encodings`` extension), and CSV headers
        DuckDB cannot name as the Python reader does (empty, or names that differ only by
        case) force the Python reader, and so does a ``.json`` file whose records only that reader
        finds (:func:`~undatum.common.json_layout.needs_python_reader`). CSV is read as text with
        the header the Python reader takes from the first line.

        JSON has the types DuckDB infers, for profiles: date-like strings are dates. Records
        that are written again come from :meth:`duckdb_relation`.

        Args:
            rows: The query reads at most this many records, 0 when it only counts them: then
                the types of a JSON file need no scan of the whole file.
        """
        fmt = self._duckdb_format()
        if fmt is None:
            return None
        try:
            # CSV is read as text, like the Python reader, so both engines agree.
            return duckdb_read_expr(
                self.path, fmt, get_iterable_options(self.options), all_varchar=True, rows=rows
            )
        except ValueError:
            return None

    def arrow_reader(self, columns: list[str] | None = None) -> Any | None:
        """A new ``pyarrow.RecordBatchReader`` over the input, or ``None``.

        For formats DuckDB does not read but pyarrow does: ORC (stripe by stripe), Arrow
        IPC/Feather v2 files or streams (memory-mapped), and spreadsheets (xlsx, xls, xlsb,
        ods: the sheet read by fastexcel, see :func:`~undatum.io.excel.excel_table`). ``None``
        for other formats, compressed or remote files, options only the Python reader applies,
        and files pyarrow cannot open (Feather v1, ORC without pyarrow ORC support).

        Args:
            columns: Read only these top-level columns (DuckDB cannot select the columns of
                a reader itself); ``None`` reads all.
        """
        if self._python_only():
            return None
        detected_format, codec = self._detected()
        fmt = self.format_id or detected_format
        if fmt not in _ARROW_FORMATS or codec not in (None, "raw"):
            return None
        try:
            import pyarrow as pa

            if fmt not in ("orc", "arrow"):
                from .excel import excel_table

                if self._sheet is None:
                    self._sheet = excel_table(self.path, get_iterable_options(self.options))
                table = self._sheet if columns is None else self._sheet.select(columns)
                return pa.RecordBatchReader.from_batches(table.schema, table.to_batches())
            if fmt == "orc":
                from pyarrow import orc

                orc_file = orc.ORCFile(self.path)
                if columns is None:
                    stripes = (orc_file.read_stripe(i) for i in range(orc_file.nstripes))
                    return pa.RecordBatchReader.from_batches(orc_file.schema, stripes)
                schema = pa.schema([orc_file.schema.field(name) for name in columns])
                # read_stripe() keeps the file's column order; the schema has the requested one
                # (a reader whose batches do not match its schema crashes DuckDB).
                stripes = (
                    orc_file.read_stripe(i, columns=columns).select(columns)
                    for i in range(orc_file.nstripes)
                )
                return pa.RecordBatchReader.from_batches(schema, stripes)
            source = pa.memory_map(self.path)
            try:
                ipc: Any = pa.ipc.open_file(source)
                batches = (ipc.get_batch(i) for i in range(ipc.num_record_batches))
            except pa.ArrowInvalid:
                source.seek(0)
                ipc = pa.ipc.open_stream(source)
                batches = iter(ipc)
            if columns is None:
                return pa.RecordBatchReader.from_batches(ipc.schema, batches)
            schema = pa.schema([ipc.schema.field(name) for name in columns])
            return pa.RecordBatchReader.from_batches(
                schema, (batch.select(columns) for batch in batches)
            )
        except Exception as exc:  # noqa: BLE001 - any failure leaves the Python reader
            logger.debug("%s: not readable with pyarrow: %s", self.path, exc)
            return None

    def csv_header(self) -> list[str] | None:
        """Field names the Python reader takes from the first line of a CSV or TSV file.

        ``None`` when the source is not a local CSV/TSV file or its first line cannot be
        read (a codec without its module, text that does not decode).
        """
        from ..common.command_utils import read_csv_header, resolve_csv_delimiter

        if self._python_only():
            return None
        detected_format, codec = self._detected()
        fmt = self.format_id or detected_format
        if fmt not in ("csv", "tsv"):
            return None
        iterableargs = get_iterable_options(self.options)
        delimiter = resolve_csv_delimiter(iterableargs, filename=self.path, filetype=fmt) or ","
        return read_csv_header(
            self.path,
            delimiter,
            encoding=iterableargs.get("encoding"),
            quotechar=iterableargs.get("quotechar"),
            codec=codec,
        )

    def duckdb_readable(self) -> bool:
        """Whether DuckDB reads this source, natively or through :meth:`arrow_reader`.

        :meth:`duckdb_relation` can still decline a JSON file for the values it holds.
        """
        if self._duckdb_format() in ("json", "jsonl"):
            return True  # without the scan
        if self.duckdb_from() is not None:
            return True
        if self._python_only():
            return False
        detected_format, codec = self._detected()
        if (self.format_id or detected_format) not in _ARROW_FORMATS:
            return False
        return self.arrow_reader() is not None

    def duckdb_relation(
        self,
        conn: Any,
        columns: list[str] | None = None,
        *,
        shape: Shape = "records",
        rows: int | None = None,
    ) -> str | None:
        """A DuckDB ``FROM`` expression with this source's records on ``conn``, or ``None``.

        The native reader (:meth:`duckdb_from`) when DuckDB reads the format, else a new
        :meth:`arrow_reader` registered on ``conn``. DuckDB reads a registered reader once:
        such a relation serves one query (``DESCRIBE`` does not read it), and a query that
        reads it again fails with a DuckDB error, which the callers answer with the Python
        engine.

        JSON and JSON Lines are scanned first, and ``None`` is returned when DuckDB would give
        other records than the Python reader (:func:`~undatum.common.json_columns.json_relation`).

        Args:
            conn: DuckDB connection.
            columns: The only columns the query uses (top-level names), so that an Arrow
                reader reads only them; ``None`` for all.
            shape: What the records are used for; JSON records written to CSV or Parquet may
                lack keys (see :data:`~undatum.common.json_columns.Shape`).
            rows: The query uses only the first ``rows`` records; ``None`` for all.
        """
        if self._duckdb_format() in ("json", "jsonl"):
            return json_relation(conn, self.path, shape, columns=columns, rows=rows)
        relation = self.duckdb_from()
        if relation is not None:
            return relation
        reader = self.arrow_reader(columns)
        if reader is None:
            return None
        name = f"undatum_arrow_{next(_arrow_names)}"
        conn.register(name, reader)
        return name


def side_options(options: dict[str, Any] | None, side: int) -> dict[str, Any]:
    """Options for one input of a two-input command.

    The second input uses ``table2`` / ``sheet2`` / ``start_page2`` instead of the first
    input's table selection; everything else is shared.
    """
    options = dict(options or {})
    if side == 2:
        options["table"] = options.get("table2")
        options["sheet"] = options.get("sheet2")
        options["start_page"] = options.get("start_page2")
    return options


def open_source(path: str, options: dict[str, Any] | None = None) -> RowSource:
    """Return a lazy :class:`RowSource` for ``path``.

    Args:
        path: Input path or URI (``-`` has already been spooled by the CLI).
        options: Command options with reader settings.

    Returns:
        The source; iterate it for rows.
    """
    return RowSource(path, dict(options or {}))
