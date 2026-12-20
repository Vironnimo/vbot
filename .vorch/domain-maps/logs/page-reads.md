# Logs: page reads

How `core/utils/_log_reader.py` reads one bounded page of a log file. Read before changing page size, the read cap or backward paging.

## Bounded page reads

A page read walks backwards from its end in a range that starts at 64 KiB and doubles until it holds a page, reaches the file start, or reaches `LOG_READ_MAX_BYTES` (4 MiB); a page cut by that cap sets `next_before` to its oldest parsed entry, and a capped range without any entry start becomes one `unknown` entry so paging always advances. `LOG_PAGE_ENTRIES = 500` keeps a page at a few hundred KiB of JSON and milliseconds of parsing while covering several screens, and it bounds what any reset or append carries.

When an oversized entry crosses the byte cap, a UTF-8 character straddling the cut stays entirely on the older page. The newer fragment starts at the next character boundary and carries `fragment: true`. The CLI reports a fragmented read even if the filters excluded the fragment, because its header and level can be on an older page.

A read with `before` and the newest page's `cursor` checks the original file identity and bounded byte window (`live-stream.md` -> Read cursor) on the same open file as the page read. Appends preserve earlier pages. A mismatch or an offset beyond the original end returns `invalid_request`. A bare byte position still addresses the current file.
