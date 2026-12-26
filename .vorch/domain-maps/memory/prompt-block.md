# Memory Prompt Block

Read when changing how Memory renders into the System Prompt: the `{generated:memory_files}` expansion, prompt-epoch pinning, the budget cut and its notice, or what the `memory:guidance` text covers. The owner gate and shared entry encoding are in `../memory.md` -> Prompt block.

## Pinning

**User decision (2026-12-17).** Apply a personal Memory mode change at the first successful Compaction that sees it, even during a Run. Update the System Prompt, the `memory` Tool definition and the scopes the Tool can actually use together. Existing Tool restrictions still apply. If no such Compaction occurs before the next Run, apply the change when that Run starts. Waiting for the next Run after a successful refresh would break the newly built prompt cache again.

Chat pins the combined rendering with the personal mode and effective Memory Project id. At Run start a different mode, Project or Project Memory permission invalidates only this snapshot. With the selection unchanged, Chat keeps the pinned contents until a successful Compaction reads the files again (`core/prompts/pinned_context.py`, `tests/core/chat/test_chat_prompt.py`).

The Agent's Project Memory switch follows the same timing as the personal mode. The Project's own switch still applies at every Project Memory operation. Compaction pins an empty rendering for an Agent without a Workspace when the Agent loses access to Project Memory. A missing snapshot would read the files again under the Run's original Memory settings.

## Rendering

`memory_block_definition` in `core/memory/memory.py` declares one sortable text block with owner `memory`. The default `<memory>...</memory>` wrapper holds the guidance and `{generated:memory_files}` marker together. The factory imports Prompts lazily to avoid an import cycle. The Prompts producer wraps `read_memory_files` for personal scopes.

`_rendering.py` formats both Tool listings and prompt entries. The marker expands to rendered entries only: each selected scope under its heading label with `(used/limit chars used)`, counted as the sum of entry content lengths against the mutation budget, then its bullets or an explicit `No entries yet.` placeholder for missing/empty scopes (zero usage and identical framing before/after creation; reading never creates files), `""` when no selected scope renders. Guidance/wrapper live in the declaration; `read_prompt_files` renders personal entries and `read_prompt_scopes` renders Project entries, preceded by their JSON-quoted Project id.

## Read stamps and failures

`on_read` reports only an existing file shown in full. `_files.py` captures its metadata from the open handle before reading bytes. Chat records that stamp without a second read, so a concurrent replacement cannot count as seen. Missing, cut or unreadable files report no read. An Agent cannot use the prompt as proof that it saw omitted entries.

Automatic rendering skips just the unreadable scope, warns once per affected file and logs recovery on the next successful render. This leaves an existing prompt-epoch pin intact. The explicit `project` Tool uses `read_prompt_scopes(strict=True)` and discards the whole load on failure, including pending read stamps (`tests/core/tools/test_project.py`).

## Budget cut

The mutation budget is also the prompt limit, because an outside edit can exceed it; the 128 KiB file cap of other prompt files (`prompts/prompt-files.md`) would let a scope 30 times its budget into every request. A scope above its budget shows the entries that fit in file order (an entry that does not fit is skipped, so one runaway entry cannot hide the rest), then `_PROMPT_CUT_NOTICE` counting the left-out entries and characters; the label keeps the true total, so the scope reads as over budget. The notice names the `memory` Tool's `list` only when the prompts domain reports the Agent can call it (`memory_tool`); a denied Tool gets the plain notice. Each cut file warns once without entry text and logs INFO when it fits again; the Tool's `list` (`render_scopes`) stays whole (`test_prompt_cuts_a_scope_above_its_budget_and_counts_what_it_left_out`).

## Guidance content

The guidance text carries the writing-quality half: durable user preferences versus environment/project facts, declarative facts rather than standing self-instructions, and that the shown entries may be older than the stored ones (how the Tool addresses entries is its description's job). Equivalent facts need no write; procedures belong in Skills, and unavailable Memory is not a reason to copy facts there. This guidance also appears for read-only Memory, so Tool use is conditional on availability. Model decision evaluation is documented in `automation.md` under Reflection.
