"""Record writers for command output files.

Commands that produce records write them through :class:`RecordSink` (streaming)
or :func:`write_records` (one call). Both delegate to iterabledata's
``open_iterable(..., mode="w")`` so every writable format and compression by
extension works. Local files are written to a temporary sibling and renamed on
success, so a failed command never leaves an empty or partial output file.
"""

from __future__ import annotations

import itertools
import logging
import os
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from typing import Any

from .errors import FormatError
from .format_names import FAST_WRITABLE, format_from_name
from .json_encoder import orjson_allowed
from .late_fields import CSV_FORMATS, Columns, header_fields, keep_late_fields
from .path_utils import is_uri

logger = logging.getLogger(__name__)

# Extensions that iterabledata detects as CSV but that must use a tab delimiter.
TAB_DELIMITED_EXTENSIONS = {"tsv", "tab"}

# Compression extensions recognised without importing codec modules.
CODEC_EXTENSIONS = {"gz", "gzip", "zst", "zstd", "bz2", "xz", "lz4", "7z", "zip", "br", "lzo", "sz"}

# Shown in "cannot be written" errors; the full list is in ``undatum formats list --writable``.
COMMON_WRITABLE_FORMATS = ["avro", "bson", "csv", "json", "jsonl", "parquet", "tsv", "yaml"]

TEMP_PREFIX = ".undatum-tmp-"


def split_codec_suffix(path: str) -> tuple[str, str | None]:
    """Split a compression suffix off ``path``: ``a.csv.gz`` -> (``a.csv``, ``gz``)."""
    name = os.path.basename(path)
    if "." in name:
        base, ext = path.rsplit(".", 1)
        if ext.lower() in CODEC_EXTENSIONS and "." in os.path.basename(base):
            return base, ext.lower()
    return path, None


def _extension(path: str) -> str:
    base, _ = split_codec_suffix(path)
    name = os.path.basename(base)
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _detect(path: str) -> Any:
    """Run iterabledata detection, turning missing codec dependencies into DependencyError."""
    from iterable.helpers.detect import detect_file_type

    try:
        return detect_file_type(path)
    except ImportError as exc:
        from .errors import DependencyError

        raise DependencyError(
            "iterabledata[compression]",
            feature=f"writing '{os.path.basename(path)}'",
            install_command='pip install "iterabledata[compression]"',
        ) from exc


def resolve_output_format(path: str, format_out: str | None = None) -> str:
    """Return the iterabledata format id for an output path.

    Args:
        path: Output file path or cloud URI.
        format_out: Explicit format id that overrides detection by extension.

    Returns:
        The format id (for example ``csv``, ``parquet``).

    Raises:
        FormatError: If the format is unknown or cannot be written.
    """
    if format_out:
        format_id = format_out.lower()
    else:
        fast = format_from_name(path)
        format_id = fast[0] if fast else ""
    # Common formats need no capability check (which imports iterabledata).
    if format_id in FAST_WRITABLE:
        return format_id

    from iterable.helpers.capabilities import supports_write

    if not format_id:
        detected = _detect(path)
        if not detected.get("success") or detected.get("datatype") is None:
            name = os.path.basename(path)
            ext = name.rsplit(".", 1)[-1] if "." in name else name
            raise FormatError(path, ext, COMMON_WRITABLE_FORMATS, output=True)
        format_id = detected["datatype"].id()

    try:
        writable = supports_write(format_id)
    except Exception:
        writable = False
    if not writable:
        raise FormatError(path, format_id, COMMON_WRITABLE_FORMATS, output=True)
    return format_id


def _is_flat_only(format_id: str) -> bool:
    """Return True when the format needs a fixed column list (CSV, TSV, ...)."""
    if format_id in ("csv", "tsv"):
        return True
    try:
        from iterable.helpers.capabilities import get_format_capabilities

        return bool(get_format_capabilities(format_id).get("flat_only"))
    except Exception:
        return False


def collect_fieldnames(records: Iterable[dict[str, Any]]) -> list[str]:
    """Return the union of record keys in first-seen order."""
    seen: dict[str, None] = {}
    for record in records:
        if isinstance(record, dict):
            for key in record:
                seen.setdefault(key, None)
    return list(seen)


