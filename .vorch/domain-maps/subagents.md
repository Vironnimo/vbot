# Subagents

`core/subagents/` owns the durable Parent-to-Sub-Agent tree, delegation, answer forwarding and tree control.

## Overview

`SubAgentCoordinator` (`subagents.py`) handles `subagent` and `message_parent` calls after normalization, the Sub-Agent branch of `background_tasks`, Stop all and live tree projections. The Tool layer owns definitions, call syntax and display (`core/tools/subagent.py`, `_subagent_arguments.py` and `background_tasks.py`). Chat owns input persistence and recipient selection. Automation coalesces deliveries and wakes Sessions. Stop commands enter through Chat and server RPC. System Prompt assembly belongs to `prompts.md`.

## Terms

Sub-Agent (including Parent Session) and Agent tree are in `.vorch/GLOSSARY.md`.

### Parent Agent

The Agent of the Parent Session. A Sub-Agent can itself be a Parent.

### Forwarding

Delivery of a Sub-Agent turn's Parent-directed answers or unfinished outcome to the Parent Session (`subagents/forwarding.md`).

### Reply target

The recipient of a Sub-Agent's final answers, either its Parent or the user. Changing it leaves the Parent link and tree controls intact (`subagents/forwarding.md` -> Recipient changes).

## Data Model

- **The durable Parent link is the only tree state.** Create the link, Session and overrides atomically. The link identifies the Parent and creating call. A fork strips the link and reply routing. Use `links.py` through `sessions.run_async` to resolve live links, children, ancestors and public Sub-Agent ids. Removing a Session cuts off its branch from the root. A replacement at the same address must never inherit the old generation's work.
- **The recipient is independent of the link.** A linked Session defaults to `parent`. Chat commits a change with the input under the Session write lock. Sessions stamps the recipient on each entry and terminal Run summary, so later changes cannot redirect earlier output. Keep the field out of Provider requests and public Message payloads (`sessions/history-api.md` -> Sub-Agent reply targets).
- **Live control is process-local.** The coordinator's admission lock serializes limit checks, admission, tree cancellation signals and final answer submission. Forwarding watchers, silenced Run ids and activity file handles are transient. Sessions also records outstanding answer handoffs for recovery.

## Interfaces

- Runtime passes its Agent Secrets service to the coordinator and calls `install` with the Run manager before started-service accessors are usable. This registers forwarding on Run start. Runtime closes forwarding before cancelling Runs and drains activity files after the manager closes (`runtime/lifecycle-steps.md`).
- `spawn` interprets a normalized `run` or `send` against the caller's actual tree. `message_parent` submits an explicit message without ending the turn. `prompt_targets` supplies additional targets for the Tool-owned `tool:subagent` block.
- Chat reports committed recipient changes via `subagent_reply_target_changed`. It checks `subagent_tool_usable` for depth limits and obtains approval ancestry through `subagent_ancestors` and `ancestor_sessions` (`permissions/approvals.md`).
- `SubAgentTree` (`_types.py`) is the coordinator contract used by `background_tasks`, shell and Terminal Tools. Tools own ids, texts and row layout. `work_snapshot` supplies `chat.work` and `inspect` supplies `subagent.inspect`. Reads for live control must propagate unavailable links. An unreadable subtree cannot be treated as idle or complete (`subagents/tree-control.md`).
- `references_identity_agent` guards Identity rename while a followed Run in that Agent's Session is still forwarding. Session activity queries live links and pending answers and observes forwarding changes, including a recipient switch with no Run change (`subagents/forwarding.md` -> Session activity).
- Events and metadata keep bare Agent ids with separate Project anchors. Results for the calling Agent use the qualified address. Pass the whole Parent `SessionAddress` to `TriggerService.submit_completion` and preserve its generation when known.

## Conventions

- **Admission.** A new delegation starts in the background. A `run` naming an existing direct child can instead mean `send`. A send reaches only a direct child and refuses a stale generation. The coordinator enforces Agent placement (`agent/placement.md`) and Project scope. Catalogs and schemas provide guidance. Active limits count working Sub-Agents per caller and app-wide, regardless of reply target.
- **Settings and authority.** Capture Model and thinking effort at start. Self-delegation defaults to the running Parent's actual settings. Later Parent or default changes cannot silently update them. A send can only narrow inherited Computer access and the Permission Ceiling (see GLOSSARY). Only Agent Secrets bound to the child Session or explicitly passed into it are available, including when delegating to the same Agent (user decision 2026-10-21).
- **Execution ownership.** Child Runs and queued sends retain the caller's execution owner. Forwarded sections carry the Run's owner. A copy of a temporary caller runs under its temporary Parent binding without inheriting private Tool access (GLOSSARY -> Session Grant). A closed owner drops deliveries.
- **Parent framing.** The Parent link determines the `core:subagent_role` block and the Session Grant for `message_parent`. Chat checks it at Run setup and Compaction regardless of recipient. Parent input gets distinct System Reminders at turn start and on Steer.
- **Recipient changes.** Parent input selects Parent replies. User input selects user replies. Peer messages and automatic continuations preserve the recipient. An accepted `message_parent` attempts to restore Parent replies. Acceptance still stands if the target write fails.
- **Forwarding.** Collect Parent-directed answers by Run id, in order, into one completion section. A live delivery can wake an idle Parent. After restart, recover outstanding handoffs as non-waking Notes. Activity files are for observation only and failures never affect delivery.
- **Stop.** Stop cancels the current Run and commands still inside its Tool calls. Background commands, Terminals and Sub-Agents remain. Stop all (`stop_tree`) covers the whole subtree, retaining the root Queue. A `background_tasks` subtree stop clears the target Queue too. These controls work regardless of reply target (`subagents/tree-control.md` -> Stop and Stop all).

## Tests

`tests/core/subagents/subagents_test_support.py` exercises registered Tools with real Sessions, `ChatRunManager` and `CommandManager`, but doubles Agent resolution, Chat and completion delivery. Use `test_answer_delivery.py` for real steering and restart handoffs, `test_subagents_admission.py` for generation races, `tests/core/tools/test_background_tasks.py` for tree rows and stop outcomes, and `tests/core/agents/test_temporary.py` for execution ownership.

## Agent-facing text

This domain owns the Sub-Agent role block (`resources/prompts/subagent_role.md`, a Storage-allowlisted prompt fragment, `storage/prompt-files.md`), the System Reminders in `core/chat/_message_records.py` (re-exported by `messages.py`), and in `_constants.py` the delegation Tool start and send results, activity receipts, forwarded sections, the Secret pass-through note, and the target, depth and limit refusals (with the `secrets` refusals in `subagents.py`). Before you change, add or delete a sentence of them, read `subagents/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

- Changing `run` or `send` admission, target resolution, limits, cancellation during admission, Session creation, titles, settings, Agent Secret passing, Computer or Skill ceilings -> `subagents/delegation.md`
- Changing answer selection, recovery, reply targets, Parent framing, `message_parent`, delivery notices, activity files or Session activity queries -> `subagents/forwarding.md`
- Changing tree reads, `background_tasks`, stop controls including `subagent.stop`, `chat.work`, inspection, `subagent.tree` or Sub-Agent events -> `subagents/tree-control.md`
- Changing Tool definitions, call syntax, display or the `tool:subagent` block -> `tools/subagent.md`
- Changing delivery coalescing, persistence or wake behavior -> `automation/completion-delivery.md`
- Changing how the Model receives a Sub-Agent role, System Reminder or Tool result -> `model-communication.md`
- Changing the domain's runtime wording -> `subagents/agent-facing-text.md`
