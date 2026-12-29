# WebUI Logs Tab

Supplementary to `logs.md`. Covers the WebUI Logs tab's bounded entry window, paging and mounting (`webui/src/lib/logsView.js`) and the reconnect of its log stream (`webui/src/components/LogsView.svelte`). Its look is `webui/design.md`.

Render log entries as plain text, never HTML. This applies to summaries and expanded details in `webui/src/components/logs/LogsEntry.svelte`.

## Selection and filters

A catalog event preserves the active selection even when a newer file appears. If the selected file vanishes, fall back to the catalog default and restart its read and stream flow. Switching between newest-first and oldest-first is local and must not trigger a read. The level filter uses only parsed `level`. Search includes logger names without a separate logger filter. Keep the opaque read cursor out of user-visible state.

## Bounded window

Older reads include the cursor from the latest newest-page read or stream reset. Appends preserve this cursor. This lets the server reject a page from a replacement file even before the stream announces the replacement.

The counter measures rows, including fragments of oversized entries. A page that starts with a `fragment` also marks the last row of the page immediately before that offset as partial when it arrives. Each fragment has its own Copy action and confirmation. Do not join across page boundaries, which can lose line breaks or omit hidden entries.

Loading older pages stops at `LOGS_WINDOW_MAX_ENTRIES` (5,000 entries). Live appends may grow the window to 5,250. An append beyond that trims the oldest entries back to 5,000 and moves `nextBefore`. Drop older-page results for a replaced, trimmed or switched window. A change of file discards the old window and its pagination cursor before reading the selected file.

Svelte does not deep-proxy the `LogEntryWindow` instance in `logsView.js`. Every change bumps `viewState.revision`, which the view's deriveds read. Appends update entries, the filtered `visible` list and level counts in place. Only filter changes refilter. The view mounts visible entries from `renderFrom` onward, initially the newest `LOGS_RENDER_STEP` (250) plus live arrivals. "Load older entries" reveals 250 more loaded rows before requesting a page before `nextBefore`.

The level selector retains the active filter through appends, reads and stream resets of the same file, even without a match in the window. The first read of a different file clears a level its entries lack. Search covers both the displayed summary with collapsed whitespace and the original message. A full window with no filter matches still shows the limit when older entries exist.

An empty page of suppressed entries keeps its paging offset so the first older matches still mount one render step at a time. Retry repeats the failed page read even if a filter change reveals more loaded rows. When live arrivals fill the window, any pending older-page load and its Retry action expire together.

## Reconnect

A WebUI log-stream reconnect reloads the catalog before re-reading and re-subscribing, preserving a still-valid selection and discovering files created while disconnected. A catalog or file-read failure during that recovery keeps the view in `reconnecting` and schedules the next bounded-backoff attempt; a manual Retry advances that recovery immediately and keeps the backoff active if the catalog or file is still unavailable. Selection change, teardown or a successful replacement stream ends that retry chain.

A socket silent for 60 seconds reconnects through the same recovery. Heartbeats reset the deadline without changing entries. Selecting another file supersedes both catalog and file reads, including their loading indicators and errors. The current load has one Retry action for either failure.

An empty catalog has no file socket. The tab rechecks it with bounded backoff until a file appears, including after retention removes the last file. If retention replaces the selected file directly, a failed read of the replacement starts the same recovery. Retrying a failed file read refreshes the catalog so a removed file falls back to its current default.
