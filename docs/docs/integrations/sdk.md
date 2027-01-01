---
title: "Python SDK"
description: "Fluent Dataset API for read, transform, and write"
---
# Python SDK

Undatum provides a Python SDK for programmatic data processing with a fluent API that mirrors CLI commands.

Every method with its parameters is listed in the [SDK reference](/integrations/sdk-reference), generated from the docstrings.

### How a Dataset runs

A `Dataset` is a **lazy plan**: `read()` and every transform method return a new `Dataset`
with one more step and read nothing. The plan runs when you ask for results — iterating,
`write()`, `count()`, `head()`, `stats()`, `collect()` or a DataFrame export — and records
stream from step to step as Python objects:

- no intermediate files are written between steps, and a plan can run as many times as you
  iterate it;
- values keep their Python types between steps (`datetime.date`, `Decimal`, nested dicts and
  lists); only the final writer converts them;
- `write()`, `count()`, `head()`, `uniq()`, `frequency()`, `schema()`, `to_arrow()` and the
  DataFrame exports run the whole plan as one DuckDB query when DuckDB reads the source (CSV,
  TSV, JSON, JSON Lines, Parquet; ORC and Arrow/Feather through pyarrow) and every step has a
  SQL form (`rename`, `fill`, `replace`, `filter`, `select`, `limit`, `slice`); otherwise
  records stream through Python. `Dataset.read(path, engine="python")` turns DuckDB off;
- the results are those of the Python engine. CSV fields stay text, with `''` for empty
  fields. DuckDB would type JSON values (dates in strings, integers and floats in one column),
  so on JSON only `count()` and `write()` use it; on Parquet, ORC and Arrow files columns
  whose values DuckDB returns otherwise (nanosecond or zoned timestamps, maps, durations) keep
  the Python reader too;
- invalid arguments (an unknown `keep=`, a bad regular expression) fail when the step is added;
  data errors surface when the plan runs.

```python
plan = Dataset.read("big.csv").rename({"a": "x"}).fill("x", value="0").dedup()
print(plan.explain())          # the steps, nothing read yet
plan.write("clean.parquet")    # reads big.csv once, streaming
rows = Dataset.from_records([{"a": 1}, {"a": 2}]).enum("row").collect()
```

Operations that need the whole input (`sort`, `reverse`, `dedup` with many keys,
`fill(strategy="backward")`) spill to temporary files inside the step and clean them up.

### Quick Start

```python
from undatum import Dataset

# Read data
ds = Dataset.read("data.jsonl")
ds = Dataset.read("workbook.xlsx", table="Sheet2")
ds = Dataset.read("nested.jsonl", flatten_nested=True)

# Chain transformations
ds = ds.fill("age", value=0).dedup(keys=["user_id"]).sort("name")

# Compute statistics (unfold nested dict fields onto dotted paths)
stats = ds.stats()
stats = Dataset.read("nested.jsonl").stats(flatten_nested=True)

# Write output
ds.write("output.parquet")

# Bulk-convert a directory or glob (same as convert --recursive)
Dataset.convert_many("./raw", "./out", to_ext="jsonl")
Dataset.convert_many(
    "./raw",
    "./out",
    to_ext="jsonl",
    filename_pattern="{stem}.converted.jsonl",
)
```

### Transform Methods

```python
# Fill missing values
ds = ds.fill("age", value=0)
ds = ds.fill(["name", "email"], value="N/A")
ds = ds.fill("status", strategy="forward")

# Rename fields
ds = ds.rename(mapping={"id": "user_id"})
ds = ds.rename(pattern="^old_", replacement="new_")

# Explode a delimited field into rows
ds = ds.explode("tags", separator=",")

# Add row numbers or UUIDs
ds = ds.enum(field="row_id", enum_type="number", start=1)

# Reverse row order
ds = ds.reverse()

# Remove duplicates
ds = ds.dedup()  # By all fields
ds = ds.dedup(keys=["user_id", "email"])
ds = ds.dedup(keys=["id"], keep="last")

# Sort data
ds = ds.sort("name")
ds = ds.sort(["date", "price"], desc=True)
ds = ds.sort("age", numeric=True)

# Filter rows
ds = ds.filter(pattern="error|warning")
ds = ds.filter(pattern="active", fields=["status"])
ds = ds.filter(query="`price` > 100")

# Select fields
ds = ds.select(["name", "email"])
ds = ds.select("user_id", filter_expr="`status` == 'active'")

# Join datasets
ds1 = Dataset.read("users.jsonl")
ds2 = Dataset.read("orders.jsonl")
ds = ds1.join(ds2, keys=["user_id"], join_type="left")

# Sample data
ds = ds.sample(n=1000)
ds = ds.sample(percent=10.0)

# Mask sensitive fields
ds = ds.mask(["email", "phone"], method="redact")
ds = ds.mask("user_id", method="hash", salt="my-salt")

# Replace text, drop excluded keys, append other files
ds = ds.replace("phone", "-", "", global_replace=True)
ds = ds.exclude("blocklist.csv", on="email")
ds = ds.concat("more.csv", Dataset.read("even_more.jsonl"))

# Windows and reshaping
ds = ds.limit(100).slice(10, 20)
ds = ds.fixlengths().transpose()
```

