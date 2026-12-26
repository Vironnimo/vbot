# Runtime

Bootstrap entry point. Wires services and manages start/stop lifecycle.

`runtime.py::Runtime` owns lifecycle and the stable public access/reload surface. `_bootstrap.py` assembles its dependency-ordered service graph with resource/automation composition in `_bootstrap_services.py`, `_shutdown.py` runs the dependency-ordered shutdown steps of `stop()`, `aclose()` and failed-startup cleanup, `_service_graph.py` holds the typed service references and readiness checks, and `_settings.py` coordinates live Settings effects plus reload generation/publication. These and the other `core/runtime/_*.py` files are internal files of the same Runtime owner, not additional service layers.

Blocking in-process work crosses named `BoundedWorkerPool`s, and owners that must finish admitted work before honoring cancellation use the shared settling helpers (`settle_before_cancelling`, `finish_despite_cancel`, `cancel_and_wait`) rather than their own `shield` or `wait` loops; all live in `core/utils/workers.py`, documented in `runtime/workers.md`.

## DI Contracts

`core/runtime/interfaces.py` holds `typing.Protocol` contracts. Only `ConfigProtocol` is constructor-injected; the rest are structural typings. `RuntimeServices` is the read-only service surface of a *started* runtime for core modules coordinating across it - consumers access services directly (a missing attribute is a wiring bug, never a `getattr` probe), and Chat deliberately does not consume it: Runtime builds Chat-owned `ChatLoopDependencies`, and Chat projects those into Run-local context. Heavy service types import under `TYPE_CHECKING` only - a runtime import of `core.runtime` loads `Runtime` and everything behind it (import cycle). The central credential contract is `ProviderCredentialResolverProtocol` (`providers.md` -> Usable; details in `providers/connections.md`).

Construction order other domains rely on: the canonical `UsageRecorder` follows the Model registry and canonical Sessions (its generation/lineage source), imports retained historical Usage before Agent lifecycle work or protects that history until the ledger is available, and is injected into Task services, Chat, Compaction, titles and Statistics (`usage.md`); async shutdown drains those producers and the Statistics readers before closing it, and failed-startup cleanup closes it too; `canonical_databases()` and offline declarations include `model-usage.db`. AttachmentStore collects unreferenced Session-owned attachments and expired unused uploads right after Sessions open, before any producer is admitted, and again only after a clean async shutdown drain (`attachments.md`). `ScratchAreas` follows Sessions and the Run manager, which supply its generation lookup and busy snapshot (`tools/scratch.md`).

Runtime builds `ComputerRegistry` before TerminalManager, injects it into TerminalManager and Extension hosts, and closes it after terminal cleanup (`computers.md`).

## Bootstrap

The server awaits `start_async()` so Channel construction and conversation recovery run on the Runtime worker pool. `start()` runs the same work inline for synchronous callers. While startup is pending, a competing start or shutdown raises `RuntimeError`. Cancellation waits for admitted work and releases the partial graph before propagating. Both entry points are idempotent after startup and use the same dependency-ordered phases (`_bootstrap.py`; every phase and its services: `runtime/lifecycle-steps.md`). Any exception after startup work begins runs the synchronous shutdown steps (Shutdown) for every service built so far (`clean_up_failed_startup`), which clears references and closes logging; a failing step is logged with its step name but never raised, the failure is logged once at ERROR (`Runtime startup failed`), and the startup error is re-raised unchanged. The same Runtime can retry after failure. Ordering invariants worth knowing before touching bootstrap:

- Invalid Settings, Agents, Projects and unreadable Tool/Extension/Skill roots degrade individually and never abort startup; data-dir creation failure and a failing `sqlite_fts` construction (the Recall fallback below which no registration remains) are fatal.
- Sessions precede Usage and all producers. Unavailable Channel state isolates Channels (`channels/config-lifecycle.md`).
- A pending Agent rename (Constraints) and interrupted archive operations settle before Channels and Cron start. Update verification defers archive recovery (`archive.md` -> Recovery), interrupted Run recovery and Session Goal pauses to the serving start.
- CommandDispatcher is ready before Cron and Channels start. Recovery installs accepted Accessor inputs before their tasks first run. Startup triggers, Auto-Resume and video recovery activate at server readiness (`activate_bootstrap`).
- Extension Tools are applied **last**, after built-in and Sub-Agent Tools; SystemPromptManager follows them.
- The serving lifespan starts outbound HTTP and token estimation prewarms after the ready hook freezes the heap. Standalone Runtime startup starts them after constructing the graph. `start_background()` ignores calls before readiness and once shutdown begins, so a delayed callback cannot restart the backup schedule.

