"""JSON files that are no plain array or JSON Lines: every reader finds the same records."""

from __future__ import annotations

import bz2
import gzip
import json
import lzma

import pytest
import zstandard
from typer.testing import CliRunner

from undatum.common.json_layout import json_layout
from undatum.common.s3_iterable import open_iterable
from undatum.core import app
from undatum.io import open_source

runner = CliRunner()

RECORDS = [
    {"name": "x", "value": 3, "city": "Rome"},
    {"name": "y", "value": 1, "city": "Oslo"},
    {"name": "x", "value": 2, "city": "Paris"},
]
MARK = "\ufeff"  # byte order mark
LINES = "".join(json.dumps(record) + "\n" for record in RECORDS)
INDENTED = "".join(json.dumps(record, indent=2) + "\n" for record in RECORDS)  # jq .
ADJACENT = "".join(json.dumps(record) for record in RECORDS)
FILES = {
    "object": json.dumps({"total": 3, "items": RECORDS}),
    "indented_object": json.dumps({"links": [1], "meta": {"q": 1}, "items": RECORDS}, indent=2),
    "lines": LINES,
    "indented_objects": INDENTED,
    "adjacent_objects": ADJACENT,
    "marked_array": MARK + json.dumps(RECORDS),
    "marked_object": MARK + json.dumps({"total": 3, "items": RECORDS}, indent=2),
    "marked_lines": MARK + LINES,
    "marked_indented_objects": MARK + INDENTED,
}
# In a ``.jsonl`` file every object at the root is a record.
LINES_FILES = {
    "indented_objects": INDENTED,
    "adjacent_objects": ADJACENT,
    "marked_lines": MARK + LINES,
    "marked_adjacent_objects": MARK + ADJACENT,
}
BLOCK = 1 << 20


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}', "object"),
        ('{"a": 1}\n', "object"),
        ('{"t": "} {", "items": [{"a": "}\\n{"}]}', "object"),
        ('{\n "items": [\n  {"a": 1},\n  {"a": 2}\n ]\n}\n', "object"),
        ('{"a": 1}\n{"a": 2}', "lines"),
        ('{"a": 1}\r\n\r\n{"a": 2}\r\n', "lines"),
        ('{"t": "} {"}\n{"t": 1}\n', "lines"),
        ('[{"a": 1}]', "other"),
        ('{\n "a": 1\n}\n{\n "a": 2\n}', "objects"),
        ('{\n "a": 1\n}\n{"a": 2}\n', "objects"),
        ('{"a": 1}{"a": 2}', "objects"),
        ('{"a": 1} {"a": 2}\n{"a": 3}\n', "objects"),
        ('{"t": "} {"}{"t": 1}', "objects"),
        ('{"t": "\\"} {"} {"t": 1}', "objects"),
        # DuckDB does not read these by line
        ('\n{"a": 1}\n{"a": 2}\n', "objects"),
        (MARK + '{"a": 1}\n{"a": 2}\n', "objects"),
        (MARK + '{"a": 1}', "object"),
        (MARK + '[{"a": 1}]', "other"),
        (MARK, "other"),
        ("", "other"),
        # The end of the first object at the end of the block that is read first. The ids keep
        # texts of 1 MB out of the test names: GitHub needs 20 minutes for such a log line.
        *(
            pytest.param('{"a": "' + "x" * (BLOCK - n) + end, layout, id=f"block-{layout}-{n}")
            for end, layout in (
                ('"}\n{"a": 2}', "lines"),
                ('"}{"a": 2}', "objects"),
                ('} {"}', "object"),
            )
            for n in (8, 9, 10, 11)
        ),
        pytest.param(
            '{\n"a": "' + "x" * (BLOCK - 10) + '"}\n{"a": 2}', "objects", id="block-indented"
        ),
    ],
)
def test_layout(tmp_path, text, expected):
    path = tmp_path / "in.json"
    path.write_bytes(text.encode())
    assert json_layout(str(path)) == expected


