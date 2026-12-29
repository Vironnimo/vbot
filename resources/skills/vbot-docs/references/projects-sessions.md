# Projects, Sessions, Archive

Address form: a bare id (`assistant`) targets an Identity Agent; `agent@project` (`orchestrator@vbot`) targets a Project Agent.

## Projects

A Project points vBot at a repository directory (its `cwd`) and exposes the Agents defined in that repository (its Team). A Project needs no Team. vBot reads the repository and never writes it.

```bash
vbot project add (<path> | --ssh <host> <absolute-path>) [--name <display-name>] [--sources <json-array>] [--model-mappings <json-object>] [--default-agent <agent-id>] [--default-model <provider/model-id>] [--default-temperature <0..2>] [--default-top-p <0..1>] [--default-thinking-effort <effort>] [--auto-instructions on|off] [--folder-instructions on|off] [--auto-load <file>...] [--disabled-project-skills [<skill>...]]
vbot project list
vbot project reorder <project-id>...
vbot project show <project-id>
vbot project set <project-id> [--cwd <path> | --ssh <host> <absolute-path>] [add flags] [--clear-default-agent] [--clear-default-model] [--clear-default-temperature] [--clear-default-top-p] [--clear-default-thinking-effort] [--context-commands <command>...]
vbot project override set <project-id> <agent-id> <field> <value>
vbot project override clear <project-id> <agent-id> <field>
vbot project detect [<path> | --ssh <host> <absolute-path>]
vbot project remove <project-id> [--copy-rooted-agent-files] [--permanent --yes]
```

- `reorder` moves the named Projects to the front in argument order and keeps the relative order of all other Projects. Take their ids from `project list`.
- `project set <project-id> --memory on|off` enables or disables Agent use of the Project's shared Memory. The user can still edit and restore those entries with `vbot memory` when access is off.
- Local paths are on the server's computer; use absolute paths when the CLI runs elsewhere. `detect` without a path inspects the server's working directory.
- The operator can use `--ssh <host> <absolute-path>` with `project add`, `project detect` or `project set <project-id>` for a repository on the SSH host. vBot connects from the server account. Running an Agent in the SSH directory requires an explicit Full Access choice for the Agent or Session and an unrestricted inherited permission ceiling.
- Add a Project with `project add <path> [--name ...]`; vBot detects the repository's Agent and Skill Sources itself. An empty folder is a valid Project with an empty Team. `add`, `show` and `set --cwd` scan the repository and print the Team with a report of anything unclean: a bad or unconfigured Model, a name collision, a name that gives no usable id.
- `--sources` replaces the complete ordered list, for example `[{"id":"claude.agents","enabled":true},{"id":"shared.skills","enabled":true}]`. Copy Source ids from `project detect <path>` or `project show`. Earlier enabled Sources win name collisions; shadowed definitions stay in the report. Newly detected Sources are enabled unless they collide with an enabled Source. A Source entry can carry `agent_paths`, which limits it to those Agent definitions; keep the field when you change switches or order, and remove it to include every detected definition.
- `--model-mappings` replaces the whole mapping from the Model names that repository Agents ask for to vBot Models, for example `{"sonnet":"anthropic/claude-sonnet-4-6"}`; targets must be usable vBot Models. An unmapped name uses the Project or global default and is reported; `inherit` uses the caller's Model when delegated, otherwise the default.
- A Team member's status: `ready` means every reported setting was applied or translated, `limited` that some are unsupported, `needs_attention` that the definition cannot run. An explicit Tool list, including `[]`, supplies the selection. A definition without a Tool list uses vBot's shipped working set. Unsupported command, path, approval or isolation restrictions disable the affected Tools. External hooks and MCP servers from the repository are not started.
- The Project's prompts load the repository's main instruction file on their own: `AGENTS.md`, else the first of `CLAUDE.md`, `.claude/CLAUDE.md`, `GEMINI.md` and `.github/copilot-instructions.md`; `show` names it after `auto_instructions`. `--auto-instructions off` stops that. `--auto-load` lists additional files loaded after it; on `set`, the flag without values clears the list. With `--folder-instructions on`, the default, an Agent that works in a subfolder receives that folder's `AGENTS.md`, `CLAUDE.md` or `GEMINI.md`.
- `set --context-commands` replaces the commands each new Session in the Project runs in its folder; the Agent receives their output with its first message. Quote each command; the flag without values clears the list. A new Project starts with `git --no-optional-locks status --short --branch`.
- `--default-agent`, `--default-model`, `--default-temperature`, `--default-top-p` and `--default-thinking-effort` are defaults for the Project's Agents; each `--clear-*` flag removes one so the global default applies.
- `--disabled-project-skills` replaces the complete denylist of Skills discovered in the Project; the flag without values clears it.
- `override set` changes one Project Agent's value in vBot without editing the repository. `compaction_policy` and `tool_access` take a JSON object as one argument. A `tool_access` override replaces the repository's Tool policy. The value `'{"mode":"selected","allowed":["read"]}'` selects `read` for that Team member. `tool_loading` takes the On-demand Tools setting of `agent update --tools-on-demand` as a JSON object, `'{"on_demand":true}'` or `'{"on_demand":true,"always_loaded":["read","bash"]}'`; each part it leaves out comes from `defaults.agent.tool_loading`, and `'{"on_demand":false}'` disables it even when the shared default enables it. When the user asks to assign a permission profile to a Team member, run `vbot project override set <project-id> <agent-id> permission_profile <name>` with a name from `vbot permission-profiles list`. `permission_rules` takes the Permission Rules of `agent update --permissions`, a preset name (`full-access`, `work-dir`, `work-dir-read-only`) or a JSON object; each part it sets replaces the rules vBot translated from the repository's settings and the shared default. `project_memory_enabled` accepts `true` or `false` for a Team member's use of the Project's shared Memory. `override clear` removes the one value again.
- `add`, `set` and both `override` commands print the saved Project and a fresh Team report with effective Tools, repository Tool denials, overrides and where each value comes from.
- `remove` archives the Project's vBot record and its Sessions, never the repository, as one archive entry and prints its id; `--permanent --yes` deletes them at once. It clears the default Project of the Identity Agents that use it and moves an Agent with a custom Workspace back to its default Workspace; `--copy-rooted-agent-files` first copies their SOUL.md, USER.md and MEMORY.md. The result lists those Agents (`default_project_cleared_for`) and the copied files. Identity Agent Sessions that work in the Project stay readable but cannot run until the Project is restored. `remove` refuses while a Project Agent has an active or queued Run (`project_busy`) or an Automation uses the Project (`project_in_use`); clear those first.

