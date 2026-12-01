# Goal Tools

`create_goal` starts a Session Goal from a direct user request. `update_goal`
marks an open goal complete, blocked or paused. State, continuation and user
commands belong to `GoalService` (`automation/goals.md`); both Tools delegate
there and register at Runtime bootstrap after the service is built.

## Access and contract

- `create_goal` is configurable and catalog-visible. The user can select or
  deny it for an Agent; On-demand Tools use its declared summary. Its required
  `objective` names the requested end result.
- Optional `max_turns` is the user's explicit limit on automatic follow-up
  turns (1-200). A new goal defaults to 30. A Session that knows an older
  definition learns the additional parameter through `announce_changes`.
- Creation needs direct human input in the exact current Run, including
  delivered steering into an originally automatic Run, outside
  Sub-Agent Sessions and group conversations. It never replaces an open goal;
  a completed goal can be replaced. Creating
  inside a Run starts no second Run.
  Chat supplies `ToolContext.direct_user_input`; Model arguments never set it.
- `update_goal` remains a Session Grant while the goal is active, blocked or
  paused, independent of `create_goal` selection. It is catalog-hidden and
  never on demand. Explicit denials, fixed sets and Tool access `none` retain
  shared policy semantics (`tools/access-policy.md`).
- `status` is required: complete, blocked or paused. `blocked_reason` is
  required for a new blocked status and ignored otherwise. Three automatic turns are
  required before blocking; whether the same condition persisted is Model
  judgment. An unchanged status is an idempotent success.
- Description and parameter changes of `update_goal` are announced to an
  existing prompt epoch, including the blocker field and policy.
- Goal start notes, continuation context and Compaction retention belong to
  `automation/goals.md`; Chat refreshes the Session Grant inside the creating
  Run through ordinary Tool-epoch announcements.

## Results, failures and tolerance

Creation returns `Goal started.` and records the goal-set note and visible
goal row. Repeating the same active objective with the same or an omitted
limit succeeds without resetting its allowance or recording another goal row.
`goal_exists` preserves a different open objective, an explicitly conflicting
allowance or a paused or blocked goal. It reports the stored allowance and
the user's replacement command when the same objective has a different limit.
Turn-specific aliases such as `turn_budget` are equivalent to `max_turns`;
contradictory values fail before creation. `invalid_arguments` refuses an empty
objective, an invalid `max_turns`, an ambiguous limit on total Runs or an
unsupported constraint on steps, iterations, tokens, cost or time. JSON encoding
at any recognized `arguments` or `request` wrapper preserves that check.
Incidental labels such as `budget_label` follow shared dispatch policy.
`goal_creation_not_allowed` identifies non-user scope.
An unexpected failure is `goal_creation_failed`.

An update confirms its terminal status and directs the closing reply: verified
outcome and results for completion, completed work and concrete missing input
for blocking. Both direct the Agent to use Session evidence and finish without
more Tool calls. A pause names `/goal resume` and `/goal clear`. An unchanged
status changes nothing. An optional unadvertised `summary` is left for the
Agent's reply. Other incidental labels are reported by shared dispatch;
safety switches, foreign targets, an explicit objective or turn limit, and
contradictory arguments refuse the update.

Update refusals: `invalid_arguments` (unknown status or missing blocker),
`goal_blocked_too_early` (fewer than 3 automatic turns), `no_goal` (a race with
clear), `goal_complete` (a stale call trying to reopen a completed goal), and
`goal_paused` (blocking a paused goal would allow a subsequent reply to resume it).
`goal_update_failed` reports an uncertain status and directs the user to
`/goal`. No-goal feedback names the user's `/goal`, since the Agent may lack
`create_goal`.

Status aliases are case-insensitive: done/completed/achieved/finished ->
complete; pause/stop/stopped -> paused; block/stuck -> blocked. Field spellings,
wrappers and scalar representations follow shared repair. The blocker is stored in goal metadata,
not logged or echoed as an instruction.

## Agent-facing text

The DSH-derived proposal was approved on 2026-11-05. Creation selection and
the status Session Grant deliberately stay separate; no reduced duplicate
Tool or broadening of shared Agent policy is needed.

