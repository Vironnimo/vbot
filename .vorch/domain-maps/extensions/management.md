# Extension Management

Read this reference only for Extension discovery, manifests (including `config_documents` validators), records, settings schemas, secrets, visibility, lifecycle, enable/disable, or full reload work, or for what each `API_VERSION` added. Capability semantics live in `extensions/capabilities.md`.

## Discoverable shapes and manifests

Each scan root accepts immediate `.py` files and directories with an Extension entry point. Import names live under the synthetic `vbot_ext` package; both directory entry points (`__init__.py` and `extension.py`) support relative sibling imports. Identity is the file stem or directory name; the optional directory manifest enriches display metadata but never replaces filesystem identity.

`ExtensionRegistry.aload`, used by live full reload, runs discovery and manifest reads on the dedicated single-worker `extension-load` pool. Both loaders run each Python import and synchronous `register(api)` together on a daemon thread with a 10-second deadline. Synchronous registration has no running Event Loop. A stalled owner fails in the unpublished registry. Repeated loads skip that owner while its prior import or registration is still running. A late return cannot publish declarations, and any unstarted coroutine it returns is closed. Once the old work finishes, reload can pick up the repaired Extension. Async `register(api)` bodies, including coroutines returned by synchronous registration, run one at a time on the serving loop with a hard 10-second deadline. A timeout marks only that Extension as failed and detaches the cancellation request, so cancellation-resistant registration no longer gates the load. After registration, page paths resolve on the loader worker; declarations and page routing publish together on the serving loop without another await. The synchronous `ExtensionRegistry.load` (initial Runtime bootstrap, tests and tooling) runs async registration on a private Event Loop. Its owner remains busy until that loop has also drained the tasks created during registration.

A registration that cancels itself, or an import or registration that calls `sys.exit()`, fails only its Extension. Cancelling a loader waiting for worker admission starts no scan. Cancelling an admitted scan waits for the worker to settle, then closes its unstarted registration coroutines without publishing the registry. During async registration, loader cancellation requests cancellation of its active registration and closes registrations that have not started; later failures from detached registration work remain observable in the Extension log. Runtime's mutation boundary still finishes an admitted reload before propagating its caller's cancellation.

`settings.extension_directories` is the only configurable extra-root list. Settings rejects a malformed list. Runtime and doctor use the same normalized roots, treating `null` as empty, trimming spaces, expanding `~` and preserving configured order before the fixed bundled root. Startup and live changes use the same trimmed, deduplicated disabled names as the Settings catalog.

`ExtensionRecord` retains every discovered result in load order: identity and paths, `status`, load `error`, optional manifest, collected declarations, non-fatal `capability_errors`, and `overridden_by` for shadowed copies. `records()` includes all statuses; `diagnostics()` includes only failed records.

Discovery resolves names before reading manifests or importing code. If a module and a package in the first matching root claim the same name, one `failed` record (or `disabled` if configured) lists both entry paths. Doctor reports the same conflict and skips that owner's validators. Keeping one copy and reloading restores eligibility under the existing identity. If an unreadable path makes the conflict uncertain, the diagnostic asks the operator to restore access and reload. All copies in later roots remain `overridden`. An unambiguous disabled owner reads its manifest without import and retains the disabled status even when its metadata is invalid.

A missing `extension.json` is optional; an unavailable or unreadable manifest fails its Extension before import, so its API-version requirement cannot disappear on an I/O failure.

`ExtensionManifest.documentation` retains the manifest's optional `documentation` list as immutable `ExtensionDocumentation` declarations. Each entry names one usage document with its title and when-to-read description. Paths are portable Extension-root-relative Markdown paths; traversal, absolute or Windows-reserved components and case-insensitive duplicate paths fail manifest validation. Manifest text must be encodable as UTF-8, including decoded JSON escapes, so one malformed label cannot break the composed index. Declaration parsing performs no document reads: the Skill composer owns source availability, link containment and UTF-8 validation (`skills/loading.md`). Valid metadata survives import, registration, entry-point and newer-API failures, keeping setup and recovery instructions discoverable. These declarations describe documentation, not Extension Skills, and never import code to read a disabled Extension's help. Coverage: `tests/core/extensions/test_loader.py`.

