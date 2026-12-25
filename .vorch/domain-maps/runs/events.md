# Run Events

Run event constants, transient types, sequencing, replay retention, the shared event stream, the in-memory `RunTimeline` and the Silent answer. Event payloads belong to the domains that emit them (`runs.md` -> Events).

## Event constants and transient types

Most stable event constants live in `core.runs` (`run.py`): lifecycle (`run_started`, `run_completed`, `run_failed`, `run_cancelled`, `run_interrupted`; the last four form `TERMINAL_EVENT_TYPES`), stable output (`user_message_persisted`, `reasoning`, `tool_call_started`, `tool_call_result`, `assistant_output`, `error_message_persisted`, `model_fallback_activated`, `goal_event_recorded`, `subagent_message_recorded`, `widget_state_recorded`, `model_step_usage`, `run_change_stats`, `provider_request_status`, `provider_usage_limit_warning`, `compaction_started`, `compaction_aborted`, `compaction_completed`) and transient activity (`assistant_output_delta`, `reasoning_delta`, `tool_call_delta`, `tool_call_output`, `provider_heartbeat`, `stream_attempt_restarted`). The Run emits `run_controls_changed` itself (`runs.md` -> Cross-Domain Contracts). `subagent_session_started` and `subagent_status_changed` are emitted on a Run timeline too, but their constants belong to `core.subagents` because the Sub-Agent domain owns their payloads.

`TRANSIENT_EVENT_TYPES` are the transient activity types above plus the speech Tool's `speech_playback` announcement: high-rate fragments that matter only to a consumer following the Run live, none of them Session history. `provider_request_status`, `model_step_usage` and `run_change_stats` are not transient.

## Sequencing and replay

Every emitted event increments the Run-local `sequence`, including transient deltas. Sequences are monotonic for that Run and are never reused when old events fall out of the retained replay window. `Run.subscribe(after_sequence=...)` replays retained events with larger sequence numbers, then follows live events until a terminal event; late subscribers can only replay the retained window, and lagging live subscribers are evicted instead of building unbounded queues. `Run.last_sequence` is the newest emitted sequence (0 before the first event); read it for a watermark instead of `Run.events`, which copies the window on every access.

**Finished-Run replay retention.** A running Run retains its bounded live window (the newest `DEFAULT_RUN_EVENT_RETENTION_LIMIT`, 4096, events). When the terminal event is published, the window shrinks to the settled ending: the terminal event plus the unbroken run of non-transient events right before it, at most `FINISHED_RUN_REPLAY_LIMIT` (16) in total. Because `provider_request_status`, `model_step_usage` and `run_change_stats` are not transient, a streamed final step still ends with its `assistant_output`, and a short non-streamed Run (<= 16 events) keeps its whole timeline. The ending is a contiguous sequence suffix, so a late subscriber receives it as an ordinary replay head and ends cleanly on the terminal event; a cursor at or beyond the terminal sequence yields nothing. Everything that must see the full timeline subscribes while the Run is running: the server event bridge (via the Run-start callback), Channel relays, sub-agent activity and an SSE stream opened before the end. Durable history is the source for everything else. Each of the up to `DEFAULT_COMPLETED_RUN_RETENTION_LIMIT` (512) retained terminal Runs therefore costs O(1) events; that lookup retention stays because cancel races, `chat.cancel`, SSE reconnects, sub-agent status, automation cancellation checks and Extension owned-Run inspection resolve recently finished Runs by id. Coverage: `test_finished_run_replays_only_its_settled_ending` (`tests/core/runs/test_runs_lifecycle.py`), `test_sse_endpoint_replays_a_finished_run_ending_after_the_requested_sequence` (`tests/server/test_sse.py`).

Settlement copies the ending into a fresh deque to release the live window's spare blocks. Stream callbacks capture only the Run id so the stream cannot keep a pruned Run and its result alive until cyclic garbage collection.

Cancellation suppression (`runs.md` -> Interfaces, `Run.emit`) never removes events already emitted: they stay replayable until the terminal event shrinks the window to the settled ending.

A live subscription also closes without replay when the terminal event is at or below its cursor.

`Run.watch_approvals` exposes live waits independently of event retention; `claim_approval_notice` permits one Channel notice per pending request. Details: `channels/reply-delivery.md`.

## Shared event stream

`core/event_stream.py` owns the shared replay/live handoff, sequence de-duplication, bounded subscriber queues, and lag eviction used by Run timelines, the server event bus and Terminal streams. Its producers publish contiguous sequences. A subscription's first event may start beyond the requested cursor (replay head); after that, a sequence gap - events that left retention while a slow subscriber replayed or caught up - evicts the subscriber exactly like a live-queue overflow, so SSE/WebSocket clients reconnect instead of silently skipping events (`tests/core/test_event_stream.py`). Run remains the owner of event creation, Run-local sequencing, cancellation suppression, and terminal-event semantics; do not move those domain rules into the generic stream.

An oversized event can empty a byte-limited replay window. A subscriber already replaying its previous contents finishes that slice and is evicted before the live wait, even if no further event arrives to reveal the gap.

The Run-event bridge excludes deltas and complete Assistant and Reasoning events from its live queue (`server/events-and-reconnect.md` -> Run bridge). Historical replay and catch-up check all sequence numbers. Once caught up, the queue receives each included event or closes on overflow. Terminal events always pass the filter.

`Run.subscribe_with_heartbeats` adds idle notifications and a transport stop event to the same subscription. It times out only an empty live queue read, so a heartbeat does not close the subscription or advance the replay cursor. Buffered events need no per-event Task.

## RunTimeline

`core/runs/_timeline.py::RunTimeline` folds visible events at emission, before the bounded raw replay window can discard them, and is released on settlement. Ownership, the semantic contract and the timeline protocol: `chat/timeline.md`.

The established Reasoning row folds typed summary deltas directly. A section change requires a semantic patch that includes the updated summary as well as appended content.

## Silent answer

`core/runs/_timeline.py::is_silent_answer` is the one test (trimmed text exactly `[SILENT]`, `SILENT_ANSWER`); the answer stays in Session history for the Model, and every path that presents a Run's answer drops it (user decision 2026-10-27, display option "hidden completely"):

- `RunTimeline.snapshot` (live and History folds) leaves out `assistant_output` rows holding it; a streaming row is held back while its text is still a prefix of the marker and appears once it differs. The Run's Tool rows stay (`tests/core/runs/test_runs_timeline.py`).
- `_decide_completion_activity` (`runs.py`) makes a Run that completed with it never count as activity, before any `completion_activity` decision: no unread mark or notification (`test_completion_activity_decides_the_finished_runs_activity_before_it_is_recorded`).
- Channels send no reply and settle the owed one (`channels/reply-delivery.md`); Sub-Agent forwarding forwards nothing and does not wake the Parent (`subagents/forwarding.md`).
- Agents learn the marker only in follow-up delivery Runs (`automation/completion-delivery.md` -> Agent-facing text) and Cron context notes (`automation/cron.md`, whose `is_silent` accepts more forms for its delivery).
