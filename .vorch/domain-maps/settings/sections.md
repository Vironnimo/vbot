# Settings sections

The contracts of individual Settings sections and paths: per-section update semantics and refusals, live effects per section, Task Model path rules, patch pruning of emptied containers, the `base` plumbing, Sub-Agent limits, and the installer's `defaults.agent` seed.


The Settings RPC projects each `settings.get` and `settings.catalog` from one validated document while holding the Settings mutation lock. Bulk Connection listings freeze only the saved enablement overrides for that listing. The installed-browser label for Settings is reused for up to three seconds. The next Settings request reads the file through the normal storage freshness checks.

## Live effects per section

Live side effects come either from read-at-use accessors or from the shared Runtime Settings coordinator (`core/runtime/_settings.py`, `runtime.md`) used by both mutation surfaces: OpenRouter routing snapshots per Run, Skills directories reload, Recall reloads backend, Extension directories rebuild, disabled-set applies surgically, `keep_awake` toggles power request, application `timezone` updates Calendar and Cron, a changed `archive` section wakes the archive's retention sweep.

The Runtime attempts independent live effects after the atomic Settings write. The RPC reports a live failure and still publishes invalidations for the saved Settings and the effects that succeeded. A later save retries pending effects against the latest persisted values for the same Runtime incarnation; restarting loads the persisted values during startup. A temporarily unreadable Settings file keeps the last usable version, including a version this Runtime just committed.

`models.favorites` publishes `model_favorites` (`models/model-list.md` -> Favorites).

## Permission Profiles

`permission_profiles` maps custom profile names to rule sets. Full Access and Restricted come from `core/permissions/`. The permission RPCs use `StorageManager.update_permission_profiles` to replace or delete whole named definitions in one Settings transaction. A supplied base guards the entire named definition against concurrent edits. Other profiles and Settings keep their values. Generic Settings mutations expose no writable path for profiles.

`settings.values` returns complete custom definitions. The strict Settings loader and doctor reject invalid rules, including unknown parts that might restrict access. Tolerant reads omit an invalid named definition, so Agents selecting it cannot run while other profiles remain usable. The source file stays intact.

## Task Model paths

The `model_tasks["<task>"].fallbacks` path replaces the ordered list of complete target/options entries; entries retain their own options across primary changes and reordering. Changing a Task Model target leaf resets prior options before explicit option edits; unsetting that target removes the complete binding and overlaps every option edit for that task. An option named `target`, at any depth inside `options`, is an ordinary option: unsetting it preserves its siblings. Task Model preparation validates and normalizes the changed entries, including fallback-only edits. An unchanged entry skips live catalog validation. A stored binding with no target stays inactive. Doctor warns about it, and a path patch can remove it, supply a valid target, or replace the binding.

## Patch pruning

`StorageManager.patch_settings()` takes a strict raw document snapshot under the Settings lock, then gives the path patcher and optional runtime validator only the known Settings. The raw snapshot is used only to decide whether ancestors emptied by a leaf reset still own unknown fields: those containers remain for the writer to merge, while genuinely empty ancestors and empty opaque data are pruned. Explicit whole-object removal (including a Task Model target reset, which removes its binding) also removes that object's unknown fields; unknown siblings remain. Unsetting a missing field is a no-op. Section-update defaults and Task Model paths likewise retain containers for unknown-sibling preservation.

## Update sections

Update sections are sparse or full per their semantics; notable contracts:

