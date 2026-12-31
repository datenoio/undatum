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


# JSON Lines whose values DuckDB's own type detection changes or drops: it samples 20,480
# records and turns date-like strings into dates.
LATE = 29_000
JSON_INPUTS = {
    "late_values_after_nulls": [{"a": 1, "b": None}] * LATE + [{"a": 1, "b": n} for n in range(9)],
    "late_decimal": [{"a": 1, "b": 1}] * LATE + [{"a": 1, "b": 2.5}],
    "late_field": [{"a": 1}] * LATE + [{"a": 1, "b": 3}],
    "late_number_and_object_in_text": [{"a": 1, "b": "s"}] * LATE
    + [{"a": 1, "b": 5}, {"a": 1, "b": {"k": 1}}],
    "late_nested_key": [{"a": 1, "b": {"x": 1}}] * LATE + [{"a": 1, "b": {"x": 1, "y": 2}}],
    "late_nested_decimal": [{"a": 1, "b": [1]}] * LATE + [{"a": 1, "b": [2.5]}],
    "date_not_iso": [{"a": "31-12-2020"}, {"a": "01-02-2021"}],
    "time": [{"a": "10:30"}, {"a": "23:59"}],
    "timestamp": [{"a": "2020-01-01 10:00:00"}, {"a": "2020-01-02T10:00:00Z"}],
    "epoch": [{"a": "epoch"}, {"a": "infinity"}],
    "uuid": [{"a": "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11"}],
    "nested_date": [{"a": {"day": "31-12-2020", "at": ["10:30"]}}],
    "whole_numbers_among_decimals": [{"a": 1}, {"a": 2.5}, {"a": 3.0}],
    "nested_whole_numbers_among_decimals": [{"a": [1, 2.5]}],
    "mixed_types": [{"a": 1}, {"a": "x"}, {"a": True}, {"a": None}, {"a": [1]}, {"a": {"k": 1.0}}],
    "nested_mixed_types": [{"a": [1, "x", None]}],
    "missing_keys": [{"a": 1, "b": 2}, {"a": 2}, {"b": None, "c": 3}],
    "nested_missing_keys": [{"a": {"x": 1}}, {"a": {"y": 2}}, {"a": {"x": None}}],
    "integers_beyond_64_bits": [{"a": 2**63 + 5}, {"a": 3}],
    "large_ids": [{"a": 1234567890123456789}, {"a": -(2**63)}],
    "names_that_differ_by_case": [{"a": 1, "A": 2}],
    "names_with_a_number": [{"a": 1, "a_1": 2}],
    "odd_names": [{"x.y": 1, "p/q~r": None, "it's": "s", 'say "hi"': True, " ": 0}],
    "many_different_keys": [{f"k{n}": n} for n in range(300)],
    "explicit_nulls": [{"a": None, "b": 1}, {"a": 2, "b": None}],
    "empty_containers": [{"a": {}, "b": []}, {"a": {}, "b": []}],
}
JSON_OPERATIONS = {
    "rename": ("rename", RenameConfig(mapping={"zz": "z"})),
    "head": ("head", HeadConfig(limit=LATE + 100)),
    "slice": ("slice", SliceConfig(start=1)),
    "where": ("where", WhereConfig(where="1 = 1")),
}


def _write_json(path, records):
    lines = [json.dumps(record, separators=(",", ":")) for record in records]
    if path.suffix == ".json":
        path.write_text("[" + ",\n".join(lines) + "]", encoding="utf8")
    else:
        path.write_text("\n".join(lines) + "\n", encoding="utf8")
    return path


