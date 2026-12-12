# Android

The Kotlin app in `android/` is a vBot Accessor and a phone capability host for an existing server.

## Overview

- `MainActivity` owns the native connection and settings screens, App Lock, incoming shares and a single WebView. The server supplies the WebUI (`webui.md`). No Runtime, local Agent, bundled VPN or cloud relay is involved.
- `VBotApplication` owns the active Server and its native sockets independently of WebView navigation. Switching servers deactivates the old connection, clears browser state and leaves other saved sign-ins available. `LinkService` keeps the link alive in the background only by user choice. Stopping it disables background access. A process restart requires opening the app again.
- `PhoneSettings` owns local consent for this server. `phone/PhoneActions` implements the native part of the three phone Tools. The Computer registry owns registration, Agent grants and routing (`computers.md`). A phone cannot take over a Session's execution target.

## Data Model

`Servers.kt` stores a Device token, name and optional TLS leaf pin in an AES-GCM record per HTTPS origin, with the origin as associated data and a non-exported Android Keystore key. A separate Keystore HMAC key derives a stable registration proof per origin. Re-pairing the same installation recovers its Computer, with Agent grants reset for the new Device. Local grants, background options and VPN preferences belong to the origin. Lock applies to the app. A persisted document tree grant can serve several origins and is released when the last reference goes away. Forgetting a server removes its sign-in and local permissions. When offline, also revoke its Device on the server.

## Interfaces

- `Connection` and `transport/VBotTransport` use the authenticated HTTPS Device endpoints (`access.md`). A scan or pasted setup contains an origin and optional SHA-256 leaf fingerprint, never a credential. The scanner uses Camera2 and ZXing locally. An unpinned server needs Android trust. A paired leaf needs hostname and date validation too. The displayed approval code still needs the operator. Retry failed polls of this request within its lifetime without repeating a write.
- `browser/BrowserHost` redeems a one-time login ticket for a browser Device. Only the paired WebUI can trigger native actions through a user gesture. WebView has no general native bridge. `BrowserFiles` owns operator uploads, camera capture, server downloads and trace export through a document picker. `ShareReceiver` confirms incoming content for a Chat draft and streams files through temporary intercepted requests. No automatic send.
- `transport/PhoneLink` uses `/ws/computers` for hello, capability updates and requests, and `/ws` for notifications. `NoticeFeed` tracks replay and Session work in memory. Alerts carry no message bodies. The foreground service and Session alerts have separate controls. Lock protects the UI and does not change background permissions.
- `vpn/VpnController` delegates to already configured external apps. Direct connection comes first. Only reachability failure can trigger the chosen automatic profile. WireGuard needs tunnel control and the exact tunnel name. Tailscale uses its connect intent. Never replace or stop an active VPN. Background starts need separate opt-in and may require user action.

## Constraints & Gotchas

- Phone Tools need the Agent's Tool policy, an explicit server grant and an advertised local capability. Check the local grant again when executing, before release of results and before writes. Do not retry an uncertain edit. See `tools/phone.md` for Tool arguments, limits, dates and result handling. Android's document providers cannot guarantee atomic writes.
- Browser sign-in, native registration and notifications have separate lifetimes. Do not forward the native bearer to page scripts. Untrusted navigations, a changed leaf or an expired ticket cannot gain native privileges. OkHttp cancellation and TLS cleanup can block even for idle sockets and run off the UI thread.
- Build, SDK versions, signing environment and internal Play delivery are in `android/README.md`. `android/app/src/test` covers the protocol, browser boundary, VPN choices and phone operations. Test the system permission screens, local HTTPS, WebView, notifications and provider behavior in an emulator or on a device. External VPN apps and Play review require separate verification.

## Agent-facing text

`phone/` returns bounded, user-actionable refusals to the calling Tool. Distinguish unavailable access from uncertain writes so the Agent cannot mistake a lost acknowledgement for permission to repeat a change. The Tool descriptions and formatting rationale are in `tools/phone.md`.
