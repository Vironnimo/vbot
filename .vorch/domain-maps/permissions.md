# Permission Rules

## Overview

`core/permissions/` (`permissions.py`, re-exported by `core.permissions`) owns the rule language, per-part resolver, profiles and editor data, path normalization, Permission Boundary decisions, access requirements, grants and refusals. It has no mutable service state apart from `CommandChecker`'s analyzer. Callers supply protected and granted folders through `BoundaryContext`. Keep dependencies to the standard library and `core.utils` leaf helpers.

The Project resolver combines stored policies for the Agent and Session (`projects/resolution.md`). Chat builds each Run's boundary (`chat/run-execution.md`). Tools enforce it and revalidate prepared calls. Runs own pending approvals and the Accessors present them. For storage, delegation, Cron and Tool integration see `permissions/wiring.md`.

## Terms

Shared terms in GLOSSARY include Permission Rules, Permission Profile, Permission Boundary, Permission Ceiling and Session Grant. Approving access and activating a Tool use distinct kinds of Session Grant.

### Work Area
The working directory and Scratch Area covered by the `work_area` base (`permissions/rule-language.md`). The Agent's Workspace has its own grant.

### Layer
One placeholder-free rule set inside a Permission Boundary, tagged with its source (Agent, Parent Session, Cron job or Extension).

## Requirements

These user decisions include amendments to the original 2026-10-21 requirements.

1. Rules are optional. An Agent without its own inherits the shared default (initially Restricted). A user's Session choice replaces the Agent's per part and may name a profile. Ordinary Sessions capture their starting access, and edits to a named profile still apply (`projects/resolution.md` -> Session Agent overrides). Selecting a Project alone confines nothing.
2. The threat model covers mistakes by well-meaning Agents and Models that must stay out of certain areas. These rules cannot defend against hostile or prompt-injected Agents.
3. vBot enforces the rules itself without OS sandboxing. A later OS backend must support the same rule model. Users can approve a prepared Tool call once or give a Session Grant. Explicit denies, protected locations, unsafe forms and unanalyzable accesses remain hard refusals. Where nobody approves (including Cron and Sessions set to refuse without asking), refuse immediately and tell the Agent (`permissions/approvals.md`).
4. The shell is confined "in a sensible way", not only the file Tools.
5. Agents can select a named Permission Profile. Full Access and Restricted ship with vBot. Operators may define shared profiles. Inline rules keep their behavior.
6. An Agent can change only files it can read. Refuse stored `write: anywhere` with `read: work_area`. If per-part resolution combines those bases, narrow writing to `work_area` (`write_within_read`). A `Read` deny also refuses changes and an `Edit` allow permits reading, so a write cannot leak otherwise unreadable contents.
7. Full Access is explicitly unrestricted and overrides shared defaults. With no other Layer there are no protected locations. Windows shell mistake guards still apply (`tools/shell.md` -> PowerShell bootstrap -> Guards).
8. A restricted Agent can use the CLI through its shell with the bundled `vbot-docs` Skill. Changing any Agent's access through that CLI requires one-time approval. Protect the Agent's own `agent.json` against reads and writes and all repository definitions that supply or could replace its rules against writes (`projects/resolution.md` -> Permission Rules).
9. Grant the Agent its Workspace for reading and writing even under ceilings, subject to denies and protected locations. Inside the data directory this applies only within `agents/<id>/`.
10. Grant a restricted Agent only its own Session's temporary files (`storage.md`). Raw Terminal logs also require matching launch scope (`tools/terminal.md` -> Permission Rules).
11. Elsewhere in vBot's data directory, reads can be approved but writes cannot. Credentials, access tokens and every Agent's `agent.json` stay refused even with approval (`permissions/approvals.md`).

**Honest limits** apply wherever Restricted is shown. State them there.

- Programs a command starts run with the server user's full rights. Their internal actions are unchecked. Terminal input is checked only at an integrated shell prompt (`tools/terminal.md` -> Permission Rules).
- Web rules do not cover a local browser's redirects or page subresources. MCP servers and Extension code run outside enforcement.
- Hardlinks to outside files are undetected. Git can show historical files. Operations across a tree (`git pull`, `git restore .`, `git add .`) can read and change denied files and permission settings below it (`permissions/commands.md` -> Paths).
- Under only its own rules an Agent's `session_search` includes its Sessions from before those rules. A downgrade to a version predating enforcement leaves rules ignored.

