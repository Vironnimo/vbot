# Disposable databases

The runtime API for disposable owners (`core/database/disposable.py`), today the Statistics index and the Recall Passage index. What the profile means: `../database.md` -> Terms -> Canonical / disposable profile.

- Discards: a mismatch of `kernel_meta.projection_version`, a foreign or newer file, or corruption discards the file with its sidecars and rebuilds it empty. Busy or locked is unavailable, in both profiles, and never grounds a discard or quarantine. A version mismatch is the designed upgrade path and logs INFO after the discard; a foreign/newer file, corruption or a missing projection version logs WARNING.
- `DisposableDatabase(spec)` opens lazily (`get()`, `get_async()` opens off the Event Loop), `discard()` closes the handle and deletes the files so the next `get()` rebuilds empty (refused while another handle in this process has the file open; `discard_async()` runs it off the Event Loop), `close()` ends it.
- The owner keeps both its general workers and its serial writer across rebuilds. `run_async`, `get_async` and `discard_async` use the general workers. Every handle reuses both pools. `close()` shuts them down and subsequent async work raises `DatabaseUnavailableError`.
- `projection_failure(error)` classifies an operation failure as `busy` (contention; retry later), `unavailable` (permission, disk, I/O, closed or still-open handle), `rebuild` (classified corruption, identity/format/schema failures, and any other SQLite failure of the owner's own statements such as a missing table or violated constraint) or `None` (API misuse, non-SQLite exceptions: propagate). Only `rebuild` grounds a discard.
- `discard_for(error)` discards for damage an operation met, at most once per failure (exception types and messages, causes included) per `DisposableDatabase` in this process, including concurrent calls. When the same failure comes back after that rebuild, a rebuild cannot cure it (a defect in the owner's own statements, or damage that persists), so it returns `False` and the owner fails the operation instead of rebuilding on every call. Statistics and Recall use it.

Tests: `tests/core/database/test_database_profiles.py`.
