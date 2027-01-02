"""CSV and typed outputs keep the fields and value types that only later records have.

The writers of typed files used to take the columns from the first record, drop every other
field and exit with code 0; a column of whole numbers cut later fractions (2.5 was written as
2). The CSV writer stopped at the first field its header lacked.
"""

from __future__ import annotations

import bz2
import csv
import gzip
import json
import os
import sqlite3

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


# ------------------------------------------------------------------------------- CSV and TSV

# Quotes, delimiters and line breaks must survive the second write of the early records.
EARLY = {"id": 1, "note": 'say "hi",\r\n\tbye', "gone": ""}
LATE = {"z": "é", "id": 2, "a": 0.5}


def _csv(path) -> list[list[str]]:
    delimiter = {"tsv": "\t", "psv": "|", "ssv": ";"}.get(path.name.split(".")[1], ",")
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf8", newline="") as handle:
        return list(csv.reader(handle, delimiter=delimiter))


@pytest.mark.parametrize("name", ["o.csv", "o.tsv", "o.psv", "o.ssv", "o.csv.gz", "o.tsv.gz"])
def test_csv_sink_adds_columns_for_later_fields(tmp_path, name):
    path = tmp_path / name
    with RecordSink(str(path)) as sink:
        sink.write_batch([dict(EARLY)] * 3)
        sink.write_batch([dict(LATE), {"note": None}])
        sink.write_batch([{"more": True}, {}])
    early = ["1", EARLY["note"], "", "", "", ""]
    assert _csv(path) == [
        ["id", "note", "gone", "z", "a", "more"],
        *[early] * 3,
        ["2", "", "", "é", "0.5", ""],
        [""] * 6,
        ["", "", "", "", "", "True"],
        [""] * 6,
    ]
    assert os.listdir(tmp_path) == [name]


def test_a_single_empty_column_grows(tmp_path):
    path = tmp_path / "o.csv"
    with RecordSink(str(path)) as sink:
        sink.write_batch([{"a": None}, {"a": "x"}])  # a lone empty cell is written as ""
        sink.write_batch([{"b": 1}])
    assert path.read_bytes() == b"a,b\r\n,\r\nx,\r\n,1\r\n"


def test_csv_header_starts_with_the_given_fields(tmp_path):
    path = tmp_path / "o.csv"
    with RecordSink(str(path), fieldnames=["b", "a"]) as sink:
        sink.write_batch([{"a": 1, "b": 2}])
        sink.write_batch([{"a": 3, "c": 4}])
    assert _csv(path) == [["b", "a", "c"], ["2", "1", ""], ["", "3", "4"]]


def test_long_cells_survive_the_second_write(tmp_path):
    limit = csv.field_size_limit()
    text = "x" * (limit + 1)
    with RecordSink(str(tmp_path / "o.csv")) as sink:
        sink.write_batch([{"a": text}])
        sink.write_batch([{"a": text, "b": 1}])
    assert csv.field_size_limit() == limit
    lines = (tmp_path / "o.csv").read_text(encoding="utf8").splitlines()
    assert lines == ["a,b", f"{text},", f"{text},1"]


def test_csv_is_written_once_while_the_header_holds(tmp_path, monkeypatch):
    def fail(self):
        raise AssertionError("the output was written in parts")

    monkeypatch.setattr(late_fields.GrowingCsvWriter, "_take_output", fail)
    path = tmp_path / "o.csv"
    with RecordSink(str(path)) as sink:
        sink.write_batch([{"a": 1}, {"b": 2, "a": 3}])
        sink.write_batch([{"b": 4}, {}])
    assert _csv(path) == [["a", "b"], ["1", ""], ["3", "2"], ["", "4"], ["", ""]]


def test_failed_command_removes_the_csv_parts(tmp_path):
    with pytest.raises(RuntimeError), RecordSink(str(tmp_path / "o.csv")) as sink:
        sink.write_batch([dict(EARLY)])
        sink.write_batch([dict(LATE)])
        assert len(_leftovers(tmp_path)) == 2  # the early records and the later ones
        raise RuntimeError("the input broke")
    assert os.listdir(tmp_path) == []


