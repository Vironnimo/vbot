# Compaction

`core/compaction/` transforms a Session's effective Context without rewriting or deleting its canonical history.

## Overview

Runtime supplies one registry-backed `CompactionService` to `ChatLoop`. This Provider-neutral Engine evaluates Triggers, runs a Strategy and validates its Projection. `run_coordination.py` owns Policy decisions, manual and automatic Compaction lifecycle and the decision to commit.

Chat supplies `core/chat/compaction_host.py::ChatCompactionHost`, the implementation of `CompactionRunHost`. It materializes and counts requests, manages Adapters, refreshes prompt inputs through `core/prompts/pinned_context.py`, commits through Sessions and rebuilds stale request state. The coordinator uses public Chat operations and the host contract. It must not reconstruct Chat state or import private Chat symbols.

## Data Model & Checkpoint contract

- A Strategy receives the effective canonical Context and the corresponding prepared Provider request. It returns one `CompactionPlan` without doing Model I/O. The Engine permits zero or one logical Model request, with bounded recovery inside that request and no follow-up.
- A successful attempt appends one `compaction_checkpoint`. Its required Projection begins with the matching summary note. The latest Projection and later messages supply effective Context. Use Chat's projection helpers, which also restore a complete unconsumed Tool batch if omitted. Never summarize a hidden prefix again (`chat/request-building.md` -> Pipeline and ownership).
- Every committed checkpoint starts a new prompt epoch and ends Skill activations. The projected request supplies the new Tool, dynamic block and thinking effort pins. Both strategies keep Tool Calls together with their Results (`compaction/strategies-and-checkpoints.md`).
- Usage belongs to each Adapter invocation even if no checkpoint commits. A successful Model-backed checkpoint also carries the Model and Usage for display (`compaction/strategies-and-checkpoints.md` -> Usage).

## Strategies

`summary_tail` asks the Summary Model to summarize the prefix before a chronological Tail of whole steps and retains the Tail natively. `continuation` appends a checkpoint request to the active Model's prepared request with its Tool definitions intact for cache reuse. See `compaction/strategies-and-checkpoints.md` for sizing, overflow recovery and summary acceptance.

## Policy Resolution

`compaction.py::effective_compaction_policy` resolves the Session override, then the effective Agent override (including Project member overrides), then global Settings. A temporary Agent uses its admitted immutable configuration at the Agent level. Absence means inheritance, so a global change needs no Session rewrite. Changing a Policy triggers no work by itself.

All consumers, including Run coordination and server projections, use this normalized, complete Policy. The Agent level stays fixed within a Run. Session and global changes apply on revision changes (`compaction/run-coordination.md` -> Evaluation). Settings, Agents, Projects and Sessions share validation, with nullable overrides. The server exposes both the stored override and the effective Policy to the WebUI.

## Cross-Domain Contracts

- Automatic Compaction evaluates immediately before each needed Agent Model request, after input delivery, notes, request hooks and media preparation. A final answer alone triggers none. A user request from the context card runs inside that same active Run, including at a safe boundary after an answer (`compaction/run-coordination.md` -> Context-card requests).
- Manual `/compact` starts a dedicated active Session Run and refuses concurrent work. Accessors can subscribe immediately. Both paths use the shared started/completed/aborted lifecycle (`compaction/run-coordination.md` -> Run events).
- Keep the admitted Agent, Model route, Tool access, Working Project identity and cwd fixed across refresh. Apply the Session's current Agent Secret visibility to every Model attempt through Chat's `model_facing_request` (`secrets/agent-secrets.md` -> Masking).
- Soft compaction is a Chat host operation at the Run's first request boundary when no token Compaction runs. It can start a new epoch without a checkpoint. Never apply its cleanup rules to a checkpoint's projected request (GLOSSARY -> Soft compaction, `compaction/soft-compaction.md`).

## Invariants & Gotchas

- Plan and call Models outside the Session write lock. Commit through `ChatSession.commit_compaction` only while the snapshot cursor is current. Automatic attempts can carry concurrent plain notes into the checkpoint. A stale result writes neither a checkpoint nor epoch changes (`compaction/run-coordination.md` -> Commit and staleness).
- Prepare the projected request before commit so the after-count describes the request actually used. Store the checkpoint and its epoch atomically. Failed refresh preparation and unstable permissions require different handling (`compaction/run-coordination.md` -> Prompt refresh).
- A failed, stale or insufficient attempt retains Skill deduplication and environment grants. Never defer the next automatic evaluation because an attempt or projection failed. An oversized Context may still need Compaction at the next Model step.

## Agent-facing text

This domain owns the Compaction instructions (`resources/prompts/compaction.md`, `compaction-continuation.md`, `compaction-continuation-manual.md`) and the checkpoint texts `COMPACTION_REFERENCE_PREFIX`, `COMPACTION_CONTINUATION_REFERENCE_PREFIX` and `SKILL_COMPACTION_GUIDANCE` (`core/compaction/compaction.py`), the overflow notices (`core/compaction/_overflow.py`) and `COMPACTION_USER_QUOTE_PREFIX` (defined in `core/chat/messages.py`, which parses it back out of history; re-exported by `compaction.py`). Before you change, add or delete a sentence of them, read `compaction/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add. The checkpoint guidance sentence `COMPACTION_CHECKPOINT_GUIDANCE` is Chat's (`chat/agent-facing-text.md`).

## References

Read these only when your task matches - not by default.

- Changing a Strategy, Tail selection, checkpoint content, the User quote, summary acceptance, the Compaction Model call or Compaction Usage -> `compaction/strategies-and-checkpoints.md`
- Changing Triggers, Policy parameters, automatic timing, Policy reuse within a Run, the reclaim floor, manual Compaction Runs, the context card, commit staleness, failures, limits, logging, prompt refresh or pin fallback or the Compaction Run events -> `compaction/run-coordination.md`
- Changing soft compaction: when it runs, the prompt cache retention lookup, its rules or the rule interface -> `compaction/soft-compaction.md`
- Choosing how Compaction informs the Model (checkpoint content, notes, System Reminders) or applying the kernel-to-Model trust rules -> `model-communication.md`
