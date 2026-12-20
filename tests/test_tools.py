import subprocess

import pytest

from tests.conftest import SCENARIOS, make_remote
from vigil.tools.base import ToolRegistry
from vigil.tools.code import Workspace, WorkspaceError, read_only_code_tools, write_code_tools
from vigil.tools.telemetry import FixtureTelemetry, telemetry_tools


@pytest.fixture
def ws(tmp_path, catalog):
    (tmp_path / "remote").mkdir()
    remote = make_remote(tmp_path, "rating-no-reviews")
    service = catalog.get("shop-service")
    return Workspace.clone(f"file://{remote}", tmp_path / "ws", "main", service, "t", "t@example.com")


def registry(*tool_lists):
    r = ToolRegistry()
    for tools in tool_lists:
        r.extend(tools)
    return r


def test_paths_are_sandboxed(ws):
    with pytest.raises(WorkspaceError):
        ws.resolve("../../etc/passwd")
    with pytest.raises(WorkspaceError):
        ws.resolve(".git/config")
    # service-relative paths (as printed in tracebacks) resolve into the service folder
    assert ws.resolve("app/catalog.py") == ws.root / "demo/shop-service/app/catalog.py"
    # new files default to the service folder
    assert ws.resolve("tests/test_new.py") == ws.root / "demo/shop-service/tests/test_new.py"


def test_code_tools_read_search_log(ws):
    r = registry(read_only_code_tools(ws))
    assert "def average_rating" in r.call("read_file", {"path": "app/catalog.py"})
    assert "app/catalog.py" in r.call("search_code", {"pattern": "def average_rating"})
    log = r.call("git_log", {"path": "demo/shop-service", "limit": 5})
    assert "perf: simplify average rating calculation" in log
    assert "ERROR" in r.call("git_show", {"commit": "main; rm -rf /"})


def test_edit_requires_unique_match_and_tests_run(ws):
    r = registry(write_code_tools(ws))
    assert "found 0 times" in r.call("edit_file", {"path": "app/catalog.py", "old_text": "nope", "new_text": "x"})
    out = r.call("edit_file", {"path": "app/catalog.py",
                               "old_text": '    """Mean star rating rounded to one decimal."""\n',
                               "new_text": '    """Mean star rating rounded to one decimal."""\n'
                                           '    if not product.reviews:\n        return None\n'})
    assert out.startswith("Edited")
    assert r.call("run_tests", {}).startswith("PASSED")
    assert ws.changed_files() == ["demo/shop-service/app/catalog.py"]


def test_invalid_tool_arguments_become_messages(ws):
    r = registry(read_only_code_tools(ws))
    assert r.call("read_file", {"start_line": 3}).startswith("ERROR: invalid arguments")
    assert r.call("nope", {}).startswith("ERROR: unknown tool")


def test_fixture_telemetry_tools(catalog):
    backend = FixtureTelemetry(catalog.get("shop-service"), str(SCENARIOS / "rating-no-reviews" / "telemetry.json"))
    r = registry(telemetry_tools(backend))
    summary = r.call("error_summary", {"since_minutes": 30})
    assert "ZeroDivisionError" in summary and "app/catalog.py" in summary
    assert "1.4.3" in summary  # errors are attributed to the new version
    metric = r.call("get_metric", {"name": "error_rate", "since_minutes": 30})
    assert "before" in metric and "after" in metric
    assert "Error" in r.call("get_metric", {"name": "nope"})
    overview = r.call("dashboard_overview", {"since_minutes": 30})
    assert "error rate" in overview and "memory bytes" in overview
    assert "perf: simplify average rating" in r.call("recent_deploys", {})
    assert "not available" in r.call("logql_query", {"query": "{a=\"b\"}"})


def test_tool_output_is_truncated_and_redacted(ws):
    big = ws.service_dir / "app" / "big.txt"
    big.write_text("token=ghp_" + "a" * 40 + "\n" + "x" * 50_000)
    subprocess.run(["git", "add", "-A"], cwd=ws.root, check=True)
    r = ToolRegistry(max_output_chars=2000).extend(read_only_code_tools(ws))
    out = r.call("read_file", {"path": "app/big.txt"})
    assert "truncated" in out and "ghp_aaaa" not in out
