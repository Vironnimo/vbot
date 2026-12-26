# Extensions

`core/extensions/` discovers Extensions, collects declarations, applies capabilities and coordinates callback dispatch and lifecycle.

## Overview

An Extension is one unit of discovery, identity, configuration, enablement and lifecycle. `ExtensionRegistry` owns its declarations, dispatch tables, diagnostics and registration lifetime. Runtime coordinates startup and rebuilds. The receiving domain owns execution and payload semantics. For example `CommandDispatcher` validates, schedules and executes Slash Commands and produces neutral outcomes after the registry applies declarations. WebUI owns presentation.

Extensions execute trusted code in the server process. Never expose Extension directories as remote-install targets. A coroutine that blocks the Event Loop can defeat deadlines, and a native crash or process exit can stop the server. Offline document validation uses separate processes (`extensions/management.md`).

## Terms

Shared terms (Tool, Skill, Session, Service) live in `.vorch/GLOSSARY.md`.

### Bundled Extension
An Extension shipped in the install tree. After discovery it uses the same registration and lifecycle as user Extensions (Loading and identity invariants).

### Extension Reload
A complete rebuild of the Extension layer without restarting the server. Live disable affects only the disabled owner (`extensions/management.md` -> Full reload sequence).

### Extension Settings Schema
An Extension's typed declarations for validating and displaying its configuration (`extensions/management.md` -> Settings schemas and live values). Distinct from credential storage.

## Loading and identity invariants

- The filesystem name determines ownership. Scan `<data_dir>/extensions/` first, then configured `extension_directories` in order, then `resources/extensions/`. The first root containing a name keeps that identity and its Sessions even when disabled, unreadable or in conflict. A later copy never takes over. If a root cannot be enumerated, keep loading the other roots but treat installation discovery as incomplete.
- `register(api)` collects declarations for one record through `ExtensionAPI`. Finish registration, including async handlers, before applying successful declarations in deterministic load order. Extension code must never change live registry tables directly. See `extensions/management.md` for discovery rules and deadlines on imports and registration.
- A failed import, invalid manifest or failed registration isolates the Extension. An unavailable required feature or a newer API requirement also blocks loading. A capability collision or application error instead skips the affected contribution with a diagnostic. Built-ins and earlier owners win. Never override them.
- Bump `API_VERSION` in `core/extensions/_declarations.py` for detectable public contract changes and update `extensions/management.md` -> API versions. Directory Extensions can declare metadata, required features, UI and Desktop entries in `extension.json` without Python (`extensions/presentation.md`).

## Cross-task contracts

- Use the registration-time `api.config` snapshot for structure. Read changing values through `api.get_config()` and `api.resolve_credential()`. Secret fields reference credentials and never carry secret values as ordinary configuration.
- Config-only saves apply live. Enabling or explicitly reloading rebuilds the layer. Disabling removes the loaded owner's live effects and runs its shutdown handlers. `ExtensionRuntime` serializes these lifecycle changes. A packaged dependency recipe change still requires a server restart (`extensions/management.md`).
- Add a hook only with typed dispatch in the registry and a matching invocation point and payload contract in its owner. Callback execution keeps synchronous handlers, including blocking Tool handlers, on workers assigned by Extension name. Coroutines run on the Event Loop and must yield. Check `extensions/capabilities.md` before changing callback deadlines, Tool decisions or interactions that wait for people.
- Ordinary Hook, Command, lifecycle and interaction dispatch isolates failures. Required Session callbacks propagate delivery failures to the owned Run. Completion notification follows the durable commit. A failure there is logged and reported in `completion_notification_errors` on the terminal event without undoing the commit.

## Owner-bound host

Use the host bound to the exact live registration to reach Runtime services (`extensions/host.md`). A new registration with the same name cannot inherit the previous registration's live authority. Group titles, deferred calls, result payloads and database handles stay within the calling owner.

- A private Session Tool requires the exact live declaration. Public catalogs and ordinary selections cannot grant it. For explicit grants and opt-in human Chat see `extensions/host.md` -> Temporary execution groups.
- Only an installed owner can remove its managed Sessions. After a complete scan confirms removal, Runtime tries to archive the owner's live Sessions before startup handlers. Missing roots and active work can postpone cleanup (`extensions/host.md` -> Owner-managed Session lifetime).
- Sessions owns canonical bindings and receipts (`sessions/owned-execution.md`). Deliver a deferred outcome once per receipt. Recovery never replays the call or revives an old execution epoch. Keep Extension domain state in the Extension's own database.
- Use `host.computers` for native routing. The capability owner resolves the calling context before execution (`computers.md`).

