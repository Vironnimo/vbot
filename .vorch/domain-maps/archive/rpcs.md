# Archive: RPCs

The CLI (`cli/archive-commands.md`) and Settings -> Archive (`webui/archive.md`) use these RPCs. Delete dialogs also offer permanent removal. The server handles the Project Agent landing after Session deletion.

`server/rpc/archive_methods.py` handles archive RPCs. `tests/server/rpc/test_archive_methods.py` covers pagination, restore refusals, confirmed purges and permanent delete outcomes.

## Read and restore

`archive.list` filters by kind, Agent and Project. An `agent@project` address sets the Project too. Pass the returned `next_cursor` object unchanged (limit 1-200, default 50). Titles, member counts and eligibility for a new target id (`accepts_target_id`) come from the same snapshot. `session_count` includes every member. `review_fork_count` counts only reviews of other members. Use `origin` and `may_hold_user_folders` when explaining deletion eligibility. Listing uses cheap restore checks, so `restorable` and `not_restorable_reason` do not replace the full preflight (`archive/operations.md` -> Reads).

`archive.show` adds members with `review_fork` flags in immutable order (`session_offset` starts at 0, `session_limit` 1-500, default 100), recorded trees with `user_folder` marks, details such as an external Workspace's absolute `details.workspace.path` and the full `restore` check (`possible`, `target_id`, blockers and warnings). Both reads report `retention_unknown` with null `retention_days` and `purge_at` when the period cannot be read.

Agent group entries expose `private_agents: [{agent_id, name}]` in list/show, empty for other entries and for invalid member metadata. `agent.delete` adds `private_agent_ids`, and `archive.restore` includes them in its `restored` Agent result. A group refusal identifies its blocking member in `agent_in_use`/`agent_busy` `data.agent_id`. Only the last Chat Agent is protected by the minimum-one delete rule; Helpers and Private Agents remain deletable.

For an archived Session entry, `archive.show` also returns top-level `restores_access` when it can determine whether any member would resume with a Session rule set or Permission Profile, a Permission Ceiling, approval-based Session Grants (GLOSSARY -> Session Grant) or granted read folders. It reads all member generations even when `session_limit` shows only the first. Model and effort overrides alone yield false. An absent field means the result does not establish a restore without access changes. Session-bound Agent Secrets and passed grants are withdrawn on archive and never recreated on restore.

`archive.restore` accepts an entry id and optional target id under the Agent lifecycle guard. It returns the restored id or Session address, `grant_agent_ids` and warnings. It publishes an invalidation for Agents, Projects plus Agents, or the restored Session scope.

## Refusals

`server/rpc/error_mapping.py` maps the ledger and service errors. Read `data` before deciding whether to retry:

- `archive_entry_not_found` lists the missing `entry_ids`.
- `archive_entry_busy` names the entry and state. A restore check or named purge can supply a message and, for an interrupted restore, the path and problem.
- `archive_restore_conflict` gives the entry id, kind and conflicts with `fix: "target_id"`. Retry under another id.
- `archive_not_restorable` names the entry and its blockers. Restore problems include a code, message and supporting facts.

## Purge and permanent delete

`archive.purge` accepts exactly one of `entry_ids` (1-100), `all: true` with optional list filters, or a confirmation token. Distinguish completed `purged` entries from `pending` ones whose deletion continues automatically. A `skipped` entry has not been deleted. Inspect its state and reason before retrying. `gone` means another operation restored or deleted it first. `kept` protects possible user folders from bulk deletion. See `archive/purge-and-retention.md` -> Purge outcomes for reasons.

`agent.delete`, `project.rm` and `session.delete` always return `archive_entry_id`, `purged`, `purge_pending` and `purge_reason`. With `permanent: true` the purge is separate and cannot fail the delete. The reason is null without permanent deletion or after successful purge. Otherwise inspect the pending or skipped reason, including `busy` or `gone` (`archive/purge-and-retention.md` -> Permanent delete). Agent and Project deletes include a Session count. An Agent's `external_workspace` gives the absolute path left in place. The CLI reads these deletes, `archive.restore` and `archive.purge` without a response deadline (`cli/server-access.md` -> RPC responses and failures).

## Bulk confirmation

`archive.purge_preview` accepts the same filters as `archive.list` and returns `{count, kept, confirmation_token}`. The token is null when `count` is zero. Submit the token by itself to `archive.purge`. This form and the preview are accessor-only. Unknown, expired, evicted or used tokens return `archive_purge_confirmation_expired`. A match set beyond the preview limit returns `archive_purge_confirmation_limit`. The existing live-filter form applies the filters at execution time. See `archive/purge-and-retention.md` -> Bulk delete confirmation.
