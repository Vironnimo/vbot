# Speech

Provider-neutral speech-to-text and text-to-speech execution for configured task-model bindings.

## Overview

`core/model_tasks/` (`speech*.py`) executes file-based STT and TTS. It resolves the configured `speech_to_text` or `text_to_speech` binding through `TaskModelService`, merges stored options with backend schema defaults, parses the target, and routes to either a provider-backed speech HTTP client or an optional local speech executor hook. STT preparation follows the target: local engines decode the original recording directly, while Provider requests validate the input and select a supported representation. The service owns input limits for every caller and the HTTP edge also enforces the per-upload limit (Transcription input below).

This domain owns speech wire payloads and runtime artifacts; it does not own task-target discovery, settings validation, chat message persistence, or generic attachments. Provider execution supports OpenAI-compatible audio endpoints, OpenRouter's audio endpoints, Mistral's native file transcription and speech synthesis endpoints, and Google's Gemini `generateContent` (Google route below).

## Interfaces

- `SpeechService.transcribe(audio, filename, media_type) -> SpeechTranscriptionResult` - validates non-empty bytes and the configured input-size limit, resolves the `speech_to_text` binding, and prepares audio for that target (Transcription input below). Besides the server transcribe endpoint, the chat layer's `ContentBlockResolver` uses this as its transcriber for incoming audio attachments before the user message persists (see `chat/request-building.md` -> Content Blocks, mentions, and media).
- Runtime injects the Debug-owned speech recorder into this admission boundary. When Debug is enabled it captures the original input before conversion, then the transcript/error, independently of local or Provider execution. Background storage, retention and inspection are owned by `debug/speech-recordings.md`; diagnostics never alter speech outcomes.
- `SpeechService.synthesize(text) -> SpeechSynthesisResult` - trims and validates text, executes the `text_to_speech` chain, then levels the returned recording (Synthesis loudness below). Both speech tasks use the shared recovery rules in `model_tasks/fallbacks.md`. Transcription prepares the original recording separately for each candidate.
- `SpeechService.synthesize_artifact(text) -> SpeechArtifact` - calls `synthesize()` and persists one runtime artifact under the Runtime-injected canonical path `<data_dir>/artifacts/speech/`. Recognized response media types take precedence over the requested format for playback and storage. `audio/wav`, `audio/x-wav` and `audio/wave` produce `.wav`.
- Both synthesis methods accept an optional async `on_audio(SpeechAudioChunk)` callback. Chunks contain mono PCM16 little-endian `audio` bytes and `sample_rate_hz`; they arrive before the complete result and do not replace the final result/artifact. Playback consumers own presentation and cancellation.
- `SpeechService.get_artifact(artifact_id) -> SpeechArtifact` - accepts bounded safe opaque IDs, reads the sidecar, recomputes `file_path`, and verifies the audio blob exists.
- `LocalSpeechExecutor.transcribe(...)` dispatches to registered local engines and `synthesize(...)` to local TTS engines. `SpeechService.close/aclose` stop admission of both tasks and own playback and local worker/model cleanup. Async shutdown drains background binding checks, including superseded preload checks, before closing the engines.

`SpeechService.playbacks` owns transient playback resources through the internal
`speech_playback.py` store. Each synthesis may create a resource and append its
PCM callback output; consumers receive a URL, never audio in Run events/history.
The dedicated HTTP stream frames each PCM block with little-endian uint32 sample
rate and byte count; a zero rate marks the terminal frame (empty success, otherwise
a stable error code). Each resource spools the complete playback to a temporary
file; absent or slow listeners never pace synthesis or lose early audio. File I/O
uses a separate bounded worker pool; readers receive frames of at most 32 KiB PCM.
The store keeps at most 16 resources. Successful resources accept new readers for
60 seconds after completion; existing readers may finish after that lookup expires.
Failure/cancellation ends playback immediately. Expiry removes idle temporary
files, and shutdown cancels playback and joins file cleanup through `aclose`.

`SpeechTranscriptionResult` contains normalized `text`, optional `language`, optional `segments` and top-level `words`, optional `usage`, and the raw response payload when available. `read` distinguishes partial evidence from silence when the full text is blank (`tools/read.md`).

OpenRouter and Google transcription label `audio/wav`, `audio/x-wav` and `audio/wave` as WAV independently of the filename.

On the OpenAI-compatible multipart route, `auto` requests detection only in `language`. The vocabulary prompt is free text. Identify the response media type independently of the requested format, ignoring case and parameters. Decode plain text, SRT and WebVTT strictly with the response charset or UTF-8 if absent. JSON, missing and generic binary media types require a structured transcription result. Undecodable text and unsupported types such as HTML or CSV leave the outcome unknown without replay. Preserve literal markup and encoded replacement characters in legitimate transcripts.

`SpeechSynthesisResult` contains audio bytes, media type, response format, and optional generation id.

Artifact writes settle before cancellation. Independent destinations have their own `task-artifacts` capacity and checks for a concrete path run after its admission.

Speech execution writes durable Model Usage through the Runtime-injected recorder before returning or writing an artifact. Provider requests record each actual POST attempt; local calls record their execution boundary. Existing STT telemetry is retained, while absent counters (including ordinary binary TTS responses) remain unknown rather than measured zero. TTS Tool calls pass internal `TaskUsageContext` for the initiating Run and Extension scope; standalone upload/preview calls have no invented Session. Artifact deletion or write failure does not erase consumption. Coverage: `tests/core/model_tasks/test_task_usage.py`, `tests/core/tools/test_speech_tool.py`.

`SpeechArtifact.to_dict()` returns:

```json
{
  "id": "f1e2d3c4...",
  "kind": "speech",
  "filename": "f1e2d3c4....mp3",
  "media_type": "audio/mpeg",
  "size_bytes": 1234,
  "url": "/api/speech/artifacts/f1e2d3c4..."
}
```

## Transcription input

