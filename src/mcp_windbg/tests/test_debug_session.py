"""Hermetic tests for DebuggerSession's timeout and go/break-in handling.

The scenarios drive a real debugger and cover the marker protocol's happy path
(a command returns its own output) far better than a fake can. What they cannot
do is make a debugger stop answering, or make a target bugcheck on cue. So the
fake in-process "debugger" here covers those: it can be told to swallow markers
(exercising the cancel-on-timeout resync), and it models the one behaviour that
makes go-class commands special - while the target runs, the debugger stops
reading its stdin, so anything written to it is queued until the target stops.
"""

from __future__ import annotations

import os
import queue
import threading
import time

import pytest

from mcp_windbg import debug_session
from mcp_windbg.debug_session import DebuggerError, DebuggerExitedError, DebuggerSession

_STOP = object()

# Commands the fake debugger recognizes as resuming the target.
_GO = ("g", "gh", "gn", "gN", "gc", "gu")


class _FakeStdin:
    def __init__(self, proc):
        self._proc = proc

    def write(self, text: str):
        self._proc._feed(text)

    def flush(self):
        pass


class _FakeStdout:
    """Blocking line iterator backed by a queue the fake process fills."""

    def __init__(self, proc):
        self._proc = proc

    def __iter__(self):
        return self

    def __next__(self):
        item = self._proc._out.get()
        if item is _STOP:
            raise StopIteration
        return item


class _FakeProc:
    """Minimal subprocess.Popen stand-in driven by what is written to stdin.

    Args:
        swallow_markers: never echo ``.echo <marker>`` back, i.e. never finish a
            command - used to force the timeout path.
        resumes_on_go: model a live target. A go-class command sets the process
            "running": from then on stdin is queued rather than processed, the
            way a real debugger stops reading input once the target has the CPU.
            Only :meth:`target_stops` (a bugcheck/breakpoint) or CTRL+BREAK
            drains that queue.
    """

    def __init__(
        self,
        *,
        swallow_markers: bool = False,
        resumes_on_go: bool = False,
        breaks_on_signal: bool = True,
        prompt: str = "0:000> ",
    ):
        self._out: "queue.Queue" = queue.Queue()
        self._swallow = swallow_markers
        self._resumes_on_go = resumes_on_go
        self._breaks_on_signal = breaks_on_signal
        #: Real cdb/kd write their prompt without a trailing newline, so
        #: the completion marker always arrives prefixed by it. Emitting a
        #: bare marker here is what let a strict standalone-line matcher
        #: pass the suite while wedging every real session.
        self.prompt = prompt
        self.stdin = _FakeStdin(self)
        self.stdout = _FakeStdout(self)
        self._alive = True
        self.pid = 4321
        self.returncode = 0
        self.signals: list = []
        self.running = False
        self._queued: list = []
        #: When set, answer this many more markers and swallow the rest. Lets a
        #: test hang one specific command without also hanging the break-in
        #: probe that precedes it.
        self.answer_budget: "int | None" = None
        #: When a ``.logopen /u <path>`` is seen, the fake mirrors a UTF-16
        #: transcript to this file the way cdb/kd do, so the log-content channel
        #: can be exercised without a real multibyte debugger.
        self._log_path = None

    def _feed(self, text: str):
        for line in text.splitlines():
            if self.running:
                self._queued.append(line)  # target has the CPU; stdin is not read
            else:
                self._handle(line)

    def _open_log(self, path: str):
        self._log_path = path
        with open(path, "wb") as handle:
            handle.write(b"\xff\xfe")  # UTF-16LE BOM, as cdb writes
        self._log_write("Opened log file\r\n")

    def _log_write(self, text: str):
        with open(self._log_path, "ab") as handle:
            handle.write(text.encode("utf-16-le"))

    def _handle(self, line: str):
        logging = self._log_path is not None and not line.startswith(".logopen")
        if logging:
            self._log_write(f"0:000> {line}\r\n")  # the transcript echoes the command
        if line.startswith(".echo "):
            marker = line[len(".echo "):]
            if self.answer_budget is not None:
                if self.answer_budget <= 0:
                    return
                self.answer_budget -= 1
            if not self._swallow:
                self._out.put(f"{self.prompt}{marker}")
                if logging:
                    # In the transcript the prompt sits on the echoed
                    # command instead, so there the marker is bare.
                    self._log_write(f"{marker}\r\n")
        elif line.startswith(".logopen /u "):
            arg = line[len(".logopen /u "):].strip()
            if arg.startswith('"') and arg.endswith('"'):
                self._open_log(arg[1:-1])  # cdb strips the quotes
            elif " " in arg:
                # Measured on real cdb: unquoted, it takes the first token,
                # opens a log at that truncated path, and reports the rest as
                # an error. The intended log is never created, which silently
                # disables this whole channel.
                self._out.put(f"Extra character error in '.logopen /u {arg}'")
                self._open_log(arg.split(" ", 1)[0])
            else:
                self._open_log(arg)
        elif line.startswith(".flood "):
            # Not a real command. Emits many output lines in one go so the
            # retention bound can be exercised deterministically.
            for i in range(int(line.split()[1])):
                self._out.put(f"flood line {i}")
                if logging:
                    self._log_write(f"flood line {i}\r\n")
        elif line in ("q", "\x02"):
            # quit / detach: the real process exits, ending the reader loop
            self._alive = False
            self._out.put(_STOP)
        elif self._resumes_on_go and line.split()[:1] and line.split()[0] in _GO:
            self.running = True
        else:
            self._out.put(f"OUT:{line}")
            if logging:
                self._log_write(f"OUT:{line}\r\n")

    def target_stops(self, *lines: str):
        """The target halts on its own (bugcheck, breakpoint), draining stdin."""
        if not self.running:
            return
        self.running = False
        for line in lines:
            self._out.put(line)
        queued, self._queued = self._queued, []
        for line in queued:
            self._handle(line)

    def exit_with(self, *lines: str, code: int = 0):
        """The debugger prints *lines* and exits on its own - a failed -remote
        connect, a bad -k string, or cdb itself crashing."""
        for line in lines:
            self._out.put(line)
        self.returncode = code
        self._alive = False
        self._out.put(_STOP)

    def poll(self):
        return None if self._alive else self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)
        if self._breaks_on_signal:
            self.target_stops("Break instruction exception - code 80000003 (first chance)")

    def terminate(self):
        self._alive = False
        self._out.put(_STOP)

    def wait(self, timeout=None):
        return self.returncode


