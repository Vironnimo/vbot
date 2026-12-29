# Extension Capabilities

Read this reference only when adding or changing an Extension capability or its runtime dispatch. The always-read identity, trust, loading, and lifecycle invariants live in `extensions.md`.

## Declaration model

After registration, the loader diagnoses and skips individual Tools, Prompt blocks, interaction handlers and Recall backends whose identifier is not a string. Other declarations from the same Extension still apply.

Every `ExtensionAPI` registration method only appends to that Extension's `ExtensionDeclarations`. Hooks and channel interaction handlers are applied by `ExtensionRegistry.load()` after every Extension has registered; Commands, Tools, Recall backends, and Prompt blocks are applied later by Runtime at the owning registry's bootstrap point.

`HookContext` is the common frozen context for Chat hooks: `session_id`, `agent_id`, `run_id`, and `add_note(text)`. Chat constructs it and wires `add_note` to the active Session's kernel-note path; a context constructed without a Session uses a no-op sink.

## Chat hooks

For deadlines and worker admission see Callback execution. When a Run observer or Context/Tool result transform times out, cancel that handler and continue with other owners. New Runs skip it for 30 seconds, then one Run tries again. The Hook's note sink closes when dispatch leaves it. If unfinished callback work blocks a Tool policy from starting, deny the Tool call before execution. Subsequent calls use the policy again once that work settles.

The hook set is closed: `run_start`, `context`, `tool_call`, `tool_result`, and `run_end`. Adding another name to `api.on()` is inert unless `ExtensionRegistry` exposes a dispatch path and Chat fires it at a defined boundary.

- `run_start(ctx, *, session_id, agent_id)` fires once after the Run is admitted and before context assembly.
- `context(ctx, *, messages)` is an ordered transform pipeline. A handler returning a list replaces the effective messages for subsequent handlers; `None`, an invalid result, or a raised exception leaves the current messages unchanged.
- `tool_call(ctx, *, tool_name, tool_call_id, input)` is an ordered decision pipeline. Only `Modify(input)` changes the effective input for later handlers and execution. `Deny(reason)` stops execution with the denying Extension recorded. `Replace(result)` stops execution only after Chat validates the candidate Tool result envelope. `None`, invalid returns and isolated handler failures continue with the previous input.
- `tool_result(ctx, *, tool_name, tool_call_id, input, result)` is an ordered replacement pipeline over the normalized Tool result. A valid full result-envelope dict replaces the running result for later handlers; `None`, invalid envelopes, and isolated failures leave it unchanged. There is no shallow-merge patching.
- `run_end(ctx, *, session_id, agent_id, outcome)` fires once after execution cleanup and after the Run manager freezes cancellation, before the terminal commit. Every handler sees the same execution outcome; Stop cannot interrupt this boundary or later change it. Added notes flush while the Run is still writable. A subsequent terminal persistence failure can still fail the Run.

Chat owns exact fire-points, `Replace` validation, Tool lifecycle events, and how decisions become model-visible results. Tool authorization precedes both Tool hooks (`tools/registry-dispatch.md` -> Dispatch steps). Changes therefore require reading `chat/run-execution.md` and the relevant tests as well as this reference.

`dispatch_context` passes a private copy of the current messages to each handler, including nested data. Completed handlers may change their copy in place or return a replacement list. Timed-out or failed handlers leave the previous messages intact. Tool result Hooks likewise receive private copies of the Tool input and result. A retained reference cannot change the published transformation. With no Context Hook, Chat's own request list passes through uncopied. Chat skips the dispatch and lock for a Tool hook event with no registered handlers. The public `tool_call_started` lifecycle event is emitted after the `tool_call` decision pipeline so its arguments reflect any accepted `Modify`.

## Prepared shell reviewers