def _open_writer(
    target: str, format_id: str, args: dict[str, Any], codecargs: dict[str, Any] | None = None
) -> Any:
    """Open an iterabledata writer for ``target``.

    ``open_iterable`` passes options through ``options=``, but ``CSVIterable`` reads the
    delimiter and quote character only from constructor arguments (it writes the header
    there), so CSV output with a non-default delimiter (TSV) is constructed directly.

    Args:
        target: Output path.
        format_id: Output format id (``csv``, ``tsv``, ``parquet``, ...).
        args: iterabledata writer options (``keys``, ``delimiter``, ...).
        codecargs: Compression options (``compression_level``, ...).
    """
    from iterable.helpers.detect import open_iterable

    delimiter = args.get("delimiter")
    quotechar = args.get("quotechar")
    if format_id in ("csv", "tsv") and (
        delimiter not in (None, ",") or quotechar not in (None, '"')
    ):
        from iterable.datatypes.csv import CSVIterable

        kwargs: dict[str, Any] = {
            "keys": args.get("keys"),
            "delimiter": delimiter or ",",
            "quotechar": quotechar or '"',
            "mode": "w",
            "encoding": args.get("encoding"),
        }
        codec_cls = _detect(target).get("codec")
        if codec_cls is not None:
            codec = codec_cls(filename=target, mode="w", options=dict(codecargs or {}))
            return CSVIterable(codec=codec, **kwargs)
        return CSVIterable(filename=target, **kwargs)
    return open_iterable(target, mode="w", iterableargs=args)


def _temp_sibling(path: str) -> str:
    directory = os.path.dirname(os.path.abspath(path))
    fd, target = tempfile.mkstemp(
        prefix=TEMP_PREFIX, suffix="-" + os.path.basename(path), dir=directory
    )
    os.close(fd)
    os.remove(target)
    return target


class AtomicFileTarget:
    """Stage a local output and defer publication until the caller has verified it.

    Args:
        path: Final local destination. The parent directory must already exist.
        before_commit: Optional final guard, called immediately before replacement.
    """

    def __init__(self, path: str, before_commit: Callable[[], None] | None = None):
        if is_uri(path):
            raise ValueError("AtomicFileTarget requires a local path")
        self.path = path
        self.target = _temp_sibling(path)
        self.before_commit = before_commit

    def commit(self) -> None:
        """Publish the completed stage with atomic visibility, not crash durability."""
        if self.before_commit:
            self.before_commit()
        os.replace(self.target, self.path)

    def abort(self) -> None:
        """Remove any remaining stage, including after an unsuccessful commit."""
        if os.path.lexists(self.target):
            os.unlink(self.target)

    def __enter__(self) -> AtomicFileTarget:
        return self

    def __exit__(self, *args: object) -> None:
        try:
            self.abort()
        except OSError:
            if args and args[0] is not None:
                logger.warning("Failed to clean output stage", exc_info=True)
            else:
                raise


_ARROW_FORMATS = ("parquet", "orc", "feather")


def _write_empty_arrow(path: str, format_id: str, fieldnames: list[str]) -> None:
    """Write a valid columnar file with no rows (string columns ``fieldnames``)."""
    import pyarrow as pa

    table = pa.table({name: pa.array([], type=pa.string()) for name in fieldnames})
    if format_id == "parquet":
        import pyarrow.parquet as pq

        pq.write_table(table, path)
    elif format_id == "orc":
        from pyarrow import orc

        orc.write_table(table, path)
    else:
        from pyarrow import feather

        feather.write_feather(table, path)


