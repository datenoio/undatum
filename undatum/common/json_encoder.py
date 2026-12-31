"""Which encoder writes records as JSON: orjson, or Python's ``json`` where the input decides.

orjson's ``dumps()`` has memory errors that a crafted record can reach and no fixed release (see
``SECURITY.md``). The Python engine uses it when the caller chose that engine. When DuckDB
declines an input because of its values (mixed types, missing keys), a crafted file could make
that choice, so those runs happen in :func:`without_orjson`: output files and the temporary
files of ``sort``, ``dedup``, ``reverse`` and backward ``fill`` are written with ``json``.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_WITHOUT_ORJSON: ContextVar[bool] = ContextVar("undatum_without_orjson", default=False)


class DeclinedByDuckDB(Exception):
    """DuckDB would give other values than the Python reader; that engine takes over."""


@contextmanager
def without_orjson(active: bool = True) -> Iterator[None]:
    """Write JSON with Python's ``json`` module in this block when ``active``.

    The values are the same; doubles below 1e-4 are written as ``1e-05``, not ``0.00001``.
    """
    token = _WITHOUT_ORJSON.set(active or _WITHOUT_ORJSON.get())
    try:
        yield
    finally:
        _WITHOUT_ORJSON.reset(token)


def orjson_allowed() -> bool:
    """Whether the current block may write records with orjson."""
    return not _WITHOUT_ORJSON.get()


def dump_json(value: Any, default: Callable[[Any], Any] | None = None) -> bytes:
    """``value`` as compact JSON for a temporary file, read back with ``orjson.loads()``.

    Args:
        value: A record or a key.
        default: Converts values that JSON has no type for; ``TypeError`` without it.
    """
    if orjson_allowed():
        import orjson

        return orjson.dumps(value, default=default)

    def convert(other: Any) -> Any:
        if isinstance(other, (dt.datetime, dt.date, dt.time)):
            return other.isoformat()  # as orjson, which does not ask default for them
        if default is None:
            raise TypeError(f"Type is not JSON serializable: {type(other).__name__}")
        return default(other)

    try:
        text = json.dumps(value, default=convert, separators=(",", ":"), allow_nan=False)
    except ValueError:  # NaN and infinities are null, as in orjson
        text = json.dumps(_finite(value), default=convert, separators=(",", ":"))
    return text.encode("ascii")


def _finite(value: Any) -> Any:
    """``value`` with None for NaN and infinities."""
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item) for item in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value