@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
@pytest.mark.parametrize("name", sorted(JSON_INPUTS))
def test_json_values_survive_every_operation(tmp_path, caplog, name, engine):
    records = JSON_INPUTS[name]
    source = _write_json(tmp_path / "in.jsonl", records)
    for label, (operation, cfg) in JSON_OPERATIONS.items():
        out = tmp_path / f"{label}.jsonl"
        with caplog.at_level("WARNING", logger="undatum"):
            run(operation, cfg, open_source(str(source)), str(out), engine=engine)
        expected = records[1:] if label == "slice" else records
        # repr() tells 1 from 1.0 and True, which == does not.
        assert repr(_read_output(out)) == repr(expected), label
    assert not caplog.messages  # the engine is chosen before anything fails


@pytest.mark.parametrize("engine", ["auto", "python"])
def test_json_arrays_keep_their_values(tmp_path, engine):
    records = JSON_INPUTS["late_decimal"]
    source = _write_json(tmp_path / "in.json", records)
    for operation, cfg in JSON_OPERATIONS.values():
        out = tmp_path / "out.json"
        run(operation, cfg, open_source(str(source)), str(out), engine=engine)
        expected = records[1:] if operation == "slice" else records
        assert repr(json.loads(out.read_text(encoding="utf8"))) == repr(expected)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("late_values_after_nulls", "DuckDB engine"),
        ("date_not_iso", "DuckDB engine"),
        ("nested_date", "DuckDB engine"),
        ("explicit_nulls", "DuckDB engine"),
        ("large_ids", "DuckDB engine"),
        ("names_with_a_number", "DuckDB engine"),
        ("missing_keys", "Python engine"),
        ("whole_numbers_among_decimals", "Python engine"),
        ("mixed_types", "Python engine"),
    ],
)
def test_json_uses_duckdb_when_it_keeps_the_records(tmp_path, caplog, name, expected):
    source = _write_json(tmp_path / "in.jsonl", JSON_INPUTS[name])
    with caplog.at_level("DEBUG", logger="undatum.ops.runner"):
        run("rename", RenameConfig(), open_source(str(source)), str(tmp_path / "o.jsonl"))
    assert any(f"rename: {expected}" in message for message in caplog.messages)


@pytest.mark.parametrize("engine", ["auto", "duckdb"])
def test_parquet_keeps_every_field_and_value_of_json(tmp_path, caplog, engine):
    # One type per column: missing keys are nulls and whole numbers among decimals doubles.
    records = [{"a": 1, "day": "31-12-2020"}] * LATE + [{"a": 2.5, "b": {"x": 1}}]
    source = _write_json(tmp_path / "in.jsonl", records)
    out = tmp_path / "out.parquet"
    with caplog.at_level("DEBUG", logger="undatum.ops.runner"):
        run("rename", RenameConfig(), open_source(str(source)), str(out), engine=engine)
    assert any("DuckDB engine" in message for message in caplog.messages)
    written = pq.read_table(out).to_pylist()
    assert written[0] == {"a": 1.0, "day": "31-12-2020", "b": None}
    assert written[-1] == {"a": 2.5, "day": None, "b": {"x": 1}}


@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
def test_csv_of_json_with_missing_keys(tmp_path, engine):
    source = _write_json(tmp_path / "in.jsonl", [{"a": 1, "b": "x"}, {"b": ""}, {"a": 2, "c": 1.5}])
    for operation, cfg, expected in [
        ("rename", RenameConfig(), "a,b,c\r\n1,x,\r\n,,\r\n2,,1.5\r\n"),
        # Python fills only the fields a record has, or the ones that are named.
        ("fill", FillConfig(value="-"), "a,b,c\r\n1,x,\r\n,-,\r\n2,,1.5\r\n"),
        ("fill", FillConfig(fields=("b",), value="-"), "a,b,c\r\n1,x,\r\n,-,\r\n2,-,1.5\r\n"),
        ("head", HeadConfig(limit=2), "a,b\r\n1,x\r\n,\r\n"),
    ]:
        out = tmp_path / "out.csv"
        run(operation, cfg, open_source(str(source)), str(out), engine=engine)
        assert out.read_bytes().decode() == expected


