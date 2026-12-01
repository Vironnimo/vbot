# Speech Tool

Built-in `generate_speech` Tool for creating speech artifacts through the central TTS task-model binding.

## Interfaces

- Tool name: `generate_speech`
- Registration: `register_generate_speech_tool(registry, speech_service)`
- Model-facing schema: required `text` (string, `minLength: 1`) and optional boolean `autoplay`. The default plays the recording in web chat. With `autoplay: false` the call only returns the recording. Dispatch handles unknown fields by the shared rule (`tools.md` -> Unknown fields). Model, Provider, voice, format, speed and synthesis instructions come from Settings `model_tasks.text_to_speech`.
- Dialects (spelling-insensitive): `input`, `content` and `transcript` map to `text`. Playback flags such as `play_audio` map to `autoplay`; `silent`, `disable_autoplay` and `file_only` express its inverse. Conflicting instructions fail before synthesis. The player owns the volume, so requesting a value, including zero, is refused. Per-call voice, speed, format, model and synthesis instructions are also refused before synthesis.
- Display: summary field `text`.
- Success data: `{ artifact }`; the artifact dict is also returned in the top-level `artifacts` list.
- Artifact shape: `{ id, kind: "speech", filename, media_type, size_bytes, url }`. File-only results also carry `autoplay: false` in both artifact copies. The URL is served by `/api/speech/artifacts/<id>`.
- The model-facing `data.artifact` copy additionally carries a local `path` (forward slashes) for delivery outside the web chat. Its duplicate UI metadata is shown once on the Model wire. SSH Sessions receive only the artifact. For a restricted local Session, `_session_audio` links or copies the file into its own `artifacts/temp/speech/<owner>/` folder. If this fails, the recording stays available in chat, and the result explains the missing Session copy without offering the protected original path.
- Empty speech is refused before synthesis. Ordinary execution and configuration errors use the shared media guidance (`tools/image.md`); rejected content, possible duplicate billing, errors after playback starts and storage failures have speech-specific guidance below. Ambiguous Provider outcomes preserve `provider_outcome_unknown` and the operation key. A saving failure after synthesis returns `output_write_failed`. Both are non-retryable, as is any failure after a playback announcement.
- Tests: `tests/core/tools/test_speech_tool.py`.

## Runtime

Runtime registers the tool at startup with the runtime-owned `SpeechService`. The tool uses `SpeechService.synthesize_artifact()` and never calls providers directly.

When autoplay is enabled, the service's `on_audio` callback publishes playable PCM during synthesis. The Tool lazily creates a bounded transient playback resource and emits one `speech_playback` event `{tool_call_id, url}`, delivered through SSE and bridged as app-wide WebSocket Run output; audio bytes never enter the Run or Session history or the shared WebSocket. Cancellation and errors terminate that resource explicitly. File-only calls omit the callback. Both modes return the completed artifact for replay and delivery. Playback resource framing and lifetime belong to `model_tasks/speech.md`.

## Agent-facing text

| Text | Reason |
|---|---|
| `Convert text to spoken audio.` | Distinguishes speaking the supplied words from recording, transcription and music. Also the on-demand summary. |
| `Convert text to a speech recording. By default the web chat plays it aloud and can start before the call finishes.` | Making a recording without choosing when to play it can already make sound in the user's web chat. |
| `Set false to return the recording for later playback.` | A Model preparing a file for delivery can suppress the audible side effect while keeping a playable recording. |
| `No speech was generated. The silent flag needs a boolean. Use autoplay: false to return only the recording.` | An ambiguous request for silence must be resolved before any sound can start. |
| `No speech was generated. This call cannot set the playback volume. For a recording to play later, set autoplay to false.` | Loudness is a player setting. A dispatch probe with `volume: 0` ran at the player's current volume. |
| `No speech was generated. <fields> cannot be selected per call. The user can choose the available speech options in Settings → Voice → Speech models.` | A dispatch probe with an explicit voice, speed or audio format returned success using the configured options. |
| `No speech was generated. Pass the words to speak in text.` | An executable example would speak the example's own unrelated words. |
| `No audio was generated. The provider refused ... Tell the user the requested words could not be spoken.` | Reporting the Provider's refusal preserves its reason and avoids an irrelevant suggestion to change a visual design. |
| `No complete recording was returned. The provider could have completed or billed ... Ask the user whether to generate the speech again at possible additional cost.` | An ambiguous request has no usable recording to deliver but repeating it can incur a second charge. The operation key identifies the original attempt. |
| `No complete recording was returned (<detail>).` / `The web chat could already have played part of the speech. Ask the user whether to start the speech again.` | An announced stream can have been heard even when the call fails; repeating it repeats the beginning. The server cannot tell whether anyone heard it. |
| `The speech was generated, but saving the recording failed ... Tell the user to fix audio storage before generating it again.` | The Model succeeded; changing speech options or repeating the call cannot repair a full disk. |
| `The recording is available in the web chat. This Session could not make a copy for its file tools.` | When the Session copy fails, a new synthesis duplicates the recording, and a restricted file Tool cannot deliver the shared original. |

## Constraints & Gotchas

- Do not add provider/model/voice fields to the tool schema.
- The tool should remain a normal user-visible tool, not an internal tool.
- The Chat UI renders speech outside collapsible Tool details and Working groups. App-owned playback starts from fresh Run events even when another Session or view is selected, serializes simultaneous speech outputs, and shares controls with Chat without replaying on navigation. A Run rebuilt from Session history alone stays paused. With autoplay enabled, the final artifact starts playback if no transient resource was available. See `webui/chat.md`.
