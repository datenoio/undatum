"""CSV files with one column: both engines skip empty lines, whatever the line ends."""

from __future__ import annotations

import csv
import gzip
import io
import json

import duckdb
import pytest
from typer.testing import CliRunner

from undatum.common.command_utils import duckdb_csv_text_expr, duckdb_read_csv_expr
from undatum.core import app
from undatum.io import RowSource

runner = CliRunner()

ENGINES = ("auto", "duckdb", "python")

# File text -> the values of its records.
FILES = {
    "lf": ("name\nx\ny\nz\n", ["x", "y", "z"]),
    "crlf": ("name\r\nx\r\ny\r\nz\r\n", ["x", "y", "z"]),
    "cr": ("name\rx\ry\rz\r", ["x", "y", "z"]),
    "cr_cr_lf": ("name\r\r\nx\r\r\ny\r\r\n", ["x", "y"]),
    "mixed": ("name\r\nx\ny\rz\r\r\nw\r\n", ["x", "y", "z", "w"]),
    "no_final_line_end": ("name\r\nx\r\ny", ["x", "y"]),
    "empty_lines_lf": ("name\n\nx\n\n\ny\n\n", ["x", "y"]),
    "empty_lines_crlf": ("name\r\n\r\nx\r\n\r\n\r\ny\r\n\r\n", ["x", "y"]),
    "quoted_line_ends": (
        'name\r\n"x\r\ny"\r\n"a\n\nb"\r\n"\r\n"\r\n"\n"\r\nz\r\n',
        ["x\r\ny", "a\n\nb", "\r\n", "\n", "z"],
    ),
    "spaces": ("name\r\n  \r\nx\r\n", ["  ", "x"]),
    "only_header": ("name\r\n", []),
    "only_header_no_line_end": ("name", []),
    "only_header_and_empty_lines": ("name\r\n\r\n\r\n", []),
}
# A quoted empty field is a record; an empty line is not.
QUOTED_EMPTY = 'name\r\nx\r\n""\r\n\r\ny\r\n'


def _write(tmp_path, text, name="data.csv"):
    data = text.encode("utf8")
    if name.endswith(".gz"):
        data = gzip.compress(data)
    elif name.endswith(".zst"):
        data = pytest.importorskip("zstandard").compress(data)
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _cli(*args):
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.stdout


def _duckdb_rows(path):
    relation = RowSource(path).duckdb_from()
    assert relation is not None
    return [value for (value,) in duckdb.sql(f"SELECT * FROM {relation}").fetchall()]


def _csv_values(data):
    rows = csv.reader(io.StringIO(data.decode("utf8"), newline=""))
    return [row[0] for row in list(rows)[1:] if row]


@pytest.mark.parametrize("extension", ["csv", "csv.gz", "csv.zst", "tsv"])
@pytest.mark.parametrize("name", list(FILES))
def test_duckdb_reads_the_records_of_the_python_reader(tmp_path, name, extension):
    text, values = FILES[name]
    path = _write(tmp_path, text, f"data.{extension}")
    assert _duckdb_rows(path) == values
    assert [record["name"] for record in RowSource(path)] == values


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("name", list(FILES))
def test_commands_return_the_records(tmp_path, name, engine):
    text, values = FILES[name]
    path = _write(tmp_path, text)
    records = [{"name": value} for value in values]

    assert _cli("count", "-e", engine, path).strip() == str(len(values))
    head = _cli("head", "-n", "100", "-e", engine, "-O", "jsonl", path)
    assert [json.loads(line) for line in head.splitlines()] == records

    out = tmp_path / "out.jsonl"
    _cli("convert", "-e", engine, path, str(out))
    assert [json.loads(line) for line in out.read_text(encoding="utf8").splitlines()] == records
    out = tmp_path / "out.csv"
    _cli("convert", "-e", engine, path, str(out))
    assert _csv_values(out.read_bytes()) == values

    stats = json.loads(_cli("stats", "-e", engine, "--format-out", "json", path))
    assert stats["count"] == len(values)
    if values:
        field = stats["debug"]["fielddata"]["name"]
        lengths = [len(value) for value in values]
        assert (field["total"], field["n_uniq"]) == (len(values), len(set(values)))
        assert (field["minlen"], field["maxlen"]) == (min(lengths), max(lengths))


