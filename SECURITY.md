# Security policy

## Supported versions

Security fixes are released for the latest minor version only.

| Version | Supported |
|---------|-----------|
| 2.1.x   | Yes       |
| < 2.1   | No        |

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

### orjson in undatum 2.0.1 and older

undatum 2.0.1 and older install orjson and pass it records from input files. No orjson release
fixes its advisories ([Trail of Bits write-up](https://blog.trailofbits.com/2026/12/10/unpatched-critical-vulnerabilities-in-orjson)),
so undatum 2.1.0 and newer use Python's `json` module instead. Upgrade to the latest 2.1 release.

| Advisory | Problem | undatum 2.0.1 and older |
|----------|---------|---------|
| [GHSA-x24x-6cph-g679](https://github.com/advisories/GHSA-x24x-6cph-g679) (critical) | `dumps()` writes past its buffer when it closes nested arrays | **Exposed**: records with nested arrays reach it |
| [GHSA-gxwc-9pfr-x84p](https://github.com/advisories/GHSA-gxwc-9pfr-x84p) (high) | `dumps()` writes past its buffer for a list of strings followed by numbers | **Exposed**: records with such lists reach it |
| [GHSA-8w9h-qcf8-jg86](https://github.com/advisories/GHSA-8w9h-qcf8-jg86) (high) | `loads()` can return the wrong object key after a hash collision | Exposed: a crafted file can put values under the wrong field |
| [GHSA-xx49-6mph-j9xm](https://github.com/advisories/GHSA-xx49-6mph-j9xm) (medium) | `loads()` reads a released `memoryview` | Not affected: undatum passes only `bytes` and `str` |

With these versions a crafted JSON, Parquet or other nested input could crash undatum, put data
from its memory into the output or, at worst, run code. Process such files from sources you do
not trust in a container or another sandbox; flat records (CSV) do not reach the two `dumps()`
problems.

`pip install -U undatum` leaves an installed orjson in place. undatum does not use it: it sets
`ITERABLEDATA_JSON_BACKEND=stdlib`, unless you set that variable yourself, so that iterabledata
does not either. `pip uninstall orjson` removes it if no other package needs it. With the
`langchain` extra, langsmith older than 0.16.11 still requires it: run
`pip install -U langsmith` first.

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
