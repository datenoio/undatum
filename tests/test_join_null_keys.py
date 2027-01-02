import json

import pytest
from typer.testing import CliRunner

from undatum.core import app

runner = CliRunner()


@pytest.mark.parametrize("join_type", ["inner", "left", "right", "full"])
def test_outer_join_keeps_right_rows_with_null_keys(tmp_path, join_type):
    left = tmp_path / "customers.yaml"
    right = tmp_path / "orders.yaml"
    out = tmp_path / "out.jsonl"
    left.write_text("- id: 1\n  name: Alice\n", encoding="utf8")
    right.write_text(
        "- id: 1\n  order: A\n- id: null\n  order: B\n- order: C\n- id: 2\n  order: D\n",
        encoding="utf8",
    )
    result = runner.invoke(
        app, ["join", str(left), str(right), "--on", "id", "--type", join_type, "-o", str(out)]
    )
    assert result.exit_code == 0, result.output
    rows = [json.loads(line) for line in out.read_text(encoding="utf8").splitlines()]
    expected = [{"id": 1, "name": "Alice", "order": "A"}]
    if join_type in ("right", "full"):
        expected += [
            {"id": 2, "order": "D"},
            {"id": None, "order": "B"},
            {"order": "C"},
        ]
    assert rows == expected
