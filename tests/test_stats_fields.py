"""``stats`` lists the same fields with the same types on every engine."""

import csv
import json

import pytest
from typer.testing import CliRunner

from undatum.cmds.statistics import StatProcessor
from undatum.common.field_types import infer_json_types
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
