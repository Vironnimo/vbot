# Computers: native protocol

Socket-level bounds of `/ws/computers`, native capability ids and catalogs, and live capability updates. Connection overview: `computers.md` -> Native connection.

## Connection and writes

Protocol 1 opens with native `hello`, installation ownership validation (`computers/registration.md`) and server `welcome`. `call` and `result` correlate by request id on that connection, while `event` carries capability-owned changes. A newer connection of the same installation replaces the old link with a normal close (1000).

Both peers negotiate binary results per connection. The server socket restores one opaque bytes field before registry correlation. For framing and text fallback see `desktop/computer-sharing.md` -> Connection and execution.

Only the currently connected instance for an id receives requests. Both peers bound individual socket writes to 15 seconds. A stalled writer loses its connection, just as on disconnect: pending requests fail and late results belong only to the original connection. Replacing a connection cancels its I/O before closing it. Native capability events must name a capability that connection advertised; the registry supplies the trusted Computer and instance identity, and reserves `connected`/`disconnected`/`removed` for its own lifecycle.

The registry queues a call's compact JSON text together with its request id. Unpaired UTF-16 code units travel as JSON escapes so the text frame remains valid UTF-8. Admission still enforces the limit on the spaced, ASCII-escaped form. Cancellation, timeout and phone access withdrawal free queued frames even while an earlier write is blocked. Remaining calls keep their order. The socket checks the id again before sending.

For `call_sync`, a serving Event Loop that stopped before submission means `computer_offline`. A worker timing out after submission reports the same `computer_timeout` as the request's own deadline, with the same uncertain effects.

Only a paired Android Device can send `hello.platform = "android"` and it can register only that platform (`access/accessor-contracts.md`). Phones use protocol 1 with the same registration key, `registered_id` and bounded request transport. The live offer accepts an empty list or a subset of `extension:android:files`, `extension:android:calendar` and `extension:android:contacts`. Dropping an offer withdraws that capability's pending calls. Phones cannot publish capability events and `phone_agents_changed` is reserved for the registry.

## Capability ids and updates

Custom native capability ids are owner-qualified (`extension:<percent-encoded-owner>:<local-name>`); legacy builtin ids and stored Generation 1 registrations remain valid. `core/utils/native_capabilities.py` is the lightweight shared identity/transport contract. Capability catalogs are byte-bounded (256 KiB of serialized ids), not limited to 32 entries; the separate user-chosen 32-Computer registration limit still applies. Desktop's local reload preserves unchanged handlers and their incarnation; changed handlers retire within that scope, and capability owners must refuse stale resource ids themselves.

Protocol 1 welcomes advertise `capability_updates: 1`. A `capabilities` frame replaces only that connection's live offer, validates the same id/byte bounds, and publishes `capabilities_changed` through the existing Computer resource bridge. It preserves the connection, incarnation and unrelated pending replies. Persisted capabilities remain the last successful hello's metadata until the next normal registration; all live resolution uses the current offer. The event name is reserved from capability-owned events. Older servers without the welcome feature cannot apply live Desktop reload.
