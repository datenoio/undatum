"""Records of files DuckDB declines because of their values never reach orjson.dumps().

It has memory errors without a fixed release (SECURITY.md), and a crafted file could choose the
Python engine by mixing value types or leaving out keys.
"""

from __future__ import annotations

import datetime
import json
import uuid

import orjson
import pytest
from iterable.helpers import jsonbackend
from typer.testing import CliRunner

from undatum import Dataset
from undatum.__main__ import app
from undatum.common.json_encoder import dump_json, orjson_allowed, without_orjson
from undatum.io import open_source
from undatum.ops import ReverseConfig, run

runner = CliRunner()

DECLINED = {
    "mixed_types": [{"id": 2, "v": [[1], [2]]}, {"id": 1, "v": "x"}, {"id": 3, "v": [[3]]}],
    "missing_keys": [{"id": 2, "v": [[1], [2]], "s": 1}, {"id": 1, "v": [[4]]}, {"id": 3}],
}
# Command, and the records of the input it writes, in order.
COMMANDS = {
    "rename": (["rename", "--map", "x:y"], [0, 1, 2]),
    "head": (["head", "-n", "2"], [0, 1]),
    "where": (["select", "--where", "id < 3"], [0, 1]),
    "sample": (["sample", "-n", "3"], [0, 1, 2]),
    "sort": (["sort", "--by", "id"], [1, 0, 2]),
    "sort_on_disk": (["sort", "--by", "id", "--low-memory"], [1, 0, 2]),
    "dedup": (["dedup", "--key-fields", "id"], [0, 1, 2]),
    "dedup_on_disk": (
        ["dedup", "--key-fields", "v", "--keep", "last", "--low-memory"],
        [0, 1, 2],
    ),
}


@pytest.fixture
def no_orjson(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("orjson.dumps() was called")

    monkeypatch.setattr(orjson, "dumps", refuse)


def _source(directory, name):
    path = directory / f"{name}.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in DECLINED[name]), encoding="utf8")
    return path


def _read(path):
    text = path.read_text(encoding="utf8")
    return json.loads(text) if path.suffix == ".json" else [*map(json.loads, text.splitlines())]


@pytest.mark.parametrize("output", ["jsonl", "json"])
@pytest.mark.parametrize("engine", ["auto", "duckdb"])
@pytest.mark.parametrize("command", sorted(COMMANDS))
@pytest.mark.parametrize("name", sorted(DECLINED))
def test_row_commands_do_not_reach_orjson(
    tmp_path, no_orjson, caplog, name, command, engine, output
):
    args, order = COMMANDS[command]
    source, target = _source(tmp_path, name), tmp_path / f"out.{output}"
    with caplog.at_level("WARNING", logger="undatum"):
        result = runner.invoke(
            app, [args[0], str(source), *args[1:], "--engine", engine, "-o", str(target)]
        )
    assert result.exit_code == 0, result.output
    assert not caplog.messages  # no failure hidden by a fallback
    assert _read(target) == [DECLINED[name][index] for index in order]


@pytest.mark.parametrize("name", sorted(DECLINED))
def test_reverse_in_duckdb_does_not_reach_orjson(tmp_path, no_orjson, name):
    # Without engine="duckdb" reverse always runs in Python: that is no choice of the input.
    source, target = open_source(str(_source(tmp_path, name))), tmp_path / "out.jsonl"
    run("reverse", ReverseConfig(chunk_rows=1), source, str(target), engine="duckdb")
    assert _read(target) == DECLINED[name][::-1]


@pytest.mark.parametrize("name", sorted(DECLINED))
def test_sdk_plans_do_not_reach_orjson(tmp_path, no_orjson, name):
    target = tmp_path / "out.jsonl"
    Dataset(str(_source(tmp_path, name))).rename({"x": "y"}).write(str(target))
    assert _read(target) == DECLINED[name]


def test_the_python_engine_keeps_orjson_by_choice(tmp_path, monkeypatch):
    calls = []
    dumps = orjson.dumps
    monkeypatch.setattr(orjson, "dumps", lambda *a, **k: calls.append(1) or dumps(*a, **k))
    source, target = _source(tmp_path, "mixed_types"), tmp_path / "out.jsonl"
    args = ["rename", str(source), "--map", "x:y", "-o", str(target)]
    assert runner.invoke(app, args).exit_code == 0
    assert not calls
    assert orjson_allowed()
    assert runner.invoke(app, [*args, "--engine", "python"]).exit_code == 0
    # iterabledata encodes with json itself when orjson is older than 3.11.7.
    assert bool(calls) == (jsonbackend.backends()["encode"] == "orjson")


@pytest.mark.parametrize(
    "value",
    [
        {"a": 1, "b": 2.5, "c": "é\u2028\x1b", "d": None, "e": True, "f": [[1], {"g": []}]},
        {"nan": float("nan"), "in": [float("inf"), {"x": (1, float("-inf"))}]},
        {"at": datetime.datetime(2020, 1, 2, 3, 4, 5), "day": datetime.date(2020, 1, 2)},
        {"time": datetime.time(10, 30), "id": uuid.UUID(int=1), "set": {1}},
        ["key", 1.0, None],
    ],
    ids=["plain", "not_finite", "dates", "converted", "key"],
)
def test_both_encoders_keep_the_same_values(value):
    expected = orjson.loads(dump_json(value, default=str))
    with without_orjson():
        assert not orjson_allowed()
        assert orjson.loads(dump_json(value, default=str)) == expected
    assert orjson_allowed()


def test_the_switch_ends_with_its_block():
    with without_orjson():
        with without_orjson(False):
            assert not orjson_allowed()  # an inner block does not lift it
    with pytest.raises(RuntimeError), without_orjson():
        raise RuntimeError
    assert orjson_allowed()
    with without_orjson(), pytest.raises(TypeError):
        dump_json({"a": object()})
