# Permission Rules

The optional rules that confine what an Agent's Tools may read, change, run and fetch, and the Permission Boundary that answers every such check for one Run.

## Overview

`core/permissions/` (`permissions.py`, re-exported by `core.permissions`) owns the rule language (parse, normalize, validate, per-part resolution), placeholder expansion, path normalization, the `PermissionBoundary` and its decisions, the protected locations, the refusal type and its Agent-facing text, the presets and editor data, exact per-call access requirements/grants, and the command check (`_command_check.py::CommandChecker`). `commands/` holds the shell command analysis (References). Apart from the checker, which owns the analyzer, the package is a pure library: it keeps no mutable service state and learns every folder it protects or grants from the `BoundaryContext` its caller builds; at import it loads only the standard library and `core.utils.errors`.

Not owned here: storing `permission_rules` on Agents, Settings defaults, Project overrides, Sessions, Cron jobs and `TemporaryAgentConfig`, resolving them per part (`projects/resolution.md` -> Permission Rules), building the Run's boundary and carrying it to `ToolContext` (`chat/run-execution.md` -> Permission Boundary), the checks inside each Tool (Tools), persisting ceilings on Sub-Agent Sessions and Cron jobs (`subagents/delegation.md`, `automation/cron.md`), and every UI. `tool_failure_for_exception` maps `PermissionDenied` to `permission_denied` (`tools/registry-dispatch.md` -> Failure codes).

## Requirements (user decisions 2026-10-21)

1. Rules are optional and configured explicitly per Agent, or by the user for one Session, replacing the Agent's per part (amended 2026-11-03, as a profile 2026-11-25; `projects/resolution.md` -> Session Agent overrides); without own ones an Agent inherits the shared default, the `restricted` profile unless the user sets another (amended 2026-11-25). Choosing a Project for a Session confines nothing.
2. Threat model: mistakes of well-meaning Agents, and Models that must stay out of certain areas. Not a defense against a hostile or prompt-injected Agent.
3. No OS sandbox: vBot enforces the rules itself. A later OS backend must be able to enforce the same rule model unchanged. User decisions 2026-10-30 and 2026-11-03 add approvals of prepared Tool calls, once or as Session Grants; explicit denies and protected/unsafe/unanalyzable accesses stay hard (`permissions/approvals.md`).
4. The shell is confined "in a sensible way", not only the file Tools.
5. Agents can select a named Permission Profile. Full Access and Restricted ship with vBot. Operators may define more profiles shared by Agents. Inline rules keep their behavior (amended 2026-11-19).
6. An Agent can change only files it can read. A stored rule set with `write: anywhere` beside `read: work_area` is refused; when per-part resolution combines them from different levels, writing narrows to `work_area` (`write_within_read`). A `Read` deny also refuses changes and an `Edit` allow also permits reading, so no Tool result can leak a file's content to an Agent that may change but not read it.
7. Full access stores explicit unrestricted rules over shared defaults, without Permission Boundary protected locations; no own rules inherits the default. Windows shell mistake guards still apply (amendment 2026-11-16; `tools/shell.md` -> PowerShell bootstrap -> Guards).
8. With the bundled `vbot-docs` Skill, a restricted Agent can use the CLI through its shell. Changes to any Agent's access require one-time user approval (`permissions/approvals.md`). Its own `agent.json` is protected for reading and writing. The repository definitions that supply or could replace its own rules (`projects/resolution.md` -> Permission Rules) are protected for writing.
9. An Agent always reads and changes its Workspace, also under ceilings; deny rules apply (user decision 2026-10-23). In the data directory only within `agents/<id>/`.
10. A restricted Agent reads only its own Session's temporary files (`storage.md`); raw Terminal logs also need matching launch scope (`tools/terminal.md` -> Permission Rules).
11. Reads elsewhere in vBot's data folder are approvable, never writes (user decision 2026-11-23; `permissions/approvals.md`). Its credentials, access tokens and every Agent's `agent.json` stay refused even with approval.

Honest limits, stated wherever "restricted" is shown: programs a command starts act with the server user's full rights and are not inspected inside; terminal input is checked only at an integrated shell prompt (`tools/terminal.md` -> Permission Rules); the local browser's redirect hops and the subresources of a page are not checked against web rules; MCP servers and Extensions are outside the checks; hardlinks to outside files are not detected; git can show files from its history, and git work across a folder or repository (`git pull`, `git restore .`, `git add .`) can read and change denied files and permission settings files below it (`permissions/commands.md` -> Paths); under only its own rules an Agent's `session_search` also finds its Sessions from before the rules; an older vBot ignores the rules after a downgrade.

## Terms

Shared term: GLOSSARY -> Permission Rules.

### Work Area
The folders a restricted Agent may write by default: its working directory and its Scratch Area. Not the Workspace, granted outside the layers.

