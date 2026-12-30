# Settings sections

The contracts of individual Settings sections and paths: per-section update semantics and refusals, live effects per section, Task Model path rules, patch pruning of emptied containers, the `base` plumbing, Sub-Agent limits, and the installer's `defaults.agent` seed.

The Settings RPC projects each `settings.get` and `settings.catalog` from one validated document while holding the Settings mutation lock. Bulk Connection listings freeze only the saved enablement overrides for that listing. The installed-browser label for Settings is reused for up to three seconds. The next Settings request reads the file through the normal storage freshness checks.

The RPC supplies the Provider's `connection_default_enabled` or the Extension field's declared default to `setting_details` for dynamic paths. An explicit override wins, including `false`. A default never creates a stored override or enrolls a Connection. If the same patch withdraws an Extension Connection, the patch response uses the default captured during validation for that Connection only. Subsequent requests use the current registry.

The WebUI omits the timezone catalog with `include_timezones: false` on Settings reads and writes. The General page's Preferences panel reads `settings.timezones` when shown and shares one successful catalog for the page lifetime. Other Accessors and Extension Services receive the catalog by default. Both the catalog and server-side timezone validation use the server's IANA data.

## Raw values and credentials

`SETTINGS_FORMAT` uses version 1. Keep `core/storage/layout.py`, the installer seed and `scripts/fake-provider-settings.json` aligned with it. Raw `timezone` is an IANA name exposed at `server.timezone`. Without an override use the host zone or UTC if discovery fails.

Opaque Settings objects (Extension configs, Task Model options, and Custom Provider defaults, Model task-option facts and `wire` blocks) use `_json_settings.py` for recursive JSON validation, including finite numbers and at most 128 levels of nesting. Mutations reject invalid values before persistence. Runtime omits the affected record and strict reads and doctor diagnose the file.

Custom Provider records under `providers.custom` are secret-free. The `provider.custom_*` RPCs coordinate registry reload with credentials in the Secret Store (`providers/connections.md`). Web service keys use `settings.set_service_key` (`tools/web_search.md` -> External Dependencies).

## Live effects per section

For operational changes, `settings.patch` and `settings.update` log one INFO line with changed dotted paths and no values. `settings.update` also names newly enabled or disabled Extensions. Appearance-only changes are silent. `apply_settings_change` logs `Debug Mode enabled|disabled` when `debug.enabled` flips (`test_settings_changes_log_only_operational_changes`).

For restart-applied paths, compare the active value with the normalized next-start value. A stored port string denotes its integer port and a null upload limit denotes the shipped size. `configured_value` retains the raw spelling for inspection.

Live changes take effect on use or through the shared Runtime coordinator (`core/runtime/_settings.py`, `runtime.md`). OpenRouter routing is fixed per Run. Skill directory changes reload asynchronously to keep scans off the Event Loop. Changing Extension directories or enabling an Extension rebuilds dependent services, including Recall and Skills. When no rebuild is needed, Runtime deactivates only the disabled Extensions. A Recall backend change in the same save still needs its own refresh.

`keep_awake` toggles the power request. Application `timezone` updates Calendar and Cron. Changing `archive` wakes the retention sweep.

The Runtime attempts independent live effects after the atomic Settings write. The RPC reports a live failure and still publishes invalidations for the saved Settings and the effects that succeeded. A later save retries pending effects against the latest persisted values for the same Runtime incarnation; restarting loads the persisted values during startup. A temporarily unreadable Settings file keeps the last usable version, including a version this Runtime just committed.

`models.favorites` publishes `model_favorites` (`models/model-list.md` -> Favorites).

## Permission Profiles

`permission_profiles` maps custom profile names to rule sets. Full Access and Restricted come from `core/permissions/`. The permission RPCs use `StorageManager.update_permission_profiles` to replace or delete whole named definitions in one Settings transaction. A supplied base guards the entire named definition against concurrent edits. Other profiles and Settings keep their values. Generic Settings mutations expose no writable path for profiles.

