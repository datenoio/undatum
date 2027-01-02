import json
import random

import pytest
from typer.testing import CliRunner

from undatum.cmds import differ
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


def test_ignore_order_tolerance_moves_match_of_another_position(tmp_path):
    """The match to move belongs to rows at different positions in the two files."""
    old = [{"price": 2.6}, {"price": 0.4}, {"price": 1.0}, {"price": 1.7}]
    new = [{"price": 0.8}, {"price": 2.0}, {"price": 0.7}, {"price": 0.2}]
    assert _changes(_diff(tmp_path, old, new, 1)) == ([], [])


def test_ignore_order_tolerance_includes_its_boundary(tmp_path):
    """``1.1 - 1`` is a little more than 0.1, but the two values differ by exactly 1."""
    assert _changes(_diff(tmp_path, [{"price": 0.1}], [{"price": 1.1}], 1)) == ([], [])


def _largest_matching(old, new, tolerance):
    """Number of row pairs in a largest matching, by trying every pair."""
    matched = {}

    def match(j, seen):
        for i, row in enumerate(old):
            if i not in seen and differ._records_equal(row, new[j], tolerance, False):
                seen.add(i)
                if i not in matched or match(matched[i], seen):
                    matched[i] = j
                    return True
        return False

    return sum(match(j, set()) for j in range(len(new)))


def test_ignore_order_tolerance_matches_as_many_rows_as_possible():
    rnd = random.Random(1)
    for _ in range(1000):
        old, new = (
            [
                {"a": rnd.choice([1, "1.2", None, "x"]), "b": round(rnd.uniform(0, 3), 1)}
                for _ in range(rnd.randint(0, 9))
            ]
            for _ in range(2)
        )
        tolerance = rnd.choice([0, 0.1, 0.5, 1])
        added, removed = differ._diff_unordered_with_tolerance(old, new, tolerance, False)
        matched = _largest_matching(old, new, tolerance)
        assert (len(added), len(removed)) == (len(new) - matched, len(old) - matched), (
            old,
            new,
            tolerance,
        )


def test_ignore_order_tolerance_does_not_compare_all_pairs(monkeypatch):
    """A number that is the same in every row does not make every pair of rows a candidate."""
    calls = 0
    records_equal = differ._records_equal

    def counted(*args):
        nonlocal calls
        calls += 1
        return records_equal(*args)

    monkeypatch.setattr(differ, "_records_equal", counted)
    old = [{"Year": 2020, "id": i, "price": float(i)} for i in range(1000)]
    new = [{**row, "price": row["price"] + 0.004} for row in old]
    assert differ._diff_unordered_with_tolerance(old, new, 0.01, False) == ([], [])
    assert calls < 5000
