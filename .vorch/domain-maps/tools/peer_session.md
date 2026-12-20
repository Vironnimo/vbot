# Session Messaging

The `peer_session` Tool lets a Session find, read and message other independent
Sessions of any Agent, across all Projects and the Workspace, and returns the
recipient's final answer to the sender. It is peer communication, not Sub-Agent
creation or ownership: Sub-Agent and Cron-only Sessions are neither listed nor
reachable.

## Ownership

`core/tools/peer_session.py` owns the flat Tool contract, argument repair, send
admission and call display. `core/chat/session_peers.py` owns discovery, bounded
reads and event-driven waiting over canonical Sessions, Run and Activity APIs.
Chat's `submit_session_message` owns durable delivery through accepted input;
`core/chat/_peer_replies.py` `PeerReplyForwarding` owns returning answers. There is
no second scheduler or mailbox database. `called_tool_name` (`core/tools/model_names.py`)
still resolves `message_session` and `peer_sessions` to `peer_session`.

## Contracts

- Scope is global (user decision 2026-12-08). Any Session with the Tool reaches
  every ordinary Session; the optional `project` filter narrows `list` to Sessions
  whose Working Project matches. Excluded as targets: the caller itself, Sub-Agent
  Sessions, Cron-only Automation Sessions (mixed user/scheduled conversations stay
  reachable via the canonical `SessionListFilters(include_cron=False)` visibility
  predicate in both `list` and single-Session `summary(..., filters=...)`),
  Sessions hidden from Recall (including Reflection), Ephemeral Sessions, temporary bindings and built-in
  Live/Librarian Sessions. A personal follow-up leaves Sub-Agents excluded by flag,
  Parent link or Recall classification. Ordering: active Sessions first, then idle ones by
  recency; 15 per page.
