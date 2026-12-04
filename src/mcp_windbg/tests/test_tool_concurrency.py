"""The registered tool handler must not block unrelated calls on debugger I/O."""

from __future__ import annotations

import threading
import time

import anyio
import pytest
from mcp.types import CallToolRequestParams

from mcp_windbg import server as server_module
from mcp_windbg.debug_session import DebuggerError


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def tool_handler(monkeypatch):
    captured = {}
    real_server = server_module.Server

    def record_handlers(*args, **kwargs):
        captured.update(kwargs)
        return real_server(*args, **kwargs)

    monkeypatch.setattr(server_module, "Server", record_handlers)
    monkeypatch.setattr(server_module, "_sessions", {})
    server_module._create_server()
    return captured["on_call_tool"]


class BlockingSession:
    is_live_session = True

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.thread_id = None

    def send_command(self, command, timeout):
        self.thread_id = threading.get_ident()
        self.started.set()
        if not self.release.wait(1):
            raise RuntimeError("The event loop could not dispatch the break-in")
        return ["completed"]

    def send_ctrl_break(self):
        self.release.set()


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["cdb", "kd"])
async def test_blocked_command_can_be_interrupted_by_another_tool(tool_handler, kind):
    session = BlockingSession()
    server_module._sessions["test-session"] = {
        "session": session,
        "kind": kind,
        "label": "test target",
    }
    results = []
    limiter = anyio.to_thread.current_default_thread_limiter()
    old_limit = limiter.total_tokens
    limiter.total_tokens = 1

    async def command():
        results.append(
            await tool_handler(
                None,
                CallToolRequestParams(
                    name=f"run_{kind}_command",
                    arguments={
                        "session_id": "test-session",
                        "command": "kb",
                        "timeout_seconds": 10,
                    },
                ),
            )
        )

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(command)
            with anyio.fail_after(2):
                while not session.started.is_set():
                    await anyio.sleep(0)
                interrupted = await tool_handler(
                    None,
                    CallToolRequestParams(
                        name="send_ctrl_break",
                        arguments={"session_id": "test-session"},
                    ),
                )
                assert "Sent CTRL+BREAK" in interrupted.content[0].text
    finally:
        session.release.set()
        limiter.total_tokens = old_limit

    assert session.thread_id != threading.get_ident()
    assert "completed" in results[0].content[0].text


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["cdb", "kd"])
async def test_command_errors_keep_mcp_error_conversion(tool_handler, kind):
    class FailingSession:
        def send_command(self, command, timeout):
            raise RuntimeError("test command failure")

    server_module._sessions["test-session"] = {
        "session": FailingSession(),
        "kind": kind,
        "label": "test target",
    }
    with pytest.raises(server_module.MCPError, match="test command failure"):
        await tool_handler(
            None,
            CallToolRequestParams(
                name=f"run_{kind}_command",
                arguments={"session_id": "test-session", "command": "kb"},
            ),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("open_cdb_dump", {"dump_path": "test.dmp"}),
        ("open_cdb_remote", {"connection_string": "test remote"}),
        ("open_kd_session", {"connection_string": "test kernel"}),
    ],
)
async def test_startup_keeps_other_tools_available(
    tool_handler, monkeypatch, tmp_path, tool, arguments
):
    started = threading.Event()
    release = threading.Event()
    thread_ids = []

    class StartupSession:
        def __init__(self, **kwargs):
            thread_ids.append(threading.get_ident())
            started.set()
            if not release.wait(1):
                raise RuntimeError("Startup blocked the event loop")

        def send_command(self, command, timeout):
            return ["ready"]

    monkeypatch.setattr(server_module, "CDBSession", StartupSession)
    monkeypatch.setattr(server_module, "KDSession", StartupSession)
    results = []

    async def open_session():
        results.append(
            await tool_handler(
                None, CallToolRequestParams(name=tool, arguments=arguments)
            )
        )

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(open_session)
            with anyio.fail_after(2):
                while not started.is_set():
                    await anyio.sleep(0)
                result = await tool_handler(
                    None,
                    CallToolRequestParams(
                        name="list_dumps",
                        arguments={"directory_path": str(tmp_path)},
                    ),
                )
                assert "No crash dump" in result.content[0].text
                release.set()
    finally:
        release.set()

    assert len(thread_ids) == 1
    assert thread_ids[0] != threading.get_ident()
    assert "Opened" in results[0].content[0].text


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["cdb", "kd"])
async def test_concurrent_close_claims_session_once(tool_handler, kind):
    started = threading.Event()
    release = threading.Event()
    calls = []

    class ClosingSession:
        resume_on_close = True

        def shutdown(self):
            calls.append((self.resume_on_close, threading.get_ident()))
            started.set()
            if not release.wait(1):
                raise RuntimeError("Shutdown blocked the event loop")

    server_module._sessions["test-session"] = {
        "session": ClosingSession(),
        "kind": kind,
        "label": "test target",
    }
    results = []

    async def close_session():
        arguments = {"session_id": "test-session"}
        if kind == "kd":
            arguments["resume"] = False
        results.append(
            await tool_handler(
                None,
                CallToolRequestParams(
                    name=f"close_{kind}_session",
                    arguments=arguments,
                ),
            )
        )

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(close_session)
            with anyio.fail_after(2):
                while not started.is_set():
                    await anyio.sleep(0)
                second = await tool_handler(
                    None,
                    CallToolRequestParams(
                        name=f"close_{kind}_session",
                        arguments={"session_id": "test-session"},
                    ),
                )
                assert "No active" in second.content[0].text
                release.set()
    finally:
        release.set()

    assert len(calls) == 1
    assert calls[0][0] == (kind != "kd")
    assert calls[0][1] != threading.get_ident()
    assert "Successfully closed" in results[0].content[0].text
    assert not server_module._sessions


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["cdb", "kd"])
async def test_break_in_racing_with_close_reports_debugger_error(tool_handler, kind):
    class ClosingSession:
        @property
        def is_live_session(self):
            # Force shutdown between validating the session and signalling it.
            closer = threading.Thread(
                target=server_module._close_session, args=("test-session", kind)
            )
            closer.start()
            closer.join(2)
            assert not closer.is_alive()
            return True

        def shutdown(self):
            pass

        def send_ctrl_break(self):
            raise RuntimeError("Debugger process is not running")

    server_module._sessions["test-session"] = {
        "session": ClosingSession(),
        "kind": kind,
        "label": "test target",
    }
    with pytest.raises(server_module.MCPError, match="Debugger process is not running"):
        await tool_handler(
            None,
            CallToolRequestParams(
                name="send_ctrl_break", arguments={"session_id": "test-session"}
            ),
        )


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["cdb", "kd"])
async def test_debugger_error_reaches_caller_without_traceback(tool_handler, kind):
    class TimingOutSession:
        is_live_session = True

        def send_command(self, command, timeout):
            raise DebuggerError(
                "Command timed out after 8 seconds: !process 0 7\n"
                "Partial output before timeout:\nPROCESS ffffc48d14520040",
                partial_output=["PROCESS ffffc48d14520040"],
            )

    server_module._sessions["test-session"] = {
        "session": TimingOutSession(),
        "kind": kind,
        "label": "test target",
    }
    with pytest.raises(server_module.MCPError) as exc:
        await tool_handler(
            None,
            CallToolRequestParams(
                name=f"run_{kind}_command",
                arguments={"session_id": "test-session", "command": "!process 0 7"},
            ),
        )

    # The message is for the model: a stack trace adds nothing, and its last
    # line would repeat the (possibly 64 KiB of) partial output a second time.
    message = exc.value.message
    assert "Command timed out" in message
    assert "Traceback" not in message
    assert message.count("PROCESS ffffc48d14520040") == 1