class _Session(DebuggerSession):
    is_live_session = False


class _LiveSession(DebuggerSession):
    is_live_session = True


@pytest.fixture(autouse=True)
def _fast_break_in_probe(monkeypatch):
    """_break_in_and_resync probes for a prompt before signalling. The real 2s
    is about a slow kernel cable; the fake answers instantly or not at all, so
    shorten it and keep the suite quick."""
    monkeypatch.setattr(debug_session, "BREAK_IN_PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(debug_session, "RESUME_CONFIRM_TIMEOUT", 0.2)


@pytest.fixture(autouse=True)
def _single_byte_code_page(monkeypatch):
    """Default the hermetic tests to the single-byte (pipe) path, so they behave
    the same whatever the host's real code page is - otherwise a session built on
    a multibyte host would auto-open the Unicode log mid-test. The log tests
    re-patch this to True where they need it."""
    monkeypatch.setattr(debug_session, "_acp_is_multibyte", lambda: False)


@pytest.fixture(autouse=True)
def _ctrl_break_event(monkeypatch):
    """CTRL_BREAK_EVENT only exists on Windows, and the fake process never
    delivers a real signal - so define it where it is missing and let the
    break-in paths be exercised on any platform."""
    monkeypatch.setattr(debug_session.signal, "CTRL_BREAK_EVENT", 21, raising=False)


@pytest.fixture
def make_session(monkeypatch):
    """Build a session over a fake process. Markers always work during startup;
    the returned proc can be switched to swallow markers afterwards."""
    created = []

    def _factory(timeout=5, live=False, breaks_on_signal=True, prompt="0:000> ", session_log_path=None,
                 max_output_lines=None, max_output_chars=None):
        proc = _FakeProc(
            resumes_on_go=live, breaks_on_signal=breaks_on_signal, prompt=prompt
        )
        monkeypatch.setattr(debug_session.subprocess, "Popen", lambda *a, **k: proc)
        cls = _LiveSession if live else _Session
        session = cls(
            debugger_path="fake", launch_args=["fake"], timeout=timeout, verbose=False,
            session_log_path=session_log_path, max_output_lines=max_output_lines,
            max_output_chars=max_output_chars,
        )
        created.append(session)
        return session, proc

    yield _factory
    for session in created:
        try:
            session.shutdown()
        except Exception:
            pass


def test_timeout_raises_when_marker_never_arrives(make_session):
    session, proc = make_session(timeout=1)
    proc._swallow = True  # from now on the fake never completes a command
    with pytest.raises(DebuggerError) as exc:
        session.send_command("hangs")
    assert "timed out" in str(exc.value).lower()


def test_timeout_error_preserves_output_seen_before_marker(make_session):
    """A command that never reaches its marker must retain useful output."""
    session, proc = make_session(timeout=1)
    proc._swallow = True
    with pytest.raises(DebuggerError) as exc:
        session.send_command("!clrstack", timeout=1)

    message = str(exc.value)
    assert "timed out" in message.lower()
    assert "OUT:!clrstack" in message
    assert exc.value.partial_output == ["OUT:!clrstack"]


def test_partial_timeout_output_has_line_and_size_limits(make_session):
    session, _ = make_session(timeout=1)
    with session.lock:
        session._reader_buffer = ["frame"] * (debug_session.MAX_PARTIAL_OUTPUT_LINES + 1)
    lines = session._snapshot_partial_output()
    assert len(lines) == debug_session.MAX_PARTIAL_OUTPUT_LINES + 1
    assert lines[-1].startswith("[partial output truncated;")

    with session.lock:
        session._reader_buffer = ["x" * debug_session.MAX_PARTIAL_OUTPUT_CHARS]
    lines = session._snapshot_partial_output()
    assert lines[-1].startswith("[partial output truncated;")


# -- debugger process exit ------------------------------------------------
#
# Once cdb/kd exits, no marker can ever arrive. Every waiter used to sit out its
# full timeout and then blame the command ("timed out"), hiding the real cause.


def test_a_command_that_ends_the_debugger_fails_fast_not_on_timeout(make_session):
    session, _ = make_session(timeout=30)
    began = time.monotonic()
    with pytest.raises(DebuggerExitedError) as exc:
        session.send_command("q")
    assert time.monotonic() - began < 5
    assert "exited" in str(exc.value)
    assert "timed out" not in str(exc.value).lower()

    with pytest.raises(DebuggerExitedError, match="open a new one"):
        session.send_command("k")


def test_a_debugger_crash_mid_command_reports_the_exit_status(make_session):
    session, proc = make_session(timeout=30)
    proc._swallow = True  # the command never completes on its own
    timer = threading.Timer(
        0.1, lambda: proc.exit_with("[ComMethodFrame: 000000c0]", code=0xC0000005)
    )
    timer.start()
    began = time.monotonic()
    try:
        with pytest.raises(DebuggerExitedError) as exc:
            session.send_command("!clrstack")
    finally:
        timer.cancel()
    assert time.monotonic() - began < 5
    assert "0xC0000005" in str(exc.value)
    # What it printed last is often the only clue to why it died.
    assert "[ComMethodFrame: 000000c0]" in str(exc.value)


@pytest.mark.parametrize("tail", [[], ["Debugger detached"]])
@pytest.mark.parametrize("prompt", ["0:000> ", "?:???> "])
def test_completed_output_survives_eof_before_the_waiter_reads_it(
    make_session, monkeypatch, tail, prompt
):
    session, proc = make_session(prompt=prompt)
    handle = proc._handle

    def complete_and_exit(line):
        handle(line)
        if line.startswith(".echo "):
            proc.exit_with(*tail)

    monkeypatch.setattr(proc, "_handle", complete_and_exit)
    wait = session.ready_event.wait

    def wait_for_eof(timeout):
        landed = wait(timeout)
        session.reader_thread.join(timeout=2)
        assert not session.reader_thread.is_alive(), "reader did not reach EOF"
        return landed

    # Force the reported ordering: the marker and EOF are both processed before
    # send_command can take the output, without racing a timer against the reader.
    monkeypatch.setattr(session.ready_event, "wait", wait_for_eof)
    assert session.send_command("r rip") == ["OUT:r rip", *tail]
    assert session._take_output() == []
    with pytest.raises(DebuggerExitedError, match="open a new one"):
        session.send_command("k")


def test_eof_does_not_republish_output_already_taken(make_session, monkeypatch):
    session, proc = make_session()
    take = session._take_output

    def take_before_eof():
        result = take()
        proc.exit_with("Debugger detached")
        session.reader_thread.join(timeout=2)
        assert not session.reader_thread.is_alive()
        return result

    monkeypatch.setattr(session, "_take_output", take_before_eof)
    assert session.send_command("r rip") == ["OUT:r rip"]
    assert take() == ["Debugger detached"]
    assert take() == []


@pytest.mark.parametrize("count", [4, 6])
def test_completed_output_and_exit_tail_share_the_retention_limit(
    make_session, monkeypatch, count
):
    monkeypatch.setattr(debug_session, "MAX_RETAINED_LINES", 4)
    session, proc = make_session()
    handle = proc._handle

    def complete_and_exit(line):
        handle(line)
        if line.startswith(".echo "):
            proc.exit_with("exit tail 1", "exit tail 2")

    monkeypatch.setattr(proc, "_handle", complete_and_exit)
    wait = session.ready_event.wait

    def wait_for_eof(timeout):
        landed = wait(timeout)
        session.reader_thread.join(timeout=2)
        assert not session.reader_thread.is_alive()
        return landed

    monkeypatch.setattr(session.ready_event, "wait", wait_for_eof)
    assert session.send_command(f".flood {count}") == [
        *(f"flood line {i}" for i in range(4)),
        "... output truncated at 4 lines ...",
    ]


def test_a_debugger_that_exits_during_startup_reports_its_last_words(monkeypatch):
    """A mistyped -remote string makes cdb print why and exit at once; the
    caller should see that, not 'initialization timed out' a minute later."""
    proc = _FakeProc()
    proc.exit_with(
        "Unable to connect to server 'tcp:Port=5005,Server=nohost'",
        "Win32 error 0n10061",
        code=1,
    )
    monkeypatch.setattr(debug_session.subprocess, "Popen", lambda *a, **k: proc)
    began = time.monotonic()
    with pytest.raises(DebuggerExitedError) as exc:
        _LiveSession(debugger_path="fake", launch_args=["fake"], timeout=30, verbose=False)
    assert time.monotonic() - began < 5
    assert "Unable to connect to server" in str(exc.value)
    assert "initialization timed out" not in str(exc.value)


def test_wait_for_break_ends_when_the_debugger_exits(make_session):
    session, proc = make_session(live=True)
    session.send_command("g")
    timer = threading.Timer(0.1, lambda: proc.exit_with("Server went away", code=1))
    timer.start()
    began = time.monotonic()
    try:
        with pytest.raises(DebuggerExitedError) as exc:
            session.wait_for_break(timeout=30)
    finally:
        timer.cancel()
    assert time.monotonic() - began < 5
    assert "Server went away" in str(exc.value)


# -- go-class commands ----------------------------------------------------
#
# The bug these cover: 'g' hands the CPU to the target, after which the debugger
# stops reading stdin. Marking the command would queue an .echo the debugger
# cannot answer, so send_command would "time out" and its cancel-on-timeout
# CTRL+BREAK would halt the very target 'g' had just released.


def test_go_command_returns_immediately_and_leaves_target_running(make_session):
    session, proc = make_session(live=True)
    out = session.send_command("g")
    assert proc.running is True
    assert session._target_running is True
    assert any("resumed" in line.lower() for line in out)
    # What is queued behind the go is the probe that confirms the debugger
    # consumed it, and nothing else. It is deliberately not a completion marker
    # the command waits on: this call returned with the target still running.
    assert proc._queued and all(line.startswith(".echo ") for line in proc._queued)


def test_go_command_with_an_argument_is_still_go(make_session):
    session, proc = make_session(live=True)
    session.send_command("g 0x7ffb1234")
    assert session._target_running is True


@pytest.mark.parametrize("command", ["p", "t", "pa", "ta", "pt", "tt", "gu_not_a_command"])
def test_step_commands_are_not_treated_as_go(make_session, command):
    """Stepping returns to the prompt on its own, so it must keep the marker
    round-trip - otherwise its output is swallowed and the session wrongly
    believes the target is running."""
    session, proc = make_session(live=True)
    out = session.send_command(command)
    assert out == [f"OUT:{command}"]
    assert session._target_running is False
    assert proc.running is False


def test_go_that_stops_at_once_reports_the_stop_not_a_resume(make_session):
    """A ``gu`` that returns in microseconds, or a breakpoint hit immediately,
    leaves the target back at a prompt. Reporting "target resumed" there is two
    lies for the price of one: it discards the output the caller wanted, and it
    leaves ``_target_running`` set so the next ordinary command breaks into a
    target that already stopped.

    Confirming the resume is what makes this distinguishable - the debugger
    answering the probe *is* the evidence the target never left.
    """
    session, proc = make_session(live=True)
    proc._resumes_on_go = False  # the target comes straight back to the prompt
    out = session.send_command("gu")
    assert session._target_running is False
    assert proc.running is False
    assert out == ["OUT:gu"]
    assert not any("resumed" in line.lower() for line in out)


def test_go_on_a_dump_session_uses_the_normal_marker_protocol(make_session):
    """A dump has no target to resume; 'g' there is just another command."""
    session, _ = make_session(live=False)
    assert session.send_command("g") == ["OUT:g"]
    assert session._target_running is False


def test_ordinary_command_breaks_in_first_when_the_target_is_running(make_session):
    session, proc = make_session(live=True)
    session.send_command("g")
    out = session.send_command("k")
    assert debug_session.signal.CTRL_BREAK_EVENT in proc.signals
    # Why the target stopped leads the output; it is not dropped on the floor.
    assert out == ["Break instruction exception - code 80000003 (first chance)", "OUT:k"]
    assert session._target_running is False


def test_break_in_probes_before_signalling_an_already_stopped_target(make_session):
    """A CTRL+BREAK aimed at a halted kernel target queues a break request that
    stops the machine again later, so the probe has to come first."""
    session, proc = make_session(live=True)
    session.send_command("g")
    proc.target_stops("Breakpoint 0 hit")  # stopped on its own; we do not know yet
    out = session.send_command("k")
    assert proc.signals == []  # no stray CTRL+BREAK
    assert out == ["Breakpoint 0 hit", "OUT:k"]
    assert session._target_running is False


def test_send_ctrl_break_does_not_assume_the_break_landed(make_session):
    """CTRL+BREAK only requests a break. The flag stays set and the next
    command's probe establishes the truth - one cheap round-trip, no lie."""
    session, proc = make_session(live=True)
    session.send_command("g")
    session.send_ctrl_break()
    assert session._target_running is True
    before = len(proc.signals)
    out = session.send_command("k")
    assert len(proc.signals) == before  # probe answered; no second signal
    assert out == ["Break instruction exception - code 80000003 (first chance)", "OUT:k"]
    assert session._target_running is False


def test_a_second_go_is_refused_while_the_target_is_running(make_session):
    """Writing it would queue a resume that fires the moment the target stops,
    leaving the session's view of the target wrong."""
    session, proc = make_session(live=True)
    session.send_command("g")
    out = session.send_command("g")
    assert any("already running" in line for line in out)
    # Only the probe's marker was queued - never a second resume, which would
    # have fired the instant the target stopped.
    assert [line for line in proc._queued if not line.startswith(".echo ")] == []
    assert session._target_running is True


def test_break_in_failure_leaves_no_marker_pending(make_session):
    """If CTRL+BREAK does not land, the abandoned marker must not surface later
    as a phantom completion for whatever runs next."""
    session, proc = make_session(timeout=3, live=True, breaks_on_signal=False)
    session.send_command("g")
    with pytest.raises(DebuggerError) as exc:
        session.send_command("k")
    assert "did not stop after CTRL+BREAK" in str(exc.value)
    assert session._expected_marker is None
    assert session._target_running is True

    # The target finally stops; the queued markers echo but are dropped as ours,
    # so the next command sees only real output.
    proc.target_stops("Breakpoint 0 hit")
    out = session.send_command("k")
    assert not any(debug_session.MARKER_BASE in line for line in out)
    assert out[-1] == "OUT:k"


# -- wait_for_break -------------------------------------------------------


def test_wait_for_break_returns_what_the_target_printed_when_it_stopped(make_session):
    session, proc = make_session(live=True)
    session.send_command("g")
    timer = threading.Timer(
        0.05, lambda: proc.target_stops("*** Fatal System Error: 0x0000007e")
    )
    timer.start()
    try:
        out = session.wait_for_break(timeout=5)
    finally:
        timer.cancel()
    assert any("Fatal System Error" in line for line in out)
    assert session._target_running is False


def test_wait_for_break_says_so_when_the_target_is_already_stopped(make_session):
    session, _ = make_session(live=True)
    out = session.wait_for_break(timeout=5)
    assert out == ["Target was already stopped; there was nothing to wait for."]


def test_wait_for_break_asks_the_debugger_not_its_own_flag(make_session):
    """A target can be running for reasons this session never caused - resumed
    from the target console, or already going when the session was opened. The
    marker coming back is the proof it stopped; the flag is not."""
    session, proc = make_session(live=True)
    proc.running = True  # running, but _target_running was never set
    assert session._target_running is False
    timer = threading.Timer(0.05, lambda: proc.target_stops("*** Fatal System Error"))
    timer.start()
    try:
        out = session.wait_for_break(timeout=5)
    finally:
        timer.cancel()
    assert any("Fatal System Error" in line for line in out)


def test_wait_for_break_times_out_and_leaves_the_target_running(make_session):
    session, proc = make_session(live=True)
    session.send_command("g")
    with pytest.raises(DebuggerError) as exc:
        session.wait_for_break(timeout=1)
    assert "still running" in str(exc.value)
    # Still running, so the caller can wait again or break in.
    assert session._target_running is True
    assert proc.running is True


def test_wait_for_break_after_a_timeout_still_reports_the_stop(make_session):
    """The abandoned marker echoes harmlessly; the second wait gets the stop."""
    session, proc = make_session(live=True)
    session.send_command("g")
    with pytest.raises(DebuggerError):
        session.wait_for_break(timeout=1)
    timer = threading.Timer(0.05, lambda: proc.target_stops("Breakpoint 0 hit"))
    timer.start()
    try:
        out = session.wait_for_break(timeout=5)
    finally:
        timer.cancel()
    assert any("Breakpoint 0 hit" in line for line in out)
    # The marker abandoned by the first wait echoed on the way past; it is ours,
    # not the target's, and must not be reported as debugger output.
    assert not any(debug_session.MARKER_BASE in line for line in out)


# -- go classification ----------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "g",
        "  g  ",
        "g 0x7ffb1234",
        "gh",
        "gn",
        "gN",
        "gc",
        "gu",
        "~0 g",          # thread-qualified
        "~*g",
        "bp nt!NtCreateFile; g",   # the usual set-a-breakpoint-and-continue
        "g; k",
    ],
)
def test_is_go_command_recognizes_the_forms_callers_actually_write(command):
    assert DebuggerSession._is_go_command(command) is True


