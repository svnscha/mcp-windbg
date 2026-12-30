"""Shared machinery for driving a CDB/KD debugger subprocess.

Both the user-mode debugger (``cdb.exe``, see :mod:`cdb_session`) and the kernel
debugger (``kd.exe``, see :mod:`kd_session`) talk to their process the same way:
launch it on a pipe, read its stdout on a background thread, and detect when a
command has finished by echoing a unique marker after it. That protocol lives
here once; the two session types only differ in how they are launched and how
they reach their first prompt.

Two robustness properties this base guarantees:

- **Per-command markers.** Every command echoes ``COMMAND_COMPLETED_MARKER_<n>``
  with a monotonic ``<n>``. The reader only completes on the marker the current
  command is waiting for, so a slow command whose output arrives late can never
  be mistaken for the next command's completion.
- **Cancel-on-timeout.** When a command outruns its timeout the debugger is
  still busy executing it, on a live target and on a static dump alike: a
  ``!process 0 7`` over a kernel dump runs for minutes, and every command sent
  after it queues behind it. We send CTRL+BREAK to cancel it, drain to the
  pending marker, and only then report the timeout, leaving the session
  resynchronized instead of wedged. If the cancel does not resync, the session
  has lost its place in the output and is closed rather than left to return one
  command's output as another's.
- **Go-class commands do not use the marker at all.** ``g`` and its relatives
  hand the CPU back to the target, and the debugger stops reading stdin until
  the target stops again. Marking them would queue an ``.echo`` the debugger
  cannot answer, so the command would "time out" and the resulting CTRL+BREAK
  would halt the target we just released. They are written bare instead, and
  ``wait_for_break`` picks up whatever the target prints when it does stop.
- **Exit is noticed, not timed out.** When the debugger process exits (``q``, a
  failed ``-remote``/``-k`` connect, cdb itself crashing), the reader sees EOF
  and wakes whoever is waiting, who reports the exit status and the debugger's
  last output instead of sitting out the timeout and blaming the command.
"""

from __future__ import annotations

import locale
import os
import re
import signal
import subprocess
import tempfile
import sys
import threading
import time
import uuid
from typing import List, Optional, Tuple

# Detects a CDB/KD prompt line such as ``0:000>`` or ``3: kd>``.
PROMPT_REGEX = re.compile(r"^\d+:.*>\s*$")

# Base text of the per-command completion marker. A per-session random nonce and
# a monotonic sequence number are appended, so each command waits for a marker
# that is distinct both within this session and across any other client sharing
# the same debug server.
MARKER_BASE = "COMMAND_COMPLETED_MARKER"

# How long a tree kill may take before shutdown gives up on it and moves on.
TERMINATE_TIMEOUT = 10

# What a single command may retain. A runaway command can print without
# end, and the reader kept every line: MAX_PARTIAL_OUTPUT_* only ever
# bounded the diagnostic snapshot, not the output actually stored. The
# transport keeps being drained past these, so markers still land.
# MAX_RETAINED_LINES is the default of --max-output-lines, which a server
# whose commands print more than that on purpose (`lm kv` on a kernel dump)
# raises, or sets to 0 for no line cap. The per-line bound is fixed.
MAX_RETAINED_LINES = 2000
MAX_RETAINED_LINE_CHARS = 16384
# The default of --max-output-chars: no cap on a reply's total size beyond
# the line and per-line bounds. A server that raises or lifts the line cap
# sets one to keep a reply's size bounded all the same.
MAX_RETAINED_CHARS = 0

# Where a session log stops growing. A noisy kernel target prints without
# end, and the log is meant to be read back, so it ends with a notice here
# rather than filling the disk.
MAX_SESSION_LOG_CHARS = 64 * 1024 * 1024

# How many abandoned markers to remember for the Unicode log. One whose
# command never answers stays at the head, so without a bound the list would
# grow with every timeout; past this the oldest is dropped and its segment is
# left for the ordinary marker search to step over.
MAX_ABANDONED_LOG_MARKERS = 8

# A runaway debugger command can produce output indefinitely. Keep timeout
# diagnostics useful without turning the error itself into another unbounded
# response.
MAX_PARTIAL_OUTPUT_LINES = 2000
MAX_PARTIAL_OUTPUT_CHARS = 64 * 1024

# How long ``wait_for_break`` blocks by default. Waiting on a resumed target is
# open-ended by nature - you are waiting for a bugcheck or a breakpoint - so this
# is deliberately unrelated to the per-command timeout.
DEFAULT_WAIT_FOR_BREAK_TIMEOUT = 300

# How long _break_in_and_resync waits for a target it believes is running to
# answer on its own before resorting to CTRL+BREAK. Only ever paid after a
# go-class command, and only when the target really is still going.
BREAK_IN_PROBE_TIMEOUT = 2

# How long a go-class command waits to see whether the debugger consumed it.
# Until it has, the debugger is still sitting at its prompt with our ``g`` in
# its input queue, and a CTRL+BREAK meant for the running target is answered by
# that prompt instead - the break is swallowed and whoever sent it then waits
# out a full timeout on a target nothing is going to stop. Reporting the resume
# only once it has demonstrably taken effect closes that window. Measured
# against a live KDNET target the debugger consumes it within ~50ms; the rest is
# headroom for a loaded link.
RESUME_CONFIRM_TIMEOUT = 0.5

# How long a closing -remote client lets a ``g`` reach the server before it
# exits with CTRL+B. The client quits on CTRL+B at once, dropping a ``g`` still
# in its input: measured against cdb 10.0.28000 on localhost, a ``g`` written
# together with CTRL+B was lost, while 0.2s was enough. The rest is headroom
# for a remote link.
REMOTE_RESUME_SETTLE = 1.0

# How many of the debugger's final output lines an exit error carries.
_EXIT_TAIL_LINES = 20


class DebuggerError(Exception):
    """Raised for any debugger session failure (launch, timeout, I/O)."""

    def __init__(self, message: str, *, partial_output: Optional[List[str]] = None):
        super().__init__(message)
        self.partial_output = list(partial_output or [])


class DebuggerExitedError(DebuggerError):
    """The debugger process exited; the session cannot be used again."""


class _ReleaseOnExit:
    """Context manager that releases an already-acquired lock on exit."""

    def __init__(self, lock, before_release=None):
        self._lock = lock
        self._before_release = before_release

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        if self._before_release is not None:
            self._before_release()
        self._lock.release()
        return False


