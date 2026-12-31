"""Both engines produce the same records for every operation with a DuckDB form."""

from __future__ import annotations

import csv
import datetime
import gzip
import json
from unittest import mock

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import zstandard

from undatum.common import writer
from undatum.io import open_source
from undatum.ops import (
    DedupConfig,
    FillConfig,
    HeadConfig,
    RenameConfig,
    ReplaceConfig,
    ReverseConfig,
    SearchConfig,
    SelectConfig,
    SliceConfig,
    WhereConfig,
    run,
)
from undatum.ops.base import REGISTRY, Operation

ROWS = [
    {"id": "1", "name": "Alice", "note": "foo bar", "city name": "Berlin", "q": 'say "hi"'},
    {"id": "2", "name": "", "note": "", "city name": "Paris", "q": "a,b"},
    {"id": "3", "name": "Écrit", "note": "Foo FOO foo", "city name": "", "q": ""},
    {"id": "4", "name": "Dave", "note": "x.y*z", "city name": "Rome", "q": "naïve"},
    # Duplicates for dedup: a repeated record and repeated keys.
    {"id": "2", "name": "", "note": "", "city name": "Paris", "q": "a,b"},
    {"id": "5", "name": "Alice", "note": "", "city name": "", "q": "x"},
]

CASES = [
    ("rename", RenameConfig(mapping={"name": "full name", "id": "key"})),
    ("rename", RenameConfig(pattern=r"\s+", replacement="_")),
    ("fill", FillConfig(fields=("name", "note"), value="N/A")),
    ("fill", FillConfig(value="-")),
    ("fill", FillConfig(fields=("missing",), value="z")),
    ("replace", ReplaceConfig(field="note", pattern="foo", replacement="X")),
    ("replace", ReplaceConfig(field="note", pattern="foo", replacement="X", global_replace=True)),
    ("replace", ReplaceConfig(field="note", pattern="x.y*", replacement="\\")),
    ("replace", ReplaceConfig(field="note", pattern="[fF]o+", replacement="Y", regex=True)),
    ("search", SearchConfig(pattern="foo", fields=("note",))),
    ("search", SearchConfig(pattern="foo", fields=("note",), ignore_case=True)),
    ("search", SearchConfig(pattern="^[A-D]")),
    ("head", HeadConfig(limit=2)),
    ("head", HeadConfig(limit=0)),
    ("slice", SliceConfig(start=1, end=3)),
    ("slice", SliceConfig(start=2)),
    ("select", SelectConfig(fields=("name", "city name"))),
    ("select", SelectConfig(filter='`id` == "2" OR `name` == "Dave"')),
    ("select", SelectConfig(fields=("id",), filter='`name` != ""')),
    ("where", WhereConfig(where="id > 2")),
    ("where", WhereConfig(where="name = 'Dave' OR \"city name\" = 'Paris'")),
    ("where", WhereConfig(add=("double = id * 2", "label = upper(name)"))),
    ("where", WhereConfig(where="id >= 2", add=("id = id + 100",))),
    ("where", WhereConfig(where="q LIKE '%,%' OR q LIKE '%\"%'")),
    ("dedup", DedupConfig()),
    ("dedup", DedupConfig(keys=("name",))),
    ("dedup", DedupConfig(keys=("name", "city name"), keep="last")),
    ("dedup", DedupConfig(keys=("city name",), keep="last")),
    ("reverse", ReverseConfig()),
]


def _write_input(directory, fmt):
    path = directory / f"input.{fmt}"
    if fmt == "csv":
        with open(path, "w", newline="", encoding="utf8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(ROWS[0]))
            writer.writeheader()
            writer.writerows(ROWS)
    elif fmt == "jsonl":
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ROWS), "utf8")
    else:
        pd.DataFrame(ROWS).to_parquet(path, index=False)
    return path


def _read_output(path):
    if path.suffix == ".parquet":
        return pd.read_parquet(path).fillna("").astype(str).to_dict("records")
    if path.suffix == ".csv":
        with open(path, newline="", encoding="utf8") as handle:
            return list(csv.DictReader(handle))
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]