@pytest.mark.parametrize(
    "command",
    [
        "",
        "   ",
        "k",
        "p", "t", "pa", "ta", "pt", "tt",   # stepping returns to the prompt
        "~",
        "|1s",
        ".echo gone",
        "bp g",          # a breakpoint on a symbol named g
        "!analyze -v",
        "lm m nt",
    ],
)
def test_is_go_command_rejects_everything_else(command):
    assert DebuggerSession._is_go_command(command) is False


# -- concurrency and lost-output regressions ------------------------------
#
# wait_for_break parks for minutes on a worker thread (the server runs it via
# anyio.to_thread so the event loop keeps serving), which is the first time two
# operations can genuinely overlap on one session.


def test_a_command_during_a_parked_wait_is_refused_not_interleaved(make_session):
    """Interleaving would let each operation install its marker over the
    other's, and both would return the wrong output - silently."""
    session, proc = make_session(live=True)
    session.send_command("g")

    errors: list = []
    started = threading.Event()

    def _wait():
        started.set()
        try:
            session.wait_for_break(timeout=2)
        except DebuggerError:
            pass

    waiter = threading.Thread(target=_wait, daemon=True)
    waiter.start()
    started.wait()
    time.sleep(0.2)  # let the waiter get past acquiring the session
    began = time.monotonic()
    try:
        session.send_command("k", timeout=60)
    except DebuggerError as exc:
        errors.append(str(exc))
    elapsed = time.monotonic() - began
    waiter.join(10)

    assert errors and "busy waiting for the target to stop (wait_for_break" in errors[0]
    assert "send_ctrl_break" in errors[0]
    # It must fail fast, not sit out its own 60s timeout: this call is made from
    # the server's event loop, so waiting here would stall every other session -
    # and the send_ctrl_break the message recommends.
    assert elapsed < 1