class RecordSink:
    """Streaming, atomic record writer for one output file.

    The writer opens lazily on the first batch, so flat formats can take their header
    from the first records when ``fieldnames`` is not given. CSV and TSV files get a column
    for every later field too (see :mod:`undatum.common.late_fields`). Use it as a context
    manager: the file is published on normal exit and discarded on an exception.

    ``columns`` gives CSV and TSV files the columns of the operation's result when
    ``fieldnames`` is not given (see :meth:`undatum.ops.base.Operation.columns`).

    Example:
        >>> with RecordSink("out.parquet") as sink:
        ...     sink.write_batch([{"a": 1}, {"a": 2}])
    """

    def __init__(
        self,
        path: str,
        fieldnames: list[str] | None = None,
        format_out: str | None = None,
        iterableargs: dict[str, Any] | None = None,
        columns: Columns | None = None,
    ):
        self.path = path
        self.format_id = resolve_output_format(path, format_out)
        self.fieldnames = list(fieldnames) if fieldnames else None
        self._columns = columns if self.format_id in CSV_FORMATS and not fieldnames else None
        self.format_out = format_out
        self.iterableargs = iterableargs or {}
        self.count = 0
        self._atomic = not is_uri(path)
        self._stage = AtomicFileTarget(path) if self._atomic else None
        self._target = self._stage.target if self._stage else path
        self._writer: Any = None

    def _args(self) -> dict[str, Any]:
        args: dict[str, Any] = {}
        if self.fieldnames:
            args["keys"] = list(self.fieldnames)
        if self.format_id == "tsv" or (
            self.format_id == "csv" and _extension(self.path) in TAB_DELIMITED_EXTENSIONS
        ):
            args["delimiter"] = "\t"
        if self.format_out:
            args["format"] = self.format_id
        args.update({k: v for k, v in self.iterableargs.items() if v is not None})
        return args

    def _open(self, path: str, keys: list[str] | None = None) -> Any:
        """Open an iterabledata writer for ``path``, with the header ``keys`` when given."""
        args = self._args()
        if keys:
            args["keys"] = keys
        with nullcontext() if orjson_allowed() else stdlib_json_encoder():
            return _open_writer(path, self.format_id, args)

    def write_batch(self, records: list[dict[str, Any]]) -> None:
        """Write a batch of records."""
        from ..utils import normalize_for_json

        if not records:
            return
        if self._writer is None:
            if self.fieldnames is None and _is_flat_only(self.format_id):
                self.fieldnames = header_fields(self._columns, collect_fieldnames(records))
            self._writer = keep_late_fields(self._open, self._target, self._columns)
        self._writer.write_bulk([normalize_for_json(record) for record in records])
        self.count += len(records)

    def close(self) -> None:
        """Finish writing and publish the file (an empty input still yields a file)."""
        if self._writer is None and self.format_id in _ARROW_FORMATS and self._atomic:
            # A columnar file needs a schema; the iterabledata writer would leave 0 bytes.
            _write_empty_arrow(self._target, self.format_id, self.fieldnames or [])
            assert self._stage is not None
            self._stage.commit()
            return
        if self._writer is None:
            self._writer = self._open(self._target, header_fields(self._columns, ()))
        self._writer.close()
        self._writer = None
        if self._stage:
            self._stage.commit()

    def abort(self) -> None:
        """Discard the output after a failure."""
        if self._writer is not None:
            try:
                getattr(self._writer, "discard", self._writer.close)()
            except Exception:  # pragma: no cover - best effort cleanup
                logger.debug("Failed to close writer for %s", self._target, exc_info=True)
            self._writer = None
        if self._stage:
            self._stage.abort()

    def __enter__(self) -> RecordSink:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, *exc: object) -> None:
        if exc_type is None:
            try:
                self.close()
            except BaseException:
                try:
                    self.abort()
                except OSError:
                    logger.warning("Failed to clean output stage", exc_info=True)
                raise
        else:
            try:
                self.abort()
            except OSError:
                logger.warning("Failed to clean output stage", exc_info=True)


def write_records(
    path: str,
    records: Iterable[dict[str, Any]],
    fieldnames: list[str] | None = None,
    format_out: str | None = None,
    iterableargs: dict[str, Any] | None = None,
    batch_size: int = 1000,
    columns: Columns | None = None,
) -> int:
    """Write records to ``path`` in the format implied by its extension.

    Args:
        path: Output file path or cloud URI.
        records: Records to write (a list or any iterable).
        fieldnames: Column order for flat formats. When omitted, a list input uses the
            union of its keys and a streaming input uses the first batch's keys. CSV and TSV
            files get the fields of later records as further columns.
        format_out: Explicit output format id.
        iterableargs: Extra writer options passed to iterabledata.
        batch_size: Number of records per ``write_bulk`` call.
        columns: Columns of CSV and TSV files (see :class:`RecordSink`).

    Returns:
        Number of records written.

    Raises:
        FormatError: If the output format cannot be written.
    """
    if fieldnames is None and isinstance(records, (list, tuple)):
        fieldnames = header_fields(columns, collect_fieldnames(records))
    with RecordSink(path, fieldnames, format_out, iterableargs, columns) as sink:
        iterator = iter(records)
        while True:
            batch = list(itertools.islice(iterator, batch_size))
            if not batch:
                break
            sink.write_batch(batch)
    return sink.count


