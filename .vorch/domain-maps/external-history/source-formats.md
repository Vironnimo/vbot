# External history: source formats

What each reader accepts from Codex, Claude Code, OpenCode, Hermes and OpenClaw, and which input it refuses. Read before changing a reader or a source limit.

## Modules

`core/external_history/history.py` (`ExternalHistory`: discovery and reads shared by importer and Skill), `files.py` (transcript and Memory file reads, `MAX_SOURCE_BYTES`), `databases.py` (read-only SQLite snapshots), `records.py` (lossless source records and their inert conversation projection), `errors.py`.

## Formats and limits

Standalone Codex User events keep their images as ordered, inert source records. The preview and conversation identify each reference by a short digest; raw provenance retains its data. Preview labels do not enter the fallback title or import digest, so reimporting an unchanged export reuses its original destination. When a matching response item exists, its original content blocks win in either order.

Import by directory requires a complete scan. A preview can show the only readable match with warnings; importing it requires selecting its exact file or resolving the scan failures. A failed lookup with no readable matches reports the scan problem rather than claiming absence.

OpenClaw discovery recognizes `sessions` and `transcripts` folders only within the selected `agents` tree. Ancestors of that tree never qualify a file as a transcript. Skip `plugins` subtrees inside an Agent even when a cache contains a folder named `sessions`.

`external.list` identifies the ordered, filtered set of Session summaries before paging with a content revision. `external.show` identifies the whole preview (summary and ordered entries before filtering or slicing). The WebUI and CLI `--all` require matching revisions for all pages of the respective read, including continuations inside entries. Single-page reads do not require revision support. Import identity remains independent of these tokens.

Claude Code projects whose directory name ends in `-vbot-` plus 32 lowercase hexadecimal digits and which contain a regular `.vbot-lease` file belong to the Claude Agent Provider's temporary Session cache. Claude Code discovery skips these directories for both Sessions and Memory. Explicit paths into these projects are also excluded.

Claude Code exports with UUID links must describe a single conversation path. Reject ambiguous paths rather than picking the last line. Metadata can bridge Messages, and a parallel Tool Result can point back to its own pending Assistant Tool call via `sourceToolAssistantUUID` and the matching Tool id. Several calls in one Assistant Message remain pending independently; each id can justify only one such link. Plain exports without links retain file order.

JSONL readers cover Codex rollout response items, Claude conversation envelopes and OpenClaw transcript events. Codex message events and response items collapse in pairs only within a turn, without intervening activity or conflicting phases. A token count alone does not split a pair. Matching uses authored text and any image URLs supplied by the event. The original response item retains attachments in order. JSON exports cover role/content conversations and both OpenCode wrapped info/parts and typed messages. SQLite readers open with `mode=ro`, `query_only` and a read transaction: Hermes sessions/messages with active/compacted display selection and generation order; OpenCode session/message/part and session_v2/session_message/session_part; OpenClaw session_windows/transcript_events with its active-event projection. OpenClaw lists and reads use the same session_id even when the source also stores an internal row id.

Unrecognized schemas, malformed transcripts, Hermes cross-Session compression lineage or compacted rows without display order, binary Hermes message content, OpenCode database forks and missing or damaged OpenClaw active-path events or payloads require a complete native export instead of a silent partial import. The 256 MiB cap applies to bytes read from an open transcript or Memory file. The lookup API pages content in bounded Unicode character slices as well as entry pages, preserving the continuation cursor inside large Tool Results. Directory lists report unreadable candidates as warnings alongside readable results, including parser depth limits and metadata or traversal failures within the selected directory. A Session id looked up by directory must match exactly one readable candidate; it carries any scan warnings. Linear JSONL logs retain file order. OpenClaw JSONL with branch navigation, side appends or inherited paths requires a selected-path export or the SQLite active-event index. Hermes reset/fork children do not inherit parent turns; withdrawn rows and model-only carriers are excluded, archived Tool Results survive shortened copies. Explicit titles take precedence even when they equal the file stem or Session id. Import digests exclude derived timestamps; genuine source timestamps remain in raw records.

