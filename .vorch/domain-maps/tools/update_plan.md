# update_plan

`update_plan` lets an Agent keep a step list for its current task, shown to the
user in the Tool call display and above the composer. The plan holds across
Runs while background work will wake the Session, until the Agent replaces it or
stops working on it. Chat settles the stored plan when a Run ends, appends a
plan-update sentence to steering reminders while steps are open, and keeps an
open plan visible after a Compaction (`chat/run-execution.md` -> Open plan
steps). The shape follows Codex's `update_plan`. When offered, it also handles
calls named `TodoWrite`, `todo_write` or `write_todos` through the shared
called-name resolver.

## Access and contract

- Registered at Runtime bootstrap (`register_update_plan_tool`) with its
  `tool:update_plan` System Prompt block (`## Plans`) and `parallel_safe=False`
  so same-turn calls never race on the stored plan. It is configurable and
  catalog-visible: Agents with Tool access `all` get it, Agents with a selected
  list need it added.
- It is in the built-in always-loaded set (`tools/load_tools.md`), because it is
  called before a task's first step. Agents with their own `always_loaded` list
  keep that list and load it on demand through its summary; the `## Plans`
  block is shown either way, since the Tool stays allowlisted. On demand is
  enough in principle (user decision 2026-12-05): a glm-5.4 Sub-Agent loaded it
  unprompted with its first reads, while its Parent on the same Model and
  configuration started work without a plan (2026-12-04).
- `plan` is required: the whole plan, every step with `status` `pending`,
  `in_progress` or `completed`. Every call replaces the plan; there is no
  per-step update.
- Each successful call stores the plan as the Session's open metadata key
  `plan` (`SessionPlans`, `{run_id, tool_call_id, assistant_message_id?, steps}`;
  an empty plan removes it). That stored plan is the only source Chat and the WebUI read;
  the calls in the history are only the record. It holds across Runs while
  background work will wake the Session (user decision 2026-12-05: Runs started
  by background results and goal turns continue one task, and a plan limited to
  one Run vanished while the Agent waited for a Sub-Agent). Stored state
  replaced reading the last call back from history (user decision 2026-12-05):
  that read left the WebUI guessing with its own rule. OpenCode stores its todo
  list per Session the same way; Codex stores none and only reports it to its
  UI. A call through the `call_tool` proxy stores like a direct one. There is
  no read action: after a Compaction Chat shows the open plan itself (user
  decision 2026-12-04).
- Chat closes (removes) the plan silently at the end of a Run once the Agent
  stopped working on it (`_plan_followup.py::settle_plan`, user decision
  2026-12-09: no end-of-Run reminder on open steps): only a Run that worked on
  the plan (it set it, or a `system` Run continuing work) settles it, so an
  unrelated user Run leaves a waiting plan alone even when cancelled or failed.
  A working Run closes the plan unless it completed with open steps while
  background work will wake the Session. A history edit closes it too, and
  forks strip the key. `close` leaves a plan that a later call replaced
  meanwhile. A closed plan gets no steering sentence or post-Compaction note
  and leaves the composer tray, so a task the user stopped or finished is not
  revived in later chat; the Agent gets no notice of the closure, since a
  notice would set off re-planning.
- Every store or close notifies `SessionPlans` callbacks; the server publishes
  them as a scoped `sessions` invalidation, and `session.get` rows carry
  `plan` (see the Plan entry in `webui/chat.md` -> Composer and inputs).
- The handler's only effect is storing the plan of its own Session, so the
  Tool needs no grant.

## Results, failures and tolerance

Results: `Plan updated: <done> of <n> steps completed.`, `Plan updated: all
steps completed.`, or `Plan cleared.` for an empty plan. Steps left out as
cancelled are named: `Left out as cancelled: "<step>".` An unadvertised
`explanation` (Codex) is omitted when empty or a placeholder. A meaningful value adds `explanation has no
effect; tell the user in your reply.`

Tolerance (`argument_normalizer`, `call_syntax.normalize_call_arguments`):
- `todos`, `steps`, `tasks`, `items` mean `plan` across spellings. An extra
  object containing just the plan field or its aliases is a call wrapper. A step's text can come as
  `step`, `content`, `title`, `task`, `text`, `description` or `name`, matched
  across spellings. `activeForm` and other extra fields are ignored.