#: The ``_exclusive`` activity of ``wait_for_break``, which gets its own advice.
WAIT_FOR_BREAK_ACTIVITY = "wait_for_break"


def _describe_command(command: str, limit: int = 80) -> str:
    """Quote *command* for a busy message, on one line and cut to *limit* chars."""
    flat = " ".join(command.split())
    if len(flat) > limit:
        flat = flat[: limit - 3] + "..."
    return f"'{flat}'"


def _format_elapsed(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds} s"
    return f"{seconds // 60} min"


def build_debugger_args(
    debugger_path: str,
    dump_path: Optional[str] = None,
    remote_connection: Optional[str] = None,
    kernel_connection: Optional[str] = None,
    symbols_path: Optional[str] = None,
    additional_args: Optional[List[str]] = None,
) -> List[str]:
    """Assemble the debugger command line for a session.

    Exactly one of ``dump_path``, ``remote_connection``, or ``kernel_connection``
    selects how the debugger attaches:

    - ``dump_path`` opens a crash dump with ``-z``.
    - ``remote_connection`` attaches a user-mode debugger *client* to an existing
      debug *server* with ``-remote`` (e.g. ``tcp:Port=5005,Server=host``).
    - ``kernel_connection`` attaches to a kernel target with ``-k`` (KDNET
      ``net:port=,key=``, named pipe ``com:pipe,port=\\\\.\\pipe\\name,...``, or
      serial ``com:port=COM1,baud=115200``).

    ``-remote`` and ``-k`` are different mechanisms: ``-remote`` cannot drive a
    kernel cable and ``-k`` cannot drive a user-mode debug server.
    """
    args = [debugger_path]

    if dump_path:
        args.extend(["-z", dump_path])
    elif remote_connection:
        args.extend(["-remote", remote_connection])
    elif kernel_connection:
        args.extend(["-k", kernel_connection])

    if symbols_path:
        args.extend(["-y", symbols_path])

    if additional_args:
        args.extend(additional_args)

    return args


def find_executable(paths: List[str], custom_path: Optional[str] = None) -> Optional[str]:
    """Return the first existing path (custom first, then the defaults)."""
    if custom_path and os.path.isfile(custom_path):
        return custom_path
    for path in paths:
        if os.path.isfile(path):
            return path
    return None


def _debugger_output_encoding() -> str:
    """The code page cdb/kd write their output in - the process ANSI code page,
    which ``locale.getencoding`` reports (``getpreferredencoding`` on 3.10)."""
    if hasattr(locale, "getencoding"):
        return locale.getencoding()
    return locale.getpreferredencoding(False)


# A prompt at the head of a logged line: ``0:000> ``, ``0: kd> ``, ``1:001:x86> ``,
# the local-kernel ``lkd> ``/``kd> `` forms, and the remote form that carries a
# ``[server (tcp ...)]`` banner first. In the Unicode log these prefix the
# command echo and the .echo marker line; the debugger's own output lines never
# start with one.
_LOGGED_PROMPT = re.compile(r"^(?:\[.*\]\s*)?(?:\d+:[^>]*|l?kd)>")


def _acp_is_multibyte() -> bool:
    """True when this machine's ANSI code page is multibyte (DBCS or UTF-8).

    That is exactly when the debugger truncates its text output over a pipe, so
    it is the gate for reading output from the Unicode log instead. Uses
    ``GetCPInfo(GetACP()).MaxCharSize`` - 1 for a single-byte page such as
    Western 1252, greater for 932/936/949/950/65001. False where the call is
    unavailable, so a single-byte or non-Windows host keeps the pipe path.
    """
    try:
        import ctypes

        class _CPINFO(ctypes.Structure):
            _fields_ = [
                ("MaxCharSize", ctypes.c_uint),
                ("DefaultChar", ctypes.c_char * 2),
                ("LeadByte", ctypes.c_char * 12),
            ]

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        info = _CPINFO()
        if kernel32.GetCPInfo(kernel32.GetACP(), ctypes.byref(info)):
            return info.MaxCharSize > 1
    except Exception:
        pass
    return False


def _extract_log_output(segment: str) -> List[str]:
    """The debugger's own output lines from one command's Unicode-log segment.

    The segment runs from just after the previous command's marker up to (not
    including) the line that echoes this command's ``.echo <marker>``. Its first
    line is the echo of the command itself; both it and any other prompt-prefixed
    line are the transcript's scaffolding, not output, and are dropped. Leading
    and trailing blank lines (a bare prompt writes one) are trimmed so a command
    that prints nothing yields ``[]``, as the pipe path does.
    """
    lines = [ln.rstrip("\r") for ln in segment.split("\n")]
    kept = [ln for ln in lines if not _LOGGED_PROMPT.match(ln)]
    while kept and kept[0] == "":
        kept.pop(0)
    while kept and kept[-1] == "":
        kept.pop()
    return kept


def _cap_output(lines: List[str], max_lines: int, max_chars: int = 0) -> List[str]:
    """*lines* cut at *max_lines* lines or *max_chars* characters, with a notice.

    The characters counted are the lines' own, without line breaks, as the
    reader counts them. 0 is no cap, for either.
    """
    kept: List[str] = []
    chars = 0
    for line in lines:
        if max_lines and len(kept) == max_lines:
            kept.append(f"... output truncated at {max_lines} lines ...")
            break
        if max_chars and chars + len(line) > max_chars:
            kept.append(f"... output truncated at {max_chars} characters ...")
            break
        kept.append(line)
        chars += len(line)
    return kept


def _bound_output(lines: List[str], max_lines: int, max_chars: int = 0) -> List[str]:
    """*lines* held to the same bounds the reader applies to pipe output.

    The Unicode log path returns the log's own lines rather than the reader's
    capped buffer, so without this --max-output-lines, --max-output-chars and
    the per-line limit would not hold on a multibyte code page. ``max_lines``
    or ``max_chars`` 0 is no cap.
    """
    bounded = [
        line[:MAX_RETAINED_LINE_CHARS]
        + f" ... line truncated at {MAX_RETAINED_LINE_CHARS} characters ..."
        if len(line) > MAX_RETAINED_LINE_CHARS
        else line
        for line in (lines if not max_lines else lines[: max_lines + 1])
    ]
    return _cap_output(bounded, max_lines, max_chars)


