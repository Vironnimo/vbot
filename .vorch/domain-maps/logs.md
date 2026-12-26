# Logs

The read-only log viewer supplies server log files to the WebUI Logs tab and CLI. `logging.md` owns writing, formatting and retention.

## Overview

`core/utils/log_viewer.py` owns the async watcher and subscribers. Its blocking backend `core/utils/_log_reader.py` discovers files, parses entries, reads bounded pages and tails, and verifies cursors. The viewer never edits or deletes files. Retention changes reach open views through catalog events.

Server startup builds one `app.state.log_viewer` with directories anchored at construction. RPC reads and every log socket share it. Creating an instance per request or connection would lose watcher sharing. The catalog includes `<data_dir>/logs/` and, only for the matching packaged server, installation logs under the `application/` namespace.

## Interfaces

- `log.list` returns the catalog and its default selection. `log.read` returns one page in file order. The newest page supplies an opaque read cursor. For older pages, pass the returned `next_before` byte offset and the cursor to reject a changed source. A null offset marks the file start.
- `/ws/logs` streams one file and catalog changes over a dedicated socket outside the shared event bus. Subscribe with the newest read cursor to close the gap between reading and connecting. Without a cursor the stream starts at the current file end.
- A client applies an `append` by dropping entries at or after `from_offset` before appending the replacement tail. The last entry can grow as more bytes or traceback lines arrive. A `reset` replaces the view with the newest page, including when a replacement or a burst makes incremental replay unsafe. Recovery of older entries then uses paging. Heartbeats leave the projection untouched.
- `webui/src/components/LogsView.svelte` owns selection and stream reconnect through `webui/src/lib/api.js`. `webui/src/lib/logsView.js` manages the bounded window and local filtering, search and sort over one file's loaded entries. CLI paging for `vbot log list|read` lives in `cli/log_management.py` (`cli/system-commands.md`).

## Conventions

- Accept only configured namespaces and UTF-8-representable basenames for both discovery and direct reads. Reject traversal, absolute paths, Windows alternate streams, linked files and linked log directories. Cursors bind the namespace-qualified name so equal basenames cannot alias across sources.
- Parse `timestamp [LEVEL] name - message`. A non-header line continues the preceding entry or starts an `unknown` entry if none exists. Preserve source text for copying separately from parsed fields. The first line's byte offset is a unique, increasing row key within one file generation.
- Suppress the same routine WebSocket lifecycle entries as the writer, including matching rows in existing files (`logging/pipeline.md` -> uvicorn). Hidden entries still count toward tail positions and never toward page size.

## Constraints & Gotchas

- Page reads always advance. Each page, reset or append covers at most 500 visible entries and 4 MiB of source bytes. A reader can receive fewer than 500 visible entries and still have older pages.
- Read cursors are stateless, reusable across subscribers and valid across server restarts. A stale cursor can trigger stream reset even though backward paging with it would fail.
- One ref-counted watcher per file serves all subscribers. An overflowing subscriber receives a reset in place of its backlog. A watcher that dies ends its streams so clients read again and reconnect.
- Keep watcher state and event fan-out on the Event Loop. Run listings, stats, file reads, parsing and cursor digests on the dedicated `log-viewer` pool, including frequent per-tick metadata checks.

## References

- Changing log sources, catalog ordering, parsing, entry fields, page limits or backward paging through `log.read` -> `logs/page-reads.md`
- Changing the `/ws/logs` protocol, watchfiles polling, tail advance, subscriber queues, watcher lifecycle or read cursors -> `logs/live-stream.md`
- Changing the WebUI Logs tab's rendering, selection, filtering, bounded window, paging, mounting or reconnect -> `logs/webui-tab.md`
