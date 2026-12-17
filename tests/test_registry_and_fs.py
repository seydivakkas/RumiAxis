from pathlib import Path

from rumiaxis.core.interfaces import RunContext
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.extensions.fs_core import FsCoreExtension


def _make_reg(tmp_path: Path) -> ToolRegistry:
    ctx = RunContext(run_id="t1", goal="test", workdir=tmp_path)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)
    return reg


def test_unknown_tool_and_missing_param(tmp_path: Path):
    reg = _make_reg(tmp_path)
    r1 = reg.call("nonexistent", {})
    assert not r1.ok and r1.error_type == "unknown_tool"

    r2 = reg.call("read_file", {})
    assert not r2.ok and r2.error_type == "schema_error"


def test_workspace_isolation_blocks_traversal(tmp_path: Path):
    reg = _make_reg(tmp_path)
    res = reg.call("read_file", {"path": "../../etc/passwd"})
    assert not res.ok
    assert res.error_type == "tool_runtime_error"
    assert "PermissionError" in res.error


def test_write_read_calc_and_subset(tmp_path: Path):
    reg = _make_reg(tmp_path)
    assert reg.call("calculator", {"expression": "12*(7+3)"}).output == "120"
    assert reg.call("write_file", {"path": "sub/notes.txt", "content": "120"}).ok
    assert reg.call("read_file", {"path": "sub/notes.txt"}).output == "120"

    ro = reg.subset({"read_file", "list_files"})
    assert set(ro.names()) == {"read_file", "list_files"}
    assert not ro.call("write_file", {"path": "a.txt", "content": "x"}).ok