## API versions

- v48: asynchronous credential writes with an optional expected value through the owner-bound host (`extensions/host.md` -> Credentials). `api.register_provider` also rejects invalid OAuth Provider and Connection id pairs and collisions in the original hyphenated key space, such as `a-b:c` and `a:b-c` (`providers/connections.md`).
- v47: `ui.writable-session-chats` supports host-composed input and draft resolution for opted-in owner-managed Sessions. Private Tools can require explicit binding grants. Identity bindings can suppress personal Memory. Management operations can require an operator. Exported Services can request the verified caller name (`extensions/host.md`, `agent/temporary-agents.md`, Managed operations and live catalogs below).
- v46: Calendar reads distinguish personal point reminders from appointments. Automation results report exact reminder conversion eligibility, and the `automation.convert_to_reminder` Service converts an eligible job in place.
- v45: the application Services for scheduling use `automation.*`. Extension callers of `cron.*`, `input.*` or `bootstrap.*` must switch to this group. Program and startup Automations may only be configured by operators.

- v44: Tool batches have independent capacity. Extension code that constructs SDK `Tool` objects must omit the removed `execution_slot_required` argument and pass later optional fields by keyword.
- v43: Extensions can declare Tools that require a local working directory (`extensions/capabilities.md`).
- v42: the `agent_defaults` entry for Tool access and Skills in the host catalog (`extensions/host.md`).
- v41: owner-bound protected Extension data (see `extensions/databases.md`), registration-checked Computer routing (see `extensions/host.md`), and `write_profile_assignment` for Extension-owned Permission Profile assignments.
- v40: named participant and group Permission Profiles, opt-in Agent defaults and profile names in the host catalog (`agent/temporary-agents.md`).
- v39: owned identity profiles, catalog ownership metadata and incarnation-bound Agent editing inside an Extension page (`extensions/host.md`, `webui/extension-pages.md`).
- v38: Extension pages can register clickable references in an embedded Session (see `webui/extension-pages.md` -> Capabilities).
- v37: `ui.session-chats` for host-rendered participant Session views, the shared App Agent and user-started chats with owner-registered specialist profiles (`webui/extension-pages.md`, `extensions/host.md`).

- v35: Extension pages can open the Identity Agent editor with `client.openAgent(agentId)` (`webui/extension-pages.md`).
- v34: owner-scoped revisioned execution Usage changes, with ledger continuity and exact integer cost snapshots (`extensions/host.md`, `usage.md`).

- v33: the owner catalog adds `tool_activations`, the complete ordinary follower graph, including catalog-hidden Tools, independently of public selection metadata (`extensions/host.md`).

- v32: actual Identity Agent Sessions through owned execution, plus owner-scoped identity creation and configuration (`extensions/host.md`, `agent/temporary-agents.md`). Existing temporary Profiles keep their snapshot semantics.

What each `API_VERSION` (`extensions.md` -> Loading and identity invariants) added:

