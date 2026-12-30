# Skill Loading

How Skill packages are scanned, parsed and checked: `SkillRegistry.load` and its scan roots, scoped registry caches and scan publication, the catalog text, SKILL.md frontmatter fallbacks, the vBot requirements metadata and diagnostics logging. Precedence, availability states and allowlist rules: `skills.md`.

## Scans and registry caches

Global scan order (user decision) is `<data_dir>/skills`, configured `skill_directories` in listed order, each loaded Extension's `skills/` folder in load order, then bundled `resources/skills/` (`core/skills/_global_scanning.py`, `test_global_skill_sources_follow_the_documented_precedence`). Extension packages contribute files only, with normal allowlist checks. Enabling, disabling or reloading Extensions refreshes the pool.

`SkillRegistry.for_project_team()` returns a view containing only packages from current Project sources. Chat uses it at Run start, for a Steer and for manual or automatic Compaction. The `skill` Tool, `chat.commands` autocomplete and `prompt.preview` use the same view for Team members. Disabling a Project package cannot hand its admitted name to a global or bundled replacement. The view stays separate from an owned Session's selection ceiling. Identity Agents and Temporary Agents keep the mixed pool even in a Project.

`runtime.py` owns scoped registries and cache publication. `_share_resolution.py` finds shared packages for loading and authoring and binds read guards. `_merge_access.py` checks the proposed successor against these same registries before a merge. Runtime wires the check to share and Automation changes in `core/runtime/_skill_merge.py`. `_global_scanning.py` owns global root ordering, policy exclusions and scans; `_inventory.py` owns manager inventory, package selection/disable and access projections, using the same runtime registry builders.

