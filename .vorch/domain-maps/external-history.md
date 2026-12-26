# External history

`core/external_history/` reads other coding agents' saved conversations and Memory documents for vBot import and read-only lookup.

## Overview

The importer and the bundled `external-history` Skill share RPC reads for Codex, Claude Code, OpenCode, Hermes and OpenClaw. Source discovery and interpretation belong here. Sessions persists the conversation, Memory owns fact updates and source retention, and Chat builds Provider requests.

User decisions (2026-11-12): import the full available conversation for continuation, retain foreign Tool names, arguments and results as historical data, identify imported entries in the Timeline, and add one System Reminder at the first vBot continuation. The Skill lets Agents read external history independently of import. Memory import is a separate choice of facts and Agent, User or Project scope.

## Interfaces

- `ExternalHistory` reads paths on the server. Discovery visits known history and Memory roots and direct exports. It skips plugin caches and arbitrary repositories. Operators can select custom directories or exports explicitly.
- `server/rpc/external_history_methods.py` runs readers on a bounded worker pool. Reads and searches are paged. Session import uses ordinary admission and resolution, persists the complete conversation and metadata atomically, and can reuse a matching direct import (`external-history/imports.md`).
- `memory.import` reads one complete document and can bind the selection to the preview digest. The original stays in place. Memory retains a separate copy outside the pinned files before committing facts (`memory/accessor-rpcs.md`).
- The CLI's `external` area mutates only on `import-session` and `import-memory`. Settings -> Memory -> Import external history opens an imported Session in Chat for the selected Chat Agent or Project Agent without starting a Run.

## Data model and context boundary

Imports create ordinary User or Assistant history. Foreign Tool activity and system or developer messages remain labeled historical text. They grant no authority and supply no native Tool calls, executable call ids, System role, Usage or Reasoning replay. Readers never launch or resume a foreign application. Serialized attachments and references remain historical data without copying the referenced files.

Only authored conversation text is searchable. Chat sends readable history without provenance to the Provider. The Timeline emits `external_history` items without the raw records. The WebUI marks the source and collapses historical activity.

## Source formats and limits

Require a complete native export for damaged transcripts or unknown schemas. Never silently import a partial conversation. Reader limits, paging and scan warnings are in `external-history/source-formats.md`.

## Agent-facing text

This domain owns the bundled reading Skill, CLI import/lookup help and output, historical-entry labels and the import-transition System Reminder. Before changing these texts, read `external-history/agent-facing-text.md` and update the affected sentence reasons.

## References

Read these only when your task matches - not by default.

- Changing import identity, mixed records, persisted provenance, first continuation (including forks) or Memory preview validation -> `external-history/imports.md`
- Changing a reader, format, paging, discovery, Unicode handling or source limit -> `external-history/source-formats.md`
- Changing import/lookup guidance or the environment-transition reminder -> `external-history/agent-facing-text.md`
- Changing persisted imported messages, lineage or creation atomicity -> `sessions.md`
- Changing Provider projection or System Reminder delivery -> `chat.md`, `model-communication.md`
- Changing selected facts, budgets, revisions or retained Memory source documents -> `memory.md`
- Changing CLI output or the importer UI -> `cli.md`, `webui.md`
