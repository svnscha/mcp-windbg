import os

from .debug_session import MAX_RETAINED_CHARS, MAX_RETAINED_LINES
from .server import serve, serve_http

INIT_COMMANDS_ENV = "MCP_WINDBG_INIT_COMMANDS"
KERNEL_INIT_COMMANDS_ENV = "MCP_WINDBG_KERNEL_INIT_COMMANDS"
MAX_OUTPUT_LINES_ENV = "MCP_WINDBG_MAX_OUTPUT_LINES"
MAX_OUTPUT_CHARS_ENV = "MCP_WINDBG_MAX_OUTPUT_CHARS"


def _resolve_init_commands(cli_commands, env_name=INIT_COMMANDS_ENV, environ=os.environ):
    """CLI flags win; otherwise the environment variable, one command per line."""
    if cli_commands:
        return cli_commands
    lines = environ.get(env_name, "").splitlines()
    return [line.strip() for line in lines if line.strip()]


def _resolve_count(cli_value, flag, env_name, default, environ=os.environ):
    """The CLI flag wins; otherwise the environment variable; otherwise the default."""
    source, value = flag, cli_value
    if value is None:
        source, value = env_name, environ.get(env_name, "").strip() or None
    if value is None:
        return default
    try:
        count = int(value)
    except ValueError:
        count = -1
    if count < 0:
        raise ValueError(f"{source} must be a whole number, 0 or more, not {value!r}")
    return count


def _resolve_max_output_lines(cli_value, environ=os.environ):
    return _resolve_count(cli_value, "--max-output-lines", MAX_OUTPUT_LINES_ENV, MAX_RETAINED_LINES, environ)


def _resolve_max_output_chars(cli_value, environ=os.environ):
    return _resolve_count(cli_value, "--max-output-chars", MAX_OUTPUT_CHARS_ENV, MAX_RETAINED_CHARS, environ)


def main():
    """MCP WinDbg Server - Windows crash dump analysis functionality for MCP"""
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(
        description="Give a model the ability to analyze Windows crash dumps with WinDbg/CDB"
    )
    parser.add_argument("--cdb-path", type=str, help="Custom path to cdb.exe")
    parser.add_argument("--kd-path", type=str, help="Custom path to kd.exe (kernel debugging)")
    parser.add_argument("--symbols-path", type=str, help="Custom symbols path")
    parser.add_argument("--filter-script", type=str, help="Path to a Python script with process_input/process_output tool text hooks")
    parser.add_argument("--timeout", type=int, default=60, help="Baseline command/connect timeout in seconds (floor for per-tool defaults)")
    parser.add_argument("--verbose", action="store_true",
                        help="Log debugger traffic and server diagnostics to stderr")
    parser.add_argument("--no-dump-dir-symbols", action="store_true",
                        help="Disable automatic inclusion of the dump file's directory in the symbol search path")
    parser.add_argument("--init-command", action="append", metavar="COMMAND",
                        help="Debugger command to run on every new session before triage, e.g. "
                             "'.load C:\\ext\\my.dll'. Repeatable. Defaults to the lines of "
                             f"{INIT_COMMANDS_ENV}")
    parser.add_argument("--kernel-init-command", action="append", metavar="COMMAND",
                        help="Like --init-command, but only for kernel targets (kd sessions and "
                             "kernel dumps). Repeatable. Defaults to the lines of "
                             f"{KERNEL_INIT_COMMANDS_ENV}")
    parser.add_argument("--log-dir", type=str, metavar="DIR",
                        help="Write every line each debugger session prints to DIR/<session_id>.log, "
                             "unfiltered, for read_debugger_log. Off by default")
    parser.add_argument("--max-output-lines", metavar="N",
                        help="Lines of output one command may return before the rest is cut with "
                             "a notice; 0 for no line cap. Defaults to "
                             f"{MAX_OUTPUT_LINES_ENV}, or {MAX_RETAINED_LINES}")
    parser.add_argument("--max-output-chars", metavar="N",
                        help="Characters of output one command may return before the rest is cut "
                             "with a notice; 0 for no cap. Defaults to "
                             f"{MAX_OUTPUT_CHARS_ENV}, or {MAX_RETAINED_CHARS}")

    # Transport options
    parser.add_argument(
        "--transport",
        type=str,
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="Transport protocol to use (default: stdio)"
    )
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host to bind HTTP server to (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Port to bind HTTP server to (default: 8000)")
    parser.add_argument(
        "--allowed-host", action="append", metavar="HOST:PORT", dest="allowed_hosts",
        help="Additional Host header value accepted by the HTTP transport (repeatable). "
             "Adds to the allow-list the bind address derives, which always includes "
             "loopback. Needed for a bind to every interface (0.0.0.0 or ::), where the "
             "names clients use cannot be derived, and for a client reaching the server on "
             "a different local port through a tunnel or port mapping. A trailing :* "
             "accepts the declared name on any port.",
    )
    parser.add_argument(
        "--allowed-origin", action="append", metavar="ORIGIN", dest="allowed_origins",
        help="Additional browser Origin accepted by the HTTP transport (repeatable), "
             "e.g. https://app.example.com. Adds to what the bind address derives. "
             "Non-browser clients send no Origin and are unaffected.",
    )

    args = parser.parse_args()

    if args.verbose:
        # Without this there is no handler at all, so every logger.info in the
        # server and in a --filter-script was discarded and --verbose only ever
        # reached the debugger traffic. stderr, because on the stdio transport
        # stdout carries the JSON-RPC stream and nothing else may go there.
        import logging
        import sys

        logging.basicConfig(
            stream=sys.stderr,
            level=logging.INFO,
            format="%(levelname)s %(name)s: %(message)s",
        )

    auto_dump_dir_symbols = not args.no_dump_dir_symbols
    init_commands = _resolve_init_commands(args.init_command)
    kernel_init_commands = _resolve_init_commands(args.kernel_init_command, KERNEL_INIT_COMMANDS_ENV)
    try:
        max_output_lines = _resolve_max_output_lines(args.max_output_lines)
        max_output_chars = _resolve_max_output_chars(args.max_output_chars)
    except ValueError as e:
        parser.error(str(e))

    if args.transport == "stdio":
        asyncio.run(serve(
            cdb_path=args.cdb_path,
            kd_path=args.kd_path,
            symbols_path=args.symbols_path,
            filter_script=args.filter_script,
            timeout=args.timeout,
            verbose=args.verbose,
            auto_dump_dir_symbols=auto_dump_dir_symbols,
            init_commands=init_commands,
            kernel_init_commands=kernel_init_commands,
            log_dir=args.log_dir,
            max_output_lines=max_output_lines,
            max_output_chars=max_output_chars,
        ))
    else:  # pragma: no cover - HTTP transport is verified behaviorally (http_transport.yaml), not line-counted
        asyncio.run(serve_http(
            host=args.host,
            port=args.port,
            cdb_path=args.cdb_path,
            kd_path=args.kd_path,
            symbols_path=args.symbols_path,
            filter_script=args.filter_script,
            timeout=args.timeout,
            verbose=args.verbose,
            auto_dump_dir_symbols=auto_dump_dir_symbols,
            init_commands=init_commands,
            kernel_init_commands=kernel_init_commands,
            log_dir=args.log_dir,
            allowed_hosts=args.allowed_hosts,
            allowed_origins=args.allowed_origins,
            max_output_lines=max_output_lines,
            max_output_chars=max_output_chars,
        ))


if __name__ == "__main__":
    main()
