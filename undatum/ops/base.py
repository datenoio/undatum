"""Operation contract and registry.

An operation is a typed configuration (a frozen dataclass) plus

- ``apply(rows, cfg)`` — a streaming Python implementation from rows to rows, and
- optionally ``to_sql(source, columns, cfg)`` — the same transformation as one DuckDB query
  over a ``FROM`` expression, used when the input is DuckDB-readable.

CLI commands, the SDK and agent tools build a config and call :func:`undatum.ops.run`.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable, Iterator
from typing import Any, ClassVar, Generic, TypeVar

C = TypeVar("C")


class Streaming(enum.Enum):
    """How much of the input an operation keeps in memory."""

    ROW = "row"  # one record at a time
    WINDOW = "window"  # a bounded window (head, tail, sample)
    FULL = "full"  # needs every record; spills to disk


class Operation(Generic[C]):
    """Base class of every operation."""

    name: ClassVar[str]
    streaming: ClassVar[Streaming] = Streaming.ROW
    # The SQL form holds every record (a window or a sort), so DuckDB's memory grows with
    # the input up to its limit while apply() stays bounded: it runs on request, or when
    # sql_fits() says this input keeps it small.
    sql_holds_all_rows: ClassVar[bool] = False
    # Whether the fields in the configuration may be dotted paths into nested values.
    follows_paths: ClassVar[bool] = True

    def apply(self, rows: Iterable[Any], cfg: C) -> Iterator[Any]:
        """Transform ``rows`` (dicts) lazily."""
        raise NotImplementedError

    def to_sql(self, source: str, schema: dict[str, str], cfg: C) -> str | None:
        """Return a DuckDB query over ``source`` (a ``FROM`` expression), or ``None``.

        Return ``None`` whenever the SQL result could differ from :meth:`apply` (for
        example a type the Python implementation treats differently); the runner then
        streams through Python.

        Args:
            source: DuckDB table expression such as ``read_parquet('x.parquet')``.
            schema: Column name -> DuckDB type, in column order.
            cfg: Operation configuration.
        """
        return None

    def sql_fits(self, conn: Any, source: str, schema: dict[str, str], cfg: C) -> bool:
        """Whether the SQL form of an operation that holds every record stays small on ``source``.

        The ``auto`` engine asks before it runs such a form; ``False`` (the default) keeps the
        bounded Python form. Operations that do not override it never open a connection for
        the question.

        Args:
            conn: The DuckDB connection the query would run on.
            source: DuckDB table expression of the operation's input.
            schema: Column name -> DuckDB type, in column order.
            cfg: Operation configuration.
        """
        return False

    def fields_used(self, cfg: C) -> tuple[str, ...]:
        """Fields named in ``cfg`` that the input must have (see :func:`undatum.io.require_fields`)."""
        return ()

    def fields_added(self, cfg: C) -> tuple[str, ...] | None:
        """Fields the operation can add to those of its input.

        ``None`` when they do not follow from ``cfg``: the fields later steps name are then not
        checked against the input.
        """
        return ()

    def fields_removed(self, cfg: C) -> tuple[str, ...]:
        """Fields of the input that later steps cannot use any more, by their old name."""
        return ()

    def other_inputs(self, cfg: C) -> tuple[Iterable[Any], ...]:
        """Inputs besides the first one that must have :meth:`fields_used` as well."""
        return ()

    def columns(self, names: list[str], cfg: C) -> list[str] | None:
        """Columns the SQL form gives for the input columns ``names``, in its order.

        The Python engine writes them to CSV files, where the records alone do not tell the
        columns: an operation that drops, reorders or extends records. ``None`` (the default)
        takes the fields of the records written.
        """
        return None

    def rows_read(self, cfg: C) -> int | None:
        """How many of the first records the operation uses; ``None`` for all."""
        return None

    def missing_is_null(self, cfg: C) -> bool:
        """Whether a record that lacks a field gives what the same record with null gives.

        Apart from the lack itself, which formats with fixed columns (CSV, Parquet) do not
        keep either. The SQL form sees null in both.
        """
        return True


REGISTRY: dict[str, Operation[Any]] = {}

OpClass = TypeVar("OpClass", bound=type)


def register(cls: OpClass) -> OpClass:
    """Class decorator: add an operation to :data:`REGISTRY` under its ``name``."""
    REGISTRY[cls.name] = cls()  # type: ignore[attr-defined]
    return cls


def quote(name: str) -> str:
    """Quote a column name for DuckDB."""
    return '"' + name.replace('"', '""') + '"'


def literal(value: Any) -> str:
    """Render a Python value as a DuckDB literal."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"
