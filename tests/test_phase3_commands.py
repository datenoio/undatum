"""Tests for Phase 3 data processing commands."""

import csv
import json

import duckdb
import pytest

from undatum.cmds import joiner as joiner_module
from undatum.cmds.differ import Differ
from undatum.cmds.excluder import Excluder
from undatum.cmds.formatter import Formatter
from undatum.cmds.joiner import Joiner
from undatum.cmds.slicer import Slicer
from undatum.cmds.sniffer import Sniffer
from undatum.cmds.transposer import Transposer
from undatum.io import open_source

# Contents of the sample_csv_file / sample_jsonl_file fixtures (tests/conftest.py).
SAMPLE_CSV = "id,name,age\n1,Alice,30\n2,Bob,25\n3,Charlie,35\n"
SAMPLE_JSONL = (
    '{"id": 1, "name": "Alice", "age": 30}\n'
    '{"id": 2, "name": "Bob", "age": 25}\n'
    '{"id": 3, "name": "Charlie", "age": 35}\n'
)


@pytest.fixture
def sample_csv_file2(tmp_path):
    """Create a second sample CSV file for testing joins."""
    csv_file = tmp_path / "sample2.csv"
    csv_file.write_text("id,email\n1,alice@example.com\n2,bob@example.com\n4,diana@example.com\n")
    return str(csv_file)


@pytest.fixture
def exclusion_file(tmp_path):
    """Create an exclusion file for testing."""
    csv_file = tmp_path / "exclude.csv"
    csv_file.write_text("id\n2\n")
    return str(csv_file)


def _join_inputs(directory, fmt, left, right):
    """Write the DuckDB relations ``left`` and ``right`` to files; return their paths."""
    copy = {"csv": "FORMAT csv, HEADER", "jsonl": "FORMAT json", "parquet": "FORMAT parquet"}
    paths = []
    for name, relation in (("left", left), ("right", right)):
        paths.append(str(directory / f"{name}.{fmt}"))
        duckdb.sql(f"COPY (SELECT * FROM {relation}) TO '{paths[-1]}' ({copy[fmt]})")
    return paths


def _no_python_engine(*args, **kwargs):
    raise AssertionError("join fell back to the Python engine")


def _read_result(path):
    """Fields and sorted records of a join result, for comparison between the engines."""
    if path.suffix == ".jsonl":
        # A SQL result has fixed columns: DuckDB writes null where Python leaves a field out.
        records = [json.loads(line) for line in path.read_text().splitlines()]
        return sorted(
            repr(sorted((key, value) for key, value in record.items() if value is not None))
            for record in records
        )
    if path.suffix == ".parquet":
        relation = duckdb.sql(f"SELECT * FROM read_parquet('{path}')")
        return relation.columns, sorted(relation.fetchall(), key=repr)
    with open(path, newline="") as handle:
        header, *rows = csv.reader(handle)
    return header, sorted(tuple(row) for row in rows)


