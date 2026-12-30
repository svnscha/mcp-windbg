"""Restricted command mode (``--restrict-commands``).

Everything a debugger target prints - strings in a dump, module names, a remote
target's output - reaches the model as tool output, and the model chooses the
next command. ``run_cdb_command`` / ``run_kd_command`` otherwise accept any
command, and the debugger command language reaches well past the target:
``.shell`` runs a process on the debugging host, ``.load`` loads a DLL into it,
``.writemem`` writes files, ``.server`` opens a listener. Text planted in a dump
can therefore try to talk the model into running code on the analyst's machine.

Restricted mode refuses those commands, and refuses network locations in the
paths a caller passes, so a planted path cannot make the debugger connect out
(and send the user's Windows credentials) to an attacker's SMB share or symbol
server.

This is defense in depth, not a sandbox. The debugger command language is large
and the checks are a deny-list over the command text. They deliberately err on
the side of refusing: a blocked token is refused wherever it appears, including
inside quotes and breakpoint command strings, and the features that could build
a blocked command out of harmless pieces (aliases, ``.foreach``, the
``!for_each_*`` extension loops, the ``dx`` command-execution and file-system
objects) are refused as a whole. Commands the server operator configures
(``--init-command``) are trusted and never checked.
"""

from __future__ import annotations

import re
from typing import Optional

__all__ = [
    "CommandPolicyError",
    "check_command",
    "check_connection_string",
    "check_local_path",
    "check_symbols_path",
]


class CommandPolicyError(ValueError):
    """A command or path was refused by restricted command mode."""


# A token "starts" a command at the start of the text, after whitespace, after a
# command separator, or inside the brackets and quotes that nest commands
# (``.if (...) { ... }``, ``bp addr "..."``, ``~*e ...``).
_START = r"(?:^|(?<=[\s;{}()\"'`]))"

# ~<thread>e<command> runs <command> on a thread, and cdb needs no space after
# the e: in ~0e.shell the command starts after a letter, which _START does not
# match. The thread is ., #, *, a number, [expression] or ~[thread id]. A
# number is matched as any run of letters and digits, so every e in it is also
# tried as the execute verb: that may refuse more than cdb would run, never less.
_THREAD_SPEC = re.compile(r"~\s*(?:[.#*]|~?\s*\[[^\]]*\]|[0-9a-z`']+)?\s*", re.IGNORECASE)

# Meta-commands refused outright: they run processes or open listeners on the
# debugging host, load code into the debugger, write files, open other targets,
# or evaluate text the caller can assemble at run time.
_BLOCKED_META = (
    "shell",           # run a process on the host
    "create",          # start a process
    "createdir",       # set the start directory for .create
    "attach",          # attach to a local process
    "dbgdbg",          # start a second debugger on this one
    "server",          # open a debugging server (a listener)
    "remote",          # start a remote.exe server
    "netuse",          # map network connections
    "load",            # load an extension DLL
    "loadby",          # load an extension DLL next to a module
    "setdll",          # set the default extension DLL
    "scriptload",      # load a JavaScript/NatVis script
    "scriptrun",       # load and run a script
    "opendump",        # open another target
    "ocommand",        # execute target output that starts with a prefix
    "writemem",        # write memory to a file
    "dump",            # write a dump file
    "dumpcab",         # write a CAB file
    "logopen",         # open a log file at a chosen path
    "logappend",       # append to a log file at a chosen path
    "write_cmd_hist",  # write the command history to a file
    "kdfiles",         # replace driver files on a kernel target
    "send_file",       # copy files to a remote target
    "foreach",         # run commands built from output tokens
    "readmem",         # read a host file (or a share) into target memory
    "cmdtree",         # open a command-tree file at a chosen path
    "nvload",          # load a NatVis file from a chosen path
    "dml_start",       # open a DML file at a chosen path
    "settings",        # load, save or set debugger settings, symbol path included
)

