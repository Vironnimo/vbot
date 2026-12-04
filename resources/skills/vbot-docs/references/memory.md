# Memory

Personal Memory belongs to an Identity Agent. Shared Project Memory belongs to the registered Project and is available to Agents working there when both the Agent and the Project enable it.

```bash
vbot memory list <agent-id> [--scope agent|user]
vbot memory add <agent-id> [--scope agent|user] (--content <text> | --file <path>)
vbot memory replace <agent-id> [--scope agent|user] <entry-id> (--content <text> | --file <path>)
vbot memory remove <agent-id> [--scope agent|user] <entry-id>
vbot memory history <agent-id> [--scope agent|user] [--limit <n>] [--before <revision> | --before-position <row>] [--all]
vbot memory show <agent-id> <revision>
vbot memory diff <agent-id> <from-revision> [<to-revision>]
vbot memory revert <agent-id> <revision>...
```

For personal Memory, take the Agent id from `vbot agent list`. To manage shared Memory with any of these commands, use the id from `vbot project list` instead and add `--project`. This selects scope `project` for both reads and writes.

```bash
vbot memory list <project-id> --project
vbot memory add <project-id> --project --content "<fact shared across this Project>"
vbot memory history <project-id> --project
```

- For personal writes, `--scope` defaults to `agent`; `list` shows both scopes unless `--scope` names one. User-scope entries hold durable facts about the user, agent-scope entries stable facts about the environment and conventions.
- `list` prints entry positions within each scope. Use the current position for `replace` or `remove`: removing an entry shifts later positions down.
- A recorded change prints its revision and a `Next:` command to inspect it on the same server. If an Agent or Project has been recreated with the same id, its revision numbers start over. Use its current history to identify the change before reverting it.
- Write short, declarative facts, not Session history or scratch notes. Replace an entry instead of adding one that overlaps it.

## History and restoring

Each Memory owner has its own numbered revisions. They record changes by the `memory` Tool with the originating Session and Run, changes by these commands, and edits to the owner's Memory files detected the next time Memory is used. The first revision holds the entries that existed when the history started.

- `history` lists revisions newest first with their UTC time, scope, who made the change and each changed entry: `+` added, `-` removed, `~` old text followed by `->` new text. Follow `Next:` for older revisions or add `--all` to read the complete history for that selection.
- If an older history has irregular revision numbers, follow the row position in `Next:`. A revision number marked as a duplicate cannot identify a single revision for `show`, `diff` or `revert`.
- `show` prints the selected owner's entries as they were after one revision. `diff` shows what changed from one revision to another, or to the current entries when the second revision is omitted.
- To restore removed or changed entries, `revert` the revisions that made those changes. Only their changes are taken back; everything changed since stays. Name several revisions to take them back together.
- A revert changes all named revisions or nothing. When a later revision changed the same entry again, nothing changes and the output names that later revision: revert it together with the first one, or set the entry directly with `add` or `replace`.
- A revert is itself a revision and can be reverted. The first revision cannot be reverted. The revert output lists the entries it changed and the resulting counts.
