"""The prompts of ``undatum ai doc``, ``ai suggest`` and the agent tools hold no personal data.

A fake provider records what iterabledata would send.
"""

from __future__ import annotations

import importlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from typer.testing import CliRunner

from undatum.ai.redaction import PromptRedactor, redacted_prompts
from undatum.cli.ai_cli import DEFAULT_DOC_BLOCKS
from undatum.common.errors import DependencyError, UndatumError
from undatum.core import app
from undatum.tools import schemas
from undatum.tools.sandbox import configure_sandbox

AI_DOC = importlib.import_module("iterable.ai.doc")
AI_BLOCKS = importlib.import_module("iterable.ai.blocks")
AI_SEMANTIC = importlib.import_module("iterable.ai.semantic")
AI_SUGGEST = importlib.import_module("iterable.ai.suggest")

# Every e-mail address ends in example.org and every phone number starts with 7916.
SECRETS = ("example.org", "7916")
CSV = "id,name,email,phone\n" + "".join(
    f"{i},Anna{i % 2},ann{i % 2}@example.org,7916000000{i % 2}\n" for i in range(40)
)
NESTED = "".join(
    json.dumps(
        {
            "id": i,
            "city": "Riga",
            "user": {"email": f"ann{i}@example.org", "age": 30 + i},
            "calls": [{"phone": f"+7916000000{i}", "min": i}],
            "phones": [f"+7916000001{i}"],
            "raw": json.dumps({"email": f"raw{i}@example.org", "ok": True}),
        }
    )
    + "\n"
    for i in range(3)
)


class Recorder:
    """An AI provider that keeps the prompts it gets."""

    def __init__(self):
        self.sent: list[str] = []

    def generate_structured(self, prompt, *args, **kwargs):
        self.sent.append(prompt)
        return {}

    def generate(self, prompt, *args, **kwargs):
        self.sent.append(prompt)
        return '{"operations": []}'

    def get_usage_info(self):
        return None


@pytest.fixture
def prompts(monkeypatch):
    provider = Recorder()
    for module in (AI_DOC, AI_SUGGEST):
        monkeypatch.setattr(module, "get_provider", lambda *args, **kwargs: provider)
    monkeypatch.delenv("UNDATUM_AI_PII_MASK_SAMPLES", raising=False)
    return provider.sent


@pytest.fixture
def files(tmp_path):
    (tmp_path / "flat.csv").write_text(CSV, encoding="utf8")
    (tmp_path / "nested.jsonl").write_text(NESTED, encoding="utf8")
    return tmp_path


def _scan(monkeypatch, entries, installed=True):
    monkeypatch.setattr(AI_SEMANTIC, "run_metacrafter_scan", lambda filename: entries)
    monkeypatch.setattr("shutil.which", lambda name: name if installed else None)


def _doc(path, *argv, provider="openai"):
    return CliRunner().invoke(
        app, ["ai", "doc", str(path), "--provider", provider, "--api-key", "fake", *argv]
    )


def _found(text):
    return [secret for secret in SECRETS if secret in text]


@pytest.mark.parametrize("provider", ["openai", "openai-compatible"])
@pytest.mark.parametrize("blocks", [None, *DEFAULT_DOC_BLOCKS])
@pytest.mark.parametrize("name", ["flat.csv", "nested.jsonl"])
def test_remote_prompts_are_masked(prompts, files, name, blocks, provider):
    """The schema and the statistics had the values that were masked in the sample rows."""
    result = _doc(files / name, *(["--blocks", blocks] if blocks else []), provider=provider)
    assert result.exit_code == 0, result.output
    # The model is not asked for statistics, nor for a codebook without repeated values.
    assert prompts or blocks == "statistics" or (blocks, name) == ("codebook", "nested.jsonl")
    assert _found("".join(prompts)) == []