def test_output_landing_at_the_deadline_is_not_thrown_away(make_session, monkeypatch):
    """The bugcheck banner is the most valuable thing a kernel session ever
    prints; it must not be lost for arriving a microsecond after the deadline."""
    session, proc = make_session(live=True)
    session.send_command("g")

    real_wait = session.ready_event.wait

    def _wait_then_deliver(timeout=None):
        # Report the deadline as missed, but only after the target has in fact
        # stopped and the reader has published - the exact race being guarded.
        real_wait(0.05)
        proc.target_stops("*** Fatal System Error: 0x0000007e")
        real_wait(0.5)
        return False

    monkeypatch.setattr(session.ready_event, "wait", _wait_then_deliver)
    out = session.wait_for_break(timeout=1)
    assert any("Fatal System Error" in line for line in out)


def test_a_timed_out_command_still_reports_why_the_target_stopped(make_session):
    session, proc = make_session(timeout=3, live=True)
    session.send_command("g")
    proc.target_stops("*** Fatal System Error: 0x0000007e")
    # Answer the break-in probe, then hang: only the command times out.
    proc.answer_budget = 1
    with pytest.raises(DebuggerError) as exc:
        session.send_command("!analyze -v", timeout=1)
    assert "Fatal System Error" in str(exc.value)


