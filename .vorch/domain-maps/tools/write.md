# Write Tool

Creates a file or replaces all of its content. `write` is the whole-file Tool of
the replacement dialect; `edit` (`edit.md`) owns activation, the dialect selection
and the shared ownership notes for both Tools, which live in `core/tools/edit.py`.
History: the retired `write` Tool is preserved in `archive/write.zip`; the current
Tool shares only its name.

## Contract

The explicit target is preflighted before any file change.

- Registered by `register_edit_tools` with `edit`: `files` family, follows
  `apply_patch`, hidden from `tool.list`.
- **Schema:** `path` and `content`, both required. Unknown root fields follow
  the shared rule (`tools.md` -> Unknown fields): inert fields run without effect
  with a note; fields whose meaning could change the call fail before mutation.
- **Argument repair** (`normalize_write_arguments`, refusals open with `No file was
  changed.`): `file_path`/`filename` -> `path`; `text`/`contents`/`file_text` ->
  `content`, any case or separator spelling. `old_string`, `new_string`,
  `replace_all`, their aliases or `edits` with meaningful values cause a refusal
  naming `edit` even alongside `content`. A missing path or content causes a
  refusal naming the field (`""` empties the file).
- **Semantics** are `apply_patch`'s Add File (`_replacement_requests.content_operation`,
  one step of the shared pipeline): parent folders are created; replacing existing
  content that is not empty or whitespace-only needs a current Session read stamp
  or an earlier Tool Result that shows it whole
  (`file_not_read`/`file_modified_since_read`; a small text file is shown whole,
  which counts as a read for an identified Session; `file_state.md`); identical
  content is a verified no-op without a read; a new file keeps the content's line
  endings, a replaced file keeps its own line-ending style, BOM and permission
  bits; both mean the style most lines end with (`dominant_line_ending`), so a
  stray CRLF or lone CR in the content or the file does not convert every line
  (before, any CRLF, then any lone CR, in new content set the ending of all
  lines). An explicit final line break is written even if the file lacks one.
  Content without a final line break gets one when the file is new or empty
  (including a UTF-8 BOM alone) and keeps a replaced file's lack of one.
  Models sometimes drop the final line break from JSON strings, while
  `apply_patch` marks a missing final line break explicitly. Numbered content
  is literal. Replacing a UTF-16/32 BOM file
  fails with `unsupported_encoding`, and NUL in new text fails with `binary_file`. Results:
  `Created X (N lines).`,
  `Replaced the content of X (N lines).`, `X already has this content. No file was
  changed.` Content that leaves a Python, JSON, YAML or TOML file unparsable adds
  the syntax warning shared with `edit` and `apply_patch`, with the lines around
  the error (`apply_patch.md` -> Agent-facing text); a line of many escaped line
  breaks gets the note shared with them (same table). A file changed on disk while the call ran fails `file_changed`:
  `X changed on disk while this write ran. Read it before writing it again.`
- Coverage: `tests/core/tools/test_edit_tools.py`
  (`test_write_creates_replaces_after_a_read_and_keeps_identical_content`,
  `test_written_lines_end_as_most_lines_of_the_file_or_content`, the failure and
  refusal inventories, the race test).

## Agent-facing text

Minimal by user decision (2026-10-04); about 62 tokens (`scripts.tool_lab
definitions` estimate).

| Text | Reason |
|---|---|
| `Create a file or replace all of its content.` | Names both effects; replacing part of a file belongs to `edit`, whose name says so. |
| `To replace an existing file, read it first.` | Without it, 2 of 4 eval runs that replaced a file failed their first `write` with `file_not_read`, with it 0 of 4 (agent-eval 2026-10-04); reads of a file about to be created occurred with and without it. |
| `path`: no text | The name says the role; both path forms are accepted (review 2026-10-10). |
| `content`: `Complete file content.` | Says the value is the whole file, so an Agent does not send a fragment or a diff. |
| `write replaces the whole file and has no old_string. To replace text inside a file, call edit with path and edits.` | A short `search` string or stringified `edits` array can be mistaken for an inert label. Ignoring it beside `content` can overwrite an entire file when a replacement was intended. Name the conflicting field and direct the caller to `edit`. |
| `write has no page_id: it writes the file given as path.` plus the `swarm_wiki` change call | Shared with `edit` (`edit.md` -> Agent-facing text). |
