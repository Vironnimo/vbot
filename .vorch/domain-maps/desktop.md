# Desktop

Desktop embeds the server's WebUI in pywebview and adds native capabilities for the lifetime of the app.

## Overview

`desktop/` owns the native shell. Closing its main window ends Desktop including Quick Chat and local execution. Desktop never manages server processes. The Windows installer, tray and GUI shortcut belong to `cli/application/` (`cli/application.md`).

A shell-owned Connection screen handles first run, launch failures and pairing. Desktop can connect to a local or LAN server over HTTP or to an HTTPS address. It reconnects to the last-used target without silently defaulting to localhost. The connected WebUI exposes the local server list under Settings -> System -> Connection.

For Access Mode `authenticated`, `desktop/access.py` uses the installation's local access token for its own server over loopback or a paired Device token for its HTTPS origin. The window opens the login ticket natively (`desktop/sign-in.md`).

Desktop Voice (`desktop/wakeword/`) and Desktop dictation (`desktop/dictation/`) share `desktop/speech/`. The active server transcribes. For Live voice the WebUI handles call media and the server owns the call (`model_tasks/live.md`).

The app can share native capabilities with its selected server even when minimized. Terminal and Computer Use register through the same local Extension manifests as installed additions (`desktop/extensions.py`, `desktop/execution.py`). Keep Runtime, Agents and server services on the server. Desktop can reuse native primitives and utilities from `core`, including process and id helpers, screenshot rules (`core/utils/screenshots.py`) and verified pinned downloads (`core/utils/model_files.py`). The import boundary is enforced by `tests/desktop/test_main.py` (`test_desktop_stays_a_thin_client_of_the_server`).

## Terms

For the Windows installation shape, see GLOSSARY -> Desktop Client.

### Connection screen
The Desktop shell's own native in-window screen for choosing a server and showing connection and sign-in failures (`desktop/connection.md` -> Connection screen). Not a WebUI page: the same window shows the WebUI only once connected.

### Desktop Voice
The on-device wake phrase listener, called Voice in Settings. Each active wakeword model represents a phrase (`desktop/voice.md`). Distinct from Live voice and the Chat microphone, which also work in browsers.

### Desktop dictation
A global shortcut to insert the raw transcript at the focused app's text cursor (`desktop/dictation.md`). It works outside the page, independently of the Chat microphone and Terminal dictation, and sends nothing to an Agent.

### Phrase action
What a wake phrase triggers on the current server, either a spoken command for an Agent or a request to start or toggle Live voice (`desktop/voice.md` -> Stored settings).

## Interfaces

- `vbot desktop` launches `desktop/main.py` (`cli/server-lifecycle.md` -> Local accessor actions). The packaged Windows shortcut runs `vBot.GUI.exe desktop` without a console. Only packaged launches can restart into an activated update (`desktop/update-restart.md`).
- `--open-session AGENT_ADDRESS SESSION_ID` targets the first WebUI navigation (`desktop/connection.md` -> Launch target). On Windows a second launch for the same config directory focuses the running window and hands it any Session request. It never silently switches that window to another server (`desktop/window.md` -> Request handoff).
- Desktop preferences survive updates and reinstalls. They belong in the per-user config directory, separate from server state except for checkout isolation (`desktop/window.md` -> Single instance). Windows uses `%APPDATA%\vbot`, other platforms `$XDG_CONFIG_HOME/vbot` or `~/.config/vbot`. Store Device tokens beside `settings.json` in `device-tokens.json`, never in settings.
- Each settings section has one owner. Use `desktop/settings.py`'s `read_section(key)` and `update_section(key, mutate)`. The mutator gets an isolated copy and returns a whole section. An unchanged section or raising mutator causes no write. An unreadable or invalid document cannot be overwritten by a mutation. Write errors propagate so the bridge rejects the call.

### Python<->JS bridge

The main window keeps a single `DesktopBridge` (`desktop/bridge.py`) as its pywebview `js_api` across the Connection screen and WebUI. Quick Chat uses a separate restricted `QuickChatBridge` (`desktop/quick_chat/popup.py`). Calls run on separate threads. Keep implementations thread-safe and return plain serializable results.