## Sessions

```bash
vbot session list [--agent <agent> | --project <project-id> | --no-project | --parent <session-id>] [--no-subagents] [--no-cron] [--no-reflections] [--no-channels] [--limit <count>] [--cursor <cursor>] [--json] [--all]
vbot session create <agent> [--project <project-id> | --workspace | --ssh <host> <absolute-path>] [--id <session-id>] [--make-current] [--model <model-id>] [--thinking-effort <level>] [--temperature <number>] [--top-p <number>]
vbot session settings <agent> <session-id>
vbot session pin <agent> <session-id>
vbot session unpin <agent> <session-id>
vbot session fast-mode <agent> <session-id> on|off
vbot session notifications <agent> <session-id> all|errors|muted
vbot session model <agent> <session-id> [--model <model-id> | --clear-model] [--thinking-effort <level> | --clear-thinking-effort] [--temperature <number> | --clear-temperature] [--top-p <number> | --clear-top-p]
vbot session permissions show <agent> <session-id>
vbot session fork <agent> <session-id> [--target-agent <agent>]
vbot session rename <agent> <session-id> (--title <text> | --clear-title)
vbot session policy set <agent> <session-id> (--policy <json-object> | --clear)
vbot session delete <agent> <session-id> [--permanent --yes]
vbot session channel link <agent-id> <session-id> --channel <channel-id> --conversation <platform-conv-id>
```