def test_resume_after_ctrl_break_is_allowed(make_session):
    """send_ctrl_break leaves _target_running set on purpose; that must not make
    the resume it tells you about impossible."""
    session, proc = make_session(live=True)
    session.send_command("g")
    session.send_ctrl_break()
    out = session.send_command("g")
    assert any("resumed" in line.lower() for line in out)
    assert proc.running is True


def test_a_breakpoint_before_a_go_reports_whether_it_was_set(make_session):
    """'bp X; g' is one line to the caller but two things to the session: the
    breakpoint's result is the difference between a wait that can end and one
    that cannot."""
    session, proc = make_session(live=True)
    out = session.send_command("bp nt!NtCreateFile; g")
    assert "OUT:bp nt!NtCreateFile" in out
    assert any("resumed" in line.lower() for line in out)
    assert proc.running is True


@pytest.mark.parametrize(
    "command",
    [
        'bp nt!NtCreateFile ".echo hit; g;"',   # the '; g' is the breakpoint's own
        'bp X "kb; g "',
        '.echo "a; gc b"',
    ],
)
def test_a_go_inside_a_quoted_command_string_is_not_a_resume(command):
    assert DebuggerSession._is_go_command(command) is False


def test_closing_a_session_ends_a_parked_wait(make_session):
    """Otherwise a worker thread sits on a dead debugger for the rest of its
    timeout, and the caller is told the target is still running."""
    session, proc = make_session(live=True)
    session.send_command("g")

    outcome: list = []
    started = threading.Event()

    def _wait():
        started.set()
        try:
            outcome.append(session.wait_for_break(timeout=30))
        except DebuggerError as exc:
            outcome.append(exc)

    waiter = threading.Thread(target=_wait, daemon=True)
    waiter.start()
    started.wait()
    time.sleep(0.2)
    began = time.monotonic()
    session.shutdown()
    waiter.join(10)
    assert time.monotonic() - began < 5
    assert isinstance(outcome[0], DebuggerError)
    assert "closed" in str(outcome[0])


def test_resume_after_ctrl_break_reports_why_the_target_had_stopped(make_session):
    """The break banner must ride out on the resume, not be stranded in the
    session for the next operation to wipe."""
    session, proc = make_session(live=True)
    session.send_command("g")
    session.send_ctrl_break()
    out = session.send_command("g")
    assert any("Break instruction exception" in line for line in out)
    assert any("resumed" in line.lower() for line in out)


def test_a_command_during_a_slow_command_is_told_what_is_running(make_session):
    """The usual way to meet a busy session is a slow command the client gave
    up on: it keeps running here. The refusal names it instead of blaming a
    wait_for_break nobody called (#164)."""
    session, proc = make_session(timeout=3)
    proc._swallow = True  # the first command never finishes on its own

    def _slow():
        try:
            session.send_command("!process   0 0", timeout=2)
        except DebuggerError:
            pass

    worker = threading.Thread(target=_slow, daemon=True)
    worker.start()
    time.sleep(0.2)  # let the worker take the session
    with pytest.raises(DebuggerError) as exc:
        session.send_command("lm m nt")
    worker.join(10)

    message = str(exc.value)
    assert "busy running '!process 0 0' (started 0 s ago)" in message
    assert "wait_for_break" not in message
    assert "still running here" in message


