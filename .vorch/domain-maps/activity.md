# Session Activity

The server-owned activity of each Session - `working`, `waiting` or `idle` - and its work span, which every Accessor reads instead of reconstructing it from Run events.

## Overview

`core/activity/` (`SessionActivity` in `activity.py`, re-exported by `core.activity`) aggregates Runs (`runs.md`), background shell commands (`tools/shell.md` -> CommandManager contract), notices held by completion delivery (`automation/completion-delivery.md` -> Pending wakes) and Sub-Agent links and forwarding (`subagents/forwarding.md` -> Session activity). Session moves invalidate the affected links (`sessions/lineage.md` -> Fork). Runtime builds it in bootstrap phase 8 (`session_activity`) and closes it right after readiness is withdrawn (`runtime/lifecycle-steps.md`). The server publishes it (`server/events-and-reconnect.md` -> Session activity). The WebUI, the TUI and the tray render it (`webui.md`, `cli.md`).

Not owned here: whether a Run counts toward Agent activity (`RunAdmission.contributes_to_agent_activity`, `runs.md`; this module only reports it), unread completion (persisted by Sessions; Accessors show unread only while `idle`), Run durations in Statistics, Usage and Debug (they stay per Run), persisting a Run's span start (the Run's terminal timing, `runs/lifecycle.md`), and stopping work (Stop all, `subagents.md` -> Conventions).

## Requirements (user decisions 2026-10-21)

1. A Session is not finished while anything pending will wake it again by itself. The server owns one three-state activity that every Accessor reads; none reconstructs it from events.
   - `working`: an active Run or queued input.
   - `waiting`: no Run, but Sub-Agents whose answers go to this Session (link `reply_target == "parent"`) that work or wait themselves (transitively), including the gap between a child Run's end and its notice reaching completion delivery and previously Parent-addressed answers after a reply-target change; background commands with armed delivery that are not services, including the window between their end and their notice reaching completion delivery; waking notices held by completion delivery that are neither read nor `suppress_run`.
   - `idle`: none of that.
2. Finished means finished: the unread marker and the tray's Run-completed toast appear only once the Session is `idle`, not at every Run end. Failure toasts stay immediate.
3. Terminals never count toward `waiting` (notices they already submitted count like any notice). A background command stops counting once any process of its process tree listens on a TCP port (a service: dev server, database); the classification is sticky. Watchers without a port keep counting (accepted gap; Stop all ends them).
4. `waiting` looks almost like `working` (amber: both mean not finished), told apart subtly (WebUI: a ring instead of a filled dot) and by the tooltip, which names what is pending.
5. While a Session is `waiting`, its stop control is Stop all (`chat.stop_all`), which ends all work that would wake it.
6. The work span is the user-facing duration of the whole piece of work. Live counters outside the transcript (TUI status row, tooltips) show it, also while waiting; the end notice names the total. Statistics, Usage and Debug stay per Run.
7. (User decision 2026-10-29, replacing the 2026-10-21 rule that the WebUI Run footer keeps each Run's own duration with `(Waiting)` and that the span is not persisted.) The Runs of one work span read as one Run in the transcript (user decision 2026-12-06 extends this to one header over directly consecutive Runs and the span's change statistics in its footer; `webui/chat.md`): one footer, on the span's last Run, with `Working`, `Waiting` or the final status, the time from the work's start (ticking while working or waiting) and a tooltip with the Model responses and Tool calls across its Runs. Each finishing Run therefore records its span start (`timing.work_started_at`); everything recorded per Run before stays recorded (`webui/chat.md`).

## Terms

### Work span
The user-facing duration of a whole piece of work: from the confirmed leave of `idle` to the next confirmed `idle`, across all Runs and waiting time of the Session (Interfaces). Not a Run's duration.

### Pending wake
Something that will start a Run in the Session by itself, without user input: a counted Sub-Agent, background command or held result. Not a Queue item, which makes the Session `working`.

### Service command
A background command one of whose processes listens on a TCP port; from then on it is no pending wake, though it still delivers its result when it ends (`tools/shell.md` -> CommandManager contract).

## Interfaces

- `SessionActivity(*, runs, commands, completions, subagents, sessions, clock=..., monotonic=..., sleep=...)` subscribes to `ChatRunManager`, `CommandManager`, `TriggerService`, `SubAgentCoordinator` and `ChatSessionManager`. The clocks and `sleep` are test seams.
- `state(address) -> SessionActivityState` (as last published; `IDLE` for a Session not followed) and `snapshot()` (every non-idle Session with its state) read under a lock and may be called from any thread.
- `await pending_wakes(address) -> WaitingFor` reads current wake sources without the Session's own Run or UI settle periods. It follows durable Child links transitively, including unpublished activity and already Parent-addressed answers after a recipient change; only changes to the inspected Sessions invalidate its snapshot. Unavailable links raise rather than report no work. Goals use it and retain their separate Service-command policy (`automation/goals.md`).
- `add_changed_callback(callback)` calls `callback(address, state, finished)` on the Event Loop for each published change and returns the unsubscribe function; `finished` (`FinishedWork(started_at, finished_at, duration_ms)`) comes only with a move to `idle`. Callback failures are logged.
- `SessionActivityState(state, work_started_at, waiting_for, contributes_to_agent_activity)`: `waiting_for` (`WaitingFor(subagents, commands, results)`) is all zero unless `waiting`; `contributes_to_agent_activity` is False only while `working` with every active and queued Run excluded from Agent activity; `waiting` always counts.
- Construction binds a span reader on the Run source (`ChatRunManager.bind_work_span`), which returns the Session's current span start (also inside the settle period) or `None`; every finishing Run records it as `timing.work_started_at` (`runs/lifecycle.md`). `aclose()` unbinds it.
- `aclose()` unsubscribes and cancels pending recomputes and settle periods; nothing is published afterwards.
- Source contracts it relies on: the Run-finished callback runs after the next queued item started (`runs/lifecycle.md` -> Terminal settlement); `CommandManager.pending_wakes` and its change callback (`tools/shell.md`); `TriggerService.pending_completion_wakes` and `add_completion_changed_callback`; `SubAgentCoordinator.forwarding_pending`, `add_forwarded_callback`, `parent_link`, `parent_links`, `child_sessions` and `parent_answer_pending` (`subagents/forwarding.md` -> Session activity).
- Server contract (event payload, hello field, list-row fields, order after Run terminal events): `server/events-and-reconnect.md` -> Session activity.

