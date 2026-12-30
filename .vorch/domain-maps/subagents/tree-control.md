# Sub-Agent Tree Control

How Sub-Agents are listed, checked, inspected and stopped: `background_tasks` list, status and stop, Stop and Stop all, the `chat.work` entry list, `inspect`, and the tree projections and events the WebUI reads.

## `background_tasks` list, status and stop

These actions request `subagents(caller, strict=True)`. A failed descendant read returns `task_unavailable` before any stop, not an empty list or an ownership denial. The caller's own commands remain addressable without descendant links. Other consumers of `subagents` retain tolerant reads.

A targeted stop verifies the listed Sub-Agent id and Session generation under a Run admission preparation reservation. A replaced target returns `idle` and leaves the replacement's work untouched. Both subtree stops hold reservations for the root and captured descendants through resource cleanup. They recheck descendant links and generations in a batch before withdrawing Queue items, excluding branches that changed during discovery.

List shows every Sub-Agent in tree order, then commands of the caller and every descendant; a descendant's command names it in `subagent`. It never repeats answers. An `idle` Sub-Agent whose latest settled conversational Run ended unfinished (`cancelled`, `interrupted`, `failed`) carries `last_turn` in both `list` and `status` (omitted for completed or active Sub-Agents). A note against polling appears for the caller's running commands or direct working/queued children whose reply target is Parent; a resume note appears when a direct Parent-addressed `idle` child stopped unfinished without user cancellation and the caller can call `subagent`. Status adds `project_id`, non-empty `running` and actionable `next` text (explaining an unfinished last turn and offering `subagent` `send` only while `subagent` is callable and the user did not stop it). A user-directed child keeps its ordinary status and adds `reply_to: "user"`; its next text names sending a message to restore Parent replies (only for a direct child with `subagent` available), and stopping it. A `ses_` id identifying exactly one descendant is read as that Sub-Agent with a note. Coverage: `test_background_tasks_lists_and_checks_the_whole_tree`, `test_user_input_keeps_the_complete_subagent_tree_controllable`, and `tests/core/tools/test_background_tasks.py`. Direct list results show at most 1,000 Sub-Agent rows. In `code_mode`, Python receives all rows within the bridge limit.

An admitted Auto-Resume Run stays `working`. While it waits to start its initial upload, `list` and `status` include `waiting_for` from the live Run. This wait leaves Queue selection, answer delivery and stop controls unchanged.

Stop (`stop_subagent`) stops any descendant with its whole subtree: queued items removed (including input being steered), active Runs cancelled with reason `parent_agent` and initiator `parent_run:<run_id>`, terminals and background commands closed. A direct child's outcome is silenced because the Tool reports it; a deeper child's cancellation can forward to its own Parent if addressed there. Descendants of the stopped target are silenced. The result is success with `status: "stopped"` or `"idle"` when nothing needed stopping. Sessions and history remain; the result names continuing with `send` while the caller can call `subagent`, or names the intermediate Parent for a deeper child. User input changes none of this.

## Stop and Stop all

Run cancellation reaches the current Run and the shell commands still inside its calls (`CommandManager.cancel_run`, `tools/shell.md`). Background commands, Terminals and Sub-Agents remain active. Later deliveries can wake the Session. Chat owns `/stop` (`core/chat/commands.py`), the server owns `chat.cancel` and `chat.stop_all` (`server/rpc/chat_methods.py`). `stop_tree` returns a count of stopped work. For operator Stop all the reason is `user` and the initiator `user_stop_all`.

It stops the root Run while retaining the root Queue and leaving that Run's answer unsilenced. For every Sub-Agent below it, it clears the Queue and cancels and silences the Run. It closes Terminals and background commands throughout the tree (`commands.close_scope` without delivery, `test_a_tree_stop_stops_its_background_commands_without_delivery`). Terminal cleanup closes the captured address set in one batch, so an admitted launch without a published Terminal row is drained and a Terminal attached within the same tree is counted only once. Queue withdrawal, Run cancellation and resource cleanup settle before propagating caller cancellation; a resource failure is reported only after the other resources and Runs were given their cleanup (`test_stop_all_drains_terminals_of_the_complete_tree`). Both tree stops take the admission lock while signalling (`subagents/delegation.md` -> Cancellation admission).

