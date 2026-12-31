"""Agent tool sandbox: paths stay inside the root, SQL is read-only."""

import os

import pytest

from undatum.tools import schemas
from undatum.tools.sandbox import configure_sandbox, is_path_argument, is_path_list_argument


@pytest.fixture
def sandbox(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "data.csv").write_text("a,b\n1,2\n3,4\n", encoding="utf8")
    outside = tmp_path / "secret.csv"
    outside.write_text("token\nsupersecret\n", encoding="utf8")
    configure_sandbox(root)
    yield root, outside
    configure_sandbox(allow_anywhere=True)


def test_path_traversal_is_rejected(sandbox):
    root, outside = sandbox
    result = schemas.call_tool("read_sample", {"path": "../secret.csv"})
    assert result["ok"] is False
    assert result["code"] == "path_outside_root"


def test_absolute_path_outside_is_rejected(sandbox):
    root, outside = sandbox
    result = schemas.call_tool("query_sql", {"path": str(outside), "query": "SELECT * FROM data"})
    assert result["code"] == "path_outside_root"


def test_symlink_escape_is_rejected(sandbox):
    root, outside = sandbox
    link = root / "link.csv"
    os.symlink(outside, link)
    result = schemas.call_tool("read_sample", {"path": "link.csv"})
    assert result["code"] == "path_outside_root"


def test_remote_uri_is_rejected(sandbox):
    result = schemas.call_tool("read_sample", {"path": "s3://bucket/data.csv"})
    assert result["code"] == "remote_uri_not_allowed"


def test_relative_path_inside_root_works(sandbox):
    result = schemas.call_tool("query_sql", {"path": "data.csv", "query": "SELECT * FROM data"})
    assert result["ok"] is True, result
    assert result["data"]["count"] == 2


@pytest.mark.parametrize(
    "query",
    [
        "COPY (SELECT 1) TO '/tmp/undatum_sandbox_test.csv'",
        "SELECT 1; SELECT 2",
        "ATTACH 'other.db'",
        "INSTALL httpfs",
    ],
)
def test_non_select_statements_are_rejected(sandbox, query):
    result = schemas.call_tool("query_sql", {"path": "data.csv", "query": query})
    assert result["ok"] is False
    assert result["code"] == "read_only_query_required"
    assert not os.path.exists("/tmp/undatum_sandbox_test.csv")


def test_select_cannot_read_outside_root(sandbox):
    root, outside = sandbox
    result = schemas.call_tool(
        "query_sql", {"path": "data.csv", "query": f"SELECT * FROM read_text('{outside}')"}
    )
    assert result["ok"] is False
    assert "supersecret" not in str(result)


def test_unrestricted_when_allowed_anywhere(tmp_path):
    configure_sandbox(allow_anywhere=True)
    source = tmp_path / "x.csv"
    source.write_text("a\n1\n", encoding="utf8")
    result = schemas.call_tool("query_sql", {"path": str(source), "query": "SELECT * FROM data"})
    assert result["ok"] is True


@pytest.mark.parametrize("tool,args", [("sort", {"by": ["a"]}), ("dedup", {"low_memory": True})])
def test_temp_dir_outside_root_is_rejected(sandbox, tool, args):
    root, outside = sandbox
    (root / "many.csv").write_text("a\n" + "".join(f"{i}\n" for i in range(50)))
    before = sorted(os.listdir(outside.parent))
    arguments = {"input_path": "many.csv", "temp_dir": str(outside.parent), **args}
    result = schemas.call_tool(tool, arguments)
    assert result["ok"] is False
    assert result["code"] == "path_outside_root"
    assert sorted(os.listdir(outside.parent)) == before


def test_temp_dir_inside_root_works(sandbox):
    root, _ = sandbox
    (root / "many.csv").write_text("a\n" + "".join(f"{i}\n" for i in range(50)))
    (root / "tmp").mkdir()
    result = schemas.call_tool(
        "sort", {"input_path": "many.csv", "by": ["a"], "memory_rows": 10, "temp_dir": "tmp"}
    )
    assert result["ok"], result
    assert os.listdir(root / "tmp") == []


def test_every_path_parameter_is_checked():
    """A new operation option that names a file or directory must go through the sandbox."""
    words = {"path", "paths", "file", "files", "dir", "dirs", "directory", "folder"}
    unchecked = [
        f"{tool['name']}.{name}"
        for tool in schemas.GENERATED_TOOL_DEFINITIONS
        for name, schema in tool["parameters"]["properties"].items()
        if words & set(name.split("_"))
        or schema.get("description", "").startswith(("Directory", "File", "Path", "Input file"))
        if not (is_path_argument(name) or is_path_list_argument(name))
    ]
    assert unchecked == []
