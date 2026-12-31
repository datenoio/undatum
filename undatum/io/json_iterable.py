"""The Python engine's readers for JSON files that iterabledata's own readers do not take.

Files that start with a byte order mark, and objects one after another that are not one per
line. :func:`~undatum.common.json_layout.open_json` chooses them. A separate module so that
the DuckDB path does not import iterabledata.
"""

from __future__ import annotations

import io
import json
import re
from typing import Any

from iterable.base import DEFAULT_BULK_NUMBER, BaseFileIterable
from iterable.codec_base import BaseCodec
from iterable.datatypes.json import JSONIterable
from iterable.datatypes.jsonl import JSONLinesIterable

from ..common.json_layout import open_decompressed

_BLOCK_CHARS = 1 << 20
_SPACE = re.compile(r"[ \t\r\n]*")
# Where the records go on after one that does not parse
_NEXT_LINE = re.compile(r"\n(?=\{)")
_NEXT_OBJECT = re.compile(r"\}[ \t]*(?=\{)")
# The start of a number or word (``-Infinity``) cut off by the end of a block is at most this long.
_CUT_OFF_CHARS = 16


class _UnmarkedText(BaseCodec):
    """The text of a local file, decompressed and without its byte order mark."""

    def open(self) -> None:
        self._fileobj = open_decompressed(str(self.filename))

    def close(self) -> None:
        if self._fileobj is not None:
            self._fileobj.close()
            self._fileobj = None

    def textIO(self, encoding: str = "utf8", newline: str | None = None) -> io.TextIOWrapper:
        return super().textIO("utf-8-sig", newline)


def open_marked_json(path: str, options: dict[str, Any]) -> JSONIterable:
    """iterabledata's JSON reader for a file with one document after a byte order mark."""
    return JSONIterable(codec=_UnmarkedText(path), options=dict(options))


class JSONObjectsIterable(JSONLinesIterable):
    """JSON values one after another, with any white space or none between them (read only).

    The output of ``jq .``, ``{"a": 1}{"a": 2}``, and JSON Lines after a byte order mark. Every
    value is a record, as in JSON Lines. The file is read in blocks.

    Args:
        path: Local file, plain or compressed with gzip, zstd, bzip2 or xz.
        options: Reader options (``on_error``, ``error_log``).
    """

    def __init__(self, path: str, options: dict[str, Any] | None = None):
        self._decode = json.JSONDecoder().raw_decode
        self._start_text()
        super().__init__(codec=_UnmarkedText(path), options=dict(options or {}))
        self.filename = path  # for error messages

    def _start_text(self) -> None:
        self._text = ""  # the part of the file that is not used yet, from self._at on
        self._at = 0
        self._lines = 0  # lines before self._text, and characters before it on its first line
        self._columns = 0

    def reset(self) -> None:
        super().reset()
        self.pos = 0
        self._start_text()

    @staticmethod
    def has_totals() -> bool:
        return False

    def totals(self) -> None:
        return None

    def _more(self) -> bool:
        """Read the next block and drop the used text; ``False`` at the end of the file."""
        used = self._at
        stream: Any = self.fobj
        block = stream.read(max(_BLOCK_CHARS, len(self._text) - used))
        if not block:
            return False
        self._lines, self._columns = self._position(used)
        self._text = self._text[used:] + block
        self._at = 0
        return True

    def _position(self, at: int) -> tuple[int, int]:
        """Lines before ``self._text[at]``, and characters before it on its line."""
        line_start = self._text.rfind("\n", 0, at) + 1
        columns = at - line_start + (0 if line_start else self._columns)
        return self._lines + self._text.count("\n", 0, at), columns

    def read(self, skip_empty: bool = True) -> Any:
        while True:
            self._at = _SPACE.match(self._text, self._at).end()  # type: ignore[union-attr]
            if self._at == len(self._text):
                if not self._more():
                    raise StopIteration
                continue
            try:
                value, end = self._decode(self._text, self._at)
            except json.JSONDecodeError as exc:
                cut_off = exc.msg.startswith("Unterminated string") or (
                    exc.pos >= len(self._text) - _CUT_OFF_CHARS
                )
                if not (cut_off and self._more()):
                    self._skip_broken(exc)
                continue
            if end > len(self._text) - _CUT_OFF_CHARS and not isinstance(value, (dict, list, str)):
                if self._more():
                    continue  # a number can go on in the next block: 1 of 1.5
            self._at = end
            self.pos += 1
            return value

    def read_bulk(self, num: int = DEFAULT_BULK_NUMBER) -> list[Any]:
        return BaseFileIterable.read_bulk(self, num)

    def _skip_broken(self, exc: json.JSONDecodeError) -> None:
        """Report a value that does not parse; go on after it unless errors stop the reader."""
        lines, columns = self._position(exc.pos)
        self._current_line_number = lines + 1
        line = self._text[self._text.rfind("\n", 0, exc.pos) + 1 :].split("\n", 1)[0]
        message = f"{exc.msg}: line {lines + 1} column {columns + 1}"
        self._report_parse_error(ValueError(message), line)
        # Broken text can hold what looks like the next record, so take the first candidate.
        broken_at = exc.pos
        while True:
            found = [
                match.end()
                for match in (
                    _NEXT_LINE.search(self._text, self._at),
                    _NEXT_OBJECT.search(self._text, broken_at),
                )
                if match
            ]
            if found:
                self._at = min(found)
                return
            # Keep the last characters: a line break or a brace can end the block.
            self._at = broken_at = max(self._at, len(self._text) - 1)
            if not self._more():
                self._at = len(self._text)
                return
            broken_at = 0