A step that names a field the source does not have raises `ValidationError` when the plan runs,
before any record is returned or written. Steps after `join`, `concat` or a rename by pattern are
not checked, and neither are records from a generator, which can be read only once: pass a list to
`from_records()` to have them checked. [Field names](/commands/shared-options#field-names) says
what counts as a field.

### Query and quality methods

```python
ds = Dataset.read("data.csv")
ds.uniq("country")                 # distinct values, first-seen order
ds.frequency(["country", "city"])  # [{"country": ..., "city": ..., "count": n}, ...]
ds.schema()                        # inferred schema of the first 1000 records
report = ds.validate("rules.yml")  # {"records": n, "valid": n, "violations": [...]}
```

### Analysis Methods

```python
# Compute statistics
stats = ds.stats(checkdates=True, engine="duckdb")

# Count rows
n = ds.count()

# Get first/last rows
rows = ds.head(20)
rows = ds.tail(20)

# Generate a Frictionless Data Package descriptor
result = ds.package(output="datapackage.json")
result = ds.package(output="datapackage.json", package_dir="out/package", autodoc=True)
```

### DataFrame and Typed-Row Interop

Datasets can be handed off to Arrow and DataFrame libraries or iterated as typed objects.
`to_arrow()`, `to_pandas()` and `to_polars()` build their frames from Arrow: DuckDB reads a
plan it runs straight into Arrow, and other plans convert their records in batches of
10,000. A field whose values Arrow cannot hold in one column (numbers and text) makes
`to_arrow()` raise; `to_pandas()` and `to_polars()` build those batches from the records.
In pandas, list values are NumPy arrays, as in `pandas.read_parquet()`.

`Dataset.from_frame()` and `to_frame()` work with any DataFrame library
[Narwhals](https://narwhals-dev.github.io/narwhals/) supports (pandas, Polars, PyArrow, Modin,
cuDF, DuckDB relations, Ibis and others; Narwhals is installed with undatum). A frame is read
through Arrow, and lazy frames (a Polars `LazyFrame`, a DuckDB relation) are collected first.
Plans on a frame run in DuckDB like plans on a file, with the same results as the Python
engine. `to_frame(backend)` builds a frame of an eager library; the library itself is not
installed with undatum.

```python
# Arrow and DataFrame conversion (pyarrow is bundled; pandas, Polars and Dask via extras)
table = Dataset.read("data.csv").select(["id", "name"]).to_arrow()   # pyarrow.Table
df = Dataset.read("data.jsonl").to_pandas()
pdf = Dataset.read("data.parquet").to_polars()   # pip install "undatum[polars]"
ddf = Dataset.read("big.jsonl").to_dask()        # pip install "undatum[dask]"

# Chunks for large files: Arrow tables or frames of 100,000 rows
for chunk in Dataset.read("big.csv").to_pandas(chunksize=100_000):
    ...
for table in Dataset.read("big.parquet").to_arrow(chunksize=100_000):
    ...

# Frames of any library in and out
import polars as pl

frame = pl.read_parquet("sales.parquet")
top = Dataset.from_frame(frame).frequency("region")
cleaned = Dataset.from_frame(frame).filter(query="amount > 0").to_frame("polars")
for chunk in Dataset.read("big.csv").to_frame("pyarrow", chunksize=100_000):
    ...

# Typed iteration
from dataclasses import dataclass

@dataclass
class Person:
    name: str
    age: int

for person in Dataset.read("people.csv").as_dataclasses(Person):
    print(person.name)

from pydantic import BaseModel

class PersonModel(BaseModel):
    name: str
    age: int

for person in Dataset.read("people.csv").as_pydantic(PersonModel):
    print(person.age)
```

### Cloud Storage

```python
# AWS S3
ds = Dataset.read("s3://bucket/data.jsonl")
ds.write("s3://bucket/output.parquet")

# Google Cloud Storage
ds = Dataset.read("gs://bucket/data.csv")
ds.write("gs://bucket/output.parquet")

# Azure Blob Storage
ds = Dataset.read("az://container/data.jsonl")
ds.write("az://container/output.parquet")

# Chain transforms on cloud input
ds = Dataset.read("s3://bucket/input.csv")
ds = ds.fill("age", value=0).dedup(keys=["id"])
ds.write("gs://bucket/output.jsonl")
```

Install `pip install "undatum[cloud]"` (or `undatum[s3]` for S3 only). See [Cloud Storage Support](/integrations/cloud) for credential setup.

### Method Chaining

All transform methods return new Dataset instances, enabling fluent pipelines:

```python
ds = (Dataset.read("data.jsonl")
      .fill("age", value=0)
      .dedup(keys=["user_id"])
      .sort("date", desc=True)
      .filter(query="`status` == 'active'")
      .select(["name", "email", "age"])
      .sample(n=1000))
ds.write("output.parquet")
```
