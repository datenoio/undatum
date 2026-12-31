"""``stats`` lists the same fields with the same types on every engine."""

import contextlib
import csv
import datetime
import decimal
import json
import sqlite3

import avro.schema
import bson
import duckdb
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from avro.datafile import DataFileWriter
from avro.io import DatumWriter
from pyarrow import orc
from typer.testing import CliRunner

from undatum.cmds.statistics import StatProcessor
from undatum.cmds.statistics.engine import stats_type_names
from undatum.common.field_types import column_types, infer_json_types, merge_kinds, parquet_types
from undatum.common.parallel_workers import merge_stats_partials, stats_accumulate_chunk
from undatum.core import app
from undatum.utils import iter_fields

ENGINES = [("auto", None), ("duckdb", None), ("python", None), ("python", 2)]


def _write(folder, fmt, rows):
    path = folder / f"data.{fmt}"
    if fmt == "csv":
        with open(path, "w", newline="", encoding="utf8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    elif fmt == "json":
        path.write_text(json.dumps(rows), encoding="utf8")
    else:
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
    return path


def _profile(path, engine, threads=None, **options):
    return StatProcessor().stats(
        str(path),
        {"engine": engine, "threads": threads, "quiet": True, "no_progress": True, **options},
    )


def _check(path, count, expected, engines=ENGINES):
    for engine, threads in engines:
        profile = _profile(path, engine, threads)
        assert profile["count"] == count, (engine, threads)
        assert profile["fieldtypes"] == expected, (engine, threads)
        assert [field["key"] for field in profile["fields"]] == list(expected), (engine, threads)
        assert profile["num_fields"] == len(expected), (engine, threads)


@pytest.mark.parametrize("fmt", ["csv", "jsonl", "json"])
@pytest.mark.parametrize(("engine", "threads"), ENGINES)
def test_one_letter_field(tmp_path, fmt, engine, threads):
    source = _write(tmp_path, fmt, [{"a": 1}, {"a": 2}])
    args = ["stats", str(source), "--engine", engine, "--format-out", "json"]
    if threads:
        args += ["--threads", str(threads)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    profile = json.loads(result.stdout)
    assert (profile["count"], profile["num_fields"]) == (2, 1)
    assert profile["fieldtypes"] == {"a": "int"}
    assert [field["key"] for field in profile["fields"]] == ["a"]


@pytest.mark.parametrize("fmt", ["csv", "jsonl", "json"])
def test_any_field_name_is_listed(tmp_path, fmt):
    rows = [
        {"a": 1, "2020": 5, "7": "x", "2021_x": 1.5, "_id": "i1", "None": True, 'q"t': 1, "é": "u"},
        {
            "a": 2,
            "2020": 6,
            "7": "y",
            "2021_x": 2.5,
            "_id": "i2",
            "None": False,
            'q"t': 2,
            "é": "v",
        },
    ]
    expected = {
        "a": "int",
        "2020": "int",
        "7": "str",
        "2021_x": "float",
        "_id": "str",
        "None": "bool",
        'q"t': "int",
        "é": "str",
    }
    _check(_write(tmp_path, fmt, rows), 2, expected)


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
def test_names_with_dots(tmp_path, fmt):
    rows = [{"a.b": 1, ".c": "x", "d": 2}, {"a.b": 3, ".c": "y", "d": 4}]
    _check(_write(tmp_path, fmt, rows), 2, {"a.b": "int", ".c": "str", "d": "int"})


@pytest.mark.parametrize("fmt", ["jsonl", "json"])
def test_nested_fields(tmp_path, fmt):
    rows = [{"u": {"n": f"n{i}", "2": i}, "t": ["x", "y"], "e": [], "z": None} for i in range(3)]
    expected = {"u": "str", "u.n": "str", "u.2": "int", "t": "str", "e": "str", "z": "str"}
    _check(_write(tmp_path, fmt, rows), 3, expected)


def test_members_duckdb_does_not_list(tmp_path):
    """Lists of objects, objects read as maps, and objects among other values."""
    rows = [{"i": [{"s": 1}, {"s": 2}], "m": {f"k{n}": n}, "x": n} for n in range(300)]
    rows[0]["x"] = {"y": "z"}
    source = _write(tmp_path, "jsonl", rows)
    profiles = [_profile(source, engine)["fieldtypes"] for engine in ("duckdb", "python")]
    assert profiles[0] == profiles[1]
    assert {"i", "i.s", "m", "m.k0", "m.k299", "x", "x.y"} <= set(profiles[0])


def test_json_values_keep_their_types(tmp_path):
    rows = [
        {
            "code": f"00{n}",
            "num": f"{n + 10}",
            "yes": "true",
            "day": f"2020-01-0{n}",
            "at": f"2020-01-0{n}T10:00:00",
            "dots": f"0{n}.12.2020",
            "some": "2020-01-01" if n > 1 else "",
            "mix": n if n > 1 else "a",
            "real": n if n > 1 else 1.5,
        }
        for n in range(1, 5)
    ]
    expected = dict.fromkeys(rows[0], "str") | {"day": "date", "at": "datetime", "real": "float"}
    _check(_write(tmp_path, "jsonl", rows), 4, expected)


@pytest.mark.parametrize(
    ("records", "kind"), [(["abc", "x", "12"], "str"), ([1, 2, 3], "int"), ([[1, "x"]], "str")]
)
def test_records_that_are_not_objects(tmp_path, records, kind):
    """A text record is no list of one-letter fields."""
    _check(_write(tmp_path, "json", records), len(records), {"json": kind})


def test_types_of_all_chunks_are_merged(tmp_path):
    rows = [{"a": n, "b": n} for n in range(40)] + [{"a": 1.5, "b": "x"}]
    source = _write(tmp_path, "jsonl", rows)
    profile = _profile(source, "python", 2, batch_size=10)
    assert profile["fieldtypes"] == {"a": "float", "b": "str"}
    assert profile["fieldtypes"] == _profile(source, "duckdb")["fieldtypes"]


def test_parallel_and_sequential_aggregates_are_equal():
    rows = [{"a": n % 3, "u": {"n": n}, "t": [n % 2]} for n in range(20)]
    whole = stats_accumulate_chunk((rows, True))
    merged = merge_stats_partials([stats_accumulate_chunk((rows[i::4], True)) for i in range(4)])
    assert merged[1:] == whole[1:]
    for key, stats in whole[0].items():
        assert merged[0][key] == stats
    assert whole[0]["t"]["n_uniq"] == 2


def test_strings_after_many_dates_are_not_dates():
    dates = {f"2020-01-01T{n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}": 1 for n in range(1500)}
    kinds = {"f": {"string", "null"}}
    assert infer_json_types({"f": {**dates, None: 1}}, kinds) == {"f": "datetime"}
    assert infer_json_types({"f": {**dates, "x": 1}}, kinds) == {"f": "string"}


def test_flatten_nested_counts_values_once(tmp_path):
    source = _write(tmp_path, "jsonl", [{"u": {"n": n}, "i": [{"s": n}]} for n in range(3)])
    profile = _profile(source, "auto", flatten_nested=True)
    assert profile["fieldtypes"] == {"u": "str", "u.n": "int", "i": "str", "i.s": "int"}
    assert {stats["total"] for stats in profile["debug"]["fielddata"].values()} == {3}
    profile = _profile(source, "auto", flatten_nested=True, keep_nested_parents=False)
    assert set(profile["fieldtypes"]) == {"u.n", "i.s"}


def test_iter_fields():
    record = {"a": {"b": 1}, "l": [{"c": 2}, 3], "_id": None, 5: "x"}
    assert list(iter_fields(record)) == [
        ("a", {"b": 1}),
        ("a.b", 1),
        ("l", [{"c": 2}, 3]),
        ("l.c", 2),
        ("_id", None),
        ("5", "x"),
    ]
    assert list(iter_fields("abc")) == [("json", "abc")]
    assert list(iter_fields(None)) == []


DAYS = [datetime.date(2020, 1, 1), datetime.date(2020, 1, 2)]
UX = pa.struct([("x", pa.int64())])
TIMES = [datetime.datetime(2020, 1, 1, 10), datetime.datetime(2020, 1, 2)]


def _parquet_columns():
    """Two values of every type of column, and the stats type of the column."""
    members = pa.struct([("n", pa.string()), ("d", pa.date32()), ("u", pa.struct([("x", "int8")]))])
    items = pa.list_(pa.struct([("s", pa.string())]))
    pairs = pa.map_(pa.string(), pa.string())
    numbers = [decimal.Decimal(1), decimal.Decimal(2)]
    columns = {
        "num": (pa.array(["12", "13"]), "str"),
        "code": (pa.array(["007", "008"]), "str"),
        "real": (pa.array(["1.5", "2.5"], pa.large_string()), "str"),
        "yes": (pa.array(["true", "false"]), "str"),
        "day": (pa.array(["2020-01-01", "2020-01-02"]), "str"),
        "at": (pa.array(["2020-01-01T10:00:00", None]), "str"),
        "category": (pa.array(["1", "2"]).dictionary_encode(), "str"),
        "int8": (pa.array([1, 2], pa.int8()), "int"),
        "uint64": (pa.array([1, 2**64 - 1], pa.uint64()), "int"),
        "float32": (pa.array([1.0, 2.0], pa.float32()), "float"),
        "float64": (pa.array([1.0, None], pa.float64()), "float"),
        "decimal": (pa.array(numbers, pa.decimal128(10, 0)), "float"),
        "decimal2": (pa.array(numbers, pa.decimal128(10, 2)), "float"),
        "bool": (pa.array([True, None]), "bool"),
        "date": (pa.array(DAYS, pa.date32()), "date"),
        "ms": (pa.array(TIMES, pa.timestamp("ms")), "datetime"),
        "ns": (pa.array(TIMES, pa.timestamp("ns")), "datetime"),
        "utc": (pa.array(TIMES, pa.timestamp("us", tz="UTC")), "datetime"),
        "midnight": (pa.array(DAYS).cast(pa.timestamp("us")), "datetime"),
        "time": (pa.array([datetime.time(10), datetime.time(11)], pa.time64("us")), "str"),
        "duration": (pa.array([datetime.timedelta(1), None], pa.duration("us")), "int"),
        "binary": (pa.array([b"12", b"\xff"], pa.binary()), "str"),
        "null": (pa.nulls(2), "str"),
        "list": (pa.array([["1"], ["2"]], pa.list_(pa.string())), "str"),
        "map": (pa.array([[("k", "1")], []], pairs), "str"),
        "items": (pa.array([[{"s": "1"}], []], items), {"": "str", ".s": "str"}),
        "struct": (
            pa.array([None, {"n": "1", "d": DAYS[0], "u": {"x": 1}}], members),
            {"": "str", ".n": "str", ".d": "date", ".u": "str", ".u.x": "int"},
        ),
    }
    if hasattr(pa, "uuid"):  # pyarrow 18
        ids = pa.array([bytes(16), bytes(range(16))], pa.binary(16))
        columns["uuid"] = (pa.ExtensionArray.from_storage(pa.uuid(), ids), "str")
    return columns


def _write_parquet(folder, change=lambda column: column, names=None):
    """A Parquet file of :func:`_parquet_columns` and the expected type of each field."""
    columns = {k: v for k, v in _parquet_columns().items() if names is None or k in names}
    expected = {}
    for name, (_, kinds) in columns.items():
        kinds = kinds if isinstance(kinds, dict) else {"": kinds}
        expected.update({f"{name}{member}": kind for member, kind in kinds.items()})
    path = folder / "data.parquet"
    pq.write_table(pa.table({name: change(column) for name, (column, _) in columns.items()}), path)
    return path, expected


PARQUET_ROWS = {
    "values": (2, lambda column: column),
    "nulls": (2, lambda column: pa.nulls(2, column.type)),
    "empty": (0, lambda column: column.slice(0, 0)),
}


@pytest.mark.parametrize("rows", PARQUET_ROWS)
def test_parquet_columns_keep_their_types(tmp_path, rows):
    """Text is no number or date, and fields without values have their type too."""
    count, change = PARQUET_ROWS[rows]
    source, expected = _write_parquet(tmp_path, change)
    _check(source, count, expected)


@pytest.mark.parametrize("name", [name for name in _parquet_columns() if name != "items"])
def test_parquet_types_are_those_of_duckdb(tmp_path, name):
    """Compared with DuckDB itself: ``stats`` may leave a file to the Python engine."""
    source, expected = _write_parquet(tmp_path, names=[name])
    if name == "struct":  # column_types() does not list the members of a struct in a struct
        members = pa.struct([("n", pa.string()), ("d", pa.date32())])
        pq.write_table(pa.table({name: pa.array([None, {"n": "1"}], members)}), source)
        expected = {"struct": "str", "struct.n": "str", "struct.d": "date"}
    with duckdb.connect() as conn:
        types = column_types(conn, f"'{source}'", text_values=False)
    assert stats_type_names(types) == expected
    assert stats_type_names(parquet_types(pq.read_schema(source))) == expected


def test_parquet_types_of_all_chunks(tmp_path):
    source = tmp_path / "data.parquet"
    rows = [{"u": None if n < 30 else {"x": n}, "s": str(n)} for n in range(40)]
    pq.write_table(pa.Table.from_pylist(rows, pa.schema([("u", UX), ("s", pa.string())])), source)
    profile = _profile(source, "python", 2, batch_size=10)
    assert list(profile["fieldtypes"].items()) == [("u", "str"), ("u.x", "int"), ("s", "str")]
    assert profile["fieldtypes"] == _profile(source, "duckdb")["fieldtypes"]


def test_flattened_parquet_has_no_parents(tmp_path):
    source = tmp_path / "data.parquet"
    pq.write_table(pa.table({"u": pa.array([{"x": 1}], UX), "s": ["12"]}), source)
    profile = _profile(source, "auto", flatten_nested=True, keep_nested_parents=False)
    assert profile["fieldtypes"] == {"u.x": "int", "s": "str"}


# Values of the types most formats have, and how stats reports them.
TYPED_ROWS = [
    {"num": f"1{n}", "code": f"00{n}", "day": f"2020-01-0{n}", "i": n, "f": n + 0.5, "b": n > 1}
    | {"date": DAYS[n - 1], "time": TIMES[n - 1], "dec": decimal.Decimal(f"{n}.50"), "raw": b"1"}
    for n in (1, 2)
]
TYPED = {"num": "str", "code": "str", "day": "str", "i": "int", "f": "float", "b": "bool"}
TYPED |= {"date": "date", "time": "datetime", "dec": "float", "raw": "str"}


def _write_typed(path, fmt):
    if fmt == "orc":
        orc.write_table(pa.Table.from_pylist(TYPED_ROWS), path)
    elif fmt == "arrow":
        table = pa.Table.from_pylist(TYPED_ROWS)
        with pa.ipc.new_file(path, table.schema) as writer:
            writer.write_table(table)
    elif fmt == "avro":
        kinds = {"i": "long", "f": "double", "b": "boolean", "raw": "bytes"}
        kinds["date"] = {"type": "int", "logicalType": "date"}
        kinds["time"] = {"type": "long", "logicalType": "timestamp-millis"}
        kinds["dec"] = {"type": "bytes", "logicalType": "decimal", "precision": 9, "scale": 2}
        fields = [{"name": name, "type": kinds.get(name, "string")} for name in TYPED]
        schema = avro.schema.parse(json.dumps({"type": "record", "name": "r", "fields": fields}))
        with DataFileWriter(open(path, "wb"), DatumWriter(), schema) as writer:
            for row in TYPED_ROWS:
                writer.append(row | {"time": row["time"].replace(tzinfo=datetime.UTC)})
    elif fmt == "bson":  # no type for a date without a time
        rows = [row | {"date": 0, "dec": bson.Decimal128(row["dec"])} for row in TYPED_ROWS]
        path.write_bytes(b"".join(bson.encode(row) for row in rows))
    else:
        book = openpyxl.Workbook()
        for row in [list(TYPED), *([*row.values()] for row in TYPED_ROWS)]:
            book.active.append([None if value == b"1" else value for value in row])
        book.save(path)


@pytest.mark.parametrize("fmt", ["orc", "arrow", "avro", "bson", "xlsx"])
def test_formats_with_types_for_dates_keep_strings(tmp_path, fmt):
    source = tmp_path / f"data.{fmt}"
    _write_typed(source, fmt)
    _check(source, 2, TYPED | {"date": "int"} if fmt == "bson" else TYPED)


def test_sqlite_strings_may_be_dates(tmp_path):
    """SQLite has no type for dates: they are text, as in JSON."""
    source = tmp_path / "data.sqlite"
    with contextlib.closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("CREATE TABLE t (num TEXT, day DATE, at DATETIME, i INTEGER, f REAL, x)")
        rows = [("12", "2020-01-01", "2020-01-01 10:00:00", 1, 1.5, "1")]
        rows += [("13", "2020-01-02", None, 2, 2.5, 2)]
        conn.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", rows)
    expected = {"num": "str", "day": "date", "at": "datetime", "i": "int", "f": "float", "x": "str"}
    _check(source, 2, expected)


def test_msgpack_strings_may_be_dates(tmp_path):
    msgpack = pytest.importorskip("msgpack")
    source = tmp_path / "data.msgpack"
    rows = [{"num": "12", "day": f"2020-01-0{n}", "at": msgpack.Timestamp(n)} for n in (1, 2)]
    source.write_bytes(b"".join(msgpack.packb(row) for row in rows))
    _check(source, 2, {"num": "str", "day": "date", "at": "datetime"})


def test_xml_values_are_text(tmp_path):
    source = tmp_path / "data.xml"
    source.write_text("<r><i><n>12</n><d>2020-01-01</d></i><i><n>13</n><d>2020-01-02</d></i></r>")
    assert _profile(source, "auto", tagname="i")["fieldtypes"] == {"n": "int", "d": "date"}


def test_merge_kinds():
    assert merge_kinds(set()) == merge_kinds({"null"}) == "null"
    assert merge_kinds({"null", "date"}) == "date"
    assert merge_kinds({"integer", "number"}) == "number"
    assert merge_kinds({"integer", "string"}) == "object"