def test_remote_csv_is_read_back(tmp_path, monkeypatch):
    from iterable.helpers.detect import open_iterable

    from undatum.common import s3_iterable

    stored = str(tmp_path / "stored.tsv")

    def open_stored(path, mode="r", iterableargs=None):
        assert path == "gs://bucket/o.tsv"
        return open_iterable(stored, mode=mode, iterableargs=dict(iterableargs or {}))

    monkeypatch.setattr(s3_iterable, "open_path", open_stored)
    writer = late_fields.keep_late_fields(
        lambda path, keys=None: open_stored(path, "w", {"keys": keys} if keys else None),
        "gs://bucket/o.tsv",
    )
    writer.write_bulk([dict(EARLY)] * 2)
    writer.write_bulk([dict(LATE)])
    writer.close()
    early = ["1", EARLY["note"], "", "", ""]
    header = ["id", "note", "gone", "z", "a"]
    assert _csv(tmp_path / "stored.tsv") == [header, early, early, ["2", "", "", "é", "0.5"]]
    assert os.listdir(tmp_path) == ["stored.tsv"]


# 30,000 records: a late field comes after the 1,000 records convert used to scan, or after the
# first batch of 10,000 records of the row commands.
@pytest.mark.parametrize("start", [3_000, 15_000])
@pytest.mark.parametrize("command", ["convert", "rename"])
@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
def test_commands_write_late_fields_to_csv(tmp_path, engine, command, start):
    records = [{"id": i, **({"z": i} if i >= start else {})} for i in range(30_000)]
    source = _jsonl(tmp_path / "in.jsonl", records)
    output = tmp_path / "out.csv"
    argv = ["convert", source, str(output)]
    if command == "rename":
        argv = ["rename", source, "--map", "id:k", "--output", str(output)]
    result = runner.invoke(app, [*argv, "--engine", engine])
    assert result.exit_code == 0, result.output
    name = "k" if command == "rename" else "id"
    rows = [f"{i},{i if i >= start else ''}\r\n" for i in range(30_000)]
    assert output.read_bytes().decode() == f"{name},z\r\n" + "".join(rows)


# Later records name their fields in another order: DuckDB adds new columns at the end.
GROWING = [
    {"n": n, "b": "x", **({"mixed": n if n % 2 else str(n)})} if n < 25 else {"z": 1, "n": n}
    for n in range(40)
]
GROWING[30] = {"y": "new", "b": "x", "z": 2, "n": 30, "a": None}
ROW_COMMANDS = {
    "convert": ["convert", "{in}", "{out}", "--batch-size", "10"],
    "threads": ["convert", "{in}", "{out}", "--batch-size", "10", "--threads", "2"],
    "rename": ["rename", "{in}", "--pattern", "^q$", "--replacement", "w", "--output", "{out}"],
    "fill": ["fill", "{in}", "--fields", "b", "--value", "", "--output", "{out}"],
    "head": ["head", "{in}", "--limit", "40", "--output", "{out}"],
    "dedup": ["dedup", "{in}", "--key-fields", "n", "--output", "{out}"],
    "sort": ["sort", "{in}", "--by", "n", "--numeric", "n", "--output", "{out}"],
}


@pytest.mark.parametrize("extension", ["csv", "tsv.gz"])
@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
@pytest.mark.parametrize("mixed", [False, True], ids=["one type", "mixed types"])
@pytest.mark.parametrize("command", sorted(ROW_COMMANDS))
def test_engines_write_the_same_csv(tmp_path, small_batches, command, mixed, engine, extension):
    """A field of mixed types sends the file to the Python engine, whatever ``--engine`` says."""
    records = [
        {k: v for k, v in row.items() if mixed or k != "mixed"} for row in map(dict, GROWING)
    ]
    source = _jsonl(tmp_path / "in.jsonl", records)
    output = tmp_path / f"out.{extension}"
    values = {"{in}": source, "{out}": str(output)}
    argv = [values.get(part, part) for part in ROW_COMMANDS[command]]
    if command != "dedup":
        argv += ["--engine", engine]
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.output
    header = ["n", "b", *(["mixed"] if mixed else []), "z", "y", "a"]
    cells = [["" if row.get(k) is None else str(row[k]) for k in header] for row in records]
    assert _csv(output) == [header, *cells]
    assert _leftovers(tmp_path) == []