def test_layout_of_unreadable_files(tmp_path):
    broken = tmp_path / "in.json.gz"
    broken.write_bytes(b"\x1f\x8b\x08broken")
    assert json_layout(str(broken)) == "other"
    assert json_layout(str(tmp_path / "missing.json")) == "other"
    assert json_layout("s3://bucket/in.json") == "other"


@pytest.mark.parametrize("name", sorted(FILES))
@pytest.mark.parametrize(
    ("suffix", "compress"),
    [
        ("gz", gzip.compress),
        ("bz2", bz2.compress),
        ("xz", lzma.compress),
        ("zst", zstandard.ZstdCompressor().compress),
    ],
)
def test_compressed_files(tmp_path, name, suffix, compress):
    path = tmp_path / f"in.json.{suffix}"
    path.write_bytes(compress(FILES[name].encode()))
    assert list(open_source(str(path))) == RECORDS
    for engine in ("auto", "duckdb", "python"):
        result = runner.invoke(app, ["count", str(path), "--engine", engine])
        assert result.stdout.strip() == "3", engine


@pytest.mark.parametrize("block", [1, 7, 1 << 20])
@pytest.mark.parametrize("name", sorted(LINES_FILES))
def test_objects_are_read_in_blocks(tmp_path, monkeypatch, name, block):
    monkeypatch.setattr("undatum.io.json_iterable._BLOCK_CHARS", block)
    path = tmp_path / "in.jsonl"
    path.write_text(LINES_FILES[name], encoding="utf8")
    iterable = open_iterable(str(path))
    try:
        assert list(iterable) == RECORDS
        iterable.reset()
        assert iterable.read_bulk(2) == RECORDS[:2]
        assert iterable.read_bulk(2) == RECORDS[2:]
        assert iterable.read_bulk(2) == []
    finally:
        iterable.close()


def test_values_that_are_no_objects_are_read_whole(tmp_path, monkeypatch):
    monkeypatch.setattr("undatum.io.json_iterable._BLOCK_CHARS", 1)
    path = tmp_path / "in.jsonl"
    path.write_text(MARK + '{"a": 1}\n-12.5e3 null "x"[1, 2]\n17', encoding="utf8")
    assert list(open_source(str(path))) == [{"a": 1}, -12500.0, None, "x", [1, 2], 17]


@pytest.mark.parametrize("name", ["in.json", "in.jsonl"])
@pytest.mark.parametrize(
    ("text", "line", "kept"),
    [
        ('{\n "a": 1\n}\n{\n "a": x\n}\n{\n "a": 3\n}\n', 5, [1, 3]),
        ('{"a": 1}{"a": x}{"a": 3}', 1, [1, 3]),
        (MARK + '{"a": 1}\n{"a": x}\n{"a": 3}\n', 2, [1, 3]),
        (MARK + '{"a": 1}\n{"a": [2,\n{"a": 3}\n{"a": 4}\n', 4, [1, 3, 4]),
        ('{\n "a": 1\n}\n{\n "a": ', 5, [1]),
    ],
)
def test_errors_name_the_line_and_can_be_skipped(tmp_path, name, text, line, kept):
    path = tmp_path / name
    path.write_text(text, encoding="utf8")
    with pytest.raises(ValueError, match=rf"{name}:{line}: .* line {line} column"):
        list(open_source(str(path)))
    assert [row["a"] for row in open_source(str(path), {"on_error": "skip"})] == kept


COMMANDS = [
    ["analyze", "in.json", "--format-out", "json"],
    ["count", "in.json"],
    ["count", "in.json", "--where", "value > 1"],
    ["dedup", "in.json", "--key-fields", "name"],
    ["fill", "in.json", "--value", "0"],
    ["frequency", "in.json", "--fields", "name"],
    ["head", "in.json", "-n", "2"],
    ["join", "in.json", "in.json", "--on", "value"],
    ["rename", "in.json", "--map", "name:title"],
    ["schema", "in.json", "--format-out", "json"],
    ["select", "in.json", "--fields", "name,value", "--filter", "value > 1"],
    ["select", "in.json", "--where", "value > 1"],
    ["slice", "in.json", "--start", "1"],
    ["sort", "in.json", "--by", "value"],
    ["stats", "in.json", "--format-out", "json"],
    ["uniq", "in.json", "--fields", "name"],
]


