# Logs: page reads

`core/utils/_log_reader.py` owns blocking discovery and parsing. `server/rpc/operations_methods.py` exposes the shared `LogViewer` through `log.list` and `log.read`.

## Discovery and selection

`server/_log_sources.py` discovers the running installation off the Event Loop. It includes `<install root>/logs/` as `application/` only if the installation owns a server and its recorded server data directory resolves to this Runtime's. Source checkouts and unrelated instances expose no installation logs. Update phases and packaged CLI logs appear under that prefix. Directory checks, reads and parsing use the two-worker `log-viewer` pool once the viewer is built.

`log.list` returns `{files, default_file}`. Across all namespaces, basenames beginning with `YYYY-MM-DD` sort newest first, with server logs first on ties. Other files, including crash logs and their previous generation, follow in name order. The default is the first file or null for an empty list.

## Pages and entries

`log.read {file, before?, cursor?}` returns `{file, entries, next_before, cursor?}` in file order. A read without `before` returns the newest page and a cursor. For older pages, `before` is the exclusive end of the page in bytes and must be positive. Only these reads accept a cursor, and their results omit it. Invalid names, invalid offsets including those past EOF, and invalid cursors return `invalid_request`. An absent file returns a domain error.

Each entry's `offset` points to its first byte. The header supplies `timestamp`, `logger_name`, `message` and the lower-cased `level` (e.g. `warn`). Orphan lines start an entry with level `unknown` and empty timestamp and logger name. Subsequent lines such as traceback frames form `continuation`. Copy from `raw`, which retains the source lines joined with LF, including the original header. Invalid UTF-8 decodes with replacement.

## Bounded page reads

A page read walks backwards from its end in a range that starts at 64 KiB and doubles until it holds a page, reaches the file start, or reaches `LOG_READ_MAX_BYTES` (4 MiB); a page cut by that cap sets `next_before` to its oldest parsed entry, and a capped range without any entry start becomes one `unknown` entry so paging always advances. `LOG_PAGE_ENTRIES` counts only visible entries. The byte cap applies to the source range. Serialized JSON can be larger because `raw` repeats the text in the parsed fields.

When an oversized entry crosses the byte cap, a UTF-8 character straddling the cut stays entirely on the older page. The newer fragment starts at the next character boundary. Every part carries `fragment: true`, including the header on an older page. At an exact page boundary a complete header after a newline starts its own entry. An older read checks the next line at that boundary, bounded by the original read and the byte cap, to distinguish a header from a continuation. Hidden entries keep their own boundaries. The CLI reports a fragmented read even if the filters excluded the fragment, because its header and level can be on an older page.

A read with `before` and the newest page's `cursor` checks the original file identity and bounded byte window (`logs/live-stream.md` -> Read cursor) on the same open file as the page read. Appends preserve earlier pages. A mismatch or an offset beyond the original end returns `invalid_request`. A bare byte position still addresses the current file.
