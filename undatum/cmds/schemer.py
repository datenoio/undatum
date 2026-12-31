"""Schema generation and extraction module."""

import glob
import json
import logging
import os
import sys
import tempfile
import zipfile
from typing import IO, Any

import xxhash
import yaml
from pydantic import BaseModel

from ..ai import get_ai_service, get_fields_info
from ..common import json_text
from ..common.command_utils import (
    duckdb_can_decode,
    duckdb_read_expr,
    get_iterable_options,
    nested_keep_parents,
    python_reader_encoding,
    resolve_csv_delimiter,
)
from ..common.duckdb_config import duckdb_connection, one_thread
from ..common.engine_selector import detect_file_type, validate_engine
from ..common.errors import UndatumError, cli_guidance, exit_code_for
from ..common.format_names import format_from_name
from ..common.json_layout import json_lines_copy, needs_python_reader
from ..common.progress import progress
from ..common.schema_utils import duckdb_decompose, duckdb_to_json_schema_type
from ..common.scheme import generate_scheme_from_file
from ..common.tables import format_table
from ..constants import DUCKABLE_CODECS, DUCKABLE_FILE_TYPES
from ..io import RowSource
from ..utils import get_file_type, get_option

logger = logging.getLogger(__name__)


def get_schema_key(fields):
    """Generate hash key for schema based on field names."""
    # xxhash 4 accepts only bytes.
    return xxhash.xxh64("|".join(sorted(fields)).encode("utf8")).hexdigest()


class FieldSchema(BaseModel):
    """Schema definition for a data field."""

    name: str
    ftype: str
    is_array: bool = False
    description: str | None = None
    sem_type: str | None = None
    sem_url: str | None = None


class TableSchema(BaseModel):
    """Table schema definition."""

    key: str | None = None
    num_cols: int = -1
    num_records: int = -1
    is_flat: bool = True
    id: str | None = None
    fields: list[FieldSchema] | None = []
    description: str | None = None
    files: list[str] | None = []
    success: bool = True
    error: str | None = None


MAX_SAMPLE_SIZE = 200
DELIMITED_FILES = ["csv", "tsv"]
ANALYZER_SCHEMA_FORMATS = {"xlsx", "xls", "xml", "docx"}


def _schema_from_analyzer(
    filename: str, filetype: str, objects_limit: int, table: TableSchema
) -> TableSchema:
    """Build a TableSchema using analyzer-style processing for Excel/XML/DOCX."""
    from .analyzer import analyze

    report = analyze(filename, filetype=filetype, objects_limit=objects_limit)
    if not report.tables:
        raise UndatumError(f"No tables found in {filename}", context={"file": filename})
    src = report.tables[0]
    table.id = src.id or os.path.basename(filename)
    table.num_records = src.num_records
    table.num_cols = src.num_cols
    table.is_flat = src.is_flat
    table.fields = [
        FieldSchema(name=field.name, ftype=field.ftype, is_array=field.is_array)
        for field in (src.fields or [])
    ]
    table.key = get_schema_key([field.name for field in table.fields])
    table.success = True
    return table


def _duckdb_reads(filename: str, filetype: str, compression: str, options: dict) -> bool:
    """Whether DuckDB can read the file: its format, codec and, for CSV, text encoding."""
    if compression not in DUCKABLE_CODECS:
        return False
    if filetype in DELIMITED_FILES:
        return duckdb_can_decode(filename, compression, options.get("encoding"))
    return filetype in DUCKABLE_FILE_TYPES


