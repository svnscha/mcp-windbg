# Troubleshooting

Common problems and fixes. If none of these help, enable
[verbose logging](#diagnostics) and open a
[GitHub issue](https://github.com/svnscha/mcp-windbg/issues) with the details.

## Tools do not appear in the client

- Confirm MCP is enabled in the client (in VS Code: settings -> **MCP** -> enable in Copilot
  Chat) and restart it.
- Check that the config file is valid JSON and in the right place, see
  [Client configuration](reference/clients.md).
- In VS Code, check **Output -> Model Context Protocol** for startup errors.
- Verify the server runs at all:

    ```bash
    python -m mcp_windbg --help
    ```

## CDB not found

The server auto-detects `cdb.exe`, but cannot if it is installed somewhere unusual.

- Confirm it is reachable: `cdb.exe -version`.
- Install Debugging Tools for Windows (WinDbg from the Microsoft Store, or the Windows SDK).
- Point the server at it explicitly with [`--cdb-path`](reference/cli.md#symbols-and-cdb):

    ```json
    "args": ["--from", "git+https://github.com/svnscha/mcp-windbg", "mcp-windbg",
             "--cdb-path", "C:\\Program Files (x86)\\Windows Kits\\10\\Debuggers\\x64\\cdb.exe"]
    ```

## Symbols do not load

Stack traces full of offsets and no function names mean symbols are not resolving.

- Set `_NT_SYMBOL_PATH` in the client `env`, see [Getting started](getting-started.md):

    ```json
    "env": {"_NT_SYMBOL_PATH": "SRV*C:\\Symbols*https://msdl.microsoft.com/download/symbols"}
    ```

- For your own binaries, keep the matching `.pdb` next to the dump (the dump's directory is
  added automatically) or pass an extra path, see [Symbols and CDB](reference/cli.md#symbols-and-cdb).
- Confirm the machine can reach `https://msdl.microsoft.com`.

## Command timeouts

A command that exceeds the per-command limit reports a timeout.

- Raise it with [`--timeout`](reference/cli.md#general), for example `--timeout 120`.
- On large dumps, prefer targeted commands over broad analysis.
- The timeout error includes the output read before CDB stopped responding. If the command
  produces more than the diagnostic limit, the response ends with a truncation note; increase
  the timeout or inspect the target directly for the complete output.

A client can give up on a long call before the server does, and report its own timeout while
the server goes on to finish the command. To keep it waiting, the server answers HTTP tool calls
as an SSE stream and, to clients that ask for progress (Claude Code does), sends a progress
notification every 30 s while a call runs. Claude Code drops an HTTP call that sends nothing for
300 s. If a client still stops early, raise its own limit above the longest command you expect.
An HTTP client has to accept both `application/json` and `text/event-stream`, as the MCP spec
requires; one that sends `Accept: application/json` alone gets `406 Not Acceptable`. A command
the client abandoned still holds its session until it finishes, so the next call on that session
is refused as busy.

## Module not found (pip installs)

`No module named 'mcp_windbg'` from a pip-based config:

- Verify the install: `pip list | findstr mcp-windbg`.
- For a virtual environment, point `command` at that interpreter, for example
  `${workspaceFolder}/.venv/Scripts/python`.

## Remote debugging issues

Cannot connect to a remote target:

- Use a supported [connection string format](reference/tools.md#open_cdb_remote), for
  example `tcp:Port=5005,Server=192.168.0.100`.
- Check network reachability to the target and that the debugging server is listening.
- Check the target's firewall.
- `Timed out connecting to the debug server` means the client reached neither the server nor
  an error within the timeout, which points at the network rather than the target. A refused
  connection fails fast with `DebugConnect failed`, and a target that is merely running is
  not a connect failure: the open succeeds and reports it under `Target State`.
- `open_cdb_remote` is user-mode only (`-remote`). For kernel targets (`-k`) use
  `open_kd_session`, see [Debug a kernel target](scenarios/kernel-debugging.md). A kernel
  connect that times out with `no_debuggee` means the target isn't transmitting or another
  debugger already holds the (point-to-point) connection.

### Unattended CDB server consumes nonpaged pool

CDB 10.0.29661.1004 with NUL/EOF stdin can exhaust Windows nonpaged pool and
freeze the host. Repeated `Could not write to pipe, 1450` is a reason to stop
the server you started, not retry commands. For unattended startup use
`cdb -server tcp:port=5005 -noio <program>` and arrange PID-based cleanup.
Closing an MCP session does not stop the external server. See
[safe server startup](scenarios/remote-debugging.md#start-an-unattended-server-safely).

## HTTP transport will not connect

Using the [streamable-http transport](reference/cli.md#transports) and the client cannot reach
the server:

- The endpoint includes the `/mcp` path, for example `http://host:8000/mcp`.
- The server binds `127.0.0.1` by default. To reach it from another machine, start it with
  `--host 0.0.0.0`, set a token, and open the port in the host firewall, see
  [Debug from another machine](scenarios/http-service.md).
- `401 Unauthorized`: the client must send `Authorization: Bearer <token>` matching
  `MCP_WINDBG_AUTH_TOKEN`.
- The server exits with `Refusing to bind ... without authentication`: set
  `MCP_WINDBG_AUTH_TOKEN`, see [Authentication](reference/cli.md#authentication).

## Filter script stops the server from starting

A [`--filter-script`](reference/cli.md#filter-script-hooks) that fails to load:

- The script must define `process_input` and/or `process_output`; a file with neither is
  rejected. Check the path and that the file is valid Python.
- Startup errors appear in the client's MCP output (in VS Code, **Output -> Model Context
  Protocol**).
- A hook that raises at runtime is reported as a tool error, not a crash; check its logic.

## Server crashes when run directly in a terminal

`mcp-windbg` speaks MCP over stdin/stdout; it is meant to be launched by a client, not typed
into interactively. Run it through your MCP client, or with `--help` to see options.

## Diagnostics

Enable verbose logging (goes to stderr, safe under stdio):

```json
"args": ["--from", "git+https://github.com/svnscha/mcp-windbg", "mcp-windbg", "--verbose"]
```

Check the basics:

```bash
cdb.exe -version
python -m mcp_windbg --help
```
