# Model Usage: prompt cache retention

How the recorder learns per Provider how long its prompt cache lives. Read before changing the learning rule or its storage. The consumer is soft compaction (`compaction/soft-compaction.md`).

## Learning rule

- Chat passes `finish(..., cache_probe=CacheProbe(provider, pause_seconds, prefix_tokens))` for the first request after a pause on an unchanged prefix. Only a completed request with a measured `cache_read_tokens` and a prefix of at least 4096 tokens counts; a Provider that reports no cache reads never learns.
- A probe hits when the cache read is at least half the previous input. Probes fall into pause buckets starting at 5 min, 10 min, 20 min, 40 min, 1 h, 2 h, 6 h and 24 h. Each bucket keeps decayed sums of hits and probes (factor 0.98 per probe of that bucket).
- The learned retention is the start of the earliest bucket from which every bucket with a weight of at least 3 hits less than 25% of the time; without such a bucket `prompt_cache_retention_seconds(provider)` returns None.
- The sums and the call's `cache_probed` flag are written in the same finish transaction. An accepted probe counts once even when settlement is retried after restart. The recorder adopts the sums in memory after commit, like the input calibration (`usage/calibration.md`).

## Storage

Table `prompt_cache_retention(provider, buckets_json, updated_at)` in `model-usage.db`. `buckets_json` holds `{starts, hits, probes, samples}`. The recorder ignores and relearns a Provider's derived sums when the stored bucket starts differ or the weights are unusable. Hits and probes must be finite nonnegative numbers, with hits at most equal to probes in each bucket.

## Tests

`tests/core/usage/test_usage.py` covers learning, settlement retries, restart and relearning from unusable stored weights.