def _columns_of_records(
    conn: Any, records: list[dict], filetype: str, flatten_nested: bool
) -> list[list]:
    """Field paths and DuckDB types of ``records`` read by the Python engine.

    JSON records get the types DuckDB gives a JSON file and CSV text the shared text rules, so
    a compressed file has the schema of the uncompressed one. Records of other formats keep the
    types of their values.
    """
    if filetype in ("json", "jsonl") and not flatten_nested:
        with tempfile.TemporaryDirectory(prefix="undatum-schema-") as folder:
            path = os.path.join(folder, "records.jsonl")
            with open(path, "w", encoding="utf8") as stream:
                for record in records:
                    stream.write(json.dumps(record, default=str) + "\n")
            return duckdb_decompose(path, filetype="jsonl", limit=len(records), conn=conn)

    from ..common.field_types import apply_text_types
    from ..io.arrow import records_table

    frame = records_table(records, mixed_as_text=True)
    columns = duckdb_decompose(frame=frame, limit=len(records), conn=conn)
    if filetype in DELIMITED_FILES and columns:
        conn.register("undatum_records", frame)
        apply_text_types(conn, "undatum_records", columns)
        conn.unregister("undatum_records")
    return columns


def _schema_with_python(
    conn: Any, filename: str, filetype: str, compression: str, objects_limit: int, options: dict
) -> tuple[list[list], int]:
    """Fields and record count of a file read by the Python engine.

    The fields come from the first ``objects_limit`` records; the count covers the whole file
    (-1 when the rest cannot be read).

    Raises:
        UndatumError: The file cannot be read.
        ImportError: The file's codec needs a package that is not installed.
    """
    if filetype in DELIMITED_FILES and compression != "raw" and not options.get("encoding"):
        # iterabledata before 1.2 takes compressed CSV for UTF-8
        options = {**options, "encoding": python_reader_encoding(filename, compression)}
    source = RowSource(
        filename, {**options, "keep_nested_parents": nested_keep_parents(options, False)}
    )
    records: list[dict] = []
    complete = True
    try:
        for row in source:
            if len(records) >= objects_limit:
                complete = False
                break
            records.append(row if isinstance(row, dict) else {"value": row})
    except (UndatumError, ImportError):
        raise
    except Exception as e:  # each format and codec raises its own errors
        raise UndatumError(
            f"Cannot read {filename}: {cli_guidance(str(e))}", context={"file": filename}
        ) from e
    if not records:
        return [], 0
    columns = _columns_of_records(conn, records, filetype, bool(options.get("flatten_nested")))
    if not columns and any(records):
        raise UndatumError(f"No fields found in {filename}", context={"file": filename})
    if complete:
        return columns, len(records)

    from .counter import count_records

    records.clear()  # free the sample; one thread also keeps DuckDB's memory low
    # Flattening keeps the number of records; the sample's errors are already logged.
    counted = {**options, "flatten_nested": False, "error_log": None, "duckdb_threads": 1}
    try:
        return columns, count_records(filename, counted)
    except Exception as e:  # noqa: BLE001 - the fields are useful without the count
        logger.warning(f"Could not count records: {e}")
        return columns, -1


