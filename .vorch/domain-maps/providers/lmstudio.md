# LM Studio Provider

LM Studio is a keyless local Provider that combines its native Model-management API with its OpenAI-compatible Chat Completions wire.

## Configuration and discovery

The bundled `lmstudio` Provider points at `http://localhost:1234` and exposes one `local` Connection (`type: none`, `auto_refresh: true`). It follows the shared keyless addition contract in `providers/connections.md`: before addition it is passive and appears only in Add Provider; adding enables the Connection and refreshes its catalog without loading a Model.

Discovery uses native `GET /api/v1/models`, not the sparse OpenAI-compatible Model list. `LMStudioAdapter.normalize_catalog_entry()` keeps `type: llm` and `type: embedding` entries, maps `key`/`display_name`, architecture, and `max_context_length`, plus vision, Tool training, and binary reasoning support for `llm` entries, and stamps `metadata.lmstudio.local: true` so the shared local context policy applies. An `embedding` entry becomes a text embedding Model (see `providers/catalog-discovery.md`), never a chat Model.

## Chat and model loading

Chat uses LM Studio's OpenAI-compatible `/v1/chat/completions` endpoint by extending `OpenAICompatibleAdapter`; canonical message, Tool, streaming, retry, and response behavior therefore stay in the existing deep Adapter owner.

Before each send or stream, the Adapter checks native loaded instances for the selected Model under a per-Adapter lock. An already loaded instance is reused unchanged, even when the local Settings window differs; vBot never reloads a loaded Model. If none is loaded, the Adapter calls `POST /api/v1/models/load` with the Model id and the live effective `context_length` from Runtime; the default for an unconfigured local Model is `min(32768, theoretical max)`. It then reads the listing again for the new instance. Discovery and Provider addition never call the load endpoint.

Only an empty `loaded_instances` list authorizes a load. A missing or malformed list keeps the last confirmed window and fails the request before loading or inference. A listing without the requested Model establishes its absence only if every entry has an identifiable key; otherwise the Adapter reports an incomplete listing. After loading, the listing must show an instance before the Adapter can start inference.

**Served window rule (user requirement 2026-10-19: a reported number wins over estimates and defaults).** Each loaded instance reports the window it serves in `loaded_instances[].config.context_length`; with several instances the smallest holds. That window is the Model's effective window while it stays loaded: the Adapter reports it as its `reported_context_window`, which its output clamp and local overflow check and Chat's Context capacity (and with it Compaction and `/status`) read before any catalog or Settings value (`providers/request-policy.md` -> Request limits and context), and `ProviderRuntime.local_context_windows()` overlays it on the Settings `local_models.context_windows` value under the same `lmstudio/<model>` key, so readers without the Adapter (an Adapter acquired before its first listing, the Model picker, RPC Model payloads) read it too. Without a served window, a window a rejection stated (a learned wire fact) is the reported one and outranks the Settings value. The Settings value (or the local cap) decides only the window vBot loads an unloaded Model with, and the clamp's window when nothing is reported. The overlay is in memory, refreshed before every request, and dropped when the Adapter finds the Model unloaded, before it resolves the load window. Before pre-send Compaction or the measured-input guard can use a previous reading, Chat asks the Adapter to verify the native listing. An unloaded instance or a complete native listing that omits the Model clears Runtime's overlay, even on the first request of a fresh Run. A failed check keeps the last reading; the ordinary send handles Provider errors. The same check precedes a live Context-capacity query.

An explicit accelerator allocation failure during a cold load permits up to two smaller load attempts. A value learned for this route and configured window is a cold-load preference. A request whose input and original output allowance need more starts at the configured window. After adaptive loading, the native listing must confirm sufficient capacity before inference begins. The common sizing rules and regression tests are in `providers/request-policy.md` -> Request limits and context.

Model loading is transport behavior only. It emits no Provider-specific Chat message, Timeline entry, or Chat progress text; ordinary Settings success/reachability feedback remains owned by the Add Provider surface.

## Constraints and verification

- LM Studio's native `/api/v1/chat` is not used because vBot needs the complete existing Chat Completions message and Tool contract.
- Images go out as JPEG or PNG only (`resources/wire/lmstudio.json`). LM Studio's docs list WebP, but its `/v1/chat/completions` rejects `data:image/webp` on current builds (lmstudio-bug-tracker #1752 on 0.4.9, #1839 on 0.4.12, read 2026-10-19), so Chat converts WebP and GIF before the request instead of sending one that fails.
- Embedding requests go to the OpenAI-compatible `POST /v1/embeddings` through the shared task client (`model_tasks/embeddings.md`), which does not call the native load endpoint. Whether LM Studio loads an unloaded embedding Model on demand for that endpoint (its just-in-time loading setting) has not been verified live.
- Real-hardware verification must avoid loading LM Studio and Ollama Models simultaneously on constrained hosts. That is a test-execution constraint, not runtime coordination policy.
- Focused coverage lives in `tests/core/providers/test_lmstudio.py`, Provider discovery/runtime tests, and Settings Provider tests.