# Operations that drop, reorder or extend records: the columns are those of the input, as in
# DuckDB, not the fields of the records in the order in which they are written.
COLUMNS = {
    "where": (["convert", "{in}", "{out}", "--where", "n < 3"], "n,b,z,y"),
    "where none": (["convert", "{in}", "{out}", "--where", "n < 0"], "n,b,z,y"),
    "add": (["convert", "{in}", "{out}", "--add", "total = n + 1"], "n,b,z,y,total"),
    "add in place": (["convert", "{in}", "{out}", "--add", "z = coalesce(z, 0)"], "n,b,z,y"),
    "select": (["select", "{in}", "--where", "n > 30", "--output", "{out}"], "n,b,z,y"),
    "sort": (
        ["sort", "{in}", "--by", "n", "--numeric", "n", "--desc", "--output", "{out}"],
        "n,b,z,y",
    ),
    "reverse": (["reverse", "{in}", "--output", "{out}"], "n,b,z,y"),
}


@pytest.mark.parametrize("start", [2, 25], ids=["early field", "late field"])
@pytest.mark.parametrize("command", sorted(COLUMNS))
def test_engines_write_the_same_csv_columns(tmp_path, small_batches, command, start):
    records = [{"n": n, "b": "x"} if n < start else {"z": n, "n": n, "b": "y"} for n in range(40)]
    records[35]["y"] = 1
    source = _jsonl(tmp_path / "in.jsonl", records)
    argv, header = COLUMNS[command]
    texts = {}
    for engine in ("duckdb", "python"):
        output = tmp_path / f"{engine}.csv"
        values = {"{in}": source, "{out}": str(output)}
        result = runner.invoke(app, [*(values.get(a, a) for a in argv), "--engine", engine])
        assert result.exit_code == 0, result.output
        texts[engine] = output.read_bytes().decode()
    assert texts["python"].splitlines()[0] == header
    assert texts["python"] == texts["duckdb"]


@pytest.mark.parametrize("step", ["_decompress", "GrowingCsvWriter._join_parts"])
def test_failure_while_the_header_is_rewritten_leaves_no_file(
    tmp_path, small_batches, monkeypatch, step
):
    def fail(*args):
        raise OSError("No space left on device")

    source = _jsonl(tmp_path / "in.jsonl", [*({"n": n} for n in range(39)), {"n": 0, "late": 1}])
    monkeypatch.setattr(f"undatum.common.late_fields.{step}", fail)
    argv = ["dedup", source, "--key-fields", "n", "--output", str(tmp_path / "out.csv.gz")]
    result = runner.invoke(app, [*argv, "--engine", "python"])
    assert result.exit_code != 0
    assert os.listdir(tmp_path) == ["in.jsonl"]


@pytest.mark.parametrize("extension", ["csv", "csv.gz"])
def test_header_has_fields_that_only_dropped_records_have(tmp_path, small_batches, extension):
    source = _jsonl(tmp_path / "in.jsonl", [*({"n": n} for n in range(39)), {"late": 1, "n": 0}])
    output = tmp_path / f"out.{extension}"
    argv = ["dedup", source, "--key-fields", "n", "--output", str(output), "--engine", "python"]
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.output
    data = output.read_bytes()
    lines = (gzip.decompress(data) if extension.endswith("gz") else data).decode().split("\r\n")
    assert lines == ["n,late", *(f"{n}," for n in range(39)), ""]
    assert sorted(os.listdir(tmp_path)) == ["in.jsonl", output.name]


