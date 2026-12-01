# Automation

Programmatic Runs, scheduling, background reviews and Librarian Skill curation in `core/automation/`.

## Overview

An Automation starts one Agent in response to a time, calendar event, email, webhook event, task from a program, or server start. `CronService` owns the shared catalog at `cron/jobs.json`, the trigger components, execution settings and destinations. Python uses `Cron job` for the record. The WebUI, `automation.*` RPCs and `vbot automation` manage the same catalog. The `cron` Tool can read user automations and can manage time, calendar, email and webhook triggers. vBot's system-owned update continuation is hidden from management surfaces.

`TriggerService` starts or queues non-WebUI work through Chat. Program tasks use Chat's durable input admission. `ReflectionService` owns background self-improvement reviews (shared fork-review orchestration plus the automatic cadence). `LearningChanges` (`core/automation/learning.py`) reads and undoes the Memory and Skill changes of one Run. `LibrarianService` (`core/automation/librarian.py`) curates each Identity Agent's own Skills on a schedule (-> Librarian). `GoalService` (`core/automation/goals.py`) owns Session Goals: `/goal` and the automatic Runs that pursue one (-> References).

## Terms

### Session Goal

An objective set for a Session by the user or its Agent from a direct user request, pursued through automatic Runs (`automation/goals.md`). Its lifecycle belongs to the Session.

## Interfaces

- `CronProjection` is the detached, read-only Cron projection Calendar consumers use.
- The shared `cron` resource reports committed catalog changes to clients.