### Permission Boundary
The effective, placeholder-free rules of one Run: the Agent's own resolved rules expanded for this Run, plus inherited Permission Ceilings, plus the protected locations; every check asks it (Interfaces -> Boundary).

### Permission Ceiling
A resolved, placeholder-free rule set a Run inherits from whoever caused it: the Session that started a Sub-Agent or created a Cron job, or an Extension; the Run may do only what every Layer permits (Interfaces -> Users). Not a Project's Tool or Skill Whitelist.

### Layer
One placeholder-free rule set inside a Permission Boundary, tagged with its source: the Agent's own rules, a parent Session, a Cron job or an Extension.

### Session Grant
Additional access the user allows while approving a Tool call for one Session (`permissions/approvals.md` -> Session Grants).

## Interfaces

Rule language, profiles, inline presets and editor data: `permissions/rule-language.md`. `resolve_rule_set` resolves rules per part. `PermissionRules.restricts` decides full access.

**Boundary:**
- `PermissionBoundary.build(rules, context, *, ceilings=()) -> PermissionBoundary`; `BoundaryContext` carries the Run's folders, protected locations and hosts; its `credential_paths` (absolute patterns, `*` allowed) no grant opens. A rule whose placeholder has no value in this Run is dropped.
- `check_path(path, access, *, base=None, subtree=False, glob=None, pruned=(), git=False, deny_only=False)` with `access` `read`, `write` or `start_dir` (the directory a process starts in, decided like a read); recursive and wildcard accesses, `refusable_below` and `readable_entries`: `permissions/paths.md`. `check_host(host, access="web"|"connect", *, by_program=False)` and `check_url(url, *, by_program=False)` (http/https only; refuses the vBot server's own port; `by_program`: a command's program, every IDNA form must pass; `permissions/rule-language.md` -> Bases, kinds and placeholders). Each returns `None` or a `PermissionRefusal`.
- `to_ceiling_dict(*, source)` / `ceiling(*, source)` turn the boundary into a ceiling for a Run it causes (its own layer retagged as `source`, inherited layers keep theirs); `PermissionCeiling.from_ceiling_dict(value)` reads one strictly (exact fields, every base present, absolute placeholder-free path patterns).

**Command checks:** `CommandChecker`, one per Runtime (`runtime._command_checker`), owns analysis and decisions for shell Tool calls, terminal lines/programs and Cron watch commands. `check_line` / `check_argv` return a refusal or `None`; `check_*_all` return every refusal; `prepare_line` / `prepare_argv` pair refusals with exact approval requirements and path identities (`permissions/approvals.md`). Full access returns before analysis. Failed analysis refuses (`retryable`), and every unresolved element refuses (`unanalyzable`, with a rewrite hint). Signatures, plans and decision order: `permissions/commands.md` -> Command checks.

**Refusal:** `PermissionRefusal` records the access, target, reason and source; `PermissionDenied` carries it through Tools as `permission_denied`. Exact fields, classification and approval use: `permissions/approvals.md` -> Decision inputs.

**Users** (where the library is wired in):
- Stored rule sets: `agent.json` `permission_rules` (`agent/configuration.md`), `defaults.agent.permission_rules` (`settings.md`), the Project override `overrides.<agent>.permission_rules` (`projects/configuration.md`), `AgentProfile.permission_rules` of a repository profile (`projects/scanning.md` -> Permission Rules translation) and `TemporaryAgentConfig.permission_rules` / `.permission_ceiling` (`agent/temporary-agents.md`). Each owner normalizes on write; a stored set that does not normalize, an unknown part included, makes its document invalid and unwritable, never unrestricted.
- Resolution: `RuntimeAgent.permission_rules` (`None` or a set, which may restrict nothing) and `RuntimeAgent.permission_ceiling` (temporary Agents); provenance in `effective_config(...)["permission_rules"]` (`projects/resolution.md` -> Permission Rules).
- Run: `core/chat/_run_permissions.py::session_permissions` composes every Session boundary (Run, `permissions.session`, Cron watch checks), rebuilt before a Tool round once a rule source changed; Tools read `ToolContext.permissions`. `ToolContext.resolve_path(..., access=)` checks `read`, `write` and `start_dir` and raises `PermissionDenied` (`tools/file_state.md` -> Path resolution).
- Paths beyond the Tool target (listings, suggestions, search roots, instruction files, MCP roots, file references): `permissions/paths.md` -> Paths beyond the Tool target.
- Shell: `bash`/`powershell` check every call before launch and run it in a confined environment (`tools/shell.md` -> Permission Rules).
- Cron watch checks of a job with a ceiling: the command and URL at every check and when the `cron` Tool saves the watch (`automation/cron-watch.md`).
- Web Tools: `web_fetch` and `web_search` follow only Tool access, without rules or approvals (`permissions/approvals.md` -> User decisions); Shell and `analyze_image` keep the rules.
- Portal: `open` checks `http://localhost:<port>/` before any listener or probe (`tools/portal.md` -> Permission Rules).
- Terminal: `start` (program, folder), lines submitted at an integrated shell prompt, and `attach`/`status` only for terminals started under the same or narrower rules (`tools/terminal.md` -> Permission Rules).
- Restricted Session reads stay in the caller's Agent and, with inherited ceilings, its tree; peer sends are refused (`tools/session_search.md`, `tools/session.md`).
- Ceilings: `AgentOverrides.permission_ceiling` of a Session, joined and never widened (`source` `parent` by delegation and `send`, `cron` for a fired Session), `CronJob.permission_ceiling` (`source` `cron`, `CronJob.ceiling()`), `TemporaryAgentConfig.permission_ceiling` (`source` `extension`).
- Editors and summaries: Agent and Session permission RPCs (`server/session-agent-rpcs.md` -> Permission Rules), CLI permission flags (`cli/agent-commands.md`), WebUI editors, Session badge and refused Tool rows (`webui/settings.md`, `webui/projects.md`, `webui/chat.md`). `permissions_block_text(boundary)` gives the text every Agent reads.

