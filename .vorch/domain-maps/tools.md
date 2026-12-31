# Tools

## Overview

`core/tools/` owns Tool contracts, registry metadata, Tool Access Policy resolution, Provider definitions, dispatch, scheduling, display and Tool contributions to the System Prompt. Chat pins the Tool list per prompt epoch (`chat/request-building.md`). Route filters for images and edit dialects affect visibility without changing registration or permissions (`tools/image.md`, `tools/edit.md`).

## Terms

Shared terms in GLOSSARY include Tool, On-demand Tool and Session Grant.

### Readiness
Whether a Tool can run right now. Distinguish it from permission to use the Tool and from stored Extension state (`tools/access-policy.md` -> Readiness).

### Definition Profile
A Model-facing description and input schema selected for an Agent from stable configuration. The canonical Tool contract is independent of that selection (`tools/access-policy.md` -> Visibility flags and listing).

### Failure modes F1-F6
The codes with which Agent-facing text tables name the kind of Agent failure a sentence prevents, from a wrong Tool choice to context waste (code list: `tools/agent-facing-text.md` -> Failure modes). Not the failure codes of Tool results, such as `invalid_arguments`.

## Contracts

- **Agent-facing purpose, clarity and cost:** Design for the user's intended action and observable result. Teach both on first use without relying on error recovery (`AGENTS.md` -> Agent-facing work).
- **Agent error tolerance:** Follow `.vorch/PROJECT.md` -> Tools. Preserve the requested operation, target, values, scope and explicit constraints. A needless correction round trip for a clear call is a defect, including across dialects or copy artifacts. Repair representation silently. Report interpretations requiring judgment in the result. Never substitute a target, change valid application data, drop requested effects or choose between conflicting instructions. If different effects remain plausible, refuse before side effects with the corrected call. Shared repair handles general representations. The Tool owner interprets aliases, wrappers, vocabulary, inapplicable fields and empty selections (`tools/call-repair.md`). Check permissions and execute against the interpreted operation.
- **Result envelope:** `{ ok, error, data, artifacts }` has an exact key set (`is_tool_result_envelope`). Success sets `error: null`. Failure sets `data: null` and includes `error.code` and `error.message`. Only `error` carries optional `retryable` (boolean) and `attempts_made` (integer). On exhausted transient retries set `retryable: true` and report the real count. Omit the flag or set false for validation and fatal errors. Sessions persist compact JSON. Provider wires render plain text with data keys as labels and the first nonempty `content` or `output` string as the body, neutralizing look-alike System Reminder tags (`providers/request-policy.md`).
- **Failure codes follow the phase, not the exception type.** Argument repair or validation errors become `ToolContractError` (`invalid_arguments`). A handler may raise that or `PermissionDenied` (`permission_denied`) only before effects. An invalid result is `invalid_tool_result`. An unexpected handler exception is `tool_execution_error` with unknown effects. Map exceptions once with `tool_failure_for_exception`. Ordinary sibling failures stay per-call envelopes (`tools/registry-dispatch.md` -> Failure codes).
- **Unknown fields:** For a declared parameter list, omitted root `additionalProperties` defaults to closed even for Extensions and MCP. Respect explicitly open schemas. In closed schemas shared repair silently drops undeclared empty values and `commentary` channel labels. It reports other ignored fields. If ignoring a field could change intent, refuse before effects. Reserve `data.note` for strings. Handlers own conditional requirements, leaving unknown fields to the shared contract (`tools/call-repair.md` -> Unknown fields).
- **Model Tool names:** Use the registry name in policy, history, dispatch, events, hooks and UI. Chat translates at the Provider boundary in both directions. Model-facing text uses `model_tool_name` for the working host (`bash` as `powershell` on Windows, `tools/registry-dispatch.md` -> Model Tool names).
- **Approvals:** Tool-owned preflight checks the complete prepared call before effects and Secret substitution; the per-call grant covers exact missing accesses only. An approval wait releases the call's batch slot and fresh authority is rechecked before effects (`permissions/approvals.md`, `tools/registry-dispatch.md`).
- **Secret sinks:** a Tool names the root arguments where Agent Secret references become values (`secret_sinks`: argument -> sink class); dispatch substitutes after validation, on the handler's copy only, and an unusable reference fails `secret_unavailable` before the handler runs (`secrets/agent-secrets.md` -> References and sinks).
- **Called Tool names:** Before Assistant persistence, `called_tool_name` can resolve an unregistered, unoffered spelling to one clear offered Tool. This chooses the operation only. An unresolved name fails `tool_not_found` without execution (`tools/call-repair.md`).
- **Timing** stays outside the envelope. Run events and persisted Tool messages carry a sibling `timing {started_at, completed_at, duration_ms}` for completed calls. Duration is non-negative and measured with a monotonic clock. Never forward timing to adapters.
- **Display metadata** (`ToolDisplay`) is presentation-only per-call data recorded through `ToolContext`; it never enters provider definitions or result envelopes (`tools/display.md`).
- **ToolContext:** Local relative paths start at `effective_cwd` (Working Project repo, else Workspace). Absolute paths bypass it unless forbidden. Memory has its own roots (`tools/memory.md`). SSH working directories exclude Tools marked `local_working_directory` and refuse local path resolution (`computers/ssh.md`). Keep address, Skill scope and Working Project distinct. Only name another callable Tool in a result (`can_call`). To choose between alternatives use `offers`, which also checks listing (`tools/registry-dispatch.md` -> ToolContext).
- **Policy resolution:** `resolve_tool_access` serves prompt and Provider definitions and dispatch. Mode `none` disables every activation path. `denied` vetoes selection and automatic activation, including followers, Memory and grants. All mode includes configurable Tools subject to constraints, even pending New Tools (`tools/access-policy.md`).
- **Concurrency:** Siblings overlap by default. In a Model response later calls wait for a group of consecutive file changes. Serial Tools block in both directions. Results retain call order (`tools/registry-dispatch.md` -> Concurrency and blocking work).
- **Prompt blocks:** `ToolPromptBlockRegistry` contributes a System Prompt block with id `tool:<name>`. Its Block Owner defaults to that Tool but can be overridden. Prompts checks the owner without importing Tool classes. Chat pins a dynamic block's text per prompt epoch (`tools/registry-dispatch.md` -> Prompt blocks).
- **Tool changes in a Session:** Chat alone announces availability. For known Tools, the owner selects definition changes to announce via `announce_changes`. Otherwise the Session retains the known definition and dispatch validates against it. Handlers enforce current limits (`tools/registry-dispatch.md` -> Tool changes).