`settings.values` returns complete custom definitions. The strict Settings loader and doctor reject invalid rules, including unknown parts that might restrict access. Tolerant reads omit an invalid named definition, so Agents selecting it cannot run while other profiles remain usable. The source file stays intact.

## Task Model paths

The `model_tasks["<task>"].fallbacks` path replaces the ordered list of complete target/options entries. Entries retain their own options across primary changes and reordering. Changing a Task Model target leaf resets prior options before explicit option edits. Unsetting that target removes the complete binding and overlaps every option edit for that task. An option named `target`, at any depth inside `options`, is an ordinary option. Unsetting it preserves its siblings. Task Model preparation validates and normalizes the changed entries, including fallback-only edits. An unchanged entry skips live catalog validation.

A stored binding with no target stays inactive. Doctor warns about it. Both Settings writes preserve it on unrelated edits, and conflict checks treat it as unbound. A patch to that binding must remove it, supply a valid target or replace the binding.

## Patch pruning

`StorageManager.patch_settings()` takes a strict raw document snapshot under the Settings lock, then gives the path patcher and optional runtime validator only the known Settings. The raw snapshot is used only to decide whether ancestors emptied by a leaf reset still own unknown fields: those containers remain for the writer to merge, while genuinely empty ancestors and empty opaque data are pruned. Explicit whole-object removal (including a Task Model target reset, which removes its binding) also removes that object's unknown fields; unknown siblings remain. Unsetting a missing field is a no-op. Section-update defaults and Task Model paths likewise retain containers for unknown-sibling preservation.

## Update sections

Update sections are sparse or full per their semantics; notable contracts:

- `appearance` updates are sparse. Omitted preferences retain their effective values. Unsupported languages fail public input validation with `invalid_request` for both section updates and path patches.
- `appearance.ui_layout` is a complete shared layout value. `null` means no shared selection (a client may offer an explicit local import), `{}` intentionally selects defaults. Arbitrary surface and contribution IDs and future per-surface fields survive unrelated writes. Setting this opaque value replaces it completely. Known `hidden`/`order` arrays and `replacements` mappings are optional and validated by `_ui_layout.py`, alongside finite JSON, nesting, entry-count and UTF-8 size bounds. Empty replacement values remain accepted as the legacy default-element sentinel, so local import is lossless. Section updates and path patches share these rules. Unsetting the path restores `null`.
- `extensions` replaces the entire section. Omitted `disabled` and `config` default to an empty list and object respectively, including when parsing `base`. Both section updates and patches reject Extension names with surrounding whitespace. Stored names still trim on read so disabled owners stay disabled. Each Extension reads config values live. Actual changes wake still-loaded owners through `on_config_change` (`extensions/management.md` -> Settings schemas and live values).
- When several stored `extensions.config` keys trim to one name, the last key in file order supplies the effective config. Settings writes preserve that order and the inactive entries. A field patch edits the winning object and retains it even when empty to keep the older config inactive. Removing that whole config by patch or section update requires resolving the colliding keys in `settings.json` first.
- `providers` sparsely updates OpenRouter routing or Claude Agent executable configuration while preserving Connection and Custom Provider state (Custom Providers have dedicated RPCs coordinating registry reload and write-only credentials). The executable path is cataloged under `providers.claude_agent.executable_path`; an empty value restores discovery. Transport behavior belongs to `providers/claude-agent.md`, routing to `providers/openrouter.md`.
- `recall.backend` defaults to `sqlite_fts` when absent and validates shape only here while membership resolves against the selectable `sqlite_fts`, `vector`, `hybrid` plus Extension backends at the server edge; canonical scan is only an internal fallback.
- `compaction.trigger` accepts either a pure `input_tokens` limit or a `context_ratio` with an optional `tokens` cap. The first limit reached triggers Compaction. Leaf defaults follow the selected Trigger or Strategy. For example, resetting `tokens` removes the optional cap for `context_ratio` and restores 100,000 for `input_tokens`. A field unused by that variant has no effective value or default, even if a stored leftover appears as `configured_value`. Raw validation warns about such fields and stored Policies ignore them (`normalize_compaction_policy(stored=True)`). Input stays strict, including the parts a `settings.patch` sets (`_check_patched_compaction`), and a `compaction` update writes the cleaned section.
- `local_models.context_windows` sparse-merges per key (`null` removes).
- `model_tasks` validates bindings against loaded Models/targets before persistence so generic mutation cannot bypass task validation. The catalog lists fallback paths only for tasks that support them (`model_tasks/fallbacks.md`).
- `live_assistant` updates are sparse. Global Live reads `agent_id` (empty by default) and `session_mode` (`fixed` by default, also `active` or `new`) at call start. Selecting an Agent through either public write path requires a user-owned Chat Agent under the Agent reference lock. See `runtime/agent-rename.md` for rename and deletion.
- `session_titles` reads live per first message; `session_titles.model` is a Model binding that `settings.update` checks against the loaded Models and their allowed Connections before persisting (`_validate_model_connections`, `server/rpc/settings_methods.py`).
- `speech.transcription_audio` uses the selected profile's format and sample rate for leaf resets and public path defaults. The custom profile falls back to the compatibility profile's values.
- The Librarian is a Built-in Agent with its own Model (`agent.md`). Stored `librarian.model` loads without error and is dropped on rewrite. `settings.update` refuses the retired field. `doctor config` warns and directs the operator to `vbot agent update librarian --model <provider/model>`.
- `permissions` holds `refuse_approvals` (default `false`): the default whether Sessions refuse approval requests without asking; a Session's own choice wins, and it does not reach Sub-Agent Runs (`../permissions/approvals.md` -> User decisions). `refuse_approvals_default(raw_settings)` reads it tolerantly at every Run.
- `server` holds `keep_awake` (default `false`), `resume_interrupted_runs` (default `true`, flat raw key `resume_interrupted_runs`, read by startup Auto-Resume; `../automation/auto-resume.md`), and `timezone` (`server.timezone`).
- `notifications` sparse-merges independent boolean switches, all defaulting to `true`. The section and public paths share `NOTIFICATION_DESCRIPTIONS` in `_rules.py`. The Windows tray application reads them through `settings.values`. They do not disable WebUI toasts.
- `web_search` and `web_fetch` load at call time. Web Fetch sparsely merges `provider` (direct/firecrawl/tavily/exa/parallel), `mode` (fallback/prefer) and `browser` (boolean, default true: the local browser fallback, `tools/web_fetch.md`), defaults to direct fetching, and keeps API keys outside Settings; configuration facts live in `core/fetch_config.py`.
- `archive.retention_days` updates sparsely and accepts integers from 1 to 3650 or `null`. Unset restores the default of 30 days. Set `null` to keep entries until manual purge. `settings.update` and raw validation explain both choices on invalid input. `settings.patch` uses generic type and bound errors. The archive reads the value per use (`archive.md` -> Retention).

## Sub-Agent limits

Sub-Agent limits are flat raw keys exposed as `subagents.*` paths: `max_subagent_depth` (default 2), `max_active_subagents` (default 10, the Sub-Agents of one Session working at the same time; its own only, not theirs) and `max_active_subagents_total` (default 50, Sub-Agents working at the same time across the app). `settings.update` writes all three together. The former `max_subagents_per_turn` and `subagent_timeout_minutes` were removed; stored values only warn as unknown keys, are left out on load and kept in the file by writes. How the limits refuse a `run`: `subagents/delegation.md` -> Limits.

## `base` plumbing