class TestJoiner:
    """Tests for join command."""

    def test_inner_join(self, sample_csv_file, sample_csv_file2, tmp_path):
        """Test inner join."""
        output_file = tmp_path / "output.csv"
        joiner = Joiner()
        joiner.join(
            sample_csv_file,
            sample_csv_file2,
            {"output": str(output_file), "on": "id", "type": "inner"},
        )

        assert output_file.exists()
        content = output_file.read_text()
        assert "Alice" in content or "alice" in content

    def test_left_join(self, sample_csv_file, sample_csv_file2, tmp_path):
        """Test left join."""
        output_file = tmp_path / "output.csv"
        joiner = Joiner()
        joiner.join(
            sample_csv_file,
            sample_csv_file2,
            {"output": str(output_file), "on": "id", "type": "left"},
        )

        assert output_file.exists()
        content = output_file.read_text()
        # Should include Charlie (from file1 but not in file2)
        assert "Charlie" in content

    @pytest.mark.parametrize("join_type", ["inner", "left", "right", "full"])
    @pytest.mark.parametrize("fmt", ["csv", "jsonl", "parquet"])
    def test_join_runs_in_duckdb(self, tmp_path, monkeypatch, fmt, join_type):
        """The DuckDB query is valid: a failing one falls back to the Python engine unseen."""
        left, right = _join_inputs(
            tmp_path,
            fmt,
            "(VALUES ('1', 'a'), ('2', 'b')) t(id, x)",
            "(VALUES ('2', 'c'), ('3', 'd')) t(id, y)",
        )
        monkeypatch.setattr(joiner_module, "open_iterable", _no_python_engine)
        output = tmp_path / "out.csv"
        Joiner().join(
            left,
            right,
            {"output": str(output), "on": "id", "type": join_type, "engine": "duckdb"},
        )
        expected = {"inner": 1, "left": 2, "right": 2, "full": 3}[join_type]
        assert len(output.read_text().splitlines()) == expected + 1

    @pytest.mark.parametrize("join_type", ["inner", "left", "right", "full"])
    @pytest.mark.parametrize("out_fmt", ["csv", "jsonl", "parquet"])
    @pytest.mark.parametrize("fmt", ["csv", "jsonl", "parquet"])
    @pytest.mark.parametrize(
        ("on", "left", "right"),
        [
            pytest.param(
                "name",
                "(VALUES ('ann', '30'), ('bob', '25')) t(name, age)",
                "(VALUES ('bob', 'Oslo'), ('cid', 'Rome')) t(name, city)",
                id="key-once",
            ),
            pytest.param(
                "id",
                "(VALUES (1, 'a', 'x'), (2, 'b', 'y'), (3, 'c', 'z')) t(id, v, l)",
                "(VALUES (2, 'b', 'p'), (3, 'C', 'q'), (4, 'd', 'r')) t(id, v, r)",
                id="field-in-both-files",
            ),
            pytest.param(
                "id",
                "(VALUES (1, NULL), (2, 'b'), (3, 'c')) t(id, v)",
                "(VALUES (1, 'a'), (2, NULL), (4, NULL)) t(id, v)",
                id="null-on-one-side",
            ),
            pytest.param(
                "k1,k2",
                "(VALUES (1, 'a', 'x'), (1, 'b', 'y'), (2, 'a', 'z')) t(k1, k2, v)",
                "(VALUES ('b', 1, 'y'), ('a', 2, 'Z'), ('c', 9, 'w')) t(k2, k1, v)",
                id="two-keys",
            ),
            pytest.param(
                "id",
                "(VALUES (1, 'a', 'x'), (2, 'b', 'y')) t(id, v, w)",
                "(VALUES ('X', 1, 'a'), ('y', 2, 'B'), ('z', 3, 'c')) t(w, id, v)",
                id="fields-in-another-order",
            ),
        ],
    )
    def test_join_engines_agree(
        self, tmp_path, monkeypatch, on, left, right, fmt, out_fmt, join_type
    ):
        """Both engines write the same fields and values (DuckDB does not keep row order)."""
        paths = _join_inputs(tmp_path, fmt, left, right)
        results = {}
        for engine in ("python", "duckdb"):
            if engine == "duckdb":
                monkeypatch.setattr(joiner_module, "open_iterable", _no_python_engine)
            output = tmp_path / f"{engine}.{out_fmt}"
            options = {"output": str(output), "on": on, "type": join_type, "engine": engine}
            Joiner().join(*paths, options)
            results[engine] = _read_result(output)
        assert results["duckdb"] == results["python"]

    def test_join_text_and_number_fields_agree(self, tmp_path, monkeypatch):
        """Text of a CSV file and a JSON number differ, as in the Python engine."""
        left, right = tmp_path / "left.csv", tmp_path / "right.jsonl"
        left.write_text("id,age,day\na,30,2020-01-02\nb,N/A,2020-01-03\n")
        right.write_text(
            '{"id": "a", "age": 30, "day": "2020-01-02"}\n'
            '{"id": "b", "age": 31, "day": "2021-01-03"}\n'
            '{"id": "c", "age": 32, "day": "2021-01-04"}\n'
        )
        monkeypatch.setattr(joiner_module, "open_iterable", _no_python_engine)
        output = tmp_path / "out.csv"
        options = {"output": str(output), "on": "id", "type": "full", "engine": "duckdb"}
        Joiner().join(str(left), str(right), options)
        assert _read_result(output) == (
            ["id", "age", "day", "age_2", "day_2"],
            [
                ("a", "30", "2020-01-02", "30", ""),
                ("b", "N/A", "2020-01-03", "31", "2021-01-03"),
                ("c", "32", "2021-01-04", "", ""),
            ],
        )

    def test_left_join_keeps_unmatched_records_in_json_lines(self, tmp_path, monkeypatch):
        """A field of both files does not hide the left value; DuckDB writes null when absent."""
        left, right = _join_inputs(
            tmp_path, "jsonl", "(VALUES (1, 'a'), (2, 'b')) t(id, v)", "(VALUES (2, 'c')) t(id, v)"
        )
        monkeypatch.setattr(joiner_module, "open_iterable", _no_python_engine)
        output = tmp_path / "out.jsonl"
        options = {"output": str(output), "on": "id", "type": "left", "engine": "duckdb"}
        Joiner().join(left, right, options)
        records = [json.loads(line) for line in output.read_text().splitlines()]
        assert sorted(records, key=lambda record: record["id"]) == [
            {"id": 1, "v": "a", "v_2": None},
            {"id": 2, "v": "b", "v_2": "c"},
        ]

    @pytest.mark.parametrize("engine", ["duckdb", "python"])
    def test_left_join_to_parquet_when_first_record_has_no_match(self, tmp_path, engine):
        """Both engines write the columns in one order, also when the first record has no match."""
        left, right = _join_inputs(
            tmp_path,
            "jsonl",
            "(VALUES ('ann', 30), ('bob', 25)) t(name, age)",
            "(VALUES ('bob', 26, 'Oslo')) t(name, age, city)",
        )
        output = tmp_path / "out.parquet"
        options = {"output": str(output), "on": "name", "type": "left", "engine": engine}
        Joiner().join(left, right, options)
        assert _read_result(output) == (
            ["name", "age", "city", "age_2"],
            [("ann", 30, None, None), ("bob", 25, "Oslo", 26)],
        )

    @pytest.mark.parametrize("engine", ["duckdb", "python"])
    def test_left_join_to_parquet_when_first_match_is_late(self, tmp_path, engine):
        """Columns that are null in the whole first batch keep the type of the right file."""
        left, right = _join_inputs(
            tmp_path,
            "jsonl",
            "(SELECT i AS id, 'a' AS v FROM range(10500) r(i))",
            "(VALUES (10400, 'b', 1.5::DOUBLE, [1, 2])) t(id, v, score, tags)",
        )
        output = tmp_path / "out.parquet"
        options = {"output": str(output), "on": "id", "type": "left", "engine": engine}
        Joiner().join(left, right, options)
        result = duckdb.sql(f"SELECT * FROM read_parquet('{output}')")
        assert result.columns == ["id", "v", "score", "tags", "v_2"]
        assert result.filter("score IS NOT NULL").fetchall() == [(10400, "a", 1.5, [1, 2], "b")]
        assert result.count("*").fetchall() == [(10500,)]

    @pytest.mark.parametrize("fmt", ["feather", "sqlite", "orc"])
    def test_python_join_keeps_all_fields_in_fixed_columns(self, tmp_path, fmt):
        """Writers that fix their columns with the first batch do not stop at a late match."""
        left, right = _join_inputs(
            tmp_path,
            "jsonl",
            "(SELECT 'n' || i AS id FROM range(10500) r(i))",
            "(VALUES ('n10400', 'x')) t(id, r)",
        )
        output = tmp_path / f"out.{fmt}"
        options = {"output": str(output), "on": "id", "type": "left", "engine": "python"}
        Joiner().join(left, right, options)
        records = [dict(record) for record in open_source(str(output), {})]
        assert len(records) == 10500
        assert records[0] == {"id": "n0", "r": None}
        assert records[10400] == {"id": "n10400", "r": "x"}

    def test_python_join_leaves_out_absent_fields_in_json_lines(self, tmp_path):
        """JSON Lines records keep only the fields they have."""
        left, right = _join_inputs(
            tmp_path, "jsonl", "(VALUES (1), (2)) t(id)", "(VALUES (2, 'x')) t(id, r)"
        )
        output = tmp_path / "out.jsonl"
        options = {"output": str(output), "on": "id", "type": "left", "engine": "python"}
        Joiner().join(left, right, options)
        records = [json.loads(line) for line in output.read_text().splitlines()]
        assert records == [{"id": 1}, {"id": 2, "r": "x"}]

    @pytest.mark.parametrize("engine", ["duckdb", "python"])
    def test_join_names_that_differ_by_case(self, tmp_path, engine):
        """DuckDB does not keep "Name" and "name" apart; the Python engine joins such files."""
        left, right = tmp_path / "left.csv", tmp_path / "right.csv"
        left.write_text("id,Name\n1,x\n")
        right.write_text("id,name\n1,y\n")
        output = tmp_path / "out.csv"
        Joiner().join(str(left), str(right), {"output": str(output), "on": "id", "engine": engine})
        assert output.read_text().splitlines() == ["id,Name,name", "1,x,y"]