def test_other_values_stay_in_the_prompt(prompts, files):
    assert _doc(files / "nested.jsonl", "--blocks", "quality").exit_code == 0
    assert "Riga" in prompts[0] and '"age": 31' in prompts[0]
    assert '"unique_count": 3' in prompts[0] and "***" in prompts[0]


def test_codebook_prompt(prompts, files):
    assert _doc(files / "flat.csv", "--blocks", "codebook").exit_code == 0
    assert "Anna1" in prompts[0] and '"top_values": "***"' in prompts[0]


def test_workbook_tables(prompts, tmp_path):
    """Every sheet has its own schema prompt."""
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    book.active.append(["id", "email"])
    book.active.append([1, "ann@example.org"])
    sheet = book.create_sheet("Calls")
    sheet.append(["id", "phone"])
    sheet.append([1, 79160000001])
    book.save(tmp_path / "book.xlsx")
    assert _doc(tmp_path / "book.xlsx").exit_code == 0
    text = "".join(prompts)
    assert "phone" in text and _found(text) == []


def test_local_statistics_are_real(prompts, files):
    """That block is not sent: the file holds what the user's own data holds."""
    result = _doc(files / "flat.csv", "--blocks", "general,statistics", "-O", "json")
    assert result.exit_code == 0 and "example.org" in result.output
    assert _found("".join(prompts)) == []


@pytest.mark.parametrize("setting", [None, "flag", "environment"])
def test_local_provider(prompts, files, monkeypatch, setting):
    """A local provider gets the values unless the user asks for masking."""
    _scan(monkeypatch, [])
    if setting == "environment":
        monkeypatch.setenv("UNDATUM_AI_PII_MASK_SAMPLES", "true")
    argv = ["--pii-mask-samples"] if setting == "flag" else []
    assert _doc(files / "flat.csv", *argv, provider="ollama").exit_code == 0
    assert _found("".join(prompts)) == ([] if setting else list(SECRETS))


@pytest.mark.parametrize("option", ["--pii-detect", "--pii-mask-samples"])
def test_fields_metacrafter_finds(prompts, files, monkeypatch, option):
    """Their names say nothing, so only the scan can tell."""
    _scan(
        monkeypatch,
        [{"key": "name", "tags": ["pii"]}, {"key": "user.age", "tags": "PII"}, {"key": "id"}],
    )
    assert _doc(files / "flat.csv", option, "--blocks", "quality").exit_code == 0
    assert _doc(files / "nested.jsonl", option, "--blocks", "quality").exit_code == 0
    assert "Anna" not in prompts[0] and '"age": "***"' in prompts[1]
    assert '"age": 31' not in prompts[1] and "Riga" in prompts[1]


@pytest.mark.parametrize("option", ["--pii-detect", "--pii-mask-samples"])
@pytest.mark.parametrize("installed", [True, False])
def test_stops_without_a_scan(prompts, files, monkeypatch, option, installed):
    _scan(monkeypatch, None, installed=installed)
    result = _doc(files / "flat.csv", option)
    assert type(result.exception) is (UndatumError if installed else DependencyError)
    assert "--pii-detect" in str(result.exception)
    assert prompts == []


def _render(samples):
    """What the ``general`` block sends for these sample rows."""
    provider = Recorder()
    context = AI_BLOCKS.BlockContext(samples=samples, provider=provider)
    AI_BLOCKS.render_block("general", context)
    return provider.sent[0]


def test_masking_ends_with_the_request():
    rows = [{"email": "ann@example.org"}]
    with pytest.raises(RuntimeError), redacted_prompts(PromptRedactor()):
        assert "example.org" not in _render(rows)
        raise RuntimeError
    assert "example.org" in _render(rows)


def test_requests_in_threads_do_not_change_each_other():
    """An agent runs tools in threads; the end of one request ended the masking of another."""
    rows = [{"email": "ann@example.org"}]
    masked, ended = Event(), Event()

    def remote():
        with redacted_prompts(PromptRedactor()):
            masked.set()
            assert ended.wait(10)
            return _render(rows)

    def local():
        assert masked.wait(10)
        before = _render(rows)
        with redacted_prompts(PromptRedactor()):
            pass
        ended.set()
        return before

    with ThreadPoolExecutor(2) as pool:
        remote_prompt, local_prompt = pool.submit(remote), pool.submit(local)
        assert "example.org" not in remote_prompt.result()
        assert "example.org" in local_prompt.result()