- Bind calls and replies to the selected server document or the shell Connection screen (`desktop/_webview_bridge.py`). Any selected server can supply a page. Gate privileged actions such as reading local data, changing servers or sign-ins, installing software or starting processes through `PagePermissions` or the Connection screen key.
- Never expose a sign-in credential or login ticket to page JavaScript. Do not navigate based on what the WebUI displays. Never replace the calling document inside a bridge method. The Promise callback lives there. Let JavaScript await the prepared result, then navigate or render errors with `textContent`.
- pywebview injects its API asynchronously. Keep capability gates closed until the live bridge answers. Use stable error codes for expected failures (`desktop/bridge.md` -> Error contract).

### Page pushes

Send native window events to the page only through `desktop/page_events.py`'s `PageEventDispatcher`. Each window has a dedicated bounded queue and worker so producers do not wait on the page. Never call `Window.evaluate_js` from a bridge method or the GUI thread. It blocks and can deadlock the GUI. Origin-bound pushes check their destination in the target document (`desktop/bridge.md` -> Page pushes).

## Conventions

- Both windows load the same WebUI at `/`, with a query flag for Quick Chat. Keep the Connection screen shell-rendered and English-only. The WebUI owns Back/Forward (`webui/app-shell.md` -> Navigation).
- Use `PathField` for server paths (`webui.md` -> Ownership). Never add a native folder picker for them because the server can be remote. Use `DesktopSystemActions` for native clipboard, external browser and Explorer access (`desktop/window.md` -> Native system actions).
- Desktop HTTP clients (probe, Voice, dictation, sign-in) use `trust_env=False` so proxies and `.netrc` cannot divert audio, transcripts or RPC bodies. `desktop/_http.py` shares httpx's CA bundle for HTTPS without environment overrides. Plain HTTP loads no trust anchors.

## Constraints & Gotchas

- Keep pywebview and native dependencies lazy (`pyproject.toml`, `[desktop]`). Non-GUI workflows must run without pywebview. Disabled Voice must not load audio or ML packages on startup. Start probing and optional services only once the window is visible.
- Wake phrase detection runs locally. No microphone audio from that listener leaves the device or persists before a match. Only the command recording is uploaded. Dictation uploads only its own take. Changes to capture and device discovery affect both features (`desktop/voice.md` -> Capture and microphones).

## Agent-facing text

Native execution refusals can reach Tool results. Their reasons live in `desktop/computer-sharing.md` -> Agent-facing text; capability-specific texts remain with Terminal and Computer Use.

## References

Read these only when your task matches - not by default.

- Sharing this computer, native capabilities, Extension declarations, grants, reconnects or cleanup -> `desktop/computer-sharing.md`
- Launch target, `--open-session`, waiting, probing, Connection screen, remembered servers or server switches -> `desktop/connection.md`
- Window startup, Win32 bindings, single instance, launch handoff, config directory, title, icons, sizing, zoom, taskbar badge, DPI, context menu, system actions, settings store or logs -> `desktop/window.md`
- Bridge calls, capability discovery, page policy, confirmations, errors or page pushes -> `desktop/bridge.md`
- Desktop Voice or shared speech core, including imports, callbacks, microphone locks, capture, echo, ducking, models, calibration, routing, commands, mock mode and dependencies -> `desktop/voice.md`
- Live voice, phrase action, shortcut, Live hold, secure origins, autoplay or microphone permission -> `desktop/live-voice.md`
- Desktop dictation, shortcut, recording, paste, cues, failures or Live hold -> `desktop/dictation.md`
- Windows Quick Chat, second window, title bar button or screenshot consent -> `desktop/quick-chat.md`
- Packaged update restart, handoff or restored state -> `desktop/update-restart.md`
- Sign-in, pairing, `--server-data-dir`, local access token, Device tokens, login ticket, WebView profile, 401 handling or forgetting sign-ins -> `desktop/sign-in.md`
- Changing how native refusals reach the Model in Tool results -> `model-communication.md`