## Conventions

- Event-driven: a Run start or finish, Queue membership change, command change, completion-delivery change and finished forwarding mark the Session dirty; one worker task per Session recomputes until nothing is dirty. A published change of a Session (or its finished forwarding) also recomputes its Parent.
- A move into `working` or `waiting`, and any change of `waiting_for` or of the contributes flag, publishes at once. A move to `idle` starts a settle period (`IDLE_SETTLE_SECONDS`, 2 s), and only a recheck after it publishes `idle`, so the short hand-offs (command end -> notice submission, child Run end -> forwarding, Run end -> next queued Run) never flicker. If another Session's Parent link has not been discovered, the idle recheck also consults this Session's durable subtree. An unavailable read defers confirmation. Changes to a known child during link or pending-answer reads invalidate the entire publication check, including the idle recheck, even when the child stays working. Leaving `idle` inside the settle period continues the same span.
- Run admission records the work span start and resets any pending idle confirmation synchronously. A Run that finishes before the next activity recompute still contributes its timing, including when it continues an existing span.
- `finished_at` is when the Session became idle, not when that was confirmed; `duration_ms` comes from the monotonic clock.
- Sub-Agents: a child counts for the Parent its link names while the link says `reply_target == "parent"` and the child is not published `idle`, has an active or queued Run, or still forwards a Run. Already committed Parent answers also count while forwarding is pending, even after the link redirects future output to the user. Candidate links are read afresh on every recompute because a user input can redirect a child's answers. Siblings share one Session read snapshot. A failed batch uses individual reads to preserve the error handling. Fresh wake queries also fetch later siblings individually once an answer lookup or subtree walk has suspended the traversal. Publication treats an unavailable link or Parent-answer read as pending (WARNING once, INFO on recovery). After a temporary storage error, publication rechecks the affected Session with capped exponential backoff even without another source event. Unrelated Sessions and incoming events continue independently. Fresh wake queries propagate both failures. Each followed child's Parent is cached until the child is idle with nothing left to forward. A move carries the work span and any remaining idle confirmation time to the destination. Clearing the old address emits no `FinishedWork`. The destination and all affected Parent links are rechecked even if wake sources stay unchanged. A first Parent lookup or a fresh wake query that discovers a moved address during the read must be repeated.
- Logging: published changes are DEBUG (`Session activity changed (...)`); a command classified as a service is INFO at its owner (`tools/shell.md`).
- Tests drive a real `ChatRunManager` with fakes for the other sources and a controlled clock and sleep; no real waits.

## Constraints & Gotchas

- The live span is process-local (each Run keeps only its recorded span start): a restarted server starts every Session `idle` (no Run, background command or held notice survives a restart as wake work), and every Accessor replaces its state with the new hello. The Runtime builds Session activity inside the synchronous `bootstrap`, after Cron, Channels and command recovery were started but before the Event Loop runs any of their tasks, so no change can precede its subscription; keep it in that synchronous stretch.
- A user input that redirects a child's answers to the user takes effect for the Parent at the child's next change; until then the Parent stays `waiting`.
- A child stays published non-idle through its own settle period, so its Parent reaches `idle` up to one settle period later per tree level.
- Shutdown closes Session activity right after readiness is withdrawn, so the work stopped at shutdown publishes no `idle` and no `finished_work`. Synchronous `stop()` skips it; marks without a running Event Loop are ignored.
- Keep the names apart: `activity_status` is the background job list and `session.activity_list` lists completed Sessions; Run events' `contributes_to_agent_activity` is the per-Run flag. `has_active_run` on list rows stays a pure active-Run flag (Live voice reads it), and `CommandManager.has_pending_delivery` keeps counting services (Goals read it).

## Source and tests

`core/activity/activity.py` (`__init__.py` re-exports); service detection `core/tools/_service_detection.py` and `process_tree.listening_pids`; wiring `core/runtime/_bootstrap.py`, `_shutdown.py`; server `server/rpc/event_bridge.py`, `server/_app_lifecycle.py`, `server/_streams.py`, `server/rpc/session_methods.py`. Tests: `tests/core/activity/test_session_activity.py` (states, settle, span, contributes flag, transitive Sub-Agents, reply targets, forwarding gap, live wake queries and source-change races), source contracts in `test_command_manager_delivery.py`, `test_automation_completion.py` and `test_runs_lifecycle.py`, server contracts in `test_event_bridge.py`, `test_websocket_handshake.py` and `test_session_methods.py`.
