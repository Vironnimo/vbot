# WebUI Logs Tab

Supplementary to `logs.md`. Covers the WebUI Logs tab's bounded entry window, paging and mounting (`webui/src/lib/logsView.js`) and the reconnect of its log stream (`webui/src/components/LogsView.svelte`). Its look is `webui/design.md`.

## Bounded window

The WebUI keeps a bounded window. `logsView.js` holds at most `LOGS_WINDOW_MAX_ENTRIES = 5000` entries in a `LogEntryWindow` class instance, which Svelte does not deep-proxy; every change bumps `viewState.revision`, which the view's deriveds read. Appends update the entries, the filtered `visible` list and level counts in place; only filter changes refilter. The view mounts visible entries from `renderFrom` on: the newest `LOGS_RENDER_STEP = 250` at first, plus live arrivals; "Load older entries" mounts 250 more loaded rows before it reads the page before `nextBefore`. Live appends past 5000 + 250 drop the oldest entries back to 5000 and move `nextBefore`; loading older stops at 5000. Older-page results for a replaced, trimmed or switched window are dropped. A change of file discards the old window and its pagination cursor before reading the selected file.

The level selector keeps showing an active filter when live updates remove its last matching entry from the window.

An empty page of suppressed entries keeps its paging offset so the first older matches still mount one render step at a time. When live arrivals fill the window, any pending older-page load and its Retry action expire together.

## Reconnect

A WebUI log-stream reconnect reloads the catalog before re-reading and re-subscribing, preserving a still-valid selection and discovering files created while disconnected. A catalog or file-read failure during that recovery keeps the view in `reconnecting` and schedules the next bounded-backoff attempt; a manual Retry advances that recovery immediately and keeps the backoff active if the catalog or file is still unavailable. Selection change, teardown or a successful replacement stream ends that retry chain.

A socket silent for 60 seconds reconnects through the same recovery. Heartbeats reset the deadline without changing entries. Selecting another file supersedes any pending reconnect catalog read.

An empty catalog has no file socket. The tab rechecks it with bounded backoff until a file appears, including after retention removes the last file. Retrying a failed file read refreshes the catalog so a removed file falls back to its current default.