Runs own pending decisions, Tools prepare and revalidate access, and `_session_grants.py` suggests grants (`permissions/approvals.md`).

## Decision order

For a path, in this order (normalization, unsafe forms and links in detail: `permissions/paths.md`):
1. Normalize the path; refuse unsafe forms (network, device, alternate-stream and drive-relative paths) unless an allow rule without wildcards in every layer names them.
2. Resolve links and junctions; the lexical and the resolved form must both pass every later step.
3. Protected locations: the Agent's `agent.json` and `credential_paths` (always); the locations a Team member's rules come from (`rule_files`), the installation, interpreter and Windows PowerShell host cache, and the data directory except the Workspace and the Scratch Area (writes).
4. A deny rule of any layer refuses: `Read` deny covers reads and writes, `Edit` deny writes.
5. Every layer must permit by base or allow rule (`Edit` covers reads), or by a Session read folder in Agent and Parent layers. All layers grant the Workspace, Scratch Area and reading `readable_dirs` (the Run's own artifact and Skill folders). Elsewhere in the data directory, reads (also ones reaching in from outside) need an allow rule or Session read folder inside it; else `not_permitted`, location `data_dir`.

Hosts and commands: a deny rule of any layer refuses; under `listed` every such layer needs an allow rule. Host patterns: `permissions/rule-language.md` -> Bases, kinds and placeholders.

## Constraints & Gotchas

- `UNRESTRICTED` (every boundary without layers) answers each check before any work; keep that the first statement of every new check: full-access Agents pay nothing.
- A path pattern covers what it names and everything below it, with or without wildcards; Tool paths expand only `~`, never placeholders (`permissions/paths.md`).
- `limits_writes` (a narrowed write base or a path deny rule in any layer) decides changes no path rule covers: `skill_manage` then changes only the Agent's own Skills (`skills/skill-manage.md` -> Calls).
- Ceilings retain their creator's working directory, so a Sub-Agent working elsewhere stays inside its parent's area. Each Layer uses the current Run's Scratch Area; the stored scratch field remains for format round trips.

## Agent-facing text

This domain owns the refusal texts (`PermissionRefusal.message` and `watch_message` for Cron watch checks, `core/permissions/_refusal.py`), the command-check reasons and hints (`_command_check.py`), and the reasons for the `core:permissions` System Prompt block and the permission Run failures that Chat renders (`core/chat/_run_permissions.py`). Before you change, add or delete a sentence of them, read `permissions/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## Tests

`tests/core/permissions/`: rule language, resolution and presets (`test_permission_rules.py`), boundary decisions, protected locations, ceilings, hosts and URLs (`test_permission_boundary.py`), paths (`test_permission_paths.py`), command checks (`test_command_check.py` over `command_check_support.FakeAnalyzer`, which the Tools' tests use too). The failure code: `tools/registry-dispatch.md`.

## References

Read when the task matches.

- SSH Full Access requirement -> `computers/ssh.md`
- Changing pending approvals, per-call grants, Session Grants, rejection suppression, approval RPC/UI or a review requiring human consent -> `permissions/approvals.md`
- Changing how shell command lines are analyzed or checked (CommandPlan, PowerShell helper, path tiers, cwd tracking, Shell(...) patterns, the checker's decision order) -> `permissions/commands.md`
- Rule language, profiles, presets, resolution, layer descriptions or editor data -> `permissions/rule-language.md`
- Changing how a path is normalized or matched (unsafe forms, links and junctions, subtree and glob accesses, `refusable_below`, `readable_entries`, case and platform differences) -> `permissions/paths.md`
- Changing, adding or deleting a sentence of a refusal, a command-check reason or hint, the Cron watch refusal, the `core:permissions` System Prompt block or a permission Run failure -> `permissions/agent-facing-text.md`