- `appearance` updates are sparse: omitted language/display/layout preferences retain their effective values. `appearance.ui_layout` is a complete shared layout value: `null` means no shared selection (a client may offer an explicit local import), `{}` intentionally selects defaults. Arbitrary surface and contribution IDs and future per-surface fields survive unrelated writes; setting this opaque value replaces it completely. Known `hidden`/`order` arrays and `replacements` mappings are optional and validated by `_ui_layout.py`, alongside finite JSON, nesting, entry-count and UTF-8 size bounds. Empty replacement values remain accepted as the legacy default-element sentinel, so local import is lossless. Section updates and path patches share these rules; unsetting the path restores `null`.
- `extensions` is a **full-replace** write whose disabled-delta routes enable through the full rebuild and disable through surgical deactivation, with config values applying live via each Extension's reader and actual config changes waking still-loaded owners through `on_config_change` (`extensions/management.md` -> Settings schemas and live values).
- `providers` sparsely updates OpenRouter routing or Claude Agent executable configuration while preserving Connection and Custom Provider state (Custom Providers have dedicated RPCs coordinating registry reload and write-only credentials). The executable path is cataloged under `providers.claude_agent.executable_path`; an empty value restores discovery. Transport behavior belongs to `providers/claude-agent.md`, routing to `providers/openrouter.md`.
- `recall.backend` defaults to `sqlite_fts` when absent and validates shape only here while membership resolves against the selectable `sqlite_fts`, `vector`, `hybrid` plus Extension backends at the server edge; canonical scan is only an internal fallback.
- `compaction.trigger` accepts either a pure `input_tokens` limit or a `context_ratio` with an optional `tokens` cap, where ratio and cap combine rather than replace one another. A stored Policy (`settings.json` read by `build_effective_settings`, `load_compaction_settings` and the `compaction` update, and every Policy `effective_compaction_policy` resolves) ignores a field its Trigger or Strategy type does not use, which raw validation only warns about (`normalize_compaction_policy(stored=True)`); input stays strict, including the parts a `settings.patch` sets (`_check_patched_compaction`), and a `compaction` update writes the cleaned section.
- `local_models.context_windows` sparse-merges per key (`null` removes).
- `model_tasks` validates bindings against loaded Models/targets before persistence so generic mutation cannot bypass task validation.
- `session_titles` reads live per first message; `session_titles.model` is a Model binding that `settings.update` checks against the loaded Models and their allowed Connections before persisting (`_validate_model_connections`, `server/rpc/settings_methods.py`).
- `librarian` holds `enabled`, `interval_days`, `archive_after_days` and `consolidate`, and the Librarian's Model is the built-in Librarian Agent's own (`agent.md`): an earlier vBot's `librarian.model` loads without error and is dropped by the next `librarian` write, `settings.update` refuses it (`unsupported librarian settings: model`), and `doctor config` warns `no longer used: the Librarian is an Agent with its own Model now; set it with: vbot agent update librarian --model <provider/model>`.
- `notifications` sparse-merges independent boolean switches (`approval_required` for pending operator decisions, `run_completed`, `run_failed`, `automation_failed` for failed Cron jobs, `update_result`, `update_available` for a newer published version, `server_stopped`, `extension_notification`), all defaulting to `true` - the server only stores them, the Windows tray application reads them through `settings.values`. They do not disable WebUI toasts.
- `web_search` and `web_fetch` load at call time. Web Fetch sparsely merges `provider` (direct/firecrawl/tavily/exa/parallel), `mode` (fallback/prefer) and `browser` (boolean, default true: the local browser fallback, `tools/web_fetch.md`), defaults to direct fetching, and keeps API keys outside Settings; configuration facts live in `core/fetch_config.py`.
- `archive.retention_days` (sparse) is an integer 1-3650 or `null`, default 30: `null` keeps archive entries until they are purged by hand, while unsetting the path restores 30; `settings.update` and raw-file validation refuse other values with `... must be an integer from 1 to 3650, or null to keep archived items until they are deleted`, `settings.patch` with its generic bound and type messages. The archive reads it per use, and a change wakes the retention sweep (`archive.md` -> Retention).

## Sub-Agent limits

Sub-Agent limits are flat raw keys exposed as `subagents.*` paths: `max_subagent_depth` (default 2), `max_active_subagents` (default 10, the Sub-Agents of one Session working at the same time; its own only, not theirs) and `max_active_subagents_total` (default 50, Sub-Agents working at the same time across the app). `settings.update` writes all three together. The former `max_subagents_per_turn` and `subagent_timeout_minutes` were removed; stored values only warn as unknown keys, are left out on load and kept in the file by writes. How the limits refuse a `run`: `subagents/delegation.md` -> Limits.

## `base` plumbing

The `base` contract itself is in `settings.md` -> Public surface. `settings.update` parses it with `parse_settings_update_base`; for `task_model.update` it is `{"model_tasks": {...}}`, where a binding with an empty target means unbound. Inside the write transaction (`StorageManager.update_settings_sections`, which `update_model_task_settings` uses) `stale_setting_paths` (`core/settings/updates.py`) compares effective values (`build_effective_settings`) leaf by leaf. `appearance.ui_layout` is one atomic leaf even when both sides are objects: stale writes conflict on the whole layout, including changes to different surfaces. JSON booleans remain distinct from numbers, including inside opaque objects and lists; numerically equal integer and floating-point values still compare equal. The shared `settings_values_equal` (`core/settings/_json_settings.py`, exported by Settings) keeps the same comparison in Task Model update validation, Runtime config/binding effects, and RPC change logs. `task_model.update` validates each binding that differs from the stored one, so a caller sends only the bindings it changed. Tests: `test_section_update_with_base_refuses_only_changes_over_newer_values`, `test_update_based_on_stale_values_is_refused_without_effects`.

## Unusable settings file

A `settings.json` that cannot be used at all (syntax, root shape, `format_version`) falls back to defaults, but `unusable_settings_fallback` (`core/settings/validation.py`) keeps `defaults.agent.permission_rules` as the invalid marker when its bytes mention `permission_rules` (literal or JSON-escaped ASCII in UTF-8, UTF-16 or UTF-32) or it cannot be read before the first load, because dropping unreadable default rules would give every inheriting Agent full access; storage logs that inheriting Agents do not run until it is repaired (`../settings.md` -> Where Settings Code Lives).

## Installer seed of `defaults.agent`

The installer (`cli/application/install.py`, `FRESH_AGENT_DEFAULTS`) seeds the `settings.json` of a data directory it creates with thinking effort "high" only and leaves temperature and top_p unset, so Chat sends neither and the Provider's own default applies (`chat/run-execution.md` -> Model and Connection resolution). Install-time seed only - existing instances keep their configured default until it is cleared; this is not a runtime fallback.