def build_schema(
    filename: str,
    objects_limit: int = 100000,
    engine: str | None = "auto",
    filetype: str = None,
    compression: str = None,
    options: dict = None,
):
    """Build schema from file by analyzing sample of objects.

    Files DuckDB cannot read (other formats, codecs such as bz2, CSV that is not UTF-8) are read
    by the Python engine.

    Args:
        filename: Path to input file
        objects_limit: Maximum number of objects to analyze
        engine: Processing engine ('auto', 'duckdb' or 'python'); None means 'auto'
        filetype: Override file type detection
        compression: Override compression detection
        options: Optional command options (table, flatten_nested, start_page).

    Returns:
        TableSchema object with schema information

    Raises:
        UndatumError: The file does not exist, cannot be read, or not with ``engine='duckdb'``.
        ImportError: The file's codec needs a package that is not installed.
    """
    options = options or {}
    engine = validate_engine(options.get("engine") or engine)
    flatten_nested = bool(options.get("flatten_nested"))
    if flatten_nested:
        engine = "python"
    table = TableSchema(id=os.path.basename(filename))

    # Validate file exists and is readable
    from ..common.errors import FileNotFoundError, PermissionError, find_similar_files
    from ..common.path_utils import validate_file_path

    try:
        validate_file_path(filename, check_read=True)
    except FileNotFoundError as e:
        suggestions = find_similar_files(filename)
        raise FileNotFoundError(filename, suggestions) from e
    except PermissionError as e:
        raise PermissionError(filename, operation="read") from e

    try:
        # Detect file type and compression; common extensions are recognised without
        # importing iterabledata (about 0.5 s)
        named = format_from_name(filename) if filetype is None or compression is None else None
        if named is not None:
            filetype = filetype or named[0]
            compression = compression or named[1] or "raw"
        if filetype is None or compression is None:
            ftype = detect_file_type(filename)
            if ftype.get("success"):
                detected_filetype = (
                    ftype["datatype"].id()
                    if hasattr(ftype["datatype"], "id")
                    else str(ftype["datatype"])
                )
                detected_compression = (
                    ftype["codec"].id()
                    if ftype.get("codec") and hasattr(ftype["codec"], "id")
                    else (str(ftype["codec"]) if ftype.get("codec") else "raw")
                )
                if filetype is None:
                    filetype = detected_filetype
                if compression is None:
                    compression = detected_compression
            else:
                # Fallback to extension-based detection
                if filetype is None:
                    fileext = filename.rsplit(".", 1)[-1].lower()
                    filetype = fileext
                if compression is None:
                    compression = "raw"

        if filetype == "json" and needs_python_reader(filename):
            options = {**options, "format_in": None, "filetype": None}  # not of the copy
            with json_lines_copy(filename) as copy:
                found = build_schema(copy, objects_limit, engine, "jsonl", "raw", options)
            found.id = table.id
            return found

        has_table = bool(options.get("table") or options.get("sheet") or options.get("start_page"))
        if filetype in ANALYZER_SCHEMA_FORMATS and not has_table and not flatten_nested:
            return _schema_from_analyzer(filename, filetype, objects_limit, table)

        # Determine engine
        requested = engine
        if engine == "auto":
            readable = _duckdb_reads(filename, filetype, compression, options)
            engine = "duckdb" if readable else "python"
        elif engine == "duckdb" and compression not in DUCKABLE_CODECS:
            # DuckDB would take the compressed bytes for text
            raise UndatumError(
                f"DuckDB cannot read {compression} files such as {filename}. "
                "Use --engine auto or python.",
                context={"file": filename},
            )

        conn = duckdb_connection(options)
        try:
            columns_raw: list = []
            if engine == "duckdb":
                failure = None
                try:
                    read_expr = None
                    if filetype in ("csv", "tsv"):
                        read_expr = RowSource(filename, options).duckdb_from() or duckdb_read_expr(
                            filename, "csv", get_iterable_options(options)
                        )
                    read_expr = read_expr or duckdb_read_expr(
                        filename, filetype, get_iterable_options(options), rows=0
                    )
                    # One thread: the count takes about 0.1 s more per 1M records, and up to
                    # 220 MB less memory
                    count = f"select count(*) from {read_expr}"
                    with one_thread(conn):
                        table.num_records = conn.execute(count).fetchall()[0][0]
                except Exception as e:
                    failure = e
                columns_raw = duckdb_decompose(
                    filename, filetype=filetype, path="*", limit=objects_limit, conn=conn
                )
                if failure is None and table.num_records > 0 and not columns_raw:
                    failure = ValueError("no fields found")
                if failure is not None and columns_raw:
                    logger.warning(f"Could not count records: {failure}")
                elif failure is not None:
                    if requested == "duckdb":
                        raise UndatumError(
                            f"DuckDB cannot read {filename}: {failure}\n"
                            "Use --engine auto or python.",
                            context={"file": filename},
                        ) from failure
                    logger.info("schema: DuckDB cannot read %s: %s", filename, failure)
                    engine = "python"
            if engine == "python":
                logger.debug("schema: reading %s with iterabledata", filename)
                columns_raw, table.num_records = _schema_with_python(
                    conn, filename, filetype, compression, objects_limit, options
                )
        finally:
            conn.close()

        is_flat = True
        table.num_cols = len(columns_raw)
        fieldsnames = []
        for column in columns_raw:
            field = FieldSchema(name=column[0], ftype=column[1], is_array=column[2])
            fieldsnames.append(column[0])
            table.fields.append(field)
            if field.ftype == "STRUCT" or field.is_array:
                is_flat = False
            table.is_flat = is_flat
        table.key = get_schema_key(fieldsnames)
        table.success = True
        return table
    except (UndatumError, ImportError):
        raise
    except Exception as e:
        raise UndatumError(
            f"Schema extraction failed for {filename}: {cli_guidance(str(e))}",
            context={"file": filename},
            exit_code=exit_code_for(e),
        ) from e