- v2: Slash Command declarations. v3: Extension-owned Tool Family declarations. v4: management operations, host capabilities, and live Tool catalogs. v5: explicit opt-in Tools. v6: page declarations and explicit Tool catalog visibility.
- v7: owner-bound Extension databases (`host.open_database`, `extensions/databases.md`). v8: Tool result payloads (`ToolContext.attach_result_payload`, `host.load_result_payload`, `extensions/host.md`). v9: Tool-gated prompt blocks (`register_prompt_block(..., requires_tool=...)`, `extensions/capabilities.md`). v10: owner group listing and archiving (`temporary_agents.groups()`, `archive_group()`). v11: OAuth browser redirects (`host.oauth_redirects`, `extensions/host.md`).
- v12: server folder listing for pages (`extensionPageClient.listDirectory`, `webui/extension-pages.md` -> Capabilities). v13: Tool summaries (`api.register_tool(..., summary=...)`, `tools/load_tools.md` -> Tool summaries). v14: replaces `definition_change_note` with declared Tool-change announcements (`announce_changes`, `tools.md` -> Tool changes in a Session): a changed Tool definition reaches a Session mid-epoch only for the parts its Tool names. v15: asynchronous Tool-Agent resolution, canonical deferred-call receipts (`extensions/host.md` -> Deferred Tool outcomes) and manifest-declared offline document validators (below).
- v16: windowed Run steps for pages (`history.read` `query.child_limit`, `run.subscribe` `child_limit`, `extensionPageClient.readRunChildren`; `webui/extension-pages.md` -> Run streams and history).
- v17: Secret Sources for Agent Secrets (`api.register_secret_source`, a `core.secrets.sources.SecretSource`; `secrets/agent-secrets.md` -> Secret Sources).
- v18: `host.resolve_permissions(project_id, agent_id)`, the Permission Boundary of a new Session of an Agent, for Tool calls an Extension makes as that Agent outside any Session (`extensions/host.md`).
- v19: Tool rows of page History and Run streams carry bounded previews of their call (`rawTruncated`); `history.tool_call` (`extensionPageClient.readToolCall`) reads the whole call (`webui/extension-pages.md` -> Run streams and history).
- v20: argument hints on slash Commands (`api.register_command(..., argument_hint=...)`, `chat/commands.md`).
- v21: `host.computers`, the shared Computer registry for Session-policy resolution and native capability requests (`extensions/host.md`, `computers.md`).
- v22: programmatic Tool calls through the owning Run (`ToolContext.call_tool`, `ToolContext.tool_calls_available`) and the `ToolContext.programmatic` result-projection marker (`tools/registry-dispatch.md` -> ToolContext).
- v23: owner-bound native Decision requests and canonical review context (`host.decide`, `host.review_context`, `extensions/host.md`), prepared shell reviewer declarations (`extensions/capabilities.md`) and `textarea` Extension Settings fields.
- v24: owner-bound transient notifications and page badges, current-input authority and owned pending-approval reads, effective Model/effort in prompt inspection (`extensions/host.md`), live config-change callbacks (below), and optional Session navigation from pages (`webui/extension-pages.md`).
- v25: page icons the WebUI draws (`register_page(..., icon=...)` accepts only `PAGE_ICONS` in `core/extensions/_declarations.py`; each needs a branch in `AppShell.svelte`), `identity_profile` participants (`agent/temporary-agents.md` -> Identity profiles) and the roster `agents` in the owner catalog (`extensions/host.md`).

- v26: `host.defer_tool_call(context)` retains original-call ownership after a pending Tool Result. Final outcomes use ordinary background completion delivery, with generation fencing and idempotent recovery (`extensions/host.md`).

- v27: optional required `before_tool_call` and `before_model_request` Session-owner admission callbacks and owner-scoped `host.execution_usage(group_id, run_ids=None)` reads of settled canonical consumption (`extensions/host.md`). Group usage accepts optional `query.run_ids` for exact retained Run slices.
- v28: `host.triggers`, Extension-owned schedules and webhooks backed by Cron whose fires call an Extension handler instead of starting a Run (`extensions/host.md` -> Triggers).
- v29: manifest-declared usage documents composed into `vbot-docs`, including documentation of disabled and failed Extensions (`Discoverable shapes and manifests` above).
- v30: UI contributions, manifest-only Extensions, required-feature discovery, embedded pages with declared product services and icon geometry (`extensions/presentation.md`); owner-bound product services and observations (`extensions/host.md`); Provider and Channel registration; locally installed Desktop entry metadata (`desktop/computer-sharing.md`). Existing API-29 contracts remain supported.
- v31: exported Extension services/resources, recoverable subscriptions and precise schema diagnostics (`extensions/host.md`); rich UI conditions, Message/Session/editor surfaces and shared layout preferences (`extensions/presentation.md`, `webui/extension-pages.md`); public versioned Python SDK (`sdk/python/README.md`); namespaced reloadable native capabilities (`desktop/computer-sharing.md`). Existing API-30 contracts remain supported.

API 24 also preserves actionable management-refusal codes through `ExtensionOperationError(code, message)` (`core/extensions/operations.py`). `extensions.operation` maps this explicit type to the same RPC code/message; ordinary `ValueError`, even with an unrelated `.code` attribute, remains `invalid_request`. Extensions retain ownership of their domain codes and recovery choices (`test_extensions_methods.py::test_extension_operation_error_boundary`).

## Offline document validation

