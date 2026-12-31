"""convert gives the same records whether DuckDB or the Python engine writes the output."""

from __future__ import annotations

import csv
import datetime
import gzip
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from undatum.core import app

runner = CliRunner()

TEXT_ROWS = [
    {"id": "1", "name": "Alice", "note": 'say "hi"', "city name": "Berlin", "code": "007"},
    {"id": "2", "name": "", "note": "a,b", "city name": "Paris", "code": ""},
    {"id": "3", "name": "Écrit", "note": "line\nbreak", "city name": "", "code": "1.50"},
    {"id": "4", "name": "Компания", "note": "tab\there", "city name": "Rome", "code": "x"},
]

TYPED_ROWS = [
    {"n": 1, "x": 1.5, "flag": True, "s": "a", "ts": datetime.datetime(2020, 1, 2, 3, 4, 5)},
    {"n": 2, "x": None, "flag": False, "s": None, "ts": None},
]

NUMERIC_ROWS = [
    {
        "n": 1,
        "big": 9007199254740993,
        "x": 0.1 + 0.2,
        "flag": True,
        "s": "a",
        "day": datetime.date(2024, 2, 29),
    },
    {"n": -2, "big": None, "x": 1e-7, "flag": False, "s": None, "day": None},
]

OUTPUTS = ["csv", "tsv", "jsonl", "json", "parquet", "csv.gz", "jsonl.zst"]