`speech_input.py` owns bounded PyAV decoding and Provider input preparation. File
names and supplied media types do not establish the format: container and codec
must agree with the supported source shape. A Provider-supported original within
the target's byte budget is fully decoded for validation and sent with a canonical
`recording.<format>` name and media type. On the Google, OpenAI, OpenRouter and
Mistral routes, mono or stereo PCM16 WAV of at least 128 KiB can travel as FLAC
when it is smaller, keeping the sample values, sample rate and channel order.
Custom WAV keeps the original WAV. Supported compressed audio is forwarded directly.
Unsupported sources, mixed audio/video containers, and originals over the target's
byte budget use the configured WAV/FLAC conversion. Local and Provider decoding
use the first default audio track or the first track if none is marked. A RIFF WAV
data chunk shorter than its declared size is rejected before decoding, except
for streaming size placeholders. No HTTP request is sent if
validation or required conversion fails.

Desktop can wrap native PCM16 WAV for upload with the multipart file media type
`audio/flac; vbot-source=pcm16-wav`. After recognizing a single compatible PCM16
FLAC stream, Provider preparation applies the original WAV's routing rules.
It restores WAV with the original rate and channels for Custom WAV, routes without
automatic FLAC support, or a confirmed FLAC rejection, when the WAV fits the target
limit. Routes that prefer FLAC can send the compressed upload bytes directly.
The media-type parameter is an upload hint. Codec and layout recognition still
come from the audio stream. Ordinary FLAC uploads follow the usual format policy.

When HTTP 400, 415 or 422 explicitly rejects the prepared audio format, the same
STT target can receive the configured WAV/FLAC conversion and then the remaining
supported lossless format. A WAV repacked by the server can be retried as the
original WAV. With the compatibility profile, rejected mono or stereo PCM16 FLAC
can be wrapped in WAV at its original sample rate when it fits. Each rejected format
is tried once. A successful repair
remembers the rejected inputs for one hour, keyed by target, account, endpoint and
options. Unrelated validation errors, rejected output formats and ambiguous
responses never authorize resubmission. STT POSTs use the non-idempotent request
policy, including before a configured fallback.

Local STT bypasses this Provider conversion and does not read the fallback profile.
Its existing engine worker decodes the original once to mono float32 at 16 kHz,
feeding bounded inference chunks as samples arrive. Both paths validate actual
decoded samples, not a container's claimed duration: at most 30 minutes, sample
rate at most 192 kHz, at most eight channels, and at most 16 MiB in any decoded
frame. Malformed input and recordings that yield no samples after resampling
raise an input error and leave a healthy cached local Model loaded.

`speech_upload_max_size_bytes` (public path `speech.upload_max_size_bytes`, default
100 MiB / `104_857_600` bytes) is restart-applied and injected into `SpeechService`.
It therefore also bounds internal transcription callers, not just multipart
uploads. Provider preparation and sending additionally enforce vBot's conservative
25,000,000-byte audio-file ceiling; the encoder refuses output beyond that ceiling.
OpenRouter also has a vBot-owned 36,000,000-byte serialized JSON request ceiling,
counting UTF-8 options and the exact Base64 expansion before encoding the audio.
Google and OpenRouter serialize the JSON envelope and encode the inline audio
on the shared Provider request-body worker. Transient and OAuth retries reuse
the finished bytes. A repair that selects another audio format builds a new
body (Provider Wire Behavior below).

`SpeechService` keeps at most four pending STT requests: two executing (including
preparation) and two waiting. A further request fails with `SpeechBusyError` before
processing; a cancelled waiter releases its place. Chat checks `has_transcription_capacity`
immediately before submitting a second attachment. When the queue is full and another
attachment from the same input is in flight, Chat waits for that attachment to finish.
A batch with no admitted attachment gets the usual busy fallback. This bounds the service queue,
not HTTP bodies already received before the call. Provider preparation reads the
conversion profile and decodes or converts on the same two-worker
`BoundedWorkerPool`. Cancellation signals frame-boundary checks and joins worker
cleanup before releasing admission. Local decoding uses the engine's existing
worker and cancellation path. Coverage: `test_speech.py`, `test_speech_input.py`,
`test_speech_local.py`, and `test_speech_providers.py`.

## Local engines

`speech_local.py` owns executor residency, request admission and lifecycle; internal
`_speech_catalog.py` holds target definitions/options, `_speech_context.py` owns
execution contracts and request cancellation/context, and `_speech_engines.py`
holds speech worker protocol, audio chunking and engine adapters. Its child
transport shares `_worker_process.py` with local embeddings: isolated launch,
JSON lines, request deadlines and process-tree cleanup. Speech reply frames accept
up to 4096 JSON bytes plus the LF or CRLF delimiter. Speech retains progress,
waiting-child registration and cancellation reasons. These units import no
ML runtime until an engine first loads; `speech_models.py` (`SPEECH_MODELS`) pins
every built-in target's Model: repository, commit revision, and each file's SHA-256
and size. Moving a target to a newer upstream revision means editing its entry there.
Runtime passes one `LocalSpeechExecutor`
and its target registry to SpeechService and TaskModelService. Built-in STT targets are
`local/qwen3-asr-1.7b` and `local/qwen3-asr-0.6b` (language/context options),
`local/parakeet` (NVIDIA TDT v3), and `local/nemotron3.5-asr` (NVIDIA Nemotron 3.5
ASR Streaming 0.6B, automatic or explicit language). The former ids `local/qwen3-asr` and `local/qwen3-tts` are retired without conversion: a stored binding naming one is an unknown local target (not usable) until the user chooses a target again. The Qwen and Nemotron `language`
option is a select: `""` (Automatic) plus the codes that engine's processor accepts,
labelled with English names from `_LANGUAGE_NAMES` (Qwen: the codes of its forced-language
prompt; Nemotron: prompt dictionary keys of the locales it emits, a bare code where the
dictionary maps one, the other regional variant by its locale, e.g. `en` (US) and `en-GB`). One target is one Model; there is
no `model` option. Descriptor `metadata` is `{license, download_bytes}` for install UIs.
All use native Transformers under the optional
`local-speech` extra. Configuration does not load weights; first non-silent use does,
unless a preload or preparation request (below) started the load earlier.