class StdoutSink:
    """Incremental record writer for standard output.

    Text formats (``csv``, ``tsv``, ``jsonl``, ``json``) are written as batches arrive:
    the CSV/TSV header once, a JSON array opened on the first batch and closed by
    :meth:`close`. Binary formats (Parquet, ...) are refused when stdout is a terminal
    and otherwise collected in a temporary file that :meth:`close` copies to stdout.

    Args:
        fmt: Output format.
        fieldnames: CSV/TSV header; defaults to the first batch's keys. Later
            records with additional fields raise a ValidationError.
    """

    TEXT_FORMATS = ("csv", "tsv", "jsonl", "json")

    def __init__(self, fmt: str = "jsonl", fieldnames: list[str] | None = None):
        import sys

        fmt = (fmt or "jsonl").lower()
        self.fmt = "jsonl" if fmt == "ndjson" else fmt
        self.fieldnames = fieldnames
        self.count = 0
        self._stream = sys.stdout
        self._csv: Any = None
        self._binary: RecordSink | None = None
        self._tmp_path: str | None = None
        if self.fmt not in self.TEXT_FORMATS:
            if hasattr(self._stream, "isatty") and self._stream.isatty():
                from .errors import ValidationError

                raise ValidationError(
                    f"Refusing to write binary '{self.fmt}' data to a terminal; "
                    "use --output or redirect stdout",
                    field="format_out",
                )
            tmp_fd, self._tmp_path = tempfile.mkstemp(suffix=f".{self.fmt}")
            os.close(tmp_fd)
            os.remove(self._tmp_path)
            self._binary = RecordSink(self._tmp_path, fieldnames, self.fmt)

    def write_batch(self, records: Iterable[dict[str, Any]]) -> None:
        """Write a batch of records."""
        import csv
        import json

        from ..utils import normalize_for_json

        if self._binary is not None:
            batch = list(records)
            self._binary.write_batch(batch)
            self.count += len(batch)
            return
        if self.fmt in ("csv", "tsv") and self._csv is None and self.fieldnames is None:
            records = list(records)
            self.fieldnames = collect_fieldnames(records)
        stream = self._stream
        for record in records:
            record = normalize_for_json(record)
            if self.fmt in ("csv", "tsv"):
                if self._csv is None:
                    self._csv = csv.DictWriter(
                        stream,
                        fieldnames=self.fieldnames or list(record.keys()),
                        delimiter="\t" if self.fmt == "tsv" else ",",
                        lineterminator="\n",
                    )
                    self._csv.writeheader()
                extra = record.keys() - self._csv.fieldnames
                if extra:
                    from .errors import ValidationError

                    raise ValidationError(
                        f"Additional fields in {self.fmt.upper()} output: "
                        f"{', '.join(sorted(map(str, extra)))}. "
                        "Use -O jsonl or select a fixed set of fields.",
                        field="format_out",
                    )
                self._csv.writerow(record)
            elif self.fmt == "jsonl":
                stream.write(json.dumps(record, ensure_ascii=False, default=str))
                stream.write("\n")
            else:
                stream.write(",\n" if self.count else "[\n")
                stream.write(json.dumps(record, ensure_ascii=False, default=str))
            self.count += 1

    def close(self) -> int:
        """Finish the output and return the number of records written."""
        import shutil

        if self._binary is not None:
            try:
                self._binary.close()
                self._stream.flush()
                with open(self._tmp_path, "rb") as handle:  # type: ignore[arg-type]
                    shutil.copyfileobj(handle, self._stream.buffer)
                self._stream.buffer.flush()
            finally:
                self._binary = None
                if self._tmp_path and os.path.exists(self._tmp_path):
                    os.remove(self._tmp_path)
        elif self.fmt == "json":
            self._stream.write("\n]\n" if self.count else "[]\n")
        return self.count


def write_stdout(
    records: Iterable[dict[str, Any]],
    fmt: str = "jsonl",
    fieldnames: list[str] | None = None,
) -> int:
    """Stream records to standard output (see :class:`StdoutSink`).

    Args:
        records: Records to write.
        fmt: Output format.
        fieldnames: CSV/TSV header; defaults to the first record's keys.

    Returns:
        Number of records written.
    """
    sink = StdoutSink(fmt, fieldnames)
    iterator = iter(records)
    while True:
        batch = list(itertools.islice(iterator, 1000))
        if not batch:
            break
        sink.write_batch(batch)
    return sink.close()


