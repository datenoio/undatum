"""DuckDB ``COPY`` writes what the Python writer writes, for every type it is used for."""

from __future__ import annotations

import gzip
from unittest import mock

import duckdb
import pytest
import zstandard

from undatum.common import writer
from undatum.common.writer import duckdb_copy_keeps_values
from undatum.io import RowSource
from undatum.ops.runner import write_query

# One value per DuckDB type; each query also has a NULL row.
VALUES = {
    "date": "DATE '2020-01-02'",
    "time": "TIME '10:30:00'",
    "time_fraction": "TIME '10:30:00.5'",
    "timestamp": "TIMESTAMP '2020-01-02 10:30:00'",
    "timestamp_fraction": "TIMESTAMP '2020-01-02 10:30:00.5'",
    "timetz": "TIMETZ '10:30:00+03'",
    "interval": "INTERVAL 3 DAY",
    "decimal": "1.50::DECIMAL(10,2)",
    "float": "1.1::FLOAT",
    "double": "1.1::DOUBLE",
    "bigint": "42::BIGINT",
    "hugeint": "42::HUGEINT",
    "boolean": "true",
    "uuid": "'6f1e0c4e-1c3a-4d7e-9a2b-1b2c3d4e5f60'::UUID",
    "blob": "'\\xAA'::BLOB",
    "list": "[1, 2]",
    "struct": "{'a': 1}",
    "varchar": "'x,\"y\"'",
}

# More values for JSON Lines, whose text is compared.
JSON_VALUES = {
    **VALUES,
    "varchar_escapes": "'Écrit 日本 😀 / ' || chr(9) || chr(10) || chr(1) || chr(127) || chr(8232)",
    "date_far": "DATE '12020-01-02'",
    "list_text": "['é', NULL, 'a\"b']",
    "struct_nested": "{'a': [{'d': DATE '2020-01-02', 'x': 1.5::DOUBLE}], 'é b': NULL::BIGINT}",
    "map": "MAP {'k': 1, 'é': 2}",
    "map_number": "MAP {1: 'x'}",
    "list_timestamp": "[TIMESTAMP '2020-01-02 10:30:00']",
    "json": "'{\"a\": 1}'::JSON",
}

# Types COPY writes to JSON Lines; the others need the Python writer.
JSON_LINES_COPY = {
    "date",
    "date_far",
    "double",
    "bigint",
    "hugeint",
    "boolean",
    "list",
    "list_text",
    "struct",
    "struct_nested",
    "map",
    "varchar",
    "varchar_escapes",
}


def _write_both(tmp_path, expr: str, fmt: str):
    query = f"SELECT {expr} AS v, 1 AS n UNION ALL SELECT NULL, 2 ORDER BY n"
    return _write_query_both(tmp_path, duckdb.connect(), query, fmt)


def _write_query_both(tmp_path, conn, query: str, fmt: str):
    types = [str(row[1]) for row in conn.sql(f"DESCRIBE {query}").fetchall()]
    copied, written = tmp_path / f"copy.{fmt}", tmp_path / f"python.{fmt}"
    used_copy = write_query(conn, query, str(copied)) == -1
    with mock.patch.object(writer, "duckdb_copy_to_file", lambda *args: False):
        write_query(conn, query, str(written))
    return types, used_copy, copied, written


@pytest.mark.parametrize("fmt", ["csv", "parquet"])
@pytest.mark.parametrize("name", sorted(VALUES))
def test_copy_only_where_values_match(tmp_path, name, fmt):
    types, used_copy, copied, written = _write_both(tmp_path, VALUES[name], fmt)
    assert used_copy == duckdb_copy_keeps_values(types, fmt)
    if not used_copy:
        return
    if fmt == "csv":
        assert copied.read_bytes() == written.read_bytes()
    else:
        read = RowSource(str(copied), {"engine": "python"})
        expected = RowSource(str(written), {"engine": "python"})
        assert [dict(r) for r in read] == [dict(r) for r in expected]


def test_dates_and_timestamps_use_copy_where_they_can():
    assert duckdb_copy_keeps_values(["DATE", "BIGINT", "VARCHAR"], "csv")
    assert duckdb_copy_keeps_values(["TIMESTAMP", "DATE", "TIME"], "parquet")
    assert not duckdb_copy_keeps_values(["TIMESTAMP"], "csv")
    assert not duckdb_copy_keeps_values(["UUID"], "parquet")
    assert not duckdb_copy_keeps_values(["DATE"], "parquet", from_json=True)


@pytest.mark.parametrize("name", sorted(JSON_VALUES))
def test_json_lines_text_is_the_python_writers(tmp_path, name):
    _, used_copy, copied, written = _write_both(tmp_path, JSON_VALUES[name], "jsonl")
    assert used_copy == (name in JSON_LINES_COPY)
    assert copied.read_bytes() == written.read_bytes()