def _format_number(num):
    """Format number with commas for readability."""
    if num is None or num == -1:
        return "N/A"
    return f"{num:,}"


def _duckdb_to_cerberus_type(duckdb_type: str, is_array: bool) -> dict:
    """Convert DuckDB type to Cerberus schema format.

    Args:
        duckdb_type: DuckDB type string (e.g., 'VARCHAR', 'BIGINT', 'DOUBLE')
        is_array: Whether the field is an array

    Returns:
        Cerberus schema dictionary for the field
    """
    type_map = {
        "VARCHAR": "string",
        "BIGINT": "integer",
        "INTEGER": "integer",
        "DOUBLE": "float",
        "FLOAT": "float",
        "BOOLEAN": "boolean",
        "DATE": "datetime",
        "TIMESTAMP": "datetime",
        "STRUCT": "dict",
        "JSON": "string",
    }

    cerberus_type = type_map.get(duckdb_type, "string")

    if is_array:
        return {"type": "list", "schema": {"type": cerberus_type}}
    else:
        return {"type": cerberus_type}


def _duckdb_to_json_schema_type(duckdb_type: str, is_array: bool) -> dict:
    """Convert DuckDB type to JSON Schema type.

    Args:
        duckdb_type: DuckDB type string
        is_array: Whether the field is an array

    Returns:
        JSON Schema type string or dict
    """
    return duckdb_to_json_schema_type(duckdb_type, is_array)


def _duckdb_to_avro_type(duckdb_type: str, is_array: bool) -> str | list:
    """Convert DuckDB type to Avro type.

    Args:
        duckdb_type: DuckDB type string
        is_array: Whether the field is an array

    Returns:
        Avro type string or array
    """
    type_map = {
        "VARCHAR": "string",
        "BIGINT": "long",
        "INTEGER": "int",
        "DOUBLE": "double",
        "FLOAT": "float",
        "BOOLEAN": "boolean",
        "DATE": "string",
        "TIMESTAMP": "string",
        "STRUCT": "record",
        "JSON": "string",
    }

    avro_type = type_map.get(duckdb_type, "string")

    if is_array:
        return {"type": "array", "items": avro_type}
    else:
        return avro_type


def _to_cerberus(table: TableSchema) -> dict:
    """Convert TableSchema to Cerberus schema format.

    Args:
        table: TableSchema object

    Returns:
        Cerberus schema dictionary
    """
    schema = {}
    for field in table.fields:
        field_schema = _duckdb_to_cerberus_type(field.ftype, field.is_array)
        if field.description:
            field_schema["description"] = field.description
        schema[field.name] = field_schema
    return schema


def _to_json_schema(table: TableSchema) -> dict:
    """Convert TableSchema to JSON Schema format.

    Args:
        table: TableSchema object

    Returns:
        JSON Schema dictionary
    """
    properties = {}
    required = []

    for field in table.fields:
        field_type = _duckdb_to_json_schema_type(field.ftype, field.is_array)
        field_schema = {"type": field_type} if isinstance(field_type, str) else field_type

        if field.description:
            field_schema["description"] = field.description

        properties[field.name] = field_schema
        # In JSON Schema, we could mark fields as required, but for now we'll make all optional
        # required.append(field.name)

    json_schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": properties,
    }

    if required:
        json_schema["required"] = required

    if table.description:
        json_schema["description"] = table.description

    return json_schema


def _to_avro(table: TableSchema) -> dict:
    """Convert TableSchema to Avro schema format.

    Args:
        table: TableSchema object

    Returns:
        Avro schema dictionary
    """
    fields = []
    for field in table.fields:
        avro_type = _duckdb_to_avro_type(field.ftype, field.is_array)
        field_def = {"name": field.name, "type": avro_type}
        if field.description:
            field_def["doc"] = field.description
        fields.append(field_def)

    avro_schema = {"type": "record", "name": table.id or "Schema", "fields": fields}

    if table.description:
        avro_schema["doc"] = table.description

    return avro_schema


