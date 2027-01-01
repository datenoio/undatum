"""
undatum: a command-line tool for data processing. Brings CSV simplicity to JSON lines and BSON

"""

import os

# undatum does not use orjson (see undatum/common/json_text.py), but iterabledata encodes with
# it when it is installed: by another package, or left over from an older undatum.
os.environ.setdefault("ITERABLEDATA_JSON_BACKEND", "stdlib")

__version__ = "2.1.0"
__author__ = "Ivan Begtin"
__licence__ = "MIT"

__all__ = ["Dataset", "QueryResult", "StatsResult"]


def __getattr__(name):
    # Lazy import so `import undatum` stays lightweight for CLI startup
    if name == "Dataset":
        from .sdk.dataset import Dataset

        return Dataset
    if name in {"StatsResult", "QueryResult"}:
        from .sdk.results import QueryResult, StatsResult

        return StatsResult if name == "StatsResult" else QueryResult
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
