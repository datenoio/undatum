import json

import pytest
from typer.testing import CliRunner

from undatum.core import app

runner = CliRunner()


def _diff(tmp_path, old, new, tolerance, *extra):
    left = tmp_path / "old.jsonl"
    right = tmp_path / "new.jsonl"
    out = tmp_path / "diff.json"
    left.write_text("".join(json.dumps(row) + "\n" for row in old), encoding="utf8")
    right.write_text("".join(json.dumps(row) + "\n" for row in new), encoding="utf8")
    result = runner.invoke(
        app,
        [
            "diff",
            str(left),
            str(right),
            "--ignore-order",
            "--numeric-tolerance",
            str(tolerance),
            "-o",
            str(out),
            *extra,
        ],
    )
    assert result.exit_code == 0, result.output
    return json.loads(out.read_text(encoding="utf8"))


def _changes(doc):
    return doc["added"], doc["removed"]


@pytest.mark.parametrize("tolerance", [0.1, 0])
def test_ignore_order_uses_numeric_tolerance(tmp_path, tolerance):
    old = [
        {"product": "Apple", "price": {"values": [10.16 if tolerance else 10.14, "3"]}},
        {"product": "pear"},
    ]
    new = [{"product": "pear"}, {"product": "APPLE", "price": {"values": [10.14, 3]}}]
    doc = _diff(tmp_path, old, new, tolerance, "--ignore-case")
    assert _changes(doc) == ([], [])


def test_ignore_order_tolerance_keeps_unmatched_duplicates(tmp_path):
    old = [{"price": 10.14}, {"price": 10.14}, {"price": 20.0}]
    new = [{"price": 10.16}, {"price": 30.0}]
    doc = _diff(tmp_path, old, new, 0.1)
    assert _changes(doc) == ([{"price": 30.0}], [{"price": 10.14}, {"price": 20.0}])


def test_ignore_order_tolerance_moves_earlier_match(tmp_path):
    old = [{"price": 1.0}, {"price": 1.8}]
    new = [{"price": 1.4}, {"price": 0.6}]
    doc = _diff(tmp_path, old, new, 0.41)
    assert _changes(doc) == ([], [])