def _to_parquet(table: TableSchema) -> dict:
    """Convert TableSchema to Parquet schema format.

    Note: Parquet schema is typically defined using Apache Arrow or Parquet's native format.
    This returns a simplified representation that can be used to generate Parquet schemas.

    Args:
        table: TableSchema object

    Returns:
        Dictionary representation of Parquet schema metadata
    """
    fields = []
    for field in table.fields:
        # Parquet types map similarly to Avro
        parquet_type = _duckdb_to_avro_type(field.ftype, field.is_array)
        field_def = {
            "name": field.name,
            "type": parquet_type,
            "nullable": True,  # Parquet fields are nullable by default
        }
        if field.description:
            field_def["description"] = field.description
        fields.append(field_def)

    return {
        "fields": fields,
        "metadata": {
            "description": table.description or "",
            "num_records": table.num_records,
            "num_cols": table.num_cols,
        },
    }


# --format values written by _write_schema_output (odcs as YAML, the others as JSON)
SCHEMA_FORMATS = ("cerberus", "jsonschema", "json-schema", "avro", "parquet", "odcs")


def _convert_to_format(table: TableSchema, format_name: str) -> dict:
    """Convert TableSchema to specified format.

    Args:
        table: TableSchema object
        format_name: Target format ('cerberus', 'jsonschema', 'avro', 'parquet')

    Returns:
        Schema in the specified format (dictionary)

    Raises:
        ValueError: If format is not supported
    """
    format_map = {
        "cerberus": _to_cerberus,
        "jsonschema": _to_json_schema,
        "json-schema": _to_json_schema,  # Alias
        "avro": _to_avro,
        "parquet": _to_parquet,
    }

    converter = format_map.get(format_name.lower())
    if not converter:
        raise ValueError(
            f"Unsupported format: {format_name}. Supported formats: {', '.join(format_map.keys())}"
        )

    return converter(table)


def _write_schema_output(table, options, output_stream):
    """Write schema to output stream in specified format."""
    # Check if a specific schema format is requested (cerberus, jsonschema, avro, parquet)
    schema_format = options.get("format")
    if schema_format and schema_format.lower() == "odcs":
        from ..validate.odcs import contract_from_schema

        output_stream.write(
            yaml.safe_dump(contract_from_schema(table), sort_keys=False, allow_unicode=True)
        )
        return
    if schema_format and schema_format.lower() in SCHEMA_FORMATS:
        try:
            converted_schema = _convert_to_format(table, schema_format.lower())
            # All format outputs are JSON-serializable
            json_output = json_text.dumps_pretty(converted_schema)
            output_stream.write(json_output)
            output_stream.write("\n")
            return
        except Exception as e:
            raise UndatumError(f"Schema conversion to '{schema_format}' failed: {e}") from e

    # Default output formats (yaml, json, text)
    if options.get("outtype") == "json" or (schema_format or "").lower() == "json":
        from ..common.results import SCHEMA, dumps, envelope

        output_stream.write(dumps(envelope(SCHEMA, table.model_dump())))
        output_stream.write("\n")
    elif options.get("outtype") == "yaml":
        yaml_output = yaml.dump(table.model_dump(), Dumper=yaml.Dumper)
        output_stream.write(yaml_output)
    else:
        # Text output format
        print("=" * 70, file=output_stream)
        print("SCHEMA EXTRACTION", file=output_stream)
        print("=" * 70, file=output_stream)
        print(file=output_stream)

        # Check for errors
        if not table.success:
            print("ERROR", file=output_stream)
            print("-" * 70, file=output_stream)
            print(f"Failed to extract schema: {table.error}", file=output_stream)
            return

        # File information section
        print("File Information", file=output_stream)
        print("-" * 70, file=output_stream)
        headers = ["Attribute", "Value"]
        reptable = []
        reptable.append(["Filename", str(table.id)])
        reptable.append(["Total records", _format_number(table.num_records)])
        reptable.append(["Total columns", _format_number(table.num_cols)])
        reptable.append(["Structure", "Flat" if table.is_flat else "Nested"])
        if table.key:
            reptable.append(["Schema key", table.key])
        print(format_table(reptable, headers, "grid"), file=output_stream)
        print(file=output_stream)

        # Fields section
        if table.fields:
            print("=" * 70, file=output_stream)
            print("FIELDS", file=output_stream)
            print("=" * 70, file=output_stream)
            print(file=output_stream)

            tabheaders = ["Field Name", "Type", "Is Array", "Description"]
            table_data = []
            for field in table.fields:
                desc = field.description if field.description else "-"
                table_data.append(
                    [field.name, field.ftype, "Yes" if field.is_array else "No", desc]
                )
            print(format_table(table_data, tabheaders, "grid"), file=output_stream)

            if table.description:
                print(file=output_stream)
                print("Summary:", file=output_stream)
                print("-" * 70, file=output_stream)
                desc_lines = table.description.split("\n")
                for line in desc_lines:
                    if line.strip():
                        print(f"  {line.strip()}", file=output_stream)


