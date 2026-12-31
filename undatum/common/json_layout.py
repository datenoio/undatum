"""What a ``.json`` file holds: an array of records, one object, or JSON Lines.

The readers disagree on two of the three. For an object (``{"total": 2, "items": [...]}``)
DuckDB gives one record, the Python reader the records of its longest list of objects (and
the object itself when it has no such list). JSON Lines in a ``.json`` file are read by
DuckDB only. undatum reads the list for an object, always with the Python reader, and the
lines for JSON Lines, with either engine.
"""

from __future__ import annotations

import bz2
import functools
import gzip
import json
import lzma
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, BinaryIO, Literal, cast

from .format_names import format_from_name

#: ``object`` (the whole file is one object), ``lines`` (one object per line) or ``other``
#: (an array, or anything else: each engine reads it as it did).
Layout = Literal["object", "lines", "other"]

_BLOCK_BYTES = 1 << 20
# In one JSON document a comma separates two objects, and a string holds no line break.
_NEXT_LINE = re.compile(rb"\}[ \t\r]*\n\s*\{")
_SAME_LINE = re.compile(rb"\}[ \t\r]*\{")


def json_layout(path: str) -> Layout:
    """The layout of a local JSON file, plain or compressed with gzip, zstd, bzip2 or xz.

    An array is recognized by its first byte and JSON Lines by the second record; a file with
    one object is read to its end. ``other`` for files that cannot be read: the reader
    reports the error.
    """
    try:
        stat = os.stat(path)
    except (OSError, ValueError):
        return "other"
    return _layout(path, stat.st_size, stat.st_mtime_ns)


@functools.lru_cache(maxsize=64)
def _layout(path: str, size: int, mtime_ns: int) -> Layout:
    try:
        with _open(path) as stream:
            return _scan(stream)
    except Exception:  # noqa: BLE001 - every codec has its own errors; the reader reports them
        return "other"


def _open(path: str) -> BinaryIO:
    """The decompressed bytes of ``path``; the codec comes from its first bytes."""
    with open(path, "rb") as raw:
        magic = raw.read(6)
    if magic.startswith(b"\x1f\x8b"):
        return cast(BinaryIO, gzip.open(path, "rb"))
    if magic.startswith(b"BZh"):
        return cast(BinaryIO, bz2.open(path, "rb"))
    if magic == b"\xfd7zXZ\x00":
        return cast(BinaryIO, lzma.open(path, "rb"))
    if magic.startswith(b"\x28\xb5\x2f\xfd"):
        import zstandard

        decompressor = zstandard.ZstdDecompressor()
        return cast(BinaryIO, decompressor.stream_reader(open(path, "rb"), read_across_frames=True))
    return open(path, "rb")


def _scan(stream: BinaryIO) -> Layout:
    block = stream.read(_BLOCK_BYTES).lstrip()
    if not block.startswith(b"{"):  # an array, or a byte order mark the Python reader rejects
        return "other"
    neighbour = _SAME_LINE.search(block)
    if neighbour and _is_json(block[: neighbour.start() + 1]):
        return "other"  # {"a":1}{"a":2}
    one_line = True  # no line break in the first object so far
    rest = b""  # a closing brace whose next character is in the next block
    while block:
        text = rest + block
        found = _NEXT_LINE.search(text)
        if found:
            one_line = one_line and b"\n" not in text[: found.start()]
            return "lines" if one_line else "other"  # else objects over several lines each
        brace = text.rfind(b"}")
        rest = text[brace:] if brace >= 0 and not text[brace + 1 :].strip() else b""
        one_line = one_line and b"\n" not in text[: len(text) - len(rest)]
        block = stream.read(_BLOCK_BYTES)
    return "object"


def _is_json(text: bytes) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _named_json(path: str) -> bool:
    named = format_from_name(path)
    return named is not None and named[0] == "json"


def json_lines_arguments(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """``kwargs`` of an ``open_iterable`` call that reads JSON Lines in a ``.json`` file as such.

    Other calls keep their arguments, also with ``tagname``, which names a key of an object.
    """
    path = args[0] if args else kwargs.get("filename")
    mode = kwargs.get("mode", args[1] if len(args) > 1 else "r")
    options = kwargs.get("iterableargs") or {}
    if not isinstance(path, str) or mode not in ("r", "rb") or options.get("tagname"):
        return kwargs
    fmt = options.get("format")
    if fmt is None and _named_json(path):
        from iterable.helpers.detect import detect_file_type

        found: Any = detect_file_type(path)  # knows .otlp.json, which is another format
        fmt = found["datatype"].id() if found.get("success") else None
    if fmt != "json" or json_layout(path) != "lines":
        return kwargs
    return {**kwargs, "iterableargs": {**options, "format": "jsonl"}}


def holds_json_object(path: str) -> bool:
    """Whether ``path`` is named as JSON and holds one object (see :data:`Layout`)."""
    return _named_json(path) and json_layout(path) == "object"


@contextmanager
def json_lines_copy(path: str) -> Iterator[str]:
    """A temporary JSON Lines file with the records the Python reader gives for ``path``.

    For queries that only DuckDB can run, on JSON files whose layout is ``object``.
    """
    from ..io import open_source
    from .writer import write_records

    options = {} if _named_json(path) else {"format_in": "json"}
    with tempfile.TemporaryDirectory(prefix="undatum-json-") as directory:
        copy = os.path.join(directory, "records.jsonl")
        write_records(copy, open_source(path, options), format_out="jsonl")
        yield copy


def create_json_table(conn: Any, name: str, path: str) -> None:
    """Create the DuckDB table ``name`` with the records of a file whose layout is ``object``."""
    from .json_columns import json_typed_expr

    table = name.replace('"', '""')
    with json_lines_copy(path) as copy:
        conn.execute(f'CREATE OR REPLACE TABLE "{table}" AS SELECT * FROM {json_typed_expr(copy)}')