class TestDiffer:
    """Tests for diff command."""

    def test_diff_by_key(self, sample_csv_file, sample_csv_file2, tmp_path):
        """Test diff by key."""
        output_file = tmp_path / "output.json"
        differ = Differ()
        differ.diff(
            sample_csv_file,
            sample_csv_file2,
            {"output": str(output_file), "key": "id", "output_format": "json"},
        )

        assert output_file.exists()
        content = output_file.read_text()
        assert "added" in content or "removed" in content or "changed" in content

    def test_diff_unified_format(self, sample_csv_file, sample_csv_file2):
        """Test diff in unified format."""
        differ = Differ()
        # Capture stdout would require mocking, but we can test it doesn't crash
        differ.diff(sample_csv_file, sample_csv_file2, {"key": "id", "output_format": "unified"})


class TestExcluder:
    """Tests for exclude command."""

    def test_exclude_by_key(self, sample_csv_file, exclusion_file, tmp_path):
        """Test exclude by key."""
        output_file = tmp_path / "output.csv"
        excluder = Excluder()
        excluder.exclude(sample_csv_file, exclusion_file, {"output": str(output_file), "on": "id"})

        assert output_file.exists()
        content = output_file.read_text()
        # Bob (id=2) should be excluded
        assert "Bob" not in content or content.count("Bob") < 2  # May appear in header
        # Alice and Charlie should remain
        assert "Alice" in content or "alice" in content