# Path-setting meta-commands: refused only with an argument, so displaying the
# current value (a bare ``.sympath``) still works. An argument can point at a
# network share or a server the debugger then connects to.
_PATH_META = (
    "sympath", "symfix", "srcpath", "srcfix", "lsrcpath", "lsrcfix",
    "exepath", "extpath",
)

class _FirstStartRule:
    r"""A rule whose token runs on to the end of a segment, searched in linear time.

    As one pattern (``![^\s;]*[\\/:]``, ``\.cordll\b[^;\n]*-lp\b``) every
    possible start scans to the end of its segment, so ``!"!"!"...`` or
    ``.cordll .cordll ...`` took seconds for 20,000 characters, on the event
    loop. Every later start in a segment sees a subset of what the first one
    sees, so only the first start of each segment is tried.
    """

    def __init__(self, segment: str, start: str, rest: str, flags: int = 0) -> None:
        self._segment = re.compile(segment, flags)
        self._start = re.compile(start, flags)
        self._rest = re.compile(rest, flags)

    def search(self, command: str) -> Optional["_Token"]:
        for segment in self._segment.finditer(command):
            # Sliced, so _START's ^ holds at the segment's first character,
            # which a separator or the start of the command precedes.
            text = segment.group(0)
            start = self._start.search(text)
            if start and (rest := self._rest.match(text, start.end())):
                return _Token(text[start.start():rest.end()])
        return None


class _Token:
    def __init__(self, text: str) -> None:
        self._text = text

    def group(self, index: int = 0) -> str:
        return self._text


_RULES = (
    (
        re.compile(_START + r"\.(?:" + "|".join(_BLOCKED_META) + r")(?![\w])", re.IGNORECASE),
        "it can run code, open a listener, or write files on the debugging host",
    ),
    (
        # Any argument at all, even one with no space before it (.sympath+\\host).
        re.compile(_START + r"\.(?:" + "|".join(_PATH_META) + r")(?![\w])\+?[ \t]*[^\s;+]",
                   re.IGNORECASE),
        "setting a search path can make the debugger connect to a network location",
    ),
    (
        # .cordll -lp <path> loads the CLR debugging DLL from a chosen directory.
        _FirstStartRule(
            segment=r"[^;\n]+",
            start=_START + r"\.cordll\b",
            rest=r"[^;\n]*-lp\b",
            flags=re.IGNORECASE,
        ),
        "loading a CLR debugging DLL from a path loads code into the debugger",
    ),
    (
        # $<, $><, $$<, $$><, $$>a< run a script file of commands.
        re.compile(r"\$\$?>?a?<", re.IGNORECASE),
        "it runs debugger commands from a script file",
    ),
    (
        # lsf / lsf- load a source file from a chosen path.
        re.compile(_START + r"lsf-?(?![\w])", re.IGNORECASE),
        "it opens a file at a chosen path on the debugging host",
    ),
    (
        # !C:\path\ext.cmd or !\\server\share\ext.cmd loads an extension by path.
        _FirstStartRule(segment=r"[^\s;]+", start=_START + r"!", rest=r"[^\\/:]*[\\/:]"),
        "it loads a debugger extension from a path",
    ),
    (
        # as / aS define aliases, which are expanded into later commands. Matched
        # wherever a command can start, including after ~e and !for_each_* prefixes.
        re.compile(_START + r"as\s", re.IGNORECASE),
        "aliases can assemble a blocked command at run time",
    ),
    (
        # $u0 to $u9 are fixed-name aliases, set with r $.u0 = ...
        re.compile(r"\$\.?u\d", re.IGNORECASE),
        "aliases can assemble a blocked command at run time",
    ),
    (
        # !for_each_module, !for_each_function, !for_each_local and the others,
        # also as !ext.for_each_*, substitute names read from the target (an
        # image name, a symbol name) into the command text before it is parsed,
        # so a crafted dump supplies the command: an image named
        # "C:\x; .shell calc; .echo x.dll" turns .echo @#ImageName into .shell.
        re.compile(r"!(?:\w+\.)?for_each_\w*", re.IGNORECASE),
        "it substitutes names read from the target into the command it runs",
    ),
    (
        # dx Debugger.Utility.Control.ExecuteCommand("...") runs a command built
        # from a string expression; Debugger.Utility.FileSystem writes files. The
        # names are refused on their own, since dx can hold Debugger.Utility in a
        # variable and reach FileSystem through it.
        re.compile(r"ExecuteCommand|FileSystem|\bUtility\b", re.IGNORECASE),
        "the dx command-execution and file-system objects are not allowed",
    ),
)


