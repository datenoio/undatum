"""File format conversion module."""

import functools
import logging
import os
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Any

from .. import constants
from ..common.chunked_io import chunked_reader
from ..common.command_utils import (
    apply_table_selection,
    get_iterable_options,
    parse_column_list,
    parse_row_range,
    resolve_csv_delimiter,
    validate_codec_profile,
    validate_write_mode,
)
from ..common.errors import (
    ConversionError,
    FileNotFoundError,
    FormatError,
    PermissionError,
    ValidationError,
    find_similar_files,
)
from ..common.format_names import FAST_CODECS, FAST_FORMATS, FAST_WRITABLE
from ..common.late_fields import CSV_FORMATS, keep_late_fields
from ..common.parallel import parallel_process_chunks
from ..common.parallel_workers import transform_convert_chunk
from ..common.path_utils import validate_file_path
from ..common.progress import is_tty, wrap_iterable
from ..utils import get_file_type, get_option

logger = logging.getLogger(__name__)

# Preferred order for suggesting writable conversion targets. The list is
# filtered against iterabledata's actual write capabilities at runtime so the
# suggestions can never contradict the read-only check below.
_PREFERRED_WRITABLE_FORMATS = ["csv", "jsonl", "json", "parquet", "orc", "avro", "bson"]


@functools.cache
def _writable_format_suggestions() -> list[str]:
    """Return the preferred writable formats that iterabledata can actually write.

    Falls back to the full preferred list if capability reporting is unavailable. Called
    only for error messages: the capability probe imports every iterabledata format.
    """
    try:
        from iterable.helpers.capabilities import supports_write
    except Exception:  # noqa: BLE001 - capabilities unavailable: use static list
        return list(_PREFERRED_WRITABLE_FORMATS)
    writable = []
    for fmt in _PREFERRED_WRITABLE_FORMATS:
        try:
            if supports_write(fmt) is not False:
                writable.append(fmt)
        except Exception:  # noqa: BLE001 - unknown format: skip it
            continue
    return writable or list(_PREFERRED_WRITABLE_FORMATS)


# Formats that report as writable but require an externally-supplied schema or
# message class to serialize (e.g. a compiled protobuf message). They cannot be
# used as generic conversion targets, so we fail fast with an actionable error
# instead of surfacing the engine's "requires '<x>' parameter" error. Keys are
# resolved output format ids/extensions; values name the required input.
_SCHEMA_REQUIRED_FORMATS: dict[str, str] = {
    "pb": "a compiled protobuf message class (message_class)",
    "protobuf": "a compiled protobuf message class (message_class)",
    "capnp": "a Cap'n Proto schema (schema_file and schema_name)",
    "thrift": "a generated Thrift struct class (struct_class)",
}


def _native_bulk_pair(format_in: str | None, format_out: str | None) -> bool:
    """Return True when iterabledata can convert between the formats in batches.

    As in ``iterable.convert.batch``, the reader needs ``read_batches`` and the writer
    ``write_batch``, or ``read_arrow_batches`` and ``write_arrow_batch``. ORC and Lance decide
    per file whether they take part, so the methods are enough. The capability flags
    ``native_bulk_read``/``native_bulk_write`` only say that a format has its own
    ``read_bulk``/``write_bulk`` (CSV and JSON Lines have since iterabledata 1.1).
    """
    if not format_in or not format_out:
        return False
    try:
        import importlib

        from iterable.helpers.detect import DATATYPE_REGISTRY

        reader, writer = (
            getattr(importlib.import_module(module), name)
            for module, name in (
                DATATYPE_REGISTRY[str(fmt).lower()] for fmt in (format_in, format_out)
            )
        )
    except Exception:  # noqa: BLE001 - unknown format or missing optional backend
        return False

    def has(cls: Any, method: str) -> bool:
        return callable(getattr(cls, method, None))

    return (has(reader, "read_batches") and has(writer, "write_batch")) or (
        has(reader, "read_arrow_batches") and has(writer, "write_arrow_batch")
    )


# Returned by Converter._try_duckdb_convert: use iterabledata, but write JSON without orjson.
_STDLIB_JSON = object()


def _skip_duckdb_convert(options: dict) -> bool:
    """DuckDB COPY cannot honor table/sheet, column selection, codec profiles, compression level, CSV quotechar, Parquet row-group size, or nested values as text."""
    if options.get("flatten"):
        return True
    if options.get("table") or options.get("sheet"):
        return True
    if options.get("columns") or options.get("row_range"):
        return True
    if options.get("native_batch") is True:
        return True
    if options.get("profile"):
        return True
    if options.get("level") is not None:
        return True
    if options.get("write_mode"):
        return True
    if options.get("row_group_size") is not None:
        return True
    on_error = options.get("on_error")
    if on_error and str(on_error).strip().lower() in ("skip", "warn"):
        return True
    if options.get("error_log"):
        return True
    if options.get("quotechar"):
        return True
    return False


