"""Formats recognised from a file name or header, without importing iterabledata (about 1 s)."""

from __future__ import annotations

import os

# Extension -> format id, for the formats undatum reads and writes most.
FAST_FORMATS = {
    "csv": "csv",
    "tsv": "tsv",
    "json": "json",
    "jsonl": "jsonl",
    "ndjson": "jsonl",
    "parquet": "parquet",
    "orc": "orc",
    "arrow": "arrow",
    "feather": "arrow",
}
FAST_CODECS = {
    "gz": "gz",
    "zst": "zst",
    "zstd": "zst",
    "bz2": "bz2",
    "xz": "xz",
    "lz4": "lz4",
    "zip": "zip",
}
# Every format in FAST_FORMATS can be written by iterabledata.
FAST_WRITABLE = frozenset(FAST_FORMATS.values())


def format_from_name(path: str) -> tuple[str, str | None] | None:
    """``(format, codec)`` from a file name such as ``data.csv.gz``, or ``None``."""
    parts = os.path.basename(path).lower().split(".")
    if len(parts) < 2:
        return None
    codec = FAST_CODECS.get(parts[-1])
    ext = parts[-2] if codec and len(parts) >= 3 else parts[-1]
    fmt = FAST_FORMATS.get(ext)
    if fmt is None:
        return None
    return fmt, codec


def is_duckdb_header(head: bytes) -> bool:
    """Whether ``head`` (at least 20 bytes) is the start of a DuckDB database file.

    A DuckDB file starts with an 8-byte checksum, which can equal the marker of any
    compression format, so check this before looking for those markers. ``DUCK`` and the
    storage version, a small 64-bit number, follow. Compressed files can hold ``DUCK`` at
    the same place, but not the zero bytes of the version, except in data a user can choose
    (a zstd skippable frame) or by a rare coincidence (a 7z header checksum).
    """
    return len(head) >= 20 and head[8:12] == b"DUCK" and head[14:20] == bytes(6)
