"""What undatum relies on since iterabledata 1.3: archives, and records a format cannot hold."""

import json

import pytest
from iterable import open_iterable
from iterable.exceptions import WriteError
from typer.testing import CliRunner

from undatum.__main__ import main
from undatum.common.errors import error_code, exit_code_for, format_error_message
from undatum.common.format_names import codec_id
from undatum.core import app

ROWS = [{"id": "1", "name": "a"}, {"id": "2", "name": "b"}]


def _run(*args):
    return CliRunner().invoke(app, [str(arg) for arg in args])


def _fail(monkeypatch, capsys, *args):
    """Exit code and message of a command that fails, from the real entry point."""
    monkeypatch.setattr("sys.argv", ["undatum", *map(str, args)])
    with pytest.raises(SystemExit) as stopped:
        main()
    return stopped.value.code, capsys.readouterr().err


def _write_7z(path, text):
    import py7zr

    with py7zr.SevenZipFile(path, "w") as archive:
        archive.writestr(text, "data.csv")


class TestCodecs:
    @pytest.mark.parametrize("command", ["head", "count", "analyze", "schema", "stats"])
    def test_7z_is_read(self, tmp_path, command):
        path = tmp_path / "data.csv.7z"
        _write_7z(path, "id,name\n1,a\n2,b\n")
        result = _run(command, path)
        assert result.exit_code == 0, result.stderr

    def test_codec_without_id(self, tmp_path):
        """The bzip2 codec has no ``id()``, and LTSV is not one of the formats known by name."""
        path = tmp_path / "data.ltsv.bz2"
        with open_iterable(str(path), mode="w") as output:
            output.write_bulk(ROWS)
        result = _run("head", path, "--format-out", "jsonl")
        assert result.exit_code == 0, result.stderr
        assert [json.loads(line) for line in result.stdout.splitlines()] == ROWS

    def test_codec_id(self):
        class Named:
            @staticmethod
            def id():
                return "gz"

        assert codec_id(None, "data.csv") is None
        assert codec_id(Named, "data.csv.gzip") == "gz"
        assert codec_id(object, "dir.x/data.csv.BZ2") == "bz2"

    @pytest.mark.parametrize("extension", ["csv.zip", "xlsx.gz", "xlsx.zip"])
    def test_written_archives_read_back(self, tmp_path, extension):
        source, path = tmp_path / "in.jsonl", tmp_path / f"out.{extension}"
        source.write_text("".join(json.dumps(row) + "\n" for row in ROWS), encoding="utf-8")
        result = _run("convert", source, path)
        assert result.exit_code == 0, result.stderr
        with open_iterable(str(path)) as records:
            assert [{key: str(row[key]) for key in row} for row in records] == ROWS

    def test_7z_is_not_written(self, tmp_path, monkeypatch, capsys):
        source, path = tmp_path / "in.csv", tmp_path / "out.csv.7z"
        source.write_text("id\n1\n", encoding="utf-8")
        path.write_bytes(b"old")
        exit_code, message = _fail(monkeypatch, capsys, "convert", source, path)
        assert exit_code == 1
        assert "7z archives can only be read" in message
        assert path.read_bytes() == b"old"


class TestRejectedRecords:
    @pytest.mark.parametrize("extension", ["nt", "ilp", "libsvm", "xyz"])
    def test_convert_writes_nothing(self, tmp_path, monkeypatch, capsys, extension):
        source, path = tmp_path / "in.jsonl", tmp_path / f"out.{extension}"
        source.write_text(json.dumps(ROWS[0]) + "\n", encoding="utf-8")
        exit_code, message = _fail(monkeypatch, capsys, "convert", source, path)
        assert exit_code == 1
        assert message.startswith("Error: Cannot write the output: ")
        assert [item.name for item in tmp_path.iterdir()] == ["in.jsonl"]

    @pytest.mark.parametrize("cause", [None, ValueError("bad"), WriteError("bad")])
    def test_user_error(self, cause):
        error = WriteError("no subject")
        error.__cause__ = cause
        assert (exit_code_for(error), error_code(error)) == (1, "invalid_value")
        assert format_error_message(error) == "Cannot write the output: no subject"

    def test_other_causes_stay_internal(self):
        error = WriteError("Failed to write rows 1-2: No space left on device")
        error.__cause__ = OSError(28, "No space left on device")
        assert (exit_code_for(error), error_code(error)) == (4, "internal_error")
        assert format_error_message(error).startswith("Internal error (WriteError): ")
