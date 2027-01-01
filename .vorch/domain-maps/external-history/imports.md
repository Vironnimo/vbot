# External Session and Memory imports

## Import identity

For an Identity Agent, `external import-session --workspace` sends an explicit `working_project_id: null`, distinct from `--working-project workspace` (a Project id). Omitting both leaves the Agent default in effect. A Project Agent works in its addressing Project and accepts neither override.

`external.import_session` reads the complete source Session before creating a destination. `core/sessions/store.py` checks for reuse in the same write transaction that creates the Session, its initial metadata and Messages on a miss. It matches the source application and Session id, content digest, source title and source working directory within the same live Agent, addressing Project and Working Project. A changed snapshot creates a separate Session. Neither a fork with inherited import metadata nor a Session still associated with an archived Working Project qualifies (`tests/core/sessions/test_sessions_lifecycle.py`).

The preview, digest (`core/external_history/history.py::import_metadata`) and returned `entry_count` use the original source records, including on reuse. One source record can produce multiple Messages (`tests/server/rpc/test_external_history_methods.py`).

## Mixed records and provenance

`core/external_history/records.py` preserves the order of authored text, thinking, Tool activity and other parts of both User and Assistant records. A Claude Code User follow-up sharing a record with a Tool Result stays User input. Serialized attachments and Tool output stay outside conversation search (`tests/core/external_history/test_history.py`).

Each imported `ChatMessage` carries `external_history` provenance with the source, source Session id, ordinal, role and kind. The first Message for an ordinal retains the complete raw record. Subsequent parts point to its Message id. An imported Assistant Message may lack a vBot Model identity. Sessions persists provenance in the nullable `entry_text.external_history_json` column and preserves it through lineage and copying.

## First continuation

Under the Session write lock, `core/chat/_run_execution.py` checks the current view for the transition Note through `core/chat/imported_history.py`. Chat persists it before the first Model request even when Accessor admission already stored the User input. Later Runs keep the same Note. Forks made before the transition need their own, while later forks inherit it. Compaction can summarize the transition without removing the original records from canonical history (`tests/core/chat/test_chat_loop_requests.py`, `tests/core/sessions/test_sessions_lifecycle.py`).

## Memory previews

Every Memory preview page carries the SHA-256 digest of the complete original bytes, even when the displayed text has normalized line endings. The WebUI sends it as `expected_digest`. The CLI accepts `--expected-digest`. Direct imports can omit it.

The server splits an implicit source selection and the WebUI's edited Markdown draft (RPC-only `entries_text`) into facts at blank lines, bullets and section separators outside CommonMark code fences, including fences nested in lists. An explicit `entries` list already sets the fact boundaries and cannot accompany a draft.

`ExternalHistory.read_memory_document` decodes and hashes the original bytes once per read. `server/rpc/memory_methods.py` checks a supplied digest against that `ExternalMemory` document and passes the same document to Memory for retention. On `external_memory_changed` the WebUI requires a fresh preview and selection. See `memory/accessor-rpcs.md` -> Imported facts for write order and failure behavior.
