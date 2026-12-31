"""What a JSON file holds: an array of records, one object, JSON Lines, or a row of objects.

DuckDB and iterabledata's readers agree on arrays only. For an object
(``{"total": 2, "items": [...]}``) DuckDB gives one record, the Python reader the records of
its longest list of objects (and the object itself when it has no such list). JSON Lines in a
``.json`` file, and objects that are not one per line (the output of ``jq .``,
``{"a": 1}{"a": 2}``), are read by DuckDB only. A UTF-8 byte order mark stops iterabledata,
and DuckDB takes an array after one for a single value.

undatum reads the list for an object in a ``.json`` file, always with the Python reader, and
every object of the other two, with either engine: :func:`open_json` chooses the Python reader
and :func:`needs_python_reader` tells which files to keep from DuckDB.
"""

from __future__ import annotations

import bz2
import codecs
import functools
import gzip
import lzma
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, BinaryIO, Literal, NamedTuple, cast

from .format_names import format_from_name

#: ``object`` (the whole file is one object), ``lines`` (one object per line), ``objects``
#: (objects one after another in any other way) or ``other`` (an array, or anything else).
#: Only the first two objects are looked at. DuckDB does not read by line after a byte order
#: mark or an empty first line, so such JSON Lines are ``objects``.
Layout = Literal["object", "lines", "objects", "other"]


class _Content(NamedTuple):
    layout: Layout
    marked: bool = False  # starts with a UTF-8 byte order mark
    one_line: bool = True  # the first object holds no line break


_BLOCK_BYTES = 1 << 20
# In one JSON document a comma separates two objects, and a string holds no line break: this
# is the end of the first object, unless there is no line break and it is part of a string.
_NEXT_OBJECT = re.compile(rb"\}\s*\{")
# Everything up to a brace that ends an object before the next one, or that ends the text.
_FIRST_OBJECT = re.compile(
    rb'(?:[^"}]++|"[^"\\]*+(?:\\.[^"\\]*+)*+"|\}(?!\s*+(?:\{|\Z)))*+', re.DOTALL
)


def json_layout(path: str) -> Layout:
    """The layout of a local JSON file, plain or compressed with gzip, zstd, bzip2 or xz.

    An array is recognized by its first byte and several objects by the second one; a file with
    one object is read to its end. ``other`` for files that cannot be read: the reader
    reports the error.
    """
    return _content(path).layout


def _content(path: str) -> _Content:
    try:
        stat = os.stat(path)
    except (OSError, ValueError):
        return _Content("other")
    return _cached_content(path, stat.st_size, stat.st_mtime_ns)


@functools.lru_cache(maxsize=64)
def _cached_content(path: str, size: int, mtime_ns: int) -> _Content:
    try:
        return _scan(path)
    except Exception:  # noqa: BLE001 - every codec has its own errors; the reader reports them
        return _Content("other")


def open_decompressed(path: str) -> BinaryIO:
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


def _scan(path: str) -> _Content:
    with open_decompressed(path) as stream:
        head = stream.read(_BLOCK_BYTES)
        marked = head.startswith(codecs.BOM_UTF8)
        head = head.removeprefix(codecs.BOM_UTF8)
        block = head.lstrip()
        if not block.startswith(b"{"):
            return _Content("other", marked)
        by_line = not marked and b"\n" not in head[: len(head) - len(block)]
        one_line = True  # no line break in the first object so far
        rest = b""  # a closing brace whose next character is in the next block
        while block:
            text = rest + block
            found = _NEXT_OBJECT.search(text)
            if found and b"\n" not in found[0]:
                return _scan_strings(path, marked, by_line)
            if found:
                one_line = one_line and b"\n" not in text[: found.start()]
                return _Content("lines" if by_line and one_line else "objects", marked, one_line)
            brace = text.rfind(b"}")
            rest = text[brace:] if brace >= 0 and not text[brace + 1 :].strip() else b""
            one_line = one_line and b"\n" not in text[: len(text) - len(rest)]
            block = stream.read(_BLOCK_BYTES)
    return _Content("object", marked, one_line)


