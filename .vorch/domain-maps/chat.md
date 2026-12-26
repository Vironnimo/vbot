# Chat

`core/chat/` owns canonical messages, Provider request shaping, Commands and the Agentic Loop that advances one admitted Run through Model and Tool steps.

## Overview

Chat loads a Session snapshot, resolves the Agent, Model and Tools, builds the request, persists canonical results and emits Provider-neutral Run events.

- The Runs domain owns admission, cancellation state, event sequencing and the Queue. It enforces one active Run per Session and FIFO for ordinary waiting work. Chat starts or enqueues through `ChatRunManager` only (`runs.md`).
- The Sessions domain owns durable history, including Tool Results and Run footers reconstructed from their SQLite entities (`sessions.md`). Compaction owns policy, checkpoint construction and coordination (`compaction.md`).
- Providers own wire translation, OAuth refresh and HTTP error handling. Chat uses declared Adapter policies and normalized responses, never raw wire payloads or SSE events (`providers.md`).

## Data Model

- `ChatMessage` is the canonical conversation and read projection. Constructors and JSON round-trips enforce role-specific payloads. Provider-visible conversation roles are `system`, `user`, `assistant` and `tool`. Only a User message can persist a list of Content Blocks. History annotations and presentation fields have separate visibility rules (`chat/request-building.md` -> Canonical roles and request visibility).
- An Assistant `ToolCall` can carry a persisted rejection. A malformed or Provider-rejected attempt gets a correlated failure Result even for a registered Tool. It must not invoke hooks or the handler.
- `MessageSender` attributes a User message to a human or peer Session. `ReplySurface` identifies the submitting Accessor or configured Channel. Only a delivered Steer changes an active Run's reply context. Runtime Channel delivery targets and thread identifiers reach Tool dispatch but stay out of persisted reminders and Model context.

## Interfaces and source ownership

- `messages.py` owns records and history projection. Import records through that module without loading the Agentic Loop. Compaction and Automation use public `core.chat` history operations.
- `wire_shaping.py` projects canonical history and ingests normalized responses. It owns the final Model-facing projection, including host-specific Tool names (`tools/registry-dispatch.md` -> Model Tool names). Use `note_request_messages` and `system_reminder_request_message` for deliberate note and reminder projection. `core.chat.EffortState` tracks prompt-epoch effort.
- `chat.py::ChatLoop` accepts Run input. Accessor input retains its SSH authority through Session and Queue storage. `commands.py::CommandDispatcher` owns Built-in and Extension Commands end to end. RPC and Channels supply addressing and `ReplySurface` and project outcomes generically (`chat/commands.md`).
- `model_resolution.py::resolve_model_target` resolves Model bindings for Chat and Session titles. Unpinned Models use the first usable Connection allowed by the Model, subject to Account availability (GLOSSARY -> Connection, Account). Fallback selection is Run-local (`chat/run-execution.md` -> Model and Connection resolution).
- `streaming.py` accumulates deltas and owns stream recovery decisions. `stream_model_response` also serves streaming Model requests outside Chat. Chat owns ordinary Model retries, partial continuation and fallback through `recovery.py` and the request runner.
- `tool_dispatch.py` coordinates authorization, Extension hooks, Tool lifecycle events, Skill activation and Result staging. Registry and Result envelope contracts live in `tools.md`, Extension semantics in `extensions.md`.
- `content_blocks.py`, `file_mentions.py` and `block_resolver.py` own Content Blocks, verified `@` snapshots and last-mile media resolution. `output_files.py` resolves live `file:` links and saved `attach:` copies. Chat renders text attachments with the `read` Tool's shared renderer. Blob storage, type detection and image conversion belong to `attachments.md`.
- `usage.py` aggregates whole-Session Usage from Provider-normalized measurements. The WebUI consumes the server projection. `events.py` projects visible messages, Tool events and errors without opaque Provider data.

## Invariants and conventions

