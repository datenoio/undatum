"""JSON text written with the standard library (undatum.common.json_text)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import subprocess
import sys
import tomllib
import uuid
from decimal import Decimal
from enum import Enum, IntEnum
from pathlib import Path

import pytest

from undatum.common import json_text
from undatum.common.disk_dedup import DiskDeduplicator
from undatum.common.external_sort import external_merge_sort
from undatum.ops.spill import reversed_rows

ROOT = Path(__file__).resolve().parent.parent
PLUS_3 = dt.timezone(dt.timedelta(hours=3))


class _Color(Enum):
    RED = "red"


class _Size(IntEnum):
    BIG = 3


@dataclasses.dataclass
class _Point:
    x: int
    at: dt.date


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ({"a": [1, "é", None, True], "b": {}}, '{"a":[1,"é",null,true],"b":{}}'),
        ((1, (2, 3)), "[1,[2,3]]"),
        ('\x01\x1f\x7f\u2028"\\/\n', '"\\u0001\\u001f\x7f\u2028\\"\\\\/\\n"'),
        ([1.5, 1e16, 1e22, -0.0, 1e-4], "[1.5,1e+16,1e+22,-0.0,0.0001]"),
        (1e-05, "1e-05"),
        ([float("nan"), float("inf"), {"x": (float("-inf"), 1)}], '[null,null,{"x":[null,1]}]'),
        (2**70, "1180591620717411303424"),
        ({1: "a", None: "b"}, '{"1":"a","null":"b"}'),
        (dt.datetime(2020, 1, 2, 3, 4, 5), '"2020-01-02T03:04:05"'),
        (dt.datetime(2020, 1, 2, 3, 4, 5, 600, PLUS_3), '"2020-01-02T03:04:05.000600+03:00"'),
        (dt.date(999, 1, 2), '"0999-01-02"'),
        (dt.time(1, 2, 3, 10000), '"01:02:03.010000"'),
        (dt.time(1, 2, 3, tzinfo=PLUS_3), '"01:02:03+03:00"'),
        (uuid.UUID(int=5), '"00000000-0000-0000-0000-000000000005"'),
        ([_Color.RED, _Size.BIG], '["red",3]'),
        (_Point(1, dt.date(2020, 1, 2)), '{"x":1,"at":"2020-01-02"}'),
    ],
)
def test_dumps(value, text):
    assert json_text.dumps(value) == text
    assert json_text.dumps(value, any_type=True) == text


@pytest.mark.parametrize("value", [Decimal("1.50"), b"a", dt.timedelta(1), {1}, int])
def test_other_types(value):
    with pytest.raises(TypeError, match="not JSON serializable"):
        json_text.dumps({"v": value})
    assert json.loads(json_text.dumps({"v": value}, any_type=True)) == {"v": str(value)}


def test_nan_next_to_other_types():
    value = {"d": Decimal("1.5"), "n": float("nan"), "p": [dt.date(2020, 1, 2)]}
    expected = '{"d":"1.5","n":null,"p":["2020-01-02"]}'
    assert json_text.dumps(value, any_type=True) == expected


def test_dumps_pretty():
    assert json_text.dumps_pretty({"a": [1], "é": {}}) == '{\n  "a": [\n    1\n  ],\n  "é": {}\n}'


def test_bytes_round_trip():
    value = {"a": "\ud800é", "n": 2**70}
    assert json_text.loads(json_text.to_bytes(json_text.dumps(value))) == value


# Shapes that overflowed orjson's buffer: nested arrays, and strings followed by numbers.
NESTED = [["x" * 200] * 50 + [-(2**53)] * 50, [[[[[[1]]]]]] * 20]


def test_temporary_files_keep_records(tmp_path):
    rows = [{"id": i % 7, "v": NESTED, "big": 2**70, "s": "\ud800"} for i in range(40)]
    ordered = external_merge_sort(rows, lambda r: r["id"], run_size=5, temp_dir=str(tmp_path))
    assert list(ordered) == sorted(rows, key=lambda r: r["id"])
    assert list(reversed_rows(iter(rows), chunk_rows=5)) == rows[::-1]
    for keep in ("first", "last"):
        with DiskDeduplicator(keep, str(tmp_path)) as disk:
            assert list(disk.process(iter(rows), lambda r: r["id"])) == rows[:7]


def test_iterabledata_does_not_use_an_installed_orjson(tmp_path):
    """pip leaves the orjson of an older undatum installed; the Python engine ignores it."""
    (tmp_path / "orjson.py").write_text(
        "__version__ = '3.13.0'\nraise RuntimeError('orjson was imported')\n", encoding="utf8"
    )
    data, out = tmp_path / "data.jsonl", tmp_path / "out.jsonl"
    data.write_text('{"id":1,"v":["a",1]}\n', encoding="utf8")
    env = {k: v for k, v in os.environ.items() if k != "ITERABLEDATA_JSON_BACKEND"}
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(ROOT)])
    command = ["convert", str(data), str(out), "--engine", "python", "--no-progress"]
    result = subprocess.run(
        [sys.executable, "-m", "undatum", *command],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert out.read_text(encoding="utf8") == data.read_text(encoding="utf8")


def test_orjson_is_not_a_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]
    groups = [project["dependencies"], *project["optional-dependencies"].values()]
    assert not [item for group in groups for item in group if item.startswith("orjson")]
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf8"))
    assert "orjson" not in {package["name"] for package in lock["package"]}
