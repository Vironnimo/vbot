# Computers: registration

How native registrations are stored, recovered, taken over and refused, and how cancellation settles registry writes. Identity summary: `computers.md` -> Identity and storage.

## Registration rules

`_store.py::ComputerStore` owns the Generation 1 document `access/computers.json` (kind `computers`): its `computers` array holds registrations indexed in memory by id, with name/platform/capabilities, the admitting principal's actor and a SHA-256 registration-key hash. The server allocates the routing id for a new registration. A protocol-1 client retrying its original id and key recovers the same assignment, including after restart or a lost welcome. Existing records retain their ids. Registration is durable before the connection becomes visible. The registration key proves the installation: a different key is `computer_identity_conflict`, and an id or Device token alone cannot replace another installation. With the right key a changed sign-in takes the registration over (for example `open` to a paired Device), except that an `open` connection cannot take over one registered with a sign-in (`computer_sign_in_required`). A new or renamed registration needs a name that no other registration uses, compared case-insensitively after whitespace collapsing (`computer_name_taken`), and never `Server` (`computer_name_reserved`); a stored name stays usable when unchanged. At most `MAX_COMPUTERS` (32) native app registrations exist (`computer_limit_reached`); a registered one still reconnects at the limit (user decisions 2026-10-26).

If the registration file cannot be written, including when the filesystem denies access, the server reports `computer_registration_failed` and keeps any previous connection live.

`ComputerStore` writes through the validated owner-only atomic JSON writer and preserves unknown fields. `doctor config` validates this document. Storage exclusions and unreadable-file behavior are in `computers.md` -> Identity and storage.

## Removal

Settings -> Computers calls `computers.remove {id}` (`server/rpc/computer_methods.py`). It requires an operator request principal. In-process Agent or Live dispatch has none. `ComputerRegistry.forget` refuses `server` and connected Computers. After deleting the stored registration it drops the offline entry and emits `removed`. Even a client presenting the forgotten id gets a new routing id on registration. Session and Terminal consequences are in `computers.md` -> Native connection.

## Android grants

A phone uses the same registration owner and key proof. An Android registration cannot change to Desktop or vice versa. Its Generation 1 record stores `platform: "linux"` plus the optional `android_agents` map so older readers still recognize every Computer. The map's presence, even empty, identifies Android. The registry and public descriptions expose `platform: "android"`. A new pairing with a different Device id clears the map. Forgetting the Computer removes all its grants.

Only a signed-in operator can call `computers.phone_agents {id}` or `computers.set_phone_agent {id, agent_id, created_at, allowed}`. Both return `{agents: [{id, name, created_at, allowed}]}`. Operator requests exclude in-process dispatch, Extension service calls and the Agent CLI marker. After a durable decision the registry emits `phone_agents_changed`, bridged to `resource_changed(kind="computers")`.

The map binds each Agent id to its persisted creation timestamp. The roster excludes built-ins and uses `AgentStore.identify` to establish missing legacy stamps. The setter checks the displayed incarnation under the Agent lifecycle lock. Renaming the id or archiving the Agent stops matching. Only the same identity restored under the same id matches again. A new Agent reusing the id never inherits the grant.

`call_phone` checks the current Identity Agent from ToolContext independently of Session execution. Project Agents cannot borrow the grant. Selection accepts the exact registered id or a case-insensitive full name. Omission requires exactly one granted phone, even when some are offline. The registry checks the Agent grant and the phone's shared capability before dispatch and again before returning a result. Withdrawing a grant or capability interrupts affected pending calls and suppresses queued sends. Keep the request bound to that grant and connection through the final check. Reconnecting or re-sharing cannot release a reply from before the withdrawal. Work already delivered can have taken effect.

## Cancellation

Registry listeners run synchronously. A failure or cancellation raised by one listener cannot interrupt the lifecycle operation or suppress later listeners.

Cancellation waits for an admitted registration or removal write to settle and publishes any completed change before propagating. A cancelled connection keeps its saved identity offline and closes any replaced connection. The `disconnected` event identifies the link that ended. Listeners reading the registry during that event already see the newly saved offline registration. The server's lifespan bridges registry lifecycle events to the shared event bus, including changes completed after request cancellation.
