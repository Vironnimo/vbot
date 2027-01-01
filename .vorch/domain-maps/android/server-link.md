# Android server connection and background access

## Pairing and trust

`Connection.kt` accepts a pasted origin or setup data. `scanner/QrCapture.kt` decodes QR codes locally using Camera2 and ZXing. The optional SHA-256 fingerprint pins the leaf certificate. An explicit fingerprint must match the saved pin to reuse a sign-in. To add or change a pin, forget that server and pair again.

Without a pin the server needs Android trust. Even a paired leaf needs a valid date and hostname. The browser independently checks the origin and certificate. A publicly trusted replacement leaf can load without an SSL error callback, so `browser/BrowserHost` also checks the leaf before granting native actions or delivering shares (`transport/Endpoint.kt`, `browser/BrowserOrigin.kt`).

Automatic VPN retries during setup apply only to the initial status check. A manual retry supersedes a delayed VPN retry. Never repeat a pairing start automatically. The operator must approve the displayed code. If polling fails transiently, retry the same request with its original poll secret within its lifetime, respecting the server's wait.

## Storage and selection

`Servers.kt` stores a Device token, name and optional leaf pin in an AES-GCM record with the HTTPS origin as associated data and a non-exported Android Keystore key. A separate Keystore HMAC key derives a stable registration proof per origin. The proof identifies the installation independently of its Device token (`computers/registration.md`).

`Servers` serializes sign-in reads and writes, App Lock changes and folder permission changes on an application worker. `VBotApplication` owns an approved sign-in until storage settles, across Activity recreation. Order a forget after previously submitted writes. Selection follows UI order. A late folder grant must still match the active server and its current folder revision. Keep the lock effective during a disable request even when the system credential screen hides the app.

## Connection lifetime and VPN

Stopping background access with the notification's Stop action disables it. A process restart requires opening the app again. A failed link's pending retry survives a pause. After the server's wait, `VBotApplication` rechecks foreground or permitted background access. `auth_required` clears the sign-in. A temporary `devices_unavailable` or rate limit keeps it for retry.

`vpn/VpnController` delegates to configured external apps. WireGuard requires tunnel control and the exact tunnel name. Tailscale uses its connect intent. Never replace or stop an active VPN. Background starts require enabled background access, a running `LinkService` and separate opt-in for the preferred profile. Android may require user action.

## Notifications

`transport/NoticeFeed` tracks replay and Session activity in memory. Match replies to idle by `work_span_id`, using the span start only for servers without ids. A later cancellation supersedes that reply even when the operator's stop is itself silent (`sessions/runs.md`). Check terminal ordering so a late stop cannot erase a newer reply.

`LinkService` and `Alerts` share `NotificationActions` for the active server selection. Switching servers invalidates pending Stop actions and Session destinations. Each Session address (Agent including Project, Session id) reuses one opaque Android notification tag and action until opened. Beyond 64 destinations withdraw the least recently updated alert with its destination.

`PhoneIntents` opens fixed clock/map intents only from a visible vBot Activity. In the background it posts an opaque single-use notification for local review after App Lock. Keep the alert visible through unlock so a tap cannot fail the delivery check. Withdraw it when review starts and filter obscured touches on the confirmation button. A posted request has completed its server call. Removing the Agent grant stops future requests but does not retract that local prompt. A pending request blocks another of its kind until dismissed, confirmed or expired. Recheck the original offer and local grant at confirmation. Expire after five minutes or by the alarm time, clear on background stop or detach, and never log the place or label.

## Temporary app control

Only the private APK can publish `extension:android:use`. Enabling Android Accessibility alone grants nothing to the server. `HandyAccess` requires local confirmation of one eligible app installation, an active background connection and a verified Stop notification. Keep the grant in memory for at most ten minutes. Invalidate it on Stop, screen lock/off, disconnect or service loss. A new grant cannot reuse queued work or references. The selection covers visible accounts and profiles for that package.

`HandyService` inspects the selected, focused application window on demand. Events invalidate captures without retaining content. `HandyScreen` skips password and marked sensitive subtrees. Each one-use reference belongs to one grant, window, revision and bounded inspection. Recheck the tree, node, window and access before acting. Keep callbacks and the Stop control responsive while the phone worker waits on Android. See `tools/phone.md` for the wire result.