@pytest.mark.parametrize("engine", ENGINES)
def test_quoted_empty_field_is_a_record(tmp_path, engine):
    path = _write(tmp_path, QUOTED_EMPTY)
    assert _cli("count", "-e", engine, path).strip() == "3"
    assert json.loads(_cli("stats", "-e", engine, "--format-out", "json", path))["count"] == 3
    # CSV output keeps it: an empty line would not be a record for the next reader.
    out = tmp_path / "out.csv"
    _cli("convert", "-e", engine, path, str(out))
    assert out.read_bytes() == b'name\r\nx\r\n""\r\ny\r\n'
    assert _cli("count", "-e", engine, str(out)).strip() == "3"


def test_profiles_count_empty_fields_as_missing(tmp_path):
    path = _write(tmp_path, QUOTED_EMPTY)
    expr = duckdb_csv_text_expr(path)
    assert duckdb.sql(f"SELECT * FROM {expr}").fetchall() == [("x",), (None,), ("y",)]


def test_values_are_never_taken_for_null(tmp_path):
    path = _write(tmp_path, 'name\r\nNULL\r\n\\n\r\nchr(10)\r\n"NULL"\r\n"\n"\r\n')
    assert _duckdb_rows(path) == ["NULL", "\\n", "chr(10)", "NULL", "\n"]


def test_long_row_with_an_empty_first_field_is_a_record(tmp_path):
    path = _write(tmp_path, "name\r\n,extra\r\nx\r\n")
    assert _duckdb_rows(path) == ["", "x"]


@pytest.mark.parametrize("header", [' na"me ', "it's"])
@pytest.mark.parametrize("empty_strings", [True, False])
def test_header_is_kept_as_written(tmp_path, header, empty_strings):
    path = _write(tmp_path, "header\r\nx\r\n")
    expr = duckdb_read_csv_expr(path, ",", header=[header], empty_strings=empty_strings)
    result = duckdb.sql(f"SELECT * FROM {expr}")
    assert result.columns == [header]
    assert result.fetchall() == [("x",)]


def test_empty_lines_with_two_columns(tmp_path):
    path = _write(tmp_path, "a,b\r\n1,2\r\n\r\n,\r\n3,4\r\n")
    result = duckdb.sql(f"SELECT * FROM {RowSource(path).duckdb_from()}")
    assert result.fetchall() == [("1", "2"), ("", ""), ("3", "4")]


def test_number_column_with_null_is_written_as_the_python_writer_does(tmp_path):
    path = _write(tmp_path, '{"n": 1}\n{"n": null}\n{"n": 3}\n', "data.jsonl")
    outputs = {}
    for engine in ENGINES:
        out = tmp_path / f"{engine}.csv"
        _cli("convert", "-e", engine, path, str(out))
        outputs[engine] = out.read_bytes()
    assert set(outputs.values()) == {b'n\r\n1\r\n""\r\n3\r\n'}


@pytest.mark.parametrize("engine", ENGINES)
def test_partitions_with_one_column_keep_empty_fields(tmp_path, engine):
    path = _write(tmp_path, 'key,name\r\na,x\r\na,""\r\nb,\r\n')
    out = tmp_path / "parts"
    _cli("convert", "-e", engine, "--partition-by", "key", "--format-out", "csv", path, str(out))
    values = {
        directory.name: [
            value for part in directory.iterdir() for value in _csv_values(part.read_bytes())
        ]
        for directory in out.iterdir()
    }
    assert values == {"key=a": ["x", ""], "key=b": [""]}
