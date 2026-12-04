"""The line cap on a command's output (--max-output-lines / MCP_WINDBG_MAX_OUTPUT_LINES)."""

from __future__ import annotations

import sys

import pytest
from mcp.types import CallToolRequestParams

import mcp_windbg
from mcp_windbg import debug_session
from mcp_windbg import server as server_module


def test_the_default_is_the_retention_limit():
    assert mcp_windbg._resolve_max_output_lines(None, environ={}) == debug_session.MAX_RETAINED_LINES == 2000


def test_the_flag_sets_the_line_cap():
    assert mcp_windbg._resolve_max_output_lines("6000", environ={}) == 6000


def test_the_line_cap_comes_from_the_environment():
    environ = {"MCP_WINDBG_MAX_OUTPUT_LINES": " 6000 "}
    assert mcp_windbg._resolve_max_output_lines(None, environ=environ) == 6000


def test_the_flag_takes_precedence_over_the_environment():
    environ = {"MCP_WINDBG_MAX_OUTPUT_LINES": "6000"}
    assert mcp_windbg._resolve_max_output_lines("3000", environ=environ) == 3000
    assert mcp_windbg._resolve_max_output_lines("0", environ=environ) == 0


def test_an_empty_variable_is_the_default():
    environ = {"MCP_WINDBG_MAX_OUTPUT_LINES": ""}
    assert mcp_windbg._resolve_max_output_lines(None, environ=environ) == 2000


@pytest.mark.parametrize("value", ["0", " 0 "])
def test_zero_means_no_line_cap(value):
    assert mcp_windbg._resolve_max_output_lines(value, environ={}) == 0
    assert mcp_windbg._resolve_max_output_lines(None, environ={"MCP_WINDBG_MAX_OUTPUT_LINES": value}) == 0


@pytest.mark.parametrize("value", ["-1", "many", "1.5", "2000 lines", ""])
def test_a_flag_that_is_not_a_line_count_is_refused(value):
    with pytest.raises(ValueError, match="--max-output-lines must be a whole number, 0 or more"):
        mcp_windbg._resolve_max_output_lines(value, environ={})


@pytest.mark.parametrize("value", ["-1", "many", "1.5", "2000 lines"])
def test_a_variable_that_is_not_a_line_count_is_refused(value):
    with pytest.raises(ValueError, match="MCP_WINDBG_MAX_OUTPUT_LINES must be a whole number, 0 or more"):
        mcp_windbg._resolve_max_output_lines(None, environ={"MCP_WINDBG_MAX_OUTPUT_LINES": value})


@pytest.fixture
def run_main(monkeypatch):
    """Run main() with the given arguments and return what it passed to serve()."""

    def _run(*argv, env=None):
        served = {}

        async def record_serve(**kwargs):
            served.update(kwargs)

        monkeypatch.setattr(mcp_windbg, "serve", record_serve)
        monkeypatch.setattr(sys, "argv", ["mcp-windbg", *argv])
        monkeypatch.delenv("MCP_WINDBG_MAX_OUTPUT_LINES", raising=False)
        if env is not None:
            monkeypatch.setenv("MCP_WINDBG_MAX_OUTPUT_LINES", env)
        mcp_windbg.main()
        return served

    return _run


def test_main_passes_the_line_cap_to_the_server(run_main):
    assert run_main()["max_output_lines"] == 2000
    assert run_main("--max-output-lines", "6000")["max_output_lines"] == 6000
    assert run_main(env="4000")["max_output_lines"] == 4000
    assert run_main("--max-output-lines", "0", env="4000")["max_output_lines"] == 0


@pytest.mark.parametrize("argv, env", [(["--max-output-lines", "-1"], None), ([], "many")])
def test_main_refuses_a_bad_line_cap_at_startup(run_main, capsys, argv, env):
    with pytest.raises(SystemExit) as exc:
        run_main(*argv, env=env)
    assert exc.value.code == 2
    assert "must be a whole number, 0 or more" in capsys.readouterr().err


class _RecordingSession:
    is_live_session = False

    def __init__(self, **kwargs):
        _RecordingSession.last = kwargs

    def send_command(self, command, timeout=None):
        return [f"OUT:{command}"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("open_cdb_dump", {"dump_path": r"C:\dumps\app.dmp"}),
        ("open_cdb_remote", {"connection_string": "tcp:Port=5005,Server=host"}),
        ("open_kd_session", {"connection_string": "net:port=50000,key=1.2.3.4"}),
        ("open_kd_dump", {"dump_path": r"C:\dumps\MEMORY.DMP"}),
    ],
)
async def test_every_open_gives_its_session_the_line_cap(monkeypatch, tool, arguments):
    monkeypatch.setattr(server_module, "_sessions", {})
    monkeypatch.setattr(server_module, "CDBSession", _RecordingSession)
    monkeypatch.setattr(server_module, "KDSession", _RecordingSession)
    captured = {}
    real_server = server_module.Server

    def record_handlers(*args, **kwargs):
        captured.update(kwargs)
        return real_server(*args, **kwargs)

    monkeypatch.setattr(server_module, "Server", record_handlers)
    server_module._create_server(max_output_lines=6000)

    await captured["on_call_tool"](None, CallToolRequestParams(name=tool, arguments=arguments))

    assert _RecordingSession.last["max_output_lines"] == 6000