- Build each request from one active-lineage Session snapshot. Assemble the System Prompt per request, never as a history entry. Prompt inputs, the Provider Tool list, dynamic blocks and thinking effort use prompt-epoch pins for prefix stability. Mid-epoch changes have explicit announcement or update rules. A committed checkpoint or soft compaction starts a new epoch (`chat/request-building.md`, GLOSSARY -> Prompt epoch).
- No caller can inject a Run-local Tool grant. Chat derives Tool access from Session state where applicable (GLOSSARY -> Session Grant). A static Run restriction or live denial applies at dispatch, before Extension Tool hooks and handlers, without changing the System Prompt or Provider Tool definitions (`chat/run-execution.md` -> Agentic progression and events).
- Each Assistant Tool-call batch in a Provider request must have one ordered Result per Call occurrence before any non-Tool message, even for unknown Tools, invalid arguments, crashes and invalid results. Parallel execution cannot change persistence or replay order. A forceful Run cancellation can leave missing Results. Repair them only in the request, from durable Session evidence (`chat/request-building.md` -> Tool-cycle invariant and repair).
- A successful Tool may request turn completion through `ToolContext.request_turn_end`. Ordinary Chat stops after all sibling Results persist, without another Model request. Failed Results cannot request completion. Extension-owned Runs retain their owner's reconciliation decision.
- `reasoning_meta` is opaque. Replay it only as the Adapter policy and exact scope permit. `reasoning_scope` stays internal and neither field enters public Run output (`chat/request-building.md` -> Reasoning replay).
- Notes stay out of public history except for their separate display records. Chat renders eligible notes before wire translation. Adapters never receive `role: "note"` (`model-communication.md`).
- Session ownership (`run.project_id`) and Working Project (`run.working_project_id`) are distinct. The latter supplies local or SSH cwd, instructions, Skills and shared Memory. Identity Sessions retain their Workspace, personal Memory, permissions and Sub-Agent addressing. Never infer foreign Project Context from Tool paths. Explicit loading and its effect on Skill activation belong to `tools/project.md`.
- Persist visible output, Assistant and Tool messages and Run annotations at stable boundaries. Streaming deltas are transient. Interruption recovery uses canonical history and the Session Stream draft (`chat/run-execution.md` -> Interruption).
- Secret capture precedes admission. Mask input, Tool Results, displays and Model requests without rewriting history (`secrets/agent-secrets.md`).

## Constraints & Gotchas

- Finalize Reasoning and content once in `streaming.py` for Chat, Compaction and Session titles. Never parse the finalized content a second time (`chat/run-execution.md` -> Reasoning/content normalization).
- Persist the public `model` binding (`<provider>/<model-id>` with any explicit pin) that actually answered, including any fallback, so Statistics attributes Usage and cost correctly. Adapters receive only their Provider-specific Model id.
- Allow future JSON fields and `error_kind` values. Keep Provider-specific metadata opaque.
- Request messages, Tool Call arguments and display snapshots may be shared. Treat them as read-only and copy before changing any nested value. Only Chat mutates its own live request state (`chat/request-building.md` -> Pipeline and ownership).
- Close every acquired Adapter that exposes `aclose`, including unused fallback candidates.

## Agent-facing text

This domain owns the image omission notices, the context-command note, the Compaction checkpoint guidance, the steering reminder and interruption texts of Run execution, the reply-surface reminders and the Command texts; permission texts: `permissions/agent-facing-text.md`. Before you change, add or delete a sentence of them, read `chat/agent-facing-text.md`: it records why each sentence exists or names the supplement that does. Update its row for every sentence you change and add one for every sentence you add.

## References

Read when the task matches.

- Choosing how a producer informs the Model (notes, System Reminders, announcements, prompt blocks, Tool Results) or applying the kernel-to-Model trust rules -> `model-communication.md`
- Session peer coordination and reply forwarding (`session_peers.py`, `_peer_replies.py`) -> `tools/peer_session.md`
- the shared semantic conversation projection, complete-Run paging or timeline snapshots/patches -> `chat/timeline.md`
- Exact completed-Run lookup for voice announcements (`chat.run_result`) -> `model_tasks/live-operator.md`
- canonical message fields, shared request objects, request history, notes and their display records, Working Project Context, Skill activation, prompt-epoch pins, changes and announcements (Skills, Tools, dynamic blocks and thinking effort), Reasoning replay, Assistant output-file references, Content Blocks, file mentions, attachment routing, image limits or Tool-cycle repair -> `chat/request-building.md`
- Run admission or execution, SSH authority, Permission Boundary or Permission Ceiling (see GLOSSARY), Queue steering, streaming recovery, cancellation, interruption, Stream drafts, Tool dispatch or programmatic calls, Run events, Reasoning/content normalization, temporary or owned Runs, Live Agent input refusal, cancelled Tool result facts, Model/Connection resolution, sampling, Fast mode, fallback or Compaction boundaries -> `chat/run-execution.md`
- `start_external_run` or `ExternalRun` (a Live call's conversation) -> `chat/external-run.md`
- the commands a new Session starts with, or their note -> `chat/context-commands.md`
- token normalization, estimation, persistence, whole-Session aggregation, Usage events, output speed, or the server-owned token projection -> `chat/usage.md`
- Built-in or Extension Command recognition, scheduling, effects, neutral outcomes, surface availability, or projection -> `chat/commands.md`
- External history reads, imports and continuation -> `external-history.md`
