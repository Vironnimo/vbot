# Recomputing Session activity

Use `core/activity/activity.py` for the decision shared by Accessors and Session Goals. The published state and a fresh wake query intentionally observe different points in time (`activity.md` -> Interfaces).

## Source notifications

Run installation, finish, Queue membership, command changes, held results and forwarding changes mark the affected Session dirty. One worker per Session recomputes until no change is outstanding. A change arriving during an awaited read invalidates the computation. A published change, forwarding completion or reply-target change also rechecks the Parent, even if a child stays working through a recipient switch.

- `ChatRunManager` notifies finish after Session release and attempted Queue drain. A successor may already be running, or input may still be waiting in a paused or deferred Queue (`runs/lifecycle.md` -> Terminal settlement).
- `CommandManager.pending_wakes` counts armed deliveries through the handoff to `TriggerService`. A command change can invalidate both the previous and the current owner (`tools/shell.md` -> CommandManager contract).
- `TriggerService.pending_completion_wakes` counts held waking notices that are neither read nor marked `suppress_run`. `add_completion_changed_callback` reports changes (`automation/completion-delivery.md` -> Pending wakes).
- `SubAgentCoordinator` reports forwarding and recipient changes. Its link and answer read contracts are in `subagents/forwarding.md` -> Session activity.

## Publication and idle confirmation

Cache a followed Session's Parent until the Session is idle with nothing left to forward. Re-read candidate links on each wake check. A child answering the Parent counts while published non-idle, active, queued or still forwarding. For a child redirected to the user, check whether it still owes a previously committed Parent answer. A known child's change during a link or answer read invalidates the entire publication check, even during idle confirmation and even without a visible state change.

When a new Run identifies a different Session generation at the same address, retire the old settle period and cached Parent. For admission without a generation precondition use Sessions' in-memory live generations at start, since terminal persistence already needs the span start. The replacement starts a fresh work span even immediately after the earlier Run. A move preserves the generation and its span.

A Run ending before the first worker pass can still publish `working` for the settle period. At `IDLE_SETTLE_SECONDS`, if any other active entry's Parent is still unknown, check the durable subtree before confirming idle. A slow first Parent lookup can outlast the settle period. Schedule a recheck for work found only through that subtree, since an idle intermediate child may never publish a change. A storage failure defers confirmation.

## Fresh reads

`pending_wakes` follows indexed direct children recursively, guarding against revisiting Sessions. It checks actual work and forwarding independent of the published settle period. Track the inspected Sessions and retry a snapshot invalidated by a change to any of them. Unrelated activity cannot force a retry.

Read sibling links together where possible. If a batch fails, read individually to apply the caller's failure policy. In a fresh query, switch to individual reads for later siblings after an awaited answer lookup or subtree walk. A later sibling could have redirected during that suspension without an activity event.

Publication treats unreadable links or answers as pending, logging WARNING once and INFO on recovery. Temporary storage failures schedule capped exponential backoff for the affected Session even without a new source event. Other Sessions and new events continue independently. Fresh reads propagate the error.

## Moves and tests

`ChatSessionManager` reports committed moves. Cancel workers tied to the source, transfer the span and preserve the original idle instant so only the remaining settle time runs at the destination. Invalidate links naming either address. A first Parent lookup or a fresh read may discover a moved address too late for the revision check. Repeat that read when a move touched the discovered address during lookup.

`tests/core/activity/test_session_activity.py` drives a real Run manager with fake sources and controlled `clock`, `monotonic` and `sleep`. For source-side handoffs see `test_command_manager_delivery.py` (armed command completion), `test_automation_completion.py` (held or suppressed notices), `test_runs_lifecycle.py` (successor before finish notification) and `test_answer_delivery.py` (forwarding across a recipient change).