@pytest.mark.parametrize("name", ["flat.csv", "nested.jsonl"])
@pytest.mark.parametrize("provider", ["openai", "openai-compatible", "ollama"])
def test_suggest_prompt(prompts, files, name, provider):
    """The schema in the prompt had example values of every column."""
    argv = ["ai", "suggest", str(files / name), "drop empty columns", "--provider", provider]
    result = CliRunner().invoke(app, argv)
    assert result.exit_code == 0, result.output
    assert len(prompts) == 1 and ("Anna1" in prompts[0] or "Riga" in prompts[0])
    assert _found(prompts[0]) == ([] if provider != "ollama" else list(SECRETS))


def test_unknown_facts_about_a_hidden_column_are_masked():
    """A new fact in iterabledata may hold a value, so only known ones pass."""
    columns = {
        "phone": {"type": "integer", "min": 79160000001, "mode": 79160000001},
        "n": {"min": 1},
    }
    assert PromptRedactor().columns(columns) == {
        "phone": {"type": "integer", "min": "***", "mode": "***"},
        "n": {"min": 1},
    }


# ------------------------------------------------------------------------- agent tools

TOOLS = {
    "generate_documentation": {},
    "generate_documentation blocks": {"blocks": ["general", "schema", "quality"]},
    "suggest_transform": {"goal": "drop empty columns"},
    "analyze_dataset": {"autodoc": True},
}


@pytest.fixture
def call(files):
    """Call a tool the way the MCP server does."""
    configure_sandbox(str(files))

    def run(name, file, provider, **arguments):
        name = name.split()[0]
        key = "autodoc_provider" if name == "analyze_dataset" else "provider"
        chosen = {key: provider} if provider else {}
        return schemas.call_tool(name, {"path": str(files / file), **chosen, **arguments})

    yield run
    configure_sandbox(allow_anywhere=True)


@pytest.mark.parametrize("provider", ["openai", "openai-compatible", "ollama", None])
@pytest.mark.parametrize("file", ["flat.csv", "nested.jsonl"])
@pytest.mark.parametrize("tool", TOOLS)
def test_tool_prompts(prompts, call, tool, file, provider):
    """The schema, the nested objects and the keywords held real values."""
    result = call(tool, file, provider, **TOOLS[tool])
    assert result["ok"], result
    sent = "".join(prompts)
    assert "Anna1" in sent or "Riga" in sent
    assert _found(sent) == (list(SECRETS) if provider == "ollama" else [])


@pytest.mark.parametrize("tool", ["generate_documentation", "analyze_dataset"])
def test_keywords_come_from_masked_rows(prompts, call, tool):
    assert call(tool, "flat.csv", "openai", **TOOLS[tool])["ok"]
    line = next(line for line in prompts[0].splitlines() if line.startswith("Keywords:"))
    assert "anna0" in line and "ann0" not in line


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("option", ["pii_detect", "pii_mask_samples"])
def test_tool_needs_the_scan(prompts, call, monkeypatch, tool, option):
    """A tool reports the missing program instead of sending what it could not check."""
    for installed, code in ((False, "missing_dependencies"), (True, "pii_scan_failed")):
        _scan(monkeypatch, None, installed=installed)
        result = call(tool, "flat.csv", "openai", **TOOLS[tool], **{option: True})
        assert not result["ok"] and result["code"] == code
    assert prompts == []


def test_tool_without_a_model(prompts, call):
    """The result is for the caller: only requests to a provider are masked."""
    result = call("analyze_dataset", "flat.csv", "openai")
    assert "example.org" in json.dumps(result) and prompts == []