def test_the_busy_record_is_cleared_with_the_lock(make_session):
    """A stale record would describe an operation that has already finished."""
    session, proc = make_session()
    session.send_command("r")
    assert session._busy_with is None
    proc._swallow = True
    with pytest.raises(DebuggerError):
        session.send_command("hangs", timeout=1)
    assert session._busy_with is None


def test_long_commands_are_cut_in_the_busy_message():
    described = debug_session._describe_command("dt nt!_EPROCESS " + "x" * 200)
    assert len(described) == 82 and described.endswith("...'")


def test_a_timed_out_prefix_still_reports_why_the_target_stopped(make_session):
    """The 'bp X; g' path has its own preamble to lose."""
    session, proc = make_session(timeout=3, live=True)
    session.send_command("g")
    proc.target_stops("*** Fatal System Error: 0x0000007e")
    proc.answer_budget = 1  # answer the break-in probe, then hang
    with pytest.raises(DebuggerError) as exc:
        session.send_command("bp nt!NtCreateFile; g", timeout=1)
    assert "Fatal System Error" in str(exc.value)


def test_output_is_read_from_the_unicode_log_on_a_multibyte_code_page(make_session, monkeypatch):
    """On a multibyte code page the session opens a UTF-16 log and returns each
    command's output from it (the fake mirrors that log). The pipe still drives
    the markers; only the returned content comes from the log."""
    monkeypatch.setattr(debug_session, "_acp_is_multibyte", lambda: True)
    session, proc = make_session()

    assert session._log_active is True
    assert proc._log_path is not None and os.path.exists(proc._log_path)
    # Content comes from the log, marker-synced, with the prompt/echo scaffolding
    # stripped - the same lines the pipe path would have returned.
    assert session.send_command("r rip") == ["OUT:r rip"]
    assert session.send_command("du @rsp") == ["OUT:du @rsp"]

    logpath = session._log_path
    session.shutdown()
    assert not os.path.exists(logpath)  # the temp log is cleaned up


def test_a_missing_log_falls_back_to_the_pipe_without_raising(make_session, monkeypatch):
    """If the log cannot be read, the command still returns (from the pipe)
    rather than failing - the reader must never depend on the log existing."""
    monkeypatch.setattr(debug_session, "_acp_is_multibyte", lambda: True)
    session, proc = make_session()
    assert session._log_active is True

    # Drop the log out from under the reader: the next command falls back.
    os.remove(session._log_path)
    proc._log_path = None
    assert session.send_command("lm") == ["OUT:lm"]


def test_the_log_is_left_untouched_on_a_single_byte_code_page(make_session, monkeypatch):
    """The default (single-byte) path never opens a log and returns pipe output
    verbatim, so a Western setup is byte-for-byte unchanged."""
    monkeypatch.setattr(debug_session, "_acp_is_multibyte", lambda: False)
    session, proc = make_session()

    assert session._log_active is False
    assert proc._log_path is None
    assert session.send_command("r rip") == ["OUT:r rip"]


def test_a_remote_client_keeps_the_pipe_even_on_a_multibyte_code_page(monkeypatch):
    """A -remote client's engine runs on the server, so the log would open there,
    not here. Such a session must stay on the pipe even on a multibyte page."""
    monkeypatch.setattr(debug_session, "_acp_is_multibyte", lambda: True)

    class _RemoteLike(DebuggerSession):
        is_live_session = True
        _engine_is_local = False

    proc = _FakeProc()
    monkeypatch.setattr(debug_session.subprocess, "Popen", lambda *a, **k: proc)
    session = _RemoteLike(debugger_path="fake", launch_args=["fake"], timeout=5, verbose=False)
    try:
        assert session._log_active is False
        assert proc._log_path is None
        assert session.send_command("r rip") == ["OUT:r rip"]
    finally:
        session.shutdown()


@pytest.mark.parametrize(
    "found_running,resume,running_now,expected",
    [
        # The default restores what the client found.
        (False, None, False, ["\x02"]),
        (True, None, False, ["g\n", "\x02"]),
        # An explicit choice overrides it.
        (False, True, False, ["g\n", "\x02"]),
        (True, False, False, ["\x02"]),
        # Never a g behind a running target: it would sit queued and resume
        # the target again the next time anyone stopped it.
        (True, None, True, ["\x02"]),
        (False, True, True, ["\x02"]),
    ],
)
def test_a_live_session_resumes_with_g_before_ctrl_b(
    make_session, monkeypatch, found_running, resume, running_now, expected
):
    """CTRL+B only ends a -remote client; measured against real cdb, it never
    resumes the target. Closing used to rely on it doing so, and left every
    target it had broken into stopped. Resuming takes a g, sent first."""
    monkeypatch.setattr(debug_session, "REMOTE_RESUME_SETTLE", 0)
    session, proc = make_session(live=True)
    session._found_running = found_running
    session._target_running = running_now
    session.resume_on_close = resume
    written: list = []
    proc.stdin.write = written.append

    session._release_target()

    assert written == expected


def test_a_dump_session_always_quits(make_session):
    """A dump has no target to resume, so resume_on_close does not apply to it
    and it still quits cleanly rather than being killed."""
    session, proc = make_session()
    session.resume_on_close = False
    written: list = []
    proc.stdin.write = written.append

    session._release_target()

    assert written == ["q\n"]


