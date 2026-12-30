# Skills

`core/skills/` discovers Skill packages, validates them, resolves access and owns authoring, policy and revision history.

## Overview

A Skill package contains `SKILL.md`. Support files may be regular files anywhere within the package. The `scripts/`, `references/` and `assets/` directories are conventions. A script-backed Skill registers no Tool.

- `SkillRuntime` (`core/skills/runtime.py`) owns global scans, Project and Agent layers, inventory and scoped registry caches. Runtime delegates to it and recomposes Tools and Prompts on registry replacement.
- Projects determines the effective Project Skills (`projects/resolution.md` -> Effective Capabilities). Each loaded Extension can contribute read-only global Skills. Automation owns Reflection and Librarian Runs (`automation.md`).
- Chat owns trigger activation, deduplication, announcements and prompt-epoch pins (`chat/request-building.md` -> Skills and prompt-cache stability). Prompts assembles `core:skills` from this domain's catalog. The `skill` Tool owns activation results, paging and path rules (`tools/skill.md`).

## Terms

Skill and Background Writer are defined in `.vorch/GLOSSARY.md`.

### Per-Agent Skill

A Skill in one Identity Agent's private home. Another Agent needs an explicit share to see it through its own catalog (`skills/policy.md`). Project Context never exposes another Agent's private home.

### Disabled Skill

A package the user turned off for everyone through Skill Policy or, for a Project package, within its Project. Other packages of the same name remain eligible (`skills/policy.md` -> Disables, exclusions and shares).

### Agent Skill Exclusion

A name withheld from one Identity Agent's personal Skill grant, including its own private package. The package stays loaded (`skills/policy.md` -> Disables, exclusions and shares).

### Shared Skill

An Identity Agent's private Skill shared with named receiver Identity Agents. Authorized edits change the owner's package in place (`skills/policy.md`).

### Skill History

The append-only revision log of a writable Skill home, tracking changes, origin and pin for each Skill (`skills/history.md`). It is distinct from Memory history (`memory/history.md`).

### Skill Archive

The restorable collection of packages deleted from one writable Skill home (`skills/history.md` -> Archive, restore and purge). It is separate from Archive Entries (`archive.md`).

### Pinned Skill

A Skill a person has protected from Background Writers. People and attended Agents can still change it (`skills/history.md` -> Write rules).

### Prompt-Epoch Catalog

The Skill catalog text held fixed in the System Prompt during a prompt epoch. Activation still uses the live registry (`chat/request-building.md` -> Skills and prompt-cache stability).

### Skill Availability Announcement

A one-time System Reminder about a newly available, allowed Skill the Session has not yet seen (`chat/request-building.md` -> Skills and prompt-cache stability).

## Authoring & Write Scope

`SkillAuthoringService` (`core/skills/authoring.py`) is the single validated write path for the Tool, RPC, WebUI, CLI, installation and `/learn`. Mutations name a `SkillWriter` and enforce Background Writer restrictions. Ordinary edits record Skill History best-effort. Pin changes require a history write. Restore and revert have recovery contracts (`skills/history.md`).

- `skill_manage` targets the calling Identity Agent's private home (`<data_dir>/agents/<id>/skills/`). A Librarian Session targets the Agent it maintains. Updates can reach a shared Skill in its owner's package. Attended Agents may also update global packages and publish their own into the global home.
- User requests through Accessors use `HUMAN_WRITER` for the global home (`<data_dir>/skills/`) or the private home of an existing Identity Agent. Extension service writes use their own actor. This distinction includes installation.
- Authoring stays in the data directory. Project Skills belong to their Sources. Ordinary repository edits such as `write` or `apply_patch` are checked at scan. Configured folders, Extension Skills and bundled packages are read-only to authoring.

Private-home changes invalidate the owner's and shared receivers' registries across Project contexts, including after archive or rename. `SkillRuntime` owns that dependency. A global write reloads Skills and invalidates all Agent-aware registries (`skills/authoring.md` -> Shared-owner invalidation).

## Data Model

