"""``quality`` and ``schema-drift`` type the fields of typed inputs as ``stats`` does."""

from __future__ import annotations

import bz2
import contextlib
import datetime
import json
import sqlite3

import pyarrow as pa
import pytest
from test_stats_fields import TYPED, _profile, _write_parquet, _write_typed

from undatum.cmds.drift import load_schema, profile_file, run_schema_diff
from undatum.cmds.quality import build_report, profile
from undatum.cmds.statistics.engine import stats_type_names

NORMALIZED = {"str": "string", "int": "integer", "float": "number", "bool": "boolean"}


def _check(path, expected, options=None):
    """Both commands report ``expected``, which are the types ``stats`` reports."""
    options = options or {}
    _, fields = profile(str(path), options)
    assert {field.name: field.type for field in fields} == expected
    assert {field.name: field.conformance for field in fields} == dict.fromkeys(expected, 1.0)
    drift = profile_file(str(path), options)
    assert {name: field.type for name, field in drift.items()} == expected
    stats = _profile(path, "auto", **options)["fieldtypes"]
    assert stats_type_names(expected) == {k: v for k, v in stats.items() if "." not in k}


def _write_jsonl(folder, rows, name="data.jsonl.bz2"):
    text = "".join(json.dumps(row) + "\n" for row in rows).encode()
    path = folder / name
    path.write_bytes(bz2.compress(text) if name.endswith(".bz2") else text)
    return path


@pytest.mark.parametrize("fmt", ["orc", "arrow", "avro", "bson", "xlsx"])
def test_formats_with_types_for_dates_keep_strings(tmp_path, fmt):
    source = tmp_path / f"data.{fmt}"
    _write_typed(source, fmt)
    expected = {name: NORMALIZED.get(kind, kind) for name, kind in TYPED.items()}
    expected["raw"] = "null" if fmt == "xlsx" else "binary"  # the cells are empty
    if fmt == "bson":
        expected["date"] = "integer"
    _check(source, expected)


def test_sqlite_strings_may_be_dates(tmp_path):
    source = tmp_path / "data.sqlite"
    with contextlib.closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("CREATE TABLE t (num TEXT, day DATE, at DATETIME, i INTEGER, x, raw BLOB)")
        rows = [("12", "2020-01-01", "2020-01-01 10:00:00", 1, "1", b"1")]
        rows += [("13", "2020-01-02", None, 2, 2, None)]
        conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", rows)
    expected = {"num": "string", "day": "date", "at": "datetime", "i": "integer"}
    _check(source, expected | {"x": "object", "raw": "binary"})


def test_msgpack_strings_may_be_dates(tmp_path):
    msgpack = pytest.importorskip("msgpack")
    source = tmp_path / "data.msgpack"
    rows = [{"num": "12", "day": f"2020-01-0{n}", "at": msgpack.Timestamp(n)} for n in (1, 2)]
    source.write_bytes(b"".join(msgpack.packb(row) for row in rows))
    _check(source, {"num": "string", "day": "date", "at": "datetime"})


JSON_ROWS = [
    {"num": f"1{n}", "code": f"00{n}", "day": f"2020-01-0{n}", "at": f"2020-01-0{n}T10:00:00"}
    | {"us": f"12-3{n - 1}-2020", "mixed": f"2020-01-0{n}" if n == 1 else "x", "i": n, "f": n / 2}
    | {"b": n > 1, "o": {"x": n}, "l": [n], "x": n if n > 1 else "a", "none": None}
    for n in (1, 2)
]
JSON_TYPES = {"num": "string", "code": "string", "day": "date", "at": "datetime", "us": "date"}
JSON_TYPES |= {"mixed": "string", "i": "integer", "f": "number", "b": "boolean", "o": "object"}
JSON_TYPES |= {"l": "array", "x": "object", "none": "null"}


@pytest.mark.parametrize("name", ["data.jsonl", "data.jsonl.bz2"])
def test_compressed_json_has_the_types_of_json(tmp_path, name):
    """DuckDB reads JSON Lines itself, but not with bz2."""
    _check(_write_jsonl(tmp_path, JSON_ROWS, name), JSON_TYPES)


