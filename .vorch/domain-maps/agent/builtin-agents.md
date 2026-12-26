# Built-in Agents

Read when changing how vBot creates its built-in Agents and reports their problems, the Librarian's Skill subject binding, or the Live Agents' Tools, Models and Sessions. The shared contract is in `../agent.md` -> Built-in Agents.

## Fixed capabilities

Every load (`_agent_from_dict`) and create forces `memory_prompt_mode` `off` and `project_memory_enabled` false, no custom System Prompt, no Project root, no Tool settings, no `tool_loading` and `librarian_enabled` false, whatever `agent.json` says, and sets `fixed` on `tool_access` (`tools/access-policy.md` -> Policy resolution: no Memory or Session-grant Tool activates unless listed; followers still follow listed Tools). The Librarian's Tools are always `selected` `skill`/`skill_manage`, an app chat profile supplies its own fixed Tools and Skills, and a Live Agent keeps its stored policy (Live Agents below). Other built-ins keep their stored Skills. Compaction policy and Model settings stay as stored.

## Lifecycle and visibility

`builtin` is written only when set. `_validate_new_agent_id` reserves built-in ids in every case spelling for creation and rename. For a restore under another id `restore_target_problem` reports `agent_id_taken` even when the built-in is missing.

`rename`, `archive_files` (including `agent.delete`) and unsupported updates raise `BuiltinAgentError` (an `AgentError`, RPC `domain_error`). Only `model`, `fallback_models`, `temperature`, `top_p`, `thinking_effort` and `current_session_id` are editable, plus `tool_access` for Live Agents (`_mutations.py`).

`list` and `list_with_order` exclude built-ins, so ordinary `agent.list`, `/agent` selection, Sub-Agent catalogs, Skill inventory, prompt scopes and Librarian scheduling skip them. `get`, `find` and `exists` still see them. `list_with_builtins` appends available built-ins (`test_agents.py`, `tests/core/runtime/test_runtime_wiring.py`).

## Surface refusals

A Sub-Agent call naming one fails `agent_not_found` like an unknown Agent; Channels refuse one as `agent_id`; `/handoff` to one and `/agent` moves to or from one are refused with a notice naming it; Reflection never reviews one (`callable_review_dimensions` reports no dimension); a Librarian pass is refused for the Librarian (`gets no pass itself`) and fails `AgentNotFoundError` for a Live Agent. Automations are not refused: their pickers read the roster.

## Creation and problems

- **Creation:** Runtime startup calls `AgentStore.ensure_builtin_agents()` right after `ensure_bootstrap()`; it creates each missing one through the normal create path (Workspace with the bundled `SOUL.md`, no Session yet) with a new Agent's defaults, so its Model is empty and resolves to `defaults.agent.model` until the user picks one; the Live Agents start with their default Tools (below). `builtin_problem(kind)` names why one is unavailable: `missing` (not created yet), `agent_id_taken` (an Agent of the user, or an unfinished rename, holds the id - that Agent stays untouched and keeps working) or `invalid_config`; `builtin_agent(kind)` returns it or `None`. `librarian()` / `librarian_problem()` are the Librarian's shortcuts, and `librarian_problem_message(problem)` says the problem to the user with the way out (`automation/librarian.md` -> Surfaces). Startup logs a WARNING for each unavailable one.
- **Configuration:** `agent.get` and `agent.update` return `builtin` (the built-in kind or `null`). `AgentStore.update` refuses both the creation-only `builtin` and the runtime-only `skill_agent_id` on every Agent.

## App chat profiles

`core/agents/app_chats.py` declares each core app profile's public id, reserved built-in identity, role, Tools, Skills and selected prompt blocks. Adding an entry and its built-in kind creates the identity through ordinary startup. Its runtime configuration and access policy derive from the trusted built-in marker on every load. An earlier user Agent under a reserved id remains ordinary and makes that profile unavailable. Extension-owned app profiles use temporary Agents bound to their owning Extension.

The native profile (`app`, Agent `app-assistant`) handles questions and requests from app views. It uses the `skill` Tool to read the bundled `vbot-docs` package on demand and the `vbot` Tool to call the local vBot CLI (`../tools/vbot.md`). The profile selects the epoch-pinned role, Tool Call Style and System Reminder framing from packaged blocks. Personal SOUL, Memory and unrelated Tool definitions stay out of Model requests, including after Compaction. The profile reads the current bundled documentation generation (`skills/loading.md` -> Extension documentation). `SkillRuntime` selects exact bundled packages for built-in profiles. If one is disabled, another package with the same name cannot take its place.

## Built-in Librarian

The Librarian (GLOSSARY -> Agent, id `librarian`, `builtin: "librarian"`) curates the other Identity Agents' own Skills in passes (`automation/librarian.md`); its Tools are only `skill` and `skill_manage`.

- **Skill subject:** a Session of the Librarian whose metadata holds `skill_agent_id` (`SKILL_AGENT_ID_KEY`) and the original Agent's `skill_agent_created_at` (`SKILL_AGENT_CREATED_AT_KEY`) works on that Agent's Skills; the resolver applies the binding (`projects/resolution.md` -> Librarian Skill subject) and `skill_subject_id(agent)` names the Agent whose Skills any resolved Agent works on. `Agent.skill_agent_id` carries it on that runtime view only and is never persisted. An Agent rename moves the bindings, live and archived, that name the old id with the renamed Agent's persisted creation timestamp, so a restored Librarian Session keeps working; a binding to an earlier Agent of either id stays for that Agent's restore (`AgentRenames._apply_rename` in `core/agents/_rename.py`, `sessions/ownership.md` -> Identity-rename retargeting); an archived or deleted subject leaves them, and such a Session cannot run. New pass admission uses `AgentStore.capture_creation_identity` to persist a missing legacy creation identity through the existing incarnation-stamping owner; ordinary resolution does not stamp identities. Reusing its id never binds the Session to the replacement; legacy bindings without the creation timestamp require a new pass (the history remains available).

## Live Agents

`live-voice` ("Live voice", `builtin: "live_voice"`) records every Live call in a Session of its own, and `live-backend` ("Live backend", `builtin: "live_backend"`) answers the requests the voice model hands on, in a second Session of the call (`model_tasks/live.md` -> Live Agents and Sessions).

- **Tools:** a new Live Agent gets `selected` with the nine Live Tools; the backend Agent also gets `web_search` and `web_fetch` (`_BUILTIN_DEFAULT_TOOL_ACCESS`). The user changes them in Settings -> Voice -> Live voice (`agent.update` with `tool_access`). Loading sets `fixed` and `live_call` (`live_agent_tool_access`), so the Live Tools resolve for these Agents only (`tools.md` -> Policy resolution) and nothing beside the Tools the policy names activates. `vbot_request` is never in a policy: a call whose backend is the Live backend Agent adds it to the voice Agent's Run.
- **Models:** the voice Agent's Model settings stay unused: the `live_voice` Task Model binding picks the voice model, and the voice Session's Assistant messages record that target. The backend Agent's Runs are Chat Runs with its own Model settings.
- **Sessions:** typed input to a Live Agent is refused unless the Run kind is `live` (`chat/run-execution.md` -> Entry points and admission); Sessions with a `live` Run are listed only in the global scope of the Live Agents and never recalled (`sessions.md`).