def _output(directory, monkeypatch, text, args, name="in.json"):
    directory.mkdir(exist_ok=True)
    (directory / name).write_text(text, encoding="utf8")
    args = [name if arg == "in.json" else arg for arg in args]
    monkeypatch.chdir(directory)  # results name the file
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    if args[0] == "analyze":
        return {**json.loads(result.stdout), "file_size": None, "metadata": None}  # its encoding
    if args[0] == "join":  # DuckDB writes null for a field a record does not have
        text = result.stdout
        rows = json.loads(text) if text[0] == "[" else [*map(json.loads, text.splitlines())]
        return [{key: value for key, value in row.items() if value is not None} for row in rows]
    if args[0] == "stats":  # the rest of the report depends on the engine
        report = json.loads(result.stdout)
        return {key: report[key] for key in ("count", "num_fields", "fieldtypes", "fields")}
    return result.stdout


@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
@pytest.mark.parametrize("args", COMMANDS, ids=lambda args: "-".join(args[::2]))
def test_commands_find_the_records_of_an_array(tmp_path, monkeypatch, args, engine):
    monkeypatch.setenv("UNDATUM_CACHE", "0")
    args = [*args, "--engine", engine]
    expected = _output(tmp_path / "array", monkeypatch, json.dumps(RECORDS), args)
    for name, text in FILES.items():
        assert _output(tmp_path / name, monkeypatch, text, args) == expected, name


@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
@pytest.mark.parametrize("args", COMMANDS, ids=lambda args: "-".join(args[::2]))
def test_commands_find_the_records_of_json_lines(tmp_path, monkeypatch, args, engine):
    monkeypatch.setenv("UNDATUM_CACHE", "0")
    args = [*args, "--engine", engine]
    expected = _output(tmp_path / "lines", monkeypatch, LINES, args, "in.jsonl")
    for name, text in LINES_FILES.items():
        assert _output(tmp_path / name, monkeypatch, text, args, "in.jsonl") == expected, name


@pytest.mark.parametrize("name", sorted(FILES))
def test_sql_queries_the_records(tmp_path, name):
    from undatum.tools import query_sql

    path = tmp_path / "in.json"
    path.write_text(FILES[name], encoding="utf8")
    query = "SELECT name, sum(value) AS total FROM data GROUP BY name ORDER BY name"
    expected = [{"name": "x", "total": 5}, {"name": "y", "total": 1}]
    result = runner.invoke(app, ["sql", query, str(path)])
    assert [json.loads(line) for line in result.stdout.splitlines()] == expected
    assert query_sql(str(path), query)["data"]["rows"] == expected


@pytest.mark.parametrize("name", sorted(FILES))
def test_data_api_serves_the_records(tmp_path, name):
    testclient = pytest.importorskip("fastapi.testclient")
    from undatum.cmds.api import _infer_fields
    from undatum.cmds.api_app import build_api_app

    path = tmp_path / "in.json"
    path.write_text(FILES[name], encoding="utf8")
    fields = _infer_fields(str(path), "json")
    assert [field["name"] for field in fields] == ["name", "value", "city"]
    resource = {"name": "rows", "path": str(path), "format": "json", "fields": fields}
    client = testclient.TestClient(build_api_app({"resources": [resource]}))
    assert [row["value"] for row in client.get("/rows").json()["data"]] == [3, 1, 2]


def test_schema_of_an_object_keeps_the_file_name(tmp_path):
    from undatum.cmds.schemer import build_schema

    path = tmp_path / "in.json"
    path.write_text(FILES["object"], encoding="utf8")
    table = build_schema(str(path))
    assert (table.id, table.num_records) == ("in.json", 3)