API 15 directory Extensions declare `config_documents` in `extension.json`: a mapping from owner-state-relative glob patterns to `module:function` file validators. Core `doctor config` discovers these in normal first-wins root order, even when disabled, then loads only the named module under an isolated package path; it never runs the Extension's `__init__`, `register` or startup. The callable receives the absolute Path and returns `JsonValidationReport`. Patterns cannot escape the owner's state directory; validator module paths cannot start with `__init__`. Declaration/import/validation failures become diagnostics; an in-scope known document without its owner's validator also reports an error. Implementation: `core/extensions/config_validation.py`; evidence: `tests/core/settings/test_validation.py`.

Doctor reports configured roots that are missing or not directories, unavailable roots/entry points and incomplete document discovery as errors. It uses the shared diagnostic walker (`json-documents.md` -> Snapshots and doctor). Each matched document runs in its own Python process (`_config_validator_worker.py`) with a 10-second deadline. Doctor accepts a checked JSON report of up to 8 MiB. Validator output and exception values are private. A failed process or invalid report produces a diagnostic for its document. After a timeout, Doctor flags the remaining documents assigned to that validator for the same owner and continues with other validators and owners. Extension validation is trusted code and is required to be read-only.

## Settings schemas and live values

`api.register_settings(fields)` declares at most one schema. `settings_schema.py` parses field keys, labels/descriptions, required/default metadata, and the supported `text`, `textarea`, `number`, `toggle`, and `secret` types. `textarea` has the same string validation as `text` and renders a multiline control. Invalid declarations fail registration with a field-specific error.

Non-secret values live in `settings.extensions.config.<extension>` and are read live through `api.get_config()`. The Settings RPC layer validates config for loaded schema-owning Extensions before persistence because that layer has both the registry and the update; core Settings storage continues to own only the generic section shape.

API 24 `api.on_config_change(handler)` registers a synchronous or asynchronous `(previous, current)` callback for changes to that owner's non-secret config after persistence. Equality follows the Settings JSON rules, which distinguish booleans from numbers. Runtime's shared Settings coordinator invokes the still-loaded registration and gives each callback detached deep copies through bounded, fail-open lifecycle dispatch. Retired or disabled registrations do not receive queued callbacks. A rebuild uses the new registration's startup with the saved config. Use `get_config()` to read the live values after a callback wakes the consumer (`test_registration.py`, `test_runtime_settings.py`).

A secret declaration supplies an explicit `env_key`, cannot carry a normal default, and never enters the JSON config. `extensions.set_secret` accepts Extension name, schema field key, and a string value; it resolves the declared field server-side, writes or clears the data-dir credential, reloads Provider credentials, and returns only `{name, key, set}`. Process-environment precedence still applies to live resolution.

## Visibility contract

Page availability checks run outside the Settings mutation lock. The catalog captures the current Settings, registry records and registered Tools under the lock, then evaluates their readiness predicates outside it. Concurrent catalogs share an outstanding Tool predicate. Extension predicates share their owner's four physical callback slots across reloads. An outstanding check returns unavailable once its one-second readiness budget expires. A registry replacement or Settings publication during a page or readiness check causes a fresh projection, including the current page diagnostics. An explicit reload publishes its successful rebuild before reading the catalog.

`extensions.list` and `extensions.reload` return the same `{extensions: [...], settings: {...}}` catalog shape. `settings` is the persisted `extensions` section as `settings.update` writes it (`disabled` in saved order, `config`), including entries of Extensions without a record, so a writer can change one entry and send the section it read as `base` (`webui/autosave.md`). Each record projection includes status/path/error/shadowing/manifest metadata, persisted non-secret config, loaded schema metadata, capability summary, and derived readiness; secret fields expose only their `env_key` and live `set` boolean. Declared Commands are projected with their name and whether the stable live `CommandDispatcher` currently registers that name to this Extension, so collision-skipped declarations remain visible without being reported as active.

Only loaded records expose capabilities. A failed registration keeps its diagnostic and manifest metadata, but the catalog omits any declarations collected before the failure.

Readiness is a display projection, not a stored Extension status. A loaded Extension with declared Tools is `waiting` when at least one currently applied Tool is not ready; otherwise it is `ready`. A collision-skipped Tool is not applied and therefore not ready.