# The prompt forms real cdb/kd write before a completion marker. The prompt
# carries no trailing newline, so the marker always shares its line. A matcher
# that required the marker to stand alone, or that parsed these forms and met
# one it did not know, would wedge every session of that kind.
REAL_PROMPTS = [
    "0:000> ",      # user-mode dump or a stopped remote client
    "1:001:x86> ",  # second thread of a WOW64 target
    "8: kd> ",      # kernel, and the processor number varies
    "lkd> ",        # local kernel
    "kd> ",
    "?:???> ",      # connected, but no current process or thread yet
    "*BUSY* 0:000> ",
    r"[BOX\user (tcp 1.2.3.4:5)] 0:000> ",  # remote client with a server banner
]


@pytest.mark.parametrize("prompt", REAL_PROMPTS)
def test_a_prompt_prefixed_marker_completes_the_command(make_session, prompt):
    """Completion must not depend on recognising the prompt, only on the marker
    being the last thing on the line."""
    session, _ = make_session(prompt=prompt)

    assert session.send_command("r rip") == ["OUT:r rip"]


def test_each_session_gets_its_own_marker_nonce(make_session):
    """Markers restart at 1 in every session, so the sequence number alone does
    not distinguish them. Several clients on one shared -remote debug server see
    each other's output, where a foreign marker could otherwise complete the
    wrong command."""
    first, _ = make_session()
    second, _ = make_session()

    assert first._marker_nonce != second._marker_nonce
    assert first._next_marker() != second._next_marker()


def test_a_dump_that_cannot_be_resynced_is_closed(make_session):
    """A dump offers no way back from a lost sync: send_ctrl_break rejects a
    dump session, so leaving it open would strand a wedged debugger whose later
    output could lead the next command's reply."""
    session, proc = make_session(timeout=1)
    proc._swallow = True            # no marker ever lands, so the cancel cannot resync
    proc._breaks_on_signal = False

    with pytest.raises(debug_session.DebuggerError) as err:
        session.send_command("!process 0 7", timeout=1)

    assert "was closed" in str(err.value)
    assert session.process is None   # shutdown ran


def test_a_live_session_that_cannot_be_resynced_is_left_open(make_session):
    """A live target can be rescued by hand, since send_ctrl_break accepts it,
    so it keeps the session and says so instead."""
    session, proc = make_session(timeout=1, live=True, breaks_on_signal=False)
    proc._swallow = True

    with pytest.raises(debug_session.DebuggerError) as err:
        session.send_command("!peb", timeout=1)

    assert "manual break-in" in str(err.value)
    assert session.process is not None


def test_the_unicode_log_opens_on_a_path_containing_spaces(make_session, monkeypatch, tmp_path):
    """The log path has to be quoted.

    Measured on real cdb: given an unquoted path with a space in it, it does not
    merely fail. It opens a log at the truncated prefix, reports "Extra
    character error", and never creates the intended file, so the whole
    multibyte channel is silently off. Reachable whenever the resolved temp
    directory has a space in it, such as a user name with a space.
    """
    spaced = tmp_path / "dir with spaces"
    spaced.mkdir()
    monkeypatch.setattr(debug_session, "_acp_is_multibyte", lambda: True)

    real_mkstemp = debug_session.tempfile.mkstemp

    def spaced_mkstemp(*a, **kw):
        kw["dir"] = str(spaced)
        return real_mkstemp(*a, **kw)

    monkeypatch.setattr(debug_session.tempfile, "mkstemp", spaced_mkstemp)
    session, proc = make_session()

    assert session._log_active is True
    assert session._log_path == proc._log_path   # not a truncated prefix
    assert " " in session._log_path
    assert session.send_command("r rip") == ["OUT:r rip"]


def test_retained_output_is_bounded_and_says_so(make_session):
    """A runaway command could print without end and every line was kept.
    MAX_PARTIAL_OUTPUT_* only ever bounded the diagnostic snapshot, not the
    output actually stored and returned."""
    session, _ = make_session()
    over = debug_session.MAX_RETAINED_LINES + 500

    output = session.send_command(f".flood {over}", timeout=20)

    assert len(output) == debug_session.MAX_RETAINED_LINES + 1
    assert "output truncated" in output[-1]
    # Draining continued, so the marker still completed the command and the
    # session is usable rather than wedged behind the flood.
    assert session.send_command("r rip") == ["OUT:r rip"]


def test_the_line_cap_is_the_sessions_own(make_session):
    """--max-output-lines: `lm kv` on a kernel dump prints several thousand
    lines on purpose, and the default cut most of the module list (#170)."""
    session, _ = make_session(max_output_lines=2500)

    assert len(session.send_command(".flood 2500", timeout=20)) == 2500
    output = session.send_command(".flood 2501", timeout=20)

    assert len(output) == 2501
    assert output[-1] == "... output truncated at 2500 lines ..."


def test_a_line_cap_of_zero_keeps_every_line(make_session):
    session, _ = make_session(max_output_lines=0)
    over = debug_session.MAX_RETAINED_LINES + 500

    output = session.send_command(f".flood {over}", timeout=20)

    assert len(output) == over
    assert output[-1] == f"flood line {over - 1}"


def test_a_line_cap_of_zero_keeps_the_exit_tail_whole(make_session, monkeypatch):
    monkeypatch.setattr(debug_session, "MAX_RETAINED_LINES", 4)
    session, proc = make_session(max_output_lines=0)
    proc.exit_with(*(f"exit tail {i}" for i in range(6)))
    session.reader_thread.join(timeout=2)

    assert session._take_output() == [f"exit tail {i}" for i in range(6)]


def test_a_line_cap_of_zero_still_bounds_a_single_line(make_session):
    session, proc = make_session(max_output_lines=0)
    proc._out.put("x" * (debug_session.MAX_RETAINED_LINE_CHARS + 1000))

    output = session.send_command("r rip", timeout=20)

    long_lines = [line for line in output if line.startswith("x")]
    assert "line truncated" in long_lines[0]
    assert len(long_lines[0]) < debug_session.MAX_RETAINED_LINE_CHARS + 200


