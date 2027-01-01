"""A command that names a field its input does not have stops before it writes anything."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from undatum import Dataset
from undatum.common.errors import ValidationError
from undatum.core import app
from undatum.io import open_source, require_fields
from undatum.tools import schemas
from undatum.tools.sandbox import configure_sandbox

runner = CliRunner()
PEOPLE = [
    {"id": "1", "email": "ann@example.com"},
    {"id": "2", "email": "bob@example.com"},
]
# {in} is the input, {f} the field; commands with an engine option run on both engines.
COMMANDS = {
    "mask": ["mask", "{in}", "--fields", "{f}"],
    "dedup": ["dedup", "{in}", "--key-fields", "{f}"],
    "select": ["select", "{in}", "--fields", "{f}"],
    "fill": ["fill", "{in}", "--fields", "{f}", "--value", "x"],
    "rename": ["rename", "{in}", "--map", "{f}:z"],
    "replace": ["replace", "{in}", "--field", "{f}", "--pattern", "a", "--replacement", "b"],
    "sort": ["sort", "{in}", "--by", "{f}"],
    "sort numeric": ["sort", "{in}", "--by", "id", "--numeric", "{f}"],
    "join": ["join", "{in}", "{in}", "--on", "{f}"],
    "exclude": ["exclude", "{in}", "{in}", "--on", "{f}"],
    "explode": ["explode", "{in}", "--field", "{f}"],
    "search": ["search", "{in}", "--pattern", "a", "--fields", "{f}"],
    "table": ["table", "{in}", "--fields", "{f}"],
    "uniq": ["uniq", "{in}", "--fields", "{f}"],
    "frequency": ["frequency", "{in}", "--fields", "{f}"],
    "validate": ["validate", "{in}", "--fields", "{f}", "--rule", "common.email"],
    "diff": ["diff", "{in}", "{in}", "--key", "{f}"],
}
# Commands without an --engine option run once.
ONE_ENGINE = ("mask", "exclude", "explode", "table", "diff")
RUNS = [
    (name, engine)
    for name in COMMANDS
    for engine in ("auto", "python")
    if engine == "auto" or name not in ONE_ENGINE
]


def _write(path, records):
    if path.suffix == ".csv":
        names = list(records[0])
        lines = [",".join(names), *(",".join(row[name] for name in names) for row in records)]
    elif path.suffix == ".parquet":
        import pyarrow as pa
        import pyarrow.parquet as pq

        pq.write_table(pa.Table.from_pylist(records), path)
        return str(path)
    else:
        lines = [json.dumps(record) for record in records]
    path.write_text("".join(line + "\n" for line in lines), encoding="utf8")
    return str(path)


def _argv(name, engine, source, field):
    argv = [part.replace("{in}", source).replace("{f}", field) for part in COMMANDS[name]]
    return argv if engine == "auto" else [*argv, "--engine", engine]


@pytest.mark.parametrize("extension", ["csv", "jsonl", "parquet"])
@pytest.mark.parametrize(("name", "engine"), RUNS)
def test_unknown_field_stops_the_command(tmp_path, name, engine, extension):
    source = _write(tmp_path / f"in.{extension}", PEOPLE)
    output = tmp_path / f"out.{extension}"
    argv = _argv(name, engine, source, "emial")
    if name.split()[0] not in ("table", "validate", "diff"):
        argv += ["--output", str(output)]
    result = runner.invoke(app, argv)
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, ValidationError)
    message = str(result.exception)
    assert "Field not found" in message and "emial" in message and "in." in message
    assert "Did you mean: 'email'?" in message
    assert "example.com" not in result.output
    assert not output.exists()


@pytest.mark.parametrize("extension", ["csv", "jsonl", "parquet"])
@pytest.mark.parametrize(("name", "engine"), RUNS)
def test_known_field_passes(tmp_path, name, engine, extension):
    field = "id" if name == "sort numeric" else "email"
    source = _write(tmp_path / f"in.{extension}", PEOPLE)
    result = runner.invoke(app, _argv(name, engine, source, field))
    assert result.exit_code == 0, result.output


def test_one_unknown_field_of_two_masks_nothing(tmp_path):
    source = _write(tmp_path / "in.csv", PEOPLE)
    result = runner.invoke(app, ["mask", source, "--fields", "email,phnoe"])
    assert result.exit_code == 1
    assert "phnoe" in str(result.exception) and "example.com" not in result.output


@pytest.mark.parametrize("command", ["join", "exclude", "diff"])
def test_second_input_is_checked(tmp_path, command):
    left = _write(tmp_path / "left.csv", PEOPLE)
    right = _write(tmp_path / "right.csv", [{"key": "1"}])
    option = "--key" if command == "diff" else "--on"
    result = runner.invoke(app, [command, left, right, option, "id"])
    assert result.exit_code == 1 and "right.csv" in str(result.exception)


@pytest.mark.parametrize("extra", [[], ["--threads", "2"]])
def test_convert_columns(tmp_path, extra):
    source = _write(tmp_path / "in.csv", PEOPLE)
    output = tmp_path / "out.jsonl"
    argv = ["convert", source, str(output), "--columns"]
    result = runner.invoke(app, [*argv, "id,emial", *extra])
    assert result.exit_code == 1 and "emial" in str(result.exception)
    assert not output.exists()
    assert runner.invoke(app, [*argv, "id,email", *extra]).exit_code == 0


def test_plot_field(tmp_path):
    pytest.importorskip("matplotlib")
    source = _write(tmp_path / "in.csv", PEOPLE)
    output = tmp_path / "out.png"
    result = runner.invoke(app, ["plot", source, "--field", "nope", "--output", str(output)])
    assert result.exit_code == 1 and not output.exists()


# ---------------------------------------------------------------- what counts as a field


@pytest.mark.parametrize("name", ["mask", "select", "dedup", "sort", "fill"])
def test_late_json_field_is_known(tmp_path, name):
    records = [{"id": str(n)} for n in range(25_000)] + [{"id": "x", "email": "a@example.com"}]
    source = _write(tmp_path / "in.jsonl", records)
    output = tmp_path / "out.jsonl"
    result = runner.invoke(app, [*_argv(name, "auto", source, "email"), "--output", str(output)])
    assert result.exit_code == 0, result.output
    if name == "mask":
        assert "example.com" not in output.read_text(encoding="utf8")


def test_columns_of_a_file_without_records(tmp_path):
    (tmp_path / "in.csv").write_text("id,email\n", encoding="utf8")
    source = open_source(str(tmp_path / "in.csv"))
    require_fields(source, ["id", "email"])
    with pytest.raises(ValidationError, match="emial"):
        require_fields(source, ["emial"])


@pytest.mark.parametrize("name", ["in.csv", "in.jsonl"])
def test_empty_file_passes(tmp_path, name):
    (tmp_path / name).write_text("", encoding="utf8")
    require_fields(open_source(str(tmp_path / name)), ["email"])


@pytest.mark.parametrize("engine", ["auto", "python"])
def test_byte_order_mark_is_no_part_of_the_name(tmp_path, engine):
    path = tmp_path / "in.csv"
    path.write_text("\ufeffemail,id\na@example.com,1\n", encoding="utf8")
    for name in ("select", "dedup", "sort"):
        assert runner.invoke(app, _argv(name, engine, str(path), "email")).exit_code == 0
    result = runner.invoke(app, _argv("mask", "auto", str(path), "email"))
    assert result.exit_code == 0 and "example.com" not in result.output


def test_parquet_names_that_differ_by_case(tmp_path):
    source = open_source(_write(tmp_path / "in.parquet", [{"A": "1", "a": "2"}]))
    require_fields(source, ["a", "A"])
    with pytest.raises(ValidationError, match="Did you mean: 'id'"):
        other = _write(tmp_path / "ids.parquet", [{"id": "1"}])
        require_fields(open_source(other), ["ID"])


@pytest.mark.parametrize("extension", ["jsonl", "parquet"])
def test_dotted_paths(tmp_path, extension):
    records = [{"id": "1", "addr": {"city": "Oslo"}, "tags": [{"k": "a"}]}]
    source = open_source(_write(tmp_path / f"in.{extension}", records))
    require_fields(source, ["addr.city", "tags.k", "addr"])
    with pytest.raises(ValidationError, match=r"addr\.cty"):
        require_fields(source, ["addr.cty"])
    with pytest.raises(ValidationError, match="--flatten-nested"):
        require_fields(source, ["addr.city"], paths=False)


def test_mask_of_a_nested_field(tmp_path):
    """The value stayed readable without an error when the name was a path."""
    source = _write(tmp_path / "in.jsonl", [{"user": {"email": "ann@example.com"}}])
    argv = ["mask", source, "--fields", "user.email"]
    result = runner.invoke(app, argv)
    assert result.exit_code == 1 and "--flatten-nested" in str(result.exception)
    for extra in ([], ["--no-keep-nested-parents"]):
        result = runner.invoke(app, [*argv, "--flatten-nested", *extra])
        assert result.exit_code == 0 and "example.com" not in result.output


def test_path_hidden_by_null_passes(tmp_path):
    source = open_source(_write(tmp_path / "in.jsonl", [{"addr": None}, {"addr": []}]))
    require_fields(source, ["addr.city"])
    with pytest.raises(ValidationError):
        require_fields(source, ["address.city"])


def test_check_writes_no_error_log(tmp_path):
    path = tmp_path / "in.jsonl"
    path.write_text('{"id": "1"}\n{bad\n{"id": "2", "late": "x"}\n', encoding="utf8")
    log = tmp_path / "errors.jsonl"
    options = {"on_error": "skip", "error_log": str(log)}
    require_fields(open_source(str(path), options), ["late"])
    assert not log.exists()


# ------------------------------------------------------------------------------- rules


def _rules(tmp_path, **rule):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps({"rules": [{"field": "emial", "format": "email", **rule}]}))
    return str(path)


@pytest.mark.parametrize("engine", ["auto", "python"])
@pytest.mark.parametrize("command", ["validate", "quality"])
def test_rule_on_an_unknown_field(tmp_path, command, engine):
    source = _write(tmp_path / "in.csv", PEOPLE)
    argv = [command, source, "--rules", _rules(tmp_path)]
    if command == "validate":
        argv += ["--engine", engine]
    result = runner.invoke(app, argv)
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, ValidationError)
    assert "emial" in str(result.exception) and "required: false" in str(result.exception)


def test_rule_that_says_whether_the_field_is_required(tmp_path):
    source = _write(tmp_path / "in.csv", PEOPLE)
    optional = runner.invoke(app, ["validate", source, "--rules", _rules(tmp_path, required=False)])
    assert optional.exit_code == 0, optional.output
    required = runner.invoke(app, ["validate", source, "--rules", _rules(tmp_path, required=True)])
    assert required.exit_code == 1 and not isinstance(required.exception, ValidationError)


# ------------------------------------------------------------------------ SDK and agents


@pytest.mark.parametrize("memory", [False, True])
def test_sdk(tmp_path, memory):
    path = _write(tmp_path / "in.csv", PEOPLE)
    ds = Dataset.from_records(PEOPLE) if memory else Dataset.read(path)
    for broken in (
        lambda: ds.mask("emial").collect(),
        lambda: ds.dedup(keys=["emial"]).count(),
        lambda: ds.sort("emial").write(str(tmp_path / "out.csv")),
        lambda: ds.join(ds, keys=["emial"]).head(),
        lambda: list(ds.select(["id", "emial"])),
        lambda: ds.uniq("emial"),
        lambda: ds.frequency("emial"),
        lambda: ds.validate([{"field": "emial", "format": "email"}]),
    ):
        with pytest.raises(ValidationError, match="emial"):
            broken()
    assert not (tmp_path / "out.csv").exists()
    assert ds.uniq("id") == [{"id": "1"}, {"id": "2"}]


def test_sdk_fields_of_earlier_steps():
    ds = Dataset.from_records(PEOPLE)
    assert ds.rename({"email": "mail"}).mask("mail").head(1) == [{"id": "1", "mail": "***"}]
    assert ds.enum("n").sort("n", numeric=True).count() == 2
    with pytest.raises(ValidationError, match="renamed"):
        ds.rename({"email": "mail"}).mask("email").collect()
    with pytest.raises(ValidationError, match="emial"):
        ds.rename({"email": "mail"}).mask("emial").collect()


@pytest.fixture
def sandbox(tmp_path):
    configure_sandbox(tmp_path)
    yield tmp_path
    configure_sandbox(allow_anywhere=True)


def test_agent_tools(sandbox):
    path = _write(sandbox / "in.csv", PEOPLE)
    output = str(sandbox / "out.csv")
    calls = [
        ("dedup", {"input_path": path, "keys": ["emial"]}),
        ("select", {"input_path": path, "fields": ["emial"]}),
        ("dedup", {"input_path": path, "keys": ["emial"], "output_path": output, "confirm": True}),
        ("frequency", {"path": path, "field": "emial"}),
    ]
    for name, arguments in calls:
        result = schemas.call_tool(name, arguments)
        assert result["ok"] is False and "emial" in json.dumps(result), (name, result)
    assert not (sandbox / "out.csv").exists()