Cancellation during a cleanup step also propagates after the remaining steps, even when a resource already failed. The first resource error is chained to the cancellation.

Tree stopping also silences descendant Runs that already ended but have not submitted their answers. Final answer submission shares the admission lock with Queue withdrawal and cancellation signals. A failed withdrawal leaves continuing Runs free to deliver their answers. Cleanup retires each silenced Run's pending answer so restart recovery cannot deliver it. The live link must match the Run's generation (`subagents/forwarding.md`), supplying it only when the Run's generation is unknown. Failure to discard one answer does not skip the others.

Held completion wakes in every stopped Session are suppressed synchronously with the cancellation signals. This includes pending follow-up admission. Cleanup settles outside the tree lock and the results remain as non-waking notes (`automation/completion-delivery.md` -> Pending wakes). The stopped count includes newly silenced terminal forwarding and suppressed completion wakes. Only Runs with a live forwarding watcher retain a silence signal.

The retained root Queue resumes after resource cleanup and, for user commands and RPC, the Goal pause. Work accepted into that Queue during cleanup waits with existing input. Descendant queues are cleared during the stop; new external input to a descendant can start new work afterwards. Coverage: `test_stop_all_defers_the_retained_queue_through_cleanup`.

`stop_tree` accepts explicit `reason` and `initiator` from its application ingress. Extension service `chat.stop_all` uses `extension_cancelled` / `extension_stop_all`, so forwarded outcomes do not claim that a person stopped the work. Service `chat.cancel` likewise records initiator `extension` and refuses the reserved `user` and `parent_agent` reasons; ordinary accessor semantics remain unchanged.

## Operator stop of one Sub-Agent

`subagent.tree`, `chat.work` and `subagent.inspect` identify the child generation (`generation_id`) and the current Run (`run_id`) or selected Queue item (`item_id`). Without an active Run, the selection is the first transient Parent send in Queue order for that exact Sub-Agent id and generation. A Session queued only for other work has no selected item. An idle inspection can report the latest settled Run id for display.

The operator-only `subagent.stop` RPC takes the child address, public `id`, `expected_generation_id`, `scope` and the selected Run or item id. `SubAgentCoordinator.stop_work` verifies the Parent link under an admission preparation reservation and checks the selection while the Queue is paused. A replaced child fails with `run_not_found`. A changed selection stops nothing. The RPC publishes the Queue change on withdrawal, even if subsequent Stop all cleanup fails or is cancelled. Accessors inspect again to learn the outcome.

- `turn` cancels the named Run with user provenance through the Run manager or withdraws only the named send. Other Queue items, commands in the background and descendants remain.
- `tree` also applies the user's Stop all through `CommandDispatcher.stop_all`, including the Goal pause. Without either id this action targets remaining background work only when there is no active Run or selected send. Ordinary `chat.stop_all` retains its entire root Queue.

## Live work entries

`work_snapshot(address, include_entries=False)` is the live control projection served by `chat.work`: `run_active` for the root and `background_work_running` for stoppable commands, Terminal ownership/attachments and descendant Runs/Queues. It reads durable links on the Sessions worker independently of loaded History, includes pending resource launches, and excludes the root Queue that Stop all retains. Tree reads for this projection and stopping are strict: an unavailable descendant cannot be mistaken for an idle or complete subtree.