- A plan string starting with `[` or `{` after whitespace goes through shared
  JSON decoding and quote repair (`tools/call-repair.md`). A list or a single
  step object supplies the steps. Unreadable JSON fails before replacement.
- Other plan text supplies one pending step per non-empty line. The result
  reports how many steps it read. A blank string or a whole-field `"null"` or
  `"none"` (case-insensitive) is refused; `[]` clears the
  plan. Line splitting applies only to the whole field: a plain string item
  in a list is one pending step, including its internal line breaks. A
  missing, null or empty status is `pending`.
- `state` also means `status`. A boolean `completed` or `done` marks a step
  completed when true; false alone means pending and can accompany an explicit
  unfinished state. Conflicting status fields and invalid flags refuse the call.
- Status aliases (case, spaces, dashes and underscores ignored): todo, open,
  not started, planned -> pending; in progress, active, doing, current,
  started, working -> in_progress; complete, done, finished -> completed.
- cancelled, canceled, skipped (Gemini CLI's `write_todos`) leave the step out
  of the plan, so it is neither open nor shown as done; the result names it.
  The cancellation and line-reading notes come only from the actual steps.
  Calls that supply values for the internal result fields are refused.
  Empty fields dropped by shared argument repair have no effect.
- `merge: false` (Cursor's `todo_write`) accepts the shared boolean spellings.
  A true or unrecognized merge request is refused before replacement.

Refusals, all before any effect and starting `Nothing was changed.`: a `plan`
that is not a list, an item that is neither text nor an object, an item without
text (`Step <n> has no text; send a string in step.`; dropping it would change the plan
silently), a true `merge` (a merge of a partial list would drop the steps it
left out; the refusal asks for every step), and a status outside the aliases (`Step <n> has status '<value>'. Use one of: pending,
in_progress, completed.`). An unknown status is refused rather than guessed,
because open steps control whether the plan survives waiting for background
work and whether steering and Compaction reminders treat it as open.

Rejected calls show the refusal without a completion count or checklist.
Pending and successful calls show `<done>/<n> done` and one `plan` block with the
normalized steps (`tools/display.md`), which the WebUI shows as a checklist in
the call and pins above the composer (`webui/chat.md` -> Composer and inputs ->
Plan).

## Agent-facing text

Approved by the user on 2026-12-04; the `## Plans` block was revised and
approved on 2026-12-05 and again on 2026-12-09 after reviewing real Sessions
(end-of-Run reminder removed after 0/13 true positives and standalone closing
calls removed via prompt guidance). The prompt block keeps when to plan; the
definition keeps what a call does.

| Text | Reason |
|---|---|
| `Keep a step-by-step plan for the current task, shown to the user.` | Names the Tool's purpose and that the user sees it, so Agents write steps a user can follow (F1). |
| `Each call replaces the whole plan.` | Agents trained on per-item updates otherwise send only the changed step and lose the rest (F3). |
| Summary `Show the user your plan when a task or question needs more than two tool calls.` | Agents whose `always_loaded` list leaves the Tool out decide from this line whether to load it (`tools/load_tools.md`). It gives them the same threshold as the Plans block, including for questions, and tells them who sees the plan. A Coder Parent on glm-5.4 started a multi-step task without loading the Tool (2026-12-04). |
| `step`: `One concrete work step in plain words (3-8 words, imperative), such as "Add tests for retry handling". List work steps only, not reporting or replying to the user.` | The composer tray shows the current step on one line and cuts the rest, so steps stay short while leaving room for a concrete phrasing (3-8 words) instead of vague stubs or parenthetical jargon. A concrete example replaces `"Run the tests"`, because Agents copy examples in length and specificity. Excluding reporting or replying to the user removes redundant final steps (16 of 28 real planned Runs ended with a report/summary step, 2026-12-09) while still allowing writing a report file as a work step. |
| `plan` has no text | Its earlier text `Every step of the task in order, with its current status.` repeated the replace sentence above; the name, type and `required` list carry the rest (review 2026-12-04). |
| Block `When a task or question needs more than two tool calls, call update_plan alongside the first tool call, or as soon as you realize it will.` | A plan written up front keeps multi-step work explicit for the Agent and visible in the UI. A count replaces the earlier `takes several steps`, which a DeepSeek Agent read as a judgment call and skipped on a five-step review (2026-12-05); `or question` covers multi-call questions (2026-12-05). `alongside the first tool call` keeps the first call from costing a round trip of its own and drops the earlier `with all its steps` demand that clashed with the next sentence; `or as soon as you realize it will` covers tasks that start small and grow mid-Run without forcing a plan on a 3-call lookup's final call (2026-12-09). The count alone keeps trivial turns without a plan (F6). |
| Block `If you need to look around first, make that the first step and refine the plan once you know more.` | Investigations do not know their steps up front; a DeepSeek Agent named the up-front demand as a reason to skip the plan (2026-12-05). |
| Block `The user sees this plan while you work: when moving to the next step, call update_plan alongside that step's first tool call to mark the finished step completed and the next one in_progress, and revise the remaining steps if the scope changes.` | Keeps the shown plan current without extra round trips. Without the live-visibility reason (`sees ... while you work`) and the concrete transition trigger (`when moving to the next step`), Agents either skipped mid-run updates (3 of 4 eval runs on 2026-12-04) or spent standalone turns updating status; `and revise the remaining steps if the scope changes` keeps Agents from treating the initial step list as fixed when an unexpected finding expands or changes the work (2026-12-09). |
| Block `When the work is done, answer directly instead of making a closing update_plan call.` | Without it, Agents spent an extra Model round trip calling `update_plan` solely to mark the final step completed before replying (18 of 73 calls in real Sessions, 2026-12-09); Chat closes the plan silently when the Run ends. |
| Block `Do not repeat the plan as a list in your reply.` | The user already sees the plan above the composer; a list in the reply duplicates it and costs output tokens. |
| Results `Plan updated: ...` / `Plan cleared.` | Confirm the effect with the progress count, so the Agent need not reread or repeat the call (F4). |
| `Read as <n> steps, one per line.` | Tells the Agent how plain text was divided into steps (F4). |
| `plan holds JSON that does not parse. Send the steps as a list of objects, such as ...` | A broken JSON list otherwise became one pending step and replaced the plan. The example gives the shape for the retry (F3, F5). |
| `plan is blank. Send [] to clear it.` | Empty text supplies no steps and the Agent needs an explicit way to clear the plan (F5). |
| Refusals of placeholder or scalar plans name the supplied value and show the list form. | The value is the entire plan argument. Calling it a first step points the retry at the wrong field (F5). |
| `Step <n> contains another plan.` | A mixed step and plan has two plausible readings; storing only the outer step would lose the inner steps (F3). |
| `Step <n> has conflicting text fields. Send one description in step.` | Different spellings and aliases must agree on the step text. Silently selecting one can replace the visible plan with an unintended task (F3, F5). |
| Refusals of conflicting status fields, invalid completion flags or supplied result fields | A guessed status can close unfinished work. A cancellation claim in the result must agree with the steps actually removed. The refusal gives the field to correct (F3, F5). |
| `Left out as cancelled: "<step>".` | Reports the interpretation of a cancelled status, so the Agent knows the step is gone rather than open. |
| `explanation has no effect; tell the user in your reply.` | Codex-trained Models send `explanation`; the note keeps them from assuming the user saw their explanation. An empty field gives them nothing to relay. |
| Refusals start `Nothing was changed.` and name the step and the valid statuses | Gives the repair in one round trip (F5). |
| `update_plan has no merge: send every step of the plan with its status, also the steps that did not change.` | Cursor-trained Models send only changed items with `merge: true`; the refusal names the whole-plan call instead (F3, F5). |
| Post-Compaction plan note (`chat/agent-facing-text.md`) | Owned by Chat; its reasons are there. |

## Source and tests

`core/tools/update_plan.py`; Chat's settlement, steering sentence and Compaction
retention in `core/chat/_plan_followup.py` (Run settlement from
`_run_finalization.py`, steering from `_queued_input.py`, Compaction retention
from `_request_epoch.py`).
`tests/core/tools/test_update_plan.py` covers results, dialects, refusal,
serialization and display;
`tests/core/chat/test_chat_loop_tools.py::test_plan_closes_when_work_stops_and_survives_waiting_for_background_work`
covers silent settlement across completed, cancelled and background-waiting
Runs, and `::test_compaction_inside_a_run_keeps_its_open_plan_visible` the
Compaction note; `tests/core/runtime/test_runtime_wiring.py` owns registration.