@pytest.mark.parametrize("max_output_lines", [2500, 0])
def test_the_line_cap_holds_on_the_unicode_log_path(make_session, monkeypatch, max_output_lines):
    """On a multibyte code page the reply comes from the Unicode log, not the
    capped pipe buffer, so the cap has to be applied there as well."""
    monkeypatch.setattr(debug_session, "_acp_is_multibyte", lambda: True)
    session, _ = make_session(max_output_lines=max_output_lines)
    assert session._log_active is True

    assert len(session.send_command(".flood 2500", timeout=20)) == 2500
    output = session.send_command(".flood 2600", timeout=20)

    if max_output_lines:
        assert len(output) == 2501
        assert output[-2] == "flood line 2499"
        assert output[-1] == "... output truncated at 2500 lines ..."
    else:
        assert len(output) == 2600
        assert output[-1] == "flood line 2599"
    # Still in step: the next reply is its own command's.
    assert session.send_command("r rip") == ["OUT:r rip"]


# "flood line 0" to "flood line 9" are 12 characters, 10 to 99 are 13: the first
# 100 lines are 1290 characters.
FLOOD_100_CHARS = 10 * 12 + 90 * 13


@pytest.mark.parametrize("multibyte", [False, True], ids=["pipe", "unicode-log"])
def test_the_character_cap_cuts_a_reply(make_session, monkeypatch, multibyte):
    """--max-output-chars bounds a reply's size when the line cap is raised or
    lifted, on the pipe and on the Unicode-log path alike."""
    monkeypatch.setattr(debug_session, "_acp_is_multibyte", lambda: multibyte)
    session, _ = make_session(max_output_lines=0, max_output_chars=FLOOD_100_CHARS)
    assert session._log_active is multibyte

    assert len(session.send_command(".flood 100", timeout=20)) == 100
    output = session.send_command(".flood 5000", timeout=20)

    assert len(output) == 101
    assert output[-2] == "flood line 99"
    assert output[-1] == f"... output truncated at {FLOOD_100_CHARS} characters ..."
    # The cap is per reply, and the session stays in step.
    assert session.send_command("r rip") == ["OUT:r rip"]


def test_the_line_cap_still_applies_under_a_character_cap(make_session):
    session, _ = make_session(max_output_lines=50, max_output_chars=FLOOD_100_CHARS)

    output = session.send_command(".flood 200", timeout=20)

    assert len(output) == 51
    assert output[-1] == "... output truncated at 50 lines ..."


def test_the_character_cap_holds_on_the_exit_tail(make_session):
    session, proc = make_session(max_output_lines=0, max_output_chars=25)
    proc.exit_with(*(f"exit tail {i}" for i in range(6)))
    session.reader_thread.join(timeout=2)

    assert session._take_output() == ["exit tail 0", "exit tail 1",
                                      "... output truncated at 25 characters ..."]


def test_the_unicode_log_path_bounds_a_single_line(make_session, monkeypatch):
    monkeypatch.setattr(debug_session, "_acp_is_multibyte", lambda: True)
    session, proc = make_session(max_output_lines=0)
    long_line = "x" * (debug_session.MAX_RETAINED_LINE_CHARS + 1000)

    output = session.send_command(long_line, timeout=20)

    assert len(output) == 1
    assert output[0].endswith("line truncated at 16384 characters ...")
    assert len(output[0]) < debug_session.MAX_RETAINED_LINE_CHARS + 200


def test_a_single_enormous_line_is_bounded(make_session):
    """One unterminated line could hold the whole output on its own."""
    session, proc = make_session()
    proc._out.put("x" * (debug_session.MAX_RETAINED_LINE_CHARS + 1000))

    output = session.send_command("r rip", timeout=20)

    long_lines = [line for line in output if line.startswith("x")]
    assert long_lines, "the long line was dropped entirely"
    assert "line truncated" in long_lines[0]
    assert len(long_lines[0]) < debug_session.MAX_RETAINED_LINE_CHARS + 200


def _log_lines(path):
    with open(path, encoding="utf-8") as handle:
        # Drop the HH:MM:SS stamp each line carries.
        return [line.rstrip("\n").split(" ", 1)[1] for line in handle]


def test_the_session_log_records_output_but_not_markers(make_session, tmp_path):
    log = tmp_path / "cdb-00000000.log"
    session, proc = make_session(session_log_path=str(log))
    assert session.send_command("r rip") == ["OUT:r rip"]
    session.shutdown()

    lines = _log_lines(log)
    assert "OUT:r rip" in lines
    assert not any(debug_session.MARKER_BASE in line for line in lines)


def test_a_failed_log_write_ends_the_log_not_the_session(make_session, tmp_path):
    """The log is a side record. A full disk used to kill the reader, which
    then reported a healthy debugger as exited."""
    session, proc = make_session(session_log_path=str(tmp_path / "x.log"))

    class FullDisk:
        def write(self, text):
            raise OSError(28, "No space left on device")

        def close(self):
            pass

    session._session_log = FullDisk()
    assert session.send_command("r rip") == ["OUT:r rip"]
    assert session._session_log is None
    assert session.send_command("k") == ["OUT:k"]


def test_the_session_log_stops_at_its_size_limit(make_session, monkeypatch, tmp_path):
    monkeypatch.setattr(debug_session, "MAX_SESSION_LOG_CHARS", 200)
    log = tmp_path / "x.log"
    session, proc = make_session(session_log_path=str(log))
    session.send_command(".flood 50")
    assert session._session_log is None
    assert session.send_command("k") == ["OUT:k"]  # still a working session
    session.shutdown()

    text = log.read_text(encoding="utf-8")
    assert len(text) < 300
    assert text.rstrip().endswith("... log stopped at 0 MiB ...")
    assert "OUT:k" not in text


def test_an_unwritable_log_fails_the_open_before_the_debugger_starts(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(debug_session.subprocess, "Popen", lambda *a, **k: started.append(1))
    with pytest.raises(DebuggerError, match="Cannot write the debugger log"):
        _Session(
            debugger_path="fake", launch_args=["fake"], timeout=5, verbose=False,
            session_log_path=str(tmp_path / "missing-dir" / "x.log"),
        )
    assert not started