To add an engine, supply a `SpeechEngineDefinition` with descriptor, factory,
optional load-affecting option names, and its pinned `model` (plus `environment`, the
TTS environment it runs in; empty means the STT stack). Its synchronous `LocalTranscriptionEngine` or `LocalSynthesisEngine`
implements `transcribe` or `synthesize`, plus `close`; callers and accessors remain unchanged.
Unspecified load-option names mean every option participates in cache identity.
With automatic device selection, a confirmed GPU allocation failure moves the
engine to CPU for five minutes before probing its original profile. A GPU kernel
or precision incompatibility is remembered for the runtime lifetime in a bounded
cache keyed by the engine's load options. For Qwen TTS and the Transformers STT
engines, an incompatible automatic BF16 precision first tries FP16 on the same GPU;
CPU uses FP32. Chatterbox only takes a device. Explicit GPU selections and fixed
half precisions are preserved. All load, preload and inference paths use the same
selection, including packaged worker children, which report only the failure code
and effective device/precision. STT retries the current chunk. TTS can repair a
subsequent request after partial playback but cannot regenerate the current speech
once it has published any PCM.

Each engine has its own cached model and bounded worker, serializing its loading,
inference and unloading outside the Event Loop. Other engines remain independent:
STT can be unloaded while TTS is busy. Changing load options replaces only that
engine's model. After a server STT binding change, `SpeechService.transcription_binding_changed`
passes every selected local id in the primary/fallback chain (or none for Provider-only or removed bindings) to
`LocalSpeechExecutor.retain_transcription_model`. Unselected STT-only engines unload
on their own worker once accepted work finishes; changing the binding never cancels
an active transcription or load. Queued obsolete preloads are skipped, including
after the same engine is selected again. Reselection withdraws pending cleanup;
the currently selected engine stays warm without an idle timer. TTS-capable engines
keep their independent residency. Leaving a UI view or disabling `preload` is not
removal of the STT binding. Runtime shutdown closes all engines. A cancelled STT or TTS request that is still
queued never starts (`LocalSpeechExecutor._run`); a running one starts no further
engine call (STT: no further chunk), and its caller waits until the running call has
finished, so the engine is never reported idle while it works. A worker child (managed
STT, every TTS engine) that has not answered that call within `_CANCEL_GRACE_S` (30 s)
is ended (`abort()`, optional on both engine protocols) and its model unloaded; an
in-process engine cannot be interrupted and always finishes.
The same cancellation grace covers a request-owned managed cold load; after any
cancelled load, no inference starts. Cancelling a request queued behind a shared
background preload leaves that preload running. Memory status is metadata-only;
targeted manual release refuses a busy engine immediately and keeps the installed Model files.
An accepted preload counts as busy from admission, even before its Task starts or the engine is loaded. Coverage:
`test_speech_local.py` checks independent residency, busy TTS during STT release,
cancellation, no-op release and loading again.

Preloading avoids the cold load on the first transcription or synthesis (tens of
seconds for a packaged engine). Every local STT and TTS engine has the boolean option
`preload` ("Load at server start", `PRELOAD_OPTION`, default off). It is not a load
option, so toggling it never reloads and turning it off unloads nothing.
`SpeechService.preload_configured(task_types)` starts a background load of each primary or fallback
engine whose option is on; the server lifespan calls it for both bindings after startup
(not in a safe startup mode) and `Runtime.apply_settings_change` for each of
`model_tasks.speech_to_text` and `text_to_speech` whose binding changed.
Startup and Settings changes schedule preload checks in the background per engine.
Repeated selections of one engine retain their configured option order. Interactive
`SpeechService.prepare_transcription()` checks bindings and each candidate's availability
off the Event Loop, starts the same load regardless of the option and returns `loaded`,
`loading`, `not_local` (Provider binding) or `unavailable`. Preparation skips an
unavailable local candidate when another usable transcription route is configured. Both use
`LocalSpeechExecutor.prepare(local_id, options)` (Event Loop only, STT or TTS): the load
runs on the engine's worker, so a request arriving meanwhile queues behind it and
reuses the model; a pending load with the same load identity is not started
twice; failures are logged and left for the next transcription to report.
Shutdown cancels a preload that has not started and kills every worker child the
server is waiting on, loading, transcribing or synthesizing (`_WaitingWorkers`); its
request fails as closed. An in-process load or inference (development checkout) cannot be interrupted
and delays shutdown until it finishes. The real load, including a managed
child's, logs one INFO line with the engine and load seconds after it completes
(its start only at DEBUG). Coverage: `test_speech_local.py` (prepare states, dedupe, waiting
transcription, failed preload, shutdown during a managed preload, every engine offers
`preload`), `test_speech_tts.py` (preload reused by synthesis), `test_speech.py`,
`test_runtime_settings.py`, `tests/server/test_app.py`.