The `base` contract is in `../settings.md` -> `base`. `settings.update` parses it with `parse_settings_update_base`; for `task_model.update` it is `{"model_tasks": {...}}`, where a binding with an empty target means unbound. Inside the write transaction (`StorageManager.update_settings_sections`, which `update_model_task_settings` uses) `stale_setting_paths` (`core/settings/updates.py`) compares effective values (`build_effective_settings`) leaf by leaf. `appearance.ui_layout` is one atomic leaf even when both sides are objects: stale writes conflict on the whole layout, including changes to different surfaces. JSON booleans remain distinct from numbers, including inside opaque objects and lists; numerically equal integer and floating-point values still compare equal. The shared `settings_values_equal` (`core/settings/_json_settings.py`, exported by Settings) keeps the same comparison in Task Model update validation, Runtime config/binding effects, and RPC change logs. `task_model.update` validates each binding that differs from the stored one, so a caller sends only the bindings it changed. Tests: `test_section_update_with_base_refuses_only_changes_over_newer_values`, `test_update_based_on_stale_values_is_refused_without_effects`. Storage logs a conflict once at DEBUG. The RPC dispatcher adds no WARNING for this code. Validation runs before the comparison. WebUI editors send `base` (`webui/autosave.md` -> Concurrent writers); `vbot extensions enable|disable` send it and retry (`cli/system-commands.md` -> Extensions).

## Unusable settings file

Only a missing directory entry allows both readers to assume empty Settings. A dangling `settings.json` link is a read error. Storage keeps its last loaded Settings when available, and strict archive retention pauses new purges (`archive/purge-and-retention.md`).

A `settings.json` that cannot be used at all (syntax, root shape, `format_version`) falls back to defaults, but `unusable_settings_fallback` (`core/settings/validation.py`) keeps `defaults.agent.permission_rules` as the invalid marker when its bytes mention `permission_rules` (literal or JSON-escaped ASCII in UTF-8, UTF-16 or UTF-32) or it cannot be read before the first load, to avoid silently replacing a possible restriction with the shipped default. Storage logs that inheriting Agents do not run until it is repaired (`../settings.md` -> Where Settings Code Lives).

## `defaults.agent`

`AgentStore` baking, creation templates and the resolver consume typed `AgentDefaults` (`../settings.md` -> Where Settings Code Lives). Fallback chains require strings that remain non-empty after trimming, no duplicates and at most `MAX_FALLBACK_MODELS` entries. Raw diagnostics enforce these rules. Tolerant reads omit invalid defaults before baking, and baking validates every applied default again.

- `shipped_agent_default` supplies `SHIPPED_AGENT_TOOLS`, all Skills, the `restricted` profile's Permission Rules and thinking effort `"medium"` when unset. The effort is a user decision (2026-12-06). No tier resolves to the retired Provider default `""` and writes reject it.
- `build_effective_settings` uses `effective_agent_defaults` for `settings.get`, `settings.values` and `base` comparisons without storing the shipped values as overrides.
- `tool_access` and `allowed_skills` are creation templates only. They are stamped into new Identity Agents and Swarm profiles and never live-inherited (user decision 2026-12-06). A `tool_access` default refuses `granted`.
- `core/tools/tool_loading.py` defines `tool_loading` for defaults, Agents and Project overrides (`agent/configuration.md` -> `tool_loading`). `{}` removes the override.
- An unknown part of `permission_rules` can restrict access, so treat it as invalid (`permissions.md`). Keep the invalid marker even if other defaults are invalid. Baking skips it and Agents that inherit any part of those rules refuse to run (`AgentResolutionError`). For failure of the whole document see Unusable settings file.

## Installer seed of `defaults.agent`

The installer (`cli/application/install.py`, `FRESH_AGENT_DEFAULTS`) seeds the `settings.json` of a data directory it creates with thinking effort "high" only and leaves temperature and top_p unset, so Chat sends neither and the Provider's own default applies (`chat/run-execution.md` -> Model and Connection resolution). Install-time seed only - existing instances keep their configured default; the runtime fallback when `settings.json` sets no effort is `SHIPPED_THINKING_EFFORT` ("medium", `defaults.agent` above).