# The characters _THREAD_SPEC's thread-number branch takes: [0-9a-z`'] under
# IGNORECASE, which for a str pattern also matches four non-ASCII letters
# (U+0130, U+0131, U+017F, U+212A). Kept equal so the scanner below reads a
# thread spec exactly as the pattern does (test_thread_spec_scanner_matches_the_pattern).
_THREAD_NUMBER_CHARS = frozenset(
    "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ`'\u0130\u0131\u017f\u212a"
)


def _skip_space(command: str, i: int) -> int:
    while i < len(command) and command[i].isspace():
        i += 1
    return i


def _thread_spec_end(command: str, tilde: int, next_close, next_space) -> int:
    """Where _THREAD_SPEC, matched at *tilde*, ends; the scan, without the regex.

    The pattern's ``[...]`` branch scans to the next ``]``, so matching it at
    every ``~`` of ``~[~[~[...`` is quadratic. *next_close* gives the next ``]``
    at or after each offset, and *next_space* the next character that is not
    whitespace (the end of the command if none), both computed once per command:
    skipping the same run of whitespace at every ``~`` is quadratic as well.
    """
    i = next_space[tilde + 1]
    if i < len(command) and command[i] in ".#*":
        return next_space[i + 1]
    j = i + 1 if i < len(command) and command[i] == "~" else i
    for start in ((j, i) if j != i else (i,)):
        k = next_space[start]
        if k < len(command) and command[k] == "[":
            close = next_close[k + 1] if k + 1 < len(command) else -1
            if close != -1:
                return next_space[close + 1]
    k = i
    while k < len(command) and command[k] in _THREAD_NUMBER_CHARS:
        k += 1
    return next_space[k]


def _thread_command_starts(command: str) -> list:
    """Offsets just after each e that can end a ``~<thread>e`` prefix, in order.

    Linear in the length of the command: the spans of the thread specs are
    merged, so a character is looked at once however many specs cover it.
    """
    if "~" not in command:
        return []
    next_close = [-1] * (len(command) + 1)
    next_space = [len(command)] * (len(command) + 1)
    for i in range(len(command) - 1, -1, -1):
        next_close[i] = i if command[i] == "]" else next_close[i + 1]
        next_space[i] = next_space[i + 1] if command[i].isspace() else i
    starts = []
    scanned = 0
    for tilde in re.finditer("~", command):
        spec_end = _thread_spec_end(command, tilde.start(), next_close, next_space)
        for i in range(max(tilde.start(), scanned), min(spec_end + 1, len(command))):
            if command[i] in "eE":
                starts.append(i + 1)
        scanned = max(scanned, spec_end + 1)
    return starts


# Inserted after each possible thread prefix in the second reading. Any
# character _START looks behind for would expose the command that follows; a
# "(" also keeps a token whole that a space would split: in ~0e!x~e/y.dll the
# second offset falls inside the !x~e/y path, which a space would cut before the
# "/" the extension-path rule needs.
_PREFIX_BREAK = "("


def _readings(command: str):
    """*command*, then *command* with a break after every possible thread
    prefix at once, so a command glued to its ``~<thread>e`` is seen as
    starting there.

    One extra reading, not one per offset: a reading per offset made a long
    ``~eeee...`` quadratic, on the event loop that every session shares.
    """
    yield command
    offsets = _thread_command_starts(command)
    if offsets:
        pieces = []
        previous = 0
        for offset in offsets:
            pieces.append(command[previous:offset])
            previous = offset
        pieces.append(command[previous:])
        yield _PREFIX_BREAK.join(pieces)


