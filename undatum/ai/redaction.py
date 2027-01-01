"""Keep personal data out of the prompts of ``undatum ai``, ``--autodoc`` and the agent tools.

iterabledata masks the sample rows it sends to a remote provider, by top-level column name.
The schema and the statistics in the same prompt hold values of the file too (samples,
frequent values, minimum and maximum), and so do the objects inside a row. This module
masks all of them, with the same column-name rules.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from threading import Lock
from typing import TYPE_CHECKING, Any

from ..common.errors import DependencyError, UndatumError

if TYPE_CHECKING:
    from iterable.ai.blocks import BlockContext, BlockResult

HIDDEN = "***"

# What a prompt may say about a hidden column. Any other fact could be one of its values.
SAFE_FACTS = frozenset(
    {
        "type",
        "subtype",
        "nullable",
        "count",
        "null_count",
        "null_fraction",
        "unique_count",
        "is_dictionary",
        "min_length",
        "max_length",
        "avg_length",
    }
)


def require_pii_scan(
    filename: str, entries: list[dict[str, Any]] | None, *, otherwise: str
) -> list[dict[str, Any]]:
    """Return the entries of a metacrafter scan, or stop: nothing could be masked with them.

    Args:
        filename: The scanned file.
        entries: What iterabledata's ``run_metacrafter_scan`` returned.
        otherwise: What the user can do without the scan, as an instruction.

    Raises:
        DependencyError: If metacrafter is not installed.
        UndatumError: If its scan gave no result.
    """
    if entries is not None:
        return entries
    if shutil.which("metacrafter") is None:
        raise DependencyError(
            "metacrafter",
            feature="--pii-mask-samples",
            install_command=f"pip install metacrafter\nOr {otherwise[0].lower()}{otherwise[1:]}",
        )
    raise UndatumError(
        f"metacrafter could not scan '{filename}', so personal data in the samples cannot be "
        f"masked. Nothing was written or sent. {otherwise}",
        context={"file_path": filename},
    )


def is_pii_entry(entry: dict[str, Any]) -> bool:
    """Whether metacrafter marked a field as personal data."""
    from iterable.ai.semantic import parse_metacrafter_matches

    tags = entry.get("tags") or []
    marks = [tags] if isinstance(tags, str) else list(tags)
    marks += [match.get("type", "") for match in parse_metacrafter_matches(entry)]
    return any("pii" in str(mark).lower() for mark in marks)


def pii_field_names(entries: list[dict[str, Any]]) -> list[str]:
    """Return the names of the fields metacrafter marked as personal data."""
    names = (entry.get("key") or entry.get("name") for entry in entries if is_pii_entry(entry))
    return [str(name) for name in names if name]


def find_pii_fields(filename: str) -> list[str]:
    """Return the names of the fields in which metacrafter finds personal data.

    Raises:
        DependencyError: If metacrafter is not installed.
        UndatumError: If it cannot scan the file.
    """
    from iterable.ai.semantic import run_metacrafter_scan

    entries = require_pii_scan(
        filename,
        run_metacrafter_scan(filename),
        otherwise="Leave out --pii-mask-samples and --pii-detect: columns named like personal "
        "data (email, phone, ...) are always masked for remote providers",
    )
    return pii_field_names(entries)


class PromptRedactor:
    """Masks the values of personal-data columns in what a prompt is built from.

    Args:
        pii_fields: Columns to mask besides those whose name looks like personal data; the
            name of a field inside an object is a dotted path.
    """

    def __init__(self, pii_fields: Iterable[str] = ()) -> None:
        self._pii_fields = list(pii_fields)
        self._known: dict[str, bool] = {}

    def hides(self, name: str) -> bool:
        """Whether the values of a column are masked (iterabledata's rules for names)."""
        if name not in self._known:
            from iterable.ai.context import redact_for_llm

            row = redact_for_llm([{name: None}], pii_fields=self._pii_fields)[0]
            self._known[name] = row[name] is not None
        return self._known[name]

    def value(self, value: Any, path: str = "") -> Any:
        """Mask personal data inside a value: an object, a list, or JSON text of one."""
        if isinstance(value, Mapping):
            masked = {}
            for key, item in value.items():
                name = f"{path}.{key}" if path else str(key)
                hidden = self.hides(str(key)) or self.hides(name)
                masked[key] = HIDDEN if hidden else self.value(item, name)
            return masked
        if isinstance(value, list | tuple):
            return [self.value(item, path) for item in value]
        if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
            try:
                parsed = json.loads(value)
            except ValueError:
                return value
            masked_value = self.value(parsed, path)
            return value if masked_value == parsed else json.dumps(masked_value, ensure_ascii=False)
        return value

    def columns(self, columns: Mapping[str, Any]) -> dict[str, Any]:
        """Mask the values in facts about columns (``{column: {fact: value}}``)."""
        return {name: self._facts(str(name), facts) for name, facts in columns.items()}

    def _facts(self, name: str, facts: Any) -> Any:
        if not isinstance(facts, Mapping):
            return HIDDEN if self.hides(name) else self.value(facts, name)
        if self.hides(name):
            return {fact: v if fact in SAFE_FACTS else HIDDEN for fact, v in facts.items()}
        masked = {fact: self.value(value, name) for fact, value in facts.items()}
        if isinstance(facts.get("top_values"), list):
            # {"value": ..., "count": ...}: the value belongs to the column, not to "value".
            masked["top_values"] = [
                {**top, "value": self.value(top.get("value"), name)}
                if isinstance(top, Mapping)
                else self.value(top, name)
                for top in facts["top_values"]
            ]
        return masked

    def table(self, header: Sequence[Any], rows: Iterable[Sequence[Any]]) -> list[list[Any]]:
        """Mask the cells of personal-data columns; a cell without a column is masked too."""
        names = [str(name) for name in header]
        return [
            [
                HIDDEN
                if index >= len(names) or self.hides(names[index])
                else self.value(cell, names[index])
                for index, cell in enumerate(row)
            ]
            for row in rows
        ]

    def schema(self, schema: Mapping[str, Any]) -> dict[str, Any]:
        """Mask the values in a schema of iterabledata's ``ops.schema.infer``."""
        return {
            key: self.columns(part)
            if key in ("fields", "constraints") and isinstance(part, Mapping)
            else self.value(part)
            for key, part in schema.items()
        }

    def context(self, ctx: BlockContext) -> BlockContext:
        """Return a copy of a block context without personal data."""
        return replace(
            ctx,
            schema_info=self.schema(ctx.schema_info or {}),
            samples=self.value(ctx.samples or []),
            statistics=self.columns(ctx.statistics or {}),
        )


# The redactor of the running request. A context variable, so that requests in other threads
# keep their own setting.
_redactor: ContextVar[PromptRedactor | None] = ContextVar("undatum_redactor", default=None)
_install_lock = Lock()
_installed = False


class _ModuleView:
    """A module in which some functions are replaced, for the code that imported it."""

    def __init__(self, module: Any, **functions: Any) -> None:
        self.__dict__.update(functions, _module=module)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._module, name)