- No permission boundary (user decision 2026-12-08: "if an agent has the tool, it
  should be able to use it"). Permission Rules, inherited ceilings, Sub-Agents and
  Automations neither restrict reading nor sending; the recipient acts with its own
  rights. Session Recall keeps its own read limits (`session_search.md`).
- References encode the canonical owner address, Session generation and history
  continuity id as opaque `session:` values. They identify a target and grant no
  authority; reused Session ids cannot redirect a send. The caller's live, unarchived
  generation must match the Run's Session generation for all four actions.
- `list` returns peers, their activity, `last_active_at` (ISO 8601 UTC), `last_run_status`
  when a Run has finished, Working Project and recent progress. `read` returns the latest
  human task and a bounded conversation page without Tool output or Reasoning. Pagination
  and wait cursors are opaque values copied from results. Fields belonging only to other
  actions are ignored. Nonblank project filters are literal ids, including `TBD`
  and `N-A`. Placeholder cursor, limit, timeout and `agent`/`agent_id`
  values take their omission defaults; non-placeholder `agent`/`agent_id` refuses with
  targeted guidance instead of falling through to an unrelated near-name suggestion.
  `limit > 20` caps at 20 and `timeout > 60` or whole-thousand millisecond values (>= 1000)
  interpret/cap at 60 s with a result `note`.
- `send` returns after durable acceptance, not after the recipient reads or acts.
  Its baseline cursor is captured before admission so a fast reply is not lost. A
  replay of the same Tool invocation uses the same accepted-input receipt; identity
  includes the Run's iteration and call position because Providers can reuse call
  ids. Conflicting payloads fail instead of changing an accepted message.
- Delivery is Steering, never the Queue (user decision 2026-12-08): a message reaches
  a running Run at its next Model boundary without aborting a Tool, or starts a
  `RunKind.SESSION_MESSAGE` Run in an idle Session. It is visible and carries a
  Session sender, rendered as quoted peer content for the Model.
- Reply forwarding: when a Run that took in a peer message ends, its final answer
  goes to every sending Session as a completion delivery
  (`TriggerService.submit_completion`), which wakes an idle sender. The answer also
  keeps its ordinary destination, so a steered busy Run answers its own requester
  and sends the sender a copy. A forwarded answer is a completion, not a peer
  message, so it never starts another forwarding round. A silent answer forwards
  nothing; a cancelled, interrupted or failed turn forwards its outcome and the
  latest non-silent Assistant text, if any. An unavailable title uses the same
  fallback as an untitled Session. Reading the answer still requires the original
  Session generation. Hooks: `ChatLoopDependencies.peer_message_committed` at Run start
  (`_run_execution.py`) and at the steering append (`_queued_input.py`).
- Forwarding is process-local: a Run that ends after a restart forwards nothing;
  the sender can still `read` the answer. Accepted peer input itself survives
  restart through the receipt recovery of ordinary accepted input
  (`chat/run-execution.md`, `sessions/runs.md`).
- `wait` observes changes after its baseline, not an already-seen completion. It
  also returns for input to its caller so a Tool wait cannot hold up that input.
  It waits for at most 60 seconds.
- Messages are advisory coordination. They do not reserve files, branches or a
  merge operation; repository mutual exclusion belongs to the operation's owner.

## Discovery and observation

`list` places the current Activity/Run set before idle Sessions, then pages the
canonical Session list (all Projects, or one Project's grouping with the filter)
with a bounded scan. Its progress omits incoming peer messages and labels the
source role so a human task is not mistaken for Assistant progress. `read` carries
the latest human task independently of its page and preserves peer-message attribution.
The Model sees up to 300 characters of progress and 2,000 per task or message.
Python in `code_mode` receives the complete progress, task and message texts on the
selected page, including replies from `wait`. The same page counts, filters and
cursors apply. Oversized pages fail at the Python response limit. These reads use Sessions'
generation-checked conversation projection (`sessions/history-api.md`) without
taking another Session's write lease: reciprocal Tools must still finish while Chat
holds each caller's own write lease.

`next_cursor` continues list pagination or reads older conversation; `cursor`
records the target's current follow baseline for `wait`. Wait subscribes to Run,
Activity and accepted queued-input events, then rechecks canonical facts. It
follows the persisted User message and post-append Model-step events. Tool
progress alone and incoming peer messages are not replies. Wait returns at most
20 new messages and advances its cursor only over returned messages when more
remain; an already-delivered completion is not repeated. Cancellation and return
remove all observers. An accepted message queued to the caller releases its wait
before that message must be appended by Chat, preventing two peers from holding
each other's input behind simultaneous waits.

## Agent-facing text

The framing of an incoming message (`core/chat/wire_shaping.py`) is recorded in `chat/agent-facing-text.md`.

| Text | Reason |
|---|---|
| `Find, read and message other independent Sessions, yours or other Agents', such as one working on a related task;` | Names the reach (any Agent, global) and the typical use, so Agents pick it to coordinate rather than for recall or delegation. "independent" separates it from Sub-Agents (user requirement 2026-12-08). |
| `Sub-Agents and scheduled jobs are not among them.` | Without it Agents try to steer their own Sub-Agents instead of `subagent`/`message_parent` or look for Cron Sessions here (user requirements 2026-12-08). |
| `A message is visible to the user and wakes an idle recipient,` | Sending has visible and execution effects the caller weighs before choosing it. |
| `and the recipient's final answer comes back to you.` | Prevents polling with `wait` or `read` and asking the recipient to "reply with peer_session"; the recipient needs no Tool to answer. |
| `Coordinate with other independent Sessions: list, read or message them.` (summary) | Lets an on-demand Agent tell it apart from `session_search` (history), `subagent` (delegation) and general Session listing while making `list` and `read` discoverable alongside messaging. |
| `read shows the task and recent conversation.` | Explains the bounded coordination view rather than promising a full transcript. |
| `send reaches a busy recipient at its next step.` | Avoids treating send as cancellation of the recipient's work or as waiting in a Queue behind it. |
| `wait returns on new conversation, completion, or input waiting for your Session.` | Explains what wakes a blocked caller and permits progress without polling. |
| `Session reference from list or a received message.` | Uses the returned, generation-bound target; forwarded answers and incoming messages carry one. |
| `For list, a project from list results to show only Sessions working in it. Omit for all Sessions.` | Without "from list results" Agents guess Project names from directories; the omit rule keeps the default global. |
| `For list or read, up to 20. Omit for 15 Sessions or 8 messages.` | Names both defaults and the cap so Agents do not request oversized pages. |
| `For list or read, omit for the first page or pass next_cursor for another.` and the wait cursor instructions | A read result supplies both kinds of cursor. Name each by its key so an Agent retrieves older messages or waits for new work as intended. |
| `For wait, in seconds (up to 60). Use 0 to check immediately. Omit for 60 seconds.` | Distinguishes a one-time status check from waiting and names the unit and maximum. |
| `limit <n> was capped at 20; pass next_cursor for more.` / `timeout <n> was read as milliseconds ...` / `timeout <n> was capped at 60 seconds.` | Reports which argument was adjusted. The wait result gives the action appropriate to the outcome, including when input for the caller ends the wait. |
| `list does not filter by Agent. Call list without <key> ...` / `<key> is not a Session reference. Use list to find the Agent's Session and pass its id.` | Prevents shared unknown-field validation from suggesting `id` for `agent_id` on `list` (where `id` is ignored) or failing silently without `Nothing was sent.` on `send`. |
| `Required for send.` and the missing content/id instructions | Send needs both a generation-bound id and message text. Refusals name the absent input and confirm that no message was sent. |
| `Messages marked truncated show only their beginning.` / `If you need the missing passage, ask for it with send.` | Pagination retrieves older messages, not the cut part of one message; the recipient can resend the passage. |
| `Message accepted for delivery.` | Acceptance proves durable receipt, not that the recipient consumed or complied with the message. |
| `The recipient's final answer arrives as a message; continue other work, or use wait with this id and cursor.` | Gives the next step without polling or serializing otherwise independent work. |
| `Delivery was not confirmed.` and the read-before-resend instruction | A failure after submission cannot safely assert no effect or invite blind duplicate delivery. |
| `This is your Session. Use its existing conversation; use list to find another Session.` | Prevents treating peer communication as a second input route into the caller. |
| `This Session is not reachable with peer_session (Sub-Agent, scheduled-job and internal Sessions are excluded). Use list to find an available Session.` | Names the real exclusion when a recipient tries to address a live Sub-Agent or Cron Session (for example from an incoming message's sender id) instead of falsely claiming it disappeared. |
| `This Session is no longer reachable. Use list to find an available Session.` | Handles archived or replaced target generations without inviting a bare-id retry. |
| `id "<value>" is not a peer_session reference. Use list to get the Session's id, or pass the id from a received message.` (`invalid_session_reference`) | In the eval of 2026-10-30, 3 of 4 runs passed a Session id from `session_search` to `read`; "no longer reachable" made one run read `sessions.db` directly. The text names the wrong kind of id, stays consistent with received messages and gives `list` as the next call. |
| `This Session was archived or replaced, so peer_session cannot run from it.` | Names the real caller state without misusing "current" (active tab) or telling the Agent to switch Sessions itself. |
| `Your Session cannot send with peer_session because it is internal or hidden from Session discovery.` | Explains why a live caller cannot send when listing other targets would not help. |
| `This cursor does not match this operation or Session.` and the action-specific next step | Distinguishes the pagination key (`next_cursor`) from the wait baseline (`cursor`) even after a Model copied the wrong one. |
| History-changed refusal and the instruction to read again | An edit invalidates the previous follow position; a fresh read establishes a meaningful baseline. |
| Empty-page result, `Pass next_cursor to continue.` when present, and `Omit project to list all reachable Sessions and see their project values.` when filtered by `project` | Describes only this page and gives a one-step recovery when an Agent guessed a Project name instead of taking it from `list`. |
| `Input is waiting for your Session. If you need that input before continuing, end this turn.` | Gives the Agent a way to receive queued input and avoids repeated wait calls blocking it. |
| `More new messages are available. Use wait with this cursor to continue.` | Keeps bounded response pages complete without replaying or skipping messages. |
| `No new message or completion arrived before the wait ended.` | Describes a timeout without repeating old output or claiming the target finished. |
| Forwarded answer: `### Answer from Session "<title>" (Agent <agent>)` with `id <ref>` (`_peer_replies.py`) | Identifies the answering Session and gives the reference for a follow-up `send`. |
| `### Session "<title>" (Agent <agent>) ended its turn without a final answer` / `Its turn <outcome>.` / `Its latest text:` | Tells the sender the turn ended unanswered and why, so it neither waits forever nor takes partial text for a final answer. |

## Verification

Tool-call interpretation and send behavior: `tests/core/tools/test_peer_session.py`.
Discovery scope, exclusions and the project filter: `tests/core/chat/test_session_peers.py`
(production Tool dispatch). Canonical reads and wait behavior:
`tests/core/sessions/test_conversation_page.py`. Peer admission, Steering,
provenance, recovery and reply forwarding (busy and idle recipient):
`tests/core/chat/test_chat_loop_accessor_inputs.py`. WebUI tests cover attribution
on ordinary and steered conversation rows.