@pytest.mark.anyio
async def test_unexpected_error_reaches_caller_without_traceback(tool_handler, caplog):
    class BrokenSession:
        is_live_session = True

        def send_command(self, command, timeout):
            raise RuntimeError("reader thread died")

    server_module._sessions["test-session"] = {
        "session": BrokenSession(),
        "kind": "cdb",
        "label": "test target",
    }
    with caplog.at_level("ERROR", logger="mcp_windbg.server"):
        with pytest.raises(server_module.MCPError) as exc:
            await tool_handler(
                None,
                CallToolRequestParams(
                    name="run_cdb_command",
                    arguments={"session_id": "test-session", "command": "k"},
                ),
            )

    # The trace names source paths and internals; it belongs in the server log,
    # not in what an HTTP client gets back.
    message = exc.value.message
    assert "reader thread died" in message
    assert "Traceback" not in message
    assert "server.py" not in message
    assert "Traceback" in caplog.text


class _ProgressRecorder:
    """Stands in for the per-request ServerSession of a call's context."""

    def __init__(self, fail=False):
        self.reports = []
        self.attempts = 0
        self._fail = fail

    async def report_progress(self, progress, total=None, message=None):
        self.attempts += 1
        if self._fail:
            raise RuntimeError("client went away")
        self.reports.append((progress, total, message))


