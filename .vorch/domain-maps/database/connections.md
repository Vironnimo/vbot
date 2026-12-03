# Connections

The kernel's connection policy (`core/database/database.py`, `_runtime.py`, `_connections.py`): the open sequence, the reader pool, transaction retry, closure, transaction control under Python's `sqlite3`, the journal mode and `backup()`. The owner-facing rules (`run_async`, transaction ownership, tracked connections) are in `../database.md`.

## Open sequence

`open_database(spec)` checks application id, generation, `kernel_meta` and the ledger read-only before the journal policy may touch the file, then reconciles, runs `after_open` and probes every declared table and view. A spec's `connection_setup(connection)` runs on the writer and every pooled reader before anything else and must not write; the vector index loads sqlite-vec there.

Migration and `after_open` callback failures, including ordinary Python exceptions, become `DatabaseFormatError` with the original cause; classified SQLite failures and explicit kernel errors keep their classification. Canonical data remains intact, while disposable projections rebuild through their existing open policy (`test_database_evolution.py`, `test_database_profiles.py`).

## Connections

`read_async` and `run_async` share eight workers per database (`vbot-db-<name>_N`). `write_async` uses a dedicated serial worker (`vbot-db-<name>-writer_0`), so eight WAL readers can hold their snapshots while a write commits. Owners whose synchronous mutation wraps the transaction with commit hooks or retries use `run_writer_async`. Its calls to `write` share the remaining contention budget. Both writer entry points use one FIFO across Event Loops. A queued write that times out or is cancelled leaves the queue without submitting its transaction. An admitted operation settles before cancellation returns. A closed database raises `DatabaseUnavailableError`.

Runtime SQLite connections have no native busy wait. The kernel retries busy transactions with jitter for up to `patience_s` (20 seconds by default). Async writer admission, the local transaction lock and SQLite contention share this budget. Readers are query-only, open only after the writer has checked identity and reconciled, and form a LIFO pool of 8 permits (60s open retry for operational setup failures, no backoff for transient contention); page caches are 64 MiB for the writer and 16 MiB per reader. Reader admission is independent of the writer transaction lock in both journal modes: a read can start during a reserved write and keeps the committed snapshot established by its first query until its transaction ends. Exhausted reader permits and reader-open failure/backoff use the writer only if its lock is immediately available; otherwise the read fails as unavailable. Synchronous reads never wait for SQLite contention; `read_async` retries the complete callback on the worker within its patience budget. Cold reader setup runs outside the admission lock so it does not block pooled readers.

An open retry delay leaves pooled readers available. While a read uses the writer as a fallback, SQLite's query-only mode applies until that transaction ends. If rollback or restoration of query-only mode fails, the next use of the writer must complete the pending cleanup before running a new transaction. Errors after commit, including publication callbacks, never replay the write.

`is_closed()` observes the monotonic closed flag without taking the transaction lock, so async admission and cached disposable handles never block the Event Loop behind a writer. `close()` stops reader admission, waits for connection opening/disposal to finish, closes idle readers, and keeps writer closure serialized with the current transaction. It does not wait for read callbacks or close their leased connections: concurrent close and execute can crash CPython's SQLite binding. A reader reaching its transaction boundary after shutdown starts fails as unavailable and closes its own connection, which stays tracked until then. Reader closure and permit release have one owner even when shutdown overlaps a reader's cleanup.

The test seam `SYNCHRONOUS_OVERRIDE` (`core/database/database.py`) replaces both profiles' `synchronous` levels (canonical `FULL`, disposable `NORMAL`) wherever the kernel opens a database (`development/testing.md` -> Filesystem isolation). A new database is built in a temporary file with `synchronous=OFF`, then fsynced once and published under its name by an atomic rename, so building it syncs only once.

## Transaction control

Every kernel connection opens with `isolation_level=None` under Python's legacy transaction control (`sqlite3.LEGACY_TRANSACTION_CONTROL`, the `autocommit` default through Python 3.14), and the kernel issues its own `BEGIN IMMEDIATE`/`BEGIN`: a statement outside an explicit transaction commits on its own, and `commit()` does nothing unless an explicit `BEGIN` is open. `write` and `read` own their transactions; `after_open(writer)` runs after the reconcile outside any transaction, so a hook step of several statements opens its own `BEGIN IMMEDIATE` and rolls back on failure (`core/sessions/_store_fts.py`, `core/recall/passage_index._prepare_fts`), never relying on `commit()`. `autocommit=True` is the forward spelling and behaves alike, except that `commit()` no longer ends an explicit `BEGIN`; under `autocommit=False` `isolation_level` has no effect and every explicit `BEGIN` fails, so a Python version change checks the `autocommit` default (`development.md` -> Python version).

## Journal policy

Journal policy is per SQLite build (`required_journal_mode()`): WAL unless the build carries the WAL-reset bug, in which case rollback-journal (DELETE) mode is used and an existing WAL file is never live-downgraded. The policy logs one INFO line per process (SQLite version, reason), not one per database; each existing WAL database kept on such a build logs a WARNING once per process. Packaged Windows runtimes pin a fixed WAL-safe SQLite, and the Linux package build refuses a runtime whose SQLite is not WAL-safe (`cli/application.md`); development interpreters must match them, which `scripts/push.py` and the performance scripts check (`development.md` -> Interpreter and SQLite).

## Gotchas

- The connection registry reserves the resolved database filename before SQLite opens it. Open failure releases the reservation. A live connection stays registered until close succeeds. SQLite opens and closes outside the registry lock, so an unavailable file leaves unrelated databases accessible. A read interrupted by shutdown reports `DatabaseUnavailableError` at its transaction boundary; its callback can finish its statements before the leased connection closes.
- Both journal modes use independent read connections; `backup()` never holds the writer transaction lock. A rollback-journal copy necessarily delays commits, whose contention budget still applies, while other readers proceed. Decode large results after the read transaction ends.
- `backup(dest, *, cancelled) -> bool` uses one `VACUUM INTO` read transaction (cancellable via a progress handler), never a stepped `Connection.backup`, which restarts on every concurrent commit. Publication claims a fresh destination atomically and refuses existing database files or sidecars. The caller syncs the copy when it needs durability.

Tests: `tests/core/database/test_database_runtime.py`, `test_database_profiles.py`.
