# Runtime

`core/runtime/runtime.py::Runtime` builds the service graph, manages readiness and lifecycle, and coordinates live reloads. The services keep their domain logic. `_bootstrap.py` and `_bootstrap_services.py` compose them, `_shutdown.py` orders their release, and `_settings.py` coordinates live Settings effects.

## DI Contracts

`core/runtime/interfaces.py` declares structural `Protocol` types. `ConfigProtocol` is injected at construction. `RuntimeServices` supplies the read-only surface of a started Runtime to core code coordinating across services. Use those services directly. A missing required attribute is a wiring error, including in test doubles. Chat receives Chat-owned `ChatLoopDependencies` instead and builds Run-local context from them.

Keep heavy service imports in `interfaces.py` under `TYPE_CHECKING`. Importing `core.runtime` at runtime loads `Runtime` and its dependencies, which risks an import cycle. The common credential contract is `ProviderCredentialResolverProtocol` (`providers/connections.md`).

Use named bounded workers for blocking in-process work and the shared cancellation helpers in `core/utils/workers.py` when admitted work must settle. See `runtime/workers.md` before choosing a pool or cancellation boundary.

## Bootstrap

`start_async()` opens Channels and reconciles conversations on the Runtime worker pool. The server awaits it. `start()` runs the same work inline. Both are idempotent once started. A competing start or shutdown while startup is pending raises `RuntimeError`. Cancellation waits for admitted work and releases the partial graph. On startup failure Runtime logs the error once, runs synchronous cleanup for constructed services, clears references and closes logging. Cleanup failures are logged without masking the original exception. The same Runtime can retry.

Keep these barriers when changing the graph (`runtime/lifecycle-steps.md` gives the phases and mode-specific exceptions):

- A usable data root and construction of the last Recall fallback (`sqlite_fts`) are essential. Isolate malformed Settings entries, individual Agents and Projects and unavailable discovery roots. Unavailable Channel state normally isolates Channels but blocks verification and recovery of a pending Agent rename.
- Canonical Sessions precede Usage and all producers. Protect historical Usage before Agent lifecycle work. Before Channels and Cron start, check whether a bootstrap Agent is needed, finish interrupted renames and archive recovery, and make CommandDispatcher available. Install accepted Accessor inputs before producers take their first turn.
- Apply Extension Tools last after built-ins and Sub-Agent Tools. Build the System Prompt manager from the resulting catalog. Wait for serving readiness before activating startup triggers, Auto-Resume and video recovery (`activate_bootstrap`).
- `safe_startup_mode` (`verification` or `test`) suppresses Extension discovery. Update verification leaves interrupted Run recovery, Session Goal pauses and archive recovery for the serving start. Source-only Provider and credential probes use verification. Disposable Eval workers use `operational_producers="disabled"` on an otherwise normal start so they see the production Extension catalogs without starting operational work. Neither policy prevents explicit service calls or turns startup into a read-only operation.

## Shutdown

`aclose()`, `stop()` and failed-startup cleanup use one ordered step list. No Runtime-owned task may outlive the services it uses.

- Await `aclose()` on the Event Loop. Drain admitted Extension changes and quiesce owned work. Stop forwarding and Session activity before ending work, so shutdown never publishes false completions. Stop producers and completion workers before cancelling and draining Runs. Keep readiness, Extension registrations (including Shell Review) and host services through cancellation. Stop remaining commands and persist pending results before releasing Extensions and withdrawing readiness. Close persistent dependencies last, canonical Sessions after all other services.
- `stop()` is safe before start. It withdraws readiness first and runs only synchronous operations. It fires Extension shutdown handlers without draining admitted work and skips Event Loop work such as Sub-Agent forwarding. Failed-startup cleanup uses this path without raising cleanup failures.
- A failed step logs its name and traceback at ERROR. Continue cleanup, skipping operations that require a clean drain. A cancelled child operation counts as a failed step. Clear service references and close logging even on failure. Re-raise a single failure unchanged or several as one `ExceptionGroup`. Cancellation of shutdown itself propagates after release. Callers need no duplicate log (`server/process-lifecycle.md` -> `create_app` hooks).
- Independent `aclose()` callers share one task. Caller cancellation propagates after settlement. Later calls report the same outcome without repeating cleanup. Reject competing starts and synchronous stops, `aclose()` during synchronous shutdown and a close task awaiting itself with `RuntimeError`. Starting after a completed close rebuilds every service.

## Service properties

`_service_graph.py` initializes and releases service references. `_service_access.py` guards typed read-only services. Access outside a started Runtime raises `RuntimeError`. `config` is available before startup for bind resolution, `extensions` can return `None`, and `chat_runs` is a plain attribute. Accessors reuse `runtime.chat_loop` and the stable `runtime.command_dispatcher`. Instrumented code records through `core.performance` module functions (`performance.md`).

### Hot-reload seams

`apply_settings_change` coordinates all live effects of one validated Settings write. Callers serialize through its await. Preserve Provider and Model registry identities. Skill, Extension and Recall registries may be replaced. Async Provider registry, Skill and credential reloads read on workers and publish on the Event Loop. Discard a result superseded by another generation or shutdown/restart. `ExtensionRuntime` serializes Extension rebuilds (`runtime/hot-reload.md`).

### Provider operations

Runtime exposes the facade. `core/providers/runtime.py::ProviderRuntime` owns Adapters, connection binding, transport and catalog tasks (`runtime/service-properties.md`).

### Identity Agent rename

`rename_agent` is the sole entry point for a compound Identity Agent rename across reference owners. Failure attempts a full revert. An interrupted rename or rollback can remain pending for startup recovery. `agent_references` supplies the delete guard (`runtime/agent-rename.md`).

## Constraints & Gotchas

Event Loop services can be wired without being started when there is no loop. A loop-started Runtime must close its performance monitor and canonical databases as well as withdrawing readiness. `tests/conftest.py` checks for leaks.

## References

Read these only when your task matches - not by default.

- Using or changing `core/utils/workers.py` (`BoundedWorkerPool`, `OrderedWorker`, `settle_before_cancelling`, `finish_despite_cancel`, `cancel_and_wait`) or running blocking work off the Event Loop in any domain -> `runtime/workers.md`
- Using or changing `core/utils/tls.py` (`shared_ssl_context`, `ssl_context_for`, `prewarm_outbound_http`) or creating an outbound HTTP or `wss://` client in any domain -> `runtime/outbound-tls.md`
- Changing a live reload path (`apply_settings_change`, Provider/local catalog/Skill/Recall/credential/Keep Awake/Channel Tool/Extension reloads) -> `runtime/hot-reload.md`
- Changing Runtime's Extension host side (`ExtensionHostFactory`, temporary execution groups, editor catalogs, `inspect_prompt`, `_prompt_blocks.py`, Extension sampling, `resolve_tool_agent`) -> `runtime/extension-host.md`
- Changing the Identity Agent rename or `agent_references` -> `runtime/agent-rename.md`
- Using or changing the Provider facade, `provider_credentials` (env-first resolution and provenance), `tools` visibility gating, `file_read_state`, `build` (`BuildIdentity`) or `computers` -> `runtime/service-properties.md`
- Wiring or reordering services, startup modes, background schedules, recovery, failure isolation or shutdown order -> `runtime/lifecycle-steps.md`
- Wiring native execution, SSH or Desktop routing -> `computers.md`
- Changing Extension sampling, prompt blocks or other routes into Model context -> `model-communication.md`
