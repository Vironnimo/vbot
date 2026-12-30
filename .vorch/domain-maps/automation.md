# Automation

Programmatic Runs, scheduling, background reviews and Librarian Skill curation in `core/automation/`.

## Overview

An Automation starts an Agent on a schedule, calendar event, email, webhook, task from a program or server startup. `CronService` stores Automations as `CronJob` records in `cron/jobs.json` and owns trigger execution, Run settings and destinations. The WebUI, `automation.*` RPCs and `vbot automation` share that catalog. The `cron` Tool can read user Automations and manage time, calendar, email and webhook triggers.

Two kinds of jobs stay outside user management. A system-owned startup job continues an update in its Session. An Extension-owned trigger calls its owner's handler without starting an Agent Run (`automation/cron.md` -> Extension triggers).

`TriggerService` starts and queues work through Chat. Program tasks use Chat's durable input admission. `GoalService` (`core/automation/goals.py`) owns `/goal` and the automatic Runs pursuing a Session Goal (GLOSSARY -> Session Goal). Reflection reviews and Librarian passes have their own scheduling and admission rules below.

## Interfaces

- `CronService` returns detached records. Calendar consumers use its read-only `CronProjection`. The shared `cron` resource reports published catalog changes to clients. `CronDurabilityError` carries the result of an already applied change (`automation/cron.md` -> Once claims, failures and edits).
- Calendar stores events and expands occurrences. Cron schedules the bound jobs and delivers personal reminders. Calendar never imports automation (`automation/event-jobs.md` -> Calendar wiring).
- `TriggerService.trigger_run` uses Runtime's ChatLoop and the ordinary Run SSE stream. Preserve the caller's Tool restrictions, reply surface and activity policy through Queue admission. Without a Session id, Chat validates target, Model and Provider before creation. A rejected start must leave no empty Session. Internal input and Run kind do not by themselves suppress Agent activity.
- Background Bash, Terminal and Sub-Agent results use `submit_completion` with the full Session address. The coordinator joins an active Run at the next Model-request boundary or starts an internal follow-up for unconsumed results. A user-cancelled origin gets a note without a new Run. Delivery respects the bound Session generation across moves (`automation/completion-delivery.md`).
- Manual Compaction runs through `start_compaction_run` as an observable Run (`chat/run-execution.md`).
- `CronService.reference_jobs` raises `CronStorageError` if the catalog cannot load. Reference checks must propagate this failure even when the user-facing list is empty. Individual invalid records leave valid jobs available for checks.
- Hold `AutomationReferences.lock` from the reference check through the guarded change, never while waiting for a Run. Management, Agent and Skill mutations, Calendar edits and Agent Takeover share it. Agent and Project deletion check their respective references. Jobs that can still fire, including paused jobs and system-owned startup work, return `kind: automation`. Only explicitly pinned Sessions block deletion or takeover. Skill merges rewrite named Skill triggers in configured prompts while preserving startup arming.

## Conventions

- `CronService` owns schedule parsing, formatting and projection in the application timezone injected by Runtime. Accessors leave interval, croniter and timezone logic here. Core validates targets. RPC and Tool edges parse the `agent@project` spelling.
- Automations share Model, Reasoning, permissions, delivery and notification settings. Each accepted program task gets its own Run admission, durable receipt and result. Only time-based schedules support watch checks.
- A fresh Session is the default. An Automation's own ongoing Session is replaceable if its generation disappears. A pinned Session is an explicit target (`automation/cron.md` -> Targets).
- Never replay a once fire whose admission a crash left uncertain (`automation/cron.md` -> Once claims, failures and edits).

## Reflection

`ReflectionService` runs automatic and manual reviews in same-Agent review forks (`sessions.md` -> Review fork). Chat reports Run completions for the Settings-based cadence. Each review starts an internal Run. The Agent's callable Tools constrain the scope at dispatch. The review brief alone cannot enforce it. A Librarian pass cannot start during a review or retry of that Agent. During a pass only Memory reviews can start (`automation/reflection.md`).

User requirement: background learning stays quiet, and every change is traceable and reversible in one step. `LearningChanges` (`core/automation/learning.py`) joins personal and shared Project Memory histories with Skill histories across owners for any Run of an Identity Agent. Neither store depends on the other. Undo checks all owners before writing. Failures can require compensation or a retry (`automation/learning-changes.md`).

## Librarian

`LibrarianService` (`core/automation/librarian.py`) curates each Identity Agent's private Skills. A pass ages out unused, unpinned Skills without a Model and may start a consolidation Run as the built-in Librarian (`agent.md`). Its brief names private candidates. Actual writes, including through later user turns in the pass Session, follow Background Writer rules (GLOSSARY -> Background Writer). `librarian.undo` reverts the pass's Skill revisions across owners. It leaves redirected shares and triggers in place (`automation/librarian.md` -> Known gaps).

## Constraints & Gotchas

- Without an Event Loop, Runtime wires Cron but starts no scheduler tasks (`runtime.md`). Only the server's post-ready hook activates Bootstrap, never `Runtime.start()`.
- Completion delivery state is process-local. `TriggerService.aclose` persists pending notices without an execution owner as System Reminders, so Runtime closes it before canonical Sessions.
- Cron owns notification policy. Sessions owns each Run's source and read state (`automation/cron.md` -> App notifications and Run history).

## References

Read these only when your task matches - not by default.

- Program tasks and their origin note, authentication, Session provenance, startup activation, once-Run recovery, Run kinds, trigger options and Queue admission -> `automation/triggers.md`
- Catalog validation, schedules/DST, Session choice, Working Projects, Run overrides, health, delivery, catch-up, fire claims, edits, targets, logging or Extension triggers -> `automation/cron.md`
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
- Try again after a failed or interrupted Run (`TriggerService.retry_run`), automatic continuation after restart (`AutoResumeCoordinator`), saved delegation settings, Sub-Agent/Goal/Cron coordination and continuation messages -> `automation/auto-resume.md`
