# Block Editing and Preview

The manager's block-edit facade behind the `prompt.*` RPCs (block text, layout, `user:` blocks, scopes) and `prompt.preview`. This facade is the only prompt-edit surface; there is no fragment-edit facade.

## Block-edit facade

Layouts and text overrides persist across builds. `SystemPromptManager` ignores an Agent's scope when `custom_system_prompt_enabled` is false. An empty layout restores bundled defaults from `resources/prompts/layout.json`, just like a missing layout. A broken layout uses those defaults during assembly until repaired or reset. Disabling all blocks requires explicit `enabled: false` entries. Custom blocks use `user:<slug>` and the `always` owner.

A block id's Source prefix before the first colon (`core`, `tool`, `extension`, `user`, `memory`; `BLOCK_NAMESPACES`) names the folder of its text override, `blocks/<namespace>/<slug>.md`; the colon never reaches the path. A saved Block Layout entry is `{id, enabled, source}`, `source` optional (`storage/prompt-files.md` -> Block persistence).

`list_scopes()` reports each custom-prompt Agent scope with `has_customizations` (saved layout or any override) so the editor can confirm before disabling custom prompts. `list_blocks(scope)` gives static metadata in layout order including effective text, `is_modified`, and inheritance layer for editable blocks - owner-active status deliberately excluded (preview's job). `update_block` accepts overrides on editable blocks only (data/dynamic reject); `reset_block` drops to inherited/default (a `user:` block has no default - delete instead). `set_layout` prunes contributor-gone ids and appends live custom blocks omitted by a stale editor. `reset_layout` restores the bundled order and enablement, then appends the scope's custom blocks in their current relative order with their existing enablement. Text overrides stay intact. A configuration backup captures custom block edits as a unit, with the layout and override taken on the same side of the edit. `create_block`/`remove_block` manage `user:<slug>` blocks only - core/tool/extension blocks toggle off, never delete. `create_block` rejects a slug that matches an existing `user:` block case-insensitively on every platform (`PromptError`), because the override file is named after the slug and a case-insensitive filesystem would give both spellings one file; a slug must also pass the reserved-name rule (PROJECT.md -> Object IDs). A layout that already holds case variants keeps every entry (never pruned or rewritten), see `storage.md` for how their files behave.

`prompt.set_layout` returns the persisted layout and `catalog_changed`, which compares the submitted ids to all live block ids. New contributions can appear in `prompt.list` without a saved layout entry.

Every `prompt.*` handler does its catalog, scope, Agent, and Skill work on the `prompt-rpc` worker pool, never on the Event Loop; that includes `prompt.preview`'s scope validation, which reads the Agent for an Agent scope. Coverage: `tests/server/rpc/test_operations_methods.py`.

RPC error split: block edit/layout/preview validation maps `PromptError` -> `invalid_request`; assembly/storage/runtime failures during preview use the normal domain-error path.

## Preview

`prompt.preview` returns rendered `text`, token counts including the Tool-definition footprint (corrected by the Agent's Model input estimate factor, `chat/usage.md` -> One Context rule), and `estimated`. Chat supplies one routed `ToolListing` for the prompt and counts. Only definitions sent with the prompt contribute to `tool_tokens` and `tool_count`. On-demand Tools and apps count in `tokens` through the `tool:load_tools` block (`prompts/contributed-blocks.md`). Optional boolean `include_tools` adds callable Tool definitions with individual token estimates, marking ordinary On-demand Tools with `on_demand: true`. App management definitions and deferred Tools remain excluded.

Optional boolean `include_blocks` adds `blocks` from the same assembly as `text`. Each entry records its id, owner, enabled and active states, rendered text and inclusion. Inspection also renders disabled blocks with active owners, so only entries marked `included` contribute to the combined prompt (`prompts/contributed-blocks.md`). Use this response to inspect generated content. The static `prompt.list` supplies text only for editable blocks.

Preview uses the live manager (current registries, extensions, layout, overrides), renders the Working Project frame prospectively without persisting a snapshot, uses no Session pins and therefore no Session-scoped Tools: an optional `session_id` applies only that Session's Agent overrides and Working Project, and `working_project_id` (without `session_id`) names the Project a new Session would work in (omitted: the Agent's default Project; `null`: the Workspace); no scope shows the Agent's baseline, `scope: {type: "default"}` previews the default scope.
