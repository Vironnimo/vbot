# Session Activity

`SessionActivity` in `core/activity/activity.py` (exported by `core.activity`) owns the published state and work span of each Session. Every Accessor reads the server's decision.

## Overview

`SessionActivity` aggregates Runs and queued input (`runs.md`), background commands (`tools/shell.md` -> CommandManager contract), held results (`automation/completion-delivery.md` -> Pending wakes) and Sub-Agent links and forwarding (`subagents/forwarding.md` -> Session activity). A committed Session move retargets affected links (`sessions/lineage.md` -> Fork).

The Run manager applies the producer's Agent activity policy. Sessions persists completion read state. The server publishes activity, and Accessors render it. Tree control owns Stop all (`subagents/tree-control.md`). For Work span, Pending wake and Session activity see `.vorch/GLOSSARY.md`.

## Requirements (user decisions 2026-10-21)

1. A Session is unfinished while anything pending will wake it by itself. Accessors must not reconstruct activity from Run events.
   - `working` while the Session has an active Run or queued input.
   - `waiting` without either, while a Pending wake remains. Count Sub-Agents answering this Session that work or wait themselves, transitively. Include the gap from a child's Run end until forwarding hands over its answer and any Parent-addressed answer still owed after a recipient change. Count background commands with armed delivery through handover of their results, and held waking notices until read or suppressed.
   - `idle` once none of this remains and the transition is confirmed.
2. Show the unread marker and tray completion toast only once the Session is `idle`. Failure toasts stay immediate.
3. Terminals never count toward `waiting`. Notices they already submitted count like any notice. Every background command counts until it ends, including a watcher or a test server listening on a port. Leaving one running keeps the Session waiting until Stop all or its end. A `detached` launch never counts (user decision 2026-12-24).
4. `waiting` looks almost like `working` (both amber). Distinguish them subtly (a ring versus a filled dot in the WebUI) and name pending work in the tooltip.
5. The stop control while `waiting` is Stop all (`chat.stop_all`), which ends work that would wake the Session.
6. Show the whole work span on live counters outside the transcript (TUI status row, tooltips), including while waiting. The end notice names the total. Statistics, Usage and Debug keep per-Run durations.
7. The WebUI presents the Runs of a span together (user decisions 2026-10-29 and 2026-12-06). Directly consecutive Runs share a header. Only the span's last Run has a footer, with `Working`, `Waiting` or final status, time from the work's start (ticking while working or waiting), combined change statistics and a tooltip covering Model responses and Tool calls across the Runs. Keep the span start and the per-Run records for reloads (`webui/chat.md`).

## Interfaces

- `state(address)` reads the last published `SessionActivityState` (default `IDLE`). `snapshot()` returns all published non-idle Sessions. Both are safe from any thread.
- `work_span_id` identifies a span across Runs and Session moves. `work_started_at` gives its UTC start. Both are `None` while idle. Clock corrections can repeat a start across an idle boundary. `waiting_for` counts Sub-Agents, commands and results, all zero outside `waiting`. `contributes_to_agent_activity` is false only while `working` with every active and queued Run excluded. A waiting Session always counts.
- `await pending_wakes(address)` returns current `WaitingFor` counts independent of the Session's own Run and display settling. It includes unpublished descendant work and answers still owed to the Parent. An unavailable read raises. Session Goals (see GLOSSARY) and Chat's plan follow-up use this query before continuing (`automation/goals.md`, `core/chat/_plan_followup.py`).
- `add_changed_callback` returns an unsubscribe function. Each published change calls `callback(address, state, finished)` on the Event Loop. Only confirmed completion supplies `FinishedWork` with `work_span_id`, `started_at`, `finished_at` and `duration_ms`. Callback failures, including synchronous cancellation, are logged and isolated from other callbacks and Parent updates.
- `ChatRunManager.bind_work_span` supplies the manager with a reader for the current span start and id (including during idle confirmation) or `None`. Each finishing Run records both in `timing` (`runs/lifecycle.md` -> Terminal payloads).
- The server owns event ordering after Run terminal events, the hello snapshot and list projections (`server/events-and-reconnect.md` -> Session activity).

## Conventions

- Recompute on source events. Publish `working`, `waiting`, changes of pending counts and changes of the attention flag immediately. Recheck `idle` after a two-second settle period so a handoff between sources cannot end a span prematurely. A child remains published through its own settle period. Its Parent can take another settle period per tree level to reach `idle`.
- Run installation records the start synchronously and cancels pending idle confirmation. Even a Run ending before the first recompute contributes its timing. New work during settling continues the same span. `FinishedWork.finished_at` is when the Session became idle, before confirmation. `duration_ms` uses the monotonic clock.
- A Session move carries the work span and remaining settle time. Clearing the old address emits no `FinishedWork`. Recheck the destination and affected Parents even without a change in wake sources.
- An unavailable child link or Parent answer must not make the Parent appear finished. Publication treats the read as pending or defers idle confirmation and retries temporary storage failures. Live queries propagate these failures.

## Constraints & Gotchas

- Spans are process-local. A restart begins with an empty activity projection. A Run keeps its recorded span id and start, but recovered input and continuations count through fresh activity. Accessors replace live state from the new hello.
- Runtime builds Session activity in the synchronous stretch of bootstrap after scheduling Cron, Channels and command recovery and before their tasks can run. Subscribe before accepted inputs are restored and before yielding to producers (`runtime/lifecycle-steps.md`).
- Runtime calls `SessionActivity.aclose()` before cancelling Runs or withdrawing readiness. This unsubscribes sources, unbinds the reader and cancels recomputes and settle periods. Shutdown publishes no completion. Synchronous `stop()` skips async cleanup. Marks outside a running Event Loop schedule no recompute.
- `activity_status` is the background job list. `session.activity_list` lists completed Sessions. `has_active_run` on a list row stays a pure active-Run flag for Live voice. A Run event's attention flag covers that Run alone.

## Source and tests

Runtime wiring lives in `core/runtime/_bootstrap_tools.py` and `_shutdown.py`. `tests/core/activity/test_session_activity.py` covers the state and span rules, attention, transitive wake queries, moves and races. Server tests cover event order (`test_event_bridge.py`), hello (`test_websocket_handshake.py`) and list rows (`test_session_methods.py`).

## References

- Changing source notifications, idle confirmation, live wake queries, Sub-Agent traversal, Session moves or retry behavior -> `activity/recomputation.md`
- Changing activity events, hello or list projections -> `server/events-and-reconnect.md`
- Changing Run grouping, duration or activity indicators in Chat -> `webui/chat.md`