def check_command(command: str) -> None:
    """Raise :class:`CommandPolicyError` if restricted mode refuses *command*."""
    for reading in _readings(command):
        _check_reading(reading)


def _check_reading(command: str) -> None:
    for pattern, reason in _RULES:
        match = pattern.search(command)
        if match:
            token = match.group(0).strip()
            raise CommandPolicyError(
                f"Command refused by --restrict-commands: {token!r} is not allowed "
                f"because {reason}. Ask the user to run it themselves, or to add it "
                f"to the server's --init-command list if it is needed for every session."
            )


_NETWORK_PATH = re.compile(
    r"^(?:[\\/]{2}(?![?.][\\/][A-Za-z]:)"     # \\server\share, \\?\UNC\..., //server/share
    r"|[\\/]\?\?[\\/](?![A-Za-z]:)"           # \??\UNC\server\share (NT namespace)
    r"|[A-Za-z][\w+.-]*://)"                  # URLs
)


def _is_network_location(path: str) -> bool:
    """True for a UNC path (``\\\\server\\share``) or a URL; False for a local path.

    A ``\\\\?\\C:\\...`` long path, ``\\\\.\\C:\\...`` or ``\\??\\C:\\...`` names a local drive
    and is allowed.
    """
    return bool(_NETWORK_PATH.match(path.strip().strip('"')))


def check_local_path(path: Optional[str], what: str) -> None:
    """Refuse a network location for a path the caller passed (dump or directory)."""
    if path and _is_network_location(path):
        raise CommandPolicyError(
            f"{what} {path!r} refused by --restrict-commands: network paths are not "
            f"allowed, because opening one sends the user's Windows credentials to that "
            f"server. Copy the file to a local folder first."
        )


def check_symbols_path(symbols_path: Optional[str]) -> None:
    """Refuse network locations in a per-call symbol path.

    A symbol path is ``;``-separated, and each ``srv*`` / ``cache*`` element is
    ``*``-separated, so every piece is checked. The server's own symbol path
    (``--symbols-path``, ``_NT_SYMBOL_PATH``) is operator configuration and is
    not checked.
    """
    if not symbols_path:
        return
    for element in re.split(r"[;*]", symbols_path):
        if _is_network_location(element):
            raise CommandPolicyError(
                f"symbols_path element {element.strip()!r} refused by "
                f"--restrict-commands: per-call symbol paths must be local folders. "
                f"Configure symbol servers with the server's --symbols-path or "
                f"_NT_SYMBOL_PATH instead."
            )


_LOCAL_HOSTS = {".", "localhost", "127.0.0.1", "::1", "[::1]"}
_UNC_HOST = re.compile(r"[\\/]{2}([^\\/,]+)")
_PIPE_SERVER = re.compile(r"^\s*[ns]pipe:.*?\bserver=([^,\s]+)", re.IGNORECASE)


def check_connection_string(connection_string: Optional[str]) -> None:
    """Refuse a connection string that opens a named pipe on another machine.

    Named pipes travel over SMB, which authenticates with the user's Windows
    credentials: ``npipe:server=host,...`` / ``spipe:...`` for a remote cdb, and
    ``com:pipe,port=\\\\host\\pipe\\...`` for kd. A ``tcp:``/``ssl:`` remote and a
    KDNET ``net:`` target send no credentials and are left alone, as are pipes
    on this machine (``\\\\.\\pipe\\...``, ``server=localhost``).
    """
    if not connection_string:
        return
    hosts = [m.group(1) for m in _UNC_HOST.finditer(connection_string)]
    if m := _PIPE_SERVER.match(connection_string):
        hosts.append(m.group(1))
    for host in hosts:
        if host.lower() not in _LOCAL_HOSTS:
            raise CommandPolicyError(
                f"connection_string {connection_string!r} refused by --restrict-commands: "
                f"it opens a named pipe on {host!r}, and a pipe on another machine "
                f"authenticates with the user's Windows credentials. Use a tcp: connection, "
                f"or ask the user to open this session without --restrict-commands."
            )