## Enable, disable, and configuration decisions

The disabled set and config are persisted together under Settings, but their runtime consequences differ:

- Config-only change: persist, notify the changed loaded owners through `on_config_change`, and return; Extension handlers read new values through `get_config()` with no rebuild.
- Disable-only change: under the ExtensionRuntime mutation lock, deactivate newly disabled loaded records, remove their applied Commands, refresh Prompt blocks and Extension-bundled Skills, and recover the active Recall backend if necessary.
- Any newly enabled name: perform one full `reload_extensions()` after persistence. A mixed enable/disable save needs no second disable pass because the rebuild reads the final persisted set.
- Explicit reload: rebuild the whole layer even when the disabled set did not change, so disk edits/additions/deletions and repaired failures become visible.

Explicit reload and Settings mutations that reload, enable or disable Extensions invalidate Commands, page descriptors and Skills in that order. If a later contribution refresh fails after the registry swap or live deactivation, clients still receive those invalidations and the caller receives the error. A refusal before publication leaves the catalogs alone. Config-only saves leave Commands and page registrations unchanged.

## Full reload sequence

`Runtime.reload_extensions()` runs on the serving loop under the ExtensionRuntime mutation lock: read fresh roots/settings; quiesce the old registry and retire it (Hooks, interaction handlers, owner hosts, page/management operations and Session capabilities stop reaching old Extensions while the replacement loads; page RPCs fail with a refresh-the-page error, Hooks simply do not fire); withdraw old Providers under the shared Provider publication admission and drain owned Channels outside it; detach old Extension Tools and Commands; await old shutdown; purge all `vbot_ext` modules; load a fresh registry; swap it in; apply Provider and Channel declarations and reapply Tools and Commands to their stable owners; rebuild Recall, Prompt blocks, and Skills against the new loaded set; archive the owner-managed Sessions of Extensions no longer installed (`extensions/host.md` -> Owner-managed Session lifetime); then await new startup and resume enabled Channels once their registration is ready.

While the runtime is closing, reload and enable/disable changes, like a lookup of an unbound owner host, raise `ExtensionUnavailableError`, an expected `VBotError`: RPC reports it as `domain_error`, and `GET /api/extension-runs/{token}/events` answers 404 for it like an unknown token, instead of an internal error.

Once admitted, reload, live disable, and startup finish their structural work before propagating caller cancellation; cancellation while waiting for admission makes no changes. A later mutation failure is logged with its operation and traceback before caller cancellation propagates. Async Runtime shutdown closes Extension mutation admission and drains the admitted operation under the same lock before shutting down the final registry and clearing service references.

Reload and live disable read their persisted Settings on a bounded worker and pass
that snapshot into Recall recovery/rebuild; live backend and registry changes stay
on the Event Loop. They await the bounded asynchronous Skill scan before completing structural work. Registry installation remains on the Event Loop, and cancellation/shutdown wait for that publication.

The rebuild is restart-equivalent for the Extension layer, not atomic Run draining. A concurrently executing handler may finish against old code; normal per-handler fail-open isolation is the accepted boundary. Prepared Extension Commands carry a registration identity, so deferred Channel work that has not started execution cannot invoke removed code or a replacement owner.

Extension entry points and package-local Python source modules are compiled from their current bytes. A same-length edit within one filesystem timestamp takes effect on reload.