_SCHEMA_VALIDATE_SAMPLE = 20


def validate_inferred_schema(filename: str, options: dict | None = None) -> dict:
    """Validate rows against a schema inferred from the same source.

    Uses ``iterable.ops.schema.infer`` / ``validate``. Does not replace
    ``undatum validate`` rule packs.

    Args:
        filename: Path to the data file.
        options: Command options (table, flatten_nested, strict, trust).

    Returns:
        Report with ``valid``, ``stats``, and a capped ``invalid_sample``.
    """
    from iterable.ops import schema as schema_ops

    from ..common.command_utils import (
        apply_table_selection,
        get_iterable_options,
        iter_projected_rows,
        nested_keep_parents,
        nested_max_depth,
    )
    from ..common.s3_iterable import open_path as open_iterable

    options = options or {}
    flatten_nested = bool(options.get("flatten_nested"))
    iterableargs = apply_table_selection(filename, get_iterable_options(options))

    def _rows():
        source = open_iterable(filename, mode="r", iterableargs=iterableargs)
        try:
            yield from iter_projected_rows(
                source,
                flatten_nested,
                keep_parents=nested_keep_parents(options, False),
                max_depth=nested_max_depth(options),
            )
        finally:
            if hasattr(source, "close"):
                source.close()

    inferred_kwargs = {"flatten_nested": False, "detect_constraints": False}
    sample_size = options.get("sample_size")
    if sample_size is not None:
        inferred_kwargs["sample_size"] = int(sample_size)
    inferred = schema_ops.infer(_rows(), **inferred_kwargs)
    raw = schema_ops.validate(_rows(), inferred, strict=bool(options.get("strict")))
    sample = []
    for row, errors in raw["invalid_rows"][:_SCHEMA_VALIDATE_SAMPLE]:
        sample.append({"row": row, "errors": errors})
    stats = raw["stats"]
    return {
        "valid": stats.get("invalid", 0) == 0,
        "stats": stats,
        "invalid_sample": sample,
    }


def _write_schema_validation(report: dict, options: dict, output_stream) -> None:
    """Write a schema-validation report as JSON or text."""
    outtype = (options.get("outtype") or "").lower()
    fmt = (options.get("format") or "").lower()
    as_json = outtype == "json" or fmt == "json"
    if as_json:
        from ..common.results import SCHEMA_VALIDATION, dumps, envelope

        output_stream.write(dumps(envelope(SCHEMA_VALIDATION, report)))
        output_stream.write("\n")
        return
    stats = report.get("stats") or {}
    print("=" * 70, file=output_stream)
    print("SCHEMA VALIDATION", file=output_stream)
    print("=" * 70, file=output_stream)
    print(
        f"Valid: {stats.get('valid', 0)}  "
        f"Invalid: {stats.get('invalid', 0)}  "
        f"Total: {stats.get('total', 0)}",
        file=output_stream,
    )
    errors_by_field = stats.get("errors_by_field") or {}
    if errors_by_field:
        print(file=output_stream)
        print("Errors by field:", file=output_stream)
        for field, count in errors_by_field.items():
            print(f"  {field}: {count}", file=output_stream)
    sample = report.get("invalid_sample") or []
    if sample:
        print(file=output_stream)
        print(f"Invalid sample (up to {_SCHEMA_VALIDATE_SAMPLE}):", file=output_stream)
        for item in sample:
            print(f"  {item.get('errors')}", file=output_stream)