def _scan_strings(path: str, marked: bool, by_line: bool) -> _Content:
    """:func:`_scan` for a file with ``} {`` on one line, which may be part of a string.

    Slower, since it tells strings from the rest, and therefore only for such files.
    """
    one_line = True
    with open_decompressed(path) as stream:
        text = stream.read(_BLOCK_BYTES).removeprefix(codecs.BOM_UTF8).lstrip()
        while True:
            end = cast(re.Match[bytes], _FIRST_OBJECT.match(text)).end()
            one_line = one_line and b"\n" not in text[:end]
            text = text[end:]
            found = _NEXT_OBJECT.match(text)
            if found:
                lines = by_line and one_line and b"\n" in found[0]
                return _Content("lines" if lines else "objects", marked, one_line)
            # A string or the space after a brace goes on in the next block
            block = stream.read(max(_BLOCK_BYTES, len(text)))
            if not block:
                return _Content("object", marked, one_line)
            text += block


def _named_json(path: str) -> bool:
    named = format_from_name(path)
    return named is not None and named[0] == "json"


def open_json(opener: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """``opener(*args, **kwargs)`` with a reader that fits the layout of a local JSON file.

    Files of other formats, writes and URIs go to ``opener`` as they are. ``tagname`` names a
    key of an object, so with it a ``.json`` file is one document.

    Args:
        opener: iterabledata's ``open_iterable``.
        args: Its positional arguments.
        kwargs: Its keyword arguments.
    """
    path = args[0] if args else kwargs.get("filename")
    mode = kwargs.get("mode", args[1] if len(args) > 1 else "r")
    options = kwargs.get("iterableargs") or {}
    if not isinstance(path, str) or mode not in ("r", "rb"):
        return opener(*args, **kwargs)
    named = format_from_name(path)
    fmt = options.get("format") or (named[0] if named else None)
    if fmt not in ("json", "jsonl", "ndjson"):
        return opener(*args, **kwargs)
    layout, marked, one_line = _content(path)
    if fmt == "json" and options.get("tagname"):
        layout = "other"
    several = layout == "objects" or (fmt != "json" and (marked or not one_line))
    if not (several or marked or (fmt == "json" and layout == "lines")):
        return opener(*args, **kwargs)
    if fmt == "json" and not options.get("format"):
        from iterable.helpers.detect import detect_file_type

        found: Any = detect_file_type(path)  # knows .otlp.json, which is another format
        if not found.get("success") or found["datatype"].id() != "json":
            return opener(*args, **kwargs)
    if several or marked:
        from ..io.json_iterable import JSONObjectsIterable, open_marked_json

        return JSONObjectsIterable(path, options) if several else open_marked_json(path, options)
    return opener(*args, **{**kwargs, "iterableargs": {**options, "format": "jsonl"}})


def needs_python_reader(path: str) -> bool:
    """Whether DuckDB takes a JSON file for one record where the Python reader finds several.

    That is so for a file with one object, and for an array after a byte order mark.
    """
    content = _content(path)
    return content.layout == "object" or (content.marked and content.layout == "other")


def holds_json_object(path: str) -> bool:
    """Whether ``path`` is named as JSON and only the Python reader finds its records."""
    return _named_json(path) and needs_python_reader(path)


def holds_indented_object(path: str) -> bool:
    """Whether the whole file is one JSON object over several lines."""
    content = _content(path)
    return content.layout == "object" and not content.one_line


@contextmanager
def json_lines_copy(path: str) -> Iterator[str]:
    """A temporary JSON Lines file with the records the Python reader gives for ``path``.

    For queries that only DuckDB can run, on files for which :func:`needs_python_reader`.
    """
    from ..io import open_source
    from .writer import write_records

    options = {} if _named_json(path) else {"format_in": "json"}
    with tempfile.TemporaryDirectory(prefix="undatum-json-") as directory:
        copy = os.path.join(directory, "records.jsonl")
        write_records(copy, open_source(path, options), format_out="jsonl")
        yield copy


def create_json_table(conn: Any, name: str, path: str) -> None:
    """Create the DuckDB table ``name`` with the records the Python reader gives for ``path``."""
    from .json_columns import json_typed_expr

    table = name.replace('"', '""')
    with json_lines_copy(path) as copy:
        conn.execute(f'CREATE OR REPLACE TABLE "{table}" AS SELECT * FROM {json_typed_expr(copy)}')