The performance monitor starts in every mode. Normal startup starts the Provider usage sampler, Recall indexing, archive retention (`archive.md`), Session space reclamation, Scratch sweeping and the Librarian (`automation/librarian.md`). The configuration backup schedule starts with the prewarms, checks every five minutes and checks again at shutdown (`database.md` -> Configuration backup).

`safe_startup_mode` is only `verification` or `test`. It constructs the core graph but suppresses Extension dependency activation and Extension loading, startup triggers, Channel and Cron starts, shell-command and Accessor input recovery, Auto-Resume (including coordinated Sub-Agent answer recovery), video job recovery, the release of `RETIRED_CANONICAL_DATABASES` (`database.md`) and every post-startup service above except the performance monitor. Normal startup alone activates managed Extension dependencies before Extension discovery.

With `operational_producers="disabled"`, Runtime still activates and loads Extensions and builds their catalogs. It skips the temporary-file, Terminal and command sweepers, Channel and Cron starts (including resuming Extension Channels), startup triggers, command and Accessor input recovery, Auto-Resume preparation and activation, coordinated Sub-Agent answer recovery, video job recovery and the normal post-startup services listed above, including Session space reclamation and configuration backups. The passive performance monitor still runs. Disposable Eval workers use this policy to match the production Tool and prompt catalogs. Source-only Provider and credential probes use `safe_startup_mode="verification"` instead. Neither policy prevents work a caller explicitly requests through a service.

## Shutdown

`stop()`, `aclose()` and failed-startup cleanup run one dependency-ordered step list (`_shutdown.py`; every step and why it sits there: `runtime/lifecycle-steps.md`); failed-startup cleanup runs the synchronous operations like `stop()` but only logs step failures.

- Order contract: `aclose()` drains admitted Extension mutations and quiesces owned work. It stops the Provider usage sampler, Agent Takeover recovery, Sub-Agent forwarding and peer replies before Session activity closes, so shutdown publishes no finished work. Producers and completion workers stop before ChatRunManager cancels and drains Runs. Keep Extension registrations (including Shell Review), host services and Runtime readiness live through cancellation. Stop remaining commands and persist pending background results before releasing Extensions and withdrawing readiness. Sub-Agent activity files, video jobs, Speech, Provider usage, Debug traces and wire observations settle afterwards. Processes, Terminals and temporary state follow. The databases close last, canonical Sessions after everything else. An active performance Recording is discarded, not written. No Runtime-owned background task may outlive its services.
- `stop()` runs the same steps synchronously and is safe pre-start. It withdraws readiness before its first step, fires Extension shutdown handlers without draining admitted Extension work, and runs only steps with a synchronous operation. Sub-Agent forwarding and other Event Loop work are skipped (`runtime/lifecycle-steps.md`).
- Failure isolation: a step that raises an `Exception` is logged at ERROR with its step name and traceback while logging is still open, and the remaining steps still run. Service references are cleared and logging is closed in every case. Afterwards a single failure is re-raised unchanged (an unterminated Terminal tree stays a `TerminalManagerError`), several as one `ExceptionGroup`. A cancelled child operation counts as a failed step and cleanup continues. Cancellation of the shutdown task itself still propagates after release. Callers need not log a raised failure again: the server lifespan only reports it to the stop line and exit status (`server/process-lifecycle.md` -> `create_app` hooks).
- Independent `aclose()` callers share one cleanup task. Caller cancellation propagates only after cleanup settles, and a later call reports the same outcome without running any step again. Competing starts and synchronous stops, an `aclose()` during synchronous shutdown, and a cleanup task trying to await itself raise `RuntimeError` to protect the services still in use. A start after a finished close rebuilds every service.

## Service properties

`suggest_agent_description` wires the stateless Agents-owned operation (`core/agents/description.py`).

Explicit typed service declarations share the read-only readiness/availability guard in `_service_access.py`; special properties retain their individual contracts. Initial construction and every shutdown use the same service-reference initializer, including Extension host groups and the selected Recall integration.

All service properties raise `RuntimeError` outside a started runtime, **except `extensions`** (returns `None`); `chat_runs` is a plain attribute until `start()`. `config` is available pre-start (bind resolution). Non-obvious members (`provider_credentials` env-first resolution, `tools` gating, `file_read_state`, `build`, `computers`): `runtime/service-properties.md`. Two rules hold everywhere:

