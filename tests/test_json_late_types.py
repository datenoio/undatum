"""Types of JSON fields whose first 20,480 records, DuckDB's sample, do not show every value."""

import json

import pytest
from typer.testing import CliRunner

from undatum.cmds.analyzer import analyze
from undatum.cmds.schemer import build_schema
from undatum.common.json_columns import SAMPLE_ROWS, json_typed_expr
from undatum.core import app

# name: (value of ``v`` in the sample, value after it, type that holds both); ``...``: no field
SCALARS = {
    "null_then_integer": (None, 7, "BIGINT"),
    "integer_then_decimal": (3, 2.5, "DOUBLE"),
    "field_after_sample": (..., 7, "BIGINT"),
    "integer_then_text": (3, "x", "VARCHAR"),
    "date_then_text": ("2020-01-01", "n/a", "VARCHAR"),
    "timestamp_then_text": ("2020-01-01T10:00:00", "n/a", "VARCHAR"),
    "uuid_then_text": ("6f9619ff-8b86-d011-b42d-00cf4fc964ff", "n/a", "VARCHAR"),
    "sample_is_enough": ("2020-01-01", "2021-02-03", "DATE"),
}
COMMANDS = {
    "schema": build_schema,
    "analyze": lambda path: analyze(path).tables[0],
    "analyze_no_stats": lambda path: analyze(path, stats=False).tables[0],
    "analyze_strict": lambda path: analyze(path, ignore_errors=False).tables[0],
}


def _write(path, early, late, *, bad_line=False):
    """``early`` in every record of the sample and ``late`` in the ten after it."""
    records = [{"id": 1, **early}] * SAMPLE_ROWS + [{"id": 1, **late}] * 10
    if path.suffix == ".json":
        path.write_text(json.dumps(records), encoding="utf8")
    else:
        lines = [json.dumps(record) for record in records]
        if bad_line:
            lines.insert(5, "{broken")
        path.write_text("\n".join(lines) + "\n", encoding="utf8")
    return str(path)


def _types(table):
    return {field.name: field.ftype + "[]" * field.is_array for field in table.fields}


@pytest.fixture(params=sorted(COMMANDS))
def types_of(request):
    return lambda path: _types(COMMANDS[request.param](path))


@pytest.mark.parametrize("suffix", [".jsonl", ".json"])
@pytest.mark.parametrize("name", sorted(SCALARS))
def test_types_hold_values_after_the_sample(tmp_path, types_of, name, suffix):
    early, late, expected = SCALARS[name]
    path = _write(tmp_path / f"in{suffix}", {} if early is ... else {"v": early}, {"v": late})
    assert types_of(path) == {"id": "BIGINT", "v": expected}


def test_nested_types_hold_values_after_the_sample(tmp_path, types_of):
    early = {"a": {"x": 1, "d": "2020-01-01"}, "t": [1]}
    late = {"a": {"x": 2.5, "d": "n/a", "z": "new"}, "t": [2.5]}
    assert types_of(_write(tmp_path / "in.jsonl", early, late)) == {
        "id": "BIGINT",
        "a": "STRUCT",
        "a.x": "DOUBLE",
        "a.d": "VARCHAR",
        "a.z": "VARCHAR",
        "t": "DOUBLE[]",
    }


@pytest.mark.parametrize("fields", [30, 250])
def test_many_late_fields_stay_columns(tmp_path, types_of, fields):
    """DuckDB reads records with many or rare fields as one map column."""
    late = {f"f{i}": i for i in range(fields)}
    path = _write(tmp_path / "in.jsonl", {}, late)
    assert types_of(path) == {"id": "BIGINT", **dict.fromkeys(late, "BIGINT")}
    assert "map_inference_threshold" in json_typed_expr(path)


@pytest.mark.parametrize("command", ["schema", "analyze"])
def test_lines_that_are_not_json_do_not_hide_late_values(tmp_path, command):
    path = _write(tmp_path / "in.jsonl", {"v": None}, {"v": 7}, bad_line=True)
    assert _types(COMMANDS[command](path)) == {"id": "BIGINT", "v": "BIGINT"}


@pytest.mark.parametrize("command", ["schema", "analyze"])
def test_file_name_with_quote(tmp_path, command):
    path = _write(tmp_path / "it's.jsonl", {"v": None}, {"v": 7})
    assert _types(COMMANDS[command](path)) == {"id": "BIGINT", "v": "BIGINT"}


@pytest.mark.parametrize("command", ["schema", "analyze"])
def test_cli_reports_late_types(tmp_path, command):
    path = _write(tmp_path / "in.jsonl", {"v": None}, {"v": 2.5})
    result = CliRunner().invoke(app, [command, path, "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    fields = (report["tables"][0] if command == "analyze" else report)["fields"]
    assert {field["name"]: field["ftype"] for field in fields} == {"id": "BIGINT", "v": "DOUBLE"}


def test_sample_is_used_when_it_is_enough(tmp_path):
    path = _write(tmp_path / "in.jsonl", {"v": "2020-01-01"}, {"v": "2021-02-03"})
    assert "sample_size" not in json_typed_expr(path, check_text=True)
    path = _write(tmp_path / "text.jsonl", {"v": "2020-01-01"}, {"v": "n/a"})
    assert "sample_size" not in json_typed_expr(path)  # the query itself stops at "n/a"
    assert "sample_size" in json_typed_expr(path, check_text=True)


def test_stats_reports_late_fields(tmp_path):
    path = _write(tmp_path / "in.jsonl", {}, {"v": 7})
    result = CliRunner().invoke(app, ["stats", path, "--json"])
    assert result.exit_code == 0, result.output
    assert "v" in {field["key"] for field in json.loads(result.stdout)["fields"]}
