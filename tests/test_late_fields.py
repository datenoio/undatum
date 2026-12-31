"""Typed outputs keep the fields and value types that only later records have.

The writers used to take the columns from the first record, drop every other field and exit
with code 0; a column of whole numbers cut later fractions (2.5 was written as 2).
"""

from __future__ import annotations

import bz2
import json
import os

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from undatum.cmds.converter import Converter
from undatum.common import late_fields
from undatum.common.errors import ConversionError
from undatum.common.writer import RecordSink
from undatum.core import app

runner = CliRunner()

FIRST = {"id": 1, "v": 1}
LATER = {"id": 2, "v": 2.5, "late": "x"}


def _read(path) -> list[dict]:
    from iterable.helpers.detect import open_iterable

    iterable = open_iterable(str(path))
    try:
        return list(iterable)
    finally:
        iterable.close()


def _leftovers(directory) -> list[str]:
    return [name for name in os.listdir(directory) if name.startswith(".undatum")]


def _jsonl(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf8")
    return str(path)


@pytest.fixture
def small_batches(monkeypatch):
    """Batches of 10 records, so that the records of these tests span several."""
    monkeypatch.setattr("undatum.ops.runner.BATCH_ROWS", 10)
    monkeypatch.setattr("undatum.cmds.converter.DEFAULT_BATCH_SIZE", 10)


@pytest.mark.parametrize("name", ["o.parquet", "o.arrow", "o.feather", "o.parquet.gz"])
def test_sink_keeps_fields_and_types_of_later_batches(tmp_path, name):
    with RecordSink(str(tmp_path / name)) as sink:
        sink.write_batch([dict(FIRST) for _ in range(2000)])
        sink.write_batch([dict(LATER) for _ in range(2000)])
        sink.write_batch([{"id": 3, "more": [1, 2]}])
    rows = _read(tmp_path / name)
    assert len(rows) == 4001
    assert rows[0] == {"id": 1, "v": 1.0, "late": None, "more": None}
    assert rows[2000] == {"id": 2, "v": 2.5, "late": "x", "more": None}
    assert rows[-1] == {"id": 3, "v": None, "late": None, "more": [1, 2]}
    assert _leftovers(tmp_path) == []


@pytest.mark.parametrize("ext", ["parquet", "arrow", "orc", "avro", "sqlite"])
def test_sink_keeps_fields_missing_from_the_first_record(tmp_path, ext):
    path = tmp_path / f"o.{ext}"
    with RecordSink(str(path)) as sink:
        sink.write_batch([{"a": "1"}, {"a": "2", "b": "x"}, {"b": "y"}])
    assert [(row["a"], row["b"]) for row in _read(path)] == [("1", None), ("2", "x"), (None, "y")]


@pytest.mark.parametrize("ext", ["orc", "avro", "sqlite"])
def test_formats_with_fixed_columns_reject_later_fields(tmp_path, ext):
    path = tmp_path / f"o.{ext}"
    with pytest.raises(ConversionError, match="late"), RecordSink(str(path)) as sink:
        sink.write_batch([{"a": "1"}])
        sink.write_batch([{"a": "2", "late": "x"}])
    assert not path.exists()
    assert _leftovers(tmp_path) == []


def test_null_columns_and_nested_fields_grow(tmp_path):
    path = tmp_path / "o.parquet"
    with RecordSink(str(path)) as sink:
        sink.write_batch([{"n": None, "s": {"x": 1}}] * 2000)
        sink.write_batch([{"n": "text", "s": {"y": "z"}}] * 2000)
    rows = _read(path)
    assert rows[0] == {"n": None, "s": {"x": 1, "y": None}}
    assert rows[-1] == {"n": "text", "s": {"x": None, "y": "z"}}


@pytest.mark.parametrize(
    ("first", "later", "first_read"),
    [
        ([{"x": 1}], [{"x": 2, "y": "z"}], [{"x": 1, "y": None}]),
        ({"d": {"x": 1}}, {"d": {"y": [1]}}, {"d": {"x": 1, "y": None}}),
        ({"x": 1, "y": 2}, {"y": 0.5, "x": 3}, {"x": 1, "y": 2.0}),
        ([], [{"x": 1}], []),
    ],
    ids=["list", "deep", "order and type", "empty list"],
)
@pytest.mark.parametrize("ext", ["parquet", "arrow"])
def test_nested_values_grow(tmp_path, ext, first, later, first_read):
    """pyarrow 16 cannot cast these types; the values must not depend on its version."""
    path = tmp_path / f"o.{ext}"
    with RecordSink(str(path)) as sink:
        sink.write_batch([{"n": first}] * 2000)
        sink.write_batch([{"n": later}] * 2000)
        sink.write_batch([{"n": first}] * 10)  # an older layout after the schema grew
    rows = _read(path)
    assert len(rows) == 4010
    assert rows[0] == rows[-1] == {"n": first_read}
    nested = {"x": None, "y": [1]}
    assert rows[2000] == {"n": {"d": nested} if "d" in later else later}


def test_nested_numbers_are_not_rounded(tmp_path):
    with (
        pytest.raises(ConversionError, match="cannot hold exactly"),
        RecordSink(str(tmp_path / "o.parquet")) as sink,
    ):
        sink.write_batch([{"n": {"x": 2**53 + 1}}] * 2000)
        sink.write_batch([{"n": {"x": 0.5, "y": 1}}] * 2000)
    assert os.listdir(tmp_path) == []


def test_one_part_is_written_while_the_schema_holds(tmp_path, monkeypatch):
    def fail(self):
        raise AssertionError("a second part was started")

    monkeypatch.setattr(late_fields.GrowingArrowWriter, "_finish_part", fail)
    path = tmp_path / "o.parquet"
    with RecordSink(str(path)) as sink:
        sink.write_batch([{"a": 1, "b": 0.5}] * 2000)
        sink.write_batch([{"b": 2, "a": 3}] * 2000)  # other key order, a whole number
        sink.write_batch([{"a": None}] * 2000)
    assert pq.read_schema(path).names == ["a", "b"]
    assert _read(path)[2000] == {"a": 3, "b": 2.0}


@pytest.mark.parametrize(
    ("first", "later", "message"),
    [
        ({"a": 1}, {"a": "text"}, "int64 and string"),
        ({"a": 2**53 + 1}, {"a": 0.5}, "cannot hold exactly"),
    ],
)
def test_values_without_a_common_type_fail_without_output(tmp_path, first, later, message):
    path = tmp_path / "o.parquet"
    with pytest.raises(ConversionError, match=message), RecordSink(str(path)) as sink:
        sink.write_batch([first] * 2000)
        sink.write_batch([later] * 2000)
    assert not path.exists()
    assert _leftovers(tmp_path) == []


def test_failed_command_removes_the_parts(tmp_path):
    with pytest.raises(RuntimeError), RecordSink(str(tmp_path / "o.parquet")) as sink:
        sink.write_batch([dict(FIRST)] * 2000)
        sink.write_batch([dict(LATER)] * 2000)
        raise RuntimeError("the input broke")
    assert os.listdir(tmp_path) == []


def test_remote_output_is_read_back(tmp_path, monkeypatch):
    from iterable.helpers.detect import open_iterable

    from undatum.common import s3_iterable

    stored = str(tmp_path / "stored.parquet")
    monkeypatch.setattr(s3_iterable, "open_path", lambda path, mode="r": open_iterable(stored))
    writer = late_fields.keep_late_fields(
        lambda path: open_iterable(stored, mode="w"), "gs://bucket/o.parquet"
    )
    writer.write_bulk([dict(FIRST)] * 2000)
    writer.write_bulk([dict(LATER)] * 5)
    writer.close()
    rows = _read(stored)
    assert len(rows) == 2005
    assert rows[0]["late"] is None and rows[-1] == LATER


@pytest.mark.parametrize("threads", [None, 2])
@pytest.mark.parametrize("ext", ["parquet", "arrow"])
def test_python_convert_keeps_late_fields(tmp_path, ext, threads):
    source = _jsonl(tmp_path / "in.jsonl", [FIRST] * 3000 + [LATER] * 5)
    output = tmp_path / f"o.{ext}"
    options = {"engine": "python", "batch_size": 1500, "threads": threads}
    Converter().convert(source, str(output), options)
    rows = _read(output)
    assert len(rows) == 3005
    assert rows[0] == {"id": 1, "v": 1.0, "late": None} and rows[-1] == LATER
    assert _leftovers(tmp_path) == []


def test_atomic_convert_keeps_late_fields(tmp_path):
    source = _jsonl(tmp_path / "in.jsonl", [FIRST] * 3000 + [LATER])
    output = tmp_path / "o.parquet"
    options = {"engine": "python", "batch_size": 1500, "atomic": True}
    Converter().convert(source, str(output), options)
    assert _read(output)[-1] == LATER
    assert sorted(os.listdir(tmp_path)) == ["in.jsonl", "o.parquet"]


def test_convert_to_orc_fails_on_late_fields(tmp_path):
    source = _jsonl(tmp_path / "in.jsonl", [{"a": "1"}] * 3000 + [{"a": "2", "late": "x"}])
    with pytest.raises(ConversionError, match="late"):
        Converter().convert(
            source, str(tmp_path / "o.orc"), {"engine": "python", "batch_size": 1500}
        )


def test_bulk_convert_keeps_late_fields(tmp_path):
    (tmp_path / "in").mkdir()
    for name in ("a", "b"):
        lines = "".join(json.dumps(row) + "\n" for row in [FIRST, LATER])
        (tmp_path / "in" / f"{name}.jsonl.bz2").write_bytes(bz2.compress(lines.encode()))
    Converter().bulk_convert(str(tmp_path / "in"), str(tmp_path / "out"), to_ext="parquet")
    outputs = sorted((tmp_path / "out").iterdir())
    assert len(outputs) == 2
    for output in outputs:
        assert _read(output)[-1] == LATER


@pytest.mark.parametrize(
    "argv",
    [
        ["convert", "{in}", "{out}"],
        ["rename", "{in}", "--map", "id:id", "--output", "{out}"],
        ["dedup", "{in}", "--key-fields", "n", "--output", "{out}"],
        ["sort", "{in}", "--by", "n", "--output", "{out}"],
    ],
    ids=lambda argv: argv[0],
)
@pytest.mark.parametrize("kind", ["jsonl", "jsonl.bz2"])
def test_commands_give_the_same_columns_on_both_engines(tmp_path, small_batches, argv, kind):
    """bz2 input runs on the Python engine, plain JSON Lines mostly in DuckDB."""
    records = [{"n": n, **(FIRST if n < 25 else LATER)} for n in range(30)]
    source = tmp_path / f"in.{kind}"
    text = "".join(json.dumps(record) + "\n" for record in records)
    source.write_bytes(bz2.compress(text.encode()) if kind.endswith("bz2") else text.encode())
    output = tmp_path / "o.parquet"
    values = {"{in}": str(source), "{out}": str(output)}
    result = runner.invoke(app, [values.get(part, part) for part in argv])
    assert result.exit_code == 0, result.output
    table = pq.read_table(output)
    assert table.column_names == ["n", "id", "v", "late"]
    assert table.schema.field("v").type == pa.float64()
    assert table.num_rows == 30
    assert table.to_pylist()[-1] == records[-1]
