import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from undatum.cmds import doc as doc_module
from undatum.cmds.doc import Documenter
from undatum.common.errors import DependencyError, UndatumError
from undatum.core import app


def test_doc_json_output(tmp_path):
    input_file = Path(__file__).parent / "fixtures" / "2cols6rows.csv"
    output_file = tmp_path / "doc.json"

    Documenter().document(
        str(input_file), options={"format": "json", "output": str(output_file), "sample_size": 2}
    )

    data = json.loads(output_file.read_text(encoding="utf8"))
    assert data["metadata"]["file_type"] == "csv"
    for key in [
        "title",
        "keywords",
        "geographic_coverage",
        "temporal_coverage",
        "languages",
        "data_theme",
    ]:
        assert key in data["metadata"]
    assert data["schema"]["tables"]
    assert isinstance(data.get("pii_fields"), list)
    field_entry = data["schema"]["tables"][0]["fields"][0]
    assert "semantic_types" in field_entry
    assert "pii" in field_entry
    assert len(data["samples"]) == 2


def test_doc_flatten_nested_samples(tmp_path):
    src = tmp_path / "nested.jsonl"
    src.write_text(
        '{"name": "TJK", "capital_city": {"lat": 38.56, "lon": 68.77}}\n',
        encoding="utf8",
    )
    output_file = tmp_path / "doc.json"
    Documenter().document(
        str(src),
        options={
            "format": "json",
            "output": str(output_file),
            "sample_size": 1,
            "flatten_nested": True,
            "engine": "iterable",
        },
    )
    data = json.loads(output_file.read_text(encoding="utf8"))
    assert data["samples"][0]["capital_city.lat"] == 38.56
    names = [field["name"] for field in data["schema"]["tables"][0]["fields"]]
    assert "capital_city.lat" in names
    assert "capital_city.lon" in names


def test_doc_markdown_output(tmp_path):
    input_file = Path(__file__).parent / "fixtures" / "2cols6rows.csv"
    output_file = tmp_path / "doc.md"

    Documenter().document(
        str(input_file),
        options={"format": "markdown", "output": str(output_file), "sample_size": 1},
    )

    content = output_file.read_text(encoding="utf8")
    assert "# Dataset Documentation" in content
    assert "## Metadata" in content
    assert "## Schema" in content
    assert "## Samples" in content
    assert "- **geographic_coverage**:" in content
    assert "  - coordinates_present: No" in content


@pytest.fixture
def personal_data(tmp_path):
    path = tmp_path / "people.csv"
    path.write_text("id,email\n1,ann@example.com\n2,bob@example.com\n", encoding="utf8")
    return str(path)


def _scan(monkeypatch, entries, installed=True):
    monkeypatch.setattr(doc_module, "_run_metacrafter_scan", lambda filename: entries)
    monkeypatch.setattr("shutil.which", lambda name: name if installed else None)


@pytest.mark.parametrize("extra", [[], ["--pii-detect"]])
@pytest.mark.parametrize("outtype", ["markdown", "json", "yaml", "text"])
def test_doc_masks_the_samples(personal_data, monkeypatch, extra, outtype):
    _scan(monkeypatch, [{"key": "email", "tags": ["pii"]}])
    result = CliRunner().invoke(
        app, ["doc", personal_data, "--pii-mask-samples", "-O", outtype, *extra]
    )
    assert result.exit_code == 0, result.output
    assert "***" in result.output and "example.com" not in result.output


@pytest.mark.parametrize("extra", [[], ["--pii-detect"]])
def test_doc_stops_when_metacrafter_is_missing(personal_data, tmp_path, monkeypatch, extra):
    """A warning and a report with the values readable was the result before."""
    _scan(monkeypatch, None, installed=False)
    monkeypatch.setattr(doc_module, "analyze", lambda *args, **kwargs: pytest.fail("too late"))
    output = tmp_path / "doc.md"
    result = CliRunner().invoke(
        app, ["doc", personal_data, "--pii-mask-samples", "--output", str(output), *extra]
    )
    assert isinstance(result.exception, DependencyError)
    assert result.exception.exit_code == 2
    assert not output.exists() and "example.com" not in result.output


def test_doc_stops_when_the_scan_fails(personal_data, tmp_path, monkeypatch):
    _scan(monkeypatch, None)
    output = tmp_path / "doc.md"
    result = CliRunner().invoke(
        app, ["doc", personal_data, "--pii-mask-samples", "--output", str(output)]
    )
    assert isinstance(result.exception, UndatumError)
    assert "could not scan" in str(result.exception)
    assert not output.exists() and "example.com" not in result.output


def test_doc_masks_nothing_when_nothing_is_personal(personal_data, monkeypatch):
    _scan(monkeypatch, [])
    result = CliRunner().invoke(app, ["doc", personal_data, "--pii-mask-samples"])
    assert result.exit_code == 0 and "ann@example.com" in result.output


def test_doc_without_samples_needs_no_scan(personal_data, monkeypatch):
    _scan(monkeypatch, None, installed=False)
    result = CliRunner().invoke(
        app, ["doc", personal_data, "--pii-mask-samples", "--sample-size", "0"]
    )
    assert result.exit_code == 0, result.output
    assert "example.com" not in result.output


def test_doc_pii_detect_alone_still_reports(personal_data, monkeypatch):
    _scan(monkeypatch, None, installed=False)
    result = CliRunner().invoke(app, ["doc", personal_data, "--pii-detect"])
    assert result.exit_code == 0, result.output


def test_doc_semantic_types_options(tmp_path, monkeypatch):
    _scan(monkeypatch, [{"key": "name", "tags": ["pii"]}])
    input_file = Path(__file__).parent / "fixtures" / "2cols6rows.csv"
    output_file = tmp_path / "doc.json"

    Documenter().document(
        str(input_file),
        options={
            "format": "json",
            "output": str(output_file),
            "sample_size": 1,
            "semantic_types": True,
            "pii_detect": True,
            "pii_mask_samples": True,
        },
    )

    data = json.loads(output_file.read_text(encoding="utf8"))
    assert "pii_fields" in data
    assert data["schema"]["tables"]