PyAV decodes the original recording once into mono float32 at 16 kHz. Chunks are at most 30
seconds, cut near a quiet point in the last second, with no discarded samples.
Decoded frames fill a fixed-size chunk buffer; only the unconsumed tail moves to
the next buffer, so small frames do not repeatedly copy the accumulated recording.
Yielded sample arrays stay unchanged while later chunks are assembled.
Exact digital silence skips inference. Result segment times are chunk bounds,
not word alignment. Engines never download: they load only from a local directory,
with remote code disabled and `local_files_only`. The executor passes the target's
installed Model directory as the `model_path` option unless the binding sets its own
("Model directory": a server directory with a Transformers model of that engine's
architecture, loaded instead of the installed Model; a missing directory fails with a
configuration message; the field is a `server_path` directory, so Settings browses the
server's folders for it). There is no offline option in the schema; a ready target
always runs offline. Coverage: `test_speech_local.py` checks the injected `model_path`
and all three STT adapter contracts, `test_speech_tts.py` the TTS worker's offline load.

Nemotron uses native `AutoModelForRNNT` with language prompt ids. Within each
recording segment, one feature extraction feeds fixed-size mel chunks into
cache-aware generation (560 ms context); short tails are padded, never dropped.
The output bound accounts for RNNT blank emissions. Generated locale tags are
removed from text and exposed as language metadata when present; generation
caches do not cross recordings. `test_speech_local.py` covers frame boundaries,
prompt integer dtype, language projection and separate memory/setup identity.
This internal streaming does not introduce partial-text transport or realtime
microphone Sessions.

`LocalSpeechSetup` in `speech_setup.py` is one installation job per target and Runtime
(`LocalSpeechExecutor.setups`, reached through `SpeechService.local_setup_for(target)`):
the target's engine environment, then its pinned Model.
It extends `LocalSetup` (`local_setup.py`), which local embeddings share: status,
job lifecycle, receipts, the Model fetch (`model_tasks/local-engines.md`) and the uv
recipe installer (`_install_recipe`) live there;
the server-interpreter STT path and the TTS verification stay in `speech_setup.py`.
Targets of one engine share its environment under `DataDirectoryLayout.speech_engines`
(`stt/` for managed STT, `qwen3-tts/` for both Qwen3-TTS sizes, `chatterbox/`), while each
target's Model lives in `models/<local id>/<revision>/` there. Install sets up the
environment only when it is missing or unusable, then fetches the Model unless its
receipt exists; `ready` means the target runs offline. Targets sharing an environment
queue only during its setup. Independent engines and different pinned Models can
make progress while another Model downloads. In a packaged release,
STT and TTS use managed data-directory environments and child processes; the immutable release
runtime is not changed. Managed verification and execution workers use `-I -B`:
isolated mode alone ignores `PYTHONDONTWRITEBYTECODE` and would allow STT imports
to create bytecode inside the release. Managed STT installs both the declared core dependencies and the
local-speech extra because its worker imports vBot source. Its startup imports only
the local speech implementation through the lazy Task Model package facade, so
unrelated task dependencies do not become STT requirements. The development-checkout STT path
retains its legacy server-interpreter pip recipe; its STT targets share one
`ServerSpeechStack`, so once that install changed the server's packages every STT
target reports `restart_required` (and install returns that status) until the server
restarts. Fixed recipes preserve compatible Torch
or install the selected CUDA/CPU build and verify
imports plus NVIDIA execution in a fresh process. Status is process-local and survives browser
navigation; duplicate requests share the job, failures permit explicit retry, shutdown cancels and
reaps the package subprocess. Raw package output stays private. Local execution remains unavailable
during installation, failure and the verified restart-required state. Development-checkout STT
rechecks package metadata; managed STT/TTS require the environment interpreter, the base
Python its `pyvenv.cfg` names (`python_missing` once that is gone, e.g. after the application
was installed again) with the `major.minor` the environment requires (`python_changed`
otherwise; `model_tasks/local-engines.md` -> Installation job): for STT the server's (it has no recipe: its worker
imports vBot source), for TTS its recipe's `python`, else also the server's. They also
require a
`verified.json` completion receipt, written atomically only after successful verification
and removed before package changes. Every target also needs its Model receipt
(`model_missing` otherwise). Setup removes and recreates an environment that fails one of
these Python checks. A check that cannot read the interpreter, base Python, `pyvenv.cfg` or a
receipt reports `environment_unreadable` instead (`local_setup.environment_error`), and setup
never removes such an environment. Environment receipt contents are not runtime compatibility data:
changed dependency declarations or worker source never invalidate a completed setup;
only a changed required Python does (above). A changed pinned revision does too: the target is `model_missing` until installed again.
Actual SDK, device and Model failures are handled at execution. Status reads neither
import ML runtimes nor start subprocesses, rewrite receipts or run setup. Explicit
`task_model.status` checks report the selected local speech environment's concrete
unavailability reason once per change, plus recovery; catalog enumeration remains silent.
See `USAGE.md` -> Local speech recognition for the user setup flow.

The managed STT child (`speech_worker.py --stt <engine> <app_root>`) serves one
engine over JSON lines: `{"load": true, "options"}` loads the model and answers
`{"loaded": true}`; a samples request answers `{"result"}`; `{"phase"}` frames
forward loader and inference progress; `{"error"}` ends the child.
`_ManagedSttEngine` construction returns only after `loaded`, so the executor's
load boundary (logs, progress, preloading) covers the child's real load.
Every request has a deadline (`_LOAD_DEADLINE_S` 900 s for the load,
`_INFERENCE_DEADLINE_S` 600 s per chunk of at most 30 s audio): a child that has not
answered by then is ended with its process tree, the model unloaded, and the request
fails with `LocalSpeechExecutionError`; the next request loads again.
`test_speech_local.py` runs this protocol against a real child with a fake engine,
including a child that stops answering (deadline, cancellation, shutdown).

`SpeechProgress` is a request-local, thread-safe snapshot of phase and elapsed
time. `SpeechService.transcribe/synthesize(progress=...)` carries it to local workers
or Provider speech. Local factory signatures stay unchanged: the executor scopes
built-in loader reporting to its worker invocation and resets that context
afterwards. Phases are `queued`, `preparing`, `loading` and `transcribing` /
`synthesizing`; cached engines skip loading. Downloads happen only during installation. No audio or transcript
is included in progress snapshots.

Coverage: `tests/core/model_tasks/test_speech_local.py` tests custom engine
substitution, cache/lifecycle, cancellation, decode/resampling/chunk coverage,
failures, isolated managed-worker startup, request progress, fixed setup commands/retry/cancellation and native
adapter calls without downloading weights. `test_speech.py`
covers service error translation and Provider routing; Runtime registration and
cleanup are covered by `tests/core/runtime/test_runtime_lifecycle.py`.