class DebuggerSession:
    """A debugger subprocess plus the marker protocol used to drive it.

    Subclasses set ``is_live_session`` and provide their launch arguments and a
    ``_startup`` that reaches the first prompt. Everything else - the reader
    thread, ``send_command``, timeout handling, and shutdown - is shared.
    """

    #: Whether this attaches to a running target (remote/kernel) rather than a
    #: static dump. Live sessions get their own process group (so CTRL+BREAK can
    #: break in) and are detached with CTRL+B instead of quit with ``q``.
    is_live_session: bool = False

    #: Whether closing this session should let a stopped target run again. Only
    #: live sessions have anything to resume; a dump ignores it. None leaves the
    #: target as the session found it: resumed if it was running when the
    #: client attached, stopped otherwise. Closing never stops a running target.
    resume_on_close: Optional[bool] = None

    #: Whether this session's debug engine is our own subprocess (a dump or a
    #: kernel target on the wire), rather than a remote server we are only a
    #: client of. The Unicode-log transport needs the engine local, since it
    #: opens and reads a log file on this machine. A -remote client sets False.
    _engine_is_local: bool = True

    def __init__(
        self,
        *,
        debugger_path: str,
        launch_args: List[str],
        timeout: int,
        verbose: bool,
        session_log_path: Optional[str] = None,
        max_output_lines: Optional[int] = None,
        max_output_chars: Optional[int] = None,
    ):
        self.debugger_path = debugger_path
        self.timeout = timeout
        self.verbose = verbose
        #: How many lines one command may retain (--max-output-lines). None is
        #: the default, 0 is no line cap. Set before the reader thread starts.
        self.max_output_lines = (
            MAX_RETAINED_LINES if max_output_lines is None else max_output_lines
        )
        #: How many characters one command may retain (--max-output-chars),
        #: line breaks not counted. None is the default, 0 is no cap.
        self.max_output_chars = (
            MAX_RETAINED_CHARS if max_output_chars is None else max_output_chars
        )

        #: Every line the debugger prints, appended as it arrives, when the
        #: server was started with a log folder. Opened before the debugger, so
        #: a log that cannot be written fails the open instead of leaking it.
        #: Line buffered, so a tail of the file sees each line at once.
        self._session_log = None
        self._session_log_chars = 0
        if session_log_path:
            try:
                self._session_log = open(
                    session_log_path, "a", encoding="utf-8", errors="replace", buffering=1
                )
            except OSError as e:
                raise DebuggerError(f"Cannot write the debugger log {session_log_path}: {e}")

        self.output_lines: List[str] = []
        #: The reader's current command buffer. It is published under the same
        #: lock as marker state so a timeout can retain output before the marker
        #: arrives, even though the reader owns the list itself.
        self._reader_buffer: Optional[List[str]] = None
        self.lock = threading.Lock()
        #: Serializes whole operations on the debugger's stdin. ``self.lock``
        #: only guards individual field writes; it cannot make "install a
        #: marker, wait for it, take the output" atomic, and since
        #: ``wait_for_break`` parks for minutes on a worker thread there is
        #: real overlap to guard against. ``send_ctrl_break`` deliberately does
        #: not take it - it is the escape hatch from a long wait.
        self._io_lock = threading.RLock()
        #: What holds ``_io_lock`` and since when (``time.monotonic()``), so a
        #: refused caller is told what it is waiting on. Only the outermost
        #: ``_exclusive`` sets it; the lock is reentrant.
        self._busy_with: Optional[Tuple[str, float]] = None
        self.ready_event = threading.Event()
        self._marker_seq = 0
        #: Random per session, so a marker from one session can never
        #: complete a command in another. Several clients on one shared
        #: -remote debug server see each other's output, and a plain
        #: counter restarts at 1 in every one of them.
        self._marker_nonce = uuid.uuid4().hex
        self._expected_marker: Optional[str] = None
        #: True between a go-class command and the next break-in. While set, the
        #: debugger is not reading its input, so the marker protocol is unusable.
        self._target_running = False
        #: Whether the target was running when the client attached, which is
        #: the state a default close restores.
        self._found_running = False
        #: Set by shutdown so a parked wait stops rather than outliving the session.
        self._closing = False
        #: Set by the reader at EOF: the debugger is gone and no marker can land.
        self._debugger_exited = False

        try:
            # Every session gets its own process group, so a CTRL+BREAK can
            # be aimed at it alone: a live session to break into the target,
            # a dump session to cancel a command that outran its timeout.
            creationflags = (
                subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            )
            self.process: Optional[subprocess.Popen] = subprocess.Popen(
                launch_args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                # cdb/kd write output in the process ANSI code page (GetACP),
                # regardless of PYTHONUTF8; decode with the same one, and never
                # strictly, so a byte a multibyte code page split across reads
                # cannot raise in the reader thread and wedge the session.
                encoding=_debugger_output_encoding(),
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
        except Exception as e:  # pragma: no cover - Popen rarely fails once the exe is located
            raise DebuggerError(f"Failed to start debugger process: {e}")

        #: Unicode-log content channel (see _enable_unicode_log). Inactive until
        #: the log is open, and only ever opened on a multibyte code page.
        self._log_path: Optional[str] = None
        self._log_offset = 0
        self._log_active = False
        #: Markers of commands abandoned on a timeout, oldest first. Their
        #: segments sit in the log ahead of the next command's, so the next
        #: log read skips each one once it has landed. Bounded: a marker
        #: whose command never answers would otherwise sit at the head
        #: forever and the list would grow with every timeout.
        self._abandoned_log_markers: List[str] = []

        self.reader_thread = threading.Thread(target=self._read_output, daemon=True)
        self.reader_thread.start()

        self._startup()
        self._enable_unicode_log()

    @property
    def target_running(self) -> bool:
        """Whether the target has the CPU as far as this session knows: resumed
        by a go-class command, or found running when the client attached."""
        return self._target_running

    # -- Subclass hooks ---------------------------------------------------

    def _startup(self) -> None:
        """Reach the first usable prompt. Overridden by kernel sessions."""
        try:
            self._wait_for_prompt(self.timeout)
        except DebuggerExitedError:
            self.shutdown()
            raise
        except DebuggerError:
            self.shutdown()
            raise DebuggerError("Debugger initialization timed out")

    def _on_output_line(self, line: str) -> None:
        """Called (under ``self.lock``) for every output line. Kernel uses it
        to notice the ``Connected to target`` banner."""

    def _on_debugger_exit(self) -> None:
        """Called by the reader once the debugger's output ends. Kernel uses it
        to stop waiting for a connect banner that can no longer come."""

    # -- Reader thread ----------------------------------------------------

    def _read_output(self) -> None:
        if not self.process or not self.process.stdout:
            return

        buffer: List[str] = []
        max_lines = self.max_output_lines
        max_chars = self.max_output_chars
        # Characters retained in buffer, and whether the character cap cut it.
        # Both start over with each reply: an empty buffer is a new one, or
        # one cleared from outside the reader.
        retained_chars, chars_cut = 0, False
        with self.lock:
            self._reader_buffer = buffer
        try:
            for line in self.process.stdout:
                line = line.rstrip()
                if MARKER_BASE not in line:
                    self._write_session_log(line)
                if self.verbose:
                    # stderr: on the stdio transport stdout carries the
                    # JSON-RPC stream and nothing else may go there.
                    print(f"DBG > {line}", file=sys.stderr)

                with self.lock:
                    if MARKER_BASE in line:
                        # A marker line is ours, never the target's. Either it is
                        # the one being waited on, or it is an earlier marker we
                        # abandoned on a timeout - which must not be published as
                        # if the debugger had printed it.
                        self._on_output_line(line)
                        if self._expected_marker and line.rstrip().endswith(
                            self._expected_marker
                        ):
                            self.output_lines = buffer
                            buffer = []
                            self._reader_buffer = buffer
                            self._expected_marker = None
                            self.ready_event.set()
                        elif not self.is_live_session:
                            # A dump has nothing printing on its own, so
                            # whatever preceded an abandoned marker is the
                            # abandoned command's late output. Left in the
                            # buffer it would lead the next command's reply.
                            # A live target's stop banner can precede a
                            # stray probe marker and has to survive, so
                            # this is dump-only.
                            buffer = []
                            self._reader_buffer = buffer
                        continue
                    if len(line) > MAX_RETAINED_LINE_CHARS:
                        line = (
                            line[:MAX_RETAINED_LINE_CHARS]
                            + f" ... line truncated at "
                            f"{MAX_RETAINED_LINE_CHARS} characters ..."
                        )
                    if not buffer:
                        retained_chars, chars_cut = 0, False
                    # Each cap says so once, then the reader keeps draining so
                    # the marker still completes the command.
                    if chars_cut or (max_lines and len(buffer) > max_lines):
                        pass
                    elif max_lines and len(buffer) == max_lines:
                        buffer.append(
                            f"... output truncated at "
                            f"{max_lines} lines ..."
                        )
                    elif max_chars and retained_chars + len(line) > max_chars:
                        buffer.append(
                            f"... output truncated at "
                            f"{max_chars} characters ..."
                        )
                        chars_cut = True
                    else:
                        buffer.append(line)
                        retained_chars += len(line)
                    self._on_output_line(line)
        except (IOError, ValueError, AttributeError) as e:
            if self.verbose:
                print(f"Debugger output reader error: {e}", file=sys.stderr)
        finally:
            # Publish what the debugger printed last - often the only record of
            # why it exited - and wake any waiter rather than let it time out.
            with self.lock:
                self._debugger_exited = True
                # The waiter may not have taken a reply published by its marker.
                self.output_lines.extend(buffer)
                self.output_lines[:] = _cap_output(self.output_lines, max_lines, max_chars)
            self._close_session_log()
            self._on_debugger_exit()
            self.ready_event.set()

    def _write_session_log(self, line: str) -> None:
        """Append one debugger line to the session log, if there is one.

        Only the reader writes, so no lock. A failed write ends the log, never
        the session: the log is a side record, and the reader stopping would
        report a healthy debugger as exited.
        """
        if self._session_log is None:
            return
        try:
            text = f"{time.strftime('%H:%M:%S')} {line}\n"
            if self._session_log_chars + len(text) > MAX_SESSION_LOG_CHARS:
                self._session_log.write(
                    f"... log stopped at {MAX_SESSION_LOG_CHARS // (1024 * 1024)} MiB ...\n"
                )
                self._close_session_log()
                return
            self._session_log.write(text)
            self._session_log_chars += len(text)
        except (OSError, ValueError):
            self._close_session_log()

    def _close_session_log(self) -> None:
        log, self._session_log = self._session_log, None
        if log is not None:
            try:
                log.close()
            except OSError:
                pass

    def _exited_message(self, doing: str, tail: List[str]) -> str:
        process = self.process
        code = None
        if process is not None:
            try:
                code = process.wait(timeout=2)
            except Exception:
                code = process.poll()
        if code is None:
            status = ""
        elif code == 0:
            status = " (exit code 0)"
        else:
            # Windows exit codes are often NTSTATUS values, e.g. 0xC0000005.
            status = f" (exit code 0x{code & 0xFFFFFFFF:08X})"
        message = f"Debugger process exited{status} {doing}."
        if tail:
            message += "\nLast debugger output:\n" + "\n".join(tail[-_EXIT_TAIL_LINES:])
        return message

    def _raise_if_exited(self, doing: str) -> None:
        """Raise DebuggerExitedError if the debugger exited with the current
        marker still pending - i.e. it can never land."""
        with self.lock:
            if not self._debugger_exited or self._expected_marker is None:
                return
            self._expected_marker = None
            tail, self.output_lines = self.output_lines, []
        raise DebuggerExitedError(self._exited_message(doing, tail))

    def _write_input(self, text: str, doing: str, failure: str) -> None:
        """Write to the debugger's stdin, reporting an exit rather than a bare
        I/O error when the write failed because the process is gone."""
        try:
            self.process.stdin.write(text)
            self.process.stdin.flush()
        except (IOError, ValueError, AttributeError) as e:
            self.reader_thread.join(timeout=1)  # let the reader observe EOF
            self._raise_if_exited(doing)
            raise DebuggerError(f"{failure}: {e}")

    # -- Command protocol -------------------------------------------------

    def _next_marker(self) -> str:
        self._marker_seq += 1
        return f"{MARKER_BASE}_{self._marker_nonce}_{self._marker_seq}"

    def _take_output(self) -> List[str]:
        """Detach and return whatever the reader has published."""
        with self.lock:
            result = self.output_lines.copy()
            self.output_lines = []
        return result

    def _snapshot_partial_output(self) -> List[str]:
        """Return bounded output read before the current marker arrived."""
        with self.lock:
            lines = list(self._reader_buffer or [])

        bounded: List[str] = []
        char_count = 0
        truncated = False
        for line in lines:
            if len(bounded) >= MAX_PARTIAL_OUTPUT_LINES:
                truncated = True
                break
            remaining = MAX_PARTIAL_OUTPUT_CHARS - char_count
            if remaining <= 0:
                truncated = True
                break
            if len(line) + 1 > remaining:
                bounded.append(line[: max(0, remaining - 1)])
                truncated = True
                break
            bounded.append(line)
            char_count += len(line) + 1

        if truncated:
            bounded.append(
                "[partial output truncated; increase the command timeout or inspect the target directly]"
            )
        return bounded

    def _abandon_marker(self) -> bool:
        """Give up on the marker currently being waited for.

        Returns True if the marker in fact landed in the moment between the
        deadline expiring and this call - in which case nothing was discarded
        and the caller should treat its operation as having succeeded. The check
        runs under ``self.lock``, which the reader also holds while it publishes,
        so there is no window where a bugcheck banner can be thrown away for
        having arrived a microsecond late.

        Otherwise the ``.echo`` stays queued in the debugger and will print
        whenever it finally gets read; the reader drops stray markers, so it goes
        nowhere. What matters is that no later wait inherits this one's
        half-finished state.
        """
        with self.lock:
            if self._expected_marker is None and self.ready_event.is_set():
                return True
            self._expected_marker = None
            self.output_lines = []
        self.ready_event.clear()
        return False

    def _exclusive(self, activity: str):
        """Acquire the session's I/O lock, or explain why the session is busy.

        Never waits: queued operations on a busy session would occupy debugger
        workers needed by other sessions. ``send_ctrl_break`` remains available
        without acquiring this lock.

        *activity* says what the caller is about to do, and a caller refused
        meanwhile is told it, with how long it has been running. The common case
        is a slow command whose client stopped waiting: it keeps running on its
        worker thread and holds the session until it finishes.
        """
        if not self._io_lock.acquire(blocking=False):
            raise DebuggerError(self._busy_message())
        outermost = self._busy_with is None
        if outermost:
            self._busy_with = (activity, time.monotonic())
        return _ReleaseOnExit(self._io_lock, self._clear_busy if outermost else None)

    def _clear_busy(self) -> None:
        self._busy_with = None

    def _busy_message(self) -> str:
        busy_with = self._busy_with
        if busy_with is None:  # released in the meantime
            return "This session is busy with another operation. Retry the call."
        activity, since = busy_with
        elapsed = _format_elapsed(time.monotonic() - since)
        if activity == WAIT_FOR_BREAK_ACTIVITY:
            return (
                f"This session is busy waiting for the target to stop (wait_for_break, "
                f"started {elapsed} ago). Use send_ctrl_break to stop the target, which "
                f"ends the wait."
            )
        return (
            f"This session is busy running {activity} (started {elapsed} ago). If a "
            f"client stopped waiting for it, it is still running here. Wait for it to "
            f"finish and retry, or use send_ctrl_break to interrupt it."
        )

    def _wait_for_prompt(self, timeout: Optional[int] = None) -> None:
        """Send a bare marker and wait for it, proving the prompt is ready."""
        marker = self._next_marker()
        self.ready_event.clear()
        with self.lock:
            self._expected_marker = marker
        doing = "before reaching a prompt"
        self._raise_if_exited(doing)
        self._write_input(f".echo {marker}\n", doing, "Failed to communicate with debugger")

        landed = self.ready_event.wait(timeout or self.timeout)
        self._raise_if_exited(doing)
        if not landed:
            raise DebuggerError("Timed out waiting for debugger prompt")

    #: Commands that hand the target back its CPU and do not return to a prompt
    #: on their own. The debugger stops reading stdin until the target stops
    #: again, so the marker protocol cannot be used for these: the ``.echo``
    #: would sit unread in the input queue, ``send_command`` would hit its
    #: timeout, and the CTRL+BREAK that timeout fires would halt the very target
    #: the command just released.
    #:
    #: The step family (``p``, ``t``, ``pa``, ``ta``, ``pt``, ``tt`` ...) is
    #: deliberately absent. Those execute one instruction or source line and come
    #: straight back to the prompt, so the normal marker round-trip is both
    #: correct and necessary - classifying them as go-class would swallow their
    #: output and leave the session wrongly believing the target is running.
    #:
    #: Not modelled: a go buried in a brace body, as in
    #: ``.if (@eax==0) { g }``. Those still take the marker path and hit the
    #: original timeout-then-CTRL+BREAK behaviour. Scripted control flow is rare
    #: from a tool caller, and parsing it properly means parsing the debugger's
    #: whole expression syntax; write the ``g`` as its own command instead.
    _GO_COMMANDS = frozenset({"g", "gh", "gn", "gN", "gc", "gu"})

    #: Leading thread/process qualifier, as in ``~0 g``, ``~*g``, ``|1s``.
    _THREAD_QUALIFIER = re.compile(r"^[~|][0-9*.#]*\s*")

    @staticmethod
    def _split_segments(command: str) -> List[str]:
        """Split a command line on ``;``, respecting double-quoted strings.

        ``bp nt!NtCreateFile ".echo hit; g"`` is one command that sets a
        breakpoint, not two of which the second resumes the target - the ``; g``
        lives inside the breakpoint's own command string and runs later, if ever.
        """
        segments, current, in_quotes = [], [], False
        for char in command:
            if char == '"':
                in_quotes = not in_quotes
                current.append(char)
            elif char == ";" and not in_quotes:
                segments.append("".join(current))
                current = []
            else:
                current.append(char)
        segments.append("".join(current))
        return segments

    @classmethod
    def _go_segment_index(cls, command: str) -> Optional[int]:
        """Index of the first segment that hands the CPU back, or None.

        Recognizes the qualified forms a caller actually writes, not just a bare
        ``g``: ``g 0x7ffb1234``, ``~0 g``, ``~*g``.
        """
        for index, segment in enumerate(cls._split_segments(command)):
            segment = cls._THREAD_QUALIFIER.sub("", segment.strip())
            head = segment.split()[:1]
            if head and head[0] in cls._GO_COMMANDS:
                return index
        return None

    @classmethod
    def _is_go_command(cls, command: str) -> bool:
        """True if *command* hands the CPU back to the target."""
        return cls._go_segment_index(command) is not None

    def send_command(self, command: str, timeout: Optional[int] = None) -> List[str]:
        """Send a command and return its output lines.

        On a live session, a command that outruns ``timeout`` is aborted with
        CTRL+BREAK and the session is resynchronized before the timeout is
        reported, so the next command starts from a clean prompt.

        Go-class commands on a live session are fire-and-forget: they are written
        without a marker and return immediately, leaving the target running. Use
        :meth:`wait_for_break` to block until it stops, or :meth:`send_ctrl_break`
        to halt it. Issuing an ordinary command while the target runs breaks in
        first, so callers never have to sequence that themselves.

        Raises:
            DebuggerError: if the process is gone, I/O fails, or the command
                times out.
        """
        if not self.process:
            raise DebuggerError("Debugger process is not running")
        if self._debugger_exited:
            raise DebuggerExitedError(
                "Debugger process has exited; this session can no longer be used. "
                "Close it and open a new one."
            )

        cmd_timeout = timeout or self.timeout

        with self._exclusive(_describe_command(command)):
            if self.is_live_session:
                go_at = self._go_segment_index(command)
                if go_at is not None:
                    return self._run_then_resume(command, go_at, cmd_timeout)

            # Anything the target printed on the way to stopping - a bugcheck
            # banner, a breakpoint report - is why it stopped, so it leads the
            # output rather than being dropped on the floor.
            preamble = self._break_in_and_resync() if self._target_running else []
            return preamble + self._send_marked(command, cmd_timeout, preamble)

    def _send_marked(
        self, command: str, cmd_timeout: int, preamble: Optional[List[str]] = None
    ) -> List[str]:
        """Write *command* with a completion marker and return its output."""
        marker = self._next_marker()
        self.ready_event.clear()
        with self.lock:
            self.output_lines = []
            self._expected_marker = marker
        doing = f"while running '{command}'"
        self._raise_if_exited(doing)
        self._write_input(f"{command}\n.echo {marker}\n", doing, "Failed to send command")

        landed = self.ready_event.wait(cmd_timeout)
        if self._closing:
            raise DebuggerError("Session was closed while the command was running")
        self._raise_if_exited(doing)
        if not landed and not self._marker_landed():
            partial_output = self._snapshot_partial_output()
            if self._log_active:
                # Before the abort, which queues a marker behind this one.
                self._abandoned_log_markers.append(marker)
                del self._abandoned_log_markers[:-MAX_ABANDONED_LOG_MARKERS]
            resynced = self._abort_running_command()
            if resynced:
                detail = ""
            elif self.is_live_session:
                # A live target can still be rescued by hand, since
                # send_ctrl_break accepts it, so the session is left open.
                detail = " (session may need a manual break-in)"
            else:
                # A dump offers no way back: send_ctrl_break rejects a dump
                # session, and output still to come cannot be attributed to the
                # command that produced it. Closing beats both leaving a wedged
                # session behind and returning one command's output as another's.
                detail = (
                    " (the session lost synchronization and was closed;"
                    " open a new one)"
                )
                self.shutdown()
            # The break-in output is the only record of why the target stopped
            # and would otherwise die with this exception, so it rides along.
            lost = (
                "\nThe target had stopped with:\n" + "\n".join(preamble)
                if preamble
                else ""
            )
            partial = (
                "\nPartial output before timeout:\n" + "\n".join(partial_output)
                if partial_output
                else ""
            )
            raise DebuggerError(
                f"Command timed out after {cmd_timeout} seconds: {command}{detail}{lost}{partial}",
                partial_output=partial_output,
            )

        pipe_output = self._take_output()
        if self._log_active:
            # The pipe truncates multibyte output; the log does not. Prefer the
            # log segment for this command, falling back to the pipe if the log
            # has not caught up (it always should, the marker just landed).
            logged = self._read_log_segment(marker)
            if logged is not None:
                return _bound_output(logged, self.max_output_lines, self.max_output_chars)
        return pipe_output

    # -- Unicode log content channel --------------------------------------

    def _enable_unicode_log(self) -> None:
        """On a multibyte code page, mirror output to a UTF-16 log and read
        command output from it instead of the truncating ANSI pipe.

        cdb/kd write pipe (and ANSI-log) output short by each line's multibyte
        expansion, losing the tail of any non-ASCII line; ``.logopen /u`` writes
        a UTF-16 log that is complete and flushes per command. The pipe stays the
        sync channel - the ``.echo`` markers are logged too, so each command's
        output is the log slice ahead of its marker. Best effort: any failure
        leaves the session on the pipe path exactly as before.
        """
        if not _acp_is_multibyte() or not self._engine_is_local:
            return
        try:
            fd, path = tempfile.mkstemp(prefix="mcp_windbg_", suffix=".ulog")
            os.close(fd)
            os.remove(path)  # cdb creates it; a pre-existing file would be appended to
            # Quoted: on a path containing a space cdb does not merely
            # fail, it opens a log at the truncated prefix instead and
            # leaves that file behind, silently disabling this whole
            # channel. Reachable whenever TEMP has a space in it.
            self._send_marked(f'.logopen /u "{path}"', self.timeout)
            if not os.path.exists(path):
                return
            self._log_path = path
            self._log_offset = 0
            self._log_active = True
            # The log opens mid-command, so it starts with its banner and the
            # logopen echo. One throwaway marked command drains all of that and
            # leaves the offset at a clean boundary - robust to log-flush timing
            # in a way that trusting the post-open file size is not.
            self._send_marked(".echo", self.timeout)
        except Exception:
            self._cleanup_log()

    def _read_log_segment(self, marker: str) -> Optional[List[str]]:
        """This command's output from the Unicode log, or None if not ready.

        The marker appears twice in the log: first in the echoed ``.echo
        <marker>`` command, then as that command's output. Everything before the
        first is this command's transcript; consuming through the second leaves
        the offset at a clean boundary for the next command.
        """
        deadline = time.time() + max(2.0, self.timeout / 10)
        while True:
            try:
                with open(self._log_path, "rb") as handle:
                    handle.seek(self._log_offset)
                    raw = handle.read()
                # UTF-16 is two bytes per code unit and the debugger may
                # be mid-write, so an odd tail byte is half a character.
                # Decoding it would shift every character after it; the
                # offset does not advance past it, so the next read gets
                # it whole.
                if len(raw) % 2:
                    raw = raw[:-1]
                text = raw.decode("utf-16-le", errors="replace")
            except OSError:
                return None
            # Step over the segments of commands abandoned on a timeout,
            # which sit ahead of this one and would otherwise lead its reply.
            while self._abandoned_log_markers:
                stale = self._abandoned_log_markers[0]
                stale_first = text.find(stale)
                stale_second = (
                    text.find(stale, stale_first + len(stale))
                    if stale_first != -1
                    else -1
                )
                if stale_second == -1:
                    break  # not logged yet; it may still be on its way
                stale_nl = text.find("\n", stale_second)
                stale_end = len(text) if stale_nl == -1 else stale_nl + 1
                self._log_offset += len(text[:stale_end].encode("utf-16-le"))
                text = text[stale_end:]
                self._abandoned_log_markers.pop(0)
            first = text.find(marker)
            second = text.find(marker, first + len(marker)) if first != -1 else -1
            if first != -1 and second != -1:
                line_start = text.rfind("\n", 0, first) + 1
                end_nl = text.find("\n", second)
                end = len(text) if end_nl == -1 else end_nl + 1
                self._log_offset += len(text[:end].encode("utf-16-le"))
                return _extract_log_output(text[:line_start])
            if time.time() >= deadline:
                return None
            time.sleep(0.02)

    def _cleanup_log(self) -> None:
        self._log_active = False
        if not self._log_path:
            return
        # A detached remote client is force-killed rather than quit, so the OS
        # may still be releasing its handle on the log file when we get here; a
        # dump/kernel session that quit cleanly releases it at once. Retry
        # briefly so the temp file is not leaked in the remote case.
        for _ in range(20):
            try:
                os.remove(self._log_path)
                break
            except FileNotFoundError:
                break
            except OSError:
                time.sleep(0.05)
        self._log_path = None

    def _marker_landed(self) -> bool:
        """True if the pending marker arrived just as the deadline expired."""
        with self.lock:
            return self._expected_marker is None and self.ready_event.is_set()

    def _run_then_resume(self, command: str, go_at: int, cmd_timeout: int) -> List[str]:
        """Run everything before the go segment, then resume with the rest.

        ``bp nt!NtCreateFile; g`` is one line to the caller but two things to the
        session. Sending it whole would throw away ``Breakpoint 0 set`` - or
        ``Couldn't resolve error at 'nt!NtCreateFle'``, which is the difference
        between waiting 300 seconds for a break and knowing it can never come.
        """
        segments = self._split_segments(command)
        prefix = ";".join(segments[:go_at]).strip()
        rest = ";".join(segments[go_at:]).strip()

        output: List[str] = []
        if prefix:
            output.extend(self._break_in_and_resync() if self._target_running else [])
            output.extend(self._send_marked(prefix, cmd_timeout, output))
        output.extend(self._resume_target(rest))
        return output

    def _abort_running_command(self) -> bool:
        """Cancel a command that outran its timeout.

        Sends CTRL+BREAK, then waits briefly for the pending marker to arrive so
        the session lands back at a clean prompt. Returns True if it resynced.
        On a live target this breaks in; on a dump it cancels the command the
        engine is executing, which the engine reports as "User interrupted
        operation". Without it every later command on a dump session queued
        behind the runaway one and timed out as well.
        """
        resynced = False
        if self.process and self.process.poll() is None:
            try:
                self.process.send_signal(signal.CTRL_BREAK_EVENT)
                # The queued marker runs once the target breaks in; wait for it.
                resynced = self.ready_event.wait(min(10, max(3, self.timeout)))
            except Exception:
                resynced = False
        with self.lock:
            self.output_lines = []
            self._expected_marker = None
        return resynced

    def _resume_target(self, command: str) -> List[str]:
        """Write a go-class command and return without waiting for a prompt.

        Refuses to write a second one while the target is already running: the
        debugger is not reading stdin, so it would sit queued and resume the
        target again the moment it stopped - after which the session's idea of
        what the target is doing would be wrong in the one direction that costs
        a full command timeout to discover.
        """
        pending: List[str] = []
        if self._target_running:
            if self._still_running():
                return [
                    f"Target is already running; '{command}' was not sent. "
                    f"Wait for it with wait_for_break, or halt it with send_ctrl_break."
                ]
            # It had stopped after all - an earlier send_ctrl_break landing, or a
            # breakpoint. What it printed on the way is why, and leads the reply
            # rather than being wiped by the next operation.
            self._target_running = False
            pending = self._take_output()
        if self._abandon_marker():
            pending.extend(self._take_output())
        try:
            self.process.stdin.write(f"{command}\n")
            self.process.stdin.flush()
        except (IOError, ValueError, AttributeError) as e:
            raise DebuggerError(f"Failed to send command: {e}")
        self._target_running = True

        if not self._resume_took_effect():
            # The debugger answered, so the target is already back at a prompt:
            # a `gu` that returned in microseconds, or a breakpoint hit at once.
            # Its output is the useful answer, not a claim that it is running.
            self._target_running = False
            return pending + self._take_output()

        return pending + [
            f"Target resumed with '{command}'; it is running and produces no "
            "output until it stops.",
            "Wait for it with wait_for_break, or halt it with send_ctrl_break. Any "
            "other command breaks in automatically first.",
        ]

    def _resume_took_effect(self) -> bool:
        """True once the debugger has consumed the resume and the target is away.

        Probes with a marker the debugger can only answer from a prompt. Silence
        means it has stopped reading stdin, which is exactly what running the
        target looks like from here - and, crucially, means the resume is no
        longer sitting unread in the input queue where it would swallow the next
        CTRL+BREAK. An answer means the target never left, or came straight back.
        """
        try:
            self._wait_for_prompt(RESUME_CONFIRM_TIMEOUT)
        except DebuggerExitedError:
            raise
        except DebuggerError:
            return not self._abandon_marker()
        return False

    def _break_in_and_resync(self) -> List[str]:
        """Get a running target back to a prompt, and return what it printed.

        Called automatically by :meth:`send_command` when an ordinary command is
        issued while a go-class command still has the target running.

        Asks before it signals, via :meth:`_still_running`. A CTRL+BREAK aimed at
        a target that is in fact halted is not free - a kernel target queues the
        break request and stops itself again later, after we thought we had
        released it.

        Raises:
            DebuggerError: if the break-in signal fails or no prompt follows it.
        """
        if not self._still_running():
            self._target_running = False
            return self._take_output()

        try:
            self.process.send_signal(signal.CTRL_BREAK_EVENT)
        except Exception as e:
            raise DebuggerError(f"Failed to break into the running target: {e}")
        try:
            self._wait_for_prompt(min(10, max(3, self.timeout)))
        except DebuggerExitedError:
            raise
        except DebuggerError:
            if not self._abandon_marker():
                raise DebuggerError(
                    "Target did not stop after CTRL+BREAK and is still running; "
                    "it may be wedged below the debugger's reach."
                ) from None
        self._target_running = False
        return self._take_output()

    def _still_running(self) -> bool:
        """Probe the debugger for a prompt; False means the target is stopped.

        ``_target_running`` records that we resumed the target, not that it is
        *still* going: a ``gu`` returns in microseconds, a ``g`` can hit a
        breakpoint at once, and an earlier ``send_ctrl_break`` may already have
        landed. Only the debugger knows, so ask it. On a False the output it
        printed on the way to stopping is left published for the caller to take.
        """
        try:
            self._wait_for_prompt(BREAK_IN_PROBE_TIMEOUT)
        except DebuggerExitedError:
            raise
        except DebuggerError:
            return not self._abandon_marker()
        return False

    def wait_for_break(self, timeout: Optional[int] = None) -> List[str]:
        """Block until a resumed target stops, and return what it printed.

        Queues a marker into the debugger's stdin. While the target runs the
        debugger is not reading input, so the marker sits there; when the target
        stops - a bugcheck, a breakpoint, a manual break-in - the debugger drains
        its input and echoes it. Everything printed in between (the crash banner,
        the breakpoint report) arrives ahead of the marker and is returned.

        The marker is queued unconditionally rather than short-circuiting on our
        own "is it running" flag: the debugger answering at once *is* the proof
        that the target is stopped, and it is right about targets this session
        never resumed itself.

        Args:
            timeout: Seconds to wait. Not bounded by the session timeout: waiting
                on a target is expected to be long.

        Raises:
            DebuggerError: if the process is gone, I/O fails, or the target is
                still running when *timeout* expires.
        """
        if not self.process or self.process.poll() is not None:
            raise DebuggerError("Debugger process is not running")

        with self._exclusive(WAIT_FOR_BREAK_ACTIVITY):
            return self._wait_for_break_locked(timeout)

    def _wait_for_break_locked(self, timeout: Optional[int]) -> List[str]:
        was_running = self._target_running
        marker = self._next_marker()
        self.ready_event.clear()
        with self.lock:
            self.output_lines = []
            self._expected_marker = marker
        doing = "while waiting for the target to stop"
        self._raise_if_exited(doing)
        self._write_input(f".echo {marker}\n", doing, "Failed to communicate with debugger")

        wait = timeout or DEFAULT_WAIT_FOR_BREAK_TIMEOUT
        landed = self.ready_event.wait(wait)
        if self._closing:
            raise DebuggerError("Session was closed while waiting for the target to stop")
        self._raise_if_exited(doing)
        if not landed and not self._abandon_marker():
            raise DebuggerError(
                f"Target did not stop within {wait} seconds and is still running. "
                f"Wait again, or halt it with send_ctrl_break."
            )

        self._target_running = False
        result = self._take_output()
        if not was_running and not result:
            return ["Target was already stopped; there was nothing to wait for."]
        return result

    def send_ctrl_break(self) -> None:
        """Deliver CTRL+BREAK to break into a running target.

        Raises:
            DebuggerError: if the process is not running or the signal fails.
        """
        if not self.process or self.process.poll() is not None:
            raise DebuggerError("Debugger process is not running")
        try:
            self.process.send_signal(signal.CTRL_BREAK_EVENT)
        except Exception as e:
            raise DebuggerError(f"Failed to send CTRL+BREAK: {e}")
        # _target_running is deliberately left alone. CTRL+BREAK only *requests*
        # a break; over KDNET or a serial cable it can take seconds to land, and
        # clearing the flag here would have the next command write into a
        # debugger that is still not reading. Leaving it set costs one cheap
        # probe in _break_in_and_resync, which resolves the truth either way.

    # -- Teardown ---------------------------------------------------------

    def _release_target(self) -> None:
        """Tell the debugger to release the target before the process is dropped.

        - A dump session quits with ``q``.
        - A live user-mode remote exits with CTRL+B, after a ``g`` if it is to
          resume the target.

        Kernel sessions override this, so :class:`~mcp_windbg.kd_session.KDSession`
        handles its own release.
        """
        if self.is_live_session:
            resume = (
                self._found_running if self.resume_on_close is None else self.resume_on_close
            )
            # CTRL+B only ends the client: the target stays exactly as it is,
            # stopped or running. So resuming takes a ``g`` first, and only at
            # a target we know is stopped - one queued behind a running target
            # would resume it again the next time anyone stops it.
            if resume and not self._target_running:
                self.process.stdin.write("g\n")
                self.process.stdin.flush()
                time.sleep(REMOTE_RESUME_SETTLE)
            self.process.stdin.write("\x02")  # CTRL+B ends a user-mode remote client
        else:
            self.process.stdin.write("q\n")
        self.process.stdin.flush()

    def shutdown(self) -> None:
        """Release the target, then terminate the debugger process.

        Deliberately does not take ``_io_lock``: closing a session has to work
        while a ``wait_for_break`` is parked on it, which is precisely when the
        lock is held. Instead it flags the session closed and wakes the waiter,
        which then reports the close rather than sitting out its full timeout on
        a debugger that no longer exists.
        """
        self._closing = True
        self.ready_event.set()
        try:
            if self.process and self.process.poll() is None:
                try:
                    self._release_target()
                    self.process.wait(timeout=2)
                except Exception:
                    pass

                if self.process.poll() is None:
                    self._terminate_process()
        except Exception as e:
            if self.verbose:
                print(f"Error during shutdown: {e}", file=sys.stderr)
        finally:
            self.process = None
            self._cleanup_log()

    def _terminate_process(self) -> None:
        """Kill the debugger process. On Windows use a tree kill: cdb.exe/kd.exe
        launched via the Microsoft Store execution aliases spawn a child that a
        plain terminate() leaves behind holding the target/connection."""
        if os.name == "nt":
            try:
                # Bounded: a rolled-back open runs this on the event loop's
                # behalf, so an unresponsive taskkill must not hang teardown
                # and keep the server from exiting.
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(self.process.pid)],
                    capture_output=True,
                    timeout=TERMINATE_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                pass
        else:  # pragma: no cover - project is Windows-only
            self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except Exception:
            pass

    def __enter__(self):  # pragma: no cover - convenience API, not used by the server
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):  # pragma: no cover
        self.shutdown()