- A package may be invalid (cannot load), unavailable (loads but required conditions fail) or available. Ordinary metadata warnings and optional requirements never gate activation. Malformed requirements can invalidate a package.
- Policy selectors use visible names. Activation stamps the exact `SkillPackageRef` (source, package directory name, location) as internal `skill_package` metadata on a trigger note or Tool Result. Statistics counts that exact package (`statistics/skill-usage.md`). Keep the stamp out of Provider and Compaction requests and public payloads.
- Skill Policy records disabled packages and shares. An invalid policy produces diagnostics without blocking startup. Mutations refuse to replace it. Read fallback depends on which part failed (`skills/policy.md` -> File).

## Interfaces

Use cached `Runtime.skills_for(project_id, identity_agent_id=None)` for the effective registry. Runs, previews, triggers, Tool activation and autocomplete share this policy. Compaction explicitly rescans and invalidates through `Runtime.refresh_skills_for` to rebuild the catalog. Other consumers must not imitate that refresh.

`format_skill_catalog_entries` renders one path-free catalog of available, allowed Skills for the `skill` Tool's list, the `core:skills` block and availability announcements. Inventory changes publish `resource_changed(kind="skills")` (`server/events-and-reconnect.md` -> `resource_changed`).

## Conventions

- Resolve duplicate names first-found-wins, with diagnostics for rejected duplicates. Precedence is **own > Project > shared > global > bundled**. Shared layers admit individual packages, never the owner's entire home. Disabled packages drop out before claiming a name.
- For an Identity Agent, enabled private Skills are always allowed unless excluded. An active Project Context grants its effective Skill names independently of personal exclusions. Shared and global packages get no such grant. The ordinary allowlist matches exact names, ignores unknown names, grants all with `["*"]` or missing/`None`, and grants none with `[]`. Personal exclusions subtract from this grant.
- For Team members, apply both the Project-derived allowlist and the live `for_project_team()` view. A global or bundled namesake cannot take over after a Project Skill disappears. Identity Agents and temporary Agents keep their mixed pool. Owned execution can independently cap even private and Project grants (`skills/loading.md` -> Owned selection views). Built-in app profiles select exact bundled packages (`agent/builtin-agents.md`).
- Disallowed Skills cannot satisfy dependencies. A failed dependency check blocks activation only when it leaves a required condition unmet. `skill` and `skill_manage` follow Tool Access Policy independently of owning a Skill. `skill_manage` requires an Identity Agent.

## Constraints & Gotchas

An `env` requirement has security consequences beyond availability. On a local shell it also grants activation-time access via `environment_access`, separate from permanent `tools.bash.allowed_env`. SSH commands use the remote environment (`skills/loading.md` -> vBot requirements metadata, `tools/shell.md`).

## Agent-facing text

This domain owns the Skill System Prompt blocks (`core:skills`, `core:skill_maintenance`), the `skill_manage` results and refusals, Repository Profile Skill preloads, the bundled `skill-writing` support-file guidance, the `fact-check`, `chat-visuals` and `himalaya` workflows, and the bundled `vbot-docs` instructions for Skill history, archive, pins and the Librarian. Before you change, add or delete a sentence of them, read `skills/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

- Changing `skill_manage` targets, repair, patching, publication, merges, background guards, hints or the bundled `skill-writing` rules shared with prompts and briefs -> `skills/skill-manage.md`
- Changing authoring, invalidation, notifications or write RPCs -> `skills/authoring.md`
- Changing `policy.json`, package disables, exclusions or shares -> `skills/policy.md`
- Changing scan order, caching, catalogs, autocomplete, failed Skill triggers, metadata, environment checks, bundled scripts, Playwright setup or `vbot-docs` composition -> `skills/loading.md`
- Changing package installation, source resolution, limits or replacement -> `skills/installation.md`
- Changing inventory, inspection, manager availability or the Project scan preview -> `skills/manager.md`
- Changing the bundled `pdf` Skill -> `skills/pdf-skill.md`
- Changing Skill History, revert, Skill Archive, pins, their surfaces or archived-name lookup -> `skills/history.md`
- Changing slash or dollar triggers, prompt pins or announcements -> `chat/request-building.md`
- Changing the bundled read-only Skill for external coding-agent Sessions and Memories -> `external-history.md`
- Changing Skill announcements, contributed prompt blocks or Tool results -> `model-communication.md`