`api.register_shell_reviewer(handler, active=...)` declares one reviewer per Extension, separately from ordinary fail-open Chat Hooks. `ExtensionRegistry.review_shell` is its typed, fail-closed fire-point over the final invocation, with central approval for every non-allow outcome. Activation is read live and callbacks are checked against their exact registration before invocation and after awaits. Full input, failure and authorization contracts: `extensions/shell-review.md` -> Execution integration. The reviewer never transforms Tool input or replaces a Tool Result.

## Slash Commands

`api.register_command` declares a Slash Command (`argument_hint` since API 20; one printable line of at most 80 characters, refused for `argument="none"`). `ExtensionRegistry.apply_commands()` applies loaded declarations in deterministic load order to Runtime's stable `CommandDispatcher`; Built-ins always win, the first Extension wins cross-Extension collisions, and duplicates or malformed declarations are skipped with non-fatal diagnostics.

The sync or async handler receives `(ExtensionCommandContext, raw_argument)` and must return a matching `CommandOutcome`. The context carries current Agent/Session/Project addressing, `ReplySurface`, generic change reporting, and a narrow `start_run()` helper bound through `TriggerService`; it never exposes Runtime. Handler failures and invalid outcomes are logged with ownership and become neutral failure feedback. Each applied registration has an opaque identity copied into `PreparedCommand`, so work queued before removal or replacement returns neutral stale feedback instead of calling dormant or newly shadowing code. Full recognition, scheduling, outcome, RPC, and Channel contracts live in `chat/commands.md`.

## Tools

`api.register_tool` declares a Tool. A Tool that requires a server working directory declares `constraints=("local_working_directory",)` (see `tools/registry-dispatch.md`). Runtime applies Extension Tools after built-ins into the same `ToolRegistry`; they then use the same compiled canonical input contract, optional success-data contract, fingerprint, allowlist, Prompt, Provider definition, dispatch, and result-envelope contracts as built-ins. `open_input_schema=True` permits a model-facing parameter object that omits `additionalProperties`; its declared properties, including readable `allOf`/`$ref` branches, form the complete parameter list unless the schema explicitly permits additional properties or a branch cannot be resolved, so dispatch handles unknown arguments by the shared rule (`tools/call-repair.md` -> Unknown fields) and the handler owns conditional validation. The default remains closed for backward compatibility with existing Extensions. `unadvertised_parameters` declares accepted root parameters that are never offered (see `tools/registry-dispatch.md` -> Registration). An optional pure `argument_normalizer` repairs domain-specific shapes on a copied request before canonical schema validation; the shared dispatch authorization and profile checks still apply. Follow `tools.md` for the intent-preservation contract: no nearest-target substitution, generic field/enum typo inference, or payload rewriting. Invalid Tool registration is diagnosed and skipped without preventing that Extension's other capabilities from applying.