def emit_records(
    records: Iterable[dict[str, Any]],
    to_file: str | None = None,
    fieldnames: list[str] | None = None,
    format_out: str | None = None,
    stdout_format: str | None = None,
    columns: Columns | None = None,
) -> int:
    """Write command results to ``to_file`` or, when it is empty, to stdout.

    On stdout the format is, in order: ``stdout_format``, ``format_out``, the format the
    CLI derived from ``--format-out`` or the input file (see :mod:`undatum.common.stdio`),
    and finally JSON Lines.

    Args:
        records: Records produced by a command.
        to_file: Output path; stdout is used when ``None`` or empty.
        fieldnames: Column order for flat formats.
        format_out: Explicit output format id.
        stdout_format: Format forced by the command for stdout.
        columns: Columns of CSV and TSV files (see :class:`RecordSink`).

    Returns:
        Number of records written.
    """
    from .stdio import format_out_override
    from .stdio import stdout_format as stdout_format_hint

    if to_file:
        return write_records(
            to_file,
            records,
            fieldnames=fieldnames,
            format_out=format_out or format_out_override.get(),
            columns=columns,
        )

    fmt = stdout_format or format_out or stdout_format_hint.get() or "jsonl"
    return write_stdout(records, fmt, fieldnames=fieldnames)


# DuckDB COPY options per output extension (after stripping the compression suffix).
# CSV lines end in CRLF, as the Python csv writer ends them.
_DUCKDB_COPY_FORMATS = {
    "csv": "FORMAT CSV, HEADER, NEW_LINE '\r\n'",
    "tsv": "FORMAT CSV, HEADER, DELIMITER '\t', NEW_LINE '\r\n'",
    "tab": "FORMAT CSV, HEADER, DELIMITER '\t', NEW_LINE '\r\n'",
    "jsonl": "FORMAT JSON",
    "ndjson": "FORMAT JSON",
    "json": "FORMAT JSON, ARRAY true",
    "parquet": "FORMAT PARQUET",
}
_DUCKDB_COPY_CODECS = {None: None, "gz": "gzip", "gzip": "gzip", "zst": "zstd", "zstd": "zstd"}


# DuckDB writes these as different text than the Python writers: timestamps (a space where
# isoformat() has "T"), intervals, times with a zone, decimals, 32-bit floats, UUIDs, binary.
_COPY_TEXT_UNSAFE_TYPES = (
    "TIMESTAMP",
    "INTERVAL",
    "TIME WITH TIME ZONE",
    "DECIMAL",
    "FLOAT",
    "UUID",
    "BLOB",
)
# ... in CSV also booleans (Python writes True/False), nested values and times (DuckDB
# shortens fractional seconds: "10:30:00.5" for "10:30:00.500000"). JSON has the same
# difference for times, and others that depend on the values or are nested, so JSON output
# needs json_lines_copy_query() as well.
_COPY_CSV_UNSAFE_TYPES = ("BOOLEAN", "STRUCT", "MAP", "UNION", "JSON", "TIME")
# ... and in Parquet the types DuckDB stores differently: intervals (Python: durations), UUIDs
# (Python: strings) and times with a zone (DuckDB: UTC).
_COPY_PARQUET_UNSAFE_TYPES = ("INTERVAL", "UUID", "TIME WITH TIME ZONE")
# DuckDB turns date-like JSON strings into dates and times, which may change their text.
_JSON_INFERRED_TYPES = ("DATE", "TIME")


def duckdb_copy_keeps_values(
    types: Iterable[str], out_fmt: str, *, from_json: bool = False
) -> bool:
    """Whether a DuckDB ``COPY`` of columns of ``types`` writes what the Python writer writes.

    Text outputs must have the same text, Parquet the same values when read back. For JSON and
    JSON Lines this is only a first check; :func:`json_lines_copy_query` decides.

    Args:
        types: DuckDB column types of the result.
        out_fmt: Output format id (``csv``, ``tsv``, ``jsonl``, ``json``, ``parquet``).
        from_json: The columns were read from JSON by DuckDB, which infers dates from strings
            that the Python reader keeps as strings.
    """
    text_out = out_fmt != "parquet"
    for column_type in (str(kind).upper() for kind in types):
        if from_json and column_type.startswith(_JSON_INFERRED_TYPES):
            return False
        if (text_out or from_json) and column_type.startswith(_COPY_TEXT_UNSAFE_TYPES):
            return False
        if not text_out and column_type.startswith(_COPY_PARQUET_UNSAFE_TYPES):
            return False
        if out_fmt in ("csv", "tsv", "tab") and (
            column_type.startswith(_COPY_CSV_UNSAFE_TYPES) or column_type.endswith("]")
        ):
            return False
    return True


