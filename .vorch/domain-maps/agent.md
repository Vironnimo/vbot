# Agents

`core/agents/` owns Identity Agent configuration and roster order, Workspace seeding and relocation, delegation bindings, built-in Agents and temporary Agent configurations and execution groups.

## Overview

`AgentStore` (`agents.py`) owns the Identity Agent directory at `<data_dir>/agents/<id>/`. Creation writes `agent.json` and seeds a Workspace without creating a Session. The first message creates the Session (`server/chat-rpcs.md` -> Chat submission target). The private Skill home (`skills/`), Skill History and Skill Archive are created only on demand (`skills/history.md` -> Files).

Rename moves the directory and retargets live and archived global Session addresses. Runtime coordinates other references and recovery, so an interrupted rename converges on the old or new identity (`runtime/agent-rename.md`). Delete archives the Agent. The store moves the directory into the Archive Entry and compensates a failed Session commit by moving it back. Restore may target another id. The private Skill files follow the directory but an external Workspace stays in place (`agent/lifecycle.md`, `archive.md`).

## Terms

Identity Agent kinds and conversation visibility (Chat, Helper and Private) are in GLOSSARY -> Agent and GLOSSARY -> Placement. Owner proof and Sub-Agent targeting belong to `agent/placement.md`.

### Rooting

Another name for the Default Project (GLOSSARY -> Default Project, `agent/configuration.md` -> Fields).

## Data Model

`agent.json` and `<data_dir>/agents/order.json` are Generation 1 documents (`json-documents.md`). An Agent config needs only `format_version` and `id`. Missing optional fields default. Explicit null is field-specific, for example `placement: null` is invalid. Malformed values fail that Agent's load (`_config.py`, `tests/core/agents/test_validation.py`).

- `id` must match the directory exactly and changes only through coordinated rename. An id with different case is missing, a stored id disagreeing with its directory is a configuration error.
- Empty Model choices and null temperature, top_p or thinking effort have no own override. `get`, roster reads and mutation results apply live `defaults.agent` without writing them back. Run-local Model fallback never changes the saved choices (`chat/run-execution.md`).
- `root_project_id` selects the Default Project for new Sessions. Without one, a new Session by default works in the Workspace. Never infer it from that path. Changing it leaves existing Working Projects, Workspace, private Skills, prompts, permissions and Sub-Agent addressing alone.
- `current_session_id` is empty or a live personal chat. An empty selection represents a new conversation. No read or repair creates a Session. The pointer and SQLite history share no transaction, so loads for ordinary reads, updates and renames verify it. Repair respects pending archive and Agent Takeover cleanup (`agent/configuration.md` -> Fields).

## Built-in Agents

The Librarian, Live Agents and built-in app chat profiles use ordinary Identity Agent directories. Only the trusted `builtin` marker on the corresponding reserved id establishes the kind (`_types.py`). Creation and every load enforce its capabilities. Rename, delete and general edits are refused. These Agents stay out of the ordinary roster and its order, but direct lookup and resolution still work. Statistics uses `list_with_builtins` to include their Runs. See `agent/builtin-agents.md` for edit exceptions, visibility and callers that refuse them.

## Uniform Agent Resolution

Run paths use Projects' `AgentResolver`, never a direct store read. Use `resolve_agent_async` on the Event Loop (`resolve_agent` on a worker). Without an addressing Project it resolves an Identity Agent. With one it resolves a Workspace-less Team member (`projects/resolution.md` -> Uniform Resolution Seam). Projects owns Team freshness, Tool policy and effective Model and scalar resolution.

Temporary Agents resolve from an exact canonical Session generation via `resolve_temporary_agent_async` or its synchronous counterpart. `temporary.py` owns immutable bindings, `temporary_execution.py` their groups (`agent/temporary-agents.md`).

## Conventions & Rules

- The sole Workspace seed is `SOUL.md`. Authoring guidance lives in the `vbot-docs` Skill's `references/soul.md`. `USER.md` and `MEMORY.md` belong to Memory (`memory.md`). Resolve relative persisted Workspaces against the active data directory.
- `normalize_agent_tools` is shared with Runtime Extension validation. Model fallback validation uses Settings' `validate_fallback_chain`. Keep diagnostics and mutation errors specific to their surface.
- The store's reentrant lock covers complete lifecycle mutations, pointer repair and roster revisions. Admit document changes before taking it. Never wait for a data snapshot under the lock, even during a repairing read (`agent/lifecycle.md` -> Store operations).

## Store Operations

- `get` is strict. On the Event Loop use `get_async` for the whole read, including Workspace seeding and pointer checks on the Session database pool. A closed database raises `DatabaseUnavailableError`. `get_raw` is for configuration provenance. It still seeds the Workspace but applies no live defaults and does not verify the Session pointer.
- `exists` and `find` are side-effect-free validity probes that return `False` or `None` on lookup failure. `find` returns the config without live defaults, Workspace seeding, pointer checks or unproven delegation grants, or `None`. Skill scoping uses these probes for private homes and exclusions.
- `list` logs and skips bad configs. I/O failures or invalid members can leave an incomplete roster. `list_with_order` and `reorder` use the revision and exact set to guard replacement (`AgentOrderConflictError`, `agent/configuration.md` -> Roster order).
- Other domains hold `lifecycle_guard` across private-home lookup, changes and invalidation so rename or archive cannot detach the home. Run guarded work on a worker without callbacks into the Event Loop.

## Agent-facing text

This domain owns the description drafting prompt (`AGENT_DESCRIPTION_SYSTEM_PROMPT`, `core/agents/description.py`) and the built-in app chat roles in `core/agents/app_chats.py`. Before you change, add or delete a sentence of these texts, read `agent/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

- Changing Placement, Private/Helper targeting, owner proof, transitions or selection visibility -> `agent/placement.md`
- Changing Agent ids, `agent.json` fields, validation or surfaces (including description drafts, Models, Workspace relocation, current-Session repair, Tool settings, Skills and the Librarian switch), or roster order -> `agent/configuration.md`
- Changing snapshot admission, locks, creation, rename, archive, restore, recovery, bootstrap, lifecycle guards or SOUL.md editing -> `agent/lifecycle.md`
- Changing delegation grants, their binding, retirement or restoration -> `agent/delegation.md`
- Changing built-in capabilities, lifecycle refusals, visibility, creation, app profiles, Librarian Skill subject or Live Agents -> `agent/builtin-agents.md`
- Changing Extension temporary Agents, configuration snapshots, resolution, group execution or deletion -> `agent/temporary-agents.md`
- Changing how built-in chat roles reach the Model -> `model-communication.md`
