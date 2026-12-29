# Android

The Kotlin app in `android/` is a vBot Accessor and a phone capability host for an existing server. It requires HTTPS in Access Mode `authenticated`, even on a private network (`access.md`).

## Overview

- `MainActivity` owns native connection and settings screens, App Lock, incoming shares and one WebView. The server supplies the WebUI (`webui.md`). There is no local Runtime, Agent, bundled VPN or cloud relay.
- `VBotApplication` owns the active server and its native sockets independently of WebView navigation. A server switch deactivates the old connection and clears browser state while keeping other saved sign-ins. Only the user can enable background access through `LinkService`. App Lock protects the UI across all saved servers without changing background permissions.
- `PhoneSettings` owns local consent per server. `phone/PhoneActions` implements native phone Tool operations. The Computer registry owns registration, Agent grants and routing (`computers.md`). A phone cannot be the execution target of a Session.
- Only the private `handy` build includes `HandyService` and app discovery. `HandyAccess` binds temporary consent to the active connection and a single selected app. The debug and Play builds use `src/standard`, where this grant is absent. Keep the manifests separate.

## Data Model

`Servers.kt` isolates encrypted sign-ins, local grants, background options and VPN preferences by HTTPS origin. Re-pairing the same installation can recover the Computer but resets server-side Agent grants for the new Device. A persisted document tree permission can serve several origins. Release it only after the last reference goes away. Forgetting a server removes its sign-in and local permissions. If offline, also revoke its Device on the server.

## Interfaces

- `Connection` and `transport/VBotTransport` use Device endpoints. Setup data names a server and optional certificate fingerprint, never a credential. Try a direct connection first. Only a reachability failure permits automatic VPN handoff.
- `browser/BrowserHost` redeems a one-time login ticket for a browser Device. Native navigation actions require a user gesture from the paired WebUI. WebView has no general native bridge. HTTP errors on linked files stay in WebView so Back can return to Chat.
- `BrowserFiles` owns uploads, camera capture, server downloads and trace export through a document picker. `ShareReceiver` confirms incoming content for a Chat draft and streams files through temporary intercepted requests. No automatic send.
- `transport/PhoneLink` uses `/ws/computers` for registration, capabilities and requests, and `/ws` for notifications. The foreground service and Session alerts have separate controls. Alerts carry no message bodies.

## Constraints & Gotchas

- Phone Tools need the Agent's Tool policy, an explicit server grant and an advertised local capability. `PhoneLink` negotiates support (`computers/native-protocol.md`). Check the same local grant and uninterrupted offer when executing, before effects and before releasing results. Never replay an uncertain effect. See `tools/phone.md` for Tool contracts. Android's document providers cannot guarantee atomic writes.
- Browser sign-in, native registration and notifications have separate lifetimes. Do not forward the native bearer to page scripts. Untrusted navigations, a changed leaf or an expired ticket cannot gain native privileges. OkHttp cancellation and TLS cleanup can block even for idle sockets and run off the UI thread.
- Pending writes must not reactivate an old server or restore a withdrawn folder grant. App Lock stays effective while a request to disable it is pending.
- Build, SDK versions, signing environment and internal Play delivery are in `android/README.md`. `android/app/src/test` covers the protocol, browser boundary, VPN choices and phone operations. Test the system permission screens, local HTTPS, WebView, notifications and provider behavior in an emulator or on a device. External VPN apps and Play review require separate verification.

## Agent-facing text

`phone/` returns bounded, user-actionable refusals to the calling Tool. Distinguish unavailable access from uncertain writes so the Agent cannot mistake a lost acknowledgement for permission to repeat a change. The Tool descriptions and formatting rationale are in `tools/phone.md`.

## References

- Changing origin storage, sign-in, pairing, TLS trust, server switches, App Lock, VPN, reconnects, background service, notifications or private app control -> `android/server-link.md`
- Changing Device admission, credential expiry or revocation -> `access/accessor-contracts.md`
- Changing registration or server-side phone grants -> `computers/registration.md`
- Changing how native phone errors reach the Model in Tool results -> `model-communication.md`