def _filter_bulk_convert_kwargs(bulk_convert_fn, convert_kwargs: dict) -> dict:
    """Drop convert-only kwargs that the installed iterabledata bulk_convert rejects.

    ``iterable.convert.convert`` accepts ``use_native_batch`` / ``selection`` /
    ``strict_native``; ``bulk_convert`` in iterabledata 1.0.21 does not. Filter
    by signature so newer engines pick the flags up automatically.
    """
    import inspect

    params = inspect.signature(bulk_convert_fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return convert_kwargs
    return {key: value for key, value in convert_kwargs.items() if key in params}


DEFAULT_BATCH_SIZE = 50000
LOW_MEMORY_BATCH_SIZE = 5000
DEFAULT_HEADERS_DETECT_LIMIT = 1000

_DEPRECATED_CONVERT_OPTIONS: dict[str, Any] = {
    "skip_end_rows": 0,
    "fields": None,
    "zipfile": False,
}


def df_to_pyorc_schema(df):
    """Build a pyorc schema from the column types of a pandas dataframe."""
    struct_schema = []
    for k, v in df.dtypes.to_dict().items():
        v = str(v)
        if v == "float64":
            struct_schema.append(f"{k}:float")
        elif v == "float32":
            struct_schema.append(f"{k}:float")
        elif v.startswith("datetime64"):
            struct_schema.append(f"{k}:timestamp")
        elif v == "int32":
            struct_schema.append(f"{k}:int")
        elif v == "int64":
            struct_schema.append(f"{k}:int")
        else:
            struct_schema.append(f"{k}:string")
    return struct_schema


def etree_to_dict(t, prefix_strip=True):
    """Convert XML element tree to dictionary."""
    tag = t.tag if not prefix_strip else t.tag.rsplit("}", 1)[-1]
    d = {tag: {} if t.attrib else None}
    children = list(t)
    if children:
        dd = defaultdict(list)
        for dc in map(etree_to_dict, children):
            for k, v in dc.items():
                if prefix_strip:
                    # Remove XML namespace prefix (e.g., '{http://...}tagname' -> 'tagname')
                    k = k.rsplit("}", 1)[-1]
                dd[k].append(v)
        d = {tag: {k: v[0] if len(v) == 1 else v for k, v in dd.items()}}
    if t.attrib:
        d[tag].update(("@" + k.rsplit("}", 1)[-1], v) for k, v in t.attrib.items())
    if t.text:
        text = t.text.strip()
        if children or t.attrib:
            tag = tag.rsplit("}", 1)[-1]
            if text:
                d[tag]["#text"] = text
        else:
            d[tag] = text
    return d


def _is_flat(item):
    """Check if dictionary item is flat (no nested structures)."""
    for _k, v in item.items():
        if isinstance(v, (dict, tuple, list)):
            return False
    return True


def express_analyze_jsonl(filename, itemlimit=100):
    """Quickly analyze JSONL file structure."""
    import orjson

    isflat = True
    n = 0
    keys = set()
    with open(filename, encoding="utf8") as f:
        for line in f:
            n += 1
            if n > itemlimit:
                break
            record = orjson.loads(line)
            if isflat:
                if not _is_flat(record):
                    isflat = False
            if len(keys) == 0:
                keys = set(record.keys())
            else:
                keys = keys.union(set(record.keys()))
    keys = list(keys)
    keys.sort()
    return {"isflat": isflat, "keys": keys}


def _with_header(iterableargs: dict, keys: list[str] | None) -> dict:
    """Writer options with the header ``keys``; without a header the writer finds it."""
    options = {**iterableargs, "keys": keys or iterableargs.get("keys")}
    return options if options["keys"] else {k: v for k, v in options.items() if k != "keys"}


def _is_flat_output(tofile, options: dict) -> bool:
    """Whether the output format holds only flat records (CSV, TSV, ...)."""
    from iterable.helpers.detect import is_flat

    fmt = Converter._resolve_output_format(tofile, options)
    return bool(fmt) and is_flat(filetype=fmt)


# Outputs that hold more than the records of one conversion, or more than one file: databases
# (convert adds a table to an existing one), table directories and Shapefiles.
_CONTAINER_FORMATS = frozenset(
    "db sqlite ddb duckdb ducklake delta iceberg hudi lance paimon zarr gpkg geopackage "
    "shp shapefile".split()
)


@contextmanager
def _staged_output(tofile, options: dict, *, atomic: bool = False) -> Iterator[str]:
    """The path to write ``tofile`` to: a temporary sibling, renamed when the block succeeds.

    A failed conversion leaves no file, and an older output file stays as it was. Remote
    outputs and :data:`_CONTAINER_FORMATS` are written in place; ``atomic`` (``--atomic``)
    stages the latter too.
    """
    from ..common.path_utils import is_uri
    from ..common.writer import AtomicFileTarget

    target = str(tofile)
    container = Converter._resolve_output_format(target, options) in _CONTAINER_FORMATS
    if is_uri(target) or (container and not atomic):
        yield target
        return
    with AtomicFileTarget(target) as stage:
        yield stage.target
        if os.path.lexists(stage.target):
            stage.commit()


def _raise_write_errors(result, tofile) -> None:
    """Fail when iterabledata reported records it could not write (it only logs them)."""
    errors = getattr(result, "errors", None) or []
    if not errors:
        return
    rows_in, rows_out = getattr(result, "rows_in", 0), getattr(result, "rows_out", 0)
    lost = (
        f"{rows_in - rows_out:,} of {rows_in:,} records were not written; "
        if rows_out < rows_in
        else ""
    )
    raise ConversionError(
        f"Converting to {tofile} failed: {lost}{str(errors[0]).rstrip('.')}.",
        context={"output": str(tofile), "errors": len(errors)},
    )


def make_flat(item):
    """Flatten nested structures in dictionary by converting to strings."""
    result = {}
    for k, v in item.items():
        if isinstance(v, (tuple, list, dict)):
            result[k] = str(v)
        else:
            result[k] = v
    return result


def _warn_deprecated_convert_options(options: dict) -> None:
    """Warn when legacy convert flags are set but not supported by the engine."""
    for key, default in _DEPRECATED_CONVERT_OPTIONS.items():
        value = options.get(key)
        if value not in (None, default):
            logger.warning(
                "Option '%s' is deprecated for convert and has no effect with the "
                "iterabledata engine",
                key,
            )


def _format_bytes(num_bytes: int | None) -> str:
    if num_bytes is None:
        return ""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


@dataclass
class CopyResult:
    """Metrics of a conversion DuckDB wrote, with the fields of iterabledata's ``ConversionResult``.

    iterabledata's class is not used: importing ``iterable.types`` imports the whole package
    (about 0.3 s), which the DuckDB path does not need otherwise.
    """

    rows_in: int
    rows_out: int
    elapsed_seconds: float
    bytes_read: int | None = None
    bytes_written: int | None = None
    errors: list[Exception] = field(default_factory=list)


def format_conversion_summary(result) -> str:
    """Format a one-line summary from iterabledata's ConversionResult."""
    parts = [f"Converted {result.rows_out:,} rows in {result.elapsed_seconds:.1f}s"]
    if result.bytes_written:
        parts.append(f"({_format_bytes(result.bytes_written)} written)")
    if result.errors:
        parts.append(f"({len(result.errors)} errors)")
    return " ".join(parts)


def format_bulk_conversion_summary(result) -> str:
    """Format a one-line summary from iterabledata's BulkConversionResult."""
    parts = [
        f"Bulk converted {result.successful_files}/{result.total_files} files",
        f"({result.total_rows_out:,} rows in {result.total_elapsed_seconds:.1f}s)",
    ]
    if result.failed_files:
        parts.append(f"({result.failed_files} failed)")
    return " ".join(parts)


class Converter:
    """File format converter handler."""

    def __init__(self, batch_size=DEFAULT_BATCH_SIZE):
        self.batch_size = batch_size

    @staticmethod
    def _resolve_output_format(tofile, options: dict) -> str | None:
        """Determine the output data format id from the target path or options.

        Strips a trailing compression-codec extension (e.g. ``.gz``) so that
        ``out.csv.gz`` resolves to ``csv``.
        """
        fmt = options.get("format_out")
        if fmt:
            return fmt.lower()
        basename = str(tofile).rsplit("/", 1)[-1]
        parts = basename.split(".")
        last = parts[-1].lower()
        # Common extensions are known without iterabledata's codec list (an import of ~0.5 s)
        if len(parts) >= 2 and (
            last in FAST_CODECS
            or (last not in FAST_FORMATS and last in constants.COMPRESSED_FILE_TYPES)
        ):
            parts = parts[:-1]
        if len(parts) >= 2:
            return parts[-1].lower()
        return None

    def _check_output_schema_required(self, tofile, options: dict) -> None:
        """Raise a clear error when the output format needs an external schema.

        Some formats (protobuf, Cap'n Proto, Thrift) report as writable but
        cannot serialize plain records without a compiled schema/message class,
        so they are not valid generic conversion targets.
        """
        out_fmt = self._resolve_output_format(tofile, options)
        if not out_fmt:
            return
        requirement = _SCHEMA_REQUIRED_FORMATS.get(out_fmt)
        if requirement is not None:
            raise ValidationError(
                f"Output format '{out_fmt}' requires {requirement} and cannot be used as a "
                f"generic conversion target. Convert to a self-describing format instead.",
                field="output",
                suggestions=[
                    f for f in _writable_format_suggestions() if f not in _SCHEMA_REQUIRED_FORMATS
                ],
            )

    def _convert_partitioned(self, fromfile: str, tofile: str, options: dict) -> None:
        """Write ``fromfile`` as a Hive-partitioned directory ``tofile``."""
        from ..common.writer import resolve_output_format
        from ..io import RowSource
        from ..io.partition import (
            DEFAULT_MAX_OPEN_FILES,
            PartitionedWriter,
            check_output_directory,
            duckdb_partitioned_copy,
        )
        from ..ops import compose_sql, get_operation
        from ..ops.expr import where_steps

        fields = [f.strip() for f in str(options["partition_by"]).split(",") if f.strip()]
        max_open = int(get_option(options, "max_open_files") or DEFAULT_MAX_OPEN_FILES)
        if "://" not in fromfile:
            validate_file_path(fromfile, check_read=True)
        check_output_directory(tofile)
        source = RowSource(fromfile, options)
        format_out = (get_option(options, "format_out") or source.format_id or "").lower()
        if not format_out:
            raise ValidationError(
                "--partition-by needs --format-out when the input format is unknown",
                field="format_out",
            )
        resolve_output_format(f"part.{format_out}", format_out)
        steps = [(get_operation(name), cfg) for name, cfg in where_steps(options)]

        # Native readers only: partitioning queries the input twice, and an Arrow reader
        # (RowSource.duckdb_relation) can be read once.
        if (get_option(options, "engine") or "auto") != "python" and (
            source.duckdb_from(rows=0) is not None
        ):
            import duckdb

            from ..common.duckdb_config import duckdb_connection
            from ..common.json_columns import output_shape

            conn = duckdb_connection(options)
            try:
                relation = source.duckdb_relation(conn, shape=output_shape(format_out))
                query = f"SELECT * FROM {relation}" if relation is not None else None
                if relation is not None and steps:
                    query = compose_sql(conn, relation, steps)
                if query and duckdb_partitioned_copy(
                    conn, query, tofile, fields, format_out, max_open
                ):
                    logger.debug("convert: partitioned with DuckDB into %s", tofile)
                    return
            except duckdb.Error as exc:
                logger.warning("DuckDB partitioning failed, using the Python engine: %s", exc)
            finally:
                conn.close()

        rows: Any = source
        for op, cfg in steps:
            rows = op.apply(rows, cfg)
        writer = PartitionedWriter(tofile, fields, format_out, max_open_files=max_open)
        count = writer.write_all(rows)
        logger.debug("convert: %d records into %d partition files", count, len(writer.files))

    def _check_output_writable(self, tofile, options: dict) -> None:
        """Raise a clear error when the output format is read-only.

        Uses iterabledata's capability reporting so undatum fails fast with an
        actionable message instead of a cryptic engine error.

        Parquet is treated as writable when ``pyarrow`` is importable, even if
        iterabledata's capability probe reports False (common when pyarrow was
        missing at probe time). DuckDB can also write Parquet via COPY.
        """
        out_fmt = self._resolve_output_format(tofile, options)
        if not out_fmt:
            return
        if out_fmt in FAST_WRITABLE and out_fmt != "parquet":
            # Known writable without the capability probe, which imports every format
            return
        if out_fmt == "parquet":
            import importlib.util

            if importlib.util.find_spec("pyarrow") is not None:
                return
            from ..common.errors import DependencyError

            raise DependencyError(
                "pyarrow",
                feature="Parquet write",
                install_command="pip install pyarrow",
            )
        try:
            from iterable.helpers.capabilities import supports_write

            writable = supports_write(out_fmt)
        except Exception:  # noqa: BLE001 - unknown format: let the engine decide
            return
        if writable is False:
            raise ValidationError(
                f"Output format '{out_fmt}' is read-only; undatum can read it but cannot "
                f"write to it.",
                field="output",
                suggestions=_writable_format_suggestions(),
            )

    def _build_convert_kwargs(
        self, options: dict, limit, fromfile: str | None = None, tofile: str | None = None
    ) -> dict:
        """Translate undatum convert options into iterabledata convert kwargs."""
        iterableargs = apply_table_selection(fromfile, get_iterable_options(options))
        toiterableargs: dict = {}

        format_in = options.get("format_in")
        format_out = options.get("format_out")
        if format_in:
            iterableargs["format"] = str(format_in).lower()
        if format_out:
            toiterableargs["format"] = str(format_out).lower()

        compression = options.get("compression")
        if compression:
            toiterableargs["compression"] = compression

        profile = validate_codec_profile(options.get("profile"))
        write_mode = validate_write_mode(options.get("write_mode"))
        if write_mode:
            toiterableargs["write_mode"] = write_mode
        row_group_size = options.get("row_group_size")
        if row_group_size is not None:
            try:
                row_group_size = int(row_group_size)
            except (TypeError, ValueError) as exc:
                raise ValidationError(
                    f"row_group_size must be a positive integer, got {row_group_size!r}.",
                    field="row_group_size",
                ) from exc
            if row_group_size < 1:
                raise ValidationError(
                    f"row_group_size must be a positive integer, got {row_group_size!r}.",
                    field="row_group_size",
                )
            toiterableargs["row_group_size"] = row_group_size

        filetype = iterableargs.get("format") or (get_file_type(fromfile) if fromfile else None)
        delimiter = resolve_csv_delimiter(iterableargs, filename=fromfile, filetype=filetype)
        if delimiter:
            # Input dialect only: the output delimiter follows the output format.
            iterableargs["delimiter"] = delimiter
        quotechar = iterableargs.get("quotechar")
        if quotechar:
            toiterableargs["quotechar"] = quotechar

        # Flat outputs (CSV, TSV, ...) hold nested values as text, as the other commands write
        # them; without flattening iterabledata names the columns by dotted paths but writes the
        # nested rows, which fail.
        is_flatten = bool(get_option(options, "flatten")) or (
            tofile is not None and _is_flat_output(tofile, options)
        )
        show_progress = get_option(options, "progress")
        if show_progress is None:
            show_progress = True
        # Progress goes to stderr and only makes sense in a terminal.
        show_progress = bool(show_progress) and is_tty()

        scan_limit = options.get("scan_limit")
        if scan_limit is None:
            scan_limit = limit if limit is not None else DEFAULT_HEADERS_DETECT_LIMIT
        if tofile is not None and self._resolve_output_format(tofile, options) in CSV_FORMATS:
            # The writer finds the columns as it goes, in the order of the input (see
            # late_fields); a scan would sort them and miss the fields of later records.
            scan_limit = 0
        batch_size = options.get("batch_size", self.batch_size)
        if options.get("low_memory") and (
            options.get("batch_size") is None or batch_size == self.batch_size == DEFAULT_BATCH_SIZE
        ):
            # Prefer smaller batches unless the user explicitly set batch_size.
            if options.get("batch_size") is None:
                batch_size = LOW_MEMORY_BATCH_SIZE

        columns = parse_column_list(options.get("columns"))
        row_range = parse_row_range(options.get("row_range"))
        table_name = iterableargs.get("table")
        selection = None
        if columns or row_range or table_name:
            selection = {}
            if columns:
                selection["columns"] = columns
            if row_range:
                selection["row_range"] = row_range
            if table_name:
                selection["table"] = table_name

        use_native_batch = self._resolve_native_batch(
            options, fromfile, tofile, selection is not None
        )
        if use_native_batch and batch_size:
            selection = dict(selection or {})
            selection["batch_size"] = int(batch_size)

        kwargs = {
            "iterableargs": iterableargs,
            "toiterableargs": toiterableargs,
            "scan_limit": scan_limit,
            "batch_size": batch_size,
            "is_flatten": is_flatten,
            "silent": not show_progress,
            "show_progress": show_progress,
            "atomic": bool(options.get("atomic", False)),
            "use_native_batch": use_native_batch,
            "strict_native": bool(options.get("strict_native", False)),
            "use_totals": bool(options.get("use_totals", False)),
        }
        if selection:
            kwargs["selection"] = selection
        codecargs: dict = {}
        if profile:
            codecargs["profile"] = profile
        level = options.get("level")
        if level is not None:
            codecargs["compression_level"] = int(level)
        if codecargs:
            kwargs["codecargs"] = codecargs
        return kwargs

    @staticmethod
    def _resolve_native_batch(
        options: dict,
        fromfile: str | None,
        tofile: str | None,
        has_selection: bool,
    ) -> bool:
        """Decide whether to request iterabledata's native batch convert path."""
        explicit = options.get("native_batch")
        if explicit is True:
            return True
        if explicit is False:
            return False
        if has_selection:
            return True
        if not options.get("low_memory"):
            return False
        in_fmt = options.get("format_in") or (get_file_type(fromfile) if fromfile else None)
        out_fmt = options.get("format_out") or (
            Converter._resolve_output_format(tofile, options) if tofile else None
        )
        return _native_bulk_pair(in_fmt, out_fmt)

    @staticmethod
    @contextmanager
    def _with_undatum_io(
        options: dict, stdlib_json: bool = False
    ) -> Iterator[Callable[[Callable], Callable]]:
        """Open the files of iterable.convert as the other commands do.

        Spreadsheets are read with fastexcel, and outputs keep the fields that only later
        records have (see :mod:`undatum.common.late_fields`). With ``stdlib_json``, JSON is
        written without orjson (see :func:`~undatum.common.writer.stdlib_json_encoder`).

        CSV dialect options and writer codec options go to ``convert`` itself
        (``iterableargs``, ``toiterableargs``, ``tocodecargs``; iterabledata 1.1).

        Yields:
            A wrapper for ``convert`` functions that publishes the output file only when all
            records were written (see :func:`_staged_output`). iterabledata's bulk conversion
            uses it for each file.
        """
        import iterable.convert.core as convert_core

        from ..common.s3_iterable import _open_spreadsheet
        from ..common.writer import stdlib_json_encoder

        open_file, convert_file = convert_core.open_iterable, convert_core.convert
        stage = threading.local()  # bulk conversion runs convert() in several threads

        def open_iterable(*args, **kwargs):
            if kwargs.get("mode") == "w":
                iterableargs = dict(kwargs.pop("iterableargs", None) or {})

                def open_writer(path, keys=None):
                    return open_file(
                        path, *args[1:], iterableargs=_with_header(iterableargs, keys), **kwargs
                    )

                with stdlib_json_encoder() if stdlib_json else nullcontext():
                    return keep_late_fields(open_writer, getattr(stage, "path", None) or args[0])
            spreadsheet = _open_spreadsheet(args, kwargs)
            return spreadsheet if spreadsheet is not None else open_file(*args, **kwargs)

        def staged(convert):
            def run(fromfile, tofile, *, atomic=False, **kwargs):
                with _staged_output(tofile, options, atomic=atomic) as stage.path:
                    result = convert(fromfile, tofile, **kwargs)
                    _raise_write_errors(result, tofile)
                return result

            return run

        convert_core.open_iterable = open_iterable
        convert_core.convert = staged(convert_file)
        try:
            yield staged
        finally:
            convert_core.open_iterable, convert_core.convert = open_file, convert_file

    def _try_duckdb_convert(self, fromfile, tofile, options: dict):
        """Convert with one DuckDB ``COPY`` when DuckDB reads the input and writes the output.

        Covers CSV/TSV, JSON, JSON Lines and Parquet in and out (plain, gzip or zstd). The
        records equal the Python engine's: CSV values stay text and empty CSV fields stay
        empty strings, and JSON is read with types that keep every value. Inputs whose values
        DuckDB would write differently use the Python engine: for JSON and JSON Lines output
        when a record would have other text (see :func:`json_lines_copy_query`), for other
        formats with ``--engine auto`` (see :func:`duckdb_copy_keeps_values`).

        Returns:
            :class:`CopyResult` when DuckDB wrote ``tofile``, ``None`` to use the
            iterabledata path, or :data:`_STDLIB_JSON` to use it without orjson: DuckDB reads
            the input but the JSON output needs the Python engine.
        """
        import time

        import duckdb

        from ..common.duckdb_config import duckdb_connection
        from ..common.engine_selector import validate_engine
        from ..common.json_columns import output_shape
        from ..common.writer import (
            JSON_LINES_STOP,
            AtomicFileTarget,
            csv_copy_query,
            duckdb_copy_keeps_values,
            duckdb_copy_options,
            json_lines_copy_query,
            resolve_output_format,
        )
        from ..io import RowSource

        start = time.time()

        engine = validate_engine(get_option(options, "engine"))
        target = str(tofile)
        copy_options = duckdb_copy_options(target)
        if engine == "python" or copy_options is None:
            return None
        out_fmt = resolve_output_format(target, get_option(options, "format_out"))
        if out_fmt != resolve_output_format(target):
            return None  # --format-out differs from the extension COPY would write
        source = RowSource(fromfile, options)
        if not source.duckdb_readable():
            return None
        # A conversion streams: one thread keeps memory bounded (about 100-150 MB for millions
        # of rows) and is nearly as fast, since COPY preserves the input order.
        conn = duckdb_connection(options, "row")
        # The values of the input decide whether DuckDB writes JSON, so a crafted file could
        # choose the Python engine: keep its records away from orjson.
        json_out = out_fmt in ("json", "jsonl")
        fallback = _STDLIB_JSON if json_out else None
        try:
            relation = source.duckdb_relation(conn, shape=output_shape(out_fmt))
            if relation is None:
                logger.debug("convert: DuckDB cannot keep every value of the input")
                return fallback
            select = f"SELECT * FROM {relation}"
            from_json = source.format_id in ("json", "jsonl")
            query = None
            if json_out:
                query = json_lines_copy_query(conn, select, from_json=from_json)
            else:
                described = conn.execute(f"DESCRIBE {select}").fetchall()
                types = {str(row[0]): str(row[1]).upper() for row in described}
                if engine != "auto" or duckdb_copy_keeps_values(
                    types.values(), out_fmt or "", from_json=from_json
                ):
                    # Empty CSV fields are empty strings, which CSV output writes as the
                    # Python writer
                    query = csv_copy_query(conn, select, out_fmt, types)
            if query is None:
                logger.debug("convert: column types need the Python writer")
                return fallback
            with AtomicFileTarget(target) as stage:
                escaped = stage.target.replace("'", "''")
                copied = conn.execute(f"COPY ({query}) TO '{escaped}' ({copy_options})").fetchall()
                stage.commit()
        except duckdb.Error as exc:
            # Records fetched from DuckDB would not do instead: its JSON values are strings.
            if JSON_LINES_STOP in str(exc):
                logger.debug("convert: a value needs the Python writer")
            else:
                logger.warning("DuckDB convert failed, using the Python engine: %s", exc)
            return fallback
        finally:
            conn.close()
        rows = int(copied[0][0]) if copied else 0
        logger.info("convert: written by DuckDB (%s -> %s)", source.format_id, out_fmt)
        return CopyResult(
            rows_in=rows,
            rows_out=rows,
            elapsed_seconds=time.time() - start,
            bytes_written=os.path.getsize(target),
        )

    def convert(self, fromfile, tofile, options=None, limit=DEFAULT_HEADERS_DETECT_LIMIT):
        """Convert a file (or cloud/DB source) to another format.

        Delegates to iterabledata's ``iterable.convert.convert``, which performs
        schema scanning, batched streaming writes, optional flattening, progress
        reporting, atomic local writes, and native cloud (s3/gs/az) handling.
        Friendly errors for missing files and unsupported formats are preserved.

        CSV/TSV, JSON, JSON Lines and Parquet inputs and outputs are written with one DuckDB
        ``COPY`` (same records as the Python engine); ``--engine python`` forces iterabledata.

        Args:
            fromfile: Path or URI of the input source.
            tofile: Path or URI of the output file.
            options: Dictionary of conversion options (encoding, delimiter, etc.).
            limit: Maximum records to sample for schema detection.

        Returns:
            iterabledata ``ConversionResult`` with row/byte metrics, or a
            :class:`CopyResult` with the same fields when DuckDB wrote the output.

        Raises:
            FileNotFoundError: If a local input file does not exist.
            PermissionError: If a local file cannot be read.
            FormatError: If the input format is not supported.
        """
        if options is None:
            options = {}

        _warn_deprecated_convert_options(options)

        if get_option(options, "partition_by"):
            return self._convert_partitioned(fromfile, tofile, options)

        # Fail fast with an actionable message if the output format is read-only
        # or requires an external schema (protobuf/capnp/thrift).
        self._check_output_writable(tofile, options)
        self._check_output_schema_required(tofile, options)

        # Validate local input files; cloud/DB URIs are validated by the engine.
        if "://" not in fromfile:
            try:
                validate_file_path(fromfile, check_read=True)
            except FileNotFoundError as e:
                suggestions = find_similar_files(fromfile)
                raise FileNotFoundError(fromfile, suggestions) from e
            except PermissionError as e:
                raise PermissionError(fromfile, operation="read") from e

        from ..ops.expr import where_steps

        steps = where_steps(options)
        if steps:
            # --where / --add: one DuckDB query (or batched expressions) into any format.
            from ..io import RowSource
            from ..ops import run_steps

            run_steps(
                steps,
                RowSource(fromfile, options),
                tofile,
                engine=get_option(options, "engine") or "auto",
                format_out=get_option(options, "format_out"),
            )
            return None

        stdlib_json = False
        if "://" not in fromfile and not _skip_duckdb_convert(options):
            result = self._try_duckdb_convert(fromfile, tofile, options)
            if result is _STDLIB_JSON:
                stdlib_json = True
            elif result is not None:
                if options.get("summary", True):
                    logger.info(format_conversion_summary(result))
                return result

        convert_kwargs = self._build_convert_kwargs(
            options, limit, fromfile=fromfile, tofile=tofile
        )
        codecargs = convert_kwargs.pop("codecargs", None)
        threads = get_option(options, "threads")
        # Process-pool path for single-file Python/iterable engine only.
        # Skip cloud/DB URIs and DuckDB (already handled above).
        if (
            threads
            and int(threads) > 1
            and "://" not in fromfile
            and "://" not in str(tofile)
            and (get_option(options, "engine") or "auto") != "duckdb"
            and not convert_kwargs.get("use_native_batch")
        ):
            try:
                with _staged_output(tofile, options, atomic=convert_kwargs["atomic"]) as target:
                    result = self._convert_python_parallel(
                        fromfile,
                        tofile,
                        convert_kwargs,
                        int(threads),
                        options,
                        codecargs=codecargs,
                        target=target,
                        stdlib_json=stdlib_json,
                    )
                if options.get("summary", True):
                    logger.info(format_conversion_summary(result))
                return result
            except Exception as e:
                logger.warning(
                    "Parallel convert failed (%s); falling back to sequential iterable path",
                    e,
                )

        from iterable.convert import convert as iterable_convert

        try:
            with self._with_undatum_io(options, stdlib_json) as staged:
                result = staged(iterable_convert)(
                    fromfile, tofile, tocodecargs=codecargs, **convert_kwargs
                )
        except (FileNotFoundError, PermissionError, FormatError, ConversionError):
            raise
        except Exception as e:
            if isinstance(e.__cause__, ConversionError):
                raise e.__cause__ from None  # iterabledata wraps errors of the writer
            # Surface a helpful error when the input format is not supported.
            file_type = get_file_type(fromfile)
            if file_type is None or file_type not in constants.SUPPORTED_FILE_TYPES:
                raise FormatError(fromfile, file_type, constants.SUPPORTED_FILE_TYPES) from e
            # Actionable hint when Parquet support is missing
            if "pyarrow" in str(e).lower() or "parquet" in str(e).lower():
                try:
                    import pyarrow  # noqa: F401
                except ImportError as import_err:
                    from ..common.errors import DependencyError

                    raise DependencyError(
                        "pyarrow",
                        feature="Parquet read/write",
                        install_command="pip install pyarrow",
                    ) from import_err
            raise

        if options.get("summary", True):
            logger.info(format_conversion_summary(result))
        return result

    def _convert_python_parallel(
        self,
        fromfile: str,
        tofile: str,
        convert_kwargs: dict,
        threads: int,
        options: dict,
        codecargs: dict | None = None,
        target: str | None = None,
        stdlib_json: bool = False,
    ):
        """Convert via process-pool chunk transforms with ordered writes.

        Reads and writes stay on the main process; CPU-bound flatten/pad work
        runs in worker processes. Record order is preserved. ``target`` is the path to write
        instead of ``tofile`` (see :func:`_staged_output`).
        """
        from iterable.helpers.detect import is_flat
        from iterable.helpers.utils import dict_generator, make_flat
        from iterable.types import ConversionResult

        from ..common.s3_iterable import open_path as open_iterable
        from ..common.writer import stdlib_json_encoder

        start = time.time()
        iterableargs = dict(convert_kwargs.get("iterableargs") or {})
        toiterableargs = dict(convert_kwargs.get("toiterableargs") or {})
        scan_limit = convert_kwargs.get("scan_limit")
        batch_size = int(convert_kwargs.get("batch_size") or self.batch_size)
        is_flatten = bool(convert_kwargs.get("is_flatten"))
        show_progress = bool(convert_kwargs.get("show_progress", True))
        silent = bool(convert_kwargs.get("silent", False))

        # Smaller in-flight window under low-memory mode.
        window_factor = 1 if options.get("low_memory") else 2
        max_in_flight = max(threads * window_factor, threads)

        source_engine = iterableargs.pop("engine", "internal")

        def reopen_source():
            return open_iterable(
                fromfile, mode="r", engine=source_engine, iterableargs=iterableargs
            )

        it_in = reopen_source()
        it_out = None
        rows_in = 0
        rows_out = 0
        try:
            keys: list[str] = []
            is_flat_output = is_flat(tofile)
            if is_flat_output and scan_limit != 0:
                key_set: set[str] = set()
                n = 0
                for item in it_in:
                    if scan_limit is not None and n >= scan_limit:
                        break
                    n += 1
                    if is_flatten:
                        key_set.update(make_flat(item).keys())
                    else:
                        for path in dict_generator(item):
                            key_set.add(".".join(path[:-1]))
                keys = sorted(key_set)
                try:
                    it_in.reset()
                except NotImplementedError:
                    it_in.close()
                    it_in = reopen_source()

            out_args: dict[str, Any] = {"keys": keys, **toiterableargs}
            with stdlib_json_encoder() if stdlib_json else nullcontext():
                it_out = keep_late_fields(
                    lambda path, header=None: open_iterable(
                        path,
                        mode="w",
                        iterableargs=_with_header(out_args, header),
                        codecargs=codecargs,
                    ),
                    target or tofile,
                )

            records = wrap_iterable(
                it_in,
                desc="Converting",
                unit="rows",
                show_progress=show_progress and not silent,
            )
            chunks = chunked_reader(records, chunk_size=batch_size)

            def _payload_chunks():
                for chunk in chunks:
                    yield (list(chunk), keys, is_flatten)

            for processed in parallel_process_chunks(
                transform_convert_chunk,
                _payload_chunks(),
                num_threads=threads,
                use_processes=True,
                preserve_order=True,
                max_in_flight=max_in_flight,
            ):
                if not processed:
                    continue
                it_out.write_bulk(processed)
                rows_in += len(processed)
                rows_out += len(processed)

            # Closing can still write (and fail), so it comes before the output is published.
            writer, it_out = it_out, None
            writer.close()
        finally:
            if it_out is not None:
                try:
                    getattr(it_out, "discard", it_out.close)()
                except Exception:  # noqa: BLE001
                    pass
            try:
                it_in.close()
            except Exception:  # noqa: BLE001
                pass

        logger.info(
            "convert: completed via parallel Python path (%d workers, %d rows)",
            threads,
            rows_out,
        )
        return ConversionResult(
            rows_in=rows_in,
            rows_out=rows_out,
            elapsed_seconds=time.time() - start,
        )

    def bulk_convert(self, source, dest, options=None, to_ext=None, parallel=None):
        """Convert many files (directory or glob) via iterabledata's bulk_convert.

        Args:
            source: Directory path or glob pattern of input files.
            dest: Output directory.
            options: Conversion options (same as :meth:`convert`). Use
                ``filename_pattern`` for bulk output names with ``{name}``,
                ``{stem}``, and ``{ext}``.
            to_ext: Target extension (e.g. ``"parquet"``); falls back to the
                ``format_out`` option.
            parallel: Force parallel execution; defaults to True when a thread
                count is supplied via options.

        Returns:
            iterabledata ``BulkConversionResult``.

        Raises:
            ValidationError: If no target extension can be determined.
        """
        if options is None:
            options = {}

        _warn_deprecated_convert_options(options)

        target_ext = to_ext or options.get("format_out")
        if not target_ext:
            raise ValidationError(
                "Bulk conversion requires a target extension (use --to-ext or --format-out).",
                field="output",
                suggestions=_writable_format_suggestions(),
            )

        # Fail fast if the requested target format is read-only or schema-required.
        self._check_output_writable(f"x.{target_ext}", {})
        self._check_output_schema_required(f"x.{target_ext}", {})

        from iterable.convert import bulk_convert as iterable_bulk_convert

        convert_kwargs = self._build_convert_kwargs(
            options, DEFAULT_HEADERS_DETECT_LIMIT, fromfile=source, tofile=f"x.{target_ext}"
        )
        codecargs = convert_kwargs.pop("codecargs", None)
        convert_kwargs = _filter_bulk_convert_kwargs(iterable_bulk_convert, convert_kwargs)
        threads = get_option(options, "threads")
        use_parallel = parallel if parallel is not None else bool(threads)

        logger.info("Bulk mode: converting %s -> %s (target: .%s)", source, dest, target_ext)
        pattern = options.get("filename_pattern") or None
        with self._with_undatum_io(options):
            result = iterable_bulk_convert(
                source,
                dest,
                to_ext=target_ext,
                pattern=pattern,
                parallel=use_parallel,
                workers=threads if threads else None,
                tocodecargs=codecargs,
                **convert_kwargs,
            )
        failed = [item for item in result.file_results if item.error is not None]
        if failed:
            raise ConversionError(
                f"{len(failed)} of {result.total_files} files were not converted; "
                f"{failed[0].source_file}: {failed[0].error}",
                context={"failed": [item.source_file for item in failed]},
            )
        if options.get("summary", True):
            logger.info(format_bulk_conversion_summary(result))
        return result
