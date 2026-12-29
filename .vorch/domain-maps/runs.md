# Runs

`core/runs/` owns the execution lifecycle of a Session turn, the Queue, cancellation and replay of Run events.

## Overview

All producers (Chat, Automation, Channels, Sub-Agents, Tools and Commands) must use the shared `ChatRunManager` and its single Queue per Session. Give it a `RunExecutor`, an async callable that receives the Run and returns the result. Chat owns Model and Tool execution, retry and fallback, Message construction and persistence through Sessions, and the events it emits. The manager starts the executor in a background task, settles the outcome and drains the Session's Queue.

Sessions owns durable history. Run timelines, active work, reservations and completed-Run lookup are process-local. The server projects this state for Accessors.

## Terms

Run, Queue, Steer and Run Admission Guard are shared terms in `.vorch/GLOSSARY.md`.

### Waiting-Work Admission

A reservation against the manager's waiting capacity for work accepted before it can enter the Queue, such as a Channel attachment awaiting download (`runs/queue-and-admission.md` -> Waiting work).

## Data Model

- **Session identity.** One active Run per `SessionAddress` (Project anchor, Agent id, Session id). Independent addresses can run in parallel. A caller can choose a Session id, so even the same Agent and Session ids can address different Sessions. `start`, `enqueue` and Session guards take the whole address. Scalar Session lookups, Queue controls and cancellation require the keyword `project_id` (`None` for an Identity Agent), parsed from the outside Agent address. The `Run` keeps `working_project_id` separately as internal execution context.
- **`RunKind`** is the immutable origin, independent of `internal` and attention. Sessions uses it for read acknowledgement at admission (`sessions/runs.md`). Calendar-triggered Cron jobs start `cron` Runs, while `calendar` remains valid in history. `UNATTENDED_RUN_KINDS` and `is_unattended_run_kind` are the shared definition of background learning Runs (Reflection reviews and Librarian passes). Tool dispatch carries the kind on `ToolContext.run_kind` for guards such as `skill_manage` (GLOSSARY -> Background Writer). Statistics and Usage share this set for origin classification (`statistics/reconcile-and-aggregates.md` -> Origin, `core/usage/_chat_origin.py`).
- **Session generation.** `Run.session_generation_id` returns the admission's expected generation or, for a Run admitted without a precondition, the terminal commit's `history_generation_id` once published. Otherwise it returns `None`. `capture_continuation_source()` snapshots that value. Use it for delayed work such as Sub-Agent forwarding and Session Goals, since the address can already belong to another Session.
- **`Run`.** Active execution state includes `contributes_to_agent_activity` (default true). Admission's `completion_activity` can replace it at finish. A completed Silent answer is excluded (`runs/events.md`). Session activity still reports the Session's work (`activity.md`).
- **Progress.** `Run.iteration_count` is the Agentic Loop count owned by the Run, updated by Chat and exposed in Run responses, active snapshots and terminal events (`chat/run-execution.md`).
- **Outcome.** `RunStatus` changes from `running` to `completed`, `failed`, `cancelled` or `interrupted`. Interruption means execution ended without a trustworthy completion after bounded recovery. Keep this distinct from ordinary failure and user cancellation. Expected manager and Run errors for caller and RPC mapping derive from `RunError`.

## Events

The emitting domain owns the payload. Chat owns Message, Tool, streaming, Provider status, fallback and error events (`chat/run-execution.md` -> Agentic progression and events) and `model_step_usage` (`chat/usage.md`). For `run_change_stats` see `tools/change_tracker.md`, for `compaction_*` see `compaction/run-coordination.md` -> Run events, for `speech_playback` see `tools/speech.md` and for Sub-Agent events see `subagents/tree-control.md`. Lifecycle payloads live in `runs/lifecycle.md` -> Terminal payloads.

Each `RunEvent` has a never-reused Run-local sequence, including transient deltas. Its bare Agent id and Project anchor travel together so consumers can recover the full address. `Run.subscribe(after_sequence=...)` replays retained events and follows the live stream through the terminal event. Slow subscribers may be evicted.

**Finished-Run replay retention.** Only a bounded, contiguous ending survives terminal publication. Subscribe during execution for the full timeline. Read durable history for older output (`runs/events.md` -> Sequencing and replay).

## Interfaces