class _Ctx:
    def __init__(self, session):
        self.session = session


class SlowSession:
    """A command that runs until the heartbeat has made *beats* attempts."""

    def __init__(self, recorder, beats=3):
        self._recorder = recorder
        self._beats = beats

    def send_command(self, command, timeout):
        deadline = time.monotonic() + 10
        while self._recorder.attempts < self._beats:
            if time.monotonic() > deadline:
                raise RuntimeError("the heartbeat never beat")
            time.sleep(0.01)
        return ["slow output"]


def _register(session):
    server_module._sessions["test-session"] = {
        "session": session, "kind": "kd", "label": "test target",
    }


@pytest.mark.anyio
async def test_a_long_call_reports_progress_until_it_returns(tool_handler, monkeypatch):
    """Claude Code drops a call that sends nothing for 300 s (#165): a long
    command has to keep saying it is alive, and stop once it has answered."""
    monkeypatch.setattr(server_module, "PROGRESS_INTERVAL", 0.05)
    recorder = _ProgressRecorder()
    _register(SlowSession(recorder))
    result = await tool_handler(
        _Ctx(recorder),
        CallToolRequestParams(
            name="run_kd_command", arguments={"session_id": "test-session", "command": "!process 0 0"},
        ),
    )
    assert "slow output" in result.content[0].text
    assert len(recorder.reports) >= 3
    progress = [p for p, _, _ in recorder.reports]
    assert progress == sorted(progress)  # the spec requires it never to go down
    assert recorder.reports[0][2].startswith("run_kd_command still running")
    reported = len(recorder.reports)
    await anyio.sleep(0.2)
    assert len(recorder.reports) == reported


@pytest.mark.anyio
async def test_a_failing_progress_notification_does_not_stop_the_heartbeat(tool_handler, monkeypatch):
    """One lost notification must neither fail the call nor end the beating:
    a silent rest of the call is what makes the client give up."""
    monkeypatch.setattr(server_module, "PROGRESS_INTERVAL", 0.05)
    recorder = _ProgressRecorder(fail=True)
    _register(SlowSession(recorder, beats=3))  # returns only after three attempts
    result = await tool_handler(
        _Ctx(recorder),
        CallToolRequestParams(
            name="run_kd_command", arguments={"session_id": "test-session", "command": "k"},
        ),
    )
    assert "slow output" in result.content[0].text
    assert recorder.attempts >= 3


@pytest.mark.anyio
async def test_errors_leave_the_heartbeat_unwrapped(tool_handler, monkeypatch):
    """The SDK turns an MCPError into a JSON-RPC error only if it arrives as one,
    not inside an exception group from the heartbeat's task group."""
    monkeypatch.setattr(server_module, "PROGRESS_INTERVAL", 0.05)
    recorder = _ProgressRecorder()

    class SlowFailingSession(SlowSession):
        def send_command(self, command, timeout):
            super().send_command(command, timeout)
            raise RuntimeError("test command failure")

    _register(SlowFailingSession(recorder, beats=2))
    with pytest.raises(server_module.MCPError, match="test command failure"):
        await tool_handler(
            _Ctx(recorder),
            CallToolRequestParams(
                name="run_kd_command", arguments={"session_id": "test-session", "command": "kb"},
            ),
        )
