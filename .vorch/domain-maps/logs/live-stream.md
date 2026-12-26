# Live Log Stream

Supplementary to `logs.md`. Covers how `LogViewer` follows a log file for `/ws/logs`: the directory watcher, tail advance, subscriber queues, watcher lifecycle and failure handling, and how the read cursor closes the gap between `log.read` and the stream.

## Socket contract

`server/app.py` subscribes to the shared viewer for `/ws/logs?file=<name>&cursor=<cursor>`. The file parameter is required. The cursor is optional (Read cursor below).

- `reset` carries `file`, `entries` and `next_before` in the page format (`logs/page-reads.md`). When older pages exist it also carries a new `cursor`.
- `append` carries `file`, `from_offset` and `entries`. Replace the tail starting at the offset, inclusive (`logs.md` -> Interfaces).
- `catalog` carries the selected `file` and the catalog's `files` and `default_file`.
- `server/_streams.py` adds `{type: "heartbeat", timestamp}` after 25 seconds of silence. This is a transport frame outside the viewer's data events.

Invalid names, missing files at attachment and malformed cursors close with `1008`. An ended watcher or a file I/O error during stream start or resync closes with `1011` for reconnect. The read error logs one WARNING without traceback. Poll failures follow the retry behavior below.

## Directory watcher

`watchfiles` - `awatch` watches every existing registered logs *directory* (`recursive=False`) in forced-polling mode (`force_polling=True`, `poll_delay_ms=500`, `debounce=100`), not the single selected file. Half-second timeouts are yielded for reliable watcher teardown. Empty batches compare only selected-file and log-directory metadata before lock acquisition; unchanged metadata stops there, while changed metadata triggers a targeted tail advance or catalog reconciliation. Live append/reset events are derived by advancing the file's tail (below), while a changed sorted filename tuple emits a catalog event even when the selected file did not change - this polling setup is deliberate for reliable Windows behavior and naturally covers daily rollover.

Windows watcher events may duplicate or coalesce changes; derive append/reset events from the file's tail state rather than raw watcher event counts.

Timeouts and batches reporting only other files compare the selected file's identity, size and modification time. A replacement that preserves both stamps still resets the tail, and a busy sibling cannot postpone recovery from a missed change or failed read.

A file removed between directory enumeration and its status read is skipped individually. The catalog still includes its surviving siblings and other sources when one source ceases to be a directory. Replacing a watched log with a directory counts as removal until a regular file returns.

## Tail advance and subscriber queues

- **The live tail re-reads only the open entry and newly appended bytes.** `_LogTail` keeps the file size, modification time, identity (`st_dev`, `st_ino`), and the position, parsed fields and byte digest of its last entry. While that entry's previously read bytes match, an `append` with `from_offset` can replace a partial line or a growing traceback. A changed digest detects truncation and regrowth between watcher ticks and triggers a `reset` with the newest page. A rewrite confined to earlier entries can still look like an append. Appearance, disappearance, shrinkage, a new identity, a changed modification time at the same size, an unread span above `LOG_READ_MAX_BYTES`, or more than one page of new entries also reset the view.
- **Subscriber queues are bounded** (`LOG_SUBSCRIBER_QUEUE_SIZE = 32`, a few seconds of watcher events). A subscriber without room for a tick's events loses its backlog for one `_Resync` marker; it then receives the dropped catalog (if any) and one `reset` read at the watcher's tail of that moment, so later events apply in order. A stream that already ended (below) receives nothing more.

## Watcher lifecycle and failures

- **Watcher lifecycle is per-file and ref-counted.** One watcher task per file, shared by all subscribers; it starts on the first subscriber and stops when the last one leaves. `aclose()` (called on server shutdown with a 1 s timeout) tears down every watcher. A single async lock serializes tail advance, watcher lookup/creation, subscriber registration and watcher retirement. `subscribe` finds or starts the watcher and appends its queue in one lock scope, so the last old subscriber leaving cannot evict the watcher a joining subscriber is about to use (a split would leave that subscriber on a dead watcher with no updates). `_ensure_watcher` therefore requires the caller to hold `_watch_lock`. When the subscribe's start read fails (a share lock or a virus scanner), a watcher it started for nobody else is unregistered and stopped before the error propagates, so no watcher outlives its last subscriber.
- **A watcher that dies must end its streams.** Heartbeats keep an idle `/ws/logs` socket open, so a subscriber left on a dead watcher would look connected and never reconnect. A watch loop that ends before it was stopped (a crash) therefore retires its watcher under `_watch_lock`: it is unregistered (only if still the registered one) and every subscriber queue is shut down at once, discarding its backlog (`asyncio.Queue.shutdown(immediate=True)`), so even a full bounded queue ends, `subscribe` returns and the server closes the socket (`1011`). `aclose()` uses the same retirement before stopping its watcher tasks, so waiting subscribers terminate on intentional shutdown too. `_ensure_watcher` never hands out a watcher whose task is done, and a subscriber leaving a retired watcher never touches its successor for the same file. The crash itself is logged at ERROR by the task's done callback.
- **A poll that cannot read the log is skipped, not fatal.** An `OSError` from a metadata check or tail advance (Windows share locks, virus scanners) skips that poll; the tail is not moved, so the next poll sees the change again. A failure streak logs one WARNING and its recovery one INFO (`LoggedConditions`).

## Read cursor

- A newest-page `read_file` returns `v1.<byte length>.<sha256 hex>`: the file size it read up to and a digest of the file name, file identity (device and inode) and the last `_CURSOR_WINDOW_BYTES` (64 KiB) of those bytes (all of them for a smaller read). Cursor issuance and verification use the bytes actually parsed, so rewriting the file between parsing and hashing cannot sign a different page. The server keeps nothing per read, so concurrent readers of one file (tabs, `vbot log read`) never displace each other, a cursor can be used any number of times, and it survives a server restart.
- `subscribe(cursor)` checks, in the same worker read that advances the watcher's tail, that the file is still at least that long and its window matches; it then rebuilds the reader's tail at the cursor's byte length (a backwards read for the last entry start, bounded like a page read) and emits the missed `append` - from the entry that was still open at the read - or `reset` *before* live events. When the check fails (truncated, rotated, rewritten within the window, or another file's cursor) it emits a `reset` with the newest page instead of failing. Only a malformed cursor raises `ValueError`. `subscribe(cursor=None)` starts at the file's current end.
- A cursor subscription also sends the catalog at attachment, after any entry replay. Joining an existing watcher refreshes its catalog for all subscribers, so a newly created or restored file is included even before its next watch batch.
- Why a window rather than the whole covered prefix: hashing the prefix would make every `log.read` and every cursor subscribe read the whole file, which the bounded-read contract rules out. The window still catches truncation, rotation, replacement and cross-file cursors; it misses only a rewrite confined to bytes before the window, which append-only daily logs never do.
