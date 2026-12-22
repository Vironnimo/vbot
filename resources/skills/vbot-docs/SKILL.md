---
name: vbot-docs
description: "Configure and inspect vBot, the app you run in: Agents including yourself, settings, and what it records, such as Sessions, usage and logs. Use when asked to find, install, test or troubleshoot an integration for yourself, or when a task reads or changes anything vBot holds, also when your Tools show too little or you would open its data files. Not for editing vBot's own source code."
---

# vBot

With a shell Tool, run the documented `vbot` commands as written, including in a restricted Session. Without target options the CLI reaches the server that runs you, so a saved change applies there at once, also to yourself.

Use `vbot help` to list areas and `vbot help <area>` to see an area's actions without running it. For exact arguments, use `vbot help <area> <action>`. Use only commands and flags that help shows.

## Do the task

1. Use the Session recipes below, or read the reference for the task from the table. Done when you know its commands and which flags replace a whole value.
2. When you need a target's id or current values, inspect it with its `list` or `show` command and reuse the exact ids it prints. Before you replace a Skill, a prompt block or an automation prompt, read its complete content; list output shortens it.
3. Change only what the request names. Omitted update flags leave a field unchanged; list and policy flags, such as `--allow`, `--tool-allow` or `--sources`, replace the whole value, so repeat every entry to keep. The references name the commands that clear omitted options.
4. Read the result before you report. `[OK]` means the command finished, `[WARN]` names pending work or a limit, `[ERROR]` a failure. A saved setting is not yet working behavior: an Agent without an effective Model cannot run, an enabled Channel can fail to connect, an accepted update or restart has not finished. Report what the output shows.

Find recent Sessions with `vbot session list --limit 5` (add `--no-cron`, `--no-subagents`, `--no-reflections`, `--no-channels`, `--agent`, `--project`, or `--no-project` to narrow it). Pass the returned ids to `vbot session usage <session-id>...` for tokens and costs, or to `vbot session show <session-id> --summary` for compact activity. Summaries name their Sub-Agent Sessions; read those by id when the task needs them.

For a script that processes Chat Models, run `vbot model list --task chat --limit 20 --json` and read `result.models` from stdout. Pass each non-null `result.page.next_cursor` back with `--cursor`, keeping the filters and target. Use `vbot model list --task chat --all --json` when you need every matching Model at once. Other commands can return different fields. For example, `vbot session list --json` puts `sessions` and `next_cursor` at the top level.

For a named wake phrase, find its model id with `vbot wakeword show`. To keep that phrase in this Session, use `vbot wakeword set --phrase <model-id> --session this`. Use `--session active` to follow the Agent’s current Session. Omit `--phrase` only when the user asks to change the default or all wake phrases. Existing overrides stay in place. If the scope is unclear, ask before changing the default. For a specific Desktop, add `--computer <id>` from `vbot wakeword list`.

For finding past conversations by content, use `session_search` first. Read `references/session-search.md` for Session filters, transcripts, exact Tool Results, or when search excerpts lack the evidence.

| Task | Read |
|---|---|
| Create an Agent for a purpose, rename an Agent, Agent settings, permission profiles, the Tool catalog, Tool and Skill permissions, delegation | `references/agents.md` |
| Write or revise an Agent's SOUL.md: its role, how it works, its voice, its boundaries | `references/soul.md` |
| Projects and their Agents, Session settings, Computer access, pins, permissions and notifications, creating or managing Sessions, archived Agents, Projects and Sessions | `references/projects-sessions.md` |
| Send a message to an Agent and read its answer, with files or in a throwaway Session, continue one of its Sessions, set Model options while sending a message, or help the user open the terminal TUI | `references/chat.md` |
| Session lists, consumption, compact activity, transcripts, exact Tool Results and extended conversation search | `references/session-search.md` |
| Import Sessions or Memory from another coding agent into vBot | `references/external-import.md` |
| Provider keys, logins and limits, favorite Models, voices, local and remote Task Models, and image, video or music generation settings such as quality, image count or video length | `references/providers.md` |
| Settings, System Prompt blocks, Extension settings and enabling or disabling an Extension | `references/configuration.md` |
| Wakeword routing, Desktop selection, Agent and Session defaults or overrides per wake phrase | `references/extensions/wakeword/docs/usage.md` |
| Write or change an Extension's Tools, hooks, Commands or settings | `references/extensions.md`; for its own Sessions, then `references/extension-pages.md` |
| Add or replace UI controls, build an Extension page, use product services, add a Provider or Channel platform, or add a local Desktop capability | `references/extension-platform.md`; for page lifecycle or owned Sessions, then `references/extension-pages.md` |
| Find, compare, install, test, troubleshoot or remove an MCP server for an app | `references/extensions/mcp/docs/usage.md` |
| Use or configure an installed Extension, its CLI operations and setup | `references/extension-index.md`, then the guide for the requested task |
| Connect or create Telegram bots, invite people or groups, manage Channel access, tokens or platform settings including Extension platforms | `references/channels.md` |
| Automations, schedules, Calendar event ids, program tasks, startup, Run results, unread alerts and delivery | `references/cron.md` |
| Install a Skill from a link, archive or folder; inspect, author, share, disable or pin Skills; review their history; restore deleted Skills; Librarian passes over an Agent's own Skills | `references/skills.md` |
| Personal Memory for an Identity Agent, shared Project Memory, change history and restoring entries | `references/memory.md` |
| Server background activity, Recall indexing, logs, Provider traces, speech debug recordings, usage statistics and server performance | `references/diagnostics.md` |
| Inspect or finish shared first-run setup, help the user reopen the guide, or install and manage SearXNG | `references/server.md` |
| Server start/stop/restart, update, version selection, rollback, uninstall, Autostart, Desktop, Doctor, access mode, paired devices and user permission approvals, reaching another vBot server and signing in to it | `references/server.md` |
| Named credentials and the Secret Store, database health, data snapshots, configuration backups and recovery | `references/data-store.md` |
| Agent Secrets that Agents use as `{{secret:NAME}}`: which Agents can use them and where, waiting Secret requests, Secret Sources such as password managers | `references/agent-secrets.md` |
| Filesystem investigation, data location, backups or manual repair | `references/system-layout.md` |

Read a reference with the `skill` Tool using `name: "vbot-docs"` and its relative `file_path`. When no row fits and a shell is available, use `rg` in the loaded Skill's `references` folder to find the command, flag or term.

## Inputs, credentials and failures

- Pass multiline text with `--file` from a file on the CLI's computer, encoded as UTF-8 (with or without a BOM) or UTF-16 with a BOM. Pass JSON arrays or objects as one argument; when the shell breaks the quoting, pipe the value to the command's stdin option. For a manual repair of a user-editable configuration file, follow `references/system-layout.md` and check the result with `vbot doctor config`.
- For Telegram bot tokens, start the protected setup in this Session (`references/channels.md`). Pass other credentials only on the stdin of the command made for them. vBot keeps credentials in its encrypted Secret Store and ignores `.env` files. Never put a credential in an argument, a file or a reply. When the user needs to enter another credential, give them `vbot data-store secrets set <NAME>` or the area's stdin command to run in their terminal. Never ask for the value or offer to take it in the chat, because the chat history keeps it. A value you use yourself in a task, such as a password or an API key for a script, is an Agent Secret instead (`references/agent-secrets.md`).
- If a command fails, read its error. A syntax error points to the command's help. A `Next:` line suggests how to inspect the target or recover. Inspect the target before you repeat a change, because earlier steps of a failed command can already be saved.