## Conventions

- When a Tool hands data to another, review both ends, their guidance blocks and notifications together (`tools/registry-dispatch.md` -> Tool handoffs).
- For `context.programmatic`, return the requested data before Model-only shortening. Keep explicit limits, source bounds and permissions (`tools/execute_code.md`).

## Constraints & Gotchas

- Chat alone derives Tool Session Grants for one Session when building request state. Static Run restrictions and live denials narrow dispatch without changing Provider definitions or prompt assembly. Disallowed ordinary Tools fail `tool_not_allowed` before effects. Readiness is checked live, even for a pinned Tool (`tools/access-policy.md`).

## Agent-facing text

This domain owns the shared dispatch texts (unknown-Tool, validation and execution-failure messages, the unknown-field note) in `core/tools/tools.py`, `_tool_call_diagnostics.py`, `contracts.py`, `_contract_validation.py` and `_tool_results.py`. Before you change, add or delete a sentence of them, read `tools/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read these only when your task matches - not by default.

- Changing name resolution, unknown-Tool errors, argument or JSON repair, unknown fields, validation messages, owner normalization or `tool_lab` probes and replay -> `tools/call-repair.md`
- Recording or rendering Tool display: detail blocks, media, file diffs, the rich-media artifact -> `tools/display.md`
- Changing policy, Session Grants, followers, New Tools, `fixed`/`live_call`, readiness, Definition Profiles, visibility or listing -> `tools/access-policy.md`
- Changing registration, dispatch, ToolContext and Project ids, handoffs, failure codes, batches, renames, removals, publication, prompt blocks or Tool-change comparison -> `tools/registry-dispatch.md`
- Scratch working files of a Sub-Agent tree: retention, environment, announcement -> `tools/scratch.md`
- Restoring the retired `history` or `search_files` Tool -> `tools/history.md`, `tools/search_files.md`
- V4A patches, the shared change pipeline and edit engine, tolerant patch parsing, patch results -> `tools/apply_patch.md`
- The replacement dialect (`edit`, `write`), its follower activation, or the edit dialect per Model family -> `tools/edit.md`, `tools/write.md`
- Reading files and media -> `tools/read.md`
- Read stamps, `resolve_path`, mutation locks and atomic replacement -> `tools/file_state.md`
- Tracking Run change statistics -> `tools/change_tracker.md`
- Shell (`bash`/`powershell`), bundled `rg`, CommandManager or `background_tasks` -> `tools/shell.md`
- Interactive PTYs -> `tools/terminal.md`
- Sub-Agent calls and the Sub-Agent branch of `background_tasks` -> `tools/subagent.md`
- Web search -> `tools/web_search.md`
- Fetching web pages -> `tools/web_fetch.md`
- Session status -> `tools/status.md`
- Searching Session history -> `tools/session_search.md`
- Memory reads and changes -> `tools/memory.md`
- Loading Project Context -> `tools/project.md`
- Skill loading -> `tools/skill.md`
- Skill management (`skill_manage`) -> `skills/skill-manage.md`
- Image Tools -> `tools/image.md`
- Generated media Tools -> `tools/generated-media.md`
- Speech Tools -> `tools/speech.md`
- Automations -> `tools/cron.md`
- Calendar Tools -> `tools/calendar.md`
- Phone Tools -> `tools/phone.md`
- Sending through a Channel -> `tools/channel_send.md`
- Telegram-specific operations -> `tools/telegram.md`
- Agent widgets -> `tools/show_widget.md`
- Private links to local web apps -> `tools/portal.md`
- Plan updates and their settlement -> `tools/update_plan.md`, `chat/run-execution.md`
- Launching or killing OS child processes -> `tools/os-processes.md`
- Python programs that call Tools, the `code_mode` client, output or execution lifecycle -> `tools/execute_code.md`
- Classifying texts through the configured Decision Model (`classify`) -> `tools/classify.md`
- Updating an open Session Goal (`update_goal`), including its Session Grant, results and texts -> `tools/update_goal.md`
- Fixed transport for Tools the Tool list does not show (`call_tool`) -> `tools/call_tool.md`
- On-demand Tools: the `load_tools` Tool, which Tools are on demand, loadable-Tool inputs, and the `summary` every loadable Tool must declare -> `tools/load_tools.md`
- Coordinating with other independent Sessions (`peer_session`): global discovery, peer messages, reply forwarding, bounded reads and waiting -> `tools/peer_session.md`
- The hidden App Agent's private `vbot` CLI Tool -> `tools/vbot.md`
- Choosing how a Tool informs the Model beyond its own Result (notes, System Reminders, announcements) -> `model-communication.md`
