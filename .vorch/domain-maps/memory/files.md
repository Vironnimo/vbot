# Memory files and mutations

## Encoding and replacement

`core/memory/_files.py` reads UTF-8 with an optional BOM. It accepts indentation before a `- ` bullet, removes the prefix exactly once and trims the entry. A leading dash or literal backslash survives. Empty bullets and non-bullet lines are ignored. A rewrite emits only unindented bullets with LF endings, using atomic replacement.

The file cap of 128 KiB covers all encoded bytes, including bullet prefixes and line endings. Check it on read, mutation and revert, even when shortening the text. A shorter entry can use more UTF-8 bytes (`tests/core/memory/test_memory_history.py`).

A read, decoding or size failure preserves the file. `MemoryFileError` identifies the file to Accessors and provides scope-specific guidance to the Tool. On a write failure, the Tool requests a fresh list before retry because the replacement may already have succeeded. Prompt omission and read stamps are covered in `memory/prompt-block.md`.

## Mutation budgets

`_entries.py` normalizes supplied content to a single line by collapsing whitespace. Each entry must remain non-empty, UTF-8 encodable and at most 2,000 characters. Sum the entry text lengths before rendering. The `agent` scope allows 4,000 characters, `user` and `project` 3,000 each (`_definitions.py`).

For edits by text, the backend holds the same file lock through selection in `_matching.py` and the write. An exact duplicate add returns the existing entry. When an edit by id or text would change an entry into an existing exact match, remove the edited entry and keep the survivor before checking usage. Reject only growth past the character budget with `MemoryBudgetError` (a `MemoryError` carrying scope, resulting total and budget). A non-increasing edit can reduce an already over-budget file incrementally. The encoded cap still applies.

## Mutation log

For each changed file the backend logs one INFO line under the file lock. Include Agent, Project, scope, actor (`rpc`, `extension`, `tool` or default `internal`), resulting entry count and character delta. Never include entry text. A duplicate add or unchanged replacement produces no mutation log (`tests/core/memory/test_memory.py`). Revision storage and recovery follow `memory/history.md`.