def csv_copy_query(
    conn: Any, query: str, out_fmt: str | None, types: dict[str, str] | None = None
) -> str:
    """``query`` for a DuckDB ``COPY`` to ``out_fmt``, with empty text written as the Python
    writer writes it.

    DuckDB writes an empty string to CSV as ``""`` (and NULL as an empty field); the Python csv
    writer writes both as an empty field. For CSV and TSV, text columns become NULL when empty.

    Args:
        conn: DuckDB connection.
        query: SELECT query whose rows are written.
        out_fmt: Output format id.
        types: Column -> DuckDB type of ``query`` (read with DESCRIBE when omitted).
    """
    if out_fmt not in ("csv", "tsv", "tab"):
        return query
    if types is None:
        described = conn.execute(f"DESCRIBE {query}").fetchall()
        types = {str(row[0]): str(row[1]).upper() for row in described}
    text = [name for name, kind in types.items() if kind == "VARCHAR"]
    if not text:
        return query
    from .command_utils import quote_sql_identifier

    replaced = ", ".join(
        f"NULLIF({quote_sql_identifier(name)}, '') AS {quote_sql_identifier(name)}" for name in text
    )
    return f"SELECT * REPLACE ({replaced}) FROM ({query})"


# DuckDB column types whose JSON text is the Python writer's for every value ("NULL": a JSON
# field without values).
_JSON_SAFE_TYPES = frozenset(
    'BOOLEAN TINYINT SMALLINT INTEGER BIGINT HUGEINT UTINYINT USMALLINT UINTEGER UBIGINT "NULL"'.split()
)
# Values whose JSON text differs: DuckDB escapes these control characters with upper-case hex
# digits (\u001B), writes doubles below 1e-4 and from 1e16 on in another notation than the
# Python writer (whose notation depends on orjson), NaN and infinities by name, and infinite
# dates as such. The patterns find them in the text of nested values; one that matches other
# text only costs a second pass.
_JSON_CONTROL_PATTERN = r"[\x0B\x0E\x0F\x1A-\x1F]"
_JSON_NESTED_PATTERNS = {"DOUBLE": "nan|inf|e[+-]?[0-9]", "DATE": "infinity"}
#: Message of the DuckDB error that stops a :func:`json_lines_copy_query` at such a value.
JSON_LINES_STOP = "value needs the Python writer"
_JSON_STOP = f"error('{JSON_LINES_STOP}')"


def _json_leaf_types(kind: Any) -> set[str]:
    """Names of the scalar types in a DuckDB type; ``MAP`` when its keys are not text."""
    if kind.id in ("list", "array"):
        return _json_leaf_types(kind.children[0][1])
    if kind.id == "struct":
        return {leaf for _, child in kind.children for leaf in _json_leaf_types(child)}
    if kind.id == "map":
        key, value = (child for _, child in kind.children)
        return _json_leaf_types(value) | ({"VARCHAR"} if str(key) == "VARCHAR" else {"MAP"})
    return {str(kind)}


def _json_lines_value(column: str, kind: Any) -> str | None:
    """SQL for ``column`` that fails on a value ``COPY`` writes differently, or ``None``."""
    name = str(kind)
    if name in _JSON_SAFE_TYPES:
        return column
    if name == "DOUBLE":  # the Python writer writes NaN and infinities as null
        return (
            f"CASE WHEN {column} = 0 OR (abs({column}) >= 1e-4 AND abs({column}) < 1e16) "
            f"THEN {column} WHEN isfinite({column}) THEN {_JSON_STOP} END"
        )
    if name == "DATE":
        return f"CASE WHEN isinf({column}) THEN {_JSON_STOP} ELSE {column} END"
    leaves = _json_leaf_types(kind)
    if leaves - _JSON_SAFE_TYPES - {"VARCHAR", *_JSON_NESTED_PATTERNS}:
        return None
    patterns = [_JSON_CONTROL_PATTERN]
    patterns += [_JSON_NESTED_PATTERNS[leaf] for leaf in sorted(leaves & {"DOUBLE", "DATE"})]
    return (
        f"CASE WHEN regexp_matches(CAST({column} AS VARCHAR), '{'|'.join(patterns)}') "
        f"THEN {_JSON_STOP} ELSE {column} END"
    )