EVENTS = [
    {"id": 1, "day": "2020-01-02", "event": {"at": "2020-05-06", "n": 2}, "tags": ["a"]},
    {"id": 2, "day": "2021-03-04", "event": {"at": "2021-07-08", "n": 3}, "tags": []},
]
# The same records with what only the Python reader keeps: a missing key, a mixed column.
IRREGULAR_EVENTS = [*EVENTS, {"id": "x", "extra": 1, "event": {"at": None}}]


@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
@pytest.mark.parametrize("records", [EVENTS, IRREGULAR_EVENTS], ids=["regular", "irregular"])
@pytest.mark.parametrize(
    "where",
    [
        "year(day) = 2020",
        "day < DATE '2021-01-01'",
        "year(event.at) = 2020",
        "event.n = 2",
        "len(tags) > 0",
        "tags[1] = 'a'",
        "TRY_CAST(id AS BIGINT) < 2",
    ],
)
def test_conditions_on_json(tmp_path, where, records, engine):
    source = _write_json(tmp_path / "in.jsonl", records)
    out = tmp_path / "out.jsonl"
    cfg = WhereConfig(where=where, add=("y = year(day) + event.n",))
    run("where", cfg, open_source(str(source)), str(out), engine=engine)
    assert _read_output(out) == [{**EVENTS[0], "y": 2022}]


@pytest.mark.parametrize("engine", ["auto", "python"])
def test_conditions_see_fields_that_appear_late(tmp_path, engine):
    records = [{"a": n} for n in range(LATE)] + [{"a": -1, "b": {"c": 5}}]
    source = _write_json(tmp_path / "in.jsonl", records)
    out = tmp_path / "out.jsonl"
    cfg = WhereConfig(where="b.c = 5 OR a = 3")
    run("where", cfg, open_source(str(source)), str(out), engine=engine)
    assert _read_output(out) == [{"a": 3}, {"a": -1, "b": {"c": 5}}]


def test_head_scans_only_the_records_it_reads(tmp_path, caplog):
    # A later record that DuckDB cannot keep does not matter.
    records = [{"a": n} for n in range(LATE)] + [{"b": 1}]
    source = _write_json(tmp_path / "in.jsonl", records)
    out = tmp_path / "out.jsonl"
    with caplog.at_level("DEBUG", logger="undatum.ops.runner"):
        run("head", HeadConfig(limit=3), open_source(str(source)), str(out))
    assert any("head: DuckDB engine" in message for message in caplog.messages)
    assert _read_output(out) == records[:3]


# ``.json`` files on which the two readers disagree without undatum's help: DuckDB gives an
# object at the root, and an array after a byte order mark, as one record, and only DuckDB reads
# JSON Lines and other rows of objects.
ITEMS = [{"id": 1, "name": "a", "tags": ["t"]}, {"id": 2, "name": None, "tags": []}]
IRREGULAR_ITEMS = [{"id": 1, "name": "a"}, {"id": "x"}]
PARENTS = [{"id": 1, "items": [{"k": 1}]}, {"id": 2, "items": [{"k": 2}]}]
JSON_FILES = {
    "object": (json.dumps({"total": 2, "items": ITEMS}), ITEMS),
    "indented_object": (json.dumps({"total": 2, "items": ITEMS}, indent=2), ITEMS),
    "longest_list": (json.dumps({"links": [{"to": 1}], "items": ITEMS}), ITEMS),
    "irregular_object": (json.dumps({"items": IRREGULAR_ITEMS}), IRREGULAR_ITEMS),
    "object_without_records": ('{"id": 1, "tags": ["a", "b"]}', [{"id": 1, "tags": ["a", "b"]}]),
    "lines": ("\n".join(map(json.dumps, ITEMS)), ITEMS),
    "irregular_lines": ("\n".join(map(json.dumps, IRREGULAR_ITEMS)) + "\n", IRREGULAR_ITEMS),
    "lines_with_lists": ("\n".join(map(json.dumps, PARENTS)), PARENTS),
    "indented_objects": ("\n".join(json.dumps(row, indent=2) for row in PARENTS), PARENTS),
    "irregular_objects": (" ".join(map(json.dumps, IRREGULAR_ITEMS)), IRREGULAR_ITEMS),
    "marked_array": ("\ufeff" + json.dumps(ITEMS, indent=2), ITEMS),
    "marked_object": ("\ufeff" + json.dumps({"total": 2, "items": ITEMS}), ITEMS),
    "marked_lines": ("\ufeff" + "\n".join(map(json.dumps, PARENTS)), PARENTS),
    "marked_irregular_objects": (
        "\ufeff" + "".join(map(json.dumps, IRREGULAR_ITEMS)),
        IRREGULAR_ITEMS,
    ),
}
# In a ``.jsonl`` file every object at the root is a record.
JSON_LINES_FILES = {
    "one_indented_object": (json.dumps(PARENTS[0], indent=2), PARENTS[:1]),
    **{
        name: JSON_FILES[name]
        for name in (
            "indented_objects",
            "irregular_objects",
            "marked_lines",
            "marked_irregular_objects",
        )
    },
}