- `ChatRunManager.start` starts immediately or raises `ActiveRunError` for a busy Session. `enqueue` can return a `QueuedRunItem` whose future already resolves to a running Run. Otherwise work waits in the shared FIFO Queue, subject to steering, pauses and execution ownership. `RunAdmission` carries the immutable origin, activity, work correlation and any expected Session generation through drain. Cancelling a bare future abandons only transient work. An accepted Accessor input survives its waiter.
- Queued Runs and Channel ingress reservations share one system-wide waiting limit. Transfer reservations atomically through the manager. Peer waits observe new input. Session activity observes Queue membership (`runs/queue-and-admission.md` -> Queue items).
- **Lifecycle transitions.** Hold the matching Run Admission Guard across destructive work and follow-up metadata writes. A Session write lock alone cannot prevent a later Run recreating that address. `has_activity_for_*` snapshots include work excluded from Agent attention and cannot synchronize a check followed by an awaited mutation. A guard excludes conflicting preparation, active or queued work and overlapping guards. While held it blocks new admission with `RunAdmissionBlockedError`. Scope and producer reservations are in `runs/queue-and-admission.md`.
- `Run.emit` publishes and returns the event. Suppressed events return `None`. Non-terminal events stop at settlement or cancellation request. Use `allow_after_cancel` only to settle already published output or activity (a partial answer or announced Compaction) or report a result already committed despite cancellation (a Compaction checkpoint). Never use it for new or late results.
- `Run.request_cancel` is best effort. It signals active per-Tool callbacks before Run callbacks. Executors can check `raise_if_cancelled` between steps. `cancel_tool_call` alone affects just one call. The manager drains cancellation cleanup within a shared budget before terminal publication.
- `get` and `cancel` use the Run id, `active_run` and `cancel_by_session` the full Session identity. Preserve both `reason` and `initiator`. Sessions uses both to decide read state (`sessions/runs.md` -> Completion activity). Stop leaves Sub-Agents and background commands running. Stop all reaches the subtree (`subagents/tree-control.md` -> Stop and Stop all). Manager shutdown uses `aclose` to close admission and cancel outstanding work.
- `Run.wait()` returns the result or raises the failure, `RunCancelledError` or `RunInterruptedError`. An interrupted Run keeps the partial result.

## Cross-Domain Contracts

- Runtime wires Sessions as manager persistence before Chat starts. Standalone managers can omit persistence. Run-start callbacks see the installed Run before durable admission. Sessions records the Run, kind and any Extension execution owner in one transaction before executor entry. `Run.wait_admitted()` waits for admission and raises the terminal error or `RunCancelledError` if the Run ends first.
- The manager freezes the outcome against cancellation, runs `add_completion_finalizer` callbacks while history is writable (Chat's Extension `run_end` and its notes), then attempts terminal persistence. `add_completion_observer` callbacks such as Reflection see the outcome after that attempt, before terminal publication. A failed commit cannot claim durable completion. Callback failures become diagnostics (`runs/lifecycle.md` -> Terminal settlement).
- Run owns transient Accessor controls for Compaction requests (consumed by Chat's Compaction coordinator) and Tool background callbacks. `run_controls_changed` carries the authoritative projection. Run responses and reconnect snapshots carry it with a sequence so stale replies cannot restore retired actions. Terminal Runs expose no actions.
- The server owns transport mapping and opaque Provider metadata removal. RPC and Run SSE can expose retained events. The shared socket carries summaries, including `provider_heartbeat` for Parent liveness, and excludes high-rate deltas (`server/events-and-reconnect.md` -> Run bridge).

## Constraints & Gotchas

- Sessions persists ordinary Accessor input. Chat restores unstarted receipts into this Queue before startup producers run. Other queued work is transient. Restart settles abandoned running rows as interrupted. Auto-Resume may continue eligible Sessions in a fresh Run (`automation/auto-resume.md`).
- The manager alone settles a managed Run before releasing its Session. Executors emit domain events and return or raise (`RunInterruptedError` for interruption). Leave the terminal `mark_*` call and outcome logging to the manager. Sessions owns restart recovery and its log.

## Internal source routing

Public imports go through `core.runs`. `runs.py` installs Runs and drains the Queue. The manager uses `_admission_guards.py` for reservations and guard scopes, `_queue.py` for waiting capacity, Queue edits and Steer, and `_settlement.py` for execution through terminal publication. `run.py` owns one Run, with admission records and errors in `_admission.py`, callback cleanup in `_cancellation.py` and replay in `_events.py`. `_approvals.py` owns operator requests and Run-local rejections (`permissions/approvals.md`), `_errors.py` retained exception snapshots and `_timeline*.py` the live fold (`chat/timeline.md`).

## References

- Changing Run events, replay, approval watches, the shared event stream, `RunTimeline` or Silent answers -> `runs/events.md`
- Changing Run or per-Tool cancellation, shutdown, completion callbacks, terminal settlement, payloads or logging -> `runs/lifecycle.md`
- Changing admission preparation or guards, Queue edits, drain or observers, steering, waiting capacity, Accessor receipts or Extension execution ownership -> `runs/queue-and-admission.md`
- Changing the Run bridge, public projections, reconnect or SSE -> `server/events-and-reconnect.md`