def test_types_of_all_batches(tmp_path, monkeypatch):
    """A value or a field that only later records have counts."""
    monkeypatch.setattr("undatum.cmds.quality.BATCH_ROWS", 2)
    monkeypatch.setattr("undatum.common.field_types._DATE_PROBE", 2)
    rows = [{"n": 1, "day": f"2020-01-0{n}", "late": f"2020-01-0{n}"} for n in range(1, 6)]
    rows += [{"n": 1.5, "day": "2020-01-06", "late": "x", "new": "12"}]
    expected = {"n": "number", "day": "date", "late": "string", "new": "string"}
    _check(_write_jsonl(tmp_path, rows), expected)


def test_parquet_read_by_python(tmp_path):
    """As for a file in S3: the types are those DuckDB reports for the local file."""
    source, _ = _write_parquet(tmp_path)
    expected = {field.name: field.type for field in profile(str(source))[1]}
    assert expected["duration"] == "integer" and expected["map"] == "object"
    _check(source, expected, {"on_error": "skip"})


def test_nested_arrow_values(tmp_path):
    source = tmp_path / "data.arrow"
    kinds = {"m": pa.map_(pa.string(), pa.int64()), "l": pa.list_(pa.int64()), "t": pa.time64("us")}
    rows = [{"m": [("k", 1)], "l": [1], "t": datetime.time(10)}, {"m": [], "l": [], "t": None}]
    table = pa.Table.from_pylist(rows, pa.schema(list(kinds.items())))
    with pa.ipc.new_file(source, table.schema) as writer:
        writer.write_table(table)
    _check(source, {"m": "object", "l": "array", "t": "time"})


@pytest.mark.parametrize("name", ["data.xml", "data.csv.bz2"])
def test_text_formats_keep_the_text_rules(tmp_path, name):
    source = tmp_path / name
    if name == "data.xml":
        items = "<i><n>12</n><d>2020-01-01</d></i><i><n>13</n><d>31.12.2020</d></i>"
        source.write_text(f"<r>{items}</r>")
    else:
        source.write_bytes(bz2.compress(b"n,d\n12,2020-01-01\n13,31.12.2020\n"))
    _check(source, {"n": "integer", "d": "date"}, {"tagname": "i"})


def test_names_that_differ_by_case(tmp_path):
    rows = [{"a": "12", "A": 1}, {"a": "13", "A": 2}]
    types = [field.type for field in profile_file(str(_write_jsonl(tmp_path, rows))).values()]
    assert types == ["string", "integer"]


@pytest.mark.parametrize("name", ["data.jsonl", "data.jsonl.bz2"])
@pytest.mark.parametrize(
    ("values", "expected", "conformance"),
    [
        (["12", "x"], "integer", 0.5),
        ([1.5, 2.0], "integer", 0.5),
        ([1, 2], "number", 1.0),
        ([1, 2], "string", 0.0),
        ([True, False], "integer", 0.0),
        ([{"a": 1}, {"a": 2}], "array", 0.0),
        ([[1], [2]], "array", 1.0),
    ],
)
def test_conformance_uses_the_types_of_the_values(tmp_path, name, values, expected, conformance):
    source = _write_jsonl(tmp_path, [{"v": value} for value in values], name)
    assert profile(str(source), expected={"v": expected})[1][0].conformance == conformance


def test_a_string_in_place_of_a_number_is_a_type_change(tmp_path):
    """In a typed file ``"12"`` is not the number 12, though both have the same text."""
    old = _write_jsonl(tmp_path, [{"n": 12}, {"n": 13}], "old.jsonl.bz2")
    new = _write_jsonl(tmp_path, [{"n": "12"}, {"n": "13"}], "new.jsonl.bz2")
    changes = run_schema_diff(str(old), str(new), {}).changes
    assert [(c.kind, c.field, c.old, c.new) for c in changes] == [
        ("type", "n", "integer", "string")
    ]
    report = build_report(str(new), schema=str(old))
    assert report["schema_check"]["changes"][0]["new"] == "string"
    assert load_schema(str(new))["n"].type == "string"