def test_external_sort_keeps_the_column_order(tmp_path, monkeypatch):
    monkeypatch.setattr("undatum.cmds.sorter.DEFAULT_RUN_SIZE", 2)
    source = _jsonl(tmp_path / "in.jsonl", [{"n": 1}, {"n": 2}, {"z": 1, "n": 3}])
    output = tmp_path / "out.csv"
    argv = ["sort", source, "--by", "n", "--desc", "--low-memory"]
    result = runner.invoke(app, [*argv, "--engine", "python", "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert output.read_bytes() == b"n,z\r\n3,1\r\n2,\r\n1,\r\n"


def test_partitioned_csv_keeps_late_fields(tmp_path):
    records = [{"k": "a", "n": n, **({"z": n} if n >= 2500 else {})} for n in range(3000)]
    source = _jsonl(tmp_path / "in.jsonl", records)
    output = tmp_path / "parts"
    argv = ["convert", source, str(output), "--partition-by", "k", "-O", "csv"]
    result = runner.invoke(app, [*argv, "--engine", "python"])
    assert result.exit_code == 0, result.output
    rows = _csv(output / "k=a" / "data_0.csv")
    assert [len(rows), rows[0], rows[1], rows[-1]] == [3001, ["n", "z"], ["0", ""], ["2999"] * 2]


def test_convert_finds_late_fields_whatever_the_path(tmp_path, monkeypatch):
    """iterabledata takes "./out.csv" for a file that is not flat, and never looked for fields."""
    monkeypatch.chdir(tmp_path)
    source = _jsonl(tmp_path / "in.jsonl", [{"a": 1}, {"a": 2, "b": 3}])
    Converter().convert(source, "./out.csv", {"engine": "python"})
    assert (tmp_path / "out.csv").read_bytes() == b"a,b\r\n1,\r\n2,3\r\n"


# --------------------------------------------------------------- failed conversions of any format


@pytest.mark.parametrize("extra", [{}, {"threads": 2}, {"atomic": True}], ids=str)
@pytest.mark.parametrize("old", [None, b"older output"], ids=["new", "existing"])
@pytest.mark.parametrize("extension", ["csv", "csv.gz", "jsonl", "parquet", "xlsx"])
def test_failed_convert_leaves_no_partial_file(tmp_path, extension, old, extra):
    source = tmp_path / "in.jsonl"
    source.write_text('{"a": 1}\n' * 30 + '{"a": 1, "z": 2}\n' * 30 + '{"a": \n', encoding="utf8")
    output = tmp_path / f"out.{extension}"
    if old is not None:
        output.write_bytes(old)
    with pytest.raises(Exception):  # noqa: B017 - the reader's own error
        Converter().convert(
            str(source), str(output), {"engine": "python", "batch_size": 10, **extra}
        )
    assert sorted(os.listdir(tmp_path)) == ["in.jsonl"] + ([output.name] if old else [])
    assert old is None or output.read_bytes() == old


def test_failed_file_of_a_bulk_convert_leaves_no_partial_file(tmp_path):
    (tmp_path / "in").mkdir()
    _jsonl(tmp_path / "in" / "good.jsonl", [{"a": 1}] * 15 + [{"b": 2}])
    (tmp_path / "in" / "bad.jsonl").write_text('{"a": 1}\n' * 15 + '{"a": \n', encoding="utf8")
    for threads in (None, 2):
        output = tmp_path / f"out{threads}"
        options = {"batch_size": 10, "threads": threads}
        with pytest.raises(ConversionError, match="1 of 2 files"):
            Converter().bulk_convert(str(tmp_path / "in"), str(output), options, to_ext="csv")
        assert os.listdir(output) == ["good.csv"]
        assert _csv(output / "good.csv") == [["a", "b"], *[["1", ""]] * 15, ["", "2"]]


def test_convert_still_adds_to_an_existing_database(tmp_path):
    source = _jsonl(tmp_path / "t.jsonl", [{"a": 1}])
    database = tmp_path / "t.sqlite"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE other (x)")
    conn.close()
    Converter().convert(source, str(database), {"engine": "python"})
    with sqlite3.connect(database) as conn:
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    conn.close()
    assert ("other",) in tables and len(tables) == 2


def test_atomic_convert_writes_compressed_files(tmp_path):
    source = _jsonl(tmp_path / "in.jsonl", [{"a": 1}])
    output = tmp_path / "out.csv.gz"
    Converter().convert(source, str(output), {"engine": "python", "atomic": True})
    assert _csv(output) == [["a"], ["1"]]