Source-format evidence: [Claude Sessions](https://code.claude.com/docs/en/sessions), [Codex app server](https://learn.chatgpt.com/docs/app-server), [OpenCode source](https://github.com/anomalyco/opencode), [Hermes source](https://github.com/NousResearch/hermes-agent), [OpenClaw source](https://github.com/openclaw/openclaw). These are evolving external formats, not vBot's persisted-format compatibility contract.

Readers convert numeric epoch values and offset-aware ISO timestamps to UTC. Missing or invalid timestamps, including booleans and overflowing offset fields, use the source fallback time. Raw records keep the original values.

SQLite listings and single-Session summaries use the same Session metadata for `updated_at`, falling back to the database file's modification time. The last Message can have a different timestamp.

In JSON transcript headers, a missing, null or empty working directory means unknown. Preserve literal directory strings (including `None`); do not reinterpret the provenance of earlier imports. A Claude Code row with no directory information leaves the last known directory intact.

An invalid Codex response item or damaged Claude Code or OpenClaw message envelope invalidates the transcript even when other turns are readable. JSON and JSONL exports require a consistent Session id across the header, message envelopes, their nested messages and OpenCode parts. Check `session_id`, `sessionId` and `sessionID` before collapsing mirrored Codex messages. Tool content does not identify the Session. A file without a declared Session id uses its stem. OpenClaw's public `session_id` takes precedence over an internal row id. OpenClaw JSON arrays and objects with `messages` require the same linear path as JSONL, including the Session header's inheritance marker.

Check the outer Session keys of Codex response items and OpenClaw custom messages and Compaction records, including those that carry historical Tool activity. Codex message response items can wrap the actual message inside `payload.message`. Keep Tool arguments and output opaque to these checks.

OpenCode JSON and SQLite parts must match the exact Message and Session ids. Check both `messageID` and `message_id` when present. Conflicting part references require a complete export of the selected conversation. Both database layouts require their corresponding message and part tables. Every part explicitly assigned to the selected Session must resolve to a Message in it. When a part has no Session key, its Message id must be unique across the database.

For both OpenCode SQLite layouts, each raw record holds the original `message` row and its ordered `parts` rows. Each row keeps its native columns alongside its decoded `data` object. The conversation projection can supply defaults without changing this record. Native ids, ordinals and source timestamps including `time_updated` participate in the import digest. File modification times do not. Reimporting an older snapshot that lacked this provenance creates a separate Session and leaves the earlier import intact.

Reject conflicting values for the same decoded JSON field within an object in transcript files and SQLite payloads. OpenCode v2 requires unique integer positions for messages within a Session and for parts within a message. Gaps are allowed.

OpenClaw SQLite requires a unique event sequence within the selected path. Each active position must resolve to exactly one event.

Hermes SQLite text that parses as a JSON array is treated as content blocks only for a nonempty array of recognized blocks. Ordinary JSON lists, including `[]`, stay literal conversation text.

SQLite projections name the columns discovered in the source snapshot, including unknown and generated visible columns, so raw provenance keeps source fields without depending on column positions. Listings skip Session rows with unreadable SQLite text, unusable ids or duplicate ids within one database and report a warning. Lookups require an exact, unique Session id and match ids case-sensitively even on case-insensitive columns. Integer and text keys match when their listed spellings agree, so `1` matches `"1"` but excludes `"01"`. An invalid optional message count is unknown.

Memory discovery accepts `.md` case-insensitively both directly in the selected folder and under known Memory roots. Discovery skips entries that disappear during traversal. Transcript text, titles and working directory labels replace lone surrogate escapes before display. Unrepresentable source Session ids are refused to preserve exact addressing. The stored raw record retains the original JSON values, including escaped surrogates. The import digest encodes their escapes in raw provenance and keeps the same digest for ordinary Unicode.