- By default, `list` prints up to 40 Sessions across Agents, newest activity first, including Sub-Agents, Cron, Reflections and Channels. Rows name the id, Agent, type, activity state, title preview, last activity, linked Channel and Compaction Policy source. When a Run has finished, `last_run` reports its completion status (`completed`, `failed`, `cancelled` or `interrupted`). `--agent <agent>` filters by owner and `--parent <session-id>` lists a Session's direct Sub-Agents. Use `--project <project-id>` for a specific Working Project or `--no-project` for Sessions without a registered Working Project, including Sessions whose Project was removed. `--no-subagents`, `--no-cron`, `--no-reflections` and `--no-channels` exclude those Session types. Follow `Next:` for another page with the same selection. `--limit <count>` sets the page size from 1 to 100. Text output can use a smaller page to fit its budget. `--json` includes complete records and an opaque `next_cursor`; `--all` fetches every page and leaves output unbounded. To inspect activity, consumption or Messages, read `references/session-search.md`.
- `create` without `--id` lets the server choose the id. `--make-current` makes it the current Session of an Identity Agent. A Project Agent always works in its own Project.
- `settings` reports the Session's saved settings, including its Working Project, Computer and Model overrides. `model` changes the named fields without sending a message. Add `--remember` when the user also wants the selected Model or thinking effort as the starting choice for new Sessions of this Agent.
- To change which Computers a Session may use for Terminal or Computer Use, the user opens More Session settings > Computer in its WebUI chat and selects the default or additional Computers. An active Run must finish before the selection can change. To offer Terminal or Computer Use, the user enables it in the Desktop app under Settings > System > Share this computer.
- `permissions show` reports the Session's rules, grants and inherited limit. When the user asks to change these permissions, follow Permission approvals in `references/server.md`.
- `fork` copies the complete Session under a new id; `--target-agent` gives the copy to another Identity or Project Agent. The result prints the new id.
- `rename --clear-title` returns to the automatic title. `policy set` needs the complete Compaction Policy object with `enabled`, `trigger` and `strategy`: read it from `list --json` and keep its other fields; `--clear` makes the Session follow the Agent and global settings again.
- `delete` moves the Session into the archive and prints how to restore it; `--permanent --yes` deletes it permanently.
- `channel link` sends the Session's replies to a platform conversation, such as a Telegram chat id.

In an existing WebUI Chat, send `/btw <question>` to ask about the conversation in a separate popup. The same Agent sees the history saved up to that moment, including saved steps of a running Run, and answers in a new Session. Bare `/btw` reopens the latest side conversation for that Chat, or shows a draft if none exists. Sending that draft's first question copies the context saved at send time. Open in Chat shows its full history, including the copied context.

## Archive

```bash
vbot archive list [--kind agent|project|session|owner_group|files] [--agent <agent-id>] [--project <project-id>]
vbot archive show <entry-id> [--limit <count>] [--offset <count>] [--all]
vbot archive restore <entry-id> [--as <new-id>]
vbot archive purge <entry-id>... --yes
vbot archive purge --all [--kind ...] [--agent <agent-id>] [--project <project-id>] --yes
```

- Deleting an Agent, Project or Session creates an archive entry (`arc_...`), restored or deleted as a whole; archiving the same id again creates another entry.
- Entries are deleted permanently once the retention period since their archiving has passed (`archive.retention_days`, default 30; `null` keeps them until deleted). A changed period applies to existing entries at once: lowering it with `vbot config set` deletes the entries that are now older right away. `list` names the period in its header and each entry's `purge_at`. `purge_at=-` means no automatic deletion is scheduled: the period is off, the row is `kind=files`, `user_folders=yes` or `origin=recovered`, its deletion is under way (`state=purging`), or the header says automatic deletion is paused because vBot cannot read the period (`vbot doctor settings` shows why).
- Run `show` before a restore to see its Sessions, files and whether it can be restored. Follow `Next:` for another page of member Sessions or add `--all` to read every member.
- `restore` brings back the Agent, Project or Session with its Sessions, delegation grants and default Projects; Identity Agent Sessions that worked in a restored Project can run there again. When the id is in use, it refuses and names the conflict; repeat it with `--as <new-id>`. Entries of kind `owner_group` (Sessions of an Extension) and `files` cannot be restored.
- `purge` deletes entries permanently. Recorded usage stays in Statistics; uploaded attachments are not deleted. `purge --all` never deletes entries that can hold the user's folders (`files` entries and rows marked `user_folders=yes`); it lists them as `kept`, and only `purge <entry-id>... --yes` deletes them.
