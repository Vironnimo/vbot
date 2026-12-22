# Memory Tool

Model-facing editing of pinned personal and shared Project Memory entries (storage contract: `memory.md`).

## Interfaces

- Tool name `memory`; `register_memory_tool(registry, memory_service, projects)` in `core/tools/memory.py`, bound to the Runtime's `MemoryService` and `ProjectStore`. Activation follows the Agent's personal Memory mode or Project Memory selection (`activation="memory_mode"`); Tool denial still wins.
- The canonical schema has required `action` (`list`, `add`, `replace`, `remove`) and optional `scope`, `project_id`, `content`, `old_text`. The Agent's Definition Profile lists only its configured personal scopes and, when enabled on the Agent, `project`. Only a Project-capable profile includes `project_id`. With no scopes, no definition is offered. Working Project, loaded contexts, Project switch and file contents never select a profile; the handler checks the current Project before every operation. Listed and On-demand Tools share the profile.
- A text locator identifies a unique current entry. A complete rendered bullet identifies its quoted payload, including escapes. An unquoted leading dash can be part of a fact or its bullet marker. If the two readings select different entries, neither is changed. For partial copies, if a literal and a decoded rendering identify distinct entries the request is ambiguous. Comparison tolerates whitespace, case and copy typography; different identifiers and digits stay distinct. The Memory backend rematches under the file lock before writing.
- `scope` or an explicit `project_id` is required for `add`. Without either field, `list`, `replace` and `remove` address only the personal scopes the Agent's `memory_prompt_mode` selects. Mode `agent` excludes User Profile from reads, matches and writes. A Project-only Agent must select Project Memory. An empty Workspace never resolves to the current directory.
- `scope="project"` requires both the Agent's `project_memory_enabled` and the Project's `memory_enabled`. Its target is one of the Run's Working Project and explicitly loaded Project Context (`working_project_id`, `skill_project_id`), never a directory inference or an arbitrary registered id. `project_id` selects among these; omission resolves only one unique active Project and otherwise refuses. The Project owner's configuration guard covers its live enablement check, Memory anchor resolution and complete operation, so archive and disabling cannot detach a write. Personal mode `off` does not prevent an enabled Project scope.
- `entry_id` is an unadvertised parameter: positional ids copied from older results are refused with the entry currently at that position and the corrected `old_text` call, unless `old_text` names the same entry. If the text at that position occurs more than once, the Tool refuses the positional request even with matching text and offers no automatic correction. The RPC surface still uses positional ids (`memory.md`).
- `parallel_safe=False`: same-turn memory calls apply in written order, so "free space, then add" works in one message and text matching never races a sibling change.
- The whole handler uses `offload_tool_handler`, so shared dispatch checks run again at worker admission before Memory reads or mutations (`tools/registry-dispatch.md`).
- The Memory service chooses the backing file for each scope. Tool access and the Memory settings above govern all Memory operations, including unscoped matches. File Permission Rules apply to direct file and shell access to those files. A restricted Run can use `memory` on an enabled Project's Memory in its protected Project Anchor.
- Changes to the description, `scope` or `project_id` are announced through Chat's existing Tool-change mechanism so an existing prompt epoch can use the Project scope without waiting for Compaction.

## Argument Repair

The Tool normalizes action wrappers and synonyms, field spellings (`target`, `project`/`project_name`, old/new text and content, `id`/`index`), and scope labels such as `User Memory`, `USER.md` or `MEMORY.md`. Conflicting spellings fail before any write. Project ids lose surrounding whitespace only; an id spelled `none` still selects that id. For list, `both` names the personal scopes. An explicit `all` lists Project Memory for a Project-only Agent, or personal Memory when that is the only selection. A mixed selection requires separate personal and Project calls. `remove` accepts `content` as its locator when supplied alone or repeated alongside the same `old_text`. Different content, conflicting targets or a positional id alone cannot authorize a change.

## Result Contract

- Every success has `content`. Lists use the Memory block format with quoted entry bullets or `No entries yet.`. The count from the same file read goes only into the Tool row. Project successes carry `project_id` once. Mutations name the affected scope, usage after the change, and for replace/remove the previous text. Direct calls preview at most 200 characters of the previous entry and any normalized single-line text. Python receives each quoted entry in full.
- A changing mutation records one `memory_changes` display block with the changed text and the history revision when available (`tools/display.md`, `memory/history.md`). Its `MemoryWriter` identifies Agent, Session and Run. Duplicate adds and no-op replaces record an info notice.
- Argument refusals report `invalid_arguments`; positional-id conflicts show the current entry and any different text match. `memory_no_match` shows available entries or an empty-scope next step. `memory_ambiguous` shows all matching entries in full. `memory_full` reports the excess and current entries. Storage failures use `memory_error` and distinguish known refusals from a write whose outcome needs checking.
- The fourth consecutive failed mutation in a Run returns terminal `memory_error` with `retryable: false` and `attempts_made`. Argument refusals and reads do not count; a successful mutation resets the streak. The tracker retains at most 512 Runs.