@pytest.mark.parametrize("fmt", ["csv", "jsonl", "parquet"])
@pytest.mark.parametrize("name,cfg", CASES, ids=[f"{n}-{i}" for i, (n, _) in enumerate(CASES)])
def test_engines_agree(tmp_path, fmt, name, cfg):
    source = _write_input(tmp_path, fmt)
    outputs = {}
    for engine in ("python", "duckdb"):
        out = tmp_path / f"{engine}.{fmt}"
        run(name, cfg, open_source(str(source)), str(out), engine=engine)
        outputs[engine] = _read_output(out) if out.exists() else []
    assert outputs["duckdb"] == outputs["python"]


# Values of every type COPY writes to JSON Lines, with nulls.
TYPED_ROWS = [
    {
        "id": 1,
        "name": "Écrit",
        "note": 'say "hi"\n\ta/b \\ 日本 😀',
        "city name": "Berlin",
        "big": 9007199254740993,
        "x": 0.1 + 0.2,
        "flag": True,
        "day": datetime.date(2024, 2, 29),
        "tags": ["é", None, "b"],
        "geo": {"lat": 52.5, "name": None, "seen": [{"day": datetime.date(1999, 12, 31)}]},
    },
    {
        "id": 2,
        "name": "",
        "note": None,
        "city name": None,
        "big": None,
        "x": None,
        "flag": None,
        "day": None,
        "tags": None,
        "geo": None,
    },
    {
        "id": 3,
        "name": "Dave",
        "note": "",
        "city name": "",
        "big": -1,
        "x": -1234567.0,
        "flag": False,
        "day": datetime.date(1, 1, 1),
        "tags": [],
        "geo": {"lat": -0.0001, "name": "x", "seen": []},
    },
]
TEXT_CASES = [
    ("rename", RenameConfig(mapping={"name": "full name", "id": "key"})),
    ("fill", FillConfig(fields=("name", "note"), value="N/Ä")),
    ("select", SelectConfig(fields=("geo", "x", "day", "tags"))),
    ("select", SelectConfig(filter="`id` > 1")),
    ("head", HeadConfig(limit=2)),
    ("head", HeadConfig(limit=0)),
    ("slice", SliceConfig(start=1)),
    ("search", SearchConfig(pattern="[Dé]", fields=("name", "note"))),
    ("replace", ReplaceConfig(field="note", pattern="i", replacement="ï")),
]


def _text(path) -> str:
    data = path.read_bytes()
    if path.suffix == ".gz":
        data = gzip.decompress(data)
    elif path.suffix == ".zst":
        with zstandard.ZstdDecompressor().stream_reader(data) as reader:
            data = reader.read()
    return data.decode("utf8")


def _write_typed_input(directory, fmt):
    path = directory / f"typed.{fmt}"
    if fmt == "parquet":
        pq.write_table(pa.Table.from_pylist(TYPED_ROWS), path)
    else:
        lines = [json.dumps(row, ensure_ascii=False, default=str) for row in TYPED_ROWS]
        text = "\n".join(lines) + "\n" if fmt == "jsonl" else "[" + ",".join(lines) + "]"
        path.write_text(text, encoding="utf8")
    return path


@pytest.mark.parametrize("suffix", ["jsonl", "jsonl.gz", "jsonl.zst"])
@pytest.mark.parametrize("fmt", ["jsonl", "json", "parquet"])
@pytest.mark.parametrize(
    "name,cfg", TEXT_CASES, ids=[f"{n}-{i}" for i, (n, _) in enumerate(TEXT_CASES)]
)
def test_engines_write_the_same_json_lines_text(tmp_path, fmt, suffix, name, cfg):
    """DuckDB writes the file with COPY, and its text is the Python engine's."""
    source = _write_typed_input(tmp_path, fmt)
    expected, copied = tmp_path / f"python.{suffix}", tmp_path / f"duckdb.{suffix}"
    run(name, cfg, open_source(str(source)), str(expected), engine="python")
    with mock.patch.object(writer, "RecordSink", side_effect=AssertionError("not COPY")):
        run(name, cfg, open_source(str(source)), str(copied), engine="duckdb")
    assert _text(copied) == _text(expected)


