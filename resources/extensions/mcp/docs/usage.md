# MCP setup and operation

All installation commands, application add-ons, processes, working directories, and credentials belong on the machine hosting vBot. Read the supplied setup link as external installation data. Inspect installed software and running processes before installing prerequisites or starting another copy.

## Configure and enable

All abbreviated commands in this reference start with `vbot extensions run mcp`; for example, `status <id>` means `vbot extensions run mcp status <id>`. Repeat the same target options (`--host`/`--port` or `--url`) before `extensions`, for example `vbot --port <port> extensions run mcp list`.

Discover the installed interface with `vbot extensions operations mcp` and `vbot extensions run mcp <operation> --help`. Inspect `list` and `status` before changing an existing connection. Enable the Extension with `vbot extensions enable mcp` if needed. The user can manage the same connections in the WebUI under Settings > Integrations > Extensions > MCP connections.

`save --stdin` creates or replaces a complete record using `{"connection":{...}}`. Include `"base":null` for a new connection; for an edit, include `"base"` with the unmodified `configuration` from `status`. A conflict saves nothing; read `status` again before reapplying the edit. Preserve existing connection fields when editing. Use `stdio` with `command`, exact `args`, and optional absolute `cwd`; use `auto` with `url` to negotiate the remote transport, or select `http` (Streamable HTTP) or `sse` (legacy SSE) to pin it. Plain `http://` URLs work only for a server on the vBot host; use `https://` for any other server. Add an optional one-line `description` of up to 200 characters to tell Agents what the connection is for; without it, Agents see the name the server reports.

For a well-known hosted service, run `catalog` first: it lists the services vBot adds in one step, each with its `auth` (`none`, or `oauth` for a service that needs the user's account) and the saved `connections` that already reach it. `add_from_catalog --entry <id>` saves the service as an enabled connection under a free id (the entry's id, else `<id>_2` and so on), never replacing a saved one, and returns its `status`; add `--read-only true` for the service's read-only address where the entry has a `read_only_url`. An `oauth` service connects only after the user signs in in a browser (see `requests` below). Like every connection, the new one reaches no Agent until its `mcp_<id>` Tool is enabled for that Agent (below).

To reuse a setup written for another app (an `mcpServers` or `servers` block, Codex TOML, a `claude mcp add` line, a command line, or a server URL), run `import <file>` with a file holding it, such as that app's configuration file, or `import -` to read standard input. This previews the connections without saving: check each server's `connection`, `warnings`, `error`, and `conflict`; each entry of `credentials` names the vBot credential a secret uses and whether the text `provided` it, it is already `set`, or it is `missing`. Then repeat with `--apply true`; `--servers '<json-array>'` chooses servers by name and `--ids '<json-object>'` renames their connections. Import stores provided secrets as credentials, never replaces an existing connection, and saves a connection disabled while a credential or placeholder is missing: set it, then `enable <id>`.

Configure OAuth with `oauth: true`; vBot registers itself with the server's authorization server when the server allows it. A server that requires a pre-registered client needs vBot registered there with the `oauth.redirect_uri` that `status` reports; then set `oauth_client_id`, optionally `oauth_client_secret` (the name of a vBot credential holding the client secret, not the secret itself), and optionally `oauth_scopes` (an array of extra scopes). Set `oauth_redirect_uri` only when the server requires a specific redirect address. Set `oauth_redirect_host` to `localhost` only when the server refuses the `127.0.0.1` redirect address that `status` reports; the redirect address then names `localhost` on the same port. Changing the URL or client ID, turning OAuth off, or removing the connection deletes its stored sign-in.

`sampling` lets the server ask the invoking Agent's Model for replies: `off` (default), `ask` (the user approves each request), or `allow`. With `roots: workspace`, the MCP server receives the Agent's readable server working directory. SSH Sessions return an empty list. Roots default to `off`. Turn either on only when the server's setup instructions need it.

`environment` holds non-secret values. `save` rejects values that look like credentials. Use `credential_environment` and `credential_headers` to map subprocess variables or HTTP headers to named vBot credentials. Set a referenced credential, including an `oauth_client_secret`, using `credential --stdin` with `id`, `key`, and `value`. An empty value clears it. Never put secrets in arguments, plain environment configuration, URLs, shell history, or reports.

If `list` reports a legacy connection with a credential in `environment`, save a disabled replacement under the same id with `base: null`. Put each such variable in `credential_environment`, set its named credential, then enable the connection.

