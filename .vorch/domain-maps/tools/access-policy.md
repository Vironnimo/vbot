# Tool Access Policy and Visibility

How `core/tools/availability.py` resolves a Tool Access Policy, how followers, `fixed` and `live_call` behave, how New Tools are offered, which flags hide a registered Tool from which surfaces, and how listing filters by readiness. The root rule (one resolver, `denied` absolute, All mode covers every configurable Tool) lives in `tools.md` -> Contracts -> Policy resolution; per-Agent policy storage in `agent.md`, Project Agent policy in `projects/resolution.md`.

## Policy resolution

`normalize_tool_access` validates strict persisted policy; `resolve_tool_access` is the single resolver behind prompt/provider definitions and dispatch - mode selection, automatic activation (a declared follower is active while any of its sources is, `activation_sources(tool)`; personal Memory mode or the Agent's Project Memory selection activates `memory`; grants activate theirs), constraints, `denied` as absolute veto, orphaned followers removed, mode `none` suppresses every activation path. Memory visibility remains independent of Tool permission (`memory.md`).

`ToolAccess.fixed` (absent from public policy JSON; the Agent store sets it for the built-in Agents, `agent.md`, and an owner may set it for a temporary Agent) makes a `selected` list the whole Tool set: memory-mode and Session-grant Tools activate only when it names them, and nothing configurable outside it is added. Followers still follow the Tools it names, because each belongs to its sources' capability (the edit dialect of `apply_patch`, `background_tasks` beside the shell Tool and `subagent`, an MCP connection's remote Tools), and a denial still vetoes one (`test_availability.py`). Fixed sets therefore never list followers.

Constraint `live_call` (`TOOL_CONSTRAINT_LIVE_CALL`) resolves a Tool only for a policy with `ToolAccess.live_call` set, which is runtime-only like `fixed` and set by the Agent store only for the two built-in Agents of a Live call; the Live Tools (family `live`, `core/tools/live.py`) carry it, so no other Agent can get them, whatever its policy names (`model_tasks/live-operator.md` -> Live Tools). The unfiltered definition and dispatch paths (no allowlist) skip them too; only an allowlist naming them reaches them (`core/tools/tools.py` `_needs_its_name`).

An app chat additionally uses runtime-only `ToolAccess.exact`. Its listed
Tools form the entire catalog for policy resolution. A follower requires both
its own selection and an active source. Every eligible Tool is listed directly
on every Model route.

## New Tools

All mode covers every configurable Tool, Extension and MCP Tools included; `granted` activates only the image-analysis vision exception (`agent/configuration.md`). The user decides per Agent when a Tool appears that this instance never offered (user decision 2026-12):

- `core/tools/known_tools.py` `KnownTools` persists `known_tools.json` (`known`, `pending`, optional `completed_migrations`) in the data directory. `core/runtime/_new_tools.py` `attach_known_tools` observes the registry at startup and on every registry change (`ToolRegistry.add_change_listener`, synchronous inside the registering call). An ordered worker persists observations off the Event Loop and settles them before the final configuration backup. `doctor config` validates the file and data snapshots include it. Offered are configurable, catalog-visible Tools that are not internal, deferred, Session-scoped or `live_call` (`offered_tool`); followers count like any Tool. Live Tools stay gated by `live_call` and are never offered.
- Baseline: the first process that runs without the file records every Tool it sees as known, also Tools registered later in that process, and offers nothing. Its Tools with `legacy_opt_in` (the retired `requires_opt_in` marker, still accepted from Extensions and live catalogs) go into `denied` of every All-mode policy that did not grant them, Agents and Project overrides alike (`preserve_earlier_access`), so the update changes no Agent's access. A fresh instance skips those policy writes. Safe startup mode tracks nothing. An unreadable file suppresses offers and legacy baseline migrations and remains available for repair.
- The `telegram_tool_denials` migration runs before observing registrations and independently of the New Tools offer. On upgrade it adds `telegram` to every stored Identity Agent All-mode policy explicitly denying `channel_send`, including Agents whose Telegram access might be configured later. It leaves Selected policies as chosen. A fresh instance records the marker with no policy changes. If the Known Tools file is unreadable, vBot preserves the denials and leaves the file for repair. The persisted marker lets the user change either Tool independently after the migration.
- Later Tools wait in `pending` until decided. Until then an All-mode Agent has them; the WebUI asks (`webui/settings.md` -> New Tools). `agent.new_tools` returns the pending registered Tools and the user's own Agents (not built-in, not Extension-owned) with `enabled` = the policy already gives every pending Tool. `agent.apply_new_tools {tools, agent_ids}` (signed-in principal, Agent lifecycle guard) gives the Tools exactly to the listed offered Agents (`with_tool_choice`: All mode off = `denied`, a selection adds or removes the name, `none` on becomes a selection) and acknowledges them. With `{tools, acknowledge_only: true}` it just acknowledges the Tools, preserving even partial access. Changes publish resource kind `new_tools` (`runtime.set_new_tools_publisher`).
- Not covered: per-Project decisions, and new remote Tools inside an existing MCP connection (they follow the connection Tool).

