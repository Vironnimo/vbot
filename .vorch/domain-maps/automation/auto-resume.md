# Auto-Resume after Restart

Automatic continuation of working Sessions interrupted by a server restart, update or crash (`core/automation/auto_resume.py::AutoResumeCoordinator`, `core/sessions/_store_auto_resume.py`). Controlled by Settings `server.resume_interrupted_runs` (flat raw key `resume_interrupted_runs`, boolean, default `true`).

## Eligibility and safety guards

`Runtime.start()` calls `AutoResumeCoordinator.prepare(enabled=...)` once during normal operational startup (skipped in safe startup modes and when `operational_producers="disabled"`), after `recover_interrupted_runs()` settles running rows and before `GoalService.pause_after_restart()` and `CommandManager.start(recover=...)`. `claim_auto_resume_candidates` marks every unchecked Run stopped by `shutdown`, `update` or `process_restart` (`auto_resume_checked = 1`) in one transaction so a later restart cannot revive an earlier stop, and drains `session_open_terminals`.

When enabled, a host-stopped Run qualifies when all hold:
- Live Session, non-inherited, latest own Run of the Session, no newer conversation entry after it, and no queued durable Accessor input waiting in that Session.
- Run kind in `user`, `channel`, `cron`, `subagent`, `system`, `session_message`, excluding system bootstrap Runs (`work_id` starting with `boot_work_`), Extension-owned Runs (`run_execution_owners`) and temporary Session bindings.
- Not waiting on an approval (`approval_wait_json IS NULL`; clean `shutdown`/`update` marks approval-waiting Runs `auto_resume_checked = 1` at `finish_run`).
- Did not already persist a complete non-interrupted Assistant answer without Tool Calls.
- Stopped within `AUTO_RESUME_MAX_AGE_SECONDS` (30 minutes), measured from `completed_at` for `shutdown`/`update` and from `pre_recovery_activity_at` (captured before `recover_interrupted_runs` writes) for `process_restart`.
- Crash-loop guard: if the interrupted Run was itself started by Auto-Resume (`auto_resume_of IS NOT NULL`), it must have completed at least one Model step (`iteration_count > 0` or a non-interrupted non-programmatic Assistant entry).

## Startup coordination

- **Background shell commands:** `prepare()` holds idle completion wakes on `TriggerService` (`hold_completion_wakes`) for every resuming Session so `CommandManager` recovery notices wait and join the resumed Run at its first Model-request boundary instead of starting a duplicate Run. Each Session's hold releases immediately after admission (or on skip/failure/shutdown).
- **Sub-Agents:** claiming a resuming Sub-Agent Run retires its stale host-stopped `subagent_answer_handoffs` row. `activate()` starts Sub-Agent resumes before Parent/other Sessions, keeping `RunKind.SUBAGENT` and `work_id`, so `SubAgentForwarding` follows the resumed Run and wakes its Parent on completion. A resuming Parent's reminder lists direct children that are resuming automatically and any that did not resume.
- **Open interactive Terminals:** `TerminalManager` checkpoints live Agent-attached non-Extension terminals in `session_open_terminals`, deleting rows on normal exit, kill, detach or scope close while leaving them intact on server shutdown (`aclose`/`stop`). On restart, closed terminals appear inside the resuming Session's Auto-Resume reminder, or as one idempotent non-waking Note (`restart-terminals:<startup_id>`) for non-resuming Sessions.
- **Session Goals:** `AutoResumePlan.keep_active_goal_addresses` skips `GoalService.pause_after_restart` for active goals whose Session is resuming, waiting on a resuming Sub-Agent or pending background command/Queue item, or whose last Run completed within 30 minutes (the last case starts its next automatic turn via `GoalService.continue_after_restart` once ready). A deferred goal scan keeps the same exclusions when the database becomes available. Disabled Auto-Resume or a skipped Run leaves `pause_after_restart` unchanged.
- **Automations and Channels:** resumed `RunKind.CRON` Runs restore the Cron job's execution overrides, ceiling, approval scope, SSH scope and notification callbacks and record terminal success/failure (including `chat` notification staging) on `CronExecution`. The existing Session supplies its Working Project. A resumed Cron Run occupies a shared Cron execution slot until its outcome is recorded. Its scheduler and startup activations wait for that checkpoint or a skipped admission before calculating the next fire. A resumed once-only startup Run retains the original work receipt. Resumed non-Cron Sessions recover their latest `ReplySurface` and attach the Channel relay. A database read failure logs a warning and the Run continues in its Session. With a readable catalog, Sessions owned by an eligible system-owned `startup` continuation (`vbot update`) are skipped even if it already fired in this startup. If the initial catalog read fails, Auto-Resume logs a warning and proceeds. A Cron resume needs its job settings and skips if they remain unreadable. Startup Automations still wait for catalog recovery, so a recovered update continuation can start an additional Run in an already resumed Session.

## Agent-facing text

The System Reminder texts live in `core/automation/auto_resume.py`.

| Text | Reason |
|---|---|
| `vBot restarted during your previous turn and automatically resumed this Session so you can finish the unfinished work.` | The existing interruption notice states only why the turn stopped and gives no instruction to continue; without this, Models treat an internal turn with no user message as an open prompt or stop without finishing the task. Does not distinguish crash from clean restart because the Agent acts the same way for both. |
| `Check the current state of any interrupted step before repeating it, then continue from where work stopped.` | Directs grounded continuation so side-effecting work that may have run right before the restart is checked rather than blindly repeated, scoped to interrupted steps only. |
| `These Sub-Agents were also interrupted by the restart and are resuming automatically; wait for their results instead of starting them again:` | Prevents a resuming Parent from assuming its delegated Sub-Agents died in the restart and spawning duplicates. |
| `These Sub-Agents were interrupted by the restart and did not resume automatically:` | Keeps a resuming Parent's picture accurate when a Sub-Agent hit a safety guard and stayed stopped. |
| `These interactive terminals attached to this Session were closed by the vBot restart and are no longer running:` | Interactive PTYs die with the server; naming the closed terminals upfront prevents wasted `terminal` calls against missing ids. |

## Coverage

`tests/core/automation/test_auto_resume.py` covers shutdown/crash claiming, disabled mode, age/crash-loop/approval/kind/answered guards, Sub-Agent/Parent coordination, open-terminal checkpoints across shutdown vs detach, active `/goal` retention/continuation, held background-command wakes, Cron completion/delivery recording, and system update continuation exclusion.
