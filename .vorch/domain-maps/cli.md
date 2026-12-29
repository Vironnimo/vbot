# CLI

The command-line Accessor serves people, scripts and Agents. It owns command parsing, server targeting, local process control, output and full-screen terminal conversations.

## Overview

Management operations use the local or remote target server's RPCs. Keep business rules on the server and never edit its runtime files directly from a management command. Local responsibilities are server lifecycle, `home`, launching `desktop`, `doctor`, documented data-store maintenance and installation management (`cli/application/`). Development checkouts refuse installation operations, including update, rollback, removal, data reset and autostart.

Keep ordinary commands safe for automation. `tui` and interactive `setup` use Textual and require terminal stdin and stdout. `setup --browser` opens the WebUI. With a terminal, `chat` can open the TUI instead of submitting a message when given just a conversation selector (`cli/chat.md`).

## Terms

### Update channel
The publication stream an installation follows, either releases or rolling builds of `main` (`cli/application.md` -> Update operation). Distinct from a messaging Channel (`channels.md`).

### Development checkout
A Git checkout running vBot from source for development and tests, including a Worktree (`.vorch/PROJECT.md` -> Development). It is separate from a packaged installation.

## Interfaces

- `cli/main.py` exposes `cli.main.run` with injectable operations. `cli/parser.py` composes the grammar and `_commands.py` tries installation dispatch before loading the selected area's dispatcher. The area's `*_management.py` builds RPC parameters and formats results. It checks CLI input shape and can reject a local no-op before dispatch.
- Help and parse errors must load no HTTP, database, Settings or Session stack. Keep parser and output imports light. Take choices and bounds from import-free leaves such as `core/channels/_choices.py` and load `httpx` and `psutil` only where needed (`tests/cli/test_startup.py`).
- Use `vbot <area> <command> [target] [options]`, with nested groups when needed. Primary identifiers are positional, secondary parameters are flags. Only explicit aliases execute. Never apply a suggested correction automatically. Reject abbreviated options and contradictory changes before dispatch. Bare groups in text mode and `vbot help [path]` show help without effects.
- Pass `agent@project` unchanged to the RPC for Session and Automation targets and `chat --agent`. The server parses the address once with `core.projects.parse_agent_address`. Display Project Agents in address form. Bare names identify Identity Agents. `session link-channel` takes only a bare Agent id.
- `cli/rpc_client.py` wraps `/api/rpc` responses in `RpcPayload`. Preserve the original `RpcFailure` in `CommandResult.failure` across composite actions and candidate lookups. Delivery evidence concerns only that RPC. An earlier step may already have succeeded. Retain its outcome. The shared transport never retries on delivery uncertainty. For deduplicated message retries see `cli/chat.md` -> Run following.
- Use `cli/_server_target.py` for address resolution, probes and local listener matching. `cli/server_client.py` attaches credentials for RPC, Run streams, TUI, tray and Device commands. The exception is `devices logout`, which sends the exact stored Device token through `cli/device_pairing.py` (`cli/server-access.md`). The server decides access (`access.md`).
- The App Agent and restricted shell use the same parsed commands, bound to the serving instance. When adding commands that read files or change access, cover the review of the actual operands before effects (`cli/app_agent.py`, `cli/_shell_cli.py`, `permissions/approvals.md`).

## Conventions

- Every command needs an explicit outcome. Name the action and target for mutations. Return enough structured state on reads to choose the next command. Preserve server RPC codes and messages. Suggest inspections using failure codes and submitted identifiers, never by parsing message text. Recovery must keep the same target, scope and Agent address and must not run a suggested action.
- Exit codes are 0 for success, 1 for an operation or RPC failure, 2 for usage errors or CLI refusal before execution and 130 for Ctrl-C. Document exceptions such as `server status` on listener conflicts in the command's own file. Interrupting a wait stops local reporting and does not prove cancellation or rollback.
- `_output.with_command_output` owns presentation, progress and exit status. Management data goes to stdout, progress and recovery to stderr. Noninteractive commands support `--json`. Preserve existing machine-readable schemas. New commands publish explicit `CommandResult.data` as `result` with `ok`, optional warnings and structured failure evidence. `chat` and `session wait` own their Run output (`cli/chat.md`).
- Use `inline_text` (`cli/formatting.py`) to escape hidden characters in server-supplied names, addresses and codes (Unicode Cc, Cf, Zl and Zp). The TUI strips terminal controls before styling text (`cli/tui.md`).
- When changing command shapes or flags, update the relevant reference in `resources/skills/vbot-docs/` in the same change. Keep the Skill's area table aligned when areas or subcommands change. For update handoff to the originating Session, see `cli/application.md` -> Agent handoff.