## Extension databases

Open a database only through `await host.open_database(...)`. Never open SQLite files, kernel internals or Session storage directly. Shutdown handlers can still use their open handles. Release closes them, so reopen from the next registration instead of caching across reloads. The kernel owns canonical persistence (`database.md`, `extensions/databases.md`).

## Agent-facing text

This domain owns the bundled-page paragraphs of the `vbot-docs` Skill's page reference (`resources/skills/vbot-docs/references/extension-pages.md`). Before you change, add or delete a sentence of them, read `extensions/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

The Shell Review Decision policy has its sentence reasons in `extensions/shell-review.md` -> Agent-facing text.

Factory Agent-facing texts belong to `resources/extensions/factory/_job_agent_text.py`, `_native_agent_text.py` and `_public_tool.py`; their reasons are in `extensions/factory-agent-facing-text.md`.

## References

Read these only when your task matches - not by default.

- Adding UI contributions, manifest-only Extensions, embedded pages, custom icon geometry or declared page services -> `extensions/presentation.md`
- Authoring an Extension or adapting a runnable template -> `resources/skills/vbot-docs/references/extensions.md` (platform: `resources/skills/vbot-docs/references/extension-platform.md`; pages and owned Sessions: `resources/skills/vbot-docs/references/extension-pages.md`) and `resources/skills/vbot-docs/assets/extensions/`
- Composing manifest-declared usage documents under `resources/extensions/` into `vbot-docs` -> `skills/loading.md`
- Installing or building the public SDKs, including standalone consumers and Python contracts -> `sdk/python/README.md` and `webui/extension-sdk/README.md` (repository-relative)
- Adding or changing hooks, Command/Tool/Recall/Prompt capabilities, page declarations, channel interactions, callback deadlines, detached work, reserved prefixes, collisions or handler payloads -> `extensions/capabilities.md`
- Changing discovery, manifests, `config_documents` validators, records, settings schemas, secret handling, visibility, Provider or Channel registrations, management operations, live Tool catalogs, enable/disable, startup/shutdown, the managed dependency site, full reload or `API_VERSION` -> `extensions/management.md`
- Changing private Session Tool grants, owner-bound Services, Resources, subscriptions, execution groups, Decisions, notifications, prompt inspection, Session lifetime, receipts, Tool payloads, OAuth or Computer routing -> `extensions/host.md`
- Changing how an Extension opens, migrates, snapshots, restores or unregisters its databases -> `extensions/databases.md`
- Changing Computer Use, its Tools, the access mode and app approvals, screenshots and coordinates, the desktop target, or desktop input -> `extensions/computer-use.md`
- Routing an Extension's native capability to the Session's Computer -> `computers.md`
- Restoring the archived Browser Use Extension or locating its replacement -> `extensions/browser-use.md`
- Changing Home Assistant's Tools, connection, wakeword commands, Decision matching, retries or security constraints -> `extensions/homeassistant.md`
- Changing the bundled Shell Review Extension, its Decision policy, preview or execution-review integration -> `extensions/shell-review.md`
- Changing the bundled KeePassXC Secret Source, its settings, unlock, keepassxc-cli calls, entry paths, field mapping, or entry creation -> `extensions/keepassxc.md`
- Changing the bundled 1Password Secret Source, its service account token handling, op calls, vault and item mapping, error classification, or rate-limit caching -> `extensions/onepassword.md`
- Changing the bundled MCP client, transports, callbacks, media preservation, or protocol compatibility -> `extensions/mcp.md`
- Adding or changing an Extension-owned page or configuration editor -> `webui.md` and `webui/extension-pages.md`; editable settings, existing-record forms, and save/navigation behavior also require `webui/autosave.md`
- Changing Swarm profiles, peer coordination, participant delivery/completion, or the Swarms page -> `extensions/swarm.md`
- Changing Project Factories, Leader/Specialists, Jobs, triggers, Job Runs or the Software Factory Dashboard -> `extensions/factory.md`
- Changing Factory participant instructions, continuations or Tool texts -> `extensions/factory-agent-facing-text.md`
- Informing the Model about a background event or state change -> `model-communication.md`
