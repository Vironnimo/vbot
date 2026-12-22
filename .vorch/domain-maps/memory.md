# Memory

Pinned memory service and backend contracts for durable prompt-visible facts.

## Overview

`core/memory/` owns small, curated, prompt-visible entries as Tool-managed bullets in Identity Agent Workspaces and Project Anchors. It is separate from Sessions (canonical SQLite history) and from Recall (derived search indexes).

The domain owns `USER.md` and `MEMORY.md` in an Identity Agent's Workspace, plus the shared `MEMORY.md` under `<data-dir>/projects/<id>/` for scope `project`. Project Memory belongs to the registered Project, never its repository or an individual Agent. Files are created lazily on the first write, never seeded by the Agent/Project layer, and a later remove-all leaves the file present but empty; reads and disabled Memory never recreate them.

## Modes and gating

`MemoryPromptMode` selects personal Memory: `off`, `agent` (`MEMORY.md`), or `agent_user` (both; default). Project Memory is independent: the Agent's `project_memory_enabled` and the Project's `memory_enabled` must both permit it. A Workspace-less Project or temporary Agent can therefore receive only Project Memory. Enabled Memory activates the `memory` Tool unless its Tool Access Policy denies it or is `none`; Tool denial does not hide prompt Memory, allowing read-only use. `validate_memory_prompt_mode` validates the personal selector.

## Storage contract

- Files hold **only** `- ` bullet entries, one per line - no preamble, no headings, no freeform zone. Reads accept leading indentation before the bullet so hand-edited entries survive; the next mutation normalizes them back to unindented bullets. Non-bullet lines are not entries: invisible in prompts, dropped on next mutation. The whole file is tool-managed.
- Entry ids are 1-based positions re-derived on read, not stable keys - removal shifts higher ids down. Only the RPC surface addresses entries by id; the `memory` Tool addresses them by text (`match_memory_entries`, `find_matches`, `replace_matching`, `remove_matching`, matched under the file lock; contract in `tools/memory.md`).
- Content normalizes to single-line whitespace capped at 2,000 chars/entry; a leading-dash entry round-trips because the `- ` prefix strips exactly once (no escaping).
- Per-scope budgets bound prompt injection: Agent Memory 4,000 chars, User Profile and Project Memory 3,000 each. A growing mutation past budget rejects with `MemoryBudgetError` (a `MemoryError` carrying scope, resulting total and budget). Shrinking changes pass the character budget check. Only a hand edit exceeds a budget; the prompt then shows the scope cut to it (`memory/prompt-block.md` -> Budget cut). Duplicate adds return the existing entry without rejection. Both replacement paths fold a changed entry into an existing exact match before checking the budget.
- Writes use temp-file atomic replace with LF line endings on every platform. A Working Project never relocates personal Memory: user/agent scopes use the Workspace; project scope uses its Project Anchor. The file backend and its process-wide per-path locks are shared by both ownership kinds.
- Reads accept UTF-8 with an optional BOM. Pinned files are capped at 128 KiB on read and write. Edits and revert checks include the encoded bullets and line endings in this limit, even when a replacement uses fewer characters. If a file cannot be read or decoded, or exceeds the cap, the prompt omits that scope and its file-read stamp. Other scopes still render. Each file warns once and logs recovery on the next successful rendering; an existing Session keeps its prompt-epoch pin. A failed read preserves the file. `MemoryFileError` identifies the file for Accessors and supplies scope-specific guidance for the Tool. A write error can follow atomic replacement, so the Tool asks the Agent to list the stored entries before retrying.

## History

`core/memory/_history.py` keeps one append-only revision log per owner: `<data_dir>/agents/<id>/memory-history.jsonl` for personal Memory and `<data_dir>/projects/<id>/memory-history.jsonl` for shared Project Memory. Each moves with its owner's archive; personal history also follows Agent rename. Project revisions retain the actual writing Agent separately from their Project owner. Ordinary writes record outside edits first and their own history on a best-effort basis. A revert journals its effects and can resume after a failed History append. Format, revert rules and RPCs: `memory/history.md`.

## Prompt block

Pinned memory contributes the declared `memory:guidance` block (owner `memory`, static editable text): guidance prose wrapped in `<memory>...</memory>` with an embedded `{generated:memory_files}` marker - one sortable layout unit owned by this domain rather than a prompts-domain placeholder.