## Agent-facing text

| Text or result | What it prevents |
|---|---|
| `Save lasting facts for future Sessions.` / `Manage Memory shown to you in future Sessions.` | Lets Agents choose Memory for lasting facts even when their only configured scope is Project Memory. |
| `Scope user holds ...`, `Scope agent holds ...`, `Scope project holds ...` | Describes each selectable scope's audience and content without suggesting disabled destinations. |
| `Required for add.` / `For add, supply scope or project_id.` / `Use project for every action unless you supply project_id.` | Explains what identifies the destination in each profile; a Project-only Agent cannot use an unscoped list. |
| `Omit [both] for list, replace or remove to use ...` / `For Project Memory: id of the Working Project or a loaded Project Context. Omit when only one is active.` | Names the scopes actually searched and the choice between Project Contexts without advertising a transient id. |
| `Nothing was changed.` followed by the unavailable scope, conflicting selection, invalid value or missing field | An Agent treating a refused edit as saved. The next step includes only enabled scopes, or a user action when none is available. |
| `Active Project Contexts:`, `Set project_id`, `Use the project Tool` / `Ask the user to open the intended Project.` | Guessing a registered Project, changing the wrong Project, or calling a Tool the Agent cannot use. |
| `The change to Project ... could not be confirmed.` and the instruction to list before retrying | Replaying a mutation if the Project guard failed after the write. File-specific failures are documented in `memory/agent-facing-text.md`. |
| `Omit scope to list personal Memory.` / `Use scope project to list Project Memory.` | Treating an ambiguous request for all Memory as a complete list across owners. |
| `No entry in Agent Memory or User Profile matches old_text` / `No entry in Agent Memory matches old_text` | Mistaking a personal miss for proof that the entry is absent from Project Memory. |
| `To check Project Memory, call memory with ...` / `To check Project Memory, use action "list" ...` | Gives a read-only next call after an unscoped personal miss or a Project-only list without scope. When several Projects are active, only ids with enabled Memory are offered. |
| `Entry positions change.`, current position and actual text matches | Correcting an index by guessing the next number, or changing the index's entry when the supplied text names another. A ready call uses a complete rendered bullet so a literal leading dash cannot redirect the edit. |
| `Multiple entries have this exact text.` and the request to edit the intended copy in Memory | Recommending a text locator for a particular copy when the entries are indistinguishable by text. |
| `remove takes no replacement content.` and the delete/replace alternatives | Discarding a requested edit. A blank replacement also names the complete content needed to replace, with a delete alternative only for an intended deletion. |
| `Copy old_text from a current entry`, `Set scope to the one you mean`, `There are no entries here` | Repeating the same unmatched locator, clipping the distinguishing part of similar entries, or looking for an entry in an empty scope. |
| `Free at least ... characters` and the entries under the scope heading | Retrying an over-budget change without making space. |
| `... consecutive Memory updates failed` and `Stop retrying Memory changes for this Run and continue the task.` | Repeated side-effect calls consuming a Run, including background Runs without a user reply. |
| `Merged into an existing entry in`, `Stored on one line:`, `Previous text:`, scoped no-change confirmations | Mistaking deduplication for a second stored entry, assuming multiline content survived, or rereading after an edit to verify which entry changed. |

## Constraints & Gotchas

- The whole file is Tool-managed bullets; there is no freeform zone to preserve (`memory.md` -> Storage contract).
- Writing policy (what deserves Memory) lives in the `memory:guidance` block. Every profile retains the same mechanics and routing sentence, `Multi-step task procedures and corrections for an existing Skill belong in that Skill, not in Memory.`, because Agents without the guidance block (custom layouts) and background reviews decide at the Tool. `is_memory_read_action` distinguishes read-only `list` (and its synonyms) from mutating calls so Chat does not reset the Memory Reflection counter on a read. The `content` description says replace takes `the complete replacement entry`: `replace_matching` replaces the whole entry, and Agents passed only the changed words.
- Tests: `tests/core/tools/test_memory.py` (production executor), `tests/core/memory/test_memory.py`; probe cases in `scripts/tool_lab/cases/knowledge.json`.
