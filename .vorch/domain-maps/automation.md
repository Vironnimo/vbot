# Automation

Programmatic Runs, scheduling, background reviews and Librarian Skill curation in `core/automation/`.

## Overview

An Automation starts one Agent in response to a time, calendar event, email, webhook event, task from a program, or server start. `CronService` owns the shared catalog at `cron/jobs.json`, the trigger components, execution settings and destinations. Python uses `Cron job` for the record. The WebUI, `automation.*` RPCs and `vbot automation` manage the same catalog. The `cron` Tool can read user automations and can manage time, calendar, email and webhook triggers. vBot's system-owned update continuation is hidden from management surfaces.

`TriggerService` starts or queues non-WebUI work through Chat. Program tasks use Chat's durable input admission. `ReflectionService` owns background self-improvement reviews (shared fork-review orchestration plus the automatic cadence). `LearningChanges` (`core/automation/learning.py`) reads and undoes the Memory and Skill changes of one Run. `LibrarianService` (`core/automation/librarian.py`) curates each Identity Agent's own Skills on a schedule (-> Librarian). `GoalService` (`core/automation/goals.py`) owns Session Goals: `/goal` and the automatic Runs that pursue one (-> References).

## Terms

### Session Goal

An objective set for a Session by the user with `/goal`, pursued through automatic Runs (`automation/goals.md`). Its lifecycle belongs to the Session.

## Interfaces

- `CronService` returns detached records; `CronProjection` is the detached, read-only Cron projection Calendar consumers use; the shared `cron` resource reports committed catalog changes to clients.
- `TriggerService` is DI-wired with the Runtime's one ChatLoop; programmatic Runs stream through the same SSE path as normal sends.
- Calendar events drive Cron jobs of schedule type `event`; the calendar keeps events only, runs nothing and never imports automation (`automation/event-jobs.md` -> Calendar wiring, `calendar.md`).
- `trigger_run(...)` starts or queues through the trigger loop, forwarding reply surface, static Tool ceiling, live denial resolver, per-Run Tool-iteration limit, persistence hook, Run origin/kind, and activity policy through every admission path (queueing: `automation/triggers.md` -> Queued triggers). No `session_id` creates a Session only after target/model/provider preflight passes, so a rejected trigger never leaves an empty Session. That path also passes the new Session's `working_project_id` and creation `actor` to Chat's admission. Channels supply `RunKind.CHANNEL`. Their user messages use `submit_channel_message` for automatic steering and return at Queue admission. Scheduled Runs and visible startup Runs use `RunKind.CRON`. System-owned startup work uses internal `RunKind.SYSTEM` with activity disabled; `internal=True` persists a note instead of a visible turn. Attention opt-out is explicit - neither `internal` nor run kind alone implies exclusion.
- **Completion coordinator:** background Bash, Terminal and Sub-Agent results reach their Session through `submit_completion`, keyed exactly `(project_id, agent_id, session_id)`: they join an active Run at its next Model-request boundary or start one internal follow-up Run, and user-cancelled origins append notes instead of starting Runs (`automation/completion-delivery.md`).
- Manual Compaction runs through `start_compaction_run` as an observable Run (`chat/run-execution.md`).
- `AutomationReferences` owns the Agent reference lock (`AutomationReferences.lock`), shared by every mutation that checks or creates Agent references: management, takeover, calendar, Skill and Agent mutations. It returns `kind: automation` for jobs that can still fire, including paused jobs and system-owned startup work. Agent and Project deletion check their respective references. Only explicitly pinned Sessions block deletion or takeover. Skill merges rewrite named Skill triggers in configured prompts, retaining startup arming.

## Conventions

- `CronService` owns schedule parsing, formatting and projection in the application timezone (`server.timezone`, injected by Runtime); accessors must not duplicate interval/croniter/timezone logic.
- Time and event triggers start Cron Runs, startup triggers fire once the server is ready, and each accepted program task starts its own durable Run. Shared settings cover Model, Reasoning, permissions, delivery and notifications. Program tasks always return their own receipt and result. Watch checks apply to time-based triggers.
- A new Session is the default. With the persisted `same` rule (`session: dedicated` in the `cron` Tool), the first Run establishes the Automation's own Session. Deletion, archival or replacement of its generation makes the next Run create a fresh one. A pinned Session is chosen explicitly. Program callers may continue a Session created under their own credential namespace.
- At-most-once beats duplicate execution across restarts: Cron never replays a once fire that a crash left uncertain (`automation/cron.md` -> Once claims, failures and edits).
- Target validation is core-owned: RPC/Tool edges only parse the `agent@project` spelling (`automation/cron.md` -> Targets).

## Reflection

`ReflectionService` owns background self-improvement reviews: a review forks the source Session same-Agent and starts one internal Run in the fork whose brief and dispatch boundary follow the reviewed scope (`memory`, `skill` or `combined`); a dimension exists only while the effective Agent can call all of its Tools. The briefs are Model instructions, not runtime guards, assembled by `core/prompts/briefs.py` (`prompts/learning-briefs.md`). The cadence trigger counts completed visible Runs through Chat's Run completion observer and reviews on the Settings interval. Detail -> `automation/reflection.md`.