class Schemer:
    """Schema generation handler."""

    def __init__(self, nodates=True):
        if nodates:
            self.qd = None
        else:
            from qddate import DateParser

            self.qd = DateParser(generate=True)

    def extract_schema(self, fromfile, options):
        """Extract schema from file and output in specified format."""
        if options.get("validate"):
            report = validate_inferred_schema(fromfile, options)
            output_file = options.get("output")
            if output_file:
                with open(output_file, "w", encoding="utf8") as output_stream:
                    _write_schema_validation(report, options, output_stream)
            else:
                _write_schema_validation(report, options, sys.stdout)
            return report

        from ..common.cache import cached

        engine = get_option(options, "engine")
        table = cached(
            "schema",
            fromfile,
            options,
            lambda: build_schema(fromfile, engine=engine, options=options),
            load=TableSchema.model_validate,
            dump=lambda result: result.model_dump(),
        )

        # Apply AI documentation if requested
        if options.get("autodoc"):
            try:
                ai_service = get_ai_service(
                    provider=options.get("ai_provider"), config=options.get("ai_config")
                )
                fields = [f.name for f in table.fields]
                descriptions = get_fields_info(
                    fields, language=options.get("lang", "English"), ai_service=ai_service
                )
                for field in table.fields:
                    if field.name in descriptions:
                        field.description = descriptions[field.name]
            except Exception as e:
                logger.warning(f"Failed to generate AI documentation: {e}")
                # Continue without AI documentation

        # Determine output destination
        output_file = options.get("output")
        if output_file:
            with open(output_file, "w", encoding="utf8") as output_stream:
                _write_schema_output(table, options, output_stream)
        else:
            _write_schema_output(table, options, sys.stdout)

    def extract_schema_bulk(self, fromdir, options):
        """Extract schemas from all data files and write the schema structures."""
        files = []
        tables = {}
        failed: list[str] = []
        supported_exts = ["csv", "json", "jsonl", "parquet"]

        # Support both directory paths and glob patterns
        if os.path.isdir(fromdir):
            # Directory: find all supported files
            for ext in supported_exts:
                pattern = os.path.join(fromdir, f"*.{ext}")
                files.extend(glob.glob(pattern))
                # Also handle compressed files
                for comp in ["gz", "zstd", "zst"]:
                    pattern = os.path.join(fromdir, f"*.{ext}.{comp}")
                    files.extend(glob.glob(pattern))
        else:
            # Glob pattern: use as-is
            files.extend(glob.glob(fromdir))
            # Also try with common extensions if pattern doesn't match
            if not files:
                for ext in supported_exts:
                    pattern = f"{fromdir}.{ext}"
                    files.extend(glob.glob(pattern))
                    for comp in ["gz", "zstd", "zst"]:
                        pattern = f"{fromdir}.{ext}.{comp}"
                        files.extend(glob.glob(pattern))
        mode = options.get("mode", "distinct")
        print(f"Found {len(files)} files. Processing mode {mode}")
        if options.get("output"):
            # --output names a directory of schema files; create it like other outputs.
            os.makedirs(options["output"], exist_ok=True)

        # Initialize AI service if autodoc is enabled
        ai_service = None
        if options.get("autodoc"):
            try:
                ai_service = get_ai_service(
                    provider=options.get("ai_provider"), config=options.get("ai_config")
                )
            except Exception as e:
                logger.warning("AI descriptions skipped: %s", str(e).rstrip("."))
                options["autodoc"] = False

        engine = get_option(options, "engine")
        for filename in progress(files, desc="Extracting schemas", unit="files"):
            try:
                table = build_schema(filename, engine=engine, options=options)
                fbase = os.path.basename(filename)
                table.id = table.key

                # Apply AI documentation if requested
                if options.get("autodoc") and ai_service:
                    fields = [f.name for f in table.fields]
                    descriptions = get_fields_info(
                        fields, language=options.get("lang", "English"), ai_service=ai_service
                    )
                    for field in table.fields:
                        if field.name in descriptions:
                            field.description = descriptions[field.name]

                if mode == "distinct":
                    if table.key not in tables.keys():
                        tables[table.key] = table
                        tables[table.key].files.append(fbase)
                    else:
                        tables[table.key].files.append(fbase)
                elif mode == "perfile":
                    table.files.append(fbase)
                    if "output" in options and options["output"]:
                        # Determine file extension based on format
                        schema_format = options.get("format")
                        if schema_format and schema_format.lower() in SCHEMA_FORMATS:
                            ext = "yaml" if schema_format.lower() == "odcs" else "json"
                        elif options.get("outtype") == "json":
                            ext = "json"
                        elif options.get("outtype") == "yaml":
                            ext = "yaml"
                        else:
                            ext = "txt"
                        output_path = os.path.join(options["output"], fbase + "." + ext)
                        with open(output_path, "w", encoding="utf8") as f:
                            _write_schema_output(table, options, f)
            except Exception as e:
                logger.warning("Failed to process %s: %s", filename, e)
                failed.append(f"{filename}: {e}")
                continue
        if mode == "distinct":
            print(f"Total schemas {len(tables)}, files {len(files)}")
        elif mode == "perfile":
            print(f"Total schemas {len(files)}, files {len(files)}")
        if "output" in options and options["output"]:
            if mode == "distinct":
                print("Writing schemas")
                for table in tables.values():
                    # Determine file extension based on format
                    schema_format = options.get("format")
                    if schema_format and schema_format.lower() in SCHEMA_FORMATS:
                        ext = "yaml" if schema_format.lower() == "odcs" else "json"
                    elif options.get("outtype") == "json":
                        ext = "json"
                    elif options.get("outtype") == "yaml":
                        ext = "yaml"
                    else:
                        ext = "txt"
                    output_path = os.path.join(options["output"], table.key + "." + ext)
                    with open(output_path, "w", encoding="utf8") as f:
                        _write_schema_output(table, options, f)
        if failed:
            details = "\n".join(f"  - {item}" for item in failed[:20])
            raise UndatumError(
                f"Schema extraction failed for {len(failed)} of {len(files)} files:\n{details}"
            )

    def generate_scheme(self, fromfile, options):
        """Generate a Cerberus schema from a JSON Lines, BSON or CSV file."""
        f_type = get_file_type(fromfile) if options["format_in"] is None else options["format_in"]
        if f_type not in ["jsonl", "bson", "csv"]:
            from ..common.errors import FormatError

            raise FormatError(fromfile, str(f_type), ["jsonl", "bson", "csv"])
        infile: IO[bytes] | IO[str]
        if options["zipfile"]:
            z = zipfile.ZipFile(fromfile, mode="r")
            fnames = z.namelist()
            fnames[0]
            if f_type == "bson":
                infile = z.open(fnames[0], "rb")
            else:
                infile = z.open(fnames[0], "r")
        elif f_type == "bson":
            infile = open(fromfile, "rb")
        else:
            infile = open(fromfile, encoding=get_option(options, "encoding"))

        logger.debug("Start identifying scheme for %s", fromfile)
        scheme = generate_scheme_from_file(
            fileobj=infile,
            filetype=f_type,
            delimiter=options["delimiter"]
            or resolve_csv_delimiter({}, filename=fromfile, filetype=f_type)
            or ",",
            encoding=options["encoding"],
        )
        if options["output"]:
            with open(options["output"], "w", encoding="utf8") as f:
                f.write(json_text.dumps_pretty(scheme))
        if not options["zipfile"]:
            infile.close()
        if options["zipfile"]:
            z.close()
        else:
            print(json_text.dumps_pretty(scheme))
