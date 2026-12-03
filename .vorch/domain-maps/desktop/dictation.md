# Desktop dictation

Read for work on Desktop dictation (`desktop/dictation/`): the stored `dictation` settings, the toggle and hold shortcut, Escape, the take flow and its pieces, the audio cues, pasting through the clipboard and its fallbacks, the status and failure codes, and the Live hold and wake phrase pause during dictation. The shared microphone setting, capture, and speech server client are in `desktop/voice.md` (Capture and microphones, Server client); the shortcut registration is in `desktop/live-voice.md` -> Hands-free starts; the Desktop root map is `desktop.md`.

## Ownership

- `desktop/dictation/controller.py` - `DictationController`, the single owner: the preference, its global shortcut (a `HotkeyController` over `DICTATION_HOTKEY`), the running take, status, and failures.
- `desktop/dictation/pieces.py` - `PieceCutter`: splits a long take into pieces at speech pauses (Take flow).
- `desktop/dictation/insertion.py` - `ClipboardTextInserter` (`TextInserter` protocol): pastes the text or leaves it in the clipboard; the Win32 calls sit behind `WindowsHost` (`_Win32Host`).
- Shared: `desktop/speech/microphone.py` (`MicrophoneService.create_capture`), `desktop/speech/server_client.py` (`SpeechServerClient`), `desktop/hotkey.py` (`HotkeyController`, Escape arming), `desktop/page_events.py` (`publish_dictation`), `desktop/system_actions.py` (clipboard text).
- `desktop/main.py` builds the controller after Voice with Voice as its `wake_phrases`. It supplies the destination on successful connection (`set_server_url`, see `desktop/connection.md`), starts the controller after the Live voice shortcut in the `shown` callback, stops it after that shortcut on exit, and counts a running take as busy for the update restart.

## Stored settings

Desktop settings section `dictation` (`desktop/settings.py`):

```json
"dictation": {
  "hotkey": { "enabled": false, "ctrl": true, "alt": true, "shift": false, "win": false, "key": "KeyD" },
  "mode": "toggle"
}
```

- `hotkey` follows the Live voice shortcut rules (allowed keys, modifier rule, physical key registration, `desktop/live-voice.md` -> Hands-free starts); default disabled, Ctrl+Alt+D. Missing or malformed fields fall back per field to the defaults.
- `mode`: `toggle` (a press starts, the next press ends) or `hold` (records while the combination is held; letting go of any of its keys ends it). Anything else, including a stored array or object, reads as `toggle`; changes with an invalid mode reject before any shortcut setting is saved.

## Bridge and status

- The shortcut is enabled per receiving server origin (`hotkey.enabled_servers`); an older global enable setting applies only to the installation server. Switching origins cancels a pending take and applies the destination's saved enablement before admitting another take. A remote page needs native consent to configure dictation.
- Capability `dictation`: the global shortcut can be registered (Windows only); gates the Settings section.
- `getDictation()` / `setDictation(changes)` return `{supported, enabled, hotkey: {ctrl, alt, shift, win, key}, mode, error_code, state, last_failure}`. Without a dictation controller both reject.
- `setDictation` takes a partial change of `enabled`, `ctrl`, `alt`, `shift`, `win`, `key`, and `mode`. A non-object or an invalid `mode` returns `dictation_config_invalid`, an invalid combination `hotkey_invalid`; neither persists anything. A valid shortcut change persists and re-registers (`error_code` `hotkey_in_use` / `hotkey_failed` as for the Live voice shortcut); a mode change alone keeps the registration. Replacing the shortcut finishes a held take when its original key release can no longer be observed. Disabling the shortcut or losing its registration cancels the take.
- `state`: `idle`, `recording` (the take runs until its end is requested), `transcribing`.
- `last_failure`: `null` or `{code, at}` (`at` ISO 8601 UTC, seconds) of the latest take that inserted nothing although it was not cancelled; a later successful take keeps it. Codes: `server_unreachable` (also without a connected server), `speech_to_text_unconfigured`, `speech_to_text_unavailable`, `transcription_failed` and the other speech server codes, `microphone_unavailable`, `microphone_read_failed` (the microphone stopped or a read failed), `recording_interrupted` (other capture gaps, including overflow and a lagging subscriber), `nothing_heard` (empty transcript), `inserted_to_clipboard` (the text was not pasted, see Insertion), `insert_failed` (the clipboard could not be written), `dictation_failed` (unexpected error).

## Take flow