Local TTS registrations are `local/qwen3-tts-1.7b` and `local/qwen3-tts-0.6b`
(CustomVoice, preset voices/languages; style instructions only on 1.7B) and
`local/chatterbox` (Multilingual V3, language, expressiveness/guidance). Their
incompatible SDK dependencies are
installed into managed environments under the Runtime-injected
`DataDirectoryLayout.speech_engines` root; both Qwen3-TTS sizes share one. Qwen3-TTS runs on
the server's Python; Chatterbox on Python 3.13, because its dependency `spacy-pkuseg` has no
wheels for newer Pythons (`[tool.vbot.local-tts.chatterbox]` comment in `pyproject.toml`). `local-tts` installs only uv in the
development-checkout server interpreter; packaged roles ship uv. Shipped recipes install each SDK and
matched Torch/audio packages inside the managed environment. Verification writes a completion
receipt and never loads weights; once the target's Model is fetched, TTS is available
without restarting the server. A missing
interpreter or incomplete setup requires setup again. Fixed upstream revisions
avoid accidentally selecting Chatterbox's older PyPI V2 implementation.
Repeated Chatterbox setup explicitly reinstalls the PyPI distribution for dependency resolution
before restoring the pinned source without dependencies. This avoids resolving transitive Git
requirements from an already installed, same-version source distribution.

`speech_worker.py` starts without importing vBot, loads SDKs only inside its
child environment (a `{"load": true, "options"}` request loads the model and answers
`{"loaded": true}`; `_TtsEngine` construction returns only after it, like
`_ManagedSttEngine`) (every speech environment runs it, Chatterbox's on Python 3.13,
so it keeps to 3.13 syntax and standard library, which ruff and the commit hook check:
PROJECT.md -> Development -> Python version), reports `loading`/`synthesizing` phases and writes
mono PCM16 WAV to a parent-owned temporary path. When playback is requested, each
completed text chunk is also written as a separate temporary WAV; its small
`audio_chunk` control frame lets the parent forward PCM and remove that file
before the complete `done` result. Audio bytes never enter worker control frames.
Request cancellation and executor shutdown close active playback callbacks and
join their cleanup before releasing the engine. A failed playback callback ends
the worker before removing its temporary files, including a WAV still open in the
child on Windows.
The parent retains one process per TTS target
while that target's load options (`device`) match, bounds requests to 5,000 characters / 64 MiB output,
and owns timeouts and whole-process-tree cleanup (Windows launchers have child
interpreters): `_TtsEngine` and `_ManagedSttEngine` share `_WorkerProcess`, so a TTS
child that has not loaded within `_LOAD_DEADLINE_S` or answered a request within
`_SYNTHESIS_DEADLINE_S` (1800 s) is ended like an STT child (deadline, cancellation grace, shutdown above), and the
request fails with `LocalSpeechExecutionError`. Sentence/word chunking bounds each generation context. No voice
cloning input is exposed. The child loads only from the `model_path` it receives
(the installed Model directory) and disables Hub networking for SDK loading and
inference. The pinned Chatterbox tokenizer's mapping lookup resolves directly from
that directory instead of probing a nested Hub cache. Native Chatterbox watermarking remains enabled. Coverage: `test_speech_tts.py` covers
SDK calls, playable WAV chunks, process boundaries, ending a child that stops answering,
setup isolation, sizes sharing an environment with their own Models, and availability.

## Synthesis loudness

`SpeechService` applies `speech_loudness.py` to both local and Provider output.
Early mono playback and the complete recording use the same running EBU R128
measurement on workers. The meter starts after 400 ms of audio (500 ms if
100 ms is a fractional sample count). Shorter replies repeat for measurement
only. The target is -16 LUFS for stereo playback
(including dual mono), with at most 18 dB of gain and an oversampled limiter
at -2 dB before encoding. The first incoming PCM seals the attempt even while
the meter buffers it. Failure while delivering the last buffered samples raises
a non-retryable `SpeechExecutionError` outside the fallback chain.

Recording processing runs after the fallback chain, before the ordinary HTTP
response or artifact write. It preserves the selected WAV, MP3, FLAC, Ogg Opus
or AAC format and channel count for mono and stereo. A recording the service
cannot process keeps its original bytes without repeating synthesis. Reading
an existing artifact applies no processing. Coverage: `test_speech_loudness.py`.

## Provider Wire Behavior

Provider-backed speech execution does not call the chat provider adapters. `ProviderSpeechClient` subclasses `core.providers.task_client.ProviderTaskClient`, which owns the shared plumbing (constructor tuple, `from_runtime` target resolution, auth headers, POST/classify/parse cycle, retry policy - see `providers/request-policy.md` -> Provider-backed task clients); `core/model_tasks/speech_providers.py` owns only the speech payload shapes and response parsing.

