"""JSON text from Python values, with the standard library.

undatum does not use orjson: its ``dumps()`` can write past its buffer on records with nested
arrays or lists of strings and numbers, which come from the files undatum reads
(GHSA-x24x-6cph-g679 and GHSA-gxwc-9pfr-x84p, without a fixed release when it was removed).
The text is the one orjson wrote, except that floats below ``1e-4`` are written like
``repr()`` does (``1e-05`` and ``1.5e-07``, not ``0.00001`` and ``1.5e-7``) and that times keep
the leading zero of their microseconds (orjson wrote ``.010000`` as ``.10000``).
:mod:`undatum` keeps iterabledata off orjson.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import math
import uuid
from collections.abc import Callable
from enum import Enum
from typing import Any

_COMPACT = (",", ":")


def _known(value: Any) -> Any:
    """``value`` as a type the JSON encoder knows; the encoder calls this for other types."""
    if type(value) in (datetime.datetime, datetime.date, datetime.time):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    raise TypeError(f"Type is not JSON serializable: {type(value).__name__}")


def _known_or_text(value: Any) -> Any:
    try:
        return _known(value)
    except TypeError:
        return str(value)


def _finite(value: Any) -> Any:
    """Copy of ``value`` with NaN and infinities replaced by ``None``."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item) for item in value]
    return value


def _encoder(default: Callable[[Any], Any], indent: int | None = None) -> Callable[[Any], str]:
    def finite_default(value: Any) -> Any:
        return _finite(default(value))

    separators = None if indent else _COMPACT
    # allow_nan=False raises on NaN and infinities, which are not JSON: only values that hold
    # them are copied.
    strict = json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, separators=separators, indent=indent, default=default
    ).encode
    finite = json.JSONEncoder(
        ensure_ascii=False,
        allow_nan=False,
        separators=separators,
        indent=indent,
        default=finite_default,
    ).encode

    def encode(value: Any) -> str:
        try:
            return strict(value)
        except ValueError:
            return finite(_finite(value))

    return encode


_dumps = _encoder(_known)
_dumps_any = _encoder(_known_or_text)
_dumps_pretty = _encoder(_known, indent=2)


def dumps(value: Any, *, any_type: bool = False) -> str:
    """``value`` as compact JSON text.

    Dates and times are written in ISO format, NaN and infinities as ``null``, and UUIDs, enums
    and dataclasses as their text, value and fields.

    Args:
        value: Value to write.
        any_type: Write values of other types (``Decimal``, ``bytes``, ...) as ``str(value)``
            instead of raising.

    Raises:
        TypeError: A value has no JSON form, without ``any_type``.
    """
    return _dumps_any(value) if any_type else _dumps(value)


def dumps_pretty(value: Any) -> str:
    """``value`` as JSON text indented by two spaces (types as in :func:`dumps`)."""
    return _dumps_pretty(value)


def to_bytes(text: str) -> bytes:
    """UTF-8 bytes of ``text`` for temporary files, read back by :func:`loads`.

    Lone surrogates (``"\\ud800"`` in a JSON input) are kept instead of raising.
    """
    return text.encode("utf-8", "surrogatepass")


def loads(data: str | bytes) -> Any:
    """The value of a JSON document, from text or from :func:`to_bytes`."""
    if isinstance(data, bytes):
        data = data.decode("utf-8", "surrogatepass")
    return json.loads(data)
