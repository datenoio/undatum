"""Iterable-backed statistics computations and display (mixin)."""

import logging
import time
from typing import Any

from ...common.chunked_io import chunked_reader
from ...common.command_utils import (
    get_iterable_options,
    iter_projected_rows,
    nested_keep_parents,
    nested_max_depth,
)
from ...common.field_types import (
    infer_json_types,
    infer_value_types,
    merge_kinds,
    parquet_types,
)
from ...common.parallel import parallel_process_chunks
from ...common.parallel_workers import (
    accumulate_stats,
    merge_stats_partials,
    new_field_stats,
    stats_accumulate_chunk,
)
from ...common.progress import progress
from ...common.s3_iterable import open_iterable_with_s3
from ...constants import DEFAULT_DICT_SHARE
from ...io import RowSource
from ...utils import get_option
from .engine import JSON_LIKE_FORMATS, TYPED_FORMATS, stats_type_names

logger = logging.getLogger(__name__)


class IterableStatsMixin:
    """Iterable statistics engine methods for StatProcessor."""

    def _stats_iterable(self, fromfile, options):
        """Compute statistics using iterable engine (row-by-row processing).

        This is the original implementation, now refactored into a separate method.
        """
        iterableargs = get_iterable_options(options)
        iterable_context = open_iterable_with_s3(fromfile, mode="r", iterableargs=iterableargs)
        iterable = iterable_context.__enter__()
        # The members of nested objects are listed after their parents in any case, so records
        # are only unfolded to leave the parents out.
        keep_parents = nested_keep_parents(options, True)
        flatten_nested = bool(get_option(options, "flatten_nested")) and not keep_parents
        records = iter_projected_rows(
            iterable,
            flatten_nested,
            keep_parents=keep_parents,
            max_depth=nested_max_depth(options),
        )
        format_id = RowSource(fromfile, options).format_id
        typed_values = format_id in TYPED_FORMATS or getattr(iterable, "typed_values", False)
        # The schema of a Parquet file also has the fields and types no value shows
        schema_types: dict[str, str] = {}
        schema = getattr(getattr(iterable, "reader", None), "schema_arrow", None)
        if format_id == "parquet" and schema is not None and not flatten_nested:
            schema_types = parquet_types(schema)
        dictshare = get_option(options, "dictshare")

        if dictshare and dictshare.isdigit():
            dictshare = int(dictshare)
        else:
            dictshare = DEFAULT_DICT_SHARE

        profile = {"version": 1.0}
        fielddata: dict[str, Any] = {}
        fieldtypes: dict[str, Any] = {}

        #    data = json.load(open(profile['filename']))
        count = 0

        # Get progress control option (default: show progress)
        show_progress = get_option(options, "progress") is not False
        if "no_progress" in options and options["no_progress"]:
            show_progress = False

        threads = get_option(options, "threads")
        use_parallel = bool(threads) and int(threads) > 1
        nodates = self.qd is None

        # process data items one by one
        logger.debug(f"Start processing {fromfile}")
        start_time = time.time()
        try:
            if use_parallel:
                batch_size = int(options.get("batch_size") or 5000)
                records = (
                    progress(records, desc="Analyzing statistics", unit="rows")
                    if show_progress
                    else records
                )

                def _payloads():
                    for chunk in chunked_reader(records, chunk_size=batch_size):
                        yield (list(chunk), nodates)

                partials = list(
                    parallel_process_chunks(
                        stats_accumulate_chunk,
                        _payloads(),
                        num_threads=int(threads),
                        use_processes=True,
                        preserve_order=False,
                    )
                )
                fielddata, fieldtypes, count = merge_stats_partials(partials)
            elif show_progress:
                iterable_wrapped = progress(records, desc="Analyzing statistics", unit="rows")
                with iterable_wrapped as pbar:
                    for item in pbar:
                        count += 1
                        if count % 1000 == 0:
                            logger.debug(f"Processing {count} records of {fromfile}")
                            elapsed = time.time() - start_time
                            if elapsed > 0:
                                pbar.set_postfix({"throughput": f"{count / elapsed:.0f} rows/s"})
                        accumulate_stats(item, fielddata, fieldtypes, self.types)
            else:
                for item in records:
                    count += 1
                    if count % 1000 == 0:
                        logger.debug(f"Processing {count} records of {fromfile}")
                    accumulate_stats(item, fielddata, fieldtypes, self.types)
        finally:
            iterable.close()
            iterable_context.__exit__(None, None, None)
        #        print count
        if schema_types:  # all fields in the order of the schema, as DuckDB lists them
            paths = list(dict.fromkeys([*schema_types, *fielddata]))
            fielddata = {k: fielddata.get(k) or new_field_stats(k) for k in paths}
            fieldtypes = {k: fieldtypes.get(k) or {"key": k, "types": {}} for k in paths}
        for v in fielddata.values():
            if v["total"]:
                v["share_uniq"] = (v["n_uniq"] * 100.0) / v["total"]
                v["avglen"] = v["totallen"] / v["total"]
        profile["count"] = count
        profile["num_fields"] = len(fielddata)

        # Determine field types first so we can use them when building dicts
        finfields = {}
        for fd in fieldtypes.values():  # Use dict.values() directly, no list() conversion
            fdt = list(
                fd["types"].keys()
            )  # Keep list() here as we need to check membership and modify
            if "empty" in fdt:
                del fd["types"]["empty"]
            types_keys = list(fd["types"].keys())  # Need list for len() and indexing
            if len(types_keys) != 1:
                ftype = "str"
            else:
                ftype = types_keys[0]
            finfields[fd["key"]] = ftype
        # Final types by the shared rules: typed inputs keep the types of their values, others
        # get them from each field's values and counts
        codes: set[str] = set()
        values = {k: v["uniq"] for k, v in fielddata.items()}
        kinds = {k: v["kinds"] for k, v in fielddata.items()}
        if typed_values:
            types = {k: schema_types.get(k) or merge_kinds(found) for k, found in kinds.items()}
        elif format_id in JSON_LIKE_FORMATS:
            types = infer_json_types(values, kinds)
        else:
            types = infer_value_types(values, codes=codes)
        finfields.update(stats_type_names(types, codes))

        profile["fieldtypes"] = finfields

        dictkeys = []
        dicts = {}
        #        print(profile)
        profile["fields"] = []
        for fd in fielddata.values():  # Use dict.values() directly, no list() conversion
            #            print(fd['key'])  # , fd['n_uniq'], fd['share_uniq'], fieldtypes[fd['key']]
            field = {"key": fd["key"], "is_uniq": 0 if fd["share_uniq"] < 100 else 1}
            profile["fields"].append(field)
            if fd["share_uniq"] < dictshare:
                dictkeys.append(fd["key"])
                # Use determined field type instead of defaulting to 'str'
                field_type = finfields.get(fd["key"], "str")
                dicts[fd["key"]] = {"items": fd["uniq"], "count": fd["n_uniq"], "type": field_type}
        #            for k, v in fd['uniq'].items():
        #                print fd['key'], k, v
        profile["dictkeys"] = dictkeys

        for k, v in fielddata.items():  # Use dict.items() directly, no list() conversion
            del v["uniq"], v["kinds"]
            fielddata[k] = v
        profile["debug"] = {"fieldtypes": fieldtypes.copy(), "fielddata": fielddata}

        # Display enhanced statistics table with profiling metrics
        if not get_option(options, "quiet"):
            self._display_enhanced_statistics_table(fielddata, finfields, dictkeys)
        return profile

    def _display_statistics_table(self, fielddata, finfields, dictkeys):
        """Display statistics table using Rich library.

        Args:
            fielddata: Dictionary of field statistics
            finfields: Dictionary mapping field paths to final types
            dictkeys: List of field paths that are dictionary keys
        """
        # Display enhanced statistics table with profiling metrics
        self._display_enhanced_statistics_table(fielddata, finfields, dictkeys)

    def _display_enhanced_statistics_table(self, fielddata, finfields, dictkeys):
        """Display enhanced statistics table with profiling metrics.

        Args:
            fielddata: Dictionary of field statistics
            finfields: Dictionary mapping field paths to final types
            dictkeys: List of field paths that are dictionary keys
        """
        from rich import print
        from rich.table import Table

        table = []
        for fd in fielddata.values():
            field = [
                fd["key"],
            ]
            field.append(finfields.get(fd["key"], "str"))

            # Type category (categorical/numerical)
            type_category = fd.get("type_category", "mixed")
            field.append(type_category)

            # Missing values
            missing_rate = fd.get("missing_rate", 0.0)
            missing_count = fd.get("missing_count", 0)
            field.append(f"{missing_count} ({missing_rate}%)")

            # Cardinality
            cardinality_pct = fd.get("cardinality_pct", fd.get("share_uniq", 0.0))
            field.append(f"{fd.get('n_uniq', 0)} ({cardinality_pct}%)")

            # Distribution stats (for numerical fields)
            if fd.get("is_numerical"):
                mean = fd.get("mean")
                median = fd.get("median")
                if mean is not None and median is not None:
                    field.append(f"μ={mean:.2f}, m={median:.2f}")
                else:
                    field.append("-")
            else:
                field.append("-")

            # Length stats
            field.append(fd.get("minlen", "-"))
            field.append(fd.get("maxlen", "-"))
            field.append(f"{fd.get('avglen', 0.0):.1f}")

            table.append(field)

        headers = (
            "Field",
            "Type",
            "Category",
            "Missing",
            "Cardinality",
            "Distribution",
            "MinLen",
            "MaxLen",
            "AvgLen",
        )
        reptable = Table(title="Dataset Profile")
        reptable.add_column(headers[0], justify="left", style="magenta")
        for key in headers[1:-1]:
            reptable.add_column(key, justify="left", style="cyan", no_wrap=True)
        reptable.add_column(headers[-1], justify="right", style="cyan")
        for row in table:
            reptable.add_row(*map(str, row))
        print(reptable)