def _write_input(directory, kind):
    if kind == "csv":
        path = directory / "in.csv"
        with open(path, "w", newline="", encoding="utf8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(TEXT_ROWS[0]))
            writer.writeheader()
            writer.writerows(TEXT_ROWS)
    elif kind == "jsonl":
        path = directory / "in.jsonl"
        lines = [json.dumps(row, ensure_ascii=False) for row in TEXT_ROWS]
        path.write_text("\n".join(lines) + "\n", encoding="utf8")
    elif kind == "parquet":
        path = directory / "in.parquet"
        pq.write_table(pa.Table.from_pylist(TEXT_ROWS), path)
    elif kind == "numeric":
        path = directory / "numeric.parquet"
        pq.write_table(pa.Table.from_pylist(NUMERIC_ROWS), path)
    else:  # typed parquet: numbers, booleans, timestamps and nulls
        path = directory / "typed.parquet"
        pq.write_table(pa.Table.from_pylist(TYPED_ROWS), path)
    return path


def _read_output(path):
    name = path.name
    opener = gzip.open if name.endswith(".gz") else open
    if name.endswith(".zst"):
        import zstandard

        text = zstandard.ZstdDecompressor().decompress(path.read_bytes(), 1 << 24).decode()
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    if name.endswith(".parquet"):
        return pq.read_table(path).to_pylist()
    if ".csv" in name or name.endswith(".tsv"):
        with opener(path, "rt", newline="", encoding="utf8") as handle:
            delimiter = "\t" if name.endswith(".tsv") else ","
            return list(csv.DictReader(handle, delimiter=delimiter))
    if name.endswith(".json"):
        return json.loads(path.read_text(encoding="utf8"))
    with opener(path, "rt", encoding="utf8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _convert(source, target, engine):
    result = runner.invoke(app, ["convert", str(source), str(target), "--engine", engine])
    assert result.exit_code == 0, result.output
    return _read_output(target)


@pytest.mark.parametrize("output", OUTPUTS)
@pytest.mark.parametrize("kind", ["csv", "jsonl", "parquet", "numeric", "typed"])
def test_engines_write_the_same_records(tmp_path, kind, output):
    source = _write_input(tmp_path, kind)
    expected = _convert(source, tmp_path / f"python.{output}", "python")
    assert _convert(source, tmp_path / f"auto.{output}", "auto") == expected


@pytest.mark.parametrize("output", ["jsonl", "csv", "parquet"])
def test_text_inputs_are_written_by_duckdb(tmp_path, caplog, output):
    source = _write_input(tmp_path, "csv")
    with caplog.at_level("INFO", logger="undatum.cmds.converter"):
        _convert(source, tmp_path / f"out.{output}", "auto")
    assert any("written by DuckDB" in message for message in caplog.messages)


def test_values_duckdb_writes_differently_use_the_python_writer(tmp_path, caplog):
    source = _write_input(tmp_path, "typed")
    with caplog.at_level("DEBUG", logger="undatum.cmds.converter"):
        _convert(source, tmp_path / "out.csv", "auto")
    assert not any("written by DuckDB" in message for message in caplog.messages)


def test_empty_csv_fields_stay_empty_strings_in_json(tmp_path):
    source = _write_input(tmp_path, "csv")
    records = _convert(source, tmp_path / "out.jsonl", "auto")
    assert records[1]["name"] == ""
    assert records[1]["code"] == ""


@pytest.mark.parametrize("engine", ["auto", "python"])
def test_times_survive_conversion_to_json_lines(tmp_path, engine):
    # iterabledata JSON writers wrote null for TIME values before 1.1; DuckDB keeps them. DuckDB
    # writes the file: pyarrow 16 (the lowest-dependency CI job) writes a TIME column that
    # DuckDB reads as TIME WITH TIME ZONE.
    import duckdb

    source = tmp_path / "times.parquet"
    duckdb.sql(f"COPY (SELECT TIME '10:00:00.123456' AS at) TO '{source}' (FORMAT parquet)")
    assert _convert(source, tmp_path / "out.jsonl", engine) == [{"at": "10:00:00.123456"}]


# JSON Lines whose values DuckDB's own type detection changes or drops (it samples 20,480
# records); test_ops_contract.py has more of them.
LATE = 29_000
JSON_INPUTS = {
    "late_values_after_nulls": [{"a": 1, "b": None}] * LATE + [{"a": 1, "b": 7}],
    "late_decimal": [{"a": 1}] * LATE + [{"a": 2.5}],
    "late_field": [{"a": 1}] * LATE + [{"a": 1, "b": 3}],
    "dates_times_uuids": [
        {
            "date": "31-12-2020",
            "time": "10:30",
            "epoch": "epoch",
            "at": "2020-01-01 10:00:00",
            "id": "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11",
        }
    ],
    "nested_date": [{"a": {"day": "31-12-2020"}, "b": ["10:30"]}],
    "whole_numbers_among_decimals": [{"a": 1}, {"a": 2.5}],
    "mixed_types": [{"a": 1}, {"a": "x"}, {"a": None}, {"a": {"k": 1.0}}],
    "missing_keys": [{"a": 1, "b": 2}, {"a": 2}, {"b": None}],
}


def _write_json_lines(directory, name):
    path = directory / f"{name}.jsonl"
    lines = [json.dumps(row) for row in JSON_INPUTS[name]]
    path.write_text("\n".join(lines) + "\n", encoding="utf8")
    return path


@pytest.mark.parametrize("output", ["jsonl", "json", "jsonl.zst"])
@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
@pytest.mark.parametrize("name", sorted(JSON_INPUTS))
def test_json_values_survive_conversion(tmp_path, name, engine, output):
    source = _write_json_lines(tmp_path, name)
    records = _convert(source, tmp_path / f"out.{output}", engine)
    assert repr(records) == repr(JSON_INPUTS[name])  # tells 1 from 1.0


@pytest.mark.parametrize("engine", ["auto", "duckdb"])
def test_json_becomes_parquet_without_loss(tmp_path, engine):
    rows = {name: JSON_INPUTS[name] for name in JSON_INPUTS if name != "mixed_types"}
    for name, expected in rows.items():
        source = _write_json_lines(tmp_path, name)
        fields = dict.fromkeys(field for row in expected for field in row)
        records = _convert(source, tmp_path / f"{name}.parquet", engine)
        # Parquet has one type per column: 1 == 1.0, and a missing key is null.
        assert records == [{field: row.get(field) for field in fields} for row in expected], name


def test_mixed_json_values_are_json_text_in_parquet(tmp_path):
    source = _write_json_lines(tmp_path, "mixed_types")
    records = _convert(source, tmp_path / "out.parquet", "auto")
    values = [None if row["a"] is None else json.loads(row["a"]) for row in records]
    assert repr(values) == repr([row["a"] for row in JSON_INPUTS["mixed_types"]])


@pytest.mark.parametrize("name", sorted(set(JSON_INPUTS) - {"late_field", "nested_date"}))
def test_json_becomes_the_same_csv(tmp_path, name):
    # Not late_field: the Python engine takes the header from the first records and fails.
    source = _write_json_lines(tmp_path, name)
    expected = _convert(source, tmp_path / "python.csv", "python")
    for engine in ("auto", "duckdb"):
        assert _convert(source, tmp_path / f"{engine}.csv", engine) == expected


@pytest.mark.parametrize("engine", ["auto", "python"])
def test_partitions_keep_json_values(tmp_path, engine):
    source = tmp_path / "in.jsonl"
    rows = [{"k": "a", "day": "31-12-2020"}, {"k": "b", "day": "01-01-2021", "n": 1}]
    source.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
    target = tmp_path / "parts"
    args = ["convert", str(source), str(target), "--partition-by", "k", "--format-out", "jsonl"]
    result = runner.invoke(app, [*args, "--engine", engine])
    assert result.exit_code == 0, result.output
    written = [row for path in sorted(target.rglob("*.jsonl")) for row in _read_output(path)]
    assert written == [{"day": "31-12-2020"}, {"day": "01-01-2021", "n": 1}]


@pytest.mark.parametrize("output", ["jsonl", "parquet", "csv"])
def test_json_dates_are_written_by_duckdb(tmp_path, caplog, output):
    source = _write_json_lines(tmp_path, "dates_times_uuids")
    with caplog.at_level("INFO", logger="undatum.cmds.converter"):
        _convert(source, tmp_path / f"out.{output}", "auto")
    assert any("written by DuckDB" in message for message in caplog.messages)


# ``.json`` files that are no array: DuckDB alone would give an object as one record, and only
# DuckDB reads JSON Lines.
ITEMS = [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
JSON_FILES = {
    "object": json.dumps({"total": 2, "items": ITEMS}),
    "indented_object": json.dumps({"total": 2, "items": ITEMS}, indent=2),
    "lines": "".join(json.dumps(row) + "\n" for row in ITEMS),
}


@pytest.mark.parametrize("output", ["jsonl", "json", "csv", "parquet"])
@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
@pytest.mark.parametrize("name", sorted(JSON_FILES))
def test_json_files_give_the_records_inside(tmp_path, name, engine, output):
    source = tmp_path / "in.json"
    source.write_text(JSON_FILES[name], encoding="utf8")
    expected = [{**row, "id": str(row["id"])} for row in ITEMS] if output == "csv" else ITEMS
    assert _convert(source, tmp_path / f"out.{output}", engine) == expected


@pytest.mark.parametrize("engine", ["auto", "duckdb", "python"])
@pytest.mark.parametrize("name", sorted(JSON_FILES))
def test_json_files_are_partitioned_by_the_records_inside(tmp_path, name, engine):
    source = tmp_path / "in.json"
    source.write_text(JSON_FILES[name], encoding="utf8")
    target = tmp_path / "parts"
    args = ["convert", str(source), str(target), "--partition-by", "id", "--format-out", "jsonl"]
    result = runner.invoke(app, [*args, "--engine", engine])
    assert result.exit_code == 0, result.output
    written = [row for path in sorted(target.rglob("*.jsonl")) for row in _read_output(path)]
    assert written == [{"name": "a"}, {"name": "b"}]


def test_bulk_convert_of_json_files(tmp_path):
    (tmp_path / "in").mkdir()
    for name, text in JSON_FILES.items():
        (tmp_path / "in" / f"{name}.json").write_text(text, encoding="utf8")
    args = ["convert", str(tmp_path / "in"), str(tmp_path / "out"), "--recursive"]
    result = runner.invoke(app, [*args, "--to-ext", "jsonl"])
    assert result.exit_code == 0, result.output
    for name in JSON_FILES:
        assert _read_output(tmp_path / "out" / f"{name}.jsonl") == ITEMS, name


# Values COPY writes as other JSON text than the Python engine, or as no JSON at all (NaN).
JSON_TEXT_VALUES = {
    "nan": ("'nan'::DOUBLE", "null"),
    "infinity": ("'-inf'::DOUBLE", "null"),
    "time": ("TIME '10:30:00.5'", '"10:30:00.500000"'),
    "nested_timestamp": (
        "{'at': TIMESTAMP '2020-01-02 03:04:05'}",
        '{"at":"2020-01-02T03:04:05"}',
    ),
    "nested_nan": ("{'x': ['nan'::DOUBLE, 1.5]}", '{"x":[null,1.5]}'),
    "nested_time": ("[TIME '10:30:00.5']", '["10:30:00.500000"]'),
    "nested_binary": ("{'b': 'ab'::BLOB}", '{"b":"YWI="}'),
    "large_double": ("1e16::DOUBLE", "1e+16"),
    "control_character": ("chr(27) || '[1m'", '"\\u001b[1m"'),
}


def _parquet_value(tmp_path, expr):
    import duckdb

    source = tmp_path / "value.parquet"
    query = f"SELECT 1 AS n, {expr} AS v UNION ALL SELECT 2, NULL ORDER BY n"
    duckdb.sql(f"COPY ({query}) TO '{source}' (FORMAT parquet)")
    return source


def _strict_json(text):
    def reject(constant):
        raise AssertionError(f"{constant} is not JSON")

    return json.loads(text, parse_constant=reject)


@pytest.mark.parametrize("engine", ["auto", "duckdb"])
@pytest.mark.parametrize("name", sorted(JSON_TEXT_VALUES))
def test_json_lines_have_the_python_engines_text(tmp_path, caplog, name, engine):
    expr, text = JSON_TEXT_VALUES[name]
    source = _parquet_value(tmp_path, expr)
    _convert(source, tmp_path / "python.jsonl", "python")
    with caplog.at_level("WARNING", logger="undatum"):
        _convert(source, tmp_path / "out.jsonl", engine)
    written = (tmp_path / "out.jsonl").read_text(encoding="utf8")
    assert written == (tmp_path / "python.jsonl").read_text(encoding="utf8")
    assert written == f'{{"n":1,"v":{text}}}\n{{"n":2,"v":null}}\n'
    assert not caplog.messages  # the Python engine takes over without a warning


@pytest.mark.parametrize("engine", ["auto", "duckdb"])
@pytest.mark.parametrize("name", sorted(JSON_TEXT_VALUES))
def test_json_arrays_have_the_python_engines_values(tmp_path, name, engine):
    # Only the space between records differs: COPY puts each one on its own line.
    source = _parquet_value(tmp_path, JSON_TEXT_VALUES[name][0])
    _convert(source, tmp_path / "python.json", "python")
    _convert(source, tmp_path / "out.json", engine)
    written = _strict_json((tmp_path / "out.json").read_text(encoding="utf8"))
    assert written == _strict_json((tmp_path / "python.json").read_text(encoding="utf8"))


@pytest.mark.parametrize("output", ["jsonl", "json"])
def test_not_a_number_is_written_by_duckdb(tmp_path, caplog, output):
    source = _parquet_value(tmp_path, "'nan'::DOUBLE")
    with caplog.at_level("INFO", logger="undatum.cmds.converter"):
        records = _convert(source, tmp_path / f"out.{output}", "auto")
    assert any("written by DuckDB" in message for message in caplog.messages)
    assert records == [{"n": 1, "v": None}, {"n": 2, "v": None}]


@pytest.mark.parametrize("output", ["jsonl", "json"])
@pytest.mark.parametrize(
    "lines",
    [
        ['{"v":1}', '{"v":"x"}', '{"v":{"b":1.0,"c":[1,"y"]}}', '{"v":[1,2]}', '{"v":null}'],
        ['{"v":{"day":"31-12-2020"}}'],
        ['{"v":["31-12-2020"]}'],
        ['{"v":{"at":"10:30"}}'],
        ['{"v":{"x":1}}', '{"v":{"x":"\\u001b"}}'],
    ],
    ids=["mixed_types", "nested_date", "date_list", "nested_time", "control_character"],
)
def test_json_values_keep_their_type_and_text(tmp_path, lines, output):
    # DuckDB reads mixed values as its JSON type and date-like strings as dates.
    source = tmp_path / "in.jsonl"
    source.write_text("\n".join(lines) + "\n", encoding="utf8")
    records = _convert(source, tmp_path / f"out.{output}", "auto")
    assert records == [json.loads(line) for line in lines]
    if output == "jsonl":
        assert (tmp_path / "out.jsonl").read_bytes() == source.read_bytes()


@pytest.mark.parametrize("engine", ["auto", "duckdb"])
def test_small_doubles_have_the_python_engines_value(tmp_path, engine):
    # The one difference in text: without orjson 1e-5 is written as 1e-05, not 0.00001.
    source = _parquet_value(tmp_path, "1e-5::DOUBLE")
    expected = _convert(source, tmp_path / "python.jsonl", "python")
    assert _convert(source, tmp_path / "out.jsonl", engine) == expected
    assert expected[0]["v"] == 1e-5
    assert (tmp_path / "out.jsonl").read_text().splitlines()[0] == '{"n":1,"v":1e-05}'


@pytest.mark.parametrize("extra", [[], ["--threads", "2"]], ids=["one_process", "workers"])
@pytest.mark.parametrize("output", ["jsonl", "json"])
@pytest.mark.parametrize(
    "lines",
    [
        ['{"v":[[1],[2]],"s":1}', '{"v":[[3]],"s":"x"}'],
        ['{"v":[[1],[2]],"s":"\\u001b"}'],
        ['{"v":[[1],[2]],"s":{"at":"10:30"}}'],
    ],
    ids=["mixed_types", "control_character", "nested_time"],
)
def test_files_duckdb_leaves_to_python_do_not_reach_orjson(
    tmp_path, monkeypatch, caplog, lines, output, extra
):
    # orjson.dumps() has memory errors without a fixed release (SECURITY.md), and the values of
    # the input decide whether DuckDB writes the file.
    import orjson
    from iterable.helpers import jsonbackend

    def refuse(*args, **kwargs):
        raise AssertionError("orjson.dumps() was called")

    backends = jsonbackend.backends()
    monkeypatch.setattr(orjson, "dumps", refuse)
    source = tmp_path / "in.jsonl"
    source.write_text("\n".join(lines) + "\n", encoding="utf8")
    target = tmp_path / f"out.{output}"
    with caplog.at_level("WARNING", logger="undatum"):
        result = runner.invoke(app, ["convert", str(source), str(target), *extra])
    assert result.exit_code == 0, result.output
    assert not caplog.messages  # the workers' path did not fail and start again without them
    assert _read_output(target) == [json.loads(line) for line in lines]
    assert jsonbackend.backends() == backends  # other writers keep their encoder


@pytest.mark.parametrize("output", ["jsonl", "json"])
@pytest.mark.parametrize("engine", ["auto", "duckdb"])
def test_records_inside_a_json_object_do_not_reach_orjson(tmp_path, monkeypatch, engine, output):
    # The layout of the file, not the caller, decides that the Python engine reads it.
    import orjson

    def refuse(*args, **kwargs):
        raise AssertionError("orjson.dumps() was called")

    monkeypatch.setattr(orjson, "dumps", refuse)
    source = tmp_path / "in.json"
    source.write_text('{"total":1,"items":[{"v":[[1],[2]]}]}', encoding="utf8")
    assert _convert(source, tmp_path / f"out.{output}", engine) == [{"v": [[1], [2]]}]