Hooks and Channel interaction callbacks recheck their exact installed handler at
invocation, including after a pipeline or worker-admission wait. Retiring a registry
or disabling an owner therefore prevents its not-yet-started callbacks from running;
an already running callback may still finish. Coverage: `test_dispatch.py` (retired
context pipelines and callbacks queued behind an owner's workers).

## Provider and Channel integrations

The Python SDK preserves the positional constructor and pattern-matching order of `RequestRules` and `WireProfile`. The read-side `input_token_limit` and `catalog_sampling` fields are keyword-only; their distributed declarations match the host.

`core/extensions/_integrations.py` applies Provider declarations to the existing `ProviderRegistry` and Channel platform factories to `ChannelService`; these domains keep execution, state and persistence. Collisions diagnose only the skipped declaration. Exact registration identities fence use and withdrawal, so releasing an old epoch cannot remove a replacement. Channel factories remain unavailable until Extension startup has completed; `resume_channels` then resumes enabled Channels.

Reload, disable and shutdown release integrations before owner shutdown. Provider withdrawal shares the catalog publication admission; Channel drain runs outside that admission through the bounded lifecycle callback owner. A drain past its deadline continues uncancelled after admission is withdrawn, and `ChannelService` keeps its replacement waiting for the old drain. Source: `_integrations.py`, `core/extensions/runtime.py`; domain contracts: `providers.md`, `channels.md`.

## Startup and shutdown

A failing or self-cancelling Session-owner quiesce is logged before host retirement continues. Host withdrawal of a Channel platform starts even while callback admission for its Extension is suspended; the previous Channel drains under its existing deadline.

An owner whose state directory cannot be opened logs a managed startup failure. The other owners continue starting, and a reload rebuilds the affected host after the directory becomes available. A failed Recall, Prompt, Secret Source or Skill refresh during reload lets the remaining projections finish. The published replacement still starts its Extensions and resumes its Channels before reporting the error. Live disable likewise completes Recall recovery. Secret Source metadata and removed vaults' lock callbacks run on owner workers. Reload withdraws obsolete bindings before attempting the external lock and can complete while an offline vault is still settling.

The registry treats `SystemExit` from Extension callbacks as a callback failure, including async handlers on the server Event Loop. The same rule applies to Extension management operations.

For packaged installs, the application owner resolves one explicit local requirements recipe into a data-dir managed site. It constrains every distribution to the immutable runtime inventory, removes same-version runtime duplicates from the target, and records the complete recipe with its compatibility-scoped site. Runtime appends that site during normal startup; Doctor appends it only inside the isolated validator workers. Neither executes `.pth` files; the full inventory plus Python ABI fingerprint must match. A changed recipe is effective in the server after restart, not an Extension Reload. Invalid optional dependencies leave unrelated Extensions loadable. A development checkout has neither the release manifest nor the runtime inventory and loads Extensions without that site (`core/extensions/dependencies.py`).

Authoring convention: keep imports and `register(api)` free of resource acquisition; acquire connections, tasks and file handles in startup, release them in shutdown, and make both handlers idempotent because reload cycles every loaded owner. This guidance is also part of the bundled `vbot-docs` authoring reference.

Loaded Extensions fire startup in load order after runtime capability application; initial startup, like reload, first archives the owner-managed Sessions of Extensions no longer installed. Runtime stop fires shutdown for loaded records; live reload awaits old shutdown and new startup on the serving loop; live disable fires only that record's shutdown. After each owner's shutdown handlers, the registry releases that registration through the root host's `release_owner`, closing the databases it opened with `host.open_database` (`extensions/databases.md`). Synchronous and asynchronous lifecycle handlers share fail-open logging and do not prevent remaining handlers from running; a failed release is logged the same way. A callback that cancels itself is a callback failure, logged without skipping the remaining handlers; cancellation of the lifecycle caller still cancels its active callback and propagates.

Lifecycle waits are bounded like registration, because reload, disable and shutdown hold the ExtensionRuntime mutation lock (and a Settings save that triggered them keeps the Settings mutation lock for them, `settings.md` -> Constraints & Gotchas). Each shutdown path drains an owner (`quiesce`) before its shutdown handlers run, so shutdown handlers need not drain again; Swarm's `close()` relies on it. `invoke_lifecycle_handler` in `_callbacks.py` stops waiting after `_LIFECYCLE_HANDLER_TIMEOUT_SECONDS` (30 s) and logs an ERROR `... timed out after 30 seconds`:

- A startup or shutdown handler past the deadline is asked to cancel and detached; the next handler runs. Owner release still follows shutdown.
- A Session owner's `quiesce` past the deadline is detached without cancellation and the owner counts as quiesced, so removal proceeds. Cancelling could stop the drain before it cancels the owner's Runs. The drain keeps retiring admissions and cancelling owned Runs in the background; the retired registration refuses their late Session work.
- Detached callbacks stay referenced, and a later failure is still logged (`Extension ... detached ... raised`); async registration uses the same detachment. Cancelling the caller cancels the callback and propagates. A synchronous handler blocked in its worker thread cannot be stopped: it keeps that worker until it returns. `fire_shutdown_blocking` runs on its own event loop, whose close still waits for detached tasks that ignore cancellation.

Coverage: `test_lifecycle_handlers_fire_in_load_order_and_fail_open` (`test_registration.py`) and `test_deactivate_quiesces_before_removing_capabilities_and_retires_host` (`test_deactivate.py`).

## Source and tests

- Discovery/import/registration deadlines: `core/extensions/_loading.py`; records: `_declarations.py`; schema declarations: `_api.py` and `settings_schema.py`; lifecycle and public API: `extensions.py` (internal files under `core/extensions/`).
- Serialized lifecycle mutation: `core/extensions/runtime.py`; Runtime readiness and service teardown: `core/runtime/runtime.py`
- RPC catalog/secrets and Settings persistence: `server/rpc/extensions_methods.py`, `server/rpc/settings_methods.py`; post-write live Settings coordination: `core/runtime/_settings.py`
- Focused coverage: `tests/core/extensions/test_loader.py`, `test_registration.py`, `test_settings_schema.py`, `test_runtime.py`, `test_deactivate.py`, and Extension RPC/Runtime tests

## Managed operations and live catalogs

`api.operations.register(..., operator_only=True)` protects actions and read projections at dispatch, including pending input requests that name a protected response operation. The RPC task checks the current Principal and excludes Agent CLI and Extension Services before starting callbacks or spawning batched Contribution reads. Direct SDK invocations lack this authority. A page registration, operation argument, or Service cannot provide it. Unmarked operations retain ordinary caller access. See `tests/server/rpc/test_extensions_pages.py`.

API v4 adds `api.operations` (`core/extensions/operations.py`). Operations declare argument schemas, async handlers, and a secret-input marker; `extensions.operation` validates before invocation and exposes schema paths rather than rejected credential values. CLI discovers this catalog instead of adding Extension-specific parser branches. Operation and page RPCs map typed domain failures through the common server mapper; expired Session capabilities use `session_capability_expired` with a page-reload recovery message. Unexpected exceptions propagate to the HTTP internal-error envelope, and cancellation remains cancellation (`tests/server/rpc/test_extensions_methods.py`, `tests/server/test_app_http.py`). A management callback that cancels itself fails only its operation. Caller cancellation asks the callback to stop and waits for its admitted cleanup, including publication of an already committed change. Operation results are detached as finite JSON before returning. Optional synchronous pending-input callbacks feed `extensions.requests` concurrently on owner-bound workers with a five-second deadline per Extension. Each callback snapshots its live inputs safely across threads. A failed owner or malformed request leaves healthy requests available in registry order; responses use the declared operation through the same RPC boundary. An Extension that declares `pending_inputs` publishes a change with resource `PENDING_INPUTS_RESOURCE` (`"pending_inputs"`, defined next to `ExtensionOperations`) through its owner-bound `host.publish_change` whenever that list gains or loses an entry, naming the added or removed request ids; accessors read `extensions.requests` again on exactly these changes and on owner-less `extensions` invalidations instead of polling it (MCP: `test_input_response_is_validated_and_not_retained`). `ExtensionRequests.svelte` is mounted globally because input can arrive while Chat is active.

Managed startup receives an injected `ExtensionHost` with data-directory, credential, Agent/cwd resolution, attachment storage, and Model sampling capabilities. Runtime binds this host before startup and on reload. `replace_tools` stages a complete catalog and checks exact prior ownership before publication; followers require source Tools from the same Extension in the resulting registry, including sources in another owned catalog, so a replacement cannot leave orphan followers. Retirement removes its catalogs and prevents late publication. ToolRegistry revision changes let Chat announce the Tool changes at the next request boundary as System Reminders while the Session's Tool list, System Prompt and messages stay unchanged until Compaction (`chat/request-building.md` -> Tool catalog per prompt epoch). Dynamic Tools also appear in the Extension capability inventory. Tests: `tests/core/extensions/test_operations.py`, `tests/core/chat/test_chat_loop_extension_tools.py`, `tests/core/chat/test_chat_loop_tool_definitions.py`, and `tests/cli/test_extensions_operations.py`.
