"""`analyze` on files DuckDB does not read: the fields from the Python engine, or an error."""

import bz2
import gzip
import json
import sys

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pyarrow import orc
from typer.testing import CliRunner

from undatum.cmds.analyzer import analyze
from undatum.common.errors import UndatumError
from undatum.common.format_names import format_from_name
from undatum.core import app
from undatum.utils import detect_delimiter

RECORDS = [{"id": i, "name": f"имя{i}", "score": i / 2} for i in range(5)]
FIELD_TYPES = {"id": "BIGINT", "name": "VARCHAR", "score": "DOUBLE"}
# Commas in the values: a delimiter guessed from them, or from the compressed bytes, is wrong.
TSV = "id\tname\tnote\n" + "".join(f"{i}\tn{i}\ta,b,c{i},d\n" for i in range(50))


def _write(path, fmt: str) -> bytes:
    """Write RECORDS to ``path`` and return its bytes."""
    table = pa.Table.from_pylist(RECORDS)
    if fmt == "orc":
        orc.write_table(table, str(path))
    elif fmt == "parquet":
        pq.write_table(table, str(path))
    else:
        new = pa.ipc.new_file if fmt == "arrow" else pa.ipc.new_stream
        with new(str(path), table.schema) as writer:
            writer.write_table(table)
    return path.read_bytes()


def _lz4(data: bytes) -> bytes:
    return pytest.importorskip("lz4.frame").compress(data)


def _report(path, *args) -> dict:
    result = CliRunner().invoke(app, ["analyze", str(path), "--json", *args])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _error(path, *args) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["analyze", str(path), "--json", *args])
    assert result.stdout == ""
    error = json.loads(result.stderr[result.stderr.index("{") :])["error"]
    assert error["exit_code"] == result.exit_code
    return result.exit_code, error["message"]


def _check(report: dict) -> None:
    assert (report["success"], report["total_tables"], report["total_records"]) == (True, 1, 5)
    (table,) = report["tables"]
    assert (table["num_records"], table["num_cols"]) == (5, 3)
    assert {field["name"]: field["ftype"] for field in table["fields"]} == FIELD_TYPES


class TestOtherFormats:
    @pytest.mark.parametrize("engine", ["auto", "python"])
    @pytest.mark.parametrize("fmt", ["orc", "arrow"])
    def test_orc_and_arrow(self, tmp_path, fmt, engine):
        path = tmp_path / f"data.{fmt}"
        _write(path, fmt)
        _check(_report(path, "--engine", engine))

    @pytest.mark.parametrize("fmt", ["orc", "arrow", "parquet"])
    @pytest.mark.parametrize(
        ("codec", "compress"), [("gz", gzip.compress), ("bz2", bz2.compress), ("lz4", _lz4)]
    )
    def test_compressed(self, tmp_path, fmt, codec, compress):
        path = tmp_path / f"data.{fmt}.{codec}"
        path.write_bytes(compress(_write(tmp_path / "plain", fmt)))
        report = _report(path)
        _check(report)
        assert (report["file_type"], report["compression"]) == (fmt, codec)

    def test_compressed_parquet_does_not_warn(self, tmp_path):
        path = tmp_path / "data.parquet.gz"
        path.write_bytes(gzip.compress(_write(tmp_path / "plain", "parquet")))
        result = CliRunner().invoke(app, ["analyze", str(path)])
        assert (result.exit_code, result.stderr) == (0, "")

    def test_counts_past_the_sample(self, tmp_path):
        path = tmp_path / "data.orc"
        _write(path, "orc")
        report = analyze(str(path), objects_limit=2)
        assert report.total_records == report.tables[0].num_records == 5

    def test_field_statistics(self, tmp_path):
        path = tmp_path / "data.orc"
        _write(path, "orc")
        (table,) = analyze(str(path)).tables
        assert {field.unique_count for field in table.fields} == {5}

    def test_yaml(self, tmp_path):
        path = tmp_path / "data.yaml"
        path.write_text("- a: 1\n- a: 2\n", encoding="utf8")
        report = _report(path)
        assert report["total_records"] == 2
        assert [field["name"] for field in report["tables"][0]["fields"]] == ["a"]

    @pytest.mark.parametrize("name", ["it's.jsonl", "it's.json"])
    def test_quote_in_the_file_name(self, tmp_path, name):
        path = tmp_path / name
        path.write_text(json.dumps(RECORDS[1]) + "\n", encoding="utf8")
        report = _report(path)
        assert [field["name"] for field in report["tables"][0]["fields"]] == list(FIELD_TYPES)

    def test_no_scan_reads_nothing(self, tmp_path):
        path = tmp_path / "data.orc"
        path.write_bytes(b"not ORC")
        report = _report(path, "--no-scan")
        assert (report["success"], report["file_type"], report["tables"]) == (True, "orc", [])

    def test_xml_without_repeated_elements_has_no_tables(self, tmp_path):
        path = tmp_path / "data.xml"
        path.write_text("<a><b>1</b></a>", encoding="utf8")
        report = _report(path)
        assert (report["total_tables"], report["total_records"], report["tables"]) == (0, 0, [])


