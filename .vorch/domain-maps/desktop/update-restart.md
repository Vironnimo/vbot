# Desktop update restart

Read when changing how a packaged Desktop notices a newly activated version, restarts into it, or restores its window afterwards. Owner: `desktop/restart.py` (`DesktopRestart`), wired in `desktop/main.py`; the successor claim lives in `desktop/_windows.py`. The WebUI side (banner, preparing the restart) is `webui/app-shell.md`; version activation is `cli/application.md`.

## Relaunch contract

- Only a packaged launch restarts. `cli/application/desktop.py` (`open_desktop`) passes `VBOT_DESKTOP_RELAUNCH` = JSON `{version_file, version, command}`: the installation's absolute `active-version` path, the version id this Desktop runs, and the command that launches the active version (`[<install>/vBot.GUI.exe, "desktop"]`). `restart.relaunch_contract()` accepts it only when the file and the command's first element are absolute, the version id is safe and the command is non-empty; anything else (and every source run) means no restart support, and the launch never reads a restart request.
- The relaunch goes through the stable bootstrap, never a versioned path, so the successor always runs whatever version is active at that moment. `desktop/restart.py` spawns it itself (new process group, no window, breakaway from the job when allowed, all std streams to `DEVNULL`); Desktop owns its process lifecycle independently of the server.

## Pending detection and status

- A daemon watcher (`vbot-desktop-restart`, started after the window is shown, stopped first on shutdown) checks the version file right away and then every `VERSION_POLL_SECONDS` (5 s), every `DUE_POLL_SECONDS` (1 s) while an automatic restart is due; an unchanged mtime/size is not re-read. The Desktop is *pending* while the active id differs from the running one. Each change publishes the status and resets `failed` and the retry delay (a failure belongs to the version it tried to start), so a newly active version is due at once.
- Status `{pending, restarting, failed}` reaches the page as `getDesktopUpdate()` and the push `vbot-desktop-update` (one waiting snapshot, replaced by a newer one).

## Restart triggers

Local Terminals add an unbounded automatic hold, before the ordinary Voice/page grace below. Every restart checks `ComputerSharing.prepare_restart`, which refuses while Terminals run and fences new native calls once admitted. An explicit request then reports `computer_terminals_running`; a failed handoff calls `resume` to release that fence. The app-close warning remains the manual way to end local work (`desktop/computer-sharing.md`).

- **Requested:** `restartDesktop()` starts the handoff and resolves `{accepted: true}` immediately; the outcome arrives as status pushes. It rejects with `no_update_pending` when nothing newer is active and `restart_unavailable` without a relaunch contract. A second request during a handoff is a no-op. The WebUI flushes autosave and the composer before calling it.
- **Automatic:** every activation comes from an update the user started, so the restart is due as soon as the Desktop is pending and not restarting (after a failure, once its retry delay passed); there is no idle or foreground condition. Voice recording or calibrating (`VoiceController.is_busy`; an error counts as busy) or a running dictation (`DictationController.is_busy`) delays it until that ends, for at most `RESTART_GRACE_SECONDS` (15 s). Then the page is asked once with the cancelable push `vbot-desktop-restart` (`detail` `{reason: "update"}`, at most one waiting). A page that acknowledges with `preventDefault()` saves its edits and calls `restartDesktop()` itself; it cannot decline. Without that call within `RESTART_GRACE_SECONDS` of the request (also when the page never answers, or an older WebUI declines), the Desktop restarts on its own (`reason=page_timeout` in the log). An unhandled push (connection screen, an older remote WebUI without the handler, no window) restarts at once (`reason=update`).
- A failed handoff sets `failed` and delays the next automatic attempt by `FAILED_RETRY_SECONDS` (60 s), doubling with every further failure of the same version up to `FAILED_RETRY_MAX_SECONDS` (10 min): a transient failure (such as a first start slower than the handoff timeout) gets a quick second try, and a version that cannot start is not relaunched every minute. Only the page request for the current attempt can trigger an automatic restart. A manual request may retry at once.

## Handoff protocol

1. The old Desktop writes `<config-dir>/restart-request.json` atomically: `{created_at, nonce, server: {host, port}, location: "#...", window: {state, width, height, x?, y?}}` (nonce = 32 hex characters, fresh per attempt), then runs the relaunch command.
2. The successor (`launch_desktop`, contract present) takes the request (reads and deletes it). It is valid for 120 s in either direction, at most 16 KiB, with an alphanumeric nonce of 16-64 characters; an invalid server, location or placement (including a non-string window state) is dropped individually and the nonce alone still completes the handoff. A request server replaces any launch target and Session link.
3. The successor calls `claim_desktop_instance(handoff=nonce)`: finding the guard held, it writes the activation request `{"handoff": nonce}`, signals, and polls the mutex for up to `HANDOFF_CLAIM_TIMEOUT_SECONDS` (30 s). Without the guard by then it logs a warning and exits without a window (`launch_desktop` returns `False`).
4. The old Desktop's activation listener routes a `handoff` request to `DesktopRestart.accept_handoff`, never to focusing; only the current attempt's nonce counts. It then destroys its window; the normal shutdown releases the guard.
5. The successor claims the guard and opens the request's server with the location appended to the first navigation, at the recorded placement. A server still starting after the update is waited for (`desktop/connection.md` -> Launch wait).

The old window closes only after step 4. The attempt fails if the signal times out after `HANDOFF_TIMEOUT_SECONDS` (60 s), the relaunch process exits nonzero first, or closing the old window raises an error. Failure removes the request when it still holds this nonce, releases the native execution fence and shows the failure in the open window. When the Desktop closes, it discards an outstanding request. A delayed page response or a handoff still collecting window state cannot launch a successor after shutdown begins. A successor already waiting on the instance guard can open when a manual close releases the guard.

## Restored state

- **Server:** `ConnectionController.active_target()` (the last prepared connect). The connection screen restores as the saved-server default.
- **Location:** the page URL fragment (`get_current_url()`, only when it belongs to the active server), printable, whitespace-free, at most 2048 characters, starting with `#`. The WebUI owns what a fragment means.
- **Placement:** logical size and position for a normal window; a minimized or maximized window records only its state and its current normal restore size (its reported position is meaningless, e.g. Windows' -32000), and the successor centers it and opens it in that state. `WindowState.placement` reads the current window, never a previous launch's saved size (`desktop/window.md` -> Window sizing). Positions outside -20000..100000 are dropped. The placement is not persisted to `settings.json`; close stores only the normal size.

## Gotchas

- Restart only takes effect for Desktops launched by an installation whose `open_desktop` passes the contract; a Desktop started by older code has no contract and keeps running its version until closed.
- The successor must not touch the page or Voice before it owns the guard: two processes would share the WebView2 profile and compete for the microphone and the global shortcut.
- The automatic restart does not wait for the user: an unsaved new Cron job is discarded and a running Live voice call ends. The page saves pending edits for at most `AUTOSAVE_STILL_SAVING_MS` (12 s); keep that below `RESTART_GRACE_SECONDS` (15 s), or the Desktop restarts while the page still saves.

## Tests

`tests/desktop/test_restart.py` (contract validation, request round trip and expiry, pending detection, handoff success and failure with the growing retry delay, automatic restart through the page or its timeout, Voice delay), `test_windows.py` (successor claim), `test_main.py` (successor launch restoring server, location and placement), `test_page_events.py` (update and restart pushes), `test_bridge.py` (restart capability and methods), `tests/cli/application/test_host.py` (relaunch contract from `open_desktop`).