def _install() -> None:
    """Put the redactor between iterabledata's data and its prompts, once per process.

    Without an open :func:`redacted_prompts` the replaced functions work as before.
    """
    global _installed
    with _install_lock:
        if _installed:
            return
        from iterable.ai import blocks, doc, suggest

        render, build, redact = (
            blocks.render_block,
            doc._build_documentation_prompt,
            suggest.redact_for_llm,
        )
        infer = suggest.schema.infer

        def render_block(name: str, ctx: BlockContext) -> BlockResult:
            redactor = _redactor.get()
            spec = blocks.BLOCK_REGISTRY.get(name)
            local = spec is not None and not spec.requires_llm
            return render(name, ctx if redactor is None or local else redactor.context(ctx))

        def build_prompt(context: dict[str, Any], *args: Any, **kwargs: Any) -> str:
            redactor = _redactor.get()
            if redactor is not None:
                context = dict(context)
                if context.get("schema"):
                    context["schema"] = redactor.schema(context["schema"])
                if context.get("samples"):
                    context["samples"] = redactor.value(context["samples"])
            return build(context, *args, **kwargs)

        def redact_samples(rows: Any, **kwargs: Any) -> Any:
            redactor = _redactor.get()
            return redact(rows, **kwargs) if redactor is None else redactor.value(rows)

        def infer_schema(*args: Any, **kwargs: Any) -> dict[str, Any]:
            redactor = _redactor.get()
            schema = infer(*args, **kwargs)
            return schema if redactor is None else redactor.schema(schema)

        def of_masked_samples(extract: Any) -> Any:
            def call(*args: Any, **kwargs: Any) -> Any:
                redactor = _redactor.get()
                if redactor is not None:
                    args = tuple(redactor.value(arg) for arg in args)
                    kwargs = {key: redactor.value(arg) for key, arg in kwargs.items()}
                return extract(*args, **kwargs)

            return call

        # Keywords and coverage are words and dates from the sample rows.
        extractors = (
            "extract_keywords",
            "extract_geographic_coverage",
            "extract_temporal_coverage",
            "detect_languages",
        )
        metadata = _ModuleView(
            doc.metadata,
            **{name: of_masked_samples(getattr(doc.metadata, name)) for name in extractors},
        )
        for module, name, replacement in (
            (blocks, "render_block", render_block),
            (doc, "_build_documentation_prompt", build_prompt),
            (doc, "metadata", metadata),
            (suggest, "schema", _ModuleView(suggest.schema, infer=infer_schema)),
            (suggest, "redact_for_llm", redact_samples),
        ):
            setattr(module, name, replacement)
        _installed = True


@contextmanager
def redacted_prompts(redactor: PromptRedactor) -> Iterator[None]:
    """Give iterabledata's ``doc`` and ``suggest`` masked data while the context is open.

    Only the documentation blocks that ask the model get it. ``statistics`` is computed on
    this machine and reports the real values. Other threads are not affected.
    """
    _install()
    token = _redactor.set(redactor)
    try:
        yield
    finally:
        _redactor.reset(token)


def prompt_masking(
    filename: str, provider: str | None, *, detect: bool = False, asked: bool = False
) -> AbstractContextManager[None]:
    """Return the context in which a command or a tool talks to an AI provider.

    Args:
        filename: Input file.
        provider: Provider name; the prompt for a remote one is always masked.
        detect: Look for more personal data with metacrafter.
        asked: Mask for a local provider too, with metacrafter's help. The
            ``pii_mask_samples`` setting also turns masking on, by column names only.

    Raises:
        DependencyError: If metacrafter is needed and not installed.
        UndatumError: If it is needed and cannot scan the file.
    """
    from . import LOCAL_PROVIDERS, _as_bool, get_ai_config

    if (provider or "").lower() in LOCAL_PROVIDERS and not (
        asked or _as_bool(get_ai_config().get("pii_mask_samples"))
    ):
        return nullcontext()
    return redacted_prompts(PromptRedactor(find_pii_fields(filename) if detect or asked else ()))
