# External history: source formats

What each reader accepts from Codex, Claude Code, OpenCode, Hermes and OpenClaw, and which input it refuses. Read before changing a reader or a source limit.

## Modules

`core/external_history/history.py` (`ExternalHistory`: discovery and reads shared by importer and Skill), `files.py` (transcript and Memory file reads, `MAX_SOURCE_BYTES`), `databases.py` (read-only SQLite snapshots), `records.py` (lossless source records and their inert conversation projection), `errors.py`.

## Formats and limits

Claude Code projects whose directory name ends in `-vbot-` plus 32 lowercase hexadecimal digits and which contain a regular `.vbot-lease` file belong to the Claude Agent Provider's temporary Session cache. Claude Code discovery skips these directories for both Sessions and Memory. Explicit paths into these projects are also excluded.

JSONL readers cover Codex rollout response items (event-message fallback only when response items are absent), Claude conversation envelopes and OpenClaw transcript events. JSON exports cover role/content conversations and both OpenCode wrapped info/parts and typed messages. SQLite readers open with `mode=ro`, `query_only` and a read transaction: Hermes sessions/messages with active/compacted display selection and generation order; OpenCode session/message/part and session_v2/session_message/session_part; OpenClaw session_windows/transcript_events with its active-event projection. OpenClaw lists and reads use the same session_id even when the source also stores an internal row id.

Unrecognized schemas, malformed transcripts, Hermes cross-Session compression lineage or compacted rows without display order, binary Hermes message content, OpenCode database forks and missing or damaged OpenClaw active-path events or payloads require a complete native export instead of a silent partial import. The 256 MiB cap applies to bytes read from an open transcript or Memory file. The lookup API pages content in bounded Unicode character slices as well as entry pages, preserving the continuation cursor inside large Tool Results. Directory lists report unreadable candidates as warnings alongside readable results, including parser depth limits and metadata or traversal failures within the selected directory. A Session id looked up by directory must match exactly one readable candidate; it carries any scan warnings. Linear JSONL logs retain file order. OpenClaw JSONL with branch navigation, side appends or inherited paths requires a selected-path export or the SQLite active-event index. Hermes reset/fork children do not inherit parent turns; withdrawn rows and model-only carriers are excluded, archived Tool Results survive shortened copies. Import digests exclude derived timestamps; genuine source timestamps remain in raw records.

Source-format evidence: [Claude Sessions](https://code.claude.com/docs/en/sessions), [Codex app server](https://learn.chatgpt.com/docs/app-server), [OpenCode source](https://github.com/anomalyco/opencode), [Hermes source](https://github.com/NousResearch/hermes-agent), [OpenClaw source](https://github.com/openclaw/openclaw). These are evolving external formats, not vBot's persisted-format compatibility contract.

An invalid Codex response item or damaged Claude Code or OpenClaw message envelope invalidates the transcript even when other turns are readable. Conflicting Session ids in these logs require a complete export of the selected conversation. Both OpenCode database layouts require their corresponding message and part tables. Hermes SQLite text that parses as a JSON array is treated as content blocks only for a nonempty array of recognized blocks. Ordinary JSON lists, including `[]`, stay literal conversation text.

SQLite projections name the columns discovered in the source snapshot, including unknown and generated visible columns, so raw provenance keeps source fields without depending on column positions. Listings skip individual Session rows with unreadable SQLite text or unusable ids and report a warning. An invalid optional message count is unknown.

Discovery skips entries that disappear during traversal. Transcript text, titles and working directory labels replace lone surrogate escapes before display. Unrepresentable source Session ids are refused to preserve exact addressing. The stored raw record retains the original JSON values, including escaped surrogates. The import digest encodes their escapes in raw provenance and keeps the same digest for ordinary Unicode.