- Gate 2 opens for enabled personal Memory in an Identity Workspace or enabled Memory for the admitted Working Project, independent of Tool denial and before the first entry exists. Shared and personal entries occupy the same existing Memory block.
- Each bullet JSON-quotes the stored entry through Chat's `quote_external_value`, including escaped angle brackets, so entry text cannot close the Memory wrapper; the Tool's lists use the same encoding. Storage and budget counts keep the original text.
- Rendering, prompt-epoch pinning, the budget cut and what the guidance covers: `memory/prompt-block.md`.

## Interfaces

`memory.py` keeps the public service and prompt entry points. `_definitions.py` owns the scope/budget, result/error and prompt-text declarations. `_file_backend.py` coordinates matching, writes, history, revert and bounded rendering for both owner kinds. `_files.py` owns Memory file encoding and guarded replacements, and `_revert_journal.py` owns the pending intent format.

- `MemoryService` (id-addressed list/add/replace/remove, text-addressed find_matches/replace_matching/remove_matching, the history methods (`memory/history.md`), scope_usage, render_scopes, read_prompt_files) delegates to the file backend; `render_scopes` renders the Tool's `list` and error listings whole, and `read_prompt_files(workspace, mode, *, memory_tool)` renders the same format for the prompt, cut to the budgets; `Runtime.memory` exposes the same instance the Tool uses. Mutations take a `MemoryWriter` (Agent id, `actor`, and the Session, Run and Run kind of a Tool change) for the log line and the history. Each mutation that changes a file logs one INFO line at the backend, under the file lock: Agent, scope, `actor` (`rpc` from the RPCs, `tool` from the `memory` Tool, `internal` by default), resulting entry count and character delta - never entry text; a duplicate add or unchanged replace logs nothing (`tests/core/memory/test_memory.py`). `read_memory_files(workspace, mode, *, provider, memory_tool)` is the thin module-level renderer the prompts producer wraps; its optional `on_read` observer reports each wholly shown file with metadata captured before its byte read; Chat records that stamp without rereading the file. Missing and cut files report no read, so an Agent cannot overwrite omitted entries or a concurrent replacement as if it had seen them. The block definition imports prompts lazily to avoid an import cycle.
- `read_prompt_scopes` renders selected personal or Project scopes from their owning roots with the same budget and read-stamp rules. Automatic System Prompts omit an unreadable scope. The explicit `project` Tool requests `strict=True` so an unreadable enabled Memory file fails the load before Project Context or file stamps are applied. `MemoryService(project_history_root=...)` reuses the file backend with a Project-only history scope set; `MemoryWriter.project_id` selects its history owner while `agent_id` still names the writer.
- Every `memory.*` RPC accepts exactly one owner, `agent_id` or `project_id`. A complete personal view returns both personal scopes, a Project view returns only `project`, and a mutation cannot address a scope owned by the other kind. History operations use the same owner (`memory/history.md`). Accessor operations deliberately ignore Memory activation and Tool policy, so disabled Memory remains editable. Mutations publish content-free `resource_changed(kind="memories")` with that owner. Scope versions, incarnation binding, locks, leases and read workers: `memory/accessor-rpcs.md`.

## Cross-Domain Rules

- `core/tools/memory.py` owns the provider-visible contract plus the per-run thrash guard (`tools/memory.md`); `MemoryService` stays a pure facade. Server RPC owns Accessor validation and Agent-to-Workspace resolution; the WebUI edits structured entries through RPC, never freeform files.
- Do not store transcripts or broad indexes here: FTS Session recall lives behind `core/recall/`.

## Constraints & Gotchas

- No origin tracking on entries: a hand-typed bullet is a real entry indistinguishable from tool-added ones. Only the history records who made a change, and a hand edit shows there as `external`.
- Keep new code behind `MemoryService` - the file backend is the first implementation, not a permanent decision; a later backend registry replaces it without touching callers.

## Agent-facing text

This domain owns the `memory:guidance` System Prompt block, its cut notice (`_PROMPT_CUT_NOTICE`, `_PROMPT_CUT_LIST_HINT`) and the Memory size-limit refusal. Before you change, add or delete a sentence of them, read `memory/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read these only when your task matches - not by default.

- Changing `memory-history.jsonl`, its revision kinds, writers, revert, `check_revert` or `strict` revert, or `memory.history`/`show`/`diff`/`revert` -> `memory/history.md`
- Changing the Memory prompt rendering, its prompt-epoch pin, the budget cut or its notice, or what the guidance text covers -> `memory/prompt-block.md`
- Changing `memory.*` RPC concurrency: scope versions, `expected_scope_version`, `expected_incarnation`, reference locks, Project Anchor leases, read workers -> `memory/accessor-rpcs.md`
- Importing reviewed external facts and retaining their complete source documents -> `external-history.md`