An Extension Tool is covered by All mode like any Tool; when it first appears the user decides per Agent (`tools/access-policy.md` -> New Tools). `requires_opt_in` (also in a live catalog declaration, where `operations.replace_tools` maps it to the registry's `legacy_opt_in`) grants and withholds nothing; it only marks the Tools the one-time migration keeps out of All-mode policies that never granted them.

`api.register_tool_family(family_id, label)` declares one Extension-local presentation family. A Tool joins it with `family=family_id`; apply namespaces the persisted registry id as `extension:<extension-name>:<family-id>`, so equal local ids from different Extensions never merge. The registry owns the label and `tool.list` projects it as `family_label`. An undeclared or invalid family reference is diagnosed but does not disable the Tool: it registers without a family. Family membership changes only grouping and current-member bulk actions, never activation or permission semantics.

An existing built-in or earlier Extension Tool name wins. The losing declaration is skipped and diagnosed without failing the Extension. `ready` must be cheap and I/O-free. Its live check shares the owner's four physical workers and gets one second including queueing. For the bounded GC allowance on catalog reads, see `tools/registry-dispatch.md` -> Dispatch steps. Concurrent catalog reads share the same check. A timeout leaves the Tool unavailable until the worker settles and a new check succeeds. As with a timeout, a false result leaves the Tool registered but hides it from model-facing surfaces. `readiness_hint` is optional English guidance exposed by `tool.list`. Extension Tool siblings run concurrently by default within shared limits; `parallel_safe=False` declares a whole-Tool ordering barrier. Active `tool_call` and `tool_result` callbacks are serialized through a batch-local lock because their transformations and replacements are not assumed commutative, while parallel-safe Tool handlers remain concurrent.

## Recall backends

`api.register_recall_backend(name, factory)` declares a `RecallBackendContext -> RecallBackend` factory. Runtime applies it to a registry with built-ins already present before resolving the persisted backend. Invalid or duplicate names are diagnosed and skipped; the Recall domain owns result-unit, control, ranking, pagination, and snapshot semantics.

Constructed backends must provide `search_capabilities()` and `search_page(request)`; missing methods or invalid capability values are rejected at selection while factory registration remains lazy.

If a live-disabled Extension supplied the active backend, Runtime rebuilds Recall and falls back through the normal unknown-backend path while leaving the persisted selection intact, so re-enabling can restore it.

## System Prompt blocks

`api.register_prompt_block(slug, *, default_text=None, render=None, requires_tool=None)` requires exactly one content mode: static editable default text or dynamic build-time rendering (in Chat, a dynamic block's text is pinned per prompt epoch and a later change is told as a System Reminder with its current text, `chat/request-building.md` -> Dynamic prompt blocks per prompt epoch). Runtime converts declarations to `BlockDefinition` values with id `extension:<slug>` and owner `extension:<extension-name>` and hands them to the Prompts domain. `requires_tool` (API 9) is a Tool name, or a name prefix ending in `*`, validated at declaration; it makes the owner `tool:<requires_tool>`, so the block renders only while the request's Tool list contains a matching Tool (`prompts.md`). A block that explains a family of Extension Tools thereby follows the Tool list the Model sees for the prompt epoch instead of mere Extension load state; the Tools leave that list when the Extension unloads, so the block goes too. Evidence: `tests/core/extensions/test_capabilities.py::test_prompt_blocks_become_definitions_from_loaded_extensions_only`.

Only loaded owners contribute. Slug/id collisions are first-wins and diagnosed; a bad declaration or raising dynamic renderer drops the affected block rather than the Extension layer. Prompt ordering, overrides, render gates, and composition remain owned by `prompts.md`.

## Channel interaction handlers

`api.register_interaction_handler(prefix, handler)` declares deterministic in-process handling for callback data beginning `"<prefix>:"`. The neutral contract in `core/extensions/interactions.py` keeps the dependency channels -> extensions:

- `InteractionButton(label, data)` is one keyboard button.
- `InteractionEvent` carries platform/channel/chat/user/message identity, callback `data`, the current keyboard snapshot, and optional message/user/thread data.
- `InteractionResponder.answer()` acknowledges the tap; `edit()` changes the tapped message text and/or keyboard.

`dispatch_channel_interaction(event, responder)` routes by the prefix before the first colon. A matched handler returns handled even if it raises; dispatch logs and swallows the failure. Prefix collisions are first-wins and diagnosed. The runtime-reserved prefixes (`RESERVED_INTERACTION_PREFIXES`) are rejected before collision handling: Channels routes `run` to an Agent Run and toggles `chk` checklist items itself (`channels.md` -> Interactive messages).

Every tap must be acknowledged exactly once from the user's perspective. The channel adapter guarantees a fallback acknowledgement if an Extension handler does not answer.

## Page declarations

Page declarations resolve once per registration at load; an entry outside its Extension root becomes a capability diagnostic, not a page. `current_page(identity, page_id)` answers page-scoped validation from memory: another or retired epoch, an owner no longer loaded, or an undeclared page yields `None`, and the entry file is not consulted. `page_declarations()` also requires the entry file on disk, so its callers (page listing, asset delivery) run it off the Event Loop (`tests/core/extensions/test_registration.py`, `test_runtime.py`). Page bridge and rendering: `webui/extension-pages.md`.

API 24's `set_page_badge` keeps attention counts in the current registry and emits the existing scoped Extension invalidation with resource `page_badges`, the page id and an increasing registry revision. `extensions.pages` projects each count as `badge`, so a reconnect reads authoritative current values without replaying notifications; disable/retirement hides old counts, and a new registry starts at zero. This is shell presentation, not a persisted inbox or an invalidation of the page's domain data (`test_runtime_extension_host_attention.py`, `tests/server/rpc/test_extensions_pages.py`).

## Capability teardown

Live disable removes the Extension's hook and interaction entries, unregisters its applied Commands and Tools, removes its now-unused namespaced Tool Family metadata, fires shutdown, and clears declarations. Full reload also removes old registrations before discarding the registry. Both teardown and private Session grants match the exact Tool returned for each successful declaration. A skipped declaration can share a handler with the winning Tool without owning or granting it.

## Callback execution

`_callbacks.py` isolates Hook, interaction and lifecycle callbacks in separate Tasks. Ordinary dispatch runs in order and continues after a handler failure, including a callback's own cancellation. Cancelling the caller cancels the callback and propagates.

`_session_capabilities.py::bind_session_callback` requires a live Session capability even when a hook is optional. Its invocation checks the registration at handler entry and rechecks the original registration, runtime and private Tool grants before accepting a result. The input policy shares these checks and additionally verifies the exact root participant and Session generation (`extensions/host.md` -> Temporary execution groups). Required Session callbacks propagate failures and treat local cancellation as owner failure. An actual stop waits for the admitted callback's cleanup (`invoke_isolated_handler` with `settle_on_cancel=True`).

Synchronous callbacks use up to four daemon workers per Extension name across reloads. This includes blocking Tool handlers, Commands, required Session callbacks and temporary Session prompt renderers. Other Extensions and built-in Tools have independent capacity. A timeout or cancellation leaves the worker occupied until the callback returns. Idle pools retire their threads and blocked workers cannot prevent interpreter shutdown. On the serving Event Loop, detached work prevents new callbacks for its owner until it settles. Queued callbacks recheck availability before starting (`test_dispatch.py`, `test_registration.py`).

Coroutine handlers must yield on the Event Loop. While it can run, startup, shutdown, Session-owner quiesce and ordinary Chat observation and transform Hooks have a 30 s deadline per handler. Tool policy decisions and interactions can wait for human input. Hook and interaction dispatch warn after at least one second of wall time. This warning does not cancel execution. Successful startup and shutdown emit no duration warnings. Lifecycle exceptions log at ERROR.

Nested asyncio Tasks that inherit Extension callback context contain library process exits in that Task (`_callback_tasks.py`). Synchronous Python that blocks the serving Event Loop and native process termination remain outside this in-process boundary.

The package facade loads public exports on first access and caches their identity; lightweight imports such as OAuth redirects do not load the registry, discovery or management stack.

## Source and tests

- In `core/extensions/`, `extensions.py` and `interactions.py` expose public contracts. `_hook_dispatch.py` owns Hook and interaction pipelines. `_session_capabilities.py` resolves private Tool grants and binds required callbacks. `_api.py` collects declarations and `_loading.py` resolves page paths. `_capabilities.py` installs interaction prefixes and other capabilities from the registry records without access to ExtensionRegistry or Runtime.
- Chat integration: `core/chat/chat.py`, `core/chat/commands.py`, `core/chat/tool_dispatch.py`
- Runtime application/teardown: `core/runtime/runtime.py`
- `tests/core/extensions/test_capabilities.py` guards collisions, reserved prefixes and readiness. `test_dispatch.py` guards isolated callbacks and worker admission. `test_deactivate.py` covers owner retirement and required Session callbacks.
