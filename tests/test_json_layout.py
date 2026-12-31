"""``.json`` files that hold one object or JSON Lines: every reader finds the same records."""

from __future__ import annotations

import bz2
import gzip
import json
import lzma

import pytest
import zstandard
from typer.testing import CliRunner

from undatum.common.json_layout import json_layout
from undatum.core import app
from undatum.io import open_source

runner = CliRunner()

RECORDS = [
    {"name": "x", "value": 3, "city": "Rome"},
    {"name": "y", "value": 1, "city": "Oslo"},
    {"name": "x", "value": 2, "city": "Paris"},
]
FILES = {
    "object": json.dumps({"total": 3, "items": RECORDS}),
    "indented_object": json.dumps({"links": [1], "meta": {"q": 1}, "items": RECORDS}, indent=2),
    "lines": "".join(json.dumps(record) + "\n" for record in RECORDS),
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
        ('\n{"a": 1}\r\n\r\n{"a": 2}\r\n', "lines"),
        ('{"t": "} {"}\n{"t": 1}\n', "lines"),
        ('[{"a": 1}]', "other"),
        ('{\n "a": 1\n}\n{\n "a": 2\n}', "other"),
        ('{"a": 1}{"a": 2}', "other"),
        ("", "other"),
        # The line break between two records at the end of the block that is read first. The ids
        # keep texts of 1 MB out of the test names: GitHub needs 20 minutes for such a log line.
        *(
            pytest.param('{"a": "' + "x" * (BLOCK - n) + '"}\n{"a": 2}', "lines", id=f"block-{n}")
            for n in (8, 9, 10, 11)
        ),
        pytest.param('{\n"a": "' + "x" * (BLOCK - 10) + '"}\n{"a": 2}', "other", id="block-other"),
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


def _output(directory, monkeypatch, text, args):
    directory.mkdir(exist_ok=True)
    (directory / "in.json").write_text(text, encoding="utf8")
    monkeypatch.chdir(directory)  # results name the file
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    if args[0] == "analyze":
        return {**json.loads(result.stdout), "file_size": None}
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
