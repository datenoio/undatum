# Security policy

## Supported versions

Security fixes are released for the latest minor version only.

| Version | Supported |
|---------|-----------|
| 1.7.x   | Yes       |
| < 1.7   | No        |

## Reporting a vulnerability

Please do not open a public issue for a security problem.

Email **ivan@begtin.tech** with:

- the undatum version (`undatum --version`) and how it was installed (pip, pipx, uv,
  release binary);
- the command, Data API route or MCP tool involved;
- a minimal input file or request that reproduces the problem, and what an attacker gains.

You will get an acknowledgement within 5 working days. Confirmed issues are fixed in a
patch release and credited in the changelog unless you prefer otherwise. Please give us
90 days, or until a fix is released, before publishing details.

## Scope

Areas where a vulnerability is most likely and most welcome:

- the read-only Data API (`undatum api serve`): authentication, query sandboxing, resource
  limits;
- the MCP server and LangChain tools (`undatum mcp serve`): path sandboxing (`--root`),
  read-only SQL;
- validation rule files and pipeline YAML, which may come from other people;
- archive handling (ZIP, 7z, tar) and file paths taken from data.

Problems in dependencies should be reported to the dependency; tell us too if undatum's
use of it makes the impact worse.

## Known advisories in dependencies

Advisories that a version update alone does not resolve, reviewed on 2026-12-31.

### orjson: no fixed release

Every orjson release undatum accepts is affected and 3.13.0 is the newest one. Upstream has
not announced a fix ([Trail of Bits write-up](https://blog.trailofbits.com/2026/12/10/unpatched-critical-vulnerabilities-in-orjson)).

| Advisory | Problem | undatum |
|----------|---------|---------|
| [GHSA-x24x-6cph-g679](https://github.com/advisories/GHSA-x24x-6cph-g679) (critical) | `dumps()` writes past its buffer when it closes nested arrays | **Exposed**: records with nested arrays reach it |
| [GHSA-gxwc-9pfr-x84p](https://github.com/advisories/GHSA-gxwc-9pfr-x84p) (high) | `dumps()` writes past its buffer for a list of strings followed by numbers | **Exposed**: records with such lists reach it |
| [GHSA-8w9h-qcf8-jg86](https://github.com/advisories/GHSA-8w9h-qcf8-jg86) (high) | `loads()` can return the wrong object key after a hash collision | Exposed: a crafted file can put values under the wrong field; undatum makes no access decisions from field names |
| [GHSA-xx49-6mph-j9xm](https://github.com/advisories/GHSA-xx49-6mph-j9xm) (medium) | `loads()` reads a released `memoryview` | Not affected: undatum passes only `bytes` and `str` |

`dumps()` receives records read from input files or databases in:

- JSON and JSON Lines files written by the Python engine: iterabledata encodes with orjson
  when it is installed, and undatum installs it. DuckDB writes the file itself when it runs
  the command (`undatum convert data.csv out.jsonl`), without orjson. When `convert` starts in
  DuckDB but the values need the Python engine, it writes them with Python's `json` module, so
  a crafted input cannot choose orjson that way. The same holds for the row commands
  (`rename`, `select`, `head`, `sort`, `sample`, `dedup`, ...) and `Dataset.write()` when the
  records of a JSON input lack keys or mix value types in one field. orjson is still used with
  `--engine python`, for inputs or options DuckDB does not handle, by `uniq` and `frequency`,
  and when a row command fetches its records from DuckDB: for `.json` output, and for values
  that DuckDB writes as other text (control characters such as `ESC`, doubles below 1e-4 or
  from 1e16 on);
- JSON Lines output of `sql`, `db query` and `apply`;
- keys and records that `dedup`, `sort`, `reverse` and `fill --strategy backward` hold or
  write to temporary files in the Python engine, except for JSON inputs that DuckDB leaves to
  it because of missing keys or mixed types.

A crafted input file could therefore crash undatum, put data from its memory into the output
or, at worst, run code. Until orjson is fixed or replaced:

- process JSON, Parquet and other nested data from sources you do not trust in a container or
  another sandbox. Flat records (CSV) have no arrays and do not reach the two `dumps()` problems;
- `ITERABLEDATA_JSON_BACKEND=stdlib` makes iterabledata write JSON with Python's `json` module.
  It covers the first item of the list above, not the other two.

Downgrading is not a fix: releases before 3.10.6 lack the two `dumps()` problems, but they
have the `loads()` ones and
[GHSA-hx9q-6w63-j58v](https://github.com/advisories/GHSA-hx9q-6w63-j58v) (high, unlimited
recursion on nested documents).

### pyarrow with the lakehouse extra

[GHSA-9v8h-qqgm-4m35](https://github.com/advisories/GHSA-9v8h-qqgm-4m35) (critical, Brotli
decoder, reachable from Parquet and Arrow files) is fixed in pyarrow 26.0.1. `uv.lock` and the
release binaries have a fixed version, and `pip install undatum` gets one in a new environment;
in an existing environment run `pip install -U "pyarrow>=26.0.1"`.

`undatum[lakehouse]` and `undatum[all]` still install pyarrow 24 with pip: they include
pyducklake, whose newest release for DuckDB 2 requires pyarrow below 25. If you do not use
DuckLake, uninstall pyducklake and upgrade pyarrow.

### soupsieve on Python 3.11.0 to 3.11.4

[GHSA-mmhr-3c5m-f64f](https://github.com/advisories/GHSA-mmhr-3c5m-f64f) and
[GHSA-6655-6qjp-jx7x](https://github.com/advisories/GHSA-6655-6qjp-jx7x) (high, denial of
service) are fixed in releases that need Python 3.11.5. `uv.lock` has 4.1 for Python 3.11.5
and newer and 2.10 for older ones. soupsieve is installed only by the `extract` extra (through
textract and Beautiful Soup), which does not use CSS selectors, so undatum does not reach the
affected code.
