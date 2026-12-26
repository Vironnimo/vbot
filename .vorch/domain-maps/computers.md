# Computers

## Overview

`core/computers/computers.py` provides the Runtime's `ComputerRegistry`. It binds native connections to durable identities, resolves Session execution targets, checks per-Agent phone grants and correlates bounded requests, results and events. Native process ids, windows, screenshots and application state belong to the capability owner.

Capability owners keep their semantics: Terminal manages processes and output (`tools/terminal.md`); Computer Use manages target approval, screen references and input (`extensions/computer-use.md`). `server/_computer_socket.py` owns the native transport, and `desktop/execution.py` owns local consent, handler factories and the connection lifetime (`desktop.md`). Session persistence and operator changes of selection belong to `sessions/lists-and-metadata.md` and `server/session-agent-rpcs.md`.

Shared terms Computer, Device, Session and Tool live in `.vorch/GLOSSARY.md`.

A Project or Session can bind an SSH working directory (`ssh.py::SshDirectory`). Its Computer id identifies the exact SSH host argument including login. SSH uses its own transport, separate from native registration (`computers/ssh.md`). File and process Tools still own operation semantics.

## Identity and storage

- `server` is the local execution target, always online in the registry. Its native capability owners execute locally; `ComputerRegistry.call` routes only to Desktop connections. The server advertises Terminal everywhere and Computer Use on Windows.
- Native app identities are `pc_` ids. A name is display metadata, not ownership; ids survive a network reconnect and server restart. A native app process supplies an `instance_id`, distinct from its durable Computer id; the registry also has a per-start `server_instance` so native clients can discard process state whose server owner has restarted.
- The server assigns the routing id. Registration in `access/computers.json` must be durable before publication. An installation proves ownership with a registration key, never an id or Device token alone. Restoring data snapshots or configuration backups cannot roll ownership back (`json-documents.md`).
- Socket admission and installation ownership are separate even for an `open` principal in `local` or `lan` mode. Desktop protects the registration key in its per-server credentials (`desktop/computer-sharing.md`).
- Stored Computers start offline. An invalid or unreadable store disables registration without overwriting it or disabling the local server.

## Selection and routing

Android phones are never Session execution targets. `ComputerRegistry.call_phone` requires the calling Identity Agent's own grant for that phone and the capability currently shared by its Android app. The generic `resolve`, `call` and `call_sync` paths reject phones. See `computers/registration.md` for grant administration and `tools/phone.md` for Tool policy and operations.

`policy.py::normalize_execution` reads the default `computer_id` and `allowed_computer_ids` from Session `execution` metadata. Absent metadata selects only the server for local work. An explicit empty set stays empty and an invalid selection never falls back to the server. An SSH working directory restricts execution to its bound Computer, subject to any explicit grant (`working_directory_execution`). Session owners preserve unknown metadata.

`resolve(context, requested_id, capability)` uses the exact saved Computer id when the call omits a Computer. An explicit Tool argument accepts an exact registered id or one unambiguous case-insensitive full name, then requires that id in the Session's allowed set, an online connection, and the requested shared capability. A removed Session default stays unavailable even when another Computer has that id as its name. Agents cannot grant themselves another Computer by passing its id.

Unknown-target errors list only registered execution ids enabled for the Session. For a disabled explicit target, offer the selected Computer only if authorized, online and capable.

Capability consumers resolve before execution and retain the selected id. State tied to a native process or desktop also retains its `instance_id`: later `call` operations can require that same instance. A reconnect of the same app can resume capability-specific reads; a replacement instance refuses the old state before sending. Capability owners decide how to reconcile their own output and resources. Grants are checked again whenever retained state reports back: a Session that loses a computer stops receiving output from it (Terminal deliveries: `tools/terminal.md` -> Computers and Desktop execution).

`call` runs on the serving Event Loop. `call_sync` is for native workers and refuses that loop. Requests have bounded frames, queues, pending calls and wait time. Pre-send refusals guarantee nothing was sent. On timeout or connection loss effects are unknown. Never replay mutations. Cancellation discards pending and unsent requests for that call without rolling back accepted work.

## Native connection

`/ws/computers` requires an admitted principal, rejects browser Origin headers and follows Device revocation and expiry (`access.md`). The registry and socket route capability names and payloads without interpreting them. Extensions use `host.computers` (`extensions/host.md`). Native handlers live in the running Desktop app. Disconnect and close have different effects on retained resources (`desktop/computer-sharing.md`).

`computers.list` exposes public descriptions. Registry lifecycle changes publish `resource_changed(kind="computers")`. Removal is for offline registrations only. Sessions keep the unavailable id, remote Terminals pinned to it end, and registering again needs a new id and grant (`computers/registration.md`).

## Lifecycle and evidence

Runtime constructs the registry before TerminalManager, injects it there and into Extension hosts, and closes it after TerminalManager so active terminal cleanup still has its connection (`runtime/lifecycle-steps.md`). Registry mutation and publication stay on the serving Event Loop; durable registration writes run on a bounded worker. Async shutdown waits for an admitted mutation to settle and refuses queued mutations; cancellation never leaves a live connection without a socket owner (`computers/registration.md` -> Cancellation).

The behavior contracts live in `tests/core/computers/test_computers.py` (exact policy, durable ownership, reconnect fencing, bounded request lifetime and no replay), `tests/server/test_computer_socket.py` (admission, correlation, cancellation and disconnect), and the native owners' Desktop/Terminal/Computer Use tests.

## Agent-facing text

This domain owns the selection and request failure messages in `core/computers/computers.py` that native capability Tools surface. Before you change, add or delete a sentence of them, read `computers/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read these only when your task matches - not by default.

- Changing Computer selection or remote-request failure wording -> `computers/agent-facing-text.md`
- Changing native registration, ownership recovery, storage, sign-in takeover, name or count limits, removal, phone grants or registry cancellation -> `computers/registration.md`
- Changing the `/ws/computers` handshake, result framing, socket write bounds, capability ids, catalog limits or live capability updates -> `computers/native-protocol.md`
- Changing SSH directory validation, SFTP, SSH process launch or host requirements -> `computers/ssh.md`
- Adding a native capability or changing Desktop sharing consent, credentials, handler lifetime or reconnects -> `desktop/computer-sharing.md`
- Changing native Terminal ownership, reconnect output or process identity -> `tools/terminal.md`
- Changing Computer Use targets, approvals, screen references or input -> `extensions/computer-use.md`
- Changing persisted Session execution selection, operator updates or delegation -> `sessions/lists-and-metadata.md`, `server/session-agent-rpcs.md` and `subagents/delegation.md`
- Changing access-guard admission, principal identity or Device revocation -> `access.md`
