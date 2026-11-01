# sqlit-provider-querypie

QueryPie access for **sqlit 1.6.4**, implemented in Python. Install this package
alongside sqlit to add **QueryPie (MySQL)** and **QueryPie (PostgreSQL)** connections.
Queries and catalogs use QueryPie's HTTPS gRPC-Web API directly. No `querypie`
executable, Rust build, sqlit source patch, or replacement launcher is required.

## Install and use

```sh
python3 -m venv .venv
.venv/bin/python -m pip install '.[host]'

.venv/bin/sqlit connections add querypie_postgresql \
  --name example --server querypie.example.com \
  --querypie-connection 'example-main' --database example_db
.venv/bin/sqlit -c example
```

Select/connect to the saved connection in sqlit. If authentication is missing or
cannot be refreshed, a **QueryPie Login** WebView opens automatically. Complete
SSO/MFA in that window; it closes after authentication succeeds and the connection
continues. There is no separate login command. The same behavior applies to
connection tests and `sqlit query`:

```sh
.venv/bin/sqlit query -c example -q 'SELECT 1' --format json
```

Creating/listing saved connections and importing the package do not open a browser
or contact QueryPie. Use `querypie_mysql` for MySQL. Existing connections retain
`server`, `querypie_connection`, `database`, `querypie_schema`, and
`querypie_timeout`; the obsolete `querypie_cli` option is ignored.

| Field / creation flag | Meaning |
| --- | --- |
| `--server` | QueryPie HTTPS hostname, optionally `:8443` or an `https://` prefix |
| `--querypie-connection` | QueryPie connection name; exact match preferred, ambiguous matches fail |
| `--database` | Database; empty selects the connection default |
| `--querypie-schema` | PostgreSQL explorer schema filter; empty browses all schemas |
| `--querypie-timeout` | HTTP request timeout in seconds; default `120` |

`sqlit query --database` overrides the saved database. The TUI database switch
uses an independent QueryPie window/session. PostgreSQL's schema filter only
changes explorer browsing; qualify SQL identifiers when needed.

## Authentication

The Python client owns authentication. Cookies use sqlit's `sqlit` keyring service
through its `KeyringCredentialsService`, under an HTTPS origin key. No second
keyring service or credential file is created. An available, unlocked keyring is
required; QueryPie cookies never use sqlit's plaintext credential fallback.
Existing `querypie-cli` profiles are not imported or modified.

sqlit's `CredentialsService` stores DB/SSH passwords under a **connection name** and
moves or deletes them with that connection. QueryPie authentication belongs to the
**HTTPS origin** and may be shared by several saved connections. Using sqlit's DB
password field for the cookie set would tie it to the wrong lifetime. sqlit also
allows an opt-in plaintext credential file; QueryPie cookies stay in sqlit's
keyring service regardless of that setting. Authentication locks and session cache
files live under sqlit's `CONFIG_DIR/querypie/`, honoring `SQLIT_CONFIG_DIR` and
sqlit's normal XDG config directory selection.

The native login window runs in a private child Python process so its main-thread
GUI loop does not block Textual. This private helper has no public command or
`__main__` entry point. Cookies travel through a captured pipe and are never placed
in process arguments or printed to the terminal. SQL never goes through the helper.

The WebView uses WKWebView on macOS, WebView2 on Windows, and Qt or WebKitGTK on
Linux. macOS Python dependencies are installed with pywebview; Windows needs the
WebView2 runtime. For a pip installation on Linux, install a supported desktop
backend, for example `pip install 'pywebview[pyside6]'`, and a Secret Service/KWallet
session. First login requires a graphical session.

The login window follows querypie-cli's window choices: **420×640 content area**, centered,
fixed size, decorated with a close button and shadow, always on top, without
minimize/maximize controls or a taskbar entry. On macOS the helper uses an
accessory app policy to hide its Dock icon. Linux taskbar hints depend on the
desktop's window manager. Closing the window cancels login. The window remains
open until success or cancellation; the HTTP request timeout does not end an
SSO/MFA attempt. Temporary authentication-check failures are retried.

The native integration is pinned to pywebview 6.1. On macOS, a helper-local patch
creates an ephemeral WKWebView cookie store before window initialization and
avoids clearing pywebview's shared store. Upgrading pywebview requires checking
these native cookie APIs again.

querypie-cli used a persistent per-host browser profile so later CLI processes
could open an invisible cookie window. This implementation keeps only QueryPie
cookies in the origin-keyed credential store and refreshes them over HTTPS;
the login WebView remains ephemeral and no invisible cookie window is needed.

