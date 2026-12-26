# Soft compaction

Cleaning up the effective Context when the Provider prompt cache is cold anyway. Read before changing when soft compaction runs, the cache retention lookup, the rule interface or a rule.

## Purpose and requirement

Every request of a prompt epoch resends the same prefix so the Provider cache holds. Once that cache is gone, the prefix costs full price anyway, so vBot can start a new prompt epoch with a cleaner Context without breaking a warm cache. Soft compaction writes no summary and calls no Model; canonical history stays unchanged. The design is a user decision (2026-12-10): a framework of rules that can retire, change or add Context, starting with one image rule; the rules themselves are to be worked out individually later.

## When it runs

`ChatCompactionHost.soft_compact` (`core/chat/compaction_host.py`) is evaluated by `CompactionRunCoordinator.maybe_auto_compact_state(..., allow_soft=True)`, which only the pre-request boundary of the Agentic progression passes, and only on a Run's first request (`run.iteration_count == 0`). It runs when no token Compaction runs, including when automatic Compaction is disabled or the Context window is unknown. Overflow recovery and the end of a Run never soft-compact. A failure logs a warning and keeps the current request.

`cache_state` (`core/chat/_soft_compaction.py`) looks back to the latest checkpoint for the most recent Assistant message with Usage on the current route. It compares resolved Model, Connection and Account, falling back to the public or resolved Model for older messages without a scope.

- Consecutive requests on the same route can trigger `cache_cold` after the route's retention expires.
- A return to a still-warm route preserves its prefix. Intervening routes preclude a retention probe.
- Other route changes trigger `route_changed`. A fallback or temporary Run Model can only start a new prompt epoch for cache expiry if it is the only route used since the most recent checkpoint. Even several consecutive scheduled Runs cannot establish that the Session's usual Model has gone cold.

A Compaction checkpoint never applies the rules: it can start in the middle of a Run, where the Agent may still be working with the images it just viewed, so its new epoch keeps every image the Provider limits allow (user decision 2026-12-10).

## Cache retention

`cache_retention_seconds(fixed, learned)`: a fixed value from the wire profile (`request.prompt_cache_retention_seconds`, `providers/wire-profiles.md`), else the value learned per Provider id by Model Usage (`usage/cache-retention.md`), else 24 h. Ollama Cloud states 1 h. A fixed value is only edited in the repository's wire profiles.

The same scan yields a `CacheProbe` (Provider id, pause, previous measured input) when the pause is at least 5 min and the previous physical request has measured input. Chat passes it to `UsageRecorder.finish(cache_probe=...)` only if the answering request still has that measured Context anchor (same route, scope, System Prompt and Tools) and no pending image pin changes. Chat compares the persisted request digest with successive prefixes of the current message digests, ignoring the regenerated System Prompt message id and timestamp. This excludes changed history (such as a context hook insert or omitted Reasoning), new epochs and retries that retire images. A soft compaction clears the probe.

## Rules

A rule implements `SoftCompactionRule`: `name` and `edits(messages, budget, facts) -> list[ContextEdit]`. It receives the effective request messages, the new epoch's `RequestImageBudget` and `SoftCompactionFacts(reason, pause_seconds)`, and returns edits; it never writes itself. `RULES` lists the active rules in order. `ContextEdit` is a union of edit types; today only `RetireImages(keys)`. A new kind of edit adds a type to the union and its application in `apply_edits`.

`RecentImagesRule` (user decision 2026-12-12) preserves user images and every image without evidence of successful delivery. It keeps the three most recent distinct Computer Use screen states and a separate 2 MiB of Base64 for other Tool images, newest first across Runs. A text-only Run consumes no image budget. Zooms belong to the ordinary Tool budget. A Tool batch that fits on its own stays together or gives way to newer batches. For an oversized batch keep the newest individual images that fit. Exact visible repeats cost one payload and use their latest occurrence for recency. A group that includes a Quick Chat image retains user-image priority under Provider limits and stays out of soft cleanup even when its latest reference comes from a Tool. A retirement covers the image and its matching references together (`chat/request-building.md` -> Content Blocks, mentions, and media).

## Commit

If no rule changes anything, nothing is written and the cache stays intact. Otherwise the host refreshes the prompt like a Compaction (System Prompt, Memory, Skill catalog, Tool list, thinking effort), projects the new epoch with a fresh image budget, and commits all pins with `ChatSession.start_prompt_epoch_async` under the write lock (`sessions/history-api.md`). Only after commit does the Run adopt the new image budget and reset its Context usage. Unstable permissions across refresh attempts skip soft compaction for any Agent. Temporary Agents keep their admitted configuration. Other prompt refresh failures log a warning and keep the previous prompt pins, but the image, Tool, dynamic block and effort pins still come from the projected request (`compaction/run-coordination.md` -> Prompt refresh). The INFO log `Soft compaction started a new prompt epoch` names Run, Session, reason, pause and retired images. The chat shows nothing.

## Tests

`tests/core/chat/test_chat_loop_compaction_prompt_epoch.py`: `test_cold_cache_soft_compaction_starts_a_cleaned_prompt_epoch` (trigger and epoch commit, with a stand-in rule) and `test_compaction_image_epoch_matches_its_reload` (a Compaction keeps its images). `tests/core/chat/test_soft_compaction_rules.py`: the image rule.
