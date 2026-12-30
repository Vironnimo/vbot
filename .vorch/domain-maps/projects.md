# Projects

`core/projects/` registers repositories, discovers the Team and Project Skills, and resolves Agents into effective runtime configuration.

## Overview

A Project has a stable `project_id` and a mutable repository location (`cwd`). Its Project Anchor holds `project.json` and other Project-owned state in the data directory. Neither a repository path nor a working directory establishes Project identity. Source adapters read the repository and Skill folders as configuration inputs. They never write Project metadata or Session state there. Removal archives the Anchor and leaves those inputs alone.

## Terms

Project, Project Anchor, Project Agent, Project Context, Team and Working Project are defined in `.vorch/GLOSSARY.md`.

### Project Skill Selection

The names a Project excludes across all its Skill Sources. Disabling a single package is separate (`projects/resolution.md` -> Effective Capabilities).

### Source

A repository location vBot detects for Agents or Skills, or a Skill folder the user adds inside or outside the repository (`projects/scanning.md`). Instruction files are separate from Sources.

### Agent Profile

The format-neutral definition of one Team member read by a Source adapter before Project defaults and overrides apply (`projects/scanning.md` -> Ownership and inputs). It is neither a stored Identity Agent nor a runtime Agent kind.

## Boundary & Invariants

- An SSH Project's `cwd` belongs to its host. Use `local_cwd` for server execution and `repository_root()` only to read configuration (`projects/configuration.md` -> SSH repositories).
- Agents and Skills share one ordered, switchable Source list. Earlier active names win. Shadowed definitions and unreadable inputs remain visible. Newly detected Sources activate unless an active Agent or Skill name collides.
- `project.json` supplies Project defaults, Project Skill Selection and per-Agent overrides. Resolution combines these with the live repository definition and global defaults without copying Agent files into the Anchor. Use Settings' shared validators for sampling, thinking effort and compaction policy. Reuse the shared Model validation and usability gate (`projects/resolution.md`).
- Project Agent Sessions use `(project_id, agent_id, session_id)` in `sessions.db`. Validate Agent and Project ids before forming database addresses or paths. Use `core/projects/address.py` for parsing and formatting `agent@project`.
- A Team member's Tool policy comes from its Agent Profile. If the definition omits a Tool list, start from vBot's fixed working set. A vBot Tool override **replaces** the repository policy and can re-enable a denied Tool. There is no Project Tool ceiling (user decision 2026-10-29). Permission Rules bound what Tools may do.
- The Project manages only its own Skills. Team members can use only active Project Skills, never bundled or global Skills (user decision 2026-12-06). An Agent Profile may narrow this set. Neither the repository nor an override can widen it.
- An explicitly selected Working Project gives a temporary Agent its directory, Skills and context without making it a Team member. Its owner's Tool selection and Skill allowlist still apply (user decision 2026-09-28 on Swarm profiles). A directory alone never selects a Project.

## Ownership Routing

- `projects.py` validates the entity, Sources and Model mappings. `store.py` and `paths.py` own Anchor persistence and path handling. `_order.py` owns Project order. Projects shares pure ordering decisions with Agents through `core/utils/user_order.py` but never writes the order on a read.
- `sources/` and `scan_report.py` own discovery, translation, collisions and findings. Interpret foreign formats there.
- `AgentResolver` in `resolver.py` owns resolution, effective policy, provenance, Session overrides and Working Project selection. Use its async entry points on the Event Loop. Run admission and execution belong to Runs and Chat, Session persistence to Sessions.
- `core/tools/project.py` owns explicit Project Context loading for Identity Agents and the Tool result. It reads registered records and repository pointers from Projects (`tools/project.md`). Tools and Skills own their implementations.

## Constraints & Gotchas

- Project ids must match the Anchor exactly. A different spelling is missing. An id mismatch inside `project.json` is a configuration error. For local duplicate detection use `cwd_identity_key`, never the display path.
- Archive owns removal under `ChatRunManager.project_admission_guard`. Identity Sessions working in that Project stay but refuse Runs until a matching restore. They never fall back to the Workspace.
- Membership and the winning definition's location may be cached. Resolution rereads that definition and its inherited repository settings so configuration edits take effect without rebuilding the Team. New competitors require a Team rescan.

## References

- Changing `project.json`, CRUD or RPCs, Project order, ids, paths, SSH repositories, Anchor seeding, removal or restore -> `projects/configuration.md`
- Changing Source adapters, detection, collisions, translation, refresh or scan findings -> `projects/scanning.md`
- Changing Agent resolution (including temporary Agents), Session overrides, Model and scalar fallback, provenance, Tool or Skill policy, Working Projects or Project Context instructions -> `projects/resolution.md`