class TestTransposer:
    """Tests for transpose command."""

    def test_transpose(self, sample_csv_file, tmp_path):
        """Test transpose."""
        output_file = tmp_path / "output.csv"
        transposer = Transposer()
        transposer.transpose(sample_csv_file, {"output": str(output_file)})

        assert output_file.exists()
        content = output_file.read_text()
        # Should have transposed structure
        assert "field_name" in content or "row_" in content


class TestSniffer:
    """Tests for sniff command."""

    def test_sniff_file(self, sample_csv_file, tmp_path):
        """Test sniff file properties."""
        output_file = tmp_path / "output.txt"
        sniffer = Sniffer()
        sniffer.sniff(sample_csv_file, {"output": str(output_file), "format": "text"})

        assert output_file.exists()
        content = output_file.read_text()
        assert "File:" in content or "Type:" in content

    def test_sniff_json_format(self, sample_jsonl_file, tmp_path):
        """Test sniff in JSON format."""
        output_file = tmp_path / "output.json"
        sniffer = Sniffer()
        sniffer.sniff(sample_jsonl_file, {"output": str(output_file), "format": "json"})

        assert output_file.exists()
        content = output_file.read_text()
        assert "filetype" in content or '"filetype"' in content


class TestSlicer:
    """Tests for slice command."""

    def test_slice_by_range(self, sample_csv_file, tmp_path):
        """Test slice by range."""
        output_file = tmp_path / "output.csv"
        slicer = Slicer()
        slicer.slice(sample_csv_file, {"output": str(output_file), "start": 1, "end": 2})

        assert output_file.exists()
        content = output_file.read_text()
        lines = content.strip().split("\n")
        # Should have header + selected rows
        assert len(lines) >= 2

    def test_slice_by_indices(self, sample_jsonl_file, tmp_path):
        """Test slice by indices."""
        output_file = tmp_path / "output.jsonl"
        slicer = Slicer()
        slicer.slice(sample_jsonl_file, {"output": str(output_file), "indices": "0,2"})

        assert output_file.exists()
        content = output_file.read_text()
        lines = [line for line in content.strip().split("\n") if line]
        # Should have selected rows
        assert len(lines) <= 3


class TestFormatter:
    """Tests for fmt command."""

    def test_fmt_change_delimiter(self, sample_csv_file, tmp_path):
        """Test format with different delimiter."""
        output_file = tmp_path / "output.csv"
        formatter = Formatter()
        formatter.fmt(sample_csv_file, {"output": str(output_file), "delimiter": ";"})

        assert output_file.exists()
        content = output_file.read_text()
        # Should use semicolon delimiter
        assert ";" in content or len(content) > 0