class TestLz4Text:
    def test_name(self):
        assert format_from_name("data.tsv.lz4") == ("tsv", "lz4")

    @pytest.mark.parametrize("engine", ["auto", "python"])
    def test_tsv(self, tmp_path, engine):
        path = tmp_path / "data.tsv.lz4"
        path.write_bytes(_lz4(TSV.encode()))
        report = _report(path, "--engine", engine)
        assert (report["file_type"], report["compression"]) == ("tsv", "lz4")
        assert report["total_records"] == 50
        assert [f["name"] for f in report["tables"][0]["fields"]] == ["id", "name", "note"]

    def test_csv_delimiter_is_detected_in_the_text(self, tmp_path):
        path = tmp_path / "data.csv.lz4"
        path.write_bytes(_lz4(TSV.replace(",", " ").replace("\t", ";").encode()))
        assert detect_delimiter(str(path)) == ";"
        fields = _report(path)["tables"][0]["fields"]
        assert [field["name"] for field in fields] == ["id", "name", "note"]


class TestUnreadableFiles:
    @pytest.mark.parametrize(
        "name",
        [
            "data.orc",
            "data.arrow",
            "data.parquet",
            "data.parquet.gz",
            "data.csv.bz2",
            "data.csv.7z",
            "data.docx",
            "data.xlsx",
            "data.xml",
        ],
    )
    def test_damaged_file(self, tmp_path, name):
        path = tmp_path / name
        path.write_bytes(b"not the format of the extension")
        exit_code, message = _error(path)
        assert exit_code == 1
        assert message.startswith(f"Cannot read {path}: ")

    def test_parquet_zst_names_the_compression(self, tmp_path):
        """iterabledata cannot seek in zstd streams."""
        zstandard = pytest.importorskip("zstandard")
        path = tmp_path / "data.parquet.zst"
        data = _write(tmp_path / "plain", "parquet")
        path.write_bytes(zstandard.ZstdCompressor().compress(data))
        exit_code, message = _error(path)
        assert exit_code == 1
        assert "zst compression may be the cause" in message

    @pytest.mark.parametrize("name", ["data", "data.unknown", "data.7z"])
    def test_unknown_format(self, tmp_path, name):
        path = tmp_path / name
        path.write_bytes(b"\x00\x01\x02")
        exit_code, message = _error(path)
        assert exit_code == 1
        assert message.startswith(f"Cannot tell the format of {path}")

    def test_missing_codec_package(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "brotli_file", None)
        monkeypatch.delitem(sys.modules, "iterable.codecs.brotlicodec", raising=False)
        path = tmp_path / "data.jsonl.br"
        path.write_bytes(b"any")
        exit_code, message = _error(path)
        assert exit_code == 2
        assert "brotli_file" in message

    @pytest.mark.parametrize("name", ["data.orc", "data.parquet.gz", "data.tsv.lz4"])
    def test_engine_duckdb_is_refused(self, tmp_path, name):
        path = tmp_path / name
        path.write_bytes(b"any")
        exit_code, message = _error(path, "--engine", "duckdb")
        assert exit_code == 1
        assert message.startswith(f"DuckDB cannot read {path}")
        assert "--engine auto" in message

    def test_engine_duckdb_with_python_only_options(self, tmp_path):
        path = tmp_path / "data.jsonl"
        path.write_text('{"a": {"b": 1}}\n', encoding="utf8")
        with pytest.raises(UndatumError, match="--flatten-nested need the Python engine"):
            analyze(str(path), engine="duckdb", options={"flatten_nested": True})