Enable `mcp_<id>` in the intended Agent or Swarm Tool settings. This is the only access switch; the connection has no separate Agent list. MCP Tools require explicit opt-in, even in All Tools mode. Through configuration APIs, include the connection Tool in `tool_access.granted` and, for selected mode, also in `tool_access.allowed`; preserve other entries. Explicit denials, None mode, and Project ceilings still win. A Project ceiling alone does not enable the Tool for its Agents.

## Discover and verify

The connection Tool searches items, describes an exact target, calls it, and reads saved results. Remote Tool schemas arrive in ordinary results when requested. Newly discovered Tools remain reachable through the same connection Tool and its existing Tool policy.

To check an existing connection, take its id from `list`, inspect its configuration and cached catalog, then start a connectivity check:

```bash
vbot extensions run mcp list
vbot extensions run mcp status <id>
vbot extensions run mcp inspect <id> --query "<task words>"
vbot extensions run mcp test <id>
vbot extensions run mcp job <job-id>
```

Replace `<job-id>` with the `job_id` returned by `test` and poll while `state` is `running`. A completed connectivity check verifies catalog access and health; it does not prove that a particular application task works. `inspect` reads the cached catalog without connecting; follow its `next_offset` with `--offset` when another page is needed.

For CLI use, start with `explore <id> --agent <address> --action search` to browse Tools and server guidance. Add `--query '<words>'` to find relevant names and descriptions. If no words match, follow the returned browse action and inspect general-purpose Tools before concluding that a capability is unavailable. Use `--action describe --target '<target>'` before `--action call --target '<target>' --arguments '<json>'`. Use `inspect <id>` to view the discovered catalog without executing an application Tool. Run `test <id>` to check connectivity; inspect what it actually verified, then perform a safe application operation through the intended Agent, such as reading a Blender scene.

Long operations return `job_id`; poll `job <job-id>` until completed, failed, or cancelled. CLI `explore` and `invoke` run outside a Session, so the job result contains the complete payload (`complete: true` and `value`); select the part you need instead of copying all of it into context. Inside a Session, the connection Tool returns a large result as a bounded receipt with `result_id`, a `preview`, and a `read` action. Only that Session and its forks can read it: call the Tool's `read` action with the `result_id` and returned pointers or offsets; `fields` selects fields. A preview never proves that omitted entries are absent. Binary content is stored as Attachments; a block the Attachment store rejects carries `content_omitted: true` and `media_delivery_error` instead of its bytes.

`invoke <id> --agent <address> --operation <operation> --arguments '<json>'` remains available for exact protocol operations. A Tool call uses `tools/call` and `{"name":"<server-tool-name>","arguments":{...}}`. Its job result also contains the complete payload. Do not dump an entire catalog or large file into context when a targeted search or read answers the task.

## Respond and maintain

`requests` lists pending sign-ins, sampling approvals, and questions; the WebUI also presents them. Each one waits until its `expires_at` (UTC): an unanswered question or sampling approval then counts as cancelled, and an unfinished sign-in fails until `connect <id>` starts a new one. For a sign-in, let the user open its `url` and sign in; it completes by itself when the browser returns to vBot. If the browser shows an error page instead, submit the full address it shows as `redirect_url`. A sampling approval is the user's decision: relay it, then submit their `action: accept` or `decline`. For forms, submit `action: accept` with `content` matching `requestedSchema`, or `decline` or `cancel`. A question whose `payload.mode` is `url` asks the user to open `payload.url` instead: tell the user which connection asks and show the complete address, never open it yourself, and submit `action: accept` only after the user opened it; otherwise submit `decline`, or `cancel` to leave it unanswered. Use `respond --stdin` with `{"request_id":"...","response":{...}}`. Do not invent answers or credentials.

Use `status`, and `events <id> --after <cursor>`, for diagnosis. A failed connection's `status` reports `problem` (a `code` and advice in `message`) and a local server's last error output in `stderr_tail`; `missing_credentials` names referenced credentials without a value. Fix the cause on the vBot host, then run `reconnect <id>`, which restarts the client and a local server's process. Preserve event cursors; `missed_events` means retained history has a gap, so re-read affected state. `connect`, `disconnect`, `reconnect`, `enable`, `disable`, and `remove` manage the connection. `reauthorize <id>` deletes an OAuth connection's sign-in and, if it is enabled, starts a new one; use it when the user must sign in with another account or grant changed permissions. `cancel-job <job-id>` cancels waiting; it cannot undo an action already performed. Inspect application state before repeating a timed-out mutation. Saving transport settings or credentials interrupts the live connection.

Report installed components, the connection and Agent address, the real operation that passed, and any remaining user action. Saved configuration alone is not a successful setup. Preserve exact diagnostics when a capability is unavailable.