| Text | Reason |
|---|---|
| `Start automatic follow-up turns in this Session when the user's direct request takes more than one turn, even if the user did not say "goal".` | Explains continuation and the one-turn boundary without making a slash command or particular language necessary. |
| Summary `Start a goal for a long-running user request.` | Makes that purpose discoverable when the definition is on demand. |
| Objective `The end result the user asked for.` | Elicits the user's result rather than progress or a self-assigned objective. |
| `Use only when the user limits automatic follow-up turns.` / `Omit for 30 on a new goal.` | Counts the automatic turns after the current Run and keeps the Agent from selecting a budget on its own. |
| `Goal started.` | Confirms the effect without repeating the goal-set note or submitted objective. |
| `This goal is already active.` | A repeat after an uncertain outcome leaves progress and remaining automatic turns intact. |
| `create_goal cannot apply ...` | Prevents starting automatic turns after an explicitly requested budget or deadline would have been dropped. |
| `Send the goal in one JSON argument object.` | An unreadable or too deeply nested request can contain a limit; refusing it preserves the requested scope. |
| `If the user specified a limit on automatic follow-up turns, pass max_turns.` / `Continue the task within the requested limit without creating a goal.` | Resolves an ambiguous count without converting a time or token cap into turns. |
| `Its automatic turn limit is ...` / `To change it to ...` | Distinguishes a repeat from a requested allowance change. Only the user can replace an open goal. |
| `Could not confirm whether the goal started.` / `Continue the current task.` / `The user can check the goal with /goal before retrying.` | An unexpected error does not prove whether creation took effect. Check the stored state before another start. |
| `Mark the Session goal complete, blocked or paused, stopping its automatic turns.` | Identifies terminal control rather than a progress log. |
| Status `complete: verify that the entire objective is achieved.` | Preserves the whole-goal check, including completion before the first automatic turn. |
| Status `blocked: the same condition has prevented progress for at least 3 consecutive automatic turns, and no useful step remains without user input or an external change.` | Prevents an immediate give-up after a difficult attempt; the kernel enforces the count and the Agent judges the condition. |
| `Difficulty or uncertainty alone is not a blocker.` | Keeps useful investigation and alternative approaches inside the goal. |
| Status `paused: only when the user asks you to stop or pause the goal.` | Preserves user control; naming pause without a condition previously invited unsolicited pauses. |
| `For blocked, give the condition preventing further progress.` | Captures the actual blocker without soliciting an unused field for other statuses. |
| Result `Goal marked complete; no further automatic turns.` | Confirms that continuation stopped. |
| `Tell the user what was accomplished, how it was verified, and where to find the results.` | Produces a reviewable closing answer instead of ending at the status call. |
| `Say what the user needs to review or do next, if anything.` | Names a real user action without inventing one. |
| Result `Goal marked blocked; automatic turns resume after the user replies.` | Explains vBot's existing reactivation, which differs from DSH's explicit resume. |
| `Tell the user what is done, which condition prevents progress, what you tried, and exactly what is needed to continue.` | Makes the blocker actionable for the user. |
| `Base the report on this Session's evidence; identify missing information instead of inventing it.` | Grounds both terminal reports in actual work. |
| `Finish your reply without further Tool calls.` | Ends the autonomous attempt after its terminal status. |
| Pause result names `/goal clear` | Explains how the user can discard instead of merely pause a goal. |
| Refusals start `Nothing was changed.` | Distinguishes pre-effect refusal from uncertain execution failures. |
| Creation refusals name the non-user scope or the existing status and user command | Prevents retrying a forbidden creation or resuming a different or user-paused objective by mistake. |
| Early-block refusal names the required and current automatic turn count | Explains why continuation remains active; retries within one turn do not satisfy it. |
| Missing-blocker refusal names `blocked_reason` | Gives the repair before any state change. |
| `It changes only the status of the current Session goal.` | Prevents an update that would ignore an explicit goal target or change to its turn limit. |
| `Send the goal update in one JSON argument object.` | A malformed wrapper can hide conflicting status or target fields. |
| `This goal is already complete. The user can reopen it with /goal resume.` | Prevents a stale status call from reopening a completed goal. |
| `This goal is paused. It stays paused until the user resumes it with /goal resume.` | Preserves a pause when blocking would enable automatic turns after the next user reply. |
| `Could not confirm whether the goal status changed.` / `check its current status with /goal.` | An unexpected failure leaves the outcome uncertain. The user can check the persisted status before another update. |
| No-goal feedback names the user's `/goal` | Gives a recovery path even when this Agent cannot create goals. |

## Source and tests

`core/tools/create_goal.py`, `core/tools/update_goal.py`;
`tests/core/tools/test_update_goal.py` covers production dispatch, creation,
authorization, aliases and blocker refusals. `test_chat_goal_session.py` covers
same-Run creation, user `/goal` with creation unselected or denied, and typed
and existing-prefix Compaction retention. `tests/core/automation/test_goals.py`
owns lifecycle; `tests/core/runtime/test_runtime_wiring.py` owns registration.