@pytest.mark.parametrize(
    "expr",
    [
        "chr(27) || '[1m'",  # \u001B in DuckDB, \u001b in Python
        "['a', chr(11)]",
        "MAP {'a' || chr(31): 1}",
        "1e-5::DOUBLE",
        "-1.5e16::DOUBLE",
        "[1e300::DOUBLE]",
        "['nan'::DOUBLE]",
        "{'a': 'infinity'::DATE}",
        "'-infinity'::DATE",
    ],
)
def test_values_copy_writes_differently_use_the_python_writer(tmp_path, expr):
    # The value is in the last of many rows: COPY has written most of the file when it stops.
    query = f"SELECT i, CASE WHEN i = 49999 THEN {expr} END AS v FROM range(50000) t(i) ORDER BY i"
    _, used_copy, copied, written = _write_query_both(tmp_path, duckdb.connect(), query, "jsonl")
    assert not used_copy
    assert copied.read_bytes() == written.read_bytes()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["copy.jsonl", "python.jsonl"]


def test_json_lines_doubles_have_the_python_writers_text(tmp_path):
    query = """
        SELECT v FROM (
            SELECT (hash(i) % 2000001 - 1000000.0) / 10.0 ** (i % 7) AS v FROM range(20000) t(i)
            UNION ALL SELECT (hash(i) / 2.0 ** 64) * 10.0 ** (i % 20 - 3) FROM range(20000) t(i)
            UNION ALL VALUES (0.0), (-0.0), (1e-4), (9999999999999998.0), (0.1 + 0.2::DOUBLE),
                ('nan'::DOUBLE), ('inf'::DOUBLE), ('-inf'::DOUBLE)
        ) WHERE v = 0 OR NOT isfinite(v) OR abs(v) BETWEEN 1e-4 AND 9999999999999998.0
    """
    _, used_copy, copied, written = _write_query_both(tmp_path, duckdb.connect(), query, "jsonl")
    assert used_copy
    assert copied.read_bytes() == written.read_bytes()
    assert copied.read_text().splitlines()[-1] == '{"v":null}'


@pytest.mark.parametrize("suffix", ["jsonl", "ndjson", "jsonl.gz", "jsonl.zst"])
def test_json_lines_extensions_use_copy(tmp_path, suffix):
    query = "SELECT i, 'é' || i AS s FROM range(1000) t(i)"
    _, used_copy, copied, written = _write_query_both(tmp_path, duckdb.connect(), query, suffix)
    assert used_copy
    assert _plain(copied) == _plain(written)


def _plain(path) -> bytes:
    data = path.read_bytes()
    if path.name.endswith(".gz"):
        return gzip.decompress(data)
    if path.name.endswith(".zst"):
        with zstandard.ZstdDecompressor().stream_reader(data) as reader:
            return reader.read()
    return data


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1 AS a, 2 AS a",  # one key in Python, "a" and "a_1" in DuckDB
        'SELECT 1 AS a, 2 AS "A"',
        'SELECT 1 AS "a\x1b"',
        "SELECT 1 AS a, 'x' AS \" a\"",
        'SELECT 1 AS "a""b\\é"',
    ],
)
def test_json_lines_names(tmp_path, query):
    _, _, copied, written = _write_query_both(tmp_path, duckdb.connect(), query, "jsonl")
    assert copied.read_bytes() == written.read_bytes()


def test_json_lines_field_without_values(tmp_path):
    source = tmp_path / "in.jsonl"
    source.write_text('{"a":1,"b":null}\n{"a":2,"b":null}\n', encoding="utf8")
    query = f"SELECT * FROM read_json_auto('{source}')"
    types, used_copy, copied, written = _write_query_both(
        tmp_path, duckdb.connect(), query, "jsonl"
    )
    assert types[1] == '"NULL"'
    assert used_copy
    assert copied.read_bytes() == written.read_bytes() == source.read_bytes()


def test_json_lines_without_records(tmp_path):
    query = "SELECT 1 AS a WHERE false"
    _, used_copy, copied, written = _write_query_both(tmp_path, duckdb.connect(), query, "jsonl")
    assert used_copy
    assert copied.read_bytes() == written.read_bytes() == b""


def test_json_arrays_use_the_python_writer(tmp_path):
    # COPY writes one record per line, iterabledata the whole array in one line.
    _, used_copy, _, written = _write_both(tmp_path, "'x'", "json")
    assert not used_copy
    assert written.read_text() == '[{"v":"x","n":1},{"v":null,"n":2}]'
