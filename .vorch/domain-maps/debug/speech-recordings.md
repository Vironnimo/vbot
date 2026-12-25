# Debug: speech recordings

Where `SpeechDebugStore` keeps original speech uploads, their limit, inspection and cleanup. Summary: `debug.md` -> Speech recognition recordings.

Recordings persist under `<data_dir>/artifacts/debug/speech/` as exclusively claimed audio/metadata pairs. The retained audio is the exact input to `SpeechService`, before any Provider-specific conversion; it covers Desktop Voice, Dictation, Chat microphone and other STT callers, including local engines. `debug.speech_recording_limit` is independent of `debug.trace_limit`: 10 by default, editable from 1 to 500. Saves prune oldest-first; reducing the limit applies immediately through the shared Runtime Settings coordinator. Disabling Debug leaves published recordings intact. Clear remains allowed while disabled; list and audio reads require Debug Mode. Like the existing traces, this diagnostic data stays outside data snapshots and configuration backups (`json-documents.md` -> Outside the contract).

The store serializes reads, writes, pruning and clears with Provider traces, so a listing triggered after a transcription observes its queued capture. Inspection lists the readable metadata and logs the number of skipped recordings. The same read supplies the RPC's `unreadable_count`. The CLI pages only readable rows and reports the skipped count separately. A failed id lookup is inconclusive while that count is positive. Publication and pruning require every sidecar to be readable. Explicit clear removes owned files without following links. Empty reserved sidecars and orphan audio from interrupted publication are removed by the next successful sweep. Binary audio travels only through `GET /api/debug/speech/{recording_id}/audio`, with access guarding, live Debug authorization and `Cache-Control: no-store`; listing and clearing use `debug.speech_list` / `debug.speech_clear`. Neither Debug content nor audio enters app-wide events.

Listing and retention compare the instants in offset-aware timestamps. Duplicate fields, invalid timestamps or durations and missing or conflicting outcomes count as unreadable metadata. A capture must contain either a transcript or a structured error.

An error writing speech metadata retires an empty reservation and its audio. If the metadata reached publication or cannot be checked, cleanup leaves the pair for the ordered store to reconcile.

Pruning and clear also remove temporary metadata files left by interrupted atomic writes. Reads, writes and cleanup reject a linked Debug root or speech directory, including Windows junctions.
