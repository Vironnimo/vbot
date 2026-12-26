# MCP setup import

Read for work on the MCP `import` management operation, `resources/extensions/mcp/_importer.py`, the WebUI Import dialog or the editor's quick fill. Connection ownership, saving and credentials stay as described in `extensions/mcp.md`.

## Parsing (`_importer.parse_setup`)

`_setup_syntax.py` owns document and command-line syntax; `_importer.py` owns draft normalization, naming and credential separation. `parse_setup(text, ids)` turns setup text written for other MCP clients into `ImportDraft`s. It is pure: it reads no saved connection and no credential, so a clash with a saved connection appears only as the preview's `conflict`. Text over `MAX_SETUP_CHARACTERS` (200000) or empty text is refused; a leading BOM is ignored.

Recognized input:
- TOML when a `[mcp_servers` table or `mcp_servers = ...` assignment appears (Codex `config.toml`, including inline tables).
- JSON, or JSONC (comments, trailing commas), starting with `{`, `[` or `"`; a fragment such as `"name": {...},` copied out of a larger file is read as an object. Server maps under `mcpServers` (Claude Desktop, Cursor, Claude Code, Windsurf, Gemini CLI, Cline), `servers` with VS Code `inputs` (also nested under `mcp` in VS Code user settings), `context_servers` (Zed, including its earlier `command: {path, args, env}` form) or `mcp_servers`; a single server object; an object whose values are all server objects; an array of server objects with `name`.
- Any other text: one entry per line (`\`, `^` and backtick continuations joined, shell prompts `$ `, `> `, `PS ...> ` stripped, `#` lines skipped). A line is `claude mcp add` or `gemini mcp add` (`-t/--transport`, `-e/--env`, `-H/--header` read; other options reported as ignored), `claude mcp add-json <name> <json>`, `code --add-mcp <json>`, a single URL, or a command line with leading `NAME=value` assignments, optionally after `env`. `split_command_line` keeps Windows paths: a backslash escapes only a quote or whitespace.

Fields: `type`/`transport` (`stdio`/`local`, `auto`, `http`/`streamable-http` spellings, `sse`; anything else is a draft `error`); without one a command means stdio and a URL selects automatic HTTP/SSE negotiation. An explicit transport or an HTTP-specific URL field stays fixed. `url`/`serverUrl`/`httpUrl`; `headers`/`http_headers`, Codex `bearer_token_env_var` (an `Authorization: Bearer ${env:NAME}` header) and `env_http_headers` (header references); `disabled: true` or `enabled: false` mark the draft `disabled`; `description` (whitespace collapsed, cut at 200 characters); `tool_timeout_sec` becomes `timeout` when within the connection limit; `cwd` is kept only when absolute and free of placeholders. Other fields are reported, never guessed.

Names and ids: the entry's name, else one derived from the launched package, image, module or script, or from the URL host (common affixes such as `mcp-server-` and `-mcp` dropped), made unique within the text. The connection id is `connection_id(name)` (lowercase ASCII, digits, underscores, at most 32 characters), unique among the drafts; `ids` replaces it per server name after `CONNECTION_ID_PATTERN` and uniqueness checks. Each draft's connection passes `validate_connection`; a failure is the draft's `error`.

## Secrets and credentials

A secret never enters a connection; it becomes a credential reference, and the draft carries a value it found apart (`ImportedCredential.value`) for the caller to store. Per environment value or header:
- An exact `${env:NAME}` or `${NAME}` reference keeps naming `NAME` (state `reference`); a `:-default` part is dropped with `default_ignored`. Editor variables are not references: `${userHome}`, `${pathSeparator}` and `${/}` get the vBot host's values, others such as `${workspaceFolder}` stay as unresolved placeholders.
- A VS Code `${input:id}` becomes the missing credential `MCP_<ID>_<TARGET>`, described by the input's prompt.
- Otherwise the value is a secret when its variable or header name contains a secret word (`TOKEN`, `KEY`, `SECRET`, `PASSWORD`, `AUTH`, ...) not followed by a describing last word (`PATH`, `URL`, `ID`, `NAME`, ...) and the value is not plain (a switch, a number or an absolute path), or when the value has a known secret shape (`sk-...`, `ghp_...`, `xox...`, `AKIA...`, a JWT, `Bearer <token>`). The classifier in `_credential_fields.py` also protects plain `environment` in ordinary connection saves and loads. Every header is a credential, because connections keep no plain header values. A placeholder (`<...>`, `your_...`, `xxx`, `...`, `changeme`) or an embedded reference leaves the credential `missing`; a real value is `provided`.

Warnings are `{code, message}`: `env_file_ignored`, `ignored_fields`, `directory_ignored`, `default_ignored`, `unresolved_placeholder` (a `${...}` left in the command, an argument, a value or the URL; sets `unresolved`), `placeholder_argument` (sets `unresolved`), `secret_in_arguments` and `secret_in_url` (a secret that stays in plain configuration; both set `exposes_secret`), and `remote_bridge` (an `mcp-remote` bridge whose URL vBot can reach directly). Accessors show the English `message`.

## The `import` operation (`ConnectionManagement._import`)

Arguments: `source` (string with `contentMediaType: text/plain`, at most 200000 characters), optional `apply`, `servers` (names) and `ids` (name -> connection id).

- Preview (no `apply`) stores nothing and returns `{servers: [...]}`, each `{name, id, connection, error, conflict, selected, enabled, unresolved, disabled, credentials, warnings}`. Credentials are `{name, kind, target, state, description}` with `state` `provided`, `set` (a referenced credential the host already has) or `missing`; values never leave the server. `selected`: no `error`, no `conflict`, no exposed secret. `enabled`: no missing credential, no unresolved placeholder, not turned off by the text.
- Apply parses `source` again and takes the named `servers` (an unknown name fails) or else the `selected` ones. An empty choice or a chosen server with an `error` or `conflict` fails the whole call before anything is stored. Rejected persisted records reserve their ids.

Before the first write, apply checks generated credential names against all explicit references and other generated names in the selection, saved connections (even if the value is missing), and host credentials. A collision in either order fails with the credential name and asks for another connection id. Explicit references can share a credential. Preflight, the locked save and rollback compare names with `credential_name_key` (`secrets.md` -> Interfaces), ignoring case on Windows only. Stored references keep their spelling.

Servers save one after another with `replace=False` and the preview's `enabled`, so a connection waiting for a credential or a placeholder is saved disabled. The locked save rechecks that the id and generated credential names are free before storing its `provided` credentials through `await host.set_credential_async(name, value, expected="")`. A competing import, including one with a different id, cannot overwrite the accepted import's credentials. A later failure leaves earlier saves intact. One INFO line `MCP connections imported (connections=<ids> credentials=<count>)` names no value. The result is `{imported: [<saved records>]}`.

An unsuccessful per-server save clears only newly written credential values that
remain unchanged and unreferenced. The host checks both vacancy on creation
and the expected stored value on deletion inside the Secret Store write
transaction. If persistence was attempted, cleanup reads the
saved connections first: a post-commit error or deferred cancellation must retain
the credentials the saved connection uses. If that read fails, cleanup keeps the
values rather than guessing. A failure before persistence therefore remains
retryable without reserving its generated names (`test_mcp_import.py`).

## Agent-facing text

| Text | Reason |
|---|---|
| `MCP import credential {name} is already in use; choose a different connection id` | Prevents a literal imported secret from changing another connection's credential. `team` / `SERVICE_API_KEY` and `team_service` / `API_KEY` both produce `MCP_TEAM_SERVICE_API_KEY`; the key names the collision without exposing either value, and another connection id gives the import its own key. Explicit `${env:NAME}` sharing remains available (`test_mcp_import.py`). |

## Accessors

- WebUI: the MCP section's Import action opens `resources/extensions/mcp/ui/McpImportDialog.svelte`, an lg dialog whose review step has "Edit setup text" at the footer start to return to the text: paste or open a file (a hidden file input behind a button; a late read or failure is ignored after newer typing, another file, or closing), preview, review each server (program or URL, credential states, warnings, `error`, `conflict` as "Name in use"), edit a server's connection id (the preview is read again 400 ms after typing stops; a server whose new id resolved its conflict becomes chosen) and optionally type a value per missing credential. `mcpImportPlan` (`resources/extensions/mcp/ui/mcpSettings.js`) plans the call: `import` with `apply`, then `credential` for each typed value, then `enable` for each connection whose missing credentials were all typed and that is neither unresolved nor turned off.
- WebUI quick fill (`resources/extensions/mcp/ui/McpQuickFill.svelte`, in the new-connection editor): the text is previewed while connection fields and Save are disabled; Cancel stays available and a reply cannot reopen its closed editor. Exactly one server without `error` and without a `provided` secret fills the form (an id or description the user already typed stays), and its warnings and missing credentials show as notes; any other text opens the Import dialog with it.
- CLI: `vbot extensions run mcp import <file>` or `import -` (standard input) previews; `--apply true`, `--servers '<json-array>'`, `--ids '<json-object>'` apply (document arguments: `cli/system-commands.md` -> Extension management operations). Agent guidance: `resources/extensions/mcp/docs/usage.md`.

## Tests

`tests/resources/extensions/mcp/test_mcp_import.py` (each client format, secrets and credential states, never replacing a connection, unreadable text), `webui/src/lib/__tests__/mcpSettings.test.js` (import plan and sequence), `webui/src/components/__tests__/SettingsMcpPanel.test.js` (dialog with a typed credential, quick fill hand-off), `tests/cli/test_extensions_operations.py` (document argument).