Coverage: `tests/core/tools/test_known_tools.py`, `tests/core/runtime/test_new_tools.py`, `tests/server/rpc/test_agent_methods.py`, `tests/core/tools/test_availability.py`.

## Followers and retired names

A retired Tool name such as `search_files` is an ordinary unknown name in a persisted Tool policy. The policy keeps its selection mode and grants access only to registered Tools. An old search-only selection grants no shell access. `edit` and `write` are registered again as followers of `apply_patch` (`tools/edit.md`): a persisted `denied` entry vetoes one, and an `allowed` entry grants nothing without `apply_patch`.

A Project Agent's Tool policy is per Team member. See `projects/resolution.md` -> Effective Capabilities for the repository policy, the shipped fallback and vBot overrides.

## Readiness

`Tool.ready` is an optional zero-argument predicate that must be cheap and free of I/O, because it is evaluated at every prompt and Tool-definition build. The filter order is registered -> policy-allowed -> ready. A Tool not ready when a prompt epoch pins its Tool list stays out of that pin and the System Prompt and is announced once it becomes ready; readiness never removes a Tool the Model already knows in the epoch (`chat/request-building.md` -> Tool catalog per prompt epoch). Configuration surfaces keep a not-ready Tool visible with its explanation so persisted policy survives. Dispatch is not list-filtered by readiness but re-evaluates it live: a not-ready Tool returns a clean `tool_not_ready` envelope instead of running, with the Tool's specific `readiness_hint` when supplied and `retryable` from `Tool.readiness_retryable` (a `register` keyword, so also of live Extension Tool declarations; default false, true only when the hint names a retry that can succeed, such as an MCP remote Tool whose connection reconnects). A raising predicate counts as not-ready (logged once at warning).

## Visibility flags and listing

- An ungranted Session-scoped Tool fails `<tool>_unavailable` before allowlist checks; a matching grant still requires dispatch allowlist permission.
- `deferred=True` keeps a Tool registered for policy, metadata, and dispatch while excluding it from Provider definitions and System Prompt Tool lists. Discovery owners deliver selected schemas through ordinary results; catalog changes must not promote deferred Tools implicitly.
- `catalog_visible=False` hides a Tool only from public catalog projections, including Extension capability lists and Project selection. Internal enumeration retains it for policy, collision detection, replacement, fingerprints and teardown; this flag alone neither grants access nor establishes Session scope. Public projections explicitly use `include_catalog_hidden=False`; the default preserves internal enumeration. Coverage: `tests/server/rpc/test_catalog_methods.py`, `tests/core/extensions/test_operations.py`.
- Provider-visible definitions expose only name/description/schema - never handlers, context, internal flags, or display metadata; Definition Profiles resolve per Agent from stable config (deterministic key, sorted set inputs, transient liveness excluded) and a `None` profile hides the Tool.
- `list_tools` filters registered -> allowed -> ready (readiness last, default off); `provider_definitions`/`prompt_definitions` default `ready_only=True`; `tool.list` intentionally includes not-ready/granted public Tools with full metadata so policy editors can explain states. At this boundary `allowed_tools=None`/`["*"]` mean all normal Tools, `[]` means none.
- Internal tools bypass allowlist filtering and enforce their own domain rules.