- `command_dispatcher` - the canonical stable dispatcher; server/accessor code must reuse `runtime.chat_loop` / `runtime.command_dispatcher` - no probing, no fallback construction (stub runtimes must provide them).
- `performance` - the process `PerformanceService`; instrumented code records through the module-level `core.performance` functions instead of this property (`performance.md`).

### Hot-reload seams

Reload methods refresh already-wired consumers without restart. Provider/Model registry identities stay stable; Skill, Extension, and Recall registries can be replaced. Provider registry, Skill and credential reloads read on workers and publish on the Event Loop, and only the newest requested generation publishes: a result superseded by another reload or by shutdown/restart is dropped; Extension rebuilds are serialized and last-write-wins under `ExtensionRuntime`. `apply_settings_change` applies all live effects of one validated Settings write; callers keep the mutation serialized through its await. Every reload path: `runtime/hot-reload.md`.

### Provider operations

`core/providers/runtime.py::ProviderRuntime` owns Adapter selection/creation, credential/token binding, Debug/local Context injection, Reasoning descriptions, HTTP pools, catalog refresh/staging/tasks and Connection reachability. Runtime keeps the facade methods, including worker-safe `prepare_provider_http(ConnectionRef)` binding credentials and pools to one Account. HTTP ownership, invalidation and shutdown: `providers/request-policy.md` -> HTTP, retry, and streaming; catalog policy: `providers/catalog-discovery.md`. `ConnectionRef` (`core/providers/accounts.py`) bundles the Provider id and compositional `provider:connection[:account]` id.

### Identity Agent rename

`rename_agent(agent_id, new_agent_id)` is the one entry for renaming an Identity Agent, and Runtime owns its order across every referencing service (Agent store, Channels, Automations, Terminals, shell commands) as one compound mutation that reverts completely on failure; `agent_references(agent_id)` serves the `agent.delete` guard. Order, threading and revert: `runtime/agent-rename.md`.

## Constraints & Gotchas

- First-start recovery creates a bootstrap Agent (`main`/`Main`, shifting to free `main-N` when an invalid preserved directory occupies the name), with no Session yet: its first message creates one (`agent.md`). Existing directories with any valid Agent are preserved - no second `main`.
- Invalid individual Agent/Project configs skip individually (Bootstrap); Projects need only `project_id` + `cwd`.
- The bootstrap Agent ensures **before** ChannelService starts so a channel targeting `main` recovers on first start. A pending Agent rename finishes its Agent-owned half before the first roster read and that ensure, and moves its references before any reference owner starts.
- Channel/Cron starts, the usage collector and the performance monitor share the event-loop guard: wired but not started when no loop exists. Channel startup failures isolate to failed health state; Cron storage corruption disables scheduling without failing startup and protects state from overwrite.
- The root `tests/conftest.py` fails a test whose loop-started Runtime is still started or left its performance monitor or a canonical database open.

## References

Read these only when your task matches - not by default.

- Using or changing `core/utils/workers.py` (`BoundedWorkerPool`, `OrderedWorker`, `settle_before_cancelling`, `finish_despite_cancel`, `cancel_and_wait`) or running blocking work off the Event Loop in any domain -> `runtime/workers.md`
- Using or changing `core/utils/tls.py` (`shared_ssl_context`, `ssl_context_for`, `prewarm_outbound_http`) or creating an outbound HTTP or `wss://` client in any domain -> `runtime/outbound-tls.md`
- Changing a live reload path (`apply_settings_change`, Provider/local catalog/Skill/Recall/credential/Keep Awake/Channel Tool/Extension reloads) -> `runtime/hot-reload.md`
- Changing Runtime's Extension host side (`ExtensionHostFactory`, temporary execution groups, editor catalogs, `inspect_prompt`, `_prompt_blocks.py`, Extension sampling, `resolve_tool_agent`) -> `runtime/extension-host.md`
- Changing the Identity Agent rename or `agent_references` -> `runtime/agent-rename.md`
- Using or changing `provider_credentials` (env-first resolution and provenance), `tools` visibility gating, `file_read_state`, `build` (`BuildIdentity`) or `computers` -> `runtime/service-properties.md`
- Adding, removing or reordering a service in bootstrap or shutdown, or tracing why a phase or step sits where it does -> `runtime/lifecycle-steps.md`
- Wiring native execution, SSH or Desktop routing -> `computers.md`