- One take at a time, on its own thread `vbot-dictation`. A press while no take runs begins one: it records the window that has the focus now (the paste target) and the current server URL and mode. In `toggle` mode the next press requests the end; in `hold` mode the release does (the hotkey thread polls the held keys). A press while a take transcribes changes nothing.
- While a take runs, Escape is registered as a second global hotkey and cancels the take, also while it transcribes; other apps do not receive Escape during that time. It is released when the take ends.
- The take opens its own capture of the shared microphone (`create_capture`; shared mode, so it runs beside a Voice listener), always without echo cancellation (`echo_cancellation=False`, whatever the setting): every take would start a new canceller, and a new AEC3 needs 10-20 s of playback before it learns that no echo returns (a headset); until then it suppresses the user's speech along with the playback, so a take while a stream or video plays came back empty. Without it, speaker playback can reach the transcript. and checks the server in parallel on `vbot-dictation-prepare`: speech readiness (unreachable, unconfigured, or unavailable speech-to-text fails the take right away), transcription warm-up, and the upload budget.
- The `listen` cue plays on the first delivered audio block. The take discards that block and the next `START_SKIP_SECONDS` (0.15 s for the cue's loud start plus 0.05 s) so the cue is not transcribed. The window is shorter than a reaction to the cue, so the user never waits for the cue to end before speaking (user requirement). An end request before the microphone delivers audio (a tap) cancels the take with the cancel cue.
- A take has no length limit (user requirement: a recording the user started ends only when the user ends it). After the end request recording continues for `TAIL_SECONDS` (0.2 s) so the last word is not clipped. At that cutoff the take drains a fixed snapshot of the microphone subscription, preserving buffered audio and queued gaps while excluding later arrivals. A capture gap or a microphone that stops midway ends the take with a failure cue and a `last_failure` code; no incomplete transcript is inserted. A take shorter than `MIN_RECORDING_SECONDS` (0.3 s, an accidental tap) is dropped with the cancel cue.
- Pieces (`PieceCutter`): one upload has the server's limit, so a take is split. Once a piece holds `PIECE_TARGET_SECONDS` (90 s), it ends at the next pause (0.3 s below the quiet threshold). The threshold is refreshed every 0.5 s of audio during the search and after each cut. It is twice the piece's noise floor, capped at half its block RMS 90th percentile, with an absolute floor for digital silence. Without a pause within `PIECE_SEARCH_SECONDS` (30 s), or before the next block would exceed the upload budget, it ends at the quietest block of the quietest pause-long run. A recording rate change ends it at once. Every block lands in exactly one piece. Each finished piece goes as WAV to `POST /api/speech/transcribe` of the server the take started with, in order, on `vbot-dictation-transcribe` while the user keeps speaking; the first piece waits for the server check. An unrecovered piece failure ends the take at once with its code and the `failed` cue, so the user does not keep talking into nothing.
- Dictation uses a complete WAV budget with one header and headroom on PCM bytes. A known speech upload limit below 46 bytes cannot hold a header plus one sample and ends the take with `speech_to_text_unavailable` before upload. Before each upload, the transcriber checks the prepared budget and recuts oversized queued pieces at pauses without losing samples. This also covers a smaller limit learned after audio was buffered or after the user ended the take. On an explicit HTTP 413 it halves the rejected piece's payload budget and recuts only that audio, in order, while each half could still hold at least 0.3 s. Budget-driven cuts look for a quiet point in the latter half of the buffered audio. After the take transcribes successfully, the next take on the same server uses that lower ceiling for 30 minutes, subject to its advertised limit. Switching servers clears it.
- When the take ends, the `done` cue plays, the rest of the audio goes up as the last piece, and the stripped texts of all pieces, joined with single spaces (empty ones skipped), are inserted once. Cancel, `stop()`, and Escape cancel requests in flight; a cancelled take inserts nothing and releases Dictation without waiting for the server's reply. Late results stay with their cancelled take and cannot insert into or end a later take.
- `stop()` (exit) cancels a running take before waiting for the shortcut to unregister, and is final.

## Insertion

`ClipboardTextInserter.insert(text, target_window, cancel=take.cancelled)`:

- Checks the target's focus and reachability (not elevated while the Desktop is not; an unknown elevation counts as elevated), then waits up to `MODIFIER_RELEASE_TIMEOUT_SECONDS` (2 s) for every modifier to be released. Only after that wait does it read the current clipboard text and publish the transcript, so a copy during the wait cannot replace what Ctrl+V pastes. It rechecks the original target's focus, the clipboard sequence and the modifier keys before the synthetic Ctrl+V (`SendInput`). If the target lost focus and the clipboard still holds the transcript, it stays there (`inserted_to_clipboard`).
- Cancellation stays active during the modifier wait and is checked immediately before writing the clipboard and sending Ctrl+V. A cancellation after publishing the transcript but before paste restores the previous text only if the clipboard sequence still belongs to that insert; it does not replace a newer copy. The controller handles the cancelled outcome without recording an insertion failure.
- After a paste the previous clipboard text returns after `CLIPBOARD_RESTORE_DELAY_SECONDS` (0.8 s, timer `vbot-dictation-clipboard`) while the clipboard still has that insert's sequence. The Windows clipboard stays open across the sequence check and each write. Windows can add text formats when the clipboard closes, so the writer reads the sequence after closing and checks that its per-write window still owns the clipboard. A new copy before or after publication wins, and Dictation skips the paste when it detects that change. Clipboard content other than text is not restored.
- The raw transcript is inserted as returned (stripped); there is no post-processing.

## Cues

Dictation plays the Desktop's shared cues (`desktop/voice.md` -> Cues): `listen` when recording starts, `done` when it ends, `cancel` for a cancel or a tap, and `failed` for a take that ends without inserting (also for `inserted_to_clipboard`).

## Live hold and wake phrases

From the start of a take through playback of its recording-end cue, the controller pauses the Voice wake phrases (`VoiceController.pause_wake_phrases`, passed as `wake_phrases` by `desktop/main.py`; a failure is logged and the take continues), so a wake phrase spoken in the dictation starts nothing (`desktop/voice.md`). Over the same span it publishes `vbot-desktop-dictation` `{recording: true}`, then `{recording: false}` (again when the take ends, so a missed push cannot leave the call held), so the page holds a running Live voice call and the assistant does not hear or talk over the dictation. The WebUI (`app/desktop.svelte.js`, `followDesktopDictation`) holds one `claimMicrophone()` claim (`lib/microphoneUse.js`) while `recording` is true, which makes `LiveVoice.svelte` hold the call with reason `recording` like a page recording does (`model_tasks/live.md`); the claim ends with `recording: false` or when the page tears down. A page loaded during a take seeds its claim from the native status once the bridge is ready. Recording pushes supersede an in-flight status read. Native status stays in the recording state through the cue so a reloaded page also takes the hold. A silent or failed cue releases it immediately. Cancellation skips a still-queued cue. Desktop shutdown releases the hold immediately. The total wait for the cue is bounded to 2 s. At expiry, Dictation skips a still-queued cue and releases the hold even if the playback driver has stalled. The last piece can already transcribe during playback.

## WebUI

- `webui/src/lib/desktopBridge.js`: `getDesktopDictation`, `setDesktopDictation` (normalized answers; a non-object answer throws), `onDesktopDictationRecording`.
- `webui/src/components/settings/DesktopDictationSettings.svelte` (Settings -> Voice -> Dictation, `desktop_dictation`, `webui/settings.md`): enable, key combination (`ShortcutCombination.svelte`), mode, error banners, and the latest failure ("Last problem"). It re-reads status every second while active and retries failed reads after a push even if the last known state was idle, because the push reports only `recording`. A status read that overlaps a settings write is repeated once the write settles.

## Tests

- `tests/desktop/dictation/test_controller.py` (toggle and hold takes with the Live hold and wake phrase pause, tap, Escape while recording and transcribing, failure codes and cues, takes that cannot run, long takes in pieces: cut at pauses, without a pause, at the upload limit, no audio lost, joined text, a failing piece ending the take, server follow, settings, stop), `test_insertion.py` (paste and clipboard restore, every fallback to the clipboard, unwritable clipboard). The cue player's own tests: `desktop/voice.md` -> Tests.
- Shared: `tests/desktop/hotkey_test_support.py` (`FakeHotkeyApi`), `tests/desktop/test_hotkey.py` (hold release, Escape arming), `test_page_events.py` (dictation push), `test_bridge.py` (dictation methods and capability), `test_main.py` (wiring, startup without the audio stack).
- WebUI: `webui/src/components/__tests__/DesktopDictationSettings.test.js`, `webui/src/lib/__tests__/desktopBridge.test.js` (dictation wrappers and push), `webui/src/__tests__/App.desktop-voice.test.js` (the microphone counts as in use while a dictation records).