def json_lines_copy_query(conn: Any, query: str, *, from_json: bool = False) -> str | None:
    """``query`` for a DuckDB ``COPY`` to JSON Lines with exactly the Python writer's text.

    The returned query stops with a DuckDB error (:data:`JSON_LINES_STOP`) at the first value
    ``COPY`` would write as other text (rare control characters, very small and very large
    doubles, infinite dates). The records of a JSON array (``COPY ... (ARRAY true)``) have the
    same text; only the space between them differs.

    Args:
        conn: DuckDB connection.
        query: SELECT query whose rows are written.
        from_json: Decline dates, also nested ones: DuckDB read them from JSON strings that the
            Python reader keeps as they are ("31-12-2020").

    Returns:
        The checked query, or ``None`` when a column type (timestamps, decimals, ...) or name
        (repeated, or with control characters) needs the Python writer.
    """
    relation = conn.sql(query)
    names = [str(name) for name in relation.columns]
    if len({name.lower() for name in names}) != len(names):
        return None  # COPY would number them
    if any(ord(char) < 0x20 for name in names for char in name):
        return None
    columns = []
    for name, kind in zip(names, relation.types, strict=True):
        if from_json and "DATE" in _json_leaf_types(kind):
            return None
        quoted = '"' + name.replace('"', '""') + '"'
        value = _json_lines_value(quoted, kind)
        if value is None:
            return None
        columns.append(quoted if value == quoted else f"{value} AS {quoted}")
    return f"SELECT {', '.join(columns)} FROM ({query})"


@contextmanager
def stdlib_json_encoder() -> Iterator[None]:
    """Writers iterabledata opens in this block encode JSON with Python's ``json`` module.

    orjson's ``dumps()`` has memory errors that a crafted record can reach and no fixed release
    (see ``SECURITY.md``). The text is the same except for doubles below 1e-4 (``1e-05`` where
    orjson writes ``0.00001``). A writer takes its encoder when it is opened, so the block need
    not cover the writing.
    """
    from iterable.helpers import jsonbackend

    if jsonbackend.backends()["encode"] != "orjson":
        yield
        return
    jsonbackend.configure("stdlib")
    try:
        yield
    finally:
        jsonbackend.configure("auto")  # orjson was selected, which only "auto" does


def duckdb_copy_options(path: str) -> str | None:
    """Return the DuckDB ``COPY`` option string for ``path`` or ``None`` if unsupported."""
    if is_uri(path):
        return None
    _, codec_id = split_codec_suffix(path)
    if codec_id not in _DUCKDB_COPY_CODECS:
        return None
    options = _DUCKDB_COPY_FORMATS.get(_extension(path))
    if options is None:
        return None
    compression = _DUCKDB_COPY_CODECS[codec_id]
    if compression:
        if _extension(path) == "parquet":
            return None
        options += f", COMPRESSION {compression}"
    return options


def duckdb_copy_to_file(conn: Any, query: str, path: str) -> bool:
    """Write ``query`` results to ``path`` with DuckDB ``COPY`` when the format allows.

    The result is written to a temporary sibling and renamed on success. JSON Lines have the
    Python writer's text (see :func:`json_lines_copy_query`).

    Args:
        conn: Open DuckDB connection.
        query: SELECT query whose rows are written.
        path: Output path.

    Returns:
        True if the file was written, False if DuckDB cannot write this format natively, or
        these records as JSON Lines with the Python writer's text (the caller should fetch
        rows and use :func:`write_records`).
    """
    import duckdb

    options = duckdb_copy_options(path)
    if options is None:
        return False
    json_lines = _extension(path) in ("jsonl", "ndjson")
    if json_lines:
        checked = json_lines_copy_query(conn, query)
        if checked is None:
            return False
        query = checked
    else:
        query = csv_copy_query(conn, query, _extension(path))
    with AtomicFileTarget(path) as stage:
        escaped = stage.target.replace("'", "''")
        try:
            conn.execute(f"COPY ({query}) TO '{escaped}' ({options})")
        except duckdb.Error as exc:
            if not json_lines:
                raise
            # A value COPY writes differently; an unreadable input fails again when fetched.
            logger.debug("JSON Lines need the Python writer: %s", exc)
            return False
        stage.commit()
    return True
