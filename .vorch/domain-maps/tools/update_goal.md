# update_goal

`update_goal` marks an open Session Goal complete, blocked or paused. The user
starts the goal with `/goal`. State, continuation and commands belong to
`GoalService` (`automation/goals.md`, GLOSSARY -> Session Goal).

## Access and contract

- Chat grants `update_goal` while the goal is active, blocked or paused.
  The Tool is catalog-hidden and exempt from on-demand loading. Explicit
  denials, fixed sets and Tool access `none` follow the shared policy
  (`tools/access-policy.md`).
- `status` is required: complete, blocked or paused. `blocked_reason` is
  required for a new blocked status and ignored otherwise. Three automatic turns are
  required before blocking; whether the same condition persisted is Model
  judgment. An unchanged status is an idempotent success.
- Description and parameter changes of `update_goal` are announced to an
  existing prompt epoch, including the blocker field and policy.
- Goal start notes, continuation context and Compaction retention belong to
  `automation/goals.md`.

## Results, failures and tolerance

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
`/goal`. When the Session has no goal, the result tells the user how to start one.

Status aliases are case-insensitive: done/completed/achieved/finished ->
complete; pause/stop/stopped -> paused; block/stuck -> blocked. Field spellings,
wrappers and scalar representations follow shared repair. The blocker is stored in goal metadata,
not logged or echoed as an instruction.

## Agent-facing text

| Text | Reason |
|---|---|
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
| Early-block refusal names the required and current automatic turn count | Explains why continuation remains active; retries within one turn do not satisfy it. |
| Missing-blocker refusal names `blocked_reason` | Gives the repair before any state change. |
| `It changes only the status of the current Session goal.` | Prevents an update that would ignore an explicit goal target or change to its turn limit. |
| `Send the goal update in one JSON argument object.` | A malformed wrapper can hide conflicting status or target fields. |
| `This goal is already complete. The user can reopen it with /goal resume.` | Prevents a stale status call from reopening a completed goal. |
| `This goal is paused. It stays paused until the user resumes it with /goal resume.` | Preserves a pause when blocking would enable automatic turns after the next user reply. |
| `Could not confirm whether the goal status changed.` / `check its current status with /goal.` | An unexpected failure leaves the outcome uncertain. The user can check the persisted status before another update. |
| No-goal feedback names the user's `/goal` | Names the command the user can use to start a goal. |

## Source and tests

`core/tools/update_goal.py` registers the Tool. `tests/core/tools/test_update_goal.py`
covers status transitions, aliases and refusals through production dispatch.
`tests/core/chat/test_chat_goal_session.py` covers the Session Grant, direct and
proxy calls, and the goal note across Compaction. `tests/core/automation/test_goals.py`
covers the lifecycle. `tests/core/runtime/test_runtime_wiring.py` covers registration.
