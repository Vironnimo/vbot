# Computers: registration

How Desktop registrations are stored, recovered, taken over and refused, and how cancellation settles registry writes. Identity summary: `computers.md` -> Identity and storage.

## Registration rules

`_store.py::ComputerStore` owns the Generation 1 document `access/computers.json` (kind `computers`): a named collection keyed by id, with name/platform/capabilities, the admitting principal's actor and a SHA-256 registration-key hash. The server allocates the routing id for a new registration. A protocol-1 client retrying its original id and key recovers the same assignment, including after restart or a lost welcome. Existing records retain their ids. Registration is durable before the connection becomes visible. The registration key proves the installation: a different key is `computer_identity_conflict`, and an id or Device token alone cannot replace another installation. With the right key a changed sign-in takes the registration over (for example `open` to a paired Device), except that an `open` connection cannot take over one registered with a sign-in (`computer_sign_in_required`). A new or renamed registration needs a name that no other registration uses, compared case-insensitively after whitespace collapsing (`computer_name_taken`), and never `Server` (`computer_name_reserved`); a stored name stays usable when unchanged. At most `MAX_COMPUTERS` (32) Desktop registrations exist (`computer_limit_reached`); a registered one still reconnects at the limit (user decisions 2026-10-26).

## Cancellation

Cancellation waits for an admitted registration or removal write to settle and publishes any completed change before propagating. A cancelled connection keeps its saved identity offline and closes any replaced connection; it never leaves a live connection without a socket owner. The server's lifespan bridges registry lifecycle events to the shared event bus, including changes completed after request cancellation.