## Interfaces

**Boundary:** `resolve_rule_set` resolves rules per part. `PermissionBoundary.build` combines restricting Agent and Extension rules with inherited ceilings. It drops rules whose placeholders lack values in this Run. `BoundaryContext` supplies the Run's folders, protected locations, hosts and whether to refuse approvals. `PermissionRules.restricts` describes a single rule set, not the combined authority.

**Refusal:** `check_path` (read, write or process start directory as read), `check_host` (web or connect) and `check_url` (HTTP/HTTPS) return `None` or a `PermissionRefusal`. This records access, target, reason and source. A Tool raises `PermissionDenied` before effects for a refusal, mapped to `permission_denied` (`tools/registry-dispatch.md` -> Failure codes).

**Command checks:** One `CommandChecker` per Runtime checks shell calls, Terminal lines and programs, and Cron watch commands. Failed analysis refuses with a retryable error. Unresolved elements refuse as `unanalyzable` with a rewrite hint (`permissions/commands.md`).

**Users:** `web_fetch` and `web_search` use Tool access without additional Permission Rules or approvals. Their public-network safeguards still apply. Shell and `analyze_image` keep the checks. SSH working directories require Full Access even when host rules allow the connection (`computers/ssh.md`).

## Decision order

Apply these checks in order to a restricted path (`permissions/paths.md`).

1. Normalize and refuse unsafe forms unless explicitly named without wildcards in every Layer.
2. Check both lexical and resolved paths through links and junctions.
3. Apply protected locations first, including installation, interpreter and Windows PowerShell host cache for writes (requirements 8-11).
4. A deny in any Layer refuses (`Read` covers reads and writes, `Edit` denies writes). Check protected or denied descendants before considering missing permissions, subject to the Git exception above.
5. Every Layer must permit by base or allow rule, subject to shared Workspace, Scratch Area and Session read grants. Session artifact and Skill folders grant reads. A Session read folder can extend only Agent and Parent Layers. Reading elsewhere in the data directory requires grants inside it (`permissions/paths.md`).

For hosts and commands a deny in any Layer refuses. Every `listed` Layer must allow the operation. Refuse the server's own port on all its hosts when checking URLs (`permissions/rule-language.md`).

## Constraints & Gotchas

- `UNRESTRICTED` (every boundary without layers) answers each check before any work; keep that the first statement of every new check: full-access Agents pay nothing.
- A path pattern covers what it names and everything below it, with or without wildcards; Tool paths expand only `~`, never placeholders (`permissions/paths.md`).
- Ceilings retain the creator's working directory even if the Sub-Agent works elsewhere. Each Layer uses the current Run's Scratch Area (`permissions/wiring.md`).

## Agent-facing text

This domain owns the refusal texts (`PermissionRefusal.message` and `watch_message` for Cron watch checks, `core/permissions/_refusal.py`), the command-check reasons and hints (`_command_check.py`), and the reasons for the `core:permissions` System Prompt block and the permission Run failures that Chat renders (`core/chat/_run_permissions.py`). Before you change, add or delete a sentence of them, read `permissions/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read when the task matches.

- Wiring boundaries, checker interfaces, Ceiling persistence, Session Grants, `limits_writes` and where each owner stores, resolves or applies the rules -> `permissions/wiring.md`
- SSH Full Access requirement -> `computers/ssh.md`
- Changing pending approvals, per-call grants, Session Grants, rejection suppression, approval RPC/UI or a review requiring human consent -> `permissions/approvals.md`
- Changing checker entry points or how shell command lines are analyzed or checked (CommandPlan, PowerShell helper, path tiers, cwd tracking, Shell(...) patterns, the checker's decision order) -> `permissions/commands.md`
- Rule language, profiles, presets, resolution, host and URL checks, layer descriptions or editor data -> `permissions/rule-language.md`
- Changing path checks, protected locations, data-directory grants, links, subtree and glob accesses, `refusable_below`, `readable_entries` or platform differences -> `permissions/paths.md`
- Changing, adding or deleting a sentence of a refusal, a command-check reason or hint, the Cron watch refusal, the `core:permissions` System Prompt block or a permission Run failure -> `permissions/agent-facing-text.md`
- Conveying permission decisions to the Model through prompt blocks or Tool results -> `model-communication.md`