`ProviderSpeechClient.transcription_input_policy()` supplies the supported source
formats and vBot request ceilings to preparation. OpenAI's format allowlist follows
its [Audio Transcriptions reference](https://developers.openai.com/api/reference/cli/resources/audio/subresources/transcriptions/methods/create);
its [speech-to-text guide](https://developers.openai.com/api/docs/guides/speech-to-text)
documents a 25 MB file limit. OpenRouter's common formats follow its
[STT guide](https://openrouter.ai/docs/guides/overview/multimodal/stt), which notes
upstream-dependent support and larger JSON uploads on some routes. Unverified
OpenAI-compatible Providers retain the conservative WAV/FLAC path. Mistral uses
the same policy, with both formats verified live (see its Provider reference). A format
allowed by preparation is not a guarantee for every routed Model; Provider
rejection remains an ordinary execution error, without a second format attempt.

Evidence reviewed 2026-10-09: synthetic 1.799-second WebM/Opus and WAV/PCM16 inputs
were accepted through both raw HTTP and `ProviderSpeechClient` by
`OpenRouter:api-key`, Model `openai/gpt-4o-mini-transcribe`. This verifies transport
and decoding for those two shapes, not transcription quality or all Model/format
combinations. Direct OpenAI lacked development credentials; other formats and
routed Models have documentation coverage only.

OpenRouter STT sends Base64 JSON to `/audio/transcriptions`; an original WAV or
the WAV fallback produces:

```json
{
  "model": "openai/gpt-4o-transcribe",
  "input_audio": {
    "data": "<base64-audio>",
    "format": "wav"
  }
}
```

`language: "auto"` is omitted from the provider request. Numeric `temperature` is forwarded. The OpenRouter path consumes JSON transcription responses and does not expose the unused `response_format` option, even if a catalog advertises it (`test_model_tasks.py`). Provider-specific `provider` options are preserved for OpenRouter when present.

Other executable STT targets send multipart form data to `/audio/transcriptions`.
Mistral uses `file`, `model`, `stream: false`, optional language/temperature, repeated
`context_bias` terms and `timestamp_granularities`, and `diarize`. Automatic language
is omitted. Diarization forces the required single `segment` granularity; otherwise
the selected Model's catalog determines the offered timestamps. Other
OpenAI-compatible targets use normalized optional `language`, `prompt`,
`response_format` and `temperature` fields.

All speech requests honor the universal `extra_options` escape hatch: for JSON payloads (OpenRouter and Google STT, all TTS) the object adds non-empty fields at the top level (`merge_extra_options` from `core/providers/task_client.py`); for multipart STT values are stringified as form fields (booleans as lowercase literals, containers JSON-encoded, except Mistral context/timestamp string arrays use repeated fields). Either path rejects a collision with an authored request field locally as a non-retryable Provider error before send, including the multipart `file` upload part. Mistral also reserves `file_id` and `file_url` so extras cannot replace the prepared upload.

Executable TTS targets send JSON to `/audio/speech`. TTS is billed and non-idempotent: connect/connect-timeout/pool-timeout failures and HTTP 429 remain retryable, but ambiguous read/write/remote-protocol failures, every unverified 5xx response (including 502/503/504), and empty/unusable 2xx results stop after one attempt with `ProviderOutcomeUnknownError`. No current TTS endpoint profile sends an idempotency header. `voice` is taken from stored task-model options, populated from `model.capabilities.supported_voices` when the model provides them - OpenRouter models get model-specific voice lists (e.g. Kokoro 54, Gemini TTS 30, Voxtral 30); OpenAI models get the canonical OpenAI voice list; other providers fall back to free-text `voice` input.

OpenRouter TTS uses a published voice by default when one is available. Stored lowercase voice IDs resolve to their original wire spelling when the match is unique.

OpenAI-compatible TTS returns raw audio bytes. `response_format` is Provider-specific
(OpenRouter uses the Model's published formats when available and otherwise offers `mp3` and `pcm`; OpenAI `mp3`/`opus`/`aac`/`flac`/`wav`/`pcm`). Numeric `speed`
stays top-level. OpenRouter receives only OpenAI speaking instructions nested under
`provider.options.openai.instructions` when `instructions` is set (gated on
`model.capabilities.supported_parameters`); other OpenAI-compatible Providers receive
`instructions` at the top level.
An explicit audio content type wins; for generic or absent content types the decoder
and artifact use `response_format` from the final payload, including `extra_options`.
An empty body or explicit non-audio type leaves the outcome unknown,
even on HTTP 200. Keep reported JSON Usage and never play or save that body as audio.

Mistral sends `voice_id`, `response_format` and `stream`, consuming Base64 `audio_data`
from JSON, or `speech.audio.delta` SSE events with a required `speech.audio.done`
terminal event. An error on a delta or the terminal event invalidates the result.
Before the first audio delta, a clear voice, format or content rejection is
reported as such. Ambiguous errors and failures after audio keep the outcome unknown.
The common Usage observer retains measurements even from a failed event.
Invalid Base64, missing audio and incomplete/error streams fail without replay.
Formats and voices come from Model catalog facts; the fallback is MP3 and
`gb_jane_neutral`, with no unsupported speed or speaking instructions offered.
Mistral's PCM is mono PCM16 at 24 kHz and is wrapped in WAV. See
`../providers/mistral.md` for exact Model/format checks and official sources.

### Google route

Targets whose Provider uses the `google` adapter call Gemini's native
`/models/{model}:generateContent` with the shared task client (Google key header, Google's
quota/key status classification through `classify_task_http_status`, a 600 s timeout because
Gemini answers only with the complete result). Options and voices are Model catalog facts
from `core/providers/google.py`; `extra_options` merges at the top level of the JSON body.
STT and TTS use the shared Gemini primary candidate for both content and finish
(index zero, or the first unindexed candidate if zero is implicit). STT ignores
parts marked `thought: true`. Usage comes from `usageMetadata` through the Gemini
Usage normalization. Sources:
[speech generation](https://aistudio.google.com/docs/speech-generation) and
[transcription](https://aistudio.google.com/docs/transcribe), reviewed and checked live
2026-11-17.

TTS sends the text as one user part with `responseModalities: ["AUDIO"]` and
`speechConfig.voiceConfig.prebuiltVoiceConfig.voiceName` (default `kore`; the 30 prebuilt
voices are stored lowercase, which Google accepts). 3.8 Models offer a `style` option sent
as the part's `speech_metadata.style`; 3.1 and 2.5 TTS Models reject that field, offer no
style, and take directions only inside the text; `gemini-2.5-flash-preview-tts` sometimes
reads plain text as an instruction and answers HTTP 400 "Model tried to generate text"
(live 2026-11-17), surfaced as an ordinary non-retryable error. Unary 3.8 answers are WAV, older Models
answer headerless little-endian `audio/L16;rate=24000`; both become a WAV artifact. With
`on_audio` the request goes to `:streamGenerateContent?alt=sse`, whose events carry L16 PCM
chunks and cumulative `usageMetadata` (latest wins, including on a failed event).
The stream must end with `finishReason: STOP`. A WAV result must contain every
frame its header declares. A `promptFeedback.blockReason` or a safety finish reason is a
`ProviderContentRefusedError`; no audio, another finish reason or an unfinished stream is an
unknown outcome without replay.

STT sends the original recording as `inlineData` (wav, mp3, flac, ogg, webm, aac, m4a are
kept; others convert) with no prompt. Options map to
`generationConfig.audioTranscriptionConfig`: `language` (BCP-47 code, `auto` omitted) to
`languageCodes`, `mode` `smart` to `SMART`, `context_bias` lines to `customVocabulary`,
`word_timestamps` to `wordTimestamp`, `diarize` to `diarization`. Google rejects smart mode
and vocabulary together with word timestamps or speaker labels, so those two win and the
others are dropped (Google answers HTTP 400 otherwise, live 2026-11-17). The answer's parts each hold an `audioTranscription.text` utterance
(joined by newlines); with word times or speaker labels each becomes a segment
`{text, start, end, speaker, words}` with offsets in seconds. Keep words in reported
order and span the earliest valid start through the latest valid end, even for
overlapping or out-of-order timings. A completed candidate requires `content.parts`
to be a list of objects. A missing or malformed list or a non-object entry leaves
the outcome unknown without replay, not successful silence. A part's own text can supply
a missing or unusable utterance. Without usable text, a malformed `audioTranscription`
object, a non-string utterance or recognized words make the transcript incomplete,
even after valid utterances. Report an unknown outcome without replay. An
empty part without recognized words is valid silence. Malformed optional word timings
are omitted while text, speaker labels and valid timings still survive. The
25 MB vBot audio ceiling stays well below Google's 100 MB inline request limit.

Google Chat Models with audio input are not STT targets: like Mistral, audio chat derives
only `audio_input`, never `speech_to_text` (`models.md`), because a Chat Model needs a
prompt and gives no verbatim-transcript contract; Gemini Transcribe is the dedicated route.

With `on_audio`, the same speech POST is consumed as an HTTP byte stream (Mistral:
decoded SSE audio chunks) through
`ProviderTaskClient.post_and_parse(consume=...)`; endpoint payloads, authentication, Usage and retry
policy stay shared. `speech_audio.py` demuxes the selected format with PyAV on a
worker scoped to that playback, feeds the callback mono PCM16 at the source sample rate, and retains the
original encoded bytes for the service to level. Its input pipe is bounded to
256 KiB; encoded and decoded audio are each bounded to 64 MiB. Cancellation
closes the pipe/callback and joins that decoder. Spool reads, writes and cleanup also share a worker only within their playback. A transport or decoding failure
never creates an artifact or automatically repeats a billed synthesis.

The OpenAI-compatible route wraps `audio/pcm` (little-endian) and `audio/L16`
(big-endian per [RFC 2586](https://www.rfc-editor.org/rfc/rfc2586.html#section-3))
in WAV for both streaming and ordinary callers. The native Gemini exception above
stays little-endian. Stereo PCM playback mixes both channels to mono while the WAV
keeps both channels. An absent/generic content type uses the requested format.
An explicit audio content type takes precedence. `Content-Type` supplies the rate
and channel count (default mono). Only OpenAI's `audio/pcm` may omit the rate,
which defaults to 24 kHz. This follows the [OpenAI speech guide](https://developers.openai.com/api/docs/guides/text-to-speech)
and [OpenRouter's PCM cookbook example](https://openrouter.ai/docs/cookbook/audio/two-voice-podcast)
(`audio/pcm;rate=24000;channels=1`, reviewed 2026-10-09); no new Model/endpoint
compatibility claim is inferred. Tests use real in-memory WAV/MP3 decoding and
controlled HTTP streams to prove playback starts before the response finishes,
PCM artifacts retain all samples, and failed/cancelled streams release workers.

## Server & Tool Contracts

- `POST /api/speech/transcribe` accepts multipart file upload, enforces the runtime upload limit before reading into `SpeechService`, and returns `SpeechTranscriptionResult.to_dict()`.
- Both speech POST routes opt into streaming only with an explicit `application/x-ndjson` media type in `Accept`, matched case-insensitively with positive quality. A wildcard alone or `q=0` keeps the ordinary response. Commas and semicolons inside quoted parameter values introduce neither media types nor quality weights.
- With `Accept: application/x-ndjson`, the same upload streams request-local
  progress heartbeats and one terminal result/error. `server/_speech_routes.py` owns this
  transport. Ordinary requests cancel and reap work on disconnect; a ticketed browser recording can rejoin the inference (`webui/chat.md` -> Browser media transfers). Local worker cancellation
  waits for the running engine call, bounded for worker children (Local engines). Ordinary JSON clients remain supported.
  Coverage: `tests/server/test_speech_endpoints.py`.
- Status and install of every local speech target go through the generic
  `task_model.local_setup_status/install {target}` (`model_tasks/local-engines.md` -> Generic local engine RPCs),
  as do `task_model.local_memory_status` and `local_unload`.
  `speech.local_setup_restart {target}` in `server/rpc/task_model_methods.py` requires
  one exact local speech target (missing, non-`local/` or unknown -> `invalid_request`),
  never client commands, package names or paths. Restart requires that target's
  `restart_required` state (else `setup_not_finished`) and the server startup callback
  (else `restart_unavailable`); its detached CLI lifecycle helper
  targets the exact running bind/data directory; a scheduled restart logs one INFO
  line. Coverage: task-model RPC and
  server-main tests.
- `speech.local_memory_status` reports each engine's loaded/busy state.
  `speech.local_unload` requires one exact `local/...` target and returns whether
  release occurred plus refreshed memory status. It never unloads other engines
  or interrupts work. Specialized Models polls status and offers one button per
  model, disabling only the busy/unloaded model. RPC and component tests cover
  targeted release, invalid requests and independent controls.
- `speech.prepare_transcription` takes no parameters and returns
  `{state}` from `SpeechService.prepare_transcription()` without waiting for the
  load. Accessors send it as a best-effort hint when a recording starts (Desktop
  Voice command recording, Desktop dictation, Chat microphone, terminal dictation)
  and ignore failures.
- With `Accept: application/x-ndjson`, synthesis uses the same progress stream
  plus a transient playback URL as soon as PCM is available, and returns a
  persisted speech artifact projection as its terminal result. The Settings
  preview consumes early playback; ordinary clients still receive raw audio.
- `POST /api/speech/synthesize` accepts JSON `{ "text": "..." }`, rejects malformed JSON or blank text before calling `SpeechService`, and returns raw audio bytes with the synthesized media type.
- `GET /api/speech/playback/{playback_id}` streams transient framed PCM, independently of progress and Run event transports; an expired resource returns HTTP 410.
- `server/_speech_routes.py` owns these routes. Transcription and synthesis progress streams and ordinary non-streaming speech requests cancel and drain inference when their accessor disconnects. Streaming responses, playback included, send `Cache-Control: no-store` and explicitly close their generators even when a socket send fails, releasing inference and spool readers without waiting for garbage collection (`tests/server/test_speech_endpoints.py`, `test_speech_disconnect.py`).
- `GET /api/speech/artifacts/{artifact_id}` resolves metadata and validates the persisted speech artifact on that artifact's worker, then streams it through `FileResponse`.
- The built-in `generate_speech` Tool accepts only `text`; it returns a tool artifact payload from `SpeechArtifact.to_dict()` and intentionally exposes no model, provider, voice, format, or speed arguments.

## Artifacts

TTS tool output is stored under `<data_dir>/artifacts/speech/` through the shared `TaskArtifactStore` (`core/model_tasks/artifacts.py`): one audio file and one sidecar JSON metadata file per artifact. New artifact IDs use `aud_` plus 12 lowercase base32 characters, filenames are `<artifact_id>.<extension>`, and sidecars contain `format_version` 1, `id`, `filename`, `media_type`, and `size_bytes`. Speech artifacts are not normal attachments and are not persisted as chat messages by default. Synthesis writes the complete artifact on a worker, including durable I/O; cancellation waits for that write to finish, so it cannot abandon a partial publication or block the Event Loop with file syncs.

A sidecar publication failure attempts to remove both writes of that artifact. Reads require the original's size to match the sidecar and map a mismatch to a Speech configuration error.

A sidecar is a durable JSON document under the Generation 1 contract (`json-documents.md`; registry kind `speech_artifact_metadata`, validated by `validate_task_artifact_metadata_file` for `doctor config`), written once and never rewritten. It is not a data-snapshot member: a snapshot holds no blobs. The store validates the sidecar (a missing, older or newer `format_version` or an invalid field is refused; unknown fields are ignored) and exact artifact identity before using metadata. Filenames must belong to that id inside the artifact directory; sidecars cannot redirect reads to other files or symlinks. Missing sidecars or blobs raise `SpeechArtifactNotFoundError`; malformed JSON/UTF-8, invalid metadata and unreadable files raise the ordinary Speech configuration error with a generic message (`test_artifacts.py`). Presence checks preserve access and I/O failures instead of treating them as missing.

## Errors

Callers of `SpeechService` should see expected speech errors as `SpeechError` subclasses (`SpeechError` derives from the shared `TaskError` base in `core/utils/errors.py`):

- `SpeechConfigurationError` for missing bindings, empty input, invalid artifact ids and unreadable artifacts; `SpeechArtifactNotFoundError` for missing artifacts.
- `SpeechInputError` for malformed or unsupported recording data and exceeded input limits; `too_large` distinguishes a size/duration refusal.
- `SpeechBusyError` when all four transcription admission slots are occupied; retry after an active request finishes.
- `SpeechUnsupportedTargetError` for configured local targets with no execution adapter.
- `SpeechExecutionError` for provider/network/runtime request failures.
- `SpeechOutcomeUnknownError` for STT or TTS requests that may have completed but cannot be safely replayed. The `generate_speech` Tool returns `provider_outcome_unknown`, `retryable: false`, plus the operation key in its message.
- After synthesis succeeds, a filesystem failure in `synthesize_artifact` raises the shared `OutputWriteError` with the audio directory and an English cause. This distinguishes a failed recording save from a failed synthesis.

Missing STT bindings and Provider request failures are logged through `vbot.speech` without credentials. Provider/network failures during client preparation or execution become `SpeechExecutionError` for both STT and TTS, with the unknown-outcome subtype preserved. Rejected source audio remains `SpeechInputError`. The server maps invalid audio to HTTP 400, exceeded input limits to 413, full STT admission to 429, `SpeechArtifactNotFoundError` to 404, `SpeechConfigurationError` to 409, `SpeechUnsupportedTargetError` to 422, and `SpeechExecutionError` to 502.

## Constraints & Gotchas

- STT consumes complete recordings; TTS can deliver early PCM playback while retaining one complete artifact. Realtime voice sessions and partial STT streaming are outside this domain.
- Transcription decoding/conversion depends on PyAV from the `[server]` dependency group; its binary wheels carry FFmpeg support for decoding browser WebM/Opus input and encoding the WAV/PCM16 and FLAC/PCM16 fallback profiles. It runs on bounded workers outside the server Event Loop (Transcription input above).
- The built-in conversion profiles are `compatibility` (mono PCM16 at 16 kHz, with FLAC preferred on the routes listed above and WAV available for format repair) and `high_quality` (FLAC, mono PCM16, 48 kHz). `custom` accepts WAV or FLAC at 16, 24, or 48 kHz. The stored compatibility value `format: "wav"` identifies its WAV fallback. Local STT ignores the profiles. The profile is live-read per Provider preparation and the input-size limit is restart-applied.
- Binary audio transport stays outside JSON-RPC. Accessors use dedicated HTTP endpoints for recording upload and synthesized audio download.
- The speech HTTP client is not the chat adapter stack. Provider-specific chat behavior, debug capture, streaming behavior, or message formatting changes do not automatically apply here.
- Local speech imports remain dependency-free; dependency availability does not promise GPU/model readiness. Device, checkpoint and memory errors are reported during execution as `SpeechExecutionError`; missing extras remain `SpeechUnsupportedTargetError`.
- Artifact persistence (shared `TaskArtifactStore`, `model_tasks.md`) exclusively reserves the sidecar name, then creates the audio file without replacing any file and writes the complete metadata; interrupted writes can leave invalid sidecars or orphaned audio blobs, whose names remain occupied.
- No credentials may be logged, persisted in artifacts, or returned to accessors.
