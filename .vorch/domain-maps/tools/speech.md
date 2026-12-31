# Speech Tool

Built-in `generate_speech` Tool for creating speech artifacts through the central TTS task-model binding.

## Interfaces

- Tool name: `generate_speech`
- Registration: `register_generate_speech_tool(registry, speech_service)`
- Model-facing schema: required `text` (string, `minLength: 1`) and optional boolean `autoplay`. WebUI/Desktop replies default to web chat playback. Other reply surfaces and Runs without a surface default to a manual recording. Explicit true enables web playback on any surface. With `autoplay: false` the call only returns the recording. Dispatch handles unknown fields by the shared rule (`tools.md` -> Unknown fields). Model, Provider, voice, format, speed and synthesis instructions come from Settings `model_tasks.text_to_speech`.
- Dialects (spelling-insensitive): `input`, `content` and `transcript` map to `text`. Playback flags such as `play_audio` map to `autoplay`; `silent`, `disable_autoplay` and `file_only` express its inverse. Conflicting instructions fail before synthesis. The player owns the volume, so requesting a value, including zero, is refused. Per-call voice, speed, format, model and synthesis instructions are also refused before synthesis.
- Display: summary field `text`.
- Success data carries the recording's media type and size in `artifact`, with the forward-slash `path` when available. The top-level `artifacts` list carries the web player's id, filename, URL and optional autoplay opt-out. The Model receives the file facts and delivery guidance. Channel results identify how to deliver the recording: `telegram` with `action: send` and `file_paths` on Telegram, `channel_send.file_paths` on other messenger Channels, and the web chat when there is no applicable file delivery Tool or local path. The TUI offers Files (F8), and the one-shot CLI reports an available server path. SSH Sessions have no server file path. Restricted local Sessions receive a hard link or copy in their own temporary folder when possible.
- Per-call Provider, pitch, rate, style and tone requests also fail before synthesis. Provider failures retain retryability and attempts. Unknown outcomes, failures after playback was announced, and saving failures are non-retryable. The operation key stays internal.
- Tests: `tests/core/tools/test_speech_tool.py`.

## Runtime

Runtime registers the tool at startup with the runtime-owned `SpeechService`. The tool uses `SpeechService.synthesize_artifact()` and never calls providers directly.

When autoplay is enabled, the service's `on_audio` callback publishes playable PCM during synthesis. The Tool lazily creates a bounded transient playback resource and emits one `speech_playback` event `{tool_call_id, url}`, delivered through SSE and bridged as app-wide WebSocket Run output; audio bytes never enter the Run or Session history or the shared WebSocket. Cancellation and errors terminate that resource explicitly. File-only calls omit the callback. Both modes return the completed artifact for replay and delivery. Playback resource framing and lifetime belong to `model_tasks/speech.md`.

## Agent-facing text

| Text | Reason |
|---|---|
| `Convert text to spoken audio.` | Distinguishes speaking the supplied words from recording, transcription and music. Also the on-demand summary. |
| `Convert text to a speech recording. Web chat playback can start before the call finishes.` | Making a recording without choosing when to play it can already make sound in the user's web chat. |
| `Play aloud in the web chat. Defaults to true for WebUI/Desktop replies and false elsewhere.` | The Model can select browser playback explicitly from another surface or suppress it when preparing a file in WebUI/Desktop. |
| `No speech was generated. The silent flag needs a boolean. Use autoplay: false to return only the recording.` | An ambiguous request for silence must be resolved before any sound can start. |
| `No speech was generated. This call cannot set the playback volume. For a recording to play later, set autoplay to false.` | Loudness is a player setting. A dispatch probe with `volume: 0` ran at the player's current volume. |
| `No speech was generated. <fields> cannot be selected per call. The user can choose the available speech options in Settings → Voice → Speech models.` | A dispatch probe with an explicit voice, speed or audio format returned success using the configured options. |
| `No speech was generated. Pass the words to speak in text.` | An executable example would speak the example's own unrelated words. |
| `No audio was generated. The provider refused ... Tell the user the requested words could not be spoken.` | Reporting the Provider's refusal preserves its reason and avoids an irrelevant suggestion to change a visual design. |
| `No audio was returned. The provider rejected the selected <option>. Ask the user to choose another <option> in Settings → Voice → Speech models.` | A stream can reject the configured voice or format before any audio. Repeating the Tool call cannot fix a rejected setting. |
| `No complete recording was returned. The provider could have completed or billed ... Ask the user whether to generate the speech again at possible additional cost.` | An ambiguous request has no usable recording to deliver but repeating it can incur a second charge. |
| `No complete recording was returned (<detail>).` / `The web chat could already have played part of the speech. Ask the user whether to start the speech again.` | An announced stream can have been heard even when the call fails; repeating it repeats the beginning. The server cannot tell whether anyone heard it. |
| `The speech was generated, but saving the recording failed ... Tell the user to fix audio storage before generating it again.` | The Model succeeded; changing speech options or repeating the call cannot repair a full disk. |
| `The recording was not sent to <platform>.` / `The terminal does not play audio.` | The Channel needs an explicit file delivery. In the TUI, Files (F8) offers the recording even without a Session file path. |
| `To deliver it here, call telegram with action send and file_paths.` | Names the applicable send when the Model has the Telegram Tool and a local recording. |
| `To deliver it here, give this Channel id and pass the returned path in channel_send.file_paths.` | Only when this platform's `channel_send` profile supports files. Access to a different messenger cannot deliver a recording to an Extension Channel. |
| `The user can open the recording in the web chat.` | Locates the already-generated recording when the current surface has no automatic audio or applicable file delivery hint. |
| `The CLI does not play audio. Give the user the returned server file path.` | One-shot output carries text, so it needs the available path to deliver the recording. |
| `This SSH Session cannot access the recording's server file.` | Explains why the recording has no usable local path. |
| `Ask the user to fix audio storage and confirm whether to generate the speech again.` | After playback starts, address the storage cause before repeating possibly audible speech. |
| `This Session could not make a copy for its file tools.` | When the Session copy fails, a new synthesis duplicates the recording, and a restricted file Tool cannot deliver the shared original. |

## Constraints & Gotchas

- Do not add provider/model/voice fields to the tool schema.
- The tool should remain a normal user-visible tool, not an internal tool.
- The Chat UI renders speech outside collapsible Tool details and Working groups. App-owned playback starts from fresh Run events even when another Session or view is selected, serializes simultaneous speech outputs, and shares controls with Chat without replaying on navigation. A Run rebuilt from Session history alone stays paused. With autoplay enabled, the final artifact starts playback if no transient resource was available. See `webui/chat.md`.
