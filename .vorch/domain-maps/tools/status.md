# Status Tool

Reports current or targeted agent/session/runtime status through the same status builder used by chat commands.

## Interfaces

- Tool name: `status`
- Registration: `register_status_tool(registry, agent_resolver, sessions, models, chat_runs, started_at, providers=None, projects=None, context_window_resolver=None, reasoning_render_describer=None, timezone_name_loader=None)` - resolves the target agent through the run-path `AgentResolver` seam (so a project session reports the resolved config agent), and uses the optional `ProjectStore` to label the session's project.
- The model-facing schema is one flat object with optional `session_id` and `agent_id` (no `minLength`), `required: []`, and no `additionalProperties` keyword. Descriptions explain all three targeting forms; unknown arguments follow the shared rule (`tools.md` -> Unknown fields); the handler rejects malformed ones and requires `session_id` when selecting another Agent.
- Targeting rules:
  - No arguments checks the calling Agent's current Tool Context Session.
  - `session_id` checks that Session for the calling Agent.
  - `agent_id` plus `session_id` checks an exact Agent/Session pair in the caller's addressing scope. A qualified `agent@project` from a Sub-Agent result resolves to its bare id in that Project. A different Project, including from an Identity Session working there, is refused before Agent resolution. The caller's own Session also resolves its temporary Agent binding.
  - The normalizer accepts `current` action/wrapper forms, field formatting, `session`/`session_key` and `agent`/`agent_name`. An `id` beginning with `ses_` names a Session. Conflicting literal ids refuse. In `id`, `work_id` and `subagent_id`, a `sub_` or `cmd_` value carries a task id to the handler; other meaningful values refuse.
  - Blank values and placeholders count as omitted. Bare `current` can refer to the calling Agent or Session; `this`, `active` and `mine` also refer to the calling Session. A matching live owner or Session takes precedence over a placeholder or a task-shaped id in its named field. Only a generated `sub_`/`cmd_` id shape in `agent_id` triggers task guidance. The task refusal names `background_tasks` only while callable. Missing `session_id` for another Agent asks for the actual id.
- Success data contains the status text built from Agent, Session, project, model, runtime, run activity state, context usage, and cache usage, plus machine-readable `agent_id` and `session_id`. All report content, including run activity and cache details, is text-only: the tool does not add machine-readable activity or cache fields.
- The `Project:` line shows the Session's Working Project as `<display name> (<id>)`, the bare id when its name is unavailable, or the placeholder when the Session has no Working Project. The `/status` command uses the same label.
- The status text carries `Last request cache:` and `Session cache:` lines. They render provider-reported cache read/write tokens and hit rate only when cache fields are present on assistant usage whose input was measured (an estimated output alone does not exclude a turn); otherwise they render the placeholder, so providers without cache reporting do not look like a 0% hit.
- The status text renders activity as `running` or `idle`; unknown/missing Agent or Session targets return failure envelopes.
- Display: no summary. A status call must render as `status`, not `status ({})`.
- The `Context usage:` line is the Session's Context projection, the value `chat.history` returns (`status_session_facts_from_snapshot` -> `latest_session_context_usage`), as `<tokens> / <window>`: the window the projection records, else the Context capacity a Run of the Agent budgets against (`context_window_resolver`, an async callable wired to `ChatLoop.context_capacity`; `chat/usage.md`): a window the Provider reported for the route, else the route's effective window, capped by the Provider's input limit, so the line never shows the full window where a Run budgets against less. A Session without a projection renders the placeholder; token counters alone are never shown as Context.
- Both surfaces consume the Sessions-owned `status_snapshot`: SQL supplies Session start, User-turn count, latest Assistant Usage, whole-Session Usage/cache aggregates, the Context projection inputs, and no complete transcript. The Agent-callable Tool's handler is async: the target lookup and the report run on the cancellation-safe Tool worker (`run_tool_worker`), the Context capacity is awaited between them; `/status` uses the command worker path the same way.

## Constraints & Gotchas

- The `/status` command and status tool share the same status text builder. `/status` always reports the current Session; the tool may target another Session.
- Active Run timestamps render in the status text; an idle Session renders placeholders.
- Times render in the configured application zone (`timezone_name_loader`, wired to `Runtime.timezone_name`) and name it (`%Z`). When that zone cannot be loaded (an invalid persisted `settings.timezone` raises `SettingsValidationError`), the report falls back to UTC with a warning log instead of failing, like `session_search` (`test_status.py::test_status_times_name_the_configured_zone_or_utc`).
- Expected target errors distinguish malformed ids (`invalid_arguments`), missing targets (`agent_not_found`, `project_not_found`, `session_not_found`) and an unusable Agent or Session Model (`agent_unavailable`, `retryable: false`, with the resolver's reason). Missing-target guidance asks for the correct id and, if omitted, the Session owner.
- `status` reports a chat Session; it does not track Sub-Agent work or background commands. Their progress belongs to `background_tasks` with `action: "status"` (`tools/shell.md`); `subagent` results carry the child `agent_id`/`session_id` that this Tool accepts.

## Agent-facing text

Failure modes F1-F6: `tools/agent-facing-text.md` -> Failure modes; earlier review labels: `tools/shell/agent-facing-text.md`.

| Text | Failure it prevents | Evidence |
|---|---|---|
| Task id: `status was not run: <id> is a Sub-Agent id. To see that Sub-Agent, call background_tasks {"action": "status", "id": "<id>"}. status reports a chat Session and takes session_id, with agent_id for another Agent's Session.` (`cmd_`: `is a background command id. To see that command, ...`; without `background_tasks`: the middle sentence left out) | A task id read as an ambiguous `id` or looked up as a Session (`No Session cmd_x exists ...`), with no pointer to the Tool that serves it (F1, F2); a call to a Tool the Agent cannot call (F1). A task id in `agent_id` got the missing-`session_id` refusal, whose suggested call kept the task id and a placeholder (F2). | Review B4 (`status {"id": "cmd_x"}` and `status {"session_id": "cmd_x"}` named neither the id's kind nor `background_tasks`). Re-review 2026-10-12, texts finding 5 (`status {"agent_id": "cmd_x"}`). |
| `Report a chat Session's Agent, model, context and cache usage, runtime, and active Run.` | Distinguishes the Run snapshot from whole-Session activity, which also counts pending work after a Run ends. The parameter rules already identify the current Session. | The shared status builder asks for the active Run only. |
| `Owner of session_id. Omit for your own Sessions.` | Gives the second id for a teammate's Session without encouraging Agents to fill it when checking their own. | Own, other same-Agent, and teammate Session targeting cases in `test_status.py`. |
| `Unknown status action … Omit action to read a Session.` / `Invalid session_id … Pass the Session's exact id.` / `Invalid agent_id … Pass the owner's Agent id or agent@project address.` | Identifies the unusable value and the accepted input, so malformed identifiers do not look like missing records. | Production-dispatch review and refusal tests. |
| `Agent … belongs to Project … From here, status can inspect only …` | A qualified address from a Sub-Agent result can name another Project. Stripping the Project would redirect the lookup. | Same- and cross-Project tests. |
| `To inspect Agent …, pass the session_id of the Session you want along with agent_id.` | Asks for the missing choice without providing a literal placeholder for the Agent to copy. | Dispatch review of a foreign Agent without a Session. |
| `Check the session_id.` / `If another Agent owns the Session, also pass its agent_id.` / `Check the session_id and its owner's agent_id.` / `Tell the user this Session's Agent is unavailable.` | Missing-target replies keep the requested target. When another Agent was named, the old suggestion to omit only the Session id immediately failed again. | Dispatch recovery tests. |