@pytest.mark.parametrize("fmt", ["jsonl", "parquet", "arrow"])
def test_values_copy_cannot_write_keep_the_python_text(tmp_path, fmt):
    # The last record needs the Python writer. An Arrow input is read only once, so there the
    # Python engine takes over.
    rows = [{"id": i, "s": f"é{i}", "x": i / 4} for i in range(30_000)]
    rows += [{"id": -1, "s": "\x1b[0m", "x": 1e-7}, {"id": -2, "s": None, "x": 1.5e18}]
    source = tmp_path / f"input.{fmt}"
    if fmt == "jsonl":
        source.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
    elif fmt == "parquet":
        pq.write_table(pa.Table.from_pylist(rows), source)
    else:
        table = pa.Table.from_pylist(rows)
        with pa.ipc.new_file(source, table.schema) as handle:
            handle.write_table(table)
    outputs = {}
    for engine in ("python", "auto"):
        out = tmp_path / f"{engine}.jsonl"
        run("rename", RenameConfig({"s": "t"}), open_source(str(source)), str(out), engine=engine)
        outputs[engine] = out.read_bytes()
    assert outputs["auto"] == outputs["python"]


def test_every_sql_operation_is_covered():
    """New operations with a DuckDB form must be added to CASES."""
    covered = {name for name, _ in CASES}
    with_sql = {name for name, op in REGISTRY.items() if type(op).to_sql is not Operation.to_sql}
    assert with_sql <= covered


def test_duckdb_engine_is_used_for_readable_inputs(tmp_path, caplog):
    source = _write_input(tmp_path, "parquet")
    with caplog.at_level("DEBUG", logger="undatum.ops.runner"):
        run("rename", CASES[0][1], open_source(str(source)), str(tmp_path / "o.parquet"))
    assert any("DuckDB engine" in message for message in caplog.messages)


@pytest.mark.parametrize(("engine", "expected"), [("auto", "Python engine"), ("duckdb", "DuckDB")])
def test_reverse_needs_the_duckdb_engine(tmp_path, caplog, engine, expected):
    # DuckDB's memory would grow with the input; the Python form stays bounded.
    source = _write_input(tmp_path, "csv")
    with caplog.at_level("DEBUG", logger="undatum.ops.runner"):
        run(
            "reverse",
            ReverseConfig(),
            open_source(str(source)),
            str(tmp_path / "o.csv"),
            engine=engine,
        )
    assert any(f"reverse: {expected}" in message for message in caplog.messages)


@pytest.mark.parametrize(
    ("cfg", "expected"),
    [
        (DedupConfig(), "DuckDB engine"),
        (DedupConfig(keys=("name",), keep="last"), "DuckDB engine"),
        (DedupConfig(keys=("name",), memory_keys=2), "Python engine"),  # four names
        (DedupConfig(keys=("name",), low_memory=True), "Python engine"),
    ],
)
def test_dedup_runs_in_duckdb_when_its_keys_fit(tmp_path, caplog, cfg, expected):
    # DuckDB holds one record per key: up to memory_keys keys, as many as the Python form.
    source = _write_input(tmp_path, "csv")
    out = tmp_path / "auto.csv"
    with caplog.at_level("DEBUG", logger="undatum.ops.runner"):
        run("dedup", cfg, open_source(str(source)), str(out))
    assert any(f"dedup: {expected}" in message for message in caplog.messages)
    run("dedup", cfg, open_source(str(source)), str(tmp_path / "python.csv"), engine="python")
    assert _read_output(out) == _read_output(tmp_path / "python.csv")


def test_python_engine_for_options_duckdb_cannot_honour(tmp_path, caplog):
    source = _write_input(tmp_path, "jsonl")
    with caplog.at_level("DEBUG", logger="undatum.ops.runner"):
        run(
            "head",
            HeadConfig(limit=1),
            open_source(str(source), {"flatten_nested": True}),
            str(tmp_path / "o.jsonl"),
        )
    assert any("Python engine" in message for message in caplog.messages)