- The review is a real Run (admission, cancellation, viewing, history, traces) without attention status and without a Tool-round limit (`chat/run-execution.md`). Its fork stays a Recall-hidden review fork that follows its source (`sessions.md` -> Terms -> Review fork).
- A Librarian pass cannot start during the Agent's reviews or retries. While a pass runs, only Memory reviews can start (`ReflectionService.reviewing`, `LibrarianService.running`).
- Automation and Chat never import the server event bus; the server event bridge stamps the review Run's `source_session_id` onto its payloads (`server/events-and-reconnect.md`).
- **Outcome and undo (user requirement: background learning stays quiet, and every change is traceable and reversible in one step):** `LearningChanges` (Runtime `learning_changes`, `core/automation/learning.py`) reads and undoes, all or none, the personal and shared Project Memory and Skill changes of any Run of an Identity Agent (reviews and Librarian consolidation Runs) by `(agent_id, run_id)`, derived from their histories without storing anything new. It is the one place both stores meet; Memory and Skills never know each other (-> `automation/learning-changes.md`).

## Librarian (scheduled Skill curation)

`LibrarianService` (Runtime `librarian`) keeps each Identity Agent's private Skill library small and current. Passes run as the built-in Librarian (`agent.md`), with its own Model settings and only `skill` and `skill_manage`. The brief limits candidates to that Agent's own unpinned Skills and calls others read-only; this is instruction scope, not authorization. Writes follow the Background Writer contract (`skills.md`), including unpinned shared Skills; global, Project, bundled and Extension writes are refused. A pass ages out unused unpinned Skills without a Model, then runs one internal consolidation Run of kind `librarian` in a kept Session of the Librarian bound to the Agent (`skill_agent_id`).

- **Invariants:** every Librarian write is a Skill History revision with actor `librarian` (aging directly through `SkillAuthoringService`, consolidation through `skill_manage` in a Librarian Session, also while the user talks with it there), so the Background Writer guards (`skills.md`) apply (no pinned Skill; `automation/librarian.md` -> A pass). A pass is reversible as a whole through `librarian.undo`, across Skill owners. `RunKind.LIBRARIAN` is in `UNATTENDED_RUN_KINDS` (its Sessions are not Skill use, its Runs have the Statistics origin `reflection` and count as the Librarian's activity), and a Session carrying it is hidden from Recall and listed only in the Librarian's own scope (`runs.md`, `sessions.md`, `statistics.md`).

## Constraints & Gotchas

- Runtime startup without asyncio loop wires Cron but never starts scheduler tasks.
- Bootstrap activates only via the server's post-ready hook - never inside `Runtime.start()`.
- Completion delivery state is process-local; closing it (`TriggerService.aclose`) persists pending notices without an owner as a System Reminder, so Runtime closes it before canonical Sessions (`automation/completion-delivery.md`).
- Cron owns notification policy; Sessions owns each Run's source and read state (`automation/cron.md` -> App notifications and Run history).

## References

Read these only when your task matches - not by default.

- Program tasks, request authentication, Session provenance, startup activation, once-Run recovery, or how triggers queue on busy Sessions -> `automation/triggers.md`
- Automation records: catalog format, validation, schedules/DST, Working Projects, Run overrides, health/failures, delivery, catch-up, fire claims, edits, targets and logging -> `automation/cron.md`
- Cron jobs with a `watch`: the check before each Run and its runner, baselines, the change note, check failures -> `automation/cron-watch.md`
- Cron webhook jobs: the `/api/hooks/` route, secrets, URL, waiting requests, the webhook note -> `automation/cron-webhooks.md`
- Cron email jobs: filters, mail hand-over, email note -> `automation/cron-email.md`
- Cron jobs bound to calendar events: the Calendar wiring, personal reminders, event times, owed occurrences and their windows, the event context note, event-change checks, deletion with it -> `automation/event-jobs.md`
- Background completion delivery: `submit_completion`/`cancel_completion`, request-boundary joins, follow-up Runs, delivery claims, Extension-owned notices, pending wakes, close -> `automation/completion-delivery.md`
- Reflection reviews: briefs, Tool gating, review orchestration, cadence counters, `/reflect`, retries, attribution -> `automation/reflection.md`
- Reading or undoing the Memory and Skill changes of a learning Run (`learning.changes`, `learning.undo`, review outcomes) -> `automation/learning-changes.md`
- Choosing how background producers inform the Model (persisted notes vs internal triggers) -> `model-communication.md`
- Running, extending or interpreting the learning evaluation of reviews, `/learn` and Librarian passes (fixture fidelity and deviations, case schema, scoring, text packs, reports, compare) -> `automation/learning-evaluation.md`
- Session Goals: `/goal`, automatic goal Runs and their pauses, the goal metadata, the goal note across Compaction, or the WebUI goal bar -> `automation/goals.md`
- Changing or debugging Librarian passes (schedule and first pass, aging rule, consolidation Run setup and candidates, pass Sessions, `librarian.json` state and pass history, `librarian.*`, CLI, the Librarian brief) -> `automation/librarian.md`
- Try again after a failed or interrupted Run (`TriggerService.retry_run`), automatic continuation after restart (`AutoResumeCoordinator`), saved delegation settings and Sub-Agent/Goal/Cron coordination -> `automation/auto-resume.md`
