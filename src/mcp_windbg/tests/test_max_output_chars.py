"""The character cap on a command's output (--max-output-chars / MCP_WINDBG_MAX_OUTPUT_CHARS)."""

from __future__ import annotations

import sys

import pytest
from mcp.types import CallToolRequestParams

import mcp_windbg
from mcp_windbg import debug_session
from mcp_windbg import server as server_module

ENV = "MCP_WINDBG_MAX_OUTPUT_CHARS"


def test_the_default_is_no_cap():
    assert mcp_windbg._resolve_max_output_chars(None, environ={}) == debug_session.MAX_RETAINED_CHARS == 0


def test_the_flag_wins_over_the_environment():
    assert mcp_windbg._resolve_max_output_chars("1000", environ={ENV: "5"}) == 1000
    assert mcp_windbg._resolve_max_output_chars(None, environ={ENV: " 5000 "}) == 5000


@pytest.mark.parametrize("value", ["-1", "many", "16 MiB"])
def test_a_value_that_is_not_a_count_is_refused(value):
    with pytest.raises(ValueError, match="--max-output-chars must be a whole number, 0 or more"):
        mcp_windbg._resolve_max_output_chars(value, environ={})
    with pytest.raises(ValueError, match=f"{ENV} must be a whole number, 0 or more"):
        mcp_windbg._resolve_max_output_chars(None, environ={ENV: value})


@pytest.fixture
def run_main(monkeypatch):
    def _run(*argv, env=None):
        served = {}

        async def record_serve(**kwargs):
            served.update(kwargs)

        monkeypatch.setattr(mcp_windbg, "serve", record_serve)
        monkeypatch.setattr(sys, "argv", ["mcp-windbg", *argv])
        monkeypatch.delenv(ENV, raising=False)
        if env is not None:
            monkeypatch.setenv(ENV, env)
        mcp_windbg.main()
        return served

    return _run


def test_main_passes_the_character_cap_to_the_server(run_main):
    assert run_main()["max_output_chars"] == 0
    assert run_main("--max-output-chars", "16777216")["max_output_chars"] == 16777216
    assert run_main(env="4000")["max_output_chars"] == 4000


def test_main_refuses_a_bad_character_cap_at_startup(run_main, capsys):
    with pytest.raises(SystemExit) as exc:
        run_main("--max-output-chars", "-1")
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
async def test_every_open_gives_its_session_the_character_cap(monkeypatch, tool, arguments):
    monkeypatch.setattr(server_module, "_sessions", {})
    monkeypatch.setattr(server_module, "CDBSession", _RecordingSession)
    monkeypatch.setattr(server_module, "KDSession", _RecordingSession)
    captured = {}
    real_server = server_module.Server

    def record_handlers(*args, **kwargs):
        captured.update(kwargs)
        return real_server(*args, **kwargs)

    monkeypatch.setattr(server_module, "Server", record_handlers)
    server_module._create_server(max_output_chars=4096)

    await captured["on_call_tool"](None, CallToolRequestParams(name=tool, arguments=arguments))

    assert _RecordingSession.last["max_output_chars"] == 4096


@pytest.mark.parametrize("lines, max_lines, max_chars, expected", [
    (["aa", "bb", "cc"], 0, 0, ["aa", "bb", "cc"]),
    (["aa", "bb", "cc"], 0, 4, ["aa", "bb", "... output truncated at 4 characters ..."]),
    (["aa", "bb", "cc"], 0, 6, ["aa", "bb", "cc"]),
    (["aa", "bb", "cc"], 2, 100, ["aa", "bb", "... output truncated at 2 lines ..."]),
    (["aa", "bb", "cc"], 2, 3, ["aa", "... output truncated at 3 characters ..."]),
    (["aaaa"], 0, 3, ["... output truncated at 3 characters ..."]),
])
def test_cap_output(lines, max_lines, max_chars, expected):
    assert debug_session._cap_output(lines, max_lines, max_chars) == expected