## Constraints & Gotchas

- Keep target resolution shared. Do not import the `server` package. Explicit host/port and `--url` are mutually exclusive. A Run ignores ambient `VBOT_SERVER_URL`. Damaged Settings must not silently redirect inferred targets to the installed instance.
- All CLI HTTP, including probes and the updater, disables proxy and `.netrc` environment trust (`trust_env=False`) to prevent diversion of credential-bearing requests. Use `verify=ssl_context_for(url)` (`runtime/outbound-tls.md`).
- A quick probe timeout cannot establish absence. Identify vBot by the `/health` contract in `server.md`. For startup, update and restore use `server_management.classify_server`. Start only on `absent`. Stop only the local process identified by the target's control record (PID and creation time). See `cli/server-lifecycle.md` -> Health outcomes and process control.
- Never log secrets or echo submitted credentials. For intentional disclosure see `cli/agent-secrets.md` -> Values and `cli/agent-commands.md` -> Automations. Channel tokens, `data-store secrets set` and `agent-secrets` values and secret Extension operation input come from stdin or a hidden prompt, never argv. `provider set-key <id> <api-key>` accepts a direct value for Agents configuring local instances. Custom Provider save also accepts `--api-key`. `extensions set` accepts a positional secret field value or `--stdin`. Pass these only to the intended RPC. Prefer stdin to avoid shell history and process listings.
- The default secret reader in `cli/_input.py` decodes UTF-8 stdin with an optional BOM and strips trailing CR/LF. Text Agent Secrets preserve line endings (`cli/agent-secrets.md` -> Values). Decode errors fail normally, without legacy code page fallback.

## Agent-facing text

This domain owns the bundled `vbot-docs` Skill (`resources/skills/vbot-docs/`) and the CLI refusals and recovery texts Agents read, such as `agent_busy` in `cli/_recovery.py`. Before you change, add or delete a sentence of them, read `cli/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read when the task matches.

- Adding a command, changing shared parsing, aliases, help, output modes, progress, recovery, catalogue paging or continuations -> `cli/commands.md`
- `server start|stop|restart|status` without an installation, health probes or process classification (also for installations and snapshot restore), stop and kill behavior, lifecycle logging, `home` or `desktop` -> `cli/server-lifecycle.md`
- Target selection, port and URL resolution, RPC timeout and failure handling, connection credentials, Device sign-ins or `vbot devices` (approve, pair, logout) -> `cli/server-access.md`
- `vbot data-store` (status, snapshots, incidents, unregister, config backups, secrets) -> `cli/data-store.md`
- `vbot agent-secrets` -> `cli/agent-secrets.md`
- `vbot approvals` or reviewing access and file operands in a restricted Run -> `permissions/approvals.md`
- The App Agent's CLI Tool and its review boundary -> `tools/vbot.md`
- `vbot chat`, `session wait`, Run following or their output -> `cli/chat.md`
- `vbot wakeword` and Desktop selection -> `desktop/voice.md`
- `vbot archive` or what deleting commands (`agent delete`, `project rm`, `session delete`) print -> `cli/archive-commands.md`
- the `agent`, `permission-profiles`, `project`, `session`, `automation`, `memory`, `skill` or `librarian` commands -> `cli/agent-commands.md`
- the `provider`, `model`, `task-model`, `channel`, `extensions` (including management operations), `prompt`, `log`, `config`, `doctor`, `tool`, `debug`, `activity`, `recall`, `performance` or `statistics` commands -> `cli/system-commands.md`
- full-screen terminal conversations, shared setup, Textual interactions, terminal transport or TUI recovery -> `cli/tui.md`
- optional service provisioning and lifecycle (`service`) -> `cli/application/services.md`
- `application`, installers, packages and their CI publication, update channels, durable updates, rollback, Autostart, the systemd unit, uninstall, the tray or extra dependency environments -> `cli/application.md`
- External history reads, imports and continuation -> `external-history.md`
- Changing CLI refusals, recovery text or the bundled `vbot-docs` Skill -> `cli/agent-facing-text.md`
