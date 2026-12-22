# External history

`core/external_history/` reads other coding agents' saved conversations and Memory documents for vBot import and read-only lookup.

## Overview

The source readers interpret Codex, Claude Code, OpenCode, Hermes and OpenClaw formats without launching or resuming those applications. The importer and the bundled `external-history` Skill use the same RPC reads. Source discovery and interpretation belong here; canonical conversation persistence remains in Sessions, Memory mutations and source-document retention in Memory, and provider request construction in Chat. There is no foreign Tool execution adapter.

User decisions (2026-11-12): import the full available conversation for continuation, retain foreign Tool names/arguments/results as historical data, identify imported entries in the Timeline, and add one System Reminder at the first vBot continuation. The Skill is for vBot Agents reading external history independently of import. Memory is imported separately into a selected Agent/User/Project scope.

## Interfaces

- `ExternalHistory` exposes source discovery, Session listing, paged reads/search, complete Session reads, paged Memory reads and complete single-document reads. Paths are on the server. Directory discovery visits known history/Memory roots and direct export files; it does not recursively inspect plugin caches or arbitrary repositories. Custom directories and exports can be selected explicitly.
- `server/rpc/external_history_methods.py` runs readers on a bounded worker pool. It delegates Session creation to the existing admission/resolution path, with initial messages and import metadata in one Session-store transaction. The same source id, content digest, source title and source working directory within the same live owner/Working Project reuses a direct import destination. An inherited import in a fork is ineligible; a changed snapshot creates another Session.
- `memory.import` follows the existing serialized Memory owner boundary. It adds reviewed facts as one revision, deduplicates against existing entries and refuses an over-budget selection without truncation. Before committing facts it saves the original UTF-8 bytes (including a BOM and source line endings) under the owner's `memory-sources/<source>/<content-hash>.md`; failure to save the copy returns a Memory error and leaves the facts unchanged. A later Memory-file write failure can leave the recoverable copy. The original source stays at its location and the copy is outside pinned prompt files.
- The CLI area is `external`; `sources`, `list`, `show` and `memories` are reads, `import-session` and `import-memory` are explicit mutations. Settings -> Memory -> Import external history lets the user choose a Chat Agent or Project Agent as the destination. Importing a Session opens it in Chat without starting a Run.
- Every Memory preview page carries the SHA-256 digest of its original bytes. WebUI imports send that digest as `expected_digest`; the CLI accepts the same value with `--expected-digest`. Import compares the digest against the bytes it will retain before storing a source or adding facts. On `external_memory_changed` the WebUI requires refreshing and choosing a preview again. A direct import can omit the digest.

## Data model and context boundary

An imported entry becomes a canonical `user` or `assistant` ChatMessage with `external_history` provenance (source, source Session id, ordinal, original role/kind and raw record). Foreign tool activity and system/developer messages are labeled ordinary historical text, with no native ToolCall, executable call id, Tool grant, System role, Usage or reasoning replay payload. An imported Assistant entry can have no vBot Model identity. Import separates Assistant-authored text, thinking, Tool activity and other source records in their original order. Only authored text is eligible for conversation search. The first entry keeps the entire raw record; the other parts point back to its Message id and retain the source ordinal. The export preview, import digest and returned entry count use the original source records, including when reopening an existing import. The nullable `entry_text.external_history_json` column persists the original record and survives normal lineage/copy operations.

Mixed User rows follow the same split as Assistant rows. A User follow-up sharing a Claude Code row with a Tool Result stays User input. Serialized attachments and foreign Tool output remain available as history and stay out of conversation search. The split preserves the original preview row and import digest.

Chat strips provenance from provider requests; only the readable history projection enters Context. The Timeline emits `external_history` items and omits the raw payload from that display projection. The UI marks their source and collapses historical activity. Attachments are retained as source references or serialized content blocks; referenced files and processes are not copied or resumed.

`core/chat/imported_history.py` determines whether the imported lineage already contains the transition note. RunExecution persists it under the Session write lock before the first Model request, including when Accessor admission already persisted the user's input. Repeated Runs retain the same note; forks before continuation need it, forks after continuation inherit it. Normal Compaction can summarize this historical transition; the original records remain in canonical history.

## Source formats and limits

JSONL, JSON-export and read-only SQLite readers cover each source's own layout. Unrecognized schemas and malformed or damaged transcripts refuse with a request for a complete native export instead of a silent partial import; open transcript and Memory files are capped at 256 MiB, and lookups page content in bounded slices. Per-source formats, limits, warnings and Unicode handling: `external-history/source-formats.md`.

## Agent-facing text

This domain owns the bundled reading Skill, CLI import/lookup help and output, historical-entry labels and the import-transition System Reminder. Before changing these texts, read `external-history/agent-facing-text.md` and update the affected sentence reasons.

## References

Read these only when your task matches - not by default.

- Changing a source reader, a supported source format or a source limit -> `external-history/source-formats.md`
- Changing import/lookup guidance or the environment-transition reminder -> `external-history/agent-facing-text.md`
- Changing persisted imported messages, lineage or creation atomicity -> `sessions.md`
- Changing provider projection or System Reminder delivery -> `chat.md`, `model-communication.md`
- Changing selected facts, budgets, revisions or retained Memory source documents -> `memory.md`
- Changing CLI output or the importer UI -> `cli.md`, `webui.md`