`chat.work` treats unfinished descendant forwarding and pending completion wakes anywhere in scope as stoppable background work, even after the last Run ended. It requests `include_entries=True` to add a neutral `running` list from the same strict descendant snapshot, independent of loaded conversation History. Each Sub-Agent, command and Terminal entry carries its exact Agent/Project/Session address and identity; Sub-Agents include parent/reply-target/active-Run facts, commands include `still_running`. A command keeps its actual owner's `subagent_id` and names the root's direct child in `direct_subagent_id` (both null for the root's own commands). This uses the same grouping as History's `subagent_background_commands` (`links.direct_subagent_ids`), so a command that outlives its Run still belongs to the correct branch. Existing boolean-only callers keep the cheaper default projection.

## Strict link reads

`links.py` walks descendants breadth first, visiting each Session once to avoid cycles. Control walks cover the complete subtree, regardless of size or reply target. General ancestry is nearest-first and bounded at 64. Admission checks depth up to the configured limit even when higher (`subagents/delegation.md` -> Limits).

`read_link` and `ancestors` accept `strict=True`: a missing Session still ends the chain, but any other metadata-read failure propagates. Links use Sessions' generation-checked metadata projection: a known Parent generation that is no longer live ends the chain, so a replacement at the same address inherits neither children nor their answers. Scratch Areas use strict reads for placement and retention, so unavailable ancestry cannot turn a busy shared area into a deletion candidate (`tools/scratch.md`; `test_runtime_wiring.py`). The default remains tolerant for existing tree readers. Direct child lookups and breadth-first tree walks select each level's children and their link metadata in indexed batches. Strict tree walks propagate per-link decode failures, while tolerant projections skip unreadable links and do not descend through them.

## inspect

`inspect` matches the public Sub-Agent id against the live Parent link of the addressed child generation. A mismatch returns no inspection. A matching Session without work or a settled Run reports `idle`. A Silent answer has a null result and retains its Run status, timing and Usage.

The active Run supplies its current Model and rendered thinking effort, including after fallback. A settled Run supplies the latest recorded response settings (`sessions/history-api.md`). Inspection omits Connection and Account pins and never substitutes Agent defaults. The reply target comes from the live link or, for a settled Run, its recorded summary when available.

`inspect` returns the WebUI projection of one Sub-Agent Session (active Run, queued, or its latest persisted Run result) plus `running`, what it still runs besides its own Run, from `running_entries`: `{kind, id, label}` with kind `subagent` (working; label its title), `command` or `terminal` (label its name or command line); `server/rpc/_chat_reads.py` builds the RPC response.

## Tree projections and events

Live Run and Queue projections exclude work admitted for a different child generation, even if the Session address was reused after reading the tree. Admissions without a generation precondition remain visible.

`_tree.py` implements the control operations behind the coordinator. Tool consumers import `SubAgentTree` for annotations only and receive it through Runtime. The Tool layer handles aliases for list, status and stop (`tools/subagent.md`).

- `subagents(caller)` returns frozen `SubAgentState` rows for all descendants, breadth first. A direct child's `parent_id` is null. Each row tracks the Session, last Tool, activity file, independent reply target and latest settled conversational Run's status and reason. `answer_pending` means a direct child is working or queued and currently targets Parent replies. An earlier answer may still be owed after a redirect (`subagents/forwarding.md` -> Session activity). `running_work(subagent)` lists commands, terminals and working children as `kind id (label)`.
- `inspect_tree` supplies `subagent.tree` for the Session information panel. It walks the same links and uses the same stop selection as `subagents`, without looking up activity files or reading individual answers. A working row includes the active Run's start and latest Tool. An idle row shows the last settled Run's identity, outcome and timing from one batched read for the tree (`sessions/history-api.md` -> Chat History snapshot). This covers all Run kinds as in `inspect`. Only an active Run populates `run_id` for Stop. Queued work carries no timing or outcome from a previous Run.
- `ToolContext.emit` publishes `subagent_session_started` on `run` and `send` with `id`, bare `agent_id`, `session_id`, `project_id` when set, `status` `running`/`queued`, `delivery: "automatic"`, `activity_file`, and `run_id` for a new child. `subagent_status_changed` carries status `cancelled` only when `stop_subagent` stopped work.