- `TriggerService` is DI-wired with the Runtime's one ChatLoop; programmatic Runs stream through the same SSE path as normal sends.
- Calendar events drive Cron jobs of schedule type `event` (Conventions -> Event jobs); the calendar keeps events only and runs nothing (`calendar.md`). `CronService` reads it through the narrow `EventCalendar` protocol (`_cron_events.py`: `get_event`, `iter_occurrences`, `system_timezone_name`, `add_changed_callback`) and serves the calendar's `EventJobs` protocol (`core/calendar/event_jobs.py`: `check_event_change`, `event_deleted`). Runtime builds the calendar first, passes it as `CronService(calendar=)` and binds the service back with `CalendarService.bind_event_jobs`; the calendar never imports automation.
- `trigger_run(...)` starts or queues through the trigger loop, forwarding reply surface, static Tool ceiling, live denial resolver, per-Run Tool-iteration limit, persistence hook, Run origin/kind, and activity policy through every admission path. No `session_id` creates a Session only after target/model/provider preflight passes, so a rejected trigger never leaves an empty Session. That path also passes the new Session's `working_project_id` and creation `actor` to Chat's admission. Channels supply `RunKind.CHANNEL`. Scheduled Runs and visible startup Runs use `RunKind.CRON`. System-owned startup work uses internal `RunKind.SYSTEM` with activity disabled; `internal=True` persists a note instead of a visible turn. Attention opt-out is explicit - neither `internal` nor run kind alone implies exclusion.
- **Completion coordinator:** producers submit uniquely identified Bash/Terminal/Sub-Agent results (`submit_completion`), keyed exactly `(project_id, agent_id, session_id)`, whose Future resolves only when durably persisted into a combined completion note; terminal exceptions mean no durable target exists. Ready results join an active Run at its next Model-request boundary (Chat's `deliver_background_completions` seam) without extra requests; otherwise one internal follow-up Run delivers them, or a System Reminder note when that cannot start. `cancel_completion` withdraws a notice only until a delivery claims it; after that the result is delivered once, as submitted. User-cancelled origins append notes instead of starting Runs - no cancellation-triggered cascades. Extension-owned notices keep their exact execution owner and never fall back to an arbitrary Session write.
- Manual Compaction runs through `start_compaction_run` as an observable Run (`chat/run-execution.md`).
- `CronService` returns detached records and atomically saves a version 2 document. Invalid entries are reported and retained. An unreadable catalog blocks changes. Version 1 catalogs require offline conversion (`json-documents.md`).
- `AutomationReferences` owns the reference lock shared by management, takeover and calendar mutations. It returns `kind: automation` for jobs that can still fire, including paused jobs and system-owned startup work. Agent and Project deletion check their respective references. Only explicitly pinned Sessions block deletion or takeover. Skill merges rewrite named Skill triggers in configured prompts, retaining startup arming.

## Conventions

- `CronService` owns schedule parsing, formatting and projection in the application timezone (`server.timezone`, injected by Runtime); accessors must not duplicate interval/croniter/timezone logic.
- Time and event triggers start Cron Runs, startup triggers fire once the server is ready, and each accepted program task starts its own durable Run. Shared settings cover Model, Reasoning, permissions, delivery and notifications. Program tasks always return their own receipt and result. Watch checks apply to time-based triggers.
- A new Session is the default. With the persisted `same` rule (`session: dedicated` in the `cron` Tool), the first Run establishes the Automation's own Session. Deletion, archival or replacement of its generation makes the next Run create a fresh one. A pinned Session is chosen explicitly. Program callers may continue a Session created under their own credential namespace.
- **Catch-up** (user decision 2026-10-08): a fire that came due while vBot did not run the job (server off, computer asleep, a stalled scheduler) starts once, late, for the most recent missed due time; earlier missed due times are counted, never replayed. The late Run gets a `context_note`, read as a System Reminder, so it can adapt or decline; no limit bounds how late it starts.
- **Personal reminders** (user decision 2026-12-01): Calendar owns the visible entry, event jobs deliver its notifications. The operator can convert an existing time-based Automation into a reminder in one action when the trigger can be represented exactly (`automation/event-jobs.md`).
- **Event jobs** (user decision 2026-10-08, replacing the Calendar actions): a Cron job of schedule type `event` binds to every occurrence of one calendar event through an event time such as `start - 30m`, runs once per occurrence while that occurrence's window is open, never completes, and is deleted with its event.
- At-most-once beats duplicate execution across restarts: Cron never replays a once fire that a crash left uncertain (`automation/cron.md` -> Once claims, failures and edits).
- Target validation is core-owned: RPC/Tool edges only parse the `agent@project` spelling (`automation/cron.md` -> Targets).

## Reflection

`ReflectionService` owns background self-improvement reviews: a review forks the source Session same-Agent and starts one internal Run in the fork whose brief and dispatch boundary follow the reviewed scope (`memory`, `skill` or `combined`); a dimension exists only while the effective Agent can call all of its Tools. The briefs are Model instructions, not runtime guards, assembled by `core/prompts/briefs.py` (`prompts/learning-briefs.md`). The cadence trigger counts completed visible Runs through Chat's Run completion observer and reviews on the Settings interval. Detail -> `automation/reflection.md`.

- The review is a real Run (admission, cancellation, viewing, history, traces) without attention status and without a Tool-round limit (`chat/run-execution.md`). Its fork stays a Recall-hidden review fork that follows its source (`sessions.md` -> Terms -> Review fork).
- Reviews and Librarian passes of one Agent exclude each other: the Skill dimension is not due while a pass runs, and a pass does not start while an automatic review or a manual Skill review of the Agent is starting or running (`ReflectionService.reviewing`, `LibrarianService.running`).
- Automation and Chat never import the server event bus; the server event bridge stamps the review Run's `source_session_id` onto its payloads (`server/events-and-reconnect.md`).
- **Outcome and undo (user requirement: background learning stays quiet, and every change is traceable and reversible in one step):** `LearningChanges` (Runtime `learning_changes`, `core/automation/learning.py`) reads and undoes, all or none, the personal and shared Project Memory and Skill changes of any Run of an Identity Agent (reviews and Librarian consolidation Runs) by `(agent_id, run_id)`, derived from their histories without storing anything new. It is the one place both stores meet; Memory and Skills never know each other (-> `automation/learning-changes.md`).

## Librarian (scheduled Skill curation)

`LibrarianService` (Runtime `librarian`) keeps each Identity Agent's private Skill library small and current. Passes run as the built-in Librarian (`agent.md`), with its own Model settings and only `skill` and `skill_manage`. The brief limits candidates to that Agent's own unpinned Skills and calls others read-only; this is instruction scope, not authorization. Writes follow the Background Writer contract (`skills.md`), including unpinned shared Skills; global, Project, bundled and Extension writes are refused. A pass ages out unused unpinned Skills without a Model, then runs one internal consolidation Run of kind `librarian` in a kept Session of the Librarian bound to the Agent (`skill_agent_id`); passes run one at a time over all Agents.

- **Invariants:** every Librarian write is a Skill History revision with actor `librarian` (aging directly through `SkillAuthoringService`, consolidation through `skill_manage` in a Librarian Session, also while the user talks with it there), so the Background Writer guards (`skills.md`) apply (no pinned Skill; `automation/librarian.md` -> A pass). A pass is reversible as a whole through `librarian.undo`, across Skill owners. `RunKind.LIBRARIAN` is in `UNATTENDED_RUN_KINDS` (its Sessions are not Skill use, its Runs have the Statistics origin `reflection` and count as the Librarian's activity), and a Session carrying it is hidden from Recall and listed only in the Librarian's own scope (`runs.md`, `sessions.md`, `statistics.md`).

## Constraints & Gotchas

- Runtime startup without asyncio loop wires Cron but never starts scheduler tasks.
- Bootstrap activates only via the server's post-ready hook - never inside `Runtime.start()`.
- Only busy Sessions queue triggers. Guarded or invalidated triggers fail at admission. The Queue shares the 32-item system limit and loses queued triggers on restart. Removing an item raises `RunCancelledError` for its producer. Producer-task cancellation still propagates. Recurring Cron jobs keep scheduling. A removed one-shot fails and releases its fire claim.
- Queue transfer consumes a trigger's Waiting-Work Admission. Immediate starts, including fresh Sessions, failures and cancellations release it (`test_automation.py`).
- Completion delivery state is process-local; closing it (`TriggerService.aclose`) persists pending notices without an owner as a System Reminder, so Runtime closes it before canonical Sessions (`automation/completion-delivery.md`).

Cron owns notification policy; Sessions owns each Run's source and read state (`automation/cron.md` -> App notifications and Run history).

## References

Read these only when your task matches - not by default.

- Program tasks, request authentication, Session provenance, startup activation and once-Run recovery -> `automation/triggers.md`
- Automation records: validation, schedules/DST, Working Projects, Run overrides, health/failures, delivery, catch-up, fire claims, edits, targets and logging -> `automation/cron.md`
- Cron jobs with a `watch`: the check before each Run and its runner, baselines, the change note, check failures -> `automation/cron-watch.md`
- Cron webhook jobs: the `/api/hooks/` route, secrets, URL, waiting requests, the webhook note -> `automation/cron-webhooks.md`
- Cron email jobs: filters, mail hand-over, email note -> `automation/cron-email.md`
- Cron jobs bound to calendar events: event times, owed occurrences and their windows, the event context note, event-change checks, deletion with it -> `automation/event-jobs.md`
- Background completion delivery: `submit_completion`/`cancel_completion`, request-boundary joins, follow-up Runs, delivery claims, Extension-owned notices, pending wakes, close -> `automation/completion-delivery.md`
- Reflection reviews: briefs, Tool gating, review orchestration, cadence counters, `/reflect`, attribution -> `automation/reflection.md`
- Reading or undoing the Memory and Skill changes of a learning Run (`learning.changes`, `learning.undo`, review outcomes) -> `automation/learning-changes.md`
- Choosing how background producers inform the Model (persisted notes vs internal triggers) -> `model-communication.md`
- Running, extending or interpreting the learning evaluation of reviews, `/learn` and Librarian passes (fixture fidelity and deviations, case schema, scoring, text packs, reports, compare) -> `automation/learning-evaluation.md`
- Session Goals: `/goal`, automatic goal Runs and their pauses, the goal metadata, the goal note across Compaction, or the WebUI goal bar -> `automation/goals.md`
- Changing or debugging Librarian passes (schedule and first pass, aging rule, consolidation Run setup and candidates, pass Sessions, `librarian.json` state and pass history, `librarian.*`, CLI, the Librarian brief) -> `automation/librarian.md`
