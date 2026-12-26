# Session lineage, edits and deletion

Task-gated detail for `sessions.md`: how forks share history, how a history edit supersedes, and how deletion materializes copies. Current view and own audit are defined in `.vorch/GLOSSARY.md`. Lineage, fork point, superseded entry and materialized copy are defined in `sessions.md` -> Terms. Source: `core/sessions/_store_lineage.py`, `_store_mutations.py` (fork, move, delete and detachment), `_store_operations.py` (edit), `_store_copies.py` (`copy_entries`). Tests: `tests/core/sessions/test_lineage_model.py` (random appends, forks, edits and deletes against a reference model: every live Session's current view and own audit, the narrow reads (status facts, User count, newest prefixed Note, and the own spend that excludes a fork's inherited prefix), and search coverage of exactly the entries some view shows, each reported once), `test_lineage_storage.py`, `test_store_query_plans.py` (records the statements of every Session read over a fork and fails on a plan that scans a canonical table or builds an `AUTOMATIC` index).

## Views

- Readers of the current view: `load_active`, Provider history, Recall context, Search, counts, Notes, the Skill cache and the Chat History snapshot.
- `view_ranges(connection, session_key)` returns the current view as sorted disjoint `ViewRange(source_key, from_seq, upto_seq, as_of_seq)` covering `[0, MAX_SEQ)`: each `session_lineage` row reads its ancestor, and every other seq reads the Session's own entries with `as_of_seq = MAX_SEQ`.
- One predicate decides visibility for every range: `session_key = source AND from_seq <= seq < upto_seq AND (superseded_at_seq IS NULL OR superseded_at_seq >= as_of_seq)`. Own ranges admit only non-superseded entries; an inherited range also admits ancestor entries superseded at or after the ancestor's `next_seq` at fork time. `_store_lineage.admits` is its one SQL fragment: `range_predicate` (bound parameters), `VIEW_MATCH` (a `VALUES` CTE), `segment_admits` (a `session_lineage` row: search candidates and attribution, FTS membership) and `copy_entries` all build on it, and `own_current` is its own-range case (`superseded_at_seq IS NULL`). Do not restate the predicate in SQL.
- `ordered_rows` reads a view in seq order with one `(session_key, seq)` index range scan per range and stops at `limit`; `view_query` builds one set-wise statement that joins a `VALUES` CTE of the ranges to `entries` (`VIEW_MATCH`); `clip` restricts ranges to a seq window. `entry_id_at` returns the id stored at one seq of the range holding it, superseded or not (cursor anchors, a fork's `last_entry_id`).
- Own audit (`_store_history._own_audit`): own entries with `seq >= fork_point_seq` (0 without a fork), superseded ones included. Own spend (`session_usage`) sums the same range's Assistant usage.
- Shared entries reference the ancestor's Runs. A fork can neither append to nor settle those Runs, nor admit an id represented by any visible inherited entry. Run-step and Tool-detail reads follow those entries even when the fork includes only a prefix of the Run, for example after an edit at a Steer. A side conversation freezes in-progress entries as described under Fork.

## Fork

An ordinary fork (`_store_mutations.fork`) creates a new generation under a fresh id in one write transaction and shares inherited entries. `target_project_id=None` places the fork outside any Project.

An ordinary fork refuses from the admission of a History Edit Run in the source generation until that Run settles. The fork transaction checks the stored Run's edit flag, so it sees either a settled history or the temporary refusal. An edit linked to a Run through the Session storage API sets the same flag in its edit transaction. A side conversation can still freeze the currently committed view.

- Fork point: `MIN(start_seq)` of the source's running non-inherited Runs, else the source's `next_seq`. An ordinary fork stops before any running Run.
- `create_fork_lineage` clips the source's view to `[0, fork point)`: the source's own ranges become segments on the source with `as_of_seq` = the source's current `next_seq`; the source's own segments are copied with their `as_of_seq`. The result is flat, so a fork of a fork references the storing Session directly and no read follows lineage recursively.
- The new row: fresh id and generation, `next_seq` and `fork_point_seq` = fork point, `last_entry_id` = the id at `fork point - 1`, `created_at` and `last_activity_at` copied from the source, `forked_at` = now, `fork_parent_key` = the source's key.
- Same-scope forks carry the full-access attachment delivery scope independently of the ancestor's lifetime. A root defaults to its generation id. Moving into another Project or Agent starts a fresh scope. The upgrade adopts extant same-scope fork links; a detached legacy fork starts with its own generation. Restricted Runs use only their own generation folder (`../attachments.md`).
- A fork drops its source's delegated SSH Computer grant along with the Parent link. A move into a different Working Project clears an unlinked Session's previous SSH grant. A linked Sub-Agent with a pinned SSH grant cannot move to a different Working Project.
- A fork drops the requesting Session's folder-read exceptions from `agent_overrides`. Its other permission overrides carry over.
- Metadata: the source's facade minus `SESSION_FORK_ALWAYS_STRIP_META_KEYS` (`source_channel_id`, `platform`, `platform_conv_id`, `last_reply_target`, `is_subagent_session`, `subagent_parent`, `subagent_reply_target`, `subagent_taken_over_at`, `reflection_counters`, `scratch_announced`, `run_kinds`, `goal`, `plan`) and `fork_source`; a given title replaces the source's, an empty one clears it, and title-changed callbacks fire after commit; a given Run kind is recorded.
- Prompt state follows `carry_prompt_state`, the scope rule `move` applies too: within one scope (same Project and Agent) pins, seen Skills and the effective affinity id carry over; into another scope the Agent-bound pins (`AGENT_BOUND_PROMPT_PIN_SLOTS`: `pinned_skill_catalog`, `pinned_soul_context`, `pinned_memory_files`, `pinned_tool_definitions`, `pinned_dynamic_blocks`, `pinned_thinking_effort`, `pinned_agent_body`) and seen Skills stay behind and a new affinity id starts, so the destination Agent renders its own Skill catalog, SOUL, memory, Tool definitions, dynamic block texts, thinking effort and Agent body; the Project-qualified Working Project Context pin carries over and re-renders on its own qualifier (`tests/core/sessions/test_sessions_lifecycle.py`). Pins share their content-addressed blobs.
- Working Project: fork and move carry it. Into an Identity scope the Session keeps working where it worked (a Project Session's address Project becomes its stored Working Project), into a Project scope it works in that Project (`sessions/ownership.md` -> Working Project).
- An owner-managed source is rejected unless the manager passes `allow_owner_managed_source` (a named target Agent in another scope). Temporary bindings, receipts and execution owners never carry over.

A side conversation is a persistent fork in the source's Agent and Project scope.
It uses the same Agent, configured Tools and working directory. Files changed
there by either conversation are shared. Its history snapshot ends at the
source's current `next_seq`, including the entries already committed by a running Run. The settled prefix uses lineage as above.
The Store freezes the committed tail locally because an open Tool Call or
Run can still change in the source. Stream drafts and subsequent source
output stay with the source. Each Session's later input starts its own Runs.

A bare `/btw` looks up the most recently created live side conversation of
the same source generation and scope. An empty lookup leaves the Store
unchanged. Sending a new side question creates the branch at that moment.
Its transaction reserves the input id for the source and child generations.
Recovery after an interruption between the fork and ordinary Accessor admission
uses that exact child. Moving or deleting the child cannot redirect a retry to
a replacement at its former address. Purging the source drops its fork reservations.

The creation transaction appends the note distinguishing the two conversations
once, before the first question. Compaction handles it like any other conversation note (`chat/commands.md` -> Agent-facing text).

`move` retargets one live generation by updating the one row's address. Lineage references `session_key`, so its history, forks, relations, descendants and ancestors stay attached. It rejects owner-managed Sessions and an occupied destination and applies the same prompt-state scope rule. `ChatSessionManager.add_moved_callback` reports the source and destination on the Event Loop after commit for both ordinary moves and Agent Takeover. Archive and restore: Delete below.

Sub-Agent children store their Parent's public address, so `move` retargets their links in the same transaction, including archived children, matching all three source address parts and the recorded Parent generation and preserving the creating Run/Tool-call facts. Legacy links without generation provenance keep address-based matching; a known different generation never follows a replacement Session. This keeps tree discovery, `message_parent` and completion forwarding attached after an Agent Takeover and a child's later restore (`test_sessions_lifecycle.py`).

## History edit

`apply_edit(target_message_id, messages, *, seen_skills, subagent_reply_target)` replaces history from one current, editable User entry on, in one transaction, and returns the complete own audit and current view after the edit as a `SessionReadBatch`. It rejects a target that is not a current User entry with plain text and no named sender after the latest Agent takeover (`Only a current User message with plain text, sent after the latest Agent takeover, can be edited`) and a replacement without a User Message.

`_store_operations.apply_edit` (one transaction, 60s transcript budget):
1. Validate: the replacement contains a User Message and only appendable roles; the target is the newest current User entry whose id is `target_message_id` (the same position Chat previews; public Message ids need not be unique), and `_store_timeline._editable` holds (plain text, no named sender, after the latest current Agent takeover). A `run_id` must name a running non-inherited Run of this Session.
2. Supersede own non-superseded entries at or after the target at `marker_seq` (the current `next_seq`), then `truncate` the lineage at the target. Segments starting at or after it are deleted and longer ones shortened. `fork_point_seq` stays in place. The canonical triggers record entries whose search membership could change.
3. Insert the superseded `history_edit` marker at `marker_seq` and advance `next_seq` and `cursor_floor_seq` to `marker_seq + 1`, so every earlier cursor stops continuing.
4. Append the replacement Messages and record `seen_skills` if given. The prompt-cache affinity id stays.
5. If an edit replaces a title source, clear the automatic title and its initialization flag without firing the title callback. Editing the opening also clears the follow-up flag, so the replacement is classified anew (`sessions/titles.md`).
6. Return the complete own audit and current view. `ChatSession.apply_edit` then drops its Skill activation cache.

## Delete

`delete` removes one live generation and everything it owns after giving every descendant materialized copies of what it inherited (`delete_session`); its idle live review forks go first, newest first; it rejects owner-managed Sessions.

`delete_session(connection, session_key)` is the only way a `sessions` row is removed (`delete`; `delete_temporary_group` and an archive purge's `purge_next_session`, which both delete the newest `session_key` first, so a fork inside the group or entry goes before its source and never receives copies only to be deleted); `session_lineage.ancestor_key` is `ON DELETE RESTRICT`, so a plain row delete fails while any descendant inherits from the Session. `_detach_session` (`_store_mutations.py`) runs first:
1. For each descendant segment that names this Session (`session_lineage_by_ancestor`), including archived descendants, give the descendant its own copies of the entries that segment admits. Copies keep seq and id and receive new keys. Delete the segment and advance the descendant's history and state revisions. Copied Runs are inherited and contribute no activity. Their copied summaries set the end entry, and running Runs and unfinished calls end interrupted.
2. Delete the Session's own lineage rows. Canonical triggers record changed search keys for copies and superseded entries whose last admitting segment disappears.

Then the `sessions` row is deleted (entries, Runs, side rows, prompt pins, seen Skills, Stream drafts and owned relations cascade; direct forks' `fork_parent_key` becomes NULL, so their `fork_source` disappears), and prompt blobs no other Session pins are deleted. Materialization raises each descendant's history revision and cursor revision floor: older cursors require a full read because stored ownership changed, even though seqs, ids and the audit fork point stay the same.

Archive and restore are generation-aware: archiving changes only the row state and keeps the generation's entries readable by its descendants; a new live generation may reuse an archived address; a restore makes exactly the generations of its archive entry live again, optionally under a new Project, Agent or (for an entry of one Session, whose review forks keep their ids) Session id, and is refused as a whole while a live generation holds one of the resulting addresses (`ArchiveAddressTakenError`). A restore under a different Session id within the same Project and Agent preserves the effective prompt-cache affinity id, including when it was derived from the old address.

Review forks (`sessions.md` -> Terms -> Review fork): a direct fork in its source's own Project and Agent whose creating write records a reflection Run kind (`reflection`, `memory_reflection`, `skill_reflection`) is a review fork. After its review it stays live and Recall-hidden and follows its source's lifecycle (user decision, recorded 2026-10-10), so it never receives copies of its source: `delete` deletes the idle live ones first, newest first, archiving a Session takes them into its entry, whose restore brings them back and whose purge deletes them before it. User forks, also of a review fork, forks into another Agent or Project whatever their Run kind, and a review fork with a running Run stay live and receive copies (`test_review_forks_join_their_session_entry_and_go_before_it_on_purge`). `session_review_forks` captures the source generation once; moving the source keeps the review relation and the review's original Agent/Project and learning attribution (`_store_values._review_fork_of`). A review fork of a review fork follows the same source. The additive review-lineage migration adopts currently same-scope classified forks; already moved legacy forks without provenance are not guessed. Live review forks of a Session archived before the lifecycle rule stay live and receive copies when its entry is purged.

Materialization copies every live `entries` column, including additive columns unknown to this version, while replacing only the entry key, owning Session, Run reference and supersession state. Side-row and Run copies, including Run change paths, likewise preserve additive columns; deleting an ancestor must not erase newer fields from the descendant's history.

Materialization copies one Run per distinct source Run key across a descendant's ranges. If an older writer admitted distinct Runs under the same id, a deletion that would combine them refuses before committing, including when another ancestor was already materialized. The live fork keeps both histories and can continue under fresh Run ids.

A fork that keeps a Tool declaration but cuts off its Result gets only the declaration, marked interrupted. Result fields and payloads stay with the Result. If a legacy history instead includes a Result without its declaration, detachment refuses before deleting the source because the copy would be unreadable.

A copied Run stores its Chat History automation label from the exact source Run's Schedule or started Task input receipt, or carries forward the label of a copy. The fields are display-only. Notification state, Accessor receipts and Session input authority remain with the original records. Previously materialized Runs without that evidence retain unknown labels.
