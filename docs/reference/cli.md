# Command-line options

The server is started by your MCP client, but the same options apply when you run it by hand:

```bash
python -m mcp_windbg --help
```

The `mcp-windbg` entry point is equivalent, if its scripts directory is on your `PATH`.

## All options

| Option | Default | Description |
| --- | --- | --- |
| `--transport {stdio,streamable-http}` | `stdio` | Transport protocol. See [Transports](#transports). |
| `--host HOST` | `127.0.0.1` | Host to bind for the HTTP transport. |
| `--port PORT` | `8000` | Port to bind for the HTTP transport. |
| `--allowed-host HOST:PORT` | adds to `--host` | Extra `Host` header value the HTTP transport accepts, added to what the bind address derives. Repeatable. A trailing `:*` accepts the name on any port. See [DNS rebinding protection](#dns-rebinding-protection). |
| `--allowed-origin ORIGIN` | adds to `--host` | Extra browser `Origin` the HTTP transport accepts, e.g. `https://app.example.com`. Repeatable. |
| `--cdb-path PATH` | auto-detect | Full path to `cdb.exe`. See [Symbols and CDB](#symbols-and-cdb). |
| `--kd-path PATH` | auto-detect | Full path to `kd.exe`, used for kernel debugging. See [Symbols and CDB](#symbols-and-cdb). |
| `--symbols-path PATH` | `_NT_SYMBOL_PATH` | Symbol search path used when opening a session. |
| `--no-dump-dir-symbols` | off | Do not auto-add a dump's own directory to the symbol path. |
| `--init-command COMMAND` | `MCP_WINDBG_INIT_COMMANDS` | Debugger command to run on every new session, before triage. Repeatable. See [Init commands](#init-commands). |
| `--kernel-init-command COMMAND` | `MCP_WINDBG_KERNEL_INIT_COMMANDS` | Like `--init-command`, but only for kernel targets. Repeatable. See [Init commands](#init-commands). |
| `--log-dir DIR` | off | Log every session's debugger output to `DIR`. See [Debugger log](#debugger-log). |
| `--max-output-lines N` | `MCP_WINDBG_MAX_OUTPUT_LINES`, or `2000` | Lines of output one command may return; `0` for no line cap. See [Output limit](#output-limit). |
| `--restrict-commands` | off | Refuse commands that reach past the target, and network paths. See [Restricted commands](#restricted-commands). |
| `--filter-script PATH` | none | Python script with tool-text hooks. See [Filter script hooks](#filter-script-hooks). |
| `--timeout SECONDS` | `60` | Baseline command/connect timeout; a floor for the per-tool defaults. |
| `--verbose` | off | Verbose logging to stderr. |

## General

- **`--timeout`** sets the baseline command/connect timeout and acts as a floor for the
  per-tool defaults (`open_cdb_dump` 180s, `run_cdb_command` 60s, `run_kd_command` 120s). Any
  `open_*`/`run_*` call can also override it per call with `timeout_seconds`. Raise the floor
  for heavy analysis on large dumps, for example `--timeout 120`.
- **`--verbose`** logs to stderr, which is safe under stdio (stdout is the MCP transport).

## Transports

| Transport | Use it for |
| --- | --- |
| `stdio` (default) | Local MCP clients that launch the server as a child process: VS Code, Claude Desktop, Copilot CLI. |
| `streamable-http` | Running the server separately and connecting over HTTP. |

Standard I/O (default):

```bash
mcp-windbg
# equivalently
mcp-windbg --transport stdio
```

Streamable HTTP:

```bash
mcp-windbg --transport streamable-http --host 127.0.0.1 --port 8000
```

The endpoint is then `http://127.0.0.1:8000/mcp`. See
[Client configuration](clients.md#http-transport) for the matching client snippet and
[Debug from another machine](../scenarios/http-service.md) for the full workflow.

!!! warning "The HTTP transport has no authentication"
    Anyone who can reach the port can drive `cdb.exe` on the host. Keep `--host 127.0.0.1`, or
    expose it only on a trusted network or behind an SSH tunnel or authenticating proxy.

### DNS rebinding protection

Binding to `127.0.0.1` keeps the port off the network, but it does not keep a *browser* away
from it. A page the user visits can re-resolve its own hostname to `127.0.0.1` and then talk
to this server from inside the browser; the port never had to be exposed. The client approval
step that normally sits in front of a tool call is not involved on that path, because there
is no MCP client in it.

The transport therefore validates the `Host` header on every request and answers `421` to
anything that is not on the allow-list. That is what stops a rebound name: the request
arrives with `Host: attacker.example:8000`. `Origin` is validated too when the caller sends
one, and a mismatch is answered with `403`; ordinary non-browser MCP clients send no `Origin`
and are unaffected.

The check is always on, and loopback is allow-listed for every bind, so the default
`--host 127.0.0.1` needs no configuration. A specific bind address allow-lists itself as
well.

Binding every interface (`--host 0.0.0.0`) is protected too. That bind includes loopback, so
a browser on this machine can still be rebound onto the port, and the loopback names stay
allow-listed. Every other name a client uses cannot be derived from the bind, so the server
warns at startup and you declare them:

```bash
mcp-windbg --transport streamable-http --host 0.0.0.0 --port 8000 \
  --allowed-host debughost.corp.example:8000
```

`--allowed-host` and `--allowed-origin` are additions. They do not replace what the bind
address derives, so loopback keeps working alongside the names you declare, and both options
are repeatable. Run with `--verbose` to log the allow-list the server ends up with.

#### Reaching the server on a different local port

The allow-list holds whole authorities, so the port is part of the match. A client that
reaches the server through an SSH tunnel or a container port mapping sends the *local* port
in `Host`, not the port the server bound, and is answered `421`:

```bash
ssh -L 9000:localhost:8000 debughost.corp.example
```

The client now connects to `http://localhost:9000/mcp` and sends `Host: localhost:9000`. The
server bound `:8000`, so `localhost:9000` is not on its allow-list. Declare the authority the
client actually uses:

```bash
mcp-windbg --transport streamable-http --port 8000 --allowed-host localhost:9000
```

A trailing `:*` accepts the declared name on any port, which is the one to use when the
forwarded port varies:

```bash
mcp-windbg --transport streamable-http --port 8000 --allowed-host "localhost:*"
```

A container port mapping such as `docker run -p 9000:8000` behaves the same way, for the same
reason. A `421` whose body reads `Invalid Host header` is always this: the `Host` the client
sent is not one the server was told to accept.

## Symbols and CDB

- **`--cdb-path`** - the server auto-detects `cdb.exe` in the common Windows Kits and
  Microsoft Store locations. Set this when yours is installed elsewhere.
- **`--kd-path`** - the same, for the `kd.exe` used by [`open_kd_session`](tools.md#open_kd_session)
  and [`open_kd_dump`](tools.md#open_kd_dump).
  Kernel debugging needs `kd.exe`; `cdb.exe` cannot drive a kernel connection, so this is a
  separate option from `--cdb-path`.
- **`--symbols-path`** - sets the symbol search path for new sessions. If omitted, the
  debugger uses `_NT_SYMBOL_PATH` from the environment, which is the usual way to configure
  the Microsoft symbol server (see [Getting started](../getting-started.md)).
- **Dump directory symbols** - when a session is created for a dump, the server prepends the
  dump's own directory to the symbol path so co-located `.pdb` files are found. Disable this
  with **`--no-dump-dir-symbols`**.

Per-call symbol paths are also available on the `open_*` tools, see
[`open_cdb_dump`](tools.md#open_cdb_dump), [`open_cdb_remote`](tools.md#open_cdb_remote), and
[`open_kd_dump`](tools.md#open_kd_dump).

## Restricted commands

Everything the target prints, including text stored in a dump, reaches the model, and the model
picks the next command. A crafted dump can try to talk it into running a command that acts on
your machine rather than the target. `--restrict-commands` refuses those commands in
`run_cdb_command` and `run_kd_command`:

| Refused | Why |
| --- | --- |
| `.shell`, `.create`, `.attach`, `.dbgdbg`, `.server`, `.remote`, `.netuse` | Run processes or open listeners on the host. |
| `.load`, `.loadby`, `.setdll`, `.cordll -lp`, `.scriptload`, `.scriptrun`, `!<path>.<command>` | Load code into the debugger. |
| `.writemem`, `.dump`, `.dumpcab`, `.logopen`, `.logappend`, `.write_cmd_hist`, `.kdfiles`, `.send_file`, `.settings` | Write or send files, or change debugger settings. |
| `.readmem`, `lsf`, `.cmdtree`, `.nvload`, `.dml_start` | Open a file at a chosen path, which can be a network share. |
| `.opendump`, `.ocommand`, `$<` and the other script-file commands | Open other targets or run commands from elsewhere. |
| `.sympath`, `.symfix`, `.srcpath`, `.exepath`, `.extpath` (and the `fix`/`l` variants) with any argument | Point the debugger at network locations. |
| `as`, `aS`, `$u0` to `$u9`, `.foreach`, and `dx` expressions naming `ExecuteCommand`, `FileSystem` or `Utility` | Can build a refused command out of harmless pieces. |
| `!for_each_module`, `!for_each_function`, `!for_each_local` and the rest of the `!for_each_*` family, `!ext.` form included | Substitute names read from the target, such as an image name, into the command before it runs, so a crafted dump can supply the command. |

It also refuses network locations, meaning UNC paths and URLs, in `dump_path`, `list_dumps`'
`directory_path`, and per-call `symbols_path`. Opening one sends your Windows credentials to that
server. Configure symbol servers with `--symbols-path` or `_NT_SYMBOL_PATH` instead. For the same
reason it refuses a `connection_string` that opens a named pipe on another machine:
`npipe:server=<host>` or `spipe:` for `open_cdb_remote`, and `com:pipe,port=\\<host>\pipe\...` for
`open_kd_session`. `tcp:` remotes, KDNET `net:` targets and pipes on this machine are allowed.

A refused token is refused wherever it appears in the command, even in a quoted breakpoint
command or behind a thread prefix with no space after it, such as `~0e.shell`. Your own `--init-command` list is not restricted, so load extensions there. This is a
deny-list, not a sandbox: it narrows what a prompt injection can reach, but review what the model
runs on a dump you do not trust.

## Init commands

Use `--init-command` to run your own debugger commands on every session, for example to load a
debugger extension. They run right after the session opens, before the triage commands, so
triage can already use the extension. Their output leads the result under `Initialization`.

```json
"args": [
  "--init-command", ".load C:\\Extensions\\myext.dll",
  "--init-command", "!myext.version"
]
```

Without `--init-command`, the server reads `MCP_WINDBG_INIT_COMMANDS` from its environment, one
command per line:

```json
"env": {
  "MCP_WINDBG_INIT_COMMANDS": ".load C:\\Extensions\\myext.dll\n!myext.version"
}
```

The commands run on every `open_*` tool, dump and live alike, so keep them target-safe. When
`open_cdb_remote` leaves a running target running, they wait and run before the first command
that stops it.

For commands that only make sense on a kernel target, such as reading the OS version from the
kernel, use `--kernel-init-command` or `MCP_WINDBG_KERNEL_INIT_COMMANDS` instead. These run after
the shared ones, on `open_kd_session` and on kernel dumps (`MEMORY.DMP`, kernel minidumps), whether
opened with `open_kd_dump` or `open_cdb_dump`. The dump's file header decides, not the tool.
User-mode dumps and `open_cdb_remote` skip them.

## Debugger log

Use `--log-dir` to keep everything each session's debugger prints, including what a running
target prints between tool calls, such as kernel debug output:

```json
"args": ["--log-dir", "C:\\DebugLogs"]
```

Each session writes `<session_id>.log` in that folder, one timestamped line per output line, and
the model reads it back with [`read_debugger_log`](tools.md#read_debugger_log). To follow a
session yourself while it runs:

```powershell
Get-Content C:\DebugLogs\cdb-1a2b3c4d.log -Wait -Tail 50
```

The files are raw debugger output: a [filter script](#filter-script-hooks) does not apply to
them, only to what `read_debugger_log` returns. A log stops at 64 MiB, and the server never
deletes one, so clean the folder up yourself.

## Output limit

A command's output is cut at 2000 lines, and the result then ends with
`... output truncated at 2000 lines ...`. That stops a runaway command from growing without
limit, but some commands print more than that on purpose: `lm kv` on a kernel dump prints a block
per loaded module and runs to several thousand lines. Use `--max-output-lines` to raise the limit:

```json
"args": ["--max-output-lines", "10000"]
```

Without `--max-output-lines`, the server reads `MCP_WINDBG_MAX_OUTPUT_LINES` from its environment:

```json
"env": {
  "MCP_WINDBG_MAX_OUTPUT_LINES": "10000"
}
```

`0` removes the line limit. A single line is still cut at 16384 characters either way. Both
limits also hold on a multibyte code page, where output is read from a Unicode log. The
server refuses to start on a value that is not a whole number, 0 or more.

## Filter script hooks

Use `--filter-script` to load a small Python helper that rewrites **tool text only**, for
example to [redact PII](../scenarios/redaction.md) before it leaves the machine. The script
never sees the full MCP JSON-RPC envelope, which keeps the hook surface small and avoids
protocol interference. It
runs in-process with the server, so treat it as trusted code.

The script may define either or both of these functions:

```python
def process_input(text, context):
    return text


def process_output(text, context):
    return text
```

- `process_input` is applied to string-valued tool arguments before the tool runs.
- `process_output` is applied to `TextContent.text` values returned by tools before they go
  back to the client.
- `text` is always a plain `str`.
- `context` includes `hook`, `tool_name`, `transport`, and `call_id`.
- Input callbacks also receive `argument_path` such as `$.command` or `$.payload.notes[0]`.
- Output callbacks also receive `content_index` for the returned text item.
- `call_id` is stable for the lifetime of one tool invocation, so input and output for the
  same call can be correlated.
- A hook may return `None` to leave the text unchanged, or a replacement string.

Example redaction filter:

```python
def process_input(text, context):
    if context["tool_name"] == "run_cdb_command" and context["argument_path"] == "$.command":
        return text.replace("user@example.com", "[redacted-email]")
    return text


def process_output(text, context):
    return text.replace("user@example.com", "[redacted-email]")
```

Start the server with the filter enabled:

```bash
mcp-windbg --filter-script C:\filters\pii_redaction.py
```