@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
@pytest.mark.parametrize(
    ("file_name", "name"),
    [("in.json", name) for name in sorted(JSON_FILES)]
    + [("in.jsonl", name) for name in sorted(JSON_LINES_FILES)],
)
def test_engines_find_the_same_records_in_json_files(tmp_path, caplog, file_name, name, engine):
    text, records = (JSON_FILES if file_name == "in.json" else JSON_LINES_FILES)[name]
    source = tmp_path / file_name
    source.write_text(text, encoding="utf8")
    for operation, cfg, expected in [
        ("rename", RenameConfig(mapping={"id": "key"}), None),
        ("head", HeadConfig(limit=1), records[:1]),
        ("slice", SliceConfig(start=1), records[1:]),
        ("where", WhereConfig(where="1 = 1"), records),
        ("dedup", DedupConfig(), records),
        ("reverse", ReverseConfig(), records[::-1]),
    ]:
        if expected is None:
            expected = [{"key" if k == "id" else k: v for k, v in r.items()} for r in records]
        out = tmp_path / f"{operation}.jsonl"
        with caplog.at_level("WARNING", logger="undatum"):
            run(operation, cfg, open_source(str(source)), str(out), engine=engine)
        assert repr(_read_output(out)) == repr(expected), operation
    assert not caplog.messages  # the engine is chosen before anything fails


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1},\n{"a": 2}\n',
        '{"items": [{"a": 1}',
        '{"a": 1}\n{"a":',
        '{"a": 1}\n{"a": 2} {"a": 3}\n',
        '{"a": 1}{"a":',
        '{\n"a": 1\n}\n{\n"a": x\n}\n',
        '\ufeff[{"a": 1}',
        '\ufeff{"a": 1}\n\ufeff{"a": 2}\n',
    ],
)
def test_engines_report_the_same_error_for_broken_json(tmp_path, text):
    source = tmp_path / "in.json"
    source.write_text(text, encoding="utf8")
    errors = set()
    for engine in ("auto", "duckdb", "python"):
        with pytest.raises(Exception, match="Failed to parse json") as caught:
            run(
                "rename",
                RenameConfig(),
                open_source(str(source)),
                str(tmp_path / "o.jsonl"),
                engine=engine,
            )
        errors.add(str(caught.value))
    assert len(errors) == 1


@pytest.mark.parametrize("name", ["lines", "indented_objects", "marked_lines"])
def test_rows_of_objects_in_a_json_file_use_duckdb(tmp_path, caplog, name):
    source = tmp_path / "in.json"
    source.write_text(JSON_FILES[name][0], encoding="utf8")
    with caplog.at_level("DEBUG", logger="undatum.ops.runner"):
        run("rename", RenameConfig(), open_source(str(source)), str(tmp_path / "o.jsonl"))
    assert any("rename: DuckDB engine" in message for message in caplog.messages)
