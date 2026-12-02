# Memory Agent-facing text

Why each sentence of the Agent-facing text the Memory domain owns exists: the `memory:guidance` System Prompt block, its cut notice (`_PROMPT_CUT_NOTICE`, `_PROMPT_CUT_LIST_HINT`) and Memory content validation. Rules for this file: `.vorch/workflows/domain-map-workflow.md` -> Agent-facing text.

| Text | Reason |
|---|---|
| Entry bullets `- <JSON string>` in prompt and Tool scope lists | Keeps stored text quoted as data; escaped angle brackets prevent an entry from closing the `<memory>` wrapper. The encoding round-trips the stored content and the text-addressed Tool accepts a copied complete bullet. |
| `Nothing was changed.` (Memory read or invalid input) | A rejected edit preserves the stored entries. |
| `The <scope> file exceeds the 128 KiB limit.` | A large hand-edited file would otherwise allow unbounded rendering; identifies the affected scope. |
| `Ask the user to shorten the file before using Memory again.` | A Project Anchor or restricted Agent can require operator action. |
| `The <scope> file contains invalid UTF-8.` | Explains why the stored entries could not be loaded without exposing host paths or codec internals. |
| `Ask the user to restore a UTF-8 copy.` | A repeated Tool edit cannot repair the encoding. |
| `Access to the <scope> file was denied.` / `The <scope> location does not identify a file.` / `The <scope> file could not be read.` | Reports the reason the reader can establish in the Tool's language. |
| `Ask the user to check access to the file.` | Directs a blocked read to the operator. |
| `The write to <scope> could not be confirmed.` | The final storage flush can fail after atomic replacement. |
| `Check the stored entries with memory action "list" ... before retrying.` | A second edit could act on entries that already changed. |
| `Supply the entry as text in content.` / `Supply the entry's text in content.` | Identifies the missing payload of a refused add or replace. |
| `The entry contains <N> characters.` / `Shorten it to 2000 characters or fewer.` | Reports the normalized size the backend checks and how much fits. |
| `Supply part of an entry's text in old_text.` | A copied bullet alone identifies no entry. |
| `Nothing was changed. Replace the invalid Unicode character in content and retry.` | An unpaired UTF-16 surrogate in a JSON string previously caused an unexpected encoding failure. The refusal explains how to correct the text without guessing which character should be stored. |
| `Nothing was changed.` (pending Memory undo) | A refused Memory edit left the files untouched. |
| `A Memory undo is pending.` | Explains why a valid Memory edit is blocked while its owner recovers an earlier action. |
| `Ask the user to retry the undo before editing Memory.` | The user can resume the original undo. A repeated Tool mutation would stay blocked. |
| `Memory holds facts that matter in every future Session, whatever the task.` (`memory:guidance`, `_MEMORY_GUIDANCE`) | Leads with the test for an entry: every entry costs prompt space in every Session. |
| `Lessons about how to do one kind of task, including the user's preferences and corrections for that work, belong in that task's Skill, not in Memory, even when you cannot change Skills.` | The routing rule all learning texts share (`learning-routing.md`). Hermes moved preferences out of Memory into Skills after reviews wrote the same lesson to both stores until both hit their limits (Hermes 562ee8ab76, #30220); vBot's earlier texts routed style preferences to user Memory. |
| `User Memory holds who the user is ... such as the language to reply in.` | One example of an all-work preference keeps the user scope from collecting task preferences. |
| `Agent Memory holds stable environment facts; Project Memory holds only important, lasting project decisions, user preferences and corrections, not descriptions of the repository, its technology or workflows.` | Separates personal environment facts from shared Project learning and excludes repository/technology inventories and workflows; the user approved this single-sentence replacement and required every other guidance sentence to stay unchanged (2026-10-25). |
| `Leave out task progress, completed-work logs, facts that are easy to look up again, transient failures, guesses and secrets.` | The entries reviews and Agents most often wrote that never helped a later Session. |
| `Write declarative facts, not instructions to yourself: ...` (two examples) | A stored imperative is read later as a current order and applied out of context. |
| `Leave an equivalent entry alone, replace a superseded one and merge overlapping ones; the entries below can be older than the stored ones.` | Prevents duplicates and stale overwrites: the prompt shows the Session-start state. |
| `When you can change Memory, save a worthwhile fact in the same turn, and say it was saved only after the Tool result confirms it.` | Agents announced saves that failed or never happened; the condition keeps read-only Memory from inviting calls. |
| `A fact that belongs in Memory never goes into a Skill, even when you cannot change Memory.` | Closes the reverse misrouting when Memory is read-only. |
| `[Not shown: {count} entries ({chars} characters) that do not fit the {budget}-character limit of this section.` (`_PROMPT_CUT_NOTICE`) | Marks the cut of a hand-edited scope: without it the Agent takes the shown entries for all of its Memory and acts against facts it cannot see. |
| ``Call `memory` with action `list` and scope `{scope}` to see every entry.`` (`_PROMPT_CUT_LIST_HINT`) | Gives the way to the rest. Only when the Agent can call `memory`: a denied Tool is read-only Memory, and the pointer would name a Tool it cannot call. |