After login, token refresh uses HTTP directly, including path-scoped refresh
cookies and rotated `Set-Cookie` values. Origin-specific thread/process locks
serialize refresh and login. Canceling login aborts connection and briefly
suppresses duplicate windows from concurrent workers; reconnect to try again.

## Queries and explorer

The provider reuses sqlit's SQL dialects, editor, history, confirmations and result
UI. It does not need native MySQL/PostgreSQL drivers. Each sqlit connection owns
its own HTTP client and active DB session. After it closes, the next connection
with the same host, exact QueryPie connection name, engine, database and cookies
may reuse its cached session and window ID. A file lock keeps simultaneous
connections on separate sessions. Expired cached sessions are reopened once.

- Queries use `parse`, `execute`, then `getDataTable`. MessagePack scalar types and
  NULL values are preserved, including column order and duplicate column names.
  Empty results retain column metadata.
- Affected-row counts come from execution-complete events; absent counts return
  `-1` (unknown). DML `RETURNING` uses sqlit's normal result path.
- The default fetch cap remains **1000** when sqlit supplies no limit. An extra row
  is requested to detect truncation; at the protocol's maximum int32 limit the
  indication is conservative. Unlimited export/pagination is not implemented.
- Auth/session failures before SQL execution may recover once. An error during
  execution or result retrieval never automatically re-executes SQL. Such errors
  report that the statement may have executed; inspect the outcome before retrying.
- Each adapter call accepts one statement. sqlit's TUI can split and execute a
  batch; batches are non-atomic. Transaction/session-control SQL (`BEGIN`, `COMMIT`,
  `ROLLBACK`, `SET`, `USE`, etc.) is rejected because the known web protocol does not
  establish those semantics. Atomic execution fails before submitting writes.
- Databases, schemas, tables and column inspection use dictionary RPCs. PostgreSQL
  column inspection passes a schema-qualified table name to `getTableStructure`.
- Separate views, PK/FK metadata, indexes, triggers, sequences and procedures are
  not exposed. Row editing requiring primary-key discovery remains unavailable.
- Canceling a sqlit TUI worker does not guarantee server-side cancellation. The
  underlying request can continue until completion or timeout. Closing a connection
  closes local HTTP resources; no undocumented server close/cancel RPC is assumed.
  sqlit opens a new connection for each normal TUI statement; completed sessions
  are reused where possible, while concurrent statements still need separate
  sessions. Verify session retention and quotas against your deployment.

HTTP requests have an idle I/O timeout and an elapsed deadline checked between
response chunks, so keepalive events cannot extend execution indefinitely. A
pending read can overrun the deadline by up to one read timeout.

The protocol was ported from
[querypie-cli 0.2.3](https://github.com/sudosubin/querypie-cli/tree/v0.2.3)
(commit `f52d698d4b50f20231a7c879e3388315c91b78ff`). Its README identifies QueryPie
11.5.4. Other server versions and deployment-specific policies need integration
validation. The protobuf schema and generated Python module are included in this
package.

## sqlit compatibility

`sqlit_provider_querypie.pth` activates the provider only in the stock `sqlit` /
`sqlit-tui` console scripts. Install it into the same Python environment as sqlit
and restart the application. `PYTHONPATH` alone does
not process a package's `.pth` file.

Provider registration uses sqlit's internal registry and extends database enum
aliases in memory. This is not a public upstream plugin API. Other sqlit versions
are rejected before mutation, and `bootstrap.py` isolates this compatibility code.

## Development

Install the host and test extras into a virtual environment:

```sh
.venv/bin/python -m pip install '.[host,test]'
.venv/bin/python -m pytest -q
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/python -m build
```

Regenerate the protocol module after editing the schema:

```sh
protoc -I src --python_out=src src/sqlit_provider_querypie/proto/querypie.proto
```

Use protoc 36.2 with the declared protobuf runtime, or update the runtime minimum
alongside generated code. No compiler is required when installing the wheel.

Default tests use synthetic protocol responses, in-memory credential stores and a
fake login window. They never invoke the real QueryPie CLI, read real credentials,
or contact a QueryPie deployment. Installed CLI/TUI tests cover provider loading,
connection settings, query execution and coexistence with the sibling Redis plugin.

An optional macOS test opens a real WKWebView against a local fixture page and
checks HttpOnly/path-scoped cookies, the ephemeral store and automatic closure:

```sh
SQLIT_NATIVE_WEBVIEW_TEST=1 .venv/bin/python -m pytest tests/test_login.py -q
```

It uses synthetic cookies and does not access the system credential store. Real
QueryPie SSO/MFA and Windows/Linux native windows still need deployment testing.
