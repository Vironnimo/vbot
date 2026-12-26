# Memory

`core/memory/` owns curated facts shown to the Model, their files and revision history. Sessions owns conversation history and Recall owns its search indexes.

## Overview

Personal Memory resides in an Identity Agent's Workspace (`USER.md` for the user and `MEMORY.md` for the Agent). Shared Project Memory is the `project` scope in `<data-dir>/projects/<id>/MEMORY.md`. It belongs to the registered Project, never its repository or a particular Agent. Selecting a Working Project leaves personal Memory in place.

No owner seeds these files. The first write creates the file. Removing the last entry leaves it empty. Reading or disabling Memory never recreates it.

## Modes and gating

`MemoryPromptMode` selects personal Memory only. `off` selects neither file, `agent` selects `MEMORY.md` and `agent_user` (default) selects both. Validate with `validate_memory_prompt_mode`. Project Memory requires both the Agent's `project_memory_enabled` and the Project's `memory_enabled`. A Project or temporary Agent without a Workspace can receive only Project Memory.

Enabled Memory activates the `memory` Tool subject to Tool Access Policy. Explicit denial, mode `none` or a fixed Tool set without it can prevent activation. This leaves enabled prompt Memory visible for read-only use. Accessors can still edit disabled Memory.

## Storage contract

- Each file contains only one `- ` bullet per entry. The Tool manages the entire file. Handwritten bullets are entries. Other lines are invisible in prompts and lost on the next rewrite. Only history distinguishes outside changes.
- Entry ids are 1-based positions assigned on read. Removing an entry shifts later ids. RPC edits use positions. The `memory` Tool selects by text, with matching and mutation under the same lock (`tools/memory.md`).
- Each scope has a character budget for mutations and System Prompt rendering. An edit that increases usage above budget fails. A separate encoded file cap applies even to a shorter replacement or revert (`memory/files.md`).
- Both owner kinds use the same file backend and process-wide per-path locks. A failed read must preserve the file. A write error can follow a successful replacement, so check the stored entries before retrying.

## History

Each owner's revision log follows its archive and, for an Agent, rename. Project revisions distinguish the writing Agent from the Project owner. Ordinary changes sync outside edits first and record their own revision on a best-effort basis. Reverts journal their effects (`_revert_journal.py`) and can resume after a failed append (`memory/history.md`).

## Prompt block

Memory owns the single editable `memory:guidance` block. Its owner gate opens for enabled personal Memory in an Identity Workspace or enabled Memory in the admitted Working Project, before any entry exists. The System Prompt and Tool listings JSON-quote bullets through Chat's `quote_external_value`. Escaped angle brackets keep entry text from closing the wrapper. Storage and budget counts use the original text.

Automatic rendering omits an unreadable scope. Explicit `project` Tool loading fails before applying any Project Context or file-read stamps. Only wholly rendered files qualify as read. Chat pins the rendering for the prompt epoch (`memory/prompt-block.md`).

## Interfaces

- Keep callers behind `MemoryService` in `memory.py`. `Runtime.memory` serves the Tool and Accessors. `_file_backend.py` coordinates matching, writes, history and rendering. `_definitions.py` owns scope rules, limits, errors and prompt text.
- Changes carry a `MemoryWriter` for logging and revision attribution. For a Project write `project_id` identifies the history owner and `agent_id` the writing Agent. A Tool change also carries Session, Run and Run kind.
- The Tool's `render_scopes` lists all entries, including in errors. `read_prompt_files` and `read_prompt_scopes` render within the budgets. Both paths share formatting.
- Each `memory.*` RPC takes exactly one owner, `agent_id` or `project_id`. A complete personal view contains both personal scopes, a Project view only `project`. Mutations and history stay within that owner. RPC mutations publish content-free `resource_changed(kind="memories")` with the owner.

## Cross-Domain Rules

`core/tools/memory.py` owns the Model-visible contract and the per-Run guard against repeated failed mutations. Server RPC validates Accessor requests and resolves the Agent to its Workspace. The WebUI edits structured entries through RPC.

## Agent-facing text

This domain owns the `memory:guidance` System Prompt block, its cut notice (`_PROMPT_CUT_NOTICE`, `_PROMPT_CUT_LIST_HINT`) and the Memory size-limit refusal. Before you change, add or delete a sentence of them, read `memory/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

- Changing file parsing, budgets, duplicate handling, write failures or mutation logging -> `memory/files.md`
- Changing `memory-history.jsonl`, writers, reversal, strict conflict checks, revision reads, diffs or recovery -> `memory/history.md`
- Changing prompt rendering, read stamps, prompt-epoch pinning, guidance or the budget cut and its notice -> `memory/prompt-block.md`
- Changing `memory.*` RPC concurrency, versions, incarnation checks, leases, read workers or retention of imported source documents -> `memory/accessor-rpcs.md`
- Changing external source discovery, preview or selection of imported facts -> `external-history.md`
- Changing Memory prompt guidance or Model-visible refusals -> `model-communication.md`