`SkillRegistry.load` applies package precedence and collects diagnostics through `_scanning.py`. Non-obvious behaviors: a scan root whose own path contains `SKILL.md` is a **package root** contributing exactly that package (how shared layers insert without scanning an owner's home); missing roots contribute nothing and one root's enumeration failure degrades to diagnostics without blocking startup; `environment` snapshots requirement-check inputs (defaults `os.environ`); `excluded_packages` (resolved Skill home, name) pairs skip exactly those packages before they claim their name, so a later root's same-named package loads, and keep them readable via `excluded_skills()` - runtime passes the Skill Policy's turned-off packages, editor loads omit them; `allowlist_exclusions` (Agent Skill Exclusions) instead keeps packages loaded and only narrows the allowlist grant.

Status and path-resolution failures follow the same diagnostic boundary as reads. An unavailable root does not abort later roots, and an unavailable package does not discard readable siblings. Only confirmed missing directories or documents disappear without a diagnostic. The same scan resolves source locations and policy exclusions. A failed resolution keeps its original path for inventory diagnostics only and prevents loading that source throughout the scan (`test_unreadable_skill_root_is_isolated`).

The scan trims surrounding whitespace from a `skill_directories` path as Settings does. A home expansion failure skips only that entry and logs the affected list index. Skill Policy and activation records keep the configured string as their location key. An entry that points directly to a package uses that configured directory as its disable location. Shared and individually scanned bundled packages retain their containing home.

Project and Identity registries skip disabled Project directories before names compete, including duplicates within a Source. The scan matches the directory as listed, before resolving links or reading the declared name. Project Skill Selection separately excludes names (`projects/resolution.md` -> Effective Capabilities). Names excluded there stay in the Project pool as inactive choices. Personal grants still apply to private and global layers, even if they scan the same directory. When a Project Source resolves to the same Skill home as a configured folder, its Skill Policy disables remove those packages from the Project pool too. The same `SkillScan` supplies the manager and the saved SSH catalog.

An Identity Agent with exclusions always resolves such a scoped registry; the per-(Project, Agent) cache entry is reused only while it carries the Agent's current `excluded_skills` and live share bindings, so `agent.update` or a hand edit of `agent.json` needs no explicit invalidation (`test_runtime_skills.py`).

Owner invalidation checks the grants used to build each cached registry, including grants whose owner is now archived. The `skill` Tool and Chat triggers use `SkillRegistry.read` for package content. A winning shared package rechecks both identities and the grant under the Agent lifecycle and policy locks through the read, including for registries retained by a Run.

Scoped Project/Agent scans publish only if no invalidation or credential refresh occurred during I/O; cache access and publication are synchronized without holding the lock during scans (`test_runtime_skill_cache_races.py`). Global and scoped scans share the same global root ordering and origin rules.

Project bundles also check the current Project's Skill configuration before reuse and publication: repository location, Sources, label and Skill selections. Source discovery by inventory or Project Context can persist a new selection without an RPC invalidation; the next live lookup refreshes both the Project bundle and Agent registries embedding it. A lookup checks its bound execution target before returning either a cached Project bundle or an Agent registry that embeds it. Unchanged configuration keeps cached package scans, and timestamp defaults on older records do not make a bundle stale.

`SkillRegistry.always_allowed` is scoped metadata. Each Identity registry grants the private winners of its scan except the Agent's `excluded_skills`. It also grants that scan's effective Project names, including those shadowed by private winners. Project Context reads those same Project names. A global, bundled or shared replacement needs its own allowlist grant even when a stale Project catalog or a disabled private Skill lists the same name. `SkillRegistry.allowlist_exclusions` holds the Identity Agent's `excluded_skills`. `filter_allowed`, `is_allowed` and the dependency checks of `availability_for` subtract it from the allowlist grant before adding `always_allowed` back (`test_skills.py`).

Shared layers are package roots inserted between the Project and global layers in sorted order (owner id, then Skill name), so first-found among same-named shared Skills is deterministic. Use the owning Agent's Skill home and the original package entry for activation and write resolution, never the resolved document's ancestors: a linked package must not redirect authoring or Skill History outside that home.

The scoped registry exposes the bundled `himalaya` package only if the Identity Agent whose Skills are in scope has an enabled Email Channel with full mailbox access. Registry views consult the ChannelService configuration snapshot on lookup, including registries held by an active Run. Package precedence and the normal Skill allowlist, exclusions, and owned-execution ceiling also apply. Human package inventory keeps the bundled entry manageable. Existing prompt epochs keep their pinned catalogs. The managed `VBOT_HIMALAYA_CONFIG` requirement counts as provided where the bundled package is visible. The Shell authorizes the managed configuration independently against the executing Agent.

`SkillScan` shares source discovery and parsed metadata within one operation, never across refreshes; scoped registry builds reuse its reads for their name sets and shared packages (the inventory's use: `skills/manager.md`). Below it, `skills.py::_PARSED_SKILL_FILES` (`_metadata.py`) keeps parsed `SKILL.md` files for the process, the one Skill cache that outlives a refresh: keyed by input path, reused only while the resolved path, device/inode, size and modification time are unchanged, holding only loadable packages whose modification time is at least 2 s old (a write within the same timestamp tick could otherwise hide), bounded, and handing every reader copies of the mutable fields. It memoizes parsing only, never directory listings, so added and removed packages show at the next scan (`test_unchanged_skill_files_are_parsed_once_per_process`). Resource discovery (`core/skills/skills.py::scan_skill_resources`) excludes generated/VCS directories, links (Windows junctions included) and internal install receipts.

`core.skills.resolve_package_resource(root, resource)` resolves a portable package-relative resource, refusing generated/internal paths and resolved escapes before the reader checks existence or content. It preserves confined redirects; read/paging errors remain with the Tool.

## Bundled scripts

Script-backed Skills expose paths and instructions on activation. Required binaries gate availability. An Agent can run a script via `bash` when allowed. The bundled `playwright-cli` Skill keeps setup optional so missing binaries do not hide the setup instructions. For Playwright updates or restoring the archived Browser Use Extension see `extensions/browser-use.md`.

Bundled paths belong to the server. A local `bash` call runs scripts there and produces server-side files the Agent must read or present explicitly. A Run targeting SSH uses the remote shell and environment, so never assume a server path exists on that host (`tools/shell.md`). Bundled Python scripts use the host's `python` from PATH. Keep syntax and standard-library use compatible with Python 3.9. The syntax lint cannot check library availability (`development/python-version.md` -> Older interpreters).

## Extension documentation

The global Skill scan composes the bundled `vbot-docs` package through `_documentation.py` into an immutable generation under `DataDirectoryLayout.skill_documentation` (`artifacts/skill-docs/`). Its base files remain bundled sources; a fixed reference points to the generated Extension index and the Extension-owned usage documents declared by manifests (`extensions/management.md`). Original installation files are never rewritten, and the ordinary Skill Tool and file-search paths read the generated files without a special protocol.

`PreparedGlobalSkills` carries the global registry and documentation generation together. During bootstrap a worker scans Skills alongside service construction. Before publishing the registry it compares the current generation with the freshly composed package, rebuilds changed or damaged files and removes stale generations; reloads retain older generations for readers that already have absolute paths. Runtime publishes the generation with the registry under its existing reload guard. Scoped registries and the human inventory reuse that published generation and never rebuild documentation themselves. An unchanged-catalog refresh still publishes when the documentation generation changed, including when a user package shadows `vbot-docs`.

Only `vbot-docs` is copied. The remaining bundled packages retain their installation paths and every bundled package retains its source identity, origin, disable policy, allowlist filtering and precedence. `_global_scanning.py` supplies explicit package roots for this bundled layer and maps policy exclusions to their containing homes. The assembled package is read-only to Skill authoring. A base-package or cache failure falls back to the original bundled source, with a diagnostic log, never to an older generated index; other Skills remain loadable.
The bundled `vbot-docs` Extension references each fit one `skill` Tool read (`tests/resources/skills/test_bundled_skills.py` reads each whole). Its `assets/extensions/` templates are recursively readable Skill resources, not Extension scan roots: the nested `workflow` Skill becomes separately discoverable only after its containing Extension is installed and loaded (`tests/core/extensions/test_examples.py`).

Access to this exact bundled `vbot-docs` package permits shell use of the vBot CLI under Permission Rules (`tools/shell.md` -> Permission Rules).

## Catalog rendering

Autocomplete offers available, allowed Skills under `$`. Slash commands take precedence over same-named Skills, so a shadowed Skill shortcut uses `$name` (`server/rpc/catalog_methods.py`). For trigger recognition and unknown names see `chat/request-building.md` -> Skills and prompt-cache stability.

A known but disallowed or unavailable Skill gives a System Reminder instead of activation, even with a dollar trigger. An unavailable Skill reports the reason (`core/chat/_skill_activation.py`, `tests/core/chat/test_chat_loop_skills.py::test_unmatched_skill_trigger_adds_one_reminder_instead_of_content`).

`core/skills/skills.py::format_skill_catalog_entries` renders prompt-facing metadata as origin headings with one `- name: description` line per Skill inside an `<available_skills>` boundary (`core/prompts/_formatting.py` wraps it for the `core:skills` block, `prompts.md`) - the same text as the `skill` Tool's no-argument list and the shape of the new-Skill System Reminder:

```text
<available_skills>
Bundled skills:
- weather: Get weather forecasts.
</available_skills>
```

- Skills group by **origin** (order: Bundled / Your global skills / Skills from project '<name>' / Your own skills; origin tags land at load from each scan root, project tags carry the display name). Originless registries render one "Skills" group.
- Each line holds only name and description (a multi-line description folds onto its line) - the catalog stays **path-free** as a prompt-economy presentation preference, not a hard routing rule. The explicit `project` Tool returns the loaded Project's Skills in its ordinary Result; afterwards the `skill` Tool resolves against that Project-aware registry while the pinned epoch catalog stays unchanged (see `tools/project.md`).
- Values are not escaped. The `core:skills` block follows `skill` Tool availability, also with an empty catalog: Skills can arrive mid-Session, so catalog contents do not gate it (`tests/core/prompts/test_prompts_tools_skills_extensions.py`). How to run scripts and read other package files is taught by each loaded Skill's `resource_files.guidance`, not by the block.
- The catalog includes only available+allowed Skills filtered against the same working-Project/private registry as live activation; `chat.commands` and `prompt.preview` resolve the Working Project of the named Session (`session_id`) or, without one, of a new Session (`working_project_id`; omitted: the Agent's default Project) (qualified Project Agents get no private layer), failing closed while preserving the saved reference; `chat.commands` offers no Skills for a Session whose Project no longer exists. `chat.commands`, requested whenever a Chat changes Agent address or the command catalog changes, resolves the Agent through `resolve_agent_async` and filters Skills on the catalog pool, never on the Event Loop (availability probes `PATH` for binary requirements). Its optional `session_id` (only with `agent_id`) resolves the Agent as that Session runs it, so a Librarian Session suggests the Skills of the Agent it maintains (`test_catalog_methods.py`).

## SKILL.md metadata

The catalog replaces lone UTF-16 surrogates introduced by YAML escapes in names and descriptions with U+FFFD, so its text can be persisted and sent as UTF-8. Recursive YAML values in ordinary metadata or compatibility remain loadable. If a catalog comparison reaches the recursion limit, the fresh scan replaces the cached catalog.

An indented `---` line inside a quoted, literal or folded YAML field stays in the field value. Outside those fields the document reader still accepts indented closing markers.

- Frontmatter prefers complete YAML (PyYAML) and degrades in staged fallbacks - BOM strip, re-quoting colon-space scalars, then top-level `key: value` extraction; without usable frontmatter the entire body is the Skill body. Missing name fills from the directory, missing description from the first body text line. Every fallback is a loadable warning, never a gate; name mismatches, overlong names, and trigger-unsafe characters also warn only - such a Skill loads but cannot be triggered via `/`/`$` (only explicit `skill` Tool argument). Two size warnings are likewise non-blocking and never cut anything (`skill_validator.py`, `test_skills.py::test_imperfect_metadata_loads_with_fallbacks_and_warnings`): a description over `MAX_SKILL_DESCRIPTION_LENGTH` (1024 characters, the Agent Skills specification limit; every catalog carries it in full), and stripped instructions over one page of `core/utils/text_pages.py` (50 KB or 2000 lines), which the `skill` Tool then returns in pages (`tools/skill.md`). The warnings reach the manager diagnostics and the `skill_manage` Result.
- YAML reads import `core/utils/yaml_loader.py::load_yaml` on demand. The file Tools use the same parser for syntax warnings and Project sources supply their strict unique-string-key constructor: libyaml's C scanner and parser with PyYAML's Python composer and constructor (equal values, `RecursionError` at the same depth). Front matter libyaml reads differently - tabs, a byte order mark after the start, tags, a comment right after a block scalar header, `?` in flow collections - and every document it fails on go to the pure-Python safe loader, which alone decides errors and therefore fallbacks and warnings (`tab-after-value` and `comment-after-block-scalar-header` cases of the test above). Without libyaml the pure loader reads everything.

## vBot requirements metadata

Requirement names containing a null character or a lone UTF-16 surrogate invalidate only the containing package before any platform binary lookup. Unknown keys use U+FFFD for lone surrogates in diagnostics.

For a package owned by an SSH Project, `binary` and `env` conditions describe that host (`core/skills/_ssh_requirements.py`). An explicit Project Skill scan checks executable resolution and nonempty exported variables in batches on one Bash or PowerShell connection with a shared 15-second timeout. Each response contains presence bits only. Missing requirements and unverified checks (connection failure, malformed reply, unsupported name) remain distinct. Required checks gate activation, optional ones report diagnostics, and every `skill` dependency uses its own package's host. Server credentials and PATH do not participate in SSH Project checks. No-argument catalog reads and the global Skill manager reuse observations for the matching source snapshot without contacting other hosts.

After a failed exchange, the next scoped Project Skill lookup after a 15-second cooldown retries with the same repository inputs if they still match. Passive inventory reads do not trigger this retry. A scan with no supported host checks does not schedule a retry.


vBot requirements live under `metadata.vbot.requirements` (never `compatibility`):

```yaml
metadata:
  vbot:
    requirements:
      all:
        - binary: git
        - any:
            - binary: gcc
            - binary: clang
        - any:
            - env: OPENAI_API_KEY
            - env: ANTHROPIC_API_KEY
      optional:
        - binary: jq
```

- `all` requires every child; `any` at least one; `optional` failures report without changing `available`. Cycle detection follows required dependency edges and compares package paths, so an inventoried shadowed package does not get confused with its active namesake.
- `env` checks a non-empty value in the snapshot environment (process env wins over the data-directory credential in the Secret Store). Names match case-insensitively on Windows (`os.name == "nt"`, where `os.environ` reports upper-cased names) and case-sensitively on POSIX (`core/skills/skills.py::_environment_key`, `test_skills.py`). For local execution every declared `env` leaf doubles as an activation-time Bash grant surfaced via `environment_access` (Tool activations as sibling field, internal contexts wrapped before instructions), listing names and per-call `bash.env_keys` - permanent Agent grants are the separate `tools.bash.allowed_env` source (see `tools/shell.md`).
- `binary` resolves via `shutil.which` against the snapshot PATH (the platform default when absent) - lookup, never shell execution. `skill` checks dependency loadable+available+allowed. An iterative depth-first walk reuses acyclic dependency results within each availability check or catalog filter. Each missing-requirement diagnostic expands a shared result once and still names every affected dependency. Cycles report their active path when they cause an unmet requirement. Malformed requirements, including recursive YAML requirement groups, make only that Skill invalid/non-loadable.

Server-owned requirements use an environment snapshot. SSH Project packages use bounded host presence checks (`skills/loading.md` -> vBot requirements metadata). Credential reload updates it in every cached registry at once, keeping held Run references and pinned catalogs; explicit Skill reload also refreshes environment and binary availability.

## Diagnostics

- Retain non-loadable directories as diagnostics (I/O failures, malformed requirements, duplicate names) so UI can explain them; YAML errors (including nesting beyond the parser's recursion limit and unconstructible scalar values such as invalid dates) and missing ordinary metadata use loadable fallbacks instead. The simple fallback ignores indented keys and block text, so nested metadata cannot replace top-level name or description. Unknown requirement keys, including YAML non-string keys, invalidate only their package rather than aborting the registry scan. Coverage: `test_imperfect_metadata_loads_with_fallbacks_and_warnings`.
- Metadata diagnostics log at `DEBUG` (`vbot.skills`) **once per process**, keyed by (path, warning) in a bounded `LoggedConditions` memory (a pair it forgot logs again), because registries reload on every project run/reload - only the log deduplicates; caller-facing diagnostics always carry every warning. For the same reason an unreadable or invalid policy file warns once per file version (modification time and size) and logs INFO once it is usable again (`SkillPolicyService`), and a stale shared entry warns once per owner or owner/Skill until it resolves (`SkillRuntime`), not once per receiver build.

## Owned selection views

`SkillRegistry.restricted_to(names)` returns a scoped view whose selection is a
hard ceiling after ordinary allowlists and private/Project always-allowed grants;
repeated restrictions intersect and `*` never widens an existing ceiling. Shared
registries are not mutated. Requirement/dependency checks use the same bounded
name set, while environment checks follow the source registry's current
credential snapshot. Chat retains this ceiling across owned descendants,
Compaction and explicit Project context changes; fresh `skill` Tool reads carry
it on `ToolContext.skill_ceiling`. Ordinary nonowned Sessions retain their
existing always-allowed behavior.
